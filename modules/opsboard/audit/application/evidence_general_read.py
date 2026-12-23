"""Current-authority history and safe JSON downloads for ordinary exports.

Reads never regenerate a retained artifact from fresh scoring data. The real
current candidate/tenant/field guards govern access; immutable retained bytes,
current hold/purge state and the external original-snapshot ACK stay distinct.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from modules.opsboard.application.governance import retained_export_audit_matches
from modules.opsboard.application.network_reviews import NetworkReviewConflict
from modules.opsboard.audit.application.evidence_general_admission import SUPPORTED_CLASSIFICATION
from modules.opsboard.audit.application.evidence_general_formats import render_general_document
from modules.opsboard.audit.application.evidence_general_retention import (
    BUNDLE_SCHEMA,
    GeneralSiteScoreRetainedExport,
    general_retained_document_bytes,
)
from modules.opsboard.audit.application.sitescore_evidence import (
    SiteScoreEvidenceDenied,
    SiteScoreEvidenceUnavailable,
)
from shared.audit.durable_delivery import DurableAuditDelivery
from shared.audit.events import AuditEvent
from shared.audit.integrity import (
    AuditIntegrityError,
    sha256_hex,
    verify_audit_event_integrity,
)
from shared.audit.persistence import EvidenceIntegrityError, verify_retained_evidence
from shared.audit.retained_delivery import JOB_TYPE, verified_retained_receipt
from shared.auth import Action, DataClassification, Principal, rbac_allows
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.repositories import DurableDecisionStore
from shared.workflow.sitescore import SiteScoreDecision

try:
    from psycopg import DataError as _PsycopgDataError
except ModuleNotFoundError:  # pragma: no cover - optional driver
    _PsycopgDataError = None


def _missing(name: str) -> SiteScoreEvidenceUnavailable:
    return SiteScoreEvidenceUnavailable("CANONICAL_EVIDENCE_INPUT_REQUIRED:" + name)


REQUIRED_FULL_LEDGER_CLASSIFICATION = DataClassification.HIGHLY_RESTRICTED
CANDIDATE_SCOPE_AXES: tuple[str, ...] = (
    "assigned_area_ids",
    "brand_ids",
    "heat_zone_ids",
    "region_ids",
    "store_ids",
)
LEDGER_OBSERVER_COVERAGE_KEYS: frozenset[str] = frozenset(
    {
        "effective_classification",
        "required_classification",
        "covers_all_classifications",
        "candidate_scope",
        "restricted_candidate_axes",
        "covers_all_candidates",
        "complete",
    }
)
LEGACY_BUNDLE_KEYS: frozenset[str] = frozenset(
    {
        "export_id",
        "program_id",
        "purpose",
        "requested_by",
        "period_start",
        "period_end",
        "generated_at",
        "policy_version",
        "decision_cards",
        "audit_events",
        "subsidy_matrix",
        "missing_requirements",
        "bundle_checksum",
        "audit_event_id",
        "retention",
        "export_governance",
        "audit_chain",
    }
)
CANONICAL_AUDIT_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "tenant_id",
        "decision_id",
        "candidate_id",
        "retained_delivery_job_type",
    }
)


def ledger_observer_coverage(principal: Principal) -> dict[str, Any]:
    """Describe ledger observer coverage solely from ``principal.scope``.

    Never inspects persisted records, so the completeness signal cannot act as
    an existence oracle for hidden retained exports.
    """
    effective_clearance = (
        principal.scope.clearance
        if isinstance(principal.scope.clearance, DataClassification)
        else DataClassification.PUBLIC
    )
    covers_all_classifications = effective_clearance >= REQUIRED_FULL_LEDGER_CLASSIFICATION
    restricted_axes = sorted(
        axis for axis in CANDIDATE_SCOPE_AXES if bool(getattr(principal.scope, axis, ()))
    )
    covers_all_candidates = not restricted_axes
    return {
        "effective_classification": effective_clearance.name,
        "required_classification": REQUIRED_FULL_LEDGER_CLASSIFICATION.name,
        "covers_all_classifications": covers_all_classifications,
        "candidate_scope": "tenant_wide" if covers_all_candidates else "restricted",
        "restricted_candidate_axes": restricted_axes,
        "covers_all_candidates": covers_all_candidates,
        "complete": covers_all_classifications and covers_all_candidates,
    }


def ledger_observer_coverage_contract_problems(
    coverage: Any, *, label: str = "ledger"
) -> list[str]:
    """Validate structural and internal consistency of any ``observer_coverage`` block."""
    if not isinstance(coverage, Mapping):
        return [f"{label}:observer_coverage_missing"]
    if set(coverage.keys()) != LEDGER_OBSERVER_COVERAGE_KEYS:
        return [f"{label}:observer_coverage_keys_invalid"]
    problems: list[str] = []
    effective = coverage.get("effective_classification")
    effective_valid = isinstance(effective, str) and effective in DataClassification.__members__
    if not effective_valid:
        problems.append(f"{label}:observer_classification_invalid")
    if coverage.get("required_classification") != REQUIRED_FULL_LEDGER_CLASSIFICATION.name:
        problems.append(f"{label}:observer_required_classification_invalid")
    covers_class = coverage.get("covers_all_classifications")
    covers_class_bool = type(covers_class) is bool
    if not covers_class_bool:
        problems.append(f"{label}:observer_classification_coverage_invalid")
    elif effective_valid and covers_class is not (
        DataClassification[effective] >= REQUIRED_FULL_LEDGER_CLASSIFICATION
    ):
        problems.append(f"{label}:observer_classification_coverage_inconsistent")
    restricted_axes = coverage.get("restricted_candidate_axes")
    axes_valid = (
        isinstance(restricted_axes, list)
        and all(
            isinstance(axis, str) and axis in CANDIDATE_SCOPE_AXES
            for axis in restricted_axes
        )
        and restricted_axes == sorted(set(restricted_axes))
    )
    if not axes_valid:
        problems.append(f"{label}:observer_candidate_axes_invalid")
    covers_candidates = coverage.get("covers_all_candidates")
    covers_candidates_bool = type(covers_candidates) is bool
    if not covers_candidates_bool:
        problems.append(f"{label}:observer_candidate_coverage_invalid")
    elif axes_valid and covers_candidates is not (len(restricted_axes) == 0):
        problems.append(f"{label}:observer_candidate_coverage_inconsistent")
    candidate_scope = coverage.get("candidate_scope")
    if candidate_scope not in {"tenant_wide", "restricted"}:
        problems.append(f"{label}:observer_candidate_scope_invalid")
    elif axes_valid:
        expected_scope = "tenant_wide" if not restricted_axes else "restricted"
        if candidate_scope != expected_scope:
            problems.append(f"{label}:observer_candidate_scope_inconsistent")
    complete = coverage.get("complete")
    if type(complete) is not bool:
        problems.append(f"{label}:observer_coverage_complete_invalid")
    elif covers_class_bool and covers_candidates_bool and complete is not (
        covers_class and covers_candidates
    ):
        problems.append(f"{label}:observer_coverage_complete_inconsistent")
    return problems


def ledger_observer_coverage_problems(coverage: Any, *, label: str = "ledger") -> list[str]:
    """Validate that a ledger ``observer_coverage`` block satisfies the contract and proves full coverage."""
    problems = ledger_observer_coverage_contract_problems(coverage, label=label)
    if problems:
        return problems
    if not coverage["covers_all_classifications"]:
        problems.append(f"{label}:observer_classification_insufficient")
    if not coverage["covers_all_candidates"]:
        problems.append(f"{label}:observer_candidate_scope_restricted")
    if not coverage["complete"]:
        problems.append(f"{label}:observer_coverage_incomplete")
    return problems


def ledger_observer_coverage_complete(coverage: Any) -> bool:
    """Return True iff ``coverage`` strictly proves full ledger visibility."""
    return not ledger_observer_coverage_problems(coverage)


__all__ = [
    "CANDIDATE_SCOPE_AXES",
    "GeneralSiteScoreRetainedReader",
    "LEDGER_OBSERVER_COVERAGE_KEYS",
    "REQUIRED_FULL_LEDGER_CLASSIFICATION",
    "ledger_observer_coverage",
    "ledger_observer_coverage_complete",
    "ledger_observer_coverage_contract_problems",
    "ledger_observer_coverage_problems",
]


class GeneralSiteScoreRetainedReader:
    def __init__(self, service: GeneralSiteScoreRetainedExport) -> None:
        if not isinstance(service, GeneralSiteScoreRetainedExport):
            raise _missing("general_export_owner")
        self.service = service

    @staticmethod
    def _decision_log_matches_binding(
        bundle: Any, *, decision_id: str, candidate_id: str
    ) -> bool:
        if not isinstance(bundle, dict) or "document" not in bundle or bundle["document"] is None:
            return True
        doc = bundle["document"]
        if not isinstance(doc, dict):
            return False
        sections = doc.get("sections")
        if sections is None:
            return True
        if not isinstance(sections, dict):
            return False
        rows = sections.get("decision_log")
        if rows is None:
            return True
        if not isinstance(rows, list):
            return False
        return all(
            isinstance(row, dict)
            and row.get("decision_id") == decision_id
            and row.get("candidate_id") == candidate_id
            for row in rows
        )

    def _current(self, principal: Principal, export_id: str):
        service = self.service
        service._binding(principal)
        if (not principal.authenticated
                or not rbac_allows(principal, "audit", Action.EXPORT)
                or not rbac_allows(principal, "operator_console", Action.VIEW)
                or not principal.scope.permits_module("operator_console")
                or not rbac_allows(principal, "sitescore", Action.VIEW)
                or not principal.scope.permits_classification(SUPPORTED_CLASSIFICATION)):
            raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SCOPE_DENIED")
        if not isinstance(export_id, str) or not export_id.strip():
            raise ValueError("Actual export reference required")
        # No record whose ownership cannot yet be verified may reveal whether
        # a retained ID exists, is corrupt, or has this tenant's delivery facts.
        try:
            record = service.delivery.evidence_store.get(export_id)
        except Exception as exc:
            raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SOURCE_NOT_FOUND") from exc
        if record is None or record.requested_by != principal.subject_id:
            raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SOURCE_NOT_FOUND")
        if record.purged_at is None:
            boundary = record.bundle.get("identity_boundary")
            if boundary != {"tenant_id": principal.tenant_id, "subject_id": principal.subject_id}:
                raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SOURCE_NOT_FOUND")
        else:
            # Purge deliberately removes the original bundle identity. Its
            # verified immutable export AuditEvent remains the tenant owner;
            # this proof precedes any tenant intent/job or external sink read.
            try:
                anchor = service.delivery.audit_log.get_event(record.audit_event_id,
                    tenant_id=principal.tenant_id)
            except Exception as exc:
                raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SOURCE_NOT_FOUND") from exc
            if (
                anchor is None
                or not retained_export_audit_matches(
                    record,
                    anchor,
                    tenant_id=principal.tenant_id,
                    subject_id=principal.subject_id,
                )
            ):
                raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SOURCE_NOT_FOUND")
        record, intent, _job = service.delivery._facts(export_id)
        event = service.delivery.audit_log.get_event(record.audit_event_id, tenant_id=principal.tenant_id)
        if event is None or not retained_export_audit_matches(
            record,
            event,
            tenant_id=principal.tenant_id,
            subject_id=principal.subject_id,
        ):
            raise _missing("general_export_audit_binding")
        decision = service.admission.source_owner.decisions.get_decision(record.program_id)
        candidate = event.metadata.get("candidate_id")
        if (not isinstance(decision, SiteScoreDecision)
                or decision.tenant_id != principal.tenant_id
                or decision.candidate_site_id != candidate):
            raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SOURCE_NOT_FOUND")
        service.admission.source_owner._authorize(principal, candidate)
        if record.purged_at is None:
            if record.bundle.get("schema") != BUNDLE_SCHEMA:
                raise _missing("retained_general_schema")
            general_retained_document_bytes(record)
            if not self._decision_log_matches_binding(
                record.bundle, decision_id=record.program_id, candidate_id=candidate
            ):
                raise _missing("general_export_candidate_binding")
        return record, intent, candidate

    @staticmethod
    def _summary(record, intent) -> dict:
        # Never return native report, audit metadata, internal bundle or actor
        # collection as history. These are the original owner's safe facts.
        receipt = intent.get("receipt")
        return {"export_id": record.export_id, "decision_id": record.program_id,
            "reason": record.purpose, "generated_at": record.generated_at.isoformat(),
            "period_start": record.period_start.isoformat(), "period_end": record.period_end.isoformat(),
            "classification": record.data_classification, "masked": True,
            "retain_until": record.retain_until.isoformat(), "legal_hold": record.legal_hold,
            "purged_at": record.purged_at.isoformat() if record.purged_at else None,
            "delivery_status": intent.get("status"),
            "external_acknowledged": intent.get("status") == "delivered" and isinstance(receipt, dict),
            "download_ready": intent.get("status") == "delivered" and record.purged_at is None}

    def history(self, principal: Principal) -> list[dict]:
        self.service._binding(principal)
        rows = []
        with self.service.engine.transaction():
            for record in self.service.delivery.evidence_store.list_all():
                if record.requested_by != principal.subject_id:
                    continue
                event = self.service.delivery.audit_log.get_event(record.audit_event_id,
                    tenant_id=principal.tenant_id)
                if (event is None or event.resource != "audit-evidence/" + record.export_id
                        or event.metadata.get("retained_delivery_job_type") != JOB_TYPE
                        or not isinstance(event.metadata.get("decision_id"), str)):
                    continue
                try:
                    record, intent, _candidate = self._current(principal, record.export_id)
                except SiteScoreEvidenceDenied:
                    continue
                if intent.get("status") == "delivered":
                    verified_retained_receipt(self.service.delivery.sink_id, intent.get("receipt"), record, intent)
                    if record.purged_at is None:
                        self._external(record, intent)
                rows.append(self._summary(record, intent))
        return rows

    @staticmethod
    def _parse_legacy_http_boundary(raw: Any) -> tuple[str, str] | None:
        if not isinstance(raw, str) or not raw.startswith("http-principal:"):
            return None
        try:
            parsed = json.loads(raw.split("http-principal:", 1)[1])
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, dict) or set(parsed.keys()) != {"subject_id", "tenant_id"}:
            return None
        tenant_id = parsed.get("tenant_id")
        subject_id = parsed.get("subject_id")
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or tenant_id != tenant_id.strip()
            or not isinstance(subject_id, str)
            or not subject_id.strip()
            or subject_id != subject_id.strip()
        ):
            return None
        return tenant_id, subject_id

    @classmethod
    def _extract_bundle_tenants(cls, bundle: Any) -> tuple[str | None, str | None, bool]:
        if not isinstance(bundle, dict):
            return None, None, False
        has_invalid = False
        boundary_tenant: str | None = None
        if "identity_boundary" in bundle and bundle["identity_boundary"] is not None:
            boundary = bundle["identity_boundary"]
            if (
                isinstance(boundary, dict)
                and isinstance(boundary.get("tenant_id"), str)
                and boundary["tenant_id"].strip()
            ):
                boundary_tenant = boundary["tenant_id"].strip()
            else:
                has_invalid = True

        legacy_tenant: str | None = None
        governance = bundle.get("export_governance")
        if (
            isinstance(governance, dict)
            and "identity_boundary" in governance
            and governance["identity_boundary"] is not None
        ):
            parsed_legacy = cls._parse_legacy_http_boundary(governance["identity_boundary"])
            if parsed_legacy is not None:
                legacy_tenant = parsed_legacy[0]
            else:
                has_invalid = True

        return boundary_tenant, legacy_tenant, has_invalid

    @staticmethod
    def _is_audit_row_decode_sql_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return (
            "malformed json" in message
            or "invalid input syntax for type json" in message
            or getattr(exc, "sqlstate", None) in {"22P02", "22032"}
        )

    @staticmethod
    def _is_audit_row_decode_error(exc: Exception) -> bool:
        """Identify single-row conversion/decoding errors without masking dependency outages."""
        if isinstance(exc, (ValueError, TypeError, OverflowError)):
            return True
        if _PsycopgDataError is not None and isinstance(exc, _PsycopgDataError):
            return getattr(exc, "sqlstate", None) in {None, "22P02", "22032", "22007", "22008"}
        return False

    @staticmethod
    def _canonical_identity_boundary_matches_record(
        bundle: Any, record, *, tenant_id: str
    ) -> bool:
        if not isinstance(bundle, dict):
            return False
        boundary = bundle.get("identity_boundary")
        if (
            not isinstance(boundary, dict)
            or set(boundary.keys()) != {"tenant_id", "subject_id"}
            or not all(isinstance(v, str) and v.strip() for v in boundary.values())
        ):
            return False
        return (
            boundary["tenant_id"] == tenant_id
            and boundary["subject_id"] == record.requested_by
        )

    def _load_verified_audit_event_by_id(self, event_id: str) -> AuditEvent | None:
        try:
            row = self.service.engine.query_one(
                "SELECT * FROM durable_audit_events WHERE event_id = ?",
                (event_id,),
            )
        except Exception as exc:
            if self._is_audit_row_decode_error(exc):
                raise AuditIntegrityError(
                    "audit event decoding failed for exact identity query"
                ) from exc
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
            ) from exc
        if row is None:
            return None
        try:
            event = DurableAuditLog._row_to_event(row)
        except (ValueError, TypeError, OverflowError) as exc:
            raise AuditIntegrityError(
                "audit event decoding failed for exact identity query"
            ) from exc
        try:
            integrity_ok = verify_audit_event_integrity(event)
        except (AttributeError, TypeError, ValueError) as exc:
            raise AuditIntegrityError(
                "audit event integrity verification failed for exact identity query"
            ) from exc
        if not integrity_ok:
            raise AuditIntegrityError(
                "audit event integrity verification failed for exact identity query"
            )
        return event

    def _get_verified_audit_event_for_tenant(
        self, event_id: str, *, tenant_id: str
    ) -> AuditEvent | None:
        if any(not isinstance(value, str) or not value.strip() for value in (event_id, tenant_id)):
            raise AuditIntegrityError(
                "audit event identity verification failed for invalid lookup arguments"
            )
        try:
            return self.service.delivery.audit_log.get_event(
                event_id, tenant_id=tenant_id
            )
        except AuditIntegrityError:
            raise
        except (ValueError, TypeError, OverflowError) as exc:
            raise AuditIntegrityError(
                "audit event decoding failed for exact identity query"
            ) from exc
        except Exception as exc:
            if self._is_audit_row_decode_error(exc):
                raise AuditIntegrityError(
                    "audit event decoding failed for exact identity query"
                ) from exc
            if self._is_audit_row_decode_sql_error(exc):
                self._load_verified_audit_event_by_id(event_id)
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
            ) from exc

    @classmethod
    def _legacy_audit_event_matches_record(
        cls, event: AuditEvent, record, *, tenant_id: str
    ) -> bool:
        metadata = event.metadata
        if not isinstance(metadata, dict):
            return False
        if any(key in metadata for key in CANONICAL_AUDIT_METADATA_KEYS):
            return False
        parsed_boundary = cls._parse_legacy_http_boundary(metadata.get("identity_boundary"))
        policy_version = metadata.get("policy_version")
        return (
            parsed_boundary == (tenant_id, record.requested_by)
            and event.event_id == record.audit_event_id
            and event.event_type == "audit.evidence_export.v1"
            and event.action == "export"
            and event.actor == record.requested_by
            and event.resource == f"audit-evidence/{record.program_id}"
            and event.outcome in {"ready", "incomplete"}
            and event.correlation_id == record.correlation_id
            and metadata.get("export_id") == record.export_id
            and metadata.get("purpose") == record.purpose
            and metadata.get("bundle_checksum") == record.bundle_checksum
            and isinstance(policy_version, str)
            and bool(policy_version.strip())
        )

    @classmethod
    def _legacy_bundle_matches_record(
        cls, record, event: AuditEvent, *, tenant_id: str
    ) -> bool:
        bundle = record.bundle
        if not isinstance(bundle, dict):
            return False
        if record.purged_at is not None:
            return (
                bundle.get("purged") is True
                and record.tombstone_hash is not None
                and "identity_boundary" not in bundle
                and "export_governance" not in bundle
            )
        if set(bundle.keys()) != LEGACY_BUNDLE_KEYS:
            return False
        governance = bundle.get("export_governance")
        if not isinstance(governance, dict):
            return False
        raw_boundary = governance.get("identity_boundary")
        decision_cards = bundle.get("decision_cards")
        audit_events = bundle.get("audit_events")
        subsidy_matrix = bundle.get("subsidy_matrix")
        return (
            raw_boundary == event.metadata.get("identity_boundary")
            and cls._parse_legacy_http_boundary(raw_boundary) == (tenant_id, record.requested_by)
            and bundle.get("export_id") == record.export_id
            and bundle.get("program_id") == record.program_id
            and bundle.get("purpose") == record.purpose
            and bundle.get("requested_by") == record.requested_by
            and bundle.get("audit_event_id") == record.audit_event_id
            and bundle.get("bundle_checksum") == record.bundle_checksum
            and bundle.get("policy_version") == event.metadata.get("policy_version")
            and isinstance(decision_cards, list)
            and bool(decision_cards)
            and all(isinstance(row, dict) for row in decision_cards)
            and isinstance(audit_events, list)
            and all(isinstance(row, dict) for row in audit_events)
            and isinstance(subsidy_matrix, list)
            and all(isinstance(row, dict) for row in subsidy_matrix)
        )

    def _verified_legacy_export_for_tenant(self, record, *, tenant_id: str) -> bool:
        if (
            not isinstance(record.audit_event_id, str)
            or not record.audit_event_id.strip()
            or not isinstance(record.program_id, str)
            or not record.program_id.strip()
            or not isinstance(record.requested_by, str)
            or not record.requested_by.strip()
        ):
            return False
        if record.purged_at is None and (
            not isinstance(record.bundle, dict) or set(record.bundle.keys()) != LEGACY_BUNDLE_KEYS
        ):
            return False
        try:
            raw_event = self._load_verified_audit_event_by_id(record.audit_event_id)
        except AuditIntegrityError:
            return False
        if raw_event is None:
            return False
        if not self._legacy_audit_event_matches_record(raw_event, record, tenant_id=tenant_id):
            return False
        if not self._legacy_bundle_matches_record(record, raw_event, tenant_id=tenant_id):
            return False
        try:
            intent = self.service.delivery.store.get(
                "audit.retained_evidence_delivery", record.export_id
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DELIVERY_UNAVAILABLE"
            ) from exc
        if intent is not None:
            return False
        return True

    def _raw_audit_event_claimed_tenants(self, event_id: str) -> tuple[set[str], bool]:
        """Extract any parseable tenant claims from a primary audit row without trusting integrity."""
        try:
            row = self.service.engine.query_one(
                "SELECT metadata_json FROM durable_audit_events WHERE event_id = ?",
                (event_id,),
            )
        except Exception as exc:
            if self._is_audit_row_decode_error(exc) or self._is_audit_row_decode_sql_error(exc):
                return set(), True
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
            ) from exc
        if row is None:
            return set(), False
        try:
            meta = json.loads(row["metadata_json"])
        except (TypeError, ValueError, KeyError):
            return set(), True
        if not isinstance(meta, dict):
            return set(), True
        claimed: set[str] = set()
        raw_tid = meta.get("tenant_id")
        if isinstance(raw_tid, str) and raw_tid.strip():
            claimed.add(raw_tid.strip())
        parsed_legacy = self._parse_legacy_http_boundary(meta.get("identity_boundary"))
        if parsed_legacy is not None:
            claimed.add(parsed_legacy[0])
        return claimed, False

    def _is_verified_foreign_purged_canonical_record(
        self, record, *, tenant_id: str, observed_tenants: set[str]
    ) -> bool:
        """Prove a purged canonical tombstone belongs strictly to one foreign tenant.

        Never relies on ``touches_tenant=False`` alone: requires an intact purge
        tombstone, zero home-tenant claims, an intact immutable retained-snapshot
        audit anchor agreeing on one foreign tenant, matching foreign delivery
        intent and durable job, and a matching foreign canonical decision.
        """
        bundle = record.bundle
        has_audit_id = isinstance(record.audit_event_id, str) and bool(record.audit_event_id.strip())
        has_program_id = isinstance(record.program_id, str) and bool(record.program_id.strip())
        has_requested_by = isinstance(record.requested_by, str) and bool(record.requested_by.strip())
        has_correlation_id = (
            isinstance(record.correlation_id, str) and bool(record.correlation_id.strip())
        )
        has_worm_sink_id = isinstance(record.worm_sink_id, str) and bool(record.worm_sink_id.strip())
        if (
            record.purged_at is None
            or record.tombstone_hash is None
            or not isinstance(bundle, dict)
            or bundle.get("purged") is not True
            or "identity_boundary" in bundle
            or "export_governance" in bundle
            or not has_audit_id
            or not has_program_id
            or not has_requested_by
            or not has_correlation_id
            or not has_worm_sink_id
        ):
            return False
        try:
            verify_retained_evidence(record)
        except EvidenceIntegrityError:
            return False

        try:
            home_intent = self.service.delivery.store.get(
                "audit.retained_evidence_delivery", record.export_id
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DELIVERY_UNAVAILABLE"
            ) from exc
        if home_intent is not None:
            return False

        try:
            home_decision = self.service.admission.source_owner.decisions.get_decision(
                record.program_id
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DECISION_UNAVAILABLE"
            ) from exc
        if home_decision is not None:
            return False

        claimed_tenants, _raw_meta_corrupt = self._raw_audit_event_claimed_tenants(
            record.audit_event_id
        )
        if tenant_id in claimed_tenants:
            return False

        try:
            anchor_rows = self.service.engine.query(
                "SELECT * FROM durable_audit_events WHERE event_type = ? AND resource = ? ORDER BY seq",
                ("audit.evidence.retained_snapshot.v1", f"audit-evidence/{record.export_id}"),
            )
        except Exception as exc:
            if self._is_audit_row_decode_error(exc):
                return False
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
            ) from exc
        if not anchor_rows:
            return False

        anchor_tenants: set[str] = set()
        verified_anchors: list[AuditEvent] = []
        for raw_anchor in anchor_rows:
            try:
                anchor = DurableAuditLog._row_to_event(raw_anchor)
                integrity_ok = verify_audit_event_integrity(anchor)
            except (ValueError, TypeError, AttributeError, AuditIntegrityError):
                return False
            if not integrity_ok or not isinstance(anchor.metadata, dict):
                return False
            raw_anchor_tid = anchor.metadata.get("tenant_id")
            if (
                not isinstance(raw_anchor_tid, str)
                or not raw_anchor_tid.strip()
                or raw_anchor_tid != raw_anchor_tid.strip()
                or raw_anchor_tid == tenant_id
            ):
                return False
            if (
                anchor.event_type != "audit.evidence.retained_snapshot.v1"
                or anchor.action != "retain"
                or anchor.outcome != "snapshot_recorded"
                or anchor.actor != record.requested_by
                or anchor.correlation_id != record.correlation_id
                or anchor.resource != f"audit-evidence/{record.export_id}"
                or anchor.worm_sink_id != record.worm_sink_id
                or anchor.metadata.get("subject_id") != record.requested_by
                or anchor.metadata.get("export_id") != record.export_id
                or anchor.metadata.get("record_hash") != record.record_hash
                or anchor.metadata.get("bundle_checksum") != record.bundle_checksum
                or anchor.metadata.get("audit_event_id") != record.audit_event_id
                or anchor.metadata.get("retained_delivery_job_type") != JOB_TYPE
            ):
                return False
            for hash_key in (
                "original_snapshot_sha256",
                "original_governance_hash",
                "audit_event_hash",
            ):
                hval = anchor.metadata.get(hash_key)
                if (
                    not isinstance(hval, str)
                    or len(hval) != 64
                    or any(c not in "0123456789abcdef" for c in hval)
                ):
                    return False
            anchor_tenants.add(raw_anchor_tid)
            verified_anchors.append(anchor)

        if len(verified_anchors) != 1 or len(anchor_tenants) != 1:
            return False
        anchor_tid = next(iter(anchor_tenants))
        if not (claimed_tenants <= {anchor_tid}) or not (observed_tenants <= {anchor_tid}):
            return False

        anchor = verified_anchors[0]
        expected_binding = {
            "tenant_id": anchor_tid,
            "subject_id": record.requested_by,
            "export_id": record.export_id,
            "record_hash": record.record_hash,
            "bundle_checksum": record.bundle_checksum,
            "audit_event_id": record.audit_event_id,
            "audit_event_hash": anchor.metadata["audit_event_hash"],
            "sink_id": record.worm_sink_id,
            "original_snapshot_sha256": anchor.metadata["original_snapshot_sha256"],
            "original_governance_hash": anchor.metadata["original_governance_hash"],
            "snapshot_audit_event_id": anchor.event_id,
            "snapshot_audit_event_hash": anchor.event_hash,
        }

        foreign_doc_store = TenantScopedDocumentStore(
            SqliteDocumentStore(self.service.engine), anchor_tid
        )
        try:
            foreign_intent = foreign_doc_store.get(
                "audit.retained_evidence_delivery", record.export_id
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DELIVERY_UNAVAILABLE"
            ) from exc
        if not isinstance(foreign_intent, dict) or any(
            foreign_intent.get(key) != value for key, value in expected_binding.items()
        ):
            return False

        try:
            foreign_job = self.service.delivery.queue.get_by_idempotency_key(
                f"retained-evidence:{anchor_tid}:{record.export_id}"
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DELIVERY_UNAVAILABLE"
            ) from exc
        if (
            foreign_job is None
            or foreign_job.job_type != JOB_TYPE
            or foreign_job.correlation_id != record.correlation_id
            or not isinstance(foreign_job.payload, dict)
            or any(
                foreign_job.payload.get(key) != value
                for key, value in expected_binding.items()
            )
        ):
            return False

        try:
            foreign_decision = DurableDecisionStore(foreign_doc_store).get_decision(
                record.program_id
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DECISION_UNAVAILABLE"
            ) from exc
        if (
            not isinstance(foreign_decision, SiteScoreDecision)
            or foreign_decision.tenant_id != anchor_tid
            or foreign_decision.decision_id != record.program_id
        ):
            return False

        return True

    def _observe_secondary_tenants(self, record, *, tenant_id: str) -> tuple[set[str], bool]:
        """Inspect secondary durable sources for tenant attribution and conflicts."""
        has_audit_id = isinstance(record.audit_event_id, str) and bool(record.audit_event_id.strip())
        has_program_id = isinstance(record.program_id, str) and bool(record.program_id.strip())
        observed_tenants: set[str] = set()
        has_invalid = False
        matched_legacy_audit = False
        matched_foreign_legacy_audit = False

        if has_audit_id:
            audit_integrity_failed = False
            try:
                event = self._get_verified_audit_event_for_tenant(
                    record.audit_event_id, tenant_id=tenant_id
                )
            except AuditIntegrityError:
                audit_integrity_failed = True
                has_invalid = True
                raw_claimed, _raw_meta_corrupt = self._raw_audit_event_claimed_tenants(
                    record.audit_event_id
                )
                observed_tenants.update(raw_claimed)
                event = None
            except SiteScoreEvidenceUnavailable:
                raise
            except Exception as exc:
                raise SiteScoreEvidenceUnavailable(
                    "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
                ) from exc
            if event is not None:
                if retained_export_audit_matches(record, event, tenant_id=tenant_id):
                    observed_tenants.add(tenant_id)
                else:
                    has_invalid = True
                    observed_tenants.add(tenant_id)
            elif not audit_integrity_failed:
                try:
                    raw_event = self._load_verified_audit_event_by_id(record.audit_event_id)
                except AuditIntegrityError:
                    has_invalid = True
                    raw_claimed, _raw_meta_corrupt = self._raw_audit_event_claimed_tenants(
                        record.audit_event_id
                    )
                    observed_tenants.update(raw_claimed)
                    raw_event = None
                if raw_event is not None and isinstance(raw_event.metadata, dict):
                    raw_tid = raw_event.metadata.get("tenant_id")
                    if isinstance(raw_tid, str) and raw_tid.strip():
                        if raw_tid.strip() != tenant_id:
                            observed_tenants.add(raw_tid.strip())
                    else:
                        parsed_legacy = self._parse_legacy_http_boundary(
                            raw_event.metadata.get("identity_boundary")
                        )
                        if parsed_legacy is not None:
                            legacy_tid, _legacy_sid = parsed_legacy
                            if legacy_tid != tenant_id:
                                observed_tenants.add(legacy_tid)
                                if self._legacy_audit_event_matches_record(
                                    raw_event, record, tenant_id=legacy_tid
                                ) and self._legacy_bundle_matches_record(
                                    record, raw_event, tenant_id=legacy_tid
                                ):
                                    matched_foreign_legacy_audit = True
                            elif self._legacy_audit_event_matches_record(
                                raw_event, record, tenant_id=tenant_id
                            ) and self._legacy_bundle_matches_record(
                                record, raw_event, tenant_id=tenant_id
                            ):
                                matched_legacy_audit = True
                                observed_tenants.add(tenant_id)
                            else:
                                has_invalid = True
                                observed_tenants.add(tenant_id)

        try:
            intent = self.service.delivery.store.get(
                "audit.retained_evidence_delivery", record.export_id
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DELIVERY_UNAVAILABLE"
            ) from exc
        if matched_legacy_audit and intent is not None:
            has_invalid = True
            observed_tenants.add(tenant_id)
        if intent is not None and not isinstance(intent, dict):
            has_invalid = True
            observed_tenants.add(tenant_id)
        elif isinstance(intent, dict):
            raw_intent_tid = intent.get("tenant_id")
            intent_tid = (
                raw_intent_tid.strip()
                if isinstance(raw_intent_tid, str) and raw_intent_tid.strip()
                else None
            )
            if intent_tid is not None and intent_tid != tenant_id:
                observed_tenants.add(intent_tid)
            elif intent_tid == tenant_id:
                if (
                    intent.get("export_id") == record.export_id
                    and intent.get("bundle_checksum") == record.bundle_checksum
                    and intent.get("record_hash") == record.record_hash
                ):
                    observed_tenants.add(tenant_id)
                else:
                    has_invalid = True
                    observed_tenants.add(tenant_id)

        is_verified_legacy = (
            matched_legacy_audit or matched_foreign_legacy_audit
        ) and intent is None
        if has_program_id and not is_verified_legacy:
            try:
                decision = self.service.admission.source_owner.decisions.get_decision(
                    record.program_id
                )
            except Exception as exc:
                raise SiteScoreEvidenceUnavailable(
                    "CANONICAL_EVIDENCE_LEDGER_DECISION_UNAVAILABLE"
                ) from exc
            if isinstance(decision, SiteScoreDecision):
                if isinstance(decision.tenant_id, str) and decision.tenant_id.strip():
                    observed_tenants.add(decision.tenant_id.strip())

        return observed_tenants, has_invalid

    def _classify_record_tenant(self, record, *, tenant_id: str) -> tuple[str, bool]:
        """Classify a persisted retained export as tenant, foreign, or indeterminate.

        Returns ``(classification, touches_tenant)`` where ``touches_tenant`` is
        True when an indeterminate record references ``tenant_id`` through any
        explicit boundary or secondary durable source.
        """
        boundary_tenant, legacy_tenant, has_invalid_boundary = self._extract_bundle_tenants(
            record.bundle
        )
        explicit_tenants = {t for t in (boundary_tenant, legacy_tenant) if t is not None}
        if has_invalid_boundary or len(explicit_tenants) > 1:
            observed, has_invalid_secondary = self._observe_secondary_tenants(
                record, tenant_id=tenant_id
            )
            all_attributed = explicit_tenants | observed
            if not has_invalid_secondary and all_attributed and tenant_id not in all_attributed:
                return "foreign", False
            touches = tenant_id in all_attributed or has_invalid_secondary
            return "indeterminate", touches

        has_audit_id = isinstance(record.audit_event_id, str) and bool(record.audit_event_id.strip())
        has_program_id = isinstance(record.program_id, str) and bool(record.program_id.strip())

        if len(explicit_tenants) == 1:
            explicit_tid = next(iter(explicit_tenants))
            if explicit_tid != tenant_id:
                return "foreign", False

            if boundary_tenant is None and legacy_tenant == tenant_id:
                if has_audit_id:
                    try:
                        canonical_event = self._get_verified_audit_event_for_tenant(
                            record.audit_event_id, tenant_id=tenant_id
                        )
                    except AuditIntegrityError:
                        return "indeterminate", True
                    except SiteScoreEvidenceUnavailable:
                        raise
                    except Exception as exc:
                        raise SiteScoreEvidenceUnavailable(
                            "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
                        ) from exc
                    if canonical_event is not None:
                        return "indeterminate", True
                if self._verified_legacy_export_for_tenant(record, tenant_id=tenant_id):
                    return "tenant", True
                return "indeterminate", True

            if not self._canonical_identity_boundary_matches_record(
                record.bundle, record, tenant_id=tenant_id
            ):
                return "indeterminate", True

            if has_audit_id:
                try:
                    event = self._get_verified_audit_event_for_tenant(
                        record.audit_event_id, tenant_id=tenant_id
                    )
                except AuditIntegrityError:
                    return "indeterminate", True
                except SiteScoreEvidenceUnavailable:
                    raise
                except Exception as exc:
                    raise SiteScoreEvidenceUnavailable(
                        "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
                    ) from exc
                if event is None or not retained_export_audit_matches(
                    record, event, tenant_id=tenant_id
                ):
                    return "indeterminate", True

            try:
                intent = self.service.delivery.store.get(
                    "audit.retained_evidence_delivery", record.export_id
                )
            except Exception as exc:
                raise SiteScoreEvidenceUnavailable(
                    "CANONICAL_EVIDENCE_LEDGER_DELIVERY_UNAVAILABLE"
                ) from exc
            if intent is not None:
                if not isinstance(intent, dict):
                    return "indeterminate", True
                raw_intent_tid = intent.get("tenant_id")
                intent_tid = (
                    raw_intent_tid.strip()
                    if isinstance(raw_intent_tid, str) and raw_intent_tid.strip()
                    else None
                )
                if intent_tid is not None and intent_tid != tenant_id:
                    return "indeterminate", True
                if intent_tid == tenant_id and not (
                    intent.get("export_id") == record.export_id
                    and intent.get("bundle_checksum") == record.bundle_checksum
                    and intent.get("record_hash") == record.record_hash
                ):
                    return "indeterminate", True

            if has_program_id:
                try:
                    decision = self.service.admission.source_owner.decisions.get_decision(
                        record.program_id
                    )
                except Exception as exc:
                    raise SiteScoreEvidenceUnavailable(
                        "CANONICAL_EVIDENCE_LEDGER_DECISION_UNAVAILABLE"
                    ) from exc
                if isinstance(decision, SiteScoreDecision) and decision.tenant_id != tenant_id:
                    return "indeterminate", True

            return "tenant", True

        observed_tenants, has_invalid_secondary = self._observe_secondary_tenants(
            record, tenant_id=tenant_id
        )
        if has_invalid_secondary:
            if tenant_id not in observed_tenants and self._is_verified_foreign_purged_canonical_record(
                record, tenant_id=tenant_id, observed_tenants=observed_tenants
            ):
                return "foreign", False
            return "indeterminate", tenant_id in observed_tenants
        if observed_tenants == {tenant_id}:
            if record.purged_at is None:
                return "indeterminate", True
            return "tenant", True
        if observed_tenants and tenant_id not in observed_tenants:
            return "foreign", False
        return "indeterminate", tenant_id in observed_tenants

    @staticmethod
    def _record_classification_visible(record, *, principal: Principal) -> bool:
        """Check per-record classification clearance before inspecting ownership."""
        raw_class = (
            record.data_classification.strip().upper()
            if isinstance(record.data_classification, str)
            else ""
        )
        record_class = DataClassification.__members__.get(
            raw_class, DataClassification.HIGHLY_RESTRICTED
        )
        if record.sensitive and record_class < DataClassification.RESTRICTED:
            record_class = DataClassification.RESTRICTED
        return principal.scope.permits_classification(record_class)

    def _resolve_verified_candidate_binding(
        self, record, *, tenant_id: str
    ) -> tuple[str | None, str | None]:
        """Resolve and cross-verify candidate ownership from the canonical decision owner."""
        if not isinstance(record.program_id, str) or not record.program_id.strip():
            return None, "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"
        try:
            decision = self.service.admission.source_owner.decisions.get_decision(
                record.program_id
            )
        except Exception as exc:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_LEDGER_DECISION_UNAVAILABLE"
            ) from exc
        if (
            not isinstance(decision, SiteScoreDecision)
            or decision.tenant_id != tenant_id
            or not isinstance(decision.candidate_site_id, str)
            or not decision.candidate_site_id.strip()
        ):
            return None, "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"
        candidate_id = decision.candidate_site_id.strip()

        if isinstance(record.audit_event_id, str) and record.audit_event_id.strip():
            try:
                event = self._get_verified_audit_event_for_tenant(
                    record.audit_event_id, tenant_id=tenant_id
                )
            except AuditIntegrityError:
                return None, "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"
            except SiteScoreEvidenceUnavailable:
                raise
            except Exception as exc:
                raise SiteScoreEvidenceUnavailable(
                    "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
                ) from exc
            if (
                event is None
                or not retained_export_audit_matches(record, event, tenant_id=tenant_id)
                or event.metadata.get("candidate_id") != candidate_id
            ):
                return None, "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"

        if record.purged_at is None and not self._decision_log_matches_binding(
            record.bundle, decision_id=record.program_id, candidate_id=candidate_id
        ):
            return None, "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"

        return candidate_id, None

    def _record_candidate_visible(
        self,
        record,
        *,
        principal: Principal,
        tenant_id: str,
        covers_all_candidates: bool | None = None,
    ) -> bool:
        """Check per-record candidate ABAC scope using verified canonical bindings only."""
        unrestricted_candidates = (
            not any(getattr(principal.scope, axis, ()) for axis in CANDIDATE_SCOPE_AXES)
            if covers_all_candidates is None
            else covers_all_candidates
        )
        if self._verified_legacy_export_for_tenant(record, tenant_id=tenant_id):
            return unrestricted_candidates

        candidate_id, conflict_code = self._resolve_verified_candidate_binding(
            record, tenant_id=tenant_id
        )
        if conflict_code is not None or candidate_id is None:
            if unrestricted_candidates:
                raise SiteScoreEvidenceUnavailable(
                    conflict_code or "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"
                )
            return False

        try:
            self.service.admission.source_owner._authorize(principal, candidate_id)
        except SiteScoreEvidenceDenied as exc:
            if unrestricted_candidates:
                raise SiteScoreEvidenceUnavailable(
                    "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"
                ) from exc
            return False
        except SiteScoreEvidenceUnavailable as exc:
            if not unrestricted_candidates and isinstance(
                exc.__cause__, NetworkReviewConflict
            ):
                return False
            raise
        return True

    def _belongs_to_tenant(self, record, *, tenant_id: str) -> bool:
        """Determine whether a persisted retained export belongs to ``tenant_id``.

        Explicit bundle tenant boundaries are authoritative: secondary sources
        may reject a conflicting record, but can never override an explicit
        foreign or malformed boundary. Any durable read failure fails closed via
        ``SiteScoreEvidenceUnavailable`` instead of returning ``False``/zero.
        """
        classification, _touches = self._classify_record_tenant(record, tenant_id=tenant_id)
        return classification == "tenant"

    def tenant_retained_ledger(
        self, principal: Principal, *, correlation_id: str | None = None
    ) -> dict:
        """Return safe tenant-scoped retained export counts, digest, and correlation matches."""
        self.service._binding(principal)
        tenant_id = principal.tenant_id.strip() if isinstance(principal.tenant_id, str) else ""
        if (
            not isinstance(principal, Principal)
            or not principal.authenticated
            or not tenant_id
            or not isinstance(principal.subject_id, str)
            or not principal.subject_id.strip()
            or not rbac_allows(principal, "audit", Action.VIEW)
            or not rbac_allows(principal, "audit", Action.EXPORT)
            or not rbac_allows(principal, "operator_console", Action.VIEW)
            or not principal.scope.permits_module("operator_console")
            or not rbac_allows(principal, "sitescore", Action.VIEW)
            or not principal.scope.permits_module("sitescore")
            or not principal.scope.permits_classification(SUPPORTED_CLASSIFICATION)
        ):
            raise SiteScoreEvidenceDenied("CANONICAL_EVIDENCE_SCOPE_DENIED")
        normalized_corr: str | None = None
        if correlation_id is not None:
            if not isinstance(correlation_id, str) or not correlation_id.strip():
                raise ValueError("Actual correlation_id required")
            normalized_corr = correlation_id.strip()
        coverage = ledger_observer_coverage(principal)
        with self.service.engine.transaction():
            try:
                records = self.service.delivery.evidence_store.list_all()
            except Exception as exc:
                raise SiteScoreEvidenceUnavailable(
                    "CANONICAL_EVIDENCE_LEDGER_STORE_UNAVAILABLE"
                ) from exc
            scoped_records = []
            for record in records:
                if not self._record_classification_visible(record, principal=principal):
                    continue
                classification, _touches_tenant = self._classify_record_tenant(
                    record, tenant_id=tenant_id
                )
                if classification == "tenant":
                    if self._record_candidate_visible(
                        record,
                        principal=principal,
                        tenant_id=tenant_id,
                        covers_all_candidates=coverage["covers_all_candidates"],
                    ):
                        scoped_records.append(record)
                elif classification == "indeterminate":
                    if coverage["covers_all_candidates"]:
                        raise SiteScoreEvidenceUnavailable(
                            "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
                        )
        digest = sha256_hex(
            [
                {
                    "record_hash": record.record_hash,
                    "correlation_id": record.correlation_id,
                    "owned_by_caller": record.requested_by == principal.subject_id,
                }
                for record in scoped_records
            ]
        )
        corr_records = (
            [record for record in scoped_records if record.correlation_id == normalized_corr]
            if normalized_corr is not None
            else []
        )
        return {
            "tenant_id": tenant_id,
            "correlation_id": normalized_corr,
            "tenant_retained_count": len(scoped_records),
            "tenant_retained_digest": digest,
            "correlation_match_count": len(corr_records) if normalized_corr is not None else None,
            "correlation_export_ids": (
                [
                    record.export_id
                    for record in corr_records
                    if record.requested_by == principal.subject_id
                ]
                if normalized_corr is not None
                else []
            ),
            "observer_coverage": coverage,
        }

    def content(self, principal: Principal, export_id: str, *, correlation_id: str) -> bytes:
        return self.artifact(principal, export_id, correlation_id=correlation_id, format="json").content

    def artifact(self, principal: Principal, export_id: str, *, correlation_id: str, format: str):
        if format not in ("json", "csv", "pdf"):
            raise _missing("unimplemented_artifact_format")
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            raise ValueError("Actual request correlation required")
        service = self.service
        with service.engine.transaction():
            # SQLite transaction() is deferred until a statement starts it;
            # the audit outbox requires the real SQL transaction already active.
            # PostgreSQL keeps the original transaction/connection semantics.
            if getattr(service.engine, "dialect", "") != "postgresql" and not service.engine._conn.in_transaction:
                service.engine.execute("BEGIN IMMEDIATE")
            record, intent, candidate = self._current(principal, export_id)
            if record.purged_at is not None:
                raise _missing("purged_content")
            if intent.get("status") != "delivered":
                raise _missing("retained_external_delivery_pending")
            receipt = self._external(record, intent)
            content = general_retained_document_bytes(record)
            # Assert the exact bytes are the allowlist document, rather than a
            # retained SQL row or a JSON name attached to a different format.
            if json.loads(content) != record.bundle["document"]:
                raise _missing("retained_general_projection")
            artifact = render_general_document(record.bundle["document"], format)
            event = AuditEvent(event_type="audit.evidence_download.v1", actor=principal.subject_id,
                action="export", resource="audit-evidence/" + record.export_id, outcome="response_generated",
                correlation_id=correlation_id, metadata={"tenant_id": principal.tenant_id,
                    "export_id": record.export_id, "reason": record.purpose,
                    "decision_id": record.program_id, "artifact_sha256": artifact.sha256,
                    "artifact_bytes": len(artifact.content), "format": format, "masking_profile": "masked",
                    "canonical_json_sha256": sha256_hex(record.bundle["document"]),
                    "retained_snapshot_checksum": receipt["checksum"],
                    "retained_canonical_json_snapshot_checksum": receipt["checksum"],
                    "retained_canonical_json_external_acknowledged": True,
                    "retained_ack_scope": "original_retained_record_snapshot_including_canonical_json",
                    "generated_artifact_external_acknowledged": False})
            audit_delivery = DurableAuditDelivery(service.engine, principal.tenant_id,
                service.delivery.queue, service.delivery.sink)
            with service.delivery.audit_log.transactional_worm_sink(audit_delivery):
                service.delivery.audit_log.record(event)
            # Recheck immediately before returning; this read never calls a
            # scoring writer or supplies missing execution/outcome facts.
            service.admission.source_owner._authorize(principal, candidate)
            return artifact

    def _external(self, record, intent) -> dict:
        service = self.service
        receipt = verified_retained_receipt(service.delivery.sink_id, intent.get("receipt"), record, intent)
        # General producers always commit the original without hold/purge.
        # Reconstruct that exact snapshot only if its anchored hash matches;
        # legal hold never changes the externally retained original bytes.
        original = replace(record, legal_hold=False, governance_log=(),
            governance_hash=intent["original_governance_hash"], purged_at=None, tombstone_hash=None)
        if sha256_hex(original.to_dict()) != intent["original_snapshot_sha256"]:
            raise _missing("retained_original_snapshot_required")
        lookup = getattr(service.delivery.sink, "lookup_retained_evidence", None)
        actual_receipt = lookup(original) if callable(lookup) else None
        if actual_receipt is None or verified_retained_receipt(service.delivery.sink_id,
                actual_receipt, record, intent) != receipt:
            raise _missing("retained_external_receipt_unavailable")
        return receipt
