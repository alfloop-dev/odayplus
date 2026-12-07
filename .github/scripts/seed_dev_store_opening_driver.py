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

Env: RAW_DB_URL, ODP_DATA_MONGO_URI, MERCHANT_SOURCE_ID, MODE (dry-run|apply).
No secrets are printed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5


def _proxy_dsn(raw: str) -> str:
    u = urllib.parse.urlparse(raw)
    user = urllib.parse.quote(urllib.parse.unquote(u.username or ""), safe="")
    pw = urllib.parse.quote(urllib.parse.unquote(u.password or ""), safe="")
    db = (u.path or "/").lstrip("/") or "postgres"
    return f"postgresql://{user}:{pw}@127.0.0.1:5432/{db}"


def main() -> int:
    import pymongo

    from apps.data_platform.identifiers import store_id_for_place, tenant_id_for_merchant

    merchant = os.environ.get("MERCHANT_SOURCE_ID", "ODP-DEMO-FONGNIAO-001").strip()
    mode = os.environ.get("MODE", "dry-run").strip()
    tenant_id = tenant_id_for_merchant(merchant)
    snapshot_id = uuid5(NAMESPACE_URL, f"odayplus/simulated-store-opening/{merchant}/v1")

    mc = pymongo.MongoClient(os.environ["ODP_DATA_MONGO_URI"], serverSelectionTimeoutMS=20000, tz_aware=True)
    places = list(mc["fongniao_prod"]["place"].find({"merchantId": merchant}, {"_id": 1, "createdAt": 1}))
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
            "opened_on": created.date().isoformat(),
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

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(records, fh)
        input_path = fh.name
    argv = [sys.executable, "-m", "product_ops.modeling.store_opening_backfill",
            "--tenant-id", str(tenant_id), "--snapshot-id", str(snapshot_id),
            "--input-json", input_path,
            "--db-url", _proxy_dsn(os.environ["RAW_DB_URL"])]
    if mode != "apply":
        argv.append("--dry-run")
    proc = subprocess.run(argv, capture_output=True, text=True)
    print("BACKFILL rc=", proc.returncode, flush=True)
    print(proc.stdout[-6000:], flush=True)
    print(proc.stderr[-3000:].replace(os.environ["RAW_DB_URL"], "***"), flush=True)
    print("RESULT:", "OK" if proc.returncode == 0 else "FAILED", flush=True)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
