"""Generate a release-bound receipt from the persisted model-ready inventory.

The receipt states what was read. A capability whose rows were never queried is
recorded with its reason and null counts, and the origin of the rows stays
UNKNOWN: neither a count nor the absence of seeding proves that labels are real.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
from collections.abc import Sequence
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from models.model_ready.contracts import (
    MODEL_SPECS,
    ModelSpec,
    require_production_database_url,
)
from models.model_ready.storage import (
    ModelReadyInventory,
    ModelReadySource,
    PostgresModelReadySource,
)
from models.shared_ml.model_ready_receipt import (
    PRODUCTION_CAPABILITIES,
    RECEIPT_KIND,
    RECEIPT_PATH,
    RECEIPT_SCHEMA_VERSION,
    ROW_SCOPE,
    compute_receipt_sha256,
    validate_model_ready_receipt,
)


def _capability_evidence(spec: ModelSpec, inventory: ModelReadyInventory) -> dict[str, Any]:
    status = inventory.measurement_status
    queried = status != "NOT_QUERIED"
    # PARTIAL describes missing facts, not permission to discard known ones.
    source_count = inventory.source_snapshot_count if queried else None
    return {
        "relation": inventory.relation,
        "view_version": inventory.contract_version,
        "expected_view_version": spec.expected_view_version,
        "installer_sha256": inventory.installer_sha256,
        "measurement_status": status,
        "blocked_reason": inventory.blocked_reason,
        "observed_count": inventory.labeled_row_count if queried else None,
        "eligible_count": inventory.eligible_row_count if queried else None,
        "total_row_count": inventory.total_row_count,
        "ineligible_row_count": inventory.ineligible_row_count,
        "unknown_eligibility_row_count": inventory.unknown_eligibility_row_count,
        "eligible_unlabeled_row_count": inventory.eligible_unlabeled_row_count,
        "quality_measured_row_count": inventory.quality_measured_row_count,
        "source_snapshot_count": source_count,
        "source_snapshot_sha256": inventory.source_snapshot_sha256,
        "temporal_min": inventory.temporal_min,
        "temporal_max": inventory.temporal_max,
    }


def build_receipt(
    source: ModelReadySource,
    *,
    inventory_version: str,
    observed_at: datetime | None = None,
    simulated: bool = False,
) -> dict[str, Any]:
    """Observe all production capabilities and construct an integrity envelope.

    ``simulated`` can only lower what the receipt claims; there is no counterpart
    that declares rows real.
    """
    if not inventory_version.strip():
        raise ValueError("inventory_version is required")
    if observed_at is not None and observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")

    capabilities: dict[str, dict[str, Any]] = {}
    snapshot = (
        source.receipt_snapshot()
        if isinstance(source, PostgresModelReadySource)
        else nullcontext(None)
    )
    with snapshot as bound:
        if bound is not None and observed_at not in (None, bound.observed_at):
            raise ValueError("observed_at cannot replace the database's own observation time")
        for service in PRODUCTION_CAPABILITIES:
            spec = MODEL_SPECS[service]
            inventory = source.inventory(spec)
            if not inventory.contract_registry_exists:
                raise RuntimeError(
                    f"{service}: persisted model_ready.view_contracts is unavailable"
                )
            if not inventory.contract_version:
                raise RuntimeError(f"{service}: persisted view version is unavailable")
            capabilities[service] = _capability_evidence(spec, inventory)

    observation = bound.observed_at if bound else observed_at or datetime.now(UTC)
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "kind": RECEIPT_KIND,
        "inventory_version": inventory_version.strip(),
        "observed_at": observation.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "observation": {
            "clock": "DATABASE" if bound else "CALLER",
            "isolation": bound.isolation if bound else None,
            "snapshot": bound.snapshot if bound else None,
        },
        "source_origin": "SIMULATED" if simulated else "UNKNOWN",
        "row_scope": ROW_SCOPE,
        # This generator inserted nothing. It says nothing about the rows' origin.
        "auto_seeded": False,
        "capabilities": capabilities,
    }
    receipt["integrity"] = {"content_sha256": compute_receipt_sha256(receipt)}
    return validate_model_ready_receipt(receipt)


def write_receipt(receipt: dict[str, Any], path: Path) -> None:
    """Publish complete canonical JSON atomically, without replacing any receipt.

    Readers of the final path see either no receipt or a fully written one.
    The same-directory hard link is an atomic, no-clobber publication (unlike
    rename/replace), and shares the private file's inode: that file is therefore
    created like any other output, so the caller's umask decides who may read it.
    Its name does not contain the receipt's, which may use the full NAME_MAX.
    A failed writer removes only the private file it created itself.
    """
    encoded = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if path.exists():
        # Nothing to publish, so a read-only checkout needs no private file either.
        _require_same_receipt(path, encoded)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".receipt-{secrets.token_hex(16)}.tmp")
    # "x" is O_CREAT | O_EXCL with mode 0666: never another writer's file or link.
    stream = temporary.open("x", encoding="utf-8")
    try:
        with stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            _require_same_receipt(path, encoded)
    finally:
        temporary.unlink(missing_ok=True)


def _require_same_receipt(path: Path, encoded: str) -> None:
    if path.read_text(encoding="utf-8") != encoded:
        raise FileExistsError(
            f"{path} already contains a different immutable inventory receipt"
        ) from None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("generate",))
    parser.add_argument("--inventory-version", required=True)
    parser.add_argument("--output", type=Path, default=RECEIPT_PATH)
    parser.add_argument(
        "--simulated",
        action="store_true",
        help="record that the database holds simulated rows (default: origin UNKNOWN)",
    )
    args = parser.parse_args(argv)

    database_url = os.getenv("ODAY_DATABASE_URL", "").strip()
    require_production_database_url(database_url)
    source = PostgresModelReadySource.from_database_url(database_url)
    with closing(source.client):
        receipt = build_receipt(
            source, inventory_version=args.inventory_version, simulated=args.simulated
        )
    write_receipt(receipt, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
