#!/usr/bin/env python3
from __future__ import annotations

import ctypes
import errno
import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from copy import deepcopy
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

try:  # PyYAML is optional; yaml_dump falls back to JSON without it.
    import yaml
except ImportError:  # pragma: no cover - exercised only without PyYAML
    yaml = None

import verification_evidence
import worktree_cleanliness
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATOR_DIR = ROOT / ".orchestrator"
TASK_BRIEFS_DIR = ORCHESTRATOR_DIR / "task-briefs"
EVIDENCE_DIR = ORCHESTRATOR_DIR / "evidence"
CLOSEOUT_SPEC_PATH = ORCHESTRATOR_DIR / "skills" / "task-closeout-finalization.md"
WORKER_ANCHOR_SPEC_PATH = ORCHESTRATOR_DIR / "skills" / "worker-anchor-commit.md"
SUPERVISOR_SCRIPT_NAME = "supervisor.py"
SUPERVISOR_SCRIPT_REL = f".orchestrator/{SUPERVISOR_SCRIPT_NAME}"
SUPERVISOR_SCRIPT_PATH = ORCHESTRATOR_DIR / SUPERVISOR_SCRIPT_NAME
DEFAULT_CONFIG_PATH = ORCHESTRATOR_DIR / "config.json"
LOCAL_CONFIG_PATH = ORCHESTRATOR_DIR / "config.local.json"
CONFIG_SCHEMA_PATH = ORCHESTRATOR_DIR / "config.schema.json"
# The orchestrator was ported from a project called Pantheon and its environment
# contract still carries that name. Workers are running with the old variables
# set right now, and a worker's environment is fixed when it is spawned, so the
# old names cannot simply be replaced -- they are read here for as long as any
# process started under them can still be alive. New spawns get both.
CONFIG_PATH_ENV_VAR = "ORCH_CONFIG_PATH"
LEGACY_CONFIG_PATH_ENV_VAR = "PANTHEON_CONFIG_PATH"
STATUS_ROOT_ENV_VAR = "ORCH_STATUS_ROOT"
LEGACY_STATUS_ROOT_ENV_VAR = "PANTHEON_STATUS_ROOT"
# Set by a rollout for the watchdog it runs, and so for the supervisor that starts.
RUNTIME_SELECTION_ENV_VAR = "ORCH_RUNTIME_SELECTION"
PLANNING_STATE_PATH = ORCHESTRATOR_DIR / "planning-state.json"
DEFAULT_PLANNING_SHARED_FILES = [
    ROOT / "docs" / "02-architecture" / "consensus" / "phase1" / "README.md",
    ROOT / "docs" / "02-architecture" / "consensus" / "phase1" / "planning-session.json",
    ROOT / "docs" / "02-architecture" / "consensus" / "phase1" / "pantheon-backend-completion-checklist.md",
]
def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an orchestrator timestamp into an aware UTC datetime.

    :func:`parse_iso_timestamp` returns whatever the string carried, so a naive
    document reads back naive and comparing it against ``datetime.now(UTC)``
    raises. Callers that do arithmetic want one timezone: treat a naive stamp
    as UTC (every writer here emits ``Z``) and convert an offset stamp to UTC.
    """
    parsed = parse_iso_timestamp(value)
    if parsed is None:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


# The time of day as it is written: hour, minute, second, fraction and zone, each if it is there.
CLOCK_TIME_RE = re.compile(r"[T ]\d{2}(?::?(\d{2})(?::?(\d{2})(?:[.,](\d+))?)?)?(Z|[+-]\d{2}(?::?\d{2}){0,2})?$")


def exact_utc_timestamp(value: Any) -> datetime | None:
    """The one instant that a record names, or None if it leaves out part of it.

    Parsing fills in what is missing: `21:26Z` becomes 21:26:00, and digits after the
    sixth decimal are dropped. Two times that are equal only that way prove nothing.
    Another zone or spelling of the same instant is the same instant.
    """
    clock = CLOCK_TIME_RE.search(value.strip()) if isinstance(value, str) else None
    if clock is None or clock[2] is None or clock[4] is None or (clock[3] or "")[6:].strip("0"):
        return None
    return parse_utc_timestamp(value)


def isoformat_utc(value: datetime) -> str:
    """Render ``value`` the way :func:`utc_now` renders the current time."""
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def write_text_if_changed(path: Path, content: str) -> bool:
    """Write ``content`` only when it differs; return whether it was written."""
    existing = path.read_text(encoding="utf-8") if path.exists() else None
    if existing == content:
        return False
    ensure_parent(path)
    path.write_text(content, encoding="utf-8")
    return True


def yaml_dump(payload: dict[str, Any]) -> str:
    """Serialize ``payload`` as YAML, falling back to JSON without PyYAML."""
    if yaml is not None:
        return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def strip_json_comments(text: str) -> str:
    """Remove `//` and `/* */` comments that sit outside string literals.

    A plain ``re.sub(r"//.*?$", ...)`` also eats the second half of every URL
    in the document, turning `"https://github.com/x"` into an unterminated
    `"https:` and reporting the resulting stray newline as an "Invalid control
    character" hundreds of lines away from the real defect. Scanning for string
    boundaries keeps the tolerance for commented config without inventing a
    corruption that was never in the file.
    """
    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if char == "\\" and index + 1 < length:
                out.append(text[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index)
            index = length if newline == -1 else newline
            continue
        if text.startswith("/*", index):
            close = text.find("*/", index + 2)
            index = length if close == -1 else close + 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def load_json(path: Path, default: Any | None = None) -> Any:
    if not path.exists():
        return deepcopy(default)
    last_error: json.JSONDecodeError | None = None
    for attempt in range(10):
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return deepcopy(default)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            # Report the error from the file as written. A sanitizer failure
            # describes a document nobody has on disk, which sends whoever is
            # reading the traceback after the wrong defect.
            last_error = exc
            sanitized = strip_json_comments(text)
            sanitized = re.sub(r",(\s*[}\]])", r"\1", sanitized)
            if sanitized != text:
                try:
                    return json.loads(sanitized)
                except json.JSONDecodeError:
                    pass
            if attempt < 9:
                time.sleep(0.05 * (attempt + 1))
    if last_error is not None:
        raise last_error
    return deepcopy(default)


def write_json(path: Path, payload: Any) -> None:
    ensure_parent(path)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(serialized)
        handle.flush()
        os.fsync(handle.fileno())
        temp_path = Path(handle.name)
    os.replace(temp_path, path)


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    last_error: json.JSONDecodeError | None = None
    for attempt in range(10):
        rows: list[dict[str, Any]] = []
        try:
            for line in split_jsonl_lines(path.read_text(encoding="utf-8")):
                row = parse_jsonl_line(line)
                if row is not BLANK_JSONL_LINE:
                    rows.append(row)
            return rows
        except json.JSONDecodeError as exc:
            last_error = exc
            if attempt < 9:
                time.sleep(0.05 * (attempt + 1))
    if last_error is not None:
        raise last_error
    return []


def _has_name(path: Path, file: os.stat_result) -> bool:
    try:
        return os.path.samestat(path.stat(), file)
    except FileNotFoundError:
        return False


@contextmanager
def locked_jsonl(path: Path, mode: str) -> Iterator[BinaryIO]:
    """Open a JSONL file and hold its one cross-process lock.

    Appending, rotating and reading a log all go through here, so none of them
    can see the file between another's truncation and write-back. The lock is
    on the file itself, not on the `<name>.lock` the event queue already holds
    around `append_jsonl`, and a reader needs no write permission for it. Never
    nest two of these on one path: each open is a separate lock holder.
    """
    while True:
        handle = path.open(mode)
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH if mode == "rb" else fcntl.LOCK_EX)
            if not _has_name(path, os.fstat(handle.fileno())):
                continue  # Replaced while waiting; what was locked is no longer the log.
            yield handle
            if mode != "rb":
                handle.flush()  # Before the lock goes, not when the file closes.
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return
        finally:
            handle.close()


def split_jsonl_lines(raw_text: str) -> list[str]:
    """Split JSONL text on physical LF/CRLF record boundaries only.

    Unlike ``str.splitlines()``, this does not treat valid JSON string
    characters such as U+0085, U+2028 or U+2029 as record separators.
    """
    lines = raw_text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


BLANK_JSONL_LINE = object()
APPEND_ID_FIELD = "append_id"
# As `append_jsonl` writes it, last. Inside a string its quotes would be escaped.
APPEND_ID_RE = re.compile(rf'"{APPEND_ID_FIELD}": "([0-9a-f]{{32}})"\}}\s*$')
APPEND_ID_MIN_BYTES = len(f'"{APPEND_ID_FIELD}": ""}}') + 32
APPEND_ID_BYTES_RE = re.compile(rb'"%b": "([0-9a-f]{32})"\}\s*?$' % APPEND_ID_FIELD.encode(), re.MULTILINE)


def parse_jsonl_line(line: str) -> Any:
    """The one JSON value that a physical line consists of, or `BLANK_JSONL_LINE`.

    Every reader and the rotation ask here whether a line is a whole record.
    JSON's own blanks around it are no damage; anything else beside it, such as
    a second record after a bare CR, raises `json.JSONDecodeError`. Readers get
    the payload that was appended, without the id that only its writer needs.
    """
    line = line.strip(" \t\r")
    if not line:
        return BLANK_JSONL_LINE
    value = json.loads(line)
    if isinstance(value, dict):
        value.pop(APPEND_ID_FIELD, None)
    return value


def _is_unfinished_jsonl_line(line: bytes) -> bool:
    """Whether the writer of a line without LF may still be at it.

    Data after a first value is damage that no further writing repairs, so such
    a line is over: it stays one line, and strict readers keep refusing it.
    """
    try:
        return not isinstance(parse_jsonl_line(line.decode("utf-8")), dict)
    except ValueError as exc:
        return getattr(exc, "msg", None) != "Extra data"


class UnclearJsonlRecordsError(ValueError):
    """A log holds records of which nothing tells whether they are copies of others or records of their own."""


class JsonlHistory(NamedTuple):
    """Every record that is still in a log file, once, by the file that holds it; the live log is the first.

    The last file has what an older release cut from under this one's appends.
    Records are in the order written inside one file and in no provable order across files.
    """

    files: list[list[str]]
    archived_at: datetime | None  # When records last went into an archive, where nobody reads them back.


def _read_log_files(path: Path) -> tuple[int, bytes, list[tuple[_RetiredLog, _SplitLog]], bytes]:
    """The live log, after its inode, what each file that is still being retired was rotated with and got late,
    and the records that this release appended and that are in none of them any more."""
    with _rotation_lock(path, fcntl.LOCK_SH), locked_jsonl(path, "rb") as handle:
        retired_logs = [
            (retired, _split_retired_log(path, retired, retired.path.read_bytes())) for retired in _retired_logs(path)
        ]
        inode = os.fstat(handle.fileno()).st_ino
        live = _mended(path, inode, handle.read())
        known = {retired.inode for retired, _split in retired_logs}
        appended = [copy for inode, copy in _append_copies(path).items() if inode not in known]
        stored = (live, *(part for _retired, split in retired_logs for part in (split.rotated, split.late)))
        return inode, live, retired_logs, _lost_records(path, appended, stored)


def _append_id_of(line: str) -> str | None:
    """The `append_id` that a line shows, also if the line is damaged or somebody wrote its fields in another order."""
    if found := APPEND_ID_RE.search(line):
        return found[1]
    if f'"{APPEND_ID_FIELD}"' in line:
        with suppress(ValueError):
            value = json.loads(line)
            if isinstance(value, dict) and value.get(APPEND_ID_FIELD):
                return str(value[APPEND_ID_FIELD])
    return None


def _is_same_record(left: str, right: str) -> bool:
    """Whether two lines are one record written twice. The same id does not say so: all of it has to be the same."""
    if left.strip(" \t\r") == right.strip(" \t\r"):
        return True
    try:  # As text, because Python takes 1, 1.0 and true for equal.
        one, other = (json.dumps(json.loads(line), sort_keys=True) for line in (left, right))
    except ValueError:
        return False
    return one == other


def _lines_read_once(parts: Iterable[bytes], read: dict[str, str], *, strict: bool = True) -> list[str]:
    """The lines of `parts`, without copies of the records that are in `read` by their `append_id`.

    A line that has the id of another record and is not a copy of it is damaged or forged. It
    is never dropped: `strict` refuses with `UnclearJsonlRecordsError`, without it both are read.
    """
    lines = []
    for line in (line for part in parts for line in split_jsonl_lines(part.decode("utf-8"))):
        if append_id := _append_id_of(line):
            if (known := read.setdefault(append_id, line)) is not line:
                if _is_same_record(known, line):
                    continue
                if strict:
                    raise UnclearJsonlRecordsError(f"two different records have the {APPEND_ID_FIELD} {append_id}")
        lines.append(line if line.strip(" \t\r") else "")
    return lines


def _refuse_unclear(path: Path, retired_logs: list[tuple[_RetiredLog, _SplitLog]]) -> None:
    for retired, split in retired_logs:
        if split.unclear:
            raise UnclearJsonlRecordsError(
                f"an older release rewrote {retired.path.name} of {path.name}, and nothing it left tells "
                "its copies from independent records with the same text")


def read_jsonl_history(path: Path) -> JsonlHistory:
    """Refuses with `UnclearJsonlRecordsError` where a record cannot be told from a copy of another."""
    live_inode, live, retired_logs, lost = _read_log_files(path)
    _refuse_unclear(path, retired_logs)
    # Taken after the read, so an archive that is only being made counts as one too many, never too few.
    pending = {retired.archive for retired, _split in retired_logs}
    archived_at = [
        version[-1] for archive, version in _archives(path).items()
        if archive.name.removeprefix(LATE_ARCHIVE_PREFIX) not in pending
    ]
    with suppress(FileNotFoundError):  # An older Supervisor is archiving it right now.
        archived_at.append(_older_rotation_path(path).stat().st_ctime_ns)

    copies: dict[int, bytes] = {}  # A rotation starts the next log with copies of the last records of this one.
    read: dict[str, str] = {}
    files = []
    for inode, first, late in (
        *((retired.inode, split.rotated, split.late) for retired, split in retired_logs), (live_inode, live, b""),
    ):
        files.append(_lines_read_once((_without_copies(path, first, copies.pop(inode, b"")), late), read))
        for retired, split in retired_logs:
            if retired.inode == inode and retired.kept:
                copies[retired.replaced_by] = _ended(split.rotated)[-retired.kept:]
    files = [files.pop(), *files]
    if lost := _lines_read_once((lost,), read):
        files.append(lost)
    return JsonlHistory(files, datetime.fromtimestamp(max(archived_at) / 1e9, UTC) if archived_at else None)


def _without_copies(log_path: Path, data: bytes, copies: bytes) -> bytes:
    """A log without the records that the rotation which started it copied from the one before."""
    if not copies:
        return data
    if data.startswith(copies) and not any(read.startswith(copies) for read in _read_by_older_clis(log_path, copies)):
        return data[len(copies):]
    # An older CLI rewrote it. A copy with an `append_id` still says so itself, another one does not.
    copied = {line for line in copies.split(b"\n") if line.strip() and not APPEND_ID_RE.search(line.decode("utf-8"))}
    if copied.intersection(data.split(b"\n")):
        raise UnclearJsonlRecordsError(
            f"an older release rewrote {log_path.name}, and nothing it left tells its copies from independent records")
    return data


def read_jsonl_lines(path: Path, *, strict: bool = True) -> list[str]:
    """Every physical line of a JSONL file, then what its rotated-out predecessors received late.

    Within one file the lines are in the order written; `read_jsonl_history` says where one ends.
    `strict` refuses with `UnclearJsonlRecordsError` what may be a copy; without it, it is read again.
    """
    _inode, live, retired_logs, lost = _read_log_files(path)
    parts = (live, *(split.late for _retired, split in retired_logs), lost)
    if strict:
        _refuse_unclear(path, retired_logs)
        _lines_read_once((*(split.rotated for _retired, split in retired_logs), *parts), {})  # Refuses, too.
    return _lines_read_once(parts, {}, strict=strict)


def append_jsonl(path: Path, payload: dict[str, Any], *, keep_copy: bool = False) -> None:
    """Append one JSONL record, first ending a last line that has no LF.

    Strict readers accept a complete last record without LF, so writing
    straight after it would glue two records into one unreadable line. No byte
    of a log is ever rewritten in place, not even one of the record's own: a
    release without this lock can cut the file between any look at it and a
    write at a position. A damaged last line stays damaged and strict reads
    continue to refuse it. If such a release put back a line without LF, or cut
    the record itself in two, the log is exchanged for a mended one (`_mended`).

    Returns only once the record is a line of the log, of a rotated-out log or
    of an archive. A release without this lock can truncate the log or move it
    away around the write, another writer can then store an equal payload in
    the same place, and a rotation can take the file before anybody looks. So
    each record carries an `append_id` of its own, only a whole line with that
    id is this record, and it is written again only if there is none.

    A release without the lock can also have read the log before the record came and
    replace the log by what it read long after this returned. Nothing on disk tells that
    it is about to. So for a log that is rotated, `keep_copy` stores the record beside the
    log as well, where only this release writes, and readers find it there. That copy counts
    from when the record is known to be stored: one of an append that failed is no record.
    """
    ensure_parent(path)
    line = json.dumps({**payload, APPEND_ID_FIELD: uuid.uuid4().hex}, ensure_ascii=False).encode("utf-8")
    known = _archives(path)
    while True:
        with locked_jsonl(path, "a+b") as handle:
            end_line = b""
            if end := handle.seek(0, os.SEEK_END):
                handle.seek(end - 1)  # Not relative: it can be truncated by now.
                end_line = b"" if handle.read(1) == b"\n" else b"\n"
            confirm = _copy_append(path, os.fstat(handle.fileno()).st_ino, line) if keep_copy else None
            # Append mode writes at EOF regardless of the read position.
            handle.write(end_line + b" " + line + b"\n")
            handle.flush()
            written = os.fstat(handle.fileno())
            start = os.lseek(handle.fileno(), 0, os.SEEK_CUR) - len(line) - 2
            is_log = _has_name(path, written)
            stored = os.pread(handle.fileno(), len(line) + 3, max(0, start - 1))
            if is_log and _has_line(stored, line, at_start=start <= 0):
                if confirm:
                    confirm()
                return
        # After the log's own lock: rotations take the two in the opposite order.
        if keep_copy and is_log:
            try:
                _exchange_for_mended(path)
            except OSError as exc:  # Readers mend what they read, and the record is written again.
                print(f"Warning: {path} is mended later: {exc}", file=sys.stderr)
        with _rotation_lock(path, fcntl.LOCK_SH):
            if _is_stored(path, written, known, line):
                if confirm:
                    confirm()
                return


UNCONFIRMED_COPY = b"?"  # Before a copy whose append has not succeeded. No JSON value starts with it.


def _append_copy_path(log_path: Path, inode: int) -> Path:
    return _retired_log_dir(log_path) / f"{inode}.appended"


def _append_copies(log_path: Path) -> dict[int, bytes]:
    """What this release appended to each log file that is not archived yet, by the inode of the file."""
    return {int(copy.stem): copy.read_bytes() for copy in sorted(_retired_log_dir(log_path).glob("*.appended"))}


def _copy_append(log_path: Path, inode: int, line: bytes) -> Callable[[], None]:
    """Store a record that is about to be appended to the log, which is locked and has this inode.

    Returns what confirms the copy. That only replaces one byte, so it needs no more space
    and cannot fail for the lack of it after the record is in the log.
    """
    copy_path = _append_copy_path(log_path, inode)
    copy_path.parent.mkdir(parents=True, exist_ok=True)
    with copy_path.open("ab") as copy:
        if not copy.tell():
            copy.write(b"%d" % time.time_ns())  # Older archives have none of these records.
        copy.write(b"\n")  # What an interrupted write left before it stays a line of its own.
        at, file = copy.tell(), os.fstat(copy.fileno())
        copy.write(UNCONFIRMED_COPY + line + b"\n")

    def confirm() -> None:
        with suppress(FileNotFoundError), copy_path.open("r+b") as copy:
            if os.path.samestat(os.fstat(copy.fileno()), file):  # Else the log is archived, and its copies are gone.
                copy.seek(at)
                copy.write(b" ")

    return confirm


def _lost_records(log_path: Path, copies: Iterable[bytes], stored: Iterable[bytes]) -> bytes:
    """The whole records of `copies` that are no line of `stored`, and of no other log file or archive either.

    Only an older CLI cuts a log, and never before it has archived what it read. A copy that
    was not confirmed is of an append that failed or was interrupted: it proves nothing.
    """
    archives = _archives(log_path)
    if not any(_is_older_cli_archive(log_path, path) for path in archives):
        return b""
    copies = list(copies)
    records = {
        line.strip(b" \t\r"): None for copy in copies for line in copy.split(b"\n")
        if not line.startswith(UNCONFIRMED_COPY) and APPEND_ID_BYTES_RE.search(line)}

    def elsewhere() -> Iterator[bytes]:
        for path in (log_path, *(retired.path for retired in _retired_logs(log_path))):
            with suppress(FileNotFoundError):
                yield path.read_bytes()
        since = min(int(copy.partition(b"\n")[0] or 0) for copy in copies if copy) - 10**9
        for path, version in archives.items():
            if version[-1] >= since:
                with suppress(FileNotFoundError, EOFError):  # What is still being archived is still in its log.
                    yield gzip.decompress(path.read_bytes())

    for source in (stored, elsewhere()):
        for part in source if records else ():
            for line in part.split(b"\n"):
                records.pop(line.strip(b" \t\r"), None)
    return b"".join(line + b"\n" for line in records)


def _mended(log_path: Path, inode: int, data: bytes) -> bytes:
    """What a log file, or a part of it, holds without the traces of an append that met an older release.

    That release can put back a last line without LF just before the record, which glues the
    two. It can also replace the start of the file by the lines it kept while the record is
    there already, and leaves the end of a longer record behind them. And an append that
    failed can leave the start of its record. The copy of each record says which bytes those
    are, exactly; every other byte, damaged or not, is what it was.
    """
    try:
        since, *copies = _append_copy_path(log_path, inode).read_bytes().split(b"\n")
    except FileNotFoundError:
        return data
    written = {found[1]: b" " + copy[1:] for copy in copies if (found := APPEND_ID_BYTES_RE.search(copy))}
    failed = [b" " + copy[1:] for copy in copies if copy.startswith(UNCONFIRMED_COPY)]
    whole = set(written.values())

    def by_line(data: bytes) -> bytes:
        lines: list[bytes] = []
        for line in data.split(b"\n"):
            found = None if line in whole else APPEND_ID_BYTES_RE.search(line)
            own = written.get(found[1], b"") if found else b""
            if own and line.endswith(own[1:]) and line.strip(b" \t\r") != own[1:]:
                begin = len(line) - (len(own) if line.endswith(own) else len(own) - 1)
                lines += [line[:begin], line[begin:]]
            elif own and own[1:] != line.strip(b" \t\r") and (before := _before_end_of_record(line, own)) is not None:
                lines += [before] if before else []
            elif failed and line.startswith(b" ") and (rest := _after_failed_append(line, failed)) is not None:
                lines += [rest] if rest else []
            else:
                lines.append(line)
        return b"\n".join(lines)

    data = by_line(data)
    for path, version in sorted(_archives(log_path).items(), key=lambda item: item[1][-1], reverse=True):
        if not _is_older_cli_archive(log_path, path) or version[-1] < int(since or 0) - 10**9:
            continue
        try:
            kept = by_line(gzip.decompress(path.read_bytes())).splitlines(keepends=True)
        except (FileNotFoundError, EOFError):  # It is still being written, so its log is not rewritten yet.
            continue
        for number in range(len(kept) + 1):
            if number < len(kept) and not data.startswith(kept[number]):
                continue
            tail = b"".join(kept[number:])
            if not data.startswith(tail):
                continue
            end = data.find(b"\n", len(tail)) + 1
            if data[data.rfind(b"\n", 0, len(tail)) + 1:max(0, end - 1)] in whole:
                continue  # It starts like what was kept.
            left = data[len(tail):end]
            if left.strip() and any(len(left) <= len(own) and (own + b"\n").endswith(left) and left != own[1:] + b"\n" for own in whole):
                data = (_ended(tail) if tail else b"") + data[end:]
                break
    return data


def _is_whole_record(line: bytes) -> bool:
    try:
        return isinstance(parse_jsonl_line(line.decode("utf-8")), dict)
    except ValueError:
        return False


def _before_end_of_record(line: bytes, own: bytes) -> bytes | None:
    """What precedes the end of a record on the line it was left on: nothing or a whole record; else None."""
    same = len(os.path.commonprefix([line[::-1], own[::-1]]))
    for length in range(same, APPEND_ID_MIN_BYTES - 1, -1):
        before = line[:-length]
        if not before.strip() or _is_whole_record(before):
            return before.strip() and before
    return None


def _after_failed_append(line: bytes, failed: Iterable[bytes]) -> bytes | None:
    """What follows, on one line, the start of a record whose append failed, or None if the line does not start so."""
    if _is_whole_record(line):
        return None
    for own in failed:
        same = len(os.path.commonprefix([line, own]))
        if same == len(own):
            continue  # All of it is there.
        for length in range(same, 1, -1):
            rest = line[length:]
            if not rest or _is_whole_record(rest):
                return rest
    return None


def _exchange_for_mended(path: Path) -> None:
    """Put a mended log in the place of a damaged one, as a rotation that keeps every record.

    The damaged file is retired as any other: writers that have it open are waited for, and
    a cut by an older release meanwhile is told from what was read.
    """
    archive_dir = _archive_dirs(path)[1]
    with _rotation_lock(path, fcntl.LOCK_EX):
        with locked_jsonl(path, "a+b") as handle:
            handle.seek(0)
            data = handle.read()
            if _mended(path, os.fstat(handle.fileno()).st_ino, data) == data:
                return
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            _rotate_locked_log(path, handle, f"{path.stem}-{stamp}", ".jsonl.gz", sys.maxsize, archive_dir)
        _settle_retired_logs(path, archive_dir)


def _has_line(data: bytes, line: bytes, *, at_start: bool = True) -> bool:
    """Whether `line` is a whole physical line of `data`, which is the start of a file or else begins inside one."""
    data = b"\n" + data if at_start else data
    return b"\n " + line + b"\n" in data or b"\n" + line + b"\n" in data


def _is_stored(path: Path, written: os.stat_result, known: dict[Path, tuple[int, ...]], line: bytes) -> bool:
    """Whether an appended record is anywhere, while no rotation of this release can move it.

    An older release archives what it read before it truncates or removes the log, so
    the log is read first. An archive that existed before the write cannot have it.
    """
    for _ in range(OLDER_ROTATION_POLLS):
        if not _has_name(_older_rotation_path(path), written):
            break
        time.sleep(0.05)  # Moved away and being archived; what that copies is not decided yet.
    else:
        raise OSError(errno.ETIMEDOUT, "an older release took the log and has not archived it", str(path))
    for log in (path, *(retired.path for retired in _retired_logs(path))):
        with suppress(FileNotFoundError):
            if _has_line(log.read_bytes(), line):
                return True
    for archive, version in _archives(path).items():
        if known.get(archive) != version:
            try:
                if _has_line(gzip.decompress(archive.read_bytes()), line):
                    return True
            except EOFError as exc:
                raise OSError(errno.EIO, "the archive of an older release is incomplete", str(archive)) from exc
    return False


def deep_merge(base: Any, overlay: Any) -> Any:
    if isinstance(base, dict) and isinstance(overlay, dict):
        merged = deepcopy(base)
        for key, value in overlay.items():
            if key in merged:
                merged[key] = deep_merge(merged[key], value)
            else:
                merged[key] = deepcopy(value)
        return merged
    if isinstance(base, list) and isinstance(overlay, list):
        return deepcopy(overlay)
    return deepcopy(overlay)


class ConfigError(RuntimeError):
    """The orchestrator configuration is missing, malformed or outside its contract."""


# These settings belonged to retired control paths. Strip them before schema
# validation so a deployed, gitignored config.json from the prior release does
# not prevent the Supervisor from starting; their behavior is not retained.
RETIRED_CONFIG_KEYS: frozenset[str] = frozenset({"worker_tree_guard"})


def retire_config_keys(config: Any) -> Any:
    if not isinstance(config, dict):
        return config
    retired = {key: value for key, value in config.items() if key not in RETIRED_CONFIG_KEYS}
    reassignment = retired.get("worker_reassignment")
    if isinstance(reassignment, dict) and isinstance(reassignment.get("review_churn"), dict):
        retired["worker_reassignment"] = {
            **reassignment,
            "review_churn": {
                key: value for key, value in reassignment["review_churn"].items()
                if key not in {"reassign_after_reopens", "require_different_account_pool", "escalate_to_human_after_reopens"}
            },
        }
    return retired


@lru_cache(maxsize=1)
def config_validator() -> Draft202012Validator:
    try:
        schema = json.loads(CONFIG_SCHEMA_PATH.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Unable to load config schema {CONFIG_SCHEMA_PATH}: {exc}") from exc
    return Draft202012Validator(schema)


def validate_config(config: Any, *, source: str | Path) -> dict[str, Any]:
    """Validate one base, overlay or merged config and return it unchanged."""
    if not isinstance(config, dict):
        raise ConfigError(f"Orchestrator config {source} must contain a JSON object")
    errors = sorted(
        config_validator().iter_errors(config),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if errors:
        details: list[str] = []
        for error in errors[:10]:
            location = ".".join(str(part) for part in error.absolute_path) or "<root>"
            details.append(f"{location}: {error.message}")
        if len(errors) > 10:
            details.append(f"... and {len(errors) - 10} more validation errors")
        raise ConfigError(f"Invalid orchestrator config {source}: " + "; ".join(details))
    return config


def load_config_document(path: Path) -> dict[str, Any]:
    """Read and validate a single config document without any fallback source."""
    if not path.is_file():
        raise ConfigError(
            f"Orchestrator config does not exist: {path}. "
            "Run `make bootstrap` for a development checkout or pass --config explicitly."
        )
    try:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            raise ConfigError(f"Orchestrator config is empty: {path}")
        payload = json.loads(text)
    except ConfigError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Unable to parse orchestrator config {path}: {exc}") from exc
    return validate_config(retire_config_keys(payload), source=path)


def resolve_path(value: str | Path | None) -> Path | None:
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = ROOT / path
    return path


def relpath(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def evidence_dir(config: dict[str, Any]) -> Path:
    configured = config.get("paths", {}).get("evidence_dir")
    path = resolve_path(configured) if configured else EVIDENCE_DIR
    if path is None:
        return EVIDENCE_DIR
    return path


def load_config(
    config_path: str | Path | None = None,
    *,
    overlay_paths: list[str | Path] | tuple[str | Path, ...] | None = None,
) -> dict[str, Any]:
    """Load the one authoritative config plus explicit local overlays.

    The tracked example is bootstrap input only and is never a runtime
    fallback. The repository's default config gets its sibling local overlay;
    an explicitly selected external config is self-contained unless callers
    explicitly provide overlay paths.
    """
    selected_path = config_path
    if selected_path is None:
        selected_path = str(
            os.environ.get(CONFIG_PATH_ENV_VAR)
            or os.environ.get(LEGACY_CONFIG_PATH_ENV_VAR)
            or ""
        ).strip() or None
    if selected_path:
        config_file = resolve_path(selected_path)
    else:
        status_root = authoritative_status_root()
        if status_root is not None:
            config_file = status_root / ".orchestrator" / "config.json"
        else:
            config_file = DEFAULT_CONFIG_PATH
    if config_file is None:
        raise RuntimeError("Unable to resolve orchestrator config path")
    config = load_config_document(config_file)
    selected_overlays: tuple[str | Path, ...]
    if overlay_paths is not None:
        selected_overlays = tuple(overlay_paths)
    elif config_file == DEFAULT_CONFIG_PATH or (
        authoritative_status_root() is not None
        and config_file == authoritative_status_root() / ".orchestrator" / "config.json"
    ):
        local_path = config_file.with_name("config.local.json")
        selected_overlays = (local_path,)
    else:
        selected_overlays = ()
    applied = [config_file]
    for raw_overlay_path in selected_overlays:
        overlay_path = resolve_path(raw_overlay_path)
        if overlay_path is None or not overlay_path.exists():
            continue
        config = deep_merge(config, load_config_document(overlay_path))
        applied.append(overlay_path)
    validated = validate_config(config, source=" + ".join(str(path) for path in applied))
    status_root = authoritative_status_root()
    if status_root is not None and (selected_path is None or not Path(selected_path).is_absolute()):
        return anchor_config_paths(validated, status_root)
    return validated


def config_path(config: dict[str, Any], key: str, default: str | None = None) -> Path:
    if key == "status_file" and default is None:
        default = str(ROOT / "ai-status.json")
    value = config.get("paths", {}).get(key, default)
    path = resolve_path(value)
    if path is None:
        raise KeyError(f"Missing config path for {key}")
    return path


def repo_root_for_config(config: dict[str, Any]) -> Path:
    return config_path(config, "status_file").parents[0]


def authoritative_status_root(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve the status root the orchestrator declared for the current process.

    A hook executable does not have to live in the checkout whose approval
    queue is authoritative: the Claude hook wiring pins one absolute
    ``permission_broker.py`` path, while ``PANTHEON_STATUS_ROOT`` names the
    fleet that actually owns the worker, its queue, and its permission rules.
    Module-level ``ROOT`` is derived from ``__file__`` and therefore answers
    "which copy of the code am I", not "which fleet am I acting for".

    Resolution fails closed. An unset, blank, relative, missing, or
    non-orchestrator value returns ``None`` so callers keep their existing
    ``ROOT``-relative behaviour instead of guessing at another root.
    """
    source = env if env is not None else os.environ
    raw = str(
        source.get(STATUS_ROOT_ENV_VAR) or source.get(LEGACY_STATUS_ROOT_ENV_VAR) or ""
    ).strip()
    if not raw:
        return None
    candidate = Path(os.path.expanduser(raw))
    if not candidate.is_absolute():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_dir():
        return None
    if not (resolved / ".orchestrator" / "config.json").is_file():
        return None
    return resolved


