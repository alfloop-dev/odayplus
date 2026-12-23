"""Actual route/HMAC/SQLite/LocalWORM controls; no production credentials/UAT."""
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routes.audit import create_audit_router
from modules.opsboard.auth import (
    AuthBoundaryConfig,
    AuthenticationBoundary,
    SigningKey,
    encode_compact_jwt,
)
from shared.audit.integrity import sha256_hex
from shared.auth import Role
from tests.integration.test_audit_retained_backlog_lifecycle import governance
from tests.integration.test_audit_sitescore_evidence_resolver import case as case
from tests.integration.test_audit_sitescore_general_retention import setup_general


def client_parts(case, tmp_path, monkeypatch, *, owner=True):
    parts = setup_general(case, tmp_path)
    service, delivery, actor, selection, _sink = parts
    key = SigningKey(kid="owned-general-http", algorithm="HS256", secret=b"engineering-general-http-only-key")
    mapping = {actor.subject_id: {"roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
        "scope": {"tenant_id": actor.tenant_id}}}
    boundary = AuthenticationBoundary(AuthBoundaryConfig(issuer="https://general-http.invalid",
        audiences=frozenset({"owned-audit-api"}), signing_keys={key.kid: key}, principal_mappings=mapping))
    now = datetime.now(UTC)
    token = encode_compact_jwt({"sub": actor.subject_id, "iss": "https://general-http.invalid",
        "aud": "owned-audit-api", "iat": now.timestamp(),
        "exp": (now + timedelta(minutes=5)).timestamp()}, key)
    app = FastAPI()
    @app.middleware("http")
    async def correlation(request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "owned-general-http-cid")
        return await call_next(request)
    app.include_router(create_audit_router(audit_log=delivery.audit_log,
        evidence_store=delivery.evidence_store, boundary=boundary,
        canonical_service_for_tenant=(lambda tenant: service) if owner else None))
    client = TestClient(app, headers={"Authorization": "Bearer " + token,
        "Idempotency-Key": "owned-general-http-key"})
    body = {"decision_id": selection.selector.decision_id,
        "expected_decision_version": selection.selector.expected_decision_version,
        "sections": list(selection.selector.sections), "reason": "Inspect actual recorded decision",
        "from_time": selection.scope.period_start.isoformat(), "to_time": selection.scope.period_end.isoformat(),
        "format": "json"}
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    return client, parts, body, mapping


def export_events(delivery):
    return [delivery.audit_log._row_to_event(row) for row in delivery.engine.query(
        "SELECT * FROM durable_audit_events WHERE event_type = ?", ("audit.evidence_export.v1",))]


