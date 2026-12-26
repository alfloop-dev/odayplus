"""Native HTTP commands using explicitly synthetic actors, policy and evidence."""

import json
from dataclasses import replace
from types import MethodType, SimpleNamespace
from uuid import uuid4

import pytest

from modules.listing.application.identity_delivery import (
    IDENTITY_POLICY_ENV,
    IDENTITY_SIGNING_KEY_ENV,
)
from shared.auth import Principal, Role, Scope
from shared.jobs.queue import JobStatus
from tests.integration.test_assisted_listing_identity import canonical_graph as canonical_graph
from tests.integration.test_canonical_identity_admission_postgresql import _claim
from tests.integration.test_canonical_identity_cases_postgresql import (
    _http_command,
    _manual_context_command,
    _parent,
)
from tests.integration.test_canonical_identity_proposals_postgresql import _merge, _state

pytestmark = pytest.mark.requires_live_env


@pytest.mark.parametrize("service", [False, True])
def test_existing_match_event_publisher_persists_human_v1_and_service_v2_without_fake_actors(canonical_graph, service):
    """Publisher/storage contract only; synthetic rows grant no execution authority."""
    from shared.domain.events import CONSUMER_MODE, validate_event

    graph, ids, _, _ = canonical_graph
    with graph.transaction(ids["tenant"]):
        decision_id = ids["decision"]
        if service:
            decision_id = str(uuid4())
            graph.engine.execute("INSERT INTO identity.match_decisions (match_decision_id,tenant_id,match_case_id,"
                "decision_type,status,proposer_subject_id,proposer_service_principal,reason,before_graph,after_graph) "
                "VALUES (?,?,?,'DUPLICATE','APPROVED',NULL,'native-intake-identity',"
                "'SYNTHETIC_PUBLISHER_ONLY_NOT_AUTHORITY','{}'::jsonb,'{}'::jsonb)",
                (decision_id, ids["tenant"], ids["case"]))
        decision = graph._one("SELECT * FROM identity.match_decisions WHERE tenant_id=? AND match_decision_id=?",
            (ids["tenant"], decision_id))
        case, intake = graph._case(ids["tenant"], ids["case"])
        at = graph.engine.query_one("SELECT clock_timestamp() AS now")["now"]
        graph._match_event(ids["tenant"], decision, status=decision["status"], case_version=case["version"],
            correlation_id=intake["correlation_id"], at=at)
        stored = graph._one("SELECT payload FROM workflow.outbox_events WHERE tenant_id=? AND event_type='match.decided' "
            "AND payload->'payload'->>'match_decision_id'=?", (ids["tenant"], decision_id))["payload"]
        assert stored["event_version"] == (2 if service else 1)
        assert stored["schema_ref"] == ("#/payloads/MatchDecidedV2" if service else "#/payloads/MatchDecidedV1")
        # Original proposer belongs in payload; execution ownership is
        # recorded by the existing execution audit, not inferred here.
        assert stored["actor_ref"] is None
        assert stored["payload"]["proposer_subject_id"] == (None if service else decision["proposer_subject_id"])
        if service:
            assert stored["payload"]["proposer_service_principal"] == "native-intake-identity"
            assert stored["payload"]["reviewer_subject_id"] is None
        else:
            assert "proposer_service_principal" not in stored["payload"]
        assert validate_event(stored) == validate_event(stored, mode=CONSUMER_MODE) == []


