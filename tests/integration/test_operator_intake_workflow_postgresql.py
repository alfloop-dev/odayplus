"""Prove the production operator factory writes one durable V1 workflow owner."""

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routes import listings
from apps.api.app.routes.operator import create_operator_router
from modules.opsboard.application import network_listings
from modules.opsboard.application.operator_live_repository import OperatorLiveRepository
from shared.auth import Role
from shared.infrastructure.persistence.assisted_listing_intake import apply_upgrade_to_database
from shared.infrastructure.persistence.operator_intake_workflow import (
    OperatorIntakeWorkflowRepository,
)
from tests.intake_registry_fixture import (
    AT,
    MANAGER,
    OWNER,
    TENANT,
    _audit_retention_row,
    _calendar_row,
    _workflow_row,
)
from tests.integration.test_intake_registry_calendar_postgresql import (
    _bundle,
    _insert_policy,
    _seed_identities,
    _upgrade,
)
from tests.support.intake_score_synthetic import (
    claim_linked_intake_job,
    enqueue_linked_intake_job,
)

pytestmark = pytest.mark.requires_live_env
BASE = "/api/v1/operator/network-listings"


def _headers(actor=MANAGER, tenant=TENANT, key="synthetic-operator-submit"):
    return {
        "x-subject-id": actor, "x-tenant-id": tenant,
        "x-roles": "site_reviewer,expansion_user" if actor == MANAGER else "expansion_user",
        "x-operator-role": "expansion-manager" if actor == MANAGER else "expansion-staff",
        "x-correlation-id": str(uuid4()), "Idempotency-Key": key,
    }


def _client(bundle, *, workflow=True, policy=True):
    app = FastAPI()
    app.state.job_queue = bundle.job_queue
    app.include_router(create_operator_router(
        audit_log=bundle.audit_log, document_store=bundle.assisted_intake_store._store,
        listing_repository_for_tenant=bundle.listing_repository_for_tenant,
        sitescore_repository_for_tenant=lambda tenant: bundle._scoped_repository("sitescore_repository", tenant),
        sitescore_decision_repository_for_tenant=bundle.sitescore_decision_store_for_tenant,
        avm_repository_for_tenant=lambda tenant: bundle._scoped_repository("avm_repository", tenant),
        netplan_repository_for_tenant=lambda tenant: bundle._scoped_repository("netplan_repository", tenant),
        priceops_repository_for_tenant=lambda tenant: bundle._scoped_repository("priceops_repository", tenant),
        intake_workflow_store=bundle.assisted_intake_store if workflow else None,
        intake_workflow_policy=bundle.assisted_intake_workflow_policy if policy else None,
        live_repository=OperatorLiveRepository(bundle), require_live_data=True,
        persistence_mode="postgresql", provider_mode="live",
    ), prefix="/api/v1")
    app.include_router(listings.create_assisted_intake_router(
        bundle.assisted_intake_store, workflow_policy=bundle.assisted_intake_workflow_policy,
    ), prefix="/api/v1")
    return TestClient(app)


@pytest.fixture
def bridge_database(intake_blank_db, monkeypatch):
    db = intake_blank_db
    _upgrade(db, "head")
    apply_upgrade_to_database(db.url())
    policy = _workflow_row()
    parameters = deepcopy(policy.parameters)
    parameters["assignee_role_bindings"]["site-reviewer"] = Role.SITE_REVIEWER.value
    with db.connect() as conn:
        _seed_identities(conn)
        _insert_policy(conn, replace(policy, parameters=parameters))
        _insert_policy(conn, _calendar_row(at=AT))
        _insert_policy(conn, _audit_retention_row())

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.astimezone(tz or UTC)

    monkeypatch.setattr(network_listings, "datetime", Clock)
    monkeypatch.setattr(listings, "datetime", Clock)
    return db


def _snapshot(bundle):
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    return deepcopy(tuple(getattr(store, field) for field in (
        "intakes", "assignments", "slas", "workflow_audits", "workflow_outbox", "replays",
        "corrections", "decisions",
    )))


