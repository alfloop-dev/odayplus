from __future__ import annotations

import errno
import json
import os
import re
import urllib.error
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.cli.oday_cli.ops import OpsPlanError
from modules.external_data.application.market_data_facade import (
    CUTOVER_MODE_LEGACY_ONLY,
    FACADE_MODE_ENV,
)
from product_ops.deployment import cloud_run_job_entrypoint as entrypoint
from shared.infrastructure.persistence.factory import build_persistence
from shared.jobs.queue import InMemoryJobQueue, JobRequest, JobStatus
from tests.integration._gcs_worm_stub import owned_production_gcs_worm

ROOT = Path(__file__).resolve().parents[2]


def test_worker_retry_receipt_returns_nonzero_even_when_run_once_returns_true(
    monkeypatch,
) -> None:
    bundle = build_persistence()
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="not-registered", payload={}),
        correlation_id="corr-retry",
    )
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)

    result = entrypoint.run_worker(max_jobs=1, require_job=True)

    assert result == entrypoint.EXIT_RETRY_QUEUED
    persisted = bundle.job_queue.get(job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.QUEUED
    assert persisted.payload["_retry_count"] == 1


def test_worker_failed_receipt_returns_nonzero_after_retry_exhaustion(monkeypatch) -> None:
    bundle = build_persistence()
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="not-registered", payload={"_retry_count": 3}),
        correlation_id="corr-failed",
    )
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)

    result = entrypoint.run_worker(max_jobs=1, require_job=True)

    assert result == entrypoint.EXIT_FAILED
    persisted = bundle.job_queue.get(job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.FAILED


def test_worker_empty_queue_requires_an_explicit_idle_contract(monkeypatch) -> None:
    bundle = build_persistence()
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)

    assert entrypoint.run_worker(max_jobs=1, require_job=True) == entrypoint.EXIT_FAILED
    assert entrypoint.run_worker(max_jobs=1, require_job=False) == 0


def _publisher_clock(monkeypatch, on_sleep=None):
    current = [0.0]

    def sleep(seconds):
        current[0] += seconds
        if on_sleep:
            on_sleep(current[0])

    monkeypatch.setattr(entrypoint.time, "monotonic", lambda: current[0])
    monkeypatch.setattr(entrypoint.time, "sleep", sleep)
    return current


def test_actual_image_entrypoint_publisher_waits_for_late_audit_work_and_retains_ordinary(monkeypatch, capsys):
    from shared.jobs.registry import JobRegistry

    bundle = build_persistence()
    ordinary, _ = bundle.job_queue.enqueue(JobRequest("ordinary", {}), correlation_id="synthetic")
    queued = []
    handled = []
    exports = []
    registry = JobRegistry()
    registry.register("canonical-audit-delivery", lambda job, persistence: handled.append(job.job_id))
    original_build = entrypoint.build_worker

    def worker(persistence, *, audit_only=False):
        value = original_build(persistence, audit_only=audit_only)
        value.registry = registry
        value.export_metrics = lambda: exports.append(True)
        return value

    def late_arrival(now):
        if now >= 1 and not queued:
            job, _ = bundle.job_queue.enqueue(JobRequest("canonical-audit-delivery", {}), correlation_id="synthetic")
            queued.append(job.job_id)

    clock = _publisher_clock(monkeypatch, late_arrival)
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)
    monkeypatch.setattr(entrypoint, "build_worker", worker)
    assert entrypoint.main(["audit-publisher", "--run-for-seconds", "3"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["receipt_kind"] == "audit_publisher"
    assert receipt["status"] == "observation_window_complete"
    assert receipt["audit_only"] and receipt["run_for_seconds"] == 3
    assert receipt["processed_count"] == 1 and handled == queued
    assert clock[0] == 3 and len(exports) >= 3
    assert bundle.job_queue.get(ordinary.job_id).status == JobStatus.QUEUED
    assert bundle.job_queue.get(ordinary.job_id).attempts == 0


def test_publisher_idle_metrics_failure_is_a_failed_receipt(monkeypatch, capsys):
    bundle = build_persistence()
    original_build = entrypoint.build_worker

    def worker(persistence, *, audit_only=False):
        value = original_build(persistence, audit_only=audit_only)

        def unavailable():
            raise RuntimeError("synthetic exporter outage")

        value.export_metrics = unavailable
        return value

    _publisher_clock(monkeypatch)
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)
    monkeypatch.setattr(entrypoint, "build_worker", worker)
    assert entrypoint.main(["audit-publisher", "--run-for-seconds", "3"]) == entrypoint.EXIT_FAILED
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "failed" and receipt["reason"] == "metrics_export_exception"


@pytest.mark.parametrize("options", [ ["--max-jobs", "0"], ["--run-for-seconds", "0"], ["--run-for-seconds", "3601"] ])
def test_publisher_cli_refuses_unbounded_or_empty_run_before_bootstrap(monkeypatch, options):
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: pytest.fail("invalid command bootstrapped runtime"))
    with pytest.raises(SystemExit) as exc:
        entrypoint.main(["audit-publisher", *options])
    assert exc.value.code == 2


class ExplodingQueue(InMemoryJobQueue):
    def enqueue(self, request, *, correlation_id):
        raise RuntimeError("queue unavailable")