@pytest.fixture
def identity_api(canonical_graph, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.app.routes import canonical_identity_decisions, canonical_match_cases
    from apps.api.app.routes.listings import create_assisted_intake_router
    from shared.audit import InMemoryAuditLog
    from shared.infrastructure.persistence import PostgresDocumentStore
    from shared.infrastructure.persistence.assisted_listing_intake import DurableAssistedIntakeStore
    from shared.infrastructure.persistence.factory import PersistenceBundle

    graph, ids, _, _ = canonical_graph
    monkeypatch.setenv(IDENTITY_SIGNING_KEY_ENV, "Explicit synthetic native HTTP signing material only")
    monkeypatch.setenv(IDENTITY_POLICY_ENV, json.dumps({"policy_id": "synthetic-native-http-identity",
        "version": 23, "max_attempts": 3, "deadline_seconds": 120, "backoff_seconds": [1, 2]}))
    store = DurableAssistedIntakeStore(PostgresDocumentStore(graph.engine))
    store.configure_canonical_audit(graph.audit_sink)
    bundle = SimpleNamespace(engine=graph.engine, job_queue=graph.queue, assisted_intake_store=store)
    for name in ("canonical_identity_graph", "canonical_match_cases", "canonical_identity_decisions"):
        setattr(bundle, name, MethodType(getattr(PersistenceBundle, name), bundle))
    # This is a synthetic authentication result, not a persona header grant.
    caller = {"principal": Principal(ids["actor"], frozenset({Role.SITE_REVIEWER}), Scope(tenant_id=ids["tenant"]))}
    for module in (canonical_identity_decisions, canonical_match_cases):
        monkeypatch.setattr(module, "principal_from_headers", lambda _: caller["principal"])
    app = FastAPI()
    app.state.persistence_bundle, app.state.audit_log = bundle, InMemoryAuditLog()
    app.include_router(create_assisted_intake_router(store), prefix="/api/v1")
    with TestClient(app) as client:
        yield client, caller, store


def _headers(version, key):
    return {"If-Match": f'W/"{version}"', "Idempotency-Key": key}


def _proposal(case, api, *, plan=None):
    client, _, _ = api
    intake = _parent(case)
    created = client.post(f"/api/v1/intakes/{intake}/match-case", json=_http_command(case),
        headers=_headers(17, "synthetic-native-http-case-001"))
    assert created.status_code == 201, created.text
    if plan is None:
        observed = client.get(f'/api/v1/match-cases/{created.json()["match_case_id"]}/identity-context',
            params={"include_listing_input": "false"})
        assert observed.status_code == 200, observed.text
        view = observed.json()
        assert view.get("listing_input") is None and view["match_case_version"] == created.json()["version"]
        _, ids, _, _ = case
        plan = {"source_property_ids": [ids["source"]], "target_property_id": ids["target"],
            "expected_property_versions": {row["property_id"]: row["version"] for row in view["properties"]},
            "expected_listing_versions": {row["listing_id"]: row["version"] for row in view["listings"]},
            "expected_edge_versions": {row["edge_id"]: row["edge_version"] for row in view["source_identity_edges"]
                if row["property_id"] == ids["source"]}, "candidate_reassignment_plan": []}
    body = {"decision_type": "MERGE", "plan": plan, "risk_acknowledged": True,
            "reason": "Explicit synthetic proposal; review native source and target identity"}
    path = f'/api/v1/match-cases/{created.json()["match_case_id"]}/identity-decisions'
    audit_count = len(client.app.state.audit_log.list_events())
    response = client.post(path, json=body, headers=_headers(2, "synthetic-native-http-proposal-001"))
    assert response.status_code == 201, response.text
    # Isolate N's access events: the earlier J case-entry audit must not hide a
    # Listing id that this command incorrectly replaces with its property id.
    resources = {event.resource for event in client.app.state.audit_log.list_events()[audit_count:]}
    assert {"listing/" + key for key in body["plan"]["expected_listing_versions"]} <= resources
    return response.json(), intake, path, body


def _review_request(case, api, proposal):
    _, ids, _, _ = case
    client, caller, _ = api
    caller["principal"] = replace(caller["principal"], subject_id=ids["reviewer"])
    path = f'/api/v1/canonical-identity-decisions/{proposal["decision_id"]}/actions/review'
    body = {"decision": "APPROVE", "expected_case_version": proposal["match_case_version"],
            "reason": "Independent synthetic reviewer checked the recorded native plan", "risk_acknowledged": True}
    return client, path, body, _headers(proposal["version"], "synthetic-native-http-review-001")


def test_native_http_case_proposal_independent_review_and_real_worker_share_durable_receipts(canonical_graph, identity_api):
    from shared.infrastructure.persistence import PostgresDocumentStore
    from shared.infrastructure.persistence.assisted_listing_intake import DurableAssistedIntakeStore
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    graph, ids, _, db = canonical_graph
    client, caller, _ = identity_api
    proposer = caller["principal"]
    proposal, intake, path, body = _proposal(canonical_graph, identity_api)
    assert proposal["status"] == "PENDING_REVIEW" and proposal["job_id"] is None
    assert proposal["version"] == 2 and proposal["match_case_version"] == 3
    before = _state(canonical_graph)
    replay = client.post(path, json=body, headers=_headers(2, "synthetic-native-http-proposal-001"))
    assert replay.json() == proposal and replay.headers["idempotency-replayed"] == "true"
    assert _state(canonical_graph) == before
    assert client.post(path, json={**body, "reason": "A different proposal intent under the same recorded key"},
        headers=_headers(2, "synthetic-native-http-proposal-001")).status_code == 409
    assert client.post(path, json=body, headers=_headers(3, "synthetic-native-http-proposal-001")).status_code == 409
    assert _state(canonical_graph) == before
    client, review_path, review_body, headers = _review_request(canonical_graph, identity_api, proposal)
    selected = client.get(review_path.removesuffix("/actions/review"))
    assert selected.status_code == 200 and selected.headers["etag"] == 'W/"2"'
    assert selected.json()["plan"]["expected_property_versions"] == body["plan"]["expected_property_versions"]
    assert "before_graph" not in selected.json() and "attempt_token" not in selected.text
    assert client.post(review_path, json={**review_body, "risk_acknowledged": 1}, headers=headers).status_code == 422
    approved = client.post(review_path, json=review_body, headers=headers)
    assert approved.status_code == 200, approved.text
    receipt = approved.json()
    assert receipt["status"] == "APPROVED" and receipt["job_status"] == "QUEUED"
    assert receipt["job_id"] and receipt["review_audit_event_id"] != receipt["audit_event_id"]
    assert graph.resolve_listing(ids["tenant"], ids["listing"])["effective_property_id"] == ids["source"]
    before = _state(canonical_graph)
    replay = client.post(review_path, json=review_body, headers=headers)
    assert replay.json() == receipt and replay.headers["idempotency-replayed"] == "true"
    assert client.post(review_path, json={**review_body, "decision": "REJECT"}, headers=headers).status_code == 409
    assert _state(canonical_graph) == before
    reopened_engine = PostgresEngine(db.url(), bootstrap=False, validate_schema=False)
    try:
        reopened = DurableAssistedIntakeStore(PostgresDocumentStore(reopened_engine))
        reopened.refresh(ids["tenant"])
        assert receipt in [row[1] for row in reopened.replays.values()]
    finally:
        reopened_engine.close()
    delivery, registry, bundle = _claim(canonical_graph, receipt["job_id"])
    registry.handle(delivery, bundle)
    assert graph.queue.get(receipt["job_id"]).status == JobStatus.SUCCEEDED
    selected = client.get(review_path.removesuffix("/actions/review"))
    assert selected.status_code == 200, selected.text
    assert selected.json()["status"] == "EXECUTED" and selected.json()["job_status"] == "SUCCEEDED"
    assert graph.resolve_listing(ids["tenant"], ids["listing"])["effective_property_id"] == ids["target"]
    # Preserve historical acceptance after the real worker advances the graph.
    before = _state(canonical_graph)
    for receipt_path, key, original, actor, original_status in [
        (review_path + "/receipt", headers["Idempotency-Key"], receipt, ids["reviewer"], 200),
        (path + "/receipt", "synthetic-native-http-proposal-001", proposal, ids["actor"], 201),
    ]:
        caller["principal"] = replace(proposer, subject_id=actor)
        observed = client.get(receipt_path, headers={"Idempotency-Key": key})
        assert observed.status_code == 200, observed.text
        assert observed.json()["original_http_status"] == original_status
        assert observed.json()["receipt"] == original
    case_receipt = client.get(f"/api/v1/intakes/{intake}/match-case/receipt",
        headers={"Idempotency-Key": "synthetic-native-http-case-001"})
    assert case_receipt.status_code == 200, case_receipt.text
    assert case_receipt.json()["receipt"]["status"] == "PENDING_REVIEW"
    assert case_receipt.json()["receipt"]["version"] == 2
    assert _state(canonical_graph) == before


def test_native_split_http_preserves_explicit_partitions_through_independent_review_and_worker(canonical_graph, identity_api):
    graph, ids, _, db = canonical_graph
    client, _, _ = identity_api
    listing, edge = str(uuid4()), str(uuid4())
    with db.connect() as conn:
        conn.execute("INSERT INTO expansion.listings (listing_id,tenant_id,property_id,source_id,source_listing_id,"
            "lifecycle_state,version) VALUES (%s,%s,%s,'synthetic-feed','http-split-19','ACTIVE',19)",
            (listing, ids["tenant"], ids["source"]))
        conn.execute("INSERT INTO identity.source_identity_edges (edge_id,tenant_id,source_id,source_entity_id,"
            "listing_id,property_id,match_strategy,confidence,effective_from,edge_version) "
            "VALUES (%s,%s,'synthetic-feed','http-split-19',%s,%s,'HUMAN',0.75,clock_timestamp()-interval '1 hour',9)",
            (edge, ids["tenant"], listing, ids["source"]))
    intake = _parent(canonical_graph)
    evidence = _http_command(canonical_graph)
    evidence["candidates"].append({"property_id": ids["split_target"], "property_version": 3,
        "listing_id": None, "listing_version": None, "confidence": "0.5",
        "evidence": {"observation": "Explicit synthetic second split target"}})
    created = client.post(f"/api/v1/intakes/{intake}/match-case", json=evidence,
        headers=_headers(17, "synthetic-native-http-split-case"))
    assert created.status_code == 201, created.text
    observed = client.get(f'/api/v1/match-cases/{created.json()["match_case_id"]}/identity-context',
        params={"include_listing_input": "false"})
    assert observed.status_code == 200 and observed.json().get("listing_input") is None, observed.text
    view = observed.json()
    plan = {"source_property_id": ids["source"], "partitions": [
        {"target_property_id": ids["target"], "source_identity_edge_ids": [ids["edge"]]},
        {"target_property_id": ids["split_target"], "source_identity_edge_ids": [edge]},
    ], "expected_property_versions": {row["property_id"]: row["version"] for row in view["properties"]},
        "expected_listing_versions": {row["listing_id"]: row["version"] for row in view["listings"]},
        "expected_edge_versions": {row["edge_id"]: row["edge_version"] for row in view["source_identity_edges"]
            if row["property_id"] == ids["source"]}, "candidate_reassignment_plan": []}
    proposed = client.post(f'/api/v1/match-cases/{created.json()["match_case_id"]}/identity-decisions',
        json={"decision_type": "SPLIT", "plan": plan, "risk_acknowledged": True,
              "reason": "Explicit synthetic split with two separately observed physical properties"},
        headers=_headers(2, "synthetic-native-http-split-proposal"))
    assert proposed.status_code == 201, proposed.text
    client, path, body, headers = _review_request(canonical_graph, identity_api, proposed.json())
    selected = client.get(path.removesuffix("/actions/review"))
    assert selected.status_code == 200 and selected.json()["plan"]["partitions"] == plan["partitions"]
    approved = client.post(path, json=body, headers=headers)
    assert approved.status_code == 200, approved.text
    delivery, registry, bundle = _claim(canonical_graph, approved.json()["job_id"])
    registry.handle(delivery, bundle)
    assert graph.queue.get(delivery.job_id).status == JobStatus.SUCCEEDED
    assert graph.resolve_listing(ids["tenant"], ids["listing"])["effective_property_id"] == ids["target"]
    assert graph.resolve_listing(ids["tenant"], listing)["effective_property_id"] == ids["split_target"]


def test_native_http_rejection_preserves_graph_and_creates_no_placeholder_job(canonical_graph, identity_api, monkeypatch):
    graph, ids, _, db = canonical_graph
    proposal, _, _, _ = _proposal(canonical_graph, identity_api)
    client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
    with db.connect() as conn:
        conn.execute("UPDATE identity.properties SET version=version+1 WHERE property_id=%s", (ids["source"],))
    rejection = {**body, "decision": "REJECT", "risk_acknowledged": False}
    caller = identity_api[1]
    reviewer = caller["principal"]
    caller["principal"] = replace(reviewer, roles=frozenset({Role.EXPANSION_USER}))
    before = _state(canonical_graph)
    assert client.post(path, json=rejection, headers=headers).status_code == 403
    assert _state(canonical_graph) == before
    caller["principal"] = reviewer
    # Rejection needs no execution reservation or signing configuration.
    monkeypatch.delenv(IDENTITY_POLICY_ENV)
    monkeypatch.delenv(IDENTITY_SIGNING_KEY_ENV)
    result = client.post(path, json=rejection, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "REJECTED" and result.json()["job_id"] is None
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM workflow.jobs WHERE job_type='identity-execution' AND aggregate_id=%s",
            (proposal["decision_id"],)).fetchone()[0] == 0
    assert graph.resolve_listing(ids["tenant"], ids["listing"])["effective_property_id"] == ids["source"]


@pytest.mark.parametrize("change", ["property", "listing", "intake", "case", "decision", "hold"])
def test_review_http_rechecks_native_versions_and_hold_without_partial_admission(canonical_graph, identity_api, change):
    _, ids, _, db = canonical_graph
    proposal, intake, _, _ = _proposal(canonical_graph, identity_api)
    client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
    with db.connect() as conn:
        if change == "property":
            conn.execute("UPDATE identity.properties SET version=version+1 WHERE property_id=%s", (ids["source"],))
        elif change == "listing":
            conn.execute("UPDATE expansion.listings SET version=version+1 WHERE listing_id=%s", (ids["listing"],))
        elif change in {"intake", "hold"}:
            update = "version=version+1" if change == "intake" else "legal_hold=true"
            conn.execute("UPDATE intake.intakes SET " + update + " WHERE intake_id=%s", (intake,))
        elif change == "case":
            conn.execute("UPDATE identity.match_cases SET version=version+1 WHERE match_case_id=%s", (proposal["match_case_id"],))
        else:
            conn.execute("UPDATE identity.match_decisions SET version=version+1 WHERE match_decision_id=%s", (proposal["decision_id"],))
    before = _state(canonical_graph)
    result = client.post(path, json=body, headers=headers)
    assert result.status_code == 409, result.text
    assert _state(canonical_graph) == before


@pytest.mark.parametrize("revocation", ["role", "tenant", "parent_scope", "graph_scope", "self", "anonymous"])
def test_review_http_replay_reauthorizes_actual_actor_parent_and_graph(canonical_graph, identity_api, revocation):
    from shared.infrastructure.persistence.audit_log import DurableAuditLog

    _, ids, _, db = canonical_graph
    proposal, intake, _, _ = _proposal(canonical_graph, identity_api)
    client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
    assert client.post(path, json=body, headers=headers).status_code == 200
    caller = identity_api[1]
    principal = caller["principal"]
    if revocation == "role":
        caller["principal"] = replace(principal, roles=frozenset({Role.OPERATIONS_MANAGER}))
    elif revocation == "tenant":
        caller["principal"] = replace(principal, scope=Scope(tenant_id=str(uuid4())))
    elif revocation == "self":
        caller["principal"] = replace(principal, subject_id=ids["actor"])
    elif revocation == "anonymous":
        caller["principal"] = replace(principal, authenticated=False)
    else:
        region = str(uuid4())
        caller["principal"] = replace(principal, scope=Scope(tenant_id=ids["tenant"], region_ids=frozenset({region})))
        if revocation == "graph_scope":
            with db.connect() as conn:
                conn.execute("UPDATE intake.intakes SET region_id=%s WHERE intake_id=%s", (region, intake))
    # Use the real SQL-backed security log, not just an in-process spy. Denial
    # persistence must survive the business transaction that it rolls back.
    audit = DurableAuditLog(canonical_graph[0].engine)
    client.app.state.audit_log = audit
    before = _state(canonical_graph)
    response = client.post(path, json=body, headers=headers)
    assert response.status_code in {401, 403, 404}, response.text
    if response.status_code in {401, 403}:
        denied = [event for event in audit.list_events() if event.outcome == "deny"]
        assert len(denied) == 1 and denied[0].actor == (
            "anonymous" if revocation == "anonymous" else caller["principal"].subject_id)
        assert body["reason"] not in json.dumps(denied[0].to_dict())
    if revocation != "self":
        readback = client.get(path.removesuffix("/actions/review"))
        assert readback.status_code in {401, 403, 404}
        if readback.status_code in {401, 403}:
            assert audit.list_events()[-1].action == "view"
    if revocation == "anonymous":
        proposed_path = f'/api/v1/match-cases/{proposal["match_case_id"]}/identity-decisions'
        proposed_body = {"decision_type": "MERGE", "plan": _merge(canonical_graph), "risk_acknowledged": True,
                         "reason": "Explicit synthetic unauthenticated proposal must be refused"}
        denied = client.post(proposed_path, json=proposed_body,
            headers=_headers(2, "synthetic-native-http-unauthenticated-proposal"))
        assert denied.status_code == 401
        event = audit.list_events()[-1]
        # The case of the path was never read, and an unverified caller's claims are not recorded.
        assert (event.action, event.actor, event.resource) == ("update", "anonymous", "listing_collection")
        assert ids["tenant"] not in json.dumps(event.to_dict()) and proposal["match_case_id"] not in json.dumps(event.to_dict())
    assert _state(canonical_graph) == before


@pytest.mark.parametrize("phase", ["proposal", "review"])
def test_native_http_receipt_write_failure_rolls_back_every_native_and_transport_write(canonical_graph, identity_api, monkeypatch, phase):
    from shared.infrastructure.persistence.assisted_listing_intake import (
        AssistedIntakePersistenceConflict,
    )

    client, _, store = identity_api
    if phase == "review":
        proposal, _, _, _ = _proposal(canonical_graph, identity_api)
        client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
    else:
        intake = _parent(canonical_graph)
        created = client.post(f"/api/v1/intakes/{intake}/match-case", json=_http_command(canonical_graph),
            headers=_headers(17, "synthetic-native-http-case-rollback"))
        assert created.status_code == 201, created.text
        path = f'/api/v1/match-cases/{created.json()["match_case_id"]}/identity-decisions'
        body = {"decision_type": "MERGE", "plan": _merge(canonical_graph), "risk_acknowledged": True,
                "reason": "Explicit synthetic proposal intended to roll back on receipt failure"}
        headers = _headers(2, "synthetic-native-http-proposal-rollback")
    before = _state(canonical_graph)
    store.refresh(canonical_graph[1]["tenant"])
    receipts_before = dict(store.replays)
    flush = store.flush

    def fail_after_flush():
        flush()
        raise AssistedIntakePersistenceConflict("Explicit synthetic native HTTP receipt failure")

    monkeypatch.setattr(store, "flush", fail_after_flush)
    response = client.post(path, json=body, headers=headers)
    assert response.status_code == 409, response.text
    assert _state(canonical_graph) == before
    store.refresh(canonical_graph[1]["tenant"])
    assert store.replays == receipts_before


@pytest.mark.parametrize("missing", [IDENTITY_POLICY_ENV, IDENTITY_SIGNING_KEY_ENV])
def test_review_http_missing_admission_configuration_rolls_back_approval(canonical_graph, identity_api, monkeypatch, missing):
    proposal, _, _, _ = _proposal(canonical_graph, identity_api)
    client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
    monkeypatch.delenv(missing)
    before = _state(canonical_graph)
    response = client.post(path, json=body, headers=headers)
    assert response.status_code == 503, response.text
    assert _state(canonical_graph) == before


@pytest.mark.parametrize("change", ["actor", "plan", "version", "risk", "numeric_risk", "duplicate_version_identity"])
def test_proposal_http_does_not_accept_caller_selected_actor_or_implicit_native_versions(canonical_graph, identity_api, change):
    client, _, _ = identity_api
    intake = _parent(canonical_graph)
    created = client.post(f"/api/v1/intakes/{intake}/match-case", json=_http_command(canonical_graph),
        headers=_headers(17, "synthetic-native-http-case-invalid"))
    assert created.status_code == 201, created.text
    body = {"decision_type": "MERGE", "plan": _merge(canonical_graph), "risk_acknowledged": True,
            "reason": "Explicit synthetic identity proposal with invalid caller input"}
    if change == "actor":
        body["reviewer_id"] = str(uuid4())
    elif change == "plan":
        del body["plan"]["expected_listing_versions"]
    elif change == "version":
        body["plan"]["expected_property_versions"][canonical_graph[1]["source"]] = True
    elif change == "numeric_risk":
        body["risk_acknowledged"] = 1
    elif change == "duplicate_version_identity":
        source = canonical_graph[1]["source"]
        body["plan"]["expected_property_versions"]["{" + source + "}"] = 999
    else:
        body["risk_acknowledged"] = False
    before = _state(canonical_graph)
    path = f'/api/v1/match-cases/{created.json()["match_case_id"]}/identity-decisions'
    response = client.post(path, json=body, headers=_headers(2, "synthetic-native-http-invalid-001"))
    assert response.status_code == 422, response.text
    assert _state(canonical_graph) == before


@pytest.mark.parametrize("outcome", ["allow", "deny"])
def test_native_http_security_audit_failure_keeps_allow_closed_and_denial_enforced(canonical_graph, identity_api, monkeypatch, outcome):
    proposal, _, _, _ = _proposal(canonical_graph, identity_api)
    client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
    if outcome == "deny":
        caller = identity_api[1]
        caller["principal"] = replace(caller["principal"], roles=frozenset({Role.OPERATIONS_MANAGER}))
    audit = client.app.state.audit_log
    record = audit.record

    def unavailable(event):
        if event.outcome == outcome:
            raise RuntimeError("Explicit synthetic security audit failure")
        return record(event)

    monkeypatch.setattr(audit, "record", unavailable)
    before = _state(canonical_graph)
    response = client.post(path, json=body, headers=headers)
    assert response.status_code == (503 if outcome == "allow" else 403), response.text
    assert _state(canonical_graph) == before


@pytest.mark.parametrize("operation", ["case", "proposal", "review"])
def test_exact_receipt_read_keeps_original_http_result_and_creates_no_native_work(canonical_graph, identity_api, operation):
    client, caller, _ = identity_api
    if operation == "case":
        intake = _parent(canonical_graph)
        key = "synthetic-exact-http-case-receipt-001"
        path = f"/api/v1/intakes/{intake}/match-case"
        created = client.post(path, json=_http_command(canonical_graph), headers=_headers(17, key))
        assert created.status_code == 201, created.text
        original, status, receipt_path = created.json(), 201, path + "/receipt"
    else:
        proposal, _, path, _ = _proposal(canonical_graph, identity_api)
        if operation == "proposal":
            original, status, key, receipt_path = proposal, 201, "synthetic-native-http-proposal-001", path + "/receipt"
        else:
            client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
            created = client.post(path, json=body, headers=headers)
            assert created.status_code == 200, created.text
            original, status, key, receipt_path = created.json(), 200, headers["Idempotency-Key"], path + "/receipt"
    before = _state(canonical_graph)
    tenant = caller["principal"].tenant_id
    actor = caller["principal"].subject_id
    for expected, denied_status in [(str(uuid4()), 409), ("malformed-tenant", 422)]:
        denied = client.get(receipt_path, headers={"Idempotency-Key": key, "If-Tenant-Match": expected})
        assert denied.status_code == denied_status and "receipt" not in denied.json(), denied.text
        assert _state(canonical_graph) == before
    for expected, denied_status in [(str(uuid4()), 409), ("malformed-actor", 422)]:
        denied = client.get(receipt_path, headers={"Idempotency-Key": key, "If-Actor-Match": expected})
        assert denied.status_code == denied_status and "receipt" not in denied.json(), denied.text
        assert _state(canonical_graph) == before
    for header, value in [("If-Actor-Match", actor), ("If-Tenant-Match", tenant)]:
        duplicate = client.get(receipt_path, headers=[("Idempotency-Key", key), (header, value), (header, value)])
        assert duplicate.status_code == 422 and _state(canonical_graph) == before
    response = client.get(receipt_path, headers={"Idempotency-Key": key, "If-Tenant-Match": tenant, "If-Actor-Match": actor})
    assert response.status_code == 200, response.text
    assert response.json()["observation"] == "RECEIPT_COMMITTED"
    assert response.json()["original_http_status"] == status and response.json()["receipt"] == original
    assert response.headers["cache-control"] == "no-store"
    assert "plan" not in response.json() and "body" not in response.json()
    assert _state(canonical_graph) == before
    caller["principal"] = replace(caller["principal"], subject_id=str(uuid4()))
    absent = client.get(receipt_path, headers={"Idempotency-Key": key})
    assert absent.status_code == 200, absent.text
    assert absent.json()["observation"] == "NOT_OBSERVED" and "receipt" not in absent.json()
    assert _state(canonical_graph) == before


def test_exact_original_case_receipt_reauthorizes_new_targets_after_real_append(canonical_graph, identity_api):
    _, ids, _, db = canonical_graph
    client, caller, _ = identity_api
    intake = _parent(canonical_graph)
    path = f"/api/v1/intakes/{intake}/match-case"
    key = "synthetic-case-before-appended-target-001"
    created = client.post(path, json=_http_command(canonical_graph), headers=_headers(17, key))
    assert created.status_code == 201, created.text
    receipt = created.json()
    allowed, denied_region = str(uuid4()), str(uuid4())
    with db.connect() as connection:
        connection.execute("UPDATE intake.intakes SET region_id=%s WHERE intake_id=%s", (allowed, intake))
        connection.execute("UPDATE identity.properties SET region_id=%s WHERE tenant_id=%s", (allowed, ids["tenant"]))
        connection.execute("UPDATE identity.properties SET region_id=%s WHERE property_id=%s", (denied_region, ids["split_target"]))
        # Native Listing authorization resolves its effective Property region.
    principal = caller["principal"]
    caller["principal"] = replace(principal, scope=replace(principal.scope, region_ids=frozenset({allowed})))
    before = _state(canonical_graph)
    observed = client.get(path + "/receipt", headers={"Idempotency-Key": key})
    assert observed.status_code == 200 and observed.json()["receipt"] == receipt, observed.text
    assert _state(canonical_graph) == before
    caller["principal"] = principal
    appended = client.post(path, json=_manual_context_command(canonical_graph, receipt),
        headers=_headers(receipt["intake_version"], "synthetic-case-later-target-append-001"))
    assert appended.status_code == 201, appended.text
    assert appended.json()["version"] == receipt["version"] + 1
    before = _state(canonical_graph)
    observed = client.get(path + "/receipt", headers={"Idempotency-Key": key})
    assert observed.status_code == 200 and observed.json()["receipt"] == receipt, observed.text
    caller["principal"] = replace(principal, scope=replace(principal.scope, region_ids=frozenset({allowed})))
    denied = client.get(path + "/receipt", headers={"Idempotency-Key": key})
    assert denied.status_code == 403, denied.text
    assert _state(canonical_graph) == before


@pytest.mark.parametrize("operation", ["proposal", "review"])
@pytest.mark.parametrize("revocation", ["role", "parent_scope", "graph_scope", "anonymous"])
def test_exact_receipt_read_rechecks_each_actual_parent_and_plan_target(canonical_graph, identity_api, operation, revocation):
    _, ids, _, db = canonical_graph
    proposal, intake, path, _ = _proposal(canonical_graph, identity_api)
    client, caller, _ = identity_api
    key = "synthetic-native-http-proposal-001"
    if operation == "review":
        client, path, body, headers = _review_request(canonical_graph, identity_api, proposal)
        assert client.post(path, json=body, headers=headers).status_code == 200
        key = headers["Idempotency-Key"]
    principal = caller["principal"]
    if revocation == "role":
        caller["principal"] = replace(principal, roles=frozenset({Role.PLATFORM_ADMIN}))
    elif revocation == "anonymous":
        caller["principal"] = replace(principal, authenticated=False)
    else:
        region = str(uuid4())
        caller["principal"] = replace(principal, scope=Scope(tenant_id=ids["tenant"], region_ids=frozenset({region})))
        if revocation == "graph_scope":
            with db.connect() as connection:
                connection.execute("UPDATE intake.intakes SET region_id=%s WHERE intake_id=%s", (region, intake))
    before = _state(canonical_graph)
    response = client.get(path + "/receipt", headers={"Idempotency-Key": key})
    assert response.status_code == (401 if revocation == "anonymous" else 403), response.text
    assert "receipt" not in response.json() and "NOT_OBSERVED" not in response.text
    assert _state(canonical_graph) == before


# --- What each native access record names ---
#
# These flows write to the real SQL audit log on the business engine, as the
# production composition does, and read it back through a separate connection.

@pytest.fixture
def recorded_access(canonical_graph, identity_api):
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from tests.integration.test_assisted_listing_identity import independent_canonical_graph
    from tests.integration.test_network_listing_mutation_atomicity import ObservesDenials

    graph, _, _, database = canonical_graph
    client = identity_api[0]
    audit = client.app.state.audit_log = ObservesDenials(graph.engine)
    with independent_canonical_graph(graph, database) as reopened:
        reader = DurableAuditLog(reopened.engine)
        seen = 0

        def since_last():
            """The access records written since the previous call: outcome, action and target."""
            nonlocal seen
            events = [event for event in reader.list_events() if event.event_type == "security.authorization"]
            fresh, seen = events[seen:], len(events)
            return [(event.outcome, event.action, event.resource) for event in fresh]

        yield SimpleNamespace(since_last=since_last, open_transactions=audit.open_transactions,
                              verify=reader.verify_chain, reader=reader)


def _allowed(action, *resources):
    return {("allow", action, resource) for resource in resources}


def test_planning_proposal_review_and_readback_record_each_actual_target(canonical_graph, identity_api, recorded_access):
    from tests.integration.test_assisted_listing_identity import _add_candidate

    graph, ids, _, _ = canonical_graph
    client, _, _ = identity_api
    candidate = _add_candidate(canonical_graph)
    plan = {**_merge(canonical_graph), "candidate_reassignment_plan": [{"candidate_site_id": candidate,
        "expected_version": 41, "disposition": "REASSIGN", "target_property_id": ids["target"]}]}
    proposal, intake, path, _ = _proposal(canonical_graph, identity_api, plan=plan)
    intake, source, target = f"intake/{intake}", f"property/{ids['source']}", f"property/{ids['target']}"
    listing, candidate = f"listing/{ids['listing']}", f"candidate_site/{candidate}"
    everything = _allowed("view", source, target, listing, candidate)
    commands = recorded_access.since_last()
    assert set(commands) == _allowed("update", intake) | everything, commands

    planning = client.get(path.replace("/identity-decisions", "/identity-context"))
    assert planning.status_code == 200, planning.text
    records = recorded_access.since_last()
    assert set(records) == _allowed("view", intake) | everything and len(records) == 5, records

    client, review_path, review_body, headers = _review_request(canonical_graph, identity_api, proposal)
    approved = client.post(review_path, json=review_body, headers=headers)
    assert approved.status_code == 200, approved.text
    records = recorded_access.since_last()
    assert set(records) == _allowed("update", intake) | everything, records

    delivery, registry, bundle = _claim(canonical_graph, approved.json()["job_id"])
    registry.handle(delivery, bundle)
    assert graph.queue.get(approved.json()["job_id"]).status == JobStatus.SUCCEEDED
    recorded_access.since_last()
    decision_path = review_path.removesuffix("/actions/review")
    for readback in (decision_path, review_path + "/receipt"):
        response = client.get(readback, headers={"Idempotency-Key": headers["Idempotency-Key"]})
        assert response.status_code == 200, response.text
        records = recorded_access.since_last()
        # The worker's terminal state is read back under the same names as before it ran.
        assert set(records) == _allowed("view", intake) | everything, records
    assert client.get(decision_path).json()["status"] == "EXECUTED"
    assert not recorded_access.open_transactions and recorded_access.verify().ok


CASE_ENTRIES = {
    "options": ("GET", "/match-case/property-options"),
    "case": ("GET", "/match-case"),
    "receipt": ("GET", "/match-case/receipt"),
    "create": ("POST", "/match-case"),
    "planning": ("GET", None),
    "propose": ("POST", None),
}


@pytest.mark.parametrize("refused", ["role", "intake", "listing", "property"])
@pytest.mark.parametrize("name", list(CASE_ENTRIES))
def test_refused_case_and_identity_entry_keeps_one_denial_of_the_actual_target(
    canonical_graph, identity_api, recorded_access, name, refused,
):
    _, ids, _, db = canonical_graph
    client, caller, _ = identity_api
    intake = _parent(canonical_graph)
    body = _http_command(canonical_graph)
    key = "synthetic-refused-case-0001"
    created = client.post(f"/api/v1/intakes/{intake}/match-case", json=body, headers=_headers(17, key))
    assert created.status_code == 201, created.text
    case_id = created.json()["match_case_id"]
    expected, reason = f"intake/{intake}", "SCOPE_DENIED"
    if refused == "role":
        caller["principal"] = replace(caller["principal"], roles=frozenset({Role.PLATFORM_ADMIN}))
        reason = "ROLE_DENIED"
    else:
        region = str(uuid4())
        with db.connect() as connection:
            if refused != "intake":
                connection.execute("UPDATE intake.intakes SET region_id=%s WHERE intake_id=%s", (region, intake))
                # Only the refused Property stays outside; a Listing follows its own Property.
                connection.execute("UPDATE identity.properties SET region_id=%s WHERE tenant_id=%s AND property_id<>%s",
                    (region, ids["tenant"], ids["source" if refused == "listing" else "target"]))
        caller["principal"] = replace(caller["principal"],
            scope=Scope(tenant_id=ids["tenant"], region_ids=frozenset({region})))
    recorded_access.since_last()
    before = _state(canonical_graph)
    method, suffix = CASE_ENTRIES[name]
    if suffix is None:
        path = f"/api/v1/match-cases/{case_id}/identity-" + ("context" if name == "planning" else "decisions")
    else:
        path = f"/api/v1/intakes/{intake}{suffix}"
    sent = {} if method == "GET" else {"json": body if name == "create" else {"decision_type": "MERGE",
        "plan": _merge(canonical_graph), "risk_acknowledged": True, "reason": "Synthetic refused identity proposal"}}
    response = client.request(method, path, headers=_headers(17 if name == "create" else 2, key), **sent)
    records = recorded_access.since_last()
    assert _state(canonical_graph) == before
    if name == "options" and refused in {"listing", "property"}:
        # The options are projected in SQL, so a Property outside the scope is never offered.
        assert response.status_code == 200 and expected not in {row[2] for row in records if row[0] == "deny"}
        assert {row[2] for row in records} == {f"intake/{intake}"} | {
            f"property/{row['property_id']}" for row in response.json()["items"]}
        return
    assert response.status_code == 403 and response.json()["detail"] == reason, response.text
    (denied,) = [row for row in records if row[0] == "deny"]
    if refused in {"role", "intake"}:
        assert denied == ("deny", "update" if method == "POST" else "view", expected)
    elif refused == "property":
        assert denied == ("deny", "view", f"property/{ids['target']}")
    else:
        # The Listing and the Property it resolves to leave the scope together; either is refused first.
        assert denied in {("deny", "view", f"listing/{ids['listing']}"), ("deny", "view", f"property/{ids['source']}")}
        if suffix is not None:
            assert denied[2].startswith("listing/")
    # The attempt that preceded the refusal rolled back with it; only the denial remains.
    assert records == [denied]
    assert recorded_access.open_transactions == [False] and recorded_access.verify().ok


def test_refused_candidate_keeps_one_denial_of_the_candidate(canonical_graph, identity_api, recorded_access, monkeypatch):
    """A Candidate shares its Property's region, so its own refusal needs an axis withheld here."""
    from apps.api.app.routes import canonical_identity_decisions
    from tests.integration.test_assisted_listing_identity import _add_candidate

    _, ids, _, db = canonical_graph
    client, caller, _ = identity_api
    candidate, intake, region = _add_candidate(canonical_graph), _parent(canonical_graph), str(uuid4())
    created = client.post(f"/api/v1/intakes/{intake}/match-case", json=_http_command(canonical_graph),
        headers=_headers(17, "synthetic-refused-candidate-01"))
    assert created.status_code == 201, created.text
    with db.connect() as connection:
        connection.execute("UPDATE intake.intakes SET region_id=%s WHERE intake_id=%s", (region, intake))
        connection.execute("UPDATE identity.properties SET region_id=%s WHERE tenant_id=%s", (region, ids["tenant"]))
    caller["principal"] = replace(caller["principal"],
        scope=Scope(tenant_id=ids["tenant"], region_ids=frozenset({region})))
    project = canonical_identity_decisions.native_intake_authorization_resource

    def without_candidate_region(row, **kwargs):
        resource = project(row, **kwargs)
        return {**resource, "region_id": None} if "candidate_site_id" in row else resource

    monkeypatch.setattr(canonical_identity_decisions, "native_intake_authorization_resource", without_candidate_region)
    recorded_access.since_last()
    before = _state(canonical_graph)
    response = client.get(f"/api/v1/match-cases/{created.json()['match_case_id']}/identity-context")
    assert (response.status_code, response.json()["detail"]) == (403, "SCOPE_DENIED")
    assert recorded_access.since_last() == [("deny", "view", f"candidate_site/{candidate}")]
    assert recorded_access.open_transactions == [False] and _state(canonical_graph) == before


@pytest.mark.parametrize("method,url,source", [
    ("URL", "https://synthetic.example.invalid/listing/1", "synthetic-feed"),
    ("MANUAL", None, "synthetic-feed"),
    ("MANUAL", None, None),
    ("APPROVED_FEED", None, "synthetic-feed"),
], ids=["url", "manual", "no-url", "source"])
def test_every_kind_of_intake_keeps_one_case_and_one_identity_writer(
    canonical_graph, identity_api, recorded_access, method, url, source,
):
    graph, ids, _, db = canonical_graph
    client, caller, _ = identity_api
    intake = _parent(canonical_graph)
    with db.connect() as connection:
        connection.execute("UPDATE intake.intakes SET intake_method=%s,original_url=%s,source_id=%s WHERE intake_id=%s",
            (method, url, source, intake))
    path, body = f"/api/v1/intakes/{intake}/match-case", _http_command(canonical_graph)
    created = client.post(path, json=body, headers=_headers(17, "synthetic-one-owner-000001"))
    assert created.status_code == 201, created.text
    case_id = created.json()["match_case_id"]
    assert {row for row in recorded_access.since_last() if row[1] == "update"} == _allowed("update", f"intake/{intake}")
    before = _state(canonical_graph)
    # Another command on the same Intake opens no second case, whichever version it names.
    for version, key in ((17, "synthetic-one-owner-000002"), (18, "synthetic-one-owner-000003")):
        assert client.post(path, json=body, headers=_headers(version, key)).status_code == 409
    assert _state(canonical_graph) == before
    selected = client.get(path)
    assert selected.status_code == 200, selected.text
    assert (selected.json()["match_case_id"], selected.json()["intake_id"]) == (case_id, intake)
    proposal_path = f"/api/v1/match-cases/{case_id}/identity-decisions"
    proposed = {"decision_type": "MERGE", "plan": _merge(canonical_graph), "risk_acknowledged": True,
                "reason": "Synthetic proposal from this kind of Intake"}
    proposals = []
    for version, key in ((2, "synthetic-one-owner-000004"), (3, "synthetic-one-owner-000005")):
        response = client.post(proposal_path, json=proposed, headers=_headers(version, key))
        assert response.status_code == 201, response.text
        proposals.append(response.json())
    # A later proposal supersedes the earlier one, so only one can reach the graph writer.
    caller["principal"] = replace(caller["principal"], subject_id=ids["reviewer"])

    def approve(proposal, case_version, key):
        return client.post(f"/api/v1/canonical-identity-decisions/{proposal['decision_id']}/actions/review",
            json={"decision": "APPROVE", "expected_case_version": case_version, "risk_acknowledged": True,
                  "reason": "Independent synthetic review of one proposal"}, headers=_headers(2, key))

    before = _state(canonical_graph)
    for version, key in ((3, "synthetic-one-owner-000006"), (4, "synthetic-one-owner-000007")):
        superseded = approve(proposals[0], version, key)
        assert superseded.status_code == 409, superseded.text
    assert _state(canonical_graph) == before
    approved = approve(proposals[1], 4, "synthetic-one-owner-000008")
    assert approved.status_code == 200, approved.text
    delivery, registry, bundle = _claim(canonical_graph, approved.json()["job_id"])
    registry.handle(delivery, bundle)
    with graph.transaction(ids["tenant"]):
        cases = graph.engine.query("SELECT match_case_id FROM identity.match_cases WHERE tenant_id=? AND intake_id=?",
            (ids["tenant"], intake))
        executed = graph.engine.query("SELECT match_decision_id FROM identity.match_decisions WHERE tenant_id=? "
            "AND match_case_id=? AND status='EXECUTED'", (ids["tenant"], case_id))
    assert [row["match_case_id"] for row in cases] == [case_id]
    assert [row["match_decision_id"] for row in executed] == [proposals[1]["decision_id"]]
    recorded_access.since_last()
    readback = client.get(f"/api/v1/canonical-identity-decisions/{proposals[1]['decision_id']}")
    assert readback.status_code == 200, readback.text
    assert (readback.json()["match_case_id"], readback.json()["status"]) == (case_id, "EXECUTED")
    assert set(recorded_access.since_last()) == _allowed("view", f"intake/{intake}", f"property/{ids['source']}",
        f"property/{ids['target']}", f"listing/{ids['listing']}")


ENTRY_METHODS = {**{name: method for name, (method, _) in CASE_ENTRIES.items()},
    "proposal-receipt": "GET", "decision": "GET", "review-receipt": "GET", "job": "GET", "review": "POST", "cancel-job": "POST"}


@pytest.fixture
def every_entry(canonical_graph, identity_api, recorded_access):
    """All twelve case and identity entries over one approved proposal and its queued job."""
    proposal, intake, path, body = _proposal(canonical_graph, identity_api)
    proposer = identity_api[1]["principal"]
    client, review_path, review_body, headers = _review_request(canonical_graph, identity_api, proposal)
    approved = client.post(review_path, json=review_body, headers=headers)
    assert approved.status_code == 200, approved.text
    reviewer = identity_api[1]["principal"]
    decision, case_path = review_path.removesuffix("/actions/review"), f"/api/v1/intakes/{intake}/match-case"
    entries = {
        "options": (case_path + "/property-options", None, 17, "synthetic-every-entry-00001"),
        "case": (case_path, None, 17, "synthetic-every-entry-00001"),
        "receipt": (case_path + "/receipt", None, 17, "synthetic-native-http-case-001"),
        "create": (case_path, _http_command(canonical_graph), 17, "synthetic-native-http-case-001"),
        "planning": (path.replace("/identity-decisions", "/identity-context"), None, 2, "synthetic-every-entry-00001"),
        "propose": (path, body, 2, "synthetic-native-http-proposal-001"),
        "proposal-receipt": (path + "/receipt", None, 2, "synthetic-native-http-proposal-001"),
        "decision": (decision, None, 2, "synthetic-every-entry-00001"),
        "review": (review_path, review_body, proposal["version"], headers["Idempotency-Key"]),
        "review-receipt": (review_path + "/receipt", None, 2, headers["Idempotency-Key"]),
        "job": (decision + "/job", None, 2, "synthetic-every-entry-00001"),
        "cancel-job": (decision + "/actions/cancel-job", {"reason": "Stop this synthetic identity job"},
                       1, "synthetic-every-entry-00001"),
    }

    def send(name):
        path, sent, version, key = entries[name]
        return client.request(ENTRY_METHODS[name], path, headers=_headers(version, key), **({} if sent is None else {"json": sent}))

    recorded_access.since_last()
    yield SimpleNamespace(send=send, client=client, caller=identity_api[1], intake=intake, case_id=proposal["match_case_id"],
        decision_id=proposal["decision_id"], as_owner_of=lambda name: proposer if name in {
            "receipt", "create", "propose", "proposal-receipt"} else reviewer)


@pytest.mark.parametrize("name", [name for name in ENTRY_METHODS if name != "planning"])
def test_every_case_and_identity_entry_records_its_allowed_attempt_and_replay(canonical_graph, every_entry, recorded_access, name):
    """The original commands are replayed here; only the job cancellation is a new command.

    Planning ends with the review. Its records are checked with the proposal above.
    """
    case = every_entry
    case.caller["principal"] = case.as_owner_of(name)
    before = _state(canonical_graph)
    response = case.send(name)
    assert response.status_code in {200, 201}, response.text
    records = recorded_access.since_last()
    assert {row[0] for row in records} == {"allow"}
    action = "update" if ENTRY_METHODS[name] == "POST" else "view"
    # The proposal receipt checks the Intake of its case, and again through the decision that it names.
    assert records.count(("allow", action, f"intake/{case.intake}")) == (2 if name == "proposal-receipt" else 1), records
    if name == "cancel-job":
        accepted, before = response.json(), _state(canonical_graph)
        response = case.send(name)
        assert response.json() == accepted and response.headers["Idempotency-Replayed"] == "true"
        assert recorded_access.since_last() == records
    assert _state(canonical_graph) == before


@pytest.mark.parametrize("name", list(ENTRY_METHODS))
def test_no_case_or_identity_entry_reveals_or_records_an_unverified_target(canonical_graph, every_entry, recorded_access, name):
    _, ids, _, db = canonical_graph
    case, principal, before = every_entry, every_entry.caller["principal"], _state(canonical_graph)
    case.caller["principal"] = replace(principal, authenticated=False)
    assert case.send(name).status_code == 401
    action = "update" if ENTRY_METHODS[name] == "POST" else "view"
    assert recorded_access.since_last() == [("deny", action, "listing_collection")]

    case.caller["principal"] = replace(principal, scope=Scope(tenant_id="synthetic-not-a-uuid"))
    assert case.send(name).status_code == 403
    assert recorded_access.since_last() == [("deny", action, "listing_collection")]

    case.caller["principal"] = replace(principal, scope=Scope(tenant_id=str(uuid4())))
    foreign = case.send(name)
    assert foreign.status_code == 404 and not any(
        value in foreign.text for value in (case.intake, case.case_id, case.decision_id, ids["tenant"])), foreign.text
    # Whether the row exists elsewhere is not established, so nothing is recorded about it.
    assert recorded_access.since_last() == [] and _state(canonical_graph) == before


@pytest.mark.parametrize("name,store", [
    *[(name, "rejecting") for name in ENTRY_METHODS],
    # The identity router also refuses to start without an audit log.
    *[(name, "missing") for name in ENTRY_METHODS if name not in {"options", "case", "receipt", "create"}],
])
def test_no_case_or_identity_entry_answers_when_its_access_cannot_be_recorded(
    canonical_graph, every_entry, recorded_access, name, store,
):
    from tests.integration.test_canonical_intakes_postgresql import RejectsAccessRecords

    case = every_entry
    case.caller["principal"], before = case.as_owner_of(name), _state(canonical_graph)
    case.client.app.state.audit_log = RejectsAccessRecords(canonical_graph[0].engine) if store == "rejecting" else None
    response = case.send(name)
    assert response.status_code == 503 and response.json()["detail"] in {
        "CANONICAL_AUDIT_UNAVAILABLE", "CANONICAL_IDENTITY_AUTH_AUDIT_UNAVAILABLE"}, response.text
    assert recorded_access.since_last() == [] and _state(canonical_graph) == before


@pytest.mark.parametrize("row", ["case", "intake"])
@pytest.mark.parametrize("name", ["case", "receipt", "create", "planning", "propose", "review", "cancel-job"])
def test_an_entry_waiting_for_its_case_or_intake_does_not_hold_the_audit_chain(canonical_graph, every_entry, name, row):
    from tests.integration.test_canonical_intakes_postgresql import chain_is_free_while_waiting_for

    case = every_entry
    case.caller["principal"] = case.as_owner_of(name)
    table, key, value = (("identity.match_cases", "match_case_id", case.case_id) if row == "case"
                         else ("intake.intakes", "intake_id", case.intake))
    free, response = chain_is_free_while_waiting_for(canonical_graph[3], table, key, value, lambda: case.send(name))
    # Planning ends with the review, which is only established after the same locks and check.
    assert free and response.status_code == (409 if name == "planning" else 201 if name in {"create", "propose"} else 200), response.text


def test_unlocked_receipt_answers_while_its_first_command_is_still_open(canonical_graph, identity_api, recorded_access):
    """A caller asks for the receipt because the outcome is unknown, so it must not wait for that command."""
    intake = _parent(canonical_graph)
    with canonical_graph[3].connect(autocommit=False) as open_command:
        open_command.execute("SELECT 1 FROM intake.intakes WHERE intake_id=%s FOR UPDATE", (intake,))
        response = identity_api[0].get(f"/api/v1/intakes/{intake}/match-case/receipt",
            headers={"Idempotency-Key": "synthetic-receipt-not-yet-known"})
        assert response.status_code == 200 and response.json()["observation"] == "NOT_OBSERVED", response.text
        open_command.rollback()
    assert recorded_access.since_last() == [("allow", "view", f"intake/{intake}")]


@pytest.mark.parametrize("name", list(ENTRY_METHODS))
def test_a_case_or_identity_entry_that_loses_the_audit_chain_race_is_a_conflict(
    canonical_graph, every_entry, recorded_access, name,
):
    from tests.integration.test_canonical_intakes_postgresql import LosesTheChainRace

    case = every_entry
    case.caller["principal"], before = case.as_owner_of(name), _state(canonical_graph)
    case.client.app.state.audit_log = LosesTheChainRace(canonical_graph[0].engine, recorded_access.reader)
    response = case.send(name)
    assert (response.status_code, response.json()["detail"]) == (409, "CANONICAL_MATCH_CASE_CONCURRENT_CHANGE")
    assert recorded_access.since_last() == [] and _state(canonical_graph) == before
