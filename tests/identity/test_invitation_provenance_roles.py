"""Unit tests for explicit-role and explicit-scope invitation_provenance checks.

Task: ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001-DEV-3
"""

from __future__ import annotations

import inspect
from copy import deepcopy
from typing import Any

import pytest

from shared.identity.invitation_provenance import (
    SCOPE_AXES,
    SIMULATED_AUDIT_ROLES,
    SIMULATED_BUSINESS_ROLES,
    invitation_provenance,
    verify_business_invitation_provenance,
)

TENANT_ID = "0b5e8f0e-9c55-4f0e-8a51-0d7f1c2a3b4c"
FOREIGN_TENANT_ID = "7d3a1b2c-4e5f-4a6b-9c7d-8e9f0a1b2c3d"
ISSUER_ID = "11111111-2222-4333-8444-555555555555"
ACCOUNT_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER_ACCOUNT_ID = "99999999-8888-4777-8666-555555555555"
INVITATION_ID = "22222222-3333-4444-8555-666666666666"
ISSUE_EVENT_ID = "33333333-4444-4555-8666-777777777777"
ACCEPT_EVENT_ID = "44444444-5555-4666-8777-888888888888"


def _build_scope(
    *,
    tenant_id: str = TENANT_ID,
    clearance: str = "CONFIDENTIAL",
    store_ids: list[str] | None = None,
    brand_ids: list[str] | None = None,
    region_ids: list[str] | None = None,
    assigned_area_ids: list[str] | None = None,
    heat_zone_ids: list[str] | None = None,
    modules: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "clearance": clearance,
        "brand_ids": list(brand_ids or []),
        "region_ids": list(region_ids or []),
        "store_ids": list(store_ids or []),
        "assigned_area_ids": list(assigned_area_ids or []),
        "heat_zone_ids": list(heat_zone_ids or []),
        "modules": list(modules or []),
    }


def _build_lifecycle(
    *,
    roles: list[str],
    store_ids: list[str] | None = None,
    clearance: str = "CONFIDENTIAL",
    tenant_id: str = TENANT_ID,
    issued_at: str = "2026-10-10T05:00:00+00:00",
    accepted_at: str = "2026-10-10T05:10:00+00:00",
    expires_at: str = "2026-10-10T06:00:00+00:00",
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], dict[str, Any]]:
    expected_roles = sorted(roles)
    expected_scope = _build_scope(
        tenant_id=tenant_id,
        clearance=clearance,
        store_ids=sorted(store_ids or []),
    )
    record: dict[str, Any] = {
        "subject_id": ACCOUNT_ID,
        "username": "biz.actor",
        "roles": list(expected_roles),
        "status": "active",
        "scope": deepcopy(expected_scope),
        "updated_by": ISSUER_ID,
    }
    events: list[dict[str, Any]] = [
        {
            "event_id": ISSUE_EVENT_ID,
            "event_type": "identity.account.invite",
            "actor": ISSUER_ID,
            "outcome": "success",
            "resource": f"identity.invitation:{INVITATION_ID}",
            "correlation_id": f"identity-invitation-{INVITATION_ID}",
            "timestamp": issued_at,
            "metadata": {
                "tenant_id": tenant_id,
                "invitation_id": INVITATION_ID,
                "preset_roles": list(expected_roles),
                "preset_scope": deepcopy(expected_scope),
                "expires_at": expires_at,
            },
        },
        {
            "event_id": ACCEPT_EVENT_ID,
            "event_type": "identity.account.accept",
            "actor": ACCOUNT_ID,
            "outcome": "success",
            "resource": f"identity.invitation:{INVITATION_ID}",
            "correlation_id": f"identity-invitation-{INVITATION_ID}",
            "timestamp": accepted_at,
            "metadata": {
                "tenant_id": tenant_id,
                "invitation_id": INVITATION_ID,
                "account_id": ACCOUNT_ID,
                "subject_id": ACCOUNT_ID,
                "roles": list(expected_roles),
                "scope": deepcopy(expected_scope),
                "status": "active",
                "must_change": False,
            },
        },
    ]
    return record, events, expected_roles, expected_scope


