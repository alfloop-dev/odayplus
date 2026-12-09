"""Dev-only: provision SIMULATED non-admin business role accounts for Stage 3.

Creates or updates the seven simulated non-admin accounts in Dev tenant
d4fe5181-da2c-5438-bd12-230036ea6f59 using the canonical identity schema and
CredentialService (Argon2id). Never touches bjoe734, ajoe734, dev-forecast-bot,
or odp-dev-smoke, and never prints secrets.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

DEFAULT_TENANT = "d4fe5181-da2c-5438-bd12-230036ea6f59"
OWN_STORE_SOURCE_ID = "ODP-DEMO-FONGNIAO-001-STORE-001"
PROVISIONER_ACTOR = "dev-stage3-sim-provisioner"

# Non-platform_admin simulated actors strictly aligned to live_business_journeys.py roles.
ACTORS: tuple[dict[str, object], ...] = (
    {
        "username": "sim-ops-mgr",
        "display_name": "SIM Operations Manager",
        "roles": ("operations_manager",),
        "franchise_own_store": False,
    },
    {
        "username": "sim-pricing-mgr",
        "display_name": "SIM Pricing & Marketing Manager",
        "roles": ("pricing_manager", "marketing_manager"),
        "franchise_own_store": False,
    },
    {
        "username": "sim-expansion-user",
        "display_name": "SIM Expansion Planner",
        "roles": ("expansion_user",),
        "franchise_own_store": False,
    },
    {
        "username": "sim-site-reviewer",
        "display_name": "SIM Site Reviewer",
        "roles": ("site_reviewer",),
        "franchise_own_store": False,
    },
    {
        "username": "sim-exec-approver",
        "display_name": "SIM Executive Approver",
        "roles": ("executive",),
        "franchise_own_store": False,
    },
    {
        "username": "sim-franchisee-s1",
        "display_name": "SIM Franchisee Store 001",
        "roles": ("franchisee",),
        "franchise_own_store": True,
    },
    {
        "username": "sim-viewer-denied",
        "display_name": "SIM Operator Viewer (Denied Probe)",
        "roles": ("operator_viewer",),
        "franchise_own_store": False,
    },
    {
        "username": "sim-pricing-approver",
        "display_name": "SIM Pricing Approver (Separate Maker-Checker)",
        "roles": ("pricing_manager",),
        "franchise_own_store": False,
    },
    {
        "username": "sim-auditor",
        "display_name": "SIM Governance Auditor (Audit Export)",
        "roles": ("auditor",),
        "franchise_own_store": False,
    },
    {
        "username": "sim-exec-approver-2",
        "display_name": "SIM Second Executive Approver (NetPlan)",
        "roles": ("executive",),
        "franchise_own_store": False,
    },
)


def _socket_dsn(raw: str, instance: str) -> str:
    u = urllib.parse.urlparse(raw)
    user = urllib.parse.quote(urllib.parse.unquote(u.username or ""), safe="")
    pw = urllib.parse.quote(urllib.parse.unquote(u.password or ""), safe="")
    db = (u.path or "/").lstrip("/") or "postgres"
    host = urllib.parse.quote(f"/cloudsql/{instance}", safe="/:")
    return f"postgresql://{user}:{pw}@/{db}?host={host}"


def main() -> int:
    import psycopg

    from shared.audit import AuditEvent
    from shared.identity.credential_service import CredentialService
    from shared.identity.password_policy import PasswordPolicy
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    mode = os.environ.get("MODE", "apply").strip()
    tenant_id = str(UUID(os.environ.get("TARGET_TENANT", DEFAULT_TENANT).strip()))
    dsn = _socket_dsn(os.environ["RAW_DB_URL"], os.environ["CLOUD_SQL_INSTANCE"])
    password = os.environ.pop("SIM_ACTORS_PASSWORD", "")

    if mode not in {"apply", "dry-run"}:
        print(f"RESULT: FAILED (unknown MODE {mode!r})", flush=True)
        return 1

    policy = PasswordPolicy()
    cred_svc = CredentialService()

    with psycopg.connect(dsn, connect_timeout=30) as conn:
        store_rows = conn.execute(
            """
            SELECT store_id::text, source_store_id
            FROM core.stores
            WHERE tenant_id = %s
            ORDER BY source_store_id
            """,
            (tenant_id,),
        ).fetchall()
        store_map = {str(src): str(sid) for sid, src in store_rows}
        if OWN_STORE_SOURCE_ID not in store_map:
            print(f"RESULT: FAILED (missing {OWN_STORE_SOURCE_ID} in tenant {tenant_id})", flush=True)
            return 1
        own_store_id = store_map[OWN_STORE_SOURCE_ID]
        print(f"PREFLIGHT tenant={tenant_id} stores={len(store_map)} own_store_id={own_store_id}", flush=True)

        if mode == "dry-run":
            for actor in ACTORS:
                username = str(actor["username"])
                existing = conn.execute(
                    "SELECT account_id::text, status FROM identity.accounts "
                    "WHERE tenant_id = %s AND lower(username) = lower(%s)",
                    (tenant_id, username),
                ).fetchone()
                print("DRY_RUN", username, "existing=", existing, "roles=", actor["roles"], flush=True)
            print("RESULT: DRY-RUN OK", flush=True)
            return 0

        if not password or len(password) < 8:
            print("RESULT: FAILED (missing/short SIM_ACTORS_PASSWORD)", flush=True)
            return 1

        now = datetime.now(UTC)
        params_json = json.dumps(cred_svc.policy.to_params_dict())
        for actor in ACTORS:
            username = str(actor["username"])
            roles = tuple(str(r) for r in actor["roles"])
            assert "platform_admin" not in roles
            email = f"{username}@sim-dev.odayplus.local"
            check = policy.validate(password, username=username, email=email)
            if not check.valid:
                print(f"RESULT: FAILED (password policy rejected {username}: {check.violations})", flush=True)
                return 1
            account_uuid = uuid5(NAMESPACE_URL, f"odayplus/dev-stage3-sim/{tenant_id}/{username}")
            account_id = str(account_uuid)
            phc_hash = cred_svc.hash_password(password)
            store_ids = [own_store_id] if actor["franchise_own_store"] else []

            conn.execute(
                """
                INSERT INTO identity.accounts (
                    account_id, tenant_id, username, email, display_name, status,
                    created_at, created_by, updated_at
                ) VALUES (%s, %s, %s, %s, %s, 'active', %s, %s, %s)
                ON CONFLICT (account_id) DO UPDATE SET
                    display_name = EXCLUDED.display_name,
                    status = 'active',
                    disabled_at = NULL,
                    disabled_reason = NULL,
                    updated_at = %s
                """,
                (
                    account_id, tenant_id, username, email,
                    str(actor["display_name"]), now, PROVISIONER_ACTOR, now, now,
                ),
            )
            conn.execute(
                """
                INSERT INTO identity.password_credentials (
                    account_id, algorithm, phc_hash, params, must_change, last_rotated_at, updated_at
                ) VALUES (%s, 'argon2id', %s, CAST(%s AS jsonb), false, %s, %s)
                ON CONFLICT (account_id) DO UPDATE SET
                    phc_hash = EXCLUDED.phc_hash,
                    params = EXCLUDED.params,
                    must_change = false,
                    last_rotated_at = EXCLUDED.last_rotated_at,
                    updated_at = EXCLUDED.updated_at
                """,
                (account_id, phc_hash, params_json, now, now),
            )
            conn.execute("DELETE FROM identity.account_roles WHERE account_id = %s", (account_id,))
            for role in roles:
                conn.execute(
                    """
                    INSERT INTO identity.account_roles (account_id, role, granted_at, granted_by)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (account_id, role, now, PROVISIONER_ACTOR),
                )
            conn.execute(
                """
                INSERT INTO identity.account_scopes (
                    account_id, brand_ids, region_ids, store_ids,
                    assigned_area_ids, heat_zone_ids, modules, clearance
                ) VALUES (%s, '[]'::jsonb, '[]'::jsonb, CAST(%s AS jsonb),
                          '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, 'CONFIDENTIAL')
                ON CONFLICT (account_id) DO UPDATE SET
                    store_ids = EXCLUDED.store_ids,
                    clearance = 'CONFIDENTIAL'
                """,
                (account_id, json.dumps(store_ids)),
            )
            print(
                f"PROVISIONED username={username} account_id={account_id} roles={list(roles)} store_ids={store_ids}",
                flush=True,
            )
        conn.commit()

    engine = PostgresEngine(dsn)
    try:
        audit = DurableAuditLog(engine)
        event = AuditEvent(
            event_id=str(uuid4()),
            event_type="identity.account.provision_simulated",
            actor=PROVISIONER_ACTOR,
            resource=f"identity/accounts/simulated/{tenant_id}",
            action="provision_simulated",
            outcome="success",
            correlation_id=f"sim-stage3-actors-{tenant_id}",
            occurred_at=datetime.now(UTC),
            metadata={
                "flag": "SIMULATED",
                "tenant_id": tenant_id,
                "task_id": "ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001",
                "usernames": [str(a["username"]) for a in ACTORS],
            },
        )
        audit.record(event)
    finally:
        engine.close()

    print(f"RESULT: OK ({len(ACTORS)} SIMULATED non-admin actors provisioned)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