def anchor_config_paths(config: dict[str, Any], root: Path) -> dict[str, Any]:
    """Return a copy of ``config`` whose relative ``paths`` resolve under ``root``.

    ``resolve_path`` anchors relative values to the module-level ``ROOT``, so a
    config carried across checkouts silently points at the wrong state files.
    Absolute entries are left untouched: those are explicit operator overrides.
    """
    anchored = deepcopy(config)
    paths = anchored.get("paths")
    if not isinstance(paths, dict):
        return anchored
    for key, value in list(paths.items()):
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        candidate = Path(os.path.expanduser(text))
        if candidate.is_absolute():
            continue
        paths[key] = str(root / candidate)
    return anchored


def load_config_for_status_root(root: Path) -> dict[str, Any]:
    """Load ``root``'s orchestrator config with every relative path anchored to it."""
    selected_path = str(os.environ.get(CONFIG_PATH_ENV_VAR) or "").strip()
    if selected_path:
        config = load_config(selected_path)
    else:
        local_path = root / ".orchestrator" / "config.local.json"
        config = load_config(
            root / ".orchestrator" / "config.json",
            overlay_paths=(local_path,),
        )
    return anchor_config_paths(config, root)


def _expand_workspace_path(value: Any, *, base: Path) -> Path:
    path = Path(os.path.expanduser(str(value)))
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def delivery_workspace_root(config: dict[str, Any], metadata: dict[str, Any] | None = None) -> Path:
    repo_root = repo_root_for_config(config)
    raw_path = (metadata or {}).get("workspace_path")
    if raw_path:
        return _expand_workspace_path(raw_path, base=repo_root)
    return repo_root


