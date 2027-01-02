#!/usr/bin/env python3
"""The single authority for deciding whether a worker worktree is handoff-clean.

This module deliberately has no Supervisor dependency.  The delivery shell
script, workspace leasing, and worker settlement therefore ask exactly the
same question of Git instead of maintaining three subtly different allowlists.
"""
from __future__ import annotations

import argparse
import contextvars
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

# --- task-scoped protected paths -------------------------------------------
#
# A task record may carry ``protected_paths``: a literal, repo-relative,
# deny-only list.  It never grants anything.  Every caller that creates,
# refreshes, seeds, launches, resumes or verifies a task workspace asks this
# module, so there is exactly one interpretation of the list.

PROTECTED_PATHS_FIELD = "protected_paths"
BWRAP_BINARY = "/usr/bin/bwrap"
PROTECTED_EXECUTION_PROBE_TOKEN = "ORCH_PROTECTED_EXECUTION_PROBE_OK"
_PATTERN_CHARS = frozenset("*?[]")
# Hooks Git runs by itself while the Supervisor checks out, merges or reads
# status.  Commit-time hooks run inside the worker's own sandbox instead.
_SUPERVISOR_SIDE_HOOKS = (
    "post-checkout",
    "post-merge",
    "post-rewrite",
    "post-index-change",
    "reference-transaction",
    "fsmonitor-watchman",
)
_UNSAFE_TREE_MODES = frozenset({"120000", "160000"})


class ProtectedPathPolicyError(ValueError):
    """A ``protected_paths`` value that cannot be enforced literally."""


class ProtectedExecutionUnavailable(RuntimeError):
    """A protected task cannot be launched under a proven OS boundary."""


def normalize_protected_paths(raw: object) -> tuple[str, ...]:
    """Validate a literal repo-relative list; never guess what prose meant."""
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ProtectedPathPolicyError("protected_paths must be a list of literal repo-relative paths")
    normalized: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            raise ProtectedPathPolicyError(f"protected_paths entry is not a string: {entry!r}")
        value = entry.strip().rstrip("/")
        parts = value.split("/")
        if (
            not value
            or value.startswith("/")
            or "\\" in value
            or "\0" in value
            or any(char in _PATTERN_CHARS or ord(char) < 32 for char in value)
            or value != value.rstrip()
            or any(part in {"", ".", ".."} for part in parts)
            or ".git" in parts
        ):
            raise ProtectedPathPolicyError(f"protected_paths entry is not a literal repo-relative path: {entry!r}")
        normalized.add(value)
    return tuple(sorted(normalized))


def task_protected_paths(task: object) -> tuple[str, ...]:
    if not isinstance(task, dict):
        return ()
    return normalize_protected_paths(task.get(PROTECTED_PATHS_FIELD))


def protected_paths_reduction(previous: object, proposed: object) -> tuple[str, ...]:
    """Recorded entries the proposed list would no longer cover."""
    before = normalize_protected_paths(previous)
    after = normalize_protected_paths(proposed)
    return tuple(
        path for path in before
        if not any(path == kept or path.startswith(f"{kept}/") for kept in after)
    )


def protected_path_conflict(relative_path: object, protected_paths: Iterable[str]) -> str | None:
    """The protected entry ``relative_path`` equals, lies under, or contains."""
    protected = tuple(protected_paths or ())
    if not protected:
        return None
    value = str(relative_path or "").replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    value = value.strip("/")
    if value in {"", "."} or ".." in value.split("/"):
        # The repository root, or a path that may climb anywhere, includes
        # every protected entry.
        return protected[0]
    for path in protected:
        if value == path or value.startswith(f"{path}/") or path.startswith(f"{value}/"):
            return path
    return None


def _ancestors(relative_path: str) -> list[str]:
    parts = relative_path.split("/")
    return ["/".join(parts[:index]) for index in range(1, len(parts))]


# --- protected body domain (every checkout) ---------------------------------
#
# Unlike ``protected_paths`` this is not a task record that refuses a commit:
# it names the path domains whose bodies no runtime, worker or CI checkout may
# materialize, wherever a copy sits.  A canonical prefix matches as consecutive
# path components at any depth (``tests/sources`` and an archived
# ``docs/.../untracked/tests/sources/...``); a named file matches any component
# that starts with it (``test_listing_production_asset.py.txt``).  Membership is
# decided from the path name alone, so a denied body is never opened to judge
# it.  Tracked domain entries stay tracked: a sparse exclusion keeps them out
# of the checkout, and Git tree/index/lstat metadata proves that it did.

PROTECTED_BODY_PREFIXES: tuple[str, ...] = ("tests/sources",)
PROTECTED_BODY_NAMES: tuple[str, ...] = ("test_listing_production_asset.py",)
# On POSIX Git keeps a literal backslash inside one tree-name component, while
# the domain reads it as a separator ("archive\tests/sources/x").  No finite
# set of slash patterns follows every such spelling, so any name holding a
# backslash is excluded whole (``\\`` is the escaped backslash in a pattern).
_BACKSLASH_NAME_PATTERNS: tuple[str, ...] = ("!**/*\\\\*", "!**/*\\\\*/**")


def _domain_prefixes(prefixes: Iterable[str] | None) -> tuple[str, ...]:
    return PROTECTED_BODY_PREFIXES if prefixes is None else tuple(prefixes)