def test_invitation_provenance_requires_explicit_roles_and_scope() -> None:
    sig = inspect.signature(invitation_provenance)
    for param_name in ("expected_roles", "expected_scope"):
        param = sig.parameters[param_name]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty

    record, events, expected_roles, expected_scope = _build_lifecycle(roles=["platform_admin"])
    with pytest.raises(TypeError):
        invitation_provenance(record, events)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        invitation_provenance(record, events, expected_roles=expected_roles)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        invitation_provenance(record, events, expected_scope=expected_scope)  # type: ignore[call-arg]

    # Pure-admin lifecycle is rejected when caller expects a business role.
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=["operations_manager"],
            expected_scope=expected_scope,
        )
        is None
    )

    # Business-role lifecycle is rejected when caller expects pure platform_admin.
    biz_record, biz_events, _biz_roles, biz_scope = _build_lifecycle(
        roles=["franchisee"], store_ids=["ST-0412"]
    )
    assert (
        invitation_provenance(
            biz_record,
            biz_events,
            expected_roles=["platform_admin"],
            expected_scope=_build_scope(),
        )
        is None
    )
    assert (
        invitation_provenance(
            biz_record,
            biz_events,
            expected_roles=["platform_admin"],
            expected_scope=biz_scope,
        )
        is None
    )


@pytest.mark.parametrize(
    ("journey_case", "roles", "store_ids"),
    [
        pytest.param("operations-primary-tenant", ["operations_manager"], [], id="operations-primary-tenant"),
        pytest.param("operations-primary-store", ["operations_manager"], ["ST-0101"], id="operations-primary-store"),
        pytest.param("operations-denied-regional", ["regional_supervisor"], [], id="operations-denied-regional"),
        pytest.param("growth-pricing", ["pricing_manager"], [], id="growth-pricing"),
        pytest.param(
            "growth-marketing-stores",
            ["marketing_manager"],
            ["ST-0101", "ST-0102"],
            id="growth-marketing-stores",
        ),
        pytest.param(
            "growth-multi-role",
            ["marketing_manager", "pricing_manager"],
            ["ST-0101", "ST-0102"],
            id="growth-multi-role",
        ),
        pytest.param("expansion-executive-tenant", ["executive"], [], id="expansion-executive-tenant"),
        pytest.param("expansion-executive-store", ["executive"], ["ST-0201"], id="expansion-executive-store"),
        pytest.param("governance-ops-manager", ["operations_manager"], [], id="governance-ops-manager"),
        pytest.param("governance-executive", ["executive"], [], id="governance-executive"),
        pytest.param("governance-denied-expansion", ["expansion_user"], [], id="governance-denied-expansion"),
        pytest.param("franchise-primary", ["franchisee"], ["ST-0412"], id="franchise-primary"),
        pytest.param("intake-primary", ["site_reviewer"], [], id="intake-primary"),
        pytest.param("simulated-denied-viewer", ["operator_viewer"], [], id="simulated-denied-viewer"),
    ],
)
def test_invitation_provenance_accepts_six_journey_business_roles(
    journey_case: str,
    roles: list[str],
    store_ids: list[str],
) -> None:
    del journey_case
    record, events, expected_roles, expected_scope = _build_lifecycle(
        roles=roles,
        store_ids=store_ids,
    )
    provenance = invitation_provenance(
        record,
        events,
        expected_roles=expected_roles,
        expected_scope=expected_scope,
    )
    assert provenance == {
        "invitation_id": INVITATION_ID,
        "issue_event_id": ISSUE_EVENT_ID,
        "accept_event_id": ACCEPT_EVENT_ID,
        "issuer_account_id": ISSUER_ID,
    }


