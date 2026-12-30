"""The dev-admin release profile of the live E2E gate (ODP-DEV-ADMIN-RELEASE-READINESS-001).

Starts from the fully passing deployment of ``test_live_e2e_gate`` and changes
exactly what the dev-admin scope is about: production models are absent (and
must stay truthfully refused), and administration is proven by the single pure
platform_admin Web password sign-in and first-password rotation journey.
Every negative breaks one fact and asserts the gate names it. The full profile
is re-run against the same missing-model runtime to prove it still refuses.
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import sys
from copy import deepcopy
from functools import wraps
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1].parent
_spec = importlib.util.spec_from_file_location(
    "live_e2e_gate_base_fixtures", ROOT / "tests/e2e/test_live_e2e_gate.py"
)
assert _spec and _spec.loader
base = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = base
_spec.loader.exec_module(base)
gate = base.gate

USERNAME = "first.admin"
PASSWORD = "rotated-first-admin-passphrase"
INITIAL_PASSWORD = "initial-bootstrap-secret-passphrase"
DENIED_ROLE = "cs-lead"
SESSION_COOKIE = "__Host-oday_web_session"
SESSION_VALUE = "sealed-admin-session-reference"
FRESH_SESSION_VALUE = "sealed-fresh-admin-session-reference"
ADMIN_ACCOUNT_ID = "5f0c1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b"
ADMIN_TENANT_ID = "11111111-1111-4111-8111-111111111111"
SESSION_CORRELATION_ID = f"{base.CORRELATION_ID}-session"
MODEL_ERROR = (
    "forecastops: MLFLOW_TRACKING_URI_REQUIRED: production model runtime is not configured"
)


# ---------------------------------------------------------------------------
# Runtime with production models absent
# ---------------------------------------------------------------------------


def missing_model_readiness(profile: str = "dev-admin") -> dict[str, Any]:
    payload = deepcopy(base.disabled_readiness_payload())
    details = payload["details"]
    details["releaseProfile"] = {
        "name": profile,
        "valid": True,
        "modelReadinessClaimed": profile == "full",
        "error": None,
    }
    models = details["models"]
    models.update(
        {
            "mode": "mlflow-production-unverified",
            "productionBindingsReady": False,
            "learninghubRegistryBound": False,
            "autoSeeded": False,
            "error": MODEL_ERROR,
            "blockingReasons": ["PRODUCTION_MODEL_BINDINGS_UNVERIFIED"],
        }
    )
    models["capabilities"]["forecastops"].update(
        {
            "available": False,
            "reasonCode": "MLFLOW_TRACKING_URI_REQUIRED",
            "error": "production model runtime is not configured",
        }
    )
    return payload


def registry_refused() -> Any:
    return base.response(
        503,
        {
            "error": {
                "code": "LEARNINGHUB_RUNTIME_CONFIGURATION_ERROR",
                "message": "Learning Hub production requires an injected remote MLflow registry",
            }
        },
    )


def api_routes(*, tenant_id: str = base.WORKER_TENANT, **overrides: Any) -> dict[str, Any]:
    return base.disabled_routes(
        tenant_id=tenant_id,
        **{
            "anon GET /readiness": base.response(200, missing_model_readiness()),
            "GET /api/v1/learninghub/models": registry_refused(),
            **overrides,
        }
    )


# ---------------------------------------------------------------------------
# The deployed Web origin, as a browser sees it
# ---------------------------------------------------------------------------


def admin_users(roles: list[str] | None = None) -> dict[str, Any]:
    return {
        "users": [
            {
                "subject_id": ADMIN_ACCOUNT_ID,
                "username": USERNAME,
                "email": None,
                "name": USERNAME,
                "roles": roles if roles is not None else ["platform_admin"],
                "scope": admin_scope(),
                "attributes": {"identity_source": "identity.accounts", "username": USERNAME},
                "status": "active",
            }
        ],
        "count": 1,
    }


def admin_scope(tenant_id: str = ADMIN_TENANT_ID) -> dict[str, Any]:
    """The scope shape IdentityUserRoleManagementService._to_record returns."""
    return {
        "tenant_id": tenant_id,
        "brand_ids": [],
        "region_ids": [],
        "store_ids": [],
        "assigned_area_ids": [],
        "heat_zone_ids": [],
        "modules": [],
        "clearance": "CONFIDENTIAL",
    }


def tenant_policy_refusal(tenant_id: str) -> Any:
    """What users_roles.save_user returns for UserRolePolicyError on a foreign tenant."""
    return base.response(
        422,
        {
            "detail": (
                f"Cannot save user scope for tenant '{tenant_id}'; "
                "caller is restricted to its own tenant."
            )
        },
    )


def save_user_route(body: Any, headers: dict) -> Any:
    tenant = ((body or {}).get("scope") or {}).get("tenant_id")
    if tenant != ADMIN_TENANT_ID:
        return tenant_policy_refusal(tenant)
    return base.response(200, {"ok": True, "message": "User saved."})


def admin_audit_trail() -> dict[str, Any]:
    return {
        "events": [
            {
                "event_type": "identity.account.bootstrap",
                "actor": "identity-bootstrap",
                "metadata": {"account_id": ADMIN_ACCOUNT_ID, "roles": ["platform_admin"]},
            }
        ],
        "count": 1,
    }


def web_routes(**overrides: Any) -> dict[str, Any]:
    denied = base.response(401, {"error": {"code": "WEB_SESSION_REQUIRED"}})
    routes: dict[str, Any] = {
        "anon GET /operator": base.response(
            302, location=f"{base.WEB_URL}{base.LOGIN_LANDING}"
        ),
        # The login landing the anonymous /operator redirect names must open.
        f"anon GET {base.LOGIN_LANDING}": base.response(200),
        "anon GET /auth/session": denied,
        "anon GET /api/v1/operator/bootstrap": denied,
        # apps/web/src/app/auth/session/route.ts returns the account UUID.
        "GET /auth/session [session]": base.response(200, {"subject": ADMIN_ACCOUNT_ID, "expiresAt": 1}),
        "GET /api/v1/auth/principal [session]": base.response(200, {
            "account_id": ADMIN_ACCOUNT_ID, "tenant_id": ADMIN_TENANT_ID, "roles": ["platform_admin"],
        }),
        "GET /api/v1/operator/users [session]": base.response(200, admin_users()),
        "POST /api/v1/operator/users [session]": save_user_route,
        "GET /api/v1/operator/users/audit-trail [session]": base.response(200, admin_audit_trail()),
        "GET /api/v1/operator/bootstrap [session]": base.response(
            403, {"detail": "role does not permit view on operator_console"}
        ),
        "GET /operator?view=admin [session]": base.response(200, {}),
        "POST /auth/logout [session]": base.response(
            200, {"ok": True}, cookies={SESSION_COOKIE: ""}
        ),
    }
    routes.update(overrides)
    return routes


class AdminWeb(base.FakeHttp):
    """Fake Web client that models the pure platform_admin journey:
    supports fresh accounts (first password rotation needed) and already-rotated accounts.
    """

    def __init__(
        self,
        routes: dict[str, Any],
        *,
        is_fresh: bool = False,
        revoke_on_logout: bool = True,
    ) -> None:
        super().__init__(routes)
        self.is_fresh = is_fresh
        self.revoke_on_logout = revoke_on_logout
        self.logged_out = False
        self.password_rotated = not is_fresh
        self.headers_seen: list[tuple[str, dict[str, str]]] = []

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {k.lower(): v for k, v in (kwargs.get("headers") or {}).items()}
        self.headers_seen.append((f"{method} {path}", headers))
        assert kwargs.get("authenticated") is False, "web requests never inject app identity"
        assert "authorization" not in headers and "x-tenant-id" not in headers
        cookie = headers.get("cookie", "")
        has_session = f"{SESSION_COOKIE}={SESSION_VALUE}" in cookie
        has_fresh_session = f"{SESSION_COOKIE}={FRESH_SESSION_VALUE}" in cookie

        if self.revoke_on_logout and (has_session or has_fresh_session) and self.logged_out:
            return base.response(401, {"error": {"code": "WEB_SESSION_REQUIRED"}})

        # POST /login
        if method == "POST" and path == "/login":
            assert headers.get("origin") == base.WEB_URL, "login must carry Web origin (CSRF)"
            if headers.get("content-type") == "application/x-www-form-urlencoded":
                assert headers.get("accept") == "text/html"
                assert kwargs.get("follow_redirects") is False
                body = kwargs.get("body") or {}
                if "form POST /login" in self.routes:
                    route = self.routes["form POST /login"]
                    return route(body, headers) if callable(route) else deepcopy(route)
                if body.get("username") == USERNAME and body.get("password") == PASSWORD and self.password_rotated:
                    self.logged_out = False
                    return base.response(303, location=f"{base.WEB_URL}/operator?view=admin",
                                         cookies={SESSION_COOKIE: SESSION_VALUE})
                return base.response(303, location=f"{base.WEB_URL}/login?error=AUTH_INVALID_CREDENTIALS&returnTo=%2Foperator%3Fview%3Dadmin")
            if "anon POST /login" in self.routes:
                route = self.routes["anon POST /login"]
                if callable(route):
                    return route(kwargs.get("body"), headers)
                return deepcopy(route)
            body = kwargs.get("body") or {}
            u = body.get("username")
            p = body.get("password")
            if u == USERNAME and p == PASSWORD and self.password_rotated:
                self.logged_out = False
                return base.response(
                    200,
                    {"ok": True, "subject": USERNAME, "returnTo": "/operator?view=admin"},
                    cookies={SESSION_COOKIE: SESSION_VALUE},
                )
            if u == USERNAME and p == INITIAL_PASSWORD and not self.password_rotated:
                self.logged_out = False
                return base.response(
                    200,
                    {"ok": True, "subject": USERNAME, "returnTo": "/operator?view=admin"},
                    cookies={SESSION_COOKIE: FRESH_SESSION_VALUE},
                )
            return base.response(
                401,
                {"error": {"code": "AUTH_INVALID_CREDENTIALS", "summary": "Invalid username or password."}},
            )

        # POST /auth/password
        if method == "POST" and path == "/auth/password":
            assert headers.get("origin") == base.WEB_URL, "password change must carry Web origin"
            if "POST /auth/password [session]" in self.routes:
                route = self.routes["POST /auth/password [session]"]
                if callable(route):
                    return route(kwargs.get("body"), headers)
                return deepcopy(route)
            body = kwargs.get("body") or {}
            curr = body.get("currentPassword")
            new_p = body.get("newPassword")
            if (curr == INITIAL_PASSWORD or (curr == PASSWORD and not self.password_rotated)) and new_p == PASSWORD:
                self.password_rotated = True
                return base.response(200, {"ok": True})
            return base.response(400, {"error": {"code": "INVALID_PASSWORD"}})

        # POST /auth/logout
        if method == "POST" and path == "/auth/logout":
            assert headers.get("origin") == base.WEB_URL, "logout must carry Web origin"
            self.logged_out = True
            if "POST /auth/logout [session]" in self.routes:
                route = self.routes["POST /auth/logout [session]"]
                if callable(route):
                    return route(kwargs.get("body"), headers)
                return deepcopy(route)
            return base.response(200, {"ok": True}, cookies={SESSION_COOKIE: ""})

        # GET /auth/session
        if method == "GET" and path == "/auth/session":
            if has_session:
                if "GET /auth/session [session]" in self.routes:
                    route = self.routes["GET /auth/session [session]"]
                    if callable(route):
                        return route(kwargs.get("body"), headers)
                    return deepcopy(route)
                return base.response(200, {"subject": ADMIN_ACCOUNT_ID, "expiresAt": 1})
            if has_fresh_session:
                return base.response(200, {"subject": ADMIN_ACCOUNT_ID, "expiresAt": 1})
            if "anon GET /auth/session" in self.routes:
                route = self.routes["anon GET /auth/session"]
                if callable(route):
                    return route(kwargs.get("body"), headers)
                return deepcopy(route)
            return base.response(401, {"error": {"code": "WEB_SESSION_REQUIRED"}})

        # GET /api/v1/operator/users
        if method == "GET" and path == "/api/v1/operator/users":
            if has_fresh_session and not self.password_rotated:
                if "must-change-override" in self.routes:
                    route = self.routes["must-change-override"]
                    if callable(route):
                        return route(kwargs.get("body"), headers)
                    return deepcopy(route)
                return base.response(403, {"detail": "PASSWORD_CHANGE_REQUIRED"})
            if has_session or (has_fresh_session and self.password_rotated):
                if "GET /api/v1/operator/users [session]" in self.routes:
                    route = self.routes["GET /api/v1/operator/users [session]"]
                    if callable(route):
                        return route(kwargs.get("body"), headers)
                    return deepcopy(route)
                return base.response(200, admin_users())
            return base.response(401, {"error": {"code": "WEB_SESSION_REQUIRED"}})

        # POST /api/v1/operator/users
        if method == "POST" and path == "/api/v1/operator/users":
            if "POST /api/v1/operator/users [session]" in self.routes:
                route = self.routes["POST /api/v1/operator/users [session]"]
                if callable(route):
                    return route(kwargs.get("body"), headers)
                return deepcopy(route)
            return save_user_route(kwargs.get("body"), headers)

        # RBAC wrong-role check on /api/v1/operator/bootstrap
        if (
            (has_session or has_fresh_session)
            and path == "/api/v1/operator/bootstrap"
            and headers.get("x-operator-role") == DENIED_ROLE
        ):
            if "role-check" in self.routes and self.routes["role-check"] == "disabled":
                return base.response(200, {"status": "ok"})
            return base.response(403, {"error": {"code": "forbidden"}})

        # Dispatch other configured routes
        marker = "session" if (has_session or has_fresh_session) else "anon"
        key = f"{method.upper()} {path} [{marker}]"
        if key in self.routes:
            self.calls.append(key)
            route = self.routes[key]
            if callable(route):
                route = route(kwargs.get("body"), headers)
            return deepcopy(route)

        anon_key = f"anon {method.upper()} {path}"
        if anon_key in self.routes:
            self.calls.append(anon_key)
            route = self.routes[anon_key]
            if callable(route):
                route = route(kwargs.get("body"), headers)
            return deepcopy(route)

        return super().request(method, path, **kwargs)


def dev_admin_config(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "release_profile": "dev-admin",
        "dev_admin_username": USERNAME,
        "dev_admin_password": PASSWORD,
        "dev_admin_initial_password": "",
        "dev_admin_denied_role": DENIED_ROLE,
    }
    values.update(overrides)
    return base.disabled_config(**values)


def run_dev_admin(
    *,
    api: dict[str, Any] | None = None,
    web: Any = None,
    cfg: Any = None,
) -> tuple[list[Any], dict[str, Any], Any]:
    web_http = web if web is not None else AdminWeb(web_routes())
    checks, report = base.run_gate(
        api if api is not None else api_routes(),
        cfg=cfg or dev_admin_config(),
        web_http=web_http,
    )
    return checks, report, web_http


def blockers(report: dict[str, Any]) -> dict[str, str]:
    return {b["check"]: b["dependency"] for b in report["blockers"]}


@pytest.mark.parametrize("phase", ["json", "html"])
@pytest.mark.parametrize("wrong_subject", [USERNAME, "22222222-2222-4222-8222-222222222222", None])
def test_session_actor_must_match_the_authoritative_account_in_each_login_path(
    phase: str, wrong_subject: Any,
) -> None:
    reads = 0

    def session_response(body: Any, headers: dict[str, str]) -> Any:
        nonlocal reads
        reads += 1
        rejected_read = 1 if phase == "json" else 2
        subject = wrong_subject if reads == rejected_read else ADMIN_ACCOUNT_ID
        return base.response(200, {"subject": subject, "expiresAt": 1})

    routes = web_routes(**{"GET /auth/session [session]": session_response})
    checks, report, _ = run_dev_admin(web=AdminWeb(routes))

    assert report["ok"] is False
    name = "session:session_resolves_account" if phase == "json" else "session:html_form_session_resolves_account"
    assert blockers(report)[name] == "session"
    if phase == "html":
        assert next(c for c in checks if c.name == "session:session_resolves_account").ok is True
        assert reads == 2


# ---------------------------------------------------------------------------
# Positive: healthy administration, models absent and refused
# ---------------------------------------------------------------------------


def test_dev_admin_passes_with_missing_models_and_already_rotated_session() -> None:
    checks, report, web = run_dev_admin()

    assert report["ok"] is True, report["blockers"]
    names = {check.name for check in checks}
    assert {
        "runtime:release_profile",
        "runtime:model_limitation_reported",
        "runtime:model_capability:forecastops",
        "models:registry_refused",
        "session:anonymous_session_denied",
        "session:anonymous_api_denied",
        "session:invalid_credentials_refused",
        "session:html_form_invalid_redirect",
        "session:html_form_password_login",
        "session:html_form_session_resolves_account",
        "admin:html_form_admin_page_served",
        "session:html_form_logout",
        "session:html_form_revoked_session_refused",
        "session:password_login",
        "session:session_resolves_account",
        "admin:identity_user_list",
        "admin:bootstrap_audited",
        "session:cross_tenant_denied",
        "admin:foreign_tenant_unmodified_readback",
        "admin:business_shell_denied",
        "session:wrong_role_denied",
        "admin:admin_page_served",
        "session:logout",
        "session:revoked_session_refused",
        "admin:logout_revokes_admin_api",
    } <= names
    # The full-profile model assertions are replaced, not silently passed.
    assert "runtime:model_bindings" not in names
    assert not any(name.startswith("models:forecastops:") for name in names)
    assert report["dev_admin"]["operations"] == [
        "anonymous_denied",
        "invalid_password_refused",
        "password_login",
        "session_read",
        "identity_user_list",
        "bootstrap_audit_readback",
        "cross_tenant_denied",
        "business_shell_denied",
        "wrong_role_denied",
        "admin_page",
        "logout_and_revocation",
        "html_form_login_and_revocation",
    ]
    assert report["release_profile"] == {
        "name": "dev-admin",
        "model_readiness_claimed": False,
        "full_product_acceptance_claimed": False,
    }
    sent = dict(web.headers_seen)
    assert sent["POST /auth/logout"]["origin"] == base.WEB_URL
    assert any(
        call == "GET /api/v1/operator/bootstrap" and h.get("x-operator-role") == DENIED_ROLE
        for call, h in web.headers_seen
    )


@pytest.mark.parametrize("origin", ["https://0.0.0.0:3000", "https://attacker.example"])
def test_browser_form_failure_with_wrong_origin_blocks_dev_admin(origin: str) -> None:
    def login(body, headers):
        if body.get("username") == USERNAME:
            return base.response(303, location=f"{base.WEB_URL}/operator?view=admin",
                                 cookies={SESSION_COOKIE: SESSION_VALUE})
        return base.response(303, location=f"{origin}/login?error=AUTH_INVALID_CREDENTIALS&returnTo=%2Foperator%3Fview%3Dadmin")

    _, report, _ = run_dev_admin(web=AdminWeb(web_routes(**{"form POST /login": login})))
    assert report["ok"] is False
    assert "session:html_form_invalid_redirect" in blockers(report)


@pytest.mark.parametrize("location,cookies", [
    ("https://0.0.0.0:3000/operator?view=admin", {SESSION_COOKIE: SESSION_VALUE}),
    (f"{base.WEB_URL}/operator?view=admin", {}),
    (f"{base.WEB_URL}/operator?view=business", {SESSION_COOKIE: SESSION_VALUE}),
])
def test_broken_browser_form_success_blocks_dev_admin(location: str, cookies: dict) -> None:
    def login(body, headers):
        if body.get("username") == USERNAME:
            return base.response(303, location=location, cookies=cookies)
        return base.response(303, location=f"{base.WEB_URL}/login?error=AUTH_INVALID_CREDENTIALS&returnTo=%2Foperator%3Fview%3Dadmin")

    _, report, _ = run_dev_admin(web=AdminWeb(web_routes(**{"form POST /login": login})))
    assert report["ok"] is False
    assert "session:html_form_password_login" in blockers(report)


def test_form_transport_sends_urlencoded_body_without_following_redirects(monkeypatch) -> None:
    import io
    from email.message import Message

    captured = {}
    class Opener:
        def open(self, request, timeout):
            captured["request"] = request
            headers = Message()
            headers["Location"] = f"{base.WEB_URL}/login?error=AUTH_INVALID_CREDENTIALS"
            raise gate.urllib.error.HTTPError(request.full_url, 303, "See Other", headers, io.BytesIO(b""))

    def opener(*handlers):
        captured["handlers"] = handlers
        return Opener()

    monkeypatch.setattr(gate.urllib.request, "build_opener", opener)
    client = gate.UrllibHttpClient(base.WEB_URL, timeout=5, bearer_token="", operator_role="",
                                 operator_subject="", operator_tenant="", correlation_id=base.CORRELATION_ID)
    response = client.request("POST", "/login", authenticated=False,
        body={"username": "test", "password": "a+b & 測試", "returnTo": "/operator?view=admin"},
        headers={"accept": "text/html", "content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False)
    request = captured["request"]
    assert request.get_header("Content-type") == "application/x-www-form-urlencoded"
    assert gate.urllib.parse.parse_qs(request.data.decode()) == {
        "username": ["test"], "password": ["a+b & 測試"], "returnTo": ["/operator?view=admin"]}
    assert captured["handlers"] == (gate._NoRedirect,)
    assert response.status == 303


def test_dev_admin_passes_fresh_bootstrap_account_with_controlled_rotation() -> None:
    web = AdminWeb(web_routes(), is_fresh=True)
    cfg = dev_admin_config(dev_admin_initial_password=INITIAL_PASSWORD)
    checks, report, _ = run_dev_admin(web=web, cfg=cfg)

    assert report["ok"] is True, report["blockers"]
    names = {check.name for check in checks}
    assert "session:must_change_enforced" in names
    assert "session:first_login_password_rotated" in names
    assert "session:password_login" in names
    assert report["dev_admin"]["operations"] == [
        "anonymous_denied",
        "invalid_password_refused",
        "password_rotated_and_logged_in",
        "session_read",
        "identity_user_list",
        "bootstrap_audit_readback",
        "cross_tenant_denied",
        "business_shell_denied",
        "wrong_role_denied",
        "admin_page",
        "logout_and_revocation",
        "html_form_login_and_revocation",
    ]


def test_the_report_never_contains_the_admin_password() -> None:
    _, report, _ = run_dev_admin(
        web=AdminWeb(web_routes(**{"anon POST /login": base.response(503, {"echo": PASSWORD})}))
    )

    assert PASSWORD not in json.dumps(report)
    assert INITIAL_PASSWORD not in json.dumps(report)


# ---------------------------------------------------------------------------
# The full profile keeps rejecting the same runtime
# ---------------------------------------------------------------------------


def test_full_profile_still_rejects_a_runtime_without_production_models() -> None:
    api = api_routes(**{"anon GET /readiness": base.response(200, missing_model_readiness("full"))})
    _, report = base.run_gate(api, cfg=base.disabled_config())

    found = blockers(report)
    assert found["runtime:model_bindings"] == "mlflow"
    assert found["runtime:model_capability:forecastops"] == "mlflow"
    assert found["models:registry"] == "mlflow"
    assert "session:password_login" not in found


def test_dev_admin_with_verified_models_is_held_to_the_full_model_assertions() -> None:
    readiness = deepcopy(base.disabled_readiness_payload())
    readiness["details"]["releaseProfile"] = {
        "name": "dev-admin",
        "valid": True,
        "modelReadinessClaimed": False,
        "error": None,
    }
    api = api_routes(
        **{
            "anon GET /readiness": base.response(200, readiness),
            "GET /api/v1/learninghub/models": base.response(200, {"items": [], "count": 0}),
        }
    )

    _, report, _ = run_dev_admin(api=api)

    assert "models:forecastops:production_alias" in blockers(report)


# ---------------------------------------------------------------------------
# Scope negatives -- refused before any request
# ---------------------------------------------------------------------------


class NoRequests:
    def request(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"gate made a request with invalid scope: {args}")


@pytest.mark.parametrize("deployment", ["staging", "production"])
def test_dev_admin_scope_for_staging_or_production_is_refused_before_any_request(
    deployment: str,
) -> None:
    checks, report = gate.evaluate_gate(
        dev_admin_config(expected_deployment=deployment),
        http=NoRequests(),
        worker_driver=base.FakeWorkerDriver(),
        correlation_id=base.CORRELATION_ID,
        now=base.NOW,
        web_http=NoRequests(),
    )

    assert blockers(report)["config:release_profile_deployment"] == "release-profile"
    assert report["ok"] is False


@pytest.mark.parametrize("profile", ["admin", "DEV_ADMIN", "", "dev-admin-lite"])
def test_an_unknown_profile_is_refused_before_any_request(profile: str) -> None:
    _, report = gate.evaluate_gate(
        dev_admin_config(release_profile=profile),
        http=NoRequests(),
        worker_driver=base.FakeWorkerDriver(),
        correlation_id=base.CORRELATION_ID,
        now=base.NOW,
        web_http=NoRequests(),
    )

    assert blockers(report)["config:release_profile"] == "release-profile"


@pytest.mark.parametrize(
    ("overrides", "check"),
    [
        ({"dev_admin_password": ""}, "config:dev_admin_account"),
        ({"dev_admin_username": ""}, "config:dev_admin_account"),
        ({"dev_admin_denied_role": ""}, "config:dev_admin_denied_role"),
    ],
)
def test_dev_admin_without_its_sign_in_inputs_is_refused(overrides: dict, check: str) -> None:
    _, report = gate.evaluate_gate(
        dev_admin_config(**overrides),
        http=NoRequests(),
        worker_driver=base.FakeWorkerDriver(),
        correlation_id=base.CORRELATION_ID,
        now=base.NOW,
        web_http=NoRequests(),
    )

    assert check in blockers(report)


@pytest.mark.parametrize(
    ("runtime_profile", "configured"),
    [
        ({"name": "full", "valid": True, "modelReadinessClaimed": True}, "dev-admin"),
        ({"name": "dev-admin", "valid": True, "modelReadinessClaimed": False}, "full"),
        ({"name": "dev-admin", "valid": False, "modelReadinessClaimed": False}, "dev-admin"),
        ({"name": "dev-admin", "valid": True, "modelReadinessClaimed": True}, "dev-admin"),
        (None, "dev-admin"),
    ],
)
def test_a_runtime_profile_that_is_not_the_admitted_one_blocks(
    runtime_profile: dict | None, configured: str
) -> None:
    readiness = missing_model_readiness()
    if runtime_profile is None:
        readiness["details"].pop("releaseProfile")
    else:
        readiness["details"]["releaseProfile"] = {**runtime_profile, "error": None}
    api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})
    cfg = dev_admin_config() if configured == "dev-admin" else base.disabled_config()

    _, report, _ = run_dev_admin(api=api, cfg=cfg)

    assert blockers(report)["runtime:release_profile"] == "release-profile"


# ---------------------------------------------------------------------------
# Missing models must be refused truthfully
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mutate", "check"),
    [
        (lambda m: m.update(autoSeeded=True), "runtime:model_limitation_reported"),
        (lambda m: m.update(error=None), "runtime:model_limitation_reported"),
        (lambda m: m.update(blockingReasons=[]), "runtime:model_limitation_reported"),
        (lambda m: m.update(mode="mlflow-production"), "runtime:model_limitation_reported"),
        (
            lambda m: m["capabilities"]["forecastops"].update(reasonCode=None),
            "runtime:model_capability:forecastops",
        ),
        (
            lambda m: m["capabilities"]["forecastops"].update(available=True),
            "runtime:model_capability:forecastops",
        ),
        (
            lambda m: m["capabilities"]["avm"].update(available=True),
            "runtime:model_capability:avm",
        ),
    ],
)
def test_a_manufactured_model_state_blocks_dev_admin(mutate, check: str) -> None:
    readiness = missing_model_readiness()
    mutate(readiness["details"]["models"])
    api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})

    _, report, _ = run_dev_admin(api=api)

    assert blockers(report)[check] == "mlflow"


@pytest.mark.parametrize(
    ("registry", "dependency"),
    [
        (base.response(200, base.models_payload()), "mlflow"),
        (base.response(200, {"items": [], "count": 0}), "mlflow"),
        (base.response(403, {"error": {"code": "forbidden"}}), "auth"),
        (base.response(0, error="URLError for /api/v1/learninghub/models"), "mlflow"),
    ],
)
def test_a_registry_that_does_not_refuse_blocks_dev_admin(registry: Any, dependency: str) -> None:
    _, report, _ = run_dev_admin(api=api_routes(**{"GET /api/v1/learninghub/models": registry}))

    assert blockers(report)["models:registry_refused"] == dependency


def bound_registry_readiness(profile: str = "dev-admin") -> dict[str, Any]:
    """A genuine bound registry whose ForecastOps alias is not yet verified.

    Mirrors apps/api/oday_api/main.py:2296-2335 and production_runtime.py:254-256:
    the MLflow client started and Learning Hub bound it, so the registry flag is
    True, while ForecastOps failed with a post-init runtime refusal rather than
    the historical MLFLOW_TRACKING_URI_REQUIRED error.
    """
    payload = missing_model_readiness(profile)
    set_forecastops_refusal(
        payload,
        reason_code="PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
        error="forecast_revenue_interval: configured MLflow registry has no production alias",
        registry_bound=True,
    )
    return payload


@pytest.mark.parametrize(
    "registry",
    [
        base.response(200, {"items": [], "count": 0}),
        registry_refused(),
    ],
)
def test_a_bound_registry_with_no_versions_passes_dev_admin(registry: Any) -> None:
    """Dev with a real MLflow binding and no models yet answers an empty 200."""

    _, report, _ = run_dev_admin(
        api=api_routes(
            **{
                "anon GET /readiness": base.response(200, bound_registry_readiness()),
                "GET /api/v1/learninghub/models": registry,
            }
        )
    )

    assert report["ok"] is True, report["blockers"]
    assert blockers(report) == {}


def test_a_bound_registry_with_no_versions_passes_core_ops() -> None:
    api = core_ops_api(
        "dev",
        **{
            "anon GET /readiness": base.response(200, bound_registry_readiness("core-ops")),
            "GET /api/v1/learninghub/models": base.response(200, {"items": [], "count": 0}),
        },
    )

    _, report = base.run_gate(api, cfg=core_ops_config("dev"))

    assert report["ok"] is True, report["blockers"]
    assert blockers(report) == {}


@pytest.mark.parametrize(
    ("registry", "dependency"),
    [
        (base.response(200, base.models_payload()), "mlflow"),
        (base.response(200, {"items": [], "count": 1}), "mlflow"),
        (base.response(403, {"error": {"code": "forbidden"}}), "auth"),
    ],
)
def test_a_bound_registry_serving_versions_still_blocks_dev_admin(
    registry: Any, dependency: str
) -> None:
    _, report, _ = run_dev_admin(
        api=api_routes(
            **{
                "anon GET /readiness": base.response(200, bound_registry_readiness()),
                "GET /api/v1/learninghub/models": registry,
            }
        )
    )

    assert blockers(report)["models:registry_refused"] == dependency


def unpromoted_dev_version(version: str) -> dict[str, Any]:
    """A candidate the dev trainer registered (stage=dev) and nobody promoted."""

    return {
        "model_name": "forecast_revenue_interval",
        "version": version,
        "model_id": f"forecast_revenue_interval-{version}",
        "artifact_uri": f"gs://odp-dev-artifacts/dev-model-releases/forecast/{version}",
        "dataset_snapshot_id": "ds_dev_seed",
        "stage": "dev",
        "aliases": [],
        "approved_by": None,
        "approved_at": None,
        "created_at": "2026-11-14T04:54:09+00:00",
    }


def unpromoted_dev_listing() -> dict[str, Any]:
    return {"count": 2, "items": [unpromoted_dev_version("3"), unpromoted_dev_version("4")]}


def bound_registry_serving(listing: dict[str, Any]) -> dict[str, Any]:
    return api_routes(
        **{
            "anon GET /readiness": base.response(200, bound_registry_readiness()),
            "GET /api/v1/learninghub/models": base.response(200, listing),
        }
    )


def test_a_bound_dev_registry_with_only_unpromoted_dev_versions_passes_dev_admin() -> None:
    """Dev may hold trained candidates that were registered but never promoted."""

    _, report, _ = run_dev_admin(api=bound_registry_serving(unpromoted_dev_listing()))

    assert "models:registry_refused" not in blockers(report)
    assert "runtime:model_capability:forecastops" not in blockers(report)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda item: item.update(stage="production"), id="production-stage"),
        pytest.param(lambda item: item.update(stage="shadow"), id="shadow-stage"),
        pytest.param(lambda item: item.pop("stage"), id="missing-stage"),
        pytest.param(lambda item: item.update(aliases=["production"]), id="production-alias"),
        pytest.param(lambda item: item.update(aliases=["challenger"]), id="any-alias"),
        pytest.param(lambda item: item.pop("aliases"), id="missing-aliases"),
        pytest.param(lambda item: item.update(approved_by="release-officer"), id="approver"),
        pytest.param(
            lambda item: item.update(approved_at="2026-11-14T05:00:00+00:00"), id="approval-time"
        ),
    ],
)
def test_a_promoted_or_unclear_dev_version_still_blocks_dev_admin(mutate: Any) -> None:
    listing = unpromoted_dev_listing()
    mutate(listing["items"][1])

    _, report, _ = run_dev_admin(api=bound_registry_serving(listing))

    assert blockers(report)["models:registry_refused"] == "mlflow"


@pytest.mark.parametrize(
    "listing",
    [
        pytest.param({"count": 3, "items": unpromoted_dev_listing()["items"]}, id="count-mismatch"),
        pytest.param({"items": unpromoted_dev_listing()["items"]}, id="missing-count"),
        pytest.param({"count": 1, "items": ["forecast_revenue_interval-3"]}, id="non-object-item"),
    ],
)
def test_a_malformed_dev_listing_still_blocks_dev_admin(listing: dict[str, Any]) -> None:
    _, report, _ = run_dev_admin(api=bound_registry_serving(listing))

    assert blockers(report)["models:registry_refused"] == "mlflow"


def test_unpromoted_dev_versions_from_an_unbound_registry_still_block_dev_admin() -> None:
    api = api_routes(
        **{"GET /api/v1/learninghub/models": base.response(200, unpromoted_dev_listing())}
    )

    _, report, _ = run_dev_admin(api=api)

    assert blockers(report)["models:registry_refused"] == "mlflow"


@pytest.mark.parametrize("deployment", ["staging", "production"])
def test_unpromoted_dev_versions_block_outside_dev(deployment: str) -> None:
    readiness = bound_registry_readiness("core-ops")
    readiness["details"]["deploymentMode"] = deployment
    api = core_ops_api(
        deployment,
        **{
            "anon GET /readiness": base.response(200, readiness),
            "GET /api/v1/learninghub/models": base.response(200, unpromoted_dev_listing()),
        },
    )

    _, report = base.run_gate(api, cfg=core_ops_config(deployment), web_http=core_ops_web(deployment))

    assert blockers(report)["models:registry_refused"] == "mlflow"
    assert "runtime:model_capability:forecastops" not in blockers(report)


def test_unpromoted_dev_versions_pass_core_ops_on_dev() -> None:
    readiness = bound_registry_readiness("core-ops")
    api = core_ops_api(
        "dev",
        **{
            "anon GET /readiness": base.response(200, readiness),
            "GET /api/v1/learninghub/models": base.response(200, unpromoted_dev_listing()),
        },
    )

    _, report = base.run_gate(api, cfg=core_ops_config("dev"))

    assert "models:registry_refused" not in blockers(report)
    assert "runtime:model_capability:forecastops" not in blockers(report)


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize(
    ("flag", "accepted"),
    [
        (False, True),
        ("missing", True),
        (True, False),
    ],
)
def test_legacy_tracking_uri_required_refuses_bound_registry_flag(
    profile: str, flag: Any, accepted: bool
) -> None:
    readiness = missing_model_readiness(profile)
    models = readiness["details"]["models"]
    if flag == "missing":
        del models["learninghubRegistryBound"]
    else:
        models["learninghubRegistryBound"] = flag
    api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})
    if profile == "dev-admin":
        _, report, _ = run_dev_admin(api=api)
    else:
        _, report = base.run_gate(api, cfg=core_ops_config("dev"))
    if accepted:
        assert report["ok"] is True, report["blockers"]
        assert blockers(report) == {}
    else:
        assert report["ok"] is False
        assert blockers(report) == {"runtime:model_capability:forecastops": "mlflow"}


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize(
    "registry",
    [
        pytest.param(registry_refused(), id="refused-503"),
        pytest.param(base.response(200, {"items": [], "count": 0}), id="empty-200"),
        pytest.param(base.response(200, unpromoted_dev_listing()), id="unpromoted-dev-200"),
    ],
)
def test_legacy_tracking_uri_required_with_bound_registry_blocks_every_listing(
    profile: str, registry: Any
) -> None:
    readiness = missing_model_readiness(profile)
    readiness["details"]["models"]["learninghubRegistryBound"] = True
    api = api_routes(
        **{
            "anon GET /readiness": base.response(200, readiness),
            "GET /api/v1/learninghub/models": registry,
        }
    )
    if profile == "dev-admin":
        _, report, _ = run_dev_admin(api=api)
    else:
        _, report = base.run_gate(api, cfg=core_ops_config("dev"))
    assert report["ok"] is False
    assert blockers(report)["runtime:model_capability:forecastops"] == "mlflow"


# ---------------------------------------------------------------------------
# Administration negatives -- each breaks exactly one fact of the journey
# ---------------------------------------------------------------------------

DB_DOWN = base.response(
    503, {"error": {"code": "WEB_AUTH_UNAVAILABLE", "summary": "temporarily unavailable"}}
)


@pytest.mark.parametrize(
    ("overrides", "check", "dependency"),
    [
        pytest.param(
            {"anon GET /auth/session": base.response(200, {"subject": "anyone"})},
            "session:anonymous_session_denied",
            "session",
            id="anonymous-session-served",
        ),
        pytest.param(
            {"anon GET /api/v1/operator/bootstrap": base.response(200, {})},
            "session:anonymous_api_denied",
            "auth",
            id="anonymous-api-served",
        ),
        pytest.param(
            {
                "anon POST /login": lambda body, headers: (
                    base.response(200, {"ok": True, "subject": USERNAME}, cookies={SESSION_COOKIE: SESSION_VALUE})
                    if "-live-gate-invalid" in str((body or {}).get("password"))
                    else base.response(200, {"ok": True, "subject": USERNAME}, cookies={SESSION_COOKIE: SESSION_VALUE})
                )
            },
            "session:invalid_credentials_refused",
            "session",
            id="wrong-password-accepted",
        ),
        pytest.param(
            {"anon POST /login": DB_DOWN},
            "session:password_login",
            "session",
            id="session-store-db-down",
        ),
        pytest.param(
            {
                "anon POST /login": lambda body, headers: (
                    base.response(200, {"ok": True, "subject": USERNAME})
                    if body.get("password") == PASSWORD
                    else base.response(401, {"error": {"code": "AUTH_INVALID_CREDENTIALS"}})
                )
            },
            "session:password_login",
            "session",
            id="login-without-session-cookie",
        ),
        pytest.param(
            {
                "GET /auth/session [session]": base.response(
                    200, {"subject": "someone-else", "expiresAt": 1}
                )
            },
            "session:session_resolves_account",
            "session",
            id="session-for-another-account",
        ),
        pytest.param(
            {"GET /api/v1/operator/users [session]": base.response(200, admin_users(["growth_lead"]))},
            "admin:identity_user_list",
            "auth",
            id="user-has-wrong-roles",
        ),
        pytest.param(
            {"GET /api/v1/operator/users [session]": base.response(200, {"users": [], "count": 0})},
            "admin:identity_user_list",
            "auth",
            id="user-not-listed",
        ),
        pytest.param(
            {"GET /api/v1/operator/users/audit-trail [session]": base.response(200, {"events": []})},
            "admin:bootstrap_audited",
            "audit",
            id="bootstrap-event-missing",
        ),
        pytest.param(
            {"GET /api/v1/operator/bootstrap [session]": base.response(200, {})},
            "admin:business_shell_denied",
            "auth",
            id="business-shell-allowed-to-pure-admin",
        ),
        pytest.param(
            {"GET /operator?view=admin [session]": base.response(302, location=f"{base.WEB_URL}/login")},
            "admin:admin_page_served",
            "session",
            id="admin-page-redirects-to-login",
        ),
        pytest.param(
            {"POST /auth/logout [session]": DB_DOWN},
            "session:logout",
            "session",
            id="logout-not-durable",
        ),
    ],
)
def test_a_broken_administration_fact_blocks_dev_admin(
    overrides: dict, check: str, dependency: str
) -> None:
    _, report, _ = run_dev_admin(web=AdminWeb(web_routes(**overrides)))

    assert report["ok"] is False
    assert blockers(report).get(check) == dependency, report["blockers"]


def test_a_role_outside_the_account_grants_that_is_served_blocks() -> None:
    routes = web_routes(**{"role-check": "disabled"})
    _, report, _ = run_dev_admin(web=AdminWeb(routes))

    assert blockers(report)["session:wrong_role_denied"] == "auth"


def test_a_session_that_survives_logout_blocks() -> None:
    routes = web_routes(
        **{"GET /auth/session [session]": base.response(200, {"subject": ADMIN_ACCOUNT_ID, "expiresAt": 1})}
    )
    _, report, _ = run_dev_admin(web=AdminWeb(routes, revoke_on_logout=False))

    found = blockers(report)
    assert found["session:revoked_session_refused"] == "session"
    assert found["admin:logout_revokes_admin_api"] == "session"


def test_fresh_admin_fails_if_initial_password_missing() -> None:
    web = AdminWeb(web_routes(), is_fresh=True)
    cfg = dev_admin_config(dev_admin_initial_password="")
    _, report, _ = run_dev_admin(web=web, cfg=cfg)

    assert report["ok"] is False
    assert "session:password_login" in blockers(report)


def test_fresh_admin_fails_if_rotation_fails() -> None:
    web = AdminWeb(
        web_routes(**{"POST /auth/password [session]": base.response(500, {"error": "failed"})}),
        is_fresh=True,
    )
    cfg = dev_admin_config(dev_admin_initial_password=INITIAL_PASSWORD)
    _, report, _ = run_dev_admin(web=web, cfg=cfg)

    assert report["ok"] is False
    assert "session:first_login_password_rotated" in blockers(report)


def test_fresh_admin_fails_if_must_change_not_enforced() -> None:
    web = AdminWeb(
        web_routes(**{"must-change-override": base.response(200, admin_users())}),
        is_fresh=True,
    )
    cfg = dev_admin_config(dev_admin_initial_password=INITIAL_PASSWORD)
    _, report, _ = run_dev_admin(web=web, cfg=cfg)

    assert report["ok"] is False
    assert "session:must_change_enforced" in blockers(report)
    # Critical: no password mutation must occur when must_change is not enforced
    assert web.password_rotated is False
    assert not any(call == "POST /auth/password" for call, _ in web.headers_seen)


def test_first_login_fails_without_rotation_if_initial_and_final_passwords_are_equal() -> None:
    web = AdminWeb(web_routes(), is_fresh=True)
    cfg = dev_admin_config(
        dev_admin_password=INITIAL_PASSWORD,
        dev_admin_initial_password=INITIAL_PASSWORD,
    )
    _, report, _ = run_dev_admin(web=web, cfg=cfg)

    assert report["ok"] is False
    assert "session:must_change_enforced" in blockers(report)
    assert web.password_rotated is False
    assert not any(call == "POST /auth/password" for call, _ in web.headers_seen)


def test_direct_login_with_pending_must_change_refuses_equal_input_rotation() -> None:
    # Direct login with PASSWORD succeeds, but user probe returns PASSWORD_CHANGE_REQUIRED
    web = AdminWeb(
        web_routes(
            **{
                "GET /api/v1/operator/users [session]": base.response(
                    403, {"detail": "PASSWORD_CHANGE_REQUIRED"}
                )
            }
        ),
        is_fresh=False,
    )
    # No distinct initial password configured; direct login uses PASSWORD
    cfg = dev_admin_config(dev_admin_initial_password="")
    _, report, _ = run_dev_admin(web=web, cfg=cfg)

    assert report["ok"] is False
    assert "session:must_change_enforced" in blockers(report)
    assert not any(call == "POST /auth/password" for call, _ in web.headers_seen)


class RecordingAdminWeb(AdminWeb):
    """AdminWeb that records POST /api/v1/operator/users bodies and lets a test
    rewrite the user list read *after* the tenant probe was sent."""

    def __init__(self, routes: dict[str, Any], *, after_probe: Any = None) -> None:
        super().__init__(routes)
        self.post_bodies: list[dict[str, Any]] = []
        self.after_probe = after_probe

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = super().request(method, path, **kwargs)
        if method == "POST" and path == "/api/v1/operator/users":
            self.post_bodies.append(deepcopy(kwargs.get("body") or {}))
        if (
            self.after_probe is not None
            and self.post_bodies
            and method == "GET"
            and path == "/api/v1/operator/users"
            and response.status == 200
        ):
            for user in response.payload.get("users", []):
                self.after_probe(user)
        return response


def test_tenant_probe_is_a_well_formed_move_to_a_valid_foreign_tenant() -> None:
    web = RecordingAdminWeb(web_routes())
    _, report, _ = run_dev_admin(web=web)

    assert report["ok"] is True, report["blockers"]
    [probe] = web.post_bodies
    probe_tenant = probe["scope"]["tenant_id"]
    assert str(gate.UUID(probe_tenant)) == probe_tenant
    assert probe_tenant != ADMIN_TENANT_ID
    # Only the tenant differs from the current record.
    assert {**probe["scope"], "tenant_id": ADMIN_TENANT_ID} == admin_scope()
    assert probe["subjectId"] == ADMIN_ACCOUNT_ID
    assert probe["roles"] == ["platform_admin"]
    assert probe["status"] == "active"


def test_tenant_probe_picks_another_uuid_when_admin_owns_the_probe_tenant() -> None:
    assert gate._foreign_tenant_for(gate.FOREIGN_TENANT_PROBE_ID) != gate.FOREIGN_TENANT_PROBE_ID
    assert gate._canonical_uuid(gate._foreign_tenant_for(gate.FOREIGN_TENANT_PROBE_ID))


def test_foreign_tenant_scope_allowed_blocks_dev_admin() -> None:
    web = AdminWeb(
        web_routes(
            **{
                "POST /api/v1/operator/users [session]": base.response(
                    200, {"ok": True, "message": "foreign tenant accepted"}
                )
            }
        )
    )
    _, report, _ = run_dev_admin(web=web)

    assert report["ok"] is False
    assert blockers(report)["session:cross_tenant_denied"] == "tenant-isolation"
    assert "cross_tenant_denied" not in report["dev_admin"]["operations"]


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(base.response(400, {"error": "unrelated malformed request"}), id="unrelated400"),
        pytest.param(
            base.response(403, {"error": {"code": "WEB_CSRF_ORIGIN_REJECTED"}}), id="csrf403"
        ),
        pytest.param(
            base.response(
                422,
                {"detail": [{"loc": ["body", "roles"], "msg": "Field required", "type": "missing"}]},
            ),
            id="schema422",
        ),
        pytest.param(
            base.response(422, {"detail": "Invalid role 'platform_admin'. Must be one of canonical roles."}),
            id="other_policy422",
        ),
        pytest.param(tenant_policy_refusal("some-other-tenant"), id="policy422_for_other_tenant"),
    ],
)
def test_refusal_not_from_tenant_policy_blocks_dev_admin(refusal: Any) -> None:
    web = AdminWeb(web_routes(**{"POST /api/v1/operator/users [session]": refusal}))
    _, report, _ = run_dev_admin(web=web)

    assert report["ok"] is False
    assert blockers(report)["session:cross_tenant_denied"] == "tenant-isolation"


def _set_tenant(tenant: str) -> Any:
    def mutate(user: dict[str, Any]) -> None:
        user["scope"]["tenant_id"] = tenant

    return mutate


def _drop(*path: str) -> Any:
    def mutate(user: dict[str, Any]) -> None:
        target = user
        for key in path[:-1]:
            target = target[key]
        target.pop(path[-1], None)

    return mutate


def _set(key: str, value: Any) -> Any:
    def mutate(user: dict[str, Any]) -> None:
        user[key] = value

    return mutate


def _set_scope(key: str, value: Any) -> Any:
    def mutate(user: dict[str, Any]) -> None:
        user["scope"][key] = value

    return mutate


@pytest.mark.parametrize(
    "after_probe",
    [
        pytest.param(_set_tenant(gate.FOREIGN_TENANT_PROBE_ID), id="moved_to_probe_tenant"),
        pytest.param(_set_tenant("22222222-2222-4222-8222-222222222222"), id="changed_tenant"),
        pytest.param(_drop("scope", "tenant_id"), id="missing_tenant"),
        pytest.param(_drop("scope"), id="missing_scope"),
        pytest.param(_set_scope("store_ids", ["store-1"]), id="changed_scope_axis"),
        pytest.param(_set_scope("clearance", "RESTRICTED"), id="changed_clearance"),
        pytest.param(_set("roles", ["platform_admin", "cs-lead"]), id="changed_roles"),
        pytest.param(_set("status", "disabled"), id="changed_status"),
        pytest.param(_drop("status"), id="missing_status"),
        pytest.param(_set("username", "someone.else"), id="changed_username"),
        pytest.param(_set("subject_id", "00000000-0000-4000-8000-000000000000"), id="account_gone"),
    ],
)
def test_changed_or_missing_readback_blocks_dev_admin(after_probe: Any) -> None:
    web = RecordingAdminWeb(web_routes(), after_probe=after_probe)
    _, report, _ = run_dev_admin(web=web)

    assert web.post_bodies, "the real tenant probe must have been attempted"
    assert report["ok"] is False
    assert blockers(report)["admin:foreign_tenant_unmodified_readback"] == "tenant-isolation"
    assert "cross_tenant_denied" not in report["dev_admin"]["operations"]


@pytest.mark.parametrize(
    "users",
    [
        pytest.param(
            {"users": [{k: v for k, v in admin_users()["users"][0].items() if k != "scope"}]},
            id="no_scope",
        ),
        pytest.param(
            {"users": [{**admin_users()["users"][0], "scope": admin_scope("tenant-default")}]},
            id="placeholder_tenant",
        ),
    ],
)
def test_unknown_own_tenant_refuses_without_probing(users: dict[str, Any]) -> None:
    web = RecordingAdminWeb(
        web_routes(**{"GET /api/v1/operator/users [session]": base.response(200, users)})
    )
    _, report, _ = run_dev_admin(web=web)

    assert report["ok"] is False
    assert blockers(report)["session:cross_tenant_denied"] == "tenant-isolation"
    assert web.post_bodies == []


def test_failed_postgresql_blocks_dev_admin_like_full() -> None:
    readiness = missing_model_readiness()
    readiness["details"]["persistence"]["reachable"] = False
    api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})

    _, report, _ = run_dev_admin(api=api)

    assert blockers(report)["runtime:persistence"] == "postgresql"


def test_missing_web_client_blocks_the_session_journey() -> None:
    checks, report = base.run_gate(api_routes(), cfg=dev_admin_config(), web_http=None)

    assert "session:web_client" in blockers(report)


# ---------------------------------------------------------------------------
# Explicit read-enabled administration (same configured account/credentials)
# ---------------------------------------------------------------------------


def read_admin_routes(roles: list[str]) -> dict[str, Any]:
    record = admin_users(roles)["users"][0]
    audit = admin_audit_trail()
    audit["events"].append({
        "event_type": "identity.account.roles_updated",
        "metadata": {"account_id": ADMIN_ACCOUNT_ID, "tenant_id": ADMIN_TENANT_ID,
                     "roles_after": sorted(roles), "scope_after": admin_scope(), "status": "active"},
    })
    routes = web_routes(**{
        "GET /api/v1/operator/users [session]": base.response(200, admin_users(roles)),
        "GET /api/v1/auth/principal [session]": base.response(200, {
            "account_id": ADMIN_ACCOUNT_ID, "tenant_id": ADMIN_TENANT_ID, "roles": sorted(roles),
        }),
        "GET /api/v1/operator/users/audit-trail [session]": base.response(200, audit),
        f"GET /api/v1/operator/users/{ADMIN_ACCOUNT_ID} [session]": base.response(200, record),
        "GET /api/v1/operator/bootstrap [session]": base.response(200, {
            "data_mode": "live", "data_source": "postgresql://operator-live",
        }),
    })
    for path in ("network-listings/intake/submit", "network-reviews/live-gate-no-such-review/decide",
                 "network-scoring/score", "governance/decisions"):
        routes[f"POST /api/v1/operator/{path} [session]"] = base.response(403, {"detail": "role denied"})
    return routes


@pytest.mark.parametrize("roles", [
    ["platform_admin", "auditor"], ["platform_admin", "operator_viewer"],
    ["platform_admin", "auditor", "operator_viewer"],
])
def test_explicit_read_admin_requires_positive_reads_and_negative_mutations(roles: list[str]) -> None:
    checks, report, _ = run_dev_admin(web=AdminWeb(read_admin_routes(roles)))
    assert report["ok"], report["blockers"]
    assert report["dev_admin"]["account_mode"] == "read-enabled-admin"
    names = {c.name for c in checks}
    assert "admin:business_shell_denied" not in names
    assert {"admin:read_principal_bound", "admin:read_grant_audited", "admin:scoped_business_read",
            "admin:scoped_account_read", "admin:business_write_denied", "admin:business_approve_denied",
            "admin:business_execute_denied", "admin:business_publish_denied"} <= names
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("extra", ["unknown", "architecture_owner", "expansion_user", "site_reviewer",
                                   "operations_manager", "executive", "model_owner", "platform_admin"])
def test_read_admin_additional_or_duplicate_roles_fail_closed(extra: str) -> None:
    _, report, _ = run_dev_admin(web=AdminWeb(read_admin_routes(["platform_admin", "auditor", extra])))
    assert "admin:identity_user_list" in blockers(report)


@pytest.mark.parametrize("field,value", [
    ("account_id", "another-account"), ("tenant_id", gate.FOREIGN_TENANT_PROBE_ID),
    ("tenant_id", None), ("roles", ["platform_admin"]),
    ("roles", ["platform_admin", "auditor", "executive"]),
])
def test_read_admin_principal_must_bind_account_tenant_and_exact_roles(field: str, value: Any) -> None:
    routes = read_admin_routes(["platform_admin", "auditor"])
    routes["GET /api/v1/auth/principal [session]"].payload[field] = value
    _, report, _ = run_dev_admin(web=AdminWeb(routes))
    assert "admin:read_principal_bound" in blockers(report)


@pytest.mark.parametrize("field,value", [
    ("account_id", "another-account"), ("tenant_id", gate.FOREIGN_TENANT_PROBE_ID),
    ("roles_after", ["platform_admin"]), ("scope_after", {}), ("status", "disabled"),
])
def test_read_admin_requires_matching_explicit_audit(field: str, value: Any) -> None:
    routes = read_admin_routes(["platform_admin", "auditor"])
    routes["GET /api/v1/operator/users/audit-trail [session]"].payload["events"][-1]["metadata"][field] = value
    _, report, _ = run_dev_admin(web=AdminWeb(routes))
    assert "admin:read_grant_audited" in blockers(report)


@pytest.mark.parametrize("path,check", [
    ("operator/bootstrap", "admin:scoped_business_read"),
    (f"operator/users/{ADMIN_ACCOUNT_ID}", "admin:scoped_account_read"),
    ("operator/network-listings/intake/submit", "admin:business_write_denied"),
    ("operator/network-reviews/live-gate-no-such-review/decide", "admin:business_approve_denied"),
    ("operator/network-scoring/score", "admin:business_execute_denied"),
    ("operator/governance/decisions", "admin:business_publish_denied"),
])
def test_read_admin_each_required_read_and_denial_blocks(path: str, check: str) -> None:
    routes = read_admin_routes(["platform_admin", "auditor"])
    method = "GET" if "read" in check else "POST"
    routes[f"{method} /api/v1/{path} [session]"] = base.response(503 if method == "GET" else 422, {})
    _, report, _ = run_dev_admin(web=AdminWeb(routes))
    assert check in blockers(report)


@pytest.mark.parametrize("roles", [
    ["platform_admin", "auditor"], ["platform_admin", "operator_viewer"],
    ["platform_admin", "auditor", "operator_viewer"],
])
@pytest.mark.parametrize("bypass_guard", [False, True], ids=["real-guard", "broken-guard"])
def test_read_admin_gate_mutation_probes_never_reach_real_handlers(
    monkeypatch: pytest.MonkeyPatch, roles: list[str], bypass_guard: bool,
) -> None:
    """Feed the gate's actual bodies through real DTOs, routers and RBAC guards.

    The bypass models a permission regression, not an expected live operation.
    Validation must stop all handlers/services and fail the gate with 422.
    """
    from fastapi import FastAPI
    from fastapi.routing import APIRoute
    from fastapi.testclient import TestClient

    from apps.api.app.routes.operator_modules.governance import create_governance_sub_router
    from apps.api.app.routes.operator_modules.network_listings import (
        create_network_listings_sub_router,
    )
    from apps.api.app.routes.operator_modules.network_reviews import (
        create_network_review_sub_router,
    )
    from apps.api.app.routes.operator_modules.network_scoring import (
        NetworkScoringBatchPayload,
        create_network_scoring_sub_router,
    )
    from apps.api.oday_api.security import dependencies
    from modules.opsboard.application.network_scoring import NetworkScoringService
    from shared.audit import InMemoryAuditLog
    from shared.auth import Action, AuthorizationEngine, Principal, Role, Scope

    # This is exactly why the old {} scoring probe was unsafe.
    assert NetworkScoringBatchPayload.model_validate({}).candidateIds is None
    principal = Principal(ADMIN_ACCOUNT_ID, frozenset(Role(r) for r in roles),
                          Scope(tenant_id=ADMIN_TENANT_ID))
    monkeypatch.setattr(dependencies, "principal_from_headers", lambda *a, **k: principal)
    monkeypatch.setattr(dependencies, "default_boundary", lambda: None)
    audit = InMemoryAuditLog()
    engine = AuthorizationEngine(audit_log=audit)
    app = FastAPI()
    guards = []

    def guard(resource: str, action: Action) -> Any:
        dependency = dependencies.require_operator_permission(resource, action, engine=engine)
        guards.append(dependency)
        return dependency

    listing_repository = Mock(tenant_id=ADMIN_TENANT_ID)
    score_repository = Mock(tenant_id=ADMIN_TENANT_ID)
    model_runtime = Mock()
    scoring = Mock(wraps=NetworkScoringService(
        seed_fixtures=False, listing_repository=listing_repository,
        sitescore_repository=score_repository, model_runtime=model_runtime,
        tenant_id=ADMIN_TENANT_ID,
    ))
    services = [Mock(), Mock(), scoring, Mock()]
    resolvers = [Mock(return_value=service) for service in services]
    factories = [
        (create_network_listings_sub_router, "require_write_permission_fn", "listing", Action.UPDATE),
        (create_network_review_sub_router, "require_decide_permission_fn", "sitescore", Action.APPROVE),
        (create_network_scoring_sub_router, "require_write_permission_fn", "sitescore", Action.EXECUTE),
        (create_governance_sub_router, "require_decision_permission_fn", "intervention", Action.APPROVE),
    ]
    paths = {
        "/api/v1/operator/network-listings/intake/submit": "write",
        "/api/v1/operator/network-reviews/live-gate-no-such-review/decide": "approve",
        "/api/v1/operator/network-scoring/score": "execute",
        "/api/v1/operator/governance/decisions": "publish",
    }
    handlers = []

    def observe(endpoint: Any) -> Any:
        spy = Mock(wraps=endpoint)
        handlers.append(spy)

        @wraps(endpoint)
        def observed(*args: Any, **kwargs: Any) -> Any:
            return spy(*args, **kwargs)

        return observed

    for (factory, permission_arg, resource, action), service, resolver in zip(
        factories, services, resolvers, strict=True,
    ):
        router = factory(
            service, require_view_permission_fn=lambda: None,
            service_resolver=resolver, **{permission_arg: guard(resource, action)},
        )
        # Instrument before inclusion; FastAPI may compose included routers lazily.
        for route in router.routes:
            if isinstance(route, APIRoute) and (
                "/api/v1/operator" + route.path.replace("{review_id}", "live-gate-no-such-review")
            ) in paths:
                route.endpoint = observe(route.endpoint)
                route.dependant.call = route.endpoint
        app.include_router(router, prefix="/api/v1/operator")
    if bypass_guard:
        for dependency in guards:
            app.dependency_overrides[dependency] = lambda: None
    assert len(handlers) == 4
    client = TestClient(app)
    routes = read_admin_routes(roles)
    received = {}

    def send(path: str, body: Any, headers: dict[str, str]) -> Any:
        assert headers["origin"] == base.WEB_URL
        assert headers["cookie"] == f"{SESSION_COOKIE}={SESSION_VALUE}"
        response = client.post(path, json=body)
        received[path] = response
        return base.response(response.status_code, response.json())

    for path in paths:
        # Capture only the path; bodies still come from the real gate under test.
        routes[f"POST {path} [session]"] = lambda body, headers, path=path: send(path, body, headers)
    _, report, _ = run_dev_admin(web=AdminWeb(routes))
    assert set(received) == set(paths)
    assert {response.status_code for response in received.values()} == {422 if bypass_guard else 403}
    assert report["ok"] is (not bypass_guard), report["blockers"]
    if bypass_guard:
        assert {f"admin:business_{label}_denied" for label in paths.values()} <= blockers(report).keys()
        assert not audit.list_events()  # No authorization proof is fabricated.
        for response in received.values():
            assert any(error["loc"][0] == "body" for error in response.json()["detail"])
    else:
        assert len(audit.list_events()) == 4
        assert all(event.outcome == "deny" for event in audit.list_events())
    for spy in [*handlers, *resolvers, *services, listing_repository, score_repository, model_runtime]:
        assert spy.mock_calls == [], "probe must never invoke handlers, scoring, providers or persistence"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False

    # Offline sensitivity control: the original {} probe WOULD reach batch
    # scoring with candidate_ids=None if authorization broke. Stub the method
    # for this control only, so no real scoring/provider/persistence executes.
    for dependency in guards:
        app.dependency_overrides[dependency] = lambda: None
    scoring.score_batch.return_value = {"offline_handler_control": True}
    control = client.post("/api/v1/operator/network-scoring/score", json={})
    assert control.status_code == 200, control.text
    assert sum(spy.call_count for spy in handlers) == 1
    resolvers[2].assert_called_once()
    scoring.score_batch.assert_called_once()
    assert scoring.score_batch.call_args.kwargs["candidate_ids"] is None
    for spy in (listing_repository, score_repository, model_runtime):
        assert spy.mock_calls == []


def test_read_admin_canonical_permission_expansion_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared.auth import Action, Role
    from shared.auth.rbac import ROLE_PERMISSIONS, Permission

    monkeypatch.setitem(ROLE_PERMISSIONS, Role.AUDITOR,
                        ROLE_PERMISSIONS[Role.AUDITOR] | {Permission("listing", Action.UPDATE)})
    _, report, _ = run_dev_admin(web=AdminWeb(read_admin_routes(["platform_admin", "auditor"])))
    assert "admin:identity_user_list" in blockers(report)


# ---------------------------------------------------------------------------
# Disabled models whose rows the inventory never queried (version 2 receipts)
# ---------------------------------------------------------------------------

DISABLED_SERVICES = ("avm", "heatzone", "sitescore")
NOT_QUERIED = {
    "receiptSha256": "a" * 64,
    "sourceOrigin": "UNKNOWN",
    "databaseSnapshot": "10:12:10,11",
    "rowScope": "ENTIRE_VIEW_VERSION",
    "measurementStatus": "NOT_QUERIED",
    "blockedReason": "MODEL_READY_CONTRACT_BLOCKED",
    "installerSha256": "b" * 64,
    "sourceSnapshotSha256": None,
    "totalRowCount": None,
    "qualityMeasuredRowCount": None,
    "temporalMin": None,
    "temporalMax": None,
    "releaseRefusal": "MODEL_READY_MEASUREMENT_NOT_QUERIED",
}
COMPLETE = {
    **NOT_QUERIED,
    "measurementStatus": "COMPLETE",
    "blockedReason": None,
    "sourceSnapshotSha256": "d" * 64,
    "totalRowCount": 5,
    "qualityMeasuredRowCount": 3,
    "temporalMin": "2025-01-01",
    "temporalMax": "2025-06-30",
    "releaseRefusal": "MODEL_READY_SOURCE_UNKNOWN",
}
#: One PostgreSQL snapshot always kept its installer digest before counting, so
#: what a measurement from it can lack is a count.
PARTIAL = {
    **COMPLETE,
    "measurementStatus": "PARTIAL",
    "totalRowCount": None,
    "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL",
}
EMPTY = {
    **COMPLETE,
    "sourceSnapshotSha256": None,
    "totalRowCount": 0,
    "qualityMeasuredRowCount": 0,
    "temporalMin": None,
    "temporalMax": None,
}
VERSION_MISMATCH = {**NOT_QUERIED, "blockedReason": "MODEL_READY_CONTRACT_VERSION_MISMATCH"}
MISSING = object()
REGISTRY_UNAVAILABLE = "PRODUCTION_MODEL_REGISTRY_UNAVAILABLE"
#: Every diagnosis the API gives before any registry client exists.
REGISTRY_INIT_ERRORS = (
    "MLFLOW_TRACKING_URI is required for production model execution",
    "MLflow registry identity configuration is invalid",
    "cannot initialize the configured MLflow registry",
)
LEARNINGHUB_REFUSED = (
    "LEARNINGHUB_PRODUCTION_BINDING_REQUIRED: Learning Hub production rejects local file or "
    "SQLite MLflow tracking"
)


def receipt_refusal_error(refusal: str) -> str:
    """``production_runtime.require_production_receipt_release``'s own message."""
    return f"forecastops: model-ready inventory receipt refuses production release ({refusal})"


