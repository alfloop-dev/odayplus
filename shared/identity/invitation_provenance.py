"""Pure invitation provenance predicates for authenticated identity/audit reads.

Not an authentication or approval mechanism. Callers must obtain records through
existing verified tenant/session boundaries; arbitrary receipts grant nothing.
"""
from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

SCOPE_AXES: tuple[str, ...] = (
    "brand_ids",
    "region_ids",
    "store_ids",
    "assigned_area_ids",
    "heat_zone_ids",
    "modules",
)
VALID_CLEARANCES: frozenset[str] = frozenset(
    {"PUBLIC", "INTERNAL", "CONFIDENTIAL", "RESTRICTED", "HIGHLY_RESTRICTED"}
)
OPERATOR_PRESET_KIND = "operator-account-v1"
#: Canonical non-admin roles assigned to the seven SIMULATED business actors (#1926 / #1927 §5.1).
SIMULATED_BUSINESS_ROLES: frozenset[str] = frozenset(
    {
        "operations_manager",
        "marketing_manager",
        "pricing_manager",
        "expansion_user",
        "site_reviewer",
        "executive",
        "franchisee",
        "operator_viewer",
    }
)


@dataclass(frozen=True)
class BusinessInvitationCheckResult:
    """Structured provenance result for one business account readback."""

    ok: bool
    provenance: dict[str, Any] | None
    failures: tuple[str, ...] = ()


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _is_event_sequence(events: Any) -> bool:
    return (
        isinstance(events, Sequence)
        and not isinstance(events, (str, bytes, bytearray))
        and all(isinstance(event, Mapping) for event in events)
    )


