from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from shared.infrastructure.persistence.factory import PersistenceBundle, build_persistence
from shared.jobs.queue import JobRequest
from shared.observability import (
    ProductionMetricsExporter,
    SpanKind,
    Telemetry,
    TraceContext,
    new_correlation_id,
)

logger = logging.getLogger("oday-scheduler")

#: Primary env var naming the tenant every scheduled ingest job runs as, with
#: the process-wide ``ODP_TENANT_ID`` (already used by the backfill CLI) as the
#: fallback for single-tenant deployments.
SCHEDULED_TENANT_ENV_VAR = "ODP_SCHEDULED_INGESTION_TENANT_ID"
FALLBACK_TENANT_ENV_VAR = "ODP_TENANT_ID"
MISSING_TENANT_REASON_CODE = "scheduled_ingestion_tenant_missing"

#: Refreshes the production Store Ops document from canonical stores and KPIs
#: (ODP-STOREOPS-STATE-MATERIALIZER-001). Only scheduled where the Store Ops
#: repository is live: SQLite and in-memory bundles keep their seeded state.
STORE_OPS_MATERIALIZE_JOB_TYPE = "store-ops-materialize"


class SchedulerTenantConfigurationError(RuntimeError):
    """Fail-closed: the scheduler has no configured tenant to enqueue work for.

    A scheduled ingest carries no authenticated principal, so the tenant can
    only come from deployment config. Enqueueing without one would hand the
    worker a job it must either reject or — worse — run against the unscoped
    default store, so the tick refuses to enqueue at all.
    """

    code = MISSING_TENANT_REASON_CODE


class SchedulerNativeIntakeHandoffError(RuntimeError):
    """A native phase failed; earlier durable admissions remain valid."""

    code = "native_intake_handoff_incomplete"


def scheduler_health() -> dict[str, str]:
    return {"status": "ok", "service": "oday-scheduler"}


def resolve_scheduled_tenant_id(env: Mapping[str, str] | None = None) -> str:
    """Read the configured scheduled-ingestion tenant; ``""`` when unset."""
    source = os.environ if env is None else env
    for name in (SCHEDULED_TENANT_ENV_VAR, FALLBACK_TENANT_ENV_VAR):
        value = str(source.get(name, "") or "").strip()
        if value:
            return value
    return ""


