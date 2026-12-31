"""Load and verify the release-bound PG16 model-ready inventory receipt.

Version 1 is historical evidence: it keeps its original contract and is never
rewritten or completed. Version 2 also states what was installed, when and in
which database snapshot it was read, which source snapshots were cited, and
whether each count is a measurement. The integrity hash shows that a receipt was
not edited; it proves neither who made it nor that its rows are real, so version
2 has no value that claims a verified origin.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from shared.integrity import compute_content_sha256

HISTORICAL_SCHEMA_VERSION = 1
RECEIPT_SCHEMA_VERSION = 2
RECEIPT_KIND = "pg16-model-ready-inventory-receipt"
RECEIPT_PATH = Path(__file__).with_name("model_ready_inventory_receipt.json")

_ISO_UTC = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$"
)
_CAPABILITY_COUNT_FIELDS = ("observed_count", "eligible_count")
_CAPABILITY_TEXT_FIELDS = ("relation", "view_version")

PRODUCTION_CAPABILITIES = ("forecastops", "avm", "sitescore", "heatzone")
SOURCE_ORIGINS = ("UNKNOWN", "SIMULATED")
# The receipt counts every row of a view version. A training run reads a
# half-open, row-limited part of it, which this receipt does not describe.
ROW_SCOPE = "ENTIRE_VIEW_VERSION"
QUALITY_UNMEASURED = "MODEL_READY_QUALITY_UNMEASURED"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PG_SNAPSHOT = re.compile(r"^\d+:\d+:(?:\d+(?:,\d+)*)?$")
_V2_FIELDS = frozenset({
    "schema_version", "kind", "inventory_version", "observed_at", "observation",
    "source_origin", "row_scope", "auto_seeded", "capabilities", "integrity",
})
_V2_MEASURED_FIELDS = (
    "total_row_count", "ineligible_row_count", "unknown_eligibility_row_count",
    "eligible_unlabeled_row_count", "quality_measured_row_count", "source_snapshot_count",
)
_V2_CAPABILITY_ONLY_FIELDS = frozenset({
    *_V2_MEASURED_FIELDS, "expected_view_version", "installer_sha256", "measurement_status",
    "blocked_reason", "source_snapshot_sha256", "temporal_min", "temporal_max",
})
_V2_CAPABILITY_FIELDS = _V2_CAPABILITY_ONLY_FIELDS.union(
    _CAPABILITY_COUNT_FIELDS, _CAPABILITY_TEXT_FIELDS
)
_UNBOUND_OBSERVATION = {"clock": "CALLER", "isolation": None, "snapshot": None}


class ModelReadyReceiptError(RuntimeError):
    """Raised when the model-ready inventory receipt cannot be trusted."""


def compute_receipt_sha256(body: dict[str, Any]) -> str:
    """Return the canonical content hash, excluding the integrity envelope."""
    return compute_content_sha256(body)


def _instant(value: object, label: str) -> datetime:
    """Parse a date (its UTC midnight) or a timestamp that states its offset."""
    if isinstance(value, str):
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return datetime.combine(date.fromisoformat(value), time.min, UTC)
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise ModelReadyReceiptError(f"receipt {label} is not a usable date or time: {value!r}")


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ModelReadyReceiptError(f"receipt {message}")


def _validate_v2_capability(service: str, item: dict[str, Any], observed_at: datetime) -> None:
    where = f"capability {service!r}"
    _require(set(item) == _V2_CAPABILITY_FIELDS, f"{where} has missing or unexpected fields")
    status = item["measurement_status"]
    expected = item["expected_view_version"]
    installer, reason = item["installer_sha256"], item["blocked_reason"]
    _require(isinstance(expected, str) and expected.strip(), f"{where} has no expected version")
    _require(installer is None or _is_digest(installer), f"{where} installer_sha256 is malformed")
    _require(
        reason is None or (isinstance(reason, str) and reason.strip()),
        f"{where} blocked_reason is malformed",
    )
    counts = {name: item[name] for name in (*_CAPABILITY_COUNT_FIELDS, *_V2_MEASURED_FIELDS)}
    source_digest = item["source_snapshot_sha256"]
    period = (item["temporal_min"], item["temporal_max"])

    if status == "NOT_QUERIED":
        _require(reason, f"{where} does not say why it was not queried")
        _require(
            all(value is None for value in (*counts.values(), source_digest, *period)),
            f"{where} states measurements although it was not queried",
        )
        return

    _require(status in ("PARTIAL", "COMPLETE"), f"{where} has unknown measurement_status {status!r}")
    _require(item["view_version"] == expected, f"{where} counted another view version")
    _require(
        all(value is None or _is_count(value) for value in counts.values()),
        f"{where} has a malformed count",
    )
    _require(
        source_digest is None or _is_digest(source_digest),
        f"{where} source_snapshot_sha256 is malformed",
    )
    if status == "PARTIAL":
        _require(
            installer is None or None in counts.values(),
            f"{where} is marked PARTIAL although nothing is missing",
        )
    else:
        _require(installer is not None, f"{where} has no installer_sha256")
        _require(None not in counts.values(), f"{where} is COMPLETE without every count")

    observed = counts["observed_count"]
    eligible = counts["eligible_count"]
    eligible_unlabeled = counts["eligible_unlabeled_row_count"]
    ineligible = counts["ineligible_row_count"]
    unknown_eligibility = counts["unknown_eligibility_row_count"]
    total = counts["total_row_count"]
    quality = counts["quality_measured_row_count"]
    source_count = counts["source_snapshot_count"]

    _require(observed <= eligible, f"{where} has counts that contradict each other")
    if eligible_unlabeled is not None:
        _require(
            observed + eligible_unlabeled == eligible,
            f"{where} has counts that contradict each other",
        )
    if total is not None:
        if ineligible is not None and unknown_eligibility is not None:
            _require(
                eligible + ineligible + unknown_eligibility == total,
                f"{where} has counts that contradict each other",
            )
        else:
            _require(
                eligible + (ineligible or 0) + (unknown_eligibility or 0) <= total,
                f"{where} has counts that contradict each other",
            )
    if quality is not None:
        _require(quality <= observed, f"{where} has counts that contradict each other")

    unmeasured_quality = observed > 0 and quality == 0
    _require(
        reason == (QUALITY_UNMEASURED if unmeasured_quality else None),
        f"{where} blocked_reason {reason!r} contradicts its counts",
    )
    _require(
        (source_count is None or (source_digest is not None) == (source_count > 0))
        and (observed > 0 or source_digest is None),
        f"{where} source snapshot digest contradicts its counts",
    )
    if not observed:
        _require(period == (None, None), f"{where} states a data period without rows")
        return
    if status == "COMPLETE":
        _require(
            period[0] is not None and period[1] is not None,
            f"{where} data period is incomplete",
        )
    first = _instant(period[0], f"{where} data period") if period[0] is not None else None
    last = _instant(period[1], f"{where} data period") if period[1] is not None else None
    if first is not None:
        _require(first <= observed_at, f"{where} data period starts after observed_at")
    if last is not None:
        _require(last <= observed_at, f"{where} data period ends after observed_at")
    if first is not None and last is not None:
        _require(first <= last, f"{where} data period is reversed")


def _validate_v2(payload: dict[str, Any], capabilities: dict[str, Any]) -> None:
    _require(set(payload) == _V2_FIELDS, "has missing or unexpected version 2 fields")
    _require(set(payload["integrity"]) == {"content_sha256"}, "integrity has unexpected fields")
    _require(
        payload["source_origin"] in SOURCE_ORIGINS,
        f"source_origin {payload['source_origin']!r} is not one of {SOURCE_ORIGINS}; "
        "no verified origin can be claimed here",
    )
    _require(payload["row_scope"] == ROW_SCOPE, f"row_scope must be {ROW_SCOPE}")
    observation = payload["observation"]
    _require(
        observation == _UNBOUND_OBSERVATION
        or (
            isinstance(observation, dict)
            and set(observation) == set(_UNBOUND_OBSERVATION)
            and observation["clock"] == "DATABASE"
            and observation["isolation"] == "repeatable read"
            and isinstance(observation["snapshot"], str)
            and _PG_SNAPSHOT.fullmatch(observation["snapshot"])
        ),
        "observation is neither one database snapshot nor marked as unbound",
    )
    observed_at = _instant(payload["observed_at"], "observed_at")
    for service in PRODUCTION_CAPABILITIES:
        _require(service in capabilities, f"has no capability entry for {service!r}")
    _require(set(capabilities) == set(PRODUCTION_CAPABILITIES), "has unexpected capabilities")
    for service, item in capabilities.items():
        _validate_v2_capability(service, item, observed_at)


def receipt_release_refusal(receipt: Mapping[str, Any], service: str) -> str | None:
    """Why this receipt cannot support an enabled ``service``; None if it does not refuse.

    None is never an approval. Version 1 predates these facts and is left to the
    contract it was released under. Every version 2 receipt is refused at present:
    nothing yet verifies where the rows came from.
    """
    if receipt["schema_version"] == HISTORICAL_SCHEMA_VERSION:
        return None
    item = receipt["capabilities"].get(service)
    if not isinstance(item, Mapping):
        return "MODEL_READY_CAPABILITY_MISSING"
    if item["measurement_status"] != "COMPLETE":
        return f"MODEL_READY_MEASUREMENT_{item['measurement_status']}"
    if receipt["observation"]["clock"] != "DATABASE":
        return "MODEL_READY_OBSERVATION_UNBOUND"
    if item["blocked_reason"]:
        return str(item["blocked_reason"])
    return f"MODEL_READY_SOURCE_{receipt['source_origin']}"


def load_model_ready_receipt(path: Path = RECEIPT_PATH) -> dict[str, Any]:
    """Load historical (v1) or current (v2) evidence. Neither enables a model."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ModelReadyReceiptError(
            f"model-ready inventory receipt is missing at {path}"
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelReadyReceiptError(
            f"model-ready inventory receipt at {path} is unreadable: {exc}"
        ) from exc
    return validate_model_ready_receipt(payload)


