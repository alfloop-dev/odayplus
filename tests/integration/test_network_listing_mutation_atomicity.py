"""Real listing SQL writes and their operator receipt must commit together.

All identities and source rows here are synthetic. These tests establish the
legacy marker's SQL transaction boundary, not physical identity execution,
producer-owned revision CAS, human acceptance, or production cloud delivery.
"""

import hashlib
import json
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from apps.api.app.routes.operator import create_operator_router
from apps.api.app.routes.operator_modules import (
    governance as _conc_governance_routes,
)
from apps.api.app.routes.operator_modules import (
    growth as _conc_growth_routes,
)
from apps.api.app.routes.operator_modules import network_listings as routes
from apps.api.app.routes.operator_modules import (
    network_rebalance as _conc_rebalance_routes,
)
from apps.api.app.routes.operator_modules import (
    network_reviews as _conc_review_routes,
)
from apps.api.app.routes.operator_modules import (
    network_scoring as _conc_scoring_routes,
)
from apps.api.app.routes.operator_modules.live_service import DurableTenantServiceResolver
from modules.opsboard.application import network_listings
from modules.opsboard.application.network_listings import (
    NetworkListingConflict,
    NetworkListingService,
)
from shared.audit import AuditEvent
from shared.auth import Principal, Role, Scope
from shared.auth.feature_flags import FeatureFlag, FlagScope, FlagScopeBinding
from shared.infrastructure.persistence.assisted_listing_intake import apply_upgrade_to_database
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.feature_flags import (
    COLLECTION,
    DOCUMENT,
    DurableFeatureFlagRegistry,
    UnavailableFeatureFlagRegistry,
)
from shared.infrastructure.persistence.job_queue import DurableJobQueue
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.operator_network_listings import (
    DurableAssistedIntakeRepository,
)
from shared.infrastructure.persistence.repositories import (
    DurableDecisionStore,
    DurableListingRepository,
)
from shared.jobs.queue import (
    JobDeliveryState,
    JobFenceRejectedError,
    JobStatus,
    NonRetryableJobError,
)
from tests.intake_registry_fixture import (
    APPROVER,
    AT,
    MANAGER,
    OWNER,
    _audit_retention_row,
    _calendar_row,
    _workflow_row,
)
from tests.integration import test_operator_intake_workflow_postgresql as workflow
from tests.integration.test_intake_registry_calendar_postgresql import (
    _bundle,
    _database_now,
    _insert_policy,
    _seed_identities,
    _upgrade,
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
from tests.unit.test_network_listing_mutation_safety import ACTOR, SOURCE, TARGET, TENANT, _service


def _rows(engine):
    return {
        table: [dict(row) for row in engine.query(f"SELECT * FROM {table} ORDER BY 1, 2")]
        for table in ("durable_documents", "durable_sequences")
    }


def _wired_resolver(engine, monkeypatch, *, seed=True):
    """Capture the actual production router's resolver, without a new opt-in."""
    store = SqliteDocumentStore(engine)
    scoped = TenantScopedDocumentStore(store, TENANT)
    listings = DurableListingRepository(scoped)
    intakes = DurableAssistedIntakeRepository(scoped)
    state = NetworkListingService(tenant_id=TENANT).export_state()
    state["listings"].extend(_service().export_state()["listings"])
    writer = NetworkListingService(initial_state=state, tenant_id=TENANT)
    if seed:
        for row in state["listings"]:
            listings.save_listing(*writer._dict_to_listing(row))
            intakes.save_listing_metadata(row["id"], deepcopy(row))
    captured = []
    original = routes.create_network_listings_sub_router

    def capture(*args, **kwargs):
        captured.append(kwargs["service_resolver"])
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(routes, "create_network_listings_sub_router", capture)
        create_operator_router(
            document_store=store, require_live_data=True, allow_test_reset=True,
            listing_repository_for_tenant=lambda tenant: DurableListingRepository(TenantScopedDocumentStore(store, tenant)),
            sitescore_decision_repository_for_tenant=lambda tenant: DurableDecisionStore(TenantScopedDocumentStore(store, tenant)),
        )
    assert len(captured) == 1
    resolver = captured[0]
    if seed:
        resolver._repository.save(TENANT, writer.export_state())
    return resolver, listings, intakes


def _invoke(resolver, action, *, key="synthetic-atomic-once", authorize_existing=lambda row: None):
    args = {
        "reason": "Synthetic operator reason retained with the atomic receipt",
        "actor_name": ACTOR, "actor_role_id": "site_reviewer",
        "idempotency_key": key,
        "correlation_id": "00000000-0000-0000-0000-000000000301",
        "if_match": 'W/"7"',
        "authorize_existing": authorize_existing,
    }
    if action == "merge":
        args.update(source_listing_id=SOURCE, target_listing_id=TARGET,
                    target_if_match='W/"11"', risk_acknowledged=True,
                    risk_summary="Synthetic merge retains both original evidence sets")
    else:
        args.update(listing_id=SOURCE)
    return resolver._invoke(TENANT, f"{action}_listing", **args)


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.requires_live_env)])
def listing_engine(request, tmp_path):
    if request.param == "sqlite":
        engine = SqliteEngine(tmp_path / "listing-atomic.sqlite3")
    else:
        db = request.getfixturevalue("intake_blank_db")
        from shared.infrastructure.persistence.postgresql import PostgresEngine
        engine = PostgresEngine(db.url(), validate_schema=False)
        # This local listing-only fixture supplies the audit reader's relation,
        # not the complete canonical schema. The actual admission gate reads
        # its empty SQL corpus; no guard is replaced with a healthy stub.
        engine.execute("CREATE SCHEMA audit")
        engine.execute("CREATE TABLE audit.audit_events (audit_event_id UUID PRIMARY KEY, "
                       "tenant_id UUID NOT NULL, event_sha256 TEXT NOT NULL, worm_object_uri TEXT)")
    try:
        yield engine
    finally:
        engine.close()


@pytest.mark.parametrize("action", ["archive", "merge"])
@pytest.mark.parametrize("failure", ["listing", "metadata", "receipt", "aggregate", "after_save"])
def test_actual_router_failure_after_sql_write_rolls_back_all_rows(listing_engine, monkeypatch, action, failure):
    resolver, _, _ = _wired_resolver(listing_engine, monkeypatch)
    injected = []

    def fail_after_real_write(original):
        def invoke(*args, **kwargs):
            original(*args, **kwargs)
            injected.append(failure)
            raise RuntimeError("Synthetic injected failure after a real SQL write")
        return invoke

    if failure == "listing":
        monkeypatch.setattr(DurableListingRepository, "save_listing", fail_after_real_write(DurableListingRepository.save_listing))
    elif failure == "metadata":
        monkeypatch.setattr(DurableAssistedIntakeRepository, "save_listing_metadata", fail_after_real_write(DurableAssistedIntakeRepository.save_listing_metadata))
    elif failure == "receipt":
        monkeypatch.setattr(DurableAssistedIntakeRepository, "save_idempotency_record", fail_after_real_write(DurableAssistedIntakeRepository.save_idempotency_record))
    elif failure == "aggregate":
        monkeypatch.setattr(resolver._repository, "save", fail_after_real_write(resolver._repository.save))
    else:
        def fail_finalization(service, tenant):
            injected.append(failure)
            raise RuntimeError("Synthetic finalization failure")

        resolver._after_save = fail_finalization
    before = _rows(listing_engine)
    with pytest.raises((RuntimeError, HTTPException)):
        _invoke(resolver, action)
    assert injected == [failure]
    assert _rows(listing_engine) == before


@pytest.mark.parametrize("action", ["archive", "merge"])
def test_committed_records_receipt_and_restart_projection_agree(listing_engine, monkeypatch, action):
    resolver, listings, intakes = _wired_resolver(listing_engine, monkeypatch)
    result = _invoke(resolver, action)
    state = resolver._repository.load(TENANT)
    service = NetworkListingService(
        listing_repository=listings, intake_repository=intakes,
        initial_state=state, seed_fixtures=False, tenant_id=TENANT,
    )
    row = result["listing"] if action == "archive" else result["source"]
    assert service.get_listing(SOURCE)["status"].lower() == row["status"].lower()
    assert len(intakes.list_idempotency_records()) == 1
    assert len([event for event in state["auditEvents"] if event["action"] == f"listing.{action}"]) == 1
    before_replay = _rows(listing_engine)
    assert _invoke(resolver, action) == result
    # The aggregate is a rebuilt read projection and can gain nullable fields;
    # canonical resources and the logical receipt must not be written again.
    after_replay = _rows(listing_engine)
    for rows in (before_replay, after_replay):
        rows["durable_documents"] = [
            document for document in rows["durable_documents"]
            if not document["collection"].startswith("operator.live_domain_state.")
        ]
    assert after_replay == before_replay
    replay_state = resolver._repository.load(TENANT)
    assert replay_state["auditEvents"] == state["auditEvents"]
    assert replay_state["idempotencyCache"] == state["idempotencyCache"]


@pytest.mark.parametrize("participant", [
    "listing-engine", "listing-tenant", "metadata-engine", "metadata-tenant",
    "decision-engine", "decision-tenant", "service-tenant", "missing-listings", "missing-metadata",
])
def test_mismatched_participants_are_503_before_either_database_is_written(tmp_path, monkeypatch, participant):
    engine = SqliteEngine(tmp_path / "binding.sqlite3")
    other = SqliteEngine(tmp_path / "different-engine.sqlite3")
    try:
        resolver, _, _ = _wired_resolver(engine, monkeypatch)
        service = resolver._factory(resolver._repository.load(TENANT), TENANT)
        if participant.startswith("listing-"):
            service._listing_repository._store = TenantScopedDocumentStore(
                SqliteDocumentStore(other if participant.endswith("engine") else engine),
                "another-tenant" if participant.endswith("tenant") else TENANT,
            )
        elif participant.startswith("metadata-"):
            service._intakes._store = TenantScopedDocumentStore(
                SqliteDocumentStore(other if participant.endswith("engine") else engine),
                "another-tenant" if participant.endswith("tenant") else TENANT,
            )
        elif participant.startswith("decision-"):
            service._review_decision_repository = DurableDecisionStore(TenantScopedDocumentStore(
                SqliteDocumentStore(other if participant.endswith("engine") else engine),
                "another-tenant" if participant.endswith("tenant") else TENANT,
            ))
        elif participant == "service-tenant":
            service._tenant_id = "another-tenant"
        elif participant == "missing-listings":
            service._listing_repository = None
        else:
            service._intakes = None
        resolver._factory = lambda state, tenant: service
        before, other_before = _rows(engine), _rows(other)
        with pytest.raises(HTTPException) as error:
            _invoke(resolver, "archive")
        assert error.value.status_code == 503
        assert error.value.detail["operation"] == "archive_listing.bind"
        assert _rows(engine) == before
        assert _rows(other) == other_before
    finally:
        other.close()
        engine.close()


def test_missing_transaction_engine_is_503_before_factory_or_mutation(tmp_path, monkeypatch):
    engine = SqliteEngine(tmp_path / "missing-engine.sqlite3")
    try:
        resolver, _, _ = _wired_resolver(engine, monkeypatch)
        before = _rows(engine)
        resolver._repository._store = SimpleNamespace(engine=None)
        with pytest.raises(HTTPException) as error:
            _invoke(resolver, "archive")
        assert error.value.status_code == 503
        assert _rows(engine) == before
    finally:
        engine.close()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("action", ["archive", "merge"])
def test_separate_postgres_replicas_serialize_before_loading_receipt(intake_blank_db, monkeypatch, action):
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    first = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    second = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    entered, release, second_started = Event(), Event(), Event()
    try:
        first.execute("CREATE SCHEMA audit")
        first.execute("CREATE TABLE audit.audit_events (audit_event_id UUID PRIMARY KEY, "
                      "tenant_id UUID NOT NULL, event_sha256 TEXT NOT NULL, worm_object_uri TEXT)")
        resolver, _, _ = _wired_resolver(first, monkeypatch)
        replica, _, intakes = _wired_resolver(second, monkeypatch, seed=False)

        def pause_after_all_writes(service, tenant):
            entered.set()
            assert release.wait(10), "Synthetic writer coordination timed out"

        def invoke_replica():
            second_started.set()
            return _invoke(replica, action)

        resolver._after_save = pause_after_all_writes
        with ThreadPoolExecutor(max_workers=2) as workers:
            write = workers.submit(_invoke, resolver, action)
            try:
                assert entered.wait(10)
                lock = second.query_one(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(?, 0)) AS available",
                    (f"operator-domain:network-listings:{TENANT}",),
                )
                assert lock["available"] is False
                replay = workers.submit(invoke_replica)
                assert second_started.wait(10)
            finally:
                release.set()
            assert replay.result(timeout=10) == write.result(timeout=10)
        state = replica._repository.load(TENANT)
        assert len(intakes.list_idempotency_records()) == 1
        assert len([event for event in state["auditEvents"] if event["action"] == f"listing.{action}"]) == 1
    finally:
        release.set()
        second.close()
        first.close()


CANDIDATE = "00000000-0000-0000-0000-000000000901"


def _candidate_projection_service(engine, monkeypatch):
    resolver, listings, intakes = _wired_resolver(engine, monkeypatch)
    service = NetworkListingService(listing_repository=listings, intake_repository=intakes,
        seed_fixtures=False, tenant_id=TENANT)
    service.save_candidate({"id": CANDIDATE, "listingId": SOURCE, "status": "scored",
        "heatZoneId": "synthetic-recorded-H3-cell", "feasibilityFlags": [], "title": "Original title",
        "score": 72, "recommendation": "WAIT", "modelVersion": "synthetic-model-v1",
        "datasetSnapshotId": "synthetic-data-v1", "missingData": [], "reviewId": None})
    return resolver, listings, intakes


@pytest.mark.parametrize("hold", [True, False, None])
def test_candidate_public_write_preserves_unprojected_source_metadata_and_explicit_nulls(listing_engine, monkeypatch, hold):
    _, listings, intakes = _candidate_projection_service(listing_engine, monkeypatch)
    facts = {"tenantId": TENANT, "brandId": "recorded-legacy-brand", "regionId": "00000000-0000-0000-0000-000000000902",
        "assignedAreaId": "recorded-legacy-area", "heatZoneId": "00000000-0000-0000-0000-000000000903",
        "has_legal_hold": hold, "hasLegalHold": False, "version": 7,
        "data_classification": "INTERNAL", "sensitive": True, "created_at": "2025-01-01T00:00:00Z",
        "archivedAt": None, "custodyReference": {"original": "source-sidecar", "checksum": "d" * 64}}
    original = intakes.get_candidate_metadata(CANDIDATE)
    intakes.save_candidate_metadata(CANDIDATE, {**original, **facts})
    # The actual live projection excludes these source-owned fields. A fresh
    # service must update its own values without pretending it projects them.
    fresh = NetworkListingService(listing_repository=listings, intake_repository=intakes,
        seed_fixtures=False, tenant_id=TENANT)
    candidate = deepcopy(fresh.get_candidate(CANDIDATE))
    assert "custodyReference" not in candidate and "regionId" not in candidate
    candidate.update(title=None, score=None, recommendation=None, modelVersion=None, datasetSnapshotId=None,
                     missingData=None, reviewId=None)
    fresh.save_candidate(candidate)
    saved = intakes.get_candidate_metadata(CANDIDATE)
    assert set(facts) <= set(saved)
    assert {key: saved[key] for key in facts} == facts
    assert all(key in saved and saved[key] is None for key in (
        "title", "score", "recommendation", "modelVersion", "datasetSnapshotId", "missingData", "reviewId"))
    _, _, restored = _wired_resolver(listing_engine, monkeypatch, seed=False)
    assert restored.get_candidate_metadata(CANDIDATE) == saved
    physical = listings.list_candidates()[0]
    assert physical.candidate_site.candidate_site_id == CANDIDATE and physical.score is None
    assert physical.heat_zone_id == "synthetic-recorded-H3-cell"  # Not the metadata authorization UUID.


def test_candidate_metadata_full_replace_and_review_cas_keep_their_original_semantics(listing_engine, monkeypatch):
    _, _, intakes = _candidate_projection_service(listing_engine, monkeypatch)
    owned = {"reviewWorkflow": {"synthetic": "existing-owned-workflow"}, "reviewSubmission": {"synthetic": "existing-owned-submission"}}
    intakes.save_review_metadata(CANDIDATE, {"regionId": "recorded-to-remove", **owned}, expected_owned={})
    intakes.save_candidate_metadata(CANDIDATE, {"title": "Explicit full replacement"})
    assert intakes.get_candidate_metadata(CANDIDATE) == {"title": "Explicit full replacement", **owned}
    before = intakes._store.get_versioned(intakes._CANDIDATE_META, CANDIDATE)
    with pytest.raises(ValueError, match="CANDIDATE_REVIEW_METADATA_CONFLICT"):
        intakes.save_review_metadata(CANDIDATE, {"title": "Must not write"}, expected_owned={})
    assert intakes._store.get_versioned(intakes._CANDIDATE_META, CANDIDATE) == before
    intakes.save_review_metadata(CANDIDATE, {"title": "Owned removal of review keys"}, expected_owned=owned)
    assert intakes.get_candidate_metadata(CANDIDATE) == {"title": "Owned removal of review keys"}


@pytest.mark.requires_live_env
def test_candidate_projection_reads_latest_sidecar_only_after_the_original_postgres_guard(intake_blank_db, monkeypatch):
    from time import monotonic, sleep

    from shared.infrastructure.persistence.postgresql import PostgresEngine

    first = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    second = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    physical_written, read_current = Event(), Event()
    try:
        first.execute("CREATE SCHEMA audit")
        first.execute("CREATE TABLE audit.audit_events (audit_event_id UUID PRIMARY KEY, "
                      "tenant_id UUID NOT NULL, event_sha256 TEXT NOT NULL, worm_object_uri TEXT)")
        _, listings, intakes = _candidate_projection_service(first, monkeypatch)
        scoped = TenantScopedDocumentStore(SqliteDocumentStore(second), TENANT)
        other = DurableAssistedIntakeRepository(scoped)
        service = NetworkListingService(listing_repository=listings, intake_repository=intakes,
            seed_fixtures=False, tenant_id=TENANT)
        candidate = deepcopy(service.get_candidate(CANDIDATE))
        candidate.update(score=91, recommendation="GO")
        original_save = listings.save_candidate
        original_read = service._get_candidate_metadata

        def observe_physical_save(value):
            original_save(value)
            physical_written.set()

        def observe_metadata_read(key):
            result = original_read(key)
            read_current.set()
            return result

        monkeypatch.setattr(listings, "save_candidate", observe_physical_save)
        monkeypatch.setattr(service, "_get_candidate_metadata", observe_metadata_read)
        with ThreadPoolExecutor(max_workers=1) as workers:
            with other.candidate_metadata_guard(CANDIDATE):
                blocker = second.query_one("SELECT pg_backend_pid() AS pid")["pid"]
                future = workers.submit(service.save_candidate, candidate)
                assert physical_written.wait(10), "Original physical write did not reach its commit"
                deadline = monotonic() + 10
                with intake_blank_db.connect() as observer:
                    while True:
                        waiting = observer.execute("SELECT count(*) FROM pg_locks l WHERE NOT l.granted "
                            "AND l.locktype='advisory' AND %s=ANY(pg_blocking_pids(l.pid))", (blocker,)).fetchone()[0]
                        if waiting:
                            break
                        assert monotonic() < deadline, "Original metadata advisory wait was not observed"
                        sleep(0.01)
                assert not future.done() and not read_current.is_set()
                latest = {**other.get_candidate_metadata(CANDIDATE), "regionId": "late-recorded-region", "has_legal_hold": True,
                          "custodyReference": {"original": "committed-by-other-replica"}}
                other.save_candidate_metadata(CANDIDATE, latest)
            future.result(timeout=10)
        saved = intakes.get_candidate_metadata(CANDIDATE)
        assert read_current.is_set()
        assert saved["regionId"] == latest["regionId"] and saved["has_legal_hold"] is True
        assert saved["custodyReference"] == latest["custodyReference"]
        assert saved["score"] == 91 and saved["recommendation"] == "GO"
    finally:
        second.close()
        first.close()


def test_candidate_projection_sidecar_survives_closed_sqlite_engine_and_reload(tmp_path, monkeypatch):
    path = tmp_path / "candidate-source-custody-restart.sqlite3"
    original = SqliteEngine(path)
    facts = {"regionId": "recorded-region", "brandId": "recorded-brand", "has_legal_hold": None,
             "custodyReference": {"original": "retained across restart"}}
    try:
        _, listings, intakes = _candidate_projection_service(original, monkeypatch)
        intakes.save_candidate_metadata(CANDIDATE, {**intakes.get_candidate_metadata(CANDIDATE), **facts})
        service = NetworkListingService(listing_repository=listings, intake_repository=intakes,
            seed_fixtures=False, tenant_id=TENANT)
        candidate = deepcopy(service.get_candidate(CANDIDATE))
        candidate.update(score=93, recommendation="GO", title="Latest presentation")
        service.save_candidate(candidate)
    finally:
        original.close()
    restarted = SqliteEngine(path)
    try:
        _, listings, intakes = _wired_resolver(restarted, monkeypatch, seed=False)
        persisted = intakes.get_candidate_metadata(CANDIDATE)
        assert set(facts) <= set(persisted) and {key: persisted[key] for key in facts} == facts
        assert persisted["score"] == 93 and persisted["title"] == "Latest presentation"
        assert listings.list_candidates()[0].score == 93
    finally:
        restarted.close()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("scope_write", ["replace", "omit"])
