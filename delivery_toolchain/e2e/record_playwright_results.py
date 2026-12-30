#!/usr/bin/env python3
"""Wrap a Playwright JSON report with immutable runner/source metadata."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.product_e2e_receipt import (
    RAW_PLAYWRIGHT_PATH,
    SCHEMA_VERSION,
    canonical_json_bytes,
    decode_strict_json_bytes,
    parse_playwright_payload,
    sanitize_native_diagnostic_text,
    sanitize_native_worker_errors,
    seal_normalized,
    sha256_bytes,
    validate_native_verification,
    validate_raw_artifact,
)

_EXIT_CODE_RE = re.compile(r"^[+-]?[0-9]+$")
_NEGATIVE_NUMBER_RE = re.compile(r"^-(?:\d+|\d*\.\d+)$")
_REQUIRED_VALUE_OPTIONS = (
    "--payload",
    "--source-sha",
    "--tree-sha",
    "--command",
    "--version",
    "--started-at",
    "--ended-at",
    "--exit-code",
)
_OPTIONAL_VALUE_OPTIONS = (
    "--output",
    "--project",
    "--workers",
    "--retries",
)
_VALUE_OPTION_NAMES = frozenset(_REQUIRED_VALUE_OPTIONS) | frozenset(_OPTIONAL_VALUE_OPTIONS)
_HELP_OPTION_NAMES = frozenset({"-h", "--help"})
_ALL_OPTION_NAMES = _VALUE_OPTION_NAMES | _HELP_OPTION_NAMES


@dataclass(frozen=True)
class _ParsedCLI:
    namespace: argparse.Namespace | None
    help_requested: bool
    errors: tuple[str, ...]
    identified_output: Path | None


def build_artifact(
    payload: object,
    *,
    source_sha: str,
    tree_sha: str,
    command: str,
    version: str,
    started_at: str,
    ended_at: str,
    exit_code: int,
    environment: dict[str, str],
    native_verification: dict[str, object] | None = None,
) -> dict[str, object]:
    results, counts, integrity_errors = parse_playwright_payload(
        payload, expected_project=environment.get("project")
    )
    artifact: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "runner": "playwright",
        "source": {
            "commit_sha": source_sha,
            "tree_sha": tree_sha,
        },
        "run": {
            "command": command,
            "version": version,
            "started_at": started_at,
            "ended_at": ended_at,
            "exit_code": exit_code,
            "environment": environment,
        },
        "payload": payload,
        "payload_sha256": sha256_bytes(canonical_json_bytes(payload)),
        "counts": counts,
        "results": results,
        "integrity_errors": integrity_errors,
    }
    if native_verification is not None:
        artifact["native_verification"] = native_verification
    return seal_normalized(artifact, "normalized_artifact_sha256")


def _failure_exit_code(exit_code: int) -> int:
    return exit_code if 1 <= exit_code <= 255 else 1


def _remove_stale_output(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)


def _resolve_option(raw_name: str) -> tuple[str | None, str | None]:
    if raw_name == "-h":
        return "--help", None
    if raw_name.startswith("--") and len(raw_name) > 2:
        if raw_name in _ALL_OPTION_NAMES:
            return raw_name, None
        matches = sorted(opt for opt in _ALL_OPTION_NAMES if opt.startswith(raw_name))
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return None, f"ambiguous option: {raw_name} could match {', '.join(matches)}"
        return None, f"unrecognized option: {raw_name}"
    return None, None


def _looks_like_option_token(token: str) -> bool:
    return (
        token == "--"
        or token.startswith("--")
        or (
            token.startswith("-")
            and len(token) > 1
            and not _NEGATIVE_NUMBER_RE.fullmatch(token)
        )
    )


def _normalized_output_key(raw_path: str) -> tuple[object, ...]:
    """Identify a destination by its strictly resolved parent dir and literal leaf.

    Matches the directory-entry semantics of ``_remove_stale_output`` (unlink)
    and writing: terminal symlinks stay distinct from their targets, and ``..``
    after an unresolvable/nonexistent parent is never collapsed lexically.
    """
    if "\x00" in raw_path:
        return ("raw", raw_path)
    seps = "/" if os.sep == "/" else f"/{os.sep}"
    has_trailing_sep = len(raw_path) > 0 and raw_path[-1] in seps
    stripped = raw_path.rstrip(seps)
    if not stripped:
        try:
            return ("root", str(Path(raw_path).resolve(strict=True)))
        except (OSError, RuntimeError, ValueError):
            return ("raw", raw_path)
    is_abs = os.path.isabs(stripped)
    anchor = Path(stripped).anchor if is_abs else ""
    rest = stripped[len(anchor) :] if anchor else stripped
    split_pattern = r"/+" if os.sep == "/" else r"[\\/]+"
    raw_parts = [part for part in re.split(split_pattern, rest) if part]
    if not raw_parts:
        try:
            return ("root", str(Path(anchor or raw_path).resolve(strict=True)))
        except (OSError, RuntimeError, ValueError):
            return ("raw", raw_path)
    if has_trailing_sep:
        return ("dir", anchor, tuple(raw_parts))

    leaf = raw_parts[-1]
    parent_parts = raw_parts[:-1]
    if leaf in {".", ".."}:
        try:
            return ("dir_resolved", str(Path(stripped).resolve(strict=True)))
        except (OSError, RuntimeError, ValueError):
            return ("dir_unresolved", anchor, tuple(raw_parts))

    try:
        current = (
            Path(anchor).resolve(strict=True)
            if is_abs
            else Path.cwd().resolve(strict=True)
        )
    except (OSError, RuntimeError, ValueError):
        return ("raw", raw_path)

    unresolved: list[str] = []
    strict_active = True
    for part in parent_parts:
        if strict_active:
            if part == ".":
                continue
            try:
                resolved = (current / part).resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                strict_active = False
                unresolved.append(part)
                continue
            if resolved.is_dir():
                current = resolved
            else:
                strict_active = False
                unresolved.append(part)
        elif part != ".":
            unresolved.append(part)
    return ("entry", str(current), tuple(unresolved), leaf)


def _parse_cli_argv(raw_argv: Sequence[str]) -> _ParsedCLI:
    """Parse CLI arguments once so execution and failure cleanup agree on ``--output``."""
    values: dict[str, str] = {}
    output_specs: list[tuple[str, tuple[object, ...]]] = []
    output_ambiguous = False
    errors: list[str] = []
    help_requested = False
    exit_code_seen = False

    i = 0
    while i < len(raw_argv):
        token = raw_argv[i]
        if token == "--":
            extra = raw_argv[i + 1 :]
            if extra:
                errors.append(f"unrecognized arguments: {' '.join(extra)}")
            break

        if token.startswith("--") and "=" in token:
            opt_name, opt_val = token.split("=", 1)
            canonical, err = _resolve_option(opt_name)
            if canonical == "--help":
                errors.append(f"option {opt_name} does not take a value")
            elif canonical in _VALUE_OPTION_NAMES:
                if canonical == "--exit-code":
                    if exit_code_seen:
                        errors.append("argument --exit-code must be supplied exactly once")
                    exit_code_seen = True
                if canonical == "--output":
                    if opt_val == "":
                        output_ambiguous = True
                        errors.append("argument --output: expected a non-empty path")
                    else:
                        output_specs.append((opt_val, _normalized_output_key(opt_val)))
                else:
                    values[canonical] = opt_val
            else:
                errors.append(err or f"unrecognized argument: {token}")
            i += 1
            continue

        canonical, err = _resolve_option(token)
        if canonical == "--help":
            help_requested = True
            i += 1
            continue
        if canonical in _VALUE_OPTION_NAMES:
            if canonical == "--exit-code":
                if exit_code_seen:
                    errors.append("argument --exit-code must be supplied exactly once")
                exit_code_seen = True
                if i + 1 >= len(raw_argv):
                    errors.append(f"argument {token}: expected one argument")
                    i += 1
                    continue
                nxt = raw_argv[i + 1]
                # Only treat the next token as a separate option when it is "--"
                # or a genuine value option followed by its own non-option value.
                # Corrupted values like "--output=b", "--out=b", "--not-an-exit",
                # "-1e400", "--help", "-h", or trailing "--output" stay bound to
                # "--exit-code" so cleanup never mistakes them for another option.
                if nxt == "--" or (
                    "=" not in nxt
                    and _resolve_option(nxt)[0] in _VALUE_OPTION_NAMES
                    and i + 2 < len(raw_argv)
                    and not _looks_like_option_token(raw_argv[i + 2])
                ):
                    errors.append(f"argument {token}: expected one argument")
                    i += 1
                    continue
                values["--exit-code"] = nxt
                i += 2
                continue

            if i + 1 >= len(raw_argv) or _looks_like_option_token(raw_argv[i + 1]):
                errors.append(f"argument {token}: expected one argument")
                if canonical == "--output":
                    output_ambiguous = True
                i += 1
                continue
            val = raw_argv[i + 1]
            if canonical == "--output":
                if val == "":
                    output_ambiguous = True
                    errors.append(f"argument {token}: expected a non-empty path")
                else:
                    output_specs.append((val, _normalized_output_key(val)))
            else:
                values[canonical] = val
            i += 2
            continue

        errors.append(err or f"unrecognized argument: {token}")
        i += 1

    distinct_keys = {key for _, key in output_specs}
    if len(distinct_keys) > 1:
        output_ambiguous = True
        unique_raw = ", ".join(dict.fromkeys(raw for raw, _ in output_specs))
        errors.append(f"conflicting --output paths: {unique_raw}")
    identified_output = None
    if not output_ambiguous:
        if output_specs:
            identified_output = Path(output_specs[0][0])
        elif "--payload" in values:
            # A recording attempt with no explicit output owns the default too,
            # including when its terminal argument is missing. A bare unknown
            # option/help invocation does not establish recording intent.
            identified_output = ROOT / RAW_PLAYWRIGHT_PATH

    missing = [opt for opt in _REQUIRED_VALUE_OPTIONS if opt not in values]
    if missing:
        errors.append("the following arguments are required: " + ", ".join(missing))

    namespace: argparse.Namespace | None = None
    if not help_requested and not errors:
        namespace = argparse.Namespace(
            payload=Path(values["--payload"]),
            output=(
                identified_output
                if identified_output is not None
                else ROOT / RAW_PLAYWRIGHT_PATH
            ),
            source_sha=values["--source-sha"],
            tree_sha=values["--tree-sha"],
            command=values["--command"],
            version=values["--version"],
            started_at=values["--started-at"],
            ended_at=values["--ended-at"],
            exit_code=values["--exit-code"],
            project=values.get("--project", "chromium"),
            workers=values.get("--workers", "1"),
            retries=values.get("--retries", "0"),
        )
    return _ParsedCLI(
        namespace=namespace,
        help_requested=help_requested,
        errors=tuple(errors),
        identified_output=identified_output,
    )


def _parse_exit_code(raw: str) -> int:
    stripped = raw.strip()
    if not _EXIT_CODE_RE.fullmatch(stripped):
        raise ValueError(f"invalid --exit-code {raw!r}: expected an integer")
    return int(stripped)


def _load_native_verification(
    env: Mapping[str, str],
    *,
    source_sha: str,
    tree_sha: str,
    playwright_exit_code: int,
) -> dict[str, object] | None:
    """Load, bind, and sanitize the same-run native verification handoff record.

    Standalone Playwright recording sets neither env var and returns ``None``.
    Once either variable is present, this recorder never infers native success
    from Playwright: missing, corrupt, foreign or failing handoffs return a
    safe 6-key failure record containing no admission evidence.
    """
    if "ODP_E2E_NATIVE_VERIFICATION_FILE" not in env and "ODP_E2E_RUN_ID" not in env:
        return None

    expected_source = {"commit_sha": source_sha, "tree_sha": tree_sha}
    raw_run_id = env.get("ODP_E2E_RUN_ID", "").strip()
    try:
        raw_run_id.encode("utf-8")
        run_id_utf8_ok = True
    except UnicodeEncodeError:
        run_id_utf8_ok = False
    safe_run_id = raw_run_id if (raw_run_id and run_id_utf8_ok) else None

    def make_failure(
        reason: str,
        *,
        native_exit: int | None = None,
        worker_errors: list[dict[str, str]] | None = None,
    ) -> dict[str, object]:
        return {
            "run_id": safe_run_id,
            "source": expected_source,
            "native_exit_code": native_exit,
            "browser_returncode": playwright_exit_code,
            "worker_errors": worker_errors or [],
            "failure": (
                sanitize_native_diagnostic_text(reason, max_length=300)
                or "native verification failed"
            ),
        }

    if not raw_run_id:
        return make_failure("ODP_E2E_RUN_ID is missing or empty")
    if not run_id_utf8_ok:
        return make_failure(
            "ODP_E2E_RUN_ID contains invalid UTF-8 surrogate characters"
        )
    raw_path = env.get("ODP_E2E_NATIVE_VERIFICATION_FILE", "").strip()
    if not raw_path:
        return make_failure("ODP_E2E_NATIVE_VERIFICATION_FILE is missing or empty")
    try:
        raw_bytes = Path(raw_path).read_bytes()
    except OSError:
        return make_failure("native verification file is missing or unreadable")
    try:
        decoded = decode_strict_json_bytes(raw_bytes)
    except (ValueError, RecursionError) as exc:
        return make_failure(f"native verification file is malformed: {exc}")
    if not isinstance(decoded, dict):
        return make_failure("native verification payload must be an object")

    # Enforce same-run and same-source identity before retaining any diagnostic field.
    if decoded.get("run_id") != raw_run_id:
        return make_failure("native verification run_id does not match ODP_E2E_RUN_ID")
    if decoded.get("source") != expected_source:
        return make_failure("native verification source/tree does not match recorded source")

    errors = validate_native_verification(
        decoded,
        expected_source=expected_source,
        expected_run_id=raw_run_id,
        expected_browser_returncode=playwright_exit_code,
        require_success=True,
    )
    if not errors:
        return decoded

    raw_native_exit = decoded.get("native_exit_code")
    safe_native_exit = (
        raw_native_exit
        if isinstance(raw_native_exit, int) and not isinstance(raw_native_exit, bool)
        else None
    )
    safe_worker_errors = sanitize_native_worker_errors(decoded.get("worker_errors"))
    raw_failure = decoded.get("failure")
    if isinstance(raw_failure, str) and raw_failure.strip():
        extra_errors = [
            err for err in errors if not err.startswith("native_verification failed:")
        ]
        reason = raw_failure.strip()
        if extra_errors:
            reason = f"{reason}; {'; '.join(extra_errors)}"
    else:
        reason = "; ".join(errors)
    return make_failure(
        reason,
        native_exit=safe_native_exit,
        worker_errors=safe_worker_errors,
    )


def _build_help_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / RAW_PLAYWRIGHT_PATH)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--tree-sha", required=True)
    parser.add_argument("--command", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--started-at", required=True)
    parser.add_argument("--ended-at", required=True)
    parser.add_argument("--exit-code", required=True)
    parser.add_argument("--project", default="chromium")
    parser.add_argument("--workers", default="1")
    parser.add_argument("--retries", default="0")
    return parser


def _print_cli_error(errors: Sequence[str]) -> None:
    parser = _build_help_parser()
    parser.print_usage(sys.stderr)
    print(f"{parser.prog}: error: {'; '.join(errors)}", file=sys.stderr)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parsed = _parse_cli_argv(raw_argv)
    if parsed.help_requested:
        _build_help_parser().print_help()
        raise SystemExit(0)
    if parsed.errors or parsed.namespace is None:
        _print_cli_error(parsed.errors)
        raise SystemExit(2)
    return parsed.namespace


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parsed = _parse_cli_argv(raw_argv)
    if parsed.help_requested:
        _build_help_parser().print_help()
        return 0
    if parsed.errors or parsed.namespace is None:
        _print_cli_error(parsed.errors)
        if parsed.identified_output is not None:
            _remove_stale_output(parsed.identified_output)
        return 2
    args = parsed.namespace
    exit_code: int | None = None
    env = os.environ if environ is None else environ
    try:
        # Invalidate any previous output before parsing --exit-code or reading inputs,
        # so that no early failure can leave an earlier green artifact in place.
        _remove_stale_output(args.output)
        exit_code = _parse_exit_code(args.exit_code)
        raw_payload = args.payload.read_bytes()
        payload = decode_strict_json_bytes(raw_payload)
        native_verification = _load_native_verification(
            env,
            source_sha=args.source_sha,
            tree_sha=args.tree_sha,
            playwright_exit_code=exit_code,
        )
        artifact = build_artifact(
            payload,
            source_sha=args.source_sha,
            tree_sha=args.tree_sha,
            command=args.command,
            version=args.version,
            started_at=args.started_at,
            ended_at=args.ended_at,
            exit_code=exit_code,
            environment={
                "project": args.project,
                "workers": args.workers,
                "retries": args.retries,
            },
            native_verification=native_verification,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(artifact, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    except (OSError, ValueError, RecursionError) as exc:
        # ValueError covers undecodable bytes, malformed JSON, invalid exit code and
        # unencodable text.
        print(
            f"Playwright JSON payload is missing or malformed: {exc}",
            file=sys.stderr,
        )
        return _failure_exit_code(exit_code if exit_code is not None else 1)
    validation_errors = validate_raw_artifact(
        artifact,
        "playwright",
        require_success=True,
    )
    if validation_errors:
        return _failure_exit_code(exit_code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
