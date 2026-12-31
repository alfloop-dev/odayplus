from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import uvloop
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from apps.api.app.routes.operator import create_operator_router
from apps.api.app.routes.operator_modules import create_operator_store_ops_router
from modules.opsboard.application.operator_live_repository import (
    OperatorLiveRepository,
    OperatorLiveRepositoryError,
)
from modules.opsboard.application.store_ops import (
    DurableStoreOpsRepository,
    InMemoryStoreOpsRepository,
)
from shared.api.errors import install_error_handlers
from shared.infrastructure.persistence import (
    DurableAVMRepository,
    DurableListingRepository,
    DurableNetPlanRepository,
    DurablePriceOpsRepository,
    DurableSiteScoreRepository,
)
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.factory import _durable_bundle
from shared.infrastructure.persistence.operator_domains import (
    DurableOperatorDomainStateRepository,
    TenantScopedDocumentStore,
)
from shared.infrastructure.persistence.repositories import DurableDecisionStore
from tests.intake_registry_fixture import (
    APPROVER,
    AT,
    MANAGER,
    OWNER,
    TENANT,
    _audit_retention_row,
    _calendar_row,
    _workflow_row,
)
from tests.integration.test_intake_registry_calendar_postgresql import (
    _bundle as _postgres_bundle,
)
from tests.integration.test_intake_registry_calendar_postgresql import (
    _insert_policy,
)
from tests.integration.test_operator_intake_workflow_postgresql import (
    _seed_historical_submission,
)
from tests.integration.test_operator_intake_workflow_postgresql import (
    bridge_database as bridge_database,
)

BASE = "/api/v1/operator"
SEED_IDS = {
    "HZ-01",
    "L-2024",
    "CS-1001",
    "RV-701",
    "RB-801",
    "seg-metro-dinner",
    "ap-store-1042",
}


@pytest.fixture(autouse=True)
def _use_production_event_loop_policy() -> Any:
    previous = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(previous)


class _UnusedModelRuntime:
    def infer(self, **_kwargs: Any) -> Any:
        raise AssertionError("empty canonical stores must not invoke SiteScore")


def _headers(tenant_id: str, *, idempotency_key: str | None = None) -> dict[str, str]:
    headers = {
        "x-subject-id": f"operator-{tenant_id}",
        "x-roles": "operations_manager,site_reviewer,expansion_user",
        "x-operator-role": "expansion-manager",
        "x-tenant-id": tenant_id,
        "x-correlation-id": f"corr-{tenant_id}",
    }
    if idempotency_key is not None:
        headers["idempotency-key"] = idempotency_key
    return headers


