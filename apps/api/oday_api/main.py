"""ODay Plus Domain API Service (FastAPI).

Exposes integration, opsboard, data, and ML domain endpoints wired to durable
repositories, mapping components, and the artifact store. Also sets up the
correlation ID tracking middleware, job queues, and the audit log.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from apps.api.oday_api.routes.heatzone import HeatZoneResultStore, create_heatzone_router
from apps.api.oday_api.runtime_mode import (
    deployment_mode,
    live_data_required,
    release_profile,
)
from models.shared_ml.production_contracts import (
    PRODUCTION_MODEL_CONTRACTS,
    governed_disabled_services,
    production_model_names,
    required_production_model_services,
)
from modules.external_data.connectors import (
    probe_external_provider_connectivity,
    validate_external_providers_or_raise,
)
from shared.api.errors import ApiError, error_response_body, install_error_handlers
from shared.api.route_table_safety import ensure_atomic_route_table_publication
from shared.api.versioning import install_deprecation_headers, mount_versioned
from shared.audit import AuditEvent, InMemoryAuditLog
from shared.jobs import InMemoryJobQueue, JobRequest, JobStatus
from shared.observability import CORRELATION_ID_HEADER, CorrelationContext

API_VERSION = "0.1.0"


def _provider_mode_label(provider_validation: Any) -> str:
    mode = getattr(provider_validation, "mode", None)
    value = getattr(mode, "value", mode)
    return str(value).strip().lower() if value is not None else "unknown"


def _redacted_provider_error(error: Any) -> dict[str, str]:
    return {
        "provider_id": str(getattr(error, "provider_id", "provider_registry")),
        "code": str(getattr(error, "code", "configuration_invalid")),
        "env_var": str(getattr(error, "env_var", "")),
    }


def health_payload() -> dict[str, str]:
    return {"status": "ok", "service": "oday-api"}


def release_sha_from_environment() -> str:
    """Resolve the exact runtime release identity.

    ``ODAY_RELEASE_SHA`` remains the deployment contract. The training stack
    and existing Cloud Run revision use ``ODP_RELEASE_COMMIT_SHA``, so runtime
    probes accept it as the first compatibility fallback.
    """
    from shared.runtime_config import get_release_identity

    return get_release_identity("local")


def release_version_payload(*, correlation_id: str) -> dict[str, str]:
    return {
        **health_payload(),
        "api_version": API_VERSION,
        "release_sha": release_sha_from_environment(),
        "time": datetime.now(UTC).isoformat(),
        "correlation_id": correlation_id,
    }


def production_feature_schema_versions() -> dict[str, str]:
    """Return the canonical runtime schema expected by each production model."""

    from modules.avm.application.production import avm_artifact_schema_from_environment
    from modules.forecastops.model_contract import FORECASTOPS_FEATURE_SCHEMA_ID
    from modules.heatzone.domain import HEATZONE_FEATURE_VERSION
    from modules.sitescore.domain import SITESCORE_FEATURE_VERSION

    return {
        "avm": avm_artifact_schema_from_environment(),
        "forecastops": FORECASTOPS_FEATURE_SCHEMA_ID,
        "heatzone": HEATZONE_FEATURE_VERSION,
        "sitescore": SITESCORE_FEATURE_VERSION,
    }


try:
    from fastapi import (
        APIRouter,
        Depends,
        FastAPI,
        Header,
        HTTPException,
        Request,
        Response,
        status,
    )
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, Field
except ModuleNotFoundError:  # pragma: no cover - dependency added by backend task
    app: Any = None
else:

    class JobCreatePayload(BaseModel):
        job_type: str = Field(min_length=1)
        payload: dict[str, Any] = Field(default_factory=dict)
        idempotency_key: str | None = None

    class JobRetryPayload(BaseModel):
        retry_scope: str = Field(default="FAILED_ONLY")

    def create_app(
        *,
        audit_log: InMemoryAuditLog | None = None,
        evidence_store: Any = None,
        job_queue: InMemoryJobQueue | None = None,
        heatzone_store: HeatZoneResultStore | None = None,
        avm_repository: Any = None,
        forecastops_repository: Any = None,
        forecastops_policy_repository: Any = None,
        netplan_repository: Any = None,
        netplan_approval_verifier: Any = None,
        netplan_policy_repository: Any = None,
        learninghub_repository: Any = None,
        artifact_store: Any = None,
        priceops_repository: Any = None,
        sitescore_repository: Any = None,
        sitescore_workflow: Any = None,
        adlift_repository: Any = None,
        store_ops_repository: Any = None,
        intervention_workflow: Any = None,
        intervention_repository: Any = None,
        intervention_label_registry: Any = None,
        operator_live_repository: Any = None,
        address_location_repository: Any = None,
        manual_correction_repository: Any = None,
        assisted_intake_workflow_policy: Any = None,
        assisted_intake_audit_retention: Any = None,
        persistence: Any = None,
        external_provider_validation: Any = None,
        external_provider_connectivity_probe: Any = None,
        external_ingestion_service: Any = None,
        market_intelligence_service: Any = None,
        market_intelligence_facade: Any = None,
        market_intelligence_transport: Any = None,
        market_intelligence_repository: Any = None,
        telemetry: Any = None,
    ) -> FastAPI:
        # Included routers resolve their route table lazily on the first request
        # that walks them, and FastAPI 0.138 publishes that table while it is
        # still being filled. Two cold-start requests then race and one of them
        # matches against a table with routes missing -- the intermittent
        # POST /jobs 404 (ODP-API-COLD-ROUTE-RACE-001). Fix the publication
        # before any router is mounted; raises if the framework internals moved.
        ensure_atomic_route_table_publication()
        # Defaults come from the persistence factory, including the production
        # PostgreSQL runtime. Explicit arguments still win so tests can inject
        # hand-built doubles. See ODP-PV-009.
        from apps.api.oday_api.security.dependencies import (
            bind_audit_log,
            bind_persistence,
            default_boundary,
        )
        from shared.infrastructure.persistence import build_persistence
        from shared.observability import (
            RouteTemplateResolver,
            SpanKind,
            SpanStatus,
            Telemetry,
            TraceContext,
        )

        telemetry = telemetry or Telemetry("oday-api")
        provider_validation = external_provider_validation or validate_external_providers_or_raise()
        bundle = persistence or build_persistence()
        # Bind this bundle to the process-wide auth boundary so the boundary
        # resolves identities and sessions through the same stores the app
        # writes through (ODP-WEB-LOCAL-AUTH-API-TRUST-001).
        bind_persistence(bundle)
        active_deployment_mode = deployment_mode()
        # The admitted acceptance scope (ODP-DEV-ADMIN-RELEASE-READINESS-001).
        # It only selects what the live gate holds this release to; it never
        # relaxes a persistence, provider, model, or auth guard below.
        active_release_profile = release_profile()
        active_release_manifest_digest = os.environ.get("ODP_RELEASE_MANIFEST_DIGEST", "")
        require_live_data = live_data_required()
        domain_runtime_mode = "production" if require_live_data else "local"
        feature_flags = getattr(bundle, "feature_flag_registry", None)
        from shared.infrastructure.persistence.feature_flags import (
            DurableFeatureFlagRegistry,
            UnavailableFeatureFlagRegistry,
        )
        if (require_live_data and not isinstance(feature_flags, DurableFeatureFlagRegistry)
                or feature_flags is None and getattr(bundle, "engine", None) is not None):
            feature_flags = UnavailableFeatureFlagRegistry()
        persistence_mode = str(getattr(bundle, "mode", "unknown")).strip().lower()
        configured_persistence_mode = (
            os.environ.get("ODP_PERSISTENCE", persistence_mode).strip().lower()
        )
        provider_mode = _provider_mode_label(provider_validation)
        production_persistence_supported = persistence_mode in {"postgres", "postgresql"} and bool(
            bundle.is_production
        )
        if (
            operator_live_repository is None
            and require_live_data
            and production_persistence_supported
        ):
            from modules.opsboard.application.operator_live_repository import (
                OperatorLiveRepository,
            )

            operator_live_repository = OperatorLiveRepository(bundle)
        production_model_bindings_ready = False
        production_model_error: str | None = None
        model_runtime: Any | None = None
        required_model_services = required_production_model_services()
        _governed_disabled = governed_disabled_services()
        production_model_capabilities: dict[str, dict[str, Any]] = {
            service: {
                "service": service,
                "modelName": contract.model_name,
                "trainingSpecKey": contract.training_spec_key,
                "trainable": contract.trainable,
                "requiredForPlatformReadiness": (contract.required_for_platform_readiness),
                "outcomeContractRequired": contract.outcome_contract_required,
                # Governed-disabled capabilities are available=False but expose
                # full evidence so the runtime can report productionBindingsReady=True
                # without fabricating an alias or pretending the service works.
                "available": False,
                "reasonCode": (
                    contract.unavailable_reason
                    if contract.is_governed_disabled or not contract.trainable
                    else "PRODUCTION_BINDING_NOT_RESOLVED"
                ),
                "governedDisabled": contract.is_governed_disabled,
                "governedDisabledEvidence": (
                    contract.governed_disabled_binding.to_audit_dict()
                    if contract.governed_disabled_binding is not None
                    else None
                ),
                "error": None,
            }
            for service, contract in PRODUCTION_MODEL_CONTRACTS.items()
        }
        model_binding_mode = (
            "mlflow-production-unverified" if require_live_data else "local-baseline-seed"
        )
        audit_log = audit_log or bundle.audit_log
        # Every router below records through this one sink; the authentication
        # boundary must too, otherwise its success/failure events land in a
        # private in-memory log nothing can read
        # (ODP-WEB-LOCAL-AUTH-API-TRUST-001).
        bind_audit_log(audit_log)
        evidence_store = evidence_store or bundle.evidence_store
        job_queue = job_queue or bundle.job_queue
        heatzone_store = heatzone_store or bundle.heatzone_store

        # The BFF is a consumer of the released data-platform read facade.
        # Resolve it at app composition time so the route never creates an
        # implicit empty transport. Live deployments read the platform's
        # durable publication store (ODAY_PUBLISHED_PRODUCTS_ROOT, the same
        # binding the platform writer publishes to) unless a transport is
        # injected; local app startup without that binding may use an explicit
        # in-memory replay solely to keep the API shell bootable.
        from modules.external_data.application.market_data_facade import MarketDataFacade
        from modules.external_data.infrastructure.data_platform_client import (
            InMemoryDataPlatformTransport,
        )
        from modules.external_data.infrastructure.published_product_store import (
            PublishedProductStoreTransport,
        )
        from modules.market_intelligence_api.application.service import MarketIntelligenceService

        market_intelligence_facade = market_intelligence_facade or getattr(
            bundle, "market_data_facade", None
        )
        market_intelligence_unavailable_reason: str | None = None
        if market_intelligence_service is None:
            if market_intelligence_facade is None and market_intelligence_repository is None:
                if market_intelligence_transport is None:
                    market_intelligence_transport = (
                        PublishedProductStoreTransport.from_environment()
                    )
                if market_intelligence_transport is not None:
                    market_intelligence_facade = MarketDataFacade(
                        transport=market_intelligence_transport,
                    )
                elif require_live_data:
                    # Fail closed at request time, not at composition time. A
                    # missing platform binding must gate only the routes that
                    # use it (ODP-API-001 readiness/missingness), the same way
                    # ForecastOps and LearningHub report an unresolved
                    # production binding without taking down the whole app.
                    market_intelligence_unavailable_reason = (
                        "MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED"
                    )
                else:
                    market_intelligence_facade = MarketDataFacade(
                        transport=InMemoryDataPlatformTransport(),
                    )
            if market_intelligence_facade is not None:
                market_intelligence_service = MarketIntelligenceService(
                    facade=market_intelligence_facade,
                )
            elif market_intelligence_repository is not None:
                market_intelligence_service = MarketIntelligenceService(
                    repository=market_intelligence_repository,
                )

        from modules.external_data.application.ingestion_service import ExternalIngestionService

        heatzone_store_for_tenant = bundle.heatzone_store_for_tenant if bundle.is_durable else None
        heatzone_composition_repo_for_tenant = (
            bundle.heatzone_composition_repository_for_tenant if bundle.is_durable else None
        )
        heatzone_evidence_repo_for_tenant = (
            bundle.heatzone_evidence_repository_for_tenant if bundle.is_durable else None
        )
        heatzone_absorption_writer_for_tenant = (
            bundle.heatzone_absorption_outcome_writer_for_tenant if bundle.is_durable else None
        )
        ingestion_run_store_for_tenant = (
            bundle.ingestion_run_store_for_tenant if bundle.is_durable else None
        )
        sitescore_decision_store_for_tenant = (
            bundle.sitescore_decision_store_for_tenant if bundle.is_durable else None
        )
        ingestion_service = external_ingestion_service or ExternalIngestionService(
            store=bundle.ingestion_run_store,
            ingestion_run_store_for_tenant=ingestion_run_store_for_tenant,
            state_store=bundle.external_fetch_state_store,
            audit_log=audit_log,
        )
        api = FastAPI(title="ODay Plus API", version=API_VERSION)
        api.state.feature_flag_registry = feature_flags
        provider_probe_lock = threading.Lock()
        provider_probe_cache: tuple[float, Any] | None = None

        # Normalise every error leaving the app into the one envelope
        # (ODP-PGAP-API-001). Registered before the routers so the 118 legacy
        # `HTTPException(detail="...")` raises are covered without touching
        # their call sites.
        install_error_handlers(api)
        install_deprecation_headers(api)

        def database_health() -> tuple[bool, str]:
            if not bundle.is_durable:
                return True, "healthy (in-memory)"
            try:
                bundle.engine.query("SELECT 1")
            except Exception as exc:
                return False, f"unhealthy: {exc}"
            return True, "healthy"

        def provider_configuration_health() -> tuple[bool, tuple[Any, ...]]:
            if hasattr(provider_validation, "ok"):
                return bool(provider_validation.ok), tuple(
                    getattr(provider_validation, "errors", ())
                )
            if callable(provider_validation):
                try:
                    provider_validation()
                except Exception as exc:
                    return False, (str(exc),)
            return True, ()

        def provider_health(
            *, correlation_id: str | None = None
        ) -> tuple[bool, dict[str, Any], tuple[Any, ...]]:
            nonlocal provider_probe_cache
            configuration_valid, configuration_errors = provider_configuration_health()
            base_report: dict[str, Any] = {
                "status": "healthy" if configuration_valid else "unhealthy",
                "mode": provider_mode,
                "configuration_valid": configuration_valid,
                "connectivity_healthy": None,
                "required_provider_ids": [],
                "checked_at": None,
                "expires_at": None,
                "probes": [],
                "configuration_errors": [
                    _redacted_provider_error(error) for error in configuration_errors
                ],
            }
            if provider_mode != "live":
                if provider_mode == "disabled":
                    # Disabled is a healthy consumer-only configuration, not a
                    # live-provider connectivity result. Keep the explicit
                    # false connectivity signal so readiness cannot confuse it
                    # with an activated source.
                    base_report.update(
                        {
                            "status": "disabled",
                            "connectivity_healthy": False,
                        }
                    )
                return configuration_valid, base_report, configuration_errors
            if not configuration_valid:
                return False, base_report, configuration_errors
            try:
                with provider_probe_lock:
                    now = time.monotonic()
                    if provider_probe_cache is not None and provider_probe_cache[0] > now:
                        connectivity = provider_probe_cache[1]
                    else:
                        if external_provider_connectivity_probe is None:
                            connectivity = probe_external_provider_connectivity(
                                validation=provider_validation,
                                correlation_id=correlation_id,
                            )
                        else:
                            connectivity = external_provider_connectivity_probe(
                                validation=provider_validation,
                                correlation_id=correlation_id,
                            )
                        provider_probe_cache = (now + 30.0, connectivity)
            except Exception:
                base_report.update(
                    {
                        "status": "unhealthy",
                        "connectivity_healthy": False,
                        "probe_error": "connectivity_probe_failed",
                    }
                )
                return False, base_report, ("connectivity_probe_failed",)
            try:
                connectivity_report = (
                    connectivity.to_dict()
                    if hasattr(connectivity, "to_dict")
                    else dict(connectivity)
                )
            except Exception:
                base_report.update(
                    {
                        "status": "unhealthy",
                        "connectivity_healthy": False,
                        "probe_error": "connectivity_evidence_invalid",
                    }
                )
                return False, base_report, ("connectivity_evidence_invalid",)
            connectivity_healthy = bool(connectivity_report.get("connectivity_healthy"))
            report = {
                **base_report,
                **connectivity_report,
                "status": "healthy" if connectivity_healthy else "unhealthy",
                "configuration_valid": configuration_valid,
                "connectivity_healthy": connectivity_healthy,
            }
            probe_errors = tuple(
                str(probe.get("reason_code") or "probe_failed")
                for probe in connectivity_report.get("probes", [])
                if isinstance(probe, dict) and not bool(probe.get("connectivity_healthy"))
            )
            return connectivity_healthy, report, probe_errors

        def require_live_external_provider() -> None:
            if not require_live_data:
                return
            provider_ok, provider_report, provider_errors = provider_health()
            if provider_ok and provider_mode == "live":
                return
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The required production external provider is unavailable; "
                "fixture providers are disabled.",
                code="external_provider_unavailable",
                next_action=("Restore an approved live provider configuration, then retry."),
                details=[
                    {
                        "dependency": "external_provider",
                        "provider_mode": provider_mode,
                        "configuration_valid": provider_report["configuration_valid"],
                        "connectivity_healthy": provider_report["connectivity_healthy"],
                        "errors": list(provider_errors),
                    }
                ],
            )

        def production_persistence_blocking_reasons(*, persistence_reachable: bool) -> list[str]:
            reasons: list[str] = []
            if not bundle.is_durable:
                reasons.append("MEMORY_PERSISTENCE")
            elif not production_persistence_supported:
                reasons.append("SQLITE_NOT_PRODUCTION_PERSISTENCE")
            if not persistence_reachable:
                reasons.append("PERSISTENCE_UNREACHABLE")
            if configured_persistence_mode not in {
                "memory",
                "durable",
                "sqlite",
                "postgres",
                "postgresql",
            }:
                reasons.append("UNSUPPORTED_PERSISTENCE_MODE")
            return reasons

        def runtime_modes(
            *,
            provider_report: dict[str, Any],
            persistence_reachable: bool,
        ) -> dict[str, Any]:
            provider_configuration_valid = bool(provider_report["configuration_valid"])
            provider_connectivity_healthy = bool(provider_report["connectivity_healthy"])
            # ``disabled`` is an intentional production state: the internal
            # data platform may serve the application while all third-party
            # connectors remain closed. It is runtime-ready but never live
            # provider-ready, so provider-backed routes still fail closed.
            provider_runtime_ready = (
                (provider_mode == "live" and provider_configuration_valid and provider_connectivity_healthy)
                or (provider_mode == "disabled" and provider_configuration_valid)
            )
            provider_live_ready = (
                provider_mode == "live"
                and provider_configuration_valid
                and provider_connectivity_healthy
            )
            operator_probe = (
                operator_live_repository.probe() if operator_live_repository is not None else None
            )
            operator_repository_ready = bool(operator_probe is not None and operator_probe.ready)
            live_ready = (
                production_persistence_supported
                and persistence_reachable
                and provider_runtime_ready
                and operator_repository_ready
            )
            model_blocking_reasons = (
                ["PRODUCTION_MODEL_BINDINGS_UNVERIFIED"]
                if require_live_data and not production_model_bindings_ready
                else []
            )
            blocking_reasons: list[str] = []
            if require_live_data:
                blocking_reasons.extend(
                    production_persistence_blocking_reasons(
                        persistence_reachable=persistence_reachable
                    )
                )
                if not provider_runtime_ready:
                    blocking_reasons.append("PROVIDER_NOT_LIVE")
                if (
                    provider_mode == "live"
                    and provider_configuration_valid
                    and not provider_connectivity_healthy
                ):
                    blocking_reasons.append("PROVIDER_CONNECTIVITY_UNHEALTHY")
                if not operator_repository_ready:
                    blocking_reasons.append("OPERATOR_LIVE_REPOSITORY_UNAVAILABLE")
                if not active_release_profile["valid"]:
                    blocking_reasons.append("RELEASE_PROFILE_INVALID")
            return {
                "requireLiveData": require_live_data,
                "deploymentMode": active_deployment_mode,
                "releaseProfile": dict(active_release_profile),
                "persistence": {
                    "configuredMode": configured_persistence_mode,
                    "runtimeMode": persistence_mode,
                    "durable": bool(bundle.is_durable),
                    "reachable": persistence_reachable,
                    "production_persistence_supported": (production_persistence_supported),
                },
                "provider": {
                    "mode": provider_mode,
                    "configurationValid": provider_configuration_valid,
                    "connectivityHealthy": provider_report["connectivity_healthy"],
                    "healthy": (
                        provider_runtime_ready
                        if provider_mode in {"live", "disabled"} or require_live_data
                        else provider_configuration_valid
                    ),
                    "live": provider_live_ready,
                    "probeEvidence": provider_report,
                },
                "models": {
                    "mode": model_binding_mode,
                    "productionBindingsReady": production_model_bindings_ready,
                    # Whether Learning Hub reads go through the remote MLflow
                    # registry. Bound-but-unverified is a distinct state from
                    # unbound: the registry is the approved one, it simply has
                    # no verified production versions yet.
                    "learninghubRegistryBound": learninghub_registry is not None,
                    "requiredServices": sorted(required_model_services),
                    "capabilities": production_model_capabilities,
                    "error": production_model_error,
                    "autoSeeded": (not require_live_data and production_model_bindings_ready),
                    "blockingReasons": model_blocking_reasons,
                },
                "data": {
                    "mode": (
                        "live"
                        if require_live_data and live_ready
                        else "unavailable"
                        if require_live_data
                        else "fixture"
                    ),
                    "origin": (
                        operator_live_repository.data_origin
                        if operator_live_repository is not None
                        else None
                        if require_live_data
                        else "r4-seed"
                    ),
                    "operatorRepositoryReady": operator_repository_ready,
                    "operatorRepositoryProbe": (
                        operator_probe.to_dict() if operator_probe is not None else None
                    ),
                    "liveReady": live_ready,
                    "blockingReasons": blocking_reasons,
                },
            }

        class TelemetryMiddleware:
            """Production HTTP telemetry middleware recording api_request_count, api_error_count, and api_latency_ms."""

            pass

        # Built on first request: routers are still being mounted at the time
        # this middleware is declared, so the route table is not complete yet.
        route_resolver_cell: dict[str, RouteTemplateResolver] = {}

        def route_label(path: str) -> str:
            """Bounded ``route`` label: the registered template, never the raw path.

            ODP-SD-11 §5.1 budgets ``route`` cardinality against the route table.
            Emitting ``request.url.path`` instead makes every ``/jobs/<uuid>``
            its own series and exhausts the budget inside one load wave.
            """
            resolver = route_resolver_cell.get("resolver")
            if resolver is None:
                resolver = RouteTemplateResolver(api.routes)
                route_resolver_cell["resolver"] = resolver
            return resolver.resolve(path)

        def emit_telemetry(correlation_id: str, *records: Any) -> None:
            """Run metric emissions so telemetry can never fail a live request.

            Instrumentation is a side channel: a registry-level rejection (bad
            label, cardinality guard, type mismatch) must degrade the metric,
            not the response the caller is waiting on. Each emission is guarded
            independently so one bad signal does not suppress the others.
            """
            for record in records:
                try:
                    record()
                except Exception as exc:
                    try:
                        telemetry.logger.warning(
                            "telemetry_emission_failed",
                            correlation_id=correlation_id,
                            actor="system",
                            resource="telemetry",
                            action="emit",
                            error_code=type(exc).__name__,
                        )
                    except Exception:
                        # The failure report must not become the failure. An
                        # injected telemetry double may carry no logger, and a
                        # custom sink can raise on its own.
                        pass

        @api.middleware("http")
        async def attach_correlation_id(request: Request, call_next: Any) -> Response:
            context = CorrelationContext.from_header(request.headers.get(CORRELATION_ID_HEADER))
            request.state.correlation_id = context.correlation_id

            trace_ctx = TraceContext(
                correlation_id=context.correlation_id,
                actor_id="user",
                request_id=context.correlation_id,
            )

            start_t = time.monotonic()
            route = route_label(request.url.path)

            with telemetry.operation(
                name=f"HTTP {request.method} {route}",
                kind=SpanKind.API,
                context=trace_ctx,
                resource="HTTP",
                action=request.method,
                # Latency is emitted explicitly below, inside emit_telemetry, so
                # it is both contained and counted exactly once per request.
                latency_metric=None,
                # Live request path: a failing sink must not become a 500.
                contain_telemetry_errors=True,
            ) as span:
                if require_live_data and request.url.path not in {
                    "/health",
                    "/healthz",
                    "/liveness",
                    "/openapi.json",
                    "/platform/health",
                    "/platform/version",
                    "/platform/observability",
                    "/api/v1/platform/observability",
                    "/platform/metrics/export",
                    "/api/v1/platform/metrics/export",
                    "/platform/dashboards/provisioned",
                    "/api/v1/platform/dashboards/provisioned",
                    "/readiness",
                    "/docs",
                    "/docs/oauth2-redirect",
                    "/redoc",
                }:
                    db_ok, _ = database_health()
                    blocking_reasons = production_persistence_blocking_reasons(
                        persistence_reachable=db_ok
                    )
                    if blocking_reasons:
                        message = (
                            "Production persistence is unavailable; "
                            "fixture, seed, and in-memory fallback are disabled."
                        )
                        response = JSONResponse(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            content=error_response_body(
                                code="production_runtime_unavailable",
                                message=message,
                                next_action=(
                                    "Restore the required production PostgreSQL "
                                    "persistence, then retry."
                                ),
                                correlation_id=context.correlation_id,
                                details=[
                                    {
                                        "dependency": "persistence",
                                        "blocking_reasons": blocking_reasons,
                                        "deployment_mode": active_deployment_mode,
                                    }
                                ],
                            ),
                        )
                        response.headers[CORRELATION_ID_HEADER] = context.correlation_id
                        span.status = SpanStatus.ERROR
                        span.error_code = "HTTP_503"
                        status_str = "503"
                        count_labels = {"service": "oday-api", "route": route, "status": status_str}
                        latency_labels = {"service": "oday-api", "route": route}
                        rejected_ms = (time.monotonic() - start_t) * 1000.0
                        emit_telemetry(
                            context.correlation_id,
                            lambda: telemetry.metrics.increment(
                                "api_request_count", labels=count_labels
                            ),
                            lambda: telemetry.metrics.increment(
                                "api_error_count", labels=count_labels
                            ),
                            lambda: telemetry.metrics.observe(
                                "api_latency_ms", rejected_ms, labels=latency_labels
                            ),
                        )
                        return response
                response = await call_next(request)
                status_str = str(response.status_code)
                duration_ms = (time.monotonic() - start_t) * 1000.0
                count_labels = {"service": "oday-api", "route": route, "status": status_str}
                latency_labels = {"service": "oday-api", "route": route}
                is_error = response.status_code >= 400
                emissions = [
                    lambda: telemetry.metrics.increment("api_request_count", labels=count_labels),
                    lambda: telemetry.metrics.observe(
                        "api_latency_ms", duration_ms, labels=latency_labels
                    ),
                ]
                if is_error:
                    emissions.append(
                        lambda: telemetry.metrics.increment("api_error_count", labels=count_labels)
                    )
                emit_telemetry(context.correlation_id, *emissions)
                if is_error:
                    span.status = SpanStatus.ERROR
                    span.error_code = f"HTTP_{response.status_code}"
                response.headers[CORRELATION_ID_HEADER] = context.correlation_id
                return response

        @api.get("/liveness", tags=["system"])
        @api.get("/healthz", tags=["system"])
        def healthz() -> dict[str, str]:
            # Cloud Run reserves some paths ending in z. Use /liveness for
            # deployed probes while retaining /healthz for existing callers.
            return {"status": "ok", "service": "oday-api"}

        @api.get("/readiness", tags=["system"])
        def readiness(response: Response) -> dict[str, Any]:
            db_ok, db_details = database_health()
            provider_ok, provider_report, _provider_errors = provider_health()
            modes = runtime_modes(
                provider_report=provider_report,
                persistence_reachable=db_ok,
            )
            persistence_ok = db_ok and (
                not require_live_data
                or bool(modes["persistence"]["production_persistence_supported"])
            )
            provider_ready = provider_ok and (
                not require_live_data
                or bool(modes["provider"]["live"])
                or (
                    provider_mode == "disabled"
                    and bool(modes["provider"]["healthy"])
                )
            )
            live_gate_ok = not require_live_data or bool(modes["data"]["liveReady"])
            profile_ok = bool(active_release_profile["valid"])
            overall_ok = persistence_ok and provider_ready and live_gate_ok and profile_ok
            if require_live_data and not modes["persistence"]["production_persistence_supported"]:
                db_details = (
                    f"unsupported for production live data: runtime mode {persistence_mode}"
                )
            details = {
                "database": db_details,
                "external_providers": provider_report,
                **modes,
            }

            if not overall_ok:
                response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
                return {
                    "status": "unhealthy",
                    "service": "oday-api",
                    "data_mode": modes["data"]["mode"],
                    "details": details,
                }
            return {
                "status": "ok",
                "service": "oday-api",
                "data_mode": modes["data"]["mode"],
                "details": details,
            }

        @api.get("/health", tags=["platform"])
        @api.get("/platform/health", tags=["platform"])
        def health(request: Request, response: Response) -> dict[str, Any]:
            # Detailed health: check database, job queue, and external providers
            db_ok, db_details = database_health()
            provider_ok, provider_report, _provider_errors = provider_health(
                correlation_id=request.state.correlation_id
            )

            queue_ok = True
            if bundle.mode == "postgresql":
                queue_details = "healthy (durable postgresql job queue)"
            elif bundle.mode == "durable":
                queue_details = "healthy (durable sqlite job queue)"
            else:
                queue_details = "healthy (in-memory job queue)"
            try:
                if bundle.is_durable:
                    bundle.engine.query("SELECT COUNT(*) FROM durable_jobs")
            except Exception as exc:
                queue_ok = False
                queue_details = f"unhealthy: {exc}"

            modes = runtime_modes(
                provider_report=provider_report,
                persistence_reachable=db_ok,
            )
            persistence_ok = db_ok and (
                not require_live_data
                or bool(modes["persistence"]["production_persistence_supported"])
            )
            provider_ready = provider_ok and (
                not require_live_data
                or bool(modes["provider"]["live"])
                or (
                    provider_mode == "disabled"
                    and bool(modes["provider"]["healthy"])
                )
            )
            live_gate_ok = not require_live_data or bool(modes["data"]["liveReady"])
            if require_live_data and not modes["persistence"]["production_persistence_supported"]:
                db_details = (
                    f"unsupported for production live data: runtime mode {persistence_mode}"
                )
            overall_ok = (
                persistence_ok
                and provider_ready
                and queue_ok
                and live_gate_ok
                and bool(active_release_profile["valid"])
            )
            if not overall_ok:
                response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

            return {
                "status": "ok" if overall_ok else "unhealthy",
                "service": "oday-api",
                "version": API_VERSION,
                "time": datetime.now(UTC).isoformat(),
                "correlation_id": request.state.correlation_id,
                "data_mode": modes["data"]["mode"],
                "dependencies": {
                    "database": db_details,
                    "job_queue": queue_details,
                    "external_providers": provider_report,
                },
                "modes": modes,
            }

        @api.get("/platform/version", tags=["platform"])
        def platform_version(request: Request) -> dict[str, str]:
            return release_version_payload(correlation_id=request.state.correlation_id)

        platform_observability_router = APIRouter()

        @platform_observability_router.get("/platform/release-identity", tags=["platform"])
        def platform_release_identity(request: Request) -> dict[str, Any]:
            # Local, server-owned deployment metadata only. Never call
            # readiness/provider/model probes at this admission boundary.
            return {
                **release_version_payload(correlation_id=request.state.correlation_id),
                "release_profile": active_release_profile["name"],
                "release_profile_valid": active_release_profile["valid"],
                "manifest_digest": active_release_manifest_digest,
            }

        @platform_observability_router.get("/platform/observability", tags=["platform"])
        @platform_observability_router.get("/platform/metrics/export", tags=["platform"])
        def platform_metrics_export(request: Request) -> dict[str, Any]:
            from shared.observability import ProductionMetricsExporter, default_registry

            sha = release_sha_from_environment()
            if require_live_data and (not sha or sha.strip() == "local"):
                raise ApiError(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Production metrics export requires an exact full 40-character release SHA in environment. Fail-closed gate enforced.",
                    code="invalid_release_sha",
                )
            try:
                exporter = ProductionMetricsExporter(release_sha=sha, registry=default_registry())
                return exporter.export_metrics()
            except ValueError as exc:
                raise ApiError(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    f"Production metrics export failed-closed: {exc}",
                    code="invalid_release_sha",
                ) from exc

        @platform_observability_router.get("/platform/dashboards/provisioned", tags=["platform"])
        def platform_dashboards_provisioned(request: Request) -> dict[str, Any]:
            from shared.observability import render_dashboard_provisioning

            sha = release_sha_from_environment()
            if require_live_data and (not sha or sha.strip() == "local"):
                raise ApiError(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Production dashboard provisioning requires an exact full 40-character release SHA in environment. Fail-closed gate enforced.",
                    code="invalid_release_sha",
                )
            try:
                return render_dashboard_provisioning(release_sha=sha)
            except ValueError as exc:
                raise ApiError(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    f"Production dashboard provisioning failed-closed: {exc}",
                    code="invalid_release_sha",
                ) from exc

        mount_versioned(api, platform_observability_router)

        # Jobs and audit-event reads are product operations, so they are
        # versioned like every domain router rather than declared inline on the
        # app (ODP-PGAP-API-001). The health/version probes above stay
        # unversioned on purpose: they are wired into deploy manifests and load
        # balancers that must not be asked to learn a version prefix.
        platform_router = APIRouter()

        def forecast_job_tenant(request: Request, *, action: str) -> str:
            from apps.api.oday_api.security.dependencies import principal_from_headers
            from shared.auth import Action, rbac_allows

            principal = principal_from_headers(request.headers)
            if not principal.authenticated:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={
                        "code": "AUTHENTICATION_REQUIRED",
                        "message": "Forecast jobs require an authenticated principal",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )
            required_action = Action.EXECUTE if action == "execute" else Action.VIEW
            if not rbac_allows(principal, "forecastops", required_action):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "FORECAST_EXECUTE_FORBIDDEN",
                        "message": "Principal cannot access ForecastOps jobs",
                    },
                )
            active_tenant_id = str(principal.tenant_id or "").strip()
            if not active_tenant_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "TENANT_SCOPE_REQUIRED",
                        "message": "Forecast jobs require an authenticated tenant scope",
                    },
                )
            return active_tenant_id

        def external_fetch_job_tenant(request: Request) -> str:
            """Resolve the tenant that owns an ``external-fetch`` enqueue.

            Canonical ingestion is persisted into a *renamed*, tenant-scoped
            collection, so whatever tenant rides on the job payload decides
            which partition the worker writes to. Trusting the caller for that
            value let any ``integration:create`` principal direct canonical
            ingestion into a partition it cannot read back, and the live E2E
            gate was the first caller to trip over it: its probes enqueued
            under the deployment's placeholder tenant, the worker persisted
            there and reported success, and the gate's readback -- scoped to
            the smoke principal's own tenant -- reported ``runs=0`` seconds
            later (ODP-P10-LIVE-EXTDATA-DIAG-001 §3). The authenticated
            principal is now the only source of the ingestion tenant, which is
            the same rule ``forecast`` already follows.
            """
            from apps.api.oday_api.security.dependencies import principal_from_headers
            from shared.auth import Action, rbac_allows

            principal = principal_from_headers(request.headers)
            if not principal.authenticated:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={
                        "code": "AUTHENTICATION_REQUIRED",
                        "message": "External fetch jobs require an authenticated principal",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if not rbac_allows(principal, "integration", Action.CREATE):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "EXTERNAL_FETCH_CREATE_FORBIDDEN",
                        "message": "Principal cannot enqueue external-data ingestion jobs",
                    },
                )
            active_tenant_id = str(principal.tenant_id or "").strip()
            if not active_tenant_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "TENANT_SCOPE_REQUIRED",
                        "message": "External fetch jobs require an authenticated tenant scope",
                    },
                )
            return active_tenant_id

        def batch_intake_job_tenant(request: Request, *, action: str) -> str:
            from apps.api.oday_api.security.dependencies import principal_from_headers
            from shared.auth import Action, rbac_allows

            principal = principal_from_headers(request.headers)
            if not principal.authenticated:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail={
                        "code": "AUTHENTICATION_REQUIRED",
                        "message": "Batch intake jobs require an authenticated principal",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )
            required_action = (
                Action.EXECUTE
                if action == "execute"
                else (Action.CREATE if action == "create" else Action.VIEW)
            )
            if not rbac_allows(principal, "listing", required_action):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "BATCH_INTAKE_FORBIDDEN",
                        "message": "Principal cannot access batch intake jobs",
                    },
                )
            active_tenant_id = str(principal.tenant_id or "").strip()
            if not active_tenant_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "TENANT_SCOPE_REQUIRED",
                        "message": "Batch intake jobs require an authenticated tenant scope",
                    },
                )
            return active_tenant_id

        def _normalize_batch_item_scope(
            raw_item: dict[str, Any], item_id: str
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            """Normalize scope aliases on a batch item and reject conflicting values.

            Returns (normalized_item, collection_scope).
            """
            normalized = dict(raw_item)
            axis_pairs = (
                ("heatZoneId", "heat_zone_id"),
                ("regionId", "region_id"),
                ("brandId", "brand_id"),
                ("assignedAreaId", "assigned_area_id"),
            )
            scope: dict[str, Any] = {}
            for camel_key, snake_key in axis_pairs:
                has_camel = camel_key in raw_item and raw_item[camel_key] is not None
                has_snake = snake_key in raw_item and raw_item[snake_key] is not None
                val_camel = (
                    str(raw_item[camel_key]).strip()
                    if has_camel and str(raw_item[camel_key]).strip()
                    else None
                )
                val_snake = (
                    str(raw_item[snake_key]).strip()
                    if has_snake and str(raw_item[snake_key]).strip()
                    else None
                )

                if val_camel is not None and val_snake is not None and val_camel != val_snake:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail={
                            "code": "CONFLICTING_SCOPE_ALIAS",
                            "message": (
                                f"Conflicting values for {camel_key} ('{val_camel}') and "
                                f"{snake_key} ('{val_snake}') in item '{item_id}'"
                            ),
                        },
                    )
                authoritative = val_camel if val_camel is not None else val_snake
                normalized[camel_key] = authoritative
                normalized[snake_key] = authoritative
                scope[camel_key] = authoritative
            return normalized, scope

        @platform_router.post("/jobs", status_code=status.HTTP_202_ACCEPTED, tags=["jobs"])
        def enqueue_job(
            body: JobCreatePayload,
            request: Request,
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ) -> dict[str, Any]:
            from apps.api.oday_api.security.dependencies import principal_from_headers

            try:
                return _enqueue_job_response(body, request, idempotency_key)
            except HTTPException as exc:
                principal = principal_from_headers(request.headers)
                audit_log.record(
                    AuditEvent(
                        event_type="job.enqueue",
                        actor=principal.subject_id or "anonymous",
                        action="enqueue",
                        resource=f"job/{body.job_type}",
                        outcome="denied",
                        correlation_id=request.state.correlation_id,
                        metadata={"status_code": exc.status_code, "tenant_id": principal.tenant_id},
                    )
                )
                raise

        def _enqueue_job_response(
            body: JobCreatePayload, request: Request, idempotency_key: str | None,
        ) -> dict[str, Any]:
            from apps.api.oday_api.security.dependencies import principal_from_headers
            from modules.listing.application.intake_authorization import authorize_intake_action
            from modules.listing.application.intake_score_delivery import INTAKE_SITESCORE_JOB_TYPE
            from modules.listing.application.saved_search import LISTING_SEARCH_RECEIPT_SERVICE
            from modules.opsboard.application.area_planning_draft_owner import (
                AREA_PLANNING_DRAFT_RECEIPT_SERVICE,
            )
            from modules.sitescore.application.score_delivery import SITESCORE_EXECUTION_JOB_TYPE
            from shared.infrastructure.persistence.listing_search_delivery import (
                JOB_TYPE as LISTING_SEARCH_JOB_TYPE,
            )
            if body.job_type == AREA_PLANNING_DRAFT_RECEIPT_SERVICE + ".command-receipt":
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                    {"code": "JOB_TYPE_NOT_SUPPORTED", "message": "Area planning commands require their authorized owner"})
            if body.job_type in {LISTING_SEARCH_JOB_TYPE, LISTING_SEARCH_RECEIPT_SERVICE + ".command-receipt"}:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                    {"code": "JOB_TYPE_NOT_SUPPORTED", "message": "Listing search jobs require committed receipt/search events"})
            if (body.idempotency_key or idempotency_key or "").startswith((
                "listing-search-internal:", "command:v1:" + LISTING_SEARCH_RECEIPT_SERVICE + ":",
                "command:v1:" + AREA_PLANNING_DRAFT_RECEIPT_SERVICE + ":",
            )):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                    {"code": "RESERVED_IDEMPOTENCY_NAMESPACE"})
            if body.job_type in {INTAKE_SITESCORE_JOB_TYPE, SITESCORE_EXECUTION_JOB_TYPE}:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    {"code": "JOB_TYPE_NOT_SUPPORTED", "message": "Score jobs require an independently reviewed promotion"},
                )
            payload = body.payload
            idempotency_tenant_id: str | None = None
            idempotency_scope = ""
            if body.job_type == "forecast":
                active_tenant_id = forecast_job_tenant(request, action="execute")
                supplied_tenant_id = str(payload.get("tenant_id") or "").strip()
                if supplied_tenant_id and supplied_tenant_id != active_tenant_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "TENANT_SCOPE_MISMATCH",
                            "message": (
                                "Forecast job tenant does not match the authenticated tenant scope"
                            ),
                        },
                    )
                payload = {**payload, "tenant_id": active_tenant_id}
                idempotency_tenant_id = active_tenant_id
                idempotency_scope = "forecast:v1"
            elif body.job_type == "external-fetch":
                active_tenant_id = external_fetch_job_tenant(request)
                supplied_tenant_id = str(payload.get("tenant_id") or "").strip()
                if supplied_tenant_id and supplied_tenant_id != active_tenant_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "TENANT_SCOPE_MISMATCH",
                            "message": (
                                "External fetch job tenant does not match the "
                                "authenticated tenant scope"
                            ),
                        },
                    )
                payload = {**payload, "tenant_id": active_tenant_id}
                idempotency_tenant_id = active_tenant_id
                idempotency_scope = "external-fetch:v1"
            elif body.job_type == "batch-listing-intake":
                active_tenant_id = batch_intake_job_tenant(request, action="create")
                supplied_tenant_id = str(payload.get("tenant_id") or "").strip()
                if supplied_tenant_id and supplied_tenant_id != active_tenant_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "TENANT_SCOPE_MISMATCH",
                            "message": (
                                "Batch intake job tenant does not match the "
                                "authenticated tenant scope"
                            ),
                        },
                    )
                # Strip server-owned receipt/summary/state fields from payload
                payload = {
                    k: v
                    for k, v in payload.items()
                    if k not in ("receipt", "summary", "delivery_state", "status", "_retry_count", "execution_mode")
                }
                raw_items = payload.get("items") if payload.get("items") is not None else payload.get("rows")
                principal = principal_from_headers(request.headers)
                normalized_items: list[dict[str, Any]] = []
                if raw_items is not None and not isinstance(raw_items, list):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail={
                            "code": "INVALID_BATCH_ITEMS",
                            "message": "Batch items must be a list of objects",
                        },
                    )
                if isinstance(raw_items, list):
                    seen_ids: set[str] = set()
                    for idx, raw_item in enumerate(raw_items):
                        if not isinstance(raw_item, dict):
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail={
                                    "code": "INVALID_BATCH_ITEMS",
                                    "message": f"Batch item at index {idx} must be an object",
                                },
                            )
                        item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
                        if not item_id or item_id in seen_ids:
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail={
                                    "code": "DUPLICATE_ITEM_ID",
                                    "message": f"Duplicate item_id '{item_id}' in batch items",
                                },
                            )
                        seen_ids.add(item_id)
                        norm_item, item_scope = _normalize_batch_item_scope(raw_item, item_id)
                        authorize_intake_action(
                            principal,
                            "submit_csv",
                            collection_scope=item_scope,
                            tenant_id=active_tenant_id,
                            correlation_id=getattr(request.state, "correlation_id", None),
                        )
                        normalized_items.append(norm_item)
                    if "items" in payload or "rows" not in payload:
                        payload["items"] = normalized_items
                    else:
                        payload["rows"] = normalized_items
                actor_role_val = "expansion_user"
                if principal.roles:
                    first_r = next(iter(principal.roles))
                    actor_role_val = getattr(first_r, "value", str(first_r))
                actor_name_val = (
                    getattr(principal, "name", None)
                    or (principal.attributes.get("name") if hasattr(principal, "attributes") and isinstance(principal.attributes, dict) else None)
                    or principal.subject_id
                )
                payload = {
                    **payload,
                    "execution_mode": "atomic",
                    "tenant_id": active_tenant_id,
                    "submitter": principal.subject_id,
                    "actor_name": actor_name_val,
                    "actor_role_id": actor_role_val,
                }
                idempotency_tenant_id = active_tenant_id
                idempotency_scope = "batch-listing-intake:v1"

            effective_idempotency_key = body.idempotency_key or idempotency_key
            queue_idempotency_key = effective_idempotency_key
            if effective_idempotency_key and idempotency_tenant_id is not None:
                # Length-prefix both components: tenant/key delimiters cannot
                # alias another tenant's namespace. Preserve a genuine v1
                # replay only after checking the actual legacy record's scope.
                legacy_key = f"{idempotency_scope}:{idempotency_tenant_id}:{effective_idempotency_key}"
                legacy_job = job_queue.get_by_idempotency_key(legacy_key)
                queue_idempotency_key = (
                    f"{idempotency_scope.removesuffix(':v1')}:v2:"
                    f"{len(idempotency_tenant_id)}:{idempotency_tenant_id}:"
                    f"{len(effective_idempotency_key)}:{effective_idempotency_key}"
                )
                if (
                    legacy_job is not None
                    and legacy_job.job_type == body.job_type
                    and legacy_job.payload.get("tenant_id") == idempotency_tenant_id
                ):
                    queue_idempotency_key = legacy_key
            elif effective_idempotency_key and effective_idempotency_key.startswith(
                tuple(f"{scope}:{version}:" for scope in ("forecast", "external-fetch", "batch-listing-intake") for version in ("v1", "v2"))
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={"code": "RESERVED_IDEMPOTENCY_NAMESPACE"},
                )
            job_request = JobRequest(
                job_type=body.job_type, payload=payload,
                idempotency_key=queue_idempotency_key,
            )
            # Never commit new work which this request cannot read. The
            # post-enqueue check below still authorizes the actual replay.
            _authorize_job_access(job_request, request)
            job, created = job_queue.enqueue(
                job_request, correlation_id=request.state.correlation_id,
            )
            # Enqueue may return an existing record. Authorize that actual
            # record exactly as GET does, including ownership and field masks.
            response_job = _authorized_job_response(job, request)
            if job.job_type != body.job_type:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "IDEMPOTENCY_JOB_TYPE_MISMATCH"},
                )
            audit_event = audit_log.record(
                AuditEvent(
                    event_type="job.enqueue",
                    actor="system",
                    action="enqueue",
                    resource=f"job/{job.job_type}",
                    outcome="accepted" if created else "idempotent_replay",
                    correlation_id=request.state.correlation_id,
                    job_id=job.job_id,
                    metadata={
                        "idempotency_key": effective_idempotency_key,
                        "created": created,
                        "tenant_id": principal_from_headers(request.headers).tenant_id,
                    },
                )
            )
            return {
                "job_id": job.job_id,
                "status": job.status.value,
                "correlation_id": job.correlation_id,
                "idempotency_key": effective_idempotency_key,
                "job": response_job,
                "created": created,
                "audit_event_id": audit_event.event_id,
            }

        def _authorize_job_access(
            job: Any, request: Request, *, intake_action: str = "view",
        ) -> dict[str, Any] | None:
            from apps.api.oday_api.security.dependencies import principal_from_headers
            from modules.listing.application.intake_score_delivery import INTAKE_SITESCORE_JOB_TYPE
            from modules.listing.application.saved_search import LISTING_SEARCH_RECEIPT_SERVICE
            from modules.opsboard.application.area_planning_draft_owner import (
                AREA_PLANNING_DRAFT_RECEIPT_SERVICE,
            )
            from modules.sitescore.application.score_delivery import SITESCORE_EXECUTION_JOB_TYPE
            from shared.infrastructure.persistence.listing_search_delivery import (
                JOB_TYPE as LISTING_SEARCH_JOB_TYPE,
            )

            # These private delivery records have no public job read surface.
            # Their saved-search owner rechecks the current subject and scope.
            if job.job_type in {LISTING_SEARCH_JOB_TYPE, LISTING_SEARCH_RECEIPT_SERVICE + ".command-receipt",
                                AREA_PLANNING_DRAFT_RECEIPT_SERVICE + ".command-receipt"}:
                if not principal_from_headers(request.headers).authenticated:
                    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "AUTHENTICATION_REQUIRED")
                raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")

            job_tenant = str(job.payload.get("tenant_id") or "").strip()
            if job.job_type == "forecast":
                active_tenant_id = forecast_job_tenant(request, action="view")
                if not job_tenant:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "JOB_TENANT_SCOPE_MISSING",
                            "message": "Forecast job receipt has no tenant ownership scope",
                        },
                    )
                if job_tenant != active_tenant_id:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="job not found",
                    )
            elif job.job_type == SITESCORE_EXECUTION_JOB_TYPE:
                from apps.api.app.routes.operator_modules.network_scoring import (
                    execution_http_error,
                )
                principal = principal_from_headers(request.headers)
                if not principal.authenticated:
                    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "AUTHENTICATION_REQUIRED")
                if not principal.tenant_id or job_tenant != principal.tenant_id:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                try:
                    service = bundle.score_execution_service(model_runtime=model_runtime)
                    owner = service.repository
                    with bundle.engine.lock:
                        owner._tenant(principal.tenant_id)
                        row = owner._row(job.job_id, principal.tenant_id)
                        if row is None or not row["payload"].get("execution_request_id"):
                            raise HTTPException(404, "job not found")
                        receipt = service.get(row["payload"]["execution_request_id"], principal=principal)
                        if receipt is None or receipt["jobId"] != job.job_id or receipt["candidateSiteId"] != row["payload"]["candidate_site_id"]:
                            raise HTTPException(404, "job not found")
                        return receipt
                except HTTPException:
                    raise
                except Exception as exc:
                    raise execution_http_error(exc) from exc
            elif job.job_type == INTAKE_SITESCORE_JOB_TYPE:
                from modules.listing.application.intake_authorization import authorize_intake_action
                from modules.listing.application.intake_score_delivery import (
                    IntakeScoreJobRepository,
                )
                from shared.infrastructure.persistence.operator_intake_workflow import (
                    project_operator_intake,
                )

                principal = principal_from_headers(request.headers)
                if not principal.authenticated:
                    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "AUTHENTICATION_REQUIRED")
                active_tenant_id = str(principal.tenant_id or "").strip()
                if not active_tenant_id or job_tenant != active_tenant_id:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                store = getattr(request.app.state, "assisted_intake_store", None)
                if store is None or getattr(store, "_engine", None) is not getattr(bundle, "engine", None):
                    raise HTTPException(503, "SCORE_DELIVERY_UNAVAILABLE")
                store.refresh(active_tenant_id)
                from apps.api.app.routes.listings import _raise_score_delivery_http_error

                try:
                    score_repository = IntakeScoreJobRepository(bundle)
                    score_job = score_repository.get_job(job.job_id, active_tenant_id)
                except Exception as exc:
                    _raise_score_delivery_http_error(exc)
                    raise
                if score_job is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                from shared.infrastructure.persistence.assisted_listing_intake import (
                    _STATE_COLLECTIONS,
                )

                with store.transaction():
                    bundle.engine.query_one(
                        "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                        (f"operator-intake-submission:{active_tenant_id}",),
                    )
                    for name, key in (("intakes", "intake_id"), ("promotions", "promotion_decision_id")):
                        store._read_locked(_STATE_COLLECTIONS[name], f"{active_tenant_id}:{score_job[key]}")
                    store.refresh(active_tenant_id)
                    try:
                        score_job = score_repository.get_job(job.job_id, active_tenant_id)
                    except Exception as exc:
                        _raise_score_delivery_http_error(exc)
                        raise
                    if score_job is None:
                        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                    intake = store.intakes.get(score_job.get("intake_id"))
                    promotion = store.promotions.get(score_job.get("promotion_decision_id"))
                    if (not isinstance(intake, dict) or not isinstance(promotion, dict)
                            or intake.get("scope", {}).get("tenant_id") != active_tenant_id
                            or intake.get("intake_id") != score_job.get("intake_id")
                            or promotion.get("promotion_decision_id") != score_job.get("promotion_decision_id")
                            or promotion.get("tenant_id") != active_tenant_id
                            or promotion.get("intake_id") != score_job.get("intake_id")
                            or promotion.get("site_score_job_id") != job.job_id
                            or not score_job.get("candidate_site_id")
                            or promotion.get("candidate_site_id") != score_job.get("candidate_site_id")):
                        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                    projection = project_operator_intake(intake, store.assignments, store.slas)
                    authorize_intake_action(
                        principal, "view",
                        resource={**projection, "scope": intake["scope"], "submitter": intake.get("submitted_by")},
                        audit_log=audit_log, correlation_id=request.state.correlation_id,
                    )
                    return score_job

            elif job.job_type == "assisted-listing-intake":
                active_tenant_id = batch_intake_job_tenant(request, action="view")
                if not job_tenant or job_tenant != active_tenant_id:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                from modules.listing.application.intake_authorization import authorize_intake_action
                from shared.infrastructure.persistence.operator_intake_workflow import (
                    project_operator_intake,
                )

                store = getattr(request.app.state, "assisted_intake_store", None)
                if store is None:
                    raise HTTPException(503, "INTAKE_WORKFLOW_STORE_UNAVAILABLE")
                store.refresh(active_tenant_id)
                intake_id = job.payload.get("intake_id")
                canonical = store.intakes.get(intake_id) if isinstance(intake_id, str) else None
                if (not isinstance(canonical, dict)
                        or canonical.get("scope", {}).get("tenant_id") != active_tenant_id):
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                # Payload IDs select the record; only canonical ownership and
                # complete scope authorize access. Require the reverse binding.
                intake = project_operator_intake(canonical, store.assignments, store.slas)
                if intake.get("jobId") != job.job_id:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
                resource = {**intake, "scope": canonical.get("scope"),
                            "submitter": canonical.get("submitted_by")}
                action = (
                    "reopen_quarantine"
                    if intake_action == "reopen_failed" and intake.get("stage") == "QUARANTINED"
                    else intake_action
                )
                authorize_intake_action(
                    principal_from_headers(request.headers), action, resource=resource,
                    audit_log=audit_log, correlation_id=request.state.correlation_id,
                )
                return intake
            elif job.job_type == "batch-listing-intake":
                active_tenant_id = batch_intake_job_tenant(request, action="view")
                if not job_tenant or job_tenant != active_tenant_id:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="job not found",
                    )
                principal = principal_from_headers(request.headers)
                from modules.listing.application.intake_authorization import authorize_intake_action
                from shared.auth import Role

                is_manager = principal.has_role(Role.SITE_REVIEWER, Role.EXECUTIVE, Role.DATA_OWNER)
                is_staff = (
                    principal.has_role(Role.EXPANSION_USER)
                    or any(r in ("expansion_user", "expansion-user", "expansionStaff", "expansion-staff") for r in [r.value for r in principal.roles])
                ) and not is_manager

                if is_staff:
                    submitter = job.payload.get("submitter") or job.payload.get("owner")
                    if submitter and submitter != principal.subject_id:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="OWNERSHIP_REQUIRED",
                        )

                raw_items = job.payload.get("items") or job.payload.get("rows") or []
                if isinstance(raw_items, list):
                    for idx, raw_item in enumerate(raw_items):
                        if isinstance(raw_item, dict):
                            item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
                            _, item_scope = _normalize_batch_item_scope(raw_item, item_id)
                            authorize_intake_action(
                                principal,
                                "view",
                                collection_scope=item_scope,
                                tenant_id=active_tenant_id,
                            )
            elif job_tenant:
                principal = principal_from_headers(request.headers)
                if not principal.authenticated:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail={
                            "code": "AUTHENTICATION_REQUIRED",
                            "message": "Authentication required to read jobs",
                        },
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                active_tenant_id = str(principal.tenant_id or "").strip()
                if not active_tenant_id or job_tenant != active_tenant_id:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="job not found",
                    )

        def _authorized_job_response(job: Any, request: Request) -> dict[str, Any]:
            from apps.api.oday_api.security.dependencies import principal_from_headers
            from modules.listing.application.intake_score_delivery import INTAKE_SITESCORE_JOB_TYPE
            from modules.sitescore.application.score_delivery import SITESCORE_EXECUTION_JOB_TYPE

            authorized_resource = _authorize_job_access(job, request)
            if job.job_type == SITESCORE_EXECUTION_JOB_TYPE:
                return authorized_resource
            if job.job_type == INTAKE_SITESCORE_JOB_TYPE:
                from apps.api.app.routes.listings import JobReceipt, _job_receipt_payload

                # Raw inference inputs and delivery tokens are not a public
                # job receipt, even for a caller allowed to view the parent.
                return JobReceipt(**_job_receipt_payload(authorized_resource)).model_dump(mode="json", exclude_none=True)
            res = job.to_dict()
            if "summary" in job.payload and "summary" not in res:
                res["summary"] = job.payload["summary"]
            if job.job_type in ("batch-listing-intake", "assisted-listing-intake"):
                from modules.listing.application.intake_authorization import mask_batch_intake_job

                res = mask_batch_intake_job(principal_from_headers(request.headers), res)
            return res

        def _get_job_response(job_id: str, request: Request) -> dict[str, Any]:
            job = job_queue.get(job_id)
            if job is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
            return _authorized_job_response(job, request)

        @platform_router.get("/jobs/{job_id}", tags=["jobs"])
        def get_job(job_id: str, request: Request) -> dict[str, Any]:
            return _get_job_response(job_id, request)

        def _retry_job_response(
            job_id: str,
            body: JobRetryPayload | None,
            request: Request,
        ) -> dict[str, Any]:
            from apps.api.oday_api.security.dependencies import principal_from_headers
            from modules.listing.application.intake_score_delivery import INTAKE_SITESCORE_JOB_TYPE
            from modules.sitescore.application.score_delivery import SITESCORE_EXECUTION_JOB_TYPE
            from shared.auth import Action, rbac_allows
            from shared.infrastructure.persistence.job_queue import JobFenceRejectedError

            job = job_queue.get(job_id)
            if job is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="job not found")
            from modules.listing.application.saved_search import LISTING_SEARCH_RECEIPT_SERVICE
            from modules.opsboard.application.area_planning_draft_owner import (
                AREA_PLANNING_DRAFT_RECEIPT_SERVICE,
            )
            from shared.infrastructure.persistence.listing_search_delivery import (
                JOB_TYPE as LISTING_SEARCH_JOB_TYPE,
            )
            if job.job_type in {LISTING_SEARCH_JOB_TYPE, LISTING_SEARCH_RECEIPT_SERVICE + ".command-receipt",
                                AREA_PLANNING_DRAFT_RECEIPT_SERVICE + ".command-receipt"}:
                _authorize_job_access(job, request)
            if job.job_type in {INTAKE_SITESCORE_JOB_TYPE, SITESCORE_EXECUTION_JOB_TYPE}:
                _authorize_job_access(job, request)
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    {"code": "JOB_TYPE_NOT_SUPPORTED", "message": "Use the versioned score checkpoint retry command"},
                )

            # 1. Auth & Tenant Isolation & RBAC
            job_tenant = str(job.payload.get("tenant_id") or "").strip()
            if job.job_type in ("batch-listing-intake", "assisted-listing-intake"):
                principal = principal_from_headers(request.headers)
                if not principal.authenticated:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail={
                            "code": "AUTHENTICATION_REQUIRED",
                            "message": "Authentication required to retry jobs",
                        },
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                if not rbac_allows(principal, "listing", Action.EXECUTE) and not rbac_allows(principal, "listing", Action.CREATE):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={"code": "BATCH_INTAKE_RETRY_FORBIDDEN", "message": "Principal cannot retry listing jobs"},
                    )
                active_tenant_id = str(principal.tenant_id or "").strip()
                if not active_tenant_id or not job_tenant or job_tenant != active_tenant_id:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="job not found",
                    )
                if job.job_type == "assisted-listing-intake":
                    from modules.listing.application.intake_workflow_bootstrap import (
                        IntakeWorkflowUnavailable,
                    )
                    from modules.opsboard.application.network_listings import (
                        NetworkListingConflict,
                        NetworkListingNotFound,
                        NetworkListingPolicyError,
                        NetworkListingService,
                    )
                    from modules.opsboard.application.operator_actor import operator_actor
                    from shared.infrastructure.persistence.assisted_listing_intake import (
                        AssistedIntakePersistenceConflict,
                    )
                    from shared.infrastructure.persistence.operator_intake_workflow import (
                        OperatorIntakeWorkflowRepository,
                    )

                    intake = _authorize_job_access(job, request, intake_action="reopen_failed")
                    assert intake is not None
                    # Both established scopes select the sole failed retryable
                    # item. The shared command enforces its failure policy.
                    retry_scope = (body.retry_scope if body else "FAILED_ONLY") or "FAILED_ONLY"
                    if retry_scope not in ("FAILED_ONLY", "FAILED_RETRYABLE_ONLY"):
                        raise HTTPException(422, f"Invalid retry_scope: {retry_scope}")
                    legacy_factory = getattr(bundle, "operator_intake_repository_for_tenant", None)
                    legacy = legacy_factory(active_tenant_id) if callable(legacy_factory) else None
                    store = getattr(request.app.state, "assisted_intake_store", None)
                    if legacy is None or store is None:
                        raise HTTPException(503, "INTAKE_WORKFLOW_STORE_UNAVAILABLE")
                    policy = (
                        assisted_intake_workflow_policy
                        if assisted_intake_workflow_policy is not None
                        else getattr(bundle, "assisted_intake_workflow_policy", None)
                    )
                    def authorize_retry(current: dict[str, Any]) -> None:
                        from modules.listing.application.intake_authorization import (
                            authorize_intake_action,
                        )

                        if current.get("id") != intake["id"] or current.get("jobId") != job_id:
                            raise HTTPException(404, "job not found")
                        resource = {**current, "submitter": current.get("submittedBy"),
                                    "owner": current.get("ownerSubjectId")}
                        authorize_intake_action(
                            principal,
                            "reopen_quarantine" if current.get("stage") == "QUARANTINED" else "reopen_failed",
                            resource=resource, audit_log=audit_log,
                            correlation_id=request.state.correlation_id,
                        )

                    try:
                        actor = operator_actor(principal)
                        repository = OperatorIntakeWorkflowRepository(store, legacy, active_tenant_id, policy)
                        service = NetworkListingService(
                            intake_repository=repository, seed_fixtures=False, tenant_id=active_tenant_id,
                        )
                        result = service.retry_intake(
                            intake_id=intake["id"], actor_role_id=actor.role_id,
                            actor_name=actor.subject_id, tenant_id=actor.tenant_id,
                            correlation_id=request.state.correlation_id,
                            idempotency_key=request.headers.get("Idempotency-Key"), job_queue=job_queue,
                            authorize_existing=authorize_retry,
                        )
                    except IntakeWorkflowUnavailable as exc:
                        raise HTTPException(503, "INTAKE_WORKFLOW_POLICY_UNAVAILABLE") from exc
                    except PermissionError as exc:
                        raise HTTPException(403, str(exc)) from exc
                    except NetworkListingNotFound as exc:
                        raise HTTPException(404, str(exc)) from exc
                    except (NetworkListingConflict, AssistedIntakePersistenceConflict, JobFenceRejectedError) as exc:
                        raise HTTPException(409, str(exc)) from exc
                    except NetworkListingPolicyError as exc:
                        raise HTTPException(422, str(exc)) from exc
                    return {
                        "job_id": result["jobId"], "status": "queued",
                        "retry_scope": retry_scope, "retried_items_count": 1,
                    }
                from modules.listing.application.intake_authorization import authorize_intake_action
                from shared.auth import Role

                is_manager = principal.has_role(Role.SITE_REVIEWER, Role.EXECUTIVE, Role.DATA_OWNER)
                is_staff = (
                    principal.has_role(Role.EXPANSION_USER)
                    or any(r in ("expansion_user", "expansion-user", "expansionStaff", "expansion-staff") for r in [r.value for r in principal.roles])
                ) and not is_manager

                if is_staff:
                    submitter = job.payload.get("submitter") or job.payload.get("owner")
                    if submitter and submitter != principal.subject_id:
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="OWNERSHIP_REQUIRED",
                        )

                raw_items = job.payload.get("items") if job.payload.get("items") is not None else job.payload.get("rows")
                if raw_items is not None and not isinstance(raw_items, list):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail={
                            "code": "INVALID_BATCH_ITEMS",
                            "message": "Batch items must be a list of objects",
                        },
                    )
                if isinstance(raw_items, list):
                    for idx, raw_item in enumerate(raw_items):
                        if not isinstance(raw_item, dict):
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail={
                                    "code": "INVALID_BATCH_ITEMS",
                                    "message": f"Batch item at index {idx} must be an object",
                                },
                            )
                        item_id = str(raw_item.get("item_id") or f"row-{idx+1:03d}").strip()
                        _, item_scope = _normalize_batch_item_scope(raw_item, item_id)
                        authorize_intake_action(
                            principal,
                            "submit_csv",
                            collection_scope=item_scope,
                            tenant_id=active_tenant_id,
                            correlation_id=getattr(request.state, "correlation_id", None),
                        )
            else:
                principal = principal_from_headers(request.headers)
                if not principal.authenticated:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail={
                            "code": "AUTHENTICATION_REQUIRED",
                            "message": "Authentication required to retry jobs",
                        },
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "JOB_TYPE_NOT_SUPPORTED",
                        "message": f"Retry is not supported for job type {job.job_type!r}",
                    },
                )

            # 2. State validation: reject RUNNING, QUEUED, SUCCEEDED, and historical PARTIAL
            if job.status in (JobStatus.RUNNING, JobStatus.QUEUED):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "INVALID_JOB_STATE",
                        "message": f"Cannot retry job in {job.status.value.upper()} state",
                    },
                )
            if job.status == JobStatus.SUCCEEDED:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "INVALID_JOB_STATE",
                        "message": "Cannot retry a SUCCEEDED job",
                    },
                )
            if job.status == JobStatus.PARTIAL:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "LEGACY_PARTIAL_DRAIN_REQUIRED",
                        "message": (
                            "Historical PARTIAL batch jobs are preserved read-only after the "
                            "atomic batch cutover and require explicit drain/reconciliation "
                            "instead of retry"
                        ),
                    },
                )
            if job.status != JobStatus.FAILED:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "INVALID_JOB_STATE",
                        "message": f"Cannot retry job in {job.status.value.upper()} state",
                    },
                )

            from apps.worker.oday_worker.handlers import (
                BATCH_LISTING_INTAKE_EXECUTION_MODE,
                LEGACY_PRE_CUTOVER_DRAIN_CODE,
                _has_legacy_batch_checkpoint,
            )

            if str(job.error_message or "").startswith(LEGACY_PRE_CUTOVER_DRAIN_CODE) or _has_legacy_batch_checkpoint(job.payload):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": LEGACY_PRE_CUTOVER_DRAIN_CODE,
                        "message": (
                            "Pre-cutover batch job with legacy checkpoints or landed intakes "
                            "requires explicit drain/reconciliation instead of retry"
                        ),
                    },
                )

            retry_scope = (body.retry_scope if body else "FAILED_ONLY") or "FAILED_ONLY"
            if retry_scope not in ("FAILED_ONLY", "FAILED_RETRYABLE_ONLY"):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Invalid retry_scope: {retry_scope}",
                )

            payload = dict(job.payload)
            receipt = payload.get("receipt")
            items = []
            if isinstance(receipt, dict) and "items" in receipt:
                items = receipt["items"]
            elif "items" in payload:
                items = payload["items"]
            elif "rows" in payload:
                items = payload["rows"]

            retried_count = 0
            for it in items:
                status_val = it.get("item_status") if isinstance(it, dict) else getattr(it, "item_status", None)
                err = it.get("error") if isinstance(it, dict) else getattr(it, "error", None)
                is_retryable = True
                if isinstance(err, dict):
                    is_retryable = bool(err.get("retryable", False))
                elif err is not None:
                    is_retryable = bool(getattr(err, "retryable", False))

                if status_val == "FAILED" and is_retryable:
                    retried_count += 1

            if retried_count == 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "NO_RETRYABLE_ITEMS",
                        "message": "Job has zero retryable failed items",
                    },
                )

            payload.pop("_retry_count", None)
            payload["execution_mode"] = BATCH_LISTING_INTAKE_EXECUTION_MODE
            payload["_retry_scope"] = retry_scope
            correlation_id = getattr(getattr(request, "state", None), "correlation_id", None) or request.headers.get("x-correlation-id") or f"corr-retry-{uuid4().hex[:8]}"
            retry_audit_event = AuditEvent(
                event_type="job.retry",
                actor=principal.subject_id or "system",
                action="retry",
                resource=f"job/{job.job_type}",
                outcome="accepted",
                correlation_id=correlation_id,
                job_id=job.job_id,
                metadata={
                    "retry_scope": retry_scope,
                    "retried_items_count": retried_count,
                    "tenant_id": principal.tenant_id,
                },
            )
            queue_commit_section = getattr(job_queue, "commit_section", None)
            if callable(queue_commit_section):
                get_pending_commit = getattr(job_queue, "get_pending_commit", None)
                unresolved_fn = getattr(audit_log, "unresolved_events", None)
                with queue_commit_section() as queue_tx:
                    pending_commit = (
                        get_pending_commit(job.job_id) if callable(get_pending_commit) else None
                    )
                    unresolved_events = tuple(unresolved_fn()) if callable(unresolved_fn) else ()
                    owns_unresolved_tail = (
                        pending_commit is not None
                        and bool(unresolved_events)
                        and tuple(pending_commit.get("events") or ()) == unresolved_events
                    )
                    checkpoint = getattr(queue_tx, "checkpoint", None)
                    if callable(checkpoint):
                        checkpoint(job.job_id)
                    try:
                        job_queue.update_status(
                            job.job_id,
                            JobStatus.QUEUED,
                            payload=payload,
                            delivery_state=None,
                            expected_version=job.version,
                            expected_status=JobStatus.FAILED,
                        )
                    except (JobFenceRejectedError, ValueError) as exc:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "code": "JOB_CONCURRENT_MUTATION",
                                "message": "Job status was modified concurrently by another process",
                            },
                        ) from exc
                    if owns_unresolved_tail:
                        save_pending = getattr(queue_tx, "save_pending_commit", None)
                        if callable(save_pending):
                            prior_audits = tuple(
                                pending_commit.get("post_resolution_audits") or ()
                            )
                            save_pending(
                                job.job_id,
                                {
                                    **pending_commit,
                                    "cancel_requested": False,
                                    "post_resolution_audits": (
                                        *prior_audits,
                                        retry_audit_event,
                                    ),
                                },
                            )
                    else:
                        audit_log.record(retry_audit_event)
            else:
                try:
                    job_queue.update_status(
                        job.job_id,
                        JobStatus.QUEUED,
                        payload=payload,
                        delivery_state=None,
                        expected_version=job.version,
                        expected_status=JobStatus.FAILED,
                    )
                except (JobFenceRejectedError, ValueError) as exc:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "JOB_CONCURRENT_MUTATION",
                            "message": "Job status was modified concurrently by another process",
                        },
                    ) from exc

                audit_log.record(retry_audit_event)

            return {
                "job_id": job.job_id,
                "status": "queued",
                "retry_scope": retry_scope,
                "retried_items_count": retried_count,
            }

        # A retry attempt is created under the job it belongs to. The sibling
        # ``/jobs/{job_id}/retry`` already belongs to the assisted-listing-intake
        # router's checkpoint replay (operation ``retryJob``); mounting a second
        # handler on that path would shadow it rather than reuse it.
        @platform_router.post(
            "/jobs/{job_id}/retries", status_code=status.HTTP_202_ACCEPTED, tags=["jobs"]
        )
        def create_job_retry(
            job_id: str,
            request: Request,
            body: JobRetryPayload | None = None,
        ) -> dict[str, Any]:
            return _retry_job_response(job_id, body, request)

        @platform_router.get("/auth/principal", tags=["auth"])
        def authenticated_principal(request: Request) -> dict[str, Any]:
            """Read only the caller's verified, authoritative business grants.

            No role switching, account lookup by caller-supplied id, or token /
            session attributes are exposed. The configured boundary resolves
            roles from the durable identity store, never browser role headers.
            """
            from apps.api.oday_api.security.dependencies import principal_from_headers

            principal = principal_from_headers(request.headers)
            if not principal.authenticated:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication required",
                )
            return {
                "account_id": principal.subject_id,
                "tenant_id": principal.tenant_id,
                "roles": sorted(role.value for role in principal.roles),
            }

        from apps.api.oday_api.security.dependencies import (
            _operator_access_request,
            _record_denial,
            build_engine,
            require_permission,
        )
        from shared.auth import Action, Decision, Principal, ResourceDescriptor

        audit_view_engine = build_engine(audit_log=audit_log)
        audit_view_principal = Depends(
            require_permission("audit", Action.VIEW, engine=audit_view_engine)
        )

        @platform_router.get("/audit/events", tags=["audit"])
        def list_audit_events(
            request: Request,
            correlation_id: str | None = None,
            principal: Principal = audit_view_principal,
        ) -> dict[str, Any]:
            # require_permission is a type-level check; the rows are scoped to
            # the verified principal's tenant. A principal with no server-granted
            # tenant (human or service) has no row scope and is refused rather
            # than reading every tenant's events (contract §8.1). The refusal
            # follows the type-level allow, so it is audited as its own deny.
            tenant_id = principal.tenant_id
            if not isinstance(tenant_id, str) or not tenant_id.strip():
                _record_denial(
                    audit_view_engine,
                    _operator_access_request(
                        request, principal, Action.VIEW, ResourceDescriptor(type="audit")
                    ),
                    Decision.deny("TENANT_SCOPE_REQUIRED", policy_id="tenant.isolation"),
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "TENANT_SCOPE_REQUIRED",
                        "message": "Audit events require an authenticated tenant scope",
                    },
                )
            return {
                "events": [
                    event.to_dict()
                    for event in audit_log.list_events(
                        tenant_id=tenant_id.strip(), correlation_id=correlation_id
                    )
                ]
            }

        mount_versioned(api, platform_router)

        from apps.api.app.routes.adlift import create_adlift_router
        from apps.api.app.routes.audit import create_audit_router
        from apps.api.app.routes.avm import create_avm_router
        from apps.api.app.routes.external_data import create_external_data_router
        from apps.api.app.routes.forecastops import create_forecastops_router
        from apps.api.app.routes.interventions import create_interventions_router
        from apps.api.app.routes.learninghub import create_learninghub_router
        from apps.api.app.routes.listings import (
            create_assisted_intake_router,
            create_listings_router,
        )
        from apps.api.app.routes.market_intelligence import create_market_intelligence_router
        from apps.api.app.routes.netplan import create_netplan_router
        from apps.api.app.routes.operator import create_operator_router
        from apps.api.app.routes.operator_modules import create_operator_store_ops_router
        from apps.api.app.routes.priceops import create_priceops_router
        from apps.api.app.routes.sitescore import create_sitescore_router
        from modules.intervention.application.workflow import InterventionWorkflow
        from shared.infrastructure.persistence import (
            DurableAVMRepository,
            DurableListingRepository,
            DurableNetPlanRepository,
            DurableSiteScoreRepository,
            PostgresDocumentStore,
            SqliteDocumentStore,
        )
        from shared.infrastructure.persistence.operator_domains import (
            TenantScopedDocumentStore,
        )
        from shared.infrastructure.persistence.postgresql import PostgresEngine
        from shared.infrastructure.persistence.repositories import (
            DurableDecisionStore,
        )
        from shared.workflow.sitescore import (
            CandidateSiteRealizationHook,
            SiteScoreDecisionWorkflow,
        )

        forecast_repository = forecastops_repository or bundle.forecastops_repository
        forecast_policy_repository = (
            forecastops_policy_repository
            if forecastops_policy_repository is not None
            else getattr(bundle, "forecastops_policy_repository", None)
        )
        netplan_repo = netplan_repository or bundle.netplan_repository
        # The decision-policy registry is one table serving every policy_kind;
        # `bundle.forecastops_policy_repository` is named for its first consumer,
        # not scoped to it. NetPlan approval resolves `netplan_action` from the
        # same registry, and refuses when it cannot.
        netplan_policy_repo = (
            netplan_policy_repository
            if netplan_policy_repository is not None
            else getattr(bundle, "forecastops_policy_repository", None)
        )
        learning_repo = learninghub_repository or bundle.learninghub_repository
        model_artifacts = artifact_store or bundle.artifact_store
        price_repo = priceops_repository or bundle.priceops_repository
        avm_repo = avm_repository or bundle.avm_repository
        site_repository = sitescore_repository or bundle.sitescore_repository
        # ODP-FLOW-002: back the decision workflow and its realization hook with
        # the persistence bundle so decisions and realized sites survive restart.
        realization_hook = CandidateSiteRealizationHook(store=bundle.sitescore_realized_store)
        decision_workflow = sitescore_workflow or SiteScoreDecisionWorkflow(
            audit_log=audit_log,
            hooks=[realization_hook],
            store=bundle.sitescore_decision_store,
        )
        listing_repository = bundle.listing_repository
        address_location_repo = (
            address_location_repository or getattr(bundle, "address_location_repository", None)
        )
        manual_correction_repo = (
            manual_correction_repository or getattr(bundle, "manual_correction_repository", None)
        )
        adlift_repo = adlift_repository or bundle.adlift_repository
        store_ops_repo = store_ops_repository or bundle.store_ops_repository
        label_registry = intervention_label_registry or bundle.intervention_label_registry
        intervention_repo = intervention_repository or bundle.intervention_repository
        if bundle.is_production:
            operator_document_store = PostgresDocumentStore(bundle.engine)
        elif bundle.is_durable:
            operator_document_store = SqliteDocumentStore(bundle.engine)
        else:
            operator_document_store = None
        # The original native routes and Operator consumers share these exact
        # tenant partitions. Never substitute the bundle's global repository.
        if operator_document_store is not None:
            def tenant_document_store(tenant_id: str) -> TenantScopedDocumentStore:
                return TenantScopedDocumentStore(operator_document_store, tenant_id)


            def avm_repository_for_tenant(
                tenant_id: str,
            ) -> DurableAVMRepository:
                return DurableAVMRepository(tenant_document_store(tenant_id))


            def netplan_repository_for_tenant(
                tenant_id: str,
            ) -> DurableNetPlanRepository:
                return DurableNetPlanRepository(tenant_document_store(tenant_id))


            from shared.infrastructure.persistence.operator_domains import (
                DurableOperatorDomainStateRepository,
            )
            native_listing_state = DurableOperatorDomainStateRepository(operator_document_store, "network-listings")

            def native_netplan_outcome_registry_for_tenant(*, repository, principal, authorize, correlation_id):
                from shared.infrastructure.persistence.netplan_outcomes import (
                    DurableNetPlanOutcomeRegistry,
                )
                # The request owner supplies its exact admitted tenant repo;
                # no global/default partition or replacement principal exists.
                return DurableNetPlanOutcomeRegistry(repository=repository, principal=principal,
                    authorize=authorize, audit_log=audit_log, queue=job_queue, correlation_id=correlation_id)

            def native_candidate_snapshot_for_tenant(tenant_id: str):
                return native_listing_state.load(tenant_id) or {}
        else:
            avm_repository_for_tenant = None
            netplan_repository_for_tenant = None
            native_candidate_snapshot_for_tenant = None
            native_netplan_outcome_registry_for_tenant = None

        from modules.adlift.application.campaign import AdLiftCampaignService
        from modules.adlift.application.campaign_authority import AdLiftCampaignBudgetAuthority
        campaign_budget_authority = AdLiftCampaignBudgetAuthority(
            campaigns=AdLiftCampaignService(repository=bundle.adlift_campaign_repository,
                audit_log=audit_log, job_queue=job_queue,
                store_repository=bundle.store_repository, brand_repository=bundle.brand_repository,
                intervention_repository=intervention_repo),
            interventions=intervention_repo, reports=adlift_repo,
            flags=bundle.feature_flag_registry, boundary=default_boundary()) if bundle.is_durable else None
        interventions_workflow = intervention_workflow or InterventionWorkflow(
            repository=intervention_repo,
            audit_log=audit_log,
            label_hooks=[label_registry],
            campaign_budget_authority=campaign_budget_authority,
            priceops_repository=price_repo,
            job_queue=job_queue,
        )

        from models.shared_ml import (
            MlflowProductionModelRuntime,
            ProductionModelRegistryError,
            ProductionModelRuntimeError,
            seed_scoring_models,
        )
        from modules.avm.application import (
            AVMProductionExecutionError,
            AVMProductionExecutor,
        )
        from modules.learninghub.infrastructure import MlflowRegistryAdapter
        from modules.learninghub.infrastructure.mlflow_cloud_run_auth import (
            configure_cloud_run_mlflow_auth,
        )
        from modules.learninghub.runtime import LearningHubRuntimeConfigurationError
        from modules.netplan.application import NetPlanProductionExecutor
        from modules.priceops.infrastructure.oss_optimizer import (
            PriceOpsProductionOptimizer,
        )

        release_sha = release_sha_from_environment()
        learninghub_registry: Any | None = None
        avm_production_executor: Any | None = None
        netplan_production_executor: Any | None = None
        priceops_production_optimizer: Any | None = None
        if require_live_data:
            scoring_bindings: dict[str, Any] = {}
            production_composition_errors: list[str] = []
            try:
                # Model aliases are read before the Learning Hub adapter exists.
                # Configure the SDK's identity provider before that first read.
                tracking_uri = os.getenv("MLFLOW_TRACKING_URI", "")
                try:
                    if (urlparse(tracking_uri).hostname or "").endswith(".run.app"):
                        configure_cloud_run_mlflow_auth(tracking_uri=tracking_uri)
                except (LearningHubRuntimeConfigurationError, ValueError) as exc:
                    raise ProductionModelRegistryError(
                        "MLflow registry identity configuration is invalid"
                    ) from exc
                model_runtime = MlflowProductionModelRuntime.from_environment(
                    model_names=production_model_names()
                )
            except ProductionModelRuntimeError as exc:
                for service, capability in production_model_capabilities.items():
                    if capability["trainable"] and service not in _governed_disabled:
                        capability["reasonCode"] = exc.code
                        capability["error"] = str(exc)
                        if service in required_model_services:
                            production_composition_errors.append(f"{service}: {exc.code}: {exc}")
                model_runtime = None
            if model_runtime is not None:
                feature_schema_versions = production_feature_schema_versions()
                for service, feature_schema_version in feature_schema_versions.items():
                    if service in _governed_disabled:
                        # Governed-disabled services have no production alias by definition.
                        # Do not attempt MLflow resolution; the capability record already
                        # carries full governed-disabled evidence from the contract.
                        # Attempting to resolve would always fail and would pollute
                        # production_model_error, breaking the runtime:model_bindings gate check.
                        continue
                    try:
                        executable = model_runtime.resolve(
                            service=service,
                            expected_feature_schema_version=feature_schema_version,
                        )
                    except ProductionModelRuntimeError as exc:
                        capability = production_model_capabilities[service]
                        capability["reasonCode"] = exc.code
                        capability["error"] = str(exc)
                        if service in required_model_services:
                            production_composition_errors.append(f"{service}: {exc.code}: {exc}")
                    else:
                        scoring_bindings[service] = executable.binding
                        capability = production_model_capabilities[service]
                        capability["available"] = True
                        capability["reasonCode"] = None
                        capability["error"] = None
                try:
                    learninghub_registry = MlflowRegistryAdapter(
                        learning_repo,
                        tracking_uri=model_runtime.tracking_uri,
                        client=model_runtime.client,
                        runtime_mode=domain_runtime_mode,
                    )
                    learninghub_registry.require_production_binding()
                except Exception as exc:
                    production_composition_errors.append(
                        f"LEARNINGHUB_PRODUCTION_BINDING_REQUIRED: {exc}"
                    )
                    learninghub_registry = None
                if production_model_capabilities["avm"]["available"]:
                    try:
                        avm_production_executor = AVMProductionExecutor.from_environment(
                            model_runtime=model_runtime
                        )
                    except AVMProductionExecutionError as exc:
                        capability = production_model_capabilities["avm"]
                        capability["available"] = False
                        capability["reasonCode"] = "AVM_PRODUCTION_EXECUTION_UNAVAILABLE"
                        capability["error"] = str(exc)
                        production_composition_errors.append(
                            f"avm: AVM_PRODUCTION_EXECUTION_UNAVAILABLE: {exc}"
                        )
                        scoring_bindings.pop("avm", None)
                        avm_production_executor = None
            netplan_production_executor = NetPlanProductionExecutor()
            priceops_production_optimizer = PriceOpsProductionOptimizer()
            production_model_error = (
                "; ".join(production_composition_errors) if production_composition_errors else None
            )
            # productionBindingsReady is True when:
            forecastops_active = (
                production_model_capabilities.get("forecastops", {}).get("available") is True
            )
            all_required_resolved = all(
                production_model_capabilities[service]["available"] or service in _governed_disabled
                for service in required_model_services
            )
            production_model_bindings_ready = (
                forecastops_active
                and all_required_resolved
                and model_runtime is not None
                and learninghub_registry is not None
            )
            if production_model_bindings_ready:
                model_binding_mode = "mlflow-production"
        else:
            scoring_bindings = seed_scoring_models(
                learning_repo,
                git_sha=release_sha,
            )
            production_model_bindings_ready = bool(scoring_bindings)

        # Every product router is mounted through mount_versioned: once under
        # /api/v1 (the contract the OpenAPI artifact and generated client
        # describe) and once on its legacy unversioned path as a deprecated
        # compatibility alias (ODP-PGAP-API-001). Before this, 12 of 14 routers
        # had no versioned path at all.
        mount_versioned(
            api,
            create_heatzone_router(
                store=heatzone_store,
                composition_repository=getattr(bundle, "heatzone_composition_repository", None),
                policy_repository=forecastops_policy_repository or getattr(bundle, "forecastops_policy_repository", None),
                heatzone_store_for_tenant=heatzone_store_for_tenant,
                composition_repository_for_tenant=heatzone_composition_repo_for_tenant,
                evidence_repository=getattr(bundle, "heatzone_evidence_repository", None),
                evidence_repository_for_tenant=heatzone_evidence_repo_for_tenant,
                absorption_outcome_writer=getattr(
                    bundle, "heatzone_absorption_outcome_writer", None
                ),
                absorption_outcome_writer_for_tenant=heatzone_absorption_writer_for_tenant,
                market_data_facade=market_intelligence_facade,
                audit_log=audit_log,
                model_binding=scoring_bindings.get("heatzone"),
                model_runtime=model_runtime,
                require_production_model=require_live_data,
            ),
        )
        from apps.api.app.routes.market_survey_assignments import (
            create_canonical_survey_assignment_router,
        )
        from modules.market_survey.infrastructure.assignment_factory import CanonicalSurveyFactory

        mount_versioned(api, create_canonical_survey_assignment_router(
            factory=CanonicalSurveyFactory(bundle, audit_log=audit_log, queue=job_queue),
            audit_log=audit_log, boundary=default_boundary(),
        ))
        from modules.opsboard.audit.application.evidence_general_factory import (
            GeneralSiteScoreExportFactory,
        )
        canonical_evidence_export_factory = (
            GeneralSiteScoreExportFactory(
                bundle,
                audit_log=audit_log,
                evidence_store=evidence_store,
                queue=job_queue,
            )
            if require_live_data or operator_live_repository is not None
            else None
        )
        mount_versioned(
            api, create_audit_router(
                audit_log=audit_log, evidence_store=evidence_store,
                boundary=default_boundary(),
                canonical_service_for_tenant=(
                    canonical_evidence_export_factory if require_live_data else None
                ),
            )
        )
        mount_versioned(
            api,
            create_external_data_router(
                ingestion_service=ingestion_service,
                ingestion_run_store_for_tenant=ingestion_run_store_for_tenant,
                audit_log=audit_log,
                require_provider=require_live_external_provider,
                # The cutover read path (ODP-XR-CUTOVER-PREP-002) reuses the
                # facade already resolved above rather than creating a second
                # one: composition time is still the only place a transport is
                # bound, and an unresolved binding stays `None` so the route
                # reports an unwired platform arm instead of an empty transport.
                market_data_facade=market_intelligence_facade,
            ),
        )
        mount_versioned(
            api,
            create_listings_router(
                audit_log=audit_log,
                repository=listing_repository,
                address_repository=address_location_repo,
                correction_repository=manual_correction_repo,
            ),
        )
        mount_versioned(
            api,
            create_market_intelligence_router(
                service=market_intelligence_service,
                facade=market_intelligence_facade,
                repository=market_intelligence_repository,
                audit_log=audit_log,
                unavailable_reason=market_intelligence_unavailable_reason,
            ),
        )
        # This router is generated from a separately approved OpenAPI bundle;
        # preserve its per-operation response set instead of adding the generic
        # platform responses to every operation.
        assisted_intake_store = getattr(bundle, "assisted_intake_store", None)
        if assisted_intake_audit_retention is not None:
            if assisted_intake_store is None:
                raise RuntimeError("Audit retention override requires the PostgreSQL store")
            assisted_intake_store.configure_audit_retention(assisted_intake_audit_retention)
        if production_persistence_supported and assisted_intake_store is None:
            raise RuntimeError("Production PostgreSQL requires a durable Assisted Intake store")
        mount_versioned(
            api,
            create_assisted_intake_router(
                store=assisted_intake_store,
                audit_log=audit_log,
                workflow_policy=(
                    assisted_intake_workflow_policy
                    if assisted_intake_workflow_policy is not None
                    else getattr(bundle, "assisted_intake_workflow_policy", None)
                ),
            ),
            exact_responses=True,
        )
        avm_dep_pin = os.getenv("ODP_AVM_DEPRECIATION_VERSION_PIN", "").strip() or None
        avm_rollback_receipt = None
        avm_rollback_json = os.getenv("ODP_AVM_DEPRECIATION_ROLLBACK_RECEIPT_JSON", "").strip()
        if avm_rollback_json:
            try:
                parsed_receipt = json.loads(avm_rollback_json)
                from modules.avm.application import DepreciationRollbackReceipt

                avm_rollback_receipt = DepreciationRollbackReceipt(
                    decider=parsed_receipt["decider"],
                    decision_time=parsed_receipt["decision_time"],
                    reason=parsed_receipt["reason"],
                    target_expiry=parsed_receipt["target_expiry"],
                    depreciation_version_pin=parsed_receipt.get(
                        "depreciation_version_pin", avm_dep_pin or ""
                    ),
                    receipt_id=parsed_receipt.get("receipt_id", f"dep-rollback-{uuid4()}"),
                )
            except Exception:
                avm_rollback_receipt = None
        elif avm_dep_pin:
            decider = os.getenv("ODP_AVM_DEPRECIATION_ROLLBACK_DECIDER", "").strip()
            reason = os.getenv("ODP_AVM_DEPRECIATION_ROLLBACK_REASON", "").strip()
            target_exp = os.getenv("ODP_AVM_DEPRECIATION_ROLLBACK_EXPIRY", "").strip()
            decision_time = os.getenv("ODP_AVM_DEPRECIATION_ROLLBACK_DECISION_TIME", "").strip()
            if decider and reason and target_exp:
                from modules.avm.application import DepreciationRollbackReceipt

                avm_rollback_receipt = DepreciationRollbackReceipt(
                    decider=decider,
                    decision_time=(
                        datetime.fromisoformat(decision_time.replace("Z", "+00:00"))
                        if decision_time
                        else datetime.now(UTC)
                    ),
                    reason=reason,
                    target_expiry=datetime.fromisoformat(target_exp.replace("Z", "+00:00")),
                    depreciation_version_pin=avm_dep_pin,
                )

        from apps.api.app.routes._native_request_owner import NativeRequestOwnerFactory
        from apps.api.oday_api.security.dependencies import build_engine
        native_boundary = default_boundary()
        # Header-only native embedders remain the existing non-live engineering
        # contract. Any live deployment or configured authentication boundary
        # uses request-bound tenant owners for both old URL aliases.
        bind_native_request_owner = require_live_data or native_boundary is not None
        native_authz = build_engine(audit_log=audit_log)
        native_avm_owner = NativeRequestOwnerFactory(
            resource="avm", repository_for_tenant=avm_repository_for_tenant,
            stores=bundle.store_repository, brands=bundle.brand_repository,
            audit_log=audit_log, queue=job_queue, boundary=native_boundary, engine=native_authz,
            formal=require_live_data, production_executor=avm_production_executor,
            depreciation_version_pin=avm_dep_pin, rollback_receipt=avm_rollback_receipt,
        ) if bind_native_request_owner else None
        native_netplan_owner = NativeRequestOwnerFactory(
            resource="netplan", repository_for_tenant=netplan_repository_for_tenant,
            stores=bundle.store_repository, brands=bundle.brand_repository,
            audit_log=audit_log, queue=job_queue, boundary=native_boundary, engine=native_authz,
            candidate_snapshot_for_tenant=native_candidate_snapshot_for_tenant,
            outcome_registry_for_tenant=native_netplan_outcome_registry_for_tenant,
            formal=require_live_data,
        ) if bind_native_request_owner else None

        mount_versioned(
            api,
            create_avm_router(
                request_owner=native_avm_owner,
                repository=avm_repo,
                audit_log=audit_log,
                job_queue=job_queue,
                require_durable_commands=require_live_data,
                production_executor=avm_production_executor,
                runtime_mode=domain_runtime_mode,
                depreciation_version_pin=avm_dep_pin,
                rollback_receipt=avm_rollback_receipt,
            ),
        )
        mount_versioned(
            api,
            create_forecastops_router(
                repository=forecast_repository,
                policy_repository=forecast_policy_repository,
                audit_log=audit_log,
                model_binding=scoring_bindings.get("forecastops"),
                model_runtime=model_runtime,
                require_production_model=require_live_data,
                require_durable_jobs=require_live_data,
                job_queue=job_queue,
                runtime_mode=domain_runtime_mode,
            ),
        )
        mount_versioned(
            api,
            create_netplan_router(
                request_owner=native_netplan_owner,
                repository=netplan_repo,
                feature_flags=feature_flags, job_queue=job_queue,
                audit_log=audit_log,
                production_executor=netplan_production_executor,
                approval_verifier=netplan_approval_verifier,
                policy_repository=netplan_policy_repo,
                runtime_mode=domain_runtime_mode,
            ),
        )
        mount_versioned(
            api,
            create_learninghub_router(
                canonical_forecast_repository=forecast_repository,
                canonical_store_repository=bundle.store_repository,
                canonical_policy_repository=forecast_policy_repository,
                canonical_monitoring_boundary=native_boundary,
                repository=learning_repo,
                feature_flags=feature_flags, job_queue=job_queue,
                artifact_store=model_artifacts,
                audit_log=audit_log,
                registry=learninghub_registry,
                runtime_mode=domain_runtime_mode,
            ),
        )
        mount_versioned(
            api,
            create_priceops_router(
                repository=price_repo,
                store_repository=bundle.store_repository if bundle.is_durable else None,
                brand_repository=bundle.brand_repository if bundle.is_durable else None,
                intervention_workflow=interventions_workflow if bundle.is_durable else None,
                audit_log=audit_log,
                job_queue=job_queue,
                require_durable_commands=require_live_data,
                production_optimizer=priceops_production_optimizer,
                runtime_mode=domain_runtime_mode,
            ),
        )
        def sitescore_report_repository_for_tenant(tenant_id: str) -> Any | None:
            if site_repository is bundle.sitescore_repository:
                return bundle._scoped_repository("sitescore_repository", tenant_id)
            if getattr(site_repository, "tenant_id", None) == tenant_id:
                return site_repository
            return None

        mount_versioned(
            api,
            create_sitescore_router(
                repository=site_repository,
                require_canonical_report_reads=isinstance(bundle.engine, PostgresEngine),
                sitescore_repository_for_tenant=(
                    sitescore_report_repository_for_tenant if bundle.is_durable else None
                ),
                workflow=decision_workflow,
                sitescore_decision_repository_for_tenant=sitescore_decision_store_for_tenant,
                review_service_resolver=bundle.network_review_resolver(hooks=decision_workflow.hooks),
                realization_hook=realization_hook,
                audit_log=audit_log,
                model_binding=scoring_bindings.get("sitescore"),
                model_runtime=model_runtime,
                require_production_model=require_live_data,
                require_durable_jobs=require_live_data,
                job_queue=job_queue,
                runtime_mode=domain_runtime_mode,
            ),
        )
        mount_versioned(
            api,
            create_adlift_router(
                repository=adlift_repo,
                audit_log=audit_log,
                job_queue=job_queue,
                require_durable_jobs=require_live_data,
                runtime_mode=domain_runtime_mode,
                campaign_budget_authority=campaign_budget_authority,
                intervention_workflow=interventions_workflow if bundle.is_durable else None,
                campaign_repository=getattr(bundle, "adlift_campaign_repository", None),
                store_repository=bundle.store_repository,
                brand_repository=bundle.brand_repository,
                boundary=None if campaign_budget_authority is None else campaign_budget_authority.boundary,
            ),
        )
        mount_versioned(
            api,
            create_operator_store_ops_router(
                repository=store_ops_repo,
                store_repository=bundle.store_repository,
                machine_repository=bundle.machine_repository,
                forecastops_repository=forecast_repository,
                # The existing Stage C reader over the same bundle owners;
                # injected route repositories keep the reserved placeholder.
                diagnostic_evidence_reader_factory=bundle.diagnostic_evidence_reader if (
                    bundle.is_durable and store_ops_repo is bundle.store_ops_repository
                    and forecast_repository is bundle.forecastops_repository
                ) else None,
                delivery_job_queue=bundle.job_queue,
                audit_log=audit_log,
                require_live_data=require_live_data,
            ),
        )
        mount_versioned(
            api,
            create_interventions_router(
                workflow=interventions_workflow,
                store_repository=bundle.store_repository,
                brand_repository=bundle.brand_repository,
                require_object_scope=require_live_data,
                label_registry=label_registry,
                job_queue=job_queue,
                require_durable_commands=require_live_data,
            ),
        )
        from modules.opsboard.application.network_listings import InMemoryAssistedIntakeRepository
        from shared.infrastructure.persistence.operator_network_listings import (
            DurableAssistedIntakeRepository,
        )

        operator_intake_repository = getattr(bundle, "operator_intake_repository", None) or (
            DurableAssistedIntakeRepository(operator_document_store)
            if operator_document_store is not None
            else InMemoryAssistedIntakeRepository()
        )
        if operator_document_store is not None:


            def listing_repository_for_tenant(
                tenant_id: str,
            ) -> DurableListingRepository:
                return DurableListingRepository(tenant_document_store(tenant_id))

            def sitescore_repository_for_tenant(
                tenant_id: str,
            ) -> DurableSiteScoreRepository:
                return DurableSiteScoreRepository(tenant_document_store(tenant_id))

            def sitescore_decision_repository_for_tenant(
                tenant_id: str,
            ) -> DurableDecisionStore:
                return DurableDecisionStore(tenant_document_store(tenant_id))



            def priceops_repository_for_tenant(
                tenant_id: str,
            ) -> Any | None:
                if not tenant_id or not tenant_id.strip():
                    return None
                # Native PriceOps writes the already-selected repository's base
                # collections. Growth and Governance filter those plans by
                # verified tenant; another document partition would hide native
                # plans and discard canonical_exploration on PostgreSQL.
                # Previously written tenant partitions require an explicit,
                # conflict-checked copy before deployment; never move them on GET.
                return price_repo
        else:
            listing_repository_for_tenant = None
            sitescore_repository_for_tenant = None
            sitescore_decision_repository_for_tenant = None
            priceops_repository_for_tenant = None

        identity_user_role_service: Any | None = None
        bundle_engine = getattr(bundle, "engine", None)
        if str(getattr(bundle_engine, "dialect", "")).lower() == "postgresql":
            from modules.opsboard.application.identity_user_role_management import (
                IdentityUserRoleManagementService,
            )

            # User administration writes the identity.* rows the auth boundary
            # resolves, in one transaction with its audit event.
            identity_user_role_service = IdentityUserRoleManagementService(
                engine=bundle_engine, audit_log=audit_log
            )

        from apps.api.app.routes.identity_invitations import create_invitation_acceptance_router

        # Capability consumption is NOT public registration or login: it only
        # consumes an authenticated admin's hashed, expiring single-use invite.
        # No memory/document fallback; same PG engine and atomic audit channel.
        mount_versioned(
            api,
            create_invitation_acceptance_router(
                identity_user_role_service.invitation_service
                if identity_user_role_service is not None else None
            ),
        )

        from modules.avm.application.attachments import VerifiedAVMAttachmentContent

        avm_attachment_provider = VerifiedAVMAttachmentContent.configured()
        mount_versioned(
            api,
            create_operator_router(
                audit_log=audit_log,
                identity_user_role_service=identity_user_role_service,
                document_store=operator_document_store,
                feature_flags=feature_flags,
                job_queue=job_queue,
                listing_repository=listing_repository,
                listing_repository_for_tenant=listing_repository_for_tenant,
                sitescore_repository_for_tenant=sitescore_repository_for_tenant,
                sitescore_decision_repository_for_tenant=(sitescore_decision_repository_for_tenant),
                avm_repository_for_tenant=avm_repository_for_tenant,
                netplan_repository_for_tenant=netplan_repository_for_tenant,
                # Exact same candidate parent reader as the original native
                # NetPlan owner; proposal permissions confer no native grant.
                netplan_candidate_snapshot_for_tenant=native_candidate_snapshot_for_tenant,
                priceops_repository_for_tenant=priceops_repository_for_tenant,
                priceops_store_repository=bundle.store_repository if require_live_data else None,
                priceops_brand_repository=bundle.brand_repository if require_live_data else None,
                model_runtime=model_runtime,
                # Composition probes may expose production flags without the
                # factory's canonical SQL authority. Keep their reads available;
                # fresh commands still require the actual same-engine owner.
                score_execution_service=(
                    bundle.score_execution_service(model_runtime=model_runtime)
                    if bundle.is_production and isinstance(bundle.engine, PostgresEngine)
                    else None
                ),
                avm_production_executor=avm_production_executor,
                avm_depreciation_version_pin=avm_dep_pin,
                avm_rollback_receipt=avm_rollback_receipt,
                avm_attachment_provider=avm_attachment_provider,
                netplan_production_executor=netplan_production_executor,
                netplan_policy_repository=netplan_policy_repo,
                netplan_approval_verifier=netplan_approval_verifier,
                # Area materialization enters the original native NetPlan
                # request owner with the same service configuration.
                netplan_request_owner=native_netplan_owner,
                netplan_runtime_mode=domain_runtime_mode,
                evidence_store=evidence_store,
                canonical_evidence_export_for_tenant=canonical_evidence_export_factory,
                intake_repository=operator_intake_repository,
                intake_workflow_store=assisted_intake_store,
                intake_workflow_policy=(
                    assisted_intake_workflow_policy
                    if assisted_intake_workflow_policy is not None
                    else getattr(bundle, "assisted_intake_workflow_policy", None)
                ),
                live_repository=operator_live_repository,
                fixture_issue_repository=store_ops_repo if not require_live_data else None,
                require_live_data=require_live_data,
                persistence_mode=persistence_mode,
                provider_mode=provider_mode,
                allow_test_reset=os.environ.get("ODP_E2E_MODE", "").strip().lower() == "true",
            ),
        )

        from apps.api.oday_api.routes.feature_flags import create_feature_flags_router
        from apps.api.oday_api.security.dependencies import build_engine, default_boundary

        mount_versioned(
            api,
            create_feature_flags_router(
                audit_log=audit_log,
                engine=build_engine(audit_log=audit_log, flags=feature_flags),
                boundary=default_boundary(),
                registry=feature_flags, queue=job_queue,
            ),
        )

        api.state.audit_log = audit_log
        api.state.evidence_store = evidence_store
        api.state.operator_intake_repository = operator_intake_repository
        api.state.assisted_intake_store = assisted_intake_store
        api.state.persistence_bundle = bundle
        api.state.job_queue = job_queue
        api.state.heatzone_store = heatzone_store
        api.state.avm_repository = avm_repo
        api.state.forecastops_repository = forecast_repository
        api.state.netplan_repository = netplan_repo
        api.state.learninghub_repository = learning_repo
        api.state.scoring_bindings = scoring_bindings
        api.state.model_runtime = model_runtime
        api.state.learninghub_registry = learninghub_registry
        api.state.avm_production_executor = avm_production_executor
        api.state.netplan_production_executor = netplan_production_executor
        api.state.priceops_production_optimizer = priceops_production_optimizer
        api.state.domain_runtime_mode = domain_runtime_mode
        api.state.production_model_error = production_model_error
        api.state.production_model_capabilities = production_model_capabilities
        api.state.artifact_store = model_artifacts
        api.state.priceops_repository = price_repo
        api.state.sitescore_repository = site_repository
        api.state.sitescore_workflow = decision_workflow
        api.state.sitescore_realization_hook = realization_hook
        api.state.listing_repository = listing_repository
        api.state.address_location_repository = address_location_repo
        api.state.manual_correction_repository = manual_correction_repo
        api.state.adlift_repository = adlift_repo
        api.state.store_ops_repository = store_ops_repo
        api.state.intervention_workflow = interventions_workflow
        api.state.intervention_repository = intervention_repo
        api.state.intervention_label_registry = label_registry
        api.state.operator_document_store = operator_document_store
        api.state.operator_live_repository = operator_live_repository
        api.state.external_ingestion_service = ingestion_service
        api.state.market_intelligence_service = market_intelligence_service
        api.state.market_intelligence_facade = market_intelligence_facade
        api.state.persistence = bundle
        api.state.external_provider_validation = provider_validation
        api.state.require_live_data = require_live_data
        api.state.persistence_mode = persistence_mode
        api.state.provider_mode = provider_mode
        return api

    app = create_app()
