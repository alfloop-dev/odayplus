from __future__ import annotations

import json

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from shared.auth import Role
from tests.integration._authz import auth_headers
from tests.integration.test_priceops_activation_feature_flag import (
    context,
    enable_with_two_verified_admins,
)
from tests.integration.test_priceops_activation_feature_flag import (
    headers as actor_headers,
)
from tests.integration.test_priceops_atomic_commands import effects
from tests.integration.test_priceops_command_authority import proposal

activation_context = context

PRICEOPS_HEADERS = {**auth_headers(Role.PRICING_MANAGER), "x-tenant-id": "oday-tw"}


def test_priceops_comparison_api_blocks_infeasible_approval() -> None:
    client = TestClient(
        create_app(),
        headers={**PRICEOPS_HEADERS, "x-correlation-id": "corr-priceops-api"},
    )
    plan_id = "api-price-plan-infeasible"

    optimizer = client.post(
        "/priceops/optimizer-jobs",
        json={
            "optimized_at": "2026-06-28T03:00:00Z",
            "plans": [
                {
                    "tenant_id": "oday-tw",
                    "plan_id": plan_id,
                    "items": [
                        {
                            "item_id": "api-price-item-1",
                            "store_id": "api-store-1",
                            "machine_type": "washer-20kg",
                            "unit_cost": 10.0,
                            "current_price": 5.0,
                            "baseline_demand": 500.0,
                            "elasticity_value": -1.0,
                            "applicable_min_price": 4.0,
                            "applicable_max_price": 6.0,
                            "margin_floor_ratio": 0.2,
                            "max_increase_pct": 0.1,
                        }
                    ],
                }
            ],
        },
    )

    assert optimizer.status_code == status.HTTP_202_ACCEPTED
    comparison = client.get(f"/priceops/plans/{plan_id}/comparison")

    assert comparison.status_code == status.HTTP_200_OK
    comparison_body = comparison.json()
    assert comparison_body["is_feasible"] is False
    assert comparison_body["is_approvable"] is False
    assert comparison_body["items"][0]["constraint_status"] == "HARD_CONSTRAINT_FAILED"
    assert comparison_body["rollback_ready"] is True

    submit = client.post(
        f"/priceops/plans/{plan_id}/submit",
        json={"actor": "pricing-manager", "reason": "send infeasible plan to approval"},
    )
    assert submit.status_code == status.HTTP_200_OK

    approval = client.post(
        f"/priceops/plans/{plan_id}/approve",
        headers=auth_headers(Role.PRICING_MANAGER, subject="independent-pricer"),
        json={
            "actor_id": "pricing-director",
            "reason": "attempted approval should be blocked",
            "decision": "APPROVE",
        },
    )

    assert approval.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "cannot be approved" in approval.json()["detail"]


def test_priceops_runtime_error_does_not_leak_raw_message(monkeypatch) -> None:
    correlation_id = "corr-priceops-err-test"
    client = TestClient(
        create_app(),
        headers={**PRICEOPS_HEADERS, "x-correlation-id": correlation_id},
    )
    plan_id = "api-price-plan-error-test"

    optimizer = client.post(
        "/priceops/optimizer-jobs",
        json={
            "optimized_at": "2026-06-28T03:00:00Z",
            "plans": [
                {
                    "tenant_id": "oday-tw",
                    "plan_id": plan_id,
                    "items": [
                        {
                            "item_id": "api-price-item-1",
                            "store_id": "api-store-1",
                            "machine_type": "washer-20kg",
                            "unit_cost": 10.0,
                            "current_price": 5.0,
                            "baseline_demand": 500.0,
                            "elasticity_value": -1.0,
                            "applicable_min_price": 4.0,
                            "applicable_max_price": 6.0,
                            "margin_floor_ratio": 0.2,
                            "max_increase_pct": 0.1,
                        }
                    ],
                }
            ],
        },
    )
    assert optimizer.status_code == status.HTTP_202_ACCEPTED

    from modules.priceops.application import PriceOpsService

    def _broken_submit(self, *args, **kwargs):
        raise RuntimeError("secret_internal_pricing_cluster_leak=192.168.1.100")

    monkeypatch.setattr(PriceOpsService, "submit_for_approval", _broken_submit)

    response = client.post(
        f"/priceops/plans/{plan_id}/submit",
        json={"actor": "pricing-manager", "reason": "test runtime error handling"},
    )
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert "secret_internal_pricing_cluster_leak" not in response.text
    assert correlation_id in response.text
    assert "PriceOps plan transition failed" in response.json()["detail"]


