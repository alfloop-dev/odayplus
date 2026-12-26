from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from apps.api.oday_api.runtime_mode import live_data_required
from modules.forecastops.application.root_cause_evidence import ScopedDiagnosticEvidenceReader
from modules.forecastops.domain.root_cause import (
    DiagnosticEvidenceDenied,
    DiagnosticEvidenceUnavailable,
)
from modules.opsboard.application.store_ops import (
    DurableStoreOpsRepository,
    StoreOpsConcurrentWriteConflict,
    StoreOpsConflict,
    StoreOpsLiveDataUnavailable,
    StoreOpsNotFound,
    StoreOpsPolicyError,
    StoreOpsService,
)
from modules.opsboard.application.store_ops_audit_delivery import StoreOpsAuditDelivery
from modules.opsboard.application.store_ops_forecast import (
    current_issue_forecast,
    render_forecast_report,
    with_root_cause,
)
from modules.opsboard.application.store_ops_native_summary import native_store_summary
from modules.opsboard.application.store_ops_scope import ScopedStoreOpsRepository, binding_hash
from modules.opsboard.audit.application.evidence_artifact import EvidenceArtifactUnavailable
from modules.opsboard.domain.r4_dtos import AttachmentUploadRequest
from shared.audit import AuditEvent, InMemoryAuditLog
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore

_FORECAST_READS = frozenset({"store_ops.issue_evidence", "store_ops.issue_forecast_report"})
_STORE_OPS_PRINCIPAL_PRECONDITIONS = {"parameters": [{
    "name": name, "in": "header", "required": False, "schema": {"type": "string"},
    "description": f"Expected {subject} of the captured view. Live mode rejects duplicates or invalid values with 422 and a different verified principal with 409, before storage. This never selects or authorizes a principal.",
} for name, subject in [("If-Actor-Match", "account"), ("If-Tenant-Match", "tenant")]]}


class StoreOpsTransitionPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    issueId: str | None = None
    issueTitle: str | None = None
    storeId: str | None = None
    storeName: str | None = None
    actorRoleId: str | None = None
    actorName: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class StoreOpsCameraPurposePayload(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    issueId: str | None = None
    issueTitle: str | None = None
    storeId: str | None = None
    storeName: str | None = None
    purpose: str
    cameraLocation: str | None = None
    timeWindow: str | None = None
    retentionHours: int | None = None
    privacyAcknowledged: bool = False
    auditNote: str | None = None
    actorRoleId: str | None = None
    actorName: str | None = None


def _live_data_required(explicit: bool | None) -> bool:
    if explicit is not None:
        return explicit
    return live_data_required()


def create_operator_store_ops_router(
    *,
    repository: Any = None,
    store_repository: Any = None,
    machine_repository: Any = None,
    forecastops_repository: Any = None,
    diagnostic_evidence_reader_factory: Callable[[], ScopedDiagnosticEvidenceReader] | None = None,
    delivery_job_queue: Any = None,
    audit_log: InMemoryAuditLog | None = None,
    require_live_data: bool | None = None,
) -> APIRouter:
    from apps.api.oday_api.security.dependencies import (
        OPERATOR_CONSOLE_RESOURCE,
        OPERATOR_TENANT_ID,
        build_engine,
        check_captured_principal,
        require_operator_permission,
    )
    from shared.auth import Action

    active_audit_log = audit_log or InMemoryAuditLog()
    authz_engine = build_engine(audit_log=active_audit_log)
    live_required = _live_data_required(require_live_data)
    guard_tenant_id = None if live_required else OPERATOR_TENANT_ID
    read_guard = require_operator_permission(
        OPERATOR_CONSOLE_RESOURCE,
        Action.VIEW,
        tenant_id=guard_tenant_id,
        engine=authz_engine,
    )
    write_guard = require_operator_permission(
        "intervention",
        Action.CREATE,
        tenant_id=guard_tenant_id,
        engine=authz_engine,
    )
    service = StoreOpsService(
        repository=repository,
        audit_log=active_audit_log,
        require_live_data=live_required,
    )
    router = APIRouter(prefix="/operator/store-ops", tags=["operator-store-ops"])

    def call_service(
        request: Request, operation: str, method: Any, *args: Any, **kwargs: Any
    ) -> Any:
        try:
            if not live_required:
                if operation == "store_ops.issue_forecast_report":
                    raise HTTPException(status_code=503, detail="FORECAST_REPORT_UNAVAILABLE")
                return method(*args, **kwargs)
            principal = getattr(request.state, "operator_principal", None)
            scope = getattr(principal, "scope", None)
            tenant_id = str(getattr(scope, "tenant_id", "") or "").strip()
            subject_id = str(getattr(principal, "subject_id", "") or "").strip()
            if not tenant_id or not subject_id or not getattr(principal, "authenticated", False):
                raise HTTPException(
                    status_code=403, detail="verified Store Ops principal scope is required"
                )
            check_captured_principal(request, actor=subject_id, tenant=tenant_id, error_prefix="STORE_OPS")
            document_store = getattr(repository, "_store", None)
            engine = getattr(document_store, "engine", None)
            if (
                document_store is None
                or store_repository is None
                or not callable(getattr(engine, "transaction", None))
                or str(getattr(engine, "dialect", "")).lower() != "postgresql"
            ):
                raise StoreOpsLiveDataUnavailable(
                    "Store Ops scoped PostgreSQL repositories are not configured"
                )
            bound_tenant = getattr(document_store, "tenant_id", None)
            repository_tenant = getattr(repository, "tenant_id", None)
            if any(value is not None and value != tenant_id for value in (bound_tenant, repository_tenant)):
                raise StoreOpsLiveDataUnavailable("Store Ops repository belongs to another tenant")
            scoped_store = (
                document_store
                if bound_tenant
                else TenantScopedDocumentStore(document_store, tenant_id)
            )
            binding = {
                "tenant_id": tenant_id,
                "subject_id": subject_id,
                "roles": sorted(role.value for role in principal.roles),
                "brand_ids": sorted(scope.brand_ids),
                "region_ids": sorted(scope.region_ids),
                "store_ids": sorted(scope.store_ids),
                "clearance": scope.clearance.value,
                "assigned_area_ids": sorted(scope.assigned_area_ids),
                "heat_zone_ids": sorted(scope.heat_zone_ids),
                "modules": sorted(scope.modules),
            }
            if "actor_name" in kwargs:
                kwargs["actor_name"] = subject_id
            if "actor_role_id" in kwargs:
                kwargs["actor_role_id"] = _store_ops_role_from_request(
                    request, str(getattr(request.state, "operator_role_id", ""))
                )
            if "tenant_id" in kwargs:
                kwargs["tenant_id"] = tenant_id
            if "user_roles" in kwargs:
                kwargs["user_roles"] = binding["roles"]
            if isinstance(kwargs.get("payload"), dict):
                kwargs["payload"] = {
                    key: value
                    for key, value in kwargs["payload"].items()
                    if key not in {"actorName", "actorRoleId"}
                }
            fingerprint = binding_hash(
                [
                    operation,
                    list(args),
                    {
                        key: value
                        for key, value in kwargs.items()
                        if key not in {"correlation_id", "idempotency_key"}
                    },
                ]
            )
            # The report is this same authorized evidence read, rendered.
            report = {key: kwargs.pop(key) for key in (
                "report_format", "expected_output_id", "expected_forecast_version",
            )} if operation == "store_ops.issue_forecast_report" else None
            sink = getattr(active_audit_log, "_worm_sink", None)
            delivery = StoreOpsAuditDelivery(scoped_store, sink, delivery_job_queue) if sink is not None else None
            audit = _TenantStoreOpsAudit(active_audit_log, engine, tenant_id, subject_id, delivery)
            with engine.transaction():
                engine.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                    ("operator.store_ops:" + tenant_id,),
                )
                stores = store_repository.list_stores(
                    tenant_id=tenant_id,
                    brand_ids=tuple(scope.brand_ids),
                    region_codes=tuple(scope.region_ids),
                    store_ids=tuple(scope.store_ids),
                )
                scoped_repository = ScopedStoreOpsRepository(
                    DurableStoreOpsRepository(scoped_store),
                    store_ids=frozenset(str(store.store_id) for store in stores),
                    subject_id=subject_id,
                    scope_hash=binding_hash(binding),
                    request_hash=fingerprint,
                    operation=operation,
                )
                scoped_service = StoreOpsService(
                    repository=scoped_repository, audit_log=audit, require_live_data=True,
                    actor_subject_id=subject_id,
                    forecastops_repository=forecastops_repository, tenant_id=tenant_id,
                )
                issue_id = kwargs.get("issue_id") or (args[0] if args else None)
                if issue_id is not None:
                    # Authorize the current record before even looking up a
                    # receipt; scope reduction cannot reveal an old response.
                    scoped_service.get_issue(str(issue_id))
                result = getattr(scoped_service, method.__name__)(*args, **kwargs)
                if operation == "store_ops.issue":
                    stored_tenant_id = result.get("tenantId")
                    if stored_tenant_id is not None and stored_tenant_id != scoped_store.tenant_id:
                        raise StoreOpsLiveDataUnavailable("Store Ops issue belongs to another tenant")
                    result["tenantId"] = scoped_store.tenant_id
                if operation in _FORECAST_READS and isinstance(result, dict):
                    # Read the exact saved forecast only after current issue/store
                    # authorization. This never changes the workflow aggregate.
                    result["forecast"] = current_issue_forecast(
                        issue=result["issue"], tenant_id=tenant_id,
                        repository=forecastops_repository, engine=engine,
                    )
                if isinstance(result, dict) and result.get("idempotentReplay") is True:
                    result.update(scoped_service.snapshot())
                    if issue_id is not None:
                        result["issue"] = scoped_service.get_issue(str(issue_id))
                if operation in {"store_ops.issues", "store_ops.summary"} and isinstance(result, dict):
                    # Enrich this authorized read only. Never persist native facts
                    # into the workflow aggregate or trust its copied store metadata.
                    native_stores = {store.store_id: store for store in stores}
                    observed_at = datetime.now(UTC)
                    for card in result.get("stores", []):
                        card["nativeSummary"] = native_store_summary(
                            native_stores.get(card["id"]),
                            store_id=card["id"], tenant_id=tenant_id,
                            brand_ids=tuple(scope.brand_ids),
                            region_codes=tuple(scope.region_ids),
                            store_ids=tuple(scope.store_ids),
                            engine=engine, store_repository=store_repository,
                            machine_repository=machine_repository, as_of=observed_at,
                        )
                if not audit.recorded:
                    for event in scoped_repository.new_audits:
                        audit.record(
                            AuditEvent(
                                event_type="operator.store_ops." + event["action"],
                                actor=subject_id,
                                action=event["action"],
                                resource="operator/store-ops/issues/" + event["targetId"],
                                outcome="accepted",
                                correlation_id=request.state.correlation_id,
                                metadata={**event["metadata"], "workflowAuditId": event["id"]},
                            )
                        )
            if (
                operation in _FORECAST_READS and isinstance(result, dict)
                and diagnostic_evidence_reader_factory is not None
                and result["forecast"].get("status") == "recorded"
            ):
                # Stage C judgement in the reader's own transaction, after this
                # authorized read committed: a reader SQL failure cannot abort
                # the Store Ops transaction. The reader re-checks current scope;
                # the projection shows only a judgement of this exact Forecast.
                assessment = None
                try:
                    reader = diagnostic_evidence_reader_factory()
                    if type(reader) is ScopedDiagnosticEvidenceReader and reader.engine is engine:
                        assessment = reader.assess_current(
                            principal=principal, issue_id=result["forecast"]["issueId"],
                            correlation_id=request.state.correlation_id,
                        )
                except (DiagnosticEvidenceDenied, DiagnosticEvidenceUnavailable):
                    assessment = None
                result["forecast"] = with_root_cause(result["forecast"], assessment, tenant_id=tenant_id)
            if report is not None:
                forecast = result["forecast"]
                if forecast.get("status") != "recorded":
                    raise HTTPException(status_code=503, detail="FORECAST_REPORT_UNAVAILABLE")
                output_id = forecast["data"]["forecastOutputId"]
                version = forecast["data"]["forecastVersion"]
                if (report["expected_output_id"] not in (None, output_id)
                        or report["expected_forecast_version"] not in (None, version)):
                    raise HTTPException(status_code=409, detail="FORECAST_REPORT_VERSION_MISMATCH")
                try:
                    artifact, canonical_sha256 = render_forecast_report(forecast, report["report_format"])
                except (EvidenceArtifactUnavailable, ImportError, OSError, ValueError) as exc:
                    raise HTTPException(status_code=503, detail="FORECAST_REPORT_FORMAT_UNAVAILABLE") from exc
                # No bytes leave without a committed download audit.
                with engine.transaction():
                    audit.record(AuditEvent(
                        event_type="operator.store_ops.forecast_report_downloaded.v1",
                        actor=subject_id, action="export",
                        resource=f"operator/store-ops/issues/{issue_id}/forecast/report",
                        outcome="response_generated",
                        correlation_id=request.state.correlation_id,
                        metadata={
                            "tenant_id": tenant_id, "issue_id": issue_id,
                            "store_id": forecast["storeId"],
                            "forecast_output_id": output_id, "forecast_version": version,
                            "format": report["report_format"],
                            "canonical_json_sha256": canonical_sha256,
                            "artifact_sha256": artifact.sha256,
                            "artifact_bytes": len(artifact.content),
                            "external_acknowledged": False,
                        },
                    ))
                result = {
                    "artifact": artifact, "canonical_sha256": canonical_sha256,
                    "store_id": forecast["storeId"], "forecast_version": version,
                    "format": report["report_format"],
                }
            if delivery is not None:
                # Delivery metadata belongs to response envelopes, not raw
                # issue or attachment dictionaries returned by the service.
                attach_delivery_status = operation in {
                    "store_ops.summary", "store_ops.issues", "store_ops.issue_evidence",
                    "store_ops.delete_attachment", "store_ops.transition", "store_ops.camera_purpose",
                }
                try:
                    delivery_status = delivery.deliver_pending()
                    if attach_delivery_status and isinstance(result, dict):
                        result["auditDelivery"] = delivery_status
                except Exception:
                    # The business transaction has committed. Delivery status
                    # loss cannot turn it into a fictitious write rejection.
                    if attach_delivery_status and isinstance(result, dict):
                        result["auditDelivery"] = {"status": "pending", "pending": None, "retryable": True}
            return result
        except StoreOpsConcurrentWriteConflict as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "STORE_OPS_CONCURRENT_WRITE",
                    "operation": operation,
                    "message": str(exc),
                },
            ) from exc
        except StoreOpsLiveDataUnavailable as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "STORE_OPS_LIVE_DATA_UNAVAILABLE",
                    "operation": operation,
                    "message": str(exc),
                },
            ) from exc
        except StoreOpsConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/summary", dependencies=[Depends(read_guard)])
    def get_summary(request: Request) -> dict[str, Any]:
        snapshot = call_service(request, "store_ops.summary", service.snapshot)
        return {
            "fourLightSummary": snapshot["fourLightSummary"],
            "stores": snapshot["stores"],
            **({"healthAvailability": snapshot["healthAvailability"]}
               if "healthAvailability" in snapshot else {}),
            "correlation_id": request.state.correlation_id,
        }

    @router.get("/issues", dependencies=[Depends(read_guard)])
    def list_issues(
        request: Request,
        query: str | None = None,
        statuses: Annotated[list[str] | None, Query()] = None,
        sources: Annotated[list[str] | None, Query()] = None,
        severities: Annotated[list[str] | None, Query()] = None,
        mineOnly: bool = False,
        roleId: str = "opsLead",
        light: Literal["demand", "operations", "staffing", "margin"] | None = None,
        lightStatus: Literal["green", "yellow", "red"] | None = None,
    ) -> dict[str, Any]:
        snapshot = call_service(
            request,
            "store_ops.issues",
            service.snapshot,
            query=query,
            statuses=statuses or (),
            sources=sources or (),
            severities=severities or (),
            mine_only=mineOnly,
            role_id=_store_ops_role_from_request(request, roleId),
            light=light,
            light_status=lightStatus,
        )
        snapshot["correlation_id"] = request.state.correlation_id
        return snapshot

    @router.get("/issues/{issue_id}", dependencies=[Depends(read_guard)])
    def get_issue(issue_id: str, request: Request) -> dict[str, Any]:
        try:
            return {
                "issue": call_service(
                    request,
                    "store_ops.issue",
                    service.get_issue,
                    issue_id,
                ),
                "correlation_id": request.state.correlation_id,
            }
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @router.get("/issues/{issue_id}/evidence", dependencies=[Depends(read_guard)])
    def get_issue_evidence(issue_id: str, request: Request) -> dict[str, Any]:
        try:
            result = call_service(
                request,
                "store_ops.issue_evidence",
                service.issue_evidence,
                issue_id,
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        result["correlation_id"] = request.state.correlation_id
        return result

    @router.get("/issues/{issue_id}/forecast/report", dependencies=[Depends(read_guard)])
    def download_issue_forecast_report(
        issue_id: str,
        request: Request,
        format: Literal["json", "csv", "pdf"] = "json",
        expected_output_id: str | None = None,
        expected_forecast_version: int | None = None,
    ) -> Response:
        try:
            result = call_service(
                request,
                "store_ops.issue_forecast_report",
                service.issue_evidence,
                issue_id,
                report_format=format,
                expected_output_id=expected_output_id,
                expected_forecast_version=expected_forecast_version,
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        artifact = result["artifact"]
        safe_store = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(result["store_id"]))
        filename = f"forecast-{safe_store}-v{result['forecast_version']}.{result['format']}"
        return Response(
            content=artifact.content,
            media_type=artifact.media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-SHA256": artifact.sha256,
                "ETag": f'"{artifact.sha256}:{result["canonical_sha256"]}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )

    @router.get("/issues/{issue_id}/attachments", dependencies=[Depends(read_guard)])
    def list_issue_attachments(
        issue_id: str,
        request: Request,
        masking_profile: str = Header(default="masked", alias="X-Masking-Profile"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_tenant_id: str | None = Header(default="tenant-a", alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        user_roles = [r.strip() for r in x_roles.split(",")] if x_roles else []
        try:
            attachments = call_service(
                request,
                "store_ops.list_attachments",
                service.list_attachments,
                issue_id=issue_id,
                masking_profile=masking_profile,
                user_roles=user_roles,
                tenant_id=x_tenant_id,
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        return {
            "issueId": issue_id,
            "attachments": attachments,
            "count": len(attachments),
            "correlation_id": request.state.correlation_id,
        }

    @router.post(
        "/issues/{issue_id}/attachments",
        dependencies=[Depends(write_guard)],
    )
    def upload_issue_attachment(
        issue_id: str,
        body: AttachmentUploadRequest,
        request: Request,
        x_tenant_id: str | None = Header(default="tenant-a", alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            attachment = call_service(
                request,
                "store_ops.add_attachment",
                service.add_attachment,
                issue_id=issue_id,
                payload=body.model_dump(exclude_none=True),
                actor_role_id=body.actorRoleId or "opsLead",
                actor_name=body.actorName or _actor_name_from_role(body.actorRoleId),
                tenant_id=x_tenant_id or "tenant-a",
                correlation_id=request.state.correlation_id,
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except StoreOpsPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        attachment["correlation_id"] = request.state.correlation_id
        return attachment

    @router.get(
        "/issues/{issue_id}/attachments/{attachment_id}", dependencies=[Depends(read_guard)]
    )
    def get_issue_attachment(
        issue_id: str,
        attachment_id: str,
        request: Request,
        masking_profile: str = Header(default="masked", alias="X-Masking-Profile"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_tenant_id: str | None = Header(default="tenant-a", alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        user_roles = [r.strip() for r in x_roles.split(",")] if x_roles else []
        try:
            attachment = call_service(
                request,
                "store_ops.get_attachment",
                service.get_attachment,
                issue_id=issue_id,
                attachment_id=attachment_id,
                masking_profile=masking_profile,
                user_roles=user_roles,
                tenant_id=x_tenant_id,
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        attachment["correlation_id"] = request.state.correlation_id
        return attachment

    @router.get(
        "/issues/{issue_id}/attachments/{attachment_id}/download",
        dependencies=[Depends(read_guard)],
    )
    def download_issue_attachment(
        issue_id: str,
        attachment_id: str,
        request: Request,
        masking_profile: str = Header(default="masked", alias="X-Masking-Profile"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_tenant_id: str | None = Header(default="tenant-a", alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        user_roles = [r.strip() for r in x_roles.split(",")] if x_roles else []
        try:
            attachment = call_service(
                request,
                "store_ops.download_attachment",
                service.download_attachment,
                issue_id=issue_id,
                attachment_id=attachment_id,
                masking_profile=masking_profile,
                user_roles=user_roles,
                tenant_id=x_tenant_id,
                actor_role_id=None,
                actor_name=None,
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        attachment["correlation_id"] = request.state.correlation_id
        return attachment

    @router.delete(
        "/issues/{issue_id}/attachments/{attachment_id}",
        dependencies=[Depends(write_guard)],
    )
    def delete_issue_attachment(
        issue_id: str,
        attachment_id: str,
        request: Request,
        actor_role_id: str = Header(default="opsLead", alias="X-Actor-Role-Id"),
        x_tenant_id: str | None = Header(default="tenant-a", alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            result = call_service(
                request,
                "store_ops.delete_attachment",
                service.delete_attachment,
                issue_id=issue_id,
                attachment_id=attachment_id,
                actor_role_id=actor_role_id,
                actor_name=_actor_name_from_role(actor_role_id),
                tenant_id=x_tenant_id or "tenant-a",
                correlation_id=request.state.correlation_id,
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        result["correlation_id"] = request.state.correlation_id
        return result

    @router.post(
        "/issues/{issue_id}/{action_type}",
        dependencies=[Depends(write_guard)],
        openapi_extra=_STORE_OPS_PRINCIPAL_PRECONDITIONS,
    )
    def transition_issue(
        issue_id: str,
        action_type: str,
        body: StoreOpsTransitionPayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            if action_type == "camera-purpose":
                return call_service(
                    request,
                    "store_ops.camera_purpose",
                    service.record_camera_purpose,
                    issue_id=issue_id,
                    payload=body.model_dump(exclude_none=True),
                    idempotency_key=idempotency_key,
                    correlation_id=request.state.correlation_id,
                    actor_role_id=body.actorRoleId or "opsLead",
                    actor_name=body.actorName or _actor_name_from_role(body.actorRoleId),
                )
            return call_service(
                request,
                "store_ops.transition",
                service.transition_issue,
                issue_id=issue_id,
                action_type=action_type,
                payload=body.model_dump(exclude_none=True),
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
                actor_role_id=body.actorRoleId or "opsLead",
                actor_name=body.actorName or _actor_name_from_role(body.actorRoleId),
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except StoreOpsConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except StoreOpsPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/issues/{issue_id}/camera-purpose",
        dependencies=[Depends(write_guard)],
        openapi_extra=_STORE_OPS_PRINCIPAL_PRECONDITIONS,
    )
    def record_camera_purpose(
        issue_id: str,
        body: StoreOpsCameraPurposePayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            return call_service(
                request,
                "store_ops.camera_purpose",
                service.record_camera_purpose,
                issue_id=issue_id,
                payload=body.model_dump(exclude_none=True),
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
                actor_role_id=body.actorRoleId or "opsLead",
                actor_name=body.actorName or _actor_name_from_role(body.actorRoleId),
            )
        except StoreOpsNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except StoreOpsConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except StoreOpsPolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return router


class _TenantStoreOpsAudit:
    """Keep command audits on the same engine/transaction as the state write."""

    def __init__(
        self, audit_log: Any, engine: Any, tenant_id: str, subject_id: str, delivery: Any = None
    ) -> None:
        self._audit_log = audit_log
        self._engine = engine
        self._tenant_id = tenant_id
        self._subject_id = subject_id
        self._delivery = delivery
        self.recorded = 0

    def record(self, event: AuditEvent) -> AuditEvent:
        if getattr(self._audit_log, "_engine", None) is not self._engine:
            raise StoreOpsLiveDataUnavailable(
                "Store Ops command requires a transactional PostgreSQL audit sink"
            )
        event = replace(
            event,
            actor=self._subject_id,
            metadata={
                **event.metadata,
                "tenant_id": self._tenant_id,
                "actor_subject_id": self._subject_id,
            },
        )
        try:
            if self._delivery is not None:
                with self._audit_log.transactional_worm_sink(self._delivery):
                    recorded = self._audit_log.record(event)
            else:
                recorded = self._audit_log.record(event)
        except Exception as exc:
            raise StoreOpsLiveDataUnavailable(
                "Store Ops command audit could not be committed"
            ) from exc
        self.recorded += 1
        return recorded


def _actor_name_from_role(role_id: str | None) -> str:
    return {
        "opsLead": "營運主管",
        "supportLead": "客服主管",
        "facilitiesLead": "工務主任",
        "marketingManager": "行銷經理",
        "expansionManager": "展店經理",
        "auditPm": "PM／稽核",
    }.get(role_id or "opsLead", "Operator")


def _store_ops_role_from_request(request: Request, fallback: str) -> str:
    role_id = getattr(request.state, "operator_role_id", None)
    return {
        "ops-lead": "opsLead",
        "cs-lead": "supportLead",
        "field-lead": "facilitiesLead",
        "marketing-manager": "marketingManager",
        "expansion-manager": "expansionManager",
        "pm-audit": "auditPm",
    }.get(role_id or "", fallback)


__all__ = ["create_operator_store_ops_router"]