def test_scheduler_fails_when_run_once_swallows_enqueue_exception(monkeypatch) -> None:
    bundle = replace(build_persistence(), job_queue=ExplodingQueue())
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)
    monkeypatch.setenv("ODP_SCHEDULED_INGESTION_TENANT_ID", "tenant-ops")
    monkeypatch.setenv(FACADE_MODE_ENV, CUTOVER_MODE_LEGACY_ONLY)

    assert entrypoint.run_scheduler() == entrypoint.EXIT_FAILED


def test_scheduler_fails_when_tenant_unconfigured(monkeypatch) -> None:
    bundle = build_persistence()
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)
    monkeypatch.delenv("ODP_SCHEDULED_INGESTION_TENANT_ID", raising=False)
    monkeypatch.delenv("ODP_TENANT_ID", raising=False)

    assert entrypoint.run_scheduler() == entrypoint.EXIT_FAILED


def test_scheduler_requires_persisted_enqueue_receipt(monkeypatch) -> None:
    bundle = build_persistence()
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)
    monkeypatch.setenv("ODP_SCHEDULED_INGESTION_TENANT_ID", "tenant-ops")
    # The receipt this asserts on is the legacy enqueue receipt; under the
    # post-cutover default the tick deliberately enqueues nothing.
    monkeypatch.setenv(FACADE_MODE_ENV, CUTOVER_MODE_LEGACY_ONLY)

    assert entrypoint.run_scheduler() == 0
    assert bundle.job_queue.count_active_jobs() == 1


def test_scheduler_reports_native_configuration_failure_without_leaking_values(monkeypatch, capsys):
    from modules.external_data.application.native_parser_deployments import DEPLOYMENTS_ENV

    bundle = build_persistence()
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)
    monkeypatch.setenv("ODP_SCHEDULED_INGESTION_TENANT_ID", "tenant-ops")
    monkeypatch.setenv(FACADE_MODE_ENV, CUTOVER_MODE_LEGACY_ONLY)
    monkeypatch.setenv(DEPLOYMENTS_ENV, "private malformed configuration must not appear")
    assert entrypoint.run_scheduler() == entrypoint.EXIT_FAILED
    output = capsys.readouterr().out
    receipt = json.loads(output.splitlines()[-1])
    assert receipt["reason"] == "native_intake_handoff_incomplete"
    assert receipt["jobs_enqueued"] == 1 and receipt["active_jobs_after"] == 1
    assert receipt["native_intake"]["errors"] == [{"phase": "configuration",
        "error_class": "NativeParserDeploymentConfigurationRejected"}]
    assert "private malformed" not in output


def test_migration_receipt_propagates_failure(monkeypatch) -> None:
    def fail_migration(**_kwargs):
        raise OpsPlanError("migration failed")

    monkeypatch.setattr(entrypoint, "build_migration_run", fail_migration)
    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://user:pass@db/oday")
    assert entrypoint.run_migration() == entrypoint.EXIT_FAILED


def test_migration_receipt_requires_successful_runner(monkeypatch) -> None:
    receipt = SimpleNamespace(
        target_revision="head",
        manifest_sha256="sha256",
        checksum_status="verified",
        returncode=0,
        assisted_intake_manifest_sha256="intake-sha256",
        assisted_intake_steps=(
            "001_baseline.sql",
            "002_consistency.sql",
            "003_promotion_state.sql",
            "004_tenant_rls_lineage.sql",
        ),
        assisted_intake_schema_status="verified",
    )
    migration_options: list[dict[str, object]] = []

    def migration_run(**kwargs):
        migration_options.append(kwargs)
        return receipt

    monkeypatch.setattr(entrypoint, "build_migration_run", migration_run)
    verified: list[str] = []
    monkeypatch.setattr(
        entrypoint, "_verify_runtime_schema", lambda database_url, _outcome: verified.append(database_url)
    )
    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://user:pass@db/oday")
    assert entrypoint.run_migration() == 0
    assert verified == ["postgresql://user:pass@db/oday"]
    assert migration_options == [
        {
            "environment": "",
            "target_revision": "head",
            "dry_run": False,
            "include_assisted_intake": True,
        }
    ]


def test_database_urls_normalize_sqlalchemy_and_psycopg_drivers() -> None:
    assert entrypoint._database_urls("postgresql://user:pass@db/oday") == (
        "postgresql+psycopg://user:pass@db/oday",
        "postgresql://user:pass@db/oday",
    )
    assert entrypoint._database_urls("postgres://user:pass@db/oday") == (
        "postgresql+psycopg://user:pass@db/oday",
        "postgresql://user:pass@db/oday",
    )


def _clear_session_target(monkeypatch) -> None:
    for name in ("ODAY_EXPECTED_DATABASE", "ODAY_EXPECTED_DB_USER", "ODP_DEPLOY_ENV"):
        monkeypatch.delenv(name, raising=False)


def _forbid_migration_writes(monkeypatch) -> None:
    from apps.cli.oday_cli import ops

    monkeypatch.setattr(ops.subprocess, "run", lambda *_a, **_k: pytest.fail("Alembic started"))
    monkeypatch.setattr(ops, "apply_upgrade_to_database", lambda _url: pytest.fail("intake started"))
    monkeypatch.setattr(
        entrypoint, "_verify_runtime_schema", lambda _url, _outcome: pytest.fail("bootstrap started")
    )


