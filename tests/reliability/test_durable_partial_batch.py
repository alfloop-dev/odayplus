"""Atomic durable batch execution, rollback, retry, drain, and legacy PARTIAL readback tests.

Authority: ODP-FR-SHARED-001 (2026-12-01 revision under ODP-SHARED001-DURABLE-ATOMIC-261201).

Covers:
1. Durable all-or-nothing commit: all business rows, existing audit events, and terminal
   SUCCEEDED commit together in one SQL unit (engine.transaction()), surviving restart.
2. Same mixed batch contrast: durable batch-listing-intake rolls back all rows on any item
   error without claiming unpersisted rows succeeded, while synchronous POST /api/v1/intake-batches
   (HTTP 207) and POST /api/v1/intake-batches/xlsx/commit preserve per-item results.
3. Transient error / timeout rollback and safe whole-batch retry via ODayWorker retry owner,
   retry exhaustion -> FAILED/DEAD_LETTER, and authorized operator retry without accepting
   unauthorized items.
4. Orthogonality of JobStatus and JobDeliveryState across durable and in-memory queues.
5. Cancellation (pre-execution, during RETRYING, commit-time race), fence loss, pure version
   loss, lease expiration, and mid-batch crash rollback.
6. Historical PARTIAL receipt read-only preservation and pre-cutover in-flight / landed job
   drain guard and inspection (no legacy writer, no silent redo/deletion/tampering).
7. Auth, tenant isolation, multi-axis scope, stable intake IDs, row completeness/stage
   derivation, heartbeat coordination, response masking, and idempotency replay.
8. Legacy write cutover: submission, execution, retry and undecided WORM recovery refuse
   where ``assisted_intake_v1_write`` is active and keep their behavior everywhere else.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from apps.worker.oday_worker.handlers import (
    BATCH_LISTING_INTAKE_EXECUTION_MODE,
    BATCH_LISTING_INTAKE_JOB_TYPE,
    BATCH_LISTING_INTAKE_SOURCE_ID,
    LEGACY_PRE_CUTOVER_DRAIN_CODE,
    _default_batch_listing_item_executor,
    batch_listing_intake_id,
    build_batch_listing_intake_service,
    build_default_registry,
)
from apps.worker.oday_worker.main import ODayWorker
from modules.opsboard.application.network_listings import InMemoryAssistedIntakeRepository
from shared.auth.feature_flags import FeatureFlag, FlagScope, FlagScopeBinding
from shared.infrastructure.persistence.factory import _durable_bundle, _memory_bundle
from shared.infrastructure.persistence.feature_flags import (
    COLLECTION,
    DOCUMENT,
    UnavailableFeatureFlagRegistry,
)
from shared.infrastructure.persistence.job_queue import JobFenceRejectedError
from shared.infrastructure.persistence.job_receipts import (
    DurableJobReceipt,
    ItemError,
    ItemReceipt,
    ItemStatus,
    TenantScopedJobReceiptStore,
    derive_batch_status_and_summary,
)
from shared.jobs.queue import (
    InMemoryJobQueue,
    JobDeliveryState,
    JobRequest,
    JobStatus,
    NonRetryableJobError,
)
from shared.jobs.registry import JobRegistry
from tests.intake_workflow_fixture import SyntheticIntakeWorkflowPolicy


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "test_durable_partial_batch.sqlite3")


def _auth_headers(
    tenant_id: str,
    role: str = "expansion_user",
    subject: str = "exp-mgr",
) -> dict[str, str]:
    return {
        "x-subject-id": subject,
        "x-roles": role,
        "x-tenant-id": tenant_id,
    }


def _sample_mixed_items() -> list[dict[str, Any]]:
    return [
        {
            "item_id": "row-001",
            "address_raw": "台北市信義區松仁路1號",
            "rent_amount": 55000,
            "area_ping": 20.0,
            "floor": "1F",
            "idempotency_key": "mix-01",
        },
        {
            "item_id": "row-002",
            "address_raw": "台北市信義區松仁路2號",
            "rent_amount": 62000,
            "area_ping": 24.0,
            "floor": "1F",
            "idempotency_key": "mix-02",
        },
        {
            "item_id": "row-003",
            "address_raw": "",
            "rent_amount": 58000,
            "area_ping": 22.0,
            "floor": "1F",
            "idempotency_key": "mix-03",
        },
    ]


def _memory_bundle_with_intake_repo():
    from dataclasses import replace

    return replace(_memory_bundle(), operator_intake_repository=InMemoryAssistedIntakeRepository())


# ==============================================================================
# TEST 1: Atomic All-Success Commit & Mixed Batch Contrast (Durable vs 207/XLSX)
# ==============================================================================
@pytest.mark.parametrize("backend", ["memory", "durable"])
def test_1_atomic_all_success_commits_rows_audit_and_succeeded_together(
    db_path: str, backend: str
) -> None:
    """All valid rows, existing audit, and SUCCEEDED terminal status commit together."""
    bundle = _memory_bundle_with_intake_repo() if backend == "memory" else _durable_bundle(db_path)
    tenant_id = "00000000-0000-0000-0000-000000000001"
    headers = _auth_headers(tenant_id, subject="00000000-0000-0000-0000-000000000101")
    try:
        app = create_app(
            job_queue=bundle.job_queue,
            audit_log=bundle.audit_log,
            persistence=bundle,
        )
        client = TestClient(app)
        resp = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "job_type": BATCH_LISTING_INTAKE_JOB_TYPE,
                "payload": {
                    "items": [
                        {"item_id": "row-001", "address_raw": "台北市信義區松仁路1號"},
                        {"item_id": "row-002", "address_raw": "台北市信義區松仁路2號"},
                        {"item_id": "row-003", "address_raw": "台北市信義區松仁路3號"},
                    ]
                },
            },
        )
        assert resp.status_code == 202, resp.text
        job_id = resp.json()["job_id"]

        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        assert worker.run_once() is True

        finished = bundle.job_queue.get(job_id)
        assert finished is not None
        assert finished.status == JobStatus.SUCCEEDED
        assert finished.delivery_state is None
        assert finished.payload["execution_mode"] == BATCH_LISTING_INTAKE_EXECUTION_MODE

        receipt = DurableJobReceipt.from_dict(finished.payload["receipt"])
        assert receipt.execution_mode == BATCH_LISTING_INTAKE_EXECUTION_MODE
        assert receipt.status == "SUCCEEDED"
        assert receipt.summary.total_count == 3
        assert receipt.summary.succeeded_count == 3
        assert receipt.summary.failed_count == 0
        assert all(it.item_status == ItemStatus.SUCCEEDED.value for it in receipt.items)
        assert all(it.attempt == 1 for it in receipt.items)

        repo = (
            bundle.operator_intake_repository_for_tenant(tenant_id)
            if backend == "durable"
            else bundle.operator_intake_repository
        )
        intakes = repo.list_intakes()
        assert len(intakes) == 3
        expected_ids = {
            batch_listing_intake_id(tenant_id, job_id, f"row-00{i}") for i in (1, 2, 3)
        }
        assert {row["id"] for row in intakes} == expected_ids
        assert {it.result_ref for it in receipt.items} == expected_ids
        for row in intakes:
            assert any(
                evt["id"] == f"AUD-INTAKE-BATCH-{row['id']}" for evt in row["auditEvents"]
            )

        completion_audits = [
            evt
            for evt in bundle.audit_log.list_events(tenant_id=tenant_id)
            if evt.event_type == "batch.listing_intake.completed" and evt.job_id == job_id
        ]
        assert len(completion_audits) == 1
        assert completion_audits[0].metadata["succeeded_count"] == 3
    finally:
        if bundle.engine is not None:
            bundle.engine.close()

    if backend == "durable":
        reopened = _durable_bundle(db_path)
        try:
            reloaded = reopened.job_queue.get(job_id)
            assert reloaded is not None and reloaded.status == JobStatus.SUCCEEDED
            assert len(reopened.operator_intake_repository_for_tenant(tenant_id).list_intakes()) == 3
            assert any(
                evt.event_type == "batch.listing_intake.completed" and evt.job_id == job_id
                for evt in reopened.audit_log.list_events(tenant_id=tenant_id)
            )
        finally:
            reopened.engine.close()


@pytest.mark.parametrize("backend", ["memory", "durable"])
def test_1_audit_write_failure_rolls_back_business_rows_and_job_status(
    db_path: str, backend: str
) -> None:
    """If existing audit fails in durable or memory mode, business rows and SUCCEEDED never commit."""
    bundle = _memory_bundle_with_intake_repo() if backend == "memory" else _durable_bundle(db_path)
    tenant_id = "tenant-audit-rollback"
    try:
        record, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant_id,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [
                        {"item_id": "row-1", "address_raw": "台北市大安區1號"},
                        {"item_id": "row-2", "address_raw": "台北市大安區2號"},
                    ],
                },
            ),
            correlation_id="corr-audit-rollback",
        )
        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        repo = (
            bundle.operator_intake_repository_for_tenant(tenant_id)
            if backend == "durable"
            else bundle.operator_intake_repository
        )
        with patch.object(
            bundle.audit_log,
            "record",
            side_effect=RuntimeError("synthetic audit write failure"),
        ):
            assert worker.run_once() is True

        # Business rows, SUCCEEDED status, and SUCCEEDED receipt must NOT commit; worker queued retry
        assert repo.list_intakes() == []
        retried = bundle.job_queue.get(record.job_id)
        assert retried is not None
        assert retried.status == JobStatus.QUEUED
        assert retried.delivery_state == JobDeliveryState.RETRYING
        assert retried.payload["_retry_count"] == 1
        assert retried.payload.get("receipt") is None
        assert not any(
            evt.event_type == "batch.listing_intake.completed" and evt.job_id == record.job_id
            for evt in bundle.audit_log.list_events(tenant_id=tenant_id)
        )

        # Next attempt succeeds cleanly and commits rows + audit + SUCCEEDED together
        assert worker.run_once() is True
        settled = bundle.job_queue.get(record.job_id)
        assert settled is not None and settled.status == JobStatus.SUCCEEDED
        assert settled.delivery_state is None
        assert settled.payload["receipt"]["status"] == "SUCCEEDED"
        assert settled.payload["receipt"]["summary"]["succeeded_count"] == 2
        assert len(repo.list_intakes()) == 2
        completion_events = [
            evt
            for evt in bundle.audit_log.list_events(tenant_id=tenant_id)
            if evt.event_type == "batch.listing_intake.completed" and evt.job_id == record.job_id
        ]
        assert len(completion_events) == 1
    finally:
        if bundle.engine is not None:
            bundle.engine.close()


def test_1_memory_audit_permanent_rejection_and_fence_loss_never_leave_succeeded_or_rows() -> None:
    """In memory mode, permanent audit rejection or commit-time fence loss leaks neither rows nor SUCCEEDED."""
    bundle = _memory_bundle_with_intake_repo()
    tenant_id = "tenant-mem-audit-guard"
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )

    # A. Permanent audit rejection -> FAILED/DEAD_LETTER, 0 rows, no SUCCEEDED receipt, 0 completion audit
    perm_job, _ = bundle.job_queue.enqueue(
        JobRequest(
            job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
            payload={
                "tenant_id": tenant_id,
                "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                "items": [{"item_id": "m-1", "address_raw": "台北市松山區1號"}],
            },
        ),
        correlation_id="corr-mem-audit-perm",
    )
    with patch.object(
        bundle.audit_log,
        "record",
        side_effect=NonRetryableJobError("audit policy rejected"),
    ):
        assert worker.run_once() is True

    perm_after = bundle.job_queue.get(perm_job.job_id)
    assert perm_after is not None
    assert perm_after.status == JobStatus.FAILED
    assert perm_after.delivery_state == JobDeliveryState.DEAD_LETTER
    assert perm_after.payload.get("receipt") is None
    assert bundle.operator_intake_repository.list_intakes() == []
    assert bundle.audit_log.list_events(tenant_id=tenant_id) == []

    # B. Lease moves while audit_log.record runs -> update_status rejects fence, rolls back rows + audit
    fence_job, _ = bundle.job_queue.enqueue(
        JobRequest(
            job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
            payload={
                "tenant_id": tenant_id,
                "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                "items": [{"item_id": "m-2", "address_raw": "台北市松山區2號"}],
            },
        ),
        correlation_id="corr-mem-audit-fence",
    )
    real_record = bundle.audit_log.record

    def record_while_cancelled(event):
        recorded = real_record(event)
        bundle.job_queue.update_status(fence_job.job_id, JobStatus.CANCELLED)
        return recorded

    with patch.object(bundle.audit_log, "record", side_effect=record_while_cancelled):
        assert worker.run_once() is True

    fence_after = bundle.job_queue.get(fence_job.job_id)
    assert fence_after is not None
    assert fence_after.status == JobStatus.CANCELLED
    assert bundle.operator_intake_repository.list_intakes() == []
    assert not any(
        evt.event_type == "batch.listing_intake.completed" and evt.job_id == fence_job.job_id
        for evt in bundle.audit_log.list_events(tenant_id=tenant_id)
    )
    assert bundle.audit_log.verify_chain().ok is True


def test_1_same_mixed_batch_proves_durable_all_or_nothing_vs_sync_207_and_xlsx(
    db_path: str,
) -> None:
    """Same mixed batch: durable worker rolls back all rows; HTTP 207 & XLSX keep per-item results."""
    bundle = _durable_bundle(db_path)
    tenant_id = "00000000-0000-0000-0000-000000000001"
    actor_id = "00000000-0000-0000-0000-000000000101"
    headers = {
        "x-subject-id": actor_id,
        "x-tenant-id": tenant_id,
        "x-roles": "site_reviewer,data_owner,expansion_user",
        "x-operator-role": "expansion-manager",
    }
    mixed_items = _sample_mixed_items()

    try:
        app = create_app(
            job_queue=bundle.job_queue,
            audit_log=bundle.audit_log,
            persistence=bundle,
            assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy(),
        )
        client = TestClient(app)

        # 1. Durable batch worker path: all-or-nothing rollback on mixed batch
        enqueued = client.post(
            "/api/v1/jobs",
            headers=headers,
            json={
                "job_type": BATCH_LISTING_INTAKE_JOB_TYPE,
                "payload": {"items": mixed_items},
            },
        )
        assert enqueued.status_code == 202, enqueued.text
        job_id = enqueued.json()["job_id"]

        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        assert worker.run_once() is True

        finished = bundle.job_queue.get(job_id)
        assert finished is not None
        assert finished.status == JobStatus.FAILED
        assert finished.status != JobStatus.PARTIAL
        assert finished.delivery_state == JobDeliveryState.DEAD_LETTER

        # Zero business rows persisted and zero completion audits recorded
        assert bundle.operator_intake_repository_for_tenant(tenant_id).list_intakes() == []
        assert not any(
            evt.event_type == "batch.listing_intake.completed" and evt.job_id == job_id
            for evt in bundle.audit_log.list_events(tenant_id=tenant_id)
        )

        # Public receipt must never claim rolled-back rows succeeded
        api_job = client.get(f"/api/v1/jobs/{job_id}", headers={**headers, "x-clearance": "RESTRICTED"})
        assert api_job.status_code == 200
        receipt = DurableJobReceipt.from_dict(api_job.json()["payload"]["receipt"])
        assert receipt.execution_mode == BATCH_LISTING_INTAKE_EXECUTION_MODE
        assert receipt.status == "FAILED"
        assert receipt.summary.total_count == 3
        assert receipt.summary.succeeded_count == 0
        assert receipt.summary.failed_count == 3
        assert all(it.item_status == ItemStatus.FAILED.value for it in receipt.items)
        assert all(it.result_ref is None for it in receipt.items)
        assert receipt.items[0].error is not None and receipt.items[0].error.code == "BATCH_ROLLED_BACK"
        assert receipt.items[0].error.retryable is False
        assert receipt.items[1].error is not None and receipt.items[1].error.code == "BATCH_ROLLED_BACK"
        assert receipt.items[2].error is not None and receipt.items[2].error.code == "MISSING_MANDATORY_ADDRESS"
        assert receipt.items[2].error.retryable is False

        # Permanent error batch cannot be retried
        retry_resp = client.post(
            f"/api/v1/jobs/{job_id}/retries",
            headers=headers,
            json={"retry_scope": "FAILED_ONLY"},
        )
        assert retry_resp.status_code == 400
        assert retry_resp.json()["detail"]["code"] == "NO_RETRYABLE_ITEMS"

        # 2. Synchronous HTTP 207 path on the EXACT same mixed rows keeps per-item results
        sync_rows = [
            {
                "address_raw": row["address_raw"],
                "rent_amount": row["rent_amount"],
                "area_ping": row["area_ping"],
                "floor": row["floor"],
            }
            for row in mixed_items
        ]
        batch_207 = client.post(
            "/api/v1/intake-batches",
            headers={**headers, "Idempotency-Key": "sync-207-mixed-contrast-001"},
            json={
                "batch_id": str(uuid4()),
                "method": "MANUAL",
                "scope": {"tenant_id": tenant_id},
                "rows": sync_rows,
            },
        )
        assert batch_207.status_code == 207, batch_207.text
        body_207 = batch_207.json()
        assert body_207["accepted_count"] == 2
        assert body_207["rejected_count"] == 1

        # 3. Synchronous XLSX commit path on the EXACT same mixed rows keeps per-item results
        xlsx_resp = client.post(
            "/api/v1/intake-batches/xlsx/commit",
            headers={**headers, "Idempotency-Key": "sync-xlsx-mixed-contrast-001"},
            json={
                "batch_id": f"xlsx-mixed-{uuid4().hex[:8]}",
                "scope": {"tenant_id": tenant_id},
                "rows": sync_rows,
            },
        )
        assert xlsx_resp.status_code == 202, xlsx_resp.text
        body_xlsx = xlsx_resp.json()
        assert body_xlsx["accepted_count"] == 2
        assert body_xlsx["rejected_count"] == 1
        assert len(body_xlsx["intake_ids"]) == 2
    finally:
        bundle.engine.close()


# ==============================================================================
# TEST 2: Whole-Batch Transient Failure / Timeout Rollback & Safe Retry
# ==============================================================================
@pytest.mark.parametrize("backend", ["memory", "durable"])
@pytest.mark.parametrize("fault_kind", ["item_error", "timeout_exception"])
def test_2_transient_failure_rolls_back_and_retries_whole_batch_safely(
    db_path: str, backend: str, fault_kind: str
) -> None:
    """Transient failure rolls back all rows, enters RETRYING, and commits atomically on retry."""
    bundle = _memory_bundle_with_intake_repo() if backend == "memory" else _durable_bundle(db_path)
    tenant_id = "tenant-retry-atomic"
    try:
        items_payload = [
            {"item_id": "row-001", "address_raw": "台北市信義區松仁路1號"},
            {"item_id": "row-002", "address_raw": "台北市信義區松仁路2號"},
            {"item_id": "row-003", "address_raw": "台北市信義區松仁路3號"},
        ]
        record, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant_id,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": items_payload,
                },
                idempotency_key=f"idemp-transient-{backend}-{fault_kind}",
            ),
            correlation_id="corr-transient",
        )

        calls: list[str] = []
        failed_once = False

        def transient_executor(item, tenant, p, **ctx):
            nonlocal failed_once
            calls.append(item["item_id"])
            if item["item_id"] == "row-003" and not failed_once:
                failed_once = True
                if fault_kind == "timeout_exception":
                    raise TimeoutError("synthetic upstream timeout")
                return None, ItemError(
                    code="GEOCODING_UPSTREAM_TIMEOUT",
                    message="Geocoding service timed out",
                    retryable=True,
                )
            return _default_batch_listing_item_executor(item, tenant, p, **ctx)

        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        repo = (
            bundle.operator_intake_repository_for_tenant(tenant_id)
            if backend == "durable"
            else bundle.operator_intake_repository
        )

        with patch(
            "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
            side_effect=transient_executor,
        ):
            # Attempt 1: rows 1 and 2 write inside transaction, row 3 fails -> all roll back
            assert worker.run_once() is True
            assert repo.list_intakes() == []
            retrying = bundle.job_queue.get(record.job_id)
            assert retrying is not None
            assert retrying.status == JobStatus.QUEUED
            assert retrying.delivery_state == JobDeliveryState.RETRYING
            assert retrying.payload["_retry_count"] == 1
            retrying_receipt = DurableJobReceipt.from_dict(retrying.payload["receipt"])
            assert retrying_receipt.summary.succeeded_count == 0
            assert all(it.result_ref is None for it in retrying_receipt.items)
            assert all(it.item_status != ItemStatus.SUCCEEDED.value for it in retrying_receipt.items)

            # Attempt 2: whole batch runs fresh and commits atomically
            assert worker.run_once() is True

        assert calls == ["row-001", "row-002", "row-003", "row-001", "row-002", "row-003"]
        settled = bundle.job_queue.get(record.job_id)
        assert settled is not None
        assert settled.status == JobStatus.SUCCEEDED
        assert settled.delivery_state is None
        final_receipt = DurableJobReceipt.from_dict(settled.payload["receipt"])
        assert final_receipt.summary.succeeded_count == 3
        assert final_receipt.summary.failed_count == 0
        assert all(it.attempt == 2 for it in final_receipt.items)

        intakes = repo.list_intakes()
        assert len(intakes) == 3
        expected_ids = {
            batch_listing_intake_id(tenant_id, record.job_id, f"row-00{i}") for i in (1, 2, 3)
        }
        assert {row["id"] for row in intakes} == expected_ids
        assert {it.result_ref for it in final_receipt.items} == expected_ids
    finally:
        if bundle.engine is not None:
            bundle.engine.close()


def test_2_dead_letter_exhaustion_and_authorized_api_retry_rejects_unauthorized_items(
    db_path: str,
) -> None:
    """Exhausted transient batch lands in FAILED/DEAD_LETTER; API retry enforces scope/auth."""
    bundle = _durable_bundle(db_path)
    tenant_id = "00000000-0000-0000-0000-000000000001"
    headers_authorized = {
        "x-subject-id": "00000000-0000-0000-0000-000000000101",
        "x-roles": "expansion_user",
        "x-tenant-id": tenant_id,
        "x-heat-zone-ids": "HZ-A",
    }
    headers_revoked_scope = {
        "x-subject-id": "00000000-0000-0000-0000-000000000101",
        "x-roles": "expansion_user",
        "x-tenant-id": tenant_id,
        "x-heat-zone-ids": "HZ-B",
    }
    headers_other_staff = {
        "x-subject-id": "00000000-0000-0000-0000-000000000102",
        "x-roles": "expansion_user",
        "x-tenant-id": tenant_id,
        "x-heat-zone-ids": "HZ-A",
    }
    try:
        app = create_app(
            job_queue=bundle.job_queue,
            audit_log=bundle.audit_log,
            persistence=bundle,
        )
        client = TestClient(app)
        resp = client.post(
            "/api/v1/jobs",
            headers=headers_authorized,
            json={
                "job_type": BATCH_LISTING_INTAKE_JOB_TYPE,
                "payload": {
                    "items": [
                        {"item_id": "row-1", "address_raw": "台北市大安區1號", "heatZoneId": "HZ-A"},
                        {"item_id": "row-2", "address_raw": "台北市大安區2號", "heatZoneId": "HZ-A"},
                    ]
                },
            },
        )
        assert resp.status_code == 202, resp.text
        job_id = resp.json()["job_id"]

        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )

        def always_timeout(item, tenant, p, **ctx):
            if item["item_id"] == "row-2":
                raise TimeoutError("persistent transient timeout")
            return _default_batch_listing_item_executor(item, tenant, p, **ctx)

        with patch(
            "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
            side_effect=always_timeout,
        ):
            for _ in range(4):
                assert worker.run_once() is True

        dead = bundle.job_queue.get(job_id)
        assert dead is not None
        assert dead.status == JobStatus.FAILED
        assert dead.delivery_state == JobDeliveryState.DEAD_LETTER
        assert bundle.operator_intake_repository_for_tenant(tenant_id).list_intakes() == []
        dead_receipt = DurableJobReceipt.from_dict(dead.payload["receipt"])
        assert dead_receipt.summary.succeeded_count == 0
        assert all(it.result_ref is None for it in dead_receipt.items)
        assert all(it.error is not None and it.error.retryable is True for it in dead_receipt.items)

        # Unauthorized retries must be refused without changing job state
        assert client.post(f"/api/v1/jobs/{job_id}/retries").status_code == 401
        assert client.post(
            f"/api/v1/jobs/{job_id}/retries",
            headers=_auth_headers(tenant_id, role="auditor", subject="auditor-1"),
        ).status_code == 403
        assert client.post(
            f"/api/v1/jobs/{job_id}/retries",
            headers=headers_other_staff,
        ).status_code == 403
        revoked = client.post(
            f"/api/v1/jobs/{job_id}/retries",
            headers=headers_revoked_scope,
        )
        assert revoked.status_code == 403
        assert revoked.json()["detail"] == "SCOPE_DENIED"
        assert bundle.job_queue.get(job_id).status == JobStatus.FAILED

        # Authorized operator retry resets retry counter and succeeds on next run
        retried = client.post(
            f"/api/v1/jobs/{job_id}/retries",
            headers=headers_authorized,
            json={"retry_scope": "FAILED_ONLY"},
        )
        assert retried.status_code == 202, retried.text
        assert retried.json()["retried_items_count"] == 2
        assert bundle.job_queue.get(job_id).payload.get("_retry_count") is None

        assert worker.run_once() is True
        recovered = bundle.job_queue.get(job_id)
        assert recovered is not None
        assert recovered.status == JobStatus.SUCCEEDED
        assert recovered.delivery_state is None
        assert len(bundle.operator_intake_repository_for_tenant(tenant_id).list_intakes()) == 2
    finally:
        bundle.engine.close()


# ==============================================================================
# TEST 3: Delivery State & Business Outcome Orthogonality
# ==============================================================================
class _TransientProbeError(RuntimeError):
    pass


def test_3_orthogonality_and_delivery_state_clear(db_path: str) -> None:
    """Orthogonality & RETRYING -> PARTIAL/SUCCEEDED/CANCELLED clears delivery_state."""
    for is_durable in (True, False):
        bundle = _durable_bundle(db_path) if is_durable else _memory_bundle()
        try:
            probe_key = f"ortho-probe-{is_durable}"
            registry = JobRegistry()
            registry.register(
                "probe-job",
                lambda job, p: (_ for _ in ()).throw(
                    _TransientProbeError("Transient network timeout")
                ),
            )
            reg_job, _ = bundle.job_queue.enqueue(
                JobRequest(
                    job_type="probe-job",
                    payload={"tenant_id": "tenant-test"},
                    idempotency_key=probe_key,
                ),
                correlation_id="corr-probe",
            )
            worker = ODayWorker(
                persistence=bundle,
                registry=registry,
                heartbeat_interval_seconds=60.0,
            )
            assert worker.run_once() is True

            retrying_job = bundle.job_queue.get(reg_job.job_id)
            assert retrying_job is not None
            assert retrying_job.status == JobStatus.QUEUED
            assert retrying_job.delivery_state == JobDeliveryState.RETRYING

            bundle.job_queue.update_status(
                reg_job.job_id,
                JobStatus.PARTIAL,
                payload={"tenant_id": "tenant-test", "receipt": {"status": "PARTIAL"}},
                delivery_state=None,
            )
            partial_job = bundle.job_queue.get(reg_job.job_id)
            assert partial_job is not None
            assert partial_job.status == JobStatus.PARTIAL
            assert partial_job.delivery_state is None

            app = create_app(
                job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle
            )
            client = TestClient(app)
            api_resp = client.get(
                f"/jobs/{reg_job.job_id}",
                headers=_auth_headers("tenant-test"),
            )
            assert api_resp.status_code == 200
            assert api_resp.json()["status"] == "partial"
            assert api_resp.json()["delivery_state"] is None

            bundle.job_queue.update_status(
                reg_job.job_id,
                JobStatus.FAILED,
                delivery_state=JobDeliveryState.DEAD_LETTER,
            )
            failed_job = bundle.job_queue.get(reg_job.job_id)
            assert failed_job.status == JobStatus.FAILED
            assert failed_job.delivery_state == JobDeliveryState.DEAD_LETTER
        finally:
            if is_durable and bundle.engine:
                bundle.engine.close()


# ==============================================================================
# TEST 4: Cancellation, Fence Loss, Version Loss, Lease Expiry, Crash Rollback
# ==============================================================================
def test_4_cancellation_pre_execution_and_during_retrying(db_path: str) -> None:
    """Cancellation before execution and during RETRYING (including 1-item batch) leaves 0 rows."""
    bundle = _durable_bundle(db_path)
    tenant = "tenant-cancel-atomic"
    try:
        # 1. Pre-execution cancellation preserves canonical envelope across restart
        pre_rec, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [{"item_id": "row-before-start", "address_raw": "synthetic address"}],
                },
                idempotency_key="synthetic-prestart-idempotency",
            ),
            correlation_id="synthetic-prestart-correlation",
        )
        bundle.job_queue.update_status(pre_rec.job_id, JobStatus.CANCELLED)

        # 2. Single-item batch failing transiently into RETRYING, then cancelled by operator
        retry_rec, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [{"item_id": "solo-row", "address_raw": "台北市大安區1號"}],
                },
                idempotency_key="synthetic-cancel-retrying-solo",
            ),
            correlation_id="corr-cancel-retrying",
        )
        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        with patch(
            "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
            side_effect=TimeoutError("synthetic timeout"),
        ):
            assert worker.run_once() is True

        retrying = bundle.job_queue.get(retry_rec.job_id)
        assert retrying.status == JobStatus.QUEUED
        assert retrying.delivery_state == JobDeliveryState.RETRYING

        bundle.job_queue.update_status(retry_rec.job_id, JobStatus.CANCELLED)
        cancelled = bundle.job_queue.get(retry_rec.job_id)
        assert cancelled.status == JobStatus.CANCELLED
        assert cancelled.delivery_state is None
        cancelled_receipt = DurableJobReceipt.from_dict(cancelled.payload["receipt"])
        assert cancelled_receipt.status == "CANCELLED"
        assert cancelled_receipt.summary.succeeded_count == 0
        assert cancelled_receipt.summary.cancelled_count == 1
        assert cancelled_receipt.items[0].result_ref is None
        assert bundle.operator_intake_repository_for_tenant(tenant).list_intakes() == []
    finally:
        bundle.engine.close()

    reopened = _durable_bundle(db_path)
    try:
        roundtrip = reopened.job_queue.get(pre_rec.job_id)
        raw = roundtrip.payload["receipt"]
        parsed = DurableJobReceipt.from_dict(raw)
        assert raw["job_id"] == pre_rec.job_id
        assert raw["job_type"] == BATCH_LISTING_INTAKE_JOB_TYPE
        assert raw["correlation_id"] == "synthetic-prestart-correlation"
        assert raw["idempotency_key"] == "synthetic-prestart-idempotency"
        assert raw["created_at"] == pre_rec.created_at.isoformat()
        assert parsed.status == "CANCELLED"
        assert parsed.items[0].attempt == 0
        assert parsed.items[0].error.code == "CANCELLED_BEFORE_EXECUTION"
    finally:
        reopened.engine.close()


def test_4_crash_mid_batch_rolls_back_all_writes_and_reclaim_succeeds(db_path: str) -> None:
    """Process crash mid-batch rolls back row 1; fresh worker reclaims and commits both rows."""
    bundle = _durable_bundle(db_path)
    tenant = "tenant-crash-rollback"
    try:
        record, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [
                        {"item_id": "row-a", "address_raw": "台北市大安區新生南路一段1號"},
                        {"item_id": "row-b", "address_raw": "台北市大安區新生南路一段2號"},
                    ],
                },
                idempotency_key="idemp-crash-atomic",
            ),
            correlation_id="corr-crash-atomic",
        )

        def crashing_executor(item, t, p, **ctx):
            if item["item_id"] == "row-b":
                raise KeyboardInterrupt("Simulated process crash after row-a write")
            return _default_batch_listing_item_executor(item, t, p, **ctx)

        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        with patch(
            "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
            side_effect=crashing_executor,
        ):
            with pytest.raises(KeyboardInterrupt):
                worker.run_once()

        # Row-a MUST have been rolled back by engine.transaction()!
        assert bundle.operator_intake_repository_for_tenant(tenant).list_intakes() == []
        # Expire lease so a restarted worker reclaims it
        bundle.engine.execute(
            "UPDATE durable_jobs SET lease_expires_at = ? WHERE job_id = ?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), record.job_id),
        )
    finally:
        bundle.engine.close()

    reopened = _durable_bundle(db_path)
    try:
        worker2 = ODayWorker(
            persistence=reopened,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        assert worker2.run_once() is True
        settled = reopened.job_queue.get(record.job_id)
        assert settled is not None and settled.status == JobStatus.SUCCEEDED
        assert len(reopened.operator_intake_repository_for_tenant(tenant).list_intakes()) == 2
    finally:
        reopened.engine.close()


@pytest.mark.parametrize("loss_mode", ["fence_loss", "version_loss", "cancelled", "lease_expired"])
def test_4_fence_version_cancel_and_expiry_roll_back_business_writes(
    db_path: str, loss_mode: str
) -> None:
    """Any ownership/fence/version/cancel/lease loss before commit rolls back all business rows."""
    bundle = _durable_bundle(db_path)
    tenant = f"tenant-loss-{loss_mode}"
    try:
        record, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [
                        {"item_id": "row-1", "address_raw": "台北市大安區1號"},
                        {"item_id": "row-2", "address_raw": "台北市大安區2號"},
                    ],
                },
            ),
            correlation_id=f"corr-{loss_mode}",
        )
        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        stale_recorded: list[str] = []
        orig_update = bundle.job_queue.update_status
        orig_get = bundle.job_queue.get
        get_count = 0

        def simulated_loss_update(job_id, status, *args, **kwargs):
            if status == JobStatus.SUCCEEDED:
                if loss_mode == "fence_loss":
                    raise JobFenceRejectedError("simulated fence token moved")
                if loss_mode == "version_loss":
                    raise JobFenceRejectedError("simulated version mismatch")
                if loss_mode == "cancelled":
                    raise JobFenceRejectedError("simulated cancelled before commit")
            return orig_update(job_id, status, *args, **kwargs)

        def simulated_expired_get(job_id):
            nonlocal get_count
            rec = orig_get(job_id)
            if loss_mode == "lease_expired" and rec is not None and rec.status == JobStatus.RUNNING:
                get_count += 1
                if get_count >= 2:
                    from dataclasses import replace

                    return replace(rec, lease_expires_at=datetime.now(UTC) - timedelta(seconds=5))
            return rec

        with patch.object(
            bundle.job_queue, "update_status", side_effect=simulated_loss_update
        ), patch.object(
            bundle.job_queue, "get", side_effect=simulated_expired_get
        ), patch.object(
            worker,
            "_record_stale_worker",
            side_effect=lambda j, e: stale_recorded.append(str(e)),
        ):
            assert worker.run_once() is True

        # Every single business write from the attempt MUST be rolled back!
        assert bundle.operator_intake_repository_for_tenant(tenant).list_intakes() == []
        assert not any(
            evt.event_type == "batch.listing_intake.completed" and evt.job_id == record.job_id
            for evt in bundle.audit_log.list_events(tenant_id=tenant)
        )
        # Worker must record stale worker and must NOT overwrite the job into RETRYING/FAILED
        assert len(stale_recorded) == 1
        after = bundle.job_queue.get(record.job_id)
        assert after is not None and after.status == JobStatus.RUNNING
    finally:
        bundle.engine.close()


def _enqueue_memory_atomic_batch(bundle, tenant_id: str, prefix: str):
    record, _ = bundle.job_queue.enqueue(
        JobRequest(
            job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
            payload={
                "tenant_id": tenant_id,
                "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                "items": [
                    {"item_id": f"{prefix}-1", "address_raw": f"台北市中山區{prefix}1號"},
                    {"item_id": f"{prefix}-2", "address_raw": f"台北市中山區{prefix}2號"},
                ],
            },
        ),
        correlation_id=f"corr-{prefix}",
    )
    expected_ids = {
        batch_listing_intake_id(tenant_id, record.job_id, f"{prefix}-1"),
        batch_listing_intake_id(tenant_id, record.job_id, f"{prefix}-2"),
    }
    return record, expected_ids


def _completion_audits(bundle) -> list[Any]:
    return [
        evt
        for evt in bundle.audit_log.list_events()
        if evt.event_type == "batch.listing_intake.completed"
    ]


def test_4_memory_two_worker_cancel_rolls_back_only_own_rows_and_keeps_other_tenant() -> None:
    """Two ODayWorkers share one memory bundle; cancelling one job never undoes the other.

    Job A (tenant A) has written all of its rows when worker B runs job B (tenant B)
    to SUCCEEDED; A is then cancelled through the queue. A's commit check must
    reject, remove only A's own rows and record no completion audit, while B's
    rows, receipt and audit chain stay intact.
    """
    import threading

    bundle = _memory_bundle_with_intake_repo()
    registry = build_default_registry()
    worker_a = ODayWorker(persistence=bundle, registry=registry, heartbeat_interval_seconds=60.0)
    worker_b = ODayWorker(persistence=bundle, registry=registry, heartbeat_interval_seconds=60.0)
    job_a, ids_a = _enqueue_memory_atomic_batch(bundle, "tenant-two-worker-a", "ta")
    job_b, ids_b = _enqueue_memory_atomic_batch(bundle, "tenant-two-worker-b", "tb")

    a_rows_written = threading.Event()
    release_a = threading.Event()
    real_executor = _default_batch_listing_item_executor

    def pause_after_a_rows(item, tenant_id, persistence, **ctx):
        result = real_executor(item, tenant_id, persistence, **ctx)
        if ctx["job_id"] == job_a.job_id and ctx["item_id"] == "ta-2":
            a_rows_written.set()
            assert release_a.wait(10.0)
        return result

    failures: list[BaseException] = []

    def run_a() -> None:
        try:
            assert worker_a.run_once() is True
        except BaseException as exc:  # pragma: no cover - surfaced below
            failures.append(exc)

    with patch(
        "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
        side_effect=pause_after_a_rows,
    ):
        thread_a = threading.Thread(target=run_a)
        thread_a.start()
        assert a_rows_written.wait(10.0)
        assert ids_a <= set(bundle.operator_intake_repository.intakes)

        assert worker_b.run_once() is True
        assert bundle.job_queue.get(job_b.job_id).status == JobStatus.SUCCEEDED

        bundle.job_queue.update_status(
            job_a.job_id, JobStatus.CANCELLED, expected_status=JobStatus.RUNNING
        )
        release_a.set()
        thread_a.join(10.0)
    assert not thread_a.is_alive()
    assert failures == []

    after_a = bundle.job_queue.get(job_a.job_id)
    after_b = bundle.job_queue.get(job_b.job_id)
    assert after_a.status == JobStatus.CANCELLED
    assert (after_a.payload.get("receipt") or {}).get("status") != "SUCCEEDED"
    assert after_b.status == JobStatus.SUCCEEDED
    assert after_b.payload["receipt"]["status"] == "SUCCEEDED"
    assert {item["result_ref"] for item in after_b.payload["receipt"]["items"]} == ids_b
    assert set(bundle.operator_intake_repository.intakes) == ids_b
    assert [evt.job_id for evt in _completion_audits(bundle)] == [job_b.job_id]
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_two_worker_commit_section_excludes_interleaving_after_audit() -> None:
    """Pausing A right after its completion audit holds back B's claim and A's cancel.

    The in-memory completion audit and SUCCEEDED transition are one queue commit
    section, so neither another worker's whole run nor a cancel can land between
    them: B and the cancel wait, A commits, the cancel is rejected as no longer
    RUNNING, and B then succeeds with its own rows, the audit chain intact.
    """
    import threading

    bundle = _memory_bundle_with_intake_repo()
    registry = build_default_registry()
    worker_a = ODayWorker(persistence=bundle, registry=registry, heartbeat_interval_seconds=60.0)
    worker_b = ODayWorker(persistence=bundle, registry=registry, heartbeat_interval_seconds=60.0)
    job_a, ids_a = _enqueue_memory_atomic_batch(bundle, "tenant-commit-section-a", "ca")
    job_b, ids_b = _enqueue_memory_atomic_batch(bundle, "tenant-commit-section-b", "cb")

    a_audited = threading.Event()
    release_a = threading.Event()
    real_record = bundle.audit_log.record

    def pause_after_a_completion_audit(event):
        recorded = real_record(event)
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job_a.job_id:
            a_audited.set()
            assert release_a.wait(10.0)
        return recorded

    failures: list[BaseException] = []
    cancel_outcome: list[BaseException | None] = []

    def run(worker) -> None:
        try:
            assert worker.run_once() is True
        except BaseException as exc:  # pragma: no cover - surfaced below
            failures.append(exc)

    def cancel_a() -> None:
        try:
            bundle.job_queue.update_status(
                job_a.job_id, JobStatus.CANCELLED, expected_status=JobStatus.RUNNING
            )
            cancel_outcome.append(None)
        except BaseException as exc:
            cancel_outcome.append(exc)

    with patch.object(bundle.audit_log, "record", side_effect=pause_after_a_completion_audit):
        thread_a = threading.Thread(target=run, args=(worker_a,))
        thread_a.start()
        assert a_audited.wait(10.0)
        thread_b = threading.Thread(target=run, args=(worker_b,))
        thread_cancel = threading.Thread(target=cancel_a)
        thread_b.start()
        thread_cancel.start()
        thread_b.join(0.5)
        thread_cancel.join(0.5)
        # Both wait on A's commit section: no B rows, no cancel yet.
        assert thread_b.is_alive()
        assert thread_cancel.is_alive()
        assert not (ids_b & set(bundle.operator_intake_repository.intakes))
        release_a.set()
        for thread in (thread_a, thread_b, thread_cancel):
            thread.join(10.0)
            assert not thread.is_alive()
    assert failures == []
    assert len(cancel_outcome) == 1
    assert isinstance(cancel_outcome[0], JobFenceRejectedError)

    after_a = bundle.job_queue.get(job_a.job_id)
    after_b = bundle.job_queue.get(job_b.job_id)
    assert after_a.status == JobStatus.SUCCEEDED
    assert after_b.status == JobStatus.SUCCEEDED
    assert set(bundle.operator_intake_repository.intakes) == ids_a | ids_b
    assert [evt.job_id for evt in _completion_audits(bundle)] == [job_a.job_id, job_b.job_id]
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_real_lease_expiry_after_completion_audit_publishes_nothing_and_keeps_api_audit(
    tmp_path,
) -> None:
    """A real 45s lease expiry after the completion audit never leaves a success audit.

    The formal ODayWorker.run_once runs on the memory bundle with a real local
    WORM sink. Right after the completion audit is recorded, another thread
    records an ordinary denied ``job.enqueue`` audit for another tenant through
    the same real ``InMemoryAuditLog.record``, and the worker then sits past
    its actual 45s lease. No clock, status or fence is changed. The worker must
    reject the expired lease, roll back its rows, and leave neither the
    completion audit in the chain nor its WORM object, while the API thread's
    event lands after it with a valid chain. A later run reclaims the expired
    lease and commits rows, SUCCEEDED and a published completion audit.
    """
    import threading
    import time
    from dataclasses import replace

    from shared.audit import AuditEvent
    from shared.audit.worm import LocalAppendOnlyWormSink

    worm_sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(
        _memory_bundle(worm_sink=worm_sink),
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )
    job, ids = _enqueue_memory_atomic_batch(bundle, "tenant-real-lease-expiry", "le")
    real_record = bundle.audit_log.record
    api_event = AuditEvent(
        event_type="job.enqueue",
        actor="system",
        action="enqueue",
        resource="job/synthetic-generic",
        outcome="denied",
        correlation_id="corr-other-tenant-denied",
        metadata={"tenant_id": "tenant-other-api", "status_code": 404},
    )
    api_done = threading.Event()
    api_failures: list[BaseException] = []

    def api_request() -> None:
        try:
            real_record(api_event)
        except BaseException as exc:  # pragma: no cover - surfaced below
            api_failures.append(exc)
        finally:
            api_done.set()

    completion_events: list[Any] = []
    api_thread = threading.Thread(target=api_request)

    def outlive_lease_after_completion_audit(event):
        recorded = real_record(event)
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job.job_id:
            completion_events.append(event)
            api_thread.start()
            # The independent API write waits for the commit section.
            assert not api_done.wait(0.5)
            lease_expires_at = bundle.job_queue.get(job.job_id).lease_expires_at
            assert lease_expires_at is not None
            while datetime.now(UTC) <= lease_expires_at:
                time.sleep(0.25)
        return recorded

    with patch.object(bundle.audit_log, "record", side_effect=outlive_lease_after_completion_audit):
        assert worker.run_once() is True
    api_thread.join(10.0)
    assert not api_thread.is_alive()
    assert api_failures == []
    assert len(completion_events) == 1

    after = bundle.job_queue.get(job.job_id)
    assert after.status == JobStatus.RUNNING
    assert (after.payload.get("receipt") or {}).get("status") != "SUCCEEDED"
    assert bundle.operator_intake_repository.list_intakes() == []
    assert _completion_audits(bundle) == []
    assert worm_sink.lookup_audit_event(completion_events[0]) is None
    events = bundle.audit_log.list_events()
    assert [evt.event_id for evt in events] == [api_event.event_id]
    assert [evt.sequence for evt in events] == [1]
    assert worm_sink.lookup_audit_event(api_event) is not None
    assert bundle.audit_log.verify_chain().ok is True

    # The original retry owner reclaims the expired lease and commits once.
    assert worker.run_once() is True
    final = bundle.job_queue.get(job.job_id)
    assert final.status == JobStatus.SUCCEEDED
    assert set(bundle.operator_intake_repository.intakes) == ids
    completed = _completion_audits(bundle)
    assert [evt.job_id for evt in completed] == [job.job_id]
    assert worm_sink.lookup_audit_event(completed[0]) is not None
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_configured_worm_failure_rolls_back_and_retries_without_publishing_success(
    tmp_path,
) -> None:
    """When configured WORM fails on memory completion, roll back job/rows/audit and retry.

    Uses the existing ``_memory_bundle(worm_sink=...)`` factory, formal
    ``ODayWorker.run_once``, real ``LocalAppendOnlyWormSink``, and two-item
    batch. When the configured sink transiently rejects the completion audit
    with ``AuditWormSinkError`` before persisting it, the attempt must not
    publish ``SUCCEEDED``, must roll back only this job's intakes and the
    uncommitted completion audit (preserving other tenants' data and concurrent
    API audit events), and must enter the original ``QUEUED``/``RETRYING`` retry
    path. Once the sink recovers, the next run commits rows, ``SUCCEEDED``,
    chain entry and WORM object together. Repeated failures exhaust to
    ``FAILED``/``DEAD_LETTER`` without leaking rows or audits.
    """
    import threading
    from dataclasses import replace

    from shared.audit import AuditEvent
    from shared.audit.worm import AuditWormSinkError, LocalAppendOnlyWormSink

    worm_sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(
        _memory_bundle(worm_sink=worm_sink),
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )

    # Seed another tenant's already-committed batch so rollback scope stays per-job.
    other_job, other_ids = _enqueue_memory_atomic_batch(bundle, "tenant-worm-other", "wo")
    assert worker.run_once() is True
    assert bundle.job_queue.get(other_job.job_id).status == JobStatus.SUCCEEDED
    assert set(bundle.operator_intake_repository.intakes) == other_ids
    other_completed = [
        evt for evt in _completion_audits(bundle) if evt.job_id == other_job.job_id
    ]
    assert len(other_completed) == 1
    assert worm_sink.lookup_audit_event(other_completed[0]) is not None

    # A. Transient WORM failure on completion -> rollback & RETRYING, concurrent API audit intact.
    job, ids = _enqueue_memory_atomic_batch(bundle, "tenant-worm-transient", "wt")
    api_event = AuditEvent(
        event_type="job.enqueue",
        actor="system",
        action="enqueue",
        resource="job/synthetic-generic",
        outcome="denied",
        correlation_id="corr-worm-concurrent-api",
        metadata={"tenant_id": "tenant-worm-api", "status_code": 404},
    )
    api_done = threading.Event()
    api_failures: list[BaseException] = []
    real_record = bundle.audit_log.record

    def record_api_event() -> None:
        try:
            real_record(api_event)
        except BaseException as exc:  # pragma: no cover - surfaced below
            api_failures.append(exc)
        finally:
            api_done.set()

    api_thread = threading.Thread(target=record_api_event)
    failed_events: list[Any] = []
    real_write = worm_sink.write_audit_event
    fail_once = True

    def fail_completion_once(event):
        nonlocal fail_once
        if (
            fail_once
            and event.event_type == "batch.listing_intake.completed"
            and event.job_id == job.job_id
        ):
            fail_once = False
            failed_events.append(event)
            api_thread.start()
            # Concurrent API audit must wait until the commit section rolls back.
            assert not api_done.wait(0.2)
            raise AuditWormSinkError("simulated transient WORM sink outage")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=fail_completion_once):
        assert worker.run_once() is True
    api_thread.join(10.0)
    assert not api_thread.is_alive()
    assert api_failures == []
    assert len(failed_events) == 1

    after_fail = bundle.job_queue.get(job.job_id)
    assert after_fail is not None
    assert after_fail.status == JobStatus.QUEUED
    assert after_fail.delivery_state == JobDeliveryState.RETRYING
    assert after_fail.payload["_retry_count"] == 1
    assert after_fail.payload.get("receipt") is None
    assert set(bundle.operator_intake_repository.intakes) == other_ids
    assert not any(evt.job_id == job.job_id for evt in _completion_audits(bundle))
    assert worm_sink.lookup_audit_event(failed_events[0]) is None
    assert worm_sink.lookup_audit_event(api_event) is not None
    assert api_event.sequence == 2
    assert bundle.audit_log.verify_chain().ok is True

    # Sink recovered: original retry owner re-executes and commits atomically.
    assert worker.run_once() is True
    settled = bundle.job_queue.get(job.job_id)
    assert settled is not None
    assert settled.status == JobStatus.SUCCEEDED
    assert settled.delivery_state is None
    assert settled.payload["receipt"]["status"] == "SUCCEEDED"
    assert settled.payload["receipt"]["summary"]["succeeded_count"] == 2
    assert set(bundle.operator_intake_repository.intakes) == other_ids | ids
    job_completed = [evt for evt in _completion_audits(bundle) if evt.job_id == job.job_id]
    assert len(job_completed) == 1
    assert job_completed[0].sequence == 3
    assert worm_sink.lookup_audit_event(job_completed[0]) is not None
    assert bundle.audit_log.verify_chain().ok is True

    # B. Persistent WORM failure exhausts retries to FAILED/DEAD_LETTER with 0 leaked rows/audits.
    perm_job, perm_ids = _enqueue_memory_atomic_batch(bundle, "tenant-worm-exhaust", "we")
    perm_failed_events: list[Any] = []

    def always_fail_perm(event):
        if (
            event.event_type == "batch.listing_intake.completed"
            and event.job_id == perm_job.job_id
        ):
            perm_failed_events.append(event)
            raise AuditWormSinkError("simulated persistent WORM sink outage")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=always_fail_perm):
        for _ in range(4):
            assert worker.run_once() is True

    dead = bundle.job_queue.get(perm_job.job_id)
    assert dead is not None
    assert dead.status == JobStatus.FAILED
    assert dead.delivery_state == JobDeliveryState.DEAD_LETTER
    dead_receipt = dead.payload.get("receipt")
    assert isinstance(dead_receipt, dict)
    assert dead_receipt["status"] == "FAILED"
    assert dead_receipt["summary"]["succeeded_count"] == 0
    assert dead_receipt["summary"]["failed_count"] == 2
    assert all(
        it["item_status"] == "FAILED"
        and it["result_ref"] is None
        and (it.get("error") or {}).get("retryable") is True
        for it in dead_receipt["items"]
    )
    assert len(perm_failed_events) == 4
    assert not (perm_ids & set(bundle.operator_intake_repository.intakes))
    assert set(bundle.operator_intake_repository.intakes) == other_ids | ids
    assert not any(evt.job_id == perm_job.job_id for evt in _completion_audits(bundle))
    assert all(worm_sink.lookup_audit_event(evt) is None for evt in perm_failed_events)
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_worm_lost_response_after_local_write_recovers_exact_event_and_commits(
    tmp_path,
) -> None:
    """When LocalAppendOnlyWormSink persists the event then fails before returning, recover via lookup.

    Reproduces the exact lost-response failure mode on ``_memory_bundle(worm_sink=...)``,
    formal ``ODayWorker.run_once``, and real ``LocalAppendOnlyWormSink``: the completion
    audit is genuinely written to the append-only sink, then ``AuditWormSinkError`` is
    raised before returning. Exact ``lookup_audit_event`` confirms the immutable object
    exists, so the worker keeps the exact ``event_id``/``sequence``/``event_hash``,
    commits ``SUCCEEDED`` + receipt + both intakes without issuing a duplicate write,
    and lets a waiting concurrent API audit land at ``sequence + 1``.
    """
    import threading
    from dataclasses import replace

    from shared.audit import AuditEvent
    from shared.audit.worm import AuditWormSinkError, LocalAppendOnlyWormSink

    worm_sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(
        _memory_bundle(worm_sink=worm_sink),
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )

    other_job, other_ids = _enqueue_memory_atomic_batch(bundle, "tenant-worm-lr-other", "lro")
    assert worker.run_once() is True
    assert bundle.job_queue.get(other_job.job_id).status == JobStatus.SUCCEEDED

    job, ids = _enqueue_memory_atomic_batch(bundle, "tenant-worm-lr-target", "lrt")
    api_event = AuditEvent(
        event_type="job.enqueue",
        actor="system",
        action="enqueue",
        resource="job/synthetic-generic",
        outcome="denied",
        correlation_id="corr-worm-lr-api",
        metadata={"tenant_id": "tenant-worm-lr-api", "status_code": 404},
    )
    api_done = threading.Event()
    api_failures: list[BaseException] = []
    real_record = bundle.audit_log.record

    def record_api_event() -> None:
        try:
            real_record(api_event)
        except BaseException as exc:  # pragma: no cover - surfaced below
            api_failures.append(exc)
        finally:
            api_done.set()

    api_thread = threading.Thread(target=record_api_event)
    written_events: list[Any] = []
    real_write = worm_sink.write_audit_event

    def write_then_lose_response(event):
        if (
            event.event_type == "batch.listing_intake.completed"
            and event.job_id == job.job_id
        ):
            real_write(event)
            written_events.append(event)
            api_thread.start()
            assert not api_done.wait(0.2)
            raise AuditWormSinkError("simulated lost response after immutable local write")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=write_then_lose_response):
        assert worker.run_once() is True
    api_thread.join(10.0)
    assert not api_thread.is_alive()
    assert api_failures == []
    assert len(written_events) == 1

    settled = bundle.job_queue.get(job.job_id)
    assert settled is not None
    assert settled.status == JobStatus.SUCCEEDED
    assert settled.delivery_state is None
    assert settled.payload["receipt"]["status"] == "SUCCEEDED"
    assert settled.payload["receipt"]["summary"]["succeeded_count"] == 2
    assert set(bundle.operator_intake_repository.intakes) == other_ids | ids

    job_completed = [evt for evt in _completion_audits(bundle) if evt.job_id == job.job_id]
    assert len(job_completed) == 1
    assert job_completed[0].event_id == written_events[0].event_id
    assert job_completed[0].sequence == written_events[0].sequence == 2
    assert job_completed[0].previous_hash == written_events[0].previous_hash
    assert job_completed[0].event_hash == written_events[0].event_hash
    assert worm_sink.lookup_audit_event(job_completed[0]) is not None
    assert bundle.audit_log.unresolved_events() == ()

    assert api_event.sequence == 3
    assert api_event.previous_hash == job_completed[0].event_hash
    assert worm_sink.lookup_audit_event(api_event) is not None
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_worm_unresolved_local_readback_withholds_success_and_recovers_exact_event(
    tmp_path,
) -> None:
    """When write fails and local lookup also fails, treat as unresolved (never absent) and recover."""
    from dataclasses import replace

    from shared.audit import AuditEvent
    from shared.audit.worm import AuditWormSinkError, LocalAppendOnlyWormSink

    worm_sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(
        _memory_bundle(worm_sink=worm_sink),
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )

    other_job, other_ids = _enqueue_memory_atomic_batch(bundle, "tenant-unres-other", "uo")
    assert worker.run_once() is True
    assert set(bundle.operator_intake_repository.intakes) == other_ids

    # A. Written to disk, response lost, AND readback temporarily unavailable -> unresolved.
    job_a, ids_a = _enqueue_memory_atomic_batch(bundle, "tenant-unres-a", "ua")
    job_b, ids_b = _enqueue_memory_atomic_batch(bundle, "tenant-unres-b", "ub")
    real_write = worm_sink.write_audit_event
    real_lookup = worm_sink.lookup_audit_event
    captured_a: list[Any] = []

    def write_then_fail_a(event):
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job_a.job_id:
            real_write(event)
            captured_a.append(event)
            raise AuditWormSinkError("simulated lost response after local write")
        return real_write(event)

    def fail_lookup_once(event):
        if event.job_id == job_a.job_id:
            raise AuditWormSinkError("simulated local readback unavailable")
        return real_lookup(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=write_then_fail_a), patch.object(
        worm_sink, "lookup_audit_event", side_effect=fail_lookup_once
    ):
        assert worker.run_once() is True

    assert len(captured_a) == 1
    after_a = bundle.job_queue.get(job_a.job_id)
    assert after_a is not None
    assert after_a.status == JobStatus.QUEUED
    assert after_a.delivery_state == JobDeliveryState.RETRYING
    assert after_a.payload.get("receipt") is None
    assert set(bundle.operator_intake_repository.intakes) == other_ids
    assert not any(evt.job_id == job_a.job_id for evt in _completion_audits(bundle))
    assert bundle.audit_log.verify_chain().ok is True
    unresolved = bundle.audit_log.unresolved_events()
    assert len(unresolved) == 1
    assert unresolved[0].event_id == captured_a[0].event_id
    assert unresolved[0].sequence == captured_a[0].sequence == 2
    assert unresolved[0].event_hash == captured_a[0].event_hash

    # While unresolved, neither an API audit nor another batch job may steal sequence 2.
    api_event = AuditEvent(
        event_type="job.enqueue",
        actor="system",
        action="enqueue",
        resource="job/synthetic-generic",
        outcome="denied",
        correlation_id="corr-unres-api",
        metadata={"tenant_id": "tenant-unres-api", "status_code": 404},
    )
    with pytest.raises(AuditWormSinkError, match="unresolved WORM event"):
        bundle.audit_log.record(api_event)
    assert bundle.audit_log.verify_chain().ok is True

    # Readback recovers: job_a commits via exact lookup without calling write_audit_event again.
    def forbid_rewrite_a(event):
        if event.event_id == captured_a[0].event_id:
            pytest.fail("existing WORM object must not be overwritten during recovery")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=forbid_rewrite_a):
        assert worker.run_once() is True

    settled_a = bundle.job_queue.get(job_a.job_id)
    assert settled_a is not None
    assert settled_a.status == JobStatus.SUCCEEDED
    assert settled_a.delivery_state is None
    assert settled_a.payload["receipt"]["status"] == "SUCCEEDED"
    assert set(bundle.operator_intake_repository.intakes) == other_ids | ids_a
    assert bundle.audit_log.unresolved_events() == ()
    completed_a = [evt for evt in _completion_audits(bundle) if evt.job_id == job_a.job_id]
    assert len(completed_a) == 1
    assert completed_a[0].event_id == captured_a[0].event_id
    assert completed_a[0].sequence == captured_a[0].sequence == 2
    assert completed_a[0].event_hash == captured_a[0].event_hash
    assert worm_sink.lookup_audit_event(completed_a[0]) is not None

    # API audit and queued job_b now proceed cleanly in chain order.
    bundle.audit_log.record(api_event)
    assert api_event.sequence == 3
    assert api_event.previous_hash == completed_a[0].event_hash
    assert worker.run_once() is True
    assert bundle.job_queue.get(job_b.job_id).status == JobStatus.SUCCEEDED
    assert set(bundle.operator_intake_repository.intakes) == other_ids | ids_a | ids_b
    assert bundle.audit_log.verify_chain().ok is True

    # B. Not written + lookup fails on attempt 1 (unresolved); on attempt 2 lookup proves
    #    absence while write still fails -> confirmed absent clears unresolved reservation;
    #    attempt 3 succeeds fresh.
    job_c, ids_c = _enqueue_memory_atomic_batch(bundle, "tenant-unres-c", "uc")

    def fail_write_c(event):
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job_c.job_id:
            raise AuditWormSinkError("simulated pre-write failure")
        return real_write(event)

    def fail_lookup_c(event):
        if event.job_id == job_c.job_id:
            raise AuditWormSinkError("simulated lookup outage")
        return real_lookup(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=fail_write_c), patch.object(
        worm_sink, "lookup_audit_event", side_effect=fail_lookup_c
    ):
        assert worker.run_once() is True
    assert len(bundle.audit_log.unresolved_events()) == 1
    assert bundle.job_queue.get(job_c.job_id).status == JobStatus.QUEUED

    # Attempt 2: lookup now works and returns None while write still fails -> confirmed absent!
    with patch.object(worm_sink, "write_audit_event", side_effect=fail_write_c):
        assert worker.run_once() is True
    assert bundle.audit_log.unresolved_events() == ()
    assert bundle.job_queue.get_pending_commit(job_c.job_id) is None
    assert bundle.job_queue.get(job_c.job_id).status == JobStatus.QUEUED
    assert not (ids_c & set(bundle.operator_intake_repository.intakes))

    # Attempt 3: sink recovered -> executes fresh and commits cleanly.
    assert worker.run_once() is True
    assert bundle.job_queue.get(job_c.job_id).status == JobStatus.SUCCEEDED
    assert set(bundle.operator_intake_repository.intakes) == other_ids | ids_a | ids_b | ids_c
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_gcs_worm_three_way_outcomes_and_412_exact_recovery(monkeypatch) -> None:
    """Memory bundle with GcsWormEvidenceSink handles confirmed-written 412, confirmed-absent 403, and unresolved."""
    from copy import deepcopy
    from dataclasses import replace

    from shared.audit.worm import AuditWormSinkError, GcsWormEvidenceSink
    from tests.integration._gcs_worm_stub import GcsWormProtocolStub

    server = GcsWormProtocolStub()
    try:
        gcs_sink = GcsWormEvidenceSink(
            "gs://synthetic-bucket/memory-batch-audit",
            token=server.writer_token,
            recovery_token=server.recovery_token,
        )
        server.bind(gcs_sink, monkeypatch)
        bundle = replace(
            _memory_bundle(worm_sink=gcs_sink),
            operator_intake_repository=InMemoryAssistedIntakeRepository(),
        )
        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )

        # 1. Lost response after GCS create with valid recovery credential -> immediate 412 exact recovery.
        job_1, ids_1 = _enqueue_memory_atomic_batch(bundle, "tenant-gcs-412-ok", "g1")
        server.drop_after_create_event_type = "batch.listing_intake.completed"
        assert worker.run_once() is True
        settled_1 = bundle.job_queue.get(job_1.job_id)
        assert settled_1 is not None and settled_1.status == JobStatus.SUCCEEDED
        assert settled_1.payload["receipt"]["status"] == "SUCCEEDED"
        assert set(bundle.operator_intake_repository.intakes) == ids_1
        assert server.creations == 1
        assert len(server.objects) == 1
        assert [req[0] for req in server.requests] == ["POST", "POST", "GET"]
        comp_1 = [evt for evt in _completion_audits(bundle) if evt.job_id == job_1.job_id]
        assert len(comp_1) == 1 and comp_1[0].sequence == 1
        assert bundle.audit_log.verify_chain().ok is True

        # 2. Lost response after GCS create + recovery readback blocked (500 / missing token) ->
        #    unresolved (withholds SUCCEEDED, preserves exact event), then recovers on retry via 412.
        job_2, ids_2 = _enqueue_memory_atomic_batch(bundle, "tenant-gcs-412-unres", "g2")
        server.drop_after_create_event_type = "batch.listing_intake.completed"
        server.read_status = 500
        assert worker.run_once() is True
        after_2 = bundle.job_queue.get(job_2.job_id)
        assert after_2 is not None
        assert after_2.status == JobStatus.QUEUED
        assert after_2.delivery_state == JobDeliveryState.RETRYING
        assert after_2.payload.get("receipt") is None
        assert set(bundle.operator_intake_repository.intakes) == ids_1
        assert not any(evt.job_id == job_2.job_id for evt in _completion_audits(bundle))
        assert server.creations == 2
        objects_after_drop = deepcopy(server.objects)
        unresolved_2 = bundle.audit_log.unresolved_events()
        assert len(unresolved_2) == 1
        assert unresolved_2[0].sequence == 2

        # Missing recovery credential also keeps it unresolved (never treats 412 failure as absent).
        server.read_status = None
        monkeypatch.setattr(gcs_sink, "_recovery_token", "")
        assert worker.run_once() is True
        assert bundle.job_queue.get(job_2.job_id).status == JobStatus.QUEUED
        assert bundle.audit_log.unresolved_events() == unresolved_2
        assert server.creations == 2

        # Mismatched/tampered GCS readback also keeps it unresolved and never publishes SUCCEEDED.
        monkeypatch.setattr(gcs_sink, "_recovery_token", server.recovery_token)
        server.read_transform = lambda row: {**row, "payload": {"tampered": True}}
        assert worker.run_once() is True
        assert bundle.job_queue.get(job_2.job_id).status == JobStatus.QUEUED
        assert bundle.audit_log.unresolved_events() == unresolved_2
        assert server.creations == 2

        # Exhaust remaining retry while still mismatched -> FAILED/DEAD_LETTER without leaking rows
        # or discarding the unresolved WORM identity; replay after fix recovers the exact event.
        assert worker.run_once() is True
        dead_2 = bundle.job_queue.get(job_2.job_id)
        assert dead_2 is not None
        assert dead_2.status == JobStatus.FAILED
        assert dead_2.delivery_state == JobDeliveryState.DEAD_LETTER
        dead_2_receipt = dead_2.payload.get("receipt")
        assert isinstance(dead_2_receipt, dict)
        assert dead_2_receipt["status"] == "FAILED"
        assert dead_2_receipt["summary"]["succeeded_count"] == 0
        assert dead_2_receipt["summary"]["failed_count"] == 2
        assert all(
            it["item_status"] == "FAILED"
            and it["result_ref"] is None
            and (it.get("error") or {}).get("code") == "AUDIT_WORM_UNRESOLVED"
            and (it.get("error") or {}).get("retryable") is True
            for it in dead_2_receipt["items"]
        )
        assert set(bundle.operator_intake_repository.intakes) == ids_1
        assert bundle.audit_log.unresolved_events() == unresolved_2

        # Restore healthy readback and replay: resolves the exact same event via 412 + GET.
        server.read_transform = None
        bundle.job_queue.replay(job_2.job_id)
        assert worker.run_once() is True
        settled_2 = bundle.job_queue.get(job_2.job_id)
        assert settled_2 is not None and settled_2.status == JobStatus.SUCCEEDED
        assert set(bundle.operator_intake_repository.intakes) == ids_1 | ids_2
        assert server.creations == 2
        assert server.objects == objects_after_drop
        assert bundle.audit_log.unresolved_events() == ()
        comp_2 = [evt for evt in _completion_audits(bundle) if evt.job_id == job_2.job_id]
        assert len(comp_2) == 1
        assert comp_2[0].event_id == unresolved_2[0].event_id
        assert comp_2[0].sequence == unresolved_2[0].sequence == 2
        assert comp_2[0].event_hash == unresolved_2[0].event_hash
        assert bundle.audit_log.verify_chain().ok is True

        # 3. Explicit pre-create HTTP 403 upload rejection -> confirmed not written (clean rollback).
        job_3, ids_3 = _enqueue_memory_atomic_batch(bundle, "tenant-gcs-403", "g3")
        server.write_status = 403
        assert worker.run_once() is True
        assert bundle.job_queue.get(job_3.job_id).status == JobStatus.QUEUED
        assert bundle.audit_log.unresolved_events() == ()
        assert bundle.job_queue.get_pending_commit(job_3.job_id) is None
        assert set(bundle.operator_intake_repository.intakes) == ids_1 | ids_2
        assert server.creations == 2

        server.write_status = None
        assert worker.run_once() is True
        assert bundle.job_queue.get(job_3.job_id).status == JobStatus.SUCCEEDED
        assert set(bundle.operator_intake_repository.intakes) == ids_1 | ids_2 | ids_3
        assert server.creations == 3

        # 4. Ambiguous HTTP 503 upload failure -> unresolved (never assumed absent), then creates
        #    the exact same event_id/sequence/event_hash on retry once 503 clears.
        job_4, ids_4 = _enqueue_memory_atomic_batch(bundle, "tenant-gcs-503", "g4")
        server.write_status = 503
        assert worker.run_once() is True
        assert bundle.job_queue.get(job_4.job_id).status == JobStatus.QUEUED
        unresolved_4 = bundle.audit_log.unresolved_events()
        assert len(unresolved_4) == 1 and unresolved_4[0].sequence == 4
        assert set(bundle.operator_intake_repository.intakes) == ids_1 | ids_2 | ids_3

        server.write_status = None
        assert worker.run_once() is True
        assert bundle.job_queue.get(job_4.job_id).status == JobStatus.SUCCEEDED
        assert set(bundle.operator_intake_repository.intakes) == ids_1 | ids_2 | ids_3 | ids_4
        assert server.creations == 4
        comp_4 = [evt for evt in _completion_audits(bundle) if evt.job_id == job_4.job_id]
        assert len(comp_4) == 1
        assert comp_4[0].event_id == unresolved_4[0].event_id
        assert comp_4[0].sequence == unresolved_4[0].sequence == 4
        assert comp_4[0].event_hash == unresolved_4[0].event_hash
        assert bundle.audit_log.verify_chain().ok is True

        # 5. Generic AuditWormSink without lookup_audit_event: error is treated as unresolved
        #    (never confirmed-not-written), and retry commits the exact same event once healthy.
        class _OpaqueWormSink:
            sink_id = "opaque://synthetic-worm"

            def __init__(self) -> None:
                self.fail_next = True
                self.written: list[Any] = []

            def write_audit_event(self, event):
                if self.fail_next:
                    self.fail_next = False
                    raise AuditWormSinkError("opaque transport interruption")
                self.written.append(event)
                return None

            def write_retained_evidence(self, record):  # pragma: no cover - unused here
                return None

        opaque_sink = _OpaqueWormSink()
        opaque_bundle = replace(
            _memory_bundle(worm_sink=opaque_sink),
            operator_intake_repository=InMemoryAssistedIntakeRepository(),
        )
        opaque_worker = ODayWorker(
            persistence=opaque_bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        job_5, ids_5 = _enqueue_memory_atomic_batch(opaque_bundle, "tenant-opaque", "op")
        assert opaque_worker.run_once() is True
        assert opaque_bundle.job_queue.get(job_5.job_id).status == JobStatus.QUEUED
        assert opaque_bundle.operator_intake_repository.list_intakes() == []
        unresolved_5 = opaque_bundle.audit_log.unresolved_events()
        assert len(unresolved_5) == 1 and unresolved_5[0].sequence == 1
        assert opaque_worker.run_once() is True
        assert opaque_bundle.job_queue.get(job_5.job_id).status == JobStatus.SUCCEEDED
        assert set(opaque_bundle.operator_intake_repository.intakes) == ids_5
        assert len(opaque_sink.written) == 1
        assert opaque_sink.written[0].event_id == unresolved_5[0].event_id
        assert opaque_sink.written[0].sequence == unresolved_5[0].sequence == 1
        assert opaque_sink.written[0].event_hash == unresolved_5[0].event_hash
        assert opaque_bundle.audit_log.verify_chain().ok is True
    finally:
        server.close()


def test_4_sql_heartbeat_interleaving_sqlite_has_no_lock_inversion(db_path: str) -> None:
    """SQLite durable batch with active 0.01s heartbeat and slow executor never deadlocks.

    Reproduces the exact lock-order failure where _LeaseHeartbeat._run holds
    _commit_lock before engine._lock while handle_batch_listing_intake previously
    held engine._lock before commit_guard. Also exercises heartbeat ticks before
    the SQL transaction opens and while the transaction executes a 0.3s delay.
    """
    import threading
    import time

    bundle = _durable_bundle(db_path)
    try:
        tenant_id = "tenant-sql-hb-sqlite"
        record, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant_id,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [
                        {"item_id": "hb-1", "address_raw": "台北市信義區松仁路1號"},
                        {"item_id": "hb-2", "address_raw": "台北市信義區松仁路2號"},
                    ],
                },
            ),
            correlation_id="corr-sql-hb-sqlite",
        )
        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=0.01,
        )
        stale_errors: list[str] = []
        heartbeat_ticks: list[int] = []
        real_heartbeat = bundle.job_queue.heartbeat

        def counting_heartbeat(job_id: str, expected_version: int, fence_token: int) -> int:
            new_ver = real_heartbeat(job_id, expected_version=expected_version, fence_token=fence_token)
            heartbeat_ticks.append(new_ver)
            return new_ver

        real_build_service = build_batch_listing_intake_service

        def slow_setup_service(tenant: str, persistence: Any) -> Any:
            # Allow at least one real heartbeat tick before engine.transaction() opens.
            time.sleep(0.05)
            return real_build_service(tenant, persistence)

        def delayed_executor(item, tenant, p, **ctx):
            res = _default_batch_listing_item_executor(item, tenant, p, **ctx)
            if item["item_id"] == "hb-1":
                # Keep outer SQL transaction open across ~30 heartbeat intervals.
                time.sleep(0.3)
            return res

        run_result: list[bool] = []
        run_error: list[BaseException] = []

        def run_worker() -> None:
            try:
                run_result.append(worker.run_once())
            except BaseException as exc:  # pragma: no cover - surfaced below
                run_error.append(exc)

        with patch.object(bundle.job_queue, "heartbeat", side_effect=counting_heartbeat), patch(
            "apps.worker.oday_worker.handlers.build_batch_listing_intake_service",
            side_effect=slow_setup_service,
        ), patch(
            "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
            side_effect=delayed_executor,
        ), patch.object(
            worker, "_record_stale_worker", side_effect=lambda j, e: stale_errors.append(str(e))
        ):
            t = threading.Thread(target=run_worker)
            t.start()
            t.join(timeout=5.0)
            assert not t.is_alive(), "SQL heartbeat lock inversion deadlocked worker thread"

        assert run_error == []
        assert run_result == [True]
        assert stale_errors == []
        assert len(heartbeat_ticks) >= 1
        settled = bundle.job_queue.get(record.job_id)
        assert settled is not None
        assert settled.status == JobStatus.SUCCEEDED
        assert settled.delivery_state is None
        assert settled.payload["receipt"]["status"] == "SUCCEEDED"
        assert settled.payload["receipt"]["summary"]["succeeded_count"] == 2
        repo = bundle.operator_intake_repository_for_tenant(tenant_id)
        assert len(repo.list_intakes()) == 2
        assert any(
            evt.event_type == "batch.listing_intake.completed" and evt.job_id == record.job_id
            for evt in bundle.audit_log.list_events(tenant_id=tenant_id)
        )
    finally:
        bundle.engine.close()


def test_4_memory_unresolved_worm_dead_letter_recovers_via_public_retry_api(
    tmp_path,
) -> None:
    """Dead-lettered unresolved WORM batch recovers via authorized POST /api/v1/jobs/{id}/retries."""
    from dataclasses import replace

    from shared.audit import AuditEvent
    from shared.audit.worm import AuditWormSinkError, LocalAppendOnlyWormSink

    worm_sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(
        _memory_bundle(worm_sink=worm_sink),
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    app = create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle)
    client = TestClient(app)

    tenant_id = "00000000-0000-0000-0000-000000000001"
    submitter_id = "00000000-0000-0000-0000-000000000101"
    other_staff_id = "00000000-0000-0000-0000-000000000102"
    submitter_headers = _auth_headers(tenant_id, role="expansion_user", subject=submitter_id)
    other_staff_headers = _auth_headers(tenant_id, role="expansion_user", subject=other_staff_id)
    auditor_headers = _auth_headers(tenant_id, role="auditor", subject="00000000-0000-0000-0000-000000000199")
    other_tenant_headers = _auth_headers(
        "00000000-0000-0000-0000-000000000002",
        role="expansion_user",
        subject="00000000-0000-0000-0000-000000000201",
    )

    enq = client.post(
        "/api/v1/jobs",
        json={
            "job_type": BATCH_LISTING_INTAKE_JOB_TYPE,
            "payload": {
                "items": [{"item_id": "one", "address_raw": "Synthetic public retry row"}],
            },
        },
        headers=submitter_headers,
    )
    assert enq.status_code == 202, enq.text
    job_id = enq.json()["job_id"]
    expected_intake_id = batch_listing_intake_id(tenant_id, job_id, "one")

    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )
    real_write = worm_sink.write_audit_event
    real_lookup = worm_sink.lookup_audit_event
    captured: list[Any] = []

    def write_then_lose_response(event):
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job_id:
            real_write(event)
            captured.append(event)
            raise AuditWormSinkError("synthetic lost response after local write")
        return real_write(event)

    def fail_readback(event):
        if event.job_id == job_id:
            raise AuditWormSinkError("synthetic exact-readback outage")
        return real_lookup(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=write_then_lose_response), patch.object(
        worm_sink, "lookup_audit_event", side_effect=fail_readback
    ):
        for _ in range(4):
            assert worker.run_once() is True

    assert len(captured) == 1
    dead = bundle.job_queue.get(job_id)
    assert dead is not None
    assert dead.status == JobStatus.FAILED
    assert dead.delivery_state == JobDeliveryState.DEAD_LETTER
    assert bundle.operator_intake_repository.list_intakes() == []
    assert dead.payload["receipt"]["status"] == "FAILED"
    assert dead.payload["receipt"]["summary"]["succeeded_count"] == 0
    assert dead.payload["receipt"]["items"][0]["result_ref"] is None
    assert dead.payload["receipt"]["items"][0]["error"]["code"] == "AUDIT_WORM_UNRESOLVED"
    assert dead.payload["receipt"]["items"][0]["error"]["retryable"] is True
    assert bundle.audit_log.unresolved_events() == (captured[0],)

    # Other tenant audit is blocked while tail is unresolved.
    other_tenant_audit = AuditEvent(
        event_type="job.enqueue",
        actor="system",
        action="enqueue",
        resource="job/synthetic-other",
        outcome="denied",
        correlation_id="corr-other-blocked",
        metadata={"tenant_id": "00000000-0000-0000-0000-000000000002", "status_code": 404},
    )
    with pytest.raises(AuditWormSinkError, match="unresolved WORM event"):
        bundle.audit_log.record(other_tenant_audit)

    # Unauthorized callers MUST be rejected without mutating job or unresolved event.
    assert client.post(f"/api/v1/jobs/{job_id}/retries", headers=auditor_headers).status_code == 403
    assert client.post(f"/api/v1/jobs/{job_id}/retries", headers=other_staff_headers).status_code == 403
    assert client.post(f"/api/v1/jobs/{job_id}/retries", headers=other_tenant_headers).status_code == 404
    assert bundle.job_queue.get(job_id).status == JobStatus.FAILED
    assert bundle.audit_log.unresolved_events() == (captured[0],)

    # Sink recovers: authorized submitter retries via public POST /api/v1/jobs/{id}/retries!
    retry_resp = client.post(
        f"/api/v1/jobs/{job_id}/retries",
        json={"retry_scope": "FAILED_RETRYABLE_ONLY"},
        headers=submitter_headers,
    )
    assert retry_resp.status_code == 202, retry_resp.text
    assert retry_resp.json()["status"] == "queued"
    assert retry_resp.json()["retried_items_count"] == 1

    # Formal worker recovers the exact immutable WORM object without overwriting it.
    def forbid_rewrite(event):
        if event.event_id == captured[0].event_id:
            pytest.fail("existing WORM object must not be overwritten during public retry recovery")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=forbid_rewrite):
        assert worker.run_once() is True

    settled = bundle.job_queue.get(job_id)
    assert settled is not None
    assert settled.status == JobStatus.SUCCEEDED
    assert settled.delivery_state is None
    assert settled.payload["receipt"]["status"] == "SUCCEEDED"
    assert settled.payload["receipt"]["summary"]["succeeded_count"] == 1
    assert set(bundle.operator_intake_repository.intakes) == {expected_intake_id}
    assert bundle.audit_log.unresolved_events() == ()

    comp = [evt for evt in _completion_audits(bundle) if evt.job_id == job_id]
    assert len(comp) == 1
    assert comp[0].event_id == captured[0].event_id
    assert comp[0].sequence == captured[0].sequence
    assert comp[0].event_hash == captured[0].event_hash
    assert worm_sink.lookup_audit_event(comp[0]) is not None

    retry_audits = [
        evt for evt in bundle.audit_log.list_events(tenant_id=tenant_id)
        if evt.event_type == "job.retry" and evt.job_id == job_id
    ]
    assert len(retry_audits) == 1
    assert retry_audits[0].sequence == comp[0].sequence + 1
    assert retry_audits[0].previous_hash == comp[0].event_hash
    assert worm_sink.lookup_audit_event(retry_audits[0]) is not None

    # Other tenant's normal audit now succeeds cleanly with an intact chain.
    bundle.audit_log.record(other_tenant_audit)
    assert other_tenant_audit.sequence == retry_audits[0].sequence + 1
    assert worm_sink.lookup_audit_event(other_tenant_audit) is not None
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_unresolved_worm_cancelled_job_reconciles_both_written_and_absent(
    tmp_path,
) -> None:
    """Cancelling an unresolved WORM job keeps recovery wired via queue/worker without losing evidence."""
    from dataclasses import replace

    from shared.audit import AuditEvent
    from shared.audit.worm import AuditWormSinkError, LocalAppendOnlyWormSink

    worm_sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(
        _memory_bundle(worm_sink=worm_sink),
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )
    real_write = worm_sink.write_audit_event
    real_lookup = worm_sink.lookup_audit_event

    # Case A: Immutable completion event WAS already written to WORM before cancellation.
    job_a, ids_a = _enqueue_memory_atomic_batch(bundle, "tenant-cancel-written", "cw")
    captured_a: list[Any] = []

    def write_then_fail_a(event):
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job_a.job_id:
            real_write(event)
            captured_a.append(event)
            raise AuditWormSinkError("synthetic lost response")
        return real_write(event)

    def fail_lookup_a(event):
        if event.job_id == job_a.job_id:
            raise AuditWormSinkError("synthetic readback unavailable")
        return real_lookup(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=write_then_fail_a), patch.object(
        worm_sink, "lookup_audit_event", side_effect=fail_lookup_a
    ):
        assert worker.run_once() is True

    assert bundle.job_queue.get(job_a.job_id).status == JobStatus.QUEUED
    assert bundle.audit_log.unresolved_events() == (captured_a[0],)

    # Cancel through the original queue.update_status(CANCELLED) owner.
    bundle.job_queue.update_status(job_a.job_id, JobStatus.CANCELLED)
    cancelled_a = bundle.job_queue.get(job_a.job_id)
    assert cancelled_a is not None and cancelled_a.status == JobStatus.CANCELLED
    assert bundle.job_queue.get_pending_commit(job_a.job_id) is not None
    assert bundle.audit_log.unresolved_events() == (captured_a[0],)

    # While sink readback is STILL down, worker keeps CANCELLED & preserves WORM reservation.
    with patch.object(worm_sink, "lookup_audit_event", side_effect=fail_lookup_a):
        assert worker.run_once() is True
    assert bundle.job_queue.get(job_a.job_id).status == JobStatus.CANCELLED
    assert bundle.operator_intake_repository.list_intakes() == []
    assert bundle.audit_log.unresolved_events() == (captured_a[0],)

    # Sink heals: formal worker.run_once() reconciles exact WORM evidence without overwriting.
    def forbid_rewrite_a(event):
        if event.event_id == captured_a[0].event_id:
            pytest.fail("existing WORM object must not be overwritten during cancel reconciliation")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=forbid_rewrite_a):
        assert worker.run_once() is True

    settled_a = bundle.job_queue.get(job_a.job_id)
    assert settled_a is not None
    assert settled_a.status == JobStatus.SUCCEEDED
    assert settled_a.payload["receipt"]["status"] == "SUCCEEDED"
    assert set(bundle.operator_intake_repository.intakes) == ids_a
    assert bundle.job_queue.get_pending_commit(job_a.job_id) is None
    assert bundle.audit_log.unresolved_events() == ()
    comp_a = [evt for evt in _completion_audits(bundle) if evt.job_id == job_a.job_id]
    assert len(comp_a) == 1
    assert comp_a[0].event_id == captured_a[0].event_id
    assert comp_a[0].sequence == captured_a[0].sequence == 1
    assert comp_a[0].event_hash == captured_a[0].event_hash
    assert worm_sink.lookup_audit_event(comp_a[0]) is not None
    assert worker.run_once() is False

    # Other tenant's audit immediately unblocks and links to seq 1.
    other_evt_1 = AuditEvent(
        event_type="job.enqueue",
        actor="system",
        action="enqueue",
        resource="job/synthetic-other",
        outcome="denied",
        correlation_id="corr-cancel-unblocked-1",
        metadata={"tenant_id": "tenant-other-1", "status_code": 404},
    )
    bundle.audit_log.record(other_evt_1)
    assert other_evt_1.sequence == 2
    assert other_evt_1.previous_hash == comp_a[0].event_hash
    assert bundle.audit_log.verify_chain().ok is True

    # Case B: Event was NEVER written to WORM before cancellation -> settles CANCELLED without writing.
    job_b, ids_b = _enqueue_memory_atomic_batch(bundle, "tenant-cancel-absent", "ca")
    failed_b: list[Any] = []

    def fail_before_write_b(event):
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job_b.job_id:
            failed_b.append(event)
            raise AuditWormSinkError("synthetic pre-write failure")
        return real_write(event)

    def fail_lookup_b(event):
        if event.job_id == job_b.job_id:
            raise AuditWormSinkError("synthetic readback outage")
        return real_lookup(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=fail_before_write_b), patch.object(
        worm_sink, "lookup_audit_event", side_effect=fail_lookup_b
    ):
        assert worker.run_once() is True

    assert len(failed_b) == 1
    assert bundle.audit_log.unresolved_events() == (failed_b[0],)
    bundle.job_queue.update_status(job_b.job_id, JobStatus.CANCELLED)

    # Sink heals: read-only lookup proves absence -> MUST NOT write completion event!
    def forbid_write_b(event):
        if event.job_id == job_b.job_id:
            pytest.fail("cancelled job whose event was absent must not write completion to WORM")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=forbid_write_b):
        assert worker.run_once() is True

    settled_b = bundle.job_queue.get(job_b.job_id)
    assert settled_b is not None
    assert settled_b.status == JobStatus.CANCELLED
    assert settled_b.delivery_state is None
    assert settled_b.payload["receipt"]["status"] == "CANCELLED"
    assert settled_b.payload["receipt"]["summary"]["succeeded_count"] == 0
    assert set(bundle.operator_intake_repository.intakes) == ids_a
    assert bundle.job_queue.get_pending_commit(job_b.job_id) is None
    assert bundle.audit_log.unresolved_events() == ()
    assert worm_sink.lookup_audit_event(failed_b[0]) is None
    assert not any(evt.job_id == job_b.job_id for evt in _completion_audits(bundle))
    assert worker.run_once() is False

    # Other tenant's normal audit succeeds at sequence 3 (sequence was not wasted).
    other_evt_2 = AuditEvent(
        event_type="job.enqueue",
        actor="system",
        action="enqueue",
        resource="job/synthetic-other-2",
        outcome="denied",
        correlation_id="corr-cancel-unblocked-2",
        metadata={"tenant_id": "tenant-other-2", "status_code": 404},
    )
    bundle.audit_log.record(other_evt_2)
    assert other_evt_2.sequence == 3
    assert other_evt_2.previous_hash == other_evt_1.event_hash
    assert worm_sink.lookup_audit_event(other_evt_2) is not None
    assert bundle.audit_log.verify_chain().ok is True


def test_4_memory_pending_recovery_rejects_commit_after_real_lease_expiry_and_recovers_exact_event(
    tmp_path,
) -> None:
    """Pending recovery re-verifies real 45s lease AFTER WORM lookup I/O before committing.

    Uses formal ODayWorker with default 15s heartbeat, no clock/status/fence
    tampering, and a real LocalAppendOnlyWormSink whose lookup waits until the
    actual 45s lease_expires_at has elapsed. The stale worker MUST NOT commit
    SUCCEEDED or intakes; a subsequent reclaim commits the exact same WORM event.
    """
    import time
    from dataclasses import replace

    from shared.audit.worm import AuditWormSinkError, LocalAppendOnlyWormSink

    worm_sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(
        _memory_bundle(worm_sink=worm_sink),
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
    )
    assert worker.heartbeat_interval_seconds == 15.0

    job, ids = _enqueue_memory_atomic_batch(bundle, "tenant-pending-real-lease", "pl")
    real_write = worm_sink.write_audit_event
    real_lookup = worm_sink.lookup_audit_event
    captured: list[Any] = []

    def write_then_fail(event):
        if event.event_type == "batch.listing_intake.completed" and event.job_id == job.job_id:
            real_write(event)
            captured.append(event)
            raise AuditWormSinkError("synthetic lost response")
        return real_write(event)

    def fail_lookup(event):
        if event.job_id == job.job_id:
            raise AuditWormSinkError("synthetic readback unavailable")
        return real_lookup(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=write_then_fail), patch.object(
        worm_sink, "lookup_audit_event", side_effect=fail_lookup
    ):
        assert worker.run_once() is True

    assert len(captured) == 1
    assert bundle.audit_log.unresolved_events() == (captured[0],)
    assert bundle.job_queue.get(job.job_id).status == JobStatus.QUEUED

    # Attempt 2: let real lookup block until the actual 45s lease has expired, then return receipt.
    stale_calls: list[str] = []

    def slow_lookup_past_real_lease(event):
        if event.job_id == job.job_id:
            current = bundle.job_queue.get(job.job_id)
            assert current is not None and current.lease_expires_at is not None
            while datetime.now(UTC) <= current.lease_expires_at:
                time.sleep(0.25)
        return real_lookup(event)

    with patch.object(
        worm_sink, "lookup_audit_event", side_effect=slow_lookup_past_real_lease
    ), patch.object(
        worker, "_record_stale_worker", side_effect=lambda j, e: stale_calls.append(str(e))
    ):
        assert worker.run_once() is True

    assert len(stale_calls) == 1
    after_expired = bundle.job_queue.get(job.job_id)
    assert after_expired is not None
    assert after_expired.status == JobStatus.RUNNING
    assert (after_expired.payload.get("receipt") or {}).get("status") != "SUCCEEDED"
    assert bundle.operator_intake_repository.list_intakes() == []
    assert _completion_audits(bundle) == []
    assert bundle.audit_log.unresolved_events() == (captured[0],)
    assert bundle.job_queue.get_pending_commit(job.job_id) is not None

    # Attempt 3: fresh worker reclaims expired lease and commits exact event without rewriting WORM.
    def forbid_rewrite(event):
        if event.event_id == captured[0].event_id:
            pytest.fail("existing WORM object must not be overwritten after lease expiry reclaim")
        return real_write(event)

    with patch.object(worm_sink, "write_audit_event", side_effect=forbid_rewrite):
        assert worker.run_once() is True

    final = bundle.job_queue.get(job.job_id)
    assert final is not None
    assert final.status == JobStatus.SUCCEEDED
    assert final.delivery_state is None
    assert final.payload["receipt"]["status"] == "SUCCEEDED"
    assert final.payload["receipt"]["summary"]["succeeded_count"] == 2
    assert set(bundle.operator_intake_repository.intakes) == ids
    assert bundle.audit_log.unresolved_events() == ()
    assert bundle.job_queue.get_pending_commit(job.job_id) is None
    comp = [evt for evt in _completion_audits(bundle) if evt.job_id == job.job_id]
    assert len(comp) == 1
    assert comp[0].event_id == captured[0].event_id
    assert comp[0].sequence == captured[0].sequence == 1
    assert comp[0].event_hash == captured[0].event_hash
    assert worm_sink.lookup_audit_event(comp[0]) is not None
    assert bundle.audit_log.verify_chain().ok is True


def test_4_pure_version_loss_on_in_memory_queue_rolls_back_and_records_stale_worker() -> None:
    """External version bump (same fence token, same RUNNING status) triggers rollback."""
    bundle = _memory_bundle_with_intake_repo()
    tenant = "tenant-version-loss-mem"
    record, _ = bundle.job_queue.enqueue(
        JobRequest(
            job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
            payload={
                "tenant_id": tenant,
                "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                "items": [
                    {"item_id": "row-1", "address_raw": "台北市大安區1號"},
                    {"item_id": "row-2", "address_raw": "台北市大安區2號"},
                ],
            },
        ),
        correlation_id="corr-version-loss",
    )
    stale_calls: list[str] = []

    def bump_version_mid_batch(item, t, p, **ctx):
        res = _default_batch_listing_item_executor(item, t, p, **ctx)
        if item["item_id"] == "row-1":
            # External mutation bumps version without changing status or fence_token
            current = bundle.job_queue.get(record.job_id)
            bundle.job_queue.update_status(
                record.job_id,
                JobStatus.RUNNING,
                expected_version=current.version,
                fence_token=current.fence_token,
            )
        return res

    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=60.0,
    )
    with patch(
        "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
        side_effect=bump_version_mid_batch,
    ), patch.object(
        worker, "_record_stale_worker", side_effect=lambda j, e: stale_calls.append(str(e))
    ):
        assert worker.run_once() is True

    assert bundle.operator_intake_repository.list_intakes() == []
    assert len(stale_calls) == 1
    assert bundle.job_queue.get(record.job_id).status == JobStatus.RUNNING


# ==============================================================================
# TEST 5: Historical PARTIAL Read-Only & Pre-Cutover Drain Disposition
# ==============================================================================
def test_5_historical_partial_preserved_and_pre_cutover_jobs_fenced_for_drain(
    db_path: str,
) -> None:
    """Historical PARTIAL stays readable/untouched; pre-cutover in-flight/landed jobs require drain."""
    bundle = _durable_bundle(db_path)
    tenant = "00000000-0000-0000-0000-000000000001"
    actor = "00000000-0000-0000-0000-000000000101"
    headers = _auth_headers(tenant, subject=actor)
    try:
        # A. Historical completed PARTIAL job with 1 already-landed intake row + 1 failed row
        hist_job, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant,
                    "submitter": actor,
                    "items": [
                        {"item_id": "h-1", "address_raw": "歷史地址1號"},
                        {"item_id": "h-2", "address_raw": "歷史地址2號"},
                    ],
                },
                idempotency_key="hist-partial-key",
            ),
            correlation_id="corr-hist-partial",
        )
        hist_intake_id = batch_listing_intake_id(tenant, hist_job.job_id, "h-1")
        service = build_batch_listing_intake_service(tenant, bundle)
        service.record_batch_assisted_entry(
            intake_id=hist_intake_id,
            tenant_id=tenant,
            row={"item_id": "h-1", "address_raw": "歷史地址1號"},
            source_id="SRC-BATCH-IMPORT",
            correlation_id="corr-hist-partial",
            actor_name=actor,
        )
        hist_receipt = DurableJobReceipt(
            job_id=hist_job.job_id,
            job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
            tenant_id=tenant,
            status="PARTIAL",
            delivery_state=None,
            summary=derive_batch_status_and_summary(
                [
                    ItemReceipt("h-1", ItemStatus.SUCCEEDED.value, 1, result_ref=hist_intake_id),
                    ItemReceipt(
                        "h-2",
                        ItemStatus.FAILED.value,
                        1,
                        error=ItemError("GEOCODING_UPSTREAM_TIMEOUT", "old timeout", retryable=True),
                    ),
                ]
            )[1],
            items=(
                ItemReceipt("h-1", ItemStatus.SUCCEEDED.value, 1, result_ref=hist_intake_id),
                ItemReceipt(
                    "h-2",
                    ItemStatus.FAILED.value,
                    1,
                    error=ItemError("GEOCODING_UPSTREAM_TIMEOUT", "old timeout", retryable=True),
                ),
            ),
            created_at=hist_job.created_at.isoformat(),
            completed_at=datetime.now(UTC).isoformat(),
            correlation_id=hist_job.correlation_id,
            idempotency_key=hist_job.idempotency_key,
        )
        bundle.job_queue.update_status(
            hist_job.job_id,
            JobStatus.PARTIAL,
            payload={
                **hist_job.payload,
                "receipt": hist_receipt.to_dict(),
                "summary": hist_receipt.summary.to_dict(),
            },
        )

        # B. Pre-cutover interrupted job with legacy checkpoint + already-landed intake row + operator correction
        pre_job, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant,
                    "submitter": actor,
                    "items": [
                        {
                            "item_id": "p-1",
                            "address_raw": "切換前原地址1號",
                            "rent_per_month": 50000,
                            "area_ping": 25.0,
                            "floor": "1F",
                        },
                        {"item_id": "p-2", "address_raw": "切換前原地址2號"},
                    ],
                },
                idempotency_key="pre-cutover-inflight-key",
            ),
            correlation_id="corr-pre-cutover",
        )
        pre_intake_id = batch_listing_intake_id(tenant, pre_job.job_id, "p-1")
        service.record_batch_assisted_entry(
            intake_id=pre_intake_id,
            tenant_id=tenant,
            row={
                "item_id": "p-1",
                "address_raw": "切換前原地址1號",
                "rent_per_month": 50000,
                "area_ping": 25.0,
                "floor": "1F",
            },
            source_id="SRC-BATCH-IMPORT",
            correlation_id="corr-pre-cutover",
            actor_name=actor,
        )
        # Operator corrected the already-landed pre-cutover intake row
        service.correct_intake(
            intake_id=pre_intake_id,
            fields={"address": "切換前人工更正地址99號"},
            reason="Operator verified address before cutover",
            risk_summary="Identity verified",
            risk_acknowledged=True,
            actor_role_id="expansion_user",
            actor_name=actor,
            idempotency_key="pre-cutover-correct-1",
            correlation_id="corr-pre-cutover-correct",
        )
        legacy_checkpoint = {
            "job_id": pre_job.job_id,
            "job_type": BATCH_LISTING_INTAKE_JOB_TYPE,
            "tenant_id": tenant,
            "status": "RUNNING",
            "items": [
                ItemReceipt("p-1", ItemStatus.SUCCEEDED.value, 1, result_ref=pre_intake_id).to_dict(),
                ItemReceipt("p-2", ItemStatus.PENDING.value, 0).to_dict(),
            ],
            "summary": {
                "total_count": 2,
                "succeeded_count": 1,
                "failed_count": 0,
                "cancelled_count": 0,
                "pending_count": 1,
            },
            "created_at": pre_job.created_at.isoformat(),
        }
        bundle.job_queue.update_status(
            pre_job.job_id,
            JobStatus.QUEUED,
            payload={**pre_job.payload, "receipt": legacy_checkpoint},
        )

        # Authorized API surfaces expose pre-cutover queued job & historical PARTIAL job before worker run
        app = create_app(
            job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle
        )
        client = TestClient(app)
        auditor_headers = _auth_headers(tenant, role="auditor", subject="00000000-0000-0000-0000-000000000199")
        other_tenant_headers = _auth_headers(
            "00000000-0000-0000-0000-000000000002",
            role="auditor",
            subject="00000000-0000-0000-0000-000000000299",
        )

        pre_get_before = client.get(f"/api/v1/jobs/{pre_job.job_id}", headers=headers)
        assert pre_get_before.status_code == 200
        assert pre_get_before.json()["status"] == "queued"
        assert pre_get_before.json()["payload"]["receipt"]["summary"]["succeeded_count"] == 1
        assert pre_get_before.json()["payload"].get("execution_mode") is None
        assert client.get(f"/api/v1/jobs/{pre_job.job_id}", headers=other_tenant_headers).status_code in (403, 404)

        # Worker claiming pre-cutover job MUST fence it without running legacy writer or touching history
        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        assert worker.run_once() is True

        parked = bundle.job_queue.get(pre_job.job_id)
        assert parked is not None
        assert parked.status == JobStatus.FAILED
        assert parked.delivery_state == JobDeliveryState.DEAD_LETTER
        assert str(parked.error_message).startswith(LEGACY_PRE_CUTOVER_DRAIN_CODE)
        # Historical legacy checkpoint receipt is preserved untouched!
        assert parked.payload["receipt"] == legacy_checkpoint
        # Already-landed p-1 (with operator correction) is untouched; p-2 was NOT written!
        repo = bundle.operator_intake_repository_for_tenant(tenant)
        p1_after = repo.get_intake(pre_intake_id)
        assert p1_after is not None
        assert p1_after["parsedFields"]["address"]["correctedValue"] == "切換前人工更正地址99號"
        assert repo.get_intake(batch_listing_intake_id(tenant, pre_job.job_id, "p-2")) is None

        # Authorized tenant-scoped API readback surfaces parked pre-cutover job & drain audit event
        pre_get_after = client.get(f"/api/v1/jobs/{pre_job.job_id}", headers=headers)
        assert pre_get_after.status_code == 200
        assert pre_get_after.json()["status"] == "failed"
        assert pre_get_after.json()["delivery_state"] == "dead_letter"
        assert pre_get_after.json()["payload"]["receipt"]["summary"]["succeeded_count"] == 1

        audit_resp = client.get("/api/v1/audit/events", headers=auditor_headers)
        assert audit_resp.status_code == 200, audit_resp.text
        drain_audits = [
            evt
            for evt in audit_resp.json()["events"]
            if evt["event_type"] == "batch.legacy_cutover.drain_required"
            and evt["job_id"] == pre_job.job_id
        ]
        assert len(drain_audits) == 1
        assert drain_audits[0]["metadata"]["landed_intake_ids"] == [pre_intake_id]
        assert drain_audits[0]["metadata"]["disposition"] == LEGACY_PRE_CUTOVER_DRAIN_CODE

        # Cross-tenant auditor cannot observe this tenant's cutover drain audit events
        other_audit_resp = client.get("/api/v1/audit/events", headers=other_tenant_headers)
        assert other_audit_resp.status_code == 200
        assert not any(
            evt["job_id"] == pre_job.job_id for evt in other_audit_resp.json()["events"]
        )

        # API reads historical PARTIAL receipt cleanly and blocks retry on both historical & pre-cutover jobs
        hist_get = client.get(f"/api/v1/jobs/{hist_job.job_id}", headers=headers)
        assert hist_get.status_code == 200
        assert hist_get.json()["status"] == "partial"
        assert hist_get.json()["payload"]["receipt"]["summary"]["succeeded_count"] == 1

        retry_hist = client.post(f"/api/v1/jobs/{hist_job.job_id}/retries", headers=headers)
        assert retry_hist.status_code == 409
        assert retry_hist.json()["detail"]["code"] == "LEGACY_PARTIAL_DRAIN_REQUIRED"

        retry_pre = client.post(f"/api/v1/jobs/{pre_job.job_id}/retries", headers=headers)
        assert retry_pre.status_code == 409
        assert retry_pre.json()["detail"]["code"] == LEGACY_PRE_CUTOVER_DRAIN_CODE
    finally:
        bundle.engine.close()

    # Restart verification: historical PARTIAL receipt and landed rows remain readable
    reopened = _durable_bundle(db_path)
    try:
        receipt_store = TenantScopedJobReceiptStore(
            queue=reopened.job_queue, service=BATCH_LISTING_INTAKE_JOB_TYPE
        )
        raw_hist = receipt_store.get_durable_receipt(tenant, hist_job.job_id)
        assert raw_hist is not None and raw_hist["status"] == "PARTIAL"
        assert reopened.operator_intake_repository_for_tenant(tenant).get_intake(hist_intake_id) is not None
    finally:
        reopened.engine.close()


# ==============================================================================
# TEST 6 & 7 & REGRESSIONS: Auth, Tenant Isolation, Stable IDs, Completeness,
# Heartbeat, Sanitization, Masking, Replay
# ==============================================================================
def test_6_auth_and_tenant_isolation_guards(db_path: str) -> None:
    """Negative tests for auth requirement, tenant isolation, role RBAC, and invalid retry states."""
    bundle = _durable_bundle(db_path)
    try:
        tenant_a = "tenant-alpha"
        tenant_b = "tenant-beta"
        headers_a = _auth_headers(tenant_a, role="expansion_user", subject="user-a")
        headers_b = _auth_headers(tenant_b, role="expansion_user", subject="user-b")
        headers_unauth_role = _auth_headers(tenant_a, role="auditor", subject="user-auditor")

        app = create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle)
        client = TestClient(app)

        assert client.post(
            "/jobs",
            json={"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {"items": [{"item_id": "r1", "address_raw": "Addr 1"}]}},
        ).status_code == 401
        assert client.post(
            "/jobs",
            json={"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {"items": [{"item_id": "r1", "address_raw": "Addr 1"}]}},
            headers=headers_unauth_role,
        ).status_code == 403
        assert client.post(
            "/jobs",
            json={"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {"tenant_id": tenant_b, "items": [{"item_id": "r1", "address_raw": "Addr 1"}]}},
            headers=headers_a,
        ).status_code == 403

        res = client.post(
            "/jobs",
            json={"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {"tenant_id": tenant_a, "items": [{"item_id": "r1", "address_raw": "Addr 1"}]}},
            headers=headers_a,
        )
        assert res.status_code == 202
        job_id = res.json()["job_id"]

        assert client.get(f"/jobs/{job_id}").status_code == 401
        assert client.post(f"/jobs/{job_id}/retries", json={"retry_scope": "FAILED_ONLY"}).status_code == 401
        assert client.get(f"/jobs/{job_id}", headers=headers_b).status_code == 404
        assert client.post(f"/jobs/{job_id}/retries", json={"retry_scope": "FAILED_ONLY"}, headers=headers_b).status_code == 404
        assert client.post(f"/jobs/{job_id}/retries", json={"retry_scope": "FAILED_ONLY"}, headers=headers_a).status_code == 409

        leased = bundle.job_queue.lease(60)
        assert leased is not None and leased.status == JobStatus.RUNNING
        assert client.post(f"/jobs/{job_id}/retries", json={"retry_scope": "FAILED_ONLY"}, headers=headers_a).status_code == 409

        bundle.job_queue.update_status(job_id, JobStatus.SUCCEEDED)
        assert client.post(f"/jobs/{job_id}/retries", json={"retry_scope": "FAILED_ONLY"}, headers=headers_a).status_code == 400
    finally:
        bundle.engine.close()


def test_7_same_submitted_intake_id_cannot_cross_tenants(db_path: str) -> None:
    """Two tenants submitting the same intake_id get two records, neither overwritten."""
    bundle = _durable_bundle(db_path)
    try:
        shared_row = {
            "item_id": "row-001",
            "intake_id": "IN-COLLIDING-0001",
            "address_raw": "台北市信義區松仁路100號",
        }
        records = {}
        for tenant_id, address in (
            ("tenant-alpha", "台北市信義區松仁路100號"),
            ("tenant-beta", "台北市信義區松仁路200號"),
        ):
            row = {**shared_row, "address_raw": address}
            record, created = bundle.job_queue.enqueue(
                JobRequest(
                    job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                    payload={"tenant_id": tenant_id, "items": [row]},
                    idempotency_key=f"idemp-cross-tenant-{tenant_id}",
                ),
                correlation_id=f"corr-cross-{tenant_id}",
            )
            assert created is True
            worker = ODayWorker(
                persistence=bundle,
                registry=build_default_registry(),
                heartbeat_interval_seconds=60.0,
            )
            assert worker.run_once() is True
            while ODayWorker(
                persistence=bundle,
                registry=build_default_registry(),
                heartbeat_interval_seconds=60.0,
                audit_only=True,
            ).run_once():
                pass
            records[tenant_id] = record

        intakes = [
            row
            for tenant in records
            for row in bundle.operator_intake_repository_for_tenant(tenant).list_intakes()
        ]
        assert len(intakes) == 2
        by_tenant = {str(it["tenantId"]): it for it in intakes}
        assert set(by_tenant) == {"tenant-alpha", "tenant-beta"}
        for tenant_id, record in records.items():
            expected_id = batch_listing_intake_id(tenant_id, record.job_id, "row-001")
            assert by_tenant[tenant_id]["id"] == expected_id
            assert by_tenant[tenant_id]["id"] != "IN-COLLIDING-0001"
            receipt = DurableJobReceipt.from_dict(
                bundle.job_queue.get(record.job_id).payload["receipt"]
            )
            assert receipt.items[0].result_ref == expected_id
    finally:
        bundle.engine.close()


def test_7_row_completeness_decides_stage_without_zero_fill(db_path: str) -> None:
    """Stage comes from the row's own data; a gap is a gap, not a zero."""
    bundle = _durable_bundle(db_path)
    try:
        tenant_id = "tenant-tw-01"
        record, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": tenant_id,
                    "items": [
                        {
                            "item_id": "row-complete",
                            "address_raw": "台北市大安區敦化南路一段8號",
                            "rent_per_month": 88000,
                            "area_ping": 42.5,
                            "floor": "1F",
                        },
                        {
                            "item_id": "row-incomplete",
                            "address_raw": "台北市大安區敦化南路一段9號",
                        },
                    ],
                },
                idempotency_key="idemp-stage-derivation",
            ),
            correlation_id="corr-stage-derivation",
        )
        worker = ODayWorker(
            persistence=bundle,
            registry=build_default_registry(),
            heartbeat_interval_seconds=60.0,
        )
        assert worker.run_once() is True

        settled = bundle.job_queue.get(record.job_id)
        assert settled.status == JobStatus.SUCCEEDED
        receipt = DurableJobReceipt.from_dict(settled.payload["receipt"])
        by_id = {
            it["id"]: it
            for it in bundle.operator_intake_repository_for_tenant(tenant_id).list_intakes()
        }
        complete = by_id[receipt.items[0].result_ref]
        incomplete = by_id[receipt.items[1].result_ref]

        assert complete["stage"] == "READY"
        assert complete["matchResult"]["outcome"] == "NEW"
        assert complete["parsedFields"]["rent"]["normalizedValue"] == 88000
        assert complete["parsedFields"]["areaPing"]["normalizedValue"] == 42.5
        assert incomplete["stage"] == "AWAITING_ASSISTED_ENTRY"
        assert sorted(incomplete["missingRequiredFields"]) == ["areaPing", "rent"]
        assert set(incomplete["parsedFields"]) == {"address"}
    finally:
        bundle.engine.close()


