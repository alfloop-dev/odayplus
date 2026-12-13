from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from multiprocessing import get_context
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

from modules.opsboard.application.operator_live_repository import OperatorLiveRepository
from modules.opsboard.application.operator_state import OperatorStateService
from shared.audit.events import AuditEvent
from shared.domain.models import (
    AddressLocation,
    Brand,
    Store,
    Tenant,
    Transaction,
)
from shared.infrastructure.persistence.assisted_listing_intake import (
    apply_upgrade_to_database,
)
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.factory import build_persistence
from shared.infrastructure.persistence.job_queue import DurableJobQueue, JobFenceRejectedError
from shared.infrastructure.persistence.postgresql import PostgresEngine, PostgreSQLSchemaError
from shared.infrastructure.persistence.repositories import TenantScopeRequiredError
from shared.jobs.queue import JobRequest, JobStatus

pytestmark = pytest.mark.skipif(
    not os.environ.get("INTAKE_TEST_DATABASE_URL"),
    reason="INTAKE_TEST_DATABASE_URL is not configured",
)


def _provision_canonical_schema(database: Any) -> None:
    """Provision the canonical schema the way the deployment job does.

    This used to hand-pick one file, the data-domain canonical entities
    migration. That subset and ``_REQUIRED_RELATIONS`` were two independent
    lists that had to agree, and they stopped agreeing: ODP-FORECAST-ALERT-
    POLICY-001 made ``workflow.decision_policies`` a required production
    relation and created it in Alembic revision 0008, which this path never
    reached, so the validator demanded a table the test database could not have.

    Running the migration job's own command instead -- ``alembic upgrade head``,
    the command ``build_migration_plan`` publishes -- removes the second list:
    the schema the bundle is validated against is the schema deployment
    produces. It needs a database of its own because revision 0001 is not
    rerunnable, and re-creating the data-domain tables the shared product
    database already has is exactly what it would attempt.
    """

    config = Config("infra/db/migrations/alembic.ini")
    # set_main_option interpolates %, and percent-encoding in the URL (a socket
    # path, a password) would otherwise be read as an interpolation token.
    config.set_main_option(
        "sqlalchemy.url", database.url(driver="psycopg").replace("%", "%%")
    )
    command.upgrade(config, "head")


def _claim_from_independent_process(
    database_url: str,
    worker_id: str,
    start_event,
    result_queue,
    ready_event,
    start_timeout: float,
) -> None:
    engine = PostgresEngine(
        database_url,
        min_pool_size=1,
        max_pool_size=1,
        bootstrap=False,
        validate_schema=False,
    )
    try:
        assert engine.query_one("SELECT 1 AS ready") == {"ready": 1}
        ready_event.set()
        # Only the parent releases the claim race after every process is ready.
        assert start_event.wait(timeout=start_timeout), "Parent did not release the PostgreSQL claim race"
        claimed = DurableJobQueue(engine).claim_next(worker_id=worker_id)
        result_queue.put(
            None
            if claimed is None
            else (
                claimed.job_id,
                claimed.locked_by,
                claimed.version,
                claimed.fence_token,
            )
        )
    finally:
        engine.close()


