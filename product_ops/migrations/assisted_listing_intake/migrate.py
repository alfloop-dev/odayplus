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


def _intake_url_sha256_candidates(row: dict[str, Any]) -> list[str]:
    """Collect raw and normalized SHA-256 digests for an Intake's recorded URLs."""
    hashes: set[str] = set()
    for key in ("canonicalUrl", "originalUrl"):
        raw_url = row.get(key)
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
    match_res = intake.get("matchResult")
    target_conflict = match_res is not None and not isinstance(match_res, dict)
    match_outcome: str | None = None
    raw_targets: list[str] = []
    if isinstance(match_res, dict):
        outcome_val = match_res.get("outcome")
        if isinstance(outcome_val, str) and outcome_val.strip():
            match_outcome = outcome_val.strip()
        elif outcome_val is not None:
            target_conflict = True
        raw_match_target = match_res.get("targetListingId")
        if raw_match_target is not None and raw_match_target != "":
            if isinstance(raw_match_target, str) and raw_match_target.strip():
                raw_targets.append(raw_match_target)
            else:
                target_conflict = True
    for key in ("resolved_listing_id", "resolvedListingId"):
        raw_val = intake.get(key)
        if raw_val is not None and raw_val != "":
            if isinstance(raw_val, str) and raw_val.strip():
                raw_targets.append(raw_val)
            else:
                target_conflict = True

    mapped_pairs: dict[str, str] = {}
    for raw_target in raw_targets:
        mapped_uuid = ensure_uuid(
            raw_target,
            tenant_id=tenant_id,
            namespace="listing",
            preserve_uuid=False,
        )
        if mapped_uuid is None:
            target_conflict = True
        else:
            mapped_pairs.setdefault(mapped_uuid, raw_target)

    if len(mapped_pairs) > 1:
        target_conflict = True
    declared_target_uuid: str | None = None
    declared_target_id: str | None = None
    if len(mapped_pairs) == 1:
        declared_target_uuid, declared_target_id = next(iter(mapped_pairs.items()))

    is_explicit_resolved = (
        declared_target_uuid is not None
        and not target_conflict
        and intake.get("stage") == "READY"
        and match_outcome in (None, "NEW", "REVISION", "EXACT_DUPLICATE")
    )
    return {
        "declared_target_id": declared_target_id,
        "declared_target_uuid": declared_target_uuid,
        "match_outcome": match_outcome,
        "target_conflict": target_conflict,
        "is_explicit_resolved": is_explicit_resolved,
    }