def set_evidence(
    readiness: dict[str, Any],
    service: str,
    *,
    observed: Any = None,
    eligible: Any = None,
    receipt: Any = MISSING,
) -> dict[str, Any]:
    """Restate one service's counts and receipt; MISSING leaves the key out."""
    evidence = readiness["details"]["models"]["capabilities"][service]["governedDisabledEvidence"]
    values = {"observedCount": observed, "eligibleCount": eligible, "receiptEvidence": receipt}
    for key, value in values.items():
        evidence.pop(key, None)
        if value is not MISSING:
            evidence[key] = deepcopy(value)
    return readiness


def set_forecastops_refusal(
    readiness: dict[str, Any],
    *,
    reason_code: str,
    error: str,
    extra_models_error: str | None = None,
    registry_bound: bool | None = None,
) -> dict[str, Any]:
    """Project ForecastOps refusal fields the way ``apps/api/oday_api/main.py`` does."""
    models = readiness["details"]["models"]
    forecastops = models["capabilities"]["forecastops"]
    forecastops.update(
        {
            "available": False,
            "reasonCode": reason_code,
            "governedDisabled": False,
            "governedDisabledEvidence": None,
            "error": error,
        }
    )
    entry = f"forecastops: {reason_code}: {error}"
    models["error"] = f"{entry}; {extra_models_error}" if extra_models_error else entry
    if registry_bound is not None:
        models["learninghubRegistryBound"] = registry_bound
    return readiness


