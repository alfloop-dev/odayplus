"""Dev-only: seed a SIMULATED second merchant sized for SiteScore training.

SiteScore (model_ready.candidate_site_view) needs >= 200 opened stores whose
90-day post-opening revenue has matured, each with 90 authoritative order days
before and after opening. The demo merchant has 15 stores, so this seeds a
separate SIMULATED merchant (owner decision 2026-12-01: fill missing data with
simulated values; dev only) through the same path as the demo merchant:
sample Atlas ``fongniao_prod`` -> REAL data-plane backfill -> dev Cloud SQL.

Store opening dates still come only from StoreOpeningBackfillEngine
(seed_dev_store_opening_driver.py with MERCHANT_SOURCE_ID set to this merchant).

MODE=dry-run (default) writes nothing: it generates the dataset and reports the
Atlas size budget and, per order chunk, Atlas vs canonical order counts so a
pre-existing gap of another tenant inside the window is visible before replay.
MODE=apply upserts merchant/place/device + orders to Atlas and loads them.

Env: RAW_DB_URL, CLOUD_SQL_INSTANCE, ODP_DATA_MONGO_URI, MODE, MERCHANT_SOURCE_ID,
STORE_COUNT, OPENING_START, OPENING_END, HIST_END (exclusive), GEN_AS_OF,
CHUNK_DAYS, ATLAS_BUDGET_MB, ORDER_DAYS_AFTER_OPENING (orders only for each
store's first N days; SiteScore labels need 90), LOAD_START (resume point;
default OPENING_START). Orders of this merchant in Atlas that the capped
generator no longer emits on or after LOAD_START are removed before loading.
No secrets printed.
"""

from __future__ import annotations

import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from seed_dev_orders_history_chunks_driver import (  # noqa: E402
    _iso,
    _midnight,
    _proxy_dsn,
    load_order_chunks,
)


# Live SiteScore feed (SIMULATED, dev only). SiteScore/HeatZone only admit rows
# whose store identity, in-cell transactions and the 90 prior order-day
# partitions were ingested BEFORE the opening, so backfilled history never
# qualifies. Store identity is loaded on 2026-12-09; the first store of every
# H3 cluster opens on 2026-12-10 and the other 255 open 2027-01-22..2027-03-10
# (first opening whose 90-day prior window clears the open 2026-10-14..22 gap),
# and orders arrive through the daily feed for each store's first 90 days.
LIVE_MERCHANT = "ODP-DEMO-SITESCORE-LIVE-001"


def live_dataset(as_of: date):
    from product_ops.data_platform.synthetic_source import SyntheticConfig, SyntheticDataset

    return SyntheticDataset(
        SyntheticConfig(
            merchant_source_id=LIVE_MERCHANT,
            merchant_name="選址即時模擬商家（SIMULATED）",
            store_count=390,
            years_of_history=1,
            as_of=_midnight(as_of),
            order_history_days=400,
            site_driven_demand=True,
            order_days_after_opening=90,
            identity_created_at=_midnight(date(2026, 12, 9)),
            anchor_opening=_midnight(date(2026, 12, 10)),
            opening_start=_midnight(date(2027, 1, 22)),
            opening_end=_midnight(date(2027, 3, 10)),
        )
    )