def _ops_headers(
    tenant_id: str,
    *,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    return {
        **_headers(tenant_id, idempotency_key=idempotency_key),
        "x-operator-role": "ops-lead",
    }


def _franchisee_headers(
    tenant_id: str,
    *,
    idempotency_key: str | None = None,
    store_ids: str = "STORE-001",
) -> dict[str, str]:
    headers = {
        "x-subject-id": f"franchisee-{tenant_id}",
        "x-roles": "franchisee",
        "x-tenant-id": tenant_id,
        "x-store-ids": store_ids,
        "x-correlation-id": f"corr-franchisee-{tenant_id}",
    }
    if idempotency_key is not None:
        headers["idempotency-key"] = idempotency_key
    return headers


class _StaticLiveRepository:
    """Small non-fixture live projection for canonical shell write tests."""

    @property
    def data_origin(self) -> dict[str, Any]:
        return {
            "kind": "live",
            "sourceId": "operator-shell-live-test",
            "persistenceMode": "postgresql",
        }

    def load_state(self, *, tenant_id: str, **_scope: Any) -> dict[str, Any]:
        origin = {**self.data_origin, "tenantId": tenant_id}
        return {
            "_meta": {
                "generatedAt": "2026-07-30T12:00:00+00:00",
                "dataMode": "live",
                "dataOrigin": origin,
                "tenantId": tenant_id,
                "recordCounts": {"workQueue": 1, "notifications": 1},
                "sections": {
                    "workQueue": {
                        "state": "live",
                        "source": "operator-shell-live-test",
                        "recordCount": 1,
                    },
                    "approvals": {
                        "state": "available",
                        "source": "operator-shell-live-test",
                        "recordCount": 0,
                    },
                    "notifications": {
                        "state": "live",
                        "source": "operator-shell-live-test",
                        "recordCount": 1,
                    },
                },
            },
            "workQueue": [
                {
                    "id": "LIVE-STORE-TASK-1",
                    "title": "門市冷藏櫃檢查",
                    "status": "open",
                    "time": "12:00",
                    "owner": "門市營運",
                    "meta": "SLA 追蹤",
                    "tone": "danger",
                    "workspace": "store",
                    "roles": ["ops-lead"],
                    "target": {
                        "workspace": "store",
                        "entityId": "LIVE-STORE-TASK-1",
                        "tab": "overview",
                    },
                }
            ],
            "notifications": [
                {
                    "id": "LIVE-STORE-NOTIFICATION-1",
                    "title": "冷藏櫃溫度異常",
                    "detail": "門市需在 SLA 內確認",
                    "tone": "danger",
                    "roles": ["ops-lead"],
                    "target": {
                        "workspace": "store",
                        "entityId": "LIVE-STORE-TASK-1",
                    },
                }
            ],
            "decisions": [],
            "riskRows": [],
            "auditFeed": [],
            "kpis": [],
        }


class _ScopeCapturingLiveRepository(_StaticLiveRepository):
    """Record the exact live repository scope selected by the HTTP route."""

    def __init__(self) -> None:
        self.load_scopes: list[dict[str, Any]] = []

    def load_state(self, *, tenant_id: str, **scope: Any) -> dict[str, Any]:
        self.load_scopes.append({"tenant_id": tenant_id, **scope})
        return super().load_state(tenant_id=tenant_id, **scope)


def _live_app(
    database_path: Path | None,
    *,
    allow_test_reset: bool = False,
    live_repository: Any | None = None,
    bundle: Any | None = None,
    with_priceops_masters: bool = False,
) -> tuple[FastAPI, Any]:
    bundle = bundle if bundle is not None else _durable_bundle(database_path)
    workflow_store = getattr(bundle, "assisted_intake_store", None)
    document_store = workflow_store._store if workflow_store else SqliteDocumentStore(bundle.engine)

    def scoped(tenant_id: str) -> TenantScopedDocumentStore:
        return TenantScopedDocumentStore(document_store, tenant_id)

    app = FastAPI()
    app.state.job_queue = bundle.job_queue

    @app.middleware("http")
    async def correlation_id(request: Request, call_next: Any) -> Any:
        request.state.correlation_id = request.headers.get(
            "x-correlation-id",
            "corr-live-test",
        )
        return await call_next(request)

    app.include_router(
        create_operator_router(
            audit_log=bundle.audit_log,
            document_store=document_store,
            listing_repository_for_tenant=lambda tenant_id: DurableListingRepository(
                scoped(tenant_id)
            ),
            sitescore_repository_for_tenant=lambda tenant_id: DurableSiteScoreRepository(
                scoped(tenant_id)
            ),
            sitescore_decision_repository_for_tenant=lambda tenant_id: DurableDecisionStore(
                scoped(tenant_id)
            ),
            avm_repository_for_tenant=lambda tenant_id: DurableAVMRepository(scoped(tenant_id)),
            netplan_repository_for_tenant=lambda tenant_id: DurableNetPlanRepository(
                scoped(tenant_id)
            ),
            priceops_repository_for_tenant=lambda tenant_id: DurablePriceOpsRepository(
                scoped(tenant_id)
            ),
            model_runtime=_UnusedModelRuntime(),
            priceops_store_repository=(bundle.store_repository if with_priceops_masters else None),
            priceops_brand_repository=(bundle.brand_repository if with_priceops_masters else None),
            intake_workflow_store=workflow_store,
            intake_workflow_policy=getattr(bundle, "assisted_intake_workflow_policy", None),
            live_repository=live_repository or OperatorLiveRepository(bundle),
            require_live_data=True,
            persistence_mode="postgresql",
            provider_mode="live",
            allow_test_reset=allow_test_reset,
        ),
        prefix="/api/v1",
    )
    return app, bundle


@pytest.mark.parametrize(("roles", "tabs"), [
    ("auditor,platform_admin", ["rebalance"]),
    ("operator_viewer", ["areas", "radar", "candidates", "score", "compare", "review"]),
])
def test_live_bootstrap_and_today_project_verified_navigation(tmp_path, roles, tabs) -> None:
    app, bundle = _live_app(tmp_path / "nav.sqlite3", live_repository=_StaticLiveRepository())
    try:
        client = TestClient(app)
        headers = {
            "X-Subject-Id": "nav-probe", "X-Roles": roles,
            "X-Tenant-Id": "tenant-a", "X-Operator-Role": "pm-audit",
        }
        for path in ("bootstrap", "today"):
            response = client.get(f"{BASE}/{path}", headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["meta"]["dataMode"] == "live"
            assert response.json()["navigation"]["allowedTabs"]["network"] == tabs
        for endpoint, tab in [
            ("network-listings", "radar"), ("network-scoring", "score"),
            ("network-reviews", "review"), ("network-rebalance", "rebalance"),
        ]:
            response = client.get(f"{BASE}/{endpoint}", headers=headers)
            assert (response.status_code != 403) == (tab in tabs), response.text
    finally:
        bundle.engine.close()


def _postgres_live_app(database, monkeypatch):
    """Production workflow dependencies use a real isolated PostgreSQL engine."""
    return _live_app(None, bundle=_postgres_bundle(database, monkeypatch))


def _second_workflow_tenant(database):
    """A second explicitly synthetic registry, never installed in product code."""
    tenant = "00000000-0000-0000-0000-000000000002"
    ids = {APPROVER: "00000000-0000-0000-0000-000000000201",
           MANAGER: "00000000-0000-0000-0000-000000000202",
           OWNER: "00000000-0000-0000-0000-000000000203"}
    with database.connect() as conn:
        conn.execute("INSERT INTO core.tenants (tenant_id,tenant_name) VALUES (%s,%s)",
                     (tenant, "Synthetic second workflow tenant"))
        for source, target in ids.items():
            conn.execute("""INSERT INTO identity.accounts
                (account_id,tenant_id,username,email,status,created_by)
                SELECT %s,%s,%s,%s,status,created_by FROM identity.accounts WHERE account_id=%s""",
                         (target, tenant, target, target + "@example.invalid", source))
            conn.execute("""INSERT INTO identity.account_roles(account_id,role,granted_by)
                SELECT %s,role,granted_by FROM identity.account_roles WHERE account_id=%s""", (target, source))
            conn.execute("INSERT INTO identity.account_scopes(account_id) VALUES (%s)", (target,))
        for row in (_workflow_row(), _calendar_row(at=AT), _audit_retention_row()):
            parameters = deepcopy(row.parameters)
            if "calendar_version_id" in parameters:
                parameters["calendar_version_id"] = parameters["calendar_version_id"].replace(TENANT, tenant)
            _insert_policy(conn, replace(row, tenant_id=tenant, approved_by=ids[APPROVER],
                                        policy_version_id=row.policy_version_id.replace(TENANT, tenant),
                                        parameters=parameters))
    return tenant, ids[MANAGER]


@pytest.mark.requires_live_env
def test_live_router_mounts_all_operator_domain_routes_without_seed_rows(
    bridge_database, monkeypatch,
) -> None:
    app, bundle = _postgres_live_app(bridge_database, monkeypatch)
    try:
        paths = set(app.openapi()["paths"])
        assert {
            f"{BASE}/shell/search",
            f"{BASE}/shell/admin",
            f"{BASE}/shell/settings",
            f"{BASE}/shell/franchisee",
            f"{BASE}/shell/tasks/{{task_id}}/assignment",
            f"{BASE}/shell/notifications/preferences",
            f"{BASE}/shell/notifications/{{notification_id}}/acknowledgement",
            f"{BASE}/network-listings",
            f"{BASE}/network-listings/intake/submit",
            f"{BASE}/network-scoring",
            f"{BASE}/network-scoring/score",
            f"{BASE}/network-reviews",
            f"{BASE}/network-reviews/{{review_id}}/decide",
            f"{BASE}/network-rebalance",
            f"{BASE}/network-rebalance/stores/{{store_id}}/avm/request",
            f"{BASE}/growth/actions",
            f"{BASE}/governance/snapshot",
            f"{BASE}/governance/evidence-package",
        } <= paths

        with TestClient(app) as client:
            headers = {**_headers(TENANT), "x-subject-id": MANAGER}
            ops_headers = {**_ops_headers(TENANT), "x-subject-id": MANAGER}
            franchisee_headers = {**_franchisee_headers(TENANT), "x-subject-id": MANAGER}
            shell_search = client.get(
                f"{BASE}/shell/search",
                headers=headers,
                params={"q": ""},
            )
            shell_tasks = client.get(f"{BASE}/shell/tasks", headers=headers)
            shell_notifications = client.get(
                f"{BASE}/shell/notifications",
                headers=headers,
            )
            shell_admin = client.get(f"{BASE}/shell/admin", headers=ops_headers)
            shell_settings = client.get(f"{BASE}/shell/settings", headers=headers)
            shell_franchisee = client.get(
                f"{BASE}/shell/franchisee",
                headers=franchisee_headers,
            )
            payloads = [
                client.get(f"{BASE}/network-listings", headers=headers).json(),
                client.get(f"{BASE}/network-scoring", headers=headers).json(),
                client.get(f"{BASE}/network-reviews", headers=headers).json(),
                client.get(f"{BASE}/network-rebalance", headers=headers).json(),
                client.get(f"{BASE}/growth/actions", headers=headers).json(),
                client.get(f"{BASE}/governance/snapshot", headers=headers).json(),
            ]

        assert shell_search.status_code == 200
        assert shell_tasks.status_code == 200
        task_payload = shell_tasks.json()
        assert task_payload["facets"]["sla"]["breached"] == 0
        assert task_payload["facets"]["assignee"]["me"] == 0
        assert task_payload["assignableRoles"]
        assert shell_notifications.status_code == 200
        notification_payload = shell_notifications.json()
        assert notification_payload["unacknowledged"] == 0
        assert notification_payload["preferences"]["severityFloor"] == "info"
        assert shell_admin.status_code == 200
        assert shell_settings.status_code == 200
        assert shell_settings.json()["isDefault"] is True
        assert shell_franchisee.status_code == 200
        assert shell_franchisee.json()["tasks"] == []

        serialized = str(payloads)
        assert all(seed_id not in serialized for seed_id in SEED_IDS)
        assert payloads[0]["listings"] == []
        assert payloads[0]["assistedIntakes"] == []
        assert payloads[1]["candidates"] == []
        assert payloads[2]["reviews"] == []
        assert payloads[3]["stores"] == []
        assert payloads[4]["items"] == []
        assert payloads[5]["approvals"] == []
    finally:
        bundle.engine.close()


def test_live_shell_writes_are_tenant_scoped_and_recover_after_restart(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "operator-live-shell.sqlite3"
    repository = _StaticLiveRepository()
    ops = _ops_headers("tenant-shell-a")
    franchisee = _franchisee_headers("tenant-shell-a")
    assignment_body = {
        "assigneeId": "operator-cs-lead",
        "assigneeName": "張珮珊",
        "slaDueAt": "2030-01-01T00:00:00+00:00",
    }

    first_app, first_bundle = _live_app(
        database_path,
        live_repository=repository,
    )
    try:
        with TestClient(first_app) as client:
            assigned = client.post(
                f"{BASE}/shell/tasks/LIVE-STORE-TASK-1/assignment",
                headers={
                    **ops,
                    "idempotency-key": "live-shell-assignment-1",
                },
                json=assignment_body,
            )
            inbox = client.get(f"{BASE}/shell/notifications", headers=ops).json()
            acknowledged = client.post(
                (
                    f"{BASE}/shell/notifications/"
                    f"{inbox['items'][0]['notificationId']}/acknowledgement"
                ),
                headers={**ops, "idempotency-key": "live-shell-notification-1"},
            )
            preferences = client.put(
                f"{BASE}/shell/notifications/preferences",
                headers={**ops, "idempotency-key": "live-shell-preferences-1"},
                json={
                    "channels": {"inApp": True, "email": False},
                    "severityFloor": "warning",
                    "digest": "daily",
                },
            )
            settings = client.put(
                f"{BASE}/shell/settings",
                headers={**ops, "idempotency-key": "live-shell-settings-1"},
                json={"values": {"density": "compact"}},
            )
            grant = client.put(
                f"{BASE}/shell/admin/roles/expansion-manager/workspaces",
                headers={**ops, "idempotency-key": "live-shell-grant-1"},
                json={"allowedWorkspaces": ["today"]},
            )
            franchisee_view = client.get(
                f"{BASE}/shell/franchisee",
                headers=franchisee,
            ).json()
            franchisee_ack = client.post(
                f"{BASE}/shell/franchisee/acknowledgement",
                headers={
                    **franchisee,
                    "idempotency-key": "live-shell-franchisee-ack-1",
                },
                json={
                    "notificationId": franchisee_view["notifications"][0][
                        "notificationId"
                    ]
                },
            )
            franchisee_report = client.post(
                f"{BASE}/shell/franchisee/reports",
                headers={
                    **franchisee,
                    "idempotency-key": "live-shell-franchisee-report-1",
                },
                json={"category": "equipment", "message": "冷藏櫃溫度異常"},
            )

        assert [
            response.status_code
            for response in (
                assigned,
                acknowledged,
                preferences,
                settings,
                grant,
                franchisee_ack,
                franchisee_report,
            )
        ] == [200] * 7
        assignment_receipt = assigned.json()
        grant_audit_id = grant.json()["auditEvent"]["auditEventId"]
    finally:
        first_bundle.engine.close()

    reopened_app, reopened_bundle = _live_app(
        database_path,
        live_repository=repository,
    )
    try:
        with TestClient(reopened_app) as client:
            replay = client.post(
                f"{BASE}/shell/tasks/LIVE-STORE-TASK-1/assignment",
                headers={
                    **ops,
                    "idempotency-key": "live-shell-assignment-1",
                },
                json=assignment_body,
            )
            task = client.get(
                f"{BASE}/shell/tasks",
                headers=ops,
                params={"taskId": "LIVE-STORE-TASK-1"},
            ).json()["items"][0]
            inbox = client.get(f"{BASE}/shell/notifications", headers=ops).json()
            preferences_after = client.get(
                f"{BASE}/shell/notifications/preferences",
                headers=ops,
            ).json()
            settings_after = client.get(
                f"{BASE}/shell/settings",
                headers=ops,
            ).json()
            admin_after = client.get(
                f"{BASE}/shell/admin",
                headers=ops,
            ).json()
            franchisee_after = client.get(
                f"{BASE}/shell/franchisee",
                headers=franchisee,
            ).json()

            other_tenant_task = client.get(
                f"{BASE}/shell/tasks",
                headers=_ops_headers("tenant-shell-b"),
                params={"taskId": "LIVE-STORE-TASK-1"},
            ).json()["items"][0]
            other_tenant_settings = client.get(
                f"{BASE}/shell/settings",
                headers=_ops_headers("tenant-shell-b"),
            ).json()

        assert replay.status_code == 200
        assert replay.json()["idempotentReplay"] is True
        assert replay.json()["auditEvent"] == assignment_receipt["auditEvent"]
        assert task["assigneeName"] == "張珮珊"
        assert task["slaState"] == "on-track"
        assert inbox["items"][0]["acknowledged"] is True
        assert preferences_after["preferences"]["severityFloor"] == "warning"
        assert settings_after["values"]["density"] == "compact"
        assert grant_audit_id in {
            event["auditEventId"] for event in admin_after["auditFeed"]
        }
        assert franchisee_after["notifications"][0]["acknowledged"] is True
        assert [report["message"] for report in franchisee_after["reports"]] == [
            "冷藏櫃溫度異常"
        ]
        assert other_tenant_task["assigneeId"] is None
        assert other_tenant_settings["isDefault"] is True
    finally:
        reopened_bundle.engine.close()


def test_live_franchisee_routes_enforce_verified_store_scope_and_audit_denials(
    tmp_path: Path,
) -> None:
    app, bundle = _live_app(
        tmp_path / "operator-live-franchisee-scope.sqlite3",
        live_repository=_StaticLiveRepository(),
    )
    headers = {
        **_franchisee_headers("tenant-franchisee-scope"),
        "x-correlation-id": "corr-franchisee-store-scope",
    }
    try:
        with TestClient(app) as client:
            default_view = client.get(
                f"{BASE}/shell/franchisee",
                headers=headers,
            )
            denied_view = client.get(
                f"{BASE}/shell/franchisee",
                headers=headers,
                params={"storeId": "STORE-OTHER"},
            )
            denied_ack = client.post(
                f"{BASE}/shell/franchisee/acknowledgement",
                headers={**headers, "idempotency-key": "cross-store-ack"},
                json={
                    "notificationId": "LIVE-STORE-NOTIFICATION-1",
                    "storeId": "STORE-OTHER",
                },
            )
            denied_report = client.post(
                f"{BASE}/shell/franchisee/reports",
                headers={**headers, "idempotency-key": "cross-store-report"},
                json={
                    "category": "equipment",
                    "message": "must not persist",
                    "storeId": "STORE-OTHER",
                },
            )
            after = client.get(
                f"{BASE}/shell/franchisee",
                headers=headers,
            )
            missing_scope = client.get(
                f"{BASE}/shell/franchisee",
                headers={
                    **_franchisee_headers(
                        "tenant-franchisee-scope",
                        store_ids="",
                    ),
                    "x-correlation-id": "corr-franchisee-missing-store-scope",
                },
            )

        assert default_view.status_code == 200
        assert default_view.json()["store"]["id"] == "STORE-001"
        assert default_view.json()["meta"]["scope"]["storeId"] == "STORE-001"
        assert [
            denied_view.status_code,
            denied_ack.status_code,
            denied_report.status_code,
        ] == [403, 403, 403]
        assert after.json()["reports"] == []
        assert missing_scope.status_code == 403

        denials = [
            event
            for event in bundle.audit_log.list_events(
                correlation_id="corr-franchisee-store-scope"
            )
            if event.outcome == "deny"
        ]
        assert len(denials) == 3
        assert {event.action for event in denials} == {"view", "create"}
        assert {event.resource for event in denials} == {
            "franchisee_portal/STORE-OTHER"
        }
        assert {event.metadata["policy_id"] for event in denials} == {"scope.store"}

        missing_scope_events = bundle.audit_log.list_events(
            correlation_id="corr-franchisee-missing-store-scope"
        )
        # Two audit events: the type-level RBAC guard (require_permission)
        # emits an allow before the object-level store scope check
        # (authorize_franchisee_store) emits a deny.
        assert len(missing_scope_events) == 2
        missing_scope_allows = [
            e for e in missing_scope_events if e.outcome == "allow"
        ]
        missing_scope_denials = [
            e for e in missing_scope_events if e.outcome == "deny"
        ]
        assert len(missing_scope_allows) == 1
        assert len(missing_scope_denials) == 1
        assert missing_scope_denials[0].metadata["policy_id"] == (
            "franchisee_isolation"
        )
    finally:
        bundle.engine.close()


def test_live_franchisee_selected_store_narrows_multi_store_repository_scope(
    tmp_path: Path,
) -> None:
    live_repository = _ScopeCapturingLiveRepository()
    app, bundle = _live_app(
        tmp_path / "operator-live-franchisee-selection.sqlite3",
        live_repository=live_repository,
    )
    try:
        with TestClient(app) as client:
            response = client.get(
                f"{BASE}/shell/franchisee",
                headers=_franchisee_headers(
                    "tenant-franchisee-selection",
                    store_ids="STORE-001,STORE-002",
                ),
                params={"storeId": "STORE-001"},
            )
            missing_support_selection = client.get(
                f"{BASE}/shell/franchisee",
                headers=_ops_headers("tenant-franchisee-selection"),
            )

        assert response.status_code == 200
        assert response.json()["meta"]["scope"]["storeId"] == "STORE-001"
        assert missing_support_selection.status_code == 422
        assert "__missing_store_scope__" not in missing_support_selection.text
        assert live_repository.load_scopes
        assert {
            tuple(scope["store_ids"]) for scope in live_repository.load_scopes
        } == {("STORE-001",)}
    finally:
        bundle.engine.close()


def test_durable_listings_seed_canonical_state_only_behind_test_reset_gate(
    tmp_path: Path,
) -> None:
    # ODP-P10-DEV-LANDING-FIX-001: the durable listing aggregate serves the
    # canonical Package 10 fixture state only when the explicit test-reset gate
    # (ODP_E2E_MODE -> allow_test_reset) is on. Production keeps seed_fixtures
    # off, which the empty-state test above already pins.
    app, bundle = _live_app(
        tmp_path / "operator-live-e2e-seed.sqlite3",
        allow_test_reset=True,
    )
    try:
        with TestClient(app) as client:
            headers = _headers("tenant-e2e-seeded")
            snapshot = client.get(f"{BASE}/network-listings", headers=headers)
            assert snapshot.status_code == 200
            listing_ids = {
                listing["id"] for listing in snapshot.json()["listings"]
            }
            assert {"L-2024", "L-2025", "L-2029", "L-2030"} <= listing_ids
            assert next(
                listing for listing in snapshot.json()["listings"] if listing["id"] == "L-2024"
            )["hardRuleFailures"] == []
            # The next request reconstructs the aggregate from durable rows;
            # the seed's recorded pass must survive that round trip.
            restored = client.get(f"{BASE}/network-listings", headers=headers)
            assert restored.status_code == 200
            assert next(
                listing for listing in restored.json()["listings"] if listing["id"] == "L-2024"
            )["hardRuleFailures"] == []

            converted = client.post(
                f"{BASE}/network-listings/listings/L-2024/convert",
                headers=_headers(
                    "tenant-e2e-seeded",
                    idempotency_key="e2e-seed-convert-1",
                ),
                json={"actorRoleId": "expansionManager"},
            )
            assert converted.status_code == 200, converted.text

            # The conversion is durable: a fresh request rebuilds the service
            # from persisted state and still sees candidate linkage.
            after = client.get(
                f"{BASE}/network-listings", headers=headers
            ).json()
            l2024 = next(
                listing
                for listing in after["listings"]
                if listing["id"] == "L-2024"
            )
            assert l2024["status"] == "candidate"
            assert l2024["candidateId"] == "CS-1001"
            assert l2024["hardRuleFailures"] == []

            # Reset stays available behind the gate and restores the canonical
            # seed, discarding the conversion.
            reset = client.post(
                f"{BASE}/network-listings/reset", headers=headers
            )
            assert reset.status_code == 200
            reseeded = client.get(
                f"{BASE}/network-listings", headers=headers
            ).json()
            l2024_reset = next(
                listing
                for listing in reseeded["listings"]
                if listing["id"] == "L-2024"
            )
            assert l2024_reset.get("candidateId") in (None, "")
            assert l2024_reset["hardRuleFailures"] == []
            converted_after_reset = client.post(
                f"{BASE}/network-listings/listings/L-2024/convert",
                headers=_headers("tenant-e2e-seeded", idempotency_key="e2e-seed-convert-2"),
                json={"actorRoleId": "expansionManager"},
            )
            assert converted_after_reset.status_code == 200, converted_after_reset.text
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("verdict", [None, ["floor_not_ground_level"]], ids=["unknown", "failed"])
def test_durable_seed_retains_unapproved_verdict_across_requests_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: list[str] | None,
) -> None:
    from modules.opsboard.application import network_listings

    original_seed = network_listings._seed_state

    def explicit_seed(**kwargs: Any) -> dict[str, Any]:
        state = original_seed(**kwargs)
        next(row for row in state["listings"] if row["id"] == "L-2024")["hardRuleFailures"] = verdict
        return state

    monkeypatch.setattr(network_listings, "_seed_state", explicit_seed)
    app, bundle = _live_app(tmp_path / "operator-seed-verdict.sqlite3", allow_test_reset=True)
    try:
        with TestClient(app) as client:
            headers = _headers("tenant-seed-verdict")
            for phase in ("initial", "reset"):
                if phase == "reset":
                    reset = client.post(f"{BASE}/network-listings/reset", headers=headers)
                    assert reset.status_code == 200
                # Both initial seed and reconstructed service must expose the
                # actual null/failure verdict, never an invented pass.
                for _ in range(2):
                    snapshot = client.get(f"{BASE}/network-listings", headers=headers)
                    assert snapshot.status_code == 200
                    listing = next(
                        row for row in snapshot.json()["listings"] if row["id"] == "L-2024"
                    )
                    assert listing["hardRuleFailures"] == verdict
                converted = client.post(
                    f"{BASE}/network-listings/listings/L-2024/convert",
                    headers=_headers("tenant-seed-verdict", idempotency_key=f"seed-verdict-{phase}"),
                    json={"actorRoleId": "expansionManager"},
                )
                assert converted.status_code == 422, converted.text
                expected = "HARD_RULE_EVIDENCE_REQUIRED" if verdict is None else "hard-rule failures"
                assert expected in converted.json()["detail"]
                after = client.get(f"{BASE}/network-listings", headers=headers)
                assert after.status_code == 200
                assert after.json()["candidates"] == []
    finally:
        bundle.engine.close()


def test_local_durable_operator_writes_use_the_fixed_verified_tenant_partition(
    tmp_path: Path,
) -> None:
    bundle = _durable_bundle(tmp_path / "operator-local-e2e-scope.sqlite3")
    document_store = SqliteDocumentStore(bundle.engine)

    def listing_for_tenant(tenant_id: str) -> DurableListingRepository:
        return DurableListingRepository(TenantScopedDocumentStore(document_store, tenant_id))

    app = FastAPI()
    app.include_router(
        create_operator_router(
            audit_log=bundle.audit_log,
            document_store=document_store,
            listing_repository=bundle.listing_repository,
            listing_repository_for_tenant=listing_for_tenant,
            allow_test_reset=True,
        ),
        prefix="/api/v1",
    )
    try:
        with TestClient(app) as client:
            reset = client.post(
                f"{BASE}/network-listings/reset",
                headers=_headers("tenant-a"),
            )

        assert reset.status_code == 200
        scoped_ids = {
            listing.listing_id
            for listing in listing_for_tenant("tenant-a").list_listings()
        }
        assert {"L-2024", "L-2025", "L-2029", "L-2030"} <= scoped_ids
        assert bundle.listing_repository.list_listings() == []
    finally:
        bundle.engine.close()


def test_live_router_rejects_every_network_reset(tmp_path: Path) -> None:
    app, bundle = _live_app(tmp_path / "operator-live-reset-denied.sqlite3")
    try:
        with TestClient(app) as client:
            headers = _headers("tenant-live-reset")
            responses = [
                client.post(f"{BASE}/network-listings/reset", headers=headers),
                client.post(f"{BASE}/network-scoring/reset", headers=headers),
                client.post(f"{BASE}/network-reviews/reset", headers=headers),
                client.post(f"{BASE}/network-rebalance/reset", headers=headers),
            ]

        assert [response.status_code for response in responses] == [403] * 4
        assert {response.json()["detail"]["code"] for response in responses} == {
            "PRODUCTION_RESET_DENIED"
        }
    finally:
        bundle.engine.close()


@pytest.mark.parametrize(("path", "operation"), [
    ("today", "operator.envelope"),
    ("shell/home", "operator.shell.get_home"),
])
def test_live_operator_repository_failure_returns_503_instead_of_empty_200(
    tmp_path: Path, path: str, operation: str,
) -> None:
    class BrokenLiveRepository:
        @property
        def data_origin(self) -> dict[str, Any]:
            return {
                "kind": "live",
                "sourceId": "broken-live-repository",
                "persistenceMode": "postgresql",
            }

        def load_state(self, **_kwargs: Any) -> dict[str, Any]:
            raise OperatorLiveRepositoryError(
                "database unavailable: password=synthetic-db-only; synthetic-unclassified-503-value-9012"
            )

    app, bundle = _live_app(
        tmp_path / "public-error.sqlite3", live_repository=BrokenLiveRepository(),
    )
    # Exercise the mounted live router with the same additive error handlers
    # create_app installs; this is not a production IAM/provider qualification.
    install_error_handlers(app)
    try:
        with TestClient(app) as client:
            response = client.get(f"{BASE}/{path}", headers=_headers("tenant-live-failure"))
    finally:
        bundle.engine.close()

    assert response.status_code == 503
    assert "synthetic-db-only" not in response.text
    assert "synthetic-unclassified-503-value-9012" not in response.text
    body = response.json()
    assert body["detail"] == {
        "code": "OPERATOR_LIVE_DATA_UNAVAILABLE",
        "operation": operation,
        "message": "Operator data is temporarily unavailable. Please try again later.",
    }
    assert body["error"]["message"] == body["detail"]["message"]
    assert body["error"]["details"] == [body["detail"]]
    assert body["error"]["correlation_id"] == "corr-tenant-live-failure"


def test_live_operator_without_repository_returns_503_not_fixture() -> None:
    app = FastAPI()
    app.include_router(
        create_operator_router(
            require_live_data=True,
            persistence_mode="postgresql",
            provider_mode="live",
        ),
        prefix="/api/v1",
    )

    with TestClient(app) as client:
        response = client.get(
            f"{BASE}/shell/home",
            headers=_headers("tenant-live-unwired"),
        )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "OPERATOR_LIVE_DATA_UNAVAILABLE"
    assert "r4-seed" not in response.text


def test_store_ops_production_empty_postgres_state_returns_503_without_seeding() -> None:
    class PostgresEngineStub:
        dialect = "postgresql"

    class EmptyPostgresDocumentStore:
        engine = PostgresEngineStub()

        def __init__(self) -> None:
            self.put_calls: list[tuple[Any, ...]] = []

        def get(self, *_args: Any) -> None:
            return None

        def put(self, *args: Any, **_kwargs: Any) -> None:
            self.put_calls.append(args)

    store = EmptyPostgresDocumentStore()
    app = FastAPI()

    @app.middleware("http")
    async def correlation_id(request: Request, call_next: Any) -> Any:
        request.state.correlation_id = "corr-store-ops-production"
        return await call_next(request)

    app.include_router(
        create_operator_store_ops_router(
            repository=DurableStoreOpsRepository(store),
            require_live_data=True,
        ),
        prefix="/api/v1",
    )

    with TestClient(app) as client:
        response = client.get(
            f"{BASE}/store-ops/summary",
            headers=_headers("tenant-store-ops"),
        )

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "STORE_OPS_LIVE_DATA_UNAVAILABLE",
        "operation": "store_ops.summary",
        "message": "Store Ops scoped PostgreSQL repositories are not configured",
    }
    assert store.put_calls == []
    assert "ST-008" not in response.text


def test_store_ops_production_rejects_in_memory_fixture_repository() -> None:
    app = FastAPI()

    @app.middleware("http")
    async def correlation_id(request: Request, call_next: Any) -> Any:
        request.state.correlation_id = "corr-store-ops-memory"
        return await call_next(request)

    app.include_router(
        create_operator_store_ops_router(
            repository=InMemoryStoreOpsRepository(),
            require_live_data=True,
        ),
        prefix="/api/v1",
    )

    with TestClient(app) as client:
        response = client.get(
            f"{BASE}/store-ops/issues",
            headers=_headers("tenant-store-ops"),
        )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "STORE_OPS_LIVE_DATA_UNAVAILABLE"
    assert "ISS-1021" not in response.text


def test_store_ops_production_rejects_fixture_already_persisted_in_postgres() -> None:
    class PostgresEngineStub:
        dialect = "postgresql"

    fixture_state = InMemoryStoreOpsRepository().get_state()

    class FixturePostgresDocumentStore:
        engine = PostgresEngineStub()

        def get(self, *_args: Any) -> dict[str, Any]:
            return fixture_state

        def put(self, *_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("production fixture state must never be rewritten")

    app = FastAPI()

    @app.middleware("http")
    async def correlation_id(request: Request, call_next: Any) -> Any:
        request.state.correlation_id = "corr-store-ops-persisted-fixture"
        return await call_next(request)

    app.include_router(
        create_operator_store_ops_router(
            repository=DurableStoreOpsRepository(FixturePostgresDocumentStore()),
            require_live_data=True,
        ),
        prefix="/api/v1",
    )

    with TestClient(app) as client:
        response = client.get(
            f"{BASE}/store-ops/summary",
            headers=_headers("tenant-store-ops"),
        )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "STORE_OPS_LIVE_DATA_UNAVAILABLE"
    assert response.json()["detail"]["message"] == (
        "Store Ops scoped PostgreSQL repositories are not configured"
    )
    assert "ST-008" not in response.text


def test_live_router_without_document_store_mounts_routes_and_returns_503(
    tmp_path: Path,
) -> None:
    bundle = _durable_bundle(tmp_path / "operator-live-unavailable.sqlite3")
    app = FastAPI()
    app.include_router(
        create_operator_router(
            audit_log=bundle.audit_log,
            live_repository=OperatorLiveRepository(bundle),
            require_live_data=True,
            persistence_mode="postgresql",
            provider_mode="live",
        ),
        prefix="/api/v1",
    )
    try:
        assert f"{BASE}/network-scoring" in app.openapi()["paths"]
        with TestClient(app) as client:
            response = client.get(
                f"{BASE}/network-scoring",
                headers=_headers("tenant-unavailable"),
            )
            shell_response = client.get(
                f"{BASE}/shell/settings",
                headers=_ops_headers("tenant-unavailable"),
            )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == ("OPERATOR_DOMAIN_PERSISTENCE_UNAVAILABLE")
        assert shell_response.status_code == 503
        assert shell_response.json()["detail"] == {
            "code": "OPERATOR_SHELL_CONTRACT_UNAVAILABLE",
            "operation": "operator.shell.persistence",
            "dependency": "operator_shell_document_store",
            "state": "unavailable",
            "reasonCode": "TENANT_BOUND_DURABLE_SHELL_NOT_WIRED",
            "message": (
                "operator_shell_document_store has no tenant-bound durable "
                "production repository wiring"
            ),
        }
    finally:
        bundle.engine.close()


@pytest.mark.requires_live_env
def test_live_retained_intake_and_idempotency_survive_restart(
    bridge_database, monkeypatch,
) -> None:
    tenant_id = TENANT
    headers = {**_headers(tenant_id, idempotency_key="idem-live-a-1"),
               "x-subject-id": MANAGER, "x-correlation-id": str(uuid4())}
    payload = {
        "url": "https://example.com/property/live-a-1",
        "heatZoneId": None,
    }

    first_app, first_bundle = _postgres_live_app(bridge_database, monkeypatch)
    try:
        retained = _seed_historical_submission(
            first_bundle, payload["url"], key="idem-live-a-1", tenant=tenant_id, actor=MANAGER,
        )
        with TestClient(first_app) as client:
            first = client.post(
                f"{BASE}/network-listings/intake/submit",
                headers=headers,
                json=payload,
            )
            assert first.status_code == 200, first.text
            intake_id = first.json()["id"]
            assert intake_id == retained["id"]
    finally:
        first_bundle.engine.close()

    reopened_app, reopened_bundle = _postgres_live_app(bridge_database, monkeypatch)
    try:
        with TestClient(reopened_app) as client:
            detail = client.get(
                f"{BASE}/network-listings/intake/{intake_id}",
                headers=headers,
            )
            replay = client.post(
                f"{BASE}/network-listings/intake/submit",
                headers=headers,
                json=payload,
            )

        assert detail.status_code == 200, detail.text
        assert detail.json()["id"] == intake_id
        assert detail.json()["originalUrl"] == payload["url"]
        assert replay.status_code == 200, replay.text
        assert replay.json()["id"] == intake_id
    finally:
        reopened_bundle.engine.close()


@pytest.mark.requires_live_env
def test_live_domain_state_and_idempotency_are_tenant_isolated(
    bridge_database, monkeypatch,
) -> None:
    tenant_a_id = TENANT
    tenant_b_id, actor_b = _second_workflow_tenant(bridge_database)
    headers_a = {**_headers(tenant_a_id, idempotency_key="shared-key"),
                 "x-subject-id": MANAGER, "x-correlation-id": str(uuid4())}
    headers_b = {**_headers(tenant_b_id, idempotency_key="shared-key"),
                 "x-subject-id": actor_b, "x-correlation-id": str(uuid4())}
    app, bundle = _postgres_live_app(bridge_database, monkeypatch)
    try:
        retained_a = _seed_historical_submission(
            bundle, "https://example.com/property/tenant-a", key="shared-key",
            tenant=tenant_a_id, actor=MANAGER,
        )
        with TestClient(app) as client:
            tenant_a = client.post(
                f"{BASE}/network-listings/intake/submit",
                headers=headers_a,
                json={"url": "https://example.com/property/tenant-a"},
            )
            tenant_b_list = client.get(
                f"{BASE}/network-listings/intake",
                headers=headers_b,
            )
            retained_b = _seed_historical_submission(
                bundle, "https://example.com/property/tenant-b", key="shared-key",
                tenant=tenant_b_id, actor=actor_b,
            )
            tenant_b = client.post(
                f"{BASE}/network-listings/intake/submit",
                headers=headers_b,
                json={"url": "https://example.com/property/tenant-b"},
            )
            tenant_a_list = client.get(
                f"{BASE}/network-listings/intake",
                headers=headers_a,
            )

        assert tenant_a.status_code == 200, tenant_a.text
        assert tenant_b.status_code == 200, tenant_b.text
        assert tenant_a.json()["id"] == retained_a["id"]
        assert tenant_b.json()["id"] == retained_b["id"]
        assert tenant_a.json()["id"] != tenant_b.json()["id"]
        assert tenant_b_list.status_code == 200, tenant_b_list.text
        assert tenant_b_list.json()["items"] == []
        assert {item["id"] for item in tenant_a_list.json()["items"]} == {tenant_a.json()["id"]}
        assert "tenant-b" not in str(tenant_a_list.json())
    finally:
        bundle.engine.close()

    reopened_app, reopened_bundle = _postgres_live_app(bridge_database, monkeypatch)
    try:
        with TestClient(reopened_app) as client:
            for headers, retained in ((headers_a, retained_a), (headers_b, retained_b)):
                detail = client.get(
                    f"{BASE}/network-listings/intake/{retained['id']}", headers=headers,
                )
                assert detail.status_code == 200, detail.text
                assert detail.json()["submittedBy"] == headers["x-subject-id"]
                replay = client.post(
                    f"{BASE}/network-listings/intake/submit", headers=headers,
                    json={"url": retained["originalUrl"]},
                )
                assert replay.status_code == 200, replay.text
                # Only a read says whether the case can be retried; these have no durable job.
                assert detail.json()["retryAvailable"] is False and "retryAvailable" not in replay.json()
                assert {**replay.json(), "retryAvailable": False} == detail.json()
                other = headers_b if headers is headers_a else headers_a
                denied = client.get(
                    f"{BASE}/network-listings/intake/{retained['id']}", headers=other,
                )
                assert denied.status_code == 404, denied.text
    finally:
        reopened_bundle.engine.close()


def test_live_governance_export_refuses_metadata_only_success_after_restart(tmp_path: Path) -> None:
    database_path = tmp_path / "operator-governance-unavailable.sqlite3"
    headers = _headers("tenant-governance", idempotency_key="idem-unadmitted-export")
    # Reach the canonical export admission gate with the actual audit grant.
    headers["x-roles"] += ",auditor"
    payload = {"dateFrom": "2026-07-01", "dateTo": "2026-07-24", "modules": ["Network"], "contents": ["Audit Trail"], "format": "PDF"}
    for _attempt in range(2):
        app, bundle = _live_app(database_path)
        try:
            with TestClient(app) as client:
                before = client.get(f"{BASE}/governance/snapshot", headers=headers).json()
                response = client.post(f"{BASE}/governance/evidence-package", headers=headers, json=payload)
                assert response.status_code == 503 and "CANONICAL_EVIDENCE_EXPORT_REQUIRED" in response.text
                after = client.get(f"{BASE}/governance/snapshot", headers=headers).json()
                assert after["evidencePackages"] == before["evidencePackages"] == []
                assert after["auditRows"] == before["auditRows"]
                assert "package" not in response.json()
        finally:
            bundle.engine.close()


@pytest.mark.parametrize(("header", "axis", "allowed"), [
    ("x-heat-zone-ids", "heatZoneId", "ZONE-A"),
    ("x-brand-ids", "brandId", "BRAND-A"),
    ("x-region-ids", "regionId", "NORTH"),
    ("x-store-ids", "storeId", "STORE-A"),
])
@pytest.mark.requires_live_env
def test_live_network_viewer_scope_is_projected_after_tenant_resolution(bridge_database, monkeypatch, header, axis, allowed):
    from modules.listing.domain.models import CandidateSiteDraft, ListingDedupKey
    from shared.domain.models import AddressLocation, CandidateSite, Listing
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )

    app, bundle = _postgres_live_app(bridge_database, monkeypatch)
    store = bundle.assisted_intake_store._store
    state_repository = DurableOperatorDomainStateRepository(store, "network-listings")
    state = {
        "heatZones": [{"id": "ZONE-A", "label": "A"}, {"id": "ZONE-B", "label": "B"}],
        "listings": [
            {"id": "LISTING-A", "tenantId": TENANT, "heatZoneId": "ZONE-A", axis: allowed},
            {"id": "LISTING-B", "tenantId": TENANT, "heatZoneId": "ZONE-B", axis: "excluded"},
        ],
        "candidates": [
            {"id": "CANDIDATE-A", "listingId": "LISTING-A"},
            {"id": "CANDIDATE-B", "listingId": "LISTING-B", "tenantId": TENANT},
        ],
        "siteReviews": [{"id": "REVIEW-A", "candidateId": "CANDIDATE-A"},
                        {"id": "REVIEW-B", "candidateId": "CANDIDATE-B"}],
        "assistedIntakes": [], "listingSources": [], "auditEvents": [],
    }
    # A domain snapshot cannot supply resources missing from their durable
    # owner. Seed the exact controlled rows and links this projection reads.
    resources = bundle.listing_repository_for_tenant(TENANT)
    metadata = DurableAssistedIntakeRepository(TenantScopedDocumentStore(store, TENANT))
    persisted = {}
    for row in state["listings"]:
        address = AddressLocation(address_id=f"address-{row['id']}", raw_address="Synthetic scope record")
        listing = Listing(listing_id=row["id"], tenant_id=TENANT, address_id=address.address_id,
                          source_id="synthetic-scope", source_listing_id=row["id"])
        resources.save_listing(listing, address, ListingDedupKey(
            source_id=listing.source_id, source_listing_id=listing.source_listing_id,
            normalized_address=f"Synthetic scope record {row['id']}",
            rent_amount=listing.rent_amount, area_ping=listing.area_ping,
        ))
        metadata.save_listing_metadata(row["id"], row)
        persisted[row["id"]] = (listing, address, row["heatZoneId"])
    for row in state["candidates"]:
        listing, address, zone = persisted[row["listingId"]]
        resources.save_candidate(CandidateSiteDraft(
            listing=listing, address=address, heat_zone_id=zone,
            candidate_site=CandidateSite(candidate_site_id=row["id"], listing_id=row["listingId"],
                                         address_id=address.address_id),
        ))
    state_repository.save(TENANT, state)
    headers = {"x-subject-id": MANAGER, "x-roles": "platform_admin,operator_viewer",
               "x-operator-role": "pm-audit", "x-tenant-id": TENANT, header: allowed}
    try:
        with TestClient(app) as client:
            response = client.get(f"{BASE}/network-listings", headers=headers)
            assert response.status_code == 200, response.text
            snap = response.json()
            assert [row["id"] for row in snap["listings"]] == ["LISTING-A"]
            assert [row["id"] for row in snap["candidates"]] == ["CANDIDATE-A"]
            assert [row["id"] for row in snap["siteReviews"]] == ["REVIEW-A"]
            assert snap["counts"]["listings"] == 1
            assert "LISTING-B" not in response.text and "CANDIDATE-B" not in response.text
            foreign = client.get(f"{BASE}/network-listings", headers={**headers, "x-tenant-id": "00000000-0000-0000-0000-000000000002"})
            assert foreign.status_code == 200 and foreign.json()["listings"] == []
    finally:
        bundle.engine.close()


def test_tenant_scoped_document_store_never_queries_unpartitioned_collections() -> None:
    called_collections: list[str] = []

    class SpyStore:
        def get(self, collection: str, doc_id: str) -> Any | None:
            called_collections.append(collection)
            return None

        def list_all(self, collection: str) -> list[Any]:
            called_collections.append(collection)
            return []

        def list_by_group(self, collection: str, group_key: str) -> list[Any]:
            called_collections.append(collection)
            return []

        def latest_in_group(self, collection: str, group_key: str) -> Any | None:
            called_collections.append(collection)
            return None

    spy = SpyStore()
    scoped = TenantScopedDocumentStore(spy, "tenant-spy-probe")
    base_coll = "listing.listings"

    scoped.get(base_coll, "doc-1")
    scoped.list_all(base_coll)
    scoped.list_by_group(base_coll, "group-1")
    scoped.latest_in_group(base_coll, "group-1")

    assert called_collections
    for coll in called_collections:
        assert coll.startswith(f"{base_coll}.tenant.")
        assert coll != base_coll


@pytest.mark.requires_live_env
def test_batch_worker_result_is_readable_by_live_operator_after_restart(bridge_database, monkeypatch) -> None:
    """A worker receipt must identify a row the live tenant route can read."""
    from apps.worker.oday_worker.handlers import BATCH_LISTING_INTAKE_JOB_TYPE
    from apps.worker.oday_worker.main import ODayWorker
    from shared.jobs.queue import JobRequest, JobStatus

    tenant = TENANT
    app, bundle = _postgres_live_app(bridge_database, monkeypatch)
    try:
        job, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant,
                    "items": [{"item_id": "one", "address_raw": "Synthetic address"}],
                },
            ),
            correlation_id="synthetic-batch-readback",
        )
        assert ODayWorker(persistence=bundle).run_once()
        completed = bundle.job_queue.get(job.job_id)
        assert completed.status == JobStatus.SUCCEEDED
        intake_id = completed.payload["receipt"]["items"][0]["result_ref"]
        with TestClient(app) as client:
            response = client.get(f"{BASE}/network-listings/intake/{intake_id}", headers=_headers(tenant))
            assert response.status_code == 200, response.text
            assert response.json()["id"] == intake_id
    finally:
        bundle.engine.close()

    restarted_app, restarted = _postgres_live_app(bridge_database, monkeypatch)
    try:
        with TestClient(restarted_app) as client:
            same = client.get(f"{BASE}/network-listings/intake/{intake_id}", headers=_headers(tenant))
            assert same.status_code == 200, same.text
            assert same.json()["tenantId"] == tenant
            assert same.json()["parsedFields"]["address"]["normalizedValue"] == "Synthetic address"
            foreign = client.get(f"{BASE}/network-listings/intake/{intake_id}", headers=_headers("00000000-0000-0000-0000-000000000002"))
            assert foreign.status_code == 404
    finally:
        restarted.engine.close()


