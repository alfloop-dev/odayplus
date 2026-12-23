"""Govern workspace application service (ODP-OC-R4-009).

Aggregates the complete Govern (治理稽核) surface into a single snapshot and
owns the write paths the workspace needs:

  • snapshot()                → approvals, decisions, audit trail, status board
                                 (Data Quality / Model / Connector / SLA / Users)
                                 and evidence-package history — every governance
                                 value builder reachable from one payload.
  • decide()                  → approve / return / reject an approval with the
                                 return/reject-requires-reason policy enforced
                                 server-side; persists a Decision Log row and an
                                 Audit Trail event so the outcome survives reload.
  • export_evidence_package() → records scope, range, format, actor, correlation
                                 and retention policy; appends an Audit Trail
                                 event and a history entry.

Aggregation contract
--------------------
Local/test mode retains the deterministic package fixture. Production mode
aggregates SiteScore decisions, AVM reports, NetPlan approvals, and PriceOps
plans from tenant-scoped canonical durable repositories.

Design source: canonical package 6 (r4-20260707-package-6),
data-screen-label "Govern 治理稽核".
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from modules.opsboard.application.growth import GrowthConflict, GrowthNotFound, GrowthPolicyError

__all__ = [
    "GovernanceService",
    "GovernanceNotFound",
    "GovernancePolicyError",
    "GovernanceConflict",
    "GovernanceAccessDenied",
    "GovernanceExportUnavailable",
    "DECISION_ACTIONS",
    "retained_export_audit_matches",
]

# The three decision verbs the Approval Center exposes (package-6 buttons
# 核准 / 退回修改 / 駁回).  "approve" is optional-reason; the other two require one.
DECISION_ACTIONS = ("approve", "return", "reject")
_REASON_REQUIRED = {"return", "reject"}
_MIN_REASON_LEN = 10

_FINAL_DECISION_LABEL = {
    "approve": "Approved",
    "return": "Returned",
    "reject": "Rejected",
}
_APPROVAL_STATUS = {
    "approve": "approved",
    "return": "returned",
    "reject": "rejected",
}


class GovernanceNotFound(Exception):
    """Raised when an approval id is not present in the governance ledger."""


class GovernancePolicyError(Exception):
    """Raised when a decision violates a server-side approval policy.

    The canonical case is a return/reject submitted without the required
    reason; the message is safe to surface to the client (HTTP 422).
    """


class GovernanceConflict(Exception):
    """Raised when a decision targets an approval that is no longer pending."""


def _now_iso_minute() -> str:
    """Return an ISO-ish 'YYYY-MM-DD HH:MM' stamp (Decision Log / Audit format)."""
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M")


def _clone(value: Any) -> Any:
    return deepcopy(value)


def _growth_decision_provenance(item: dict[str, Any]) -> tuple[str | None, str | None]:
    """Read frozen owner references, without hydrating from current freshness."""
    model = item.get("modelVersion")
    model = model if isinstance(model, str) and model.strip() else None
    ids = item.get("sourceSnapshotIds")
    snapshot = (
        ", ".join(ids)
        if isinstance(ids, (list, tuple)) and ids
        and all(isinstance(value, str) and value.strip() for value in ids)
        else None
    )
    return model, snapshot


class GovernanceAccessDenied(PermissionError):
    """Raised when the verified principal lacks required canonical export authority."""


class GovernanceExportUnavailable(RuntimeError):
    """Formal export has no admitted artifact/policy binding yet."""


_CANONICAL_SECTION_MAP = {
    "decision_log": "decision_log",
    "decision log": "decision_log",
    "audit": "audit",
    "audit trail": "audit",
}


def _parse_canonical_window(date_from: str, date_to: str) -> tuple[datetime, datetime]:
    """Parse Governance date/datetime range into UTC-aware bounds."""
    if (
        not isinstance(date_from, str)
        or not date_from.strip()
        or not isinstance(date_to, str)
        or not date_to.strip()
    ):
        raise GovernancePolicyError("invalid dateFrom/dateTo window")

    def _parse(raw: str, *, end_of_day: bool) -> datetime:
        text = raw.strip()
        if len(text) == 10 and "T" not in text and " " not in text:
            try:
                parsed_date = datetime.strptime(text, "%Y-%m-%d").date()
            except ValueError as exc:
                raise GovernancePolicyError("invalid dateFrom/dateTo window") from exc
            if end_of_day:
                return datetime(
                    parsed_date.year, parsed_date.month, parsed_date.day,
                    23, 59, 59, 999999, tzinfo=UTC,
                )
            return datetime(
                parsed_date.year, parsed_date.month, parsed_date.day,
                0, 0, 0, tzinfo=UTC,
            )
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            else:
                parsed = parsed.astimezone(UTC)
        except (ValueError, OverflowError) as exc:
            raise GovernancePolicyError("invalid dateFrom/dateTo window") from exc
        return parsed

    start = _parse(date_from, end_of_day=False)
    end = _parse(date_to, end_of_day=True)
    if start > end:
        raise GovernancePolicyError("invalid dateFrom/dateTo window")
    return start, end


def retained_export_audit_matches(
    record: Any,
    event: Any,
    *,
    tenant_id: str,
    subject_id: str | None = None,
) -> bool:
    """Verify immutable audit-event identity and correlation binding for a retained export."""
    if record is None or event is None:
        return False
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        return False
    if subject_id is not None and (not isinstance(subject_id, str) or not subject_id.strip()):
        return False
    metadata = getattr(event, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    record_audit_id = getattr(record, "audit_event_id", None)
    record_requested_by = getattr(record, "requested_by", None)
    record_correlation_id = getattr(record, "correlation_id", None)
    if (
        not isinstance(record_audit_id, str)
        or not record_audit_id.strip()
        or not isinstance(record_requested_by, str)
        or not record_requested_by.strip()
        or not isinstance(record_correlation_id, str)
        or not record_correlation_id.strip()
    ):
        return False
    return (
        event.event_id == record_audit_id
        and event.event_type == "audit.evidence_export.v1"
        and event.action == "export"
        and (subject_id is None or event.actor == subject_id)
        and event.actor == record_requested_by
        and event.resource == f"audit-evidence/{record.export_id}"
        and event.correlation_id == record_correlation_id
        and metadata.get("tenant_id") == tenant_id
        and metadata.get("decision_id") == record.program_id
        and metadata.get("bundle_checksum") == record.bundle_checksum
    )


def _extract_retained_metadata(record: Any, event: Any) -> dict[str, Any]:
    """Extract safe canonical metadata from active or purged retained evidence."""
    if event is None:
        raise ValueError("retained export audit event is required")
    meta = dict(getattr(event, "metadata", None) or {})
    sections: list[str] = []
    decision_version: int | None = None
    source_digest: str | None = meta.get("source_digest") if isinstance(meta.get("source_digest"), str) else None
    artifact_sha256: str | None = meta.get("artifact_sha256") if isinstance(meta.get("artifact_sha256"), str) else None
    program_label: str | None = meta.get("program_label") if isinstance(meta.get("program_label"), str) else None

    if getattr(record, "purged_at", None) is None and isinstance(getattr(record, "bundle", None), dict):
        bundle = record.bundle
        selection = bundle.get("selection") if isinstance(bundle.get("selection"), dict) else {}
        selector = selection.get("selector") if isinstance(selection.get("selector"), dict) else {}
        raw_sections = selector.get("sections")
        if isinstance(raw_sections, (list, tuple)):
            sections = [str(item) for item in raw_sections if isinstance(item, str) and item.strip()]
        raw_version = selector.get("expected_decision_version")
        if type(raw_version) is int and raw_version >= 1:
            decision_version = raw_version
        if isinstance(selection.get("program_label"), str):
            program_label = selection["program_label"]
        if isinstance(bundle.get("source_digest"), str):
            source_digest = bundle["source_digest"]
        if isinstance(bundle.get("artifact_sha256"), str):
            artifact_sha256 = bundle["artifact_sha256"]

    if not sections:
        raw_meta_sections = meta.get("selected_sections")
        if isinstance(raw_meta_sections, (list, tuple)):
            sections = [str(item) for item in raw_meta_sections if isinstance(item, str) and item.strip()]
        elif isinstance(getattr(record, "export_scope", None), str) and record.export_scope.strip():
            sections = [part.strip() for part in record.export_scope.split(",") if part.strip()]

    return {
        "sections": sections,
        "decision_version": decision_version,
        "source_digest": source_digest,
        "artifact_sha256": artifact_sha256,
        "program_label": program_label,
    }


def _canonical_evidence_history_row(record: Any, event: Any, summary: dict[str, Any]) -> dict[str, Any]:
    """Project a retained SiteScore export into Governance history format."""
    extracted = _extract_retained_metadata(record, event)
    return {
        "id": record.export_id,
        "range": f"{record.period_start.isoformat()} – {record.period_end.isoformat()}",
        "mod": "SiteScore",
        "fmt": "json",
        "t": record.generated_at.isoformat(),
        "by": record.requested_by,
        "module": "SiteScore",
        "entityRef": record.program_id,
        "decisionId": record.program_id,
        "decisionVersion": extracted["decision_version"],
        "sections": extracted["sections"],
        "reason": record.purpose,
        "programLabel": extracted["program_label"],
        "auditEventId": record.audit_event_id,
        "correlationId": record.correlation_id,
        "sourceDigest": extracted["source_digest"],
        "artifactSha256": extracted["artifact_sha256"],
        "bundleChecksum": record.bundle_checksum,
        "recordHash": record.record_hash,
        "classification": record.data_classification,
        "retentionPolicy": record.retention_class,
        "retainUntil": record.retain_until.isoformat(),
        "legalHold": record.legal_hold,
        "purgedAt": record.purged_at.isoformat() if record.purged_at else None,
        "deliveryStatus": summary["delivery_status"],
        "externalAcknowledged": summary["external_acknowledged"],
        "downloadReady": summary["download_ready"],
    }


def _canonical_evidence_audit_row(record: Any, event: Any) -> dict[str, Any]:
    """Project an immutable export AuditEvent into Governance auditRows format."""
    extracted = _extract_retained_metadata(record, event)
    occurred = event.occurred_at.isoformat()
    return {
        "id": event.event_id,
        "category": "export",
        "timestamp": occurred,
        "occurredAt": occurred,
        "actor": event.actor,
        "action": event.action,
        "eventType": event.event_type,
        "outcome": event.outcome,
        "module": "SiteScore",
        "entityRef": record.program_id,
        "exportId": record.export_id,
        "decisionId": record.program_id,
        "correlationId": event.correlation_id,
        "bundleChecksum": record.bundle_checksum,
        "artifactSha256": extracted["artifact_sha256"],
        "sourceDigest": extracted["source_digest"],
        "eventHash": event.event_hash,
        "reason": record.purpose,
        "summary": (
            f"Exported SiteScore evidence {record.export_id} "
            f"for {record.program_id} ({record.export_scope})"
        ),
    }


def _canonical_export_package_record(
    record: Any,
    event: Any,
    retained: dict[str, Any],
    *,
    role: str,
) -> dict[str, Any]:
    """Build the Governance POST /evidence-package response payload from committed state."""
    extracted = _extract_retained_metadata(record, event)
    sections = extracted["sections"]
    return {
        "id": record.export_id,
        "file": f"{record.export_id}.json",
        "size": f"{retained['artifact_bytes']} B",
        "range": f"{record.period_start.isoformat()} – {record.period_end.isoformat()}",
        "scope": {
            "dateFrom": record.period_start.isoformat(),
            "dateTo": record.period_end.isoformat(),
            "modules": ["SiteScore"],
            "contents": sections,
        },
        "format": "json",
        "actor": record.requested_by,
        "role": role,
        "correlationId": record.correlation_id,
        "retentionPolicy": record.retention_class,
        "generatedAt": record.generated_at.isoformat(),
        "decisionId": record.program_id,
        "decisionVersion": extracted["decision_version"],
        "sections": sections,
        "reason": record.purpose,
        "programLabel": extracted["program_label"],
        "auditEventId": record.audit_event_id,
        "sourceDigest": extracted["source_digest"],
        "bundleChecksum": record.bundle_checksum,
        "recordHash": record.record_hash,
        "artifactSha256": retained["artifact_sha256"],
        "artifactBytes": retained["artifact_bytes"],
        "artifactMediaType": retained["artifact_media_type"],
        "retainUntil": record.retain_until.isoformat(),
        "classification": record.data_classification,
        "deliveryStatus": retained["delivery_status"],
        "externalAcknowledged": retained["external_acknowledged"],
        "downloadReady": retained["download_ready"],
        "receiptId": retained["receipt_id"],
    }


class GovernanceService:
    """In-memory Govern workspace aggregation + write service.

    One instance per API-router lifetime (mirrors ``OperatorStateService`` and
    ``GrowthService``) so writes are visible to subsequent reads.  Optionally
    merges a shared ``GrowthService`` for live Growth decisions/approvals.
    """

    def __init__(
        self,
        *,
        growth_service: Any | None = None,
        initial_state: dict[str, Any] | None = None,
        seed_fixtures: bool = True,
        sitescore_decision_repository: Any | None = None,
        sitescore_approval_repository: Any | None = None,
        avm_repository: Any | None = None,
        netplan_repository: Any | None = None,
        priceops_repository: Any | None = None,
        tenant_id: str | None = None,
        require_canonical: bool = False,
        canonical_evidence_export_provider: Any | None = None,
    ) -> None:
        self._seed_fixtures = seed_fixtures
        self._growth = growth_service
        self._sitescore_decision_repository = sitescore_decision_repository
        self._sitescore_approval_repository = sitescore_approval_repository
        self._avm_repository = avm_repository
        self._netplan_repository = netplan_repository
        self._priceops_repository = priceops_repository
        self._tenant_id = tenant_id
        self._require_canonical = require_canonical
        self._canonical_evidence_export_provider = canonical_evidence_export_provider
        self._state = _clone(
            initial_state
            if initial_state is not None
            else _seed_state()
            if seed_fixtures
            else _empty_state()
        )
        self._idempotency = _clone(self._state.pop("idempotency", {}))
        if self._require_canonical:
            self._refresh_canonical()

    def export_state(self) -> dict[str, Any]:
        return {
            **_clone(self._state),
            "idempotency": _clone(self._idempotency),
        }

    def _command_replay(
        self, *, operation: str, payload: dict[str, Any], actor: str,
        role: str, tenant_id: str | None, idempotency_key: str | None,
    ) -> tuple[str | None, str, dict[str, Any] | None]:
        tenant = tenant_id or self._tenant_id
        if self._tenant_id and tenant != self._tenant_id:
            raise GovernancePolicyError("TENANT_SCOPE_DENIED")
        if not tenant and not self._seed_fixtures:
            raise GovernancePolicyError("TENANT_SCOPE_REQUIRED")
        if not actor or not actor.strip():
            raise GovernancePolicyError("AUTHENTICATED_ACTOR_REQUIRED")
        request_sha = hashlib.sha256(json.dumps(
            {"operation": operation, "payload": payload, "role": role},
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()
        key = hashlib.sha256(json.dumps([tenant, actor, idempotency_key]).encode()).hexdigest() if idempotency_key else None
        cached = self._state.get("commandIdempotency", {}).get(key) if key else None
        if cached is not None:
            if cached["requestSha256"] != request_sha:
                raise GovernanceConflict("IDEMPOTENCY_CONFLICT")
            return key, request_sha, {**_clone(cached["response"]), "idempotentReplay": True}
        if idempotency_key in self._idempotency:
            raise GovernanceConflict("UNBOUND_LEGACY_REPLAY")
        return key, request_sha, None

    def _save_command_receipt(self, key: str | None, request_sha: str, response: dict[str, Any]) -> None:
        if key:
            self._state.setdefault("commandIdempotency", {})[key] = {
                "requestSha256": request_sha, "response": _clone(response),
            }

    def export_growth_state(self) -> dict[str, Any] | None:
        if self._growth is None:
            return None
        exporter = getattr(self._growth, "export_state", None)
        return exporter() if exporter is not None else None

    def upsert_approval(self, approval: dict[str, Any]) -> dict[str, Any]:
        row = _clone(approval)
        for index, existing in enumerate(self._state["approvals"]):
            if existing.get("id") == row.get("id"):
                self._state["approvals"][index] = row
                return _clone(row)
        self._state["approvals"].append(row)
        return _clone(row)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    def _resolve_canonical_evidence_export(self) -> Any:
        from modules.opsboard.audit.application.evidence_general_retention import (
            GeneralSiteScoreRetainedExport,
        )
        from modules.opsboard.audit.application.sitescore_evidence import (
            SiteScoreEvidenceUnavailable,
        )

        if self._canonical_evidence_export_provider is None:
            raise SiteScoreEvidenceUnavailable("CANONICAL_EVIDENCE_EXPORT_REQUIRED")
        retained_service = self._canonical_evidence_export_provider()
        if not isinstance(retained_service, GeneralSiteScoreRetainedExport):
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_INPUT_REQUIRED:general_export_owner"
            )
        decision_engine = getattr(self._sitescore_decision_repository, "engine", None)
        if decision_engine is not None and retained_service.engine is not decision_engine:
            raise SiteScoreEvidenceUnavailable(
                "CANONICAL_EVIDENCE_INPUT_REQUIRED:same_engine_general_source_owner"
            )
        return retained_service

    def _canonical_retained_exports(
        self,
        principal: Any | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        from modules.opsboard.audit.application.evidence_general_admission import (
            SUPPORTED_CLASSIFICATION,
        )
        from modules.opsboard.audit.application.evidence_general_read import (
            GeneralSiteScoreRetainedReader,
        )
        from modules.opsboard.audit.application.sitescore_evidence import (
            SiteScoreEvidenceDenied,
            SiteScoreEvidenceUnavailable,
        )
        from shared.audit.integrity import AuditIntegrityError
        from shared.audit.persistence import EvidenceIntegrityError
        from shared.auth import Action, Principal, rbac_allows
        from shared.jobs.queue import NonRetryableJobError

        if not self._require_canonical or self._canonical_evidence_export_provider is None:
            return [], []
        if (
            not isinstance(principal, Principal)
            or not principal.authenticated
            or not principal.subject_id
            or not principal.tenant_id
            or (self._tenant_id and principal.tenant_id != self._tenant_id)
        ):
            return [], []
        if (
            not rbac_allows(principal, "audit", Action.EXPORT)
            or not rbac_allows(principal, "operator_console", Action.VIEW)
            or not principal.scope.permits_module("operator_console")
            or not rbac_allows(principal, "sitescore", Action.VIEW)
            or not principal.scope.permits_classification(SUPPORTED_CLASSIFICATION)
        ):
            return [], []
        try:
            retained_service = self._resolve_canonical_evidence_export()
        except SiteScoreEvidenceDenied:
            return [], []
        except SiteScoreEvidenceUnavailable as exc:
            raise GovernanceExportUnavailable(str(exc)) from exc

        packages: list[dict[str, Any]] = []
        audit_rows: list[dict[str, Any]] = []
        try:
            with retained_service.engine.transaction():
                summaries = GeneralSiteScoreRetainedReader(retained_service).history(principal)
                for summary in reversed(summaries):
                    record = retained_service.delivery.evidence_store.get(summary["export_id"])
                    if record is None:
                        raise GovernanceExportUnavailable(
                            "CANONICAL_EVIDENCE_INPUT_REQUIRED:retained_record_unavailable"
                        )
                    event = retained_service.delivery.audit_log.get_event(
                        record.audit_event_id,
                        tenant_id=principal.tenant_id,
                    )
                    if not retained_export_audit_matches(
                        record,
                        event,
                        tenant_id=principal.tenant_id,
                        subject_id=principal.subject_id,
                    ):
                        raise GovernanceExportUnavailable(
                            "CANONICAL_EVIDENCE_INPUT_REQUIRED:retained_audit_event_unavailable"
                        )
                    packages.append(_canonical_evidence_history_row(record, event, summary))
                    audit_rows.append(_canonical_evidence_audit_row(record, event))
        except SiteScoreEvidenceDenied:
            return [], []
        except SiteScoreEvidenceUnavailable as exc:
            raise GovernanceExportUnavailable(str(exc)) from exc
        except NonRetryableJobError as exc:
            raise GovernanceExportUnavailable(
                "CANONICAL_EVIDENCE_INPUT_REQUIRED:retained_external_receipt_unavailable"
            ) from exc
        except (EvidenceIntegrityError, AuditIntegrityError) as exc:
            raise GovernanceExportUnavailable(
                "CANONICAL_EVIDENCE_INPUT_REQUIRED:retained_integrity_unavailable"
            ) from exc
        return packages, audit_rows

    def snapshot(
        self,
        *,
        role_id: str | None = None,
        correlation_id: str | None = None,
        principal: Any | None = None,
        include_retained_exports: bool = True,
    ) -> dict[str, Any]:
        """Return the full Govern workspace snapshot.

        ``role_id`` is accepted for parity with the role-aware shell; the Govern
        workspace is an oversight surface, so the snapshot is not row-filtered by
        role here (visibility is enforced by workspace navigation policy).
        """
        if self._require_canonical:
            self._refresh_canonical()
            retained_packages, retained_audit_rows = (
                self._canonical_retained_exports(principal)
                if include_retained_exports
                else ([], [])
            )
            audit_rows = retained_audit_rows + _clone(self._state["auditRows"])
            evidence_packages = retained_packages
        else:
            audit_rows = _clone(self._state["auditRows"])
            evidence_packages = _clone(self._state["evidencePackages"])
        approvals = self._merged_approvals()
        decisions = self._merged_decisions()
        return {
            "approvals": approvals,
            "decisions": decisions,
            "auditRows": audit_rows,
            "statusBoard": _clone(self._state["statusBoard"]),
            "evidencePackages": evidence_packages,
            "counts": {
                "pendingApprovals": sum(1 for a in approvals if a["status"] == "pending"),
                "decisions": len(decisions),
                "auditRows": len(audit_rows),
            },
            "role_id": role_id,
            "correlation_id": correlation_id,
            "source": "canonical" if self._require_canonical else "api",
        }

    def _merged_approvals(self) -> list[dict[str, Any]]:
        """Own approvals + live Growth pending approvals (deduped by id)."""
        rows = _clone(self._state["approvals"])
        seen = {row["id"] for row in rows}
        for growth_row in self._growth_approvals():
            if growth_row["id"] not in seen:
                rows.append(growth_row)
                seen.add(growth_row["id"])
        return rows

    def _merged_decisions(self) -> list[dict[str, Any]]:
        """Own Decision Log + live Growth decisions (deduped, newest first)."""
        rows = _clone(self._state["decisions"])
        seen = {row["id"] for row in rows}
        for growth_row in self._growth_decisions():
            if growth_row["id"] not in seen:
                rows.append(growth_row)
                seen.add(growth_row["id"])
        return rows

    def _growth_approvals(self) -> list[dict[str, Any]]:
        if self._growth is None:
            return []
        out: list[dict[str, Any]] = []
        for item in self._growth.list_approvals():
            if item.get("status") != "pending":
                continue
            out.append(
                {
                    "id": item["id"],
                    "module": "Growth",
                    "title": item.get("title", item["id"]),
                    "requestor": item.get("requester", "Growth Manager"),
                    "submittedAt": item.get("createdAt", ""),
                    "status": "pending",
                    "priority": {"高": "high", "中": "medium", "低": "low"}.get(str(item.get("risk", ""))),
                    "owner": item.get("approver", "行銷經理"),
                    "sla": item.get("due", ""),
                    "entityRef": item.get("ref", item["id"]),
                    "summary": item.get("title", ""),
                    "systemRecommendation": item.get("risk", "Return unless evidence complete."),
                    "risk": item.get("risk", "Growth policy"),
                    "roleNote": "行銷經理 can decide after reviewing evidence.",
                    "evidence": [
                        {"id": f"ev-{item['id']}-{n}", "label": label, "type": "growth", "state": "ready"}
                        for n, label in enumerate(item.get("evidence", []) or [])
                    ],
                }
            )
        return out

    def _growth_decisions(self) -> list[dict[str, Any]]:
        if self._growth is None:
            return []
        out: list[dict[str, Any]] = []
        for item in self._growth.list_decisions():
            model, snapshot = _growth_decision_provenance(item)
            actor = item.get("decidedBy")
            approval_id = item.get("approvalId")
            verdict = str(item.get("verdict", ""))
            final = (
                "Approved"
                if verdict in {"核准", "approved", "Approved"}
                else "Rejected"
                if verdict in {"駁回", "rejected", "Rejected"}
                else "Returned"
            )
            out.append(
                {
                    "id": item["id"],
                    "module": item.get("module", "Growth"),
                    "item": f"{item.get('ref', '')} {item.get('title', '')}".strip(),
                    "systemRecommendation": item.get("recommendation", "—"),
                    "finalDecision": final,
                    "reason": item.get("reason", ""),
                    "actor": actor if isinstance(actor, str) and actor.strip() else None,
                    "decidedAt": item.get("occurredAt", ""),
                    "model": model,
                    "datasetSnapshot": snapshot,
                    "approvalId": approval_id if isinstance(approval_id, str) and approval_id.strip() else None,
                }
            )
        return out

    def _refresh_canonical(self) -> None:
        dependencies = {
            "sitescore_decision_repository": self._sitescore_decision_repository,
            "avm_repository": self._avm_repository,
            "netplan_repository": self._netplan_repository,
            "priceops_repository": self._priceops_repository,
            "tenant_id": self._tenant_id,
        }
        missing = [name for name, value in dependencies.items() if not value]
        if missing:
            raise GovernancePolicyError(
                "canonical governance dependencies are unavailable: "
                + ", ".join(missing)
            )

        local_approvals = [
            row for row in self._state["approvals"] if not row.get("_canonical")
        ]
        local_decisions = [
            row for row in self._state["decisions"] if not row.get("_canonical")
        ]
        approvals: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        audit_rows: list[dict[str, Any]] = []

        for decision in self._sitescore_decision_repository.list_decisions():
            row = decision.to_dict()
            approval_id = getattr(decision, "approval_id", None)
            signature = (self._sitescore_approval_repository.get(approval_id)
                         if self._sitescore_approval_repository is not None and approval_id else None)
            if signature is not None and signature.decision_id != decision.decision_id:
                raise GovernancePolicyError("canonical approval does not belong to this decision")
            network_action = getattr(decision, "network_action", None)
            approval = {
                "id": signature.approval_id if signature is not None else None,
                "module": "SiteScore",
                "title": decision.candidate_site_id,
                "status": signature.approval_status if signature is not None else "unavailable",
                "decisionId": decision.decision_id,
                "networkAction": network_action,
                "networkEnvelopeStatus": {"GO": "approved", "WAIT": "on_hold", "RETURN": "need_data", "REJECT": "rejected"}.get(network_action),
                "entityRef": decision.candidate_site_id,
                "systemRecommendation": decision.recommendation.value,
                "modelVersion": decision.model_version,
                "policyVersion": decision.policy_version,
                "submittedAt": decision.created_at.isoformat(),
                "_canonical": True,
            }
            if signature is not None:
                approvals.append(approval)
            if network_action is not None and decision.history:
                decisions.append(
                    {
                        "id": decision.decision_id,
                        "module": "SiteScore",
                        "item": decision.candidate_site_id,
                        "systemRecommendation": decision.recommendation.value,
                        "finalDecision": {"GO": "Approved", "WAIT": "On Hold", "RETURN": "Need Data", "REJECT": "Rejected"}[network_action],
                        "canonicalDecisionStatus": decision.status.value,
                        "networkAction": network_action,
                        "conditions": getattr(decision, "conditions", None),
                        "requiredData": list(getattr(decision, "required_data", ()) or ()),
                        "reason": (
                            decision.history[-1].reason
                            if decision.history
                            else ""
                        ),
                        "actor": (
                            decision.history[-1].actor
                            if decision.history
                            else decision.created_by
                        ),
                        "decidedAt": (
                            decision.history[-1].at.isoformat()
                            if decision.history
                            else decision.created_at.isoformat()
                        ),
                        "model": decision.model_version,
                        "datasetSnapshot": None,
                        "approvalId": signature.approval_id if signature is not None else None,
                        "_canonical": True,
                    }
                )
            for transition in row["history"]:
                audit_rows.append(
                    {
                        "id": (
                            f"{decision.decision_id}:"
                            f"{transition['at']}:{transition['action']}"
                        ),
                        "module": "SiteScore",
                        "action": transition["action"],
                        "actor": transition["actor"],
                        "occurredAt": transition["at"],
                        "entityRef": decision.decision_id,
                        "reason": transition["reason"],
                        "networkAction": transition.get("network_action"),
                        "conditions": transition.get("conditions"),
                        "requiredData": transition.get("required_data"),
                        "approvalId": transition.get("approval_id"),
                        "_canonical": True,
                    }
                )

        for case in self._avm_repository.list_cases():
            report = self._avm_repository.latest_report(case.case_id)
            if report is None:
                continue
            approval = report.finance_approval
            approvals.append(
                {
                    "id": report.report_id,
                    "module": "AVM",
                    "title": case.store_id,
                    "status": "approved" if approval is not None else "pending",
                    "entityRef": case.case_id,
                    "systemRecommendation": report.fair_price.to_dict(),
                    "modelVersion": report.model_version,
                    "featureVersion": report.feature_version,
                    "submittedAt": report.valued_at.isoformat(),
                    "_canonical": True,
                }
            )
            if approval is not None:
                decisions.append(
                    {
                        "id": approval.decision_id,
                        "module": "AVM",
                        "item": case.store_id,
                        "systemRecommendation": report.fair_price.to_dict(),
                        "finalDecision": "APPROVED",
                        "reason": approval.decision_reason,
                        "actor": approval.actor_id,
                        "decidedAt": approval.approved_at.isoformat(),
                        "model": report.model_version,
                        "datasetSnapshot": list(
                            case.valuation_input.source_snapshot_ids
                        ),
                        "approvalId": report.report_id,
                        "_canonical": True,
                    }
                )

        for scenario in self._netplan_repository.list_scenarios():
            if scenario.tenant_id != self._tenant_id:
                continue
            scenario_approvals = self._netplan_repository.list_approvals(
                scenario.scenario_id
            )
            approvals.append(
                {
                    "id": scenario.scenario_id,
                    "module": "NetPlan",
                    "title": scenario.scenario_name,
                    "status": (
                        "pending"
                        if scenario.status.value == "pending_approval"
                        else scenario.status.value
                    ),
                    "entityRef": scenario.scenario_id,
                    "modelVersion": scenario.model_version,
                    "featureVersion": scenario.feature_version,
                    "solverVersion": scenario.solver_version,
                    "submittedAt": scenario.created_at.isoformat(),
                    "_canonical": True,
                }
            )
            for approval in scenario_approvals:
                decisions.append(
                    {
                        "id": approval.approval_id,
                        "module": "NetPlan",
                        "item": scenario.scenario_name,
                        "systemRecommendation": scenario.status.value,
                        "finalDecision": approval.decision.upper(),
                        "reason": approval.reason,
                        "actor": approval.actor_id,
                        "decidedAt": approval.decided_at.isoformat(),
                        "model": scenario.model_version,
                        "datasetSnapshot": None,
                        "approvalId": scenario.scenario_id,
                        "_canonical": True,
                    }
                )

        plans = [
            plan
            for plan in self._priceops_repository.list_plans()
            if plan.tenant_id == self._tenant_id
        ]
        for plan in plans:
            plan_approvals = self._priceops_repository.list_approvals(plan.plan_id)
            # Current-round state takes precedence over retained prior decisions,
            # matching PriceOpsService.get_plan_comparison's approval projection.
            plan_status = plan.status.value
            if plan_status == "pending_approval":
                approval_status = "pending"
            elif plan_status in {"candidate", "simulated", "optimized"}:
                approval_status = "not_submitted"
            elif plan_approvals:
                approval_status = plan_approvals[-1].decision
            elif plan_status in {
                "approved_for_pilot",
                "active",
                "observing",
                "evaluated",
                "continue",
                "adjust",
                "rollback",
            }:
                approval_status = "approved"
            else:
                approval_status = "not_submitted"
            approvals.append(
                {
                    "id": plan.plan_id,
                    "module": "PriceOps",
                    "title": plan.plan_id,
                    "status": approval_status,
                    "entityRef": plan.plan_id,
                    "submittedAt": plan.created_at.isoformat(),
                    "_canonical": True,
                }
            )
            for approval in plan_approvals:
                decisions.append(
                    {
                        "id": approval.decision_id,
                        "module": "PriceOps",
                        "item": plan.plan_id,
                        "systemRecommendation": plan.status.value,
                        "finalDecision": approval.decision.upper(),
                        "reason": approval.decision_reason,
                        "actor": approval.actor_id,
                        "decidedAt": approval.approved_at.isoformat(),
                        "model": None,
                        "datasetSnapshot": plan.plan_id,
                        "approvalId": plan.plan_id,
                        "_canonical": True,
                    }
                )

        self._state["approvals"] = local_approvals + approvals
        self._state["decisions"] = local_decisions + decisions
        self._state["auditRows"] = [
            row for row in self._state["auditRows"] if not row.get("_canonical")
        ] + audit_rows
        self._state["statusBoard"] = [
            {
                "name": "SiteScore decisions",
                "status": "live",
                "count": len(
                    self._sitescore_decision_repository.list_decisions()
                ),
            },
            {
                "name": "AVM cases",
                "status": "live",
                "count": len(self._avm_repository.list_cases()),
            },
            {
                "name": "NetPlan scenarios",
                "status": "live",
                "count": len(
                    [
                        scenario
                        for scenario in self._netplan_repository.list_scenarios()
                        if scenario.tenant_id == self._tenant_id
                    ]
                ),
            },
            {
                "name": "PriceOps plans",
                "status": "live",
                "count": len(plans),
            },
        ]

    # ------------------------------------------------------------------
    # Write path — decisions
    # ------------------------------------------------------------------

    def decide(
        self,
        *,
        approval_id: str,
        action: str,
        reason: str = "",
        role: str = "營運主管",
        actor_name: str | None = None,
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        replay_only: bool = False,
    ) -> dict[str, Any]:
        """Approve / return / reject an approval, enforcing policy server-side.

        Policy (canonical package-6 rule): return and reject require a reason of
        at least ``_MIN_REASON_LEN`` non-whitespace characters.  The check runs
        here — never client-only — so an API caller cannot bypass it.
        """
        normalized = action.strip().lower()
        if normalized not in DECISION_ACTIONS:
            raise GovernancePolicyError(
                f"decision action must be one of {', '.join(DECISION_ACTIONS)}; got {action!r}"
            )

        trimmed_reason = (reason or "").strip()
        if normalized in _REASON_REQUIRED and len(trimmed_reason) < _MIN_REASON_LEN:
            raise GovernancePolicyError(
                "退回或駁回理由需至少 10 個字 (return/reject requires a reason of at "
                "least 10 characters)"
            )

        approval = self._find_local_approval(approval_id)
        growth_owned = self._growth is not None and self._growth_owns(approval_id)
        if approval is None and not growth_owned:
            raise GovernanceNotFound(f"approval {approval_id} not found")
        if approval is not None and self._require_canonical and approval.get("_canonical"):
            raise GovernanceConflict(
                f"approval {approval_id} is owned by {approval.get('module', 'canonical domain')}; use its canonical decision endpoint"
            )
        actor = actor_name or (role if self._seed_fixtures else "")
        binding_ref = (approval or {}).get("entityRef", approval_id)
        if growth_owned:
            binding_ref = next(row["ref"] for row in self._growth.list_approvals() if row["id"] == approval_id)
            try:
                self._growth.get_action(binding_ref)
            except GrowthNotFound as exc:
                raise GovernanceNotFound(str(exc)) from exc
        replay_key, request_sha, cached = self._command_replay(
            operation="decide", payload={"approvalId": approval_id, "entityRef": binding_ref, "action": normalized, "reason": trimmed_reason},
            actor=actor, role=role, tenant_id=tenant_id, idempotency_key=idempotency_key,
        )
        if cached is not None:
            if growth_owned:
                # Reconcile a prior parent save whose linked Growth save failed.
                # Its bound command key prevents duplicate child decisions.
                self._decide_growth(approval_id=approval_id, normalized=normalized,
                    reason=trimmed_reason, actor_name=actor, role=role, tenant_id=tenant_id,
                    idempotency_key=idempotency_key, correlation_id=correlation_id or "")
            return cached
        if replay_only:
            # A scoped read admitted only a previously bound receipt. If it
            # disappeared before this locked command reload, never create a
            # fresh decision or audit from that historical exception.
            raise GovernanceNotFound("bound decision replay unavailable")

        growth_result: dict[str, Any] | None = None
        # Growth approvals are owned by GrowthService — delegate so the linked
        # Growth Action advances too.  Return maps to a Growth rejection (the
        # action returns to DRAFT for revision).
        if self._growth is not None and self._growth_owns(approval_id):
            growth_result = self._decide_growth(
                approval_id=approval_id,
                normalized=normalized,
                reason=trimmed_reason,
                actor_name=actor,
                role=role,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id or "",
            )

        approval = self._find_local_approval(approval_id)
        if approval is not None:
            if self._require_canonical and approval.get("_canonical"):
                raise GovernanceConflict(
                    f"approval {approval_id} is owned by "
                    f"{approval.get('module', 'canonical domain')}; "
                    "use its canonical decision endpoint"
                )
            if approval["status"] != "pending":
                raise GovernanceConflict(
                    f"approval {approval_id} already decided: {approval['status']}"
                )
            approval["status"] = _APPROVAL_STATUS[normalized]
            approval["reason"] = trimmed_reason
        elif self._growth is None or not self._growth_owns(approval_id):
            raise GovernanceNotFound(f"approval {approval_id} not found")

        log_approval = approval
        if growth_owned:
            raw = next(row for row in self._growth.list_approvals() if row["id"] == approval_id)
            child_decision = (growth_result or {}).get("decision", {})
            model, snapshot = _growth_decision_provenance(child_decision)
            log_approval = {**raw, "module": "Growth", "entityRef": raw["ref"],
                "systemRecommendation": raw.get("risk", ""),
                "modelVersion": model,
                "datasetSnapshot": snapshot}
        decision = self._append_decision(
            approval=log_approval,
            approval_id=approval_id,
            action=normalized,
            reason=trimmed_reason,
            actor=actor,
        )
        self._append_audit(
            category="approval",
            actor=actor,
            action={"approve": "決策核准", "return": "決策退回", "reject": "決策駁回"}[normalized],
            module=(log_approval or {}).get("module", "Govern"),
            entity_ref=(log_approval or {}).get("entityRef", approval_id),
            summary=(
                f"核准中心審查決策：{(approval or {}).get('title', approval_id)}，"
                f"狀態變更為 {_FINAL_DECISION_LABEL[normalized]}。"
            ),
            reason=trimmed_reason,
            correlation_id=correlation_id or f"corr-{approval_id}",
        )

        result = {
            "approvalId": approval_id,
            "action": normalized,
            "finalDecision": _FINAL_DECISION_LABEL[normalized],
            "status": _APPROVAL_STATUS[normalized],
            "reason": trimmed_reason,
            "decision": decision,
            "correlation_id": correlation_id,
        }
        self._save_command_receipt(replay_key, request_sha, result)
        return result

    def has_visible_growth_decision_receipt(
        self, *, approval_id: str, action: str, reason: str, role: str,
        actor_name: str, tenant_id: str, idempotency_key: str | None,
    ) -> bool:
        """Pure read of an exact receipt after current parent scope filtering.

        The HTTP route only calls this on its explicit read_service_resolver,
        whose Growth actions/approvals/decisions were projected from the
        principal's current canonical plan/store scope. A receipt alone never
        makes an unscoped or absent action visible. No cache/audit is written.
        """
        if not self._require_canonical or self._growth is None or not idempotency_key or not idempotency_key.strip():
            return False
        approvals = [row for row in self._growth.list_approvals() if row.get("id") == approval_id]
        if len(approvals) != 1:
            return False
        approval = approvals[0]
        normalized = action.strip().lower()
        if normalized not in DECISION_ACTIONS:
            return False
        expected_status = "approved" if normalized == "approve" else "rejected"
        action_id = approval.get("ref")
        if not isinstance(action_id, str) or not action_id:
            return False
        try:
            parent = self._growth.get_action(action_id)
        except GrowthNotFound:
            return False
        if parent.get("id") != action_id:
            return False
        children = [row for row in self._growth.list_decisions()
                    if row.get("ref") == action_id and row.get("approvalId") == approval_id
                    and row.get("decidedBy") == actor_name]
        if len(children) != 1:
            return False
        _, _, cached = self._command_replay(
            operation="decide", payload={"approvalId": approval_id, "entityRef": action_id,
                "action": normalized, "reason": (reason or "").strip()},
            actor=actor_name, role=role, tenant_id=tenant_id, idempotency_key=idempotency_key,
        )
        if cached is None or cached.get("approvalId") != approval_id or cached.get("action") != normalized:
            return False
        if approval.get("status") != expected_status or cached.get("status") != _APPROVAL_STATUS[normalized]:
            return False
        expected_verdicts = {"核准", "approved", "Approved"} if expected_status == "approved" else {"駁回", "rejected", "Rejected"}
        verdict = children[0].get("verdict")
        if not isinstance(verdict, str) or verdict not in expected_verdicts:
            return False
        decision = cached.get("decision")
        if not isinstance(decision, dict) or decision.get("module") != "Growth" or decision.get("actor") != actor_name:
            return False
        if decision.get("approvalId") != approval_id or not isinstance(decision.get("item"), str):
            return False
        if decision["item"].partition(" ")[0] != action_id:
            return False
        owned = [row for row in self._state["decisions"] if row.get("id") == decision.get("id")]
        return len(owned) == 1 and owned[0] == decision

    def _growth_owns(self, approval_id: str) -> bool:
        if self._growth is None:
            return False
        return any(item.get("id") == approval_id for item in self._growth.list_approvals())

    def _decide_growth(
        self,
        *,
        approval_id: str,
        normalized: str,
        reason: str,
        actor_name: str,
        role: str,
        tenant_id: str | None,
        idempotency_key: str | None,
        correlation_id: str,
    ) -> dict[str, Any]:
        # GrowthService only understands approved / rejected; treat "return" as
        # a rejection that sends the action back to DRAFT for revision.
        decision = "approved" if normalized == "approve" else "rejected"
        try:
            return self._growth.resolve_approval(
                approval_id=approval_id,
                decision=decision,
                reason=reason,
                actor_name=actor_name,
                actor_role_id=role,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
            )

        except GrowthNotFound as exc:
            raise GovernanceNotFound(str(exc)) from exc
        except GrowthConflict as exc:
            raise GovernanceConflict(str(exc)) from exc
        except GrowthPolicyError as exc:
            raise GovernancePolicyError(str(exc)) from exc

    def _find_local_approval(self, approval_id: str) -> dict[str, Any] | None:
        for row in self._state["approvals"]:
            if row["id"] == approval_id:
                return row
        return None

    def _append_decision(
        self,
        *,
        approval: dict[str, Any] | None,
        approval_id: str,
        action: str,
        reason: str,
        actor: str,
    ) -> dict[str, Any]:
        ordinal = self._state.get("nextDecisionOrdinal", 8900)
        module = (approval or {}).get("module", "Govern")
        entity = (approval or {}).get("entityRef", approval_id)
        title = (approval or {}).get("title", approval_id)
        entry = {
            "id": f"dec-{ordinal}",
            "module": module,
            "item": f"{entity} {title}".strip(),
            "systemRecommendation": (approval or {}).get("systemRecommendation", "—"),
            "finalDecision": _FINAL_DECISION_LABEL[action],
            "reason": reason,
            "actor": actor,
            "decidedAt": _now_iso_minute(),
            "model": (
                (approval or {}).get("modelVersion")
                if self._require_canonical
                else _module_model(module)
            ),
            "datasetSnapshot": (
                (approval or {}).get("datasetSnapshot")
                if self._require_canonical
                else _module_dataset(module)
            ),
            "approvalId": approval_id,
        }
        self._state["decisions"].insert(0, entry)
        self._state["nextDecisionOrdinal"] = ordinal + 1
        return entry

    # ------------------------------------------------------------------
    # Write path — evidence package export
    # ------------------------------------------------------------------

    def _export_canonical_evidence_package(
        self,
        *,
        date_from: str,
        date_to: str,
        modules: list[str],
        contents: list[str],
        fmt: str,
        role: str,
        retention_policy: str | None,
        tenant_id: str | None,
        idempotency_key: str | None,
        correlation_id: str | None,
        principal: Any | None,
        decision_id: str | None,
        expected_decision_version: int | None,
        reason: str | None,
        program_label: str | None,
        expected_document_sha256: str | None,
        extra_fields: tuple[str, ...],
    ) -> dict[str, Any]:
        """Delegate canonical SiteScore evidence export to the single governed retention service."""
        from modules.opsboard.audit.application.evidence_general_admission import (
            SUPPORTED_CLASSIFICATION,
            GeneralDecisionEvidenceSelection,
        )
        from modules.opsboard.audit.application.evidence_projection import EvidencePolicyScope
        from modules.opsboard.audit.application.sitescore_evidence import (
            SiteScoreEvidenceDenied,
            SiteScoreEvidenceSelector,
            SiteScoreEvidenceUnavailable,
        )
        from shared.api.idempotency import IdempotencyConflictError
        from shared.audit.integrity import AuditIntegrityError
        from shared.audit.persistence import EvidenceIntegrityError, resolve_retention_policy
        from shared.auth import Action, Principal, rbac_allows

        # 1. Governed export provider must be wired.
        if self._canonical_evidence_export_provider is None:
            raise GovernanceExportUnavailable("CANONICAL_EVIDENCE_EXPORT_REQUIRED")

        # 2. Only exact SiteScore scope with explicit source selector is admitted.
        selected_modules = [m.strip() for m in modules if isinstance(m, str) and m.strip()]
        if decision_id is None and expected_decision_version is None:
            if selected_modules != ["SiteScore"]:
                raise GovernanceExportUnavailable("CANONICAL_EVIDENCE_EXPORT_REQUIRED")
            raise GovernanceExportUnavailable(
                "CANONICAL_EVIDENCE_EXPORT_REQUIRED:source_selector_required"
            )
        if selected_modules != ["SiteScore"]:
            raise GovernanceExportUnavailable(
                "CANONICAL_EVIDENCE_EXPORT_REQUIRED:unsupported_module_scope"
            )

        # 3. Verify authenticated principal, tenant binding, RBAC, and clearance
        # BEFORE looking up any decision record (prevents existence oracle).
        if (
            not isinstance(principal, Principal)
            or not principal.authenticated
            or not isinstance(principal.subject_id, str)
            or not principal.subject_id.strip()
            or not isinstance(principal.tenant_id, str)
            or not principal.tenant_id.strip()
        ):
            raise GovernancePolicyError("AUTHENTICATED_ACTOR_REQUIRED")
        if (self._tenant_id and principal.tenant_id != self._tenant_id) or (
            tenant_id is not None and tenant_id != principal.tenant_id
        ):
            raise GovernancePolicyError("TENANT_SCOPE_DENIED")
        if (
            not rbac_allows(principal, "audit", Action.EXPORT)
            or not rbac_allows(principal, "operator_console", Action.VIEW)
            or not principal.scope.permits_module("operator_console")
            or not rbac_allows(principal, "sitescore", Action.VIEW)
            or not principal.scope.permits_classification(SUPPORTED_CLASSIFICATION)
        ):
            raise GovernanceAccessDenied("CANONICAL_EVIDENCE_SCOPE_DENIED")

        # 4. Validate request contract fields strictly without coercion or fallback.
        if extra_fields:
            raise GovernancePolicyError(
                "unexpected fields are not permitted in canonical evidence export: "
                + ", ".join(sorted(extra_fields))
            )
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise GovernancePolicyError("Idempotency-Key required")
        if not isinstance(correlation_id, str) or not correlation_id.strip():
            raise GovernancePolicyError("correlation_id required")
        if not isinstance(decision_id, str) or not decision_id.strip():
            raise GovernancePolicyError("decisionId must be a non-empty string")
        if type(expected_decision_version) is not int or expected_decision_version < 1:
            raise GovernancePolicyError("expectedDecisionVersion must be a positive integer")
        if not contents:
            raise GovernancePolicyError(
                "contents must select at least one supported section (decision_log, audit)"
            )
        mapped_sections: list[str] = []
        for item in contents:
            if not isinstance(item, str):
                raise GovernanceExportUnavailable(
                    "CANONICAL_EVIDENCE_EXPORT_REQUIRED:unsupported_contents"
                )
            mapped = _CANONICAL_SECTION_MAP.get(item.strip().lower())
            if mapped is None:
                raise GovernanceExportUnavailable(
                    "CANONICAL_EVIDENCE_EXPORT_REQUIRED:unsupported_contents"
                )
            if mapped in mapped_sections:
                raise GovernancePolicyError("duplicate evidence sections")
            mapped_sections.append(mapped)

        normalized_fmt = fmt.strip().lower() if isinstance(fmt, str) else ""
        if normalized_fmt in ("pdf", "csv"):
            raise GovernanceExportUnavailable(
                "CANONICAL_EVIDENCE_INPUT_REQUIRED:unimplemented_artifact_format"
            )
        if normalized_fmt != "json":
            raise GovernancePolicyError(f"unsupported evidence format: {fmt!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise GovernancePolicyError("reason is required for canonical evidence export")

        canonical_retention = resolve_retention_policy("confidential", sensitive=False)
        if (
            retention_policy is not None
            and retention_policy.strip()
            and retention_policy.strip() != canonical_retention.retention_class
        ):
            raise GovernancePolicyError(
                "retentionPolicy cannot override governed canonical retention policy "
                f"({canonical_retention.retention_class})"
            )

        period_start, period_end = _parse_canonical_window(date_from, date_to)
        try:
            selector = SiteScoreEvidenceSelector(
                decision_id.strip(),
                expected_decision_version,
                tuple(mapped_sections),
            )
            scope = EvidencePolicyScope(
                "json",
                "authenticated-response",
                period_start,
                period_end,
            )
            selection = GeneralDecisionEvidenceSelection(
                selector,
                reason.strip(),
                scope,
                program_label=program_label,
            )
        except ValueError as exc:
            raise GovernancePolicyError(str(exc)) from exc

        # 5. Resolve same-engine retained export owner.
        try:
            retained_service = self._resolve_canonical_evidence_export()
        except SiteScoreEvidenceUnavailable as exc:
            raise GovernanceExportUnavailable(str(exc)) from exc

        # 6. Execute export, readback, event correlation check, and response
        # assembly inside one transaction so any post-write failure rolls back
        # every durable write and receipt atomically.
        with retained_service.engine.transaction():
            try:
                retained = retained_service.export(
                    principal,
                    selection,
                    idempotency_key=idempotency_key.strip(),
                    correlation_id=correlation_id.strip(),
                    expected_document_sha256=expected_document_sha256,
                )
            except IdempotencyConflictError as exc:
                raise GovernanceConflict("IDEMPOTENCY_CONFLICT") from exc
            except SiteScoreEvidenceDenied as exc:
                if str(exc) == "CANONICAL_EVIDENCE_PERIOD_DENIED":
                    raise GovernancePolicyError(str(exc)) from exc
                raise GovernanceNotFound("retained evidence source not available") from exc
            except SiteScoreEvidenceUnavailable as exc:
                raise GovernanceExportUnavailable(str(exc)) from exc
            except ValueError as exc:
                raise GovernancePolicyError(str(exc)) from exc

            try:
                record = retained_service.delivery.evidence_store.get(retained["export_id"])
                if record is None or record.export_id != retained["export_id"]:
                    raise GovernanceExportUnavailable(
                        "CANONICAL_EVIDENCE_INPUT_REQUIRED:retained_record_unavailable"
                    )
                event = retained_service.delivery.audit_log.get_event(
                    record.audit_event_id,
                    tenant_id=principal.tenant_id,
                )
            except (EvidenceIntegrityError, AuditIntegrityError) as exc:
                raise GovernanceExportUnavailable(
                    "CANONICAL_EVIDENCE_INPUT_REQUIRED:retained_integrity_unavailable"
                ) from exc
            if not retained_export_audit_matches(
                record,
                event,
                tenant_id=principal.tenant_id,
                subject_id=principal.subject_id,
            ):
                raise GovernanceExportUnavailable(
                    "CANONICAL_EVIDENCE_INPUT_REQUIRED:retained_audit_event_unavailable"
                )
            result = {
                "package": _canonical_export_package_record(
                    record, event, retained, role=role
                ),
                "export": dict(retained),
                "correlation_id": record.correlation_id,
            }
            if retained["replayed"]:
                result["idempotentReplay"] = True
        return result

    def export_evidence_package(
        self,
        *,
        date_from: str,
        date_to: str,
        modules: list[str],
        contents: list[str],
        fmt: str = "PDF",
        role: str = "營運主管",
        actor_name: str | None = None,
        retention_policy: str | None = None,
        tenant_id: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        principal: Any | None = None,
        decision_id: str | None = None,
        expected_decision_version: int | None = None,
        reason: str | None = None,
        program_label: str | None = None,
        expected_document_sha256: str | None = None,
        extra_fields: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Produce an Evidence Package export record.

        Records — per task acceptance — scope (modules + contents), range
        (date_from/date_to), format, actor, correlation id and retention policy.
        Appends an Audit Trail event and a history entry.
        """
        if self._require_canonical or not self._seed_fixtures:
            return self._export_canonical_evidence_package(
                date_from=date_from,
                date_to=date_to,
                modules=modules,
                contents=contents,
                fmt=fmt,
                role=role,
                retention_policy=retention_policy,
                tenant_id=tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                principal=principal,
                decision_id=decision_id,
                expected_decision_version=expected_decision_version,
                reason=reason,
                program_label=program_label,
                expected_document_sha256=expected_document_sha256,
                extra_fields=extra_fields,
            )
        actor = actor_name or role
        replay_key, request_sha, cached = self._command_replay(
            operation="export_evidence_package", payload={"dateFrom": date_from, "dateTo": date_to,
                "modules": modules, "contents": contents, "format": fmt, "retentionPolicy": retention_policy},
            actor=actor, role=role, tenant_id=tenant_id, idempotency_key=idempotency_key,
        )
        if cached is not None:
            return cached

        selected_modules = [m for m in modules if m] or ["全模組"]
        selected_contents = [c for c in contents if c] or ["Audit Trail", "Decision Log"]
        retention = retention_policy or "7 天簽章 URL，actor 欄位遮罩"
        actor = actor_name or role

        ordinal = self._state.get("nextEvidenceOrdinal", 3)
        file_ext = "zip" if fmt.upper().startswith("CSV") else "pdf"
        package_id = f"EVD-2026-0705-{ordinal:02d}"
        file_name = f"{package_id}.{file_ext}"
        scope_range = f"{date_from} – {date_to}"
        correlation = correlation_id or f"corr-exp-{ordinal:02d}"

        record = {
            "id": package_id,
            "file": file_name,
            "size": "4.2 MB",
            "range": scope_range,
            "scope": {
                "dateFrom": date_from,
                "dateTo": date_to,
                "modules": selected_modules,
                "contents": selected_contents,
            },
            "format": fmt,
            "actor": actor,
            "role": role,
            "correlationId": correlation,
            "retentionPolicy": retention,
            "generatedAt": _now_iso_minute(),
        }

        history_entry = {
            "id": package_id,
            "range": scope_range,
            "mod": "＋".join(selected_modules),
            "fmt": fmt,
            "t": record["generatedAt"],
            "by": actor,
        }
        self._state["evidencePackages"].insert(0, history_entry)
        self._state["nextEvidenceOrdinal"] = ordinal + 1

        self._append_audit(
            category="export",
            actor=actor,
            action="Export Evidence Package",
            module="Govern",
            entity_ref=package_id,
            summary=(
                f"匯出 Evidence Package：範圍 {scope_range} · 模組 "
                f"{'＋'.join(selected_modules)} · 格式 {fmt} · 內容 "
                f"{'／'.join(selected_contents)} · 保留策略 {retention}"
            ),
            reason=None,
            correlation_id=correlation,
        )

        result = {"package": record, "correlation_id": correlation}
        self._save_command_receipt(replay_key, request_sha, result)
        return result

    # ------------------------------------------------------------------
    # Audit helper
    # ------------------------------------------------------------------

    def _append_audit(
        self,
        *,
        category: str,
        actor: str,
        action: str,
        module: str,
        entity_ref: str,
        summary: str,
        reason: str | None,
        correlation_id: str,
    ) -> dict[str, Any]:
        ordinal = self._state.get("nextAuditOrdinal", 7200)
        row = {
            "id": f"aud-{ordinal}",
            "category": category,
            "timestamp": _now_iso_minute(),
            "actor": actor,
            "action": action,
            "module": module,
            "entityRef": entity_ref,
            "summary": summary,
            "correlationId": correlation_id,
        }
        if reason:
            row["reason"] = reason
        self._state["auditRows"].insert(0, row)
        self._state["nextAuditOrdinal"] = ordinal + 1
        return row


