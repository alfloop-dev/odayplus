"""Real SQL owner/CAS/rollback proofs with explicit synthetic inference only."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from uuid import uuid4

import pytest

from models.shared_ml.production_runtime import ProductionModelApprovalError
from modules.listing.application.intake_score_delivery import (
    ScoreDeliveryConflict,
    ScoreDeliveryDenied,
)
from modules.sitescore.application.intake_score_worker import (
    handle_intake_score,
    handle_score_execution,
)
from modules.sitescore.application.score_delivery import ScoreExecutionJobRepository
from modules.sitescore.domain.execution import ScoreExecutionCommand
from modules.sitescore.tests.test_sitescore_production_runtime import RecordingRuntime
from shared.auth import Principal, Role, Scope
from shared.infrastructure.persistence.sitescore_execution import ScoreExecutionDocuments
from shared.jobs.queue import JobStatus
from tests.intake_registry_fixture import MANAGER, TENANT
from tests.integration.test_intake_registry_calendar_postgresql import _bundle
from tests.integration.test_intake_score_delivery_postgresql import (
    _approved_score,
    _claim,
    _physical,
)
from tests.integration.test_intake_score_delivery_postgresql import (
    explicit_local_signing_key as explicit_local_signing_key,
)
from tests.integration.test_operator_intake_promotion_postgresql import _promotion_client
from tests.integration.test_operator_intake_workflow_postgresql import (
    bridge_database as bridge_database,
)

pytestmark = pytest.mark.requires_live_env


class SyntheticModelAuthority:
    """Explicit local model port; no remote registry, artifact or grant access."""
    def __init__(self, bundle, runtime):
        self.bundle, self.runtime, self.revoked = bundle, runtime, False
        self.receipt = {"model_id": runtime.binding.model_id, "artifact_sha256": runtime.binding.artifact_sha256}

    def read(self, **kwargs):
        if self.revoked:
            raise ProductionModelApprovalError("synthetic-current-model-revoked")
        return deepcopy(self.receipt)

    @contextmanager
    def guard(self, receipt, *, tenant_id):
        assert tenant_id == TENANT
        with self.bundle.learninghub_repository.release_recovery_guard("sitescore"):
            if receipt != self.read():
                raise ProductionModelApprovalError("synthetic-current-model-changed")
            yield

    def verify_inference(self, receipt, result):
        if (result.binding.model_id != receipt["model_id"] or result.artifact_sha256 != receipt["artifact_sha256"]):
            raise ProductionModelApprovalError("synthetic-inference-pin-mismatch")


@pytest.fixture
def successful(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        assert _physical(bridge_database, promotion["site_score_job_id"])["status"] == "SUCCEEDED"
        bundle.assisted_intake_store.refresh(TENANT)
        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))
        authority = SyntheticModelAuthority(bundle, runtime)
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
        yield bridge_database, bundle, promotion, runtime, principal, authority, delivery
    finally:
        bundle.engine.close()


def command(delivery, promotion, principal, *, key=None, reason="Synthetic local fresh execution"):
    context = delivery.execution_context(promotion["candidate_site_id"], principal=principal)
    return ScoreExecutionCommand(promotion["candidate_site_id"], context["reportId"], context["reportVersion"],
                                 context["jobVersion"], reason, key or str(uuid4()), str(uuid4()))


def operator_client(bundle, runtime, delivery):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.app.routes.operator import create_operator_router
    from modules.opsboard.application.operator_live_repository import OperatorLiveRepository
    from modules.sitescore.application.score_execution import SiteScoreExecutionService
    app = FastAPI()
    app.state.job_queue = bundle.job_queue
    app.include_router(create_operator_router(audit_log=bundle.audit_log, document_store=bundle.assisted_intake_store._store,
        job_queue=bundle.job_queue, listing_repository_for_tenant=bundle.listing_repository_for_tenant,
        sitescore_repository_for_tenant=lambda tenant: bundle._scoped_repository("sitescore_repository", tenant),
        sitescore_decision_repository_for_tenant=bundle.sitescore_decision_store_for_tenant,
        avm_repository_for_tenant=lambda tenant: bundle._scoped_repository("avm_repository", tenant),
        netplan_repository_for_tenant=lambda tenant: bundle._scoped_repository("netplan_repository", tenant),
        priceops_repository_for_tenant=lambda tenant: bundle._scoped_repository("priceops_repository", tenant),
        model_runtime=runtime, score_execution_service=SiteScoreExecutionService(delivery) if delivery is not None else None,
        intake_workflow_store=bundle.assisted_intake_store, intake_workflow_policy=bundle.assisted_intake_workflow_policy,
        live_repository=OperatorLiveRepository(bundle), require_live_data=True, persistence_mode="postgresql", provider_mode="live"), prefix="/api/v1")
    return TestClient(app)


def test_fresh_same_candidate_next_report_and_original_acceptance_are_immutable(successful):
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    before = _physical(db, promotion["site_score_job_id"])
    original_promotion = deepcopy(bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]])
    repository = bundle.listing_repository_for_tenant(TENANT)
    candidate = repository.list_candidates()[0]
    candidate.candidate_site = replace(candidate.candidate_site, site_status="approved")
    repository.save_candidate(candidate)
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    assert request["status"] == "QUEUED" and request["result"] is None and request["actualVersion"] == 1
    assert request["jobId"] != before["job_id"]
    assert len(runtime.calls) == 1
    claimed = _claim(bundle, request["jobId"])
    handle_score_execution(claimed, bundle, model_runtime=runtime, model_admission=authority)
    completed = delivery.get_execution(request["executionRequestId"], principal=principal)
    assert completed["status"] == "SUCCEEDED" and completed["actualVersion"] > 1
    assert completed["result"]["report_version"] == 2
    assert completed["result"]["report_id"] != before["result"]["report_id"]
    assert _physical(db, promotion["site_score_job_id"]) == before
    bundle.assisted_intake_store.refresh(TENANT)
    assert bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]] == original_promotion
    assert repository.list_candidates()[0].candidate_site.site_status == "approved"
    assert len(runtime.calls) == 2


@pytest.mark.parametrize("max_attempts", [1, 2], ids=["exhausted", "in_budget"])
def test_fresh_failure_emits_dead_letter_only_at_recorded_budget(successful, monkeypatch, max_attempts):
    import json
    from datetime import datetime

    from apps.worker.oday_worker.handlers import build_default_registry
    from modules.listing.application.intake_score_retry_policy import RETRY_POLICY_ENV
    from shared.jobs.queue import JobDeliveryState, JobFenceRejectedError

    db, bundle, promotion, runtime, principal, authority, delivery = successful
    # Bind a legal policy before admission; never rewrite an admitted attempt/budget.
    policy = {"policy_id": "synthetic-fresh-dlq-v1", "version": 1,
              "max_attempts": max_attempts, "backoff_seconds": [600] * (max_attempts - 1)}
    monkeypatch.setenv(RETRY_POLICY_ENV, json.dumps(policy))
    original_job = _physical(db, promotion["site_score_job_id"])
    original_promotion = deepcopy(bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]])
    candidates = deepcopy(bundle.listing_repository_for_tenant(TENANT).list_candidates())
    reports = delivery._reports(TENANT).history(promotion["candidate_site_id"])
    original_command = command(delivery, promotion, principal)
    request = delivery.create_execution(original_command, principal=principal)
    admitted = _physical(db, request["jobId"])
    assert admitted["attempt"] == 0 and admitted["max_attempts"] == max_attempts
    assert admitted["payload"]["retry_policy"] == policy
    failed_calls = []

    def fail(**kwargs):
        failed_calls.append(kwargs)
        raise TimeoutError("synthetic-fresh-score-transient")

    monkeypatch.setattr(runtime, "infer", fail)
    claimed = _claim(bundle, request["jobId"])
    handler = build_default_registry().get(claimed.job_type)
    assert handler is handle_score_execution
    handler(claimed, bundle, model_runtime=runtime, model_admission=authority)
    row = _physical(db, request["jobId"])
    receipt = delivery.get_execution(request["executionRequestId"], principal=principal)
    queued = bundle.job_queue.get(request["jobId"])
    assert len(failed_calls) == 1
    assert row["attempt"] == 1 and row["max_attempts"] == admitted["max_attempts"]
    assert row["payload"]["retry_policy"] == policy
    assert row["payload"]["admission"] == admitted["payload"]["admission"]
    acceptance = row["payload"]["worker_acceptance"]
    assert acceptance["job_id"] == request["jobId"]
    assert acceptance["execution_request_id"] == request["executionRequestId"]
    assert acceptance["accepted_fence"] == row["fence_token"]
    assert row["last_error"] == {"code": "SITESCORE_INFERENCE_UNAVAILABLE", "retryable": True}
    assert row["result"] is None and receipt["result"] is None
    assert queued.attempts == 1 and queued.max_retries == max_attempts
    events = bundle.outbox_repository.get_unpublished_events()
    job_events = [event for event in events if event.payload.get("job_id") == request["jobId"]]
    dead_letters = [event for event in job_events if event.event_type == "job.dead_lettered"]
    failures = [event for event in job_events if event.event_type == "sitescore.execution_failed"]
    if max_attempts == 1:
        assert row["status"] == receipt["status"] == "DEAD_LETTER"
        assert queued.status == JobStatus.FAILED and queued.delivery_state == JobDeliveryState.DEAD_LETTER
        assert row["next_attempt_at"] is None and row["dead_lettered_at"] is not None
        # The existing sitescore.failed call is mapped to this fresh-request event.
        assert len(failures) == 1
        assert failures[0].aggregate_id == request["executionRequestId"]
        assert failures[0].payload["status"] == "DEAD_LETTER"
        assert len(dead_letters) == 1
        event = dead_letters[0]
        assert event.event_version == 1 and event.producer == "job_platform"
        assert event.schema_ref == "#/payloads/JobDeadLetteredV1"
        assert event.tenant_id == TENANT and event.aggregate_type == "job"
        assert event.aggregate_id == request["jobId"] and event.aggregate_version == row["version"]
        assert event.partition_key == f"{TENANT}:{request['jobId']}"
        assert event.correlation_id == row["correlation_id"]
        assert event.sensitive_fields == ["payload.last_error_details"]
        assert {key: event.payload[key] for key in ("job_id", "job_type", "checkpoint", "attempt", "error_code")} == {
            "job_id": row["job_id"], "job_type": row["job_type"], "checkpoint": row["checkpoint"],
            "attempt": row["attempt"], "error_code": row["last_error"]["code"],
        }
        assert datetime.fromisoformat(event.payload["dead_lettered_at"]) == datetime.fromisoformat(row["dead_lettered_at"])
        # Neither an ordinary retry nor a newly configured budget may reopen this job.
        retry_key = str(uuid4())
        for offered_policy in (policy, {**policy, "max_attempts": 5, "backoff_seconds": [10, 30, 120, 600]}):
            monkeypatch.setenv(RETRY_POLICY_ENV, json.dumps(offered_policy))
            with pytest.raises(ScoreDeliveryConflict, match="VERSION_OR_STATE"):
                delivery.retry_execution(request["executionRequestId"], principal=principal,
                    expected_version=receipt["actualVersion"], expected_job_version=receipt["jobVersion"],
                    reason="Synthetic exhausted retry", idempotency_key=retry_key, correlation_id=str(uuid4()))
            with pytest.raises(ScoreDeliveryConflict, match="ACTIVE_OR_FAILED"):
                delivery.create_execution(replace(original_command, idempotency_key=str(uuid4())), principal=principal)
    else:
        assert row["status"] == receipt["status"] == "RETRYING"
        assert queued.status == JobStatus.QUEUED and queued.delivery_state == JobDeliveryState.RETRYING
        assert row["next_attempt_at"] is not None and row["dead_lettered_at"] is None
        assert dead_letters == [] and failures == []
    replay = delivery.create_execution(original_command, principal=principal)
    assert replay == receipt and replay["created"] is False
    with pytest.raises(JobFenceRejectedError):
        handler(claimed, bundle, model_runtime=runtime, model_admission=authority)
    assert len(failed_calls) == 1
    assert _physical(db, request["jobId"]) == row
    assert bundle.job_queue.get(request["jobId"]) == queued
    assert delivery.get_execution(request["executionRequestId"], principal=principal) == receipt
    assert bundle.outbox_repository.get_unpublished_events() == events
    assert _physical(db, promotion["site_score_job_id"]) == original_job
    bundle.assisted_intake_store.refresh(TENANT)
    assert bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]] == original_promotion
    assert bundle.listing_repository_for_tenant(TENANT).list_candidates() == candidates
    assert delivery._reports(TENANT).history(promotion["candidate_site_id"]) == reports


@pytest.mark.parametrize("fault", ["audit", "outbox"])
def test_fresh_dead_letter_settlement_rolls_back_and_rejects_stale_attempt(successful, monkeypatch, fault):
    import json

    from modules.listing.application.intake_score_retry_policy import RETRY_POLICY_ENV
    from shared.jobs.queue import JobFenceRejectedError

    db, bundle, promotion, _, principal, _, delivery = successful
    monkeypatch.setenv(RETRY_POLICY_ENV, json.dumps({
        "policy_id": "synthetic-fresh-dlq-fault-v1", "version": 1,
        "max_attempts": 1, "backoff_seconds": [],
    }))
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    claimed = _claim(bundle, request["jobId"])
    attempt = delivery.begin_attempt(claimed)
    assert attempt is not None
    before = _physical(db, request["jobId"])
    assert before["status"] == "RUNNING" and before["attempt"] == before["max_attempts"] == 1
    assert before["payload"]["worker_acceptance"]["accepted_fence"] == attempt.token["fence"]
    original_job = _physical(db, promotion["site_score_job_id"])
    original_promotion = deepcopy(bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]])
    candidates = deepcopy(bundle.listing_repository_for_tenant(TENANT).list_candidates())
    reports = delivery._reports(TENANT).history(promotion["candidate_site_id"])
    documents = delivery._documents(TENANT)
    saved_documents = {collection: documents.store.list_all(collection)
                       for collection in (documents.REQUESTS, documents.HEADS, documents.KEYS)}
    # Include audit delivery rows so a leaked audit enqueue cannot escape detection.
    queue_rows = bundle.engine.query("SELECT * FROM durable_jobs ORDER BY job_id")
    audits = deepcopy(bundle.assisted_intake_store.workflow_audits)
    audit_writer = bundle.assisted_intake_store._canonical_audit_sink.writer
    canonical_audits = audit_writer.list_events(TENANT)
    events = bundle.outbox_repository.get_unpublished_events()
    assert not any(event.event_type == "job.dead_lettered" and event.payload.get("job_id") == request["jobId"]
                   for event in events)
    with monkeypatch.context() as fault_patch:
        if fault == "audit":
            original_flush = bundle.assisted_intake_store.flush

            def fail_flush():
                original_flush()
                raise RuntimeError("synthetic-dlq-audit-fault")

            fault_patch.setattr(bundle.assisted_intake_store, "flush", fail_flush)
        else:
            original_save = bundle.outbox_repository.save

            def fail_save(event):
                original_save(event)
                if event.event_type == "job.dead_lettered" and event.payload.get("job_id") == request["jobId"]:
                    raise RuntimeError("synthetic-dlq-outbox-fault")

            fault_patch.setattr(bundle.outbox_repository, "save", fail_save)
        with pytest.raises(RuntimeError, match=f"synthetic-dlq-{fault}-fault"):
            delivery.fail_attempt(claimed, attempt, error_code="SITESCORE_INFERENCE_UNAVAILABLE", retryable=True)
    assert _physical(db, request["jobId"]) == before
    assert bundle.engine.query("SELECT * FROM durable_jobs ORDER BY job_id") == queue_rows
    assert {collection: documents.store.list_all(collection) for collection in saved_documents} == saved_documents
    bundle.assisted_intake_store.refresh(TENANT)
    assert bundle.assisted_intake_store.workflow_audits == audits
    assert audit_writer.list_events(TENANT) == canonical_audits
    assert bundle.outbox_repository.get_unpublished_events() == events
    # Expire the actual accepted lease using the existing fault-test mechanism.
    with db.connect() as connection:
        connection.execute("UPDATE workflow.jobs SET lease_expires_at=now()-interval '1 minute' WHERE job_id=%s",
                           (request["jobId"],))
    stale = _physical(db, request["jobId"])
    with pytest.raises(JobFenceRejectedError, match="SITESCORE_RESULT_FENCE_REJECTED"):
        delivery.fail_attempt(claimed, attempt, error_code="SITESCORE_INFERENCE_UNAVAILABLE", retryable=True)
    assert _physical(db, request["jobId"]) == stale
    assert bundle.engine.query("SELECT * FROM durable_jobs ORDER BY job_id") == queue_rows
    assert {collection: documents.store.list_all(collection) for collection in saved_documents} == saved_documents
    bundle.assisted_intake_store.refresh(TENANT)
    assert bundle.assisted_intake_store.workflow_audits == audits
    assert audit_writer.list_events(TENANT) == canonical_audits
    assert bundle.outbox_repository.get_unpublished_events() == events
    assert _physical(db, promotion["site_score_job_id"]) == original_job
    assert bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]] == original_promotion
    assert bundle.listing_repository_for_tenant(TENANT).list_candidates() == candidates
    assert delivery._reports(TENANT).history(promotion["candidate_site_id"]) == reports


def test_same_key_pending_and_successful_replay_never_enqueue_or_infer(successful):
    _, bundle, promotion, runtime, principal, authority, delivery = successful
    original_command = command(delivery, promotion, principal)
    first = delivery.create_execution(original_command, principal=principal)
    pending = delivery.create_execution(original_command, principal=principal)
    assert pending["executionRequestId"] == first["executionRequestId"] and pending["created"] is False
    handle_score_execution(_claim(bundle, first["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    authority.revoked = True
    replay = delivery.create_execution(original_command, principal=principal)
    assert replay["status"] == "SUCCEEDED" and replay["created"] is False
    assert len(runtime.calls) == 2
    assert len(delivery._documents(TENANT).store.list_all(ScoreExecutionDocuments.REQUESTS)) == 1


def test_new_key_after_success_uses_latest_predecessor_but_original_parent_stays_fixed(successful):
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    first = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    handle_score_execution(_claim(bundle, first["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    second = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    handle_score_execution(_claim(bundle, second["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    saved = delivery.get_execution(second["executionRequestId"], principal=principal)
    assert saved["result"]["report_version"] == 3
    document = delivery._documents(TENANT).store.get(ScoreExecutionDocuments.REQUESTS, second["executionRequestId"])
    assert document["original_job_id"] == promotion["site_score_job_id"]
    assert document["predecessor_job_id"] == first["jobId"]
    assert _physical(db, promotion["site_score_job_id"])["status"] == "SUCCEEDED"


def test_same_key_changed_payload_and_other_active_key_are_conflicts(successful):
    _, _, promotion, runtime, principal, _, delivery = successful
    original_command = command(delivery, promotion, principal)
    delivery.create_execution(original_command, principal=principal)
    with pytest.raises(ScoreDeliveryConflict, match="IDEMPOTENCY"):
        delivery.create_execution(replace(original_command, reason="changed command"), principal=principal)
    with pytest.raises(ScoreDeliveryConflict, match="ACTIVE"):
        delivery.create_execution(replace(original_command, idempotency_key=str(uuid4())), principal=principal)
    assert len(runtime.calls) == 1


def test_revocation_during_infer_never_publishes_or_downgrades_original_human_status(successful):
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    repo = bundle.listing_repository_for_tenant(TENANT)
    candidate = repo.list_candidates()[0]
    candidate.candidate_site = replace(candidate.candidate_site, site_status="opened")
    repo.save_candidate(candidate)
    before = _physical(db, promotion["site_score_job_id"])
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    old_infer = runtime.infer
    def revoke(**kwargs):
        result = old_infer(**kwargs)
        authority.revoked = True
        return result
    runtime.infer = revoke
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    failed = delivery.get_execution(request["executionRequestId"], principal=principal)
    assert failed["status"] == "FAILED" and failed["result"] is None
    assert delivery._reports(TENANT).latest(request["candidateSiteId"]).report_version == 1
    assert _physical(db, promotion["site_score_job_id"]) == before
    assert repo.list_candidates()[0].candidate_site.site_status == "opened"
    authority.revoked = False
    with pytest.raises(ScoreDeliveryConflict, match="ACTIVE_OR_FAILED"):
        delivery.create_execution(command(delivery, promotion, principal), principal=principal)


def test_enqueue_fault_rolls_back_request_head_job_delivery_and_audit(successful, monkeypatch):
    db, bundle, promotion, _, principal, _, delivery = successful
    before = _physical(db, promotion["site_score_job_id"])
    original = bundle.job_queue.enqueue
    def broken(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("synthetic-enqueue-fault")
    monkeypatch.setattr(bundle.job_queue, "enqueue", broken)
    with pytest.raises(RuntimeError, match="synthetic-enqueue-fault"):
        delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    assert delivery._documents(TENANT).store.list_all(ScoreExecutionDocuments.REQUESTS) == []
    assert delivery._documents(TENANT).store.list_all(ScoreExecutionDocuments.HEADS) == []
    with db.connect() as connection:
        assert connection.execute("SELECT count(*) FROM workflow.jobs WHERE job_type='sitescore-execution'").fetchone()[0] == 0
    assert _physical(db, promotion["site_score_job_id"]) == before


def test_current_recorded_hard_rule_withdrawal_denies_before_new_job(successful):
    _, bundle, promotion, runtime, principal, _, delivery = successful
    expected = command(delivery, promotion, principal)
    repo = bundle.listing_repository_for_tenant(TENANT)
    listing_id = repo.list_candidates()[0].candidate_site.listing_id
    documents = delivery._documents(TENANT)
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    metadata = deepcopy(documents.store.get(DurableAssistedIntakeRepository._LISTING_META, listing_id) or {})
    documents.store.put(DurableAssistedIntakeRepository._LISTING_META, listing_id, {"hardRuleFailures": None})
    with pytest.raises(ScoreDeliveryDenied, match="CURRENT_HARD_RULE"):
        delivery.create_execution(expected, principal=principal)
    assert len(runtime.calls) == 1
    assert documents.store.list_all(ScoreExecutionDocuments.REQUESTS) == []

    # The completed original job is historical. A fresh request must reject a
    # current domain/metadata conflict before pinning its own new fingerprint.
    candidate = repo.list_candidates()[0]
    recorded = getattr(candidate.listing, "prior_90d_cell_net_revenue", None)
    assert recorded is not None and recorded == candidate.prior_90d_cell_net_revenue
    metadata["prior90dCellNetRevenue"] = recorded
    documents.store.put(DurableAssistedIntakeRepository._LISTING_META, listing_id, metadata)
    delivery._current_inputs(TENANT, candidate)
    current = repo.get_listing(listing_id)
    object.__setattr__(current, "prior_90d_cell_net_revenue", recorded + 1)
    # Replace only the existing recorded row; identity/address/dedup stay intact.
    repo._store.put(repo._LISTINGS, listing_id, current)
    with pytest.raises(ScoreDeliveryDenied, match="CURRENT_INPUT_EVIDENCE_CONFLICT"):
        delivery.create_execution(expected, principal=principal)
    assert len(runtime.calls) == 1
    assert documents.store.list_all(ScoreExecutionDocuments.REQUESTS) == []


def test_retry_failed_execution_uses_same_job_generation_and_preserves_candidate_status(successful):
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    original_infer = runtime.infer
    def fail(**kwargs):
        raise ProductionModelApprovalError("synthetic-attempt-failure")
    runtime.infer = fail
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    failed = delivery.get_execution(request["executionRequestId"], principal=principal)
    old = _physical(db, request["jobId"])
    key = str(uuid4())
    retried = delivery.retry_execution(request["executionRequestId"], principal=principal,
        expected_version=failed["actualVersion"], expected_job_version=failed["jobVersion"], reason="Synthetic local retry", idempotency_key=key, correlation_id=str(uuid4()))
    assert retried["jobId"] == request["jobId"] and retried["status"] == "QUEUED"
    retried_payload = _physical(db, request["jobId"])["payload"]
    assert retried_payload["generation"] == old["payload"]["generation"] + 1
    origin = old["payload"]["prediction_origin_time"]
    assert retried_payload["prediction_origin_time"] == origin
    replay = delivery.retry_execution(request["executionRequestId"], principal=principal,
        expected_version=failed["actualVersion"], expected_job_version=failed["jobVersion"], reason="Synthetic local retry", idempotency_key=key, correlation_id=str(uuid4()))
    assert replay["jobVersion"] == retried["jobVersion"]
    runtime.infer = original_infer
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    assert delivery.get_execution(request["executionRequestId"], principal=principal)["status"] == "SUCCEEDED"
    report = delivery._reports(TENANT).latest(promotion["candidate_site_id"])
    assert report is not None and report.prediction_origin_time == datetime.fromisoformat(origin)
    assert _physical(db, promotion["site_score_job_id"])["status"] == "SUCCEEDED"


@pytest.mark.parametrize("same_key", [True, False])
def test_independent_engines_concurrent_requests_reserve_one_active_owner(successful, monkeypatch, same_key):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    db, bundle, promotion, runtime, principal, _, first_owner = successful
    other = _bundle(db, monkeypatch)
    try:
        second_owner = ScoreExecutionJobRepository(other, model_admission=SyntheticModelAuthority(other, runtime))
        original = command(first_owner, promotion, principal)
        alternate = original if same_key else replace(original, idempotency_key=str(uuid4()))
        barrier = Barrier(2)
        def create(owner, cmd):
            barrier.wait(timeout=10)
            try:
                return owner.create_execution(cmd, principal=principal)
            except ScoreDeliveryConflict as exc:
                return exc
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(create, first_owner, original), pool.submit(create, second_owner, alternate)]
            results = [f.result(timeout=30) for f in futures]
        receipts = [value for value in results if isinstance(value, dict)]
        assert len(receipts) == (2 if same_key else 1)
        assert len({receipt["executionRequestId"] for receipt in receipts}) == 1
        assert len(first_owner._documents(TENANT).store.list_all(ScoreExecutionDocuments.REQUESTS)) == 1
        assert len(runtime.calls) == 1
    finally:
        other.engine.close()


def test_publication_fault_rolls_back_report_prediction_candidate_and_job(successful, monkeypatch):
    from modules.sitescore.application.intake_score_worker import _JobResultRepository
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    before = deepcopy(bundle.listing_repository_for_tenant(TENANT).list_candidates()[0])
    original = _JobResultRepository.save_prediction_run
    def fault(self, run):
        original(self, run)
        raise RuntimeError("synthetic-result-fault")
    monkeypatch.setattr(_JobResultRepository, "save_prediction_run", fault)
    with pytest.raises(RuntimeError, match="synthetic-result-fault"):
        handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    row = _physical(db, request["jobId"])
    assert row["status"] == "RUNNING" and row["result"] is None
    assert delivery._reports(TENANT).latest(promotion["candidate_site_id"]).report_version == 1
    assert vars(bundle.listing_repository_for_tenant(TENANT).list_candidates()[0]) == vars(before)


@pytest.mark.parametrize("operation", ["create", "retry"])
@pytest.mark.parametrize("constraint", ["body", "header", "tenant"])
def test_signed_score_actor_intent_conflict_does_not_write(successful, tmp_path, monkeypatch,
                                                        operation, constraint):
    from datetime import UTC, datetime, timedelta

    from apps.api.oday_api.security import dependencies
    from models.shared_ml.current_model_admission import CurrentModelAdmissionPort
    from modules.opsboard.auth import (
        AuthBoundaryConfig,
        AuthenticationBoundary,
        SigningKey,
        encode_compact_jwt,
    )
    from tests.integration.test_production_model_runtime import _registered_governed_runtime

    db, bundle, promotion, _, _, _, _ = successful
    actor_b = "00000000-0000-0000-0000-000000000203"
    actor_denied = "00000000-0000-0000-0000-000000000204"
    with monkeypatch.context() as fixture_environment:
        fixture_environment.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        fixture_environment.setenv("ODP_PRODUCT_MODE", "poc")
        fixture_environment.setenv("ODAY_ENV", "test")
        runtime, _ = _registered_governed_runtime(tmp_path / "signed-context-model", bundle.learninghub_repository)
    port = CurrentModelAdmissionPort(runtime=runtime, registry_repository=bundle.learninghub_repository,
                                     engine=bundle.engine, tenant_id=TENANT)
    owner = ScoreExecutionJobRepository(bundle, model_admission=port)
    client = operator_client(bundle, runtime, owner)
    signing_key = SigningKey(kid="synthetic-score-intent", algorithm="HS256",
                             secret=b"explicit-local-synthetic-score-intent-key")
    boundary = AuthenticationBoundary(AuthBoundaryConfig(
        issuer="https://score-intent.example.invalid", audiences=frozenset({"local-score-intent"}),
        signing_keys={signing_key.kid: signing_key}, principal_mappings={
            MANAGER: {"roles": ["site_reviewer", "expansion_user"], "scope": {"tenant_id": TENANT}},
            actor_b: {"roles": ["site_reviewer", "expansion_user"], "scope": {"tenant_id": TENANT}},
            actor_denied: {"roles": [], "scope": {"tenant_id": TENANT}},
        }))
    monkeypatch.setattr(dependencies, "_default_boundary", boundary)
    calls = []
    original_infer = runtime.infer
    def infer(**kwargs):
        calls.append(kwargs)
        return original_infer(**kwargs)
    monkeypatch.setattr(runtime, "infer", infer)
    key, correlation = str(uuid4()), str(uuid4())
    def headers(actor, **extra):
        now = datetime.now(UTC)
        token = encode_compact_jwt({"sub": actor, "iss": "https://score-intent.example.invalid",
            "aud": "local-score-intent", "iat": now.timestamp(),
            "exp": (now + timedelta(minutes=20)).timestamp()}, signing_key)
        return {"Authorization": "Bearer " + token, "Idempotency-Key": key,
                "X-Correlation-Id": correlation, **extra}
    def business_counts():
        return {table: bundle.engine.query_one(f"SELECT count(*) AS n FROM {table}")["n"]
                for table in ("workflow.jobs", "durable_jobs", "durable_documents")}
    candidate_id = promotion["candidate_site_id"]
    response = client.get(f"/api/v1/operator/network-scoring/candidates/{candidate_id}/execution-context",
                          headers=headers(MANAGER))
    assert response.status_code == 200, response.text
    context = response.json()
    assert context["tenantId"] == TENANT
    body = {"expectedReportId": context["reportId"], "expectedReportVersion": context["reportVersion"],
            "expectedJobVersion": context["jobVersion"], "reason": "Synthetic signed score intent"}
    url = f"/api/v1/operator/network-scoring/candidates/{candidate_id}/score"
    before = business_counts()
    denied = client.post(url, headers=headers(actor_denied), json=body)
    assert denied.status_code == 403
    assert business_counts() == before
    prior_job = None
    if operation == "retry":
        first = client.post(url, headers=headers(MANAGER), json=body)
        assert first.status_code == 202, first.text
        receipt = first.json()["executionRequest"]
        assert first.json()["commandReceipt"]["actorSubjectId"] == MANAGER
        with db.connect() as connection:
            connection.execute("UPDATE workflow.jobs SET cancellation_requested_at=now() WHERE job_id=%s",
                               (receipt["jobId"],))
        handle_score_execution(_claim(bundle, receipt["jobId"]), bundle, model_runtime=runtime, model_admission=port)
        cancelled = client.get(f"/api/v1/operator/network-scoring/execution-requests/{receipt['executionRequestId']}",
                               headers=headers(MANAGER)).json()
        assert cancelled["status"] == "CANCELLED"
        prior_job = deepcopy(_physical(db, receipt["jobId"]))
        body = {"expectedVersion": cancelled["actualVersion"], "expectedJobVersion": cancelled["jobVersion"],
                "reason": "Synthetic same-job retry intent"}
        url = f"/api/v1/operator/network-scoring/execution-requests/{receipt['executionRequestId']}/retry"
    stale_headers = headers(actor_b)
    if constraint == "body":
        body["expectedActorSubjectId"] = MANAGER
    elif constraint == "header":
        stale_headers["If-Actor-Match"] = MANAGER
    else:
        body["expectedTenantId"] = str(uuid4())
    before = business_counts()
    refused = client.post(url, headers=stale_headers, json=body)
    assert refused.status_code == 409, refused.text
    assert business_counts() == before
    if prior_job is not None:
        assert _physical(db, receipt["jobId"]) == prior_job
    assert owner._reports(TENANT).latest(candidate_id).report_version == 1
    assert calls == []


def test_actual_foreign_registry_cannot_verify_current_candidate_model(successful, tmp_path, monkeypatch):
    from models.shared_ml.current_model_admission import CurrentModelAdmissionPort
    from models.shared_ml.production_runtime import ProductionModelRegistryError
    from modules.sitescore.domain.scoring import SITESCORE_FEATURE_VERSION
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.repositories import DurableLearningHubRepository
    from tests.integration.test_operator_intake_workflow_postgresql import _headers
    from tests.integration.test_production_model_runtime import _registered_governed_runtime

    _, bundle, promotion, _, principal, _, _ = successful
    foreign_store = TenantScopedDocumentStore(bundle.learninghub_repository._store, str(uuid4()))
    foreign_repository = DurableLearningHubRepository(foreign_store)
    with monkeypatch.context() as fixture_environment:
        fixture_environment.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        fixture_environment.setenv("ODP_PRODUCT_MODE", "poc")
        fixture_environment.setenv("ODAY_ENV", "test")
        runtime, artifact = _registered_governed_runtime(tmp_path / "foreign-model", foreign_repository)
    loads, inferences = [], []
    original_loader, original_infer = runtime.artifact_loader, runtime.infer
    def load(*args):
        loads.append(args)
        return original_loader(*args)
    def infer(**kwargs):
        inferences.append(kwargs)
        return original_infer(**kwargs)
    monkeypatch.setattr(runtime, "artifact_loader", load)
    monkeypatch.setattr(runtime, "infer", infer)
    port = CurrentModelAdmissionPort(runtime=runtime, registry_repository=foreign_repository,
                                    engine=bundle.engine, tenant_id=None)
    delivery = ScoreExecutionJobRepository(bundle, model_admission=port)
    reports = delivery._reports(TENANT)
    before_report = reports.latest(promotion["candidate_site_id"])
    before_jobs = bundle.engine.query_one("SELECT count(*) AS n FROM workflow.jobs")["n"]
    # Use real approved metadata in the foreign store so an empty registry
    # cannot accidentally make this tenant isolation regression pass.
    model_receipt = port.read(service="sitescore", expected_feature_schema_version=SITESCORE_FEATURE_VERSION)
    assert model_receipt["receipt_sha256"] and artifact.is_file()
    assert foreign_store.engine is bundle.engine
    response = operator_client(bundle, runtime, delivery).get("/api/v1/operator/network-scoring", headers=_headers())
    assert response.status_code == 200, response.text
    candidate = next(row for row in response.json()["candidates"] if row["id"] == promotion["candidate_site_id"])
    assert candidate["currentAdmission"]["model"]["state"] == "unverified"
    with pytest.raises(ProductionModelRegistryError, match="different tenant scope"):
        with port.guard(model_receipt, tenant_id=TENANT):
            pytest.fail("foreign registry reached publication")
    with pytest.raises(ProductionModelRegistryError, match="different tenant scope"):
        delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    assert reports.latest(promotion["candidate_site_id"]) == before_report
    assert bundle.engine.query_one("SELECT count(*) AS n FROM workflow.jobs")["n"] == before_jobs
    assert loads == [] and inferences == []


def test_authoritative_fresh_worker_executes_actual_registered_artifact(successful, tmp_path, monkeypatch):
    from models.shared_ml.current_model_admission import CurrentModelAdmissionPort
    from tests.integration.test_production_model_runtime import _registered_governed_runtime
    db, bundle, promotion, _, principal, _, _ = successful
    # Build only the explicit local model fixture with live mode disabled;
    # restore it before exercising the production request/queue/worker boundary.
    with monkeypatch.context() as fixture_environment:
        fixture_environment.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        fixture_environment.setenv("ODP_PRODUCT_MODE", "poc")
        fixture_environment.setenv("ODAY_ENV", "test")
        runtime, artifact = _registered_governed_runtime(tmp_path / "synthetic-model", bundle.learninghub_repository)
    authority = CurrentModelAdmissionPort(runtime=runtime, registry_repository=bundle.learninghub_repository, engine=bundle.engine, tenant_id=TENANT)
    delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
    actual = []
    builds = []
    import modules.listing.application.intake_score_delivery as worker_delivery
    original_builder = worker_delivery.feature_from_candidate
    def build(actual_draft, *, tenant_id):
        feature = original_builder(actual_draft, tenant_id=tenant_id)
        builds.append((actual_draft, tenant_id, feature))
        return feature
    monkeypatch.setattr(worker_delivery, "feature_from_candidate", build)
    original = runtime.infer
    loads = []
    original_loader = runtime.artifact_loader
    def artifact_loader(*args):
        loads.append(args)
        return original_loader(*args)
    monkeypatch.setattr(runtime, "artifact_loader", artifact_loader)
    def infer(**kwargs):
        result = original(**kwargs)
        actual.append(result)
        return result
    monkeypatch.setattr(runtime, "infer", infer)
    from tests.integration.test_operator_intake_workflow_postgresql import _headers
    client = operator_client(bundle, runtime, delivery)
    read = client.get("/api/v1/operator/network-scoring", headers=_headers())
    assert read.status_code == 200, read.text
    current_candidate = next(row for row in read.json()["candidates"] if row["id"] == promotion["candidate_site_id"])
    assert current_candidate["currentAdmission"]["model"]["state"] == "verified"
    assert all(current_candidate["currentAdmission"][key]["state"] == "verified" for key in ("currentInputs", "source", "pit"))
    assert actual == [] and builds == [] and loads == []
    import json
    import os
    from pathlib import Path
    if readback_path := os.getenv("ODAY_CANONICAL_SCORE_READBACK"):
        network = client.get("/api/v1/operator/network-listings", headers=_headers())
        assert network.status_code == 200, network.text
        Path(readback_path).write_text(json.dumps({"network": network.json(), "scoring": read.json(), "candidateId": promotion["candidate_site_id"]}, indent=2) + "\n")
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    assert request["status"] == "QUEUED" and actual == [] and builds == [] and artifact.is_file()
    from apps.worker.oday_worker.handlers import build_default_registry
    from models.shared_ml.production_runtime import MlflowProductionModelRuntime
    monkeypatch.setattr(MlflowProductionModelRuntime, "from_environment", classmethod(lambda cls: runtime))
    claimed = _claim(bundle, request["jobId"])
    build_default_registry().get(claimed.job_type)(claimed, bundle)
    completed = delivery.get_execution(request["executionRequestId"], principal=principal)
    assert completed["status"] == "SUCCEEDED" and len(actual) == 1
    assert len(builds) == 1
    observed, tenant, feature = builds[0]
    pinned = delivery._documents(TENANT).store.get(ScoreExecutionDocuments.REQUESTS, request["executionRequestId"])
    bundle.assisted_intake_store.refresh(TENANT)
    intake = bundle.assisted_intake_store.intakes[promotion["intake_id"]]
    initial_promotion = bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]]
    assert tenant == TENANT and observed.candidate_site.candidate_site_id == promotion["candidate_site_id"]
    assert observed.candidate_site.listing_id == pinned["listing_id"]
    assert observed.candidate_site.address_id == observed.address.address_id
    assert delivery._fingerprint(intake, initial_promotion, observed) == pinned["input_sha256"]
    assert feature.monthly_rent == observed.listing.rent_amount == 54000
    assert feature.area_ping == observed.listing.area_ping == 22
    assert feature.geocode_confidence == observed.address.geocode_confidence == 0.95
    assert feature.prior_90d_cell_net_revenue == 1_800_000.0
    assert feature.prior_90d_cell_transaction_count == 720
    assert feature.prior_90d_cell_store_count == 4
    assert feature.feature_snapshot_time == observed.feature_snapshot_time
    result = _physical(db, request["jobId"])["result"]
    assert result["model_lineage"]["model_engine"] == "lightgbm.LGBMRegressor"
    assert result["model_lineage"]["model_approved_by"] == "reviewer-a"
    assert result["model_version"] == "sitescore_propensity:2026.07.24"
    assert completed["result"]["report_version"] == 2
    report = delivery._reports(TENANT).get_report(result["report_id"])
    from modules.opsboard.application.network_scoring import NetworkScoringService
    assert NetworkScoringService._scorecard_from_report(report)["score"] is None
    assert report.model_version == result["model_version"]
    assert report.feature_snapshot_time is not None and report.prediction_origin_time is not None
    assert report.sitescore_run_id == result["sitescore_run_id"]
    assert delivery._reports(TENANT).get_prediction_run(result["prediction_run_id"]).model_version_id == result["model_version"]
    assert _physical(db, promotion["site_score_job_id"])["status"] == "SUCCEEDED"
    # Current metadata reads preserve saved reports without loading estimators
    # or treating their historical modelVersion as today's approval.
    def snapshot(client):
        response = client.get("/api/v1/operator/network-scoring", headers=_headers())
        assert response.status_code == 200, response.text
        return next(row for row in response.json()["candidates"] if row["id"] == promotion["candidate_site_id"])
    before_reads = (len(actual), len(builds), len(loads))
    without_owner = snapshot(operator_client(bundle, runtime, None))
    assert without_owner["currentAdmission"]["model"]["state"] == "unverified"
    listing = bundle.listing_repository_for_tenant(TENANT).list_candidates()[0].listing
    with db.connect() as connection:
        connection.execute("UPDATE intake.source_registry SET kill_switch=true WHERE source_id=%s", (listing.source_id,))
    assert snapshot(client)["currentAdmission"]["source"]["state"] == "blocked"
    with db.connect() as connection:
        connection.execute("UPDATE intake.source_registry SET kill_switch=false WHERE source_id=%s", (listing.source_id,))
    from datetime import timedelta
    repository = bundle.listing_repository_for_tenant(TENANT)
    stale = repository.list_candidates()[0]
    stale.feature_snapshot_time -= timedelta(days=365)
    repository.save_candidate(stale)
    assert snapshot(client)["currentAdmission"]["pit"]["state"] == "blocked"
    from models.shared_ml.registry import ModelStage
    from modules.learninghub.infrastructure.mlflow_adapter import MlflowRegistryAdapter
    with monkeypatch.context() as fixture_environment:
        fixture_environment.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        fixture_environment.setenv("ODP_PRODUCT_MODE", "poc")
        fixture_environment.setenv("ODAY_ENV", "test")
        registry = MlflowRegistryAdapter(bundle.learninghub_repository, tracking_uri=runtime.tracking_uri, client=runtime.client, runtime_mode="test")
    registry.transition_stage(model_name="sitescore_propensity", version="2026.07.24", stage=ModelStage.RETIRED)
    withdrawn = snapshot(client)
    assert withdrawn["currentAdmission"]["model"]["state"] == "blocked"
    assert withdrawn["modelVersion"] == report.model_version
    assert (len(actual), len(builds), len(loads)) == before_reads
    assert delivery._reports(TENANT).latest(promotion["candidate_site_id"]).report_version == 2


@pytest.mark.parametrize("revoke", [False, True])
def test_original_worker_current_model_guard_uses_actual_same_authority(bridge_database, monkeypatch, tmp_path, revoke):
    from models.shared_ml.registry import ModelStage
    from modules.learninghub.infrastructure.mlflow_adapter import MlflowRegistryAdapter
    from tests.integration.test_production_model_runtime import _registered_governed_runtime
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        _, _, promotion = _approved_score(bridge_database, bundle, _promotion_client(bundle))
        with monkeypatch.context() as fixture_environment:
            fixture_environment.setenv("ODP_REQUIRE_LIVE_DATA", "false")
            fixture_environment.setenv("ODP_PRODUCT_MODE", "poc")
            fixture_environment.setenv("ODAY_ENV", "test")
            runtime, _ = _registered_governed_runtime(tmp_path / "synthetic-initial-model", bundle.learninghub_repository)
            registry = MlflowRegistryAdapter(bundle.learninghub_repository, tracking_uri=runtime.tracking_uri, client=runtime.client, runtime_mode="test")
        original = runtime.infer
        calls = []
        def infer(**kwargs):
            result = original(**kwargs)
            calls.append(result)
            if revoke:
                # The adapter was built as an explicit local fixture; its actual
                # writer key is still the production worker's PostgreSQL key.
                registry.transition_stage(model_name="sitescore_propensity", version="2026.07.24", stage=ModelStage.RETIRED)
            return result
        monkeypatch.setattr(runtime, "infer", infer)
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        row = _physical(bridge_database, promotion["site_score_job_id"])
        assert len(calls) == 1
        assert row["payload"]["model_admission"]["model_id"] == "sitescore_propensity:2026.07.24"
        assert row["status"] == ("FAILED" if revoke else "SUCCEEDED")
        from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
        from shared.infrastructure.persistence.repositories import DurableSiteScoreRepository
        reports = DurableSiteScoreRepository(TenantScopedDocumentStore(bundle.assisted_intake_store._store, TENANT))
        assert (reports.latest(promotion["candidate_site_id"]) is None) is revoke
        if not revoke:
            assert row["result"]["model_lineage"]["model_engine"] == "lightgbm.LGBMRegressor"
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("change", ["source", "hard_rule", "foreign_model"])
def test_current_authority_change_during_infer_has_zero_new_result(successful, change):
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    original = runtime.infer
    def infer(**kwargs):
        result = original(**kwargs)
        if change == "source":
            listing = bundle.listing_repository_for_tenant(TENANT).list_candidates()[0].listing
            with db.connect() as connection:
                connection.execute("UPDATE intake.source_registry SET kill_switch=true WHERE source_id=%s", (listing.source_id,))
        elif change == "hard_rule":
            from shared.infrastructure.persistence.operator_network_listings import (
                DurableAssistedIntakeRepository,
            )
            listing_id = bundle.listing_repository_for_tenant(TENANT).list_candidates()[0].candidate_site.listing_id
            delivery._documents(TENANT).store.put(DurableAssistedIntakeRepository._LISTING_META, listing_id, {"hardRuleFailures": None})
        else:
            result = replace(result, artifact_sha256="sha256:" + "f" * 64)
        return result
    runtime.infer = infer
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    failed = delivery.get_execution(request["executionRequestId"], principal=principal)
    assert failed["status"] == "FAILED" and failed["result"] is None
    assert delivery._reports(TENANT).latest(promotion["candidate_site_id"]).report_version == 1
    assert _physical(db, promotion["site_score_job_id"])["status"] == "SUCCEEDED"


def test_late_report_append_before_claim_does_not_infer_new_request(successful):
    _, bundle, promotion, runtime, principal, authority, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    reports = delivery._reports(TENANT)
    historical = reports.latest(promotion["candidate_site_id"])
    reports.save_report(historical)
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    assert len(runtime.calls) == 1
    assert delivery._reports(TENANT).latest(promotion["candidate_site_id"]).report_version == 2
    with bundle.engine.lock:
        document = delivery._documents(TENANT).store.get(ScoreExecutionDocuments.REQUESTS, request["executionRequestId"])
    assert document["status"] == "FAILED" and document["result"] is None


def test_stale_dual_lease_never_invokes_result_callback(successful):
    from shared.jobs.queue import JobFenceRejectedError
    db, bundle, promotion, _, principal, _, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    claimed = _claim(bundle, request["jobId"])
    attempt = delivery.begin_attempt(claimed)
    with db.connect() as connection:
        connection.execute("UPDATE workflow.jobs SET lease_expires_at=now()-interval '1 minute' WHERE job_id=%s", (request["jobId"],))
    called = []
    with pytest.raises(JobFenceRejectedError):
        delivery.commit_success(claimed, attempt, lambda: called.append(True))
    assert called == []
    assert delivery._reports(TENANT).latest(promotion["candidate_site_id"]).report_version == 1


def test_canonical_handler_registry_and_main_route_new_type_through_dual_owner():
    from apps.worker.oday_worker.handlers import build_default_registry
    from modules.sitescore.application.score_delivery import SITESCORE_EXECUTION_JOB_TYPE
    registry = build_default_registry()
    assert registry.get(SITESCORE_EXECUTION_JOB_TYPE) is handle_score_execution


@pytest.mark.parametrize("settle", [False, True])
def test_main_new_job_uses_dual_heartbeat_and_only_owner_settlement(successful, monkeypatch, settle):
    import time
    from threading import Event, Thread

    from apps.worker.oday_worker.main import ODayWorker
    from modules.sitescore.application.score_delivery import SITESCORE_EXECUTION_JOB_TYPE
    from shared.jobs.registry import JobRegistry
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    claimed = _claim(bundle, request["jobId"])
    supplied = []
    def claim(**kwargs):
        if supplied:
            return None
        supplied.append(True)
        return claimed
    monkeypatch.setattr(bundle.job_queue, "claim_next", claim)
    registry = JobRegistry()
    entered, release = Event(), Event()
    original = runtime.infer
    def infer(**kwargs):
        entered.set()
        assert release.wait(timeout=15)
        return original(**kwargs)
    runtime.infer = infer
    def handler(job, persistence):
        if settle:
            handle_score_execution(job, persistence, model_runtime=runtime, model_admission=authority)
    registry.register(SITESCORE_EXECUTION_JOB_TYPE, handler)
    worker = ODayWorker(persistence=bundle, registry=registry, worker_id=claimed.locked_by, heartbeat_interval_seconds=0.03)
    results = []
    thread = Thread(target=lambda: results.append(worker.run_once()))
    thread.start()
    if settle:
        assert entered.wait(timeout=15)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            current = _physical(db, request["jobId"])
            if current["payload"].get("heartbeat_count", 0) > 0:
                break
            time.sleep(0.02)
        assert current["payload"]["heartbeat_count"] > 0
        release.set()
    thread.join(timeout=20)
    assert not thread.is_alive() and results == [True]
    canonical = _physical(db, request["jobId"])
    if settle:
        assert canonical["status"] == "SUCCEEDED" and bundle.job_queue.get(request["jobId"]).status == JobStatus.SUCCEEDED
    else:
        assert canonical["status"] == "QUEUED" and canonical["result"] is None
        assert bundle.job_queue.get(request["jobId"]).status == JobStatus.RUNNING


@pytest.mark.parametrize("tamper", ["prediction_status", "feature_time", "prediction_origin", "summary"])
def test_predecessor_trace_mismatch_cannot_authorize_fresh_request(successful, tamper):
    from datetime import timedelta
    _, _, promotion, runtime, principal, _, delivery = successful
    reports = delivery._reports(TENANT)
    report = reports.latest(promotion["candidate_site_id"])
    run = reports.get_sitescore_run(report.sitescore_run_id)
    prediction = reports.get_prediction_run(run.prediction_run_id)
    if tamper == "prediction_status":
        prediction = replace(prediction, run_status="failed")
    elif tamper == "feature_time":
        prediction = replace(prediction, feature_snapshot_time=prediction.feature_snapshot_time + timedelta(seconds=1))
    elif tamper == "prediction_origin":
        prediction = replace(prediction, prediction_origin_time=prediction.prediction_origin_time + timedelta(seconds=1))
    else:
        run = replace(run, m12_p50=run.m12_p50 + 1)
    reports.save_prediction_run(prediction)
    reports.save_sitescore_run(run)
    with pytest.raises(ScoreDeliveryDenied, match="TRACE_UNVERIFIED"):
        command(delivery, promotion, principal)
    assert runtime.calls and len(runtime.calls) == 1
    assert delivery._documents(TENANT).store.list_all(ScoreExecutionDocuments.REQUESTS) == []


def test_actual_operator_factory_202_queued_job_worker_and_exact_receipt_get(successful):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.app.routes.operator import create_operator_router
    from modules.opsboard.application.operator_live_repository import OperatorLiveRepository
    from modules.sitescore.application.score_execution import SiteScoreExecutionService
    from tests.integration.test_operator_intake_workflow_postgresql import _headers
    _, bundle, promotion, runtime, principal, authority, delivery = successful
    app = FastAPI()
    app.state.job_queue = bundle.job_queue
    app.include_router(create_operator_router(audit_log=bundle.audit_log, document_store=bundle.assisted_intake_store._store,
        job_queue=bundle.job_queue, listing_repository_for_tenant=bundle.listing_repository_for_tenant,
        sitescore_repository_for_tenant=lambda tenant: bundle._scoped_repository("sitescore_repository", tenant),
        sitescore_decision_repository_for_tenant=bundle.sitescore_decision_store_for_tenant,
        avm_repository_for_tenant=lambda tenant: bundle._scoped_repository("avm_repository", tenant),
        netplan_repository_for_tenant=lambda tenant: bundle._scoped_repository("netplan_repository", tenant),
        priceops_repository_for_tenant=lambda tenant: bundle._scoped_repository("priceops_repository", tenant),
        model_runtime=runtime, score_execution_service=SiteScoreExecutionService(delivery),
        intake_workflow_store=bundle.assisted_intake_store, intake_workflow_policy=bundle.assisted_intake_workflow_policy,
        live_repository=OperatorLiveRepository(bundle), require_live_data=True, persistence_mode="postgresql", provider_mode="live"), prefix="/api/v1")
    client = TestClient(app)
    headers = {**_headers(), "X-Correlation-Id": str(uuid4()), "Idempotency-Key": str(uuid4())}
    path = f"/api/v1/operator/network-scoring/candidates/{promotion['candidate_site_id']}"
    current = client.get(path + "/execution-context", headers=headers)
    assert current.status_code == 200, current.text
    context = current.json()
    response = client.post(path + "/score", headers=headers, json={"actorRoleId": "platformAdmin",
        "expectedReportId": context["reportId"], "expectedReportVersion": context["reportVersion"],
        "expectedJobVersion": context["jobVersion"], "reason": "Synthetic API exact context"})
    assert response.status_code == 202, response.text
    request = response.json()["executionRequest"]
    assert request["status"] == "QUEUED" and request["result"] is None and len(runtime.calls) == 1
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    read = client.get(f"/api/v1/operator/network-scoring/execution-requests/{request['executionRequestId']}", headers=headers)
    assert read.status_code == 200 and read.json()["status"] == "SUCCEEDED"
    assert read.json()["result"]["report_version"] == 2
    replay = client.post(path + "/score", headers=headers, json={"expectedReportId": context["reportId"],
        "expectedReportVersion": context["reportVersion"], "expectedJobVersion": context["jobVersion"], "reason": "Synthetic API exact context"})
    assert replay.status_code == 202 and replay.json()["executionRequest"]["created"] is False
    assert len(runtime.calls) == 2


def _assert_native_score_lineage_keeps_original_revision(database, bundle, promotion, original_ids):
    import json

    from psycopg.types.json import Jsonb

    from modules.external_data.application.assisted_intake import content_fingerprint
    from shared.infrastructure.persistence.canonical_intakes_sql import load_native_score_parents
    from tests.integration.test_operator_intake_promotion_postgresql import (
        _seed_native_ready_intake,
    )

    parents = {
        "intake_id": original_ids["intake_id"],
        "promotion_decision_id": promotion["promotion_decision_id"],
        "candidate_site_id": promotion["candidate_site_id"],
        "job_id": promotion["site_score_job_id"],
        "lock_mode": 1,
    }

    def read(tenant=TENANT):
        with bundle.canonical_identity_graph().transaction(tenant):
            return load_native_score_parents(bundle.engine, tenant, **parents)

    original_intake, original_promotion, original_candidate = read()
    assert original_intake["source_snapshot_id"] == original_ids["snapshot_id"]
    assert original_intake["parser_run_id"] == original_ids["parser_run_id"]
    # An isolated later revision with a different Intake's recorded snapshot.
    # This is a loader fixture. It does not authorize a new score.
    later = _seed_native_ready_intake(database)
    revision_id = str(uuid4())
    with database.connect(autocommit=False) as connection:
        connection.execute("SELECT set_config('app.tenant_id',%s,true)", (TENANT,))
        values, = connection.execute(
            "SELECT effective_values FROM expansion.listing_revisions WHERE tenant_id=%s AND listing_id=%s "
            "AND listing_revision_id=%s", (TENANT, original_ids["listing_id"], original_ids["revision_id"]),
        ).fetchone()
        revised_values = {**values, "rent": values["rent"] + 1}
        connection.execute(
            "INSERT INTO expansion.listing_revisions (listing_revision_id,tenant_id,listing_id,revision_no,"
            "revision_kind,source_snapshot_id,normalized_values,effective_values,material_fingerprint,"
            "supersedes_revision_id) "
            "SELECT %s,tenant_id,listing_id,revision_no+1,'CONTENT_CHANGED',%s,%s,%s,%s,"
            "listing_revision_id FROM expansion.listing_revisions "
            "WHERE tenant_id=%s AND listing_id=%s AND listing_revision_id=%s",
            (revision_id, later["snapshot_id"], Jsonb(revised_values), Jsonb(revised_values),
             content_fingerprint(revised_values), TENANT, original_ids["listing_id"], original_ids["revision_id"]),
        )
        connection.execute(
            "UPDATE expansion.listings SET current_revision_id=%s,version=version+1 WHERE tenant_id=%s AND listing_id=%s",
            (revision_id, TENANT, original_ids["listing_id"]),
        )
        connection.commit()

    intake, saved_promotion, current_candidate = read()
    assert intake == original_intake
    assert saved_promotion == original_promotion
    assert original_candidate.listing.snapshot_id == original_ids["snapshot_id"]
    assert current_candidate.listing.snapshot_id == later["snapshot_id"]
    assert current_candidate.listing.rent_amount == original_candidate.listing.rent_amount + 1
    with pytest.raises(ScoreDeliveryDenied, match="^SITESCORE_PARENT_BINDING_DENIED$"):
        read(str(uuid4()))

    # Refuse a missing revision or one owned by another Listing, even
    # though the current revision is readable.
    graph = bundle.canonical_identity_graph()
    for revision in (str(uuid4()), later["revision_id"]):
        with pytest.raises(ScoreDeliveryDenied, match="^SITESCORE_PARENT_BINDING_DENIED$"), graph.transaction(TENANT):
            bundle.engine.execute(
                "UPDATE expansion.promotion_decisions SET gate_snapshot=?::jsonb "
                "WHERE tenant_id=? AND promotion_decision_id=?",
                (json.dumps({**original_promotion["gate_snapshot"], "listing_revision_id": revision}),
                 TENANT, promotion["promotion_decision_id"]),
            )
            read()
    assert read()[1] == original_promotion


@pytest.mark.parametrize("retrieved", [False, True], ids=["manual", "retrieved"])
def test_actual_operator_native_postgresql_rescore_commits_canonical_audit(bridge_database, monkeypatch, retrieved):
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from apps.api.oday_api.security import dependencies
    from apps.worker.oday_worker.handlers import build_default_registry
    from modules.listing.application.intake_score_delivery import IntakeScoreJobRepository
    from modules.opsboard.auth import (
        AuthBoundaryConfig,
        AuthenticationBoundary,
        SigningKey,
        encode_compact_jwt,
    )
    from tests.intake_registry_fixture import APPROVER
    from tests.integration.test_operator_intake_promotion_postgresql import (
        _claim_native_score_job,
        _seed_native_ready_intake,
    )

    bundle = _bundle(bridge_database, monkeypatch)
    try:
        ids = _seed_native_ready_intake(bridge_database, retrieved=retrieved)
        canonical = bundle.canonical_intakes()
        proposal = canonical.request_promotion(TENANT, MANAGER, intake_id=ids['intake_id'],
            expected_intake_version=3, target_format_code='ODAY_G2', reason='Synthetic native request',
            gate_snapshot_sha256='a' * 64, idempotency_key='synthetic-http-native-proposal')
        promoted = canonical.review_promotion(TENANT, APPROVER, promotion_decision_id=proposal['promotion_decision_id'],
            expected_version=proposal['version'], decision='APPROVE', reason='Synthetic independent approval',
            risk_acknowledged=True, idempotency_key='synthetic-http-native-approve',
            score_dispatcher=IntakeScoreJobRepository(bundle))
        runtime = RecordingRuntime()
        handle_intake_score(
            _claim_native_score_job(bundle, promoted['site_score_job_id']), bundle, model_runtime=runtime,
        )
        original_job = _physical(bridge_database, promoted['site_score_job_id'])
        original_promotion = canonical.get_promotion(TENANT, proposal['promotion_decision_id'])
        assert original_job['status'] == 'SUCCEEDED' and original_promotion['status'] == 'COMPLETED'
        authority = SyntheticModelAuthority(bundle, runtime)
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
        reports = delivery._reports(TENANT)
        candidate_id = promoted['candidate_site_id']
        original_report = reports.latest(candidate_id)
        assert original_report.report_version == 1
        key = SigningKey(kid='synthetic-native-fresh-score', algorithm='HS256',
                         secret=b'synthetic-only-fresh-native-score-http')
        audience = 'urn:odp:test:native-fresh-score'
        boundary = AuthBoundaryConfig(local_issuer='urn:odp:identity:local', local_audiences=frozenset({audience}),
            local_signing_keys={key.kid: key}, identity_store=bundle.identity_store, session_service=bundle.session_service)
        monkeypatch.setattr(dependencies, '_default_boundary', AuthenticationBoundary(boundary, audit_log=bundle.audit_log))
        session = bundle.session_service.create_session(account_id=UUID(MANAGER), provider='local_password')
        now = datetime.now(UTC)
        token = encode_compact_jwt({'sub': MANAGER, 'sid': str(session.session_id), 'tenant_id': TENANT,
            'iss': boundary.local_issuer, 'aud': audience, 'iat': now.timestamp(),
            'exp': (now + timedelta(minutes=20)).timestamp()}, key)
        headers = {'Authorization': 'Bearer ' + token, 'If-Actor-Match': MANAGER,
            'X-Correlation-Id': str(uuid4()), 'Idempotency-Key': str(uuid4())}
        base = '/api/v1/operator/network-scoring'
        path = f'{base}/candidates/{promoted["candidate_site_id"]}'
        with operator_client(bundle, runtime, delivery) as client:
            context = client.get(path + '/execution-context', headers=headers)
            assert context.status_code == 200, context.text
            current = context.json()
            body = {'expectedActorSubjectId': MANAGER, 'expectedTenantId': TENANT,
                'expectedReportId': current['reportId'], 'expectedReportVersion': current['reportVersion'],
                'expectedJobVersion': current['jobVersion'], 'reason': 'Synthetic native rerun test receipt'}
            denied = client.post(path + '/score', json=body)
            assert denied.status_code == 401
            mismatched = client.post(path + '/score', headers={**headers, 'If-Actor-Match': APPROVER}, json=body)
            assert mismatched.status_code == 409 and mismatched.json()['detail']['code'] == 'ACTOR_CONTEXT_CONFLICT'
            response = client.post(path + '/score', headers=headers, json=body)
            assert response.status_code == 202, response.text
            accepted = response.json()['executionRequest']
            assert accepted['status'] == 'QUEUED' and accepted['result'] is None and len(runtime.calls) == 1
            claimed = _claim_native_score_job(bundle, accepted['jobId'])
            handler = build_default_registry().get(claimed.job_type)
            assert handler is handle_score_execution
            handler(claimed, bundle, model_runtime=runtime, model_admission=authority)
            exact = client.get(f'{base}/execution-requests/{accepted["executionRequestId"]}', headers=headers)
            assert exact.status_code == 200 and exact.json()['status'] == 'SUCCEEDED', exact.text
            assert exact.json()['result']['report_version'] == 2 and len(runtime.calls) == 2
            replay = client.post(path + '/score', headers=headers, json=body)
            assert replay.status_code == 202 and not replay.json()['executionRequest']['created']
            assert replay.json()['executionRequest']['jobId'] == accepted['jobId']
            assert len(runtime.calls) == 2

        audit = bundle.engine.query(
            'SELECT action,service_principal FROM audit.audit_events '
            'WHERE tenant_id=? AND resource_type=? AND resource_id=? ORDER BY sequence_no',
            (TENANT, 'sitescore_execution_request', accepted['executionRequestId']),
        )
        assert [(row['action'], row['service_principal']) for row in audit] == [
            ('sitescore.execution_requested', 'sitescore_execution_service'),
            ('sitescore.attempt_started', 'sitescore_worker'),
            ('sitescore.execution_accepted', 'sitescore_worker'),
            ('sitescore.completed', 'sitescore_worker'),
        ]
        bundle.assisted_intake_store.refresh(TENANT)
        assert ids['intake_id'] not in bundle.assisted_intake_store.intakes
        assert not any(row.get('intake_id') == ids['intake_id']
                       for row in bundle.assisted_intake_store.workflow_audits.values())
        assert reports.get_report(original_report.report_id) == original_report
        assert reports.latest(candidate_id).monthly_rent == original_report.monthly_rent == 54000
        assert _physical(bridge_database, promoted['site_score_job_id']) == original_job
        assert canonical.get_promotion(TENANT, proposal['promotion_decision_id']) == original_promotion
        _assert_native_score_lineage_keeps_original_revision(bridge_database, bundle, promoted, ids)
    finally:
        bundle.engine.close()

@pytest.mark.parametrize("after_infer", [False, True])
def test_cancelled_execution_retains_budget_and_authorized_retry_owns_same_job(successful, after_infer):
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    original_job = _physical(db, promotion["site_score_job_id"])
    before = _physical(db, request["jobId"])
    original_infer = runtime.infer
    def request_cancel():
        # Explicit trusted SQL cancellation control, never a user payload flag.
        with db.connect() as connection:
            connection.execute("UPDATE workflow.jobs SET cancellation_requested_at=now() WHERE job_id=%s", (request["jobId"],))
    if after_infer:
        def cancel(**kwargs):
            result = original_infer(**kwargs)
            request_cancel()
            return result
        runtime.infer = cancel
    else:
        request_cancel()
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    cancelled = delivery.get_execution(request["executionRequestId"], principal=principal)
    assert cancelled["status"] == "CANCELLED" and cancelled["result"] is None
    assert bundle.job_queue.get(request["jobId"]).status == JobStatus.CANCELLED
    assert delivery._reports(TENANT).latest(promotion["candidate_site_id"]).report_version == 1
    assert len(runtime.calls) == (2 if after_infer else 1)
    replay = delivery.get_execution(request["executionRequestId"], principal=principal)
    assert replay == cancelled
    with pytest.raises(ScoreDeliveryConflict, match="ACTIVE_OR_FAILED"):
        delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    consumed = _physical(db, request["jobId"])["attempt"]
    assert consumed == 1 and consumed < before["max_attempts"]
    retried = delivery.retry_execution(request["executionRequestId"], principal=principal,
        expected_version=cancelled["actualVersion"], expected_job_version=cancelled["jobVersion"],
        reason="Synthetic authorized cancellation retry", idempotency_key=str(uuid4()), correlation_id=str(uuid4()))
    row = _physical(db, request["jobId"])
    assert retried["jobId"] == request["jobId"] and row["attempt"] == consumed
    assert row["max_attempts"] == before["max_attempts"] and row["payload"]["generation"] == before["payload"]["generation"] + 1
    assert row["cancellation_requested_at"] is None
    runtime.infer = original_infer
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    assert delivery.get_execution(request["executionRequestId"], principal=principal)["result"]["report_version"] == 2
    assert _physical(db, request["jobId"])["attempt"] == consumed + 1
    assert _physical(db, promotion["site_score_job_id"]) == original_job


def test_cancelled_request_with_zero_remaining_budget_cannot_retry(successful):
    db, bundle, promotion, runtime, principal, authority, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    with db.connect() as connection:
        connection.execute("UPDATE workflow.jobs SET cancellation_requested_at=now(),attempt=max_attempts WHERE job_id=%s", (request["jobId"],))
    handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
    cancelled = delivery.get_execution(request["executionRequestId"], principal=principal)
    with pytest.raises(ScoreDeliveryConflict, match="VERSION_OR_STATE"):
        delivery.retry_execution(request["executionRequestId"], principal=principal,
            expected_version=cancelled["actualVersion"], expected_job_version=cancelled["jobVersion"], reason="Synthetic no budget",
            idempotency_key=str(uuid4()), correlation_id=str(uuid4()))
    assert len(runtime.calls) == 1 and cancelled["result"] is None


def test_generic_job_api_blocks_new_namespace_and_masks_scoped_receipts(successful, monkeypatch):
    from fastapi.testclient import TestClient

    # Importing this module constructs its default app. Bootstrap only that
    # unrelated in-memory test app before restoring the actual PG live fixture.
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    with monkeypatch.context() as import_environment:
        import_environment.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        import_environment.setenv("ODP_PRODUCT_MODE", "poc")
        from apps.api.oday_api.main import create_app
    from tests.integration.test_operator_intake_workflow_postgresql import _headers
    db, bundle, promotion, runtime, principal, _, delivery = successful
    request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    client = TestClient(create_app(persistence=bundle))
    for prefix in ("/jobs", "/api/v1/jobs"):
        created = client.post(prefix, json={"job_type": "sitescore-execution", "payload": {}})
        assert created.status_code == 400, created.text
        assert client.get(f"{prefix}/{request['jobId']}").status_code == 401
        for headers, expected in (({**_headers(), "x-assigned-area-ids": "foreign-area"}, 403),
                                  ({**_headers(), "x-heat-zone-ids": "foreign-zone"}, 403),
                                  (_headers(tenant=str(uuid4())), 404)):
            assert client.get(f"{prefix}/{request['jobId']}", headers=headers).status_code == expected
        allowed = client.get(f"{prefix}/{request['jobId']}", headers=_headers())
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["executionRequestId"] == request["executionRequestId"]
        assert allowed.json()["status"] == "QUEUED" and allowed.json()["result"] is None
        assert "attempt_token" not in allowed.text and "payload" not in allowed.json()
        denied_retry = client.post(f"{prefix}/{request['jobId']}/retries", headers=_headers())
        assert denied_retry.status_code == 400, denied_retry.text
    with db.connect() as connection:
        assert connection.execute("SELECT count(*) FROM workflow.jobs WHERE job_type='sitescore-execution'").fetchone()[0] == 1
    assert len(runtime.calls) == 1


def _released_market_context_doc(
    site_id: str,
    tenant_id: str,
    *,
    manifest_id: str,
    zoning: str = "commercial",
    with_v3_scores: bool = True,
    metadata_tenant_override: str | None = None,
) -> dict:
    doc_meta = {}
    if metadata_tenant_override is not None:
        doc_meta["tenant_id"] = metadata_tenant_override
    ctx_meta: dict = {}
    if with_v3_scores:
        ctx_meta["sitescore_components"] = {
            "demand_score": 0.85,
            "format_score": 0.9,
            "ramp_score": 0.8,
            "cannibalization_score": 0.1,
            "economics_score": 0.9,
            "policy_score": 1.0,
        }
    return {
        "contract_version": "emgi.site-market-context.v1",
        "document_id": f"smc-doc-{site_id}-{manifest_id}",
        "product_version": "0.4.1",
        "generated_at": "2026-12-21T00:00:00Z",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "tenant_id": tenant_id,
        "metadata": doc_meta,
        "contexts": [
            {
                "context_id": f"ctx-{site_id}-{manifest_id}",
                "period_grain": "MONTHLY",
                "period_key": "2026-12",
                "component_manifest_refs": [
                    {
                        "component_id": f"comp-{site_id}",
                        "component_kind": "CUSTOM",
                        "contract_id": "emgi.site-market-context.v1",
                        "sha256": "a" * 64,
                        "feature_manifest_id": manifest_id,
                    }
                ],
                "identity": {
                    "site_id": site_id,
                    "site_name": f"Candidate {site_id}",
                    "latitude": 25.033964,
                    "longitude": 121.564468,
                    "primary_h3_index": "8928308280fffff",
                    "h3_resolution": 9,
                    "district": "Xinyi",
                    "county": "Taipei City",
                    "metadata": {"zoning": zoning},
                },
                "catchment": {
                    "catchment_id": f"cat-{site_id}",
                    "travel_mode": "pedestrian",
                    "cutoff_seconds": 600,
                    "routing_engine": "valhalla",
                    "graph_version": "v1.0",
                    "status": "available",
                    "h3_cells": ["8928308280fffff"],
                    "h3_resolution": 9,
                    "total_cells_count": 1,
                    "geom": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [121.5, 25.0],
                                [121.6, 25.0],
                                [121.6, 25.1],
                                [121.5, 25.1],
                                [121.5, 25.0],
                            ]
                        ],
                    },
                },
                "demand": {"status": "available", "total_population": 45_000.0, "density_per_sq_km": 18_000.0},
                "poi": {"status": "available", "total_poi_count": 300},
                "competitor": {"status": "available", "active_competitors": 1, "competitor_density_per_sq_km": 0.5},
                "rent": {"status": "available", "median_rent_per_ping": 1_400.0},
                "listing": {"status": "available", "average_area_ping": 28.0, "median_asking_rent_per_ping": 1_400.0},
                "mobility": {"status": "available"},
                "traffic": {"status": "available"},
                "event": {"status": "available", "active_events_count": 0, "events": []},
                "coverage": {
                    "overall_readiness": "ready",
                    "domain_coverage": {"GEOGRAPHY": "complete"},
                    "has_gaps": False,
                    "readiness_reasons": [],
                },
                "source_support": {
                    "source_dataset_ids": ["ds-w13"],
                    "observation_count": 100,
                    "sample_count": 100,
                    "first_observed_at": "2026-01-01T00:00:00Z",
                    "last_observed_at": "2026-12-21T00:00:00Z",
                },
                "metadata": ctx_meta,
            }
        ],
        "source_support": {
            "source_dataset_ids": ["ds-w13"],
            "observation_count": 100,
            "sample_count": 100,
            "first_observed_at": "2026-01-01T00:00:00Z",
            "last_observed_at": "2026-12-21T00:00:00Z",
        },
    }


def _configure_env_decision_stack(tmp_path, monkeypatch):
    import json

    from shared.infrastructure.persistence.factory import (
        MARKET_DATA_DOCUMENTS_PATH_ENV,
        TARGET_FORMAT_REGISTRY_PATH_ENV,
    )
    from tests.site_economics_fixtures import synthetic_g2_format

    docs_dir = tmp_path / "market_data"
    docs_dir.mkdir(exist_ok=True)
    formats_path = tmp_path / "formats.json"
    formats_path.write_text(
        json.dumps(
            [
                synthetic_g2_format().to_dict(),
                replace(synthetic_g2_format(), format_code="FORMAT-B", format_version="2.0.0-engineering").to_dict(),
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(MARKET_DATA_DOCUMENTS_PATH_ENV, str(docs_dir))
    monkeypatch.setenv(TARGET_FORMAT_REGISTRY_PATH_ENV, str(formats_path))
    return docs_dir


def _write_market_context_doc(docs_dir, candidate_site_id: str, doc: dict) -> None:
    import json

    (docs_dir / f"{candidate_site_id}.json").write_text(json.dumps(doc), encoding="utf-8")


def _seed_approved_physical_survey(bundle, *, tenant_id: str, candidate_site_id: str, survey_id: str):
    from modules.market_survey.domain.models import (
        AssignmentStatus,
        EvidenceReviewStatus,
        FieldSurveyEvidence,
        SurveyAssignment,
        SurveyLifecycleKind,
        SurveyLocation,
        SurveyReviewRecord,
        SurveyType,
        TargetEntityKind,
    )

    repo = bundle.survey_assignment_repository_for_tenant(tenant_id)
    now_iso = "2026-12-21T00:00:00+00:00"
    assignment_id = f"asgn-{survey_id}"
    with repo.command():
        repo.save_assignment(
            SurveyAssignment(
                assignment_id=assignment_id,
                tenant_id=tenant_id,
                campaign_id="camp-w13-pg",
                target_entity_id=candidate_site_id,
                target_entity_kind=TargetEntityKind.CANDIDATE_SITE,
                survey_type=SurveyType.PHYSICAL_FEASIBILITY,
                status=AssignmentStatus.SUBMITTED,
                expires_at="2027-12-21T00:00:00+00:00",
                created_at=now_iso,
                created_by="survey-creator-w13",
                assigned_to="surveyor-w13",
                survey_id=survey_id,
                updated_at=now_iso,
            )
        )
        evidence = FieldSurveyEvidence(
            survey_id=survey_id,
            tenant_id=tenant_id,
            blob_id=f"blob-{survey_id}",
            campaign_id="camp-w13-pg",
            target_entity_id=candidate_site_id,
            target_entity_kind=TargetEntityKind.CANDIDATE_SITE,
            survey_type=SurveyType.PHYSICAL_FEASIBILITY,
            lifecycle_kind=SurveyLifecycleKind.INITIAL,
            submitter_id="surveyor-w13",
            surveyed_at=now_iso,
            submitted_at=now_iso,
            location=SurveyLocation(latitude=25.033964, longitude=121.564468, h3_index="8926308280fffff"),
            observation_id=f"obs-{survey_id}",
            attributes={
                "legal_use_restrictions": "NONE",
                "frontage_meters": 5.0,
                "utilities_power_capacity_amp": 100,
                "utilities_water_pressure_psi": 40,
                "utilities_drainage_available": True,
                "flood_risk_level": "LOW",
                "loading_zone_available": True,
                "temporary_stop_allowed": True,
            },
            assignment_id=assignment_id,
            review_status=EvidenceReviewStatus.PENDING_REVIEW,
            created_at=now_iso,
            updated_at=now_iso,
        )
        repo.save_evidence(evidence)
        reviewed = replace(
            evidence,
            review_status=EvidenceReviewStatus.APPROVED,
            review_record=SurveyReviewRecord(
                review_status=EvidenceReviewStatus.APPROVED,
                reviewer_id="independent-reviewer-w13",
                reviewed_at="2026-12-21T01:00:00+00:00",
            ),
            updated_at="2026-12-21T01:00:00+00:00",
        )
        repo.save_evidence_review(reviewed, expected_version=1)


def _signed_w13_headers(bundle, monkeypatch, *, tenant_id: str, account_id: str):
    from datetime import UTC, timedelta
    from uuid import UUID

    from apps.api.oday_api.security import dependencies
    from modules.opsboard.auth import (
        AuthBoundaryConfig,
        AuthenticationBoundary,
        SigningKey,
        encode_compact_jwt,
    )

    key = SigningKey(kid="w13-pg-key", algorithm="HS256", secret=b"w13-isolated-synthetic-signing-key-32b")
    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            local_issuer="urn:odp:identity:local",
            local_audiences=frozenset({"w13-pg-audience"}),
            local_signing_keys={key.kid: key},
            identity_store=bundle.identity_store,
            session_service=bundle.session_service,
        ),
        audit_log=bundle.audit_log,
    )
    monkeypatch.setattr(dependencies, "_default_boundary", boundary)
    session = bundle.session_service.create_session(account_id=UUID(account_id), provider="local_password")
    now = datetime.now(UTC)
    token = encode_compact_jwt(
        {
            "sub": account_id,
            "sid": str(session.session_id),
            "tenant_id": tenant_id,
            "iss": "urn:odp:identity:local",
            "aud": "w13-pg-audience",
            "iat": now.timestamp(),
            "exp": (now + timedelta(minutes=20)).timestamp(),
        },
        key,
    )
    return {
        "Authorization": f"Bearer {token}",
        "If-Actor-Match": account_id,
        "X-Correlation-Id": str(uuid4()),
        "Idempotency-Key": str(uuid4()),
    }


def _completed_audit_for_job(bundle, job_id: str) -> dict:
    bundle.assisted_intake_store.refresh(TENANT)
    matches = [
        event
        for event in bundle.assisted_intake_store.workflow_audits.values()
        if event.get("action") == "sitescore.completed"
        and (event.get("after_value") or {}).get("job_id") == job_id
    ]
    assert len(matches) == 1, f"expected one sitescore.completed audit for {job_id}, got {len(matches)}"
    return matches[0]


def test_decision_stack_initial_restart_readback_rescore_and_lifecycle_separation(
    bridge_database, monkeypatch, tmp_path
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.app.routes.sitescore import create_sitescore_router
    from modules.sitescore.application.intake_score_worker import _JobResultRepository
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore

    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        assert bundle.market_data_facade is not None
        assert bundle.target_format_registry is not None
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]

        # Original initial job runs as enqueued with ZERO SQL rewrites (missing market context & survey).
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        initial_job = _physical(bridge_database, promotion["site_score_job_id"])
        assert initial_job["status"] == "SUCCEEDED"
        initial_prov = initial_job["result"]["decision_provenance"]
        assert initial_prov["market_context_sha256"] is None
        assert initial_prov["approved_survey_ids"] == []
        initial_audit = _completed_audit_for_job(bundle, promotion["site_score_job_id"])
        assert initial_audit["after_value"]["result"]["report_id"] == initial_job["result"]["report_id"]
        assert initial_audit["after_value"]["result"]["report_version"] == 1
        assert initial_audit["after_value"]["result"]["decision_provenance"] == initial_prov
    finally:
        bundle.engine.close()

    # Simulate process restart with a brand-new env-wired PersistenceBundle (NO replace).
    restarted = _bundle(bridge_database, monkeypatch)
    try:
        restarted.assisted_intake_store.refresh(TENANT)
        reports_repo = restarted._scoped_repository("sitescore_repository", TENANT)
        v1 = reports_repo.latest(candidate_id)
        assert v1 is not None and v1.report_version == 1
        assert v1.recommendation.value == "INVESTIGATE"
        assert v1.payback_period is None and v1.payback_p50_months is None
        assert v1.economics_assessment["status"] == "unavailable"
        assert v1.feasibility_assessment["decision"]["recommendation"] == "UNKNOWN_REQUIRES_SURVEY"
        assert v1.sitescore_v3_assessment["assessment"]["decision"] == "INCOMPLETE"
        assert {"market_context", "feasibility", "economics", "sitescore_v3"} <= {
            item["domain"] for item in v1.missing_data_reasons
        }

        # Publish real SiteMarketContextDocument JSON + approve physical survey, then trigger formal HTTP re-score.
        _write_market_context_doc(
            docs_dir,
            candidate_id,
            _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-w13-v1", zoning="commercial"),
        )
        _seed_approved_physical_survey(
            restarted, tenant_id=TENANT, candidate_site_id=candidate_id, survey_id="survey-w13-001"
        )

        authority = SyntheticModelAuthority(restarted, runtime)
        delivery = ScoreExecutionJobRepository(restarted, model_admission=authority)
        original_promotion = deepcopy(restarted.assisted_intake_store.promotions[promotion["promotion_decision_id"]])

        restarted.engine.execute(
            "INSERT INTO identity.account_scopes(account_id,modules) VALUES(?,?) ON CONFLICT (account_id) DO UPDATE SET modules=EXCLUDED.modules",
            (MANAGER, '["sitescore","operator_console"]'),
        )
        with operator_client(restarted, runtime, delivery) as op_client:
            op_headers = _signed_w13_headers(restarted, monkeypatch, tenant_id=TENANT, account_id=MANAGER)
            ctx_resp = op_client.get(
                f"/api/v1/operator/network-scoring/candidates/{candidate_id}/execution-context",
                headers=op_headers,
            )
            assert ctx_resp.status_code == 200, ctx_resp.text
            ctx_json = ctx_resp.json()
            post = op_client.post(
                f"/api/v1/operator/network-scoring/candidates/{candidate_id}/score",
                headers=op_headers,
                json={
                    "expectedActorSubjectId": MANAGER,
                    "expectedTenantId": TENANT,
                    "expectedReportId": ctx_json["reportId"],
                    "expectedReportVersion": ctx_json["reportVersion"],
                    "expectedJobVersion": ctx_json["jobVersion"],
                    "reason": "W13 released market context rescore",
                },
            )
            assert post.status_code == 202, post.text
            req_v2 = post.json()["executionRequest"]
            handle_score_execution(_claim(restarted, req_v2["jobId"]), restarted, model_runtime=runtime, model_admission=authority)
            rescore_v2_job = _physical(bridge_database, req_v2["jobId"])
            assert rescore_v2_job["status"] == "SUCCEEDED"
    finally:
        restarted.engine.close()

    # Second restart: verify v2, GET endpoints, UI scoring projection, and PostgreSQL audit readback match.
    readback = _bundle(bridge_database, monkeypatch)
    try:
        readback.assisted_intake_store.refresh(TENANT)
        reports_repo = readback._scoped_repository("sitescore_repository", TENANT)
        v1_after = reports_repo.get_report(v1.report_id)
        v2 = reports_repo.latest(candidate_id)
        assert v1_after == v1
        assert v2 is not None and v2.report_version == 2
        assert v2.recommendation.value == "GO"
        assert v2.feasibility_assessment["decision"]["recommendation"] == "FEASIBLE"
        assert v2.economics_assessment["status"] == "available"
        assert v2.economics_assessment["decision"]["recommendation"] == "GO"
        assert len(v2.economics_assessment["monthly_schedule"]) == 60
        assert v2.payback_period is None
        assert v2.payback_p50_months == pytest.approx(
            v2.economics_assessment["metrics"]["simple_payback"]["payback_months"]
        )
        assert v2.sitescore_v3_assessment["assessment"]["decision"] == "GO"
        assert v2.sitescore_v3_assessment["assessment"]["readiness"] == "READY"
        assert v2.sitescore_v3_assessment["assessment"]["availability"] == "AVAILABLE"
        assert (
            v2.sitescore_v3_assessment["source_market_context_sha256"]
            == v2.feasibility_assessment["metadata"]["source_market_context_sha256"]
            == v2.economics_assessment["source_market_context_sha256"]
        )
        assert v2.missing_data_reasons == ()
        assert v2.decision_provenance["manifest_id"] == "mf-w13-v1"
        assert v2.decision_provenance["approved_survey_ids"] == ["survey-w13-001"]

        # Verify workflow audit and DurableAuditLog readback bind to the exact committed report.
        v2_audit = _completed_audit_for_job(readback, req_v2["jobId"])
        assert v2_audit["after_value"]["result"]["report_id"] == v2.report_id
        assert v2_audit["after_value"]["result"]["report_version"] == 2
        assert v2_audit["after_value"]["result"]["sitescore_run_id"] == v2.sitescore_run_id
        assert v2_audit["after_value"]["result"]["decision_provenance"] == v2.decision_provenance
        market_audits = [
            ev
            for ev in readback.audit_log.list_events()
            if ev.resource == f"site_market_context_document/{candidate_id}"
            and ev.outcome == "allow"
        ]
        assert len(market_audits) >= 1

        app = FastAPI()
        app.include_router(
            create_sitescore_router(
                repository=readback.sitescore_repository,
                sitescore_repository_for_tenant=lambda tenant: readback._scoped_repository("sitescore_repository", tenant),
                review_service_resolver=readback.network_review_resolver(),
                audit_log=readback.audit_log,
                runtime_mode="production",
                model_runtime=runtime,
            ),
            prefix="/api/v1",
        )
        headers = _signed_w13_headers(readback, monkeypatch, tenant_id=TENANT, account_id=MANAGER)
        with TestClient(app) as api_client:
            listed = api_client.get("/api/v1/sitescore/reports", headers=headers)
            assert listed.status_code == 200, listed.text
            assert listed.json()["items"][0]["feasibility"]["recommendation"] == "FEASIBLE"
            assert listed.json()["items"][0]["decisionProvenance"] == v2.decision_provenance

            hist = api_client.get(f"/api/v1/sitescore/reports/{candidate_id}", headers=headers)
            assert hist.status_code == 200, hist.text
            assert hist.json()["latest"] == v2.to_dict()

        authority = SyntheticModelAuthority(readback, runtime)
        delivery = ScoreExecutionJobRepository(readback, model_admission=authority)

        # Trigger second re-score after context change to residential_only (INFEASIBLE / NO_GO / REJECT).
        _write_market_context_doc(
            docs_dir,
            candidate_id,
            _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-w13-v2", zoning="residential_only"),
        )
        with operator_client(readback, runtime, delivery) as op_client:
            op_headers = _signed_w13_headers(readback, monkeypatch, tenant_id=TENANT, account_id=MANAGER)
            ctx_resp = op_client.get(
                f"/api/v1/operator/network-scoring/candidates/{candidate_id}/execution-context",
                headers=op_headers,
            )
            assert ctx_resp.status_code == 200, ctx_resp.text
            ctx_json = ctx_resp.json()
            post = op_client.post(
                f"/api/v1/operator/network-scoring/candidates/{candidate_id}/score",
                headers=op_headers,
                json={
                    "expectedActorSubjectId": MANAGER,
                    "expectedTenantId": TENANT,
                    "expectedReportId": ctx_json["reportId"],
                    "expectedReportVersion": ctx_json["reportVersion"],
                    "expectedJobVersion": ctx_json["jobVersion"],
                    "reason": "W13 zoning update rescore",
                },
            )
            assert post.status_code == 202, post.text
            req_v3 = post.json()["executionRequest"]
            handle_score_execution(_claim(readback, req_v3["jobId"]), readback, model_runtime=runtime, model_admission=authority)

            scoring_resp = op_client.get("/api/v1/operator/network-scoring", headers=op_headers)
            assert scoring_resp.status_code == 200, scoring_resp.text
            card = scoring_resp.json()["scorecards"][0]
            assert card["reportVersion"] == 3
            assert card["feasibility"]["recommendation"] == "INFEASIBLE"
            assert card["sitescoreV3"]["decision"] == "NO_GO"
            assert card["recommendation"] == "REJECT"
            assert card["economics"]["status"] == "available"
            assert len(card["economics"]["monthlySchedule"]) == 60
            assert card["decisionProvenance"]["manifest_id"] == "mf-w13-v2"
            assert "sitescoreV3" in card and "economics" in card and "missingDataReasons" in card

        # Verify v1/v2 reports, original initial job, and original promotion remain untouched.
        assert reports_repo.get_report(v1.report_id) == v1
        assert reports_repo.get_report(v2.report_id) == v2
        assert _physical(bridge_database, promotion["site_score_job_id"]) == initial_job
        readback.assisted_intake_store.refresh(TENANT)
        assert readback.assisted_intake_store.promotions[promotion["promotion_decision_id"]] == original_promotion

        # Verify job-owned _put_once replay does not create a duplicate report.
        v3 = reports_repo.latest(candidate_id)
        job_repo = _JobResultRepository(
            TenantScopedDocumentStore(readback.assisted_intake_store._store, TENANT),
            req_v3["jobId"],
            candidate_id,
        )
        with readback.engine.transaction():
            replayed = job_repo.save_report(v3)
        assert replayed == v3
        assert len(reports_repo.history(candidate_id)) == 3
    finally:
        readback.engine.close()


def test_decision_stack_initial_drift_authorized_replay_and_rescore_drift_recovery(
    bridge_database, monkeypatch, tmp_path
):
    from modules.listing.application.intake_score_delivery import IntakeScoreJobRepository

    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        job_id = promotion["site_score_job_id"]

        # Context changes AFTER initial job enqueue and BEFORE worker starts.
        _write_market_context_doc(
            docs_dir,
            candidate_id,
            _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-init-v1", zoning="commercial"),
        )
        _seed_approved_physical_survey(
            bundle, tenant_id=TENANT, candidate_site_id=candidate_id, survey_id="survey-init-v1"
        )

        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, job_id), bundle, model_runtime=runtime)
        drifted_job = _physical(bridge_database, job_id)
        assert drifted_job["status"] == "FAILED"
        assert drifted_job["last_error"]["code"] == "SITESCORE_DECISION_CONTEXT_CHANGED"

        # Authorized replay bumps generation and re-pins decision_context_pin (ZERO SQL rewrites).
        initial_delivery = IntakeScoreJobRepository(bundle)
        initial_delivery.retry_score(
            job_id,
            tenant_id=TENANT,
            actor_id=MANAGER,
            expected_version=drifted_job["version"],
            checkpoint="SCORE_QUEUED",
            reason="Authorized replay after market context and survey published",
            override_retry_budget=False,
            risk_acknowledged=True,
            correlation_id=str(uuid4()),
            request_key=str(uuid4()),
        )
        handle_intake_score(_claim(bundle, job_id), bundle, model_runtime=runtime)
        succeeded_init = _physical(bridge_database, job_id)
        assert succeeded_init["status"] == "SUCCEEDED"
        assert succeeded_init["result"]["decision_provenance"]["manifest_id"] == "mf-init-v1"
        assert succeeded_init["result"]["decision_provenance"]["approved_survey_ids"] == ["survey-init-v1"]
    finally:
        bundle.engine.close()

    restarted = _bundle(bridge_database, monkeypatch)
    try:
        restarted.assisted_intake_store.refresh(TENANT)
        v1 = restarted._scoped_repository("sitescore_repository", TENANT).latest(candidate_id)
        assert v1 is not None and v1.report_version == 1
        assert v1.recommendation.value == "GO"
        assert v1.sitescore_v3_assessment["assessment"]["decision"] == "GO"
        assert v1.feasibility_assessment["decision"]["recommendation"] == "FEASIBLE"
        assert v1.economics_assessment["status"] == "available"
        init_audit = _completed_audit_for_job(restarted, job_id)
        assert init_audit["after_value"]["result"]["report_id"] == v1.report_id
        assert init_audit["after_value"]["result"]["decision_provenance"] == v1.decision_provenance

        # Re-score drift recovery: req_1 pins mf-init-v1, context changes to mf-rescore-v2 before claim.
        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))
        authority = SyntheticModelAuthority(restarted, runtime)
        delivery = ScoreExecutionJobRepository(restarted, model_admission=authority)
        req_1 = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        _write_market_context_doc(
            docs_dir,
            candidate_id,
            _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-rescore-v2", zoning="residential_only"),
        )
        handle_score_execution(_claim(restarted, req_1["jobId"]), restarted, model_runtime=runtime, model_admission=authority)
        failed_req_1 = delivery.get_execution(req_1["executionRequestId"], principal=principal)
        assert failed_req_1["status"] == "FAILED"
        assert failed_req_1["lastError"]["code"] == "SITESCORE_DECISION_CONTEXT_CHANGED"

        # The drifted request keeps its old pin and can never be replayed.
        with pytest.raises(ScoreDeliveryDenied, match="SITESCORE_REPLAY_PINNED_INPUT_CHANGED"):
            delivery.retry_execution(
                req_1["executionRequestId"],
                principal=principal,
                expected_version=failed_req_1["actualVersion"],
                expected_job_version=failed_req_1["jobVersion"],
                reason="Attempt stale drifted retry",
                idempotency_key=str(uuid4()),
                correlation_id=str(uuid4()),
            )

        # Fresh request pins mf-rescore-v2 and succeeds without reopening initial job or promotion.
        req_2 = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        handle_score_execution(_claim(restarted, req_2["jobId"]), restarted, model_runtime=runtime, model_admission=authority)
        assert delivery.get_execution(req_2["executionRequestId"], principal=principal)["status"] == "SUCCEEDED"
        v2 = restarted._scoped_repository("sitescore_repository", TENANT).latest(candidate_id)
        assert v2.report_version == 2
        assert v2.decision_provenance["manifest_id"] == "mf-rescore-v2"
        assert v2.recommendation.value == "REJECT"
        assert _physical(bridge_database, job_id) == succeeded_init
    finally:
        restarted.engine.close()


def test_decision_stack_other_failure_then_context_release_recovers_and_rejects_old_request(
    bridge_database, monkeypatch, tmp_path
):
    from shared.jobs.queue import JobFenceRejectedError

    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        initial_job = _physical(bridge_database, promotion["site_score_job_id"])
        bundle.assisted_intake_store.refresh(TENANT)
        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))
        authority = SyntheticModelAuthority(bundle, runtime)
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)

        # The request fails for a reason unrelated to its decision context.
        stale = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        with bridge_database.connect() as connection:
            connection.execute(
                "UPDATE workflow.jobs SET cancellation_requested_at=now() WHERE job_id=%s", (stale["jobId"],)
            )
        handle_score_execution(_claim(bundle, stale["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
        cancelled = delivery.get_execution(stale["executionRequestId"], principal=principal)
        assert cancelled["status"] == "CANCELLED"

        # The existing operator HTTP entry the page reads and submits through.
        from tests.integration.test_operator_intake_workflow_postgresql import _headers
        http = operator_client(bundle, runtime, delivery)
        path = f"/api/v1/operator/network-scoring/candidates/{candidate_id}"

        def headers():
            return {**_headers(), "X-Correlation-Id": str(uuid4()), "Idempotency-Key": str(uuid4())}

        def http_context():
            response = http.get(path + "/execution-context", headers=headers())
            assert response.status_code == 200, response.text
            return response.json()

        # Unchanged sources keep the failed request authoritative: retry it, do not fork it.
        context = http_context()
        assert context["activeExecutionRequest"]["executionRequestId"] == stale["executionRequestId"]
        assert context["supersededExecutionRequest"] is None
        with pytest.raises(ScoreDeliveryConflict, match="ACTIVE_OR_FAILED"):
            delivery.create_execution(command(delivery, promotion, principal), principal=principal)

        # A legitimately released source makes the old pin unusable but not the candidate.
        _write_market_context_doc(
            docs_dir, candidate_id, _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-after-failure")
        )
        _seed_approved_physical_survey(
            bundle, tenant_id=TENANT, candidate_site_id=candidate_id, survey_id="survey-after-failure"
        )

        def retry_stale():
            return delivery.retry_execution(
                stale["executionRequestId"], principal=principal,
                expected_version=cancelled["actualVersion"], expected_job_version=cancelled["jobVersion"],
                reason="Stale pin must stay rejected", idempotency_key=str(uuid4()), correlation_id=str(uuid4()),
            )

        with pytest.raises(ScoreDeliveryDenied, match="SITESCORE_REPLAY_PINNED_INPUT_CHANGED"):
            retry_stale()
        # The page reads which held retry is dead, clears it, and after the user
        # confirms submits a new request through the same score endpoint.
        context = http_context()
        assert context["activeExecutionRequest"] is None
        superseded = context["supersededExecutionRequest"]
        assert superseded["executionRequestId"] == stale["executionRequestId"]
        assert {key: superseded[key] for key in ("status", "actualVersion", "jobVersion", "jobId")} == {
            key: cancelled[key] for key in ("status", "actualVersion", "jobVersion", "jobId")}
        submitted = http.post(path + "/score", headers=headers(), json={"actorRoleId": "platformAdmin",
            "expectedReportId": context["reportId"], "expectedReportVersion": context["reportVersion"],
            "expectedJobVersion": context["jobVersion"], "reason": "Sources re-released; new re-score confirmed"})
        assert submitted.status_code == 202, submitted.text
        fresh = submitted.json()["executionRequest"]
        assert fresh["created"] is True and fresh["executionRequestId"] != stale["executionRequestId"]
        after_submit = http_context()
        assert after_submit["activeExecutionRequest"]["executionRequestId"] == fresh["executionRequestId"]
        assert after_submit["supersededExecutionRequest"] is None
        with pytest.raises(JobFenceRejectedError, match="SITESCORE_EXECUTION_OWNER_REJECTED"):
            retry_stale()
        handle_score_execution(_claim(bundle, fresh["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
        assert delivery.get_execution(fresh["executionRequestId"], principal=principal)["status"] == "SUCCEEDED"
        latest = delivery._reports(TENANT).latest(candidate_id)
        assert latest.report_version == 2
        assert latest.decision_provenance["manifest_id"] == "mf-after-failure"
        assert latest.recommendation.value == "GO"
        assert delivery.get_execution(stale["executionRequestId"], principal=principal) == cancelled
        assert _physical(bridge_database, promotion["site_score_job_id"]) == initial_job
    finally:
        bundle.engine.close()


def test_decision_stack_missing_data_persists_per_field_reasons_after_restart(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        assert _physical(bridge_database, promotion["site_score_job_id"])["status"] == "SUCCEEDED"
    finally:
        bundle.engine.close()

    restarted = _bundle(bridge_database, monkeypatch)
    try:
        report = restarted._scoped_repository("sitescore_repository", TENANT).latest(candidate_id)
        assert report is not None
        assert report.recommendation.value == "INVESTIGATE"
        assert report.payback_period is None and report.payback_p50_months is None
        assert report.has_financial_result is False
        assert report.feasibility_assessment["decision"]["recommendation"] == "UNKNOWN_REQUIRES_SURVEY"
        assert report.economics_assessment["status"] == "unavailable"
        assert report.sitescore_v3_assessment["assessment"]["decision"] == "INCOMPLETE"
        domains = {item["domain"] for item in report.missing_data_reasons}
        assert {"market_context", "feasibility", "economics", "sitescore_v3"} <= domains
    finally:
        restarted.engine.close()


def test_decision_stack_mid_inference_context_drift_rejects_commit_and_preserves_prior_report(
    bridge_database, monkeypatch, tmp_path
):
    from shared.jobs.queue import JobFenceRejectedError

    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        bundle.assisted_intake_store.refresh(TENANT)

        _write_market_context_doc(
            docs_dir,
            candidate_id,
            _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-drift-1", zoning="commercial"),
        )
        _seed_approved_physical_survey(
            bundle, tenant_id=TENANT, candidate_site_id=candidate_id, survey_id="survey-drift-1"
        )

        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))
        authority = SyntheticModelAuthority(bundle, runtime)
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
        req = delivery.create_execution(command(delivery, promotion, principal), principal=principal)

        original_infer = runtime.infer

        def drift_during_infer(**kwargs):
            result = original_infer(**kwargs)
            _write_market_context_doc(
                docs_dir,
                candidate_id,
                _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-drift-2", zoning="residential_only"),
            )
            return result

        runtime.infer = drift_during_infer
        with pytest.raises(JobFenceRejectedError, match="SITESCORE_DECISION_CONTEXT_CHANGED"):
            handle_score_execution(_claim(bundle, req["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
        assert delivery._reports(TENANT).latest(candidate_id).report_version == 1
    finally:
        bundle.engine.close()


class _UnavailableRuntime(RecordingRuntime):
    """Explicit synthetic transient inference outage that schedules a retry."""

    def infer(self, **kwargs):
        self.calls.append(kwargs)
        raise ConnectionError("synthetic inference outage")


def _strip_legacy_pin(bundle, database, job_id: str, *, request_id: str | None = None) -> None:
    """Rewrite a payload into the shape origin/dev queued before decision pinning."""
    with database.connect() as connection:
        connection.execute(
            "UPDATE workflow.jobs SET payload = payload - 'decision_context_pin' WHERE job_id=%s", (job_id,)
        )
    if request_id is not None:
        with bundle.engine.lock:
            documents = ScoreExecutionDocuments(bundle.assisted_intake_store, TENANT)
            request = documents.locked(documents.REQUESTS, request_id)
            request.pop("decision_context_pin")
            documents.store.put(documents.REQUESTS, request_id, request)
    assert "decision_context_pin" not in _physical(database, job_id)["payload"]


def _make_retry_due(bundle, database, job_id: str) -> None:
    with database.connect() as connection:
        connection.execute(
            "UPDATE workflow.jobs SET next_attempt_at = now() - interval '1 minute' WHERE job_id=%s", (job_id,)
        )
    bundle.engine.execute(
        "UPDATE durable_jobs SET available_at=? WHERE job_id=?", ("2026-01-01T00:00:00+00:00", job_id)
    )


def _drift_during_infer(runtime, docs_dir, candidate_id: str, doc: dict) -> None:
    original_infer = runtime.infer

    def drift(**kwargs):
        result = original_infer(**kwargs)
        _write_market_context_doc(docs_dir, candidate_id, doc)
        return result

    runtime.infer = drift


@pytest.mark.parametrize("lifecycle", ["initial", "rescore"])
@pytest.mark.parametrize("legacy_state", ["queued", "retrying"])
def test_decision_stack_legacy_unpinned_payload_pins_first_claim_and_rejects_drift(
    bridge_database, monkeypatch, tmp_path, lifecycle, legacy_state
):
    """Payloads queued or retrying before the upgrade carry no decision context pin."""
    from shared.jobs.queue import JobFenceRejectedError

    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))
        authority = SyntheticModelAuthority(bundle, RecordingRuntime())
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
        request_id = None
        if lifecycle == "initial":
            job_id = promotion["site_score_job_id"]

            def run(runtime):
                handle_intake_score(_claim(bundle, job_id), bundle, model_runtime=runtime)
        else:
            handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=RecordingRuntime())
            bundle.assisted_intake_store.refresh(TENANT)
            request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
            job_id, request_id = request["jobId"], request["executionRequestId"]

            def run(runtime):
                authority.runtime = runtime
                handle_score_execution(_claim(bundle, job_id), bundle, model_runtime=runtime, model_admission=authority)
        reports_before = [r.report_id for r in delivery._reports(TENANT).history(candidate_id)]

        if legacy_state == "retrying":
            run(_UnavailableRuntime())
            assert _physical(bridge_database, job_id)["status"] == "RETRYING"
            _strip_legacy_pin(bundle, bridge_database, job_id, request_id=request_id)
            _make_retry_due(bundle, bridge_database, job_id)
        else:
            _strip_legacy_pin(bundle, bridge_database, job_id, request_id=request_id)

        # The first post-upgrade claim reads mf-legacy-1; a re-release lands during inference.
        _write_market_context_doc(
            docs_dir, candidate_id, _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-legacy-1")
        )
        runtime = RecordingRuntime()
        _drift_during_infer(
            runtime, docs_dir, candidate_id,
            _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-legacy-2", zoning="residential_only"),
        )
        with pytest.raises(JobFenceRejectedError, match="SITESCORE_DECISION_CONTEXT_CHANGED"):
            run(runtime)
        assert len(runtime.calls) == 1, "The re-release must land during actual inference"
        row = _physical(bridge_database, job_id)
        assert row["status"] == "RUNNING" and row["result"] is None
        assert row["payload"]["decision_context_pin"]["manifest_id"] == "mf-legacy-1"
        assert [r.report_id for r in delivery._reports(TENANT).history(candidate_id)] == reports_before
        if request_id is not None:
            bundle.assisted_intake_store.refresh(TENANT)
            stored = delivery._documents(TENANT).store.get(ScoreExecutionDocuments.REQUESTS, request_id)
            assert stored["decision_context_pin"] == row["payload"]["decision_context_pin"]
    finally:
        bundle.engine.close()


def test_decision_stack_envelope_only_rerelease_rejects_commit(bridge_database, monkeypatch, tmp_path):
    """Same document ID, manifest and selected child: only the released envelope changes."""
    from shared.jobs.queue import JobFenceRejectedError

    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        bundle.assisted_intake_store.refresh(TENANT)
        released = _released_market_context_doc(candidate_id, TENANT, manifest_id="mf-envelope")
        _write_market_context_doc(docs_dir, candidate_id, released)
        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))
        authority = SyntheticModelAuthority(bundle, runtime)
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
        request = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        pinned = _physical(bridge_database, request["jobId"])["payload"]["decision_context_pin"]
        assert pinned["market_context_document_sha256"]

        rereleased = deepcopy(released)
        rereleased["generated_at"] = "2026-12-22T00:00:00Z"
        rereleased["source_support"]["observation_count"] = 101
        assert rereleased["contexts"] == released["contexts"]
        _drift_during_infer(runtime, docs_dir, candidate_id, rereleased)
        with pytest.raises(JobFenceRejectedError, match="SITESCORE_DECISION_CONTEXT_CHANGED"):
            handle_score_execution(_claim(bundle, request["jobId"]), bundle, model_runtime=runtime,
                                   model_admission=authority)
        assert delivery._reports(TENANT).latest(candidate_id).report_version == 1
    finally:
        bundle.engine.close()


def test_decision_stack_source_read_failure_retries_same_work_and_never_releases_request(
    bridge_database, monkeypatch, tmp_path
):
    """A failed read or validation is not a confirmed re-release."""
    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    unreadable = docs_dir / "unreadable-release.json"
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        job_id = promotion["site_score_job_id"]
        pinned = _physical(bridge_database, job_id)["payload"]["decision_context_pin"]

        # Initial: the claim cannot read the source, so it retries the same pinned job.
        unreadable.write_text("{", encoding="utf-8")
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, job_id), bundle, model_runtime=runtime)
        retrying = _physical(bridge_database, job_id)
        assert retrying["status"] == "RETRYING", retrying["last_error"]
        assert retrying["last_error"] == {"code": "SITESCORE_DECISION_CONTEXT_UNVERIFIED", "retryable": True}
        assert retrying["payload"]["decision_context_pin"] == pinned
        assert runtime.calls == []
        unreadable.unlink()
        _make_retry_due(bundle, bridge_database, job_id)
        handle_intake_score(_claim(bundle, job_id), bundle, model_runtime=runtime)
        initial = _physical(bridge_database, job_id)
        assert initial["status"] == "SUCCEEDED"
        assert initial["payload"]["decision_context_pin"] == pinned

        # Re-score: a failed request stays authoritative while the source is unreadable.
        bundle.assisted_intake_store.refresh(TENANT)
        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))
        authority = SyntheticModelAuthority(bundle, runtime)
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
        stale = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        with bridge_database.connect() as connection:
            connection.execute(
                "UPDATE workflow.jobs SET cancellation_requested_at=now() WHERE job_id=%s", (stale["jobId"],)
            )
        handle_score_execution(_claim(bundle, stale["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
        cancelled = delivery.get_execution(stale["executionRequestId"], principal=principal)
        assert cancelled["status"] == "CANCELLED"
        unreadable.write_text("{", encoding="utf-8")
        context = delivery.execution_context(candidate_id, principal=principal)
        assert context["activeExecutionRequest"]["executionRequestId"] == stale["executionRequestId"]
        assert context["supersededExecutionRequest"] is None
        with pytest.raises(ScoreDeliveryConflict, match="ACTIVE_OR_FAILED"):
            delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        retried = delivery.retry_execution(
            stale["executionRequestId"], principal=principal,
            expected_version=cancelled["actualVersion"], expected_job_version=cancelled["jobVersion"],
            reason="Source read failed; retry the same pinned request", idempotency_key=str(uuid4()),
            correlation_id=str(uuid4()),
        )
        assert retried["executionRequestId"] == stale["executionRequestId"]
        assert retried["status"] == "QUEUED"
        assert _physical(bridge_database, job_id) == initial
    finally:
        bundle.engine.close()


def test_decision_stack_cross_tenant_market_context_denied_fail_closed(
    bridge_database, monkeypatch, tmp_path
):
    """Every entry that reads a conflicting source fails closed and keeps its DENY audit."""
    from modules.listing.application.intake_score_delivery import IntakeScoreJobRepository
    from modules.sitescore.application.reporting import resolve_decision_context

    docs_dir = _configure_env_decision_stack(tmp_path, monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _promotion_client(bundle)
        _, _, promotion = _approved_score(bridge_database, bundle, client)
        candidate_id = promotion["candidate_site_id"]
        job_id = promotion["site_score_job_id"]
        foreign_tenant = str(uuid4())
        conflicting = _released_market_context_doc(
            candidate_id, foreign_tenant, manifest_id="mf-conflict", metadata_tenant_override=TENANT,
        )
        principal = Principal(MANAGER, frozenset({Role.EXPANSION_USER}), Scope(tenant_id=TENANT))

        def denies():
            return len([
                ev for ev in bundle.audit_log.list_events()
                if ev.resource == f"site_market_context_document/{candidate_id}" and ev.outcome == "deny"
            ])

        def jobs():
            with bridge_database.connect() as connection:
                return connection.execute(
                    "SELECT job_id, status, version FROM workflow.jobs WHERE aggregate_id=%s ORDER BY job_id",
                    (candidate_id,),
                ).fetchall()

        def conflict(active: bool) -> None:
            path = docs_dir / f"{candidate_id}.json"
            if active:
                _write_market_context_doc(docs_dir, candidate_id, conflicting)
            elif path.exists():
                path.unlink()

        # Worker claim: the job settles FAILED and its DENY audit commits.
        conflict(True)
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, job_id), bundle, model_runtime=runtime)
        failed = _physical(bridge_database, job_id)
        assert failed["last_error"]["code"] == "SITESCORE_MARKET_CONTEXT_AUTHORIZATION_DENIED"
        assert denies() == 1

        # Initial authorized replay (HTTP retry owner).
        initial = IntakeScoreJobRepository(bundle)

        def replay():
            return initial.retry_score(
                job_id, tenant_id=TENANT, actor_id=MANAGER, expected_version=failed["version"],
                checkpoint="SCORE_QUEUED", reason="Replay after the source is corrected",
                override_retry_budget=False, risk_acknowledged=True,
                correlation_id=str(uuid4()), request_key=str(uuid4()),
            )

        bundle.assisted_intake_store.refresh(TENANT)
        promotion_before = deepcopy(bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]])
        with pytest.raises(ScoreDeliveryDenied, match="SITESCORE_MARKET_CONTEXT_AUTHORIZATION_DENIED"):
            replay()
        assert denies() == 2
        assert _physical(bridge_database, job_id) == failed
        bundle.assisted_intake_store.refresh(TENANT)
        assert bundle.assisted_intake_store.promotions[promotion["promotion_decision_id"]] == promotion_before
        conflict(False)
        replay()
        handle_intake_score(_claim(bundle, job_id), bundle, model_runtime=runtime)
        assert _physical(bridge_database, job_id)["status"] == "SUCCEEDED"
        bundle.assisted_intake_store.refresh(TENANT)

        # A purely foreign-tenant document is filtered, never exposed or denied.
        _write_market_context_doc(
            docs_dir, candidate_id, _released_market_context_doc(candidate_id, foreign_tenant, manifest_id="mf-foreign"),
        )
        filtered = resolve_decision_context(
            bundle, tenant_id=TENANT, candidate_site_id=candidate_id, target_format_code="ODAY_G2", principal=principal,
        )
        assert filtered.market_context is None and filtered.market_context_status == "missing"
        assert denies() == 2
        conflict(False)

        # Re-score create (HTTP create owner) writes nothing but the DENY audit.
        authority = SyntheticModelAuthority(bundle, runtime)
        delivery = ScoreExecutionJobRepository(bundle, model_admission=authority)
        before_jobs = jobs()
        conflict(True)
        with pytest.raises(ScoreDeliveryDenied, match="SITESCORE_MARKET_CONTEXT_AUTHORIZATION_DENIED"):
            delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        assert denies() == 3
        assert jobs() == before_jobs
        assert delivery.execution_context(candidate_id, principal=principal)["activeExecutionRequest"] is None
        assert denies() == 3

        # Re-score retry (HTTP retry owner) of a cancelled request.
        conflict(False)
        stale = delivery.create_execution(command(delivery, promotion, principal), principal=principal)
        with bridge_database.connect() as connection:
            connection.execute(
                "UPDATE workflow.jobs SET cancellation_requested_at=now() WHERE job_id=%s", (stale["jobId"],)
            )
        handle_score_execution(_claim(bundle, stale["jobId"]), bundle, model_runtime=runtime, model_admission=authority)
        cancelled = delivery.get_execution(stale["executionRequestId"], principal=principal)
        assert cancelled["status"] == "CANCELLED"
        conflict(True)
        with pytest.raises(ScoreDeliveryDenied, match="SITESCORE_MARKET_CONTEXT_AUTHORIZATION_DENIED"):
            delivery.retry_execution(
                stale["executionRequestId"], principal=principal,
                expected_version=cancelled["actualVersion"], expected_job_version=cancelled["jobVersion"],
                reason="Retry against a conflicting source", idempotency_key=str(uuid4()),
                correlation_id=str(uuid4()),
            )
        assert denies() == 4
        assert delivery.get_execution(stale["executionRequestId"], principal=principal) == cancelled
    finally:
        bundle.engine.close()
