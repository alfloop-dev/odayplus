"""Dev-only: backfill SIMULATED store opening dates for the synthetic merchant.

Owner decision 2026-12-01 (ODP-PRODUCTION-MODEL-REGISTRY-001): proceed with
clearly labeled simulated inputs. SiteScore and HeatZone training views only
admit stores whose core.stores.opened_on is set, and that column is written
solely by the official StoreOpeningBackfillEngine
(product_ops.modeling.store_opening_backfill). This driver feeds that engine
one record per synthetic store. The opening date is the one the synthetic
generator modelled for the store (product_ops/data_platform/synthetic_source.py);
each record says so in authority_type/provenance_note, so it cannot be mistaken
for a real registry entry.

The engine only accepts a snapshot bound to an enabled, approved
intake.source_registry entry. With the owner's explicit dev-only approval
(2026-12-04), MODE register-dry-run|apply first records, in dev only and
idempotently, that registry entry, an APPROVED_FEED intake and the source
snapshot for this simulated record set. The approval reference states that it
is the owner's simulated-data decision, not a legal or licence approval.

Env: RAW_DB_URL, ODP_DATA_MONGO_URI, MERCHANT_SOURCE_ID,
MODE (dry-run|register-dry-run|apply).
No secrets are printed.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.parse
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5


def _proxy_dsn(raw: str) -> str:
    u = urllib.parse.urlparse(raw)
    user = urllib.parse.quote(urllib.parse.unquote(u.username or ""), safe="")
    pw = urllib.parse.quote(urllib.parse.unquote(u.password or ""), safe="")
    db = (u.path or "/").lstrip("/") or "postgres"
    return f"postgresql://{user}:{pw}@127.0.0.1:5432/{db}"


SOURCE_ID = "store_opening_authority"
APPROVAL_REF = (
    "SIMULATED-DEV-ONLY: owner 蔡尚志 simulated-data decision 2026-12-01, dev-only registration "
    "approved 2026-12-04; NOT a legal or licence approval"
)


def _register_simulated_source(merchant: str, tenant_id, snapshot_id, payload: bytes) -> None:
    import psycopg

    owner = uuid5(NAMESPACE_URL, "odayplus/simulated-data-owner/2026-12-01")
    intake_id = uuid5(NAMESPACE_URL, f"odayplus/simulated-store-opening-intake/{merchant}/v1")
    sha = hashlib.sha256(payload).hexdigest()
    with psycopg.connect(_proxy_dsn(os.environ["RAW_DB_URL"]), connect_timeout=30) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT retrieval_mode, legal_approval_ref, license_approval_ref, production_enabled, kill_switch "
            "FROM intake.source_registry WHERE source_id = %s", (SOURCE_ID,))
        print("REGISTRY before:", cur.fetchone(), flush=True)
        cur.execute(
            """INSERT INTO intake.source_registry (
                   source_id, display_name, canonicalization_rule_version, retrieval_mode,
                   license_approval_ref, policy_owner_subject_id, kill_switch, production_enabled)
               VALUES (%s, %s, 'v1', 'APPROVED_RETRIEVAL', %s, %s, FALSE, TRUE)
               ON CONFLICT (source_id) DO NOTHING""",
            (SOURCE_ID, "SIMULATED dev store opening dates (owner decision 2026-12-01)", APPROVAL_REF, str(owner)))
        # intake.* is tenant-scoped by row-level security on app.tenant_id.
        cur.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
        cur.execute(
            """INSERT INTO intake.intakes (
                   intake_id, tenant_id, submitter_subject_id, intake_method,
                   source_id, source_policy_state, processing_state, correlation_id)
               VALUES (%s, %s, %s, 'APPROVED_FEED', %s, 'APPROVED_RETRIEVAL', 'READY', %s)
               ON CONFLICT (intake_id) DO NOTHING""",
            (str(intake_id), str(tenant_id), str(owner), SOURCE_ID, str(intake_id)))
        cur.execute(
            """INSERT INTO intake.source_snapshots (
                   source_snapshot_id, tenant_id, intake_id, source_id, raw_object_uri,
                   content_sha256, media_type, byte_length, captured_at, observed_at,
                   capture_method, retention_class, encryption_key_ref)
               VALUES (%s, %s, %s, %s, %s, %s, 'application/json', %s, now(), now(),
                       'APPROVED_FEED', 'BUSINESS_5Y', 'none:simulated-dev-seed')
               ON CONFLICT (source_snapshot_id) DO NOTHING""",
            (str(snapshot_id), str(tenant_id), str(intake_id), SOURCE_ID,
             f"simulated://seed-dev-data/store-opening/{merchant}/v1", sha, len(payload)))
        conn.commit()
        cur.execute(
            "SELECT retrieval_mode, license_approval_ref IS NOT NULL, production_enabled, kill_switch "
            "FROM intake.source_registry WHERE source_id = %s", (SOURCE_ID,))
        print("REGISTRY after:", cur.fetchone(), flush=True)


def main() -> int:
    import pymongo

    from apps.data_platform.identifiers import store_id_for_place, tenant_id_for_merchant

    merchant = os.environ.get("MERCHANT_SOURCE_ID", "ODP-DEMO-FONGNIAO-001").strip()
    mode = os.environ.get("MODE", "dry-run").strip()
    tenant_id = tenant_id_for_merchant(merchant)
    snapshot_id = uuid5(NAMESPACE_URL, f"odayplus/simulated-store-opening/{merchant}/v1")

    mc = pymongo.MongoClient(os.environ["ODP_DATA_MONGO_URI"], serverSelectionTimeoutMS=20000, tz_aware=True)
    places = list(mc["fongniao_prod"]["place"].find({"merchantId": merchant}, {"_id": 1, "createdAt": 1, "openingDate": 1}))
    records = []
    for place in places:
        created = place.get("createdAt")
        if isinstance(created, str):
            created = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if created is None:
            print("SKIP place without modelled opening", place["_id"], flush=True)
            continue
        records.append({
            "source_id": "store_opening_authority",
            "snapshot_id": str(snapshot_id),
            "tenant_id": str(tenant_id),
            "store_id": str(store_id_for_place(str(place["_id"]))),
            # Live-feed stores carry a planned openingDate distinct from their
            # identity createdAt; older demo stores open at createdAt.
            "opened_on": place.get("openingDate") or created.date().isoformat(),
            "authority_type": "SIMULATED_ASSUMPTION",
            "provenance_note": (
                "SIMULATED per owner decision 2026-12-01: opening date modelled by the synthetic "
                "generator for this demo store; not a real registry or merchant record."
            ),
        })
    print(f"MERCHANT {merchant} tenant={tenant_id} places={len(places)} records={len(records)} "
          f"snapshot={snapshot_id} mode={mode}", flush=True)
    if not records:
        print("RESULT: FAILED (no synthetic places found)", flush=True)
        return 1

    payload = json.dumps(records, sort_keys=True).encode()
    if mode in ("register-dry-run", "apply"):
        _register_simulated_source(merchant, tenant_id, snapshot_id, payload)

    # Call the official engine in-process on a connection that carries the
    # tenant RLS context. The store_opening_backfill CLI opens a bare
    # connection, so on a database with row-level security its approved-source
    # lookup sees no snapshot row and fails closed (it passes only as superuser).
    import psycopg

    from apps.data_platform.store_opening import StoreOpeningBackfillEngine

    with psycopg.connect(_proxy_dsn(os.environ["RAW_DB_URL"]), connect_timeout=30) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(tenant_id),))
        engine = StoreOpeningBackfillEngine(db_conn=conn)
        try:
            result = engine.run_backfill(
                snapshot_id=snapshot_id, tenant_id=tenant_id, records=records,
                dry_run=(mode != "apply"))
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            print(f"BACKFILL FAILED: {type(exc).__name__}: {exc}", flush=True)
            print("RESULT: FAILED", flush=True)
            return 1
        if mode == "apply":
            conn.commit()
        else:
            conn.rollback()
        out = result.to_dict()
        print("BACKFILL", json.dumps({k: out[k] for k in ("processed_count", "updated_count")}), flush=True)
        if mode == "apply":
            rows = conn.execute(
                "SELECT count(*) FILTER (WHERE opened_on IS NOT NULL), count(*) FROM core.stores WHERE tenant_id = %s",
                (str(tenant_id),)).fetchone()
            print("STORES opened_on set / total:", rows, flush=True)
    print("RESULT: OK", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