def receipt_readiness(
    profile: str = "dev-admin", *, receipt: Any = NOT_QUERIED,
    observed: Any = None, eligible: Any = None, bound: bool = False,
) -> dict[str, Any]:
    """All disabled services are projections of the same receipt version."""
    readiness = bound_readiness(profile) if bound else missing_model_readiness(profile)
    for service in DISABLED_SERVICES:
        set_evidence(readiness, service, observed=observed, eligible=eligible, receipt=receipt)
    if receipt is not MISSING and not bound:
        # Match real API Branch 1 (no MLFLOW_TRACKING_URI) when v2 is refused-in-scope.
        set_forecastops_refusal(
            readiness,
            reason_code="PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
            error="MLFLOW_TRACKING_URI is required for production model execution",
            registry_bound=False,
        )
    return readiness


def bound_readiness(profile: str) -> dict[str, Any]:
    """The runtime reports verified production bindings under ``profile``."""
    readiness = deepcopy(base.disabled_readiness_payload())
    readiness["details"]["releaseProfile"] = missing_model_readiness(profile)["details"][
        "releaseProfile"
    ]
    readiness["details"]["models"]["learninghubRegistryBound"] = True
    return readiness


def gate_blockers(readiness: dict[str, Any], profile: str) -> dict[str, str]:
    return blockers(gate_run(readiness, profile)[1])


def gate_run(readiness: dict[str, Any], profile: str) -> tuple[list[Any], dict[str, Any]]:
    """Run the whole gate; only a missing-model scope reads a refusing registry."""
    if readiness["details"]["models"]["productionBindingsReady"] is True:
        api = base.disabled_routes(**{"anon GET /readiness": base.response(200, readiness)})
    else:
        api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})
    if profile == "dev-admin":
        return run_dev_admin(api=api)[:2]
    cfg = core_ops_config() if profile == "core-ops" else base.disabled_config()
    return base.run_gate(api, cfg=cfg)


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize(
    "branch",
    ["registry-init-failed", "receipt-refused-bound"],
)
@pytest.mark.parametrize(
    "receipt",
    [
        NOT_QUERIED,
        {**NOT_QUERIED, "sourceOrigin": "SIMULATED"},
        # The contract's own spelling of an unbound clock and an unread digest.
        {**NOT_QUERIED, "databaseSnapshot": None, "installerSha256": None},
    ],
    ids=["unknown-origin", "simulated-origin", "unbound-observation"],
)
def test_unqueried_models_pass_where_absent_models_are_in_scope(
    receipt: dict[str, Any], branch: str, profile: str
) -> None:
    readiness = missing_model_readiness(profile)
    for service in DISABLED_SERVICES:
        set_evidence(readiness, service, receipt=receipt)
    if branch == "registry-init-failed":
        set_forecastops_refusal(
            readiness,
            reason_code="PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
            error="MLFLOW_TRACKING_URI is required for production model execution",
            registry_bound=False,
        )
    else:
        refusal = receipt["releaseRefusal"]
        set_forecastops_refusal(
            readiness,
            reason_code=refusal,
            error=(
                "forecastops: model-ready inventory receipt refuses "
                f"production release ({refusal})"
            ),
            registry_bound=True,
        )

    assert gate_blockers(readiness, profile) == {}


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize(
    ("profile", "bound"),
    [("full", False), ("full", True), ("dev-admin", True), ("core-ops", True)],
)
def test_an_unqueried_model_never_supports_a_full_or_bound_release(
    profile: str, bound: bool, service: str
) -> None:
    def readiness() -> dict[str, Any]:
        return bound_readiness(profile) if bound else missing_model_readiness(profile)

    before = gate_blockers(readiness(), profile)
    after = gate_blockers(set_evidence(readiness(), service, receipt=NOT_QUERIED), profile)

    # A single v2 service also contradicts its v1 peers and cannot bind ForecastOps.
    assert after == {
        **before,
        f"runtime:model_capability:{service}": "mlflow",
        "runtime:model_receipt_projection": "mlflow",
        **({"runtime:model_receipt_bindings": "mlflow",
            "runtime:model_capability:forecastops": "mlflow"} if bound else {}),
    }
    if bound:
        assert before == {}


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize(
    ("observed", "eligible", "receipt", "accepted"),
    [
        # Version 1: integers only, and zero is one of them.
        (0, 0, MISSING, True),
        (3, 5, MISSING, True),
        (None, None, MISSING, False),
        (None, 0, MISSING, False),
        (0, None, MISSING, False),
        (MISSING, 0, MISSING, False),
        (0, MISSING, MISSING, False),
        (-1, 0, MISSING, False),
        (1, 0, MISSING, False),
        (6, 5, MISSING, False),
        (False, 0, MISSING, False),
        (0.0, 0, MISSING, False),
        ("0", 0, MISSING, False),
        # Version 2, measured.
        (0, 0, EMPTY, True),
        (3, 5, COMPLETE, True),
        (3, 5, PARTIAL, True),
        (3, 5, {**PARTIAL, "qualityMeasuredRowCount": None}, True),
        (3, 5, {**PARTIAL, "totalRowCount": 5, "qualityMeasuredRowCount": None}, True),
        (3, 5, {**PARTIAL, "installerSha256": None}, False),
        (
            3,
            5,
            {
                **COMPLETE,
                "qualityMeasuredRowCount": 0,
                "blockedReason": "MODEL_READY_QUALITY_UNMEASURED",
                "releaseRefusal": "MODEL_READY_QUALITY_UNMEASURED",
            },
            True,
        ),
        (None, None, COMPLETE, False),
        (None, 5, COMPLETE, False),
        (3, None, COMPLETE, False),
        (6, 5, COMPLETE, False),
        (3, 6, COMPLETE, False),
        (3, 5, {**COMPLETE, "qualityMeasuredRowCount": 4}, False),
        (3, 5, {**COMPLETE, "qualityMeasuredRowCount": 0}, False),
        (3, 5, {**COMPLETE, "totalRowCount": None}, False),
        (3, 5, {**COMPLETE, "qualityMeasuredRowCount": None}, False),
        (3, 5, {**COMPLETE, "installerSha256": None}, False),
        (3, 5, {**COMPLETE, "temporalMax": None}, False),
        (3, 5, {**COMPLETE, "temporalMin": 0}, False),
        (3, 5, {**COMPLETE, "totalRowCount": "5"}, False),
        (3, 5, {**COMPLETE, "qualityMeasuredRowCount": "3"}, False),
        (3, 5, {**COMPLETE, "sourceSnapshotSha256": "snapshot-1"}, False),
        (3, 5, {**COMPLETE, "blockedReason": "MODEL_READY_COLUMNS_MISSING"}, False),
        (3, 5, {**COMPLETE, "releaseRefusal": None}, False),
        (0, 0, {**EMPTY, "sourceSnapshotSha256": "d" * 64}, False),
        # Version 2, not queried: null is the only truthful count.
        (None, None, NOT_QUERIED, True),
        (0, 0, NOT_QUERIED, False),
        (None, 0, NOT_QUERIED, False),
        (0, None, NOT_QUERIED, False),
        (MISSING, None, NOT_QUERIED, False),
        (None, MISSING, NOT_QUERIED, False),
        (MISSING, MISSING, NOT_QUERIED, False),
        (None, None, None, False),
        (None, None, {}, False),
        (None, None, "NOT_QUERIED", False),
        # A present but empty receipt does not fall back to version 1.
        (0, 0, None, False),
        (0, 0, {}, False),
    ],
)
def test_counts_must_be_what_the_receipt_says_they_are(
    observed: Any, eligible: Any, receipt: Any, accepted: bool, service: str
) -> None:
    readiness = set_evidence(
        receipt_readiness(receipt=COMPLETE, observed=3, eligible=5)
        if receipt is not MISSING else missing_model_readiness(),
        service, observed=observed, eligible=eligible, receipt=receipt,
    )

    expected = {} if accepted else {f"runtime:model_capability:{service}": "mlflow"}
    if receipt is not MISSING and not isinstance(receipt, dict):
        expected["runtime:model_receipt_projection"] = "mlflow"
    if receipt == {}:
        expected["runtime:model_receipt_projection"] = "mlflow"
    assert gate_blockers(readiness, "dev-admin") == expected


@pytest.mark.parametrize("profile", ["full", "dev-admin", "core-ops"])
def test_historical_measured_counts_keep_passing_a_bound_release(profile: str) -> None:
    readiness = bound_readiness(profile)
    for service in DISABLED_SERVICES:
        set_evidence(readiness, service, observed=3, eligible=5)

    assert gate_blockers(readiness, profile) == {}


@pytest.mark.parametrize(
    ("profile", "bound"),
    [
        ("full", True),
        ("dev-admin", False),
        ("dev-admin", True),
        ("core-ops", False),
        ("core-ops", True),
    ],
)
@pytest.mark.parametrize("service", DISABLED_SERVICES)
def test_historical_v1_rejects_observed_greater_than_eligible_and_keeps_valid_counts(
    profile: str, bound: bool, service: str
) -> None:
    invalid = bound_readiness(profile) if bound else missing_model_readiness(profile)
    set_evidence(invalid, service, observed=1, eligible=0)
    assert gate_blockers(invalid, profile) == {
        f"runtime:model_capability:{service}": "mlflow"
    }
    for observed, eligible in ((0, 0), (0, 5), (3, 5)):
        valid = bound_readiness(profile) if bound else missing_model_readiness(profile)
        set_evidence(valid, service, observed=observed, eligible=eligible)
        assert gate_blockers(valid, profile) == {}


@pytest.mark.parametrize(
    ("observed", "eligible", "receipt", "accepted"),
    [
        # Legal releaseRefusal precedence across PARTIAL, COMPLETE, and NOT_QUERIED.
        (0, 0, {**EMPTY, "measurementStatus": "PARTIAL", "totalRowCount": None, "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL"}, True),
        (3, 5, {**PARTIAL, "databaseSnapshot": None}, True),
        (3, 5, {**PARTIAL, "qualityMeasuredRowCount": 0, "blockedReason": "MODEL_READY_QUALITY_UNMEASURED"}, True),
        (3, 5, {**PARTIAL, "sourceOrigin": "SIMULATED"}, True),
        (3, 5, {**PARTIAL, "temporalMin": None}, True),
        (3, 5, {**PARTIAL, "temporalMax": None}, True),
        (3, 5, {**PARTIAL, "temporalMin": None, "temporalMax": None}, True),
        (3, 5, {**COMPLETE, "databaseSnapshot": None, "releaseRefusal": "MODEL_READY_OBSERVATION_UNBOUND"}, True),
        (3, 5, {**COMPLETE, "databaseSnapshot": None, "qualityMeasuredRowCount": 0, "blockedReason": "MODEL_READY_QUALITY_UNMEASURED", "releaseRefusal": "MODEL_READY_OBSERVATION_UNBOUND"}, True),
        (3, 5, {**COMPLETE, "sourceOrigin": "SIMULATED", "releaseRefusal": "MODEL_READY_SOURCE_SIMULATED"}, True),
        (3, 5, {**COMPLETE, "sourceOrigin": "SIMULATED", "qualityMeasuredRowCount": 0, "blockedReason": "MODEL_READY_QUALITY_UNMEASURED", "releaseRefusal": "MODEL_READY_QUALITY_UNMEASURED"}, True),
        # Wrong but non-empty releaseRefusal must fail closed.
        (3, 5, {**PARTIAL, "releaseRefusal": "MODEL_READY_SOURCE_UNKNOWN"}, False),
        (3, 5, {**PARTIAL, "databaseSnapshot": None, "releaseRefusal": "MODEL_READY_OBSERVATION_UNBOUND"}, False),
        (3, 5, {**PARTIAL, "qualityMeasuredRowCount": 0, "blockedReason": "MODEL_READY_QUALITY_UNMEASURED", "releaseRefusal": "MODEL_READY_QUALITY_UNMEASURED"}, False),
        (3, 5, {**PARTIAL, "sourceOrigin": "SIMULATED", "releaseRefusal": "MODEL_READY_SOURCE_SIMULATED"}, False),
        (3, 5, {**COMPLETE, "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL"}, False),
        (3, 5, {**COMPLETE, "releaseRefusal": "MODEL_READY_MEASUREMENT_NOT_QUERIED"}, False),
        (3, 5, {**COMPLETE, "releaseRefusal": "MODEL_READY_OBSERVATION_UNBOUND"}, False),
        (3, 5, {**COMPLETE, "releaseRefusal": "MODEL_READY_SOURCE_SIMULATED"}, False),
        (3, 5, {**COMPLETE, "sourceOrigin": "SIMULATED", "releaseRefusal": "MODEL_READY_SOURCE_UNKNOWN"}, False),
        (3, 5, {**COMPLETE, "databaseSnapshot": None, "releaseRefusal": "MODEL_READY_SOURCE_UNKNOWN"}, False),
        (3, 5, {**COMPLETE, "databaseSnapshot": None, "qualityMeasuredRowCount": 0, "blockedReason": "MODEL_READY_QUALITY_UNMEASURED", "releaseRefusal": "MODEL_READY_QUALITY_UNMEASURED"}, False),
        (3, 5, {**COMPLETE, "qualityMeasuredRowCount": 0, "blockedReason": "MODEL_READY_QUALITY_UNMEASURED", "releaseRefusal": "MODEL_READY_SOURCE_UNKNOWN"}, False),
        (3, 5, {**COMPLETE, "releaseRefusal": "SOME_OTHER_REFUSAL"}, False),
        (None, None, {**NOT_QUERIED, "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL"}, False),
        (None, None, {**NOT_QUERIED, "releaseRefusal": "MODEL_READY_OBSERVATION_UNBOUND"}, False),
        (None, None, {**NOT_QUERIED, "releaseRefusal": "MODEL_READY_SOURCE_UNKNOWN"}, False),
    ],
)
def test_receipt_release_refusal_must_match_contract_precedence(
    observed: Any, eligible: Any, receipt: dict[str, Any], accepted: bool
) -> None:
    readiness = set_evidence(
        receipt_readiness(receipt=receipt, observed=observed, eligible=eligible),
        "sitescore",
        observed=observed,
        eligible=eligible,
        receipt=receipt,
    )
    expected = {} if accepted else {
        f"runtime:model_capability:{service}": "mlflow" for service in DISABLED_SERVICES
    }
    assert gate_blockers(readiness, "dev-admin") == expected