def test_tenant_atomic_intake_insert_preserves_first_record_and_separates_tenants(tmp_path: Path) -> None:
    path = tmp_path / "tenant-atomic-intake.sqlite3"
    bundle = _durable_bundle(path)
    try:
        first = {"id": "same-id", "tenantId": "tenant-a", "version": 7}
        repo_a = bundle.operator_intake_repository_for_tenant("tenant-a")
        assert repo_a.create_intake_if_absent(first) == (first, True)
        replacement = {**first, "version": 1}
        assert repo_a.create_intake_if_absent(replacement) == (first, False)
        foreign = {**replacement, "tenantId": "tenant-b"}
        repo_b = bundle.operator_intake_repository_for_tenant("tenant-b")
        assert repo_b.get_intake("same-id") is None
        assert repo_b.create_intake_if_absent(foreign) == (foreign, True)
        # No unpartitioned document is created by either atomic write.
        assert bundle.operator_intake_repository.get_intake("same-id") is None
    finally:
        bundle.engine.close()
    reopened = _durable_bundle(path)
    try:
        assert reopened.operator_intake_repository_for_tenant("tenant-a").get_intake("same-id") == first
        assert reopened.operator_intake_repository_for_tenant("tenant-b").get_intake("same-id") == foreign
    finally:
        reopened.engine.close()