def test_invitation_provenance_accepts_exact_72h_boundary_and_tz_offsets() -> None:
    record, events, expected_roles, expected_scope = _build_lifecycle(
        roles=["franchisee"],
        store_ids=["ST-0412"],
        issued_at="2026-10-10T05:00:00+08:00",
        accepted_at="2026-10-10T05:00:00+08:00",
        expires_at="2026-10-13T05:00:00+08:00",
    )
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=expected_roles,
            expected_scope=expected_scope,
        )
        is not None
    )


def test_invitation_provenance_rejects_role_mismatch_and_invalid_expected_roles() -> None:
    # 1. Record holds a different role than expected_roles.
    record, events, _, expected_scope = _build_lifecycle(roles=["operations_manager"])
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=["franchisee"],
            expected_scope=expected_scope,
        )
        is None
    )

    # 2. Record has extra role beyond expected_roles.
    record2, events2, _, expected_scope2 = _build_lifecycle(roles=["operations_manager"])
    record2["roles"] = ["operations_manager", "platform_admin"]
    assert (
        invitation_provenance(
            record2,
            events2,
            expected_roles=["operations_manager"],
            expected_scope=expected_scope2,
        )
        is None
    )

    # 3. Accept metadata roles diverges from expected_roles.
    record3, events3, expected_roles3, expected_scope3 = _build_lifecycle(roles=["pricing_manager"])
    events3[1]["metadata"]["roles"] = ["marketing_manager", "pricing_manager"]
    assert (
        invitation_provenance(
            record3,
            events3,
            expected_roles=expected_roles3,
            expected_scope=expected_scope3,
        )
        is None
    )

    # 4. Issue metadata preset_roles diverges from expected_roles.
    record4, events4, expected_roles4, expected_scope4 = _build_lifecycle(roles=["site_reviewer"])
    events4[0]["metadata"]["preset_roles"] = ["executive"]
    assert (
        invitation_provenance(
            record4,
            events4,
            expected_roles=expected_roles4,
            expected_scope=expected_scope4,
        )
        is None
    )

    # 5. Unsorted, empty, duplicate, or non-string expected_roles rejected.
    record5, events5, _, expected_scope5 = _build_lifecycle(
        roles=["marketing_manager", "pricing_manager"]
    )
    for bad_roles in (
        ["pricing_manager", "marketing_manager"],
        [],
        ["marketing_manager", "marketing_manager"],
        [123],
    ):
        assert (
            invitation_provenance(
                record5,
                events5,
                expected_roles=bad_roles,  # type: ignore[arg-type]
                expected_scope=expected_scope5,
            )
            is None
        )