@pytest.mark.parametrize(
    ("deploy_env", "variables"),
    [
        ("production", {}),
        ("prod", {}),
        ("production", {"ODAY_EXPECTED_DATABASE": "oday_r1783"}),
        ("dev", {"ODAY_EXPECTED_DB_USER": "oday_r1783"}),
    ],
)
def test_missing_or_partial_session_target_refuses_before_any_migration_write(
    monkeypatch, capsys, deploy_env, variables,
) -> None:
    _clear_session_target(monkeypatch)
    monkeypatch.setenv("ODP_DEPLOY_ENV", deploy_env)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://user:pass@db/oday")
    _forbid_migration_writes(monkeypatch)

    assert entrypoint.run_migration() == entrypoint.EXIT_FAILED
    output = capsys.readouterr().out
    receipt = json.loads(output)
    assert receipt["status"] == "failed"
    assert receipt["failed_stage"] == "session_target"
    assert receipt["committed_stages"] == []
    assert "oday_r1783" not in output and "pass@" not in output


def test_non_production_migration_without_session_target_is_unchanged(monkeypatch, capsys) -> None:
    from apps.cli.oday_cli import ops

    _clear_session_target(monkeypatch)
    monkeypatch.setenv("ODP_DEPLOY_ENV", "dev")
    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://user:pass@db/oday")
    calls: list[str] = []
    monkeypatch.setattr(
        ops.subprocess, "run",
        lambda command, **_kwargs: calls.append("alembic") or SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        ops, "apply_upgrade_to_database",
        lambda url: calls.append("intake") or SimpleNamespace(manifest_sha256="a" * 64, steps=("001",)),
    )
    monkeypatch.setattr(
        entrypoint, "_verify_runtime_schema", lambda url, _outcome: calls.append("bootstrap")
    )

    assert entrypoint.run_migration() == 0
    assert calls == ["alembic", "intake", "bootstrap"]
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"


def test_alembic_failure_reports_its_commit_as_unknown_not_rolled_back(monkeypatch, capsys) -> None:
    """Alembic owns its transaction in a subprocess; a nonzero exit does not
    show whether it refused before writing or failed while committing."""

    from apps.cli.oday_cli import ops

    _clear_session_target(monkeypatch)
    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://user:pass@db/oday")
    monkeypatch.setattr(ops.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=1))
    monkeypatch.setattr(ops, "apply_upgrade_to_database", lambda _url: pytest.fail("intake started"))
    monkeypatch.setattr(
        entrypoint, "_verify_runtime_schema", lambda _url, _outcome: pytest.fail("bootstrap started")
    )

    assert entrypoint.run_migration() == entrypoint.EXIT_FAILED
    output = capsys.readouterr().out
    receipt = json.loads(output)
    assert receipt["failed_stage"] == "alembic_upgrade"
    assert receipt["committed_stages"] == []
    assert receipt["commit_unknown_stages"] == ["alembic_upgrade"]
    assert "rolled" not in output.lower() and "rollback" not in output.lower()


class _FakeCursor:
    def __init__(self, row=None) -> None:
        self.row = row
        self.rowcount = -1

    def fetchone(self):
        return self.row

    def fetchall(self):
        return []


class _FakeWritingConnection:
    """A psycopg-shaped connection that records commits and injects one fault.

    ``pre_write_refusal`` reports another session database; ``before_commit``
    fails the first INSERT inside the transaction; ``commit_failure`` raises
    from the commit itself; ``after_commit`` fails the first catalog read
    after the transaction committed (readback / schema validation).
    """

    def __init__(self, fault: str) -> None:
        import psycopg

        self._psycopg = psycopg
        self.fault = fault
        self.committed = False
        self.writes: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    @contextmanager
    def transaction(self):
        yield self
        if self.fault == "commit_failure" and self.writes:
            raise self._psycopg.OperationalError("synthetic connection loss during COMMIT")
        self.committed = True

    def execute(self, sql, params=None):
        from shared.infrastructure.persistence.postgresql import SESSION_TARGET_SQL

        text = sql if isinstance(sql, str) else str(sql)
        if text == SESSION_TARGET_SQL:
            database = "other_db" if self.fault == "pre_write_refusal" else "review_db"
            return _FakeCursor({"current_database": database, "current_user": "review_user"})
        if "to_regclass" in text:
            if self.committed and self.fault == "after_commit":
                raise RuntimeError("synthetic catalog read failure after commit")
            return _FakeCursor({"relation": None})
        stripped = text.lstrip().upper()
        if stripped.startswith(("CREATE", "INSERT", "ALTER", "--")):
            if stripped.startswith("INSERT") and self.fault == "before_commit":
                raise RuntimeError("synthetic write failure before commit")
            self.writes.append(text)
        return _FakeCursor()


class _FakePool:
    def __init__(self, connection) -> None:
        self._connection_object = connection

    @contextmanager
    def connection(self):
        yield self._connection_object

    def close(self) -> None:
        pass