def test_listing_projection_reads_latest_sidecar_after_its_actual_postgres_writer_guard(intake_blank_db, monkeypatch, scope_write):
    from time import monotonic, sleep

    from shared.infrastructure.persistence.postgresql import PostgresEngine

    first = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    second = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    fenced, proceed, physical_written, read_current = Event(), Event(), Event(), Event()
    holder = []
    try:
        first.execute("CREATE SCHEMA audit")
        first.execute("CREATE TABLE audit.audit_events (audit_event_id UUID PRIMARY KEY, "
                      "tenant_id UUID NOT NULL, event_sha256 TEXT NOT NULL, worm_object_uri TEXT)")
        _, listings, intakes = _wired_resolver(first, monkeypatch)
        other = DurableAssistedIntakeRepository(TenantScopedDocumentStore(SqliteDocumentStore(second), TENANT))
        service = NetworkListingService(listing_repository=listings, intake_repository=intakes,
            seed_fixtures=False, tenant_id=TENANT)
        listing = deepcopy(service.get_listing(SOURCE))
        listing["rentPerMonth"] = 55555.0
        latest = {**other.get_listing_metadata(SOURCE), "regionId": "late-listing-region", "heatZoneId": "late-owned-heat-zone", "has_legal_hold": True,
                  "custodyReference": {"original": "actual-other-writer"}}
        if scope_write == "omit":
            latest.pop("heatZoneId", None)
            latest.pop("tenantId", None)
        original_put = other._store.put
        original_save = listings.save_listing
        original_read = service._get_listing_metadata

        def pause_actual_metadata_writer(collection, key, value):
            if collection == other._LISTING_META and key == SOURCE:
                holder.append(second.query_one("SELECT pg_backend_pid() AS pid")["pid"])
                fenced.set()
                assert proceed.wait(10), "Synthetic writer coordination timed out"
            return original_put(collection, key, value)

        def observe_physical_save(*args):
            original_save(*args)
            physical_written.set()

        def observe_metadata_read(key):
            value = original_read(key)
            read_current.set()
            return value

        monkeypatch.setattr(other._store, "put", pause_actual_metadata_writer)
        monkeypatch.setattr(listings, "save_listing", observe_physical_save)
        monkeypatch.setattr(service, "_get_listing_metadata", observe_metadata_read)
        with ThreadPoolExecutor(max_workers=2) as workers:
            metadata = workers.submit(other.save_listing_metadata, SOURCE, latest)
            try:
                assert fenced.wait(10)
                write = workers.submit(service.save_listing, listing)
                assert physical_written.wait(10)
                deadline = monotonic() + 10
                with intake_blank_db.connect() as observer:
                    while True:
                        waiting = observer.execute("SELECT count(*) FROM pg_locks l WHERE NOT l.granted "
                            "AND l.locktype='advisory' AND %s=ANY(pg_blocking_pids(l.pid))", (holder[0],)).fetchone()[0]
                        if waiting:
                            break
                        assert monotonic() < deadline, "Actual Listing metadata advisory wait not observed"
                        sleep(0.01)
                read_before_release = read_current.is_set()
                assert not write.done()
            finally:
                proceed.set()
            metadata.result(timeout=10)
            write.result(timeout=10)
        saved = intakes.get_listing_metadata(SOURCE)
        assert saved.get("regionId") == latest["regionId"] and saved.get("has_legal_hold") is True
        assert saved.get("custodyReference") == latest["custodyReference"]
        if scope_write == "omit":
            assert "heatZoneId" not in saved and "tenantId" not in saved
        else:
            assert saved["heatZoneId"] == latest["heatZoneId"] and saved["tenantId"] == TENANT
        assert read_before_release is False, "Projection read old metadata before the actual writer guard"
        assert listings.get_listing(SOURCE).rent_amount == 55555.0
    finally:
        proceed.set()
        second.close()
        first.close()


@pytest.mark.parametrize("heat_zone", [None, "recorded-original-zone"])
def test_listing_projection_keeps_existing_scope_and_full_save_can_change_it(listing_engine, monkeypatch, heat_zone):
    _, listings, intakes = _wired_resolver(listing_engine, monkeypatch)
    original = intakes.get_listing_metadata(SOURCE)
    intakes.save_listing_metadata(SOURCE, {**original, "heatZoneId": heat_zone, "regionId": "recorded-region"})
    service = NetworkListingService(listing_repository=listings, intake_repository=intakes,
        seed_fixtures=False, tenant_id=TENANT)
    listing = deepcopy(service.get_listing(SOURCE))
    listing["heatZoneId"] = "stale-captured-zone"
    listing["rentPerMonth"] = 57000.0
    service.save_listing(listing)
    saved = intakes.get_listing_metadata(SOURCE)
    assert "heatZoneId" in saved and saved["heatZoneId"] == heat_zone
    assert saved["tenantId"] == TENANT and saved["regionId"] == "recorded-region"
    assert listings.get_listing(SOURCE).rent_amount == 57000.0
    # The authoritative full-save hook retains its replacement contract.
    intakes.save_listing_metadata(SOURCE, {"heatZoneId": "explicit-owner-change"})
    assert intakes.get_listing_metadata(SOURCE) == {"heatZoneId": "explicit-owner-change"}


def test_existing_listing_scope_keys_removed_by_owner_do_not_reappear_from_stale_projection(listing_engine, monkeypatch):
    _, listings, intakes = _wired_resolver(listing_engine, monkeypatch)
    service = NetworkListingService(listing_repository=listings, intake_repository=intakes,
        seed_fixtures=False, tenant_id=TENANT)
    captured = deepcopy(service.get_listing(SOURCE))
    current = intakes.get_listing_metadata(SOURCE)
    current.pop("tenantId", None)
    current.pop("heatZoneId", None)
    intakes.save_listing_metadata(SOURCE, current)
    captured["rentPerMonth"] = 58000.0
    service.save_listing(captured)
    saved = intakes.get_listing_metadata(SOURCE)
    assert "tenantId" not in saved and "heatZoneId" not in saved
    assert listings.get_listing(SOURCE).rent_amount == 58000.0


def test_actual_new_manual_listing_initializes_its_recorded_creation_scope(listing_engine, monkeypatch):
    from tests.unit.test_operator_manual_listing_provenance import _create, _intake

    _, listings, intakes = _wired_resolver(listing_engine, monkeypatch)
    original_ids = {row.listing_id for row in listings.list_listings()}
    intake = _intake(heatZoneId="00000000-0000-0000-0000-000000000904")
    intakes.save_intake(intake)
    service = NetworkListingService(listing_repository=listings, intake_repository=intakes,
        seed_fixtures=False, tenant_id=TENANT)
    result = _create(service, intake)
    listing_id = result["matchResult"]["targetListingId"]
    assert listing_id not in original_ids and listings.get_listing(listing_id) is not None
    saved = intakes.get_listing_metadata(listing_id)
    assert saved["tenantId"] == TENANT and saved["heatZoneId"] == intake["heatZoneId"]


# --- Legacy writes stop where ``assisted_intake_v1_write`` is active ----------
#
# Every flag row, identity and Intake below is synthetic and lives in a throwaway
# database. The administrative command still refuses to enable this flag, so the
# rows are stored through the registry's own encoder and CAS write; nothing here
# activates, approves or qualifies a real cutover.

KEY = "assisted_intake_v1_write"
INTAKE_SOURCE = "synthetic.retained-source"  # Recorded on every seeded Intake row.
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
RETIRED = "LEGACY_INTAKE_WRITE_RETIRED"
UNAVAILABLE = "INTAKE_WRITE_POLICY_UNAVAILABLE"
live = pytest.mark.requires_live_env


def _store_flag(registry, *, tenant=TENANT, source=INTAKE_SOURCE, enabled=True, expires_on=None):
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


def _break_flag_owner(bundle, fault, monkeypatch=None):
    """Make the policy unusable the way ``fault`` names; "missing" is composed without an owner instead."""
    if fault == "rejected":
        _fail_flag_read(monkeypatch, bundle, read=1)
    elif fault == "corrupt":
        bundle.feature_flag_registry.store.put(
            COLLECTION, DOCUMENT, {"schema_version": 1, "flags": {KEY: {"enabled": False}}})
    elif fault == "uninitialized":
        bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ?", (COLLECTION,))


FAULTS = ["missing", "corrupt", "uninitialized"]


class RejectsDenials(DurableAuditLog):
    """An audit store whose database refuses every denial record."""

    def record(self, event):
        if event.outcome == "deny":
            self._engine.query_one("SELECT 1 / 0")
        return super().record(event)


class ObservesDenials(DurableAuditLog):
    """Notes whether the writer still had a transaction open when a denial was recorded."""

    def __init__(self, engine):
        super().__init__(engine)
        self.open_transactions = []

    def record(self, event):
        if event.outcome == "deny":
            self.open_transactions.append(_in_transaction(self._engine))
        return super().record(event)


def _business_rows(engine):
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
        "id": listing_id, "addressId": str(uuid4()), "tenantId": TENANT, "sourceId": INTAKE_SOURCE,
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


def _command(client, action, intake_id, *, key=None, version=2, **body):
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
        headers = {**_headers(APPROVER, key=headers["Idempotency-Key"]), "If-Match": f'W/"{version}"',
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
        before = _business_rows(bundle.engine)
        refused = _command(client, action, intake_id)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith(RETIRED)
        # The stable code explains the refusal without disclosing rollout state.
        assert not any(secret in refused.text for secret in (KEY, INTAKE_SOURCE, "flag", "synthetic-owner"))
        assert _business_rows(bundle.engine) == before
        # No receipt was reserved: the same key succeeds once this unit is not cut over.
        _store_flag(bundle.feature_flag_registry, source="synthetic.other-source")
        accepted = _command(client, action, intake_id)
        assert accepted.status_code == 200, accepted.text
        assert _business_rows(bundle.engine) != before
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
        before = _business_rows(bundle.engine)
        response = _command(client, "correct", intake_id)
        assert response.status_code == 503, response.text
        assert response.json()["detail"] == UNAVAILABLE
        assert _business_rows(bundle.engine) == before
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
        before = _business_rows(bundle.engine)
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
        after = _business_rows(bundle.engine)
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
        before = _business_rows(bundle.engine)
        refused = _command(client, "correct", intake_id, key="synthetic-after-activation")
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED)
        assert _business_rows(bundle.engine) == before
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
        before = _business_rows(bundle.engine)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with admin.engine.transaction():
                _store_flag(admin.feature_flag_registry)
                write = pool.submit(_command, client, "correct", intake_id)
                _wait_for_blocked_statement(bridge_database, "FOR SHARE")
                assert not write.done()
            refused = write.result(timeout=20)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith(RETIRED)
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()
        admin.engine.close()


# Flag administration updates the flag row and then takes the durable audit chain.
# A command rechecks its grant inside its own transaction, and that access record
# takes the same chain, so the flag row must be locked first.
MARKERS = ["archive", "merge"]


def _access_events(bundle, since=()):
    """Authorization access records, read through the verified durable chain."""
    known = {event.event_id for event in since}
    return [event for event in bundle.audit_log.list_events()
            if event.event_type == "security.authorization" and event.event_id not in known]


def _move_case(admin, zone):
    """Another replica commits a new heat zone for the only retained case."""
    store = admin.assisted_intake_store
    with admin.engine.transaction():
        # A command that already holds the row must fail here, not hang.
        admin.engine.execute("SET LOCAL lock_timeout = '5s'")
        store.refresh(TENANT)
        with store.transaction():
            (row,) = store.intakes.values()
            row["scope"]["heat_zone_id"] = zone
            row["version"] += 1
            store.flush()


def _activate_with_audit(admin, source):
    """Flag administration's own transaction and lock order, for the activation it still refuses."""
    with admin.engine.transaction():
        _store_flag(admin.registry, source=source)
        admin.audit_log.record(AuditEvent(
            event_type="feature_flag.enable", actor="synthetic-admin", action="enable",
            resource=f"feature_flag:{KEY}", outcome="allow", correlation_id="synthetic-flag-change"))


def _disable(admin):
    admin.registry.execute(
        "disable", KEY, actor="synthetic-admin", correlation_id="synthetic-flag-change",
        audit_log=admin.audit_log, queue=admin.job_queue)


@pytest.fixture
def legacy_writer(request, monkeypatch):
    """One retained command and a flag administrator, each on its own PostgreSQL engine."""
    engines = []

    def build(action):
        if action in MARKERS:
            from shared.infrastructure.persistence.postgresql import PostgresEngine

            url = request.getfixturevalue("intake_blank_db").url()
            engines.extend(PostgresEngine(url, validate_schema=False) for _ in range(2))
            engine, other = engines
            engine.execute("CREATE SCHEMA audit")
            engine.execute("CREATE TABLE audit.audit_events (audit_event_id UUID PRIMARY KEY, "
                           "tenant_id UUID NOT NULL, event_sha256 TEXT NOT NULL, worm_object_uri TEXT)")
            resolver, registry, listings = _listing_resolver(engine, monkeypatch)
            source = listings.get_listing(SOURCE).source_id
            writer = SimpleNamespace(engine=engine, registry=registry, audit_log=DurableAuditLog(engine))
            admin_registry = DurableFeatureFlagRegistry(SqliteDocumentStore(other))
            admin = SimpleNamespace(engine=other, registry=admin_registry, audit_log=DurableAuditLog(other),
                                    job_queue=DurableJobQueue(other, flags=admin_registry))

            def authorize(row):
                # The route's own policy and access record, on the locked row.
                routes.authorize_intake_action(
                    Principal(subject_id=ACTOR, roles=frozenset({Role.SITE_REVIEWER}),
                              scope=Scope(tenant_id=TENANT)),
                    action, resource={**row, "tenantId": TENANT}, risk_acknowledged=True,
                    risk_summary="Synthetic local risk", audit_log=writer.audit_log)

            def send(key="synthetic-interleaved"):
                try:
                    result = _invoke(resolver, action, key=key, authorize_existing=authorize)
                except NetworkListingConflict as exc:
                    return 409, str(exc)
                except network_listings.NetworkListingWriteUnavailable as exc:
                    return 503, str(exc)
                return 200, result
        else:
            database = request.getfixturevalue("bridge_database")
            _as_reviewer(database)
            writer, admin = _bundle(database, monkeypatch), _bundle(database, monkeypatch)
            engines.extend((writer.engine, admin.engine))
            client, intake_id, source = _client(monkeypatch, writer), _ready_intake(writer), INTAKE_SOURCE
            writer = SimpleNamespace(engine=writer.engine, registry=writer.feature_flag_registry,
                                     audit_log=writer.audit_log)
            admin = SimpleNamespace(engine=admin.engine, registry=admin.feature_flag_registry,
                                    audit_log=admin.audit_log, job_queue=admin.job_queue)

            def send(key="synthetic-interleaved"):
                response = _command(client, action, intake_id, key=key)
                body = response.json()
                return response.status_code, body if response.status_code == 200 else body["detail"]
        # An activation that refuses this source is committed by the test itself.
        _store_flag(writer.registry, source="synthetic.other-source")
        return SimpleNamespace(send=send, source=source, writer=writer, admin=admin)

    try:
        yield build
    finally:
        for engine in engines:
            engine.close()


def _interleave(case, monkeypatch, change):
    """Run ``change`` once the command is about to lock the flag row, and let it take the row first."""
    at_flag, row_held = Event(), Event()
    read_flag, put_flag = case.writer.registry.is_enabled, case.admin.registry.store.compare_and_put

    def read_after_the_change_holds_the_row(*args, **kwargs):
        at_flag.set()
        assert row_held.wait(30), "Synthetic flag change coordination timed out"
        return read_flag(*args, **kwargs)

    def put_then_report(*args, **kwargs):
        stored = put_flag(*args, **kwargs)
        row_held.set()
        return stored

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(case.writer.registry, "is_enabled", read_after_the_change_holds_the_row)
        patch.setattr(case.admin.registry.store, "compare_and_put", put_then_report)
        try:
            write = pool.submit(case.send)
            assert at_flag.wait(30)
            changed = pool.submit(change)
            # Neither side may be aborted as a deadlock victim.
            changed.result(timeout=60)
            return write.result(timeout=60)
        finally:
            row_held.set()


@live
@pytest.mark.parametrize("action", ACTIONS + MARKERS)
def test_legacy_command_and_flag_disable_finish_when_they_interleave(legacy_writer, monkeypatch, action):
    case = legacy_writer(action)
    before, seen = _business_rows(case.writer.engine), _access_events(case.writer)
    version = case.admin.registry.read_versioned()[1]
    status, result = _interleave(case, monkeypatch, partial(_disable, case.admin))
    assert status == 200, result
    flags, current = case.admin.registry.read_versioned()
    assert not flags[KEY].enabled and current == version + 1
    assert len(case.writer.audit_log.list_events(correlation_id="synthetic-flag-change")) == 1
    # The Operator gate, the route's attempt, then the recheck under the locks.
    # The resolver alone serves the markers; merge authorizes both rows it writes.
    recorded = {"archive": 1, "merge": 2}.get(action, 3)
    assert [event.outcome for event in _access_events(case.writer, seen)] == ["allow"] * recorded
    changed = _business_rows(case.writer.engine)
    assert changed != before
    # The committed receipt, not a second write, answers the same key.
    assert case.send() == (200, result)


@live
@pytest.mark.parametrize("action", ACTIONS + MARKERS)
def test_legacy_command_is_refused_when_an_interleaved_activation_commits_first(
    legacy_writer, monkeypatch, action,
):
    case = legacy_writer(action)
    before, seen = _business_rows(case.writer.engine), _access_events(case.writer)
    status, detail = _interleave(case, monkeypatch, partial(_activate_with_audit, case.admin, case.source))
    assert status == 409 and detail.startswith(RETIRED), detail
    assert _business_rows(case.writer.engine) == before
    assert len(case.writer.audit_log.list_events(correlation_id="synthetic-flag-change")) == 1
    # Both records made before the transaction stay; the recheck rolls back with it.
    recorded = 0 if action in MARKERS else 2
    assert [event.outcome for event in _access_events(case.writer, seen)] == ["allow"] * recorded


@live
@pytest.mark.parametrize("action", ACTIONS + MARKERS)
def test_flag_activation_with_its_audit_completes_after_an_admitted_legacy_command(
    request, legacy_writer, monkeypatch, action,
):
    case = legacy_writer(action)
    admitted, release = Event(), Event()
    original = NetworkListingService._save_write

    def hold_before_commit(self, write, response):
        original(self, write, response)
        admitted.set()
        assert release.wait(60), "Synthetic writer coordination timed out"

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(NetworkListingService, "_save_write", hold_before_commit)
        try:
            write = pool.submit(case.send)
            assert admitted.wait(30)
            change = pool.submit(_activate_with_audit, case.admin, case.source)
            _wait_for_blocked_statement(request.getfixturevalue("intake_blank_db"), "UPDATE durable_documents SET data")
            assert not change.done() and not write.done()
        finally:
            release.set()
        assert write.result(timeout=60)[0] == 200
        change.result(timeout=60)
    assert case.admin.registry.read_versioned()[0][KEY].enabled
    assert len(case.writer.audit_log.list_events(correlation_id="synthetic-flag-change")) == 1
    before = _business_rows(case.writer.engine)
    status, detail = case.send("synthetic-after-activation")
    assert status == 409, detail
    assert _business_rows(case.writer.engine) == before


@live
@pytest.mark.parametrize("policy", ["inactive", "active", "corrupt"])
@pytest.mark.parametrize("action", ACTIONS)
def test_grant_lost_before_the_locks_gets_the_same_denial_whatever_the_flag_says(
    bridge_database, monkeypatch, action, policy,
):
    _as_reviewer(bridge_database)
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    pending = []

    class MovesCaseAfterTheRouteRecord(DurableAuditLog):
        def record(self, event):
            recorded = super().record(event)
            if pending and event.resource.startswith("intake/"):
                pending.pop()()
            return recorded

    try:
        intake_id = _ready_intake(bundle)
        _move_case(admin, "synthetic-original-zone")
        client = _client(monkeypatch, replace(bundle, audit_log=MovesCaseAfterTheRouteRecord(bundle.engine)))
        client.headers["x-heat-zone-ids"] = "synthetic-original-zone"
        if policy == "active":
            _store_flag(bundle.feature_flag_registry)
        elif policy == "corrupt":
            bundle.feature_flag_registry.store.put(COLLECTION, DOCUMENT, {"schema_version": 1, "flags": {}})
        seen = _access_events(bundle)
        pending.append(partial(_move_case, admin, "synthetic-moved-zone"))
        denied = _command(client, action, intake_id)
        assert not pending
        assert (denied.status_code, denied.json()) == (403, {"detail": "SCOPE_DENIED"})
        # The gate, the attempt, and the recheck's denial recorded after the rollback.
        assert [event.outcome for event in _access_events(bundle, seen)] == ["allow", "allow", "deny"]
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        (row,) = store.intakes.values()
        assert row["scope"]["heat_zone_id"] == "synthetic-moved-zone" and row["state"] == "READY"
        assert not store.promotions
    finally:
        bundle.engine.close()
        admin.engine.close()


# Refusals decided inside the command's own transaction, through the Operator HTTP
# routes. The route has already checked and recorded the grant; what the command finds
# later must refuse it without leaving any business write, and must stay on record.
COMMANDS = ACTIONS + MARKERS
ORIGINAL_ZONE, MOVED_ZONE = "synthetic-original-zone", "synthetic-moved-zone"
STORE_UNAVAILABLE = "FEATURE_FLAG_STORE_UNAVAILABLE"


# These two decide their grant once, before the transaction.
SINGLE_CHECK = ["convert", "adopt"]


def _single_check_case(bundle, monkeypatch, action, *, audit_log=None, **flags):
    """A Listing conversion, or a new geocode for the Candidate an earlier adoption created."""
    composed = replace(bundle, audit_log=audit_log(bundle.engine)) if audit_log else bundle
    address = "新北市新莊區興德路100號"
    point = {"latitude": 25.036, "longitude": 121.45, "precision": "rooftop"}
    monkeypatch.setattr(routes, "approved_geocode_provider", lambda: lambda *_: {"results": [{
        **point, "confidence": 0.96, "provider_id": "geocode.primary_api",
        "provider_request_id": "synthetic-geocode-1", "admin_city": "新北市", "admin_district": "新莊區"}]})
    client = TestClient(_client(monkeypatch, composed, **flags).app, raise_server_exceptions=False)
    if action == "convert":
        listings = bundle.listing_repository_for_tenant(TENANT)
        for row in _service().export_state()["listings"]:
            listings.save_listing(*_service()._dict_to_listing(row))
            bundle.operator_intake_repository_for_tenant(TENANT).save_listing_metadata(row["id"], row)
        listing_id, path = SOURCE, f"/listings/{SOURCE}/convert"
        body = {"riskSummary": "Synthetic local risk", "riskAcknowledged": True}
    else:
        path = "/geocode/adopt"
        body = {"action": "candidate_selected", "addressRaw": address, "heatZoneId": "HZ-SYNTHETIC",
                "riskSummary": "Synthetic local risk",
                "selected": {**point, "provider": "geocode.primary_api", "providerRequestId": "synthetic-geocode-1"}}
        for step, payload in (("search", {"address": address}), ("adopt", body)):
            prepared = client.post(f"{BASE}/geocode/{step}", json=payload,
                                   headers=_headers(key=f"synthetic-geocode-{step}"))
            assert prepared.status_code == 200, prepared.text
        listing_id = prepared.json()["listing"]["id"]
        body["candidateId"] = prepared.json()["candidate"]["id"]

    def send(key="synthetic-refused-in-transaction"):
        return client.post(f"{BASE}{path}", json=body, headers=_headers(key=key))

    return SimpleNamespace(send=send, client=client, resource=f"listing/{listing_id}", audit_log=composed.audit_log)