def test_review_finding_1_heartbeat_version_coordination() -> None:
    """Own worker _LeaseHeartbeat version advances coordinate with atomic commit."""
    import time

    queue = InMemoryJobQueue()
    bundle = SimpleNamespace(
        job_queue=queue,
        operator_intake_repository=InMemoryAssistedIntakeRepository(),
    )
    record, _ = queue.enqueue(
        JobRequest(
            job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
            payload={
                "tenant_id": "tenant-review",
                "items": [{"item_id": "one", "address_raw": "台北市大安區1號"}],
            },
        ),
        correlation_id="review-heartbeat",
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=build_default_registry(),
        heartbeat_interval_seconds=0.01,
    )
    failures = []
    heartbeat_calls = []
    original_heartbeat = queue.heartbeat

    def observed_heartbeat(job_id, expected_version, fence_token):
        latest = queue.get(job_id)
        heartbeat_calls.append(
            {
                "expected_version": expected_version,
                "actual_version": latest.version,
                "expected_fence": fence_token,
                "actual_fence": latest.fence_token,
            }
        )
        return original_heartbeat(job_id, expected_version, fence_token)

    def slow_executor(*args, **kwargs):
        time.sleep(0.05)
        return "INTAKE-REVIEW", None

    with patch.object(queue, "heartbeat", side_effect=observed_heartbeat), patch.object(
        worker, "_record_stale_worker", side_effect=lambda job, exc: failures.append(str(exc))
    ), patch(
        "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
        side_effect=slow_executor,
    ):
        assert worker.run_once() is True

    assert len(failures) == 0
    assert len(heartbeat_calls) >= 1
    assert queue.get(record.job_id).status == JobStatus.SUCCEEDED


