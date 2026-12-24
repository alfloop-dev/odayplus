"""The legacy Operator writer stops where ``assisted_intake_v1_write`` is active.

Every flag row, identity and Intake here is synthetic and lives in a throwaway
database. The administrative command still refuses to enable this flag, so the
rows below are stored through the registry's own encoder and CAS write; nothing
here activates, approves or qualifies a real cutover.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from functools import partial
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api.app.routes.operator import create_operator_router
from modules.opsboard.application import network_listings
from modules.opsboard.application.network_listings import (
    NetworkListingConflict,
    NetworkListingService,
)
from shared.auth import Role
from shared.auth.feature_flags import FeatureFlag, FlagScope, FlagScopeBinding
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.feature_flags import (
    COLLECTION,
    DOCUMENT,
    DurableFeatureFlagRegistry,
    UnavailableFeatureFlagRegistry,
)
from shared.infrastructure.persistence.job_queue import DurableJobQueue
from shared.jobs.queue import JobDeliveryState, JobStatus, NonRetryableJobError
from tests.intake_registry_fixture import APPROVER, TENANT
from tests.integration import test_network_listing_mutation_atomicity as atomicity
from tests.integration import test_operator_intake_workflow_postgresql as workflow
from tests.integration.test_intake_registry_calendar_postgresql import _bundle
from tests.integration.test_network_listing_mutation_atomicity import (
    listing_engine as listing_engine,
)
from tests.integration.test_operator_intake_workflow_postgresql import (
    BASE,
    _claim_intake_job,
    _headers,
    _seed_historical_submission,
    _synthetic_approved_policy,
)
from tests.integration.test_operator_intake_workflow_postgresql import (
    bridge_database as bridge_database,
)

KEY = "assisted_intake_v1_write"
SOURCE = "synthetic.retained-source"  # Recorded on every seeded Intake row.
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
RETIRED = "LEGACY_INTAKE_WRITE_RETIRED"
UNAVAILABLE = "INTAKE_WRITE_POLICY_UNAVAILABLE"
live = pytest.mark.requires_live_env


def _store_flag(registry, *, tenant=TENANT, source=SOURCE, enabled=True, expires_on=None):
    flags, version = registry.read_versioned()
    flags[KEY] = FeatureFlag(
        key=KEY, owner="synthetic-owner", enabled=enabled, high_risk=True,
        scope=FlagScope.TENANT_SOURCE, bindings=(FlagScopeBinding(tenant, source),),
        approved_by=frozenset({"synthetic-a", "synthetic-b"}), expires_on=expires_on,
    )
    assert registry.store.compare_and_put(
        COLLECTION, DOCUMENT, registry._encode(flags), expected_version=version) is not None


INACTIVE = {
    "absent": None,
    "disabled": {"enabled": False},
    "expired": {"expires_on": date.today() - timedelta(days=1)},
    "other-tenant": {"tenant": OTHER_TENANT},
    "other-source": {"source": "synthetic.other-source"},
}


def _client(monkeypatch, bundle, **flags):
    """The production router composition, with the flag owner main.py passes."""
    flags = flags or {"feature_flags": bundle.feature_flag_registry}
    with monkeypatch.context() as patch:
        patch.setattr(workflow, "create_operator_router",
                      partial(create_operator_router, job_queue=bundle.job_queue, **flags))
        return workflow._client(bundle)


def _rows(engine):
    """Every business row a legacy command can touch.

    The route's authorization access log is a separate record of the attempt and
    is deliberately not part of this business comparison.
    """
    documents = [dict(row) for row in engine.query("SELECT * FROM durable_documents ORDER BY collection, doc_id")
                 if row["collection"] != COLLECTION]
    if getattr(engine, "dialect", None) != "postgresql":
        return documents
    return {
        "documents": documents,
        **{table: [dict(row) for row in engine.query(f"SELECT * FROM {table} ORDER BY 1")]
           for table in ("durable_jobs", "outbox_events", "audit.audit_events")
           if engine.query_one("SELECT to_regclass(?) AS name", (table,))["name"]},
    }


def _as_reviewer(database):
    with database.connect() as conn:
        for role in (Role.SITE_REVIEWER, Role.EXPANSION_USER):
            conn.execute("INSERT INTO identity.account_roles(account_id,role,granted_by) VALUES (%s,%s,%s)",
                         (APPROVER, role.value, "isolated-synthetic-test"))


def _ready_intake(bundle):
    """Retained Operator work already matched to a recorded legacy Listing."""
    record = _seed_historical_submission(bundle, "https://rent.591.com.tw/synthetic-fence")
    service = NetworkListingService(
        listing_repository=bundle.listing_repository_for_tenant(TENANT),
        intake_repository=bundle.operator_intake_repository_for_tenant(TENANT),
        initial_state=NetworkListingService(tenant_id=TENANT).export_state(),
        seed_fixtures=False, tenant_id=TENANT,
    )
    listing_id = str(uuid4())
    service._state["listings"] = [{
        "id": listing_id, "addressId": str(uuid4()), "tenantId": TENANT, "sourceId": SOURCE,
        "sourceListingId": "synthetic-1", "heatZoneId": None, "address": "Synthetic measured address",
        "status": "watching", "rentPerMonth": 54000.0, "areaPing": 22.0, "floor": "1F",
        "frontageMeters": 5, "hardRuleFailures": [], "sourceEvidence": [],
        # Explicit synthetic lineage and geocode evidence for the promotion gate.
        "property_id": str(uuid4()), "listing_obs_id": str(uuid4()),
        "geocodeConfidence": 0.95, "h3Index": "8929a1d4d67ffff", "listingConfidence": 0.9,
    }]
    service._sync_listing_to_repo(listing_id, initialize_scope=True)
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    with store.transaction():
        row = store.intakes[record["id"]]
        row["state"] = "READY"
        row["version"] += 1
        row["operator_presentation"]["matchResult"] = {
            "outcome": "REVISION", "confidence": None, "targetListingId": listing_id,
        }
        store.flush()
    return record["id"]


def _command(client, action, intake_id, *, key=None, **body):
    risk = {"reason": "Synthetic governed reason", "riskSummary": "Synthetic local risk", "riskAcknowledged": True}
    payload = {
        "correct": {"fields": {"floor": "2F"}, **risk},
        "decide": {"action": "reject", **risk},
        "retry": {},
        "promote": risk,
    }[action]
    headers = _headers(key=key or f"synthetic-fence-{action}")
    if action == "decide":
        # A distinct reviewer preserves the existing segregation-of-duty rule.
        headers = {**_headers(APPROVER, key=headers["Idempotency-Key"]), "If-Match": 'W/"2"',
                   "x-roles": "site_reviewer,expansion_user", "x-operator-role": "expansion-manager"}
    return client.post(f"{BASE}/intake/{intake_id}/{action}", json={**payload, **body}, headers=headers)


ACTIONS = ["correct", "decide", "retry", "promote"]


@live
@pytest.mark.parametrize("action", ACTIONS)
def test_active_flag_refuses_legacy_command_before_any_write_and_other_source_still_works(
    bridge_database, monkeypatch, action,
):
    _as_reviewer(bridge_database)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(monkeypatch, bundle)
        intake_id = _ready_intake(bundle)
        _store_flag(bundle.feature_flag_registry)
        before = _rows(bundle.engine)
        refused = _command(client, action, intake_id)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith(RETIRED)
        # The stable code explains the refusal without disclosing rollout state.
        assert not any(secret in refused.text for secret in (KEY, SOURCE, "flag", "synthetic-owner"))
        assert _rows(bundle.engine) == before
        # No receipt was reserved: the same key succeeds once this unit is not cut over.
        _store_flag(bundle.feature_flag_registry, source="synthetic.other-source")
        accepted = _command(client, action, intake_id)
        assert accepted.status_code == 200, accepted.text
        assert _rows(bundle.engine) != before
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("state", list(INACTIVE))
def test_inactive_flag_states_keep_the_unfenced_result(bridge_database, monkeypatch, state):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        intake_id = _ready_intake(bundle)
        if INACTIVE[state] is not None:
            _store_flag(bundle.feature_flag_registry, **INACTIVE[state])
        response = _command(_client(monkeypatch, bundle), "correct", intake_id)
        assert response.status_code == 200, response.text
        assert response.json()["version"] == 3
        assert response.json()["parsedFields"]["floor"]["correctedValue"] == "2F"
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("fault", ["missing", "declared-unavailable", "other-engine", "corrupt", "uninitialized"])
def test_unusable_flag_owner_is_unavailable_and_never_reads_as_disabled(bridge_database, monkeypatch, fault):
    bundle = _bundle(bridge_database, monkeypatch)
    replica = _bundle(bridge_database, monkeypatch) if fault == "other-engine" else None
    try:
        owner = {"missing": None, "declared-unavailable": UnavailableFeatureFlagRegistry(),
                 "other-engine": getattr(replica, "feature_flag_registry", None),
                 }.get(fault, bundle.feature_flag_registry)
        client = _client(monkeypatch, bundle, feature_flags=owner)
        intake_id = _ready_intake(bundle)
        store = bundle.feature_flag_registry.store
        if fault == "corrupt":
            store.put(COLLECTION, DOCUMENT, {"schema_version": 1, "flags": {KEY: {"enabled": False}}})
        elif fault == "uninitialized":
            bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ?", (COLLECTION,))
        before = _rows(bundle.engine)
        response = _command(client, "correct", intake_id)
        assert response.status_code == 503, response.text
        assert response.json()["detail"] == UNAVAILABLE
        assert _rows(bundle.engine) == before
    finally:
        bundle.engine.close()
        if replica is not None:
            replica.engine.close()


@live
def test_completed_command_still_replays_its_receipt_under_current_authorization(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _client(monkeypatch, bundle)
        intake_id = _ready_intake(bundle)
        first = _command(client, "correct", intake_id)
        assert first.status_code == 200, first.text
        _store_flag(bundle.feature_flag_registry)
        before = _rows(bundle.engine)
        replay = _command(client, "correct", intake_id)
        assert replay.status_code == 200 and replay.json() == first.json()
        changed = _command(client, "correct", intake_id, fields={"floor": "3F"})
        assert changed.status_code == 409 and changed.json()["detail"] == "IDEMPOTENCY_CONFLICT"
        fresh = _command(client, "correct", intake_id, key="synthetic-fence-new-key")
        assert fresh.status_code == 409 and fresh.json()["detail"].startswith(RETIRED)
        # A receipt never outlives the caller's current resource scope.
        denied = client.post(f"{BASE}/intake/{intake_id}/correct", json={
            "fields": {"floor": "2F"}, "reason": "Synthetic governed reason",
            "riskSummary": "Synthetic local risk", "riskAcknowledged": True,
        }, headers=_headers(tenant=OTHER_TENANT, key="synthetic-fence-correct"))
        assert denied.status_code in {403, 404}, denied.text
        after = _rows(bundle.engine)
        # The resolver re-saves its rebuilt read projection on every replay.
        for rows in (before, after):
            rows["documents"] = [row for row in rows["documents"]
                                 if not row["collection"].startswith("operator.live_domain_state.")]
        assert after == before
    finally:
        bundle.engine.close()


def _wait_for_blocked_statement(database, fragment):
    """Observe the actual PostgreSQL lock wait from an independent connection."""
    deadline = monotonic() + 20
    with database.connect() as conn:
        while monotonic() < deadline:
            if conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND cardinality(pg_blocking_pids(pid)) > 0 AND wait_event_type = 'Lock' AND query LIKE %s",
                (f"%{fragment}%",),
            ).fetchone()[0]:
                return
            sleep(0.05)
    raise AssertionError(f"No statement waited on the flag row: {fragment}")


@live
def test_flag_activation_waits_for_an_admitted_legacy_write_to_commit(bridge_database, monkeypatch):
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    admitted, release = Event(), Event()
    original = NetworkListingService._save_write

    def hold_before_commit(self, write, response):
        original(self, write, response)
        admitted.set()
        assert release.wait(60), "Synthetic writer coordination timed out"

    try:
        client = _client(monkeypatch, bundle)
        intake_id = _ready_intake(bundle)
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
            patch.setattr(NetworkListingService, "_save_write", hold_before_commit)
            try:
                write = pool.submit(_command, client, "correct", intake_id)
                assert admitted.wait(30)
                change = pool.submit(_store_flag, admin.feature_flag_registry)
                _wait_for_blocked_statement(bridge_database, "UPDATE durable_documents SET data")
                assert not change.done() and not write.done()
            finally:
                release.set()
            assert write.result(timeout=20).status_code == 200
            change.result(timeout=20)
        before = _rows(bundle.engine)
        refused = _command(client, "correct", intake_id, key="synthetic-after-activation")
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED)
        assert _rows(bundle.engine) == before
    finally:
        release.set()
        bundle.engine.close()
        admin.engine.close()


@live
def test_legacy_write_waits_for_uncommitted_activation_then_refuses(bridge_database, monkeypatch):
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        client = _client(monkeypatch, bundle)
        intake_id = _ready_intake(bundle)
        before = _rows(bundle.engine)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with admin.engine.transaction():
                _store_flag(admin.feature_flag_registry)
                write = pool.submit(_command, client, "correct", intake_id)
                _wait_for_blocked_statement(bridge_database, "FOR SHARE")
                assert not write.done()
            refused = write.result(timeout=20)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith(RETIRED)
        assert _rows(bundle.engine) == before
    finally:
        bundle.engine.close()
        admin.engine.close()


def _run_until_settled(bundle, job_id):
    from apps.worker.oday_worker.main import ODayWorker

    # Only the Intake handler runs; unrelated synthetic delivery rows are parked.
    bundle.engine.execute("UPDATE durable_jobs SET status = ? WHERE job_id <> ? AND status = ?",
                          (JobStatus.CANCELLED.value, job_id, JobStatus.QUEUED.value))
    worker = ODayWorker(persistence=bundle, worker_id="synthetic-fence-worker")
    executions = 0
    while bundle.job_queue.get(job_id).status == JobStatus.QUEUED:
        executions += 1
        assert executions <= 10, "The refused job formed a retry storm"
        assert worker.run_once()
    return executions, bundle.job_queue.get(job_id)


@live
def test_worker_dead_letters_a_cut_over_job_once_without_touching_the_case(bridge_database, monkeypatch):
    _synthetic_approved_policy(monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _seed_historical_submission(bundle, "https://example.invalid/cut-over", linked_job=True)
        _store_flag(bundle.feature_flag_registry)
        before = workflow._snapshot(bundle)
        executions, job = _run_until_settled(bundle, record["jobId"])
        assert executions == 1
        assert job.status == JobStatus.FAILED and job.delivery_state == JobDeliveryState.DEAD_LETTER
        assert job.error_message.startswith(RETIRED)
        assert "stage_attempts" not in job.payload  # Refused before the first stage.
        assert workflow._snapshot(bundle) == before
        # The Operator retry cannot requeue that job into the same refusal.
        store = bundle.assisted_intake_store
        with store.transaction():
            store.intakes[record["id"]]["state"] = "FAILED"
            store.intakes[record["id"]]["version"] += 1
            store.flush()
        rows = _rows(bundle.engine)
        refused = _command(_client(monkeypatch, bundle), "retry", record["id"])
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED)
        assert _rows(bundle.engine) == rows
    finally:
        bundle.engine.close()


@live
def test_worker_with_unusable_flag_owner_retries_within_the_existing_bound(bridge_database, monkeypatch):
    _synthetic_approved_policy(monkeypatch)
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _seed_historical_submission(bundle, "https://example.invalid/no-owner", linked_job=True)
        bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ?", (COLLECTION,))
        before = workflow._snapshot(bundle)
        executions, job = _run_until_settled(bundle, record["jobId"])
        # An unavailable owner may recover, unlike a source that has moved.
        assert executions == 4
        assert job.status == JobStatus.FAILED and job.delivery_state == JobDeliveryState.DEAD_LETTER
        assert job.error_message == UNAVAILABLE
        assert workflow._snapshot(bundle) == before
    finally:
        bundle.engine.close()


@live
def test_worker_result_is_refused_when_the_source_moves_during_processing(bridge_database, monkeypatch):
    from apps.worker.assisted_listing_intake.worker import handle_assisted_listing_intake
    from modules.external_data.application import assisted_intake, source_snapshots
    from modules.external_data.security import assisted_listing_retrieval

    _synthetic_approved_policy(monkeypatch)
    monkeypatch.setattr(source_snapshots, "build_source_snapshot_service",
                        lambda *_: SimpleNamespace(create_snapshot=lambda **_: "synthetic-snapshot"))
    monkeypatch.setattr(assisted_listing_retrieval, "RetrievalSecurityGate", lambda **_: SimpleNamespace(
        fetch=lambda *_args, **_kwargs: SimpleNamespace(ok=True, body=b"{}"),
    ))
    monkeypatch.setattr(assisted_intake, "parse_snapshot", lambda _: {
        key: {"normalizedValue": value, "correctedValue": None}
        for key, value in {"address": "Synthetic address", "rent": 10, "areaPing": 12}.items()
    })
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _seed_historical_submission(bundle, "https://example.invalid/mid-run", linked_job=True)
        job = _claim_intake_job(bundle, record["jobId"])
        before = workflow._snapshot(bundle)

        def match(**_):
            _store_flag(bundle.feature_flag_registry)
            return assisted_intake.MatchResult(
                outcome="NEW", confidence=1.0, target_listing_id=None, signals=(), summary="Synthetic new listing",
            )

        monkeypatch.setattr(assisted_intake, "match_listing", match)
        with pytest.raises(NonRetryableJobError, match=RETIRED):
            handle_assisted_listing_intake(job, bundle)
        assert workflow._snapshot(bundle) == before
    finally:
        bundle.engine.close()


# --- Legacy Listing rows: the same writer, the same tenant/source unit --------


def _listing_resolver(engine, monkeypatch, *, seed=True, **flags):
    registry = DurableFeatureFlagRegistry(SqliteDocumentStore(engine))
    registry.initialize_defaults()
    queue = DurableJobQueue(engine, flags=registry)
    with monkeypatch.context() as patch:
        patch.setattr(atomicity, "create_operator_router", partial(
            create_operator_router, job_queue=queue, **(flags or {"feature_flags": registry})))
        resolver, listings, _ = atomicity._wired_resolver(engine, monkeypatch, seed=seed)
    return resolver, registry, listings


@pytest.mark.parametrize("action", ["archive", "merge"])
def test_active_flag_refuses_legacy_listing_marker_before_any_write(listing_engine, monkeypatch, action):
    resolver, registry, listings = _listing_resolver(listing_engine, monkeypatch)
    # Merge writes both rows, so the target's source alone also refuses it.
    row = listings.get_listing(atomicity.TARGET if action == "merge" else atomicity.SOURCE)
    _store_flag(registry, source=row.source_id)
    before = _rows(listing_engine)
    with pytest.raises(NetworkListingConflict, match=RETIRED):
        atomicity._invoke(resolver, action)
    assert _rows(listing_engine) == before
    _store_flag(registry, source="synthetic.other-source")
    assert atomicity._invoke(resolver, action)["auditEvent"]["action"] == f"listing.{action}"


def test_active_flag_refuses_convert_before_any_write(listing_engine, monkeypatch):
    resolver, registry, listings = _listing_resolver(listing_engine, monkeypatch)
    _store_flag(registry, source=listings.get_listing(atomicity.SOURCE).source_id)
    before = _rows(listing_engine)
    with pytest.raises(NetworkListingConflict, match=RETIRED):
        resolver._invoke(
            TENANT, "convert_listing", listing_id=atomicity.SOURCE, actor_role_id="site_reviewer",
            actor_name=APPROVER, idempotency_key="synthetic-fence-convert", correlation_id=str(uuid4()),
        )
    assert _rows(listing_engine) == before


def test_composition_that_never_passes_a_flag_owner_is_not_wired(listing_engine, monkeypatch):
    """handlers.py and main.py build the service this way until their own card."""
    resolver, registry, listings = _listing_resolver(listing_engine, monkeypatch)
    source = listings.get_listing(atomicity.SOURCE).source_id
    _store_flag(registry, source=source)
    fenced = resolver._factory(resolver._repository.load(TENANT), TENANT)
    unwired = NetworkListingService(listing_repository=listings, intake_repository=fenced._intakes,
                                    seed_fixtures=False, tenant_id=TENANT)
    unwired._refuse_cut_over_write({"sourceId": source})
    with pytest.raises(NetworkListingConflict, match=RETIRED):
        fenced._refuse_cut_over_write({"sourceId": source})
    # An owner that was passed but is absent is a fault, not an unwired caller.
    declared_missing = NetworkListingService(listing_repository=listings, intake_repository=fenced._intakes,
                                             seed_fixtures=False, tenant_id=TENANT, feature_flags=None)
    with pytest.raises(network_listings.NetworkListingWriteUnavailable, match=UNAVAILABLE):
        declared_missing._refuse_cut_over_write({"sourceId": source})