@pytest.fixture
def operator_case(bridge_database, monkeypatch):
    """One Operator command over HTTP, with another replica that can move its grant."""
    _as_reviewer(bridge_database)
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)

    def build(action, *, audit_log=None, **flags):
        if action in SINGLE_CHECK:
            return _single_check_case(bundle, monkeypatch, action, audit_log=audit_log, **flags)
        if action in MARKERS:
            rows = {row["id"]: row for row in _service().export_state()["listings"]}
            listings = bundle.listing_repository_for_tenant(TENANT)
            for row in rows.values():
                row["heatZoneId"] = ORIGINAL_ZONE
                listings.save_listing(*_service()._dict_to_listing(row))
                bundle.operator_intake_repository_for_tenant(TENANT).save_listing_metadata(row["id"], row)
            # Merge authorizes the source first, so only its second check is refused.
            moved = TARGET if action == "merge" else SOURCE
            path, resource = f"/listings/{SOURCE}/{action}", f"listing/{moved}"
            body = {"reason": "Synthetic governed reason"}
            if action == "merge":
                body.update(targetListingId=TARGET, targetIfMatch='W/"11"',
                            riskSummary="Synthetic local risk", riskAcknowledged=True)

            def move_grant():
                admin.operator_intake_repository_for_tenant(TENANT).save_listing_metadata(
                    moved, {**rows[moved], "heatZoneId": MOVED_ZONE})
        else:
            intake_id = _ready_intake(bundle)
            _move_case(admin, ORIGINAL_ZONE)
            resource, move_grant = f"intake/{intake_id}", partial(_move_case, admin, MOVED_ZONE)
        composed = replace(bundle, audit_log=audit_log(bundle.engine)) if audit_log else bundle
        client = TestClient(_client(monkeypatch, composed, **flags).app, raise_server_exceptions=False)
        client.headers["x-heat-zone-ids"] = ORIGINAL_ZONE

        def send(key="synthetic-refused-in-transaction"):
            if action in MARKERS:
                return client.post(f"{BASE}{path}", json=body, headers={**_headers(key=key), "If-Match": 'W/"7"'})
            return _command(client, action, intake_id, key=key, version=3)  # Recording the zone added one.

        return SimpleNamespace(send=send, client=client, resource=resource, move_grant=move_grant,
                               audit_log=composed.audit_log)

    try:
        yield SimpleNamespace(build=build, bundle=bundle, admin=admin)
    finally:
        bundle.engine.close()
        admin.engine.close()


def _in_transaction(engine):
    return getattr(engine._local, "connection", None) is not None


def _before_the_transaction(monkeypatch, change):
    """Run ``change`` after the route's own check and before the command takes any lock."""
    pending, original = [change], DurableTenantServiceResolver._mutation_transaction

    @contextmanager
    def changed_first(self, tenant_id, method_name):
        if pending and method_name in self._mutating_methods:
            pending.pop()()
        with original(self, tenant_id, method_name):
            yield

    monkeypatch.setattr(DurableTenantServiceResolver, "_mutation_transaction", changed_first)
    return pending


def _fail_flag_read(monkeypatch, bundle, *, read):
    """PostgreSQL itself rejects the command's n-th flag read and aborts its transaction."""
    store, reads = bundle.feature_flag_registry.store, []
    original = store.get_versioned

    def rejected(collection, *args, **kwargs):
        if collection == COLLECTION and _in_transaction(bundle.engine):
            reads.append(collection)
            if len(reads) == read:
                bundle.engine.query_one("SELECT 1 / 0")
        return original(collection, *args, **kwargs)

    monkeypatch.setattr(store, "get_versioned", rejected)
    return reads


@live
@pytest.mark.parametrize("action", COMMANDS)
def test_grant_lost_after_the_route_check_is_denied_and_recorded_once(operator_case, monkeypatch, action):
    bundle = operator_case.bundle
    case = operator_case.build(action, audit_log=ObservesDenials)
    snapshot, seen = {}, _access_events(bundle)

    def lose_the_grant():
        case.move_grant()
        snapshot["rows"] = _business_rows(bundle.engine)

    pending = _before_the_transaction(monkeypatch, lose_the_grant)
    denied = case.send()
    events = _access_events(bundle, seen)
    print(action, denied.status_code, denied.text, [(event.outcome, event.resource) for event in events])
    assert not pending
    assert (denied.status_code, denied.json()) == (403, {"detail": "SCOPE_DENIED"})
    assert _business_rows(bundle.engine) == snapshot["rows"]
    (denial,) = [event for event in events if event.outcome == "deny"]
    assert (denial.resource, denial.metadata["reason"]) == (case.resource, "SCOPE_DENIED")
    assert events[-1] == denial and denial.actor in {MANAGER, APPROVER}
    # The command's locks, including the audit chain, are released before this write.
    assert case.audit_log.open_transactions == [False]
    assert bundle.audit_log.verify_chain().ok


@live
@pytest.mark.parametrize("read", [1, 2], ids=["lock", "check"])
@pytest.mark.parametrize("action", COMMANDS)
def test_sql_error_while_reading_the_flag_is_unavailable_and_recorded_once(
    operator_case, monkeypatch, action, read,
):
    bundle, case = operator_case.bundle, operator_case.build(action)
    before, seen = _business_rows(bundle.engine), _access_events(bundle)
    with monkeypatch.context() as patch:
        reads = _fail_flag_read(patch, bundle, read=read)
        refused = case.send()
    events = _access_events(bundle, seen)
    print(action, read, refused.status_code, refused.text, [(event.outcome, event.resource) for event in events])
    assert len(reads) == read
    assert (refused.status_code, refused.json()) == (503, {"detail": STORE_UNAVAILABLE})
    assert _business_rows(bundle.engine) == before
    (denial,) = [event for event in events if event.outcome == "deny"]
    assert (denial.metadata["reason"], denial.metadata["policy_id"]) == (STORE_UNAVAILABLE, "intake_feature_flag")
    # No receipt was reserved: the same key works once the store is readable again.
    accepted = case.send()
    assert accepted.status_code == 200, accepted.text


@live
def test_flag_row_lock_timeout_is_unavailable_and_recorded_once(operator_case, monkeypatch):
    """The same refusal when the flag statement itself fails, not a statement beside it."""
    bundle, admin, case = operator_case.bundle, operator_case.admin, operator_case.build("correct")
    before, seen = _business_rows(bundle.engine), _access_events(bundle)
    store = bundle.feature_flag_registry.store
    original = store.get_versioned

    def impatient(collection, *args, **kwargs):
        if collection == COLLECTION and _in_transaction(bundle.engine):
            bundle.engine.execute("SET LOCAL lock_timeout = '200ms'")
        return original(collection, *args, **kwargs)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(store, "get_versioned", impatient)
        with admin.engine.transaction():
            _store_flag(admin.feature_flag_registry, source="synthetic.other-source")
            refused = pool.submit(case.send).result(timeout=30)
    assert (refused.status_code, refused.json()) == (503, {"detail": STORE_UNAVAILABLE})
    assert _business_rows(bundle.engine) == before
    assert [event.outcome for event in _access_events(bundle, seen)] == ["allow", "allow", "deny"]


@live
@pytest.mark.parametrize("action", ["correct", "archive"])
def test_lost_grant_stays_the_answer_when_the_flag_read_also_fails(operator_case, monkeypatch, action):
    bundle, case = operator_case.bundle, operator_case.build(action)
    seen = _access_events(bundle)
    _before_the_transaction(monkeypatch, case.move_grant)
    _fail_flag_read(monkeypatch, bundle, read=1)
    denied = case.send()
    assert (denied.status_code, denied.json()) == (403, {"detail": "SCOPE_DENIED"})
    assert [event.metadata["reason"] for event in _access_events(bundle, seen)
            if event.outcome == "deny"] == ["SCOPE_DENIED"]


@live
@pytest.mark.parametrize("cause", ["grant", "flag", "owner"])
@pytest.mark.parametrize("action", ["correct", "merge"])
def test_unwritable_denial_record_keeps_the_refusal_and_is_logged(
    operator_case, monkeypatch, caplog, action, cause,
):
    bundle, case = operator_case.bundle, operator_case.build(action, audit_log=RejectsDenials)
    seen, snapshot = _access_events(bundle), {}

    def change():
        if cause == "grant":
            case.move_grant()
        elif cause == "owner":
            _break_flag_owner(bundle, "uninitialized")
        snapshot["rows"] = _business_rows(bundle.engine)

    _before_the_transaction(monkeypatch, change)
    if cause == "flag":
        _fail_flag_read(monkeypatch, bundle, read=1)
    refused = case.send()
    expected = {"grant": (403, "SCOPE_DENIED"), "flag": (503, STORE_UNAVAILABLE), "owner": (503, UNAVAILABLE)}[cause]
    assert (refused.status_code, refused.json()["detail"]) == expected
    assert _business_rows(bundle.engine) == snapshot["rows"]
    assert "deny" not in [event.outcome for event in _access_events(bundle, seen)]
    (logged,) = [row for row in caplog.records if "denial audit failed" in row.getMessage()]
    assert logged.levelname == "ERROR" and logged.exc_info and expected[1] in logged.getMessage()


def _refused_and_recorded_once(bundle, audit_log, seen, resource):
    """The grant was given, so the unreadable policy is the only denial, written after the rollback."""
    events = _access_events(bundle, seen)
    print([(event.outcome, event.resource, event.metadata["reason"]) for event in events])
    (denial,) = [event for event in events if event.outcome == "deny"]
    assert events[-1] == denial and denial.resource == resource
    assert (denial.metadata["reason"], denial.metadata["policy_id"]) == (UNAVAILABLE, "intake_feature_flag")
    assert denial.metadata["tenant_id"] == TENANT and denial.actor in {MANAGER, APPROVER, OWNER}
    assert audit_log.open_transactions == [False]
    assert bundle.audit_log.verify_chain().ok
    return denial


@live
@pytest.mark.parametrize("action,fault", [
    *((action, fault) for action in COMMANDS + SINGLE_CHECK for fault in FAULTS),
    # The other commands decide their grant again after a rejected read; see above.
    *((action, "rejected") for action in SINGLE_CHECK),
])
def test_unusable_flag_owner_refusal_is_recorded_once(operator_case, monkeypatch, action, fault):
    bundle = operator_case.bundle
    case = operator_case.build(
        action, audit_log=ObservesDenials, **({"feature_flags": None} if fault == "missing" else {}))
    _break_flag_owner(bundle, fault, monkeypatch)
    before, seen = _business_rows(bundle.engine), _access_events(bundle)
    refused = case.send()
    print(action, fault, refused.status_code, refused.text)
    assert (refused.status_code, refused.json()) == (503, {"detail": UNAVAILABLE})
    assert _business_rows(bundle.engine) == before
    # A merge is refused for the Listing the command names, not for its target.
    resource = f"listing/{SOURCE}" if action == "merge" else case.resource
    _refused_and_recorded_once(bundle, case.audit_log, seen, resource)


@live
@pytest.mark.parametrize("action", COMMANDS)
def test_allowed_record_commits_with_the_business_write(operator_case, monkeypatch, action):
    bundle, admin, case = operator_case.bundle, operator_case.admin, operator_case.build(action)
    seen, uncommitted = _access_events(bundle), []
    original = NetworkListingService._save_write

    def observe(self, write, response):
        original(self, write, response)
        # The command sees its own record; another connection does not see it yet.
        uncommitted.append(len(_access_events(bundle, seen)) - len(_access_events(admin, seen)))

    with monkeypatch.context() as patch:
        patch.setattr(NetworkListingService, "_save_write", observe)
        accepted = case.send()
    assert accepted.status_code == 200, accepted.text
    assert uncommitted == [2 if action == "merge" else 1]
    events = _access_events(admin, seen)
    assert {event.outcome for event in events} == {"allow"}
    assert bundle.audit_log.verify_chain().ok


@live
def test_denied_submission_replay_is_recorded_once(operator_case, monkeypatch):
    """The replay of a retired submission makes its only resource check in the transaction."""
    bundle, case = operator_case.bundle, operator_case.build("archive")
    url = "https://rent.591.com.tw/synthetic-replay"
    record = _seed_historical_submission(bundle, url, heat_zone_id=ORIGINAL_ZONE)
    _move_case(operator_case.admin, MOVED_ZONE)
    before, seen = _business_rows(bundle.engine), _access_events(bundle)
    denied = case.client.post(f"{BASE}/intake/submit", headers=_headers(),
                              json={"url": url, "heatZoneId": ORIGINAL_ZONE})
    assert (denied.status_code, denied.json()) == (403, {"detail": "SCOPE_DENIED"}), denied.text
    assert _business_rows(bundle.engine) == before
    (denial,) = [event for event in _access_events(bundle, seen) if event.outcome == "deny"]
    assert denial.resource == f"intake/{record['id']}"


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
        rows = _business_rows(bundle.engine)
        refused = _command(_client(monkeypatch, bundle), "retry", record["id"])
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED)
        assert _business_rows(bundle.engine) == rows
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


# Legacy Listing rows: the same writer, the same tenant/source unit.


def _listing_resolver(engine, monkeypatch, *, seed=True, **flags):
    registry = DurableFeatureFlagRegistry(SqliteDocumentStore(engine))
    registry.initialize_defaults()
    queue = DurableJobQueue(engine, flags=registry)
    with monkeypatch.context() as patch:
        patch.setattr(f"{__name__}.create_operator_router", partial(
            create_operator_router, job_queue=queue, **(flags or {"feature_flags": registry})))
        resolver, listings, _ = _wired_resolver(engine, monkeypatch, seed=seed)
    return resolver, registry, listings


@pytest.mark.parametrize("action", ["archive", "merge"])
def test_active_flag_refuses_legacy_listing_marker_before_any_write(listing_engine, monkeypatch, action):
    resolver, registry, listings = _listing_resolver(listing_engine, monkeypatch)
    # Merge writes both rows, so the target's source alone also refuses it.
    row = listings.get_listing(TARGET if action == "merge" else SOURCE)
    _store_flag(registry, source=row.source_id)
    before = _business_rows(listing_engine)
    with pytest.raises(NetworkListingConflict, match=RETIRED):
        _invoke(resolver, action)
    assert _business_rows(listing_engine) == before
    _store_flag(registry, source="synthetic.other-source")
    assert _invoke(resolver, action)["auditEvent"]["action"] == f"listing.{action}"


def test_active_flag_refuses_convert_before_any_write(listing_engine, monkeypatch):
    resolver, registry, listings = _listing_resolver(listing_engine, monkeypatch)
    _store_flag(registry, source=listings.get_listing(SOURCE).source_id)
    before = _business_rows(listing_engine)
    with pytest.raises(NetworkListingConflict, match=RETIRED):
        resolver._invoke(
            TENANT, "convert_listing", listing_id=SOURCE, actor_role_id="site_reviewer",
            actor_name=APPROVER, idempotency_key="synthetic-fence-convert", correlation_id=str(uuid4()),
        )
    assert _business_rows(listing_engine) == before


def test_composition_that_never_passes_a_flag_owner_is_not_wired(listing_engine, monkeypatch):
    """handlers.py and main.py build the service this way until their own card."""
    resolver, registry, listings = _listing_resolver(listing_engine, monkeypatch)
    source = listings.get_listing(SOURCE).source_id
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


# --- V1 workflow commands: the same check, on the same retained cases ---------
#
# ``apps/api/app/routes/listings.py`` writes these cases without going through
# NetworkListingService commands. Every row below is synthetic, as above.

HOLD = "Synthetic approved hold"
LONG_REASON = "Synthetic governed identity reason"
V1_COMMANDS = [
    "correct", "correct-identity", "assign", "claim", "transfer", "complete", "pause", "resume", "cancel",
    "quarantine", "reopen-failed", "reopen-quarantine", "review-identity", "reverse-identity", "retry-job",
    "request-promotion", "review-promotion",
]
# These record no Intake, Listing or source, so no source binding can match them.
V1_SOURCELESS = ["submit-batch", "commit-xlsx", "decide-match", "merge", "split", "unmerge"]


