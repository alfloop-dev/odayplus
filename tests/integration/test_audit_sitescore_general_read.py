"""Owned SQLite/LocalWORM current-read controls, not QA03 human acceptance."""
import builtins
import json
from dataclasses import replace

import pytest

from modules.opsboard.audit.application.evidence_general_read import GeneralSiteScoreRetainedReader
from modules.opsboard.audit.application.sitescore_evidence import (
    SiteScoreEvidenceDenied,
    SiteScoreEvidenceUnavailable,
)
from shared.auth import DataClassification, Role
from tests.integration.test_audit_retained_backlog_lifecycle import governance
from tests.integration.test_audit_sitescore_evidence_resolver import case as case
from tests.integration.test_audit_sitescore_general_retention import export, setup_general
from tests.integration.test_audit_sitescore_retained_transaction import all_rows


def delivered(case, tmp_path):
    parts = setup_general(case, tmp_path)
    result = export(parts)
    service, delivery, actor, _request, _sink = parts
    record = delivery.evidence_store.get(result["export_id"])
    job = delivery.queue.get_by_idempotency_key(delivery._key(record.export_id))
    receipt = delivery.deliver(job)
    return parts, record, receipt, GeneralSiteScoreRetainedReader(service)


def test_general_current_read_is_actual_safe_bytes_with_real_response_audit_and_no_Stage1_approval_owner(case, tmp_path, monkeypatch):
    parts, record, receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, sink = parts
    original_import = builtins.__import__
    def no_approval_lane(name, *args, **kwargs):
        if name == "modules.opsboard.audit.application.evidence_admission":
            raise AssertionError("General production read must not import Stage1 approval ports")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", no_approval_lane)
    before = [dict(row) for row in delivery.engine.query("SELECT * FROM durable_audit_events")]
    objects = sorted(sink._root.rglob("*.json"))
    content = reader.content(actor, record.export_id, correlation_id="owned-read-cid")
    assert json.loads(content) == record.bundle["document"]
    assert b"admission_records" not in content and b"governance_log" not in content
    assert b"offline-evidence-reader" not in content
    events = [delivery.audit_log._row_to_event(row) for row in delivery.engine.query("SELECT * FROM durable_audit_events")]
    response = [event for event in events if event.event_type == "audit.evidence_download.v1"]
    assert len(events) == len(before) + 1 and len(response) == 1
    assert response[0].actor == actor.subject_id and response[0].action == "export"
    assert response[0].correlation_id == "owned-read-cid"
    assert response[0].metadata["retained_snapshot_checksum"] == receipt["checksum"]
    assert response[0].metadata["reason"] == record.purpose
    assert sorted(sink._root.rglob("*.json")) == objects
    row = reader.history(actor)[0]
    assert row["external_acknowledged"] is True and row["download_ready"] is True
    assert "bundle" not in row and "governance_log" not in row


@pytest.mark.parametrize("change", ["subject", "tenant", "module", "candidate", "role", "clearance"])
def test_general_download_and_history_recheck_current_authority_without_new_audit_or_external_write(case, tmp_path, change):
    parts, record, _receipt, reader = delivered(case, tmp_path)
    service, _delivery, actor, _request, sink = parts
    if change == "subject":
        actor = replace(actor, subject_id="another-owned-reader")
    elif change == "tenant":
        actor = replace(actor, scope=replace(actor.scope, tenant_id="other-owned-tenant"))
    elif change == "module":
        actor = replace(actor, scope=replace(actor.scope, modules=frozenset({"sitescore"})))
    elif change == "candidate":
        actor = replace(actor, scope=replace(actor.scope, store_ids=frozenset({"not-this-candidate"})))
    elif change == "role":
        actor = replace(actor, roles=frozenset({Role.SITE_REVIEWER}))
    else:
        actor = replace(actor, scope=replace(actor.scope, clearance=DataClassification.INTERNAL))
    before = all_rows(service.engine)
    objects = sorted(sink._root.rglob("*.json"))
    with pytest.raises((SiteScoreEvidenceDenied, SiteScoreEvidenceUnavailable)):
        reader.content(actor, record.export_id, correlation_id="owned-denied-cid")
    # The history cannot reveal a foreign subject, object or revoked row.
    if change != "tenant":
        assert reader.history(actor) == []
    assert all_rows(service.engine) == before
    assert sorted(sink._root.rglob("*.json")) == objects


def test_pending_is_visible_but_never_a_ready_download_or_response_audit(case, tmp_path):
    parts = setup_general(case, tmp_path)
    result = export(parts)
    service, _delivery, actor, _request, _sink = parts
    reader = GeneralSiteScoreRetainedReader(service)
    row = reader.history(actor)[0]
    assert row["delivery_status"] == "pending" and row["external_acknowledged"] is False
    assert row["download_ready"] is False
    before = all_rows(service.engine)
    with pytest.raises(SiteScoreEvidenceUnavailable, match="retained_external_delivery_pending"):
        reader.content(actor, result["export_id"], correlation_id="owned-pending-cid")
    assert all_rows(service.engine) == before


@pytest.mark.parametrize("operation", ["hold", "purge"])
def test_current_governance_does_not_rewrite_original_ack_and_purge_refuses_download(case, tmp_path, operation):
    parts, original, receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    current = governance(delivery, original, operation)
    row = reader.history(actor)[0]
    assert row["external_acknowledged"] is True
    assert delivery.store.get("audit.retained_evidence_delivery", original.export_id)["receipt"] == receipt
    if operation == "purge":
        before = all_rows(delivery.engine)
        assert row["download_ready"] is False and row["purged_at"] == current.purged_at.isoformat()
        with pytest.raises(SiteScoreEvidenceUnavailable, match="purged_content"):
            reader.content(actor, original.export_id, correlation_id="owned-purged-read-cid")
        assert all_rows(delivery.engine) == before
    else:
        assert row["legal_hold"] is True and row["download_ready"] is True
        assert json.loads(reader.content(actor, original.export_id,
            correlation_id="owned-held-read-cid")) == original.bundle["document"]


def test_missing_actual_external_object_cannot_be_hidden_by_SQL_delivered_receipt(case, tmp_path):
    parts, record, receipt, reader = delivered(case, tmp_path)
    service, _delivery, actor, _request, sink = parts
    before = all_rows(service.engine)
    # Deliberate owned LocalWORM corruption, never a production WORM operation.
    path = next(p for p in sink._root.rglob("*.json") if p.resolve().as_uri() == receipt["object_uri"])
    path.unlink()
    with pytest.raises(SiteScoreEvidenceUnavailable, match="retained_external_receipt_unavailable"):
        reader.content(actor, record.export_id, correlation_id="owned-missing-object-cid")
    assert all_rows(service.engine) == before


def test_tenant_retained_ledger_detects_invisible_exports_and_isolates_tenants(case, tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from shared.audit.integrity import sha256_hex
    from shared.audit.persistence import RetainedEvidence

    parts, record, _receipt, reader = delivered(case, tmp_path)
    service, delivery, actor, _request, _sink = parts
    now = datetime.now(UTC)

    # Inject a retained export owned by a different subject (invisible to history()).
    invisible_checksum = sha256_hex({"kind": "invisible"})
    invisible = RetainedEvidence(
        export_id=f"evd-invisible-{uuid4().hex[:8]}",
        program_id=record.program_id,
        purpose="invisible same-tenant export",
        requested_by="governance.lead",
        audit_event_id="",
        bundle_checksum=invisible_checksum,
        data_classification="confidential",
        sensitive=False,
        export_scope="decision_log",
        retention_class="confidential_5y",
        retain_until=now + timedelta(days=365),
        generated_at=now,
        period_start=now - timedelta(days=1),
        period_end=now,
        correlation_id="corr-invisible-same-tenant",
        bundle={
            "identity_boundary": {"tenant_id": actor.tenant_id, "subject_id": "governance.lead"},
            "bundle_checksum": invisible_checksum,
        },
    )
    delivery.evidence_store.save(invisible)

    # Inject a retained export belonging strictly to a foreign tenant.
    foreign_checksum = sha256_hex({"kind": "foreign"})
    foreign = RetainedEvidence(
        export_id=f"evd-foreign-{uuid4().hex[:8]}",
        program_id="foreign-decision-not-in-home",
        purpose="foreign tenant export",
        requested_by="foreign.auditor",
        audit_event_id="",
        bundle_checksum=foreign_checksum,
        data_classification="confidential",
        sensitive=False,
        export_scope="decision_log",
        retention_class="confidential_5y",
        retain_until=now + timedelta(days=365),
        generated_at=now,
        period_start=now - timedelta(days=1),
        period_end=now,
        correlation_id="corr-foreign-only",
        bundle={
            "identity_boundary": {"tenant_id": "other-owned-tenant", "subject_id": "foreign.auditor"},
            "bundle_checksum": foreign_checksum,
        },
    )
    delivery.evidence_store.save(foreign)

    # history() still only returns the caller's own valid canonical export.
    history_ids = [row["export_id"] for row in reader.history(actor)]
    assert history_ids == [record.export_id]

    before = all_rows(service.engine)
    ledger = reader.tenant_retained_ledger(actor, correlation_id="corr-invisible-same-tenant")
    assert ledger["tenant_id"] == actor.tenant_id
    assert ledger["correlation_id"] == "corr-invisible-same-tenant"
    assert ledger["tenant_retained_count"] == 2
    assert ledger["correlation_match_count"] == 1
    assert ledger["correlation_export_ids"] == []
    assert ledger["observer_coverage"] == {
        "effective_classification": "CONFIDENTIAL",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": False,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": False,
    }
    assert "bundle" not in ledger and "document" not in ledger and "governance_log" not in ledger

    own_ledger = reader.tenant_retained_ledger(actor, correlation_id=record.correlation_id)
    assert own_ledger["tenant_retained_count"] == 2
    assert own_ledger["correlation_match_count"] == 1
    assert own_ledger["correlation_export_ids"] == [record.export_id]

    foreign_match = reader.tenant_retained_ledger(actor, correlation_id="corr-foreign-only")
    assert foreign_match["tenant_retained_count"] == 2
    assert foreign_match["correlation_match_count"] == 0
    assert foreign_match["correlation_export_ids"] == []
    assert all_rows(service.engine) == before

    # Higher-classification same-tenant export is excluded for CONFIDENTIAL clearance.
    restricted_checksum = sha256_hex({"kind": "restricted"})
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=f"evd-restricted-{uuid4().hex[:8]}",
            program_id=record.program_id,
            purpose="restricted same-tenant export",
            requested_by="governance.lead",
            audit_event_id="",
            bundle_checksum=restricted_checksum,
            data_classification="restricted",
            sensitive=True,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id="corr-restricted-same-tenant",
            bundle={
                "identity_boundary": {"tenant_id": actor.tenant_id, "subject_id": "governance.lead"},
                "bundle_checksum": restricted_checksum,
            },
        )
    )
    after_restricted = all_rows(service.engine)
    restricted_view = reader.tenant_retained_ledger(
        actor, correlation_id="corr-restricted-same-tenant"
    )
    assert restricted_view["tenant_retained_count"] == 2
    assert restricted_view["correlation_match_count"] == 0
    assert restricted_view["correlation_export_ids"] == []
    assert restricted_view["tenant_retained_digest"] == ledger["tenant_retained_digest"]
    assert restricted_view["observer_coverage"] == {
        "effective_classification": "CONFIDENTIAL",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": False,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": False,
    }

    # Candidate-scoped principal sees zero exports for an out-of-scope candidate.
    other_candidate_actor = replace(
        actor, scope=replace(actor.scope, store_ids=frozenset({"not-this-candidate"}))
    )
    scoped_empty = reader.tenant_retained_ledger(
        other_candidate_actor, correlation_id=record.correlation_id
    )
    assert scoped_empty["tenant_retained_count"] == 0
    assert scoped_empty["correlation_match_count"] == 0
    assert scoped_empty["correlation_export_ids"] == []
    assert scoped_empty["tenant_retained_digest"] == sha256_hex([])
    assert scoped_empty["observer_coverage"] == {
        "effective_classification": "CONFIDENTIAL",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": False,
        "candidate_scope": "restricted",
        "restricted_candidate_axes": ["store_ids"],
        "covers_all_candidates": False,
        "complete": False,
    }

    with pytest.raises(ValueError, match="correlation_id"):
        reader.tenant_retained_ledger(actor, correlation_id="   ")

    for bad_actor in (
        replace(actor, roles=frozenset({Role.OPERATIONS_MANAGER})),
        replace(actor, roles=frozenset({Role.SITE_REVIEWER})),
        replace(actor, roles=frozenset({Role.AUDITOR})),
        replace(actor, roles=frozenset({Role.COMPLIANCE_OFFICER})),
        replace(actor, scope=replace(actor.scope, modules=frozenset({"sitescore"}))),
        replace(actor, scope=replace(actor.scope, modules=frozenset({"operator_console"}))),
        replace(actor, scope=replace(actor.scope, clearance=DataClassification.INTERNAL)),
        replace(actor, authenticated=False),
    ):
        with pytest.raises(SiteScoreEvidenceDenied):
            reader.tenant_retained_ledger(bad_actor)
    assert all_rows(service.engine) == after_restricted