def test_postgresql_document_audit_and_job_contracts() -> None:
    database_url = os.environ["INTAKE_TEST_DATABASE_URL"]
    engine = PostgresEngine(
        database_url,
        validate_schema=False,
    )
    collection = f"postgres.integration.{uuid4()}"
    correlation_id = f"corr-{uuid4()}"
    tenant_a = f"tenant-{uuid4()}"
    tenant_b = f"tenant-{uuid4()}"
    try:
        store = SqliteDocumentStore(engine)  # shared engine-neutral contract
        store.put(collection, "doc-1", {"source": "postgresql"})
        assert store.get(collection, "doc-1") == {"source": "postgresql"}

        audit = DurableAuditLog(engine)
        event_a = audit.record(
            AuditEvent(
                event_type="postgres.integration.v1",
                actor="integration-test",
                action="verify",
                resource=collection,
                outcome="completed",
                correlation_id=correlation_id,
                metadata={"tenant_id": tenant_a},
            )
        )
        event_b = audit.record(
            AuditEvent(
                event_type="postgres.integration.v1",
                actor="integration-test",
                action="verify",
                resource=collection,
                outcome="completed",
                correlation_id=correlation_id,
                metadata={"tenant_id": tenant_b},
            )
        )
        assert [
            item.event_id
            for item in audit.list_events(
                correlation_id=correlation_id,
                tenant_id=tenant_a,
            )
        ] == [event_a.event_id]
        assert event_b.event_id not in {
            item.event_id for item in audit.list_events(tenant_id=tenant_a)
        }

        queue = DurableJobQueue(engine)
        request_a = JobRequest(
            job_type="postgres.integration",
            payload={"collection": collection, "tenant_id": tenant_a},
            idempotency_key=f"idem-{uuid4()}",
        )
        request_b = JobRequest(
            job_type="postgres.integration",
            payload={"collection": collection, "tenant_id": tenant_b},
            idempotency_key=f"idem-{uuid4()}",
        )
        first, created = queue.enqueue(request_a, correlation_id=correlation_id)
        replay, created_again = queue.enqueue(
            request_a,
            correlation_id=correlation_id,
        )
        queue.enqueue(request_b, correlation_id=correlation_id)
        assert created is True
        assert created_again is False
        assert replay.job_id == first.job_id
        assert queue.count_active_jobs(tenant_id=tenant_a) == 1
        assert queue.count_active_jobs(tenant_id=tenant_b) == 1
    finally:
        try:
            engine.execute(
                "DELETE FROM durable_jobs WHERE correlation_id = ?",
                (correlation_id,),
            )
            engine.execute(
                "DELETE FROM durable_documents WHERE collection = ?",
                (collection,),
            )
        finally:
            engine.close()


def test_postgresql_claim_is_atomic_across_worker_processes(intake_blank_db: Any) -> None:
    # claim_next owns a database-wide queue; unrelated tests must not add work.
    database_url = intake_blank_db.url()
    engine = PostgresEngine(database_url, validate_schema=False)
    queue = DurableJobQueue(engine)
    job_type = f"postgres.claim.{uuid4()}"
    job, created = queue.enqueue(
        JobRequest(
            job_type=job_type,
            payload={"tenant_id": f"tenant-{uuid4()}"},
            idempotency_key=f"claim-{uuid4()}",
        ),
        correlation_id=f"corr-{uuid4()}",
    )
    assert created is True

    context = get_context("spawn")
    start_event = context.Event()
    result_queue = context.Queue()
    ready_events = [context.Event() for _ in range(4)]
    processes = [
        context.Process(
            target=_claim_from_independent_process,
            args=(database_url, f"worker-{index}", start_event, result_queue, ready_event,
                  20 * len(ready_events)),
        )
        for index, ready_event in enumerate(ready_events)
    ]
    try:
        assert engine.query("SELECT job_id FROM durable_jobs") == [{"job_id": job.job_id}]
        # Spawn imports the persistence/ML stack. Bound startup separately,
        # then retain the original 20-second limit for the actual claim race.
        for process, ready_event in zip(processes, ready_events, strict=True):
            process.start()
            assert ready_event.wait(timeout=20), "PostgreSQL claim worker did not become ready"
        start_event.set()
        results = [result_queue.get(timeout=20) for _ in processes]
        for process in processes:
            process.join(timeout=20)
            assert process.exitcode == 0

        claims = [result for result in results if result is not None]
        assert len(claims) == 1
        claimed_job_id, worker_id, claimed_version, claimed_fence = claims[0]
        assert claimed_job_id == job.job_id

        persisted = queue.get(job.job_id)
        assert persisted is not None
        assert persisted.status == JobStatus.RUNNING
        assert persisted.locked_by == worker_id
        assert persisted.version == claimed_version
        assert persisted.fence_token == claimed_fence

        engine.execute(
            "UPDATE durable_jobs SET lease_expires_at = ? WHERE job_id = ?",
            ((datetime.now(UTC).replace(year=2000)).isoformat(), job.job_id),
        )
        replacement = queue.claim_next(worker_id="replacement-worker")
        assert replacement is not None
        assert replacement.job_id == job.job_id
        with pytest.raises(JobFenceRejectedError):
            queue.update_status(
                job.job_id,
                JobStatus.SUCCEEDED,
                expected_version=claimed_version,
                fence_token=claimed_fence,
            )
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        engine.execute("DELETE FROM durable_jobs WHERE job_id = ?", (job.job_id,))
        engine.close()


