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
        resource: str | None = None,
        decision_id: str | None = None,
        bundle_checksum: str | None = None,
        candidate_id: str | None = None,
    ) -> str:
        ev = delivery.audit_log.record(
            AuditEvent(
                event_type="audit.evidence_export.v1",
                actor="other.privileged.subject",
                action="export",
                resource=resource if resource is not None else f"audit-evidence/{export_id}",
                outcome="success",
                correlation_id=corr,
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