def test_real_general_HTTP_export_replay_pending_then_actual_current_JSON_download(case, tmp_path, monkeypatch):
    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    _service, delivery, actor, _selection, _sink = parts
    created = client.post("/audit/evidence/export", json=body)
    assert created.status_code == 201
    result = created.json()
    assert result["external_acknowledged"] is False and result["download_ready"] is False
    history = client.get("/audit/evidence/exports")
    assert history.status_code == 200 and history.json()["exports"][0]["delivery_status"] == "pending"
    pending = client.get(f"/audit/evidence/exports/{result['export_id']}/download", params={"format": "json"})
    assert pending.status_code == 503 and "retained_external_delivery_pending" in pending.json()["detail"]
    replay = client.post("/audit/evidence/export", json=body)
    assert replay.status_code == 201 and replay.json()["replayed"] is True
    assert replay.json()["export_id"] == result["export_id"]
    assert len(export_events(delivery)) == 1
    record = delivery.evidence_store.get(result["export_id"])
    delivery.deliver(delivery.queue.get_by_idempotency_key(delivery._key(record.export_id)))
    response = client.get(f"/audit/evidence/exports/{record.export_id}/download", params={"format": "json"},
        headers={"x-correlation-id": "owned-download-cid"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("application/json")
    assert hashlib.sha256(response.content).hexdigest() == response.headers["x-artifact-sha256"]
    assert response.json() == record.bundle["document"]
    assert response.headers["cache-control"] == "private, no-store"
    assert "bundle" not in response.json() and "admission_records" not in response.json()
    assert actor.subject_id not in response.text
    full = client.get(f"/audit/evidence/exports/{record.export_id}")
    assert full.status_code == 200 and full.content == response.content
    events = [delivery.audit_log._row_to_event(row) for row in delivery.engine.query(
        "SELECT * FROM durable_audit_events WHERE event_type = ?", ("audit.evidence_download.v1",))]
    assert len(events) == 2 and any(event.correlation_id == "owned-download-cid" for event in events)
    assert all(event.actor == actor.subject_id and event.action == "export" for event in events)


@pytest.mark.parametrize("claim,value", [("requested_by", "spoofed"), ("data_classification", "public"),
    ("authorization_id", "caller-claims-approved"), ("retention_days", 1), ("decision_cards", [{}])])
def test_canonical_HTTP_forbids_body_authority_fields_and_cannot_write(case, tmp_path, monkeypatch, claim, value):
    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    before = len(parts[1].evidence_store.list_all())
    response = client.post("/audit/evidence/export", json={**body, claim: value})
    assert response.status_code == 422
    assert len(parts[1].evidence_store.list_all()) == before and export_events(parts[1]) == []


@pytest.mark.parametrize("failure", ["reason", "key", "format", "version", "owner"])
def test_missing_general_required_input_or_owner_is_not_export_success(case, tmp_path, monkeypatch, failure):
    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch, owner=failure != "owner")
    if failure == "reason":
        body["reason"] = " "
    elif failure == "key":
        client.headers.pop("idempotency-key")
    elif failure == "format":
        body["format"] = "pdf"
    elif failure == "version":
        body["expected_decision_version"] = True
    response = client.post("/audit/evidence/export", json=body)
    assert response.status_code == (503 if failure == "owner" else 422)
    assert parts[1].evidence_store.list_all() == [] and export_events(parts[1]) == []


def test_current_permission_revocation_denies_retained_HTTP_content_but_does_not_rewrite_original_export(case, tmp_path, monkeypatch):
    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    created = client.post("/audit/evidence/export", json=body)
    assert created.status_code == 201
    delivery, actor = parts[1], parts[2]
    record = delivery.evidence_store.get(created.json()["export_id"])
    delivery.deliver(delivery.queue.get_by_idempotency_key(delivery._key(record.export_id)))
    mapping[actor.subject_id]["roles"] = [Role.SITE_REVIEWER.value]
    response = client.get(f"/audit/evidence/exports/{record.export_id}/download", params={"format": "json"})
    assert response.status_code == 403
    assert delivery.evidence_store.get(record.export_id) == record and len(export_events(delivery)) == 1
    assert delivery.engine.query("SELECT * FROM durable_audit_events WHERE event_type = ?",
        ("audit.evidence_download.v1",)) == []


@pytest.mark.parametrize("format,media,extension,audited_format", [
    ("json", "application/json", "json", "json"),
    ("csv", "application/zip", "zip", "csv"),
    ("zip", "application/zip", "zip", "csv"),
    ("pdf", "application/pdf", "pdf", "pdf"),
])
def test_current_HTTP_returns_real_selected_artifact_and_audits_exact_response_bytes(
        case, tmp_path, monkeypatch, format, media, extension, audited_format):
    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    delivery, actor = parts[1], parts[2]
    created = client.post("/audit/evidence/export", json=body)
    assert created.status_code == 201
    record = delivery.evidence_store.get(created.json()["export_id"])
    delivery.deliver(delivery.queue.get_by_idempotency_key(delivery._key(record.export_id)))
    before_record = delivery.evidence_store.get(record.export_id)
    response = client.get(f"/audit/evidence/exports/{record.export_id}/download",
        params={"format": format}, headers={"x-correlation-id": "owned-selected-format-cid"})
    assert response.status_code == 200 and response.headers["content-type"].startswith(media)
    digest = hashlib.sha256(response.content).hexdigest()
    assert digest == response.headers["x-artifact-sha256"]
    assert response.headers["content-disposition"] == f'attachment; filename="audit-evidence.{extension}"'
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    if audited_format == "json":
        assert response.json() == record.bundle["document"]
    elif audited_format == "csv":
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.testzip() is None
            assert set(archive.namelist()) == {"canonical-evidence.json", "decision-log.csv", "audit.csv", "manifest.json"}
            assert json.loads(archive.read("canonical-evidence.json")) == record.bundle["document"]
            manifest = json.loads(archive.read("manifest.json"))
            for item in manifest["files"]:
                data = archive.read(item["path"])
                assert len(data) == item["bytes"] and hashlib.sha256(data).hexdigest() == item["sha256"]
    else:
        from pypdf import PdfReader
        pdf = PdfReader(io.BytesIO(response.content))
        assert response.content.startswith(b"%PDF-") and len(pdf.pages) > 0
        assert "Reference coverage only" in "".join(page.extract_text() for page in pdf.pages)
    events = [delivery.audit_log._row_to_event(row) for row in delivery.engine.query(
        "SELECT * FROM durable_audit_events WHERE event_type = ?", ("audit.evidence_download.v1",))]
    assert len(events) == 1
    event = events[0]
    assert event.actor == actor.subject_id and event.action == "export"
    assert event.correlation_id == "owned-selected-format-cid"
    assert event.metadata["format"] == audited_format
    assert event.metadata["artifact_sha256"] == digest
    assert event.metadata["artifact_bytes"] == len(response.content)
    assert event.metadata["canonical_json_sha256"] == sha256_hex(record.bundle["document"])
    assert event.metadata["retained_canonical_json_external_acknowledged"] is True
    assert "external_acknowledged" not in event.metadata
    assert event.metadata["generated_artifact_external_acknowledged"] is False
    assert event.metadata["retained_ack_scope"] == "original_retained_record_snapshot_including_canonical_json"
    assert event.metadata["retained_canonical_json_snapshot_checksum"] == delivery.store.get(
        "audit.retained_evidence_delivery", record.export_id)["receipt"]["checksum"]
    assert delivery.evidence_store.get(record.export_id) == before_record
    assert len(export_events(delivery)) == 1


@pytest.mark.parametrize("format", ["json", "csv", "pdf"])
@pytest.mark.parametrize("state", ["pending", "revoked", "purged"])
def test_all_current_HTTP_formats_recheck_pending_authority_and_purge_without_response_audit(
        case, tmp_path, monkeypatch, format, state):
    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    delivery, actor = parts[1], parts[2]
    created = client.post("/audit/evidence/export", json=body)
    assert created.status_code == 201
    record = delivery.evidence_store.get(created.json()["export_id"])
    if state != "pending":
        delivery.deliver(delivery.queue.get_by_idempotency_key(delivery._key(record.export_id)))
    if state == "revoked":
        mapping[actor.subject_id]["roles"] = [Role.SITE_REVIEWER.value]
    elif state == "purged":
        governance(delivery, record, "purge")
    before = delivery.evidence_store.get(record.export_id)
    response = client.get(f"/audit/evidence/exports/{record.export_id}/download", params={"format": format})
    assert response.status_code == {"pending": 503, "revoked": 403, "purged": 410}[state]
    assert delivery.evidence_store.get(record.export_id) == before
    assert delivery.engine.query("SELECT * FROM durable_audit_events WHERE event_type = ?",
        ("audit.evidence_download.v1",)) == []
    assert len(export_events(delivery)) == 1


@pytest.mark.parametrize("format", ["json", "csv", "pdf"])
def test_held_current_HTTP_artifact_keeps_original_external_ack_and_retained_bytes(
        case, tmp_path, monkeypatch, format):
    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    delivery = parts[1]
    created = client.post("/audit/evidence/export", json=body)
    assert created.status_code == 201
    record = delivery.evidence_store.get(created.json()["export_id"])
    receipt = delivery.deliver(delivery.queue.get_by_idempotency_key(delivery._key(record.export_id)))
    held = governance(delivery, record, "hold")
    response = client.get(f"/audit/evidence/exports/{record.export_id}/download", params={"format": format})
    assert response.status_code == 200
    assert delivery.evidence_store.get(record.export_id) == held
    assert held.bundle == record.bundle and held.governance_hash != record.governance_hash
    assert delivery.store.get("audit.retained_evidence_delivery", record.export_id)["receipt"] == receipt
    events = [delivery.audit_log._row_to_event(row) for row in delivery.engine.query(
        "SELECT * FROM durable_audit_events WHERE event_type = ?", ("audit.evidence_download.v1",))]
    assert len(events) == 1 and events[0].metadata["retained_snapshot_checksum"] == receipt["checksum"]



def test_actual_current_source_choices_and_safe_preview_are_read_only_not_retained_or_acknowledged(
        case, tmp_path, monkeypatch):
    from tests.integration.test_audit_sitescore_retained_transaction import all_rows
    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    delivery, actor = parts[1], parts[2]
    before = all_rows(delivery.engine)
    before_outbox = [tuple(row) for row in delivery.engine.query("SELECT * FROM durable_outbox_events ORDER BY event_id")]
    choices = client.get("/audit/evidence/sources")
    assert choices.status_code == 200
    rows = choices.json()["sources"]
    assert len(rows) == 1 and rows[0]["decision_id"] == body["decision_id"]
    assert rows[0]["decision_version"] == body["expected_decision_version"]
    assert choices.json()["supported_modules"] == ["SiteScore"]
    assert choices.json()["supported_sections"] == ["decision_log", "audit"]
    preview = client.post("/audit/evidence/preview", json=body)
    assert preview.status_code == 200
    result = preview.json()
    assert result["retained"] is False and result["external_acknowledged"] is False
    assert result["decision_id"] == body["decision_id"] and result["decision_version"] == body["expected_decision_version"]
    assert result["reason"] == body["reason"] and result["classification"] == "CONFIDENTIAL"
    assert sha256_hex(result["document"]) == result["artifact_sha256"]
    assert result["document"]["limits"]["content"] == "recorded_decision_and_audit_references_only"
    assert actor.subject_id not in preview.text
    _assert_preview_only_appends_actual_authorization(delivery, actor, before, before_outbox,
        expected_outcomes=("allow", "allow"))
    assert delivery.evidence_store.list_all() == []


@pytest.mark.parametrize("change", ["role", "version", "reason", "body_authority"])
def test_preview_rechecks_current_authority_version_and_real_reason_without_write(
        case, tmp_path, monkeypatch, change):
    from tests.integration.test_audit_sitescore_retained_transaction import all_rows
    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    delivery, actor = parts[1], parts[2]
    if change == "role":
        mapping[actor.subject_id]["roles"] = [Role.SITE_REVIEWER.value]
    elif change == "version":
        body["expected_decision_version"] += 1
    elif change == "reason":
        body["reason"] = " "
    else:
        body["authorized_by"] = "caller-is-not-authority"
    before = all_rows(delivery.engine)
    before_outbox = [tuple(row) for row in delivery.engine.query("SELECT * FROM durable_outbox_events ORDER BY event_id")]
    response = client.post("/audit/evidence/preview", json=body)
    assert response.status_code == {"role": 403, "version": 503, "reason": 422, "body_authority": 422}[change]
    _assert_preview_only_appends_actual_authorization(delivery, actor, before, before_outbox,
        expected_outcomes=("deny",) if change == "role" else ("allow",))
    if change == "role":
        assert client.get("/audit/evidence/sources").status_code == 403
        _assert_preview_only_appends_actual_authorization(delivery, actor, before, before_outbox,
            expected_outcomes=("deny", "deny"))


@pytest.mark.parametrize("format", ["json", "csv", "pdf", "full"])
@pytest.mark.parametrize("state", ["unknown", "foreign_same_subject", "corrupt_unverified"])
def test_unknown_foreign_same_subject_and_unverified_corrupt_HTTP_ids_have_one_404_before_facts(
        case, tmp_path, monkeypatch, format, state):
    from dataclasses import replace

    from shared.audit.persistence import (
        attach_retained_evidence_integrity,
        verify_retained_evidence,
    )

    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    delivery, actor = parts[1], parts[2]
    created = client.post("/audit/evidence/export", json=body)
    assert created.status_code == 201
    record = delivery.evidence_store.get(created.json()["export_id"])
    export_id = record.export_id
    if state == "unknown":
        export_id = "owned-absent-retained-reference"
    elif state == "foreign_same_subject":
        # Explicit historical foreign-row injection, not a fake policy grant:
        # the record is internally intact but its tenant differs, with the SAME
        # actual subject. It must be rejected before current-tenant intent lookup.
        foreign = replace(record, bundle={**record.bundle,
            "identity_boundary": {"tenant_id": "owned-foreign-tenant", "subject_id": actor.subject_id}})
        foreign = attach_retained_evidence_integrity(foreign,
            sequence=record.sequence, previous_hash=record.previous_hash)
        verify_retained_evidence(foreign)
        delivery.engine.execute("UPDATE durable_evidence_bundles SET bundle_json = ?, record_hash = ?, "
            "governance_hash = ? WHERE export_id = ?",
            (json.dumps(foreign.bundle), foreign.record_hash, foreign.governance_hash, record.export_id))
        assert delivery.evidence_store.get(export_id).requested_by == actor.subject_id
    else:
        # The real durable get verifies integrity and raises before ownership
        # can be established. That exception must not become an existence oracle.
        delivery.engine.execute("UPDATE durable_evidence_bundles SET record_hash = ? WHERE export_id = ?",
            ("0" * 64, record.export_id))
    before_records = [dict(row) for row in delivery.engine.query("SELECT * FROM durable_evidence_bundles")]
    before_audit = [dict(row) for row in delivery.engine.query("SELECT * FROM durable_audit_events")]
    observed = {"facts": 0, "sink": 0}
    def forbidden_facts(*args, **kwargs):
        observed["facts"] += 1
        raise AssertionError("Unverified owner reached retained facts")
    def forbidden_sink(*args, **kwargs):
        observed["sink"] += 1
        raise AssertionError("Unverified owner reached external sink")
    monkeypatch.setattr(delivery, "_facts", forbidden_facts)
    monkeypatch.setattr(delivery.sink, "lookup_retained_evidence", forbidden_sink)
    response = (client.get(f"/audit/evidence/exports/{export_id}") if format == "full" else
        client.get(f"/audit/evidence/exports/{export_id}/download", params={"format": format}))
    assert response.status_code == 404
    assert response.json() == {"detail": "retained evidence source not available"}
    assert observed == {"facts": 0, "sink": 0}
    assert [dict(row) for row in delivery.engine.query("SELECT * FROM durable_evidence_bundles")] == before_records
    _assert_existing_audit_and_only_actual_export_authorization(delivery, actor, before_audit)
    assert len(export_events(delivery)) == 1


@pytest.mark.parametrize("format", ["json", "csv", "pdf", "full"])
def test_current_verified_owner_corrupt_external_ack_remains_failclosed_without_download_audit(
        case, tmp_path, monkeypatch, format):
    from shared.audit.retained_delivery import COLLECTION

    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    delivery, actor = parts[1], parts[2]
    created = client.post("/audit/evidence/export", json=body)
    assert created.status_code == 201
    record = delivery.evidence_store.get(created.json()["export_id"])
    delivery.deliver(delivery.queue.get_by_idempotency_key(delivery._key(record.export_id)))
    assert record.bundle["identity_boundary"] == {"tenant_id": actor.tenant_id, "subject_id": actor.subject_id}
    intent = delivery.store.get(COLLECTION, record.export_id)
    broken = {**intent, "receipt": {**intent["receipt"], "checksum": "0" * 64}}
    delivery.store.put(COLLECTION, record.export_id, broken)
    before_audit = [dict(row) for row in delivery.engine.query("SELECT * FROM durable_audit_events")]
    response = (client.get(f"/audit/evidence/exports/{record.export_id}") if format == "full" else
        client.get(f"/audit/evidence/exports/{record.export_id}/download", params={"format": format}))
    assert response.status_code == 503
    assert response.json() == {"detail": "CANONICAL_EVIDENCE_INPUT_REQUIRED"}
    assert delivery.evidence_store.get(record.export_id) == record
    assert delivery.store.get(COLLECTION, record.export_id) == broken
    _assert_existing_audit_and_only_actual_export_authorization(delivery, actor, before_audit)
    assert len(export_events(delivery)) == 1


def _assert_existing_audit_and_only_actual_export_authorization(delivery, actor, before):
    # HTTP type-level authorization is truthfully audited even when the later
    # retained-object read is denied. No new evidence export/download is allowed.
    after = [dict(row) for row in delivery.engine.query("SELECT * FROM durable_audit_events")]
    before_by_id = {row["event_id"]: row for row in before}
    assert {row["event_id"]: row for row in after if row["event_id"] in before_by_id} == before_by_id
    added = [delivery.audit_log._row_to_event(row) for row in after if row["event_id"] not in before_by_id]
    assert len(added) == 1
    event = added[0]
    assert event.event_type == "security.authorization"
    assert event.actor == actor.subject_id and event.resource == "audit" and event.action == "export"
    assert event.outcome == "allow" and event.metadata["tenant_id"] == actor.tenant_id
    assert event.correlation_id == "owned-general-http-cid"


def _assert_preview_only_appends_actual_authorization(delivery, actor, before, before_outbox, *, expected_outcomes):
    from tests.integration.test_audit_sitescore_retained_transaction import all_rows

    after = all_rows(delivery.engine)
    assert set(after) == set(before)
    for table in before:
        if table != "durable_audit_events":
            assert after[table] == before[table]
    assert [tuple(row) for row in delivery.engine.query(
        "SELECT * FROM durable_outbox_events ORDER BY event_id")] == before_outbox
    # Preserve all original raw audit rows; only the precise original Auth005
    # security records may append. Never suppress or replace production audit.
    previous = before["durable_audit_events"]
    current = after["durable_audit_events"]
    assert all(row in current for row in previous)
    added = [delivery.audit_log._row_to_event(row) for row in delivery.engine.query(
        "SELECT * FROM durable_audit_events ORDER BY sequence") if tuple(row) not in previous]
    assert len(current) == len(previous) + len(expected_outcomes)
    assert len(added) == len(expected_outcomes)
    assert tuple(event.outcome for event in added) == expected_outcomes
    for event in added:
        assert event.event_type == "security.authorization"
        assert event.actor == actor.subject_id and event.resource == "audit" and event.action == "export"
        assert event.metadata["tenant_id"] == actor.tenant_id
        assert event.correlation_id == "owned-general-http-cid"
        assert isinstance(event.metadata["reason"], str) and event.metadata["reason"]
    delivery.audit_log.verify_chain().raise_for_tamper()


def test_canonical_evidence_ledger_http_scope_and_authz(case, tmp_path, monkeypatch):
    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    _service, delivery, actor, _selection, _sink = parts
    empty_ledger = client.get("/audit/evidence/ledger")
    assert empty_ledger.status_code == 200
    assert empty_ledger.json()["tenant_id"] == actor.tenant_id
    assert empty_ledger.json()["tenant_retained_count"] == 0
    assert len(empty_ledger.json()["tenant_retained_digest"]) == 64
    assert empty_ledger.json()["correlation_match_count"] is None
    assert empty_ledger.json()["correlation_export_ids"] == []
    assert empty_ledger.json()["observer_coverage"] == {
        "effective_classification": "CONFIDENTIAL",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": False,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": False,
    }

    created = client.post(
        "/audit/evidence/export",
        json=body,
        headers={"x-correlation-id": "corr-ledger-created"},
    )
    assert created.status_code == 201
    export_id = created.json()["export_id"]

    matched = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-ledger-created"}
    )
    assert matched.status_code == 200
    assert matched.json()["tenant_retained_count"] == 1
    assert matched.json()["correlation_match_count"] == 1
    assert matched.json()["correlation_export_ids"] == [export_id]
    assert matched.json()["tenant_retained_digest"] != empty_ledger.json()["tenant_retained_digest"]

    blank = client.get("/audit/evidence/ledger", params={"correlation_id": "   "})
    assert blank.status_code == 422

    for denied_roles in (
        [Role.OPERATIONS_MANAGER.value],
        [Role.EXECUTIVE.value],
        [Role.SITE_REVIEWER.value],
    ):
        mapping[actor.subject_id]["roles"] = denied_roles
        denied = client.get("/audit/evidence/ledger")
        assert denied.status_code == 403, denied_roles

    for bare_roles in ([Role.AUDITOR.value], [Role.COMPLIANCE_OFFICER.value]):
        mapping[actor.subject_id]["roles"] = bare_roles
        denied = client.get("/audit/evidence/ledger")
        assert denied.status_code == 404, bare_roles

    mapping[actor.subject_id]["roles"] = [Role.AUDITOR.value, Role.SITE_REVIEWER.value]
    for restricted_scope in (
        {"tenant_id": actor.tenant_id, "modules": ["sitescore"]},
        {"tenant_id": actor.tenant_id, "modules": ["operator_console"]},
        {"tenant_id": actor.tenant_id, "clearance": "internal"},
    ):
        mapping[actor.subject_id]["scope"] = restricted_scope
        denied = client.get("/audit/evidence/ledger")
        assert denied.status_code == 404, restricted_scope

    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "store_ids": ["not-this-candidate"],
    }
    scoped_empty = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-ledger-created"}
    )
    assert scoped_empty.status_code == 200
    assert scoped_empty.json()["tenant_retained_count"] == 0
    assert scoped_empty.json()["correlation_match_count"] == 0
    assert scoped_empty.json()["correlation_export_ids"] == []
    assert scoped_empty.json()["observer_coverage"] == {
        "effective_classification": "CONFIDENTIAL",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": False,
        "candidate_scope": "restricted",
        "restricted_candidate_axes": ["store_ids"],
        "covers_all_candidates": False,
        "complete": False,
    }

    # Restore full authorized scope and verify another subject's export on the same
    # candidate is counted without disclosing its export_id.
    from uuid import uuid4

    from shared.audit.persistence import RetainedEvidence

    mapping[actor.subject_id]["scope"] = {"tenant_id": actor.tenant_id}
    other_id = f"evd-http-other-subject-{uuid4().hex[:8]}"
    other_checksum = sha256_hex({"export_id": other_id})
    home_record = delivery.evidence_store.get(export_id)
    now = datetime.now(UTC)
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=other_id,
            program_id=home_record.program_id,
            purpose="other subject export on authorized candidate",
            requested_by="other.authorized.exporter",
            audit_event_id="",
            bundle_checksum=other_checksum,
            data_classification="confidential",
            sensitive=False,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id="corr-ledger-other-subject",
            bundle={
                "identity_boundary": {
                    "tenant_id": actor.tenant_id,
                    "subject_id": "other.authorized.exporter",
                },
                "bundle_checksum": other_checksum,
            },
        )
    )
    other_subject_resp = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-ledger-other-subject"}
    )
    assert other_subject_resp.status_code == 200
    assert other_subject_resp.json()["tenant_retained_count"] == 2
    assert other_subject_resp.json()["correlation_match_count"] == 1
    assert other_subject_resp.json()["correlation_export_ids"] == []
    assert other_id not in other_subject_resp.text

    # Zero-oracle HTTP invariance for CONFIDENTIAL observer before and after a restricted export,
    # while HIGHLY_RESTRICTED tenant-wide observer reports complete=True and observes it.
    before_conf = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-hidden"}
    )
    assert before_conf.status_code == 200
    assert before_conf.json()["observer_coverage"]["complete"] is False
    restricted_id = f"evd-http-restricted-{uuid4().hex[:8]}"
    restricted_checksum = sha256_hex({"export_id": restricted_id})
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=restricted_id,
            program_id=home_record.program_id,
            purpose="restricted same-tenant export",
            requested_by="other.authorized.exporter",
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
            correlation_id="corr-http-restricted-hidden",
            bundle={
                "identity_boundary": {
                    "tenant_id": actor.tenant_id,
                    "subject_id": "other.authorized.exporter",
                },
                "bundle_checksum": restricted_checksum,
            },
        )
    )
    after_conf = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-hidden"}
    )
    assert after_conf.status_code == 200
    assert after_conf.json() == before_conf.json()

    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
    }
    full_resp = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-hidden"}
    )
    assert full_resp.status_code == 200
    assert full_resp.json()["observer_coverage"] == {
        "effective_classification": "HIGHLY_RESTRICTED",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": True,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": True,
    }
    assert full_resp.json()["tenant_retained_count"] == 3
    assert full_resp.json()["correlation_match_count"] == 1
    assert full_resp.json()["correlation_export_ids"] == []
    assert restricted_id not in full_resp.text

    no_owner_client, _, _, _ = client_parts(case, tmp_path / "no-owner", monkeypatch, owner=False)
    unconfigured = no_owner_client.get("/audit/evidence/ledger")
    assert unconfigured.status_code == 503


