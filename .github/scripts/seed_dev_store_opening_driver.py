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
Both preview modes roll back. Before expanding a verified unfinished SiteScore
v1 run, preview both batches, then complete the original run on exact replay.

Env: RAW_DB_URL, ODP_DATA_MONGO_URI, MERCHANT_SOURCE_ID,
GCP_PROJECT, CLOUD_SQL_INSTANCE, optional EXPECTED_STORE_COUNT,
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


def _snapshot_binding(conn, snapshot_id, tenant_id, intake_id):
    return conn.execute(
        """SELECT s.raw_object_uri, s.content_sha256, s.byte_length
           FROM intake.source_snapshots s JOIN intake.intakes i
             ON (i.intake_id, i.tenant_id, i.source_id) = (s.intake_id, s.tenant_id, s.source_id)
           WHERE s.source_snapshot_id = %s AND s.tenant_id = %s AND s.source_id = %s
             AND s.intake_id = %s AND s.capture_method = 'APPROVED_FEED'
             AND i.intake_method = 'APPROVED_FEED' AND i.source_policy_state = 'APPROVED_RETRIEVAL'
             AND i.processing_state = 'READY' AND i.deleted_at IS NULL""",
        (snapshot_id, tenant_id, SOURCE_ID, intake_id),
    ).fetchone()


def _bind_simulated_snapshot(conn, merchant, tenant_id, records, *, register):
    # Hash stable source rows before adding the derived snapshot ID to each
    # engine input. Atlas does not guarantee retrieval order.
    ordered = sorted(records, key=lambda row: row["store_id"])
    payload = json.dumps(ordered, sort_keys=True).encode()
    sha = hashlib.sha256(payload).hexdigest()
    snapshot_id = uuid5(NAMESPACE_URL, f"odayplus/simulated-store-opening/{merchant}/{sha}")
    uri = f"simulated://seed-dev-data/store-opening/{merchant}/{sha}"
    owner = uuid5(NAMESPACE_URL, "odayplus/simulated-data-owner/2026-12-01")
    intake_id = uuid5(NAMESPACE_URL, f"odayplus/simulated-store-opening-intake/{merchant}/v1")

    if register:
        conn.execute(
            """INSERT INTO intake.source_registry (
                   source_id, display_name, canonicalization_rule_version, retrieval_mode,
                   license_approval_ref, policy_owner_subject_id, kill_switch, production_enabled)
               VALUES (%s, %s, 'v1', 'APPROVED_RETRIEVAL', %s, %s, FALSE, TRUE)
               ON CONFLICT (source_id) DO NOTHING""",
            (SOURCE_ID, "SIMULATED dev store opening dates (owner decision 2026-12-01)", APPROVAL_REF, owner),
        )
        conn.execute(
            """INSERT INTO intake.intakes (
                   intake_id, tenant_id, submitter_subject_id, intake_method,
                   source_id, source_policy_state, processing_state, correlation_id)
               VALUES (%s, %s, %s, 'APPROVED_FEED', %s, 'APPROVED_RETRIEVAL', 'READY', %s)
               ON CONFLICT (intake_id) DO NOTHING""",
            (intake_id, tenant_id, owner, SOURCE_ID, intake_id),
        )
        conn.execute(
            """INSERT INTO intake.source_snapshots (
                   source_snapshot_id, tenant_id, intake_id, source_id, raw_object_uri,
                   content_sha256, media_type, byte_length, captured_at, observed_at,
                   capture_method, retention_class, encryption_key_ref)
               VALUES (%s, %s, %s, %s, %s, %s, 'application/json', %s, now(), now(),
                       'APPROVED_FEED', 'BUSINESS_5Y', 'none:simulated-dev-seed')
               ON CONFLICT (source_snapshot_id) DO NOTHING""",
            (snapshot_id, tenant_id, intake_id, SOURCE_ID, uri, sha, len(payload)),
        )
    bound = _snapshot_binding(conn, snapshot_id, tenant_id, intake_id)
    if bound != (uri, sha, len(payload)):
        raise ValueError("simulated opening snapshot is missing or differs from the source records")
    return snapshot_id