def test_invitation_provenance_rejects_scope_expansion_and_invalid_expected_scope() -> None:
    # 1. Record scope expanded beyond expected_scope (extra store_id).
    record, events, expected_roles, _ = _build_lifecycle(
        roles=["franchisee"], store_ids=["ST-0412", "ST-0999"]
    )
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=expected_roles,
            expected_scope=_build_scope(store_ids=["ST-0412"]),
        )
        is None
    )

    # 2. Record clearance elevated vs expected_scope.
    record2, events2, expected_roles2, _ = _build_lifecycle(
        roles=["executive"], clearance="RESTRICTED"
    )
    assert (
        invitation_provenance(
            record2,
            events2,
            expected_roles=expected_roles2,
            expected_scope=_build_scope(clearance="CONFIDENTIAL"),
        )
        is None
    )

    # 3. Accept metadata scope expanded (store_ids / brand_ids / tenant_id).
    for axis, value in (
        ("store_ids", ["ST-0412", "ST-0999"]),
        ("brand_ids", ["BR-01"]),
        ("modules", ["network"]),
        ("tenant_id", FOREIGN_TENANT_ID),
    ):
        rec, evs, exp_roles, exp_scope = _build_lifecycle(
            roles=["franchisee"], store_ids=["ST-0412"]
        )
        evs[1]["metadata"]["scope"][axis] = value
        assert (
            invitation_provenance(
                rec,
                evs,
                expected_roles=exp_roles,
                expected_scope=exp_scope,
            )
            is None
        )

    # 4. Incomplete, extra-key, unsorted, or invalid expected_scope rejected.
    rec4, evs4, exp_roles4, valid_scope4 = _build_lifecycle(
        roles=["franchisee"], store_ids=["ST-0101", "ST-0412"]
    )
    for axis in SCOPE_AXES:
        missing_axis = deepcopy(valid_scope4)
        del missing_axis[axis]
        assert (
            invitation_provenance(
                rec4,
                evs4,
                expected_roles=exp_roles4,
                expected_scope=missing_axis,
            )
            is None
        )

    extra_key_scope = {**valid_scope4, "unexpected": []}
    unsorted_store_scope = {**valid_scope4, "store_ids": ["ST-0412", "ST-0101"]}
    bad_tenant_scope = {**valid_scope4, "tenant_id": "not-a-uuid"}
    bad_clearance_scope = {**valid_scope4, "clearance": "TOP_SECRET"}
    for bad_scope in (extra_key_scope, unsorted_store_scope, bad_tenant_scope, bad_clearance_scope):
        assert (
            invitation_provenance(
                rec4,
                evs4,
                expected_roles=exp_roles4,
                expected_scope=bad_scope,
            )
            is None
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("store_ids", ["ST-0412", "ST-0999"]),
        ("brand_ids", ["BR-01"]),
        ("region_ids", ["RG-NORTH"]),
        ("assigned_area_ids", ["AR-01"]),
        ("heat_zone_ids", ["HZ-01"]),
        ("modules", ["priceops"]),
        ("clearance", "HIGHLY_RESTRICTED"),
        ("tenant_id", FOREIGN_TENANT_ID),
    ],
)
def test_invitation_provenance_rejects_preset_scope_mismatch(field: str, value: Any) -> None:
    record, events, expected_roles, expected_scope = _build_lifecycle(
        roles=["franchisee"], store_ids=["ST-0412"]
    )
    events[0]["metadata"]["preset_scope"][field] = value
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=expected_roles,
            expected_scope=expected_scope,
        )
        is None
    )


def test_invitation_provenance_rejects_bootstrap_account() -> None:
    for bootstrap_ref in (
        {"actor": ACCOUNT_ID, "metadata": {"account_id": ACCOUNT_ID}},
        {"actor": ISSUER_ID, "metadata": {"account_id": ACCOUNT_ID}},
        {"actor": ISSUER_ID, "metadata": {"subject_id": ACCOUNT_ID}},
    ):
        record, events, expected_roles, expected_scope = _build_lifecycle(roles=["operations_manager"])
        events.append({"event_type": "identity.account.bootstrap", **bootstrap_ref})
        assert (
            invitation_provenance(
                record,
                events,
                expected_roles=expected_roles,
                expected_scope=expected_scope,
            )
            is None
        )


@pytest.mark.parametrize(
    "kind",
    [
        "missing_invite",
        "missing_accept",
        "duplicate_invite",
        "duplicate_accept",
        "other_account_accept_same_invitation",
        "revoked",
    ],
)
def test_invitation_provenance_rejects_duplicate_missing_or_revoked_lifecycle(kind: str) -> None:
    record, events, expected_roles, expected_scope = _build_lifecycle(roles=["site_reviewer"])
    if kind == "missing_invite":
        events.pop(0)
    elif kind == "missing_accept":
        events.pop(1)
    elif kind == "duplicate_invite":
        dup_invite = deepcopy(events[0])
        dup_invite["event_id"] = "55555555-6666-4777-8888-999999999999"
        events.append(dup_invite)
    elif kind == "duplicate_accept":
        dup_accept = deepcopy(events[1])
        dup_accept["event_id"] = "66666666-7777-4888-8999-000000000000"
        events.append(dup_accept)
    elif kind == "other_account_accept_same_invitation":
        other_accept = deepcopy(events[1])
        other_accept["event_id"] = "77777777-8888-4999-8000-111111111111"
        other_accept["actor"] = OTHER_ACCOUNT_ID
        other_accept["metadata"]["account_id"] = OTHER_ACCOUNT_ID
        other_accept["metadata"]["subject_id"] = OTHER_ACCOUNT_ID
        events.append(other_accept)
    else:
        events.append(
            {
                "event_type": "identity.account.invitation_revoked",
                "metadata": {"invitation_id": INVITATION_ID},
            }
        )
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=expected_roles,
            expected_scope=expected_scope,
        )
        is None
    )