@pytest.mark.parametrize("stage", ["assisted_intake_upgrade", "runtime_bootstrap"])
@pytest.mark.parametrize(
    ("fault", "commit_outcome"),
    [
        ("pre_write_refusal", "not_committed"),
        ("before_commit", "not_committed"),
        ("commit_failure", "unknown"),
        ("after_commit", "committed"),
    ],
)
def test_failed_receipt_reports_what_each_transaction_owner_observed(
    monkeypatch, capsys, stage, fault, commit_outcome,
) -> None:
    """Real run_migration -> ops -> intake apply / PostgresEngine bootstrap.

    A stage that fails after its own commit (intake readback, runtime schema
    validation) reports that stage as committed; a failed commit is unknown;
    a refusal or failure inside the transaction is neither. A wrong session
    target sends no write at all.
    """

    from apps.cli.oday_cli import ops
    from shared.infrastructure.persistence import postgresql

    _clear_session_target(monkeypatch)
    monkeypatch.setenv("ODP_DEPLOY_ENV", "production")
    monkeypatch.setenv("ODAY_EXPECTED_DATABASE", "review_db")
    monkeypatch.setenv("ODAY_EXPECTED_DB_USER", "review_user")
    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://review_user:synthetic@invalid/review_db")
    monkeypatch.setattr(ops.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0))
    connection = _FakeWritingConnection(fault)
    if stage == "assisted_intake_upgrade":
        monkeypatch.setattr("psycopg.connect", lambda *_a, **_k: connection)
        monkeypatch.setattr(
            entrypoint, "_verify_runtime_schema", lambda _url, _outcome: pytest.fail("bootstrap started")
        )
        committed_before = ["alembic_upgrade"]
    else:
        monkeypatch.setattr(
            ops, "apply_upgrade_to_database",
            lambda _url: SimpleNamespace(manifest_sha256="a" * 64, steps=("001",)),
        )
        monkeypatch.setattr(postgresql, "_build_pool", lambda *_a, **_k: _FakePool(connection))
        committed_before = ["alembic_upgrade", "assisted_intake_upgrade"]

    assert entrypoint.run_migration() == entrypoint.EXIT_FAILED
    output = capsys.readouterr().out
    receipt = json.loads(output.strip().splitlines()[-1])

    assert receipt["status"] == "failed" and receipt["failed_stage"] == stage
    assert connection.committed is (commit_outcome == "committed")
    if fault == "pre_write_refusal":
        assert connection.writes == []
    else:
        assert connection.writes
    assert receipt["committed_stages"] == committed_before + (
        [stage] if commit_outcome == "committed" else []
    )
    assert receipt["commit_unknown_stages"] == ([stage] if commit_outcome == "unknown" else [])
    assert "rolled" not in output.lower() and "rollback" not in output.lower()
    assert "synthetic@" not in output


# --- Real PostgreSQL through the real migration entrypoint --------------------

_requires_postgis = pytest.mark.skipif(
    not os.environ.get("INTAKE_TEST_DATABASE_URL"),
    reason="INTAKE_TEST_DATABASE_URL (PostGIS) is not configured",
)
_WRITE_SQL = re.compile(r"^\s*(CREATE|ALTER|INSERT|UPDATE|DELETE|DROP|COMMENT|GRANT|REVOKE|TRUNCATE)\b", re.I)


def _session_target_env(monkeypatch, database, *, deploy_env="production", db_name=None, user=None):
    _clear_session_target(monkeypatch)
    monkeypatch.setenv("ODP_DEPLOY_ENV", deploy_env)
    monkeypatch.setenv("ODAY_DATABASE_URL", database.url())
    monkeypatch.setenv("ODAY_EXPECTED_DATABASE", db_name or database.dbname)
    monkeypatch.setenv("ODAY_EXPECTED_DB_USER", user or str(database.server.admin_params.get("user") or "postgres"))


def _untouched(database) -> bool:
    with database.connect() as conn:
        row = conn.execute(
            "SELECT to_regclass('public.oday_plus_alembic_version'), to_regclass('public.alembic_version'), "
            "to_regnamespace('odp_runtime'), to_regnamespace('core'), "
            "(SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            " WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast', 'tiger', "
            " 'tiger_data', 'topology') AND c.relkind IN ('r', 'p') AND c.relname <> 'spatial_ref_sys')"
        ).fetchone()
    return tuple(row) == (None, None, None, None, 0)


@_requires_postgis
def test_real_migration_entrypoint_passes_on_the_approved_session_target(
    intake_blank_db, monkeypatch, capsys,
) -> None:
    _session_target_env(monkeypatch, intake_blank_db)

    assert entrypoint.run_migration() == 0, capsys.readouterr().out
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["status"] == "succeeded" and receipt["runtime_schema_verified"] is True
    assert not _untouched(intake_blank_db)


@_requires_postgis
def test_native_staging_policy_digest_matches_the_release_migration(
    intake_blank_db, monkeypatch, capsys,
) -> None:
    from product_ops.deployment.staging_snapshot import (
        StagingSnapshotValidationError,
        verify_staging_seeded_policies,
    )
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    _session_target_env(monkeypatch, intake_blank_db, deploy_env="staging")
    monkeypatch.setenv("ODP_RELEASE_PROFILE", "full")
    assert entrypoint.run_migration() == 0, capsys.readouterr().out

    tenant = "b7860230-d250-4144-9d93-5049ee19fa76"
    engine = PostgresEngine(intake_blank_db.url(), bootstrap=False, validate_schema=False)
    try:
        with engine.transaction():
            engine.execute("SET LOCAL TIME ZONE 'UTC'")
            engine.execute(
                "INSERT INTO core.tenants (tenant_id, tenant_name) VALUES (?::uuid, ?)",
                (tenant, "Native policy test tenant"),
            )
            verify_staging_seeded_policies(engine, tenant_id=tenant)
            engine.execute(
                "UPDATE workflow.decision_policies SET parameters = '{}'::jsonb "
                "WHERE tenant_id = ?::uuid AND policy_label = 'four-light-policy-v1'",
                (tenant,),
            )
            with pytest.raises(StagingSnapshotValidationError, match="differ from the native tenant defaults"):
                verify_staging_seeded_policies(engine, tenant_id=tenant)
    finally:
        engine.close()