def delivery_status_root(config: dict[str, Any], metadata: dict[str, Any] | None = None) -> Path:
    repo_root = repo_root_for_config(config)
    raw_path = (metadata or {}).get("status_root")
    if raw_path:
        return _expand_workspace_path(raw_path, base=repo_root)
    return repo_root


def delivery_runtime_env(config: dict[str, Any], metadata: dict[str, Any] | None = None) -> dict[str, str]:
    workspace_root = delivery_workspace_root(config, metadata)
    status_root = delivery_status_root(config, metadata)
    result = {
        "ORCH_WORKTREE_ROOT": str(workspace_root),
        "ORCH_STATUS_ROOT": str(status_root),
        "ORCH_WORKSPACE_PATH": str(workspace_root),
        # The Pantheon-prefixed names are the orchestrator's original contract,
        # from the project this was ported from. Every worker prompt, task
        # script and skill document in the tree still names them, so they are
        # set alongside the new ones rather than replaced. Removing them is a
        # separate change that has to update those callers first.
        "PANTHEON_WORKTREE_ROOT": str(workspace_root),
        "PANTHEON_STATUS_ROOT": str(status_root),
    }
    config_path = str(
        os.environ.get(CONFIG_PATH_ENV_VAR)
        or os.environ.get(LEGACY_CONFIG_PATH_ENV_VAR)
        or ""
    ).strip()
    if config_path:
        result[CONFIG_PATH_ENV_VAR] = config_path
    materialized_context = (metadata or {}).get("materialized_context_files")
    if isinstance(materialized_context, list):
        # task_finalize.sh invokes the shared policy in a separate process, so
        # carry only Supervisor-originated paths explicitly rather than giving
        # it a second path classifier or a broad repository allowlist.
        result["ORCH_MATERIALIZED_CONTEXT_PATHS"] = json.dumps(
            [str(path) for path in materialized_context], ensure_ascii=False
        )
    actor_name = str((metadata or {}).get("target_display_name") or "").strip()
    if actor_name:
        # The live Supervisor has already authorized this dispatch target from
        # its merged fleet config. A task branch can carry a newer tracked
        # config which no longer declares a legacy lane, while its status-root
        # overlay only declares current physical slots. Carry the authorized
        # target into the worker so prompt identity, AI_NAME and official
        # ai-status actor authority cannot drift across branch revisions.
        existing = [
            item.strip()
            for item in str(os.environ.get("AI_STATUS_EXTRA_AGENTS") or "").split(",")
            if item.strip()
        ]
        extras = list(dict.fromkeys([*existing, actor_name]))
        result["AI_NAME"] = actor_name
        result["AI_STATUS_EXTRA_AGENTS"] = ",".join(extras)
    return result


def github_cli_config_dir(env: Mapping[str, str] | None = None) -> Path:
    source = env or os.environ
    configured = str(source.get("GH_CONFIG_DIR") or "").strip()
    if configured:
        return Path(os.path.expanduser(configured))
    xdg_config_home = str(source.get("XDG_CONFIG_HOME") or "").strip()
    if xdg_config_home:
        return Path(os.path.expanduser(xdg_config_home)) / "gh"
    home = str(source.get("HOME") or str(Path.home())).strip() or str(Path.home())
    return Path(os.path.expanduser(home)) / ".config" / "gh"


def preserve_github_cli_auth_env(env: dict[str, str], source_env: Mapping[str, str] | None = None) -> None:
    if env.get("GH_CONFIG_DIR"):
        env["GH_CONFIG_DIR"] = os.path.expanduser(str(env["GH_CONFIG_DIR"]))
        return
    config_dir = github_cli_config_dir(source_env)
    if config_dir.exists():
        env["GH_CONFIG_DIR"] = str(config_dir)


def is_github_cli_auth_failure(reason: str | None) -> bool:
    normalized = compact_whitespace(reason).lower()
    if not normalized:
        return False
    markers = (
        "github cli is not authenticated",
        "gh cli is not authenticated",
        "gh is not authenticated",
        "you are not logged into any github hosts",
        "to log in, run: gh auth login",
    )
    return any(marker in normalized for marker in markers)


