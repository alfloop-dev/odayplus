"""Invitation application-layer PostgreSQL regressions; not live evidence.

Reuse the existing real identity/auth/session stack rather than introduce a
parallel auth harness. This file tests the internal transaction service; actual
issuer/revoker router coverage lives in test_dev_smoke_provisioning.py. The
acceptance factory/Web adapter are not yet activated; foreground binding is pending.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from modules.opsboard.auth import Credentials
from shared.auth import Role
from shared.identity.credential_service import CredentialService
from shared.identity.invitation_service import InvitationRefused, InvitationService
from tests.identity.test_identity_user_role_management import (
    OTHER_TENANT,
    SECRET,
    TENANT,
    _bootstrap_admin,
    _q,
    _rotate_password,
    _sign_in,
)
from tests.identity.test_identity_user_role_management import (
    stack as identity_stack,  # noqa: F401 — pytest fixture registration
)

PASSWORD = "Independent-Smoke-Credential-7319"
EMAIL = "dedicated.smoke@example.invalid"


BUDGET_MIGRATION = Path("infra/db/migrations/000028_identity_invitation_acceptance_budget.sql")


@pytest.fixture
def stack(request: pytest.FixtureRequest) -> Any:
    base = request.getfixturevalue("identity_stack")
    with base.db.connect(autocommit=True) as conn:
        conn.execute(BUDGET_MIGRATION.read_text(encoding="utf-8"))
    return base


@pytest.fixture
def invitations(stack: Any) -> Any:
    admin = _bootstrap_admin(stack)
    _rotate_password(stack, admin)
    # Preserve the historical business-enabled account case as an offline input.
    for role in (Role.AUDITOR, Role.OPERATIONS_MANAGER):
        stack.engine.execute(
            "INSERT INTO identity.account_roles (account_id, role, granted_by) VALUES (?, ?, 'test')",
            (admin, role.value),
        )
    headers = _sign_in(stack, admin)
    outcome = stack.boundary.authenticate(Credentials.from_headers(headers))
    assert outcome.authenticated
    stack.admin, stack.principal = admin, outcome.principal
    stack.invites = InvitationService(engine=stack.engine, audit_log=stack.audit)
    return stack


def _snapshot(s: Any) -> dict[str, Any]:
    # Exact original inventory including hashes, scopes and all sessions, not
    # just roles/status. Readback is from an independent database connection.
    return {
        table: _q(s, f"SELECT row_to_json(t)::text FROM identity.{table} t "
                     "WHERE account_id = %s ORDER BY row_to_json(t)::text", (s.admin,))
        for table in ("accounts", "password_credentials", "account_roles", "account_scopes", "sessions")
    }


def _issue(s: Any) -> Any:
    return s.invites.issue(s.principal, email=EMAIL)


def _accept(s: Any, issued: Any, **overrides: Any) -> Any:
    return s.invites.accept(**{
        "invitation_id": issued.invitation_id, "token": issued.token,
        "username": "release.smoke", "password": PASSWORD, **overrides,
    })


def test_issue_then_accept_preserves_original_and_audits_new_pure_admin(invitations: Any) -> None:
    s = invitations
    before = _snapshot(s)
    issued = _issue(s)
    assert _snapshot(s) == before
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]
    (stored_hash,), = _q(s, "SELECT token_hash FROM identity.invitations")
    assert issued.token != stored_hash and len(stored_hash) == 64
    assert issued.token not in repr(issued)
    assert issued.token not in json.dumps(issued.to_receipt())

    accepted = _accept(s, issued)
    assert _snapshot(s) == before
    assert accepted.account_id != s.admin
    assert accepted.tenant_id == TENANT
    assert _q(s, "SELECT role FROM identity.account_roles WHERE account_id = %s", (accepted.account_id,)) == [
        ("platform_admin",)
    ]
    (phc, must_change), = _q(s, "SELECT phc_hash, must_change FROM identity.password_credentials "
                                "WHERE account_id = %s", (accepted.account_id,))
    assert CredentialService().verify_password(phc, PASSWORD)
    assert must_change is False
    assert _q(s, "SELECT count(*) FROM identity.sessions WHERE account_id = %s", (accepted.account_id,)) == [(0,)]
    principal = s.boundary.authenticate(Credentials.from_headers(_sign_in(s, accepted.account_id))).principal
    assert principal.roles == frozenset({Role.PLATFORM_ADMIN})
    assert principal.tenant_id == TENANT
    assert not principal.scope.brand_ids
    events = [e for e in s.audit.list_events(tenant_id=TENANT) if e.event_type in {
        "identity.account.invite", "identity.account.accept"
    }]
    assert [e.actor for e in events] == [s.admin, accepted.account_id]
    assert [e.event_id for e in events] == [issued.audit_event_id, accepted.audit_event_id]
    text = json.dumps([e.metadata for e in events]) + json.dumps(accepted.to_receipt())
    for secret in (issued.token, stored_hash, PASSWORD, phc, SECRET):
        assert secret not in text
    assert s.audit.verify_chain().ok


@pytest.mark.parametrize("change", ["anonymous", "wrong_role", "wrong_tenant", "no_sid", "foreign_sid"])
def test_no_caller_claim_can_replace_authoritative_admin_session(invitations: Any, change: str) -> None:
    s = invitations
    p = s.principal
    if change == "anonymous":
        p = replace(p, authenticated=False)
    elif change == "wrong_role":
        p = replace(p, roles=frozenset({Role.OPERATIONS_MANAGER}))
    elif change == "wrong_tenant":
        p = replace(p, scope=replace(p.scope, tenant_id=OTHER_TENANT))
    elif change == "no_sid":
        p = replace(p, attributes={})
    else:
        p = replace(p, attributes={"sid": str(uuid4())})
    with pytest.raises(InvitationRefused):
        s.invites.issue(p, email=EMAIL)
    assert _q(s, "SELECT count(*) FROM identity.invitations") == [(0,)]


@pytest.mark.parametrize("drift", ["disabled", "lost_admin", "must_change", "revoked", "expired"])
def test_stale_validated_principal_cannot_issue_after_db_drift(invitations: Any, drift: str) -> None:
    s = invitations
    if drift == "disabled":
        s.engine.execute("UPDATE identity.accounts SET status = 'disabled' WHERE account_id = ?", (s.admin,))
    elif drift == "lost_admin":
        s.engine.execute("DELETE FROM identity.account_roles WHERE account_id = ? AND role = 'platform_admin'", (s.admin,))
    elif drift == "must_change":
        s.engine.execute("UPDATE identity.password_credentials SET must_change = true WHERE account_id = ?", (s.admin,))
    elif drift == "revoked":
        s.engine.execute("UPDATE identity.sessions SET revoked_at = now() WHERE account_id = ?", (s.admin,))
    else:
        s.engine.execute("UPDATE identity.sessions SET idle_expires_at = now() WHERE account_id = ?", (s.admin,))
    with pytest.raises(InvitationRefused, match="INVITATION_ADMIN_SESSION_INVALID"):
        _issue(s)


@pytest.mark.parametrize("lifetime", [0, -1, 259201, True, 1.5])
def test_lifetime_is_positive_integer_and_at_most_72_hours(invitations: Any, lifetime: Any) -> None:
    with pytest.raises(InvitationRefused, match="INVITATION_LIFETIME_INVALID"):
        invitations.invites.issue(invitations.principal, email=EMAIL, lifetime_seconds=lifetime)


def test_email_and_casefolded_username_collisions_never_overwrite(invitations: Any) -> None:
    s = invitations
    before = _snapshot(s)
    with pytest.raises(InvitationRefused, match="INVITATION_ACCOUNT_EXISTS"):
        s.invites.issue(s.principal, email="ROOT.ADMIN@example.invalid")
    issued = _issue(s)
    with pytest.raises(InvitationRefused, match="INVITATION_PENDING_EXISTS"):
        _issue(s)
    with pytest.raises(InvitationRefused, match="INVITATION_ACCOUNT_EXISTS"):
        _accept(s, issued, username="ROOT.ADMIN")
    assert _snapshot(s) == before
    # A collision neither consumes the token nor changes the colliding account.
    assert _q(s, "SELECT accepted_at FROM identity.invitations") == [(None,)]
    assert _accept(s, issued).account_id != s.admin


@pytest.mark.parametrize("state", ["wrong_token", "expired", "revoked", "accepted"])
def test_invalid_or_consumed_capability_cannot_create_or_reset(invitations: Any, monkeypatch: Any, state: str) -> None:
    s = invitations
    issued = _issue(s)
    token = issued.token
    if state == "wrong_token":
        token = "a" * 43 if token != "a" * 43 else "b" * 43
    elif state == "expired":
        s.engine.execute("UPDATE identity.invitations SET expires_at = now() WHERE invitation_id = ?", (issued.invitation_id,))
    elif state == "revoked":
        s.invites.revoke(s.principal, invitation_id=issued.invitation_id)
    else:
        _accept(s, issued)
    before = _q(s, "SELECT row_to_json(t)::text FROM identity.password_credentials t ORDER BY account_id")

    def forbidden_hasher() -> Any:
        pytest.fail("invalid capability reached expensive credential construction")

    monkeypatch.setattr("shared.identity.invitation_service.CredentialService", forbidden_hasher)
    with pytest.raises(InvitationRefused, match="INVITATION_UNAVAILABLE"):
        _accept(s, issued, token=token)
    assert _q(s, "SELECT row_to_json(t)::text FROM identity.password_credentials t ORDER BY account_id") == before
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(2 if state == "accepted" else 1,)]


def test_tampered_business_role_preset_is_not_silently_downgraded(invitations: Any) -> None:
    s = invitations
    issued = _issue(s)
    s.engine.execute("UPDATE identity.invitations SET preset_roles = CAST(? AS jsonb) WHERE invitation_id = ?",
                     ('["platform_admin", "operations_manager"]', issued.invitation_id))
    with pytest.raises(InvitationRefused, match="INVITATION_PRESET_INVALID"):
        _accept(s, issued)
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]


@pytest.mark.parametrize("operation", ["issue", "accept", "revoke"])
def test_audit_failure_rolls_back_every_mutation_and_can_recover(invitations: Any, monkeypatch: Any, operation: str) -> None:
    s = invitations
    issued = None if operation == "issue" else _issue(s)
    before = _snapshot(s)
    original = s.audit.record

    def fail(_event: Any) -> Any:
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(s.audit, "record", fail)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            if operation == "issue":
                _issue(s)
            elif operation == "accept":
                _accept(s, issued)
            else:
                s.invites.revoke(s.principal, invitation_id=issued.invitation_id)
    assert s.audit.record == original
    assert _snapshot(s) == before
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]
    assert _q(s, "SELECT accepted_at, revoked_at FROM identity.invitations") == ([] if issued is None else [(None, None)])
    if issued is None:
        assert _issue(s).audit_event_id
    elif operation == "accept":
        assert _accept(s, issued).audit_event_id
    else:
        assert s.invites.revoke(s.principal, invitation_id=issued.invitation_id)["audit_event_id"]


def test_foreign_tenant_revoke_is_indistinguishable_from_missing(invitations: Any) -> None:
    s = invitations
    issued = _issue(s)
    # Move only the offline invitation row to a foreign tenant. No foreign
    # account enumeration or credential issuance is used by the application.
    s.engine.execute("UPDATE identity.invitations SET tenant_id = ? WHERE invitation_id = ?",
                     (OTHER_TENANT, issued.invitation_id))
    with pytest.raises(InvitationRefused, match="INVITATION_NOT_FOUND"):
        s.invites.revoke(s.principal, invitation_id=issued.invitation_id)
    assert _q(s, "SELECT revoked_at FROM identity.invitations") == [(None,)]


def test_acceptance_budget_survives_refusal_resets_by_db_time_and_preserves_login_counters(invitations: Any) -> None:
    s = invitations
    issued = _issue(s)
    s.engine.execute("INSERT INTO identity.login_attempts (attempt_key, failure_count) VALUES (?, 3)",
                     ("account:" + s.admin,))
    before = _snapshot(s)
    for _ in range(5):
        with pytest.raises(InvitationRefused, match="INVITATION_UNAVAILABLE"):
            _accept(s, issued, token="!")
    with pytest.raises(InvitationRefused, match="INVITATION_RATE_LIMITED"):
        _accept(s, issued)
    assert _snapshot(s) == before
    assert _q(s, "SELECT failure_count FROM identity.login_attempts WHERE attempt_key = %s",
              ("account:" + s.admin,)) == [(3,)]
    assert _q(s, "SELECT failure_count FROM identity.invitation_acceptance_budget "
                 "WHERE attempt_key = 'invitation-accept:global'") == [(6,)]
    # Reapplying the expand migration never clears the durable budget.
    with s.db.connect(autocommit=True) as conn:
        conn.execute(BUDGET_MIGRATION.read_text(encoding="utf-8"))
    with pytest.raises(InvitationRefused, match="INVITATION_RATE_LIMITED"):
        _accept(s, issued)
    assert _q(s, "SELECT attempt_key, failure_count FROM identity.login_attempts") == [
        ("account:" + s.admin, 3)
    ]
    s.engine.execute("UPDATE identity.invitation_acceptance_budget "
                     "SET window_started_at = now() - interval '16 minutes' "
                     "WHERE attempt_key LIKE ?", ("invitation-accept:%",))
    assert _accept(s, issued).account_id != s.admin


def test_random_invitation_ids_cannot_grow_budget_rows_or_construct_hasher(invitations: Any, monkeypatch: Any) -> None:
    s = invitations
    monkeypatch.setattr("shared.identity.invitation_service.CredentialService",
                        lambda: pytest.fail("random ids reached Argon2"))
    for _ in range(50):
        with pytest.raises(InvitationRefused, match="INVITATION_UNAVAILABLE"):
            s.invites.accept(invitation_id=str(uuid4()), token="a" * 43,
                             username="release.smoke", password=PASSWORD)
    with pytest.raises(InvitationRefused, match="INVITATION_RATE_LIMITED"):
        s.invites.accept(invitation_id="invalid-private-input", token="a" * 43,
                         username="release.smoke", password=PASSWORD)
    assert _q(s, "SELECT attempt_key, failure_count FROM identity.invitation_acceptance_budget") == [
        ("invitation-accept:global", 50)
    ]
    assert _q(s, "SELECT count(*) FROM identity.login_attempts") == [(0,)]
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]


# General operator invitations extend this same production lifecycle. They do
# not change the bounded pure-admin release preset above.
GENERAL_USERNAME = "ops.director"
GENERAL_SCOPE = {"tenant_id": TENANT, "brand_ids": ["brand-a"], "region_ids": ["north"],
                 "store_ids": [], "assigned_area_ids": ["area-a"], "heat_zone_ids": ["zone-a"],
                 "modules": ["netplan"], "clearance": "RESTRICTED"}


def _general_issue(s: Any, **overrides: Any) -> Any:
    return s.invites.issue_account(s.principal, **{
        "username": GENERAL_USERNAME, "email": EMAIL, "display_name": "營運主管",
        "roles": ["operations_manager", "auditor"], "scope": GENERAL_SCOPE,
        "reason": "regional onboarding", **overrides,
    })


def _general_accept(s: Any, issued: Any, **overrides: Any) -> Any:
    return _accept(s, issued, **{"username": GENERAL_USERNAME, **overrides})


def test_general_invite_uses_single_authority_and_only_acceptance_creates_credentials(invitations: Any) -> None:
    s = invitations
    before = _snapshot(s)
    issued = _general_issue(s)
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]
    assert _q(s, "SELECT count(*) FROM identity.password_credentials") == [(1,)]
    (stored_hash,), = _q(s, "SELECT token_hash FROM identity.invitations")
    assert len(issued.token) == 43 and stored_hash != issued.token
    assert issued.token not in repr(issued) and issued.token not in json.dumps(issued.to_receipt())
    with pytest.raises(InvitationRefused, match="INVITATION_ACCOUNT_INPUT_INVALID"):
        _general_accept(s, issued, username="different.name")
    accepted = _general_accept(s, issued, display_name="recipient cannot replace issuer name")
    assert _snapshot(s) == before
    (phc, must_change), = _q(s, "SELECT phc_hash, must_change FROM identity.password_credentials "
                                "WHERE account_id = %s", (accepted.account_id,))
    assert CredentialService().verify_password(phc, PASSWORD) and must_change is True
    assert _q(s, "SELECT username, display_name FROM identity.accounts WHERE account_id = %s",
              (accepted.account_id,)) == [(GENERAL_USERNAME, "營運主管")]
    assert _q(s, "SELECT role FROM identity.account_roles WHERE account_id = %s ORDER BY role",
              (accepted.account_id,)) == [("auditor",), ("operations_manager",)]
    assert s.service.get_user(accepted.account_id, tenant_id=TENANT)["scope"] == GENERAL_SCOPE
    assert _q(s, "SELECT count(*) FROM identity.sessions WHERE account_id = %s", (accepted.account_id,)) == [(0,)]
    events = [e for e in s.audit.list_events(tenant_id=TENANT) if e.event_type in {
        "identity.account.invite", "identity.account.accept"
    }]
    assert events[0].metadata["reason"] == "regional onboarding"
    assert events[1].metadata["roles"] == ["auditor", "operations_manager"]
    assert events[1].metadata["scope"] == GENERAL_SCOPE and events[1].metadata["must_change"] is True
    for secret in (issued.token, stored_hash, phc, PASSWORD):
        assert secret not in json.dumps([e.metadata for e in events])
    assert s.audit.verify_chain().ok
    with pytest.raises(InvitationRefused, match="INVITATION_UNAVAILABLE"):
        _general_accept(s, issued)


@pytest.mark.parametrize("state", ["expired", "revoked", "wrong_token"])
def test_general_pending_expiry_revoke_invalid_capability_never_leaves_usable_credentials(invitations: Any, state: str) -> None:
    s = invitations
    issued = _general_issue(s)
    if state == "expired":
        s.engine.execute("UPDATE identity.invitations SET expires_at = now() WHERE invitation_id = ?", (issued.invitation_id,))
    elif state == "revoked":
        s.invites.revoke(s.principal, invitation_id=issued.invitation_id)
    with pytest.raises(InvitationRefused, match="INVITATION_UNAVAILABLE"):
        _general_accept(s, issued, **({"token": "!"} if state == "wrong_token" else {}))
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]
    assert _q(s, "SELECT count(*) FROM identity.password_credentials") == [(1,)]
    assert _q(s, "SELECT accepted_at FROM identity.invitations") == [(None,)]


@pytest.mark.parametrize("overrides,code", [
    ({"roles": ["foreign-role"]}, "INVITATION_ROLES_INVALID"),
    ({"roles": []}, "INVITATION_ROLES_INVALID"),
    ({"scope": {"tenant_id": OTHER_TENANT}}, "INVITATION_SCOPE_INVALID"),
    ({"scope": {"tenant_id": [TENANT]}}, "INVITATION_SCOPE_INVALID"),
    ({"scope": {"brand_ids": "all"}}, "INVITATION_SCOPE_INVALID"),
    ({"scope": {"unknown_grant": ["x"]}}, "INVITATION_SCOPE_INVALID"),
    ({"scope": {"clearance": "ALL"}}, "INVITATION_SCOPE_INVALID"),
])
def test_general_preset_validation_is_not_silent_grant_downgrade(invitations: Any, overrides: Any, code: str) -> None:
    with pytest.raises(InvitationRefused, match=code):
        _general_issue(invitations, **overrides)
    assert _q(invitations, "SELECT count(*) FROM identity.invitations") == [(0,)]


@pytest.mark.parametrize("operation", ["issue", "accept", "revoke"])
def test_general_audit_failure_rolls_back_identity_and_consumption(invitations: Any, monkeypatch: Any, operation: str) -> None:
    s = invitations
    issued = None if operation == "issue" else _general_issue(s)
    before = _snapshot(s)
    def fail(_event: Any) -> Any:
        raise RuntimeError("audit unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(s.audit, "record", fail)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            if operation == "issue":
                _general_issue(s)
            elif operation == "accept":
                _general_accept(s, issued)
            else:
                s.invites.revoke(s.principal, invitation_id=issued.invitation_id)
    assert _snapshot(s) == before
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]
    assert _q(s, "SELECT accepted_at, revoked_at FROM identity.invitations") == ([] if issued is None else [(None, None)])
    if operation == "accept":
        assert _general_accept(s, issued).account_id != s.admin


def test_general_pending_casefolded_username_email_reservation_and_pure_release_isolation(invitations: Any) -> None:
    s = invitations
    issued = _general_issue(s)
    for overrides in ({"username": GENERAL_USERNAME.upper(), "email": "other@example.invalid"},
                      {"email": EMAIL.upper(), "username": "other.login"}):
        with pytest.raises(InvitationRefused, match="INVITATION_PENDING_EXISTS"):
            _general_issue(s, **overrides)
    pure = s.invites.issue(s.principal, email="pure@example.invalid")
    with pytest.raises(InvitationRefused, match="INVITATION_PENDING_EXISTS"):
        _accept(s, pure, username=GENERAL_USERNAME)
    pure_account = _accept(s, pure).account_id
    assert s.service.get_user(pure_account, tenant_id=TENANT)["roles"] == ["platform_admin"]
    assert s.identity.password_must_change(pure_account) is False
    _general_accept(s, issued)
    with pytest.raises(InvitationRefused, match="INVITATION_ACCOUNT_EXISTS"):
        _general_issue(s, username=GENERAL_USERNAME.upper(), email="new@example.invalid")


def test_general_expiry_is_rechecked_after_argon2_before_any_identity_insert(invitations: Any, monkeypatch: Any) -> None:
    s = invitations
    issued = _general_issue(s)
    original = CredentialService.hash_password
    def expire_while_hashing(self: Any, password: str) -> str:
        phc = original(self, password)
        s.engine.execute("UPDATE identity.invitations SET expires_at = now() WHERE invitation_id = ?", (issued.invitation_id,))
        return phc
    monkeypatch.setattr(CredentialService, "hash_password", expire_while_hashing)
    with pytest.raises(InvitationRefused, match="INVITATION_UNAVAILABLE"):
        _general_accept(s, issued)
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(1,)]
    assert _q(s, "SELECT accepted_at FROM identity.invitations") == [(None,)]


def test_general_actual_acceptance_web_login_password_rotation_and_api_boundary(invitations: Any) -> None:
    """Production Web routes + real Pg stores, not manual JWT/password rotation.

    Reuse the existing Node password-route tests and disposable Pg identity
    fixture. All capability custody is memory-only and all data is offline.
    npm/workspace dependencies are the repository's declared CI toolchain.
    """
    from fastapi.testclient import TestClient

    from apps.api.app.routes.identity_invitations import create_invitation_acceptance_router
    from apps.api.oday_api.security.dependencies import PASSWORD_CHANGE_REQUIRED
    from modules.opsboard.auth import AuthBoundaryConfig, AuthenticationBoundary, SigningKey
    from tests.identity.test_identity_user_role_management import (
        AUDIENCE,
        LOCAL_ISSUER,
        LOCAL_KEY,
        _app,
    )

    s = invitations
    with s.db.connect(autocommit=True) as conn:
        conn.execute(Path("infra/db/migrations/000012_identity_session_server_secrets.sql").read_text(encoding="utf-8"))
    # Resolve the actual Web key id, retaining the existing API auth boundary.
    s.boundary = AuthenticationBoundary(AuthBoundaryConfig(
        local_issuer=LOCAL_ISSUER,
        local_signing_keys={"local-default": SigningKey(kid="local-default", algorithm="HS256", secret=LOCAL_KEY.secret)},
        local_audiences=frozenset({AUDIENCE}), principal_mappings={},
        identity_store=s.identity, session_service=s.sessions,
    ), audit_log=s.audit)
    s.client = TestClient(_app(s, s.service))
    s.client.app.include_router(create_invitation_acceptance_router(s.invites), prefix="/api/v1")

    def web(phase: str) -> None:
        proc = subprocess.run([
            "npm", "test", "--workspace=@oday-plus/web", "--",
            "src/lib/auth/__tests__/password.test.ts", "-t", "PostgreSQL invitation recipient production path",
        ], env={**os.environ, "ODP_INVITATION_TEST_DB_URL": s.db.url(), "ODP_INVITATION_TEST_PHASE": phase,
                "ODP_IDENTITY_TOKEN_SIGNING_KEY": LOCAL_KEY.secret.decode(),
                "ODP_AUTH_LOCAL_AUDIENCES": AUDIENCE, "ODP_AUTH_LOCAL_ISSUER": LOCAL_ISSUER},
            capture_output=True, text=True, timeout=90, check=False)
        assert proc.returncode == 0, f"Web fixture terminal exit {proc.returncode}: {proc.stdout}\n{proc.stderr}"

    def consume(issued: Any) -> Any:
        return s.client.post("/api/v1/auth/invitations/accept", json={
            "invitation_id": issued.invitation_id, "token": issued.token,
            "username": GENERAL_USERNAME, "password": PASSWORD,
        })

    expired = _general_issue(s)
    s.engine.execute("UPDATE identity.invitations SET expires_at = now() WHERE invitation_id = ?", (expired.invitation_id,))
    assert consume(expired).status_code == 409
    web("pending")  # expired capability has no username/password login or reset path
    revoked = _general_issue(s)
    s.invites.revoke(s.principal, invitation_id=revoked.invitation_id)
    assert consume(revoked).status_code == 409
    web("pending")
    issued = _general_issue(s, roles=["operations_manager"], scope={"tenant_id": TENANT})
    accepted = consume(issued)
    assert accepted.status_code == 201, accepted.text
    account_id = accepted.json()["account_id"]
    assert accepted.headers["cache-control"] == "no-store"
    web("login")  # real /login verifies acceptance password and persists Web bearer/session
    (initial_bearer,), = _q(s, "SELECT access_token FROM identity.sessions WHERE account_id = %s "
                               "AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1", (account_id,))
    headers = {"authorization": f"Bearer {initial_bearer}"}
    blocked = s.client.get("/api/v1/operator/bootstrap", headers=headers)
    assert blocked.status_code == 403 and blocked.json()["detail"] == PASSWORD_CHANGE_REQUIRED
    web("rotate")  # real /auth/password verifies current password, rotates hash/session
    assert s.identity.password_must_change(account_id) is False
    assert s.client.get("/api/v1/operator/bootstrap", headers=headers).status_code == 401
    (bearer,), = _q(s, "SELECT access_token FROM identity.sessions WHERE account_id = %s "
                       "AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1", (account_id,))
    rotated_headers = {"authorization": f"Bearer {bearer}"}
    assert s.client.get("/api/v1/operator/bootstrap", headers=rotated_headers).status_code == 200
    assert s.client.get("/api/v1/operator/users", headers=rotated_headers).status_code == 403
    assert consume(issued).status_code == 409
    assert _q(s, "SELECT count(*) FROM identity.accounts") == [(2,)]
    assert s.audit.verify_chain().ok


def test_simulated_seven_business_roles_pg_invitation_provenance_roundtrip(invitations: Any) -> None:
    """Real PG InvitationService -> IdentityUserRoleManagementService -> AuthBoundary -> provenance."""
    from shared.identity.invitation_provenance import (
        SCOPE_AXES,
        invitation_provenance,
        verify_business_invitation_provenance,
    )

    s = invitations
    pure_admin_roles = ["platform_admin"]
    pure_admin_scope = {
        "tenant_id": TENANT,
        "clearance": "CONFIDENTIAL",
        **{axis: [] for axis in SCOPE_AXES},
    }
    simulated_store = "SIM-ST-0412"
    foreign_store = "SIM-ST-0999"
    simulated_roles: list[tuple[str, list[str], list[str]]] = [
        ("sim-ops-mgr", ["operations_manager"], []),
        ("sim-pricing-mgr", ["marketing_manager", "pricing_manager"], []),
        ("sim-expansion-user", ["expansion_user"], []),
        ("sim-site-reviewer", ["site_reviewer"], []),
        ("sim-exec-approver", ["executive"], []),
        ("sim-franchisee-s1", ["franchisee"], [simulated_store]),
        ("sim-viewer-denied", ["operator_viewer"], []),
    ]

    # Pure-admin account created by issue() must pass invitation_provenance and fail business provenance.
    pure_issued = s.invites.issue(s.principal, email="sim.pure.admin@example.invalid")
    pure_accepted = _accept(s, pure_issued, username="sim.pure.admin")
    pure_record = s.service.get_user(pure_accepted.account_id, tenant_id=TENANT)
    pure_trail = s.service.get_audit_trail(tenant_id=TENANT)
    assert invitation_provenance(
        pure_record,
        pure_trail,
        expected_roles=pure_admin_roles,
        expected_scope=pure_admin_scope,
    ) is not None
    pure_biz = verify_business_invitation_provenance(
        pure_record,
        pure_trail,
        principal={
            "account_id": pure_accepted.account_id,
            "tenant_id": TENANT,
            "roles": ["platform_admin"],
        },
        expected_tenant_id=TENANT,
        foreign_tenant_id=OTHER_TENANT,
    )
    assert pure_biz.ok is False
    assert "platform_admin_forbidden" in pure_biz.failures

    for username, roles, stores in simulated_roles:
        issued = s.invites.issue_account(
            s.principal,
            username=username,
            email=f"{username}@simulated.invalid",
            display_name=f"SIMULATED {username}",
            roles=roles,
            scope={"tenant_id": TENANT, "store_ids": stores},
            reason="SIMULATED PG invitation provenance check",
        )
        accepted = s.invites.accept(
            invitation_id=issued.invitation_id,
            token=issued.token,
            username=username,
            password=PASSWORD,
        )
        record = s.service.get_user(accepted.account_id, tenant_id=TENANT)
        events = s.service.get_audit_trail(tenant_id=TENANT)
        principal_obj = s.boundary.authenticate(
            Credentials.from_headers(_sign_in(s, accepted.account_id))
        ).principal
        principal_payload = {
            "account_id": principal_obj.subject_id,
            "tenant_id": principal_obj.tenant_id,
            "roles": sorted(r.value for r in principal_obj.roles),
        }

        assert invitation_provenance(
            record,
            events,
            expected_roles=pure_admin_roles,
            expected_scope=pure_admin_scope,
        ) is None
        res = verify_business_invitation_provenance(
            record,
            events,
            principal=principal_payload,
            expected_tenant_id=TENANT,
            foreign_tenant_id=OTHER_TENANT,
            expected_account_id=accepted.account_id,
            expected_username=username,
            required_any_roles=roles,
            required_store_ids=stores,
            forbidden_store_ids=(foreign_store,),
            require_explicit_store_scope=("franchisee" in roles),
        )
        assert res.ok is True, (username, res.failures)
        assert res.provenance is not None
        assert res.provenance["invitation_id"] == issued.invitation_id
        assert res.provenance["issue_event_id"] == issued.audit_event_id
        assert res.provenance["accept_event_id"] == accepted.audit_event_id
        assert res.provenance["issuer_account_id"] == s.admin
        assert res.provenance["store_ids"] == stores

        # Cross-tenant check must fail closed.
        cross_tenant = verify_business_invitation_provenance(
            record,
            events,
            principal=principal_payload,
            expected_tenant_id=OTHER_TENANT,
            foreign_tenant_id=TENANT,
            expected_account_id=accepted.account_id,
            expected_username=username,
        )
        assert cross_tenant.ok is False
        assert "cross_tenant_record" in cross_tenant.failures

    # Franchisee without store scope must fail closed.
    bad_fran_issued = s.invites.issue_account(
        s.principal,
        username="sim-franchisee-unscoped",
        email="sim-franchisee-unscoped@simulated.invalid",
        roles=["franchisee"],
        scope={"tenant_id": TENANT, "store_ids": []},
        reason="SIMULATED unscoped franchisee negative check",
    )
    bad_fran_accepted = s.invites.accept(
        invitation_id=bad_fran_issued.invitation_id,
        token=bad_fran_issued.token,
        username="sim-franchisee-unscoped",
        password=PASSWORD,
    )
    bad_fran_res = verify_business_invitation_provenance(
        s.service.get_user(bad_fran_accepted.account_id, tenant_id=TENANT),
        s.service.get_audit_trail(tenant_id=TENANT),
        principal={
            "account_id": bad_fran_accepted.account_id,
            "tenant_id": TENANT,
            "roles": ["franchisee"],
        },
        expected_tenant_id=TENANT,
        foreign_tenant_id=OTHER_TENANT,
        required_any_roles=("franchisee",),
        required_store_ids=(simulated_store,),
        require_explicit_store_scope=True,
    )
    assert bad_fran_res.ok is False
    assert "store_scope_missing" in bad_fran_res.failures


@pytest.mark.parametrize("tenant", [TENANT, OTHER_TENANT], ids=["exporter", "foreign_exporter"])
def test_audit_exporter_pg_invitation_is_read_back_by_its_own_tenant_administrator(
    stack: Any, tenant: str
) -> None:
    """Bootstrap -> formal invitation -> acceptance -> the two real administration reads.

    Every identity row comes from the product services. Bootstrap only creates the
    first administrator of an empty database, so each tenant runs on its own.
    """
    from datetime import UTC, datetime, timedelta

    from shared.auth import Action, rbac_allows
    from shared.identity.bootstrap import STATUS_NOOP, bootstrap_first_admin, request_from_env
    from shared.identity.invitation_provenance import (
        SIMULATED_AUDIT_ROLES,
        verify_business_invitation_provenance,
    )

    s, other = stack, OTHER_TENANT if tenant == TENANT else TENANT

    def bootstrap(for_tenant: str) -> Any:
        return bootstrap_first_admin(s.engine, s.audit, request_from_env({
            "ODP_IDENTITY_BOOTSTRAP_SECRET": SECRET,
            "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "ODP_IDENTITY_BOOTSTRAP_TENANT_ID": for_tenant,
            "ODP_IDENTITY_BOOTSTRAP_USERNAME": "tenant.admin",
            "ODP_IDENTITY_BOOTSTRAP_EMAIL": "tenant.admin@example.invalid",
        }))

    admin = str(bootstrap(tenant).account_id)
    _rotate_password(s, admin)
    headers = _sign_in(s, admin, tenant)
    issuer = s.boundary.authenticate(Credentials.from_headers(headers)).principal
    assert issuer.roles == frozenset({Role.PLATFORM_ADMIN}) and issuer.tenant_id == tenant
    invites = InvitationService(engine=s.engine, audit_log=s.audit)

    def view_grants(principal: Any) -> tuple[bool, bool, bool, bool]:
        return (
            rbac_allows(principal, "audit", Action.EXPORT),
            rbac_allows(principal, "operator_console", Action.VIEW),
            rbac_allows(principal, "sitescore", Action.VIEW),
            rbac_allows(principal, "intervention", Action.APPROVE),
        )

    # What each account can really do: export, open the console, read SiteScore, decide.
    for username, roles, grants in (
        ("sim-auditor", ["auditor", "site_reviewer"], (True, True, True, False)),
        ("sim-compliance", ["compliance_officer", "site_reviewer"], (True, True, True, False)),
        ("sim-bare-auditor", ["auditor"], (True, True, False, False)),
        ("sim-bare-compliance", ["compliance_officer"], (True, False, False, False)),
    ):
        # An administrator can invite into its own tenant only.
        with pytest.raises(InvitationRefused, match="INVITATION_SCOPE_INVALID"):
            invites.issue_account(issuer, username=username, email=f"{username}@simulated.invalid",
                                  roles=roles, scope={"tenant_id": other})
        issued = invites.issue_account(
            issuer, username=username, email=f"{username}@simulated.invalid", roles=roles,
            scope={"tenant_id": tenant, "clearance": "HIGHLY_RESTRICTED"},
            reason="SIMULATED audit exporter provenance check",
        )
        account = invites.accept(invitation_id=issued.invitation_id, token=issued.token,
                                 username=username, password=PASSWORD).account_id
        actor = s.boundary.authenticate(
            Credentials.from_headers(_sign_in(s, account, tenant))).principal
        assert view_grants(actor) == grants

        users = s.client.get("/api/v1/operator/users", headers=headers)
        trail = s.client.get("/api/v1/operator/users/audit-trail", headers=headers)
        assert users.status_code == trail.status_code == 200
        (record,) = [u for u in users.json()["users"] if u["subject_id"] == account]
        assert record["scope"]["clearance"] == "HIGHLY_RESTRICTED"

        def verify(tenant_id: str, foreign_id: str, audit_roles: Any) -> Any:
            return verify_business_invitation_provenance(
                record, trail.json()["events"],  # noqa: B023 - called in this iteration
                principal={"account_id": actor.subject_id, "tenant_id": actor.tenant_id,  # noqa: B023
                           "roles": sorted(r.value for r in actor.roles)},  # noqa: B023
                expected_tenant_id=tenant_id, foreign_tenant_id=foreign_id,
                expected_account_id=account, expected_username=username,  # noqa: B023
                required_any_roles=SIMULATED_AUDIT_ROLES,
                forbidden_roles={"operations_manager", "executive"},
                allowed_audit_roles=audit_roles,
            )

        result = verify(tenant, other, SIMULATED_AUDIT_ROLES)
        assert result.ok is True, (username, result.failures)
        assert result.provenance["tenant_id"] == tenant
        assert result.provenance["issuer_account_id"] == admin
        assert result.provenance["invitation_id"] == issued.invitation_id
        assert verify(tenant, other, ()).failures == ("disallowed_business_role",)
        assert "cross_tenant_record" in verify(other, tenant, SIMULATED_AUDIT_ROLES).failures

    # The other tenant's administration reads never contain these accounts.
    assert s.service.list_users(tenant_id=other) == s.service.get_audit_trail(tenant_id=other) == []
    # Bootstrap does not add an administrator to a second tenant of a database in use.
    refused = bootstrap(other)
    assert (refused.status, refused.account_id) == (STATUS_NOOP, None)
    assert s.audit.verify_chain().ok


def test_invitation_provenance_exposes_only_wired_business_verifier() -> None:
    """Regression for ODP-SIM-JOURNEY-INVITE-261213 defect 2: no unwired duplicate wrapper."""
    import shared.identity.invitation_provenance as inv_prov

    assert not hasattr(inv_prov, "business_invitation_provenance")
    assert callable(inv_prov.verify_business_invitation_provenance)
    assert callable(inv_prov.invitation_provenance)