def test_review_finding_2_forged_receipt_sanitization(db_path: str) -> None:
    """API sanitizes forged client receipt and execution_mode."""
    bundle = _durable_bundle(db_path)
    try:
        app = create_app(
            job_queue=bundle.job_queue,
            audit_log=bundle.audit_log,
            persistence=bundle,
        )
        headers = _auth_headers("review-tenant", role="expansion_user", subject="rev-user")
        with TestClient(app) as client:
            payload = {
                "execution_mode": "legacy",
                "items": [{"item_id": "a", "address_raw": "台北市信義區忠孝東路五段1號"}],
                "receipt": {
                    "items": [
                        {
                            "item_id": "a",
                            "item_status": "SUCCEEDED",
                            "attempt": 99,
                            "result_ref": "nonexistent-intake",
                            "error": None,
                        }
                    ]
                },
            }
            res = client.post(
                "/api/v1/jobs",
                headers=headers,
                json={"job_type": "batch-listing-intake", "payload": payload},
            )
            assert res.status_code == 202
            job_id = res.json()["job_id"]

            worker = ODayWorker(persistence=bundle, heartbeat_interval_seconds=60.0)
            assert worker.run_once() is True

            result = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
            intakes = bundle.operator_intake_repository_for_tenant("review-tenant").list_intakes()

            assert len(intakes) == 1
            assert result["status"] == "succeeded"
            assert result["payload"]["receipt"]["execution_mode"] == BATCH_LISTING_INTAKE_EXECUTION_MODE
            assert result["payload"]["receipt"]["summary"]["succeeded_count"] == 1
            assert result["payload"]["receipt"]["items"][0]["attempt"] == 1
            assert result["payload"]["receipt"]["items"][0]["result_ref"] == intakes[0]["id"]
    finally:
        bundle.engine.close()