def _quarantined_intake_source_history(row: dict[str, Any], tenant_id: str) -> dict[str, Any]:
    """Capture minimal attribution conflict evidence for a quarantined raw Intake."""
    target_info = _extract_intake_target(row, tenant_id)
    return {
        **{
            key: row.get(key)
            for key in (
                "id",
                "tenantId",
                "stage",
                "submittedAt",
                "submittedBy",
                "intakeMethod",
                "version",
                "sourceId",
                "originalUrl",
                "canonicalUrl",
            )
        },
        "urlSha256Candidates": _intake_url_sha256_candidates(row),
        "declaredTargetListingId": target_info["declared_target_id"],
        "declaredTargetListingUuid": target_info["declared_target_uuid"],
        "matchOutcome": target_info["match_outcome"],
        "targetConflict": target_info["target_conflict"],
    }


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
    if row.get("stage") not in {
        "SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "AWAITING_ASSISTED_ENTRY",
        "RETRIEVING", "PARSING", "MATCHING", "NEEDS_REVIEW", "READY", "QUARANTINED", "FAILED", "CANCELLED",
    }:
        errors["stage"] = "STATE_MAPPING_CONFLICT"
    if row.get("intakeMethod") not in {"URL", "MANUAL", "CSV", "APPROVED_FEED", "OPERATOR_SNAPSHOT"}:
        errors["intakeMethod"] = "MISSING_EVIDENCE"
    if not isinstance(row.get("sourceId"), str) or not row["sourceId"].strip():
        errors["sourceId"] = "MISSING_EVIDENCE"
    if row.get("intakeMethod") == "URL" and not row.get("originalUrl"):
        errors["originalUrl"] = "MISSING_EVIDENCE"
    for key in ("originalUrl", "canonicalUrl"):
        if row.get(key) is not None and not isinstance(row[key], str):
            errors[key] = "STATE_MAPPING_CONFLICT"
    if row.get("sourcePolicyState") not in {None, "APPROVED_RETRIEVAL", "ASSISTED_ENTRY_ONLY", "AUTH_REQUIRED", "SOURCE_BLOCKED", "POLICY_UNKNOWN"}:
        errors["sourcePolicyState"] = "STATE_MAPPING_CONFLICT"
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
            if entry.get("_existed"):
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
        return rows

    def _begin_mapping(self, tenant_id: str) -> None:
        self._mapping_tenant, self._mapping_entries = tenant_id, {}
        self._mapping_accepted = set()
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
                    raise ValueError("MIGRATION_MAPPING_ENTRY_CONFLICT")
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
                        if entry.get("target_source_id") != row.get("source_id"):
                            raise ValueError("MIGRATION_MAPPING_SOURCE_OWNER_CHANGED")
                        if (proof["actual"].get("rollback_disposition") == "ROLLED_BACK"
                                and _mapping_row_sha256(row) != entry["created_row_sha256"]):
                            raise ValueError("MIGRATION_MAPPING_RETIRED_TARGET_CHANGED")
                        return {"creator_migration_id": reference["migration_id"],
                            "creator_finding_id": str(proof["finding_id"]),
                            "creator_entry_sha256": canonical_sha256(entry)}
        raise ValueError("MIGRATION_MAPPING_EXISTING_TARGET_UNPROVEN")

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
            if not rows:
                raise ValueError("MIGRATION_MAPPING_TARGET_MISSING")
            if previous.get("target_source_id") != rows[0].get("source_id"):
                raise ValueError("MIGRATION_MAPPING_SOURCE_OWNER_CHANGED")
            if not previous["created"]:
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
                raise ValueError("MIGRATION_MAPPING_BINDING_UNPROVEN")
            table, column = entry["target_table"], entry["target_column"]
            rows = self._execute(f"SELECT * FROM {table} WHERE {column}=%s AND tenant_id=%s",
                (entry["target_id"], self._mapping_tenant), tenant_id=self._mapping_tenant)
            if not rows:
                if entry["created_row_sha256"] is not None:
                    raise ValueError("MIGRATION_MAPPING_TARGET_MISSING")
                continue  # A planned key rejected before target creation is not a mapping.
            actual = _mapping_row_sha256(rows[0])
            if entry["created_row_sha256"] is None:
                entry["created_row_sha256"] = actual
                entry["target_source_id"] = rows[0].get("source_id")
            elif not entry["created"] and actual != entry["created_row_sha256"]:
                raise ValueError("MIGRATION_MAPPING_REUSED_TARGET_CHANGED")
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

    def _intake_transition_history(self, tenant_id: str, intake_uuid: str) -> dict[str, Any]:
        """Read persisted sequence_no=1 transition source_history for an Intake."""
        rows = self._execute(
            "SELECT reason_text FROM intake.intake_stage_transitions "
            "WHERE tenant_id = %s AND intake_id = %s AND sequence_no = 1",
            (tenant_id, intake_uuid),
            tenant_id=tenant_id,
        )
        if not rows:
            return {}
        decoded = _decode_json_object(rows[0].get("reason_text"))
        if not decoded:
            return {}
        history = decoded.get("source_history")
        return history if isinstance(history, dict) else {}

    def _load_intake_attribution_context(
        self,
        tenant_id: str,
        listing_uuid: str,
        listing_source_id: str,
        clean_url_sha: str | None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Load open quarantined-intake conflicts matching this Listing or URL."""
        rows = self._execute(
            "SELECT finding_id, source_id, actual "
            "FROM workflow.reconciliation_findings "
            "WHERE tenant_id = %s AND source_kind = 'snapshot' "
            "AND severity = 'BLOCKING' AND status = 'OPEN'",
            (tenant_id,),
            tenant_id=tenant_id,
        )
        listing_conflicts: list[dict[str, Any]] = []
        url_conflicts: list[dict[str, Any]] = []
        for row in rows:
            actual = _decode_json_object(row.get("actual"))
            if not actual:
                continue
            history = actual.get("source_history")
            if not isinstance(history, dict):
                continue
            declared_uuid = _strict_uuid(history.get("declaredTargetListingUuid"))
            src = history.get("sourceId")
            url_hashes = history.get("urlSha256Candidates")
            url_hash_set = (
                {h for h in url_hashes if isinstance(h, str) and h}
                if isinstance(url_hashes, list)
                else set()
            )
            info = {
                "finding_id": _strict_uuid(row.get("finding_id")),
                "source_id": row.get("source_id"),
                "intake_source_id": src,
                "source_registered": self._source_registered(src),
                "declared_target_listing_uuid": declared_uuid,
                "target_conflict": bool(history.get("targetConflict")),
            }
            if declared_uuid == listing_uuid:
                listing_conflicts.append(info)
            elif (
                clean_url_sha is not None
                and clean_url_sha in url_hash_set
                and declared_uuid is None
                and (not info["source_registered"] or src == listing_source_id)
            ):
                url_conflicts.append(info)
        return {
            "quarantined_listing_conflicts": listing_conflicts,
            "quarantined_url_conflicts": url_conflicts,
        }

    def _resolve_candidate_intake(
        self,
        tenant_id: str,
        listing_uuid: str,
        listing_source_id: Any,
        url_sha: str | None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Prove the unique Intake belonging to a Candidate's Listing.

        Shared by initial backfill, resume verification, and shadow comparison.
        Never uses an OR lookup, row-order guess, silent fallback, or fabricated UUID.
        """
        if (
            not isinstance(listing_source_id, str)
            or not listing_source_id.strip()
            or listing_source_id != listing_source_id.strip()
        ):
            return None, {
                "finding_type": "MISSING_EVIDENCE",
                "expected": {"listing_source_id": "registered non-empty source_id"},
                "actual": {"listing_id": listing_uuid, "source_id": listing_source_id},
                "target_ids": [],
            }

        clean_url_sha = url_sha.strip() if isinstance(url_sha, str) and url_sha.strip() else None
        q_ctx = self._load_intake_attribution_context(
            tenant_id, listing_uuid, listing_source_id, clean_url_sha
        )
        q_listing_conflicts = q_ctx["quarantined_listing_conflicts"]
        if q_listing_conflicts:
            has_unregistered = any(not c["source_registered"] for c in q_listing_conflicts)
            return None, {
                "finding_type": "MISSING_EVIDENCE" if has_unregistered else "AMBIGUOUS_IDENTITY",
                "expected": {"no_quarantined_conflicting_intake": True},
                "actual": {
                    "listing_id": listing_uuid,
                    "source_id": listing_source_id,
                    "resolution_basis": "quarantined_intake_target",
                    "quarantined_intake_source_ids": sorted(
                        str(c["source_id"]) for c in q_listing_conflicts
                    ),
                    "quarantined_finding_ids": _valid_target_ids(
                        *(c["finding_id"] for c in q_listing_conflicts)
                    ),
                },
                "target_ids": [],
            }

        # Stage 1: explicit resolved_listing_id binding (allows cross-source match resolution
        # only when unique, canonical UUID, registered source_id, and resolved READY state).
        resolved_rows = self._execute(
            "SELECT i.intake_id, i.source_id, i.resolved_listing_id, i.canonical_url_sha256, "
            "i.processing_state, mc.outcome AS match_case_outcome "
            "FROM intake.intakes i "
            "LEFT JOIN identity.match_cases mc "
            "ON mc.intake_id = i.intake_id AND mc.tenant_id = i.tenant_id "
            "WHERE i.tenant_id = %s AND i.resolved_listing_id = %s",
            (tenant_id, listing_uuid),
            tenant_id=tenant_id,
        )
        invalid_resolved_ids = [
            r.get("intake_id") for r in resolved_rows if _strict_uuid(r.get("intake_id")) is None
        ]
        if invalid_resolved_ids:
            return None, {
                "finding_type": "STATE_MAPPING_CONFLICT",
                "expected": {"valid_canonical_intake_uuid": True},
                "actual": {
                    "listing_id": listing_uuid,
                    "resolution_basis": "resolved_listing_id",
                    "invalid_intake_ids": [_raw_id_for_json(v) for v in invalid_resolved_ids],
                },
                "target_ids": [],
            }
        if len(resolved_rows) > 1:
            matched_ids = sorted(
                uid for r in resolved_rows if (uid := _strict_uuid(r["intake_id"])) is not None
            )
            return None, {
                "finding_type": "AMBIGUOUS_IDENTITY",
                "expected": {"unique_intake_for_listing": True},
                "actual": {
                    "listing_id": listing_uuid,
                    "resolution_basis": "resolved_listing_id",
                    "matching_intake_ids": matched_ids,
                },
                "target_ids": matched_ids,
            }
        if len(resolved_rows) == 1:
            row = resolved_rows[0]
            intake_uuid = _strict_uuid(row["intake_id"])
            assert intake_uuid is not None
            intake_source = row.get("source_id")
            if not self._source_registered(intake_source):
                return None, {
                    "finding_type": "MISSING_EVIDENCE",
                    "expected": {"intake_source_id": "registered non-empty source_id"},
                    "actual": {
                        "listing_id": listing_uuid,
                        "intake_id": intake_uuid,
                        "source_id": intake_source,
                        "resolution_basis": "resolved_listing_id",
                    },
                    "target_ids": [intake_uuid],
                }
            processing_state = row.get("processing_state")
            match_case_outcome = row.get("match_case_outcome")
            history = self._intake_transition_history(tenant_id, intake_uuid)
            history_outcome = history.get("matchOutcome")
            target_conflict = bool(history.get("targetConflict"))
            declared_uuid = _strict_uuid(history.get("declaredTargetListingUuid"))
            if declared_uuid is not None and declared_uuid != listing_uuid:
                return None, {
                    "finding_type": "STATE_MAPPING_CONFLICT",
                    "expected": {"declared_target_listing_id": listing_uuid},
                    "actual": {
                        "listing_id": listing_uuid,
                        "intake_id": intake_uuid,
                        "declared_target_listing_uuid": declared_uuid,
                        "resolution_basis": "resolved_listing_id",
                    },
                    "target_ids": [intake_uuid],
                }
            if (
                target_conflict
                or match_case_outcome in ("POSSIBLE_MATCH", "QUARANTINED")
                or history_outcome in ("POSSIBLE_MATCH", "QUARANTINED")
                or processing_state != "READY"
            ):
                is_ambiguous = (
                    target_conflict
                    or match_case_outcome == "POSSIBLE_MATCH"
                    or history_outcome == "POSSIBLE_MATCH"
                    or processing_state == "NEEDS_REVIEW"
                )
                return None, {
                    "finding_type": "AMBIGUOUS_IDENTITY" if is_ambiguous else "STATE_MAPPING_CONFLICT",
                    "expected": {"processing_state": "READY", "resolved_match_outcome": True},
                    "actual": {
                        "listing_id": listing_uuid,
                        "intake_id": intake_uuid,
                        "processing_state": processing_state,
                        "match_case_outcome": match_case_outcome,
                        "history_match_outcome": history_outcome,
                        "target_conflict": target_conflict,
                        "resolution_basis": "resolved_listing_id",
                    },
                    "target_ids": [intake_uuid],
                }
            return intake_uuid, None

        # Stage 2: unlinked same-source URL match only when no explicit resolved_listing_id exists.
        if clean_url_sha is None:
            return None, {
                "finding_type": "ORPHAN_REFERENCE",
                "expected": {"intake_exists": True},
                "actual": {
                    "intake_exists": False,
                    "listing_id": listing_uuid,
                    "canonical_url_sha256_present": False,
                },
                "target_ids": [],
            }

        q_url_conflicts = q_ctx["quarantined_url_conflicts"]
        if q_url_conflicts:
            has_unregistered = any(not c["source_registered"] for c in q_url_conflicts)
            return None, {
                "finding_type": "MISSING_EVIDENCE" if has_unregistered else "AMBIGUOUS_IDENTITY",
                "expected": {"no_quarantined_conflicting_intake": True},
                "actual": {
                    "listing_id": listing_uuid,
                    "source_id": listing_source_id,
                    "resolution_basis": "quarantined_intake_url",
                    "quarantined_intake_source_ids": sorted(
                        str(c["source_id"]) for c in q_url_conflicts
                    ),
                    "quarantined_finding_ids": _valid_target_ids(
                        *(c["finding_id"] for c in q_url_conflicts)
                    ),
                },
                "target_ids": [],
            }

        url_rows = self._execute(
            "SELECT i.intake_id, i.source_id, i.resolved_listing_id, "
            "i.processing_state, mc.outcome AS match_case_outcome "
            "FROM intake.intakes i "
            "LEFT JOIN identity.match_cases mc "
            "ON mc.intake_id = i.intake_id AND mc.tenant_id = i.tenant_id "
            "WHERE i.tenant_id = %s AND i.canonical_url_sha256 = %s",
            (tenant_id, clean_url_sha),
            tenant_id=tenant_id,
        )
        other_listing_ids: list[str] = []
        missing_source_ids: list[str] = []
        same_source_unlinked_ids: list[str] = []
        unresolved_same_source_ids: list[str] = []
        unresolved_same_source_ambiguous = False
        ambiguous_target_conflict_ids: list[str] = []
        other_source_unlinked_ids: list[str] = []
        for row in url_rows:
            raw_uid = row.get("intake_id")
            uid = _strict_uuid(raw_uid)
            if uid is None:
                return None, {
                    "finding_type": "STATE_MAPPING_CONFLICT",
                    "expected": {"valid_canonical_intake_uuid": True},
                    "actual": {
                        "listing_id": listing_uuid,
                        "resolution_basis": "canonical_url_sha256",
                        "invalid_intake_id": _raw_id_for_json(raw_uid),
                    },
                    "target_ids": [],
                }
            raw_resolved = row.get("resolved_listing_id")
            if raw_resolved is not None:
                resolved_uid = _strict_uuid(raw_resolved)
                if resolved_uid is None:
                    return None, {
                        "finding_type": "STATE_MAPPING_CONFLICT",
                        "expected": {"valid_canonical_resolved_listing_uuid": True},
                        "actual": {
                            "listing_id": listing_uuid,
                            "intake_id": uid,
                            "invalid_resolved_listing_id": _raw_id_for_json(raw_resolved),
                            "resolution_basis": "canonical_url_sha256",
                        },
                        "target_ids": [uid],
                    }
                if resolved_uid != listing_uuid:
                    other_listing_ids.append(uid)
                    continue

            history = self._intake_transition_history(tenant_id, uid)
            if history.get("targetConflict"):
                ambiguous_target_conflict_ids.append(uid)
                continue
            declared_raw = history.get("declaredTargetListingUuid")
            declared_uuid = _strict_uuid(declared_raw) if declared_raw is not None else None
            if declared_uuid is not None and declared_uuid != listing_uuid:
                other_listing_ids.append(uid)
                continue

            src = row.get("source_id")
            if not isinstance(src, str) or not src.strip() or src != src.strip():
                missing_source_ids.append(uid)
            elif src == listing_source_id:
                processing_state = row.get("processing_state")
                match_case_outcome = row.get("match_case_outcome")
                history_outcome = history.get("matchOutcome")
                if (
                    match_case_outcome in ("POSSIBLE_MATCH", "QUARANTINED")
                    or history_outcome in ("POSSIBLE_MATCH", "QUARANTINED")
                    or processing_state != "READY"
                ):
                    unresolved_same_source_ids.append(uid)
                    if (
                        match_case_outcome == "POSSIBLE_MATCH"
                        or history_outcome == "POSSIBLE_MATCH"
                        or processing_state == "NEEDS_REVIEW"
                    ):
                        unresolved_same_source_ambiguous = True
                else:
                    same_source_unlinked_ids.append(uid)
            else:
                other_source_unlinked_ids.append(uid)

        if missing_source_ids:
            sorted_missing = sorted(missing_source_ids)
            return None, {
                "finding_type": "MISSING_EVIDENCE",
                "expected": {"intake_source_id": "registered non-empty source_id"},
                "actual": {
                    "listing_id": listing_uuid,
                    "source_id": listing_source_id,
                    "missing_source_intake_ids": sorted_missing,
                    "same_source_intake_ids": sorted(same_source_unlinked_ids),
                    "resolution_basis": "canonical_url_sha256",
                },
                "target_ids": sorted_missing,
            }
        if ambiguous_target_conflict_ids:
            sorted_conflicts = sorted(ambiguous_target_conflict_ids)
            return None, {
                "finding_type": "AMBIGUOUS_IDENTITY",
                "expected": {"unambiguous_intake_target": True},
                "actual": {
                    "listing_id": listing_uuid,
                    "source_id": listing_source_id,
                    "conflicting_target_intake_ids": sorted_conflicts,
                    "resolution_basis": "canonical_url_sha256",
                },
                "target_ids": sorted_conflicts,
            }
        if unresolved_same_source_ids:
            sorted_unresolved = sorted(unresolved_same_source_ids)
            return None, {
                "finding_type": "AMBIGUOUS_IDENTITY" if unresolved_same_source_ambiguous else "STATE_MAPPING_CONFLICT",
                "expected": {"processing_state": "READY", "resolved_match_outcome": True},
                "actual": {
                    "listing_id": listing_uuid,
                    "source_id": listing_source_id,
                    "unresolved_same_source_intake_ids": sorted_unresolved,
                    "resolution_basis": "canonical_url_sha256",
                },
                "target_ids": sorted_unresolved,
            }
        if len(same_source_unlinked_ids) > 1:
            sorted_same = sorted(same_source_unlinked_ids)
            return None, {
                "finding_type": "AMBIGUOUS_IDENTITY",
                "expected": {"unique_intake_for_listing": True},
                "actual": {
                    "listing_id": listing_uuid,
                    "source_id": listing_source_id,
                    "matching_intake_ids": sorted_same,
                    "resolution_basis": "canonical_url_sha256",
                },
                "target_ids": sorted_same,
            }
        if len(same_source_unlinked_ids) == 1:
            matched_id = same_source_unlinked_ids[0]
            if not self._source_registered(listing_source_id):
                return None, {
                    "finding_type": "MISSING_EVIDENCE",
                    "expected": {"listing_source_id": "registered non-empty source_id"},
                    "actual": {
                        "listing_id": listing_uuid,
                        "intake_id": matched_id,
                        "source_id": listing_source_id,
                        "resolution_basis": "canonical_url_sha256",
                    },
                    "target_ids": [matched_id],
                }
            return matched_id, None

        return None, {
            "finding_type": "ORPHAN_REFERENCE",
            "expected": {"intake_exists": True},
            "actual": {
                "intake_exists": False,
                "listing_id": listing_uuid,
                "source_id": listing_source_id,
                "other_listing_intake_ids": sorted(other_listing_ids),
                "other_source_intake_ids": sorted(other_source_unlinked_ids),
                "resolution_basis": "canonical_url_sha256",
            },
            "target_ids": [],
        }

    def _validate_existing_candidate_binding(
        self,
        tenant_id: str,
        candidate_uuid: str,
        expected_listing_uuid: str,
        expected_property_uuid: str,
        listing_source_id: Any,
        url_sha: str | None,
        *,
        expected_decision_uuid: str | None = None,
        expected_intake_uuid_override: str | None = None,
        expected_audit_uuid: str | None = None,
        expected_outbox_uuid: str | None = None,
        expected_candidate_row_sha256: str | None = None,
        expected_promotion_row_sha256: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Validate persisted candidate_sites <-> promotion_decisions <-> intakes <-> audit/outbox binding."""
        cand_rows = self._execute(
            "SELECT * FROM expansion.candidate_sites WHERE candidate_site_id = %s AND tenant_id = %s",
            (candidate_uuid, tenant_id),
            tenant_id=tenant_id,
        )
        if not cand_rows:
            return False, None

        c_row = cand_rows[0]
        raw_c_prop = c_row.get("property_id")
        raw_c_listing = c_row.get("source_listing_id")
        raw_c_dec = c_row.get("promotion_decision_id")
        actual_candidate_property_id = _strict_uuid(raw_c_prop)
        actual_source_listing_id = _strict_uuid(raw_c_listing)
        actual_candidate_decision_id = _strict_uuid(raw_c_dec)
        actual_candidate_status = c_row.get("status")

        promo_rows = (
            self._execute(
                "SELECT * FROM expansion.promotion_decisions WHERE promotion_decision_id = %s AND tenant_id = %s",
                (actual_candidate_decision_id, tenant_id),
                tenant_id=tenant_id,
            )
            if actual_candidate_decision_id is not None
            else []
        )
        p_row = promo_rows[0] if promo_rows else None
        actual_decision_id = _strict_uuid(p_row.get("promotion_decision_id")) if p_row else None
        actual_decision_listing_id = _strict_uuid(p_row.get("listing_id")) if p_row else None
        actual_decision_property_id = _strict_uuid(p_row.get("property_id")) if p_row else None
        actual_decision_intake_id = _strict_uuid(p_row.get("intake_id")) if p_row else None
        actual_decision_candidate_id = _strict_uuid(p_row.get("candidate_site_id")) if p_row else None
        actual_decision_status = p_row.get("status") if p_row else None
        actual_decision_type = p_row.get("decision_type") if p_row else None
        actual_decision_migration_ref = p_row.get("migration_ref") if p_row else None

        intake_rows = (
            self._execute(
                "SELECT intake_id, source_id, resolved_listing_id FROM intake.intakes "
                "WHERE intake_id = %s AND tenant_id = %s",
                (actual_decision_intake_id, tenant_id),
                tenant_id=tenant_id,
            )
            if actual_decision_intake_id is not None
            else []
        )
        i_row = intake_rows[0] if intake_rows else None
        actual_existing_intake_id = _strict_uuid(i_row.get("intake_id")) if i_row else None
        listing_exists = bool(
            self._execute(
                "SELECT 1 FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                (expected_listing_uuid, tenant_id),
                tenant_id=tenant_id,
            )
        )
        property_exists = bool(
            self._execute(
                "SELECT 1 FROM identity.properties WHERE property_id = %s AND tenant_id = %s",
                (expected_property_uuid, tenant_id),
                tenant_id=tenant_id,
            )
        )
        actual_candidate_row_sha256 = _mapping_row_sha256(c_row)
        actual_promotion_row_sha256 = _mapping_row_sha256(p_row) if p_row is not None else None

        audit_rows = self._execute(
            "SELECT audit_event_id, decision_id, result FROM audit.audit_events "
            "WHERE tenant_id = %s AND resource_type = 'CandidateSite' AND resource_id = %s "
            "AND event_type = 'CANDIDATE_BACKFILL' AND action = 'BACKFILL'",
            (tenant_id, candidate_uuid),
            tenant_id=tenant_id,
        )
        audit_ok = any(
            (audit_uid := _strict_uuid(r.get("audit_event_id"))) is not None
            and (expected_audit_uuid is None or audit_uid == expected_audit_uuid)
            and actual_decision_id is not None
            and _strict_uuid(r.get("decision_id")) == actual_decision_id
            and r.get("result") == "SUCCEEDED"
            for r in audit_rows
        )

        outbox_rows = self._execute(
            "SELECT outbox_event_id, payload FROM workflow.outbox_events "
            "WHERE tenant_id = %s AND aggregate_type = 'CandidateSite' AND aggregate_id = %s "
            "AND event_type = 'CandidateSitePromoted'",
            (tenant_id, candidate_uuid),
            tenant_id=tenant_id,
        )
        outbox_ok = False
        for r in outbox_rows:
            ob_uid = _strict_uuid(r.get("outbox_event_id"))
            if ob_uid is None or (expected_outbox_uuid is not None and ob_uid != expected_outbox_uuid):
                continue
            payload = _decode_json_object(r.get("payload"))
            if (
                payload is not None
                and _strict_uuid(payload.get("candidate_site_id")) == candidate_uuid
                and isinstance(payload.get("status"), str)
                and payload["status"].strip() not in ("", "REJECTED", "FAILED")
            ):
                outbox_ok = True
                break

        existing_actual = {
            "source_listing_id": actual_source_listing_id,
            "raw_source_listing_id": _raw_id_for_json(raw_c_listing),
            "candidate_property_id": actual_candidate_property_id,
            "raw_candidate_property_id": _raw_id_for_json(raw_c_prop),
            "candidate_status": actual_candidate_status,
            "candidate_promotion_decision_id": actual_candidate_decision_id,
            "raw_candidate_promotion_decision_id": _raw_id_for_json(raw_c_dec),
            "decision_id": actual_decision_id,
            "decision_listing_id": actual_decision_listing_id,
            "decision_property_id": actual_decision_property_id,
            "decision_intake_id": actual_decision_intake_id,
            "decision_candidate_site_id": actual_decision_candidate_id,
            "decision_status": actual_decision_status,
            "decision_type": actual_decision_type,
            "decision_migration_ref": actual_decision_migration_ref,
            "existing_intake_id": actual_existing_intake_id,
            "existing_intake_source_id": i_row.get("source_id") if i_row else None,
            "existing_intake_resolved_listing_id": _strict_uuid(i_row.get("resolved_listing_id")) if i_row else None,
            "listing_exists": listing_exists,
            "property_exists": property_exists,
            "candidate_row_sha256": actual_candidate_row_sha256,
            "promotion_row_sha256": actual_promotion_row_sha256,
            "audit_ok": audit_ok,
            "outbox_ok": outbox_ok,
        }

        expected_intake_uuid, intake_finding = self._resolve_candidate_intake(
            tenant_id, expected_listing_uuid, listing_source_id, url_sha
        )
        effective_expected_intake = (
            expected_intake_uuid_override if expected_intake_uuid_override is not None else expected_intake_uuid
        )

        binding_invalid = (
            not listing_exists
            or not property_exists
            or actual_candidate_status in (None, "REJECTED", "SCORING_FAILED")
            or actual_source_listing_id != expected_listing_uuid
            or actual_candidate_property_id != expected_property_uuid
            or actual_candidate_decision_id is None
            or actual_decision_id is None
            or actual_decision_id != actual_candidate_decision_id
            or (expected_decision_uuid is not None and actual_decision_id != expected_decision_uuid)
            or (p_row is not None and p_row.get("candidate_site_id") is not None and actual_decision_candidate_id != candidate_uuid)
            or actual_decision_listing_id != expected_listing_uuid
            or actual_decision_property_id != expected_property_uuid
            or actual_decision_status != "COMPLETED"
            or actual_decision_type != "LEGACY_RECONCILED"
            or not isinstance(actual_decision_migration_ref, str)
            or not actual_decision_migration_ref.strip()
            or (expected_candidate_row_sha256 is not None and actual_candidate_row_sha256 != expected_candidate_row_sha256)
            or (expected_promotion_row_sha256 is not None and actual_promotion_row_sha256 != expected_promotion_row_sha256)
            or not audit_ok
            or not outbox_ok
        )
        if binding_invalid:
            return True, {
                "finding_type": "STATE_MAPPING_CONFLICT",
                "expected": {
                    "listing_id": expected_listing_uuid,
                    "property_id": expected_property_uuid,
                    "intake_id": effective_expected_intake,
                    "promotion_decision_id": expected_decision_uuid or actual_candidate_decision_id,
                    "decision_status": "COMPLETED",
                    "decision_type": "LEGACY_RECONCILED",
                    "audit_event_id": expected_audit_uuid,
                    "outbox_event_id": expected_outbox_uuid,
                    "candidate_row_sha256": expected_candidate_row_sha256,
                    "promotion_row_sha256": expected_promotion_row_sha256,
                    "audit_ok": True,
                    "outbox_ok": True,
                },
                "actual": existing_actual,
                "target_ids": _valid_target_ids(candidate_uuid, actual_decision_id, expected_decision_uuid),
            }

        if expected_intake_uuid is None:
            assert intake_finding is not None
            return True, {
                "finding_type": intake_finding["finding_type"],
                "expected": intake_finding["expected"],
                "actual": {**intake_finding["actual"], "existing_binding": existing_actual},
                "target_ids": _valid_target_ids(
                    candidate_uuid, actual_decision_id, *(intake_finding.get("target_ids") or [])
                ),
            }

        if (
            (expected_intake_uuid_override is not None and expected_intake_uuid != expected_intake_uuid_override)
            or actual_decision_intake_id != effective_expected_intake
            or actual_existing_intake_id != effective_expected_intake
        ):
            return True, {
                "finding_type": "STATE_MAPPING_CONFLICT",
                "expected": {
                    "listing_id": expected_listing_uuid,
                    "property_id": expected_property_uuid,
                    "intake_id": effective_expected_intake,
                },
                "actual": existing_actual,
                "target_ids": _valid_target_ids(
                    candidate_uuid,
                    actual_decision_id,
                    actual_decision_intake_id,
                    expected_intake_uuid,
                    expected_intake_uuid_override,
                ),
            }

        return True, None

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
        legacy_intakes = []
        try:
            self._begin_mapping(target_tenant)
            registered_parser = self.register_sources_and_parsers(
                sources=sources, parser_release=parser_release, tenant_id=target_tenant,
            )

            reconciled_count = 0
            skipped_count = 0
            quarantined_count = 0
            findings_count = 0
            intake_quarantined = 0
            intake_excluded = 0
            for row, errors in normalized_inputs:
                # Exclude only on unambiguous scope, before saving unrelated history
                # failures into this tenant's findings. Missing/conflicting scope
                # still fails closed rather than being hidden by a source filter.
                foreign_tenant = "tenantId" not in errors and str(uuid.UUID(row["tenantId"])) != target_tenant
                foreign_source = _source_partition_excluded(source_id, row.get("sourceId"), errors)
                if foreign_tenant or foreign_source:
                    intake_excluded += 1
                    continue
                if not errors:
                    legacy_intakes.append(row)
                    continue
                if errors:
                    intake_quarantined += 1
                    quarantined_count += 1
                    findings_count += 1
                    finding_type = "INVALID_SCOPE" if "INVALID_SCOPE" in errors.values() else next(iter(errors.values()))
                    self._create_finding(
                        tenant_id=target_tenant, source_kind="legacy_intake",
                        source_id=str(row.get("id") or "unknown-intake"), target_ids=[],
                        finding_type=finding_type, severity="BLOCKING",
                        expected={"valid_source_history_and_scope": True},
                        actual={
                            "invalid_fields": errors,
                            "source_history": _quarantined_intake_source_history(row, target_tenant),
                        },
                    )

            # Normalize the two legacy resource forms once, before either can
            # contribute address/source facts to another record's pre-pass.
            listing_to_address: dict[str, Any] = {}
            listing_to_month: dict[str, str | None] = {}
            listing_owners: dict[str, tuple[Any, str]] = {}
            intake_resolved_listings: dict[str, str] = {}
            scoped_listings: list[tuple[Any, Any, str]] = []
            scoped_candidates: list[tuple[Any, Any, str | None]] = []
            resource_excluded = {"legacy_listing": 0, "legacy_candidate": 0}
            resource_quarantined = {"legacy_listing": 0, "legacy_candidate": 0}
            resource_mapped_records = {"legacy_listing": 0, "legacy_candidate": 0}

            for kind, records in (("legacy_listing", legacy_listings), ("legacy_candidate", legacy_candidates)):
                for record in records:
                    is_listing = kind == "legacy_listing"
                    listing = record if is_listing else get_val(record, "listing")
                    candidate = None if is_listing else get_val(record, "candidate_site")
                    address = None if is_listing else get_val(record, "address")
                    resource_source, foreign, errors = _legacy_resource_scope(
                        target_tenant, *((record,) if is_listing else (record, listing, candidate, address)),
                    )
                    if foreign:
                        resource_excluded[kind] += 1
                        continue
                    record_id = (get_val(listing, "listing_id") or get_val(listing, "id")) if is_listing else (
                        get_val(candidate, "candidate_site_id") or get_val(record, "id")
                    )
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
                        resource_excluded[kind] += 1
                        continue
                    if not errors and resource_source is not None and not self._execute(
                        "SELECT source_id FROM intake.source_registry WHERE source_id = %s", (resource_source,),
                    ):
                        errors["sourceId"] = "MISSING_EVIDENCE"
                    if errors:
                        findings_count += 1
                        quarantined_count += 1
                        resource_quarantined[kind] += 1
                        self._create_finding(
                            tenant_id=target_tenant, source_kind=kind,
                            source_id=str(record_id or "unknown-resource"), target_ids=[],
                            finding_type="INVALID_SCOPE" if "INVALID_SCOPE" in errors.values() else next(iter(errors.values())),
                            severity="BLOCKING", expected={"consistent_recorded_scope_and_owner": True},
                            actual={"invalid_fields": errors},
                        )
                        continue
                    if is_listing:
                        scoped_listings.append((record, record_id, resource_source))
                    else:
                        scoped_candidates.append((record, listing_id, resource_source))

            for draft, lst_id, _ in scoped_candidates:
                addr = get_val(draft, "address")
                if lst_id and addr:
                    listing_to_address[self._map_key("listing", lst_id)] = addr

            in_partition_listing_months: dict[str, set[str]] = {}
            intake_address_candidates: dict[str, list[tuple[str, dict[str, Any]]]] = {}
            newly_created_resolved_listings: dict[str, str] = {}
            for intake in legacy_intakes:
                if str(uuid.UUID(intake["tenantId"])) != target_tenant:
                    continue
                i_source = intake["sourceId"]
                i_date_str = intake["submittedAt"]
                i_month = _partition_month(i_date_str)
                target_info = _extract_intake_target(intake, target_tenant)
                lst_uuid = target_info["declared_target_uuid"]
                if not lst_uuid:
                    continue
                intake_uuid = ensure_uuid(
                    intake.get("id"),
                    tenant_id=target_tenant,
                    namespace="intake",
                    preserve_uuid=False,
                )
                in_source_scope = self._source_registered(i_source)
                in_month_scope = month is None or (i_month is not None and i_month == month)
                if in_source_scope and in_month_scope and target_info["is_explicit_resolved"]:
                    if intake_uuid:
                        intake_resolved_listings[intake_uuid] = lst_uuid
                    if i_month:
                        in_partition_listing_months.setdefault(lst_uuid, set()).add(i_month)
                    # A match target may belong to another source. Its observation
                    # cannot redefine the existing Listing's own source identity.
                    parsed = intake.get("parsedFields") or {}
                    if parsed.get("address"):
                        intake_address_candidates.setdefault(lst_uuid, []).append(
                            (
                                intake_uuid or "",
                                {
                                    "normalized_address": parsed.get("address"),
                                    "raw_address": parsed.get("address"),
                                    "latitude": parsed.get("latitude"),
                                    "longitude": parsed.get("longitude"),
                                },
                            )
                        )

            for lst_uuid, months in in_partition_listing_months.items():
                listing_to_month[lst_uuid] = min(months)
            for lst_uuid, candidates in intake_address_candidates.items():
                if lst_uuid not in listing_to_address:
                    listing_to_address[lst_uuid] = min(candidates, key=lambda item: item[0])[1]

            processed_intake_uuids: list[str] = []
            processed_listing_uuids: list[str] = []
            processed_candidate_uuids: list[str] = []
            attempted_intake_uuids: set[str] = set()
            attempted_listing_uuids: set[str] = set()
            attempted_candidate_uuids: set[str] = set()
            candidate_bindings: dict[str, dict[str, str]] = {}

            # Load prior persisted candidate bindings from active proofs of this batch
            # so resume=True can validate against original attribution evidence.
            prior_candidate_bindings: dict[str, dict[str, str]] = {}
            for _proof in self._mapping_proofs(target_tenant, self.migration_ref):
                if _proof["actual"].get("rollback_disposition") == "ROLLED_BACK":
                    continue
                for _cid, _binding in (_proof["expected"].get("candidate_bindings") or {}).items():
                    if isinstance(_binding, dict):
                        prior_candidate_bindings[_cid] = _binding

            # 1. Backfill Intakes
            for legacy_intake in legacy_intakes:
                l_id = legacy_intake.get("id")
                i_tenant = str(uuid.UUID(legacy_intake["tenantId"]))
                i_source = legacy_intake["sourceId"]
                i_date_str = legacy_intake["submittedAt"]
                i_month = _partition_month(i_date_str)
                target_info = _extract_intake_target(legacy_intake, i_tenant)

                if not self._execute("SELECT source_id FROM intake.source_registry WHERE source_id = %s", (i_source,)):
                    findings_count += 1
                    quarantined_count += 1
                    intake_quarantined += 1
                    unreg_uid = ensure_uuid(
                        l_id, tenant_id=i_tenant, namespace="intake", preserve_uuid=False
                    )
                    if unreg_uid:
                        attempted_intake_uuids.add(unreg_uid)
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="legacy_intake", source_id=l_id,
                        target_ids=[], finding_type="MISSING_EVIDENCE", severity="BLOCKING",
                        expected={"registered_source": True},
                        actual={
                            "source_id": i_source,
                            "source_history": _quarantined_intake_source_history(legacy_intake, i_tenant),
                        },
                    )
                    continue
                if month:
                    if not i_month or i_month != month:
                        findings_count += 1
                        quarantined_count += 1
                        oom_uid = ensure_uuid(
                            l_id, tenant_id=i_tenant, namespace="intake", preserve_uuid=False
                        )
                        if oom_uid:
                            attempted_intake_uuids.add(oom_uid)
                        self._create_finding(
                            tenant_id=i_tenant,
                            source_kind="snapshot",
                            source_id=l_id,
                            target_ids=[],
                            finding_type="INVALID_SCOPE",
                            severity="WARNING",
                            expected={"month_partition": month},
                            actual={"month_partition": i_month},
                        )
                        intake_quarantined += 1
                        continue

                intake_uuid = self._map_key("intake", l_id)
                attempted_intake_uuids.add(intake_uuid)

                if resume:
                    existing_intake = self._execute(
                        "SELECT intake_id, source_id, resolved_listing_id FROM intake.intakes "
                        "WHERE intake_id = %s AND tenant_id = %s",
                        (intake_uuid, i_tenant), tenant_id=i_tenant,
                    )
                    if existing_intake and existing_intake[0]["source_id"] != i_source:
                        findings_count += 1
                        quarantined_count += 1
                        intake_quarantined += 1
                        self._create_finding(tenant_id=i_tenant, source_kind="legacy_intake", source_id=l_id,
                            target_ids=[intake_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                            expected={"source_id": existing_intake[0]["source_id"]}, actual={"source_id": i_source})
                        continue
                    if existing_intake:
                        raw_existing_resolved = existing_intake[0].get("resolved_listing_id")
                        existing_resolved_uuid = (
                            _strict_uuid(raw_existing_resolved) if raw_existing_resolved is not None else None
                        )
                        if raw_existing_resolved is not None and existing_resolved_uuid is None:
                            findings_count += 1
                            quarantined_count += 1
                            intake_quarantined += 1
                            self._create_finding(
                                tenant_id=i_tenant, source_kind="legacy_intake", source_id=l_id,
                                target_ids=[intake_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                                expected={"valid_canonical_resolved_listing_uuid": True},
                                actual={"invalid_resolved_listing_id": _raw_id_for_json(raw_existing_resolved)},
                            )
                            continue
                        if (
                            target_info["is_explicit_resolved"]
                            and existing_resolved_uuid is not None
                            and existing_resolved_uuid != target_info["declared_target_uuid"]
                        ):
                            findings_count += 1
                            quarantined_count += 1
                            intake_quarantined += 1
                            self._create_finding(
                                tenant_id=i_tenant, source_kind="legacy_intake", source_id=l_id,
                                target_ids=[intake_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                                expected={"resolved_listing_id": target_info["declared_target_uuid"]},
                                actual={"resolved_listing_id": existing_resolved_uuid},
                            )
                            continue
                        self._accept_mapping("intake", l_id)
                        skipped_count += 1
                        if intake_uuid not in processed_intake_uuids:
                            processed_intake_uuids.append(intake_uuid)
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
                    findings_count += 1
                    self._create_finding(
                        tenant_id=i_tenant,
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
                            "source_history": {
                                **{
                                    key: legacy_intake.get(key)
                                    for key in (
                                        "id", "tenantId", "stage", "submittedAt", "submittedBy",
                                        "intakeMethod", "version", "sourcePolicyState",
                                        "originalUrl", "canonicalUrl", "sourceId",
                                    )
                                },
                                "declaredTargetListingId": target_info["declared_target_id"],
                                "declaredTargetListingUuid": target_info["declared_target_uuid"],
                                "matchOutcome": target_info["match_outcome"],
                                "targetIsExplicitResolved": target_info["is_explicit_resolved"],
                                "targetConflict": target_info["target_conflict"],
                            },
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
                    and legacy_intake.get("captureMethod") in {"SERVER_RETRIEVAL", "OPERATOR_UPLOAD", "APPROVED_FEED", "MANUAL_ENTRY"}
                    and all(isinstance(legacy_intake.get(key), str) and legacy_intake[key].strip()
                            for key in ("mediaType", "retentionClass", "encryptionKeyRef"))
                )
                if not snapshot_valid:
                    findings_count += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="snapshot", source_id=l_id,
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
                            findings_count += 1
                            self._create_finding(
                                tenant_id=i_tenant,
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
                processed_intake_uuids.append(intake_uuid)

            # 2. Backfill Listings
            for legacy_lst, l_id, i_source in scoped_listings:
                listing_uuid = self._map_key("listing", l_id)
                attempted_listing_uuids.add(listing_uuid)
                i_tenant = target_tenant

                lst_month = listing_to_month.get(listing_uuid)
                if not lst_month:
                    date_str = (
                        get_val(legacy_lst, "submittedAt")
                        or get_val(legacy_lst, "submitted_at")
                        or get_val(legacy_lst, "observedAt")
                        or get_val(legacy_lst, "observed_at")
                        or get_val(legacy_lst, "firstSeenAt")
                    )
                    lst_month = _partition_month(date_str)
                    if lst_month:
                        listing_to_month[listing_uuid] = lst_month

                if month:
                    if not lst_month or lst_month != month:
                        findings_count += 1
                        quarantined_count += 1
                        resource_quarantined["legacy_listing"] += 1
                        self._create_finding(
                            tenant_id=i_tenant,
                            source_kind="legacy_listing",
                            source_id=l_id,
                            target_ids=[listing_uuid],
                            finding_type="INVALID_SCOPE",
                            severity="WARNING",
                            expected={"month_partition": month},
                            actual={"month_partition": lst_month},
                        )
                        continue

                if resume:
                    check_exists = "SELECT listing_id, source_id FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s"
                    existing = self._execute(check_exists, (listing_uuid, i_tenant), tenant_id=i_tenant)
                    if existing and existing[0]["source_id"] != i_source:
                        findings_count += 1
                        quarantined_count += 1
                        resource_quarantined["legacy_listing"] += 1
                        self._create_finding(
                            tenant_id=i_tenant, source_kind="legacy_listing", source_id=l_id,
                            target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                            expected={"source_id": existing[0]["source_id"]}, actual={"source_id": i_source},
                        )
                        continue
                    if existing:
                        errors = self._native_revision_errors(i_tenant, listing_uuid)
                        if errors:
                            findings_count += 1
                            quarantined_count += 1
                            resource_quarantined["legacy_listing"] += 1
                            self._create_finding(
                                tenant_id=i_tenant, source_kind="legacy_listing", source_id=l_id,
                                target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                                expected={"native_current_revision": "readable original native material and fingerprint"},
                                actual={"errors": errors},
                            )
                            continue
                        skipped_count += 1
                        self._accept_mapping("listing", l_id)
                        if listing_uuid not in processed_listing_uuids:
                            processed_listing_uuids.append(listing_uuid)
                        resource_mapped_records["legacy_listing"] += 1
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
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_listing"] += 1
                    self._create_finding(
                        tenant_id=i_tenant,
                        source_kind="legacy_listing",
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
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_listing"] += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="legacy_listing", source_id=l_id,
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
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_listing"] += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="legacy_listing", source_id=l_id,
                        target_ids=[listing_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"sourceUrl": "supported original native URL identity"},
                        actual={"sourceUrl": "UNSUPPORTED_URL_IDENTITY"},
                    )
                    continue
                if source_listing_id is None and url_sha is None:
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_listing"] += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="legacy_listing", source_id=l_id,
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
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_listing"] += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="legacy_listing", source_id=l_id,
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
                    findings_count += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="identity", source_id=l_id,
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
                        findings_count += 1
                        quarantined_count += 1
                        self._create_finding(
                            tenant_id=i_tenant,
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

                processed_listing_uuids.append(listing_uuid)
                resource_mapped_records["legacy_listing"] += 1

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
            for legacy_cand, lst_id, c_source in scoped_candidates:
                candidate_site = get_val(legacy_cand, "candidate_site")
                c_id = get_val(candidate_site, "candidate_site_id") or get_val(legacy_cand, "id")
                status = get_val(legacy_cand, "status") or "CANDIDATE"

                candidate_uuid = self._map_key("candidate", c_id)
                listing_uuid = self._map_key("listing", lst_id)
                attempted_candidate_uuids.add(candidate_uuid)
                i_tenant = target_tenant

                # Real month partition comes from legacy evidence only
                c_month = listing_to_month.get(listing_uuid)
                if not c_month:
                    date_str = (
                        get_val(legacy_cand, "submittedAt")
                        or get_val(legacy_cand, "submitted_at")
                        or get_val(candidate_site, "submittedAt")
                        or get_val(candidate_site, "submitted_at")
                    )
                    c_month = _partition_month(date_str)

                if month:
                    if not c_month or c_month != month:
                        findings_count += 1
                        quarantined_count += 1
                        resource_quarantined["legacy_candidate"] += 1
                        self._create_finding(
                            tenant_id=i_tenant,
                            source_kind="legacy_candidate",
                            source_id=c_id,
                            target_ids=[candidate_uuid],
                            finding_type="INVALID_SCOPE",
                            severity="BLOCKING",
                            expected={"month_partition": month},
                            actual={"month_partition": c_month},
                        )
                        continue

                self._execute("SELECT 1", tenant_id=i_tenant)

                prop_row = self._execute(
                    "SELECT property_id, source_id, canonical_url_sha256 FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                    (listing_uuid, i_tenant),
                    tenant_id=i_tenant,
                )
                if not prop_row:
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_candidate"] += 1
                    self._create_finding(
                        tenant_id=i_tenant,
                        source_kind="legacy_candidate",
                        source_id=c_id,
                        target_ids=[candidate_uuid],
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"listing_exists": True},
                        actual={"listing_exists": False},
                    )
                    continue

                if c_source is not None and c_source != prop_row[0]["source_id"]:
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_candidate"] += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="legacy_candidate", source_id=c_id,
                        target_ids=[candidate_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"source_id": prop_row[0]["source_id"]}, actual={"source_id": c_source},
                    )
                    continue
                if source_id and prop_row[0]["source_id"] != source_id:
                    resource_excluded["legacy_candidate"] += 1
                    continue
                errors = self._native_revision_errors(i_tenant, listing_uuid)
                if errors:
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_candidate"] += 1
                    self._create_finding(
                        tenant_id=i_tenant, source_kind="legacy_candidate", source_id=c_id,
                        target_ids=[candidate_uuid], finding_type="STATE_MAPPING_CONFLICT", severity="BLOCKING",
                        expected={"native_current_revision": "readable original native material and fingerprint"},
                        actual={"errors": errors},
                    )
                    continue
                raw_prop_id = prop_row[0]["property_id"]
                prop_uuid = _strict_uuid(raw_prop_id)
                if prop_uuid is None:
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_candidate"] += 1
                    self._create_finding(
                        tenant_id=i_tenant,
                        source_kind="legacy_candidate",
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

                if resume:
                    prior_binding = prior_candidate_bindings.get(candidate_uuid)
                    expected_dec_uuid = ensure_uuid(
                        c_id, tenant_id=i_tenant, namespace="promotion", preserve_uuid=False
                    )
                    expected_audit_uuid = ensure_uuid(
                        c_id, tenant_id=i_tenant, namespace="audit", preserve_uuid=False
                    )
                    expected_outbox_uuid = ensure_uuid(
                        c_id, tenant_id=i_tenant, namespace="outbox", preserve_uuid=False
                    )
                    cand_entry = self._mapping_entries.get(("candidate", c_id))
                    promo_entry = self._mapping_entries.get(("promotion", c_id))
                    expected_cand_sha = cand_entry.get("created_row_sha256") if cand_entry else None
                    expected_promo_sha = promo_entry.get("created_row_sha256") if promo_entry else None
                    expected_intake_override = (
                        prior_binding.get("intake_id") if prior_binding else None
                    )
                    if prior_binding and (
                        prior_binding.get("listing_id") != listing_uuid
                        or prior_binding.get("property_id") != prop_uuid
                    ):
                        findings_count += 1
                        quarantined_count += 1
                        resource_quarantined["legacy_candidate"] += 1
                        self._create_finding(
                            tenant_id=i_tenant,
                            source_kind="legacy_candidate",
                            source_id=c_id,
                            target_ids=_valid_target_ids(candidate_uuid, prior_binding.get("promotion_decision_id")),
                            finding_type="STATE_MAPPING_CONFLICT",
                            severity="BLOCKING",
                            expected={
                                "listing_id": prior_binding.get("listing_id"),
                                "property_id": prior_binding.get("property_id"),
                            },
                            actual={
                                "listing_id": listing_uuid,
                                "property_id": prop_uuid,
                            },
                        )
                        continue
                    exists, binding_finding = self._validate_existing_candidate_binding(
                        i_tenant,
                        candidate_uuid,
                        listing_uuid,
                        prop_uuid,
                        listing_source_id,
                        url_sha,
                        expected_decision_uuid=(
                            prior_binding.get("promotion_decision_id") if prior_binding else expected_dec_uuid
                        ),
                        expected_intake_uuid_override=expected_intake_override,
                        expected_audit_uuid=(
                            prior_binding.get("audit_event_id") if prior_binding else expected_audit_uuid
                        ),
                        expected_outbox_uuid=(
                            prior_binding.get("outbox_event_id") if prior_binding else expected_outbox_uuid
                        ),
                        expected_candidate_row_sha256=expected_cand_sha,
                        expected_promotion_row_sha256=expected_promo_sha,
                    )
                    if exists and binding_finding is not None:
                        findings_count += 1
                        quarantined_count += 1
                        resource_quarantined["legacy_candidate"] += 1
                        self._create_finding(
                            tenant_id=i_tenant,
                            source_kind="legacy_candidate",
                            source_id=c_id,
                            target_ids=binding_finding["target_ids"],
                            finding_type=binding_finding["finding_type"],
                            severity="BLOCKING",
                            expected=binding_finding["expected"],
                            actual=binding_finding["actual"],
                        )
                        continue
                    if exists:
                        skipped_count += 1
                        self._accept_mapping("candidate", c_id)
                        self._accept_mapping("listing", lst_id)
                        for _ns in ("promotion", "outbox", "audit"):
                            if (_ns, c_id) in self._mapping_entries:
                                self._accept_mapping(_ns, c_id)
                        resolved_intake_id, _ = self._resolve_candidate_intake(
                            i_tenant, listing_uuid, listing_source_id, url_sha
                        )
                        if prior_binding:
                            candidate_bindings[candidate_uuid] = dict(prior_binding)
                        elif resolved_intake_id is not None:
                            candidate_bindings[candidate_uuid] = {
                                "listing_id": listing_uuid,
                                "property_id": prop_uuid,
                                "intake_id": resolved_intake_id,
                                "promotion_decision_id": expected_dec_uuid,
                                "audit_event_id": expected_audit_uuid,
                                "outbox_event_id": expected_outbox_uuid,
                            }
                        if candidate_uuid not in processed_candidate_uuids:
                            processed_candidate_uuids.append(candidate_uuid)
                        resource_mapped_records["legacy_candidate"] += 1
                        continue

                persisted_candidate_status = ALLOWED_CANDIDATE_STATUS_MAP.get(status)
                if persisted_candidate_status is None:
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_candidate"] += 1
                    self._create_finding(
                        tenant_id=i_tenant,
                        source_kind="legacy_candidate",
                        source_id=c_id,
                        target_ids=[candidate_uuid],
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"candidate_status": list(ALLOWED_CANDIDATE_STATUS_MAP)},
                        actual={"candidate_status": status},
                    )
                    continue

                intake_uuid, intake_finding = self._resolve_candidate_intake(
                    i_tenant, listing_uuid, listing_source_id, url_sha
                )
                if intake_uuid is None:
                    assert intake_finding is not None
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_candidate"] += 1
                    target_ids = _valid_target_ids(
                        candidate_uuid, *(intake_finding.get("target_ids") or [])
                    )
                    self._create_finding(
                        tenant_id=i_tenant,
                        source_kind="legacy_candidate",
                        source_id=c_id,
                        target_ids=target_ids,
                        finding_type=intake_finding["finding_type"],
                        severity="BLOCKING",
                        expected=intake_finding["expected"],
                        actual=intake_finding["actual"],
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
                    findings_count += 1
                    quarantined_count += 1
                    resource_quarantined["legacy_candidate"] += 1
                    self._create_finding(
                        tenant_id=i_tenant,
                        source_kind="legacy_candidate",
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
                audit_sha = hashlib.sha256(f"{audit_evt_id}:{candidate_uuid}".encode()).hexdigest()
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
                }
                processed_candidate_uuids.append(candidate_uuid)
                resource_mapped_records["legacy_candidate"] += 1

            t_key = target_tenant
            selectors = {"tenant_id": t_key, "source_id": source_id, "month": month}
            p_key = canonical_sha256({"migration_id": self.migration_ref, **selectors})
            mapping_manifest = self._mapping_manifest()
            proof_expected = {
                "tenant_id": t_key,
                "source_id": source_id or "ALL",
                "month": month or "ALL",
                "month_basis": "UTC",
                "partition_key": p_key,
                "selectors": selectors,
                "mapping_manifest": mapping_manifest,
                "proof_scope": "counts_and_ids_only_not_field_or_evidence_parity",
                "intakes_received": len(normalized_inputs),
                "intakes_quarantined": intake_quarantined,
                "intakes_excluded": intake_excluded,
                "listings_received": len(legacy_listings),
                "listings_excluded": resource_excluded["legacy_listing"],
                "listings_quarantined": resource_quarantined["legacy_listing"],
                "listings_mapped_records": resource_mapped_records["legacy_listing"],
                "candidates_received": len(legacy_candidates),
                "candidates_excluded": resource_excluded["legacy_candidate"],
                "candidates_quarantined": resource_quarantined["legacy_candidate"],
                "candidates_mapped_records": resource_mapped_records["legacy_candidate"],
                "intakes": len(processed_intake_uuids),
                "listings": len(processed_listing_uuids),
                "candidates": len(processed_candidate_uuids),
                "intakes_sha256": calculate_checksum(processed_intake_uuids),
                "listings_sha256": calculate_checksum(processed_listing_uuids),
                "candidates_sha256": calculate_checksum(processed_candidate_uuids),
                # Store the exact migrated ID sets and original candidate bindings so
                # verify_shadow_comparison compares against original attribution evidence.
                "intake_ids": processed_intake_uuids,
                "listing_ids": processed_listing_uuids,
                "candidate_ids": processed_candidate_uuids,
                "candidate_bindings": candidate_bindings,
            }
            if not dry_run:
                proof_finding_id = ensure_uuid(f"PROOF-{self.migration_ref}-{p_key}")
                check_pf = self._execute(
                    "SELECT finding_id, expected FROM workflow.reconciliation_findings WHERE finding_id=%s "
                    "AND tenant_id=%s AND migration_id=%s AND severity='INFO' AND source_id=%s",
                    (proof_finding_id, t_key, self.migration_ref, f"PROOF-{p_key}"),
                    tenant_id=t_key,
                )
                if check_pf:
                    if resume:
                        prev_expected = _decode_json_object(check_pf[0].get("expected")) or {}
                        if (
                            len(normalized_inputs) == 0
                            and len(legacy_listings) == 0
                            and len(legacy_candidates) == 0
                        ):
                            proof_expected = prev_expected
                        else:
                            merged = dict(proof_expected)
                            if len(normalized_inputs) == 0:
                                for _k in (
                                    "intakes_received",
                                    "intakes_quarantined",
                                    "intakes_excluded",
                                    "intakes",
                                    "intake_ids",
                                    "intakes_sha256",
                                ):
                                    if _k in prev_expected:
                                        merged[_k] = prev_expected[_k]
                            elif "intake_ids" in prev_expected:
                                prev_iids = list(prev_expected.get("intake_ids") or [])
                                retained_iids = [
                                    iid for iid in prev_iids if iid not in attempted_intake_uuids
                                ]
                                merged_iids = list(dict.fromkeys([*retained_iids, *processed_intake_uuids]))
                                merged["intake_ids"] = merged_iids
                                merged["intakes"] = len(merged_iids)
                                merged["intakes_sha256"] = calculate_checksum(merged_iids)

                            if len(legacy_listings) == 0:
                                for _k in (
                                    "listings_received",
                                    "listings_excluded",
                                    "listings_quarantined",
                                    "listings_mapped_records",
                                    "listings",
                                    "listing_ids",
                                    "listings_sha256",
                                ):
                                    if _k in prev_expected:
                                        merged[_k] = prev_expected[_k]
                            else:
                                prev_lids = list(prev_expected.get("listing_ids") or [])
                                retained_lids = [
                                    lid for lid in prev_lids if lid not in attempted_listing_uuids
                                ]
                                merged_lids = list(dict.fromkeys([*retained_lids, *processed_listing_uuids]))
                                merged["listing_ids"] = merged_lids
                                merged["listings"] = len(merged_lids)
                                merged["listings_sha256"] = calculate_checksum(merged_lids)

                            merged_bindings = {
                                **(prev_expected.get("candidate_bindings") or {}),
                                **candidate_bindings,
                            }
                            merged["candidate_bindings"] = merged_bindings
                            if len(legacy_candidates) == 0:
                                for _k in (
                                    "candidates_received",
                                    "candidates_excluded",
                                    "candidates_quarantined",
                                    "candidates_mapped_records",
                                    "candidates",
                                    "candidate_ids",
                                    "candidates_sha256",
                                ):
                                    if _k in prev_expected:
                                        merged[_k] = prev_expected[_k]
                            else:
                                prev_cids = list(prev_expected.get("candidate_ids") or [])
                                retained_cids = [
                                    cid for cid in prev_cids if cid not in attempted_candidate_uuids
                                ]
                                merged_cids = list(dict.fromkeys([*retained_cids, *processed_candidate_uuids]))
                                merged["candidate_ids"] = merged_cids
                                merged["candidates"] = len(merged_cids)
                                merged["candidates_sha256"] = calculate_checksum(merged_cids)
                            proof_expected = merged
                    if not (
                        resume
                        and len(normalized_inputs) == 0
                        and len(legacy_listings) == 0
                        and len(legacy_candidates) == 0
                    ):
                        self._execute(
                            "UPDATE workflow.reconciliation_findings SET expected = %s, actual = %s WHERE finding_id = %s AND tenant_id = %s AND migration_id=%s",
                            (json.dumps(proof_expected), json.dumps(proof_expected), check_pf[0]["finding_id"], t_key, self.migration_ref),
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
            raise

        return {
            "migration_id": self.migration_ref,
            "mapping_manifest": {"transformation_version": MAPPING_VERSION,
                "sha256": mapping_manifest["sha256"], "entry_count": len(mapping_manifest["entries"]),
                "proof_finding_id": ensure_uuid(f"PROOF-{self.migration_ref}-{p_key}") if not dry_run else None},
            "dry_run": dry_run,
            "status": "success" if not dry_run else "dry_run",
            "counts": {
                "intakes_received": len(normalized_inputs),
                "intakes_quarantined": intake_quarantined,
                "intakes_excluded": intake_excluded,
                "listings_received": len(legacy_listings),
                "listings_excluded": resource_excluded["legacy_listing"],
                "listings_quarantined": resource_quarantined["legacy_listing"],
                "listings_mapped_records": resource_mapped_records["legacy_listing"],
                "candidates_received": len(legacy_candidates),
                "candidates_excluded": resource_excluded["legacy_candidate"],
                "candidates_quarantined": resource_quarantined["legacy_candidate"],
                "candidates_mapped_records": resource_mapped_records["legacy_candidate"],
                "intakes_processed": reconciled_count,
                "listings_processed": len(processed_listing_uuids),
                "candidates_processed": len(processed_candidate_uuids),
                "skipped_due_to_resume": skipped_count,
                "quarantined": quarantined_count,
                "findings": findings_count,
            },
            "checksums": {
                "intakes_sha256": calculate_checksum(processed_intake_uuids),
                "listings_sha256": calculate_checksum(processed_listing_uuids),
                "candidates_sha256": calculate_checksum(processed_candidate_uuids),
            },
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

        proof_rows = self._mapping_proofs(t_tenant, self.migration_ref)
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
            return {
                "tenant_id": t_tenant,
                "intake_count": actual_intake_count,
                "listing_count": actual_listing_count,
                "candidate_count": actual_candidate_count,
                "intake_sha256": actual_intake_sha,
                "listing_sha256": actual_listing_sha,
                "candidate_sha256": actual_candidate_sha,
                "open_findings": 1,
                "blocking_findings": 1,
                "shadow_comparison_success": False,
                "failures": {"missing_shadow_proof": 1},
            }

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

        manifest_by_target: dict[tuple[str, str], dict[str, Any]] = {}
        manifest_by_ns_key: dict[tuple[str, str], dict[str, Any]] = {}
        original_candidate_bindings: dict[str, dict[str, str]] = {}
        binding_conflict_ids: set[str] = set()
        for exp_dict in partition_proofs.values():
            manifest = exp_dict.get("mapping_manifest")
            if isinstance(manifest, dict):
                for entry in manifest.get("entries") or []:
                    if not isinstance(entry, dict):
                        continue
                    ns = entry.get("namespace")
                    tid = entry.get("target_id")
                    skey = entry.get("source_key")
                    if ns and tid:
                        manifest_by_target[(ns, str(tid))] = entry
                    if ns and skey:
                        manifest_by_ns_key[(ns, skey)] = entry
            for cid, binding in (exp_dict.get("candidate_bindings") or {}).items():
                if not isinstance(binding, dict):
                    continue
                if cid in original_candidate_bindings and original_candidate_bindings[cid] != binding:
                    binding_conflict_ids.add(cid)
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_candidate",
                        source_id=cid,
                        target_ids=_valid_target_ids(cid),
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected=original_candidate_bindings[cid],
                        actual=binding,
                    )
                    blocking_findings += 1
                else:
                    original_candidate_bindings[cid] = dict(binding)

        if partition_proofs and any("candidate_ids" in exp_dict for exp_dict in partition_proofs.values()):
            candidate_scope = {
                str(x)
                for exp_dict in partition_proofs.values()
                for x in (exp_dict.get("candidate_ids") or [])
            }
            candidate_scope.update(str(cid) for cid in original_candidate_bindings)
            candidate_scope.update(
                tid for (ns, tid) in manifest_by_target if ns == "candidate"
            )
            candidates_to_audit = sorted(candidate_scope & {str(x) for x in actual_candidate_ids})
        else:
            candidates_to_audit = sorted(str(x) for x in actual_candidate_ids)

        for cand_id in candidates_to_audit:
            if cand_id in binding_conflict_ids:
                continue
            orig_binding = original_candidate_bindings.get(cand_id)
            cand_manifest = manifest_by_target.get(("candidate", cand_id))
            source_key = cand_manifest.get("source_key") if cand_manifest else None
            promo_manifest = manifest_by_ns_key.get(("promotion", source_key)) if source_key else None
            audit_manifest = manifest_by_ns_key.get(("audit", source_key)) if source_key else None
            outbox_manifest = manifest_by_ns_key.get(("outbox", source_key)) if source_key else None

            if orig_binding is not None:
                expected_listing_uuid = _strict_uuid(orig_binding.get("listing_id"))
                expected_property_uuid = _strict_uuid(orig_binding.get("property_id"))
                expected_intake_override = _strict_uuid(orig_binding.get("intake_id"))
                expected_decision_uuid = _strict_uuid(orig_binding.get("promotion_decision_id"))
                expected_audit_uuid = _strict_uuid(orig_binding.get("audit_event_id"))
                expected_outbox_uuid = _strict_uuid(orig_binding.get("outbox_event_id"))
                manifest_mismatch = (
                    (promo_manifest is not None and str(promo_manifest.get("target_id")) != expected_decision_uuid)
                    or (audit_manifest is not None and str(audit_manifest.get("target_id")) != expected_audit_uuid)
                    or (outbox_manifest is not None and str(outbox_manifest.get("target_id")) != expected_outbox_uuid)
                )
                if (
                    expected_listing_uuid is None
                    or expected_property_uuid is None
                    or expected_intake_override is None
                    or expected_decision_uuid is None
                    or manifest_mismatch
                ):
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_candidate",
                        source_id=cand_id,
                        target_ids=_valid_target_ids(cand_id, expected_decision_uuid),
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"consistent_original_candidate_binding": True},
                        actual={
                            "candidate_site_id": cand_id,
                            "original_binding": orig_binding,
                            "manifest_mismatch": manifest_mismatch,
                        },
                    )
                    blocking_findings += 1
                    continue
                listing_rows_for_cand = self._execute(
                    "SELECT property_id, source_id, canonical_url_sha256 "
                    "FROM expansion.listings WHERE listing_id = %s AND tenant_id = %s",
                    (expected_listing_uuid, t_tenant),
                    tenant_id=t_tenant,
                )
                if (
                    not listing_rows_for_cand
                    or _strict_uuid(listing_rows_for_cand[0].get("property_id")) != expected_property_uuid
                    or not listing_rows_for_cand[0].get("source_id")
                ):
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_candidate",
                        source_id=cand_id,
                        target_ids=_valid_target_ids(cand_id, expected_listing_uuid, expected_property_uuid),
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={
                            "listing_id": expected_listing_uuid,
                            "property_id": expected_property_uuid,
                        },
                        actual={
                            "candidate_site_id": cand_id,
                            "listing_exists": bool(listing_rows_for_cand),
                            "listing_property_id": (
                                _strict_uuid(listing_rows_for_cand[0].get("property_id"))
                                if listing_rows_for_cand
                                else None
                            ),
                            "listing_source_id": (
                                listing_rows_for_cand[0].get("source_id") if listing_rows_for_cand else None
                            ),
                        },
                    )
                    blocking_findings += 1
                    continue
                listing_source_id = listing_rows_for_cand[0]["source_id"]
                url_sha = listing_rows_for_cand[0]["canonical_url_sha256"]
            else:
                if cand_manifest is None or promo_manifest is None:
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_candidate",
                        source_id=cand_id,
                        target_ids=_valid_target_ids(cand_id),
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"original_candidate_manifest_proof": True},
                        actual={
                            "candidate_site_id": cand_id,
                            "candidate_manifest_present": cand_manifest is not None,
                            "promotion_manifest_present": promo_manifest is not None,
                        },
                    )
                    blocking_findings += 1
                    continue
                cand_rows = self._execute(
                    "SELECT c.source_listing_id, l.property_id, l.source_id, l.canonical_url_sha256 "
                    "FROM expansion.candidate_sites c "
                    "LEFT JOIN expansion.listings l "
                    "ON l.listing_id = c.source_listing_id AND l.tenant_id = c.tenant_id "
                    "WHERE c.candidate_site_id = %s AND c.tenant_id = %s",
                    (cand_id, t_tenant),
                    tenant_id=t_tenant,
                )
                expected_listing_uuid = _strict_uuid(cand_rows[0]["source_listing_id"]) if cand_rows else None
                expected_property_uuid = _strict_uuid(cand_rows[0]["property_id"]) if cand_rows else None
                if (
                    not cand_rows
                    or expected_listing_uuid is None
                    or expected_property_uuid is None
                    or cand_rows[0]["source_id"] is None
                ):
                    self._create_finding(
                        tenant_id=t_tenant,
                        source_kind="legacy_candidate",
                        source_id=cand_id,
                        target_ids=_valid_target_ids(cand_id),
                        finding_type="STATE_MAPPING_CONFLICT",
                        severity="BLOCKING",
                        expected={"listing_exists": True, "listing_property_and_source_present": True},
                        actual={
                            "candidate_site_id": cand_id,
                            "source_listing_id": expected_listing_uuid,
                            "property_id": expected_property_uuid,
                            "source_id": cand_rows[0]["source_id"] if cand_rows else None,
                        },
                    )
                    blocking_findings += 1
                    continue
                expected_intake_override = None
                expected_decision_uuid = _strict_uuid(promo_manifest.get("target_id"))
                expected_audit_uuid = _strict_uuid(audit_manifest.get("target_id")) if audit_manifest else None
                expected_outbox_uuid = _strict_uuid(outbox_manifest.get("target_id")) if outbox_manifest else None
                listing_source_id = cand_rows[0]["source_id"]
                url_sha = cand_rows[0]["canonical_url_sha256"]

            _, binding_finding = self._validate_existing_candidate_binding(
                t_tenant,
                cand_id,
                expected_listing_uuid,
                expected_property_uuid,
                listing_source_id,
                url_sha,
                expected_decision_uuid=expected_decision_uuid,
                expected_intake_uuid_override=expected_intake_override,
                expected_audit_uuid=expected_audit_uuid,
                expected_outbox_uuid=expected_outbox_uuid,
                expected_candidate_row_sha256=cand_manifest.get("created_row_sha256") if cand_manifest else None,
                expected_promotion_row_sha256=promo_manifest.get("created_row_sha256") if promo_manifest else None,
            )
            if binding_finding is not None:
                self._create_finding(
                    tenant_id=t_tenant,
                    source_kind="legacy_candidate",
                    source_id=cand_id,
                    target_ids=binding_finding["target_ids"],
                    finding_type=binding_finding["finding_type"],
                    severity="BLOCKING",
                    expected=binding_finding["expected"],
                    actual=binding_finding["actual"],
                )
                blocking_findings += 1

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