def test_applied_bootstrap_does_not_take_ddl_locks_against_active_commands(intake_blank_db: Any) -> None:
    from concurrent.futures import ThreadPoolExecutor

    url = intake_blank_db.url()
    first = PostgresEngine(url, validate_schema=False)
    try:
        with intake_blank_db.connect(autocommit=False) as connection:
            connection.execute("LOCK TABLE odp_runtime.durable_jobs IN ROW EXCLUSIVE MODE")
            # A repeated CREATE INDEX/ALTER TABLE bootstrap used to block here
            # and deadlock with the command's later document/audit locks.
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(PostgresEngine, url, validate_schema=False)
                try:
                    other = future.result(timeout=5)
                finally:
                    connection.rollback()
                other.close()
    finally:
        first.close()


def test_the_migration_job_provisions_every_relation_the_bundle_requires(
    intake_blank_db: Any,
) -> None:
    """``_REQUIRED_RELATIONS`` and the provisioning path are two lists that must
    agree, and nothing held them together: ``workflow.decision_policies`` became
    required while no path the tests exercised created it. Checked here against
    the migration job's own output, so a relation added to the validator without
    a revision behind it fails on the schema, not on the first bundle to want
    the table."""
    _provision_canonical_schema(intake_blank_db)

    engine = PostgresEngine(
        intake_blank_db.url(), bootstrap=True, validate_schema=False
    )
    try:
        # Raises PostgreSQLSchemaError naming whatever is missing.
        engine.validate_schema()
    finally:
        engine.close()


@pytest.mark.parametrize(
    "missing_relation",
    ["odp_runtime.durable_sequences", "odp_runtime.notification_inapp_inbox"],
)
def test_applied_bootstrap_refuses_missing_runtime_table_without_repair(
    intake_blank_db: Any, missing_relation: str,
) -> None:
    from psycopg import sql

    _provision_canonical_schema(intake_blank_db)
    engine = PostgresEngine(intake_blank_db.url())
    try:
        applied = engine.query(
            "SELECT migration_id FROM odp_runtime.schema_migrations "
            "WHERE migration_id LIKE ?",
            ("000008_postgresql_runtime_persistence:sha256:%",),
        )
        assert len(applied) == 1
        with intake_blank_db.connect() as connection:
            connection.execute(
                sql.SQL("DROP TABLE {}").format(sql.Identifier(*missing_relation.split(".")))
            )
        with pytest.raises(PostgreSQLSchemaError, match=missing_relation):
            PostgresEngine(intake_blank_db.url(), pool=engine._pool)
        assert engine.query_one("SELECT to_regclass(?) AS relation", (missing_relation,)) == {"relation": None}
        assert engine.query_one(
            "SELECT migration_id FROM odp_runtime.schema_migrations WHERE migration_id = ?",
            (applied[0]["migration_id"],),
        ) == applied[0]
    finally:
        engine.close()


def test_factory_builds_production_bundle_against_canonical_core_schema(
    intake_blank_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provision_canonical_schema(intake_blank_db)
    database_url = intake_blank_db.url()

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)
    apply_upgrade_to_database(database_url)
    bundle = build_persistence(mode="postgresql")
    tenant = Tenant(tenant_name="PostgreSQL integration")
    try:
        assert bundle.mode == "postgresql"
        assert bundle.is_production is True
        bundle.tenant_repository.save_tenant(tenant)
        restored = bundle.tenant_repository.get_tenant(tenant.tenant_id)
        assert restored is not None
        assert restored.tenant_name == "PostgreSQL integration"
    finally:
        # No row cleanup: the database is this test's own and is dropped with it.
        bundle.engine.close()


