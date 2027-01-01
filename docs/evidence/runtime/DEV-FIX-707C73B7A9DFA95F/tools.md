## DEV-FIX-707C73B7A9DFA95F 可重跑工具（適用 58612a9d7d 對 b44a0bb8b8）

共用問題 listing-history-read-contention，原卡 ODP-P10-GANTT-VIEW-TOGGLE-CONTRAST-261227。結果與結論見 evidence.md。

| 檔案 | 用途 | sha256 |
|---|---|---|
| compare.sh | 完整入口：取出兩版、依 lockfile 建環境、產生資料、依序執行、對帳 | `5e7c00575c37f774ba495c04cf736732fedf7e26d08c042d0a61a605d00b92c5` |
| seed_bench.py | 只由原始碼產生兩份輸入檔，`_seed_db` 為原函式原文 | `96926e104541961d3ad32a29ff7b8f55f9fefc77c76425b041372f7de8b5e78a` |
| bench2.py | 與 8284228819 相同，未改 | `f52054656a79886af9d7add9c23c5137ddb21138cd56a7aa57c1949f610542ce` |
| reconcile.py | 同一入口對帳 JSON／CSV 的末次有效同輪配對、負載與五秒成功，於任何輸出前拒絕空來源、跨來源撞名與同輪重複 last_valid，含 `--self-test` | `10f913995183512bf3d6c59098661dd9b47078a1ef41717b2b820be034b077cd` |
| run_e2e.sh | 兩個指定瀏覽器案例的執行腳本，原檔未改 | `4e4ea24da9b700fae1f65fb22160c63b7a27cabf39bdc26923fb77ab1e0a1848` |

由本檔還原並執行（需要 git、uv 與 repo clone，不需要任何既有暫存檔）。extract.py 只接受上表檔名，任何雜湊不符即停止且不寫檔：

```bash
set -e
python3 extract.py tools.md "$PWD/bench"
python3 "$PWD/bench/reconcile.py" --self-test
python3 "$PWD/bench/reconcile.py" original-requests.csv rebuild-requests.csv
bash "$PWD/bench/compare.sh" <repo clone> "$PWD/work"
```

每個 CLI 來源須有請求資料；空目錄、零請求 JSON、空 CSV 或僅表頭 CSV 會指出缺件並 exit 2，與有效來源混讀也拒絕。每個 dataset 標籤只能來自一個 CLI 來源；不同來源標籤相同（含同名 out 目錄、同名無標籤 CSV、保留標籤的匯出重讀）明確拒絕為 ambiguous dataset，exit 2，不輸出部分報表或 CSV。目錄名稱／檔名只是顯示標籤，不作為合併來源的依據。同一 `(dataset, run, scenario, round)` 的 history 若有多筆 `last_valid=1`，無論是否缺少對照 run，皆在 `read_sources → validate` 階段重用 `select_history` 唯一性規則並於寫入任何 stdout 或 CSV 前拒絕（exit 2、stdout 空白、不建立或覆寫目標 CSV）。單一來源內的既有配對與多 dataset CSV 匯出重讀維持不變；來源拆開後不能靠原標籤重新合併。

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
"""Reconcile raw bench2 JSON or retained CSV; never combine datasets or rounds.

python reconcile.py <JSON directory | CSV> ... [--csv output.csv]
python reconcile.py --self-test
Legacy CSV timings are rounded observations, not recovered raw precision.
Every source must contain requests. Dataset labels must belong to exactly one
source per invocation, including exported CSV; ambiguous inputs are refused.
Duplicate last_valid history rows within a (dataset, run, scenario, round) are
refused before any stdout or CSV output, even when comparison runs are absent.
"""
import argparse
import csv
import json
import re
import statistics
import unittest
from decimal import Decimal, InvalidOperation
from pathlib import Path

LIMIT = Decimal(5000)
LEGACY_COLUMNS = ("run,rid,last_valid,cancel_attempted,client,client_status,client_ms,server_status,server_finished,server_ms,"
                  "snapshot_calls,fetch_ms,visibility_ms,assemble_ms,decide_ms,load_ms,build_ms").split(",")
COLUMNS = ["dataset", *LEGACY_COLUMNS, "server_observed", "timing_precision"]
SERVER_COLUMNS = LEGACY_COLUMNS[7:]
SCENARIOS = (("s", "standalone"), ("o", "overlap"), ("r", "rapid"))
COMPARISONS = (("base-keep", "fixed-cancel"), ("base-keep", "fixed-keep"), ("base-cancel", "fixed-cancel"))