def _v1_client(bundle, *, audit_log=None, **state):
    """The V1 router with the same-engine durable audit log that main.py gives it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(workflow.listings, "create_assisted_intake_router", partial(
            workflow.listings.create_assisted_intake_router, audit_log=audit_log or bundle.audit_log))
        client = workflow._client(bundle)
    client.app.state.persistence_bundle = bundle
    client.app.state.operator_intake_repository = bundle.operator_intake_repository
    client.app.state.feature_flag_registry = bundle.feature_flag_registry
    for name, value in state.items():
        setattr(client.app.state, name, value)
    return client


def _v1_headers(actor, key, version):
    roles = {APPROVER: "data_owner,site_reviewer,expansion_user"}.get(actor)
    return {**_headers(actor, key=key), "If-Match": f'W/"{version}"', **({"x-roles": roles} if roles else {})}


def _recorded_source(bundle):
    """The source stored on the one prepared Intake; the promotion fixture records its own."""
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    (row,) = store.intakes.values()
    return row["source_id"]


def _v1_command(database, bundle, client, monkeypatch, command):
    """Prepare one retained case and return the pending command as a callable."""
    if command.endswith("promotion"):
        return _v1_promotion_command(database, bundle, client, monkeypatch, command)
    if command in V1_SOURCELESS:
        return _v1_sourceless_command(client, command)
    record = _seed_historical_submission(bundle, f"https://rent.591.com.tw/synthetic-v1-{command}")
    intake_id, store = record["id"], bundle.assisted_intake_store

    def edit(state, **extra):
        store.refresh(TENANT)
        with store.transaction():
            row = store.intakes[intake_id]
            row.update({"state": state, "version": row["version"] + 1, **extra})
            store.flush()

    def call(method, path, version, actor=MANAGER, *, body, setup=None):
        def send(key=f"synthetic-v1-{command}", **changes):
            return client.request(method, f"/api/v1{path}", json={**body, **changes},
                                  headers=_v1_headers(actor, key, version))
        if setup is None:
            return send
        response = send(f"synthetic-v1-setup-{setup}")
        assert response.status_code in {200, 201}, response.text
        return response.json()

    risk = {"reason": "Synthetic governed reason", "risk_acknowledged": True}
    correction = {**risk, "field_path": "floor", "corrected_value": "2F"}
    identity = {**risk, "field_path": "address_raw", "corrected_value": "Synthetic corrected address"}
    if command == "correct":
        return call("POST", f"/intakes/{intake_id}/corrections", 1, body=correction)
    if command == "correct-identity":
        edit("NEEDS_REVIEW")
        return call("POST", f"/intakes/{intake_id}/corrections", 2, body=identity)
    if command == "cancel":
        return call("POST", f"/intakes/{intake_id}/actions/cancel", 1, body={"reason": "Synthetic cancel"})
    if command == "quarantine":
        edit("NEEDS_REVIEW")
        return call("POST", f"/intakes/{intake_id}/actions/quarantine", 2, body=risk)
    if command == "reopen-quarantine":
        edit("QUARANTINED")
        return call("POST", f"/intakes/{intake_id}/actions/reopen", 2, body=risk)
    if command in {"reopen-failed", "retry-job"}:
        job_id = str(uuid4())
        edit("FAILED", job_id=job_id)
        with store.transaction():
            store.jobs[job_id] = {
                "job_id": job_id, "intake_id": intake_id, "tenant_id": TENANT, "status": "FAILED",
                "delivery_state": "DEAD_LETTER", "checkpoint": "PARSING", "attempt": 1, "version": 1,
                "correlation_id": str(uuid4()),
            }
            store.flush()
        if command == "retry-job":
            return call("POST", f"/jobs/{job_id}/retry", 1, body={**risk, "checkpoint": "PARSING"})
        return call("POST", f"/intakes/{intake_id}/actions/reopen", 2, body=risk)
    if command == "review-identity":
        edit("NEEDS_REVIEW")
        proposed = call("POST", f"/intakes/{intake_id}/corrections", 2, body=identity, setup="propose")
        return call("POST", f"/identity-decisions/{proposed['correction_id']}/actions/review", 1, APPROVER,
                    body={**risk, "decision": "APPROVE"})
    if command == "reverse-identity":
        decision_id = str(uuid4())
        store.refresh(TENANT)
        with store.transaction():
            store.decisions[decision_id] = {
                "decision_id": decision_id, "status": "EXECUTED", "intake_id": intake_id, "tenant_id": TENANT,
                "resource_versions": {}, "job_id": None, "audit_event_id": str(uuid4()),
                "correlation_id": str(uuid4()), "version": 1, "proposer": MANAGER,
            }
            store.flush()
        return call("POST", f"/identity-decisions/{decision_id}/actions/reverse", 1, APPROVER, body=risk)

    store.refresh(TENANT)
    row = store.intakes[intake_id]
    assignment_id, sla_id = row["assignment_id"], row["sla_instance_id"]
    due_at = store.assignments[assignment_id]["due_at"]
    if command in {"pause", "resume"}:
        pause = {"body": {"reason": HOLD, "expected_resume_at": "2026-10-13T03:00:00Z"}}
        path = f"/sla-instances/{sla_id}/actions/"
        if command == "pause":
            return call("POST", path + "pause", 1, **pause)
        paused = call("POST", path + "pause", 1, **pause, setup="pause")
        frozen = datetime(2026, 10, 13, 2, tzinfo=UTC)
        monkeypatch.setattr(workflow.listings, "datetime", type("LaterClock", (datetime,), {
            "now": classmethod(lambda cls, tz=None: frozen.astimezone(tz or UTC))}))
        return call("POST", path + "resume", paused["version"], body={"reason": "Synthetic resume"})
    assign = {"body": {"owner_subject_id": OWNER, "owner_role": "expansion-staff", "due_at": due_at,
                       "reason": "Synthetic assignment"}}
    if command == "assign":
        return call("PUT", f"/intakes/{intake_id}/assignment", 1, **assign)
    assigned = call("PUT", f"/intakes/{intake_id}/assignment", 1, **assign, setup="assign")
    path = f"/assignments/{assignment_id}/actions/"
    claim = {"body": {"reason": "Synthetic claim"}}
    if command == "claim":
        return call("POST", path + "claim", assigned["version"], OWNER, **claim)
    if command == "transfer":
        return call("POST", path + "transfer", assigned["version"], OWNER, body={
            "target_owner_subject_id": MANAGER, "target_owner_role": "site-reviewer",
            "handoff_note": "Synthetic verified handoff", "due_at": due_at, "reason": "Synthetic transfer",
        })
    assert command == "complete"
    claimed = call("POST", path + "claim", assigned["version"], OWNER, **claim, setup="claim")
    store.refresh(TENANT)
    call("POST", f"/intakes/{intake_id}/actions/cancel", store.intakes[intake_id]["version"],
         body={"reason": "Synthetic cancel"}, setup="cancel")
    return call("POST", path + "complete", claimed["version"], OWNER, body={"reason": "Synthetic completion"})


def _v1_promotion_command(database, bundle, client, monkeypatch, command):
    from tests.integration import test_operator_intake_promotion_postgresql as promotion

    promotion.synthetic_score_signing_key.__wrapped__(monkeypatch)
    record, _ = promotion._ready_admitted_intake(database, bundle, client)
    if command == "request-promotion":
        return lambda key="synthetic-v1-promote-request": promotion._request(client, record, key=key)
    requested = promotion._request(client, record)
    assert requested.status_code == 202, requested.text
    return lambda key="synthetic-v1-promote-review": promotion._review(client, requested.json(), key=key)


def _v1_sourceless_command(client, command):
    listing_id, other_id, case_id = str(uuid4()), str(uuid4()), str(uuid4())
    partition = {"target_property_id": None, "source_identity_edge_ids": [str(uuid4())]}
    risk = {"reason": LONG_REASON, "risk_acknowledged": True}
    path, body = {
        # The submitted source stays a claim; it is never the row's recorded source.
        "submit-batch": ("/intake-batches", {
            "batch_id": str(uuid4()), "method": "MANUAL", "scope": {"tenant_id": TENANT},
            "rows": [{"address_raw": "Synthetic batch address", "source_id": INTAKE_SOURCE}]}),
        "commit-xlsx": ("/intake-batches/xlsx/commit", {
            "batch_id": str(uuid4()), "scope": {"tenant_id": TENANT},
            "rows": [{"address_raw": "Synthetic sheet address", "source_id": INTAKE_SOURCE, "_row_index": 2}]}),
        "decide-match": (f"/match-cases/{case_id}/decisions", {**risk, "decision_type": "CREATE"}),
        "merge": ("/identity/merge", {**risk, "source_property_ids": [listing_id], "target_property_id": other_id}),
        "split": ("/identity/split", {**risk, "source_property_id": listing_id, "partitions": [partition, partition]}),
        "unmerge": ("/identity/unmerge", {
            **risk, "original_decision_id": other_id, "replacement_edges": [partition]}),
    }[command]
    def send(key=f"synthetic-v1-{command}"):
        return client.post(f"/api/v1{path}", json=body, headers=_v1_headers(APPROVER, key, 1))

    send.target = {"decide-match": f"match_case/{case_id}", "merge": f"property/{other_id}",
                   "split": f"property/{listing_id}", "unmerge": f"identity_decision/{other_id}",
                   }.get(command, "listing_collection")
    return send


@live
@pytest.mark.parametrize("command", V1_COMMANDS)
def test_active_flag_refuses_v1_command_before_any_write_and_other_source_still_works(
    bridge_database, monkeypatch, command,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        send = _v1_command(bridge_database, bundle, _v1_client(bundle), monkeypatch, command)
        source = _recorded_source(bundle)
        _store_flag(bundle.feature_flag_registry, source=source)
        before = _business_rows(bundle.engine)
        refused = send()
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith(RETIRED)
        assert not any(secret in refused.text for secret in (KEY, source, "flag", "synthetic-owner"))
        assert _business_rows(bundle.engine) == before
        # No receipt was reserved: the same key succeeds once this unit is not cut over.
        _store_flag(bundle.feature_flag_registry, source="synthetic.other-source")
        accepted = send()
        assert accepted.status_code < 300, accepted.text
        changed = _business_rows(bundle.engine)
        assert changed != before
        # That completed command keeps its receipt after the source moves.
        _store_flag(bundle.feature_flag_registry, source=source)
        replayed = send()
        assert replayed.status_code < 300 and replayed.json() == accepted.json(), replayed.text
        assert _business_rows(bundle.engine) == changed
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("command", V1_SOURCELESS)
def test_v1_command_without_a_recorded_source_follows_the_null_source_rule(
    bridge_database, monkeypatch, command,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        send = _v1_command(bridge_database, bundle, _v1_client(bundle), monkeypatch, command)
        _store_flag(bundle.feature_flag_registry)
        accepted = send()
        # A submitted source claim never selects a binding, in either direction.
        assert accepted.status_code < 300, accepted.text
        bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ?", (COLLECTION,))
        before = _business_rows(bundle.engine)
        refused = send("synthetic-v1-unreadable-owner")
        assert refused.status_code == 503 and refused.json()["detail"] == UNAVAILABLE, refused.text
        assert send().json() == accepted.json()  # The receipt needs no rollout policy.
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("state", list(INACTIVE))
def test_inactive_flag_states_keep_the_v1_result(bridge_database, monkeypatch, state):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        send = _v1_command(bridge_database, bundle, _v1_client(bundle), monkeypatch, "cancel")
        if INACTIVE[state] is not None:
            _store_flag(bundle.feature_flag_registry, **INACTIVE[state])
        response = send()
        assert response.status_code == 200, response.text
        assert response.json()["to_state"] == "CANCELLED" and response.json()["version_after"] == 2
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        assert [audit["action"] for audit in store.workflow_audits.values()][-1:] == ["intake.cancel"]
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("fault", ["missing", "declared-unavailable", "other-engine", "corrupt", "uninitialized"])
def test_unusable_flag_owner_refuses_v1_command_as_unavailable(bridge_database, monkeypatch, fault):
    bundle = _bundle(bridge_database, monkeypatch)
    replica = _bundle(bridge_database, monkeypatch) if fault == "other-engine" else None
    try:
        owner = {"missing": None, "declared-unavailable": UnavailableFeatureFlagRegistry(),
                 "other-engine": getattr(replica, "feature_flag_registry", None),
                 }.get(fault, bundle.feature_flag_registry)
        client = _v1_client(bundle, feature_flag_registry=owner)
        send = _v1_command(bridge_database, bundle, client, monkeypatch, "quarantine")
        store = bundle.feature_flag_registry.store
        if fault == "corrupt":
            store.put(COLLECTION, DOCUMENT, {"schema_version": 1, "flags": {KEY: {"enabled": False}}})
        elif fault == "uninitialized":
            bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ?", (COLLECTION,))
        before = _business_rows(bundle.engine)
        response = send()
        assert response.status_code == 503, response.text
        assert response.json()["detail"] == UNAVAILABLE
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()
        if replica is not None:
            replica.engine.close()


@live
@pytest.mark.parametrize("command,fault", [
    *((command, "uninitialized") for command in V1_COMMANDS + V1_SOURCELESS),
    # One command that owns its transaction, and the three that load their case in a longer one.
    *((command, fault) for command in ("quarantine", "request-promotion", "review-promotion", "retry-job")
      for fault in ("missing", "corrupt", "rejected")),
])
def test_v1_unusable_flag_owner_refusal_is_recorded_once(bridge_database, monkeypatch, command, fault):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        audit_log = ObservesDenials(bundle.engine)
        client = _v1_client(bundle, audit_log=audit_log)
        send = _v1_command(bridge_database, bundle, client, monkeypatch, command)
        if fault == "missing":
            client.app.state.feature_flag_registry = None
        _break_flag_owner(bundle, fault, monkeypatch)
        before, seen = _business_rows(bundle.engine), _access_events(bundle)
        refused = send()
        print(command, fault, refused.status_code, refused.text)
        assert (refused.status_code, refused.json()["detail"]) == (503, UNAVAILABLE)
        assert _business_rows(bundle.engine) == before
        if command in V1_COMMANDS:
            (intake_id,) = bundle.assisted_intake_store.intakes
            resource = f"intake/{intake_id}"
        else:
            # A proposal names what it asks to change; a new batch has no identifier yet.
            resource = send.target
        denial = _refused_and_recorded_once(bundle, audit_log, seen, resource)
        if command in V1_SOURCELESS:
            assert {event.resource for event in _access_events(bundle, seen)} == {resource}
        assert denial.action == ("create" if command in {"submit-batch", "commit-xlsx"} else "update")
    finally:
        bundle.engine.close()


@live
def test_v1_approval_also_refuses_when_only_the_target_listing_source_moved(bridge_database, monkeypatch):
    """Approval rewrites the Listing, as an Operator revise decision does; a rejection does not."""
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        send = _v1_command(bridge_database, bundle, _v1_client(bundle), monkeypatch, "review-promotion")
        listing = bundle.listing_repository_for_tenant(TENANT).list_listings()[0]
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        with store.transaction():
            (row,) = store.intakes.values()
            row.update({"source_id": INTAKE_SOURCE, "version": row["version"] + 1})
            store.flush()
        assert listing.source_id != INTAKE_SOURCE
        _store_flag(bundle.feature_flag_registry, source=listing.source_id)
        before = _business_rows(bundle.engine)
        refused = send()
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
def test_v1_promotion_request_reads_the_source_of_a_pre_bridge_operator_document(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client, intake_id = _v1_client(bundle), str(uuid4())
        bundle.operator_intake_repository_for_tenant(TENANT).save_intake({
            "id": intake_id, "tenantId": TENANT, "stage": "READY", "version": 1, "sourceId": INTAKE_SOURCE,
            "submittedBy": MANAGER, "submitter": MANAGER, "matchResult": None, "auditEvents": [],
        })

        def request():
            return client.post(f"/api/v1/intakes/{intake_id}/promotion-requests", json={
                "target_format_code": "FORMAT-B", "reason": "Synthetic legacy request",
                "gate_snapshot_sha256": "a" * 64, "risk_acknowledged": True,
            }, headers=_v1_headers(MANAGER, "synthetic-v1-legacy-document", 1))

        before = _business_rows(bundle.engine)
        unfenced = request()
        _store_flag(bundle.feature_flag_registry)
        refused = request()
        # Without the flag this unmatched row reaches, and fails, the original gate.
        assert unfenced.status_code in {409, 422} and RETIRED not in unfenced.text
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
def test_v1_score_retry_of_a_retained_case_is_refused(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _v1_client(bundle)
        reviewed = _v1_command(bridge_database, bundle, client, monkeypatch, "review-promotion")()
        assert reviewed.status_code == 200, reviewed.text
        job_id = reviewed.json()["site_score_job_id"]

        def retry(key):
            return client.post(f"/api/v1/jobs/{job_id}/retry", json={
                "checkpoint": "SCORE_QUEUED", "reason": "Synthetic score retry", "risk_acknowledged": True,
            }, headers=_v1_headers(MANAGER, key, 1))

        before = _business_rows(bundle.engine)
        unfenced = retry("synthetic-v1-score-retry")
        _store_flag(bundle.feature_flag_registry, source=_recorded_source(bundle))
        refused = retry("synthetic-v1-score-retry")
        # A queued job is not retryable anyway; the cutover refusal comes first.
        assert unfenced.status_code == 409 and not unfenced.json()["detail"].startswith(RETIRED)
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
def test_v1_replay_keeps_authorization_and_payload_binding_after_the_source_moves(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _v1_client(bundle)
        send = _v1_command(bridge_database, bundle, client, monkeypatch, "correct")
        first = send()
        assert first.status_code == 201, first.text
        _store_flag(bundle.feature_flag_registry)
        before = _business_rows(bundle.engine)
        replay = send()
        assert replay.status_code == 201 and replay.json() == first.json()
        assert replay.headers["idempotency-replayed"] == "true"
        changed = send(corrected_value="3F")
        assert changed.status_code == 409 and not changed.json()["detail"].startswith(RETIRED)
        fresh = send("synthetic-v1-correct-new-key")
        assert fresh.status_code == 409 and fresh.json()["detail"].startswith(RETIRED)
        # A receipt never outlives the caller's current resource scope.
        denied = client.post(f"/api/v1/intakes/{first.json()['intake_id']}/corrections", json={
            "field_path": "floor", "corrected_value": "2F", "reason": "Synthetic governed reason",
            "risk_acknowledged": True,
        }, headers={**_headers(tenant=OTHER_TENANT, key="synthetic-v1-correct"), "If-Match": 'W/"1"'})
        assert denied.status_code in {403, 404}, denied.text
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
def test_retired_v1_url_creation_is_unchanged_by_the_flag(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _v1_client(bundle)

        def submit():
            return client.post("/api/v1/intakes/url", json={
                "original_url": "https://example.invalid/synthetic-retired", "scope": {"tenant_id": TENANT},
            }, headers=_headers(key="synthetic-v1-retired-url"))

        before = _business_rows(bundle.engine)
        inactive = submit()
        _store_flag(bundle.feature_flag_registry)
        active = submit()
        assert inactive.status_code == active.status_code == 422
        assert inactive.json() == active.json() and "LEGACY_URL_CREATE_RETIRED" in active.text
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("command", ["quarantine", "cancel"])
def test_flag_activation_waits_for_an_admitted_v1_write_to_commit(bridge_database, monkeypatch, command):
    # Quarantine had no command transaction of its own before this check.
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    admitted, release = Event(), Event()
    store = bundle.assisted_intake_store
    original = store.flush

    def hold_before_commit():
        original()
        admitted.set()
        assert release.wait(60), "Synthetic writer coordination timed out"

    try:
        send = _v1_command(bridge_database, bundle, _v1_client(bundle), monkeypatch, command)
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
            patch.setattr(store, "flush", hold_before_commit)
            try:
                write = pool.submit(send)
                assert admitted.wait(30)
                change = pool.submit(_store_flag, admin.feature_flag_registry)
                _wait_for_blocked_statement(bridge_database, "UPDATE durable_documents SET data")
                assert not change.done() and not write.done()
            finally:
                release.set()
            assert write.result(timeout=20).status_code == 200
            change.result(timeout=20)
        before = _business_rows(bundle.engine)
        refused = send("synthetic-v1-after-activation")
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED)
        assert _business_rows(bundle.engine) == before
    finally:
        release.set()
        bundle.engine.close()
        admin.engine.close()


@live
@pytest.mark.parametrize("command", ["reopen-failed", "cancel", "request-promotion"])
def test_v1_write_waits_for_uncommitted_activation_then_refuses(bridge_database, monkeypatch, command):
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        send = _v1_command(bridge_database, bundle, _v1_client(bundle), monkeypatch, command)
        before, source = _business_rows(bundle.engine), _recorded_source(bundle)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with admin.engine.transaction():
                _store_flag(admin.feature_flag_registry, source=source)
                write = pool.submit(send)
                _wait_for_blocked_statement(bridge_database, "FOR SHARE")
                assert not write.done()
            refused = write.result(timeout=20)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith(RETIRED)
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()
        admin.engine.close()


# These two load their case inside a longer unit of work than the other commands.
V1_LOCKED_COMMANDS = {"request-promotion": "PENDING_REVIEW", "retry-job": "QUEUED"}


@live
@pytest.mark.parametrize("command", V1_LOCKED_COMMANDS)
def test_v1_command_and_flag_disable_finish_when_they_interleave(bridge_database, monkeypatch, command):
    """The command reads the flag row while a disable holds it and still needs the audit chain."""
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
        send = _v1_command(bridge_database, bundle, _v1_client(bundle), monkeypatch, command)
        _store_flag(owner, source="synthetic.other-source")
        before, version, seen = _business_rows(bundle.engine), owner.read_versioned()[1], _access_events(bundle)
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
            patch.setattr(writer, "is_enabled", read_after_disable_holds_the_row)
            patch.setattr(owner.store, "compare_and_put", put_then_report)
            write = pool.submit(send)
            assert at_flag.wait(30)
            change = pool.submit(
                owner.execute, "disable", KEY, actor="synthetic-admin", correlation_id="synthetic-disable",
                audit_log=admin.audit_log, queue=admin.job_queue)
            # Neither side may be aborted as a deadlock victim.
            change.result(timeout=60)
            accepted = write.result(timeout=60)
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["status"] == V1_LOCKED_COMMANDS[command]
        flags, current = owner.read_versioned()
        assert not flags[KEY].enabled and current == version + 1
        assert [event.outcome for event in _access_events(bundle, seen)] == ["allow"]
        assert len(bundle.audit_log.list_events(correlation_id="synthetic-disable")) == 1
        changed = _business_rows(bundle.engine)
        assert changed != before
        replayed = send()
        assert replayed.status_code == 202 and replayed.json() == accepted.json(), replayed.text
        assert _business_rows(bundle.engine) == changed
    finally:
        row_held.set()
        bundle.engine.close()
        admin.engine.close()


@live
@pytest.mark.parametrize("command", V1_LOCKED_COMMANDS)
def test_refused_v1_command_keeps_its_access_record_and_leaves_no_orphan_worm_object(
    bridge_database, monkeypatch, command,
):
    bundle = _bundle(bridge_database, monkeypatch)
    delivered = []
    sink = SimpleNamespace(sink_id="synthetic-worm", write_audit_event=lambda event: delivered.append(event.event_id))
    try:
        client = _v1_client(bundle, audit_log=DurableAuditLog(bundle.engine, worm_sink=sink))
        send = _v1_command(bridge_database, bundle, client, monkeypatch, command)
        _store_flag(bundle.feature_flag_registry, source=_recorded_source(bundle))
        before, seen = _business_rows(bundle.engine), _access_events(bundle)
        delivered.clear()
        refused = send()
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
        (access,) = _access_events(bundle, seen)
        assert access.outcome == "allow" and delivered == [access.event_id]
        # Replay receipts are documents, so this also proves that none was reserved.
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("command", V1_LOCKED_COMMANDS)
def test_v1_grant_lost_before_the_row_lock_is_denied_and_audited(bridge_database, monkeypatch, command):
    """The access record written before the locks is never the authority for the write."""
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    pending = []

    class MovesCaseAfterFirstRecord(DurableAuditLog):
        def record(self, event):
            recorded = super().record(event)
            if pending:
                pending.pop()()
            return recorded

    try:
        client = _v1_client(bundle, audit_log=MovesCaseAfterFirstRecord(bundle.engine))
        send = _v1_command(bridge_database, bundle, client, monkeypatch, command)
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        (row,) = store.intakes.values()
        if not row["scope"].get("heat_zone_id"):
            _move_case(admin, "synthetic-original-zone")
            store.refresh(TENANT)
            (row,) = store.intakes.values()
        client.headers["x-heat-zone-ids"] = row["scope"]["heat_zone_id"]
        seen = _access_events(bundle)
        pending.append(partial(_move_case, admin, "synthetic-moved-zone"))
        denied = send()
        assert denied.status_code == 403 and denied.json()["detail"] == "SCOPE_DENIED", denied.text
        assert not pending
        assert [event.outcome for event in _access_events(bundle, seen)] == ["allow", "deny"]
        store.refresh(TENANT)
        assert not store.promotions and not store.replays
        assert all(job["status"] == "FAILED" for job in store.jobs.values())
    finally:
        bundle.engine.close()
        admin.engine.close()


@live
@pytest.mark.parametrize("cause", ["grant", "owner"])
@pytest.mark.parametrize("command", V1_LOCKED_COMMANDS)
def test_v1_unwritable_denial_record_keeps_the_refusal_and_is_logged(
    bridge_database, monkeypatch, caplog, command, cause,
):
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    pending, snapshot = [], {}

    class ChangesAfterTheAttempt(RejectsDenials):
        def record(self, event):
            recorded = super().record(event)
            if pending:
                pending.pop()()
                snapshot["rows"] = _business_rows(admin.engine)
            return recorded

    try:
        client = _v1_client(bundle, audit_log=ChangesAfterTheAttempt(bundle.engine))
        send = _v1_command(bridge_database, bundle, client, monkeypatch, command)
        _move_case(admin, ORIGINAL_ZONE)
        client.headers["x-heat-zone-ids"] = ORIGINAL_ZONE
        client._transport.raise_server_exceptions = False
        seen = _access_events(bundle)
        pending.append(partial(_move_case, admin, MOVED_ZONE) if cause == "grant"
                       else partial(_break_flag_owner, admin, "uninitialized"))
        refused = send()
        print("V1", command, cause, refused.status_code, refused.text)
        assert not pending
        expected = (403, "SCOPE_DENIED") if cause == "grant" else (503, UNAVAILABLE)
        assert refused.status_code == expected[0], refused.text
        assert refused.json()["detail"] == expected[1]
        assert _business_rows(bundle.engine) == snapshot["rows"]
        # Nothing claims a denial record that the store refused.
        assert [event.outcome for event in _access_events(bundle, seen)] == ["allow"]
        (logged,) = [row for row in caplog.records if "denial audit failed" in row.getMessage()]
        assert logged.levelname == "ERROR" and logged.exc_info and expected[1] in logged.getMessage()
    finally:
        bundle.engine.close()
        admin.engine.close()


@live
def test_native_sql_promotion_ignores_the_legacy_write_flag(intake_db, tmp_path):
    """The recorded native source is the active unit, yet its own owner keeps writing."""
    from tests.integration import test_operator_intake_promotion_postgresql as promotion

    bundle = promotion._native_bundle(intake_db, tmp_path / "synthetic-native-fence-worm")
    try:
        ids = promotion._seed_native_ready_intake(intake_db)
        client = promotion._native_route_client(bundle)
        registry = DurableFeatureFlagRegistry(SqliteDocumentStore(bundle.engine))
        registry.initialize_defaults()
        _store_flag(registry, source=ids["source_id"])
        # Even an unusable owner is irrelevant to a row the native SQL graph owns.
        for owner in (registry, UnavailableFeatureFlagRegistry()):
            client.app.state.feature_flag_registry = owner
            requested = client.post(
                f"/api/v1/intakes/{ids['intake_id']}/promotion-requests", json=promotion._NATIVE_REQUEST_BODY,
                headers=promotion._native_route_headers(MANAGER, "synthetic-native-fence-request", if_match='W/"3"'))
            assert requested.status_code == 202, requested.text
        counts = promotion._native_route_counts(intake_db)
        assert counts["promotions"] == 1 and counts["shadow_docs"] == 0
    finally:
        bundle.engine.close()


@live
def test_native_sql_workflow_command_ignores_the_legacy_write_flag(bridge_database, monkeypatch):
    # Native SQL submits on the database clock, which the bridge's fixed AT calendar
    # does not follow. Registry versions are immutable, so add a later pair instead.
    fixed, starts = _workflow_row(), AT + timedelta(days=1)
    with bridge_database.connect() as conn:
        calendar = replace(
            _calendar_row(at=_database_now(conn)), policy_version_id=f"synthetic-calendar-native:{TENANT}",
            policy_label="synthetic-calendar-native", policy_id="synthetic-calendar-native")
        conn.execute("UPDATE workflow.decision_policies SET effective_to=%s WHERE policy_version_id=%s",
                     (starts, fixed.policy_version_id))
        _insert_policy(conn, calendar)
        _insert_policy(conn, replace(
            fixed, policy_version_id=f"synthetic-intake-native:{TENANT}", policy_label="synthetic-intake-native",
            policy_id="synthetic-intake-native", effective_from=starts,
            parameters={**fixed.parameters, "calendar_version_id": calendar.policy_version_id}))
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client = _v1_client(bundle, feature_flag_registry=UnavailableFeatureFlagRegistry())
        principal = {**_headers(key="synthetic-native-fence-create")}
        created = client.post("/api/v1/canonical-intakes", headers=principal, json={
            "intake_method": "MANUAL", "scope": {}, "reason": "Explicit synthetic native routing"})
        assert created.status_code == 201, created.text
        intake_id = created.json()["intake_id"]
        with bridge_database.connect() as conn:
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (TENANT,))
            version, due_at, calendar_version = conn.execute(
                "SELECT i.version, a.due_at, s.calendar_version FROM intake.intakes i "
                "JOIN workflow.assignments a USING (intake_id) JOIN workflow.sla_instances s USING (assignment_id) "
                "WHERE i.intake_id = %s", (intake_id,)).fetchone()
        assert calendar_version == calendar.policy_version_id
        assigned = client.put(f"/api/v1/intakes/{intake_id}/assignment", json={
            "owner_subject_id": OWNER, "owner_role": "expansion-staff", "due_at": due_at.isoformat(),
            "reason": "Synthetic native assignment",
        }, headers=_v1_headers(MANAGER, "synthetic-native-fence-assign", version))
        assert assigned.status_code == 200, assigned.text
        bundle.assisted_intake_store.refresh(TENANT)
        assert intake_id not in bundle.assisted_intake_store.intakes
        assert assigned.json()["assignment_id"] not in bundle.assisted_intake_store.assignments
    finally:
        bundle.engine.close()


def test_production_app_publishes_the_flag_owner_the_v1_commands_read():
    """main.py already exposes what the V1 commands need, so it needs no change."""
    from apps.api.oday_api.main import create_app

    state = create_app().state
    assert state.feature_flag_registry is not None
    assert state.persistence_bundle.feature_flag_registry is state.feature_flag_registry
    assert state.job_queue is not None


# --- The inbox and the detail offer exactly the retry the command accepts ------
#
# ``retryAvailable`` is a read of the rule inside ``retry_intake``. Each case is
# synthetic; the worker, queue and both routes are the production ones.

STAGES = ["SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "RETRIEVING", "PARSING", "MATCHING",
          "FAILED", "READY", "NEEDS_REVIEW", "AWAITING_ASSISTED_ENTRY", "QUARANTINED", "CANCELLED"]


def _offers(client, intake_id, **headers):
    """What the inbox row and the detail say about retrying one case."""
    headers = {**_headers(), **headers}
    inbox = client.get(f"{BASE}/intake", headers=headers)
    detail = client.get(f"{BASE}/intake/{intake_id}", headers=headers)
    assert inbox.status_code == detail.status_code == 200, (inbox.text, detail.text)
    (row,) = [item for item in inbox.json()["items"] if item["id"] == intake_id]
    return row.get("retryAvailable", "absent"), detail.json().get("retryAvailable", "absent")


def _set_job_status(bundle, job_id, status):
    bundle.engine.execute("UPDATE durable_jobs SET status = ? WHERE job_id = ?", (status.value, job_id))


@live
@pytest.mark.parametrize("stage", STAGES[:6])
def test_stopped_case_is_offered_for_retry_and_reads_back_requeued(bridge_database, monkeypatch, stage):
    from tests.integration.test_operator_intake_job_access_postgresql import _stopped_submission

    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _stopped_submission(bundle, monkeypatch, stage=stage)
        client, intake_id = _client(monkeypatch, bundle), record["id"]
        # The source is still cut over: nothing is offered, and the command still refuses by itself.
        offered = _offers(client, intake_id)
        print(stage, "offered while cut over", offered)
        assert offered == (False, False)
        before = _business_rows(bundle.engine)
        refused = _command(client, "retry", intake_id)
        assert refused.status_code == 409 and refused.json()["detail"].startswith(RETIRED), refused.text
        assert _business_rows(bundle.engine) == before

        _store_flag(bundle.feature_flag_registry, source="synthetic.other-source")
        assert _offers(client, intake_id) == (True, True)
        accepted = _command(client, "retry", intake_id)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["stage"] == "SUBMITTED"
        job = bundle.job_queue.get(record["jobId"])
        assert job.status == JobStatus.QUEUED
        detail = client.get(f"{BASE}/intake/{intake_id}", headers=_headers()).json()
        assert (detail["stage"], detail["version"]) == ("SUBMITTED", accepted.json()["version"])
        assert _offers(client, intake_id) == (False, False)

        # Pressing again after a lost response returns the receipt; a new press finds a queued job.
        assert _command(client, "retry", intake_id).json() == accepted.json()
        assert bundle.job_queue.get(record["jobId"]).to_dict() == job.to_dict()
        again = _command(client, "retry", intake_id, key="synthetic-second-press")
        assert again.status_code == 409, again.text
        assert bundle.job_queue.get(record["jobId"]).to_dict() == job.to_dict()
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("failure", ["unrecorded", "retryable", "final"])
def test_offered_retry_is_the_one_the_command_accepts(bridge_database, monkeypatch, failure):
    """Every stage and job status is asked twice: what the readers say, then what the command does."""
    from tests.integration.test_operator_intake_job_access_postgresql import _edit_case

    recorded = {"unrecorded": None, "retryable": {"code": "SYNTHETIC", "retryable": True},
                "final": {"code": "SYNTHETIC", "retryable": False}}[failure]
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        _synthetic_approved_policy(monkeypatch)
        record = _seed_historical_submission(bundle, "https://example.invalid/parity", linked_job=True)
        client, intake_id, job_id = _client(monkeypatch, bundle), record["id"], record["jobId"]
        disagreements, accepted = [], set()
        for stage in STAGES:
            for status in JobStatus:
                _edit_case(bundle, intake_id, state=stage, presentation={"failure": recorded})
                _set_job_status(bundle, job_id, status)
                offered = _offers(client, intake_id)
                answer = _command(client, "retry", intake_id, key=f"synthetic-parity-{stage}-{status.value}")
                assert answer.status_code in {200, 409}, answer.text
                if answer.status_code == 200:
                    accepted.add((stage, status))
                if offered != ((answer.status_code == 200),) * 2:
                    disagreements.append((stage, status.value, offered, answer.status_code))
        print(failure, "accepted", sorted((stage, status.value) for stage, status in accepted))
        assert not disagreements
        # A queued, running, finished or cancelled job is never accepted; an unfinished stage needs FAILED.
        assert {status for _, status in accepted} <= {JobStatus.FAILED, JobStatus.PARTIAL}
        assert {status for stage, status in accepted if stage in STAGES[:6]} <= {JobStatus.FAILED}
        assert bool(accepted) == (failure != "final")
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("fault", ["missing", "foreign-intake", "foreign-tenant", "unlinked", "unreadable"])
def test_case_whose_job_cannot_be_read_is_never_offered(bridge_database, monkeypatch, fault):
    from tests.integration.test_operator_intake_job_access_postgresql import _edit_case

    bundle = _bundle(bridge_database, monkeypatch)
    try:
        _synthetic_approved_policy(monkeypatch)
        record = _seed_historical_submission(bundle, "https://example.invalid/unreadable", linked_job=True)
        intake_id, job_id = record["id"], record["jobId"]
        _edit_case(bundle, intake_id, state="FAILED", presentation={
            "failure": {"code": "SYNTHETIC", "retryable": True}})
        _set_job_status(bundle, job_id, JobStatus.FAILED)
        assert _offers(_client(monkeypatch, bundle), intake_id) == (True, True)
        if fault == "missing":
            bundle.engine.execute("DELETE FROM durable_jobs WHERE job_id = ?", (job_id,))
        elif fault == "unlinked":
            _edit_case(bundle, intake_id, presentation={"jobId": None}, job_id=None)
        elif fault == "unreadable":
            bundle.engine.execute("ALTER TABLE durable_jobs RENAME TO synthetic_queue_outage")
        else:
            name = "intake_id" if fault == "foreign-intake" else "tenant_id"
            payload = {**bundle.job_queue.get(job_id).payload, name: OTHER_TENANT}
            bundle.engine.execute("UPDATE durable_jobs SET payload_json = ? WHERE job_id = ?", (json.dumps(payload), job_id))
        offered = _offers(_client(monkeypatch, bundle), intake_id)
        print(fault, offered)
        # An outage says "unknown"; every other fault is a refusal the command gives too.
        assert offered == ((None, None) if fault == "unreadable" else (False, False))
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("who,headers", [
    ("manager", {}),
    ("owner", {"x-roles": "expansion_user", "x-operator-role": "expansion-staff"}),
    # The matrix would admit this role, but the command's write guard does not.
    ("reviewer-without-write", {"x-roles": "site_reviewer"}),
    ("steward", {"x-roles": "data_owner", "x-operator-role": "data-steward"}),
    ("auditor", {"x-roles": "auditor", "x-operator-role": "pm-audit"}),
    ("privacy", {"x-roles": "finance_legal", "x-operator-role": "privacy-officer"}),
])
def test_retry_is_offered_only_to_a_caller_the_command_admits(bridge_database, monkeypatch, who, headers):
    from tests.integration.test_operator_intake_job_access_postgresql import _edit_case

    bundle = _bundle(bridge_database, monkeypatch)
    try:
        _synthetic_approved_policy(monkeypatch)
        record = _seed_historical_submission(bundle, "https://example.invalid/roles", linked_job=True)
        _edit_case(bundle, record["id"], state="FAILED")
        _set_job_status(bundle, record["jobId"], JobStatus.FAILED)
        client, headers = _client(monkeypatch, bundle), {**_headers(), **headers}
        read = client.get(f"{BASE}/intake/{record['id']}", headers=headers)
        if read.status_code == 200:
            seen = _access_events(bundle)
            offered = _offers(client, record["id"], **headers)
            # Asking whether the caller could retry is not an attempt: the two reads leave
            # the four view records they left before, and nothing about a retry.
            assert [(event.outcome, event.action) for event in _access_events(bundle, seen)] == [("allow", "view")] * 4
        else:
            offered = None
        answer = client.post(f"{BASE}/intake/{record['id']}/retry", json={}, headers=headers)
        print(who, read.status_code, offered, answer.status_code, answer.text[:120])
        assert answer.status_code in {200, 403}, answer.text
        if offered is not None:
            assert offered == ((answer.status_code == 200),) * 2
        assert (who in {"manager", "owner"}) <= (offered == (True, True))
        assert offered is not None or who not in {"manager", "owner", "auditor"}
    finally:
        bundle.engine.close()


@pytest.fixture(autouse=True, scope="module")
def _default_app_is_built():
    """Importing the API builds its local app, which a test that has already selected PostgreSQL would refuse."""
    import apps.api.oday_api.main  # noqa: F401


def _cases(bundle, monkeypatch, **cases):
    """Seed one linked case per name from ``state``, ``status``, ``failure``, ``source`` and presentation."""
    from tests.integration.test_operator_intake_job_access_postgresql import _edit_case

    _synthetic_approved_policy(monkeypatch)
    records = {}
    for name, facts in cases.items():
        facts = {"state": "FAILED", "status": JobStatus.FAILED, "failure": None, "source": INTAKE_SOURCE, **facts}
        record = records[name] = _seed_historical_submission(
            bundle, f"https://example.invalid/{name}", key=f"synthetic-{name}", linked_job=True)
        _edit_case(bundle, record["id"], state=facts["state"], source_id=facts["source"], presentation={
            "failure": facts["failure"], **facts.get("presentation", {})})
        _set_job_status(bundle, record["jobId"], facts["status"])
    return records


def _filtered(client, records, retryable, **headers):
    """The names a filter lists, its total, and what each listed row says about retrying."""
    answer = client.get(f"{BASE}/intake", headers={**_headers(), **headers},
                        params={"pageSize": 100, **({} if retryable is None else {"retryable": retryable})})
    assert answer.status_code == 200, answer.text
    names = {record["id"]: name for name, record in records.items()}
    items = {names[item["id"]]: item["retryAvailable"] for item in answer.json()["items"]}
    assert answer.json()["total"] == len(items)
    return items


AGAIN = {"code": "SYNTHETIC", "nextAction": "Synthetic next action", "retryable": True}
FINAL = {**AGAIN, "retryable": False}


@live
@pytest.mark.parametrize("fault", ["missing", "corrupt", "uninitialized", "rejected"])
def test_retry_is_unknown_while_the_cutover_flag_cannot_be_read(bridge_database, monkeypatch, fault):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        records = _cases(bundle, monkeypatch, stopped={"state": "PARSING"}, failed={"failure": AGAIN})
        client = _client(monkeypatch, bundle, feature_flags=None if fault == "missing" else bundle.feature_flag_registry)
        if fault == "rejected":
            original = bundle.feature_flag_registry.store.get_versioned
            monkeypatch.setattr(bundle.feature_flag_registry.store, "get_versioned", lambda collection, *a, **k: (
                bundle.engine.query_one("SELECT 1 / 0") if collection == COLLECTION else original(collection, *a, **k)))
        else:
            _break_flag_owner(bundle, fault)
        before = _business_rows(bundle.engine)
        for name, record in records.items():
            offered = _offers(client, record["id"])
            print(fault, name, offered)
            assert offered == (None, None)
            refused = _command(client, "retry", record["id"])
            assert refused.status_code == 503, refused.text
        # An unknown answer belongs to neither side of the filter.
        assert (_filtered(client, records, True), _filtered(client, records, False)) == ({}, {})
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("change,status,detail", [("cut-over", 409, RETIRED), ("unreadable", 503, UNAVAILABLE)])
def test_command_still_refuses_when_the_cutover_changes_after_the_read(
    bridge_database, monkeypatch, change, status, detail,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _cases(bundle, monkeypatch, failed={"failure": AGAIN})["failed"]
        client = _client(monkeypatch, bundle)
        assert _offers(client, record["id"]) == (True, True)
        if change == "cut-over":
            _store_flag(bundle.feature_flag_registry)
        else:
            _break_flag_owner(bundle, "corrupt")
        before = _business_rows(bundle.engine)
        refused = _command(client, "retry", record["id"])
        print(change, refused.status_code, refused.text)
        assert refused.status_code == status and refused.json()["detail"].startswith(detail), refused.text
        assert _business_rows(bundle.engine) == before
        assert _offers(client, record["id"]) == ((False, False) if change == "cut-over" else (None, None))
    finally:
        bundle.engine.close()


@live
def test_retry_filter_uses_the_same_answer_as_the_rows(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    moved = "synthetic.moved-source"
    try:
        records = _cases(
            bundle, monkeypatch,
            failed={"failure": AGAIN}, stopped={"state": "PARSING"},
            reviewed={"state": "NEEDS_REVIEW", "failure": AGAIN}, ready={"state": "READY", "failure": AGAIN},
            # Failed, and the command would refuse each of these now.
            final={"failure": FINAL}, moved={"failure": AGAIN, "source": moved},
            moved_unrecorded={"state": "PARSING", "source": moved},
            requeued={"state": "SUBMITTED", "status": JobStatus.QUEUED, "failure": AGAIN},
            # Nothing failed here, so neither side may list them.
            running={"state": "PARSING", "status": JobStatus.RUNNING},
            normal={"state": "NEEDS_REVIEW", "status": JobStatus.SUCCEEDED},
            finished={"state": "READY", "status": JobStatus.SUCCEEDED},
            # A row whose retry succeeded before the worker cleared the earlier failure.
            recovered={"state": "READY", "status": JobStatus.SUCCEEDED, "failure": AGAIN},
        )
        _store_flag(bundle.feature_flag_registry, source=moved)
        client = _client(monkeypatch, bundle)
        everything = _filtered(client, records, None)
        yes, no = _filtered(client, records, True), _filtered(client, records, False)
        print("retryable", sorted(yes), "not retryable", sorted(no))
        assert yes == dict.fromkeys(("failed", "stopped", "reviewed", "ready"), True)
        assert no == dict.fromkeys(("final", "moved", "moved_unrecorded", "requeued"), False)
        assert everything == {name: name in yes for name in records}
        # The command agrees with every row; the refused ones are asked first.
        for name in sorted(records, key=lambda name: everything[name]):
            answer = _command(client, "retry", records[name]["id"], key=f"synthetic-filter-{name}")
            assert (answer.status_code == 200) == everything[name], (name, answer.text)
    finally:
        bundle.engine.close()


@live
def test_case_with_an_unreadable_job_is_on_neither_side_of_the_retry_filter(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        records = _cases(bundle, monkeypatch, failed={"failure": AGAIN}, broken={"failure": AGAIN})
        bundle.engine.execute("UPDATE durable_jobs SET payload_json = ? WHERE job_id = ?",
                              (json.dumps("synthetic-not-an-object"), records["broken"]["jobId"]))
        client = _client(monkeypatch, bundle)
        assert _filtered(client, records, None) == {"failed": True, "broken": None}
        assert (_filtered(client, records, True), _filtered(client, records, False)) == ({"failed": True}, {})
    finally:
        bundle.engine.close()


@live
def test_retry_filter_does_not_reveal_a_withheld_failure_or_job(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        records = _cases(
            bundle, monkeypatch, seen={"state": "NEEDS_REVIEW", "failure": FINAL},
            stopped={"state": "PARSING"}, normal={"state": "PARSING", "status": JobStatus.RUNNING},
            withheld={"state": "NEEDS_REVIEW", "failure": FINAL, "presentation": {"failure_masked": True}},
            withheld_again={"state": "NEEDS_REVIEW", "failure": AGAIN, "presentation": {"failure_masked": True}},
        )
        client = _client(monkeypatch, bundle)
        assert _filtered(client, records, True) == {"stopped": True}
        assert _filtered(client, records, False) == {"seen": False}
        # A reader who may not retry learns only what the rows already show, not that a job stopped.
        auditor = {"x-roles": "auditor", "x-operator-role": "pm-audit"}
        assert _filtered(client, records, None, **auditor) == dict.fromkeys(records, False)
        assert _filtered(client, records, True, **auditor) == {}
        assert _filtered(client, records, False, **auditor) == {"seen": False}
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("recorded", ["complete", "ambiguous"])
def test_corrected_case_keeps_its_failed_job_and_can_be_retried(bridge_database, monkeypatch, recorded):
    """READY and NEEDS_REVIEW do coexist with a FAILED job: a person corrected the case the job gave up on."""
    from modules.external_data.application import assisted_intake

    outcome = "NEW" if recorded == "complete" else "POSSIBLE_MATCH"
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        record = _cases(bundle, monkeypatch, failed={"failure": AGAIN})["failed"]
        monkeypatch.setattr(assisted_intake, "match_listing", lambda **_: assisted_intake.MatchResult(
            outcome=outcome, confidence=0.5, target_listing_id=None, signals=(), summary="Synthetic match"))
        client = _client(monkeypatch, bundle)
        corrected = _command(client, "correct", record["id"], fields={
            "address": "Synthetic corrected address", "rent": 10, "areaPing": 12, "floor": "1F", "listingType": "店面",
            "providerListingId": "synthetic-1"})
        assert corrected.status_code == 200, corrected.text
        stage, job = corrected.json()["stage"], bundle.job_queue.get(record["jobId"])
        offered = _offers(client, record["id"])
        print(recorded, stage, job.status, offered)
        assert (stage, job.status) == ({"NEW": "READY"}.get(outcome, "NEEDS_REVIEW"), JobStatus.FAILED)
        assert offered == (True, True)
        accepted = _command(client, "retry", record["id"])
        assert accepted.status_code == 200 and accepted.json()["stage"] == "SUBMITTED", accepted.text
        assert _offers(client, record["id"]) == (False, False)
    finally:
        bundle.engine.close()


# --- What a retry does with a person's correction, through the real command and worker ----

HUMAN = {"address": "新北市新莊區人工路 9 號 1F"}
SOURCE_PAGE = {"source_listing_id": "synthetic-1", "address_raw": "新北市新莊區來源路 30 號 1F", "rent_amount": 45000,
               "area_ping": 16.0, "floor": "1F", "listing_type": "店面", "confidence": 0.92}


def _synthetic_source(monkeypatch):
    """A source whose ``answer`` is a page or an outage code. Parsing and matching stay real."""
    from apps.worker.assisted_listing_intake import worker
    from modules.external_data.application import assisted_intake, source_snapshots
    from modules.external_data.security import assisted_listing_retrieval

    source = SimpleNamespace(answer="FIRST-OUTAGE", matched=[], while_matching=None)

    def fetch(*_args, **_kwargs):
        if isinstance(source.answer, str):
            return SimpleNamespace(ok=False, failure=assisted_intake.RetrievalFailure(
                code=source.answer, summary="Synthetic outage", next_action="Synthetic next action", retryable=True))
        return SimpleNamespace(ok=True, body=json.dumps(source.answer).encode())

    match = assisted_intake.match_listing

    def matching(**facts):
        source.matched.append(facts["values"])
        meanwhile, source.while_matching = source.while_matching, None
        if meanwhile is not None:
            meanwhile()
        return match(**facts)

    _synthetic_approved_policy(monkeypatch)
    monkeypatch.setattr(assisted_intake, "match_listing", matching)
    monkeypatch.setattr(source_snapshots, "build_source_snapshot_service",
                        lambda *_: SimpleNamespace(create_snapshot=lambda **_: "synthetic-snapshot"))
    monkeypatch.setattr(assisted_listing_retrieval, "RetrievalSecurityGate", lambda **_: SimpleNamespace(fetch=fetch))
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=monotonic, sleep=lambda _: None))
    return source


def _failed_then_corrected(bundle, source, client, **fields):
    """The real worker gives up on the source, and a person then enters what they know."""
    record = _seed_historical_submission(bundle, "https://example.invalid/corrected", linked_job=True)
    _, job = _run_until_settled(bundle, record["jobId"])
    assert job.status == JobStatus.FAILED
    corrected = _command(client, "correct", record["id"], fields=fields)
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["failure"]["code"] == "FIRST-OUTAGE"
    source.matched.clear()
    return record


def _case(client, intake_id):
    answer = client.get(f"{BASE}/intake/{intake_id}", headers=_headers())
    assert answer.status_code == 200, answer.text
    return answer.json()


def _corrections(case):
    return {name: (cell["correctedValue"], cell["correctionReason"])
            for name, cell in case["parsedFields"].items() if cell.get("correctedValue") is not None}


def _by_hand(fields):
    return {name: (value, "Synthetic governed reason") for name, value in fields.items()}


@live
@pytest.mark.parametrize("page,fields,stage", [
    (SOURCE_PAGE, HUMAN, "READY"),
    # The page still lacks the rent, so the case waits for a person instead of being matched.
    ({**SOURCE_PAGE, "rent_amount": None}, HUMAN, "AWAITING_ASSISTED_ENTRY"),
    # Only the correction completes the required fields.
    ({**SOURCE_PAGE, "rent_amount": None}, {**HUMAN, "rent": 47000}, "READY"),
    # The page has no such field at all, so the parser returns no cell for it.
    (SOURCE_PAGE, {**HUMAN, "propertyId": "synthetic-property"}, "READY"),
], ids=["complete", "missing", "completed-by-hand", "not-on-the-page"])
def test_retry_keeps_the_correction_and_clears_the_settled_failure(bridge_database, monkeypatch, page, fields, stage):
    source, bundle = _synthetic_source(monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        client = _client(monkeypatch, bundle)
        record = _failed_then_corrected(bundle, source, client, **fields)
        source.answer = page
        assert _command(client, "retry", record["id"]).status_code == 200
        executions, job = _run_until_settled(bundle, record["jobId"])
        case = _case(client, record["id"])
        print(executions, job.status, case["stage"], case.get("failure"), _corrections(case), source.matched)
        assert (executions, job.status) == (1, JobStatus.SUCCEEDED)
        assert _corrections(case) == _by_hand(fields)
        # The new page is still shown beside the correction, never instead of it.
        assert case["parsedFields"]["address"]["sourceValue"] == page["address_raw"]
        assert (case["stage"], case.get("failure")) == (stage, None)
        assert [{name: values.get(name) for name in fields} for values in source.matched] == (
            [fields] if stage == "READY" else [])
        assert _offers(client, record["id"]) == (False, False)
        assert _filtered(client, {"case": record}, False) == {}
    finally:
        bundle.engine.close()


@live
def test_retry_that_fails_again_keeps_the_latest_failure_and_the_correction(bridge_database, monkeypatch):
    source, bundle = _synthetic_source(monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        client = _client(monkeypatch, bundle)
        record = _failed_then_corrected(bundle, source, client, **HUMAN)
        source.answer = "SECOND-OUTAGE"
        assert _command(client, "retry", record["id"], key="synthetic-second").status_code == 200
        # The earlier failure stays until this run has an answer of its own.
        assert _case(client, record["id"])["failure"]["code"] == "FIRST-OUTAGE"
        _, job = _run_until_settled(bundle, record["jobId"])
        case = _case(client, record["id"])
        print(job.status, case["stage"], case["failure"], _corrections(case))
        assert (job.status, case["stage"], case["failure"]["code"]) == (JobStatus.FAILED, "FAILED", "SECOND-OUTAGE")
        assert _corrections(case) == _by_hand(HUMAN)
        assert _offers(client, record["id"]) == (True, True)
        assert _filtered(client, {"case": record}, True) == {"case": True}

        source.answer = SOURCE_PAGE
        accepted = _command(client, "retry", record["id"], key="synthetic-third")
        assert accepted.status_code == 200, accepted.text
        _run_until_settled(bundle, record["jobId"])
        settled = _case(client, record["id"])
        assert (settled["stage"], settled.get("failure")) == ("READY", None)
        assert _corrections(settled) == _by_hand(HUMAN)
        # Pressing again returns the receipt, and a new press finds a job that has succeeded.
        rows = _business_rows(bundle.engine)
        assert _command(client, "retry", record["id"], key="synthetic-third").json() == accepted.json()
        assert _command(client, "retry", record["id"], key="synthetic-fourth").status_code == 409
        assert _business_rows(bundle.engine)["durable_jobs"] == rows["durable_jobs"]
        assert _case(client, record["id"]) == settled
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("kept_in", ["canonical", "legacy"])
def test_correction_made_while_the_worker_matches_is_not_overwritten(bridge_database, monkeypatch, kept_in):
    source, bundle = _synthetic_source(monkeypatch), _bundle(bridge_database, monkeypatch)
    later = {"address": "新北市新莊區後來路 5 號 1F"}
    try:
        client = _client(monkeypatch, bundle)
        record = _failed_then_corrected(bundle, source, client, **HUMAN)
        if kept_in == "legacy":
            _keep_in_legacy_store(bundle, record["id"])
        assert _command(client, "retry", record["id"]).status_code == 200
        source.answer, answers = SOURCE_PAGE, []
        source.while_matching = lambda: answers.append(
            _command(client, "correct", record["id"], key="synthetic-later", fields=later))
        executions, job = _run_until_settled(bundle, record["jobId"])
        case = _case(client, record["id"])
        print(kept_in, answers[0].status_code, executions, job.status, case["stage"], _corrections(case))
        assert answers[0].status_code == 200, answers[0].text
        # The overtaken result is refused; the next delivery reads the later correction.
        assert (executions, job.status) == (2, JobStatus.SUCCEEDED)
        assert _corrections(case) == _by_hand(later)
        assert source.matched[-1]["address"] == later["address"]
        assert (case["stage"], case.get("failure")) == ("READY", None)
    finally:
        bundle.engine.close()


def _keep_in_legacy_store(bundle, intake_id):
    """Move one case to the store that predates the canonical one, which has no version check of its own."""
    legacy = bundle.operator_intake_repository_for_tenant(TENANT)
    legacy.save_intake(deepcopy(_snapshot_row(bundle, intake_id)["operator_presentation"]))
    deleted = bundle.engine.execute("DELETE FROM durable_documents WHERE collection = ? AND doc_id = ?",
                                    ("operator.assisted_intakes", f"{TENANT}:{intake_id}"))
    assert deleted.rowcount == 1


def _snapshot_row(bundle, intake_id):
    return workflow._snapshot(bundle)[0][intake_id]


@live
@pytest.mark.parametrize("change,error", [
    ("cut-over", NonRetryableJobError), ("fence", JobFenceRejectedError), ("tenant", Exception)])
def test_refused_worker_leaves_the_corrected_case_and_its_failure(bridge_database, monkeypatch, change, error):
    from apps.worker.assisted_listing_intake.worker import handle_assisted_listing_intake

    source, bundle = _synthetic_source(monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        client = _client(monkeypatch, bundle)
        record = _failed_then_corrected(bundle, source, client, **HUMAN)
        assert _command(client, "retry", record["id"]).status_code == 200
        source.answer = SOURCE_PAGE
        job = _claim_intake_job(bundle, record["jobId"])
        before = workflow._snapshot(bundle)
        if change == "cut-over":
            source.while_matching = lambda: _store_flag(bundle.feature_flag_registry)
        elif change == "fence":
            source.while_matching = lambda: bundle.engine.execute(
                "UPDATE durable_jobs SET fence_token = fence_token + 1 WHERE job_id = ?", (job.job_id,))
        else:
            job = replace(job, payload={**job.payload, "tenant_id": OTHER_TENANT})
        with pytest.raises(error) as refused:
            handle_assisted_listing_intake(job, bundle)
        print(change, type(refused.value).__name__, refused.value)
        assert workflow._snapshot(bundle) == before
        case = _snapshot_row(bundle, record["id"])["operator_presentation"]
        assert _corrections(case) == _by_hand(HUMAN) and case["failure"]["code"] == "FIRST-OUTAGE"
    finally:
        bundle.engine.close()


def _statements(bundle, monkeypatch):
    """Every statement this engine sends, in order."""
    sent = []
    for name in ("query", "query_one", "execute"):
        original = getattr(type(bundle.engine), name)
        monkeypatch.setattr(type(bundle.engine), name, lambda engine, sql, *a, _original=original, **k: (
            sent.append((sql, a)) or _original(engine, sql, *a, **k)))
    return sent


def _reads(sent):
    flags = [sql for sql, values in sent if "durable_documents" in sql and COLLECTION in str(values)]
    return len(flags), len([sql for sql, _ in sent if "durable_jobs" in sql])


@live
def test_inbox_read_count_does_not_grow_with_the_number_of_cases(bridge_database, monkeypatch):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        client, records, measured = _client(monkeypatch, bundle), {}, {}
        # Loading the tenant is most of the cost of a read, so each read does it once.
        loads, load = [], DurableTenantServiceResolver._invoke
        monkeypatch.setattr(DurableTenantServiceResolver, "_invoke",
                            lambda self, tenant, method, *a, **k: loads.append(method) or load(self, tenant, method, *a, **k))
        for size in (2, 8):
            records.update(_cases(bundle, monkeypatch, **{
                f"case{index}": {"state": "PARSING", "source": f"synthetic.source-{index % 2}"}
                for index in range(len(records), size)}))
            for name, params in {"list": {}, "page": {"pageSize": 1, "page": 2}, "true": {"retryable": True},
                                 "false": {"retryable": False}}.items():
                loads.clear()
                with monkeypatch.context() as patch:
                    sent = _statements(bundle, patch)
                    answer = client.get(f"{BASE}/intake", headers=_headers(), params={"pageSize": 100, **params})
                assert answer.status_code == 200, answer.text
                assert answer.json()["total"] == (0 if name == "false" else size)
                assert all(item["retryAvailable"] is True for item in answer.json()["items"])
                assert len(loads) == 1, loads
                measured[size, name] = _reads(sent)
        print("cases, request -> (flag reads, job reads)", measured)
        for name in ("list", "page", "true", "false"):
            assert measured[8, name] == measured[2, name]
        # One read per source, and one for every linked job together.
        assert measured[8, "list"] == measured[8, "true"] == (2, 1) and measured[8, "page"] == (1, 1)
    finally:
        bundle.engine.close()


@live
def test_retry_reads_never_wait_on_or_block_a_flag_change(bridge_database, monkeypatch):
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    try:
        record = _cases(bundle, monkeypatch, failed={"failure": AGAIN})["failed"]
        client = _client(monkeypatch, bundle)
        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
            sent = _statements(bundle, patch)
            with admin.engine.transaction():
                _store_flag(admin.feature_flag_registry)  # Holds the flag row, uncommitted.
                during = pool.submit(_offers, client, record["id"]).result(timeout=20)
        assert during == (True, True)
        flag_reads = [sql for sql, values in sent if COLLECTION in str(values)]
        assert flag_reads and not any(lock in sql for sql in flag_reads for lock in ("FOR SHARE", "FOR UPDATE"))
        assert _offers(client, record["id"]) == (False, False)
    finally:
        bundle.engine.close()
        admin.engine.close()


# --- A retained V1 refusal is recorded once, after its transaction has ended ----

def _as_caller(monkeypatch, **changes):
    """Send the prepared command as a caller with other headers; its setup already ran."""
    from tests.integration import test_operator_intake_promotion_postgresql as promotion

    v1_headers, plain, reviewer = _v1_headers, promotion._headers, promotion._reviewer_headers
    monkeypatch.setitem(globals(), "_v1_headers", lambda *args: {**v1_headers(*args), **changes})
    monkeypatch.setattr(promotion, "_headers", lambda *args, **kwargs: {**plain(*args, **kwargs), **changes})
    monkeypatch.setattr(promotion, "_reviewer_headers", lambda *args: {**reviewer(*args), **changes})


def _only_intake(bundle):
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    (intake_id,) = store.intakes
    return intake_id


@live
@pytest.mark.parametrize("cause,changes,reason", [
    ("scope", {"x-heat-zone-ids": "synthetic-other-zone"}, "SCOPE_DENIED"),
    ("role", {"x-roles": "pricing_manager", "x-operator-role": "none"}, "ROLE_DENIED"),
])
@pytest.mark.parametrize("command", V1_COMMANDS)
def test_retained_v1_refusal_is_recorded_once_after_the_rollback(
    bridge_database, monkeypatch, command, cause, changes, reason,
):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        audit_log = ObservesDenials(bundle.engine)
        send = _v1_command(bridge_database, bundle, _v1_client(bundle, audit_log=audit_log), monkeypatch, command)
        intake_id = _only_intake(bundle)
        with monkeypatch.context() as patch:
            _as_caller(patch, **changes)
            before, seen = _business_rows(bundle.engine), _access_events(bundle)
            refused = send()
            events = _access_events(bundle, seen)
            print(command, cause, refused.status_code, refused.text,
                  [(event.outcome, event.action, event.resource, event.metadata["reason"]) for event in events])
            assert (refused.status_code, refused.json()["detail"]) == (403, reason)
            (denial,) = events
            assert (denial.outcome, denial.action, denial.resource) == ("deny", "update", f"intake/{intake_id}")
            assert denial.metadata["reason"] == reason and denial.metadata["tenant_id"] == TENANT
            assert audit_log.open_transactions == [False] and bundle.audit_log.verify_chain().ok
            assert _business_rows(bundle.engine) == before
        # The refusal reserved nothing: the admitted caller's command still runs, and replays, once.
        accepted = send()
        assert accepted.status_code < 300, accepted.text
        changed = _business_rows(bundle.engine)
        assert send().json() == accepted.json()
        assert _business_rows(bundle.engine) == changed
        assert [event.outcome for event in _access_events(bundle, seen)].count("deny") == 1
        assert {event.resource for event in _access_events(bundle, seen)} == {f"intake/{intake_id}"}
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("roles,outcome", [("site_reviewer", "allow"), ("pricing_manager", "deny")])
def test_retained_job_receipt_access_survives_its_read_transaction(bridge_database, monkeypatch, roles, outcome):
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        audit_log = ObservesDenials(bundle.engine)
        client = _v1_client(bundle, audit_log=audit_log)
        _v1_command(bridge_database, bundle, client, monkeypatch, "retry-job")
        (job_id,) = bundle.assisted_intake_store.jobs
        before, seen = _business_rows(bundle.engine), _access_events(bundle)
        answer = client.get(f"/api/v1/jobs/{job_id}/receipt", headers={**_headers(), "x-roles": roles})
        assert answer.status_code == (200 if outcome == "allow" else 403), answer.text
        events = _access_events(bundle, seen)
        print(roles, answer.status_code, [(event.outcome, event.resource) for event in events])
        assert [(event.outcome, event.action, event.resource) for event in events] == [
            (outcome, "view", f"intake/{_only_intake(bundle)}")]
        assert audit_log.open_transactions == ([False] if outcome == "deny" else [])
        assert _business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@live
@pytest.mark.parametrize("command", ["quarantine", "claim", "retry-job", "review-promotion"])
def test_retained_v1_refusal_and_flag_change_finish_when_they_interleave(bridge_database, monkeypatch, command):
    """A flag change holding its row needs the audit chain; the refused command must hold neither when it writes."""
    bundle, admin = _bundle(bridge_database, monkeypatch), _bundle(bridge_database, monkeypatch)
    reached, changed = Event(), Event()

    class WaitsForTheFlagChange(DurableAuditLog):
        def record(self, event):
            if event.outcome == "deny" and not reached.is_set():
                reached.set()
                assert changed.wait(20), "The flag change waited on the refused command"
            return super().record(event)

    try:
        client = _v1_client(bundle, audit_log=WaitsForTheFlagChange(bundle.engine))
        send = _v1_command(bridge_database, bundle, client, monkeypatch, command)
        _store_flag(bundle.feature_flag_registry, source="synthetic.other-source")
        seen = _access_events(bundle)
        _as_caller(monkeypatch, **{"x-roles": "pricing_manager", "x-operator-role": "none"})
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(send)
            assert reached.wait(20), "The refusal was not recorded"
            _disable(SimpleNamespace(registry=admin.feature_flag_registry, audit_log=admin.audit_log,
                                     job_queue=admin.job_queue))
            changed.set()
            refused = pending.result(timeout=30)
        assert refused.status_code == 403, refused.text
        assert [event.outcome for event in _access_events(bundle, seen)] == ["deny"]
        assert not bundle.feature_flag_registry.read_versioned()[0][KEY].enabled
    finally:
        changed.set()
        bundle.engine.close()
        admin.engine.close()


# --- Concurrent listing reads vs Intake decision serialization (DEV-FIX-79D2A4039C9C29FD) ---

_CONC_EXPECTED_READS = frozenset(
    {
        "snapshot",
        "get_listing",
        "_listing",
        "listing_history",
        "read_intakes",
        "list_intakes",
        "get_intake",
        "admit_geocode_search",
    }
)
_CONC_OTHER_MANAGER = "00000000-0000-0000-0000-000000000201"


class _ConcMemoryDomainRepo:
    domain = "test-concurrency"
    engine = None

    def load(self, tenant_id: str) -> dict:
        return {}

    def save(self, tenant_id: str, state: dict) -> None:
        pass


def _conc_dummy_request(tenant_id: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(state=types.SimpleNamespace(operator_tenant_id=tenant_id))


def _conc_capture_resolvers(
    tmp_path, monkeypatch, *, allow_test_reset: bool
) -> dict[str, DurableTenantServiceResolver]:
    engine = SqliteEngine(tmp_path / f"resolvers-{allow_test_reset}.sqlite3")
    store = SqliteDocumentStore(engine)
    captured: dict[str, DurableTenantServiceResolver] = {}

    try:
        with monkeypatch.context() as patch:
            for mod, attr, key in (
                (routes, "create_network_listings_sub_router", "listings"),
                (_conc_scoring_routes, "create_network_scoring_sub_router", "scoring"),
                (_conc_review_routes, "create_network_review_sub_router", "reviews"),
                (_conc_rebalance_routes, "create_network_rebalance_sub_router", "rebalance"),
                (_conc_growth_routes, "create_growth_sub_router", "growth"),
                (_conc_governance_routes, "create_governance_sub_router", "governance"),
            ):
                orig = getattr(mod, attr)

                def _make_wrapper(orig_fn, name):
                    def _wrapped(*args, **kwargs):
                        captured[name] = kwargs["service_resolver"]
                        return orig_fn(*args, **kwargs)

                    return _wrapped

                patch.setattr(mod, attr, _make_wrapper(orig, key))

            create_operator_router(
                document_store=store,
                require_live_data=True,
                allow_test_reset=allow_test_reset,
                listing_repository_for_tenant=lambda tenant: DurableListingRepository(
                    TenantScopedDocumentStore(store, tenant)
                ),
                sitescore_decision_repository_for_tenant=lambda tenant: DurableDecisionStore(
                    TenantScopedDocumentStore(store, tenant)
                ),
            )
        return captured
    finally:
        engine.close()


def test_resolver_rejects_overlap_between_mutating_and_concurrent_read_methods() -> None:
    with pytest.raises(ValueError, match="decide_intake"):
        DurableTenantServiceResolver(
            _ConcMemoryDomainRepo(),
            factory=lambda state, tenant: object(),
            exporter=lambda svc: {},
            mutating_methods={"decide_intake", "archive_listing"},
            concurrent_reads=dict.fromkeys(("get_intake", "decide_intake"), lambda *_: object()),
        )


def test_default_resolver_preserves_read_locking_for_other_services(tmp_path, monkeypatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    second_done = threading.Event()

    class _Svc:
        def read(self):
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
            return "ok"

        def mutate(self):
            second_done.set()
            return "mutated"

    resolver = DurableTenantServiceResolver(
        _ConcMemoryDomainRepo(),
        factory=lambda state, tenant: _Svc(),
        exporter=lambda svc: {},
        mutating_methods={"mutate"},
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_read = pool.submit(lambda: resolver(_conc_dummy_request("tenant-a")).read())
        assert entered.wait(5)
        f_mut = pool.submit(lambda: resolver(_conc_dummy_request("tenant-a")).mutate())
        assert not second_done.wait(0.15)
        release.set()
        assert f_read.result(timeout=5) == "ok"
        assert f_mut.result(timeout=5) == "mutated"
        assert second_done.is_set()

    resolvers = _conc_capture_resolvers(tmp_path, monkeypatch, allow_test_reset=False)
    for name in ("scoring", "reviews", "rebalance", "growth", "governance"):
        assert resolvers[name]._concurrent_reads == {}, name


def test_listing_resolver_concurrent_reads_gated_by_allow_test_reset(tmp_path, monkeypatch) -> None:
    fixture_resolvers = _conc_capture_resolvers(tmp_path, monkeypatch, allow_test_reset=True)
    assert fixture_resolvers["listings"]._concurrent_reads == {}

    live_resolvers = _conc_capture_resolvers(tmp_path, monkeypatch, allow_test_reset=False)
    listing_resolver = live_resolvers["listings"]
    assert listing_resolver._concurrent_reads.keys() == _CONC_EXPECTED_READS
    assert listing_resolver._concurrent_reads.keys().isdisjoint(listing_resolver._mutating_methods)


def test_barrier_slow_reads_do_not_block_same_tenant_mutation_or_other_reads() -> None:
    read_count = 8
    barrier = threading.Barrier(read_count, timeout=5)
    all_reads_entered = threading.Event()
    entered_lock = threading.Lock()
    entered_reads = 0
    release_reads = threading.Event()

    mut_lock = threading.Lock()
    active_mutations = 0
    max_active_same_tenant_mutations = 0
    mut_entered = threading.Event()
    mut_release = threading.Event()
    other_tenant_mut_entered = threading.Event()

    class _Svc:
        def listing_history(self):
            nonlocal entered_reads
            barrier.wait()
            with entered_lock:
                entered_reads += 1
                if entered_reads == read_count:
                    all_reads_entered.set()
            assert release_reads.wait(5), "reads were never released"
            return "history"

        def get_intake(self):
            return "intake"

        def decide_intake(self, tenant: str, pause: bool = False):
            nonlocal active_mutations, max_active_same_tenant_mutations
            if tenant == "tenant-a":
                with mut_lock:
                    active_mutations += 1
                    max_active_same_tenant_mutations = max(
                        max_active_same_tenant_mutations, active_mutations
                    )
                if pause:
                    mut_entered.set()
                    assert mut_release.wait(5)
                with mut_lock:
                    active_mutations -= 1
            else:
                other_tenant_mut_entered.set()
            return f"decided:{tenant}"

    resolver = DurableTenantServiceResolver(
        _ConcMemoryDomainRepo(),
        factory=lambda state, tenant: _Svc(),
        exporter=lambda svc: {},
        mutating_methods={"decide_intake"},
        concurrent_reads=dict.fromkeys(("listing_history", "get_intake"), lambda *_: _Svc()),
    )

    with ThreadPoolExecutor(max_workers=read_count + 4) as pool:
        read_futs = [
            pool.submit(lambda: resolver(_conc_dummy_request("tenant-a")).listing_history())
            for _ in range(read_count)
        ]
        assert all_reads_entered.wait(5), "not all reads reached barrier"
        get_fut = pool.submit(lambda: resolver(_conc_dummy_request("tenant-a")).get_intake())
        decide_fut = pool.submit(
            lambda: resolver(_conc_dummy_request("tenant-a")).decide_intake("tenant-a")
        )
        assert get_fut.result(timeout=5) == "intake"
        assert decide_fut.result(timeout=5) == "decided:tenant-a"
        release_reads.set()
        assert [f.result(timeout=5) for f in read_futs] == ["history"] * read_count

        m1 = pool.submit(
            lambda: resolver(_conc_dummy_request("tenant-a")).decide_intake("tenant-a", pause=True)
        )
        assert mut_entered.wait(5)
        m2 = pool.submit(
            lambda: resolver(_conc_dummy_request("tenant-a")).decide_intake("tenant-a", pause=False)
        )
        m_other = pool.submit(
            lambda: resolver(_conc_dummy_request("tenant-b")).decide_intake("tenant-b", pause=False)
        )
        assert other_tenant_mut_entered.wait(5)
        assert m_other.result(timeout=5) == "decided:tenant-b"
        assert not m2.done()
        mut_release.set()
        assert m1.result(timeout=5) == "decided:tenant-a"
        assert m2.result(timeout=5) == "decided:tenant-a"
        assert max_active_same_tenant_mutations == 1


def _conc_pg_ready_env(intake_blank_db, monkeypatch):
    db = intake_blank_db
    _upgrade(db, "head")
    apply_upgrade_to_database(db.url())
    policy = _workflow_row()
    params = deepcopy(policy.parameters)
    params["assignee_role_bindings"]["site-reviewer"] = Role.SITE_REVIEWER.value
    with db.connect() as conn:
        _seed_identities(conn)
        _insert_policy(conn, replace(policy, parameters=params))
        _insert_policy(conn, _calendar_row(at=AT))
        _insert_policy(conn, _audit_retention_row())
        for role in (Role.SITE_REVIEWER, Role.EXPANSION_USER):
            conn.execute(
                "INSERT INTO identity.account_roles(account_id,role,granted_by) "
                "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (APPROVER, role.value, "isolated-concurrency-test"),
            )
        conn.execute(
            "INSERT INTO core.tenants(tenant_id,tenant_name) VALUES (%s,%s)",
            (OTHER_TENANT, "isolated-other-tenant"),
        )
        conn.execute(
            "INSERT INTO identity.accounts(account_id,tenant_id,username,email,status,created_by) "
            "VALUES (%s,%s,%s,%s,'active','isolated-concurrency-test')",
            (_CONC_OTHER_MANAGER, OTHER_TENANT, "other-mgr", "other-mgr@example.invalid"),
        )
        for role in (Role.SITE_REVIEWER, Role.EXPANSION_USER):
            conn.execute(
                "INSERT INTO identity.account_roles(account_id,role,granted_by) "
                "VALUES (%s,%s,%s)",
                (_CONC_OTHER_MANAGER, role.value, "isolated-concurrency-test"),
            )
        conn.execute(
            "INSERT INTO identity.account_scopes(account_id) VALUES (%s)",
            (_CONC_OTHER_MANAGER,),
        )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.astimezone(tz or UTC)

    monkeypatch.setattr(network_listings, "datetime", Clock)
    bundle = _bundle(db, monkeypatch)
    return db, bundle


def _conc_manager_headers(actor=APPROVER, *, tenant=TENANT, key=None, version=None):
    headers = {
        **_headers(actor, tenant=tenant, key=key or f"conc-{uuid4().hex[:12]}"),
        "x-roles": "site_reviewer,expansion_user",
        "x-operator-role": "expansion-manager",
    }
    if version is not None:
        headers["If-Match"] = f'W/"{version}"'
    return headers


def _conc_seed_review_intake(bundle, *, tenant=TENANT, suffix="c", rent=55000, photos=None):
    store = bundle.assisted_intake_store
    if tenant == TENANT:
        intake_id = _seed_historical_submission(bundle, f"https://rent.591.com.tw/{suffix}")["id"]
    else:
        intake_id = str(uuid4())
        now = AT.isoformat().replace("+00:00", "Z")
        store.refresh(tenant)
        with store.transaction():
            store.intakes[intake_id] = {
                "intake_id": intake_id,
                "id": intake_id,
                "scope": {"tenant_id": tenant},
                "submitted_by": _CONC_OTHER_MANAGER,
                "submitted_at": now,
                "updated_at": now,
                "last_observed_at": now,
                "state": "NEEDS_REVIEW",
                "intake_method": "URL",
                "version": 2,
                "original_url": f"https://rent.591.com.tw/{suffix}",
                "canonical_url": f"https://rent.591.com.tw/{suffix}",
                "source_id": "synthetic.retained-source",
                "policy_state": "APPROVED_RETRIEVAL",
                "correlation_id": str(uuid4()),
                "fields": [],
                "audit": [],
                "processing_history": [],
                "operator_presentation": {
                    "id": intake_id,
                    "tenantId": tenant,
                    "stage": "NEEDS_REVIEW",
                    "version": 2,
                    "sourceId": "synthetic.retained-source",
                    "originalUrl": f"https://rent.591.com.tw/{suffix}",
                    "canonicalUrl": f"https://rent.591.com.tw/{suffix}",
                    "parsedFields": {},
                    "matchResult": None,
                    "auditEvents": [],
                },
            }
            store.flush()
    store.refresh(tenant)
    with store.transaction():
        row = store.intakes[intake_id]
        row["state"] = "NEEDS_REVIEW"
        row["version"] = 2
        row["operator_presentation"]["parsedFields"] = {
            "address": {
                "key": "address",
                "label": "address",
                "sourceValue": f"台北市信義區松仁路100號1F-{suffix}",
                "normalizedValue": f"台北市信義區松仁路100號1F-{suffix}",
                "correctedValue": None,
                "correctionReason": None,
                "identity": True,
                "lowConfidence": False,
            },
            "rent": {
                "key": "rent",
                "label": "rent",
                "sourceValue": rent,
                "normalizedValue": rent,
                "correctedValue": None,
                "correctionReason": None,
                "identity": True,
                "lowConfidence": False,
            },
            "areaPing": {
                "key": "areaPing",
                "label": "areaPing",
                "sourceValue": 20,
                "normalizedValue": 20,
                "correctedValue": None,
                "correctionReason": None,
                "identity": True,
                "lowConfidence": False,
            },
            "floor": {
                "key": "floor",
                "label": "floor",
                "sourceValue": "1F",
                "normalizedValue": "1F",
                "correctedValue": None,
                "correctionReason": None,
                "identity": False,
                "lowConfidence": False,
            },
        }
        if photos is not None:
            row["operator_presentation"]["parsedFields"]["photos"] = {
                "key": "photos", "normalizedValue": photos, "correctedValue": None,
            }
        store.flush()
    return intake_id


def _conc_decide_body(action="create", reason="Isolated concurrency test decision"):
    return {
        "action": action,
        "reason": reason,
        "riskSummary": "Isolated concurrency risk acknowledgement",
        "riskAcknowledged": True,
    }


class _ConcTimedLock:
    """A lock the product chose, with the time each caller waited for it."""

    def __init__(self, lock, waited) -> None:
        self._lock, self._waited = lock, waited

    def acquire(self, *args, **kwargs):
        started = time.monotonic()
        try:
            return self._lock.acquire(*args, **kwargs)
        finally:
            self._waited(started)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _conc_measure(monkeypatch, bundle, resolver) -> list[dict]:
    """Time the steps of each call while the product's own ``_invoke`` runs them.

    Nothing here decides whether a lock is taken, so a resolver that locks every
    read again is measured, and fails, as it is. ``engine_lock_ms`` is the wait
    for the process-wide lock of the SQL engine, ``db_ms`` the time inside the
    ``sql_count`` PostgreSQL statements; they are parts of the steps around them.
    """
    import psycopg

    records: list[dict] = []
    local = threading.local()

    def add(step: str, started: float) -> None:
        record = getattr(local, "record", None)
        if record is not None:
            record[step] = record.get(step, 0.0) + (time.monotonic() - started) * 1000

    def timed(step: str, call):
        def run(*args, **kwargs):
            started = time.monotonic()
            try:
                return call(*args, **kwargs)
            finally:
                add(step, started)

        return run

    invoke, lock_for, transaction = resolver._invoke, resolver._lock_for, resolver._mutation_transaction

    def recorded(tenant_id, method_name, *args, **kwargs):
        started = time.monotonic()
        local.record = {"tenant": tenant_id, "method": method_name}
        records.append(local.record)
        try:
            return invoke(tenant_id, method_name, *args, **kwargs)
        finally:
            add("total_ms", started)
            local.record = None

    @contextmanager
    def timed_transaction(tenant_id, method_name):
        started = time.monotonic()
        with transaction(tenant_id, method_name):
            add("tx_enter_ms", started)
            yield
            started = time.monotonic()
        add("tx_commit_ms", started)

    monkeypatch.setattr(resolver, "_invoke", recorded)
    monkeypatch.setattr(resolver, "_lock_for", lambda tenant_id: _ConcTimedLock(
        lock_for(tenant_id), partial(add, "tenant_lock_ms")))
    monkeypatch.setattr(resolver, "_mutation_transaction", timed_transaction)
    monkeypatch.setattr(resolver._repository, "load", timed("load_ms", resolver._repository.load))
    monkeypatch.setattr(resolver, "_factory", timed("factory_ms", resolver._factory))
    for method, factory in getattr(resolver, "_concurrent_reads", {}).items():
        monkeypatch.setitem(resolver._concurrent_reads, method, timed("factory_ms", factory))
    monkeypatch.setattr(resolver, "_invoke_service", timed("service_ms", resolver._invoke_service))
    monkeypatch.setattr(bundle.engine._lock, "_lock", _ConcTimedLock(
        bundle.engine._lock._lock, partial(add, "engine_lock_ms")))
    execute = timed("db_ms", psycopg.Connection.execute)

    def counted(*args, **kwargs):
        record = getattr(local, "record", None)
        if record is not None:
            record["sql_count"] = record.get("sql_count", 0) + 1
        return execute(*args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", counted)
    return records


def _conc_client(bundle, monkeypatch) -> tuple[TestClient, DurableTenantServiceResolver]:
    """The production router composition and the listing resolver it built."""
    captured: list[DurableTenantServiceResolver] = []
    create = routes.create_network_listings_sub_router

    def capture(*args, **kwargs):
        captured.append(kwargs["service_resolver"])
        return create(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(routes, "create_network_listings_sub_router", capture)
        client = TestClient(workflow._client(bundle).app, raise_server_exceptions=False)
    resolver, = captured
    return client, resolver


def _conc_decide(client, intake_id, *, actor=APPROVER, tenant=TENANT, version=2, key=None, **body):
    return client.post(
        f"{BASE}/intake/{intake_id}/decide",
        json={**_conc_decide_body(), **body},
        headers=_conc_manager_headers(actor, tenant=tenant, version=version, key=key),
    )


def _conc_listing(client, bundle, *, actor=APPROVER, tenant=TENANT, suffix, photos=None) -> str:
    """A listing created by the product's own decision."""
    intake_id = _conc_seed_review_intake(bundle, tenant=tenant, suffix=suffix, photos=photos)
    response = _conc_decide(client, intake_id, actor=actor, tenant=tenant)
    assert response.status_code == 200, response.text
    return response.json()["matchResult"]["targetListingId"]


