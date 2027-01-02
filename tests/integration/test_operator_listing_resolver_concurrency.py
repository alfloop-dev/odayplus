"""Concurrency and transaction-consistency checks for Operator listing_resolver."""

from __future__ import annotations

import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.app.routes.operator import create_operator_router
from apps.api.app.routes.operator_modules import (
    governance as governance_routes,
)
from apps.api.app.routes.operator_modules import (
    growth as growth_routes,
)
from apps.api.app.routes.operator_modules import (
    network_listings as listing_routes,
)
from apps.api.app.routes.operator_modules import (
    network_rebalance as rebalance_routes,
)
from apps.api.app.routes.operator_modules import (
    network_reviews as review_routes,
)
from apps.api.app.routes.operator_modules import (
    network_scoring as scoring_routes,
)
from apps.api.app.routes.operator_modules.live_service import DurableTenantServiceResolver
from modules.opsboard.application import network_listings as nl_app
from shared.auth import Role
from shared.infrastructure.persistence.assisted_listing_intake import apply_upgrade_to_database
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.repositories import (
    DurableDecisionStore,
    DurableListingRepository,
)
from tests.intake_registry_fixture import (
    APPROVER,
    AT,
    MANAGER,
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
from tests.integration.test_operator_intake_workflow_postgresql import (
    BASE,
    _client,
    _headers,
    _seed_historical_submission,
)

EXPECTED_CONCURRENT_LISTING_READS = frozenset(
    {
        "snapshot",
        "get_listing",
        "_listing",
        "listing_history",
        "listing_photo_content",
        "read_intakes",
        "list_intakes",
        "get_intake",
        "admit_geocode_search",
    }
)
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
OTHER_MANAGER = "00000000-0000-0000-0000-000000000201"
live = pytest.mark.requires_live_env


class _MemoryDomainRepo:
    domain = "test-concurrency"
    engine = None

    def load(self, tenant_id: str) -> dict:
        return {}

    def save(self, tenant_id: str, state: dict) -> None:
        pass


def _dummy_request(tenant_id: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(state=types.SimpleNamespace(operator_tenant_id=tenant_id))


def _capture_resolvers(tmp_path, monkeypatch, *, allow_test_reset: bool) -> dict[str, DurableTenantServiceResolver]:
    engine = SqliteEngine(tmp_path / f"resolvers-{allow_test_reset}.sqlite3")
    store = SqliteDocumentStore(engine)
    captured: dict[str, DurableTenantServiceResolver] = {}

    try:
        with monkeypatch.context() as patch:
            for mod, attr, key in (
                (listing_routes, "create_network_listings_sub_router", "listings"),
                (scoring_routes, "create_network_scoring_sub_router", "scoring"),
                (review_routes, "create_network_review_sub_router", "reviews"),
                (rebalance_routes, "create_network_rebalance_sub_router", "rebalance"),
                (growth_routes, "create_growth_sub_router", "growth"),
                (governance_routes, "create_governance_sub_router", "governance"),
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


# ---------------------------------------------------------------------------
# Unit / resolver contract tests
# ---------------------------------------------------------------------------


def test_resolver_rejects_overlap_between_mutating_and_concurrent_read_methods() -> None:
    with pytest.raises(ValueError, match="decide_intake"):
        DurableTenantServiceResolver(
            _MemoryDomainRepo(),
            factory=lambda state, tenant: object(),
            exporter=lambda svc: {},
            mutating_methods={"decide_intake", "archive_listing"},
            concurrent_read_methods={"get_intake", "decide_intake"},
        )


def test_default_resolver_preserves_read_locking_for_other_services(tmp_path, monkeypatch) -> None:
    # 1. Default resolver without opt-in still serializes reads behind the tenant lock.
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
        _MemoryDomainRepo(),
        factory=lambda state, tenant: _Svc(),
        exporter=lambda svc: {},
        mutating_methods={"mutate"},
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_read = pool.submit(lambda: resolver(_dummy_request("tenant-a")).read())
        assert entered.wait(5)
        f_mut = pool.submit(lambda: resolver(_dummy_request("tenant-a")).mutate())
        # Give mutation thread a moment to block on the tenant RLock; it must stay blocked.
        assert not second_done.wait(0.15)
        release.set()
        assert f_read.result(timeout=5) == "ok"
        assert f_mut.result(timeout=5) == "mutated"
        assert second_done.is_set()

    # 2. All non-listing domain resolvers keep concurrent_read_methods empty.
    resolvers = _capture_resolvers(tmp_path, monkeypatch, allow_test_reset=False)
    for name in ("scoring", "reviews", "rebalance", "growth", "governance"):
        assert resolvers[name]._concurrent_read_methods == frozenset(), name


def test_listing_resolver_concurrent_reads_gated_by_allow_test_reset(tmp_path, monkeypatch) -> None:
    fixture_resolvers = _capture_resolvers(tmp_path, monkeypatch, allow_test_reset=True)
    assert fixture_resolvers["listings"]._concurrent_read_methods == frozenset()

    live_resolvers = _capture_resolvers(tmp_path, monkeypatch, allow_test_reset=False)
    listing_resolver = live_resolvers["listings"]
    assert listing_resolver._concurrent_read_methods == EXPECTED_CONCURRENT_LISTING_READS
    assert listing_resolver._concurrent_read_methods.isdisjoint(listing_resolver._mutating_methods)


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
        _MemoryDomainRepo(),
        factory=lambda state, tenant: _Svc(),
        exporter=lambda svc: {},
        mutating_methods={"decide_intake"},
        concurrent_read_methods={"listing_history", "get_intake"},
    )

    with ThreadPoolExecutor(max_workers=read_count + 4) as pool:
        read_futs = [
            pool.submit(lambda: resolver(_dummy_request("tenant-a")).listing_history())
            for _ in range(read_count)
        ]
        assert all_reads_entered.wait(5), "not all reads reached barrier"
        # All 8 reads are pinned inside listing_history; release_reads is NOT set
        # until BOTH get_intake and decide_intake return on the same tenant.
        get_fut = pool.submit(lambda: resolver(_dummy_request("tenant-a")).get_intake())
        decide_fut = pool.submit(
            lambda: resolver(_dummy_request("tenant-a")).decide_intake("tenant-a")
        )
        assert get_fut.result(timeout=5) == "intake"
        assert decide_fut.result(timeout=5) == "decided:tenant-a"
        release_reads.set()
        assert [f.result(timeout=5) for f in read_futs] == ["history"] * read_count

        # Verify same-tenant mutations STILL serialize while other tenant proceeds.
        m1 = pool.submit(
            lambda: resolver(_dummy_request("tenant-a")).decide_intake("tenant-a", pause=True)
        )
        assert mut_entered.wait(5)
        m2 = pool.submit(
            lambda: resolver(_dummy_request("tenant-a")).decide_intake("tenant-a", pause=False)
        )
        m_other = pool.submit(
            lambda: resolver(_dummy_request("tenant-b")).decide_intake("tenant-b", pause=False)
        )
        assert other_tenant_mut_entered.wait(5)
        assert m_other.result(timeout=5) == "decided:tenant-b"
        assert not m2.done()
        mut_release.set()
        assert m1.result(timeout=5) == "decided:tenant-a"
        assert m2.result(timeout=5) == "decided:tenant-a"
        assert max_active_same_tenant_mutations == 1


# ---------------------------------------------------------------------------
# Isolated PostgreSQL integration tests
# ---------------------------------------------------------------------------


def _pg_ready_env(intake_blank_db, monkeypatch):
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
            (OTHER_MANAGER, OTHER_TENANT, "other-mgr", "other-mgr@example.invalid"),
        )
        for role in (Role.SITE_REVIEWER, Role.EXPANSION_USER):
            conn.execute(
                "INSERT INTO identity.account_roles(account_id,role,granted_by) "
                "VALUES (%s,%s,%s)",
                (OTHER_MANAGER, role.value, "isolated-concurrency-test"),
            )
        conn.execute(
            "INSERT INTO identity.account_scopes(account_id) VALUES (%s)",
            (OTHER_MANAGER,),
        )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return AT.astimezone(tz or UTC)

    monkeypatch.setattr(nl_app, "datetime", Clock)
    bundle = _bundle(db, monkeypatch)
    return db, bundle


def _manager_headers(actor=APPROVER, *, tenant=TENANT, key=None, version=None):
    headers = {
        **_headers(actor, tenant=tenant, key=key or f"conc-{uuid4().hex[:12]}"),
        "x-roles": "site_reviewer,expansion_user",
        "x-operator-role": "expansion-manager",
    }
    if version is not None:
        headers["If-Match"] = f'W/"{version}"'
    return headers


def _seed_review_intake(bundle, *, tenant=TENANT, suffix="c"):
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
                "submitted_by": OTHER_MANAGER,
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
                "sourceValue": 55000,
                "normalizedValue": 55000,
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
        store.flush()
    return intake_id


def _decide_body(action="create", reason="Isolated concurrency test decision"):
    return {
        "action": action,
        "reason": reason,
        "riskSummary": "Isolated concurrency risk acknowledgement",
        "riskAcknowledged": True,
    }


def _instrument_invoke(monkeypatch):
    records: list[dict] = []
    lock = threading.Lock()
    original_invoke = DurableTenantServiceResolver._invoke

    def timed(self, partition_tenant_id, method_name, *args, **kwargs):
        t0 = time.monotonic()
        mutation = method_name in self._mutating_methods
        use_lock = (
            nullcontext()
            if not mutation and method_name in self._concurrent_read_methods
            else self._lock_for(partition_tenant_id)
        )
        with use_lock:
            t_lock = time.monotonic()
            with self._mutation_transaction(partition_tenant_id, method_name):
                t_tx = time.monotonic()
                state = self._repository.load(partition_tenant_id)
                t_load = time.monotonic()
                svc = self._factory(state, partition_tenant_id)
                t_factory = time.monotonic()
                scope = (
                    svc.transaction_scope(self._repository.engine, partition_tenant_id)
                    if mutation and self._transactional_mutations
                    else nullcontext()
                )
                with scope:
                    result = self._invoke_service(
                        svc, partition_tenant_id, method_name, args, kwargs
                    )
                t_svc = time.monotonic()
            t_done = time.monotonic()
        with lock:
            records.append(
                {
                    "tenant": partition_tenant_id,
                    "method": method_name,
                    "lock_wait_ms": (t_lock - t0) * 1000,
                    "tx_enter_ms": (t_tx - t_lock) * 1000,
                    "load_ms": (t_load - t_tx) * 1000,
                    "factory_ms": (t_factory - t_load) * 1000,
                    "service_ms": (t_svc - t_factory) * 1000,
                    "tx_commit_ms": (t_done - t_svc) * 1000,
                    "total_ms": (t_done - t0) * 1000,
                }
            )
        return result

    monkeypatch.setattr(DurableTenantServiceResolver, "_invoke", timed)
    return records, original_invoke


def _persisted_intake(bundle, intake_id: str, tenant: str = TENANT) -> dict:
    store = bundle.assisted_intake_store
    store.refresh(tenant)
    row = store.intakes[intake_id]
    return deepcopy(row)


def _business_snapshot(bundle) -> dict:
    documents = [
        dict(row)
        for row in bundle.engine.query(
            "SELECT * FROM durable_documents ORDER BY collection, doc_id"
        )
    ]
    return {"documents": documents}


@live
@pytest.mark.parametrize("read_count", [4, 8])
def test_postgres_decide_does_not_queue_behind_concurrent_same_tenant_slow_reads(
    intake_blank_db, monkeypatch, read_count
) -> None:
    _, bundle = _pg_ready_env(intake_blank_db, monkeypatch)
    try:
        client = _client(bundle)
        # Seed initial listing so listing_history has a real listing to read.
        seed_intake = _seed_review_intake(bundle, suffix=f"seed-{read_count}")
        seed_resp = client.post(
            f"{BASE}/intake/{seed_intake}/decide",
            json=_decide_body(reason="seed listing for history"),
            headers=_manager_headers(key=f"seed-{read_count}", version=2),
        )
        assert seed_resp.status_code == 200, seed_resp.text
        listing_id = seed_resp.json()["matchResult"]["targetListingId"]

        target_intake = _seed_review_intake(bundle, suffix=f"target-{read_count}")
        other_intake = _seed_review_intake(
            bundle, tenant=OTHER_TENANT, suffix=f"other-{read_count}"
        )

        # Cross-tenant isolation check: Tenant B cannot read or decide Tenant A's intake.
        assert (
            client.get(
                f"{BASE}/intake/{target_intake}",
                headers=_manager_headers(OTHER_MANAGER, tenant=OTHER_TENANT),
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"{BASE}/intake/{target_intake}/decide",
                json=_decide_body(reason="cross tenant denied"),
                headers=_manager_headers(OTHER_MANAGER, tenant=OTHER_TENANT, version=2),
            ).status_code
            == 404
        )

        records, _ = _instrument_invoke(monkeypatch)
        orig_history = nl_app.NetworkListingService.listing_history
        orig_snapshot = nl_app.NetworkListingService.snapshot
        orig_list_intakes = nl_app.NetworkListingService.list_intakes
        orig_get_intake = nl_app.NetworkListingService.get_intake

        barrier = threading.Barrier(read_count, timeout=15)
        release = threading.Event()
        all_held = threading.Event()
        entered_lock = threading.Lock()
        entered_count = 0

        def hold_reader():
            nonlocal entered_count
            with entered_lock:
                entered_count += 1
                if entered_count == read_count:
                    all_held.set()
            barrier.wait()
            assert release.wait(15), "held reads were never released"

        def paused_history(self, *, principal, listing_id):
            hold_reader()
            return orig_history(self, principal=principal, listing_id=listing_id)

        def paused_snapshot(self, **kwargs):
            hold_reader()
            return orig_snapshot(self, **kwargs)

        def paused_list_intakes(self, *args, **kwargs):
            hold_reader()
            return orig_list_intakes(self, *args, **kwargs)

        def paused_get_intake(self, intake_id):
            if intake_id == seed_intake:
                hold_reader()
            return orig_get_intake(self, intake_id)

        monkeypatch.setattr(nl_app.NetworkListingService, "listing_history", paused_history)
        monkeypatch.setattr(nl_app.NetworkListingService, "snapshot", paused_snapshot)
        monkeypatch.setattr(nl_app.NetworkListingService, "list_intakes", paused_list_intakes)
        monkeypatch.setattr(nl_app.NetworkListingService, "get_intake", paused_get_intake)

        read_urls = [
            f"{BASE}/listings/{listing_id}/history",
            f"{BASE}",
            f"{BASE}/intake",
            f"{BASE}/intake/{seed_intake}",
        ]
        try:
            with ThreadPoolExecutor(max_workers=read_count + 2) as pool:
                read_futs = [
                    pool.submit(
                        client.get,
                        read_urls[i % len(read_urls)],
                        headers=_manager_headers(MANAGER, key=f"rd-{read_count}-{i}"),
                    )
                    for i in range(read_count)
                ]
                assert all_held.wait(15), "not all concurrent reads reached barrier"
                # While ALL N same-tenant reads are pinned, decide MUST complete cleanly!
                decide_resp = client.post(
                    f"{BASE}/intake/{target_intake}/decide",
                    json=_decide_body(reason=f"decide while {read_count} reads held"),
                    headers=_manager_headers(key=f"dec-{read_count}", version=2),
                )
                other_resp = client.post(
                    f"{BASE}/intake/{other_intake}/decide",
                    json=_decide_body(reason="other tenant unaffected"),
                    headers=_manager_headers(
                        OTHER_MANAGER,
                        tenant=OTHER_TENANT,
                        key=f"odec-{read_count}",
                        version=2,
                    ),
                )
                assert decide_resp.status_code == 200, decide_resp.text
                assert other_resp.status_code == 200, other_resp.text
                assert decide_resp.json()["stage"] == "READY"
                assert decide_resp.json()["version"] == 3
                release.set()
                read_resps = [f.result(timeout=15) for f in read_futs]
        finally:
            release.set()

        assert all(r.status_code == 200 for r in read_resps), [r.status_code for r in read_resps]
        decide_timings = [
            r for r in records if r["method"] == "decide_intake" and r["tenant"] == TENANT
        ]
        assert len(decide_timings) == 1
        assert decide_timings[0]["lock_wait_ms"] < 50.0, decide_timings[0]

        persisted = _persisted_intake(bundle, target_intake)
        assert persisted["state"] == "READY"
        assert persisted["version"] == 3
        events = persisted["operator_presentation"]["auditEvents"]
        assert [e["action"] for e in events] == ["intake.decide.create"]
    finally:
        bundle.engine.close()


@live
def test_postgres_concurrent_reads_and_decide_preserve_single_commit_and_consistency(
    intake_blank_db, monkeypatch
) -> None:
    _, bundle = _pg_ready_env(intake_blank_db, monkeypatch)
    try:
        client = _client(bundle)
        seed_intake = _seed_review_intake(bundle, suffix="race-seed")
        seed_resp = client.post(
            f"{BASE}/intake/{seed_intake}/decide",
            json=_decide_body(reason="seed listing"),
            headers=_manager_headers(key="race-seed", version=2),
        )
        assert seed_resp.status_code == 200, seed_resp.text
        listing_id = seed_resp.json()["matchResult"]["targetListingId"]

        target_intake = _seed_review_intake(bundle, suffix="race-target")
        urls = [
            f"{BASE}",
            f"{BASE}/intake",
            f"{BASE}/intake/{target_intake}",
            f"{BASE}/listings/{listing_id}/history",
        ] * 2
        gate = threading.Barrier(len(urls) + 1, timeout=15)

        def read_call(idx: int):
            gate.wait()
            return urls[idx], client.get(urls[idx], headers=_manager_headers(MANAGER))

        def decide_call():
            gate.wait()
            return client.post(
                f"{BASE}/intake/{target_intake}/decide",
                json=_decide_body(reason="read write race"),
                headers=_manager_headers(key="race-decide", version=2),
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

        persisted = _persisted_intake(bundle, target_intake)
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
    _, bundle = _pg_ready_env(intake_blank_db, monkeypatch)
    try:
        client = _client(bundle)

        # Case A: Same Idempotency-Key racing concurrently -> both 200, identical body, 1 commit.
        intake_a = _seed_review_intake(bundle, suffix="same-key")
        gate_a = threading.Barrier(2, timeout=15)
        body_a = _decide_body(reason="same key race")

        def send_a():
            gate_a.wait()
            return client.post(
                f"{BASE}/intake/{intake_a}/decide",
                json=body_a,
                headers=_manager_headers(key="same-key-once", version=2),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(send_a)
            f2 = pool.submit(send_a)
            r1, r2 = f1.result(timeout=20), f2.result(timeout=20)
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert r1.json() == r2.json()
        persisted_a = _persisted_intake(bundle, intake_a)
        assert persisted_a["version"] == 3
        assert [e["action"] for e in persisted_a["operator_presentation"]["auditEvents"]] == [
            "intake.decide.create"
        ]

        # Case C: Replaying same Idempotency-Key with mismatched payload -> 409 without mutation.
        before_mismatch = _business_snapshot(bundle)
        mismatch = client.post(
            f"{BASE}/intake/{intake_a}/decide",
            json=_decide_body(action="reject", reason="different payload"),
            headers=_manager_headers(key="same-key-once", version=2),
        )
        assert mismatch.status_code == 409, mismatch.text
        assert "IDEMPOTENCY_CONFLICT" in mismatch.text
        assert _business_snapshot(bundle) == before_mismatch

        # Case B: Distinct Idempotency-Keys racing with same If-Match -> 1 x 200, 1 x 409.
        intake_b = _seed_review_intake(bundle, suffix="diff-key")
        gate_b = threading.Barrier(2, timeout=15)

        def send_b(idx: int):
            gate_b.wait()
            return client.post(
                f"{BASE}/intake/{intake_b}/decide",
                json=_decide_body(reason=f"distinct key {idx}"),
                headers=_manager_headers(key=f"diff-key-{idx}", version=2),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            g1 = pool.submit(send_b, 1)
            g2 = pool.submit(send_b, 2)
            resps = sorted([g1.result(timeout=20), g2.result(timeout=20)], key=lambda r: r.status_code)
        assert [r.status_code for r in resps] == [200, 409], [(r.status_code, r.text) for r in resps]
        assert "VERSION_CONFLICT" in resps[1].text
        persisted_b = _persisted_intake(bundle, intake_b)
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
    db, bundle = _pg_ready_env(intake_blank_db, monkeypatch)
    try:
        # 1. Missing If-Match -> 428, stale If-Match -> 409.
        client = _client(bundle)
        intake_id = _seed_review_intake(bundle, suffix="guards")
        missing = client.post(
            f"{BASE}/intake/{intake_id}/decide",
            json=_decide_body(reason="missing version"),
            headers=_manager_headers(key="missing-if-match"),
        )
        assert missing.status_code == 428, missing.text
        stale = client.post(
            f"{BASE}/intake/{intake_id}/decide",
            json=_decide_body(reason="stale version"),
            headers=_manager_headers(key="stale-if-match", version=1),
        )
        assert stale.status_code == 409, stale.text

        # 2. Failure injected during aggregate save rolls back every SQL row.
        before_save_fail = _business_snapshot(bundle)
        captured: list[DurableTenantServiceResolver] = []
        orig_router = listing_routes.create_network_listings_sub_router

        def capture(*args, **kwargs):
            captured.append(kwargs["service_resolver"])
            return orig_router(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(listing_routes, "create_network_listings_sub_router", capture)
            fail_client = TestClient(_client(bundle).app, raise_server_exceptions=False)
        resolver = captured[0]
        orig_save = resolver._repository.save

        def boom_save(tenant, state):
            orig_save(tenant, state)
            raise RuntimeError("synthetic failure after save")

        with monkeypatch.context() as patch:
            patch.setattr(resolver._repository, "save", boom_save)
            failed = fail_client.post(
                f"{BASE}/intake/{intake_id}/decide",
                json=_decide_body(reason="rollback after save"),
                headers=_manager_headers(key="rollback-save", version=2),
            )
        assert failed.status_code == 503, failed.text
        assert _business_snapshot(bundle) == before_save_fail

        # 3. Grant lost between preflight get_intake and transactional decide_intake -> 403.
        zone_client = TestClient(_client(bundle).app, raise_server_exceptions=False)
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
        before_revoke = _business_snapshot(bundle)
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
                before_revoke["after"] = _business_snapshot(bundle)
            with orig_tx(self, tenant_id, method_name):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(DurableTenantServiceResolver, "_mutation_transaction", revoke_before_tx)
            denied = zone_client.post(
                f"{BASE}/intake/{intake_id}/decide",
                json=_decide_body(reason="grant revoked in flight"),
                headers=_manager_headers(key="revoked-grant", version=observed_version),
            )
        assert revoked == [True]
        assert denied.status_code == 403, denied.text
        assert "SCOPE_DENIED" in denied.text
        assert _business_snapshot(bundle) == before_revoke["after"]
    finally:
        bundle.engine.close()
