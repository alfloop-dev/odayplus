## DEV-FIX-707C73B7A9DFA95F 可重跑工具（適用 58612a9d7d 對 b44a0bb8b8）

共用問題 listing-history-read-contention，原卡 ODP-P10-GANTT-VIEW-TOGGLE-CONTRAST-261227。結果與結論見 evidence.md。

| 檔案 | 用途 | sha256 |
|---|---|---|
| compare.sh | 完整入口：取出兩版、依 lockfile 建環境、產生資料、依序執行、對帳 | `5e7c00575c37f774ba495c04cf736732fedf7e26d08c042d0a61a605d00b92c5` |
| seed_bench.py | 只由原始碼產生兩份輸入檔，`_seed_db` 為原函式原文 | `96926e104541961d3ad32a29ff7b8f55f9fefc77c76425b041372f7de8b5e78a` |
| bench2.py | 與 8284228819 相同，未改 | `f52054656a79886af9d7add9c23c5137ddb21138cd56a7aa57c1949f610542ce` |
| reconcile.py | 由原始 JSON 或已公開的 CSV 逐輪對帳 | `d963e873c217777af950943af5d5dae09523e0d6d86c9c25055270ef3b12ec6a` |
| run_e2e.sh | 兩個指定瀏覽器案例的執行腳本，原檔未改 | `4e4ea24da9b700fae1f65fb22160c63b7a27cabf39bdc26923fb77ab1e0a1848` |

由本檔還原並執行（需要 git、uv 與 repo clone，不需要任何既有暫存檔）。extract.py 只接受上表檔名，任何雜湊不符即停止且不寫檔：

```bash
set -e
python3 extract.py tools.md "$PWD/bench"
bash "$PWD/bench/compare.sh" <repo clone> "$PWD/work"
```

<details><summary>compare.sh</summary>

<!-- file:compare.sh -->

```bash
#!/usr/bin/env bash
# bash compare.sh <repository clone> <new empty work directory>
# Exports both versions, builds the locked environment, seeds, then runs one
# version at a time in mirrored order. Needs git, uv, and about 7 minutes.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); REPO=$(cd "$1" && pwd); mkdir "$2"; W=$(cd "$2" && pwd)
BASE=b44a0bb8b81641e54d84b3c322e4e20990304d68; FIXED=58612a9d7dd6710cde0b004fa3f2b491172073bd
export MLFLOW_DISABLE_AGENT_HINT=1
unset VIRTUAL_ENV PYTHONPATH
for s in $BASE $FIXED; do
  mkdir "$W/$s"; git -C "$REPO" archive "$s" . ':!apps/web' ':!docs' ':!.orchestrator' ':!tests' | tar -x -C "$W/$s"
done
cmp "$W/$BASE/uv.lock" "$W/$FIXED/uv.lock"
UV_PROJECT_ENVIRONMENT="$W/venv" uv sync --quiet --frozen --python 3.12 --project "$W/$FIXED"
PY="$W/venv/bin/python"; mkdir "$W/out"
"$PY" "$HERE/seed_bench.py" --tree "$W/$BASE" --data "$W/data"
psi() { sed -n 's/^some.*total=//p' /proc/pressure/cpu; }
run() { # round, name, version, optional --cancel
  local p a rc=0; p=$(psi); a=$(date +%s%N)
  "$PY" "$HERE/bench2.py" --tree "$W/$3" --sha "$3" --data "$W/data" --out "$W/out/$1-$2.json" ${4:-} || rc=$?
  echo "$1-$2 exit=$rc seconds=$((($(date +%s%N)-a)/1000000000)) host_cpu_pressure=$((($(psi)-p)*100000/($(date +%s%N)-a)))%"
  return $rc
}
run 1 base-keep $BASE;  run 1 fixed-keep $FIXED; run 1 fixed-cancel $FIXED --cancel
run 2 fixed-cancel $FIXED --cancel; run 2 fixed-keep $FIXED; run 2 base-keep $BASE
"$PY" "$HERE/reconcile.py" "$W/out"
```

</details>

<details><summary>seed_bench.py</summary>

<!-- file:seed_bench.py -->

