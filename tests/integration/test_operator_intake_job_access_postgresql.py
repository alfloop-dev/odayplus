"""Canonical authority and transactional retry for the generic single-job API."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from apps.worker.oday_worker import handlers
from apps.worker.oday_worker.main import ODayWorker
from shared.infrastructure.persistence.feature_flags import COLLECTION
from shared.jobs import JobRequest, JobStatus
from shared.jobs.queue import JobDeliveryState
from tests.intake_registry_fixture import MANAGER, OWNER, TENANT
from tests.integration.test_intake_registry_calendar_postgresql import _bundle
from tests.integration.test_network_listing_mutation_atomicity import (
    FAULTS,
    INACTIVE,
    KEY,
    RETIRED,
    UNAVAILABLE,
    ObservesDenials,
    RejectsDenials,
    _access_events,
    _break_flag_owner,
    _business_rows,
    _refused_and_recorded_once,
    _run_until_settled,
    _store_flag,
    _wait_for_blocked_statement,
)
from tests.integration.test_network_listing_mutation_atomicity import _client as _wired_operator
from tests.integration.test_operator_intake_workflow_postgresql import (
    BASE,
    _client,
    _headers,
    _seed_historical_submission,
    _snapshot,
    _synthetic_approved_policy,
    bridge_database,
)

pytestmark = pytest.mark.requires_live_env
# Explicit fixture import makes the isolated database setup available here.
assert bridge_database


def _failed_submission(bundle):
    record = _seed_historical_submission(
        bundle, "https://example.invalid/single-job", linked_job=True,
    )
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    with store.transaction():
        store.intakes[record["id"]]["state"] = "FAILED"
        store.intakes[record["id"]]["version"] += 1
        store.flush()
    bundle.job_queue.update_status(record["jobId"], JobStatus.FAILED)
    return record


def test_single_job_read_and_retry_use_canonical_owner_and_complete_scope(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _failed_submission(bundle)
        job_id, iid = record["jobId"], record["id"]
        client = TestClient(create_app(persistence=bundle))
        before, job_before = _snapshot(bundle), bundle.job_queue.get(job_id).to_dict()
        for headers, expected in (
            (_headers(OWNER), 403),  # Same tenant, unrelated staff.
            ({**_headers(), "x-region-ids": "other-region"}, 403),
            ({**_headers(), "x-assigned-area-ids": "other-area"}, 403),
            ({**_headers(), "x-store-ids": "other-store"}, 403),
            ({**_headers(), "x-heat-zone-ids": "other-zone"}, 403),
            (_headers(tenant=str(uuid4())), 404),
        ):
            for prefix in ("/jobs", "/api/v1/jobs"):
                read = client.get(f"{prefix}/{job_id}", headers=headers)
                assert read.status_code == expected, read.text
                retry = client.post(f"{prefix}/{job_id}/retries", headers=headers)
                assert retry.status_code == expected, retry.text
        assert _snapshot(bundle) == before
        assert bundle.job_queue.get(job_id).to_dict() == job_before
        allowed = client.get(f"/api/v1/jobs/{job_id}", headers=_headers())
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["job_id"] == job_id
        # A payload-supplied owner/scope cannot replace the canonical record.
        job = bundle.job_queue.get(job_id)
        bundle.job_queue.update_status(job_id, JobStatus.FAILED, payload={
            **job.payload, "owner": OWNER, "submitter": OWNER,
            "regionId": "other-region", "assignedAreaId": "other-area",
        })
        assert client.get(f"/api/v1/jobs/{job_id}", headers=_headers(OWNER)).status_code == 403
        assert client.get(f"/api/v1/jobs/{job_id}", headers=_headers()).status_code == 200
        # The actual assigned subject can also read the same canonical job.
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        with store.transaction():
            assignment = store.assignments[store.intakes[iid]["assignment_id"]]
            assignment["owner_subject_id"] = OWNER
            assignment["status"] = "ASSIGNED"
            assignment["version"] += 1
            store.flush()
        assert client.get(f"/api/v1/jobs/{job_id}", headers=_headers(OWNER)).status_code == 200
        # Reverse link is required; a copied payload is not a second authority.
        forged, _ = bundle.job_queue.enqueue(JobRequest(
            job_type="assisted-listing-intake", payload=deepcopy(job.payload),
            idempotency_key="synthetic-forged-single-job",
        ), correlation_id=str(uuid4()))
        for path in (f"/api/v1/jobs/{forged.job_id}", f"/jobs/{forged.job_id}"):
            assert client.get(path, headers=_headers()).status_code == 404
            assert client.post(path + "/retries", headers=_headers()).status_code == 404
        bundle.job_queue.update_status(job_id, JobStatus.FAILED, payload={
            **job.payload, "intake_id": str(uuid4()),
        })
        assert client.get(f"/api/v1/jobs/{job_id}", headers=_headers()).status_code == 404
    finally:
        bundle.engine.close()


def test_single_job_retry_uses_the_operator_transaction_and_actor_bound_replay(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _failed_submission(bundle)
        iid, job_id = record["id"], record["jobId"]
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        with store.transaction():
            store.intakes[iid]["scope"]["store_id"] = "permitted-store"
            store.intakes[iid]["version"] += 1
            store.flush()
    finally:
        bundle.engine.close()
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = TestClient(create_app(persistence=bundle))
        headers = {**_headers(key="synthetic-generic-single-job-retry"), "x-store-ids": "permitted-store"}
        missing_key = {key: value for key, value in headers.items() if key != "Idempotency-Key"}
        assert client.post(f"/api/v1/jobs/{job_id}/retries", headers=missing_key).status_code == 422
        assert client.post(f"/api/v1/jobs/{job_id}/retries", headers=headers,
                           json={"retry_scope": "INVALID"}).status_code == 422
        before = _snapshot(bundle)
        response = client.post(f"/api/v1/jobs/{job_id}/retries", headers=headers,
                               json={"retry_scope": "FAILED_ONLY"})
        assert response.status_code == 202, response.text
        assert response.json() == {
            "job_id": job_id, "status": "queued", "retry_scope": "FAILED_ONLY", "retried_items_count": 1,
        }
        job_after = bundle.job_queue.get(job_id)
        after = _snapshot(bundle)
        assert job_after.status == JobStatus.QUEUED
        assert after[0][iid]["state"] == "SUBMITTED" and after[0][iid]["version"] == 4
        assert after[0][iid]["assignment_id"] == before[0][iid]["assignment_id"]
        assert after[0][iid]["sla_instance_id"] == before[0][iid]["sla_instance_id"]
        assert after[0][iid]["operator_presentation"]["auditEvents"][-1]["actorName"] == MANAGER
        replay = client.post(f"/jobs/{job_id}/retries", headers=headers)
        assert replay.status_code == 202 and replay.json() == response.json()
        assert _snapshot(bundle) == after
        assert bundle.job_queue.get(job_id).to_dict() == job_after.to_dict()
        # The operator endpoint shares the exact persisted replay, not a second command.
        operator_replay = _client(bundle).post(f"{BASE}/intake/{iid}/retry", headers=headers, json={})
        assert operator_replay.status_code == 200, operator_replay.text
        assert operator_replay.json()["version"] == 4
        assert _snapshot(bundle) == after
        assert bundle.job_queue.get(job_id).to_dict() == job_after.to_dict()
        fresh = client.post(f"/api/v1/jobs/{job_id}/retries", headers=_headers(key="new-key"))
        assert fresh.status_code == 409, fresh.text
    finally:
        bundle.engine.close()


def test_single_job_retry_rolls_back_queue_and_intake_when_receipt_write_fails(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _failed_submission(bundle)
        client = TestClient(create_app(persistence=bundle))
        job_id = record["jobId"]
        before, job_before = _snapshot(bundle), bundle.job_queue.get(job_id).to_dict()
        original = bundle.assisted_intake_store._store.put

        def fail(collection, key, value, **kwargs):
            if collection.startswith("operator.idempotency_cache"):
                raise RuntimeError("synthetic generic retry receipt failure")
            return original(collection, key, value, **kwargs)

        monkeypatch.setattr(bundle.assisted_intake_store._store, "put", fail)
        with pytest.raises(RuntimeError, match="synthetic generic retry receipt failure"):
            client.post(f"/api/v1/jobs/{job_id}/retries", headers=_headers(key="synthetic-rollback"))
        assert _snapshot(bundle) == before
        assert bundle.job_queue.get(job_id).to_dict() == job_before
    finally:
        bundle.engine.close()


def test_single_job_retry_refuses_nonretryable_and_active_linked_jobs(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _failed_submission(bundle)
        client = TestClient(create_app(persistence=bundle))
        job_id, iid = record["jobId"], record["id"]
        for state in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED, JobStatus.CANCELLED):
            bundle.job_queue.update_status(job_id, state)
            before, job_before = _snapshot(bundle), bundle.job_queue.get(job_id).to_dict()
            response = client.post(f"/api/v1/jobs/{job_id}/retries", headers=_headers(key=f"reject-{state.value}"))
            assert response.status_code == 409, response.text
            assert _snapshot(bundle) == before
            assert bundle.job_queue.get(job_id).to_dict() == job_before
        bundle.job_queue.update_status(job_id, JobStatus.FAILED)
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        with store.transaction():
            store.intakes[iid]["operator_presentation"]["failure"] = {
                "code": "PERMANENT_SYNTHETIC_FAILURE", "retryable": False,
            }
            store.intakes[iid]["version"] += 1
            store.flush()
        before, job_before = _snapshot(bundle), bundle.job_queue.get(job_id).to_dict()
        for scope in ("FAILED_ONLY", "FAILED_RETRYABLE_ONLY"):
            response = client.post(f"/api/v1/jobs/{job_id}/retries", headers=_headers(key=scope),
                                   json={"retry_scope": scope})
            assert response.status_code == 409, response.text
            assert _snapshot(bundle) == before
            assert bundle.job_queue.get(job_id).to_dict() == job_before
    finally:
        bundle.engine.close()


def test_generic_and_operator_retry_recheck_fresh_ownership_and_scope_before_write(bridge_database, monkeypatch):
    from modules.opsboard.application.network_listings import NetworkListingService

    bundle = _bundle(bridge_database, monkeypatch)
    revocation_bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _failed_submission(bundle)
        generic = TestClient(create_app(persistence=bundle))
        operator = _client(bundle)
        iid, job_id = record["id"], record["jobId"]
        store = bundle.assisted_intake_store
        revocation_store = revocation_bundle.assisted_intake_store
        assert revocation_store._engine is not store._engine
        original = NetworkListingService.retry_intake
        revoked = {}

        def revoke_after_route_authorization(service, *args, **kwargs):
            # A distinct writer commits the revocation. Putting it inside the
            # request's SQL transaction would undo it when that request denies.
            revocation_store.refresh(TENANT)
            with revocation_store.transaction():
                canonical = revocation_store.intakes[iid]
                if revoked["axis"] == "owner":
                    assignment = revocation_store.assignments[canonical["assignment_id"]]
                    assignment["owner_subject_id"] = MANAGER
                    assignment["version"] += 1
                else:
                    canonical["scope"]["heat_zone_id"] = "revoked-zone"
                canonical["version"] += 1
                revocation_store.flush()
            revoked["snapshot"] = _snapshot(bundle)
            return original(service, *args, **kwargs)

        monkeypatch.setattr(NetworkListingService, "retry_intake", revoke_after_route_authorization)
        for client, path in ((generic, f"/api/v1/jobs/{job_id}/retries"),
                             (operator, f"{BASE}/intake/{iid}/retry")):
            for axis in ("owner", "scope"):
                store.refresh(TENANT)
                with store.transaction():
                    canonical = store.intakes[iid]
                    canonical["scope"]["heat_zone_id"] = "permitted-zone"
                    canonical["version"] += 1
                    assignment = store.assignments[canonical["assignment_id"]]
                    assignment["owner_subject_id"] = OWNER
                    assignment["status"] = "ASSIGNED"
                    assignment["version"] += 1
                    store.flush()
                revoked["axis"] = axis
                job_before = bundle.job_queue.get(job_id).to_dict()
                response = client.post(path, json={}, headers={
                    **_headers(OWNER, key=f"fresh-{axis}"), "x-heat-zone-ids": "permitted-zone",
                })
                assert response.status_code == 403, response.text
                assert _snapshot(bundle) == revoked["snapshot"]
                assert bundle.job_queue.get(job_id).to_dict() == job_before
    finally:
        revocation_bundle.engine.close()
        bundle.engine.close()


# --- The generic job API and the batch worker stop where the target is authoritative ---
#
# Synthetic flag rows only; the administrative enable refusal is unchanged.

BATCH_SOURCE = handlers.BATCH_LISTING_INTAKE_SOURCE_ID


def _submit_batch(client, *, key="synthetic-batch", headers=None):
    return client.post("/api/v1/jobs", headers=headers or _headers(key=key), json={
        "job_type": handlers.BATCH_LISTING_INTAKE_JOB_TYPE,
        "payload": {"items": [{"item_id": f"row-{n}", "address_raw": f"Synthetic batch address {n}"}
                              for n in (1, 2)]},
    })


def _batch_rows(bundle):
    return bundle.operator_intake_repository_for_tenant(TENANT).list_intakes()


def _run_batch(bundle, job_id):
    """Execute only this batch; unrelated synthetic delivery rows are parked."""
    bundle.engine.execute("UPDATE durable_jobs SET status = ? WHERE job_id <> ? AND status = ?",
                          (JobStatus.CANCELLED.value, job_id, JobStatus.QUEUED.value))
    worker = ODayWorker(persistence=bundle, worker_id="synthetic-batch-worker")
    executions = 0
    while bundle.job_queue.get(job_id).status == JobStatus.QUEUED:
        executions += 1
        assert executions <= 10, "The refused batch formed a retry storm"
        assert worker.run_once()
    return executions, bundle.job_queue.get(job_id)


def _retryable(bundle, client, kind):
    """A failed job that its owner may retry, and the source its rows record."""
    if kind in {"assisted", "stopped"}:
        record = _failed_submission(bundle)
        if kind == "stopped":
            _edit_case(bundle, record["id"], state="SUBMITTED")
        return record["jobId"], bundle.assisted_intake_store.intakes[record["id"]]["source_id"]
    response = _submit_batch(client)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    with patch.object(handlers, "_default_batch_listing_item_executor", side_effect=TimeoutError("synthetic")):
        _, job = _run_batch(bundle, job_id)
    assert job.status == JobStatus.FAILED
    return job_id, BATCH_SOURCE


def _retry(client, job_id, key="synthetic-cutover-retry"):
    return client.post(f"/api/v1/jobs/{job_id}/retries", headers=_headers(key=key))


def _retry_audits(bundle):
    return [event for event in bundle.audit_log.list_events() if event.event_type == "job.retry"]


@pytest.mark.parametrize("kind", ["assisted", "batch"])
def test_cut_over_job_retry_is_refused_before_any_write_and_other_source_still_works(
    bridge_database, monkeypatch, kind,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = TestClient(create_app(persistence=bundle))
        job_id, source = _retryable(bundle, client, kind)
        _store_flag(bundle.feature_flag_registry, source=source)
        before = _business_rows(bundle.engine)
        for headers, expected in ((None, 401), (_headers(OWNER), 403), (_headers(tenant=str(uuid4())), 404)):
            denied = client.post(f"/api/v1/jobs/{job_id}/retries", headers=headers)
            assert denied.status_code == expected and RETIRED not in denied.text, denied.text
        refused = _retry(client, job_id)
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
        assert _business_rows(bundle.engine) == before and not _retry_audits(bundle)
        _store_flag(bundle.feature_flag_registry, source="synthetic.other-source")
        accepted = _retry(client, job_id)
        assert accepted.status_code == 202, accepted.text
        assert bundle.job_queue.get(job_id).status == JobStatus.QUEUED
        if kind == "assisted":
            # A completed command replays its receipt; it writes nothing again.
            _store_flag(bundle.feature_flag_registry, source=source)
            after = _business_rows(bundle.engine)
            replayed = _retry(client, job_id)
            assert replayed.status_code == 202 and replayed.json() == accepted.json(), replayed.text
            assert _business_rows(bundle.engine) == after
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("state", INACTIVE)
@pytest.mark.parametrize("kind", ["assisted", "batch"])
def test_inactive_flag_states_keep_the_job_retry_result(bridge_database, monkeypatch, kind, state):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = TestClient(create_app(persistence=bundle))
        job_id, source = _retryable(bundle, client, kind)
        if INACTIVE[state] is not None:
            _store_flag(bundle.feature_flag_registry, **{"source": source, **INACTIVE[state]})
        accepted = _retry(client, job_id)
        assert accepted.status_code == 202, accepted.text
        assert accepted.json() == {"job_id": job_id, "status": "queued", "retry_scope": "FAILED_ONLY",
                                   "retried_items_count": 1 if kind == "assisted" else 2}
        assert bundle.job_queue.get(job_id).status == JobStatus.QUEUED
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("kind", ["assisted", "batch"])
def test_unreadable_flag_owner_refuses_job_retry_and_batch_submission(bridge_database, monkeypatch, kind):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = TestClient(create_app(persistence=bundle))
        job_id, _ = _retryable(bundle, client, kind)
        bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ?", (COLLECTION,))
        before = _business_rows(bundle.engine)
        for refused in (_retry(client, job_id), _submit_batch(client, key="synthetic-no-owner")):
            assert refused.status_code == 503 and refused.json()["detail"] == UNAVAILABLE, refused.text
        assert _business_rows(bundle.engine) == before and not _retry_audits(bundle)
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("command", ["submit", "retry-assisted", "retry-stopped", "retry-batch"])
def test_job_command_waits_for_an_uncommitted_activation_then_refuses(bridge_database, monkeypatch, command):
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        client = TestClient(create_app(persistence=bundle))
        source, send = BATCH_SOURCE, lambda: _submit_batch(client, key="synthetic-waiting-batch")
        if command != "submit":
            job_id, source = _retryable(bundle, client, command.removeprefix("retry-"))
            send = lambda: _retry(client, job_id)  # noqa: E731
        before = _business_rows(bundle.engine)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with admin.engine.transaction():
                _store_flag(admin.feature_flag_registry, source=source)
                write = pool.submit(send)
                _wait_for_blocked_statement(bridge_database, "FOR SHARE")
                assert not write.done()
            refused = write.result(timeout=30)
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()
        admin.engine.close()


def test_batch_queued_before_the_cutover_dead_letters_once_on_postgresql(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = TestClient(create_app(persistence=bundle))
        job_id = _submit_batch(client).json()["job_id"]
        _store_flag(bundle.feature_flag_registry, source=BATCH_SOURCE)
        executions, job = _run_batch(bundle, job_id)
        assert executions == 1
        assert job.status == JobStatus.FAILED and job.delivery_state == JobDeliveryState.DEAD_LETTER
        assert job.error_message.startswith(RETIRED)
        assert {item["error"]["code"] for item in job.payload["receipt"]["items"]} == {RETIRED}
        assert _batch_rows(bundle) == []
        assert not [event for event in bundle.audit_log.list_events()
                    if event.event_type == "batch.listing_intake.completed"]
    finally:
        bundle.engine.close()


def test_flag_activation_waits_for_an_admitted_batch_to_commit(bridge_database, monkeypatch):
    """The batch holds the flag row from its first check, so the recheck before commit still agrees."""
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    admitted, release = Event(), Event()
    land = handlers._default_batch_listing_item_executor

    def hold_after_landing(*args, **kwargs):
        landed = land(*args, **kwargs)
        admitted.set()
        assert release.wait(60), "Synthetic batch coordination timed out"
        return landed

    try:
        client = TestClient(create_app(persistence=bundle))
        job_id = _submit_batch(client).json()["job_id"]
        with monkeypatch.context() as context, ThreadPoolExecutor(max_workers=2) as pool:
            context.setattr(handlers, "_default_batch_listing_item_executor", hold_after_landing)
            try:
                run = pool.submit(_run_batch, bundle, job_id)
                assert admitted.wait(30)
                change = pool.submit(_store_flag, admin.feature_flag_registry, source=BATCH_SOURCE)
                _wait_for_blocked_statement(bridge_database, "UPDATE durable_documents SET data")
                assert not change.done() and not run.done()
            finally:
                release.set()
            executions, job = run.result(timeout=60)
            change.result(timeout=30)
        assert executions == 1 and job.status == JobStatus.SUCCEEDED, job.error_message
        assert len(_batch_rows(bundle)) == 2
        refused = _submit_batch(client, key="synthetic-after-activation")
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
    finally:
        release.set()
        bundle.engine.close()
        admin.engine.close()


@pytest.mark.parametrize("command", [
    "retry-assisted", "retry-stopped", "operator-stopped", "retry-batch", "submit", "execute",
])
def test_job_command_and_flag_disable_finish_when_they_interleave(bridge_database, monkeypatch, command):
    """The flag owner locks its row, then the audit chain; no command may hold them the other way."""
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    at_flag, row_held = Event(), Event()
    writer, owner = bundle.feature_flag_registry, admin.feature_flag_registry
    read_flag, put_flag = writer.is_enabled, owner.store.compare_and_put

    def read_after_disable_holds_the_row(*args, **kwargs):
        at_flag.set()
        assert row_held.wait(30), "Synthetic disable coordination timed out"
        return read_flag(*args, **kwargs)

    def put_then_report(*args, **kwargs):
        stored = put_flag(*args, **kwargs)
        row_held.set()
        return stored

    try:
        client = TestClient(create_app(persistence=bundle))
        if command.startswith("retry-"):
            job_id, _ = _retryable(bundle, client, command.removeprefix("retry-"))
            send = lambda: _retry(client, job_id).status_code == 202  # noqa: E731
        elif command == "operator-stopped":
            job_id, _ = _retryable(bundle, client, "stopped")
            requeue = _requeue("operator", bundle, monkeypatch,
                               {"id": bundle.job_queue.get(job_id).payload["intake_id"], "jobId": job_id})
            send = lambda: requeue().status_code == 200  # noqa: E731
        elif command == "submit":
            send = lambda: _submit_batch(client).status_code == 202  # noqa: E731
        else:
            job_id = _submit_batch(client).json()["job_id"]
            send = lambda: _run_batch(bundle, job_id)[1].status == JobStatus.SUCCEEDED  # noqa: E731
        _store_flag(owner, source="synthetic.other-source")
        seen = _access_events(bundle)
        with monkeypatch.context() as context, ThreadPoolExecutor(max_workers=2) as pool:
            context.setattr(writer, "is_enabled", read_after_disable_holds_the_row)
            context.setattr(owner.store, "compare_and_put", put_then_report)
            write = pool.submit(send)
            assert at_flag.wait(30)
            change = pool.submit(
                owner.execute, "disable", KEY, actor="synthetic-admin", correlation_id="synthetic-disable",
                audit_log=admin.audit_log, queue=admin.job_queue)
            # Neither side may be aborted as a deadlock victim.
            change.result(timeout=60)
            assert write.result(timeout=60)
        assert not owner.read_versioned()[0][KEY].enabled
        assert len(bundle.audit_log.list_events(correlation_id="synthetic-disable")) == 1
        if command in {"retry-assisted", "retry-stopped"}:
            assert [event.outcome for event in _access_events(bundle, seen)] == ["allow"]
    finally:
        row_held.set()
        bundle.engine.close()
        admin.engine.close()


def test_retry_grant_lost_before_the_row_lock_is_denied_and_audited(bridge_database, monkeypatch):
    from modules.opsboard.application.network_listings import NetworkListingService

    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    original = NetworkListingService.retry_intake
    try:
        record = _failed_submission(bundle)
        client = TestClient(create_app(persistence=bundle))
        headers = {**_headers(), "x-heat-zone-ids": "permitted-zone"}

        def move_to(zone):
            store = admin.assisted_intake_store
            store.refresh(TENANT)
            with store.transaction():
                store.intakes[record["id"]]["scope"]["heat_zone_id"] = zone
                store.intakes[record["id"]]["version"] += 1
                store.flush()

        def move_first(service, *args, **kwargs):
            move_to("moved-zone")
            return original(service, *args, **kwargs)

        move_to("permitted-zone")
        monkeypatch.setattr(NetworkListingService, "retry_intake", move_first)
        seen = _access_events(bundle)
        denied = client.post(f"/api/v1/jobs/{record['jobId']}/retries", headers=headers)
        assert denied.status_code == 403 and denied.json()["detail"] == "SCOPE_DENIED", denied.text
        assert [event.outcome for event in _access_events(bundle, seen)] == ["allow", "deny"]
        assert bundle.job_queue.get(record["jobId"]).status == JobStatus.FAILED
    finally:
        bundle.engine.close()
        admin.engine.close()


@pytest.mark.parametrize("fault", [*FAULTS, "rejected"])
@pytest.mark.parametrize("command", ["submit", "retry-assisted", "retry-batch"])
def test_unusable_flag_owner_job_refusal_is_recorded_once(bridge_database, monkeypatch, command, fault):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        audit_log = ObservesDenials(bundle.engine)
        composed = replace(bundle, audit_log=audit_log,
                           **({"feature_flag_registry": None} if fault == "missing" else {}))
        client, resource = TestClient(create_app(persistence=composed)), "listing_collection"
        if command == "submit":
            send = lambda: _submit_batch(client)  # noqa: E731
        else:
            kind = command.removeprefix("retry-")
            job_id, _ = _retryable(bundle, TestClient(create_app(persistence=bundle)), kind)
            send = lambda: _retry(client, job_id)  # noqa: E731
            if kind == "assisted":
                (intake_id,) = bundle.assisted_intake_store.intakes
                resource = f"intake/{intake_id}"
        _break_flag_owner(bundle, fault, monkeypatch)
        before, seen = _business_rows(bundle.engine), _access_events(bundle)
        refused = send()
        print(command, fault, refused.status_code, refused.text)
        assert (refused.status_code, refused.json()["detail"]) == (503, UNAVAILABLE)
        assert _business_rows(bundle.engine) == before and not _retry_audits(bundle)
        denial = _refused_and_recorded_once(bundle, audit_log, seen, resource)
        # Queueing an existing job again changes it; only a submission creates one.
        assert denial.action == ("create" if command == "submit" else "update")
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("cause", ["grant", "owner"])
def test_unwritable_retry_denial_keeps_the_refusal_and_is_logged(bridge_database, monkeypatch, caplog, cause):
    from modules.opsboard.application.network_listings import NetworkListingService

    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    original, snapshot = NetworkListingService.retry_intake, {}
    try:
        record = _failed_submission(bundle)
        composed = replace(bundle, audit_log=RejectsDenials(bundle.engine))
        client = TestClient(create_app(persistence=composed), raise_server_exceptions=False)

        def move_to(zone):
            store = admin.assisted_intake_store
            store.refresh(TENANT)
            with store.transaction():
                store.intakes[record["id"]]["scope"]["heat_zone_id"] = zone
                store.intakes[record["id"]]["version"] += 1
                store.flush()

        def change_first(service, *args, **kwargs):
            if cause == "grant":
                move_to("moved-zone")
            else:
                _break_flag_owner(admin, "uninitialized")
            snapshot["rows"] = _business_rows(admin.engine)
            return original(service, *args, **kwargs)

        move_to("permitted-zone")
        monkeypatch.setattr(NetworkListingService, "retry_intake", change_first)
        seen = _access_events(bundle)
        refused = client.post(f"/api/v1/jobs/{record['jobId']}/retries",
                              headers={**_headers(), "x-heat-zone-ids": "permitted-zone"})
        print("generic retries", cause, refused.status_code, refused.text)
        expected = (403, "SCOPE_DENIED") if cause == "grant" else (503, UNAVAILABLE)
        assert refused.status_code == expected[0], refused.text
        assert refused.json()["detail"] == expected[1]
        assert _business_rows(bundle.engine) == snapshot["rows"]
        assert [event.outcome for event in _access_events(bundle, seen)] == ["allow"]
        (logged,) = [row for row in caplog.records if "denial audit failed" in row.getMessage()]
        assert logged.levelname == "ERROR" and logged.exc_info and expected[1] in logged.getMessage()
    finally:
        bundle.engine.close()
        admin.engine.close()


# --- A case whose worker was stopped before it finished can be queued again ---
#
# The refused worker leaves the case in its last stage, so the bound durable
# job decides whether the existing retry command may take it.

IN_FLIGHT = ["SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "RETRIEVING", "PARSING", "MATCHING"]
ENTRIES = ["operator", "generic"]


def _edit_case(bundle, intake_id, **values):
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    with store.transaction():
        row = store.intakes[intake_id]
        row["operator_presentation"].update(values.pop("presentation", {}))
        row.update(values)
        row["version"] += 1
        store.flush()


def _stopped_submission(bundle, monkeypatch, *, stage="SUBMITTED"):
    """The real worker dead-letters the job because the source is cut over; the flag stays active."""
    _synthetic_approved_policy(monkeypatch)
    record = _seed_historical_submission(bundle, "https://example.invalid/stopped", linked_job=True)
    if stage != "SUBMITTED":
        _edit_case(bundle, record["id"], state=stage)
    _store_flag(bundle.feature_flag_registry)
    executions, job = _run_until_settled(bundle, record["jobId"])
    assert (executions, job.status, job.delivery_state) == (1, JobStatus.FAILED, JobDeliveryState.DEAD_LETTER)
    assert _snapshot(bundle)[0][record["id"]]["state"] == stage
    return record


def _requeue(entry, bundle, monkeypatch, record, **flags):
    """Send the retry command through the Operator route or the generic job route."""
    if entry == "operator":
        client, path = _wired_operator(monkeypatch, bundle, **flags), f"{BASE}/intake/{record['id']}/retry"
    else:
        client = TestClient(create_app(persistence=replace(bundle, feature_flag_registry=None) if flags else bundle))
        path = f"/api/v1/jobs/{record['jobId']}/retries"
    return lambda key="synthetic-requeue", headers=None: client.post(path, json={}, headers=headers or _headers(key=key))


def _rows_without_projection(bundle):
    """The Operator resolver re-saves its rebuilt read projection on every replay."""
    rows = _business_rows(bundle.engine)
    rows["documents"] = [row for row in rows["documents"]
                         if not row["collection"].startswith("operator.live_domain_state.")]
    return rows


def _let_the_worker_finish(monkeypatch):
    """Synthetic retrieval and match, so the unchanged worker can reach its next stage offline."""
    from types import SimpleNamespace

    from modules.external_data.application import assisted_intake, source_snapshots
    from modules.external_data.security import assisted_listing_retrieval

    monkeypatch.setattr(source_snapshots, "build_source_snapshot_service",
                        lambda *_: SimpleNamespace(create_snapshot=lambda **_: "synthetic-snapshot"))
    monkeypatch.setattr(assisted_listing_retrieval, "RetrievalSecurityGate", lambda **_: SimpleNamespace(
        fetch=lambda *_args, **_kwargs: SimpleNamespace(ok=True, body=b"{}")))
    monkeypatch.setattr(assisted_intake, "parse_snapshot", lambda _: {
        key: {"normalizedValue": value, "correctedValue": None}
        for key, value in {"address": "Synthetic address", "rent": 10, "areaPing": 12}.items()})
    monkeypatch.setattr(assisted_intake, "match_listing", lambda **_: assisted_intake.MatchResult(
        outcome="NEW", confidence=1.0, target_listing_id=None, signals=(), summary="Synthetic new listing"))


@pytest.mark.parametrize("stage", IN_FLIGHT)
@pytest.mark.parametrize("entry", ENTRIES)
def test_stopped_case_is_requeued_once_the_flag_is_off_and_the_worker_continues(
    bridge_database, monkeypatch, entry, stage,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _stopped_submission(bundle, monkeypatch, stage=stage)
        iid, job_id = record["id"], record["jobId"]
        before = _business_rows(bundle.engine)
        send = _requeue(entry, bundle, monkeypatch, record)
        moved = send()
        print(entry, stage, "while cut over", moved.status_code, moved.text)
        assert moved.status_code == 409 and moved.json()["detail"].startswith(RETIRED)
        assert _business_rows(bundle.engine) == before
        _store_flag(bundle.feature_flag_registry, enabled=False)
        # An unrelated colleague and another tenant are still refused as before.
        stranger, foreign = send(headers=_headers(OWNER)), send(headers=_headers(tenant=str(uuid4())))
        assert stranger.status_code == 403 and foreign.status_code == 404, (stranger.text, foreign.text)
        assert _business_rows(bundle.engine) == before
        accepted = send()
        print(entry, stage, "flag off", accepted.status_code, accepted.text[:200])
        assert accepted.status_code == (200 if entry == "operator" else 202)
        job, case = bundle.job_queue.get(job_id), _snapshot(bundle)[0][iid]
        assert (job.status, job.delivery_state, job.attempts, job.error_message) == (JobStatus.QUEUED, None, 0, None)
        assert case["state"] == "SUBMITTED"
        assert [event["action"] for event in case["operator_presentation"]["auditEvents"]] == ["intake.retry"]
        # The same key returns its receipt and queues nothing again.
        queued = _rows_without_projection(bundle)
        repeated = send()
        assert (repeated.status_code, repeated.json()) == (accepted.status_code, accepted.json())
        other_key = send("synthetic-requeue-again")
        assert (other_key.status_code, other_key.json()["detail"]) == (409, "INTAKE_JOB_NOT_RETRYABLE")
        assert _rows_without_projection(bundle) == queued
        _let_the_worker_finish(monkeypatch)
        executions, job = _run_until_settled(bundle, job_id)
        assert (executions, job.status) == (1, JobStatus.SUCCEEDED), job.error_message
        assert _snapshot(bundle)[0][iid]["state"] == "READY"
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("entry", ENTRIES)
def test_stopped_case_keeps_everything_while_the_flag_owner_is_unusable(bridge_database, monkeypatch, entry):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _stopped_submission(bundle, monkeypatch)
        senders = [_requeue(entry, bundle, monkeypatch, record, feature_flags=None)]  # No owner composed at all.
        senders.append(_requeue(entry, bundle, monkeypatch, record))
        for fault, send in zip(("missing", "uninitialized"), senders, strict=True):
            _break_flag_owner(bundle, fault)
            before = _business_rows(bundle.engine)
            refused = send()
            print(entry, fault, refused.status_code, refused.text)
            assert (refused.status_code, refused.json()["detail"]) == (503, UNAVAILABLE)
            assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("stage", ["SUBMITTED", "RETRIEVING"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_unfinished_case_is_not_requeued_unless_its_own_job_failed_retryably(
    bridge_database, monkeypatch, entry, stage,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _stopped_submission(bundle, monkeypatch, stage=stage)
        _store_flag(bundle.feature_flag_registry, enabled=False)
        iid, job_id = record["id"], record["jobId"]
        payload = bundle.job_queue.get(job_id).payload
        send = _requeue(entry, bundle, monkeypatch, record)

        def refused(label, expected):
            before = _business_rows(bundle.engine)
            response = send(f"synthetic-refused-{label}")
            print(entry, stage, label, response.status_code, response.text)
            assert (response.status_code, response.json()["detail"]) == expected
            assert _business_rows(bundle.engine) == before

        for state in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED, JobStatus.CANCELLED,
                      JobStatus.PARTIAL):
            bundle.job_queue.update_status(job_id, state)
            refused(state.value, (409, "INTAKE_JOB_NOT_RETRYABLE"))
        # The job must name this tenant and this case, whatever the case says.
        unbound = (422, "INTAKE_JOB_BINDING_REQUIRED") if entry == "operator" else (404, "job not found")
        for name in ("intake_id", "tenant_id"):
            bundle.job_queue.update_status(job_id, JobStatus.FAILED, payload={**payload, name: str(uuid4())})
            refused(f"foreign-{name}", unbound)
        bundle.job_queue.update_status(job_id, JobStatus.FAILED, payload=payload)
        _edit_case(bundle, iid, presentation={"failure": {"code": "SYNTHETIC_PERMANENT", "retryable": False}})
        refused("permanent", (409, "INTAKE_FAILURE_NOT_RETRYABLE"))
        # Stages a person decided keep their own commands, even with a failed job.
        _edit_case(bundle, iid, state="CANCELLED", presentation={"failure": None})
        refused("cancelled", (409, f"intake {iid} is in stage CANCELLED and cannot be retried"))
        if entry == "operator":
            _edit_case(bundle, iid, state=stage, presentation={"jobId": None})
            refused("no-job", (409, f"intake {iid} is in stage {stage} and cannot be retried"))
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("keys", [("same", "same"), ("first", "second")], ids=["same-key", "different-keys"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_concurrent_requeues_of_a_stopped_case_apply_once(bridge_database, monkeypatch, entry, keys):
    bundle, replica = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        record = _stopped_submission(bundle, monkeypatch)
        _store_flag(bundle.feature_flag_registry, enabled=False)
        version = bundle.job_queue.get(record["jobId"]).version
        senders = [_requeue(entry, owner, monkeypatch, record) for owner in (bundle, replica)]
        start = Barrier(2)

        def race(send, key):
            start.wait(30)
            return send(f"synthetic-race-{key}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = [pending.result(timeout=60) for pending in
                       [pool.submit(race, send, key) for send, key in zip(senders, keys, strict=True)]]
        accepted = [answer for answer in answers if answer.status_code < 300]
        print(entry, keys, [(answer.status_code, answer.text[:80]) for answer in answers])
        if keys[0] == keys[1]:
            assert len(accepted) == 2 and accepted[0].json() == accepted[1].json()
        else:
            assert len(accepted) == 1 and {answer.status_code for answer in answers} - {409} == {accepted[0].status_code}
        job, case = bundle.job_queue.get(record["jobId"]), _snapshot(bundle)[0][record["id"]]
        assert job.status == JobStatus.QUEUED and job.version == version + 1
        assert len(case["operator_presentation"]["auditEvents"]) == 1
    finally:
        bundle.engine.close()
        replica.engine.close()