def main() -> int:
    os.environ.setdefault("DO_NOT_TRACK", "1")
    os.environ.setdefault("DLT__RUNTIME__DLTHUB_TELEMETRY", "false")
    mode = os.environ.get("MODE", "dry-run").strip()
    if mode not in {"dry-run", "apply"}:
        print(f"RESULT: FAILED (unknown MODE {mode!r})", flush=True)
        return 1
    merchant = os.environ["MERCHANT_SOURCE_ID"].strip()
    live = merchant == LIVE_MERCHANT
    store_count = int(os.environ["STORE_COUNT"])
    opening_start = date.fromisoformat(os.environ["OPENING_START"])
    opening_end = date.fromisoformat(os.environ["OPENING_END"])
    hist_end = date.fromisoformat(os.environ["HIST_END"])
    gen_as_of = date.fromisoformat(os.environ["GEN_AS_OF"])
    chunk_days = int(os.environ["CHUNK_DAYS"])
    budget_mb = float(os.environ.get("ATLAS_BUDGET_MB", "450"))
    cap = os.environ.get("ORDER_DAYS_AFTER_OPENING", "").strip()
    order_cap = int(cap) if cap else None
    load_start = date.fromisoformat(os.environ.get("LOAD_START", "") or opening_start.isoformat())
    if not live and (not 1 <= chunk_days < 28 or opening_end + timedelta(days=90) > hist_end):
        print("RESULT: FAILED (CHUNK_DAYS 1..27 and OPENING_END+90 <= HIST_END)", flush=True)
        return 1
    dsn = _proxy_dsn(os.environ["RAW_DB_URL"])
    os.environ.update(
        ODP_DATA_ENV="production",
        ODP_DATA_MONGO_DATABASE="fongniao_prod",
        ODP_DATA_POSTGRES_DSN=dsn,
        ODP_DATA_CLOUD_SQL_PROXY="true",
        ODP_DATA_CLOUD_SQL_INSTANCE=os.environ["CLOUD_SQL_INSTANCE"],
        ODP_DATA_CLOUD_SQL_CONNECTOR_EVIDENCE="cloud-sql-auth-proxy-sidecar",
    )

    import psycopg
    import pymongo
    from pymongo import UpdateOne

    from apps.data_platform.contracts import SourceKind
    from apps.data_platform.identifiers import tenant_id_for_merchant
    from product_ops.data_platform.backfill import main as backfill_main
    from product_ops.data_platform.seed_sample_mongo import coerce_dates
    from product_ops.data_platform.synthetic_source import (
        SyntheticConfig,
        SyntheticDataset,
    )

    dataset = live_dataset(gen_as_of) if live else SyntheticDataset(
        SyntheticConfig(
            merchant_source_id=merchant,
            merchant_name="選址訓練模擬商家（SIMULATED）",
            store_count=store_count,
            as_of=_midnight(gen_as_of),
            order_history_days=(gen_as_of - opening_start).days,
            opening_start=_midnight(opening_start),
            opening_end=_midnight(opening_end),
            site_driven_demand=True,
            order_days_after_opening=order_cap,
        )
    )
    tenant = str(tenant_id_for_merchant(merchant))
    dims = {
        kind: [coerce_dates(kind, d) for d in dataset.documents(kind)]
        for kind in (SourceKind.MERCHANT, SourceKind.PLACE, SourceKind.DEVICE)
    }
    orders = [
        d
        for d in dataset.documents(SourceKind.ORDERS)
        if opening_start.isoformat() <= d["createdAt"][:10] < hist_end.isoformat()
    ]
    est_mb = (sum(len(str(d)) for d in orders) + sum(len(str(d)) for v in dims.values() for d in v)) / 1e6
    print(
        f"PREFLIGHT mode={mode} merchant={merchant} tenant={tenant} "
        f"stores={len(dims[SourceKind.PLACE])} devices={len(dims[SourceKind.DEVICE])} "
        f"orders_in_window={len(orders)} est_mb={est_mb:.1f} "
        f"window={opening_start}..{hist_end} openings={opening_start}..{opening_end}",
        flush=True,
    )

    mc = pymongo.MongoClient(
        os.environ["ODP_DATA_MONGO_URI"], serverSelectionTimeoutMS=20000, tz_aware=True
    )
    db = mc["fongniao_prod"]
    stats = db.command("dbStats", scale=1024 * 1024)
    existing = db["orders"].count_documents({"merchant._id": merchant})
    print(
        f"ATLAS dataSize_mb={stats.get('dataSize', 0):.1f} "
        f"storageSize_mb={stats.get('storageSize', 0):.1f} "
        f"indexSize_mb={stats.get('indexSize', 0):.1f} existing_merchant_orders={existing}",
        flush=True,
    )
    projected = stats.get("storageSize", 0) + stats.get("indexSize", 0) + est_mb
    if projected > budget_mb:
        print(f"RESULT: FAILED (projected {projected:.0f}MB > budget {budget_mb:.0f}MB)", flush=True)
        return 1

    with psycopg.connect(dsn, connect_timeout=30) as conn:
        before = conn.execute(
            "SELECT count(*) FROM core.stores WHERE tenant_id = %s", (tenant,)
        ).fetchone()[0]
        print(f"PREFLIGHT core.stores for tenant before: {before}", flush=True)
        chunk = opening_start
        while chunk < hist_end:
            hi = min(hist_end, chunk + timedelta(days=chunk_days))
            atlas = db["orders"].count_documents(
                {"createdAt": {"$gte": _midnight(chunk), "$lt": _midnight(hi)},
                 "merchant._id": {"$ne": merchant}}
            )
            canonical = conn.execute(
                "SELECT count(*) FROM core.transactions x JOIN core.stores s "
                "ON s.store_id = x.store_id WHERE s.tenant_id <> %s "
                "AND x.event_time >= %s AND x.event_time < %s",
                (tenant, _midnight(chunk), _midnight(hi)),
            ).fetchone()[0]
            flag = "" if atlas == canonical else "  <-- other-tenant gap replays here"
            print(f"WINDOW {chunk}..{hi} other_atlas={atlas} other_canonical={canonical}{flag}", flush=True)
            chunk = hi

    if mode == "dry-run":
        print("RESULT: DRY-RUN OK (nothing written)", flush=True)
        return 0

    if before == store_count:
        print(f"DIMENSIONS already loaded ({before} stores); skip", flush=True)
    else:
        for kind, docs in dims.items():
            result = db[kind.value].bulk_write(
                [UpdateOne({"_id": d["_id"]}, {"$set": d}, upsert=True) for d in docs],
                ordered=False,
            )
            print(f"MONGO {kind.value} upserted={result.upserted_count} "
                  f"modified={result.modified_count} matched={result.matched_count}", flush=True)
        rc = backfill_main([
            "--kind", "merchant", "--kind", "place", "--kind", "device",
            "--start", "2023-11-01", "--end", "2023-11-02",
            "--partition-days", "1", "--max-partitions", "2",
        ])
        with psycopg.connect(dsn, connect_timeout=30) as conn:
            stores = conn.execute(
                "SELECT count(*) FROM core.stores WHERE tenant_id = %s", (tenant,)
            ).fetchone()[0]
        print(f"BACKFILL dimensions rc={rc} core.stores for tenant={stores}", flush=True)
        if rc != 0 or stores != store_count:
            print("RESULT: FAILED (dimension backfill)", flush=True)
            return 1

    if live:
        print("RESULT: OK (live merchant: identity loaded; orders arrive via the daily feed)", flush=True)
        return 0

    keep = [d["_id"] for d in dataset.documents(SourceKind.ORDERS)]
    pruned = db["orders"].delete_many(
        {"merchant._id": merchant, "createdAt": {"$gte": _midnight(load_start)}, "_id": {"$nin": keep}}
    )
    print(f"MONGO pruned orders beyond cap since {load_start}: {pruned.deleted_count}", flush=True)

    print(f"ORDERS loading {load_start}..{hist_end} (first chunk starts at {_iso(load_start)})",
          flush=True)
    return load_order_chunks(
        dsn, tenant, dataset, load_start, hist_end, chunk_days, allow_partial=True
    )


if __name__ == "__main__":
    raise SystemExit(main())