def run_command(
    command: list[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = None,
    check: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=str(cwd or ROOT),
        check=check,
        timeout=timeout,
        text=True,
        capture_output=True,
        env=env,
    )


def claude_credentials_path(env: dict[str, str] | None = None) -> Path:
    source = env or os.environ
    configured = str(source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if configured:
        config_dir = Path(os.path.expanduser(configured))
    else:
        home = str(source.get("HOME") or str(Path.home())).strip() or str(Path.home())
        config_dir = Path(os.path.expanduser(home)) / ".claude"
    return config_dir / ".credentials.json"


def load_claude_oauth_tokens(env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The stored login of the profile `env` selects, or None without one.

    A credentials file that cannot be read or is not shaped like one is no
    login, not an error: the slot has to reach the unavailable/reroute flow.
    """
    try:
        payload = load_json(claude_credentials_path(env))
    except (OSError, ValueError):
        return None
    oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
    return oauth if isinstance(oauth, dict) else None


def claude_oauth_token_expired(oauth: dict[str, Any], *, skew_seconds: int = 300) -> bool:
    if not oauth.get("accessToken"):
        return True
    expires_at = oauth.get("expiresAt")
    if expires_at in (None, ""):
        return False
    try:
        expires_at_ms = int(expires_at)
    except (TypeError, ValueError, OverflowError):
        return True
    return expires_at_ms <= int(time.time() * 1000) + (skew_seconds * 1000)


def claude_oauth_refreshable(oauth: dict[str, Any], *, skew_seconds: int = 300) -> bool:
    """Whether the stored refresh token can still mint a new access token.

    Access tokens live for hours; the refresh token outlives many of them. A
    readiness probe that must not touch the network or rewrite credentials
    uses this to tell "access token lapsed, next run refreshes it" apart from
    "logged out". Credentials without `refreshTokenExpiresAt` predate that
    field and are treated as not expired, matching `expiresAt` handling.
    """
    if not str(oauth.get("refreshToken") or "").strip():
        return False
    expires_at = oauth.get("refreshTokenExpiresAt")
    if expires_at in (None, ""):
        return True
    try:
        expires_at_ms = int(expires_at)
    except (TypeError, ValueError, OverflowError):
        return False
    return expires_at_ms > int(time.time() * 1000) + (skew_seconds * 1000)


def _claude_stored_login_usable(oauth: dict[str, Any]) -> bool:
    """Whether the CLI can run on this stored login, renewing it if it lapsed."""
    return not claude_oauth_token_expired(oauth) or claude_oauth_refreshable(oauth)


def claude_oauth_token_from_env(env: dict[str, str] | None = None) -> str | None:
    source = env or os.environ
    token = str(source.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    return token if token.startswith("sk-ant-") else None


# Fingerprints of tokens this process has seen to be a copy of a stored login.
_CLAUDE_LOGIN_COPIES_SEEN: set[str] = set()


class ClaudeRuntimeEnv(dict):
    """One Claude slot's process env, plus what settling its token left to a launch.

    `claude_runtime_env()` builds it without writing anything. Its token
    settlement leaves two facts here instead of acting on them:

    - `login_unsettled`: a token whose origin could not be checked, because the
      record of past login copies could not be read. Neither keeping nor
      dropping it is known to be right, so the slot is not ready.
    - `login_copy_marker`: a dropped token was a copy of the stored login that
      is not yet on record; a launch records it first (see
      `claude_login_launchable`).

    `claude_auth_ready()` adds one more: `login_status_unanswered`, set when
    `auth status` hung or could not run. That is no answer about the login,
    so the slot is unavailable rather than logged out.
    """

    def __init__(self, *args: Any, login_copies_dir: Path | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.login_copies_dir = login_copies_dir
        self.login_unsettled = False
        self.login_copy_marker: Path | None = None
        self.login_status_unanswered = False


def _known_claude_login_copy(env: dict[str, str], token: str, stored: dict[str, Any] | None) -> bool | None:
    """Whether `token` is, or is known to have been, a copy of this profile's stored login.

    Once the CLI renews that login a copy left in the slot's configuration no
    longer matches it and looks like a login of its own, so the match is
    remembered while it can be seen: in this process, and as an empty marker
    in the orchestrator's runtime state named by a one-way digest of profile
    and token, which a launch writes. Credentials are never written. None
    means that record exists but cannot be read.
    """
    fingerprint = hashlib.sha256(f"{claude_credentials_path(env)}\0{token}".encode()).hexdigest()
    copies_dir = getattr(env, "login_copies_dir", None)
    marker = copies_dir / fingerprint if copies_dir else None
    on_record = False
    if not (
        (stored and str(stored.get("accessToken") or "").strip() == token)
        or fingerprint in _CLAUDE_LOGIN_COPIES_SEEN
    ):
        if marker is None:
            return False
        try:
            # os.stat, not Path.exists: newer Pythons read an unreadable
            # directory as "no marker", which would bring the copy back.
            os.stat(marker)
        except FileNotFoundError:
            return False
        except OSError:
            return None
        on_record = True
    _CLAUDE_LOGIN_COPIES_SEEN.add(fingerprint)
    if marker is not None and not on_record:
        env.login_copy_marker = marker  # type: ignore[attr-defined]
    return True


def claude_login_launchable(env: dict[str, str]) -> bool:
    """Whether a Claude worker may be started on `env` from `claude_runtime_env()`.

    The launch-side half of the token settlement, shared by `deliver()` and
    the approval resume. It is called only once the slot is otherwise ready
    to start, and records a dropped copy of the stored login before the CLI
    renews that login. A slot whose token could not be settled, or whose copy
    cannot be recorded, must not start: after the renewal the copy would look
    like a login of its own to the next supervisor process and come back.
    """
    if getattr(env, "login_unsettled", False):
        return False
    marker = getattr(env, "login_copy_marker", None)
    if marker is None:
        return True
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        return False
    env.login_copy_marker = None  # type: ignore[attr-defined]
    return True


def apply_claude_oauth_token_file(env: dict[str, str], runtime: dict[str, Any]) -> dict[str, str]:
    """Settle which `CLAUDE_CODE_OAUTH_TOKEN`, if any, belongs to this slot.

    `env` is the supervisor's process env with the slot's runtime settings
    applied. The variable overrides the CLI's stored login and cannot be
    renewed by it, so it is kept only when it is a login of its own:

    - A copy of the slot's stored access token adds nothing and goes stale, so
      it is removed and the CLI uses, and renews, the stored login. It stays
      removed after that renewal (see `_known_claude_login_copy`).
    - Any other token the slot configures itself, in `runtime.env` or in
      `oauth_token_file`, is a legitimate long-lived login and always wins.
    - A token only inherited from the supervisor's env belongs to the
      supervisor's own Claude profile, so it is removed when this slot runs on
      a different one. On the same profile it is as old as the supervisor
      process and cannot be told from a stale copy, so it also yields to a
      stored login the CLI can use or renew.
    """
    configured = bool(str((runtime.get("env", {}) or {}).get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip())
    token_file = str(runtime.get("oauth_token_file") or runtime.get("oauth_token_path") or "").strip()
    if token_file and not configured:
        try:
            file_token = Path(os.path.expanduser(token_file)).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            file_token = ""
        if file_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = file_token
            configured = True
    token = str(env.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    if not token:
        return env
    if not configured and claude_credentials_path(env) != claude_credentials_path(dict(os.environ)):
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        return env
    stored = load_claude_oauth_tokens(env)
    known_copy = _known_claude_login_copy(env, token, stored)
    if known_copy or (stored and not configured and _claude_stored_login_usable(stored)):
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    elif known_copy is None:
        # Possibly a stale copy, possibly a login of its own: carry neither
        # guess into a worker. The slot reports not ready instead.
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        env.login_unsettled = True  # type: ignore[attr-defined]
    return env


CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def claude_model_selection_args(runtime: dict[str, Any]) -> list[str]:
    """Build the --model/--effort flags for a Claude CLI worker.

    Both are optional. Without them the CLI falls back to the user's
    ~/.claude/settings.json, which is tuned for interactive sessions rather
    than for spec-driven worker runs. Keep every worker on the same model:
    the prompt cache is model-scoped, so mixing models across workers throws
    away the cache the previous run just paid to write.
    """
    args: list[str] = []
    model = str(runtime.get("model") or "").strip()
    if model:
        args.extend(["--model", model])
    effort = str(runtime.get("effort") or "").strip().lower()
    if effort:
        if effort not in CLAUDE_EFFORT_LEVELS:
            raise ValueError(
                f"Unsupported Claude effort level {effort!r}; expected one of {', '.join(CLAUDE_EFFORT_LEVELS)}."
            )
        args.extend(["--effort", effort])
    return args


CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS = 30


def claude_auth_ready(binary: str | None, *, env: dict[str, str] | None = None) -> bool:
    """Whether this Claude slot's own CLI login can run a worker.

    One offline, read-only rule shared by the dispatch probe and `deliver()`:
    it never contacts the token endpoint and never rewrites credentials. The
    official CLI owns its login lifecycle and renews a lapsed access token
    itself on the next run, so an access token that expired while the slot sat
    idle is ready as long as the stored refresh token is still usable. A
    refresh the server rejects (revoked login) fails that single run, and the
    worker-failure classifier hands it to the existing unavailable/reroute flow.

    `env` comes from `claude_runtime_env()`, which has already settled the
    slot's profile and token; a `CLAUDE_CODE_OAUTH_TOKEN` still present there
    is a login of its own, so the stored one is not consulted. A token that
    could not be settled leaves the slot not ready. Launchers follow a ready
    answer with `claude_login_launchable()`.

    A status check that hangs or cannot run is not ready either, but it says
    nothing about the login: it is marked `login_status_unanswered` on `env`
    so callers keep it apart from a missing login, whose inbox policy does not
    apply to it.
    """
    if isinstance(env, ClaudeRuntimeEnv):
        env.login_status_unanswered = False
    if not binary:
        return False
    if getattr(env, "login_unsettled", False):
        return False
    if claude_oauth_token_from_env(env):
        return True
    try:
        status = run_command(
            [binary, "auth", "status"], env=env, timeout=CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS
        )
    except (subprocess.TimeoutExpired, OSError):
        # A hung or vanished CLI is not a login this slot can run on.
        if isinstance(env, ClaudeRuntimeEnv):
            env.login_status_unanswered = True
        return False
    if status.returncode != 0 or not status.stdout:
        return False
    try:
        payload = json.loads(status.stdout)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict) or not payload.get("loggedIn"):
        return False
    # `loggedIn` alone is not proof of credentials this slot can renew.
    stored = load_claude_oauth_tokens(env)
    return stored is not None and _claude_stored_login_usable(stored)


# Every provider wrapper in `.orchestrator/bin/` reports a missing target with
# the same sentence: "Codex CLI binary not found at ...", "Antigravity CLI (agy)
# binary not found under ...", and so on. This is the one output that proves a
# lane is dead rather than merely unhappy, so it is shared by the worker-failure
# classifier and the capability probe instead of being spelled twice.
#
# Deliberately narrow. An earlier version matched any line-initial
# "<token> binary not found", which ordinary task output can produce ("protoc
# binary not found") and which would pause a healthy lane for 900s. Requiring a
# known CLI name *and* the literal "CLI" keeps it to the wrappers' own wording,
# mirroring how AGY_QUOTA_SIGNATURE_PATTERN insists on agy's full signature.
PROVIDER_CLI_NAMES = ("codex", "claude", "antigravity", "copilot", "github", "gemini", "pi")
PROVIDER_LAUNCHER_MISSING_PATTERN = re.compile(
    r"^(?P<cli>" + "|".join(PROVIDER_CLI_NAMES) + r")\s+CLI\s*(?:\([^)]*\)\s*)?binary not found\b",
    re.IGNORECASE,
)

# Which provider family each wrapper belongs to, so a message about someone
# else's CLI is not read as this worker's lane dying.
PROVIDER_CLI_FAMILY = {
    "codex": "codex",
    "claude": "claude",
    "antigravity": "antigravity",
    "gemini": "antigravity",
    "copilot": "copilot",
    "github": "copilot",
    "pi": "pi",
}


def provider_launcher_missing_cli(text: str | None) -> str | None:
    """Return the CLI name a wrapper reported as missing, if any."""

    match = PROVIDER_LAUNCHER_MISSING_PATTERN.search((text or "").strip())
    return match.group("cli").lower() if match else None


def command_exists(name: str | None) -> str | None:
    """Resolve an executable to an absolute path, or None when unavailable.

    Bare names are looked up on PATH. Path-like config values (for example
    ".orchestrator/bin/agy") are tried against the current directory first, then
    against the repo root, so resolution no longer depends on the caller's cwd.

    The result is always absolute: callers spawn the resolved command with `cwd`
    set to a workspace/worktree rather than the repo root, where a relative
    argv[0] would resolve against the wrong tree.
    """
    if not name:
        return None
    candidate = os.path.expanduser(str(name).strip())
    if not candidate:
        return None

    resolved = shutil.which(candidate)
    separators = {os.sep, os.altsep} - {None}
    if resolved is None and not os.path.isabs(candidate) and any(sep in candidate for sep in separators):
        resolved = shutil.which(str(ROOT / candidate))
    if resolved is None:
        return None
    return os.path.abspath(resolved)


def shell_quote(parts: list[str]) -> str:
    return " ".join(subprocess.list2cmdline([part]) if os.name == "nt" else __import__("shlex").quote(part) for part in parts)


def parse_iso_timestamp(ts: Any) -> datetime | None:
    """Parse an orchestrator ISO-8601 timestamp, tolerating junk.

    Every module used to carry its own copy of this four-line helper under a
    different private name, and they had drifted: the strict variants only caught
    ``ValueError``, so a non-string value raised ``AttributeError`` out of
    ``.replace`` instead of reading as "no timestamp".
    """
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def pid_is_alive(pid: Any) -> bool:
    """Return True when ``pid`` names a process that can still do work.

    This is the single liveness check for the whole orchestrator.  It used to be
    re-implemented per module with quietly different answers; the cheap variants
    (``os.path.exists("/proc/<pid>")`` or a bare ``kill(0)``) report a **zombie**
    as alive, because an exited-but-unreaped child keeps both its ``/proc`` entry
    and its signal target.  That made finished workers look like running ones --
    e.g. approval pruning skipped their orphaned approvals forever.
    """
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return False
    except OSError:
        # ChildProcessError for anything that is not our child; nothing to reap.
        pass
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            parts = proc_stat.read_text(encoding="utf-8", errors="ignore").split()
        except OSError:
            parts = []
        # Field 3 is the process state; "Z" is an exited, not-yet-reaped child.
        if len(parts) >= 3 and parts[2] == "Z":
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Alive, just owned by another user.
        return True
    except OSError:
        return False
    return True


# `.orchestrator/bin/gh` is a broker shim, not the real CLI. Recognised by this
# suffix so a hit anywhere on PATH is caught, not just the one under ROOT.
GH_BROKER_SHIM_SUFFIX = ".orchestrator/bin/gh"
# Standard locations for the real GitHub CLI, tried when PATH resolves to the
# broker shim or to nothing at all.
SYSTEM_GH_PATHS = ("/usr/bin/gh", "/usr/local/bin/gh")


def resolve_github_cli(repo_root: Path | None = None) -> str | None:
    """Resolve the real `gh`, never preferring `.orchestrator/bin/gh`.

    That file is a broker shim, not the real CLI
    (delivery_toolchain/git/README.md). This rule was previously written out five
    times -- task_finalize.sh, check_pr_merge_eligibility.py,
    apply_branch_protection.py, ai_status.py and github_bus.resolve_gh_binary --
    and they had drifted: the first four rejected the shim outright while the
    fifth actively preferred it, which is how the GitHub bus ended up as the only
    consumer in the system routed through a shim that could not run.

    Order: whatever PATH gives, unless that is the shim; then the standard system
    paths; then the shim as a genuine last resort, because on a host with no real
    CLI running it yields its "GitHub CLI binary not found" diagnostic, which the
    orchestrator recognises, rather than a bare ENOENT.

    Returns None when nothing is installed. Callers that must hand a string to
    subprocess spell their own fallback.
    """
    found = shutil.which("gh")
    if found and not found.replace(os.sep, "/").endswith(GH_BROKER_SHIM_SUFFIX):
        return found
    for candidate in SYSTEM_GH_PATHS:
        if os.access(candidate, os.X_OK):
            return candidate
    vendored = (repo_root or ROOT) / GH_BROKER_SHIM_SUFFIX
    if vendored.exists() and os.access(vendored, os.X_OK):
        return str(vendored)
    return None


def supervisor_pid_path(config: dict[str, Any]) -> Path:
    return config_path(config, "state_file").parent / "supervisor.pid"


def supervisor_lock_path(config: dict[str, Any]) -> Path:
    return config_path(config, "state_file").parent / "supervisor.lock"


LinkIdentity = tuple[int, int, str]


def link_identity(link: Path) -> LinkIdentity | None:
    """What tells one publication of ``link`` from the next, even of the same runtime."""
    try:
        entry = link.lstat()
        return entry.st_ino, entry.st_mtime_ns, os.readlink(link)
    except FileNotFoundError:
        return None


def runtime_selection_token(link: Path, identity: LinkIdentity | None) -> str:
    return json.dumps({"link": os.path.abspath(link), "identity": identity})


def runtime_selection_refusal() -> str | None:
    """Why a start asked for by a rollout is no longer that rollout's to make, or None.

    The rollout names the publication of the runtime link it starts this
    checkout for. Once the link is another one, whoever published that decides
    what runs. A start nobody bound to a selection, as from cron, is not judged.
    """
    token = os.environ.get(RUNTIME_SELECTION_ENV_VAR)
    if token is None:
        return None
    try:
        selection = json.loads(token)
        link, expected = Path(selection["link"]), tuple(selection["identity"])
    except (ValueError, TypeError, KeyError) as exc:
        return f"unusable {RUNTIME_SELECTION_ENV_VAR}: {type(exc).__name__}: {exc}"
    if link_identity(link) != expected or link.resolve() != ROOT:
        return f"{link} is no longer the selection {ROOT} was to be started for"
    return None


def cmdline_is_supervisor_process(parts: list[str]) -> bool:
    """Return True when ``parts`` is a supervisor's own argv, not a wrapper's.

    ``timeout 20s python3 supervisor.py`` and ``bash -lc "... supervisor.py"``
    carry the script path in their argv without being the supervisor. Matching
    any argument lets the singleton guard SIGTERM the wrapper and lets a health
    probe read the wrapper as a live supervisor, so require the script to be
    argv[0] or an argument of a ``python*`` executable.
    """
    if not parts:
        return False
    script = str(SUPERVISOR_SCRIPT_PATH)
    if parts[0] in {script, SUPERVISOR_SCRIPT_REL}:
        return True
    if not Path(parts[0]).name.startswith("python"):
        return False
    return any(
        part in {script, SUPERVISOR_SCRIPT_REL} or part.endswith(f"/{SUPERVISOR_SCRIPT_NAME}")
        for part in parts[1:]
    )


def pid_is_supervisor_process(pid: Any, repo_root: Path) -> bool:
    """Return True when ``pid`` is really *this repo's* supervisor.

    ``pid_is_alive`` alone is not enough for anything that decides whether the
    supervisor needs restarting.  ``supervisor.pid`` survives a SIGKILL (the
    atexit unlink never runs), and the kernel recycles pids -- so a stale pid
    file pointing at an unrelated process reads as a healthy supervisor forever.
    Verify the process identity, not just its existence.
    """
    if not pid_is_alive(pid):
        return False
    proc_dir = Path("/proc") / str(int(pid))
    try:
        cmdline = proc_dir.joinpath("cmdline").read_bytes()
        cwd = proc_dir.joinpath("cwd").resolve()
    except OSError:
        return False
    parts = [part.decode("utf-8", errors="ignore") for part in cmdline.split(b"\x00") if part]
    if cwd != repo_root.resolve():
        return False
    return cmdline_is_supervisor_process(parts)


def iter_supervisor_pids(repo_root: Path) -> list[int]:
    """Return every live process that is *repo_root*'s supervisor."""
    matches: list[int] = []
    for proc_dir in Path("/proc").iterdir():
        if proc_dir.name.isdigit() and pid_is_supervisor_process(int(proc_dir.name), repo_root):
            matches.append(int(proc_dir.name))
    return sorted(matches)


def process_stat_number(pid: int, position: int) -> int | None:
    """The number at ``position`` after the command name in ``/proc/<pid>/stat``, or None if it cannot be read."""
    try:
        _, name_end, fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")
        number = int(fields.split()[position]) if name_end else -1
    except (OSError, IndexError, ValueError):
        return None
    return number if number >= 0 else None


def process_started(pid: int) -> int | None:
    """When ``pid`` started, in clock ticks since boot, or None: with the pid it names one process, a reused pid does not."""
    return process_stat_number(pid, 19)


def finished_commands_mark(pid: int) -> int | None:
    """A number that changes whenever a command ``pid`` ran has finished and was collected, or None.

    The page faults of its collected children, from the kernel: no other process
    can add to them. Neither can a supervisor that hangs, spins, or polls a
    command or lock that never comes back, and any command that ran has some.
    """
    return process_stat_number(pid, 8)


def terminate_supervisor_processes(
    repo_root: Path,
    *,
    exclude_pid: int | None = None,
    only: Mapping[int, int] | None = None,
    term_grace_seconds: float = 2.0,
    kill_grace_seconds: float = 1.0,
) -> dict[int, bool]:
    """SIGTERM, then SIGKILL, every *repo_root* supervisor except ``exclude_pid``.

    This is the one stop path for supervisors: the singleton winner uses it to
    clear stragglers and the watchdog uses it to replace a heartbeat-stale one
    that still holds the lock.  Identity is re-verified before each signal, so a
    pid that exits and is recycled mid-shutdown is never signalled.  ``only``
    are the ones the caller listed earlier, each with when it started; what
    started since is left alone, also under the same pid.  Returns
    ``{pid: stopped}`` for every supervisor that was signalled.
    """
    def still_runs(pid: int, started: int | None) -> bool:
        return started is not None and pid_is_supervisor_process(pid, repo_root) and process_started(pid) == started

    results: dict[int, bool] = {}
    if only is None:
        listed = {pid: process_started(pid) for pid in iter_supervisor_pids(repo_root)}
    else:
        listed = dict(only)
    for pid, started in listed.items():
        if pid == exclude_pid or not still_runs(pid, started):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            continue
        deadline = time.time() + term_grace_seconds
        while time.time() < deadline and still_runs(pid, started):
            time.sleep(0.1)
        if still_runs(pid, started):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.time() + kill_grace_seconds
            while time.time() < deadline and still_runs(pid, started):
                time.sleep(0.05)
        results[pid] = not still_runs(pid, started)
    return results


def finalize_launch_note(task_id: str) -> str:
    """The one text a recorded finalize launch may carry; it asks nothing of anyone."""
    return f"Supervisor resumed {task_id} for finalize after successful dispatch."


def normalize_agent_id(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def display_name_for(config: dict[str, Any], agent_id: str) -> str:
    agent = config.get("agents", {}).get(normalize_agent_id(agent_id), {})
    return agent.get("display_name") or agent.get("name") or agent_id


def agent_config_for(config: dict[str, Any], agent_id: str) -> dict[str, Any]:
    normalized = normalize_agent_id(agent_id)
    agent = config.get("agents", {}).get(normalized)
    if agent:
        merged = deepcopy(agent)
        merged.setdefault("id", normalized)
        merged.setdefault("display_name", agent_id)
        return merged
    return {"id": normalized, "display_name": agent_id, "provider": normalized, "adapter": "file_inbox"}


REOPEN_REASON_REVIEW_FINDING = "review_finding"
REOPEN_REASON_STALE_REVIEW_SHA = "stale_review_sha"
REOPEN_REASON_WORKTREE_LEASE_MISMATCH = "worktree_lease_mismatch"
REOPEN_REASON_CONTROL_PLANE_RECOVERY = "control_plane_recovery"
REOPEN_REASON_OWNER_RESUME = "owner_resume"

REOPEN_CATEGORY_SUBSTANTIVE_REVIEW = "substantive_review"
REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY = "control_plane_recovery"
REOPEN_CATEGORY_OWNER_RESUME = "owner_resume"

CONTROL_PLANE_RECOVERY_REASONS = frozenset({
    REOPEN_REASON_STALE_REVIEW_SHA,
    "stale_review",
    "stale_sha",
    "head_mismatch",
    "stale_head",
    REOPEN_REASON_WORKTREE_LEASE_MISMATCH,
    "lease_mismatch",
    "worktree_lease_conflict",
    "lease_conflict",
    "lease_expired",
    "worktree_conflict",
    REOPEN_REASON_CONTROL_PLANE_RECOVERY,
    "control_plane",
    "recovery",
    "ci_repair",
    "repair_unsubmitted",
    "unsealed_handoff",
    "infra_recovery",
    "infrastructure_recovery",
})

SUBSTANTIVE_REVIEW_REASONS = frozenset({
    REOPEN_REASON_REVIEW_FINDING,
    "substantive_finding",
    "reviewer_finding",
    "changes_requested",
    "code_defect",
    "review_rejection",
    "finding",
    "rejection",
})


def is_control_plane_recovery_reason(reason: str | None) -> bool:
    if not reason:
        return False
    normalized = str(reason).lower().strip().replace("-", "_").replace(" ", "_")
    if normalized in CONTROL_PLANE_RECOVERY_REASONS:
        return True
    tokens = set(normalized.split("_"))
    if tokens & {
        "stale_review_sha",
        "worktree_lease_mismatch",
        "control_plane_recovery",
        "ci_repair",
        "unsealed_handoff",
        "infra_recovery",
        "infrastructure_recovery",
    }:
        return True
    if {"stale", "sha"} <= tokens or {"stale", "review"} <= tokens or {"head", "mismatch"} <= tokens:
        return True
    if (
        {"lease", "mismatch"} <= tokens
        or {"lease", "conflict"} <= tokens
        or {"lease", "expired"} <= tokens
        or {"worktree", "lease"} <= tokens
    ):
        return True
    if {"control", "plane"} <= tokens or {"infra", "recovery"} <= tokens:
        return True
    if normalized in {"lease", "stale", "recovery", "unsealed"}:
        return True
    return False


def classify_reopen_reason(
    raw_reason: str | None,
    actor: str,
    owner: str | None,
    reviewer: str | None,
    message: str = "",
) -> tuple[str, str, bool]:
    """Classify a reopen action into (normalized_reason, category, is_churn).

    A control-plane recovery can only be declared through an explicit ``raw_reason``
    (``ai-status.sh reopen <task> <message> --reason=<reason>``).  ``message`` is kept
    for the audit record but is never parsed for classification -- inferring intent from
    prose misclassified reopens in both directions, so the reason enum is the only
    trusted signal.  ``raw_reason`` must match one of CONTROL_PLANE_RECOVERY_REASONS
    verbatim (modulo case/dash/space normalization) to declare a recovery; free-form text
    that merely mentions one of those identifiers, and anything unrecognized, is treated
    as a substantive review finding so the churn failover stays armed.

    Returns:
        normalized_reason: Canonical reason identifier.
        category: High-level category (substantive_review, control_plane_recovery, owner_resume).
        is_churn: True if this reopen counts towards review churn / owner rotation threshold.
    """
    norm_actor = normalize_agent_id(actor)
    norm_owner = normalize_agent_id(owner) if owner else ""
    norm_reviewer = normalize_agent_id(reviewer) if reviewer else ""

    if raw_reason:
        normalized = str(raw_reason).lower().strip().replace("-", "_").replace(" ", "_")
        # Declaring a recovery requires one of the documented identifiers verbatim.
        # Fuzzy-matching tokens here would re-open the same hole the message-prose
        # inference had: a free-form reason such as "defect in head mismatch handling"
        # would be read as a recovery and disarm the churn failover.
        if normalized in CONTROL_PLANE_RECOVERY_REASONS:
            tokens = set(normalized.split("_"))
            if "stale" in tokens or "head" in tokens or "sha" in tokens:
                reason = REOPEN_REASON_STALE_REVIEW_SHA
            elif "lease" in tokens or "worktree" in tokens:
                reason = REOPEN_REASON_WORKTREE_LEASE_MISMATCH
            else:
                reason = REOPEN_REASON_CONTROL_PLANE_RECOVERY
            return reason, REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY, False
        elif normalized in SUBSTANTIVE_REVIEW_REASONS:
            is_churn = bool(norm_actor and norm_reviewer and norm_actor == norm_reviewer and norm_owner and norm_owner != norm_reviewer)
            return REOPEN_REASON_REVIEW_FINDING, REOPEN_CATEGORY_SUBSTANTIVE_REVIEW, is_churn
        else:
            is_churn = bool(norm_actor and norm_reviewer and norm_actor == norm_reviewer and norm_owner and norm_owner != norm_reviewer)
            return normalized, REOPEN_CATEGORY_SUBSTANTIVE_REVIEW, is_churn

    # No structured reason was supplied.  The free-form message is deliberately NOT
    # inspected here: reviewer prose routinely quotes control-plane vocabulary (e.g.
    # "the lease mismatch branch never fires", or a review body relayed verbatim by
    # github_bus), so keyword matching silently downgraded real findings to recovery
    # and switched the churn failover safety net off.  It was equally unreliable in
    # the other direction -- genuine recovery notes that did not happen to use the
    # exact phrasing were still counted as churn.  Declaring a control-plane recovery
    # therefore requires an explicit --reason; without one we fall back to the actor's
    # role and fail safe by counting a reviewer reopen as churn.
    if norm_actor and norm_owner and norm_actor == norm_owner and norm_owner != norm_reviewer:
        return REOPEN_REASON_OWNER_RESUME, REOPEN_CATEGORY_OWNER_RESUME, False
    elif norm_actor and norm_reviewer and norm_actor == norm_reviewer and norm_owner and norm_owner != norm_reviewer:
        return REOPEN_REASON_REVIEW_FINDING, REOPEN_CATEGORY_SUBSTANTIVE_REVIEW, True
    elif norm_actor and norm_owner and norm_actor == norm_owner:
        return REOPEN_REASON_OWNER_RESUME, REOPEN_CATEGORY_OWNER_RESUME, False
    else:
        return REOPEN_REASON_REVIEW_FINDING, REOPEN_CATEGORY_SUBSTANTIVE_REVIEW, False


def substantive_review_reopen_count(snapshot: dict[str, Any]) -> int:
    """Return the count of substantive reviewer findings (excluding control-plane recovery)."""
    if "review_reopen_count" in snapshot and snapshot.get("review_reopen_count") is not None:
        try:
            return max(0, int(snapshot.get("review_reopen_count", 0) or 0))
        except (TypeError, ValueError):
            return 0

    history = snapshot.get("review_reopen_history")
    if isinstance(history, list) and history:
        churn_entries = [
            item for item in history
            if isinstance(item, dict)
            and item.get("is_churn", True)
            and str(item.get("category", "")).lower() != "control_plane_recovery"
            and not is_control_plane_recovery_reason(item.get("reason"))
        ]
        return len(churn_entries)
    return 0


def render_template(path: Path, variables: dict[str, Any]) -> str:
    text = path.read_text(encoding="utf-8")
    for key, value in variables.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


ACTIVITY_LOG_ROTATE_BYTES_DEFAULT = 50 * 1024 * 1024  # 50 MiB
ACTIVITY_LOG_ARCHIVE_SUBDIR = Path(".orchestrator") / "logs" / "activity-log-archive"


def _activity_log_rotate_threshold(config: dict[str, Any]) -> int:
    raw = (config.get("paths") or {}).get("activity_log_rotate_bytes")
    try:
        threshold = int(raw)
    except (TypeError, ValueError):
        return ACTIVITY_LOG_ROTATE_BYTES_DEFAULT
    return threshold if threshold > 0 else ACTIVITY_LOG_ROTATE_BYTES_DEFAULT


# A rotation prepares the new log under this name and then exchanges it with the log's,
# in one step. So the name says all there is to know, wherever a process stopped:
# - inode `new` is still here: never exchanged, only copies of retained records;
# - inode `old` is here: the log that was rotated. Bytes from `start` on arrived late,
#   if those before it are still the ones that `digest` is of. They are archived at once,
#   because an older CLI can still replace them, in place, by copies of the last of them;
# - any other inode: a log that an older release started in between, all of it late.
# `at` is when it happened, by the clock of the file system, and part of `archive`.
# `new` starts with `kept` bytes that are copies of the last records before `start`.
# `.held` is a second name for the old log, taken first. It counts only if an older
# release moved the log away in between, and is then the only name that file has.
RETIRED_LOG_NAME_RE = re.compile(
    r"(?P<archive>.+)\.(?P<at>\d+)\.(?P<new>\d+)\.(?P<old>\d+)\.(?P<start>\d+)\.(?P<kept>\d+)"
    r"\.(?P<digest>[0-9a-f]{16})\.(?:raw|held)")
LATE_ARCHIVE_PREFIX = "late-"
OLDER_CLI_ARCHIVE_RE = re.compile(r".+\.jsonl-\d{4}-\d\d-\d\dT\d{4}Z\.gz")
OLDER_ROTATION_POLLS = 600  # Of 50 ms: gzip of a full log takes well under a second.


class _RetiredLog(NamedTuple):
    path: Path
    inode: int
    archive: str
    at: int
    replaced_by: int
    start: int
    kept: int
    digest: str


def _content_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _retired_log_dir(log_path: Path) -> Path:
    """One place beside the log, so the CLI and the Supervisor finish each other's rotations."""
    return log_path.parent / "archive" / "logs" / f"{log_path.name}.retired"


def _archive_dirs(log_path: Path) -> tuple[Path, Path]:
    """Where the CLI and where the Supervisor stores archives."""
    return log_path.parent / "archive" / "logs", log_path.parent / ACTIVITY_LOG_ARCHIVE_SUBDIR


def _archives(log_path: Path) -> dict[Path, tuple[int, ...]]:
    """Every archive of the log by any release, and which version of the file it is."""
    found = {}
    for directory in {*_archive_dirs(log_path), ROOT / ACTIVITY_LOG_ARCHIVE_SUBDIR}:
        for path in directory.glob("*.gz"):
            if path.name.removeprefix(LATE_ARCHIVE_PREFIX).startswith(log_path.stem):
                with suppress(FileNotFoundError):
                    held = path.stat()
                    found[path] = (held.st_ino, held.st_size, held.st_mtime_ns)
    return found


def _is_older_cli_archive(log_path: Path, path: Path) -> bool:
    return path.parent == _archive_dirs(log_path)[0] and OLDER_CLI_ARCHIVE_RE.fullmatch(path.name) is not None


def _older_rotation_path(log_path: Path) -> Path:
    """Where the Supervisor of an older release keeps the log it moved away until it is archived."""
    return log_path.with_suffix(log_path.suffix + ".rotating")


def _published_archive(log_path: Path, name: str) -> Path | None:
    return next((path for directory in _archive_dirs(log_path) if (path := directory / name).exists()), None)


class _SplitLog(NamedTuple):
    rotated: bytes
    late: bytes
    unclear: bool = False  # `late` starts with records that may be copies of rotated ones.


# A rotation leaves these blank lines where it stopped reading, if the log is still what it
# read. An older CLI that reads the log from there on copies them too, and nobody else writes them.
END_OF_READ_LOG = b"\n\t \t\n"


def _ended(data: bytes) -> bytes:
    return data if data.endswith(b"\n") else data + b"\n"


def _end_of_record(data: bytes, end: int) -> int:
    """`end`, or where its line begins if that goes on with a bare CR: one damaged line, not a record and the next."""
    glued = data[end:end + 1] == b"\r" and not data[:end].endswith(b"\n")
    return data.rfind(b"\n", 0, end) + 1 if glued else end


def _split_retired_log(log_path: Path, retired: _RetiredLog, data: bytes) -> _SplitLog:
    """What a retired file was rotated with, and what came late: also what an older CLI cut from it after that."""
    split = _split_rewritten_log(log_path, retired, data)
    split = split._replace(
        rotated=_mended(log_path, retired.inode, split.rotated), late=_mended(log_path, retired.inode, split.late))
    with suppress(FileNotFoundError):
        copies = _append_copy_path(log_path, retired.inode).read_bytes()
        if lost := _lost_records(log_path, (copies,), (split.rotated, split.late)):
            return split._replace(late=(_ended(split.late) if split.late else b"") + lost)
    return split


def _split_rewritten_log(log_path: Path, retired: _RetiredLog, data: bytes) -> _SplitLog:
    """Tell what was rotated with a retired file from what it received late.

    An older CLI archives what it read of the log and then replaces the file by the last
    lines of that, however long after. Which lines those were is not recorded, but which
    ones they can have been follows from its archive, from each `append_id`, and from a
    last line that nobody ended. If more than one answer is left, all of it counts as late.
    """
    if not retired.start:
        return _SplitLog(b"", data)
    intact = len(data) >= retired.start and _content_digest(data[:retired.start]) == retired.digest
    if intact:
        rotated = data[:retired.start]
        if data.startswith(END_OF_READ_LOG, retired.start):
            return _SplitLog(rotated, data[retired.start:])
    elif archive := _published_archive(log_path, retired.archive):
        rotated = gzip.decompress(archive.read_bytes())
    else:  # Nothing here is known to be stored elsewhere.
        return _SplitLog(b"", data, any(
            line.strip() and not APPEND_ID_RE.search(line) for line in data.decode("utf-8", "replace").split("\n")))

    cuts = {_end_of_record(data, retired.start)} if intact else {0}
    archives = _read_by_older_clis(log_path, rotated if intact else b"")
    if not intact and not any(rotated.startswith(read) or read.startswith(rotated) for read in archives):
        archives.append(rotated)  # Two of them in one minute share an archive.
    for read in archives:
        kept, proven = _kept_tails(read, rotated, data)
        if proven:
            cuts = kept
            break
        cuts |= {0, *kept}

    known = {found[1]: line for line in rotated.split(b"\n") if (found := APPEND_ID_BYTES_RE.search(line))}
    copied, begin = 0, 0  # Up to where records are copies for certain.
    limit = len(data)  # From where on they are not.
    altered = False  # A line has the id of a rotated record and is not a copy of it.
    for line in io.BytesIO(data):
        first, end = _first_record(line) or (None, len(line))
        shown = first.get(APPEND_ID_FIELD) if first else _append_id_of(line.decode("utf-8", "replace"))
        if shown and not altered:
            if (original := known.get(str(shown).encode())) is None:
                limit = min(limit, begin)
            elif _is_same_record(original.decode("utf-8"), line[:end].decode("utf-8", "replace").lstrip()) and (
                not line[end:].strip() or _end_of_record(line, end) == end):
                copied = begin + (end if line[end:].strip() else len(line))
            else:
                limit, altered = min(limit, begin), True
        begin += len(line)
    cuts = {cut for cut in cuts if copied <= cut <= limit} or {copied}
    cut = min(cuts)
    return _SplitLog(rotated, data[cut:], altered or bool(data[cut:max(cuts)].strip()))


def _read_by_older_clis(log_path: Path, related: bytes) -> list[bytes]:
    """What each archive of an older CLI holds, if it can be the start of the log that `related` is, or the other way round."""
    found = []
    for path in _archives(log_path):
        if _is_older_cli_archive(log_path, path):
            with gzip.open(path) as archive:
                try:
                    start = archive.read(1 << 16)
                    if start and related[:len(start)] == start[:len(related)]:
                        read = start + archive.read()
                        if related.startswith(read) or read.startswith(related):
                            found.append(read)
                except EOFError:  # It is still being written, so its log is not rewritten yet.
                    continue
    return found


def _kept_tails(read: bytes, rotated: bytes, data: bytes) -> tuple[set[int], bool]:
    """How much of `data` can be the copies of rotated records that an older CLI kept of what it `read`.

    It kept the last lines as `bytes.splitlines` counts them. Only a copy can bring along the
    mark of the rotation, or be followed at once by something else than the end of its line.
    """
    after = len(read) - len(rotated) if read.startswith(rotated) else 0  # What it read of late records.
    marked = after and read.startswith(rotated + END_OF_READ_LOG)
    kept, begin = set(), len(read)
    for line in reversed(read.splitlines(keepends=True)):
        begin -= len(line)
        length = len(read) - begin
        if length > len(data):
            break
        if not data.startswith(line) or not data.startswith(read[begin:]):
            continue
        if marked and length >= after - 1:
            return {max(0, length - after)}, True
        if not read.endswith(b"\n") and data[length:length + 1] != b"\n":
            return {_end_of_record(data, length)}, True
        kept.add(max(0, length - after))
    return kept, False


def _first_record(line: bytes) -> tuple[dict[str, Any], int] | None:
    """The JSON object that a line starts with, and where it ends in the line."""
    begin = len(line) - len(line.lstrip(b" \t\r\n"))
    try:
        text = line[begin:].decode("utf-8")
        record, end = json.JSONDecoder().raw_decode(text)
    except ValueError:
        return None
    return (record, begin + len(text[:end].encode("utf-8"))) if isinstance(record, dict) else None


@contextmanager
def _rotation_lock(log_path: Path, operation: int) -> Iterator[None]:
    """Lock the log's directory: which file is the log, and which ones were. Always before the log itself."""
    descriptor = os.open(log_path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, operation)
        yield
    finally:
        os.close(descriptor)


def _retired_logs(log_path: Path) -> list[_RetiredLog]:
    """Each file that a rotation took off the log's name and that is not archived yet, once, oldest first."""
    found, known = [], {log_path.stat().st_ino} if log_path.exists() else set()
    directory = _retired_log_dir(log_path)
    for path in (*directory.glob("*.raw"), *directory.glob("*.held")):
        match = RETIRED_LOG_NAME_RE.fullmatch(path.name)
        if match is None:
            continue
        held = path.stat()
        if held.st_ino != int(match["new"]) and held.st_ino not in known:
            known.add(held.st_ino)
            rotated = held.st_ino == int(match["old"])
            found.append(_RetiredLog(
                path, held.st_ino, match["archive"], int(match["at"]), int(match["new"]),
                *((int(match["start"]), int(match["kept"]), match["digest"]) if rotated else (0, 0, _content_digest(b"")))))
    return sorted(found, key=lambda retired: retired.at)


def _no_writer_left(retired: BinaryIO) -> bool:
    """Take a read lease, which the kernel grants only while nobody has the file open for writing.

    A later open for writing breaks the lease and waits until it is released.
    Where leases are not available nothing is proven, so the raw file stays.
    """
    try:
        # The default lease-break signal, SIGIO, would end the process.
        fcntl.fcntl(retired.fileno(), fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(retired.fileno(), fcntl.F_SETLEASE, fcntl.F_RDLCK)
    except (AttributeError, OSError):
        return False
    return True


def _publish_archive(data: bytes, name: str, archive_dir: Path, log_path: Path) -> None:
    """Durably store `data` as gzip. A name belongs to one rotation, so an attempt only replaces its own."""
    published = _published_archive(log_path, name)
    archive_dir = published.parent if published else archive_dir
    archive_dir.mkdir(parents=True, exist_ok=True)
    for leftover in archive_dir.glob(f".{name}.*.tmp"):
        leftover.unlink(missing_ok=True)
    temp_fd, raw_temp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=archive_dir)
    os.close(temp_fd)
    temp_path = Path(raw_temp)
    try:
        with gzip.open(temp_path, "wb") as target:
            target.write(data)
        _fsync_path(temp_path)
        os.replace(temp_path, archive_dir / name)
        _fsync_path(archive_dir)
    finally:
        temp_path.unlink(missing_ok=True)


def _fsync_path(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _exchange_names(left: Path, right: Path) -> None:
    """Swap two names in one step, so that neither file is ever overwritten or unnamed."""
    at_fdcwd, rename_exchange = -100, 2
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is not available", str(right))
    if renameat2(at_fdcwd, os.fsencode(left), at_fdcwd, os.fsencode(right), rename_exchange):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(right))


def _settle_retired_log(log_path: Path, retired: _RetiredLog, archive_dir: Path, *, needed: bool) -> bool:
    """Archive one rotated-out log once nobody can write to it any more, and tell whether its file is gone.

    Late records stay readable until the log they are read with is rotated too. They get
    an archive of their own: joined to a last line without LF they would not be a line.
    The file is `needed` while an earlier one is still there: it says which records of the
    next log are copies of those.
    """
    with retired.path.open("rb") as handle:
        if not _no_writer_left(handle):
            return False
        split = _split_retired_log(log_path, retired, handle.read())
        if split.rotated and _published_archive(log_path, retired.archive) is None:
            _publish_archive(split.rotated, retired.archive, archive_dir, log_path)
        if needed:
            return False
        if late := split.late.lstrip():
            # A line that its writer never finished, and now never will, is no record to be read.
            unfinished = b"\n" not in late and _is_unfinished_jsonl_line(late)
            if not unfinished and log_path.exists() and log_path.stat().st_ino == retired.replaced_by:
                return False
            _publish_archive(split.late, LATE_ARCHIVE_PREFIX + retired.archive, archive_dir, log_path)
        if fcntl.fcntl(handle.fileno(), fcntl.F_GETLEASE) != fcntl.F_RDLCK:
            return False  # A writer is waiting to open it; what it adds is settled next time.
        retired.path.unlink()
        _append_copy_path(log_path, retired.inode).unlink(missing_ok=True)
        return True


def _settle_retired_logs(log_path: Path, archive_dir: Path) -> None:
    """Finish every rotation that is still open; a failure keeps its raw file for the next attempt."""
    retired_logs = _retired_logs(log_path)
    for path in set(_retired_log_dir(log_path).iterdir()) - {retired.path for retired in retired_logs}:
        if path.name.startswith(".new.") or RETIRED_LOG_NAME_RE.fullmatch(path.name):
            path.unlink()  # A new log that was never put in place, or a second name.
    earlier_left = False
    for retired in retired_logs:
        gone = False
        try:
            gone = _settle_retired_log(log_path, retired, archive_dir, needed=earlier_left)
        except OSError as exc:
            print(f"Warning: {retired.path} is kept until it can be archived: {exc}", file=sys.stderr)
        earlier_left = earlier_left or not gone
    known = {retired.inode for retired in retired_logs} | ({log_path.stat().st_ino} if log_path.exists() else set())
    for inode, copies in _append_copies(log_path).items():
        if inode not in known:  # Of a log that an older Supervisor took away, whatever that archived of it.
            path = _append_copy_path(log_path, inode)
            if lost := _lost_records(log_path, (copies,), ()):
                name = f"{LATE_ARCHIVE_PREFIX}{log_path.stem}-{path.stat().st_mtime_ns}-{inode}.jsonl.gz"
                _publish_archive(lost, name, archive_dir, log_path)
            path.unlink()


def _rotate_locked_log(
    log_path: Path, old_handle: BinaryIO, stem: str, suffix: str, keep_lines: int, archive_dir: Path,
) -> Path:
    """Exchange the locked log for a new file that holds its last `keep_lines` records, and archive what it had."""
    old_handle.seek(0)
    unread = os.fstat(old_handle.fileno())
    data = old_handle.read()
    start = len(data)
    if not data.endswith(b"\n"):
        last_line = data.rfind(b"\n") + 1
        if _is_unfinished_jsonl_line(data[last_line:]):
            start = last_line  # The whole line counts as late.
    # Cut only at physical LF boundaries; never splitlines() (bare CR / Unicode separators).
    rotated = _mended(log_path, os.fstat(old_handle.fileno()).st_ino, data[:start])
    lines = io.BytesIO(rotated).readlines()
    records = [number for number, line in enumerate(lines) if line.strip()]
    retained = b"".join(lines[records[-keep_lines:][0]:]) if keep_lines > 0 and records else b""
    if retained:
        retained = _ended(retained)  # An older release appends without ending the last line first.

    retired_dir, old = _retired_log_dir(log_path), os.fstat(old_handle.fileno())
    temp_fd, raw_temp = tempfile.mkstemp(prefix=".new.", dir=retired_dir)
    with os.fdopen(temp_fd, "wb") as new_handle:
        os.fchmod(temp_fd, stat.S_IMODE(old.st_mode))
        new_handle.write(retained)
        new_handle.flush()
        os.fsync(temp_fd)
        new = os.fstat(temp_fd)
    at, taken = new.st_mtime_ns, {retired.archive for retired in _retired_logs(log_path)}
    while (archive := f"{stem}-{at}{suffix}") in taken or any(
        (directory / name).exists()
        for directory in _archive_dirs(log_path) for name in (archive, LATE_ARCHIVE_PREFIX + archive)
    ):
        at += 1
    name = f"{at}.{new.st_ino}.{old.st_ino}.{start}.{len(retained)}.{_content_digest(data[:start])}"
    retired_path = Path(raw_temp).rename(retired_dir / f"{archive}.{name}.raw")
    held_archive = f"{stem}-{at}-held{suffix}"
    held_path = retired_dir / f"{held_archive}.{name}.held"
    os.link(log_path, held_path)
    if not _has_name(held_path, old):
        held_path.unlink()
        raise OSError(errno.ESTALE, "an older release rotated the log", str(log_path))
    _fsync_path(retired_dir)
    found = os.fstat(old_handle.fileno())
    if start == len(data) == found.st_size and found.st_mtime_ns == unread.st_mtime_ns:
        old_handle.write(END_OF_READ_LOG)
        old_handle.flush()
    _exchange_names(retired_path, log_path)
    _fsync_path(log_path.parent)
    if start:
        try:
            _publish_archive(
                rotated, archive if _has_name(retired_path, old) else held_archive, archive_dir, log_path)
        except OSError as exc:
            print(f"Warning: {retired_path} is archived later: {exc}", file=sys.stderr)
    return retired_path


def rotate_jsonl(
    log_path: Path,
    *,
    threshold: int,
    archive_dir: Path,
    archive_stem: str,
    archive_suffix: str,
    keep_lines: int = 0,
) -> Path | None:
    """Rotate a JSONL log without ever leaving a file that may hold records unnamed.

    A process of an older release takes no lock. It can append to the file it
    opened at any time, also after this one read EOF, and can rotate the log
    itself. So the log changes by one exchange of names, and the old file is
    removed only after its archive is published and the kernel confirms that no
    writer has it open. Until then every call, from either rotator, tries again.

    Returns the archive, or the raw file while there is none yet, and None when
    nothing was rotated.
    """
    if threshold <= 0:
        return None
    retired_dir = _retired_log_dir(log_path)
    try:
        if log_path.stat().st_size > threshold:
            retired_dir.mkdir(parents=True, exist_ok=True)
        elif not retired_dir.is_dir() or not {*os.listdir(retired_dir)} - {
            _append_copy_path(log_path, log_path.stat().st_ino).name}:
            return None
    except FileNotFoundError:
        return None
    with _rotation_lock(log_path, fcntl.LOCK_EX):
        retired_path = None
        try:
            with locked_jsonl(log_path, "a+b") as old_handle:
                if os.fstat(old_handle.fileno()).st_size > threshold:  # Else another writer was first.
                    retired_path = _rotate_locked_log(
                        log_path, old_handle, archive_stem, archive_suffix, keep_lines, archive_dir)
            # The old handle is closed by now: it was itself open for writing.
        finally:
            _settle_retired_logs(log_path, archive_dir)
        if retired_path is None:
            return None
        archive = RETIRED_LOG_NAME_RE.fullmatch(retired_path.name)["archive"]
        return _published_archive(log_path, archive) or (retired_path if retired_path.exists() else None)


def _rotate_activity_log_if_needed(config: dict[str, Any], log_path: Path) -> None:
    threshold = _activity_log_rotate_threshold(config)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        rotate_jsonl(
            log_path,
            threshold=threshold,
            archive_dir=_archive_dirs(log_path)[1],
            archive_stem=f"{log_path.stem}-{stamp}",
            archive_suffix=".jsonl.gz",
            keep_lines=0,
        )
    except OSError as exc:
        # Rotation is housekeeping: failing it must not lose the record being written.
        print(f"Warning: cannot rotate {log_path}: {exc}", file=sys.stderr)


def write_activity_log(config: dict[str, Any], entry: dict[str, Any]) -> None:
    payload = {
        "ts": utc_now(),
        "agent": "Orchestrator",
        **entry,
    }
    log_path = config_path(config, "activity_log")
    _rotate_activity_log_if_needed(config, log_path)
    append_jsonl(log_path, payload, keep_copy=True)


def runtime_log_path(prefix: str, target: str) -> Path:
    slug = normalize_agent_id(target) or "unknown"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    suffix = uuid.uuid4().hex[:6]
    return ORCHESTRATOR_DIR / "logs" / f"{stamp}-{prefix}-{slug}-{suffix}.log"


def new_runtime_id(prefix: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}-{uuid.uuid4().hex[:8]}"


def worker_runtime_paths(config: dict[str, Any], run_id: str) -> dict[str, Path]:
    safe_run_id = re.sub(r"[^a-zA-Z0-9_.-]+", "-", str(run_id or "worker")).strip("-") or "worker"
    try:
        root = config_path(config, "state_file").parent / "worker-runtime"
    except KeyError:
        try:
            root = config_path(config, "status_file").parent / ".orchestrator" / "worker-runtime"
        except KeyError:
            root = ORCHESTRATOR_DIR / "worker-runtime"
    return {
        "heartbeat_path": root / "heartbeats" / f"{safe_run_id}.json",
        "status_path": root / "status" / f"{safe_run_id}.json",
        "claude_login_copies": root / "claude-login-copies",
    }


def protected_execution_paths(
    config: dict[str, Any],
    task_id: str | None,
    prepared: Any = None,
) -> tuple[str, ...]:
    """The canonical task's protection, refusing any drift from what was prepared.

    The workspace lease records what it enforced.  A launch or resume must see
    the same list in the canonical record at that moment: loss, reduction,
    addition or a missing record all refuse, and a cached snapshot is never a
    substitute for the canonical record.
    """
    try:
        prepared_paths = worktree_cleanliness.normalize_protected_paths(prepared)
    except worktree_cleanliness.ProtectedPathPolicyError as error:
        raise worktree_cleanliness.ProtectedExecutionUnavailable(str(error)) from error
    if not task_id:
        if prepared_paths:
            raise worktree_cleanliness.ProtectedExecutionUnavailable(
                "protected launch has no task id to confirm against the canonical record"
            )
        return ()
    try:
        status = load_status(config)
    except Exception as error:  # noqa: BLE001 - any unreadable status refuses a protected launch
        if prepared_paths:
            raise worktree_cleanliness.ProtectedExecutionUnavailable(
                f"canonical status is unreadable: {error}"
            ) from error
        return ()
    schema = config.get("schema", {}) if isinstance(config.get("schema"), dict) else {}
    task_id_field = schema.get("task_id_field", "id")
    record = next(
        (
            task
            for task in status.get(schema.get("tasks_path", "tasks"), []) or []
            if isinstance(task, dict) and str(task.get(task_id_field) or "") == str(task_id)
        ),
        None,
    )
    if record is None:
        if prepared_paths:
            raise worktree_cleanliness.ProtectedExecutionUnavailable(
                f"canonical task {task_id} is missing; prepared protection cannot be confirmed"
            )
        return ()
    try:
        canonical = worktree_cleanliness.task_protected_paths(record)
    except worktree_cleanliness.ProtectedPathPolicyError as error:
        raise worktree_cleanliness.ProtectedExecutionUnavailable(str(error)) from error
    if canonical != prepared_paths:
        raise worktree_cleanliness.ProtectedExecutionUnavailable(
            f"protected_paths drifted between workspace preparation {list(prepared_paths)} "
            f"and launch {list(canonical)} for {task_id}"
        )
    return canonical


def spawn_background_process(
    command: list[str],
    *,
    cwd: Path | None = None,
    log_path: Path,
    env: dict[str, str] | None = None,
    run_id: str | None = None,
    heartbeat_path: Path | None = None,
    status_path: Path | None = None,
    heartbeat_interval_seconds: int = 15,
    runner_enabled: bool = True,
    protected_paths: tuple[str, ...] | list[str] = (),
    protected_alias_roots: tuple[Path, ...] | list[Path] = (),
) -> tuple[subprocess.Popen[str], Path]:
    """Start a native worker.  Protected tasks start only inside a proven sandbox.

    For a task with ``protected_paths`` the whole runner (and so the provider
    CLI and every subprocess it starts) runs under Bubblewrap with each
    protected path masked read-only.  If that boundary cannot be proven by a
    live probe this raises ``ProtectedExecutionUnavailable`` before any
    process exists; there is no unsandboxed fallback.
    """
    if protected_paths and cwd is None:
        raise worktree_cleanliness.ProtectedExecutionUnavailable("protected launch requires its task workspace")
    ensure_parent(log_path)
    command_to_spawn = list(command)
    spawn_env = env
    if runner_enabled and run_id:
        if heartbeat_path is None:
            heartbeat_path = log_path.with_suffix(log_path.suffix + ".heartbeat.json")
        if status_path is None:
            status_path = log_path.with_suffix(log_path.suffix + ".status.json")
        ensure_parent(heartbeat_path)
        ensure_parent(status_path)
        spawn_env = dict(env or os.environ)
        spawn_env["ORCH_RUN_ID"] = str(run_id)
        spawn_env["ORCH_HEARTBEAT_PATH"] = str(heartbeat_path)
        spawn_env["ORCH_RUNNER_STATUS_PATH"] = str(status_path)
        command_to_spawn = [
            sys.executable,
            str(ORCHESTRATOR_DIR / "worker_runner.py"),
            "--run-id",
            str(run_id),
            "--heartbeat-path",
            str(heartbeat_path),
            "--status-path",
            str(status_path),
            "--heartbeat-interval-seconds",
            str(max(1, int(heartbeat_interval_seconds or 15))),
            "--",
            *command,
        ]
    if protected_paths:
        command_to_spawn = worktree_cleanliness.protected_execution_argv(
            command_to_spawn,
            cwd=Path(cwd),
            protected_paths=protected_paths,
            alias_roots=protected_alias_roots,
            runner_root=ORCHESTRATOR_DIR.parent if runner_enabled and run_id else None,
        )
    handle = log_path.open("w", encoding="utf-8")
    process = subprocess.Popen(
        command_to_spawn,
        cwd=str(cwd or ROOT),
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
        env=spawn_env,
        start_new_session=True,
    )
    return process, log_path


def snapshot_task(task: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "id": task.get(schema["task_id_field"]),
        "status": task.get(schema["status_field"]),
        "owner": task.get(schema["assignee_field"]),
        "reviewer": task.get(schema["reviewer_field"]),
        "artifacts": list(task.get(schema.get("artifacts_field", "artifacts"), []) or []),
        "next": task.get(schema.get("next_field", "next")),
        "last_update": task.get(schema.get("last_update_field", "last_update")),
    }
    for key in (
        "task_class",
        "auto_generated",
        "helper_parent",
        "helper_kind",
        "mutates_canonical",
        "auto_created_by",
        "source_plane",
        "source_ref",
        "materialization_ref",
        worktree_cleanliness.PROTECTED_PATHS_FIELD,
    ):
        if key in task:
            payload[key] = task.get(key)
    return payload


def load_status(config: dict[str, Any]) -> dict[str, Any]:
    return load_json(config_path(config, "status_file"), default={}) or {}


def planning_shared_files(planning_state: dict[str, Any] | None = None) -> list[Path]:
    state = planning_state if planning_state is not None else (load_json(PLANNING_STATE_PATH, default={}) or {})
    if str(state.get("status") or "") not in {"active", "human_required"}:
        return []

    files: list[Path] = []
    readme_path = resolve_path(((state.get("artifacts", {}) or {}).get("planning_readme", {}) or {}).get("path"))
    session_path = resolve_path(state.get("session_file"))
    for candidate in (readme_path, session_path):
        if candidate and candidate.exists():
            files.append(candidate)

    if not files:
        for path in DEFAULT_PLANNING_SHARED_FILES:
            if path.exists():
                files.append(path)

    unique: list[Path] = []
    seen: set[Path] = set()
    for path in files:
        if path in seen:
            continue
        seen.add(path)
        unique.append(path)
    return unique


def selected_shared_files(config: dict[str, Any]) -> list[Path]:
    files: list[Path] = []
    for key in ("status_file", "current_work", "activity_log", "dashboard"):
        path = config.get("paths", {}).get(key)
        if path:
            files.append(config_path(config, key))
    files.extend(planning_shared_files())
    return files


def compact_whitespace(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def stable_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def approval_tool_input_signature(tool_input: Any) -> str:
    try:
        payload = stable_json(tool_input if tool_input is not None else {})
    except TypeError:
        payload = compact_whitespace(tool_input)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def approval_tool_input_preview(tool_input: Any, *, limit: int = 220) -> str:
    if isinstance(tool_input, dict):
        for key in ("command", "cmd", "raw_command", "query", "path", "file", "url"):
            value = compact_whitespace(tool_input.get(key))
            if value:
                return value[:limit]
        preview = compact_whitespace(stable_json(tool_input))
        return preview[:limit]
    if isinstance(tool_input, list):
        preview = compact_whitespace(stable_json(tool_input))
        return preview[:limit]
    return compact_whitespace(tool_input)[:limit]


def unique_strings(items: list[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for item in items:
        value = str(item or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def summarize_failure_reason(reason: str | None, provider: str | None = None, *, limit: int = 180) -> dict[str, str]:
    raw = compact_whitespace(reason)
    provider_label = str(provider or "").strip() or "provider"
    if not raw:
        return {"kind": "unknown", "summary": f"{provider_label} failure", "detail": ""}

    lowered = raw.lower()
    if is_github_cli_auth_failure(raw):
        return {"kind": "tool_auth", "summary": "GitHub CLI auth unavailable", "detail": raw[: max(420, limit)]}
    if "you have no quota" in lowered:
        return {"kind": "quota", "summary": "402 You have no quota", "detail": raw[: max(420, limit)]}
    if "credit balance is too low" in lowered or "billing_error" in lowered:
        return {"kind": "quota", "summary": "Credit balance is too low", "detail": raw[: max(420, limit)]}
    if "free daily quota has been reached" in lowered:
        return {"kind": "quota", "summary": "Daily quota exceeded", "detail": raw[: max(420, limit)]}
    if "hit your usage limit" in lowered:
        return {"kind": "quota", "summary": "Codex usage limit reached", "detail": raw[: max(420, limit)]}
    if "hit your limit" in lowered:
        return {"kind": "quota", "summary": "Rate limit reached", "detail": raw[: max(420, limit)]}
    if "config.toml" in lowered and (
        "error loading" in lowered
        or "cannot be parsed" in lowered
        or "unsupported service_tier" in lowered
        or "unknown variant" in lowered
    ):
        return {"kind": "provider_config", "summary": "Provider config invalid", "detail": raw[: max(420, limit)]}
    if "rate limit" in lowered or "rate limited" in lowered or "capacity" in lowered or "quota exceeded" in lowered or "quota_exhausted" in lowered or "free tier quota exceeded" in lowered:
        return {"kind": "capacity", "summary": "Capacity / rate limit failure", "detail": raw[: max(420, limit)]}
    if "unauthorized" in lowered or "authentication" in lowered or "invalid api key" in lowered:
        return {"kind": "auth", "summary": "Authentication failure", "detail": raw[: max(420, limit)]}
    if "an unexpected critical error occurred" in lowered:
        return {"kind": "unknown_critical", "summary": "Unexpected critical provider failure", "detail": raw[: max(420, limit)]}
    return {"kind": "terminal", "summary": raw[:limit], "detail": raw[: max(420, limit)]}


def task_brief_path(task_id: str | None) -> Path:
    slug = normalize_agent_id(task_id or "unknown-task") or "unknown-task"
    if task_id and task_id != task_id.strip():  # Another card than the one without the blanks.
        slug += f"-{hashlib.sha256(task_id.encode()).hexdigest()[:12]}"
    return TASK_BRIEFS_DIR / f"{slug}.md"


def _recent_task_activity(config: dict[str, Any], task_id: str, *, limit: int = 6) -> list[dict[str, Any]]:
    try:
        path = config_path(config, "activity_log")
    except Exception:
        return []
    if not path.exists():
        return []

    entries: list[dict[str, Any]] = []
    chunk_size = 64 * 1024
    max_scan_bytes = 16 * 1024 * 1024
    scanned = 0

    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        buffer = b""

        while position > 0 and len(entries) < limit and scanned < max_scan_bytes:
            read_size = min(chunk_size, position)
            position -= read_size
            handle.seek(position)
            chunk = handle.read(read_size)
            scanned += read_size
            buffer = chunk + buffer
            lines = buffer.splitlines()

            if position > 0:
                buffer = lines[0] if lines else buffer
                complete_lines = lines[1:]
            else:
                buffer = b""
                complete_lines = lines

            for raw_line in reversed(complete_lines):
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    # Ignore a partially-written tail line rather than stalling dispatch.
                    continue
                if str(entry.get("task_id") or "") != task_id:
                    continue
                entries.append(entry)
                if len(entries) >= limit:
                    break

    entries.reverse()
    return entries


def normalize_source_doc_path(rel_path: str) -> str:
    path_str = str(rel_path or "").strip().replace("\\", "/")
    while path_str.startswith("./"):
        path_str = path_str[2:]
    return path_str.lstrip("/")


def validate_source_doc_path(
    rel_path: str,
    status_root: Path,
    *,
    task: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    materialize: bool = True,
) -> tuple[bool, str, str | None]:
    raw_str = str(rel_path or "").strip().replace("\\", "/")
    if raw_str.startswith("/") or Path(raw_str).is_absolute():
        return False, raw_str, "raw absolute path rejected"
    if config is not None:
        try:
            import source_document_router as sdr

            if materialize:
                resolved = sdr.resolve_source_document(config, status_root, raw_str, task=task)
                return True, resolved.context_path, None
            repository_slug, _requested_ref, _repository_path, explicit = sdr._parse_reference(raw_str, task)
            current_slug = sdr._git_remote_slug(status_root)
            if not explicit and (not repository_slug or repository_slug == current_slug):
                resolved = sdr.resolve_source_document(config, status_root, raw_str, task=task)
                return True, resolved.context_path, None
            with tempfile.TemporaryDirectory(prefix="source-doc-probe-") as tmpdir:
                resolved = sdr.resolve_source_document(config, Path(tmpdir), raw_str, task=task)
                return True, resolved.context_path, None
        except Exception as exc:
            from source_document_router import SourceDocumentRoutingError

            if isinstance(exc, SourceDocumentRoutingError):
                return False, raw_str, str(exc)
            raise
    norm = normalize_source_doc_path(rel_path)
    if not norm:
        return False, norm, "empty path"
    parts = Path(norm).parts
    if ".." in parts:
        return False, norm, "traversal path rejected"
    try:
        resolved_status_root = status_root.resolve()
        target = (status_root / norm).resolve()
        target.relative_to(resolved_status_root)
    except Exception:
        return False, norm, "external or traversal path rejected"

    if not target.exists():
        return False, norm, "missing source document"

    if target.is_dir():
        inventory_candidates = ["manifest.json", "inventory.json", ".inventory", "LATEST.json"]
        has_inventory = any((target / inv).exists() for inv in inventory_candidates)
        if not has_inventory:
            return False, norm, "directory without inventory manifest"

        for item in target.rglob("*"):
            try:
                resolved_item = item.resolve()
                resolved_item.relative_to(resolved_status_root)
            except Exception:
                return False, norm, f"external directory child symlink rejected for '{item.relative_to(status_root)}'"

    return True, norm, None


def validate_destination_context_path(
    rel_context_path: str,
    workspace_path: Path,
) -> tuple[bool, Path, str]:
    """Validate that a relative context file destination path stays safely beneath workspace_path.

    Returns (is_valid, destination_path, error_reason).
    """
    rel_str = str(rel_context_path or "").strip().replace("\\", "/")
    if not rel_str or Path(rel_str).is_absolute():
        return False, workspace_path, "empty or absolute destination path rejected"

    norm_rel = normalize_source_doc_path(rel_str)
    if not norm_rel:
        return False, workspace_path, "empty destination path rejected"

    parts = Path(norm_rel).parts
    if ".." in parts:
        return False, workspace_path, f"traversal destination path rejected for '{rel_str}'"

    resolved_workspace = workspace_path.resolve()
    destination = workspace_path / norm_rel

    # Check 1: Destination resolution
    try:
        resolved_dest = destination.resolve()
        resolved_dest.relative_to(resolved_workspace)
    except (ValueError, RuntimeError):
        return False, destination, f"destination path '{rel_str}' escapes workspace root"

    # Check 2: Check every path component from workspace_path to destination
    curr = workspace_path
    for part in parts:
        curr = curr / part
        if os.path.islink(curr) or curr.is_symlink():
            return (
                False,
                destination,
                f"destination component '{part}' is a symlink",
            )

    return True, destination, ""



def task_brief_canonical_hash(task: dict[str, Any]) -> str:
    task_id = str(task.get("id") or "")
    source_docs = [normalize_source_doc_path(str(item)) for item in (task.get("source_docs") or []) if str(item).strip()]
    acceptance = [str(item).strip() for item in (task.get("acceptance") or []) if str(item).strip()]
    verification = [str(item).strip() for item in (task.get("verification") or []) if str(item).strip()]
    depends_on = [str(item).strip() for item in (task.get("depends_on") or []) if str(item).strip()]
    artifacts = [str(item).strip() for item in (task.get("artifacts") or []) if str(item).strip()]
    canonical_payload = {
        "id": task_id,
        "title": task.get("title"),
        "status": str(task.get("status") or "-"),
        "owner": str(task.get("owner") or "-"),
        "reviewer": str(task.get("reviewer") or "-"),
        "phase": str(task.get("phase") or "-"),
        "summary_zh": str(task.get("summary_zh") or "-"),
        "last_update": str(task.get("last_update") or "-"),
        "next": task.get("next"),
        "depends_on": depends_on,
        "artifacts": artifacts,
        "source_docs": source_docs,
        "acceptance": acceptance,
        "verification": verification,
    }
    return hashlib.sha256(json.dumps(canonical_payload, sort_keys=True).encode("utf-8")).hexdigest()


def is_task_brief_stale(text: str, task: dict[str, Any]) -> bool:
    if not text or not isinstance(task, dict):
        return True

    patterns = {
        "status": [r"^-\s*Status:\s*(.+)$"],
        "owner": [r"^-\s*Owner:\s*(.+)$"],
        "reviewer": [r"^-\s*Reviewer:\s*(.+)$"],
        "last_update": [r"^-\s*Last update:\s*(.+)$", r"^-\s*Last Update:\s*(.+)$", r"^-\s*Task Last Update:\s*(.+)$"],
    }

    for field, regexes in patterns.items():
        expected = str(task.get(field) or "").strip()
        if not expected or expected == "-":
            continue
        found_val = None
        for regex in regexes:
            match = re.search(regex, text, re.MULTILINE | re.IGNORECASE)
            if match:
                found_val = match.group(1).strip()
                break
        if found_val is not None and found_val.lower() != expected.lower():
            return True

    sha_match = re.search(r"^-\s*SHA256:\s*([a-fA-F0-9]{64})$", text, re.MULTILINE)
    if not sha_match:
        return True
    expected_hash = task_brief_canonical_hash(task)
    if sha_match.group(1).lower() != expected_hash.lower():
        return True

    expected_docs = [normalize_source_doc_path(str(item)) for item in (task.get("source_docs") or []) if str(item).strip()]
    source_docs_match = re.search(r"^##\s*Source Documents\s*\n((?:(?!\n##\s).)*)", text, re.MULTILINE | re.DOTALL)
    if not source_docs_match:
        return True

    block = source_docs_match.group(1)
    found_docs: list[str] = []
    for line in block.splitlines():
        line_str = line.strip()
        if line_str.startswith("-"):
            val = line_str[1:].strip()
            if val and val.lower() != "none":
                found_docs.append(normalize_source_doc_path(val))
    if found_docs != expected_docs:
        return True

    return False


def _board_and_archived_task(
    config: dict[str, Any], tasks: list[Any], task_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The records of exactly this card on the board and in the archive; the archive looks ids up without blanks."""
    active_task = next((t for t in tasks if isinstance(t, dict) and str(t.get("id") or "") == task_id), None)
    archive_file = delivery_status_root(config) / "ai-task-archive" / "tasks" / f"{task_id}.json"
    archived_task = None
    if archive_file.exists():
        snapshot = load_json(archive_file, default=None)
        if isinstance(snapshot, dict) and isinstance(snapshot.get("task"), dict):
            archived_task = snapshot["task"]
    if not archived_task and task_id == task_id.strip():
        from task_archive import load_archived_task
        archived_task = load_archived_task(task_id)
    return active_task, archived_task


def validate_task_archive_ambiguity(config: dict[str, Any], task_id: str | None) -> None:
    if not task_id:
        return
    active_task, archived_task = _board_and_archived_task(
        config, load_status(config).get("tasks", []) or [], task_id)

    if active_task and archived_task:
        for k in ("status", "owner", "reviewer", "last_update", "title", "phase", "summary_zh", "next"):
            active_val = str(active_task.get(k) or "").strip()
            archived_val = str(archived_task.get(k) or "").strip()
            if active_val != archived_val:
                raise ValueError(
                    f"Archived-task ambiguity for task {task_id}: active {k}='{active_task.get(k)}' != archived {k}='{archived_task.get(k)}'"
                )

        for k in ("depends_on", "artifacts", "source_docs", "acceptance", "verification"):
            if k == "source_docs":
                active_list = [normalize_source_doc_path(str(x)) for x in (active_task.get(k) or []) if str(x).strip()]
                archived_list = [normalize_source_doc_path(str(x)) for x in (archived_task.get(k) or []) if str(x).strip()]
            else:
                active_list = [str(x).strip() for x in (active_task.get(k) or []) if str(x).strip()]
                archived_list = [str(x).strip() for x in (archived_task.get(k) or []) if str(x).strip()]

            if active_list != archived_list:
                raise ValueError(
                    f"Archived-task ambiguity for task {task_id}: active {k}={active_list} != archived {k}={archived_list}"
                )


def generate_task_brief_content(
    config: dict[str, Any],
    task_id: str | None,
    *,
    generated_at: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    if not task_id:
        raise ValueError("task_id is required")
    status_data = load_status(config)
    tasks = status_data.get("tasks", []) or []
    from task_archive import TaskResolver

    resolver = TaskResolver(tasks)

    active_task, archived_task = _board_and_archived_task(config, tasks, task_id)

    validate_task_archive_ambiguity(config, task_id)

    task = active_task or archived_task
    if task is None:
        raise ValueError(f"Task not found: {task_id}")

    deps = [resolver.get(dep_id) for dep_id in (task.get("depends_on") or [])]
    deps = [item for item in deps if item]
    planning_state = load_json(PLANNING_STATE_PATH, default={}) or {}
    planning_active = str(planning_state.get("status") or "") in {"active", "human_required", "accepted"}
    source_ref = task.get("source_ref") if isinstance(task.get("source_ref"), dict) else {}
    source_plane = str(task.get("source_plane") or "").strip()
    source_docs = [normalize_source_doc_path(str(item)) for item in (task.get("source_docs") or []) if str(item).strip()]
    acceptance = [str(item).strip() for item in (task.get("acceptance") or []) if str(item).strip()]
    verification = [str(item).strip() for item in (task.get("verification") or []) if str(item).strip()]
    recent = _recent_task_activity(config, task_id)
    artifacts = [str(item).strip() for item in (task.get("artifacts") or []) if str(item).strip()]

    rel_source_path = relpath(task_brief_path(task_id))
    gen_time = generated_at or utc_now()
    task_last_update = str(task.get("last_update") or "-")
    task_status_val = str(task.get("status") or "-")
    task_owner_val = str(task.get("owner") or "-")
    task_reviewer_val = str(task.get("reviewer") or "-")

    sha256_hash = task_brief_canonical_hash(task)

    header_lines = [
        f"# Task Brief: {task_id}",
        "",
        f"- Source Path: {rel_source_path}",
        f"- Generated At: {gen_time}",
        f"- Task Last Update: {task_last_update}",
        f"- Status: {task_status_val}",
        f"- Owner: {task_owner_val}",
        f"- Reviewer: {task_reviewer_val}",
        f"- SHA256: {sha256_hash}",
        "",
        "This file is generated by the orchestrator for task-scoped execution context.",
        "Treat `ai-status.json` as the durable execution source of truth only when you need to verify or update state.",
        "Do not read `current-work.md` by default for implementation context.",
        "",
        "## Task",
        f"- Title: {task.get('title') or '-'}",
        f"- Status: {task_status_val}",
        f"- Owner: {task_owner_val}",
        f"- Reviewer: {task_reviewer_val}",
        f"- Phase: {task.get('phase') or '-'}",
        f"- Last update: {task_last_update}",
        f"- Next: {compact_whitespace(task.get('next') or '-')}",
        "",
        "## Summary",
        f"{task.get('summary_zh') or '-'}",
        "",
        "## Dependencies",
    ]

    body = list(header_lines)
    if deps:
        body.extend(
            f"- {dep.get('id')}: {resolver.dependency_status(dep.get('id'))} · {compact_whitespace(dep.get('title') or dep.get('summary_zh') or '-')}"
            for dep in deps
        )
    else:
        body.append("- none")

    body.extend(["", "## Artifacts"])
    body.extend([f"- {item}" for item in artifacts] or ["- none"])
    body.extend(["", "## Source Documents"])
    body.extend([f"- {item}" for item in source_docs] or ["- none"])
    body.extend(["", "## Acceptance"])
    body.extend([f"- {item}" for item in acceptance] or ["- none"])
    body.extend(["", "## Verification"])
    if verification:
        verification_audits = verification_evidence.audit_commands(verification)
        for audit in verification_audits:
            if audit.ok:
                body.append(f"- `{audit.command}`")
            else:
                body.append(
                    f"- `{audit.command}` — REJECTED ({', '.join(audit.violations)}): "
                    + "; ".join(audit.details)
                )
        body.extend(
            [
                "",
                "### Verification Evidence Policy",
                "- Run each command so its own exit code survives: no pipe without `set -o pipefail`,",
                "  no `|| true`, no `; echo ...` tail, no `set +e`, no backgrounding.",
                "- Record a receipt binding head SHA, exact command, real exit code, duration, and test selection.",
                "- A run killed by a signal or timeout is `interrupted`, never a pass, and is repeated with the",
                "  same selection rather than escalated to a wider suite.",
                "- Re-running an already-measured head SHA and selection needs an explicit retry reason.",
            ]
        )
        rejected = [audit for audit in verification_audits if not audit.ok]
        if rejected:
            body.append(
                f"- {len(rejected)} declared command(s) above are rejected by the policy and must be fixed before use."
            )
    else:
        body.append("- none")
    body.extend(["", "## Recent Task Activity"])
    if recent:
        body.extend(
            f"- {entry.get('ts') or '-'} · {entry.get('agent') or '-'} · {entry.get('type') or '-'} · {compact_whitespace(entry.get('message') or '-')}"
            for entry in recent
        )
    else:
        body.append("- none")

    body.extend(["", "## Relevant Canonical Files", "- AI_COLLABORATION_GUIDE.md", "- ai-status.json"])
    if planning_active:
        session_file = str(planning_state.get("session_file") or "").strip()
        if session_file:
            body.append(f"- {session_file}")
        else:
            fallback_planning_files = planning_shared_files(planning_state)
            if fallback_planning_files:
                body.append(f"- {relpath(fallback_planning_files[0])}")

    if source_plane or source_ref:
        body.extend(["", "## Planning Origin"])
        body.append(f"- Source plane: {source_plane or '-'}")
        if source_ref:
            for label, key in (
                ("Session", "session_id"),
                ("Phase", "phase"),
                ("Profile", "profile"),
                ("Planning dir", "planning_dir"),
                ("Session file", "session_file"),
                ("Consensus packet", "consensus_packet"),
                ("Execution materialization", "execution_materialization"),
            ):
                value = str(source_ref.get(key) or "").strip()
                if value:
                    body.append(f"- {label}: {value}")

    body.extend([f"- {item}" for item in artifacts[:6] if item not in {"AI_COLLABORATION_GUIDE.md", "ai-status.json"}])
    body.extend(
        [
            "",
            "## Working Rules",
            "- Use scripts/ai-status.sh or python3 scripts/ai_status.py for status changes.",
            "- Keep execution updates short and structured.",
            "- If you need raw provider/debug details, ask for the relevant runtime log or evidence ref instead of scanning global summaries.",
            "",
        ]
    )

    full_text = "\n".join(body)
    return full_text, sha256_hash, task


def write_task_brief(config: dict[str, Any], task_id: str | None) -> Path | None:
    if not task_id:
        return None
    validate_task_archive_ambiguity(config, task_id)
    path = task_brief_path(task_id)
    ensure_parent(path)

    status_data = load_status(config)
    tasks = status_data.get("tasks", []) or []
    active_task, archived_task = _board_and_archived_task(config, tasks, task_id)
    task = active_task or archived_task
    if task is None:
        return None

    if path.exists():
        existing_text = path.read_text(encoding="utf-8")
        if not is_task_brief_stale(existing_text, task):
            return path

    text, _, _ = generate_task_brief_content(config, task_id)
    path.write_text(text, encoding="utf-8")
    return path


def required_execution_context_files(task_id: str | None, *, brief: Path | None = None) -> list[str]:
    """Mandatory worker context names without generating briefs or source caches."""
    files = ["AI_COLLABORATION_GUIDE.md"]
    if task_id:
        files.append(relpath(brief or task_brief_path(task_id)))
    if WORKER_ANCHOR_SPEC_PATH.exists():
        files.append(relpath(WORKER_ANCHOR_SPEC_PATH))
    if CLOSEOUT_SPEC_PATH.exists():
        files.append(relpath(CLOSEOUT_SPEC_PATH))
    files.append("ai-status.json")
    return unique_strings(files)


def execution_context_files(
    config: dict[str, Any], task_id: str | None, *, materialize: bool = True
) -> list[str]:
    files = ["AI_COLLABORATION_GUIDE.md"]
    try:
        status_root = config_path(config, "status_file", default=str(ROOT / "ai-status.json")).parents[0].resolve()
    except KeyError:
        status_root = ROOT.resolve()

    status_data = load_status(config)
    tasks = status_data.get("tasks", []) or []
    active_task, archived_task = _board_and_archived_task(config, tasks, str(task_id or ""))
    task = active_task or archived_task

    is_mutating_or_p0 = False
    if task:
        is_mutating_or_p0 = (
            str(task.get("priority") or "").upper() == "P0"
            or bool(task.get("mutates_canonical"))
            or str(task.get("phase") or "").strip() != "Unassigned"
        )
        source_docs = task.get("source_docs") or []
        for doc_entry in source_docs:
            valid, norm_path, err_reason = validate_source_doc_path(
                doc_entry, status_root, task=task, config=config, materialize=materialize
            )
            if not valid:
                if is_mutating_or_p0:
                    raise ValueError(f"Fail-closed on task {task_id}: {err_reason} for source_doc '{doc_entry}'")
            else:
                files.append(norm_path)

    if not materialize:
        try:
            validate_task_archive_ambiguity(config, task_id)
        except Exception:
            if is_mutating_or_p0:
                raise
            files.append("ai-status.json")
            return unique_strings(files)
        files.extend(required_execution_context_files(task_id if task is not None else None))
        return unique_strings(files)

    try:
        brief = write_task_brief(config, task_id)
    except Exception as exc:
        if is_mutating_or_p0:
            raise
        write_activity_log(
            config,
            {
                "type": "task_brief_generation_failed",
                "task_id": task_id,
                "message": f"Fell back to minimal execution context after task brief generation failed: {type(exc).__name__}: {exc}",
            },
        )
        files.append("ai-status.json")
        return unique_strings(files)

    files.extend(required_execution_context_files(task_id if brief is not None else None, brief=brief))
    return unique_strings(files)


def write_failure_evidence(
    config: dict[str, Any],
    *,
    worker: dict[str, Any],
    reason: str | None,
    failure_kind: str | None = None,
) -> str | None:
    run_id = str(worker.get("run_id") or "").strip()
    if not run_id:
        return None
    path = evidence_dir(config) / f"{normalize_agent_id(run_id) or run_id}.json"
    ensure_parent(path)
    payload = {
        "recorded_at": utc_now(),
        "task_id": worker.get("task_id"),
        "run_id": run_id,
        "provider": worker.get("provider"),
        "agent_id": worker.get("agent_id"),
        "failure_kind": failure_kind,
        "reason": reason or "",
        "log_path": worker.get("log_path"),
        "session_id": worker.get("session_id"),
        "queue_event_id": worker.get("queue_event_id"),
    }
    write_json(path, payload)
    return relpath(path)


def write_approval_evidence(
    config: dict[str, Any],
    *,
    approval_id: str | None,
    stage: str,
    payload: dict[str, Any],
) -> str | None:
    approval_slug = normalize_agent_id(approval_id or "approval") or "approval"
    stage_slug = normalize_agent_id(stage) or "event"
    path = evidence_dir(config) / f"{approval_slug}-{stage_slug}.json"
    ensure_parent(path)
    write_json(
        path,
        {
            "recorded_at": utc_now(),
            "approval_id": approval_id,
            "stage": stage,
            **payload,
        },
    )
    return relpath(path)


def write_verification_receipt(config: dict[str, Any], *, receipt: dict[str, Any]) -> str | None:
    """Persist a verification receipt into the existing evidence directory.

    Verification evidence reuses the supervisor's one receipt store rather than
    introducing a parallel results location, so a reader who already knows
    where failure and approval evidence lives finds this next to it. The store
    layout lives in ``verification_evidence`` so the finalize gate in
    ``delivery_toolchain`` reads exactly what this writes.
    """
    return relpath(verification_evidence.write_receipt(evidence_dir(config), receipt))


def load_verification_receipts(config: dict[str, Any], *, task_id: str | None = None) -> list[dict[str, Any]]:
    """Return previously recorded verification receipts, oldest first."""
    return verification_evidence.load_receipts(evidence_dir(config), task_id=task_id)


def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


if __name__ == "__main__":
    print("This module is shared by the orchestrator scripts and is not meant to be run directly.", file=sys.stderr)
    raise SystemExit(1)
