"""Intake Authorization implementation.

Enforces the role/action/resource/scope/state/field/risk matrix from docs/design/ODAY_PLUS_ASSISTED_LISTING_INTAKE_AUTHORIZATION_MATRIX.md.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from typing import Any

from fastapi import HTTPException

from modules.listing.domain.identity_graph import IdentityConflictError
from shared.audit import AuditEvent, build_security_event
from shared.auth import (
    AccessRequest,
    Action,
    DataClassification,
    Decision,
    Environment,
    Principal,
    ResourceDescriptor,
    Role,
    TenantAccessWaiver,
    TenantAccessWaiverRegistry,
    check_tenant_isolation,
)

_LOGGER = logging.getLogger(__name__)


class DeferredDenialAudit:
    """The audit log for an access check made inside a business transaction.

    An allowed check is written through, so it commits or rolls back with the
    write it admitted. A denial is held, because the refusal it causes rolls the
    transaction back. ``attempt_recorded`` means the caller recorded the allowed
    attempt before the transaction, so repeating that check adds nothing. A
    caller that records the attempt through this same audit sets it afterwards.
    """

    def __init__(self, sink: Any, *, attempt_recorded: bool = False) -> None:
        self._sink = sink
        self.attempt_recorded = attempt_recorded
        self.denials: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> AuditEvent:
        if event.outcome == "deny":
            self.denials.append(event)
            return event
        return event if self._sink is None or self.attempt_recorded else self._sink.record(event)


@contextmanager
def deferred_denials(sink: Any, *, attempt_recorded: bool = False) -> Iterator[DeferredDenialAudit]:
    """Write denials held by the enclosed transaction once it has ended.

    Enclose the outermost business transaction. That transaction may hold the
    durable audit chain, so writing a denial on another connection before it
    ends could wait on itself. A failed write is logged and never replaces the
    refusal, which has already been decided.
    """
    audit = DeferredDenialAudit(sink, attempt_recorded=attempt_recorded)
    try:
        yield audit
    finally:
        for event in audit.denials if sink is not None else ():
            try:
                sink.record(event)
            except Exception:
                _LOGGER.exception(
                    "denial audit failed; denial still enforced "
                    "(policy_id=%s reason=%s actor=%s action=%s resource=%s correlation_id=%s)",
                    event.metadata.get("policy_id"), event.metadata.get("reason"),
                    event.actor, event.action, event.resource, event.correlation_id,
                )


LEGAL_HOLD_FIELDS = ("hasLegalHold", "legalHold", "has_legal_hold", "legal_hold")


def has_recorded_legal_hold(resource: dict[str, Any]) -> bool:
    """Recognize positive custody facts from Privacy and operator producers.

    False means no positive boolean was found. It does not establish that a
    required current hold observation is available or well formed.
    """
    return any(resource.get(name) is True for name in LEGAL_HOLD_FIELDS)


def recorded_legal_hold_state(resource: dict[str, Any]) -> bool | None:
    """Project current custody observations without a false default.

    Any recorded positive hold remains protective. A missing, null or malformed
    observation cannot establish the negative state the Radar controls require.
    """
    values = [resource[name] for name in LEGAL_HOLD_FIELDS if name in resource]
    if any(value is True for value in values):
        return True
    if not values or any(not isinstance(value, bool) for value in values):
        return None
    return False


_SCOPE_AXIS_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("brand", ("brand_id", "brandId")),
    ("region", ("region_id", "regionId")),
    ("store", ("store_id", "storeId")),
    ("assigned_area", ("assigned_area_id", "assignedAreaId")),
    ("heat_zone", ("heat_zone_id", "heatZoneId")),
)


def _resource_scope_value(resource: dict[str, Any], keys: tuple[str, ...]) -> Any:
    nested = resource.get("scope")
    for source in (resource, nested if isinstance(nested, dict) else {}):
        for key in keys:
            value = source.get(key)
            if value is not None:
                return value
    return None


def collection_filters_in_scope(principal: Principal, filters: dict[str, Any]) -> bool:
    """Return whether every filter a read collection request supplies is in scope.

    A read query is not an object envelope: an axis the caller did not filter on
    is not missing evidence, because every returned record is still projected
    against the complete principal scope.  Each supplied axis must be allowed.
    Object targets and creates keep the complete-envelope check of
    :func:`intake_resource_in_scope`.
    """

    checks = {
        "brand": principal.scope.permits_brand,
        "region": principal.scope.permits_region,
        "store": principal.scope.permits_store,
        "assigned_area": principal.scope.permits_assigned_area,
        "heat_zone": principal.scope.permits_heat_zone,
    }
    for axis, keys in _SCOPE_AXIS_KEYS:
        value = _resource_scope_value(filters, keys)
        if value is not None and not checks[axis](value):
            return False
    return True


def collection_rows_are_scope_projected(principal: Principal) -> bool:
    """Return whether collection routes project every returned row for ``principal``.

    Only the verified operator read grant is paired with a per-row projection
    against its complete scope (before counts and pagination).  Any other caller
    receives the service rows for the declared filters unprojected, so its
    collection filters must still form a complete scope envelope.
    """

    return principal.has_role(Role.OPERATOR_VIEWER)


# A collection request addresses a query scope, not an object.  It is audited
# and waiver-matched under its own resource type so that a waiver written for a
# single listing can never silently authorize an entire cross-tenant collection.
COLLECTION_RESOURCE_TYPE = "listing_collection"


def _target_resource_tenant(resource: dict[str, Any]) -> str | None:
    """Return the tenant the target resource itself declares, else ``None``.

    Only the accessed object is consulted.  The caller's own tenant is never
    consulted here, so a target resource that carries no tenant (an intake
    payload, a scope-only envelope, an object missing ``tenantId``) resolves to
    ``None`` and is denied by the shared guard.
    """
    value = _resource_scope_value(resource, ("tenant_id", "tenantId"))
    if isinstance(value, str):
        value = value.strip()
    return value or None


def _declared_query_scope_tenant(tenant_id: str | None) -> str | None:
    """Return the explicitly declared tenant query scope of a collection request."""
    if isinstance(tenant_id, str) and tenant_id.strip():
        return tenant_id.strip()
    return None


def _is_v1_intake(resource: dict[str, Any]) -> bool:
    """Recognize a stored V1 Intake, or a reference to one, by the ID only it carries alone.

    A Listing or Candidate that remembers its originating Intake has its own ID.
    """
    return bool(resource.get("intake_id")) and not any(
        resource.get(name) for name in ("id", "listingId", "listing_id"))


# The key of each native table row an Intake check can concern. A CandidateSite
# also refers to a Listing and a Property, and a Listing to a Property, so the
# row that refers to the others comes first.
_NATIVE_IDENTIFIERS = (
    ("intake_id", "intake"), ("candidate_site_id", "candidate_site"), ("listing_id", "listing"),
    ("property_id", "property"),
)

# The identifier of a row or proposal that names no Intake, the narrowest first.
_OWN_IDENTIFIERS = (
    ("decision_id", "identity_decision"), ("sla_instance_id", "sla_instance"), ("assignment_id", "assignment"),
    ("match_case_id", "match_case"), ("candidate_site_id", "candidate_site"), ("property_id", "property"),
)


def _access_target(resource: dict[str, Any] | None, tenant_id: str | None) -> ResourceDescriptor:
    """Name what an access record is about: one object, or a collection.

    A V1 row belongs to its Intake and is named by it. A native row is named by
    the table key its ``id`` was projected from, never by a type it states. A
    resource that carries no identifier is a request to create one, so it is
    made on the collection, in the tenant the request declares.
    """
    if resource is None:
        return ResourceDescriptor(type=COLLECTION_RESOURCE_TYPE, resource_id=None,
                                  tenant_id=_declared_query_scope_tenant(tenant_id))
    kind, identifier = COLLECTION_RESOURCE_TYPE, None
    if _is_v1_intake(resource):
        kind, identifier = "intake", resource["intake_id"]
    elif own := resource.get("id") or resource.get("listingId") or resource.get("listing_id"):
        kind = ("intake" if "url" in resource or "parsedFields" in resource else
                next((name for key, name in _NATIVE_IDENTIFIERS if resource.get(key) == own), "listing"))
        identifier = own
    else:
        kind, identifier = next(((name, resource[key]) for key, name in _OWN_IDENTIFIERS if resource.get(key)),
                                (kind, identifier))
    return ResourceDescriptor(type=kind, resource_id=identifier, tenant_id=_target_resource_tenant(resource))


def _waiver_target(resource: dict[str, Any] | None) -> tuple[str, Any]:
    """The type and ID a cross-tenant waiver is matched by.

    Waivers were approved against these names. Recording the actual kind of a
    target must not open or close any of them, so a kind that came later keeps
    the name it was matched by before, and still has no ID of its own.
    """
    if resource is None:
        return COLLECTION_RESOURCE_TYPE, None
    if _is_v1_intake(resource):
        return "listing", resource["intake_id"]
    return ("intake" if "url" in resource or "parsedFields" in resource else "listing",
            resource.get("id") or resource.get("listingId") or resource.get("listing_id"))


def _refused_target(record: dict[str, Any] | None, principal: Principal) -> ResourceDescriptor:
    """Name a refused row. A request on no stored object is a collection in the caller's tenant."""
    target = _access_target(record, principal.tenant_id)
    return target if target.resource_id is not None else _access_target(None, principal.tenant_id)