def test_postgresql_address_store_and_transaction_contracts_are_tenant_scoped(
    intake_blank_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provision_canonical_schema(intake_blank_db)
    database_url = intake_blank_db.url()
    apply_upgrade_to_database(database_url)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)
    bundle = build_persistence(mode="postgresql")

    tenant_a = Tenant(tenant_name=f"Tenant A {uuid4()}")
    tenant_b = Tenant(tenant_name=f"Tenant B {uuid4()}")
    brand_a = Brand(
        tenant_id=tenant_a.tenant_id,
        brand_code=f"brand-a-{uuid4()}",
        brand_name="Brand A",
    )
    brand_b = Brand(
        tenant_id=tenant_b.tenant_id,
        brand_code=f"brand-b-{uuid4()}",
        brand_name="Brand B",
    )
    address_a = AddressLocation(
        raw_address="台北市信義區測試路 1 號",
        normalized_address="台北市信義區測試路1號",
        city="台北市",
        district="信義區",
        latitude=25.033964,
        longitude=121.564468,
        geocode_precision="rooftop",
        geocode_confidence=0.98,
        manual_override_flag=True,
    )
    address_b = AddressLocation(
        raw_address="高雄市前鎮區測試路 2 號",
        normalized_address="高雄市前鎮區測試路2號",
        city="高雄市",
        district="前鎮區",
        latitude=22.595484,
        longitude=120.307655,
        geocode_precision="rooftop",
        geocode_confidence=0.97,
        manual_override_flag=False,
    )
    store_a = Store(
        tenant_id=tenant_a.tenant_id,
        brand_id=brand_a.brand_id,
        store_name="Tenant A Store",
        store_status="open",
        address_id=address_a.address_id,
        region_code="north",
        is_current=True,
    )
    store_b = Store(
        tenant_id=tenant_b.tenant_id,
        brand_id=brand_b.brand_id,
        store_name="Tenant B Store",
        store_status="open",
        address_id=address_b.address_id,
        region_code="south",
        is_current=False,
    )
    transaction_a = Transaction(
        store_id=store_a.store_id,
        event_time=datetime.now(UTC),
        observation_time=datetime.now(UTC),
        net_amount=110.0,
        source_system="pos",
    )
    transaction_b = Transaction(
        store_id=store_b.store_id,
        event_time=datetime.now(UTC),
        observation_time=datetime.now(UTC),
        net_amount=220.0,
        source_system="pos",
    )

    try:
        for tenant in (tenant_a, tenant_b):
            bundle.tenant_repository.save_tenant(tenant)
        for brand in (brand_a, brand_b):
            bundle.brand_repository.save_brand(brand)
        for address in (address_a, address_b):
            bundle.address_location_repository.save_address(address)
        for store in (store_a, store_b):
            bundle.store_repository.save_store(store)
        for transaction in (transaction_a, transaction_b):
            bundle.transaction_repository.save_transaction(transaction)

        spatial = bundle.engine.query_one(
            "SELECT ST_X(geom) AS longitude, ST_Y(geom) AS latitude, "
            "pg_typeof(geom)::text AS geom_type, "
            "pg_typeof(manual_override_flag)::text AS bool_type, "
            "manual_override_flag "
            "FROM core.address_locations WHERE address_id = ?",
            (address_a.address_id,),
        )
        assert spatial is not None
        assert spatial["longitude"] == pytest.approx(address_a.longitude)
        assert spatial["latitude"] == pytest.approx(address_a.latitude)
        assert spatial["geom_type"] == "geometry"
        assert spatial["bool_type"] == "boolean"
        assert spatial["manual_override_flag"] is True

        stored_boolean = bundle.engine.query_one(
            "SELECT pg_typeof(is_current)::text AS bool_type, is_current "
            "FROM core.stores WHERE store_id = ?",
            (store_b.store_id,),
        )
        assert stored_boolean == {"bool_type": "boolean", "is_current": False}

        stores_a = bundle.store_repository.list_stores(
            tenant_id=tenant_a.tenant_id,
        )
        stores_b = bundle.store_repository.list_stores(
            tenant_id=tenant_b.tenant_id,
        )
        assert [store.store_id for store in stores_a] == [store_a.store_id]
        assert [store.store_id for store in stores_b] == [store_b.store_id]
        assert (
            bundle.store_repository.list_stores(
                tenant_id=tenant_a.tenant_id,
                region_codes=("south",),
            )
            == []
        )

        transactions_a = bundle.transaction_repository.list_transactions(
            tenant_id=tenant_a.tenant_id,
        )
        transactions_b = bundle.transaction_repository.list_transactions(
            tenant_id=tenant_b.tenant_id,
        )
        assert [item.transaction_id for item in transactions_a] == [transaction_a.transaction_id]
        assert [item.transaction_id for item in transactions_b] == [transaction_b.transaction_id]

        operator = OperatorStateService(
            require_live_data=True,
            persistence_mode="postgresql",
            provider_mode="live",
            live_repository=OperatorLiveRepository(bundle),
        )
        tenant_a_envelope = operator.get_today(
            role_id="ops-lead",
            tenant_id=tenant_a.tenant_id,
        )
        tenant_b_envelope = operator.get_today(
            role_id="ops-lead",
            tenant_id=tenant_b.tenant_id,
        )
        assert tenant_a_envelope["meta"]["tenantId"] == tenant_a.tenant_id
        assert tenant_b_envelope["meta"]["tenantId"] == tenant_b.tenant_id
        assert tenant_a_envelope["meta"]["recordCounts"]["stores"] == 1
        assert tenant_b_envelope["meta"]["recordCounts"]["stores"] == 1
        assert tenant_a_envelope["meta"]["recordCounts"]["successfulTransactionNet"] == 110.0
        assert tenant_b_envelope["meta"]["recordCounts"]["successfulTransactionNet"] == 220.0
        assert store_b.store_id not in str(tenant_a_envelope)
        assert transaction_b.transaction_id not in str(tenant_a_envelope)

        with pytest.raises(TenantScopeRequiredError):
            bundle.store_repository.list_stores()
        with pytest.raises(TenantScopeRequiredError):
            bundle.transaction_repository.list_transactions()
    finally:
        # The row-by-row teardown this had was there to leave the shared product
        # database as it was found. On a database of this test's own it is not
        # only redundant, it cannot succeed: onboarding a tenant now seeds its
        # forecast alert policies, and those rows reference the tenant, so
        # deleting the tenant is refused -- correctly, since a decision cites
        # the policy version that produced it.
        bundle.engine.close()