def test_belongs_to_tenant_never_overrides_explicit_foreign_boundary_or_conflicts(case, tmp_path):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from shared.audit.integrity import canonical_json, sha256_hex
    from shared.audit.persistence import RetainedEvidence

    def _http_boundary(tid: str, subject_id: str) -> str:
        return "http-principal:" + canonical_json({"subject_id": subject_id, "tenant_id": tid})

    def _save(
        delivery,
        *,
        default_program_id: str,
        default_subject_id: str,
        bundle: dict,
        program_id: str | None = None,
        audit_event_id: str = "",
        requested_by: str | None = None,
        corr: str | None = None,
    ) -> RetainedEvidence:
        now = datetime.now(UTC)
        export_id = f"evd-bnd-{uuid4().hex[:8]}"
        checksum = sha256_hex({"export_id": export_id})
        payload = {**bundle, "bundle_checksum": checksum}
        return delivery.evidence_store.save(
            RetainedEvidence(
                export_id=export_id,
                program_id=default_program_id if program_id is None else program_id,
                purpose="tenant boundary test",
                requested_by=default_subject_id if requested_by is None else requested_by,
                audit_event_id=audit_event_id,
                bundle_checksum=checksum,
                data_classification="confidential",
                sensitive=False,
                export_scope="decision_log",
                retention_class="confidential_5y",
                retain_until=now + timedelta(days=2557),
                generated_at=now,
                period_start=now - timedelta(days=1),
                period_end=now,
                correlation_id=corr or f"corr-{export_id}",
                bundle=payload,
            )
        )

    foreign_tenant = "other-owned-tenant"

    # Part A: Unambiguous explicit foreign boundaries remain classified as foreign
    # (never overridden by home secondary records) and ledger returns 200 with zero matches.
    parts, record, _receipt, reader = delivered(case, tmp_path / "unambiguous-foreign")
    _service, delivery, actor, _request, _sink = parts

    foreign_with_intent = _save(
        delivery,
        default_program_id=record.program_id,
        default_subject_id=actor.subject_id,
        bundle={
            "identity_boundary": {"tenant_id": foreign_tenant, "subject_id": actor.subject_id}
        },
        program_id=record.program_id,
        audit_event_id=record.audit_event_id,
        requested_by=actor.subject_id,
    )
    delivery.store.put(
        "audit.retained_evidence_delivery",
        foreign_with_intent.export_id,
        {
            "tenant_id": actor.tenant_id,
            "export_id": foreign_with_intent.export_id,
            "bundle_checksum": foreign_with_intent.bundle_checksum,
            "record_hash": foreign_with_intent.record_hash,
        },
    )

    legacy_foreign = _save(
        delivery,
        default_program_id=record.program_id,
        default_subject_id=actor.subject_id,
        bundle={
            "export_governance": {
                "identity_boundary": _http_boundary(foreign_tenant, actor.subject_id)
            }
        },
        program_id=record.program_id,
        audit_event_id=record.audit_event_id,
        requested_by=actor.subject_id,
    )
    delivery.store.put(
        "audit.retained_evidence_delivery",
        legacy_foreign.export_id,
        {
            "tenant_id": actor.tenant_id,
            "export_id": legacy_foreign.export_id,
            "bundle_checksum": legacy_foreign.bundle_checksum,
            "record_hash": legacy_foreign.record_hash,
        },
    )

    # Unrelated indeterminate record between two other tenants is foreign and
    # unobservable to actor even when explicitly queried with its correlation_id.
    unrelated_indeterminate = _save(
        delivery,
        default_program_id="other-tenant-decision",
        default_subject_id="other.subject",
        bundle={
            "identity_boundary": {"tenant_id": "other-tenant-a", "subject_id": "other.subject"},
            "export_governance": {
                "identity_boundary": _http_boundary("other-tenant-b", "other.subject")
            },
        },
        corr="corr-unrelated-other-tenants",
    )

    # Secondary-only conflict between two foreign tenants is also foreign and unobservable.
    from shared.audit.events import AuditEvent

    foreign_a_event = delivery.audit_log.record(
        AuditEvent(
            event_type="audit.evidence_export.v1",
            actor="other.subject",
            action="export",
            resource="audit-evidence/evd-secondary-foreign-conflict",
            outcome="success",
            correlation_id="corr-secondary-foreign-conflict",
            metadata={"tenant_id": "other-tenant-a"},
        )
    )
    secondary_foreign_conflict = _save(
        delivery,
        default_program_id="other-tenant-decision",
        default_subject_id="other.subject",
        bundle={},
        audit_event_id=foreign_a_event.event_id,
        corr="corr-secondary-foreign-conflict",
    )
    delivery.store.put(
        "audit.retained_evidence_delivery",
        secondary_foreign_conflict.export_id,
        {
            "tenant_id": "other-tenant-b",
            "export_id": secondary_foreign_conflict.export_id,
            "bundle_checksum": secondary_foreign_conflict.bundle_checksum,
            "record_hash": secondary_foreign_conflict.record_hash,
        },
    )

    for label, candidate in (
        ("foreign_boundary_with_home_intent_and_ids", foreign_with_intent),
        ("legacy_foreign_boundary_with_home_intent", legacy_foreign),
        ("unrelated_two_foreign_tenants_conflict", unrelated_indeterminate),
        ("secondary_only_two_foreign_tenants_conflict", secondary_foreign_conflict),
    ):
        assert reader._classify_record_tenant(candidate, tenant_id=actor.tenant_id) == (
            "foreign",
            False,
        ), label
        assert reader._belongs_to_tenant(candidate, tenant_id=actor.tenant_id) is False, label

    ledger = reader.tenant_retained_ledger(actor, correlation_id=foreign_with_intent.correlation_id)
    assert ledger["tenant_retained_count"] == 1
    assert ledger["correlation_match_count"] == 0
    assert ledger["correlation_export_ids"] == []

    for corr in ("corr-unrelated-other-tenants", "corr-secondary-foreign-conflict"):
        unrelated_ledger = reader.tenant_retained_ledger(actor, correlation_id=corr)
        assert unrelated_ledger["tenant_retained_count"] == 1
        assert unrelated_ledger["correlation_match_count"] == 0
        assert unrelated_ledger["correlation_export_ids"] == []
        assert unrelated_ledger["tenant_retained_digest"] == ledger["tenant_retained_digest"]

    # Positive regression: legitimately purged home-tenant record stays in tenant ledger.
    purged = governance(delivery, record, "purge")
    assert "identity_boundary" not in purged.bundle
    assert reader._belongs_to_tenant(purged, tenant_id=actor.tenant_id) is True
    purged_ledger = reader.tenant_retained_ledger(actor, correlation_id=purged.correlation_id)
    assert purged_ledger["tenant_retained_count"] == 1
    assert purged_ledger["correlation_match_count"] == 1
    assert purged_ledger["correlation_export_ids"] == [purged.export_id]


@pytest.mark.parametrize(
    "case_name",
    [
        "boundary_foreign_legacy_home",
        "boundary_home_legacy_foreign",
        "home_boundary_foreign_audit_event",
        "home_boundary_foreign_intent",
        "bare_foreign_audit_home_program_same_subject",
        "bare_same_subject_only",
        "malformed_blank_tenant_boundary",
    ],
)
def test_indeterminate_or_conflicting_record_fails_ledger_closed(case, tmp_path, case_name):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from shared.audit.events import AuditEvent
    from shared.audit.integrity import canonical_json, sha256_hex
    from shared.audit.persistence import RetainedEvidence

    def _http_boundary(tid: str, subject_id: str) -> str:
        return "http-principal:" + canonical_json({"subject_id": subject_id, "tenant_id": tid})

    def _save(
        delivery,
        *,
        default_program_id: str,
        default_subject_id: str,
        bundle: dict,
        program_id: str | None = None,
        audit_event_id: str = "",
        requested_by: str | None = None,
    ) -> RetainedEvidence:
        now = datetime.now(UTC)
        export_id = f"evd-bnd-{uuid4().hex[:8]}"
        checksum = sha256_hex({"export_id": export_id})
        payload = {**bundle, "bundle_checksum": checksum}
        return delivery.evidence_store.save(
            RetainedEvidence(
                export_id=export_id,
                program_id=default_program_id if program_id is None else program_id,
                purpose="tenant boundary test",
                requested_by=default_subject_id if requested_by is None else requested_by,
                audit_event_id=audit_event_id,
                bundle_checksum=checksum,
                data_classification="confidential",
                sensitive=False,
                export_scope="decision_log",
                retention_class="confidential_5y",
                retain_until=now + timedelta(days=2557),
                generated_at=now,
                period_start=now - timedelta(days=1),
                period_end=now,
                correlation_id=f"corr-{export_id}",
                bundle=payload,
            )
        )

    foreign_tenant = "other-owned-tenant"
    c_parts, c_record, _c_receipt, c_reader = delivered(case, tmp_path / case_name)
    _c_service, c_delivery, c_actor, _c_request, _c_sink = c_parts
    foreign_event = c_delivery.audit_log.record(
        AuditEvent(
            event_type="audit.evidence_export.v1",
            actor=c_actor.subject_id,
            action="export",
            resource=f"audit-evidence/foreign-audit-{case_name}",
            outcome="success",
            correlation_id=f"corr-foreign-audit-{case_name}",
            metadata={"tenant_id": foreign_tenant},
        )
    )
    if case_name == "boundary_foreign_legacy_home":
        candidate = _save(
            c_delivery,
            default_program_id=c_record.program_id,
            default_subject_id=c_actor.subject_id,
            bundle={
                "identity_boundary": {
                    "tenant_id": foreign_tenant,
                    "subject_id": c_actor.subject_id,
                },
                "export_governance": {
                    "identity_boundary": _http_boundary(c_actor.tenant_id, c_actor.subject_id)
                },
            },
        )
    elif case_name == "boundary_home_legacy_foreign":
        candidate = _save(
            c_delivery,
            default_program_id=c_record.program_id,
            default_subject_id=c_actor.subject_id,
            bundle={
                "identity_boundary": {
                    "tenant_id": c_actor.tenant_id,
                    "subject_id": c_actor.subject_id,
                },
                "export_governance": {
                    "identity_boundary": _http_boundary(foreign_tenant, c_actor.subject_id)
                },
            },
        )
    elif case_name == "home_boundary_foreign_audit_event":
        candidate = _save(
            c_delivery,
            default_program_id=c_record.program_id,
            default_subject_id=c_actor.subject_id,
            bundle={
                "identity_boundary": {
                    "tenant_id": c_actor.tenant_id,
                    "subject_id": c_actor.subject_id,
                }
            },
            audit_event_id=foreign_event.event_id,
        )
    elif case_name == "home_boundary_foreign_intent":
        candidate = _save(
            c_delivery,
            default_program_id=c_record.program_id,
            default_subject_id=c_actor.subject_id,
            bundle={
                "identity_boundary": {
                    "tenant_id": c_actor.tenant_id,
                    "subject_id": c_actor.subject_id,
                }
            },
        )
        c_delivery.store.put(
            "audit.retained_evidence_delivery",
            candidate.export_id,
            {
                "tenant_id": foreign_tenant,
                "export_id": candidate.export_id,
                "bundle_checksum": candidate.bundle_checksum,
                "record_hash": candidate.record_hash,
            },
        )
    elif case_name == "bare_foreign_audit_home_program_same_subject":
        candidate = _save(
            c_delivery,
            default_program_id=c_record.program_id,
            default_subject_id=c_actor.subject_id,
            bundle={},
            program_id=c_record.program_id,
            audit_event_id=foreign_event.event_id,
            requested_by=c_actor.subject_id,
        )
    elif case_name == "bare_same_subject_only":
        candidate = _save(
            c_delivery,
            default_program_id=c_record.program_id,
            default_subject_id=c_actor.subject_id,
            bundle={},
            program_id="nonexistent-decision-id",
            audit_event_id="",
            requested_by=c_actor.subject_id,
        )
    else:
        candidate = _save(
            c_delivery,
            default_program_id=c_record.program_id,
            default_subject_id=c_actor.subject_id,
            bundle={"identity_boundary": {"tenant_id": "   ", "subject_id": c_actor.subject_id}},
            program_id=c_record.program_id,
        )

    classification, _touches = c_reader._classify_record_tenant(
        candidate, tenant_id=c_actor.tenant_id
    )
    assert classification == "indeterminate", case_name
    assert c_reader._belongs_to_tenant(candidate, tenant_id=c_actor.tenant_id) is False, case_name
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        c_reader.tenant_retained_ledger(c_actor, correlation_id=candidate.correlation_id)