def test_full_snapshot_readback_requires_forecast_before_connecting(monkeypatch, capsys) -> None:
    from product_ops.deployment.release_manifest import compute_data_contract_digest
    from shared.infrastructure.persistence import postgresql

    tenant = "b7860230-d250-4144-9d93-5049ee19fa76"
    candidate_sha = "d" * 40
    monkeypatch.setenv("ODP_DEPLOY_ENV", "staging")
    monkeypatch.setenv("ODP_RELEASE_PROFILE", "full")
    monkeypatch.setenv("ODP_STAGING_RELEASE_ID", "odp-snapshot-test")
    monkeypatch.setenv("ODP_TENANT_ID", tenant)
    monkeypatch.setenv("ODAY_RELEASE_SHA", candidate_sha)
    monkeypatch.setenv("ODAY_DATABASE_URL", "postgresql://reader@127.0.0.1:5432/disposable")

    def reject_connection(*_args, **_kwargs):
        pytest.fail("Full snapshot readback must validate the projection before connecting")

    monkeypatch.setattr(postgresql, "PostgresEngine", reject_connection)
    code = entrypoint.main([
        "snapshot-readback", "--release-id=odp-snapshot-test", f"--candidate-sha={candidate_sha}",
        "--project-id=oday-staging-project", "--runtime-service-account=synthetic@invalid",
        f"--data-contract-digest={compute_data_contract_digest()}", "--database=disposable",
        "--database-user=reader", f"--tenant={tenant}", "--rows=core.tenants=1",
        "--rows=core.stores=10", "--rows=odp_runtime.durable_documents=1",
    ])
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == entrypoint.EXIT_FAILED
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "configuration"


@_requires_postgis
def test_native_full_snapshot_verifies_the_existing_audit_chain_and_delivery_scope(
    intake_blank_db, monkeypatch, capsys,
) -> None:
    from product_ops.deployment.staging_snapshot import (
        StagingSnapshotValidationError,
        verify_staging_snapshot_audit,
    )
    from shared.audit.durable_delivery import COLLECTION as DURABLE_DELIVERY
    from shared.audit.events import AuditEvent
    from shared.audit.platform_flag_delivery import COLLECTION as PLATFORM_DELIVERY
    from shared.audit.retained_delivery import COLLECTION as RETAINED_DELIVERY
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore, PostgresEngine

    _session_target_env(monkeypatch, intake_blank_db, deploy_env="staging")
    monkeypatch.setenv("ODP_RELEASE_PROFILE", "full")
    assert entrypoint.run_migration() == 0, capsys.readouterr().out

    engine = PostgresEngine(intake_blank_db.url(), bootstrap=False, validate_schema=False)
    try:
        event = DurableAuditLog(engine).record(AuditEvent(
            event_type="snapshot.test", actor="local-fixture", action="record",
            resource="snapshot", outcome="ok", correlation_id="native-audit-check",
        ))
        with engine.transaction():
            engine.execute("SET TRANSACTION READ ONLY")
            verify_staging_snapshot_audit(engine)
        store = PostgresDocumentStore(engine)
        for collection in (PLATFORM_DELIVERY, DURABLE_DELIVERY + ".tenant.fixture",
                           RETAINED_DELIVERY + ".tenant.fixture"):
            with engine.transaction():
                store.put(collection, "orphan-intent", {})
                with pytest.raises(StagingSnapshotValidationError, match="depends on source delivery state"):
                    verify_staging_snapshot_audit(engine)
                engine.execute("DELETE FROM odp_runtime.durable_documents WHERE collection = ?", (collection,))
        DurableAuditLog(engine).record(AuditEvent(
            event_type="snapshot.test", actor="local-fixture", action="record",
            resource="feature_flag:local", outcome="ok", correlation_id="native-linked-audit-check",
            metadata={"audit_delivery_job_type": "durable-audit-delivery"},
        ))
        with engine.transaction():
            engine.execute("SET TRANSACTION READ ONLY")
            with pytest.raises(StagingSnapshotValidationError, match="depends on source delivery state"):
                verify_staging_snapshot_audit(engine)
        engine.execute("UPDATE odp_runtime.durable_audit_events SET action = ? WHERE event_id = ?",
                       ("mutated", event.event_id))
        with engine.transaction():
            engine.execute("SET TRANSACTION READ ONLY")
            with pytest.raises(StagingSnapshotValidationError, match="valid audit chain"):
                verify_staging_snapshot_audit(engine)
    finally:
        engine.close()


