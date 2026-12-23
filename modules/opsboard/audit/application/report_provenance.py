"""Shared fail-closed report data provenance classifier.

Model execution mode (e.g. poc, production_oss, model_stage) NEVER establishes
SIMULATED versus external_observed data provenance. Only explicit recorded
provenance metadata or canonical snapshot namespace prefixes are accepted.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_BUSINESS_VALUES = frozenset({"SIMULATED", "live_observed", "unknown"})
_EXTERNAL_VALUES = frozenset({"external_observed", "unknown"})

_EXTERNAL_PREFIXES = ("emgi:", "external-observed:", "external_observed:")
_SIMULATED_PREFIXES = ("sim-unified-", "simulated:")
_LIVE_OBSERVED_PREFIXES = ("live-observed:", "live_observed:")


def _clean_ids(source_snapshot_ids: Sequence[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in source_snapshot_ids:
        if isinstance(raw, str):
            item = raw.strip()
            if item and item not in seen:
                seen.add(item)
                result.append(item)
    return result


def _has_prefix(value: str, prefixes: tuple[str, ...]) -> bool:
    lowered = value.lower()
    return any(lowered.startswith(prefix) for prefix in prefixes)


def classify_report_provenance(
    *,
    source_snapshot_ids: Sequence[str],
    dataset_snapshot_id: str | None = None,
    recorded_provenance: Mapping[str, Any] | None = None,
    unrecorded_reason_code: str = "SOURCE_DATA_PROVENANCE_NOT_RECORDED",
) -> dict[str, Any]:
    """Classify business and external data provenance without inferring from model mode."""
    cleaned_ids = _clean_ids(source_snapshot_ids)

    if isinstance(recorded_provenance, Mapping):
        raw_business = recorded_provenance.get(
            "businessData", recorded_provenance.get("business_data")
        )
        raw_external = recorded_provenance.get(
            "externalData", recorded_provenance.get("external_data")
        )
        business = raw_business if isinstance(raw_business, str) and raw_business in _BUSINESS_VALUES else None
        external = raw_external if isinstance(raw_external, str) and raw_external in _EXTERNAL_VALUES else None
        if business is not None or external is not None:
            resolved_business = business or "unknown"
            # A record of one axis only does not hide the other axis' own
            # canonical snapshot namespace.
            resolved_external = external or (
                "external_observed"
                if any(_has_prefix(item, _EXTERNAL_PREFIXES) for item in cleaned_ids)
                else "unknown"
            )
            reason = unrecorded_reason_code if resolved_business == "unknown" else None
            return {
                "businessData": resolved_business,
                "externalData": resolved_external,
                "classificationBasis": "recorded_metadata",
                "reasonCode": reason,
                "sourceSnapshotIds": cleaned_ids,
            }

    candidates = list(cleaned_ids)
    if isinstance(dataset_snapshot_id, str) and dataset_snapshot_id.strip():
        ds_id = dataset_snapshot_id.strip()
        if ds_id not in candidates:
            candidates.append(ds_id)

    external_ids = [item for item in candidates if _has_prefix(item, _EXTERNAL_PREFIXES)]
    business_ids = [item for item in candidates if not _has_prefix(item, _EXTERNAL_PREFIXES)]

    external_data = "external_observed" if external_ids else "unknown"
    reason_code: str | None = None

    if business_ids:
        all_simulated = all(_has_prefix(item, _SIMULATED_PREFIXES) for item in business_ids)
        all_live = all(_has_prefix(item, _LIVE_OBSERVED_PREFIXES) for item in business_ids)
        any_simulated = any(_has_prefix(item, _SIMULATED_PREFIXES) for item in business_ids)
        any_live = any(_has_prefix(item, _LIVE_OBSERVED_PREFIXES) for item in business_ids)
        if all_simulated:
            business_data = "SIMULATED"
        elif all_live:
            business_data = "live_observed"
        elif any_simulated and any_live:
            business_data = "unknown"
            reason_code = "SOURCE_DATA_PROVENANCE_AMBIGUOUS"
        else:
            business_data = "unknown"
    else:
        business_data = "unknown"

    if business_data == "unknown" and external_data == "unknown":
        classification_basis = "unrecorded"
        if reason_code is None:
            reason_code = unrecorded_reason_code
    else:
        classification_basis = "canonical_snapshot_namespace"
        if reason_code is None and (business_data == "unknown" or external_data == "unknown"):
            reason_code = f"{unrecorded_reason_code}_PARTIAL"

    return {
        "businessData": business_data,
        "externalData": external_data,
        "classificationBasis": classification_basis,
        "reasonCode": reason_code,
        "sourceSnapshotIds": cleaned_ids,
    }


__all__ = ["classify_report_provenance"]