class ODayScheduler:
    def __init__(
        self,
        persistence: PersistenceBundle | None = None,
        telemetry: Telemetry | None = None,
        tenant_id: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.persistence = persistence or build_persistence()
        self.job_queue = self.persistence.job_queue
        self.telemetry = telemetry or Telemetry("oday-scheduler")
        self.env = os.environ if env is None else env
        self.last_native_handoff: dict[str, Any] = {}
        self.tenant_id = (
            str(tenant_id).strip()
            if tenant_id is not None
            else resolve_scheduled_tenant_id(self.env)
        )

    def _require_tenant_id(self) -> str:
        if self.tenant_id:
            return self.tenant_id
        raise SchedulerTenantConfigurationError(
            "Scheduled ingestion has no configured tenant scope: set "
            f"{SCHEDULED_TENANT_ENV_VAR} (or {FALLBACK_TENANT_ENV_VAR}) on the "
            "oday-scheduler deployment, or construct ODayScheduler(tenant_id=...). "
            "No scheduled job was enqueued "
            f"(code={MISSING_TENANT_REASON_CODE})"
        )

    def _store_ops_live(self) -> bool:
        repository = getattr(self.persistence, "store_ops_repository", None)
        return bool(getattr(repository, "is_live", False))

    def recurring_job_types(self) -> tuple[str, ...]:
        """Job types a tick enqueues.

        ``store-ops-materialize`` runs wherever the Store Ops repository is live
        (PostgreSQL). External sources are never scheduled here: that belongs to
        oday-data-platform.
        """
        return (STORE_OPS_MATERIALIZE_JOB_TYPE,) if self._store_ops_live() else ()

    def _enqueue_store_ops_materialize(self, tenant_id: str, correlation_id: str) -> None:
        try:
            self.job_queue.enqueue(
                JobRequest(
                    job_type=STORE_OPS_MATERIALIZE_JOB_TYPE,
                    payload={"tenant_id": tenant_id},
                    idempotency_key=(
                        f"store-ops-materialize:{tenant_id}:"
                        f"{datetime.now(UTC).strftime('%Y%m%d%H%M')}"
                    ),
                ),
                correlation_id=correlation_id,
            )
            self.telemetry.logger.info(
                "Scheduler enqueued store-ops-materialize job",
                correlation_id=correlation_id,
                actor="scheduler",
                resource="job/store-ops-materialize",
                action="enqueue",
                result="ok",
            )
        except Exception as exc:
            self.telemetry.logger.error(
                f"Failed to enqueue scheduled job: {exc}",
                correlation_id=correlation_id,
                actor="scheduler",
                resource="scheduler/tick",
                error_code=type(exc).__name__,
            )

    def _store_ops_materialize_tenants(self, tenant_id: str, correlation_id: str) -> list[str]:
        """Configured tenant first, then every other active canonical tenant.

        The configured tenant is the deployment's scheduled scope (on dev, the
        deploy smoke tenant), but operators read Store Ops for the tenants in
        ``core.tenants``. Listing is best effort: a failure is logged and the
        configured tenant is still materialized.
        """
        tenants = [tenant_id]
        try:
            listed = self.persistence.tenant_repository.list_tenants()
        except Exception as exc:
            self.telemetry.logger.error(
                f"Failed to list tenants for store-ops-materialize: {exc}",
                correlation_id=correlation_id,
                actor="scheduler",
                resource="scheduler/tick",
                error_code=type(exc).__name__,
            )
            return tenants
        for tenant in listed:
            candidate = str(tenant.tenant_id or "").strip()
            if tenant.status == "active" and candidate and candidate not in tenants:
                tenants.append(candidate)
        return tenants

    def _run_native_intake(self, tenant_id: str, correlation_id: str) -> None:
        """Resume existing owners from canonical state, without a second queue.

        A matching-policy reference in the existing parser deployment opts a
        source into this tick. It selects authority, never creates or approves
        it. Owners independently verify all current positive permissions.
        """
        from modules.external_data.application.native_parser_deployments import (
            DEPLOYMENTS_ENV,
            parse_native_parser_deployments,
        )
        from modules.listing.application.native_intake_job_runtime import native_intake_uuid

        report: dict[str, Any] = {"configured": False, "partitions": [], "errors": []}
        self.last_native_handoff = report
        try:
            deployments = parse_native_parser_deployments(self.env.get(DEPLOYMENTS_ENV))
            report["configured"] = bool(deployments.matching_policy_versions)
            if not report["configured"]:
                return
            tenant_id = native_intake_uuid(tenant_id)
        except Exception as error:
            report["errors"].append({"phase": "configuration", "error_class": type(error).__name__})
            raise SchedulerNativeIntakeHandoffError(SchedulerNativeIntakeHandoffError.code) from None

        from apps.api.oday_api.security.dependencies import default_boundary
        from modules.opsboard.auth import Credentials

        def consume(phase, partition, command):
            receipts = partition[phase] = []
            try:
                for receipt in command():
                    receipts.append({key: receipt[key] for key in
                        ("job_id", "intake_id", "match_case_id", "decision_id") if key in receipt})
            except Exception as error:
                report["errors"].append({**{key: partition[key] for key in ("tenant_id", "source_id") if key in partition},
                    "phase": phase, "error_class": type(error).__name__})

        def scan(factory, partition, phase, *, progress_key=None, **selection):
            owner = factory()
            try:
                yield from owner.admit_partition(tenant_id, limit=25, **selection)
            finally:
                progress = getattr(owner, "last_partition_progress", None)
                if progress is not None:
                    partition[progress_key or phase + "_progress"] = progress
                    if progress["conflicts"]:
                        report["errors"].append({**{key: partition[key] for key in ("tenant_id", "source_id") if key in partition},
                            "phase": phase, "reason": "native_partition_conflicts"})

        # These are tenant-scoped native owners: they consume only the actual
        # submission/state/request events in their own configured realm. Each
        # admission retains its current human/source/configuration checks.
        tenant_progress: dict[str, Any] = {"tenant_id": tenant_id}
        report["tenant_phases"] = tenant_progress
        consume("identity_starts", tenant_progress,
            lambda: scan(self.persistence.canonical_intake_start, tenant_progress, "identity_starts"))
        consume("identity_checks", tenant_progress,
            lambda: scan(self.persistence.canonical_intake_identity, tenant_progress, "identity_checks"))
        consume("source_policy_rechecks", tenant_progress,
            lambda: scan(self.persistence.canonical_intake_source_policy_recheck, tenant_progress, "source_policy_rechecks"))
        consume("source_policy_checks", tenant_progress,
            lambda: scan(self.persistence.canonical_intake_source_policy, tenant_progress, "source_policy_checks"))
        consume("retrieval_admissions", tenant_progress,
            lambda: scan(self.persistence.canonical_intake_retrieval, tenant_progress, "retrieval_admissions"))
        consume("assisted_entry_admissions", tenant_progress,
            lambda: scan(self.persistence.canonical_intake_assisted_entry, tenant_progress, "assisted_entry_admissions"))

        for source, policy in deployments.matching_policy_versions:
            partition: dict[str, Any] = {"source_id": source}
            report["partitions"].append(partition)
            consume("parser_admissions", partition, lambda source=source, partition=partition: scan(
                self.persistence.canonical_intake_parser, partition, "parser_admissions", progress_key="parser_progress",
                source_id=source, release_id=deployments.release_for_source(source)))

            consume("matching_proposals", partition, lambda source=source, policy=policy: self.persistence.canonical_match_cases().match_partition(
                tenant_id, source_id=source, policy_version_id=policy, boundary=default_boundary(),
                credentials=Credentials(bearer_token=self.env.get("ODP_NATIVE_INTAKE_MATCHER_BEARER_TOKEN")), limit=25))
            consume("exact_admissions", partition, lambda source=source, policy=policy: self.persistence.canonical_intake_identity(
                identity_service_boundary=default_boundary).confirm_exact_partition(
                tenant_id, source_id=source, policy_version_id=policy,
                replay_store=self.persistence.assisted_intake_store, limit=25))

        if report["errors"]:
            raise SchedulerNativeIntakeHandoffError(SchedulerNativeIntakeHandoffError.code) from None
        self.telemetry.logger.info("Scheduler native Intake handoff completed",
            correlation_id=correlation_id, actor="scheduler", resource="scheduler/native-intake", result="ok")

    def run_once(self) -> None:
        """Orchestrate and enqueue the scheduled tasks.

        Raises :class:`SchedulerTenantConfigurationError` when no tenant is
        configured; nothing is enqueued in that case, whether or not this
        deployment has recurring work.
        """
        correlation_id = new_correlation_id()
        self.last_native_handoff = {}
        context = TraceContext(
            correlation_id=correlation_id,
            actor_id="scheduler",
        )
        with self.telemetry.tracer.start_span("scheduler-tick", SpanKind.WORKER, context=context):
            self.telemetry.logger.info(
                "Scheduler tick start",
                correlation_id=correlation_id,
                actor="scheduler",
                resource="scheduler/tick",
            )
            tenant_id = self._require_tenant_id()
            if STORE_OPS_MATERIALIZE_JOB_TYPE in self.recurring_job_types():
                for materialize_tenant_id in self._store_ops_materialize_tenants(
                    tenant_id, correlation_id
                ):
                    self._enqueue_store_ops_materialize(materialize_tenant_id, correlation_id)
            self._run_native_intake(tenant_id, correlation_id)

    def export_metrics(self) -> dict[str, Any] | None:
        """Export scheduler metrics snapshot via ProductionMetricsExporter if exact 40-char release SHA is present in environment."""
        from shared.runtime_config import get_release_identity

        sha = get_release_identity().lower()
        if sha and len(sha) == 40 and sha != "local":
            try:
                exporter = ProductionMetricsExporter(release_sha=sha, registry=self.telemetry.metrics)
                return exporter.export_metrics()
            except Exception as exc:
                self.telemetry.logger.error(
                    f"Scheduler metrics export failed: {exc}",
                    correlation_id="unknown",
                    resource="scheduler/metrics",
                    error_code=type(exc).__name__,
                )
                raise
        return None

    def loop(self, stop_event: Any = None, interval: float = 30.0) -> None:
        while stop_event is None or not stop_event.is_set():
            try:
                self.run_once()
            except (
                SchedulerTenantConfigurationError,
                SchedulerNativeIntakeHandoffError,
            ) as exc:
                # Keep reporting configuration or phase errors on every tick.
                # Native failures can follow durable admissions; canonical
                # state and last_native_handoff retain that partial progress.
                self.telemetry.logger.error(
                    f"Scheduler tick skipped: {exc}",
                    correlation_id="unknown",
                    actor="scheduler",
                    resource="scheduler/tick",
                    error_code=exc.code,
                )
            try:
                self.export_metrics()
            except Exception as exc:
                self.telemetry.logger.error(
                    f"Scheduler lifecycle export_metrics failed: {exc}",
                    correlation_id="unknown",
                    resource="scheduler/metrics",
                    error_code=type(exc).__name__,
                )
            time.sleep(interval)