def test_review_finding_4_duplicate_item_id_validation(db_path: str) -> None:
    """API and handler reject duplicate item IDs in batch payload."""
    bundle = _durable_bundle(db_path)
    try:
        app = create_app(
            job_queue=bundle.job_queue,
            audit_log=bundle.audit_log,
            persistence=bundle,
        )
        headers = _auth_headers("review-tenant", role="expansion_user", subject="rev-user")
        with TestClient(app) as client:
            payload = {
                "items": [
                    {"item_id": "same-id", "address_raw": "台北市大安區1號"},
                    {"item_id": "same-id", "address_raw": "台北市大安區2號"},
                ],
            }
            res = client.post(
                "/api/v1/jobs",
                headers=headers,
                json={"job_type": "batch-listing-intake", "payload": payload},
            )
            assert res.status_code == 422
            assert "DUPLICATE_ITEM_ID" in res.text

        dup_req = JobRequest(
            job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
            payload={
                "tenant_id": "review-tenant",
                "items": [
                    {"item_id": "dup", "address_raw": "台北市大安區1號"},
                    {"item_id": "dup", "address_raw": "台北市大安區2號"},
                ],
            },
        )
        rec, _ = bundle.job_queue.enqueue(dup_req, correlation_id="corr-dup")
        worker = ODayWorker(persistence=bundle, heartbeat_interval_seconds=60.0)
        assert worker.run_once() is True
        job_record = bundle.job_queue.get(rec.job_id)
        assert job_record.status == JobStatus.FAILED
        assert job_record.delivery_state == JobDeliveryState.DEAD_LETTER
    finally:
        bundle.engine.close()