@pytest.mark.parametrize(
    ("observed_at", "observed", "eligible", "receipt", "accepted"),
    [
        # Valid UTC dates, exact boundaries, cross-timezone equality, and fractional seconds.
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2025-01-01", "temporalMax": "2025-06-30"}, True),
        ("2026-07-25T00:00:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25", "temporalMax": "2026-07-25"}, True),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25T15:20:00Z", "temporalMax": "2026-07-25T15:20:00+00:00"}, True),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25T23:20:00+08:00", "temporalMax": "2026-07-25T10:20:00-05:00"}, True),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25", "temporalMax": "2026-07-25T08:00:00+08:00"}, True),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25T01:00:00+02:00", "temporalMax": "2026-07-25"}, True),
        ("2026-07-25T15:20:00.500000+00:00", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25T15:20:00.499999Z", "temporalMax": "2026-07-25T15:20:00.500000Z"}, True),
        ("2026-07-25T15:20:00Z", 3, 5, {**PARTIAL, "temporalMin": None, "temporalMax": None}, True),
        ("2026-07-25T15:20:00Z", 3, 5, {**PARTIAL, "temporalMin": "2025-01-01", "temporalMax": None}, True),
        ("2026-07-25T15:20:00Z", 3, 5, {**PARTIAL, "temporalMin": None, "temporalMax": "2026-07-25T23:20:00+08:00"}, True),
        # Unparseable dates.
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "not-a-date"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMax": "2025-02-30"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2025-01-01\n"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": " 2025-01-01"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": ""}, False),
        # Naive timestamps without explicit offset.
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2025-01-01T00:00:00"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMax": "2025-06-30T12:00:00"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2025-01-01 00:00:00"}, False),
        # Reversed periods (same TZ and cross-TZ).
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2025-06-30", "temporalMax": "2025-01-01"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2025-01-01T00:00:01Z", "temporalMax": "2025-01-01T00:00:00Z"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25T10:00:00-05:00", "temporalMax": "2026-07-25T16:00:00+02:00"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-25", "temporalMax": "2026-07-25T01:00:00+02:00"}, False),
        # Exceeding observedAt.
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMax": "2026-07-25T15:20:01Z"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMax": "2026-07-25T15:20:00.000001Z"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMax": "2026-07-25T23:20:01+08:00"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMax": "2026-07-26"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**COMPLETE, "temporalMin": "2026-07-26", "temporalMax": "2026-07-27"}, False),
        # PARTIAL invalid/naive/reversed/post-observedAt single and paired bounds.
        ("2026-07-25T15:20:00Z", 3, 5, {**PARTIAL, "temporalMin": "bad-date", "temporalMax": None}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**PARTIAL, "temporalMin": None, "temporalMax": "2025-06-30T12:00:00"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**PARTIAL, "temporalMin": "2025-06-30", "temporalMax": "2025-01-01"}, False),
        ("2026-07-25T15:20:00Z", 3, 5, {**PARTIAL, "temporalMin": None, "temporalMax": "2026-07-25T15:20:01Z"}, False),
        # Zero rows cannot carry a temporal bound in COMPLETE or PARTIAL.
        ("2026-07-25T15:20:00Z", 0, 0, {**EMPTY, "temporalMin": "2025-01-01"}, False),
        ("2026-07-25T15:20:00Z", 0, 0, {**EMPTY, "temporalMax": "2025-06-30"}, False),
        ("2026-07-25T15:20:00Z", 0, 0, {**EMPTY, "measurementStatus": "PARTIAL", "totalRowCount": None, "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL", "temporalMin": "2025-01-01"}, False),
        ("2026-07-25T15:20:00Z", 0, 0, {**EMPTY, "measurementStatus": "PARTIAL", "totalRowCount": None, "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL", "temporalMax": "2025-06-30"}, False),
        # Invalid observedAt on v2 receipts across all statuses.
        ("not-a-date", None, None, NOT_QUERIED, False),
        ("2026-07-25", None, None, NOT_QUERIED, False),
        ("2026-07-25T15:20:00", 3, 5, PARTIAL, False),
        ("2026-07-25T23:20:00+08:00", 3, 5, COMPLETE, False),
        ("2026-02-30T00:00:00Z", 3, 5, COMPLETE, False),
    ],
)
def test_v2_receipt_temporal_period_and_observed_at_contract(
    observed_at: str, observed: Any, eligible: Any, receipt: dict[str, Any], accepted: bool
) -> None:
    readiness = set_evidence(
        receipt_readiness(
            receipt=NOT_QUERIED if observed is None else EMPTY if observed == 0 else COMPLETE,
            observed=observed, eligible=eligible,
        ),
        "sitescore",
        observed=observed,
        eligible=eligible,
        receipt=receipt,
    )
    for service in DISABLED_SERVICES:
        readiness["details"]["models"]["capabilities"][service]["governedDisabledEvidence"][
            "observedAt"
        ] = observed_at
    expected = {} if accepted else {"runtime:model_capability:sitescore": "mlflow"}
    if observed_at in {
        "not-a-date", "2026-07-25", "2026-07-25T15:20:00",
        "2026-07-25T23:20:00+08:00", "2026-02-30T00:00:00Z",
    }:
        expected = {f"runtime:model_capability:{service}": "mlflow" for service in DISABLED_SERVICES}
    assert gate_blockers(readiness, "dev-admin") == expected


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("status", ["NOT_QUERIED", "COMPLETE"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        *((field, MISSING) for field in NOT_QUERIED),
        ("unexpectedField", None),
        ("receiptSha256", None),
        ("receiptSha256", "A" * 64),
        ("receiptSha256", "a" * 64 + "\n"),
        ("sourceOrigin", "VERIFIED"),
        ("sourceOrigin", None),
        ("sourceOrigin", ["UNKNOWN"]),
        ("databaseSnapshot", "latest"),
        ("databaseSnapshot", ""),
        ("rowScope", "TRAINING_SELECTION"),
        ("installerSha256", "unknown"),
        ("measurementStatus", None),
        ("measurementStatus", "UNKNOWN"),
        ("measurementStatus", "not_queried"),
        ("measurementStatus", ["NOT_QUERIED"]),
        ("blockedReason", "  "),
        ("blockedReason", 7),
        # JSON containers are unhashable and must be refused, not looked up.
        *((field, container) for field in NOT_QUERIED for container in ([], {})),
        ("releaseRefusal", None),
        ("releaseRefusal", ""),
    ],
)
def test_incomplete_or_malformed_receipt_evidence_blocks(
    field: str, value: Any, status: str, service: str
) -> None:
    unread = status == "NOT_QUERIED"
    receipt = {**(NOT_QUERIED if unread else COMPLETE), field: value}
    if value is MISSING:
        del receipt[field]
    readiness = set_evidence(
        receipt_readiness(
            receipt=NOT_QUERIED if unread else COMPLETE,
            observed=None if unread else 3, eligible=None if unread else 5,
        ),
        service,
        observed=None if unread else 3,
        eligible=None if unread else 5,
        receipt=receipt,
    )

    expected = {f"runtime:model_capability:{service}": "mlflow"}
    if field in gate._RECEIPT_SHARED_FIELDS:
        expected["runtime:model_receipt_projection"] = "mlflow"
    assert gate_blockers(readiness, "dev-admin") == expected


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize(
    ("target", "changes"),
    [
        # Measurements beside a claim that nothing was measured.
        ("receipt", {"totalRowCount": 0}),
        ("receipt", {"qualityMeasuredRowCount": 0}),
        ("receipt", {"sourceSnapshotSha256": "d" * 64}),
        ("receipt", {"temporalMin": "2025-01-01"}),
        ("receipt", {"temporalMax": "2025-06-30"}),
        # No reason, or a refusal that belongs to another state.
        ("receipt", {"blockedReason": None}),
        ("receipt", {"releaseRefusal": "MODEL_READY_SOURCE_UNKNOWN"}),
        # Everything the gate already asked of a disabled model still applies.
        ("capability", {"available": True}),
        ("capability", {"available": None}),
        ("capability", {"governedDisabled": False}),
        ("capability", {"reasonCode": None}),
        ("capability", {"reasonCode": "SOME_OTHER_REASON"}),
        ("evidence", {"reasonCode": "SOME_OTHER_REASON"}),
        ("evidence", {"autoSeeded": True}),
        ("evidence", {"activationThreshold": 0}),
        ("evidence", {"activationThreshold": None}),
        ("evidence", {"sourceContract": ""}),
        ("evidence", {"owner": None}),
        ("evidence", {"activationGate": ""}),
        ("evidence", {"observedAt": None}),
        ("evidence", {"inventoryVersion": " "}),
    ],
)
@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
def test_an_unqueried_model_excuses_no_other_fact(
    profile: str, target: str, changes: dict[str, Any], service: str
) -> None:
    readiness = receipt_readiness(profile)
    capability = readiness["details"]["models"]["capabilities"][service]
    evidence = capability["governedDisabledEvidence"]
    {"capability": capability, "evidence": evidence, "receipt": evidence["receiptEvidence"]}[
        target
    ].update(changes)

    expected = {f"runtime:model_capability:{service}": "mlflow"}
    if target == "evidence" and set(changes) & set(gate._RECEIPT_SHARED_EVIDENCE_FIELDS):
        expected["runtime:model_receipt_projection"] = "mlflow"
    assert gate_blockers(readiness, profile) == expected


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize("service,defect", [
    *((service, defect) for service in DISABLED_SERVICES for defect in (
        "missing-version", "coerced-reason", "same-wrong-reason",
    )),
    ("forecastops", "boolean-reason"),
])
def test_receipt_projection_rejects_the_twenty_review_counterexamples(
    profile: str, service: str, defect: str,
) -> None:
    readiness = receipt_readiness(profile)
    capability = readiness["details"]["models"]["capabilities"][service]
    if defect == "boolean-reason":
        capability["reasonCode"] = True
    else:
        evidence = capability["governedDisabledEvidence"]
        if defect == "missing-version":
            evidence["sourceContract"] = evidence["sourceContract"].split("@")[0]
        elif defect == "coerced-reason":
            capability["reasonCode"], evidence["reasonCode"] = 123, "123"
        else:
            capability["reasonCode"] = evidence["reasonCode"] = "SOME_OTHER_REASON"
    assert gate_blockers(readiness, profile) == {f"runtime:model_capability:{service}": "mlflow"}


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("receipt,observed,eligible", [
    (MISSING, 0, 0), (NOT_QUERIED, None, None), (COMPLETE, 3, 5),
])
@pytest.mark.parametrize("defect", [
    "no-relation", "no-version", "blank-relation", "blank-version", "wrong-relation",
    "padded-relation", "swapped-relation",
    "non-string-source", "both-numeric", "reversed-coercion", "both-boolean", "same-wrong-reason",
])
def test_model_projection_does_not_coerce_source_or_governance(
    service: str, receipt: Any, observed: Any, eligible: Any, defect: str,
) -> None:
    readiness = receipt_readiness(receipt=receipt, observed=observed, eligible=eligible)
    models = readiness["details"]["models"]
    capability = models["capabilities"][service]
    evidence = capability["governedDisabledEvidence"]
    relation, _, version = evidence["sourceContract"].partition("@")
    other_service = DISABLED_SERVICES[(DISABLED_SERVICES.index(service) + 1) % len(DISABLED_SERVICES)]
    other_relation = gate._GOVERNED_DISABLED_SOURCES[other_service][0]
    sources = {
        "no-relation": f"@{version}", "no-version": f"{relation}@",
        "blank-relation": f"  @{version}", "blank-version": f"{relation}@  ",
        "wrong-relation": f"model_ready.unknown_view@{version}",
        "padded-relation": f" {relation}@{version}",
        "swapped-relation": f"{other_relation}@{version}",
        "non-string-source": 123,
    }
    reasons = {
        "both-numeric": (123, 123), "reversed-coercion": ("123", 123),
        "both-boolean": (True, True), "same-wrong-reason": ("OTHER", "OTHER"),
    }
    if defect in sources:
        evidence["sourceContract"] = sources[defect]
    else:
        capability["reasonCode"], evidence["reasonCode"] = reasons[defect]
    checks = []
    gate._check_model_capabilities(models, refused_in_scope=True, checks=checks)
    assert {c.name for c in checks if not c.ok} == {f"runtime:model_capability:{service}"}


@pytest.mark.parametrize("profile", ["full", "dev-admin", "core-ops"])
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("defect", ["missing-version", "coerced-reason", "same-wrong-reason"])
def test_historical_bound_models_still_need_complete_source_and_governance(
    profile: str, service: str, defect: str,
) -> None:
    readiness = receipt_readiness(profile, bound=True, receipt=MISSING, observed=0, eligible=0)
    capability = readiness["details"]["models"]["capabilities"][service]
    evidence = capability["governedDisabledEvidence"]
    if defect == "missing-version":
        evidence["sourceContract"] = evidence["sourceContract"].split("@")[0]
    elif defect == "coerced-reason":
        capability["reasonCode"], evidence["reasonCode"] = 123, "123"
    else:
        capability["reasonCode"] = evidence["reasonCode"] = "SOME_OTHER_REASON"
    assert gate_blockers(readiness, profile) == {f"runtime:model_capability:{service}": "mlflow"}


@pytest.mark.parametrize("available,reason", [
    *((False, value) for value in (None, True, False, 0, 123, "", " ", [], {}, ["CODE"])),
    *((True, value) for value in (True, False, 0, "", [], {})),
])
@pytest.mark.parametrize("refused_in_scope", [True, False])
def test_forecastops_requires_a_string_refusal_or_a_null_success_reason(
    available: bool, reason: Any, refused_in_scope: bool,
) -> None:
    models = bound_readiness("full")["details"]["models"]
    models["capabilities"]["forecastops"].update(available=available, reasonCode=reason)
    checks = []
    gate._check_model_capabilities(models, refused_in_scope=refused_in_scope, checks=checks)
    assert {c.name for c in checks if not c.ok} == {"runtime:model_capability:forecastops"}


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("version", ["legacy@import", "v0@beta@2026"])
def test_not_queried_preserves_view_version_with_extra_at_signs(
    service: str, version: str
) -> None:
    relation = gate._GOVERNED_DISABLED_SOURCES[service][0]
    for profile in ("dev-admin", "core-ops"):
        readiness = receipt_readiness(profile)
        set_evidence(readiness, service, receipt=VERSION_MISMATCH)
        evidence = readiness["details"]["models"]["capabilities"][service][
            "governedDisabledEvidence"
        ]
        evidence["sourceContract"] = f"{relation}@{version}"
        assert gate_blockers(readiness, profile) == {}
    for profile, bound in (
        ("full", False),
        ("full", True),
        ("dev-admin", True),
        ("core-ops", True),
    ):
        readiness = receipt_readiness(profile, bound=bound)
        set_evidence(readiness, service, receipt=VERSION_MISMATCH)
        evidence = readiness["details"]["models"]["capabilities"][service][
            "governedDisabledEvidence"
        ]
        evidence["sourceContract"] = f"{relation}@{version}"
        failed = gate_blockers(readiness, profile)
        assert failed[f"runtime:model_capability:{service}"] == "mlflow"


@pytest.mark.parametrize(
    ("service", "donor"),
    [(s, d) for s in DISABLED_SERVICES for d in DISABLED_SERVICES if s != d],
)
@pytest.mark.parametrize(
    ("profile", "bound"),
    [
        ("dev-admin", False),
        ("core-ops", False),
        ("full", False),
        ("dev-admin", True),
        ("core-ops", True),
        ("full", True),
    ],
)
@pytest.mark.parametrize(
    ("receipt", "observed", "eligible"),
    [(MISSING, 0, 0), (NOT_QUERIED, None, None), (COMPLETE, 3, 5)],
)
def test_swapped_service_source_contract_always_blocks(
    service: str,
    donor: str,
    profile: str,
    bound: bool,
    receipt: Any,
    observed: Any,
    eligible: Any,
) -> None:
    readiness = receipt_readiness(
        profile, bound=bound, receipt=receipt, observed=observed, eligible=eligible
    )
    caps = readiness["details"]["models"]["capabilities"]
    caps[service]["governedDisabledEvidence"]["sourceContract"] = caps[donor][
        "governedDisabledEvidence"
    ]["sourceContract"]
    failed = gate_blockers(readiness, profile)
    assert failed[f"runtime:model_capability:{service}"] == "mlflow"


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize(
    ("reason_code", "error_text", "extra_error", "registry_bound", "receipt"),
    [
        (
            "PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
            "MLFLOW_TRACKING_URI is required for production model execution",
            None,
            False,
            NOT_QUERIED,
        ),
        (
            "MODEL_READY_MEASUREMENT_NOT_QUERIED",
            "forecastops: model-ready inventory receipt refuses production release (MODEL_READY_MEASUREMENT_NOT_QUERIED)",
            None,
            True,
            NOT_QUERIED,
        ),
        (
            "MODEL_READY_MEASUREMENT_PARTIAL",
            "forecastops: model-ready inventory receipt refuses production release (MODEL_READY_MEASUREMENT_PARTIAL)",
            LEARNINGHUB_REFUSED,
            False,
            PARTIAL,
        ),
        (
            "MODEL_READY_OBSERVATION_UNBOUND",
            "forecastops: model-ready inventory receipt refuses production release (MODEL_READY_OBSERVATION_UNBOUND)",
            None,
            True,
            {**COMPLETE, "databaseSnapshot": None, "releaseRefusal": "MODEL_READY_OBSERVATION_UNBOUND"},
        ),
        (
            "MODEL_READY_QUALITY_UNMEASURED",
            "forecastops: model-ready inventory receipt refuses production release (MODEL_READY_QUALITY_UNMEASURED)",
            None,
            True,
            {**COMPLETE, "qualityMeasuredRowCount": 0, "blockedReason": "MODEL_READY_QUALITY_UNMEASURED", "releaseRefusal": "MODEL_READY_QUALITY_UNMEASURED"},
        ),
        (
            "MODEL_READY_SOURCE_UNKNOWN",
            "forecastops: model-ready inventory receipt refuses production release (MODEL_READY_SOURCE_UNKNOWN)",
            None,
            True,
            COMPLETE,
        ),
        (
            "MODEL_READY_SOURCE_SIMULATED",
            "forecastops: model-ready inventory receipt refuses production release (MODEL_READY_SOURCE_SIMULATED)",
            None,
            True,
            {**COMPLETE, "sourceOrigin": "SIMULATED", "releaseRefusal": "MODEL_READY_SOURCE_SIMULATED"},
        ),
        (
            "PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
            "MLFLOW_TRACKING_URI is required for production model execution",
            None,
            False,
            MISSING,
        ),
        (
            "PRODUCTION_MODEL_NOT_APPROVED",
            "forecastops: production alias is not approved",
            LEARNINGHUB_REFUSED,
            False,
            MISSING,
        ),
        (
            "PRODUCTION_MODEL_LINEAGE_INCOMPLETE",
            "forecastops: lineage incomplete",
            LEARNINGHUB_REFUSED,
            False,
            MISSING,
        ),
        (
            "PRODUCTION_MODEL_ARTIFACT_UNAVAILABLE",
            "forecastops: artifact unavailable",
            LEARNINGHUB_REFUSED,
            False,
            MISSING,
        ),
        (
            "MLFLOW_TRACKING_URI_REQUIRED",
            "production model runtime is not configured",
            None,
            False,
            MISSING,
        ),
    ],
)
def test_forecastops_accepts_only_consistent_runtime_refusal_projections(
    profile: str,
    reason_code: str,
    error_text: str,
    extra_error: str | None,
    registry_bound: bool,
    receipt: Any,
) -> None:
    observed, eligible = (
        (None, None) if receipt is NOT_QUERIED else (3, 5)
    )
    readiness = receipt_readiness(
        profile, receipt=receipt, observed=observed, eligible=eligible
    )
    set_forecastops_refusal(
        readiness,
        reason_code=reason_code,
        error=error_text,
        extra_models_error=extra_error,
        registry_bound=registry_bound,
    )
    assert gate_blockers(readiness, profile) == {}


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize(
    "case",
    [
        "data-contract-stale-models-error",
        "data-contract-forged-matching-error",
        "arbitrary-reason",
        "binding-not-resolved",
        "legacy-tracking-uri-on-v2",
        "registry-unavailable-while-bound-on-v2",
        "wrong-source-origin-refusal-on-v2",
        "unbound-refusal-with-snapshot-on-v2",
        "v2-refusal-on-v1",
        "mismatched-models-error-reason",
        "mismatched-models-error-text",
        "missing-capability-error",
        "blank-capability-error",
        "non-string-capability-error",
        "duplicate-forecastops-models-error",
        "governed-disabled-true",
        "governed-disabled-evidence-present",
        "available-with-capability-error",
        "available-with-models-error-mention",
    ],
)
def test_forecastops_rejects_contradictory_or_arbitrary_refusals(
    profile: str, case: str
) -> None:
    if case == "v2-refusal-on-v1":
        readiness = receipt_readiness(profile, receipt=MISSING, observed=0, eligible=0)
        set_forecastops_refusal(
            readiness,
            reason_code="MODEL_READY_MEASUREMENT_NOT_QUERIED",
            error="receipt refused",
            registry_bound=False,
        )
    elif case in {"available-with-capability-error", "available-with-models-error-mention"}:
        readiness = receipt_readiness(profile, receipt=MISSING, observed=0, eligible=0)
        fc = readiness["details"]["models"]["capabilities"]["forecastops"]
        fc.update(available=True, reasonCode=None)
        if case == "available-with-capability-error":
            fc["error"] = "stale error"
            readiness["details"]["models"]["error"] = "other: something"
        else:
            fc["error"] = None
            readiness["details"]["models"]["error"] = "forecastops: PRODUCTION_MODEL_REGISTRY_UNAVAILABLE: stale"
    else:
        receipt = (
            COMPLETE
            if case in {"wrong-source-origin-refusal-on-v2", "unbound-refusal-with-snapshot-on-v2"}
            else NOT_QUERIED
        )
        observed, eligible = (3, 5) if receipt is COMPLETE else (None, None)
        readiness = receipt_readiness(
            profile, receipt=receipt, observed=observed, eligible=eligible
        )
        models = readiness["details"]["models"]
        fc = models["capabilities"]["forecastops"]
        if case == "data-contract-stale-models-error":
            fc["reasonCode"] = "DATA_CONTRACT_NOT_MATURE"
        elif case == "data-contract-forged-matching-error":
            set_forecastops_refusal(
                readiness, reason_code="DATA_CONTRACT_NOT_MATURE", error="forged"
            )
        elif case == "arbitrary-reason":
            set_forecastops_refusal(
                readiness, reason_code="SOME_OTHER_REASON", error="forged"
            )
        elif case == "binding-not-resolved":
            set_forecastops_refusal(
                readiness, reason_code="PRODUCTION_BINDING_NOT_RESOLVED", error="forged"
            )
        elif case == "legacy-tracking-uri-on-v2":
            set_forecastops_refusal(
                readiness, reason_code="MLFLOW_TRACKING_URI_REQUIRED", error="legacy"
            )
        elif case == "registry-unavailable-while-bound-on-v2":
            set_forecastops_refusal(
                readiness,
                reason_code="PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
                error="MLFLOW_TRACKING_URI is required for production model execution",
                registry_bound=True,
            )
        elif case == "wrong-source-origin-refusal-on-v2":
            set_forecastops_refusal(
                readiness,
                reason_code="MODEL_READY_SOURCE_SIMULATED",
                error="contradicts UNKNOWN sourceOrigin",
                registry_bound=True,
            )
        elif case == "unbound-refusal-with-snapshot-on-v2":
            set_forecastops_refusal(
                readiness,
                reason_code="MODEL_READY_OBSERVATION_UNBOUND",
                error="contradicts databaseSnapshot",
                registry_bound=True,
            )
        elif case == "mismatched-models-error-reason":
            models["error"] = (
                "forecastops: MODEL_READY_MEASUREMENT_NOT_QUERIED: "
                f"{fc['error']}"
            )
        elif case == "mismatched-models-error-text":
            models["error"] = (
                f"forecastops: {fc['reasonCode']}: different error text"
            )
        elif case == "missing-capability-error":
            fc["error"] = None
        elif case == "blank-capability-error":
            fc["error"] = "   "
        elif case == "non-string-capability-error":
            fc["error"] = 123
        elif case == "duplicate-forecastops-models-error":
            models["error"] = (
                f"{models['error']}; forecastops: MODEL_READY_MEASUREMENT_NOT_QUERIED: dup"
            )
        elif case == "governed-disabled-true":
            fc["governedDisabled"] = True
        elif case == "governed-disabled-evidence-present":
            fc["governedDisabledEvidence"] = {"reasonCode": "DATA_CONTRACT_NOT_MATURE"}
    failed = gate_blockers(readiness, profile)
    assert failed["runtime:model_capability:forecastops"] == "mlflow"


# Every projection the API can truthfully publish while its models are absent,
# and the same projections with several fields falsified together (review v29).
MEASURED = [(PARTIAL, 3, 5), (COMPLETE, 3, 5), (EMPTY, 0, 0)]
RESTRICTED = ["dev-admin", "core-ops"]


def refused_by_receipt(
    profile: str, refusal: str, *, bound: bool, receipt: Any = NOT_QUERIED,
    observed: Any = None, eligible: Any = None,
) -> dict[str, Any]:
    return set_forecastops_refusal(
        receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible),
        reason_code=refusal,
        error=receipt_refusal_error(refusal),
        extra_models_error=None if bound else LEARNINGHUB_REFUSED,
        registry_bound=bound,
    )


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("receipt,observed,eligible", MEASURED)
@pytest.mark.parametrize("version", ["wrong-version-v9", "legacy@import", "{expected}@import", "{expected} "])
def test_a_measurement_of_another_view_version_blocks(
    profile: str, service: str, receipt: Any, observed: Any, eligible: Any, version: str,
) -> None:
    readiness = receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible)
    assert gate_blockers(readiness, profile) == {}
    evidence = readiness["details"]["models"]["capabilities"][service]["governedDisabledEvidence"]
    relation, expected = gate._GOVERNED_DISABLED_SOURCES[service]
    evidence["sourceContract"] = f"{relation}@{version.format(expected=expected)}"
    assert gate_blockers(readiness, profile) == {f"runtime:model_capability:{service}": "mlflow"}


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize(
    ("snapshot", "version_mode", "installer", "reason", "accepted"),
    [
        # PostgreSQL snapshot, expected view version:
        # installerSha256=None ONLY matches MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING.
        ("10:12:10,11", "expected", None, "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", True),
        ("10:12:10,11", "expected", None, "MODEL_READY_RELATION_MISSING", False),
        ("10:12:10,11", "expected", None, "MODEL_READY_COLUMNS_MISSING", False),
        ("10:12:10,11", "expected", None, "MODEL_READY_CONTRACT_BLOCKED", False),
        ("10:12:10,11", "expected", None, "OFF", False),
        ("10:12:10,11", "expected", None, "MODEL_READY_CONTRACT_VERSION_MISMATCH", False),
        # Valid digest retains any non-empty registered blocked_reason verbatim without
        # reverse-inferring a single cause from the reason text.
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_CONTRACT_BLOCKED", True),
        ("10:12:10,11", "expected", "b" * 64, "OFF", True),
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_RELATION_MISSING", True),
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_COLUMNS_MISSING", True),
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", True),
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_CONTRACT_VERSION_MISMATCH", True),
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_CONTRACT_REGISTRY_MISSING", True),
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_CONTRACT_NOT_REGISTERED", True),
        ("10:12:10,11", "expected", "b" * 64, "MODEL_READY_QUALITY_UNMEASURED", True),
        # PostgreSQL snapshot, expected view version without digest: only SHA_MISSING matches.
        ("10:12:10,11", "expected", None, "MODEL_READY_QUALITY_UNMEASURED", False),
        # PostgreSQL snapshot, mismatched view version: VERSION_MISMATCH wins regardless of digest.
        ("10:12:10,11", "legacy@import", "b" * 64, "MODEL_READY_CONTRACT_VERSION_MISMATCH", True),
        ("10:12:10,11", "legacy@import", "b" * 64, "MODEL_READY_CONTRACT_BLOCKED", False),
        ("10:12:10,11", "legacy@import", None, "MODEL_READY_CONTRACT_VERSION_MISMATCH", True),
        ("10:12:10,11", "legacy@import", None, "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", False),
        # Unbound observation: no text reverse-inference when version matches;
        # actual version mismatch still requires VERSION_MISMATCH.
        (None, "expected", None, "MODEL_READY_CONTRACT_BLOCKED", True),
        (None, "expected", None, "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", True),
        (None, "expected", "b" * 64, "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", True),
        (None, "expected", "b" * 64, "MODEL_READY_CONTRACT_VERSION_MISMATCH", True),
        (None, "expected", None, "MODEL_READY_RELATION_MISSING", True),
        (None, "expected", None, "MODEL_READY_COLUMNS_MISSING", True),
        (None, "expected", None, "MODEL_READY_CONTRACT_REGISTRY_MISSING", True),
        (None, "expected", None, "MODEL_READY_CONTRACT_NOT_REGISTERED", True),
        (None, "expected", None, "MODEL_READY_QUALITY_UNMEASURED", True),
        (None, "legacy@import", None, "MODEL_READY_CONTRACT_VERSION_MISMATCH", True),
        (None, "legacy@import", None, "MODEL_READY_CONTRACT_BLOCKED", False),
    ],
)
def test_not_queried_blocked_reason_follows_storage_precedence(
    profile: str,
    service: str,
    snapshot: str | None,
    version_mode: str,
    installer: str | None,
    reason: str,
    accepted: bool,
) -> None:
    base_receipt = {
        **NOT_QUERIED,
        "databaseSnapshot": snapshot,
        "installerSha256": installer,
        "blockedReason": reason,
    }
    readiness = receipt_readiness(
        profile,
        receipt={**NOT_QUERIED, "databaseSnapshot": snapshot},
    )
    set_evidence(readiness, service, observed=None, eligible=None, receipt=base_receipt)
    relation, expected = gate._GOVERNED_DISABLED_SOURCES[service]
    evidence = readiness["details"]["models"]["capabilities"][service]["governedDisabledEvidence"]
    evidence["sourceContract"] = (
        f"{relation}@{expected if version_mode == 'expected' else version_mode}"
    )
    assert gate_blockers(readiness, profile) == (
        {} if accepted else {f"runtime:model_capability:{service}": "mlflow"}
    )


NON_TEXT_REASONS = ([], {}, ["MODEL_READY_CONTRACT_BLOCKED"], {"code": "OFF"}, None, True, 0, "", " ")
SNAPSHOTS = ["10:12:10,11", None]


