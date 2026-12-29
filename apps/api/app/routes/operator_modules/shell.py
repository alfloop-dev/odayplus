"""Operator Console shell sub-router.

Owns: /operator/bootstrap, /operator/today, /operator/search (legacy console
reads) plus the product-shell surface added by ODP-PGAP-SHELL-001 —
/operator/shell/{home,tasks,notifications,search,admin,settings,franchisee}.

Not touching: issues, approvals, evidence, seed sub-routers.
Composes with: create_operator_router() in operator.py, which owns every guard.

Guard contract (all required — an orphaned sub-router must fail loudly at
construction rather than fail open):

- require_view_permission_fn       → operator_console VIEW
- require_write_permission_fn      → operator_console UPDATE
- require_admin_permission_fn      → operator_console UPDATE (admin surface;
  ShellService additionally enforces the ops-lead product rule and answers 403)
- require_franchisee_view_fn       → franchisee_portal VIEW
- require_franchisee_write_fn      → franchisee_portal CREATE

The franchisee guards deliberately do *not* use require_operator_permission:
Role.FRANCHISEE maps to no Operator Console role, so that factory would deny
every franchisee at operator.role. The franchisee surface is a separate
resource with its own grants.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from apps.api.oday_api.security.dependencies import (
    OPERATOR_NETWORK_READ_RESOURCE,
    operator_permission_decision,
)
from modules.listing.application.intake_authorization import authorize_intake_action
from modules.opsboard.application.operator_live_repository import OperatorLiveRepositoryError
from modules.opsboard.application.operator_state import OperatorStateService
from modules.opsboard.application.shell import (
    ShellConflict,
    ShellForbidden,
    ShellNotFound,
    ShellPolicyError,
    ShellService,
)
from shared.auth import Action, DataClassification, Principal, ResourceDescriptor, rbac_allows


def project_operator_navigation(
    envelope: dict[str, Any], request: Request,
) -> dict[str, Any]:
    """Project nav from the verified principal, not a shared display persona.

    Use the same Operator resource decision and intake collection authorization
    as the reads behind each tab. This does not load data or bypass API guards.
    """
    principal = request.state.operator_principal

    def can_read(resource_type: str, *, scoped: bool = False) -> bool:
        return operator_permission_decision(
            principal,
            ResourceDescriptor(
                type=resource_type,
                tenant_id=principal.tenant_id,
                module="operator_console",
                data_classification=DataClassification.CONFIDENTIAL,
            ),
            Action.VIEW,
            scoped_read_resource=OPERATOR_NETWORK_READ_RESOURCE if scoped else None,
        ).allowed

    listing_read = can_read("listing", scoped=True)
    if listing_read:
        try:
            authorize_intake_action(
                principal, "view", tenant_id=principal.tenant_id,
                operator_role_id=request.state.operator_role_id,
            )
        except HTTPException:
            listing_read = False
    scoring_read = can_read("sitescore", scoped=True)
    # Rebalance has no operator_network alternative; composition uses the
    # general HeatZone router's type-level RBAC, not the Operator read grant.
    tab_access = {
        "areas": listing_read,
        "radar": listing_read,
        "candidates": scoring_read,
        "score": scoring_read,
        "compare": scoring_read,
        "review": scoring_read,
        "rebalance": can_read("listing"),
        "composition": rbac_allows(principal, "heatzone", Action.VIEW),
    }
    allowed_tabs = [tab for tab, allowed in tab_access.items() if allowed]
    console_read = can_read("operator_console")
    allowed_workspaces = [
        workspace["id"] for workspace in envelope["navigation"]["workspaces"]
        if (bool(allowed_tabs) if workspace["id"] == "network" else console_read)
    ]
    envelope["navigation"]["allowedWorkspaces"] = allowed_workspaces
    envelope["navigation"]["allowedTabs"] = {"network": allowed_tabs}
    for workspace in envelope["navigation"]["workspaces"]:
        workspace["allowed"] = workspace["id"] in allowed_workspaces
    # Personas remain labels, never a substitute for the principal's grants.
    for role in [envelope["meta"]["role"], *envelope["navigation"]["roles"]]:
        role["allowedWorkspaces"] = list(allowed_workspaces)
    return envelope

# ----------------------------------------------------------------------
# Request bodies
# ----------------------------------------------------------------------


class TaskAssignRequest(BaseModel):
    """Assign a Task Center task to a role/subject."""

    assigneeId: str = Field(min_length=1)
    assigneeName: str | None = None
    slaDueAt: str | None = None


class NotificationPreferencesRequest(BaseModel):
    """Per-role notification delivery preferences."""

    channels: dict[str, bool]
    severityFloor: str = "info"
    digest: str = "immediate"


class RoleWorkspacesRequest(BaseModel):
    """Override a role's workspace grants (high-risk, audited)."""

    allowedWorkspaces: list[str]