@pytest.mark.parametrize("dependency", ["operator_intake_repository", "listing_repository"])
def test_durable_batch_missing_scoped_repository_fails_before_writes(tmp_path: Path, dependency: str) -> None:
    from dataclasses import replace

    from apps.worker.oday_worker.handlers import build_batch_listing_intake_service
    from shared.infrastructure.persistence.feature_flags import (
        COLLECTION as FLAGS_COLLECTION,
    )
    from shared.infrastructure.persistence.feature_flags import (
        DOCUMENT as FLAGS_DOCUMENT,
    )
    from shared.infrastructure.persistence.feature_flags import DurableFeatureFlagRegistry

    bundle = _durable_bundle(tmp_path / "missing-batch-dependency.sqlite3")
    try:
        # Factory bootstraps the original platform-global disabled policy before
        # this command. It is not an intake/listing write or a human approval.
        assert isinstance(bundle.feature_flag_registry, DurableFeatureFlagRegistry)
        assert bundle.feature_flag_registry.engine is bundle.engine
        flags = bundle.feature_flag_registry.all()
        assert {flag.key for flag in flags} == {
            "high_risk.priceops.execute", "high_risk.sitescore.approve",
            "high_risk.adlift.approve", "high_risk.netplan.approve", "high_risk.model.publish",
        }
        assert all(not flag.enabled and not flag.approved_by for flag in flags)
        before_documents = [dict(row) for row in bundle.engine.query(
            "SELECT * FROM durable_documents ORDER BY collection, doc_id")]
        assert [(row["collection"], row["doc_id"]) for row in before_documents] == [
            (FLAGS_COLLECTION, FLAGS_DOCUMENT)]
        before_jobs = [dict(row) for row in bundle.engine.query(
            "SELECT * FROM durable_jobs ORDER BY job_id")]
        before_audit = [dict(row) for row in bundle.engine.query(
            "SELECT * FROM durable_audit_events ORDER BY seq")]
        incomplete = replace(bundle, **{dependency: None})
        with pytest.raises(RuntimeError, match="tenant-aware batch"):
            build_batch_listing_intake_service("verified-tenant", incomplete)
        assert bundle.engine.query_one(
            "SELECT count(*) AS total FROM durable_documents "
            "WHERE NOT (collection = ? AND doc_id = ?)",
            (FLAGS_COLLECTION, FLAGS_DOCUMENT),
        )["total"] == 0
        # Every column, including policy bytes/version/ordinal, must be exactly
        # unchanged. No hidden write to the bootstrap identity is excused.
        assert [dict(row) for row in bundle.engine.query(
            "SELECT * FROM durable_documents ORDER BY collection, doc_id")] == before_documents
        assert [dict(row) for row in bundle.engine.query(
            "SELECT * FROM durable_jobs ORDER BY job_id")] == before_jobs
        assert [dict(row) for row in bundle.engine.query(
            "SELECT * FROM durable_audit_events ORDER BY seq")] == before_audit
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("tenant", ["", " ", None])
def test_batch_service_rejects_missing_tenant_before_repository_access(tenant: Any) -> None:
    from types import SimpleNamespace

    from apps.worker.oday_worker.handlers import build_batch_listing_intake_service

    with pytest.raises(ValueError, match="verified tenant"):
        build_batch_listing_intake_service(tenant, SimpleNamespace())


@pytest.mark.parametrize("legacy_tenant", ["verified-tenant", "foreign-tenant"])
def test_batch_legacy_row_requires_reconciliation_without_copy_or_disclosure(tmp_path: Path, legacy_tenant: str) -> None:
    from apps.worker.oday_worker.handlers import (
        _default_batch_listing_item_executor,
        batch_listing_intake_id,
    )

    bundle = _durable_bundle(tmp_path / "legacy-batch-row.sqlite3")
    tenant = "verified-tenant"
    intake_id = batch_listing_intake_id(tenant, "job", "one")
    legacy = {"id": intake_id, "tenantId": legacy_tenant, "version": 8, "private_note": "legacy correction"}
    try:
        bundle.operator_intake_repository.save_intake(legacy)
        result, error = _default_batch_listing_item_executor(
            {"item_id": "one", "address_raw": "Synthetic replacement"},
            tenant, bundle, job_id="job", item_id="one",
        )
        assert result is None
        assert error.code == "INTAKE_PARTITION_RECONCILIATION_REQUIRED"
        assert error.retryable is False
        assert "legacy correction" not in str(error)
        assert bundle.operator_intake_repository.get_intake(intake_id) == legacy
        assert bundle.operator_intake_repository_for_tenant(tenant).get_intake(intake_id) is None
    finally:
        bundle.engine.close()



def _persist_synthetic_franchisee_native_stores(bundle: Any, tenant_id: str) -> None:
    """Owned SQLite input only; no source/model/production approval is implied."""
    from shared.domain import AddressLocation, Brand, Store, Tenant

    bundle.tenant_repository.save_tenant(Tenant(
        tenant_id=tenant_id, tenant_name="Explicit synthetic franchisee tenant",
    ))
    bundle.brand_repository.save_brand(Brand(
        brand_id="synthetic-franchisee-brand", tenant_id=tenant_id,
        brand_code="synthetic-franchisee", brand_name="Explicit synthetic brand",
    ))
    for store_id in ("STORE-001", "STORE-002"):
        address_id = "synthetic-address-" + store_id
        bundle.address_location_repository.save_address(AddressLocation(
            address_id=address_id, tenant_id=tenant_id, raw_address="Explicit local test address",
        ))
        bundle.store_repository.save_store(Store(
            store_id=store_id, tenant_id=tenant_id, brand_id="synthetic-franchisee-brand",
            store_name="Explicit synthetic " + store_id, store_status="open",
            address_id=address_id, region_code="north",
        ))


def test_live_native_franchisee_empty_does_not_read_operator_pending_owners(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    app, bundle = _live_app(tmp_path / "franchisee-empty-native.sqlite3")
    pending_owner_reads: list[str] = []
    for owner_class in (DurableAVMRepository, DurableNetPlanRepository, DurablePriceOpsRepository):
        original_init = owner_class.__init__

        def observe_init(self: Any, *args: Any, _original: Any = original_init,
                         _name: str = owner_class.__name__, **kwargs: Any) -> None:
            pending_owner_reads.append(_name)
            _original(self, *args, **kwargs)

        monkeypatch.setattr(owner_class, "__init__", observe_init)
    original_list_plans = DurablePriceOpsRepository.list_plans

    def observe_list_plans(self: Any, *args: Any, **kwargs: Any) -> Any:
        pending_owner_reads.append("DurablePriceOpsRepository.list_plans")
        return original_list_plans(self, *args, **kwargs)

    monkeypatch.setattr(DurablePriceOpsRepository, "list_plans", observe_list_plans)
    try:
        with TestClient(app) as client:
            response = client.get(
                f"{BASE}/shell/franchisee", headers=_franchisee_headers("tenant-franchisee-empty"),
            )
        assert response.status_code == 200, response.text
        assert response.json()["store"]["id"] == "STORE-001"
        assert response.json()["tasks"] == []
        assert response.json()["notifications"] == []
        assert pending_owner_reads == []
    finally:
        bundle.engine.close()


def test_live_native_franchisee_tasks_are_self_store_only_without_operator_grants(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from modules.forecastops.domain.forecasting import Alert, AlertLevel

    tenant_id = "tenant-franchisee-native-tasks"
    app, bundle = _live_app(tmp_path / "franchisee-populated-native.sqlite3")
    try:
        _persist_synthetic_franchisee_native_stores(bundle, tenant_id)
        # Persist actual typed native inputs, not a mocked live projection.
        # These declared local alerts are not generated model/financial evidence.
        for store_id in ("STORE-001", "STORE-002"):
            alert = Alert(
                alert_id="synthetic-franchisee-alert-" + store_id, tenant_id=tenant_id,
                store_id=store_id, alert_level=AlertLevel.RED,
                alert_reason_code="EXPLICIT_SYNTHETIC_STORE_TASK_" + store_id,
                evidence_json={"input_kind": "explicit_local_test_not_model_inference"},
                opened_at=datetime(2026, 10, 15, tzinfo=UTC),
                policy_id="explicit-synthetic-test-policy", policy_version="local-test-input-v1",
            )
            bundle.forecastops_repository.save_alert(alert)
            assert bundle.forecastops_repository.get_alert(tenant_id, alert.alert_id) == alert
        headers = _franchisee_headers(tenant_id)
        assert headers["x-roles"] == "franchisee"
        with TestClient(app) as client:
            response = client.get(f"{BASE}/shell/franchisee", headers=headers)
            denied_store = client.get(
                f"{BASE}/shell/franchisee", headers=headers, params={"storeId": "STORE-002"},
            )
            denied_operator = client.get(f"{BASE}/bootstrap", headers=headers)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["meta"]["scope"]["storeId"] == "STORE-001"
        assert [row["id"] for row in payload["tasks"]] == ["synthetic-franchisee-alert-STORE-001"]
        assert set(payload["tasks"][0]) == {"id", "title", "status", "time"}
        assert [row["notificationId"] for row in payload["notifications"]] == [
            "notification-synthetic-franchisee-alert-STORE-001",
        ]
        assert "STORE-002" not in response.text
        assert not {"approvals", "decisions", "kpis", "riskRows", "auditFeed"} & set(payload)
        assert denied_store.status_code == 403
        assert denied_operator.status_code == 403
    finally:
        bundle.engine.close()


def test_live_operator_shell_missing_masters_or_native_owner_still_returns_503(
    tmp_path: Path,
) -> None:
    for missing in ("pricing_masters", "native_intervention_owner"):
        bundle = _durable_bundle(tmp_path / f"operator-missing-{missing}.sqlite3")
        _persist_synthetic_franchisee_native_stores(bundle, "tenant-operator-unavailable")
        if missing == "native_intervention_owner":
            bundle = replace(bundle, intervention_repository=None)
        app, _ = _live_app(
            None, bundle=bundle, with_priceops_masters=missing == "native_intervention_owner",
        )
        headers = {**_ops_headers("tenant-operator-unavailable"), "x-store-ids": "STORE-001"}
        expected_code = (
            "PRICEOPS_STORE_BINDING_UNAVAILABLE" if missing == "pricing_masters"
            else "OPERATOR_PENDING_OWNER_UNAVAILABLE"
        )
        try:
            with TestClient(app) as client:
                for endpoint in ("/shell/tasks", "/today", "/bootstrap"):
                    response = client.get(BASE + endpoint, headers=headers)
                    assert response.status_code == 503, response.text
                    assert response.json()["detail"]["code"] == expected_code
        finally:
            bundle.engine.close()


# ---------------------------------------------------------------------------
# Canonical Governance evidence export integration tests (DEV-FIX-3C0803795101B6E8)
# ---------------------------------------------------------------------------


def _seed_canonical_sitescore_decision(db_path: Path, worm_dir: Path):
    """Create a genuine canonical SiteScore decision using real producers in isolated SQLite."""
    from modules.opsboard.audit.application.evidence_general_factory import (
        GeneralSiteScoreExportFactory,
    )
    from shared.audit.worm import LocalAppendOnlyWormSink
    from tests.integration.test_audit_sitescore_evidence_resolver import decide
    from tests.unit.test_network_canonical_review_projection import report
    from tests.unit.test_network_review_canonical_action_metadata import (
        TENANT,
        install_real_related_producers,
    )

    sink = LocalAppendOnlyWormSink(worm_dir)
    bundle = _durable_bundle(db_path, worm_sink=sink)
    factory = GeneralSiteScoreExportFactory(
        bundle,
        audit_log=bundle.audit_log,
        evidence_store=bundle.evidence_store,
        queue=bundle.job_queue,
    )
    service = factory(TENANT)
    source_owner = service.admission.source_owner
    workflow = source_owner.review_owner._decision_workflow
    install_real_related_producers(
        bundle.engine,
        source_owner.decisions,
        workflow,
        source_owner.review_owner,
    )
    frozen = source_owner.reports.save_report(report())
    parts = (
        bundle.engine,
        source_owner.reports,
        source_owner.decisions,
        bundle.audit_log,
        workflow,
        source_owner.review_owner,
    )
    outcome = decide(parts, frozen)
    events = bundle.audit_log.list_resource_events(
        tenant_id=TENANT,
        resource=f"sitescore/decision/{outcome.decision.decision_id}",
        event_type="sitescore.decision.v1",
    )
    period_start = min(e.occurred_at for e in events).isoformat()
    period_end = max(e.occurred_at for e in events).isoformat()
    return bundle, sink, TENANT, outcome.decision, period_start, period_end


def _reopen_formal_governance_app(db_path: Path, worm_dir: Path):
    """Build a fresh real create_app bound to the isolated durable bundle and LocalWORM sink."""
    from apps.api.oday_api.main import create_app
    from shared.audit.worm import LocalAppendOnlyWormSink

    sink = LocalAppendOnlyWormSink(worm_dir)
    bundle = _durable_bundle(db_path, worm_sink=sink)
    app = create_app(
        persistence=bundle,
        operator_live_repository=OperatorLiveRepository(bundle),
        external_provider_validation=lambda: None,
    )
    return app, bundle, sink


def _canonical_export_headers(
    tenant_id: str,
    *,
    subject_id: str = "independent-exporter",
    roles: str = "auditor,site_reviewer",
    idempotency_key: str | None = "gov-export-idem-1",
    correlation_id: str = "gov-export-corr-1",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = {
        "X-Subject-Id": subject_id,
        "X-Roles": roles,
        "X-Operator-Role": "pm-audit",
        "X-Tenant-Id": tenant_id,
        "X-Correlation-Id": correlation_id,
    }
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    if extra:
        headers.update(extra)
    return headers


def _canonical_export_payload(decision: Any, period_start: str, period_end: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "dateFrom": period_start,
        "dateTo": period_end,
        "modules": ["SiteScore"],
        "contents": ["Decision Log", "Audit Trail"],
        "format": "json",
        "decisionId": decision.decision_id,
        "expectedDecisionVersion": decision.version,
        "reason": "Independent governance evidence review",
    }
    payload.update(overrides)
    return payload


def _snapshot_durable_tables(engine: Any) -> dict[str, list[tuple[Any, ...]]]:
    tables = (
        "durable_evidence_bundles",
        "durable_jobs",
        "durable_documents",
        "durable_sequences",
    )
    state = {
        name: [tuple(row) for row in engine.query(f"SELECT * FROM {name} ORDER BY 1,2")]
        for name in tables
    }
    state["export_audit_events"] = [
        tuple(row)
        for row in engine.query(
            "SELECT * FROM durable_audit_events WHERE event_type IN (?, ?) ORDER BY event_id",
            ("audit.evidence_export.v1", "audit.evidence.retained_snapshot.v1"),
        )
    ]
    return state


def test_canonical_governance_export_persists_delivers_and_reads_back_after_restart(
    tmp_path: Path,
) -> None:
    from modules.opsboard.audit.application.evidence_general_factory import (
        GeneralSiteScoreExportFactory,
    )
    from shared.audit.integrity import sha256_hex

    db_path = tmp_path / "gov-canonical-e2e.sqlite3"
    worm_dir = tmp_path / "gov-canonical-worm"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    headers = _canonical_export_headers(tenant)
    payload = _canonical_export_payload(decision, period_start, period_end)

    # First process: export via formal create_app operator governance route.
    app1, bundle1, _sink1 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        with TestClient(app1) as client:
            created = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=payload,
            )
            assert created.status_code == 200, created.text
            body = created.json()
            assert body.get("idempotentReplay") is None
            pkg = body["package"]
            export_meta = body["export"]
            assert pkg["id"] == export_meta["export_id"]
            assert pkg["decisionId"] == decision.decision_id
            assert pkg["decisionVersion"] == decision.version
            assert pkg["sections"] == ["decision_log", "audit"]
            assert pkg["format"] == "json"
            assert pkg["actor"] == "independent-exporter"
            assert pkg["correlationId"] == "gov-export-corr-1"
            assert pkg["retentionPolicy"] == "audit-5y"
            assert pkg["deliveryStatus"] == "pending"
            assert pkg["externalAcknowledged"] is False
            assert pkg["downloadReady"] is False
            assert export_meta["replayed"] is False

            stored = bundle1.evidence_store.get(pkg["id"])
            assert stored is not None
            assert pkg["artifactSha256"] == sha256_hex(stored.bundle["document"])
            assert pkg["bundleChecksum"] == stored.bundle_checksum
            assert pkg["recordHash"] == stored.record_hash
            assert pkg["sourceDigest"] == stored.bundle["source_digest"]
            assert pkg["auditEventId"] == stored.audit_event_id

            # Single persistence flow: no duplicate write in operator_domain_state:governance.
            gov_docs = bundle1.engine.query(
                "SELECT doc_id FROM durable_documents WHERE collection LIKE ?",
                ("%governance%",),
            )
            assert gov_docs == []
    finally:
        bundle1.engine.close()

    # Restart #1: verify snapshot, history, audit correlation, and idempotency replay.
    app2, bundle2, _sink2 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        with TestClient(app2) as client:
            snap = client.get(f"{BASE}/governance/snapshot", headers=headers)
            assert snap.status_code == 200, snap.text
            snap_data = snap.json()
            assert len(snap_data["evidencePackages"]) == 1
            hist = snap_data["evidencePackages"][0]
            for key in (
                "id",
                "decisionId",
                "decisionVersion",
                "artifactSha256",
                "bundleChecksum",
                "recordHash",
                "sourceDigest",
                "auditEventId",
                "correlationId",
            ):
                assert hist[key] == pkg[key]
            assert hist["deliveryStatus"] == "pending"
            assert hist["externalAcknowledged"] is False
            assert hist["downloadReady"] is False

            audit_match = [
                row
                for row in snap_data["auditRows"]
                if row.get("id") == pkg["auditEventId"]
            ]
            assert len(audit_match) == 1
            audit_row = audit_match[0]
            assert audit_row["category"] == "export"
            assert audit_row["correlationId"] == "gov-export-corr-1"
            assert audit_row["exportId"] == pkg["id"]
            assert audit_row["decisionId"] == decision.decision_id
            assert audit_row["bundleChecksum"] == pkg["bundleChecksum"]
            assert audit_row["artifactSha256"] == pkg["artifactSha256"]
            assert audit_row["eventHash"]

            history_resp = client.get(
                f"{BASE}/governance/evidence-packages", headers=headers
            )
            assert history_resp.status_code == 200, history_resp.text
            assert history_resp.json()["count"] == 1
            assert history_resp.json()["items"][0] == hist

            # Replay exact request after restart -> idempotent, no duplicate rows.
            replay = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=payload,
            )
            assert replay.status_code == 200, replay.text
            assert replay.json()["idempotentReplay"] is True
            assert replay.json()["export"]["replayed"] is True
            assert replay.json()["package"]["id"] == pkg["id"]
            assert replay.json()["package"]["artifactSha256"] == pkg["artifactSha256"]
            assert replay.json()["package"]["auditEventId"] == pkg["auditEventId"]
            assert len(bundle2.evidence_store.list_all()) == 1

            # Deliver queued retained WORM job via the real delivery owner.
            factory = GeneralSiteScoreExportFactory(
                bundle2,
                audit_log=bundle2.audit_log,
                evidence_store=bundle2.evidence_store,
                queue=bundle2.job_queue,
            )
            delivery = factory(tenant).delivery
            job = delivery.queue.get_by_idempotency_key(delivery._key(pkg["id"]))
            assert job is not None
            delivery.deliver(job)
    finally:
        bundle2.engine.close()

    # Restart #2: verify delivered status & download readiness persist.
    app3, bundle3, _sink3 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        with TestClient(app3) as client:
            snap3 = client.get(f"{BASE}/governance/snapshot", headers=headers).json()
            hist3 = client.get(
                f"{BASE}/governance/evidence-packages", headers=headers
            ).json()
            assert len(snap3["evidencePackages"]) == 1
            assert hist3["count"] == 1
            row = snap3["evidencePackages"][0]
            assert row == hist3["items"][0]
            assert row["id"] == pkg["id"]
            assert row["artifactSha256"] == pkg["artifactSha256"]
            assert row["deliveryStatus"] == "delivered"
            assert row["externalAcknowledged"] is True
            assert row["downloadReady"] is True

            # Verify cross-format numeric/version parity (JSON, CSV ZIP, PDF) via the
            # single retained reader bound to the same export/decision/version.
            import csv
            import hashlib
            import io
            import json
            import zipfile

            from pypdf import PdfReader

            from modules.opsboard.audit.application.evidence_general_read import (
                GeneralSiteScoreRetainedReader,
            )

            factory3 = GeneralSiteScoreExportFactory(
                bundle3,
                audit_log=bundle3.audit_log,
                evidence_store=bundle3.evidence_store,
                queue=bundle3.job_queue,
            )
            reader3 = GeneralSiteScoreRetainedReader(factory3(tenant))
            stored3 = bundle3.evidence_store.get(pkg["id"])
            assert stored3 is not None
            from shared.auth import DataClassification, Principal, Role, Scope

            principal3 = Principal(
                subject_id="independent-exporter",
                roles=frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
                scope=Scope(
                    tenant_id=tenant,
                    modules=frozenset({"operator_console", "sitescore", "audit"}),
                    clearance=DataClassification.CONFIDENTIAL,
                ),
                authenticated=True,
            )
            artifacts = {
                fmt: reader3.artifact(principal3, pkg["id"], correlation_id=f"gov-parity-{fmt}", format=fmt)
                for fmt in ("json", "csv", "pdf")
            }
            for _fmt, art in artifacts.items():
                assert art.sha256 == hashlib.sha256(art.content).hexdigest()
            doc_json = json.loads(artifacts["json"].content)
            assert doc_json["sections"]["decision_log"][0]["decision_id"] == decision.decision_id
            assert doc_json["sections"]["decision_log"][0]["decision_version"] == decision.version
            assert artifacts["json"].sha256 == pkg["artifactSha256"]
            with zipfile.ZipFile(io.BytesIO(artifacts["csv"].content)) as zf:
                d_rows = list(csv.DictReader(io.StringIO(zf.read("decision-log.csv").decode("utf-8"))))
                assert d_rows[0]["decision_id"] == decision.decision_id
                assert int(d_rows[0]["decision_version"]) == decision.version
            pdf_text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(artifacts["pdf"].content)).pages)
            assert decision.decision_id in pdf_text
    finally:
        bundle3.engine.close()