def unread_with_reason(profile: str, service: str, snapshot: str | None, reason: Any) -> dict[str, Any]:
    """A legal unread projection, then one service's ``blockedReason`` restated."""
    receipt = {**NOT_QUERIED, "databaseSnapshot": snapshot}
    readiness = receipt_readiness(profile, receipt=receipt)
    assert gate_blockers(readiness, profile) == {}
    return set_evidence(readiness, service, receipt={**receipt, "blockedReason": reason})


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("snapshot", SNAPSHOTS)
@pytest.mark.parametrize("reason", NON_TEXT_REASONS, ids=repr)
def test_an_unread_reason_that_is_not_text_is_a_blocker_not_a_crash(
    profile: str, service: str, snapshot: str | None, reason: Any,
) -> None:
    from product_ops.deployment import staging_lifecycle

    readiness = unread_with_reason(profile, service, snapshot, reason)
    expected = {f"runtime:model_capability:{service}": "mlflow"}
    assert gate_blockers(readiness, profile) == expected

    # Staging asks the same functions through its own entry.
    refused = registry_refused()
    checks = staging_lifecycle.staging_model_gate_checks(
        readiness,
        registry_status=refused.status,
        registry_payload=refused.payload,
        expected_profile=profile,
    )
    assert {check.name: check.dependency for check in checks if not check.ok} == expected


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("snapshot", SNAPSHOTS)
@pytest.mark.parametrize("reason", [[], {}], ids=repr)
def test_the_cli_reports_a_container_reason_as_an_mlflow_blocker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    service: str, snapshot: str | None, reason: Any,
) -> None:
    readiness = unread_with_reason("core-ops", service, snapshot, reason)
    evaluate = gate.evaluate_gate

    def offline(config: Any, **kwargs: Any) -> Any:
        clock = base.FakeClock()
        kwargs.update(
            http=base.FakeHttp(api_routes(**{"anon GET /readiness": base.response(200, readiness)})),
            web_http=base.passing_web_http(),
            worker_driver=base.FakeWorkerDriver(),
            correlation_id=base.CORRELATION_ID,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        return evaluate(config, **kwargs)

    monkeypatch.setattr(gate, "evaluate_gate", offline)
    monkeypatch.setenv("ODP_OPERATOR_SMOKE_BEARER_TOKEN", "operator-token-value")
    monkeypatch.setenv(gate.API_TRANSPORT_TOKEN_ENV, base.TRANSPORT_TOKEN)
    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", "disabled")
    monkeypatch.delenv("ODP_PRODUCTION_PROVIDER_IDS", raising=False)
    output = tmp_path / "report.json"

    assert gate.main([
        "--api-url", base.API_URL, "--web-url", base.WEB_URL,
        "--expected-sha", base.EXPECTED_SHA, "--expected-deployment", "dev",
        "--operator-role", "ops_admin", "--release-profile", "core-ops", "--output", str(output),
    ]) == 1

    report = json.loads(output.read_text(encoding="utf-8"))
    assert blockers(report) == {f"runtime:model_capability:{service}": "mlflow"}
    assert report["blocking_dependencies"] == ["mlflow"]
    assert f"runtime:model_capability:{service}" in capsys.readouterr().out


def _case_id(value: Any) -> str:
    """The repr of MISSING holds its address, which differs in every process."""
    return "missing" if value is MISSING else repr(value)


DISABLED_MODELS = tuple(
    gate.REQUIRED_MODEL_BINDINGS[service] for service in DISABLED_SERVICES
)
ALL_REQUIRED_MODELS = ("forecast_revenue_interval", *DISABLED_MODELS)
MALFORMED_ALIASES = (
    MISSING,
    None,
    [None],
    ["challenger", None],
    ["production", None],
    [1],
    ["challenger", 1],
    ["production", 1],
    [True],
    [False],
    [{}],
    [[]],
    "production",
    {"production": "7"},
    7,
    True,
    "",
    {},
    0,
    False,
)


def _registry_item_from_model_version(
    model_name: str,
    aliases: frozenset[Any] = frozenset(),
    *,
    stage: str = "dev",
    version: str = "1",
) -> dict[str, Any]:
    from models.shared_ml.registry import ModelStage, ModelVersion

    return ModelVersion(
        model_name=model_name,
        version=version,
        artifact_uri=f"gs://odp-dev-artifacts/{model_name}/{version}",
        dataset_snapshot_id=f"snapshot-{model_name}-{version}",
        feature_schema_version="3",
        label_version="2",
        metrics={"rmse": 0.21},
        stage=ModelStage(stage),
        aliases=aliases,
    ).to_dict()


def _registry_payload_with_aliases(model: str, aliases: Any) -> dict[str, Any]:
    payload = base.models_payload()
    assert payload["items"][0]["model_name"] == "forecast_revenue_interval"
    if model == "forecast_revenue_interval":
        target = payload["items"][0]
    else:
        target = _registry_item_from_model_version(model)
        payload["items"].append(target)
    if aliases is MISSING:
        target.pop("aliases", None)
    else:
        target["aliases"] = deepcopy(aliases)
    payload["count"] = len(payload["items"])
    return payload


def _bound_profile_blockers(
    profile: str,
    payload: dict[str, Any],
) -> dict[str, str]:
    api = base.disabled_routes(**{
        "anon GET /readiness": base.response(200, bound_readiness(profile)),
        "GET /api/v1/learninghub/models": base.response(200, payload),
    })
    if profile == "dev-admin":
        return blockers(run_dev_admin(api=api)[1])
    cfg = core_ops_config() if profile == "core-ops" else base.disabled_config()
    return blockers(base.run_gate(api, cfg=cfg)[1])


def test_model_version_to_dict_emits_string_alias_arrays() -> None:
    from models.shared_ml.registry import ModelAlias

    assert _registry_item_from_model_version("dealroom_avm")["aliases"] == []
    assert _registry_item_from_model_version(
        "dealroom_avm", frozenset({ModelAlias.CHALLENGER}),
    )["aliases"] == ["challenger"]
    assert _registry_item_from_model_version(
        "forecast_revenue_interval", frozenset({ModelAlias.PRODUCTION}), stage="production",
    )["aliases"] == ["production"]


@pytest.mark.parametrize("profile", ["full", "dev-admin", "core-ops"])
@pytest.mark.parametrize("aliases", [[], ["challenger"]], ids=_case_id)
def test_valid_non_production_alias_arrays_pass_bound_releases(
    profile: str, aliases: list[str],
) -> None:
    from product_ops.deployment import staging_lifecycle

    payload = base.models_payload()
    for model in DISABLED_MODELS:
        item = _registry_item_from_model_version(model)
        item["aliases"] = deepcopy(aliases)
        payload["items"].append(item)
    payload["count"] = len(payload["items"])

    assert _bound_profile_blockers(profile, payload) == {}
    if profile in {"full", "core-ops"}:
        checks = staging_lifecycle.staging_model_gate_checks(
            bound_readiness(profile),
            registry_status=200,
            registry_payload=payload,
            expected_profile=profile,
        )
        assert {check.name: check.dependency for check in checks if not check.ok} == {}


@pytest.mark.parametrize("service", DISABLED_SERVICES)
def test_explicit_production_alias_on_disabled_model_still_blocks_without_malformed_flag(
    service: str,
) -> None:
    payload = _registry_payload_with_aliases(
        gate.REQUIRED_MODEL_BINDINGS[service], ["production"],
    )
    assert _bound_profile_blockers("full", payload) == {
        f"models:{service}:no_fabricated_alias": "mlflow",
    }


@pytest.mark.parametrize("aliases", [[], ["challenger"]], ids=_case_id)
def test_forecastops_without_production_alias_still_blocks_without_malformed_flag(
    aliases: list[str],
) -> None:
    payload = _registry_payload_with_aliases("forecast_revenue_interval", aliases)
    assert _bound_profile_blockers("full", payload) == {
        "models:forecastops:production_alias": "mlflow",
    }


@pytest.mark.parametrize("model", ALL_REQUIRED_MODELS)
@pytest.mark.parametrize("aliases", MALFORMED_ALIASES, ids=_case_id)
def test_registry_aliases_that_are_not_string_lists_block_a_bound_release(
    model: str, aliases: Any,
) -> None:
    from product_ops.deployment import staging_lifecycle

    payload = _registry_payload_with_aliases(model, aliases)
    expected = {
        "models:registry": "mlflow",
        # An alias nobody can read is not the one production alias a release needs.
        **({"models:forecastops:production_alias": "mlflow"}
           if model == "forecast_revenue_interval" else {}),
    }
    assert _bound_profile_blockers("full", payload) == expected
    checks = staging_lifecycle.staging_model_gate_checks(
        bound_readiness("full"),
        registry_status=200,
        registry_payload=payload,
        expected_profile="full",
    )
    assert {check.name: check.dependency for check in checks if not check.ok} == expected


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize("model", ALL_REQUIRED_MODELS)
@pytest.mark.parametrize(
    "aliases", [MISSING, None, [None], ["challenger", None], ["production", 1]], ids=_case_id,
)
def test_malformed_registry_aliases_block_bound_restricted_profiles(
    profile: str, model: str, aliases: Any,
) -> None:
    payload = _registry_payload_with_aliases(model, aliases)
    expected = {
        "models:registry": "mlflow",
        **({"models:forecastops:production_alias": "mlflow"}
           if model == "forecast_revenue_interval" else {}),
    }
    assert _bound_profile_blockers(profile, payload) == expected


def _unreadable_version(shape: str, model: str) -> Any:
    """A production-aliased version of a disabled model that hides its identity."""
    item = _registry_item_from_model_version(model)
    item["aliases"] = ["production"]
    if shape == "wrapped-in-list":
        return [item]
    if shape == "plain-text":
        return json.dumps(item)
    if shape == "null":
        return None
    if shape == "missing-name":
        item.pop("model_name")
        return item
    item["model_name"] = {
        "null-name": None, "empty-name": "", "blank-name": " ", "number-name": 7,
        "list-name": [model], "object-name": {"name": model},
    }[shape]
    return item


@pytest.mark.parametrize("profile", ["full", "dev-admin", "core-ops"])
@pytest.mark.parametrize("model", DISABLED_MODELS)
@pytest.mark.parametrize("shape", [
    "wrapped-in-list", "plain-text", "null", "missing-name", "null-name", "empty-name",
    "blank-name", "number-name", "list-name", "object-name",
])
def test_a_version_that_hides_its_model_blocks_a_bound_release(
    profile: str, model: str, shape: str,
) -> None:
    from product_ops.deployment import staging_lifecycle

    payload = base.models_payload()
    payload["items"].append(_unreadable_version(shape, model))
    payload["count"] = len(payload["items"])

    assert _bound_profile_blockers(profile, payload) == {"models:registry": "mlflow"}
    if profile in {"full", "core-ops"}:
        checks = staging_lifecycle.staging_model_gate_checks(
            bound_readiness(profile),
            registry_status=200,
            registry_payload=payload,
            expected_profile=profile,
        )
        assert {check.name: check.dependency for check in checks if not check.ok} == {
            "models:registry": "mlflow",
        }


@pytest.mark.parametrize("profile", ["full", "dev-admin", "core-ops"])
@pytest.mark.parametrize("count", [MISSING, None, 0, 2, -1, True, 1.0, "1", [1], {}], ids=_case_id)
def test_a_registry_count_that_differs_from_its_versions_blocks_a_bound_release(
    profile: str, count: Any,
) -> None:
    payload = base.models_payload()
    assert payload["count"] == len(payload["items"]) == 1
    assert _bound_profile_blockers(profile, payload) == {}
    if count is MISSING:
        payload.pop("count")
    else:
        payload["count"] = count

    assert _bound_profile_blockers(profile, payload) == {"models:registry": "mlflow"}


@pytest.mark.parametrize("model", DISABLED_MODELS)
@pytest.mark.parametrize(
    "aliases", [MISSING, None, [None], ["challenger", None], []], ids=_case_id,
)
def test_cli_enforces_string_array_aliases_for_full_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    model: str, aliases: Any,
) -> None:
    payload = _registry_payload_with_aliases(model, aliases)
    evaluate = gate.evaluate_gate

    def offline(config: Any, **kwargs: Any) -> Any:
        clock = base.FakeClock()
        kwargs.update(
            http=base.FakeHttp(base.disabled_routes(**{
                "anon GET /readiness": base.response(200, bound_readiness("full")),
                "GET /api/v1/learninghub/models": base.response(200, payload),
            })),
            web_http=base.passing_web_http(),
            worker_driver=base.FakeWorkerDriver(),
            correlation_id=base.CORRELATION_ID,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        return evaluate(config, **kwargs)

    monkeypatch.setattr(gate, "evaluate_gate", offline)
    monkeypatch.setenv("ODP_OPERATOR_SMOKE_BEARER_TOKEN", "operator-token-value")
    monkeypatch.setenv(gate.API_TRANSPORT_TOKEN_ENV, base.TRANSPORT_TOKEN)
    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", "disabled")
    monkeypatch.delenv("ODP_PRODUCTION_PROVIDER_IDS", raising=False)
    output = tmp_path / "report.json"

    exit_code = gate.main([
        "--api-url", base.API_URL, "--web-url", base.WEB_URL,
        "--expected-sha", base.EXPECTED_SHA, "--expected-deployment", "dev",
        "--operator-role", "ops_admin", "--release-profile", "full", "--output", str(output),
    ])
    report = json.loads(output.read_text(encoding="utf-8"))
    if aliases == []:
        assert exit_code == 0
        assert blockers(report) == {}
    else:
        assert exit_code == 1
        assert blockers(report) == {"models:registry": "mlflow"}
        assert report["blocking_dependencies"] == ["mlflow"]
        assert "models:registry" in capsys.readouterr().out


def _restricted_registry_blockers(
    profile: str,
    response: Any,
    *,
    deployment: str = "dev",
) -> dict[str, str]:
    readiness = refused_by_receipt(profile, NOT_QUERIED["releaseRefusal"], bound=True)
    readiness["details"]["deploymentMode"] = deployment
    api = api_routes(
        **{
            "anon GET /readiness": base.response(200, readiness),
            "GET /api/v1/learninghub/models": response,
        }
    )
    if profile == "dev-admin":
        return blockers(run_dev_admin(api=api)[1])
    return blockers(
        base.run_gate(
            api,
            cfg=core_ops_config(deployment),
            web_http=core_ops_web(deployment),
        )[1]
    )


def _unpromoted_dev_payload_with(field: str, value: Any) -> dict[str, Any]:
    item = _registry_item_from_model_version("forecast_revenue_interval", version="3")
    if value is MISSING:
        item.pop(field, None)
    else:
        item[field] = deepcopy(value)
    return {"items": [item], "count": 1}


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize(
    "count", [False, True, 0.0, 1.0, "0", None, MISSING, 1, -1], ids=_case_id,
)
def test_restricted_empty_registry_requires_exact_int_zero_count(
    profile: str, count: Any,
) -> None:
    from product_ops.deployment import staging_lifecycle

    payload: dict[str, Any] = {"items": []}
    if count is not MISSING:
        payload["count"] = count
    expected = {"models:registry_refused": "mlflow"}
    assert _restricted_registry_blockers(profile, base.response(200, payload)) == expected
    if profile == "core-ops":
        checks = staging_lifecycle.staging_model_gate_checks(
            refused_by_receipt(profile, NOT_QUERIED["releaseRefusal"], bound=True),
            registry_status=200,
            registry_payload=payload,
            expected_profile=profile,
        )
        assert {c.name: c.dependency for c in checks if not c.ok} == expected


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("items", [MISSING, None, {}, "[]"], ids=_case_id)
def test_restricted_registry_requires_list_items(profile: str, items: Any) -> None:
    from product_ops.deployment import staging_lifecycle

    payload: dict[str, Any] = {"count": 0}
    if items is not MISSING:
        payload["items"] = items
    expected = {"models:registry_refused": "mlflow"}
    assert _restricted_registry_blockers(profile, base.response(200, payload)) == expected
    if profile == "core-ops":
        checks = staging_lifecycle.staging_model_gate_checks(
            refused_by_receipt(profile, NOT_QUERIED["releaseRefusal"], bound=True),
            registry_status=200,
            registry_payload=payload,
            expected_profile=profile,
        )
        assert {c.name: c.dependency for c in checks if not c.ok} == expected


@pytest.mark.parametrize("profile", RESTRICTED)
def test_restricted_registry_positive_controls_and_staging_boundary(profile: str) -> None:
    from product_ops.deployment import staging_lifecycle

    dev_item = _registry_item_from_model_version("forecast_revenue_interval", version="3")
    dev_listing = {"items": [dev_item], "count": 1}

    assert _restricted_registry_blockers(profile, registry_refused()) == {}
    assert _restricted_registry_blockers(profile, base.response(200, {"items": [], "count": 0})) == {}
    assert _restricted_registry_blockers(profile, base.response(200, dev_listing)) == {}

    if profile == "core-ops":
        readiness = refused_by_receipt(profile, NOT_QUERIED["releaseRefusal"], bound=True)
        for status, payload in (
            (503, registry_refused().payload),
            (200, {"items": [], "count": 0}),
        ):
            checks = staging_lifecycle.staging_model_gate_checks(
                readiness,
                registry_status=status,
                registry_payload=payload,
                expected_profile=profile,
            )
            assert {c.name: c.dependency for c in checks if not c.ok} == {}
        assert _restricted_registry_blockers(
            profile, base.response(200, dev_listing), deployment="staging"
        ) == {"models:registry_refused": "mlflow"}
        staging_checks = staging_lifecycle.staging_model_gate_checks(
            readiness,
            registry_status=200,
            registry_payload=dev_listing,
            expected_profile=profile,
        )
        assert {c.name: c.dependency for c in staging_checks if not c.ok} == {
            "models:registry_refused": "mlflow",
        }


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize(
    "count", [True, False, 1.0, 0.0, "1", None, MISSING, 0, 2], ids=_case_id,
)
def test_dev_unpromoted_registry_requires_exact_int_count(
    profile: str, count: Any,
) -> None:
    item = _registry_item_from_model_version("forecast_revenue_interval", version="3")
    payload: dict[str, Any] = {"items": [item]}
    if count is not MISSING:
        payload["count"] = count
    assert _restricted_registry_blockers(profile, base.response(200, payload)) == {
        "models:registry_refused": "mlflow",
    }


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        *(("model_name", v) for v in (MISSING, None, "", " ", 7, True, [], {})),
        *(
            ("aliases", v)
            for v in (
                MISSING, None, [None], [1], ["production"], ["challenger"],
                "", {}, 0, False, True,
            )
        ),
        *(("approved_by", v) for v in (MISSING, "", "release-officer", False, 0, [], {})),
        *(
            ("approved_at", v)
            for v in (MISSING, "", "2026-11-14T05:00:00+00:00", False, 0, [], {})
        ),
        *(("stage", v) for v in (MISSING, None, "staging", "production", "DEV")),
    ],
    ids=lambda v: _case_id(v),
)
def test_dev_unpromoted_registry_requires_explicit_valid_fields(
    profile: str, field: str, value: Any,
) -> None:
    payload = _unpromoted_dev_payload_with(field, value)
    assert _restricted_registry_blockers(profile, base.response(200, payload)) == {
        "models:registry_refused": "mlflow",
    }


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("item", [None, [], "dev"], ids=_case_id)
def test_dev_unpromoted_registry_rejects_non_mapping_items(
    profile: str, item: Any,
) -> None:
    payload = {"items": [item], "count": 1}
    assert _restricted_registry_blockers(profile, base.response(200, payload)) == {
        "models:registry_refused": "mlflow",
    }


@pytest.mark.parametrize(
    ("response", "accepted"),
    [
        pytest.param(registry_refused(), True, id="refused-503"),
        pytest.param(base.response(200, {"items": [], "count": 0}), True, id="empty-int-0"),
        pytest.param(
            base.response(
                200,
                {
                    "items": [
                        _registry_item_from_model_version("forecast_revenue_interval", version="3")
                    ],
                    "count": 1,
                },
            ),
            True,
            id="unpromoted-dev-int-1",
        ),
        pytest.param(base.response(200, {"items": [], "count": False}), False, id="empty-false"),
        pytest.param(base.response(200, {"items": [], "count": 0.0}), False, id="empty-float-0"),
        pytest.param(
            base.response(
                200,
                {
                    "items": [
                        _registry_item_from_model_version("forecast_revenue_interval", version="3")
                    ],
                    "count": True,
                },
            ),
            False,
            id="unpromoted-count-true",
        ),
        pytest.param(
            base.response(200, _unpromoted_dev_payload_with("model_name", MISSING)),
            False,
            id="unpromoted-missing-model-name",
        ),
        pytest.param(
            base.response(200, _unpromoted_dev_payload_with("aliases", [None])),
            False,
            id="unpromoted-malformed-aliases",
        ),
        pytest.param(
            base.response(200, _unpromoted_dev_payload_with("approved_by", MISSING)),
            False,
            id="unpromoted-missing-approved-by",
        ),
        pytest.param(
            base.response(200, _unpromoted_dev_payload_with("approved_at", MISSING)),
            False,
            id="unpromoted-missing-approved-at",
        ),
    ],
)
def test_cli_enforces_shared_registry_structure_for_restricted_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    response: Any,
    accepted: bool,
) -> None:
    readiness = refused_by_receipt("core-ops", NOT_QUERIED["releaseRefusal"], bound=True)
    evaluate = gate.evaluate_gate

    def offline(config: Any, **kwargs: Any) -> Any:
        clock = base.FakeClock()
        kwargs.update(
            http=base.FakeHttp(
                api_routes(
                    **{
                        "anon GET /readiness": base.response(200, readiness),
                        "GET /api/v1/learninghub/models": response,
                    }
                )
            ),
            web_http=base.passing_web_http(),
            worker_driver=base.FakeWorkerDriver(),
            correlation_id=base.CORRELATION_ID,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        return evaluate(config, **kwargs)

    monkeypatch.setattr(gate, "evaluate_gate", offline)
    monkeypatch.setenv("ODP_OPERATOR_SMOKE_BEARER_TOKEN", "operator-token-value")
    monkeypatch.setenv(gate.API_TRANSPORT_TOKEN_ENV, base.TRANSPORT_TOKEN)
    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", "disabled")
    monkeypatch.delenv("ODP_PRODUCTION_PROVIDER_IDS", raising=False)
    output = tmp_path / "report.json"

    exit_code = gate.main(
        [
            "--api-url", base.API_URL,
            "--web-url", base.WEB_URL,
            "--expected-sha", base.EXPECTED_SHA,
            "--expected-deployment", "dev",
            "--operator-role", "ops_admin",
            "--release-profile", "core-ops",
            "--output", str(output),
        ]
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    if accepted:
        assert exit_code == 0
        assert report["ok"] is True
        assert blockers(report) == {}
    else:
        assert exit_code == 1
        assert report["ok"] is False
        assert blockers(report) == {"models:registry_refused": "mlflow"}
        assert report["blocking_dependencies"] == ["mlflow"]
        assert "models:registry_refused" in capsys.readouterr().out


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize(("measured", "observed", "eligible"), [(PARTIAL, 3, 5), (EMPTY, 0, 0)])
@pytest.mark.parametrize(
    ("snapshot", "installer", "accepted"),
    [
        ("10:12:10,11", "b" * 64, True),
        # PostgreSQL answers MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING instead of counting.
        ("10:12:10,11", None, False),
        (None, "b" * 64, True),
        (None, None, True),
    ],
)
def test_a_postgres_measurement_requires_the_installer_digest(
    profile: str, service: str, measured: dict[str, Any], observed: int, eligible: int,
    snapshot: str | None, installer: str | None, accepted: bool,
) -> None:
    receipt = {
        **measured,
        "measurementStatus": "PARTIAL",
        "totalRowCount": None,
        "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL",
        "databaseSnapshot": snapshot,
    }
    readiness = receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible)
    set_evidence(readiness, service, observed=observed, eligible=eligible,
                 receipt={**receipt, "installerSha256": installer})
    assert gate_blockers(readiness, profile) == (
        {} if accepted else {f"runtime:model_capability:{service}": "mlflow"}
    )


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize(
    ("installer", "reason"),
    [
        (None, "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING"),
        ("b" * 64, "MODEL_READY_RELATION_MISSING"),
        ("b" * 64, "MODEL_READY_COLUMNS_MISSING"),
    ],
)
@pytest.mark.parametrize(
    ("profile", "bound"),
    [("full", False), ("full", True), ("dev-admin", True), ("core-ops", True)],
)
def test_honest_not_queried_storage_reasons_still_block_full_and_bound(
    service: str, installer: str | None, reason: str, profile: str, bound: bool
) -> None:
    receipt = {
        **NOT_QUERIED,
        "databaseSnapshot": "10:12:10,11",
        "installerSha256": installer,
        "blockedReason": reason,
    }
    readiness = bound_readiness(profile) if bound else missing_model_readiness(profile)
    set_evidence(readiness, service, observed=None, eligible=None, receipt=receipt)
    failed = gate_blockers(readiness, profile)
    assert failed[f"runtime:model_capability:{service}"] == "mlflow"
    assert failed["runtime:model_receipt_projection"] == "mlflow"


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("registered,receipt,accepted", [
    ("expected", NOT_QUERIED, True),
    ("legacy@import", VERSION_MISMATCH, True),
    # A matching expected version with a valid digest may carry a registered
    # blocked_reason verbatim, even if it matches a system code.
    ("expected", VERSION_MISMATCH, True),
    # An expected version without an installer digest must report sha-missing.
    ("expected", {**VERSION_MISMATCH, "installerSha256": None}, False),
    # An actual version mismatch must still report MODEL_READY_CONTRACT_VERSION_MISMATCH.
    ("legacy@import", NOT_QUERIED, False),
])
def test_an_unqueried_version_agrees_with_its_blocked_reason(
    profile: str, service: str, registered: str, receipt: Any, accepted: bool,
) -> None:
    readiness = set_evidence(receipt_readiness(profile), service, receipt=receipt)
    evidence = readiness["details"]["models"]["capabilities"][service]["governedDisabledEvidence"]
    relation, expected = gate._GOVERNED_DISABLED_SOURCES[service]
    evidence["sourceContract"] = f"{relation}@{expected if registered == 'expected' else registered}"
    assert gate_blockers(readiness, profile) == (
        {} if accepted else {f"runtime:model_capability:{service}": "mlflow"}
    )


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("receipt,observed,eligible", [
    (NOT_QUERIED, None, None), *MEASURED, (MISSING, 0, 0),
])
@pytest.mark.parametrize("flag", [MISSING, None, 0, 1, 0.0, "", "false", "true", [], {}])
@pytest.mark.parametrize("refusal", ["registry", "receipt"])
def test_an_unknown_registry_binding_is_not_an_unbound_one(
    profile: str, receipt: Any, observed: Any, eligible: Any, flag: Any, refusal: str,
) -> None:
    readiness = receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible)
    if refusal == "receipt" and receipt is not MISSING:
        readiness = refused_by_receipt(
            profile, receipt["releaseRefusal"], bound=True,
            receipt=receipt, observed=observed, eligible=eligible,
        )
    models = readiness["details"]["models"]
    assert gate_blockers(readiness, profile) == {}
    del models["learninghubRegistryBound"]
    if flag is not MISSING:
        models["learninghubRegistryBound"] = flag
    # Version 1 projections from before the API published the flag omit it.
    historical = receipt is MISSING and flag is MISSING
    assert gate_blockers(readiness, profile) == (
        {} if historical else {"runtime:model_registry_binding": "mlflow"}
    )


