"""External-data provenance routes.

odayplus no longer fetches external sources, so this module only reads:

- ``GET /external-data/freshness`` reports the published data-platform release
  this deployment consumes.
- ``GET /external-data/ingestion-runs`` and ``/quarantine`` keep serving the
  history of runs odayplus performed before the fetch was retired.
- ``POST /external-data/ingestion-runs`` answers ``410 Gone`` with a code an
  operator can branch on -- a bare ``405`` would read like a routing bug rather
  than a decision. No setting turns it back on.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, NoReturn

from shared.audit import InMemoryAuditLog

try:
    from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
    from pydantic import BaseModel
except ModuleNotFoundError:  # pragma: no cover - optional API dependency
    APIRouter = None  # type: ignore[assignment]
else:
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

    def create_external_data_router(
        *,
        ingestion_run_store: Any | None = None,
        ingestion_run_store_for_tenant: Any | None = None,
        audit_log: InMemoryAuditLog | None = None,
        market_data_facade: Any | None = None,
    ) -> APIRouter:
        from apps.api.app.routes._common import resolve_tenant_id
        from apps.api.oday_api.security.dependencies import build_engine, require_permission
        from shared.api.errors import ApiError
        from shared.auth import Action

        active_audit_log = audit_log or InMemoryAuditLog()
        run_store = (
            ingestion_run_store if ingestion_run_store is not None else InMemoryIngestionRunStore()
        )
        authz_engine = build_engine(audit_log=active_audit_log)

        router = APIRouter(prefix="/external-data", tags=["external-data"])

        def platform_snapshot_arm(correlation_id: str) -> dict[str, Any]:
            """Read the published data-platform snapshot, reporting a failed read.

            A platform-side failure is answered as unavailable evidence, so the
            caller can tell "nothing readable" from "nothing published".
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
            except Exception:  # noqa: BLE001 - reported as unavailable evidence
                return {
                    "freshness": [],
                    "availability": {
                        "status": "UNAVAILABLE",
                        "reason_code": "PLATFORM_SNAPSHOT_READ_FAILED",
                        "source": "data_platform",
                    },
                }
            rows = list(snapshot.get("freshness") or [])
            return {
                "freshness": rows,
                "availability": {
                    "status": "AVAILABLE" if rows else "UNAVAILABLE",
                    "reason_code": None if rows else "NO_PUBLISHED_PLATFORM_SNAPSHOT",
                    "source": "data_platform",
                },
            }

        view_guard = Depends(require_permission("integration", Action.VIEW, engine=authz_engine))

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
            return run_store, tid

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
            correlation_id = request.state.correlation_id
            snapshot = platform_snapshot_arm(correlation_id)
            return {
                "freshness": snapshot["freshness"],
                "availability": snapshot["availability"],
                "correlation_id": correlation_id,
            }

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

        def refuse_retired_ingestion_trigger() -> NoReturn:
            """Answer 410 before the request body or the caller is examined.

            There is nothing to authorize or validate on a retired route, so
            every caller gets the same answer.
            """
            raise ApiError(
                status.HTTP_410_GONE,
                "Manual external-data ingestion is decommissioned; this API cannot "
                "fetch external sources.",
                code="external_fetch_decommissioned",
                next_action=(
                    "Read the published dataset through the market data facade. "
                    "The GET routes on this prefix still serve the provenance of "
                    "runs ingested before the retirement."
                ),
            )

        @router.post(
            "/ingestion-runs",
            status_code=status.HTTP_202_ACCEPTED,
            dependencies=[Depends(refuse_retired_ingestion_trigger)],
        )
        def trigger_ingestion_run(
            body: IngestionRunPayload,
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ) -> dict[str, Any]:
            # Declared only to keep the published OpenAPI operation unchanged.
            refuse_retired_ingestion_trigger()

        return router

    __all__ = ["IngestionRunPayload", "create_external_data_router"]