def from_json(path, dataset):
    for r in json.loads(path.read_text())["requests"]:
        s = r["server"]
        row = dict(dataset=dataset, run=path.stem, rid=r["rid"], last_valid=int(r["last_valid"]),
                   cancel_attempted=int(r["cancel_attempted"]), client=r["client"],
                   client_status=r["status"] if r["status"] is not None else "", client_ms=r["ms"],
                   server_observed=int(s is not None), timing_precision="raw")
        row.update(dict.fromkeys(SERVER_COLUMNS, ""))
        if s is not None:
            ms = s.get("ms", {})
            row.update(server_status=s.get("status") if s.get("status") is not None else "",
                       server_finished=int(s["finished"]) if "finished" in s else "",
                       server_ms=ms.get("server_total", ""), snapshot_calls=s.get("calls", {}).get("snapshot", 0),
                       fetch_ms=ms.get("snapshot", 0) + ms.get("get_listing", 0),
                       **{out: ms.get(phase, 0) for out, phase in (("visibility_ms", "visibility"),
                          ("assemble_ms", "assemble"), ("decide_ms", "decide"),
                          ("load_ms", "state_load"), ("build_ms", "service_build"))})
        yield {k: str(v) for k, v in row.items()}


def number(value):
    try:
        n = Decimal(value)
        return n if n.is_finite() and n >= 0 else None
    except (InvalidOperation, TypeError):
        return None


def accepted(row):
    # Old CSV has no explicit flag. Any retained server field proves a record
    # existed, even when no response header or finished timestamp was observed.
    explicit = row.get("server_observed", "")
    if explicit:
        return explicit == "1"
    # The original CSV exporter used this sentinel plus synthetic zero phase
    # cells for server=None. It is NOT an HTTP status or an acceptance record.
    if row.get("server_status") == "not_received":
        if row.get("server_finished") or any(row.get(k, "") not in ("", "0") for k in SERVER_COLUMNS[2:]):
            raise ValueError("contradictory legacy absent-server record")
        return False
    return any(row.get(k, "") != "" for k in SERVER_COLUMNS)


def outcome(row):
    if row.get("client") == "cancelled":
        return "cancelled"
    if row.get("client") != "http" or not row.get("client_status"):
        return "unknown-terminal"
    if row["client_status"] != "200":
        return "non-200"
    elapsed = number(row.get("client_ms", ""))
    if elapsed is None:
        return "unknown-time"
    if row.get("timing_precision") == "raw":
        return "pass" if elapsed < LIMIT else "late"
    # Python round to integer lost up to 0.5ms. Do not invent those digits.
    if elapsed + Decimal("0.5") < LIMIT:
        return "pass"
    if elapsed - Decimal("0.5") >= LIMIT:
        return "late"
    return "unknown-boundary"


def validate(records):
    index, history_groups = {}, {}
    for r in records:
        key = (r["dataset"], r["run"], r["rid"])
        if key in index:
            raise ValueError(f"duplicate request key: {key}")
        index[key] = r
        if r["rid"] != "warm" and not re.fullmatch(r"[sor][0-4]-(?:d|h[0-5])", r["rid"]):
            raise ValueError(f"unexpected request id: {key}")
        if not re.fullmatch(r"[1-9][0-9]*-(?:base|fixed)-(?:keep|cancel)", r["run"]):
            raise ValueError(f"unexpected run: {key}")
        accepted(r)
        if "-h" in r["rid"]:
            history_groups.setdefault((r["dataset"], r["run"], r["rid"][0], r["rid"][1]), []).append(r)
    for rows in history_groups.values():
        select_history(rows)
    return index