@pytest.mark.parametrize("profile", ["full", *RESTRICTED])
@pytest.mark.parametrize("flag", [False, None, "true", 1])
def test_verified_bindings_need_a_bound_registry(profile: str, flag: Any) -> None:
    readiness = bound_readiness(profile)
    assert gate_blockers(readiness, profile) == {}
    readiness["details"]["models"]["learninghubRegistryBound"] = flag
    assert gate_blockers(readiness, profile) == {"runtime:model_registry_binding": "mlflow"}


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("bound,registry,accepted", [
    (False, registry_refused(), True),
    (False, base.response(200, {"items": [], "count": 0}), False),
    (True, registry_refused(), True),
    (True, base.response(200, {"items": [], "count": 0}), True),
    (True, base.response(200, base.models_payload()), False),
])
def test_the_stated_binding_decides_what_the_registry_may_answer(
    profile: str, bound: bool, registry: Any, accepted: bool,
) -> None:
    readiness = refused_by_receipt(profile, NOT_QUERIED["releaseRefusal"], bound=bound)
    api = api_routes(**{
        "anon GET /readiness": base.response(200, readiness),
        "GET /api/v1/learninghub/models": registry,
    })
    report = (
        run_dev_admin(api=api)[1] if profile == "dev-admin"
        else base.run_gate(api, cfg=core_ops_config())[1]
    )
    assert blockers(report) == ({} if accepted else {"models:registry_refused": "mlflow"})


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("receipt,observed,eligible", [(NOT_QUERIED, None, None), (MISSING, 0, 0)])
@pytest.mark.parametrize("error", REGISTRY_INIT_ERRORS)
def test_a_registry_that_never_started_reports_one_error_and_no_binding(
    profile: str, receipt: Any, observed: Any, eligible: Any, error: str,
) -> None:
    def blocked(**changes: Any) -> dict[str, str]:
        values = {"reason_code": REGISTRY_UNAVAILABLE, "error": error, "registry_bound": False}
        return gate_blockers(set_forecastops_refusal(
            receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible),
            **{**values, **changes},
        ), profile)

    failed = {"runtime:model_capability:forecastops": "mlflow"}
    assert blocked() == {}
    assert blocked(registry_bound=True) == failed
    # Learning Hub is only tried after a registry client exists.
    assert blocked(extra_models_error=LEARNINGHUB_REFUSED) == failed
    assert blocked(reason_code="PRODUCTION_MODEL_NOT_APPROVED") == failed
    assert blocked(reason_code="MODEL_READY_MEASUREMENT_NOT_QUERIED") == failed


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("receipt,observed,eligible", [(NOT_QUERIED, None, None), *MEASURED])
@pytest.mark.parametrize("error", [
    receipt_refusal_error("MODEL_READY_SOURCE_SIMULATED"),
    receipt_refusal_error("MODEL_READY_OBSERVATION_UNBOUND"),
    "avm" + receipt_refusal_error("{refusal}").removeprefix("forecastops"),
    receipt_refusal_error("{refusal}") + " ",
    "MODEL_READY_SOURCE_UNKNOWN",
    "forecast_revenue_interval: configured MLflow registry has no production alias",
    *REGISTRY_INIT_ERRORS,
])
def test_a_receipt_refusal_cannot_carry_another_diagnosis(
    profile: str, bound: bool, receipt: Any, observed: Any, eligible: Any, error: str,
) -> None:
    refusal = receipt["releaseRefusal"]
    readiness = refused_by_receipt(
        profile, refusal, bound=bound, receipt=receipt, observed=observed, eligible=eligible
    )
    assert gate_blockers(readiness, profile) == {}
    set_forecastops_refusal(
        readiness, reason_code=refusal, error=error.replace("{refusal}", refusal),
        extra_models_error=None if bound else LEARNINGHUB_REFUSED,
    )
    assert gate_blockers(readiness, profile) == {"runtime:model_capability:forecastops": "mlflow"}


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("receipt,observed,eligible", [(NOT_QUERIED, None, None), (COMPLETE, 3, 5)])
@pytest.mark.parametrize("bound,extra", [
    (True, LEARNINGHUB_REFUSED),
    (False, None),
    (False, "LEARNINGHUB_PRODUCTION_BINDING_REQUIRED: "),
    (False, "unexplained"),
    (False, f"{LEARNINGHUB_REFUSED}; forecastops: {REGISTRY_UNAVAILABLE}: again"),
    (False, f"{LEARNINGHUB_REFUSED}; avm: AVM_PRODUCTION_EXECUTION_UNAVAILABLE: stale"),
])
def test_the_learning_hub_error_agrees_with_the_stated_binding(
    profile: str, receipt: Any, observed: Any, eligible: Any, bound: bool, extra: str | None,
) -> None:
    refusal = receipt["releaseRefusal"]
    readiness = set_forecastops_refusal(
        receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible),
        reason_code=refusal, error=receipt_refusal_error(refusal),
        extra_models_error=extra, registry_bound=bound,
    )
    assert gate_blockers(readiness, profile) == {"runtime:model_capability:forecastops": "mlflow"}


@pytest.mark.parametrize("profile", RESTRICTED)
def test_a_version_1_runtime_never_reports_a_receipt_refusal(profile: str) -> None:
    for reason in ("PRODUCTION_MODEL_NOT_APPROVED", "MLFLOW_TRACKING_URI_REQUIRED"):
        readiness = set_forecastops_refusal(
            receipt_readiness(profile, receipt=MISSING, observed=0, eligible=0),
            reason_code=reason,
            error=receipt_refusal_error("MODEL_READY_SOURCE_UNKNOWN"),
            registry_bound=(reason != "MLFLOW_TRACKING_URI_REQUIRED"),
        )
        assert gate_blockers(readiness, profile) == {
            "runtime:model_capability:forecastops": "mlflow"
        }


@pytest.mark.parametrize("profile", RESTRICTED)
def test_a_resolved_model_is_unverified_only_while_learning_hub_is_refused(profile: str) -> None:
    readiness = receipt_readiness(profile, receipt=MISSING, observed=0, eligible=0)
    models = readiness["details"]["models"]
    models["capabilities"]["forecastops"].update(available=True, reasonCode=None, error=None)
    models["error"] = LEARNINGHUB_REFUSED
    assert gate_blockers(readiness, profile) == {}
    failed = {"runtime:model_capability:forecastops": "mlflow"}
    models["learninghubRegistryBound"] = True
    assert gate_blockers(readiness, profile) == failed
    del models["learninghubRegistryBound"]
    assert gate_blockers(readiness, profile) == failed


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("states", list(itertools.permutations(("NOT_QUERIED", "PARTIAL", "COMPLETE"))))
def test_mixed_measurements_pass_and_each_service_keeps_its_own_version(
    profile: str, bound: bool, states: tuple[str, ...],
) -> None:
    by_status = {"NOT_QUERIED": NOT_QUERIED, "PARTIAL": PARTIAL, "COMPLETE": COMPLETE}
    readiness = refused_by_receipt(profile, "MODEL_READY_MEASUREMENT_PARTIAL", bound=bound)
    for service, status in zip(DISABLED_SERVICES, states, strict=True):
        counts = {} if status == "NOT_QUERIED" else {"observed": 3, "eligible": 5}
        set_evidence(readiness, service, receipt=by_status[status], **counts)
    assert gate_blockers(readiness, profile) == {}
    for service in DISABLED_SERVICES:
        tampered = deepcopy(readiness)
        evidence = tampered["details"]["models"]["capabilities"][service]["governedDisabledEvidence"]
        evidence["sourceContract"] = f"{gate._GOVERNED_DISABLED_SOURCES[service][0]}@legacy@import"
        assert gate_blockers(tampered, profile) == {f"runtime:model_capability:{service}": "mlflow"}


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize("receipt,observed,eligible", [
    (MISSING, 0, 0), (NOT_QUERIED, None, None), (COMPLETE, 3, 5),
])
def test_projection_checks_match_the_production_contract(
    profile: str, receipt: Any, observed: Any, eligible: Any,
) -> None:
    from models.model_ready.contracts import MODEL_SPECS
    from models.shared_ml.production_contracts import PRODUCTION_MODEL_CONTRACTS

    readiness = receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible)
    capabilities = readiness["details"]["models"]["capabilities"]
    for service in DISABLED_SERVICES:
        contract = PRODUCTION_MODEL_CONTRACTS[service]
        evidence = capabilities[service]["governedDisabledEvidence"]
        assert capabilities[service]["reasonCode"] == evidence["reasonCode"] == (
            contract.unavailable_reason
        ) == "DATA_CONTRACT_NOT_MATURE"
        assert evidence["sourceContract"] == contract.governed_disabled_binding.source_contract
        assert gate._GOVERNED_DISABLED_SOURCES[service] == (
            MODEL_SPECS[service].relation, MODEL_SPECS[service].expected_view_version
        ) == tuple(contract.governed_disabled_binding.source_contract.split("@", 1))
    # Mutating only reasonCode while leaving models.error stale must fail closed.
    capabilities["forecastops"]["reasonCode"] = "PRODUCTION_MODEL_REGISTRY_UNAVAILABLE"
    if receipt is MISSING:
        assert gate_blockers(readiness, profile) == {
            "runtime:model_capability:forecastops": "mlflow"
        }
    else:
        assert gate_blockers(readiness, profile) == {}
    # Syncing reasonCode, error, and models.error passes.
    set_forecastops_refusal(
        readiness,
        reason_code="PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
        error="MLFLOW_TRACKING_URI is required for production model execution",
        registry_bound=False,
    )
    assert gate_blockers(readiness, profile) == {}


@pytest.mark.parametrize(
    "model_name", ["dealroom_avm", "heatzone_priority", "sitescore_propensity"]
)
def test_an_alias_for_an_unqueried_model_blocks(model_name: str) -> None:
    """Neither registry branch lets a disabled model appear released."""
    listing = base.models_payload()
    listing["items"].append(
        {**deepcopy(listing["items"][0]), "model_name": model_name, "version": "1"}
    )
    listing["count"] = 2
    registry = {"GET /api/v1/learninghub/models": base.response(200, listing)}
    refused = receipt_readiness()
    bound = receipt_readiness("full", bound=True)
    set_forecastops_refusal(
        refused,
        reason_code="MODEL_READY_MEASUREMENT_NOT_QUERIED",
        error=(
            "forecastops: model-ready inventory receipt refuses production "
            "release (MODEL_READY_MEASUREMENT_NOT_QUERIED)"
        ),
        registry_bound=True,
    )
    service = next(k for k, v in gate.REQUIRED_MODEL_BINDINGS.items() if v == model_name)
    for readiness in (refused, bound):
        set_evidence(readiness, service, receipt=NOT_QUERIED)

    _, report, _ = run_dev_admin(
        api=api_routes(**{"anon GET /readiness": base.response(200, refused), **registry})
    )
    assert blockers(report) == {"models:registry_refused": "mlflow"}
    _, report = base.run_gate(
        base.disabled_routes(**{"anon GET /readiness": base.response(200, bound), **registry}),
        cfg=base.disabled_config(),
    )
    assert blockers(report) == {
        **{f"runtime:model_capability:{disabled}": "mlflow" for disabled in DISABLED_SERVICES},
        "runtime:model_capability:forecastops": "mlflow",
        "runtime:model_receipt_bindings": "mlflow",
        f"models:{service}:no_fabricated_alias": "mlflow",
    }


# ---------------------------------------------------------------------------
# The runtime the gate reads: real API composition, no fixture
# ---------------------------------------------------------------------------


def _real_readiness(monkeypatch: pytest.MonkeyPatch, **env: str) -> tuple[int, dict[str, Any]]:
    from fastapi.testclient import TestClient

    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA", raising=False)
    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import _memory_bundle

    for name in (
        "MLFLOW_TRACKING_URI",
        "ODP_PRODUCTION_PROVIDER_IDS",
        "ODP_RELEASE_PROFILE",
        "ODP_DEPLOY_ENV",
        "ODAY_ENV",
        "ODP_ENV",
        "ODP_PRODUCT_MODE",
        "ODP_EXTERNAL_PROVIDER_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    app = create_app(persistence=_memory_bundle())
    response = TestClient(app).get("/readiness")
    return response.status_code, response.json()


def test_the_real_runtime_reports_missing_models_the_way_dev_admin_requires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boot the real API with no MLflow binding under the dev-admin profile.

    The model and profile blocks the gate judges are the ones the deployed
    composition emits, so this is what proves the truthful architecture is
    reused rather than re-described: the same runtime satisfies the dev-admin
    limitation checks and fails the full binding check.
    """

    _, body = _real_readiness(
        monkeypatch,
        ODP_REQUIRE_LIVE_DATA="true",
        ODP_DEPLOY_ENV="dev",
        ODP_EXTERNAL_PROVIDER_MODE="disabled",
        ODP_RELEASE_PROFILE="dev-admin",
    )
    details = body["details"]
    assert details["releaseProfile"] == {
        "name": "dev-admin",
        "valid": True,
        "modelReadinessClaimed": False,
        "error": None,
    }

    models = details["models"]
    limitation: list[Any] = []
    gate._check_model_limitation(models, checks=limitation)
    gate._check_model_capabilities(models, refused_in_scope=True, checks=limitation)
    assert all(check.ok for check in limitation), [c for c in limitation if not c.ok]
    assert models["capabilities"]["forecastops"]["available"] is False

    strict: list[Any] = []
    gate._check_model_bindings(models, checks=strict)
    gate._check_model_capabilities(models, refused_in_scope=False, checks=strict)
    assert {c.name for c in strict if not c.ok} >= {
        "runtime:model_bindings",
        "runtime:model_capability:forecastops",
    }


@pytest.mark.parametrize(("case", "uri", "bound"), [
    ("registry-unconfigured", None, False),
    ("registry-identity-invalid", "https://mlflow.example.run.app", False),
    ("registry-client-failed", "https://mlflow.example.test", False),
    ("no-alias", "https://mlflow.example.test", True),
    ("no-alias-and-learning-hub-refused", "http://127.0.0.1:5000", False),
])
def test_the_gate_accepts_every_registry_failure_the_real_runtime_reports(
    monkeypatch: pytest.MonkeyPatch, case: str, uri: str | None, bound: bool,
) -> None:
    """Bind the pinned diagnoses to the API; no case opens a connection."""
    import mlflow.tracking

    from apps.api.oday_api import main as api_main
    from modules.learninghub.runtime import LearningHubRuntimeConfigurationError

    client = Mock(name="mlflow_client")
    client.get_model_version_by_alias.side_effect = RuntimeError("no alias")
    factory = Mock(return_value=client)
    if case == "registry-client-failed":
        factory.side_effect = RuntimeError("client refused")
    monkeypatch.setattr(mlflow.tracking, "MlflowClient", factory)
    monkeypatch.setattr(
        api_main, "configure_cloud_run_mlflow_auth",
        Mock(side_effect=LearningHubRuntimeConfigurationError("no identity")), raising=False,
    )
    _, body = _real_readiness(
        monkeypatch,
        **({"MLFLOW_TRACKING_URI": uri} if uri else {}),
        ODP_REQUIRE_LIVE_DATA="true",
        ODP_DEPLOY_ENV="dev",
        ODP_EXTERNAL_PROVIDER_MODE="disabled",
        ODP_RELEASE_PROFILE="core-ops",
    )
    models = body["details"]["models"]
    forecastops = models["capabilities"]["forecastops"]
    assert models["learninghubRegistryBound"] is bound
    assert forecastops["reasonCode"] == REGISTRY_UNAVAILABLE
    started = case.startswith("no-alias")
    assert (forecastops["error"] in gate._REGISTRY_INIT_ERRORS) is not started
    assert (gate._LEARNINGHUB_BINDING_ERROR in models["error"]) is (started and not bound)
    for profile in RESTRICTED:
        readiness = missing_model_readiness(profile)
        readiness["details"]["models"] = deepcopy(models)
        assert gate_blockers(readiness, profile) == {}
        readiness["details"]["models"]["learninghubRegistryBound"] = not bound
        assert gate_blockers(readiness, profile) == {
            "runtime:model_capability:forecastops": "mlflow"
        }


@pytest.mark.parametrize("profile,bound", [
    ("dev-admin", False), ("core-ops", False), ("full", False),
    ("dev-admin", True), ("core-ops", True), ("full", True),
])
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("receipt,observed,eligible", [(NOT_QUERIED, None, None), (COMPLETE, 3, 5)])
@pytest.mark.parametrize("target,field,value", [
    ("receipt", "receiptSha256", "e" * 64),
    ("receipt", "sourceOrigin", "SIMULATED"),
    ("receipt", "databaseSnapshot", "20:22:20,21"),
    ("receipt", "rowScope", "TRAINING_SELECTION"),
    ("receipt", "receiptSha256", MISSING),
    ("receipt", "sourceOrigin", MISSING),
    ("receipt", "databaseSnapshot", MISSING),
    ("receipt", "rowScope", MISSING),
    ("evidence", "observedAt", "2026-07-26T15:20:00Z"),
    ("evidence", "observedAt", MISSING),
    ("evidence", "inventoryVersion", MISSING),
    ("evidence", "autoSeeded", MISSING),
    ("evidence", "inventoryVersion", "another-inventory"),
    ("evidence", "autoSeeded", True),
    ("evidence", "receiptEvidence", MISSING),
    ("evidence", "receiptEvidence", None),
])
def test_one_receipt_cannot_drift_or_downgrade_one_service(
    profile: str, bound: bool, service: str, receipt: Any, observed: Any, eligible: Any,
    target: str, field: str, value: Any,
) -> None:
    readiness = receipt_readiness(profile, bound=bound, receipt=receipt,
                                  observed=observed, eligible=eligible)
    evidence = readiness["details"]["models"]["capabilities"][service]["governedDisabledEvidence"]
    changed = evidence["receiptEvidence"] if target == "receipt" else evidence
    if value is MISSING:
        del changed[field]
    else:
        changed[field] = value
    if field == "receiptEvidence":
        # The review counterexample: nulls changed to zeros must not look like v1.
        evidence.update(observedCount=0, eligibleCount=0)
    if field == "sourceOrigin" and value == "SIMULATED" and observed is not None:
        changed["releaseRefusal"] = "MODEL_READY_SOURCE_SIMULATED"
    assert gate_blockers(readiness, profile)["runtime:model_receipt_projection"] == "mlflow"


@pytest.mark.parametrize("profile", ["full", "dev-admin", "core-ops"])
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("receipt,observed,eligible", [
    (NOT_QUERIED, None, None), (PARTIAL, 3, 5), (COMPLETE, 3, 5),
])
def test_v2_cannot_claim_forecastops_available_or_production_bindings(
    profile: str, bound: bool, receipt: Any, observed: Any, eligible: Any,
) -> None:
    readiness = receipt_readiness(profile, bound=bound, receipt=receipt,
                                  observed=observed, eligible=eligible)
    readiness["details"]["models"]["capabilities"]["forecastops"].update(
        available=True, reasonCode=None,
    )
    failed = gate_blockers(readiness, profile)
    assert failed["runtime:model_capability:forecastops"] == "mlflow"
    assert ("runtime:model_receipt_bindings" in failed) is bound


@pytest.mark.parametrize("profile", ["dev-admin", "core-ops"])
@pytest.mark.parametrize("receipt,observed,eligible", [(EMPTY, 0, 0), (PARTIAL, 3, 5), (COMPLETE, 3, 5)])
def test_measured_v2_reports_truthful_limitation_without_claiming_release(
    profile: str, receipt: Any, observed: Any, eligible: Any,
) -> None:
    readiness = receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible)
    assert gate_blockers(readiness, profile) == {}
    full = deepcopy(readiness)
    full["details"]["releaseProfile"] = missing_model_readiness("full")["details"]["releaseProfile"]
    assert gate_blockers(full, "full")["runtime:model_bindings"] == "mlflow"


@pytest.mark.parametrize("profile", ["full", "dev-admin", "core-ops"])
@pytest.mark.parametrize("observed,eligible", [(0, 0), (3, 5)])
def test_complete_historical_projection_still_binds(profile: str, observed: int, eligible: int) -> None:
    assert gate_blockers(receipt_readiness(profile, bound=True, receipt=MISSING,
                                          observed=observed, eligible=eligible), profile) == {}


def test_common_receipt_fields_do_not_include_service_measurements_or_policy() -> None:
    readiness = receipt_readiness(receipt=COMPLETE, observed=3, eligible=5)
    set_evidence(readiness, "avm", receipt=NOT_QUERIED)
    set_evidence(readiness, "heatzone", observed=0, eligible=0, receipt={
        **EMPTY, "measurementStatus": "PARTIAL", "totalRowCount": None,
        "releaseRefusal": "MODEL_READY_MEASUREMENT_PARTIAL",
    })
    assert gate_blockers(readiness, "dev-admin") == {}


#: A value no fixture contains. Wherever it shows up, a refused value was repeated.
MARKER = "UNVALIDATED-RECEIPT-VALUE-7f3a"
MARKED_VALUES = [
    pytest.param({MARKER: MARKER}, id="object"),
    pytest.param([MARKER, {"nested": MARKER}], id="array"),
    pytest.param(MARKER, id="string"),
]
RECEIPT_DIAGNOSTIC_FIELDS = ["observedCount", "eligibleCount", "measurementStatus"]


def _set_receipt_field(readiness: dict[str, Any], service: str, field: str, value: Any) -> None:
    capability = readiness["details"]["models"]["capabilities"][service]
    evidence = capability["governedDisabledEvidence"]
    target = evidence["receiptEvidence"] if field == "measurementStatus" else evidence
    if value is MISSING:
        del target[field]
    else:
        target[field] = deepcopy(value)


def _capability_diagnosis(checks: list[Any], service: str) -> dict[str, str]:
    [detail] = [c.detail for c in checks if c.name == f"runtime:model_capability:{service}"]
    return dict(part.split("=", 1) for part in detail.split())


@pytest.mark.parametrize(("profile", "bound"), [
    ("dev-admin", False), ("core-ops", False), ("full", False),
    ("dev-admin", True), ("core-ops", True), ("full", True),
])
@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("receipt,observed,eligible", [
    pytest.param(NOT_QUERIED, None, None, id="not-queried"),
    pytest.param(COMPLETE, 3, 5, id="complete"),
])
@pytest.mark.parametrize("field", RECEIPT_DIAGNOSTIC_FIELDS)
@pytest.mark.parametrize("value", MARKED_VALUES)
def test_a_refused_receipt_value_is_never_repeated_in_any_output(
    profile: str, bound: bool, service: str, receipt: Any, observed: Any, eligible: Any,
    field: str, value: Any,
) -> None:
    from product_ops.deployment.staging_lifecycle import staging_model_gate_checks

    readiness = receipt_readiness(profile, bound=bound, receipt=receipt,
                                  observed=observed, eligible=eligible)
    _set_receipt_field(readiness, service, field, value)
    checks, report = gate_run(readiness, profile)
    registry = (200, base.models_payload()) if bound else (503, registry_refused().payload)
    staging = staging_model_gate_checks(
        readiness, registry_status=registry[0], registry_payload=registry[1],
        expected_profile=profile,
    )

    name = f"runtime:model_capability:{service}"
    assert report["ok"] is False
    assert blockers(report)[name] == "mlflow"
    assert name in {check.name for check in staging if not check.ok}
    for produced in (checks, staging):
        assert _capability_diagnosis(produced, service)[field] == "invalid"
        assert MARKER not in repr(produced)
    # Compared as text, so a marker used as a key or inside a list counts too.
    assert MARKER not in json.dumps(report["checks"])
    assert MARKER not in json.dumps(report["blockers"])
    assert MARKER not in json.dumps(report, default=repr)


@pytest.mark.parametrize("service", DISABLED_SERVICES)
@pytest.mark.parametrize("field", RECEIPT_DIAGNOSTIC_FIELDS)
@pytest.mark.parametrize("value,label", [
    pytest.param(MISSING, "missing", id="missing"), pytest.param(None, "null", id="null"),
    (True, "invalid"), (False, "invalid"), (-1, "invalid"), (3.0, "invalid"),
    ("", "invalid"), ("3", "invalid"), ("null", "invalid"), ("complete", "invalid"),
    ([], "invalid"), ({}, "invalid"),
])
def test_a_refused_receipt_value_is_named_by_a_fixed_word(
    service: str, field: str, value: Any, label: str,
) -> None:
    readiness = receipt_readiness(receipt=COMPLETE, observed=3, eligible=5)
    _set_receipt_field(readiness, service, field, value)
    checks, report = gate_run(readiness, "dev-admin")
    assert blockers(report) == {f"runtime:model_capability:{service}": "mlflow"}
    expected = {"observedCount": "3", "eligibleCount": "5", "measurementStatus": "COMPLETE"}
    diagnosis = _capability_diagnosis(checks, service)
    assert {key: diagnosis[key] for key in expected} == {**expected, field: label}


@pytest.mark.parametrize("profile", RESTRICTED)
@pytest.mark.parametrize("receipt,observed,eligible,labels", [
    pytest.param(NOT_QUERIED, None, None, ("null", "null", "NOT_QUERIED"), id="not-queried"),
    pytest.param(PARTIAL, 3, 5, ("3", "5", "PARTIAL"), id="partial"),
    pytest.param(COMPLETE, 3, 5, ("3", "5", "COMPLETE"), id="complete"),
    pytest.param(EMPTY, 0, 0, ("0", "0", "COMPLETE"), id="measured-zero"),
    pytest.param(MISSING, 0, 0, ("0", "0", "missing"), id="v1-zero"),
    pytest.param(MISSING, 3, 5, ("3", "5", "missing"), id="v1-measured"),
])
def test_accepted_receipt_values_stay_readable(
    profile: str, receipt: Any, observed: Any, eligible: Any, labels: tuple[str, ...],
) -> None:
    checks, report = gate_run(
        receipt_readiness(profile, receipt=receipt, observed=observed, eligible=eligible), profile
    )
    assert blockers(report) == {}
    for service in DISABLED_SERVICES:
        diagnosis = _capability_diagnosis(checks, service)
        assert tuple(diagnosis[field] for field in RECEIPT_DIAGNOSTIC_FIELDS) == labels


@pytest.mark.parametrize(("profile", "bound"), [
    ("dev-admin", False), ("core-ops", False), ("dev-admin", True), ("full", True),
])
@pytest.mark.parametrize("value", MARKED_VALUES)
def test_a_refused_registry_flag_is_never_repeated_in_any_output(
    profile: str, bound: bool, value: Any,
) -> None:
    readiness = bound_readiness(profile) if bound else missing_model_readiness(profile)
    readiness["details"]["models"]["learninghubRegistryBound"] = deepcopy(value)
    checks, report = gate_run(readiness, profile)
    assert "runtime:model_registry_binding" in blockers(report)
    [detail] = [c.detail for c in checks if c.name == "runtime:model_registry_binding"]
    assert detail == f"learninghubRegistryBound=invalid productionBindingsReady={bound}"
    assert MARKER not in repr(checks)
    assert MARKER not in json.dumps(report, default=repr)


def _runtime_emits_version_2() -> bool:
    from models.shared_ml import model_ready_receipt

    return getattr(model_ready_receipt, "RECEIPT_SCHEMA_VERSION", 1) == 2


def _version_2_receipt(
    states: dict[str, str],
    *,
    simulated: bool,
    bound: bool = False,
    measured: bool = False,
    quality_zero: bool = False,
    contract_version_override: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The real generator and contract over SIMULATED inventories."""
    from contextlib import nullcontext
    from dataclasses import replace
    from datetime import UTC, datetime

    from models.model_ready.storage import (
        InventoryObservation,
        ModelReadyInventory,
        PostgresModelReadySource,
    )
    from product_ops.modeling.model_ready_receipt import build_receipt

    observed_at = datetime(2026, 1, 1, tzinfo=UTC)

    def inventory(spec: Any) -> Any:
        base_inv = ModelReadyInventory(
            model_key=spec.key,
            relation=spec.relation,
            contract_registry_exists=True,
            contract_version=spec.expected_view_version,
            contract_trainable=True,
            blocked_reason="MODEL_READY_QUALITY_UNMEASURED" if (measured and quality_zero) else None,
            relation_exists=True,
            available_columns=spec.required_columns,
            missing_columns=(),
            eligible_row_count=5 if measured else 0,
            labeled_row_count=3 if measured else 0,
            temporal_min="2025-12-31T23:00:00+02:00" if measured else None,
            temporal_max="2026-01-01T08:00:00+08:00" if measured else None,
            source_snapshot_count=1 if measured else 0,
            total_row_count=5 if measured else 0,
            ineligible_row_count=0,
            unknown_eligibility_row_count=0,
            eligible_unlabeled_row_count=2 if measured else 0,
            quality_measured_row_count=(0 if quality_zero else 3) if measured else 0,
            installer_sha256="b" * 64,
            source_snapshot_sha256="d" * 64 if measured else None,
        )
        unread = {
            "labeled_row_count": 0,
            "eligible_row_count": 0,
            "temporal_min": None,
            "temporal_max": None,
            "source_snapshot_count": None,
            "source_snapshot_sha256": None,
            "total_row_count": None,
            "ineligible_row_count": None,
            "unknown_eligibility_row_count": None,
            "eligible_unlabeled_row_count": None,
            "quality_measured_row_count": None,
        }
        state = states.get(spec.key, "COMPLETE")
        overrides: dict[str, Any] = {
            "COMPLETE": {},
            # Storage refuses a missing digest before it counts, so only a
            # source without a PostgreSQL snapshot can measure without one.
            "PARTIAL": {"total_row_count": None} if bound else {"installer_sha256": None},
            "NOT_QUERIED": {
                **unread,
                "contract_trainable": False,
                "blocked_reason": (
                    "MODEL_READY_CONTRACT_VERSION_MISMATCH"
                    if contract_version_override and spec.key in contract_version_override
                    else "MODEL_READY_CONTRACT_BLOCKED"
                ),
            },
        }[state]
        if contract_version_override and spec.key in contract_version_override:
            overrides = {
                **overrides,
                "contract_version": contract_version_override[spec.key],
            }
        return replace(base_inv, **overrides)

    if bound:
        source = Mock(spec=PostgresModelReadySource)
        source.receipt_snapshot.return_value = nullcontext(
            InventoryObservation(
                observed_at=observed_at,
                isolation="repeatable read",
                snapshot="10:12:10,11",
            )
        )
    else:
        source = Mock(spec_set=["inventory"])
    source.inventory.side_effect = inventory
    return build_receipt(
        source,
        inventory_version="SIMULATED",
        observed_at=observed_at,
        simulated=simulated,
    )


@pytest.mark.skipif(
    not _runtime_emits_version_2(),
    reason="this source emits version 1 receipts only; version 2 arrives with PR #2225",
)
@pytest.mark.parametrize(
    ("state", "simulated", "bound", "measured", "quality_zero", "expected_refusal"),
    [
        ("NOT_QUERIED", False, False, False, False, "MODEL_READY_MEASUREMENT_NOT_QUERIED"),
        ("NOT_QUERIED", True, True, False, False, "MODEL_READY_MEASUREMENT_NOT_QUERIED"),
        ("PARTIAL", False, False, True, False, "MODEL_READY_MEASUREMENT_PARTIAL"),
        ("PARTIAL", True, True, True, True, "MODEL_READY_MEASUREMENT_PARTIAL"),
        ("COMPLETE", False, False, True, False, "MODEL_READY_OBSERVATION_UNBOUND"),
        ("COMPLETE", True, False, True, False, "MODEL_READY_OBSERVATION_UNBOUND"),
        ("COMPLETE", True, True, True, True, "MODEL_READY_QUALITY_UNMEASURED"),
        ("COMPLETE", False, True, True, False, "MODEL_READY_SOURCE_UNKNOWN"),
        ("COMPLETE", True, True, True, False, "MODEL_READY_SOURCE_SIMULATED"),
        ("MIXED", True, True, True, False, "service-specific"),
    ],
)
def test_a_version_2_receipt_reaches_the_gate_through_the_real_runtime(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    simulated: bool,
    bound: bool,
    measured: bool,
    quality_zero: bool,
    expected_refusal: str,
) -> None:
    """Generator -> receipt contract -> capability registry -> /readiness -> gate.

    The served model block does not depend on the release profile, so one real
    boot per receipt state is judged under every profile.
    """
    from apps.api.oday_api import main as api_main
    from models.shared_ml import model_ready_receipt, production_contracts

    states = (
        dict(zip(DISABLED_SERVICES, ("NOT_QUERIED", "PARTIAL", "COMPLETE"), strict=True))
        if state == "MIXED" else dict.fromkeys(DISABLED_SERVICES, state)
    )
    receipt = _version_2_receipt(
        states,
        simulated=simulated,
        bound=bound,
        measured=measured,
        quality_zero=quality_zero,
    )
    spec = importlib.util.spec_from_file_location(
        "_live_e2e_version_2_contracts", production_contracts.__file__
    )
    assert spec and spec.loader
    contracts = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, contracts)
    with monkeypatch.context() as loading:
        loading.setattr(model_ready_receipt, "load_model_ready_receipt", lambda: receipt)
        spec.loader.exec_module(contracts)
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", receipt)
    monkeypatch.setattr(
        api_main, "PRODUCTION_MODEL_CONTRACTS", contracts.PRODUCTION_MODEL_CONTRACTS
    )

    _, body = _real_readiness(
        monkeypatch,
        ODP_REQUIRE_LIVE_DATA="true",
        ODP_DEPLOY_ENV="dev",
        ODP_EXTERNAL_PROVIDER_MODE="disabled",
        ODP_RELEASE_PROFILE="core-ops",
    )
    models = body["details"]["models"]
    for service in DISABLED_SERVICES:
        expected_observed = None if states[service] == "NOT_QUERIED" else (3 if measured else 0)
        expected_eligible = None if states[service] == "NOT_QUERIED" else (5 if measured else 0)
        evidence = models["capabilities"][service]["governedDisabledEvidence"]
        assert set(evidence["receiptEvidence"]) == gate._RECEIPT_EVIDENCE_FIELDS
        assert evidence["receiptEvidence"]["measurementStatus"] == states[service]
        assert evidence["receiptEvidence"]["releaseRefusal"] == (
            model_ready_receipt.receipt_release_refusal(receipt, service)
            if state == "MIXED" else expected_refusal
        )
        assert evidence["observedCount"] == expected_observed
        assert evidence["eligibleCount"] == expected_eligible

    # Only the model block is under test; the fixture supplies the live database.
    def judged(profile: str, mutated_models: dict[str, Any] = models) -> dict[str, str]:
        readiness = missing_model_readiness(profile)
        readiness["details"]["models"] = deepcopy(mutated_models)
        return gate_blockers(readiness, profile)

    assert judged("dev-admin") == {}
    assert judged("core-ops") == {}
    full = judged("full")
    unread = [service for service in DISABLED_SERVICES if states[service] == "NOT_QUERIED"]
    assert full["runtime:model_bindings"] == "mlflow"
    assert {name for name in full if name.startswith("runtime:model_capability:")} == {
        f"runtime:model_capability:{service}" for service in ("forecastops", *unread)
    }

    # These are real projections, then one fact is corrupted offline. Every
    # profile must reject shared drift, per-service v1 downgrades, and v2 release.
    for profile in ("dev-admin", "core-ops", "full"):
        for service in DISABLED_SERVICES:
            for field in (*gate._RECEIPT_SHARED_FIELDS, "receiptEvidence"):
                tampered = deepcopy(models)
                evidence = tampered["capabilities"][service]["governedDisabledEvidence"]
                if field == "receiptEvidence":
                    del evidence[field]
                    evidence.update(observedCount=0, eligibleCount=0)
                else:
                    del evidence["receiptEvidence"][field]
                assert judged(profile, tampered)["runtime:model_receipt_projection"] == "mlflow"
        tampered = deepcopy(models)
        tampered["capabilities"]["forecastops"].update(available=True, reasonCode=None)
        assert judged(profile, tampered)["runtime:model_capability:forecastops"] == "mlflow"
        tampered.update(mode="mlflow-production", productionBindingsReady=True,
                        error=None, blockingReasons=[])
        assert judged(profile, tampered)["runtime:model_receipt_bindings"] == "mlflow"

    # Mutating the real runtime projection fails closed.
    if state == "PARTIAL":
        tampered = deepcopy(models)
        tampered["capabilities"]["sitescore"]["governedDisabledEvidence"]["receiptEvidence"][
            "releaseRefusal"
        ] = "MODEL_READY_SOURCE_UNKNOWN"
        assert judged("dev-admin", tampered) == {"runtime:model_capability:sitescore": "mlflow"}
    if measured and state != "NOT_QUERIED":
        tampered = deepcopy(models)
        tampered["capabilities"]["sitescore"]["governedDisabledEvidence"]["receiptEvidence"][
            "temporalMax"
        ] = "2026-01-01T08:00:01+08:00"
        assert judged("dev-admin", tampered) == {"runtime:model_capability:sitescore": "mlflow"}

    # Branch 2a (remote tracking URI, registry initialized) and Branch 2b
    # (local tracking URI, registry adapter fails require_production_binding)
    # both fail in production_runtime before touching the MLflow client.
    import os

    from models.shared_ml import production_runtime

    expected_fc_refusal = model_ready_receipt.receipt_release_refusal(receipt, "forecastops")
    for branch_uri, expect_registry_bound in (
        ("https://mlflow.example.test", True),
        ("http://127.0.0.1:5000", False),
    ):
        spy_client = Mock(name="mlflow_spy_client")
        monkeypatch.setattr(
            production_runtime.MlflowProductionModelRuntime,
            "from_environment",
            classmethod(
                lambda cls, *, model_names=None, _client=spy_client: cls(
                    tracking_uri=os.getenv("MLFLOW_TRACKING_URI"),
                    client=_client,
                    model_names=model_names,
                )
            ),
        )
        _, branch_body = _real_readiness(
            monkeypatch,
            MLFLOW_TRACKING_URI=branch_uri,
            ODP_REQUIRE_LIVE_DATA="true",
            ODP_DEPLOY_ENV="dev",
            ODP_EXTERNAL_PROVIDER_MODE="disabled",
            ODP_RELEASE_PROFILE="core-ops",
        )
        assert spy_client.mock_calls == []
        branch_models = branch_body["details"]["models"]
        assert branch_models["learninghubRegistryBound"] is expect_registry_bound
        fc = branch_models["capabilities"]["forecastops"]
        assert fc["available"] is False
        assert fc["reasonCode"] == expected_fc_refusal
        expected_entry = f"forecastops: {expected_fc_refusal}: {fc['error']}"
        if expect_registry_bound:
            assert branch_models["error"] == expected_entry
        else:
            assert branch_models["error"].startswith(
                f"{expected_entry}; LEARNINGHUB_PRODUCTION_BINDING_REQUIRED: "
            )
        assert judged("dev-admin", branch_models) == {}
        assert judged("core-ops", branch_models) == {}
        tampered = deepcopy(branch_models)
        tampered["capabilities"]["forecastops"]["reasonCode"] = "DATA_CONTRACT_NOT_MATURE"
        assert (
            judged("dev-admin", tampered)["runtime:model_capability:forecastops"]
            == "mlflow"
        )
        if expect_registry_bound:
            # With learninghubRegistryBound=True, a fabricated alias or full fails.
            readiness_alias = missing_model_readiness("dev-admin")
            readiness_alias["details"]["models"] = deepcopy(branch_models)
            listing = base.models_payload()
            listing["items"].append(
                {**deepcopy(listing["items"][0]), "model_name": "dealroom_avm", "version": "1"}
            )
            listing["count"] = 2
            _, report, _ = run_dev_admin(
                api=api_routes(
                    **{
                        "anon GET /readiness": base.response(200, readiness_alias),
                        "GET /api/v1/learninghub/models": base.response(200, listing),
                    }
                )
            )
            assert blockers(report) == {"models:registry_refused": "mlflow"}


