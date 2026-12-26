from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from shared.auth import DataClassification
from tests.integration.test_assisted_listing_intake_persistence import _replay_retained_url

HEADERS = {
    "x-subject-id": "operator-expansion-manager",
    "x-roles": "site_reviewer,expansion_user",
    "x-operator-role": "expansion-manager",
    "x-tenant-id": "tenant-a",
}


def _write_headers(key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    res = {
        **HEADERS,
        "Idempotency-Key": f"idem-{key}",
        "X-Correlation-Id": f"corr-{key}",
    }
    if extra:
        res.update(extra)
    return res


@pytest.fixture(autouse=True)
def reset_service_state():
    from modules.opsboard.application.network_listings import NetworkListingService

    # Reset in-memory singleton state
    NetworkListingService._state = {}


def test_tenant_isolation() -> None:
    client = TestClient(create_app())

    # Retained history keeps the actual tenant/read authorization boundary.
    submit_resp = _replay_retained_url(
        client.app, client,
        json={"url": "https://www.synthetic.example/detail-77120345.html", "heatZoneId": "HZ-01"},
        headers=_write_headers("tenant-isolation-submit"),
    )
    assert submit_resp.status_code == 200
    intake_id = submit_resp.json()["id"]

    # Try to access it with tenant-b -> expect 403 TENANT_SCOPE_DENIED (or default tenant isolation message)
    cross_tenant_headers = _write_headers("tenant-isolation-access", {"x-tenant-id": "tenant-b"})
    get_resp = client.get(
        f"/api/v1/operator/network-listings/intake/{intake_id}",
        headers=cross_tenant_headers,
    )
    assert get_resp.status_code == 403
    # May return default cross-tenant message from existing RBAC/ABAC engine
    assert (
        "tenant" in get_resp.json()["detail"].lower()
        or "tenant_scope_denied" in get_resp.json()["detail"].lower()
    )


def test_region_heatzone_scope_isolation() -> None:
    client = TestClient(create_app())

    # Retained history in HZ-01; restricted reads must still be denied.
    submit_resp = _replay_retained_url(
        client.app, client,
        json={"url": "https://www.synthetic.example/detail-77120345.html", "heatZoneId": "HZ-01"},
        headers=_write_headers("hz-isolation-submit"),
    )
    assert submit_resp.status_code == 200
    intake_id = submit_resp.json()["id"]

    # Access it with scope restricted only to HZ-02 -> expect 403 SCOPE_DENIED (or region outside scope)
    restricted_headers = _write_headers("hz-isolation-access", {"x-region-ids": "HZ-02"})
    get_resp = client.get(
        f"/api/v1/operator/network-listings/intake/{intake_id}",
        headers=restricted_headers,
    )
    assert get_resp.status_code == 403
    assert (
        "region" in get_resp.json()["detail"].lower()
        or "scope_denied" in get_resp.json()["detail"].lower()
    )


def test_ownership_enforcement() -> None:
    client = TestClient(create_app())

    # Submit intake as user-a (Staff role)
    headers_user_a = _write_headers(
        "ownership-user-a",
        {
            "x-subject-id": "00000000-0000-0000-0000-000000000101",
            "x-roles": "expansion_user",
            "x-operator-role": "expansion-staff",
        },
    )
    submit_resp = _replay_retained_url(
        client.app, client,
        json={
            "url": "https://www.synthetic.example/detail-ownership-unique.html",
            "heatZoneId": "HZ-01",
        },
        headers=headers_user_a,
    )
    assert submit_resp.status_code == 200
    intake_id = submit_resp.json()["id"]

    # Try to access/correct as user-b (another Staff role) -> expect 403 OWNERSHIP_REQUIRED
    headers_user_b = _write_headers(
        "ownership-user-b",
        {
            "x-subject-id": "user-b",
            "x-roles": "expansion_user",
            "x-operator-role": "expansion-staff",
        },
    )
    correct_resp = client.post(
        f"/api/v1/operator/network-listings/intake/{intake_id}/correct",
        json={
            "fields": {"address": "新北市板橋區府中路 99 號 1F"},
            "reason": "勘誤地址",
            "riskSummary": "修改地址會改變比對結果。",
            "riskAcknowledged": True,
            "actorRoleId": "expansionManager",
        },
        headers=headers_user_b,
    )
    assert correct_resp.status_code == 403
    assert correct_resp.json()["detail"] == "OWNERSHIP_REQUIRED"


def test_self_review_prohibition() -> None:
    client = TestClient(create_app())

    # Submit intake as user-a (who is a Manager)
    # Manager authority requires the verified site_reviewer platform role.
    headers_user_a = _write_headers(
        "self-review-manager",
        {
            "x-subject-id": "00000000-0000-0000-0000-000000000101",
            "x-roles": "site_reviewer,expansion_user",
            "x-operator-role": "expansion-manager",
        },
    )
    submit_resp = _replay_retained_url(
        client.app, client, outcome="REVISION", target="L-2024",
        json={"url": "https://www.synthetic.example/detail-88520242.html", "heatZoneId": "HZ-01"},
        headers=headers_user_a,
    )
    assert submit_resp.status_code == 200
    intake_id = submit_resp.json()["id"]

    # The submitter may request promotion, but may not review their own request.
    promote_resp = client.post(
        f"/api/v1/operator/network-listings/intake/{intake_id}/promote",
        json={
            "reason": "自我核准",
            "riskSummary": "自我核准展店",
            "riskAcknowledged": True,
            "actorRoleId": "expansionManager",
        },
        headers=headers_user_a,
    )
    assert promote_resp.status_code == 200
    promote_data = promote_resp.json()
    assert promote_data["status"] == "PENDING_REVIEW"

    self_review_resp = client.post(
        f"/api/v1/promotion-decisions/{promote_data['promotion_decision_id']}/actions/review",
        json={
            "decision": "APPROVE",
            "reason": "自我核准",
            "risk_acknowledged": True,
        },
        headers={
            **_write_headers("self-review-manager-review"),
            "x-subject-id": "00000000-0000-0000-0000-000000000101",
            "If-Match": f'W/"{promote_data["version"]}"',
        },
    )
    assert self_review_resp.status_code == 403
    assert self_review_resp.json()["code"] == "SELF_REVIEW_DENIED"

    # Prove independent review authority using a rejection, which requires no
    # admitted scoring infrastructure. Actual approved score dispatch is proven
    # separately against PostgreSQL, not by the in-memory UI fixture.
    independent_review_resp = client.post(
        f"/api/v1/promotion-decisions/{promote_data['promotion_decision_id']}/actions/review",
        json={
            "decision": "REJECT",
            "reason": "獨立覆核：來源尚未通過驗證",
            "risk_acknowledged": True,
        },
        headers={
            **_write_headers("independent-review-manager"),
            "x-subject-id": "00000000-0000-0000-0000-000000000102",
            "If-Match": f'W/"{promote_data["version"]}"',
        },
    )
    assert independent_review_resp.status_code == 200
    assert independent_review_resp.json()["status"] == "REJECTED"


def test_second_actor_segregation() -> None:
    from fastapi import FastAPI

    from apps.api.app.routes.operator_modules.network_listings import (
        create_network_listings_sub_router,
    )
    from apps.api.oday_api.security.dependencies import require_operator_permission
    from modules.opsboard.application.network_listings import NetworkListingService
    from shared.auth import Action

    # The first actor is persisted server-side; a request header cannot attest
    # who proposed the merge or replace that actor with somebody else.
    service = NetworkListingService()
    service._listing("L-2029")["proposer"] = "user-a"
    app = FastAPI()
    app.include_router(create_network_listings_sub_router(
        service, require_view_permission_fn=require_operator_permission("listing",Action.VIEW),
        require_write_permission_fn=require_operator_permission("listing",Action.UPDATE),
    ),prefix="/api/v1/operator")
    client = TestClient(app)
    headers_user_a = _write_headers(
        "second-actor-segregation",
        {
            "x-subject-id": "user-a",
            "x-roles": "expansion_user,site_reviewer",
            "x-operator-role": "expansion-manager",
            "x-first-actor-id": "different-forged-first-actor",
        },
    )
    merge_resp = client.post(
        "/api/v1/operator/network-listings/listings/L-2029/merge",
        json={
            "targetListingId": "L-2025",
            "reason": "重複來源",
            "riskSummary": "合併可能導致數據覆蓋",
            "riskAcknowledged": True,
            "actorRoleId": "expansionManager",
        },
        headers=headers_user_a,
    )
    assert merge_resp.status_code == 409
    assert merge_resp.json()["detail"] == "SECOND_ACTOR_REQUIRED"


def test_risk_acknowledgement_required() -> None:
    client = TestClient(create_app())

    # Use retained history, then exercise the real correction risk guard.
    submit_resp = _replay_retained_url(
        client.app, client,
        json={"url": "https://www.synthetic.example/detail-77120345.html", "heatZoneId": "HZ-01"},
        headers=_write_headers("risk-ack-submit"),
    )
    assert submit_resp.status_code == 200
    intake_id = submit_resp.json()["id"]

    # Try correct identity fields without riskAcknowledged -> expect 422 RISK_ACKNOWLEDGEMENT_REQUIRED
    bad_correct = client.post(
        f"/api/v1/operator/network-listings/intake/{intake_id}/correct",
        json={
            "fields": {"address": "新北市板橋區府中路 99 號 1F"},
            "reason": "勘誤地址",
            "riskSummary": "修改地址會改變比對結果。",
            "riskAcknowledged": False,
            "actorRoleId": "expansionManager",
        },
        headers=_write_headers("risk-ack-correct"),
    )
    assert bad_correct.status_code == 422
    assert "RISK_ACKNOWLEDGEMENT_REQUIRED" in bad_correct.json()["detail"]


def test_legal_hold_conflict() -> None:
    # Set hasLegalHold or legalHold on the listing or intake and try to archive
    # For testing, we can patch listing's legalHold attribute or test our authorizer
    from modules.listing.application.intake_authorization import authorize_intake_action
    from shared.auth import Principal, Role, Scope

    scope = Scope(tenant_id="tenant-a")
    principal = Principal(subject_id="user-a", roles=frozenset({Role.SITE_REVIEWER}), scope=scope)

    # Calling purge/archive with has_legal_hold=True should raise legal hold conflict
    with pytest.raises(Exception) as excinfo:
        authorize_intake_action(
            principal,
            "purge",
            resource={"tenantId": "tenant-a"},
            has_legal_hold=True,
        )
    assert "LEGAL_HOLD_CONFLICT" in str(excinfo.value)


def test_residency_compliance() -> None:
    from modules.listing.application.intake_authorization import authorize_intake_action
    from shared.auth import Principal, Role, Scope

    scope = Scope(tenant_id="tenant-a")
    principal = Principal(subject_id="user-a", roles=frozenset({Role.SITE_REVIEWER}), scope=scope)

    # Calling export with is_residency_compliant=False should raise residency denied
    with pytest.raises(Exception) as excinfo:
        authorize_intake_action(
            principal,
            "export",
            resource={"tenantId": "tenant-a"},
            is_residency_compliant=False,
        )
    assert "RESIDENCY_DENIED" in str(excinfo.value)


@pytest.mark.parametrize("classification", [None, "UNRECOGNIZED", "CREDENTIAL", "RESTRICTED"])
def test_canonical_field_mask_requires_known_classification_even_at_highest_clearance(classification):
    from modules.listing.application.intake_authorization import mask_intake
    from shared.auth import Principal, Scope

    principal = Principal(subject_id="synthetic-high-clearance",
        scope=Scope(tenant_id="tenant-a", clearance=DataClassification.HIGHLY_RESTRICTED))
    original = {"fields": [{"field_path": "synthetic", "classification": classification,
        "parsed": "private-parser-value", "normalized": "private-normalized-value",
        "corrected": "private-correction-value", "effective": "actual-saved-value"}]}
    field = mask_intake(principal, original)["fields"][0]
    if classification == "RESTRICTED":
        assert field["effective"] == "actual-saved-value"
    else:
        assert all(field[key] is None for key in ("parsed", "normalized", "corrected", "effective"))
        assert field["masked"] and field["mask_reason_code"] == "FIELD_MASKED"
    assert original["fields"][0]["effective"] == "actual-saved-value"


def test_data_classification_masking() -> None:
    from modules.listing.application.intake_authorization import mask_intake
    from shared.auth import Principal, Scope

    # Low clearance (PUBLIC)
    scope = Scope(tenant_id="tenant-a", clearance=DataClassification.PUBLIC)
    principal = Principal(subject_id="user-a", scope=scope)

    intake = {
        "id": "IN-3001",
        "parsedFields": {
            "address": {"correctedValue": "Taipei"},
            "rent": {"correctedValue": 10000},
            "contactPhone": {"correctedValue": "0912345678"},
        },
    }

    masked = mask_intake(principal, intake)
    assert masked["parsedFields"]["address"]["correctedValue"] is None
    assert masked["parsedFields"]["address"]["masked"] is True
    assert masked["parsedFields"]["address"]["mask_reason_code"] == "FIELD_MASKED"

    assert masked["parsedFields"]["contactPhone"]["correctedValue"] is None
    assert masked["parsedFields"]["contactPhone"]["masked"] is True
    assert masked["parsedFields"]["contactPhone"]["mask_reason_code"] == "FIELD_MASKED"


def test_audit_event_recorded_on_deny() -> None:
    from fastapi import HTTPException

    from modules.listing.application.intake_authorization import authorize_intake_action
    from shared.audit import InMemoryAuditLog
    from shared.auth import ANONYMOUS

    audit_log = InMemoryAuditLog()

    with pytest.raises(HTTPException):
        authorize_intake_action(
            ANONYMOUS,
            "view",
            resource={"tenantId": "tenant-a"},
            audit_log=audit_log,
            correlation_id="corr-deny-123",
        )

    events = audit_log.list_events(correlation_id="corr-deny-123")
    assert len(events) == 1
    assert events[0].outcome == "deny"
    assert events[0].correlation_id == "corr-deny-123"


def test_staff_view_own_only_filtering() -> None:
    client = TestClient(create_app())

    # Submit intake as user-a (Staff)
    headers_user_a = _write_headers(
        "filter-staff-a",
        {
            "x-subject-id": "user-a",
            "x-roles": "expansion_user",
            "x-operator-role": "expansion-staff",
        },
    )
    submit_a = _replay_retained_url(
        client.app, client,
        json={"url": "https://www.synthetic.example/detail-filter-a.html", "heatZoneId": "HZ-01"},
        headers=headers_user_a,
    )
    assert submit_a.status_code == 200
    intake_a_id = submit_a.json()["id"]

    # Submit intake as user-b (Staff)
    headers_user_b = _write_headers(
        "filter-staff-b",
        {
            "x-subject-id": "user-b",
            "x-roles": "expansion_user",
            "x-operator-role": "expansion-staff",
        },
    )
    submit_b = _replay_retained_url(
        client.app, client,
        json={"url": "https://www.synthetic.example/detail-filter-b.html", "heatZoneId": "HZ-01"},
        headers=headers_user_b,
    )
    assert submit_b.status_code == 200
    intake_b_id = submit_b.json()["id"]

    # Now get all network listings as user-a -> should only see intake_a, not intake_b
    get_a = client.get(
        "/api/v1/operator/network-listings",
        headers=headers_user_a,
    )
    assert get_a.status_code == 200
    assisted_intakes_a = get_a.json().get("assistedIntakes", [])
    intake_ids_a = [i["id"] for i in assisted_intakes_a]
    assert intake_a_id in intake_ids_a
    assert intake_b_id not in intake_ids_a

    # Now list intakes as user-a -> should only see intake_a, not intake_b
    list_intakes_a = client.get(
        "/api/v1/operator/network-listings/intake",
        headers=headers_user_a,
    )
    assert list_intakes_a.status_code == 200
    list_ids_a = [i["id"] for i in list_intakes_a.json()["items"]]
    assert intake_a_id in list_ids_a
    assert intake_b_id not in list_ids_a



@pytest.mark.parametrize("clearance", [
    DataClassification.PUBLIC, DataClassification.INTERNAL,
    DataClassification.CONFIDENTIAL, DataClassification.RESTRICTED,
    DataClassification.HIGHLY_RESTRICTED,
])
@pytest.mark.parametrize("historical_scope", ["own", "foreign-tenant", "excluded-heat-zone"])
def test_http_intake_projection_omits_internal_match_history_at_every_clearance_and_scope(
    clearance, historical_scope,
):
    import json
    from copy import deepcopy

    from modules.listing.application.intake_authorization import mask_intake
    from modules.opsboard.application.network_listings import InMemoryAssistedIntakeRepository
    from shared.auth import Principal, Role, Scope

    target = {
        "targetListingId": "history-only-listing-identifier",
        "tenantId": "tenant-b" if historical_scope == "foreign-tenant" else "tenant-a",
        "heatZoneId": "HZ-EXCLUDED" if historical_scope == "excluded-heat-zone" else "HZ-01",
        "confidence": 0.63,
        "agreeingSignals": ["history-only-private-address"],
        "contradictingSignals": ["history-only-broker-phone"],
        "candidates": [{"targetListingId": "history-only-other-candidate"}],
    }
    original = {
        "id": "intake-history-projection", "tenantId": "tenant-a", "heatZoneId": "HZ-01",
        "matchResult": {"targetListingId": "current-visible-listing", "confidence": None},
        "parsedFields": {},
        "auditEvents": [
            {"id": "decision-history", "action": "intake.decide.revise", "metadata": {
                "reason": "Preserve existing audit reason",
                "beforeAfter": {
                    "stage": {"before": "NEEDS_REVIEW", "after": "READY"},
                    "target_rent": {"before": 60000, "after": 55000},
                    "matchResult": {"before": deepcopy(target), "after": deepcopy(target)},
                },
            }},
            {"id": "unrelated-history", "metadata": {"beforeAfter": {"version": {"before": 1, "after": 2}}}},
            {"id": "without-metadata", "action": "intake.submitted"},
        ],
    }
    repository = InMemoryAssistedIntakeRepository()
    repository.save_intake(original)
    stored_before = deepcopy(repository.get_intake(original["id"]))
    input_record = repository.get_intake(original["id"])
    principal = Principal(
        "scoped-history-reader", roles=frozenset({Role.SITE_REVIEWER}),
        scope=Scope(tenant_id="tenant-a", heat_zone_ids=frozenset({"HZ-01"}), clearance=clearance),
    )
    projected = mask_intake(principal, input_record)
    expected_events = deepcopy(stored_before["auditEvents"])
    del expected_events[0]["metadata"]["beforeAfter"]["matchResult"]
    assert projected["auditEvents"] == expected_events
    assert projected["matchResult"] == stored_before["matchResult"]
    serialized = json.dumps(projected)
    for marker in ("history-only-listing-identifier", "history-only-private-address",
                   "history-only-broker-phone", "history-only-other-candidate"):
        assert marker not in serialized
    assert input_record == stored_before
    assert repository.get_intake(original["id"]) == stored_before


@pytest.mark.parametrize("layout", ["fields", "parsedFields"])
@pytest.mark.parametrize("upstream_masked", [False, True])
def test_masked_field_values_and_correction_reasons_share_the_original_policy(layout, upstream_masked):
    from copy import deepcopy

    from modules.listing.application.intake_authorization import mask_intake
    from shared.auth import Principal, Scope

    principal = Principal(subject_id="synthetic-mask-reader", scope=Scope(tenant_id="tenant-a",
        clearance=DataClassification.HIGHLY_RESTRICTED if upstream_masked else DataClassification.PUBLIC))
    reasons = {"correction_reason": "PRIVATE_SNAKE_REASON", "correctionReason": "PRIVATE_CAMEL_REASON"}
    if layout == "fields":
        values = {key: "PRIVATE_FIELD_VALUE" for key in ("parsed", "normalized", "corrected", "effective")}
        original = {"fields": [{"field_path": "contactPhone", "classification": "RESTRICTED", "masked": upstream_masked, **values, **reasons}]}
    else:
        values = {key: "PRIVATE_FIELD_VALUE" for key in ("sourceValue", "normalizedValue", "correctedValue")}
        original = {"parsedFields": {"contactPhone": {"masked": upstream_masked, **values, **reasons}}}
    retained = deepcopy(original)
    masked = mask_intake(principal, original)
    field = masked["fields"][0] if layout == "fields" else masked["parsedFields"]["contactPhone"]
    assert field["masked"] is True and field["mask_reason_code"] == "FIELD_MASKED"
    assert all(field[key] is None for key in (*values, *reasons))
    assert original == retained  # Read projection never erases the retained evidence.


@pytest.mark.parametrize("layout", ["fields", "parsedFields"])
def test_authorized_unmasked_correction_reason_is_retained(layout):
    from modules.listing.application.intake_authorization import mask_intake
    from shared.auth import Principal, Scope

    principal = Principal(subject_id="synthetic-allowed-reader", scope=Scope(tenant_id="tenant-a", clearance=DataClassification.HIGHLY_RESTRICTED))
    field = {"field_path": "contactPhone", "classification": "RESTRICTED", "effective": "saved-value",
        "correctedValue": "saved-value", "masked": False, "correction_reason": "Authorized reason", "correctionReason": "Authorized reason"}
    original = {"fields": [field]} if layout == "fields" else {"parsedFields": {"contactPhone": field}}
    projected = mask_intake(principal, original)
    actual = projected["fields"][0] if layout == "fields" else projected["parsedFields"]["contactPhone"]
    assert actual["correction_reason"] == actual["correctionReason"] == "Authorized reason"


@pytest.mark.parametrize("classification,clearance,upstream_masked,denied", [
    (None, DataClassification.HIGHLY_RESTRICTED, False, True),
    ("FUTURE_CLASS", DataClassification.HIGHLY_RESTRICTED, False, True),
    ("INTERNAL", DataClassification.PUBLIC, False, True),
    ("INTERNAL", DataClassification.HIGHLY_RESTRICTED, True, True),
    ("INTERNAL", DataClassification.HIGHLY_RESTRICTED, False, False),
])
def test_native_parser_confidence_and_reason_follow_original_field_mask(
        classification, clearance, upstream_masked, denied):
    from copy import deepcopy

    from modules.listing.application.intake_authorization import mask_intake
    from shared.auth import Principal, Scope

    principal = Principal(subject_id="synthetic-history-reader", scope=Scope(tenant_id="tenant-a", clearance=clearance))
    field = {"field_path": "address", "classification": classification, "parsed": "PRIVATE_PARSER_VALUE",
        "normalized": "PRIVATE_NORMALIZED", "corrected": "PRIVATE_PROPOSAL", "confidence": .875,
        "correction_reason": "PRIVATE_PROPOSAL_REASON", "masked": upstream_masked}
    original = {"fields": [field]}
    before = deepcopy(original)
    actual = mask_intake(principal, original)["fields"][0]
    if denied:
        assert actual["masked"] is True and actual["mask_reason_code"] == "FIELD_MASKED"
        assert all(actual[key] is None for key in ("parsed", "normalized", "corrected", "confidence", "correction_reason"))
    else:
        assert all(actual[key] == field[key] for key in field)
    assert original == before


# --- Access records of retained V1 Intakes ---------------------------------
#
# ``apps/api/app/routes/listings.py`` refuses some callers itself, outside the
# shared matrix above. The table names every such refusal on a retained row. All
# rows are synthetic and process-local; the PostgreSQL suites cover the rollback.

V1_TENANT, V1_OTHER_TENANT = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"
V1_MANAGER, V1_REVIEWER = "00000000-0000-0000-0000-000000000101", "00000000-0000-0000-0000-000000000102"
INTAKE, ASSIGNMENT, SLA, JOB, PROMOTION, DECISION, CORRECTION = (
    f"00000000-0000-0000-0000-000000000a{index:02d}" for index in range(1, 8))
CORRELATION = "00000000-0000-0000-0000-000000000990"
RISK = {"reason": "Synthetic governed reason", "risk_acknowledged": True}
REASON = {"reason": "Synthetic governed reason"}
DUE = "2099-01-01T00:00:00Z"

V1_ENTRIES = {
    "getIntake": ("GET", f"/intakes/{INTAKE}", None),
    "proposeCorrection": ("POST", f"/intakes/{INTAKE}/corrections", {
        **RISK, "field_path": "floor", "corrected_value": "2F"}),
    "assignIntake": ("PUT", f"/intakes/{INTAKE}/assignment", {
        **REASON, "owner_subject_id": V1_REVIEWER, "owner_role": "expansion-staff", "due_at": DUE}),
    "cancelIntake": ("POST", f"/intakes/{INTAKE}/actions/cancel", REASON),
    "quarantineIntake": ("POST", f"/intakes/{INTAKE}/actions/quarantine", RISK),
    "reopenIntake": ("POST", f"/intakes/{INTAKE}/actions/reopen", RISK),
    "retryJob": ("POST", f"/jobs/{JOB}/retry", {**RISK, "checkpoint": "PARSING"}),
    "getJobReceipt": ("GET", f"/jobs/{JOB}/receipt", None),
    "requestCandidatePromotion": ("POST", f"/intakes/{INTAKE}/promotion-requests", {
        **RISK, "target_format_code": "FORMAT-B", "gate_snapshot_sha256": "a" * 64}),
    "getIntakePromotionDecision": ("GET", f"/intakes/{INTAKE}/promotion-decision", None),
    "getPromotionDecision": ("GET", f"/promotion-decisions/{PROMOTION}", None),
    "reviewPromotionDecision": ("POST", f"/promotion-decisions/{PROMOTION}/actions/review", {
        **RISK, "decision": "REJECT"}),
    "getIdentityDecision": ("GET", f"/identity-decisions/{DECISION}", None),
    "reviewIdentityDecision": ("POST", f"/identity-decisions/{DECISION}/actions/review", {
        **RISK, "decision": "APPROVE"}),
    "requestIdentityDecisionReversal": ("POST", f"/identity-decisions/{DECISION}/actions/reverse", RISK),
    "claimAssignment": ("POST", f"/assignments/{ASSIGNMENT}/actions/claim", REASON),
    "transferAssignment": ("POST", f"/assignments/{ASSIGNMENT}/actions/transfer", {
        **REASON, "target_owner_subject_id": V1_REVIEWER, "target_owner_role": "expansion_user",
        "handoff_note": "Synthetic handoff"}),
    "completeAssignment": ("POST", f"/assignments/{ASSIGNMENT}/actions/complete", REASON),
    "listAssignmentTransferTargets": ("GET", f"/assignments/{ASSIGNMENT}/transfer-targets", None),
    "pauseSla": ("POST", f"/sla-instances/{SLA}/actions/pause", {
        "reason": "Synthetic approved hold", "expected_resume_at": DUE}),
    "resumeSla": ("POST", f"/sla-instances/{SLA}/actions/resume", REASON),
}
_ON_INTAKE = ["getIntake", "proposeCorrection", "assignIntake", "cancelIntake", "quarantineIntake", "reopenIntake",
              "requestCandidatePromotion", "getIntakePromotionDecision"]
_ON_ASSIGNMENT = ["claimAssignment", "transferAssignment", "completeAssignment", "listAssignmentTransferTargets"]
_ON_SLA = ["pauseSla", "resumeSla"]
_ON_CHILD = [name for name in V1_ENTRIES if name not in _ON_INTAKE]
V1_REFUSALS = [
    *((name, "foreign-intake", "TENANT_SCOPE_DENIED") for name in _ON_INTAKE),
    *((name, "foreign-row", "TENANT_SCOPE_DENIED") for name in _ON_CHILD),
    *((name, "foreign-intake", "TENANT_SCOPE_DENIED") for name in [
        "retryJob", "reviewPromotionDecision", *_ON_ASSIGNMENT, *_ON_SLA]),
    *((name, "dangling", "SCOPE_DENIED") for name in [
        "getPromotionDecision", "reviewPromotionDecision", *_ON_ASSIGNMENT, *_ON_SLA]),
    *((name, "scope", "SCOPE_DENIED") for name in V1_ENTRIES),
    *((name, "role", "ROLE_DENIED") for name in V1_ENTRIES if name != "listAssignmentTransferTargets"),
    *((name, "moved", "SCOPE_DENIED") for name in [
        "proposeCorrection", "assignIntake", "cancelIntake", "claimAssignment", "transferAssignment",
        "completeAssignment", "reviewIdentityDecision"]),
    *((name, "registry", "ROLE_DENIED") for name in [
        "claimAssignment", "transferAssignment", "completeAssignment", *_ON_SLA]),
    ("assignIntake", "registry", "ASSIGNMENT_SCOPE_DENIED"),
    ("listAssignmentTransferTargets", "registry", "OWNERSHIP_REQUIRED"),
    *((name, "command-registry", "OWNERSHIP_REQUIRED") for name in [
        "claimAssignment", "transferAssignment", "completeAssignment"]),
    ("assignIntake", "command-registry", "ASSIGNMENT_SCOPE_DENIED"),
    ("pauseSla", "command-registry", "SLA_PAUSE_DENIED"),
    ("resumeSla", "command-registry", "ROLE_DENIED"),
    *((name, "self-review", "SELF_REVIEW_DENIED") for name in [
        "reopenIntake", "reviewPromotionDecision", "reviewIdentityDecision"]),
    *((name, "masked", "FIELD_MASKED") for name in ["proposeCorrection", "reviewIdentityDecision"]),
    ("reviewPromotionDecision", "test-control", "TEST_CONTROL_DENIED"),
]


class _RetainedCase:
    """One retained Intake with every child row, behind the real V1 router."""

    def __init__(self, name, monkeypatch, audit_log=None):
        from fastapi import FastAPI

        from apps.api.app.routes import listings
        from shared.audit import InMemoryAuditLog
        from tests.intake_workflow_fixture import (
            SyntheticIntakeWorkflowPolicy,
            seed_synthetic_assignment_workflow,
            seed_synthetic_sla,
        )

        self.name, self.monkeypatch = name, monkeypatch
        self.policy, self.headers = SyntheticIntakeWorkflowPolicy(), {}
        self.store, self.audit_log = listings.AssistedIntakeStore(), audit_log or InMemoryAuditLog()
        scope = {"tenant_id": V1_TENANT, "heat_zone_id": "synthetic-zone"}
        linked = {"intake_id": INTAKE, "tenant_id": V1_TENANT, "version": 1, "scope": dict(scope)}
        store = self.store
        self.intake = store.intakes[INTAKE] = {
            "intake_id": INTAKE, "intake_method": "URL", "original_url": "https://example.invalid/synthetic",
            "scope": dict(scope), "version": 1, "submitted_by": V1_MANAGER, "assigned_to": V1_MANAGER,
            "submitted_at": "2026-10-10T00:00:00Z", "updated_at": "2026-10-10T00:00:00Z",
            "correlation_id": INTAKE, "processing_history": [], "audit": [],
            "state": {"quarantineIntake": "NEEDS_REVIEW", "reviewIdentityDecision": "NEEDS_REVIEW",
                      "requestCandidatePromotion": "READY", "reopenIntake": "QUARANTINED",
                      "retryJob": "FAILED", "completeAssignment": "READY"}.get(name, "AWAITING_ASSISTED_ENTRY"),
            "fields": [{"field_path": "floor", "classification": "INTERNAL", "parsed": "1F", "normalized": "1F",
                        "corrected": None, "effective": "1F", "masked": False}],
        }
        self.job = store.jobs[JOB] = {
            **linked, "job_id": JOB, "status": "FAILED", "delivery_state": "DEAD_LETTER", "checkpoint": "PARSING",
            "attempt": 1, "correlation_id": INTAKE}
        self.promotion = store.promotions[PROMOTION] = {
            **linked, "promotion_decision_id": PROMOTION, "status": "PENDING_REVIEW", "proposer": V1_REVIEWER,
            "proposer_subject_id": V1_REVIEWER, "audit_event_id": INTAKE, "correlation_id": INTAKE}
        self.correction = store.corrections[CORRECTION] = {
            **linked, "correction_id": CORRECTION, "status": "PENDING_REVIEW", "proposer": V1_REVIEWER,
            "field_path": "floor", "corrected_value": "2F", "field_classification": "INTERNAL", "intake_version": 1}
        self.decision = store.decisions[DECISION] = {
            **linked, "decision_id": DECISION, "status": "PENDING_REVIEW", "action": "identity_correction",
            "correction_id": CORRECTION, "proposer": V1_REVIEWER, "resource_versions": {}, "job_id": None,
            "correlation_id": INTAKE, "audit_event_id": INTAKE}
        self.assignment = {
            **linked, "assignment_id": ASSIGNMENT, "due_at": DUE, "correlation_id": INTAKE, "audit_event_id": INTAKE,
            "owner_subject_id": V1_MANAGER, "owner_role": "expansion_user",
            "status": {"assignIntake": "UNASSIGNED", "completeAssignment": "CLAIMED"}.get(name, "ASSIGNED")}
        self.sla = {
            **linked, "sla_instance_id": SLA, "due_at": DUE, "correlation_id": INTAKE, "audit_event_id": INTAKE,
            "paused_duration_seconds": 0, "state": "PAUSED" if name == "resumeSla" else "ON_TRACK"}
        if name in _ON_SLA:
            seed_synthetic_sla(self.sla, paused=name == "resumeSla")
            store.slas[SLA] = self.sla
        else:
            store.assignments[ASSIGNMENT] = self.assignment
            state = self.intake["state"]
            seed_synthetic_assignment_workflow(store, self.assignment, self.intake)
            self.intake["state"] = state
        app = FastAPI()
        app.include_router(listings.create_assisted_intake_router(
            store, audit_log=self.audit_log, workflow_policy=self.policy), prefix="/api/v1")
        self.client = TestClient(app, raise_server_exceptions=False)

    def refuse(self, cause):
        """Arrange exactly one reason to refuse the caller."""
        own = (self.assignment if self.name in _ON_ASSIGNMENT else self.sla if self.name in _ON_SLA
               else self.job if "Job" in self.name else self.promotion if "Promotion" in self.name
               else self.decision)
        if cause == "foreign-intake":
            self.intake["scope"]["tenant_id"] = V1_OTHER_TENANT
        elif cause == "foreign-row":
            own["tenant_id"] = V1_OTHER_TENANT
        elif cause == "dangling":
            del self.store.intakes[INTAKE]
        elif cause == "scope":
            self.headers["x-heat-zone-ids"] = "synthetic-other-zone"
        elif cause == "role":
            self.headers["x-roles"] = "pricing_manager"
        elif cause == "moved":
            # The case leaves the caller's scope after the route's check, before the command's.
            self.headers["x-heat-zone-ids"] = "synthetic-zone"
            transaction, intake = self.store.transaction, self.intake

            def moves_first():
                intake["scope"]["heat_zone_id"] = "synthetic-other-zone"
                return transaction()

            self.monkeypatch.setattr(self.store, "transaction", moves_first)
        elif cause in {"registry", "command-registry"}:
            def withdrawn(*_args, **_kwargs):
                raise PermissionError("Synthetic registry grant was withdrawn")

            allowed = [None] if cause == "command-registry" else []

            def withdrawn_later(*args, **kwargs):
                return allowed.pop() if allowed else withdrawn()

            if self.name == "assignIntake":
                original = self.policy.resolve_assignment
                self.monkeypatch.setattr(self.policy, "resolve_assignment", lambda *args, **kwargs: (
                    original(*args, **kwargs) if allowed and allowed.pop() is None else withdrawn()))
            else:
                self.monkeypatch.setattr(self.policy, "authorize_sla_actor", withdrawn_later)
        elif cause == "self-review":
            self.promotion["proposer"] = self.promotion["proposer_subject_id"] = V1_MANAGER
            self.decision["proposer"] = V1_MANAGER
            self.intake["pending_quarantine_release"] = {"proposer": V1_MANAGER}
        elif cause == "masked":
            self.intake["fields"][0]["masked"] = True
        elif cause == "test-control":
            self.monkeypatch.delenv("CI", raising=False)
            self.headers["x-odp-test-fault"] = "score-failure"

    def call(self, **headers):
        method, path, body = V1_ENTRIES[self.name]
        return self.client.request(method, f"/api/v1{path}", json=body, headers={
            "x-subject-id": V1_MANAGER, "x-tenant-id": V1_TENANT, "x-roles": "site_reviewer,expansion_user",
            "Idempotency-Key": "synthetic-retained-access", "If-Match": 'W/"1"',
            "x-correlation-id": CORRELATION, **self.headers, **headers})

    def access(self):
        return [event for event in self.audit_log.list_events() if event.event_type == "security.authorization"]


def _state(store):
    from copy import deepcopy

    return deepcopy({name: getattr(store, name) for name in (
        "intakes", "assignments", "slas", "jobs", "promotions", "decisions", "corrections", "replays",
        "workflow_audits", "workflow_outbox", "saved_views")})


@pytest.mark.parametrize("name,cause,reason", V1_REFUSALS)
def test_retained_v1_refusal_leaves_exactly_one_denial_naming_the_intake(monkeypatch, name, cause, reason):
    case = _RetainedCase(name, monkeypatch)
    case.refuse(cause)
    before = _state(case.store)
    response = case.call()
    events = case.access()
    print(name, cause, response.status_code, response.text,
          [(event.outcome, event.action, event.resource, event.metadata["reason"]) for event in events])
    assert response.status_code == 403 and reason in response.json()["detail"], response.text
    denials = [event for event in events if event.outcome == "deny"]
    assert len(denials) == 1 and events[-1] == denials[0]
    assert denials[0].resource == f"intake/{INTAKE}" and denials[0].actor == V1_MANAGER
    assert denials[0].action == ("view" if V1_ENTRIES[name][0] == "GET" else "update")
    assert denials[0].correlation_id == CORRELATION
    # An allowed attempt recorded before the refusal names the same case.
    assert {event.resource for event in events} == {f"intake/{INTAKE}"}
    after = _state(case.store)
    if cause == "moved":
        before["intakes"][INTAKE]["scope"] = after["intakes"][INTAKE]["scope"]
    assert after == before


@pytest.mark.parametrize("name", list(V1_ENTRIES))
def test_unwritable_retained_v1_denial_keeps_the_refusal(monkeypatch, caplog, name):
    from shared.audit import InMemoryAuditLog

    class RefusesDenials(InMemoryAuditLog):
        def record(self, event):
            if event.outcome == "deny":
                raise RuntimeError("synthetic audit outage")
            return super().record(event)

    case = _RetainedCase(name, monkeypatch, audit_log=RefusesDenials())
    case.refuse("scope")
    response = case.call()
    assert response.status_code == 403 and response.json()["detail"] == "SCOPE_DENIED", response.text
    (logged,) = [row for row in caplog.records if "denial audit failed" in row.getMessage()]
    assert "SCOPE_DENIED" in logged.getMessage()


@pytest.mark.parametrize("method,path,body,headers,reason,action", [
    ("GET", "/saved-views", None, {"x-roles": "pricing_manager"}, "ROLE_DENIED", "view"),
    ("POST", "/saved-views", {"name": "Synthetic", "query": {}, "resource": "intake"},
     {"x-roles": "pricing_manager"}, "ROLE_DENIED", "create"),
    ("POST", "/intake-batches/xlsx/preview", {"file_base64": "", "scope": {"tenant_id": V1_OTHER_TENANT}},
     {}, "TENANT_SCOPE_DENIED", "create"),
    ("POST", "/intake-batches/xlsx/commit", {"rows": [], "scope": {"tenant_id": V1_OTHER_TENANT}},
     {}, "TENANT_SCOPE_DENIED", "create"),
    ("GET", "/saved-views", None, {"x-tenant-id": ""}, "tenant scope is required", "view"),
    ("GET", "/saved-views", None, {"x-tenant-id": "synthetic-not-a-uuid"}, "TENANT_SCOPE_DENIED", "view"),
    ("GET", f"/intakes/{INTAKE}", None, {"x-subject-id": "synthetic-not-a-uuid"}, "TENANT_SCOPE_DENIED", "view"),
])
def test_retained_v1_refusal_without_an_intake_is_recorded_as_a_collection(
    monkeypatch, method, path, body, headers, reason, action,
):
    case = _RetainedCase("getIntake", monkeypatch)
    before = _state(case.store)
    response = case.client.request(method, f"/api/v1{path}", json=body, headers={
        "x-subject-id": V1_MANAGER, "x-tenant-id": V1_TENANT, "x-roles": "site_reviewer,expansion_user",
        "Idempotency-Key": "synthetic-retained-access", **headers})
    events = case.access()
    print(path, response.status_code, response.text, [(event.outcome, event.resource) for event in events])
    assert response.status_code == 403 and reason in response.json()["detail"], response.text
    (denial,) = events
    assert (denial.outcome, denial.resource, denial.action) == ("deny", "listing_collection", action)
    assert reason in denial.metadata["reason"]
    assert _state(case.store) == before


def _v1_auth_row(**changes):
    return {"intake_id": INTAKE, "original_url": "https://example.invalid/synthetic", "version": 1,
            "scope": {"tenant_id": V1_TENANT}, "tenant_id": V1_TENANT, "owner": V1_MANAGER, **changes}


@pytest.mark.parametrize("resource,expected", [
    (_v1_auth_row(), f"intake/{INTAKE}"),
    ({"id": INTAKE, "url": "https://example.invalid", "tenantId": V1_TENANT}, f"intake/{INTAKE}"),
    ({"id": INTAKE, "parsedFields": {}, "tenantId": V1_TENANT}, f"intake/{INTAKE}"),
    ({"id": "L-102", "tenantId": V1_TENANT}, "listing/L-102"),
    ({"listing_id": "L-103", "tenant_id": V1_TENANT}, "listing/L-103"),
    # A Listing or Candidate that remembers the Intake it came from is still itself.
    ({"id": "L-104", "intake_id": INTAKE, "tenantId": V1_TENANT}, "listing/L-104"),
    ({"listing_id": "L-105", "intake_id": INTAKE, "tenant_id": V1_TENANT}, "listing/L-105"),
    ({"listing_id": "L-106", "property_id": "P-1", "tenant_id": V1_TENANT}, "listing/L-106"),
    ({"id": "L-107", "property_id": "P-1", "candidate_site_id": "C-1", "tenantId": V1_TENANT}, "listing/L-107"),
    # A type the resource claims for itself is never read.
    ({"id": "L-108", "type": "property", "resource_type": "candidate_site", "kind": "intake",
      "property_id": "P-1", "tenantId": V1_TENANT}, "listing/L-108"),
    # A proposal or a workflow row with no linked Intake is named by its own identifier.
    ({"match_case_id": "M-1", "tenant_id": V1_TENANT}, "match_case/M-1"),
    ({"property_id": "P-1", "tenant_id": V1_TENANT}, "property/P-1"),
    ({"decision_id": DECISION, "intake_id": None, "job_id": JOB, "tenant_id": V1_TENANT},
     f"identity_decision/{DECISION}"),
    ({"assignment_id": ASSIGNMENT, "tenant_id": V1_TENANT}, f"assignment/{ASSIGNMENT}"),
    ({"sla_instance_id": SLA, "assignment_id": ASSIGNMENT, "tenant_id": V1_TENANT}, f"sla_instance/{SLA}"),
    ({"decision_id": DECISION, "intake_id": INTAKE, "tenant_id": V1_TENANT}, f"intake/{INTAKE}"),
    # A create request has no identifier yet, whatever it submits.
    ({"scope": {"tenant_id": V1_TENANT}}, "listing_collection"),
    ({"url": "https://example.invalid", "tenant_id": V1_TENANT}, "listing_collection"),
    (None, "listing_collection"),
])
@pytest.mark.parametrize("roles,outcome", [({"site_reviewer"}, "allow"), ({"pricing_manager"}, "deny")])
def test_access_record_names_the_kind_and_id_of_its_target(resource, expected, roles, outcome):
    from fastapi import HTTPException

    from modules.listing.application.intake_authorization import authorize_intake_action
    from shared.audit import InMemoryAuditLog
    from shared.auth import Principal, Role, Scope

    audit_log = InMemoryAuditLog()
    principal = Principal(V1_MANAGER, roles=frozenset(map(Role, roles)), scope=Scope(tenant_id=V1_TENANT))
    try:
        authorize_intake_action(principal, "view", resource, audit_log=audit_log,
                                tenant_id=V1_TENANT if resource is None else None)
        observed = "allow"
    except HTTPException as exc:
        observed = "deny" if exc.status_code == 403 else str(exc)
    (event,) = audit_log.list_events()
    assert (observed, event.outcome, event.resource) == (outcome, outcome, expected)


@pytest.mark.parametrize("scope,allowed_for", [
    # What each waiver opened before the record of a V1 Intake named its kind.
    ({"listing"}, {"v1", "listing", "create", "proposal", "standalone"}),
    ({"intake"}, {"operator", "create-url"}),
    ({"listing", "intake"}, {"v1", "listing", "operator", "create", "create-url", "proposal", "standalone"}),
    ({"listing_collection"}, {"collection"}),
    ({"match_case", "property", "identity_decision", "assignment"}, set()),
    ({"synthetic-other"}, set()),
])
def test_naming_the_record_opens_no_waiver_it_did_not_open_before(scope, allowed_for):
    from datetime import UTC, datetime, timedelta

    from fastapi import HTTPException

    from modules.listing.application.intake_authorization import authorize_intake_action
    from shared.auth import Principal, Role, Scope, TenantAccessWaiver, TenantAccessWaiverRegistry

    registry = TenantAccessWaiverRegistry()
    registry.register_signer("synthetic-signer")
    waiver = TenantAccessWaiver(
        waiver_id="SYNTHETIC-WAIVER", principal_id=V1_MANAGER, target_tenant_id=V1_OTHER_TENANT,
        scope=frozenset(scope), approved_by="synthetic-signer", reason="Synthetic approved risk",
        expires_at=datetime.now(UTC) + timedelta(days=1))
    registry.register(waiver)
    principal = Principal(V1_MANAGER, roles=frozenset({Role.SITE_REVIEWER}), scope=Scope(tenant_id=V1_TENANT))
    foreign = {
        "v1": _v1_auth_row(tenant_id=V1_OTHER_TENANT, scope={"tenant_id": V1_OTHER_TENANT}),
        "operator": {"id": INTAKE, "url": None, "tenantId": V1_OTHER_TENANT},
        "listing": {"id": "L-102", "tenantId": V1_OTHER_TENANT},
        "create": {"scope": {"tenant_id": V1_OTHER_TENANT}},
        "create-url": {"url": "https://example.invalid", "tenant_id": V1_OTHER_TENANT},
        "proposal": {"match_case_id": "M-1", "tenant_id": V1_OTHER_TENANT},
        "standalone": {"decision_id": DECISION, "tenant_id": V1_OTHER_TENANT},
        "collection": None,
    }
    opened = set()
    for kind, resource in foreign.items():
        try:
            authorize_intake_action(principal, "view", resource, waiver=waiver, waiver_registry=registry,
                                    tenant_id=V1_OTHER_TENANT if resource is None else None)
            opened.add(kind)
        except HTTPException as exc:
            assert (exc.status_code, exc.detail) == (403, "TENANT_SCOPE_DENIED")
    assert opened == allowed_for


# --- Native rows through the projection the three native routers share --------

NATIVE = {name: f"00000000-0000-0000-0000-000000000a{index:02d}"
          for index, name in enumerate(("property", "candidate", "listing", "source_listing", "intake", "region"), 1)}


class _NativeGraph:
    """The two reads the projection makes, over one effective Property."""

    def __init__(self, tenant):
        self.prop = {"tenant_id": tenant, "property_id": NATIVE["property"], "region_id": NATIVE["region"], "version": 3}

    def _one(self, query, values):
        assert "identity.properties" in query and values == (self.prop["tenant_id"], NATIVE["property"])
        return self.prop

    def resolve_listing(self, tenant, listing_id):
        return {"listing_id": listing_id, "listing_version": 1, "effective_property_id": NATIVE["property"],
                "current_property_version": 3}


# Rows with the columns of their real tables. ``candidate_sites`` keeps a legacy ``listing_id``.
NATIVE_ROWS = {
    "property": ({"property_id": NATIVE["property"], "region_id": NATIVE["region"], "version": 3},
                 f"property/{NATIVE['property']}"),
    "candidate": ({"candidate_site_id": NATIVE["candidate"], "listing_id": None, "property_id": NATIVE["property"],
                   "source_listing_id": NATIVE["source_listing"], "promotion_decision_id": DECISION, "version": 41},
                  f"candidate_site/{NATIVE['candidate']}"),
    "candidate-with-legacy-listing": (
        {"candidate_site_id": NATIVE["candidate"], "listing_id": NATIVE["listing"], "property_id": NATIVE["property"],
         "source_listing_id": NATIVE["source_listing"], "promotion_decision_id": DECISION, "version": 41},
        f"candidate_site/{NATIVE['candidate']}"),
    "listing": ({"listing_id": NATIVE["listing"], "property_id": NATIVE["property"], "source_listing_id": "provider-1",
                 "version": 1}, f"listing/{NATIVE['listing']}"),
    "listing-without-property": ({"listing_id": NATIVE["listing"], "property_id": None, "version": 1},
                                 f"listing/{NATIVE['listing']}"),
    "intake": ({"intake_id": NATIVE["intake"], "resolved_listing_id": NATIVE["listing"], "original_url": None,
                "submitter_subject_id": V1_MANAGER, "region_id": NATIVE["region"], "version": 1},
               f"intake/{NATIVE['intake']}"),
}


def _native_resource(name, tenant):
    from modules.listing.application.intake_authorization import (
        native_intake_authorization_resource,
    )

    return native_intake_authorization_resource({**NATIVE_ROWS[name][0], "tenant_id": tenant}, graph=_NativeGraph(tenant))


@pytest.mark.parametrize("refusal", [None, "TENANT_SCOPE_DENIED", "SCOPE_DENIED", "ROLE_DENIED"])
@pytest.mark.parametrize("name", list(NATIVE_ROWS))
def test_native_projection_records_its_own_type_and_id_when_allowed_and_denied(name, refusal):
    from fastapi import HTTPException

    from modules.listing.application.intake_authorization import authorize_intake_action
    from shared.audit import InMemoryAuditLog
    from shared.auth import Principal, Role, Scope

    tenant = V1_OTHER_TENANT if refusal == "TENANT_SCOPE_DENIED" else V1_TENANT
    region = V1_TENANT if refusal == "SCOPE_DENIED" else NATIVE["region"]
    role = Role.PRICING_MANAGER if refusal == "ROLE_DENIED" else Role.SITE_REVIEWER
    principal = Principal(V1_MANAGER, roles=frozenset({role}),
                          scope=Scope(tenant_id=V1_TENANT, region_ids=frozenset({region})))
    audit_log, detail = InMemoryAuditLog(), None
    try:
        authorize_intake_action(principal, "view", _native_resource(name, tenant), audit_log=audit_log)
    except HTTPException as exc:
        detail = (exc.status_code, exc.detail)
    assert detail == (None if refusal is None else (403, refusal))
    (event,) = audit_log.list_events()
    assert (event.outcome, event.resource) == ("allow" if refusal is None else "deny", NATIVE_ROWS[name][1])


def test_a_raw_candidate_row_is_not_recorded_as_its_property():
    from modules.listing.application.intake_authorization import intake_access_denial
    from shared.auth import Action, Principal, Role, Scope

    principal = Principal(V1_MANAGER, roles=frozenset({Role.SITE_REVIEWER}), scope=Scope(tenant_id=V1_TENANT))
    row = {**NATIVE_ROWS["candidate"][0], "tenant_id": V1_TENANT}
    denial = intake_access_denial(principal, Action.VIEW, row, reason="synthetic", correlation_id=None)
    assert denial.resource == f"candidate_site/{NATIVE['candidate']}"


@pytest.mark.parametrize("scope,opened", [
    # What each waiver opened while these records still read ``listing``.
    ({"listing"}, set(NATIVE_ROWS) - {"intake"}),
    ({"intake"}, {"intake"}),
    ({"property", "candidate_site", "listing_collection"}, set()),
])
def test_naming_a_native_target_changes_no_waiver(scope, opened):
    from datetime import UTC, datetime, timedelta

    from fastapi import HTTPException

    from modules.listing.application.intake_authorization import (
        _waiver_target,
        authorize_intake_action,
    )
    from shared.audit import InMemoryAuditLog
    from shared.auth import Principal, Role, Scope, TenantAccessWaiver, TenantAccessWaiverRegistry

    registry = TenantAccessWaiverRegistry()
    registry.register_signer("synthetic-signer")
    waiver = TenantAccessWaiver(
        waiver_id="SYNTHETIC-NATIVE-WAIVER", principal_id=V1_MANAGER, target_tenant_id=V1_OTHER_TENANT,
        scope=frozenset(scope), approved_by="synthetic-signer", reason="Synthetic approved risk",
        expires_at=datetime.now(UTC) + timedelta(days=1))
    registry.register(waiver)
    principal = Principal(V1_MANAGER, roles=frozenset({Role.SITE_REVIEWER}), scope=Scope(tenant_id=V1_TENANT))
    observed = set()
    for name, (_, expected) in NATIVE_ROWS.items():
        resource, audit_log = _native_resource(name, V1_OTHER_TENANT), InMemoryAuditLog()
        assert _waiver_target(resource) == ("intake" if name == "intake" else "listing", expected.partition("/")[2])
        try:
            authorize_intake_action(principal, "view", resource, waiver=waiver, waiver_registry=registry,
                                    audit_log=audit_log)
            observed.add(name)
        except HTTPException as exc:
            assert (exc.status_code, exc.detail) == (403, "TENANT_SCOPE_DENIED")
        (event,) = audit_log.list_events()
        # The record names the actual target, whichever name opened it.
        assert (event.outcome, event.resource) == ("allow" if name in observed else "deny", expected)
    assert observed == opened


# --- Requests and proposals that name no stored Intake -----------------------

PROPERTY, OTHER_PROPERTY, MATCH_CASE = (f"00000000-0000-0000-0000-0000000008{index:02d}" for index in range(1, 4))
_PARTITION = {"target_property_id": None, "source_identity_edge_ids": [OTHER_PROPERTY]}
_LONG_RISK = {**RISK, "reason": "Synthetic governed reason, long enough"}
_SCOPE = {"tenant_id": V1_TENANT}
V1_REQUESTS = {
    "submitUrlIntake": ("/intakes/url", {"original_url": "https://example.invalid/synthetic", "scope": _SCOPE},
                        "listing_collection", "create"),
    "submitIntakeBatch": ("/intake-batches", {"batch_id": MATCH_CASE, "method": "MANUAL", "scope": _SCOPE,
                                              "rows": [{"address_raw": "Synthetic address"}]},
                          "listing_collection", "create"),
    "previewXlsxBatch": ("/intake-batches/xlsx/preview", {"file_base64": "", "scope": _SCOPE},
                         "listing_collection", "create"),
    "commitXlsxBatch": ("/intake-batches/xlsx/commit", {"batch_id": MATCH_CASE, "scope": _SCOPE, "rows": []},
                        "listing_collection", "create"),
    "decideMatchCase": (f"/match-cases/{MATCH_CASE}/decisions", {**_LONG_RISK, "decision_type": "CREATE"},
                        f"match_case/{MATCH_CASE}", "update"),
    "mergeProperties": ("/identity/merge", {**_LONG_RISK, "source_property_ids": [PROPERTY],
                                            "target_property_id": OTHER_PROPERTY},
                        f"property/{OTHER_PROPERTY}", "update"),
    "splitProperty": ("/identity/split", {**_LONG_RISK, "source_property_id": PROPERTY,
                                          "partitions": [_PARTITION, _PARTITION]},
                      f"property/{PROPERTY}", "update"),
    "unmergeProperty": ("/identity/unmerge", {**_LONG_RISK, "original_decision_id": DECISION,
                                              "replacement_edges": [_PARTITION]},
                        f"identity_decision/{DECISION}", "update"),
}


@pytest.mark.parametrize("roles,outcome", [("site_reviewer,expansion_user", "allow"), ("pricing_manager", "deny")])
@pytest.mark.parametrize("name", list(V1_REQUESTS))
def test_request_on_no_stored_intake_records_its_actual_target(monkeypatch, name, roles, outcome):
    case = _RetainedCase("getIntake", monkeypatch)
    path, body, target, action = V1_REQUESTS[name]
    before = _state(case.store)
    response = case.client.post(f"/api/v1{path}", json=body, headers={
        "x-subject-id": V1_MANAGER, "x-tenant-id": V1_TENANT, "x-roles": roles, "x-correlation-id": CORRELATION,
        "Idempotency-Key": f"synthetic-{name}-key", "If-Match": 'W/"1"'})
    events = case.access()
    print(name, outcome, response.status_code, response.text[:120],
          [(event.outcome, event.action, event.resource) for event in events])
    (event,) = events
    assert (event.outcome, event.resource, event.action) == (outcome, target, action)
    assert (event.actor, event.correlation_id, event.metadata["tenant_id"]) == (V1_MANAGER, CORRELATION, V1_TENANT)
    if outcome == "deny":
        assert (response.status_code, response.json()["detail"]) == (403, "ROLE_DENIED")
        assert _state(case.store) == before
    else:
        assert response.status_code != 403, response.text


@pytest.mark.parametrize("name,cause,reason", [
    *((name, cause, reason) for name in ("getIdentityDecision", "reviewIdentityDecision",
                                         "requestIdentityDecisionReversal")
      for cause, reason in (("foreign-row", "TENANT_SCOPE_DENIED"), ("role", "ROLE_DENIED"))),
    *((name, "foreign-row", "TENANT_SCOPE_DENIED") for name in _ON_ASSIGNMENT + _ON_SLA),
    *((name, "role", "ROLE_DENIED") for name in ("claimAssignment", "transferAssignment", "completeAssignment")),
])
def test_refused_row_without_an_intake_is_recorded_by_its_own_identifier(monkeypatch, name, cause, reason):
    case = _RetainedCase(name, monkeypatch)
    row, target = {
        "decision": (case.decision, f"identity_decision/{DECISION}"),
        "assignment": (case.assignment, f"assignment/{ASSIGNMENT}"), "sla": (case.sla, f"sla_instance/{SLA}"),
    }["assignment" if name in _ON_ASSIGNMENT else "sla" if name in _ON_SLA else "decision"]
    row["intake_id"] = None
    case.refuse(cause)
    before = _state(case.store)
    response = case.call()
    events = case.access()
    print(name, cause, response.status_code, response.text, [(event.outcome, event.resource) for event in events])
    assert response.status_code == 403 and reason in response.json()["detail"], response.text
    (denial,) = events
    assert (denial.outcome, denial.resource, denial.actor) == ("deny", target, V1_MANAGER)
    assert denial.metadata["tenant_id"] == (V1_OTHER_TENANT if cause == "foreign-row" else V1_TENANT)
    assert _state(case.store) == before


# --- Listing import and address correction or rollback ------------------------

ADDRESS = "00000000-0000-0000-0000-000000000701"
CLAIMED = "synthetic-claimed-tenant"
_CHANGE = {"reason": "Synthetic correction reason", "latitude": 25.0}
LISTING_ENTRIES = {
    "import": ("POST", "/listings/import", {"source_id": "synthetic", "records": []}, "create"),
    "import-jobs": ("POST", "/listings/import-jobs", {"source_id": "synthetic", "records": []}, "create"),
    "candidates": ("GET", "/listings/candidates", None, "view"),
    "correct": ("POST", f"/listings/addresses/{ADDRESS}/corrections", _CHANGE, "update"),
    "rollback": ("POST", f"/listings/addresses/{ADDRESS}/corrections/{CORRECTION}/rollback",
                 {"reason": "Synthetic rollback reason"}, "update"),
}


def _listing_case(monkeypatch, *, audit_log=None, verified=None):
    """The Listing router; ``verified`` replaces the principal the authentication boundary would return."""
    from fastapi import FastAPI

    from apps.api.app.routes import listings
    from apps.api.oday_api.security import dependencies
    from modules.listing import InMemoryListingRepository
    from shared.audit import InMemoryAuditLog
    from shared.domain.models import AddressLocation
    from shared.infrastructure.persistence.repositories import (
        InMemoryAddressLocationRepository,
        InMemoryManualCorrectionRepository,
    )

    audit_log = audit_log or InMemoryAuditLog()
    corrections = InMemoryManualCorrectionRepository()
    addresses = InMemoryAddressLocationRepository(_corrections=corrections)
    addresses.save_address(AddressLocation(
        address_id=ADDRESS, raw_address="Synthetic address", tenant_id=V1_OTHER_TENANT, revision=1,
        latitude=24.0, longitude=121.0))
    if verified is not None:
        monkeypatch.setattr(dependencies, "principal_from_headers", lambda *_args, **_kwargs: verified)
    app = FastAPI()
    app.include_router(listings.create_listings_router(
        audit_log=audit_log, repository=InMemoryListingRepository(), address_repository=addresses,
        correction_repository=corrections))
    return TestClient(app, raise_server_exceptions=False), audit_log, addresses


def _caller(tenant):
    from shared.auth import Principal, Role, Scope

    return Principal(V1_MANAGER, roles=frozenset({Role.EXPANSION_USER, Role.SITE_REVIEWER}), scope=Scope(tenant_id=tenant))


LISTING_REFUSALS = [
    *((name, "unscoped", "Missing verified tenant scope") for name in ("import", "import-jobs", "candidates")),
    *((name, "claimed", "Tenant header does not match") for name in ("import", "import-jobs", "candidates")),
    *((name, "unscoped", "Tenant scope is required") for name in ("correct", "rollback")),
    *((name, "foreign", "Cross-tenant modification forbidden") for name in ("correct", "rollback")),
]


@pytest.mark.parametrize("name,cause,reason", LISTING_REFUSALS)
def test_listing_entry_refusal_is_recorded_once_without_the_claimed_tenant(monkeypatch, name, cause, reason):
    tenant = None if cause == "unscoped" else V1_TENANT
    client, audit_log, addresses = _listing_case(monkeypatch, verified=_caller(tenant))
    before = addresses.get_address(ADDRESS)
    method, path, body, action = LISTING_ENTRIES[name]
    headers = {"x-correlation-id": CORRELATION, **({} if cause == "foreign" else {"x-tenant-id": CLAIMED})}
    response = client.request(method, path, json=body, headers=headers)
    denials = [event for event in audit_log.list_events() if event.outcome == "deny"]
    print(name, cause, response.status_code, response.text,
          [(event.action, event.resource, event.metadata["tenant_id"]) for event in denials])
    assert response.status_code == 403 and reason in response.json()["detail"], response.text
    (denial,) = denials
    target = f"address_location/{ADDRESS}" if name in {"correct", "rollback"} else "listing_collection"
    assert (denial.action, denial.resource, denial.actor) == (action, target, V1_MANAGER)
    assert (denial.metadata["tenant_id"] or None, denial.correlation_id) == (tenant, CORRELATION)
    assert denial.metadata["reason"] == response.json()["detail"]
    # The claim may not reach any record of this request, allowed or denied.
    assert not any(CLAIMED in str(event) for event in audit_log.list_events())
    assert addresses.get_address(ADDRESS) == before


def test_listing_entry_without_a_verified_principal_is_recorded_as_anonymous(monkeypatch):
    """The role guard always sets the principal, so only a composition fault can reach this refusal."""
    from fastapi import Request

    from apps.api.app.routes import listings
    from apps.api.oday_api.security import dependencies

    client, audit_log, _ = _listing_case(monkeypatch, verified=_caller(V1_TENANT))
    original = listings._repository

    def forgets_the_principal(request: Request, *args):
        request.state.operator_principal = None
        with monkeypatch.context() as patch:
            patch.setattr(dependencies, "principal_from_headers", lambda *_: (_ for _ in ()).throw(ValueError()))
            return original(request, *args)

    monkeypatch.setattr(listings, "_repository", forgets_the_principal)
    response = client.post("/listings/import", json=LISTING_ENTRIES["import"][2], headers={"x-tenant-id": CLAIMED})
    denials = [event for event in audit_log.list_events() if event.outcome == "deny"]
    print(response.status_code, response.text, [(event.actor, event.metadata) for event in denials])
    assert response.status_code == 403 and "Missing verified principal" in response.json()["detail"]
    (denial,) = denials
    assert (denial.actor, denial.resource, denial.metadata["tenant_id"]) == ("anonymous", "listing_collection", None)


@pytest.mark.parametrize("name,cause", [("import", "unscoped"), ("import", "claimed"), ("correct", "foreign"),
                                        ("rollback", "unscoped")])
def test_unwritable_listing_entry_denial_keeps_the_refusal(monkeypatch, caplog, name, cause):
    from shared.audit import InMemoryAuditLog

    class RefusesDenials(InMemoryAuditLog):
        def record(self, event):
            if event.outcome == "deny":
                raise RuntimeError("synthetic audit outage")
            return super().record(event)

    client, _, _ = _listing_case(monkeypatch, audit_log=RefusesDenials(),
                                 verified=_caller(None if cause == "unscoped" else V1_TENANT))
    method, path, body, _ = LISTING_ENTRIES[name]
    response = client.request(method, path, json=body, headers={} if cause == "foreign" else {"x-tenant-id": CLAIMED})
    assert response.status_code == 403 and "TENANT_SCOPE_DENIED" in response.json()["detail"], response.text
    (logged,) = [row for row in caplog.records if "denial audit failed" in row.getMessage()]
    assert "TENANT_SCOPE_DENIED" in logged.getMessage()
