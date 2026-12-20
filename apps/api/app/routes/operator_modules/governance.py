"""Govern workspace FastAPI sub-router (ODP-OC-R4-009).

Routes (all under /operator/governance):
  GET  /snapshot            — full Govern snapshot (approvals, decisions, audit,
                              status board, evidence-package history)
  GET  /evidence-packages   — evidence-package export history
  POST /decisions           — approve / return / reject an approval; the
                              return/reject-requires-reason policy is enforced
                              server-side (422 on violation)
  POST /evidence-package     — export an Evidence Package, recording scope,
                              range, format, actor, correlation, retention

Auth: operator.py requires Operator Console access plus the existing domain
permission (decisions → intervention:APPROVE, export → audit:EXPORT). Reads
require the supplied Operator view guard. Idempotency-Key is handled by the
service; X-Correlation-Id is read
from request.state.correlation_id.

The snapshot also carries ``actionAuthority``: what the authenticated principal
the read guard verified may do here, derived from its durable platform roles
with the same RBAC table the write guards use.  It is presentation evidence
only, so the console stops treating a selected workspace persona as decision
authority; it grants nothing, and every write is still decided by its guard.

Composes with: create_operator_router() in operator.py.  Owned layer: the
Govern workspace API only — it does not redefine approvals/evidence routes.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from apps.api.app.routes.operator_modules.live_service import resolve_service
from modules.opsboard.application.governance import (
    DECISION_ACTIONS,
    GovernanceAccessDenied,
    GovernanceConflict,
    GovernanceExportUnavailable,
    GovernanceNotFound,
    GovernancePolicyError,
    GovernanceService,
)
from shared.auth import Action, Principal, rbac_allows

# The resource/action pairs the operator.py write guards demand for
# POST /decisions and POST /evidence-package.
DECISION_PERMISSION = ("intervention", Action.APPROVE)
EVIDENCE_EXPORT_PERMISSION = ("audit", Action.EXPORT)


def action_authority(request: Request) -> dict[str, Any]:
    """Server-verified action authority of the principal behind this read.

    ``verified`` is false when no guard resolved a principal (unguarded test
    wiring); the console then treats every business action as unconfirmed.
    """

    principal = getattr(request.state, "operator_principal", None)
    if not isinstance(principal, Principal) or not principal.authenticated:
        return {"verified": False, "systemRoles": [], "decide": False, "exportEvidence": False}
    return {
        "verified": True,
        "systemRoles": sorted(role.value for role in principal.roles),
        "decide": rbac_allows(principal, *DECISION_PERMISSION),
        "exportEvidence": rbac_allows(principal, *EVIDENCE_EXPORT_PERMISSION),
    }

# ---------------------------------------------------------------------------
# Request DTOs
# ---------------------------------------------------------------------------


class DecisionPayload(BaseModel):
    """POST /operator/governance/decisions — approve / return / reject."""

    model_config = ConfigDict(extra="allow")

    approvalId: str
    action: str
    reason: str = ""
    role: str = "營運主管"
    actorName: str | None = None

    @field_validator("approvalId")
    @classmethod
    def non_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("approvalId must not be empty")
        return v

    @field_validator("action")
    @classmethod
    def valid_action(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in DECISION_ACTIONS:
            raise ValueError(f"action must be one of {', '.join(DECISION_ACTIONS)}")
        return v


class EvidencePackagePayload(BaseModel):
    """POST /operator/governance/evidence-package — export an Evidence Package."""

    model_config = ConfigDict(extra="allow")

    dateFrom: str
    dateTo: str
    modules: list[str] = Field(default_factory=list)
    contents: list[str] = Field(default_factory=list)
    format: str = "PDF"
    role: str = "營運主管"
    actorName: str | None = None
    retentionPolicy: str | None = None
    decisionId: str | None = None
    expectedDecisionVersion: int | None = Field(default=None, strict=True, ge=1)
    reason: str | None = None
    programLabel: str | None = None
    expectedDocumentSha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------


def _unavailable_http_exception(exc: GovernanceExportUnavailable) -> HTTPException:
    code = 410 if "purged_content" in str(exc) else 503
    return HTTPException(status_code=code, detail=str(exc))


def create_governance_sub_router(
    service: GovernanceService,
    *,
    require_view_permission_fn: Any = None,
    require_decision_permission_fn: Any = None,
    require_export_permission_fn: Any = None,
    service_resolver: Any = None,
    read_service_resolver: Any = None,
    snapshot_reader: Any = None,
    approval_snapshot_reader: Any = None,
) -> APIRouter:
    """Return the Govern sub-router wired to a shared GovernanceService."""
    router = APIRouter(prefix="/governance", tags=["operator-governance"])

    def verified_actor(request: Request) -> tuple[Principal, str]:
        principal = getattr(request.state, "operator_principal", None)
        role = getattr(request.state, "operator_role_id", None)
        if not isinstance(principal, Principal) or not principal.authenticated or not principal.tenant_id:
            raise HTTPException(status_code=401, detail="AUTHENTICATED_ACTOR_REQUIRED")
        if not role:
            raise HTTPException(status_code=401, detail="VERIFIED_ROLE_REQUIRED")
        return principal, role

    read_deps: list[Any] = (
        [Depends(require_view_permission_fn)] if require_view_permission_fn else []
    )
    def command_authority_unconfigured() -> None:
        raise HTTPException(status_code=403, detail="GOVERNANCE_COMMAND_AUTHORITY_UNCONFIGURED")

    decision_deps: list[Any] = (
        [Depends(require_decision_permission_fn or command_authority_unconfigured)]
    )
    export_deps: list[Any] = (
        [Depends(require_export_permission_fn or command_authority_unconfigured)]
    )

    # ------------------------------------------------------------------
    # Read endpoints
    # ------------------------------------------------------------------

    @router.get("/snapshot", dependencies=read_deps)
    def get_snapshot(
        request: Request,
        x_operator_role: str | None = Header(default=None, alias="X-Operator-Role"),
    ) -> dict[str, Any]:
        try:
            snapshot = snapshot_reader(request) if snapshot_reader is not None else resolve_service(request, service, read_service_resolver or service_resolver).snapshot(
                role_id=getattr(request.state, "operator_role_id", None) or x_operator_role,
                correlation_id=request.state.correlation_id,
                principal=getattr(request.state, "operator_principal", None),
                include_retained_exports=True,
            )
        except GovernanceExportUnavailable as exc:
            raise _unavailable_http_exception(exc) from exc
        return {**snapshot, "actionAuthority": action_authority(request)}

    @router.get("/evidence-packages", dependencies=read_deps)
    def list_evidence_packages(request: Request) -> dict[str, Any]:
        try:
            snap = snapshot_reader(request) if snapshot_reader is not None else resolve_service(
                request, service, read_service_resolver or service_resolver
            ).snapshot(
                correlation_id=request.state.correlation_id,
                principal=getattr(request.state, "operator_principal", None),
                include_retained_exports=True,
            )
        except GovernanceExportUnavailable as exc:
            raise _unavailable_http_exception(exc) from exc
        items = snap["evidencePackages"]
        return {
            "items": items,
            "count": len(items),
            "correlation_id": request.state.correlation_id,
        }

    # ------------------------------------------------------------------
    # Write endpoints
    # ------------------------------------------------------------------

    @router.post("/decisions", dependencies=decision_deps)
    def decide(
        body: DecisionPayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            principal, role = verified_actor(request)
            replay_only = False
            visibility_reader = approval_snapshot_reader or snapshot_reader
            if visibility_reader is not None or read_service_resolver is not None:
                visible = (
                    visibility_reader(request)
                    if visibility_reader is not None
                    else resolve_service(request, service, read_service_resolver).snapshot(
                        include_retained_exports=False,
                    )
                )
                # Native owner rows are a read projection, not a Govern
                # ApprovalRecord or authority to use the generic command.
                if any(row["id"] == body.approvalId and row.get("module") == "Store Ops"
                       and (row.get("actionAuthority") or {}).get("decide") is False
                       for row in visible["approvals"]):
                    raise GovernanceNotFound("approval unavailable")
                if not any(row["id"] == body.approvalId for row in visible["approvals"]):
                    # Only the actual scoped read owner may prove historical
                    # Growth parent visibility and an exact prior command. A
                    # snapshot callback or unscoped command receipt cannot.
                    if read_service_resolver is None or not resolve_service(
                        request, service, read_service_resolver
                    ).has_visible_growth_decision_receipt(
                        approval_id=body.approvalId, action=body.action, reason=body.reason,
                        role=role, actor_name=principal.subject_id, tenant_id=principal.tenant_id,
                        idempotency_key=idempotency_key,
                    ):
                        raise GovernanceNotFound("approval unavailable")
                    replay_only = True
            return resolve_service(request, service, service_resolver).decide(
                approval_id=body.approvalId,
                action=body.action,
                reason=body.reason,
                role=role,
                actor_name=principal.subject_id,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
                **({"replay_only": True} if replay_only else {}),
            )
        except GovernancePolicyError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        except GovernanceNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except GovernanceConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @router.post("/evidence-package", dependencies=export_deps)
    def export_evidence_package(
        body: EvidencePackagePayload,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        try:
            principal, role = verified_actor(request)
            return resolve_service(
                request, service, service_resolver
            ).export_evidence_package(
                date_from=body.dateFrom,
                date_to=body.dateTo,
                modules=body.modules,
                contents=body.contents,
                fmt=body.format,
                role=role,
                actor_name=principal.subject_id,
                tenant_id=principal.tenant_id,
                retention_policy=body.retentionPolicy,
                idempotency_key=idempotency_key,
                correlation_id=request.state.correlation_id,
                principal=principal,
                decision_id=body.decisionId,
                expected_decision_version=body.expectedDecisionVersion,
                reason=body.reason,
                program_label=body.programLabel,
                expected_document_sha256=body.expectedDocumentSha256,
                extra_fields=tuple(sorted((body.model_extra or {}).keys())),
            )
        except GovernanceAccessDenied as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except GovernanceNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except GovernanceExportUnavailable as exc:
            raise _unavailable_http_exception(exc) from exc
        except GovernancePolicyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except GovernanceConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return router


__all__ = ["create_governance_sub_router"]