DEFAULT_REASONS = {
    "simulate": "demand and margin simulation",
    "simulate-scenario": "candidate scenario simulation",
    "optimize": "constrained price optimization",
    "submit": "submitted for pilot approval",
    "rollback": "explicit rollback",
}


@pytest.mark.parametrize(
    ("sent", "effective"),
    [
        ({}, None),
        ({"reason": " \t\n "}, None),
        ({"reason": "reviewed margin limits"}, "reviewed margin limits"),
        ({"reason": "  reviewed margin limits \n"}, "reviewed margin limits"),
    ],
    ids=["omitted", "blank", "plain", "padded"],
)
def test_effective_reason_is_identical_in_history_and_audit(activation_context, sent, effective) -> None:
    case = activation_context
    enable_with_two_verified_admins(case)
    plan_id = "audit-reasons"
    created = case.client.post("/priceops/plans", json=proposal(plan_id))
    assert created.status_code == 201, created.text

    def history():
        return case.repository.get_plan(plan_id).status_history

    for operation, extra in (
        ("simulate", {}),
        ("simulate-scenario", {"candidate_prices": {"new-item": 80}}),
        ("optimize", {}),
        ("submit", {}),
        ("approve", {"actor_id": "forged"}),
        ("activate", {"executor": "forged"}),
        ("rollback", {}),
    ):
        path = f"/priceops/plans/{plan_id}/{operation}"
        actor = "reviewer" if operation == "approve" else "pricer"
        command_headers = {
            **actor_headers(actor),
            "Idempotency-Key": f"audit-{operation}",
            "x-correlation-id": f"corr-{operation}",
        }
        body = {**extra, **sent}
        before_history = history()
        before = effects(case.engine)

        for denied_actor, denied_status in (("admin-a", 403), ("foreign-pricer", 404)):
            denied = case.client.post(path, headers=actor_headers(denied_actor), json=body)
            assert denied.status_code == denied_status, denied.text
            assert effects(case.engine) == before

        if operation == "approve" and effective is None:
            # Approval has no default: refuse without state, audit or receipt,
            # leaving the same key usable for a decision that carries a reason.
            refused = case.client.post(path, headers=command_headers, json=body)
            assert refused.status_code == 422, refused.text
            assert effects(case.engine) == before
            body = {**extra, "reason": " independently reviewed "}
            expected = "independently reviewed"
        elif operation == "activate":
            # The activation contract has no caller reason; the service owns it.
            expected = "price treatment executed"
        else:
            expected = effective or DEFAULT_REASONS[operation]

        first = case.client.post(path, headers=command_headers, json=body)
        assert first.status_code == 200, first.text
        payload = first.json()
        after_history = history()
        if operation == "simulate-scenario":
            assert after_history == before_history
        else:
            assert after_history[:-1] == before_history
            assert after_history[-1].reason == expected
            assert after_history[-1].actor == actor
        (event,) = (e for e in case.audit.list_events() if e.event_id == payload["audit_event_id"])
        assert event.metadata["reason"] == expected
        assert event.actor == actor
        assert event.correlation_id == payload["correlation_id"] == f"corr-{operation}"

        committed = effects(case.engine)
        assert len(committed["audits"]) == len(before["audits"]) + 1
        replay = case.client.post(path, headers=command_headers, json=body)
        assert replay.status_code == 200, replay.text
        assert replay.json()["idempotent_replay"] is True
        assert replay.json()["audit_event_id"] == payload["audit_event_id"]
        assert replay.json()["correlation_id"] == payload["correlation_id"]
        assert effects(case.engine) == committed

        if operation != "activate" and body.get("reason", "") != expected:
            # Fingerprints cover the original body, so existing receipts keep
            # matching: spelling out the effective reason is a different command.
            conflict = case.client.post(path, headers=command_headers, json={**body, "reason": expected})
            assert conflict.status_code == 409, conflict.text
            assert effects(case.engine) == committed