def test_canonical_evidence_ledger_http_rejects_foreign_boundary_overrides_and_returns_503_on_read_error(
    case, tmp_path, monkeypatch
):
    from uuid import uuid4

    from shared.audit.integrity import canonical_json
    from shared.audit.persistence import RetainedEvidence

    client, parts, body, _mapping = client_parts(case, tmp_path, monkeypatch)
    _service, delivery, actor, _selection, _sink = parts

    created = client.post(
        "/audit/evidence/export",
        json=body,
        headers={"x-correlation-id": "corr-ledger-valid-home"},
    )
    assert created.status_code == 201
    home_record = delivery.evidence_store.get(created.json()["export_id"])

    now = datetime.now(UTC)
    foreign_export_id = f"evd-http-foreign-{uuid4().hex[:8]}"
    foreign_checksum = sha256_hex({"export_id": foreign_export_id})
    # 1. Unambiguous explicit foreign boundary with colliding home delivery intent -> 200, 0 matches.
    foreign_record = delivery.evidence_store.save(
        RetainedEvidence(
            export_id=foreign_export_id,
            program_id=home_record.program_id,
            purpose="foreign override attempt",
            requested_by=actor.subject_id,
            audit_event_id=home_record.audit_event_id,
            bundle_checksum=foreign_checksum,
            data_classification="confidential",
            sensitive=False,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id="corr-ledger-foreign-override",
            bundle={
                "identity_boundary": {
                    "tenant_id": "other-owned-tenant",
                    "subject_id": actor.subject_id,
                },
                "bundle_checksum": foreign_checksum,
            },
        )
    )
    delivery.store.put(
        "audit.retained_evidence_delivery",
        foreign_record.export_id,
        {
            "tenant_id": actor.tenant_id,
            "export_id": foreign_record.export_id,
            "bundle_checksum": foreign_record.bundle_checksum,
            "record_hash": foreign_record.record_hash,
        },
    )

    resp = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-ledger-foreign-override"}
    )
    assert resp.status_code == 200
    assert resp.json()["tenant_retained_count"] == 1
    assert resp.json()["correlation_match_count"] == 0
    assert resp.json()["correlation_export_ids"] == []

    # 1b. Conflicting record strictly between two unrelated foreign tenants -> 200,
    # 0 matches, identical digest (never exposes existence of foreign conflict via 503).
    unrelated_conflict_id = f"evd-http-foreign-conflict-{uuid4().hex[:8]}"
    unrelated_conflict_checksum = sha256_hex({"export_id": unrelated_conflict_id})
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=unrelated_conflict_id,
            program_id="other-tenant-decision",
            purpose="unrelated two-foreign-tenants conflict",
            requested_by="other.subject",
            audit_event_id="",
            bundle_checksum=unrelated_conflict_checksum,
            data_classification="confidential",
            sensitive=False,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id="corr-two-foreign-tenants-conflict",
            bundle={
                "identity_boundary": {
                    "tenant_id": "other-tenant-a",
                    "subject_id": "other.subject",
                },
                "export_governance": {
                    "identity_boundary": "http-principal:"
                    + canonical_json(
                        {"subject_id": "other.subject", "tenant_id": "other-tenant-b"}
                    )
                },
                "bundle_checksum": unrelated_conflict_checksum,
            },
        )
    )
    unrelated_resp = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-two-foreign-tenants-conflict"},
    )
    assert unrelated_resp.status_code == 200
    assert unrelated_resp.json()["tenant_retained_count"] == 1
    assert unrelated_resp.json()["correlation_match_count"] == 0
    assert unrelated_resp.json()["correlation_export_ids"] == []
    assert unrelated_resp.json()["tenant_retained_digest"] == resp.json()["tenant_retained_digest"]
    assert "other-tenant-a" not in unrelated_resp.text
    assert "other-tenant-b" not in unrelated_resp.text
    assert unrelated_conflict_id not in unrelated_resp.text

    # 2. Contradictory explicit identity_boundary vs legacy export_governance.identity_boundary -> 503.
    conflict_export_id = f"evd-http-conflict-{uuid4().hex[:8]}"
    conflict_checksum = sha256_hex({"export_id": conflict_export_id})
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=conflict_export_id,
            program_id=home_record.program_id,
            purpose="conflicting boundary attempt",
            requested_by=actor.subject_id,
            audit_event_id=home_record.audit_event_id,
            bundle_checksum=conflict_checksum,
            data_classification="confidential",
            sensitive=False,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id="corr-ledger-conflicting-boundary",
            bundle={
                "identity_boundary": {
                    "tenant_id": "other-owned-tenant",
                    "subject_id": actor.subject_id,
                },
                "export_governance": {
                    "identity_boundary": "http-principal:"
                    + canonical_json(
                        {"subject_id": actor.subject_id, "tenant_id": actor.tenant_id}
                    )
                },
                "bundle_checksum": conflict_checksum,
            },
        )
    )
    conflict_resp = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-ledger-conflicting-boundary"}
    )
    assert conflict_resp.status_code == 503
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in conflict_resp.text
    assert "other-owned-tenant" not in conflict_resp.text
    assert conflict_export_id not in conflict_resp.text

    def _boom(*args, **kwargs):
        raise RuntimeError("durable read unavailable")

    for target_obj, attr in (
        (delivery.store, "get"),
        (delivery.audit_log, "get_event"),
        (delivery.evidence_store, "list_all"),
    ):
        with monkeypatch.context() as m:
            m.setattr(target_obj, attr, _boom)
            err = client.get("/audit/evidence/ledger")
            assert err.status_code == 503, attr


def test_canonical_evidence_ledger_http_hides_restricted_indeterminate_and_validates_contract(
    case, tmp_path, monkeypatch
):
    from uuid import uuid4

    from pydantic import ValidationError

    from apps.api.app.routes.audit import LedgerObserverCoverage
    from shared.audit.integrity import canonical_json
    from shared.audit.persistence import RetainedEvidence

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
        "restricted_candidate_axes": ["store_ids"],
        "covers_all_candidates": False,
        "complete": False,
    }
    assert LedgerObserverCoverage.model_validate(valid_complete).complete is True
    assert LedgerObserverCoverage.model_validate(valid_incomplete).complete is False
    for bad in (
        {**valid_incomplete, "covers_all_classifications": True},
        {**valid_incomplete, "complete": True},
        {**valid_incomplete, "candidate_scope": "tenant_wide"},
        {**valid_complete, "restricted_candidate_axes": ["store_ids"]},
        {**valid_complete, "covers_all_candidates": False},
    ):
        with pytest.raises(ValidationError):
            LedgerObserverCoverage.model_validate(bad)

    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    _service, delivery, actor, _selection, _sink = parts
    created = client.post(
        "/audit/evidence/export",
        json=body,
        headers={"x-correlation-id": "corr-http-indet-base"},
    )
    assert created.status_code == 201
    home_record = delivery.evidence_store.get(created.json()["export_id"])

    # Capture zero-oracle baseline for CONFIDENTIAL and candidate-restricted HIGHLY_RESTRICTED observers.
    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "CONFIDENTIAL",
    }
    before_conf = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-indet"}
    )
    assert before_conf.status_code == 200
    assert before_conf.json()["observer_coverage"]["complete"] is False

    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": ["not-this-candidate"],
    }
    before_scoped = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-indet"}
    )
    assert before_scoped.status_code == 200
    assert before_scoped.json()["observer_coverage"]["complete"] is False

    now = datetime.now(UTC)
    conflict_id = f"evd-http-restr-indet-{uuid4().hex[:8]}"
    blank_id = f"evd-http-blank-indet-{uuid4().hex[:8]}"
    for export_id, bundle_body in (
        (
            conflict_id,
            {
                "identity_boundary": {
                    "tenant_id": "other-owned-tenant",
                    "subject_id": "other.privileged.subject",
                },
                "export_governance": {
                    "identity_boundary": "http-principal:"
                    + canonical_json(
                        {"subject_id": "other.privileged.subject", "tenant_id": actor.tenant_id}
                    )
                },
            },
        ),
        (
            blank_id,
            {"identity_boundary": {"tenant_id": "   ", "subject_id": "other.privileged.subject"}},
        ),
    ):
        checksum = sha256_hex({"export_id": export_id})
        delivery.evidence_store.save(
            RetainedEvidence(
                export_id=export_id,
                program_id=home_record.program_id,
                purpose="restricted indeterminate retained export",
                requested_by="other.privileged.subject",
                audit_event_id="",
                bundle_checksum=checksum,
                data_classification="restricted",
                sensitive=True,
                export_scope="decision_log",
                retention_class="confidential_5y",
                retain_until=now + timedelta(days=365),
                generated_at=now,
                period_start=now - timedelta(days=1),
                period_end=now,
                correlation_id="corr-http-restricted-indet",
                bundle={**bundle_body, "bundle_checksum": checksum},
            )
        )

    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "CONFIDENTIAL",
    }
    after_conf = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-indet"}
    )
    assert after_conf.status_code == 200
    assert after_conf.json() == before_conf.json()

    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": ["not-this-candidate"],
    }
    after_scoped = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-indet"}
    )
    assert after_scoped.status_code == 200
    assert after_scoped.json() == before_scoped.json()

    # Full HIGHLY_RESTRICTED tenant-wide observer still gets 503 with zero ID/tenant leakage.
    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
    }
    full_resp = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-restricted-indet"}
    )
    assert full_resp.status_code == 503
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in full_resp.text
    assert "other-owned-tenant" not in full_resp.text
    assert conflict_id not in full_resp.text
    assert blank_id not in full_resp.text