def test_invitation_provenance_rejects_self_invite_and_issuer_mismatch() -> None:
    # 1. Self-invite: issuer == account_id (even if updated_by matches).
    record, events, expected_roles, expected_scope = _build_lifecycle(roles=["executive"])
    events[0]["actor"] = ACCOUNT_ID
    record["updated_by"] = ACCOUNT_ID
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=expected_roles,
            expected_scope=expected_scope,
        )
        is None
    )

    # 2. updated_by != issue actor.
    record2, events2, expected_roles2, expected_scope2 = _build_lifecycle(roles=["executive"])
    record2["updated_by"] = OTHER_ACCOUNT_ID
    assert (
        invitation_provenance(
            record2,
            events2,
            expected_roles=expected_roles2,
            expected_scope=expected_scope2,
        )
        is None
    )

    # 3. Non-UUID or None issuer.
    for bad_actor in ("not-a-uuid", None):
        rec3, evs3, exp_roles3, exp_scope3 = _build_lifecycle(roles=["executive"])
        evs3[0]["actor"] = bad_actor
        rec3["updated_by"] = bad_actor
        assert (
            invitation_provenance(
                rec3,
                evs3,
                expected_roles=exp_roles3,
                expected_scope=exp_scope3,
            )
            is None
        )


@pytest.mark.parametrize(
    ("issued_at", "accepted_at", "expires_at"),
    [
        pytest.param(
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T05:10:00+00:00",
            "2026-10-13T05:00:01+00:00",
            id="lifetime-exceeds-72h",
        ),
        pytest.param(
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T05:00:00+00:00",
            id="zero-lifetime",
        ),
        pytest.param(
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T04:59:59+00:00",
            "2026-10-10T06:00:00+00:00",
            id="accepted-before-issued",
        ),
        pytest.param(
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T06:00:00+00:00",
            "2026-10-10T06:00:00+00:00",
            id="accepted-at-expiry",
        ),
        pytest.param(
            "2026-10-10T05:00:00",
            "2026-10-10T05:10:00+00:00",
            "2026-10-10T06:00:00+00:00",
            id="naive-issued",
        ),
        pytest.param(
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T05:10:00",
            "2026-10-10T06:00:00+00:00",
            id="naive-accepted",
        ),
        pytest.param(
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T05:10:00+00:00",
            "2026-10-10T06:00:00",
            id="naive-expires",
        ),
        pytest.param(
            "2026-10-10T05:00:00+00:00",
            "2026-10-10T05:10:00+00:00",
            "not-a-timestamp",
            id="malformed-expires",
        ),
    ],
)
def test_invitation_provenance_rejects_lifetime_and_timestamp_violations(
    issued_at: str,
    accepted_at: str,
    expires_at: str,
) -> None:
    record, events, expected_roles, expected_scope = _build_lifecycle(
        roles=["pricing_manager"],
        issued_at=issued_at,
        accepted_at=accepted_at,
        expires_at=expires_at,
    )
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=expected_roles,
            expected_scope=expected_scope,
        )
        is None
    )


