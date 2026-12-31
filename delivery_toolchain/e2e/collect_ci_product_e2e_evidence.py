#!/usr/bin/env python3
"""Collect this checkout's generated E2E evidence without archiving old receipts.

The three canonical evidence files are tracked historical inputs as well as
runner outputs. A bootstrap failure must not upload those historical inputs as
this run's evidence. Preserve exact-source outputs byte for byte, including
failed results for diagnosis, and fail a successful runner's collection if its
packet is missing or invalid. Collection never grants live/release admission.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.product_e2e_receipt import (
    RAW_PLAYWRIGHT_PATH,
    RAW_PYTEST_PATH,
    RECEIPT_PATH,
    decode_strict_json_bytes,
    iso_now,
    sha256_bytes,
    source_identity,
    validate_aggregate_receipt,
    validate_raw_artifact,
    validate_receipt_packet,
)


def collect_evidence(root: Path, output: Path, *, expect_complete: bool = False) -> dict[str, Any]:
    if output.exists() and any(output.iterdir()):
        raise ValueError("Evidence output directory must be empty; refusing stale files")
    output.mkdir(parents=True, exist_ok=True)
    source = source_identity(root)
    files: list[dict[str, Any]] = []
    omitted: list[dict[str, str]] = []
    errors: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    diagnostics_omitted: list[dict[str, str]] = []
    for relative, runner in (
        (RAW_PLAYWRIGHT_PATH, "playwright"),
        (RAW_PYTEST_PATH, "pytest"),
        (RECEIPT_PATH, "receipt"),
    ):
        path = root / relative
        if not path.is_file() or path.is_symlink():
            omitted.append({"path": relative, "reason": "missing or non-regular output"})
            continue
        try:
            raw = path.read_bytes()
        except OSError as exc:  # the next run of this checkout deletes them first
            omitted.append({"path": relative, "reason": f"output cannot be read: {exc.strerror}"})
            continue
        try:
            payload = decode_strict_json_bytes(raw)
        except (ValueError, UnicodeError, RecursionError) as exc:
            reason = f"malformed JSON: {exc}"
            omitted.append({"path": relative, "reason": reason})
            errors.append(f"{relative}: {reason}")
            continue
        source_field = "tested_source" if runner == "receipt" else "source"
        if not isinstance(payload, dict) or payload.get(source_field) != source:
            omitted.append({"path": relative, "reason": "not this checkout's source/tree"})
            continue
        if runner == "receipt":
            validation_errors = validate_aggregate_receipt(payload, require_success=expect_complete)
        else:
            validation_errors = validate_raw_artifact(
                payload, runner, require_success=expect_complete
            )
        destination = output / path.name
        destination.write_bytes(raw)
        files.append(
            {
                "path": relative,
                "archive_path": path.name,
                "sha256": sha256_bytes(raw),
                "bytes": len(raw),
                "validation_errors": validation_errors,
            }
        )
        errors.extend(f"{path.name}: {error}" for error in validation_errors)
        if runner == "playwright" and not validation_errors:
            diagnostics, diagnostics_omitted = _copy_playwright_diagnostics(
                root, output, payload["payload"], source_hash=sha256_bytes(raw),
            )
    if expect_complete:
        errors.extend(
            f"{item['path']}: {item['reason']}"
            for item in omitted
            if not item["reason"].startswith("malformed JSON:")
        )
        # The archived copy, never the workspace again: another run may work there
        # after the copy was made, and only these files are what CI keeps. Each of them
        # names the source captured above, or it would have been omitted.
        if not omitted:
            errors.extend(
                validate_receipt_packet(root, require_completion=True, packet_dir=output)
            )
    manifest = {
        "kind": "odayplus.ci-product-e2e-evidence",
        "collected_at": iso_now(),
        "checkout_source": source,
        "expected_complete_passing_packet": expect_complete,
        "files": files,
        "omitted": omitted,
        "validation_errors": errors,
        "diagnostics": diagnostics,
        "diagnostics_omitted": diagnostics_omitted,
        "full_product_acceptance_claimed": False,
        "production_admission_claimed": False,
    }
    (output / "collection.json").write_text(
        # Escaped JSON also preserves lone surrogate diagnostics from invalid
        # input without failing UTF-8 encoding after truncating the manifest.
        json.dumps(manifest, ensure_ascii=True, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return manifest


def _copy_playwright_diagnostics(root: Path, output: Path, payload: Any, *, source_hash: str):
    """Copy only attachments named by this validated current-source run.

    No directory glob: an earlier visual/bootstrap run can leave unrelated
    files behind. Attachment paths must resolve inside the runner's fixed
    test-results directory; arbitrary files and symlinks are never exported.
    Diagnostic files are supplemental and cannot make an acceptance pass.
    """
    def attachments(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "attachments" and isinstance(child, list):
                    yield from (item for item in child if isinstance(item, dict) and isinstance(item.get("path"), str))
                elif isinstance(child, (dict, list)):
                    yield from attachments(child)
        elif isinstance(value, list):
            for child in value:
                yield from attachments(child)

    copied, omitted, seen = [], [], set()
    allowed = root.resolve() / "test-results"
    for attachment in attachments(payload):
        path = Path(attachment["path"])
        if not path.is_absolute():
            path = root / path
        if str(path) in seen:
            continue
        seen.add(str(path))
        try:
            resolved = path.resolve()
            if (not resolved.is_relative_to(allowed) or path.is_symlink()
                    or not path.is_file() or any(parent.is_symlink() for parent in path.parents)):
                omitted.append({"path": attachment["path"], "reason": "missing, symlink or outside test-results"})
                continue
            relative = resolved.relative_to(allowed)
            destination = output / "test-results" / relative
            raw = path.read_bytes()
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
        except (OSError, ValueError, RuntimeError) as exc:
            omitted.append({"path": attachment["path"], "reason": f"unreadable attachment path: {exc}"})
            continue
        copied.append({
            "path": str(Path("test-results") / relative),
            "archive_path": destination.relative_to(output).as_posix(),
            "name": attachment.get("name"), "content_type": attachment.get("contentType"),
            "sha256": sha256_bytes(raw), "bytes": len(raw),
            "referencing_artifact_sha256": source_hash, "diagnostic_only": True,
        })
    return copied, omitted


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--expect-complete", action="store_true")
    args = parser.parse_args()
    manifest = collect_evidence(ROOT, args.output, expect_complete=args.expect_complete)
    print(
        f"E2E evidence: {len(manifest['files'])} current-source files, "
        f"{len(manifest['omitted'])} omitted, "
        f"{len(manifest['validation_errors'])} validation errors"
    )
    return int(args.expect_complete and bool(manifest["validation_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
