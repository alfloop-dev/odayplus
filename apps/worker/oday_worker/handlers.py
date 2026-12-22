"""Default runtime job handlers (ODP-FLOW-011).

These are the durable jobs the first-version ``worker`` deployment unit
(ODP-SD-03 §4) executes beyond a heartbeat. Each handler is a small, isolated
function registered into a :class:`~shared.jobs.registry.JobRegistry`; the
worker loop owns claim/retry/dead-letter (ODP-SD-08 §3.2), the handlers own the
domain work. Adding a domain job means adding a handler + one ``register`` call,
never editing a central switch.

Domain services are imported lazily inside each handler so importing this module
(and therefore constructing a worker) does not eagerly pull every domain
package into the process.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from shared.jobs.queue import JobRecord, JobStatus, NonRetryableJobError
from shared.jobs.registry import JobRegistry

if TYPE_CHECKING:  # pragma: no cover - typing only
    from shared.infrastructure.persistence.factory import PersistenceBundle

FORECAST_JOB_TYPE = "forecast"
EXTERNAL_FETCH_JOB_TYPE = "external-fetch"
STORE_OPS_MATERIALIZE_JOB_TYPE = "store-ops-materialize"


def handle_forecast(job: JobRecord, persistence: PersistenceBundle) -> None:
    """Run a ForecastOps scoring pass for a store and persist the result."""
    from collections.abc import Mapping, Sequence

    from models.shared_ml import MlflowProductionModelRuntime
    from modules.forecastops.application.forecasting import ForecastInput
    from modules.forecastops.domain.forecasting import (
        OperationalDimension,
        coerce_operational_events,
    )
    from modules.forecastops.runtime import forecastops_production_required
    from modules.forecastops.workers import run_forecastops_batch_forecast

    store_id = job.payload.get("store_id")
    if not store_id:
        raise ValueError("Forecast job payload missing store_id")
    tenant_id = str(job.payload.get("tenant_id") or "").strip()
    if not tenant_id:
        raise NonRetryableJobError("Forecast job payload missing authenticated tenant scope")

    event_dimensions = (
        OperationalDimension.UNIT_COST.value,
        OperationalDimension.CS_TOPIC.value,
        OperationalDimension.EQUIPMENT_DOWNTIME.value,
    )
    dimension_event_payloads: dict[str, tuple[Any, ...]] = {}
    nested_events = job.payload.get("operational_events")
    if nested_events is not None:
        if not isinstance(nested_events, Mapping):
            raise ValueError("Forecast job payload operational_events must be a mapping")
        for raw_dim, raw_events in nested_events.items():
            dim_key = str(raw_dim).strip().lower()
            if dim_key not in event_dimensions:
                raise ValueError(f"Unsupported operational dimension in job payload: {raw_dim!r}")
            if isinstance(raw_events, (str, bytes)) or not isinstance(raw_events, Sequence):
                raise ValueError(
                    f"Forecast job payload operational_events[{dim_key!r}] must be a sequence"
                )
            dimension_event_payloads[dim_key] = coerce_operational_events(
                dim_key,
                raw_events,
                default_tenant_id=tenant_id,
                default_store_id=store_id,
            )
    for dim_key in event_dimensions:
        top_key = f"{dim_key}_events"
        if top_key in job.payload and job.payload[top_key] is not None:
            raw_events = job.payload[top_key]
            if isinstance(raw_events, (str, bytes)) or not isinstance(raw_events, Sequence):
                raise ValueError(f"Forecast job payload {top_key} must be a sequence")
            dimension_event_payloads[dim_key] = coerce_operational_events(
                dim_key,
                raw_events,
                default_tenant_id=tenant_id,
                default_store_id=store_id,
            )

    repo = persistence.forecastops_repository
    series = repo.get_series(tenant_id, store_id)
    has_timeseries = series is not None and bool(series.observations)
    if not has_timeseries and not dimension_event_payloads:
        raise ValueError(
            f"Forecast job has no persisted timeseries for tenant {tenant_id}, "
            f"store {store_id}; "
            "synthetic runtime fallback is prohibited"
        )

    production_required = forecastops_production_required()
    model_runtime = MlflowProductionModelRuntime.from_environment() if production_required else None
    raw_origin = job.payload.get("prediction_origin_time")
    if isinstance(raw_origin, datetime):
        prediction_origin = raw_origin
    elif raw_origin:
        prediction_origin = datetime.fromisoformat(
            str(raw_origin).replace("Z", "+00:00")
        )
    elif has_timeseries:
        latest_business_date = max(
            observation.business_date for observation in series.observations
        )
        prediction_origin = datetime.combine(
            latest_business_date + timedelta(days=1),
            datetime.min.time(),
            tzinfo=UTC,
        )
    else:
        prediction_origin = job.created_at
    if prediction_origin.tzinfo is None:
        prediction_origin = prediction_origin.replace(tzinfo=UTC)

    batch_inputs: list[ForecastInput] = []
    if has_timeseries:
        batch_inputs.append(
            ForecastInput(
                store_id=store_id,
                observations=series.observations,
                tenant_id=tenant_id,
                prediction_origin_time=prediction_origin,
            )
        )
    for dim_key in event_dimensions:
        if dim_key in dimension_event_payloads:
            batch_inputs.append(
                ForecastInput(
                    store_id=store_id,
                    observations=(),
                    tenant_id=tenant_id,
                    target_metric=dim_key,
                    prediction_origin_time=prediction_origin,
                    operational_events=dimension_event_payloads[dim_key],
                )
            )

    run_forecastops_batch_forecast(
        inputs=tuple(batch_inputs),
        job_id=job.job_id,
        prediction_origin_time=prediction_origin,
        scored_at=job.created_at,
        repository=repo,
        policy_repository=getattr(persistence, "forecastops_policy_repository", None),
        model_runtime=model_runtime,
        runtime_mode="production" if production_required else "local",
    )


def handle_external_fetch(job: JobRecord, persistence: PersistenceBundle) -> None:
    """Run a scheduled external-source fetch and persist its ingestion run.

    The scheduler alone only writes fetch watermark state. Route the worker
    through the ingestion service so the queryable run and audit evidence are
    committed by the same execution path.

    The job type stays registered after the cutover on purpose. A queue drained
    across the cutover can still hold enqueued ``external-fetch`` jobs, and an
    unregistered type would retry until it dead-letters with an opaque "unknown
    job type". Refusing here instead dead-letters on the first attempt with the
    reason an operator needs, and -- because no fetch is attempted -- guarantees
    no provider credential is read and no watermark advances.
    """
    from datetime import timedelta

    from modules.external_data.application.ingestion_service import (
        SCHEDULED_TENANT_ENV_VAR,
        ExternalIngestionService,
    )
    from modules.external_data.application.market_data_facade import (
        FACADE_MODE_ENV,
        MarketDataValidationError,
        legacy_external_fetch_enabled,
        resolve_cutover_mode,
    )
    from modules.external_data.workers.scheduled_fetch import (
        CONFIGURATION_REASON_CODES,
        PROVIDER_MODE_DISABLED_REASON_CODE,
        PROVIDER_NOT_SELECTED_REASON_CODE,
        ExternalFetchJobSpec,
        external_provider_fetch_disabled,
    )

    provider_id = job.payload.get("provider_id", "listing.partner_feed")
    schedule_id = job.payload.get("schedule_id", "hourly-listing")
    freshness_sla_hours = job.payload.get("freshness_sla_hours", 6)

    # Provider-off is authoritative for this job. Still run the scheduler's
    # deterministic blocked path so the worker produces an auditable receipt,
    # but never let the unrelated market-data cutover switch turn this probe
    # into a retrying/dead-lettering worker failure. The question is asked
    # through ``workers.scheduled_fetch``, the consumer-facing boundary for
    # external data: reading ``connectors.provider_registry`` here would put
    # producer internals in product code and trip the EMGI consumer boundary
    # check (delivery_toolchain/governance/emgi-consumer-boundary.json).
    provider_mode_disabled = external_provider_fetch_disabled()
    if provider_mode_disabled:
        fetch_enabled = True
    else:
        # Resolved per job, from the same switch the scheduler and the API read,
        # so the three cannot disagree about whether this deployment still
        # fetches.
        try:
            fetch_enabled = legacy_external_fetch_enabled()
        except MarketDataValidationError as exc:
            # A mode this release cannot read is fixed for the deployment: no
            # retry changes it, so dead-letter now while the reason is still
            # attached.
            raise NonRetryableJobError(
                f"External fetch cannot run: {exc}. Fix {FACADE_MODE_ENV} on the "
                "worker deployment."
            ) from exc
    if not fetch_enabled:
        raise NonRetryableJobError(
            "External fetch is decommissioned on this deployment (cutover mode "
            f"{resolve_cutover_mode()}): provider '{provider_id}' (schedule "
            f"'{schedule_id}') is ingested by oday-data-platform and read "
            "through the market data facade. Remove the schedule that enqueued "
            "this job, or roll the cutover back to restore fetching."
        )
    tenant_id = str(job.payload.get("tenant_id") or "").strip()
    if not tenant_id:
        # A schedule has no principal to fall back on, so an untenanted payload
        # is a scheduler misconfiguration that no retry can fix. Dead-letter it
        # rather than persist canonical data under the unscoped default.
        raise NonRetryableJobError(
            "External fetch job payload missing tenant scope for provider "
            f"'{provider_id}' (schedule '{schedule_id}'): set "
            f"{SCHEDULED_TENANT_ENV_VAR} on the scheduler deployment so the "
            "enqueued payload carries tenant_id"
        )

    service = ExternalIngestionService(
        store=persistence.ingestion_run_store,
        ingestion_run_store_for_tenant=_tenant_ingestion_store_resolver(persistence),
        state_store=persistence.external_fetch_state_store,
        audit_log=persistence.audit_log,
    )
    spec = ExternalFetchJobSpec(
        provider_id=provider_id,
        schedule_id=schedule_id,
        freshness_sla=timedelta(hours=freshness_sla_hours),
    )
    outcome = service.run_scheduled(
        spec,
        scheduled_at=datetime.now(UTC),
        correlation_id=job.correlation_id,
        tenant_id=tenant_id,
    )
    record = outcome.record
    if record.status != "FAILED":
        return

    reason_code = _external_fetch_reason_code(record)
    if reason_code in {
        PROVIDER_NOT_SELECTED_REASON_CODE,
        PROVIDER_MODE_DISABLED_REASON_CODE,
    }:
        # ODP_PRODUCTION_PROVIDER_IDS is the operator's explicit statement of
        # which providers this deployment runs live. A schedule for a provider
        # left off that list is not applicable here, not broken: the blocked run
        # and its alert are already persisted for audit, no snapshot was written
        # and no watermark advanced. Dead-lettering the queue job on top of that
        # turns a correct operator decision into a permanent deployment blocker,
        # because the scheduler re-enqueues the same provider every tick.
        return
    if reason_code in CONFIGURATION_REASON_CODES:
        # Fail-closed and fixed for this release + environment: retrying cannot
        # change the outcome, so dead-letter now while the first attempt still
        # carries the real reason code.
        raise NonRetryableJobError(
            f"External fetch is fail-closed for {provider_id} ({reason_code}): "
            f"{record.message or 'no provider message'}"
        )
    raise RuntimeError(
        f"External fetch failed for {provider_id}: "
        f"{record.message or 'no provider message'}"
    )


def _tenant_ingestion_store_resolver(persistence: PersistenceBundle) -> Any | None:
    """Tenant-scoped ingestion-run store factory, when the backend supports one.

    Mirrors the API wiring (``apps/api/oday_api/main.py``): only a durable
    bundle can hand out a physically scoped store. On the in-memory bundle the
    single shared store is used, and isolation is carried by the run record's
    ``tenant_id`` plus the service's cross-tenant replay guard.
    """
    scoped = getattr(persistence, "ingestion_run_store_for_tenant", None)
    if scoped is None or not getattr(persistence, "is_durable", False):
        return None
    return scoped


def _external_fetch_reason_code(record: Any) -> str:
    """Read the reason code the scheduler attached to a blocked fetch run."""
    for alert in getattr(record, "alerts", ()) or ():
        code = str(alert.get("reason_code", "") or "").strip()
        if code:
            return code
    return ""


BATCH_LISTING_INTAKE_JOB_TYPE = "batch-listing-intake"
BATCH_LISTING_INTAKE_EXECUTION_MODE = "atomic"
LEGACY_PRE_CUTOVER_DRAIN_CODE = "LEGACY_PRE_CUTOVER_BATCH_DRAIN_REQUIRED"

# Batch-imported rows are operator-supplied, so they carry their own source
# identity rather than a retrieval provider's. Nothing in the corpus shares it,
# which is why a batch row can never take the identity-match branch.
BATCH_LISTING_INTAKE_SOURCE_ID = "SRC-BATCH-IMPORT"


def batch_listing_intake_id(tenant_id: str, job_id: str, item_id: str) -> str:
    """Stable intake id for one member of one batch job.

    Derived from the tenant, the job and the item -- never from an id the
    submitter puts in the payload. Two consequences the durable contract needs:

    * Two tenants submitting the same row address two different records, so one
      tenant's import cannot overwrite the other's.
    * A replay after a crash between the business write and the receipt
      checkpoint re-addresses the record the interrupted attempt wrote, so the
      row exists exactly once however many attempts it takes.
    """

    digest = sha256(
        "\x1f".join(("batch-listing-intake:v1", tenant_id, job_id, item_id)).encode("utf-8")
    ).hexdigest()
    return f"IN-BATCH-{digest[:16].upper()}"


def build_batch_listing_intake_service(tenant_id: str, persistence: PersistenceBundle) -> Any:
    """The existing assisted-intake application service, bound to this run.

    Built once per job rather than per item: it loads the intake and listing
    corpora on construction, and every item of a batch matches against the same
    corpus.
    """
    from modules.opsboard.application.network_listings import (
        InMemoryAssistedIntakeRepository,
        NetworkListingService,
    )

    tenant_id = str(tenant_id or "").strip()
    if not tenant_id:
        raise ValueError("batch intake requires a verified tenant")

    durable = bool(getattr(persistence, "is_durable", False))
    intake_provider = getattr(persistence, "operator_intake_repository_for_tenant", None)
    intake_repo = intake_provider(tenant_id) if callable(intake_provider) else None
    if intake_repo is None:
        if durable:
            raise RuntimeError("tenant-aware batch intake persistence is unavailable")
        intake_repo = getattr(persistence, "operator_intake_repository", None)
        if intake_repo is None:
            intake_repo = InMemoryAssistedIntakeRepository()

    # Prefer this tenant's own listing corpus, the same way the operator API
    # resolves it: the unscoped repository would let a batch row be told it
    # duplicates a listing belonging to somebody else. Durable deployments
    # must resolve this boundary instead of reading the unpartitioned corpus.
    listing_repository = None
    scoped = getattr(persistence, "listing_repository_for_tenant", None)
    if scoped is not None:
        listing_repository = scoped(tenant_id)
    if listing_repository is None:
        if durable:
            raise RuntimeError("tenant-aware batch listing persistence is unavailable")
        listing_repository = getattr(persistence, "listing_repository", None)

    return NetworkListingService(
        listing_repository=listing_repository,
        intake_repository=intake_repo,
        seed_fixtures=False,
        tenant_id=tenant_id,
    )


def _default_batch_listing_item_executor(
    item: dict[str, Any],
    tenant_id: str,
    persistence: PersistenceBundle,
    *,
    job_id: str,
    item_id: str,
    correlation_id: str | None = None,
    service: Any | None = None,
    actor_name: str | None = None,
    require_absent: bool = False,
) -> tuple[str | None, Any | None]:
    """Land one batch listing row through the assisted-intake business path.

    Returns ``(result_ref, None)`` on success, where ``result_ref`` is the id of
    a durable intake record that can be read back after a restart, or
    ``(None, ItemError)`` when the row itself is the problem.
    """
    from modules.opsboard.application.network_listings import (
        NetworkListingConflict,
        NetworkListingPolicyError,
    )
    from shared.jobs.receipts import ItemError

    address_raw = item.get("address_raw") or item.get("addressRaw") or item.get("address")
    if not address_raw or not str(address_raw).strip():
        return None, ItemError(
            code="MISSING_MANDATORY_ADDRESS",
            message="Street address is missing or unparseable",
            retryable=False,
            details={"column": "address_raw", "value": None},
        )

    if service is None:
        service = build_batch_listing_intake_service(tenant_id, persistence)

    intake_id = batch_listing_intake_id(tenant_id, job_id, item_id)
    if bool(getattr(persistence, "is_durable", False)):
        scoped_repo = persistence.operator_intake_repository_for_tenant(tenant_id)
        legacy_repo = getattr(persistence, "operator_intake_repository", None)
        # Historical workers used the unpartitioned collection. A crash replay
        # must not silently create a second row and discard corrections there.
        # Reconciliation is explicit; no legacy record is copied or exposed.
        if (
            scoped_repo.get_intake(intake_id) is None
            and legacy_repo is not None
            and legacy_repo.get_intake(intake_id) is not None
        ):
            return None, ItemError(
                code="INTAKE_PARTITION_RECONCILIATION_REQUIRED",
                message="Existing batch intake requires authorized partition reconciliation",
                retryable=False,
            )

    try:
        intake = service.record_batch_assisted_entry(
            intake_id=intake_id,
            tenant_id=tenant_id,
            row=item,
            source_id=BATCH_LISTING_INTAKE_SOURCE_ID,
            correlation_id=correlation_id,
            idempotency_key=item.get("idempotency_key"),
            actor_name=actor_name,
            require_absent=require_absent,
        )
    except NetworkListingConflict as exc:
        raise NonRetryableJobError(f"{LEGACY_PRE_CUTOVER_DRAIN_CODE}: {exc}") from exc
    except NetworkListingPolicyError as exc:
        return None, ItemError(
            code="INTAKE_SCOPE_REJECTED",
            message=str(exc),
            retryable=False,
        )
    return str(intake["id"]), None


def _extract_batch_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = payload.get("items") if payload.get("items") is not None else payload.get("rows")
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        raise NonRetryableJobError("Batch listing intake payload items must be a list")
    return raw_items


def _has_legacy_batch_checkpoint(payload: dict[str, Any]) -> bool:
    existing_receipt = payload.get("receipt")
    if not isinstance(existing_receipt, dict):
        return False
    if existing_receipt.get("execution_mode") == BATCH_LISTING_INTAKE_EXECUTION_MODE:
        return False
    for rec in existing_receipt.get("items") or ():
        if not isinstance(rec, dict):
            continue
        status_val = str(rec.get("item_status") or "").upper()
        if (
            int(rec.get("attempt") or 0) >= 1
            or rec.get("result_ref") is not None
            or (status_val and status_val != "PENDING")
        ):
            return True
    return False


def _find_landed_batch_intakes(
    persistence: PersistenceBundle,
    *,
    tenant_id: str,
    job_id: str,
    items: list[dict[str, Any]],
) -> list[str]:
    if not tenant_id or not items:
        return []
    scoped_provider = getattr(persistence, "operator_intake_repository_for_tenant", None)
    scoped_repo = scoped_provider(tenant_id) if callable(scoped_provider) else None
    legacy_repo = getattr(persistence, "operator_intake_repository", None)
    landed: list[str] = []
    seen: set[str] = set()
    for idx, raw_item in enumerate(items):
        if not isinstance(raw_item, dict):
            continue
        item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
        if not item_id:
            continue
        intake_id = batch_listing_intake_id(tenant_id, job_id, item_id)
        if intake_id in seen:
            continue
        found = False
        if scoped_repo is not None and scoped_repo.get_intake(intake_id) is not None:
            found = True
        elif legacy_repo is not None and legacy_repo.get_intake(intake_id) is not None:
            found = True
        if found:
            seen.add(intake_id)
            landed.append(intake_id)
    return landed


class _AtomicBatchFailureMixin:
    """Carry truthful rolled-back receipt details out of an aborted SQL transaction."""

    def __init__(
        self,
        message: str,
        *,
        job: JobRecord,
        tenant_id: str,
        items: list[dict[str, Any]],
        failed_item_id: str,
        failed_error: Any,
        executed_item_ids: frozenset[str],
        attempt_num: int,
        started_at: str,
        created_at: str,
        occurred_at: str,
        batch_retryable: bool,
    ) -> None:
        super().__init__(message)
        self._job = job
        self._tenant_id = tenant_id
        self._items = items
        self._failed_item_id = failed_item_id
        self._failed_error = failed_error
        self._executed_item_ids = executed_item_ids
        self._attempt_num = attempt_num
        self._started_at = started_at
        self._created_at = created_at
        self._occurred_at = occurred_at
        self._batch_retryable = batch_retryable

    def build_failure_payload(
        self,
        base_payload: dict[str, Any],
        *,
        target_status: JobStatus,
        delivery_state: Any,
    ) -> dict[str, Any]:
        from shared.jobs.receipts import (
            DurableJobReceipt,
            ItemError,
            ItemReceipt,
            ItemStatus,
            derive_batch_status_and_summary,
        )

        receipt_items: list[ItemReceipt] = []
        is_terminal_failed = target_status == JobStatus.FAILED
        for idx, raw_item in enumerate(self._items):
            item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
            idempotency_key = raw_item.get("idempotency_key")
            was_attempted = item_id in self._executed_item_ids or item_id == self._failed_item_id
            if item_id == self._failed_item_id:
                receipt_items.append(
                    ItemReceipt(
                        item_id=item_id,
                        item_status=ItemStatus.FAILED.value,
                        attempt=self._attempt_num,
                        result_ref=None,
                        error=self._failed_error,
                        idempotency_key=idempotency_key,
                        last_attempt_at=self._occurred_at,
                    )
                )
            elif is_terminal_failed:
                receipt_items.append(
                    ItemReceipt(
                        item_id=item_id,
                        item_status=ItemStatus.FAILED.value,
                        attempt=self._attempt_num if was_attempted else 0,
                        result_ref=None,
                        error=ItemError(
                            code="BATCH_ROLLED_BACK",
                            message=(
                                f"Batch transaction rolled back after item '{self._failed_item_id}' "
                                "failed; item was not persisted"
                            ),
                            retryable=self._batch_retryable,
                        ),
                        idempotency_key=idempotency_key,
                        last_attempt_at=self._occurred_at if was_attempted else None,
                    )
                )
            else:
                receipt_items.append(
                    ItemReceipt(
                        item_id=item_id,
                        item_status=ItemStatus.PENDING.value,
                        attempt=self._attempt_num if was_attempted else 0,
                        result_ref=None,
                        error=None,
                        idempotency_key=idempotency_key,
                        last_attempt_at=self._occurred_at if was_attempted else None,
                    )
                )

        _, summary = derive_batch_status_and_summary(receipt_items)
        delivery_value = delivery_state.value if hasattr(delivery_state, "value") else delivery_state
        receipt = DurableJobReceipt(
            job_id=self._job.job_id,
            job_type=self._job.job_type,
            tenant_id=self._tenant_id,
            status=target_status.value.upper(),
            delivery_state=delivery_value,
            summary=summary,
            items=tuple(receipt_items),
            created_at=self._created_at,
            started_at=self._started_at,
            completed_at=self._occurred_at if is_terminal_failed else None,
            correlation_id=self._job.correlation_id,
            idempotency_key=self._job.idempotency_key,
            execution_mode=BATCH_LISTING_INTAKE_EXECUTION_MODE,
        )
        updated_payload = dict(base_payload)
        updated_payload["execution_mode"] = BATCH_LISTING_INTAKE_EXECUTION_MODE
        updated_payload["started_at"] = self._started_at
        updated_payload["receipt"] = receipt.to_dict()
        updated_payload["summary"] = summary.to_dict()
        return updated_payload


class _AtomicBatchRetryableError(_AtomicBatchFailureMixin, RuntimeError):
    """Retryable atomic batch failure; outer SQL transaction rolled back."""


class _AtomicBatchNonRetryableError(_AtomicBatchFailureMixin, NonRetryableJobError):
    """Permanent atomic batch failure; outer SQL transaction rolled back."""


def _attach_worm_failure_payload(
    exc: BaseException,
    *,
    job: JobRecord,
    tenant_id: str,
    items: list[dict[str, Any]],
    attempt_num: int,
    started_at: str,
    created_at: str,
    unresolved: bool,
) -> BaseException:
    """Attach a truthful rolled-back failure receipt builder for dead-letter WORM failures."""
    from shared.jobs.receipts import (
        DurableJobReceipt,
        ItemError,
        ItemReceipt,
        ItemStatus,
        derive_batch_status_and_summary,
    )

    occurred_at = datetime.now(UTC).isoformat()
    error_code = "AUDIT_WORM_UNRESOLVED" if unresolved else "AUDIT_WORM_WRITE_FAILED"
    error_message = str(exc) or (
        "Completion audit WORM write outcome is unresolved; batch commit withheld"
        if unresolved
        else "Completion audit WORM write failed; batch commit rolled back"
    )

    def build_failure_payload(
        base_payload: dict[str, Any],
        *,
        target_status: JobStatus,
        delivery_state: Any,
    ) -> dict[str, Any]:
        if target_status != JobStatus.FAILED:
            return base_payload
        receipt_items: list[ItemReceipt] = []
        for idx, raw_item in enumerate(items):
            item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
            receipt_items.append(
                ItemReceipt(
                    item_id=item_id,
                    item_status=ItemStatus.FAILED.value,
                    attempt=attempt_num,
                    result_ref=None,
                    error=ItemError(
                        code=error_code,
                        message=error_message,
                        retryable=True,
                    ),
                    idempotency_key=raw_item.get("idempotency_key"),
                    last_attempt_at=occurred_at,
                )
            )
        _, summary = derive_batch_status_and_summary(receipt_items)
        delivery_value = (
            delivery_state.value if hasattr(delivery_state, "value") else delivery_state
        )
        receipt = DurableJobReceipt(
            job_id=job.job_id,
            job_type=job.job_type,
            tenant_id=tenant_id,
            status=target_status.value.upper(),
            delivery_state=delivery_value,
            summary=summary,
            items=tuple(receipt_items),
            created_at=created_at,
            started_at=started_at,
            completed_at=occurred_at,
            correlation_id=job.correlation_id,
            idempotency_key=job.idempotency_key,
            execution_mode=BATCH_LISTING_INTAKE_EXECUTION_MODE,
        )
        updated_payload = dict(base_payload)
        updated_payload["execution_mode"] = BATCH_LISTING_INTAKE_EXECUTION_MODE
        updated_payload["started_at"] = started_at
        updated_payload["receipt"] = receipt.to_dict()
        updated_payload["summary"] = summary.to_dict()
        return updated_payload

    exc.build_failure_payload = build_failure_payload  # type: ignore[attr-defined]
    return exc


def _record_audit_in_transaction(
    persistence: PersistenceBundle,
    *,
    tenant_id: str,
    event: Any,
) -> None:
    from contextlib import nullcontext

    from shared.infrastructure.persistence.audit_log import DurableAuditLog

    audit_log = getattr(persistence, "audit_log", None)
    if audit_log is None:
        return
    engine = getattr(persistence, "engine", None)
    sink = getattr(audit_log, "_worm_sink", None)
    if (
        engine is not None
        and isinstance(audit_log, DurableAuditLog)
        and sink is not None
    ):
        from shared.audit.durable_delivery import DurableAuditDelivery

        delivery_scope = audit_log.transactional_worm_sink(
            DurableAuditDelivery(engine, tenant_id, persistence.job_queue, sink)
        )
    else:
        delivery_scope = nullcontext()
    with delivery_scope:
        audit_log.record(event)


def _record_pre_cutover_drain_audit(
    persistence: PersistenceBundle,
    *,
    job: JobRecord,
    tenant_id: str,
    has_legacy_checkpoint: bool,
    landed_intake_ids: list[str],
) -> None:
    from shared.audit import AuditEvent

    audit_log = getattr(persistence, "audit_log", None)
    if audit_log is None:
        return
    event = AuditEvent(
        event_type="batch.legacy_cutover.drain_required",
        actor="worker",
        action="drain_guard",
        resource="job/batch-listing-intake",
        outcome="drain_required",
        correlation_id=job.correlation_id,
        job_id=job.job_id,
        metadata={
            "tenant_id": tenant_id,
            "job_id": job.job_id,
            "has_legacy_checkpoint": has_legacy_checkpoint,
            "landed_intake_ids": list(landed_intake_ids),
            "disposition": LEGACY_PRE_CUTOVER_DRAIN_CODE,
        },
    )
    engine = getattr(persistence, "engine", None)
    if engine is not None:
        with engine.transaction():
            if getattr(engine, "dialect", None) != "postgresql" and not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            _record_audit_in_transaction(persistence, tenant_id=tenant_id, event=event)
    else:
        audit_log.record(event)


def handle_batch_listing_intake(job: JobRecord, persistence: PersistenceBundle) -> None:
    """Process a batch listing intake job atomically (all-or-nothing) in one SQL unit.

    All business rows, existing audit events, and the terminal ``SUCCEEDED``
    job status + receipt commit together inside ``engine.transaction()``. Any
    item error, timeout, cancellation, lease expiration, fence move, or version
    loss aborts the outer transaction so every new business write of this
    attempt rolls back. Pre-cutover jobs that already carry legacy per-item
    checkpoints or landed intakes are fenced for explicit operator drain and
    reconciliation without mutating historical data.
    """
    from contextlib import contextmanager

    from apps.worker.oday_worker.main import active_job_lease_state
    from shared.audit import AuditEvent
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.job_queue import JobFenceRejectedError
    from shared.jobs.receipts import (
        DurableJobReceipt,
        ItemError,
        ItemReceipt,
        ItemStatus,
        derive_batch_status_and_summary,
    )

    payload = dict(job.payload)
    tenant_id = str(payload.get("tenant_id") or "").strip()
    if not tenant_id:
        raise NonRetryableJobError("Batch listing intake job payload missing authenticated tenant scope")

    items = _extract_batch_items(payload)
    seen_ids: set[str] = set()
    for idx, raw_item in enumerate(items):
        if not isinstance(raw_item, dict):
            raise NonRetryableJobError(f"Batch listing intake item at index {idx} must be an object")
        item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
        if not item_id or item_id in seen_ids:
            raise NonRetryableJobError(
                f"Batch listing intake contains duplicate item_id '{item_id}'"
            )
        seen_ids.add(item_id)

    has_legacy_checkpoint = _has_legacy_batch_checkpoint(payload)
    landed_ids = _find_landed_batch_intakes(
        persistence, tenant_id=tenant_id, job_id=job.job_id, items=items
    )
    if has_legacy_checkpoint or landed_ids:
        _record_pre_cutover_drain_audit(
            persistence,
            job=job,
            tenant_id=tenant_id,
            has_legacy_checkpoint=has_legacy_checkpoint,
            landed_intake_ids=landed_ids,
        )
        raise NonRetryableJobError(
            f"{LEGACY_PRE_CUTOVER_DRAIN_CODE}: job {job.job_id} has prior legacy checkpoints or "
            f"landed intakes ({len(landed_ids)}); explicit drain and reconciliation required"
        )

    engine = getattr(persistence, "engine", None)
    if engine is not None:
        if getattr(persistence.job_queue, "_engine", None) is not engine:
            raise RuntimeError("Batch listing intake queue must share the transaction SQL engine")
        audit_log = getattr(persistence, "audit_log", None)
        if isinstance(audit_log, DurableAuditLog) and audit_log._engine is not engine:
            raise RuntimeError("Batch listing intake audit log must share the transaction SQL engine")

    started_at = payload.get("started_at") or datetime.now(UTC).isoformat()
    created_at_str = (
        job.created_at.isoformat()
        if hasattr(job.created_at, "isoformat")
        else str(job.created_at)
    )
    existing_receipt = payload.get("receipt")
    prior_attempt = 0
    if isinstance(existing_receipt, dict):
        for rec in existing_receipt.get("items") or ():
            if isinstance(rec, dict):
                prior_attempt = max(prior_attempt, int(rec.get("attempt") or 0))
    attempt_num = max(prior_attempt + 1, int(job.attempts or 0), 1)
    actor_name = payload.get("actor_name") or payload.get("submitter") or "批次匯入"

    def _current_utc() -> datetime:
        if engine is not None and getattr(engine, "dialect", None) == "postgresql":
            row = engine.query_one("SELECT statement_timestamp() AS now_ts")
            if row and row.get("now_ts"):
                raw = row["now_ts"]
                if isinstance(raw, datetime):
                    return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        return datetime.now(UTC)

    def _expected_lease_version() -> int:
        hb_version, hb_failure, _ = active_job_lease_state(job.job_id, job.fence_token)
        if hb_failure is not None:
            raise JobFenceRejectedError(
                f"Job {job.job_id} lease heartbeat lost ownership: {hb_failure}"
            )
        return hb_version if hb_version is not None else job.version

    def _verify_live_lease() -> int:
        expected_version = _expected_lease_version()
        latest = persistence.job_queue.get(job.job_id)
        if latest is None:
            raise JobFenceRejectedError(f"Job {job.job_id} not found in queue")
        if latest.status != JobStatus.RUNNING:
            raise JobFenceRejectedError(
                f"Job {job.job_id} is no longer RUNNING (now {latest.status.value})"
            )
        if latest.job_type != job.job_type or latest.payload.get("tenant_id") != tenant_id:
            raise JobFenceRejectedError(f"Job {job.job_id} identity or tenant scope changed")
        if latest.fence_token != job.fence_token:
            raise JobFenceRejectedError(
                f"Job fence token moved: expected {job.fence_token}, got {latest.fence_token}"
            )
        if latest.version != expected_version:
            raise JobFenceRejectedError(
                f"Job version lost: expected {expected_version}, got {latest.version}"
            )
        now_dt = _current_utc()
        if latest.lease_expires_at is not None and latest.lease_expires_at <= now_dt:
            raise JobFenceRejectedError(f"Job {job.job_id} lease expired")
        if latest.leased_until is not None and latest.leased_until <= now_dt:
            raise JobFenceRejectedError(f"Job {job.job_id} lease expired")
        return expected_version

    service = build_batch_listing_intake_service(tenant_id, persistence)
    if engine is not None:
        service.transaction_scope(engine, tenant_id)
    else:
        get_pending_commit = getattr(persistence.job_queue, "get_pending_commit", None)
        pending_commit = (
            get_pending_commit(job.job_id) if callable(get_pending_commit) else None
        )
        if pending_commit is not None:
            from copy import deepcopy

            from shared.audit.events import AuditWormWriteUnresolvedError
            from shared.audit.worm import AuditWormSinkError

            if pending_commit.get("tenant_id") != tenant_id:
                raise NonRetryableJobError(
                    f"Pending batch commit tenant mismatch for job {job.job_id}"
                )
            intake_records = getattr(service._intakes, "intakes", None)
            if not isinstance(intake_records, dict):
                raise RuntimeError(
                    "In-memory batch listing intake requires the process-local intake repository"
                )
            queue_commit_section = getattr(persistence.job_queue, "commit_section", None)
            if not callable(queue_commit_section):
                raise RuntimeError(
                    "In-memory batch listing intake requires the queue commit section"
                )
            audit_log = getattr(persistence, "audit_log", None)
            resolve_section = getattr(audit_log, "resolve_unresolved_section", None)
            if audit_log is None or not callable(resolve_section):
                raise RuntimeError(
                    "In-memory batch listing intake requires the process-local audit log"
                )
            pending_events = pending_commit["events"]
            pending_payload = pending_commit["final_payload"]
            intake_snapshots = pending_commit["intake_snapshots"]
            cancel_requested = bool(pending_commit.get("cancel_requested"))
            post_resolution_audits = tuple(
                pending_commit.get("post_resolution_audits") or ()
            )

            _, _, commit_guard = active_job_lease_state(job.job_id, job.fence_token)
            with commit_guard:
                unresolved_cancel_error: AuditWormWriteUnresolvedError | None = None
                with queue_commit_section() as queue_tx:
                    commit_version = _verify_live_lease()
                    try:
                        with resolve_section(
                            pending_events,
                            write_if_absent=not cancel_requested,
                        ) as resolution_outcome:
                            # Re-verify lease AFTER WORM I/O returns and BEFORE committing.
                            commit_version = _verify_live_lease()
                            if (
                                resolution_outcome == "confirmed_not_written"
                                and cancel_requested
                            ):
                                checkpoint = getattr(queue_tx, "checkpoint", None)
                                if callable(checkpoint):
                                    checkpoint(job.job_id)
                                persistence.job_queue.update_status(
                                    job.job_id,
                                    JobStatus.CANCELLED,
                                    delivery_state=None,
                                    expected_version=commit_version,
                                    fence_token=job.fence_token,
                                    expected_status=JobStatus.RUNNING,
                                )
                                clear_pending = getattr(
                                    queue_tx, "clear_pending_commit", None
                                )
                                if callable(clear_pending):
                                    clear_pending(job.job_id)
                            else:
                                for intake_id in intake_snapshots:
                                    if intake_id in intake_records:
                                        raise NonRetryableJobError(
                                            f"{LEGACY_PRE_CUTOVER_DRAIN_CODE}: intake {intake_id} already exists"
                                        )
                                checkpoint = getattr(queue_tx, "checkpoint", None)
                                if callable(checkpoint):
                                    checkpoint(job.job_id)
                                persistence.job_queue.update_status(
                                    job.job_id,
                                    JobStatus.SUCCEEDED,
                                    payload=deepcopy(pending_payload),
                                    delivery_state=None,
                                    expected_version=commit_version,
                                    fence_token=job.fence_token,
                                    expected_status=JobStatus.RUNNING,
                                )
                                for intake_id, snapshot in intake_snapshots.items():
                                    intake_records[intake_id] = deepcopy(snapshot)
                                clear_pending = getattr(
                                    queue_tx, "clear_pending_commit", None
                                )
                                if callable(clear_pending):
                                    clear_pending(job.job_id)
                    except AuditWormWriteUnresolvedError as exc:
                        if cancel_requested:
                            commit_version = _verify_live_lease()
                            persistence.job_queue.update_status(
                                job.job_id,
                                JobStatus.CANCELLED,
                                delivery_state=None,
                                expected_version=commit_version,
                                fence_token=job.fence_token,
                                expected_status=JobStatus.RUNNING,
                            )
                            unresolved_cancel_error = exc
                        else:
                            _attach_worm_failure_payload(
                                exc,
                                job=job,
                                tenant_id=tenant_id,
                                items=items,
                                attempt_num=attempt_num,
                                started_at=started_at,
                                created_at=created_at_str,
                                unresolved=True,
                            )
                            raise
                    except BaseException as exc:
                        unresolved_fn = getattr(audit_log, "unresolved_events", None)
                        if callable(unresolved_fn) and tuple(unresolved_fn()) != tuple(
                            pending_events
                        ):
                            clear_pending = getattr(
                                queue_tx, "clear_pending_commit", None
                            )
                            if callable(clear_pending):
                                clear_pending(job.job_id)
                            if isinstance(exc, AuditWormSinkError):
                                _attach_worm_failure_payload(
                                    exc,
                                    job=job,
                                    tenant_id=tenant_id,
                                    items=items,
                                    attempt_num=attempt_num,
                                    started_at=started_at,
                                    created_at=created_at_str,
                                    unresolved=False,
                                )
                        raise
                if unresolved_cancel_error is not None:
                    raise unresolved_cancel_error
                for deferred_audit in post_resolution_audits:
                    try:
                        audit_log.record(deferred_audit)
                    except Exception:
                        pass
            return

    # Intake ids this attempt itself created. Without a SQL engine the unit of
    # work is process-local and may share its repository with other jobs and
    # tenants, so a rollback removes exactly these records and nothing else.
    created_intake_ids: list[str] = []
    # Set once the in-memory SUCCEEDED transition and audit/WORM commit have all landed.
    committed = [False]

    @contextmanager
    def _atomic_unit():
        if engine is not None:
            # Acquire heartbeat commit_guard BEFORE engine.transaction() so lock
            # order is always (_commit_lock -> engine._lock), matching
            # _LeaseHeartbeat._run on both SQLite and PostgreSQL.
            _, _, sql_commit_guard = active_job_lease_state(job.job_id, job.fence_token)
            with sql_commit_guard:
                with engine.transaction():
                    yield
            return
        intake_records = getattr(service._intakes, "intakes", None)
        if not isinstance(intake_records, dict):
            raise RuntimeError("In-memory batch listing intake requires the process-local intake repository")
        try:
            yield
        except BaseException:
            if not committed[0]:
                for intake_id in created_intake_ids:
                    intake_records.pop(intake_id, None)
            raise

    with _atomic_unit():
        _verify_live_lease()

        # Re-check pre-cutover landed rows inside the transaction boundary.
        landed_in_tx = _find_landed_batch_intakes(
            persistence, tenant_id=tenant_id, job_id=job.job_id, items=items
        )
        if landed_in_tx:
            raise NonRetryableJobError(
                f"{LEGACY_PRE_CUTOVER_DRAIN_CODE}: job {job.job_id} already has landed intakes "
                f"({len(landed_in_tx)}); explicit drain and reconciliation required"
            )

        completed_items: list[ItemReceipt] = []
        executed_item_ids: set[str] = set()

        for idx, raw_item in enumerate(items):
            item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
            idempotency_key = raw_item.get("idempotency_key")
            now_iso = datetime.now(UTC).isoformat()

            try:
                result_ref, error = _default_batch_listing_item_executor(
                    raw_item,
                    tenant_id,
                    persistence,
                    job_id=job.job_id,
                    item_id=item_id,
                    correlation_id=job.correlation_id,
                    service=service,
                    actor_name=actor_name,
                    require_absent=True,
                )
            except JobFenceRejectedError:
                raise
            except NonRetryableJobError as exc:
                err_obj = ItemError(
                    code="EXECUTION_ERROR",
                    message=str(exc),
                    retryable=False,
                )
                raise _AtomicBatchNonRetryableError(
                    f"Batch item '{item_id}' failed permanently: {exc}",
                    job=job,
                    tenant_id=tenant_id,
                    items=items,
                    failed_item_id=item_id,
                    failed_error=err_obj,
                    executed_item_ids=frozenset(executed_item_ids),
                    attempt_num=attempt_num,
                    started_at=started_at,
                    created_at=created_at_str,
                    occurred_at=now_iso,
                    batch_retryable=False,
                ) from exc
            except TimeoutError as exc:
                err_obj = ItemError(
                    code="EXECUTION_TIMEOUT",
                    message=str(exc) or "Batch item execution timed out",
                    retryable=True,
                )
                raise _AtomicBatchRetryableError(
                    f"Batch item '{item_id}' timed out: {exc}",
                    job=job,
                    tenant_id=tenant_id,
                    items=items,
                    failed_item_id=item_id,
                    failed_error=err_obj,
                    executed_item_ids=frozenset(executed_item_ids),
                    attempt_num=attempt_num,
                    started_at=started_at,
                    created_at=created_at_str,
                    occurred_at=now_iso,
                    batch_retryable=True,
                ) from exc
            except Exception as exc:
                err_obj = ItemError(
                    code="EXECUTION_ERROR",
                    message=str(exc),
                    retryable=True,
                )
                raise _AtomicBatchRetryableError(
                    f"Batch item '{item_id}' failed: {exc}",
                    job=job,
                    tenant_id=tenant_id,
                    items=items,
                    failed_item_id=item_id,
                    failed_error=err_obj,
                    executed_item_ids=frozenset(executed_item_ids),
                    attempt_num=attempt_num,
                    started_at=started_at,
                    created_at=created_at_str,
                    occurred_at=now_iso,
                    batch_retryable=True,
                ) from exc

            if error is not None:
                error_cls = (
                    _AtomicBatchRetryableError
                    if bool(getattr(error, "retryable", False))
                    else _AtomicBatchNonRetryableError
                )
                raise error_cls(
                    f"Batch item '{item_id}' failed ({error.code}): {error.message}",
                    job=job,
                    tenant_id=tenant_id,
                    items=items,
                    failed_item_id=item_id,
                    failed_error=error,
                    executed_item_ids=frozenset(executed_item_ids),
                    attempt_num=attempt_num,
                    started_at=started_at,
                    created_at=created_at_str,
                    occurred_at=now_iso,
                    batch_retryable=bool(getattr(error, "retryable", False)),
                )

            executed_item_ids.add(item_id)
            if result_ref is not None:
                # require_absent=True: a returned record was created by this attempt.
                created_intake_ids.append(result_ref)
            completed_items.append(
                ItemReceipt(
                    item_id=item_id,
                    item_status=ItemStatus.SUCCEEDED.value,
                    attempt=attempt_num,
                    result_ref=result_ref,
                    error=None,
                    idempotency_key=idempotency_key,
                    last_attempt_at=now_iso,
                )
            )

        completed_at_iso = datetime.now(UTC).isoformat()
        aggregate_status, receipt_summary = derive_batch_status_and_summary(completed_items)
        if aggregate_status != JobStatus.SUCCEEDED:
            raise RuntimeError(
                f"Atomic batch completion derived unexpected status {aggregate_status.value}"
            )

        receipt = DurableJobReceipt(
            job_id=job.job_id,
            job_type=job.job_type,
            tenant_id=tenant_id,
            status=JobStatus.SUCCEEDED.value.upper(),
            delivery_state=None,
            summary=receipt_summary,
            items=tuple(completed_items),
            created_at=created_at_str,
            started_at=started_at,
            completed_at=completed_at_iso,
            correlation_id=job.correlation_id,
            idempotency_key=job.idempotency_key,
            execution_mode=BATCH_LISTING_INTAKE_EXECUTION_MODE,
        )
        final_payload = dict(payload)
        final_payload["execution_mode"] = BATCH_LISTING_INTAKE_EXECUTION_MODE
        final_payload["started_at"] = started_at
        final_payload["receipt"] = receipt.to_dict()
        final_payload["summary"] = receipt_summary.to_dict()

        completion_audit_event = AuditEvent(
            event_type="batch.listing_intake.completed",
            actor="worker",
            action="complete",
            resource="job/batch-listing-intake",
            outcome="succeeded",
            correlation_id=job.correlation_id,
            job_id=job.job_id,
            metadata={
                "tenant_id": tenant_id,
                "item_count": len(completed_items),
                "succeeded_count": len(completed_items),
                "attempt": attempt_num,
                "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
            },
        )

        if engine is not None:
            # commit_guard is already held outside engine.transaction() by _atomic_unit().
            commit_version = _verify_live_lease()
            persistence.job_queue.update_status(
                job.job_id,
                JobStatus.SUCCEEDED,
                payload=final_payload,
                delivery_state=None,
                expected_version=commit_version,
                fence_token=job.fence_token,
                expected_status=JobStatus.RUNNING,
            )
            _record_audit_in_transaction(
                persistence,
                tenant_id=tenant_id,
                event=completion_audit_event,
            )
        else:
            _, _, commit_guard = active_job_lease_state(job.job_id, job.fence_token)
            with commit_guard:
                # No SQL transaction: the in-memory queue's commit section and
                # the process-local audit log's commit section together are the
                # commit boundary. While the queue section is held no cancel,
                # reclaim, read or other job's completion can interleave; while
                # the audit section is held no other thread (an API request
                # included) can append, so the completion audit stays the chain
                # tail. On a configured WORM sink error:
                # - confirmed written (exact readback / GCS 412 recovery):
                #   commits SUCCEEDED, rows, and the exact audit event together
                #   only if post-I/O lease verification still passes;
                # - confirmed not written: rolls back tentative SUCCEEDED, this
                #   attempt's intakes, and the unwritten completion audit so
                #   ODayWorker retries cleanly from scratch;
                # - unresolved (cannot prove written or absent) or post-I/O
                #   lease expiry after WORM write: withholds SUCCEEDED and rolls
                #   back visible intakes while preserving the exact
                #   integrity-stamped event and pending commit on this same
                #   queue/audit boundary for exact recovery on retry.
                from contextlib import nullcontext
                from copy import deepcopy

                from shared.audit.events import AuditWormWriteUnresolvedError
                from shared.audit.worm import AuditWormSinkError

                queue_commit_section = getattr(persistence.job_queue, "commit_section", None)
                if not callable(queue_commit_section):
                    raise RuntimeError(
                        "In-memory batch listing intake requires the queue commit section"
                    )
                audit_log = getattr(persistence, "audit_log", None)
                audit_commit_section = getattr(audit_log, "commit_section", None)
                if audit_log is not None and not callable(audit_commit_section):
                    raise RuntimeError(
                        "In-memory batch listing intake requires the process-local audit log"
                    )
                intake_records = getattr(service._intakes, "intakes", None)
                with queue_commit_section() as queue_tx:
                    commit_version = _verify_live_lease()
                    pre_commit_job = persistence.job_queue.get(job.job_id)

                    def _verify_post_worm_lease() -> None:
                        _, hb_failure, _ = active_job_lease_state(
                            job.job_id, job.fence_token
                        )
                        if hb_failure is not None:
                            raise JobFenceRejectedError(
                                f"Job {job.job_id} lease heartbeat lost ownership: {hb_failure}"
                            )
                        now_dt = _current_utc()
                        if (
                            pre_commit_job is not None
                            and pre_commit_job.lease_expires_at is not None
                            and pre_commit_job.lease_expires_at <= now_dt
                        ):
                            raise JobFenceRejectedError(f"Job {job.job_id} lease expired")
                        if (
                            pre_commit_job is not None
                            and pre_commit_job.leased_until is not None
                            and pre_commit_job.leased_until <= now_dt
                        ):
                            raise JobFenceRejectedError(f"Job {job.job_id} lease expired")

                    try:
                        with (
                            audit_commit_section(verify_before_commit=_verify_post_worm_lease)
                            if audit_log is not None
                            else nullcontext()
                        ):
                            commit_version = _verify_live_lease()
                            _record_audit_in_transaction(
                                persistence,
                                tenant_id=tenant_id,
                                event=completion_audit_event,
                            )
                            commit_version = _verify_live_lease()
                            checkpoint = getattr(queue_tx, "checkpoint", None)
                            if callable(checkpoint):
                                checkpoint(job.job_id)
                            persistence.job_queue.update_status(
                                job.job_id,
                                JobStatus.SUCCEEDED,
                                payload=final_payload,
                                delivery_state=None,
                                expected_version=commit_version,
                                fence_token=job.fence_token,
                                expected_status=JobStatus.RUNNING,
                            )
                    except AuditWormWriteUnresolvedError as exc:
                        save_pending = getattr(queue_tx, "save_pending_commit", None)
                        if (
                            callable(save_pending)
                            and isinstance(intake_records, dict)
                            and any(
                                evt.event_id == completion_audit_event.event_id
                                for evt in exc.events
                            )
                        ):
                            intake_snapshots = {
                                intake_id: deepcopy(intake_records[intake_id])
                                for intake_id in created_intake_ids
                                if intake_id in intake_records
                            }
                            save_pending(
                                job.job_id,
                                {
                                    "tenant_id": tenant_id,
                                    "events": exc.events,
                                    "final_payload": deepcopy(final_payload),
                                    "intake_snapshots": intake_snapshots,
                                },
                            )
                        _attach_worm_failure_payload(
                            exc,
                            job=job,
                            tenant_id=tenant_id,
                            items=items,
                            attempt_num=attempt_num,
                            started_at=started_at,
                            created_at=created_at_str,
                            unresolved=True,
                        )
                        raise
                    except AuditWormSinkError as exc:
                        _attach_worm_failure_payload(
                            exc,
                            job=job,
                            tenant_id=tenant_id,
                            items=items,
                            attempt_num=attempt_num,
                            started_at=started_at,
                            created_at=created_at_str,
                            unresolved=False,
                        )
                        raise
                    except BaseException:
                        unresolved_fn = getattr(audit_log, "unresolved_events", None)
                        unresolved_now = (
                            tuple(unresolved_fn()) if callable(unresolved_fn) else ()
                        )
                        save_pending = getattr(queue_tx, "save_pending_commit", None)
                        if (
                            callable(save_pending)
                            and isinstance(intake_records, dict)
                            and any(
                                evt.event_id == completion_audit_event.event_id
                                for evt in unresolved_now
                            )
                        ):
                            intake_snapshots = {
                                intake_id: deepcopy(intake_records[intake_id])
                                for intake_id in created_intake_ids
                                if intake_id in intake_records
                            }
                            save_pending(
                                job.job_id,
                                {
                                    "tenant_id": tenant_id,
                                    "events": unresolved_now,
                                    "final_payload": deepcopy(final_payload),
                                    "intake_snapshots": intake_snapshots,
                                },
                            )
                        raise
                    committed[0] = True


def handle_store_ops_materialize(job: JobRecord, persistence: PersistenceBundle) -> None:
    """Project canonical stores and KPIs into the live Store Ops document.

    The production Store Ops read path fails closed until this document exists,
    and nothing in the request path may create it. A non-live (SQLite or
    in-memory) bundle keeps its demo state, so the materializer skips there.
    """
    from modules.opsboard.application.store_ops_materializer import (
        materialize_store_ops_state,
    )

    tenant_id = str(job.payload.get("tenant_id") or "").strip()
    if not tenant_id:
        raise NonRetryableJobError(
            "Store Ops materialize job payload missing authenticated tenant scope"
        )
    materialize_store_ops_state(
        repository=persistence.store_ops_repository,
        store_repository=persistence.store_repository,
        forecastops_repository=persistence.forecastops_repository,
        tenant_id=tenant_id,
    )


def handle_identity_execution(job: JobRecord, persistence: PersistenceBundle) -> None:
    from apps.api.oday_api.security.dependencies import default_boundary
    from modules.listing.application.identity_delivery import run_identity_delivery

    run_identity_delivery(job, persistence.canonical_identity_graph(identity_service_boundary=default_boundary))


def handle_native_intake_start(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.native_intake_start import run_native_intake_start_delivery

    run_native_intake_start_delivery(job, persistence.canonical_intake_start())


def handle_native_intake_identity(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.native_intake_identity import (
        run_native_intake_identity_delivery,
    )

    run_native_intake_identity_delivery(job, persistence.canonical_intake_identity())


def handle_native_intake_source_policy_recheck(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.native_intake_source_policy_recheck import (
        run_native_intake_source_policy_recheck_delivery,
    )

    run_native_intake_source_policy_recheck_delivery(job, persistence.canonical_intake_source_policy_recheck())


def handle_native_intake_retrieval(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.native_intake_retrieval import (
        run_native_intake_retrieval_delivery,
    )

    run_native_intake_retrieval_delivery(job, persistence.canonical_intake_retrieval())


def handle_native_intake_assisted_entry(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.native_intake_assisted_entry import (
        run_native_intake_assisted_entry_delivery,
    )

    run_native_intake_assisted_entry_delivery(job, persistence.canonical_intake_assisted_entry())


def handle_native_intake_parser(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.native_intake_parser import run_native_intake_parser_delivery

    run_native_intake_parser_delivery(job, persistence.canonical_intake_parser())


def handle_native_intake_geocode(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.pipeline import (
        native_intake_geo_owner,
        run_native_intake_geocode_delivery,
    )

    run_native_intake_geocode_delivery(job, native_intake_geo_owner(persistence))


def handle_native_intake_source_policy(job: JobRecord, persistence: PersistenceBundle) -> None:
    from modules.listing.application.native_intake_source_policy import (
        run_native_intake_source_policy_delivery,
    )

    run_native_intake_source_policy_delivery(job, persistence.canonical_intake_source_policy())


def build_default_registry() -> JobRegistry:
    """The registry the runtime worker uses by default."""
    from apps.worker.assisted_listing_intake.worker import (
        INTAKE_JOB_TYPE,
        handle_assisted_listing_intake,
    )
    from apps.worker.consumers.canonical_audit import handle_canonical_audit_delivery
    from apps.worker.consumers.durable_audit import handle_durable_audit_delivery
    from apps.worker.consumers.listing_search import handle_listing_search_match
    from apps.worker.consumers.retained_evidence import handle_retained_evidence_delivery
    from apps.worker.consumers.store_ops_audit import handle_store_ops_audit_delivery
    from modules.listing.application.intake_score_delivery import INTAKE_SITESCORE_JOB_TYPE
    from modules.listing.application.native_intake_retrieval_policy import GEO_JOB_TYPE
    from modules.netplan.workers.outcome_worker import handle_netplan_outcome_due
    from modules.opsboard.application.store_ops_audit_delivery import (
        JOB_TYPE as STORE_OPS_AUDIT_JOB_TYPE,
    )
    from modules.sitescore.application.intake_score_worker import (
        handle_intake_score,
        handle_score_execution,
    )
    from modules.sitescore.application.score_delivery import SITESCORE_EXECUTION_JOB_TYPE
    from shared.audit.canonical_delivery import JOB_TYPE as CANONICAL_AUDIT_JOB_TYPE
    from shared.audit.durable_delivery import JOB_TYPE as DURABLE_AUDIT_JOB_TYPE
    from shared.infrastructure.persistence.listing_search_delivery import (
        JOB_TYPE as LISTING_SEARCH_JOB_TYPE,
    )
    from shared.infrastructure.persistence.netplan_outcomes import (
        DUE_JOB_TYPE as NETPLAN_OUTCOME_DUE_JOB_TYPE,
    )

    registry = JobRegistry()
    registry.register(FORECAST_JOB_TYPE, handle_forecast)
    registry.register(LISTING_SEARCH_JOB_TYPE, handle_listing_search_match)
    registry.register(EXTERNAL_FETCH_JOB_TYPE, handle_external_fetch)
    registry.register(INTAKE_JOB_TYPE, handle_assisted_listing_intake)
    registry.register(INTAKE_SITESCORE_JOB_TYPE, handle_intake_score)
    registry.register(SITESCORE_EXECUTION_JOB_TYPE, handle_score_execution)
    registry.register(BATCH_LISTING_INTAKE_JOB_TYPE, handle_batch_listing_intake)
    registry.register(STORE_OPS_AUDIT_JOB_TYPE, handle_store_ops_audit_delivery)
    registry.register(CANONICAL_AUDIT_JOB_TYPE, handle_canonical_audit_delivery)
    registry.register(DURABLE_AUDIT_JOB_TYPE, handle_durable_audit_delivery)
    registry.register("retained-evidence-delivery", handle_retained_evidence_delivery)

    registry.register(STORE_OPS_MATERIALIZE_JOB_TYPE, handle_store_ops_materialize)
    registry.register("identity-execution", handle_identity_execution)
    registry.register("native-intake-start", handle_native_intake_start)
    registry.register("native-intake-identity", handle_native_intake_identity)
    registry.register("native-intake-source-policy", handle_native_intake_source_policy)
    registry.register("native-intake-source-policy-recheck", handle_native_intake_source_policy_recheck)
    registry.register("native-intake-retrieval", handle_native_intake_retrieval)
    registry.register("native-intake-assisted-entry", handle_native_intake_assisted_entry)
    registry.register("native-intake-parser", handle_native_intake_parser)
    registry.register(GEO_JOB_TYPE, handle_native_intake_geocode)
    registry.register(NETPLAN_OUTCOME_DUE_JOB_TYPE, handle_netplan_outcome_due)
    return registry


__all__ = [
    "BATCH_LISTING_INTAKE_EXECUTION_MODE",
    "BATCH_LISTING_INTAKE_JOB_TYPE",
    "EXTERNAL_FETCH_JOB_TYPE",
    "FORECAST_JOB_TYPE",
    "LEGACY_PRE_CUTOVER_DRAIN_CODE",
    "STORE_OPS_MATERIALIZE_JOB_TYPE",
    "build_default_registry",
    "handle_batch_listing_intake",
    "handle_external_fetch",
    "handle_forecast",
    "handle_store_ops_materialize",
]
