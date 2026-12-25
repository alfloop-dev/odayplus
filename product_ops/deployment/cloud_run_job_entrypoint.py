#!/usr/bin/env python3
"""Run one bounded Cloud Run Job task with a verifiable runtime receipt."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import logging
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from apps.api.server import bootstrap_runtime, build_scheduler, build_worker
from apps.cli.oday_cli.ops import build_migration_run, stage_commit_outcome
from apps.scheduler.oday_scheduler.main import (
    SchedulerNativeIntakeHandoffError,
    SchedulerTenantConfigurationError,
)
from shared.infrastructure.persistence.postgresql import TransactionOutcome
from shared.jobs.queue import JobRecord, JobStatus

EXIT_FAILED = 1
EXIT_CONTRACT_INVALID = 2
EXIT_RETRY_QUEUED = 75
PUBLIC_EGRESS_PROBE_URL = "https://example.com/"
# Only kernel-level routing/permission denials are proof that the canary was
# blocked by the VPC default-deny contract. Timeouts, DNS failures, and other
# generic URL errors can equally mean a broken runner or a transient outage;
# treating those as success would turn an unavailable probe into false evidence.
PUBLIC_EGRESS_DENY_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EPERM,
        errno.ENETDOWN,
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
    }
)
_CLOUD_RUN_ALL_TRAFFIC_ALIASES = frozenset({"all", "all-traffic", "all_traffic"})


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _emit_receipt(kind: str, status: str, **details: Any) -> None:
    from shared.runtime_config import get_release_identity

    payload = {
        "schema_version": 1,
        "receipt_kind": kind,
        "status": status,
        "release_sha": get_release_identity(),
        "environment": os.environ.get("ODP_DEPLOY_ENV") or os.environ.get("ODAY_ENV", ""),
        "cloud_run_execution": os.environ.get("CLOUD_RUN_EXECUTION", ""),
        "cloud_run_task_index": os.environ.get("CLOUD_RUN_TASK_INDEX", ""),
        "recorded_at": _now(),
        **details,
    }
    print(json.dumps(payload, sort_keys=True), flush=True)


def _is_explicit_public_egress_denial(exc: BaseException) -> bool:
    """Return whether *exc* is an explicit local network-policy denial.

    ``urllib.error.URLError`` wraps the underlying ``OSError`` in ``reason``.
    A socket timeout is deliberately not accepted: it says the canary could
    not be classified, not that the firewall denied it.
    """

    cause: BaseException = exc
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        cause = exc.reason
    if isinstance(cause, socket.timeout) or isinstance(cause, TimeoutError):
        return False
    return isinstance(cause, OSError) and cause.errno in PUBLIC_EGRESS_DENY_ERRNOS


def _public_egress_receipt_content_digest(
    *,
    resolved_egress: str,
    result: str,
    reason: str,
) -> str:
    """Hash the receipt's semantic fields without importing build tooling."""

    payload = {
        "expected": "denied",
        "reason": reason,
        "receipt_kind": "public_egress_probe",
        "result": result,
        "vpc_egress": resolved_egress,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _emit_public_egress_receipt(
    *,
    status: str,
    reason: str,
    **details: Any,
) -> None:
    """Emit the canonical, secret-free receipt consumed by Runtime Release.

    The deploy entrypoint reads this exact JSON object back from Cloud Logging.
    Keeping the candidate, admitted manifest, resolved egress, and semantic
    content digest in the container receipt prevents a local deploy script from
    turning a successful command exit into an unverified denial claim.
    """

    from shared.runtime_config import get_release_identity

    result = "passed" if status == "succeeded" else "failed"
    raw_egress = os.environ.get("ODP_CLOUD_RUN_VPC_EGRESS", "").strip()
    resolved_egress = (
        "ALL_TRAFFIC" if raw_egress.lower() in _CLOUD_RUN_ALL_TRAFFIC_ALIASES else raw_egress
    )
    _emit_receipt(
        "public_egress_probe",
        status,
        # Required by validate_sources_off_probe_receipt; the receipt carries no
        # secret values, only release identity and the probe outcome.
        secret_values_redacted=True,
        candidate_sha=get_release_identity(),
        manifest_digest=os.environ.get("ODP_RELEASE_MANIFEST_DIGEST", ""),
        job=(os.environ.get("CLOUD_RUN_JOB") or os.environ.get("ODP_CLOUD_RUN_JOB_NAME", "")),
        probe_url=PUBLIC_EGRESS_PROBE_URL,
        expected="denied",
        vpc_egress=resolved_egress,
        result=result,
        reason=reason,
        execution="succeeded" if status == "succeeded" else "failed",
        receipt_content_digest=_public_egress_receipt_content_digest(
            resolved_egress=resolved_egress,
            result=result,
            reason=reason,
        ),
        **details,
    )


def _database_urls(value: str) -> tuple[str, str]:
    """Return SQLAlchemy/psycopg forms without exposing credentials."""

    if value.startswith("postgresql+psycopg://"):
        return value, "postgresql://" + value.removeprefix("postgresql+psycopg://")
    if value.startswith("postgresql://"):
        return "postgresql+psycopg://" + value.removeprefix("postgresql://"), value
    if value.startswith("postgres://"):
        suffix = value.removeprefix("postgres://")
        return "postgresql+psycopg://" + suffix, "postgresql://" + suffix
    raise ValueError("ODAY_DATABASE_URL must use postgres:// or postgresql://")


def _verify_runtime_schema(database_url: str, outcome: TransactionOutcome) -> None:
    from shared.infrastructure.persistence.assisted_listing_intake import (
        validate_required_tables,
    )
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    # The same bootstrap-then-validate order as PostgresEngine(bootstrap=True,
    # validate_schema=True), spelled out so ``outcome`` can tell whether the
    # bootstrap committed before a later validation failed. The bootstrap
    # verifies the approved session target on its writing connection first.
    engine = PostgresEngine(database_url, bootstrap=False, validate_schema=False)
    try:
        engine.apply_runtime_migration(outcome)
        engine.validate_schema()
        validate_required_tables(engine)
    finally:
        engine.close()


def _install_model_ready_schema(database_url: str, outcome: TransactionOutcome) -> str:
    from apps.data_platform.schema import install_control_schema
    from product_ops.modeling.install_views import ModelReadyViewInstaller
    from shared.infrastructure.persistence.postgresql import (
        PostgresEngine,
        expected_session_target,
        verify_session_target,
    )

    if expected_session_target() is None:
        raise ValueError("Full model-ready schema installation requires the admitted database and role")
    engine = PostgresEngine(database_url, bootstrap=False, validate_schema=False)
    try:
        with engine.transaction(), engine._connection() as connection:
            verify_session_target(connection)
            install_control_schema(connection)
            report = ModelReadyViewInstaller(engine).install()
            outcome.state = TransactionOutcome.UNKNOWN
        outcome.state = TransactionOutcome.COMMITTED
        return report["sql_sha256"]
    finally:
        engine.close()


class TrackingJobQueue:
    """Delegate queue operations while retaining worker/scheduler receipts."""

    def __init__(self, delegate: Any) -> None:
        self._delegate = delegate
        self.claimed: list[JobRecord] = []
        self.enqueued: list[tuple[JobRecord, bool]] = []
        self.claim_errors: list[Exception] = []
        self.enqueue_errors: list[Exception] = []

    def claim_next(self, worker_id: str = "cloud-run-worker", *, audit_only: bool = False) -> JobRecord | None:
        try:
            if audit_only:
                record = self._delegate.claim_next(worker_id=worker_id, audit_only=True)
            else:
                record = self._delegate.claim_next(worker_id=worker_id)
        except Exception as exc:
            self.claim_errors.append(exc)
            raise
        if record is not None:
            self.claimed.append(record)
        return record

    def enqueue(self, request: Any, *, correlation_id: str) -> tuple[JobRecord, bool]:
        try:
            receipt = self._delegate.enqueue(request, correlation_id=correlation_id)
        except Exception as exc:
            self.enqueue_errors.append(exc)
            raise
        self.enqueued.append(receipt)
        return receipt

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


# The two simulated tenants the six live acceptance journeys run in. Which
# counts matter, and how to read them, is recorded in docs/evidence/runtime/
# ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001/dev-prerequisites.md section 5.
_ACCEPTANCE_TENANTS = (
    "d4fe5181-da2c-5438-bd12-230036ea6f59",
    "e34f2117-de4b-478c-82fd-13c4ef428d42",
)


@contextmanager
def _read_only_transaction(database_url: str) -> Iterator[Any]:
    """One PostgreSQL READ ONLY transaction on a connection of its own."""
    import psycopg
    from psycopg.rows import dict_row

    from shared.infrastructure.persistence.postgresql import PostgresEngine

    with psycopg.connect(database_url, connect_timeout=10, row_factory=dict_row) as connection:
        connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        connection.read_only = True
        pool = SimpleNamespace(connection=lambda: nullcontext(connection), close=lambda: None)
        engine = PostgresEngine(database_url, pool=pool, bootstrap=False, validate_schema=False)
        with engine.transaction():
            engine.execute("SET LOCAL statement_timeout = '10s'")
            engine.execute("SET LOCAL lock_timeout = '5s'")
            # A row-level security policy would otherwise hide rows silently
            # and a hidden row would be counted as absent. Off makes it an error.
            engine.execute("SET LOCAL row_security = off")
            yield engine


def _count_active_platform_admins(engine: Any) -> dict[str, Any]:
    rows = engine.query(
        "SELECT a.tenant_id, count(*) AS accounts FROM identity.accounts a "
        "JOIN identity.account_roles r USING (account_id) "
        "WHERE r.role = 'platform_admin' AND a.status = 'active' AND a.tenant_id::text IN (?, ?) "
        "GROUP BY a.tenant_id",
        _ACCEPTANCE_TENANTS,
    )
    counted = {row["tenant_id"]: row["accounts"] for row in rows}
    return {"by_tenant": {tenant: counted.get(tenant, 0) for tenant in _ACCEPTANCE_TENANTS}}


def _count_active_invited_accounts(engine: Any) -> dict[str, Any]:
    """Active accounts with an accepted invitation and both of its audit events."""
    from shared.auth import Role

    rows = engine.query(
        "SELECT i.tenant_id, r.role, GROUPING(r.role) AS is_total, "
        "count(DISTINCT a.account_id) AS accounts FROM identity.invitations i "
        "JOIN odp_runtime.durable_audit_events accepted "
        "ON accepted.correlation_id = 'identity-invitation-' || i.invitation_id::text "
        "AND accepted.event_type = 'identity.account.accept' AND accepted.outcome = 'success' "
        "JOIN identity.accounts a ON a.account_id::text = accepted.actor AND a.tenant_id = i.tenant_id "
        "LEFT JOIN identity.account_roles r ON r.account_id = a.account_id "
        "WHERE i.accepted_at IS NOT NULL AND i.revoked_at IS NULL AND a.status = 'active' "
        "AND i.tenant_id::text IN (?, ?) AND EXISTS ("
        "SELECT 1 FROM odp_runtime.durable_audit_events issued "
        "WHERE issued.correlation_id = accepted.correlation_id "
        "AND issued.event_type = 'identity.account.invite' AND issued.outcome = 'success') "
        "GROUP BY GROUPING SETS ((i.tenant_id), (i.tenant_id, r.role))",
        _ACCEPTANCE_TENANTS,
    )
    totals = dict.fromkeys(_ACCEPTANCE_TENANTS, 0)
    roles: dict[str, dict[str, int]] = {tenant: {} for tenant in _ACCEPTANCE_TENANTS}
    for row in rows:
        if row["is_total"]:
            totals[row["tenant_id"]] = row["accounts"]
        elif row["role"] in {role.value for role in Role}:
            # The column is free text; only known role names may reach the receipt.
            roles[row["tenant_id"]][row["role"]] = row["accounts"]
    return {"by_tenant": totals, "by_role": roles}


def _count_completed_sitescore_decisions(engine: Any) -> dict[str, Any]:
    """Approved or rejected decisions, through the store the product reads."""
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore
    from shared.infrastructure.persistence.repositories import DurableDecisionStore

    documents = PostgresDocumentStore(engine)
    return {
        "by_tenant": {
            tenant: sum(
                decision.is_terminal
                for decision in DurableDecisionStore(
                    TenantScopedDocumentStore(documents, tenant)
                ).list_decisions()
            )
            for tenant in _ACCEPTANCE_TENANTS
        }
    }


_ACCEPTANCE_COUNTERS = {
    "active_platform_admins": _count_active_platform_admins,
    "active_invited_accounts": _count_active_invited_accounts,
    "completed_sitescore_decisions": _count_completed_sitescore_decisions,
}


def _emit_acceptance_prerequisite_counts(database_url: str) -> None:
    """On Dev only, report what the acceptance journeys still lack, as counts.

    Runs after the migration receipt and never changes the migration result:
    whatever cannot be read is ``unknown`` with an error class and no number,
    so it cannot be mistaken for zero.
    """
    if os.environ.get("ODP_DEPLOY_ENV") != "dev":
        return
    counts: dict[str, dict[str, Any]] = {}
    failure: dict[str, str] = {}
    try:
        with _read_only_transaction(database_url) as engine:
            for name, count in _ACCEPTANCE_COUNTERS.items():
                engine.execute("SAVEPOINT acceptance_count")
                try:
                    counts[name] = {"status": "counted", **count(engine)}
                except Exception as exc:
                    counts[name] = {"status": "unknown", "error_class": type(exc).__name__}
                    engine.execute("ROLLBACK TO SAVEPOINT acceptance_count")
    except Exception as exc:
        failure = {"error_class": type(exc).__name__}
    for name in _ACCEPTANCE_COUNTERS:
        counts.setdefault(name, {"status": "unknown", **failure})
    complete = not failure and all(item["status"] == "counted" for item in counts.values())
    _emit_receipt(
        "acceptance_prerequisite_counts", "counted" if complete else "unknown", counts=counts, **failure
    )


_MIGRATION_STAGES = ("alembic_upgrade", "assisted_intake_upgrade")


def run_migration() -> int:
    original_database_url = os.environ.get("ODAY_DATABASE_URL", "")
    stage = "configuration"
    bootstrap_outcome = TransactionOutcome()
    model_ready_outcome = TransactionOutcome()
    model_ready_sha256 = None
    try:
        sqlalchemy_url, psycopg_url = _database_urls(original_database_url)
        os.environ["ODAY_DATABASE_URL"] = sqlalchemy_url
        stage = "migration"
        receipt = build_migration_run(
            environment=os.environ.get("ODP_DEPLOY_ENV", ""),
            target_revision="head",
            dry_run=False,
            include_assisted_intake=True,
        )
        stage = "runtime_bootstrap"
        os.environ["ODAY_DATABASE_URL"] = psycopg_url
        _verify_runtime_schema(psycopg_url, bootstrap_outcome)
        if (os.environ.get("ODP_RELEASE_PROFILE") == "full"
                and os.environ.get("ODP_DEPLOY_ENV") in {"staging", "production"}):
            stage = "model_ready_install"
            model_ready_sha256 = _install_model_ready_schema(psycopg_url, model_ready_outcome)
    except Exception as exc:
        # Each stage commits on its own, and a stage may fail after its own
        # commit (readback/validation). Report what each transaction owner
        # observed instead of implying a rollback. Driver errors (for example
        # a failed commit) are not RuntimeError, so every failure is receipted.
        failed_stage = getattr(exc, "failed_stage", None) or stage
        if stage == "runtime_bootstrap":
            outcome = stage_commit_outcome(
                _MIGRATION_STAGES, stage, bootstrap_outcome.state
            )
        elif stage == "model_ready_install":
            outcome = stage_commit_outcome(
                (*_MIGRATION_STAGES, "runtime_bootstrap"), stage, model_ready_outcome.state
            )
        else:
            outcome = {
                "committed_stages": tuple(getattr(exc, "committed_stages", ())),
                "commit_unknown_stages": tuple(getattr(exc, "commit_unknown_stages", ())),
            }
        _emit_receipt(
            "migration",
            "failed",
            error_class=type(exc).__name__,
            error="migration or runtime schema verification failed",
            failed_stage=failed_stage,
            committed_stages=list(outcome["committed_stages"]),
            commit_unknown_stages=list(outcome["commit_unknown_stages"]),
        )
        return EXIT_FAILED
    finally:
        if original_database_url:
            os.environ["ODAY_DATABASE_URL"] = original_database_url
        else:
            os.environ.pop("ODAY_DATABASE_URL", None)
    _emit_receipt(
        "migration",
        "succeeded",
        target_revision=receipt.target_revision,
        manifest_sha256=receipt.manifest_sha256,
        checksum_status=receipt.checksum_status,
        returncode=receipt.returncode,
        assisted_intake_manifest_sha256=(
            getattr(receipt, "assisted_intake_manifest_sha256", None)
        ),
        assisted_intake_steps=list(
            getattr(receipt, "assisted_intake_steps", ())
        ),
        assisted_intake_schema_status=getattr(
            receipt,
            "assisted_intake_schema_status",
            "verified",
        ),
        runtime_schema_verified=True,
        **({"model_ready_sql_sha256": model_ready_sha256} if model_ready_sha256 else {}),
    )
    _emit_acceptance_prerequisite_counts(psycopg_url)
    return 0


def run_snapshot_readback(args: argparse.Namespace) -> int:
    """Prove the installed snapshot with the existing release database identity."""
    from product_ops.deployment.release_manifest import compute_data_contract_digest
    from product_ops.deployment.staging_lifecycle import (
        _staging_audit_runtime_env,
        staging_audit_worm_readback_verified,
    )
    from product_ops.deployment.staging_snapshot import (
        STAGING_SNAPSHOT_FORECAST_TABLES,
        STAGING_SNAPSHOT_STORE_SCOPE_TABLES,
        STAGING_SNAPSHOT_TENANT_TABLES,
        valid_staging_snapshot_counts,
        verify_staging_forecast_scope,
        verify_staging_seeded_policies,
        verify_staging_snapshot_audit,
        verify_staging_snapshot_schema,
        verify_staging_snapshot_tenant,
    )
    from shared.audit.worm import build_audit_worm_sink_from_env
    from shared.infrastructure.persistence.postgresql import PostgresEngine
    from shared.runtime_config import get_release_identity

    stage = "configuration"
    try:
        counts = {}
        for entry in args.rows:
            table, count = entry.split("=", 1)
            if table in counts:
                raise ValueError("Duplicate snapshot table")
            counts[table] = int(count)
        require_forecast = os.environ.get("ODP_RELEASE_PROFILE") == "full"
        if (
            os.environ.get("ODP_DEPLOY_ENV") != "staging"
            or os.environ.get("ODP_STAGING_RELEASE_ID") != args.release_id
            or os.environ.get("ODP_TENANT_ID") != args.tenant
            or get_release_identity() != args.candidate_sha
            or not valid_staging_snapshot_counts(counts, require_forecast=require_forecast)
            or compute_data_contract_digest() != args.data_contract_digest
        ):
            raise ValueError("Snapshot readback does not match the admitted release identity or contract")
        if require_forecast:
            stage = "audit_configuration"
            expected_env = _staging_audit_runtime_env(args.release_id, args.project_id)
            live_env = {name: os.environ.get(name) for name in expected_env}
            if not staging_audit_worm_readback_verified(
                live_env, release_id=args.release_id, staging_runtime_sa=args.runtime_service_account,
            ) or live_env != expected_env:
                raise ValueError("Full Staging readback requires its release-scoped audit WORM sink and identities")
            audit_sink = build_audit_worm_sink_from_env()
        _, database_url = _database_urls(os.environ.get("ODAY_DATABASE_URL", ""))
        engine = PostgresEngine(database_url, bootstrap=False, validate_schema=False)
        try:
            with engine.transaction():
                engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                stage = "session_target"
                identity = engine.query_one("SELECT current_database() AS db, current_user AS username")
                if identity != {"db": args.database, "username": args.database_user}:
                    raise RuntimeError("Snapshot readback is connected to a different database or role")
                stage = "schema"
                expected_head = verify_staging_snapshot_schema(engine)
                stage = "data"
                verify_staging_snapshot_tenant(engine, tenant_id=args.tenant)
                # Counts come from the same finite table set checked before import.
                for table, count in sorted(counts.items()):
                    if table in STAGING_SNAPSHOT_TENANT_TABLES:
                        actual = engine.query_one(f"SELECT COUNT(*) AS rows FROM {table} WHERE tenant_id = ?", (args.tenant,))
                    elif table in STAGING_SNAPSHOT_STORE_SCOPE_TABLES:
                        actual = engine.query_one(
                            f"SELECT COUNT(*) AS rows FROM {table} AS item "
                            "JOIN core.stores AS store USING (store_id) WHERE store.tenant_id = ?", (args.tenant,),
                        )
                    else:
                        actual = engine.query_one(f"SELECT COUNT(*) AS rows FROM {table}")
                    if actual is None or actual["rows"] < count:
                        raise RuntimeError("Snapshot row count is below the admitted source count")
                    if table in STAGING_SNAPSHOT_FORECAST_TABLES and actual["rows"] != count:
                        raise RuntimeError("Staging Forecast row count differs from the admitted source count")
                if require_forecast:
                    verify_staging_forecast_scope(engine, tenant_id=args.tenant)
                    if "workflow.decision_policies" not in counts:
                        engine.execute("SET LOCAL TIME ZONE 'UTC'")
                        verify_staging_seeded_policies(engine, tenant_id=args.tenant)
                    stage = "audit_snapshot"
                    verify_staging_snapshot_audit(engine, runtime_sink_id=audit_sink.sink_id)
        finally:
            engine.close()
    except Exception as exc:
        _emit_receipt("snapshot-readback", "failed", stage=stage, error_class=type(exc).__name__)
        return EXIT_FAILED

    _emit_receipt(
        "snapshot-readback", "succeeded", release_id=args.release_id, alembic_revision=expected_head,
        data_contract_digest=args.data_contract_digest, tables_verified=len(counts),
    )
    return 0


def run_scheduler() -> int:
    bundle = bootstrap_runtime()
    tracking_queue = TrackingJobQueue(bundle.job_queue)
    scheduler = build_scheduler(replace(bundle, job_queue=tracking_queue))
    before = tracking_queue.count_active_jobs()
    native_failure = False
    try:
        scheduler.run_once()
    except SchedulerNativeIntakeHandoffError:
        native_failure = True
    except SchedulerTenantConfigurationError as exc:
        _emit_receipt(
            "scheduler",
            "failed",
            reason="missing_tenant_configuration",
            error_class=type(exc).__name__,
            error=str(exc),
            active_jobs_before=before,
            active_jobs_after=before,
        )
        return EXIT_FAILED
    after = tracking_queue.count_active_jobs()
    native = scheduler.last_native_handoff

    if native_failure:
        _emit_receipt("scheduler", "failed", reason=SchedulerNativeIntakeHandoffError.code,
            error_class="SchedulerNativeIntakeHandoffError", native_intake=native,
            active_jobs_before=before, active_jobs_after=after, jobs_enqueued=len(tracking_queue.enqueued))
        return EXIT_FAILED

    if tracking_queue.enqueue_errors:
        exc = tracking_queue.enqueue_errors[-1]
        _emit_receipt(
            "scheduler",
            "failed",
            reason="enqueue_exception",
            error_class=type(exc).__name__,
            active_jobs_before=before,
            active_jobs_after=after,
            native_intake=native,
        )
        return EXIT_FAILED

    if not tracking_queue.enqueued:
        if native.get("configured") or not scheduler.recurring_job_types():
            _emit_receipt(
                "scheduler",
                "succeeded",
                reason="native_intake_handoff" if native.get("configured") else "external_fetch_decommissioned",
                active_jobs_before=before,
                active_jobs_after=after,
                jobs_enqueued=0,
                native_intake=native,
            )
            return 0
        _emit_receipt(
            "scheduler",
            "failed",
            reason="no_enqueue_receipt",
            active_jobs_before=before,
            active_jobs_after=after,
        )
        return EXIT_FAILED

    record, created = tracking_queue.enqueued[-1]
    persisted = tracking_queue.get(record.job_id)
    if persisted is None or persisted.status not in {
        JobStatus.QUEUED,
        JobStatus.RUNNING,
        JobStatus.SUCCEEDED,
    }:
        _emit_receipt(
            "scheduler",
            "failed",
            reason="enqueue_receipt_not_persisted",
            job_id=record.job_id,
            persisted_status=persisted.status.value if persisted else None,
            active_jobs_before=before,
            active_jobs_after=after,
        )
        return EXIT_FAILED

    _emit_receipt(
        "scheduler",
        "succeeded",
        job_id=persisted.job_id,
        job_type=persisted.job_type,
        job_status=persisted.status.value,
        idempotency_key=persisted.idempotency_key,
        created=created,
        active_jobs_before=before,
        active_jobs_after=after,
        jobs_enqueued=len(tracking_queue.enqueued),
        native_intake=native,
    )
    return 0


def _worker_result(record: JobRecord) -> tuple[int, str]:
    if record.status == JobStatus.SUCCEEDED:
        return 0, "succeeded"
    if record.status == JobStatus.QUEUED:
        return EXIT_RETRY_QUEUED, "retry_queued"
    if record.status == JobStatus.FAILED:
        return EXIT_FAILED, "failed"
    if record.status == JobStatus.CANCELLED:
        return EXIT_FAILED, "cancelled"
    return EXIT_CONTRACT_INVALID, "invalid_terminal_state"


def run_worker(*, max_jobs: int, require_job: bool, audit_only: bool = False,
               run_for_seconds: int = 0) -> int:
    bundle = bootstrap_runtime()
    tracking_queue = TrackingJobQueue(bundle.job_queue)
    if audit_only:
        worker = build_worker(replace(bundle, job_queue=tracking_queue), audit_only=True)
    else:
        worker = build_worker(replace(bundle, job_queue=tracking_queue))
    processed: list[dict[str, Any]] = []
    deadline = time.monotonic() + run_for_seconds if run_for_seconds else None
    receipt_kind = "audit_publisher" if audit_only else "worker"

    while len(processed) < max_jobs:
        if deadline is not None and time.monotonic() >= deadline:
            break
        claimed_before = len(tracking_queue.claimed)
        worker.run_once()
        if tracking_queue.claim_errors:
            exc = tracking_queue.claim_errors[-1]
            _emit_receipt(
                receipt_kind,
                "failed",
                reason="claim_exception",
                error_class=type(exc).__name__,
                processed=processed,
            )
            return EXIT_FAILED
        if audit_only:
            try:
                worker.export_metrics()
            except Exception as exc:
                _emit_receipt(
                    receipt_kind, "failed", reason="metrics_export_exception",
                    error_class=type(exc).__name__, processed=processed,
                    claimed_job_ids=[job.job_id for job in tracking_queue.claimed],
                )
                return EXIT_FAILED
        if len(tracking_queue.claimed) == claimed_before:
            if deadline is not None:
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                continue
            if not processed and require_job:
                _emit_receipt(
                    receipt_kind,
                    "failed",
                    reason="required_job_not_claimed",
                    queue_active=tracking_queue.count_active_jobs(),
                )
                return EXIT_FAILED
            _emit_receipt(
                receipt_kind,
                "drained",
                processed=processed,
                processed_count=len(processed),
                queue_active=tracking_queue.count_active_jobs(),
            )
            return 0

        claimed = tracking_queue.claimed[-1]
        persisted = tracking_queue.get(claimed.job_id)
        if persisted is None:
            _emit_receipt(
                receipt_kind,
                "failed",
                reason="claimed_job_receipt_missing",
                job_id=claimed.job_id,
            )
            return EXIT_CONTRACT_INVALID

        exit_code, outcome = _worker_result(persisted)
        item = {
            "job_id": persisted.job_id,
            "job_type": persisted.job_type,
            "job_status": persisted.status.value,
            "attempts": persisted.attempts,
            "retry_count": persisted.payload.get("_retry_count", 0),
            "outcome": outcome,
            "has_error": bool(persisted.error_message),
        }
        processed.append(item)
        if exit_code != 0:
            _emit_receipt(
                receipt_kind,
                outcome,
                processed=processed,
                processed_count=len(processed),
                queue_active=tracking_queue.count_active_jobs(),
            )
            return exit_code

    _emit_receipt(
        receipt_kind,
        "observation_window_complete" if deadline is not None and len(processed) < max_jobs else "bounded_complete",
        processed=processed,
        processed_count=len(processed),
        queue_active=tracking_queue.count_active_jobs(),
        audit_only=audit_only,
        run_for_seconds=run_for_seconds,
    )
    return 0


def run_public_egress_probe(*, timeout: float = 5.0) -> int:
    """Prove that the controlled VPC path denies a fixed public canary.

    ``ALL_TRAFFIC`` is intentional here: Cloud Run sends every packet through
    the staging VPC, where the foundation's lack of Cloud NAT/default-deny
    firewall prevents public egress.  A response (including an HTTP error)
    means the canary was reachable and therefore fails the rehearsal.
    """

    request = urllib.request.Request(
        PUBLIC_EGRESS_PROBE_URL,
        headers={"Accept": "text/plain"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout):  # noqa: S310 - fixed deny canary
            _emit_public_egress_receipt(
                status="failed",
                reason="public_canary_reachable",
            )
            return EXIT_FAILED
    except urllib.error.HTTPError as exc:
        # HTTPError is a successful network connection, not a denied probe.
        _emit_public_egress_receipt(
            status="failed",
            reason="public_canary_reachable",
            http_status=exc.code,
        )
        return EXIT_FAILED
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        if _is_explicit_public_egress_denial(exc):
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            _emit_public_egress_receipt(
                status="succeeded",
                reason="public_canary_denied",
                error_class=type(exc).__name__,
                denial_errno=getattr(cause, "errno", None),
            )
            return 0
        _emit_public_egress_receipt(
            status="failed",
            reason="public_probe_error_unclassified",
            error_class=type(exc).__name__,
        )
        return EXIT_FAILED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("migrate")
    snapshot = subparsers.add_parser("snapshot-readback")
    snapshot.add_argument("--release-id", required=True)
    snapshot.add_argument("--project-id", required=True)
    snapshot.add_argument("--runtime-service-account", required=True)
    snapshot.add_argument("--candidate-sha", required=True)
    snapshot.add_argument("--data-contract-digest", required=True)
    snapshot.add_argument("--database", required=True)
    snapshot.add_argument("--database-user", required=True)
    snapshot.add_argument("--tenant", required=True)
    snapshot.add_argument("--rows", action="append", required=True)
    subparsers.add_parser("scheduler")
    worker = subparsers.add_parser("worker")
    worker.add_argument("--max-jobs", type=int, default=100)
    worker.add_argument("--require-job", action="store_true")
    publisher = subparsers.add_parser("audit-publisher")
    publisher.add_argument("--max-jobs", type=int, default=100)
    publisher.add_argument("--run-for-seconds", type=int, default=60)
    subparsers.add_parser("public-egress-probe")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO)
    if args.command == "migrate":
        return run_migration()
    if args.command == "snapshot-readback":
        return run_snapshot_readback(args)
    if args.command == "scheduler":
        return run_scheduler()
    if args.command == "public-egress-probe":
        return run_public_egress_probe()
    if args.command == "audit-publisher":
        if args.max_jobs < 1 or not 1 <= args.run_for_seconds <= 3600:
            parser.error("audit-publisher requires --max-jobs >= 1 and --run-for-seconds in 1..3600")
        return run_worker(max_jobs=args.max_jobs, require_job=False, audit_only=True,
                          run_for_seconds=args.run_for_seconds)
    if args.max_jobs < 1:
        parser.error("--max-jobs must be at least 1")
    return run_worker(max_jobs=args.max_jobs, require_job=args.require_job)


if __name__ == "__main__":
    sys.exit(main())