@pytest.mark.parametrize(
    ("mutator", "expected_status", "expected_fragment"),
    [
        (lambda p: {**p, "modules": ["Growth"]}, 503, "unsupported_module_scope"),
        (
            lambda p: {**p, "modules": ["SiteScore", "Growth"]},
            503,
            "unsupported_module_scope",
        ),
        (
            lambda p: {
                k: v
                for k, v in p.items()
                if k not in ("decisionId", "expectedDecisionVersion")
            },
            503,
            "source_selector_required",
        ),
        (
            lambda p: {**p, "contents": ["Outcome 對比"]},
            503,
            "unsupported_contents",
        ),
        (
            lambda p: {**p, "format": "PDF"},
            503,
            "unimplemented_artifact_format",
        ),
        (
            lambda p: {**p, "format": "CSV"},
            503,
            "unimplemented_artifact_format",
        ),
        (
            lambda p: {**p, "expectedDecisionVersion": p["expectedDecisionVersion"] + 1},
            503,
            "CANONICAL_EVIDENCE_VERSION_CHANGED",
        ),
        (lambda p: {**p, "expectedDecisionVersion": True}, 422, ""),
        (lambda p: {**p, "expectedDecisionVersion": 0}, 422, ""),
        (lambda p: {**p, "reason": "   "}, 422, "reason"),
        (
            lambda p: {**p, "retentionPolicy": "custom-1d"},
            422,
            "retentionPolicy",
        ),
        (
            lambda p: {**p, "authorized_by": "spoofed-approver"},
            422,
            "unexpected fields",
        ),
        (
            lambda p: {**p, "dateFrom": "2099-01-01", "dateTo": "2099-01-02"},
            422,
            "CANONICAL_EVIDENCE_PERIOD_DENIED",
        ),
        (
            lambda p: {**p, "dateFrom": "0001-01-01T00:00:00+01:00"},
            422,
            "invalid dateFrom/dateTo window",
        ),
        (
            lambda p: {**p, "dateTo": "9999-12-31T23:59:59-01:00"},
            422,
            "invalid dateFrom/dateTo window",
        ),
    ],
)
def test_canonical_governance_export_refuses_invalid_or_unsupported_requests(
    tmp_path: Path,
    mutator: Any,
    expected_status: int,
    expected_fragment: str,
) -> None:
    db_path = tmp_path / "gov-refusals.sqlite3"
    worm_dir = tmp_path / "gov-refusals-worm"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    app, bundle, _sink = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        headers = _canonical_export_headers(tenant, idempotency_key="gov-refusal-key")
        bad_payload = mutator(_canonical_export_payload(decision, period_start, period_end))
        before_bundles = bundle.evidence_store.list_all()
        before_events = bundle.engine.query(
            "SELECT event_id FROM durable_audit_events WHERE event_type = ?",
            ("audit.evidence_export.v1",),
        )
        with TestClient(app) as client:
            resp = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=bad_payload,
            )
            assert resp.status_code == expected_status, resp.text
            if expected_fragment:
                assert expected_fragment in resp.text
        assert bundle.evidence_store.list_all() == before_bundles
        after_events = bundle.engine.query(
            "SELECT event_id FROM durable_audit_events WHERE event_type = ?",
            ("audit.evidence_export.v1",),
        )
        assert after_events == before_events
    finally:
        bundle.engine.close()


def test_canonical_governance_export_idempotency_conflict_and_missing_key(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "gov-idem.sqlite3"
    worm_dir = tmp_path / "gov-idem-worm"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    app, bundle, _sink = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        base_payload = _canonical_export_payload(decision, period_start, period_end)
        with TestClient(app) as client:
            # Missing idempotency key -> 422 with zero writes.
            no_key = client.post(
                f"{BASE}/governance/evidence-package",
                headers=_canonical_export_headers(tenant, idempotency_key=None),
                json=base_payload,
            )
            assert no_key.status_code == 422, no_key.text
            assert bundle.evidence_store.list_all() == []

            headers = _canonical_export_headers(tenant, idempotency_key="gov-conflict-key")
            first = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=base_payload,
            )
            assert first.status_code == 200, first.text
            before_count = len(bundle.evidence_store.list_all())
            for changed in (
                {**base_payload, "reason": "Different reason text"},
                {**base_payload, "contents": ["Audit Trail"]},
                {**base_payload, "programLabel": "Changed label"},
            ):
                conflict = client.post(
                    f"{BASE}/governance/evidence-package",
                    headers=headers,
                    json=changed,
                )
                assert conflict.status_code == 409, conflict.text
                assert "IDEMPOTENCY_CONFLICT" in conflict.text
            assert len(bundle.evidence_store.list_all()) == before_count
            events = bundle.engine.query(
                "SELECT event_id FROM durable_audit_events WHERE event_type = ?",
                ("audit.evidence_export.v1",),
            )
            assert len(events) == 1
    finally:
        bundle.engine.close()


def test_canonical_governance_export_authz_scope_and_tenant_isolation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "gov-authz.sqlite3"
    worm_dir = tmp_path / "gov-authz-worm"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    app, bundle, _sink = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        payload = _canonical_export_payload(decision, period_start, period_end)
        with TestClient(app) as client:
            # Missing audit:EXPORT, missing sitescore:VIEW, missing operator_console:VIEW.
            for roles in (
                "operations_manager,site_reviewer",
                "auditor",
                "compliance_officer",
            ):
                bad_headers = _canonical_export_headers(
                    tenant,
                    subject_id="unauth-user",
                    roles=roles,
                    idempotency_key=f"denied-{roles}",
                )
                resp = client.post(
                    f"{BASE}/governance/evidence-package",
                    headers=bad_headers,
                    json=payload,
                )
                assert resp.status_code == 403, f"roles={roles}: {resp.status_code} {resp.text}"
            assert bundle.evidence_store.list_all() == []

            # Legitimate export by independent exporter.
            good_headers = _canonical_export_headers(
                tenant,
                subject_id="independent-exporter",
                idempotency_key="valid-tenant-a-key",
            )
            ok = client.post(
                f"{BASE}/governance/evidence-package",
                headers=good_headers,
                json=payload,
            )
            assert ok.status_code == 200, ok.text

            # Cross-tenant caller with identical subject_id cannot see or export Tenant A data.
            foreign_headers = _canonical_export_headers(
                "foreign-tenant-b",
                subject_id="independent-exporter",
                idempotency_key="foreign-attempt-key",
            )
            assert (
                client.post(
                    f"{BASE}/governance/evidence-package",
                    headers=foreign_headers,
                    json=payload,
                ).status_code
                == 404
            )
            assert (
                client.get(
                    f"{BASE}/governance/snapshot", headers=foreign_headers
                ).json()["evidencePackages"]
                == []
            )
            assert (
                client.get(
                    f"{BASE}/governance/evidence-packages", headers=foreign_headers
                ).json()["items"]
                == []
            )

            # Different subject in same tenant sees no exports owned by another exporter.
            other_subject_headers = _canonical_export_headers(
                tenant,
                subject_id="another-exporter",
                idempotency_key="other-subject-key",
            )
            assert (
                client.get(
                    f"{BASE}/governance/evidence-packages",
                    headers=other_subject_headers,
                ).json()["items"]
                == []
            )

            # Unauthorized/narrowed role holders see no exports on snapshot/history.
            for roles, operator_role in (
                ("operations_manager,site_reviewer", "ops-lead"),
                ("auditor", "pm-audit"),
            ):
                read_headers = _canonical_export_headers(
                    tenant,
                    subject_id="independent-exporter",
                    roles=roles,
                    extra={"X-Operator-Role": operator_role},
                )
                snap_resp = client.get(f"{BASE}/governance/snapshot", headers=read_headers)
                assert snap_resp.status_code == 200, snap_resp.text
                assert snap_resp.json()["evidencePackages"] == []
                hist_resp = client.get(
                    f"{BASE}/governance/evidence-packages", headers=read_headers
                )
                assert hist_resp.status_code == 200, hist_resp.text
                assert hist_resp.json()["items"] == []

            # Scope narrowing blocks both fresh export and idempotent replay.
            narrowed_zone_headers = _canonical_export_headers(
                tenant,
                subject_id="independent-exporter",
                idempotency_key="valid-tenant-a-key",
                extra={"X-Heat-Zone-Ids": "foreign-zone"},
            )
            assert (
                client.post(
                    f"{BASE}/governance/evidence-package",
                    headers=narrowed_zone_headers,
                    json=payload,
                ).status_code
                == 404
            )
            zone_snap = client.get(
                f"{BASE}/governance/snapshot", headers=narrowed_zone_headers
            )
            assert zone_snap.status_code == 200, zone_snap.text
            assert zone_snap.json()["evidencePackages"] == []
            zone_hist = client.get(
                f"{BASE}/governance/evidence-packages", headers=narrowed_zone_headers
            )
            assert zone_hist.status_code == 200, zone_hist.text
            assert zone_hist.json()["items"] == []

            narrowed_store_headers = _canonical_export_headers(
                tenant,
                subject_id="independent-exporter",
                idempotency_key="valid-tenant-a-key",
                extra={"X-Store-Ids": "foreign-store"},
            )
            assert (
                client.post(
                    f"{BASE}/governance/evidence-package",
                    headers=narrowed_store_headers,
                    json=payload,
                ).status_code
                == 404
            )
            store_snap = client.get(
                f"{BASE}/governance/snapshot", headers=narrowed_store_headers
            )
            assert store_snap.status_code == 503, store_snap.text
            assert "PRICEOPS_STORE_BINDING_UNAVAILABLE" in store_snap.text
            assert ok.json()["package"]["id"] not in store_snap.text
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("phase", ["record_insert", "delivery_stage"])
def test_canonical_governance_export_failure_is_atomic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    from shared.audit.retained_delivery import RetainedEvidenceDelivery

    db_path = tmp_path / f"gov-atomic-{phase}.sqlite3"
    worm_dir = tmp_path / f"gov-atomic-worm-{phase}"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    app, bundle, sink = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        before = _snapshot_durable_tables(bundle.engine)
        before_worm = set(sink._root.rglob("*.json"))
        if phase == "record_insert":
            original_insert = bundle.evidence_store._insert

            def fail_insert(record: Any) -> None:
                original_insert(record)
                raise RuntimeError("Injected failure after retained record insert")

            monkeypatch.setattr(bundle.evidence_store, "_insert", fail_insert)
        else:
            original_stage = RetainedEvidenceDelivery.stage

            def fail_stage(self: Any, record: Any) -> None:
                original_stage(self, record)
                raise RuntimeError("Injected failure after retained delivery stage")

            monkeypatch.setattr(RetainedEvidenceDelivery, "stage", fail_stage)

        headers = _canonical_export_headers(tenant, idempotency_key=f"atomic-{phase}")
        payload = _canonical_export_payload(decision, period_start, period_end)
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=payload,
            )
            assert resp.status_code >= 500
            assert _snapshot_durable_tables(bundle.engine) == before
            import json

            added_worm = set(sink._root.rglob("*.json")) - before_worm
            assert not any("retained" in str(p) for p in added_worm)
            for worm_path in added_worm:
                data = json.loads(worm_path.read_text())
                assert data.get("event_type") not in {
                    "audit.evidence_export.v1",
                    "audit.evidence.retained_snapshot.v1",
                }
                assert data.get("action") != "export"
            assert (
                client.get(
                    f"{BASE}/governance/snapshot", headers=headers
                ).json()["evidencePackages"]
                == []
            )
            assert (
                client.get(
                    f"{BASE}/governance/evidence-packages", headers=headers
                ).json()["items"]
                == []
            )
    finally:
        bundle.engine.close()


def test_create_app_wires_real_export_factory_into_operator_governance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect import getclosurevars

    from apps.api.oday_api import main
    from apps.api.oday_api.security import dependencies
    from modules.opsboard.audit.application.evidence_general_factory import (
        GeneralSiteScoreExportFactory,
    )
    from shared.audit.worm import LocalAppendOnlyWormSink

    db_path = tmp_path / "gov-main-wiring.sqlite3"
    worm_dir = tmp_path / "gov-main-wiring-worm"
    seed_bundle, _seed_sink, tenant, _decision, _start, _end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    sink = LocalAppendOnlyWormSink(worm_dir)
    bundle = _durable_bundle(db_path, worm_sink=sink)
    try:
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
        monkeypatch.setenv("ODP_PERSISTENCE", "sqlite")
        monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
        monkeypatch.setattr(dependencies, "_default_boundary", None)
        app = main.create_app(
            persistence=bundle,
            external_provider_validation=lambda: None,
        )
        app.openapi()

        def _join(prefix: str, part: str) -> str:
            joined = f"{prefix.rstrip('/')}/{part.lstrip('/')}"
            return joined if joined.startswith("/") else f"/{joined}"

        def leaves(routes: Any, prefix: str = ""):
            for route in routes:
                path = getattr(route, "path_format", None) or getattr(route, "path", None)
                if isinstance(path, str) and path:
                    sub = getattr(route, "routes", None)
                    if sub:
                        yield from leaves(sub, _join(prefix, path))
                    else:
                        yield _join(prefix, path), route
                    continue
                nested = getattr(route, "original_router", None)
                if nested is None:
                    continue
                context = getattr(route, "include_context", None)
                nested_prefix = getattr(context, "prefix", "") or ""
                next_prefix = _join(prefix, nested_prefix) if nested_prefix else prefix
                yield from leaves(getattr(nested, "routes", []), next_prefix)

        gov_endpoint = next(
            route.endpoint
            for full_path, route in leaves(app.routes)
            if full_path == "/api/v1/operator/governance/evidence-package"
        )
        gov_resolver = getclosurevars(gov_endpoint).nonlocals["service_resolver"]
        gov_factory = gov_resolver._factory
        gov_export_factory = getclosurevars(gov_factory).nonlocals[
            "canonical_evidence_export_for_tenant"
        ]
        assert isinstance(gov_export_factory, GeneralSiteScoreExportFactory)
        assert gov_export_factory.bundle is bundle
        assert gov_export_factory(tenant).engine is bundle.engine

        audit_endpoint = next(
            route.endpoint
            for full_path, route in leaves(app.routes)
            if full_path == "/audit/evidence/export"
        )
        audit_factory = getclosurevars(
            getclosurevars(audit_endpoint).nonlocals["canonical_service"]
        ).nonlocals["canonical_service_for_tenant"]
        assert audit_factory is gov_export_factory
        assert isinstance(audit_factory, GeneralSiteScoreExportFactory)
        assert audit_factory.bundle is bundle
        assert audit_factory(tenant).engine is bundle.engine

        blocked = TestClient(app).post(
            "/api/v1/operator/governance/evidence-package",
            headers=_canonical_export_headers(tenant),
            json={},
        )
        assert blocked.status_code == 503
        assert "SQLITE_NOT_PRODUCTION_PERSISTENCE" in blocked.text
    finally:
        bundle.engine.close()