def validate_model_ready_receipt(payload: Any) -> dict[str, Any]:
    """Apply the one receipt contract, for the generator and the loader alike."""
    if not isinstance(payload, dict):
        raise ModelReadyReceiptError(
            "model-ready inventory receipt must be a JSON object"
        )
    version = payload.get("schema_version")
    if type(version) is not int or version not in (
        HISTORICAL_SCHEMA_VERSION,
        RECEIPT_SCHEMA_VERSION,
    ):
        raise ModelReadyReceiptError(
            f"unsupported receipt schema_version={payload.get('schema_version')!r}"
        )
    if payload.get("kind") != RECEIPT_KIND:
        raise ModelReadyReceiptError(f"unexpected receipt kind={payload.get('kind')!r}")

    inventory_version = payload.get("inventory_version")
    if not isinstance(inventory_version, str) or not inventory_version.strip():
        raise ModelReadyReceiptError("receipt inventory_version is missing")
    observed_at = payload.get("observed_at")
    if not isinstance(observed_at, str) or not _ISO_UTC.fullmatch(observed_at):
        raise ModelReadyReceiptError(
            f"receipt observed_at must be an ISO-8601 UTC timestamp, got {observed_at!r}"
        )
    if payload.get("auto_seeded") is not False:
        raise ModelReadyReceiptError(
            "receipt auto_seeded must be exactly false; synthetic seeding is forbidden"
        )

    capabilities = payload.get("capabilities")
    if not isinstance(capabilities, dict) or not capabilities:
        raise ModelReadyReceiptError("receipt capabilities must be a non-empty object")
    for service, capability in capabilities.items():
        if not isinstance(capability, dict):
            raise ModelReadyReceiptError(
                f"receipt capability {service!r} must be an object"
            )
        # Only version 2 can say "not queried"; it then holds nulls, never zeros.
        not_queried = (
            version == RECEIPT_SCHEMA_VERSION
            and capability.get("measurement_status") == "NOT_QUERIED"
        )
        for count_field in _CAPABILITY_COUNT_FIELDS:
            value = capability.get(count_field)
            if not_queried and value is None:
                continue
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
            ):
                raise ModelReadyReceiptError(
                    f"receipt capability {service!r} field {count_field} "
                    f"must be a non-negative integer, got {value!r}"
                )
        for text_field in _CAPABILITY_TEXT_FIELDS:
            value = capability.get(text_field)
            if not isinstance(value, str) or not value.strip():
                raise ModelReadyReceiptError(
                    f"receipt capability {service!r} field {text_field} is missing"
                )

    integrity = payload.get("integrity")
    declared = (
        integrity.get("content_sha256") if isinstance(integrity, dict) else None
    )
    actual = compute_receipt_sha256(payload)
    if declared != actual:
        raise ModelReadyReceiptError(
            "receipt integrity hash mismatch: the receipt was edited after generation "
            f"(declared={declared!r})"
        )
    if version == RECEIPT_SCHEMA_VERSION:
        _validate_v2(payload, capabilities)
    elif {"observation", "source_origin", "row_scope"}.intersection(payload) or any(
        _V2_CAPABILITY_ONLY_FIELDS.intersection(item) for item in capabilities.values()
    ):
        raise ModelReadyReceiptError("version 1 receipts cannot carry version 2 evidence")
    return payload


__all__ = [
    "HISTORICAL_SCHEMA_VERSION",
    "PRODUCTION_CAPABILITIES",
    "RECEIPT_KIND",
    "RECEIPT_PATH",
    "RECEIPT_SCHEMA_VERSION",
    "ROW_SCOPE",
    "ModelReadyReceiptError",
    "compute_receipt_sha256",
    "load_model_ready_receipt",
    "receipt_release_refusal",
    "validate_model_ready_receipt",
]