ACTIVATION_REASON = "price treatment executed"
CALLER_ACTIVATION_NOTE = "caller go-live note"


def activation_receipt(engine, key):
    (row,) = (
        r for r in effects(engine)["jobs"]
        if r["job_type"].endswith(".command-receipt")
        and (r["idempotency_key"] or "").endswith(f":priceops:priceops.activated.v1:durable-plan:{key}")
    )
    return json.loads(row["payload_json"])


@pytest.mark.parametrize(
    "sent",
    [{}, {"reason": CALLER_ACTIVATION_NOTE}, {"reason": " \t\n "}],
    ids=["omitted", "plain", "blank"],
)
def test_activation_records_only_the_service_reason_and_replays_unchanged(activation_context, sent) -> None:
    # The activation contract carries no reason: the service writes the
    # transition reason, and history and audit both record exactly that value.
    case = activation_context
    enable_with_two_verified_admins(case)
    path = "/priceops/plans/durable-plan/activate"
    command_headers = {
        **actor_headers("pricer"),
        "Idempotency-Key": "activation-contract",
        "x-correlation-id": "corr-activation-contract",
    }
    body = {"executor": "forged", **sent}
    before_history = case.repository.get_plan("durable-plan").status_history
    before = effects(case.engine)

    first = case.client.post(path, headers=command_headers, json=body)
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["idempotent_replay"] is False

    after_history = case.repository.get_plan("durable-plan").status_history
    assert after_history[:-1] == before_history
    assert after_history[-1].reason == ACTIVATION_REASON
    assert after_history[-1].actor == "pricer"
    assert payload["plan"]["status_history"][-1]["reason"] == ACTIVATION_REASON
    (event,) = (e for e in case.audit.list_events() if e.event_id == payload["audit_event_id"])
    assert event.event_type == "priceops.activated.v1"
    assert event.metadata["reason"] == ACTIVATION_REASON
    assert event.actor == "pricer"
    assert event.correlation_id == payload["correlation_id"] == "corr-activation-contract"

    committed = effects(case.engine)
    assert len(committed["audits"]) == len(before["audits"]) + 1
    receipt = activation_receipt(case.engine, "activation-contract")
    # Caller text reaches no record: not the plan, audit, receipt or response.
    # The blank variant is covered by the exact equalities above.
    for record in (repr(committed), json.dumps(receipt), first.text):
        assert CALLER_ACTIVATION_NOTE not in record

    # Same key replays the committed result: same audit event, no new audit,
    # and the receipt and its fingerprint stay as recorded. The caller reason
    # is outside the contract, so any variant of it is the same command.
    for variant in ({}, {"reason": CALLER_ACTIVATION_NOTE}, {"reason": " \t\n "}):
        replay = case.client.post(path, headers=command_headers, json={"executor": "forged", **variant})
        assert replay.status_code == 200, replay.text
        replayed = replay.json()
        assert replayed["idempotent_replay"] is True
        assert {k: v for k, v in replayed.items() if k != "idempotent_replay"} == {
            k: v for k, v in payload.items() if k != "idempotent_replay"
        }
        assert replayed["audit_event_id"] == payload["audit_event_id"]
        assert effects(case.engine) == committed
        assert activation_receipt(case.engine, "activation-contract") == receipt