def read_sources(sources):
    records, owners = [], {}
    for source in map(Path, sources):
        rows = []
        if source.is_dir():
            for path in sorted(source.glob("*.json")):
                part = list(from_json(path, source.name))
                if not part:
                    raise ValueError(f"missing requests: {path}")
                rows.extend(part)
        else:
            with source.open() as f:
                for row in csv.DictReader(f):
                    row.setdefault("dataset", source.stem)
                    row.setdefault("timing_precision", "rounded")
                    row.setdefault("server_observed", "")
                    rows.append(row)
        if not rows:
            raise ValueError(f"missing requests: {source}")
        labels = {row["dataset"] for row in rows}
        if any(not label or not label.strip() for label in labels):
            raise ValueError(f"missing dataset label: {source}")
        # A label is a display name, not proof that two inputs are one run.
        # Refuse even complementary request keys and CSV exported separately.
        for label in sorted(labels):
            if label in owners:
                raise ValueError(f"ambiguous dataset {label!r}: {owners[label]} and {source.resolve()}")
            owners[label] = source.resolve()
        validate(rows)
        records.extend(rows)
    validate(records)
    return records


def select_history(rows):
    last = [r for r in rows if r["last_valid"] == "1"]
    if len(last) > 1:
        raise ValueError(f"multiple last_valid: {[(r['dataset'], r['run'], r['rid']) for r in last]}")
    return last[0] if last else None


def table(headers):
    print("| " + " | ".join(headers) + " |")
    print("|" + "---|" * len(headers))


def terminal(row):
    if row is None:
        return "MISSING"
    server = f"{row.get('server_status') or '?'}/finished={row.get('server_finished') or '?'}" if accepted(row) else "unobserved"
    return f"{row['client']}:{row['client_status'] or '?'};srv:{server}"


def render(records):
    index = validate(records)
    datasets = sorted({r["dataset"] for r in records})
    print("Timing: raw JSON retains unrounded ms; legacy CSV is rounded; HTTP 200 AND <5000ms required.")
    print("Server acceptance = observed record; completion = finished; absent record = unknown (NOT proven unreceived).")
    print("All-request load below excludes warm-up. Phase medians are LOAD only, not last_valid comparisons.\n")
    table(["dataset", "run", "scenario", "decide pass/issued", "decide late/non200/unknown", "history issued/attempt/cancel/http200/unknown",
           "history accepted/finished/finished200/unobserved", "snapshots", "fetch/visibility/assemble medians ms"])
    for dataset in datasets:
        own = [r for r in records if r["dataset"] == dataset]
        totals = {}
        for run in sorted({r["run"] for r in own}):
            for prefix, scenario in SCENARIOS:
                rows = [r for r in own if r["run"] == run and r["rid"].startswith(prefix)]
                decide = [r for r in rows if r["rid"].endswith("-d")]
                history = [r for r in rows if "-h" in r["rid"]]
                server = [r for r in history if accepted(r)]
                results = [outcome(r) for r in decide]
                passed = results.count("pass")
                counts = totals.setdefault(run.split("-", 1)[1], [0, 0])
                counts[0] += passed
                counts[1] += len(decide)
                def median(key):
                    values = [n for r in server if (n := number(r[key])) is not None]
                    return f"{statistics.median(values):.2f}" if values else "-"
                print(f"| {dataset} | {run} | {scenario} | {passed}/{len(decide)} | "
                      f"{results.count('late')}/{results.count('non-200')}/{sum(x.startswith('unknown') for x in results)} | "
                      f"{len(history)}/{sum(r['cancel_attempted'] == '1' for r in history)}/{sum(r['client'] == 'cancelled' for r in history)}/"
                      f"{sum(r['client'] == 'http' and r['client_status'] == '200' for r in history)}/{sum(r['client'] == 'unknown' for r in history)} | "
                      f"{len(server)}/{sum(r['server_finished'] == '1' for r in server)}/"
                      f"{sum(r['server_finished'] == '1' and r['server_status'] == '200' for r in server)}/{len(history)-len(server)} | "
                      f"{sum(int(r['snapshot_calls'] or 0) for r in server)} | {median('fetch_ms')}/{median('visibility_ms')}/{median('assemble_ms')} |")
        print(f"\n{dataset} totals (pass/issued): " + ", ".join(f"{k}={a}/{b}" for k, (a, b) in sorted(totals.items())))
        for r in own:
            if r["rid"].endswith("-d") and outcome(r) != "pass":
                print(f"- {dataset}/{r['run']}/{r['rid']}: {outcome(r)}; {terminal(r)}; client={r['client_ms']}ms, "
                      f"server={r['server_ms']}, load={r['load_ms']}, build={r['build_ms']}, decide={r['decide_ms']}")
        print()
    print("\n## Matched last_valid + same-round decide (no cross-dataset/batch/request pairing)")
    print("Each side: history rid; client/server terminal; fetch/visibility/assemble ms; snapshot calls; "
          "decide rid; client/server terminal; client/decide-body ms; pass/issued.")
    print("Standalone has no history by design. Missing comparison runs are reported, never borrowed from another batch.")
    table(["dataset/batch", "comparison A:B", "scenario/round", "A", "B", "pair"])
    for dataset in datasets:
        own = [r for r in records if r["dataset"] == dataset]
        runs = {r["run"] for r in own}
        for batch in sorted({int(run.split("-", 1)[0]) for run in runs}):
            for mode_a, mode_b in COMPARISONS:
                run_a, run_b = f"{batch}-{mode_a}", f"{batch}-{mode_b}"
                missing = [run for run in (run_a, run_b) if run not in runs]
                if missing:
                    print(f"| {dataset}/{batch} | {mode_a}:{mode_b} | ALL | - | - | MISSING RUN {','.join(missing)} |")
                    continue
                for prefix, scenario in SCENARIOS:
                    for round_ in range(5):
                        sides = []
                        selected = []
                        for run in (run_a, run_b):
                            d = index.get((dataset, run, f"{prefix}{round_}-d"))
                            history = [r for r in own if r["run"] == run and r["rid"].startswith(f"{prefix}{round_}-h")]
                            h = select_history(history)
                            selected.append(h)
                            issues = ([] if d else ["decide"]) + ([] if h or prefix == "s" else ["last_valid"])
                            if issues:
                                sides.append("MISSING " + ",".join(issues))
                                continue
                            hs = (f"{h['rid']};{terminal(h)};{h['fetch_ms']}/{h['visibility_ms']}/{h['assemble_ms']};snap={h['snapshot_calls'] or '?'}"
                                  if h else "no-history")
                            sides.append(f"{hs}; {d['rid']};{terminal(d)};{d['client_ms']}/{d['decide_ms']};{int(outcome(d) == 'pass')}/1({outcome(d)})")
                        pair = "MISSING" if any(s.startswith("MISSING") for s in sides) else "matched"
                        if prefix != "s" and all(selected) and selected[0]["rid"] != selected[1]["rid"]:
                            pair = "MISMATCH request sequence (not comparable)"
                        print(f"| {dataset}/{batch} | {mode_a}:{mode_b} | {scenario}/{round_} | {sides[0]} | {sides[1]} | {pair} |")