def _unique_string_list(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not value:
        return None
    if any(type(item) is not str or not item for item in value):
        return None
    if len(set(value)) != len(value):
        return None
    return sorted(value)


def _validated_operator_scope(raw_scope: Any) -> dict[str, Any] | None:
    if not isinstance(raw_scope, dict):
        return None
    expected_keys = {"tenant_id", "clearance", *SCOPE_AXES}
    if set(raw_scope) != expected_keys:
        return None
    tenant_id = raw_scope.get("tenant_id")
    if not isinstance(tenant_id, str) or canonical_uuid(tenant_id) != tenant_id:
        return None
    clearance = raw_scope.get("clearance")
    if type(clearance) is not str or clearance not in VALID_CLEARANCES:
        return None
    normalized: dict[str, Any] = {"tenant_id": tenant_id, "clearance": clearance}
    for axis in SCOPE_AXES:
        values = raw_scope.get(axis)
        if (
            not isinstance(values, list)
            or len(values) > 100
            or any(type(item) is not str or not item or len(item) > 128 for item in values)
            or values != sorted(set(values))
        ):
            return None
        normalized[axis] = list(values)
    return normalized


def canonical_uuid(value: Any) -> str | None:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


def identity_snapshot(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The identity facts a refused tenant move must leave untouched.

    Returns ``None`` when any of them is absent, so a readback that drops a
    field is treated as changed rather than silently compared as missing.
    """
    subject_id = record.get("subject_id")
    username = record.get("username")
    roles = record.get("roles")
    status = record.get("status")
    scope = record.get("scope")
    if not (
        isinstance(subject_id, str)
        and subject_id
        and isinstance(username, str)
        and username
        and isinstance(roles, list)
        and roles
        and isinstance(status, str)
        and status
        and isinstance(scope, dict)
        and canonical_uuid(scope.get("tenant_id")) is not None
    ):
        return None
    return {
        "subject_id": subject_id,
        "username": username,
        "roles": sorted(str(r) for r in roles),
        "status": status,
        "scope": json.loads(json.dumps(scope, sort_keys=True)),
    }


def _verify_invitation_lifecycle(
    record: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    expected_roles: list[str],
    expected_scope: dict[str, Any],
    expected_preset_scope: dict[str, Any],
    expected_must_change: bool,
) -> tuple[dict[str, str] | None, tuple[str, ...]]:
    """Shared strict invitation issue/accept/audit lifecycle verifier."""
    if not _is_event_sequence(events):
        return None, ("audit_events_invalid",)
    account = record.get("subject_id")
    snapshot = identity_snapshot(record)
    if snapshot is None or canonical_uuid(account) != account:
        return None, ("identity_record_invalid",)
    tenant = snapshot["scope"]["tenant_id"]
    if (
        snapshot["roles"] != expected_roles
        or snapshot["status"] != "active"
        or snapshot["scope"] != expected_scope
    ):
        return None, ("identity_snapshot_mismatch",)

    accepts = [
        e
        for e in events
        if e.get("event_type") == "identity.account.accept"
        and account
        in {
            e.get("actor"),
            _as_dict(e.get("metadata")).get("account_id"),
            _as_dict(e.get("metadata")).get("subject_id"),
        }
    ]
    if not accepts:
        return None, ("accept_event_missing",)
    if len(accepts) != 1:
        return None, ("duplicate_accept_event",)
    if any(
        e.get("event_type") == "identity.account.bootstrap"
        and account
        in {
            e.get("actor"),
            _as_dict(e.get("metadata")).get("account_id"),
            _as_dict(e.get("metadata")).get("subject_id"),
        }
        for e in events
    ):
        return None, ("bootstrap_event_forbidden",)

    accept = accepts[0]
    meta = _as_dict(accept.get("metadata"))
    invitation = meta.get("invitation_id")
    if canonical_uuid(invitation) != invitation or invitation is None:
        return None, ("invitation_id_invalid",)

    issues = [
        e
        for e in events
        if e.get("event_type") == "identity.account.invite"
        and _as_dict(e.get("metadata")).get("invitation_id") == invitation
    ]
    related_accepts = [
        e
        for e in events
        if e.get("event_type") == "identity.account.accept"
        and _as_dict(e.get("metadata")).get("invitation_id") == invitation
    ]
    if not issues:
        return None, ("invite_event_missing",)
    if len(issues) != 1:
        return None, ("duplicate_invite_event",)
    if len(related_accepts) != 1:
        return None, ("duplicate_invitation_accept",)
    # A duplicate/revoked/replayed lifecycle is not provenance for this account.
    if any(
        e.get("event_type") == "identity.account.invitation_revoked"
        and _as_dict(e.get("metadata")).get("invitation_id") == invitation
        for e in events
    ):
        return None, ("invitation_revoked",)

    issue = issues[0]
    preset = _as_dict(issue.get("metadata"))
    actor = issue.get("actor")
    failures: list[str] = []
    if (
        actor is None
        or canonical_uuid(actor) != actor
        or actor == account
        or record.get("updated_by") != actor
    ):
        failures.append("issuer_mismatch")
    if (
        accept.get("actor") != account
        or meta.get("account_id") != account
        or meta.get("subject_id") != account
    ):
        failures.append("accept_account_mismatch")
    if meta.get("tenant_id") != tenant or preset.get("tenant_id") != tenant:
        failures.append("event_tenant_mismatch")
    if meta.get("roles") != expected_roles or preset.get("preset_roles") != expected_roles:
        failures.append("event_roles_mismatch")
    if meta.get("scope") != expected_scope:
        failures.append("accept_scope_mismatch")
    if preset.get("preset_scope") != expected_preset_scope:
        failures.append("preset_scope_mismatch")
    if meta.get("status") != "active":
        failures.append("accept_status_mismatch")
    if meta.get("must_change") is not expected_must_change:
        failures.append("accept_must_change_mismatch")

    for label, event in (("invite", issue), ("accept", accept)):
        if (
            event.get("outcome") != "success"
            or event.get("resource") != f"identity.invitation:{invitation}"
            or event.get("correlation_id") != f"identity-invitation-{invitation}"
            or canonical_uuid(event.get("event_id")) != event.get("event_id")
            or event.get("event_id") is None
        ):
            failures.append(f"{label}_envelope_invalid")
    if issue.get("event_id") is not None and issue.get("event_id") == accept.get("event_id"):
        failures.append("duplicate_event_id")

    issue_ts = issue.get("timestamp")
    accept_ts = accept.get("timestamp")
    expires_ts = preset.get("expires_at")
    if not (isinstance(issue_ts, str) and isinstance(accept_ts, str) and isinstance(expires_ts, str)):
        failures.append("invitation_timestamps_invalid")
    else:
        try:
            issued = datetime.fromisoformat(issue_ts)
            accepted = datetime.fromisoformat(accept_ts)
            expires = datetime.fromisoformat(expires_ts)
            if (
                any(t.tzinfo is None for t in (issued, accepted, expires))
                or not issued <= accepted < expires
                or not timedelta(0) < expires - issued <= timedelta(hours=72)
            ):
                failures.append("invitation_timestamps_invalid")
        except (TypeError, ValueError, OverflowError):
            failures.append("invitation_timestamps_invalid")

    if failures:
        return None, tuple(dict.fromkeys(failures))
    return {
        "invitation_id": invitation,
        "issue_event_id": str(issue["event_id"]),
        "accept_event_id": str(accept["event_id"]),
        "issuer_account_id": str(actor),
    }, ()


def invitation_provenance(
    record: Mapping[str, Any], events: Sequence[Mapping[str, Any]],
) -> dict[str, str] | None:
    """Bind a pure admin to one real issue/accept pair, never a fake bootstrap.

    Inputs come only from the authenticated identity administration readback.
    No receipt/config switch can waive the existing role or release checks.
    """
    snapshot = identity_snapshot(record)
    if snapshot is None:
        return None
    tenant = snapshot["scope"]["tenant_id"]
    fixed_scope = {
        "tenant_id": tenant,
        "clearance": "CONFIDENTIAL",
        **{axis: [] for axis in SCOPE_AXES},
    }
    provenance, _ = _verify_invitation_lifecycle(
        record,
        events,
        expected_roles=["platform_admin"],
        expected_scope=fixed_scope,
        expected_preset_scope=fixed_scope,
        expected_must_change=False,
    )
    return provenance


def _extract_expected_operator_preset(
    record: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    normalized_scope: dict[str, Any],
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """Validate and project the operator-account-v1 preset_scope from the issue event."""
    account = record.get("subject_id")
    username = record.get("username")
    if not isinstance(account, str) or not isinstance(username, str) or not _is_event_sequence(events):
        return None, ()
    accepts = [
        e
        for e in events
        if e.get("event_type") == "identity.account.accept"
        and account
        in {
            e.get("actor"),
            _as_dict(e.get("metadata")).get("account_id"),
            _as_dict(e.get("metadata")).get("subject_id"),
        }
    ]
    if len(accepts) != 1:
        return None, ()
    invitation = _as_dict(accepts[0].get("metadata")).get("invitation_id")
    if canonical_uuid(invitation) != invitation or invitation is None:
        return None, ()
    issues = [
        e
        for e in events
        if e.get("event_type") == "identity.account.invite"
        and _as_dict(e.get("metadata")).get("invitation_id") == invitation
    ]
    if len(issues) != 1:
        return None, ()
    preset_scope = _as_dict(issues[0].get("metadata")).get("preset_scope")
    if not isinstance(preset_scope, dict):
        return None, ("preset_scope_invalid",)
    expected_keys = {"kind", "username", "display_name", "scope", "must_change"}
    if set(preset_scope) != expected_keys:
        return None, ("preset_scope_invalid",)
    display_name = preset_scope.get("display_name")
    if (
        preset_scope.get("kind") != OPERATOR_PRESET_KIND
        or preset_scope.get("username") != username
        or not isinstance(display_name, str)
        or len(display_name) > 255
        or preset_scope.get("must_change") is not True
    ):
        return None, ("preset_scope_invalid",)
    record_name = record.get("name")
    if isinstance(record_name, str) and (display_name or username) != record_name:
        return None, ("display_name_mismatch",)
    if preset_scope.get("scope") != normalized_scope:
        return None, ("preset_scope_mismatch",)
    return {
        "kind": OPERATOR_PRESET_KIND,
        "username": username,
        "display_name": display_name,
        "scope": normalized_scope,
        "must_change": True,
    }, ()


def verify_business_invitation_provenance(
    record: Mapping[str, Any] | None,
    events: Sequence[Mapping[str, Any]] | None,
    *,
    principal: Mapping[str, Any] | None,
    expected_tenant_id: str,
    foreign_tenant_id: str | None = None,
    expected_account_id: str | None = None,
    expected_username: str | None = None,
    required_any_roles: Collection[str] | None = None,
    forbidden_roles: Collection[str] | None = None,
    required_store_ids: Collection[str] = (),
    forbidden_store_ids: Collection[str] = (),
    expected_store_ids: Collection[str] | None = None,
    require_explicit_store_scope: bool = False,
) -> BusinessInvitationCheckResult:
    """Verify one non-admin business actor against authenticated invite/accept/principal reads."""
    failures: list[str] = []

    expected_tenant = canonical_uuid(expected_tenant_id)
    if expected_tenant is None or expected_tenant != expected_tenant_id:
        failures.append("expected_tenant_invalid")
    foreign_tenant: str | None = None
    if foreign_tenant_id is not None:
        foreign_tenant = canonical_uuid(foreign_tenant_id)
        if foreign_tenant is None or foreign_tenant != foreign_tenant_id or foreign_tenant == expected_tenant:
            failures.append("foreign_tenant_invalid")

    req_stores_list = [s for s in required_store_ids]
    forb_stores_list = [s for s in forbidden_store_ids]
    exp_stores_list = list(expected_store_ids) if expected_store_ids is not None else None
    if any(type(s) is not str or not s for s in (*req_stores_list, *forb_stores_list, *(exp_stores_list or ()))):
        failures.append("store_scope_conflict")
    required_stores = set(req_stores_list)
    forbidden_stores = set(forb_stores_list)
    if required_stores & forbidden_stores or (
        exp_stores_list is not None
        and (set(exp_stores_list) & forbidden_stores or not required_stores.issubset(exp_stores_list))
    ):
        failures.append("store_scope_conflict")

    if not isinstance(record, Mapping):
        failures.append("identity_record_missing")
    if not _is_event_sequence(events):
        failures.append("audit_events_missing")
    if not isinstance(principal, Mapping):
        failures.append("principal_readback_missing")

    if not isinstance(record, Mapping):
        return BusinessInvitationCheckResult(False, None, tuple(dict.fromkeys(failures)))

    account = record.get("subject_id")
    snapshot = identity_snapshot(record)
    roles = _unique_string_list(record.get("roles"))
    if snapshot is None or canonical_uuid(account) != account or roles is None:
        failures.append("identity_record_invalid")
    else:
        if snapshot["status"] != "active":
            failures.append("account_inactive")
        if expected_account_id is not None and account != expected_account_id:
            failures.append("account_id_mismatch")
        if expected_username is not None and snapshot["username"] != expected_username:
            failures.append("username_mismatch")
        role_set = set(roles)
        if "platform_admin" in role_set:
            failures.append("platform_admin_forbidden")
        if role_set - SIMULATED_BUSINESS_ROLES:
            failures.append("disallowed_business_role")
        if required_any_roles is not None and not (role_set & set(required_any_roles)):
            failures.append("expected_role_missing")
        if forbidden_roles is not None and (role_set & set(forbidden_roles)):
            failures.append("forbidden_role_present")

    normalized_scope = _validated_operator_scope(record.get("scope"))
    if normalized_scope is None:
        failures.append("scope_invalid")
    else:
        tenant = normalized_scope["tenant_id"]
        if foreign_tenant is not None and tenant == foreign_tenant:
            failures.append("cross_tenant_record")
        elif expected_tenant is not None and tenant != expected_tenant:
            failures.append("record_tenant_mismatch")

        store_ids = normalized_scope["store_ids"]
        store_set = set(store_ids)
        if store_set & forbidden_stores:
            failures.append("cross_store_scope")
        effective_roles = set(roles or ())
        needs_explicit_store = require_explicit_store_scope or "franchisee" in effective_roles
        if needs_explicit_store and not store_ids:
            failures.append("store_scope_missing")
        if required_stores and (needs_explicit_store or bool(store_ids)) and not (required_stores <= store_set):
            failures.append("store_scope_mismatch")
        if exp_stores_list is not None and store_ids != sorted(set(exp_stores_list)):
            failures.append("store_scope_mismatch")

    if isinstance(principal, Mapping) and snapshot is not None and canonical_uuid(account) == account and roles is not None:
        if principal.get("account_id") != account:
            failures.append("principal_account_mismatch")
        p_tenant = canonical_uuid(principal.get("tenant_id"))
        if foreign_tenant is not None and p_tenant == foreign_tenant:
            failures.append("cross_tenant_principal")
        elif expected_tenant is not None and p_tenant != expected_tenant:
            failures.append("principal_tenant_mismatch")
        p_roles = _unique_string_list(principal.get("roles"))
        if p_roles is None or "platform_admin" in p_roles or p_roles != roles:
            failures.append("principal_roles_mismatch")
        if "scope" in principal and principal.get("scope") is not None:
            if normalized_scope is None or _validated_operator_scope(principal.get("scope")) != normalized_scope:
                failures.append("principal_scope_mismatch")

    lifecycle: dict[str, str] | None = None
    if (
        _is_event_sequence(events)
        and snapshot is not None
        and canonical_uuid(account) == account
        and roles is not None
        and normalized_scope is not None
    ):
        assert events is not None
        if any(
            e.get("event_type") in {"identity.account.roles_updated", "identity.account.status_updated"}
            and account
            in {
                _as_dict(e.get("metadata")).get("account_id"),
                _as_dict(e.get("metadata")).get("subject_id"),
            }
            for e in events
        ):
            failures.append("post_invite_mutation_present")
        expected_preset_scope, preset_failures = _extract_expected_operator_preset(
            record,
            events,
            normalized_scope=normalized_scope,
        )
        failures.extend(preset_failures)
        lifecycle, lifecycle_failures = _verify_invitation_lifecycle(
            record,
            events,
            expected_roles=roles,
            expected_scope=normalized_scope,
            expected_preset_scope=expected_preset_scope if expected_preset_scope is not None else {},
            expected_must_change=True,
        )
        # Avoid noisy preset_scope_mismatch when preset_scope_invalid already explained it.
        for code in lifecycle_failures:
            if code == "preset_scope_mismatch" and "preset_scope_invalid" in failures:
                continue
            failures.append(code)

    deduped = tuple(dict.fromkeys(failures))
    if deduped or lifecycle is None or normalized_scope is None or roles is None or snapshot is None:
        return BusinessInvitationCheckResult(False, None, deduped or ("invitation_provenance_unverified",))

    return BusinessInvitationCheckResult(
        True,
        {
            "mode": "operator-invitation",
            "account_id": str(account),
            "username": snapshot["username"],
            "tenant_id": normalized_scope["tenant_id"],
            "roles": list(roles),
            "store_ids": list(normalized_scope["store_ids"]),
            "store_scoped": bool(normalized_scope["store_ids"]),
            **lifecycle,
        },
        (),
    )


def business_invitation_provenance(
    record: Mapping[str, Any] | None,
    events: Sequence[Mapping[str, Any]] | None,
    *,
    principal: Mapping[str, Any] | None,
    expected_tenant_id: str,
    foreign_tenant_id: str | None = None,
    expected_account_id: str | None = None,
    expected_username: str | None = None,
    required_any_roles: Collection[str] | None = None,
    forbidden_roles: Collection[str] | None = None,
    required_store_ids: Collection[str] = (),
    forbidden_store_ids: Collection[str] = (),
    expected_store_ids: Collection[str] | None = None,
    require_explicit_store_scope: bool = False,
) -> dict[str, Any] | None:
    """Return verified business invitation provenance dict, or ``None`` when invalid."""
    result = verify_business_invitation_provenance(
        record,
        events,
        principal=principal,
        expected_tenant_id=expected_tenant_id,
        foreign_tenant_id=foreign_tenant_id,
        expected_account_id=expected_account_id,
        expected_username=expected_username,
        required_any_roles=required_any_roles,
        forbidden_roles=forbidden_roles,
        required_store_ids=required_store_ids,
        forbidden_store_ids=forbidden_store_ids,
        expected_store_ids=expected_store_ids,
        require_explicit_store_scope=require_explicit_store_scope,
    )
    return result.provenance if result.ok else None