@pytest.mark.parametrize("target", ["evidence_store", "audit_log", "delivery_store", "decisions"])
def test_tenant_retained_ledger_read_exceptions_fail_closed_never_zero(
    case, tmp_path, monkeypatch, target
):
    parts, _record, _receipt, reader = delivered(case, tmp_path)
    service, delivery, actor, _request, _sink = parts

    def _boom(*args, **kwargs):
        raise RuntimeError(f"{target} read failed")

    if target == "evidence_store":
        monkeypatch.setattr(delivery.evidence_store, "list_all", _boom)
    elif target == "audit_log":
        monkeypatch.setattr(delivery.audit_log, "get_event", _boom)
    elif target == "delivery_store":
        monkeypatch.setattr(delivery.store, "get", _boom)
    else:
        monkeypatch.setattr(service.admission.source_owner.decisions, "get_decision", _boom)

    with pytest.raises(SiteScoreEvidenceUnavailable):
        reader.tenant_retained_ledger(actor)


def test_ledger_observer_coverage_is_zero_oracle_and_full_clearance_observes_restricted(
    case, tmp_path
):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from modules.opsboard.audit.application.evidence_general_read import (
        ledger_observer_coverage_complete,
        ledger_observer_coverage_problems,
    )
    from shared.audit.integrity import sha256_hex
    from shared.audit.persistence import RetainedEvidence

    parts, record, _receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    now = datetime.now(UTC)

    # Zero-oracle check across CONFIDENTIAL and every single candidate restriction axis.
    observers = [actor]
    for axis in ("assigned_area_ids", "brand_ids", "heat_zone_ids", "region_ids", "store_ids"):
        observers.append(
            replace(
                actor,
                scope=replace(
                    actor.scope,
                    clearance=DataClassification.HIGHLY_RESTRICTED,
                    **{axis: frozenset({"not-this-axis-value"})},
                ),
            )
        )
    before_views = [
        reader.tenant_retained_ledger(obs, correlation_id="corr-zero-oracle-hidden")
        for obs in observers
    ]
    for view in before_views:
        assert view["observer_coverage"]["complete"] is False
        assert ledger_observer_coverage_complete(view["observer_coverage"]) is False

    # Inject a restricted/sensitive same-tenant export with an unresolvable candidate_id
    # in its bundle document so we also check fail-closed unverifiable candidate behavior.
    hidden_checksum = sha256_hex({"kind": "zero-oracle-hidden"})
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=f"evd-hidden-{uuid4().hex[:8]}",
            program_id=record.program_id,
            purpose="hidden restricted same-tenant export",
            requested_by="governance.lead",
            audit_event_id="",
            bundle_checksum=hidden_checksum,
            data_classification="restricted",
            sensitive=True,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id="corr-zero-oracle-hidden",
            bundle={
                "identity_boundary": {"tenant_id": actor.tenant_id, "subject_id": "governance.lead"},
                "bundle_checksum": hidden_checksum,
            },
        )
    )
    after_views = [
        reader.tenant_retained_ledger(obs, correlation_id="corr-zero-oracle-hidden")
        for obs in observers
    ]
    assert after_views == before_views

    # Fully authorized HIGHLY_RESTRICTED tenant-wide observer reports complete=True and observes it.
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    full_view = reader.tenant_retained_ledger(full_actor, correlation_id="corr-zero-oracle-hidden")
    assert full_view["observer_coverage"] == {
        "effective_classification": "HIGHLY_RESTRICTED",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": True,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": True,
    }
    assert ledger_observer_coverage_complete(full_view["observer_coverage"]) is True
    assert full_view["tenant_retained_count"] == 2
    assert full_view["correlation_match_count"] == 1
    assert full_view["correlation_export_ids"] == []

    # Restricted export with an unresolvable candidate_id: CONFIDENTIAL observer gets zero-oracle
    # identical response; HIGHLY_RESTRICTED tenant-wide observer fails closed.
    unverifiable_checksum = sha256_hex({"kind": "unverifiable-candidate"})
    before_conf_unverifiable = reader.tenant_retained_ledger(
        actor, correlation_id="corr-unverifiable-cand"
    )
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=f"evd-unverifiable-{uuid4().hex[:8]}",
            program_id="missing-decision-for-unverifiable-cand",
            purpose="restricted export with unresolvable candidate",
            requested_by="governance.lead",
            audit_event_id="",
            bundle_checksum=unverifiable_checksum,
            data_classification="restricted",
            sensitive=True,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id="corr-unverifiable-cand",
            bundle={
                "identity_boundary": {"tenant_id": actor.tenant_id, "subject_id": "governance.lead"},
                "document": {
                    "sections": {
                        "decision_log": [{"candidate_id": "nonexistent-candidate-id"}]
                    }
                },
                "bundle_checksum": unverifiable_checksum,
            },
        )
    )
    after_conf_unverifiable = reader.tenant_retained_ledger(
        actor, correlation_id="corr-unverifiable-cand"
    )
    assert after_conf_unverifiable == before_conf_unverifiable
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"
    ):
        reader.tenant_retained_ledger(full_actor, correlation_id="corr-unverifiable-cand")

    # Helper contract rejects missing keys, extra keys, non-bools, lower clearance, and restricted axes.
    valid = full_view["observer_coverage"]
    assert ledger_observer_coverage_problems(valid) == []
    for bad in (
        None,
        {},
        {k: v for k, v in valid.items() if k != "covers_all_candidates"},
        {**valid, "extra": True},
        {**valid, "effective_classification": "RESTRICTED"},
        {**valid, "effective_classification": "CONFIDENTIAL"},
        {**valid, "required_classification": "CONFIDENTIAL"},
        {**valid, "covers_all_classifications": 1},
        {**valid, "covers_all_classifications": False},
        {**valid, "candidate_scope": "restricted"},
        {**valid, "restricted_candidate_axes": ["store_ids"]},
        {**valid, "covers_all_candidates": False},
        {**valid, "covers_all_candidates": 1},
        {**valid, "complete": False},
        {**valid, "complete": 1},
    ):
        assert ledger_observer_coverage_complete(bad) is False, bad


def test_ledger_observer_coverage_shares_single_owner_and_hides_restricted_indeterminate(
    case, tmp_path
):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from modules.opsboard.audit.application import evidence_general_read as egr
    from shared.audit.integrity import canonical_json, sha256_hex
    from shared.audit.persistence import RetainedEvidence

    # Single-owner contract validator accepts valid complete/incomplete payloads and rejects contradictions.
    valid_complete = {
        "effective_classification": "HIGHLY_RESTRICTED",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": True,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": True,
    }
    valid_incomplete = {
        "effective_classification": "CONFIDENTIAL",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": False,
        "candidate_scope": "restricted",
        "restricted_candidate_axes": ["brand_ids", "store_ids"],
        "covers_all_candidates": False,
        "complete": False,
    }
    assert egr.ledger_observer_coverage_contract_problems(valid_complete) == []
    assert egr.ledger_observer_coverage_contract_problems(valid_incomplete) == []
    for bad in (
        None,
        {},
        {**valid_complete, "extra": True},
        {**valid_incomplete, "covers_all_classifications": True},
        {**valid_incomplete, "complete": True},
        {**valid_incomplete, "candidate_scope": "tenant_wide"},
        {**valid_incomplete, "restricted_candidate_axes": ["store_ids", "brand_ids"]},
        {**valid_incomplete, "restricted_candidate_axes": ["store_ids", "store_ids"]},
        {**valid_incomplete, "covers_all_candidates": True},
        {**valid_complete, "covers_all_classifications": 1},
        {**valid_complete, "covers_all_candidates": 1},
        {**valid_complete, "complete": 1},
        {**valid_complete, "effective_classification": "CONFIDENTIAL"},
        {**valid_complete, "restricted_candidate_axes": ["store_ids"]},
        {**valid_complete, "candidate_scope": "restricted"},
        {**valid_complete, "required_classification": "CONFIDENTIAL"},
    ):
        assert egr.ledger_observer_coverage_contract_problems(bad), bad

    parts, record, _receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    now = datetime.now(UTC)

    observers = [actor]
    for axis in ("assigned_area_ids", "brand_ids", "heat_zone_ids", "region_ids", "store_ids"):
        observers.append(
            replace(
                actor,
                scope=replace(
                    actor.scope,
                    clearance=DataClassification.HIGHLY_RESTRICTED,
                    **{axis: frozenset({"not-this-axis-value"})},
                ),
            )
        )
    before_views = [
        reader.tenant_retained_ledger(obs, correlation_id="corr-hidden-indeterminate")
        for obs in observers
    ]
    for view in before_views:
        assert view["observer_coverage"]["complete"] is False

    # Inject restricted/sensitive and highly_restricted indeterminate records:
    # 1. conflicting identity_boundary vs legacy export_governance.identity_boundary
    # 2. malformed blank tenant boundary
    for idx, (classification, sensitive, bundle_body) in enumerate(
        (
            (
                "restricted",
                True,
                {
                    "identity_boundary": {
                        "tenant_id": "other-owned-tenant",
                        "subject_id": "governance.lead",
                    },
                    "export_governance": {
                        "identity_boundary": "http-principal:"
                        + canonical_json(
                            {"subject_id": "governance.lead", "tenant_id": actor.tenant_id}
                        )
                    },
                },
            ),
            (
                "highly_restricted",
                True,
                {"identity_boundary": {"tenant_id": "   ", "subject_id": "governance.lead"}},
            ),
        )
    ):
        checksum = sha256_hex({"kind": f"hidden-indeterminate-{idx}"})
        delivery.evidence_store.save(
            RetainedEvidence(
                export_id=f"evd-indet-hidden-{idx}-{uuid4().hex[:8]}",
                program_id=record.program_id,
                purpose="hidden restricted indeterminate export",
                requested_by="governance.lead",
                audit_event_id="",
                bundle_checksum=checksum,
                data_classification=classification,
                sensitive=sensitive,
                export_scope="decision_log",
                retention_class="confidential_5y",
                retain_until=now + timedelta(days=365),
                generated_at=now,
                period_start=now - timedelta(days=1),
                period_end=now,
                correlation_id="corr-hidden-indeterminate",
                bundle={**bundle_body, "bundle_checksum": checksum},
            )
        )

    # Under-authorized observers must not detect hidden indeterminate records via 503.
    after_views = [
        reader.tenant_retained_ledger(obs, correlation_id="corr-hidden-indeterminate")
        for obs in observers
    ]
    assert after_views == before_views

    # Fully authorized HIGHLY_RESTRICTED tenant-wide observer must still fail closed.
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        reader.tenant_retained_ledger(full_actor, correlation_id="corr-hidden-indeterminate")


