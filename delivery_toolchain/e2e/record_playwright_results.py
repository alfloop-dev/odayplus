#!/usr/bin/env python3
"""Wrap a Playwright JSON report with immutable runner/source metadata."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.product_e2e_receipt import (
    RAW_PLAYWRIGHT_PATH,
    SCHEMA_VERSION,
    canonical_json_bytes,
    parse_playwright_payload,
    seal_normalized,
    sha256_bytes,
    validate_raw_artifact,
)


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
    return seal_normalized(artifact, "normalized_artifact_sha256")


def _failure_exit_code(exit_code: int) -> int:
    return exit_code if 1 <= exit_code <= 255 else 1


def _remove_stale_output(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)


def _reject_json_constant(name: str) -> object:
    raise ValueError(f"non-standard JSON constant {name}")


def _parse_finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError(f"JSON number {literal[:40]} is outside the finite range")
    return value


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # json keeps only the last value of a repeated key, which would silently drop
    # evidence such as an earlier non-empty "errors" list.
    decoded: dict[str, object] = {}
    for key, value in pairs:
        if key in decoded:
            raise ValueError(f"duplicate JSON key {key!r}")
        decoded[key] = value
    return decoded


def _decode_payload(raw: bytes) -> object:
    """Decode the raw report, refusing anything the artifact could not retain."""
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
        parse_float=_parse_finite_float,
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
    parser.add_argument("--exit-code", required=True, type=int)
    parser.add_argument("--project", default="chromium")
    parser.add_argument("--workers", default="1")
    parser.add_argument("--retries", default="0")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        try:
            raw_payload = args.payload.read_bytes()
        finally:
            # Invalidate the previous run before interpreting this one, so that no
            # later failure can leave an earlier green artifact in place.
            _remove_stale_output(args.output)
        payload = _decode_payload(raw_payload)
        artifact = build_artifact(
            payload,
            source_sha=args.source_sha,
            tree_sha=args.tree_sha,
            command=args.command,
            version=args.version,
            started_at=args.started_at,
            ended_at=args.ended_at,
            exit_code=args.exit_code,
            environment={
                "project": args.project,
                "workers": args.workers,
                "retries": args.retries,
            },
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(artifact, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    except (OSError, ValueError, RecursionError) as exc:
        # ValueError covers undecodable bytes, malformed JSON and unencodable text.
        print(
            f"Playwright JSON payload is missing or malformed: {exc}",
            file=sys.stderr,
        )
        return _failure_exit_code(args.exit_code)
    validation_errors = validate_raw_artifact(
        artifact,
        "playwright",
        require_success=True,
    )
    if validation_errors:
        return _failure_exit_code(args.exit_code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