@pytest.mark.parametrize("method", ["MANUAL", "CSV", "APPROVED_FEED"])
def test_batch_declared_rows_survive_new_postgresql_owner_without_source_approval(
    bridge_database, monkeypatch, method,
):
    db = bridge_database
    batch_id = str(uuid4())
    body = {
        "batch_id": batch_id, "method": method, "scope": {"tenant_id": TENANT},
        "rows": [
            {"address_raw": "Synthetic zero row", "rent_amount": 0, "area_ping": 0,
             "currency": "USD", "floor": "1F", "source_id": "submitted.feed.claim",
             "source_listing_id": "submitted-listing-zero"},
            {"address_raw": ""},
            {"address_raw": "Synthetic nullable row", "rent_amount": None,
             "area_ping": None, "currency": "EUR", "floor": None,
             "source_id": "submitted.manual.claim", "source_listing_id": None},
            {"address_raw": "Synthetic existing defaults"},
        ],
    }
    headers = _headers(key=f"synthetic-retained-batch-{method.lower()}")
    bundle = _bundle(db, monkeypatch)
    try:
        submitted = _client(bundle).post("/api/v1/intake-batches", json=body, headers=headers)
        assert submitted.status_code == 207, submitted.text
        receipt = submitted.json()
        assert (receipt["accepted_count"], receipt["rejected_count"]) == (3, 1)
        retained_ids = [row["intake_id"] for row in receipt["rows"] if row["status"] == "ACCEPTED"]
        committed = _snapshot(bundle)
    finally:
        bundle.engine.close()

    replica = _bundle(db, monkeypatch)
    try:
        client = _client(replica)
        expected_rows = [
            {"row_index": 1, "address_raw": "Synthetic zero row", "rent_amount": 0,
             "area_ping": 0, "currency": "USD", "floor": "1F",
             "source_id": "submitted.feed.claim", "source_listing_id": "submitted-listing-zero"},
            {"row_index": 3, "address_raw": "Synthetic nullable row", "rent_amount": None,
             "area_ping": None, "currency": "EUR", "floor": None,
             "source_id": "submitted.manual.claim", "source_listing_id": None},
            {"row_index": 4, "address_raw": "Synthetic existing defaults", "rent_amount": None,
             "area_ping": None, "currency": "TWD", "floor": None,
             "source_id": "manual.operator", "source_listing_id": None},
        ]
        for intake_id, expected in zip(retained_ids, expected_rows, strict=True):
            response = client.get(f"/api/v1/intakes/{intake_id}", headers=headers)
            assert response.status_code == 200, response.text
            detail = response.json()
            fields = {field["field_path"]: field for field in detail["fields"]}
            expected = {**expected, "batch_id": batch_id}
            assert expected.keys() <= fields.keys()
            for name, value in expected.items():
                assert fields[name]["effective"] == value
                assert fields[name]["parsed"] == value
                assert fields[name]["classification"] == "INTERNAL"
            assert detail["original_url"] is None and detail["canonical_url"] is None
            assert detail["state"] == "SUBMITTED"
            assert detail["policy_state"] == "ASSISTED_ENTRY_ONLY"
            assert detail["source_id"] is None and detail["source_snapshot_id"] is None
            assert detail["parser_run_id"] is None and detail["match_case_id"] is None
            assert detail["assignment_id"] and detail["sla_instance_id"]
            assert client.get(f"/api/v1/intakes/{intake_id}", headers=_headers(tenant=str(uuid4()))).status_code == 404
        assert _snapshot(replica) == committed
        replay = client.post("/api/v1/intake-batches", json=body, headers=headers)
        assert replay.status_code == 207 and replay.json() == receipt
        assert _snapshot(replica) == committed
        changed = deepcopy(body)
        changed["rows"][0]["currency"] = "JPY"
        assert client.post("/api/v1/intake-batches", json=changed, headers=headers).status_code == 409
        assert _snapshot(replica) == committed
    finally:
        replica.engine.close()


@pytest.mark.parametrize("supplied_batch_id", [True, False])
def test_xlsx_row_claim_and_submitted_position_survive_new_postgresql_owner(
    bridge_database, monkeypatch, supplied_batch_id,
):
    db = bridge_database
    batch_id = str(uuid4())
    body = {"batch_id": batch_id, "scope": {"tenant_id": TENANT}, "rows": [
        {"address_raw": "Synthetic sheet zero", "rent_amount": 0, "area_ping": 0,
         "currency": "USD", "source_id": "submitted.sheet.claim", "source_listing_id": "sheet-zero",
         "_row_index": 11, "_submitted_row_index": 999},
        {"address_raw": "", "_row_index": 17},
        {"address_raw": "Synthetic sheet nullable", "rent_amount": None, "area_ping": None,
         "currency": "EUR", "source_id": "submitted.sheet.claim", "source_listing_id": None,
         "_row_index": 21, "_SUBMITTED_ROW_INDEX": 777},
    ]}
    if not supplied_batch_id:
        del body["batch_id"]
    headers = _headers(key="synthetic-retained-sheet-rows")
    bundle = _bundle(db, monkeypatch)
    try:
        response = _client(bundle).post("/api/v1/intake-batches/xlsx/commit", json=body, headers=headers)
        assert response.status_code == 202, response.text
        receipt = response.json()
        if supplied_batch_id:
            assert receipt["batch_id"] == batch_id
        else:
            assert receipt["batch_id"].startswith("xlsx-commit-")
            batch_id = receipt["batch_id"]
        assert (receipt["accepted_count"], receipt["rejected_count"]) == (2, 1)
        committed = _snapshot(bundle)
    finally:
        bundle.engine.close()
    replica = _bundle(db, monkeypatch)
    try:
        client = _client(replica)
        expected_rows = [
            {"row_index": 1, "source_row_index": 11, "rent_amount": 0, "area_ping": 0,
             "currency": "USD", "source_listing_id": "sheet-zero"},
            {"row_index": 3, "source_row_index": 21, "rent_amount": None, "area_ping": None,
             "currency": "EUR", "source_listing_id": None},
        ]
        for intake_id, expected in zip(receipt["intake_ids"], expected_rows, strict=True):
            detail = client.get(f"/api/v1/intakes/{intake_id}", headers=headers).json()
            fields = {field["field_path"]: field for field in detail["fields"]}
            expected = {**expected, "source_id": "submitted.sheet.claim", "batch_id": batch_id}
            assert expected.keys() <= fields.keys()
            assert {name: fields[name]["effective"] for name in expected} == expected
            assert detail["source_id"] is None and detail["policy_state"] == "ASSISTED_ENTRY_ONLY"
        replay = client.post("/api/v1/intake-batches/xlsx/commit", json=body, headers=headers)
        assert replay.status_code == 202 and replay.json() == receipt
        assert _snapshot(replica) == committed
    finally:
        replica.engine.close()