@pytest.mark.parametrize("broken_target", ["missing_listing", "missing_address"])
def test_canonical_evidence_ledger_http_hides_restricted_relationship_conflict_oracle(
    case, tmp_path, monkeypatch, broken_target
):
    from uuid import uuid4

    from shared.audit.persistence import RetainedEvidence

    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    service, delivery, actor, _selection, _sink = parts
    created = client.post(
        "/audit/evidence/export",
        json=body,
        headers={"x-correlation-id": "corr-http-rel-base"},
    )
    assert created.status_code == 201
    home_record = delivery.evidence_store.get(created.json()["export_id"])

    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": ["not-this-candidate"],
    }
    before_scoped = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-rel-conflict"}
    )
    assert before_scoped.status_code == 200
    assert before_scoped.json()["observer_coverage"]["complete"] is False

    now = datetime.now(UTC)
    export_id = f"evd-http-rel-{uuid4().hex[:8]}"
    checksum = sha256_hex({"export_id": export_id})
    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=export_id,
            program_id=home_record.program_id,
            purpose="confidential export on broken-relationship candidate",
            requested_by="other.privileged.subject",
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
            correlation_id="corr-http-rel-conflict",
            bundle={
                "identity_boundary": {
                    "tenant_id": actor.tenant_id,
                    "subject_id": "other.privileged.subject",
                },
                "bundle_checksum": checksum,
            },
        )
    )

    listing_repo = (
        service.admission.source_owner.review_owner._candidate_workflow_service._listing_repository
    )
    target_attr = "get_listing" if broken_target == "missing_listing" else "get_address"
    orig_fn = getattr(listing_repo, target_attr)
    monkeypatch.setattr(listing_repo, target_attr, lambda _id: None)

    # Candidate-scope-restricted observer receives 200 incomplete unchanged (no 503 oracle).
    after_scoped = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-rel-conflict"}
    )
    assert after_scoped.status_code == 200
    assert after_scoped.json() == before_scoped.json()

    # Full tenant-wide HIGHLY_RESTRICTED observer still gets 503.
    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
    }
    full_resp = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-rel-conflict"}
    )
    assert full_resp.status_code == 503
    assert "CANONICAL_EVIDENCE_OWNER_BINDING_REQUIRED" in full_resp.text

    # Runtime unavailability still returns 503 even for a candidate-scope-restricted observer.
    monkeypatch.setattr(listing_repo, target_attr, orig_fn)
    monkeypatch.setattr(
        service.admission.source_owner.review_owner, "_candidate_workflow_service", None
    )
    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": ["not-this-candidate"],
    }
    unavailable_resp = client.get(
        "/audit/evidence/ledger", params={"correlation_id": "corr-http-rel-conflict"}
    )
    assert unavailable_resp.status_code == 503
    assert "CANONICAL_EVIDENCE_OWNER_BINDING_REQUIRED" in unavailable_resp.text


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
def test_canonical_evidence_ledger_http_verifies_audit_decision_and_candidate_bindings(
    case, tmp_path, monkeypatch, tamper_case
):
    from uuid import uuid4

    from shared.audit.events import AuditEvent
    from shared.audit.persistence import RetainedEvidence

    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    service, delivery, actor, _selection, _sink = parts
    created = client.post(
        "/audit/evidence/export",
        json=body,
        headers={"x-correlation-id": "corr-http-binding-base"},
    )
    assert created.status_code == 201
    home_record = delivery.evidence_store.get(created.json()["export_id"])
    home_decision = service.admission.source_owner.decisions.get_decision(home_record.program_id)
    home_candidate_id = home_decision.candidate_site_id

    corr = f"corr-http-binding-{tamper_case}"
    same_cand_scope = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": [home_candidate_id],
    }
    other_cand_scope = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": ["not-this-candidate"],
    }
    full_scope = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
    }

    mapping[actor.subject_id]["scope"] = same_cand_scope
    before_same_cand = client.get("/audit/evidence/ledger", params={"correlation_id": corr})
    assert before_same_cand.status_code == 200
    assert before_same_cand.json()["observer_coverage"]["complete"] is False

    mapping[actor.subject_id]["scope"] = other_cand_scope
    before_other_cand = client.get("/audit/evidence/ledger", params={"correlation_id": corr})
    assert before_other_cand.status_code == 200
    assert before_other_cand.json()["observer_coverage"]["complete"] is False

    now = datetime.now(UTC)
    export_id = f"evd-http-bind-{uuid4().hex[:8]}"
    checksum = sha256_hex({"export_id": export_id})
    program_id = home_record.program_id
    audit_event_id = ""
    bundle: dict = {
        "identity_boundary": {
            "tenant_id": actor.tenant_id,
            "subject_id": "other.privileged.subject",
        },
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
                actor=actor_override if actor_override is not None else "other.privileged.subject",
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
        audit_event_id = home_record.audit_event_id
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

    delivery.evidence_store.save(
        RetainedEvidence(
            export_id=export_id,
            program_id=program_id,
            purpose="tampered binding retained export",
            requested_by="other.privileged.subject",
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

    mapping[actor.subject_id]["scope"] = same_cand_scope
    after_same_cand = client.get("/audit/evidence/ledger", params={"correlation_id": corr})
    assert after_same_cand.status_code == 200
    assert after_same_cand.json() == before_same_cand.json(), tamper_case

    mapping[actor.subject_id]["scope"] = other_cand_scope
    after_other_cand = client.get("/audit/evidence/ledger", params={"correlation_id": corr})
    assert after_other_cand.status_code == 200
    assert after_other_cand.json() == before_other_cand.json(), tamper_case

    mapping[actor.subject_id]["scope"] = full_scope
    full_resp = client.get("/audit/evidence/ledger", params={"correlation_id": corr})
    assert full_resp.status_code == 503, tamper_case
    assert (
        "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in full_resp.text
        or "CANONICAL_EVIDENCE_LEDGER_CANDIDATE_UNVERIFIABLE" in full_resp.text
    ), full_resp.text
    assert export_id not in full_resp.text
    assert "other-candidate-id" not in full_resp.text
    assert "other-decision-id" not in full_resp.text


def test_canonical_evidence_ledger_http_coexists_with_formal_legacy_exports_and_rejects_tampered(
    case, tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from shared.audit.events import AuditEvent
    from shared.audit.persistence import GovernedEvidenceOperation

    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    service, delivery, actor, _selection, _sink = parts

    # Rebuild boundary with extra principals: another home subject + foreign tenant auditor.
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from apps.api.app.routes.audit import create_audit_router
    from modules.opsboard.auth import (
        AuthBoundaryConfig,
        AuthenticationBoundary,
        SigningKey,
        encode_compact_jwt,
    )

    key = SigningKey(
        kid="owned-legacy-coexist",
        algorithm="HS256",
        secret=b"engineering-legacy-coexist-test-key",
    )
    other_home_subject = "other.home.auditor"
    foreign_tenant = "foreign-legacy-tenant"
    foreign_subject = "foreign.legacy.auditor"
    principal_map = {
        actor.subject_id: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": actor.tenant_id, "clearance": "HIGHLY_RESTRICTED"},
        },
        other_home_subject: {
            "roles": [Role.AUDITOR.value],
            "scope": {"tenant_id": actor.tenant_id, "clearance": "HIGHLY_RESTRICTED"},
        },
        foreign_subject: {
            "roles": [Role.AUDITOR.value],
            "scope": {"tenant_id": foreign_tenant, "clearance": "HIGHLY_RESTRICTED"},
        },
    }
    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            issuer="https://legacy-coexist.invalid",
            audiences=frozenset({"owned-audit-api"}),
            signing_keys={key.kid: key},
            principal_mappings=principal_map,
        )
    )
    now = datetime.now(UTC)

    def _tok(sub: str) -> str:
        return encode_compact_jwt(
            {
                "sub": sub,
                "iss": "https://legacy-coexist.invalid",
                "aud": "owned-audit-api",
                "iat": now.timestamp(),
                "exp": (now + timedelta(minutes=5)).timestamp(),
            },
            key,
        )

    app = FastAPI()

    @app.middleware("http")
    async def correlation(request: Request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "coexist-cid")
        return await call_next(request)

    app.include_router(
        create_audit_router(
            audit_log=delivery.audit_log,
            evidence_store=delivery.evidence_store,
            boundary=boundary,
            canonical_service_for_tenant=lambda tenant: service,
        )
    )
    coexist_client = TestClient(app)

    def _legacy_payload(
        *,
        program_id: str,
        requested_by: str,
        corr_id: str,
        classification: str = "confidential",
        sensitive: bool = False,
        authorized_by: str | None = None,
    ) -> dict:
        payload: dict = {
            "program_id": program_id,
            "purpose": f"Legacy formal export for {program_id}",
            "requested_by": requested_by,
            "from_time": (now - timedelta(days=2)).isoformat(),
            "to_time": now.isoformat(),
            "correlation_ids": [corr_id],
            "export_scope": "decision_cards,audit_events",
            "data_classification": classification,
            "sensitive": sensitive,
            "masking_profile": "masked",
            "decision_cards": [
                {
                    "decision_id": f"legacy-card-{program_id}",
                    "decision_type": "program_review",
                    "module": "opsboard",
                    "title": "Legacy Decision Card",
                    "subject_ref": program_id,
                    "outcome": "approved",
                    "owner": requested_by,
                    "decided_at": (now - timedelta(days=1)).isoformat(),
                    "rationale": "Legacy persisted rationale",
                    "input_snapshot_id": f"snap-{program_id}",
                    "evidence_refs": [f"ev-{program_id}"],
                    "subsidy_requirements": ["DECISION"],
                    "approval_ref": f"apr-{program_id}",
                }
            ],
        }
        if sensitive:
            payload["purpose_scope"] = "external_audit"
            payload["expires_at"] = (now + timedelta(days=7)).isoformat()
            payload["authorized_by"] = authorized_by or "compliance.authorizer"
            payload["authorization_id"] = f"auth-{program_id}"
        return payload

    def _post_legacy(sub: str, payload: dict) -> dict:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        resp = coexist_client.post(
            "/audit/evidence/export",
            json=payload,
            headers={
                "Authorization": f"Bearer {_tok(sub)}",
                "x-correlation-id": payload["correlation_ids"][0],
            },
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    # Create formal legacy exports in the SAME shared evidence_store & audit_log.
    home_legacy = _post_legacy(
        actor.subject_id,
        _legacy_payload(
            program_id="legacy-home-prog-1",
            requested_by=actor.subject_id,
            corr_id="corr-legacy-home-1",
        ),
    )
    other_home_legacy = _post_legacy(
        other_home_subject,
        _legacy_payload(
            program_id="legacy-home-prog-2",
            requested_by=other_home_subject,
            corr_id="corr-legacy-home-2",
        ),
    )
    restricted_home_legacy = _post_legacy(
        other_home_subject,
        _legacy_payload(
            program_id="legacy-home-prog-restricted",
            requested_by=other_home_subject,
            corr_id="corr-legacy-home-restricted",
            classification="restricted",
            sensitive=True,
            authorized_by="independent.approver",
        ),
    )
    foreign_legacy = _post_legacy(
        foreign_subject,
        _legacy_payload(
            program_id="legacy-foreign-prog-1",
            requested_by=foreign_subject,
            corr_id="corr-legacy-foreign-1",
        ),
    )

    # Also seed purged home & purged foreign legacy exports (valid tombstone + legacy audit anchor).
    purged_home_legacy = _post_legacy(
        actor.subject_id,
        _legacy_payload(
            program_id="legacy-home-prog-purged",
            requested_by=actor.subject_id,
            corr_id="corr-legacy-home-purged",
        ),
    )
    purged_foreign_legacy = _post_legacy(
        foreign_subject,
        _legacy_payload(
            program_id="legacy-foreign-prog-purged",
            requested_by=foreign_subject,
            corr_id="corr-legacy-foreign-purged",
        ),
    )
    # Also seed active & purged legacy exports (home + foreign) whose business
    # program_id happens to match the canonical SiteScore decision_id string.
    home_same_id_legacy = _post_legacy(
        actor.subject_id,
        _legacy_payload(
            program_id=body["decision_id"],
            requested_by=actor.subject_id,
            corr_id="corr-legacy-home-same-decision-id",
        ),
    )
    purged_home_same_id_legacy = _post_legacy(
        actor.subject_id,
        _legacy_payload(
            program_id=body["decision_id"],
            requested_by=actor.subject_id,
            corr_id="corr-legacy-home-same-decision-id-purged",
        ),
    )
    foreign_same_id_legacy = _post_legacy(
        foreign_subject,
        _legacy_payload(
            program_id=body["decision_id"],
            requested_by=foreign_subject,
            corr_id="corr-legacy-foreign-same-decision-id",
        ),
    )
    purged_foreign_same_id_legacy = _post_legacy(
        foreign_subject,
        _legacy_payload(
            program_id=body["decision_id"],
            requested_by=foreign_subject,
            corr_id="corr-legacy-foreign-same-decision-id-purged",
        ),
    )
    # Mark expired records tombstoned via the canonical helper.
    past_retain = (now - timedelta(days=2)).isoformat()
    for exp_id in (
        purged_home_legacy["export_id"],
        purged_foreign_legacy["export_id"],
        purged_home_same_id_legacy["export_id"],
        purged_foreign_same_id_legacy["export_id"],
    ):
        rec = delivery.evidence_store.get(exp_id)
        assert rec is not None
        from shared.audit.persistence import (
            attach_retained_evidence_integrity,
            tombstone_retained_evidence,
        )

        # Replace with a valid purged tombstone using the canonical helper.
        tombstone = tombstone_retained_evidence(
            rec,
            context=GovernedEvidenceOperation(
                actor="retention.bot",
                role="retention_manager",
                reason="retention policy expiry test",
                correlation_id=f"corr-purge-{exp_id}",
                requested_at=now,
            ),
        )
        assert past_retain  # keep explicit lint-clean reference
        import json as _json

        delivery.engine.execute(
            "UPDATE durable_evidence_bundles SET bundle_json = ?, purged_at = ?, "
            "tombstone_hash = ?, governance_log_json = ?, governance_hash = ? "
            "WHERE export_id = ?",
            (
                _json.dumps(tombstone.bundle),
                tombstone.purged_at.isoformat(),
                tombstone.tombstone_hash,
                _json.dumps(list(tombstone.governance_log)),
                tombstone.governance_hash,
                exp_id,
            ),
        )
        assert delivery.evidence_store.get(exp_id).purged_at is not None

    # Switch back to canonical live mode on the SAME store & create a canonical SiteScore export.
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    canonical_resp = coexist_client.post(
        "/audit/evidence/export",
        json=body,
        headers={
            "Authorization": f"Bearer {_tok(actor.subject_id)}",
            "Idempotency-Key": "coexist-canonical-key-1",
            "x-correlation-id": "corr-coexist-canonical-1",
        },
    )
    assert canonical_resp.status_code == 201, canonical_resp.text
    canonical_export_id = canonical_resp.json()["export_id"]

    # 1. Full HIGHLY_RESTRICTED observer querying unrelated correlation -> HTTP 200 (NOT 503).
    unrelated = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-unrelated-refusal-probe"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert unrelated.status_code == 200, unrelated.text
    unrel_json = unrelated.json()
    assert unrel_json["observer_coverage"]["complete"] is True
    # Home records: canonical + 4 earlier home legacy + 2 same-decision-id home legacy = 7.
    # Foreign legacy (active + purged, including same-decision-id) are excluded!
    assert unrel_json["tenant_retained_count"] == 7
    assert unrel_json["correlation_match_count"] == 0
    assert unrel_json["correlation_export_ids"] == []
    assert foreign_legacy["export_id"] not in unrelated.text
    assert purged_foreign_legacy["export_id"] not in unrelated.text
    assert foreign_same_id_legacy["export_id"] not in unrelated.text
    assert purged_foreign_same_id_legacy["export_id"] not in unrelated.text

    # Same-decision-id home legacy exports (active + purged) remain readable; foreign stay excluded.
    home_same_id_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-home-same-decision-id"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert home_same_id_resp.status_code == 200
    assert home_same_id_resp.json()["correlation_match_count"] == 1
    assert home_same_id_resp.json()["correlation_export_ids"] == [home_same_id_legacy["export_id"]]

    purged_home_same_id_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-home-same-decision-id-purged"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert purged_home_same_id_resp.status_code == 200
    assert purged_home_same_id_resp.json()["correlation_match_count"] == 1
    assert purged_home_same_id_resp.json()["correlation_export_ids"] == [
        purged_home_same_id_legacy["export_id"]
    ]

    for foreign_corr in (
        "corr-legacy-foreign-same-decision-id",
        "corr-legacy-foreign-same-decision-id-purged",
    ):
        foreign_same_id_resp = coexist_client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": foreign_corr},
            headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
        )
        assert foreign_same_id_resp.status_code == 200
        assert foreign_same_id_resp.json()["correlation_match_count"] == 0
        assert foreign_same_id_resp.json()["correlation_export_ids"] == []

    # 2. Querying home legacy, other-subject legacy, purged home legacy, foreign legacy, and canonical correlations.
    home_leg_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-home-1"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert home_leg_resp.status_code == 200
    assert home_leg_resp.json()["correlation_match_count"] == 1
    assert home_leg_resp.json()["correlation_export_ids"] == [home_legacy["export_id"]]

    other_leg_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-home-2"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert other_leg_resp.status_code == 200
    assert other_leg_resp.json()["correlation_match_count"] == 1
    assert other_leg_resp.json()["correlation_export_ids"] == []
    assert other_home_legacy["export_id"] not in other_leg_resp.text

    purged_leg_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-home-purged"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert purged_leg_resp.status_code == 200
    assert purged_leg_resp.json()["correlation_match_count"] == 1
    assert purged_leg_resp.json()["correlation_export_ids"] == [purged_home_legacy["export_id"]]

    foreign_leg_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-foreign-1"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert foreign_leg_resp.status_code == 200
    assert foreign_leg_resp.json()["correlation_match_count"] == 0
    assert foreign_leg_resp.json()["correlation_export_ids"] == []

    canonical_leg_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-coexist-canonical-1"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert canonical_leg_resp.status_code == 200
    assert canonical_leg_resp.json()["correlation_match_count"] == 1
    assert canonical_leg_resp.json()["correlation_export_ids"] == [canonical_export_id]

    # 3. CONFIDENTIAL observer excludes restricted/sensitive legacy (zero-oracle).
    principal_map[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "CONFIDENTIAL",
    }
    conf_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-home-restricted"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert conf_resp.status_code == 200
    assert conf_resp.json()["observer_coverage"]["complete"] is False
    assert conf_resp.json()["tenant_retained_count"] == 6
    assert conf_resp.json()["correlation_match_count"] == 0
    assert restricted_home_legacy["export_id"] not in conf_resp.text

    # 4. Candidate-restricted observer excludes legacy records (zero-oracle, no 503).
    principal_map[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": ["not-this-candidate"],
    }
    restricted_cand_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-legacy-home-1"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert restricted_cand_resp.status_code == 200
    assert restricted_cand_resp.json()["observer_coverage"]["complete"] is False
    assert restricted_cand_resp.json()["tenant_retained_count"] == 0
    assert restricted_cand_resp.json()["correlation_match_count"] == 0

    # Restore full observer clearance for fail-closed tamper checks.
    principal_map[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
    }

    # 5. Tampered legacy-shaped records must STILL fail closed (HTTP 503) for full observer.
    from copy import deepcopy

    from shared.audit.persistence import RetainedEvidence

    template_rec = delivery.evidence_store.get(home_legacy["export_id"])
    assert template_rec is not None

    def _save_tampered(name: str, *, bundle_mod=None, program_id=None, audit_event_id=None):
        exp_id = f"legacy-tampered-{name}"
        b = deepcopy(template_rec.bundle)
        b["export_id"] = exp_id
        if program_id is not None:
            b["program_id"] = program_id
        if audit_event_id is not None:
            b["audit_event_id"] = audit_event_id
        if bundle_mod is not None:
            bundle_mod(b)
        b["bundle_checksum"] = sha256_hex({"tampered": name, "id": exp_id})
        saved = delivery.evidence_store.save(
            RetainedEvidence(
                export_id=exp_id,
                program_id=program_id or template_rec.program_id,
                purpose=template_rec.purpose,
                requested_by=actor.subject_id,
                audit_event_id=audit_event_id if audit_event_id is not None else "",
                bundle_checksum=b["bundle_checksum"],
                data_classification="confidential",
                sensitive=False,
                export_scope=template_rec.export_scope,
                retention_class=template_rec.retention_class,
                retain_until=template_rec.retain_until,
                generated_at=now,
                period_start=now - timedelta(days=1),
                period_end=now,
                correlation_id=f"corr-tampered-{name}",
                bundle=b,
            )
        )
        return saved

    # Case 5a: legacy-shaped bundle with missing audit anchor -> 503.
    _save_tampered("missing-anchor")
    tamper_resp = coexist_client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-unrelated-after-tamper"},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert tamper_resp.status_code == 503
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in tamper_resp.text

    # Test independent tamper variants on fresh isolated stores.
    for variant in (
        "wrong_checksum",
        "with_delivery_intent",
        "purged_legacy_with_delivery_intent",
        "legacy_with_canonical_audit_metadata",
    ):
        sub_client, sub_parts, sub_body, _sub_map = client_parts(
            case, tmp_path / f"tamper-{variant}", monkeypatch
        )
        sub_svc, sub_del, sub_actor, _sub_sel, _sub_sink = sub_parts
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        legacy_program_id = (
            sub_body["decision_id"]
            if variant in {"purged_legacy_with_delivery_intent", "legacy_with_canonical_audit_metadata"}
            else f"leg-{variant}"
        )
        sub_leg = sub_client.post(
            "/audit/evidence/export",
            json=_legacy_payload(
                program_id=legacy_program_id,
                requested_by=sub_actor.subject_id,
                corr_id=f"corr-leg-{variant}",
            ),
            headers={"x-correlation-id": f"corr-leg-{variant}"},
        )
        assert sub_leg.status_code == 201
        sub_leg_id = sub_leg.json()["export_id"]
        sub_rec = sub_del.evidence_store.get(sub_leg_id)
        assert sub_rec is not None

        if variant == "wrong_checksum":
            bad_ev = sub_del.audit_log.record(
                AuditEvent(
                    event_type="audit.evidence_export.v1",
                    actor=sub_actor.subject_id,
                    action="export",
                    resource=f"audit-evidence/{sub_leg_id}",
                    outcome="ready",
                    correlation_id=f"corr-leg-{variant}-bad",
                    metadata={
                        "export_id": sub_leg_id,
                        "purpose": sub_rec.purpose,
                        "bundle_checksum": "f" * 64,
                        "policy_version": sub_rec.bundle["policy_version"],
                        "identity_boundary": sub_rec.bundle["export_governance"]["identity_boundary"],
                    },
                )
            )
            sub_del.engine.execute(
                "UPDATE durable_evidence_bundles SET audit_event_id = ? WHERE export_id = ?",
                (bad_ev.event_id, sub_leg_id),
            )
            # Re-stamp record_hash so store integrity passes and reader catches the mismatch.
            from shared.audit.persistence import attach_retained_evidence_integrity

            raw_row = sub_del.engine.query_one(
                "SELECT * FROM durable_evidence_bundles WHERE export_id = ?", (sub_leg_id,)
            )
            updated_rec = sub_del.evidence_store._row_to_record(raw_row)
            restamped = attach_retained_evidence_integrity(
                updated_rec,
                sequence=updated_rec.sequence,
                previous_hash=updated_rec.previous_hash,
            )
            sub_del.engine.execute(
                "UPDATE durable_evidence_bundles SET record_hash = ?, governance_hash = ? WHERE export_id = ?",
                (restamped.record_hash, restamped.governance_hash, sub_leg_id),
            )
        elif variant == "with_delivery_intent":
            sub_del.store.put(
                "audit.retained_evidence_delivery",
                sub_leg_id,
                {
                    "tenant_id": sub_actor.tenant_id,
                    "export_id": sub_leg_id,
                    "bundle_checksum": sub_rec.bundle_checksum,
                    "record_hash": sub_rec.record_hash,
                },
            )
        elif variant == "purged_legacy_with_delivery_intent":
            import json as _json

            from shared.audit.persistence import tombstone_retained_evidence

            tomb = tombstone_retained_evidence(
                sub_rec,
                context=GovernedEvidenceOperation(
                    actor="retention.bot",
                    role="retention_manager",
                    reason="retention policy expiry test",
                    correlation_id=f"corr-purge-{sub_leg_id}",
                    requested_at=now,
                ),
            )
            sub_del.engine.execute(
                "UPDATE durable_evidence_bundles SET bundle_json = ?, purged_at = ?, "
                "tombstone_hash = ?, governance_log_json = ?, governance_hash = ? "
                "WHERE export_id = ?",
                (
                    _json.dumps(tomb.bundle),
                    tomb.purged_at.isoformat(),
                    tomb.tombstone_hash,
                    _json.dumps(list(tomb.governance_log)),
                    tomb.governance_hash,
                    sub_leg_id,
                ),
            )
            sub_del.store.put(
                "audit.retained_evidence_delivery",
                sub_leg_id,
                {
                    "tenant_id": sub_actor.tenant_id,
                    "export_id": sub_leg_id,
                    "bundle_checksum": sub_rec.bundle_checksum,
                    "record_hash": sub_rec.record_hash,
                },
            )
        elif variant == "legacy_with_canonical_audit_metadata":
            mixed_ev = sub_del.audit_log.record(
                AuditEvent(
                    event_type="audit.evidence_export.v1",
                    actor=sub_actor.subject_id,
                    action="export",
                    resource=f"audit-evidence/{sub_rec.program_id}",
                    outcome="ready",
                    correlation_id=f"corr-leg-{variant}-mixed",
                    metadata={
                        "tenant_id": sub_actor.tenant_id,
                        "decision_id": sub_body["decision_id"],
                        "export_id": sub_leg_id,
                        "purpose": sub_rec.purpose,
                        "bundle_checksum": sub_rec.bundle_checksum,
                        "policy_version": sub_rec.bundle["policy_version"],
                        "identity_boundary": sub_rec.bundle["export_governance"]["identity_boundary"],
                    },
                )
            )
            sub_del.engine.execute(
                "UPDATE durable_evidence_bundles SET audit_event_id = ? WHERE export_id = ?",
                (mixed_ev.event_id, sub_leg_id),
            )
            from shared.audit.persistence import attach_retained_evidence_integrity

            raw_row = sub_del.engine.query_one(
                "SELECT * FROM durable_evidence_bundles WHERE export_id = ?", (sub_leg_id,)
            )
            updated_rec = sub_del.evidence_store._row_to_record(raw_row)
            restamped = attach_retained_evidence_integrity(
                updated_rec,
                sequence=updated_rec.sequence,
                previous_hash=updated_rec.previous_hash,
            )
            sub_del.engine.execute(
                "UPDATE durable_evidence_bundles SET record_hash = ?, governance_hash = ? WHERE export_id = ?",
                (restamped.record_hash, restamped.governance_hash, sub_leg_id),
            )

        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
        _sub_map[sub_actor.subject_id]["scope"]["clearance"] = "HIGHLY_RESTRICTED"
        res = sub_client.get(
            "/audit/evidence/ledger", params={"correlation_id": "corr-unrelated"}
        )
        assert res.status_code == 503, (variant, res.text)
        assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in res.text, variant


@pytest.mark.parametrize("record_kind", ["active_canonical", "purged_canonical", "legacy"])
@pytest.mark.parametrize("corruption", ["event_hash", "bad_occurred_at", "bad_metadata_json"])
def test_canonical_evidence_ledger_http_distinguishes_actor_corr_mismatch_and_single_integrity_error(
    case, tmp_path, monkeypatch, record_kind, corruption
):
    """Formal HTTP regression for Round-13 Findings 1 & 2."""
    parts = setup_general(case, tmp_path)
    service, delivery, actor, selection, _sink = parts
    other_observer_subject = "other.full.observer"
    key = SigningKey(
        kid="owned-round13-http",
        algorithm="HS256",
        secret=b"engineering-round13-http-only-key",
    )
    principal_map = {
        actor.subject_id: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": actor.tenant_id, "clearance": "HIGHLY_RESTRICTED"},
        },
        other_observer_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": actor.tenant_id, "clearance": "HIGHLY_RESTRICTED"},
        },
    }
    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            issuer="https://round13-http.invalid",
            audiences=frozenset({"owned-audit-api"}),
            signing_keys={key.kid: key},
            principal_mappings=principal_map,
        )
    )
    now = datetime.now(UTC)

    def _tok(sub: str) -> str:
        return encode_compact_jwt(
            {
                "sub": sub,
                "iss": "https://round13-http.invalid",
                "aud": "owned-audit-api",
                "iat": now.timestamp(),
                "exp": (now + timedelta(minutes=5)).timestamp(),
            },
            key,
        )

    app = FastAPI()

    @app.middleware("http")
    async def correlation(request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "round13-cid")
        return await call_next(request)

    app.include_router(
        create_audit_router(
            audit_log=delivery.audit_log,
            evidence_store=delivery.evidence_store,
            boundary=boundary,
            canonical_service_for_tenant=lambda tenant: service,
        )
    )
    client = TestClient(app)
    body = {
        "decision_id": selection.selector.decision_id,
        "expected_decision_version": selection.selector.expected_decision_version,
        "sections": list(selection.selector.sections),
        "reason": "Inspect actual recorded decision",
        "from_time": selection.scope.period_start.isoformat(),
        "to_time": selection.scope.period_end.isoformat(),
        "format": "json",
    }

    # Create a valid baseline export by actor.
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    export_corr = f"corr-round13-valid-{record_kind}"
    if record_kind in {"active_canonical", "purged_canonical"}:
        created = client.post(
            "/audit/evidence/export",
            json=body,
            headers={
                "Authorization": f"Bearer {_tok(actor.subject_id)}",
                "Idempotency-Key": f"round13-key-{record_kind}",
                "x-correlation-id": export_corr,
            },
        )
        assert created.status_code == 201, created.text
        export_id = created.json()["export_id"]
        if record_kind == "purged_canonical":
            rec = delivery.evidence_store.get(export_id)
            assert rec is not None
            governance(delivery, rec, "purge")
    else:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        leg_payload = {
            "program_id": f"legacy-r13-{record_kind}",
            "purpose": "Legacy export for single integrity check",
            "requested_by": actor.subject_id,
            "from_time": (now - timedelta(days=1)).isoformat(),
            "to_time": now.isoformat(),
            "correlation_ids": [export_corr],
            "export_scope": "decision_cards",
            "data_classification": "confidential",
            "sensitive": False,
            "decision_cards": [
                {
                    "decision_id": "legacy-card-r13",
                    "decision_type": "program_review",
                    "module": "opsboard",
                    "title": "Legacy Decision Card",
                    "subject_ref": f"legacy-r13-{record_kind}",
                    "outcome": "approved",
                    "owner": actor.subject_id,
                    "decided_at": (now - timedelta(days=1)).isoformat(),
                    "rationale": "Legacy persisted rationale",
                    "input_snapshot_id": "snap-r13",
                    "evidence_refs": ["ev-r13"],
                    "subsidy_requirements": ["DECISION"],
                    "approval_ref": "apr-r13",
                }
            ],
        }
        created = client.post(
            "/audit/evidence/export",
            json=leg_payload,
            headers={
                "Authorization": f"Bearer {_tok(actor.subject_id)}",
                "x-correlation-id": export_corr,
            },
        )
        assert created.status_code == 201, created.text
        export_id = created.json()["export_id"]
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")

    record = delivery.evidence_store.get(export_id)
    assert record is not None

    # Authorized full observer with different subject_id reads valid export:
    # counted in tenant_retained_count and correlation_match_count, but not in correlation_export_ids.
    other_valid = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": export_corr},
        headers={"Authorization": f"Bearer {_tok(other_observer_subject)}"},
    )
    assert other_valid.status_code == 200, other_valid.text
    ov = other_valid.json()
    assert ov["observer_coverage"]["complete"] is True
    assert ov["tenant_retained_count"] == 1
    assert ov["correlation_match_count"] == 1
    assert ov["correlation_export_ids"] == []

    # Baseline for candidate-restricted observer (cannot see this export).
    restricted_scope = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
        "store_ids": ["invisible-other-candidate"],
    }
    principal_map[actor.subject_id]["scope"] = restricted_scope
    before_restricted = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": export_corr},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert before_restricted.status_code == 200, before_restricted.text
    assert before_restricted.json()["tenant_retained_count"] == 0
    assert before_restricted.json()["correlation_match_count"] == 0

    # Corrupt ONLY this single audit event (hash tamper or decode error in occurred_at/metadata_json).
    if corruption == "event_hash":
        delivery.engine.execute(
            "UPDATE durable_audit_events SET event_hash = ? WHERE event_id = ?",
            ("0" * 64, record.audit_event_id),
        )
    elif corruption == "bad_occurred_at":
        delivery.engine.execute(
            "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
            ("not-an-iso-timestamp", record.audit_event_id),
        )
    else:
        delivery.engine.execute(
            "UPDATE durable_audit_events SET metadata_json = ? WHERE event_id = ?",
            ("{corrupt-json", record.audit_event_id),
        )

    # Restricted observer must NOT learn of the invisible record's integrity error (no 503 oracle).
    after_restricted = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": export_corr},
        headers={"Authorization": f"Bearer {_tok(actor.subject_id)}"},
    )
    assert after_restricted.status_code == 200, (record_kind, after_restricted.text)
    assert after_restricted.json() == before_restricted.json(), record_kind

    # Full observer MUST still fail closed with 503.
    full_after = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": export_corr},
        headers={"Authorization": f"Bearer {_tok(other_observer_subject)}"},
    )
    assert full_after.status_code == 503, (record_kind, full_after.text)
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in full_after.text, (
        record_kind,
        full_after.text,
    )

    # True global dependency outage MUST return 503 for BOTH restricted and full observers.
    def _boom(*_args, **_kwargs):
        raise RuntimeError("audit storage unavailable")

    monkeypatch.setattr(delivery.audit_log, "get_event", _boom)
    for sub in (actor.subject_id, other_observer_subject):
        outage = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": export_corr},
            headers={"Authorization": f"Bearer {_tok(sub)}"},
        )
        assert outage.status_code == 503, (record_kind, sub, outage.text)
        assert "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE" in outage.text, (
            record_kind,
            sub,
            outage.text,
        )