```python
#!/usr/bin/env python3
"""Write the two synthetic inputs bench2.py reads, from nothing but a source tree.

    python seed_bench.py --tree <exported tree> --data <new directory>

Writes bench-shared.sqlite3 and bench-shared-seed.json, then prints their
digests. _seed_db below is the original function, unchanged. main() only fixes
the two things it left to chance, the random ids and the created_at clock, so
the same versions give the same files. db_content_sha256 ignores both, and is
the value to compare with the original inputs.
"""
import argparse
import hashlib
import json
import random
import re
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path()  # set from --tree
TENANT = "00000000-0000-0000-0000-000000000001"
REVIEWER = "00000000-0000-0000-0000-000000000101"
SUBMITTER = "00000000-0000-0000-0000-000000000103"
LISTING_COUNT = 150
ROUNDS = 5


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _seed_db(db_path: Path, listing_count: int) -> dict[str, Any]:
    sys.path.insert(0, str(REPO_ROOT))
    from modules.opsboard.application import network_listings as nl_svc
    from modules.opsboard.application.network_listings import NetworkListingService
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.operator_domains import (
        DurableOperatorDomainStateRepository,
        TenantScopedDocumentStore,
    )
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    from shared.infrastructure.persistence.repositories import DurableListingRepository

    if db_path.exists():
        db_path.unlink()
    engine = SqliteEngine(db_path)
    raw_store = SqliteDocumentStore(engine)
    scoped_store = TenantScopedDocumentStore(raw_store, TENANT)
    listing_repo = DurableListingRepository(scoped_store)
    intake_repo = DurableAssistedIntakeRepository(scoped_store)
    state_repo = DurableOperatorDomainStateRepository(raw_store, "network-listings")

    # Deterministic timestamps across all synthetic rows
    orig_now = nl_svc._now
    counter = [0]

    def _fake_now() -> str:
        counter[0] += 1
        secs = counter[0]
        return f"2026-12-01T{(secs // 3600) % 24:02d}:{(secs // 60) % 60:02d}:{secs % 60:02d}Z"

    nl_svc._now = _fake_now
    try:
        service = NetworkListingService(
            listing_repository=listing_repo,
            intake_repository=intake_repo,
            seed_fixtures=False,
            tenant_id=TENANT,
        )
        service._state["heatZones"] = [{"id": f"HZ-{z:02d}", "name": f"Zone {z}"} for z in range(8)]
        service._state["listingSources"] = [{"id": "provider-bench", "name": "Synthetic Bench"}]

        listing_ids: list[str] = []
        # Create durable listings through the real intake + decide producer so
        # DurableListingRepository, metadata, assistedIntakes, and auditEvents
        # all match production shape.
        for i in range(listing_count):
            iid = f"00000000-0000-0000-0000-20000000{i:04d}"
            sha = _digest(f"synthetic-photo-{i}".encode())
            photo_uri = f"gs://taiwan-snapshots/tenants/{TENANT}/listing-photos/{sha}.jpg"
            url = f"https://example.invalid/listing/bench-{i}"
            intake = {
                "id": iid,
                "tenantId": TENANT,
                "sourceId": "provider-bench",
                "heatZoneId": f"HZ-{i % 8:02d}",
                "regionId": "north" if i % 2 == 0 else "south",
                "brandId": "brand-a",
                "originalUrl": url,
                "canonicalUrl": url,
                "snapshotId": f"snap-bench-{i}",
                "stage": "NEEDS_REVIEW",
                "auditEvents": [],
                "version": 1,
                "submitter": SUBMITTER,
                "owner": SUBMITTER,
                "matchResult": None,
                "parsedFields": {
                    "providerListingId": {"normalizedValue": f"bench-{i}", "correctedValue": None},
                    "address": {"normalizedValue": f"台北市信義區松仁路{100 + i}號", "correctedValue": None},
                    "rent": {"normalizedValue": 45000 + (i * 100), "correctedValue": None},
                    "areaPing": {"normalizedValue": 22.5, "correctedValue": None},
                    "floor": {"normalizedValue": "1F", "correctedValue": None},
                    "listingStatus": {"normalizedValue": "active", "correctedValue": None},
                    "photos": {
                        "normalizedValue": [
                            {"object_uri": photo_uri, "content_sha256": sha, "disposition": "USABLE"}
                        ],
                        "correctedValue": None,
                    },
                },
            }
            intake_repo.save_intake(intake)
            service._state["assistedIntakes"].append(intake)
            decided = service.decide_intake(
                intake_id=iid,
                action="create",
                reason="Seeded synthetic listing",
                risk_summary="Listing will be created",
                risk_acknowledged=True,
                actor_role_id="site_reviewer",
                actor_name=REVIEWER,
                idempotency_key=f"seed-create-{i}",
                correlation_id=f"seed-create-{i}",
                if_match='W/"1"',
            )
            lid = decided["matchResult"]["targetListingId"]
            # Ensure listing metadata carries regionId/brandId for scope projection checks
            meta = intake_repo.get_listing_metadata(lid)
            meta["tenantId"] = TENANT
            meta["regionId"] = "north" if i % 2 == 0 else "south"
            meta["brandId"] = "brand-a"
            meta["heatZoneId"] = f"HZ-{i % 8:02d}"
            intake_repo.save_listing_metadata(lid, meta)
            listing_ids.append(lid)

        # Seed fresh NEEDS_REVIEW intakes for each decide across all 3 scenarios
        decide_intakes: dict[str, list[str]] = {"standalone": [], "overlap": [], "rapid_switch": []}
        seq = 0
        for group in ("standalone", "overlap", "rapid_switch"):
            for r in range(ROUNDS):
                seq += 1
                iid = f"00000000-0000-0000-0000-30000000{seq:04d}"
                decide_intakes[group].append(iid)
                intake = {
                    "id": iid,
                    "tenantId": TENANT,
                    "sourceId": "provider-bench",
                    "heatZoneId": "HZ-00",
                    "regionId": "north",
                    "brandId": "brand-a",
                    "originalUrl": f"https://example.invalid/listing/decide-{group}-{r}",
                    "canonicalUrl": f"https://example.invalid/listing/decide-{group}-{r}",
                    "snapshotId": f"snap-decide-{group}-{r}",
                    "stage": "NEEDS_REVIEW",
                    "version": 1,
                    "submitter": SUBMITTER,
                    "owner": SUBMITTER,
                    "matchResult": None,
                    "parsedFields": {
                        "providerListingId": {"normalizedValue": f"decide-{group}-{r}", "correctedValue": None},
                        "address": {"normalizedValue": f"台北市大安區仁愛路{200 + seq}號", "correctedValue": None},
                        "rent": {"normalizedValue": 52000 + seq * 100, "correctedValue": None},
                        "areaPing": {"normalizedValue": 24.0, "correctedValue": None},
                        "floor": {"normalizedValue": "1F", "correctedValue": None},
                        "listingStatus": {"normalizedValue": "active", "correctedValue": None},
                    },
                    "auditEvents": [],
                }
                intake_repo.save_intake(intake)
                service._state["assistedIntakes"].append(intake)

        state_repo.save(TENANT, service.export_state())
    finally:
        nl_svc._now = orig_now
        engine.close()
    return {"listing_ids": listing_ids, "decide_intakes": decide_intakes}


def content_digest(db_path: Path) -> str:
    """Digest every stored document; random ids count by order of first appearance, created_at is left out."""
    found, labels = hashlib.sha256(), {}
    random_id = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}|AUD-INTAKE-[0-9a-f]{8}")
    db = sqlite3.connect(f"file:{db_path}?immutable=1", uri=True)
    for row in db.execute("SELECT collection, doc_id, group_key, seq, ordinal, correlation_id, data "
                          "FROM durable_documents ORDER BY collection, ordinal"):
        line = repr(row[:6]).encode() + row[6]
        found.update(random_id.sub(lambda m: b"#%d" % labels.setdefault(m.group(), len(labels)), line))
    db.close()
    return found.hexdigest()


def main() -> None:
    global REPO_ROOT
    p = argparse.ArgumentParser()
    p.add_argument("--tree", type=Path)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--digest-only", action="store_true", help="only print the digests of an existing directory")
    a = p.parse_args()
    db, meta = a.data / "bench-shared.sqlite3", a.data / "bench-shared-seed.json"
    if not a.digest_only:
        REPO_ROOT = a.tree.resolve()
        a.data.mkdir(parents=True, exist_ok=False)
        sys.path.insert(0, str(REPO_ROOT))
        from shared.infrastructure.persistence import document_store
        document_store._now = lambda: "2026-12-01T00:00:00+00:00"
        ids = random.Random(707)
        uuid.uuid4 = lambda: uuid.UUID(int=ids.getrandbits(128), version=4)
        meta.write_text(json.dumps(_seed_db(db, LISTING_COUNT)), encoding="utf-8")
        if Path(f"{db}-wal").exists():
            raise SystemExit("the seed database was not checkpointed")
    print(json.dumps({"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
                      "db_sha256": _digest(db.read_bytes()), "db_content_sha256": content_digest(db),
                      "seed_json_sha256": _digest(meta.read_bytes())}, indent=1))


if __name__ == "__main__":
    main()
```