@pytest.mark.skipif(
    not _runtime_emits_version_2(),
    reason="this source emits version 1 receipts only; version 2 arrives with PR #2225",
)
def test_version_2_not_queried_legacy_import_version_reaches_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from apps.api.oday_api import main as api_main
    from models.shared_ml import (
        model_ready_receipt,
        production_contracts,
        production_runtime,
    )

    states = dict.fromkeys(DISABLED_SERVICES, "NOT_QUERIED")
    receipt = _version_2_receipt(
        states,
        simulated=False,
        bound=False,
        measured=False,
        contract_version_override=dict.fromkeys(DISABLED_SERVICES, "legacy@import"),
    )
    spec = importlib.util.spec_from_file_location(
        "_live_e2e_version_2_legacy_contracts", production_contracts.__file__
    )
    assert spec and spec.loader
    contracts = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, contracts)
    with monkeypatch.context() as loading:
        loading.setattr(model_ready_receipt, "load_model_ready_receipt", lambda: receipt)
        spec.loader.exec_module(contracts)
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", receipt)
    monkeypatch.setattr(
        api_main, "PRODUCTION_MODEL_CONTRACTS", contracts.PRODUCTION_MODEL_CONTRACTS
    )
    spy_client = Mock(name="mlflow_spy_client")
    monkeypatch.setattr(
        production_runtime.MlflowProductionModelRuntime,
        "from_environment",
        classmethod(
            lambda cls, *, model_names=None: cls(
                tracking_uri=os.getenv("MLFLOW_TRACKING_URI"),
                client=spy_client,
                model_names=model_names,
            )
        ),
    )
    _, body = _real_readiness(
        monkeypatch,
        MLFLOW_TRACKING_URI="https://mlflow.example.test",
        ODP_REQUIRE_LIVE_DATA="true",
        ODP_DEPLOY_ENV="dev",
        ODP_EXTERNAL_PROVIDER_MODE="disabled",
        ODP_RELEASE_PROFILE="dev-admin",
    )
    assert spy_client.mock_calls == []
    models = body["details"]["models"]
    for service in DISABLED_SERVICES:
        expected_source = f"{gate._GOVERNED_DISABLED_SOURCES[service][0]}@legacy@import"
        assert (
            models["capabilities"][service]["governedDisabledEvidence"]["sourceContract"]
            == expected_source
        )
    for profile in ("dev-admin", "core-ops"):
        readiness = missing_model_readiness(profile)
        readiness["details"]["models"] = deepcopy(models)
        assert gate_blockers(readiness, profile) == {}
    full = missing_model_readiness("full")
    full["details"]["models"] = deepcopy(models)
    full_blockers = gate_blockers(full, "full")
    assert full_blockers["runtime:model_bindings"] == "mlflow"
    assert {name for name in full_blockers if name.startswith("runtime:model_capability:")} == {
        f"runtime:model_capability:{service}" for service in ("forecastops", *DISABLED_SERVICES)
    }


@pytest.mark.skipif(
    not _runtime_emits_version_2(),
    reason="this source emits version 1 receipts only; version 2 arrives with PR #2225",
)
@pytest.mark.parametrize(
    ("scenario", "expected_reason", "expected_digest", "contract_version"),
    [
        ("version-mismatch-with-digest", "MODEL_READY_CONTRACT_VERSION_MISMATCH", "b" * 64, "legacy@import"),
        ("version-mismatch-without-digest", "MODEL_READY_CONTRACT_VERSION_MISMATCH", None, "legacy@import"),
        ("installer-sha-missing", "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", None, None),
        ("contract-blocked", "OFF", "b" * 64, None),
        ("contract-blocked", "MODEL_READY_QUALITY_UNMEASURED", "b" * 64, None),
        ("contract-blocked", "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", "b" * 64, None),
        ("contract-blocked", "MODEL_READY_CONTRACT_VERSION_MISMATCH", "b" * 64, None),
        ("relation-missing", "MODEL_READY_RELATION_MISSING", "b" * 64, None),
        ("columns-missing", "MODEL_READY_COLUMNS_MISSING", "b" * 64, None),
    ],
)
def test_postgres_inventory_not_queried_precedence_reaches_the_gate(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected_reason: str,
    expected_digest: str | None,
    contract_version: str | None,
) -> None:
    """Exercise the real PostgresModelReadySource.inventory -> build_receipt -> API -> gate."""
    from contextlib import contextmanager
    from datetime import UTC, datetime

    from apps.api.oday_api import main as api_main
    from models.model_ready.contracts import MODEL_SPECS
    from models.model_ready.storage import PostgresModelReadySource
    from models.shared_ml import model_ready_receipt, production_contracts
    from product_ops.modeling.model_ready_receipt import build_receipt

    expected_versions = {
        spec.relation: spec.expected_view_version for spec in MODEL_SPECS.values()
    }
    observed_at = datetime(2026, 1, 1, tzinfo=UTC)

    class _FakePgClient:
        @contextmanager
        def transaction(self):
            yield

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            return None

        def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            if "information_schema.columns" in sql:
                if scenario == "columns-missing":
                    return [{"column_name": "entity_id"}]
                raise AssertionError(f"unexpected query: {sql}")
            raise AssertionError(f"unexpected query: {sql}")

        def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
            if "pg_current_snapshot()" in sql:
                return {
                    "observed_at": observed_at,
                    "isolation": "repeatable read",
                    "read_only": "on",
                    "major_version": 16,
                    "snapshot": "10:12:10,11",
                }
            if "set_config" in sql:
                return None
            if "pg_settings" in sql:
                return {"setting": "0"}
            if "to_regclass(?)" in sql and params == ("model_ready.view_contracts",):
                return {"relation": "model_ready.view_contracts"}
            if "FROM model_ready.view_contracts" in sql:
                relation_name = params[2]
                base_ver = expected_versions[relation_name]
                if "expected_view_version" in sql:
                    return None
                return {
                    "view_version": contract_version or base_ver,
                    "contract_state": "ACTIVE" if scenario != "contract-blocked" else "BLOCKED",
                    "training_enabled": scenario != "contract-blocked",
                    "blocked_reason": expected_reason if scenario == "contract-blocked" else None,
                    "installer_sha256": expected_digest,
                    "row_xmin": "1",
                    "row_ctid": "(0,1)",
                    "transaction_isolation": "read committed",
                    "relation_oid": None if scenario == "relation-missing" else "1001",
                    "rule_xmin": None if scenario == "relation-missing" else "1",
                    "view_tree_fingerprint": None if scenario == "relation-missing" else "fp-1",
                }
            if "SELECT r AS relation, r::oid::text AS relation_oid" in sql:
                if scenario == "relation-missing":
                    return {"relation": None, "relation_oid": None}
                return {"relation": params[0], "relation_oid": "1001"}
            raise AssertionError(f"unexpected query_one: {sql} params={params}")

    receipt = build_receipt(
        PostgresModelReadySource(_FakePgClient()),
        inventory_version="SIMULATED",
    )
    spec = importlib.util.spec_from_file_location(
        "_live_e2e_pg_precedence_contracts", production_contracts.__file__
    )
    assert spec and spec.loader
    contracts = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, contracts)
    with monkeypatch.context() as loading:
        loading.setattr(model_ready_receipt, "load_model_ready_receipt", lambda: receipt)
        spec.loader.exec_module(contracts)
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", receipt)
    monkeypatch.setattr(
        api_main, "PRODUCTION_MODEL_CONTRACTS", contracts.PRODUCTION_MODEL_CONTRACTS
    )
    _, body = _real_readiness(
        monkeypatch,
        ODP_REQUIRE_LIVE_DATA="true",
        ODP_DEPLOY_ENV="dev",
        ODP_EXTERNAL_PROVIDER_MODE="disabled",
        ODP_RELEASE_PROFILE="core-ops",
    )
    models = body["details"]["models"]
    for service in DISABLED_SERVICES:
        ev = models["capabilities"][service]["governedDisabledEvidence"]
        rec = ev["receiptEvidence"]
        assert rec["measurementStatus"] == "NOT_QUERIED"
        assert rec["blockedReason"] == expected_reason
        assert rec["installerSha256"] == expected_digest
        assert ev["observedCount"] is None
        assert ev["eligibleCount"] is None
    for profile in RESTRICTED:
        r = missing_model_readiness(profile)
        r["details"]["models"] = deepcopy(models)
        assert gate_blockers(r, profile) == {}
    full = missing_model_readiness("full")
    full["details"]["models"] = deepcopy(models)
    full_failed = gate_blockers(full, "full")
    assert full_failed["runtime:model_bindings"] == "mlflow"
    for service in DISABLED_SERVICES:
        assert full_failed[f"runtime:model_capability:{service}"] == "mlflow"
    for profile in RESTRICTED:
        bound = bound_readiness(profile)
        bound["details"]["models"] = deepcopy(models)
        bound["details"]["models"]["productionBindingsReady"] = True
        bound_failed = gate_blockers(bound, profile)
        assert bound_failed["runtime:model_receipt_bindings"] == "mlflow"
        for service in DISABLED_SERVICES:
            assert bound_failed[f"runtime:model_capability:{service}"] == "mlflow"
    if scenario in {"relation-missing", "columns-missing"} or (
        scenario == "contract-blocked"
        and expected_reason != "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING"
    ):
        for profile in RESTRICTED:
            for service in DISABLED_SERVICES:
                tampered = deepcopy(models)
                tampered["capabilities"][service]["governedDisabledEvidence"][
                    "receiptEvidence"
                ]["installerSha256"] = None
                r = missing_model_readiness(profile)
                r["details"]["models"] = tampered
                assert gate_blockers(r, profile) == {
                    f"runtime:model_capability:{service}": "mlflow"
                }