@pytest.mark.parametrize("mismatch", ["actor", "correlation_id"])
@pytest.mark.parametrize("purged", [False, True])
def test_canonical_evidence_ledger_http_rejects_actor_or_correlation_mismatch_on_active_and_purged(
    case, tmp_path, monkeypatch, mismatch, purged
):
    """Full observer must never receive contradictory correlation counts when actor or correlation differs."""
    from shared.audit.events import AuditEvent
    from shared.audit.persistence import attach_retained_evidence_integrity

    client, parts, body, mapping = client_parts(case, tmp_path, monkeypatch)
    _service, delivery, actor, _selection, _sink = parts
    created = client.post(
        "/audit/evidence/export",
        json=body,
        headers={"x-correlation-id": "corr-mismatch-orig"},
    )
    assert created.status_code == 201, created.text
    export_id = created.json()["export_id"]
    rec = delivery.evidence_store.get(export_id)
    assert rec is not None
    orig_ev = delivery.audit_log.get_event(rec.audit_event_id, tenant_id=actor.tenant_id)
    assert orig_ev is not None

    bad_ev = delivery.audit_log.record(
        AuditEvent(
            event_type="audit.evidence_export.v1",
            actor="different.actor" if mismatch == "actor" else orig_ev.actor,
            action="export",
            resource=orig_ev.resource,
            outcome=orig_ev.outcome,
            correlation_id=(
                "corr-different-audit" if mismatch == "correlation_id" else orig_ev.correlation_id
            ),
            metadata=dict(orig_ev.metadata),
        )
    )
    delivery.engine.execute(
        "UPDATE durable_evidence_bundles SET audit_event_id = ? WHERE export_id = ?",
        (bad_ev.event_id, export_id),
    )
    raw_row = delivery.engine.query_one(
        "SELECT * FROM durable_evidence_bundles WHERE export_id = ?", (export_id,)
    )
    updated_rec = delivery.evidence_store._row_to_record(raw_row)
    restamped = attach_retained_evidence_integrity(
        updated_rec,
        sequence=updated_rec.sequence,
        previous_hash=updated_rec.previous_hash,
    )
    delivery.engine.execute(
        "UPDATE durable_evidence_bundles SET record_hash = ?, governance_hash = ? WHERE export_id = ?",
        (restamped.record_hash, restamped.governance_hash, export_id),
    )
    # Keep the delivery intent consistent with the restamped record so this test
    # isolates ONLY the audit event actor / correlation_id mismatch.
    intent = delivery.store.get("audit.retained_evidence_delivery", export_id)
    if isinstance(intent, dict):
        intent = {**intent, "record_hash": restamped.record_hash}
        delivery.store.put("audit.retained_evidence_delivery", export_id, intent)
    if purged:
        governance(delivery, restamped, "purge")

    mapping[actor.subject_id]["scope"] = {
        "tenant_id": actor.tenant_id,
        "clearance": "HIGHLY_RESTRICTED",
    }
    resp = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-mismatch-orig"},
    )
    assert resp.status_code == 503, (mismatch, purged, resp.text)
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in resp.text, (
        mismatch,
        purged,
        resp.text,
    )
    assert export_id not in resp.text