def _preview_pending_opening_run(conn, engine, merchant, tenant_id, source_records):
    """Verify and preview the exact unfinished legacy SiteScore snapshot, if present."""
    from apps.data_platform.store_opening import STORE_OPENING_RUN_NAMESPACE

    if merchant != "ODP-DEMO-SITESCORE-001":
        return None
    snapshot_id = uuid5(NAMESPACE_URL, f"odayplus/simulated-store-opening/{merchant}/v1")
    run_id = uuid5(STORE_OPENING_RUN_NAMESPACE, f"{tenant_id}:{snapshot_id}")
    run = conn.execute(
        """SELECT source_database, source_kind, partition_key, status, finished_at
           FROM data_plane.ingestion_runs WHERE run_id = %s""",
        (run_id,),
    ).fetchone()
    if run is None:
        prior_lineage = conn.execute(
            """SELECT EXISTS (SELECT 1 FROM intake.store_opening_authority_lineage
                                WHERE source_snapshot_id = %s AND tenant_id = %s)
                   OR EXISTS (SELECT 1 FROM data_plane.canonical_lineage
                               WHERE source_snapshot_id = %s AND tenant_id = %s)""",
            (snapshot_id, tenant_id, snapshot_id, tenant_id),
        ).fetchone()[0]
        if prior_lineage:
            raise ValueError("legacy SiteScore opening lineage has no matching ingestion run")
        return None
    if run[:4] != ("fongniao_prod", SOURCE_ID, str(tenant_id), "SUCCEEDED"):
        raise ValueError("legacy opening run identity differs from the expected SiteScore run")
    if run[4] is not None:
        return None

    member_ids = {
        str(row[0]) for row in conn.execute(
            """SELECT store_id FROM intake.store_opening_authority_lineage
               WHERE source_snapshot_id = %s AND tenant_id = %s AND source_id = %s""",
            (snapshot_id, tenant_id, SOURCE_ID),
        )
    }
    legacy_rows = [
        dict(row, snapshot_id=str(snapshot_id)) for row in source_records if row["store_id"] in member_ids
    ]
    if len(member_ids) != 280 or len(legacy_rows) != len(member_ids):
        raise ValueError("incomplete legacy SiteScore opening snapshot membership")

    # The original driver hashed each row with its v1 snapshot_id in the
    # source cursor's order. Only the exact captured bytes may settle this run.
    payload = json.dumps(legacy_rows, sort_keys=True).encode()
    intake_id = uuid5(NAMESPACE_URL, f"odayplus/simulated-store-opening-intake/{merchant}/v1")
    bound = _snapshot_binding(conn, snapshot_id, tenant_id, intake_id)
    if bound != (
        f"simulated://seed-dev-data/store-opening/{merchant}/v1",
        hashlib.sha256(payload).hexdigest(), len(payload),
    ):
        raise ValueError("legacy SiteScore opening rows do not reproduce the registered snapshot bytes")
    can_finish = conn.execute(
        "SELECT has_column_privilege(current_user, 'data_plane.ingestion_runs', 'finished_at', 'UPDATE')"
    ).fetchone()[0]
    if not can_finish:
        raise PermissionError("current Dev role cannot complete the legacy ingestion run")
    batch = dict(snapshot_id=snapshot_id, tenant_id=tenant_id, records=legacy_rows, eligible_store_ids=member_ids)
    engine.run_backfill(**batch, dry_run=True)
    print(f"VERIFIED unfinished legacy opening run={run_id} records={len(legacy_rows)}", flush=True)
    return run_id, batch