@_requires_postgis
@pytest.mark.parametrize("mismatch", ["database", "user"])
def test_real_migration_entrypoint_refuses_wrong_session_target_before_any_write(
    intake_blank_db, monkeypatch, capsys, mismatch,
) -> None:
    _session_target_env(
        monkeypatch, intake_blank_db,
        db_name="oday_r1783" if mismatch == "database" else None,
        user="oday_r1783" if mismatch == "user" else None,
    )

    assert entrypoint.run_migration() == entrypoint.EXIT_FAILED
    output = capsys.readouterr().out
    receipt = json.loads(output.strip().splitlines()[-1])
    assert receipt["failed_stage"] == "alembic_upgrade" and receipt["committed_stages"] == []
    assert _untouched(intake_blank_db)
    assert intake_blank_db.dbname not in output


@_requires_postgis
def test_real_migration_entrypoint_refuses_alembic_config_url_override(
    intake_blank_db, intake_pg_server, monkeypatch, capsys, tmp_path,
) -> None:
    """An Alembic config naming a second database cannot replace the target."""

    import subprocess

    from apps.cli.oday_cli import ops
    from tests.conftest import IntakeDatabase

    other = IntakeDatabase(server=intake_pg_server, dbname=intake_pg_server.create_database())
    try:
        source = (ROOT / "infra/db/migrations/alembic.ini").read_text(encoding="utf-8")
        override = tmp_path / "alembic.ini"
        override.write_text(
            source.replace(
                "[alembic]\n",
                "[alembic]\nsqlalchemy.url = " + other.url(driver="psycopg").replace("%", "%%") + "\n",
                1,
            ),
            encoding="utf-8",
        )
        real_run = subprocess.run

        def with_override(command, **kwargs):
            command = list(command)
            command[command.index("-c") + 1] = str(override)
            return real_run(command, cwd=ROOT, **kwargs)

        monkeypatch.setattr(ops.subprocess, "run", with_override)
        # Both URLs name the same user; only the database differs.
        _session_target_env(monkeypatch, intake_blank_db)

        assert entrypoint.run_migration() == entrypoint.EXIT_FAILED
        receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert receipt["failed_stage"] == "alembic_upgrade"
        assert _untouched(intake_blank_db) and _untouched(other)
    finally:
        intake_pg_server.drop_database(other.dbname)


@_requires_postgis
@pytest.mark.parametrize("approved", [True, False])
def test_every_writing_connection_checks_the_session_target_before_its_first_write(
    intake_blank_db, monkeypatch, capsys, approved,
) -> None:
    """Spy on every statement psycopg sends (Alembic, intake and bootstrap).

    Alembic runs in-process here so the spy sees its connection too. On each
    connection the target query must precede the first write; with a wrong
    target no write may be sent at all.
    """

    import psycopg
    from alembic.config import main as alembic_main

    from apps.cli.oday_cli import ops
    from shared.infrastructure.persistence.postgresql import SESSION_TARGET_SQL

    # Keep connection objects (not ids) so a closed one is never confused
    # with a later connection that reuses its address.
    statements: list[tuple[object, str]] = []
    real_execute = psycopg.Cursor.execute

    def spy(cursor, query, *args, **kwargs):
        text = query if isinstance(query, str) else query.as_string(cursor.connection)
        statements.append((cursor.connection, text))
        return real_execute(cursor, query, *args, **kwargs)

    def in_process_alembic(command, **_kwargs):
        try:
            alembic_main(argv=list(command[1:]))
        except (Exception, SystemExit):
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(psycopg.Cursor, "execute", spy)
    monkeypatch.setattr(ops.subprocess, "run", in_process_alembic)
    _session_target_env(monkeypatch, intake_blank_db, user=None if approved else "oday_r1783")

    result = entrypoint.run_migration()
    capsys.readouterr()

    writes = [(conn, sql) for conn, sql in statements if _WRITE_SQL.match(sql)]
    if not approved:
        assert result == entrypoint.EXIT_FAILED
        assert writes == []
        assert _untouched(intake_blank_db)
        return
    assert result == 0
    writing_connections = list({id(conn): conn for conn, _sql in writes}.values())
    # Alembic, assisted intake and bootstrap each write on their own connection.
    assert len(writing_connections) >= 3
    for conn in writing_connections:
        own = [sql for owner, sql in statements if owner is conn]
        first_write = next(index for index, sql in enumerate(own) if _WRITE_SQL.match(sql))
        assert SESSION_TARGET_SQL in own[:first_write], own[:first_write]


@_requires_postgis
@pytest.mark.parametrize("stage", ["assisted_intake_upgrade", "runtime_bootstrap"])
def test_real_post_commit_validation_failure_reports_the_stage_as_committed(
    intake_blank_db, monkeypatch, capsys, stage,
) -> None:
    """The intake readback and the runtime schema validation run after their
    own commit; failing them leaves that stage's ledger written."""

    from shared.infrastructure.persistence import assisted_listing_intake

    _session_target_env(monkeypatch, intake_blank_db)
    if stage == "assisted_intake_upgrade":
        monkeypatch.setattr(
            assisted_listing_intake, "ALL_TABLES",
            (*assisted_listing_intake.ALL_TABLES, "odp_runtime.r1783_absent_relation"),
        )
        ledger = "odp_runtime.assisted_intake_schema_migrations"
        expected = ["alembic_upgrade", "assisted_intake_upgrade"]
    else:
        def missing_tables(_engine):
            raise RuntimeError("synthetic validation failure after bootstrap commit")

        monkeypatch.setattr(assisted_listing_intake, "validate_required_tables", missing_tables)
        ledger = "odp_runtime.schema_migrations"
        expected = ["alembic_upgrade", "assisted_intake_upgrade", "runtime_bootstrap"]

    assert entrypoint.run_migration() == entrypoint.EXIT_FAILED
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["failed_stage"] == stage
    assert receipt["committed_stages"] == expected
    assert receipt["commit_unknown_stages"] == []
    with intake_blank_db.connect() as conn:
        assert conn.execute(f"SELECT count(*) FROM {ledger}").fetchone()[0] > 0