@pytest.mark.parametrize("padded_status", ["Succeeded ", "\t\r\nSucceeded\u00a0\u3000"])
def test_postgresql_summarize_transactions_is_tenant_and_status_scoped(
    intake_blank_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    padded_status: str,
) -> None:
    _provision_canonical_schema(intake_blank_db)
    database_url = intake_blank_db.url()
    apply_upgrade_to_database(database_url)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)
    bundle = build_persistence(mode="postgresql")

    tenant_a = Tenant(tenant_name=f"Tenant A Summary {uuid4()}")
    tenant_b = Tenant(tenant_name=f"Tenant B Summary {uuid4()}")
    brand_a = Brand(
        tenant_id=tenant_a.tenant_id,
        brand_code=f"brand-a-sum-{uuid4()}",
        brand_name="Brand A Summary",
    )
    brand_b = Brand(
        tenant_id=tenant_b.tenant_id,
        brand_code=f"brand-b-sum-{uuid4()}",
        brand_name="Brand B Summary",
    )
    address_a = AddressLocation(
        raw_address="台北市大安區摘要路 1 號",
        normalized_address="台北市大安區摘要路1號",
        city="台北市",
        district="大安區",
        latitude=25.0330,
        longitude=121.5430,
        geocode_precision="rooftop",
        geocode_confidence=0.98,
    )
    address_b = AddressLocation(
        raw_address="台中市西屯區摘要路 2 號",
        normalized_address="台中市西屯區摘要路2號",
        city="台中市",
        district="西屯區",
        latitude=24.1630,
        longitude=120.6400,
        geocode_precision="rooftop",
        geocode_confidence=0.97,
    )
    store_a1 = Store(
        tenant_id=tenant_a.tenant_id,
        brand_id=brand_a.brand_id,
        store_name="Tenant A Store 1",
        store_status="open",
        address_id=address_a.address_id,
    )
    store_a2 = Store(
        tenant_id=tenant_a.tenant_id,
        brand_id=brand_a.brand_id,
        store_name="Tenant A Store 2",
        store_status="open",
        address_id=address_a.address_id,
    )
    store_b = Store(
        tenant_id=tenant_b.tenant_id,
        brand_id=brand_b.brand_id,
        store_name="Tenant B Store",
        store_status="open",
        address_id=address_b.address_id,
    )
    now = datetime.now(UTC)
    transactions = (
        Transaction(
            store_id=store_a1.store_id,
            event_time=now,
            observation_time=now,
            net_amount=123.45,
            transaction_status="succeeded",
            source_system="pos",
        ),
        Transaction(
            store_id=store_a1.store_id,
            event_time=now,
            observation_time=now,
            net_amount=10.1,
            transaction_status=padded_status,
            source_system="pos",
        ),
        Transaction(
            store_id=store_a1.store_id,
            event_time=now,
            observation_time=now,
            net_amount=1234567.89,
            transaction_status="succeeded",
            source_system="pos",
        ),
        Transaction(
            store_id=store_a1.store_id,
            event_time=now,
            observation_time=now,
            net_amount=0.07,
            transaction_status="succeeded",
            source_system="pos",
        ),
        Transaction(
            store_id=store_a1.store_id,
            event_time=now,
            observation_time=now,
            net_amount=500.0,
            transaction_status="failed",
            source_system="pos",
        ),
        Transaction(
            store_id=store_a1.store_id,
            event_time=now,
            observation_time=now,
            net_amount=250.0,
            transaction_status="refunded",
            source_system="pos",
        ),
        Transaction(
            store_id=store_a2.store_id,
            event_time=now,
            observation_time=now,
            net_amount=50.13,
            transaction_status="succeeded",
            source_system="pos",
        ),
        Transaction(
            store_id=store_b.store_id,
            event_time=now,
            observation_time=now,
            net_amount=220.07,
            transaction_status="succeeded",
            source_system="pos",
        ),
    )

    try:
        for tenant in (tenant_a, tenant_b):
            bundle.tenant_repository.save_tenant(tenant)
        for brand in (brand_a, brand_b):
            bundle.brand_repository.save_brand(brand)
        for address in (address_a, address_b):
            bundle.address_location_repository.save_address(address)
        for store in (store_a1, store_a2, store_b):
            bundle.store_repository.save_store(store)
        for txn in transactions:
            bundle.transaction_repository.save_transaction(txn)

        def _python_succeeded_net(items: list[Transaction]) -> float:
            return float(
                sum(
                    float(item.net_amount or 0.0)
                    for item in items
                    if str(item.transaction_status or "").strip().lower() == "succeeded"
                )
            )

        listed_a = bundle.transaction_repository.list_transactions(
            tenant_id=tenant_a.tenant_id,
        )
        listed_a1 = bundle.transaction_repository.list_transactions(
            tenant_id=tenant_a.tenant_id,
            store_ids=(store_a1.store_id,),
        )
        listed_b = bundle.transaction_repository.list_transactions(
            tenant_id=tenant_b.tenant_id,
        )
        expected_net_a = _python_succeeded_net(listed_a)
        expected_net_a1 = _python_succeeded_net(listed_a1)
        expected_net_b = _python_succeeded_net(listed_b)

        count_a, net_a = bundle.transaction_repository.summarize_transactions(
            tenant_id=tenant_a.tenant_id,
        )
        assert count_a == 7
        assert net_a == pytest.approx(expected_net_a, rel=1e-12, abs=0.0)
        assert type(net_a) is float

        count_a1, net_a1 = bundle.transaction_repository.summarize_transactions(
            tenant_id=tenant_a.tenant_id,
            store_ids=(store_a1.store_id,),
        )
        assert count_a1 == 6
        assert net_a1 == pytest.approx(expected_net_a1, rel=1e-12, abs=0.0)
        assert type(net_a1) is float

        count_b, net_b = bundle.transaction_repository.summarize_transactions(
            tenant_id=tenant_b.tenant_id,
        )
        assert count_b == 1
        assert net_b == pytest.approx(expected_net_b, rel=1e-12, abs=0.0)
        assert type(net_b) is float

        # Cross-tenant store_id filter cannot read another tenant's transactions.
        count_cross, net_cross = bundle.transaction_repository.summarize_transactions(
            tenant_id=tenant_a.tenant_id,
            store_ids=(store_b.store_id,),
        )
        assert (count_cross, net_cross) == (0, 0.0)
        assert type(net_cross) is float

        with pytest.raises(TenantScopeRequiredError):
            bundle.transaction_repository.summarize_transactions()

        list_spy = Mock(wraps=bundle.transaction_repository.list_transactions)
        monkeypatch.setattr(bundle.transaction_repository, "list_transactions", list_spy)
        operator = OperatorStateService(
            require_live_data=True,
            persistence_mode="postgresql",
            provider_mode="live",
            live_repository=OperatorLiveRepository(bundle),
        )
        tenant_a_envelope = operator.get_today(
            role_id="ops-lead",
            tenant_id=tenant_a.tenant_id,
        )
        assert tenant_a_envelope["meta"]["recordCounts"]["transactions"] == 7
        assert tenant_a_envelope["meta"]["recordCounts"]["successfulTransactionNet"] == pytest.approx(
            expected_net_a,
            rel=1e-12,
            abs=0.0,
        )
        assert type(tenant_a_envelope["meta"]["recordCounts"]["successfulTransactionNet"]) is float
        list_spy.assert_not_called()
    finally:
        bundle.engine.close()