def main() -> int:
    import pymongo

    from apps.data_platform.identifiers import store_id_for_place, tenant_id_for_merchant

    merchant = os.environ.get("MERCHANT_SOURCE_ID", "ODP-DEMO-FONGNIAO-001").strip()
    mode = os.environ.get("MODE", "dry-run").strip()
    if merchant not in {"ODP-DEMO-FONGNIAO-001", "ODP-DEMO-SITESCORE-001"}:
        raise ValueError("unknown simulated merchant")
    if mode not in {"dry-run", "register-dry-run", "apply"}:
        raise ValueError("unknown store opening mode")
    project = "odayplus-runtime-20260825"
    if os.environ.get("GCP_PROJECT") != project or not os.environ.get("CLOUD_SQL_INSTANCE", "").startswith(f"{project}:"):
        raise ValueError("simulated store openings require the Dev Cloud SQL project")
    tenant_id = tenant_id_for_merchant(merchant)

    mc = pymongo.MongoClient(os.environ["ODP_DATA_MONGO_URI"], serverSelectionTimeoutMS=20000, tz_aware=True)
    places = list(mc["fongniao_prod"]["place"].find({"merchantId": merchant}, {"_id": 1, "createdAt": 1}))
    records = []
    for place in places:
        created = place.get("createdAt")
        if isinstance(created, str):
            created = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if created is None:
            raise ValueError(f"missing simulated opening date for place {place['_id']}")
        records.append({
            "source_id": "store_opening_authority",
            "tenant_id": str(tenant_id),
            "store_id": str(store_id_for_place(str(place["_id"]))),
            "opened_on": created.date().isoformat(),
            "authority_type": "SIMULATED_ASSUMPTION",
            "provenance_note": (
                "SIMULATED per owner decision 2026-12-01: opening date modelled by the synthetic "
                "generator for this demo store; not a real registry or merchant record."
            ),
        })
    print(f"MERCHANT {merchant} tenant={tenant_id} places={len(places)} records={len(records)} "
          f"mode={mode}", flush=True)
    expected_count = os.environ.get("EXPECTED_STORE_COUNT")
    if expected_count is not None and len(records) != int(expected_count):
        raise ValueError(f"expected {expected_count} simulated stores, found {len(records)}")
    if not records:
        print("RESULT: FAILED (no synthetic places found)", flush=True)
        return 1

    # Call the official engine in-process on a connection that carries the
    # tenant RLS context. The store_opening_backfill CLI opens a bare
    # connection, so on a database with row-level security its approved-source
    # lookup sees no snapshot row and fails closed (it passes only as superuser).
    import psycopg

    from apps.data_platform.store_opening import StoreOpeningBackfillEngine

    with psycopg.connect(_proxy_dsn(os.environ["RAW_DB_URL"]), connect_timeout=30) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(tenant_id),))
        source_dates = {row["store_id"]: row["opened_on"] for row in records}
        stores = conn.execute(
            "SELECT store_id FROM core.stores WHERE tenant_id = %s ORDER BY store_id FOR UPDATE",
            (tenant_id,),
        ).fetchall()
        store_ids = [row[0] for row in stores]
        if len(source_dates) != len(records) or {str(s) for s in store_ids} != source_dates.keys():
            raise ValueError("source places and canonical tenant stores differ")

        engine = StoreOpeningBackfillEngine(db_conn=conn)
        legacy = _preview_pending_opening_run(conn, engine, merchant, tenant_id, records)

        def run_current_snapshot(*, preview):
            snapshot_id = _bind_simulated_snapshot(conn, merchant, tenant_id, records, register=mode != "dry-run")
            return engine.run_backfill(
                snapshot_id=snapshot_id, tenant_id=tenant_id,
                records=[dict(row, snapshot_id=str(snapshot_id)) for row in records],
                eligible_store_ids=store_ids, dry_run=preview,
            )

        if legacy and mode == "apply":
            # Validate the expanded batch before the engine commits the old
            # run. Discard its tentative registration until its real apply.
            with conn.transaction(force_rollback=True):
                run_current_snapshot(preview=True)
            run_id, batch = legacy
            engine.run_backfill(**batch, dry_run=False)
            finished = conn.execute(
                "SELECT finished_at FROM data_plane.ingestion_runs WHERE run_id = %s", (run_id,)
            ).fetchone()
            if finished is None or finished[0] is None:
                raise ValueError("legacy SiteScore opening run completion was not persisted")
        result = run_current_snapshot(preview=mode != "apply")
        snapshot_id = result.snapshot_id
        print(f"BACKFILL snapshot={snapshot_id} processed={result.processed_count} "
              f"updated={result.updated_count}", flush=True)
        if mode == "apply":
            # The engine commits a successful apply. Read the persisted dates
            # and the exact snapshot's authority for every tenant store.
            rows = conn.execute(
                """SELECT s.store_id, s.opened_on, l.opened_on
                   FROM core.stores s LEFT JOIN intake.store_opening_authority_lineage l
                     ON l.store_id = s.store_id AND l.tenant_id = s.tenant_id
                     AND l.source_snapshot_id = %s AND l.source_id = %s
                   WHERE s.tenant_id = %s""",
                (snapshot_id, SOURCE_ID, tenant_id),
            ).fetchall()
            if len(rows) != len(records) or any(
                opened != authority or str(opened) != source_dates.get(str(store))
                for store, opened, authority in rows
            ):
                raise ValueError("persisted opening dates or snapshot lineage differ from the source")
            print(f"STORES verified opening dates and lineage: {len(rows)}", flush=True)
        else:
            conn.rollback()
    print("RESULT: OK", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
