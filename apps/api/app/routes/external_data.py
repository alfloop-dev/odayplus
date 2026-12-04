"""External-data provenance routes, with a reversible cutover switch.

Today this module still owns both halves of the legacy surface: the operator
provenance reads (freshness, ingestion-run history, DQ quarantine) and the
manual ``POST /external-data/ingestion-runs`` trigger behind them.

ODP-XR-CUTOVER-PREP-002 prepares the handover to ``oday-data-platform`` without
performing it. Every request resolves the cutover mode from
:mod:`modules.external_data.application.market_data_facade`:

``LEGACY_ONLY`` (default)
    Exactly the behaviour that shipped before this task. Nothing is disabled.

``DUAL_RUN``
    Unchanged legacy behaviour, plus the data-platform snapshot read alongside
    it under ``dual_run`` so an operator can compare the two sources before
    selecting the cutover.

``PLATFORM_PRIMARY``
    Freshness is served from the published platform snapshot, and the manual
    trigger answers ``410 Gone`` with a code an operator can branch on -- a bare
    ``405`` would read like a routing bug rather than a decision.

The mode is read per request, never cached at router build time, because the
rollback lever (``ODAY_MARKET_DATA_KILL_SWITCH_ACTIVE``) has to take effect on a
running deployment without a redeploy.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from apps.api.oday_api.runtime_mode import live_data_required
from modules.external_data.workers import SourceFreshnessEvidence
from shared.audit import InMemoryAuditLog

_FIXTURE_PRODUCT_MODES = frozenset({"poc", "test"})


def _fixture_freshness_enabled() -> bool:
    import os

    product_mode = os.environ.get("ODP_PRODUCT_MODE", "").strip().lower()
    provider_mode = os.environ.get("ODP_EXTERNAL_PROVIDER_MODE", "").strip().lower()
    return (
        product_mode in _FIXTURE_PRODUCT_MODES
        and provider_mode != "live"
        and not live_data_required()
    )


try:
    from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
    from pydantic import BaseModel
except ModuleNotFoundError:  # pragma: no cover - optional API dependency
    APIRouter = None  # type: ignore[assignment]
else:
    from modules.external_data.application.ingestion_service import ExternalIngestionService
    from modules.external_data.application.ingestion_store import InMemoryIngestionRunStore

    DEFAULT_EXTERNAL_DATA_LIMIT = 100
    MAX_EXTERNAL_DATA_LIMIT = 100

    # Vetted source/reason allowlists for the Governance Data Quality summary
    # projection. Raw free-text messages, field-level issue details, source
    # record IDs, storage/snapshot paths, and lineage stay in the full
    # controlled evidence responses (summary=False / GET /ingestion-runs/{id}).
    _VETTED_EXTERNAL_PROVIDERS = frozenset(
        {
            "listing.partner_feed",
            "poi.commercial_api",
            "geocode.primary_api",
            "admin_boundary.official_dataset",
            "competitor.manual_source",
            "store_opening_authority",
        }
    )
    _KNOWN_RUN_REASON_CODES = frozenset(
        {
            "provider_allowlist_required",
            "provider_not_selected",
            "provider_not_registered",
            "provider_not_schedulable",
            "provider_factory_missing",
            "provider_mode_disabled",
            "live_mode_required",
            "missing_endpoint",
            "missing_credential",
            "circuit_open",
            "rate_limited",
            "unauthorized",
            "timeout",
            "server_error",
            "provider_server_error",
            "provider_failure",
            "redirect_rejected",
            "http_error",
            "transport_error",
            "stale",
            "blocked",
        }
    )
    _KNOWN_QUARANTINE_REASON_CODES = frozenset(
        {
            "missing_required_field",
            "schema_mismatch",
            "schema_violation",
            "invalid_time",
            "invalid_amount",
            "duplicate_idempotency_key",
        }
    )
    _KNOWN_RUN_STATUSES = frozenset({"SUCCEEDED", "FAILED"})
    _KNOWN_DATA_STATUSES = frozenset({"FRESH", "STALE", "BLOCKED"})

    def _iso_dt(value: Any) -> str | None:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def _vetted_provider_id(provider_id: Any) -> str:
        text = str(provider_id or "").strip()
        return text if text in _VETTED_EXTERNAL_PROVIDERS else "unregistered_source"

    def _collect_vetted_codes(
        raw_codes: list[Any], allowlist: frozenset[str]
    ) -> tuple[list[str], bool]:
        vetted: list[str] = []
        has_unrecognized = False
        for raw in raw_codes:
            if raw is None:
                continue
            normalized = str(raw).strip().lower()
            if not normalized:
                continue
            if normalized in allowlist:
                if normalized not in vetted:
                    vetted.append(normalized)
            else:
                has_unrecognized = True
        return vetted, has_unrecognized

    def _summarize_ingestion_run(run: Any) -> dict[str, Any]:
        raw_run_reasons: list[Any] = []
        for collection in (
            getattr(run, "alerts", ()) or (),
            getattr(run, "audit_events", ()) or (),
        ):
            for entry in collection:
                if isinstance(entry, dict):
                    raw_run_reasons.append(entry.get("reason_code"))
                else:
                    raw_run_reasons.append(getattr(entry, "reason_code", None))
        freshness = getattr(run, "freshness", None)
        if freshness is not None:
            for flag in getattr(freshness, "quality_flags", ()) or ():
                normalized_flag = str(flag or "").strip().lower()
                if normalized_flag == "blocked" and raw_run_reasons:
                    continue
                raw_run_reasons.append(flag)

        raw_quarantine_reasons: list[Any] = []
        for item in getattr(run, "quarantine", ()) or ():
            reasons = (
                item.get("quarantine_reasons", ())
                if isinstance(item, dict)
                else getattr(item, "quarantine_reasons", ())
            )
            raw_quarantine_reasons.extend(reasons or ())

        reason_codes, unrecognized_run = _collect_vetted_codes(
            raw_run_reasons, _KNOWN_RUN_REASON_CODES
        )
        quarantine_reason_codes, unrecognized_quarantine = _collect_vetted_codes(
            raw_quarantine_reasons, _KNOWN_QUARANTINE_REASON_CODES
        )
        run_status = str(getattr(run, "status", "") or "").strip().upper()
        data_status = str(getattr(run, "data_status", "") or "").strip().upper()
        payload: dict[str, Any] = {
            "provider_id": _vetted_provider_id(getattr(run, "provider_id", "")),
            "status": run_status if run_status in _KNOWN_RUN_STATUSES else "FAILED",
            "data_status": data_status if data_status in _KNOWN_DATA_STATUSES else "BLOCKED",
            "completed_at": _iso_dt(getattr(run, "completed_at", None)),
            "ingested_at": _iso_dt(getattr(run, "ingested_at", None)),
            "provider_observed_at": _iso_dt(getattr(run, "provider_observed_at", None)),
            "accepted_count": max(0, int(getattr(run, "accepted_count", 0) or 0)),
            "quarantined_count": max(0, int(getattr(run, "quarantined_count", 0) or 0)),
            "total_count": max(0, int(getattr(run, "total_count", 0) or 0)),
            "reason_codes": reason_codes,
            "quarantine_reason_codes": quarantine_reason_codes,
        }
        if unrecognized_run or unrecognized_quarantine:
            payload["has_unrecognized_reason"] = True
        return payload

    def _summarize_quarantine_records(
        runs: list[Any], limit: int
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for run in reversed(runs):
            provider_id = _vetted_provider_id(getattr(run, "provider_id", ""))
            recorded_at = _iso_dt(
                getattr(run, "completed_at", None) or getattr(run, "ingested_at", None)
            )
            for item in reversed(getattr(run, "quarantine", ()) or ()):
                if len(rows) >= limit:
                    return list(reversed(rows))
                raw_reasons = (
                    item.get("quarantine_reasons", ())
                    if isinstance(item, dict)
                    else getattr(item, "quarantine_reasons", ())
                )
                vetted_reasons, has_unrecognized = _collect_vetted_codes(
                    list(raw_reasons or ()), _KNOWN_QUARANTINE_REASON_CODES
                )
                row: dict[str, Any] = {
                    "provider_id": provider_id,
                    "recorded_at": recorded_at,
                    "quarantine_reasons": vetted_reasons,
                }
                if has_unrecognized:
                    row["has_unrecognized_reason"] = True
                rows.append(row)
        return list(reversed(rows))

    def _full_quarantine_records(runs: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for run in runs:
            for item in getattr(run, "quarantine", ()) or ():
                payload = item.to_dict() if hasattr(item, "to_dict") else dict(item)
                payload["run_id"] = run.run_id
                payload["provider_id"] = run.provider_id
                rows.append(payload)
        return rows

    def _validate_summary_limit(limit: int) -> None:
        if not 0 <= limit <= MAX_EXTERNAL_DATA_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"summary limit must be between 0 and {MAX_EXTERNAL_DATA_LIMIT}",
            )

    def _apply_limit(items: list[Any], limit: int) -> list[Any]:
        if limit < 0:
            return items
        return items[-limit:] if limit else []

    class IngestionRunPayload(BaseModel):
        provider_id: str = "listing.partner_feed"
        schedule_id: str = "manual"
        window_start: str | None = None
        window_end: str | None = None
        idempotency_key: str | None = None

    def _parse_dt(value: str | None) -> datetime | None:
        if not value:
            return None
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def create_external_data_router(
        *,
        ingestion_service: ExternalIngestionService | None = None,
        ingestion_run_store_for_tenant: Any | None = None,
        audit_log: InMemoryAuditLog | None = None,
        require_provider: Callable[[], None] | None = None,
        market_data_facade: Any | None = None,
    ) -> APIRouter:
        from apps.api.app.routes._common import resolve_tenant_id
        from apps.api.oday_api.security.dependencies import build_engine, require_permission
        from modules.external_data.application.market_data_facade import (
            CUTOVER_MODE_PLATFORM_PRIMARY,
            MarketDataValidationError,
            cutover_state,
        )
        from shared.api.errors import ApiError
        from shared.auth import Action

        active_audit_log = audit_log or InMemoryAuditLog()
        service = ingestion_service or ExternalIngestionService(
            store=InMemoryIngestionRunStore(),
            ingestion_run_store_for_tenant=ingestion_run_store_for_tenant,
            audit_log=active_audit_log,
        )
        if ingestion_run_store_for_tenant is not None and getattr(service, "ingestion_run_store_for_tenant", None) is None:
            service.ingestion_run_store_for_tenant = ingestion_run_store_for_tenant
        authz_engine = build_engine(audit_log=active_audit_log)

        router = APIRouter(prefix="/external-data", tags=["external-data"])

        def current_cutover_state() -> dict[str, Any]:
            """Resolve the switch for this request, or fail loudly."""
            try:
                return cutover_state()
            except MarketDataValidationError as exc:
                raise ApiError(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    str(exc),
                    code="external_data_cutover_mode_invalid",
                    next_action=(
                        "Set the cutover mode env var to one of LEGACY_ONLY, "
                        "DUAL_RUN or PLATFORM_PRIMARY on this deployment, or "
                        "unset it to keep the legacy behaviour."
                    ),
                ) from exc

        def refuse_retired_ingestion_trigger() -> None:
            """Answer 410 once the cutover has retired the manual trigger.

            Registered as the *first* route dependency so it runs before the
            authorization and live-provider guards. There is nothing to
            authorize on a route this deployment no longer serves, the answer is
            the same for every caller, and letting the live-provider guard
            answer first would report a decommissioned deployment as a 503
            provider outage.
            """
            state = current_cutover_state()
            if state["legacy_external_fetch_enabled"]:
                return
            raise ApiError(
                status.HTTP_410_GONE,
                "Manual external-data ingestion is decommissioned on this "
                "deployment (cutover mode "
                f"{state['mode']}); it cannot fetch external sources.",
                code="external_fetch_decommissioned",
                next_action=(
                    "Read the published dataset through the market data facade. "
                    "The GET routes on this prefix still serve the provenance of "
                    "runs ingested before the cutover."
                ),
            )

        def platform_snapshot_arm(correlation_id: str) -> dict[str, Any]:
            """Read the data-platform snapshot arm, never raising into the legacy arm.

            In ``DUAL_RUN`` this is the comparison arm and the legacy answer is
            still authoritative, so a platform-side failure has to be reported
            as an unavailable arm rather than taken out on the caller.
            """
            if market_data_facade is None:
                return {
                    "freshness": [],
                    "availability": {
                        "status": "UNAVAILABLE",
                        "reason_code": "PLATFORM_FACADE_NOT_WIRED",
                        "source": "data_platform",
                    },
                }
            try:
                snapshot = market_data_facade.get_platform_snapshot(
                    correlation_id=correlation_id
                )
            except Exception as exc:  # noqa: BLE001 - comparison arm must not break the read
                return {
                    "freshness": [],
                    "availability": {
                        "status": "UNAVAILABLE",
                        "reason_code": "PLATFORM_SNAPSHOT_READ_FAILED",
                        "source": "data_platform",
                    },
                    "error": str(exc),
                }
            rows = list(snapshot.get("freshness") or [])
            return {
                "freshness": rows,
                "availability": {
                    "status": "AVAILABLE" if rows else "UNAVAILABLE",
                    "reason_code": None if rows else "NO_PUBLISHED_PLATFORM_SNAPSHOT",
                    "source": "data_platform",
                },
                "release": snapshot.get("release", {}),
                "status": snapshot.get("status"),
            }

        view_guard = Depends(require_permission("integration", Action.VIEW, engine=authz_engine))
        create_guard = Depends(require_permission("integration", Action.CREATE, engine=authz_engine))
        ingestion_dependencies = [Depends(refuse_retired_ingestion_trigger), create_guard]
        if require_provider is not None:
            ingestion_dependencies.append(Depends(require_provider))

        def store_for_request_with_tenant(request: Request) -> tuple[Any, str]:
            tid = resolve_tenant_id(request)
            if ingestion_run_store_for_tenant is not None:
                try:
                    scoped = ingestion_run_store_for_tenant(tid)
                    if scoped is not None:
                        return scoped, tid
                except HTTPException:
                    raise
                except Exception as exc:
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail=f"Failed to resolve tenant-scoped ingestion store: {exc}",
                    ) from exc
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to resolve tenant-scoped ingestion store",
                )
            if hasattr(service, "_resolve_store"):
                return service._resolve_store(tid), tid
            return service.store, tid

        def store_for_request(request: Request) -> Any:
            active_store, _ = store_for_request_with_tenant(request)
            return active_store

        def _run_visible_to_tenant(run: Any, active_store: Any, tid: str) -> bool:
            record_tid = str(getattr(run, "tenant_id", "") or "").strip()
            if record_tid:
                return record_tid == tid
            return str(getattr(active_store, "tenant_id", "") or "").strip() == tid

        def _tenant_runs(
            active_store: Any, tid: str, *, provider_id: str | None = None,
            limit: int | None = None,
        ) -> tuple[list[Any], bool]:
            # Only an already partitioned store can limit before the record-level
            # check. The in-memory fixture store may hold multiple tenants.
            partition_matches = getattr(active_store, "tenant_id", None) == tid
            options: dict[str, Any] = {"provider_id": provider_id}
            if limit is not None and partition_matches:
                options["limit"] = limit + 1
            records = active_store.list_runs(**options)
            visible = [run for run in records if _run_visible_to_tenant(run, active_store, tid)]
            if limit is None:
                return visible, True
            scanned = len(records) if partition_matches else len(visible)
            return _apply_limit(visible, limit), scanned <= limit

        @router.get("/freshness", dependencies=[view_guard])
        def list_external_data_freshness(request: Request) -> dict[str, Any]:
            state = current_cutover_state()
            correlation_id = request.state.correlation_id

            if state["mode"] == CUTOVER_MODE_PLATFORM_PRIMARY:
                # The platform arm is the answer, not a second opinion: this
                # deployment ran no ingestion of its own to report provenance for.
                arm = platform_snapshot_arm(correlation_id)
                return {
                    "freshness": arm["freshness"],
                    "availability": arm["availability"],
                    "correlation_id": correlation_id,
                    "cutover": state,
                }

            active_store = store_for_request(request)
            evidence = active_store.freshness()
            fixture_used = False
            if not evidence and _fixture_freshness_enabled():
                fixture_used = True
                evidence = [
                    SourceFreshnessEvidence(
                        provider_id="listing.partner_feed",
                        source_snapshot_id="snap-expansion-20260628-0100",
                        data_status="FRESH",
                        provider_observed_at=datetime(2026, 6, 28, 9, 0, tzinfo=UTC),
                        ingested_at=datetime(2026, 6, 28, 9, 12, tzinfo=UTC),
                        freshness_sla_seconds=int(timedelta(hours=24).total_seconds()),
                        correlation_id=correlation_id,
                    )
                ]
            availability = (
                {
                    "status": "AVAILABLE",
                    "reason_code": None,
                    "source": "fixture" if fixture_used else "persisted",
                }
                if evidence
                else {
                    "status": "UNAVAILABLE",
                    "reason_code": "NO_PERSISTED_FRESHNESS_EVIDENCE",
                    "source": "persisted",
                }
            )
            payload: dict[str, Any] = {
                "freshness": [item.to_dict() for item in evidence],
                "availability": availability,
                "correlation_id": correlation_id,
                "cutover": state,
            }
            if state["platform_read_enabled"]:
                payload["dual_run"] = platform_snapshot_arm(correlation_id)
            return payload

        @router.get("/ingestion-runs", dependencies=[view_guard])
        def list_ingestion_runs(
            request: Request,
            provider_id: str | None = None,
            limit: int = DEFAULT_EXTERNAL_DATA_LIMIT,
            summary: bool = False,
        ) -> dict[str, Any]:
            if summary:
                _validate_summary_limit(limit)
            active_store, tid = store_for_request_with_tenant(request)
            if summary:
                if not limit:
                    return {"items": [], "count": 0, "history_complete": False}
                runs, complete = _tenant_runs(
                    active_store, tid, provider_id=provider_id, limit=limit
                )
                items = [_summarize_ingestion_run(run) for run in runs]
                return {"items": items, "count": len(items), "history_complete": complete}
            runs, _ = _tenant_runs(active_store, tid, provider_id=provider_id)
            items = [run.to_dict() for run in _apply_limit(runs, limit)]
            return {"items": items, "count": len(items)}

        @router.get("/ingestion-runs/{run_id}", dependencies=[view_guard])
        def get_ingestion_run(run_id: str, request: Request) -> dict[str, Any]:
            active_store, tid = store_for_request_with_tenant(request)
            run = active_store.get(run_id)
            if run is None or not _run_visible_to_tenant(run, active_store, tid):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="ingestion run not found"
                )
            return run.to_dict()

        @router.get("/quarantine", dependencies=[view_guard])
        def list_quarantine(
            request: Request,
            provider_id: str | None = None,
            limit: int = DEFAULT_EXTERNAL_DATA_LIMIT,
            summary: bool = False,
        ) -> dict[str, Any]:
            if summary:
                _validate_summary_limit(limit)
            active_store, tid = store_for_request_with_tenant(request)
            if summary:
                if not limit:
                    return {"items": [], "count": 0, "history_complete": False}
                runs, complete = _tenant_runs(
                    active_store, tid, provider_id=provider_id, limit=MAX_EXTERNAL_DATA_LIMIT
                )
                observed = _summarize_quarantine_records(runs, limit + 1)
                items = _apply_limit(observed, limit)
                return {
                    "items": items,
                    "count": len(items),
                    "history_complete": complete and len(observed) <= limit,
                }
            runs, _ = _tenant_runs(active_store, tid, provider_id=provider_id)
            rows = _full_quarantine_records(runs)
            return {"items": rows, "count": len(rows)}

        @router.post(
            "/ingestion-runs",
            status_code=status.HTTP_202_ACCEPTED,
            dependencies=ingestion_dependencies,
        )
        def trigger_ingestion_run(
            body: IngestionRunPayload,
            request: Request,
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ) -> dict[str, Any]:
            effective_idempotency_key = body.idempotency_key or idempotency_key
            tid = resolve_tenant_id(request)
            try:
                outcome = service.ingest(
                    provider_id=body.provider_id,
                    schedule_id=body.schedule_id,
                    trigger="manual",
                    window_start=_parse_dt(body.window_start),
                    window_end=_parse_dt(body.window_end),
                    correlation_id=request.state.correlation_id,
                    api_idempotency_key=effective_idempotency_key,
                    tenant_id=tid,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Failed to execute tenant ingestion run: {exc}",
                ) from exc
            payload = outcome.record.to_dict()
            payload["created"] = outcome.created
            payload["audit_event_id"] = outcome.audit_event_id
            payload["correlation_id"] = request.state.correlation_id
            return payload

        return router

    __all__ = ["IngestionRunPayload", "create_external_data_router"]
