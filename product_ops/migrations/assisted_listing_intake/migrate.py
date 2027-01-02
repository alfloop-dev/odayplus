"""Staging backfill, reconciliation, and rollback execution engine (ODP-INTAKE-MIGRATION-001).

Implements versioned mapping, partition backfill (by tenant, source, and month),
dry-run isolation, resume logic, shadow proof verification, and automated lineage validation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from modules.external_data.application.assisted_intake import content_fingerprint
from modules.listing.application.native_intake_assisted_entry_input import NativeAssistedEntryFields
from modules.listing.application.native_intake_retrieval_policy import canonical_sha256
from modules.listing.application.native_intake_url_identity import normalize_native_intake_url
from shared.infrastructure.persistence import assisted_listing_intake as intake_schema

logger = logging.getLogger("assisted-listing-intake-migration")

# Decided 2026-12-24 for display only; migration 000042 gives the same values to
# sources that were already registered. A source not listed here stays UNKNOWN.
SOURCE_FRESHNESS_POLICY_VERSION = "intake-source-freshness-20261224-v1"
SOURCE_FRESHNESS_MAX_AGE_SECONDS = {
    "SRC-591": 604_800,
    "SRC-RAKUYA": 604_800,
    "SRC-HOUSEFUN": 604_800,
    "SRC-BROKER": 1_209_600,
}

FINDING_TYPE_MAP = {
    "MISSING_EVIDENCE": "MISSING_EVIDENCE",
    "INVALID_SCOPE": "INVALID_SCOPE",
    "DUPLICATE_CANDIDATE": "DUPLICATE_CANDIDATE",
    "STATE_MAPPING_CONFLICT": "STATE_MAPPING_CONFLICT",
    "ORPHAN_REFERENCE": "ORPHAN_REFERENCE",
    "COUNT_MISMATCH": "COUNT_MISMATCH",
    "CHECKSUM_MISMATCH": "CHECKSUM_MISMATCH",
    "SHADOW_COMPARISON_PROOF": "SHADOW_COMPARISON_PROOF",
    "AMBIGUOUS_IDENTITY": "AMBIGUOUS_IDENTITY",
    "MISSING_PARSER_PROVENANCE": "MISSING_EVIDENCE",
    "MISSING_SNAPSHOT_PROVENANCE": "MISSING_EVIDENCE",
    "MISSING_TIMESTAMP_PARTITION": "INVALID_SCOPE",
    "MISSING_ADDRESS": "STATE_MAPPING_CONFLICT",
    "MISSING_REDIRECT_TARGET_PROPERTY": "ORPHAN_REFERENCE",
    "MISSING_INTAKE_LINEAGE": "ORPHAN_REFERENCE",
    "MISSING_SHADOW_PROOF": "COUNT_MISMATCH",
}

ALLOWED_CANDIDATE_STATUS_MAP: dict[str, str] = {
    "CANDIDATE": "NEW",
    "new": "NEW",
    "NEW": "NEW",
}
MATCH_OUTCOMES = {"NEW", "EXACT_DUPLICATE", "REVISION", "POSSIBLE_MATCH", "QUARANTINED"}
UNDECIDED_MATCH_OUTCOMES = {"POSSIBLE_MATCH", "QUARANTINED"}
WITHDRAWN_MATCH_STATUSES = {"REJECTED", "FAILED", "REVERSAL_PENDING", "REVERSED"}
# Relay and custody bookkeeping changes after creation without changing what the
# migration recorded. Every other column of these rows is original evidence.
MUTABLE_EVIDENCE_COLUMNS = {
    "audit": {"worm_object_uri", "worm_receipt_sha256", "retained_until", "legal_hold", "legal_hold_id"},
    "outbox": {"published_at", "publish_attempts", "last_error", "published_message_id", "available_at",
               "locked_by", "lock_expires_at", "retention_until"},
}
MAPPING_FINDING_KINDS = {
    "intake": "legacy_intake", "snapshot": "snapshot", "listing": "legacy_listing", "candidate": "legacy_candidate",
    "promotion": "legacy_candidate", "outbox": "legacy_candidate", "audit": "audit",
}
BINDING_KEYS = ("listing_id", "property_id", "intake_id", "promotion_decision_id", "audit_event_id", "outbox_event_id")
RECORD_NAMESPACES = {"intakes": "intake", "listings": "listing", "candidates": "candidate"}
DISPOSITIONS = {"mapped", "quarantined", "excluded"}
UNATTRIBUTED = "unattributed"
RECEIPT_VERSION = 2
# A receipt carrying any of these was written by this version and must carry all.
RECEIPT_FIELDS = ("receipt_version", "receipt_sha256", "dispositions", "intake_claims", "unmigrated_intake_claims",
                  "listing_claims", "candidate_bindings")
# What the earlier version said about an Intake it refused; it kept no target.
INTAKE_REFUSAL_MARKERS = {"valid_source_history_and_scope", "registered_source", "month_partition"}

SOURCE_KIND_MAP = {
    "legacy_listing": "legacy_listing",
    "legacy_candidate": "legacy_candidate",
    "snapshot": "snapshot",
    "identity": "identity",
    "audit": "audit",
    "job": "job",
    "scope": "scope",
    "schema": "schema",
    "parser_release": "schema",
    "legacy_intake": "snapshot",
    "shadow_proof": "snapshot",
}


MAPPING_VERSION = "legacy-tenant-keys-v2"
# Original producer namespaces and existing target primary keys. This is the
# mapping schema, not a source/actor registry or permission grant.
MAPPING_TARGETS = {
    "intake": ("operator.assisted_intakes", "intake.intakes", "intake_id"),
    "snapshot": ("operator.assisted_intakes", "intake.source_snapshots", "source_snapshot_id"),
    "parser_run": ("operator.assisted_intakes", "intake.parser_runs", "parser_run_id"),
    "transition": ("operator.assisted_intakes", "intake.intake_stage_transitions", "transition_id"),
    "correction": ("operator.assisted_intakes", "intake.human_corrections", "correction_id"),
    "match_case": ("operator.assisted_intakes", "identity.match_cases", "match_case_id"),
    "match_candidate": ("operator.assisted_intakes", "identity.match_candidates", "match_candidate_id"),
    "listing": ("listing.listings", "expansion.listings", "listing_id"),
    "property": ("listing.listings", "identity.properties", "property_id"),
    "revision": ("listing.listings", "expansion.listing_revisions", "listing_revision_id"),
    "observation": ("listing.listings", "expansion.listing_observations", "listing_observation_id"),
    "edge": ("listing.listings", "identity.source_identity_edges", "edge_id"),
    "redirect": ("listing.listings", "identity.property_redirects", "redirect_id"),
    "candidate": ("listing.candidates", "expansion.candidate_sites", "candidate_site_id"),
    "promotion": ("listing.candidates", "expansion.promotion_decisions", "promotion_decision_id"),
    "outbox": ("listing.candidates", "workflow.outbox_events", "outbox_event_id"),
    "audit": ("listing.candidates", "audit.audit_events", "audit_event_id"),
}


class MigrationEvidenceError(ValueError):
    """Recorded evidence that cannot be read; reported as a finding before the run stops."""

    def __init__(self, code: str, **detail: Any) -> None:
        super().__init__(code)
        self.detail = detail


def _strict_uuid(val: Any) -> str | None:
    """Validate a canonical UUID already persisted in SQL without fabricating a fallback."""
    if isinstance(val, uuid.UUID):
        return str(val)
    if not isinstance(val, str) or not val or val != val.strip():
        return None
    try:
        parsed = str(uuid.UUID(val))
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if val == parsed else None


def _raw_id_for_json(val: Any) -> Any:
    """Convert psycopg UUID values to canonical strings before JSON serialization."""
    return str(val) if isinstance(val, uuid.UUID) else val


def _valid_target_ids(*candidates: Any) -> list[str]:
    """Return deduplicated valid canonical UUID strings suitable for ``target_ids uuid[]``."""
    return list(dict.fromkeys(uid for val in candidates if (uid := _strict_uuid(val)) is not None))


def _decode_json_object(value: Any) -> dict[str, Any] | None:
    """Decode a JSON object stored as text (SQLite) or already decoded (PostgreSQL)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else None


def _recorded_state(value: Any, allowed: Any) -> bool:
    """Membership for recorded values that may be any JSON type, including unhashable ones."""
    return isinstance(value, str) and value in allowed


def _intake_url_sha256_candidates(urls: Iterable[Any]) -> list[str]:
    """Collect raw and normalized SHA-256 digests for an Intake's recorded URLs."""
    hashes: set[str] = set()
    for raw_url in urls:
        if not isinstance(raw_url, str) or not raw_url.strip():
            continue
        hashes.add(hashlib.sha256(raw_url.encode()).hexdigest())
        try:
            hashes.add(normalize_native_intake_url(raw_url).canonical_url_sha256)
        except ValueError:
            pass
    return sorted(hashes)


def _extract_intake_target(intake: dict[str, Any], tenant_id: str) -> dict[str, Any]:
    """Extract declared target evidence without treating suggestions as resolved bindings.

    Pure deterministic UUID computation only: never registers absent or excluded
    Listings inside the migrator's mapping manifest.
    """
    presentation = intake.get("operator_presentation")
    unreadable = False
    declared: dict[str, str] = {}
    for record in (intake, presentation if isinstance(presentation, dict) else {}):
        match = record.get("matchResult")
        values = [record.get("resolved_listing_id"), record.get("resolvedListingId")]
        if isinstance(match, dict):
            values.append(match.get("targetListingId"))
        elif match is not None:
            unreadable = True
        for value in values:
            if value is None or value == "":
                continue
            if not isinstance(value, str) or not value.strip():
                unreadable = True
                continue
            declared.setdefault(
                ensure_uuid(value, tenant_id=tenant_id, namespace="listing", preserve_uuid=False), value)
    match = intake.get("matchResult")
    outcome = match.get("outcome") if isinstance(match, dict) else None
    conflict = unreadable or len(declared) > 1
    target_uuid, target_id = next(iter(declared.items())) if len(declared) == 1 else (None, None)
    return {
        "declared_target_id": target_id,
        "declared_target_uuid": target_uuid,
        "declared_target_uuids": sorted(declared),
        "match_outcome": outcome,
        "target_conflict": conflict,
        "is_explicit_resolved": (
            target_uuid is not None
            and not conflict
            and intake.get("stage") == "READY"
            and (outcome is None or _recorded_state(outcome, MATCH_OUTCOMES - UNDECIDED_MATCH_OUTCOMES))
        ),
    }


def _intake_source_history(row: dict[str, Any], tenant_id: str) -> dict[str, Any]:
    """The one original attribution record, for migrated and quarantined Intakes alike."""
    target = _extract_intake_target(row, tenant_id)
    recorded = row.get("_recorded") or {}
    return {
        **{key: row.get(key) for key in (
            "id", "tenantId", "stage", "submittedAt", "submittedBy", "intakeMethod", "version",
            "sourcePolicyState", "originalUrl", "canonicalUrl", "sourceId",
        )},
        "sourceIdCandidates": recorded.get("sourceId") or [row.get("sourceId")],
        "urlSha256Candidates": _intake_url_sha256_candidates(
            value for key in ("canonicalUrl", "originalUrl") for value in recorded.get(key) or [row.get(key)]),
        "declaredTargetListingId": target["declared_target_id"],
        "declaredTargetListingUuid": target["declared_target_uuid"],
        "declaredTargetListingUuids": target["declared_target_uuids"],
        "matchOutcome": target["match_outcome"],
        "targetIsExplicitResolved": target["is_explicit_resolved"],
        "targetConflict": target["target_conflict"],
    }


def _attribution_claim(history: Any) -> dict[str, Any] | None:
    """What one original Intake says about its source, URL and Listing, without its identity.

    Transitions, findings and receipts are all read through this shape. An
    earlier version recorded no target, which is not the same as having none.
    """
    if not isinstance(history, dict):
        return None
    sources = history.get("sourceIdCandidates") or [history.get("sourceId")]
    targets = history.get("declaredTargetListingUuids") or []
    urls = history.get("urlSha256Candidates")
    urls = _intake_url_sha256_candidates((history.get("canonicalUrl"), history.get("originalUrl"))) if urls is None else urls
    if not all(isinstance(value, list) for value in (sources, targets, urls)):
        return None
    canonical, outcome = history.get("canonicalUrl"), history.get("matchOutcome")
    return {
        "sources": [value if isinstance(value, str) else None for value in sources],
        "url_sha256": sorted({value for value in urls if isinstance(value, str)}),
        "canonical_url_sha256": (hashlib.sha256(canonical.encode()).hexdigest()
                                 if isinstance(canonical, str) and canonical else None),
        "targets": sorted({target for target in targets if _strict_uuid(target)}),
        "explicit_target": (_strict_uuid(history.get("declaredTargetListingUuid"))
                            if history.get("targetIsExplicitResolved") is True else None),
        "target_conflict": bool(history.get("targetConflict")),
        "target_recorded": "declaredTargetListingUuids" in history,
        "match_outcome": outcome if isinstance(outcome, str) else None,
        **{name: history[key] if isinstance(history.get(key), str) else None for name, key in (
            ("stage", "stage"), ("source_policy_state", "sourcePolicyState"), ("submitted_at", "submittedAt"))},
    }


CLAIM_FIELDS = frozenset(_attribution_claim({}) or {})
TARGET_CLAIM_FIELDS = ("targets", "explicit_target", "target_conflict", "target_recorded", "match_outcome")