def _access_event(principal: Principal, action: Action, target: ResourceDescriptor,
                  decision: Decision, correlation_id: str | None, source_ip: str | None = None) -> AuditEvent:
    return build_security_event(AccessRequest(
        principal=principal, action=action, resource=target,
        environment=Environment(source_ip=source_ip, attributes={"correlation_id": correlation_id or "unknown"}),
    ), decision)


def unavailable_flag_denial(principal: Principal, action: Action, record: dict[str, Any], *,
                            reason: str, correlation_id: str | None) -> AuditEvent:
    """The denial of a granted command whose rollout flag cannot be established.

    ``record`` is the stored row the command was about to write. A row that
    names no object, such as a batch that does not exist yet, is refused as a
    collection in the caller's verified tenant.
    """
    return _access_event(principal, action, _refused_target(record, principal),
                         Decision.deny(reason, policy_id="intake_feature_flag"), correlation_id)


def intake_access_denial(principal: Principal, action: Action, record: dict[str, Any] | None, *,
                         reason: str, correlation_id: str | None, source_ip: str | None = None) -> AuditEvent:
    """The denial of a stored row, or of a collection, by a rule outside ``authorize_intake_action``."""
    return _access_event(principal, action, _refused_target(record, principal),
                         Decision.deny(reason, policy_id="intake_authorization"), correlation_id, source_ip)