@pytest.mark.parametrize(
    "variant",
    ["subject_mismatch", "missing_subject", "extra_key", "stripped_boundary"],
)
def test_canonical_evidence_ledger_http_active_identity_boundary_subject_binding(
    case, tmp_path, monkeypatch, variant
):
    """Active canonical exports require identity_boundary == {tenant_id, requested_by}; purged keeps audit attribution."""
    from shared.audit.persistence import attach_retained_evidence_integrity

    parts = setup_general(case, tmp_path)
    service, delivery, actor, selection, _sink = parts
    other_observer_subject = "other.full.observer"
    key = SigningKey(
        kid="owned-round14-boundary-http",
        algorithm="HS256",
        secret=b"engineering-round14-boundary-http-key",
    )
    principal_map = {
        actor.subject_id: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": actor.tenant_id, "clearance": "HIGHLY_RESTRICTED"},
        },
        other_observer_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": actor.tenant_id, "clearance": "HIGHLY_RESTRICTED"},
        },
    }

    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            issuer="https://round14-boundary-http.invalid",
            audiences=frozenset({"owned-audit-api"}),
            signing_keys={key.kid: key},
            principal_mappings=principal_map,
        )
    )
    now = datetime.now(UTC)

    def _tok(subject: str) -> str:
        return encode_compact_jwt(
            {
                "sub": subject,
                "iss": "https://round14-boundary-http.invalid",
                "aud": "owned-audit-api",
                "iat": now.timestamp(),
                "exp": (now + timedelta(minutes=5)).timestamp(),
            },
            key,
        )

    app = FastAPI()

    @app.middleware("http")
    async def correlation(request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "round14-cid")
        return await call_next(request)

    app.include_router(
        create_audit_router(
            audit_log=delivery.audit_log,
            evidence_store=delivery.evidence_store,
            boundary=boundary,
            canonical_service_for_tenant=lambda tenant: service,
        )
    )
    client = TestClient(app)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    body = {
        "decision_id": selection.selector.decision_id,
        "expected_decision_version": selection.selector.expected_decision_version,
        "sections": list(selection.selector.sections),
        "reason": "Inspect actual recorded decision",
        "from_time": selection.scope.period_start.isoformat(),
        "to_time": selection.scope.period_end.isoformat(),
        "format": "json",
    }
    corr = f"corr-round14-boundary-{variant}"
    created = client.post(
        "/audit/evidence/export",
        json=body,
        headers={
            "Authorization": f"Bearer {_tok(actor.subject_id)}",
            "Idempotency-Key": f"round14-boundary-{variant}",
            "x-correlation-id": corr,
        },
    )
    assert created.status_code == 201, created.text
    export_id = created.json()["export_id"]

    # Baseline: legitimate active export read by another authorized full observer succeeds.
    other_ok = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": corr},
        headers={"Authorization": f"Bearer {_tok(other_observer_subject)}"},
    )
    assert other_ok.status_code == 200, other_ok.text
    assert other_ok.json()["tenant_retained_count"] == 1
    assert other_ok.json()["correlation_match_count"] == 1
    assert other_ok.json()["correlation_export_ids"] == []

    # Mutate ONLY bundle.identity_boundary on the active record (audit event still matches requested_by).
    rec = delivery.evidence_store.get(export_id)
    assert rec is not None
    new_bundle = dict(rec.bundle)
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
            "subject_id": rec.requested_by,
            "extra": "unexpected",
        }
    else:
        new_bundle.pop("identity_boundary", None)

    delivery.engine.execute(
        "UPDATE durable_evidence_bundles SET bundle_json = ? WHERE export_id = ?",
        (json.dumps(new_bundle), export_id),
    )
    raw_row = delivery.engine.query_one(
        "SELECT * FROM durable_evidence_bundles WHERE export_id = ?", (export_id,)
    )
    updated_rec = delivery.evidence_store._row_to_record(raw_row)
    restamped = attach_retained_evidence_integrity(
        updated_rec,
        sequence=updated_rec.sequence,
        previous_hash=updated_rec.previous_hash,
    )
    delivery.engine.execute(
        "UPDATE durable_evidence_bundles SET record_hash = ?, governance_hash = ? WHERE export_id = ?",
        (restamped.record_hash, restamped.governance_hash, export_id),
    )
    intent = delivery.store.get("audit.retained_evidence_delivery", export_id)
    if isinstance(intent, dict):
        delivery.store.put(
            "audit.retained_evidence_delivery",
            export_id,
            {**intent, "record_hash": restamped.record_hash},
        )

    # Full observers (both original exporter and authorized same-tenant observer) MUST fail closed with 503.
    for sub in (actor.subject_id, other_observer_subject):
        resp = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": corr},
            headers={"Authorization": f"Bearer {_tok(sub)}"},
        )
        assert resp.status_code == 503, (variant, sub, resp.text)
        assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in resp.text, (
            variant,
            sub,
            resp.text,
        )
        assert export_id not in resp.text

    # Candidate-restricted observer returns 200 without counting the corrupt active record.
    principal_map[other_observer_subject]["scope"]["store_ids"] = ["invisible-other-candidate"]
    restricted_resp = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": corr},
        headers={"Authorization": f"Bearer {_tok(other_observer_subject)}"},
    )
    assert restricted_resp.status_code == 200, (variant, restricted_resp.text)
    assert restricted_resp.json()["tenant_retained_count"] == 0
    assert restricted_resp.json()["correlation_match_count"] == 0
    assert restricted_resp.json()["correlation_export_ids"] == []

    # Legitimately purged canonical record (no identity_boundary) stays readable via audit attribution.
    if variant == "stripped_boundary":
        principal_map[other_observer_subject]["scope"].pop("store_ids", None)
        governance(delivery, restamped, "purge")
        for sub, expected_ids in (
            (actor.subject_id, [export_id]),
            (other_observer_subject, []),
        ):
            purged_resp = client.get(
                "/audit/evidence/ledger",
                params={"correlation_id": corr},
                headers={"Authorization": f"Bearer {_tok(sub)}"},
            )
            assert purged_resp.status_code == 200, (sub, purged_resp.text)
            assert purged_resp.json()["tenant_retained_count"] == 1
            assert purged_resp.json()["correlation_match_count"] == 1
            assert purged_resp.json()["correlation_export_ids"] == expected_ids