def test_public_egress_probe_fails_closed_on_timeout(monkeypatch, capsys) -> None:
    def timeout(*_args, **_kwargs):
        raise TimeoutError("probe timed out")

    monkeypatch.setattr(entrypoint.urllib.request, "urlopen", timeout)

    assert entrypoint.run_public_egress_probe() == entrypoint.EXIT_FAILED
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "failed"
    assert receipt["reason"] == "public_probe_error_unclassified"


def test_public_egress_probe_fails_closed_on_wrapped_timeout(monkeypatch, capsys) -> None:
    def timeout(*_args, **_kwargs):
        raise urllib.error.URLError(TimeoutError("probe timed out"))

    monkeypatch.setattr(entrypoint.urllib.request, "urlopen", timeout)

    assert entrypoint.run_public_egress_probe() == entrypoint.EXIT_FAILED
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "failed"
    assert receipt["reason"] == "public_probe_error_unclassified"


@pytest.mark.parametrize(
    "failure",
    [
        OSError("network unavailable"),
        urllib.error.URLError("temporary DNS failure"),
    ],
)
def test_public_egress_probe_fails_closed_on_unclassified_network_failure(
    monkeypatch, capsys, failure
) -> None:
    def unavailable(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(entrypoint.urllib.request, "urlopen", unavailable)

    assert entrypoint.run_public_egress_probe() == entrypoint.EXIT_FAILED
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "failed"
    assert receipt["reason"] == "public_probe_error_unclassified"


def test_public_egress_probe_accepts_explicit_network_policy_denial(
    monkeypatch, capsys
) -> None:
    def denied(*_args, **_kwargs):
        raise urllib.error.URLError(OSError(errno.ENETUNREACH, "network unreachable"))

    monkeypatch.setattr(entrypoint.urllib.request, "urlopen", denied)
    monkeypatch.setenv("ODAY_RELEASE_SHA", "a" * 40)
    monkeypatch.setenv("ODP_RELEASE_MANIFEST_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ODP_CLOUD_RUN_JOB_NAME", "oday-worker-r-aaaaaaaaaaaa")
    monkeypatch.setenv("ODP_CLOUD_RUN_VPC_EGRESS", "all-traffic")

    assert entrypoint.run_public_egress_probe() == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "succeeded"
    assert receipt["reason"] == "public_canary_denied"
    assert receipt["denial_errno"] == errno.ENETUNREACH
    assert receipt["candidate_sha"] == "a" * 40
    assert receipt["manifest_digest"] == "sha256:" + "b" * 64
    assert receipt["job"] == "oday-worker-r-aaaaaaaaaaaa"
    assert receipt["vpc_egress"] == "ALL_TRAFFIC"
    assert receipt["result"] == "passed"
    assert receipt["execution"] == "succeeded"

    # Runtime Release 37214228121 attempt 3 refused this receipt because the
    # container omitted secret_values_redacted; the deploy script feeds the
    # exact Cloud Logging receipt through this validator.
    from delivery_toolchain.release.release_manifest import (
        validate_sources_off_probe_receipt,
    )

    assert (
        validate_sources_off_probe_receipt(
            receipt,
            expected_candidate_sha="a" * 40,
            expected_manifest_digest="sha256:" + "b" * 64,
            expected_egress="ALL_TRAFFIC",
        )
        == []
    )


# --- ODP-DEPLOY-WORKER-JOB-EXECUTION-001 ------------------------------------
# Regression for Deploy Dev run 30412416116 / Cloud Run execution
# oday-worker-r-79cf9b67e62c-6fhw5. The dev worker job is deployed with
# ODP_PRODUCTION_PROVIDER_IDS=poi.commercial_api,geocode.primary_api,
# admin_boundary.official_dataset while the scheduler enqueues an hourly
# external-fetch for listing.partner_feed. The handler flattened that
# fail-closed allowlist rejection into a plain RuntimeError, so the worker
# retried it three times, opened the provider circuit (which then masked the
# real reason code), dead-lettered the job and exited 1 -- blocking every
# deployment, on every tick, forever.

LIVE_DEV_WORKER_ENV = {
    "ODP_EXTERNAL_PROVIDER_MODE": "live",
    "ODP_DEPLOY_ENV": "dev",
    "ODP_PRODUCTION_PROVIDER_IDS": (
        "poi.commercial_api,geocode.primary_api,admin_boundary.official_dataset"
    ),
    # The reproduction is of a deployment that still owned external fetch.
    # ODP-XR-CUTOVER-ACTIVATE-002 made ``PLATFORM_PRIMARY`` the default, where
    # the handler refuses the job outright -- which would retire the regression
    # rather than keep it pinned.
    FACADE_MODE_ENV: CUTOVER_MODE_LEGACY_ONLY,
}

SCHEDULED_FETCH_PAYLOAD = {
    "tenant_id": "tenant-dev",
    "provider_id": "listing.partner_feed",
    "schedule_id": "hourly-listing",
    "freshness_sla_hours": 6,
}


def _apply_live_dev_worker_env(monkeypatch) -> None:
    for name, value in LIVE_DEV_WORKER_ENV.items():
        monkeypatch.setenv(name, value)


def test_worker_drains_deselected_provider_fetch_without_retrying(
    monkeypatch, capsys
) -> None:
    """The exact deploy-gate reproduction: one attempt, terminal, exit 0."""
    _apply_live_dev_worker_env(monkeypatch)
    monkeypatch.setenv("ODAY_RELEASE_SHA", "79cf9b67e62ce9fbd762b6695a214965ea9fe258")
    bundle = build_persistence()
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="external-fetch", payload=dict(SCHEDULED_FETCH_PAYLOAD)),
        correlation_id="corr-deselected-provider",
    )
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)

    result = entrypoint.run_worker(max_jobs=1, require_job=True)

    assert result == 0
    persisted = bundle.job_queue.get(job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.SUCCEEDED
    # The pre-fix failure burned three retries before dead-lettering.
    assert persisted.attempts == 1
    assert "_retry_count" not in persisted.payload
    assert bundle.job_queue.count_active_jobs() == 0

    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["receipt_kind"] == "worker"
    assert receipt["status"] == "bounded_complete"
    assert receipt["queue_active"] == 0
    assert receipt["release_sha"] == "79cf9b67e62ce9fbd762b6695a214965ea9fe258"
    assert receipt["processed"] == [
        {
            "attempts": 1,
            "has_error": False,
            "job_id": job.job_id,
            "job_status": "succeeded",
            "job_type": "external-fetch",
            "outcome": "succeeded",
            "retry_count": 0,
        }
    ]


def test_deselected_provider_fetch_stays_auditable_as_a_blocked_run(monkeypatch) -> None:
    """Skipping the queue job must not hide the run: no data, full audit trail."""
    _apply_live_dev_worker_env(monkeypatch)
    bundle = build_persistence()
    bundle.job_queue.enqueue(
        JobRequest(job_type="external-fetch", payload=dict(SCHEDULED_FETCH_PAYLOAD)),
        correlation_id="corr-deselected-audit",
    )
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)

    assert entrypoint.run_worker(max_jobs=1, require_job=True) == 0

    runs = bundle.ingestion_run_store.list_runs(provider_id="listing.partner_feed")
    assert [run.status for run in runs] == ["FAILED"]
    assert runs[0].data_status == "BLOCKED"
    assert runs[0].alerts[0]["reason_code"] == "provider_not_selected"
    # Nothing was fabricated: no snapshot, and the watermark never advanced.
    assert runs[0].raw_snapshot_id == ""
    assert runs[0].last_success_watermark_after is None
    assert bundle.external_fetch_state_store.last_success_watermark(
        "listing.partner_feed"
    ) is None