@pytest.mark.parametrize(
    "env",
    [
        {"ODP_DEPLOY_ENV": "production", "ODP_RELEASE_PROFILE": "dev-admin"},
        {"ODP_DEPLOY_ENV": "staging", "ODP_RELEASE_PROFILE": "dev-admin"},
        {"ODP_DEPLOY_ENV": "dev", "ODP_RELEASE_PROFILE": "admin"},
    ],
)
def test_the_real_runtime_fails_readiness_on_a_profile_it_may_not_serve(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    status, body = _real_readiness(monkeypatch, **env)

    assert status == 503
    assert body["details"]["releaseProfile"]["valid"] is False
    assert body["details"]["releaseProfile"]["modelReadinessClaimed"] is False


def test_the_real_runtime_defaults_to_the_full_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    status, body = _real_readiness(monkeypatch)

    assert status == 200
    assert body["details"]["releaseProfile"] == {
        "name": "full",
        "valid": True,
        "modelReadinessClaimed": True,
        "error": None,
    }


def test_cli_reads_the_profile_and_account_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_RELEASE_PROFILE", "dev-admin")
    assert gate.parse_args([]).release_profile == "dev-admin"
    monkeypatch.delenv("ODP_RELEASE_PROFILE")
    assert gate.parse_args([]).release_profile == "full"


def test_bootstrap_admin_inputs_use_the_documented_environment_names() -> None:
    assert gate.BOOTSTRAP_ADMIN_USERNAME_ENV == "ODP_DEV_BOOTSTRAP_ADMIN_USERNAME"
    assert gate.BOOTSTRAP_ADMIN_PASSWORD_ENV == "ODP_DEV_BOOTSTRAP_ADMIN_PASSWORD"
    assert gate.DEV_ADMIN_INITIAL_PASSWORD_ENV == "ODP_DEV_ADMIN_INITIAL_PASSWORD"
    assert gate.BOOTSTRAP_SECRET_ENV == "ODP_IDENTITY_BOOTSTRAP_SECRET"


INVITATION_ID = "51c78ac4-c1b0-45da-b8c3-501c02c305d9"
INVITER_ID = "17e9cb99-db46-4a07-8e61-6bf9b22cf5d2"


def invited_admin_inputs() -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    user = admin_users()["users"][0]
    user["updated_by"] = INVITER_ID
    events = [
        {"event_id": "1199ca11-e976-4b5a-a537-f43b28b0c635",
         "event_type": "identity.account.invite", "actor": INVITER_ID,
         "timestamp": "2026-10-10T05:00:00+00:00", "outcome": "success",
         "resource": f"identity.invitation:{INVITATION_ID}",
         "correlation_id": f"identity-invitation-{INVITATION_ID}",
         "metadata": {"invitation_id": INVITATION_ID, "tenant_id": ADMIN_TENANT_ID,
                      "preset_roles": ["platform_admin"], "preset_scope": admin_scope(),
                      "expires_at": "2026-10-10T06:00:00+00:00"}},
        {"event_id": "43a1c2d9-e3f5-4889-9118-6e6c65c2cd8b",
         "event_type": "identity.account.accept", "actor": ADMIN_ACCOUNT_ID,
         "timestamp": "2026-10-10T05:01:00+00:00", "outcome": "success",
         "resource": f"identity.invitation:{INVITATION_ID}",
         "correlation_id": f"identity-invitation-{INVITATION_ID}",
         "metadata": {"invitation_id": INVITATION_ID, "tenant_id": ADMIN_TENANT_ID,
                      "account_id": ADMIN_ACCOUNT_ID, "subject_id": ADMIN_ACCOUNT_ID,
                      "roles": ["platform_admin"], "scope": admin_scope(),
                      "status": "active", "must_change": False}},
    ]
    principal = {"account_id": ADMIN_ACCOUNT_ID, "tenant_id": ADMIN_TENANT_ID,
                 "roles": ["platform_admin"]}
    return user, events, principal


def run_invited_admin(user: Any, events: Any, principal: Any) -> tuple[Any, Any, Any]:
    return run_dev_admin(web=AdminWeb(web_routes(**{
        "GET /api/v1/operator/users [session]": base.response(200, {"users": [user], "count": 1}),
        "GET /api/v1/operator/users/audit-trail [session]": base.response(200, {"events": events}),
        "GET /api/v1/auth/principal [session]": base.response(200, principal),
    })))


def test_invited_pure_admin_passes_without_manufacturing_bootstrap() -> None:
    user, events, principal = invited_admin_inputs()
    checks, report, web = run_invited_admin(user, events, principal)
    assert report["ok"] is True, report["blockers"]
    assert report["dev_admin"]["account_mode"] == "pure-admin"
    assert report["dev_admin"]["identity_provenance"] == {
        "mode": "invitation", "invitation_id": INVITATION_ID,
        "issue_event_id": events[0]["event_id"], "accept_event_id": events[1]["event_id"],
        "issuer_account_id": INVITER_ID,
    }
    names = {c.name for c in checks}
    assert {"admin:invitation_audited", "admin:invitation_principal_bound",
            "admin:business_shell_denied", "admin:logout_revokes_admin_api"} <= names
    assert "admin:bootstrap_audited" not in names
    assert "invitation_audit_readback" in report["dev_admin"]["operations"]
    assert not any(method.startswith("POST") and "/invitations" in method
                   for method, _ in web.headers_seen)


@pytest.mark.parametrize("event_index,path,value", [
    (0, ("actor",), ADMIN_ACCOUNT_ID),
    (0, ("actor",), "not-a-verified-account"),
    (0, ("event_id",), None),
    (1, ("event_id",), "1199ca11-e976-4b5a-a537-f43b28b0c635"),
    (1, ("outcome",), "failure"),
    (1, ("actor",), INVITER_ID),
    (1, ("resource",), "identity.account:forged"),
    (1, ("correlation_id",), "foreign-invitation"),
    (1, ("metadata", "tenant_id"), gate.FOREIGN_TENANT_PROBE_ID),
    (1, ("metadata", "invitation_id"), "malformed"),
    (1, ("metadata", "subject_id"), INVITER_ID),
    (1, ("metadata", "must_change"), True),
    (1, ("metadata", "roles"), ["platform_admin", "operations_manager"]),
    (0, ("metadata", "preset_roles"), ["platform_admin", "auditor"]),
    (0, ("metadata", "preset_scope", "store_ids"), ["foreign-store"]),
    (1, ("metadata", "scope", "clearance"), "PUBLIC"),
    (1, ("timestamp",), "2026-10-10T06:00:00+00:00"),
    (1, ("timestamp",), "2026-10-10T04:59:59+00:00"),
    (0, ("timestamp",), "2026-10-10T05:00:00"),
    (0, ("metadata", "expires_at"), "2026-10-13T05:00:01+00:00"),
    (0, ("metadata", "expires_at"), "bad-date"),
])
def test_invitation_provenance_rejects_mismatched_or_incomplete_events(
    event_index: int, path: tuple[str, ...], value: Any,
) -> None:
    user, events, principal = invited_admin_inputs()
    target = events[event_index]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    _, report, _ = run_invited_admin(user, events, principal)
    assert report["ok"] is False
    assert blockers(report)["admin:invitation_audited"] == "audit"


@pytest.mark.parametrize("kind", ["missing_issue", "duplicate_issue", "duplicate_accept",
                                  "other_account_accept", "revoked", "fake_bootstrap", "creator_changed"])
def test_invitation_provenance_rejects_ambiguous_lifecycles(kind: str) -> None:
    user, events, principal = invited_admin_inputs()
    if kind == "missing_issue":
        events.pop(0)
    elif kind == "duplicate_issue":
        events.append(deepcopy(events[0]))
    elif kind in {"duplicate_accept", "other_account_accept"}:
        events.append(deepcopy(events[1]))
        if kind == "other_account_accept":
            events[-1]["actor"] = INVITER_ID
            events[-1]["metadata"]["account_id"] = INVITER_ID
    elif kind == "revoked":
        events.append({"event_type": "identity.account.invitation_revoked",
                       "metadata": {"invitation_id": INVITATION_ID}})
    elif kind == "fake_bootstrap":
        events.extend(admin_audit_trail()["events"])
    else:
        user["updated_by"] = ADMIN_ACCOUNT_ID
    _, report, _ = run_invited_admin(user, events, principal)
    assert report["ok"] is False
    assert blockers(report)["admin:invitation_audited"] == "audit"


@pytest.mark.parametrize("field,value", [("account_id", INVITER_ID),
                                         ("tenant_id", gate.FOREIGN_TENANT_PROBE_ID),
                                         ("roles", ["platform_admin", "operations_manager"])])
def test_invited_pure_admin_requires_cookie_to_verified_principal_binding(field: str, value: Any) -> None:
    user, events, principal = invited_admin_inputs()
    principal[field] = value
    _, report, _ = run_invited_admin(user, events, principal)
    assert report["ok"] is False
    assert blockers(report)["admin:invitation_principal_bound"] == "auth"


# ---------------------------------------------------------------------------
# /auth/session subject is the authoritative account UUID, never the username
# ---------------------------------------------------------------------------

OTHER_ACCOUNT_ID = "9d4e2f71-6a3b-4c58-9e07-2b1f4c6d8a90"
WRONG_SESSION_SUBJECTS = [
    pytest.param({"subject": USERNAME, "expiresAt": 1}, id="username"),
    pytest.param({"subject": OTHER_ACCOUNT_ID, "expiresAt": 1}, id="other-account-uuid"),
    pytest.param({"subject": "", "expiresAt": 1}, id="empty"),
    pytest.param({"expiresAt": 1}, id="missing"),
]


def with_session(routes: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    routes["GET /auth/session [session]"] = base.response(200, payload)
    return routes


@pytest.mark.parametrize("payload", WRONG_SESSION_SUBJECTS)
def test_bootstrap_admin_session_must_name_the_account_uuid(payload: dict[str, Any]) -> None:
    _, report, _ = run_dev_admin(web=AdminWeb(with_session(web_routes(), payload)))
    found = blockers(report)
    assert report["ok"] is False
    assert found["session:session_resolves_account"] == "session"
    assert found["session:html_form_session_resolves_account"] == "session"


@pytest.mark.parametrize("payload", WRONG_SESSION_SUBJECTS)
def test_read_admin_session_must_name_the_principal_account_uuid(payload: dict[str, Any]) -> None:
    routes = with_session(read_admin_routes(["platform_admin", "auditor"]), payload)
    _, report, _ = run_dev_admin(web=AdminWeb(routes))
    found = blockers(report)
    assert found["session:session_resolves_account"] == "session"
    assert found["admin:read_principal_bound"] == "auth"


@pytest.mark.parametrize("payload", WRONG_SESSION_SUBJECTS)
def test_invited_admin_session_must_name_the_principal_account_uuid(payload: dict[str, Any]) -> None:
    user, events, principal = invited_admin_inputs()
    _, report, _ = run_dev_admin(web=AdminWeb(with_session(web_routes(**{
        "GET /api/v1/operator/users [session]": base.response(200, {"users": [user], "count": 1}),
        "GET /api/v1/operator/users/audit-trail [session]": base.response(200, {"events": events}),
        "GET /api/v1/auth/principal [session]": base.response(200, principal),
    }), payload)))
    found = blockers(report)
    assert found["session:session_resolves_account"] == "session"
    assert found["admin:invitation_principal_bound"] == "auth"


WRONG_PRINCIPALS = [
    pytest.param(base.response(200, {"account_id": OTHER_ACCOUNT_ID, "tenant_id": ADMIN_TENANT_ID,
                                     "roles": ["platform_admin"]}), id="other-account-uuid"),
    pytest.param(base.response(200, {"account_id": USERNAME, "tenant_id": ADMIN_TENANT_ID,
                                     "roles": ["platform_admin"]}), id="username"),
    pytest.param(base.response(200, {"tenant_id": ADMIN_TENANT_ID, "roles": ["platform_admin"]}),
                 id="missing-account"),
    pytest.param(base.response(401, {"detail": "Authentication required"}), id="unauthenticated"),
    pytest.param(DB_DOWN, id="unavailable"),
    pytest.param(base.response(0, error="connection reset"), id="transport-failure"),
]


@pytest.mark.parametrize("principal", WRONG_PRINCIPALS)
def test_bootstrap_admin_session_must_match_the_principal_account_uuid(principal: Any) -> None:
    routes = web_routes(**{"GET /api/v1/auth/principal [session]": principal})
    _, report, web = run_dev_admin(web=AdminWeb(routes))
    assert report["ok"] is False
    assert report["dev_admin"]["account_mode"] == "pure-admin"
    assert blockers(report) == {"session:session_resolves_account": "session"}
    assert web.calls.count("GET /api/v1/auth/principal [session]") == 1


@pytest.mark.parametrize("principal", WRONG_PRINCIPALS)
def test_read_admin_session_must_match_the_principal_account_uuid(principal: Any) -> None:
    routes = read_admin_routes(["platform_admin", "auditor"])
    routes["GET /api/v1/auth/principal [session]"] = principal
    _, report, web = run_dev_admin(web=AdminWeb(routes))
    found = blockers(report)
    assert found["session:session_resolves_account"] == "session"
    assert found["admin:read_principal_bound"] == "auth"
    assert web.calls.count("GET /api/v1/auth/principal [session]") == 1


@pytest.mark.parametrize("principal", WRONG_PRINCIPALS)
def test_invited_admin_session_must_match_the_principal_account_uuid(principal: Any) -> None:
    user, events, _ = invited_admin_inputs()
    _, report, web = run_dev_admin(web=AdminWeb(web_routes(**{
        "GET /api/v1/operator/users [session]": base.response(200, {"users": [user], "count": 1}),
        "GET /api/v1/operator/users/audit-trail [session]": base.response(200, {"events": events}),
        "GET /api/v1/auth/principal [session]": principal,
    })))
    found = blockers(report)
    assert found["session:session_resolves_account"] == "session"
    assert found["admin:invitation_principal_bound"] == "auth"
    assert web.calls.count("GET /api/v1/auth/principal [session]") == 1


@pytest.mark.parametrize("field,value,absent", [
    ("tenant_id", gate.FOREIGN_TENANT_PROBE_ID, False),
    ("tenant_id", None, False), ("tenant_id", None, True),
    ("roles", None, False), ("roles", None, True), ("roles", [], False),
    ("roles", ["platform_admin", "auditor"], False),
    ("roles", ["platform_admin", "platform_admin"], False),
    ("roles", "platform_admin", False), ("roles", {"platform_admin": True}, False),
])
def test_bootstrap_principal_requires_the_same_tenant_and_exact_pure_roles(
    field: str, value: Any, absent: bool,
) -> None:
    routes = web_routes()
    principal = routes["GET /api/v1/auth/principal [session]"].payload
    if absent:
        principal.pop(field)
    else:
        principal[field] = value
    checks, report, web = run_dev_admin(web=RecordingAdminWeb(routes))
    assert report["ok"] is False
    assert blockers(report) == {"admin:bootstrap_principal_bound": "auth"}
    assert next(check for check in checks if check.name == "session:session_resolves_account").ok
    assert web.calls.count("GET /api/v1/auth/principal [session]") == 1
    assert web.post_bodies == []  # Refuse before the tenant mutation probe.


def test_html_form_session_must_name_the_account_uuid() -> None:
    served = iter([ADMIN_ACCOUNT_ID, USERNAME])
    routes = web_routes(**{"GET /auth/session [session]": lambda body, headers: base.response(
        200, {"subject": next(served), "expiresAt": 1})})
    _, report, _ = run_dev_admin(web=AdminWeb(routes))
    assert blockers(report) == {"session:html_form_session_resolves_account": "session"}


def test_a_non_uuid_identity_subject_never_binds_the_session() -> None:
    users = admin_users()
    users["users"][0]["subject_id"] = USERNAME
    _, report, _ = run_dev_admin(web=AdminWeb(with_session(web_routes(**{
        "GET /api/v1/operator/users [session]": base.response(200, users),
    }), {"subject": USERNAME, "expiresAt": 1})))
    assert blockers(report)["session:session_resolves_account"] == "session"


def credential_bundle_input() -> dict[str, Any]:
    from delivery_toolchain.release.provision_dev_smoke import AUTHORIZATION_ID, TENANT_ID
    return {"schema_version": 1, "authorization_id": AUTHORIZATION_ID,
            "execution_id": "747efb4e-230d-4864-9bb9-194bec13045b",
            "repository": "alfloop-dev/odayplus", "environment": "dev", "tenant_id": TENANT_ID,
            "account_id": ADMIN_ACCOUNT_ID, "username": USERNAME, "password": PASSWORD}


@pytest.mark.parametrize("key,value", [
    ("schema_version", True), ("schema_version", 2), ("authorization_id", "other"),
    ("repository", "foreign/repo"), ("environment", "staging"),
    ("tenant_id", ADMIN_TENANT_ID), ("account_id", INVITER_ID),
    ("account_id", "not-a-uuid"), ("execution_id", "00000000-0000-0000-0000-000000000000"),
    ("username", "ajoe734"), ("username", " new.admin"), ("password", ""),
    ("password", None), ("initial_password", "private-bootstrap-never-use"),
])
def test_matched_bundle_rejects_wrong_scope_shape_or_partial_pair(key: str, value: Any) -> None:
    from delivery_toolchain.release.provision_dev_smoke import (
        ProvisioningRefused,
        read_dev_credential_bundle,
    )
    raw = credential_bundle_input()
    raw[key] = value
    with pytest.raises(ProvisioningRefused, match="^PROVISIONING_CREDENTIAL_BUNDLE_INVALID$") as error:
        read_dev_credential_bundle(json.dumps(raw), environment="dev", release_profile="dev-admin")
    assert error.value.__cause__ is None and PASSWORD not in str(error.value)


@pytest.mark.parametrize("raw", [" ", "null", "[]", "{private-password", "x" * 16385,
    '{"password":"private-duplicate","password":"another-private"}'])
def test_matched_bundle_bad_json_never_becomes_legacy(raw: str) -> None:
    from delivery_toolchain.release.provision_dev_smoke import (
        ProvisioningRefused,
        read_dev_credential_bundle,
    )
    with pytest.raises(ProvisioningRefused, match="^PROVISIONING_CREDENTIAL_BUNDLE_INVALID$"):
        read_dev_credential_bundle(raw, environment="dev", release_profile="dev-admin")


def test_matched_bundle_parser_keeps_exact_password_memory_only() -> None:
    from delivery_toolchain.release.provision_dev_smoke import read_dev_credential_bundle
    raw = credential_bundle_input()
    raw["password"] = "  private exact password  "
    bundle = read_dev_credential_bundle(json.dumps(raw), environment="dev", release_profile="dev-admin")
    assert bundle.password == raw["password"] and bundle.account_id == ADMIN_ACCOUNT_ID
    assert raw["password"] not in repr(bundle)
    assert read_dev_credential_bundle("", environment="production", release_profile="full") is None


@pytest.mark.parametrize("environment,profile", [("staging", "dev-admin"), ("dev", "full"),
                                                  ("production", "full")])
def test_matched_bundle_never_admitted_outside_dev_admin(environment: str, profile: str) -> None:
    from delivery_toolchain.release.provision_dev_smoke import (
        ProvisioningRefused,
        read_dev_credential_bundle,
    )
    with pytest.raises(ProvisioningRefused):
        read_dev_credential_bundle(json.dumps(credential_bundle_input()), environment=environment,
                                   release_profile=profile)


def test_gate_cli_bundle_suppresses_every_old_password_and_username(monkeypatch: Any, tmp_path: Path) -> None:
    from delivery_toolchain.release.provision_dev_smoke import TENANT_ID
    monkeypatch.setenv("ODP_DEV_ADMIN_CREDENTIAL_BUNDLE", json.dumps(credential_bundle_input()))
    for name in (gate.DEV_ADMIN_USERNAME_ENV, gate.DEV_ADMIN_PASSWORD_ENV, gate.DEV_ADMIN_INITIAL_PASSWORD_ENV,
                 gate.BOOTSTRAP_SECRET_ENV, gate.BOOTSTRAP_ADMIN_USERNAME_ENV, gate.BOOTSTRAP_ADMIN_PASSWORD_ENV):
        monkeypatch.setenv(name, "private-stale-binding-never-use")

    class Captured(Exception):
        pass

    def capture(config: Any, **kwargs: Any) -> Any:
        assert config.dev_admin_username == USERNAME and config.dev_admin_password == PASSWORD
        assert config.dev_admin_initial_password == config.bootstrap_admin_password == config.bootstrap_admin_username == ""
        assert config.dev_admin_bundle_account_id == ADMIN_ACCOUNT_ID
        assert config.dev_admin_bundle_tenant_id == TENANT_ID
        assert PASSWORD not in repr(config)
        raise Captured

    monkeypatch.setattr(gate, "evaluate_gate", capture)
    monkeypatch.setattr(gate, "_web_client", lambda *a: None)
    with pytest.raises(Captured):
        gate.main(["--release-profile", "dev-admin", "--expected-deployment", "dev",
                   "--output", str(tmp_path / "no-report.json")])
    assert not list(tmp_path.iterdir())


def test_gate_cli_malformed_bundle_refuses_before_network_or_output(monkeypatch: Any, tmp_path: Path, capsys: Any) -> None:
    monkeypatch.setenv("ODP_DEV_ADMIN_CREDENTIAL_BUNDLE", "{private-password-malformed")
    monkeypatch.setattr(gate, "UrllibHttpClient", lambda *a, **k: pytest.fail("invalid bundle made a client"))
    assert gate.main(["--release-profile", "dev-admin", "--expected-deployment", "dev",
                      "--output", str(tmp_path / "no-report.json")]) == 2
    assert "private-password" not in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def bundle_journal_events() -> list[dict[str, Any]]:
    from delivery_toolchain.release.provision_dev_smoke import (
        AUTHORIZATION_ID,
        DevCredentialBundleExecutor,
        ProvisioningJournal,
    )
    common = {"authorization_id": AUTHORIZATION_ID, "execution_id": credential_bundle_input()["execution_id"],
              "plan_digest": "sha256:" + "0" * 64, "release_sha": "b" * 40, "manifest_digest": "sha256:" + "a" * 64,
              "tenant_id": ADMIN_TENANT_ID, "execution_authorized": False, "secret_values_redacted": True}
    events = []
    for i, (cls, stage) in enumerate(((ProvisioningJournal, "reserved"),
                                     (DevCredentialBundleExecutor, "binding-intent"),
                                     (DevCredentialBundleExecutor, "binding-acknowledged"))):
        metadata = {**common, "stage": stage}
        if cls is DevCredentialBundleExecutor:
            metadata.update(account_id=ADMIN_ACCOUNT_ID, secret_name="ODP_DEV_ADMIN_CREDENTIAL_BUNDLE",
                            credential_binding_verified=False)
        events.append({"event_id": f"1199ca11-e976-4b5a-a537-f43b28b0c63{i}", "event_type": cls._TYPE,
                       "actor": cls._ACTOR, "resource": cls._CORRELATION, "correlation_id": cls._CORRELATION,
                       "action": "DEV_SMOKE_RESERVATION" if i == 0 else "DEV_SMOKE_BINDING",
                       "outcome": "success", "timestamp": f"2026-10-10T05:02:0{i}+00:00", "metadata": metadata})
    return events


@pytest.mark.parametrize("mismatch", ["none", "account", "tenant", "bootstrap", "missing_ack", "quarantine",
                                     "wrong_execution", "wrong_plan", "duplicate_ack", "claimed_verified"])
def test_gate_matches_bundle_account_and_requires_real_invitation(mismatch: str) -> None:
    user, events, principal = invited_admin_inputs()
    cfg = dev_admin_config(dev_admin_bundle_account_id=ADMIN_ACCOUNT_ID,
                           dev_admin_bundle_tenant_id=ADMIN_TENANT_ID,
                           dev_admin_bundle_execution_id=credential_bundle_input()["execution_id"])
    if mismatch in {"account", "tenant"}:
        from dataclasses import replace
        cfg = replace(cfg, **{"dev_admin_bundle_" + ("account_id" if mismatch == "account" else "tenant_id"):
                              gate.FOREIGN_TENANT_PROBE_ID})
    if mismatch == "bootstrap":
        events = admin_audit_trail()["events"]
    journals = bundle_journal_events()
    if mismatch == "missing_ack":
        journals.pop()
    elif mismatch == "quarantine":
        journals[-1]["metadata"]["stage"] = "recovery-required"
    elif mismatch == "wrong_execution":
        journals[-1]["metadata"]["execution_id"] = INVITATION_ID
    elif mismatch == "wrong_plan":
        journals[-1]["metadata"]["plan_digest"] = "sha256:" + "f" * 64
    elif mismatch == "duplicate_ack":
        journals.append(deepcopy(journals[-1]))
    elif mismatch == "claimed_verified":
        journals[-1]["metadata"]["credential_binding_verified"] = True
    events.extend(journals)
    _, report, _ = run_dev_admin(cfg=cfg, web=AdminWeb(web_routes(**{
        "GET /api/v1/operator/users [session]": base.response(200, {"users": [user], "count": 1}),
        "GET /api/v1/operator/users/audit-trail [session]": base.response(200, {"events": events}),
        "GET /api/v1/auth/principal [session]": base.response(200, principal),
    })))
    assert report["ok"] is (mismatch == "none"), report["blockers"]
    if mismatch in {"account", "tenant"}:
        assert blockers(report)["admin:credential_bundle_account_bound"] == "auth"
    elif mismatch == "bootstrap":
        assert blockers(report)["admin:credential_bundle_invitation_required"] == "audit"
    elif mismatch != "none":
        assert blockers(report)["admin:credential_bundle_durable_acknowledgement"] == "audit"
    assert PASSWORD not in json.dumps(report)


# ---------------------------------------------------------------------------
# core-ops (ODP-CORE-OPS-RELEASE-PROFILE-001): the same missing-model refusal
# scope, admissible to dev/staging/production, without dev-admin's journey.
# ---------------------------------------------------------------------------


def core_ops_api(deployment: str = "dev", **overrides: Any) -> dict[str, Any]:
    readiness = missing_model_readiness("core-ops")
    readiness["details"]["deploymentMode"] = deployment
    return api_routes(**{"anon GET /readiness": base.response(200, readiness), **overrides})


def staging_admin_account() -> dict[str, Any]:
    """The release-scoped bootstrap administrator staging signs in as
    (ODP-EPHEMERAL-STAGING-ROLLOUT-001): no ODP_DEV_ADMIN_* input."""
    return {
        "bootstrap_admin_username": USERNAME,
        "bootstrap_admin_password": PASSWORD,
        "dev_admin_initial_password": INITIAL_PASSWORD,
        "dev_admin_denied_role": DENIED_ROLE,
    }


def core_ops_config(deployment: str = "dev", **overrides: Any) -> Any:
    account = staging_admin_account() if deployment == "staging" else {}
    return base.disabled_config(
        **{"release_profile": "core-ops", "expected_deployment": deployment, **account, **overrides}
    )


def core_ops_web(deployment: str) -> Any:
    """Staging always runs the password journey; elsewhere core-ops does not."""
    return AdminWeb(web_routes(), is_fresh=True) if deployment == "staging" else base.passing_web_http()


@pytest.mark.parametrize("deployment", ["dev", "production"])
def test_core_ops_passes_with_missing_models_refused_in_every_environment(
    deployment: str,
) -> None:
    checks, report = base.run_gate(core_ops_api(deployment), cfg=core_ops_config(deployment))

    assert report["ok"] is True, report["blockers"]
    names = {check.name for check in checks}
    assert {
        "config:release_profile",
        "config:release_profile_deployment",
        "runtime:release_profile",
        "runtime:persistence",
        "runtime:model_limitation_reported",
        "runtime:model_capability:forecastops",
        "models:registry_refused",
    } <= names
    # The full model assertions are replaced, never silently passed ...
    assert "runtime:model_bindings" not in names
    assert not any(name.startswith("models:forecastops:") for name in names)
    # ... and outside staging the administration journey is not a core-ops
    # prerequisite (staging always proves it: test_staging_proves_password_...).
    assert not any(
        name.startswith(("session:", "admin:", "config:dev_admin")) for name in names
    )
    assert "dev_admin" not in report
    assert report["release_profile"] == {
        "name": "core-ops",
        "model_readiness_claimed": False,
        "full_product_acceptance_claimed": False,
    }
    assert report["full_acceptance"]["status"] == "NOT_ADMITTED"


@pytest.mark.parametrize("profile", ["core-ops", "full"])
def test_staging_proves_password_sign_in_with_its_release_scoped_admin(profile: str) -> None:
    """Google user OAuth is off on staging (D15): every staging run proves the
    Web password journey dev runs, first-login rotation included, as the
    release's bootstrap administrator."""
    readiness = missing_model_readiness(profile)
    readiness["details"]["deploymentMode"] = "staging"
    api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})
    web = AdminWeb(web_routes(), is_fresh=True)
    cfg = core_ops_config("staging", release_profile=profile)
    assert cfg.password_journey and not cfg.dev_admin

    checks, report = base.run_gate(api, cfg=cfg, web_http=web)

    names = {check.name for check in checks}
    assert {
        "config:dev_admin_account",
        "session:invalid_credentials_refused",
        "session:must_change_enforced",
        "session:first_login_password_rotated",
        "session:password_login",
        "session:session_resolves_account",
        "admin:bootstrap_audited",
        "admin:bootstrap_principal_bound",
        "session:cross_tenant_denied",
        "admin:business_shell_denied",
        "session:wrong_role_denied",
        "session:logout",
        "session:revoked_session_refused",
        "session:html_form_password_login",
        "session:html_form_revoked_session_refused",
    } <= names
    assert web.password_rotated
    if profile == "core-ops":
        assert report["ok"] is True, report["blockers"]
    else:
        # full keeps its model assertions; the session journey passed anyway.
        assert "runtime:model_bindings" in blockers(report)
        assert not any(name.startswith(("session:", "admin:")) for name in blockers(report))
    for secret in (PASSWORD, INITIAL_PASSWORD):
        assert secret not in json.dumps(report)


@pytest.mark.parametrize("profile", ["core-ops", "full"])
@pytest.mark.parametrize(
    "missing", ["bootstrap_admin_username", "bootstrap_admin_password", "dev_admin_denied_role"]
)
def test_staging_without_its_password_account_is_refused_before_any_request(
    profile: str, missing: str
) -> None:
    _, report = gate.evaluate_gate(
        core_ops_config("staging", release_profile=profile, **{missing: ""}),
        http=NoRequests(),
        worker_driver=base.FakeWorkerDriver(),
        correlation_id=base.CORRELATION_ID,
        now=base.NOW,
        web_http=NoRequests(),
    )

    check = "config:dev_admin_denied_role" if missing == "dev_admin_denied_role" else "config:dev_admin_account"
    assert blockers(report)[check] == "config"
    assert report["ok"] is False


def test_core_ops_needs_no_dev_admin_inputs() -> None:
    cfg = core_ops_config(
        "production",
        dev_admin_username="",
        dev_admin_password="",
        dev_admin_denied_role="",
        bootstrap_admin_username="",
        bootstrap_admin_password="",
    )
    _, report = base.run_gate(core_ops_api("production"), cfg=cfg)

    assert report["ok"] is True, report["blockers"]


@pytest.mark.parametrize("deployment", ["", "qa", "development"])
def test_core_ops_outside_its_environments_is_refused_before_any_request(
    deployment: str,
) -> None:
    _, report = gate.evaluate_gate(
        core_ops_config(deployment),
        http=NoRequests(),
        worker_driver=base.FakeWorkerDriver(),
        correlation_id=base.CORRELATION_ID,
        now=base.NOW,
        web_http=NoRequests(),
    )

    assert blockers(report)["config:release_profile_deployment"] == "release-profile"


def test_full_profile_still_rejects_the_core_ops_runtime_in_production() -> None:
    readiness = missing_model_readiness("full")
    readiness["details"]["deploymentMode"] = "production"
    api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})

    _, report = base.run_gate(api, cfg=base.disabled_config(expected_deployment="production"))

    found = blockers(report)
    assert found["runtime:model_bindings"] == "mlflow"
    assert found["models:registry"] == "mlflow"


@pytest.mark.parametrize(
    ("runtime_profile", "configured"),
    [
        ({"name": "full", "valid": True, "modelReadinessClaimed": True}, "core-ops"),
        ({"name": "core-ops", "valid": True, "modelReadinessClaimed": False}, "full"),
        ({"name": "dev-admin", "valid": True, "modelReadinessClaimed": False}, "core-ops"),
        ({"name": "core-ops", "valid": True, "modelReadinessClaimed": False}, "dev-admin"),
        ({"name": "core-ops", "valid": True, "modelReadinessClaimed": True}, "core-ops"),
        ({"name": "core-ops", "valid": False, "modelReadinessClaimed": False}, "core-ops"),
        (None, "core-ops"),
    ],
)
def test_a_runtime_profile_that_is_not_the_admitted_core_ops_blocks(
    runtime_profile: dict | None, configured: str
) -> None:
    readiness = missing_model_readiness("core-ops")
    if runtime_profile is None:
        readiness["details"].pop("releaseProfile")
    else:
        readiness["details"]["releaseProfile"] = {**runtime_profile, "error": None}
    api = api_routes(**{"anon GET /readiness": base.response(200, readiness)})
    cfg = {
        "core-ops": core_ops_config(),
        "full": base.disabled_config(),
        "dev-admin": dev_admin_config(),
    }[configured]

    _, report, _ = run_dev_admin(api=api, cfg=cfg)

    assert blockers(report)["runtime:release_profile"] == "release-profile"


@pytest.mark.parametrize(
    ("mutate", "check"),
    [
        (lambda m: m.update(autoSeeded=True), "runtime:model_limitation_reported"),
        (lambda m: m.update(error=None), "runtime:model_limitation_reported"),
        (lambda m: m.update(blockingReasons=[]), "runtime:model_limitation_reported"),
        (lambda m: m.update(mode="mlflow-production"), "runtime:model_limitation_reported"),
        (
            lambda m: m["capabilities"]["forecastops"].update(reasonCode=None),
            "runtime:model_capability:forecastops",
        ),
        (
            lambda m: m["capabilities"]["avm"].update(available=True),
            "runtime:model_capability:avm",
        ),
    ],
)
def test_a_manufactured_model_state_blocks_core_ops(mutate, check: str) -> None:
    api = core_ops_api("staging")
    readiness = api["anon GET /readiness"].payload
    mutate(readiness["details"]["models"])

    _, report = base.run_gate(api, cfg=core_ops_config("staging"), web_http=core_ops_web("staging"))

    assert blockers(report)[check] == "mlflow"


@pytest.mark.parametrize(
    "registry",
    [
        base.response(200, base.models_payload()),
        base.response(200, {"items": [], "count": 0}),
    ],
)
def test_a_registry_that_does_not_refuse_blocks_core_ops(registry: Any) -> None:
    api = core_ops_api("production", **{"GET /api/v1/learninghub/models": registry})

    _, report = base.run_gate(api, cfg=core_ops_config("production"))

    assert blockers(report)["models:registry_refused"] == "mlflow"


def test_core_ops_with_verified_models_is_held_to_the_full_model_assertions() -> None:
    readiness = deepcopy(base.disabled_readiness_payload())
    readiness["details"]["releaseProfile"] = {
        "name": "core-ops",
        "valid": True,
        "modelReadinessClaimed": False,
        "error": None,
    }
    api = api_routes(
        **{
            "anon GET /readiness": base.response(200, readiness),
            "GET /api/v1/learninghub/models": base.response(200, {"items": [], "count": 0}),
        }
    )

    _, report = base.run_gate(api, cfg=core_ops_config())

    assert "models:forecastops:production_alias" in blockers(report)


def test_failed_postgresql_blocks_core_ops_like_full() -> None:
    api = core_ops_api("production")
    persistence = api["anon GET /readiness"].payload["details"]["persistence"]
    persistence["durable"] = False

    _, report = base.run_gate(api, cfg=core_ops_config("production"))

    assert blockers(report)["runtime:persistence"] == "postgresql"


def test_core_ops_full_acceptance_is_not_admitted_even_with_a_receipt() -> None:
    result = gate.evaluate_full_acceptance(
        core_ops_config("production"),
        runtime_ok=True,
        receipt={"journeys": {}},
    )

    assert result["status"] == "NOT_ADMITTED"
    assert set(result["journeys"].values()) == {"NOT_ADMITTED"}


@pytest.mark.parametrize("deployment", ["dev", "staging", "production"])
def test_the_real_runtime_serves_core_ops_with_missing_models_truthfully(
    monkeypatch: pytest.MonkeyPatch, deployment: str
) -> None:
    status, body = _real_readiness(
        monkeypatch,
        ODP_REQUIRE_LIVE_DATA="true",
        ODP_DEPLOY_ENV=deployment,
        ODP_EXTERNAL_PROVIDER_MODE="disabled",
        ODP_RELEASE_PROFILE="core-ops",
    )

    details = body["details"]
    assert details["releaseProfile"] == {
        "name": "core-ops",
        "valid": True,
        "modelReadinessClaimed": False,
        "error": None,
    }
    limitation: list[Any] = []
    gate._check_model_limitation(details["models"], checks=limitation)
    assert all(check.ok for check in limitation), [c for c in limitation if not c.ok]


def test_the_real_runtime_fails_readiness_on_core_ops_outside_its_environments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status, body = _real_readiness(
        monkeypatch, ODP_DEPLOY_ENV="qa", ODP_RELEASE_PROFILE="core-ops"
    )

    assert status == 503
    assert body["details"]["releaseProfile"]["valid"] is False
    assert body["details"]["releaseProfile"]["modelReadinessClaimed"] is False
