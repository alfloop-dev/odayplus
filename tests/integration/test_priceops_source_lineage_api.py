"""PriceOps HTTP source lineage: production plans carry snapshot ids end to end.

Synthetic inputs over a real local durable owner (SQLite engine shared by the
PriceOps repository, command receipts and audit log) and the real production
Optuna/CVXPY optimizer. Nothing here is production data or production auth.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routes.priceops import create_priceops_router
from modules.priceops.application import ExplorationService
from modules.priceops.infrastructure.oss_optimizer import (
    PRICEOPS_OSS_SOLVER_VERSION,
    PriceOpsProductionOptimizer,
)
from shared.api.errors import install_error_handlers
from shared.audit import InMemoryAuditLog
from shared.domain.models import AddressLocation, Brand, Store, Tenant
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.command_receipts import TenantScopedCommandReceiptStore
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.job_queue import DurableJobQueue
from shared.infrastructure.persistence.repositories import (
    DurableAddressLocationRepository,
    DurableBrandRepository,
    DurablePriceOpsRepository,
    DurableStoreRepository,
    DurableTenantRepository,
    InMemoryBrandRepository,
    InMemoryStoreRepository,
)
from tests.integration.test_priceops_command_authority import proposal

CREATOR = {"x-subject-id": "verified-creator", "x-roles": "pricing_manager", "x-tenant-id": "tenant-a"}
REVIEWER = {**CREATOR, "x-subject-id": "verified-reviewer"}
CORRELATION_ID = "synthetic-source-lineage-api"


def _app(router):
    app = FastAPI()
    install_error_handlers(app)

    @app.middleware("http")
    async def correlation(request, call_next):
        request.state.correlation_id = CORRELATION_ID
        return await call_next(request)

    app.include_router(router)
    return TestClient(app, headers=CREATOR, raise_server_exceptions=False)


@pytest.fixture
def durable(tmp_path):
    engine = SqliteEngine(tmp_path / "synthetic-source-lineage.sqlite3")
    DurableTenantRepository(engine).save_tenant(Tenant(tenant_id="tenant-a"))
    brands = DurableBrandRepository(engine)
    stores = DurableStoreRepository(engine)
    brands.save_brand(Brand(brand_id="brand-a", tenant_id="tenant-a"))
    DurableAddressLocationRepository(engine).save_address(
        AddressLocation(address_id="address-a", tenant_id="tenant-a", raw_address="Synthetic address")
    )
    stores.save_store(Store(store_id="store-a", tenant_id="tenant-a", brand_id="brand-a", address_id="address-a"))
    repository = DurablePriceOpsRepository(SqliteDocumentStore(engine))
    audit = DurableAuditLog(engine)
    queue = DurableJobQueue(engine)

    def client(mode):
        return _app(create_priceops_router(
            repository=repository, audit_log=audit, job_queue=queue,
            store_repository=stores, brand_repository=brands,
            production_optimizer=PriceOpsProductionOptimizer(), runtime_mode=mode,
        ))

    try:
        yield client, repository, audit, queue
    finally:
        engine.close()


@pytest.fixture
def production(durable):
    client, repository, audit, _queue = durable
    return client("production"), repository, audit


def _body(plan_id, snapshot_ids):
    body = proposal(plan_id)
    if snapshot_ids is not None:
        body["items"][0]["source_snapshot_ids"] = snapshot_ids
    return body


def _assert_source_not_ready(response):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "unprocessable_entity"
    assert error["message"] == "價格輸入來源尚未備妥，無法執行正式最佳化。"
    assert "可追溯來源" in error["next_action"]
    assert error["correlation_id"] == CORRELATION_ID


def _events(audit, *event_types):
    return [event for event in audit.list_events() if event.event_type in event_types]


def test_production_plan_with_lineage_optimizes_and_reaches_pending_approval(production):
    client, repository, audit = production
    snapshots = ["synthetic-price-history-b", "synthetic-price-history-a", "synthetic-price-history-a", " "]

    created = client.post("/priceops/plans", json=_body("lineage-plan", snapshots),
                          headers={"Idempotency-Key": "lineage-create"})
    assert created.status_code == 201, created.text
    # Blank and repeated ids are not extra lineage.
    expected = ["synthetic-price-history-b", "synthetic-price-history-a"]
    assert created.json()["items"][0]["source_snapshot_ids"] == expected
    assert list(repository.get_plan("lineage-plan").items[0].source_snapshot_ids) == expected

    for suffix in ("simulate", "optimize"):
        response = client.post(f"/priceops/plans/lineage-plan/{suffix}", json={"reason": "synthetic verification"},
                               headers={"Idempotency-Key": f"lineage-{suffix}"})
        assert response.status_code == 200, response.text
    optimization = response.json()
    assert optimization["solver_version"] == PRICEOPS_OSS_SOLVER_VERSION
    assert optimization["solver_metadata"]["mode"] == "production_oss"
    assert optimization["solver_metadata"]["source_snapshot_ids"] == sorted(expected)
    stored = repository.get_optimization("lineage-plan")
    assert stored is not None and stored.solver_metadata["source_snapshot_ids"] == sorted(expected)

    submitted = client.post("/priceops/plans/lineage-plan/submit", json={"reason": "synthetic review request"},
                            headers={"Idempotency-Key": "lineage-submit"})
    assert submitted.status_code == 200, submitted.text
    assert repository.get_plan("lineage-plan").status.value == "pending_approval"


def test_production_optimizer_job_with_lineage_lists_snapshot_ids(production):
    client, repository, _audit = production
    response = client.post("/priceops/optimizer-jobs",
                           json={"plans": [_body("lineage-job-plan", ["synthetic-price-history-job"])]},
                           headers={"Idempotency-Key": "lineage-job"})
    assert response.status_code == 202, response.text
    plan_result = response.json()["plans"][0]
    assert plan_result["plan_id"] == "lineage-job-plan"
    assert plan_result["optimization"]["solver_metadata"]["source_snapshot_ids"] == ["synthetic-price-history-job"]
    assert repository.get_plan("lineage-job-plan").status.value == "optimized"


@pytest.mark.parametrize("snapshot_ids", [None, [], ["", "   "]])
def test_production_plan_without_lineage_is_rejected_before_persisting(production, snapshot_ids):
    client, repository, audit = production
    for _attempt in range(2):
        response = client.post("/priceops/plans", json=_body("no-lineage-plan", snapshot_ids),
                               headers={"Idempotency-Key": "no-lineage-create"})
        _assert_source_not_ready(response)
        assert repository.get_plan("no-lineage-plan") is None
    assert repository.list_plans() == []
    assert not _events(audit, "priceops.plan_created.v1", "priceops.optimized.v1")


def test_production_plan_rejected_when_any_item_lacks_lineage(production):
    client, repository, audit = production
    body = _body("mixed-lineage-plan", ["synthetic-price-history"])
    body["items"].append({**body["items"][0], "item_id": "second-item", "source_snapshot_ids": []})
    _assert_source_not_ready(client.post("/priceops/plans", json=body))
    assert repository.get_plan("mixed-lineage-plan") is None
    assert not _events(audit, "priceops.plan_created.v1")


def test_production_optimizer_job_missing_lineage_creates_no_plan_in_batch(production):
    client, repository, audit = production
    response = client.post("/priceops/optimizer-jobs", json={"plans": [
        _body("good-first", ["synthetic-price-history"]),
        _body("bad-second", None),
    ]}, headers={"Idempotency-Key": "mixed-lineage-batch"})
    _assert_source_not_ready(response)
    assert repository.get_plan("good-first") is None
    assert repository.get_plan("bad-second") is None
    assert not _events(audit, "priceops.optimized.v1")


def test_non_production_plan_without_lineage_is_still_created():
    stores = InMemoryStoreRepository()
    brands = InMemoryBrandRepository()
    brands.save_brand(Brand(brand_id="brand-a", tenant_id="tenant-a"))
    stores.save_store(Store(store_id="store-a", tenant_id="tenant-a", brand_id="brand-a", region_code="north"))
    client = _app(create_priceops_router(audit_log=InMemoryAuditLog(), store_repository=stores,
                                         brand_repository=brands, runtime_mode="poc"))
    created = client.post("/priceops/plans", json=_body("poc-plan", None))
    assert created.status_code == 201, created.text
    assert created.json()["items"][0]["source_snapshot_ids"] == []
    for suffix in ("simulate", "optimize"):
        response = client.post(f"/priceops/plans/poc-plan/{suffix}", json={"reason": "synthetic POC verification"})
        assert response.status_code == 200, response.text


def _command(kind, snapshot_ids=None):
    plan = _body("replay-1", snapshot_ids)
    if kind == "optimizer-jobs":
        return {"plans": [plan]}
    if kind == "exploration-candidates":
        return {"tenant_id": plan["tenant_id"], "items": plan["items"], "scope_brand_id": "brand-a"}
    return plan


def _legacy_command_body(kind):
    # Frozen origin/dev 002319ee8 wire serialization, deliberately independent
    # of today's Pydantic models and today's fingerprint serializer. In
    # particular the old item had no source_snapshot_ids field, but DID dump
    # all of its other defaults (so exclude_unset is not compatible).
    plan = {
        **proposal("replay-1"), "created_at": None, "idempotency_key": None,
        "exploration_gate_id": None, "exploration_algorithm": "THOMPSON_SAMPLING",
        "exploration_seed": None, "exploration_history": None,
    }
    plan["items"][0].update({
        "unit_cost": 30.0, "current_price": 80.0, "baseline_demand": 40.0,
        "elasticity_value": -1.0, "applicable_min_price": 60.0, "applicable_max_price": 100.0,
        "store_group": None, "sku_group": None, "price_demand_observations": None,
        "margin_floor_ratio": 0.15, "max_increase_pct": 0.15, "max_decrease_pct": 0.15,
        "price_ladder_step": 0.5, "min_price": None, "max_price": None,
        "horizon": "4week", "prediction_origin_time": None,
    })
    if kind == "optimizer-jobs":
        return {"plans": [plan], "optimized_at": None, "idempotency_key": None}
    if kind == "exploration-candidates":
        return {
            "tenant_id": "tenant-a", "items": plan["items"], "scope_brand_id": "brand-a",
            "scope_store_group": None, "scope_sku_group": None,
            "algorithm": "THOMPSON_SAMPLING", "seed": None, "history": None, "at": None,
        }
    return plan


def _prepare_preview(kind, repository):
    if kind == "exploration-candidates":
        now = datetime.now(UTC)
        ExplorationService(repository=repository).register_gate(
            tenant_id="tenant-a", budget_limit=10000,
            effective_from=now - timedelta(days=1), effective_to=now + timedelta(days=1),
            approved_by="synthetic-approver", approval_decision_id="synthetic-decision",
            approval_id="synthetic-approval", rollback_condition="synthetic margin guard",
            decision_policy_version_id="synthetic-policy", scope_brand_id="brand-a",
        )


LEGACY_CASES = [
    ("plans", "poc", "priceops:create_plan", 201),
    ("plans", "production", "priceops:create_plan", 201),
    ("optimizer-jobs", "poc", "priceops:create_optimizer_job", 202),
    ("exploration-candidates", "poc", "priceops:exploration_preview", 200),
]


@pytest.mark.parametrize("kind,mode,scope,status_code", LEGACY_CASES)
@pytest.mark.parametrize("snapshot_ids", [None, []])
def test_pre_lineage_durable_receipt_replays_without_reexecuting(
    durable, kind, mode, scope, status_code, snapshot_ids,
):
    client, repository, audit, queue = durable
    _prepare_preview(kind, repository)
    endpoint = f"/priceops/{kind}"
    # Obtain a real successful HTTP response for a pre-existing untraced plan
    # (or preview), then persist a legacy receipt using the frozen old payload.
    first = client("poc").post(endpoint, json=_command(kind))
    assert first.status_code == status_code, first.text
    stored = TenantScopedCommandReceiptStore(queue=queue, service="priceops").run(
        tenant_id="tenant-a", idempotency_key="pre-lineage-key", scope=scope,
        payload={"verified_actor": CREATOR["x-subject-id"], "body": _legacy_command_body(kind)},
        correlation_id=CORRELATION_ID,
        operation=lambda receipt_id: (
            {**first.json(), "job_id": receipt_id} if kind == "optimizer-jobs" else first.json()
        ),
    )
    plans_before = [plan.to_dict() for plan in repository.list_plans()]
    business_events = ("priceops.plan_created.v1", "priceops.optimized.v1", "priceops.exploration_previewed.v1")
    events_before = _events(audit, *business_events)
    headers = {"Idempotency-Key": "pre-lineage-key"}
    active_client = client(mode)
    replay = active_client.post(endpoint, json=_command(kind, snapshot_ids), headers=headers)
    assert replay.status_code == status_code, replay.text
    assert replay.json() == {**stored.value, "created": False, "idempotent_replay": True}

    for body, actor in (
        (_command(kind, ["new-source"]), CREATOR["x-subject-id"]),
        (_command(kind, snapshot_ids), "other-verified-creator"),
    ):
        conflict = active_client.post(endpoint, json=body, headers={**headers, "x-subject-id": actor})
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
    assert [plan.to_dict() for plan in repository.list_plans()] == plans_before
    # Authorization still audits every request, including a replay or conflict.
    assert _events(audit, *business_events) == events_before


@pytest.mark.parametrize("kind,mode,status_code", [
    ("plans", "poc", 201), ("plans", "production", 201),
    ("optimizer-jobs", "poc", 202), ("optimizer-jobs", "production", 202),
    ("exploration-candidates", "poc", 200),
])
def test_nonempty_lineage_and_verified_actor_remain_in_command_fingerprint(durable, kind, mode, status_code):
    client, repository, audit, _queue = durable
    _prepare_preview(kind, repository)
    active_client = client(mode)
    endpoint = f"/priceops/{kind}"
    headers = {"Idempotency-Key": "source-bound-key"}
    body = _command(kind, ["synthetic-source-a"])
    first = active_client.post(endpoint, json=body, headers=headers)
    assert first.status_code == status_code, first.text
    business_events = ("priceops.plan_created.v1", "priceops.optimized.v1", "priceops.exploration_previewed.v1")
    events_before = _events(audit, *business_events)
    replay = active_client.post(endpoint, json=body, headers=headers)
    assert replay.status_code == status_code, replay.text
    assert replay.json()["idempotent_replay"] is True
    for changed_body, actor in (
        (_command(kind, ["synthetic-source-b"]), CREATOR["x-subject-id"]),
        (_command(kind), CREATOR["x-subject-id"]),
        (body, "other-verified-creator"),
    ):
        conflict = active_client.post(endpoint, json=changed_body, headers={**headers, "x-subject-id": actor})
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
    assert _events(audit, *business_events) == events_before