def test_ledger_observer_coverage_problems_delegates_to_contract_owner(monkeypatch):
    from modules.opsboard.audit.application import evidence_general_read as egr

    valid_incomplete = {
        "effective_classification": "CONFIDENTIAL",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": False,
        "candidate_scope": "restricted",
        "restricted_candidate_axes": ["store_ids"],
        "covers_all_candidates": False,
        "complete": False,
    }
    valid_complete = {
        "effective_classification": "HIGHLY_RESTRICTED",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": True,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": True,
    }
    assert egr.ledger_observer_coverage_contract_problems(valid_incomplete) == []
    assert egr.ledger_observer_coverage_problems(valid_incomplete, label="obs") == [
        "obs:observer_classification_insufficient",
        "obs:observer_candidate_scope_restricted",
        "obs:observer_coverage_incomplete",
    ]
    assert egr.ledger_observer_coverage_problems(valid_complete, label="obs") == []

    calls: list[tuple[object, str]] = []
    orig_contract = egr.ledger_observer_coverage_contract_problems

    def spy_contract(coverage, *, label="ledger"):
        calls.append((coverage, label))
        return orig_contract(coverage, label=label)

    monkeypatch.setattr(egr, "ledger_observer_coverage_contract_problems", spy_contract)
    bad = {**valid_complete, "complete": False}
    assert egr.ledger_observer_coverage_problems(bad, label="spy-check") == [
        "spy-check:observer_coverage_complete_inconsistent"
    ]
    assert calls == [(bad, "spy-check")]


def test_restricted_ledger_observer_hides_candidate_relationship_conflict_oracle(
    case, tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from shared.audit.integrity import canonical_json, sha256_hex
    from shared.audit.persistence import RetainedEvidence

    parts, record, _receipt, reader = delivered(case, tmp_path)
    service, delivery, actor, _request, _sink = parts
    now = datetime.now(UTC)

    restricted_actor = replace(
        actor,
        scope=replace(
            actor.scope,
            clearance=DataClassification.HIGHLY_RESTRICTED,
            store_ids=frozenset({"not-this-candidate"}),
        ),
    )
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    before_restricted = reader.tenant_retained_ledger(
        restricted_actor, correlation_id="corr-broken-rel"
    )
    assert before_restricted["observer_coverage"]["complete"] is False

    # Inject a confidential tenant export and an indeterminate export bound to the same
    # candidate, then break the candidate's listing relationship so authorize_native_report_candidate
    # raises NetworkReviewConflict before candidate ABAC.
    for idx, (purpose, bundle_body) in enumerate(
        (
            (
                "tenant export with broken candidate relationship",
                {
                    "identity_boundary": {
                        "tenant_id": actor.tenant_id,
                        "subject_id": "governance.lead",
                    }
                },
            ),
            (
                "indeterminate export with broken candidate relationship",
                {
                    "identity_boundary": {
                        "tenant_id": "other-owned-tenant",
                        "subject_id": "governance.lead",
                    },
                    "export_governance": {
                        "identity_boundary": "http-principal:"
                        + canonical_json(
                            {"subject_id": "governance.lead", "tenant_id": actor.tenant_id}
                        )
                    },
                },
            ),
        )
    ):
        checksum = sha256_hex({"kind": f"broken-rel-{idx}"})
        delivery.evidence_store.save(
            RetainedEvidence(
                export_id=f"evd-broken-rel-{idx}-{uuid4().hex[:8]}",
                program_id=record.program_id,
                purpose=purpose,
                requested_by="governance.lead",
                audit_event_id="",
                bundle_checksum=checksum,
                data_classification="confidential",
                sensitive=False,
                export_scope="decision_log",
                retention_class="confidential_5y",
                retain_until=now + timedelta(days=365),
                generated_at=now,
                period_start=now - timedelta(days=1),
                period_end=now,
                correlation_id="corr-broken-rel",
                bundle={**bundle_body, "bundle_checksum": checksum},
            )
        )

    listing_repo = service.admission.source_owner.review_owner._candidate_workflow_service._listing_repository
    orig_get_listing = listing_repo.get_listing
    monkeypatch.setattr(listing_repo, "get_listing", lambda _listing_id: None)

    # Candidate-scope-restricted observer must see 200 incomplete unchanged (no 503 oracle).
    after_restricted = reader.tenant_retained_ledger(
        restricted_actor, correlation_id="corr-broken-rel"
    )
    assert after_restricted == before_restricted

    # Full candidate-scope observer must still fail closed.
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_OWNER_BINDING_REQUIRED"
    ):
        reader.tenant_retained_ledger(full_actor, correlation_id="corr-broken-rel")

    # Single-export read keeps canonical candidate relationship failure closed.
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_OWNER_BINDING_REQUIRED"
    ):
        reader.content(actor, record.export_id, correlation_id="corr-broken-rel-read")
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_OWNER_BINDING_REQUIRED"
    ):
        reader.history(actor)

    # Restore listing, then trigger runtime unavailability: even restricted observer fails closed.
    monkeypatch.setattr(listing_repo, "get_listing", orig_get_listing)
    monkeypatch.setattr(
        service.admission.source_owner.review_owner, "_candidate_workflow_service", None
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_OWNER_BINDING_REQUIRED"
    ):
        reader.tenant_retained_ledger(restricted_actor, correlation_id="corr-broken-rel")


@pytest.mark.parametrize(
    "tamper_case",
    [
        "audit_wrong_resource",
        "audit_wrong_decision_id",
        "audit_wrong_checksum",
        "audit_wrong_candidate_id",
        "decision_log_wrong_candidate_id",
        "decision_log_wrong_decision_id",
        "missing_decision_audit_candidate_fallback",
        "missing_decision_document_candidate_fallback",
        "audit_wrong_actor",
        "audit_wrong_correlation_id",
    ],
)
def test_ledger_verifies_shared_audit_decision_and_candidate_bindings(
    case, tmp_path, tamper_case
):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from shared.audit.events import AuditEvent
    from shared.audit.integrity import sha256_hex
    from shared.audit.persistence import RetainedEvidence

    parts, record, _receipt, reader = delivered(case, tmp_path)
    service, delivery, actor, _request, _sink = parts
    decision = service.admission.source_owner.decisions.get_decision(record.program_id)
    home_candidate_id = decision.candidate_site_id
    corr = f"corr-bind-{tamper_case}"

    same_cand_actor = replace(
        actor,
        scope=replace(
            actor.scope,
            clearance=DataClassification.HIGHLY_RESTRICTED,
            store_ids=frozenset({home_candidate_id}),
        ),
    )
    other_cand_actor = replace(
        actor,
        scope=replace(
            actor.scope,
            clearance=DataClassification.HIGHLY_RESTRICTED,
            store_ids=frozenset({"not-this-candidate"}),
        ),
    )
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )

    before_same = reader.tenant_retained_ledger(same_cand_actor, correlation_id=corr)
    before_other = reader.tenant_retained_ledger(other_cand_actor, correlation_id=corr)

    now = datetime.now(UTC)
    export_id = f"evd-bind-{uuid4().hex[:8]}"
    checksum = sha256_hex({"export_id": export_id})
    program_id = record.program_id
    audit_event_id = ""
    bundle: dict = {
        "identity_boundary": {"tenant_id": actor.tenant_id, "subject_id": "governance.lead"},
        "bundle_checksum": checksum,
    }

    def _record_event(
        *,
        actor_override: str | None = None,
        correlation_id_override: str | None = None,
        resource: str | None = None,
        decision_id: str | None = None,
        bundle_checksum: str | None = None,
        candidate_id: str | None = None,
    ) -> str:
        ev = delivery.audit_log.record(
            AuditEvent(
                event_type="audit.evidence_export.v1",
                actor=actor_override if actor_override is not None else "governance.lead",
                action="export",
                resource=resource if resource is not None else f"audit-evidence/{export_id}",
                outcome="success",
                correlation_id=correlation_id_override if correlation_id_override is not None else corr,
                metadata={
                    "tenant_id": actor.tenant_id,
                    "decision_id": decision_id if decision_id is not None else program_id,
                    "bundle_checksum": bundle_checksum if bundle_checksum is not None else checksum,
                    "candidate_id": candidate_id if candidate_id is not None else home_candidate_id,
                },
            )
        )
        return ev.event_id

    if tamper_case == "audit_wrong_resource":
        audit_event_id = record.audit_event_id
    elif tamper_case == "audit_wrong_actor":
        audit_event_id = _record_event(actor_override="different.actor")
    elif tamper_case == "audit_wrong_correlation_id":
        audit_event_id = _record_event(correlation_id_override="corr-mismatched-audit-event")
    elif tamper_case == "audit_wrong_decision_id":
        audit_event_id = _record_event(decision_id="other-decision-id")
    elif tamper_case == "audit_wrong_checksum":
        audit_event_id = _record_event(bundle_checksum="0" * 64)
    elif tamper_case == "audit_wrong_candidate_id":
        audit_event_id = _record_event(candidate_id="other-candidate-id")
    elif tamper_case == "decision_log_wrong_candidate_id":
        bundle["document"] = {
            "sections": {
                "decision_log": [
                    {"decision_id": program_id, "candidate_id": "other-candidate-id"}
                ]
            }
        }
    elif tamper_case == "decision_log_wrong_decision_id":
        bundle["document"] = {
            "sections": {
                "decision_log": [
                    {"decision_id": "other-decision-id", "candidate_id": home_candidate_id}
                ]
            }
        }
    elif tamper_case == "missing_decision_audit_candidate_fallback":
        program_id = "missing-home-decision-id"
        audit_event_id = _record_event(decision_id=program_id, candidate_id=home_candidate_id)
    elif tamper_case == "missing_decision_document_candidate_fallback":
        program_id = "missing-home-decision-id"
        bundle["document"] = {
            "sections": {
                "decision_log": [
                    {"decision_id": program_id, "candidate_id": home_candidate_id}
                ]
            }
        }

    saved = delivery.evidence_store.save(
        RetainedEvidence(
            export_id=export_id,
            program_id=program_id,
            purpose="tampered binding retained export",
            requested_by="governance.lead",
            audit_event_id=audit_event_id,
            bundle_checksum=checksum,
            data_classification="confidential",
            sensitive=False,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id=corr,
            bundle=bundle,
        )
    )

    candidate_id, conflict_code = reader._resolve_verified_candidate_binding(
        saved, tenant_id=actor.tenant_id
    )
    assert candidate_id is None, tamper_case
    assert conflict_code == "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE", tamper_case

    assert reader.tenant_retained_ledger(same_cand_actor, correlation_id=corr) == before_same
    assert reader.tenant_retained_ledger(other_cand_actor, correlation_id=corr) == before_other
    with pytest.raises(
        SiteScoreEvidenceUnavailable,
        match=(
            "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
            "|CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE"
        ),
    ):
        reader.tenant_retained_ledger(full_actor, correlation_id=corr)