@pytest.mark.parametrize(
    ("failure_mode", "expected_status", "expected_fragment"),
    [
        ("record_none", 503, "retained_record_unavailable"),
        ("record_error", 500, ""),
        ("event_none", 503, "retained_audit_event_unavailable"),
        ("event_error", 500, ""),
        ("event_mismatch", 503, "retained_audit_event_unavailable"),
    ],
)
def test_canonical_governance_export_readback_or_event_failure_rolls_back_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
    expected_status: int,
    expected_fragment: str,
) -> None:
    import json

    from shared.audit.retained_delivery import RetainedEvidenceDelivery

    db_path = tmp_path / f"gov-readback-{failure_mode}.sqlite3"
    worm_dir = tmp_path / f"gov-readback-worm-{failure_mode}"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    app, bundle, sink = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        before = _snapshot_durable_tables(bundle.engine)
        before_worm = set(sink._root.rglob("*.json"))
        headers = _canonical_export_headers(tenant, idempotency_key=f"readback-{failure_mode}")
        payload = _canonical_export_payload(decision, period_start, period_end)

        fault_triggered = 0
        stage_completed = False
        readback_started = False

        with monkeypatch.context() as mp:
            original_stage = RetainedEvidenceDelivery.stage
            original_get = bundle.evidence_store.get
            original_get_event = bundle.audit_log.get_event

            def tracked_stage(self: Any, record: Any) -> None:
                nonlocal stage_completed
                original_stage(self, record)
                stage_completed = True

            def wrapped_get(export_id: str) -> Any:
                nonlocal fault_triggered, readback_started
                readback_started = True
                if failure_mode == "record_none":
                    fault_triggered += 1
                    return None
                if failure_mode == "record_error":
                    fault_triggered += 1
                    raise RuntimeError("Injected readback failure")
                return original_get(export_id)

            def wrapped_get_event(event_id: str, *, tenant_id: str) -> Any:
                nonlocal fault_triggered
                if readback_started and failure_mode.startswith("event_"):
                    fault_triggered += 1
                    if failure_mode == "event_none":
                        return None
                    if failure_mode == "event_error":
                        raise RuntimeError("Injected audit readback failure")
                    event = original_get_event(event_id, tenant_id=tenant_id)
                    assert event is not None
                    return replace(event, resource="audit-evidence/mismatched")
                return original_get_event(event_id, tenant_id=tenant_id)

            mp.setattr(RetainedEvidenceDelivery, "stage", tracked_stage)
            mp.setattr(bundle.evidence_store, "get", wrapped_get)
            mp.setattr(bundle.audit_log, "get_event", wrapped_get_event)

            with TestClient(app, raise_server_exceptions=False) as client:
                failed = client.post(
                    f"{BASE}/governance/evidence-package",
                    headers=headers,
                    json=payload,
                )

        assert stage_completed is True
        assert fault_triggered == 1
        assert failed.status_code == expected_status, failed.text
        if expected_fragment:
            assert expected_fragment in failed.text
        assert _snapshot_durable_tables(bundle.engine) == before
        added_worm = set(sink._root.rglob("*.json")) - before_worm
        assert not any("retained" in str(p) for p in added_worm)
        for worm_path in added_worm:
            data = json.loads(worm_path.read_text())
            assert data.get("event_type") not in {
                "audit.evidence_export.v1",
                "audit.evidence.retained_snapshot.v1",
            }
            assert data.get("action") != "export"

        with TestClient(app) as client:
            assert (
                client.get(
                    f"{BASE}/governance/snapshot", headers=headers
                ).json()["evidencePackages"]
                == []
            )
            assert (
                client.get(
                    f"{BASE}/governance/evidence-packages", headers=headers
                ).json()["items"]
                == []
            )

            # Retry with the exact same Idempotency-Key succeeds cleanly.
            retried = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=payload,
            )
            assert retried.status_code == 200, retried.text
            retry_body = retried.json()
            assert retry_body.get("idempotentReplay") is None
            assert retry_body["export"]["replayed"] is False
            pkg = retry_body["package"]
            assert len(bundle.evidence_store.list_all()) == 1
            export_events = bundle.engine.query(
                "SELECT event_id FROM durable_audit_events WHERE event_type = ?",
                ("audit.evidence_export.v1",),
            )
            assert len(export_events) == 1
            snap = client.get(f"{BASE}/governance/snapshot", headers=headers)
            assert snap.status_code == 200, snap.text
            assert [row["id"] for row in snap.json()["evidencePackages"]] == [pkg["id"]]
            hist = client.get(f"{BASE}/governance/evidence-packages", headers=headers)
            assert hist.status_code == 200, hist.text
            assert [row["id"] for row in hist.json()["items"]] == [pkg["id"]]
    finally:
        bundle.engine.close()


def test_canonical_governance_readback_surfaces_unavailable_when_delivered_worm_missing_while_isolating_unauthorized(
    tmp_path: Path,
) -> None:
    from modules.opsboard.audit.application.evidence_general_factory import (
        GeneralSiteScoreExportFactory,
    )

    db_path = tmp_path / "gov-worm-missing.sqlite3"
    worm_dir = tmp_path / "gov-worm-missing-store"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    auth_headers = _canonical_export_headers(tenant, idempotency_key="idem-worm-1")

    # Create and deliver two valid exports.
    app1, bundle1, _sink1 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        with TestClient(app1) as client:
            first = client.post(
                f"{BASE}/governance/evidence-package",
                headers=auth_headers,
                json=_canonical_export_payload(
                    decision,
                    period_start,
                    period_end,
                    reason="Delivered export one",
                ),
            )
            assert first.status_code == 200, first.text
            pkg1 = first.json()["package"]

            second = client.post(
                f"{BASE}/governance/evidence-package",
                headers=_canonical_export_headers(
                    tenant,
                    idempotency_key="idem-worm-2",
                    correlation_id="gov-export-corr-2",
                ),
                json=_canonical_export_payload(
                    decision,
                    period_start,
                    period_end,
                    reason="Delivered export two",
                ),
            )
            assert second.status_code == 200, second.text
            pkg2 = second.json()["package"]

        factory = GeneralSiteScoreExportFactory(
            bundle1,
            audit_log=bundle1.audit_log,
            evidence_store=bundle1.evidence_store,
            queue=bundle1.job_queue,
        )
        delivery = factory(tenant).delivery
        job1 = delivery.queue.get_by_idempotency_key(delivery._key(pkg1["id"]))
        job2 = delivery.queue.get_by_idempotency_key(delivery._key(pkg2["id"]))
        assert job1 is not None and job2 is not None
        receipt1 = delivery.deliver(job1)
        delivery.deliver(job2)
    finally:
        bundle1.engine.close()

    non_governance_paths = (
        "/bootstrap",
        "/today",
        "/search?q=",
        "/shell/search?q=",
        "/shell/tasks",
    )

    # Restart #1: both delivered exports and linked audit rows read back cleanly.
    app2, bundle2, _sink2 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        with TestClient(app2) as client:
            snap_ok = client.get(f"{BASE}/governance/snapshot", headers=auth_headers)
            assert snap_ok.status_code == 200, snap_ok.text
            snap_data = snap_ok.json()
            assert {row["id"] for row in snap_data["evidencePackages"]} == {
                pkg1["id"],
                pkg2["id"],
            }
            for row in snap_data["evidencePackages"]:
                assert row["deliveryStatus"] == "delivered"
                assert row["externalAcknowledged"] is True
                assert row["downloadReady"] is True
            linked_audit_ids = {
                row["id"] for row in snap_data["auditRows"] if row.get("category") == "export"
            }
            assert {pkg1["auditEventId"], pkg2["auditEventId"]} <= linked_audit_ids

            hist_ok = client.get(
                f"{BASE}/governance/evidence-packages", headers=auth_headers
            )
            assert hist_ok.status_code == 200, hist_ok.text
            assert hist_ok.json()["count"] == 2

            # Baseline: non-governance surfaces are healthy before WORM removal.
            for path in non_governance_paths:
                baseline_resp = client.get(f"{BASE}{path}", headers=auth_headers)
                assert baseline_resp.status_code == 200, (
                    f"baseline {path}: {baseline_resp.status_code} {baseline_resp.text}"
                )
    finally:
        bundle2.engine.close()

    # Remove Export #1's external WORM object while leaving Export #2 intact.
    missing_path = next(
        p for p in worm_dir.rglob("*.json") if p.resolve().as_uri() == receipt1["object_uri"]
    )
    missing_path.unlink()

    # Restart #2: authorized reads fail loudly with 503 instead of empty 200;
    # unauthorized/foreign/narrowed callers stay isolated with empty 200.
    app3, bundle3, _sink3 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        before = _snapshot_durable_tables(bundle3.engine)
        with TestClient(app3) as client:
            snap_err = client.get(f"{BASE}/governance/snapshot", headers=auth_headers)
            assert snap_err.status_code == 503, snap_err.text
            assert "retained_external_receipt_unavailable" in snap_err.text

            hist_err = client.get(
                f"{BASE}/governance/evidence-packages", headers=auth_headers
            )
            assert hist_err.status_code == 503, hist_err.text
            assert "retained_external_receipt_unavailable" in hist_err.text

            # Non-governance operator reads and shell surfaces must stay healthy
            # for the same qualified exporter even when a delivered WORM object
            # is missing.
            for path in non_governance_paths:
                ok_resp = client.get(f"{BASE}{path}", headers=auth_headers)
                assert ok_resp.status_code == 200, f"{path}: {ok_resp.status_code} {ok_resp.text}"
                assert "retained_external_receipt_unavailable" not in ok_resp.text

            # An actor who can both export governance evidence and approve
            # decisions still gets 503 on the two governance read surfaces,
            # while POST /governance/decisions visibility pre-check skips
            # retained WORM verification and returns 404 (not 503).
            approver_exporter_headers = _canonical_export_headers(
                tenant,
                roles="auditor,site_reviewer,operations_manager",
                idempotency_key="idem-decision-precheck-1",
                extra={"X-Operator-Role": "ops-lead"},
            )
            for gov_path in ("/governance/snapshot", "/governance/evidence-packages"):
                gov_err = client.get(f"{BASE}{gov_path}", headers=approver_exporter_headers)
                assert gov_err.status_code == 503, gov_err.text
                assert "retained_external_receipt_unavailable" in gov_err.text

            missing_decision = client.post(
                f"{BASE}/governance/decisions",
                headers=approver_exporter_headers,
                json={
                    "approvalId": "nonexistent-approval",
                    "action": "approve",
                    "reason": "check visibility",
                },
            )
            assert missing_decision.status_code == 404, missing_decision.text
            assert "retained_external_receipt_unavailable" not in missing_decision.text

            assert _snapshot_durable_tables(bundle3.engine) == before

            isolated_callers = [
                _canonical_export_headers(
                    tenant,
                    subject_id="independent-exporter",
                    roles="operations_manager,site_reviewer",
                    extra={"X-Operator-Role": "ops-lead"},
                ),
                _canonical_export_headers(
                    tenant,
                    subject_id="independent-exporter",
                    roles="auditor",
                    extra={"X-Operator-Role": "pm-audit"},
                ),
                _canonical_export_headers(
                    "foreign-tenant-b",
                    subject_id="independent-exporter",
                ),
                _canonical_export_headers(
                    tenant,
                    subject_id="another-exporter",
                ),
                _canonical_export_headers(
                    tenant,
                    subject_id="independent-exporter",
                    extra={"X-Heat-Zone-Ids": "foreign-zone"},
                ),
            ]
            for isolated in isolated_callers:
                s_resp = client.get(f"{BASE}/governance/snapshot", headers=isolated)
                assert s_resp.status_code == 200, s_resp.text
                assert s_resp.json()["evidencePackages"] == []
                assert pkg1["id"] not in s_resp.text
                assert pkg2["id"] not in s_resp.text
                assert "retained_external_receipt_unavailable" not in s_resp.text

                h_resp = client.get(
                    f"{BASE}/governance/evidence-packages", headers=isolated
                )
                assert h_resp.status_code == 200, h_resp.text
                assert h_resp.json()["items"] == []
                assert pkg1["id"] not in h_resp.text
                assert pkg2["id"] not in h_resp.text
                assert "retained_external_receipt_unavailable" not in h_resp.text

            # Deciding a real visible pending approval also remains functional
            # while Export #1's external WORM object is missing.
            gov_state_repo = DurableOperatorDomainStateRepository(
                SqliteDocumentStore(bundle3.engine),
                "governance",
            )
            seeded_state = gov_state_repo.load(tenant) or {
                "approvals": [],
                "decisions": [],
                "auditRows": [],
                "statusBoard": [],
                "evidencePackages": [],
                "receipts": {},
            }
            seeded_state["approvals"].append(
                {
                    "id": "APP-WORM-MISSING-1",
                    "module": "Ops",
                    "title": "Pending approval during WORM outage",
                    "status": "pending",
                    "entityRef": "APP-WORM-MISSING-1",
                }
            )
            gov_state_repo.save(tenant, seeded_state)
            decided = client.post(
                f"{BASE}/governance/decisions",
                headers=_canonical_export_headers(
                    tenant,
                    roles="auditor,site_reviewer,operations_manager",
                    idempotency_key="idem-decision-worm-missing-1",
                    extra={"X-Operator-Role": "ops-lead"},
                ),
                json={
                    "approvalId": "APP-WORM-MISSING-1",
                    "action": "approve",
                    "reason": "approve despite unrelated missing WORM export",
                },
            )
            assert decided.status_code == 200, decided.text
            assert decided.json()["approvalId"] == "APP-WORM-MISSING-1"
            assert decided.json()["status"] == "approved"
    finally:
        bundle3.engine.close()


def test_canonical_governance_export_normalizes_offset_window_for_replay_and_restart(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta, timezone

    from shared.audit.persistence import verify_retained_evidence

    db_path = tmp_path / "gov-offset-window.sqlite3"
    worm_dir = tmp_path / "gov-offset-window-worm"
    seed_bundle, _seed_sink, tenant, decision, period_start, period_end = (
        _seed_canonical_sitescore_decision(db_path, worm_dir)
    )
    seed_bundle.engine.close()

    tz_plus8 = timezone(timedelta(hours=8))
    dt_start = datetime.fromisoformat(period_start).astimezone(UTC)
    dt_end = datetime.fromisoformat(period_end).astimezone(UTC)
    start_utc = dt_start.isoformat()
    end_utc = dt_end.isoformat()
    start_plus8 = dt_start.astimezone(tz_plus8).isoformat()
    end_plus8 = dt_end.astimezone(tz_plus8).isoformat()
    start_z = start_utc.replace("+00:00", "Z")
    end_z = end_utc.replace("+00:00", "Z")
    assert start_plus8.endswith("+08:00") and end_plus8.endswith("+08:00")
    assert start_z.endswith("Z") and end_z.endswith("Z")

    headers = _canonical_export_headers(tenant, idempotency_key="gov-export-offset-idem-1")
    plus8_payload = _canonical_export_payload(decision, start_plus8, end_plus8)
    z_payload = _canonical_export_payload(decision, start_z, end_z)

    app1, bundle1, _sink1 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        with TestClient(app1) as client:
            created = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=plus8_payload,
            )
            assert created.status_code == 200, created.text
            body = created.json()
            assert body.get("idempotentReplay") is None
            pkg = body["package"]
            export_meta = body["export"]
            assert export_meta["replayed"] is False
            assert pkg["scope"]["dateFrom"] == start_utc
            assert pkg["scope"]["dateTo"] == end_utc
            assert pkg["range"] == f"{start_utc} – {end_utc}"

            stored = bundle1.evidence_store.get(pkg["id"])
            assert stored is not None
            assert stored.period_start.isoformat() == start_utc
            assert stored.period_end.isoformat() == end_utc
            assert stored.bundle["selected_scope"]["period_start"] == start_utc
            assert stored.bundle["selected_scope"]["period_end"] == end_utc
            verify_retained_evidence(stored)

            replay = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=z_payload,
            )
            assert replay.status_code == 200, replay.text
            replay_body = replay.json()
            assert replay_body["idempotentReplay"] is True
            assert replay_body["export"]["replayed"] is True
            for key in (
                "id",
                "artifactSha256",
                "bundleChecksum",
                "recordHash",
                "auditEventId",
            ):
                assert replay_body["package"][key] == pkg[key]
            assert len(bundle1.evidence_store.list_all()) == 1
            export_events = bundle1.engine.query(
                "SELECT event_id FROM durable_audit_events WHERE event_type = ?",
                ("audit.evidence_export.v1",),
            )
            assert len(export_events) == 1

            # Negative cross-offset order check: start > end once normalized to UTC.
            bad_order = client.post(
                f"{BASE}/governance/evidence-package",
                headers=_canonical_export_headers(
                    tenant, idempotency_key="gov-export-offset-bad-order-1"
                ),
                json=_canonical_export_payload(
                    decision,
                    (dt_end + timedelta(seconds=1)).astimezone(tz_plus8).isoformat(),
                    end_z,
                ),
            )
            assert bad_order.status_code == 422, bad_order.text
            assert len(bundle1.evidence_store.list_all()) == 1
            assert len(
                bundle1.engine.query(
                    "SELECT event_id FROM durable_audit_events WHERE event_type = ?",
                    ("audit.evidence_export.v1",),
                )
            ) == 1
    finally:
        bundle1.engine.close()

    app2, bundle2, _sink2 = _reopen_formal_governance_app(db_path, worm_dir)
    try:
        with TestClient(app2) as client:
            snap = client.get(f"{BASE}/governance/snapshot", headers=headers)
            assert snap.status_code == 200, snap.text
            snap_data = snap.json()
            assert len(snap_data["evidencePackages"]) == 1
            hist = snap_data["evidencePackages"][0]
            for key in (
                "id",
                "artifactSha256",
                "bundleChecksum",
                "recordHash",
                "sourceDigest",
                "auditEventId",
                "correlationId",
            ):
                assert hist[key] == pkg[key]
            assert hist["range"] == f"{start_utc} – {end_utc}"

            audit_match = [
                row
                for row in snap_data["auditRows"]
                if row.get("id") == pkg["auditEventId"]
            ]
            assert len(audit_match) == 1
            audit_row = audit_match[0]
            assert audit_row["category"] == "export"
            assert audit_row["exportId"] == pkg["id"]
            assert audit_row["decisionId"] == decision.decision_id
            assert audit_row["correlationId"] == pkg["correlationId"]
            assert audit_row["bundleChecksum"] == pkg["bundleChecksum"]
            assert audit_row["artifactSha256"] == pkg["artifactSha256"]
            assert audit_row["eventHash"]

            history_resp = client.get(
                f"{BASE}/governance/evidence-packages", headers=headers
            )
            assert history_resp.status_code == 200, history_resp.text
            assert history_resp.json()["count"] == 1
            assert history_resp.json()["items"][0] == hist

            replay_after = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=z_payload,
            )
            assert replay_after.status_code == 200, replay_after.text
            assert replay_after.json()["idempotentReplay"] is True
            assert replay_after.json()["package"]["id"] == pkg["id"]
            assert len(bundle2.evidence_store.list_all()) == 1
    finally:
        bundle2.engine.close()


