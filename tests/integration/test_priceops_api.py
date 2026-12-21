from __future__ import annotations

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


def test_transition_audit_matches_durable_history_on_replay(activation_context) -> None:
    case = activation_context
    enable_with_two_verified_admins(case)
    plan_id = "audit-reasons"
    created = case.client.post("/priceops/plans", json=proposal(plan_id))
    assert created.status_code == 201, created.text
    for operation, body in (
        ("simulate", {}),
        ("optimize", {"reason": "constrain price change"}),
        ("submit", {}),
        ("approve", {"actor_id": "reviewer", "reason": "reviewed pilot limits"}),
        ("activate", {"executor": "pricer"}),
    ):
        path = f"/priceops/plans/{plan_id}/{operation}"
        headers = actor_headers("reviewer" if operation == "approve" else "pricer")
        headers["Idempotency-Key"] = f"audit-{operation}"
        headers["x-correlation-id"] = f"corr-{operation}"
        first = case.client.post(path, headers=headers, json=body)
        assert first.status_code == 200, first.text
        payload = first.json()
        history = case.repository.get_plan(plan_id).status_history
        before = [e for e in case.audit.list_events() if e.event_type.startswith("priceops.")]
        replay = case.client.post(path, headers=headers, json=body)
        assert replay.status_code == 200, replay.text
        assert replay.json()["idempotent_replay"] is True
        assert replay.json()["audit_event_id"] == payload["audit_event_id"]
        assert case.repository.get_plan(plan_id).status_history == history
        assert [e for e in case.audit.list_events() if e.event_type.startswith("priceops.")] == before
        (event,) = (item for item in before if item.event_id == payload["audit_event_id"])
        assert event.correlation_id == payload["correlation_id"] == f"corr-{operation}"
        assert event.metadata["reason"] == history[-1].reason
        assert history[-1].reason
