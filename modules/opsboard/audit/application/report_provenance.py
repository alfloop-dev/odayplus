"""Shared fail-closed report data provenance classifier.

An observed classification (``live_observed`` / ``external_observed``) is only
ever taken from provenance the server verified (``recorded_provenance``).
Snapshot ids and request-body words can be typed by any caller, so one that
merely looks observed proves nothing: it only selects the reason code. A
simulated id prefix is honoured because it can only lower the claim, and it is
never overridden by an observed record. Model execution mode (e.g. poc,
production_oss, model_stage) never establishes data provenance.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_BUSINESS_VALUES = frozenset({"SIMULATED", "live_observed", "unknown"})
_EXTERNAL_VALUES = frozenset({"external_observed", "unknown"})

_SIMULATED_PREFIXES = ("sim-", "simulated:")
# Unverified claims: they select the reason code, never an observed value.
_EXTERNAL_CLAIM_PREFIXES = ("emgi:", "external-observed:", "external_observed:")
_LIVE_CLAIM_PREFIXES = ("live-observed:", "live_observed:")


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
    unverified_observed_claim: bool = False,
    unrecorded_reason_code: str = "SOURCE_DATA_PROVENANCE_NOT_RECORDED",
) -> dict[str, Any]:
    """Classify business and external data provenance; observed needs a verified record.

    ``unverified_observed_claim`` says the caller itself called the business data
    real. It never changes the classification, only the reason given for it.
    """
    cleaned_ids = _clean_ids(source_snapshot_ids)
    record = recorded_provenance if isinstance(recorded_provenance, Mapping) else {}
    raw_business = record.get("businessData", record.get("business_data"))
    raw_external = record.get("externalData", record.get("external_data"))
    recorded_business = raw_business if isinstance(raw_business, str) and raw_business in _BUSINESS_VALUES else None
    recorded_external = raw_external if isinstance(raw_external, str) and raw_external in _EXTERNAL_VALUES else None

    candidates = _clean_ids([*cleaned_ids, dataset_snapshot_id or ""])
    external_claims = [item for item in candidates if _has_prefix(item, _EXTERNAL_CLAIM_PREFIXES)]
    business_ids = [item for item in candidates if item not in external_claims]
    simulated = [item for item in business_ids if _has_prefix(item, _SIMULATED_PREFIXES)]
    live_claims = [item for item in business_ids if _has_prefix(item, _LIVE_CLAIM_PREFIXES)]
    declared_simulated = bool(simulated) and len(simulated) == len(business_ids)

    # A record cannot call data observed while its own ids say it is simulated.
    contradicted = recorded_business == "live_observed" and bool(simulated)
    if contradicted:
        recorded_business = "unknown"

    business_data = recorded_business or ("SIMULATED" if declared_simulated else "unknown")
    external_data = recorded_external or "unknown"

    if recorded_business is not None or recorded_external is not None:
        classification_basis = "recorded_metadata"
    elif declared_simulated:
        classification_basis = "declared_simulated_namespace"
    else:
        classification_basis = "unrecorded"

    reason_code: str | None = None
    if business_data == "unknown":
        if contradicted:
            reason_code = "SOURCE_DATA_PROVENANCE_AMBIGUOUS"
        elif recorded_business is not None:
            reason_code = unrecorded_reason_code
        elif simulated:
            reason_code = "SOURCE_DATA_PROVENANCE_AMBIGUOUS"
        elif unverified_observed_claim or live_claims or (external_claims and recorded_external is None):
            reason_code = "SOURCE_DATA_PROVENANCE_CLAIM_UNVERIFIED"
        else:
            reason_code = unrecorded_reason_code
    elif external_data == "unknown":
        reason_code = (
            "SOURCE_DATA_PROVENANCE_CLAIM_UNVERIFIED"
            if unverified_observed_claim or (external_claims and recorded_external is None)
            else f"{unrecorded_reason_code}_PARTIAL"
        )

    return {
        "businessData": business_data,
        "externalData": external_data,
        "classificationBasis": classification_basis,
        "reasonCode": reason_code,
        "sourceSnapshotIds": cleaned_ids,
    }


__all__ = ["classify_report_provenance"]
