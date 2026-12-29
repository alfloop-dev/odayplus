#!/usr/bin/env python3
"""Wrap a Playwright JSON report with immutable runner/source metadata."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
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
    sanitize_native_worker_errors,
    seal_normalized,
    sha256_bytes,
    validate_native_verification,
    validate_raw_artifact,
)

_EXIT_CODE_RE = re.compile(r"^[+-]?[0-9]+$")
_VALUE_OPTION_NAMES = frozenset(
    {
        "--payload",
        "--output",
        "--source-sha",
        "--tree-sha",
        "--command",
        "--version",
        "--started-at",
        "--ended-at",
        "--exit-code",
        "--project",
        "--workers",
        "--retries",
    }
)
_HELP_OPTION_NAMES = frozenset({"-h", "--help"})
_ALL_OPTION_NAMES = _VALUE_OPTION_NAMES | _HELP_OPTION_NAMES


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


def _is_value_option_assignment(token: str) -> bool:
    return any(token.startswith(f"{opt}=") for opt in _VALUE_OPTION_NAMES)


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Attach separated non-option values (e.g. ``-1e400``, ``--not-an-exit``) to ``--exit-code``."""
    normalized: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--":
            normalized.extend(argv[i:])
            break
        if token == "--exit-code" and i + 1 < len(argv):
            candidate = argv[i + 1]
            if candidate not in _VALUE_OPTION_NAMES and not _is_value_option_assignment(
                candidate
            ):
                normalized.append(f"--exit-code={candidate}")
                i += 2
                continue
        if token in _VALUE_OPTION_NAMES:
            normalized.append(token)
            if (
                i + 1 < len(argv)
                and argv[i + 1] not in _ALL_OPTION_NAMES
                and not _is_value_option_assignment(argv[i + 1])
            ):
                normalized.append(argv[i + 1])
                i += 2
            else:
                i += 1
            continue
        normalized.append(token)
        i += 1
    return normalized


def _extract_identified_output(argv: Sequence[str]) -> Path | None:
    """Return the unique explicitly passed ``--output`` path, or ``None`` if ambiguous."""
    outputs: list[str] = []
    ambiguous = False
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--":
            break
        if token == "--output":
            if i + 1 < len(argv) and argv[i + 1] and not argv[i + 1].startswith("-"):
                outputs.append(argv[i + 1])
                i += 2
            else:
                ambiguous = True
                i += 1
        elif token.startswith("--output="):
            value = token.split("=", 1)[1]
            if value:
                outputs.append(value)
            else:
                ambiguous = True
            i += 1
        elif token in _VALUE_OPTION_NAMES:
            if (
                token == "--exit-code"
                and i + 1 < len(argv)
                and argv[i + 1] == "--output"
                and outputs
                and (i + 2 >= len(argv) or argv[i + 2].startswith("-"))
            ):
                i += 2
            elif (
                i + 1 < len(argv)
                and argv[i + 1] != "--output"
                and not argv[i + 1].startswith("--output=")
                and argv[i + 1] not in _VALUE_OPTION_NAMES
                and not _is_value_option_assignment(argv[i + 1])
            ):
                i += 2
            else:
                i += 1
        else:
            i += 1
    if ambiguous or len(set(outputs)) != 1:
        return None
    return Path(outputs[0])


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

    def make_failure(
        reason: str,
        *,
        native_exit: int | None = None,
        worker_errors: list[dict[str, str]] | None = None,
    ) -> dict[str, object]:
        return {
            "run_id": raw_run_id or None,
            "source": expected_source,
            "native_exit_code": native_exit,
            "browser_returncode": playwright_exit_code,
            "worker_errors": worker_errors or [],
            "failure": " ".join(reason.split())[:300],
        }

    if not raw_run_id:
        return make_failure("ODP_E2E_RUN_ID is missing or empty")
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


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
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
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    return parser.parse_args(_normalize_argv(raw_argv))


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if code != 0:
            identified_output = _extract_identified_output(raw_argv)
            if identified_output is not None:
                _remove_stale_output(identified_output)
        return code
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