@pytest.mark.requires_live_env
def test_canonical_governance_export_postgresql_offset_window_replay_and_restart(
    intake_blank_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from datetime import UTC, timedelta, timezone

    from apps.api.oday_api.main import create_app
    from apps.api.oday_api.security import dependencies
    from modules.listing.domain.models import CandidateSiteDraft, ListingDedupKey
    from modules.opsboard.application.network_listings import NetworkListingService
    from modules.opsboard.audit.application.evidence_general_factory import (
        GeneralSiteScoreExportFactory,
    )
    from shared.audit.persistence import verify_retained_evidence
    from shared.domain.models import AddressLocation, CandidateSite, Listing
    from shared.infrastructure.persistence.assisted_listing_intake import (
        apply_upgrade_to_database,
    )
    from shared.infrastructure.persistence.factory import build_persistence
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    from shared.infrastructure.persistence.postgresql import PostgresEngine
    from shared.infrastructure.persistence.repositories import DurableApprovalRepository
    from shared.workflow.sitescore import DecisionAction
    from tests.integration.test_assisted_listing_postgresql_runtime import (
        _database_url,
        _install_canonical_runtime,
    )
    from tests.unit.test_network_canonical_review_projection import report

    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    with intake_blank_db.connect(autocommit=True) as conn:
        conn.execute(
            """
            ALTER TABLE core.stores
                ADD COLUMN IF NOT EXISTS tenant_id UUID,
                ADD COLUMN IF NOT EXISTS brand_id UUID,
                ADD COLUMN IF NOT EXISTS source_store_id VARCHAR(255),
                ADD COLUMN IF NOT EXISTS store_name VARCHAR(255),
                ADD COLUMN IF NOT EXISTS store_status VARCHAR(50),
                ADD COLUMN IF NOT EXISTS ownership_type VARCHAR(50),
                ADD COLUMN IF NOT EXISTS store_format_code VARCHAR(100),
                ADD COLUMN IF NOT EXISTS opened_on DATE,
                ADD COLUMN IF NOT EXISTS closed_on DATE,
                ADD COLUMN IF NOT EXISTS address_id UUID,
                ADD COLUMN IF NOT EXISTS region_code VARCHAR(100),
                ADD COLUMN IF NOT EXISTS service_start_time TIME,
                ADD COLUMN IF NOT EXISTS service_end_time TIME,
                ADD COLUMN IF NOT EXISTS effective_from TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS effective_to TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS is_current BOOLEAN
            """
        )

    pg_tenant = TENANT
    worm_dir = tmp_path / "gov-pg-offset-worm"
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODP_PERSISTENCE", "postgresql")
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)
    monkeypatch.setenv("ODP_AUDIT_WORM_SINK_URI", f"file://{worm_dir}")
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    for env_key in list(os.environ):
        if env_key.startswith("ODP_AUTH_"):
            monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setattr(dependencies, "_bound_persistence", dependencies._bound_persistence)
    monkeypatch.setattr(dependencies, "_bound_audit_log", dependencies._bound_audit_log)
    monkeypatch.setattr(dependencies, "_default_boundary", dependencies._default_boundary)

    seed_bundle = build_persistence(mode="postgresql")
    try:
        assert isinstance(seed_bundle.engine, PostgresEngine)
        assert seed_bundle.is_production is True
        factory = GeneralSiteScoreExportFactory(
            seed_bundle,
            audit_log=seed_bundle.audit_log,
            evidence_store=seed_bundle.evidence_store,
            queue=seed_bundle.job_queue,
        )
        source_owner = factory(pg_tenant).admission.source_owner
        workflow = source_owner.review_owner._decision_workflow
        store = TenantScopedDocumentStore(SqliteDocumentStore(seed_bundle.engine), pg_tenant)
        approvals = DurableApprovalRepository(store)
        workflow._approval_store = approvals
        listings_repo = DurableListingRepository(store)
        intake_repo = DurableAssistedIntakeRepository(store)
        listing = Listing(
            listing_id="pg-listing",
            address_id="pg-address",
            tenant_id=pg_tenant,
        )
        address = AddressLocation(
            address_id="pg-address",
            raw_address="pg recorded address",
            tenant_id=pg_tenant,
        )
        listings_repo.save_listing(
            listing,
            address,
            ListingDedupKey("pg-source", "pg-property", "pg address", 0, 0),
        )
        candidate = CandidateSite(
            candidate_site_id=report().candidate_site_id,
            listing_id=listing.listing_id,
            address_id=address.address_id,
            site_status="scored",
        )
        listings_repo.save_candidate(
            CandidateSiteDraft(
                listing=listing,
                address=address,
                candidate_site=candidate,
            )
        )
        candidate_service = NetworkListingService(
            listing_repository=listings_repo,
            intake_repository=intake_repo,
            seed_fixtures=False,
            tenant_id=pg_tenant,
        )
        candidate_service._review_decision_repository = source_owner.decisions
        source_owner.review_owner._candidate_workflow_service = candidate_service

        frozen = source_owner.reports.save_report(report())
        opened = workflow.open_decision(
            frozen,
            created_by="pg-source-maker",
            tenant_id=pg_tenant,
            correlation_id="pg-create-cid",
            verified_creator=True,
        )
        workflow.submit_for_review(
            opened.decision_id,
            submitted_by="pg-source-maker",
            correlation_id="pg-submit-cid",
            submission_summary="Recorded engineering submission",
            verified_submitter=True,
        )
        outcome = workflow.decide(
            opened.decision_id,
            action=DecisionAction.REJECT,
            actor="pg-authorized-reviewer",
            reason="Recorded engineering decision, not human UAT",
            correlation_id="pg-decide-cid",
            network_action="REJECT",
            actor_role_id="siteReviewer",
        )
        decision = outcome.decision
        events = seed_bundle.audit_log.list_resource_events(
            tenant_id=pg_tenant,
            resource=f"sitescore/decision/{decision.decision_id}",
            event_type="sitescore.decision.v1",
        )
        dt_start = min(e.occurred_at for e in events).astimezone(UTC)
        dt_end = max(e.occurred_at for e in events).astimezone(UTC)
    finally:
        seed_bundle.engine.close()

    tz_plus8 = timezone(timedelta(hours=8))
    start_utc = dt_start.isoformat()
    end_utc = dt_end.isoformat()
    start_plus8 = dt_start.astimezone(tz_plus8).isoformat()
    end_plus8 = dt_end.astimezone(tz_plus8).isoformat()
    start_z = start_utc.replace("+00:00", "Z")
    end_z = end_utc.replace("+00:00", "Z")
    assert start_plus8.endswith("+08:00") and end_plus8.endswith("+08:00")
    assert start_z.endswith("Z") and end_z.endswith("Z")

    headers = _canonical_export_headers(
        pg_tenant, idempotency_key="gov-pg-offset-idem-1"
    )
    plus8_payload = _canonical_export_payload(decision, start_plus8, end_plus8)
    z_payload = _canonical_export_payload(decision, start_z, end_z)

    bundle1 = build_persistence(mode="postgresql")
    try:
        app1 = create_app(
            persistence=bundle1,
            external_provider_validation=lambda: None,
        )
        with TestClient(app1) as client:
            created = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=plus8_payload,
            )
            assert created.status_code == 200, created.text
            body = created.json()
            assert body.get("idempotentReplay") is None
            pkg = body["package"]
            assert body["export"]["replayed"] is False
            assert pkg["scope"]["dateFrom"] == start_utc
            assert pkg["scope"]["dateTo"] == end_utc
            assert pkg["range"] == f"{start_utc} – {end_utc}"

            raw_row = bundle1.engine.query_one(
                "SELECT period_start, period_end FROM durable_evidence_bundles "
                "WHERE export_id = ?",
                (pkg["id"],),
            )
            assert raw_row is not None
            assert raw_row["period_start"] == start_utc
            assert raw_row["period_end"] == end_utc

            stored = bundle1.evidence_store.get(pkg["id"])
            assert stored is not None
            assert stored.period_start.isoformat() == start_utc
            assert stored.period_end.isoformat() == end_utc
            verify_retained_evidence(stored)

            replay = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=z_payload,
            )
            assert replay.status_code == 200, replay.text
            replay_body = replay.json()
            assert replay_body["idempotentReplay"] is True
            assert replay_body["export"]["replayed"] is True
            for key in (
                "id",
                "artifactSha256",
                "bundleChecksum",
                "recordHash",
                "auditEventId",
            ):
                assert replay_body["package"][key] == pkg[key]
            assert len(
                bundle1.engine.query(
                    "SELECT export_id FROM durable_evidence_bundles"
                )
            ) == 1
            assert len(
                bundle1.engine.query(
                    "SELECT event_id FROM durable_audit_events WHERE event_type = ?",
                    ("audit.evidence_export.v1",),
                )
            ) == 1
    finally:
        bundle1.engine.close()

    bundle2 = build_persistence(mode="postgresql")
    try:
        app2 = create_app(
            persistence=bundle2,
            external_provider_validation=lambda: None,
        )
        with TestClient(app2) as client:
            snap = client.get(f"{BASE}/governance/snapshot", headers=headers)
            assert snap.status_code == 200, snap.text
            snap_data = snap.json()
            assert len(snap_data["evidencePackages"]) == 1
            hist = snap_data["evidencePackages"][0]
            for key in (
                "id",
                "artifactSha256",
                "bundleChecksum",
                "recordHash",
                "sourceDigest",
                "auditEventId",
                "correlationId",
            ):
                assert hist[key] == pkg[key]
            assert hist["range"] == f"{start_utc} – {end_utc}"

            audit_match = [
                row
                for row in snap_data["auditRows"]
                if row.get("id") == pkg["auditEventId"]
            ]
            assert len(audit_match) == 1
            audit_row = audit_match[0]
            assert audit_row["category"] == "export"
            assert audit_row["exportId"] == pkg["id"]
            assert audit_row["decisionId"] == decision.decision_id
            assert audit_row["correlationId"] == pkg["correlationId"]
            assert audit_row["bundleChecksum"] == pkg["bundleChecksum"]
            assert audit_row["artifactSha256"] == pkg["artifactSha256"]
            assert audit_row["eventHash"]

            history_resp = client.get(
                f"{BASE}/governance/evidence-packages", headers=headers
            )
            assert history_resp.status_code == 200, history_resp.text
            assert history_resp.json()["count"] == 1
            assert history_resp.json()["items"][0] == hist

            replay_after = client.post(
                f"{BASE}/governance/evidence-package",
                headers=headers,
                json=z_payload,
            )
            assert replay_after.status_code == 200, replay_after.text
            assert replay_after.json()["idempotentReplay"] is True
            assert replay_after.json()["package"]["id"] == pkg["id"]
            assert len(bundle2.evidence_store.list_all()) == 1

            reloaded = bundle2.evidence_store.get(pkg["id"])
            assert reloaded is not None
            assert reloaded.period_start.isoformat() == start_utc
            assert reloaded.period_end.isoformat() == end_utc
            verify_retained_evidence(reloaded)
    finally:
        bundle2.engine.close()


# ---------------------------------------------------------------------------
# W30: simulated source event -> existing Store Ops issue -> upstream command
# -> backfilled upstream replies -> audit, over the live scoped PostgreSQL path.
# Header principals are fixtures, and every upstream reply below is a
# simulated backfill through the operator API: no device controller or
# customer-service platform is connected or certified by this test.
# ---------------------------------------------------------------------------

from tests.integration import test_store_ops_scoped_postgresql as _store_ops_scoped  # noqa: E402

case = _store_ops_scoped.case


def _w30_materialize_simulated_downtime_issue(case: dict[str, Any]) -> str:
    """Run a simulated machine-downtime event through ForecastOps and the materializer."""
    from datetime import UTC, datetime, timedelta

    from modules.forecastops.domain.forecasting import (
        EquipmentDowntimeEvent,
        default_forecast_alert_policy,
        evaluate_equipment_downtime_events,
    )
    from modules.opsboard.application.store_ops_materializer import materialize_store_ops_state
    from shared.governance import InMemoryDecisionPolicyRepository

    tenant, store = case["tenant"], case["store"]
    as_of = datetime.now(UTC) - timedelta(hours=1)
    alert, _handoff = evaluate_equipment_downtime_events(
        tenant_id=tenant,
        store_id=store,
        events=[EquipmentDowntimeEvent(
            "w30-sim-machine-status-1", tenant, store, (as_of - timedelta(days=1)).date(),
            "w30-sim-machine-1", 900.0, 1440.0, fault_code="E07",
            source_snapshot_ids=("w30-sim-machine-status-snapshot",),
        )],
        as_of=as_of,
        policy_repository=InMemoryDecisionPolicyRepository([default_forecast_alert_policy(tenant)]),
    )
    assert alert.alert_level.value in {"red", "orange", "yellow"}

    class _Alerts:
        def list_alerts_by_store(self, tenant_id: str, store_id: str) -> list[dict[str, Any]]:
            return [alert.to_dict()] if (tenant_id, store_id) == (tenant, store) else []

    result = materialize_store_ops_state(
        repository=case["bundle"].store_ops_repository,
        store_repository=case["bundle"].store_repository,
        forecastops_repository=_Alerts(),
        tenant_id=tenant,
    )
    assert result.status == "written" and result.new_issue_count == 1
    issue_id = f"ISS-FC-{alert.alert_id}"
    issue = next(row for row in case["repo"].get_state()["issues"] if row["id"] == issue_id)
    assert issue["storeId"] == store and issue["sourceRef"]["lightDimension"] == "operations"
    return issue_id


def _w30_post(client: TestClient, case: dict[str, Any], issue_id: str, action: str,
              payload: dict[str, Any], key: str, headers: dict[str, str] | None = None):
    return client.post(
        f"{BASE}/store-ops/issues/{issue_id}/{action}",
        json={**payload, "issueId": issue_id},
        headers={**(headers or case["headers"]), "Idempotency-Key": key},
    )


def _w30_command(client: TestClient, case: dict[str, Any], issue_id: str, action_type: str,
                 category: str = "device") -> str:
    for step, payload, status in (
        ("triage", {"severity": "high", "category": category, "decision": "accept"}, "triaged"),
        ("assign", {"ownerRoleId": "facilitiesLead"}, "assigned"),
        ("actions", {"actionType": action_type, "requiresApproval": False}, "inprogress"),
    ):
        response = _w30_post(client, case, issue_id, step, payload, f"w30-{issue_id}-{step}")
        assert response.status_code == 200, response.text
        assert response.json()["issue"]["status"] == status
    command = response.json()["issue"]["workflowRecords"][-1]
    assert command["action"] == "actions" and command["executionStatus"] == "not_executed"
    assert "commands" not in response.json()["issue"]
    [ledger] = response.json()["commandLedger"][issue_id]
    assert ledger["commandId"] == command["id"] and ledger["status"] == "requested"
    assert ledger["executionConfirmed"] is False and ledger["upstreamConnection"] == "not_verified"
    return command["id"]