def _instant(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return value.astimezone(UTC) if isinstance(value, datetime) and value.tzinfo is not None else None


def _claim_differences(original: dict[str, Any], submitted: dict[str, Any]) -> list[str]:
    """Which attribution facts of a resubmission are not the recorded original's."""
    fields = [("source", "sources"), ("url", "url_sha256"), ("url", "canonical_url_sha256")]
    if original["target_recorded"] and submitted["target_recorded"]:
        fields += [("target", "targets"), ("target", "explicit_target"), ("match_outcome", "match_outcome")]
    different = [name for name, field in fields if original[field] != submitted[field]]
    if _instant(original["submitted_at"]) != _instant(submitted["submitted_at"]):
        different.append("submitted_at")
    return list(dict.fromkeys(different))


def _match_result_readable(value: Any) -> bool:
    """Whether a recorded match result can be persisted as typed evidence at all."""
    def confidence(item: Any) -> bool:
        if item is None or item == "":
            return True
        try:
            return not isinstance(item, bool) and 0 <= float(item) <= 1
        except (TypeError, ValueError):
            return False

    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    candidates = value.get("candidates") or value.get("match_candidates") or []
    target = value.get("targetListingId")
    return (
        (value.get("outcome") is None or _recorded_state(value["outcome"], MATCH_OUTCOMES))
        and (target is None or target == "" or (isinstance(target, str) and bool(target.strip())))
        and confidence(value.get("confidence"))
        and isinstance(candidates, list)
        and all(
            isinstance(item, dict) and confidence(item.get("confidence"))
            and (item.get("listing_id") is None or isinstance(item["listing_id"], str))
            for item in candidates
        )
    )


def _candidate_audit_sha256(audit_id: str | None, candidate_id: str) -> str:
    return hashlib.sha256(f"{audit_id}:{candidate_id}".encode()).hexdigest()


def _evidence_sha256(namespace: str, row: dict[str, Any]) -> str:
    """Digest of what the migration itself recorded, without relay or custody columns."""
    return _mapping_row_sha256(
        {key: value for key, value in row.items() if key not in MUTABLE_EVIDENCE_COLUMNS[namespace]})


def _record_key(tenant_id: str, kind: str, record: Any, record_id: Any, *, foreign: bool = False) -> str:
    """Stable ledger key of one source record; never stores another tenant's identifiers."""
    if isinstance(record_id, str) and record_id.strip():
        key = ensure_uuid(record_id, tenant_id=tenant_id, namespace=RECORD_NAMESPACES[kind], preserve_uuid=False)
    else:
        text = json.dumps(record, sort_keys=True, default=repr) if isinstance(record, dict) else repr(record)
        key = "unidentified:" + hashlib.sha256(text.encode()).hexdigest()
    return f"foreign:{key}" if foreign else str(key)


def _disposition_counts(kind: str, ledger: dict[str, list[str]]) -> dict[str, Any]:
    """Every persisted denominator is this sum over the individual dispositions."""
    outcomes = [outcome for entry in ledger.values() for outcome in entry]
    # Sorted: jsonb does not keep the ledger's insertion order.
    mapped = sorted(key for key, entry in ledger.items() if "mapped" in entry and _strict_uuid(key))
    return {
        f"{kind}_received": len(outcomes),
        f"{kind}_mapped_records": outcomes.count("mapped"),
        f"{kind}_quarantined": outcomes.count("quarantined"),
        f"{kind}_excluded": outcomes.count("excluded"),
        kind: len(mapped),
        f"{kind}_sha256": calculate_checksum(mapped),
        f"{kind[:-1]}_ids": mapped,
    }


def _receipt_sha256(receipt: dict[str, Any]) -> str:
    return canonical_sha256({key: value for key, value in receipt.items() if key != "receipt_sha256"})


def _receipt_fault(receipt: dict[str, Any]) -> str | None:
    """Why a receipt's own ledger and claims cannot be used, before anything reads them."""
    def typed(value: Any, item: Any) -> bool:
        return isinstance(value, dict) and all(isinstance(key, str) and item(entry) for key, entry in value.items())

    def texts(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    if not any(field in receipt for field in RECEIPT_FIELDS):  # Counts and mapped IDs only.
        for kind in RECORD_NAMESPACES:
            ids = receipt.get(f"{kind[:-1]}_ids", None if kind == "intakes" else [])
            if ids is not None and not (texts(ids) and all(_strict_uuid(value) for value in ids)):
                return f"{kind[:-1]}_ids"
            for name in (kind, *(f"{kind}_{part}" for part in ("received", "quarantined", "excluded", "mapped_records"))):
                if name in receipt and (type(receipt[name]) is not int or receipt[name] < 0):
                    return name
        return None
    for field in RECEIPT_FIELDS:
        if receipt.get(field) is None:
            return field
    if receipt["receipt_version"] != RECEIPT_VERSION:
        return "receipt_version"
    ledger = receipt["dispositions"]
    if not isinstance(ledger, dict) or set(ledger) != set(RECORD_NAMESPACES):
        return "dispositions"
    for kind, entries in ledger.items():
        if not typed(entries, lambda entry: texts(entry) and bool(entry) and set(entry) <= DISPOSITIONS):
            return f"dispositions.{kind}"
        if any(receipt.get(name) != value for name, value in _disposition_counts(kind, entries).items()):
            return f"{kind}_counts"
    for field in ("intake_claims", "unmigrated_intake_claims"):
        if not typed(receipt[field], lambda claim: isinstance(claim, dict) and set(claim) == CLAIM_FIELDS):
            return field
    for field in ("listing_claims", "candidate_bindings"):
        if not typed(receipt[field], lambda claim: isinstance(claim, dict) and texts(claim.get("months"))):
            return field
    if any(not _strict_uuid(binding.get(key)) for binding in receipt["candidate_bindings"].values() for key in BINDING_KEYS):
        return "candidate_bindings"
    return None if receipt["receipt_sha256"] == _receipt_sha256(receipt) else "receipt_sha256"


def _merge_dispositions(previous: dict[str, list[str]], current: dict[str, list[str]]) -> dict[str, list[str]]:
    """Replace only what this run judged again; a partial resume never shrinks the total."""
    merged = {key: list(entry) for key, entry in previous.items()}
    unnamed = merged.get(UNATTRIBUTED, [])
    added = [outcome for key, outcomes in current.items() if key not in merged for outcome in outcomes]
    if unnamed and sorted(unnamed) == sorted(added) and merged.keys() - {UNATTRIBUTED} <= current.keys():
        # The same complete batch again: it now names what the old totals could not.
        del merged[UNATTRIBUTED]
    for key, outcomes in current.items():
        kept = merged.get(key, [])[len(outcomes):]
        if "mapped" not in outcomes:  # One target cannot stay mapped through its repeated rows.
            kept = ["quarantined" if outcome == "mapped" else outcome for outcome in kept]
        merged[key] = [*outcomes, *kept]
    return merged


def ensure_uuid(val: Any, default: str | None = None, *, tenant_id: str | None = None,
                namespace: str | None = None, preserve_uuid: bool = True) -> str | None:
    """Ensure a string or object is returned as a valid UUID string."""
    if not val:
        return default
    if (tenant_id is None) != (namespace is None):
        raise ValueError("MIGRATION_MAPPING_CONTEXT_REQUIRED")
    if tenant_id is not None and (not isinstance(val, str) or not val.strip() or not namespace):
        raise ValueError("MIGRATION_RECORDED_KEY_REQUIRED")
    tenant = uuid.UUID(tenant_id) if tenant_id is not None else None
    try:
        if preserve_uuid:
            return str(uuid.UUID(str(val)))
        raise ValueError
    except ValueError:
        if tenant_id is not None:
            return str(uuid.uuid5(tenant, json.dumps([MAPPING_VERSION, namespace, val],
                ensure_ascii=False, separators=(",", ":"))))
        try:
            return str(uuid.uuid5(uuid.NAMESPACE_DNS, str(val)))
        except Exception:
            return default


def _mapping_row_sha256(row: dict[str, Any]) -> str:
    """One typed row representation for capture and rollback observations.

    Connection TimeZone is not a persisted row change. Original JSON/text
    evidence remains exact; only real driver date/UUID/numeric types encode.
    """
    def value(item):
        if isinstance(item, datetime):
            if item.tzinfo is None:
                raise ValueError("MIGRATION_ROW_TIMEZONE_REQUIRED")
            return {"$timestamp": item.astimezone(UTC).isoformat()}
        if isinstance(item, date):
            return {"$date": item.isoformat()}
        if isinstance(item, uuid.UUID):
            return str(item)
        if isinstance(item, Decimal):
            return {"$decimal": str(item.normalize())}
        if isinstance(item, (bytes, memoryview)):
            return {"$bytes_sha256": hashlib.sha256(bytes(item)).hexdigest(), "length": len(item)}
        if isinstance(item, dict):
            return {key: value(data) for key, data in item.items()}
        if isinstance(item, (list, tuple)):
            return [value(data) for data in item]
        return item
    return canonical_sha256(value(row))


def get_val(obj: Any, key: str, default: Any = None) -> Any:
    """Safely get a value from a dictionary or an object attribute."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _legacy_resource_scope(
    partition_tenant: str, *records: Any,
) -> tuple[str | None, bool, dict[str, str]]:
    """Resolve recorded Listing/draft scope before using its related facts.

    The original DTOs may omit tenant (or carry their empty default); the
    validated import partition supplies that context. An explicit declaration
    cannot be overridden by the selector or a different nested owner. Unlike
    that legacy DTO context, a source is a recorded fact, never a default feed.
    A Candidate without source may subsequently read its actual Listing owner.
    """
    tenants: set[str] = set()
    sources: set[str] = set()
    errors: dict[str, str] = {}
    for record in records:
        for name in ("tenant_id", "tenantId"):
            value = get_val(record, name)
            if value is None or value == "":
                continue
            try:
                tenants.add(str(uuid.UUID(value)))
            except (ValueError, TypeError, AttributeError):
                errors["tenantId"] = "INVALID_SCOPE"
        for name in ("source_id", "sourceId", "listing_source"):
            value = get_val(record, name)
            if value is None or value == "":
                continue
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                errors["sourceId"] = "MISSING_EVIDENCE"
            else:
                sources.add(value)
    if len(tenants) > 1:
        errors["tenantId"] = "INVALID_SCOPE"
    # Do not retain unrelated source/address history as this tenant's findings.
    foreign = "tenantId" not in errors and len(tenants) == 1 and partition_tenant not in tenants
    if foreign:
        return None, True, {}
    if len(sources) > 1:
        errors["sourceId"] = "STATE_MAPPING_CONFLICT"
    return next(iter(sources)) if len(sources) == 1 else None, False, errors


def _source_partition_excluded(
    selector: str | None, recorded_source: str | None, errors: dict[str, str],
) -> bool:
    """Exclude known other-source history only after its scope is trusted.

    Domain/history defects do not belong in a different source's findings.
    Conflicting source, tenant or parent Listing identity cannot establish
    that exclusion. Both original Intake and resource normalization use this
    rule; excluded resources never contribute to the business pre-pass.
    """
    return bool(selector and recorded_source is not None and recorded_source != selector
                and "sourceId" not in errors and "listingId" not in errors
                and "INVALID_SCOPE" not in errors.values())


def calculate_checksum(ids: Iterable[str]) -> str:
    """Compute deterministic SHA-256 checksum for a collection of string IDs."""
    sorted_ids = sorted(str(x) for x in ids if str(x).strip())
    content = ",".join(sorted_ids)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _historical_time(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _partition_month(value: Any) -> str | None:
    """Use the recorded instant's UTC month in backfill, verify and inventory.

    timestamptz preserves the instant, not the input's offset. Literal slicing
    made the same receipt change partitions with the database session timezone.
    UTC is the explicit shared selector basis; this does not rewrite source
    timestamps/history or repair pre-existing partition proofs. Missing/naive
    history cannot establish a partition and must not acquire a default zone.
    """
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(UTC).strftime("%Y-%m")


def _artifact_uri(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uri = urlsplit(value)
        return uri.scheme in {"gs", "odp-artifact", "https"} and bool(uri.netloc and uri.path)
    except ValueError:
        return False


def _normalize_intake(value: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """One backfill boundary for legacy rows, bridge documents and projections.

    Bridge identity/history is authoritative, including explicit nulls. Conflicts
    are findings, never a reason to choose a different alias or display identity.
    """
    if not isinstance(value, dict):
        value = {}
    bridge = "intake_id" in value or "scope" in value
    presentation = value.get("operator_presentation", {}) if bridge else {}
    errors: dict[str, str] = {}
    if not isinstance(presentation, dict):
        presentation = {}
        errors["operator_presentation"] = "STATE_MAPPING_CONFLICT"
    row = {**presentation, **value}
    scope = value.get("scope", {}) if bridge else {}
    if not isinstance(scope, dict):
        scope = {}
        errors["scope"] = "INVALID_SCOPE"
    aliases = {
        "id": ("intake_id",), "tenantId": ("tenant_id",),
        "stage": ("state",), "originalUrl": ("original_url", "sourceUrl"),
        "canonicalUrl": ("canonical_url",), "sourceId": ("source_id",),
        "submittedBy": ("submitted_by",), "submittedAt": ("submitted_at",),
        "intakeMethod": ("intake_method",), "version": (),
        "sourcePolicyState": ("policy_state", "source_policy_state", "policy"),
        "correlationId": ("correlation_id",),
        **{camel: (snake,) for camel, snake in (
            ("heatZoneId", "heat_zone_id"), ("brandId", "brand_id"),
            ("regionId", "region_id"), ("assignedAreaId", "assigned_area_id"),
        )},
    }
    scoped = {"tenantId", "heatZoneId", "brandId", "regionId", "assignedAreaId"}
    # A contradicted alias still says which Listing the record might belong to.
    row["_recorded"] = recorded = {}
    for key, names in aliases.items():
        candidates = []
        if bridge and key in scoped:
            candidates.append(scope.get(names[0]))
        elif bridge:
            candidates.append(value.get(names[0] if names else key))
        for container in (value, presentation):
            candidates.extend(container[name] for name in (key, *names) if name in container)
        if not candidates:
            continue
        row[key] = candidates[0]
        if key in {"sourceId", "originalUrl", "canonicalUrl"}:
            recorded[key] = [item for index, item in enumerate(candidates) if item not in candidates[:index]]
        if any(candidate != candidates[0] for candidate in candidates[1:]):
            errors[key] = "INVALID_SCOPE" if key in scoped else "STATE_MAPPING_CONFLICT"
    for key in ("tenantId", "submittedBy", "heatZoneId", "brandId", "regionId", "assignedAreaId"):
        val = row.get(key)
        if val is None and key not in {"tenantId", "submittedBy"}:
            continue
        try:
            uuid.UUID(val)
        except (ValueError, TypeError, AttributeError):
            errors[key] = "INVALID_SCOPE" if key in scoped else "MISSING_EVIDENCE"
    if not isinstance(row.get("id"), str) or not row["id"].strip():
        errors["id"] = "MISSING_EVIDENCE"
    if not _historical_time(row.get("submittedAt")):
        errors["submittedAt"] = "MISSING_EVIDENCE"
    if not _recorded_state(row.get("stage"), {
        "SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "AWAITING_ASSISTED_ENTRY",
        "RETRIEVING", "PARSING", "MATCHING", "NEEDS_REVIEW", "READY", "QUARANTINED", "FAILED", "CANCELLED",
    }):
        errors["stage"] = "STATE_MAPPING_CONFLICT"
    if not _recorded_state(row.get("intakeMethod"), {"URL", "MANUAL", "CSV", "APPROVED_FEED", "OPERATOR_SNAPSHOT"}):
        errors["intakeMethod"] = "MISSING_EVIDENCE"
    if not isinstance(row.get("sourceId"), str) or not row["sourceId"].strip():
        errors["sourceId"] = "MISSING_EVIDENCE"
    if row.get("intakeMethod") == "URL" and not row.get("originalUrl"):
        errors["originalUrl"] = "MISSING_EVIDENCE"
    for key in ("originalUrl", "canonicalUrl"):
        if row.get(key) is not None and not isinstance(row[key], str):
            errors[key] = "STATE_MAPPING_CONFLICT"
    if row.get("sourcePolicyState") is not None and not _recorded_state(row["sourcePolicyState"], {
        "APPROVED_RETRIEVAL", "ASSISTED_ENTRY_ONLY", "AUTH_REQUIRED", "SOURCE_BLOCKED", "POLICY_UNKNOWN",
    }):
        errors["sourcePolicyState"] = "STATE_MAPPING_CONFLICT"
    if not all(_match_result_readable(record.get("matchResult")) for record in (value, presentation)):
        errors["matchResult"] = "STATE_MAPPING_CONFLICT"
    elif "matchResult" in value and "matchResult" in presentation and value["matchResult"] != presentation["matchResult"]:
        errors["matchResult"] = "STATE_MAPPING_CONFLICT"
    for key in ("resolved_listing_id", "resolvedListingId", "correlationId", "snapshotId"):
        if row.get(key) is not None and not isinstance(row[key], str):
            errors[key] = "STATE_MAPPING_CONFLICT"
    if row.get("version") is not None and (type(row["version"]) is not int or row["version"] <= 0):
        errors["version"] = "STATE_MAPPING_CONFLICT"
    return row, errors


class IntakeMigrator:
    """Handles migration execution, partition backfill, reconciliation, and rollback."""

    def __init__(self, db_conn: Any, migration_ref: str = "ODP-INTAKE-MIGRATION-001") -> None:
        self.db_conn = db_conn
        self.migration_ref = migration_ref
        self._expected_counts: dict[str, dict[str, int]] = {}
        self._expected_checksums: dict[str, dict[str, str]] = {}
        self._mapping_tenant: str | None = None
        self._mapping_entries: dict[tuple[str, str], dict[str, Any]] = {}
        self._mapping_accepted: set[tuple[str, str]] = set()
        self._mapping_reported: set[tuple[str, str]] = set()
        if not self._is_sqlite() and hasattr(self.db_conn, "autocommit"):
            try:
                self.db_conn.autocommit = False
            except Exception:
                pass

    def _is_sqlite(self) -> bool:
        conn_str = str(type(self.db_conn)).lower()
        if "psycopg" in conn_str or "postgres" in conn_str:
            return False
        return "sqlite" in conn_str or hasattr(self.db_conn, "row_factory")

    def _execute_count(self, sql: str, params: tuple = (), tenant_id: str | None = None) -> int:
        is_sqlite = self._is_sqlite()
        if is_sqlite:
            for s in ("intake.", "identity.", "expansion.", "workflow.", "audit."):
                sql = sql.replace(s, "")
            sql = sql.replace("%s", "?")
            cur = self.db_conn.cursor()
            cur.execute(sql, params)
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        else:
            cur = self.db_conn.cursor()
            if tenant_id:
                cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
            cur.execute(sql, params)
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

    def _execute(self, sql: str, params: tuple = (), tenant_id: str | None = None,
                 created_mapping: tuple[str, str] | None = None) -> list[dict[str, Any]]:
        is_sqlite = self._is_sqlite()
        if is_sqlite:
            for schema in ("intake.", "identity.", "expansion.", "workflow.", "audit."):
                sql = sql.replace(schema, "")
            sql = sql.replace("%s", "?")
        if is_sqlite and hasattr(self.db_conn, "query"):
            with self.db_conn.lock:
                rows = [dict(row) for row in self.db_conn.query(sql, params)]
        else:
            cur = self.db_conn.cursor()
            if tenant_id and not is_sqlite:
                cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
            cur.execute(sql, params)
            if cur.description:
                columns = [col[0] for col in cur.description]
                rows = [dict(zip(columns, row, strict=False)) for row in cur.fetchall()]
            else:
                rows = []
        if created_mapping is not None:
            entry = self._mapping_entries[created_mapping]
            if entry.get("_existed") or entry.get("_conflict"):
                raise ValueError("MIGRATION_MAPPING_CREATE_OWNERSHIP_CONFLICT")
            entry["created"] = True
            self._mapping_accepted.add(created_mapping)
        return rows

    def _mapping_proofs(self, tenant_id: str, migration_ref: str, *, lock: bool = False) -> list[dict[str, Any]]:
        suffix = " FOR UPDATE" if lock and not self._is_sqlite() else ""
        rows = self._execute(
            "SELECT finding_id,source_id,expected,actual FROM workflow.reconciliation_findings "
            "WHERE tenant_id=%s AND migration_id=%s AND severity='INFO' AND source_id LIKE 'PROOF-%%' "
            "ORDER BY finding_id" + suffix,
            (tenant_id, migration_ref), tenant_id=tenant_id,
        )
        for row in rows:
            try:
                self._validate_proof(row, tenant_id, migration_ref)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                code = str(exc) if str(exc).startswith("MIGRATION_") else "MIGRATION_RECEIPT_UNREADABLE"
                raise MigrationEvidenceError(
                    code, receipt=row["source_id"], receipt_migration_id=migration_ref,
                    target_ids=_valid_target_ids(row["finding_id"]), identified=self._identified_records(row["expected"]),
                ) from exc
        return rows

    @staticmethod
    def _identified_records(receipt: Any) -> dict[str, Any]:
        """Every individual disposition or mapping an unusable receipt still names."""
        receipt = receipt if isinstance(receipt, dict) else {}
        ledger = receipt.get("dispositions") if isinstance(receipt.get("dispositions"), dict) else {}
        manifest = receipt.get("mapping_manifest") if isinstance(receipt.get("mapping_manifest"), dict) else {}
        entries = manifest.get("entries") if isinstance(manifest.get("entries"), list) else []
        return {
            kind: ledger[kind] if isinstance(ledger.get(kind), dict) else {
                "mapping_manifest": sorted(
                    entry["target_id"] for entry in entries if isinstance(entry, dict)
                    and entry.get("namespace") == namespace and isinstance(entry.get("target_id"), str))}
            for kind, namespace in RECORD_NAMESPACES.items()
        }

    def _validate_proof(self, row: dict[str, Any], tenant_id: str, migration_ref: str) -> None:
        for name in ("expected", "actual"):
            if self._is_sqlite() and isinstance(row[name], str):
                row[name] = json.loads(row[name])
            if not isinstance(row[name], dict):
                raise ValueError("MIGRATION_MAPPING_TYPED_OBJECT_REQUIRED")
        selectors = row["expected"].get("selectors")
        if (not isinstance(selectors, dict) or set(selectors) != {"tenant_id", "source_id", "month"}
                or selectors["tenant_id"] != tenant_id
                or (selectors["source_id"] is not None and (
                    not isinstance(selectors["source_id"], str) or not selectors["source_id"].strip()))
                or (selectors["month"] is not None and (
                    not isinstance(selectors["month"], str)
                    or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", selectors["month"])))):
            raise ValueError("MIGRATION_MAPPING_PARTITION_REQUIRED")
        partition = canonical_sha256({"migration_id": migration_ref, **selectors})
        if (row["expected"].get("partition_key") != partition or row["source_id"] != "PROOF-" + partition
                or str(row["finding_id"]) != ensure_uuid(f"PROOF-{migration_ref}-{partition}")):
            raise ValueError("MIGRATION_MAPPING_PARTITION_CONFLICT")
        manifest = row["expected"].get("mapping_manifest")
        if not isinstance(manifest, dict):
            raise ValueError("MIGRATION_MAPPING_MANIFEST_REQUIRED")
        payload = {key: value for key, value in manifest.items() if key != "sha256"}
        if (type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1
                or manifest.get("transformation_version") != MAPPING_VERSION
                or manifest.get("tenant_id") != tenant_id or manifest.get("migration_id") != migration_ref
                or manifest.get("sha256") != canonical_sha256(payload)
                or not isinstance(manifest.get("entries"), list)):
            raise ValueError("MIGRATION_MAPPING_MANIFEST_CONFLICT")
        for entry in manifest["entries"]:
            if not isinstance(entry, dict):
                raise ValueError("MIGRATION_MAPPING_ENTRY_INVALID")
            kind = entry.get("namespace")
            if kind not in MAPPING_TARGETS or not isinstance(entry.get("source_key"), str) or not entry["source_key"].strip():
                raise ValueError("MIGRATION_MAPPING_ENTRY_INVALID")
            source_table, target_table, column = MAPPING_TARGETS[kind]
            if (entry.get("source_table") != source_table or entry.get("target_table") != target_table
                    or entry.get("target_column") != column or type(entry.get("created")) is not bool
                    or type(entry.get("preserve_uuid")) is not bool
                    or entry["preserve_uuid"]
                    or not isinstance(entry.get("created_row_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["created_row_sha256"])):
                raise ValueError("MIGRATION_MAPPING_ENTRY_INVALID")
            if str(uuid.UUID(entry["target_id"])) != entry["target_id"]:
                raise ValueError("MIGRATION_MAPPING_TARGET_INVALID")
            if entry["target_id"] != ensure_uuid(entry["source_key"], tenant_id=tenant_id,
                    namespace=kind, preserve_uuid=entry["preserve_uuid"]):
                raise ValueError("MIGRATION_MAPPING_TRANSFORMATION_CONFLICT")
        fault = _receipt_fault(row["expected"])
        if fault:
            raise ValueError(f"MIGRATION_RECEIPT_INVALID:{fault}")

    def _begin_mapping(self, tenant_id: str) -> None:
        self._mapping_tenant, self._mapping_entries = tenant_id, {}
        self._mapping_accepted = set()
        self._mapping_reported = set()
        # A new reference cannot bypass an older mapping epoch and silently
        # create parallel canonical targets. Unknown tenant history needs an
        # explicit compatibility reconciliation, never inferred re-keying.
        references = self._execute("SELECT DISTINCT migration_id FROM workflow.reconciliation_findings "
            "WHERE tenant_id=%s AND severity='INFO' AND source_id LIKE 'PROOF-%%'",
            (tenant_id,), tenant_id=tenant_id)
        for reference in references:
            if reference["migration_id"] != self.migration_ref:
                self._mapping_proofs(tenant_id, reference["migration_id"])
        for proof in self._mapping_proofs(tenant_id, self.migration_ref, lock=True):
            if proof["actual"].get("rollback_disposition") == "ROLLED_BACK":
                raise ValueError("MIGRATION_ROLLED_BACK_BATCH_REQUIRES_NEW_REFERENCE")
            for entry in proof["expected"]["mapping_manifest"]["entries"]:
                key = (entry["namespace"], entry["source_key"])
                previous = self._mapping_entries.get(key)
                if previous and {k: v for k, v in previous.items() if not k.startswith("_")} != entry:
                    raise MigrationEvidenceError("MIGRATION_MAPPING_ENTRY_CONFLICT", receipt=proof["source_id"])
                self._mapping_entries[key] = dict(entry, _checked=False, _proven=True)
                self._mapping_accepted.add(key)

    def _known_mapping_binding(self, namespace: str, source_key: str, target_id: str,
                               row: dict[str, Any]) -> dict[str, Any]:
        references = self._execute("SELECT DISTINCT migration_id FROM workflow.reconciliation_findings "
            "WHERE tenant_id=%s AND severity='INFO' AND source_id LIKE 'PROOF-%%' ORDER BY migration_id",
            (self._mapping_tenant,), tenant_id=self._mapping_tenant)
        for reference in references:
            try:
                proofs = self._mapping_proofs(self._mapping_tenant, reference["migration_id"])
            except ValueError:
                continue  # Unknown history is not evidence for this binding.
            for proof in proofs:
                for entry in proof["expected"]["mapping_manifest"]["entries"]:
                    if (entry["namespace"] == namespace and entry["source_key"] == source_key
                            and entry["target_id"] == target_id and entry["created"]):
                        conflict = ({"_conflict": "source_owner_changed"}
                                    if entry.get("target_source_id") != row.get("source_id") else {})
                        if (proof["actual"].get("rollback_disposition") == "ROLLED_BACK"
                                and _mapping_row_sha256(row) != entry["created_row_sha256"]):
                            raise MigrationEvidenceError("MIGRATION_MAPPING_RETIRED_TARGET_CHANGED", target_ids=[target_id])
                        return {"creator_migration_id": reference["migration_id"],
                            "creator_finding_id": str(proof["finding_id"]),
                            "creator_entry_sha256": canonical_sha256(entry), **conflict}
        raise MigrationEvidenceError(
            "MIGRATION_MAPPING_EXISTING_TARGET_UNPROVEN", receipt=f"{namespace}:{source_key}", target_ids=[target_id])

    def _map_key(self, namespace: str, source_key: Any) -> str | None:
        """Map a legacy producer key; native DB references bypass this method.

        A UUID-shaped legacy key still belongs to its tenant/producer namespace.
        Reuse requires the original controlled binding, not a matching PK.
        """
        if source_key is None or source_key == "":
            return None
        if self._mapping_tenant is None or namespace not in MAPPING_TARGETS or not isinstance(source_key, str):
            raise ValueError("MIGRATION_MAPPING_CONTEXT_REQUIRED")
        key = (namespace, source_key)
        source_table, target_table, column = MAPPING_TARGETS[namespace]
        previous = self._mapping_entries.get(key)
        if previous and previous.get("_checked"):
            return previous["target_id"]
        target_id = (previous["target_id"] if previous else ensure_uuid(source_key,
            tenant_id=self._mapping_tenant, namespace=namespace, preserve_uuid=False))
        suffix = "" if self._is_sqlite() else " FOR SHARE"
        rows = self._execute(f"SELECT * FROM {target_table} WHERE {column}=%s AND tenant_id=%s" + suffix,
            (target_id, self._mapping_tenant), tenant_id=self._mapping_tenant)
        if previous:
            # The caller quarantines a conflicting record; the manifest keeps its history.
            if not rows:
                previous["_conflict"] = "target_missing"
            elif previous.get("target_source_id") != rows[0].get("source_id"):
                previous["_conflict"] = "source_owner_changed"
            elif not previous["created"]:
                self._known_mapping_binding(namespace, source_key, target_id, rows[0])
            previous["_checked"] = True
            return target_id
        binding = self._known_mapping_binding(namespace, source_key, target_id, rows[0]) if rows else {}
        self._mapping_entries[key] = {
            "namespace": namespace, "source_table": source_table, "source_key": source_key,
            "target_table": target_table, "target_column": column, "target_id": target_id,
            "preserve_uuid": False, "created": False,
            "created_row_sha256": _mapping_row_sha256(rows[0]) if rows else None,
            "target_source_id": rows[0].get("source_id") if rows else None,
            **binding, "_checked": True, "_existed": bool(rows), "_proven": bool(binding),
        }
        return target_id

    def _mapping_conflict(self, namespace: str, source_key: str) -> str | None:
        """Why an already recorded target cannot be resumed, if it cannot."""
        return self._mapping_entries.get((namespace, source_key), {}).get("_conflict")

    def _accept_mapping(self, namespace: str, source_key: Any) -> None:
        if source_key is None or source_key == "":
            return
        key = (namespace, source_key)
        self._mapping_accepted.add(key)

    def _mapping_manifest(self) -> dict[str, Any]:
        entries = []
        # Retain earlier created/reused ownership in this original batch, even
        # when a later resume supplies only part of the historical input.
        for key, entry in sorted(self._mapping_entries.items()):
            if key not in self._mapping_accepted:
                continue
            if not entry["created"] and not entry.get("_proven"):
                raise MigrationEvidenceError("MIGRATION_MAPPING_BINDING_UNPROVEN", target_ids=[entry["target_id"]])
            table, column = entry["target_table"], entry["target_column"]
            rows = self._execute(f"SELECT * FROM {table} WHERE {column}=%s AND tenant_id=%s",
                (entry["target_id"], self._mapping_tenant), tenant_id=self._mapping_tenant)
            actual = _mapping_row_sha256(rows[0]) if rows else None
            if entry["created_row_sha256"] is None:
                if not rows:
                    continue  # A planned key rejected before target creation is not a mapping.
                entry["created_row_sha256"] = actual
                entry["target_source_id"] = rows[0].get("source_id")
            elif (not rows or (not entry["created"] and actual != entry["created_row_sha256"])) and (
                    key not in self._mapping_reported):
                # Keep the original entry and say which record lost its target;
                # aborting here would leave neither a finding nor a denominator.
                self._mapping_reported.add(key)
                self._create_finding(
                    tenant_id=self._mapping_tenant, source_kind=MAPPING_FINDING_KINDS.get(entry["namespace"], "identity"),
                    source_id=entry["source_key"], target_ids=[entry["target_id"]],
                    finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                    expected={"namespace": entry["namespace"], "created_row_sha256": entry["created_row_sha256"]},
                    actual={"target_exists": bool(rows), "row_sha256": actual},
                )
            entries.append({name: value for name, value in entry.items() if not name.startswith("_")})
        payload = {"schema_version": 1, "transformation_version": MAPPING_VERSION,
            "tenant_id": self._mapping_tenant, "migration_id": self.migration_ref, "entries": entries}
        return {**payload, "sha256": canonical_sha256(payload)}

    def _native_revision_errors(self, tenant_id: str, listing_id: str) -> list[dict[str, str]]:
        """Check the real mapped target before resume or candidate reconciliation.

        Old migration receipts prove counts only. They cannot certify an older
        partial revision or permit overwriting that immutable historical row.
        """
        rows = self._execute(
            "SELECT r.effective_values,r.material_fingerprint FROM expansion.listings l "
            "JOIN expansion.listing_revisions r ON r.listing_revision_id=l.current_revision_id "
            "AND r.listing_id=l.listing_id AND r.tenant_id=l.tenant_id "
            "WHERE l.listing_id=%s AND l.tenant_id=%s",
            (listing_id, tenant_id), tenant_id=tenant_id,
        )
        if not rows:
            return [{"field": "current_revision", "code": "NATIVE_CURRENT_REVISION_REQUIRED"}]
        row = rows[0]
        try:
            values = row["effective_values"]
            # PostgreSQL's driver has already decoded JSONB. A scalar string
            # must remain a string and fail the same native typed contract.
            # Only the existing SQLite adapter represents a JSON object as text.
            values = json.loads(values) if self._is_sqlite() and isinstance(values, str) else values
            material = NativeAssistedEntryFields.model_validate(values).values()
        except ValidationError as exc:
            return [{"field": ".".join(map(str, error["loc"])), "code": error["type"]}
                    for error in exc.errors(include_url=False, include_input=False)]
        except json.JSONDecodeError:
            return [{"field": "effective_values", "code": "NATIVE_TYPED_MATERIAL_REQUIRED"}]
        if row["material_fingerprint"].strip() != content_fingerprint(material):
            return [{"field": "material_fingerprint", "code": "NATIVE_MATERIAL_FINGERPRINT_MISMATCH"}]
        return []

    def _source_registered(self, source_id: Any) -> bool:
        if not isinstance(source_id, str) or not source_id.strip() or source_id != source_id.strip():
            return False
        return bool(self._execute("SELECT source_id FROM intake.source_registry WHERE source_id = %s", (source_id,)))

    def _creator_records(self, tenant_id: str) -> dict[str, Any]:
        """What every receipt that still owns its targets recorded about the originals.

        A later migration reference reuses a target but never becomes its
        evidence: both resume and shadow judge the row against its creator.
        An unreadable receipt stops the caller; it is never read as no history.
        """
        records: dict[str, Any] = {
            "created": {}, "bindings": {}, "conflicting": set(), "claims": {}, "waiting": {}, "listing_claims": {},
            "months": {"listings": {}, "candidates": {}},
        }
        created, bindings, months = records["created"], records["bindings"], records["months"]
        owned_bindings: set[str] = set()

        def narrow(kind: str, record_id: str, recorded: Iterable[str]) -> None:
            # Overlapping selectors may both hold a record; the narrowest one dates it.
            known, recorded = months[kind].get(record_id), set(recorded)
            if recorded:
                months[kind][record_id] = (known & recorded or known) if known else recorded

        references = self._execute(
            "SELECT DISTINCT migration_id FROM workflow.reconciliation_findings "
            "WHERE tenant_id=%s AND severity='INFO' AND source_id LIKE 'PROOF-%%' ORDER BY migration_id",
            (tenant_id,), tenant_id=tenant_id)
        for reference in references:
            for proof in self._mapping_proofs(tenant_id, reference["migration_id"]):
                if proof["actual"].get("rollback_disposition") == "ROLLED_BACK":
                    continue
                receipt = proof["expected"]
                entries = {(entry["namespace"], entry["target_id"]): entry
                           for entry in receipt["mapping_manifest"]["entries"] if entry["created"]}
                created.update(entries)
                month = receipt["selectors"]["month"]
                for kind in months:
                    for record_id in receipt.get(f"{kind[:-1]}_ids") or []:
                        narrow(kind, record_id, [month] if month else [])
                for intake_id, claim in (receipt.get("intake_claims") or {}).items():
                    records["claims"].setdefault(intake_id, claim)
                for intake_id, claim in (receipt.get("unmigrated_intake_claims") or {}).items():
                    known_claims = records["waiting"].setdefault(intake_id, [])
                    if claim not in known_claims:
                        known_claims.append(claim)
                for listing_id, claim in (receipt.get("listing_claims") or {}).items():
                    records["listing_claims"].setdefault(listing_id, claim)
                    narrow("listings", listing_id, claim["months"])
                for candidate_id, binding in (receipt.get("candidate_bindings") or {}).items():
                    narrow("candidates", candidate_id, binding["months"])
                    owned = ("candidate", candidate_id) in entries
                    known = bindings.get(candidate_id)
                    if known is not None and any(known.get(key) != binding.get(key) for key in BINDING_KEYS):
                        records["conflicting"].add(candidate_id)
                    if known is None or (owned and candidate_id not in owned_bindings):
                        bindings[candidate_id] = binding
                    if owned:
                        owned_bindings.add(candidate_id)
        return records

    def _listing_drift(self, tenant_id: str, listing_uuid: str | None, creators: dict[str, Any]) -> list[str]:
        """Identity facts of a migrated Listing that no longer match its creator receipt."""
        original = creators["created"].get(("listing", listing_uuid))
        if original is None:
            return []
        rows = self._execute("SELECT * FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                             (listing_uuid, tenant_id), tenant_id=tenant_id)
        if not rows:
            return ["listing_missing"]
        row, claim = rows[0], creators["listing_claims"].get(listing_uuid)
        if _mapping_row_sha256(row) == original["created_row_sha256"]:
            return []
        property_uuid = ensure_uuid(original["source_key"], tenant_id=tenant_id, namespace="property", preserve_uuid=False)
        issues = [issue for issue, changed in (
            ("listing_source_changed", row["source_id"] != original["target_source_id"]),
            ("listing_property_changed", ("property", property_uuid) in creators["created"]
             and _strict_uuid(row["property_id"]) != property_uuid),
            ("listing_url_changed", claim is not None
             and (str(row["canonical_url_sha256"] or "").strip() or None) != claim["canonical_url_sha256"]),
        ) if changed]
        if not issues and claim is None and row["version"] == 1:
            # An earlier receipt kept only the digest, and no native writer has touched this row.
            issues.append("listing_row_changed")
        return issues

    def _recorded_listing(self, tenant_id: str, candidate_uuid: str, creators: dict[str, Any]) -> str | None:
        """The Listing a migrated Candidate was created for, if its receipt still proves it."""
        binding = creators["bindings"].get(candidate_uuid)
        if binding:
            return binding["listing_id"]
        rows = self._execute("SELECT * FROM expansion.candidate_sites WHERE candidate_site_id = %s AND tenant_id = %s",
                             (candidate_uuid, tenant_id), tenant_id=tenant_id)
        original = creators["created"].get(("candidate", candidate_uuid))
        if rows and original and _mapping_row_sha256(rows[0]) == original["created_row_sha256"]:
            return _strict_uuid(rows[0]["source_listing_id"])
        return None

    def _load_intake_evidence(
        self, tenant_id: str, creators: dict[str, Any], *, migrated: dict[str, dict[str, Any]] | None = None,
        unmigrated: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Describe every known Intake by what it originally recorded.

        The creator receipt outranks the current rows: a missing or changed
        row, transition or match case is an issue of that Intake, never a
        reason to forget which Listing it named. ``targets`` holds only
        recorded resolutions. Intakes known from another partition compete
        exactly as they will once they are migrated. ``unknown`` lists the
        originals whose target cannot be recovered at all.
        """
        migrated, unmigrated = migrated or {}, unmigrated or {}
        created = creators["created"]
        registered = {str(row["source_id"]) for row in self._execute("SELECT source_id FROM intake.source_registry")}
        transitions = {
            str(row["intake_id"]): row for row in self._execute(
                "SELECT * FROM intake.intake_stage_transitions WHERE tenant_id = %s AND sequence_no = 1",
                (tenant_id,), tenant_id=tenant_id)
        }
        cases: dict[str, list[dict[str, Any]]] = {}
        for row in self._execute("SELECT * FROM identity.match_cases WHERE tenant_id = %s", (tenant_id,), tenant_id=tenant_id):
            cases.setdefault(str(row["intake_id"]), []).append(row)
        evidence: list[dict[str, Any]] = []

        def describe(origin: str, key: str, claim: dict[str, Any] | None, *, row: dict[str, Any] | None = None,
                     drift: Iterable[str] = (), label: Any = None, finding_id: Any = None, retired: bool = False) -> None:
            drift, lost, claim = list(drift), claim is None, claim or _attribution_claim({})
            row = row or {}
            current_target = _strict_uuid(row.get("resolved_listing_id"))
            conflict, explicit = claim["target_conflict"], claim["explicit_target"]
            targets = {explicit} if explicit else {
                *([current_target] if current_target else []), *(claim["targets"] if conflict or origin == "quarantined" else [])}
            related = cases.get(key, []) if row else []
            outcomes = {claim["match_outcome"], *(case["outcome"] for case in related)}
            state = row.get("processing_state", claim["stage"])
            doubts = [issue for issue, present in (
                ("target_conflict", conflict), ("possible_match", "POSSIBLE_MATCH" in outcomes),
                ("needs_review", state == "NEEDS_REVIEW"),
            ) if present]
            issues = [*drift, *([] if row else [origin]), *doubts, *(issue for issue, present in (
                ("match_quarantined", "QUARANTINED" in outcomes),
                ("match_withdrawn", bool({case["status"] for case in related} & WITHDRAWN_MATCH_STATUSES)),
                ("source_blocked", "SOURCE_BLOCKED" in {row.get("source_policy_state"), claim["source_policy_state"]}),
                ("not_ready", state != "READY"),
            ) if present)]
            url_sha = str(row.get("canonical_url_sha256") or "").strip()
            evidence.append({
                "origin": origin, "key": key, "raw_id": str(key if label is None else label), "claim": claim,
                "intake_id": _strict_uuid(row.get("intake_id")), "finding_id": _strict_uuid(finding_id),
                "sources": {*([row["source_id"]] if row else []), *([] if lost and row else claim["sources"])},
                "url_hashes": {*claim["url_sha256"], *([url_sha] if url_sha else [])},
                "targets": targets, "settled": bool(targets) and not lost and not conflict, "explicit": explicit,
                "unreadable": conflict and len(claim["targets"]) < 2, "unknown": (
                    lost or not claim["target_recorded"] and current_target is None),
                "drift": drift, "issues": issues, "ambiguous": bool(doubts) or origin == "quarantined", "retired": retired,
                "month": _partition_month(claim["submitted_at"] or row.get("submitted_at")),
            })

        def original_claim(key: str, drift: list[str]) -> dict[str, Any] | None:
            """The Intake's own claim, from this run, its receipt, or its untouched first transition."""
            if key in migrated:
                return migrated[key]
            transition = transitions.get(key)
            history = (_decode_json_object(transition["reason_text"]) or {}).get("source_history") if transition else None
            if ("intake", key) not in created:
                if history is None:
                    return None
                drift.append("creator_proof_missing")
                return None
            original = created.get(("transition", str(transition["transition_id"]))) if transition else None
            if original is None:
                drift.append("original_transition_missing")
            elif _mapping_row_sha256(transition) != original["created_row_sha256"]:
                drift.append("original_transition_changed")
            else:
                claim = creators["claims"].get(key) or _attribution_claim(history)
                if claim is None:
                    drift.append("original_transition_unreadable")
                return claim
            return creators["claims"].get(key)

        def with_target(key: str, claim: dict[str, Any] | None) -> dict[str, Any] | None:
            """Complete an earlier receipt's claim from a resubmission of the same original."""
            if claim is None or claim["target_recorded"]:
                return claim
            known = [other for other in (unmigrated.get(key), *creators["waiting"].get(key, []))
                     if other and other["target_recorded"] and not _claim_differences(claim, other)]
            named = [{field: other[field] for field in TARGET_CLAIM_FIELDS} for other in known]
            return {**claim, **named[0]} if named and all(item == named[0] for item in named) else claim

        persisted: set[str] = set()
        for row in self._execute(
            "SELECT intake_id, source_id, resolved_listing_id, canonical_url_sha256, processing_state, "
            "source_policy_state, deleted_at, submitted_at FROM intake.intakes WHERE tenant_id = %s",
            (tenant_id,), tenant_id=tenant_id,
        ):
            key = str(row["intake_id"])
            persisted.add(key)
            drift: list[str] = []
            claim = with_target(key, original_claim(key, drift))
            url_sha = str(row["canonical_url_sha256"] or "").strip() or None
            current_target = row["resolved_listing_id"]
            if claim is None and ("intake", key) not in created and not drift:
                # A native Intake: its own row is the record.
                claim = {**_attribution_claim({"declaredTargetListingUuids": []}), "sources": [row["source_id"]],
                         "canonical_url_sha256": url_sha}
            elif claim is not None:
                drift += [issue for issue, changed in (
                    ("source_changed", claim["sources"] != [row["source_id"]]),
                    ("url_changed", claim["canonical_url_sha256"] != url_sha),
                    ("submitted_at_changed", _instant(claim["submitted_at"]) != _instant(row["submitted_at"])
                     and None not in (_instant(claim["submitted_at"]), _instant(row["submitted_at"]))),
                ) if changed]
            if current_target is not None and (_strict_uuid(current_target) is None or (
                    claim and claim["explicit_target"] not in (None, _strict_uuid(current_target)))):
                drift.append("target_changed")
            drift += self._match_case_drift(tenant_id, key, claim, cases.get(key, []), creators, key in migrated)
            if row["deleted_at"] is not None:
                drift.append("deleted")
            describe("persisted", key, claim, row=row, drift=drift,
                     retired="deleted" in drift or row["processing_state"] == "CANCELLED")

        for namespace, key in created:
            if namespace == "intake" and key not in persisted:
                persisted.add(key)
                drift = []
                describe("original_intake_missing", key, with_target(key, original_claim(key, drift)), drift=drift)

        # A persisted original is the record; an earlier held-back or a later
        # malformed submission of the same Intake is not a second claimant.
        waiting = {**creators["waiting"], **{key: [claim] for key, claim in unmigrated.items()}}
        refused: set[str] = set()
        unnamed: dict[str, dict[str, Any]] = {}
        for row in self._execute(
            "SELECT finding_id, source_id, severity, expected, actual FROM workflow.reconciliation_findings "
            "WHERE tenant_id = %s AND source_kind = 'snapshot' AND severity IN ('BLOCKING', 'WARNING') "
            "AND status = 'OPEN' ORDER BY finding_id", (tenant_id,), tenant_id=tenant_id,
        ):
            if INTAKE_REFUSAL_MARKERS.isdisjoint(_decode_json_object(row["expected"]) or {}):
                continue
            key = str(ensure_uuid(row["source_id"], tenant_id=tenant_id, namespace="intake", preserve_uuid=False))
            claim = _attribution_claim((_decode_json_object(row["actual"]) or {}).get("source_history"))
            if key in persisted:
                continue
            if claim is None or not claim["target_recorded"]:
                unnamed[key] = row
            elif row["severity"] == "BLOCKING":
                refused.add(key)
                describe("quarantined", key, claim, label=row["source_id"], finding_id=row["finding_id"])
        for key, claims in sorted(waiting.items()):
            for claim in claims if key not in persisted else ():
                describe("other_partition", key, claim, retired=claim["stage"] == "CANCELLED")
        for key, row in sorted(unnamed.items()):
            if key not in refused and key not in waiting:
                describe("quarantined", key, None, label=row["source_id"], finding_id=row["finding_id"])

        index: dict[str, Any] = {"by_target": {}, "by_url": {}, "persisted": {}, "unknown": [], "all": evidence}
        for item in evidence:
            item["unregistered"] = not item["sources"] <= registered
            if item["unknown"]:
                index["unknown"].append(item)
            if item["origin"] == "persisted":
                index["persisted"][item["key"]] = item
            for target in item["targets"]:
                index["by_target"].setdefault(target, []).append(item)
            for url_hash in item["url_hashes"]:
                index["by_url"].setdefault(url_hash, []).append(item)
        return index

    @staticmethod
    def _match_case_drift(tenant_id: str, intake_uuid: str, claim: dict[str, Any] | None, related: list[dict[str, Any]],
                          creators: dict[str, Any], new: bool) -> list[str]:
        """Whether the migrated match case still exists with its original outcome.

        Its status moves on through the native review; its outcome does not.
        """
        source_key = (creators["created"].get(("intake", intake_uuid)) or {}).get("source_key")
        if new or source_key is None:
            return []
        case_id = ensure_uuid(source_key, tenant_id=tenant_id, namespace="match_case", preserve_uuid=False)
        original = creators["created"].get(("match_case", case_id))
        if original is None:
            return []
        case = next((row for row in related if str(row["match_case_id"]) == case_id), None)
        if case is None:
            return ["match_case_missing"]
        if _mapping_row_sha256(case) == original["created_row_sha256"]:
            return []
        if claim is None or not claim["target_recorded"]:
            # An earlier receipt kept only the digest: an unreviewed case has no reason to differ.
            return ["match_case_changed"] if case["version"] == 1 else []
        return [] if case["outcome"] == (claim["match_outcome"] or "NEW") else ["match_outcome_changed"]

    def _resolve_candidate_intake(
        self, evidence: dict[str, Any], listing_uuid: str, listing_source_id: Any, url_sha: str | None,
        *, new_binding: bool = False,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Prove the unique Intake belonging to a Candidate's Listing.

        Shared by initial backfill, resume verification, and shadow comparison.
        An original explicit target outranks a shared URL; the same source and
        URL count only when nothing else claims the Listing. Every known claim
        counts, migrated or not. Never a row-order guess, silent fallback, or
        fabricated UUID. A new binding also needs every original to be readable:
        one whose target is lost might name this very Listing.
        """
        def blocked(finding_type: str, basis: str, expected: dict[str, Any], related: list[dict[str, Any]],
                    **actual: Any) -> tuple[None, dict[str, Any]]:
            return None, {
                "finding_type": finding_type, "expected": expected,
                "actual": {
                    "listing_id": listing_uuid, "source_id": listing_source_id, "resolution_basis": basis,
                    "matching_intake_ids": sorted(item["intake_id"] for item in related if item["intake_id"]),
                    "evidence": sorted(
                        ({"record": item["raw_id"], "finding_id": item["finding_id"], "issues": item["issues"]}
                         for item in related if item["issues"] or item["unknown"] or item["intake_id"] is None),
                        key=lambda entry: (entry["record"], str(entry["finding_id"]))),
                    **actual,
                },
                "target_ids": sorted(item["intake_id"] for item in related if item["intake_id"]),
            }

        def decide(basis: str, related: list[dict[str, Any]]) -> tuple[str | None, dict[str, Any] | None] | None:
            active = [item for item in related if not item["retired"]]
            if not related:
                return None
            if not active:
                return blocked("STATE_MAPPING_CONFLICT", basis, {"valid_original_intake": True}, related)
            if any(item["origin"] == "persisted" and item["intake_id"] is None for item in active):
                return blocked("STATE_MAPPING_CONFLICT", basis, {"valid_canonical_intake_uuid": True}, active)
            if any(item["unregistered"] for item in active):
                return blocked("MISSING_EVIDENCE", basis, {"intake_source_id": "registered non-empty source_id"}, active)
            if len({item["key"] for item in active}) > 1:
                return blocked("AMBIGUOUS_IDENTITY", basis, {"unique_intake_for_listing": True}, active)
            if active[0]["origin"] == "other_partition":
                return blocked("MISSING_EVIDENCE", "other_partition_target", {"original_owner_migrated": True}, active)
            if active[0]["issues"]:
                return blocked("AMBIGUOUS_IDENTITY" if active[0]["ambiguous"] else "STATE_MAPPING_CONFLICT", basis,
                               {"processing_state": "READY", "resolved_match_outcome": True}, active)
            if new_binding and evidence["unknown"]:
                return blocked("MISSING_EVIDENCE", "original_lineage", {"every_original_target_recorded": True},
                               evidence["unknown"])
            return active[0]["intake_id"], None

        if (not isinstance(listing_source_id, str) or not listing_source_id.strip()
                or listing_source_id != listing_source_id.strip()):
            return blocked("MISSING_EVIDENCE", "listing_source_id",
                           {"listing_source_id": "registered non-empty source_id"}, [])

        owners = decide("original_target", evidence["by_target"].get(listing_uuid, []))
        if owners is not None:
            return owners
        clean_url_sha = url_sha.strip() if isinstance(url_sha, str) and url_sha.strip() else None
        same_url = evidence["by_url"].get(clean_url_sha, [])
        by_url = decide("canonical_url_sha256", [
            item for item in same_url
            if not item["settled"] and (
                listing_source_id in item["sources"] or item["unregistered"] or item["unreadable"])
        ])
        if by_url is not None:
            return by_url
        return blocked(
            "ORPHAN_REFERENCE", "canonical_url_sha256", {"intake_exists": True}, [], intake_exists=False,
            canonical_url_sha256_present=clean_url_sha is not None,
            other_listing_intake_ids=sorted(item["intake_id"] for item in same_url if item["settled"] and item["intake_id"]),
            other_source_intake_ids=sorted(
                item["intake_id"] for item in same_url if not item["settled"] and item["intake_id"]),
        )

    def _earlier_dispositions(
        self, tenant_id: str, receipt: dict[str, Any], creators: dict[str, Any], recorded: dict[str, Any],
    ) -> tuple[dict[str, dict[str, list[str]]], dict[str, dict[str, Any]]]:
        """Read one receipt's ledger, restoring an earlier version's from its own manifest.

        That version kept totals, the last run's Listing and Candidate IDs and
        every mapping, but no Intake IDs. Each mapped record is identified by
        its mapping inside this partition's source and month. A refused record
        is identified only when the findings name exactly as many as the total.
        What stays anonymous is counted, returned as a problem, never guessed.
        """
        if not receipt:
            return {kind: {} for kind in RECORD_NAMESPACES}, {}
        if "dispositions" in receipt:
            return receipt["dispositions"], {}
        source, month = receipt["selectors"]["source_id"], receipt["selectors"]["month"]
        entries = {(entry["namespace"], entry["target_id"]): entry for entry in receipt["mapping_manifest"]["entries"]}
        only_receipt = sum(
            1 for proof in self._mapping_proofs(tenant_id, self.migration_ref)
            if "dispositions" not in proof["expected"]) == 1
        ledger: dict[str, dict[str, list[str]]] = {}
        problems: dict[str, dict[str, Any]] = {}

        def in_partition(kind: str, entry: dict[str, Any]) -> bool | None:
            target_id, owner_source = entry["target_id"], entry["target_source_id"]
            if kind == "intakes":
                item = recorded.get(target_id)
                months = {item["month"]} if item and item["month"] else set()
            else:
                months = creators["months"][kind].get(target_id) or set()
            if kind == "candidates":
                listing = entries.get(("listing", self._recorded_listing(tenant_id, target_id, creators)))
                owner_source = listing["target_source_id"] if listing else None
            if source is not None and owner_source is not None and owner_source != source:
                return False
            if month is not None and months and month not in months:
                return False
            return None if (source is not None and owner_source is None) or (month is not None and not months) else True

        for kind, namespace in RECORD_NAMESPACES.items():
            stated = {str(value) for value in receipt.get(f"{kind[:-1]}_ids") or []}
            placed = {target_id: in_partition(kind, entry) for (name, target_id), entry in entries.items()
                      if name == namespace and (entry["created"] or kind == "intakes") and target_id not in stated}
            ids = stated | {target_id for target_id, inside in placed.items() if inside}
            unplaced = sorted(target_id for target_id, inside in placed.items() if inside is None)
            count, digest = receipt.get(kind) or 0, receipt.get(f"{kind}_sha256")
            # Fewer than the manifest proves means a partial resume overwrote the totals.
            named = stated if kind != "intakes" else ids
            identity_conflict = (len(named) != count or calculate_checksum(named) != digest) and (
                kind != "intakes" or len(ids) <= count)
            refused, excluded = (receipt.get(f"{kind}_{name}") or 0 for name in ("quarantined", "excluded"))
            repeated = (receipt.get(f"{kind}_received") or 0) - count - refused - excluded
            ledger[kind] = {target_id: ["mapped"] for target_id in sorted(ids)}
            anonymous = ["excluded"] * excluded
            if repeated > 0 and len(ids) == 1:
                ledger[kind][next(iter(ids))] += ["mapped"] * repeated
            else:
                anonymous += ["mapped"] * max(repeated, 0)
            keys = self._refused_record_keys(tenant_id, kind) - ids if refused and only_receipt else set()
            if len(keys) == refused:
                ledger[kind].update({key: ["quarantined"] for key in sorted(keys)})
            else:
                anonymous += ["quarantined"] * refused
            if anonymous:
                ledger[kind][UNATTRIBUTED] = sorted(anonymous)
            if identity_conflict or repeated < 0 or unplaced:
                problems[kind] = {
                    "stated_count": count, "stated_sha256": digest, "manifest_record_ids": sorted(ids),
                    "records_without_partition": unplaced, "received_difference": repeated}
        return ledger, problems

    def _refused_record_keys(self, tenant_id: str, kind: str) -> set[str]:
        """Records of one kind that this migration reference's findings refused by name."""
        source_kind = SOURCE_KIND_MAP["legacy_intake" if kind == "intakes" else f"legacy_{kind[:-1]}"]
        keys = set()
        for row in self._execute(
            "SELECT source_id, expected FROM workflow.reconciliation_findings WHERE tenant_id = %s AND migration_id = %s "
            "AND source_kind = %s AND severity IN ('BLOCKING', 'WARNING')",
            (tenant_id, self.migration_ref, source_kind), tenant_id=tenant_id,
        ):
            if kind == "intakes" and INTAKE_REFUSAL_MARKERS.isdisjoint(_decode_json_object(row["expected"]) or {}):
                continue
            if row["source_id"] and row["source_id"] not in {"unknown-intake", "unknown-resource"}:
                keys.add(_record_key(tenant_id, kind, None, row["source_id"]))
        return keys

    def _report_invalid_evidence(self, tenant_id: str, error: MigrationEvidenceError) -> None:
        """Persist, in its own transaction, why recorded evidence stopped this run."""
        detail = dict(error.detail)
        receipt = str(detail.pop("receipt", "receipt"))
        self._create_finding(
            tenant_id=tenant_id, source_kind="snapshot", source_id=f"evidence-{receipt}",
            target_ids=_valid_target_ids(*detail.pop("target_ids", [])), finding_type="STATE_MAPPING_CONFLICT",
            severity="BLOCKING", expected={"readable_recorded_evidence": True}, actual={"reason": str(error), **detail},
        )
        if hasattr(self.db_conn, "commit"):
            self.db_conn.commit()

    def _candidate_binding_finding(
        self, tenant_id: str, candidate_uuid: str, evidence: dict[str, Any], creators: dict[str, Any],
        *, submitted_listing_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        """Judge one persisted Candidate against the receipt that created it.

        Resume and shadow share this check. The creator's row digests pin the
        original Listing, Property, Intake, decision and audit trail, so a
        consistent rewrite of the current rows cannot prove itself.
        """
        source_key = (creators["created"].get(("candidate", candidate_uuid)) or {}).get("source_key")
        issues: list[str] = []
        rows: dict[str, dict[str, Any]] = {}
        ids: dict[str, str] = {}
        binding = creators["bindings"].get(candidate_uuid) or {}
        for namespace in ("candidate", "promotion", "audit", "outbox"):
            target_id = candidate_uuid if namespace == "candidate" else (
                ensure_uuid(source_key, tenant_id=tenant_id, namespace=namespace, preserve_uuid=False)
                if source_key else None)
            original = creators["created"].get((namespace, target_id)) if target_id else None
            if original is None:
                issues.append(f"{namespace}_creator_proof_missing")
                if target_id is None:
                    continue
            ids[namespace] = target_id
            _source, table, column = MAPPING_TARGETS[namespace]
            found = self._execute(f"SELECT * FROM {table} WHERE {column} = %s AND tenant_id = %s",
                                  (target_id, tenant_id), tenant_id=tenant_id)
            if not found:
                issues.append(f"{namespace}_missing")
                continue
            rows[namespace] = found[0]
            if (original is not None and _mapping_row_sha256(found[0]) != original["created_row_sha256"]
                    and (namespace not in MUTABLE_EVIDENCE_COLUMNS
                         or binding.get(f"{namespace}_evidence_sha256") != _evidence_sha256(namespace, found[0]))):
                issues.append(f"{namespace}_changed")

        candidate, promotion = rows.get("candidate", {}), rows.get("promotion", {})
        audit, payload = rows.get("audit", {}), _decode_json_object(rows.get("outbox", {}).get("payload")) or {}
        listing_uuid = _strict_uuid(binding.get("listing_id")) or _strict_uuid(candidate.get("source_listing_id"))
        listings = self._execute(
            "SELECT l.property_id, l.source_id, l.canonical_url_sha256, p.property_id AS existing_property_id "
            "FROM expansion.listings l LEFT JOIN identity.properties p "
            "ON p.property_id = l.property_id AND p.tenant_id = l.tenant_id "
            "WHERE l.listing_id = %s AND l.tenant_id = %s", (listing_uuid, tenant_id), tenant_id=tenant_id,
        ) if listing_uuid else []
        listing = listings[0] if listings else {}
        property_uuid = _strict_uuid(binding.get("property_id")) or _strict_uuid(listing.get("existing_property_id"))
        owner_uuid, owner_finding = self._resolve_candidate_intake(
            evidence, listing_uuid, listing.get("source_id"), listing.get("canonical_url_sha256"),
        ) if listing else (None, None)
        expected = {
            "listing_id": listing_uuid, "property_id": property_uuid,
            "intake_id": owner_uuid or _strict_uuid(binding.get("intake_id")),
            "promotion_decision_id": ids.get("promotion"), "audit_event_id": ids.get("audit"),
            "outbox_event_id": ids.get("outbox"),
        }
        issues += self._listing_drift(tenant_id, listing_uuid, creators)
        issues += [issue for issue, wrong in (
            ("binding_receipts_disagree", candidate_uuid in creators["conflicting"]),
            ("binding_receipt_changed", bool(binding) and any(
                binding.get(key) != expected[key] for key in ("promotion_decision_id", "audit_event_id", "outbox_event_id"))),
            ("submitted_listing_differs", submitted_listing_uuid not in (None, listing_uuid)),
            ("listing_missing", not listing and "listing_missing" not in issues),
            ("listing_property_changed", bool(listing) and "listing_property_changed" not in issues
             and property_uuid != _strict_uuid(listing.get("existing_property_id"))),
            ("candidate_listing", bool(candidate) and _strict_uuid(candidate.get("source_listing_id")) != listing_uuid),
            ("candidate_property", bool(candidate) and _strict_uuid(candidate.get("property_id")) != property_uuid),
            ("candidate_decision", bool(candidate) and _strict_uuid(candidate.get("promotion_decision_id")) != ids.get("promotion")),
            ("candidate_status", bool(candidate) and candidate.get("status") in (None, "REJECTED", "SCORING_FAILED")),
            ("decision_listing", bool(promotion) and _strict_uuid(promotion.get("listing_id")) != listing_uuid),
            ("decision_property", bool(promotion) and _strict_uuid(promotion.get("property_id")) != property_uuid),
            ("decision_status", bool(promotion) and promotion.get("status") != "COMPLETED"),
            ("decision_type", bool(promotion) and promotion.get("decision_type") != "LEGACY_RECONCILED"),
            ("audit_record", bool(audit) and (
                audit.get("result") != "SUCCEEDED"
                or _strict_uuid(audit.get("decision_id")) != ids.get("promotion")
                or str(audit.get("event_sha256")).strip() != _candidate_audit_sha256(ids.get("audit"), candidate_uuid))),
            ("outbox_record", "outbox" in rows and (
                payload.get("candidate_site_id") != candidate_uuid
                or not _recorded_state(payload.get("status"), ALLOWED_CANDIDATE_STATUS_MAP))),
        ) if wrong]
        if not issues and owner_finding is None and not (
                _strict_uuid(promotion.get("intake_id")) == owner_uuid
                and _strict_uuid(binding.get("intake_id")) in (None, owner_uuid)):
            issues.append("decision_intake")
        if not issues and owner_finding is None:
            return None

        actual = {
            "candidate_site_id": candidate_uuid, "issues": issues,
            "source_listing_id": _raw_id_for_json(candidate.get("source_listing_id")),
            "candidate_property_id": _raw_id_for_json(candidate.get("property_id")),
            "candidate_promotion_decision_id": _raw_id_for_json(candidate.get("promotion_decision_id")),
            "candidate_status": candidate.get("status"),
            "decision_listing_id": _raw_id_for_json(promotion.get("listing_id")),
            "decision_property_id": _raw_id_for_json(promotion.get("property_id")),
            "decision_intake_id": _raw_id_for_json(promotion.get("intake_id")),
            "decision_status": promotion.get("status"), "decision_type": promotion.get("decision_type"),
            "audit_result": audit.get("result"), "outbox_status": payload.get("status"),
            "submitted_listing_id": submitted_listing_uuid,
        }
        target_ids = _valid_target_ids(candidate_uuid, *ids.values(), expected["intake_id"])
        if issues:
            return {"finding_type": "STATE_MAPPING_CONFLICT", "expected": expected, "actual": {
                **actual, **({"attribution": owner_finding["actual"]} if owner_finding else {})}, "target_ids": target_ids}
        return {**owner_finding, "actual": {**owner_finding["actual"], "existing_binding": actual},
                "target_ids": _valid_target_ids(*target_ids, *owner_finding["target_ids"])}

    def apply_schema(self) -> None:
        """Apply the ordered PostgreSQL upgrade schema if it doesn't exist."""
        is_sqlite = self._is_sqlite()
        exists = False
        if is_sqlite:
            res = self._execute("SELECT name FROM sqlite_master WHERE type='table' AND name='source_registry'")
            if not res:
                res = self._execute("SELECT name FROM sqlite_master WHERE type='table' AND name='intakes'")
            exists = len(res) > 0
        else:
            res = self._execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='intake' AND table_name='intakes'"
            )
            exists = len(res) > 0

        if not exists:
            logger.info("Applying Assisted Listing Intake schema upgrade steps...")
            if is_sqlite:
                for _name, sql in intake_schema.upgrade_statements():
                    self._execute_raw_sql(sql)
            else:
                intake_schema.apply_upgrade(self.db_conn.cursor().execute)
            logger.info("Schema applied successfully.")

        if hasattr(self.db_conn, "commit"):
            self.db_conn.commit()

    def _execute_raw_sql(self, sql: str) -> None:
        lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
        clean_sql = "\n".join(lines)
        statements = clean_sql.split(";")
        for stmt in statements:
            stmt = stmt.strip()
            if not stmt:
                continue
            # NOTE: match policy DDL statements only ("CREATE POLICY"/"DROP POLICY"),
            # not the bare word "POLICY" — enum values like 'POLICY_UNKNOWN' in CHECK
            # constraints must not knock out the CREATE TABLE statements on SQLite.
            if any(k in stmt for k in ["ROW LEVEL SECURITY", "CREATE POLICY", "DROP POLICY", "CREATE SCHEMA", "COMMENT ON", "DO $$", "DO $tenant_rls$", "tenant_tables regclass", "END LOOP", "END\n$tenant_rls$"]):
                continue
            if stmt.startswith("CREATE EXTENSION") or (stmt.startswith("ALTER TABLE") and ("ADD CONSTRAINT" in stmt or "DROP CONSTRAINT" in stmt)):
                continue
            if stmt.startswith("ALTER TABLE") and "ADD COLUMN IF NOT EXISTS" in stmt:
                # SQLite cannot parse IF NOT EXISTS / multi-action ALTERs, but the
                # patch columns (decision_type, migration_ref, outbox/job lease
                # fields, ...) are contract columns the backfill INSERTs rely on.
                # Translate to single-action ADD COLUMN statements instead of
                # dropping the whole patch.
                self._sqlite_add_columns(stmt)
                continue
            stmt = stmt.replace("timestamptz", "timestamp")
            stmt = stmt.replace("jsonb", "text")
            stmt = stmt.replace("DEFAULT gen_random_uuid()", "")
            stmt = stmt.replace("DEFAULT now()", "DEFAULT CURRENT_TIMESTAMP")
            stmt = stmt.replace("uuid PRIMARY KEY DEFAULT gen_random_uuid()", "uuid PRIMARY KEY")
            stmt = stmt.replace("uuid[]", "text")
            stmt = stmt.replace("text[]", "text")
            try:
                self._execute(stmt)
            except Exception as e:
                logger.debug("SQLite schema adjustment ignored statement: %s (Error: %s)", stmt, e)

    def _sqlite_add_columns(self, stmt: str) -> None:
        """Apply a (possibly multi-action) ``ADD COLUMN IF NOT EXISTS`` ALTER on SQLite.

        Splits the ALTER into single-action ``ADD COLUMN`` statements, strips
        CHECK clauses, and degrades NOT NULL / non-constant DEFAULT clauses
        that SQLite's ALTER cannot express. Duplicate-column errors are
        ignored so the migration stays idempotent.
        """
        import re

        header = re.match(r"ALTER TABLE\s+(\S+)", stmt)
        if not header:
            return
        table = header.group(1)
        for part in stmt.split("ADD COLUMN IF NOT EXISTS")[1:]:
            # Trim to the current action: cut at the first comma outside parens.
            depth = 0
            column_def = part
            for idx, char in enumerate(part):
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                elif char == "," and depth == 0:
                    column_def = part[:idx]
                    break
            column_def = re.sub(r"CHECK\s*\([^()]*(?:\([^()]*\)[^()]*)*\)", "", column_def).strip().rstrip(",;").strip()
            attempts = [
                column_def,
                re.sub(r"\bNOT NULL\b", "", column_def).strip(),
                re.sub(r"\bDEFAULT\b.*$", "", re.sub(r"\bNOT NULL\b", "", column_def)).strip(),
            ]
            for candidate in attempts:
                try:
                    self._execute(f"ALTER TABLE {table} ADD COLUMN {candidate}")
                    break
                except Exception as exc:  # noqa: BLE001 - degrade until SQLite accepts
                    if "duplicate column" in str(exc).lower():
                        break

    def rollback_schema(self) -> None:
        """Drop the upgrade schemas (only for clean test sandbox tear-down)."""
        is_sqlite = self._is_sqlite()
        if is_sqlite:
            for table in reversed(intake_schema.TENANT_TABLES + intake_schema.NON_TENANT_TABLES):
                self._execute(f"DROP TABLE IF EXISTS {table}")
        else:
            intake_schema.apply_downgrade(self.db_conn.cursor().execute)

    def rollback_migration(self, migration_ref: str | None = None, tenant_id: str | None = None,
                           *, isolated_copy: bool = False) -> int:
        """Remove only unchanged target copies owned by this recorded batch.

        Mapping and reconciliation history, reused/native rows and audit remain.
        A missing manifest or any changed/held/referenced target stops the same
        transaction; rollback never reconstructs ownership from a live Intake.
        """
        # The original release drill proves copy isolation before this low-level
        # cleanup call. This is not the runbook §5.2 live rollback controller.
        if isolated_copy is not True:
            raise ValueError("MIGRATION_ISOLATED_COPY_REQUIRED")
        if not tenant_id:
            raise ValueError("MIGRATION_EXPLICIT_TENANT_REQUIRED")
        tenant = str(uuid.UUID(tenant_id))
        reference = migration_ref or self.migration_ref
        deleted = 0
        try:
            proofs = [p for p in self._mapping_proofs(tenant, reference, lock=True)
                      if p["actual"].get("rollback_disposition") != "ROLLED_BACK"]
            if not proofs:
                self.db_conn.commit()
                return 0
            owned = {}
            for proof in proofs:
                for entry in proof["expected"]["mapping_manifest"]["entries"]:
                    if not entry["created"] or entry["namespace"] == "audit":
                        continue
                    key = (entry["target_table"], entry["target_column"], entry["target_id"])
                    if key in owned and owned[key]["created_row_sha256"] != entry["created_row_sha256"]:
                        raise ValueError("MIGRATION_MAPPING_OWNERSHIP_CONFLICT")
                    owned[key] = entry
            if owned:
                # This owner cleans the original migration-only surrogate.
                # Runtime backups belong to the original restore controller;
                # do not recreate its replay/event/identity-plan parser here.
                runtime = (self._execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                    "name IN ('durable_documents','durable_jobs','durable_outbox_events') LIMIT 1")
                    if self._is_sqlite() else self._execute("SELECT 1 FROM pg_namespace WHERE nspname='odp_runtime'"))
                if runtime:
                    raise ValueError("MIGRATION_UNSUPPORTED_RUNTIME_COPY")
                for table in ("workflow.jobs", "identity.match_decisions", "workflow.idempotency_records"):
                    if self._execute(f"SELECT 1 FROM {table} WHERE tenant_id=%s LIMIT 1", (tenant,), tenant_id=tenant):
                        raise ValueError("MIGRATION_UNSUPPORTED_NATIVE_HISTORY_IN_COPY")
                owned_events = {entry["target_id"] for entry in owned.values() if entry["namespace"] == "outbox"}
                owned_candidates = {entry["target_id"] for entry in owned.values() if entry["namespace"] == "candidate"}
                for event in self._execute("SELECT outbox_event_id,event_type,aggregate_type,aggregate_id,payload "
                        "FROM workflow.outbox_events WHERE tenant_id=%s", (tenant,), tenant_id=tenant):
                    if str(event["outbox_event_id"]) in owned_events:
                        continue
                    if event["event_type"] != "CandidateSitePromoted" or event["aggregate_type"] != "CandidateSite":
                        raise ValueError("MIGRATION_UNSUPPORTED_NATIVE_HISTORY_IN_COPY")
                    payload = event["payload"]
                    if self._is_sqlite() and isinstance(payload, str):
                        payload = json.loads(payload)
                    if (not isinstance(payload, dict) or set(payload) != {"candidate_site_id", "status"}
                            or payload["candidate_site_id"] != str(event["aggregate_id"])
                            or not isinstance(payload["status"], str) or not payload["status"].strip()):
                        raise ValueError("MIGRATION_UNSUPPORTED_NATIVE_HISTORY_IN_COPY")
                    if (str(event["aggregate_id"]) in owned_candidates
                            or payload.get("candidate_site_id") in owned_candidates):
                        raise ValueError("MIGRATION_COPY_TARGET_HAS_UNOWNED_EVENT")
            suffix = "" if self._is_sqlite() else " FOR UPDATE"
            for (table, column, target), entry in sorted(owned.items()):
                rows = self._execute(f"SELECT * FROM {table} WHERE {column}=%s AND tenant_id=%s" + suffix,
                    (target, tenant), tenant_id=tenant)
                if (len(rows) != 1 or _mapping_row_sha256(rows[0])
                        != entry["created_row_sha256"]):
                    raise ValueError("MIGRATION_ROLLBACK_TARGET_CHANGED_OR_MISSING")
                if rows[0].get("legal_hold") or self._execute(
                    "SELECT legal_hold_id FROM audit.legal_holds WHERE tenant_id=%s AND subject_id=%s "
                    "AND subject_type IN (%s,%s) AND released_at IS NULL LIMIT 1",
                    (tenant, target, entry["namespace"], column.removesuffix("_id")), tenant_id=tenant,
                ):
                    raise ValueError("MIGRATION_ROLLBACK_LEGAL_HOLD")
            # A different active batch may have reused these same real targets.
            # Read its actual versioned receipt; never erase another batch's copy.
            other_refs = self._execute(
                "SELECT DISTINCT migration_id FROM workflow.reconciliation_findings WHERE tenant_id=%s "
                "AND migration_id<>%s AND severity='INFO' AND source_id LIKE 'PROOF-%%'",
                (tenant, reference), tenant_id=tenant,
            )
            for other in other_refs:
                for proof in self._mapping_proofs(tenant, other["migration_id"]):
                    if proof["actual"].get("rollback_disposition") == "ROLLED_BACK":
                        continue
                    for entry in proof["expected"]["mapping_manifest"]["entries"]:
                        if (entry["target_table"], entry["target_column"], entry["target_id"]) in owned:
                            raise ValueError("MIGRATION_MAPPING_TARGET_REUSED_BY_OTHER_BATCH")
            # Break only pointers in our own unchanged copies, then follow the
            # original FK order. External references still fail atomically.
            for (table, _column, target), _entry in owned.items():
                if table == "intake.intakes":
                    self._execute("UPDATE intake.intakes SET resolved_listing_id=NULL WHERE intake_id=%s AND tenant_id=%s",
                        (target, tenant), tenant_id=tenant)
                elif table == "expansion.listings":
                    self._execute("UPDATE expansion.listings SET current_revision_id=NULL,current_observation_id=NULL "
                        "WHERE listing_id=%s AND tenant_id=%s", (target, tenant), tenant_id=tenant)
                elif table == "expansion.promotion_decisions":
                    self._execute("UPDATE expansion.promotion_decisions SET candidate_site_id=NULL "
                        "WHERE promotion_decision_id=%s AND tenant_id=%s", (target, tenant), tenant_id=tenant)
            order = ("workflow.outbox_events", "expansion.candidate_sites", "identity.property_redirects",
                "expansion.promotion_decisions", "identity.match_candidates", "identity.match_cases",
                "intake.human_corrections", "identity.source_identity_edges", "expansion.listing_observations",
                "expansion.listing_revisions", "expansion.listings", "intake.parser_runs",
                "intake.source_snapshots", "intake.intake_stage_transitions", "intake.intakes", "identity.properties")
            for table in order:
                for (owned_table, column, target), _entry in sorted(owned.items()):
                    if owned_table == table:
                        deleted += self._execute_count(f"DELETE FROM {table} WHERE {column}=%s AND tenant_id=%s",
                            (target, tenant), tenant_id=tenant)
            at = datetime.now(UTC).isoformat()
            for proof in proofs:
                actual = {**proof["actual"], "rollback_disposition": "ROLLED_BACK", "rolled_back_at": at}
                self._execute("UPDATE workflow.reconciliation_findings SET actual=%s,version=version+1 "
                    "WHERE finding_id=%s AND tenant_id=%s AND migration_id=%s",
                    (json.dumps(actual), proof["finding_id"], tenant, reference), tenant_id=tenant)
            self.db_conn.commit()
            self._expected_counts.pop(tenant, None)
            self._expected_checksums.pop(tenant, None)
            return deleted
        except Exception:
            self.db_conn.rollback()
            raise

    def _has_source_freshness_columns(self) -> bool:
        """Whether 000041 ran here; if not, 000042 fills the row after it does."""
        if self._is_sqlite():
            return False  # The staging surrogate installs no Alembic migration.
        return len(self._execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass('intake.source_registry') "
            "AND NOT attisdropped AND attname IN ('freshness_policy_version', 'freshness_max_age_seconds')"
        )) == 2

    def register_sources_and_parsers(
        self,
        sources: list[tuple[str, str, str, list[str]]] | None = None,
        parser_release: dict[str, Any] | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Register provenance and return only the caller's matching registry release."""
        default_sources = [
            ("SRC-591", "591 licensed broker intake", "APPROVED_RETRIEVAL", ["591.com.tw"]),
            ("SRC-BROKER", "Broker confirmation", "ASSISTED_ENTRY_ONLY", []),
        ]
        target_sources = sources or default_sources

        for src_id, name, mode, hosts in target_sources:
            check_sql = "SELECT source_id FROM intake.source_registry WHERE source_id = %s"
            if not self._execute(check_sql, (src_id,)):
                columns = ["source_id", "display_name", "retrieval_mode", "canonicalization_rule_version",
                           "allowed_hosts", "policy_owner_subject_id", "version"]
                hosts_val = json.dumps(hosts) if self._is_sqlite() else hosts
                values = [src_id, name, mode, "v1.0", hosts_val, ensure_uuid("system"), 1]
                if src_id in SOURCE_FRESHNESS_MAX_AGE_SECONDS and self._has_source_freshness_columns():
                    columns += ["freshness_policy_version", "freshness_max_age_seconds"]
                    values += [SOURCE_FRESHNESS_POLICY_VERSION, SOURCE_FRESHNESS_MAX_AGE_SECONDS[src_id]]
                self._execute(
                    f"INSERT INTO intake.source_registry ({', '.join(columns)}) "  # nosec B608: fixed column names; every value is bound
                    f"VALUES ({', '.join(['%s'] * len(columns))})",
                    tuple(values),
                )

        if not parser_release:
            if tenant_id:
                self._create_finding(
                    tenant_id=ensure_uuid(tenant_id),
                    source_kind="schema",
                    source_id="parser_release",
                    target_ids=[],
                    finding_type="MISSING_EVIDENCE",
                    severity="WARNING",
                    expected={"parser_release": "dict with artifact_uri and artifact_sha256"},
                    actual={"parser_release": None},
                )
            return

        sem_ver = get_val(parser_release, "semantic_version")
        art_uri = get_val(parser_release, "artifact_uri")
        art_sha = get_val(parser_release, "artifact_sha256")

        required_parser_facts = ("source_id", "semantic_version", "package_name", "input_schema_version",
                                 "output_schema_version", "test_corpus_version", "validation_status")
        if (not _artifact_uri(art_uri) or not isinstance(art_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", art_sha)
                or not all(isinstance(get_val(parser_release, key), str) and get_val(parser_release, key).strip()
                           for key in required_parser_facts)):
            if tenant_id:
                self._create_finding(
                    tenant_id=ensure_uuid(tenant_id),
                    source_kind="schema",
                    source_id=sem_ver or "unknown-parser",
                    target_ids=[],
                    finding_type="MISSING_EVIDENCE",
                    severity="BLOCKING",
                    expected={"artifact_uri": "non-empty URI", "artifact_sha256": "64-char sha256",
                              "required_parser_facts": required_parser_facts},
                    actual={"artifact_uri": art_uri, "artifact_sha256": art_sha},
                )
            return

        parser_source = get_val(parser_release, "source_id")
        check_parser = "SELECT * FROM intake.parser_releases WHERE semantic_version = %s AND source_id = %s"
        if not self._execute(check_parser, (sem_ver, parser_source)):
            insert_parser = """
                INSERT INTO intake.parser_releases (
                    parser_release_id, source_id, package_name, semantic_version,
                    input_schema_version, output_schema_version, artifact_uri,
                    artifact_sha256, test_corpus_version, validation_status, version
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            parser_id = ensure_uuid(get_val(parser_release, "parser_release_id") or f"parser-{parser_source}-{sem_ver}")
            val_status = get_val(parser_release, "validation_status")
            pkg_name = get_val(parser_release, "package_name")
            src_id = parser_source

            self._execute(
                insert_parser,
                (
                    parser_id,
                    src_id,
                    pkg_name,
                    sem_ver,
                    get_val(parser_release, "input_schema_version"),
                    get_val(parser_release, "output_schema_version"),
                    art_uri,
                    art_sha,
                    get_val(parser_release, "test_corpus_version"),
                    val_status,
                    1,
                ),
            )

        registered = self._execute(check_parser, (sem_ver, parser_source))[0]
        provenance_fields = (*required_parser_facts, "artifact_uri", "artifact_sha256")
        conflicts = [key for key in provenance_fields if registered[key] != get_val(parser_release, key)]
        supplied_id = get_val(parser_release, "parser_release_id")
        if supplied_id and str(registered["parser_release_id"]) != ensure_uuid(supplied_id):
            conflicts.append("parser_release_id")
        if conflicts:
            if tenant_id:
                self._create_finding(
                    tenant_id=ensure_uuid(tenant_id), source_kind="parser_release",
                    source_id=sem_ver, target_ids=[], finding_type="MISSING_EVIDENCE",
                    severity="BLOCKING", expected={"matching_registered_provenance": True},
                    actual={"conflicting_fields": conflicts},
                )
            return None
        return registered

    def backfill(
        self,
        legacy_intakes: list[dict[str, Any]],
        legacy_listings: list[Any],
        legacy_candidates: list[Any],
        dry_run: bool = False,
        resume: bool = False,
        tenant_id: str | None = None,
        source_id: str | None = None,
        month: str | None = None,
        sources: list[tuple[str, str, str, list[str]]] | None = None,
        parser_release: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Perform the staging backfill. Returns count proofs and reconciliation report."""
        self.apply_schema()
        # A finding still needs an explicit valid partition when source scope is invalid.
        # Never hash an invalid tenant string into a different tenant identity.
        target_tenant = str(uuid.UUID(tenant_id)) if tenant_id else None
        normalized_inputs = [_normalize_intake(row) for row in legacy_intakes]
        input_tenants = {str(uuid.UUID(row["tenantId"])) for row, errors in normalized_inputs if "tenantId" not in errors}
        if target_tenant is None:
            if len(input_tenants) != 1 or any("tenantId" in errors for _, errors in normalized_inputs):
                raise ValueError("An explicit valid tenant partition is required")
            target_tenant = input_tenants.pop()
        submitted_intakes, legacy_intakes = legacy_intakes, []
        try:
            self._begin_mapping(target_tenant)
            registered_parser = self.register_sources_and_parsers(
                sources=sources, parser_release=parser_release, tenant_id=target_tenant,
            )

            reconciled_count = 0
            skipped_count = 0
            tally = {"findings": 0, "quarantined": 0}
            dispositions: dict[str, dict[str, list[str]]] = {kind: {} for kind in RECORD_NAMESPACES}
            creators = self._creator_records(target_tenant)
            recorded = self._load_intake_evidence(target_tenant, creators)["persisted"]
            migrated_claims: dict[str, dict[str, Any]] = {}
            unmigrated_claims: dict[str, dict[str, Any]] = {}
            mapped_listings: set[str] = set()

            def settle(kind: str, key: str, outcome: str) -> None:
                dispositions[kind].setdefault(key, []).append(outcome)

            def report(**finding: Any) -> None:
                tally["findings"] += 1
                self._create_finding(tenant_id=target_tenant, **finding)

            def quarantine(kind: str, key: str, *, severity: str = "BLOCKING", target_ids: Any = (), **finding: Any) -> None:
                settle(kind, key, "quarantined")
                tally["quarantined"] += 1
                report(severity=severity, target_ids=list(target_ids), **finding)

            for original, (row, errors) in zip(submitted_intakes, normalized_inputs, strict=True):
                # Exclude only on unambiguous scope, before saving unrelated history
                # failures into this tenant's findings. Missing/conflicting scope
                # still fails closed rather than being hidden by a source filter.
                foreign_tenant = "tenantId" not in errors and str(uuid.UUID(row["tenantId"])) != target_tenant
                key = _record_key(target_tenant, "intakes", original, row.get("id"), foreign=foreign_tenant)
                if foreign_tenant:
                    settle("intakes", key, "excluded")
                elif _source_partition_excluded(source_id, row.get("sourceId"), errors) and not (
                        key in recorded and source_id in recorded[key]["claim"]["sources"]):
                    # Known but not loaded here: its claim still competes for its Listing.
                    settle("intakes", key, "excluded")
                    unmigrated_claims[key] = _attribution_claim(_intake_source_history(row, target_tenant))
                elif errors:
                    quarantine(
                        "intakes", key, source_kind="legacy_intake", source_id=str(row.get("id") or "unknown-intake"),
                        finding_type="INVALID_SCOPE" if "INVALID_SCOPE" in errors.values() else next(iter(errors.values())),
                        expected={"valid_source_history_and_scope": True},
                        actual={"invalid_fields": errors, "source_history": _intake_source_history(row, target_tenant)},
                    )
                else:
                    legacy_intakes.append(row)

            # Normalize the two legacy resource forms once, before either can
            # contribute address/source facts to another record's pre-pass.
            listing_to_address: dict[str, Any] = {}
            listing_owners: dict[str, tuple[Any, str]] = {}
            scoped_listings: list[tuple[Any, Any, str, str]] = []
            scoped_candidates: list[tuple[Any, Any, str | None, str]] = []

            for kind, records in (("listings", legacy_listings), ("candidates", legacy_candidates)):
                for record in records:
                    is_listing = kind == "listings"
                    listing = record if is_listing else get_val(record, "listing")
                    candidate = None if is_listing else get_val(record, "candidate_site")
                    address = None if is_listing else get_val(record, "address")
                    resource_source, foreign, errors = _legacy_resource_scope(
                        target_tenant, *((record,) if is_listing else (record, listing, candidate, address)),
                    )
                    contradiction: dict[str, Any] = {}
                    record_id = (get_val(listing, "listing_id") or get_val(listing, "id")) if is_listing else (
                        get_val(candidate, "candidate_site_id") or get_val(record, "id")
                    )
                    key = _record_key(target_tenant, kind, record, record_id, foreign=foreign)
                    if foreign:
                        settle(kind, key, "excluded")
                        continue
                    listing_refs = [get_val(listing, "listing_id"), get_val(listing, "id")]
                    address_refs = [get_val(listing, name) for name in ("address_id", "addressId") if get_val(listing, name)]
                    if not is_listing:
                        listing_refs.extend((get_val(candidate, "listing_id"), get_val(record, "listingId")))
                        address_refs.extend(get_val(item, name) for item, name in (
                            (candidate, "address_id"), (candidate, "addressId"),
                            (address, "address_id"), (address, "id"),
                        ) if get_val(item, name))
                    listing_refs = [value for value in listing_refs if value]
                    if not isinstance(record_id, str) or not record_id.strip() or not listing_refs:
                        errors["id"] = "MISSING_EVIDENCE"
                    if not listing_refs or any(not isinstance(ref, str) or not ref.strip() for ref in listing_refs):
                        errors["listingId"] = "MISSING_EVIDENCE"
                    elif len({ensure_uuid(value, tenant_id=target_tenant, namespace="listing", preserve_uuid=False) for value in listing_refs}) > 1:
                        errors["listingId"] = "STATE_MAPPING_CONFLICT"
                    listing_id = listing_refs[0] if listing_refs else None
                    if is_listing:
                        if resource_source is None:
                            errors.setdefault("sourceId", "MISSING_EVIDENCE")
                    else:
                        owner = (listing_owners.get(self._map_key("listing", listing_id))
                                 if "listingId" not in errors else None)
                        owner_source = owner[1] if owner is not None else None
                        if owner is not None:
                            address_refs.extend(get_val(owner[0], name) for name in ("address_id", "addressId") if get_val(owner[0], name))
                        if resource_source is not None and owner_source is not None and resource_source != owner_source:
                            errors["sourceId"] = "STATE_MAPPING_CONFLICT"
                        if resource_source is None:
                            resource_source = owner_source
                    # A supplied origin cannot hide a conflicting saved owner by
                    # calling itself out-of-source. Resolve scope before domain
                    # checks (including month), using only the exact tenant/key.
                    # The later mutation/resume read remains a separate boundary:
                    # it also sees Listings created by this same backfill.
                    if listing_id and "listingId" not in errors and "INVALID_SCOPE" not in errors.values():
                        saved_owner = self._execute(
                            "SELECT source_id FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                            (self._map_key("listing", listing_id), target_tenant), tenant_id=target_tenant,
                        )
                        if saved_owner:
                            saved_source = saved_owner[0]["source_id"]
                            if resource_source is not None and resource_source != saved_source:
                                errors["sourceId"] = "STATE_MAPPING_CONFLICT"
                            elif not is_listing and resource_source is None:
                                resource_source = saved_source
                        # The receipt, not the current row, says which source owned it.
                        listing_uuid = self._map_key("listing", listing_id)
                        original_listing = creators["created"].get(("listing", listing_uuid))
                        if original_listing is not None and {
                                original_listing["target_source_id"],
                                resource_source or original_listing["target_source_id"],
                                *(row["source_id"] for row in saved_owner)} != {original_listing["target_source_id"]}:
                            errors["sourceId"] = "STATE_MAPPING_CONFLICT"
                        if not is_listing and isinstance(record_id, str) and ("candidate", key) in creators["created"]:
                            recorded_listing = self._recorded_listing(target_tenant, key, creators)
                            if recorded_listing != listing_uuid:
                                errors["listingId"] = "STATE_MAPPING_CONFLICT"
                                contradiction = {"recorded_listing_id": recorded_listing, "submitted_listing_id": listing_uuid}
                    if (any(not isinstance(value, str) or not value.strip() for value in address_refs)
                            or len(set(address_refs)) > 1):
                        errors["addressId"] = "STATE_MAPPING_CONFLICT"
                    if is_listing and resource_source is not None and not any(
                        key in errors for key in ("id", "listingId", "sourceId", "tenantId")
                    ):
                        previous = listing_owners.get(self._map_key("listing", listing_id))
                        if previous is not None:
                            if previous[1] != resource_source:
                                raise ValueError("Conflicting legacy Listing source ownership")
                            previous_address_refs = [get_val(previous[0], name) for name in ("address_id", "addressId")
                                                     if get_val(previous[0], name)]
                            if len(set((*previous_address_refs, *address_refs))) > 1:
                                raise ValueError("Conflicting legacy Listing address ownership")
                        # Preserve the first recorded owner instead of selecting
                        # the last duplicate. Unrelated domain errors can still be
                        # excluded together with this proven source's Candidate.
                        listing_owners.setdefault(self._map_key("listing", listing_id), (record, resource_source))
                    excluded_source = _source_partition_excluded(source_id, resource_source, errors)
                    if excluded_source:
                        settle(kind, key, "excluded")
                        continue
                    if not errors and resource_source is not None and not self._execute(
                        "SELECT source_id FROM intake.source_registry WHERE source_id = %s", (resource_source,),
                    ):
                        errors["sourceId"] = "MISSING_EVIDENCE"
                    if errors:
                        quarantine(
                            kind, key, source_kind=f"legacy_{kind[:-1]}", source_id=str(record_id or "unknown-resource"),
                            finding_type="INVALID_SCOPE" if "INVALID_SCOPE" in errors.values() else next(iter(errors.values())),
                            expected={"consistent_recorded_scope_and_owner": True},
                            actual={"invalid_fields": errors, **contradiction},
                        )
                        continue
                    if is_listing:
                        scoped_listings.append((record, record_id, resource_source, key))
                    else:
                        scoped_candidates.append((record, listing_id, resource_source, key))

            for draft, lst_id, _, _ in scoped_candidates:
                addr = get_val(draft, "address")
                if lst_id and addr:
                    listing_to_address[self._map_key("listing", lst_id)] = addr

            # A record's partition month is its original Intake's, also when a resume
            # submits only the Listing or Candidate. A later submission cannot move
            # an already migrated record into another month.
            claimed_months: dict[str, set[str]] = {
                listing_id: set(months) for listing_id, months in creators["months"]["listings"].items()}
            bound_intakes = [(binding["listing_id"], binding["intake_id"]) for binding in creators["bindings"].values()]
            for listing_id, intake_id in (*((item["explicit"], key) for key, item in recorded.items()), *bound_intakes):
                item = recorded.get(intake_id)
                if listing_id and item and item["month"]:
                    claimed_months.setdefault(listing_id, set()).add(item["month"])

            def record_months(kind: str, record_uuid: str, listing_uuid: str, own_date: Any) -> list[str]:
                claimed = claimed_months.get(listing_uuid, set())
                if (kind[:-1], record_uuid) in creators["created"]:
                    return sorted(creators["months"][kind].get(record_uuid) or claimed)
                own_month = _partition_month(own_date)
                return sorted({*claimed, *([own_month] if own_month else [])})

            intake_address_candidates: dict[str, list[tuple[str, dict[str, Any]]]] = {}
            newly_created_resolved_listings: dict[str, str] = {}
            for intake in legacy_intakes:
                target_info = _extract_intake_target(intake, target_tenant)
                lst_uuid = target_info["declared_target_uuid"]
                i_month = _partition_month(intake["submittedAt"])
                if (not target_info["is_explicit_resolved"] or not self._source_registered(intake["sourceId"])
                        or month not in (None, i_month)):
                    continue
                claimed_months.setdefault(lst_uuid, set()).add(i_month)
                # A match target may belong to another source. Its observation
                # cannot redefine the existing Listing's own source identity.
                parsed = intake.get("parsedFields")
                if isinstance(parsed, dict) and parsed.get("address"):
                    intake_address_candidates.setdefault(lst_uuid, []).append((
                        ensure_uuid(intake["id"], tenant_id=target_tenant, namespace="intake", preserve_uuid=False),
                        {"normalized_address": parsed.get("address"), "raw_address": parsed.get("address"),
                         "latitude": parsed.get("latitude"), "longitude": parsed.get("longitude")},
                    ))
            for lst_uuid, candidates in intake_address_candidates.items():
                if lst_uuid not in listing_to_address:
                    listing_to_address[lst_uuid] = min(candidates, key=lambda item: item[0])[1]

            candidate_bindings: dict[str, dict[str, Any]] = {}
            listing_months: dict[str, list[str]] = {}

            # 1. Backfill Intakes
            for legacy_intake in legacy_intakes:
                l_id = legacy_intake.get("id")
                i_tenant = str(uuid.UUID(legacy_intake["tenantId"]))
                i_source = legacy_intake["sourceId"]
                i_date_str = legacy_intake["submittedAt"]
                i_month = _partition_month(i_date_str)
                target_info = _extract_intake_target(legacy_intake, i_tenant)
                record_key = _record_key(i_tenant, "intakes", legacy_intake, l_id)
                claim = _attribution_claim(_intake_source_history(legacy_intake, i_tenant))
                existing = recorded.get(record_key)

                if not self._source_registered(i_source):
                    quarantine(
                        "intakes", record_key, source_kind="legacy_intake", source_id=l_id,
                        finding_type="MISSING_EVIDENCE", expected={"registered_source": True},
                        actual={"source_id": i_source, "source_history": _intake_source_history(legacy_intake, i_tenant)},
                    )
                    continue
                issues = [f"submitted_{name}_differs" for name in (
                    _claim_differences(existing["claim"], claim) if existing else [])]
                if existing and target_info["is_explicit_resolved"] and (
                        existing["targets"] - {target_info["declared_target_uuid"]}) and "submitted_target_differs" not in issues:
                    issues.append("submitted_target_differs")
                if month and i_month != month and not (issues and existing["month"] == month):
                    if not issues:
                        unmigrated_claims[record_key] = claim
                    quarantine(
                        "intakes", record_key, source_kind="snapshot", source_id=l_id, finding_type="INVALID_SCOPE",
                        severity="WARNING", expected={"month_partition": month},
                        actual={"month_partition": i_month,
                                "source_history": _intake_source_history(legacy_intake, i_tenant)},
                    )
                    continue

                intake_uuid = self._map_key("intake", l_id)
                conflict = self._mapping_conflict("intake", l_id)
                if conflict == "target_missing" or (conflict and not resume):
                    self._mapping_reported.add(("intake", l_id))
                    quarantine(
                        "intakes", record_key, source_kind="legacy_intake", source_id=l_id, target_ids=[intake_uuid],
                        finding_type="STATE_MAPPING_CONFLICT", expected={"original_target_unchanged": True},
                        actual={"issues": [conflict]},
                    )
                    continue

                if existing is not None and (resume or issues):
                    # The stored original must still hold, and still be what was submitted.
                    issues = [*existing["drift"], *issues]
                    if issues:
                        self._mapping_reported.add(("intake", l_id))
                        quarantine(
                            "intakes", record_key, source_kind="legacy_intake", source_id=l_id,
                            target_ids=[intake_uuid], finding_type="STATE_MAPPING_CONFLICT",
                            expected={"original": existing["claim"]}, actual={"issues": issues, "submitted": claim},
                        )
                        continue
                    self._accept_mapping("intake", l_id)
                    skipped_count += 1
                    migrated_claims[intake_uuid] = claim
                    settle("intakes", record_key, "mapped")
                    continue

                self._execute("SELECT 1", tenant_id=i_tenant)

                url = legacy_intake.get("originalUrl")
                canon_url = legacy_intake.get("canonicalUrl")
                canon_url_sha = hashlib.sha256(canon_url.encode()).hexdigest() if canon_url else None
                stage = legacy_intake["stage"]
                source_policy = legacy_intake.get("sourcePolicyState") or legacy_intake.get("source_policy_state") or "POLICY_UNKNOWN"
                sub_time = i_date_str
                migration_time = datetime.now(UTC).isoformat()

                if not url:
                    report(
                        source_kind="legacy_listing",
                        source_id=l_id,
                        target_ids=[intake_uuid],
                        finding_type="MISSING_EVIDENCE",
                        severity="WARNING",
                        expected={"originalUrl": "non-empty string"},
                        actual={"originalUrl": None},
                    )

                insert_intake_sql = """
                    INSERT INTO intake.intakes (
                        intake_id, tenant_id, heat_zone_id, submitter_subject_id,
                        intake_method, original_url, canonical_url, canonical_url_sha256,
                        source_id, source_policy_state, processing_state, resolved_listing_id,
                        correlation_id, version, submitted_at, last_transition_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """
                self._execute(
                    insert_intake_sql,
                    (
                        intake_uuid,
                        i_tenant,
                        ensure_uuid(legacy_intake.get("heatZoneId") or legacy_intake.get("heat_zone_id")),
                        str(uuid.UUID(legacy_intake["submittedBy"])),
                        legacy_intake["intakeMethod"],
                        url,
                        canon_url,
                        canon_url_sha,
                        i_source,
                        source_policy,
                        stage,
                        None,
                        ensure_uuid(legacy_intake.get("correlationId") or f"corr-{l_id}", tenant_id=i_tenant, namespace="correlation"),
                        1,
                        sub_time,
                        migration_time,
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("intake", l_id),
                )
                self._execute(
                    "UPDATE intake.intakes SET brand_id = %s, region_id = %s, assigned_area_id = %s WHERE intake_id = %s AND tenant_id = %s",
                    (legacy_intake.get("brandId"), legacy_intake.get("regionId"), legacy_intake.get("assignedAreaId"), intake_uuid, i_tenant),
                    tenant_id=i_tenant,
                )

                corr_id = ensure_uuid(legacy_intake.get("correlationId") or f"corr-{l_id}", tenant_id=i_tenant, namespace="correlation")
                insert_trans_sql = """
                    INSERT INTO intake.intake_stage_transitions (
                        transition_id, tenant_id, intake_id, sequence_no, from_state,
                        to_state, actor_subject_id, service_principal, permission, resulting_version, correlation_id, reason_code,
                        reason_text, occurred_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """
                self._execute(
                    insert_trans_sql,
                    (
                        self._map_key("transition", l_id),
                        i_tenant,
                        intake_uuid,
                        1,
                        None,
                        stage,
                        ensure_uuid("system"),
                        "migration_worker",
                        "intake:backfill",
                        1,
                        corr_id,
                        self.migration_ref,
                        json.dumps({
                            "source_history": _intake_source_history(legacy_intake, i_tenant),
                            "target_version": 1,
                            "execution_actor": "migration_worker",
                        }),
                        migration_time,
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("transition", l_id),
                )
                if target_info["is_explicit_resolved"] and target_info["declared_target_uuid"]:
                    newly_created_resolved_listings[intake_uuid] = target_info["declared_target_uuid"]

                snap_id = self._map_key("snapshot", legacy_intake.get("snapshotId") or l_id)
                raw_uri = legacy_intake.get("rawObjectUri") or legacy_intake.get("raw_object_uri")
                snap_sha = legacy_intake.get("rawSnapshotSha256")

                raw_snap = legacy_intake.get("rawSnapshot")
                raw_snap_bytes = b""
                if isinstance(raw_snap, bytes):
                    raw_snap_bytes = raw_snap
                elif isinstance(raw_snap, str):
                    raw_snap_bytes = raw_snap.encode("utf-8") if raw_snap.strip() else b""
                elif isinstance(raw_snap, dict) and raw_snap:
                    raw_snap_bytes = json.dumps(raw_snap, sort_keys=True, ensure_ascii=False).encode("utf-8")
                computed_sha = hashlib.sha256(raw_snap_bytes).hexdigest()
                checksum_conflict = snap_sha is not None and (
                    not isinstance(snap_sha, str) or snap_sha.lower() != computed_sha
                )
                snapshot_valid = (
                    bool(raw_snap_bytes) and _artifact_uri(raw_uri) and not checksum_conflict
                    and (urlsplit(raw_uri).scheme != "gs" or (
                        type(legacy_intake.get("objectGeneration")) is int and legacy_intake["objectGeneration"] > 0
                    ))
                    and _historical_time(legacy_intake.get("capturedAt"))
                    and _historical_time(legacy_intake.get("observedAt"))
                    and _recorded_state(legacy_intake.get("captureMethod"), {"SERVER_RETRIEVAL", "OPERATOR_UPLOAD", "APPROVED_FEED", "MANUAL_ENTRY"})
                    and all(isinstance(legacy_intake.get(key), str) and legacy_intake[key].strip()
                            for key in ("mediaType", "retentionClass", "encryptionKeyRef"))
                )
                if not snapshot_valid:
                    report(
                        source_kind="snapshot", source_id=l_id,
                        target_ids=[intake_uuid],
                        finding_type="CHECKSUM_MISMATCH" if checksum_conflict else "MISSING_EVIDENCE",
                        severity="BLOCKING", expected={"raw_evidence_and_provenance": True},
                        actual={"raw_evidence_present": bool(raw_snap_bytes), "rawObjectUri": raw_uri,
                                "declared_sha256": snap_sha, "computed_sha256": computed_sha if raw_snap_bytes else None},
                    )

                if snapshot_valid:
                    final_sha = computed_sha

                    insert_snap_sql = """
                        INSERT INTO intake.source_snapshots (
                            source_snapshot_id, tenant_id, intake_id, source_id,
                            original_url, canonical_url, raw_object_uri, content_sha256,
                            media_type, byte_length, captured_at, observed_at,
                            capture_method, retention_class, encryption_key_ref, version, object_generation, residency_mode
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """
                    self._execute(
                        insert_snap_sql,
                        (
                            snap_id,
                            i_tenant,
                            intake_uuid,
                            i_source,
                            url,
                            canon_url,
                            raw_uri,
                            final_sha,
                            legacy_intake["mediaType"],
                            len(raw_snap_bytes),
                            legacy_intake["capturedAt"],
                            legacy_intake["observedAt"],
                            legacy_intake["captureMethod"],
                            legacy_intake["retentionClass"],
                            legacy_intake["encryptionKeyRef"],
                            1,
                            legacy_intake.get("objectGeneration"),
                            legacy_intake.get("residencyMode") or "TW_ONLY",
                        ),
                        tenant_id=i_tenant,
                        created_mapping=("snapshot", legacy_intake.get("snapshotId") or l_id),
                    )

                    if legacy_intake.get("parsedFields"):
                        # Use only the complete provenance accepted at registration;
                        # never substitute an older release found by intake aliases.
                        if (isinstance(legacy_intake["parsedFields"], dict)
                                and legacy_intake.get("parserRunStatus") == "SUCCEEDED"
                                and registered_parser
                                and registered_parser["source_id"] == i_source
                                and registered_parser["semantic_version"] == legacy_intake.get("parserVersion")
                                and registered_parser["validation_status"] in {"VALIDATED", "CANARY", "PRODUCTION", "DEPRECATED", "ROLLED_BACK"}):
                            parser_rel_id = registered_parser["parser_release_id"]
                            parsed_fields = legacy_intake["parsedFields"]
                            insert_parser_run_sql = """
                                INSERT INTO intake.parser_runs (
                                    parser_run_id, tenant_id, intake_id, source_snapshot_id,
                                    parser_release_id, status, parsed_payload, normalized_payload,
                                    correlation_id, version
                                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """
                            parser_run_id = self._map_key("parser_run", l_id)
                            self._execute(
                                insert_parser_run_sql,
                                (
                                    parser_run_id,
                                    i_tenant,
                                    intake_uuid,
                                    snap_id,
                                    parser_rel_id,
                                    "SUCCEEDED",
                                    json.dumps(parsed_fields),
                                    json.dumps(legacy_intake.get("normalizedFields")),
                                    corr_id,
                                    1,
                                ),
                                tenant_id=i_tenant,
                                created_mapping=("parser_run", l_id),
                            )
                        else:
                            report(
                                source_kind="parser_release",
                                source_id=l_id,
                                target_ids=[intake_uuid],
                                finding_type="MISSING_EVIDENCE",
                                severity="BLOCKING",
                                expected={"parser_release_exists": True},
                                actual={"parser_release_exists": False},
                            )

                if "humanCorrections" in legacy_intake or "corrections" in legacy_intake:
                    corrections = legacy_intake.get("humanCorrections") or legacy_intake.get("corrections") or []
                    for corr_index, corr in enumerate(corrections):
                        corr_id = self._map_key("correction", get_val(corr, "correction_id") or f"{l_id}:{corr_index}")
                        insert_corr_sql = """
                            INSERT INTO intake.human_corrections (
                                correction_id, tenant_id, intake_id, listing_id, field_path,
                                field_classification, parsed_value, normalized_value, corrected_value,
                                after_effective_value, reason, proposed_by, status, version
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
                        """
                        self._execute(
                            insert_corr_sql,
                            (
                                corr_id,
                                i_tenant,
                                intake_uuid,
                                self._map_key("listing", get_val(corr, "listing_id")),
                                get_val(corr, "field_path") or "parsedFields.rent",
                                get_val(corr, "field_classification") or "PUBLIC",
                                json.dumps(get_val(corr, "parsed_value")),
                                json.dumps(get_val(corr, "normalized_value")),
                                json.dumps(get_val(corr, "corrected_value")),
                                json.dumps(get_val(corr, "after_effective_value")),
                                get_val(corr, "reason") or "Legacy manual correction",
                                ensure_uuid(get_val(corr, "proposed_by") or "system"),
                                get_val(corr, "status") or "APPLIED",
                            ),
                            tenant_id=i_tenant,
                            created_mapping=("correction", get_val(corr, "correction_id") or f"{l_id}:{corr_index}"),
                        )
                        self._accept_mapping("listing", get_val(corr, "listing_id"))

                match_res = legacy_intake.get("matchResult")
                if match_res:
                    outcome = match_res.get("outcome") or "NEW"
                    match_case_id = self._map_key("match_case", l_id)
                    insert_match_case_sql = """
                        INSERT INTO identity.match_cases (
                            match_case_id, tenant_id, intake_id, outcome, status,
                            confidence, proposed_by, version
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """
                    self._execute(
                        insert_match_case_sql,
                        (
                            match_case_id,
                            i_tenant,
                            intake_uuid,
                            outcome,
                            "PENDING_REVIEW",
                            float(match_res.get("confidence") or 0.0),
                            "migration_worker",
                            1,
                        ),
                        tenant_id=i_tenant,
                        created_mapping=("match_case", l_id),
                    )

                    for idx, cand_match in enumerate(match_res.get("candidates") or match_res.get("match_candidates") or [], start=1):
                        cand_match_id = self._map_key("match_candidate", f"{l_id}:{idx}")
                        cand_prop_id = ensure_uuid(get_val(cand_match, "property_id"))
                        if cand_prop_id:
                            check_p = self._execute(
                                "SELECT property_id FROM identity.properties WHERE property_id = %s AND tenant_id = %s",
                                (cand_prop_id, i_tenant),
                                tenant_id=i_tenant,
                            )
                            if not check_p:
                                cand_prop_id = None

                        cand_lst_id = self._map_key("listing", get_val(cand_match, "listing_id"))
                        if cand_lst_id:
                            check_l = self._execute(
                                "SELECT listing_id FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                                (cand_lst_id, i_tenant),
                                tenant_id=i_tenant,
                            )
                            if not check_l:
                                cand_lst_id = None

                        insert_cand_match_sql = """
                            INSERT INTO identity.match_candidates (
                                match_candidate_id, tenant_id, match_case_id, property_id,
                                listing_id, rank, confidence, evidence
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """
                        self._execute(
                            insert_cand_match_sql,
                            (
                                cand_match_id,
                                i_tenant,
                                match_case_id,
                                cand_prop_id,
                                cand_lst_id,
                                idx,
                                float(get_val(cand_match, "confidence") or 0.9),
                                json.dumps(get_val(cand_match, "evidence") or {}),
                            ),
                            tenant_id=i_tenant,
                            created_mapping=("match_candidate", f"{l_id}:{idx}"),
                        )
                        if cand_lst_id is not None:
                            self._accept_mapping("listing", get_val(cand_match, "listing_id"))

                    # A match result is evidence, not an independently reviewed decision.
                    # Do not invent an approver or an APPROVED match_decision.

                reconciled_count += 1
                migrated_claims[intake_uuid] = claim
                settle("intakes", record_key, "mapped")

            # 2. Backfill Listings
            listing_dates: dict[str, Any] = {}
            for legacy_lst, l_id, i_source, record_key in scoped_listings:
                listing_uuid = self._map_key("listing", l_id)
                i_tenant = target_tenant
                listing_dates[listing_uuid] = (
                    get_val(legacy_lst, "submittedAt")
                    or get_val(legacy_lst, "submitted_at")
                    or get_val(legacy_lst, "observedAt")
                    or get_val(legacy_lst, "observed_at")
                    or get_val(legacy_lst, "firstSeenAt")
                )
                lst_months = record_months("listings", listing_uuid, listing_uuid, listing_dates[listing_uuid])
                listing_months[listing_uuid] = [month] if month else lst_months

                if month:
                    if month not in lst_months:
                        quarantine(
                            "listings", record_key, source_kind="legacy_listing",
                            source_id=l_id,
                            target_ids=[listing_uuid],
                            finding_type="INVALID_SCOPE",
                            severity="WARNING",
                            expected={"month_partition": month},
                            actual={"month_partition": lst_months},
                        )
                        continue

                conflict = self._mapping_conflict("listing", l_id)
                if conflict:
                    self._mapping_reported.add(("listing", l_id))
                    quarantine(
                        "listings", record_key, source_kind="legacy_listing", source_id=l_id, target_ids=[listing_uuid],
                        finding_type="STATE_MAPPING_CONFLICT", expected={"original_target_unchanged": True},
                        actual={"issues": [conflict]},
                    )
                    continue

                if resume:
                    check_exists = "SELECT listing_id, source_id, property_id FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s"
                    existing = self._execute(check_exists, (listing_uuid, i_tenant), tenant_id=i_tenant)
                    if existing and existing[0]["source_id"] != i_source:
                        quarantine(
                            "listings", record_key, source_kind="legacy_listing", source_id=l_id,
                            target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                            expected={"source_id": existing[0]["source_id"]}, actual={"source_id": i_source},
                        )
                        continue
                    if existing:
                        errors = self._native_revision_errors(i_tenant, listing_uuid)
                        errors += [{"field": "listing", "code": issue.upper()}
                                   for issue in self._listing_drift(i_tenant, listing_uuid, creators)]
                        if errors:
                            quarantine(
                                "listings", record_key, source_kind="legacy_listing", source_id=l_id,
                                target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                                expected={"native_current_revision": "readable original native material and fingerprint"},
                                actual={"errors": errors},
                            )
                            continue
                        skipped_count += 1
                        self._accept_mapping("listing", l_id)
                        mapped_listings.add(listing_uuid)
                        settle("listings", record_key, "mapped")
                        continue

                self._execute("SELECT 1", tenant_id=i_tenant)

                addr_obj = listing_to_address.get(listing_uuid)
                if addr_obj:
                    address_str = get_val(addr_obj, "normalized_address") or get_val(addr_obj, "raw_address")
                    lat = get_val(addr_obj, "latitude")
                    lng = get_val(addr_obj, "longitude")
                else:
                    address_str = get_val(legacy_lst, "address") or get_val(legacy_lst, "normalized_address")
                    lat = get_val(legacy_lst, "latitude")
                    lng = get_val(legacy_lst, "longitude")

                # A native current revision is read through this same closed
                # contract by the matcher and the registered executor. Retain
                # observed facts; neither missing values nor legacy defaults
                # are evidence for a fabricated address/amount/floor.
                aliases = {}
                for name, keys in (("rent", ("rent_amount", "rentPerMonth")),
                                   ("areaPing", ("area_ping", "areaPing")),
                                   ("providerListingId", ("source_listing_id", "sourceListingId"))):
                    candidates = [get_val(legacy_lst, key) for key in keys
                                  if get_val(legacy_lst, key) is not None and get_val(legacy_lst, key) != ""]
                    if candidates:
                        aliases[name] = candidates
                material = {"address": address_str, **{name: values[0] for name, values in aliases.items()}}
                for name, value in (
                    ("floor", get_val(legacy_lst, "floor")),
                    ("listingType", get_val(legacy_lst, "listingType")),
                    # listing_status/status is the operator workflow, not a
                    # separately observed provider listingStatus.
                    ("listingStatus", get_val(legacy_lst, "listingStatus")),
                ):
                    if value is not None and value != "":
                        material[name] = value
                try:
                    normalized_vals = NativeAssistedEntryFields.model_validate(material).values()
                    alias_conflicts = []
                    for name, values in aliases.items():
                        for value in values[1:]:
                            observed = NativeAssistedEntryFields.model_validate({**material, name: value}).values()
                            if observed[name] != normalized_vals[name]:
                                alias_conflicts.append(name)
                except ValidationError as exc:
                    quarantine(
                        "listings", record_key, source_kind="legacy_listing",
                        source_id=l_id,
                        target_ids=[listing_uuid],
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"native_current_revision": "valid observed material fields"},
                        actual={"errors": [{"field": ".".join(map(str, error["loc"])), "code": error["type"]}
                                            for error in exc.errors(include_url=False, include_input=False)]},
                    )
                    continue
                if alias_conflicts:
                    quarantine(
                        "listings", record_key, source_kind="legacy_listing", source_id=l_id,
                        target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"material_aliases": "agreeing recorded facts"},
                        actual={"conflicting_fields": sorted(set(alias_conflicts))},
                    )
                    continue
                source_listing_id = normalized_vals.get("providerListingId")

                # The operator's snapshot_id historically also held sourceUrl.
                # An opaque snapshot identity is not a URL natural key. Fold
                # only the original native URL rule, without retrieval or I/O.
                urls = [get_val(legacy_lst, key) for key in ("sourceUrl", "originalUrl", "original_url")
                        if get_val(legacy_lst, key) is not None and get_val(legacy_lst, key) != ""]
                if not urls:
                    legacy_snapshot = get_val(legacy_lst, "snapshot_id")
                    if isinstance(legacy_snapshot, str) and legacy_snapshot.lower().startswith(("http://", "https://")):
                        urls.append(legacy_snapshot)
                try:
                    url_hashes = {normalize_native_intake_url(url).canonical_url_sha256 for url in urls}
                    if len(url_hashes) > 1:
                        raise ValueError("CONFLICTING_RECORDED_URL_IDENTITIES")
                    url_sha = next(iter(url_hashes)) if url_hashes else None
                except ValueError:
                    quarantine(
                        "listings", record_key, source_kind="legacy_listing", source_id=l_id,
                        target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"sourceUrl": "supported original native URL identity"},
                        actual={"sourceUrl": "UNSUPPORTED_URL_IDENTITY"},
                    )
                    continue
                if source_listing_id is None and url_sha is None:
                    quarantine(
                        "listings", record_key, source_kind="legacy_listing", source_id=l_id,
                        target_ids=[listing_uuid], finding_type="MISSING_EVIDENCE", severity="BLOCKING",
                        expected={"listing_identity": "recorded provider key or supported source URL"},
                        actual={"listing_identity": "MISSING"},
                    )
                    continue

                # These are recorded aggregate/workflow states, never source
                # material fields. Do not infer removal from an unknown state.
                lifecycle_mapping = {
                    "active": "ACTIVE", "new": "ACTIVE", "watching": "ACTIVE", "candidate": "ACTIVE",
                    "removed": "REMOVED", "expired": "EXPIRED", "stale": "STALE",
                    "quarantined": "QUARANTINED", "archived": "ARCHIVED",
                }
                states = [get_val(legacy_lst, key) for key in ("listing_status", "status")
                          if get_val(legacy_lst, key) is not None and get_val(legacy_lst, key) != ""]
                mapped_states = [lifecycle_mapping.get(state.lower()) if isinstance(state, str) else None for state in states]
                lifecycle_state = mapped_states[0] if mapped_states and len(set(mapped_states)) == 1 else None
                if lifecycle_state is None:
                    quarantine(
                        "listings", record_key, source_kind="legacy_listing", source_id=l_id,
                        target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"listing_status": "recorded supported aggregate/workflow state"},
                        actual={"listing_status": "UNSUPPORTED_MAPPING"},
                    )
                    continue

                lat_val = float(lat) if lat is not None else None
                lng_val = float(lng) if lng is not None else None

                prop_addr_str = normalized_vals["address"]
                # An address agreement is a matching signal, not authority to
                # merge two historical owners. Keep their original bindings
                # distinct until the existing identity review resolves them.
                prop_uuid = self._map_key("property", l_id)
                addr_fingerprint = hashlib.sha256(prop_addr_str.encode()).hexdigest()

                check_prop = "SELECT property_id FROM identity.properties WHERE property_id = %s AND tenant_id = %s"
                if not self._execute(check_prop, (prop_uuid, i_tenant), tenant_id=i_tenant):
                    insert_prop_sql = """
                        INSERT INTO identity.properties (
                            property_id, tenant_id, normalized_address, address_fingerprint,
                            latitude, longitude, status, version
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """
                    self._execute(
                        insert_prop_sql,
                        (
                            prop_uuid,
                            i_tenant,
                            prop_addr_str,
                            addr_fingerprint,
                            lat_val,
                            lng_val,
                            "ACTIVE",
                            1,
                        ),
                        tenant_id=i_tenant,
                        created_mapping=("property", l_id),
                    )

                rev_uuid = self._map_key("revision", l_id)
                obs_uuid = self._map_key("observation", l_id)

                insert_listing_sql = """
                    INSERT INTO expansion.listings (
                        listing_id, tenant_id, property_id, source_id, source_listing_id,
                        canonical_url_sha256, lifecycle_state, current_revision_id,
                        current_observation_id, version
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s)
                """
                self._execute(
                    insert_listing_sql,
                    (
                        listing_uuid,
                        i_tenant,
                        prop_uuid,
                        i_source,
                        source_listing_id,
                        url_sha,
                        lifecycle_state,
                        1,
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("listing", l_id),
                )

                mat_fingerprint = content_fingerprint(normalized_vals)

                insert_rev_sql = """
                    INSERT INTO expansion.listing_revisions (
                        listing_revision_id, tenant_id, listing_id, revision_no,
                        revision_kind, normalized_values, effective_values,
                        material_fingerprint, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """
                self._execute(
                    insert_rev_sql,
                    (
                        rev_uuid,
                        i_tenant,
                        listing_uuid,
                        1,
                        "CREATED",
                        json.dumps(normalized_vals),
                        json.dumps(normalized_vals),
                        mat_fingerprint,
                        datetime.now(UTC).isoformat(),
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("revision", l_id),
                )

                obs_time = get_val(legacy_lst, "observed_at") or get_val(legacy_lst, "observedAt") or get_val(legacy_lst, "submittedAt") or datetime.now(UTC).isoformat()
                obs_kind = get_val(legacy_lst, "observation_kind") or "UNCHANGED"
                if obs_kind not in ('UNCHANGED', 'FRESHNESS_REFRESHED', 'REMOVED', 'UNAVAILABLE', 'BLOCKED', 'EXPIRED', 'STALE'):
                    obs_kind = "UNCHANGED"
                obs_evidence = json.dumps({
                    "source_listing_id": source_listing_id,
                    "legacy_evidence": get_val(legacy_lst, "evidence"),
                    "legacy_recorded_identity": {key: get_val(legacy_lst, key) for key in
                        ("source_listing_id", "sourceListingId", "sourceUrl", "originalUrl", "original_url", "snapshot_id")
                        if get_val(legacy_lst, key) is not None},
                })

                insert_obs_sql = """
                    INSERT INTO expansion.listing_observations (
                        listing_observation_id, tenant_id, listing_id,
                        observation_kind, observed_at, evidence
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                """
                self._execute(
                    insert_obs_sql,
                    (
                        obs_uuid,
                        i_tenant,
                        listing_uuid,
                        obs_kind,
                        obs_time,
                        obs_evidence,
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("observation", l_id),
                )

                # Update current_revision_id and current_observation_id on expansion.listings
                self._execute(
                    "UPDATE expansion.listings SET current_revision_id = %s, current_observation_id = %s WHERE listing_id = %s AND tenant_id = %s",
                    (rev_uuid, obs_uuid, listing_uuid, i_tenant),
                    tenant_id=i_tenant,
                )
                same_address = self._execute(
                    "SELECT DISTINCT l.listing_id,l.property_id FROM expansion.listings l "
                    "JOIN identity.properties p ON p.property_id=l.property_id AND p.tenant_id=l.tenant_id "
                    "WHERE l.tenant_id=%s AND p.address_fingerprint=%s AND l.property_id<>%s",
                    (i_tenant, addr_fingerprint, prop_uuid), tenant_id=i_tenant,
                )
                if same_address:
                    report(
                        source_kind="identity", source_id=l_id,
                        target_ids=[listing_uuid, prop_uuid, *sorted({str(r["property_id"]) for r in same_address})],
                        finding_type="AMBIGUOUS_IDENTITY", severity="BLOCKING",
                        expected={"physical_owner": "existing identity review before sharing or merging"},
                        actual={"address_fingerprint": addr_fingerprint, "distinct_historical_owners": True},
                    )

                # URL-only history has no observed provider identity edge.
                # The existing graph resolves its real Listing.property_id;
                # an internal legacy ID must not masquerade as a source key.
                if source_listing_id is not None:
                    edge_uuid = self._map_key("edge", l_id)
                    insert_edge_sql = """
                        INSERT INTO identity.source_identity_edges (
                            edge_id, tenant_id, source_id, source_entity_id,
                            listing_id, property_id, match_strategy, confidence,
                            edge_version, effective_from
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """
                    self._execute(
                        insert_edge_sql,
                        (
                            edge_uuid, i_tenant, i_source, source_listing_id,
                            listing_uuid, prop_uuid, "EXACT_SOURCE_KEY", 1.0, 1,
                            datetime.now(UTC).isoformat(),
                        ),
                        tenant_id=i_tenant,
                        created_mapping=("edge", l_id),
                    )

                if get_val(legacy_lst, "redirected_to_property_id"):
                    to_prop_uuid = ensure_uuid(get_val(legacy_lst, "redirected_to_property_id"))
                    check_to = self._execute(
                        "SELECT property_id FROM identity.properties WHERE property_id = %s AND tenant_id = %s",
                        (to_prop_uuid, i_tenant),
                        tenant_id=i_tenant,
                    )
                    if not check_to:
                        tally["quarantined"] += 1
                        report(
                            source_kind="legacy_listing",
                            source_id=l_id,
                            target_ids=[listing_uuid, to_prop_uuid],
                            finding_type="ORPHAN_REFERENCE",
                            severity="BLOCKING",
                            expected={"redirect_property_exists": True},
                            actual={"redirect_property_exists": False},
                        )
                    else:
                        dec_id = ensure_uuid(f"DEC-REDIR-{l_id}", tenant_id=i_tenant, namespace="redirect-decision")
                        redir_id = self._map_key("redirect", l_id)

                        insert_redir_sql = """
                            INSERT INTO identity.property_redirects (
                                redirect_id, tenant_id, from_property_id, to_property_id, decision_id, version
                            ) VALUES (%s, %s, %s, %s, %s, 1)
                        """
                        self._execute(
                            insert_redir_sql,
                            (
                                redir_id,
                                i_tenant,
                                prop_uuid,
                                to_prop_uuid,
                                dec_id,
                            ),
                            tenant_id=i_tenant,
                            created_mapping=("redirect", l_id),
                        )

                mapped_listings.add(listing_uuid)
                settle("listings", record_key, "mapped")

            # Resolve explicit resolved_listing_id pointers for newly created Intakes
            # after step 2 so already-existing Listings on resume are linked too, while
            # absent/excluded/quarantined targets stay NULL (preserving PG FK integrity
            # and keeping declaredTargetListingUuid durably recorded in transition history).
            for in_uuid, resolved_l_uuid in newly_created_resolved_listings.items():
                if self._execute(
                    "SELECT 1 FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                    (resolved_l_uuid, target_tenant),
                    tenant_id=target_tenant,
                ):
                    self._execute(
                        "UPDATE intake.intakes SET resolved_listing_id = %s WHERE intake_id = %s AND tenant_id = %s",
                        (resolved_l_uuid, in_uuid, target_tenant),
                        tenant_id=target_tenant,
                    )

            # 3. Backfill Candidates
            evidence = self._load_intake_evidence(
                target_tenant, creators, migrated=migrated_claims, unmigrated=unmigrated_claims) if scoped_candidates else {}
            submitted_listings: dict[str, set[str]] = {}
            for _cand, lst_id, _source, record_key in scoped_candidates:
                submitted_listings.setdefault(record_key, set()).add(self._map_key("listing", lst_id))
            for legacy_cand, lst_id, c_source, record_key in scoped_candidates:
                candidate_site = get_val(legacy_cand, "candidate_site")
                c_id = get_val(candidate_site, "candidate_site_id") or get_val(legacy_cand, "id")
                recorded_states = [
                    value for value in (get_val(legacy_cand, "status"), get_val(candidate_site, "status"),
                                        get_val(candidate_site, "site_status")) if value is not None
                ]
                status = recorded_states[0] if recorded_states else "CANDIDATE"

                candidate_uuid = self._map_key("candidate", c_id)
                listing_uuid = self._map_key("listing", lst_id)
                i_tenant = target_tenant

                # Real month partition comes from legacy evidence only
                c_months = record_months("candidates", candidate_uuid, listing_uuid, listing_dates.get(listing_uuid) or (
                    get_val(legacy_cand, "submittedAt")
                    or get_val(legacy_cand, "submitted_at")
                    or get_val(candidate_site, "submittedAt")
                    or get_val(candidate_site, "submitted_at")
                ))

                if month:
                    if month not in c_months:
                        quarantine(
                            "candidates", record_key, source_kind="legacy_candidate",
                            source_id=c_id,
                            target_ids=[candidate_uuid],
                            finding_type="INVALID_SCOPE",
                            severity="BLOCKING",
                            expected={"month_partition": month},
                            actual={"month_partition": c_months},
                        )
                        continue

                if len(submitted_listings[record_key]) > 1:
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate", source_id=c_id,
                        target_ids=[candidate_uuid], finding_type="STATE_MAPPING_CONFLICT",
                        expected={"one_listing_per_candidate": True},
                        actual={"submitted_listing_ids": sorted(submitted_listings[record_key])},
                    )
                    continue

                self._execute("SELECT 1", tenant_id=i_tenant)

                prop_row = self._execute(
                    "SELECT property_id, source_id, canonical_url_sha256 FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                    (listing_uuid, i_tenant),
                    tenant_id=i_tenant,
                )
                if not prop_row:
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate",
                        source_id=c_id,
                        target_ids=[candidate_uuid],
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"listing_exists": True},
                        actual={"listing_exists": False},
                    )
                    continue

                if c_source is not None and c_source != prop_row[0]["source_id"]:
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate", source_id=c_id,
                        target_ids=[candidate_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"source_id": prop_row[0]["source_id"]}, actual={"source_id": c_source},
                    )
                    continue
                if source_id and prop_row[0]["source_id"] != source_id:
                    settle("candidates", record_key, "excluded")
                    continue
                errors = self._native_revision_errors(i_tenant, listing_uuid)
                if ("candidate", candidate_uuid) not in creators["created"]:
                    errors += [{"field": "listing", "code": issue.upper()}
                               for issue in self._listing_drift(i_tenant, listing_uuid, creators)]
                if errors:
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate", source_id=c_id,
                        target_ids=[candidate_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"native_current_revision": "readable original native material and fingerprint"},
                        actual={"errors": errors},
                    )
                    continue
                raw_prop_id = prop_row[0]["property_id"]
                prop_uuid = _strict_uuid(raw_prop_id)
                if prop_uuid is None:
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate",
                        source_id=c_id,
                        target_ids=[candidate_uuid],
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"valid_canonical_property_uuid": True},
                        actual={"listing_id": listing_uuid, "invalid_property_id": _raw_id_for_json(raw_prop_id)},
                    )
                    continue
                listing_source_id = prop_row[0]["source_id"]
                url_sha = prop_row[0]["canonical_url_sha256"]

                if not all(_recorded_state(value, ALLOWED_CANDIDATE_STATUS_MAP) for value in recorded_states):
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate", source_id=c_id,
                        target_ids=[candidate_uuid], finding_type="STATE_MAPPING_CONFLICT",
                        expected={"candidate_status": list(ALLOWED_CANDIDATE_STATUS_MAP)},
                        actual={"candidate_status": recorded_states},
                    )
                    continue
                persisted_candidate_status = ALLOWED_CANDIDATE_STATUS_MAP[status]

                if ("candidate", candidate_uuid) in creators["created"] and (
                        resume or self._mapping_conflict("candidate", c_id)):
                    finding = self._candidate_binding_finding(
                        i_tenant, candidate_uuid, evidence, creators, submitted_listing_uuid=listing_uuid)
                    if finding is not None:
                        self._mapping_reported.update(
                            (namespace, c_id) for namespace in ("candidate", "promotion", "audit", "outbox"))
                        quarantine("candidates", record_key, source_kind="legacy_candidate", source_id=c_id, **finding)
                        continue
                    skipped_count += 1
                    self._accept_mapping("candidate", c_id)
                    self._accept_mapping("listing", lst_id)
                    binding = creators["bindings"].get(candidate_uuid)
                    if binding:
                        candidate_bindings[candidate_uuid] = {**binding, "months": [month] if month else c_months}
                    settle("candidates", record_key, "mapped")
                    continue

                intake_uuid, intake_finding = self._resolve_candidate_intake(
                    evidence, listing_uuid, listing_source_id, url_sha, new_binding=True)
                if intake_finding is not None:
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate", source_id=c_id,
                        **{**intake_finding, "target_ids": _valid_target_ids(candidate_uuid, *intake_finding["target_ids"])},
                    )
                    continue

                check_dup = """
                    SELECT candidate_site_id FROM expansion.candidate_sites
                    WHERE tenant_id = %s AND property_id = %s AND status NOT IN ('REJECTED', 'OPENED')
                """
                dup_results = self._execute(check_dup, (i_tenant, prop_uuid), tenant_id=i_tenant)

                if len(dup_results) > 0:
                    dup_existing_ids = sorted(
                        uid
                        for r in dup_results
                        if (uid := _strict_uuid(r["candidate_site_id"])) is not None
                    )
                    quarantine(
                        "candidates", record_key, source_kind="legacy_candidate",
                        source_id=c_id,
                        target_ids=_valid_target_ids(candidate_uuid, *dup_existing_ids),
                        finding_type="DUPLICATE_CANDIDATE",
                        severity="BLOCKING",
                        expected={"duplicate_candidate_count": 0},
                        actual={
                            "duplicate_candidate_count": len(dup_results),
                            "existing_candidate_site_ids": dup_existing_ids,
                        },
                    )
                    continue

                decision_status = "COMPLETED"
                decision_type = "LEGACY_RECONCILED"
                decision_uuid = self._map_key("promotion", c_id)

                insert_dec_sql = """
                    INSERT INTO expansion.promotion_decisions (
                        promotion_decision_id, tenant_id, intake_id, listing_id, property_id,
                        target_format_code, status, proposer_subject_id, reason, gate_snapshot,
                        decision_type, migration_ref, version
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
                """
                self._execute(
                    insert_dec_sql,
                    (
                        decision_uuid,
                        i_tenant,
                        intake_uuid,
                        listing_uuid,
                        prop_uuid,
                        "ODAY_G2",
                        decision_status,
                        ensure_uuid("system"),
                        "Legacy migration backfill",
                        "{}",
                        decision_type,
                        self.migration_ref,
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("promotion", c_id),
                )

                insert_cand_sql = """
                    INSERT INTO expansion.candidate_sites (
                        candidate_site_id, tenant_id, property_id, source_listing_id,
                        promotion_decision_id, target_format_code, status, version
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 1)
                """
                self._execute(
                    insert_cand_sql,
                    (
                        candidate_uuid,
                        i_tenant,
                        prop_uuid,
                        listing_uuid,
                        decision_uuid,
                        "ODAY_G2",
                        persisted_candidate_status,
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("candidate", c_id),
                )
                self._accept_mapping("listing", lst_id)

                event_id = ensure_uuid(f"EVT-{c_id}", tenant_id=i_tenant, namespace="event")
                outbox_evt_id = self._map_key("outbox", c_id)
                insert_outbox_sql = """
                    INSERT INTO workflow.outbox_events (
                        outbox_event_id, tenant_id, event_id, event_type, event_version,
                        aggregate_type, aggregate_id, aggregate_version, partition_key,
                        payload, correlation_id, occurred_at, retention_until
                    ) VALUES (%s, %s, %s, %s, 1, %s, %s, 1, %s, %s, %s, %s, %s)
                """
                self._execute(
                    insert_outbox_sql,
                    (
                        outbox_evt_id,
                        i_tenant,
                        event_id,
                        "CandidateSitePromoted",
                        "CandidateSite",
                        candidate_uuid,
                        i_tenant,
                        json.dumps({"candidate_site_id": candidate_uuid, "status": status}),
                        ensure_uuid(f"corr-{c_id}", tenant_id=i_tenant, namespace="correlation"),
                        datetime.now(UTC).isoformat(),
                        datetime.now(UTC).isoformat(),
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("outbox", c_id),
                )

                audit_evt_id = self._map_key("audit", c_id)
                audit_sha = _candidate_audit_sha256(audit_evt_id, candidate_uuid)
                seq_row = self._execute("SELECT COALESCE(MAX(sequence_no), 0) as max_seq FROM audit.audit_events WHERE tenant_id = %s", (i_tenant,), tenant_id=i_tenant)
                audit_seq = (seq_row[0]["max_seq"] if seq_row else 0) + 1

                insert_audit_sql = """
                    INSERT INTO audit.audit_events (
                        audit_event_id, tenant_id, sequence_no, event_type, actor_subject_id,
                        action, resource_type, resource_id, decision_id, result, correlation_id,
                        event_sha256, occurred_at, retained_until
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """
                self._execute(
                    insert_audit_sql,
                    (
                        audit_evt_id,
                        i_tenant,
                        audit_seq,
                        "CANDIDATE_BACKFILL",
                        ensure_uuid("system"),
                        "BACKFILL",
                        "CandidateSite",
                        candidate_uuid,
                        decision_uuid,
                        "SUCCEEDED",
                        ensure_uuid(f"corr-{c_id}", tenant_id=i_tenant, namespace="correlation"),
                        audit_sha,
                        datetime.now(UTC).isoformat(),
                        datetime.now(UTC).isoformat(),
                    ),
                    tenant_id=i_tenant,
                    created_mapping=("audit", c_id),
                )

                candidate_bindings[candidate_uuid] = {
                    "listing_id": listing_uuid,
                    "property_id": prop_uuid,
                    "intake_id": intake_uuid,
                    "promotion_decision_id": decision_uuid,
                    "audit_event_id": audit_evt_id,
                    "outbox_event_id": outbox_evt_id,
                    "months": [month] if month else c_months,
                    **{
                        f"{namespace}_evidence_sha256": _evidence_sha256(namespace, self._execute(
                            f"SELECT * FROM {table} WHERE {column} = %s AND tenant_id = %s",
                            (target_id, i_tenant), tenant_id=i_tenant)[0])
                        for namespace, target_id in (("audit", audit_evt_id), ("outbox", outbox_evt_id))
                        for _source, table, column in (MAPPING_TARGETS[namespace],)
                    },
                }
                settle("candidates", record_key, "mapped")

            t_key = target_tenant
            selectors = {"tenant_id": t_key, "source_id": source_id, "month": month}
            p_key = canonical_sha256({"migration_id": self.migration_ref, **selectors})
            reported = len(self._mapping_reported)
            mapping_manifest = self._mapping_manifest()
            tally["findings"] += len(self._mapping_reported) - reported
            proof_finding_id = ensure_uuid(f"PROOF-{self.migration_ref}-{p_key}")
            # A partition is complete only across all of its batches. Each later
            # batch replaces the dispositions of the records it judged again.
            previous = self._execute(
                "SELECT expected FROM workflow.reconciliation_findings WHERE finding_id=%s "
                "AND tenant_id=%s AND migration_id=%s AND severity='INFO' AND source_id=%s",
                (proof_finding_id, t_key, self.migration_ref, f"PROOF-{p_key}"), tenant_id=t_key,
            )
            earlier = (_decode_json_object(previous[0]["expected"]) or {}) if previous else {}
            earlier_ledger, unresolved = self._earlier_dispositions(target_tenant, earlier, creators, recorded)
            ledger = {kind: _merge_dispositions(earlier_ledger[kind], entries) for kind, entries in dispositions.items()}
            if earlier and "dispositions" not in earlier:
                for kind, entries in ledger.items():
                    if kind in unresolved or UNATTRIBUTED in entries:
                        report(
                            source_kind="snapshot", source_id=f"{kind}-{p_key}", target_ids=[proof_finding_id],
                            finding_type="COUNT_MISMATCH", severity="BLOCKING",
                            expected={"every_earlier_disposition_identified": True},
                            actual={"unattributed": entries.get(UNATTRIBUTED, []), **unresolved.get(kind, {})},
                        )
            listing_claims = dict(earlier.get("listing_claims") or {})
            for row in self._execute(
                "SELECT listing_id, source_id, property_id, canonical_url_sha256 FROM expansion.listings WHERE tenant_id = %s",
                (t_key,), tenant_id=t_key,
            ):
                listing_id = str(row["listing_id"])
                if listing_id in mapped_listings:
                    listing_claims[listing_id] = {
                        "source_id": row["source_id"], "property_id": _raw_id_for_json(row["property_id"]),
                        "canonical_url_sha256": str(row["canonical_url_sha256"] or "").strip() or None,
                        "months": listing_months[listing_id]}
            proof_expected = {
                "tenant_id": t_key,
                "source_id": source_id or "ALL",
                "month": month or "ALL",
                "month_basis": "UTC",
                "partition_key": p_key,
                "selectors": selectors,
                "mapping_manifest": mapping_manifest,
                "proof_scope": "counts_and_ids_only_not_field_or_evidence_parity",
                # Counts, checksums and the exact migrated ID sets all derive from
                # the ledger; the original bindings say what each Candidate meant.
                "dispositions": ledger,
                **{name: value for kind, entries in ledger.items()
                   for name, value in _disposition_counts(kind, entries).items()},
                "candidate_bindings": {**(earlier.get("candidate_bindings") or {}), **candidate_bindings},
                # Attribution of each original, and of those known but not loaded here.
                "intake_claims": {**(earlier.get("intake_claims") or {}), **migrated_claims},
                "unmigrated_intake_claims": {**(earlier.get("unmigrated_intake_claims") or {}), **unmigrated_claims},
                "listing_claims": listing_claims,
                "receipt_version": RECEIPT_VERSION,
            }
            proof_expected["receipt_sha256"] = _receipt_sha256(proof_expected)
            if not dry_run:
                if previous:
                    self._execute(
                        "UPDATE workflow.reconciliation_findings SET expected = %s, actual = %s WHERE finding_id = %s AND tenant_id = %s AND migration_id=%s",
                        (json.dumps(proof_expected), json.dumps(proof_expected), proof_finding_id, t_key, self.migration_ref),
                        tenant_id=t_key,
                    )
                else:
                    self._create_finding(
                        tenant_id=t_key,
                        source_kind="snapshot",
                        source_id=f"PROOF-{p_key}",
                        target_ids=[proof_finding_id],
                        finding_type="CHECKSUM_MISMATCH",
                        severity="INFO",
                        expected=proof_expected,
                        actual=proof_expected,
                        finding_id=proof_finding_id,
                    )

            self._expected_counts[t_key] = {
                "intakes": proof_expected["intakes"],
                "listings": proof_expected["listings"],
                "candidates": proof_expected["candidates"],
            }
            self._expected_checksums[t_key] = {
                "intakes": proof_expected["intakes_sha256"],
                "listings": proof_expected["listings_sha256"],
                "candidates": proof_expected["candidates_sha256"],
            }

            if dry_run:
                if hasattr(self.db_conn, "rollback"):
                    self.db_conn.rollback()
                logger.info("Dry run complete. Rolled back all changes.")
            else:
                if hasattr(self.db_conn, "commit"):
                    self.db_conn.commit()
                logger.info("Backfill transaction committed.")

        except Exception as exc:
            if hasattr(self.db_conn, "rollback"):
                self.db_conn.rollback()
            logger.exception("Backfill aborted due to error: %s", exc)
            if isinstance(exc, MigrationEvidenceError) and not dry_run:
                self._report_invalid_evidence(target_tenant, exc)
            raise

        totals = {kind: _disposition_counts(kind, entries) for kind, entries in dispositions.items()}
        return {
            "migration_id": self.migration_ref,
            "mapping_manifest": {"transformation_version": MAPPING_VERSION,
                "sha256": mapping_manifest["sha256"], "entry_count": len(mapping_manifest["entries"]),
                "proof_finding_id": ensure_uuid(f"PROOF-{self.migration_ref}-{p_key}") if not dry_run else None},
            "dry_run": dry_run,
            "status": "success" if not dry_run else "dry_run",
            "counts": {
                **{f"{kind}_{name}": totals[kind][f"{kind}_{name}"] for kind in totals
                   for name in ("received", "mapped_records", "quarantined", "excluded")},
                "intakes_processed": reconciled_count,
                "listings_processed": totals["listings"]["listings"],
                "candidates_processed": totals["candidates"]["candidates"],
                "skipped_due_to_resume": skipped_count,
                **tally,
            },
            "checksums": {f"{kind}_sha256": totals[kind][f"{kind}_sha256"] for kind in totals},
        }

    def _create_finding(
        self,
        tenant_id: str,
        source_kind: str,
        source_id: str,
        target_ids: list[str],
        finding_type: str,
        severity: str,
        expected: dict[str, Any],
        actual: dict[str, Any],
        finding_id: str | None = None,
    ) -> None:
        """Create a reconciliation finding inside `workflow.reconciliation_findings` using SQL enum bounds."""
        fid = finding_id or str(uuid.uuid4())
        is_sqlite = self._is_sqlite()
        target_ids_val = json.dumps(target_ids) if is_sqlite else target_ids

        mapped_finding_type = FINDING_TYPE_MAP.get(finding_type, "STATE_MAPPING_CONFLICT")
        mapped_source_kind = SOURCE_KIND_MAP.get(source_kind, "snapshot")
        status_val = "RESOLVED" if severity == "INFO" else "OPEN"

        sql = """
            INSERT INTO workflow.reconciliation_findings (
                finding_id, migration_id, tenant_id, source_kind, source_id,
                target_ids, finding_type, severity, expected, actual,
                owner_role, status, version
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        self._execute(
            sql,
            (
                fid,
                self.migration_ref,
                tenant_id,
                mapped_source_kind,
                source_id,
                target_ids_val,
                mapped_finding_type,
                severity,
                json.dumps(expected),
                json.dumps(actual),
                "DATA_STEWARD",
                status_val,
                1,
            ),
            tenant_id=tenant_id,
        )

    def verify_shadow_comparison(
        self,
        tenant_id: str,
        expected_intake_count: int | None = None,
        expected_listing_count: int | None = None,
        expected_candidate_count: int | None = None,
    ) -> dict[str, Any]:
        """Perform shadow comparison against persisted proof. Returns verification results."""
        t_tenant = str(uuid.UUID(tenant_id))
        self._execute("SELECT 1", tenant_id=t_tenant)

        intake_rows = self._execute("SELECT intake_id, source_id, submitted_at FROM intake.intakes WHERE tenant_id = %s", (t_tenant,), tenant_id=t_tenant)
        listing_rows = self._execute("SELECT listing_id, source_id FROM expansion.listings WHERE tenant_id = %s", (t_tenant,), tenant_id=t_tenant)
        candidate_rows = self._execute("SELECT candidate_site_id FROM expansion.candidate_sites WHERE tenant_id = %s", (t_tenant,), tenant_id=t_tenant)

        actual_intake_ids = [r["intake_id"] for r in intake_rows]
        actual_listing_ids = [r["listing_id"] for r in listing_rows]
        actual_candidate_ids = [r["candidate_site_id"] for r in candidate_rows]

        actual_intake_count = len(actual_intake_ids)
        actual_listing_count = len(actual_listing_ids)
        actual_candidate_count = len(actual_candidate_ids)

        actual_intake_sha = calculate_checksum(actual_intake_ids)
        actual_listing_sha = calculate_checksum(actual_listing_ids)
        actual_candidate_sha = calculate_checksum(actual_candidate_ids)

        def refused(blocking: int, **failures: Any) -> dict[str, Any]:
            return {
                "tenant_id": t_tenant,
                "intake_count": actual_intake_count,
                "listing_count": actual_listing_count,
                "candidate_count": actual_candidate_count,
                "intake_sha256": actual_intake_sha,
                "listing_sha256": actual_listing_sha,
                "candidate_sha256": actual_candidate_sha,
                "open_findings": blocking,
                "blocking_findings": blocking,
                "shadow_comparison_success": False,
                "failures": failures,
            }

        try:
            proof_rows = self._mapping_proofs(t_tenant, self.migration_ref)
            creators = self._creator_records(t_tenant)
        except MigrationEvidenceError as exc:
            logger.error("Shadow comparison refused unreadable evidence: %s", exc)
            self._report_invalid_evidence(t_tenant, exc)
            return refused(1, invalid_evidence=str(exc))
        partition_proofs: dict[str, dict[str, Any]] = {}
        for r in proof_rows:
            if r["actual"].get("rollback_disposition") == "ROLLED_BACK":
                continue
            raw_exp = r["expected"]
            exp_dict = json.loads(raw_exp) if isinstance(raw_exp, str) else raw_exp
            pkey = exp_dict.get("partition_key") or r["finding_id"]
            if pkey not in partition_proofs:
                partition_proofs[pkey] = exp_dict

        in_mem_counts = self._expected_counts.get(t_tenant, {})
        in_mem_shas = self._expected_checksums.get(t_tenant, {})

        has_proof = bool(partition_proofs or in_mem_counts or expected_intake_count is not None)

        if not has_proof:
            self._create_finding(
                tenant_id=t_tenant,
                source_kind="snapshot",
                source_id="verification",
                target_ids=[],
                finding_type="COUNT_MISMATCH",
                severity="BLOCKING",
                expected={"proof_exists": True},
                actual={"proof_exists": False},
            )
            if hasattr(self.db_conn, "commit"):
                self.db_conn.commit()
            return refused(1, missing_shadow_proof=1)

        findings = self._execute(
            "SELECT COUNT(*) as n FROM workflow.reconciliation_findings WHERE tenant_id = %s AND status = 'OPEN'",
            (t_tenant,),
            tenant_id=t_tenant,
        )
        open_findings = findings[0]["n"] if findings else 0

        blocking_findings = self._execute(
            "SELECT COUNT(*) as n FROM workflow.reconciliation_findings WHERE tenant_id = %s AND status = 'OPEN' AND severity = 'BLOCKING'",
            (t_tenant,),
            tenant_id=t_tenant,
        )[0]["n"]

        if expected_intake_count is not None:
            if actual_intake_count != expected_intake_count:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="snapshot",
                    source_id="intakes",
                    target_ids=actual_intake_ids,
                    finding_type="COUNT_MISMATCH",
                    severity="BLOCKING",
                    expected={"count": expected_intake_count},
                    actual={"count": actual_intake_count},
                )
                blocking_findings += 1
            if expected_listing_count is not None and actual_listing_count != expected_listing_count:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="legacy_listing",
                    source_id="listings",
                    target_ids=actual_listing_ids,
                    finding_type="COUNT_MISMATCH",
                    severity="BLOCKING",
                    expected={"count": expected_listing_count},
                    actual={"count": actual_listing_count},
                )
                blocking_findings += 1
            if expected_candidate_count is not None and actual_candidate_count != expected_candidate_count:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="legacy_candidate",
                    source_id="candidate_sites",
                    target_ids=actual_candidate_ids,
                    finding_type="COUNT_MISMATCH",
                    severity="BLOCKING",
                    expected={"count": expected_candidate_count},
                    actual={"count": actual_candidate_count},
                )
                blocking_findings += 1
        elif partition_proofs:
            for pkey, exp_dict in partition_proofs.items():
                p_src = exp_dict["selectors"]["source_id"]
                p_month = exp_dict["selectors"]["month"]

                p_intake_ids = [
                    r["intake_id"]
                    for r in intake_rows
                    if (p_src is None or r.get("source_id") == p_src)
                    and (p_month is None or _partition_month(r.get("submitted_at")) == p_month)
                ]
                p_intake_sha = calculate_checksum(p_intake_ids)
                exp_p_intake_c = exp_dict.get("intakes")
                exp_p_intake_sha = exp_dict.get("intakes_sha256")

                if exp_p_intake_c is not None and len(p_intake_ids) != exp_p_intake_c:
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="snapshot",
                        source_id=f"intakes-{pkey}",
                        target_ids=p_intake_ids,
                        finding_type="COUNT_MISMATCH",
                        severity="BLOCKING",
                        expected={"count": exp_p_intake_c},
                        actual={"count": len(p_intake_ids)},
                    )
                    blocking_findings += 1

                if exp_p_intake_sha and p_intake_sha != exp_p_intake_sha:
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="snapshot",
                        source_id=f"intakes-{pkey}",
                        target_ids=p_intake_ids,
                        finding_type="CHECKSUM_MISMATCH",
                        severity="BLOCKING",
                        expected={"checksum": exp_p_intake_sha},
                        actual={"checksum": p_intake_sha},
                    )
                    blocking_findings += 1

                # Build migration-scoped listing actuals using the stored migrated IDs
                # from the proof. This avoids comparing against the whole-tenant listing
                # set (which would include rows from other partitions or pre-existing rows).
                # Normalize both sets to strings: psycopg returns UUID objects, proof stores strings.
                exp_listing_id_set: set[str] = {str(x) for x in (exp_dict.get("listing_ids") or [])}
                actual_listing_id_set: set[str] = {str(r["listing_id"]) for r in listing_rows}
                if "listing_ids" in exp_dict:
                    # Actuals = migrated IDs that now exist in the DB
                    p_listing_ids = sorted(exp_listing_id_set & actual_listing_id_set)
                else:
                    # Fallback: no stored IDs in proof (legacy proof without listing_ids)
                    # Use source filter only — same as before but with a comment explaining
                    p_listing_ids = [
                        str(r["listing_id"])
                        for r in listing_rows
                        if (p_src is None or r.get("source_id") == p_src)
                    ]
                p_listing_sha = calculate_checksum(sorted(p_listing_ids))
                exp_p_listing_c = exp_dict.get("listings")
                exp_p_listing_sha = exp_dict.get("listings_sha256")

                if exp_p_listing_c is not None and len(p_listing_ids) != exp_p_listing_c:
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_listing",
                        source_id=f"listings-{pkey}",
                        target_ids=p_listing_ids,
                        finding_type="COUNT_MISMATCH",
                        severity="BLOCKING",
                        expected={"count": exp_p_listing_c},
                        actual={"count": len(p_listing_ids)},
                    )
                    blocking_findings += 1

                if exp_p_listing_sha and p_listing_sha != exp_p_listing_sha:
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_listing",
                        source_id=f"listings-{pkey}",
                        target_ids=p_listing_ids,
                        finding_type="CHECKSUM_MISMATCH",
                        severity="BLOCKING",
                        expected={"checksum": exp_p_listing_sha},
                        actual={"checksum": p_listing_sha},
                    )
                    blocking_findings += 1

                # Build migration-scoped candidate actuals using the stored migrated IDs.
                # Normalize both sets to strings: psycopg returns UUID objects, proof stores strings.
                exp_candidate_id_set: set[str] = {str(x) for x in (exp_dict.get("candidate_ids") or [])}
                actual_candidate_id_set: set[str] = {str(r["candidate_site_id"]) for r in candidate_rows}
                if "candidate_ids" in exp_dict:
                    p_candidate_ids = sorted(exp_candidate_id_set & actual_candidate_id_set)
                else:
                    # Fallback: legacy proof without candidate_ids stored
                    p_candidate_ids = [str(r["candidate_site_id"]) for r in candidate_rows]
                p_candidate_sha = calculate_checksum(sorted(p_candidate_ids))
                exp_p_candidate_c = exp_dict.get("candidates")
                exp_p_candidate_sha = exp_dict.get("candidates_sha256")

                if exp_p_candidate_c is not None and len(p_candidate_ids) != exp_p_candidate_c:
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_candidate",
                        source_id=f"candidates-{pkey}",
                        target_ids=p_candidate_ids,
                        finding_type="COUNT_MISMATCH",
                        severity="BLOCKING",
                        expected={"count": exp_p_candidate_c},
                        actual={"count": len(p_candidate_ids)},
                    )
                    blocking_findings += 1

                if exp_p_candidate_sha and p_candidate_sha != exp_p_candidate_sha:
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_candidate",
                        source_id=f"candidates-{pkey}",
                        target_ids=p_candidate_ids,
                        finding_type="CHECKSUM_MISMATCH",
                        severity="BLOCKING",
                        expected={"checksum": exp_p_candidate_sha},
                        actual={"checksum": p_candidate_sha},
                    )
                    blocking_findings += 1
        else:
            exp_intake_c = in_mem_counts.get("intakes")
            exp_listing_c = in_mem_counts.get("listings")
            exp_candidate_c = in_mem_counts.get("candidates")
            exp_intake_sha = in_mem_shas.get("intakes")
            exp_listing_sha = in_mem_shas.get("listings")
            exp_candidate_sha = in_mem_shas.get("candidates")

            if exp_intake_c is not None and actual_intake_count != exp_intake_c:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="snapshot",
                    source_id="intakes",
                    target_ids=actual_intake_ids,
                    finding_type="COUNT_MISMATCH",
                    severity="BLOCKING",
                    expected={"count": exp_intake_c},
                    actual={"count": actual_intake_count},
                )
                blocking_findings += 1

            if exp_intake_sha and actual_intake_sha != exp_intake_sha:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="snapshot",
                    source_id="intakes",
                    target_ids=actual_intake_ids,
                    finding_type="CHECKSUM_MISMATCH",
                    severity="BLOCKING",
                    expected={"checksum": exp_intake_sha},
                    actual={"checksum": actual_intake_sha},
                )
                blocking_findings += 1

            if exp_listing_c is not None and actual_listing_count != exp_listing_c:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="legacy_listing",
                    source_id="listings",
                    target_ids=actual_listing_ids,
                    finding_type="COUNT_MISMATCH",
                    severity="BLOCKING",
                    expected={"count": exp_listing_c},
                    actual={"count": actual_listing_count},
                )
                blocking_findings += 1

            if exp_listing_sha and actual_listing_sha != exp_listing_sha:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="legacy_listing",
                    source_id="listings",
                    target_ids=actual_listing_ids,
                    finding_type="CHECKSUM_MISMATCH",
                    severity="BLOCKING",
                    expected={"checksum": exp_listing_sha},
                    actual={"checksum": actual_listing_sha},
                )
                blocking_findings += 1

            if exp_candidate_c is not None and actual_candidate_count != exp_candidate_c:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="legacy_candidate",
                    source_id="candidate_sites",
                    target_ids=actual_candidate_ids,
                    finding_type="COUNT_MISMATCH",
                    severity="BLOCKING",
                    expected={"count": exp_candidate_c},
                    actual={"count": actual_candidate_count},
                )
                blocking_findings += 1

            if exp_candidate_sha and actual_candidate_sha != exp_candidate_sha:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="legacy_candidate",
                    source_id="candidate_sites",
                    target_ids=actual_candidate_ids,
                    finding_type="CHECKSUM_MISMATCH",
                    severity="BLOCKING",
                    expected={"checksum": exp_candidate_sha},
                    actual={"checksum": actual_candidate_sha},
                )
                blocking_findings += 1

        evidence = self._load_intake_evidence(t_tenant, creators)
        # One record belongs to one source and one month, however often it is sent.
        for kind in RECORD_NAMESPACES:
            placed: dict[str, tuple[set[str], set[str]]] = {}
            for exp_dict in partition_proofs.values():
                for record_id in exp_dict.get(f"{kind[:-1]}_ids") or []:
                    for known, selector in zip(placed.setdefault(record_id, (set(), set())), ("source_id", "month"), strict=True):
                        known.update([exp_dict["selectors"][selector]] if exp_dict["selectors"][selector] else [])
            for record_id, (sources, months) in sorted(placed.items()):
                if len(sources) > 1 or len(months) > 1:
                    self._create_finding(
                        tenant_id=t_tenant, source_kind=f"legacy_{kind[:-1]}", source_id=record_id, target_ids=[record_id],
                        finding_type="COUNT_MISMATCH", severity="BLOCKING", expected={"mapped_in_one_partition": True},
                        actual={"source_ids": sorted(sources), "months": sorted(months)},
                    )
        # Originals are audited by themselves: a lost one may name any Listing.
        for item in evidence["all"]:
            drift = [issue for issue in item["drift"] if issue != "deleted"]
            if drift or item["origin"] == "original_intake_missing":
                self._create_finding(
                    tenant_id=t_tenant, source_kind="legacy_intake", source_id=item["key"],
                    target_ids=_valid_target_ids(item["key"]), finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                    expected={"original": item["claim"]}, actual={"issues": [*drift, *(
                        [item["origin"]] if item["origin"] != "persisted" else [])]},
                )
        for namespace, listing_id in sorted(creators["created"]):
            drift = self._listing_drift(t_tenant, listing_id, creators) if namespace == "listing" else []
            if drift:
                self._create_finding(
                    tenant_id=t_tenant, source_kind="legacy_listing", source_id=listing_id, target_ids=[listing_id],
                    finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                    expected={"original_listing_unchanged": True}, actual={"issues": drift},
                )
        if any("candidate_ids" in exp_dict for exp_dict in partition_proofs.values()):
            candidates_to_audit = {
                str(candidate_id) for exp_dict in partition_proofs.values() for candidate_id in (
                    *(exp_dict.get("candidate_ids") or []), *(exp_dict.get("candidate_bindings") or {}),
                    *(entry["target_id"] for entry in exp_dict["mapping_manifest"]["entries"]
                      if entry["namespace"] == "candidate"),
                )
            }
        else:
            candidates_to_audit = {str(candidate_id) for candidate_id in actual_candidate_ids}
        for cand_id in sorted(candidates_to_audit):
            finding = self._candidate_binding_finding(t_tenant, cand_id, evidence, creators)
            if finding is not None:
                self._create_finding(
                    tenant_id=t_tenant, source_kind="legacy_candidate", source_id=cand_id, severity="BLOCKING", **finding)

        pd_dup = self._execute(
            """
            SELECT listing_id, COUNT(*) as c
            FROM expansion.promotion_decisions
            WHERE tenant_id = %s AND status NOT IN ('REJECTED','COMPLETED','FAILED','SCORE_FAILED')
            GROUP BY listing_id
            HAVING COUNT(*) > 1
            """,
            (t_tenant,),
            tenant_id=t_tenant,
        )

        open_findings = self._execute(
            "SELECT COUNT(*) as n FROM workflow.reconciliation_findings WHERE tenant_id = %s AND status = 'OPEN'",
            (t_tenant,),
            tenant_id=t_tenant,
        )[0]["n"]
        blocking_findings = self._execute(
            "SELECT COUNT(*) as n FROM workflow.reconciliation_findings WHERE tenant_id = %s AND status = 'OPEN' AND severity = 'BLOCKING'",
            (t_tenant,),
            tenant_id=t_tenant,
        )[0]["n"]
        if hasattr(self.db_conn, "commit"):
            self.db_conn.commit()

        shadow_comparison_success = (len(pd_dup) == 0) and (blocking_findings == 0)

        return {
            "tenant_id": t_tenant,
            "intake_count": actual_intake_count,
            "listing_count": actual_listing_count,
            "candidate_count": actual_candidate_count,
            "intake_sha256": actual_intake_sha,
            "listing_sha256": actual_listing_sha,
            "candidate_sha256": actual_candidate_sha,
            "open_findings": open_findings,
            "blocking_findings": blocking_findings,
            "shadow_comparison_success": shadow_comparison_success,
            "proof_scope": "counts_and_ids_only_not_field_or_evidence_parity",
            "failures": {
                "duplicate_promotions": len(pd_dup),
                "blocking_reconciliation_findings": blocking_findings,
            },
        }


def inventory_intakes(engine: Any, tenant_id: str, *, source_id: str | None = None,
                      month: str | None = None, limit: int = 10000) -> dict[str, Any]:
    """Bounded operational input to the existing migration, never a cutover proof.

    Read physical records, not Operator projections (which hide legacy mirrors).
    Keep malformed history visible and compare only unambiguous logical IDs using
    the original backfill mapping. The caller owns/ closes the non-bootstrapping
    engine; every read here uses one repeatable-read, read-only snapshot.
    """
    from time import monotonic

    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore

    deadline = monotonic() + 30
    tenant_id = str(uuid.UUID(tenant_id))
    if not 1 <= limit <= 10000:
        raise ValueError("Invalid inventory limit")
    store = PostgresDocumentStore(engine)
    scoped = TenantScopedDocumentStore(store, tenant_id)
    collection = intake_schema._STATE_COLLECTIONS["intakes"]
    models: dict[str, Any] = {}
    ids: dict[str, set[str]] = {}
    facts: dict[str, set[tuple[str, str]]] = {}
    with engine.transaction():
        engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        engine.execute("SET LOCAL statement_timeout = '5s'")
        engine.execute("SET LOCAL lock_timeout = '1s'")
        engine.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
        engine.query_one("SELECT set_config('app.tenant_id', ?, true)", (tenant_id,))
        binding = engine.query_one(
            "SELECT current_setting('app.tenant_id') AS tenant_id, "
            "current_setting('transaction_read_only') AS read_only, "
            "current_setting('transaction_isolation') AS isolation, "
            "pg_current_snapshot()::text AS snapshot, transaction_timestamp() AS captured_at"
        )
        if (binding["tenant_id"] != tenant_id or binding["read_only"] != "on"
                or binding["isolation"] != "repeatable read"):
            raise ValueError("Unverified inventory context")
        binding.update({"source_selector_sha256": hashlib.sha256(source_id.encode()).hexdigest() if source_id else None,
                        "month": month, "month_basis": "UTC", "row_limit_per_model": limit,
                        "logical_key_basis": "legacy_prospective_v2_bridge_and_native_declared_UUID_not_cutover_proof",
                        "mapping_transformation_version": MAPPING_VERSION})
        unattributed_bridge_keys = None
        for model in ("legacy_documents", "bridge_documents", "native_rows"):
            engine.execute("SAVEPOINT inventory_model")
            result = {"status": "available", "counts": {"observed": 0, "selected": 0, "excluded": 0, "unknown": 0},
                      "findings": {}}
            model_ids: set[str] = set()
            model_facts: list[tuple[str, tuple[str, str]]] = []
            try:
                if model == "native_rows":
                    rows = engine.query(
                        'SELECT intake_id AS "id", tenant_id AS "tenantId", source_id AS "sourceId", '
                        'submitted_at AS "submittedAt", submitter_subject_id AS "submittedBy", '
                        'processing_state AS "stage", intake_method AS "intakeMethod", version, '
                        'original_url AS "originalUrl", heat_zone_id AS "heatZoneId", '
                        'brand_id AS "brandId", region_id AS "regionId", assigned_area_id AS "assignedAreaId" '
                        'FROM intake.intakes WHERE tenant_id = ? ORDER BY intake_id LIMIT ?',
                        (tenant_id, limit + 1),
                    )
                else:
                    physical_collection = scoped._collection(collection) if model == "legacy_documents" else collection
                    # Metadata bounds are checked before invoking the existing
                    # decoder. Do not load every tenant through list_all().
                    rows = engine.query(
                        "SELECT doc_id, octet_length(data) AS bytes FROM odp_runtime.durable_documents "
                        "WHERE collection = ? AND (? OR starts_with(doc_id, ?)) ORDER BY doc_id LIMIT ?",
                        (physical_collection, model == "legacy_documents", tenant_id + ":", limit + 1),
                    )
                    if model == "bridge_documents":
                        unattributed_bridge_keys = engine.query_one(
                            "SELECT count(*) AS n FROM odp_runtime.durable_documents WHERE collection = ? "
                            "AND doc_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:.+$'",
                            (collection,),
                        )["n"]
                    if sum(row["bytes"] for row in rows) > 32 * 1024 * 1024:
                        raise ValueError("payload_limit_exceeded")
                if len(rows) > limit:
                    raise ValueError("row_limit_exceeded")
                result["counts"]["observed"] = len(rows)
                for stored in rows:
                    if monotonic() >= deadline:
                        raise ValueError("inventory_deadline_exceeded")
                    errors: dict[str, str] = {}
                    try:
                        if model == "native_rows":
                            value = stored
                        elif model == "legacy_documents":
                            value = scoped.get(collection, stored["doc_id"])
                        else:
                            wrapped = store.get(collection, stored["doc_id"])
                            if (not isinstance(wrapped, dict)
                                    or set(wrapped) != {"_tenant_id", "_state_key", "value"}
                                    or wrapped["_tenant_id"] != tenant_id
                                    or not isinstance(wrapped["_state_key"], str)
                                    or stored["doc_id"] != tenant_id + ":" + wrapped["_state_key"]):
                                raise ValueError("Invalid bridge storage binding")
                            value = intake_schema.DurableAssistedIntakeStore._unwrap(wrapped)
                        if (not isinstance(value, dict) or (model == "bridge_documents"
                                and not {"intake_id", "scope"}.issubset(value))):
                            raise ValueError("Invalid Intake document")
                        row, errors = _normalize_intake(value)
                        if "tenantId" not in errors and str(uuid.UUID(row["tenantId"])) != tenant_id:
                            errors["tenantId"] = "INVALID_SCOPE"
                        if model != "native_rows":
                            storage_id = stored["doc_id"] if model == "legacy_documents" else wrapped["_state_key"]
                            if row.get("id") != storage_id:
                                errors["id"] = "STATE_MAPPING_CONFLICT"
                        if not errors and model == "bridge_documents":
                            try:
                                uuid.UUID(row["id"])
                            except (ValueError, TypeError, AttributeError):
                                errors["id"] = "MISSING_EVIDENCE"
                        if not errors:
                            logical_id = (str(uuid.UUID(row["id"])) if model in {"bridge_documents", "native_rows"} else
                                ensure_uuid(row["id"], tenant_id=tenant_id, namespace="intake", preserve_uuid=False))
                            recorded_month = _partition_month(row["submittedAt"])
                            model_facts.append((logical_id, (row["sourceId"], recorded_month)))
                            if ((source_id is not None and row["sourceId"] != source_id)
                                    or (month is not None and recorded_month != month)):
                                result["counts"]["excluded"] += 1
                                continue
                            model_ids.add(logical_id)
                            result["counts"]["selected"] += 1
                            continue
                    except Exception:
                        # Neither decoder errors nor source fields are printable.
                        # An SQL error aborts the savepoint and is caught below.
                        errors = {"document": "MALFORMED_OR_UNREADABLE"}
                    result["counts"]["unknown"] += 1
                    for field, kind in errors.items():
                        key = f"{kind}:{field}"
                        result["findings"][key] = result["findings"].get(key, 0) + 1
                # Detect a transaction aborted by a per-document read failure.
                engine.query_one("SELECT 1 AS ok")
                if result["counts"]["unknown"]:
                    result["status"] = "findings"
                for logical_id, fact in model_facts:
                    facts.setdefault(logical_id, set()).add(fact)
                ids[model] = model_ids
            except Exception as exc:
                engine.execute("ROLLBACK TO SAVEPOINT inventory_model")
                code = getattr(exc, "sqlstate", None)
                reason = {"42P01": "schema_absent", "3F000": "schema_absent", "42501": "permission_denied"}.get(code, "query_or_data_error")
                if type(exc) is ValueError and str(exc) in {"row_limit_exceeded", "payload_limit_exceeded", "inventory_deadline_exceeded"}:
                    reason = str(exc)
                result = {"status": "unavailable", "counts": None, "findings": {reason: 1}}
            finally:
                engine.execute("RELEASE SAVEPOINT inventory_model")
            models[model] = result

    comparable = len(ids) == 3 and all(value["status"] == "available" for value in models.values())
    conflicts = sum(len(values) > 1 for values in facts.values())
    coverage = {"bridge_storage_scope": "tenant_prefixed_keys_only",
                "unattributed_bridge_keys": unattributed_bridge_keys,
                "scope_history_conflicting_logical_ids": conflicts}
    complete = comparable and unattributed_bridge_keys == 0 and conflicts == 0
    selected_sets = list(ids.values())
    logical = {"status": "complete" if complete else "partial",
               "selected_union_lower_bound": len(set().union(*selected_sets)),
               "selected_union": len(set().union(*selected_sets)) if complete else None,
               "overlap": {f"{left}__{right}": len(ids[left] & ids[right])
                           for left in ids for right in ids if left < right}}
    return {"action": "inventory", "status": "complete" if complete else "incomplete",
            "partition_presence": ("nonempty" if logical["selected_union_lower_bound"] else "empty" if complete else "unknown"),
            "proof_scope": "counts_and_ids_only_not_field_or_evidence_parity",
            "binding": binding, "models": models, "coverage": coverage, "logical_ids": logical}


def _inventory_cli(dsn: str, tenant_id: str, *, source_id: str | None, month: str | None,
                   limit: int) -> dict[str, Any]:
    """Own a bounded pool without bootstrap/validation, including failure cleanup."""
    from urllib.parse import quote

    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    from shared.infrastructure.persistence.postgresql import PostgresEngine

    # Retain the CLI's libpq DSN as well as URL contract. Engine validates a URL;
    # the supplied pool is the actual connection owner, not a second connection.
    params = conninfo_to_dict(dsn)
    database_url = "postgresql:///" + quote(params.get("dbname", "postgres"), safe="")
    pool = ConnectionPool(dsn, min_size=1, max_size=1, open=False, timeout=5,
                          kwargs={"row_factory": dict_row, "connect_timeout": 5})
    engine = None
    pool_logger = logging.getLogger("psycopg.pool")
    was_disabled = pool_logger.disabled
    pool_logger.disabled = True  # libpq diagnostics can contain source/connection data.
    try:
        pool.open(wait=True, timeout=5)
        engine = PostgresEngine(database_url, pool=pool, bootstrap=False, validate_schema=False)
        return inventory_intakes(engine, tenant_id, source_id=source_id, month=month, limit=limit)
    finally:
        if engine is not None:
            engine.close()
        pool.close()
        pool_logger.disabled = was_disabled


def prove_migration_copy_cleanup(source_path: Path, copy_path: Path, *,
                                 migration_ref: str, tenant_id: str) -> dict[str, Any]:
    """The original migration offline-copy proof, used by this CLI and the release drill.

    The source is opened read-only; SQLite backup includes committed WAL data.
    Never overwrite an old proof or clean the original. This proves isolated
    staging cleanup only, not live release rollback, writer fencing or restore.
    """
    source_path, copy_path = source_path.resolve(strict=True), copy_path.resolve()
    if source_path == copy_path or copy_path.exists():
        raise ValueError("MIGRATION_NEW_DISTINCT_COPY_REQUIRED")
    tenant_id = str(uuid.UUID(tenant_id))
    source = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)
    try:
        before_hash = hashlib.sha256(source.serialize()).hexdigest()
        original_count = source.execute("SELECT count(*) FROM intakes WHERE tenant_id=?", (tenant_id,)).fetchone()[0]
        # Exclusive creation preserves prior evidence even if a copy failed.
        with copy_path.open("xb"):
            pass
        copy = sqlite3.connect(copy_path)
        try:
            source.backup(copy)
            before = copy.execute("SELECT count(*) FROM intakes WHERE tenant_id=?", (tenant_id,)).fetchone()[0]
            other_before = copy.execute("SELECT count(*) FROM intakes WHERE tenant_id<>?", (tenant_id,)).fetchone()[0]
            deleted = IntakeMigrator(copy, migration_ref=migration_ref).rollback_migration(
                tenant_id=tenant_id, isolated_copy=True)
            after = copy.execute("SELECT count(*) FROM intakes WHERE tenant_id=?", (tenant_id,)).fetchone()[0]
            other_after = copy.execute("SELECT count(*) FROM intakes WHERE tenant_id<>?", (tenant_id,)).fetchone()[0]
        finally:
            copy.close()
        after_hash = hashlib.sha256(source.serialize()).hexdigest()
        original_after = source.execute("SELECT count(*) FROM intakes WHERE tenant_id=?", (tenant_id,)).fetchone()[0]
        if before_hash != after_hash or original_count != original_after or other_before != other_after:
            raise ValueError("MIGRATION_COPY_PROOF_SOURCE_OR_OTHER_TENANT_CHANGED")
        return {"environment": "isolated-staging-copy", "scoped_to_tenant": tenant_id,
            "copy_path": str(copy_path), "rows_before": before, "rows_deleted": deleted, "rows_after": after,
            "other_tenant_rows_untouched": other_after, "staging_record_untouched": original_after,
            "source_snapshot_sha256_before": before_hash, "source_snapshot_sha256_after": after_hash,
            "source_unchanged": True, "live_rollback_qualified": False}
    finally:
        source.close()


def main() -> None:
    """CLI entrypoint for executable staging backfill, verification, and rollback."""
    parser = argparse.ArgumentParser(description="Assisted Listing Intake Migration CLI (ODP-INTAKE-MIGRATION-001)")
    parser.add_argument("--action", choices=["inventory", "backfill", "verify", "rollback", "schema-upgrade", "schema-rollback"], default="backfill")
    parser.add_argument("--tenant-id", type=str, default=None, help="Target tenant UUID (required for all data actions)")
    parser.add_argument("--inventory-limit", type=int, default=10000, help="Inventory row bound per model (1..10000)")
    parser.add_argument("--source-id", type=str, default=None, help="Source system ID filter")
    parser.add_argument("--month", type=str, default=None, help="YYYY-MM UTC instant-month partition filter (all actions)")
    parser.add_argument("--migration-ref", type=str, default="ODP-INTAKE-MIGRATION-001", help="Migration reference identifier")
    parser.add_argument("--dry-run", action="store_true", help="Execute without committing transaction")
    parser.add_argument("--resume", action="store_true", help="Resume backfill skipping existing records")
    parser.add_argument("--input-file", type=str, default=None, help="JSON file containing legacy inputs")
    parser.add_argument("--db-dsn", "--dsn", "--db-uri", dest="db_dsn", type=str, default=None, help="Database connection DSN or URL")
    parser.add_argument("--sqlite-path", type=str, default=None, help="Path to SQLite database file")

    parser.add_argument("--rollback-copy-path", type=str, help="New isolated SQLite proof copy; source remains intact")

    args = parser.parse_args()

    import os
    import sys

    env_dsn = (
        os.environ.get("ODAY_DATABASE_URL")
        or os.environ.get("INTAKE_TEST_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
    )
    dsn = args.db_dsn or (None if args.sqlite_path else env_dsn)

    if args.action == "inventory":
        # Branch before connecting the writable migrator or applying any schema.
        # Never echo argparse values, raw exception messages, source data or DSNs.
        try:
            if not args.tenant_id or not dsn or args.sqlite_path:
                raise ValueError("Explicit tenant and PostgreSQL target required")
            tenant = str(uuid.UUID(args.tenant_id))
            if (not 1 <= args.inventory_limit <= 10000
                    or (args.month is not None and not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", args.month))
                    or (args.source_id is not None and not args.source_id.strip())
                    or args.input_file or args.dry_run or args.resume):
                raise ValueError("Invalid inventory arguments")
        except ValueError:
            print('{"action":"inventory","status":"error","reason":"invalid_inventory_arguments"}')
            sys.exit(2)
        try:
            result = _inventory_cli(dsn, tenant, source_id=args.source_id, month=args.month, limit=args.inventory_limit)
        except Exception:
            print('{"action":"inventory","status":"unavailable","reason":"connection_or_transaction_error"}')
            sys.exit(1)
        print(json.dumps(result, indent=2))
        sys.exit(0 if result["status"] == "complete" else 1)

    if args.action in {"backfill", "verify", "rollback"}:
        try:
            args.tenant_id = str(uuid.UUID(args.tenant_id))
        except (TypeError, ValueError, AttributeError):
            parser.error("An explicit valid tenant UUID is required")
    if args.action == "rollback":
        # Branch before opening a writable target or applying schema. The only
        # cleanup CLI is the original offline-copy release proof, never §5.2.
        if (args.db_dsn or not args.sqlite_path or not args.rollback_copy_path
                or args.input_file or args.dry_run or args.resume):
            parser.error("Rollback requires a SQLite source and a new --rollback-copy-path; live rollback uses the governed release owner")
        try:
            result = prove_migration_copy_cleanup(Path(args.sqlite_path), Path(args.rollback_copy_path),
                migration_ref=args.migration_ref, tenant_id=args.tenant_id)
        except Exception:
            print('{"action":"rollback","status":"error","reason":"isolated_copy_proof_failed"}')
            sys.exit(1)
        print(json.dumps(result, indent=2))
        return
    if args.rollback_copy_path:
        parser.error("--rollback-copy-path is only valid for isolated rollback proof")
    if args.db_dsn and args.sqlite_path:
        parser.error("Specify either --db-dsn or --sqlite-path, not both")
    if not dsn and not args.sqlite_path:
        print("Error: No database connection target provided. Specify --db-dsn/--dsn, --sqlite-path, or set ODAY_DATABASE_URL.", file=sys.stderr)
        sys.exit(1)

    if dsn:
        try:
            import psycopg
            conn = psycopg.connect(dsn, autocommit=False)
        except Exception:
            import psycopg2
            conn = psycopg2.connect(dsn)
    else:
        import sqlite3
        conn = sqlite3.connect(args.sqlite_path)

    try:
        migrator = IntakeMigrator(conn, migration_ref=args.migration_ref)
        migrator.apply_schema()

        if args.action == "schema-upgrade":
            print("Schema upgrade applied successfully.")
            return
        elif args.action == "schema-rollback":
            migrator.rollback_schema()
            print("Schema downgrade applied successfully.")
            return

        legacy_intakes = []
        legacy_listings = []
        legacy_candidates = []
        parser_release = None

        if args.input_file:
            with open(args.input_file, encoding="utf-8") as f:
                data = json.load(f)
                legacy_intakes = data.get("legacy_intakes", [])
                legacy_listings = data.get("legacy_listings", [])
                legacy_candidates = data.get("legacy_candidates", [])
                parser_release = data.get("parser_release")

        if args.action == "backfill":
            res = migrator.backfill(
                legacy_intakes=legacy_intakes,
                legacy_listings=legacy_listings,
                legacy_candidates=legacy_candidates,
                dry_run=args.dry_run,
                resume=args.resume,
                tenant_id=args.tenant_id,
                source_id=args.source_id,
                month=args.month,
                parser_release=parser_release,
            )
            print(json.dumps(res, indent=2))
        elif args.action == "verify":
            res = migrator.verify_shadow_comparison(tenant_id=args.tenant_id)
            if hasattr(conn, "commit"):
                conn.commit()
            print(json.dumps(res, indent=2))
            if not res.get("shadow_comparison_success"):
                sys.exit(1)
    finally:
        if hasattr(conn, "close"):
            conn.close()


if __name__ == "__main__":
    main()
