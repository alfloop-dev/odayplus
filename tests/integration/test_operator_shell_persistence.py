"""Durability tests for the product-shell API (ODP-PGAP-SHELL-001).

The acceptance criteria call for *durable* assignment, inbox state and governed
writes. In-memory state satisfies a single-process test run and then silently
loses everything on restart, so these tests drive two separate app instances
over one sqlite file: writes go to the first, reads to the second.

Run:
    uv run pytest tests/integration/test_operator_shell_persistence.py -x -v
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from apps.worker.consumers.durable_audit import handle_durable_audit_delivery
from modules.opsboard.application.operator_live_repository import OperatorLiveRepositoryError
from modules.opsboard.application.shell import (
    AUDIT_EVENTS,
    FRANCHISEE_REPORTS,
    ShellForbidden,
    ShellService,
)
from shared.audit import InMemoryAuditLog
from shared.audit.durable_delivery import COLLECTION as DELIVERY_COLLECTION
from shared.audit.durable_delivery import JOB_TYPE as DELIVERY_JOB_TYPE
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.factory import _durable_bundle
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.operator_shell import DurableShellRepository

OPS_HEADERS = {
    "x-subject-id": "operator-ops-lead",
    "x-roles": "operations_manager",
    "x-tenant-id": "tenant-a",
}
FRANCHISEE_HEADERS = {
    "x-subject-id": "franchisee-001",
    "x-roles": "franchisee",
    "x-tenant-id": "tenant-a",
    "x-store-ids": "STORE-001",
}


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "shell_durable.sqlite3")


def _client(db_path: str) -> TestClient:
    """A fresh app over the given database — a new instance models a restart."""
    return TestClient(create_app(persistence=_durable_bundle(db_path)))


def _write(key: str, headers: dict[str, str] = OPS_HEADERS) -> dict[str, str]:
    return {**headers, "X-Correlation-Id": f"corr-{key}", "Idempotency-Key": f"idem-{key}"}


def test_task_assignment_survives_restart(db_path: str) -> None:
    before = _client(db_path)
    task_id = before.get("/api/v1/operator/shell/tasks", headers=OPS_HEADERS).json()["items"][0][
        "taskId"
    ]
    before.post(
        f"/api/v1/operator/shell/tasks/{task_id}/assignment",
        headers=_write("assign"),
        json={
            "assigneeId": "operator-cs-lead",
            "assigneeName": "張珮珊",
            "slaDueAt": "2030-01-01T00:00:00+00:00",
        },
    )

    after = _client(db_path)
    task = after.get(f"/api/v1/operator/shell/tasks?taskId={task_id}", headers=OPS_HEADERS).json()[
        "items"
    ][0]

    assert task["assigneeName"] == "張珮珊"
    assert task["slaDueAt"] == "2030-01-01T00:00:00+00:00"
    assert task["slaState"] == "on-track"


def test_idempotent_replay_survives_restart(db_path: str) -> None:
    """A retry after a restart must not double-apply the write."""
    before = _client(db_path)
    task_id = before.get("/api/v1/operator/shell/tasks", headers=OPS_HEADERS).json()["items"][0][
        "taskId"
    ]
    body = {"assigneeId": "operator-cs-lead", "assigneeName": "張珮珊"}
    first = before.post(
        f"/api/v1/operator/shell/tasks/{task_id}/assignment",
        headers=_write("replay"),
        json=body,
    )
    assert first.json()["idempotentReplay"] is False

    after = _client(db_path)
    retried = after.post(
        f"/api/v1/operator/shell/tasks/{task_id}/assignment",
        headers=_write("replay"),
        json=body,
    )

    assert retried.status_code == 200
    assert retried.json()["idempotentReplay"] is True
    assert retried.json()["assignment"] == first.json()["assignment"]


def test_notification_acknowledgement_survives_restart(db_path: str) -> None:
    before = _client(db_path)
    inbox = before.get("/api/v1/operator/shell/notifications", headers=OPS_HEADERS).json()
    notification_id = inbox["items"][0]["notificationId"]
    unacked_before = inbox["unacknowledged"]
    before.post(
        f"/api/v1/operator/shell/notifications/{notification_id}/acknowledgement",
        headers=_write("ack"),
    )

    after = _client(db_path)
    reread = after.get("/api/v1/operator/shell/notifications", headers=OPS_HEADERS).json()
    acked = next(i for i in reread["items"] if i["notificationId"] == notification_id)

    assert acked["acknowledged"] is True
    assert acked["acknowledgedBy"] == "operator-ops-lead"
    assert reread["unacknowledged"] == unacked_before - 1


def test_notification_preferences_survive_restart(db_path: str) -> None:
    before = _client(db_path)
    before.put(
        "/api/v1/operator/shell/notifications/preferences",
        headers=_write("prefs"),
        json={
            "channels": {"inApp": True, "email": False, "push": True},
            "severityFloor": "warning",
            "digest": "daily",
        },
    )

    after = _client(db_path)
    prefs = after.get(
        "/api/v1/operator/shell/notifications/preferences", headers=OPS_HEADERS
    ).json()

    assert prefs["isDefault"] is False
    assert prefs["preferences"]["severityFloor"] == "warning"
    assert prefs["preferences"]["channels"] == {"inApp": True, "email": False, "push": True}


def test_role_workspace_grant_survives_restart_and_still_authorizes(db_path: str) -> None:
    """A governance write must still shape authorization after a restart —
    otherwise a revoked grant would silently come back."""
    before = _client(db_path)
    before.put(
        "/api/v1/operator/shell/admin/roles/expansion-manager/workspaces",
        headers=_write("grant"),
        json={"allowedWorkspaces": ["today"]},
    )

    after = _client(db_path)
    admin = after.get("/api/v1/operator/shell/admin", headers=OPS_HEADERS).json()
    row = next(r for r in admin["roles"] if r["roleId"] == "expansion-manager")
    assert row["overridden"] is True
    assert row["allowedWorkspaces"] == ["today"]

    expansion_headers = {
        "x-subject-id": "operator-expansion-manager",
        "x-roles": "site_reviewer,expansion_user",
        "x-tenant-id": "tenant-a",
    }
    search = after.get("/api/v1/operator/shell/search?q=", headers=expansion_headers).json()
    assert "network" not in {item["workspace"] for item in search["items"]}


def test_settings_survive_restart(db_path: str) -> None:
    before = _client(db_path)
    before.put(
        "/api/v1/operator/shell/settings",
        headers=_write("settings"),
        json={"values": {"density": "compact", "locale": "en-US"}},
    )

    after = _client(db_path)
    settings = after.get("/api/v1/operator/shell/settings", headers=OPS_HEADERS).json()

    assert settings["isDefault"] is False
    assert settings["values"]["density"] == "compact"
    assert settings["values"]["locale"] == "en-US"
    assert settings["values"]["timezone"] == "Asia/Taipei", "untouched keys are preserved"


def test_franchisee_acknowledgement_and_reports_survive_restart(db_path: str) -> None:
    before = _client(db_path)
    view = before.get("/api/v1/operator/shell/franchisee", headers=FRANCHISEE_HEADERS).json()
    notification_id = view["notifications"][0]["notificationId"]
    before.post(
        "/api/v1/operator/shell/franchisee/acknowledgement",
        headers=_write("fr-ack", FRANCHISEE_HEADERS),
        json={"notificationId": notification_id},
    )
    before.post(
        "/api/v1/operator/shell/franchisee/reports",
        headers=_write("fr-report", FRANCHISEE_HEADERS),
        json={"category": "equipment", "message": "冷藏櫃溫度異常"},
    )

    after = _client(db_path)
    reread = after.get("/api/v1/operator/shell/franchisee", headers=FRANCHISEE_HEADERS).json()

    assert reread["notifications"][0]["acknowledged"] is True
    assert [row["message"] for row in reread["reports"]] == ["冷藏櫃溫度異常"]
    assert reread["reports"][0]["status"] == "received"


def test_memory_mode_still_works_without_a_document_store() -> None:
    """The durable repository is optional; the default app must still serve."""
    client = TestClient(create_app())
    task_id = client.get("/api/v1/operator/shell/tasks", headers=OPS_HEADERS).json()["items"][0][
        "taskId"
    ]

    response = client.post(
        f"/api/v1/operator/shell/tasks/{task_id}/assignment",
        headers=_write("memory"),
        json={"assigneeId": "operator-cs-lead"},
    )

    assert response.status_code == 200
    assert (
        client.get(f"/api/v1/operator/shell/tasks?taskId={task_id}", headers=OPS_HEADERS).json()[
            "items"
        ][0]["assigneeId"]
        == "operator-cs-lead"
    )


# ----------------------------------------------------------------------
# Franchisee report -> platform audit log (DEV-FIX-3D91FA505048AE14)
# ----------------------------------------------------------------------

REPORTS = "/api/v1/operator/shell/franchisee/reports"
REPORT_EVENT = "operator.shell.franchisee.report"
REPORT_TEXT = "冷藏櫃溫度異常，聯絡電話 0900-000-000"


def _events(client: TestClient, correlation_id: str, headers=FRANCHISEE_HEADERS) -> list[dict]:
    response = client.get(
        "/api/v1/audit/events", params={"correlation_id": correlation_id}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert "0900-000-000" not in response.text, "audit readers never see the report text"
    return response.json()["events"]


def _business(events: list[dict]) -> list[dict]:
    return [event for event in events if event["event_type"] == REPORT_EVENT]


def test_franchisee_report_is_one_platform_event_after_restart(db_path: str) -> None:
    headers = _write("fr-audit", FRANCHISEE_HEADERS)
    body = {"category": "equipment", "message": f"  {REPORT_TEXT} "}
    first = _client(db_path).post(REPORTS, headers=headers, json=body)
    assert first.status_code == 200, first.text
    saved = first.json()

    after = _client(db_path)
    replay = after.post(REPORTS, headers=headers, json=body)
    assert replay.json()["idempotentReplay"] is True

    events = _events(after, "corr-fr-audit")
    assert "security.authorization" in {event["event_type"] for event in events}
    [event] = _business(events)
    report_id = saved["report"]["reportId"]
    assert event["event_id"] == saved["auditEvent"]["auditEventId"]
    assert event["occurred_at"] == saved["auditEvent"]["occurredAt"]
    assert (event["actor"], event["action"], event["outcome"]) == (
        "franchisee-001",
        "report",
        "accepted",
    )
    assert event["resource"] == f"operator/shell/franchisee/reports/{report_id}"
    assert event["correlation_id"] == "corr-fr-audit"
    metadata = dict(event["metadata"])
    metadata.pop("audit_delivery_job_type")
    canonical = '{"reason":' + json.dumps(REPORT_TEXT) + "}"
    assert metadata == {
        "tenant_id": "tenant-a",
        "reportId": report_id,
        "storeId": "STORE-001",
        "category": "equipment",
        "reasonDigest": "sha256:" + sha256(canonical.encode()).hexdigest(),
    }
    # The audit view is tenant scoped, so another tenant sees neither event.
    foreign = {**FRANCHISEE_HEADERS, "x-tenant-id": "tenant-b"}
    assert _events(after, "corr-fr-audit", foreign) == []


def test_refused_franchisee_reports_leave_only_security_events(db_path: str) -> None:
    client = _client(db_path)
    blank = client.post(
        REPORTS,
        headers=_write("fr-refused", FRANCHISEE_HEADERS),
        json={"category": "equipment", "message": " "},
    )
    other_store = client.post(
        REPORTS,
        headers=_write("fr-refused", FRANCHISEE_HEADERS),
        json={"storeId": "STORE-002", "category": "equipment", "message": REPORT_TEXT},
    )
    assert (blank.status_code, other_store.status_code) == (422, 403)
    events = _events(client, "corr-fr-refused")
    assert events and _business(events) == []


def test_concurrent_same_key_reports_write_one_platform_event(db_path: str) -> None:
    clients = [_client(db_path), _client(db_path)]
    headers = _write("fr-race", FRANCHISEE_HEADERS)
    body = {"category": "equipment", "message": REPORT_TEXT}
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda c: c.post(REPORTS, headers=headers, json=body), clients))
    assert [reply.status_code for reply in replies] == [200, 200]
    assert sorted(reply.json()["idempotentReplay"] for reply in replies) == [False, True]
    assert len({reply.json()["report"]["reportId"] for reply in replies}) == 1
    assert len(_business(_events(_client(db_path), "corr-fr-race"))) == 1


@pytest.fixture
def owned(db_path: str):
    """The report owner over one tenant partition, wired as the live router does."""
    bundle = _durable_bundle(db_path)
    store = TenantScopedDocumentStore(SqliteDocumentStore(bundle.engine), "tenant-a")

    def service(**overrides) -> ShellService:
        wiring = {"audit_log": bundle.audit_log, "job_queue": bundle.job_queue, **overrides}
        return ShellService(repository=DurableShellRepository(store, **wiring))

    try:
        yield SimpleNamespace(bundle=bundle, store=store, service=service)
    finally:
        bundle.engine.close()


def _report(service: ShellService, **overrides):
    return service.franchisee_report(
        **{
            "category": "equipment",
            "message": REPORT_TEXT,
            "subject_id": "franchisee-001",
            "store_id": "STORE-001",
            "tenant_id": "tenant-a",
            "correlation_id": "corr-owned",
            "idempotency_key": "idem-owned",
            **overrides,
        }
    )


def _saved(owned) -> tuple[int, int, int, int, int]:
    repository = DurableShellRepository(owned.store)
    return (
        len(repository.list_records(FRANCHISEE_REPORTS)),
        len(repository.list_records(AUDIT_EVENTS)),
        len(repository.list_idempotency_records()),
        len(owned.bundle.audit_log.list_events()),
        len(owned.store.list_all(DELIVERY_COLLECTION)),
    )


def test_platform_audit_failure_rolls_back_and_the_retry_writes_once(owned, monkeypatch) -> None:
    with monkeypatch.context() as broken:
        original = DurableAuditLog._append

        def append_then_fail(self, event):
            original(self, event)
            raise RuntimeError("injected platform audit failure")

        broken.setattr(DurableAuditLog, "_append", append_then_fail)
        with pytest.raises(RuntimeError, match="injected platform audit failure"):
            _report(owned.service())
    assert _saved(owned) == (0, 0, 0, 0, 0)

    assert _report(owned.service())["idempotentReplay"] is False
    assert _report(owned.service())["idempotentReplay"] is True
    assert _saved(owned) == (1, 1, 1, 1, 1)


def test_report_without_a_wired_queue_shares_the_worker_queue_table(owned) -> None:
    event_id = _report(owned.service(job_queue=None))["auditEvent"]["auditEventId"]
    job = owned.bundle.job_queue.get_by_idempotency_key(f"durable-audit:tenant-a:{event_id}")
    assert handle_durable_audit_delivery(job, owned.bundle)["record_id"] == event_id
    assert _saved(owned) == (1, 1, 1, 1, 1)


def test_worm_delivery_failure_keeps_the_committed_event_for_retry(owned, monkeypatch) -> None:
    sink = owned.bundle.audit_log._worm_sink
    writes = []
    real_write = type(sink).write_audit_event

    def unavailable(self, event):
        writes.append(event.event_id)
        raise ConnectionError("injected WORM outage")

    with monkeypatch.context() as outage:
        outage.setattr(type(sink), "write_audit_event", unavailable)
        event_id = _report(owned.service())["auditEvent"]["auditEventId"]
        assert writes == [], "the request only commits the delivery intent"
        job = owned.bundle.job_queue.get_by_idempotency_key(f"durable-audit:tenant-a:{event_id}")
        assert job.job_type == DELIVERY_JOB_TYPE
        with pytest.raises(ConnectionError):
            handle_durable_audit_delivery(job, owned.bundle)
        assert writes == [event_id]
    assert owned.store.get(DELIVERY_COLLECTION, event_id)["status"] == "pending"
    assert _saved(owned) == (1, 1, 1, 1, 1)

    assert type(sink).write_audit_event is real_write
    receipt = handle_durable_audit_delivery(job, owned.bundle)
    assert receipt["record_id"] == event_id
    assert owned.store.get(DELIVERY_COLLECTION, event_id)["status"] == "delivered"
    assert owned.bundle.audit_log.verify_chain().ok


def test_report_refuses_an_audit_log_outside_its_transaction(owned, tmp_path) -> None:
    other = _durable_bundle(str(tmp_path / "other.sqlite3"))
    try:
        for wiring in (
            {"audit_log": InMemoryAuditLog()},
            {"audit_log": other.audit_log},
            {"job_queue": other.job_queue},
        ):
            with pytest.raises(OperatorLiveRepositoryError):
                _report(owned.service(**wiring))
        assert other.audit_log.list_events() == []
    finally:
        other.engine.close()
    with pytest.raises(OperatorLiveRepositoryError):
        _report(owned.service(), tenant_id="tenant-b")
    with pytest.raises(ShellForbidden):
        _report(ShellService(), tenant_id=None)
    assert _saved(owned) == (0, 0, 0, 0, 0)


@pytest.mark.requires_live_env
@pytest.mark.requires_postgis
def test_postgresql_concurrent_reports_commit_one_event_and_roll_back_together(
    intake_blank_db, monkeypatch, tmp_path
) -> None:
    from shared.infrastructure.persistence import PostgresDocumentStore
    from shared.infrastructure.persistence.assisted_listing_intake import (
        apply_upgrade_to_database,
    )
    from tests.integration.test_intake_registry_calendar_postgresql import _bundle, _upgrade

    _upgrade(intake_blank_db, "head")
    apply_upgrade_to_database(intake_blank_db.url())
    monkeypatch.setenv("ODP_AUDIT_WORM_SINK_URI", (tmp_path / "synthetic-worm").as_uri())
    bundles = [_bundle(intake_blank_db, monkeypatch) for _ in range(2)]

    def owner(bundle) -> SimpleNamespace:
        store = TenantScopedDocumentStore(PostgresDocumentStore(bundle.engine), "tenant-a")
        repository = DurableShellRepository(
            store, audit_log=bundle.audit_log, job_queue=bundle.job_queue
        )
        return SimpleNamespace(
            bundle=bundle, store=store, service=ShellService(repository=repository)
        )

    owners = [owner(bundle) for bundle in bundles]
    try:
        before = _saved(owners[0])
        with monkeypatch.context() as broken:
            broken.setattr(
                DurableShellRepository,
                "record_platform_audit",
                lambda self, event: (_ for _ in ()).throw(RuntimeError("injected failure")),
            )
            with pytest.raises(RuntimeError, match="injected failure"):
                _report(owners[0].service)
        assert _saved(owners[0]) == before

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda item: _report(item.service), owners))
        assert sorted(reply["idempotentReplay"] for reply in replies) == [False, True]
        assert _saved(owners[1]) == tuple(count + 1 for count in before)
        [event] = owners[1].bundle.audit_log.list_events(
            tenant_id="tenant-a", correlation_id="corr-owned"
        )
        assert event.event_id == replies[0]["auditEvent"]["auditEventId"]
        assert owners[1].bundle.audit_log.verify_chain().ok
    finally:
        for bundle in bundles:
            bundle.engine.close()