def intake_resource_in_scope(principal: Principal, resource: dict[str, Any]) -> bool:
    """Return whether every non-empty principal intake scope contains resource.

    Intake scope is represented both as a nested ``scope`` object in the v1 API
    and as flat camelCase fields in Operator Console resources.  Missing resource
    metadata fails closed whenever the principal is restricted on that axis.
    """

    checks = {
        "brand": principal.scope.permits_brand,
        "region": principal.scope.permits_region,
        "store": principal.scope.permits_store,
        "assigned_area": principal.scope.permits_assigned_area,
        "heat_zone": principal.scope.permits_heat_zone,
    }
    return all(
        checks[axis](_resource_scope_value(resource, keys))
        for axis, keys in _SCOPE_AXIS_KEYS
    )


def native_intake_authorization_resource(row: dict[str, Any], *, graph: Any,
        listing_context: tuple[dict[str, Any], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Project a native target into the existing Intake permission matrix.

    The native routers share this representation, including the Intake
    discriminator and concrete target ID used by security audit and waivers.
    ``id`` repeats the row's own key, by which ``_access_target`` names its type.
    Listing region follows its actual effective Property; CandidateSite region
    follows its explicitly bound Property, without silently reassigning it.
    Other scope axes are never borrowed from the Intake or the caller.
    """
    resource = {**row, "submitter": row.get("submitter_subject_id"),
        "id": next((row[name] for name, _ in _NATIVE_IDENTIFIERS if name in row), None)}
    if "intake_id" in row:
        resource["url"] = None
    elif "candidate_site_id" in row:
        prop = graph._one("SELECT * FROM identity.properties WHERE tenant_id=? AND property_id=?",
            (row["tenant_id"], row["property_id"]))
        resource["region_id"] = prop["region_id"]
    elif "listing_id" in row:
        if listing_context is None:
            resolved = graph.resolve_listing(row["tenant_id"], row["listing_id"])
            prop = graph._one("SELECT * FROM identity.properties WHERE tenant_id=? AND property_id=?",
                (row["tenant_id"], resolved["effective_property_id"]))
        else:
            resolved, prop = listing_context
        if (resolved["listing_id"] != row["listing_id"] or resolved["listing_version"] != row["version"]
                or prop["tenant_id"] != row["tenant_id"] or prop["property_id"] != resolved["effective_property_id"]
                or prop["version"] != resolved["current_property_version"]):
            raise IdentityConflictError("NATIVE_AUTHORIZATION_RESOURCE_CHANGED")
        resource["region_id"] = prop["region_id"]
    return resource


def authorize_intake_action(
    principal: Principal,
    action: str,
    resource: dict[str, Any] | None = None,
    *,
    risk_acknowledged: bool = False,
    risk_summary: str | None = None,
    first_actor_id: str | None = None,
    is_identity_affecting: bool = False,
    has_legal_hold: bool = False,
    is_residency_compliant: bool = True,
    operator_role_id: str | None = None,
    audit_log: Any = None,
    correlation_id: str | None = None,
    waiver: TenantAccessWaiver | str | None = None,
    waiver_registry: TenantAccessWaiverRegistry | None = None,
    tenant_id: str | None = None,
    collection_scope: dict[str, Any] | None = None,
    collection_rows_projected: bool = False,
    required_feature_flag: tuple[str, Any] | None = None,
    flag_read_failed: bool = False,
) -> None:
    """Enforce deny-by-default assisted intake authorization and segregation.

    Tenant evidence comes from exactly one of two mutually exclusive sources,
    which are never allowed to substitute for one another:

    ``resource``
        The envelope of a single target object.  Its tenant is read from the
        object itself; ``tenant_id`` is *not* a fallback for it.  A target that
        declares no tenant fails closed even when the caller supplies its own
        tenant, so a tenant-less object can never be authorized as though it
        belonged to the principal.
    ``tenant_id`` (with ``resource=None``)
        The declared query scope of a collection request, which has no object
        envelope to read a tenant from.  A missing query scope fails closed.

    ``collection_scope`` carries the brand/region/area/heat-zone filters of a
    collection request so those axes are still enforced without dressing the
    filters up as a target resource.

    ``collection_rows_projected`` is a server-owned contract for a collection
    owner that applies current scope/ownership before pagination and authorizes
    every returned row. It never relaxes object or CREATE checks and must not
    be copied from request data. Existing collection owners keep their default.

    ``flag_read_failed`` reports that the caller could not read a rollout flag its
    operation depends on. An otherwise allowed request is then refused as
    unavailable; a caller without the grant still gets the ordinary denial.
    """
    def map_action_to_enum(action_str: str) -> Action:
        mapping = {
            "view": Action.VIEW,
            "submit_url": Action.CREATE,
            "submit_manual": Action.CREATE,
            "submit_csv": Action.CREATE,
            "cancel": Action.UPDATE,
            "archive": Action.UPDATE,
            "correct": Action.UPDATE,
            "decide": Action.UPDATE,
            "reject_identity": Action.UPDATE,
            "merge": Action.UPDATE,
            "split": Action.UPDATE,
            "promote": Action.UPDATE,
            "convert": Action.UPDATE,
            "reopen_failed": Action.UPDATE,
            "reopen_quarantine": Action.UPDATE,
            "purge": Action.DELETE,
            "export": Action.EXPORT,
        }
        return mapping.get(action_str, Action.UPDATE)

    # Resolve the request shape once, before any decision or audit record, so
    # that the allow path, the deny path, and the audit trail can never disagree
    # about which tenant was actually evaluated.
    is_collection_request = resource is None
    target = _access_target(resource, tenant_id)
    target_tenant = target.tenant_id
    waiver_type, waiver_id = _waiver_target(resource)
    scope_subject = collection_scope if is_collection_request else resource

    def _raise_and_audit(status_code: int, detail: str, *, decision: Decision | None = None) -> None:
        if audit_log is not None:
            dec = decision or Decision.deny(
                reason=detail,
                policy_id="intake_authorization",
            )
            audit_log.record(_access_event(principal, map_action_to_enum(action), target, dec, correlation_id))
        raise HTTPException(status_code=status_code, detail=detail)

    # 1. Authenticated check
    if not principal.authenticated:
        _raise_and_audit(status_code=401, detail="AUTHENTICATION_REQUIRED")

    # 2. Tenant Isolation (shared fail-closed guard)
    effective_waiver = waiver or (
        resource.get("waiver")
        if isinstance(resource, dict)
        and isinstance(resource.get("waiver"), (TenantAccessWaiver, str))
        else None
    )

    if principal.has_role(Role.OPERATOR_VIEWER) and target_tenant != principal.tenant_id:
        _raise_and_audit(status_code=403, detail="TENANT_SCOPE_DENIED")

    tenant_decision = check_tenant_isolation(
        principal=principal,
        resource_tenant_id=target_tenant,
        resource_type=waiver_type,
        resource_id=waiver_id,
        waiver=effective_waiver,
        waiver_registry=waiver_registry,
    )
    if not tenant_decision.allowed:
        _raise_and_audit(status_code=403, detail="TENANT_SCOPE_DENIED", decision=tenant_decision)

    # 3. Brand/Region/Area/HeatZone scope
    #
    # Read collection requests from a caller whose returned records are each
    # projected against the full scope are checked against the filters they
    # declare.  Every other subject -- unprojected collection reads, target
    # objects and creates (which must land inside every restricted axis) -- is
    # checked as a complete envelope.  Either way the principal's own
    # restrictions must contain the subject.
    if scope_subject is not None:
        in_scope = (
            collection_filters_in_scope(principal, scope_subject)
            if is_collection_request
            and action == "view"
            and (collection_rows_projected or collection_rows_are_scope_projected(principal))
            else intake_resource_in_scope(principal, scope_subject)
        )
        if not in_scope:
            _raise_and_audit(status_code=403, detail="SCOPE_DENIED")

    # 4. Role mapping and matrix rules
    is_admin = principal.has_role(Role.PLATFORM_ADMIN) or operator_role_id == "platform-admin"
    is_manager = principal.has_role(Role.SITE_REVIEWER, Role.EXECUTIVE) or operator_role_id in (
        "expansion-manager",
        "expansionManager",
        "site-reviewer",
        "siteReviewer",
        "executive",
    )
    is_staff = (
        principal.has_role(Role.EXPANSION_USER)
        or operator_role_id in (
            "expansion-staff",
            "expansionStaff",
            "expansion-user",
            "expansion_user",
        )
    ) and not is_manager

    is_steward = principal.has_role(Role.DATA_OWNER) or operator_role_id in (
        "data-steward",
        "dataSteward",
    )
    is_governance = principal.has_role(
        Role.AUDITOR, Role.ARCHITECTURE_OWNER
    ) or operator_role_id in ("governance-reviewer", "governanceReviewer")
    is_privacy = principal.has_role(Role.FINANCE_LEGAL) or operator_role_id in (
        "privacy-officer",
        "privacyOfficer",
    )

    # An explicit verified read grant composes with administration, but only
    # for VIEW. A caller-selected persona can never manufacture this grant.
    is_operator_viewer = principal.has_role(Role.OPERATOR_VIEWER)
    if is_admin and not (
        is_manager or is_staff or is_steward or (action == "view" and is_operator_viewer)
    ):
        _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    def _is_owner(owner: Any, submitter: Any) -> bool:
        sentinels = {"system", "unassigned", "SYSTEM", "UNASSIGNED", None, ""}
        ownership_subjects = {
            subject for subject in (owner, submitter) if subject not in sentinels
        }
        return principal.subject_id in ownership_subjects

    # Action-specific checks
    if action == "view":
        # Staff can only view own submissions
        if is_staff and resource is not None:
            owner = resource.get("owner")
            submitter = resource.get("submitter")
            if not _is_owner(owner, submitter):
                _raise_and_audit(status_code=403, detail="OWNERSHIP_REQUIRED")
        # Ensure allowed roles
        if not (is_staff or is_manager or is_steward or is_governance or is_privacy or is_operator_viewer):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action in ("submit_url", "submit_manual", "submit_csv"):
        if not (is_staff or is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action == "recheck_source_policy":
        if (not principal.has_role(Role.DATA_OWNER)
                or not principal.scope.permits_module("listing")
                or not principal.scope.permits_classification(DataClassification.CONFIDENTIAL)):
            _raise_and_audit(status_code=403, detail="ROLE_OR_SCOPE_DENIED")

    elif action in ("cancel", "archive"):
        if is_staff and resource is not None:
            owner = resource.get("owner")
            submitter = resource.get("submitter")
            if not _is_owner(owner, submitter):
                _raise_and_audit(status_code=403, detail="OWNERSHIP_REQUIRED")
        if not (is_staff or is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")
        if action == "archive" and has_legal_hold:
            _raise_and_audit(status_code=409, detail="LEGAL_HOLD_CONFLICT")

    elif action == "correct":
        # Check risk acknowledgement for corrections
        if is_identity_affecting:
            if not risk_summary or not risk_summary.strip():
                _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk summary is required")
            if not risk_acknowledged:
                _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk acknowledgement is required")

        # Staff can only correct own submissions
        if is_staff and resource is not None:
            owner = resource.get("owner")
            submitter = resource.get("submitter")
            if not _is_owner(owner, submitter):
                _raise_and_audit(status_code=403, detail="OWNERSHIP_REQUIRED")

        if not (is_staff or is_manager or is_steward or is_privacy):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action == "decide":
        # Check risk acknowledgement for decide
        if not risk_summary or not risk_summary.strip():
            _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk summary is required")
        if not risk_acknowledged:
            _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk acknowledgement is required")

        if is_staff:
            # Staff can only propose
            pass
        elif not (is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action == "reject_identity":
        # Rejecting a pending proposal does not execute its graph plan. The
        # identity state contract requires a reason, with the same reviewers.
        if not (is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action in ("merge", "split", "unmerge"):
        if is_staff:
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")
        if not (is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

        if action == "merge" and has_legal_hold:
            _raise_and_audit(status_code=409, detail="LEGAL_HOLD_CONFLICT")

        # Check risk acknowledgement for merge/split/unmerge
        if not risk_summary or not risk_summary.strip():
            _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk summary is required")
        if not risk_acknowledged:
            _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk acknowledgement is required")

        # Merge/split require independent second actor
        if first_actor_id and first_actor_id == principal.subject_id:
            _raise_and_audit(status_code=409, detail="SECOND_ACTOR_REQUIRED")

    elif action == "promote":
        # Check risk acknowledgement for promote
        if not risk_summary or not risk_summary.strip():
            _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk summary is required")
        if not risk_acknowledged:
            _raise_and_audit(status_code=422, detail="RISK_ACKNOWLEDGEMENT_REQUIRED: risk acknowledgement is required")

        if not (is_staff or is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")



    elif action == "convert":
        if not (is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action == "purge":
        if not (is_manager or is_steward or is_privacy):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")
        if has_legal_hold:
            _raise_and_audit(status_code=409, detail="LEGAL_HOLD_CONFLICT")
        if first_actor_id and first_actor_id == principal.subject_id:
            _raise_and_audit(status_code=409, detail="SECOND_ACTOR_REQUIRED")

    elif action == "export":
        if not is_residency_compliant:
            _raise_and_audit(status_code=403, detail="RESIDENCY_DENIED")
        if not (is_staff or is_manager or is_steward or is_governance or is_privacy):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action == "reopen_failed":
        if is_staff and resource is not None:
            owner = resource.get("owner")
            submitter = resource.get("submitter")
            if not _is_owner(owner, submitter):
                _raise_and_audit(status_code=403, detail="OWNERSHIP_REQUIRED")
        if not (is_staff or is_manager or is_steward):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    elif action == "reopen_quarantine":
        if is_staff:
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")
        if not (is_manager or is_steward or is_privacy):
            _raise_and_audit(status_code=403, detail="ROLE_DENIED")
        if first_actor_id and first_actor_id == principal.subject_id:
            _raise_and_audit(status_code=409, detail="SECOND_ACTOR_REQUIRED")

    else:
        # Default deny-by-default for unknown actions
        _raise_and_audit(status_code=403, detail="ROLE_DENIED")

    # Native rollout is an additional restriction on this same authorization
    # decision, never a substitute for current role, ownership or field scope.
    # The API composition has already bound the real same-engine flag owner.
    enabled = True
    if required_feature_flag is not None and not flag_read_failed:
        from shared.infrastructure.persistence.feature_flags import FeatureFlagStoreUnavailable

        key, owner = required_feature_flag
        try:
            enabled = owner.is_enabled(key, tenant_id=target_tenant,
                source_id=resource.get("source_id") if resource is not None else None)
        except FeatureFlagStoreUnavailable:
            flag_read_failed = True
    if flag_read_failed:
        _raise_and_audit(status_code=503, detail="FEATURE_FLAG_STORE_UNAVAILABLE",
            decision=Decision.deny("FEATURE_FLAG_STORE_UNAVAILABLE", policy_id="intake_feature_flag"))
    if not enabled:
        _raise_and_audit(status_code=403, detail="FEATURE_FLAG_DISABLED",
            decision=Decision.deny("FEATURE_FLAG_DISABLED", policy_id="intake_feature_flag"))

    # Mandatory immutable audit recording for all authorized intake actions
    if audit_log is not None:
        decision = (
            tenant_decision
            if "cross_tenant_waiver" in tenant_decision.obligations
            else Decision.allow("authorized")
        )
        audit_log.record(_access_event(principal, map_action_to_enum(action), target, decision, correlation_id))





def mask_listing(principal: Principal, listing: dict[str, Any]) -> dict[str, Any]:
    """Mask fields based on principal clearance and field classification."""
    clearance = principal.scope.clearance if principal.authenticated else DataClassification.PUBLIC
    if clearance >= DataClassification.CONFIDENTIAL:
        return listing

    masked = listing.copy()
    # Mask INTERNAL fields (clearance < INTERNAL)
    if clearance < DataClassification.INTERNAL:
        for field in ("address", "rentPerMonth", "areaPing", "floor"):
            if field in masked:
                masked[field] = None
                masked[f"{field}_masked"] = True
                masked[f"{field}_mask_reason_code"] = "FIELD_MASKED"

    # Mask CONFIDENTIAL fields (clearance < CONFIDENTIAL)
    if clearance < DataClassification.CONFIDENTIAL:
        for field in ("coordinates", "rawSnapshot", "brokerCompany", "contactEmail", "sourceUrl"):
            if field in masked:
                masked[field] = None
                masked[f"{field}_masked"] = True
                masked[f"{field}_mask_reason_code"] = "FIELD_MASKED"

    return masked


def mask_listing_history(principal: Principal, history: dict[str, Any]) -> dict[str, Any]:
    """Apply the ``mask_listing`` classes to a listing's photo and value history.

    A photo reference is source evidence, like ``rawSnapshot``.
    """
    clearance = principal.scope.clearance if principal.authenticated else DataClassification.PUBLIC
    if clearance >= DataClassification.CONFIDENTIAL:
        return history
    states = [history["photos"]["current"], *history["photos"]["history"]]
    states = [{**state, "photos": [{**photo, "objectUri": None} for photo in state["photos"]]} for state in states]
    versions = history["versions"]
    if clearance < DataClassification.INTERNAL:
        versions = [{**version, "changes": [
            {**change, "before": None, "after": None, "masked": True}
            if change["field"] in ("address", "rent", "areaPing", "floor") else change
            for change in version["changes"]
        ]} for version in versions]
    return {**history, "photos": {"current": states[0], "history": states[1:]}, "versions": versions}


def can_read_listing_photo_content(principal: Principal) -> bool:
    """Photo bytes carry the same class as the reference ``mask_listing_history`` withholds."""
    return principal.authenticated and principal.scope.clearance >= DataClassification.CONFIDENTIAL


def mask_intake(principal: Principal, intake: dict[str, Any]) -> dict[str, Any]:
    """Mask fields based on principal clearance and field classification."""
    clearance = principal.scope.clearance if principal.authenticated else DataClassification.PUBLIC
    masked = intake.copy()

    # Mask the canonical v1 FieldValue collection according to each field's
    # declared classification. Field names are not a safe substitute for the
    # classification carried by the contract.
    if "fields" in masked and isinstance(masked["fields"], list):
        fields = []
        masked_field_paths = list(masked.get("masked_fields") or [])
        for field_info in masked["fields"]:
            if not isinstance(field_info, dict):
                fields.append(field_info)
                continue

            field_info_copy = field_info.copy()
            raw_classification = field_info_copy.get("classification")
            try:
                if isinstance(raw_classification, DataClassification):
                    field_class = raw_classification
                else:
                    field_class = DataClassification[str(raw_classification).upper()]
            except (KeyError, AttributeError):
                # Unknown classifications fail closed so a schema drift cannot
                # disclose values before policy support is deployed.
                field_class = None

            if field_info_copy.get("masked") is True or field_class is None or clearance < field_class:
                for value_key in ("parsed", "normalized", "corrected", "effective"):
                    field_info_copy[value_key] = None
                if "confidence" in field_info_copy:
                    field_info_copy["confidence"] = None
                for reason_key in ("correction_reason", "correctionReason"):
                    if reason_key in field_info_copy:
                        field_info_copy[reason_key] = None
                field_info_copy["masked"] = True
                field_info_copy["mask_reason_code"] = "FIELD_MASKED"
                field_path = field_info_copy.get("field_path")
                if field_path and field_path not in masked_field_paths:
                    masked_field_paths.append(field_path)

            fields.append(field_info_copy)
        masked["fields"] = fields
        masked["masked_fields"] = masked_field_paths

    # Mask parsedFields
    if "parsedFields" in masked and isinstance(masked["parsedFields"], dict):
        parsed = {}
        for key, field_info in masked["parsedFields"].items():
            field_info_copy = field_info.copy()

            # Decide if this field is sensitive based on its name
            # INTERNAL: address, rent, areaPing, floor
            # CONFIDENTIAL: coordinates, rawSnapshot, brokerCompany, contactEmail, photos
            # RESTRICTED: contactPhone, brokerEmail, privateNotes
            field_class = DataClassification.PUBLIC
            if key in ("address", "rent", "areaPing", "floor"):
                field_class = DataClassification.INTERNAL
            elif key in ("coordinates", "rawSnapshot", "brokerCompany", "contactEmail", "photos"):
                field_class = DataClassification.CONFIDENTIAL
            elif key in ("contactPhone", "brokerEmail", "privateNotes"):
                field_class = DataClassification.RESTRICTED

            if field_info_copy.get("masked") is True or clearance < field_class:
                field_info_copy["sourceValue"] = None
                field_info_copy["normalizedValue"] = None
                field_info_copy["correctedValue"] = None
                for reason_key in ("correction_reason", "correctionReason"):
                    if reason_key in field_info_copy:
                        field_info_copy[reason_key] = None
                field_info_copy["masked"] = True
                field_info_copy["mask_reason_code"] = "FIELD_MASKED"

            parsed[key] = field_info_copy
        masked["parsedFields"] = parsed

    # Mask top-level rawSnapshot/originalUrl if needed
    if clearance < DataClassification.CONFIDENTIAL:
        if "rawSnapshot" in masked:
            masked["rawSnapshot"] = None
            masked["rawSnapshot_masked"] = True
            masked["rawSnapshot_mask_reason_code"] = "FIELD_MASKED"
        if "originalUrl" in masked:
            masked["originalUrl"] = None
            masked["originalUrl_masked"] = True
            masked["originalUrl_mask_reason_code"] = "FIELD_MASKED"

    # The retained before/after match history can name other Listings and
    # contain their signals. Intake access alone does not grant those resource
    # reads. Keep this new audit evidence internally, without exposing it in
    # any Intake HTTP presentation or mutating its stored receipt.
    events = masked.get("auditEvents")
    if isinstance(events, list):
        projected_events = []
        for event in events:
            metadata = event.get("metadata") if isinstance(event, dict) else None
            before_after = metadata.get("beforeAfter") if isinstance(metadata, dict) else None
            if isinstance(before_after, dict) and "matchResult" in before_after:
                event = deepcopy(event)
                event["metadata"]["beforeAfter"].pop("matchResult")
            projected_events.append(event)
        masked["auditEvents"] = projected_events

    return masked


def mask_batch_intake_job(principal: Principal, job: dict[str, Any]) -> dict[str, Any]:
    """Apply intake field policy to raw batch rows and unstructured errors.

    Unknown import columns and free-form diagnostics have no classification
    contract, so they stay restricted. Mask copies only: job payloads can alias
    the in-memory queue's authoritative record.
    """
    clearance = principal.scope.clearance if principal.authenticated else DataClassification.PUBLIC
    if clearance >= DataClassification.RESTRICTED:
        return job
    masked = deepcopy(job)
    masked["error_message"] = None
    aliases = {
        "address_raw": "address", "addressRaw": "address", "address": "address",
        "rent_per_month": "rent", "rentPerMonth": "rent", "rent": "rent",
        "area_ping": "areaPing", "areaPing": "areaPing", "floor": "floor",
        "coordinates": "coordinates", "rawSnapshot": "rawSnapshot",
        "brokerCompany": "brokerCompany", "contactEmail": "contactEmail",
        "contactPhone": "contactPhone", "brokerEmail": "brokerEmail",
        "privateNotes": "privateNotes",
    }
    payload = masked.get("payload")
    if not isinstance(payload, dict):
        return masked
    for field, value in list(payload.items()):
        if field in ("items", "rows") and isinstance(value, list):
            rows = []
            for row in value:
                if not isinstance(row, dict):
                    rows.append(None)
                    continue
                clean = {}
                for key, raw in row.items():
                    if key == "item_id":
                        clean[key] = raw
                    elif key in aliases:
                        canonical = aliases[key]
                        view = mask_intake(
                            principal, {"parsedFields": {canonical: {"sourceValue": raw}}}
                        )
                        clean[key] = view["parsedFields"][canonical].get("sourceValue")
                    else:
                        clean[key] = None
                rows.append(clean)
            payload[field] = rows
        elif field not in ("tenant_id", "submitter", "actor_role_id", "receipt", "summary"):
            payload[field] = None
    receipt = payload.get("receipt")
    if isinstance(receipt, dict):
        for item in receipt.get("items", []):
            if isinstance(item, dict) and isinstance(item.get("error"), dict):
                item["error"]["message"] = "Item processing failed; details are restricted"
                item["error"]["details"] = None
    return masked