class ReconciliationTests(unittest.TestCase):
    def row(self, **changes):
        row = dict(dict.fromkeys(COLUMNS, ""), dataset="test", run="1-base-keep", rid="r0-h5", last_valid="1",
                   client="http", client_status="200", client_ms="4999.9", timing_precision="raw")
        row.update(changes)
        return row

    def test_raw_deadline_and_failure(self):
        for ms, expected in (("4999.9", "pass"), ("5000", "late"), ("5000.1", "late")):
            r = self.row(); r["client_ms"] = ms
            self.assertEqual(outcome(r), expected)
        for changes, expected in (({"client_status": "503", "client_ms": "1"}, "non-200"),
                                  ({"client": "unknown", "client_status": ""}, "unknown-terminal"),
                                  ({"client": "cancelled", "client_status": ""}, "cancelled"),
                                  ({"client_ms": "NaN"}, "unknown-time")):
            r = self.row(); r.update(changes)
            self.assertEqual(outcome(r), expected)

    def test_legacy_precision(self):
        r = self.row(); r["timing_precision"] = "rounded"
        for ms, expected in (("4999", "pass"), ("5000", "unknown-boundary"), ("5001", "late")):
            r["client_ms"] = ms
            self.assertEqual(outcome(r), expected)

    def test_acceptance_without_headers_or_finish(self):
        r = self.row(); r.update(server_observed="1", server_finished="0")
        self.assertTrue(accepted(r)); self.assertIn("finished=0", terminal(r))
        r["server_observed"] = ""  # legacy record with no HTTP status
        self.assertTrue(accepted(r))
        r["server_finished"] = ""
        self.assertFalse(accepted(r)); self.assertIn("unobserved", terminal(r))
        r.update(dict.fromkeys(SERVER_COLUMNS[2:], "0"), server_status="not_received")
        self.assertFalse(accepted(r))
        r["server_finished"] = "1"
        with self.assertRaisesRegex(ValueError, "contradictory"):
            accepted(r)

    def test_duplicate_and_dataset_isolation(self):
        a = self.row(); b = dict(a)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            validate([a, b])
        b["dataset"] = "other"
        self.assertEqual(len(validate([a, b])), 2)
        b["dataset"] = "test"; b["rid"] = "r0-h4"
        with self.assertRaisesRegex(ValueError, "multiple last_valid"):
            select_history([a, b])
        with self.assertRaisesRegex(ValueError, "multiple last_valid"):
            validate([a, b])
        self.assertIsNone(select_history([]))
        # Cross-round, cross-scenario, cross-run and cross-dataset last_valid stay isolated.
        isolated = [
            self.row(dataset="test", run="1-fixed-cancel", rid="r0-h5", last_valid="1"),
            self.row(dataset="test", run="1-fixed-cancel", rid="r1-h5", last_valid="1"),
            self.row(dataset="test", run="1-fixed-cancel", rid="o0-h2", last_valid="1"),
            self.row(dataset="test", run="1-base-keep", rid="r0-h5", last_valid="1"),
            self.row(dataset="other", run="1-fixed-cancel", rid="r0-h5", last_valid="1"),
        ]
        self.assertEqual(len(validate(isolated)), 5)

    def test_json_precision_and_observation(self):
        import tempfile
        raw = {"rid": "r0-d", "last_valid": False, "cancel_attempted": False, "client": "http", "status": 200,
               "ms": 4999.9, "server": {"ms": {}, "calls": {}, "status": None, "finished": False}}
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "1-base-keep.json"
            p.write_text(json.dumps({"requests": [raw]}))
            row = next(from_json(p, "raw"))
            self.assertEqual(row["client_ms"], "4999.9")
            self.assertEqual(outcome(row), "pass"); self.assertTrue(accepted(row))
            raw["server"] = None
            p.write_text(json.dumps({"requests": [raw]}))
            self.assertFalse(accepted(next(from_json(p, "raw"))))

    def test_render_success_denominator_and_load(self):
        import contextlib
        import io
        rows = [self.row(rid=f"s{i}-d", client_ms=ms, client_status=status, client=client, last_valid="0")
                for i, (ms, status, client) in enumerate((("4999.9", "200", "http"), ("5000", "200", "http"),
                    ("5000.1", "200", "http"), ("1", "503", "http"), ("1", "", "unknown")))]
        rows += [self.row(rid="r0-h0", client="cancelled", client_status="", server_observed="1", server_finished="0", last_valid="0"),
                 self.row(rid="r0-h5", client="cancelled", client_status="", server_observed="0")]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            render(rows)
        text = out.getvalue()
        self.assertIn("| standalone | 1/5 | 2/1/1 |", text)
        self.assertIn("| 2/0/2/0/0 | 1/0/0/1 |", text)

    def test_render_missing_and_same_round(self):
        import contextlib
        import io
        rows = []
        for mode in ("base-keep", "fixed-cancel"):
            for rid in ("r0-h5", "r0-d"):
                r = self.row(); r.update(run="1-" + mode, rid=rid, last_valid=str(int("-h" in rid)))
                rows.append(r)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            render(rows)
        text = out.getvalue()
        self.assertIn("| rapid/0 |", text); self.assertIn("| matched |", text)
        self.assertIn("MISSING decide,last_valid", text); self.assertIn("MISSING RUN 1-fixed-keep", text)
        rows[-2]["rid"] = "r0-h4"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            render(rows)
        self.assertIn("MISMATCH request sequence", out.getvalue())


    def write_csv(self, path, rows, columns=COLUMNS):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="") as f:
            writer = csv.DictWriter(f, columns, extrasaction="ignore", lineterminator="\n")
            writer.writeheader(); writer.writerows(rows)

    def cli(self, *args):
        import subprocess
        import sys
        return subprocess.run([sys.executable, str(Path(__file__).resolve()), *map(str, args)],
                              capture_output=True, text=True, timeout=30)

    def complementary_rows(self, mode):
        rows = []
        for prefix, _ in SCENARIOS:
            for round_ in range(5):
                rows.append(self.row(run="1-" + mode, rid=f"{prefix}{round_}-d", last_valid="0"))
                if prefix != "s":
                    rows.append(self.row(run="1-" + mode, rid=f"{prefix}{round_}-h{2 if prefix == 'o' else 5}"))
        return rows

    def test_cli_complementary_csv_sources_and_export(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for columns in (COLUMNS, LEGACY_COLUMNS):
                paths, exports = [], []
                for side, mode in (("a", "base-keep"), ("b", "fixed-cancel")):
                    path = root / side / "out.csv"
                    self.write_csv(path, self.complementary_rows(mode), columns)
                    export = root / side / "export.csv"
                    result = self.cli(path, "--csv", export)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("| matched |", result.stdout)
                    paths.append(path); exports.append(export)
                for inputs in (paths, exports):
                    result = self.cli(*inputs, "--csv", root / "rejected.csv")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("ambiguous dataset", result.stderr)
                    self.assertIn(str(inputs[0].resolve()), result.stderr)
                    self.assertIn(str(inputs[1].resolve()), result.stderr)
                    self.assertNotIn("| matched |", result.stdout)
                    self.assertFalse((root / "rejected.csv").exists())

    def test_cli_same_named_json_directories_and_export(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths, exports = [], []
            for side, mode in (("a", "base-keep"), ("b", "fixed-cancel")):
                path = root / side / "out"
                path.mkdir(parents=True)
                raw = [{"rid": r["rid"], "last_valid": r["last_valid"] == "1", "cancel_attempted": False,
                        "client": "http", "status": 200, "ms": 4999.9, "server": None}
                       for r in self.complementary_rows(mode)]
                (path / f"1-{mode}.json").write_text(json.dumps({"requests": raw}))
                export = path.parent / "export.csv"
                result = self.cli(path, "--csv", export)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("| matched |", result.stdout)
                paths.append(path); exports.append(export)
            for inputs in (paths, exports):
                result = self.cli(*inputs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ambiguous dataset 'out'", result.stderr)
                self.assertNotIn("| matched |", result.stdout)

    def test_cli_empty_sources_alone_and_mixed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            valid = root / "valid.csv"
            self.write_csv(valid, [self.row()])
            empty_dir = root / "empty"
            empty_dir.mkdir()
            zero_json = root / "zero"
            zero_json.mkdir()
            zero_file = zero_json / "1-base-keep.json"
            zero_file.write_text('{"requests": []}')
            header = root / "header.csv"
            self.write_csv(header, [])
            blank = root / "blank.csv"
            blank.touch()
            for source, missing in ((empty_dir, empty_dir), (zero_json, zero_file), (header, header), (blank, blank)):
                for inputs in ((source,), (source, valid), (valid, source)):
                    result = self.cli(*inputs)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"missing requests: {missing}", result.stderr)
                    self.assertEqual(result.stdout, "")
            # A populated directory must not hide an empty JSON part either.
            (zero_json / "1-fixed-cancel.json").write_text(json.dumps({"requests": [
                {"rid": "r0-d", "last_valid": False, "cancel_attempted": False,
                 "client": "http", "status": 200, "ms": 1, "server": None}]}))
            self.assertIn(f"missing requests: {zero_file}", self.cli(zero_json).stderr)

    def test_cli_single_source_pairing_and_duplicate_keys(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path, export = root / "input.csv", root / "export.csv"
            rows = self.complementary_rows("base-keep") + self.complementary_rows("fixed-cancel")
            self.write_csv(path, rows)
            result = self.cli(path, "--csv", export)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("| matched |"), 15)
            restored = self.cli(export)
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(restored.stdout, result.stdout)
            self.write_csv(path, rows + [rows[0]])
            result = self.cli(path)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("duplicate request key", result.stderr)

    def write_json_run(self, directory, run_name, rows):
        directory.mkdir(parents=True, exist_ok=True)
        payload = {"requests": [
            {"rid": r["rid"], "last_valid": r["last_valid"] == "1", "cancel_attempted": False,
             "client": r["client"], "status": int(r["client_status"]) if r["client_status"] else None,
             "ms": float(r["client_ms"]), "server": None}
            for r in rows
        ]}
        (directory / f"{run_name}.json").write_text(json.dumps(payload))

    def test_cli_duplicate_last_valid_rejected_before_output(self):
        import tempfile
        sentinel = "keep-existing-csv\n"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bad_rows = [
                self.row(dataset="bad", run="1-fixed-cancel", rid="r0-h4", last_valid="1"),
                self.row(dataset="bad", run="1-fixed-cancel", rid="r0-h5", last_valid="1"),
            ]
            pair_rows = [self.row(dataset="bad", run="1-base-keep", rid="r0-h5", last_valid="1")]
            valid_json = root / "valid-json"
            self.write_json_run(valid_json, "1-fixed-cancel", [self.row(dataset="valid-json", run="1-fixed-cancel", rid="r0-h5", last_valid="1")])
            valid_csv = root / "valid-csv.csv"
            self.write_csv(valid_csv, [self.row(dataset="valid-csv", run="1-fixed-cancel", rid="r0-h5", last_valid="1")])

            cases = []
            for label, with_pair in (("json-no-pair", False), ("json-with-pair", True)):
                d = root / label
                self.write_json_run(d, "1-fixed-cancel", bad_rows)
                if with_pair:
                    self.write_json_run(d, "1-base-keep", pair_rows)
                cases.append((label, d))
            for col_name, cols in (("full", COLUMNS), ("legacy", LEGACY_COLUMNS)):
                for label, with_pair in ((f"csv-{col_name}-no-pair", False), (f"csv-{col_name}-with-pair", True)):
                    p = root / f"{label}.csv"
                    self.write_csv(p, bad_rows + (pair_rows if with_pair else []), cols)
                    cases.append((label, p))

            invocations = [(label, (src,)) for label, src in cases]
            # Mixed multi-source in both orders: JSON+JSON, CSV+CSV, JSON+CSV.
            for bad_src in (root / "json-no-pair", root / "json-with-pair"):
                invocations.append((f"{bad_src.name}+valid-json", (bad_src, valid_json)))
                invocations.append((f"valid-json+{bad_src.name}", (valid_json, bad_src)))
                invocations.append((f"{bad_src.name}+valid-csv", (bad_src, valid_csv)))
                invocations.append((f"valid-csv+{bad_src.name}", (valid_csv, bad_src)))
            for bad_src in (root / "csv-full-no-pair.csv", root / "csv-full-with-pair.csv"):
                invocations.append((f"{bad_src.stem}+valid-csv", (bad_src, valid_csv)))
                invocations.append((f"valid-csv+{bad_src.stem}", (valid_csv, bad_src)))
                invocations.append((f"{bad_src.stem}+valid-json", (bad_src, valid_json)))
                invocations.append((f"valid-json+{bad_src.stem}", (valid_json, bad_src)))

            for idx, (label, inputs) in enumerate(invocations):
                new_csv = root / f"absent-{idx}.csv"
                existing_csv = root / f"existing-{idx}.csv"
                existing_csv.write_text(sentinel)
                for target, is_existing in ((new_csv, False), (existing_csv, True)):
                    with self.subTest(case=label, existing=is_existing):
                        result = self.cli(*inputs, "--csv", target)
                        self.assertNotEqual(result.returncode, 0, f"{label}: expected nonzero")
                        self.assertIn("multiple last_valid", result.stderr)
                        self.assertEqual(result.stdout, "")
                        if is_existing:
                            self.assertEqual(target.read_text(), sentinel)
                        else:
                            self.assertFalse(target.exists())

    def test_cli_valid_missing_comparison_and_cross_round_isolation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "single.csv"
            export = root / "export.csv"
            rows = [
                self.row(dataset="single", run="1-fixed-cancel", rid="r0-h5", last_valid="1"),
                self.row(dataset="single", run="1-fixed-cancel", rid="r1-h5", last_valid="1"),
                self.row(dataset="single", run="1-fixed-cancel", rid="o0-h2", last_valid="1"),
            ]
            self.write_csv(src, rows)
            result = self.cli(src, "--csv", export)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("MISSING RUN 1-base-keep", result.stdout)
            self.assertEqual(result.stdout.count("| matched |"), 0)
            reread = self.cli(export)
            self.assertEqual(reread.returncode, 0, reread.stderr)
            self.assertEqual(reread.stdout, result.stdout)


def main():
    import contextlib
    import io
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="*")
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ReconciliationTests)
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    if not args.sources:
        parser.error("at least one source required")
    try:
        records = read_sources(args.sources)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            render(records)
        if args.csv:
            with args.csv.open("w", newline="") as f:
                writer = csv.DictWriter(f, COLUMNS, lineterminator="\n")
                writer.writeheader(); writer.writerows(records)
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.error(str(error))
    sys.stdout.write(out.getvalue())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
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