def protected_body_sparse_patterns(
    prefixes: Iterable[str] | None = None, *, frozen_paths: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """The non-cone sparse patterns that keep every domain entry out of a checkout.

    They cover every Git name ``in_protected_body_domain`` denies: an entry
    beneath a prefix and an entry named by the prefix itself (a file tracked
    at ``.../tests/sources``), at any depth, and every name holding a
    backslash, which the domain may read as a separator.  A slash-only Git
    name has no empty or ``.`` component, so the domain reads it literally.
    """
    return (
        "/*",
        *(
            pattern
            for prefix in _domain_prefixes(prefixes)
            for pattern in (f"!**/{prefix}", f"!**/{prefix}/**")
        ),
        *(f"!**/{name}*" for name in PROTECTED_BODY_NAMES),
        *_BACKSLASH_NAME_PATTERNS,
        *(pattern for path in normalize_protected_paths(frozen_paths) for pattern in (f"!/{path}", f"!/{path}/**")),
    )


def in_protected_body_domain(
    relative_path: object, prefixes: Iterable[str] | None = None, *, frozen_paths: tuple[str, ...] = (),
) -> bool:
    """Whether a repo-relative path names a domain entry, from its name only."""
    parts = [part for part in str(relative_path or "").replace("\\", "/").split("/") if part not in {"", "."}]
    for prefix in _domain_prefixes(prefixes):
        wanted = prefix.split("/")
        if any(parts[index : index + len(wanted)] == wanted for index in range(len(parts) - len(wanted) + 1)):
            return True
    literal = "/".join(parts)
    return any(literal == path or literal.startswith(path + "/") for path in frozen_paths) or any(
        part.startswith(name) for part in parts for name in PROTECTED_BODY_NAMES
    )


def protected_body_tree_entries(
    cwd: Path | str, commit: str, prefixes: Iterable[str] | None = None, *, frozen_paths: tuple[str, ...] = (),
) -> tuple[tuple[str, str, str], ...] | None:
    """(mode, object id, path) of every domain entry ``commit`` tracks; None when unreadable.

    Tree objects only: no blob is read, so a blob-filtered clone fetches nothing.
    """
    prefixes = _domain_prefixes(prefixes)
    if not commit:
        return None
    proc = _git_metadata(Path(cwd), "ls-tree", "-r", "-z", "--full-tree", str(commit))
    if proc is None or proc.returncode != 0:
        return None
    entries: list[tuple[str, str, str]] = []
    for record in proc.stdout.split(b"\0"):
        if not record:
            continue
        header, _, name = record.partition(b"\t")
        fields = header.split()
        if len(fields) != 3:
            return None
        path = os.fsdecode(name)
        if in_protected_body_domain(path, prefixes, frozen_paths=frozen_paths):
            entries.append((fields[0].decode("ascii", "replace"), fields[2].decode("ascii", "replace"), path))
    return tuple(sorted(entries, key=lambda entry: entry[2]))


def _git_flag(cwd: Path, key: str) -> str | None:
    proc = _git_metadata(cwd, "config", "--type=bool", "--default", "false", "--get", key)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.decode("ascii", "replace").strip()


_MAX_SPARSE_PATTERNS_BYTES = 1 << 20
_MAX_GIT_SOURCE_BYTES = 1 << 24
_MAX_GIT_INT = (1 << 31) - 1
#: What Git's own parsers take for white space.
_GIT_SPACE = " \t\r\n"
_CONFIG_INCLUDE = r"^include(if\..*)?\.path$"
_CONFIG_OBJECT_FORMAT = r"^extensions\.objectformat$"
_CONFIG_FORMAT_VERSION = r"^core\.repositoryformatversion$"
#: Settings that hand a remote to another program, and those that make Git fetch what it misses from one.
_CONFIG_REMOTE_PROGRAMS = r"^(remote\..*\.(vcs|uploadpack|promisor|partialclonefilter)|extensions\.partialclone)$"
#: The schemes that lead to another host; Git leaves any other but ``file`` to a remote helper.
_REMOTE_HOST_SCHEMES = frozenset({"ssh", "git", "git+ssh", "ssh+git", "http", "https", "ftp", "ftps"})
#: The object formats Git knows, spelled as it demands, and how many digits an id has in each.
_OBJECT_FORMAT_DIGITS = {"sha1": 40, "sha256": 64}
#: What Git opens in the shared directory, and in a main checkout's own, before any file of the checkout.
_SHARED_GIT_SOURCES = ("HEAD", "config", "packed-refs", "shallow", "gc.pid", "gc.log")
#: Shared directories Git opens files of by name: refs, grafts, attributes and
#: exclude rules, and the two older places a remote may be described in.
_SHARED_GIT_TREES = ("refs", "info", "remotes", "branches")
_MAIN_CHECKOUT_SOURCES = (
    "index", "config.worktree", "info/sparse-checkout", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "FETCH_HEAD",
)
#: In a registration, but opened only by commands inside a submodule, or to
#: finish a merge, which the sealed merge state judges itself.
_UNOPENED_REGISTRATION_ENTRIES = frozenset({"modules", "MERGE_AUTOSTASH"})
#: Variables that send Git to another repository's files than the checkout's own links do.
_REDIRECTING_VARIABLES = (
    "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_REPLACE_REF_BASE",
)
#: A full ref name as ``git check-ref-format`` accepts it, but for the three spellings ``_is_ref_name`` adds.
_REF_NAME = re.compile(r"refs(?:/(?!\.)[^\x00-\x20\x7f~^:?*\[\\/]+(?<!\.lock))+")
#: Object directories seen to hold nothing but plain entries, by the identity they had then.
_PLAIN_OBJECT_DIRECTORIES: dict[str, tuple[int, ...]] = {}


def read_plain_git_file(path: Path | str, *, dir_fd: int | None = None, limit: int = 1 << 16) -> bytes:
    """One of Git's own small files, never through a symlink, a hard link, a FIFO or a device."""
    before = os.lstat(path, dir_fd=dir_fd)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
        raise OSError(errno.EINVAL, f"{path} is not a plain file of its own")
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        opened = os.fstat(handle)
        if (opened.st_dev, opened.st_ino, opened.st_nlink) != (before.st_dev, before.st_ino, 1):
            raise OSError(errno.EINVAL, f"{path} changed while it was opened")
        data = b""
        while len(data) <= limit and (chunk := os.read(handle, 1 << 16)):
            data += chunk
    finally:
        os.close(handle)
    if len(data) > limit:
        raise OSError(errno.EFBIG, f"{path} is too large")
    return data


def _named_by_git(base: Path, named: str) -> Path:
    """The one place ``named``, as a file of Git's in the directory ``base`` spells it, leads; ValueError when unsure.

    Git hands the spelling to the kernel, which follows a symlink before the
    ``..`` behind it; the checks fold the spelling and would judge another
    file.  A spelling the two read differently is refused, and so is one Git
    would cut short at a NUL.  Nothing is opened.
    """
    spelled = os.path.join(base, named)
    if not named or "\0" in named or os.path.realpath(spelled) != os.path.realpath(os.path.normpath(spelled)):
        raise ValueError(f"{named!r} does not name one place")
    return Path(os.path.normpath(spelled))


def git_link_target(checkout: Path, link: bytes) -> Path:
    """The Git directory the content of ``checkout``'s ``.git`` file names; ValueError when it names none.

    As Git reads it: only line ends are cut off, every other byte is the path's own.
    """
    kind, _, named = os.fsdecode(link).rstrip("\r\n").partition(": ")
    if kind != "gitdir":
        raise ValueError("not a Git link")
    return _named_by_git(checkout, named)


def git_registration_target(git_dir: Path, gitdir: bytes) -> Path:
    """The ``.git`` file the content of the registration's own ``gitdir`` names; ValueError when it names none.

    As Git reads it: trailing white space is cut off.  A line end left inside would forge a line of Git's listing.
    """
    named = os.fsdecode(gitdir).rstrip(_GIT_SPACE)
    if "\n" in named or "\r" in named:
        raise ValueError("more than one line")
    return _named_by_git(git_dir, named)


class _GitDirectories(NamedTuple):
    """Where Git keeps a checkout's metadata, found without running Git; neither set when there is no checkout."""

    refusal: str | None
    git_dir: Path | None = None
    common_dir: Path | None = None


def _in_protected_location(path: Path, protected_name) -> bool:
    """Whether any trailing part of ``path``'s real place is a name ``protected_name`` refuses, whichever checkout holds it.

    Symlinked parents are resolved; ``path`` itself is neither followed nor opened.
    """
    parts = (Path(os.path.realpath(path.parent)) / path.name).parts[1:]
    return any(protected_name("/".join(parts[index:])) for index in range(len(parts)))


def protected_git_source(path: Path, protected_paths: tuple[str, ...] = ()) -> bool:
    """Whether ``path`` lies where nothing may be opened: the protected body domain, or ``protected_paths``, of any checkout."""
    return _in_protected_location(path, lambda name: in_protected_body_domain(name, frozen_paths=protected_paths))


def _registration_directories(git_dir: Path, protected_name) -> _GitDirectories:
    """``git_dir`` and the directory it shares, each place proven before ``commondir`` is opened.

    A directory holding ``commondir`` must sit directly under the shared
    ``worktrees``.  That it does, that none of the three is a symlink and that
    none lies in the protected domain is established from ``lstat`` and names
    first; only then is the file opened, and it must name that very directory.
    One without ``objects`` or ``refs`` is refused: Git would open its HEAD
    and then look for another repository further up.
    """
    unsafe = _GitDirectories("unreadable_metadata: git directory")
    try:
        if not stat.S_ISDIR(git_dir.lstat().st_mode) or _in_protected_location(git_dir, protected_name):
            return unsafe
        if not os.path.lexists(git_dir / "commondir"):
            return _GitDirectories(None, git_dir, git_dir) if _is_git_storage(git_dir) else unsafe
        common_dir = git_dir.parent.parent
        if (
            git_dir.parent.name != "worktrees"
            or not all(stat.S_ISDIR(place.lstat().st_mode) for place in (git_dir.parent, common_dir))
            or _in_protected_location(common_dir, protected_name)
        ):
            return unsafe
        # Only line ends are cut off, as Git does; ``samefile`` follows the spelling as the kernel does.
        shared = os.fsdecode(read_plain_git_file(git_dir / "commondir")).rstrip("\r\n")
        if not shared or not os.path.samefile(os.path.join(git_dir, shared), common_dir) or not _is_git_storage(common_dir):
            return unsafe
    except (OSError, RuntimeError, ValueError):
        return unsafe
    return _GitDirectories(None, git_dir, common_dir)


def _is_git_storage(place: Path) -> bool:
    return all(os.path.isdir(place / name) and os.access(place / name, os.X_OK) for name in ("objects", "refs"))


def _environment_refusal() -> str | None:
    """Why the environment every Git command inherits leads it to files no checkout's links name.

    ``GIT_DIR`` is followed (``_git_directories``).  Nothing here sets the
    others, or an include on Git's command line, for a whole process.
    """
    for name, value in os.environ.items():
        if name in _REDIRECTING_VARIABLES or (
            name.startswith(("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_KEY_")) and "include" in value.lower()
        ):
            return f"unreadable_metadata: environment {name}"
    return None


def _git_directories(
    cwd: Path, prefixes: Iterable[str] | None = None, frozen_paths: tuple[str, ...] = ()
) -> _GitDirectories:
    """The Git directory and shared directory of the checkout holding ``cwd``, from its link files alone.

    The link file must be a plain file of its own outside the protected body
    domain, which is settled before it is opened; where it leads is judged by
    ``_registration_directories``.
    """
    redirected = _environment_refusal()
    if redirected:
        return _GitDirectories(redirected)
    # The directory a Git process started in ``cwd`` finds itself in, and searches upwards from.
    top = Path(os.path.realpath(cwd))
    if not os.path.lexists(top):
        return _GitDirectories(None)

    def protected_name(name: str) -> bool:
        return in_protected_body_domain(name, prefixes, frozen_paths=frozen_paths)

    unsafe = _GitDirectories("unreadable_metadata: git directory")
    try:
        if os.environ.get("GIT_DIR"):
            link: Path | None = _named_by_git(top, os.environ["GIT_DIR"])
        else:
            link = next(
                (
                    found
                    for place in (top, *top.parents)
                    # Like Git, pass over a directory named ``.git`` that is no
                    # repository, and take a directory that is itself a bare one.
                    for found, taken in (
                        (place / ".git", lambda at: at.is_symlink() or not at.is_dir() or os.path.lexists(at / "HEAD")),
                        (place, lambda at: os.path.lexists(at / "HEAD") and _is_git_storage(at)),
                    )
                    if os.path.lexists(found) and taken(found)
                ),
                None,
            )
        if link is None:
            return _GitDirectories(None)
        if _in_protected_location(link, protected_name):
            return unsafe
        git_dir = link
        if stat.S_ISREG(link.lstat().st_mode):
            git_dir = git_link_target(link.parent, read_plain_git_file(link))
    except (OSError, RuntimeError, ValueError):
        return unsafe
    return _registration_directories(git_dir, protected_name)


def _source_label(name: str) -> str:
    return "sparse patterns" if name in {"info", "info/sparse-checkout"} else name


def _source_refusal(base: Path, name: str) -> str | None:
    """Why Git may not open ``name`` under ``base``: it, or a directory above it, is not plainly its own."""
    label = _source_label(name)
    try:
        for candidate in [*_ancestors(name), name]:
            metadata = (base / candidate).lstat()
            if stat.S_ISDIR(metadata.st_mode):
                continue
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                return f"unreadable_metadata: {label}"
            if candidate != name:
                return None  # nothing lies below a file: looking for ``name`` there opens neither
    except FileNotFoundError:
        return None
    except OSError:
        return f"unreadable_metadata: {label}"
    return None


def _tree_refusal(base: Path, tree: str, *, skip: frozenset[str] = frozenset()) -> str | None:
    """``_source_refusal`` for everything below the directory ``tree`` of ``base``, itself included, but ``skip``."""
    refusal = _source_refusal(base, tree) if tree else None
    if refusal:
        return refusal
    pending = [tree]
    while pending:
        place = pending.pop()
        try:
            with os.scandir(base / place) as listed:
                entries = [(f"{place}/{entry.name}" if place else entry.name, entry) for entry in listed]
            for name, entry in entries:
                if name in skip:
                    continue
                try:
                    metadata = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # another Git command finished with its lock or temporary file
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append(name)
                elif not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    return f"unreadable_metadata: {_source_label(name)}"
        except FileNotFoundError:
            continue
        except OSError:
            return "unreadable_metadata: git directory"
    return None


def _symbolic_ref_target(path: Path) -> str | None:
    """The ref the proven plain ref file ``path`` leads on to, as Git parses it; None when it names a commit."""
    content = os.fsdecode(read_plain_git_file(path)).rstrip(_GIT_SPACE)
    if not content.startswith("ref:"):
        return None
    ref = content.removeprefix("ref:").lstrip(_GIT_SPACE)
    if not ref.startswith("refs/") or ".." in ref or "\0" in ref:
        raise OSError(errno.EINVAL, f"{path} leads to no ordinary ref")
    return ref


def _loose_refs(base: Path) -> list[str]:
    """Every loose ref under ``base``, whose ``refs`` ``_tree_refusal`` has proven plain."""
    return [
        os.path.relpath(os.path.join(place, name), base)
        for place, _directories, names in os.walk(base / "refs")
        for name in names
        if not name.endswith(".lock")
    ]


def _ref_chain_refusal(places: Iterable[Path], names: Iterable[str]) -> str | None:
    """Why Git may not open the refs ``names``, or any ref one of them leads on to.

    Git follows a symbolic ref from file to file before it knows what HEAD
    is, and a conditional include asks that while the configuration is still
    being read.  Each ref is judged wherever it may be kept -- ``places`` are
    the checkout's own directory and the shared one -- before it is opened
    for where it leads, and a branch brings its pushed counterpart along.
    """
    places, pending, seen = tuple(dict.fromkeys(places)), list(names), set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        if name.startswith("refs/heads/"):
            pending.append(name.replace("refs/heads/", "refs/remotes/origin/", 1))
        for base in places:
            refusal = _source_refusal(base, name)
            if refusal:
                return refusal
            if os.path.isdir(base / name):
                continue  # no loose ref of that name: it is packed or absent
            try:
                target = _symbolic_ref_target(base / name)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                return f"unreadable_metadata: {name}"
            if target:
                pending.append(target)
    return None


def _is_ref_name(name: str) -> bool:
    return bool(_REF_NAME.fullmatch(name)) and ".." not in name and "@{" not in name and not name.endswith(".")


#: The deadline and the environment that Git metadata commands run with here, and on any thread started from here.
_GIT_METADATA_CONTROLS: contextvars.ContextVar[tuple[float | None, dict[str, str] | None]] = contextvars.ContextVar(
    "_GIT_METADATA_CONTROLS", default=(None, None)
)

#: Calls that had not come back when their caller stopped waiting, by name.
_LATE_CALLS: dict[Any, threading.Thread] = {}


def call_before(deadline: float | None, call: Callable[[], Any], *, name: Any) -> Any:
    """What ``call`` returns or raises, or TimeoutError once ``deadline`` (``time.monotonic``) is reached.

    Nothing can interrupt a file system that does not answer, and looking at the
    clock between two reads does not shorten one of them. So with a deadline the
    call runs on a thread of its own. One that comes too late is left behind:
    nobody waits for it and nobody sees its answer, and until it is over, no
    other call of the same ``name`` joins it. Without a deadline it runs here.
    Nothing refers to what came too late once that call is over, so it is gone at once.
    """
    if deadline is None:
        return call()
    late = _LATE_CALLS.get(name)
    if time.monotonic() >= deadline or (late is not None and late.is_alive()):
        raise TimeoutError(f"deadline exceeded: {name}")
    outcome: list[tuple[bool, Any]] = []

    def run() -> None:
        try:
            outcome.append((True, call()))
        except BaseException as error:  # the caller's to handle, on its own thread
            outcome.append((False, error))

    thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
    thread.start()
    thread.join(max(0.0, deadline - time.monotonic()))
    if not outcome or time.monotonic() >= deadline:
        for gone in [key for key, waiting in _LATE_CALLS.items() if not waiting.is_alive()]:
            del _LATE_CALLS[gone]
        if thread.is_alive():
            _LATE_CALLS[name] = thread
        # Kept in no variable: that would keep this frame, and a late answer with it, alive.
        raise TimeoutError(f"deadline exceeded: {name}")
    answered, answer = outcome[0]
    if answered:
        return answer
    raise answer


def active_git_metadata_deadline() -> float | None:
    """Return the deadline in effect for git metadata commands, or None."""
    return _GIT_METADATA_CONTROLS.get()[0]


def _remaining_metadata_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return deadline - time.monotonic()


@contextmanager
def bounded_git_metadata(
    *,
    deadline: float | None = None,
    env: dict[str, str] | None = None,
) -> Iterator[None]:
    """Bound git metadata and config-parser subprocesses; an outer bound still holds."""
    outer_deadline, outer_env = _GIT_METADATA_CONTROLS.get()
    deadlines = [bound for bound in (outer_deadline, deadline) if bound is not None]
    token = _GIT_METADATA_CONTROLS.set(
        (min(deadlines, default=None), {**(outer_env or {}), **(env or {})} or None)
    )
    try:
        yield
    finally:
        _GIT_METADATA_CONTROLS.reset(token)


def _config_values(data: bytes, keys: str, *, number: bool = False) -> list[tuple[str, str]] | None:
    """What Git reads for the ``keys`` (a pattern) in the configuration text ``data``, in order; None when it cannot parse it.

    With ``number`` each value is read as Git reads an integer (``+1``, ``01``
    and ``0x1`` are all 1) and comes back in plain decimal.

    Git parses the text itself, so a comment, another section or a quoted
    value counts for exactly what it is.  It runs outside every repository and
    with ``--no-includes`` (standard input follows them otherwise), so it
    lists what an include names and opens none of it.
    """
    deadline, env_overrides = _GIT_METADATA_CONTROLS.get()
    remaining = _remaining_metadata_timeout(deadline)
    if remaining is not None and remaining <= 0:
        return None
    env = {key: value for key, value in os.environ.items() if key != "GIT_DIR"}
    if env_overrides:
        for key, value in env_overrides.items():
            if key != "GIT_DIR":
                env[key] = value
    try:
        listed = subprocess.run(
            [
                "git", "config", "--no-includes", "--file", "-", "-z",
                *(["--type=int"] if number else []), "--get-regexp", keys,
            ],
            cwd="/",
            input=data,
            capture_output=True,
            check=False,
            env=env,
            timeout=remaining,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if listed.returncode not in {0, 1}:
        return None
    records = (os.fsdecode(record).partition("\n") for record in listed.stdout.split(b"\0") if record)
    return [(key, value) for key, _, value in records]


def _object_id_digits(common_dir: Path) -> int | None:
    """How many digits an object id has in this repository; None when its configuration does not tell.

    As Git decides it: from the shared configuration alone, no include
    followed, by the last ``extensions.objectFormat`` in a repository of
    format version 1, the version being an integer in any of Git's spellings.
    Without any version, or with -1, Git ignores the extension; with version
    0 or one above 1, a version that is no integer, or a format it does not
    know, it refuses the repository.  Any other negative one it takes for 1.
    """
    try:
        config = read_plain_git_file(common_dir / "config", limit=_MAX_GIT_SOURCE_BYTES)
    except FileNotFoundError:
        return 40
    except OSError:
        return None
    if b"objectformat" not in config.lower():
        return 40  # a key is always spelled out: Git need not be asked
    listed = _config_values(config, _CONFIG_OBJECT_FORMAT)
    if not listed:
        return None if listed is None else 40
    versions = _config_values(config, _CONFIG_FORMAT_VERSION, number=True)
    formats = [value for _key, value in listed]
    if versions is None or not set(formats) <= set(_OBJECT_FORMAT_DIGITS):
        return None
    numbers = [int(value) for _key, value in versions]
    if any(abs(number) > _MAX_GIT_INT for number in numbers):
        return None
    version = numbers[-1] if numbers else -1
    if version == -1:
        return 40
    return _OBJECT_FORMAT_DIGITS[formats[-1]] if version <= 1 and version != 0 else None


def _head_refusal(git_dir: Path, common_dir: Path, digits: int | None) -> str | None:
    """Why it cannot be told which branch, if any, the HEAD in ``git_dir`` holds.

    Git lists a checkout whose HEAD it cannot resolve as one holding neither a
    branch nor a commit, and passes over a repository whose HEAD it cannot
    parse in favour of one further up.  A HEAD is told apart as naming a
    commit (detached) or a well-formed ref, and that ref as holding a commit
    or nothing yet (unborn, or packed).  A branch that only names another is
    listed under the other's name, so it refuses too.  The refs were proven
    plain before (``_ref_chain_refusal``); ``digits`` is ``_object_id_digits``.
    """
    if digits is None:
        return "unreadable_metadata: config"
    unknown = "unreadable_metadata: HEAD"

    def names_commit(path: Path) -> bool:
        return bool(re.match(rb"[0-9a-fA-F]{%d}(?:[ \t\r\n]|\Z)" % digits, read_plain_git_file(path)))

    try:
        if names_commit(git_dir / "HEAD"):
            return None
        ref = _symbolic_ref_target(git_dir / "HEAD")
        if ref is None or not _is_ref_name(ref):
            return unknown
        for base in dict.fromkeys((git_dir, common_dir)):
            if os.path.isdir(base / ref):
                continue
            try:
                if not names_commit(base / ref):
                    return f"{unknown} leads to {ref}, which names no commit"
            except (FileNotFoundError, NotADirectoryError):
                continue
    except OSError:
        return unknown
    return None


def _config_include_refusal(config: Path, protected_name, *, shared: bool, depth: int = 0) -> str | None:
    """Why the files ``config`` includes may not be opened by Git; every condition counts as met.

    Only the shared configuration may include anything, and only files
    ``_rule_file_refusal`` lets Git open.  A checkout's own configuration has
    no such use and refuses with any include.
    """
    refusal = f"unreadable_metadata: {config.name} include"
    try:
        data = read_plain_git_file(config, limit=_MAX_GIT_SOURCE_BYTES)
    except FileNotFoundError:
        return None
    except OSError:
        return f"unreadable_metadata: {config.name}"
    if b"include" not in data.lower():
        return None  # a section is always spelled out: Git need not be asked
    included = _config_values(data, _CONFIG_INCLUDE)
    if included == []:
        return None
    if included is None or not shared or depth >= 10:
        return refusal
    for _key, value in included:
        value = os.path.expanduser(value)
        if not value or value.startswith(("~", "%(")):
            return refusal
        try:
            target = _named_by_git(config.parent, value)
        except (OSError, ValueError):
            return refusal
        if _rule_file_refusal(target, protected_name) or _config_include_refusal(
            target, protected_name, shared=True, depth=depth + 1
        ):
            return refusal
    return None


def _main_checkout_refusal(git_dir: Path) -> str | None:
    """``_source_refusal`` for the main checkout's own files in ``git_dir``."""
    try:
        split_index = [name for name in os.listdir(git_dir) if name.startswith("sharedindex.")]
    except OSError:
        return "unreadable_metadata: git directory"
    refusals = (_source_refusal(git_dir, name) for name in (*_MAIN_CHECKOUT_SOURCES, *split_index))
    return next((refusal for refusal in refusals if refusal), None)


def _plain_object_directory(place: Path) -> bool:
    """Whether every entry of the object directory ``place`` is a directory or a file, none a symlink or a device.

    A hard link is no alias here: a clone on the same disk shares its objects
    so.  A directory unchanged since it was last seen is not read again; its
    change time moves with every entry made, renamed or removed.
    """
    metadata = place.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        return False
    identity = (metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_ctime_ns)
    if _PLAIN_OBJECT_DIRECTORIES.get(str(place)) == identity:
        return True
    with os.scandir(place) as entries:
        if not all(entry.is_dir(follow_symlinks=False) or entry.is_file(follow_symlinks=False) for entry in entries):
            return False
    if time.time_ns() - metadata.st_ctime_ns > 1_000_000_000:  # a later change cannot share this one's clock tick
        _PLAIN_OBJECT_DIRECTORIES[str(place)] = identity
    return True


def _object_source_refusal(objects: Path, protected_name, seen: set[str]) -> str | None:
    """Why Git may not look an object up in ``objects``, or in any store its ``info/alternates`` leads on to.

    An alternate obeys the same rule, and when it is the store of a repository
    that one's own sources do too: a fetch asks it for its refs.
    """
    if os.path.realpath(objects) in seen:
        return None
    seen.add(os.path.realpath(objects))
    unsafe = "unreadable_metadata: objects"
    pending = [objects]
    while pending:
        place = pending.pop()
        try:
            if not _plain_object_directory(place):
                return unsafe
            if place in {objects, objects / "info"}:
                pending.extend(Path(entry.path) for entry in os.scandir(place) if entry.is_dir(follow_symlinks=False))
        except FileNotFoundError:
            continue  # Git tidied it away
        except OSError:
            return unsafe
    unsafe = "unreadable_metadata: objects/info/alternates"
    try:
        listed = os.fsdecode(read_plain_git_file(objects / "info" / "alternates"))
    except FileNotFoundError:
        return None
    except OSError:
        return unsafe
    for line in listed.split("\n"):
        if not line or line.startswith("#"):
            continue
        try:
            store = _named_by_git(Path(os.path.realpath(objects)), line)
            if line.startswith('"') or _in_protected_location(store / "info", protected_name):
                return unsafe
            if not os.path.lexists(store):
                continue  # Git reports it and goes on without
            if _object_source_refusal(store, protected_name, seen):
                return unsafe
            if store.name == "objects" and os.path.isdir(store.parent / "refs"):
                owner = _registration_directories(store.parent, protected_name)
                if owner.refusal or owner.git_dir is None or owner.common_dir is None:
                    return unsafe
                if _checkout_source_refusal(owner.git_dir, owner.common_dir, protected_name, seen):
                    return unsafe
        except (OSError, RuntimeError, ValueError):
            return unsafe
    return None


def _checkout_source_refusal(git_dir: Path, common_dir: Path, protected_name, seen: set[str]) -> str | None:
    """``git_metadata_source_refusal`` for the checkout whose directories these are; ``seen`` object stores are judged."""
    return (
        (
            _tree_refusal(git_dir, "", skip=_UNOPENED_REGISTRATION_ENTRIES)
            if git_dir != common_dir
            else _main_checkout_refusal(git_dir)
        )
        or next((found for found in (_source_refusal(common_dir, name) for name in _SHARED_GIT_SOURCES) if found), None)
        or next((found for found in (_tree_refusal(common_dir, tree) for tree in _SHARED_GIT_TREES) if found), None)
        or _ref_chain_refusal((git_dir, common_dir), ["HEAD", *_loose_refs(common_dir)])
        or _head_refusal(git_dir, common_dir, _object_id_digits(common_dir))
        or _config_include_refusal(git_dir / "config.worktree", protected_name, shared=False)
        or _config_include_refusal(common_dir / "config", protected_name, shared=True)
        or _object_source_refusal(common_dir / "objects", protected_name, seen)
    )


def git_metadata_source_refusal(
    cwd: Path | str, *, prefixes: Iterable[str] | None = None, protected_paths: tuple[str, ...] = ()
) -> str | None:
    """Why no Git command may run in this checkout at all: what Git opens there first is not plainly its own.

    Git opens a checkout's link files, HEAD, configuration, index and sparse
    patterns before it can answer any question, and follows an alias in any
    of them, so asking Git whether they are safe would already read what an
    alias names.  This runs no Git in the checkout and decides from ``lstat``:
    everything in a linked checkout's registration directory but submodules
    and a parked merge stash, or the same files of a main checkout, and the
    shared files beside them -- every ref, remote description, graft and
    object store, alternates and the repositories they belong to included --
    must each be a plain file of its own under plain directories, or absent.
    Only link files, refs, alternates and configuration proven so are read,
    the latter for what it includes.  HEAD must also be told apart
    (``_head_refusal``): otherwise Git answers from another repository, or
    for no branch.  ``protected_paths`` extends the protected domain by the
    task's own, frozen or not.  None when there is no checkout to judge.

    The environment is part of the answer (``_environment_refusal``), so the
    commands that follow use the very directories judged here.  The user's
    and the system's own configuration are not judged: they belong to the
    host and are the same for every checkout.

    A command that reads the whole repository needs
    ``git_repository_source_refusal`` as well.
    """
    places = _git_directories(Path(cwd), prefixes, protected_paths)
    if places.refusal or places.git_dir is None or places.common_dir is None:
        return places.refusal
    return _checkout_source_refusal(
        places.git_dir,
        places.common_dir,
        lambda name: in_protected_body_domain(name, prefixes, frozen_paths=protected_paths),
        set(),
    )


def _registration_record_refusal(git_dir: Path, common_dir: Path, digits: int | None) -> str | None:
    """Why the registration in ``git_dir`` cannot be proven to appear in Git's listing for what it is.

    Git leaves out, without a word, one whose ``gitdir`` it cannot read or
    finds empty, and lists one whose HEAD it cannot resolve as holding no
    branch (``_head_refusal``); whoever counts the checkouts of a branch
    would then count too few.
    """
    try:
        git_registration_target(git_dir, read_plain_git_file(git_dir / "gitdir"))
    except (OSError, ValueError):
        return "unreadable_metadata: gitdir"
    return _head_refusal(git_dir, common_dir, digits)


def git_remote_place(url: str) -> tuple[str | None, str]:
    """``(directory, name)``: the path on this host Git opens for ``url``, if any, and the destination it names.

    As Git reads a remote's URL: anything with a scheme is percent-decoded, a
    ``file://`` one is this host's whatever host it names, and a colon before
    the first slash names another host.  ValueError when a remote helper would
    decide where it leads, or it names no path.
    """
    if re.match(r"[A-Za-z0-9+.-]*::", url):
        raise ValueError("a remote helper decides")
    scheme = re.match(r"([A-Za-z][A-Za-z0-9+.-]*)://", url)
    if scheme:
        head, rest = url[: scheme.end()], os.fsencode(url[scheme.end() :])
        # %00 stays as it is spelled; so does a % no two hexadecimal digits follow.
        decoded = os.fsdecode(
            re.sub(rb"%(?!00)([0-9A-Fa-f]{2})", lambda found: bytes([int(found.group(1), 16)]), rest)
        )
        if scheme.group(1) in _REMOTE_HOST_SCHEMES:
            return None, head + decoded
        if scheme.group(1) != "file":
            raise ValueError("a remote helper decides")
        _host, slash, path = decoded.partition("/")
        if not slash:
            raise ValueError("no path")
        return f"/{path}", f"/{path}"
    if ":" in url.partition("/")[0]:
        return None, url
    return url, url


def git_origin(cwd: Path) -> tuple[str | None, str | None]:
    """``(refusal, URL)`` Git answers for ``origin`` in ``cwd``, whose own sources were judged before.

    Neither when there is no origin, or no checkout to ask.  A repository Git
    itself refuses is no answer.
    """
    answer = _git_metadata(cwd, "remote", "get-url", "origin")
    if answer is not None and answer.returncode == 0:
        return None, os.fsdecode(answer.stdout).removesuffix("\n")
    if answer is not None and answer.returncode == 2:
        return None, None
    return (None if _git_directories(cwd) == _GitDirectories(None) else "unreadable_metadata: origin"), None


def git_origin_source_refusal(cwd: Path, *, protected_paths: tuple[str, ...] = ()) -> str | None:
    """Why Git may not open what the remotes of ``cwd`` lead to, when that is on this host.

    ``origin``, which a fetch opens, and every remote Git turns to by itself
    for an object it misses (a promisor), which any reading of history may.
    Where each leads is decided as Git does (``git_remote_place``) and judged
    before Git goes there; one whose destination another program decides
    refuses.  Asked of Git, whose own sources in ``cwd`` were judged before;
    that opens nothing at the remote.
    """
    refusal, url = git_origin(cwd)
    if refusal:
        return refusal
    listed = _git_metadata(cwd, "config", "-z", "--get-regexp", _CONFIG_REMOTE_PROGRAMS)
    if listed is None or listed.returncode not in {0, 1}:
        return None if _git_directories(cwd) == _GitDirectories(None) else "unreadable_metadata: origin"
    programs: set[tuple[str, str]] = set()
    remotes = {"origin": url}
    for record in listed.stdout.split(b"\0"):
        key, _, value = os.fsdecode(record).partition("\n")
        if key == "extensions.partialclone":
            remotes.setdefault(value, None)
        elif key:
            name, _, setting = key.removeprefix("remote.").rpartition(".")
            if setting in {"vcs", "uploadpack"}:
                programs.add((name, setting))
            elif setting == "partialclonefilter" or value.lower() not in {"false", "no", "off", "0"}:
                remotes.setdefault(name, None)
    for name, url in remotes.items():
        unsafe = f"unreadable_metadata: {'origin' if name == 'origin' else f'remote {name}'}"
        if name != "origin":
            answer = _git_metadata(cwd, "remote", "get-url", name)
            if answer is None or answer.returncode != 0:
                return unsafe
            url = os.fsdecode(answer.stdout).removesuffix("\n")
        if url is None:
            continue  # no origin: nothing is fetched
        try:
            place, _name = git_remote_place(url)
        except ValueError:
            return unsafe
        if (name, "vcs") in programs or (place is not None and (name, "uploadpack") in programs):
            return unsafe
        if place is not None and _remote_directory_refusal(cwd, place, protected_paths):
            return unsafe
    return None


def _remote_directory_refusal(cwd: Path, place: str, protected_paths: tuple[str, ...]) -> str | None:
    """Why Git may not open the repository, link file or bundle at ``place``, or beside it as ``.git``; None when absent."""
    base = Path(os.path.realpath(cwd))
    if not place.startswith(("/", "~")):  # Git leaves for the top of the checkout first
        found = _git_metadata_path(cwd, "rev-parse", "--show-toplevel") or _git_metadata_path(
            cwd, "rev-parse", "--absolute-git-dir"
        )
        if found is None:
            return "unreadable_metadata: git directory"
        base = found
    spellings = [place]
    if place.startswith("~"):  # a bundle of that very name, or a home directory
        spellings.append(os.path.expanduser(place))
    for spelled in [found for name in spellings for found in (name, f"{name.rstrip('/')}.git") if found != ".git"]:
        try:
            target = _named_by_git(base, spelled)
        except (OSError, ValueError):
            return "it does not name one place"
        refusal = (
            git_metadata_source_refusal(target, protected_paths=protected_paths)
            if os.path.isdir(target)
            else _rule_file_refusal(
                target, lambda name: in_protected_body_domain(name, frozen_paths=protected_paths)
            )
        )
        if refusal:
            return refusal
    return None


def git_repository_source_refusal(cwd: Path | str, *, protected_paths: tuple[str, ...] = ()) -> str | None:
    """Why no command that reads the whole repository -- a fetch, a worktree listing -- may run in ``cwd``.

    Beyond what ``git_metadata_source_refusal`` covers for ``cwd`` itself,
    such a command appends to the reflogs and ``FETCH_HEAD``, opens an origin
    on this host, and reads the registration directory of every checkout,
    whoever owns it: ``gitdir``, ``commondir`` and HEAD each time, the index
    and reflogs too when Git also collects garbage.  A registration that is
    there but cannot be proven to be listed for what it is
    (``_registration_record_refusal``) refuses as well.  All of it, and the
    main checkout's own files when ``cwd`` is a linked one, obeys the same
    rule here, without running Git until everything it opens has passed.
    """
    refusal = git_metadata_source_refusal(cwd, protected_paths=protected_paths)
    if refusal:
        return f"{cwd}: {refusal}"
    _refusal, git_dir, common_dir = _git_directories(Path(cwd), None, protected_paths)
    if git_dir is None or common_dir is None:
        return None

    def protected_name(name: str) -> bool:
        return in_protected_body_domain(name, frozen_paths=protected_paths)

    digits = _object_id_digits(common_dir)
    refusal = (
        _main_checkout_refusal(common_dir)
        or _ref_chain_refusal((common_dir,), ["HEAD"])
        or _head_refusal(common_dir, common_dir, digits)
        or _tree_refusal(common_dir, "logs")
        or _source_refusal(common_dir, "worktrees")
    )
    if refusal:
        return f"{common_dir}: {refusal}"
    try:
        registrations = sorted(os.listdir(common_dir / "worktrees"))
    except FileNotFoundError:
        registrations = []
    except OSError:
        return f"{common_dir}: unreadable_metadata: worktrees"
    for name in registrations:
        git_dir = common_dir / "worktrees" / name
        try:
            kind = stat.S_IFMT(git_dir.lstat().st_mode)
            if kind == stat.S_IFREG or (kind == stat.S_IFDIR and not os.listdir(git_dir)):
                continue  # a file, or the empty directory a removal left: no registration to find
        except FileNotFoundError:
            continue  # removed since it was listed
        except OSError:
            return f"{git_dir}: unreadable_metadata: git directory"
        refusal = (
            _registration_directories(git_dir, protected_name).refusal
            or _tree_refusal(git_dir, "", skip=_UNOPENED_REGISTRATION_ENTRIES)
            or _ref_chain_refusal((git_dir, common_dir), ["HEAD", *_loose_refs(git_dir)])
            or _registration_record_refusal(git_dir, common_dir, digits)
        )
        if refusal and os.path.lexists(git_dir):
            return f"{git_dir}: {refusal}"
    refusal = git_origin_source_refusal(Path(cwd), protected_paths=protected_paths)
    return f"{cwd}: {refusal}" if refusal else None


def _sparse_patterns(
    cwd: Path,
    *,
    prefixes: Iterable[str] | None = None,
    frozen_paths: tuple[str, ...] = (),
) -> list[str] | None:
    """Read ``info/sparse-checkout`` safely using ``dir_fd`` and ``O_NOFOLLOW`` checks.

    The location comes from ``_git_directories``, never from Git, and the file
    must be a regular single-link file before a byte is read. Returns ``[]``
    only when ``info`` or ``info/sparse-checkout`` is genuinely absent, and ``None`` for any unsafe or unreadable metadata.
    """
    _refusal, git_dir, common_dir = _git_directories(cwd, prefixes, frozen_paths)
    if git_dir is None or common_dir is None:
        return None
    rel_git = git_dir.relative_to(common_dir)
    try:
        common_stat = os.lstat(common_dir)
    except OSError:
        return None
    if stat.S_ISLNK(common_stat.st_mode) or not stat.S_ISDIR(common_stat.st_mode):
        return None
    try:
        dir_fd = os.open(common_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        try:
            root_stat = os.fstat(dir_fd)
        except OSError:
            return None
        if not stat.S_ISDIR(root_stat.st_mode) or (root_stat.st_dev, root_stat.st_ino) != (
            common_stat.st_dev,
            common_stat.st_ino,
        ):
            return None
        for part in (*rel_git.parts, "info"):
            try:
                part_stat = os.lstat(part, dir_fd=dir_fd)
            except FileNotFoundError:
                return [] if part == "info" else None
            except OSError:
                return None
            if stat.S_ISLNK(part_stat.st_mode) or not stat.S_ISDIR(part_stat.st_mode):
                return None
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            except OSError:
                return None
            try:
                next_stat = os.fstat(next_fd)
            except OSError:
                os.close(next_fd)
                return None
            if not stat.S_ISDIR(next_stat.st_mode) or (next_stat.st_dev, next_stat.st_ino) != (
                part_stat.st_dev,
                part_stat.st_ino,
            ):
                os.close(next_fd)
                return None
            os.close(dir_fd)
            dir_fd = next_fd
        try:
            pre = os.lstat("sparse-checkout", dir_fd=dir_fd)
        except FileNotFoundError:
            return []
        except OSError:
            return None
        if (
            stat.S_ISLNK(pre.st_mode)
            or not stat.S_ISREG(pre.st_mode)
            or pre.st_nlink != 1
            or pre.st_size > _MAX_SPARSE_PATTERNS_BYTES
        ):
            return None
        try:
            fd = os.open("sparse-checkout", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError:
            return None
        try:
            try:
                post = os.fstat(fd)
            except OSError:
                return None
            if (
                not stat.S_ISREG(post.st_mode)
                or post.st_nlink != 1
                or (post.st_dev, post.st_ino) != (pre.st_dev, pre.st_ino)
                or post.st_size > _MAX_SPARSE_PATTERNS_BYTES
            ):
                return None
            chunks: list[bytes] = []
            total = 0
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    return None
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_SPARSE_PATTERNS_BYTES:
                    return None
                chunks.append(chunk)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    try:
        text = b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        return None
    # Git ignores empty lines, including the leading newline added by actions/checkout.
    # Keep every character of nonempty patterns, including embedded spaces.
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return [line for line in normalized.split("\n") if line]


def install_protected_body_sparse(
    worktree_path: Path | str, prefixes: Iterable[str] | None = None, *, frozen_paths: tuple[str, ...] = (),
) -> str | None:
    """Exclude the domain from a registered, not yet materialized worktree.

    Returns why it could not.  An index that already holds entries means files
    may already be on disk; changing the patterns then would delete them, so it
    is refused rather than repaired.
    """
    root = Path(worktree_path)
    listed = _git_metadata(root, "ls-files", "-z", "--cached")
    if listed is None or listed.returncode != 0:
        return "unreadable_metadata: index"
    if listed.stdout:
        return "already_materialized: sparse exclusion must precede the first checkout"
    patterns = "".join(f"{pattern}\n" for pattern in protected_body_sparse_patterns(prefixes, frozen_paths=frozen_paths))
    try:
        proc = subprocess.run(
            ["git", "sparse-checkout", "set", "--no-cone", "--stdin"],
            cwd=root,
            input=patterns.encode("utf-8"),
            capture_output=True,
            check=False,
        )
    except (OSError, ValueError) as error:
        return f"sparse_exclusion_failed: {error}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
        return f"sparse_exclusion_failed: {detail}"
    return None


#: The sparse exclusion refusals a lease may answer by rebuilding the checkout
#: (``drifted_checkout_loss_refusal``): the sparse patterns no longer equal the
#: domain's, or sparse checkout itself was disabled while all required sparse
#: and worktree metadata remains readable, cone mode is off, and every
#: protected body is still absent.
SPARSE_PATTERN_DRIFT = "protected_body_not_excluded: sparse patterns differ from the protected body domain"
SPARSE_CHECKOUT_DISABLED = "protected_body_not_excluded: sparse checkout is not enabled"
REBUILDABLE_SPARSE_REFUSALS: frozenset[str] = frozenset({
    SPARSE_PATTERN_DRIFT,
    SPARSE_CHECKOUT_DISABLED,
})


class _UntrackedScan(NamedTuple):
    """Untracked entries found without spawning Git or opening any file."""

    entries: list[str]
    unsafe_nested_git: list[str]


def _scan_untracked_worktree(
    root: Path,
    indexed_paths: set[str] | frozenset[str],
    *,
    submodule_paths: set[str] | frozenset[str] = frozenset(),
    descend_nested_repos: bool = False,
) -> _UntrackedScan | None:
    """List untracked worktree entries using ``dir_fd`` and ``lstat`` only.

    Git 2.43.0 probes untracked directories for nested repositories during
    ``git ls-files --others`` by opening and reading ``.git`` files even when
    ``--exclude-standard`` is omitted.  Walking the directory tree directly
    avoids opening any file (including nested ``.git`` entries) and never
    follows symlinks.  Returns ``None`` on any unreadable or unsafe directory
    metadata so callers fail closed.
    """
    try:
        root_stat = os.lstat(root)
    except OSError:
        return None
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        return None
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    untracked: list[str] = []
    unsafe_nested_git: list[str] = []

    def _walk(rel_dir: str, dir_fd: int) -> bool:
        try:
            with os.scandir(dir_fd) as it:
                names = sorted(entry.name for entry in it)
        except OSError:
            return False
        if rel_dir and ".git" in names:
            try:
                git_stat = os.lstat(".git", dir_fd=dir_fd)
            except OSError:
                return False
            untracked.append(f"{rel_dir}/")
            if not stat.S_ISDIR(git_stat.st_mode):
                unsafe_nested_git.append(f"{rel_dir}/.git")
            if not descend_nested_repos:
                return True
        for name in names:
            if name == ".git":
                continue
            rel_path = f"{rel_dir}/{name}" if rel_dir else name
            try:
                entry_stat = os.lstat(name, dir_fd=dir_fd)
            except OSError:
                return False
            if stat.S_ISDIR(entry_stat.st_mode):
                if rel_path in submodule_paths:
                    continue
                try:
                    child_fd = os.open(
                        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
                    )
                except OSError:
                    return False
                try:
                    try:
                        child_stat = os.fstat(child_fd)
                    except OSError:
                        return False
                    if not stat.S_ISDIR(child_stat.st_mode) or (
                        child_stat.st_dev,
                        child_stat.st_ino,
                    ) != (entry_stat.st_dev, entry_stat.st_ino):
                        return False
                    if not _walk(rel_path, child_fd):
                        return False
                finally:
                    os.close(child_fd)
            elif rel_path not in indexed_paths or rel_path in submodule_paths:
                untracked.append(rel_path)
        return True

    try:
        try:
            opened_stat = os.fstat(root_fd)
        except OSError:
            return None
        if not stat.S_ISDIR(opened_stat.st_mode) or (
            opened_stat.st_dev,
            opened_stat.st_ino,
        ) != (root_stat.st_dev, root_stat.st_ino):
            return None
        try:
            ok = _walk("", root_fd)
        except RecursionError:
            return None
        if not ok:
            return None
    finally:
        os.close(root_fd)
    return _UntrackedScan(entries=sorted(untracked), unsafe_nested_git=sorted(unsafe_nested_git))


def _nested_checkout_refusal(
    root: Path,
    submodules: Iterable[str],
    untracked: Iterable[str],
    prefixes: tuple[str, ...],
    source_paths: tuple[str, ...],
) -> str | None:
    """Why status in ``root`` may not enter a repository inside it: a populated submodule, or an untracked one.

    Git takes the ``.git`` right there, never one further up, follows it, and
    runs status of its own in a submodule.  Its sources obey
    ``git_metadata_source_refusal``, and a submodule must also be the checkout
    at that very place and hold no protected body
    (``protected_body_checkout_refusal``, which goes on to the submodules
    inside).  One that is not populated is not entered.
    """
    outer = _git_directories(root, prefixes, source_paths)
    submodules = set(submodules)
    for path in sorted(submodules | set(untracked)):
        place = root / path
        kind = "submodule" if path in submodules else "nested repository"
        unproven = f"unreadable_metadata: {kind} {path}"
        try:
            if any(stat.S_ISLNK((root / name).lstat().st_mode) for name in (*_ancestors(path), path)):
                return unproven
            (place / ".git").lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return unproven
        inner = _git_directories(place, prefixes, source_paths)
        if kind == "submodule" and (inner.git_dir is None or inner.git_dir == outer.git_dir):
            return unproven
        refusal = git_metadata_source_refusal(place, prefixes=prefixes, protected_paths=source_paths)
        if not refusal and kind == "submodule":
            if _git_metadata_path(place, "rev-parse", "--show-toplevel") != place.resolve():
                return unproven
            refusal = protected_body_checkout_refusal(place, prefixes=prefixes, source_paths=source_paths)
        if refusal:
            return f"{unproven}: {refusal}"
    return None


def protected_body_checkout_refusal(
    worktree_path: Path | str,
    *,
    prefixes: Iterable[str] | None = None,
    require_sparse: bool = False,
    target: str | None = None,
    frozen_paths: tuple[str, ...] = (),
    source_paths: tuple[str, ...] = (),
) -> str | None:
    """Why status, hashing, copying, or checking ``target`` out could touch a domain body here.

    Runs before any of them, from configuration, index flags, untracked names
    and ``lstat`` only, and asks Git nothing until
    ``git_metadata_source_refusal`` let it open those sources.  HEAD and the
    index are read as a union: once either tracks a domain entry (or ``require_sparse`` is set), the worktree must
    carry exactly the domain's sparse patterns, HEAD and the index must record
    the same (mode, object) at every domain path, and every such entry must be
    skip-worktree and absent from disk.  Untracked entries are scanned via
    ``dir_fd``/``lstat`` without spawning ``git ls-files --others`` or opening
    any file (including nested ``.git`` files or ``.gitignore``); any untracked
    domain entry refuses, whatever its kind, and non-directory nested ``.git``
    entries refuse as unreadable metadata.  An unreadable answer refuses; it
    is never read as "nothing there".  When ``core.sparseCheckout`` is not
    ``true``, the remaining sparse metadata and all protected-body checks
    still run so ``SPARSE_CHECKOUT_DISABLED`` is only returned when cone mode
    is off, required metadata is readable, and every protected body is absent.

    ``target`` is a commit about to be checked out or merged here.  Its domain
    entries, read from tree objects only, need the same exclusion already in
    place, so a checkout without one is refused before Git writes anything,
    even when it holds no domain entry yet.

    Status enters every populated submodule and asks an untracked repository
    for its HEAD, so those are held to the same rules first
    (``_nested_checkout_refusal``).  ``source_paths`` are the task's protected
    paths, frozen or not: what Git may not open as a source of its own.
    """
    prefixes = _domain_prefixes(prefixes)
    root = Path(worktree_path)
    source_paths = tuple(dict.fromkeys((*frozen_paths, *source_paths)))
    unsafe_source = git_metadata_source_refusal(root, prefixes=prefixes, protected_paths=source_paths)
    if unsafe_source:
        return unsafe_source
    listed = _git_metadata(root, "ls-files", "-z", "-t", "--stage")
    if listed is None or listed.returncode != 0:
        return "unreadable_metadata: index"
    all_indexed: set[str] = set()
    submodule_paths: set[str] = set()
    indexed: dict[str, list[tuple[str, str, str, str]]] = {}
    for record in listed.stdout.split(b"\0"):
        if not record:
            continue
        header, _, name = record.partition(b"\t")
        fields = header.decode("ascii", "replace").split()
        if len(fields) != 4:
            return "unreadable_metadata: index"
        path = os.fsdecode(name)
        tag, mode, object_id, stage = fields
        all_indexed.add(path)
        if mode == "160000":
            submodule_paths.add(path)
        if in_protected_body_domain(path, prefixes, frozen_paths=frozen_paths):
            indexed.setdefault(path, []).append((tag, mode, object_id, stage))
    tracked: dict[str, tuple[str, str]] = {}
    born = _git_metadata(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if born is None:
        return "unreadable_metadata: HEAD"
    if born.returncode == 0:
        listing = protected_body_tree_entries(root, born.stdout.decode("ascii", "replace").strip(), prefixes, frozen_paths=frozen_paths)
        if listing is None:
            return "unreadable_metadata: HEAD tree"
        tracked = {path: (mode, object_id) for mode, object_id, path in listing}
    incoming: tuple[tuple[str, str, str], ...] = ()
    if target is not None:
        incoming = protected_body_tree_entries(root, target, prefixes, frozen_paths=frozen_paths)
        if incoming is None:
            return "unreadable_metadata: target tree"
    sparse_disabled = False
    if indexed or tracked or incoming or require_sparse:
        sparse_enabled = _git_flag(root, "core.sparseCheckout")
        if sparse_enabled is None:
            return "unreadable_metadata: core.sparseCheckout"
        sparse_disabled = sparse_enabled != "true"
        sparse_cone = _git_flag(root, "core.sparseCheckoutCone")
        if sparse_cone is None:
            return "unreadable_metadata: core.sparseCheckoutCone"
        if sparse_cone != "false":
            return "protected_body_not_excluded: sparse checkout is in cone mode"
        patterns = _sparse_patterns(root, prefixes=prefixes, frozen_paths=frozen_paths)
        if patterns is None:
            return "unreadable_metadata: sparse patterns"
        if not sparse_disabled and patterns != list(protected_body_sparse_patterns(prefixes, frozen_paths=frozen_paths)):
            return SPARSE_PATTERN_DRIFT
    body_refusal: str | None = None
    for path in sorted(set(indexed) | set(tracked)):
        stages = indexed.get(path, [])
        if not stages:
            if body_refusal is None:
                body_refusal = f"protected_body_drift: {path} is in HEAD but not in the index"
            continue
        if len(stages) != 1 or stages[0][3] != "0":
            if body_refusal is None:
                body_refusal = f"protected_body_drift: {path} is unmerged in the index"
            continue
        tag, mode, object_id, _stage = stages[0]
        if path not in tracked:
            if body_refusal is None:
                body_refusal = f"protected_body_drift: {path} is in the index but not in HEAD"
            continue
        if (mode, object_id) != tracked[path]:
            if body_refusal is None:
                body_refusal = f"protected_body_drift: {path} differs between HEAD and the index"
            continue
        if tag != "S":
            if body_refusal is None:
                body_refusal = f"protected_body_materialized: {path} is not skip-worktree ({tag})"
            continue
        for candidate in [*_ancestors(path), path]:
            try:
                metadata = (root / candidate).lstat()
            except (FileNotFoundError, NotADirectoryError):
                break
            except OSError:
                return f"unreadable_metadata: worktree {candidate}"
            if candidate == path:
                if body_refusal is None:
                    body_refusal = f"protected_body_present: {path}"
                break
            if stat.S_ISLNK(metadata.st_mode):
                if body_refusal is None:
                    body_refusal = f"protected_body_present: {candidate} is a symlink above {path}"
                break
            if not stat.S_ISDIR(metadata.st_mode):
                break
    # Walk via dir_fd/lstat instead of ``git ls-files --others`` so no nested
    # ``.git`` file or ``.gitignore`` is ever opened by a Git subprocess.
    scan = _scan_untracked_worktree(
        root,
        all_indexed,
        submodule_paths=submodule_paths,
        descend_nested_repos=True,
    )
    if scan is None:
        return "unreadable_metadata: untracked entries"
    if body_refusal is None:
        for path in scan.entries:
            if in_protected_body_domain(path, prefixes, frozen_paths=frozen_paths):
                body_refusal = f"protected_body_present: {path} is untracked domain content"
                break
    if body_refusal is None and scan.unsafe_nested_git:
        return "unreadable_metadata: untracked entries"
    if body_refusal is None:
        nested_refusal = _nested_checkout_refusal(
            root, submodule_paths, [path[:-1] for path in scan.entries if path.endswith("/")], prefixes, source_paths
        )
        if nested_refusal:
            return nested_refusal
    if body_refusal is not None:
        return f"{SPARSE_CHECKOUT_DISABLED}; {body_refusal}" if sparse_disabled else body_refusal
    if sparse_disabled:
        return SPARSE_CHECKOUT_DISABLED
    return None


_INDEX_DEBUG_LINES = 5  # ctime, mtime, dev+ino, uid+gid, size+flags: ``ls-files --debug``
_U32 = 1 << 32


def _index_entries_with_stat(cwd: Path) -> list[tuple[str, str, str, str, str, dict[str, int]]] | None:
    """``(tag, mode, object, stage, path, stat)`` for every index entry; None when unreadable.

    The recorded stat data is what Git itself compares ``lstat`` against
    before it would ever hash a working file.
    """
    proc = _git_metadata(cwd, "ls-files", "-z", "-v", "--stage", "--debug")
    if proc is None or proc.returncode != 0:
        return None
    chunks = proc.stdout.split(b"\0")
    entries: list[tuple[str, str, str, str, str, dict[str, int]]] = []
    header = chunks[0]
    for chunk in chunks[1:]:
        lines = chunk.split(b"\n", _INDEX_DEBUG_LINES)
        if len(lines) != _INDEX_DEBUG_LINES + 1:
            return None
        meta, _, name = header.partition(b"\t")
        fields = meta.decode("ascii", "replace").split()
        if len(fields) != 4 or not name:
            return None
        stat_data: dict[str, int] = {}
        try:
            for line in lines[:_INDEX_DEBUG_LINES]:
                for item in line.decode("ascii").strip().split("\t"):
                    key, _, value = item.partition(": ")
                    if key in {"ctime", "mtime"}:
                        seconds, _, nanos = value.partition(":")
                        stat_data[key] = int(seconds)
                        stat_data[f"{key}_ns"] = int(nanos)
                    elif key == "flags":
                        stat_data[key] = int(value, 16)
                    else:
                        stat_data[key] = int(value)
        except (UnicodeDecodeError, ValueError):
            return None
        if not {"ctime", "mtime", "ino", "uid", "gid", "size"} <= stat_data.keys():
            return None
        entries.append((*fields, os.fsdecode(name), stat_data))  # type: ignore[arg-type]
        header = lines[_INDEX_DEBUG_LINES]
    if header:
        return None
    return entries


def _stat_matches_index(metadata: os.stat_result, mode: str, recorded: dict[str, int], index_mtime_ns: int) -> bool:
    """Whether ``lstat`` alone proves this working file is what the index recorded.

    A racily clean entry (written no earlier than the index itself) is never
    proven here: Git would have to hash it, and that is a content read.  Nor
    is an entry recorded without nanoseconds: whole seconds cannot exclude a
    same-size change within the second the entry was recorded in.
    """
    if mode == "120000":
        kind_ok = stat.S_ISLNK(metadata.st_mode)
    else:
        kind_ok = stat.S_ISREG(metadata.st_mode) and bool(metadata.st_mode & 0o100) == (mode == "100755")
    if not kind_ok:
        return False
    for key, value in (("mtime", metadata.st_mtime_ns), ("ctime", metadata.st_ctime_ns)):
        if recorded[key] != (value // 1_000_000_000) % _U32:
            return False
        # An index written without nanoseconds records 0 for all of them; so
        # does a file stamped at exactly a whole second, refused alike.
        if not recorded[f"{key}_ns"] or recorded[f"{key}_ns"] != value % 1_000_000_000:
            return False
    if (
        recorded["size"] != metadata.st_size % _U32
        or recorded["ino"] != metadata.st_ino % _U32
        or recorded["uid"] != metadata.st_uid % _U32
        or recorded["gid"] != metadata.st_gid % _U32
    ):
        return False
    entry_mtime_ns = recorded["mtime"] * 1_000_000_000 + recorded["mtime_ns"]
    return entry_mtime_ns < index_mtime_ns


#: The lock beside the status file (``scripts/ai_status.py``) and the runtime locks in ``.orchestrator/``.
_RUNTIME_LOCK_NAME = re.compile(r"ai-status\.json\.lock|\.orchestrator/[^/]+\.lock")

#: The ``lstat`` fields a lease records for each seed it wrote (``seed_file_metadata``).
_SEED_STAT_FIELDS = ("st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")


def seed_file_metadata(metadata: os.stat_result) -> dict[str, int]:
    """What a lease records of one seed file it just wrote, to know it again unread."""
    return {field.removeprefix("st_"): int(getattr(metadata, field)) for field in _SEED_STAT_FIELDS}


def _seed_entry_proven(
    root: Path,
    path: str,
    metadata: os.stat_result,
    records: Mapping[str, object] | None,
    hashes: Mapping[str, str],
    generated: Mapping[str, bytes],
) -> bool:
    """Whether this untracked file is still exactly what the orchestrator wrote there.

    * A lease that records seed metadata names the file with the ``lstat`` it
      had once written: inode, size, mtime and ctime, to the nanosecond.  Any
      later write changes ctime, which no writer can set back, so a rewrite
      in the lease's own second is told apart without reading a byte.  Such a
      lease proves its seeds this way only: a seed it did not record is unproven.
    * An older lease recorded only the hash of each seed it wrote
      (``materialized_source_manifest``); the file must still hash to it.
    * A generated file holds exactly the bytes the orchestrator generates.
    """
    if records is not None and path in records:
        recorded = records[path]
        return isinstance(recorded, Mapping) and all(
            recorded.get(field.removeprefix("st_")) == getattr(metadata, field) for field in _SEED_STAT_FIELDS
        )
    try:
        if records is None and path in hashes:
            return hashlib.sha256((root / path).read_bytes()).hexdigest() == hashes[path]
        if path in generated:
            return metadata.st_size == len(generated[path]) and (root / path).read_bytes() == generated[path]
    except OSError:
        return False
    return False


def _rule_file_refusal(path: Path, protected_name) -> str | None:
    """Why Git may not open the ignore rules at ``path``; None when it may.

    Absent, or a regular file of its own: no symlink, no second hard link,
    and no trailing part of its real path a name ``protected_name`` refuses,
    whichever checkout it lies in.  ``lstat`` only.
    """
    try:
        real = path.parent.resolve() / path.name
        metadata = real.lstat()
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError, ValueError):
        return "its metadata cannot be read"
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        return "it is not a regular file of its own"
    if _in_protected_location(real, protected_name):
        return "it names protected content"
    return None


def _exclude_sources(root: Path, protected_name) -> tuple[str | None, Path | None]:
    """``(refusal, excludes file)``: the rule files Git reads besides every ``.gitignore``, judged.

    The repository's ``info/exclude`` and ``core.excludesFile`` (or its XDG
    default) pass ``_rule_file_refusal`` before Git may open either, and the
    excludes file judged is the one handed to Git by exact path.
    """
    # Not ``--path-format=absolute``: that resolves a symlink, and the link itself is what is judged.
    exclude = _git_metadata(root, "rev-parse", "--git-path", "info/exclude")
    configured = _git_metadata(root, "config", "--type=path", "--get", "core.excludesFile")
    if exclude is None or exclude.returncode != 0 or configured is None or configured.returncode not in {0, 1}:
        return "rebuild_refused: unreadable_metadata: exclude sources", None
    sources = [Path(os.path.abspath(root / os.fsdecode(exclude.stdout).strip()))]
    if configured.returncode == 0:
        sources.append(Path(os.fsdecode(configured.stdout).strip()))
    elif os.environ.get("XDG_CONFIG_HOME"):
        sources.append(Path(os.environ["XDG_CONFIG_HOME"]) / "git" / "ignore")
    elif os.environ.get("HOME"):
        sources.append(Path(os.environ["HOME"]) / ".config" / "git" / "ignore")
    for source in sources:
        if not source.is_absolute():
            return f"rebuild_refused: exclude rules {source} cannot be located", None
        why = _rule_file_refusal(source, protected_name)
        if why:
            return f"rebuild_refused: exclude rules {source} may not be read: {why}", None
    return None, (sources[1] if len(sources) > 1 else None)


def _ignored_untracked_entries(
    root: Path,
    paths: Iterable[str],
    tracked: Iterable[str],
    protected_name,
) -> tuple[str | None, dict[str, str]]:
    """``(refusal, {path: the ignored entry it lies in})`` for untracked ``paths``.

    Git's own answer (``check-ignore``), asked one directory level at a time
    from the top, so a directory Git ignores is one answer for everything in
    it and the ignore files inside it are never opened.  Every rule file Git
    may open -- the ``.gitignore`` of each directory asked about, tracked or
    not, and the repository's and the user's exclude files -- first passes
    ``_rule_file_refusal``; one that does not refuses the whole question.
    """
    tracked = set(tracked)
    pending = sorted(set(paths))
    found: dict[str, str] = {}
    if not pending:
        return None, found
    refusal, excludes_file = _exclude_sources(root, protected_name)
    if refusal:
        return refusal, {}
    depth = 0
    while pending:
        depth += 1
        level = sorted({"/".join(path.split("/")[:depth]) for path in pending})
        for directory in sorted({name.rpartition("/")[0] for name in level}):
            rules = f"{directory}/.gitignore" if directory else ".gitignore"
            why = "it names protected content" if protected_name(rules) else None
            if not why and os.path.lexists(root / rules) and not is_safe_context_destination(root, rules):
                why = "it is not a regular file of its own"
            why = why or _rule_file_refusal(root.resolve() / rules, protected_name)
            if why:
                return f"rebuild_refused: ignore rules {rules} may not be read: {why}", {}
        # ``./`` keeps each name the literal path judged above: Git reads a
        # leading ``:`` as pathspec magic naming some other path and rules.
        proc = _git_metadata_input(
            root, b"\0".join(os.fsencode(f"./{name}") for name in level) + b"\0", excludes_file
        )
        if proc is None or proc.returncode not in {0, 1}:
            return "rebuild_refused: unreadable_metadata: ignore rules", {}
        ignored = {os.fsdecode(name).removeprefix("./") for name in proc.stdout.split(b"\0") if name}
        remaining = []
        for path in pending:
            entry = "/".join(path.split("/")[:depth])
            if entry in ignored:
                found[path] = entry
            elif entry != path:
                remaining.append(path)
        pending = remaining
    return None, found


def _git_metadata_input(
    cwd: Path, names: bytes, excludes_file: Path | None
) -> subprocess.CompletedProcess[bytes] | None:
    """Which of these NUL-separated names Git ignores; it opens ignore files only, never the names.

    ``excludes_file`` is the one ``_exclude_sources`` judged, or None for none at all.
    """
    deadline, env_overrides = _GIT_METADATA_CONTROLS.get()
    remaining = _remaining_metadata_timeout(deadline)
    if remaining is not None and remaining <= 0:
        return None
    pinned = str(excludes_file) if excludes_file is not None else os.devnull
    try:
        return subprocess.run(
            ["git", "-c", f"core.excludesFile={pinned}", "check-ignore", "--no-index", "--stdin", "-z"],
            cwd=cwd,
            input=names,
            capture_output=True,
            check=False,
            env={**os.environ, **env_overrides} if env_overrides else None,
            timeout=remaining,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


class DriftedCheckoutProof(NamedTuple):
    """``drifted_checkout_loss_refusal``'s answer."""

    refusal: str | None
    head: str | None = None
    #: Each entry Git ignores, with how many files it holds; they go with the old checkout.
    ignored: dict[str, int] = {}


def drifted_checkout_loss_refusal(
    worktree_path: Path | str,
    branch: str,
    *,
    materialized_paths: Iterable[object] | None = None,
    seed_records: Mapping[str, object] | None = None,
    seed_hashes: Mapping[str, str] | None = None,
    generated: Mapping[str, bytes] | None = None,
    prefixes: Iterable[str] | None = None,
    protected_paths: tuple[str, ...] = (),
    frozen_paths: tuple[str, ...] = (),
) -> DriftedCheckoutProof:
    """Why replacing this checkout could lose work, or the HEAD it may be replaced at.

    Asked only of a checkout refused with one of ``REBUILDABLE_SPARSE_REFUSALS``
    (``SPARSE_PATTERN_DRIFT`` or ``SPARSE_CHECKOUT_DISABLED``): its sparse
    exclusion is no longer active or no longer matches the domain's, so status,
    diff and every other
    reader that may hash a working file stay off it.  Everything here is
    metadata -- refs, the index with its recorded ``lstat`` data, tree
    objects, untracked names and the ignore rules outside every protected
    name (and the bytes of an orchestrator seed or generated file, never of a
    tracked or protected one) -- and the answer is "nothing to lose" only when
    every question has a positive answer:

    * HEAD is attached to ``branch``, and the branch is exactly the commit
      last fetched as ``origin/<branch>`` (pushed, nothing local beyond it);
    * the index is unlocked, fully merged, carries no assume-unchanged entry
      and records exactly HEAD's tree;
    * every skip-worktree entry is absent from disk, and every other entry's
      ``lstat`` equals what the index recorded and is not racily clean.  A
      mismatch refuses, inside the domain or out: settling it would take
      reading the file, and no tracked file is opened here;
    * no untracked entry, ignored or not, is of the domain or of the task's
      own ``protected_paths``;
    * every untracked entry the orchestrator writes -- a seed the lease names
      (``materialized_paths`` or ``seed_records``) or a ``generated`` file --
      is still what it wrote (``_seed_entry_proven``);
    * every other untracked entry is ignored by Git, or an empty runtime lock.
      Nothing is discarded: the replaced checkout is kept whole, so what Git
      ignores goes with it and is reported in ``ignored``.  What Git does not
      ignore is a file somebody meant to keep, and refuses.

    Anything unreadable refuses with the question that could not be answered.
    """
    prefixes = _domain_prefixes(prefixes)
    root = Path(worktree_path)

    def in_domain(path: str) -> bool:
        return in_protected_body_domain(path, prefixes, frozen_paths=frozen_paths)

    attached = _git_metadata(root, "symbolic-ref", "--quiet", "HEAD")
    if attached is None or attached.returncode != 0:
        return DriftedCheckoutProof("rebuild_refused: HEAD is not attached to a branch")
    if attached.stdout.decode("utf-8", "replace").strip() != f"refs/heads/{branch}":
        return DriftedCheckoutProof(f"rebuild_refused: HEAD is not attached to {branch}")
    heads: dict[str, str | None] = {}
    for label, ref in (("HEAD", "HEAD"), ("branch", f"refs/heads/{branch}"), ("pushed", f"refs/remotes/origin/{branch}")):
        proc = _git_metadata(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if proc is None or proc.returncode not in {0, 1}:
            return DriftedCheckoutProof(f"rebuild_refused: unreadable_metadata: {ref}")
        heads[label] = proc.stdout.decode("ascii", "replace").strip() if proc.returncode == 0 else None
    head = heads["HEAD"]
    if not head or heads["branch"] != head:
        return DriftedCheckoutProof(f"rebuild_refused: {branch} does not resolve to HEAD")
    if heads["pushed"] is None:
        return DriftedCheckoutProof(f"rebuild_refused: {branch} at {head} has never been pushed (no origin/{branch})")
    if heads["pushed"] != head:
        return DriftedCheckoutProof(f"rebuild_refused: local {branch} {head} is not the pushed origin/{branch} {heads['pushed']}")

    index_path = _git_metadata_path(root, "rev-parse", "--git-path", "index")
    lock_path = _git_metadata_path(root, "rev-parse", "--git-path", "index.lock")
    if index_path is None or lock_path is None:
        return DriftedCheckoutProof("rebuild_refused: unreadable_metadata: index location")
    if os.path.lexists(lock_path):
        return DriftedCheckoutProof("rebuild_refused: the index is locked by another Git process")
    try:
        index_mtime_ns = index_path.stat().st_mtime_ns
    except OSError:
        return DriftedCheckoutProof("rebuild_refused: unreadable_metadata: index")
    indexed = _index_entries_with_stat(root)
    if indexed is None:
        return DriftedCheckoutProof("rebuild_refused: unreadable_metadata: index")
    tree = _git_metadata(root, "ls-tree", "-r", "-z", "--full-tree", head)
    if tree is None or tree.returncode != 0:
        return DriftedCheckoutProof("rebuild_refused: unreadable_metadata: HEAD tree")
    tracked: dict[str, tuple[str, str]] = {}
    for record in tree.stdout.split(b"\0"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        fields = meta.decode("ascii", "replace").split()
        if len(fields) != 3:
            return DriftedCheckoutProof("rebuild_refused: unreadable_metadata: HEAD tree")
        tracked[os.fsdecode(name)] = (fields[0], fields[2])

    seen: set[str] = set()
    for tag, mode, object_id, stage, path, recorded in indexed:
        if stage != "0":
            return DriftedCheckoutProof(f"rebuild_refused: {path} is unmerged in the index")
        if tag not in {"H", "S"}:
            return DriftedCheckoutProof(f"rebuild_refused: {path} carries index flag {tag!r}; its state is not proven by metadata")
        if mode == "160000":
            return DriftedCheckoutProof(f"rebuild_refused: {path} is a submodule; its checkout is not proven by metadata")
        if tracked.get(path) != (mode, object_id):
            return DriftedCheckoutProof(f"rebuild_refused: uncommitted index change at {path}")
        seen.add(path)
        try:
            metadata = (root / path).lstat()
        except (FileNotFoundError, NotADirectoryError):
            if tag == "S":
                continue
            return DriftedCheckoutProof(f"rebuild_refused: tracked {path} is missing from the checkout")
        except OSError:
            return DriftedCheckoutProof(f"rebuild_refused: unreadable_metadata: worktree {path}")
        if tag == "S":
            return DriftedCheckoutProof(f"rebuild_refused: skip-worktree {path} is present on disk")
        if _stat_matches_index(metadata, mode, recorded, index_mtime_ns):
            continue
        kind = "protected body" if in_domain(path) else "tracked file"
        return DriftedCheckoutProof(f"rebuild_refused: {kind} {path} cannot be proven unchanged without reading it")
    if set(tracked) - seen:
        return DriftedCheckoutProof(f"rebuild_refused: uncommitted removal of {sorted(set(tracked) - seen)[0]}")

    # Walk via dir_fd/lstat instead of ``git ls-files --others`` so no nested
    # ``.git`` file or ``.gitignore`` is ever opened by a Git subprocess.
    scan = _scan_untracked_worktree(root, seen, descend_nested_repos=False)
    if scan is None:
        return DriftedCheckoutProof("rebuild_refused: unreadable_metadata: untracked entries")
    untracked = scan.entries
    for path in untracked:
        if in_domain(path):
            return DriftedCheckoutProof(f"rebuild_refused: untracked protected-domain entry {path}")
        if protected_path_conflict(path, protected_paths):
            return DriftedCheckoutProof(f"rebuild_refused: untracked protected entry {path}")
        if path.endswith("/"):
            # A repository of its own: Git lists none of its names, so none can be judged.
            return DriftedCheckoutProof(f"rebuild_refused: nested repository {path} is not listed name by name")
    seeds = normalize_materialized_paths(materialized_paths) | normalize_materialized_paths(seed_records or ())
    generated = generated or {}
    written = [path for path in untracked if path in seeds or path in generated]
    refusal, ignored = _ignored_untracked_entries(
        root,
        [path for path in untracked if path not in written],
        tracked,
        lambda name: in_domain(name) or bool(protected_path_conflict(name, protected_paths)),
    )
    if refusal:
        return DriftedCheckoutProof(refusal)
    for path in untracked:
        if path in ignored:
            continue
        # A regular file of its own first: ``is_safe_context_destination``
        # refuses a symlink on the way and a hard link from ``lstat`` alone,
        # before any seed is opened.
        try:
            metadata = (root / path).lstat() if is_safe_context_destination(root, path, protected_paths) else None
        except OSError:
            metadata = None
        if metadata is None or not stat.S_ISREG(metadata.st_mode):
            proven = False
        elif path in written:
            proven = _seed_entry_proven(root, path, metadata, seed_records, seed_hashes or {}, generated)
        else:
            proven = bool(_RUNTIME_LOCK_NAME.fullmatch(path)) and metadata.st_size == 0
        if not proven:
            return DriftedCheckoutProof(f"rebuild_refused: untracked content {path}")
    counts: dict[str, int] = {}
    for entry in ignored.values():
        counts[entry] = counts.get(entry, 0) + 1
    return DriftedCheckoutProof(None, head, dict(sorted(counts.items())))


@dataclass(frozen=True)
class ProtectedMetadataInspection:
    ok: bool
    reason: str
    detail: str = ""


def _git_metadata(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    deadline, env_overrides = _GIT_METADATA_CONTROLS.get()
    remaining = _remaining_metadata_timeout(deadline)
    if remaining is not None and remaining <= 0:
        return None
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            check=False,
            env={**os.environ, **env_overrides} if env_overrides else None,
            timeout=remaining,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _git_metadata_path(cwd: Path, *args: str) -> Path | None:
    """One path Git reports for ``cwd``, resolved against ``cwd`` when relative."""
    if not cwd.exists():
        return None
    proc = _git_metadata(cwd, *args)
    if proc is None or proc.returncode != 0:
        return None
    reported = os.fsdecode(proc.stdout).removesuffix("\n")
    if not reported:
        return None
    path = Path(reported)
    return (path if path.is_absolute() else cwd / path).resolve()


def shares_git_common_dir(repo_root: Path | str, path: Path | str, *, protected_paths: tuple[str, ...] = ()) -> bool:
    """``path`` is the top level of a worktree of ``repo_root``'s repository.

    Only the resolved Git common directory binds a checkout to a repository: a
    separate clone can hold the same HEAD on the same named branch.  Metadata
    only; any unanswerable question is a refusal.
    """
    try:
        repo_root = Path(repo_root)
        path = Path(path).resolve()
        if any(git_metadata_source_refusal(place, protected_paths=protected_paths) for place in (repo_root, path)):
            return False
        expected = _git_metadata_path(repo_root, "rev-parse", "--git-common-dir")
        if expected is None:
            return False
        if _git_metadata_path(path, "rev-parse", "--show-toplevel") != path:
            return False
        return _git_metadata_path(path, "rev-parse", "--git-common-dir") == expected
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _tree_entry(cwd: Path, commit: str, relative_path: str) -> tuple[str, str, str] | None | bool:
    """Exact (mode, type, object ID) of a tree entry; ``False`` when unreadable."""
    proc = _git_metadata(cwd, "ls-tree", "-z", "--full-tree", commit, "--", relative_path)
    if proc is None or proc.returncode != 0:
        return False
    for record in proc.stdout.split(b"\0"):
        if not record:
            continue
        header, _, name = record.partition(b"\t")
        fields = header.split()
        if len(fields) != 3:
            return False
        if os.fsdecode(name) == relative_path:
            return (
                fields[0].decode("ascii", "replace"),
                fields[1].decode("ascii", "replace"),
                fields[2].decode("ascii", "replace"),
            )
    return None


def _index_entry_modes(cwd: Path, relative_path: str) -> set[str] | None:
    """Stage modes recorded for exactly ``relative_path`` (not its children)."""
    # The exclusion keeps Git from listing any child entry back to us.
    proc = _git_metadata(
        cwd, "ls-files", "--stage", "-z", "--", f":(literal){relative_path}", f":(exclude,glob){relative_path}/**"
    )
    if proc is None or proc.returncode != 0:
        return None
    modes: set[str] = set()
    for record in proc.stdout.split(b"\0"):
        header, _, name = record.partition(b"\t")
        if record and os.fsdecode(name) == relative_path:
            modes.add(header.split()[0].decode("ascii", "replace"))
    return modes


def _unsafe_git_configuration(cwd: Path) -> str | None:
    proc = _git_metadata(
        cwd, "config", "-z", "--get-regexp", r"^(filter\..*\.(smudge|clean|process)|core\.fsmonitor|core\.hookspath)$"
    )
    if proc is None or proc.returncode not in {0, 1}:
        return "git configuration is unreadable"
    hooks_path: str | None = None
    for record in proc.stdout.split(b"\0"):
        if not record:
            continue
        key, _, value = os.fsdecode(record).partition("\n")
        key = key.lower()
        if key.startswith("filter."):
            return f"content filter {key} would read protected bodies"
        if key == "core.fsmonitor" and value.strip().lower() not in {"", "false", "0", "no", "off"}:
            return "core.fsmonitor would run a hook during status"
        if key == "core.hookspath":
            hooks_path = value.strip()
    if hooks_path:
        hooks_dir = Path(os.path.expanduser(hooks_path))
        if not hooks_dir.is_absolute():
            hooks_dir = cwd / hooks_dir
    else:
        located = _git_metadata(cwd, "rev-parse", "--git-path", "hooks")
        if located is None or located.returncode != 0:
            return "git hooks directory cannot be located"
        hooks_dir = Path(os.fsdecode(located.stdout.strip()))
        if not hooks_dir.is_absolute():
            hooks_dir = cwd / hooks_dir
    for name in _SUPERVISOR_SIDE_HOOKS:
        try:
            metadata = (hooks_dir / name).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return f"git hook {name} metadata is unreadable"
        if stat.S_ISLNK(metadata.st_mode) or (stat.S_ISREG(metadata.st_mode) and metadata.st_mode & 0o111):
            return f"git hook {name} would run during checkout/merge/status"
    return None


def _worktree_metadata_violation(worktree_path: Path, protected: tuple[str, ...]) -> str | None:
    for path in protected:
        for candidate in [*_ancestors(path), path]:
            try:
                metadata = (worktree_path / candidate).lstat()
            except FileNotFoundError:
                break
            except OSError:
                return f"worktree metadata for {candidate} is unreadable"
            if stat.S_ISLNK(metadata.st_mode):
                return f"worktree path {candidate} is a symlink escape for protected {path}"
            is_target = candidate == path
            if not is_target and not stat.S_ISDIR(metadata.st_mode):
                return f"worktree ancestor {candidate} of protected {path} is not a directory"
    return None


def inspect_protected_git_metadata(
    cwd: Path | str,
    commit: str,
    protected_paths: Iterable[str],
    *,
    worktree_path: Path | str | None = None,
    check_index: bool = False,
) -> ProtectedMetadataInspection:
    """Prove, from immutable metadata only, that Git may touch ``commit``.

    Runs before any status, hash, copy, checkout, merge or restore.  Only the
    exact protected entries and their ancestors are named: there is no
    recursive listing of, and no read from, a protected body.
    """
    protected = normalize_protected_paths(list(protected_paths or ()))
    if not protected:
        return ProtectedMetadataInspection(True, "no_protected_paths")
    root = Path(cwd)
    unsafe_source = git_metadata_source_refusal(root, protected_paths=protected)
    if unsafe_source:
        reason, _, detail = unsafe_source.partition(": ")
        return ProtectedMetadataInspection(False, reason, detail)
    requested = str(commit or "").strip()
    resolved = _git_metadata(root, "rev-parse", "--verify", "--quiet", f"{requested}^{{commit}}")
    if not requested or resolved is None or resolved.returncode != 0:
        return ProtectedMetadataInspection(False, "unverifiable_commit", requested)
    commit_sha = resolved.stdout.decode("ascii", "replace").strip()
    if len(requested) in {40, 64} and commit_sha != requested:
        return ProtectedMetadataInspection(False, "unverifiable_commit", requested)
    unsafe = _unsafe_git_configuration(root)
    if unsafe:
        return ProtectedMetadataInspection(False, "unsafe_git_execution", unsafe)
    for path in protected:
        for ancestor in _ancestors(path):
            entry = _tree_entry(root, commit_sha, ancestor)
            if entry is False:
                return ProtectedMetadataInspection(False, "unreadable_metadata", ancestor)
            if entry is None:
                break
            if entry[0] != "040000":
                return ProtectedMetadataInspection(
                    False, "ancestor_escape", f"{ancestor} ({entry[0]}) contains protected {path}"
                )
        entry = _tree_entry(root, commit_sha, path)
        if entry is False:
            return ProtectedMetadataInspection(False, "unreadable_metadata", path)
        if entry is not None and entry[0] in _UNSAFE_TREE_MODES:
            return ProtectedMetadataInspection(False, "protected_entry_escape", f"{path} ({entry[0]})")
        if check_index:
            for candidate in [*_ancestors(path), path]:
                modes = _index_entry_modes(root, candidate)
                if modes is None:
                    return ProtectedMetadataInspection(False, "unreadable_metadata", f"index {candidate}")
                if modes & _UNSAFE_TREE_MODES or (candidate != path and modes):
                    return ProtectedMetadataInspection(
                        False, "index_escape", f"index entry {candidate} shadows protected {path}"
                    )
    if worktree_path is not None:
        violation = _worktree_metadata_violation(Path(worktree_path), protected)
        if violation:
            return ProtectedMetadataInspection(False, "worktree_escape", violation)
    return ProtectedMetadataInspection(True, "metadata_safe", commit_sha)


def frozen_task_base(task: object) -> str | None:
    """An existing immutable task base authorizes tracked, excluded frozen files."""
    if not task_protected_paths(task) or "frozen_evidence_base_sha" not in task:
        return None
    base = task["frozen_evidence_base_sha"]
    if not isinstance(base, str) or not re.fullmatch(r"[a-f0-9]{40}", base):
        raise ProtectedPathPolicyError("frozen_evidence_base_sha must be a full lowercase Git object ID")
    return base


def frozen_task_upstream_refusal(cwd: Path | str, frozen_base: str, upstream_ref: str) -> str | None:
    """A task can only pin a freeze to history already on its trusted upstream."""
    if not upstream_ref.startswith("refs/remotes/origin/"):
        return "frozen_base_upstream_required: remote base reference is missing"
    root = Path(cwd)
    upstream = _git_metadata(root, "show-ref", "--verify", "--hash", upstream_ref)
    if upstream is None or upstream.returncode:
        return "frozen_base_upstream_required: remote base reference is unavailable"
    upstream_sha = upstream.stdout.decode("ascii", "replace").strip()
    if not re.fullmatch(r"[a-f0-9]{40}", upstream_sha):
        return "unreadable_metadata: remote base object ID"
    ancestry = _git_metadata(root, "merge-base", "--is-ancestor", frozen_base, upstream_sha)
    if ancestry is None or ancestry.returncode:
        return "frozen_base_not_upstream: canonical task base must be on the remote base branch"
    return None


def frozen_task_commit_refusal(
    cwd: Path | str, commit: str, protected: tuple[str, ...], frozen_base: str,
) -> str | None:
    """Compare tree modes and object IDs from the trusted task base, without reading blobs."""
    root = Path(cwd)
    for revision in (frozen_base, commit):
        verdict = inspect_protected_git_metadata(root, revision, protected)
        if not verdict.ok:
            return f"{verdict.reason}: {verdict.detail}"
    ancestry = _git_metadata(root, "merge-base", "--is-ancestor", frozen_base, commit)
    if ancestry is None or ancestry.returncode:
        return "frozen_base_not_ancestor: candidate is not based on the canonical task base"
    for path in protected:
        original = _tree_entry(root, frozen_base, path)
        proposed = _tree_entry(root, commit, path)
        if original is False or proposed is False:
            return f"unreadable_metadata: frozen path {path}"
        if original != proposed:
            return f"frozen_path_changed: {path}"
        if original is not None and original[0] not in {"100644", "100755"}:
            return f"frozen_path_unsupported_mode: {path} ({original[0]})"
    return None


def protected_task_checkout_refusal(
    cwd: Path,
    commit: str,
    protected: tuple[str, ...],
    *,
    worktree_path: Path | None = None,
    check_index: bool = False,
    checkout_into: Path | None = None,
    frozen_base: str | None = None,
) -> str | None:
    """Why Git may not materialize or read ``commit`` for a protected task, if it may not.

    ``metadata_safe`` only proves the entry cannot escape.  A regular tracked
    protected entry would still be written by read-tree, merge and checkout,
    and read by status, so it is refused here from its tree entry alone.

    Given the checkout itself (``worktree_path`` and ``check_index``), this also
    answers for what status and hashing will meet there rather than what the
    commit names: Git opens a staged body to compare it, and an ignore file under
    the prefix as it walks in.  An indexed entry, or anything on disk under the
    prefix, is refused before they run, as is any error proving neither.  The one
    entry a healthy checkout holds is the empty directory its own protected
    launch mounts the mask on (``plan_protected_execution``).

    The checkout itself is also held to the shared protected body domain, for
    every task, before any caller's status, hash, copy, checkout or merge.
    ``checkout_into`` names the existing checkout ``commit`` is about to be
    checked out or merged into: that checkout is held to the same domain for
    what it holds now and for what ``commit`` would bring, so a target that
    introduces a domain entry needs the exclusion before Git writes a file.
    """
    frozen_paths = protected if frozen_base is not None else ()
    if worktree_path is not None and check_index:
        body_refusal = protected_body_checkout_refusal(worktree_path, frozen_paths=frozen_paths, source_paths=protected)
        if body_refusal:
            return f"protected_metadata_refused: {body_refusal}"
    if checkout_into is not None:
        body_refusal = protected_body_checkout_refusal(
            checkout_into, target=commit, frozen_paths=frozen_paths, source_paths=protected
        )
        if body_refusal:
            return f"protected_metadata_refused: {body_refusal}"
    if not protected:
        return None
    verdict = inspect_protected_git_metadata(
        cwd, commit, protected, worktree_path=worktree_path, check_index=check_index
    )
    if not verdict.ok:
        return f"protected_metadata_refused: {verdict.reason}: {verdict.detail}"
    if frozen_base is not None:
        refusal = frozen_task_commit_refusal(cwd, verdict.detail, protected, frozen_base)
        return f"protected_metadata_refused: {refusal}" if refusal else None
    for path in protected:
        entry = _tree_entry(cwd, verdict.detail, path)
        if entry is False:
            return f"protected_metadata_refused: unreadable_metadata: {path}"
        if entry is not None:
            return f"protected_metadata_refused: protected_entry_tracked: {path} ({entry[0]}) at {verdict.detail}"
        if worktree_path is None or not check_index:
            continue
        # Modes only: a nested entry is proven present without naming it.
        indexed = _git_metadata(
            Path(worktree_path), "ls-files", "--cached", "-z", "--format=%(objectmode)", "--", f":(top,literal){path}"
        )
        if indexed is None or indexed.returncode != 0:
            return f"protected_metadata_refused: unreadable_metadata: index {path}"
        if indexed.stdout:
            return f"protected_metadata_refused: protected_entry_indexed: {path}"
        target = Path(worktree_path) / path
        try:
            if not stat.S_ISDIR(target.lstat().st_mode):
                return f"protected_metadata_refused: protected_entry_present: {path}"
            with os.scandir(target) as entries:
                if next(entries, None) is not None:
                    return f"protected_metadata_refused: protected_entry_present: {path}"
        except FileNotFoundError:
            continue
        except OSError:
            return f"protected_metadata_refused: unreadable_metadata: worktree {path}"
    return None



def context_path_protection_error(
    root: Path | str,
    relative_path: str,
    protected_paths: Iterable[str],
) -> str | None:
    """Refuse a context source/destination before it is hashed, listed or copied.

    The protected body domain applies to every task; ``protected_paths`` adds
    the task's own entries.
    """
    protected = tuple(protected_paths or ())
    if in_protected_body_domain(relative_path):
        return f"context path {relative_path!r} lies in the protected body domain"
    conflict = protected_path_conflict(relative_path, protected)
    if conflict:
        return f"context path {relative_path!r} overlaps protected path {conflict!r}"
    base = Path(root)
    try:
        resolved_root = base.resolve()
    except (OSError, RuntimeError):
        return f"context root {base} is unreadable"
    current = base
    # The domain/task checks above judge the logical (slash-normalized) name;
    # metadata is read for the exact filesystem spelling the caller will hash
    # or copy. A literal backslash is part of a POSIX entry name, not a separator.
    parts = str(relative_path).strip("/").split("/")
    for index, part in enumerate(parts):
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            return f"context path metadata for {relative_path!r} is unreadable"
        if stat.S_ISLNK(metadata.st_mode):
            try:
                target = current.resolve().relative_to(resolved_root).as_posix()
            except (OSError, RuntimeError, ValueError):
                return f"context path {relative_path!r} has a symlink leaving its root"
            # An ancestor alias leads the rest of the path somewhere else:
            # judge the resolved full path as well as the alias target.
            resolved = "/".join(item for item in (target, *parts[index + 1 :]) if item not in {"", "."})
            for candidate in (target, resolved):
                if in_protected_body_domain(candidate):
                    return f"context path {relative_path!r} is a symlink alias into the protected body domain"
                conflict = protected_path_conflict(candidate, protected)
                if conflict:
                    return f"context path {relative_path!r} is a symlink alias of protected path {conflict!r}"
    return None


def protected_selection_conflict(token: str, protected_paths: Iterable[str], *, cwd: Path | str | None = None) -> str | None:
    """Why a command token would select protected content, if it would."""
    protected = tuple(protected_paths or ())
    if not protected:
        return None
    value = str(token or "").strip().strip("'\"")
    if "=" in value and value.startswith("-"):
        value = value.split("=", 1)[1]
    value = value.split("::", 1)[0]
    if not value or value.startswith("-"):
        return None
    if any(char in _PATTERN_CHARS for char in value):
        prefix = value[: min(value.index(char) for char in _PATTERN_CHARS if char in value)]
        prefix = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
        conflict = protected_path_conflict(prefix, protected)
        return f"pattern {value!r} may select protected {conflict!r}" if conflict else None
    if value.startswith("/"):
        if cwd is not None:
            try:
                relative = Path(value).relative_to(Path(cwd).resolve()).as_posix()
            except ValueError:
                relative = None
            if relative is not None:
                conflict = protected_path_conflict(relative, protected)
                return f"path {value!r} selects protected {conflict!r}" if conflict else None
        padded = f"{value.rstrip('/')}/"
        for path in protected:
            if f"/{path}/" in padded:
                return f"absolute path {value!r} names protected {path!r}"
        return None
    if "/" not in value and value not in {".", ".."}:
        # A bare word is a path only if it names a protected entry or one of
        # its ancestors; ordinary arguments (``-q``, ``bootstrap``) are not.
        for path in protected:
            if path == value or path.startswith(f"{value}/"):
                return f"path {value!r} selects protected {path!r}"
        return None
    conflict = protected_path_conflict(value, protected)
    return f"path {value!r} selects protected {conflict!r}" if conflict else None


# --- OS enforcement (Bubblewrap) -------------------------------------------


@dataclass(frozen=True)
class ProtectedExecutionPlan:
    """Mount operations for one protected launch, outermost first.

    ``("mask", path, "dir"|"file")`` replaces a protected entry with an empty
    read-only view.  ``("shadow", dir, children)`` freezes a directory: a
    private read-only tmpfs with each entry that existed at launch bound back
    (``children`` = ``(name, "rw"|"symlink", link_target)``), so entries
    the host adds later -- a protected file that was missing, a new sibling
    checkout -- never appear inside the sandbox, and nothing is created on the
    host to make that so.  ``("hide", root)`` covers another owner's checkout
    entirely.
    """

    protected_paths: tuple[str, ...]
    cwd: Path
    operations: tuple[tuple, ...]
    bwrap: str = BWRAP_BINARY
    absent_frozen_paths: tuple[Path, ...] = ()

    @property
    def mount_targets(self) -> tuple[Path, ...]:
        return tuple(operation[1] for operation in self.operations)

    def wrap(self, command: list[str], *, extra_masks: Iterable[Path] = ()) -> list[str]:
        argv = [self.bwrap, "--die-with-parent", "--dev-bind", "/", "/"]
        operations = [*self.operations, *(("mask", Path(target), "dir") for target in extra_masks)]
        for operation in operations:
            kind, target = operation[0], str(operation[1])
            if kind == "mask" and operation[2] == "file":
                argv.extend(["--ro-bind", "/dev/null", target])
            elif kind in {"mask", "hide"}:
                argv.extend(["--tmpfs", target, "--remount-ro", target])
            else:
                argv.extend(["--tmpfs", target])
                for name, mode, link_target in operation[2]:
                    child = f"{target}/{name}"
                    if mode == "symlink":
                        argv.extend(["--symlink", link_target, child])
                    else:
                        argv.extend(["--bind" if mode == "rw" else "--ro-bind", child, child])
                argv.extend(["--remount-ro", target])
        argv.extend(["--chdir", str(self.cwd), "--", *command])
        return argv


def _registered_worktrees(cwd: Path) -> list[Path]:
    proc = _git_metadata(cwd, "worktree", "list", "--porcelain", "-z")
    if proc is None or proc.returncode != 0:
        raise ProtectedExecutionUnavailable("registered worktrees cannot be listed")
    roots: list[Path] = []
    for record in proc.stdout.split(b"\0"):
        if record.startswith(b"worktree "):
            roots.append(Path(os.fsdecode(record[len(b"worktree "):])))
    return roots


def _relocated_checkouts(directories: Iterable[Path], common_dir: Path) -> list[Path]:
    """Every directory directly in ``directories`` whose ``.git`` link leads into ``common_dir``'s worktrees.

    Only the link file is read, never anything else of the checkout, and only
    once ``is_safe_context_destination`` judged it a plain file of its own.  A
    link that cannot be read, or may share another file's content (a hard
    link), refuses the launch rather than leave a checkout out.
    A shared top-level directory (``_UNSHADOWABLE``) is never a managed one
    and is not searched.
    """
    registrations = common_dir / "worktrees"
    found: list[Path] = []
    for directory in sorted(set(directories) - _UNSHADOWABLE):
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ProtectedExecutionUnavailable(f"{directory} cannot be listed: {error}") from None
        for entry in entries:
            link = Path(entry.path) / ".git"
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                if not stat.S_ISREG(link.lstat().st_mode):
                    continue
                # The rule every seed obeys, judged before the open: a hard
                # link may share any other file's content, a protected one
                # included, so it is never opened and the launch is refused.
                if not is_safe_context_destination(Path(entry.path), ".git"):
                    raise ProtectedExecutionUnavailable(
                        f"{link} is not a plain link file (hard-linked or leading elsewhere); it is not opened"
                    )
                kind, _, admin = link.read_text(encoding="utf-8").strip().partition(": ")
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, UnicodeDecodeError) as error:
                raise ProtectedExecutionUnavailable(f"{link} cannot be read: {error}") from None
            if kind == "gitdir" and Path(admin).resolve().parent == registrations:
                found.append(Path(entry.path).resolve())
    return found


def _shadow_operation(directory: Path) -> tuple:
    """Freeze which entries ``directory`` has; existing entries keep their access."""
    children: list[tuple[str, str, str | None]] = []
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError as error:
        raise ProtectedExecutionUnavailable(f"{directory} cannot be listed: {error}") from None
    for entry in entries:
        child = Path(entry.path)
        if entry.is_symlink():
            children.append((entry.name, "symlink", os.readlink(child)))
        else:
            children.append((entry.name, "rw", None))
    return ("shadow", directory, tuple(children))


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


_UNSHADOWABLE = frozenset({Path("/"), Path("/tmp"), Path("/var/tmp"), Path("/home"), Path.home()})


def plan_protected_execution(
    cwd: Path | str,
    protected_paths: Iterable[str],
    *,
    alias_roots: Iterable[Path | str] = (),
    runner_root: Path | None = None,
    bwrap: str = BWRAP_BINARY,
) -> ProtectedExecutionPlan:
    """Deny each protected path in every checkout of the repository.

    The workspace, named aliases, the runner checkout and roots containing
    the workspace's Git common directory keep the per-path masks.
    Other registered checkouts are hidden as a whole. The checkout that only
    hosts shared Git metadata can be frozen at its root when a protected
    ancestor is absent. Only mount points in the task's workspace are created
    on the host. A symlinked protected ancestor anywhere refuses.
    """
    protected = normalize_protected_paths(list(protected_paths or ()))
    if not protected:
        raise ProtectedExecutionUnavailable("no protected paths to enforce")
    workspace = Path(cwd).resolve()
    aliases: list[Path] = []
    for item in alias_roots:
        try:
            aliases.append(Path(item).resolve())
        except (OSError, RuntimeError):
            raise ProtectedExecutionUnavailable(f"alias root {item} cannot be resolved") from None
    roots: list[Path] = [workspace]
    recorded: set[Path] = {workspace.parent}
    registered = _registered_worktrees(workspace)
    for root in [*registered, *aliases]:
        try:
            resolved = Path(root).resolve()
        except (OSError, RuntimeError):
            raise ProtectedExecutionUnavailable(f"registered root {root} cannot be resolved") from None
        if root in registered:
            recorded.add(resolved.parent)
        if resolved not in roots and resolved.is_dir():
            roots.append(resolved)

    common_dir = _git_metadata_path(workspace, "rev-parse", "--git-common-dir")
    if common_dir is None:
        raise ProtectedExecutionUnavailable("workspace Git common directory cannot be resolved")
    # A recorded path says where Git last put a checkout, not that it is still
    # there: a stopped ``git worktree move`` renames the checkout before Git
    # rewrites its record, and another directory may take the old path.  So
    # every checkout is also found by its own link file into this repository,
    # beside each recorded place and this workspace, whether or not the old
    # path is free; a link that cannot be read refuses the launch.
    for found in _relocated_checkouts(recorded, common_dir):
        if found not in roots:
            roots.append(found)
    required = (workspace, *aliases)
    if runner_root is not None:
        try:
            runner = runner_root.resolve(strict=True)
        except (OSError, RuntimeError):
            raise ProtectedExecutionUnavailable("worker runner root cannot be resolved") from None
        if not runner.is_dir():
            raise ProtectedExecutionUnavailable("worker runner root is not a directory")
        # Keep its registered checkout when it has one. The runner path is
        # not a new delivery alias and does not alter the parent freeze.
        required += (runner,)
    # Keep ancestors of required paths. An unrelated checkout nested below
    # a required root does not need to be visible to this worker.
    foreign = {root for root in roots if not any(_is_within(path, root) for path in (*required, common_dir))}

    operations: list[tuple] = []
    absent_frozen_paths: list[Path] = []
    base = workspace.parent
    if base not in _UNSHADOWABLE and not any(_is_within(alias, base) for alias in aliases):
        operations.append(_shadow_operation(base))
    for root in roots:
        violation = _worktree_metadata_violation(root, protected)
        if violation:
            raise ProtectedExecutionUnavailable(f"{root}: {violation}")
        hide_root = root in foreign
        if hide_root and not foreign.intersection(root.parents):
            operations.append(("hide", root))
        for path in protected:
            target = root / path
            try:
                metadata = target.lstat()
            except FileNotFoundError:
                metadata = None
            except OSError as error:
                raise ProtectedExecutionUnavailable(f"{target}: {error}") from None
            if root == workspace:
                listed = _git_metadata(root, "ls-files", "-z", "-t", "--", f":(top,literal){path}")
                if listed is None or listed.returncode:
                    raise ProtectedExecutionUnavailable(f"cannot verify the workspace index for {path}")
                if listed.stdout:
                    if listed.stdout != b"S " + os.fsencode(path) + b"\0" or metadata is not None:
                        raise ProtectedExecutionUnavailable(f"tracked frozen file {path} is not safely excluded")
                    ancestor = target.parent
                    while ancestor != root and not ancestor.exists():
                        ancestor = ancestor.parent
                    operations.append(_shadow_operation(ancestor))
                    absent_frozen_paths.append(target)
                    continue
            if metadata is None and root == workspace:
                # Our own checkout: an empty read-only mount point also keeps
                # the worker from creating new protected content.
                target.mkdir(parents=True, exist_ok=True)
                metadata = target.lstat()
            if metadata is not None:
                if stat.S_ISDIR(metadata.st_mode):
                    kind = "dir"
                elif stat.S_ISREG(metadata.st_mode):
                    kind = "file"
                else:
                    raise ProtectedExecutionUnavailable(f"{target} is neither a directory nor a regular file")
                if not hide_root:
                    operations.append(("mask", target, kind))
                continue
            if hide_root:
                continue
            ancestor = target.parent
            while ancestor != root and not ancestor.exists():
                ancestor = ancestor.parent
            if ancestor == root and (root in _UNSHADOWABLE or any(_is_within(path, root) for path in required)):
                raise ProtectedExecutionUnavailable(
                    f"{root} lacks every ancestor of protected {path}; it cannot be denied without "
                    "modifying that shared checkout"
                )
            operations.append(_shadow_operation(ancestor))
    # Parents before children, so an inner mask lands on top of an outer
    # freeze rather than underneath it.
    unique: dict[Path, tuple] = {}
    for operation in operations:
        unique.setdefault(operation[1], operation)
    ordered = sorted(unique.values(), key=lambda operation: len(operation[1].parts))
    return ProtectedExecutionPlan(
        protected_paths=protected, cwd=workspace, operations=tuple(ordered), bwrap=bwrap,
        absent_frozen_paths=tuple(absent_frozen_paths),
    )


def _mount_table(raw: bytes) -> dict[Path, bool]:
    """Mount point -> whether what is mounted there now is a read-only tmpfs."""
    mounts: dict[Path, bool] = {}
    for line in raw.splitlines():
        fields, _, filesystem = line.partition(b" - ")
        parts = fields.split()
        point = re.sub(rb"\\([0-7]{3})", lambda octal: bytes([int(octal[1], 8)]), parts[4])
        mounts[Path(os.fsdecode(point))] = filesystem.split()[:1] == [b"tmpfs"] and b"ro" in parts[5].split(b",")
    return mounts


def unfrozen_protected_launch(directory: Path, checkouts: Iterable[Path]) -> str | None:
    """A running protected launch that would see a new entry of ``directory``, or None.

    ``plan_protected_execution`` decides once, at launch, what a worker may
    see; a checkout that appears later is covered only where that launch froze
    the directory it appears in.  The kernel's own mount tables say so: a
    process with a mount in one of ``checkouts`` (or in ``directory``) runs
    under such a plan, and must have the plan's read-only tmpfs on
    ``directory`` itself.  Anything unreadable is an answer of "unfrozen".
    """
    guarded = (directory, *checkouts)
    try:
        judged = {Path("/proc/self/mountinfo").read_bytes()}
        processes = [entry for entry in Path("/proc").iterdir() if entry.name.isdigit()]
    except OSError:
        return "the running mount tables are unreadable"
    for process in processes:
        try:
            raw = (process / "mountinfo").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as error:
            if error.errno == errno.EINVAL:  # exited, not yet reaped: it has no mounts left
                continue
            return f"the mount table of pid {process.name} is unreadable"
        if raw in judged:
            continue
        judged.add(raw)
        try:
            mounts = _mount_table(raw)
        except (IndexError, ValueError):
            return f"the mount table of pid {process.name} is unreadable"
        if not mounts.get(directory) and any(_is_within(point, root) for point in mounts for root in guarded):
            return f"protected launch pid {process.name} has not frozen {directory}"
    return None


_PROBE_SOURCE = r"""
import json, os, sys
spec = json.loads(sys.argv[1])
errors = []
status = {}
for line in open('/proc/self/status', encoding='utf-8'):
    key, _, value = line.partition(':')
    status[key] = value.strip()
if status.get('NoNewPrivs') != '1':
    errors.append('no_new_privs')
if int(status.get('CapEff', 'f') or 'f', 16) != 0:
    errors.append('effective_capabilities')
if os.getuid() != spec['uid'] or os.getgid() != spec['gid']:
    errors.append('identity')
uid_map = open('/proc/self/uid_map', encoding='utf-8').read().split()
if uid_map[:3] != [str(spec['uid']), str(spec['uid']), '1']:
    errors.append('uid_map')
try:
    open(spec['canary_file'], 'rb').close()
    errors.append('canary_readable')
except OSError:
    pass
try:
    open(os.path.join(spec['canary_dir'], 'write-probe'), 'xb').close()
    errors.append('canary_writable')
except OSError:
    pass
def unescape(value):
    return value.encode().decode('unicode_escape').encode('latin-1').decode('utf-8', 'surrogateescape')
mounts = {}
for line in open('/proc/self/mountinfo', encoding='utf-8'):
    parts = line.split()
    mounts[unescape(parts[4])] = parts[5].split(',')
for target in spec['targets']:
    if 'ro' not in mounts.get(target, ()):
        errors.append('unmasked:' + target)
for target in spec['absent_frozen_paths']:
    if os.path.lexists(target):
        errors.append('materialized_frozen_path:' + target)
if errors:
    print(json.dumps(errors))
    sys.exit(3)
print(spec['token'])
"""


def probe_protected_execution(plan: ProtectedExecutionPlan, *, timeout: float = 20.0) -> None:
    """Prove the real boundary now, with a harmless canary, or refuse.

    The probe runs the exact mount plan plus one synthetic canary mask.  It
    never opens a protected body: masks are proven by the kernel's mount
    table, and readability/writability only against the canary.
    """
    with tempfile.TemporaryDirectory(prefix="orch-protected-probe-") as scratch:
        canary_dir = Path(scratch) / "canary"
        canary_dir.mkdir()
        canary_file = canary_dir / "canary.txt"
        canary_file.write_text("synthetic canary\n", encoding="utf-8")
        spec = {
            "uid": os.getuid(),
            "gid": os.getgid(),
            "canary_dir": str(canary_dir),
            "canary_file": str(canary_file),
            "targets": [str(target) for target in plan.mount_targets],
            "absent_frozen_paths": [str(target) for target in plan.absent_frozen_paths],
            "token": PROTECTED_EXECUTION_PROBE_TOKEN,
        }
        argv = plan.wrap(
            [sys.executable, "-I", "-c", _PROBE_SOURCE, json.dumps(spec)],
            extra_masks=[canary_dir],
        )
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except FileNotFoundError:
            raise ProtectedExecutionUnavailable(f"sandbox binary {plan.bwrap} is not installed") from None
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ProtectedExecutionUnavailable(f"sandbox probe did not complete: {error}") from None
        leaked = (canary_dir / "write-probe").exists()
        if proc.returncode != 0 or proc.stdout.strip() != PROTECTED_EXECUTION_PROBE_TOKEN or leaked:
            detail = (proc.stdout.strip() or proc.stderr.strip() or f"exit {proc.returncode}")[-400:]
            raise ProtectedExecutionUnavailable(f"sandbox probe failed: {detail}")


def protected_execution_argv(
    command: list[str],
    *,
    cwd: Path | str,
    protected_paths: Iterable[str],
    alias_roots: Iterable[Path | str] = (),
    runner_root: Path | None = None,
    bwrap: str | None = None,
) -> list[str]:
    """The one way a protected task's native process is started."""
    binary = bwrap or BWRAP_BINARY
    if not Path(binary).is_absolute():
        binary = shutil.which(binary) or binary
    plan = plan_protected_execution(
        cwd, protected_paths, alias_roots=alias_roots, runner_root=runner_root, bwrap=binary,
    )
    probe_protected_execution(plan)
    return plan.wrap(list(command))


@dataclass(frozen=True)
class WorktreeInspection:
    """A deterministic worktree cleanliness result.

    ``owner_dirty`` is intentionally conservative: any tracked/staged change,
    or any untracked path not proven to have been materialized by the
    Supervisor, belongs to the owner rather than a future reviewer.
    """

    kind: str
    entries: tuple[tuple[str, str], ...]
    blocking_entries: tuple[tuple[str, str], ...]
    fingerprint: str
    detail: str

    @property
    def handoff_clean(self) -> bool:
        return self.kind in {"clean", "orchestrator_seed_only"}


def parse_porcelain_entries(porcelain_status: str | bytes) -> list[tuple[str, str]]:
    """Parse porcelain-v1 status, including NUL-safe rename records."""
    entries: list[tuple[str, str]] = []
    if isinstance(porcelain_status, bytes):
        raw_entries = [entry for entry in porcelain_status.split(b"\0") if entry]
        index = 0
        while index < len(raw_entries):
            item = raw_entries[index]
            code = item[:2].decode("utf-8", errors="replace")
            path_bytes = item[3:] if len(item) > 3 else b""
            index += 1
            if len(code) >= 2 and (code[0] in {"R", "C"} or code[1] in {"R", "C"}):
                if index < len(raw_entries):
                    index += 1
            path = os.fsdecode(path_bytes)
            if path:
                entries.append((code, path))
        return entries

    for line in porcelain_status.splitlines():
        if not line.strip():
            continue
        code = line[:2]
        body = line[3:] if len(line) > 3 else line.strip()
        path = body.split(" -> ")[-1].strip().strip('"')
        if path:
            entries.append((code, path))
    return entries


def normalize_materialized_paths(paths: Iterable[object] | None) -> frozenset[str]:
    normalized: set[str] = set()
    for raw in paths or ():
        value = str(raw or "").replace("\\", "/").strip().strip("/")
        if not value or value.startswith("/") or ".." in value.split("/"):
            continue
        normalized.add(value)
    return frozenset(normalized)


def is_safe_context_destination(
    worktree_path: Path,
    relative_path: str,
    protected_paths: Iterable[str] = (),
) -> bool:
    """Do not allow a symlinked, non-regular, escaping or protected seed destination."""
    value = str(relative_path or "").replace("\\", "/").strip().strip("/")
    if not value or Path(value).is_absolute() or ".." in value.split("/"):
        return False
    if protected_path_conflict(value, protected_paths):
        return False
    try:
        root = worktree_path.resolve()
        parts = Path(value).parts
        current = root
        for index, part in enumerate(parts):
            current = current / part
            try:
                metadata = current.lstat()
            except FileNotFoundError:
                # A missing final destination is safe to seed atomically. A
                # later path component cannot exist without its parent, so we
                # can stop once the first component is absent.
                return index == len(parts) - 1
            if stat.S_ISLNK(metadata.st_mode):
                return False
            resolved = current.resolve()
            if resolved != root and root not in resolved.parents:
                return False
            is_final = index == len(parts) - 1
            if not is_final and not stat.S_ISDIR(metadata.st_mode):
                return False
            if is_final and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1:
                # A seed must not overwrite/read through a hard link into a
                # tracked or otherwise unrelated file.
                return False
            if is_final and not (stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode)):
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def is_reusable_dirt_entry(
    code: str,
    path: str,
    worktree_path: Path | None,
    allowlist: frozenset[str],
) -> bool:
    if code.strip() != "??" or in_protected_body_domain(path):
        # Domain content is never proven to be a seed: its body is not read.
        return False
    normalized = path.replace("\\", "/").strip()
    trimmed = normalized.strip("/")
    # A familiar filename or .orchestrator prefix is not proof of origin: an
    # owner could leave arbitrary work there. Only exact recorded materialized
    # paths (or a recorded context directory) are safe to ignore at handoff.
    reusable = trimmed in allowlist or any(trimmed.startswith(f"{entry}/") for entry in allowlist)
    return bool(reusable and (worktree_path is None or is_safe_context_destination(worktree_path, path)))


def blocking_dirt_entries(
    entries: Iterable[tuple[str, str]],
    *,
    worktree_path: Path | None = None,
    materialized_paths: Iterable[object] | None = None,
) -> list[tuple[str, str]]:
    allowlist = normalize_materialized_paths(materialized_paths)
    return [
        (code, path)
        for code, path in entries
        if not is_reusable_dirt_entry(code, path, worktree_path, allowlist)
    ]


def describe_dirt_entries(entries: Iterable[tuple[str, str]], limit: int = 5) -> str:
    staged = 0
    unstaged = 0
    untracked = 0
    names: list[str] = []
    for code, path in entries:
        padded = (code + "  ")[:2]
        if padded.strip() == "??":
            untracked += 1
        elif padded.strip() == "!!":
            continue
        elif padded[0] not in {" ", "?", "!"}:
            staged += 1
        else:
            unstaged += 1
        names.append(path)
    if not names:
        return "no reportable changes"
    parts: list[str] = []
    if staged:
        parts.append(f"{staged} staged")
    if unstaged:
        parts.append(f"{unstaged} unstaged tracked")
    if untracked:
        parts.append(f"{untracked} untracked")
    shown = ", ".join(sorted(names)[:limit])
    if len(names) > limit:
        shown += f", +{len(names) - limit} more"
    noun = "change" if len(names) == 1 else "changes"
    return f"{len(names)} dirty {noun} ({', '.join(parts)}): {shown}"


def inspect_porcelain(
    porcelain_status: str | bytes,
    *,
    worktree_path: Path | None = None,
    materialized_paths: Iterable[object] | None = None,
) -> WorktreeInspection:
    raw = porcelain_status.encode("utf-8") if isinstance(porcelain_status, str) else porcelain_status
    entries = tuple(parse_porcelain_entries(porcelain_status))
    blocking = tuple(
        blocking_dirt_entries(
            entries,
            worktree_path=worktree_path,
            materialized_paths=materialized_paths,
        )
    )
    if not entries:
        kind = "clean"
        detail = "clean"
    elif blocking:
        kind = "owner_dirty"
        detail = describe_dirt_entries(blocking)
    else:
        kind = "orchestrator_seed_only"
        detail = describe_dirt_entries(entries)
    return WorktreeInspection(
        kind=kind,
        entries=entries,
        blocking_entries=blocking,
        fingerprint=hashlib.sha256(raw).hexdigest(),
        detail=detail,
    )


def _worktree_fingerprint(
    worktree_path: Path,
    inspection: WorktreeInspection,
    porcelain_status: bytes,
    protected_paths: Iterable[str] = (),
) -> str:
    """Hash the actual dirty state, not only the porcelain path list.

    Porcelain deliberately does not contain content hashes.  A path-only
    fingerprint would therefore accept a same-path edit made after an owner
    exited, which is precisely when we need to keep the continuation narrow.
    """
    digest = hashlib.sha256()
    digest.update(porcelain_status)
    for code, path in inspection.entries:
        digest.update(code.encode("utf-8", errors="surrogateescape"))
        digest.update(b"\0")
        digest.update(path.encode("utf-8", errors="surrogateescape"))
        digest.update(b"\0")
        if protected_path_conflict(path, protected_paths) or in_protected_body_domain(path):
            # Bind protected dirt by lstat metadata only; its body is never read.
            try:
                metadata = (worktree_path / path).lstat()
                digest.update(
                    f"protected:{metadata.st_mode:o}:{metadata.st_size}:{metadata.st_mtime_ns}\0".encode("ascii")
                )
            except OSError:
                digest.update(b"protected-unreadable-or-absent\0")
            continue
        if not is_safe_context_destination(worktree_path, path):
            digest.update(b"unsafe-path\0")
            continue
        candidate = worktree_path / path
        try:
            metadata = candidate.lstat()
        except OSError:
            # Deleted paths still have their Git status hashed above.  Include
            # a distinct marker so an unreadable path cannot masquerade as an
            # empty regular file.
            digest.update(b"unreadable-or-absent\0")
            continue
        if stat.S_ISREG(metadata.st_mode):
            digest.update(b"regular\0")
            try:
                with candidate.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
            except OSError:
                digest.update(b"read-failed\0")
        elif stat.S_ISLNK(metadata.st_mode):
            digest.update(b"symlink\0")
            try:
                digest.update(os.readlink(candidate).encode("utf-8", errors="surrogateescape"))
            except OSError:
                digest.update(b"readlink-failed\0")
        else:
            digest.update(f"mode:{metadata.st_mode:o}:size:{metadata.st_size}".encode("ascii"))
    return digest.hexdigest()


def inspect_worktree(
    worktree_path: Path | str,
    *,
    materialized_paths: Iterable[object] | None = None,
    protected_paths: Iterable[str] = (),
    frozen_base: str | None = None,
    enforce_task_paths: bool = False,
) -> WorktreeInspection:
    path = Path(worktree_path)
    protected = normalize_protected_paths(list(protected_paths or ()))
    # The shared guard runs before status can hash anything in the checkout.
    if enforce_task_paths or frozen_base is not None:
        body_refusal = protected_task_checkout_refusal(
            path, "HEAD", protected, worktree_path=path, check_index=True, frozen_base=frozen_base,
        )
    else:
        body_refusal = None
        if protected:
            metadata = inspect_protected_git_metadata(path, "HEAD", protected, worktree_path=path, check_index=True)
            if not metadata.ok:
                body_refusal = f"{metadata.reason}: {metadata.detail}"
        if not body_refusal:
            body_refusal = protected_body_checkout_refusal(path, source_paths=protected)
    if body_refusal:
        return WorktreeInspection(
            kind="protected_metadata_refused",
            entries=(),
            blocking_entries=(),
            fingerprint="",
            detail=body_refusal.removeprefix("protected_metadata_refused: "),
        )
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"],
            cwd=path,
            capture_output=True,
            check=False,
        )
    except (OSError, ValueError):
        proc = None
    if proc is None or proc.returncode != 0:
        return WorktreeInspection(
            kind="status_failed",
            entries=(),
            blocking_entries=(),
            fingerprint="",
            detail="git status could not be read",
        )
    inspection = inspect_porcelain(
        proc.stdout,
        worktree_path=path,
        materialized_paths=materialized_paths,
    )
    return WorktreeInspection(
        kind=inspection.kind,
        entries=inspection.entries,
        blocking_entries=inspection.blocking_entries,
        fingerprint=_worktree_fingerprint(path, inspection, proc.stdout, protected),
        detail=inspection.detail,
    )


def _environment_materialized_paths() -> list[str]:
    raw = os.environ.get("ORCH_MATERIALIZED_CONTEXT_PATHS", "")
    if not raw:
        return []
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return decoded if isinstance(decoded, list) else []


def task_review_freeze(
    repo: Path, task_id: str | None, status_file: Path | None, upstream_ref: str,
) -> tuple[tuple[str, ...], str | None]:
    """Load the canonical task's freeze and verify its upstream anchor."""
    if task_id is None and status_file is None:
        return (), None
    if not task_id or status_file is None:
        raise ProtectedPathPolicyError("task ID and status file must be supplied together")
    try:
        tasks = json.loads(status_file.read_text(encoding="utf-8"))["tasks"]
        if not isinstance(tasks, list):
            raise TypeError("tasks must be a list")
    except FileNotFoundError:
        if os.environ.get("PANTHEON_STATUS_ROOT"):
            raise ProtectedPathPolicyError("canonical task registry is missing") from None
        return (), None
    except (OSError, TypeError, ValueError, KeyError):
        raise ProtectedPathPolicyError("canonical task registry is invalid") from None
    matches = [item for item in tasks if isinstance(item, dict) and item.get("id") == task_id]
    if len(matches) > 1:
        raise ProtectedPathPolicyError("duplicate task records")
    task = matches[0] if matches else None
    protected = task_protected_paths(task)
    frozen_base = frozen_task_base(task)
    if frozen_base is not None:
        refusal = frozen_task_upstream_refusal(repo, frozen_base, upstream_ref)
        if refusal:
            raise ProtectedPathPolicyError(refusal)
    return protected, frozen_base


def frozen_tracked_files(repo: Path, protected: tuple[str, ...]) -> tuple[str, ...]:
    """Select the tracked file names after the caller has checked the frozen workspace."""
    tracked = []
    for path in protected:
        entry = _tree_entry(repo, "HEAD", path)
        if entry is False:
            raise ProtectedPathPolicyError(f"unreadable_metadata: frozen path {path}")
        if entry is not None and entry[0] in {"100644", "100755"}:
            tracked.append(path)
    return tuple(tracked)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect a task worktree using the shared handoff-cleanliness policy.")
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--task-id")
    parser.add_argument("--status-file", type=Path)
    parser.add_argument("--upstream-ref", default="")
    parser.add_argument("--materialized-path", action="append", default=[])
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--print-frozen-tracked", action="store_true")
    args = parser.parse_args(argv)
    try:
        protected, frozen_base = task_review_freeze(
            args.repo, args.task_id, args.status_file, args.upstream_ref,
        )
    except ProtectedPathPolicyError as error:
        print(f"worktree_cleanliness: {error}", file=os.sys.stderr)
        return 1
    inspection = inspect_worktree(
        args.repo,
        enforce_task_paths=True,
        protected_paths=protected,
        frozen_base=frozen_base,
        materialized_paths=[*_environment_materialized_paths(), *args.materialized_path],
    )
    if args.json:
        print(json.dumps({
            "kind": inspection.kind,
            "detail": inspection.detail,
            "fingerprint": inspection.fingerprint,
            "entries": list(inspection.entries),
            "blocking_entries": list(inspection.blocking_entries),
        }, ensure_ascii=False))
    elif not inspection.handoff_clean:
        print(f"worktree_cleanliness: {inspection.kind}: {inspection.detail}", file=os.sys.stderr)
    if inspection.handoff_clean and args.print_frozen_tracked and frozen_base is not None:
        try:
            for path in frozen_tracked_files(args.repo, protected):
                print(path)
        except ProtectedPathPolicyError as error:
            print(f"worktree_cleanliness: {error}", file=os.sys.stderr)
            return 1
    return 0 if inspection.handoff_clean else 1


if __name__ == "__main__":
    raise SystemExit(main())
