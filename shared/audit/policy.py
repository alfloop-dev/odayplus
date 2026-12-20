"""Audit policy: which actions must be audited, PII masking, and security
audit-event construction.

Source baseline: ODP-SD-09 §11 (audited actions), §7 (PII masking),
ODP-SA-04 §7 (high-risk actions), §9 ODP-AC-AUTH-005, ODP-SA-08 §5.

This module is additive on top of the canonical platform audit record
(:class:`shared.audit.events.AuditEvent` + ``InMemoryAuditLog`` from R0-003):
it does not redefine the record, it provides the security-domain policy and a
builder that emits a canonical ``AuditEvent`` for authorization decisions.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from shared.auth.identity import DataClassification, Principal
from shared.auth.rbac import Action

from .events import AuditEvent

if TYPE_CHECKING:
    from shared.auth.abac import AccessRequest, Decision


# Canonical security audit outcomes (usable directly as the AuditEvent.outcome
# string, since StrEnum members are str).
class AuditOutcome(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    SUCCESS = "success"
    FAILURE = "failure"


# event_type used for all authorization decisions written to the audit log.
SECURITY_EVENT_TYPE = "security.authorization"


@runtime_checkable
class AuditRecorder(Protocol):
    """Anything that can record an audit event (e.g. ``InMemoryAuditLog``)."""

    def record(self, event: AuditEvent) -> AuditEvent: ...


# High-risk verbs that always require policy hooks + audit (ODP-SA-04 §7).
HIGH_RISK_ACTIONS: frozenset[Action] = frozenset(
    {Action.APPROVE, Action.EXECUTE, Action.PUBLISH, Action.OVERRIDE, Action.ROLLBACK}
)

# Actions that must always be audited regardless of risk (ODP-SD-09 §11):
# create/modify/approve/reject/override of decisions, exports, releases, etc.
ALWAYS_AUDITED_ACTIONS: frozenset[Action] = HIGH_RISK_ACTIONS | frozenset(
    {Action.CREATE, Action.UPDATE, Action.DELETE, Action.EXPORT}
)

# Viewing or exporting data at/above this level must be audited (SD-09 §11.2).
AUDIT_VISIBILITY_THRESHOLD = DataClassification.RESTRICTED

# Canonical retained-evidence ledger observer coverage contract.
REQUIRED_FULL_LEDGER_CLASSIFICATION = DataClassification.HIGHLY_RESTRICTED
LEDGER_CANDIDATE_SCOPE_AXES: tuple[str, ...] = (
    "assigned_area_ids",
    "brand_ids",
    "heat_zone_ids",
    "region_ids",
    "store_ids",
)
LEDGER_OBSERVER_COVERAGE_KEYS: frozenset[str] = frozenset(
    {
        "effective_classification",
        "required_classification",
        "covers_all_classifications",
        "candidate_scope",
        "restricted_candidate_axes",
        "covers_all_candidates",
        "complete",
    }
)


def ledger_observer_coverage(principal: Principal) -> dict[str, Any]:
    """Describe ledger observer coverage solely from ``principal.scope``.

    Never inspects persisted records, so the completeness signal cannot act as
    an existence oracle for hidden retained exports.
    """
    effective_clearance = (
        principal.scope.clearance
        if isinstance(principal.scope.clearance, DataClassification)
        else DataClassification.PUBLIC
    )
    covers_all_classifications = effective_clearance >= REQUIRED_FULL_LEDGER_CLASSIFICATION
    restricted_axes = sorted(
        axis for axis in LEDGER_CANDIDATE_SCOPE_AXES if bool(getattr(principal.scope, axis, ()))
    )
    covers_all_candidates = not restricted_axes
    return {
        "effective_classification": effective_clearance.name,
        "required_classification": REQUIRED_FULL_LEDGER_CLASSIFICATION.name,
        "covers_all_classifications": covers_all_classifications,
        "candidate_scope": "tenant_wide" if covers_all_candidates else "restricted",
        "restricted_candidate_axes": restricted_axes,
        "covers_all_candidates": covers_all_candidates,
        "complete": covers_all_classifications and covers_all_candidates,
    }


def ledger_observer_coverage_contract_problems(
    coverage: Any, *, label: str = "ledger"
) -> list[str]:
    """Validate structural and internal consistency of any ``observer_coverage`` block."""
    if not isinstance(coverage, Mapping):
        return [f"{label}:observer_coverage_missing"]
    if set(coverage.keys()) != LEDGER_OBSERVER_COVERAGE_KEYS:
        return [f"{label}:observer_coverage_keys_invalid"]
    problems: list[str] = []
    effective = coverage.get("effective_classification")
    effective_valid = isinstance(effective, str) and effective in DataClassification.__members__
    if not effective_valid:
        problems.append(f"{label}:observer_classification_invalid")
    if coverage.get("required_classification") != REQUIRED_FULL_LEDGER_CLASSIFICATION.name:
        problems.append(f"{label}:observer_required_classification_invalid")
    covers_class = coverage.get("covers_all_classifications")
    covers_class_bool = type(covers_class) is bool
    if not covers_class_bool:
        problems.append(f"{label}:observer_classification_coverage_invalid")
    elif effective_valid and covers_class is not (
        DataClassification[effective] >= REQUIRED_FULL_LEDGER_CLASSIFICATION
    ):
        problems.append(f"{label}:observer_classification_coverage_inconsistent")
    restricted_axes = coverage.get("restricted_candidate_axes")
    axes_valid = (
        isinstance(restricted_axes, list)
        and all(
            isinstance(axis, str) and axis in LEDGER_CANDIDATE_SCOPE_AXES
            for axis in restricted_axes
        )
        and restricted_axes == sorted(set(restricted_axes))
    )
    if not axes_valid:
        problems.append(f"{label}:observer_candidate_axes_invalid")
    covers_candidates = coverage.get("covers_all_candidates")
    covers_candidates_bool = type(covers_candidates) is bool
    if not covers_candidates_bool:
        problems.append(f"{label}:observer_candidate_coverage_invalid")
    elif axes_valid and covers_candidates is not (len(restricted_axes) == 0):
        problems.append(f"{label}:observer_candidate_coverage_inconsistent")
    candidate_scope = coverage.get("candidate_scope")
    if candidate_scope not in {"tenant_wide", "restricted"}:
        problems.append(f"{label}:observer_candidate_scope_invalid")
    elif axes_valid:
        expected_scope = "tenant_wide" if not restricted_axes else "restricted"
        if candidate_scope != expected_scope:
            problems.append(f"{label}:observer_candidate_scope_inconsistent")
    complete = coverage.get("complete")
    if type(complete) is not bool:
        problems.append(f"{label}:observer_coverage_complete_invalid")
    elif covers_class_bool and covers_candidates_bool and complete is not (
        covers_class and covers_candidates
    ):
        problems.append(f"{label}:observer_coverage_complete_inconsistent")
    return problems


def ledger_observer_coverage_problems(coverage: Any, *, label: str = "ledger") -> list[str]:
    """Validate that a ledger ``observer_coverage`` block proves full coverage."""
    if not isinstance(coverage, Mapping):
        return [f"{label}:observer_coverage_missing"]
    keys = set(coverage.keys())
    if keys != LEDGER_OBSERVER_COVERAGE_KEYS:
        return [f"{label}:observer_coverage_keys_invalid"]
    problems: list[str] = []
    effective = coverage.get("effective_classification")
    if (
        not isinstance(effective, str)
        or effective not in DataClassification.__members__
        or DataClassification[effective] < REQUIRED_FULL_LEDGER_CLASSIFICATION
    ):
        problems.append(f"{label}:observer_classification_insufficient")
    if coverage.get("required_classification") != REQUIRED_FULL_LEDGER_CLASSIFICATION.name:
        problems.append(f"{label}:observer_required_classification_invalid")
    covers_class = coverage.get("covers_all_classifications")
    if type(covers_class) is not bool or covers_class is not True:
        problems.append(f"{label}:observer_classification_coverage_incomplete")
    if coverage.get("candidate_scope") != "tenant_wide":
        problems.append(f"{label}:observer_candidate_scope_restricted")
    restricted_axes = coverage.get("restricted_candidate_axes")
    if not isinstance(restricted_axes, list) or restricted_axes != []:
        problems.append(f"{label}:observer_candidate_axes_restricted")
    covers_candidates = coverage.get("covers_all_candidates")
    if type(covers_candidates) is not bool or covers_candidates is not True:
        problems.append(f"{label}:observer_candidate_coverage_incomplete")
    complete = coverage.get("complete")
    if type(complete) is not bool or complete is not True:
        problems.append(f"{label}:observer_coverage_incomplete")
    return problems


def ledger_observer_coverage_complete(coverage: Any) -> bool:
    """Return True iff ``coverage`` strictly proves full ledger visibility."""
    return not ledger_observer_coverage_problems(coverage)


def is_high_risk(action: Action) -> bool:
    return action in HIGH_RISK_ACTIONS


def requires_audit(
    action: Action,
    data_classification: DataClassification = DataClassification.CONFIDENTIAL,
) -> bool:
    """True when the action/data combination must be written to the audit log."""

    if action in ALWAYS_AUDITED_ACTIONS:
        return True
    # Reads of restricted data (PII, valuations, deal room) are audited too.
    return data_classification >= AUDIT_VISIBILITY_THRESHOLD


# --- PII masking (ODP-SD-09 §7, ODP-SA-08 §5) ------------------------------

def mask_phone(value: str, *, visible: int = 3) -> str:
    """Mask a phone number, keeping the last ``visible`` digits (SD-09 §7)."""

    digits = [c for c in value if c.isdigit()]
    if len(digits) <= visible:
        return "*" * len(digits)
    masked = "*" * (len(digits) - visible) + "".join(digits[-visible:])
    return masked


def mask_email(value: str) -> str:
    """Mask the local part of an email, keeping the first character + domain."""

    if "@" not in value:
        return mask_text(value)
    local, _, domain = value.partition("@")
    if not local:
        return "@" + domain
    head = local[0]
    return f"{head}{'*' * (len(local) - 1)}@{domain}"


def mask_text(value: str, *, visible: int = 0) -> str:
    """Generic masking: replace all but the last ``visible`` characters."""

    if visible <= 0 or len(value) <= visible:
        return "*" * len(value)
    return "*" * (len(value) - visible) + value[-visible:]


# --- security audit events (ODP-AC-AUTH-005) -------------------------------

def build_security_event(request: AccessRequest, decision: Decision) -> AuditEvent:
    """Build a canonical AuditEvent for an authorization decision.

    ODP-AC-AUTH-005 requires permission failures to record actor, time, IP,
    resource, and reason. Actor/time/resource map to AuditEvent fields;
    IP/reason/policy and scope ids live in ``metadata``.
    """

    resource = request.resource
    outcome = AuditOutcome.ALLOW if decision.allowed else AuditOutcome.DENY
    resource_ref = resource.type
    if resource.resource_id:
        resource_ref = f"{resource.type}/{resource.resource_id}"
    correlation_id = (
        request.environment.attributes.get("correlation_id")
        if request.environment.attributes
        else None
    )
    return AuditEvent(
        event_type=SECURITY_EVENT_TYPE,
        actor=request.principal.subject_id,
        action=request.action.value,
        resource=resource_ref,
        outcome=outcome.value,
        correlation_id=correlation_id or "unknown",
        metadata={
            "source_ip": request.environment.source_ip,
            "reason": decision.reason,
            "policy_id": decision.policy_id,
            "tenant_id": resource.tenant_id or request.principal.tenant_id,
            "data_classification": resource.data_classification.name,
            "obligations": sorted(decision.obligations),
        },
    )