class SettingsRequest(BaseModel):
    """Workspace settings patch."""

    values: dict[str, Any]


class FranchiseeAcknowledgeRequest(BaseModel):
    """Franchisee acknowledgement of a notification."""

    notificationId: str = Field(min_length=1)
    storeId: str | None = None


class FranchiseeReportAttachmentInput(BaseModel):
    """Bounded photo attachment uploaded with a franchisee field report."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    fileType: str = Field(min_length=1, max_length=128)
    contentBase64: SecretStr


class FranchiseeReportRequest(BaseModel):
    """Franchisee field report."""

    category: str = Field(min_length=1)
    message: str = Field(min_length=1)
    storeId: str | None = None
    attachments: list[FranchiseeReportAttachmentInput] | None = None


_SAFE_FILENAME_CHAR = re.compile(r"[^A-Za-z0-9._-]")


def _safe_content_disposition_filename(filename: str, attachment_id: str) -> str:
    cleaned = _SAFE_FILENAME_CHAR.sub("_", filename).lstrip(".")
    if not cleaned or cleaned in {".", ".."}:
        return f"attachment-{attachment_id}.bin"
    return cleaned[:128]


def _verify_if_actor_match(
    request: Request,
    *,
    principal: Principal,
    if_actor_match: str | None,
    required: bool,
) -> None:
    raw_headers = request.headers.getlist("if-actor-match")
    if len(raw_headers) > 1:
        raise HTTPException(
            status_code=422,
            detail="duplicate If-Actor-Match header is not allowed",
        )
    expected = (if_actor_match or "").strip()
    if not expected:
        if required:
            raise HTTPException(
                status_code=status.HTTP_428_PRECONDITION_REQUIRED,
                detail="If-Actor-Match header is required when uploading report attachments",
            )
        if if_actor_match is not None:
            raise HTTPException(
                status_code=422,
                detail="If-Actor-Match header must not be blank",
            )
        return
    if expected != principal.subject_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="If-Actor-Match does not match current authenticated actor",
        )


def _context(
    *,
    x_operator_role: str | None,
    x_subject_id: str | None,
    x_roles: str | None,
    x_correlation_id: str | None,
) -> dict[str, str | None]:
    return {
        "role_id": x_operator_role,
        "subject_id": x_subject_id,
        "system_roles": x_roles,
        "correlation_id": x_correlation_id,
    }


def _context_from_request(
    request: Request,
    *,
    x_operator_role: str | None,
    x_subject_id: str | None,
    x_roles: str | None,
    x_correlation_id: str | None,
) -> dict[str, str | None]:
    return _context(
        x_operator_role=getattr(request.state, "operator_role_id", None) or x_operator_role,
        x_subject_id=getattr(request.state, "operator_subject_id", None) or x_subject_id,
        x_roles=getattr(request.state, "operator_system_roles", None) or x_roles,
        x_correlation_id=getattr(request.state, "correlation_id", None) or x_correlation_id,
    )


def _translate(exc: Exception) -> HTTPException:
    """Map application errors onto the HTTP contract."""
    if isinstance(exc, ShellNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ShellConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, ShellForbidden):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


_SHELL_ERRORS = (ShellNotFound, ShellConflict, ShellForbidden, ShellPolicyError)


def create_shell_sub_router(
    state_service: OperatorStateService,
    *,
    require_view_permission_fn: Callable[..., object],
    require_write_permission_fn: Callable[..., object],
    require_admin_permission_fn: Callable[..., object],
    require_franchisee_view_fn: Callable[..., object],
    require_franchisee_write_fn: Callable[..., object],
    authorize_franchisee_store_fn: Callable[
        [Request, Principal, Action, str | None], str
    ],
    shell_service: ShellService | None = None,
    shell_service_resolver: Callable[[Request, str | None], ShellService] | None = None,
    include_legacy_reads: bool = True,
) -> APIRouter:
    """Return the shell sub-router (console reads + product-shell surface)."""
    if shell_service is not None and shell_service_resolver is not None:
        raise ValueError("shell_service and shell_service_resolver are mutually exclusive")

    router = APIRouter()
    legacy_router = APIRouter()
    shell = shell_service or ShellService(state_service)

    def shell_for(
        request: Request,
        *,
        effective_store_id: str | None = None,
    ) -> ShellService:
        return (
            shell_service_resolver(request, effective_store_id)
            if shell_service_resolver is not None
            else shell
        )

    # ------------------------------------------------------------------
    # Legacy Operator Console reads (principal-projected navigation)
    # ------------------------------------------------------------------

    def today_for(request: Request, **context: Any) -> dict[str, Any]:
        return project_operator_navigation(state_service.get_today(**context), request)

    @legacy_router.get("/bootstrap", dependencies=[Depends(require_view_permission_fn)])
    def bootstrap(
        request: Request,
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return the full operator console bootstrap payload."""
        return today_for(request,
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            )
        )

    @legacy_router.get("/today", dependencies=[Depends(require_view_permission_fn)])
    def get_today(
        request: Request,
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return today's operational snapshot (alias of bootstrap for FE compat)."""
        return today_for(request,
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            )
        )

    @legacy_router.get("/search", dependencies=[Depends(require_view_permission_fn)])
    def search(
        request: Request,
        q: str = Query(default=""),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return role-aware command/search results with API deep-link targets."""
        return state_service.search(
            q,
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            ),
        )

    if include_legacy_reads:
        router.include_router(legacy_router)

    # ------------------------------------------------------------------
    # Product shell — Home
    # ------------------------------------------------------------------

    @router.get("/shell/home", dependencies=[Depends(require_view_permission_fn)])
    def shell_home(
        request: Request,
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return the aggregated first screen for the acting role."""
        return shell_for(request).get_home(
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            )
        )

    # ------------------------------------------------------------------
    # Product shell — Task Center
    # ------------------------------------------------------------------

    @router.get("/shell/tasks", dependencies=[Depends(require_view_permission_fn)])
    def shell_tasks(
        request: Request,
        sla: str | None = Query(default=None),
        assignee: str | None = Query(default=None),
        task_status: str | None = Query(default=None, alias="status"),
        task_id: str | None = Query(default=None, alias="taskId"),
        request_key: str | None = Query(default=None, alias="requestKey"),
        view: Literal["all", "assigned", "approvals", "initiated", "completed"] | None = Query(default=None),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return the Task Center list with SLA/assignee filters and deep links."""
        return shell_for(request).get_tasks(
            view=view,
            sla=sla,
            assignee=assignee,
            status=task_status,
            task_id=task_id,
            request_key=request_key,
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            ),
        )

    @router.post(
        "/shell/tasks/{task_id}/assignment",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def shell_assign_task(
        task_id: str,
        body: TaskAssignRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Durably assign a task. Governed, audited, idempotent."""
        try:
            return shell_for(request).assign_task(
                task_id=task_id,
                assignee_id=body.assigneeId,
                assignee_name=body.assigneeName,
                sla_due_at=body.slaDueAt,
                idempotency_key=idempotency_key,
                **_context_from_request(
                    request,
                    x_operator_role=x_operator_role,
                    x_subject_id=x_subject_id,
                    x_roles=x_roles,
                    x_correlation_id=x_correlation_id,
                ),
            )
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    # ------------------------------------------------------------------
    # Product shell — Notifications
    # ------------------------------------------------------------------

    @router.get("/shell/notifications", dependencies=[Depends(require_view_permission_fn)])
    def shell_notifications(
        request: Request,
        severity: str | None = Query(default=None),
        acknowledged: bool | None = Query(default=None),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return the durable notification inbox for the acting role."""
        result = shell_for(request).get_notifications(
            severity=severity,
            acknowledged=acknowledged,
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            ),
        )

        # Advisory UI eligibility uses the exact existing principal resource gate.
        # The POST dependency remains authoritative (including session/audit guards).
        principal = request.state.operator_principal
        allowed = operator_permission_decision(
            principal,
            ResourceDescriptor(
                type="operator_console", tenant_id=principal.tenant_id,
                module="operator_console", data_classification=DataClassification.CONFIDENTIAL,
            ),
            Action.UPDATE,
        ).allowed
        result["actions"] = {"acknowledge": {"allowed": allowed}}
        return result

    @router.get(
        "/shell/notifications/preferences",
        dependencies=[Depends(require_view_permission_fn)],
    )
    def shell_notification_preferences(
        request: Request,
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return the acting role's durable notification preferences."""
        context = _context_from_request(
            request,
            x_operator_role=x_operator_role,
            x_subject_id=x_subject_id,
            x_roles=x_roles,
            x_correlation_id=x_correlation_id,
        )
        context.pop("correlation_id", None)
        result = shell_for(request).get_notification_preferences(**context)
        # Advisory eligibility only: the existing PUT guard is authoritative.
        principal = request.state.operator_principal
        allowed = operator_permission_decision(
            principal,
            ResourceDescriptor(
                type="operator_console", tenant_id=principal.tenant_id,
                module="operator_console", data_classification=DataClassification.CONFIDENTIAL,
            ),
            Action.UPDATE,
        ).allowed
        result["actions"] = {"update": {"allowed": allowed}}
        return result

    @router.put(
        "/shell/notifications/preferences",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def shell_update_notification_preferences(
        body: NotificationPreferencesRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Durably persist notification preferences. Audited and idempotent."""
        try:
            return shell_for(request).update_notification_preferences(
                preferences=body.model_dump(),
                idempotency_key=idempotency_key,
                **_context_from_request(
                    request,
                    x_operator_role=x_operator_role,
                    x_subject_id=x_subject_id,
                    x_roles=x_roles,
                    x_correlation_id=x_correlation_id,
                ),
            )
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    @router.post(
        "/shell/notifications/{notification_id}/acknowledgement",
        dependencies=[Depends(require_write_permission_fn)],
    )
    def shell_acknowledge_notification(
        notification_id: str,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Durably acknowledge a notification. Audited and idempotent."""
        try:
            return shell_for(request).acknowledge_notification(
                notification_id=notification_id,
                idempotency_key=idempotency_key,
                **_context_from_request(
                    request,
                    x_operator_role=x_operator_role,
                    x_subject_id=x_subject_id,
                    x_roles=x_roles,
                    x_correlation_id=x_correlation_id,
                ),
            )
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    # ------------------------------------------------------------------
    # Product shell — Global search
    # ------------------------------------------------------------------

    @router.get("/shell/search", dependencies=[Depends(require_view_permission_fn)])
    def shell_search(
        request: Request,
        q: str = Query(default=""),
        limit: int = Query(default=20, ge=1, le=100),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return authorized cross-domain results and keyboard commands."""
        return shell_for(request).search(
            q,
            limit=limit,
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            ),
        )

    # ------------------------------------------------------------------
    # Product shell — Administration
    # ------------------------------------------------------------------

    @router.get("/shell/admin", dependencies=[Depends(require_admin_permission_fn)])
    def shell_admin(
        request: Request,
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return the role/workspace administration view."""
        try:
            return shell_for(request).get_admin(
                **_context_from_request(
                    request,
                    x_operator_role=x_operator_role,
                    x_subject_id=x_subject_id,
                    x_roles=x_roles,
                    x_correlation_id=x_correlation_id,
                )
            )
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    @router.put(
        "/shell/admin/roles/{target_role_id}/workspaces",
        dependencies=[Depends(require_admin_permission_fn)],
    )
    def shell_update_role_workspaces(
        target_role_id: str,
        body: RoleWorkspacesRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Durably override a role's workspace grants. High-risk, always audited."""
        try:
            return shell_for(request).update_role_workspaces(
                target_role_id=target_role_id,
                allowed_workspaces=body.allowedWorkspaces,
                idempotency_key=idempotency_key,
                **_context_from_request(
                    request,
                    x_operator_role=x_operator_role,
                    x_subject_id=x_subject_id,
                    x_roles=x_roles,
                    x_correlation_id=x_correlation_id,
                ),
            )
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    # ------------------------------------------------------------------
    # Product shell — Settings
    # ------------------------------------------------------------------

    @router.get("/shell/settings", dependencies=[Depends(require_view_permission_fn)])
    def shell_settings(
        request: Request,
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return workspace settings for the acting role."""
        return shell_for(request).get_settings(
            **_context_from_request(
                request,
                x_operator_role=x_operator_role,
                x_subject_id=x_subject_id,
                x_roles=x_roles,
                x_correlation_id=x_correlation_id,
            )
        )

    @router.put("/shell/settings", dependencies=[Depends(require_write_permission_fn)])
    def shell_update_settings(
        body: SettingsRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
        x_subject_id: str | None = Header(default=None, alias="X-Subject-Id"),
        x_roles: str | None = Header(default=None, alias="X-Roles"),
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Durably persist workspace settings. Governed and audited."""
        try:
            return shell_for(request).update_settings(
                values=body.values,
                idempotency_key=idempotency_key,
                **_context_from_request(
                    request,
                    x_operator_role=x_operator_role,
                    x_subject_id=x_subject_id,
                    x_roles=x_roles,
                    x_correlation_id=x_correlation_id,
                ),
            )
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    # ------------------------------------------------------------------
    # Product shell — Franchisee (separate resource; see module docstring)
    # ------------------------------------------------------------------

    @router.get("/shell/franchisee")
    def shell_franchisee(
        request: Request,
        store_id: str | None = Query(default=None, alias="storeId"),
        principal: Principal = Depends(require_franchisee_view_fn),  # noqa: B008
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Return the franchisee-scoped view (no operator-only data)."""
        effective_store_id = authorize_franchisee_store_fn(
            request,
            principal,
            Action.VIEW,
            store_id,
        )
        return shell_for(
            request,
            effective_store_id=effective_store_id,
        ).get_franchisee_view(
            subject_id=principal.subject_id,
            store_id=effective_store_id,
            correlation_id=getattr(request.state, "correlation_id", None) or x_correlation_id,
        )

    @router.post(
        "/shell/franchisee/acknowledgement",
    )
    def shell_franchisee_acknowledge(
        body: FranchiseeAcknowledgeRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        principal: Principal = Depends(require_franchisee_write_fn),  # noqa: B008
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Record a franchisee acknowledgement. Audited and idempotent."""
        try:
            effective_store_id = authorize_franchisee_store_fn(
                request,
                principal,
                Action.CREATE,
                body.storeId,
            )
            return shell_for(
                request,
                effective_store_id=effective_store_id,
            ).franchisee_acknowledge(
                notification_id=body.notificationId,
                subject_id=principal.subject_id,
                store_id=effective_store_id,
                idempotency_key=idempotency_key,
                correlation_id=getattr(request.state, "correlation_id", None) or x_correlation_id,
            )
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    @router.get(
        "/shell/franchisee/reports/{report_id}",
        dependencies=[Depends(require_view_permission_fn)],
    )
    def shell_supervisor_franchisee_report(report_id: str, request: Request) -> dict[str, Any]:
        # The live resolver captures the actual app-boundary principal; the
        # application owner admits only current supervisor/canonical store scope.
        try:
            return shell_for(request).get_supervisor_report(report_id)
        except OperatorLiveRepositoryError as exc:
            raise HTTPException(status_code=503, detail={"code": "SUPERVISOR_REPORT_OWNER_UNAVAILABLE"}) from exc
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    @router.get(
        "/shell/franchisee/reports/{report_id}/attachments/{attachment_id}/content",
        dependencies=[Depends(require_view_permission_fn)],
    )
    def shell_supervisor_franchisee_report_attachment_content(
        report_id: str,
        attachment_id: str,
        request: Request,
    ) -> Response:
        """Download verified attachment bytes for a current authorized report."""
        try:
            payload = shell_for(request).get_supervisor_report_attachment_content(
                report_id,
                attachment_id,
            )
        except OperatorLiveRepositoryError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "SUPERVISOR_REPORT_OWNER_UNAVAILABLE"},
            ) from exc
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc
        safe_name = _safe_content_disposition_filename(payload["filename"], attachment_id)
        return Response(
            content=payload["content"],
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Content-SHA256": payload["sha256"],
            },
        )

    @router.post(
        "/shell/franchisee/reports",
    )
    def shell_franchisee_report(
        body: FranchiseeReportRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        if_actor_match: str | None = Header(default=None, alias="If-Actor-Match"),
        principal: Principal = Depends(require_franchisee_write_fn),  # noqa: B008
        x_correlation_id: str | None = Header(default=None, alias="X-Correlation-Id"),
    ) -> dict[str, Any]:
        """Record a franchisee field report. Audited and idempotent."""
        try:
            effective_store_id = authorize_franchisee_store_fn(
                request,
                principal,
                Action.CREATE,
                body.storeId,
            )
            has_attachments = bool(body.attachments)
            _verify_if_actor_match(
                request,
                principal=principal,
                if_actor_match=if_actor_match,
                required=has_attachments,
            )
            attachment_inputs = (
                [
                    {
                        "filename": item.filename,
                        "fileType": item.fileType,
                        "contentBase64": item.contentBase64.get_secret_value(),
                    }
                    for item in body.attachments
                ]
                if body.attachments is not None
                else None
            )
            return shell_for(
                request,
                effective_store_id=effective_store_id,
            ).franchisee_report(
                category=body.category,
                message=body.message,
                attachments=attachment_inputs,
                subject_id=principal.subject_id,
                store_id=effective_store_id,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=getattr(request.state, "correlation_id", None) or x_correlation_id,
            )
        except OperatorLiveRepositoryError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "FRANCHISEE_REPORT_AUDIT_UNAVAILABLE"},
            ) from exc
        except _SHELL_ERRORS as exc:
            raise _translate(exc) from exc

    return router


__all__ = ["create_shell_sub_router"]