def test_postgresql_summarize_transactions_sums_numeric_without_float_drift(
    intake_blank_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """core.transactions.net_amount is NUMERIC(12,2); SUM must stay exact.

    Casting each row to DOUBLE PRECISION before SUM adds in float8 and drifts:
    200,000 x 1234.56 gives 246912000.0003961 instead of 246912000.0, the value
    the old Python sum() over list_transactions produced.
    """

    _provision_canonical_schema(intake_blank_db)
    database_url = intake_blank_db.url()
    apply_upgrade_to_database(database_url)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)
    bundle = build_persistence(mode="postgresql")

    tenant = Tenant(tenant_name=f"Tenant Bulk Summary {uuid4()}")
    brand = Brand(
        tenant_id=tenant.tenant_id,
        brand_code=f"brand-bulk-sum-{uuid4()}",
        brand_name="Brand Bulk Summary",
    )
    address = AddressLocation(
        raw_address="台北市大安區大量路 1 號",
        normalized_address="台北市大安區大量路1號",
        city="台北市",
        district="大安區",
        latitude=25.0330,
        longitude=121.5430,
        geocode_precision="rooftop",
        geocode_confidence=0.98,
    )
    store = Store(
        tenant_id=tenant.tenant_id,
        brand_id=brand.brand_id,
        store_name="Tenant Bulk Store",
        store_status="open",
        address_id=address.address_id,
    )
    succeeded_count = 200_000

    try:
        bundle.tenant_repository.save_tenant(tenant)
        bundle.brand_repository.save_brand(brand)
        bundle.address_location_repository.save_address(address)
        bundle.store_repository.save_store(store)
        column_type = bundle.engine.query_one(
            "SELECT format_type(atttypid, atttypmod) AS column_type "
            "FROM pg_attribute "
            "WHERE attrelid = 'core.transactions'::regclass AND attname = 'net_amount'"
        )
        assert column_type == {"column_type": "numeric(12,2)"}
        bundle.engine.execute(
            "INSERT INTO transactions ("
            "  store_id, event_time, observation_time, net_amount, "
            "  transaction_status, source_system"
            ") SELECT ?, now(), now(), 1234.56, 'succeeded', 'pos' "
            f"FROM generate_series(1, {succeeded_count})",
            (store.store_id,),
        )
        bundle.transaction_repository.save_transaction(
            Transaction(
                store_id=store.store_id,
                event_time=datetime.now(UTC),
                observation_time=datetime.now(UTC),
                net_amount=999.99,
                transaction_status="failed",
                source_system="pos",
            )
        )

        expected_net = float(
            sum(
                float(item.net_amount or 0.0)
                for item in bundle.transaction_repository.list_transactions(
                    tenant_id=tenant.tenant_id,
                )
                if str(item.transaction_status or "").strip().lower() == "succeeded"
            )
        )
        assert expected_net == 246912000.0

        count, net = bundle.transaction_repository.summarize_transactions(
            tenant_id=tenant.tenant_id,
            store_ids=(store.store_id,),
        )
        assert count == succeeded_count + 1
        assert net == expected_net
        assert type(net) is float
    finally:
        bundle.engine.close()