def _setup_two_tenant_canonical_http(case, tmp_path, monkeypatch):
    """Build two canonical tenants sharing one SQLite engine, audit log, evidence store, queue, and WORM sink."""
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

    home_service, home_delivery, home_actor, _home_sel, sink = setup_general(case, tmp_path)
    engine = home_delivery.engine
    audit = home_delivery.audit_log
    queue = home_delivery.queue
    evidence_store = home_delivery.evidence_store

    foreign_tenant = "foreign-canonical-r15-tenant"
    foreign_subject = "foreign.r15.auditor"
    foreign_restricted_subject = "foreign.r15.restricted"
    home_restricted_subject = "home.r15.restricted"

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
    f_listing = Listing(listing_id="foreign-listing-r15", address_id="foreign-address-r15", tenant_id=foreign_tenant)
    f_address = AddressLocation(address_id="foreign-address-r15", raw_address="foreign recorded address", tenant_id=foreign_tenant)
    f_listings.save_listing(
        f_listing,
        f_address,
        ListingDedupKey("foreign-source", "foreign-property", "foreign address", 0, 0),
    )
    f_candidate = CandidateSite(
        candidate_site_id="foreign-review-candidate-r15",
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
    f_saved = f_scores.save_report(report(candidate_id="foreign-review-candidate-r15"))
    f_dec = f_workflow.open_decision(
        f_saved,
        created_by="foreign-maker",
        tenant_id=foreign_tenant,
        correlation_id="foreign-create-cid-r15",
        verified_creator=True,
    )
    f_workflow.submit_for_review(
        f_dec.decision_id,
        submitted_by="foreign-maker",
        correlation_id="foreign-submit-cid-r15",
        submission_summary="Foreign decision submission",
        verified_submitter=True,
    )
    f_outcome = f_workflow.decide(
        f_dec.decision_id,
        action=DecisionAction.REJECT,
        actor="foreign-reviewer",
        reason="Foreign canonical decision for R15",
        correlation_id="foreign-decide-cid-r15",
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
    f_resolver = SiteScoreCanonicalEvidenceResolver(
        decisions=f_decisions,
        reports=f_scores,
        approvals=f_approvals,
        audit_log=audit,
        review_owner=f_review,
    )
    f_admission = GeneralSiteScoreEvidenceAdmission(f_resolver)
    f_actor = Principal(
        subject_id=foreign_subject,
        roles=frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
        scope=Scope(tenant_id=foreign_tenant),
    )
    f_selector = SiteScoreEvidenceSelector(f_outcome.decision.decision_id, f_outcome.decision.version)
    f_source = f_admission.source_owner.resolve_source(f_actor, f_selector)
    f_scope = EvidencePolicyScope(
        "json",
        "authenticated-response",
        f_source.events[0].occurred_at,
        f_source.events[-1].occurred_at,
    )
    f_request = GeneralDecisionEvidenceSelection(f_selector, "Foreign canonical export R15", f_scope)
    f_receipts = TenantScopedCommandReceiptStore(
        queue, "sitescore-general-export", transaction_factory=engine.transaction
    )
    f_service = GeneralSiteScoreRetainedExport(f_admission, f_delivery, f_receipts)

    key = SigningKey(
        kid="owned-round15-two-tenant",
        algorithm="HS256",
        secret=b"engineering-round15-two-tenant-key",
    )
    principal_map = {
        home_actor.subject_id: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": home_actor.tenant_id, "clearance": "HIGHLY_RESTRICTED"},
        },
        home_restricted_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {
                "tenant_id": home_actor.tenant_id,
                "clearance": "HIGHLY_RESTRICTED",
                "store_ids": ["invisible-home-candidate"],
            },
        },
        foreign_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": foreign_tenant, "clearance": "HIGHLY_RESTRICTED"},
        },
        foreign_restricted_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {
                "tenant_id": foreign_tenant,
                "clearance": "HIGHLY_RESTRICTED",
                "store_ids": ["invisible-foreign-candidate"],
            },
        },
    }
    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            issuer="https://round15-two-tenant.invalid",
            audiences=frozenset({"owned-audit-api"}),
            signing_keys={key.kid: key},
            principal_mappings=principal_map,
        )
    )
    now = datetime.now(UTC)

    def _tok(sub: str) -> str:
        return encode_compact_jwt(
            {
                "sub": sub,
                "iss": "https://round15-two-tenant.invalid",
                "aud": "owned-audit-api",
                "iat": now.timestamp(),
                "exp": (now + timedelta(minutes=5)).timestamp(),
            },
            key,
        )

    services = {home_actor.tenant_id: home_service, foreign_tenant: f_service}
    app = FastAPI()

    @app.middleware("http")
    async def correlation(request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "round15-cid")
        return await call_next(request)

    app.include_router(
        create_audit_router(
            audit_log=audit,
            evidence_store=evidence_store,
            boundary=boundary,
            canonical_service_for_tenant=lambda tenant: services[tenant],
        )
    )
    client = TestClient(app)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    return {
        "client": client,
        "tok": _tok,
        "home_service": home_service,
        "home_delivery": home_delivery,
        "home_actor": home_actor,
        "home_restricted": home_restricted_subject,
        "foreign_service": f_service,
        "foreign_delivery": f_delivery,
        "foreign_actor": f_actor,
        "foreign_restricted": foreign_restricted_subject,
        "foreign_request": f_request,
        "foreign_tenant": foreign_tenant,
        "engine": engine,
        "audit": audit,
    }


@pytest.mark.parametrize("corruption", ["bad_occurred_at", "event_hash", "bad_metadata_json"])
def test_round15_http_purged_foreign_export_with_corrupt_audit_does_not_503_unrelated_tenant(
    case, tmp_path, monkeypatch, corruption
):
    """Round-15 Finding 3: verified purged foreign canonical export with single corrupt audit row stays 200 for unrelated tenant."""
    ctx = _setup_two_tenant_canonical_http(case, tmp_path, monkeypatch)
    client = ctx["client"]
    tok = ctx["tok"]
    f_req = ctx["foreign_request"]
    f_corr = f"corr-r15-foreign-export-{corruption}"
    f_body = {
        "decision_id": f_req.selector.decision_id,
        "expected_decision_version": f_req.selector.expected_decision_version,
        "sections": list(f_req.selector.sections),
        "reason": f_req.reason,
        "from_time": f_req.scope.period_start.isoformat(),
        "to_time": f_req.scope.period_end.isoformat(),
        "format": "json",
    }
    created = client.post(
        "/audit/evidence/export",
        json=f_body,
        headers={
            "Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}",
            "Idempotency-Key": f"r15-foreign-key-{corruption}",
            "x-correlation-id": f_corr,
        },
    )
    assert created.status_code == 201, created.text
    export_id = created.json()["export_id"]
    rec = ctx["foreign_delivery"].evidence_store.get(export_id)
    assert rec is not None
    governance(ctx["foreign_delivery"], rec, "purge")

    if corruption == "bad_occurred_at":
        ctx["engine"].execute(
            "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
            ("not-an-iso-timestamp", rec.audit_event_id),
        )
    elif corruption == "event_hash":
        ctx["engine"].execute(
            "UPDATE durable_audit_events SET event_hash = ? WHERE event_id = ?",
            ("0" * 64, rec.audit_event_id),
        )
    else:
        ctx["engine"].execute(
            "UPDATE durable_audit_events SET metadata_json = ? WHERE event_id = ?",
            ("{corrupt-json", rec.audit_event_id),
        )

    for query_corr in ("corr-unrelated", f_corr):
        # Unrelated home full observer gets 200 OK with zero counts and no export_id leak.
        home_full = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": query_corr},
            headers={"Authorization": f"Bearer {tok(ctx['home_actor'].subject_id)}"},
        )
        assert home_full.status_code == 200, (corruption, query_corr, home_full.text)
        body = home_full.json()
        assert body["tenant_retained_count"] == 0
        assert body["correlation_match_count"] == 0
        assert body["correlation_export_ids"] == []
        assert export_id not in home_full.text

        # Unrelated home restricted observer gets 200 OK.
        home_restr = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": query_corr},
            headers={"Authorization": f"Bearer {tok(ctx['home_restricted'])}"},
        )
        assert home_restr.status_code == 200, home_restr.text
        assert home_restr.json()["tenant_retained_count"] == 0

    # Record's own tenant full observer MUST STILL fail closed with 503.
    own_full = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": f_corr},
        headers={"Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}"},
    )
    assert own_full.status_code == 503, (corruption, own_full.text)
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in own_full.text
    assert export_id not in own_full.text

    # Record's own tenant restricted observer stays 200 OK (no existence oracle).
    own_restr = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": f_corr},
        headers={"Authorization": f"Bearer {tok(ctx['foreign_restricted'])}"},
    )
    assert own_restr.status_code == 200, own_restr.text
    assert own_restr.json()["tenant_retained_count"] == 0

    # True dependency outage MUST return 503 for BOTH full and restricted observers.
    def _boom(*_args, **_kwargs):
        raise RuntimeError("audit storage unavailable")

    monkeypatch.setattr(ctx["audit"], "get_event", _boom)
    for sub in (ctx["home_actor"].subject_id, ctx["home_restricted"]):
        outage = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": "corr-unrelated"},
            headers={"Authorization": f"Bearer {tok(sub)}"},
        )
        assert outage.status_code == 503, (sub, outage.text)
        assert "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE" in outage.text


@pytest.mark.parametrize(
    "fail_case",
    ["orphan_tombstone", "tampered_snapshot_anchor", "split_brain_home_claim", "purged_foreign_legacy"],
)
def test_round15_http_unattributable_or_conflicting_purged_tombstone_still_503_for_home(
    case, tmp_path, monkeypatch, fail_case
):
    """Negative fail-closed controls: never relax merely because touches_tenant=False."""
    from shared.audit.integrity import sha256_hex
    from shared.audit.persistence import (
        GovernedEvidenceOperation,
        RetainedEvidence,
        tombstone_retained_evidence,
    )

    ctx = _setup_two_tenant_canonical_http(case, tmp_path, monkeypatch)
    client = ctx["client"]
    tok = ctx["tok"]
    engine = ctx["engine"]
    now = datetime.now(UTC)

    if fail_case == "orphan_tombstone":
        checksum = sha256_hex({"kind": "orphan"})
        rec = RetainedEvidence(
            export_id="evd-r15-orphan",
            program_id="missing-program-r15",
            purpose="orphan tombstone",
            requested_by="unknown.actor",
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
            correlation_id="corr-r15-orphan",
            bundle={"bundle_checksum": checksum},
        )
        saved = ctx["foreign_delivery"].evidence_store.save(rec)
        governance(ctx["foreign_delivery"], saved, "purge")
    elif fail_case in {"tampered_snapshot_anchor", "split_brain_home_claim"}:
        f_req = ctx["foreign_request"]
        f_body = {
            "decision_id": f_req.selector.decision_id,
            "expected_decision_version": f_req.selector.expected_decision_version,
            "sections": list(f_req.selector.sections),
            "reason": f_req.reason,
            "from_time": f_req.scope.period_start.isoformat(),
            "to_time": f_req.scope.period_end.isoformat(),
            "format": "json",
        }
        created = client.post(
            "/audit/evidence/export",
            json=f_body,
            headers={
                "Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}",
                "Idempotency-Key": f"r15-neg-{fail_case}",
                "x-correlation-id": f"corr-r15-neg-{fail_case}",
            },
        )
        assert created.status_code == 201, created.text
        export_id = created.json()["export_id"]
        rec = ctx["foreign_delivery"].evidence_store.get(export_id)
        assert rec is not None
        governance(ctx["foreign_delivery"], rec, "purge")
        engine.execute(
            "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
            ("not-an-iso-timestamp", rec.audit_event_id),
        )
        if fail_case == "tampered_snapshot_anchor":
            engine.execute(
                "UPDATE durable_audit_events SET event_hash = ? "
                "WHERE event_type = ? AND resource = ?",
                ("f" * 64, "audit.evidence.retained_snapshot.v1", f"audit-evidence/{export_id}"),
            )
        else:
            raw = engine.query_one(
                "SELECT metadata_json FROM durable_audit_events WHERE event_id = ?",
                (rec.audit_event_id,),
            )
            meta = json.loads(raw["metadata_json"])
            meta["tenant_id"] = ctx["home_actor"].tenant_id
            engine.execute(
                "UPDATE durable_audit_events SET metadata_json = ? WHERE event_id = ?",
                (json.dumps(meta), rec.audit_event_id),
            )
    else:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        leg_payload = {
            "program_id": "legacy-foreign-r15",
            "purpose": "Legacy foreign purged export",
            "requested_by": ctx["foreign_actor"].subject_id,
            "from_time": (now - timedelta(days=1)).isoformat(),
            "to_time": now.isoformat(),
            "correlation_ids": ["corr-r15-legacy-foreign"],
            "export_scope": "decision_cards",
            "data_classification": "confidential",
            "sensitive": False,
            "decision_cards": [
                {
                    "decision_id": "legacy-card-r15",
                    "decision_type": "program_review",
                    "module": "opsboard",
                    "title": "Legacy Foreign Card",
                    "subject_ref": "legacy-foreign-r15",
                    "outcome": "approved",
                    "owner": ctx["foreign_actor"].subject_id,
                    "decided_at": (now - timedelta(days=1)).isoformat(),
                    "rationale": "Legacy foreign rationale",
                    "input_snapshot_id": "snap-r15",
                    "evidence_refs": ["ev-r15"],
                    "subsidy_requirements": ["DECISION"],
                    "approval_ref": "apr-r15",
                }
            ],
        }
        created = client.post(
            "/audit/evidence/export",
            json=leg_payload,
            headers={
                "Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}",
                "x-correlation-id": "corr-r15-legacy-foreign",
            },
        )
        assert created.status_code == 201, created.text
        export_id = created.json()["export_id"]
        rec = ctx["foreign_delivery"].evidence_store.get(export_id)
        assert rec is not None
        tomb = tombstone_retained_evidence(
            rec,
            context=GovernedEvidenceOperation(
                actor="retention.bot",
                role="retention_manager",
                reason="retention expiry",
                correlation_id=f"corr-purge-{export_id}",
                requested_at=now,
            ),
        )
        engine.execute(
            "UPDATE durable_evidence_bundles SET bundle_json = ?, purged_at = ?, "
            "tombstone_hash = ?, governance_log_json = ?, governance_hash = ? WHERE export_id = ?",
            (
                json.dumps(tomb.bundle),
                tomb.purged_at.isoformat(),
                tomb.tombstone_hash,
                json.dumps(list(tomb.governance_log)),
                tomb.governance_hash,
                export_id,
            ),
        )
        engine.execute(
            "UPDATE durable_audit_events SET occurred_at = ? WHERE event_id = ?",
            ("not-an-iso-timestamp", rec.audit_event_id),
        )
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")

    resp = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-unrelated"},
        headers={"Authorization": f"Bearer {tok(ctx['home_actor'].subject_id)}"},
    )
    assert resp.status_code == 503, (fail_case, resp.text)
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in resp.text, (
        fail_case,
        resp.text,
    )