def test_ledger_verifies_purged_home_record_positive_binding(case, tmp_path):
    parts, record, _receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    purged = governance(delivery, record, "purge")
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    ledger = reader.tenant_retained_ledger(full_actor, correlation_id=purged.correlation_id)
    assert ledger["tenant_retained_count"] == 1
    assert ledger["correlation_match_count"] == 1
    assert ledger["correlation_export_ids"] == [purged.export_id]


def test_ledger_coexists_with_formal_legacy_exports_and_rejects_contradictions(case, tmp_path):
    from datetime import UTC, datetime, timedelta

    from modules.opsboard.audit.application.evidence_export import AuditEvidenceExportService
    from modules.opsboard.audit.domain.evidence import DecisionCard, EvidenceExportRequest
    from shared.audit.integrity import canonical_json
    from shared.audit.persistence import GovernedEvidenceOperation, tombstone_retained_evidence

    parts, record, _receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    now = datetime.now(UTC)
    legacy_svc = AuditEvidenceExportService(
        audit_log=delivery.audit_log, evidence_store=delivery.evidence_store
    )

    def _export_legacy(program_id: str, tenant_id: str, subject_id: str, corr_id: str):
        req = EvidenceExportRequest(
            program_id=program_id,
            purpose=f"Legacy review {program_id}",
            requested_by=subject_id,
            from_time=now - timedelta(days=2),
            to_time=now,
            correlation_ids=(corr_id,),
            export_scope="decision_cards",
            data_classification="confidential",
            sensitive=False,
            masking_profile="masked",
            identity_boundary="http-principal:"
            + canonical_json({"subject_id": subject_id, "tenant_id": tenant_id}),
        )
        card = DecisionCard(
            decision_id=f"card-{program_id}",
            decision_type="review",
            module="opsboard",
            title="Legacy card",
            subject_ref=program_id,
            outcome="approved",
            owner=subject_id,
            decided_at=now - timedelta(days=1),
            rationale="Legacy rationale",
            input_snapshot_id=f"snap-{program_id}",
            subsidy_requirements=("DECISION",),
            approval_ref=f"apr-{program_id}",
        )
        bundle = legacy_svc.export(req, decision_cards=(card,), generated_at=now)
        return delivery.evidence_store.get(bundle.export_id)

    home_legacy = _export_legacy("prog-home-1", actor.tenant_id, actor.subject_id, "corr-leg-h1")
    foreign_legacy = _export_legacy(
        "prog-foreign-1", "other-legacy-tenant", "foreign.auditor", "corr-leg-f1"
    )
    purged_home = _export_legacy(
        "prog-home-purged", actor.tenant_id, actor.subject_id, "corr-leg-hp"
    )
    tomb = tombstone_retained_evidence(
        purged_home,
        context=GovernedEvidenceOperation(
            actor="retention.bot",
            role="retention_manager",
            reason="expired",
            correlation_id="corr-purge-hp",
            requested_at=now,
        ),
    )
    delivery.engine.execute(
        "UPDATE durable_evidence_bundles SET bundle_json = ?, purged_at = ?, "
        "tombstone_hash = ?, governance_log_json = ?, governance_hash = ? WHERE export_id = ?",
        (
            json.dumps(tomb.bundle),
            tomb.purged_at.isoformat(),
            tomb.tombstone_hash,
            json.dumps(list(tomb.governance_log)),
            tomb.governance_hash,
            purged_home.export_id,
        ),
    )

    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    restricted_actor = replace(
        actor,
        scope=replace(
            actor.scope,
            clearance=DataClassification.HIGHLY_RESTRICTED,
            store_ids=frozenset({"other-store"}),
        ),
    )

    assert reader._classify_record_tenant(home_legacy, tenant_id=actor.tenant_id) == (
        "tenant",
        True,
    )
    assert reader._classify_record_tenant(foreign_legacy, tenant_id=actor.tenant_id) == (
        "foreign",
        False,
    )
    purged_reloaded = delivery.evidence_store.get(purged_home.export_id)
    assert reader._classify_record_tenant(purged_reloaded, tenant_id=actor.tenant_id) == (
        "tenant",
        True,
    )

    ledger = reader.tenant_retained_ledger(full_actor, correlation_id="corr-unrelated")
    assert ledger["tenant_retained_count"] == 3  # canonical + home_legacy + purged_home
    assert ledger["correlation_match_count"] == 0
    assert ledger["observer_coverage"]["complete"] is True

    # Candidate-restricted observer excludes legacy records cleanly (no 503).
    r_ledger = reader.tenant_retained_ledger(restricted_actor, correlation_id="corr-leg-h1")
    assert r_ledger["observer_coverage"]["complete"] is False
    assert r_ledger["tenant_retained_count"] == 0
    assert r_ledger["correlation_match_count"] == 0

    # Formal legacy exports (active + purged, home + foreign) whose program_id equals
    # a canonical SiteScore decision_id string still coexist cleanly when backed by
    # their own verified legacy audit anchor, tenant boundary, and no delivery intent.
    colliding = _export_legacy(
        record.program_id, actor.tenant_id, actor.subject_id, "corr-leg-collide"
    )
    purged_colliding = _export_legacy(
        record.program_id, actor.tenant_id, actor.subject_id, "corr-leg-collide-purged"
    )
    foreign_colliding = _export_legacy(
        record.program_id, "other-legacy-tenant", "foreign.auditor", "corr-leg-f-collide"
    )
    purged_foreign_colliding = _export_legacy(
        record.program_id,
        "other-legacy-tenant",
        "foreign.auditor",
        "corr-leg-f-collide-purged",
    )
    for target in (purged_colliding, purged_foreign_colliding):
        target_tomb = tombstone_retained_evidence(
            target,
            context=GovernedEvidenceOperation(
                actor="retention.bot",
                role="retention_manager",
                reason="expired",
                correlation_id=f"corr-purge-{target.export_id}",
                requested_at=now,
            ),
        )
        delivery.engine.execute(
            "UPDATE durable_evidence_bundles SET bundle_json = ?, purged_at = ?, "
            "tombstone_hash = ?, governance_log_json = ?, governance_hash = ? WHERE export_id = ?",
            (
                json.dumps(target_tomb.bundle),
                target_tomb.purged_at.isoformat(),
                target_tomb.tombstone_hash,
                json.dumps(list(target_tomb.governance_log)),
                target_tomb.governance_hash,
                target.export_id,
            ),
        )
    purged_colliding_reloaded = delivery.evidence_store.get(purged_colliding.export_id)
    purged_foreign_colliding_reloaded = delivery.evidence_store.get(
        purged_foreign_colliding.export_id
    )
    assert reader._classify_record_tenant(colliding, tenant_id=actor.tenant_id) == (
        "tenant",
        True,
    )
    assert reader._classify_record_tenant(purged_colliding_reloaded, tenant_id=actor.tenant_id) == (
        "tenant",
        True,
    )
    assert reader._classify_record_tenant(foreign_colliding, tenant_id=actor.tenant_id) == (
        "foreign",
        False,
    )
    assert reader._classify_record_tenant(
        purged_foreign_colliding_reloaded, tenant_id=actor.tenant_id
    ) == ("foreign", False)

    coexist_ledger = reader.tenant_retained_ledger(full_actor, correlation_id="corr-unrelated")
    # canonical + home_legacy + purged_home + colliding + purged_colliding = 5
    assert coexist_ledger["tenant_retained_count"] == 5
    assert coexist_ledger["correlation_match_count"] == 0
    assert coexist_ledger["observer_coverage"]["complete"] is True
    for expected_corr, expected_id in (
        ("corr-leg-collide", colliding.export_id),
        ("corr-leg-collide-purged", purged_colliding.export_id),
    ):
        found = reader.tenant_retained_ledger(full_actor, correlation_id=expected_corr)
        assert found["correlation_match_count"] == 1
        assert found["correlation_export_ids"] == [expected_id]
    r_coexist = reader.tenant_retained_ledger(restricted_actor, correlation_id="corr-leg-collide")
    assert r_coexist["tenant_retained_count"] == 0
    assert r_coexist["correlation_match_count"] == 0

    # A legacy-shaped record carrying a canonical delivery intent MUST fail closed.
    delivery.store.put(
        "audit.retained_evidence_delivery",
        purged_colliding.export_id,
        {
            "tenant_id": actor.tenant_id,
            "export_id": purged_colliding.export_id,
            "bundle_checksum": purged_colliding.bundle_checksum,
            "record_hash": purged_colliding.record_hash,
        },
    )
    assert reader._classify_record_tenant(purged_colliding_reloaded, tenant_id=actor.tenant_id) == (
        "indeterminate",
        True,
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        reader.tenant_retained_ledger(full_actor, correlation_id="corr-unrelated")


def test_shared_retained_export_audit_matches_and_single_integrity_vs_outage(
    case, tmp_path, monkeypatch
):
    from modules.opsboard.application.governance import retained_export_audit_matches

    parts, record, _receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    event = delivery.audit_log.get_event(record.audit_event_id, tenant_id=actor.tenant_id)
    assert event is not None

    # Shared helper: principal-scoped matches exporter; observer-scoped omits subject_id.
    assert (
        retained_export_audit_matches(
            record, event, tenant_id=actor.tenant_id, subject_id=actor.subject_id
        )
        is True
    )
    assert (
        retained_export_audit_matches(
            record, event, tenant_id=actor.tenant_id, subject_id="other.observer"
        )
        is False
    )
    assert retained_export_audit_matches(record, event, tenant_id=actor.tenant_id) is True

    # Each binding field mismatch must return False.
    assert (
        retained_export_audit_matches(
            record, replace(event, actor="wrong.actor"), tenant_id=actor.tenant_id
        )
        is False
    )
    assert (
        retained_export_audit_matches(
            record, replace(event, correlation_id="wrong-corr"), tenant_id=actor.tenant_id
        )
        is False
    )
    assert (
        retained_export_audit_matches(
            record, replace(event, event_id="wrong-evt"), tenant_id=actor.tenant_id
        )
        is False
    )
    assert (
        retained_export_audit_matches(
            record, replace(event, resource="audit-evidence/other"), tenant_id=actor.tenant_id
        )
        is False
    )
    assert (
        retained_export_audit_matches(record, event, tenant_id="other-tenant") is False
    )
    assert (
        retained_export_audit_matches(
            record,
            replace(event, metadata={**event.metadata, "decision_id": "other-decision"}),
            tenant_id=actor.tenant_id,
        )
        is False
    )
    assert (
        retained_export_audit_matches(
            record,
            replace(event, metadata={**event.metadata, "bundle_checksum": "0" * 64}),
            tenant_id=actor.tenant_id,
        )
        is False
    )

    # Single-record AuditIntegrityError vs global outage in reader.
    restricted_actor = replace(
        actor,
        scope=replace(
            actor.scope,
            clearance=DataClassification.HIGHLY_RESTRICTED,
            store_ids=frozenset({"invisible-other-candidate"}),
        ),
    )
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    before_restricted = reader.tenant_retained_ledger(
        restricted_actor, correlation_id=record.correlation_id
    )
    delivery.engine.execute(
        "UPDATE durable_audit_events SET event_hash = ? WHERE event_id = ?",
        ("0" * 64, record.audit_event_id),
    )
    assert (
        reader.tenant_retained_ledger(restricted_actor, correlation_id=record.correlation_id)
        == before_restricted
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        reader.tenant_retained_ledger(full_actor, correlation_id=record.correlation_id)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("db outage")

    monkeypatch.setattr(delivery.audit_log, "get_event", _boom)
    for observer in (restricted_actor, full_actor):
        with pytest.raises(
            SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
        ):
            reader.tenant_retained_ledger(observer, correlation_id=record.correlation_id)


@pytest.mark.parametrize("decode_fault", ["bad_occurred_at", "bad_metadata_json"])
def test_reader_single_decode_errors_separate_from_outage(
    case, tmp_path, monkeypatch, decode_fault
):
    parts, record, _receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    restricted_actor = replace(
        actor,
        scope=replace(
            actor.scope,
            clearance=DataClassification.HIGHLY_RESTRICTED,
            store_ids=frozenset({"invisible-other-candidate"}),
        ),
    )
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    before_restricted = reader.tenant_retained_ledger(
        restricted_actor, correlation_id=record.correlation_id
    )
    if decode_fault == "bad_occurred_at":
        delivery.engine.execute(
            "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
            ("not-an-iso-timestamp", record.audit_event_id),
        )
    else:
        delivery.engine.execute(
            "UPDATE durable_audit_events SET metadata_json = ? WHERE event_id = ?",
            ("{corrupt-json", record.audit_event_id),
        )
    assert (
        reader.tenant_retained_ledger(restricted_actor, correlation_id=record.correlation_id)
        == before_restricted
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        reader.tenant_retained_ledger(full_actor, correlation_id=record.correlation_id)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("db outage")

    monkeypatch.setattr(delivery.audit_log, "get_event", _boom)
    for observer in (restricted_actor, full_actor):
        with pytest.raises(
            SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
        ):
            reader.tenant_retained_ledger(observer, correlation_id=record.correlation_id)


@pytest.mark.parametrize(
    "variant",
    ["subject_mismatch", "missing_subject", "extra_key", "stripped_boundary"],
)
def test_reader_active_identity_boundary_requires_exact_subject_match(
    case, tmp_path, variant
):
    from shared.audit.persistence import attach_retained_evidence_integrity

    parts, record, _receipt, reader = delivered(case, tmp_path)
    _service, delivery, actor, _request, _sink = parts
    other_full = replace(
        actor,
        subject_id="other.full.observer",
        scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED),
    )
    full_actor = replace(
        actor, scope=replace(actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    restricted_actor = replace(
        other_full,
        scope=replace(other_full.scope, store_ids=frozenset({"invisible-other-candidate"})),
    )

    new_bundle = dict(record.bundle)
    if variant == "subject_mismatch":
        new_bundle["identity_boundary"] = {
            "tenant_id": actor.tenant_id,
            "subject_id": "conflicting.subject.id",
        }
    elif variant == "missing_subject":
        new_bundle["identity_boundary"] = {"tenant_id": actor.tenant_id}
    elif variant == "extra_key":
        new_bundle["identity_boundary"] = {
            "tenant_id": actor.tenant_id,
            "subject_id": record.requested_by,
            "extra": "unexpected",
        }
    else:
        new_bundle.pop("identity_boundary", None)

    delivery.engine.execute(
        "UPDATE durable_evidence_bundles SET bundle_json = ? WHERE export_id = ?",
        (json.dumps(new_bundle), record.export_id),
    )
    raw_row = delivery.engine.query_one(
        "SELECT * FROM durable_evidence_bundles WHERE export_id = ?", (record.export_id,)
    )
    updated = attach_retained_evidence_integrity(
        delivery.evidence_store._row_to_record(raw_row),
        sequence=record.sequence,
        previous_hash=record.previous_hash,
    )
    delivery.engine.execute(
        "UPDATE durable_evidence_bundles SET record_hash = ?, governance_hash = ? WHERE export_id = ?",
        (updated.record_hash, updated.governance_hash, record.export_id),
    )
    intent = delivery.store.get("audit.retained_evidence_delivery", record.export_id)
    if isinstance(intent, dict):
        delivery.store.put(
            "audit.retained_evidence_delivery",
            record.export_id,
            {**intent, "record_hash": updated.record_hash},
        )

    reloaded = delivery.evidence_store.get(record.export_id)
    assert reader._classify_record_tenant(reloaded, tenant_id=actor.tenant_id) == (
        "indeterminate",
        True,
    )
    for observer in (full_actor, other_full):
        with pytest.raises(
            SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
        ):
            reader.tenant_retained_ledger(observer, correlation_id=record.correlation_id)

    restricted_view = reader.tenant_retained_ledger(
        restricted_actor, correlation_id=record.correlation_id
    )
    assert restricted_view["tenant_retained_count"] == 0
    assert restricted_view["correlation_match_count"] == 0

    if variant == "stripped_boundary":
        governance(delivery, updated, "purge")
        purged_own = reader.tenant_retained_ledger(
            full_actor, correlation_id=record.correlation_id
        )
        purged_other = reader.tenant_retained_ledger(
            other_full, correlation_id=record.correlation_id
        )
        assert purged_own["tenant_retained_count"] == 1
        assert purged_own["correlation_export_ids"] == [record.export_id]
        assert purged_other["tenant_retained_count"] == 1
        assert purged_other["correlation_export_ids"] == []


def test_round15_reader_classifies_verified_foreign_purged_canonical_with_bad_audit_ts(case, tmp_path):
    """Round-15 Finding 3 reader test: verified purged foreign tombstone -> ('foreign', False); tampered -> ('indeterminate', False)."""
    from modules.listing.domain.models import CandidateSiteDraft, ListingDedupKey
    from modules.opsboard.application.network_listings import NetworkListingService
    from modules.opsboard.application.network_reviews import NetworkReviewService
    from modules.opsboard.audit.application.evidence_general_admission import (
        GeneralDecisionEvidenceSelection,
        GeneralSiteScoreEvidenceAdmission,
    )
    from modules.opsboard.audit.application.evidence_general_retention import (
        GeneralSiteScoreRetainedExport,
    )
    from modules.opsboard.audit.application.evidence_projection import EvidencePolicyScope
    from modules.opsboard.audit.application.sitescore_evidence import (
        SiteScoreCanonicalEvidenceResolver,
        SiteScoreEvidenceSelector,
    )
    from shared.audit.durable_delivery import DurableAuditDelivery
    from shared.audit.retained_delivery import RetainedEvidenceDelivery
    from shared.auth import Principal, Role, Scope
    from shared.domain.models import AddressLocation, CandidateSite, Listing
    from shared.infrastructure.persistence.command_receipts import TenantScopedCommandReceiptStore
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    from shared.infrastructure.persistence.repositories import (
        DurableApprovalRepository,
        DurableDecisionStore,
        DurableListingRepository,
        DurableSiteScoreRepository,
    )
    from shared.workflow.sitescore import DecisionAction, SiteScoreDecisionWorkflow
    from tests.integration._operation_flag_fixtures import (
        SITE_GO_FLAG,
        enable_operation_flag,
        new_operation_flags,
    )
    from tests.unit.test_network_canonical_review_projection import report

    home_service, home_delivery, home_actor, _home_req, sink = setup_general(case, tmp_path)
    engine = home_delivery.engine
    audit = home_delivery.audit_log
    queue = home_delivery.queue
    evidence_store = home_delivery.evidence_store
    foreign_tenant = "foreign-reader-r15-tenant"

    f_store = TenantScopedDocumentStore(SqliteDocumentStore(engine), foreign_tenant)
    f_scores = DurableSiteScoreRepository(f_store)
    f_decisions = DurableDecisionStore(f_store)
    f_workflow = SiteScoreDecisionWorkflow(store=f_decisions, audit_log=audit)
    f_flags, f_queue = new_operation_flags(engine)
    enable_operation_flag(f_flags, key=SITE_GO_FLAG, tenant_id=foreign_tenant, queue=f_queue, audit_log=audit)
    f_review = NetworkReviewService(
        seed_fixtures=False,
        require_canonical=True,
        decision_repository=f_decisions,
        sitescore_repository=f_scores,
        decision_workflow=f_workflow,
        feature_flags=f_flags,
        job_queue=f_queue,
    )
    f_approvals = DurableApprovalRepository(f_store)
    f_workflow._approval_store = f_approvals
    f_listings = DurableListingRepository(f_store)
    f_intake = DurableAssistedIntakeRepository(f_store)
    f_listing = Listing(listing_id="foreign-reader-listing-r15", address_id="foreign-reader-address-r15", tenant_id=foreign_tenant)
    f_address = AddressLocation(address_id="foreign-reader-address-r15", raw_address="foreign recorded address", tenant_id=foreign_tenant)
    f_listings.save_listing(
        f_listing,
        f_address,
        ListingDedupKey("foreign-source", "foreign-property", "foreign address", 0, 0),
    )
    f_candidate = CandidateSite(
        candidate_site_id="foreign-reader-cand-r15",
        listing_id=f_listing.listing_id,
        address_id=f_address.address_id,
        site_status="scored",
    )
    f_listings.save_candidate(
        CandidateSiteDraft(listing=f_listing, address=f_address, candidate_site=f_candidate)
    )
    f_cand_service = NetworkListingService(
        listing_repository=f_listings,
        intake_repository=f_intake,
        seed_fixtures=False,
        tenant_id=foreign_tenant,
    )
    f_cand_service._review_decision_repository = f_decisions
    f_review._candidate_workflow_service = f_cand_service
    f_review._audit_delivery_factory = lambda tenant: DurableAuditDelivery(engine, tenant, queue, sink)
    f_saved = f_scores.save_report(report(candidate_id="foreign-reader-cand-r15"))
    f_dec = f_workflow.open_decision(
        f_saved, created_by="f-maker", tenant_id=foreign_tenant, correlation_id="f-open-r15", verified_creator=True
    )
    f_workflow.submit_for_review(
        f_dec.decision_id, submitted_by="f-maker", correlation_id="f-sub-r15", submission_summary="sub", verified_submitter=True
    )
    f_outcome = f_workflow.decide(
        f_dec.decision_id,
        action=DecisionAction.REJECT,
        actor="f-reviewer",
        reason="foreign decision",
        correlation_id="f-dec-r15",
        network_action="REJECT",
        actor_role_id="siteReviewer",
    )
    f_delivery = RetainedEvidenceDelivery(
        engine=engine, tenant_id=foreign_tenant, queue=queue, evidence_store=evidence_store, audit_log=audit
    )
    f_admission = GeneralSiteScoreEvidenceAdmission(
        SiteScoreCanonicalEvidenceResolver(
            decisions=f_decisions, reports=f_scores, approvals=f_approvals, audit_log=audit, review_owner=f_review
        )
    )
    f_actor = Principal(
        subject_id="foreign.reader.r15",
        roles=frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
        scope=Scope(tenant_id=foreign_tenant, clearance=DataClassification.HIGHLY_RESTRICTED),
    )
    f_sel = SiteScoreEvidenceSelector(f_outcome.decision.decision_id, f_outcome.decision.version)
    f_src = f_admission.source_owner.resolve_source(f_actor, f_sel)
    f_req = GeneralDecisionEvidenceSelection(
        f_sel,
        "foreign export",
        EvidencePolicyScope("json", "authenticated-response", f_src.events[0].occurred_at, f_src.events[-1].occurred_at),
    )
    f_service = GeneralSiteScoreRetainedExport(
        f_admission,
        f_delivery,
        TenantScopedCommandReceiptStore(queue, "sitescore-general-export", transaction_factory=engine.transaction),
    )
    f_res = f_service.export(f_actor, f_req, idempotency_key="f-r15-key", correlation_id="f-r15-corr")
    f_rec = evidence_store.get(f_res["export_id"])
    assert f_rec is not None
    purged = governance(f_delivery, f_rec, "purge")

    engine.execute(
        "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
        ("not-an-iso-timestamp", purged.audit_event_id),
    )
    home_full = replace(
        home_actor, scope=replace(home_actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    home_reader = GeneralSiteScoreRetainedReader(home_service)
    assert home_reader._classify_record_tenant(purged, tenant_id=home_actor.tenant_id) == (
        "foreign",
        False,
    )
    ledger = home_reader.tenant_retained_ledger(home_full, correlation_id="corr-unrelated")
    assert ledger["tenant_retained_count"] == 0
    assert ledger["correlation_match_count"] == 0

    # Own tenant reader still sees indeterminate -> raises 503-equivalent.
    foreign_reader = GeneralSiteScoreRetainedReader(f_service)
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        foreign_reader.tenant_retained_ledger(f_actor, correlation_id="f-r15-corr")

    # Tampering the snapshot anchor immediately flips unrelated tenant back to indeterminate -> fails closed.
    engine.execute(
        "UPDATE durable_audit_events SET event_hash = ? WHERE event_type = ? AND resource = ?",
        ("e" * 64, "audit.evidence.retained_snapshot.v1", f"audit-evidence/{purged.export_id}"),
    )
    assert home_reader._classify_record_tenant(purged, tenant_id=home_actor.tenant_id) == (
        "indeterminate",
        False,
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        home_reader.tenant_retained_ledger(home_full, correlation_id="corr-unrelated")


@pytest.mark.parametrize("tampered_field", ["sink_id", "original_snapshot_sha256"])
def test_round15_reader_rejects_tampered_foreign_intent_binding_and_marks_home_legacy_touch(
    case, tmp_path, tampered_field
):
    """Tightened round-15 checks: intent binding mismatches fail closed; home legacy corrupt ts sets touches_tenant=True."""
    from datetime import UTC, datetime, timedelta

    from modules.listing.domain.models import CandidateSiteDraft, ListingDedupKey
    from modules.opsboard.application.network_listings import NetworkListingService
    from modules.opsboard.application.network_reviews import NetworkReviewService
    from modules.opsboard.audit.application.evidence_general_admission import (
        GeneralDecisionEvidenceSelection,
        GeneralSiteScoreEvidenceAdmission,
    )
    from modules.opsboard.audit.application.evidence_general_retention import (
        GeneralSiteScoreRetainedExport,
    )
    from modules.opsboard.audit.application.evidence_projection import EvidencePolicyScope
    from modules.opsboard.audit.application.sitescore_evidence import (
        SiteScoreCanonicalEvidenceResolver,
        SiteScoreEvidenceSelector,
    )
    from shared.audit.durable_delivery import DurableAuditDelivery
    from shared.audit.events import AuditEvent
    from shared.audit.integrity import sha256_hex
    from shared.audit.persistence import (
        GovernedEvidenceOperation,
        RetainedEvidence,
        tombstone_retained_evidence,
    )
    from shared.audit.retained_delivery import RetainedEvidenceDelivery
    from shared.auth import Principal, Role, Scope
    from shared.domain.models import AddressLocation, CandidateSite, Listing
    from shared.infrastructure.persistence.command_receipts import TenantScopedCommandReceiptStore
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    from shared.infrastructure.persistence.repositories import (
        DurableApprovalRepository,
        DurableDecisionStore,
        DurableListingRepository,
        DurableSiteScoreRepository,
    )
    from shared.workflow.sitescore import DecisionAction, SiteScoreDecisionWorkflow
    from tests.integration._operation_flag_fixtures import (
        SITE_GO_FLAG,
        enable_operation_flag,
        new_operation_flags,
    )
    from tests.unit.test_network_canonical_review_projection import report

    home_service, home_delivery, home_actor, _home_req, sink = setup_general(case, tmp_path)
    engine = home_delivery.engine
    audit = home_delivery.audit_log
    queue = home_delivery.queue
    evidence_store = home_delivery.evidence_store
    foreign_tenant = "foreign-reader-r15-bind-tenant"

    f_store = TenantScopedDocumentStore(SqliteDocumentStore(engine), foreign_tenant)
    f_scores = DurableSiteScoreRepository(f_store)
    f_decisions = DurableDecisionStore(f_store)
    f_workflow = SiteScoreDecisionWorkflow(store=f_decisions, audit_log=audit)
    f_flags, f_queue = new_operation_flags(engine)
    enable_operation_flag(f_flags, key=SITE_GO_FLAG, tenant_id=foreign_tenant, queue=f_queue, audit_log=audit)
    f_review = NetworkReviewService(
        seed_fixtures=False,
        require_canonical=True,
        decision_repository=f_decisions,
        sitescore_repository=f_scores,
        decision_workflow=f_workflow,
        feature_flags=f_flags,
        job_queue=f_queue,
    )
    f_approvals = DurableApprovalRepository(f_store)
    f_workflow._approval_store = f_approvals
    f_listings = DurableListingRepository(f_store)
    f_intake = DurableAssistedIntakeRepository(f_store)
    f_listing = Listing(
        listing_id="foreign-bind-listing-r15",
        address_id="foreign-bind-address-r15",
        tenant_id=foreign_tenant,
    )
    f_address = AddressLocation(
        address_id="foreign-bind-address-r15",
        raw_address="foreign recorded address",
        tenant_id=foreign_tenant,
    )
    f_listings.save_listing(
        f_listing,
        f_address,
        ListingDedupKey("foreign-source", "foreign-property", "foreign address", 0, 0),
    )
    f_candidate = CandidateSite(
        candidate_site_id="foreign-bind-cand-r15",
        listing_id=f_listing.listing_id,
        address_id=f_address.address_id,
        site_status="scored",
    )
    f_listings.save_candidate(
        CandidateSiteDraft(listing=f_listing, address=f_address, candidate_site=f_candidate)
    )
    f_cand_service = NetworkListingService(
        listing_repository=f_listings,
        intake_repository=f_intake,
        seed_fixtures=False,
        tenant_id=foreign_tenant,
    )
    f_cand_service._review_decision_repository = f_decisions
    f_review._candidate_workflow_service = f_cand_service
    f_review._audit_delivery_factory = lambda tenant: DurableAuditDelivery(engine, tenant, queue, sink)
    f_saved = f_scores.save_report(report(candidate_id="foreign-bind-cand-r15"))
    f_dec = f_workflow.open_decision(
        f_saved,
        created_by="f-maker",
        tenant_id=foreign_tenant,
        correlation_id="f-bind-open-r15",
        verified_creator=True,
    )
    f_workflow.submit_for_review(
        f_dec.decision_id,
        submitted_by="f-maker",
        correlation_id="f-bind-sub-r15",
        submission_summary="sub",
        verified_submitter=True,
    )
    f_outcome = f_workflow.decide(
        f_dec.decision_id,
        action=DecisionAction.REJECT,
        actor="f-reviewer",
        reason="foreign decision",
        correlation_id="f-bind-dec-r15",
        network_action="REJECT",
        actor_role_id="siteReviewer",
    )
    f_delivery = RetainedEvidenceDelivery(
        engine=engine,
        tenant_id=foreign_tenant,
        queue=queue,
        evidence_store=evidence_store,
        audit_log=audit,
    )
    f_admission = GeneralSiteScoreEvidenceAdmission(
        SiteScoreCanonicalEvidenceResolver(
            decisions=f_decisions,
            reports=f_scores,
            approvals=f_approvals,
            audit_log=audit,
            review_owner=f_review,
        )
    )
    f_actor = Principal(
        subject_id="foreign.reader.bind.r15",
        roles=frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
        scope=Scope(tenant_id=foreign_tenant, clearance=DataClassification.HIGHLY_RESTRICTED),
    )
    f_sel = SiteScoreEvidenceSelector(f_outcome.decision.decision_id, f_outcome.decision.version)
    f_src = f_admission.source_owner.resolve_source(f_actor, f_sel)
    f_req = GeneralDecisionEvidenceSelection(
        f_sel,
        "foreign export bind",
        EvidencePolicyScope(
            "json",
            "authenticated-response",
            f_src.events[0].occurred_at,
            f_src.events[-1].occurred_at,
        ),
    )
    f_service = GeneralSiteScoreRetainedExport(
        f_admission,
        f_delivery,
        TenantScopedCommandReceiptStore(
            queue, "sitescore-general-export", transaction_factory=engine.transaction
        ),
    )
    f_res = f_service.export(
        f_actor, f_req, idempotency_key=f"f-r15-bind-{tampered_field}", correlation_id=f"f-r15-bind-{tampered_field}"
    )
    f_rec = evidence_store.get(f_res["export_id"])
    assert f_rec is not None
    purged = governance(f_delivery, f_rec, "purge")

    # Tamper foreign delivery intent on the newly tightened binding field.
    intent = f_store.get("audit.retained_evidence_delivery", purged.export_id)
    assert isinstance(intent, dict)
    intent[tampered_field] = "tampered-sink" if tampered_field == "sink_id" else "0" * 64
    f_store.put("audit.retained_evidence_delivery", purged.export_id, intent)

    engine.execute(
        "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
        ("not-an-iso-timestamp", purged.audit_event_id),
    )
    home_full = replace(
        home_actor, scope=replace(home_actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    home_reader = GeneralSiteScoreRetainedReader(home_service)
    assert home_reader._classify_record_tenant(purged, tenant_id=home_actor.tenant_id) == (
        "indeterminate",
        False,
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        home_reader.tenant_retained_ledger(home_full, correlation_id="corr-unrelated")

    # Home legacy purged record with identity_boundary (no tenant_id) and corrupt occurred_at
    # must record touches_tenant=True via the second AuditIntegrityError branch.
    now = datetime.now(UTC)
    leg_export_id = f"evd-r15-home-leg-{tampered_field}"
    leg_checksum = sha256_hex({"legacy": leg_export_id})
    leg_event = audit.record(
        AuditEvent(
            event_id=f"evt-r15-home-leg-{tampered_field}",
            event_type="audit.evidence_export.v1",
            actor=home_actor.subject_id,
            action="export",
            resource=f"audit-evidence/{leg_export_id}",
            outcome="ready",
            correlation_id=f"corr-r15-home-leg-{tampered_field}",
            metadata={
                "identity_boundary": "http-principal:"
                + json.dumps(
                    {"subject_id": home_actor.subject_id, "tenant_id": home_actor.tenant_id},
                    sort_keys=True,
                ),
                "export_id": leg_export_id,
                "purpose": "legacy home test",
                "bundle_checksum": leg_checksum,
                "policy_version": "1",
            },
        )
    )
    leg_rec = RetainedEvidence(
        export_id=leg_export_id,
        program_id="legacy-home-prog-r15",
        purpose="legacy home test",
        requested_by=home_actor.subject_id,
        audit_event_id=leg_event.event_id,
        bundle_checksum=leg_checksum,
        data_classification="confidential",
        sensitive=False,
        export_scope="decision_cards",
        retention_class="confidential_5y",
        retain_until=now + timedelta(days=365),
        generated_at=now,
        period_start=now - timedelta(days=1),
        period_end=now,
        correlation_id=f"corr-r15-home-leg-{tampered_field}",
        bundle={"bundle_checksum": leg_checksum},
    )
    leg_tomb = tombstone_retained_evidence(
        leg_rec,
        context=GovernedEvidenceOperation(
            actor="retention.bot",
            role="retention_manager",
            reason="retention expiry",
            correlation_id=f"corr-purge-{leg_export_id}",
            requested_at=now,
        ),
    )
    engine.execute(
        "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
        ("not-an-iso-timestamp", leg_event.event_id),
    )
    assert home_reader._classify_record_tenant(leg_tomb, tenant_id=home_actor.tenant_id) == (
        "indeterminate",
        True,
    )


def test_round16_postgresql_primary_audit_timestamp_decode_error_isolated_per_tenant(
    case, tmp_path, monkeypatch
):
    """psycopg DataError during TIMESTAMPTZ fetch must isolate to that row/tenant, never 503 unrelated tenants."""
    import psycopg

    from modules.listing.domain.models import CandidateSiteDraft, ListingDedupKey
    from modules.opsboard.application.network_listings import NetworkListingService
    from modules.opsboard.application.network_reviews import NetworkReviewService
    from modules.opsboard.audit.application.evidence_general_admission import (
        GeneralDecisionEvidenceSelection,
        GeneralSiteScoreEvidenceAdmission,
    )
    from modules.opsboard.audit.application.evidence_general_retention import (
        GeneralSiteScoreRetainedExport,
    )
    from modules.opsboard.audit.application.evidence_projection import EvidencePolicyScope
    from modules.opsboard.audit.application.sitescore_evidence import (
        SiteScoreCanonicalEvidenceResolver,
        SiteScoreEvidenceSelector,
    )
    from shared.audit.durable_delivery import DurableAuditDelivery
    from shared.audit.retained_delivery import RetainedEvidenceDelivery
    from shared.auth import Principal, Role, Scope
    from shared.domain.models import AddressLocation, CandidateSite, Listing
    from shared.infrastructure.persistence.command_receipts import TenantScopedCommandReceiptStore
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    from shared.infrastructure.persistence.repositories import (
        DurableApprovalRepository,
        DurableDecisionStore,
        DurableListingRepository,
        DurableSiteScoreRepository,
    )
    from shared.workflow.sitescore import DecisionAction, SiteScoreDecisionWorkflow
    from tests.integration._operation_flag_fixtures import (
        SITE_GO_FLAG,
        enable_operation_flag,
        new_operation_flags,
    )
    from tests.unit.test_network_canonical_review_projection import report

    home_service, home_delivery, home_actor, _home_req, sink = setup_general(case, tmp_path)
    engine = home_delivery.engine
    audit = home_delivery.audit_log
    queue = home_delivery.queue
    evidence_store = home_delivery.evidence_store
    foreign_tenant = "foreign-reader-r16-pg-tenant"

    f_store = TenantScopedDocumentStore(SqliteDocumentStore(engine), foreign_tenant)
    f_scores = DurableSiteScoreRepository(f_store)
    f_decisions = DurableDecisionStore(f_store)
    f_workflow = SiteScoreDecisionWorkflow(store=f_decisions, audit_log=audit)
    f_flags, f_queue = new_operation_flags(engine)
    enable_operation_flag(f_flags, key=SITE_GO_FLAG, tenant_id=foreign_tenant, queue=f_queue, audit_log=audit)
    f_review = NetworkReviewService(
        seed_fixtures=False,
        require_canonical=True,
        decision_repository=f_decisions,
        sitescore_repository=f_scores,
        decision_workflow=f_workflow,
        feature_flags=f_flags,
        job_queue=f_queue,
    )
    f_approvals = DurableApprovalRepository(f_store)
    f_workflow._approval_store = f_approvals
    f_listings = DurableListingRepository(f_store)
    f_intake = DurableAssistedIntakeRepository(f_store)
    f_listing = Listing(
        listing_id="foreign-reader-listing-r16",
        address_id="foreign-reader-address-r16",
        tenant_id=foreign_tenant,
    )
    f_address = AddressLocation(
        address_id="foreign-reader-address-r16",
        raw_address="foreign recorded address",
        tenant_id=foreign_tenant,
    )
    f_listings.save_listing(
        f_listing,
        f_address,
        ListingDedupKey("foreign-source", "foreign-property", "foreign address", 0, 0),
    )
    f_candidate = CandidateSite(
        candidate_site_id="foreign-reader-cand-r16",
        listing_id=f_listing.listing_id,
        address_id=f_address.address_id,
        site_status="scored",
    )
    f_listings.save_candidate(
        CandidateSiteDraft(listing=f_listing, address=f_address, candidate_site=f_candidate)
    )
    f_cand_service = NetworkListingService(
        listing_repository=f_listings,
        intake_repository=f_intake,
        seed_fixtures=False,
        tenant_id=foreign_tenant,
    )
    f_cand_service._review_decision_repository = f_decisions
    f_review._candidate_workflow_service = f_cand_service
    f_review._audit_delivery_factory = lambda tenant: DurableAuditDelivery(engine, tenant, queue, sink)
    f_saved = f_scores.save_report(report(candidate_id="foreign-reader-cand-r16"))
    f_dec = f_workflow.open_decision(
        f_saved,
        created_by="f-maker",
        tenant_id=foreign_tenant,
        correlation_id="f-open-r16",
        verified_creator=True,
    )
    f_workflow.submit_for_review(
        f_dec.decision_id,
        submitted_by="f-maker",
        correlation_id="f-sub-r16",
        submission_summary="sub",
        verified_submitter=True,
    )
    f_outcome = f_workflow.decide(
        f_dec.decision_id,
        action=DecisionAction.REJECT,
        actor="f-reviewer",
        reason="foreign decision",
        correlation_id="f-dec-r16",
        network_action="REJECT",
        actor_role_id="siteReviewer",
    )
    f_delivery = RetainedEvidenceDelivery(
        engine=engine,
        tenant_id=foreign_tenant,
        queue=queue,
        evidence_store=evidence_store,
        audit_log=audit,
    )
    f_admission = GeneralSiteScoreEvidenceAdmission(
        SiteScoreCanonicalEvidenceResolver(
            decisions=f_decisions,
            reports=f_scores,
            approvals=f_approvals,
            audit_log=audit,
            review_owner=f_review,
        )
    )
    f_actor = Principal(
        subject_id="foreign.reader.r16",
        roles=frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
        scope=Scope(tenant_id=foreign_tenant, clearance=DataClassification.HIGHLY_RESTRICTED),
    )
    f_sel = SiteScoreEvidenceSelector(f_outcome.decision.decision_id, f_outcome.decision.version)
    f_src = f_admission.source_owner.resolve_source(f_actor, f_sel)
    f_req = GeneralDecisionEvidenceSelection(
        f_sel,
        "foreign export r16",
        EvidencePolicyScope(
            "json",
            "authenticated-response",
            f_src.events[0].occurred_at,
            f_src.events[-1].occurred_at,
        ),
    )
    f_service = GeneralSiteScoreRetainedExport(
        f_admission,
        f_delivery,
        TenantScopedCommandReceiptStore(
            queue, "sitescore-general-export", transaction_factory=engine.transaction
        ),
    )
    f_res = f_service.export(f_actor, f_req, idempotency_key="f-r16-key", correlation_id="f-r16-corr")
    f_rec = evidence_store.get(f_res["export_id"])
    assert f_rec is not None
    purged = governance(f_delivery, f_rec, "purge")

    real_query_one = engine.query_one
    fault_mode = {"exc": psycopg.DataError("timestamp too large (after year 10K): 'infinity'")}

    def _pg_fetch_fault(sql: str, params=()):
        if (
            "SELECT * FROM durable_audit_events WHERE event_id =" in sql
            and params
            and params[0] == purged.audit_event_id
        ):
            raise fault_mode["exc"]
        return real_query_one(sql, params)

    monkeypatch.setattr(engine, "query_one", _pg_fetch_fault)

    home_full = replace(
        home_actor, scope=replace(home_actor.scope, clearance=DataClassification.HIGHLY_RESTRICTED)
    )
    home_reader = GeneralSiteScoreRetainedReader(home_service)
    assert home_reader._classify_record_tenant(purged, tenant_id=home_actor.tenant_id) == (
        "foreign",
        False,
    )
    ledger = home_reader.tenant_retained_ledger(home_full, correlation_id="corr-unrelated")
    assert ledger["tenant_retained_count"] == 0
    assert ledger["correlation_match_count"] == 0

    # Own tenant full observer still sees indeterminate -> fails closed.
    foreign_reader = GeneralSiteScoreRetainedReader(f_service)
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        foreign_reader.tenant_retained_ledger(f_actor, correlation_id="f-r16-corr")

    # Own tenant restricted observer stays readable with zero counts (no existence oracle).
    f_restricted = replace(
        f_actor,
        scope=replace(f_actor.scope, brand_ids=("other-brand",)),
    )
    r_ledger = foreign_reader.tenant_retained_ledger(f_restricted, correlation_id="f-r16-corr")
    assert r_ledger["tenant_retained_count"] == 0
    assert r_ledger["correlation_match_count"] == 0

    # True connection/query failure MUST still raise AUDIT_UNAVAILABLE for BOTH tenants.
    fault_mode["exc"] = psycopg.OperationalError("server closed the connection unexpectedly")
    for reader, principal, corr in (
        (home_reader, home_full, "corr-unrelated"),
        (foreign_reader, f_actor, "f-r16-corr"),
    ):
        with pytest.raises(
            SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
        ):
            reader.tenant_retained_ledger(principal, correlation_id=corr)

    # Restore DataError and tamper snapshot anchor -> fails closed as indeterminate for unrelated home tenant.
    fault_mode["exc"] = psycopg.DataError("timestamp too large (after year 10K): 'infinity'")
    engine.execute(
        "UPDATE durable_audit_events SET event_hash = ? WHERE event_type = ? AND resource = ?",
        ("e" * 64, "audit.evidence.retained_snapshot.v1", f"audit-evidence/{purged.export_id}"),
    )
    assert home_reader._classify_record_tenant(purged, tenant_id=home_actor.tenant_id) == (
        "indeterminate",
        False,
    )
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE"
    ):
        home_reader.tenant_retained_ledger(home_full, correlation_id="corr-unrelated")


def test_round16_postgres_engine_query_one_data_error_and_operational_error():
    """Exercise real PostgresEngine.query_one fetch seam with psycopg DataError vs OperationalError."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    import psycopg

    from shared.audit.integrity import AuditIntegrityError
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    fetch_exc = {"exc": psycopg.DataError("timestamp too large (after year 10K): 'infinity'")}

    class _FakeCursor:
        rowcount = 1

        def fetchone(self):
            raise fetch_exc["exc"]

        def fetchall(self):
            raise fetch_exc["exc"]

    class _FakeTx:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class _FakeConn:
        def transaction(self):
            return _FakeTx()

        def execute(self, sql, params=()):
            if "SET LOCAL search_path" in sql or "to_regclass" in sql or "pg_attribute" in sql:
                return SimpleNamespace(rowcount=0, fetchone=lambda: None, fetchall=lambda: [])
            return _FakeCursor()

    class _FakePool:
        @contextmanager
        def connection(self):
            yield _FakeConn()

        def close(self):
            return None

    pg_engine = PostgresEngine(
        "postgresql://user:pass@localhost/db",
        pool=_FakePool(),
        bootstrap=False,
        validate_schema=False,
    )
    pg_audit = DurableAuditLog(pg_engine)
    fake_service = SimpleNamespace(
        engine=pg_engine,
        delivery=SimpleNamespace(audit_log=pg_audit),
    )
    reader = object.__new__(GeneralSiteScoreRetainedReader)
    reader.service = fake_service

    # psycopg DataError on fetchone -> single-row AuditIntegrityError (never 503 AUDIT_UNAVAILABLE).
    with pytest.raises(AuditIntegrityError):
        reader._load_verified_audit_event_by_id("evt-pg-overflow")
    with pytest.raises(AuditIntegrityError):
        reader._get_verified_audit_event_for_tenant("evt-pg-overflow", tenant_id="tenant-a")

    # psycopg OperationalError on fetchone -> dependency outage (503 AUDIT_UNAVAILABLE).
    fetch_exc["exc"] = psycopg.OperationalError("connection lost")
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
    ):
        reader._load_verified_audit_event_by_id("evt-pg-down")
    with pytest.raises(
        SiteScoreEvidenceUnavailable, match="CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE"
    ):
        reader._get_verified_audit_event_for_tenant("evt-pg-down", tenant_id="tenant-a")