@pytest.mark.parametrize("field_path", ["batch_id", "row_index", "source_row_index"])
def test_batch_provenance_cannot_be_corrected_but_ordinary_field_can(
    bridge_database, monkeypatch, field_path,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        submitted = client.post("/api/v1/intake-batches/xlsx/commit", json={
            "batch_id": str(uuid4()), "scope": {"tenant_id": TENANT}, "rows": [{
                "address_raw": "Synthetic provenance correction", "floor": "1F", "_row_index": 19,
            }],
        }, headers=_headers(key=f"synthetic-provenance-submit-{field_path}"))
        assert submitted.status_code == 202, submitted.text
        intake_id = submitted.json()["intake_ids"][0]
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        # Isolate the existing correction state, without claiming parser/source approval.
        with store.transaction():
            store.intakes[intake_id]["state"] = "NEEDS_REVIEW"
            store.intakes[intake_id]["version"] += 1
            store.flush()
        before = _snapshot(bundle)
        before_detail = client.get(f"/api/v1/intakes/{intake_id}", headers=_headers()).json()
        rejected = client.post(f"/api/v1/intakes/{intake_id}/corrections", json={
            "field_path": field_path, "corrected_value": "forged batch provenance",
            "reason": "Synthetic provenance negative", "risk_acknowledged": True,
        }, headers={**_headers(key=f"synthetic-provenance-reject-{field_path}"), "If-Match": 'W/"2"'})
        assert rejected.status_code == 422, rejected.text
        assert _snapshot(bundle) == before
        assert "Idempotency-Replayed" not in rejected.headers
        accepted = client.post(f"/api/v1/intakes/{intake_id}/corrections", json={
            "field_path": "floor", "corrected_value": "2F",
            "reason": "Synthetic ordinary correction", "risk_acknowledged": True,
        }, headers={**_headers(key=f"synthetic-ordinary-after-{field_path}"), "If-Match": 'W/"2"'})
        assert accepted.status_code == 201 and accepted.json()["status"] == "APPLIED", accepted.text
        detail = client.get(f"/api/v1/intakes/{intake_id}", headers=_headers()).json()
        fields = {field["field_path"]: field for field in detail["fields"]}
        assert fields["floor"]["parsed"] == "1F" and fields["floor"]["effective"] == "2F"
        assert fields[field_path] == next(
            field for field in before_detail["fields"] if field["field_path"] == field_path
        )
        assert detail["source_id"] is None and detail["policy_state"] == "ASSISTED_ENTRY_ONLY"
    finally:
        bundle.engine.close()


def _synthetic_approved_policy(monkeypatch):
    # An isolated policy double exercises transaction/queue wiring only. It is
    # not an admitted live source, and neither fixture gate nor network is used.
    from modules.external_data.application import assisted_intake

    policy = replace(assisted_intake.resolve_source_policy("https://rent.591.com.tw/test"),
                     policy="APPROVED_RETRIEVAL", may_retrieve=True, quarantines=False)
    monkeypatch.setattr(assisted_intake, "resolve_source_policy", lambda _url: policy)

    def no_snapshot(_self):
        raise AssertionError("Submission/retry must never retrieve synchronously")

    monkeypatch.setattr(network_listings.NetworkListingService, "_get_snapshot_service", no_snapshot)


def _claim_intake_job(bundle, job_id):
    # Canonical audit delivery has higher queue priority. Claim those local
    # synthetic rows without executing any delivery, then take this intake job.
    return claim_linked_intake_job(bundle, job_id, worker_id="isolated-intake-test")


def _seed_historical_submission(
    bundle, url, *, key="synthetic-operator-submit", linked_job=False, heat_zone_id=None,
    tenant=TENANT, actor=MANAGER,
):
    """Prepare retained Operator data through its existing repository contract.

    No HTTP/service fresh command or native READY result is used for setup.
    The original bridge owns workflow initialization and the same physical SQL
    transaction owns the retained row, optional job and actor-bound receipt.
    """
    repository = OperatorIntakeWorkflowRepository(
        bundle.assisted_intake_store, bundle.operator_intake_repository_for_tenant(tenant),
        tenant, bundle.assisted_intake_workflow_policy,
    )
    intake_id, correlation = str(uuid4()), str(uuid4())
    at = AT.isoformat().replace("+00:00", "Z")
    actor_key = hashlib.sha256(actor.encode()).hexdigest() + ":" + key
    record = {
        "id": intake_id, "tenantId": tenant, "intakeMethod": "URL",
        "originalUrl": url, "canonicalUrl": url, "heatZoneId": heat_zone_id,
        "submitter": actor, "submittedBy": actor, "owner": actor,
        "submittedAt": at, "updatedAt": at, "lastObservedAt": None,
        "stage": "SUBMITTED" if linked_job else "AWAITING_ASSISTED_ENTRY",
        "version": 1, "sourceId": "synthetic.retained-source",
        "policy": "APPROVED_RETRIEVAL" if linked_job else "ASSISTED_ENTRY_ONLY",
        "correlationId": correlation, "idempotencyKey": key,
        "parsedFields": {}, "matchResult": None, "auditEvents": [],
    }
    with repository.transaction():
        if linked_job:
            enqueue_linked_intake_job(bundle, record, actor_key=actor_key)
        repository.save_intake(record)
        repository.save_idempotency_record(network_listings.IntakeIdempotencyRecord(
            action="submit_intake", key=actor_key, response=deepcopy(record),
            actor_subject_id=actor, request_sha256=hashlib.sha256(json.dumps(
                {"url": url.strip(), "heat_zone_id": heat_zone_id, "async_intake": False},
                sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode()).hexdigest(),
        ))
    return record


def test_retained_operator_replay_reads_and_transfers_same_canonical_workflow(bridge_database, monkeypatch):
    db = bridge_database
    bundle = _bundle(db, monkeypatch)
    try:
        client = _client(bundle)
        body = {"url": "https://rent.591.com.tw/bridge-real", "actorName": "spoof@example.invalid"}
        headers = _headers()
        retained = _seed_historical_submission(bundle, body["url"])
        iid = retained["id"]
        read = client.get(f"{BASE}/intake/{iid}", headers=headers)
        assert read.status_code == 200, read.text
        record = read.json()
        assert str(UUID(iid)) == iid
        assert record["submittedBy"] == MANAGER
        assert record["submittedAt"] == "2026-10-09T08:30:00Z"
        assert record["lastObservedAt"] is None
        assert record["assignmentStatus"] == "UNASSIGNED" and record["ownerSubjectId"] is None
        assert record["assignmentVersion"] == record["slaVersion"] == 1
        aid, sid = record["assignmentId"], record["slaInstanceId"]
        before = _snapshot(bundle)
        replay = client.post(f"{BASE}/intake/submit", json=body, headers=headers)
        # Only a read says whether the case can be retried; this one has no durable job.
        assert record["retryAvailable"] is False
        assert replay.status_code == 200 and {**replay.json(), "retryAvailable": False} == record
        assert "retryAvailable" not in replay.json()
        assert _snapshot(bundle) == before
        assert bundle.operator_intake_repository_for_tenant(TENANT).list_intakes() == []
        assert len(before[0]) == len(before[1]) == len(before[2]) == 1
        assert before[0][iid]["submitted_by"] == MANAGER
        assert before[1][aid]["intake_id"] == before[2][sid]["intake_id"] == iid
        assert record["dueAt"] == before[2][sid]["due_at"]
        assert "spoof@example.invalid" not in str(record)
        assignment = client.put(f"/api/v1/intakes/{iid}/assignment", json={
            "owner_subject_id": OWNER, "owner_role": "expansion-staff",
            "due_at": record["dueAt"], "reason": "Synthetic bridge assignment",
        }, headers={**_headers(key="synthetic-bridge-assign"), "If-Match": 'W/"1"'})
        assert assignment.status_code == 200, assignment.text
        av = assignment.json()["version"]
        transferred = client.post(f"/api/v1/assignments/{aid}/actions/transfer", json={
            "target_owner_subject_id": MANAGER, "target_owner_role": "site-reviewer",
            "handoff_note": "Synthetic verified handoff",
            "due_at": record["dueAt"], "reason": "Synthetic bridge transfer",
        }, headers={**_headers(OWNER, key="synthetic-bridge-transfer"), "If-Match": f'W/"{av}"'})
        assert transferred.status_code == 200, transferred.text
        final_version = transferred.json()["version"]
    finally:
        bundle.engine.close()
    bundle = _bundle(db, monkeypatch)
    try:
        client = _client(bundle)
        detail = client.get(f"{BASE}/intake/{iid}", headers=_headers())
        assert detail.status_code == 200, detail.text
        record = detail.json()
        assert record["assignmentId"] == aid and record["slaInstanceId"] == sid
        assert record["assignmentVersion"] == final_version
        assert record["ownerSubjectId"] == MANAGER
        page = client.get(f"{BASE}/intake", headers=_headers())
        assert page.status_code == 200, page.text
        rows = page.json()["items"]
        assert len(rows) == 1
        for key in ("id", "submittedBy", "submittedAt", "updatedAt", "lastObservedAt", "ownerSubjectId",
                    "assignmentId", "assignmentVersion", "assignmentStatus", "slaInstanceId", "slaVersion", "dueAt"):
            assert rows[0][key] == record[key]
        other = client.get(f"{BASE}/intake/{iid}", headers=_headers(tenant=str(uuid4())))
        assert other.status_code == 404, other.text
        assert "original_url" not in record and "operator_presentation" not in record
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("surface", ["operator", "v1"])
def test_retired_fresh_url_leaves_no_legacy_or_native_sql_graph(bridge_database, monkeypatch, surface):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        retained = _seed_historical_submission(bundle, "https://example.invalid/retired-url")
        # A different key for an existing URL is fresh even when the row is
        # already readable. No URL-duplicate lookup may turn it into a replay.
        before = _snapshot(bundle)
        repository = bundle.operator_intake_repository_for_tenant(TENANT)
        legacy_before = deepcopy((repository.list_intakes(), repository.list_idempotency_records()))

        def physical_state():
            tables = ("intake.intakes", "intake.intake_stage_transitions", "intake.source_snapshots",
                      "identity.match_cases", "expansion.listings", "workflow.jobs", "audit.audit_events",
                      "workflow.outbox_events", "workflow.assignments", "workflow.assignment_transitions",
                      "workflow.sla_instances", "workflow.sla_transitions", "workflow.sla_pause_intervals",
                      "odp_runtime.durable_jobs")
            with bridge_database.connect() as connection:
                return {table: sorted(connection.execute("SELECT row_to_json(t) FROM " + table + " t").fetchall(),
                                      key=lambda row: json.dumps(row, sort_keys=True, default=str))
                        for table in tables}

        sql_before = physical_state()

        def no_enqueue(*_args, **_kwargs):
            raise AssertionError("Retired fresh URL cannot enqueue a job")

        monkeypatch.setattr(bundle.job_queue, "enqueue", no_enqueue)
        path = f"{BASE}/intake/submit" if surface == "operator" else "/api/v1/intakes/url"
        body = ({"url": retained["originalUrl"]} if surface == "operator" else {
            "original_url": retained["originalUrl"], "scope": {"tenant_id": TENANT},
        })
        response = client.post(path, json=body, headers=_headers(key="synthetic-unrecorded-url"))
        assert response.status_code == 422, response.text
        assert response.json() == {"detail": (
            "LEGACY_URL_CREATE_RETIRED: use POST /api/v1/canonical-intakes "
            "with an explicit reason and scope"
        )}
        assert "Idempotency-Replayed" not in response.headers and "location" not in response.headers
        assert _snapshot(bundle) == before
        assert physical_state() == sql_before
        assert (repository.list_intakes(), repository.list_idempotency_records()) == legacy_before
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("failure", ["policy", "outbox", "replay"])
def test_retained_preparation_rolls_back_workflow_replay_and_queue(bridge_database, monkeypatch, failure):
    from modules.listing.application.intake_workflow_bootstrap import IntakeWorkflowUnavailable

    bundle = _bundle(bridge_database, monkeypatch)
    try:
        if failure == "policy":
            bundle = replace(bundle, assisted_intake_workflow_policy=None)
        before = _snapshot(bundle)
        enqueued = []
        original_enqueue = bundle.job_queue.enqueue

        def enqueue(*args, **kwargs):
            result = original_enqueue(*args, **kwargs)
            if result[0].job_type == "assisted-listing-intake":
                enqueued.append(result[0].job_id)
            return result

        monkeypatch.setattr(bundle.job_queue, "enqueue", enqueue)
        with bridge_database.connect() as conn:
            jobs_before = conn.execute("SELECT count(*) FROM odp_runtime.durable_jobs").fetchone()[0]
        if failure != "policy":
            original = bundle.assisted_intake_store._store.put

            def fail(collection, key, value, **kwargs):
                if ((failure == "outbox" and collection == "assisted_intake.workflow_outbox")
                        or (failure == "replay" and collection.startswith("operator.idempotency_cache"))):
                    raise RuntimeError("synthetic bridge persistence failure")
                return original(collection, key, value, **kwargs)

            monkeypatch.setattr(bundle.assisted_intake_store._store, "put", fail)
        # The fresh HTTP writer is gone. Preserve rollback proof at the
        # original retained repository/physical-transaction seam instead of
        # adding a test-only exception to that retired product boundary.
        expected = IntakeWorkflowUnavailable if failure == "policy" else RuntimeError
        message = "Intake workflow policy/calendar is unavailable" if failure == "policy" else "synthetic bridge persistence failure"
        with pytest.raises(expected, match=message):
            _seed_historical_submission(bundle, "https://www.synthetic.example/detail-999.html", linked_job=True)
        assert _snapshot(bundle) == before
        assert len(enqueued) == 1
        assert bundle.operator_intake_repository_for_tenant(TENANT).list_intakes() == []
        assert bundle.operator_intake_repository_for_tenant(TENANT).list_idempotency_records() == []
        with bridge_database.connect() as conn:
            assert conn.execute("SELECT count(*) FROM odp_runtime.durable_jobs").fetchone()[0] == jobs_before
    finally:
        bundle.engine.close()


def test_linked_job_retry_after_restart_is_atomic_and_idempotent(bridge_database, monkeypatch):
    from shared.jobs.queue import JobDeliveryState, JobStatus
    from tests.support.intake_score_synthetic import intake_retry_evidence

    _synthetic_approved_policy(monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        record = _seed_historical_submission(
            bundle, "https://example.invalid/approved-double", linked_job=True,
        )
        iid, job_id = record["id"], record["jobId"]
        assert bundle.job_queue.get(job_id).payload["intake_id"] == iid
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        with store.transaction():
            store.intakes[iid]["state"] = "FAILED"
            store.intakes[iid]["version"] += 1
            store.flush()
        claimed = _claim_intake_job(bundle, job_id)
        assert claimed.job_id == job_id and claimed.attempts > 0
        bundle.job_queue.update_status(
            job_id,
            JobStatus.FAILED,
            delivery_state=JobDeliveryState.DEAD_LETTER,
            expected_version=claimed.version,
            fence_token=claimed.fence_token,
            expected_status=JobStatus.RUNNING,
        )
        job_before = bundle.job_queue.get(job_id)
        assert job_before is not None and job_before.attempts > 0
        assert job_before.status == JobStatus.FAILED
        assert job_before.delivery_state == JobDeliveryState.DEAD_LETTER
    finally:
        bundle.engine.close()
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        headers = _headers(key="synthetic-linked-retry")
        response = client.post(f"{BASE}/intake/{iid}/retry", json={}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["version"] == 3 and response.json()["stage"] == "SUBMITTED"
        assert response.json()["jobId"] == job_id
        job_after = bundle.job_queue.get(job_id)
        assert job_after is not None
        assert job_after.status == JobStatus.QUEUED
        assert job_after.delivery_state is None
        assert job_after.attempts == 0
        assert job_after.version == job_before.version + 1
        after = _snapshot(bundle)
        evidence_after = intake_retry_evidence(bundle, iid)
        assert len(evidence_after["jobs"]) == 1
        replay = client.post(f"{BASE}/intake/{iid}/retry", json={}, headers=headers)
        assert replay.status_code == 200 and replay.json() == response.json()
        assert _snapshot(bundle) == after
        assert bundle.job_queue.get(job_id) == job_after
        assert intake_retry_evidence(bundle, iid) == evidence_after
    finally:
        bundle.engine.close()


def test_browser_linked_failure_fixture_retries_its_own_job_once(intake_blank_db, monkeypatch):
    """The data behind the browser retry cases: one failed case with its job, one without."""
    from modules.opsboard.application.network_listings import NetworkListingService
    from shared.jobs.queue import JobStatus
    from tests.support.intake_score_synthetic import (
        headers,
        intake_retry_evidence,
        prepare_database,
        ready_scenario,
    )

    def forbid_retrieval(*_args, **_kwargs):
        pytest.fail("Neither the retained setup nor the retry may retrieve the page itself")

    monkeypatch.setattr(NetworkListingService, "submit_intake", forbid_retrieval)
    monkeypatch.setattr(NetworkListingService, "_get_snapshot_service", forbid_retrieval)
    prepare_database(intake_blank_db.url())
    bundle = _bundle(intake_blank_db, monkeypatch)
    try:
        client = _client(bundle)
        linked, unlinked = (ready_scenario(intake_blank_db.url(), bundle, client, retained_history=history)["intake_id"]
                            for history in ("linked-retrieval-failure", "retrieval-timeout"))

        def listed(retryable):
            response = client.get(f"{BASE}/intake", params={"retryable": retryable}, headers=headers())
            assert response.status_code == 200, response.text
            return {item["id"] for item in response.json()["items"]}

        def retry(intake_id, command_headers):
            return client.post(f"{BASE}/intake/{intake_id}/retry", json={}, headers=command_headers)

        before = intake_retry_evidence(bundle, linked)
        job_id, [job] = before["job_id"], before["jobs"]
        assert (before["stage"], before["version"]) == ("FAILED", 1)
        assert job["job_id"] == job_id and (job["status"], job["delivery_state"]) == ("failed", "dead_letter")
        assert job["attempts"] > 0
        assert before["retry_audits"] == before["retry_receipts"] == []
        assert bundle.job_queue.get(job_id).payload["intake_id"] == linked
        record = client.get(f"{BASE}/intake/{linked}", headers=headers()).json()
        assert record["sourceId"] == "SRC-SYNTHETIC" and record["policy"] == "APPROVED_RETRIEVAL"

        # The same failure without a job has nothing to queue again. If its source
        # may be read, the command refuses it.
        without_job = intake_retry_evidence(bundle, unlinked)
        assert without_job["stage"] == "FAILED" and without_job["job_id"] is None and without_job["jobs"] == []
        assert (listed(True), listed(False)) == ({linked}, {unlinked})
        with monkeypatch.context() as approved:
            _synthetic_approved_policy(approved)
            refused = retry(unlinked, headers())
        assert refused.status_code == 503, refused.text
        assert intake_retry_evidence(bundle, unlinked) == without_job

        command = headers(key="synthetic-browser-linked-retry")
        accepted = retry(linked, command)
        assert accepted.status_code == 200, accepted.text
        receipt = accepted.json()
        assert (receipt["id"], receipt["jobId"], receipt["stage"], receipt["version"]) == (linked, job_id, "SUBMITTED", 2)
        queued = intake_retry_evidence(bundle, linked)
        assert queued == {
            "stage": "SUBMITTED", "version": 2, "job_id": job_id,
            "jobs": [{"job_id": job_id, "status": "queued", "delivery_state": None, "attempts": 0,
                      "version": job["version"] + 1}],
            "retry_audits": [{"job_id": job_id, "stage": "SUBMITTED"}],
            "retry_receipts": [{"job_id": job_id, "stage": "SUBMITTED", "version": 2}],
        }
        assert (listed(True), listed(False)) == (set(), {linked, unlinked})
        # The real source gate blocks this synthetic source, so the command settles
        # the case without a job in place. It is not fetched and no job appears.
        settled = retry(unlinked, headers())
        assert settled.status_code == 200 and settled.json()["stage"] == "QUARANTINED", settled.text
        assert intake_retry_evidence(bundle, unlinked)["jobs"] == []
        assert intake_retry_evidence(bundle, linked) == queued
    finally:
        bundle.engine.close()

    bundle = _bundle(intake_blank_db, monkeypatch)
    try:
        client = _client(bundle)
        assert intake_retry_evidence(bundle, linked) == queued
        # The same intent reads its first receipt; a new one is refused while the
        # job is queued, running or done.
        replay = retry(linked, command)
        assert replay.status_code == 200 and replay.json() == receipt
        assert intake_retry_evidence(bundle, linked) == queued
        for status in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED):
            if status != JobStatus.QUEUED:
                bundle.job_queue.update_status(job_id, status)
            held = intake_retry_evidence(bundle, linked)
            assert held["jobs"][0]["status"] == status.value
            assert linked not in listed(True)
            denied = retry(linked, headers())
            assert denied.status_code == 409 and denied.json()["detail"] == "INTAKE_JOB_NOT_RETRYABLE", denied.text
            assert intake_retry_evidence(bundle, linked) == held
    finally:
        bundle.engine.close()


def test_operator_workflow_store_unavailable_returns_503_on_reads(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle, workflow=False)
        for path in ("/intake", f"/intake/{uuid4()}"):
            response = client.get(BASE + path, headers=_headers())
            assert response.status_code == 503, response.text
            assert response.json()["detail"] == "INTAKE_WORKFLOW_STORE_UNAVAILABLE"
    finally:
        bundle.engine.close()


def test_production_worker_failure_is_visible_on_same_canonical_intake(bridge_database, monkeypatch):
    from types import SimpleNamespace

    from apps.worker.assisted_listing_intake.worker import handle_assisted_listing_intake
    from modules.external_data.application import source_snapshots
    from shared.jobs.queue import NonRetryableJobError

    _synthetic_approved_policy(monkeypatch)
    # Constructor double only: the real security gate must still reject the
    # worker's legacy fixture transport, without network or object-store use.
    monkeypatch.setattr(source_snapshots, "build_source_snapshot_service", lambda *_: SimpleNamespace(
        check_source_policy=lambda *_args: "APPROVED_RETRIEVAL",
    ))
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        record = _seed_historical_submission(
            bundle, "https://example.invalid/no-live-adapter", linked_job=True,
        )
        job = _claim_intake_job(bundle, record["jobId"])
        assert job is not None and job.job_id == record["jobId"]
        # Explicit retained work above; production retrieval gate below.
        # Production HTTP authentication is deliberately not weakened.
        with monkeypatch.context() as production:
            production.setenv("ODP_PRODUCT_MODE", "production")
            production.setenv("EXTERNAL_PROVIDER_MODE", "live")
            with pytest.raises(NonRetryableJobError):
                handle_assisted_listing_intake(job, bundle)
        detail = client.get(f"{BASE}/intake/{record['id']}", headers=_headers())
        assert detail.status_code == 200, detail.text
        result = detail.json()
        assert result["stage"] == "FAILED" and result["version"] == record["version"] + 1
        assert result["failure"]["code"] == "ODP-INTAKE-SYNTHETIC-FIXTURE-DISABLED"
        assert result["failure"]["retryable"] is False
        assert result["lastObservedAt"] is None and result["snapshotId"] is None
        assert result["assignmentId"] == record["assignmentId"]
        assert result["slaInstanceId"] == record["slaInstanceId"]
    finally:
        bundle.engine.close()


def test_concurrent_retained_submission_replays_one_workflow(bridge_database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    bundle = _bundle(bridge_database, monkeypatch)
    replica = _bundle(bridge_database, monkeypatch)
    try:
        retained = _seed_historical_submission(bundle, "https://rent.591.com.tw/concurrent")
        clients = [_client(bundle), _client(replica)]
        before = _snapshot(bundle)
        barrier = Barrier(2)
        headers = _headers()

        def submit(index):
            barrier.wait(timeout=10)
            return clients[index].post(f"{BASE}/intake/submit", json={"url": "https://rent.591.com.tw/concurrent"},
                                       headers=headers)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        assert all(result.status_code == 200 for result in results), [r.text for r in results]
        assert results[0].json() == results[1].json()
        assert results[0].json()["id"] == retained["id"]
        state = _snapshot(bundle)
        assert state == before
        assert len(state[0]) == len(state[1]) == len(state[2]) == 1
        assert len(bundle.operator_intake_repository_for_tenant(TENANT).list_idempotency_records()) == 1
    finally:
        bundle.engine.close()
        replica.engine.close()


def test_operator_correction_and_decision_versions_survive_replay(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        initial = _seed_historical_submission(bundle, "https://rent.591.com.tw/edits")
        iid = initial["id"]
        correction_body = {"fields": {"floor": "2"}, "reason": "Synthetic correction",
                           "riskSummary": "Synthetic non-identity edit", "riskAcknowledged": True}
        correction_headers = _headers(key="synthetic-bridge-correction")
        corrected = client.post(f"{BASE}/intake/{iid}/correct", json=correction_body, headers=correction_headers)
        assert corrected.status_code == 200, corrected.text
        assert corrected.json()["version"] == 2
        replay = client.post(f"{BASE}/intake/{iid}/correct", json=correction_body, headers=correction_headers)
        assert replay.status_code == 200 and replay.json() == corrected.json()
        decision_body = {"action": "reject", "reason": "Synthetic rejected source evidence",
                         "riskSummary": "Synthetic decision", "riskAcknowledged": True}
        # A distinct reviewer preserves the existing segregation-of-duty rule.
        from tests.intake_registry_fixture import APPROVER

        with bridge_database.connect() as conn:
            for role in (Role.SITE_REVIEWER, Role.EXPANSION_USER):
                conn.execute("INSERT INTO identity.account_roles(account_id,role,granted_by) VALUES (%s,%s,%s)",
                             (APPROVER, role.value, "isolated-synthetic-test"))
        decision_headers = {**_headers(APPROVER, key="synthetic-bridge-decision"),
                            "If-Match": f'W/"{corrected.json()["version"]}"',
                            "x-roles": "site_reviewer,expansion_user", "x-operator-role": "expansion-manager"}
        before_stale = _snapshot(bundle)
        stale = client.post(f"{BASE}/intake/{iid}/decide", json=decision_body, headers={
            **decision_headers, "If-Match": f'W/"{initial["version"]}"',
            "Idempotency-Key": "synthetic-bridge-stale-decision",
        })
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "VERSION_CONFLICT"
        assert _snapshot(bundle) == before_stale
        decided = client.post(f"{BASE}/intake/{iid}/decide", json=decision_body, headers=decision_headers)
        assert decided.status_code == 200, decided.text
        assert decided.json()["version"] == 3 and decided.json()["stage"] == "FAILED"
        replay = client.post(f"{BASE}/intake/{iid}/decide", json=decision_body, headers=decision_headers)
        assert replay.status_code == 200 and replay.json() == decided.json()
        for key in ("assignmentId", "slaInstanceId"):
            assert decided.json()[key] == initial[key]
        assert _snapshot(bundle)[0][iid]["version"] == 3
    finally:
        bundle.engine.close()


def test_parent_authorization_lock_serializes_v1_owner_change(bridge_database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from shared.infrastructure.persistence.operator_intake_workflow import (
        OperatorIntakeWorkflowRepository,
    )

    bundle = _bundle(bridge_database, monkeypatch)
    replica = _bundle(bridge_database, monkeypatch)
    try:
        record = _seed_historical_submission(bundle, "https://rent.591.com.tw/locked")
        iid = record["id"]
        repo = OperatorIntakeWorkflowRepository(bundle.assisted_intake_store,
            bundle.operator_intake_repository_for_tenant(TENANT), TENANT, bundle.assisted_intake_workflow_policy)
        reached_parent = Event()
        original_lock = replica.assisted_intake_store._read_locked

        def observed_lock(collection, key):
            if collection == "operator.assisted_intakes" and key == f"{TENANT}:{iid}":
                reached_parent.set()
            return original_lock(collection, key)

        monkeypatch.setattr(replica.assisted_intake_store, "_read_locked", observed_lock)
        client = _client(replica)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with repo.transaction(intake_id=iid):
                future = pool.submit(client.put, f"/api/v1/intakes/{iid}/assignment", json={
                    "owner_subject_id": OWNER, "owner_role": "expansion-staff",
                    "due_at": record["dueAt"], "reason": "Synthetic serialized ownership change",
                }, headers={**_headers(key="synthetic-locked-assignment"), "If-Match": 'W/"1"'})
                assert reached_parent.wait(timeout=5)
                assert not future.done(), "V1 writer committed across the authorization row lock"
                assert repo.get_intake(iid)["ownerSubjectId"] is None
            response = future.result(timeout=5)
        assert response.status_code == 200, response.text
        assert repo.get_intake(iid)["ownerSubjectId"] == OWNER
    finally:
        bundle.engine.close()
        replica.engine.close()


def test_stale_worker_cannot_publish_after_job_fence_changes(bridge_database, monkeypatch):
    from types import SimpleNamespace

    from apps.worker.assisted_listing_intake.worker import handle_assisted_listing_intake
    from modules.external_data.application import assisted_intake, source_snapshots
    from modules.external_data.security import assisted_listing_retrieval
    from shared.jobs.queue import JobFenceRejectedError

    _synthetic_approved_policy(monkeypatch)
    snapshot = SimpleNamespace(create_snapshot=lambda **_: "synthetic-snapshot")
    monkeypatch.setattr(source_snapshots, "build_source_snapshot_service", lambda *_: snapshot)
    monkeypatch.setattr(assisted_listing_retrieval, "RetrievalSecurityGate", lambda **_: SimpleNamespace(
        fetch=lambda *_args, **_kwargs: SimpleNamespace(ok=True, body=b'{}'),
    ))
    monkeypatch.setattr(assisted_intake, "parse_snapshot", lambda _: {
        key: {"normalizedValue": value, "correctedValue": None}
        for key, value in {"address": "Synthetic address", "rent": 10, "areaPing": 12}.items()
    })
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        record = _seed_historical_submission(
            bundle, "https://example.invalid/fence-double", linked_job=True,
        )
        job = _claim_intake_job(bundle, record["jobId"])
        before = _snapshot(bundle)

        def match(**_):
            # Represent another claimant acquiring the lease while MATCHING
            # was computing. The Intake version itself has not changed.
            bundle.engine.execute("UPDATE durable_jobs SET fence_token=fence_token+1 WHERE job_id=?", (job.job_id,))
            return assisted_intake.MatchResult(
                outcome="NEW", confidence=1.0, target_listing_id=None,
                signals=(), summary="Synthetic new listing after lease change",
            )

        monkeypatch.setattr(assisted_intake, "match_listing", match)
        with pytest.raises(JobFenceRejectedError):
            handle_assisted_listing_intake(job, bundle)
        assert _snapshot(bundle) == before
        detail = client.get(f"{BASE}/intake/{record['id']}", headers=_headers()).json()
        assert detail["stage"] == "SUBMITTED" and detail["lastObservedAt"] is None
    finally:
        bundle.engine.close()


def test_geocode_search_and_adoption_persist_through_the_live_listing_resolver(
    bridge_database, monkeypatch,
):
    from apps.api.app.routes.operator_modules import network_listings as network_routes

    address = "新北市新莊區興德路100號"
    row = {
        "latitude": 25.036, "longitude": 121.45, "confidence": 0.96, "precision": "rooftop",
        "provider_id": "geocode.primary_api", "provider_request_id": "synthetic-geocode-1",
        "admin_city": "新北市", "admin_district": "新莊區",
    }
    monkeypatch.setattr(
        network_routes, "approved_geocode_provider", lambda: lambda *_: {"results": [row]},
    )
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(bundle)
        searched = client.post(f"{BASE}/geocode/search", json={"address": address},
                               headers=_headers(key="synthetic-geocode-search"))
        assert searched.status_code == 200, searched.text
        adopted = client.post(f"{BASE}/geocode/adopt", json={
            "action": "candidate_selected", "addressRaw": address, "heatZoneId": "HZ-SYNTHETIC",
            "riskSummary": "audited", "selected": {
                "latitude": row["latitude"], "longitude": row["longitude"],
                "precision": row["precision"], "provider": row["provider_id"],
                "providerRequestId": row["provider_request_id"],
            },
        }, headers=_headers(key="synthetic-geocode-adopt"))
        assert adopted.status_code == 200, adopted.text
        # A second composition on the same database reads only durable state.
        snapshot = _client(bundle).get(BASE, headers=_headers()).json()
        assert [event["action"] for event in snapshot["auditEvents"]] == [
            "geocode.adopt", "geocode.search",
        ]
        [saved] = snapshot["candidates"]
        assert saved["id"] == adopted.json()["candidate"]["id"]
        assert saved["geocodeProvenance"]["providerRequestId"] == row["provider_request_id"]
        assert saved["geocodeProvenance"]["adminCheck"] == "matched"
    finally:
        bundle.engine.close()