</details>

<details><summary>bench2.py</summary>

<!-- file:bench2.py -->

```python
#!/usr/bin/env python3
"""Radar history vs decide, one uvicorn API process over a copy of one SQLite file.

Derived from bench_history_contention.py (same rows, principals, scenarios).
Changed: every request is recorded on its own on both sides, phases are summed
per request, each round is drained until the server has finished every request
it received, and the client's cancel policy is separate from the code version.
"""
import argparse, asyncio, contextvars, hashlib, json, os, shutil, socket, statistics, subprocess, sys, threading, time
from pathlib import Path
from types import SimpleNamespace

TENANT = "00000000-0000-0000-0000-000000000001"
REVIEWER = "00000000-0000-0000-0000-000000000101"
ROUNDS, BURST, DELAY = 5, 6, 0.005
RID = contextvars.ContextVar("rid", default=None)


def serve(a):
    sys.path.insert(0, str(a.tree))
    import uvicorn
    from fastapi import FastAPI
    from apps.api.app.routes.operator_modules import network_listings as route
    from apps.api.app.routes.operator_modules.live_service import DurableTenantServiceResolver
    from modules.opsboard.application.network_listings import NetworkListingService as Service
    from shared.auth import DataClassification, Principal, Role, Scope
    from shared.infrastructure.object_store.client import InMemoryObjectStore
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.operator_domains import DurableOperatorDomainStateRepository as States, TenantScopedDocumentStore
    from shared.infrastructure.persistence.operator_network_listings import DurableAssistedIntakeRepository
    from shared.infrastructure.persistence.repositories import DurableListingRepository

    lock, seen = threading.Lock(), {}

    def timed(owner, name, phase):
        original = getattr(owner, name)
        def call(*args, **kwargs):
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                spent = (time.perf_counter() - started) * 1000
                with lock:
                    row = seen.get(RID.get())
                    if row is not None:
                        row["ms"][phase] = row["ms"].get(phase, 0) + spent
                        row["calls"][phase] = row["calls"].get(phase, 0) + 1
        setattr(owner, name, call)

    timed(Service, "snapshot", "snapshot")
    timed(Service, "get_listing", "get_listing")
    timed(Service, "listing_history", "assemble")
    timed(Service, "decide_intake", "decide")
    timed(route, "project_listing_snapshot", "visibility")
    timed(States, "load", "state_load")
    objects = InMemoryObjectStore()
    Service._get_snapshot_service = lambda _self: SimpleNamespace(object_store=objects)
    store = SqliteDocumentStore(SqliteEngine(a.db))

    class Build:
        @staticmethod
        def build(state, tenant):
            scoped = TenantScopedDocumentStore(store, tenant)
            return Service(listing_repository=DurableListingRepository(scoped),
                           intake_repository=DurableAssistedIntakeRepository(scoped),
                           initial_state=state, seed_fixtures=False, tenant_id=tenant)
    timed(Build, "build", "service_build")
    resolver = DurableTenantServiceResolver(
        States(store, "network-listings"), factory=lambda state, tenant: Build.build(state, tenant),
        exporter=lambda service: service.export_state(),
        mutating_methods={"decide_intake", "correct_intake", "submit_intake"}, transactional_mutations=True)
    viewer = Principal(subject_id=REVIEWER, roles=frozenset({Role.SITE_REVIEWER, Role.OPERATOR_VIEWER}), authenticated=True,
                       scope=Scope(tenant_id=TENANT, region_ids=frozenset({"north"}), brand_ids=frozenset({"brand-a"}),
                                   clearance=DataClassification.CONFIDENTIAL))
    manager = Principal(subject_id=REVIEWER, roles=frozenset({Role.SITE_REVIEWER}), authenticated=True,
                        scope=Scope(tenant_id=TENANT, clearance=DataClassification.CONFIDENTIAL))
    app = FastAPI()

    @app.get("/_bench/state")
    def state():
        with lock:
            return {"route_file": route.__file__, "route_sha256": hashlib.sha256(Path(route.__file__).read_bytes()).hexdigest(),
                    "service_file": sys.modules[Service.__module__].__file__, "requests": json.loads(json.dumps(seen))}
    app.include_router(route.create_network_listings_sub_router(
        None, require_view_permission_fn=lambda: None, require_write_permission_fn=lambda: None, service_resolver=resolver))

    async def outer(scope, receive, send):
        rid = dict(scope.get("headers") or []).get(b"x-correlation-id", b"").decode()
        if scope["type"] != "http" or not rid:
            return await app(scope, receive, send)
        scope.setdefault("state", {}).update(
            operator_principal=viewer if scope["path"].endswith("/history") else manager, operator_tenant_id=TENANT)
        row = {"ms": {}, "calls": {}, "status": None, "finished": False}
        with lock:
            seen[rid] = row
        RID.set(rid)
        started = time.perf_counter()
        async def sending(message):
            if message["type"] == "http.response.start":
                row["status"] = message["status"]
            await send(message)
        try:
            await app(scope, receive, sending)
        finally:
            row["ms"]["server_total"] = (time.perf_counter() - started) * 1000
            row["finished"] = True
    uvicorn.run(outer, host="127.0.0.1", port=a.port, log_level="warning", lifespan="off")


async def drive(a, seed):
    import httpx
    even = [x for i, x in enumerate(seed["listing_ids"]) if i % 2 == 0]
    rows = []
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{a.port}", timeout=30) as http:
        for _ in range(300):
            try:
                if (await http.get("/_bench/state")).status_code == 200: break
            except httpx.HTTPError: await asyncio.sleep(.2)

        async def ask(rid, scenario, round_, kind, target, last=False):
            row = {"rid": rid, "scenario": scenario, "round": round_, "kind": kind, "last_valid": last,
                   "cancel_attempted": False, "client": "unknown", "status": None}
            rows.append(row)
            started = time.perf_counter()
            try:
                if kind == "history":
                    r = await http.get(f"/network-listings/listings/{target}/history", headers={"X-Correlation-Id": rid})
                else:
                    r = await http.post(f"/network-listings/intake/{target}/decide",
                        json={"action": "create", "reason": "Benchmark synthetic decision",
                              "riskSummary": "Listing will be created", "riskAcknowledged": True},
                        headers={"Idempotency-Key": rid, "X-Correlation-Id": rid, "If-Match": 'W/"1"'})
                row.update(client="http", status=r.status_code)
            except asyncio.CancelledError:
                row["client"] = "cancelled"
            except httpx.HTTPError as exc:
                row["error"] = type(exc).__name__
            row["ms"] = (time.perf_counter() - started) * 1000

        async def drained():
            end = time.monotonic() + 30
            while time.monotonic() < end:
                state = (await http.get("/_bench/state")).json()
                if all(x["finished"] for x in state["requests"].values()): return state
                await asyncio.sleep(.05)
            return state

        await ask("warm", "warm", 0, "history", even[0]); await drained()
        for i, intake in enumerate(seed["decide_intakes"]["standalone"]):
            await ask(f"s{i}-d", "standalone", i, "decide", intake); await drained()
        for i, intake in enumerate(seed["decide_intakes"]["overlap"]):
            await asyncio.gather(*[ask(f"o{i}-h{k}", "overlap", i, "history", even[(i*3+k) % len(even)], k == 2) for k in range(3)],
                                 ask(f"o{i}-d", "overlap", i, "decide", intake)); await drained()
        for i, intake in enumerate(seed["decide_intakes"]["rapid_switch"]):
            tasks = [asyncio.create_task(ask(f"r{i}-d", "rapid", i, "decide", intake))]
            for k in range(BURST):
                if a.cancel and k and not tasks[-1].done():
                    next(x for x in rows if x["rid"] == f"r{i}-h{k-1}")["cancel_attempted"] = True
                    tasks[-1].cancel()
                tasks.append(asyncio.create_task(ask(f"r{i}-h{k}", "rapid", i, "history", even[(i*BURST+k) % len(even)], k == BURST-1)))
                await asyncio.sleep(DELAY)
            await asyncio.gather(*tasks); state = await drained()
    for row in rows:
        row["server"] = state["requests"].get(row["rid"])
    return {k: v for k, v in state.items() if k != "requests"}, rows


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tree", type=Path, required=True); p.add_argument("--sha", required=True)
    p.add_argument("--data", type=Path, required=True); p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cancel", action="store_true"); p.add_argument("--serve", action="store_true")
    p.add_argument("--db", type=Path); p.add_argument("--port", type=int)
    a = p.parse_args()
    if a.serve: return serve(a)
    source = a.data / "bench-shared.sqlite3"
    a.db = a.out.with_suffix(".sqlite3"); shutil.copy2(source, a.db)
    with socket.socket() as s: s.bind(("127.0.0.1", 0)); a.port = s.getsockname()[1]
    load = os.getloadavg()
    server = subprocess.Popen([sys.executable, __file__, "--serve", "--tree", a.tree, "--sha", a.sha, "--data", a.data,
                               "--out", a.out, "--db", a.db, "--port", str(a.port)], cwd=a.tree)
    try:
        code, rows = asyncio.run(drive(a, json.loads((a.data / "bench-shared-seed.json").read_text())))
    finally:
        server.terminate(); server.wait(10)
        for suffix in ("", "-wal", "-shm"): Path(f"{a.db}{suffix}").unlink(missing_ok=True)
    a.out.write_text(json.dumps({"sha": a.sha, "client_cancels": a.cancel, "code": code,
        "data_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "load_before": load, "load_after": os.getloadavg(),
        "requests": rows}, indent=1))

main()
```