def test_postgresql_manual_correction_readback_and_rollback(
    intake_blank_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _provision_canonical_schema(intake_blank_db)
    database_url = intake_blank_db.url()
    apply_upgrade_to_database(database_url)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)
    bundle = build_persistence(mode="postgresql")

    tenant = Tenant(tenant_name=f"Tenant PG Corr {uuid4()}")
    addr_id = str(uuid4())
    address = AddressLocation(
        address_id=addr_id,
        raw_address="台北市信義區松仁路 100 號",
        normalized_address="台北市信義區松仁路 100 號",
        city="台北市",
        district="信義區",
        road="松仁路",
        latitude=25.0350,
        longitude=121.5670,
        geocode_precision="rooftop",
        geocode_confidence=0.92,
        manual_override_flag=False,
        tenant_id=tenant.tenant_id,
        revision=1,
    )

    try:
        bundle.tenant_repository.save_tenant(tenant)
        bundle.address_location_repository.save_address(address)

        # 1. Verify initial save in PostgreSQL
        initial_addr = bundle.address_location_repository.get_address(addr_id)
        assert initial_addr is not None
        assert initial_addr.manual_override_flag is False
        assert initial_addr.revision == 1

        # 2. Apply correction
        updated_addr, corr, dec_card = bundle.address_location_repository.apply_correction(
            addr_id,
            updates={
                "latitude": 25.0365,
                "longitude": 121.5685,
                "road": "松仁路二段",
            },
            reason="現場勘查修正經緯度與路段資訊",
            actor_id="pg-site-reviewer-01",
            tenant_id=tenant.tenant_id,
            expected_revision=1,
            correlation_id="corr-pg-001",
        )
        assert updated_addr.manual_override_flag is True
        assert updated_addr.revision == 2
        assert updated_addr.latitude == 25.0365

        # 3. Verify durable PostgreSQL row and hash contract
        row = bundle.engine.query_one(
            "SELECT * FROM odp_runtime.durable_manual_corrections WHERE correction_id = ?",
            (corr.correction_id,),
        )
        assert row is not None
        assert row["entity_id"] == addr_id
        assert row["status"] == "applied"
        assert row["applied_revision"] == 2

        # 4. Verify readback via manual correction repo returns 64-char sha256 hex hash
        readback_corr = bundle.manual_correction_repository.get_correction(corr.correction_id)
        assert readback_corr is not None
        assert readback_corr.status == "applied"
        assert re.match(r"^[a-f0-9]{64}$", readback_corr.decision_card_hash)

        # 5. Rollback correction
        restored_addr, rolled_corr, rb_card = bundle.address_location_repository.rollback_correction(
            addr_id,
            corr.correction_id,
            reason="復原人工修正：路段回退至初始定義",
            actor_id="pg-admin-01",
            tenant_id=tenant.tenant_id,
            expected_revision=2,
            correlation_id="corr-pg-rollback",
        )
        assert restored_addr.manual_override_flag is False
        assert restored_addr.revision == 3
        assert restored_addr.latitude == 25.0350
        assert restored_addr.road == "松仁路"
        assert rolled_corr.status == "rolled_back"

        # 6. Verify audit log integrity
        assert bundle.audit_log.verify_chain().ok is True
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("mismatch", ["database", "user"])
def test_runtime_bootstrap_refuses_wrong_session_target_before_runtime_ddl(
    intake_blank_db: Any, monkeypatch: pytest.MonkeyPatch, mismatch: str,
) -> None:
    from shared.infrastructure.persistence import postgresql

    user = str(intake_blank_db.server.admin_params.get("user") or "postgres")
    monkeypatch.setenv(
        "ODAY_EXPECTED_DATABASE", "oday_r1783" if mismatch == "database" else intake_blank_db.dbname
    )
    monkeypatch.setenv("ODAY_EXPECTED_DB_USER", "oday_r1783" if mismatch == "user" else user)

    created_pools = []
    build_pool = postgresql._build_pool

    def capture_pool(*args: Any, **kwargs: Any) -> Any:
        pool = build_pool(*args, **kwargs)
        created_pools.append(pool)
        return pool

    monkeypatch.setattr(postgresql, "_build_pool", capture_pool)
    try:
        with pytest.raises(postgresql.SessionTargetError, match=f"Session {mismatch}"):
            PostgresEngine(intake_blank_db.url(), validate_schema=False)
        assert len(created_pools) == 1 and created_pools[0].closed
        with intake_blank_db.connect() as connection:
            assert connection.execute("SELECT to_regnamespace('odp_runtime')").fetchone() == (None,)
    finally:
        for pool in created_pools:
            pool.close()


def test_runtime_bootstrap_proceeds_on_the_approved_session_target(
    intake_blank_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODAY_EXPECTED_DATABASE", intake_blank_db.dbname)
    monkeypatch.setenv(
        "ODAY_EXPECTED_DB_USER", str(intake_blank_db.server.admin_params.get("user") or "postgres")
    )

    engine = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    try:
        assert engine.query_one(
            "SELECT to_regclass('odp_runtime.schema_migrations') IS NOT NULL AS present"
        ) == {"present": True}
    finally:
        engine.close()
