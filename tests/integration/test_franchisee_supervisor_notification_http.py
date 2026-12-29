"""Signed local HTTP controls for the actual FRAN004 saved-form consumer.

Uses the existing pending-context composition pattern with real SQL/native
owners and real identity/session-backed HMAC authentication. Synthetic masters
are explicit engineering inputs, not production data, email delivery or UAT.
No request-state principal/admission port or business writer is replaced.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from apps.api.app.routes.operator import create_operator_router
from apps.api.oday_api.security import dependencies
from modules.opsboard.application.operator_live_repository import OperatorLiveRepository
from modules.opsboard.application.shell import (
    AUDIT_EVENTS,
    FRANCHISEE_REPORT_ATTACHMENTS,
    FRANCHISEE_REPORTS,
)
from modules.opsboard.auth import (
    AuthBoundaryConfig,
    AuthenticationBoundary,
    SigningKey,
    encode_compact_jwt,
)
from shared.api.errors import install_error_handlers
from shared.auth import DataClassification, Role, Scope
from shared.domain import AddressLocation, Brand, Store, Tenant
from shared.identity.store import Account
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.factory import _durable_bundle
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.operator_shell import DurableShellRepository
from shared.infrastructure.persistence.repositories import (
    DurableAVMRepository,
    DurableNetPlanRepository,
    DurableSiteScoreRepository,
)
from tests.integration.test_priceops_growth_main_owner import _main_provider

BASE = "/api/v1/operator/shell"
TENANT = "10000000-0000-0000-0000-000000000401"
FOREIGN_TENANT = "10000000-0000-0000-0000-000000000402"
FRANCHISEE = "20000000-0000-0000-0000-000000000401"
SUPERVISOR_A = "20000000-0000-0000-0000-000000000402"
SUPERVISOR_B = "20000000-0000-0000-0000-000000000403"
OTHER_STORE_SUPERVISOR = "20000000-0000-0000-0000-000000000404"
FOREIGN_SUPERVISOR = "20000000-0000-0000-0000-000000000405"
WRONG_ROLE = "20000000-0000-0000-0000-000000000406"
STORE = "fran-http-current-store"
OTHER_STORE = "fran-http-other-store"
FOREIGN_STORE = "fran-http-foreign-store"
MESSAGE = "Explicit saved field report: equipment needs current supervisor review"
CID = "30000000-0000-0000-0000-000000000401"
KEY = SigningKey(kid="fran004-http", algorithm="HS256",
                 secret=b"synthetic-owned-FRAN004-HTTP-session-control-key")


def _scope(tenant=TENANT, store=STORE, *, module="operator_console"):
    return Scope(tenant_id=tenant, store_ids=frozenset({store}),
                 modules=frozenset({module}),
                 clearance=DataClassification.CONFIDENTIAL)


def _seed_actual_masters_and_accounts(bundle):
    for tenant in (TENANT, FOREIGN_TENANT):
        bundle.tenant_repository.save_tenant(Tenant(tenant_id=tenant,
            tenant_name="Synthetic FRAN004 HTTP tenant"))
        bundle.brand_repository.save_brand(Brand(brand_id="brand-" + tenant,
            tenant_id=tenant, brand_code=tenant, brand_name="Synthetic FRAN004 brand"))
    for store, tenant in ((STORE, TENANT), (OTHER_STORE, TENANT), (FOREIGN_STORE, FOREIGN_TENANT)):
        address = AddressLocation(address_id="address-" + store, tenant_id=tenant)
        bundle.address_location_repository.save_address(address)
        bundle.store_repository.save_store(Store(store_id=store, tenant_id=tenant,
            brand_id="brand-" + tenant, address_id=address.address_id,
            store_name="Synthetic current store " + store, region_code="north"))
    for subject, tenant, role, store in (
        (FRANCHISEE, TENANT, Role.FRANCHISEE, STORE),
        (SUPERVISOR_A, TENANT, Role.REGIONAL_SUPERVISOR, STORE),
        (SUPERVISOR_B, TENANT, Role.REGIONAL_SUPERVISOR, STORE),
        (OTHER_STORE_SUPERVISOR, TENANT, Role.REGIONAL_SUPERVISOR, OTHER_STORE),
        (FOREIGN_SUPERVISOR, FOREIGN_TENANT, Role.REGIONAL_SUPERVISOR, FOREIGN_STORE),
        (WRONG_ROLE, TENANT, Role.OPERATIONS_MANAGER, STORE),
    ):
        bundle.identity_store.save_account(Account(account_id=UUID(subject), tenant_id=UUID(tenant),
            username=subject, email=subject + "@example.invalid",
            display_name="Synthetic HTTP account " + subject))
        bundle.identity_store.set_account_roles(subject, [role])
        bundle.identity_store.set_account_scope(subject, _scope(tenant, store,
            module="franchisee_portal" if role == Role.FRANCHISEE else "operator_console"))


@dataclass
class SignedContext:
    bundle: Any
    documents: Any
    client: TestClient

    def headers(self, subject=FRANCHISEE):
        account = self.bundle.identity_store.find_account_by_id(subject)
        assert account is not None and account.is_active
        session = self.bundle.session_service.create_session(account_id=UUID(subject),
                                                             provider="local_password")
        now = datetime.now(UTC)
        token = encode_compact_jwt({"sub": subject, "sid": str(session.session_id),
            "tenant_id": str(account.tenant_id), "iss": "urn:odp:identity:local",
            "aud": "owned-fran004", "iat": now.timestamp(),
            "exp": (now + timedelta(minutes=10)).timestamp()}, KEY)
        return {"Authorization": "Bearer " + token, "X-Correlation-Id": CID}

    def shell_owner(self, tenant=TENANT):
        return DurableShellRepository(TenantScopedDocumentStore(self.documents, tenant))

    def saved_facts(self):
        owner = self.shell_owner()
        return owner.list_records(FRANCHISEE_REPORTS), owner.list_records(AUDIT_EVENTS)


@contextmanager
def _signed_client(bundle, monkeypatch, *, missing_documents=False):
    """The real router owns RequestProjectedState and its original admission."""
    documents = SqliteDocumentStore(bundle.engine)
    boundary = AuthenticationBoundary(AuthBoundaryConfig(local_issuer="urn:odp:identity:local",
        local_audiences=frozenset({"owned-fran004"}), local_signing_keys={KEY.kid: KEY},
        identity_store=bundle.identity_store, session_service=bundle.session_service),
        audit_log=bundle.audit_log)
    with monkeypatch.context() as app_auth:
        app_auth.setattr(dependencies, "_default_boundary", boundary)
        app = FastAPI()
        app.state.job_queue = bundle.job_queue
        app.state.feature_flag_registry = bundle.feature_flag_registry
        install_error_handlers(app)

        @app.middleware("http")
        async def correlation(request: Request, call_next):
            request.state.correlation_id = request.headers.get("x-correlation-id", CID)
            return await call_next(request)

        app.include_router(create_operator_router(
            audit_log=bundle.audit_log,
            document_store=None if missing_documents else documents,
            job_queue=bundle.job_queue, feature_flags=bundle.feature_flag_registry,
            live_repository=OperatorLiveRepository(bundle), require_live_data=True,
            intake_workflow_store=bundle.assisted_intake_store,
            priceops_repository_for_tenant=_main_provider(bundle.priceops_repository, documents),
            priceops_store_repository=bundle.store_repository,
            priceops_brand_repository=bundle.brand_repository,
            listing_repository_for_tenant=bundle.listing_repository_for_tenant,
            sitescore_repository_for_tenant=lambda tenant: DurableSiteScoreRepository(
                TenantScopedDocumentStore(documents, tenant)),
            sitescore_decision_repository_for_tenant=bundle.sitescore_decision_store_for_tenant,
            avm_repository_for_tenant=lambda tenant: DurableAVMRepository(
                TenantScopedDocumentStore(documents, tenant)),
            netplan_repository_for_tenant=lambda tenant: DurableNetPlanRepository(
                TenantScopedDocumentStore(documents, tenant)),
        ), prefix="/api/v1")
        client = TestClient(app)
        try:
            yield SignedContext(bundle, documents, client)
        finally:
            client.close()


@pytest.fixture
def signed_context(tmp_path, monkeypatch):
    # SQLite engineering composition with a real live-read owner and signed
    # identity boundary; never the unauthenticated POC header-trust path.
    monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
    monkeypatch.setenv("ODP_DEPLOY_ENV", "test")
    bundle = _durable_bundle(tmp_path / "owned-fran004-signed-http.sqlite3")
    try:
        _seed_actual_masters_and_accounts(bundle)
        with _signed_client(bundle, monkeypatch) as context:
            yield context
    finally:
        bundle.engine.close()


def _saved_report(context):
    body = {"storeId": STORE, "category": "equipment", "message": MESSAGE}
    # A spoofable subject/persona header must not replace the real JWT actor.
    headers = {**context.headers(), "Idempotency-Key": "same-real-form-intent",
               "X-Subject-Id": SUPERVISOR_A, "X-Operator-Role": "field-lead"}
    response = context.client.post(BASE + "/franchisee/reports", headers=headers, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["report"]["subjectId"] == FRANCHISEE
    assert result["report"]["storeId"] == STORE
    assert result["report"]["message"] == MESSAGE
    before = context.saved_facts()
    repeated = context.client.post(BASE + "/franchisee/reports", headers=headers, json=body)
    assert repeated.status_code == 200 and repeated.json()["idempotentReplay"] is True
    assert repeated.json()["report"] == result["report"]
    assert context.saved_facts() == before
    return result["report"]


def _report_notices(response):
    assert response.status_code == 200, response.text
    return [item for item in response.json()["items"]
            if (item.get("sourceEntity") or {}).get("kind") == "franchisee.report"]


def test_signed_saved_form_has_two_current_supervisor_views_and_one_exact_source(signed_context):
    context = signed_context
    report = _saved_report(context)
    stored, audit = context.saved_facts()
    assert stored == [report]
    matched = [event for event in audit if event.get("targetId") == report["reportId"]]
    assert len(matched) == 1 and matched[0]["actorSubjectId"] == FRANCHISEE
    assert matched[0]["metadata"]["storeId"] == STORE
    assert matched[0]["metadata"]["correlationId"] == CID
    before = context.saved_facts()
    for subject in (SUPERVISOR_A, SUPERVISOR_B):
        headers = context.headers(subject)
        inbox = context.client.get(BASE + "/notifications", headers=headers)
        rows = _report_notices(inbox)
        assert len(rows) == 1
        notice = rows[0]
        assert notice["notificationId"] == "franchisee-report:" + report["reportId"]
        assert notice["occurredAt"] == report["createdAt"]
        assert notice["sourceEntity"] == {"kind": "franchisee.report", "id": report["reportId"]}
        assert notice["sourceHref"] == "/notifications/reports/" + report["reportId"]
        assert notice["target"] is None and notice["acknowledged"] is False
        assert inbox.json()["actions"]["acknowledge"]["allowed"] is False
        source = context.client.get(BASE + "/franchisee/reports/" + report["reportId"], headers=headers)
        assert source.status_code == 200, source.text
        assert source.json()["report"] == report
        assert source.json()["source"] == "canonical-franchisee-report-owner"
        assert source.json()["delivery"]["email"] == "not_evidenced"
    assert context.saved_facts() == before


@pytest.mark.parametrize("denial", ["store", "tenant", "role", "anonymous"])
def test_signed_inbox_and_exact_report_require_current_supervisor_scope(signed_context, denial):
    context = signed_context
    report = _saved_report(context)
    subjects = {"store": OTHER_STORE_SUPERVISOR, "tenant": FOREIGN_SUPERVISOR,
                "role": WRONG_ROLE}
    headers = (context.headers(subjects[denial]) if denial != "anonymous" else
               {"X-Subject-Id": SUPERVISOR_A, "X-Operator-Role": "field-lead",
                "X-Tenant-Id": TENANT, "X-Correlation-Id": CID})
    before = context.saved_facts()
    inbox = context.client.get(BASE + "/notifications", headers=headers)
    source = context.client.get(BASE + "/franchisee/reports/" + report["reportId"], headers=headers)
    if denial == "anonymous":
        assert inbox.status_code == source.status_code == 401
    else:
        assert _report_notices(inbox) == []
        assert source.status_code == 404
    assert MESSAGE not in source.text and report["reportId"] not in source.text
    assert context.saved_facts() == before


def test_signed_current_store_revocation_applies_to_an_already_issued_token(signed_context):
    context = signed_context
    report = _saved_report(context)
    headers = context.headers(SUPERVISOR_A)
    endpoint = BASE + "/franchisee/reports/" + report["reportId"]
    assert context.client.get(endpoint, headers=headers).status_code == 200
    context.bundle.identity_store.set_account_scope(SUPERVISOR_A, _scope(store=OTHER_STORE))
    before = context.saved_facts()
    assert context.client.get(endpoint, headers=headers).status_code == 404
    assert _report_notices(context.client.get(BASE + "/notifications", headers=headers)) == []
    other = context.client.get(endpoint, headers=context.headers(SUPERVISOR_B))
    assert other.status_code == 200 and other.json()["report"] == report
    assert context.saved_facts() == before


def test_signed_unknown_report_never_substitutes_a_different_persisted_form(signed_context):
    context = signed_context
    report = _saved_report(context)
    before = context.saved_facts()
    response = context.client.get(BASE + "/franchisee/reports/FR-EXPLICITLY-MISSING",
                                  headers=context.headers(SUPERVISOR_A))
    assert response.status_code == 404
    assert MESSAGE not in response.text and report["reportId"] not in response.text
    assert context.saved_facts() == before


@pytest.mark.parametrize("denial", ["store", "tenant", "role"])
def test_signed_franchisee_write_does_not_borrow_another_store_or_supervisor_authority(signed_context, denial):
    context = signed_context
    subject = SUPERVISOR_A if denial == "role" else FRANCHISEE
    target = STORE if denial == "role" else OTHER_STORE if denial == "store" else FOREIGN_STORE
    before = context.saved_facts()
    response = context.client.post(BASE + "/franchisee/reports",
        headers={**context.headers(subject), "Idempotency-Key": "denied-form"},
        json={"storeId": target, "category": "equipment", "message": MESSAGE})
    assert response.status_code == 403
    assert context.saved_facts() == before


@pytest.mark.parametrize("read", ["inbox", "exact source"])
def test_signed_missing_durable_shell_owner_returns_http503_without_fake_source(signed_context, monkeypatch, read):
    context = signed_context
    report = _saved_report(context)
    before = context.saved_facts()
    with _signed_client(context.bundle, monkeypatch, missing_documents=True) as missing:
        endpoint = (BASE + "/notifications" if read == "inbox" else
                    BASE + "/franchisee/reports/" + report["reportId"])
        response = missing.client.get(endpoint, headers=missing.headers(SUPERVISOR_A))
    assert response.status_code == 503
    assert MESSAGE not in response.text
    assert context.saved_facts() == before


@pytest.mark.parametrize("module", ["operator_console", "unrelated-module"])
def test_signed_franchisee_requires_exact_portal_module_without_console_access(signed_context, module):
    context = signed_context
    report = _saved_report(context)
    assert context.client.get(BASE + "/notifications", headers=context.headers()).status_code == 403
    before = context.saved_facts()
    context.bundle.identity_store.set_account_scope(FRANCHISEE, _scope(module=module))
    response = context.client.post(BASE + "/franchisee/reports",
        headers={**context.headers(), "Idempotency-Key": "exact-module-mismatch"},
        json={"storeId": STORE, "category": "equipment", "message": MESSAGE})
    assert response.status_code == 403
    assert response.json()["detail"] == "module outside principal scope"
    assert context.saved_facts() == before
    assert context.saved_facts()[0] == [report]


JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"


def _attachment_input(filename: str, file_type: str, data: bytes) -> dict[str, str]:
    return {
        "filename": filename,
        "fileType": file_type,
        "contentBase64": base64.b64encode(data).decode("ascii"),
    }


def _photo_headers(context: SignedContext, key: str, subject: str = FRANCHISEE) -> dict[str, str]:
    return {
        **context.headers(subject),
        "Idempotency-Key": key,
        "If-Actor-Match": subject,
    }


def _saved_photo_report(
    context: SignedContext,
    *,
    key: str = "photo-report-idem-1",
    attachments: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    payload_files = attachments or [
        _attachment_input("cooler-leak.jpg", "image/jpeg", JPEG_BYTES),
        _attachment_input("panel.png", "image/png", PNG_BYTES),
        _attachment_input("counter.webp", "image/webp", WEBP_BYTES),
    ]
    body = {
        "storeId": STORE,
        "category": "equipment",
        "message": MESSAGE,
        "attachments": payload_files,
    }
    response = context.client.post(
        BASE + "/franchisee/reports",
        headers=_photo_headers(context, key),
        json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_signed_photo_report_roundtrip_descriptors_audit_and_authorized_download(signed_context):
    context = signed_context
    result = _saved_photo_report(context)
    report = result["report"]
    expected_raws = [
        ("cooler-leak.jpg", "image/jpeg", JPEG_BYTES),
        ("panel.png", "image/png", PNG_BYTES),
        ("counter.webp", "image/webp", WEBP_BYTES),
    ]
    descriptors = report["attachments"]
    assert len(descriptors) == 3
    for descriptor, (filename, file_type, raw) in zip(descriptors, expected_raws, strict=True):
        assert set(descriptor.keys()) == {"id", "filename", "fileType", "sizeBytes", "sha256"}
        assert descriptor["filename"] == filename
        assert descriptor["fileType"] == file_type
        assert descriptor["sizeBytes"] == len(raw)
        assert descriptor["sha256"] == sha256(raw).hexdigest()
    # Raw bytes / base64 must never appear in write response, report record, or audit event.
    for _, _, raw in expected_raws:
        b64 = base64.b64encode(raw).decode("ascii")
        assert b64 not in str(result)

    stored_reports, stored_audits = context.saved_facts()
    assert stored_reports == [report]
    matched_audits = [e for e in stored_audits if e.get("targetId") == report["reportId"]]
    assert len(matched_audits) == 1
    assert matched_audits[0]["metadata"]["attachments"] == descriptors
    for _, _, raw in expected_raws:
        assert base64.b64encode(raw).decode("ascii") not in str(matched_audits[0])

    # Franchisee view shows own saved report with safe descriptors only.
    view = context.client.get(BASE + "/franchisee", headers=context.headers())
    assert view.status_code == 200, view.text
    assert view.json()["meta"]["scope"] == {"subjectId": FRANCHISEE, "storeId": STORE}
    assert view.json()["reports"][0]["attachments"] == descriptors

    # Authorized current supervisors can read exact report and download verified bytes.
    for supervisor in (SUPERVISOR_A, SUPERVISOR_B):
        headers = context.headers(supervisor)
        source = context.client.get(
            BASE + "/franchisee/reports/" + report["reportId"],
            headers=headers,
        )
        assert source.status_code == 200, source.text
        assert source.json()["report"] == report
        for descriptor, (_, _, raw) in zip(descriptors, expected_raws, strict=True):
            download = context.client.get(
                f"{BASE}/franchisee/reports/{report['reportId']}/attachments/{descriptor['id']}/content",
                headers=headers,
            )
            assert download.status_code == 200, download.text
            assert download.content == raw
            assert download.headers["content-type"].startswith("application/octet-stream")
            assert download.headers["content-disposition"].startswith("attachment; filename=")
            assert "no-store" in download.headers["cache-control"]
            assert download.headers["x-content-type-options"] == "nosniff"
            assert download.headers["x-content-sha256"] == descriptor["sha256"]


def test_signed_photo_report_identical_replay_and_payload_mismatch_conflicts(signed_context):
    context = signed_context
    key = "photo-replay-conflict-key"
    first_attachment = _attachment_input("photo-a.jpg", "image/jpeg", JPEG_BYTES)
    body = {
        "storeId": STORE,
        "category": "equipment",
        "message": MESSAGE,
        "attachments": [first_attachment],
    }
    headers = _photo_headers(context, key)
    first = context.client.post(BASE + "/franchisee/reports", headers=headers, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["idempotentReplay"] is False
    before_facts = context.saved_facts()
    before_blobs = context.shell_owner().list_records(FRANCHISEE_REPORT_ATTACHMENTS)
    assert len(before_blobs) == 1

    # Exact replay returns same report with idempotentReplay=True and writes nothing new.
    replay = context.client.post(BASE + "/franchisee/reports", headers=headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotentReplay"] is True
    assert replay.json()["report"] == first.json()["report"]
    assert context.saved_facts() == before_facts
    assert context.shell_owner().list_records(FRANCHISEE_REPORT_ATTACHMENTS) == before_blobs

    # Same key with omitted attachments, changed filename, changed type, or changed bytes -> 409.
    conflicting_bodies = [
        {"storeId": STORE, "category": "equipment", "message": MESSAGE},
        {
            "storeId": STORE,
            "category": "equipment",
            "message": MESSAGE,
            "attachments": [_attachment_input("renamed.jpg", "image/jpeg", JPEG_BYTES)],
        },
        {
            "storeId": STORE,
            "category": "equipment",
            "message": MESSAGE,
            "attachments": [_attachment_input("photo-a.jpg", "image/png", PNG_BYTES)],
        },
        {
            "storeId": STORE,
            "category": "equipment",
            "message": MESSAGE,
            "attachments": [_attachment_input("photo-a.jpg", "image/jpeg", JPEG_BYTES + b"\x00")],
        },
    ]
    for conflict_body in conflicting_bodies:
        conflict = context.client.post(
            BASE + "/franchisee/reports",
            headers=headers,
            json=conflict_body,
        )
        assert conflict.status_code == 409, conflict.text
    assert context.saved_facts() == before_facts
    assert context.shell_owner().list_records(FRANCHISEE_REPORT_ATTACHMENTS) == before_blobs


def test_signed_photo_report_after_write_failure_rolls_back_all_records_and_bytes(
    signed_context, monkeypatch
):
    context = signed_context
    original_save_record = DurableShellRepository.save_record

    def fail_on_audit(self, collection, doc_id, record):
        if collection == AUDIT_EVENTS:
            raise RuntimeError("injected audit persistence failure")
        return original_save_record(self, collection, doc_id, record)

    monkeypatch.setattr(DurableShellRepository, "save_record", fail_on_audit)
    key = "rollback-photo-key"
    with pytest.raises(RuntimeError, match="injected audit persistence failure"):
        context.client.post(
            BASE + "/franchisee/reports",
            headers=_photo_headers(context, key),
            json={
                "storeId": STORE,
                "category": "equipment",
                "message": MESSAGE,
                "attachments": [_attachment_input("leak.jpg", "image/jpeg", JPEG_BYTES)],
            },
        )
    owner = context.shell_owner()
    assert owner.list_records(FRANCHISEE_REPORTS) == []
    assert owner.list_records(FRANCHISEE_REPORT_ATTACHMENTS) == []
    assert owner.list_records(AUDIT_EVENTS) == []
    assert owner.list_idempotency_records() == []


@pytest.mark.parametrize("denial", ["store", "tenant", "role", "anonymous"])
def test_signed_photo_download_requires_current_supervisor_scope(signed_context, denial):
    context = signed_context
    report = _saved_photo_report(context)["report"]
    attachment_id = report["attachments"][0]["id"]
    endpoint = f"{BASE}/franchisee/reports/{report['reportId']}/attachments/{attachment_id}/content"
    subjects = {
        "store": OTHER_STORE_SUPERVISOR,
        "tenant": FOREIGN_SUPERVISOR,
        "role": WRONG_ROLE,
    }
    headers = (
        context.headers(subjects[denial])
        if denial != "anonymous"
        else {
            "X-Subject-Id": SUPERVISOR_A,
            "X-Operator-Role": "field-lead",
            "X-Tenant-Id": TENANT,
            "X-Correlation-Id": CID,
        }
    )
    response = context.client.get(endpoint, headers=headers)
    assert response.status_code == (401 if denial == "anonymous" else 404)
    assert JPEG_BYTES not in response.content


def test_signed_photo_download_revocation_and_cross_report_attachment_isolation(signed_context):
    context = signed_context
    report_a = _saved_photo_report(context, key="photo-iso-a")["report"]
    report_b = _saved_photo_report(context, key="photo-iso-b")["report"]
    att_a = report_a["attachments"][0]["id"]
    endpoint_a = f"{BASE}/franchisee/reports/{report_a['reportId']}/attachments/{att_a}/content"
    cross_endpoint = f"{BASE}/franchisee/reports/{report_b['reportId']}/attachments/{att_a}/content"

    headers_a = context.headers(SUPERVISOR_A)
    assert context.client.get(endpoint_a, headers=headers_a).status_code == 200
    # Cross-report attachment ID must never download another report's bytes.
    cross = context.client.get(cross_endpoint, headers=headers_a)
    assert cross.status_code == 404
    assert JPEG_BYTES not in cross.content

    # Revoking supervisor A's store scope immediately denies download on existing token.
    context.bundle.identity_store.set_account_scope(SUPERVISOR_A, _scope(store=OTHER_STORE))
    revoked = context.client.get(endpoint_a, headers=headers_a)
    assert revoked.status_code == 404
    assert JPEG_BYTES not in revoked.content
    # Supervisor B still authorized.
    ok_b = context.client.get(endpoint_a, headers=context.headers(SUPERVISOR_B))
    assert ok_b.status_code == 200 and ok_b.content == JPEG_BYTES


def test_signed_photo_report_platform_event_binds_the_report_without_its_content(signed_context):
    context = signed_context
    saved = _saved_photo_report(context, key="platform-audit-photo-key")
    report = saved["report"]
    resource = "operator/shell/franchisee/reports/" + report["reportId"]
    [event] = context.bundle.audit_log.list_resource_events(
        tenant_id=TENANT, resource=resource, event_type="operator.shell.franchisee.report")
    assert (event.actor, event.action, event.outcome) == (FRANCHISEE, "report", "accepted")
    assert event.correlation_id == CID
    assert event.event_id == saved["auditEvent"]["auditEventId"]
    assert event.metadata["storeId"] == STORE and event.metadata["reportId"] == report["reportId"]
    content = str(event.to_dict())
    assert MESSAGE not in content
    for descriptor in report["attachments"]:
        assert not any(descriptor[key] in content for key in ("id", "filename", "sha256"))
    assert context.bundle.audit_log.list_resource_events(tenant_id=FOREIGN_TENANT, resource=resource,
        event_type="operator.shell.franchisee.report") == []


def test_signed_photo_report_requires_if_actor_match_428_and_rejects_mismatch_409(signed_context):
    context = signed_context
    body = {
        "storeId": STORE,
        "category": "equipment",
        "message": MESSAGE,
        "attachments": [_attachment_input("leak.jpg", "image/jpeg", JPEG_BYTES)],
    }
    before = context.saved_facts()

    missing_actor = context.client.post(
        BASE + "/franchisee/reports",
        headers={**context.headers(), "Idempotency-Key": "missing-actor-key"},
        json=body,
    )
    assert missing_actor.status_code == 428

    wrong_actor = context.client.post(
        BASE + "/franchisee/reports",
        headers={
            **context.headers(),
            "Idempotency-Key": "wrong-actor-key",
            "If-Actor-Match": SUPERVISOR_A,
        },
        json=body,
    )
    assert wrong_actor.status_code == 409
    assert context.saved_facts() == before
    assert context.shell_owner().list_records(FRANCHISEE_REPORT_ATTACHMENTS) == []


@pytest.mark.parametrize(
    "bad_attachments,secret_marker",
    [
        (
            [{"filename": "bad.jpg", "fileType": "image/jpeg", "contentBase64": "SECRET_NOT_BASE64!!!"}],
            "SECRET_NOT_BASE64",
        ),
        (
            [_attachment_input("spoofed.jpg", "image/jpeg", PNG_BYTES)],
            base64.b64encode(PNG_BYTES).decode("ascii"),
        ),
        (
            [_attachment_input("evil.svg", "image/svg+xml", b"<svg>SECRET_SVG_PAYLOAD</svg>")],
            base64.b64encode(b"<svg>SECRET_SVG_PAYLOAD</svg>").decode("ascii"),
        ),
        (
            [_attachment_input("../escape.jpg", "image/jpeg", JPEG_BYTES)],
            base64.b64encode(JPEG_BYTES).decode("ascii"),
        ),
        (
            [_attachment_input(f"p{i}.jpg", "image/jpeg", JPEG_BYTES) for i in range(11)],
            base64.b64encode(JPEG_BYTES).decode("ascii"),
        ),
        (
            [
                _attachment_input("big1.jpg", "image/jpeg", JPEG_BYTES + (b"\x01" * (2 * 1024 * 1024))),
                _attachment_input("big2.jpg", "image/jpeg", JPEG_BYTES + (b"\x02" * (2 * 1024 * 1024))),
            ],
            base64.b64encode(JPEG_BYTES).decode("ascii")[:16],
        ),
    ],
)
def test_signed_photo_validation_rejects_bad_inputs_without_echoing_raw_bytes(
    signed_context, bad_attachments, secret_marker
):
    context = signed_context
    before = context.saved_facts()
    response = context.client.post(
        BASE + "/franchisee/reports",
        headers=_photo_headers(context, "bad-photo-validation"),
        json={
            "storeId": STORE,
            "category": "equipment",
            "message": MESSAGE,
            "attachments": bad_attachments,
        },
    )
    assert response.status_code == 422, response.text
    assert secret_marker not in response.text
    assert context.saved_facts() == before
    assert context.shell_owner().list_records(FRANCHISEE_REPORT_ATTACHMENTS) == []


def test_signed_photo_download_corrupted_storage_returns_503(signed_context):
    context = signed_context
    report = _saved_photo_report(context, key="corrupt-storage-key")["report"]
    attachment_id = report["attachments"][0]["id"]
    endpoint = f"{BASE}/franchisee/reports/{report['reportId']}/attachments/{attachment_id}/content"

    # Corrupt stored bytes in the tenant-scoped document store (digest mismatch).
    tenant_store = TenantScopedDocumentStore(context.documents, TENANT)
    tampered = tenant_store.get(
        FRANCHISEE_REPORT_ATTACHMENTS,
        f"{report['reportId']}/{attachment_id}",
    )
    tampered["content"] = JPEG_BYTES[:-1] + b"\x00"
    tenant_store.put(
        FRANCHISEE_REPORT_ATTACHMENTS,
        f"{report['reportId']}/{attachment_id}",
        tampered,
    )

    corrupted = context.client.get(endpoint, headers=context.headers(SUPERVISOR_A))
    assert corrupted.status_code == 503
    assert tampered["content"] not in corrupted.content


def test_signed_photo_report_bytes_survive_fresh_app_reopen(tmp_path, monkeypatch):
    monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
    monkeypatch.setenv("ODP_DEPLOY_ENV", "test")
    db_path = tmp_path / "owned-fran004-photo-reopen.sqlite3"

    first_bundle = _durable_bundle(db_path)
    try:
        _seed_actual_masters_and_accounts(first_bundle)
        with _signed_client(first_bundle, monkeypatch) as first:
            saved = _saved_photo_report(
                first,
                key="reopen-photo-key",
                attachments=[_attachment_input("reopen.png", "image/png", PNG_BYTES)],
            )["report"]
    finally:
        first_bundle.engine.close()

    reopened_bundle = _durable_bundle(db_path)
    try:
        # Re-seed only in-memory identity/session accounts on the reopened bundle;
        # durable_documents (report, audit, attachment bytes) come strictly from SQLite.
        for subject, tenant, role, store in (
            (SUPERVISOR_A, TENANT, Role.REGIONAL_SUPERVISOR, STORE),
        ):
            reopened_bundle.identity_store.save_account(
                Account(
                    account_id=UUID(subject),
                    tenant_id=UUID(tenant),
                    username=subject,
                    email=subject + "@example.invalid",
                    display_name="Synthetic HTTP account " + subject,
                )
            )
            reopened_bundle.identity_store.set_account_roles(subject, [role])
            reopened_bundle.identity_store.set_account_scope(
                subject,
                _scope(tenant, store, module="operator_console"),
            )
        with _signed_client(reopened_bundle, monkeypatch) as reopened:
            descriptor = saved["attachments"][0]
            headers = reopened.headers(SUPERVISOR_A)
            source = reopened.client.get(
                BASE + "/franchisee/reports/" + saved["reportId"],
                headers=headers,
            )
            assert source.status_code == 200, source.text
            assert source.json()["report"] == saved
            download = reopened.client.get(
                f"{BASE}/franchisee/reports/{saved['reportId']}/attachments/{descriptor['id']}/content",
                headers=headers,
            )
            assert download.status_code == 200, download.text
            assert download.content == PNG_BYTES
            assert download.headers["x-content-sha256"] == sha256(PNG_BYTES).hexdigest()
    finally:
        reopened_bundle.engine.close()