</details>

<details><summary>reconcile.py</summary>

<!-- file:reconcile.py -->

```python
#!/usr/bin/env python3
"""Count every request of every run from the raw records.

    python reconcile.py <dir of bench2.py JSON | per-request .csv> ... [--csv <file to write>]
"""
import csv
import json
import statistics
import sys
from pathlib import Path

LIMIT = 5000
COLUMNS = ("run,rid,last_valid,cancel_attempted,client,client_status,client_ms,server_status,server_finished,server_ms,"
           "snapshot_calls,fetch_ms,visibility_ms,assemble_ms,decide_ms,load_ms,build_ms").split(",")


def from_json(path):
    for r in json.loads(path.read_text())["requests"]:
        s = r["server"]; ms = s["ms"] if s else {}
        yield [path.stem, r["rid"], int(r["last_valid"]), int(r["cancel_attempted"]), r["client"], r["status"] or "", round(r["ms"])] + (
            [s["status"], int(s["finished"]), round(ms["server_total"]), s["calls"].get("snapshot", 0),
             round(ms.get("snapshot", 0) + ms.get("get_listing", 0), 2), round(ms.get("visibility", 0), 2), round(ms.get("assemble", 0), 2),
             round(ms.get("decide", 0)), round(ms.get("state_load", 0)), round(ms.get("service_build", 0))] if s else [""] * 10)


args = sys.argv[1:]
target = args.pop(args.index("--csv") + 1) if "--csv" in args else None
records = []
for source in (Path(a) for a in args if a != "--csv"):
    if source.is_dir():
        records += [dict(zip(COLUMNS, map(str, row))) for p in sorted(source.glob("*.json")) for row in from_json(p)]
    else:
        records += list(csv.DictReader(source.open()))
if target:
    with open(target, "w", newline="") as f:
        w = csv.DictWriter(f, COLUMNS, lineterminator="\n"); w.writeheader(); w.writerows(records)
totals, over, bad = {}, [], []
print("| 執行 | 情境 | decide HTTP 200 | 五秒內 | decide 中位／最慢 | history 發出 | 嘗試取消 | 客戶端取消 | 客戶端 200 | 未知 | 服務端受理 | 服務端完成且 200 | 未到服務端 | 全量快照 | 取件 | 可見性 | 組裝 | 狀態載入 | service 重建 |")
print("|" + "---|" * 19)
for stem in sorted({r["run"] for r in records}):
    combo = ("基準" if "-base-" in stem else "修正") + ("會取消" if stem.endswith("cancel") else "不取消")
    for name, prefix in (("單獨", "s"), ("重疊", "o"), ("快速切換", "r")):
        rows = [r for r in records if r["run"] == stem and r["rid"][0] == prefix]
        decide = [r for r in rows if r["rid"].endswith("-d")]; history = [r for r in rows if "-h" in r["rid"]]
        server = [r for r in history if r["server_status"].isdigit()]; ms = [float(r["client_ms"]) for r in decide]
        late = [r for r in decide if float(r["client_ms"]) >= LIMIT]
        over += [(stem, name, r) for r in late]
        bad += [(stem, r["rid"]) for r in rows if r["client"] != "cancelled" and r["client_status"] != "200"]
        count = lambda key, value: sum(r[key] == value for r in history)
        phase = lambda key: f"{statistics.median(float(r[key]) for r in server):.2f}" if server else "-"
        print(f"| {stem} | {name} | {sum(r['client_status'] == '200' for r in decide)}/{len(decide)} | {len(decide)-len(late)}/{len(decide)} "
              f"| {statistics.median(ms):.0f}／{max(ms):.0f} | {len(history)} | {count('cancel_attempted', '1')} | {count('client', 'cancelled')} "
              f"| {count('client_status', '200')} | {count('client', 'unknown')} | {len(server)} "
              f"| {sum(r['server_finished'] == '1' and r['server_status'] == '200' for r in server)} | {len(history)-len(server)} "
              f"| {sum(int(r['snapshot_calls']) for r in server)} | {phase('fetch_ms')} | {phase('visibility_ms')} | {phase('assemble_ms')} "
              f"| {phase('load_ms')} | {phase('build_ms')} |")
        t = totals.setdefault(combo, {}).setdefault(name, [0, 0]); t[0] += len(decide) - len(late); t[1] += len(decide)
print("\n| 組合 | 單獨 | 重疊 | 快速切換 | 合計五秒內 |\n|---|---|---|---|---|")
for combo, t in sorted(totals.items()):
    cells = [t[n] for n in ("單獨", "重疊", "快速切換")]
    print(f"| {combo} | " + " | ".join(f"{a}/{b}" for a, b in cells) + f" | {sum(a for a, _ in cells)}/{sum(b for _, b in cells)} |")
print(f"\n超過五秒的 decide：{len(over)} 筆，非 200 的終態：{len(bad)} 筆 {bad or ''}")
for stem, name, r in over:
    print(f"- {stem} {r['rid']}（{name}）HTTP {r['client_status']} {r['client_ms']} ms，服務端 {r['server_ms']}，"
          f"狀態載入 {r['load_ms']}，service 重建 {r['build_ms']}，decide 本體 {r['decide_ms']}")
```