def test_invitation_provenance_rejects_duplicate_event_ids_and_envelope_defects() -> None:
    # 1. Duplicate event_id between issue and accept events.
    record, events, expected_roles, expected_scope = _build_lifecycle(roles=["marketing_manager"])
    events[1]["event_id"] = ISSUE_EVENT_ID
    assert (
        invitation_provenance(
            record,
            events,
            expected_roles=expected_roles,
            expected_scope=expected_scope,
        )
        is None
    )

    # 2. Envelope / account-binding / status / must_change defects.
    defect_mutations = [
        (0, ("event_id",), None),
        (0, ("event_id",), "not-a-uuid"),
        (1, ("event_id",), "not-a-uuid"),
        (0, ("outcome",), "failure"),
        (1, ("outcome",), "failure"),
        (0, ("resource",), "identity.account:forged"),
        (1, ("resource",), "identity.account:forged"),
        (0, ("correlation_id",), "wrong-corr"),
        (1, ("correlation_id",), "wrong-corr"),
        (0, ("metadata", "tenant_id"), FOREIGN_TENANT_ID),
        (1, ("metadata", "tenant_id"), FOREIGN_TENANT_ID),
        (1, ("actor",), OTHER_ACCOUNT_ID),
        (1, ("metadata", "account_id"), OTHER_ACCOUNT_ID),
        (1, ("metadata", "subject_id"), OTHER_ACCOUNT_ID),
        (1, ("metadata", "status"), "suspended"),
        (1, ("metadata", "must_change"), True),
    ]
    for event_idx, path, value in defect_mutations:
        rec, evs, exp_roles, exp_scope = _build_lifecycle(roles=["operations_manager"])
        target: Any = evs[event_idx]
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        assert (
            invitation_provenance(
                rec,
                evs,
                expected_roles=exp_roles,
                expected_scope=exp_scope,
            )
            is None
        )

    # 3. Inactive account status on record.
    rec_inactive, evs_inactive, exp_roles_in, exp_scope_in = _build_lifecycle(roles=["operations_manager"])
    rec_inactive["status"] = "disabled"
    assert (
        invitation_provenance(
            rec_inactive,
            evs_inactive,
            expected_roles=exp_roles_in,
            expected_scope=exp_scope_in,
        )
        is None
    )


def _verify_operator_account(roles: list[str], **kwargs: Any) -> Any:
    record, events, _, scope = _build_lifecycle(roles=roles)
    events[0]["metadata"]["preset_scope"] = {
        "kind": "operator-account-v1", "username": record["username"], "display_name": "",
        "scope": deepcopy(scope), "must_change": True,
    }
    events[1]["metadata"]["must_change"] = True
    return verify_business_invitation_provenance(
        record, events,
        principal={"account_id": ACCOUNT_ID, "tenant_id": TENANT_ID, "roles": sorted(roles)},
        expected_tenant_id=TENANT_ID, foreign_tenant_id=FOREIGN_TENANT_ID, **kwargs,
    )


def test_audit_roles_are_not_business_roles_and_need_an_explicit_caller_grant() -> None:
    assert SIMULATED_AUDIT_ROLES == {"auditor", "compliance_officer"}
    assert not SIMULATED_AUDIT_ROLES & SIMULATED_BUSINESS_ROLES
    for role in sorted(SIMULATED_AUDIT_ROLES):
        roles = [role, "site_reviewer"]
        assert _verify_operator_account(roles).failures == ("disallowed_business_role",)
        # A required role is not a grant.
        assert _verify_operator_account(roles, required_any_roles=[role]).ok is False
        other = SIMULATED_AUDIT_ROLES - {role}
        assert _verify_operator_account(roles, allowed_audit_roles=other).ok is False
        assert _verify_operator_account(roles, allowed_audit_roles=[role]).ok is True


@pytest.mark.parametrize("role", ["platform_admin", "finance_legal", "operations_manager"])
def test_allowed_audit_roles_cannot_admit_anything_but_audit_roles(role: str) -> None:
    result = _verify_operator_account(
        ["auditor", role], allowed_audit_roles=["auditor", role])
    assert result.ok is False and result.provenance is None
    assert {"allowed_audit_roles_invalid", "disallowed_business_role"} <= set(result.failures)


def test_platform_admin_is_refused_beside_an_admitted_audit_role() -> None:
    result = _verify_operator_account(
        ["auditor", "platform_admin"], allowed_audit_roles=SIMULATED_AUDIT_ROLES)
    assert result.ok is False
    assert "platform_admin_forbidden" in result.failures
