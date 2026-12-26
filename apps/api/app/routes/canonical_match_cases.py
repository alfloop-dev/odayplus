"""Create/select the native Intake anchor before proposing identity changes."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from apps.api.oday_api.security.dependencies import check_captured_principal, principal_from_headers
from modules.listing.application.intake_authorization import (
    authorize_intake_action,
    deferred_denials,
    intake_access_denial,
    mask_intake,
    native_intake_authorization_resource,
)
from modules.listing.application.intake_workflow_bootstrap import IntakeWorkflowUnavailable
from modules.listing.domain.identity_graph import IdentityConflictError, IdentityNotFoundError
from shared.audit.backlog import AuditBacklogBlocked, AuditBacklogUnavailable, CanonicalAuditBacklog
from shared.audit.errors import CanonicalAuditUnavailable
from shared.auth import ANONYMOUS, Action
from shared.infrastructure.persistence.assisted_listing_intake import (
    AssistedIntakePersistenceConflict,
    AssistedIntakeSchemaError,
)
from shared.infrastructure.persistence.identity_cases_sql import (
    MatchCandidateEvidence,
    validate_match_case_outcome,
)


class NativeReceiptNotObserved(BaseModel):
    model_config = ConfigDict(extra="forbid")

    observation: Literal["NOT_OBSERVED"]
    observed_at: datetime


class NativeReceiptCommitted[ReceiptValue: BaseModel](BaseModel):
    model_config = ConfigDict(extra="forbid")

    observation: Literal["RECEIPT_COMMITTED"]
    observed_at: datetime
    original_http_status: Literal[200, 201, 202]
    receipt: ReceiptValue


def _receipt_observation(model, receipt, status, *, expected_status):
    """Project an original HTTP result, never a current processing outcome."""
    at = datetime.now(UTC)
    if receipt is None:
        return NativeReceiptNotObserved(observation="NOT_OBSERVED", observed_at=at)
    if status != expected_status:
        raise AssistedIntakeSchemaError("Canonical command receipt status differs")
    try:
        typed = model.model_validate(receipt)
    except (ValueError, TypeError) as exc:
        raise AssistedIntakeSchemaError("Canonical command receipt model differs") from exc
    return NativeReceiptCommitted[model](observation="RECEIPT_COMMITTED", observed_at=at,
        original_http_status=status, receipt=typed)


_CANONICAL_PRINCIPAL_PRECONDITIONS = {"parameters": [{
    "name": name, "in": "header", "required": False,
    "schema": {"type": "string", "format": "uuid"},
    "description": f"Expected {subject} of the captured view. A mismatch refuses before storage; this never selects or authorizes a principal.",
} for name, subject in [("If-Actor-Match", "account"), ("If-Tenant-Match", "tenant")]]}


def _check_canonical_principal(request: Request, principal) -> None:
    # Authentication and each family's denial audit remain with their original
    # context. This shared check never changes the authenticated principal.
    try:
        actor = UUID(principal.subject_id)
        tenant = UUID(principal.tenant_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "CANONICAL_ACTOR_AND_TENANT_REQUIRED") from None
    check_captured_principal(request, actor=actor, tenant=tenant, parse=UUID, error_prefix="CANONICAL")


class _AccessAudit:
    """The audit log of the canonical routers, whose failure makes the request unavailable.

    A serialization conflict or deadlock is not an outage. It keeps its SQL error,
    so the request is answered as the concurrent change that it is.
    """

    def __init__(self, sink: Any) -> None:
        self._sink = sink

    def record(self, event):
        try:
            return self._sink.record(event)
        except Exception as exc:
            if getattr(exc, "sqlstate", None) in {"40001", "40P01"}:
                raise
            raise CanonicalAuditUnavailable("CANONICAL_ACCESS_AUDIT_UNAVAILABLE") from exc


@contextmanager
def _recorded_access(request: Request):
    """Leave one denial for each refused request, once its transactions have ended.

    Every access check of the request writes to ``canonical_access_audit``. A
    command owner checks its caller again without an audit log, so a refusal that
    no check recorded is recorded here, against the resource of the path. Until
    the caller and tenant are verified, neither they nor a stored object is named.
    """
    sink = getattr(request.app.state, "audit_log", None)
    with deferred_denials(None if sink is None else _AccessAudit(sink)) as audit:
        request.state.canonical_access_audit = audit
        request.state.canonical_principal = request.state.canonical_target = None
        try:
            yield
        except HTTPException as exc:
            principal = request.state.canonical_principal
            if exc.status_code in {401, 403} and not audit.denials and principal is not None:
                audit.record(intake_access_denial(principal if principal.authenticated else ANONYMOUS,
                    Action.VIEW if request.method == "GET" else Action.UPDATE,
                    request.state.canonical_target, reason=str(exc.detail),
                    correlation_id=request.headers.get("x-correlation-id"),
                    source_ip=request.client.host if request.client else None))
            raise


def _concerns_verified_caller(request: Request, principal, *, unauthenticated: str = "principal not authenticated",
                              unaudited: str = "CANONICAL_AUDIT_UNAVAILABLE") -> None:
    """Check the caller, then name the resource of the path for a later refusal."""
    request.state.canonical_principal = principal
    if not principal.authenticated:
        raise HTTPException(401, unauthenticated)
    _check_canonical_principal(request, principal)
    key = next((name for name in ("intake_id", "decision_id", "match_case_id") if name in request.path_params), None)
    if key is not None:
        request.state.canonical_target = {key: str(request.path_params[key]), "tenant_id": principal.tenant_id}
    if getattr(request.app.state, "audit_log", None) is None:
        raise HTTPException(503, unaudited)


def _case_parent(repo, tenant: str, intake_id: str, *, command: bool = False) -> dict:
    """Read the Intake after locking the rows that this request locks: its case, then itself.

    An access record takes the audit chain, and the identity commands take the
    chain after these same rows. A request that took the chain first could
    therefore deadlock with one of them. An Intake without a case is only locked
    by a command.
    """
    locked = repo.engine.query("SELECT match_case_id FROM identity.match_cases WHERE tenant_id=? AND intake_id=? FOR UPDATE",
        (tenant, intake_id))
    return repo.graph._one("SELECT * FROM intake.intakes WHERE tenant_id=? AND intake_id=? FOR UPDATE" if locked or command
        else "SELECT * FROM intake.intakes WHERE tenant_id=? AND intake_id=?", (tenant, intake_id))


class MatchEvidenceCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    property_id: UUID
    property_version: int = Field(ge=1, strict=True)
    confidence: Decimal = Field(ge=0, le=1, decimal_places=4)
    evidence: dict[str, Any]
    listing_id: UUID | None = None
    listing_version: int | None = Field(default=None, ge=1, strict=True)


class ManualMatchCaseContextReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    match_case_id: UUID
    version: int = Field(ge=1, strict=True)


class CreateMatchCaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confidence: Decimal = Field(ge=0, le=1, decimal_places=4)
    outcome: Literal["NEW", "REVISION", "POSSIBLE_MATCH"] = "POSSIBLE_MATCH"
    append_to_case: ManualMatchCaseContextReference | None = Field(default=None,
        description="Explicitly append audited manual associations to this pending review case; original matching evidence is retained.")
    candidates: list[MatchEvidenceCandidate] = Field(max_length=100)
    supporting_signals: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    contradictory_signals: list[dict[str, Any]] = Field(max_length=100)
    reason: str = Field(min_length=3, max_length=4000)
    risk_acknowledged: Literal[True]

    @model_validator(mode="after")
    def supported_proposal_shape(self):
        validate_match_case_outcome(self.outcome, self.candidates)
        if self.append_to_case is not None and self.outcome != "POSSIBLE_MATCH":
            raise ValueError("Manual context cannot replace a matching outcome")
        return self


class MatchCaseReceipt(BaseModel):
    match_case_id: UUID
    intake_id: UUID
    status: Literal["PROPOSED", "PENDING_REVIEW"]
    version: int
    intake_version: int
    audit_event_id: UUID
    correlation_id: UUID
    candidate_ids: list[UUID]


class MatchCandidateSummary(BaseModel):
    match_candidate_id: UUID
    property_id: UUID | None
    listing_id: UUID | None
    rank: int
    confidence: Decimal
    manual_context_version: int | None = Field(default=None, ge=1)
    observed_property_version: int | None
    observed_listing_version: int | None


class MatchCaseSummary(BaseModel):
    match_case_id: UUID
    intake_id: UUID
    status: str
    outcome: str
    version: int
    intake_version: int
    candidates: list[MatchCandidateSummary]
    identity_decision_ids: list[UUID] = Field(default_factory=list, max_length=100)


class CanonicalMatchCasePropertyOption(BaseModel):
    property_id: UUID
    version: int = Field(ge=1)
    region_id: UUID | None
    normalized_address: str | None = Field(description="Typed Property normalized address (INTERNAL); masked by the existing field policy.")
    address_masked: bool


class CanonicalMatchCasePropertyPage(BaseModel):
    intake_id: UUID
    intake_version: int = Field(ge=1)
    items: list[CanonicalMatchCasePropertyOption] = Field(max_length=25)
    next_cursor: UUID | None


@contextmanager
def _http_errors():
    try:
        yield
    except IdentityNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (IdentityConflictError, AssistedIntakePersistenceConflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    except AssistedIntakeSchemaError:
        raise HTTPException(503, "CANONICAL_INTAKE_STORAGE_UNAVAILABLE") from None
    except (CanonicalAuditUnavailable, AuditBacklogBlocked, AuditBacklogUnavailable) as exc:
        raise HTTPException(503, "CANONICAL_AUDIT_UNAVAILABLE") from exc
    except IntakeWorkflowUnavailable as exc:
        raise HTTPException(503, "INTAKE_WORKFLOW_POLICY_UNAVAILABLE") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        if getattr(exc, "sqlstate", None) in {"40001", "40P01"}:
            raise HTTPException(409, "CANONICAL_MATCH_CASE_CONCURRENT_CHANGE") from exc
        raise


def create_canonical_match_case_router(store: Any) -> APIRouter:
    router = APIRouter(tags=["assisted-listing-intake"])

    def context(request):
        principal = principal_from_headers(request.headers)
        _concerns_verified_caller(request, principal)
        bundle = getattr(request.app.state, "persistence_bundle", None)
        if (bundle is None or getattr(bundle, "engine", None) is None
                or getattr(bundle.engine, "dialect", None) != "postgresql"
                or getattr(bundle, "assisted_intake_store", None) is not store
                or getattr(store, "_engine", None) is not bundle.engine):
            raise HTTPException(503, "CANONICAL_MATCH_CASE_STORAGE_UNAVAILABLE")
        try:
            return principal, bundle.canonical_match_cases()
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(503, "CANONICAL_MATCH_CASE_STORAGE_UNAVAILABLE") from exc

    def authorize(request, principal, repo, row, *, action="view", body=None):
        authorize_intake_action(principal, action,
            resource=native_intake_authorization_resource(row, graph=repo.graph),
            risk_acknowledged=body.risk_acknowledged if body else False,
            risk_summary=body.reason if body else None,
            audit_log=request.state.canonical_access_audit,
            correlation_id=request.headers.get("x-correlation-id"))

    def authorize_candidates(request, principal, repo, candidates):
        # Do not inherit the Intake's region/brand grants for an unrelated
        # property. Missing native scope axes fail closed for restricted users.
        for candidate in candidates:
            property_id = candidate["property_id"]
            if candidate["listing_id"] is not None:
                listing = repo.graph._one(
                    "SELECT * FROM expansion.listings WHERE tenant_id=? AND listing_id=?",
                    (principal.tenant_id, str(candidate["listing_id"])),
                )
                authorize(request, principal, repo, listing)
                if property_id is None:
                    property_id = repo.graph.resolve_listing(principal.tenant_id, listing["listing_id"])["effective_property_id"]
            if property_id is None:
                raise HTTPException(409, "MATCH_CANDIDATE_IDENTITY_UNAVAILABLE")
            prop = repo.graph._one(
                "SELECT * FROM identity.properties WHERE tenant_id=? AND property_id=?",
                (principal.tenant_id, str(property_id)),
            )
            authorize(request, principal, repo, prop)

    errors = {code: {"description": description} for code, description in (
        (401, "Authentication required"), (403, "Current actor or resource scope denied"),
        (404, "Canonical Intake, case or candidate identity not found"),
        (409, "Native version, custody or idempotency conflict"),
        (503, "Canonical storage or audit unavailable"),
    )}

    @router.get("/intakes/{intake_id}/match-case/property-options", operation_id="listCanonicalMatchCaseProperties",
                response_model=CanonicalMatchCasePropertyPage, responses=errors, openapi_extra=_CANONICAL_PRINCIPAL_PRECONDITIONS)
    def property_options(intake_id: UUID, request: Request, response: Response,
            cursor: UUID | None = None, page_size: int = Query(default=20, ge=1, le=25)) -> dict:
        with _recorded_access(request), _http_errors():
            principal, repo = context(request)
            with repo.graph.transaction(principal.tenant_id):
                parent = repo.graph._one("SELECT * FROM intake.intakes WHERE tenant_id=? AND intake_id=? AND deleted_at IS NULL",
                    (principal.tenant_id, str(intake_id)))
                authorize(request, principal, repo, parent)
                rows = repo.property_options(principal.tenant_id, scope=principal.scope,
                    after=str(cursor) if cursor else None, limit=page_size + 1)
                for row in rows:
                    authorize(request, principal, repo, row)
                items = []
                for row in rows[:page_size]:
                    # This typed Property field is INTERNAL in the normative
                    # matrix; it is not a guess for dynamic revision JSON keys.
                    field = mask_intake(principal, {"fields": [{"field_path": "normalized_address",
                        "classification": "INTERNAL", "effective": row["normalized_address"]}]})["fields"][0]
                    items.append({"property_id": row["property_id"], "version": row["version"], "region_id": row["region_id"],
                        "normalized_address": field["effective"], "address_masked": field.get("masked", False)})
                response.headers["Cache-Control"] = "no-store"
                return {"intake_id": str(intake_id), "intake_version": parent["version"], "items": items,
                    "next_cursor": items[-1]["property_id"] if len(rows) > page_size else None}

    @router.get("/intakes/{intake_id}/match-case", operation_id="getCanonicalMatchCase",
                response_model=MatchCaseSummary, responses=errors, openapi_extra=_CANONICAL_PRINCIPAL_PRECONDITIONS)
    def select(intake_id: UUID, request: Request, response: Response) -> dict:
        with _recorded_access(request), _http_errors():
            principal, repo = context(request)
            with repo.graph.transaction(principal.tenant_id):
                parent = _case_parent(repo, principal.tenant_id, str(intake_id))
                authorize(request, principal, repo, parent)
                selected = repo.get_for_intake(principal.tenant_id, str(intake_id))
                case = selected["match_case"]
                authorize_candidates(request, principal, repo, selected["candidates"])
                response.headers["ETag"] = f'W/"{case["version"]}"'
                return {"match_case_id": case["match_case_id"], "intake_id": case["intake_id"],
                    "status": case["status"], "outcome": case["outcome"], "version": case["version"],
                    "intake_version": selected["intake"]["version"],
                    "identity_decision_ids": selected["identity_decision_ids"],
                    "candidates": [{**{k: row[k] for k in ("match_candidate_id", "property_id", "listing_id", "rank", "confidence")},
                                    "manual_context_version": _observed_version(row, "manual_context", "case_version"),
                                    "observed_property_version": _observed_version(row, "property_version"),
                                    "observed_listing_version": _observed_version(row, "listing_version")}
                                   for row in selected["candidates"]]}

    @router.post("/intakes/{intake_id}/match-case", operation_id="createCanonicalMatchCase",
                 response_model=MatchCaseReceipt, status_code=201, responses=errors, openapi_extra=_CANONICAL_PRINCIPAL_PRECONDITIONS)
    def create(intake_id: UUID, body: CreateMatchCaseRequest, request: Request, response: Response,
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")],
        if_match: Annotated[str, Header(alias="If-Match", pattern=r'^W/"[1-9][0-9]*"$')],
    ) -> dict:
        with _recorded_access(request), _http_errors():
            principal, repo = context(request)
            tenant, actor = principal.tenant_id, principal.subject_id
            candidates = tuple(MatchCandidateEvidence(str(c.property_id), c.property_version, c.confidence,
                c.evidence, str(c.listing_id) if c.listing_id else None, c.listing_version) for c in body.candidates)
            # Preserve the original wire intent for receipts written before
            # outcome became explicit. NEW/REVISION still bind their outcome.
            excluded = {"outcome"} if body.outcome == "POSSIBLE_MATCH" else set()
            if body.append_to_case is None:
                excluded.add("append_to_case")
            wire_body = body.model_dump(mode="json", exclude=excluded)
            digest = hashlib.sha256(json.dumps({"body": wire_body, "if_match": if_match},
                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            replay_key = store.command_replay_key(tenant, actor, "createCanonicalMatchCase", key, str(intake_id))
            # The graph owns the SERIALIZABLE root; receipt and graph share its
            # engine. A lost response can never cause a second case/audit/job.
            with repo.graph.transaction(tenant):
                store.refresh(tenant)
                with store.transaction():
                    parent = _case_parent(repo, tenant, str(intake_id), command=True)
                    authorize(request, principal, repo, parent, action="decide", body=body)
                    authorize_candidates(request, principal, repo, [c.model_dump() for c in body.candidates])
                    if body.append_to_case is not None:
                        selected = repo.get_for_intake(tenant, str(intake_id))
                        if selected["match_case"]["match_case_id"] != str(body.append_to_case.match_case_id):
                            raise IdentityNotFoundError("CANONICAL_MATCH_CASE_NOT_FOUND")
                        authorize_candidates(request, principal, repo, selected["candidates"])
                    prior = store.replays.get(replay_key)
                    if prior is not None:
                        if prior[0] != digest:
                            raise HTTPException(409, "IDEMPOTENCY_KEY_REUSED")
                        result = prior[1]
                        response.headers["Idempotency-Replayed"] = "true"
                    else:
                        CanonicalAuditBacklog(repo.engine).require_available(tenant)
                        result = repo.create_case(tenant, str(intake_id),
                            expected_intake_version=int(if_match[3:-1]), actor_id=actor, confidence=body.confidence,
                            candidates=candidates, supporting_signals=body.supporting_signals,
                            contradictory_signals=body.contradictory_signals, reason=body.reason,
                            outcome=body.outcome, append_to_case=(str(body.append_to_case.match_case_id),
                                body.append_to_case.version) if body.append_to_case else None)
                        result["intake_id"] = str(intake_id)
                        result = MatchCaseReceipt.model_validate(result).model_dump(mode="json")
                        store.replays[replay_key] = (digest, result, 201)
                        store.flush()
                    response.headers["ETag"] = f'W/"{result["version"]}"'
            return result

    @router.get("/intakes/{intake_id}/match-case/receipt", operation_id="getCanonicalMatchCaseReceipt",
                response_model=NativeReceiptCommitted[MatchCaseReceipt] | NativeReceiptNotObserved, responses=errors, openapi_extra=_CANONICAL_PRINCIPAL_PRECONDITIONS)
    def receipt(intake_id: UUID, request: Request, response: Response,
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")],
    ):
        with _recorded_access(request), _http_errors():
            principal, repo = context(request)
            tenant = principal.tenant_id
            with repo.graph.transaction(tenant):
                prior = store.read_command_replay(tenant, principal.subject_id, "createCanonicalMatchCase", key, str(intake_id))
                # Without a receipt nothing is locked: a caller whose command is still open gets an answer.
                parent = (_case_parent(repo, tenant, str(intake_id)) if prior else repo.graph._one(
                    "SELECT * FROM intake.intakes WHERE tenant_id=? AND intake_id=?", (tenant, str(intake_id))))
                authorize(request, principal, repo, parent)
                observed = _receipt_observation(MatchCaseReceipt, prior[1] if prior else None,
                    prior[2] if prior else None, expected_status=201)
                if isinstance(observed, NativeReceiptCommitted):
                    selected = repo.get_for_intake(tenant, str(intake_id))
                    if (str(observed.receipt.intake_id) != str(intake_id)
                            or str(observed.receipt.match_case_id) != selected["match_case"]["match_case_id"]
                            or not {str(v) for v in observed.receipt.candidate_ids}.issubset(
                                {v["match_candidate_id"] for v in selected["candidates"]})):
                        raise AssistedIntakeSchemaError("Canonical case receipt resource differs")
                    authorize_candidates(request, principal, repo, selected["candidates"])
                response.headers["Cache-Control"] = "no-store"
                return observed

    return router


def _observed_version(candidate: dict, *path: str) -> int | None:
    value = candidate["evidence"]
    for name in path:
        value = value.get(name) if isinstance(value, dict) else None
    return value if type(value) is int and value > 0 else None