</details>

<details><summary>run_e2e.sh</summary>

<!-- file:run_e2e.sh -->

```bash
#!/usr/bin/env bash
set -euo pipefail

WORKTREE_ROOT="${PANTHEON_WORKTREE_ROOT:-$PWD}"
PY="$PANTHEON_STATUS_ROOT/.venv/bin/python"
SCRATCH="$ORCH_SCRATCH_DIR"
CONTAINER="odp-devfix707-claude-pg-$$"
AUDIT_DIR="$SCRATCH/e2e-audit-$$"
API_LOG="$SCRATCH/e2e-api.log"
WEB_LOG="$SCRATCH/e2e-web.log"
API_PID=""
WEB_PID=""

free_port() {
  "$PY" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'
}

cleanup() {
  local rc=$?
  set +e
  if [[ -n "$WEB_PID" ]]; then kill "$WEB_PID" 2>/dev/null; wait "$WEB_PID" 2>/dev/null; fi
  if [[ -n "$API_PID" ]]; then kill "$API_PID" 2>/dev/null; wait "$API_PID" 2>/dev/null; fi
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  rm -rf "$AUDIT_DIR"
  exit "$rc"
}
trap cleanup EXIT INT TERM

PG_PORT="$(free_port)"
API_PORT="$(free_port)"
WEB_PORT="$(free_port)"
mkdir -p "$AUDIT_DIR"

echo "[e2e] starting ephemeral postgis container=$CONTAINER pg_port=$PG_PORT api_port=$API_PORT web_port=$WEB_PORT"
docker run -d --name "$CONTAINER" \
  -p "127.0.0.1:${PG_PORT}:5432" \
  -e POSTGRES_DB=odp_score_browser_devfix707 \
  -e POSTGRES_USER=synthetic_browser \
  -e POSTGRES_PASSWORD=synthetic-browser-disposable-only \
  postgis/postgis:16-3.5 >/dev/null

for i in $(seq 1 40); do
  if docker exec "$CONTAINER" pg_isready -U synthetic_browser -d odp_score_browser_devfix707 >/dev/null 2>&1; then
    break
  fi
  if [[ "$i" -eq 40 ]]; then echo "[e2e] postgres failed to become ready" >&2; exit 1; fi
  sleep 1
done

DB_URL="postgresql://synthetic_browser:synthetic-browser-disposable-only@127.0.0.1:${PG_PORT}/odp_score_browser_devfix707"

cd "$WORKTREE_ROOT"
MLFLOW_DISABLE_AGENT_HINT=1 \
ODP_SCORE_BROWSER_MODE=isolated-synthetic \
ODP_SCORE_BROWSER_DATABASE_URL="$DB_URL" \
ODP_SCORE_BROWSER_CONTROL_KEY="synthetic-browser-control-20261013-local-only" \
ODP_INTAKE_SCORE_ATTEMPT_SIGNING_KEY="synthetic-browser-attempt-key-20261013-local-only" \
ODP_INTAKE_SCORE_RETRY_POLICY_JSON='{"policy_id":"synthetic-local-score-retry-v1","version":1,"max_attempts":5,"backoff_seconds":[10,30,120,600]}' \
ODP_PRODUCT_MODE=poc \
ODP_DEPLOY_ENV=e2e \
ODP_AUDIT_WORM_SINK_URI="file://${AUDIT_DIR}" \
  "$PY" -m uvicorn tests.support.intake_score_browser_server:app \
  --host 127.0.0.1 --port "$API_PORT" >"$API_LOG" 2>&1 &
API_PID=$!

for i in $(seq 1 60); do
  if curl -sf "http://127.0.0.1:${API_PORT}/_synthetic/health" >/dev/null 2>&1; then
    break
  fi
  if ! kill -0 "$API_PID" 2>/dev/null; then
    echo "[e2e] api exited early:" >&2; tail -n 60 "$API_LOG" >&2; exit 1
  fi
  if [[ "$i" -eq 60 ]]; then
    echo "[e2e] api failed readiness:" >&2; tail -n 60 "$API_LOG" >&2; exit 1
  fi
  sleep 1
done
echo "[e2e] api ready"

if [[ -f "$WORKTREE_ROOT/apps/web/.next/standalone/apps/web/server.js" ]]; then
  echo "[e2e] starting standalone production web server"
  NODE_ENV=production \
  PORT="$WEB_PORT" \
  HOSTNAME=127.0.0.1 \
  ODP_API_BASE_URL="http://127.0.0.1:${API_PORT}" \
  ODP_DATA_BINDING_MODE=fixture \
  ODP_PRODUCT_MODE=poc \
  ODP_DEPLOY_ENV=e2e \
  ODP_E2E_MODE=true \
    node "$WORKTREE_ROOT/apps/web/.next/standalone/apps/web/server.js" >"$WEB_LOG" 2>&1 &
  WEB_PID=$!
else
  echo "[e2e] starting next start production web server"
  NODE_ENV=production \
  ODP_API_BASE_URL="http://127.0.0.1:${API_PORT}" \
  ODP_DATA_BINDING_MODE=fixture \
  ODP_PRODUCT_MODE=poc \
  ODP_DEPLOY_ENV=e2e \
  ODP_E2E_MODE=true \
    npx --workspace=@oday-plus/web next start -H 127.0.0.1 -p "$WEB_PORT" >"$WEB_LOG" 2>&1 &
  WEB_PID=$!
fi

for i in $(seq 1 90); do
  if curl -sf "http://127.0.0.1:${WEB_PORT}/operator?ws=network" >/dev/null 2>&1; then
    break
  fi
  if ! kill -0 "$WEB_PID" 2>/dev/null; then
    echo "[e2e] web exited early:" >&2; tail -n 60 "$WEB_LOG" >&2; exit 1
  fi
  if [[ "$i" -eq 90 ]]; then
    echo "[e2e] web failed readiness:" >&2; tail -n 60 "$WEB_LOG" >&2; exit 1
  fi
  sleep 1
done
echo "[e2e] web ready; running affected Playwright tests"

ODP_PLAYWRIGHT_REUSE_EXISTING=1 \
ODP_PLAYWRIGHT_API_HEALTH_URL="http://127.0.0.1:${API_PORT}/_synthetic/health" \
ODP_SCORE_BROWSER_API_URL="http://127.0.0.1:${API_PORT}" \
ODP_SCORE_BROWSER_WEB_URL="http://127.0.0.1:${WEB_PORT}" \
OPSBOARD_PORT="$WEB_PORT" \
ODP_API_PORT="$API_PORT" \
ODP_API_BASE_URL="http://127.0.0.1:${API_PORT}" \
  npx playwright test tests/e2e/operator-network-assisted-intake.spec.ts \
  --project=chromium --workers=1 --retries=0 --trace=on --reporter=list,json --output="$SCRATCH/pw-out" \
  --grep "retained correct and decide writes carry retry-stable idempotency keys|retained decisions and corrections survive page reload and a fresh browser context"
```

</details>
