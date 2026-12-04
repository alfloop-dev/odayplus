"""Synthetic HTTP proof for canonical PriceOps scope, actor and command acknowledgments."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routes.priceops import create_priceops_router
from modules.priceops.application import PriceOpsService
from modules.priceops.application.pricing import StalePricePlanStateError
from modules.priceops.domain import PriceConstraints, PricingPlanItem
from modules.priceops.domain.pricing import PriceElasticityEstimate
from modules.priceops.infrastructure import InMemoryPriceOpsRepository
from shared.api.errors import install_error_handlers
from shared.audit import InMemoryAuditLog
from shared.auth import Role
from tests.integration._authz import auth_headers


@pytest.fixture
def context():
    repository = InMemoryPriceOpsRepository()
    service = PriceOpsService(repository=repository)
    for plan_id, tenant, store in (("plan-a", "tenant-a", "store-a"), ("plan-b", "tenant-b", "store-b")):
        item = PricingPlanItem.create(
            item_id=f"item-{plan_id}", store_id=store, machine_type="dryer",
            baseline_demand=40,
            elasticity=PriceElasticityEstimate(elasticity_value=-1, confidence=0.8,
                                             applicable_min_price=60, applicable_max_price=100),
            constraints=PriceConstraints(unit_cost=30, current_price=80),
        )
        plan = service.create_plan(tenant_id=tenant, items=(item,), correlation_id="seed", plan_id=plan_id)
        service.simulate(plan.plan_id)
        service.optimize(plan.plan_id)
        service.submit_for_approval(plan.plan_id, actor="requester", reason="synthetic review")
    audit = InMemoryAuditLog()
    app = FastAPI()
    install_error_handlers(app)

    @app.middleware("http")
    async def correlation(request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "synthetic-correlation")
        return await call_next(request)

    app.include_router(create_priceops_router(repository=repository, audit_log=audit, runtime_mode="poc"))
    headers = {**auth_headers(Role.PRICING_MANAGER, subject="verified-pricer"), "x-tenant-id": "tenant-a"}
    return TestClient(app, headers=headers), service, audit, headers


def scenario(client, plan="plan-a", key="scenario-one"):
    return client.post(f"/priceops/plans/{plan}/simulate-scenario", headers={"Idempotency-Key": key},
                       json={"actor": "forged", "candidate_prices": {f"item-{plan}": 80}})


def test_plan_reads_and_commands_are_scoped_before_replay(context):
    client, service, audit, headers = context
    assert [row["plan_id"] for row in client.get("/priceops/plans").json()["items"]] == ["plan-a"]
    assert client.get("/priceops/plans?tenant_id=tenant-b").json()["items"] == []
    for suffix in ("", "/comparison"):
        assert client.get(f"/priceops/plans/plan-b{suffix}").status_code == 404
    assert scenario(client, "plan-b").status_code == 404
    response = scenario(client)
    assert response.status_code == 200
    assert client.post("/priceops/plans/plan-a/simulate-scenario", headers={**headers, "x-tenant-id": "tenant-b", "Idempotency-Key": "scenario-one"}, json={"candidate_prices": {"item-plan-a": 80}}).status_code == 404
    assert len(service.repository._scenario_simulations) == 1


def test_verified_actor_matching_ack_and_idempotency(context):
    client, service, audit, headers = context
    response = scenario(client)
    assert response.status_code == 200
    body = {"actor": "forged", "decision": "scenario_selected", "reason": "authored synthetic reason", "selected_scenario_id": response.json()["scenario_id"]}
    command_headers = {"Idempotency-Key": "decision-one", "x-correlation-id": "corr-human-command"}
    first = client.post("/priceops/plans/plan-a/decision-writeback", headers=command_headers, json=body)
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["actor"] == "verified-pricer"
    assert payload["correlation_id"] == "corr-human-command"
    assert payload["audit_event_id"]
    assert client.post("/priceops/plans/plan-a/decision-writeback", headers=command_headers, json=body).json()["decision_id"] == payload["decision_id"]
    assert client.post("/priceops/plans/plan-a/decision-writeback", headers=command_headers, json={**body, "reason": "changed"}).status_code == 409
    assert client.post("/priceops/plans/plan-a/decision-writeback", headers={**command_headers, **headers, "x-subject-id": "other-pricer"}, json=body).status_code == 409
    assert len(service.repository.list_decision_writebacks("plan-a")) == 1
    events = [event for event in audit.list_events() if event.event_type == "priceops.decision_written_back.v1"]
    assert len(events) == 1 and events[0].actor == "verified-pricer"
    assert events[0].metadata["decision_id"] == payload["decision_id"]
    assert events[0].metadata["tenant_id"] == "tenant-a"


@pytest.mark.parametrize("overrides", [{"reason": " "}, {"decision": "invented"}, {"selected_scenario_id": "missing"}])
def test_invalid_decision_never_creates_success_record(context, overrides):
    client, service, audit, _ = context
    body = {"actor": "fake", "decision": "scenario_selected", "reason": "review", "selected_scenario_id": scenario(client).json()["scenario_id"]}
    response = client.post("/priceops/plans/plan-a/decision-writeback", json={**body, **overrides})
    assert response.status_code == 422
    assert service.repository.list_decision_writebacks("plan-a") == []


def test_unrelated_item_and_read_only_roles(context):
    client, service, audit, headers = context
    unknown = client.post("/priceops/plans/plan-a/simulate-scenario", json={"candidate_prices": {"other-item": 80}})
    assert unknown.status_code == 400
    denied = client.post("/priceops/plans/plan-a/decision-writeback", headers=auth_headers(Role.MARKETING_MANAGER), json={"actor": "forged", "decision": "rejected", "reason": "review"})
    assert denied.status_code == 403
    comparison = client.get("/priceops/plans/plan-a/comparison").json()
    assert comparison["tenant_id"] == "tenant-a"
    assert comparison["status_history_count"] == 3
    assert comparison["command_permissions"] == {"submit": True, "simulate": True, "writeback": True}
    assert comparison["actor_id"] == "verified-pricer"


def test_selected_scenario_cannot_belong_to_another_plan(context):
    client, service, audit, _ = context
    foreign = service.simulate_scenario("plan-b", {"item-plan-b": 80})
    response = client.post("/priceops/plans/plan-a/decision-writeback", json={"actor": "forged", "decision": "scenario_selected", "reason": "review", "selected_scenario_id": foreign.scenario_id})
    assert response.status_code == 422
    assert service.repository.list_decision_writebacks("plan-a") == []


@pytest.mark.parametrize("axis", ["x-brand-ids", "x-region-ids", "x-store-ids"])
def test_plan_axes_are_checked_even_when_tenant_matches(context, axis):
    client, service, audit, headers = context
    scoped = {**headers, axis: "outside-plan"}
    assert client.get("/priceops/plans", headers=scoped).json()["items"] == []
    assert client.get("/priceops/plans/plan-a/comparison", headers=scoped).status_code == 404
    assert client.post("/priceops/plans/plan-a/simulate-scenario", headers=scoped, json={"candidate_prices": {"item-plan-a": 80}}).status_code == 404
    assert service.repository._scenario_simulations == {}


def test_approval_records_are_canonical_and_not_just_status_changes(context):
    client, service, audit, _ = context
    response = client.post("/priceops/plans/plan-a/decision-writeback", json={"actor": "forged", "decision": "approved", "reason": "authored approval"})
    assert response.status_code == 200, response.text
    approval = service.repository.list_approvals("plan-a")[-1]
    assert approval.actor_id == "verified-pricer" and approval.decision_reason == "authored approval"
    assert client.get("/priceops/plans/plan-a").json()["status"] == "approved_for_pilot"
    assert len(client.get("/priceops/plans/plan-a").json()["decision_writebacks"]) == 1


def test_alternative_scenario_cannot_approve_different_optimized_prices(context):
    client, service, audit, _ = context
    candidate = scenario(client).json()["scenario_id"]
    # The retained alternative at 80 differs from the optimizer's recommended price.
    response = client.post("/priceops/plans/plan-a/decision-writeback", json={"actor": "forged", "decision": "approved", "reason": "review", "selected_scenario_id": candidate})
    assert response.status_code == 422
    assert service.repository.list_approvals("plan-a") == []
    assert service.repository.get_plan("plan-a").status.value == "pending_approval"


def proposal(plan_id="new-plan", *, store_id="store-a", brand_id="brand-a"):
    return {
        "plan_id": plan_id, "tenant_id": "tenant-a", "items": [{
            "item_id": "new-item", "store_id": store_id, "brand_id": brand_id,
            "machine_type": "dryer", "unit_cost": 30, "current_price": 80,
            "baseline_demand": 40, "elasticity_value": -1, "confidence": 0.8,
            "applicable_min_price": 60, "applicable_max_price": 100,
        }],
    }


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("axis", ["x-store-ids", "x-brand-ids", "x-region-ids", "x-assigned-area-ids", "x-heat-zone-ids"])
def test_creation_checks_every_scope_axis_before_writes(context, batch, axis):
    client, service, audit, headers = context
    body = {"plans": [proposal()]} if batch else proposal()
    endpoint = "/priceops/optimizer-jobs" if batch else "/priceops/plans"
    response = client.post(endpoint, headers={**headers, axis: "outside-scope"}, json=body)
    assert response.status_code == 403
    assert service.repository.get_plan("new-plan") is None
    assert not [row for row in audit.list_events() if row.event_type in {"priceops.plan_created.v1", "priceops.optimized.v1"}]


def test_mixed_scope_batch_is_rejected_before_creating_valid_first_row(context):
    client, service, audit, headers = context
    response = client.post("/priceops/optimizer-jobs", headers={**headers, "x-store-ids": "store-a"}, json={
        "plans": [proposal("good-first"), proposal("bad-second", store_id="store-b")],
    })
    assert response.status_code == 403
    assert service.repository.get_plan("good-first") is None
    assert service.repository.get_plan("bad-second") is None


@pytest.mark.parametrize("batch", [False, True])
def test_creation_replay_is_actor_bound_and_rechecks_current_scope(context, batch):
    client, service, audit, headers = context
    body = {"plans": [proposal()]} if batch else proposal()
    endpoint = "/priceops/optimizer-jobs" if batch else "/priceops/plans"
    key = {"Idempotency-Key": "creation-intent"}
    first = client.post(endpoint, headers=key, json=body)
    assert first.status_code == (202 if batch else 201), first.text
    replay = client.post(endpoint, headers=key, json=body)
    assert replay.status_code == first.status_code and replay.json()["created"] is False
    other = client.post(endpoint, headers={**headers, **key, "x-subject-id": "another-pricer"}, json=body)
    assert other.status_code == 409
    narrowed = client.post(endpoint, headers={**headers, **key, "x-store-ids": "store-b"}, json=body)
    assert narrowed.status_code == 403
    if batch:
        job_id = first.json()["job_id"]
        assert client.get(f"/priceops/optimizer-jobs/{job_id}").status_code == 200
        assert client.get(f"/priceops/optimizer-jobs/{job_id}", headers={**headers, "x-store-ids": "store-b"}).status_code == 404


@pytest.mark.parametrize("batch", [False, True])
def test_creation_never_overwrites_existing_or_foreign_plans(context, batch):
    client, service, audit, _ = context
    before = service.repository.get_plan("plan-a")
    body = {"plans": [proposal("good-first"), proposal("plan-a")]} if batch else proposal("plan-a")
    endpoint = "/priceops/optimizer-jobs" if batch else "/priceops/plans"
    response = client.post(endpoint, json=body)
    assert response.status_code == 409
    assert service.repository.get_plan("plan-a") is before
    assert service.repository.get_plan("good-first") is None
    foreign = {"plans": [proposal("plan-b")]} if batch else proposal("plan-b")
    assert client.post(endpoint, json=foreign).status_code == 404
    assert service.repository.get_plan("plan-b").tenant_id == "tenant-b"


def test_duplicate_batch_ids_fail_before_any_plan_is_created(context):
    client, service, audit, _ = context
    response = client.post("/priceops/optimizer-jobs", json={"plans": [proposal(), proposal()]})
    assert response.status_code == 409
    assert service.repository.get_plan("new-plan") is None


@pytest.mark.parametrize("batch", [False, True])
def test_verified_module_scope_restricts_creation(context, monkeypatch, batch):
    from dataclasses import replace

    from apps.api.oday_api.security import dependencies

    original = dependencies.principal_from_headers
    def verified_principal(*args, **kwargs):
        principal = original(*args, **kwargs)
        return replace(principal, scope=replace(principal.scope, modules=frozenset({"other-module"})))
    monkeypatch.setattr(dependencies, "principal_from_headers", verified_principal)
    client, service, audit, _ = context
    endpoint = "/priceops/optimizer-jobs" if batch else "/priceops/plans"
    body = {"plans": [proposal()]} if batch else proposal()
    assert client.post(endpoint, json=body).status_code == 403
    assert service.repository.get_plan("new-plan") is None


@pytest.mark.parametrize("header,value", [("x-assigned-area-ids", "assigned-a"), ("x-heat-zone-ids", "zone-a"), ("x-clearance", "PUBLIC")])
def test_existing_plan_and_creation_cannot_ignore_restricted_axes_or_clearance(context, header, value):
    client, service, audit, headers = context
    scoped = {**headers, header: value}
    assert client.get("/priceops/plans", headers=scoped).json()["items"] == []
    assert client.get("/priceops/plans/plan-a/comparison", headers=scoped).status_code == 404
    assert client.post("/priceops/plans/plan-a/simulate-scenario", headers=scoped, json={"candidate_prices": {"item-plan-a": 80}}).status_code == 404
    assert client.post("/priceops/plans", headers=scoped, json=proposal()).status_code == 403
    assert service.repository.get_plan("new-plan") is None


def _seed_optimized_plan(service: PriceOpsService, plan_id: str = "plan-opt", *, created_by: str = "plan-author"):
    item = PricingPlanItem.create(
        item_id=f"item-{plan_id}", store_id="store-a", machine_type="dryer",
        baseline_demand=40,
        elasticity=PriceElasticityEstimate(elasticity_value=-1, confidence=0.8,
                                         applicable_min_price=60, applicable_max_price=100),
        constraints=PriceConstraints(unit_cost=30, current_price=80),
    )
    plan = service.create_plan(tenant_id="tenant-a", items=(item,), correlation_id="seed-opt",
                               plan_id=plan_id, created_by=created_by)
    service.simulate(plan.plan_id)
    service.optimize(plan.plan_id)
    return service.repository.get_plan(plan.plan_id)


def test_comparison_submit_capability_and_captured_principal_submit_flow(context):
    client, service, audit, headers = context
    _seed_optimized_plan(service, "plan-opt")

    comparison = client.get("/priceops/plans/plan-opt/comparison")
    assert comparison.status_code == 200, comparison.text
    snapshot = comparison.json()
    assert snapshot["tenant_id"] == "tenant-a"
    assert snapshot["status_history_count"] == 2
    assert snapshot["command_permissions"] == {"submit": True, "simulate": True, "writeback": True}

    # Cross-role denial happens before captured-principal checks.
    cross_role = client.post(
        "/priceops/plans/plan-opt/submit",
        headers={**auth_headers(Role.MARKETING_MANAGER, subject="marketer"), "x-tenant-id": "tenant-a",
                 "If-Actor-Match": "other-actor", "If-Tenant-Match": "other-tenant"},
        json={"actor": "forged", "reason": "cross role", "expected_status_history_count": 2},
    )
    assert cross_role.status_code == 403

    # Strict nonnegative validation on expected_status_history_count.
    for invalid in (-1, "2", 2.0, True):
        bad = client.post(
            "/priceops/plans/plan-opt/submit",
            headers={"If-Actor-Match": "verified-pricer", "If-Tenant-Match": "tenant-a"},
            json={"actor": "forged", "reason": "invalid version", "expected_status_history_count": invalid},
        )
        assert bad.status_code == 422, (invalid, bad.text)

    # Malformed captured-principal precondition is rejected with 422.
    malformed = client.post(
        "/priceops/plans/plan-opt/submit",
        headers={"If-Actor-Match": " verified-pricer ", "If-Tenant-Match": "tenant-a"},
        json={"actor": "forged", "reason": "whitespace actor", "expected_status_history_count": 2},
    )
    assert malformed.status_code == 422
    assert malformed.json()["detail"] == "PRICEOPS_SUBMIT_ACTOR_PRECONDITION_INVALID"

    # Mismatched captured actor or tenant is rejected with 409 before transition.
    for header, value, code in (
        ("If-Actor-Match", "other-pricer", "PRICEOPS_SUBMIT_ACTOR_CONTEXT_CHANGED"),
        ("If-Tenant-Match", "tenant-b", "PRICEOPS_SUBMIT_TENANT_CONTEXT_CHANGED"),
    ):
        mismatch = client.post(
            "/priceops/plans/plan-opt/submit",
            headers={"If-Actor-Match": "verified-pricer", "If-Tenant-Match": "tenant-a", header: value},
            json={"actor": "forged", "reason": "stale context", "expected_status_history_count": 2},
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["detail"] == code
        assert mismatch.json()["error"]["code"] == "conflict"

    # Stale plan version is rejected with PriceOps-shaped 409 before transition or audit.
    stale = client.post(
        "/priceops/plans/plan-opt/submit",
        headers={"If-Actor-Match": "verified-pricer", "If-Tenant-Match": "tenant-a"},
        json={"actor": "forged", "reason": "stale count", "expected_status_history_count": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"] == "PRICEOPS_SUBMIT_PLAN_STATE_CHANGED"
    assert stale.json()["error"]["code"] == "conflict"
    assert service.repository.get_plan("plan-opt").status.value == "optimized"
    assert not [e for e in audit.list_events() if e.event_type == "priceops.submitted.v1"]

    # Valid versioned submit succeeds with authenticated actor, correlation_id, and audit reason.
    submit_headers = {
        "If-Actor-Match": "verified-pricer",
        "If-Tenant-Match": "tenant-a",
        "Idempotency-Key": "submit-opt-1",
        "x-correlation-id": "corr-submit-opt",
    }
    body = {"actor": "forged", "reason": "ready for pilot review", "expected_status_history_count": 2}
    submitted = client.post("/priceops/plans/plan-opt/submit", headers=submit_headers, json=body)
    assert submitted.status_code == 200, submitted.text
    payload = submitted.json()
    assert payload["status"] == "pending_approval"
    assert len(payload["status_history"]) == 3
    assert payload["status_history"][-1]["actor"] == "verified-pricer"
    assert payload["status_history"][-1]["reason"] == "ready for pilot review"
    assert payload["status_history"][-1]["correlation_id"] == "corr-submit-opt"
    events = [e for e in audit.list_events() if e.event_type == "priceops.submitted.v1"]
    assert len(events) == 1
    assert events[0].actor == "verified-pricer"
    assert events[0].metadata["reason"] == "ready for pilot review"

    # Same-key replay succeeds when captured principal matches, even after plan advanced.
    replay = client.post("/priceops/plans/plan-opt/submit", headers=submit_headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["audit_event_id"] == payload["audit_event_id"]
    assert len([e for e in audit.list_events() if e.event_type == "priceops.submitted.v1"]) == 1

    # Mismatched captured actor or tenant is rejected BEFORE replay.
    for header, value, code in (
        ("If-Actor-Match", "other-pricer", "PRICEOPS_SUBMIT_ACTOR_CONTEXT_CHANGED"),
        ("If-Tenant-Match", "tenant-b", "PRICEOPS_SUBMIT_TENANT_CONTEXT_CHANGED"),
    ):
        denied_replay = client.post(
            "/priceops/plans/plan-opt/submit",
            headers={**submit_headers, header: value},
            json=body,
        )
        assert denied_replay.status_code == 409
        assert denied_replay.json()["detail"] == code

    # New key targeting the old version returns 409 after plan advanced.
    advanced = client.post(
        "/priceops/plans/plan-opt/submit",
        headers={**submit_headers, "Idempotency-Key": "submit-opt-2"},
        json=body,
    )
    assert advanced.status_code == 409
    assert advanced.json()["detail"] == "PRICEOPS_SUBMIT_PLAN_STATE_CHANGED"


def test_captured_principal_versioned_writeback_replay_stale_and_separation(context):
    client, service, audit, headers = context
    _seed_optimized_plan(service, "plan-wb", created_by="plan-author")
    service.submit_for_approval("plan-wb", actor="plan-author", reason="submit for review")

    # Strict nonnegative validation on expected_status_history_count.
    for invalid in (-1, "3", 3.0, False):
        bad = client.post(
            "/priceops/plans/plan-wb/decision-writeback",
            headers={"If-Actor-Match": "verified-pricer", "If-Tenant-Match": "tenant-a"},
            json={"actor": "forged", "decision": "approved", "reason": "bad", "expected_status_history_count": invalid},
        )
        assert bad.status_code == 422, (invalid, bad.text)

    # Cross-role denial happens before captured-principal checks.
    cross_role = client.post(
        "/priceops/plans/plan-wb/decision-writeback",
        headers={**auth_headers(Role.MARKETING_MANAGER, subject="marketer"), "x-tenant-id": "tenant-a",
                 "If-Actor-Match": "other-actor"},
        json={"actor": "forged", "decision": "approved", "reason": "cross role", "expected_status_history_count": 3},
    )
    assert cross_role.status_code == 403

    # Independent approval separation is preserved when captured principal matches creator.
    self_approve = client.post(
        "/priceops/plans/plan-wb/decision-writeback",
        headers={**headers, "x-subject-id": "plan-author",
                 "If-Actor-Match": "plan-author", "If-Tenant-Match": "tenant-a"},
        json={"actor": "forged", "decision": "approved", "reason": "self approve", "expected_status_history_count": 3},
    )
    assert self_approve.status_code == 403
    assert self_approve.json()["detail"]["code"] == "PRICEOPS_APPROVAL_SEPARATION_REQUIRED"

    # Mismatched captured actor or tenant is rejected before writeback or transition.
    for header, value, code in (
        ("If-Actor-Match", "other-pricer", "PRICEOPS_WRITEBACK_ACTOR_CONTEXT_CHANGED"),
        ("If-Tenant-Match", "tenant-b", "PRICEOPS_WRITEBACK_TENANT_CONTEXT_CHANGED"),
    ):
        mismatch = client.post(
            "/priceops/plans/plan-wb/decision-writeback",
            headers={"If-Actor-Match": "verified-pricer", "If-Tenant-Match": "tenant-a", header: value},
            json={"actor": "forged", "decision": "approved", "reason": "mismatch", "expected_status_history_count": 3},
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["detail"] == code

    # Stale expected_status_history_count returns PriceOps-shaped 409 with no writeback or approval.
    stale = client.post(
        "/priceops/plans/plan-wb/decision-writeback",
        headers={"If-Actor-Match": "verified-pricer", "If-Tenant-Match": "tenant-a"},
        json={"actor": "forged", "decision": "approved", "reason": "stale", "expected_status_history_count": 2},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"] == "PRICEOPS_WRITEBACK_PLAN_STATE_CHANGED"
    assert stale.json()["error"]["code"] == "conflict"
    assert service.repository.list_approvals("plan-wb") == []
    assert service.repository.list_decision_writebacks("plan-wb") == []

    # Valid versioned writeback succeeds and transitions plan.
    wb_headers = {
        "If-Actor-Match": "verified-pricer",
        "If-Tenant-Match": "tenant-a",
        "Idempotency-Key": "wb-approve-1",
    }
    body = {"actor": "forged", "decision": "approved", "reason": "independent approval", "expected_status_history_count": 3}
    first = client.post("/priceops/plans/plan-wb/decision-writeback", headers=wb_headers, json=body)
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["actor"] == "verified-pricer"
    assert service.repository.get_plan("plan-wb").status.value == "approved_for_pilot"
    assert len(service.repository.get_plan("plan-wb").status_history) == 4

    # Same-key replay succeeds with matching captured principal after state advanced.
    replay = client.post("/priceops/plans/plan-wb/decision-writeback", headers=wb_headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["decision_id"] == payload["decision_id"]
    assert replay.json()["audit_event_id"] == payload["audit_event_id"]

    # Mismatched captured actor or tenant is rejected BEFORE replay.
    for header, value, code in (
        ("If-Actor-Match", "other-pricer", "PRICEOPS_WRITEBACK_ACTOR_CONTEXT_CHANGED"),
        ("If-Tenant-Match", "tenant-b", "PRICEOPS_WRITEBACK_TENANT_CONTEXT_CHANGED"),
    ):
        denied_replay = client.post(
            "/priceops/plans/plan-wb/decision-writeback",
            headers={**wb_headers, header: value},
            json=body,
        )
        assert denied_replay.status_code == 409
        assert denied_replay.json()["detail"] == code

    # Direct service exact writeback replay still works after plan advanced, while new key hits stale error.
    direct_replay = service.writeback_decision(
        "plan-wb", actor="verified-pricer", decision="approved", reason="independent approval",
        idempotency_key="wb-approve-1", expected_status_history_count=3,
    )
    assert direct_replay.decision_id == payload["decision_id"]
    with pytest.raises(StalePricePlanStateError):
        service.writeback_decision(
            "plan-wb", actor="verified-pricer", decision="approved", reason="independent approval",
            idempotency_key="wb-approve-new", expected_status_history_count=3,
        )

    # Unversioned callers preserve persisted receipt fingerprints (omitted == explicit None).
    _seed_optimized_plan(service, "plan-legacy", created_by="plan-author")
    legacy_key = {"Idempotency-Key": "legacy-submit-1"}
    legacy_first = client.post("/priceops/plans/plan-legacy/submit", headers=legacy_key, json={"reason": "legacy submit"})
    assert legacy_first.status_code == 200, legacy_first.text
    legacy_replay = client.post(
        "/priceops/plans/plan-legacy/submit",
        headers=legacy_key,
        json={"reason": "legacy submit", "expected_status_history_count": None},
    )
    assert legacy_replay.status_code == 200, legacy_replay.text
    assert legacy_replay.json()["idempotent_replay"] is True
    assert legacy_replay.json()["audit_event_id"] == legacy_first.json()["audit_event_id"]