def test_round16_http_ledger_postgresql_audit_timestamp_decode_error(
    case, tmp_path, monkeypatch
):
    """HTTP /audit/evidence/ledger isolates psycopg DataError on foreign purged TIMESTAMPTZ fetch."""
    import psycopg

    ctx = _setup_two_tenant_canonical_http(case, tmp_path, monkeypatch)
    client = ctx["client"]
    tok = ctx["tok"]
    engine = ctx["engine"]
    f_req = ctx["foreign_request"]
    f_corr = "corr-r16-pg-http"
    f_body = {
        "decision_id": f_req.selector.decision_id,
        "expected_decision_version": f_req.selector.expected_decision_version,
        "sections": list(f_req.selector.sections),
        "reason": f_req.reason,
        "from_time": f_req.scope.period_start.isoformat(),
        "to_time": f_req.scope.period_end.isoformat(),
        "format": "json",
    }
    created = client.post(
        "/audit/evidence/export",
        json=f_body,
        headers={
            "Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}",
            "Idempotency-Key": "r16-pg-http-key",
            "x-correlation-id": f_corr,
        },
    )
    assert created.status_code == 201, created.text
    export_id = created.json()["export_id"]
    rec = ctx["foreign_delivery"].evidence_store.get(export_id)
    assert rec is not None
    governance(ctx["foreign_delivery"], rec, "purge")

    real_query_one = engine.query_one
    fault_mode = {"exc": psycopg.DataError("timestamp too large (after year 10K): 'infinity'")}

    def _pg_fetch_fault(sql: str, params=()):
        if (
            "SELECT * FROM durable_audit_events WHERE event_id =" in sql
            and params
            and params[0] == rec.audit_event_id
        ):
            raise fault_mode["exc"]
        return real_query_one(sql, params)

    monkeypatch.setattr(engine, "query_one", _pg_fetch_fault)

    # Unrelated tenant gets HTTP 200 with zero counts and no export_id leak.
    home_resp = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": "corr-unrelated"},
        headers={"Authorization": f"Bearer {tok(ctx['home_actor'].subject_id)}"},
    )
    assert home_resp.status_code == 200, home_resp.text
    assert home_resp.json()["tenant_retained_count"] == 0
    assert home_resp.json()["correlation_match_count"] == 0
    assert export_id not in home_resp.text

    # Own tenant full observer gets HTTP 503 INDETERMINATE.
    own_resp = client.get(
        "/audit/evidence/ledger",
        params={"correlation_id": f_corr},
        headers={"Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}"},
    )
    assert own_resp.status_code == 503, own_resp.text
    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in own_resp.text

    # True OperationalError returns HTTP 503 AUDIT_UNAVAILABLE for both tenants.
    fault_mode["exc"] = psycopg.OperationalError("server closed the connection unexpectedly")
    for sub in (ctx["home_actor"].subject_id, ctx["foreign_actor"].subject_id):
        outage = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": "corr-unrelated"},
            headers={"Authorization": f"Bearer {tok(sub)}"},
        )
        assert outage.status_code == 503, (sub, outage.text)
        assert "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE" in outage.text


def _setup_two_tenant_canonical_pg(pg_db, tmp_path, monkeypatch):
    """Build two canonical tenants sharing one real PostgreSQL 16 PostgresEngine."""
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
    from modules.opsboard.audit.evidence_store import DurableEvidenceBundleStore
    from shared.audit.durable_delivery import DurableAuditDelivery
    from shared.audit.retained_delivery import RetainedEvidenceDelivery
    from shared.audit.worm import LocalAppendOnlyWormSink
    from shared.auth import Principal, Role, Scope
    from shared.domain.models import AddressLocation, CandidateSite, Listing
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.command_receipts import TenantScopedCommandReceiptStore
    from shared.infrastructure.persistence.job_queue import DurableJobQueue
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore, PostgresEngine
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

    engine = PostgresEngine(
        pg_db.url(),
        min_pool_size=1,
        max_pool_size=4,
        bootstrap=False,
        validate_schema=False,
    )
    engine.apply_runtime_migration()
    sink = LocalAppendOnlyWormSink(tmp_path / "pg-r18-worm-only")
    audit = DurableAuditLog(engine, worm_sink=sink)
    evidence_store = DurableEvidenceBundleStore(engine, worm_sink=sink)
    queue = DurableJobQueue(engine)

    def _build_tenant(tenant_id: str, suffix: str, subject_id: str, reviewer_actor: str):
        t_store = TenantScopedDocumentStore(PostgresDocumentStore(engine), tenant_id)
        t_scores = DurableSiteScoreRepository(t_store)
        t_decisions = DurableDecisionStore(t_store)
        t_workflow = SiteScoreDecisionWorkflow(store=t_decisions, audit_log=audit)
        t_flags, t_queue = new_operation_flags(engine)
        enable_operation_flag(
            t_flags, key=SITE_GO_FLAG, tenant_id=tenant_id, queue=t_queue, audit_log=audit
        )
        t_review = NetworkReviewService(
            seed_fixtures=False,
            require_canonical=True,
            decision_repository=t_decisions,
            sitescore_repository=t_scores,
            decision_workflow=t_workflow,
            feature_flags=t_flags,
            job_queue=t_queue,
        )
        t_approvals = DurableApprovalRepository(t_store)
        t_workflow._approval_store = t_approvals
        t_listings = DurableListingRepository(t_store)
        t_intake = DurableAssistedIntakeRepository(t_store)
        listing_id = f"pg-listing-{suffix}"
        addr_id = f"pg-address-{suffix}"
        cand_id = f"pg-candidate-{suffix}"
        t_listing = Listing(listing_id=listing_id, address_id=addr_id, tenant_id=tenant_id)
        t_address = AddressLocation(
            address_id=addr_id, raw_address=f"{suffix} recorded address", tenant_id=tenant_id
        )
        t_listings.save_listing(
            t_listing,
            t_address,
            ListingDedupKey(f"src-{suffix}", f"prop-{suffix}", f"addr-{suffix}", 0, 0),
        )
        t_candidate = CandidateSite(
            candidate_site_id=cand_id,
            listing_id=listing_id,
            address_id=addr_id,
            site_status="scored",
        )
        t_listings.save_candidate(
            CandidateSiteDraft(listing=t_listing, address=t_address, candidate_site=t_candidate)
        )
        t_cand_service = NetworkListingService(
            listing_repository=t_listings,
            intake_repository=t_intake,
            seed_fixtures=False,
            tenant_id=tenant_id,
        )
        t_cand_service._review_decision_repository = t_decisions
        t_review._candidate_workflow_service = t_cand_service
        t_review._audit_delivery_factory = lambda tenant: DurableAuditDelivery(
            engine, tenant, queue, sink
        )
        saved = t_scores.save_report(report(candidate_id=cand_id))
        dec = t_workflow.open_decision(
            saved,
            created_by=f"maker-{suffix}",
            tenant_id=tenant_id,
            correlation_id=f"create-cid-{suffix}",
            verified_creator=True,
        )
        t_workflow.submit_for_review(
            dec.decision_id,
            submitted_by=f"maker-{suffix}",
            correlation_id=f"submit-cid-{suffix}",
            submission_summary=f"Submission {suffix}",
            verified_submitter=True,
        )
        outcome = t_workflow.decide(
            dec.decision_id,
            action=DecisionAction.REJECT,
            actor=reviewer_actor,
            reason=f"Canonical decision {suffix}",
            correlation_id=f"decide-cid-{suffix}",
            network_action="REJECT",
            actor_role_id="siteReviewer",
        )
        delivery = RetainedEvidenceDelivery(
            engine=engine,
            tenant_id=tenant_id,
            queue=queue,
            evidence_store=evidence_store,
            audit_log=audit,
        )
        resolver = SiteScoreCanonicalEvidenceResolver(
            decisions=t_decisions,
            reports=t_scores,
            approvals=t_approvals,
            audit_log=audit,
            review_owner=t_review,
        )
        admission = GeneralSiteScoreEvidenceAdmission(resolver)
        actor = Principal(
            subject_id=subject_id,
            roles=frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
            scope=Scope(tenant_id=tenant_id),
        )
        selector = SiteScoreEvidenceSelector(outcome.decision.decision_id, outcome.decision.version)
        source = admission.source_owner.resolve_source(actor, selector)
        ev_scope = EvidencePolicyScope(
            "json",
            "authenticated-response",
            source.events[0].occurred_at,
            source.events[-1].occurred_at,
        )
        req = GeneralDecisionEvidenceSelection(selector, f"Canonical export {suffix}", ev_scope)
        receipts = TenantScopedCommandReceiptStore(
            queue, "sitescore-general-export", transaction_factory=engine.transaction
        )
        service = GeneralSiteScoreRetainedExport(admission, delivery, receipts)
        return service, delivery, actor, req

    home_tenant = "home-canonical-r18-pg"
    home_subject = "home.r18.auditor"
    foreign_tenant = "foreign-canonical-r18-pg"
    foreign_subject = "foreign.r18.auditor"
    foreign_restricted_subject = "foreign.r18.restricted"

    home_service, home_delivery, home_actor, home_req = _build_tenant(
        home_tenant, "home", home_subject, "home-reviewer"
    )
    f_service, f_delivery, f_actor, f_req = _build_tenant(
        foreign_tenant, "foreign", foreign_subject, "foreign-reviewer"
    )

    key = SigningKey(
        kid="owned-round18-pg",
        algorithm="HS256",
        secret=b"engineering-round18-pg-only-key",
    )
    principal_map = {
        home_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": home_tenant, "clearance": "HIGHLY_RESTRICTED"},
        },
        foreign_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {"tenant_id": foreign_tenant, "clearance": "HIGHLY_RESTRICTED"},
        },
        foreign_restricted_subject: {
            "roles": [Role.AUDITOR.value, Role.SITE_REVIEWER.value],
            "scope": {
                "tenant_id": foreign_tenant,
                "clearance": "HIGHLY_RESTRICTED",
                "store_ids": ["invisible-foreign-candidate"],
            },
        },
    }
    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            issuer="https://round18-pg.invalid",
            audiences=frozenset({"owned-audit-api"}),
            signing_keys={key.kid: key},
            principal_mappings=principal_map,
        )
    )
    now = datetime.now(UTC)

    def _tok(sub: str) -> str:
        return encode_compact_jwt(
            {
                "sub": sub,
                "iss": "https://round18-pg.invalid",
                "aud": "owned-audit-api",
                "iat": now.timestamp(),
                "exp": (now + timedelta(minutes=5)).timestamp(),
            },
            key,
        )

    services = {home_tenant: home_service, foreign_tenant: f_service}
    app = FastAPI()

    @app.middleware("http")
    async def correlation(request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "round18-pg-cid")
        return await call_next(request)

    app.include_router(
        create_audit_router(
            audit_log=audit,
            evidence_store=evidence_store,
            boundary=boundary,
            canonical_service_for_tenant=lambda tenant: services[tenant],
        )
    )
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    return {
        "client": TestClient(app),
        "tok": _tok,
        "engine": engine,
        "home_actor": home_actor,
        "home_request": home_req,
        "foreign_actor": f_actor,
        "foreign_delivery": f_delivery,
        "foreign_request": f_req,
        "foreign_restricted": foreign_restricted_subject,
    }


@pytest.mark.requires_live_env
def test_round18_postgresql_http_ledger_timestamptz_decode_error_real_db(
    intake_blank_db, tmp_path, monkeypatch
):
    """Real PostgreSQL 16 formal GET /audit/evidence/ledger isolates TIMESTAMPTZ 'infinity' decode DataError."""
    ctx = _setup_two_tenant_canonical_pg(intake_blank_db, tmp_path, monkeypatch)
    engine = ctx["engine"]
    client = ctx["client"]
    tok = ctx["tok"]
    f_req = ctx["foreign_request"]
    f_corr = "corr-r18-real-pg-http"
    renamed = False
    try:
        assert engine.dialect == "postgresql"
        f_body = {
            "decision_id": f_req.selector.decision_id,
            "expected_decision_version": f_req.selector.expected_decision_version,
            "sections": list(f_req.selector.sections),
            "reason": f_req.reason,
            "from_time": f_req.scope.period_start.isoformat(),
            "to_time": f_req.scope.period_end.isoformat(),
            "format": "json",
        }
        created = client.post(
            "/audit/evidence/export",
            json=f_body,
            headers={
                "Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}",
                "Idempotency-Key": "r18-real-pg-http-key",
                "x-correlation-id": f_corr,
            },
        )
        assert created.status_code == 201, created.text
        export_id = created.json()["export_id"]
        rec = ctx["foreign_delivery"].evidence_store.get(export_id)
        assert rec is not None
        governance(ctx["foreign_delivery"], rec, "purge")

        # Mutate the actual PostgreSQL TIMESTAMPTZ cell so psycopg raises DataError on fetch.
        with intake_blank_db.connect(autocommit=True) as conn:
            cur = conn.execute(
                "UPDATE odp_runtime.durable_audit_events "
                "SET occurred_at = 'infinity'::timestamptz WHERE event_id = %s",
                (rec.audit_event_id,),
            )
            assert cur.rowcount == 1

        # Unrelated home tenant completes foreign attribution within the real PG transaction -> 200.
        home_resp = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": "corr-unrelated"},
            headers={"Authorization": f"Bearer {tok(ctx['home_actor'].subject_id)}"},
        )
        assert home_resp.status_code == 200, home_resp.text
        assert home_resp.json()["tenant_retained_count"] == 0
        assert home_resp.json()["correlation_match_count"] == 0
        assert export_id not in home_resp.text

        # Own tenant full observer fails closed -> 503 OWNERSHIP_INDETERMINATE.
        own_resp = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": f_corr},
            headers={"Authorization": f"Bearer {tok(ctx['foreign_actor'].subject_id)}"},
        )
        assert own_resp.status_code == 503, own_resp.text
        assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in own_resp.text

        # Own tenant restricted observer stays 200 with zero counts (no existence oracle).
        restricted_resp = client.get(
            "/audit/evidence/ledger",
            params={"correlation_id": f_corr},
            headers={"Authorization": f"Bearer {tok(ctx['foreign_restricted'])}"},
        )
        assert restricted_resp.status_code == 200, restricted_resp.text
        assert restricted_resp.json()["tenant_retained_count"] == 0
        assert restricted_resp.json()["correlation_match_count"] == 0
        assert export_id not in restricted_resp.text

        # Real PostgreSQL dependency outage -> 503 AUDIT_UNAVAILABLE for both tenants.
        with intake_blank_db.connect(autocommit=True) as conn:
            conn.execute(
                "ALTER TABLE odp_runtime.durable_audit_events "
                "RENAME TO durable_audit_events_unavailable"
            )
            renamed = True
        for sub in (ctx["home_actor"].subject_id, ctx["foreign_actor"].subject_id):
            outage = client.get(
                "/audit/evidence/ledger",
                params={"correlation_id": "corr-unrelated"},
                headers={"Authorization": f"Bearer {tok(sub)}"},
            )
            assert outage.status_code == 503, (sub, outage.text)
            assert "CANONICAL_EVIDENCE_LEDGER_AUDIT_UNAVAILABLE" in outage.text
    finally:
        if renamed:
            with intake_blank_db.connect(autocommit=True) as conn:
                conn.execute(
                    "ALTER TABLE odp_runtime.durable_audit_events_unavailable "
                    "RENAME TO durable_audit_events"
                )
        engine.close()