def _conc_persisted_intake(bundle, intake_id: str, tenant: str = TENANT) -> dict:
    store = bundle.assisted_intake_store
    store.refresh(tenant)
    row = store.intakes[intake_id]
    return deepcopy(row)


def _conc_business_snapshot(bundle) -> dict:
    """Every business row, the tenant aggregate, replays and sequences included."""
    return {**_business_rows(bundle.engine), **_rows(bundle.engine)}


def _conc_after_query(monkeypatch, engine, matches, act=None, *, occurrence=1) -> list[str]:
    """Run ``act`` right after one of this thread's queries that ``matches``.

    The reader is then between two of its own statements, wherever the product
    puts them. ``act`` writes through another engine, as another process would.
    Returns the matching statements seen so far.
    """
    query, query_one, reader, seen = engine.query, engine.query_one, threading.get_ident(), []

    def watched(run):
        def call(sql, params=()):
            rows = run(sql, params)
            if threading.get_ident() == reader and matches(sql, params):
                seen.append(sql)
                if act is not None and len(seen) == occurrence:
                    act()
            return rows

        return call

    monkeypatch.setattr(engine, "query", watched(query))
    monkeypatch.setattr(engine, "query_one", watched(query_one))
    return seen


@live
@pytest.mark.parametrize("read_count", [0, 4, 8])
def test_postgres_decide_does_not_queue_behind_concurrent_same_tenant_slow_reads(
    intake_blank_db, monkeypatch, read_count
) -> None:
    """Decisions finish while every read is still inside its method.

    The proof is the order of events, not a duration: no read may return before
    both decisions have. A resolver that locks each read lets only one of them
    in, so the reads never all arrive.
    """
    _, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    release = threading.Event()
    try:
        client, _ = _conc_client(bundle, monkeypatch)
        seed_intake = _conc_seed_review_intake(bundle, suffix="held-seed")
        seeded = _conc_decide(client, seed_intake)
        assert seeded.status_code == 200, seeded.text
        listing_id = seeded.json()["matchResult"]["targetListingId"]
        target_intake = _conc_seed_review_intake(bundle, suffix="held-target")
        other_intake = _conc_seed_review_intake(bundle, tenant=OTHER_TENANT, suffix="held-other")
        other = {"actor": _CONC_OTHER_MANAGER, "tenant": OTHER_TENANT}
        assert client.get(
            f"{BASE}/intake/{target_intake}",
            headers=_conc_manager_headers(_CONC_OTHER_MANAGER, tenant=OTHER_TENANT),
        ).status_code == 404
        assert _conc_decide(client, target_intake, **other).status_code == 404

        inside = threading.Semaphore(0)
        returned: list[str] = []

        def held(method):
            original = getattr(NetworkListingService, method)

            def run(self, *args, **kwargs):
                if method != "get_intake" or args == (seed_intake,):
                    inside.release()
                    assert release.wait(60), "held reads were never released"
                return original(self, *args, **kwargs)

            return run

        for method in ("listing_history", "snapshot", "list_intakes", "get_intake"):
            monkeypatch.setattr(NetworkListingService, method, held(method))
        urls = [f"{BASE}/listings/{listing_id}/history", BASE, f"{BASE}/intake", f"{BASE}/intake/{seed_intake}"]

        def read(index):
            response = client.get(urls[index % len(urls)], headers=_conc_manager_headers(MANAGER))
            returned.append("read")
            assert response.status_code == 200, response.text
            return response

        with ThreadPoolExecutor(max_workers=max(read_count, 1)) as pool:
            try:
                reads = [pool.submit(read, index) for index in range(read_count)]
                for _ in reads:
                    assert inside.acquire(timeout=20), "a slow read kept the other reads waiting"
                decided = _conc_decide(client, target_intake)
                other_decided = _conc_decide(client, other_intake, **other)
                returned.append("decisions")
            finally:
                release.set()
            responses = [future.result(timeout=60) for future in reads]

        assert returned == ["decisions", *["read"] * read_count]
        for response in (decided, other_decided):
            assert response.status_code == 200, response.text
            assert (response.json()["stage"], response.json()["version"]) == ("READY", 3)
        assert [response.status_code for response in responses] == [200] * read_count
        for intake_id, tenant in ((target_intake, TENANT), (other_intake, OTHER_TENANT)):
            persisted = _conc_persisted_intake(bundle, intake_id, tenant)
            assert (persisted["state"], persisted["version"]) == ("READY", 3)
            assert [event["action"] for event in persisted["operator_presentation"]["auditEvents"]] == [
                "intake.decide.create"]
    finally:
        release.set()
        bundle.engine.close()