@pytest.mark.requires_live_env
def test_w30_simulated_event_command_results_backfill_replay_and_scope(case) -> None:
    import base64
    import hashlib
    from datetime import UTC, datetime

    client = _store_ops_scoped._client(case["bundle"])
    issue_id = _w30_materialize_simulated_downtime_issue(case)
    listed = client.get(f"{BASE}/store-ops/issues", headers=case["headers"])
    assert listed.status_code == 200, listed.text
    assert issue_id in {row["id"] for row in listed.json()["issues"]}

    command_id = _w30_command(client, case, issue_id, "remoteRestart")
    reported_at = datetime.now(UTC).isoformat()

    # Binary reply evidence goes through the existing attachment owner.
    raw = bytes(range(256)) + b"\x00upstream-reply\xff"
    digest = hashlib.sha256(raw).hexdigest()
    upload = client.post(
        f"{BASE}/store-ops/issues/{issue_id}/attachments",
        json={"filename": "reply.bin", "fileType": "application/octet-stream",
              "classification": "controlled_document", "sensitivityLevel": "controlled",
              "contentBase64": base64.b64encode(raw).decode("ascii"), "actorRoleId": "opsLead"},
        headers=case["headers"],
    )
    assert upload.status_code == 200, upload.text
    attachment = upload.json()
    assert attachment["contentSha256"] == digest and attachment["sizeBytes"] == len(raw)
    assert attachment["contentIntegrity"] == "verified" and attachment["masked"] is True
    bad_upload = client.post(
        f"{BASE}/store-ops/issues/{issue_id}/attachments",
        json={"filename": "bad.bin", "contentBase64": "not base64!!", "actorRoleId": "opsLead"},
        headers=case["headers"],
    )
    assert bad_upload.status_code == 422, bad_upload.text

    # unknown: recorded, never success; the issue stays in progress.
    unknown = _w30_post(client, case, issue_id, "command-result",
                        {"commandId": command_id, "resultStatus": "unknown", "reportedAt": reported_at},
                        "w30-unknown")
    assert unknown.status_code == 200, unknown.text
    body = unknown.json()
    assert body["issue"]["status"] == "inprogress"
    assert body["commandLedger"][issue_id][0]["status"] == "unknown"
    assert body["commandLedger"][issue_id][0]["executionConfirmed"] is False
    assert body["commandResult"]["executionConfirmed"] is False
    assert body["commandResult"]["resultChannel"] == "operator_api_backfill"
    assert body["auditEvent"]["action"] == "issue.command-result"
    assert body["auditEvent"]["metadata"]["resultStatus"] == "unknown"
    assert body["auditEvent"]["metadata"]["executionConfirmed"] is False
    audits_after_unknown = len(case["repo"].get_state()["auditEvents"])

    # A resent identical upstream reply (new transport key) is not recorded twice.
    resent = _w30_post(client, case, issue_id, "command-result",
                       {"commandId": command_id, "resultStatus": "unknown", "reportedAt": reported_at},
                       "w30-unknown-resent")
    assert resent.status_code == 200, resent.text
    assert resent.json()["idempotentReplay"] is True
    assert resent.json()["auditEvent"]["id"] == body["auditEvent"]["id"]
    assert len(case["repo"].get_state()["auditEvents"]) == audits_after_unknown

    # Cross-store scope: a principal for another store cannot backfill this command.
    hidden_headers = {**case["headers"], "x-store-ids": case["hidden_store"], "x-region-ids": "south"}
    before_hidden = deepcopy(case["repo"].get_state())
    hidden = _w30_post(client, case, issue_id, "command-result",
                       {"commandId": command_id, "resultStatus": "succeeded", "reportedAt": reported_at},
                       "w30-hidden", headers=hidden_headers)
    assert hidden.status_code == 404, hidden.text
    assert case["repo"].get_state() == before_hidden

    succeeded = _w30_post(client, case, issue_id, "command-result",
                          {"commandId": command_id, "resultStatus": "succeeded", "reportedAt": reported_at,
                           "upstreamReference": "SIM-IOT-REPLY-1", "attachmentIds": [attachment["id"]]},
                          "w30-succeeded")
    assert succeeded.status_code == 200, succeeded.text
    ledger = succeeded.json()["commandLedger"][issue_id][0]
    assert succeeded.json()["issue"]["status"] == "executed"
    assert ledger["status"] == "succeeded" and ledger["executionConfirmed"] is True
    assert ledger["latestResult"]["attachments"] == [{"id": attachment["id"], "contentSha256": digest}]
    assert len(ledger["resultRecordIds"]) == 2

    # A settled command refuses a contradicting reply; the evidence cannot be deleted.
    contradicting = _w30_post(client, case, issue_id, "command-result",
                              {"commandId": command_id, "resultStatus": "failed", "reportedAt": reported_at},
                              "w30-failed-after-success")
    assert contradicting.status_code == 409, contradicting.text
    deleted = client.delete(f"{BASE}/store-ops/issues/{issue_id}/attachments/{attachment['id']}",
                            headers=case["headers"])
    assert deleted.status_code == 409, deleted.text

    # The exact bytes read back with their hash for an authorized unmasked reader.
    downloaded = client.get(
        f"{BASE}/store-ops/issues/{issue_id}/attachments/{attachment['id']}/download",
        headers={**case["headers"], "X-Masking-Profile": "unmasked"},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.json()["masked"] is False
    assert base64.b64decode(downloaded.json()["contentBase64"]) == raw
    assert downloaded.json()["contentSha256"] == digest
    assert downloaded.json()["contentIntegrity"] == "verified"

    # The full sequence replays from the persisted audit trail after a restart.
    restarted = _store_ops_scoped._client(case["bundle"])
    reread = restarted.get(f"{BASE}/store-ops/issues/{issue_id}/evidence", headers=case["headers"])
    assert reread.status_code == 200, reread.text
    assert reread.json()["commands"] == succeeded.json()["commandLedger"][issue_id]
    assert reread.json()["issue"]["commandResults"] == succeeded.json()["issue"]["commandResults"]
    state = case["repo"].get_state()
    trail = [row for row in state["auditEvents"] if row["targetId"] == issue_id]
    assert [row["action"] for row in trail] == [
        "issue.triage", "issue.assign", "issue.actions", "attachment.uploaded",
        "issue.command-result", "issue.command-result", "attachment.downloaded",
    ]
    assert [row["metadata"].get("resultStatus") for row in trail if row["action"] == "issue.command-result"] == [
        "unknown", "succeeded",
    ]
    shared = [
        event for event in case["bundle"].audit_log.list_events(tenant_id=case["tenant"])
        if event.event_type == "operator.store_ops.issue_transition" and event.action == "command-result"
    ]
    assert sorted(event.metadata["resultStatus"] for event in shared) == ["succeeded", "unknown"]
    for step in ("triage", "assign", "actions"):
        replay = _w30_post(restarted, case, issue_id, step, {
            "triage": {"severity": "high", "category": "device", "decision": "accept"},
            "assign": {"ownerRoleId": "facilitiesLead"},
            "actions": {"actionType": "remoteRestart", "requiresApproval": False},
        }[step], f"w30-{issue_id}-{step}")
        assert replay.status_code == 200 and replay.json()["idempotentReplay"] is True
    assert case["repo"].get_state()["auditEvents"] == state["auditEvents"]

    # Stored bytes that no longer match their hash are refused, never served.
    tampered = deepcopy(state)
    stored = next(row for row in tampered["attachments"] if row["id"] == attachment["id"])
    stored["contentBase64"] = base64.b64encode(raw + b"tampered").decode("ascii")
    case["repo"].save_state(tampered)
    refused = client.get(
        f"{BASE}/store-ops/issues/{issue_id}/attachments/{attachment['id']}/download",
        headers={**case["headers"], "X-Masking-Profile": "unmasked"},
    )
    assert refused.status_code == 503, refused.text


@pytest.mark.requires_live_env
def test_w30_timeout_and_reject_never_report_success(case) -> None:
    from datetime import UTC, datetime, timedelta

    from modules.opsboard.application import store_ops as store_ops_module

    client = _store_ops_scoped._client(case["bundle"])
    issue_id = case["issue"]
    command_id = _w30_command(client, case, issue_id, "iotRestart")
    pending = client.get(f"{BASE}/store-ops/issues", headers=case["headers"]).json()
    assert pending["commandLedger"][issue_id][0]["status"] == "requested"

    # With no reply inside the reply window the command reads timeout, not done.
    case["monkeypatch"].setitem(
        store_ops_module.UPSTREAM_COMMAND_RESULT_WINDOWS, "iotRestart", timedelta(0)
    )
    timed_out = client.get(f"{BASE}/store-ops/issues/{issue_id}/evidence", headers=case["headers"]).json()
    [ledger] = timed_out["commands"]
    assert ledger["status"] == "timeout" and ledger["timeoutSource"] == "reply_window_elapsed"
    assert ledger["executionConfirmed"] is False and timed_out["issue"]["status"] == "inprogress"

    # A command may not be answered before it was requested or from the future.
    early = _w30_post(client, case, issue_id, "command-result",
                      {"commandId": command_id, "resultStatus": "succeeded",
                       "reportedAt": "2020-01-01T00:00:00+00:00"}, "w30-early")
    assert early.status_code == 422, early.text
    future = _w30_post(client, case, issue_id, "command-result",
                       {"commandId": command_id, "resultStatus": "succeeded",
                        "reportedAt": (datetime.now(UTC) + timedelta(days=1)).isoformat()}, "w30-future")
    assert future.status_code == 422, future.text
    unknown_command = _w30_post(client, case, issue_id, "command-result",
                                {"commandId": "AUD-OPS-404", "resultStatus": "succeeded",
                                 "reportedAt": datetime.now(UTC).isoformat()}, "w30-missing")
    assert unknown_command.status_code == 404, unknown_command.text

    rejected = _w30_post(client, case, issue_id, "command-result",
                         {"commandId": command_id, "resultStatus": "rejected",
                          "reportedAt": datetime.now(UTC).isoformat(),
                          "resultSummary": "Simulated upstream refusal"}, "w30-rejected")
    assert rejected.status_code == 200, rejected.text
    body = rejected.json()
    assert body["issue"]["status"] == "inprogress"
    assert body["commandLedger"][issue_id][0]["status"] == "rejected"
    assert body["commandLedger"][issue_id][0]["executionConfirmed"] is False
    assert body["commandResult"]["receivedAfterDeadline"] is True
    assert body["auditEvent"]["metadata"]["executionConfirmed"] is False
    assert "execution not confirmed" in body["auditEvent"]["message"]
    late_success = _w30_post(client, case, issue_id, "command-result",
                             {"commandId": command_id, "resultStatus": "succeeded",
                              "reportedAt": datetime.now(UTC).isoformat()}, "w30-late-success")
    assert late_success.status_code == 409, late_success.text
    assert case["repo"].get_state()["issues"][0]["status"] == "inprogress"


@pytest.mark.requires_live_env
def test_w30_scoped_edit_cannot_rewrite_drop_or_forge_command_results(case) -> None:
    """commandResults is append-only, principal-bound and audit-bound at the live scoped boundary."""
    from datetime import UTC, datetime

    from modules.opsboard.application.store_ops import StoreOpsConflict
    from modules.opsboard.application.store_ops_scope import ScopedStoreOpsRepository, binding_hash

    client = _store_ops_scoped._client(case["bundle"])
    issue_id = case["issue"]
    command_id = _w30_command(client, case, issue_id, "remoteRestart")
    for key, status in (("w30-scope-unknown", "unknown"), ("w30-scope-rejected", "rejected")):
        response = _w30_post(client, case, issue_id, "command-result",
                             {"commandId": command_id, "resultStatus": status,
                              "reportedAt": datetime.now(UTC).isoformat()}, key)
        assert response.status_code == 200, response.text
    baseline = deepcopy(case["repo"].get_state())
    [issue] = [row for row in baseline["issues"] if row["id"] == issue_id]
    assert [row["submission"]["resultStatus"] for row in issue["commandResults"]] == ["unknown", "rejected"]

    def scoped_edit(mutate) -> None:
        repository = ScopedStoreOpsRepository(
            case["repo"], store_ids=frozenset({case["store"]}), subject_id=case["subject"],
            scope_hash=binding_hash([case["tenant"], case["subject"], [case["store"]]]),
            request_hash=binding_hash({"issueId": issue_id}), operation="store_ops.transition",
        )
        with case["bundle"].engine.transaction():
            repository.update_state(
                lambda state: mutate(next(row for row in state["issues"] if row["id"] == issue_id), state)
            )

    def drop_rejected(row, _state) -> None:
        row["commandResults"] = row["commandResults"][:1]

    def rewrite_rejected_as_success(row, _state) -> None:
        row["commandResults"][1] = {
            **row["commandResults"][1],
            "executionConfirmed": True,
            "submission": {**row["commandResults"][1]["submission"], "resultStatus": "succeeded"},
        }

    def forge_success(row, state) -> None:
        # A new record whose actor is another principal, bound to a fresh audit row.
        forged = deepcopy(row["commandResults"][0])
        forged_id = f"AUD-OPS-{state['nextAuditOrdinal']:04d}"
        forged.update({
            "id": forged_id, "workflowAuditId": forged_id, "actorSubjectId": "someone-else",
            "sourceIssueUpdatedAt": row["updatedAt"], "executionConfirmed": True,
            "submission": {**forged["submission"], "resultStatus": "succeeded"},
        })
        state["auditEvents"].append({
            "id": forged_id, "action": "issue.command-result", "targetId": issue_id,
            "metadata": {"commandResultHash": binding_hash(forged)},
        })
        state["nextAuditOrdinal"] += 1
        row["commandResults"].append(forged)

    def forge_unbound(row, state) -> None:
        # Correct principal, but no audit row carries the record's hash.
        forged = deepcopy(row["commandResults"][0])
        forged_id = f"AUD-OPS-{state['nextAuditOrdinal']:04d}"
        forged.update({"id": forged_id, "workflowAuditId": forged_id, "sourceIssueUpdatedAt": row["updatedAt"]})
        row["commandResults"].append(forged)

    for mutate, message in (
        (drop_rejected, "review history cannot be rewritten"),
        (rewrite_rejected_as_success, "review history cannot be rewritten"),
        (forge_success, "does not match its authorized source and audit"),
        (forge_unbound, "does not match its authorized source and audit"),
    ):
        with pytest.raises(StoreOpsConflict, match=message):
            scoped_edit(mutate)
        assert case["repo"].get_state() == baseline, mutate.__name__

    ledger = client.get(f"{BASE}/store-ops/issues/{issue_id}/evidence", headers=case["headers"]).json()
    assert [row["status"] for row in ledger["commands"]] == ["rejected"]
    assert ledger["commands"][0]["executionConfirmed"] is False


@pytest.mark.requires_live_env
@pytest.mark.parametrize(("action_type", "category"), [("refund", "payment"), ("iotRestart", "device")])
def test_w30_refund_and_device_command_outcomes(case, action_type: str, category: str) -> None:
    """Refund and device commands: only an upstream success reads as executed.

    One command walks reply-window timeout -> upstream unknown -> upstream
    timeout -> upstream rejected; a second issue's command succeeds. Every
    reply carries binary evidence whose hash and bytes read back.
    """
    import base64
    import hashlib
    from datetime import UTC, datetime, timedelta

    from modules.opsboard.application import store_ops as store_ops_module

    client = _store_ops_scoped._client(case["bundle"])
    failing_issue = case["issue"]
    succeeding_issue = f"{failing_issue}-w30-success"

    def add_second_issue(state: dict[str, Any]) -> None:
        template = next(row for row in state["issues"] if row["id"] == failing_issue)
        state["issues"].append({**deepcopy(template), "id": succeeding_issue})

    case["repo"].update_state(add_second_issue)

    def reply(issue_id: str, command_id: str, status: str, key: str) -> dict[str, Any]:
        raw = f"{action_type}:{status}:".encode() + bytes(range(256))
        upload = client.post(
            f"{BASE}/store-ops/issues/{issue_id}/attachments",
            json={"filename": f"{status}.bin", "fileType": "application/octet-stream",
                  "classification": "controlled_document", "sensitivityLevel": "controlled",
                  "contentBase64": base64.b64encode(raw).decode("ascii"), "actorRoleId": "opsLead"},
            headers=case["headers"],
        )
        assert upload.status_code == 200, upload.text
        attachment = upload.json()
        assert attachment["contentSha256"] == hashlib.sha256(raw).hexdigest()
        response = _w30_post(client, case, issue_id, "command-result",
                             {"commandId": command_id, "resultStatus": status,
                              "reportedAt": datetime.now(UTC).isoformat(),
                              "upstreamReference": f"SIM-{action_type}-{status}",
                              "attachmentIds": [attachment["id"]]}, key)
        assert response.status_code == 200, response.text
        body = response.json()
        [ledger] = body["commandLedger"][issue_id]
        assert ledger["actionType"] == action_type and ledger["status"] == status
        assert ledger["executionConfirmed"] is (status == "succeeded")
        assert body["commandResult"]["executionConfirmed"] is (status == "succeeded")
        assert body["auditEvent"]["action"] == "issue.command-result"
        assert body["auditEvent"]["metadata"]["resultStatus"] == status
        assert body["auditEvent"]["metadata"]["executionConfirmed"] is (status == "succeeded")
        assert body["issue"]["status"] == ("executed" if status == "succeeded" else "inprogress")
        assert ledger["latestResult"]["attachments"] == [
            {"id": attachment["id"], "contentSha256": attachment["contentSha256"]}
        ]
        downloaded = client.get(
            f"{BASE}/store-ops/issues/{issue_id}/attachments/{attachment['id']}/download",
            headers={**case["headers"], "X-Masking-Profile": "unmasked"},
        )
        assert downloaded.status_code == 200, downloaded.text
        assert base64.b64decode(downloaded.json()["contentBase64"]) == raw
        assert downloaded.json()["contentSha256"] == attachment["contentSha256"]
        assert downloaded.json()["contentIntegrity"] == "verified"
        return body

    command_id = _w30_command(client, case, failing_issue, action_type, category)
    windows = store_ops_module.UPSTREAM_COMMAND_RESULT_WINDOWS
    window = windows[action_type]
    case["monkeypatch"].setitem(windows, action_type, timedelta(0))
    [elapsed] = client.get(f"{BASE}/store-ops/issues/{failing_issue}/evidence",
                           headers=case["headers"]).json()["commands"]
    assert elapsed["status"] == "timeout" and elapsed["timeoutSource"] == "reply_window_elapsed"
    assert elapsed["executionConfirmed"] is False
    case["monkeypatch"].setitem(windows, action_type, window)

    for status in ("unknown", "timeout", "rejected"):
        reply(failing_issue, command_id, status, f"w30-{action_type}-{status}")
    late = _w30_post(client, case, failing_issue, "command-result",
                     {"commandId": command_id, "resultStatus": "succeeded",
                      "reportedAt": datetime.now(UTC).isoformat()}, f"w30-{action_type}-late")
    assert late.status_code == 409, late.text

    success_command = _w30_command(client, case, succeeding_issue, action_type, category)
    succeeded = reply(succeeding_issue, success_command, "succeeded", f"w30-{action_type}-succeeded")
    resent = _w30_post(client, case, succeeding_issue, "command-result",
                       {**succeeded["commandResult"]["submission"]}, f"w30-{action_type}-resent")
    assert resent.status_code == 200 and resent.json()["idempotentReplay"] is True

    trail = [row for row in case["repo"].get_state()["auditEvents"] if row["action"] == "issue.command-result"]
    assert [(row["targetId"], row["metadata"]["resultStatus"], row["metadata"]["executionConfirmed"])
            for row in trail] == [
        (failing_issue, "unknown", False), (failing_issue, "timeout", False),
        (failing_issue, "rejected", False), (succeeding_issue, "succeeded", True),
    ]