def test_disabled_provider_fetch_stays_auditable_without_cutover_failure(
    monkeypatch,
) -> None:
    """Provider-off is a successful worker drain with a blocked no-fetch receipt."""
    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", "disabled")
    monkeypatch.setenv("ODP_DEPLOY_ENV", "production")
    # Consumer-only releases normally use PLATFORM_PRIMARY. Provider-off must
    # take precedence so the probe still reaches the scheduler's blocked path.
    monkeypatch.delenv(FACADE_MODE_ENV, raising=False)
    bundle = build_persistence()
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="external-fetch", payload=dict(SCHEDULED_FETCH_PAYLOAD)),
        correlation_id="corr-provider-disabled",
    )
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)

    assert entrypoint.run_worker(max_jobs=1, require_job=True) == 0
    persisted = bundle.job_queue.get(job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.SUCCEEDED
    runs = bundle.ingestion_run_store.list_runs(provider_id="listing.partner_feed")
    assert [run.status for run in runs] == ["FAILED"]
    assert runs[0].alerts[0]["reason_code"] == "provider_mode_disabled"
    assert runs[0].source_snapshot_ids == ()


def test_worker_dead_letters_unregistered_provider_on_the_first_attempt(
    monkeypatch,
) -> None:
    """Other fail-closed configuration codes stay failures -- just not retried."""
    _apply_live_dev_worker_env(monkeypatch)
    bundle = build_persistence()
    job, _ = bundle.job_queue.enqueue(
        JobRequest(
            job_type="external-fetch",
            payload={**SCHEDULED_FETCH_PAYLOAD, "provider_id": "listing.no_such_feed"},
        ),
        correlation_id="corr-unregistered-provider",
    )
    monkeypatch.setattr(entrypoint, "bootstrap_runtime", lambda: bundle)

    assert entrypoint.run_worker(max_jobs=1, require_job=True) == entrypoint.EXIT_FAILED
    persisted = bundle.job_queue.get(job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.FAILED
    assert persisted.attempts == 1
    # The dead-letter carries the true root cause, not a masked circuit message.
    assert "provider_not_registered" in (persisted.error_message or "")


_PRODUCTION_GCS_CALLBACKS = frozenset(['test_disabled_provider_fetch_stays_auditable_without_cutover_failure'])


@pytest.fixture(autouse=True)
def _owned_gcs_for_original_production_callbacks(request, monkeypatch):
    if request.node.originalname not in _PRODUCTION_GCS_CALLBACKS:
        yield
        return
    with owned_production_gcs_worm(monkeypatch):
        yield