def test_process_local_blank_approval_reason_leaves_no_receipt() -> None:
    # The process-local receipt store has no rollback: a refusal after the
    # key is reserved would leave a FAILED receipt that blocks the same key.
    from shared.audit import InMemoryAuditLog
    from shared.jobs.queue import InMemoryJobQueue

    queue, audit = InMemoryJobQueue(), InMemoryAuditLog()
    client = TestClient(
        create_app(job_queue=queue, audit_log=audit),
        headers={**PRICEOPS_HEADERS, "x-correlation-id": "corr-blank-approval"},
    )
    plan_id = "api-price-plan-blank-approval"
    optimizer = client.post(
        "/priceops/optimizer-jobs",
        json={
            "optimized_at": "2026-06-28T03:00:00Z",
            "plans": [{
                "tenant_id": "oday-tw",
                "plan_id": plan_id,
                "items": [{
                    "item_id": "api-price-item-1",
                    "store_id": "api-store-1",
                    "machine_type": "washer-20kg",
                    "unit_cost": 10.0,
                    "current_price": 15.0,
                    "baseline_demand": 500.0,
                    "elasticity_value": -1.0,
                    "applicable_min_price": 13.0,
                    "applicable_max_price": 18.0,
                    "margin_floor_ratio": 0.2,
                    "max_increase_pct": 0.1,
                }],
            }],
        },
    )
    assert optimizer.status_code == status.HTTP_202_ACCEPTED, optimizer.text
    submit = client.post(
        f"/priceops/plans/{plan_id}/submit",
        json={"actor": "pricing-manager", "reason": "send plan to approval"},
    )
    assert submit.status_code == status.HTTP_200_OK, submit.text

    path = f"/priceops/plans/{plan_id}/approve"
    approver = {
        **auth_headers(Role.PRICING_MANAGER, subject="independent-pricer"),
        "Idempotency-Key": "blank-approval",
    }
    receipt_key = (
        "command:v1:priceops:oday-tw:"
        f"priceops:priceops.approved.v1:{plan_id}:blank-approval"
    )

    def state():
        plan = client.get(f"/priceops/plans/{plan_id}")
        assert plan.status_code == status.HTTP_200_OK, plan.text
        jobs = {job_id: (job.status, job.version) for job_id, job in queue._jobs.items()}
        # Authorization allow/deny records are per request; compare transitions.
        events = [e.event_id for e in audit.list_events() if e.event_type.startswith("priceops.")]
        return plan.json()["status_history"], events, jobs

    before = state()
    for blank in (" \t\n ", " "):
        refused = client.post(path, headers=approver, json={"actor_id": "forged", "reason": blank})
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, refused.text
        assert refused.json()["detail"] == "decision reason is required"
        assert queue.get_by_idempotency_key(receipt_key) is None
        assert state() == before

    # Separation of duties still runs before the reason check.
    own = client.post(path, json={"actor_id": "forged", "reason": " "})
    assert own.status_code == status.HTTP_403_FORBIDDEN, own.text
    assert state() == before

    body = {"actor_id": "forged", "reason": " independently reviewed "}
    approved = client.post(path, headers=approver, json=body)
    assert approved.status_code == status.HTTP_200_OK, approved.text
    payload = approved.json()
    assert payload["idempotent_replay"] is False
    history = client.get(f"/priceops/plans/{plan_id}").json()["status_history"]
    assert history[-1]["reason"] == "independently reviewed"
    assert history[-1]["actor"] == "independent-pricer"
    (event,) = (e for e in audit.list_events() if e.event_id == payload["audit_event_id"])
    assert event.metadata["reason"] == "independently reviewed"
    committed = state()

    replay = client.post(path, headers=approver, json=body)
    assert replay.status_code == status.HTTP_200_OK, replay.text
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["audit_event_id"] == payload["audit_event_id"]
    assert state() == committed

    # A blank reason on the committed key is refused without touching it.
    blank_again = client.post(path, headers=approver, json={"actor_id": "forged", "reason": " "})
    assert blank_again.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, blank_again.text
    assert state() == committed