_CONC_TIMING_ROUNDS = 3


@live
def test_postgres_decide_timing_beside_slow_reads_is_recorded(
    intake_blank_db, monkeypatch, record_property
) -> None:
    """Record where a decision spends its time beside 0, 4 and 8 slow reads.

    Each read sleeps 0.3 s inside ``listing_history``, as in the diagnosis of the
    original card. The decision is sent once every reader has called the
    resolver and one of them is inside that method, so the others are still
    loading or waiting. The durations are evidence and are never judged here,
    because a busy host changes them; the test above proves the order. This file
    also runs on a tree from before ``concurrent_reads``: run this test with
    ``-s`` on both, one after the other, and compare the ``CONC_TIMING`` lines.
    """
    _, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    try:
        client, resolver = _conc_client(bundle, monkeypatch)
        managers = {TENANT: APPROVER, OTHER_TENANT: _CONC_OTHER_MANAGER}
        listings = {
            tenant: _conc_listing(client, bundle, actor=actor, tenant=tenant, suffix=f"timing-{actor[-3:]}")
            for tenant, actor in managers.items()
        }
        cells = [(tenant, reads) for tenant in managers for reads in (0, 4, 8)]
        targets = [
            (*cell, _conc_seed_review_intake(bundle, suffix=f"timing-{turn}-{index}"))
            for turn in range(_CONC_TIMING_ROUNDS) for index, cell in enumerate(cells)
        ]
        called, inside = threading.Semaphore(0), threading.Semaphore(0)
        history = NetworkListingService.listing_history

        def slow_history(self, **kwargs):
            inside.release()
            time.sleep(0.3)
            return history(self, **kwargs)

        monkeypatch.setattr(NetworkListingService, "listing_history", slow_history)
        records = _conc_measure(monkeypatch, bundle, resolver)
        measured_invoke = resolver._invoke

        def arriving(tenant_id, method_name, *args, **kwargs):
            if method_name == "get_listing":
                called.release()
            return measured_invoke(tenant_id, method_name, *args, **kwargs)

        monkeypatch.setattr(resolver, "_invoke", arriving)
        walls: dict[tuple[str, int], list[float]] = {}
        for tenant, reads, intake_id in targets:
            records.clear()
            with ThreadPoolExecutor(max_workers=max(reads, 1)) as pool:
                futures = [pool.submit(
                    client.get, f"{BASE}/listings/{listings[tenant]}/history",
                    headers=_conc_manager_headers(managers[tenant], tenant=tenant),
                ) for _ in range(reads)]
                for _ in futures:
                    assert called.acquire(timeout=60)
                if reads:
                    assert inside.acquire(timeout=60)
                started = time.monotonic()
                decided = _conc_decide(client, intake_id)
                wall_ms = (time.monotonic() - started) * 1000
                assert [future.result(timeout=60).status_code for future in futures] == [200] * reads
            while inside.acquire(blocking=False):
                pass
            assert decided.status_code == 200, decided.text
            assert decided.json()["version"] == 3
            events = _conc_persisted_intake(bundle, intake_id)["operator_presentation"]["auditEvents"]
            assert [event["action"] for event in events] == ["intake.decide.create"]
            steps = {record["method"]: {key: round(value, 1) for key, value in record.items()
                                        if key.endswith(("_ms", "_count"))}
                     for record in records if record["tenant"] == TENANT
                     and record["method"] in {"get_intake", "decide_intake"}}
            assert set(steps) == {"get_intake", "decide_intake"}
            readers = "same-tenant" if tenant == TENANT else "other-tenant"
            walls.setdefault((readers, reads), []).append(wall_ms)
            print("CONC_TIMING", json.dumps({"readers": readers, "reads": reads,
                                             "decide_request_ms": round(wall_ms, 1), **steps}), flush=True)
        for (readers, reads), values in walls.items():
            row = {"readers": readers, "reads": reads, "rounds_ms": [round(value, 1) for value in values],
                   "median_ms": round(sorted(values)[len(values) // 2], 1)}
            record_property(f"{readers}-{reads}", json.dumps(row))
            print("CONC_MEDIAN", json.dumps(row), flush=True)
    finally:
        bundle.engine.close()


# method, the later query it stops before, and the decision that commits there.
_CONC_MOMENTS = {
    "snapshot": [("snapshot", step, "create") for step in (
        "_load_intakes", "_load_listings", "_load_candidates")],
    "listing": [(method, "_load_listings", "revise") for method in (
        "get_listing", "_listing", "listing_history", "admit_geocode_search")],
    "intake": [(method, "_load_intakes", "create") for method in (
        "get_intake", "list_intakes", "read_intakes")],
}


@live
@pytest.mark.parametrize("group", sorted(_CONC_MOMENTS))
def test_postgres_every_concurrent_read_answers_from_one_moment(intake_blank_db, monkeypatch, group) -> None:
    """A decision that commits while a read is loading is seen whole or not at all.

    Each read stops before one of its later queries until another process has
    committed a decision, which no lock of this process can keep out. The rows
    it loaded must then be exactly the tenant's from before or after that
    decision, for every concurrent read, and so must its answer.
    """
    assert {method for cases in _CONC_MOMENTS.values() for method, _, _ in cases} == _CONC_EXPECTED_READS
    from shared.infrastructure.object_store.client import InMemoryObjectStore

    db, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    replica = _bundle(db, monkeypatch)
    resume = threading.Event()
    try:
        client, resolver = _conc_client(bundle, monkeypatch)
        elsewhere = workflow._client(replica)
        objects = InMemoryObjectStore()
        monkeypatch.setattr(NetworkListingService, "_get_snapshot_service",
                            lambda _self: SimpleNamespace(object_store=objects))

        def photo(index):
            content = b"\xff\xd8\xff\xe0" + f"synthetic-photo-{index}".encode()
            digest = hashlib.sha256(content).hexdigest()
            key = f"tenants/{TENANT}/listing-photos/{digest}.jpg"
            objects.upload_object(TENANT, "taiwan-snapshots", key, content, "image/jpeg")
            return {"object_uri": f"gs://taiwan-snapshots/{key}", "content_sha256": digest}

        listing_id = _conc_listing(client, bundle, suffix="moment-seed", photos=[photo("seed")])
        manager = Principal(subject_id=APPROVER, roles=frozenset({Role.SITE_REVIEWER}), authenticated=True,
                            scope=Scope(tenant_id=TENANT))

        def answer(method, intake_id):
            service = resolver(_conc_dummy_request(TENANT))
            try:
                return {
                    "snapshot": lambda: service.snapshot(tenant_id=TENANT),
                    "get_listing": lambda: service.get_listing(listing_id),
                    "_listing": lambda: service._listing(listing_id),
                    "listing_history": lambda: service.listing_history(principal=manager, listing_id=listing_id),
                    "read_intakes": lambda: service.read_intakes(intake_id)[0],
                    "list_intakes": lambda: service.list_intakes(tenant_id=TENANT),
                    "get_intake": lambda: service.get_intake(intake_id),
                    "admit_geocode_search": lambda: service.admit_geocode_search(
                        address="台北市信義區松仁路1號", actor_role_id="site_reviewer", actor_name=APPROVER),
                }[method]()
            except network_listings.NetworkListingNotFound as exc:
                return str(exc)

        def rows():
            return resolver._factory(resolver._repository.load(TENANT), TENANT).export_state()

        local = threading.local()
        paused = threading.Event()
        served: list[dict] = []

        def pausing(step):
            original = getattr(NetworkListingService, step)

            def run(self, *args):
                if getattr(local, "pause_before", None) == step:
                    local.pause_before = None
                    paused.set()
                    assert resume.wait(60), "the paused read was never resumed"
                return original(self, *args)

            return run

        for step in ("_load_intakes", "_load_listings", "_load_candidates"):
            monkeypatch.setattr(NetworkListingService, step, pausing(step))
        invoke_service = resolver._invoke_service

        def serving(service, tenant_id, method_name, args, kwargs):
            if getattr(local, "reading", False):
                served.append(deepcopy(service._state))
            return invoke_service(service, tenant_id, method_name, args, kwargs)

        monkeypatch.setattr(resolver, "_invoke_service", serving)

        def read(method, step, intake_id):
            local.reading, local.pause_before = True, step
            return answer(method, intake_id)

        # A read that answers alike before and after proves nothing by its answer.
        unchanged = {("admit_geocode_search", "revise")}
        with ThreadPoolExecutor(max_workers=1) as pool:
            for index, (method, step, action) in enumerate(_CONC_MOMENTS[group]):
                case = (method, step, action)
                intake_id = _conc_seed_review_intake(
                    bundle, suffix=f"moment-{index}", rent=60000 + index, photos=[photo(index)])
                before = rows(), answer(method, intake_id)
                paused.clear()
                resume.clear()
                served.clear()
                reading = pool.submit(read, method, step, intake_id)
                assert paused.wait(60), case
                decided = _conc_decide(elsewhere, intake_id, action=action, targetListingId=listing_id)
                resume.set()
                result = reading.result(timeout=60)
                assert decided.status_code == 200, (case, decided.text)
                after = rows(), answer(method, intake_id)
                assert before[0] != after[0], case
                assert (before[1] == after[1]) is ((method, action) in unchanged), case
                state, = served
                assert {"assistedIntakes", "listings", "candidates"} & state.keys() == {
                    {"intakes": "assistedIntakes"}.get(rows_name, rows_name)
                    for rows_name in NetworkListingService.PLAIN_READS[method] if rows_name != "native"}, case
                if method in {"get_listing", "_listing", "listing_history"}:
                    # These load their one listing only.
                    for whole in (before[0], after[0]):
                        whole["listings"] = [row for row in whole["listings"] if row["id"] == listing_id]
                assert state in [{key: whole[key] for key in state} for whole in (before[0], after[0])], case
                assert result in (before[1], after[1]), case

                # Whatever the read showed, the version it showed cannot be written again.
                settled = _business_rows(bundle.engine)["documents"]
                assert _conc_decide(client, intake_id, action="reject").status_code == 409, case
                assert _business_rows(bundle.engine)["documents"] == settled, case

        history = answer("listing_history", None)
        assert history["photos"]["current"] == history["photos"]["history"][-1]
        digest = history["photos"]["current"]["photos"][0]["contentSha256"]
        for path in ("history", f"photos/{digest}"):
            url = f"{BASE}/listings/{listing_id}/{path}"
            assert client.get(url, headers=_conc_manager_headers()).status_code == 200
            assert client.get(url, headers=_conc_manager_headers(
                _CONC_OTHER_MANAGER, tenant=OTHER_TENANT)).status_code == 404
    finally:
        resume.set()
        replica.engine.close()
        bundle.engine.close()


@live
def test_postgres_intake_reads_never_mix_a_v1_assignment_with_another_sla(intake_blank_db, monkeypatch) -> None:
    """A V1 transfer or completion between the Assignment and SLA rows is whole.

    V1 commands change both in one transaction and never touch the Operator
    aggregate or its tenant lock.
    """
    db, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    monkeypatch.setattr(workflow.listings, "datetime", network_listings.datetime)
    replica = _bundle(db, monkeypatch)
    try:
        client, resolver = _conc_client(bundle, monkeypatch)
        v1 = workflow._client(replica)
        commands = iter(range(1000))

        def command(method, path, actor, version, **body):
            response = v1.request(method, f"/api/v1/{path}", json={"reason": "Synthetic V1 command", **body}, headers={
                **_headers(actor, key=f"conc-v1-command-{next(commands):04d}"), "If-Match": f'W/"{version}"'})
            assert response.status_code == 200, response.text
            return response.json()

        def of_assignments(_sql, params):
            return "assisted_intake.assignments" in params

        def moment(row):
            return tuple(row[key] for key in (
                "assignmentVersion", "assignmentStatus", "ownerSubjectId", "slaVersion", "slaState", "dueAt"))

        for method in ("snapshot", "list_intakes", "read_intakes", "get_intake"):
            intake_id = _conc_seed_review_intake(bundle, suffix=f"v1-{method}")

            def read(method=method, intake_id=intake_id):
                service = resolver(_conc_dummy_request(TENANT))
                shown = {
                    "snapshot": lambda: service.snapshot(tenant_id=TENANT)["assistedIntakes"],
                    "list_intakes": lambda: service.list_intakes(tenant_id=TENANT),
                    "read_intakes": lambda: service.read_intakes(intake_id)[0],
                    "get_intake": lambda: [service.get_intake(intake_id)],
                }[method]()
                return moment(next(row for row in shown if row["id"] == intake_id))

            retained = client.get(f"{BASE}/intake/{intake_id}", headers=_headers()).json()
            assignment = f"assignments/{retained['assignmentId']}/actions"
            due = datetime.fromisoformat(retained["dueAt"].replace("Z", "+00:00"))
            assigned = command("PUT", f"intakes/{intake_id}/assignment", MANAGER, retained["version"], owner_subject_id=OWNER,
                               owner_role="expansion-staff", due_at=retained["dueAt"])
            held: dict = {}

            def transfer(assignment=assignment, due=due, version=assigned["version"], held=held):
                held.update(command(
                    "POST", f"{assignment}/transfer", OWNER, version, target_owner_subject_id=MANAGER,
                    target_owner_role="site-reviewer", handoff_note="Synthetic handoff",
                    due_at=(due + timedelta(days=1)).isoformat().replace("+00:00", "Z")))

            def complete(assignment=assignment, held=held):
                command("POST", f"{assignment}/complete", MANAGER, held["version"])

            for act in (transfer, complete):
                with monkeypatch.context() as patch:
                    loads = _conc_after_query(patch, bundle.engine, of_assignments)
                    before = read()
                # The last load of the assignments is the one the read answers from.
                with monkeypatch.context() as patch:
                    interrupted = _conc_after_query(
                        patch, bundle.engine, of_assignments, act, occurrence=len(loads))
                    shown = read()
                after = read()
                assert len(interrupted) >= len(loads) > 0, (method, act.__name__)
                changed = [old != new for old, new in zip(before, after, strict=True)]
                assert any(changed[:3]) and any(changed[3:]), (method, act.__name__, before, after)
                assert shown in (before, after), (method, act.__name__, before, shown, after)
                if act is transfer:
                    held.update(command("POST", f"{assignment}/claim", MANAGER, held["version"]))
                    # Completion needs the case itself to be over.
                    command("POST", f"intakes/{intake_id}/actions/cancel", MANAGER,
                            _conc_persisted_intake(bundle, intake_id)["version"])
    finally:
        replica.engine.close()
        bundle.engine.close()


def _conc_native_listing(db) -> dict:
    """A synthetic SQL listing with the promotion and candidate that show it on the Radar."""
    from tests.integration.test_operator_intake_promotion_postgresql import (
        _seed_native_ready_intake,
    )

    ids = _seed_native_ready_intake(db)
    with db.connect(autocommit=False) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (TENANT,))
        promotion, candidate = str(uuid4()), str(uuid4())
        conn.execute(
            "INSERT INTO expansion.promotion_decisions (promotion_decision_id,tenant_id,intake_id,listing_id,"
            "property_id,target_format_code,status,proposer_subject_id,reviewer_subject_id,reason,"
            "gate_snapshot,candidate_site_id) "
            "VALUES (%s,%s,%s,%s,%s,'ODAY_G2','CANDIDATE_CREATED',%s,%s,'Synthetic promotion','{}'::jsonb,%s)",
            (promotion, TENANT, ids["intake_id"], ids["listing_id"], ids["property_id"], MANAGER, APPROVER, candidate))
        conn.execute(
            "INSERT INTO expansion.candidate_sites (candidate_site_id,tenant_id,property_id,source_listing_id,"
            "promotion_decision_id,target_format_code,status) VALUES (%s,%s,%s,%s,%s,'ODAY_G2','NEW')",
            (candidate, TENANT, ids["property_id"], ids["listing_id"], promotion))
        conn.commit()
    return ids


def _conc_publish_native_revision(db, ids, number, *, move_listing) -> None:
    """Commit one revision, and a correction of the one before it, as another process.

    ``move_listing`` also points the listing at it, as the real writer does; the
    rows alone are what a reader could meet between two history statements.
    """
    with db.connect(autocommit=False) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (TENANT,))
        revision = str(uuid4())
        conn.execute(
            "INSERT INTO intake.human_corrections (tenant_id,intake_id,listing_id,source_snapshot_id,field_path,"
            "field_classification,corrected_value,after_effective_value,reason,proposed_by,reviewed_by,status,reviewed_at) "
            "SELECT tenant_id,%s,listing_id,source_snapshot_id,'rent','INTERNAL',effective_values->'rent',"
            "effective_values->'rent','Synthetic applied correction',%s,%s,'APPLIED',created_at "
            "FROM expansion.listing_revisions WHERE listing_id=%s AND revision_no=%s",
            (ids["intake_id"], MANAGER, APPROVER, ids["listing_id"], number - 1))
        conn.execute(
            "INSERT INTO expansion.listing_revisions (listing_revision_id,tenant_id,listing_id,revision_no,"
            "revision_kind,source_snapshot_id,normalized_values,effective_values,material_fingerprint,created_by,created_at) "
            "SELECT %s,tenant_id,listing_id,revision_no+1,'CONTENT_CHANGED',source_snapshot_id,normalized_values,"
            "effective_values || jsonb_build_object('rent', (effective_values->>'rent')::int + 1000),%s,created_by,"
            "created_at + interval '1 second' "
            "FROM expansion.listing_revisions WHERE listing_id=%s AND revision_no=%s",
            (revision, hashlib.sha256(revision.encode()).hexdigest(), ids["listing_id"], number - 1))
        if move_listing:
            conn.execute("UPDATE expansion.listings SET current_revision_id=%s, version=version+1 WHERE listing_id=%s",
                         (revision, ids["listing_id"]))
        conn.commit()


@live
@pytest.mark.parametrize("moment", ["before the listing is locked", "before the history", "inside the history"])
def test_postgres_native_history_never_mixes_two_published_versions(intake_blank_db, monkeypatch, moment) -> None:
    """A native revision and correction committed during a read are whole or absent."""
    db, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    try:
        ids = _conc_native_listing(db)
        listing_id = ids["listing_id"]
        _, resolver = _conc_client(bundle, monkeypatch)
        manager = Principal(subject_id=APPROVER, roles=frozenset({Role.SITE_REVIEWER}), authenticated=True,
                            scope=Scope(tenant_id=TENANT))
        rents: list[int] = []
        invoke_service = resolver._invoke_service

        def serving(service, *args):
            rents.extend(row["rentPerMonth"] for row in service._state["listings"])
            return invoke_service(service, *args)

        monkeypatch.setattr(resolver, "_invoke_service", serving)

        def read():
            return resolver(_conc_dummy_request(TENANT)).listing_history(principal=manager, listing_id=listing_id)

        before = read()
        assert [row["changeKind"] for row in before["versions"]] == ["CREATED"]
        with ThreadPoolExecutor(1) as pool:
            writers = []

            def publish():
                writers.append(pool.submit(
                    _conc_publish_native_revision, db, ids, 2, move_listing=moment != "inside the history"))
                # The real writer waits for the listing row once the read has
                # locked it; otherwise it has committed when the read goes on.
                wait(writers, timeout=2)

            with monkeypatch.context() as patch:
                if moment == "before the history":
                    history = DurableListingRepository.native_listing_history
                    patch.setattr(DurableListingRepository, "native_listing_history",
                                  lambda self, wanted: (publish(), history(self, wanted))[1])
                else:
                    marker = ("FROM expansion.listing_revisions WHERE tenant_id=? AND listing_id=? ORDER BY"
                              if moment == "inside the history" else "FROM durable_documents")
                    _conc_after_query(patch, bundle.engine, lambda sql, _params: marker in sql, publish)
                shown = read()
            writer, = writers
            writer.result(timeout=60)
        after = read()
        assert [row["changeKind"] for row in after["versions"]] == ["CREATED", "CONTENT_CHANGED"]
        assert before["versions"][0] != after["versions"][0], "the correction belongs to the first version"
        assert shown == (after if moment == "before the listing is locked" else before)
        # The listing row and the history beside it are from that same moment.
        assert rents == ([54000, 55000, 55000] if moment == "before the listing is locked"
                         else [54000, 54000, 54000 if moment == "inside the history" else 55000])
    finally:
        bundle.engine.close()


@live
def test_postgres_read_refused_by_every_snapshot_is_unavailable(intake_blank_db, monkeypatch) -> None:
    """A row lock the snapshot refuses starts the load again, and only so often."""
    db, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    replica = _bundle(db, monkeypatch)
    try:
        client, resolver = _conc_client(bundle, monkeypatch)
        listing_id = _conc_listing(client, bundle, suffix="refused")
        load, refusals, loads = resolver._concurrent_reads["get_listing"], 2, []

        def locking(*args):
            loads.append(len(loads))
            if len(loads) <= refusals:
                replica.engine.execute("UPDATE durable_documents SET created_at = created_at")
            bundle.engine.query("SELECT doc_id FROM durable_documents FOR SHARE")
            return load(*args)

        monkeypatch.setitem(resolver._concurrent_reads, "get_listing", locking)
        assert resolver(_conc_dummy_request(TENANT)).get_listing(listing_id)["id"] == listing_id
        assert loads == [0, 1, 2]
        loads.clear()
        refusals = 99
        with pytest.raises(HTTPException) as refused:
            resolver(_conc_dummy_request(TENANT)).get_listing(listing_id)
        assert (refused.value.status_code, refused.value.detail["operation"]) == (503, "get_listing.bind")
        assert loads == [0, 1, 2]
    finally:
        replica.engine.close()
        bundle.engine.close()


@live
def test_postgres_revised_photo_waits_for_a_download_and_is_then_refused(intake_blank_db, monkeypatch) -> None:
    """A decision cannot replace a photo between its check and its download."""
    from shared.infrastructure.object_store.client import InMemoryObjectStore

    _, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    resume = threading.Event()
    try:
        client, resolver = _conc_client(bundle, monkeypatch)
        objects, order, checked = InMemoryObjectStore(), [], threading.Event()
        monkeypatch.setattr(NetworkListingService, "_get_snapshot_service",
                            lambda _self: SimpleNamespace(object_store=objects))

        def photo(name):
            content = b"\xff\xd8\xff\xe0" + name.encode()
            digest = hashlib.sha256(content).hexdigest()
            key = f"tenants/{TENANT}/listing-photos/{digest}.jpg"
            objects.upload_object(TENANT, "taiwan-snapshots", key, content, "image/jpeg")
            return {"object_uri": f"gs://taiwan-snapshots/{key}", "content_sha256": digest}

        old, new = photo("old"), photo("new")
        listing_id = _conc_listing(client, bundle, suffix="photo", photos=[old])
        revision = _conc_seed_review_intake(bundle, suffix="photo-revised", rent=61000, photos=[new])

        def get(evidence):
            return client.get(f"{BASE}/listings/{listing_id}/photos/{evidence['content_sha256']}",
                              headers=_conc_manager_headers())

        assert (get(old).status_code, get(new).status_code) == (200, 404)
        download, save = objects.download_object, resolver._repository.save

        def held(*args, **kwargs):
            checked.set()
            assert resume.wait(60), "the download was never resumed"
            content = download(*args, **kwargs)
            order.append("downloaded")
            return content

        monkeypatch.setattr(objects, "download_object", held)
        monkeypatch.setattr(resolver._repository, "save",
                            lambda *args: (save(*args), order.append("revised"))[0])
        with ThreadPoolExecutor(2) as pool:
            reading = pool.submit(get, old)
            assert checked.wait(60)
            revising = pool.submit(_conc_decide, client, revision, action="revise", targetListingId=listing_id)
            assert not wait([revising], timeout=1).done, "the photo was replaced during its download"
            resume.set()
            served, decided = reading.result(timeout=60), revising.result(timeout=60)
        assert served.status_code == 200 and hashlib.sha256(served.content).hexdigest() == old["content_sha256"]
        assert decided.status_code == 200, decided.text
        assert order == ["downloaded", "revised"]
        assert (get(old).status_code, get(new).status_code) == (404, 200)
    finally:
        resume.set()
        bundle.engine.close()


@live
def test_postgres_concurrent_reads_and_decide_preserve_single_commit_and_consistency(
    intake_blank_db, monkeypatch
) -> None:
    _, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    try:
        client = workflow._client(bundle)
        seed_intake = _conc_seed_review_intake(bundle, suffix="race-seed")
        seed_resp = client.post(
            f"{BASE}/intake/{seed_intake}/decide",
            json=_conc_decide_body(reason="seed listing"),
            headers=_conc_manager_headers(key="race-seed", version=2),
        )
        assert seed_resp.status_code == 200, seed_resp.text
        listing_id = seed_resp.json()["matchResult"]["targetListingId"]

        target_intake = _conc_seed_review_intake(bundle, suffix="race-target")
        urls = [
            f"{BASE}",
            f"{BASE}/intake",
            f"{BASE}/intake/{target_intake}",
            f"{BASE}/listings/{listing_id}/history",
        ] * 2
        gate = threading.Barrier(len(urls) + 1, timeout=15)

        def read_call(idx: int):
            gate.wait()
            return urls[idx], client.get(urls[idx], headers=_conc_manager_headers(MANAGER))

        def decide_call():
            gate.wait()
            return client.post(
                f"{BASE}/intake/{target_intake}/decide",
                json=_conc_decide_body(reason="read write race"),
                headers=_conc_manager_headers(key="race-decide", version=2),
            )

        with ThreadPoolExecutor(max_workers=len(urls) + 1) as pool:
            rfuts = [pool.submit(read_call, i) for i in range(len(urls))]
            dfut = pool.submit(decide_call)
            decide_resp = dfut.result(timeout=20)
            reads = [f.result(timeout=20) for f in rfuts]

        assert decide_resp.status_code == 200, decide_resp.text
        for url, resp in reads:
            assert resp.status_code == 200, (url, resp.status_code, resp.text)
            if url == f"{BASE}/intake/{target_intake}":
                body = resp.json()
                assert (body["stage"], body["version"]) in {
                    ("NEEDS_REVIEW", 2),
                    ("READY", 3),
                }

        persisted = _conc_persisted_intake(bundle, target_intake)
        assert persisted["state"] == "READY"
        assert persisted["version"] == 3
        events = persisted["operator_presentation"]["auditEvents"]
        assert [e["action"] for e in events] == ["intake.decide.create"]
    finally:
        bundle.engine.close()


@live
def test_postgres_concurrent_same_tenant_writes_serialize_for_same_key_and_distinct_keys(
    intake_blank_db, monkeypatch
) -> None:
    _, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    try:
        client = workflow._client(bundle)

        intake_a = _conc_seed_review_intake(bundle, suffix="same-key")
        gate_a = threading.Barrier(2, timeout=15)
        body_a = _conc_decide_body(reason="same key race")

        def send_a():
            gate_a.wait()
            return client.post(
                f"{BASE}/intake/{intake_a}/decide",
                json=body_a,
                headers=_conc_manager_headers(key="same-key-once", version=2),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(send_a)
            f2 = pool.submit(send_a)
            r1, r2 = f1.result(timeout=20), f2.result(timeout=20)
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert r1.json() == r2.json()
        persisted_a = _conc_persisted_intake(bundle, intake_a)
        assert persisted_a["version"] == 3
        assert [e["action"] for e in persisted_a["operator_presentation"]["auditEvents"]] == [
            "intake.decide.create"
        ]

        before_mismatch = _conc_business_snapshot(bundle)
        mismatch = client.post(
            f"{BASE}/intake/{intake_a}/decide",
            json=_conc_decide_body(action="reject", reason="different payload"),
            headers=_conc_manager_headers(key="same-key-once", version=2),
        )
        assert mismatch.status_code == 409, mismatch.text
        assert "IDEMPOTENCY_CONFLICT" in mismatch.text
        assert _conc_business_snapshot(bundle) == before_mismatch

        intake_b = _conc_seed_review_intake(bundle, suffix="diff-key")
        gate_b = threading.Barrier(2, timeout=15)

        def send_b(idx: int):
            gate_b.wait()
            return client.post(
                f"{BASE}/intake/{intake_b}/decide",
                json=_conc_decide_body(reason=f"distinct key {idx}"),
                headers=_conc_manager_headers(key=f"diff-key-{idx}", version=2),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            g1 = pool.submit(send_b, 1)
            g2 = pool.submit(send_b, 2)
            resps = sorted([g1.result(timeout=20), g2.result(timeout=20)], key=lambda r: r.status_code)
        assert [r.status_code for r in resps] == [200, 409], [(r.status_code, r.text) for r in resps]
        assert "VERSION_CONFLICT" in resps[1].text
        persisted_b = _conc_persisted_intake(bundle, intake_b)
        assert persisted_b["state"] == "READY"
        assert persisted_b["version"] == 3
        assert [e["action"] for e in persisted_b["operator_presentation"]["auditEvents"]] == [
            "intake.decide.create"
        ]
    finally:
        bundle.engine.close()


@live
def test_postgres_decide_reauthorization_if_match_and_rollback_remain_enforced(
    intake_blank_db, monkeypatch
) -> None:
    db, bundle = _conc_pg_ready_env(intake_blank_db, monkeypatch)
    try:
        client = workflow._client(bundle)
        intake_id = _conc_seed_review_intake(bundle, suffix="guards")
        missing = client.post(
            f"{BASE}/intake/{intake_id}/decide",
            json=_conc_decide_body(reason="missing version"),
            headers=_conc_manager_headers(key="missing-if-match"),
        )
        assert missing.status_code == 428, missing.text
        stale = client.post(
            f"{BASE}/intake/{intake_id}/decide",
            json=_conc_decide_body(reason="stale version"),
            headers=_conc_manager_headers(key="stale-if-match", version=1),
        )
        assert stale.status_code == 409, stale.text

        before_save_fail = _conc_business_snapshot(bundle)
        fail_client, resolver = _conc_client(bundle, monkeypatch)
        aggregate = resolver._repository.load(TENANT)
        shown = client.get(f"{BASE}/intake/{intake_id}", headers=_conc_manager_headers()).json()
        assert (shown["stage"], shown["version"]) == ("NEEDS_REVIEW", 2)
        orig_save = resolver._repository.save

        def boom_save(tenant, state):
            orig_save(tenant, state)
            raise RuntimeError("synthetic failure after save")

        with monkeypatch.context() as patch:
            patch.setattr(resolver._repository, "save", boom_save)
            failed = fail_client.post(
                f"{BASE}/intake/{intake_id}/decide",
                json=_conc_decide_body(reason="rollback after save"),
                headers=_conc_manager_headers(key="rollback-save", version=2),
            )
        assert failed.status_code == 503, failed.text
        assert _conc_business_snapshot(bundle) == before_save_fail
        # A new process reads the same case, aggregate and no receipt of the attempt.
        reloaded = _bundle(db, monkeypatch)
        try:
            reread, fresh = _conc_client(reloaded, monkeypatch)
            assert fresh._repository.load(TENANT) == aggregate
            assert reread.get(f"{BASE}/intake/{intake_id}", headers=_conc_manager_headers()).json() == shown
        finally:
            reloaded.engine.close()

        zone_client = TestClient(workflow._client(bundle).app, raise_server_exceptions=False)
        zone_client.headers["x-heat-zone-ids"] = "synthetic-zone-a"
        store = bundle.assisted_intake_store
        store.refresh(TENANT)
        with store.transaction():
            row = store.intakes[intake_id]
            row["version"] += 1
            row["scope"]["heat_zone_id"] = "synthetic-zone-a"
            row["operator_presentation"]["heatZoneId"] = "synthetic-zone-a"
            row["operator_presentation"]["version"] = row["version"]
            store.flush()
            observed_version = row["version"]
        before_revoke = _conc_business_snapshot(bundle)
        orig_tx = DurableTenantServiceResolver._mutation_transaction
        revoked = []

        @contextmanager
        def revoke_before_tx(self, tenant_id, method_name):
            if method_name == "decide_intake" and not revoked:
                revoked.append(True)
                admin_bundle = _bundle(db, monkeypatch)
                try:
                    admin_store = admin_bundle.assisted_intake_store
                    admin_store.refresh(TENANT)
                    with admin_store.transaction():
                        admin_row = admin_store.intakes[intake_id]
                        admin_row["version"] += 1
                        admin_row["scope"]["heat_zone_id"] = "synthetic-zone-b"
                        admin_row["operator_presentation"]["heatZoneId"] = "synthetic-zone-b"
                        admin_row["operator_presentation"]["version"] = admin_row["version"]
                        admin_store.flush()
                finally:
                    admin_bundle.engine.close()
                before_revoke["after"] = _conc_business_snapshot(bundle)
            with orig_tx(self, tenant_id, method_name):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(DurableTenantServiceResolver, "_mutation_transaction", revoke_before_tx)
            denied = zone_client.post(
                f"{BASE}/intake/{intake_id}/decide",
                json=_conc_decide_body(reason="grant revoked in flight"),
                headers=_conc_manager_headers(key="revoked-grant", version=observed_version),
            )
        assert revoked == [True]
        assert denied.status_code == 403, denied.text
        assert "SCOPE_DENIED" in denied.text
        assert _conc_business_snapshot(bundle) == before_revoke["after"]

        # The rolled back key was never spent: it now decides, and only once.
        retry = [_conc_decide(client, intake_id, key="rollback-save", version=observed_version + 1) for _ in range(2)]
        assert [response.status_code for response in retry] == [200, 200], [response.text for response in retry]
        assert retry[0].json() == retry[1].json()
        events = _conc_persisted_intake(bundle, intake_id)["operator_presentation"]["auditEvents"]
        assert [event["action"] for event in events] == ["intake.decide.create"]
    finally:
        bundle.engine.close()