def test_review_finding_r3_r4_scope_and_submitter_preservation(db_path: str) -> None:
    """Batch API enforces scope aliases, multi-axis scope, and preserves submitter & scope."""
    from fastapi import HTTPException

    from apps.api.oday_api.security.dependencies import principal_from_headers
    from modules.listing.application.intake_authorization import authorize_intake_action

    bundle = _durable_bundle(db_path)
    tenant_id = "00000000-0000-0000-0000-000000000001"
    headers_staff = {
        "x-subject-id": "00000000-0000-0000-0000-000000000101",
        "x-roles": "expansion_user",
        "x-tenant-id": tenant_id,
        "x-heat-zone-ids": "HZ-A",
        "x-region-ids": "REG-A",
        "x-brand-ids": "BRAND-A",
        "x-assigned-area-ids": "AREA-A",
    }
    headers_other_staff = {
        **headers_staff,
        "x-subject-id": "00000000-0000-0000-0000-000000000102",
    }
    headers_wrong_region_staff = {
        **headers_staff,
        "x-region-ids": "REG-B",
    }

    try:
        app = create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle)
        client = TestClient(app)

        resp_conflict_hz = client.post(
            "/api/v1/jobs",
            headers=headers_staff,
            json={
                "job_type": "batch-listing-intake",
                "payload": {
                    "items": [
                        {"item_id": "c1", "address_raw": "synthetic", "heatZoneId": "HZ-A", "heat_zone_id": "HZ-B"},
                    ]
                },
            },
        )
        assert resp_conflict_hz.status_code == 422
        assert resp_conflict_hz.json().get("detail", {}).get("code") == "CONFLICTING_SCOPE_ALIAS"

        resp_denied = client.post(
            "/api/v1/jobs",
            headers=headers_staff,
            json={
                "job_type": "batch-listing-intake",
                "payload": {
                    "items": [
                        {"item_id": "outside", "address_raw": "synthetic outside", "heatZoneId": "HZ-B"},
                        {"item_id": "inside", "address_raw": "synthetic inside", "heatZoneId": "HZ-A"},
                    ]
                },
            },
        )
        assert resp_denied.status_code == 403
        assert resp_denied.json().get("detail") == "SCOPE_DENIED"

        resp_ok = client.post(
            "/api/v1/jobs",
            headers=headers_staff,
            json={
                "job_type": "batch-listing-intake",
                "payload": {
                    "items": [
                        {
                            "item_id": "item-1",
                            "address_raw": "台北市大安區新生南路一段1號",
                            "heatZoneId": "HZ-A",
                            "regionId": "REG-A",
                            "brandId": "BRAND-A",
                            "assignedAreaId": "AREA-A",
                        },
                    ]
                },
            },
        )
        assert resp_ok.status_code == 202
        job_id = resp_ok.json()["job_id"]

        assert ODayWorker(persistence=bundle, heartbeat_interval_seconds=60.0).run_once() is True
        assert bundle.job_queue.get(job_id).status == JobStatus.SUCCEEDED
        assert client.get(f"/api/v1/jobs/{job_id}", headers=headers_staff).status_code == 200
        assert client.get(f"/api/v1/jobs/{job_id}", headers=headers_other_staff).status_code == 403

        intake_id = batch_listing_intake_id(tenant_id, job_id, "item-1")
        intake = bundle.operator_intake_repository_for_tenant(tenant_id).get_intake(intake_id)
        assert intake is not None
        assert intake["heatZoneId"] == "HZ-A"
        assert intake["regionId"] == "REG-A"
        assert intake["brandId"] == "BRAND-A"
        assert intake["assignedAreaId"] == "AREA-A"

        authorize_intake_action(principal_from_headers(headers_staff), "view", resource=intake)
        with pytest.raises(HTTPException) as exc_info:
            authorize_intake_action(
                principal_from_headers(headers_wrong_region_staff), "view", resource=intake
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "SCOPE_DENIED"
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("backend", ["memory", "durable"])
def test_foreground_replay_authorizes_actual_job(db_path, backend):
    bundle = _memory_bundle() if backend == "memory" else _durable_bundle(db_path)
    try:
        client = TestClient(create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle))
        tenant = "review-tenant"
        owner = _auth_headers(tenant, subject="owner")
        request = {"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "idempotency_key": "private-key", "payload": {"items": [{"item_id": "one", "address_raw": "PRIVATE-ADDRESS"}]}}
        first = client.post("/api/v1/jobs", headers=owner, json=request)
        assert first.status_code == 202, first.text
        replay = client.post("/api/v1/jobs", headers=_auth_headers(tenant, subject="other-staff"), json=request)
        assert replay.status_code == 403, replay.text
        legitimate = client.post("/api/v1/jobs", headers=owner, json=request)
        assert legitimate.status_code == 202 and legitimate.json()["created"] is False
        assert legitimate.json()["job_id"] == first.json()["job_id"]
        reserved = client.post("/api/v1/jobs", json={"job_type": "unregistered", "idempotency_key": "batch-listing-intake:v1:review-tenant:private-key", "payload": {}})
        assert reserved.status_code == 422, reserved.text
        bundle.job_queue.enqueue(JobRequest(job_type=BATCH_LISTING_INTAKE_JOB_TYPE, payload={"tenant_id": tenant, "submitter": "owner", "items": [{"item_id": "legacy", "address_raw": "LEGACY-SECRET"}]}, idempotency_key="legacy-key"), correlation_id="legacy")
        legacy = client.post("/api/v1/jobs", json={"job_type": "unregistered", "idempotency_key": "legacy-key", "payload": {}})
        assert legacy.status_code == 401 and "LEGACY-SECRET" not in legacy.text
        scoped = {**request, "idempotency_key": "tail"}
        assert client.post("/api/v1/jobs", headers=_auth_headers("tenant:segment", subject="owner"), json=scoped).status_code == 202
        collision = client.post("/api/v1/jobs", headers=_auth_headers("tenant", subject="owner"), json={**scoped, "idempotency_key": "segment:tail"})
        assert collision.status_code == 202 and collision.json()["created"] is True
        assert collision.json()["job"]["payload"]["tenant_id"] == "tenant"
    finally:
        if getattr(bundle, "engine", None) is not None:
            bundle.engine.close()


@pytest.mark.parametrize("backend", ["memory", "durable"])
def test_foreground_batch_response_masks_raw_values_without_mutating_storage(db_path, backend):
    bundle = _memory_bundle() if backend == "memory" else _durable_bundle(db_path)
    try:
        client = TestClient(create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle))
        tenant = "mask-tenant"
        owner = {**_auth_headers(tenant, subject="owner"), "x-clearance": "PUBLIC"}
        request = {"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "idempotency_key": "mask-key", "payload": {"unclassified_note": "TOP-SECRET", "rows": [{"item_id": "one", "address_raw": "PRIVATE-ADDRESS", "rent_per_month": 1234, "contactPhone": "PRIVATE-PHONE", "unknown_column": "TOP-SECRET"}]}}
        first = client.post("/api/v1/jobs", headers=owner, json=request)
        assert first.status_code == 202, first.text
        job_id = first.json()["job_id"]
        for response in [first, client.post("/api/v1/jobs", headers=owner, json=request)]:
            assert response.status_code == 202
            assert "PRIVATE-ADDRESS" not in response.text and "TOP-SECRET" not in response.text
            assert response.json()["job"]["payload"]["rows"][0]["address_raw"] is None
        original = bundle.job_queue.get(job_id)
        assert original.payload["rows"][0]["address_raw"] == "PRIVATE-ADDRESS"

        def fail_item(*args, **kwargs):
            return None, ItemError(code="INVALID_VALUE", message="PRIVATE-ADDRESS", retryable=True, details={"value": "PRIVATE-PHONE"})

        with patch("apps.worker.oday_worker.handlers._default_batch_listing_item_executor", side_effect=fail_item):
            for _ in range(4):
                assert ODayWorker(persistence=bundle, registry=build_default_registry()).run_once()

        low = {**_auth_headers(tenant, role="auditor", subject="auditor"), "x-clearance": "PUBLIC"}
        response = client.get(f"/api/v1/jobs/{job_id}", headers=low)
        assert response.status_code == 200, response.text
        assert all(value not in response.text for value in ["PRIVATE-ADDRESS", "PRIVATE-PHONE", "TOP-SECRET"])
        assert response.json()["payload"]["receipt"]["items"][0]["error"]["retryable"] is True
        stored = bundle.job_queue.get(job_id)
        assert stored.payload["receipt"]["items"][0]["error"]["message"] == "PRIVATE-ADDRESS"
        high = {**_auth_headers(tenant, subject="owner"), "x-clearance": "RESTRICTED"}
        assert "PRIVATE-ADDRESS" in client.get(f"/api/v1/jobs/{job_id}", headers=high).text
        retry = client.post(f"/api/v1/jobs/{job_id}/retries", headers=owner, json={"retry_scope": "FAILED_ONLY"})
        assert retry.status_code == 202 and "PRIVATE-ADDRESS" not in retry.text
    finally:
        if getattr(bundle, "engine", None) is not None:
            bundle.engine.close()


@pytest.mark.parametrize("backend", ["memory", "durable"])
def test_foreground_denied_enqueue_creates_no_work_and_is_audited(db_path, backend):
    bundle = _memory_bundle() if backend == "memory" else _durable_bundle(db_path)
    try:
        client = TestClient(create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle))
        cases = [({}, "private-tenant", "denied-anonymous", 401),
                 (_auth_headers("other-tenant"), "private-tenant", "denied-foreign", 404)]
        for headers, tenant, key, expected in cases:
            response = client.post("/api/v1/jobs", headers={**headers, "x-correlation-id": key}, json={"job_type": "synthetic-generic", "payload": {"tenant_id": tenant}, "idempotency_key": key})
            assert response.status_code == expected
            assert bundle.job_queue.get_by_idempotency_key(key) is None
            events = bundle.audit_log.list_events(correlation_id=key)
            assert len(events) == 1
            assert events[0].event_type == "job.enqueue" and events[0].outcome == "denied"
            assert events[0].metadata["status_code"] == expected
        denied_batch = client.post("/api/v1/jobs", headers={**_auth_headers("private-tenant", role="auditor"), "x-correlation-id": "denied-batch"}, json={"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {"items": [{"item_id": "one", "address_raw": "PRIVATE"}]}})
        assert denied_batch.status_code == 403
        assert bundle.audit_log.list_events(correlation_id="denied-batch")[0].outcome == "denied"
        accepted = client.post("/api/v1/jobs", headers=_auth_headers("private-tenant"), json={"job_type": "synthetic-generic", "payload": {"tenant_id": "private-tenant"}, "idempotency_key": "allowed-generic"})
        assert accepted.status_code == 202
        calls = []
        registry = JobRegistry()
        registry.register("synthetic-generic", lambda job, persistence: calls.append(job.job_id))
        worker = ODayWorker(persistence=bundle, registry=registry)
        assert worker.run_once() is True
        assert worker.run_once() is False
        assert calls == [accepted.json()["job_id"]]
        if backend == "durable":
            bundle.engine.close()
            bundle = _durable_bundle(db_path)
            assert bundle.audit_log.list_events(correlation_id="denied-anonymous")[0].outcome == "denied"
    finally:
        if getattr(bundle, "engine", None) is not None:
            bundle.engine.close()


@pytest.mark.parametrize("backend", ["memory", "durable"])
def test_foreground_legacy_namespace_replay_preserves_separate_tenants(db_path, backend):
    bundle = _memory_bundle() if backend == "memory" else _durable_bundle(db_path)
    try:
        payload = {"tenant_id": "tenant:segment", "submitter": "owner", "items": [{"item_id": "one", "address_raw": "LEGACY-PRIVATE"}]}
        legacy, _ = bundle.job_queue.enqueue(JobRequest(job_type=BATCH_LISTING_INTAKE_JOB_TYPE, payload=payload, idempotency_key="batch-listing-intake:v1:tenant:segment:tail"), correlation_id="legacy-scoped")
        client = TestClient(create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle))
        body = {"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "idempotency_key": "tail", "payload": {"items": [{"item_id": "one", "address_raw": "ADDRESS"}]}}
        first = client.post("/api/v1/jobs", headers=_auth_headers("tenant:segment", subject="owner"), json=body)
        assert first.status_code == 202 and first.json()["created"] is False
        assert first.json()["job_id"] == legacy.job_id
        other_body = {**body, "idempotency_key": "segment:tail"}
        second = client.post("/api/v1/jobs", headers=_auth_headers("tenant", subject="owner"), json=other_body)
        assert second.status_code == 202 and second.json()["created"] is True
        assert second.json()["job_id"] != legacy.job_id
        for tenant, request, expected_id in [("tenant:segment", body, legacy.job_id), ("tenant", other_body, second.json()["job_id"])]:
            replay = client.post("/api/v1/jobs", headers=_auth_headers(tenant, subject="owner"), json=request)
            assert replay.status_code == 202 and replay.json()["created"] is False
            assert replay.json()["job_id"] == expected_id
        denied = client.post("/api/v1/jobs", headers={**_auth_headers("tenant:segment", subject="different-owner"), "x-correlation-id": "denied-legacy-replay"}, json=body)
        assert denied.status_code == 403
        assert bundle.audit_log.list_events(correlation_id="denied-legacy-replay")[0].outcome == "denied"
    finally:
        if getattr(bundle, "engine", None) is not None:
            bundle.engine.close()


# ==============================================================================
# TEST 8: A batch or its retry never writes where ``assisted_intake_v1_write`` is active
# ==============================================================================
#
# Every flag below is synthetic. The administrative command still refuses to
# enable this one, so the rows are stored through the registry itself; nothing
# here activates, approves or qualifies a real cutover.
CUTOVER_KEY = "assisted_intake_v1_write"
CUTOVER_TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
CUTOVER_SUBMITTER = "00000000-0000-0000-0000-000000000101"
RETIRED = "LEGACY_INTAKE_WRITE_RETIRED"
UNAVAILABLE = "INTAKE_WRITE_POLICY_UNAVAILABLE"
CUTOVER_HEADERS = _auth_headers(CUTOVER_TENANT, subject=CUTOVER_SUBMITTER)


def _store_cutover(bundle, *, tenant=CUTOVER_TENANT, source=BATCH_LISTING_INTAKE_SOURCE_ID,
                   enabled=True, expires_on=None) -> None:
    flag = FeatureFlag(
        key=CUTOVER_KEY, owner="synthetic-owner", enabled=enabled, high_risk=True,
        scope=FlagScope.TENANT_SOURCE, bindings=(FlagScopeBinding(tenant, source),),
        approved_by=frozenset({"synthetic-a", "synthetic-b"}), expires_on=expires_on,
    )
    registry = bundle.feature_flag_registry
    if not bundle.is_durable:
        registry.register(flag)
        return
    flags, version = registry.read_versioned()
    flags[CUTOVER_KEY] = flag
    assert registry.store.compare_and_put(
        COLLECTION, DOCUMENT, registry._encode(flags), expected_version=version) is not None


@pytest.fixture(params=["memory", "durable"])
def cutover_bundle(request, db_path):
    bundle = _memory_bundle_with_intake_repo() if request.param == "memory" else _durable_bundle(db_path)
    yield bundle
    if bundle.engine is not None:
        bundle.engine.close()


def _cutover_client(bundle):
    return TestClient(create_app(job_queue=bundle.job_queue, audit_log=bundle.audit_log, persistence=bundle))


def _batch_worker(bundle):
    return ODayWorker(persistence=bundle, registry=build_default_registry(), heartbeat_interval_seconds=60.0)


def _submit_batch(client, *, headers=None, key="synthetic-batch", **payload):
    items = [{"item_id": f"row-{n}", "address_raw": f"Synthetic batch address {n}"} for n in (1, 2)]
    return client.post("/api/v1/jobs", headers={**(headers or CUTOVER_HEADERS), "Idempotency-Key": key}, json={
        "job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {"items": items, **payload},
    })


def _landed(bundle, tenant=CUTOVER_TENANT):
    repository = (bundle.operator_intake_repository_for_tenant(tenant) if bundle.is_durable
                  else bundle.operator_intake_repository)
    return [row["id"] for row in repository.list_intakes() if row["tenantId"] == tenant]


def _jobs(bundle):
    if bundle.is_durable:
        return [dict(row) for row in bundle.engine.query("SELECT * FROM durable_jobs ORDER BY job_id")]
    return [job.to_dict() for job in bundle.job_queue._jobs.values()]


def _run_until_settled(worker, bundle, job_id) -> int:
    executions = 0
    while bundle.job_queue.get(job_id).status == JobStatus.QUEUED:
        executions += 1
        assert executions <= 10, "The refused batch formed a retry storm"
        assert worker.run_once()
    return executions


def _dead_lettered_batch(bundle, client) -> str:
    """A batch whose items all failed retryably, so only the cutover can refuse its retry."""
    response = _submit_batch(client)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    with patch("apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
               side_effect=TimeoutError("synthetic transient timeout")):
        _run_until_settled(_batch_worker(bundle), bundle, job_id)
    assert bundle.job_queue.get(job_id).status == JobStatus.FAILED
    return job_id


def test_8_cut_over_batch_submission_is_refused_without_a_job(cutover_bundle) -> None:
    bundle, client = cutover_bundle, _cutover_client(cutover_bundle)
    accepted = _submit_batch(client, key="synthetic-before-cutover")
    assert accepted.status_code == 202, accepted.text
    _store_cutover(bundle)
    before = _jobs(bundle)
    refused = _submit_batch(client, key="synthetic-after-cutover")
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"].startswith(RETIRED)
    assert _jobs(bundle) == before
    # The earlier command keeps its receipt; replaying it reserves nothing new.
    replayed = _submit_batch(client, key="synthetic-before-cutover")
    assert replayed.status_code == 202 and replayed.json()["created"] is False, replayed.text
    assert replayed.json()["job_id"] == accepted.json()["job_id"]
    assert _jobs(bundle) == before
    # The binding names one tenant; another tenant's batches are untouched.
    other = _submit_batch(client, headers=_auth_headers(OTHER_TENANT, subject=CUTOVER_SUBMITTER))
    assert other.status_code == 202, other.text
    assert _run_until_settled(_batch_worker(bundle), bundle, other.json()["job_id"]) >= 1
    assert len(_landed(bundle, OTHER_TENANT)) == 2


def test_8_authorization_still_precedes_the_cutover_answer(cutover_bundle) -> None:
    bundle, client = cutover_bundle, _cutover_client(cutover_bundle)
    job_id = _dead_lettered_batch(bundle, client)
    _store_cutover(bundle)
    before = _jobs(bundle)
    auditor = _auth_headers(CUTOVER_TENANT, role="auditor", subject="synthetic-auditor")
    foreign = _auth_headers(OTHER_TENANT, subject=CUTOVER_SUBMITTER)
    colleague = _auth_headers(CUTOVER_TENANT, subject="00000000-0000-0000-0000-000000000102")
    anonymous = client.post("/api/v1/jobs", json={"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {}})
    assert anonymous.status_code == 401
    assert _submit_batch(client, headers=auditor).status_code == 403
    assert _submit_batch(client, headers=foreign, tenant_id=CUTOVER_TENANT).status_code == 403
    for headers, expected in ((None, 401), (auditor, 403), (colleague, 403), (foreign, 404)):
        denied = client.post(f"/api/v1/jobs/{job_id}/retries", headers=headers)
        assert denied.status_code == expected, denied.text
        assert RETIRED not in denied.text
    assert _jobs(bundle) == before


def test_8_batch_queued_before_the_cutover_dead_letters_once_without_rows(cutover_bundle) -> None:
    bundle, client = cutover_bundle, _cutover_client(cutover_bundle)
    job_id = _submit_batch(client).json()["job_id"]
    _store_cutover(bundle)
    assert _run_until_settled(_batch_worker(bundle), bundle, job_id) == 1
    job = bundle.job_queue.get(job_id)
    assert job.status == JobStatus.FAILED and job.delivery_state == JobDeliveryState.DEAD_LETTER
    assert job.error_message.startswith(RETIRED)
    receipt = DurableJobReceipt.from_dict(job.payload["receipt"])
    assert receipt.status == "FAILED" and receipt.summary.succeeded_count == 0
    assert {(item.error.code, item.error.retryable, item.result_ref) for item in receipt.items} == {
        (RETIRED, False, None)}
    assert _landed(bundle) == [] and _completion_audits(bundle) == []


@pytest.mark.parametrize("after_item", ["row-1", "row-2"])
def test_8_batch_admitted_before_the_cutover_is_rechecked_before_it_commits(after_item) -> None:
    """Without SQL nothing holds the flag, so the batch must look again and undo its rows.

    After ``row-1`` the next row's own check refuses. After ``row-2`` only the
    check before the commit is left. PostgreSQL holds the flag row instead; see
    ``test_operator_intake_job_access_postgresql.py``.
    """
    bundle = _memory_bundle_with_intake_repo()
    job_id = _submit_batch(_cutover_client(bundle)).json()["job_id"]

    def land_then_cut_over(item, tenant, persistence, **context):
        landed = _default_batch_listing_item_executor(item, tenant, persistence, **context)
        if item["item_id"] == after_item:
            assert _landed(bundle)
            _store_cutover(bundle)
        return landed

    with patch("apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
               side_effect=land_then_cut_over):
        assert _run_until_settled(_batch_worker(bundle), bundle, job_id) == 1
    job = bundle.job_queue.get(job_id)
    assert job.status == JobStatus.FAILED and job.delivery_state == JobDeliveryState.DEAD_LETTER
    assert job.error_message.startswith(RETIRED)
    assert _landed(bundle) == [] and _completion_audits(bundle) == []


def test_8_cut_over_batch_retry_changes_nothing_until_the_flag_is_off(cutover_bundle) -> None:
    bundle, client = cutover_bundle, _cutover_client(cutover_bundle)
    job_id = _dead_lettered_batch(bundle, client)
    _store_cutover(bundle)
    before, audits = _jobs(bundle), len(bundle.audit_log.list_events())
    refused = client.post(f"/api/v1/jobs/{job_id}/retries", headers=CUTOVER_HEADERS)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"].startswith(RETIRED)
    assert _jobs(bundle) == before and _landed(bundle) == []
    assert len(bundle.audit_log.list_events()) == audits
    _store_cutover(bundle, enabled=False)
    retried = client.post(f"/api/v1/jobs/{job_id}/retries", headers=CUTOVER_HEADERS)
    assert retried.status_code == 202, retried.text
    assert _run_until_settled(_batch_worker(bundle), bundle, job_id) == 1
    assert bundle.job_queue.get(job_id).status == JobStatus.SUCCEEDED and len(_landed(bundle)) == 2


@pytest.mark.parametrize("state", [
    {"enabled": False}, {"expires_on": date.today() - timedelta(days=1)},
    {"tenant": OTHER_TENANT}, {"source": "synthetic.other-source"},
], ids=["disabled", "expired", "other-tenant", "other-source"])
def test_8_inactive_flag_states_keep_submission_execution_and_retry(cutover_bundle, state) -> None:
    bundle, client = cutover_bundle, _cutover_client(cutover_bundle)
    _store_cutover(bundle, **state)
    job_id = _dead_lettered_batch(bundle, client)
    retried = client.post(f"/api/v1/jobs/{job_id}/retries", headers=CUTOVER_HEADERS)
    assert retried.status_code == 202, retried.text
    assert retried.json() == {
        "job_id": job_id, "status": "queued", "retry_scope": "FAILED_ONLY", "retried_items_count": 2,
    }
    assert _run_until_settled(_batch_worker(bundle), bundle, job_id) == 1
    assert bundle.job_queue.get(job_id).status == JobStatus.SUCCEEDED
    assert len(_landed(bundle)) == 2 and len(_completion_audits(bundle)) == 1


def test_8_unreadable_flag_owner_refuses_batch_writes_and_recovers(db_path) -> None:
    bundle = _durable_bundle(db_path)
    try:
        client = _cutover_client(bundle)
        failed = _dead_lettered_batch(bundle, client)
        queued = _submit_batch(client, key="synthetic-queued").json()["job_id"]
        bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ?", (COLLECTION,))
        before = _jobs(bundle)
        refusals = (_submit_batch(client, key="synthetic-new"),
                    client.post(f"/api/v1/jobs/{failed}/retries", headers=CUTOVER_HEADERS))
        for refused in refusals:
            assert refused.status_code == 503 and refused.json()["detail"] == UNAVAILABLE, refused.text
        assert _jobs(bundle) == before
        # An owner may come back, so the job keeps the ordinary bounded retries.
        assert _run_until_settled(_batch_worker(bundle), bundle, queued) == 4
        job = bundle.job_queue.get(queued)
        assert job.status == JobStatus.FAILED and job.error_message == UNAVAILABLE
        assert _landed(bundle) == [] and _completion_audits(bundle) == []
        bundle.feature_flag_registry.initialize_defaults()
        retried = client.post(f"/api/v1/jobs/{queued}/retries", headers=CUTOVER_HEADERS)
        assert retried.status_code == 202, retried.text
        assert _run_until_settled(_batch_worker(bundle), bundle, queued) == 1
        assert len(_landed(bundle)) == 2
    finally:
        bundle.engine.close()


def _unresolved_batch(tmp_path, *, written: bool, attempts: int):
    """A batch whose completion audit has no confirmed WORM outcome yet."""
    from dataclasses import replace

    from shared.audit.worm import AuditWormSinkError, LocalAppendOnlyWormSink

    sink = LocalAppendOnlyWormSink(tmp_path / "audit-worm")
    bundle = replace(_memory_bundle(worm_sink=sink), operator_intake_repository=InMemoryAssistedIntakeRepository())
    client, worker = _cutover_client(bundle), _batch_worker(bundle)
    job_id = _submit_batch(client).json()["job_id"]
    real_write, real_lookup = sink.write_audit_event, sink.lookup_audit_event

    def lose_response(event):
        if event.event_type != "batch.listing_intake.completed":
            return real_write(event)
        if written:
            real_write(event)
        raise AuditWormSinkError("synthetic lost response")

    def fail_readback(event):
        if event.job_id == job_id:
            raise AuditWormSinkError("synthetic readback outage")
        return real_lookup(event)

    with patch.object(sink, "write_audit_event", side_effect=lose_response), patch.object(
        sink, "lookup_audit_event", side_effect=fail_readback,
    ):
        for _ in range(attempts):
            assert worker.run_once() is True
    (event,) = bundle.audit_log.unresolved_events()
    assert _landed(bundle) == [] and bundle.job_queue.get_pending_commit(job_id) is not None
    return bundle, client, worker, sink, job_id, event


def test_8_pending_batch_already_in_worm_completes_once_after_the_cutover(tmp_path) -> None:
    """The immutable success was decided before the cutover; dropping its rows would contradict it."""
    bundle, _, worker, sink, job_id, event = _unresolved_batch(tmp_path, written=True, attempts=1)
    _store_cutover(bundle)
    with patch.object(sink, "write_audit_event", side_effect=AssertionError("must not write a second event")):
        assert worker.run_once() is True
    assert bundle.job_queue.get(job_id).status == JobStatus.SUCCEEDED
    assert len(_landed(bundle)) == 2
    assert [row.event_id for row in _completion_audits(bundle)] == [event.event_id]
    assert bundle.job_queue.get_pending_commit(job_id) is None and bundle.audit_log.unresolved_events() == ()
    assert worker.run_once() is False


def test_8_pending_batch_absent_from_worm_is_refused_after_the_cutover(tmp_path) -> None:
    bundle, client, worker, sink, job_id, event = _unresolved_batch(tmp_path, written=False, attempts=1)
    _store_cutover(bundle)
    with patch.object(sink, "write_audit_event", side_effect=AssertionError("must not record a new success")):
        assert worker.run_once() is True
    job = bundle.job_queue.get(job_id)
    assert job.status == JobStatus.FAILED and job.delivery_state == JobDeliveryState.DEAD_LETTER
    assert job.error_message.startswith(RETIRED)
    assert {item["error"]["code"] for item in job.payload["receipt"]["items"]} == {RETIRED}
    assert _landed(bundle) == [] and _completion_audits(bundle) == []
    assert sink.lookup_audit_event(event) is None
    # Nothing is left undecided, so later audits are no longer blocked.
    assert bundle.job_queue.get_pending_commit(job_id) is None and bundle.audit_log.unresolved_events() == ()
    assert _submit_batch(client, headers=_auth_headers(OTHER_TENANT, subject=CUTOVER_SUBMITTER)).status_code == 202
    assert bundle.audit_log.verify_chain().ok is True


def test_8_unreadable_flag_owner_leaves_a_pending_batch_undecided(tmp_path) -> None:
    from dataclasses import replace

    bundle, _, _, _, job_id, event = _unresolved_batch(tmp_path, written=True, attempts=1)
    pending = bundle.job_queue.get_pending_commit(job_id)
    blind = replace(bundle, feature_flag_registry=UnavailableFeatureFlagRegistry())
    assert _batch_worker(blind).run_once() is True
    job = bundle.job_queue.get(job_id)
    assert job.status == JobStatus.QUEUED and job.error_message == UNAVAILABLE
    assert bundle.job_queue.get_pending_commit(job_id) == pending
    assert bundle.audit_log.unresolved_events() == (event,) and _landed(bundle) == []
    assert _batch_worker(bundle).run_once() is True
    assert bundle.job_queue.get(job_id).status == JobStatus.SUCCEEDED and len(_landed(bundle)) == 2


def test_8_refused_retry_keeps_a_dead_lettered_pending_batch_recoverable(tmp_path) -> None:
    bundle, client, worker, _, job_id, event = _unresolved_batch(tmp_path, written=True, attempts=4)
    assert bundle.job_queue.get(job_id).status == JobStatus.FAILED
    _store_cutover(bundle)
    before, pending = _jobs(bundle), bundle.job_queue.get_pending_commit(job_id)
    refused = client.post(f"/api/v1/jobs/{job_id}/retries", headers=CUTOVER_HEADERS)
    assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
    assert _jobs(bundle) == before and bundle.job_queue.get_pending_commit(job_id) == pending
    assert bundle.audit_log.unresolved_events() == (event,)
    _store_cutover(bundle, enabled=False)
    assert client.post(f"/api/v1/jobs/{job_id}/retries", headers=CUTOVER_HEADERS).status_code == 202
    assert worker.run_once() is True
    assert bundle.job_queue.get(job_id).status == JobStatus.SUCCEEDED and len(_landed(bundle)) == 2
    assert [row.event_id for row in _completion_audits(bundle)] == [event.event_id]