def _module_model(module: str) -> str:
    return {
        "Network": "sitescore-v4.8",
        "Growth": "PriceOps-v0.9",
        "Store Ops": "ops-risk-v2.2",
    }.get(module, "—")


def _module_dataset(module: str) -> str:
    return {
        "Network": "network-2026-W27",
        "Growth": "growth-2026-W27",
        "Store Ops": "ops-2026-W27",
    }.get(module, "—")


def _seed_state() -> dict[str, Any]:
    """Deterministic package-6 Govern seed.

    Includes Store Ops, Growth and Network pending approvals and Store/Growth/
    Network resolved decisions so the four navigation surfaces stay populated
    and consistent across reloads even before any live write.
    """
    approvals = [
        {
            "id": "ap-store-1042",
            "module": "Store Ops",
            "title": "Close escalated service issue",
            "requestor": "Store Ops Lead",
            "submittedAt": "2026-07-05 08:12",
            "status": "pending",
            "priority": "high",
            "owner": "營運主管",
            "sla": "42m",
            "entityRef": "ISS-1042",
            "summary": "Manager requests closure after staff resolution and customer callback.",
            "systemRecommendation": "Approve with customer follow-up audit retained.",
            "risk": "Customer-facing escalation",
            "roleNote": "營運主管 can decide after reviewing evidence package.",
            "evidence": [
                {"id": "ev-issue", "label": "Issue timeline", "type": "issue", "state": "ready"},
                {"id": "ev-call", "label": "Customer callback", "type": "note", "state": "ready"},
                {"id": "ev-photo", "label": "Counter photo", "type": "camera", "state": "ready"},
            ],
        },
        {
            "id": "ap-growth-2207",
            "module": "Growth",
            "title": "Schedule promo campaign",
            "requestor": "Growth Manager",
            "submittedAt": "2026-07-05 07:48",
            "status": "pending",
            "priority": "medium",
            "owner": "行銷經理",
            "sla": "2h 10m",
            "entityRef": "CMP-2207",
            "summary": "Campaign needs final governance approval before audience export.",
            "systemRecommendation": "Return unless audience mask proof is attached.",
            "risk": "Export and consent policy",
            "roleNote": "Return requires a reason for downstream Growth revision.",
            "evidence": [
                {"id": "ev-draft", "label": "Campaign draft", "type": "growth", "state": "ready"},
                {"id": "ev-mask", "label": "Masking proof", "type": "export", "state": "missing"},
            ],
        },
        {
            "id": "ap-network-3319",
            "module": "Network",
            "title": "Approve SiteScore override",
            "requestor": "Expansion Manager",
            "submittedAt": "2026-07-05 06:35",
            "status": "pending",
            "priority": "critical",
            "owner": "展店經理",
            "sla": "18m",
            "entityRef": "SITE-3319",
            "summary": "Team requests WAIT to GO override for a high-traffic corner candidate.",
            "systemRecommendation": "Reject override due to competitor density and lease risk.",
            "risk": "Model override",
            "roleNote": "展店經理 decision must include model and dataset snapshot context.",
            "evidence": [
                {"id": "ev-score", "label": "SiteScore v4.8", "type": "model", "state": "ready"},
                {"id": "ev-snapshot", "label": "Dataset 2026-W27", "type": "dataset", "state": "ready"},
                {"id": "ev-comp", "label": "Competitor scan", "type": "network", "state": "ready"},
            ],
        },
        {
            "id": "ap-govern-0903",
            "module": "Govern",
            "title": "Evidence package export",
            "requestor": "PM／稽核",
            "submittedAt": "2026-07-05 05:22",
            "status": "pending",
            "priority": "high",
            "owner": "PM／稽核",
            "sla": "1h 05m",
            "entityRef": "EXP-0903",
            "summary": "Auditor requests signed export for an external review packet.",
            "systemRecommendation": "Approve with seven-day retention and masked actor fields.",
            "risk": "Retention and signed URL policy",
            "roleNote": "PM／稽核 can approve export after retention policy review.",
            "evidence": [
                {"id": "ev-policy", "label": "Retention policy", "type": "system", "state": "ready"},
                {"id": "ev-mask-2", "label": "Actor masking", "type": "export", "state": "ready"},
                {"id": "ev-audit", "label": "Audit bundle", "type": "audit", "state": "ready"},
            ],
        },
    ]

    decisions = [
        {
            "id": "dec-8841",
            "module": "Store Ops",
            "item": "ISS-0994 resolution close",
            "systemRecommendation": "Approve",
            "finalDecision": "Approved",
            "reason": "Evidence package matched closure policy.",
            "actor": "營運主管",
            "decidedAt": "2026-07-05 04:51",
            "model": "ops-risk-v2.2",
            "datasetSnapshot": "ops-2026-W27",
            "approvalId": "ap-store-0994",
        },
        {
            "id": "dec-8840",
            "module": "Growth",
            "item": "CMP-2198 audience export",
            "systemRecommendation": "Return",
            "finalDecision": "Returned",
            "reason": "Audience masking proof was incomplete.",
            "actor": "PM／稽核",
            "decidedAt": "2026-07-04 19:18",
            "model": "campaign-guard-v1.9",
            "datasetSnapshot": "growth-2026-W27",
            "approvalId": "ap-growth-2198",
        },
        {
            "id": "dec-8839",
            "module": "Network",
            "item": "SITE-3308 WAIT override",
            "systemRecommendation": "Reject",
            "finalDecision": "Rejected",
            "reason": "Lease sensitivity exceeded override threshold.",
            "actor": "展店經理",
            "decidedAt": "2026-07-04 17:44",
            "model": "sitescore-v4.8",
            "datasetSnapshot": "network-2026-W27",
            "approvalId": "ap-network-3308",
        },
    ]

    audit_rows = [
        {
            "id": "aud-7101",
            "category": "approval",
            "timestamp": "2026-07-05 08:12",
            "actor": "Store Ops Lead",
            "action": "Approval requested",
            "module": "Store Ops",
            "entityRef": "ISS-1042",
            "summary": "Issue closure approval entered queue.",
            "correlationId": "corr-iss-1042",
        },
        {
            "id": "aud-7100",
            "category": "camera",
            "timestamp": "2026-07-05 08:08",
            "actor": "Camera service",
            "action": "Evidence attached",
            "module": "Store Ops",
            "entityRef": "ISS-1042",
            "summary": "Counter photo linked to closure packet.",
            "correlationId": "corr-iss-1042",
        },
        {
            "id": "aud-7099",
            "category": "growth",
            "timestamp": "2026-07-05 07:48",
            "actor": "Growth Manager",
            "action": "Campaign submitted",
            "module": "Growth",
            "entityRef": "CMP-2207",
            "summary": "Promo campaign submitted for governance review.",
            "correlationId": "corr-cmp-2207",
        },
        {
            "id": "aud-7098",
            "category": "network",
            "timestamp": "2026-07-05 06:35",
            "actor": "Expansion Manager",
            "action": "Override requested",
            "module": "Network",
            "entityRef": "SITE-3319",
            "summary": "SiteScore WAIT to GO override requested.",
            "correlationId": "corr-site-3319",
        },
        {
            "id": "aud-7097",
            "category": "export",
            "timestamp": "2026-07-05 05:22",
            "actor": "PM／稽核",
            "action": "Export approval requested",
            "module": "Govern",
            "entityRef": "EXP-0903",
            "summary": "Evidence Package export queued for approval.",
            "correlationId": "corr-exp-0903",
        },
        {
            "id": "aud-7096",
            "category": "system",
            "timestamp": "2026-07-05 05:10",
            "actor": "Policy engine",
            "action": "Retention rule evaluated",
            "module": "Govern",
            "entityRef": "EXP-0903",
            "summary": "Seven-day signed URL retention selected.",
            "correlationId": "corr-exp-0903",
        },
    ]

    status_board = {
        "dataQuality": [
            {"source": "Google Reviews Connector", "status": "正常", "good": True, "note": "15 分鐘前同步 · 覆蓋 12/12 門市"},
            {"source": "Camera Events", "status": "延遲", "good": False, "note": "事件延遲 12 分鐘 · 影響即時性"},
            {"source": "POS／支付交易", "status": "正常", "good": True, "note": "即時串流 · 缺漏 0.2%"},
            {"source": "591 物件源", "status": "正常", "good": True, "note": "每日 06:00 匯入 · 昨日新增 14 筆"},
            {"source": "IoT 心跳", "status": "注意", "good": False, "note": "1 台設備 >3h 未回報（ISS-1021）"},
        ],
        "models": [
            {"name": "SiteScore", "version": "v2.3", "status": "上線", "good": True, "note": "選址評分 · 每週再訓練 · 用於 Network"},
            {"name": "CS Intent", "version": "v1.8", "status": "上線", "good": True, "note": "客服意圖分類 · 準確率 91%"},
            {"name": "PriceOps", "version": "v0.9", "status": "Shadow", "good": False, "note": "動態定價 · 影子模式驗證中"},
            {"name": "Camera Event", "version": "v1.2", "status": "上線", "good": True, "note": "場域事件偵測 · 不含人臉"},
        ],
        "connectors": [
            {"name": "Google Business Profile", "status": "已連接", "good": True, "note": "評價／回覆 API"},
            {"name": "LINE 官方帳號", "status": "已連接", "good": True, "note": "客服＋推播"},
            {"name": "591 租屋網", "status": "已連接", "good": True, "note": "每日物件匯入"},
            {"name": "TapPay 金流閘道", "status": "已連接", "good": True, "note": "交易／退款 webhook"},
        ],
        "sla": [
            {"name": "核准處理 SLA", "status": "達成", "good": True, "note": "P95 42m · 目標 <2h"},
            {"name": "事件升級 SLA", "status": "達成", "good": True, "note": "橘/紅燈 30m 內升級"},
            {"name": "證據匯出 SLA", "status": "注意", "good": False, "note": "1 筆匯出等待簽章 >1h"},
        ],
        "users": [
            {"name": "營運主管", "status": "啟用", "good": True, "note": "全域監控、跨域指派與核准"},
            {"name": "PM／稽核", "status": "啟用", "good": True, "note": "模型、決策追蹤與稽核線索"},
            {"name": "行銷經理", "status": "啟用", "good": True, "note": "活動、分群、定價建議"},
            {"name": "展店經理", "status": "啟用", "good": True, "note": "HeatZone、候選點與 SiteScore"},
        ],
        "runbooks": [
            {"name": "災備演練 (Disaster Recovery)", "status": "正常", "good": True, "note": "Completed 2026-07-01 · 復原時間 18m"},
            {"name": "資料備份與還原 (Backup & Restore)", "status": "正常", "good": True, "note": "每日 03:00 自動備份 · 驗證成功"},
            {"name": "事件管理與升級 (Incident Management)", "status": "運作中", "good": True, "note": "SLA 升級規則已啟用 · 監控端點正常"},
            {"name": "系統觀測性 (Observability)", "status": "正常", "good": True, "note": "Prometheus/Grafana 指標正常 · 心跳正常"},
        ],
    }

    evidence_packages = [
        {"id": "EVD-2026-0701-01", "range": "2026-06-01 – 2026-06-30", "mod": "Store Ops＋Growth＋Network", "fmt": "PDF", "t": "2026-07-01 10:15", "by": "周明德"},
        {"id": "EVD-2026-0615-02", "range": "2026-05-01 – 2026-05-31", "mod": "Store Ops＋Network", "fmt": "CSV", "t": "2026-06-15 14:22", "by": "周明德"},
    ]

    return {
        "approvals": approvals,
        "decisions": decisions,
        "auditRows": audit_rows,
        "statusBoard": status_board,
        "evidencePackages": evidence_packages,
        "nextDecisionOrdinal": 8900,
        "nextAuditOrdinal": 7200,
        "nextEvidenceOrdinal": 3,
    }


def _empty_state() -> dict[str, Any]:
    return {
        "approvals": [],
        "decisions": [],
        "auditRows": [],
        "statusBoard": [],
        "evidencePackages": [],
        "nextDecisionOrdinal": 1,
        "nextAuditOrdinal": 1,
        "nextEvidenceOrdinal": 1,
        "idempotency": {},
    }
