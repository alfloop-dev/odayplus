"""Exclusive 180 s A/B of the official geo inventories: baseline view against shipped view.

Two baselines: the pre-#2230/#2277 views, and the SQL of #2277 itself on data with
the totals DEV reported when that SQL still timed out (RECEIPT_CASES).

The file name keeps this out of every ordinary run: `python_files = ["test_*.py"]`
means pytest only collects it when the path is given explicitly. Run it alone,
against a PostgreSQL 16 server nothing else uses:

    INTAKE_TEST_DATABASE_URL=<dedicated PG16> uv run pytest \\
        tests/integration/benchmark_model_ready_geo_inventory.py

It measures wall clock, so it fails under parallel workers or on a server with
other clients instead of reporting a number they distorted.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import time
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest

from product_ops.modeling.contracts import MODEL_SPECS
from product_ops.modeling.install_views import ModelReadyViewInstaller
from product_ops.modeling.storage import INVENTORY_STATEMENT_TIMEOUT_MS, ModelReadyDataError
from tests.integration.test_model_ready_geo_views import (
    _assert_heatzone_sets_are_shared,
    _at,
    _fixed_clock,
    _id,
    _install_legacy_candidate_site_view,
    _install_legacy_heatzone_training_view,
    _install_minimal_authoritative_schema,
    _install_sitescore_indexes,
    _pin_pg16_benchmark_settings,
    _PsycopgInstallationClient,
    _run_instrumented_inventory,
    _seed_sitescore_benchmark_dataset,
    _summarize_explain_plan,
)


def _require_no_other_clients(connection) -> None:
    # This run's own closed connections take a moment to leave pg_stat_activity.
    deadline = time.monotonic() + 5
    while others := connection.execute(
        """
        SELECT datname, usename, application_name, client_addr::text
        FROM pg_stat_activity
        WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
        """
    ).fetchall():
        if time.monotonic() < deadline:
            time.sleep(0.1)
            continue
        pytest.fail(f"The 180 s benchmark needs a PostgreSQL server of its own; found {others}")


@pytest.fixture
def exclusive_pg16_db(request):
    """A scratch database on a PostgreSQL 16 server that no other client uses."""
    if os.environ.get("PYTEST_XDIST_WORKER"):
        pytest.fail("The 180 s benchmark must own its runner; run it without pytest-xdist")
    database = request.getfixturevalue("intake_blank_db")
    with database.connect() as connection:
        version = int(connection.execute("SHOW server_version_num").fetchone()[0])
        if version // 10_000 != 16:
            pytest.fail(f"The 180 s benchmark needs PostgreSQL 16, got {version}")
        _require_no_other_clients(connection)
    yield database
    # A client that joined during the run would have distorted the timings.
    with database.connect() as connection:
        _require_no_other_clients(connection)


# SiteScore: about five stores per cell and heavy repeated store lineage.
# HeatZone: the size of the DEV data that timed out (765 stores, 32704 orders,
# about 190 order days), spread over every day so each cell-day has windows.
SCENARIOS = {
    "sitescore": {
        "install_legacy": _install_legacy_candidate_site_view,
        "seed": {
            "stores_per_tenant": 96,
            "txns_per_store": 100,
            "extra_store_lineage_per_store": 60,
        },
        "rows": 4 * 96,
    },
    "heatzone": {
        "install_legacy": _install_legacy_heatzone_training_view,
        "seed": {
            "stores_per_tenant": 192,
            "txns_per_store": 43,
            "extra_store_lineage_per_store": 5,
            "cells_per_tenant": 64,
            "txn_day_stride": 5,
        },
        # Half of the stores open on the first order day and fill all 64 cells,
        # so each cell has a row for each of the 189 later days.
        "rows": 4 * 64 * 189,
    },
}


@pytest.mark.performance
@pytest.mark.parametrize("model_key", tuple(SCENARIOS))
def test_geo_view_reproduces_180s_baseline_timeout_and_candidate_completion(
    exclusive_pg16_db, record_property, model_key
) -> None:
    """Reproduce baseline cancellation at 180000ms and candidate completion via official inventory."""
    spec = MODEL_SPECS[model_key]
    scenario = SCENARIOS[model_key]
    install_legacy = scenario["install_legacy"]
    num_tenants = 4

    with exclusive_pg16_db.connect() as connection:
        settings = _pin_pg16_benchmark_settings(connection)
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        client = _PsycopgInstallationClient(connection)
        install_result = ModelReadyViewInstaller(client).install()
        shipped_sha = install_result["sql_sha256"]

        dataset = _seed_sitescore_benchmark_dataset(
            connection,
            start_day=date(2025, 1, 1),
            num_days=190,
            num_tenants=num_tenants,
            include_edge_cases=False,
            candidate_open_offset=95,
            **scenario["seed"],
        )

        with _fixed_clock(connection) as fixed_clock:
            # 1. Baseline (the pre-change view) via official inventory must genuinely cancel in stats_sql at 180000ms.
            legacy_sha = install_legacy(client)
            assert _pin_pg16_benchmark_settings(connection) == settings
            legacy_run = _run_instrumented_inventory(client, spec, via_release=True)
            # Record before asserting: a baseline that finishes early must leave its real timings.
            record_property(
                f"{model_key}_inventory_180s_baseline",
                json.dumps(
                    {
                        "settings": settings,
                        "fixed_clock": fixed_clock.isoformat(),
                        "dataset": dataset,
                        "installer_sha256": legacy_sha,
                        "total_inventory_ms": legacy_run["total_inventory_ms"],
                        "phase_events": legacy_run["phase_events"],
                        "error": str(legacy_run["error"]) if legacy_run["error"] else None,
                        "inventory": legacy_run["result"],
                    }
                ),
            )
            assert legacy_run["result"] is None
            assert isinstance(legacy_run["error"], ModelReadyDataError)
            legacy_message = str(legacy_run["error"])
            assert "MODEL_READY_INVENTORY_TIMEOUT" in legacy_message
            assert "ceiling 180000 ms" in legacy_message
            assert "no counts are known" in legacy_message
            assert legacy_run["inventory_timeout_ms"] == INVENTORY_STATEMENT_TIMEOUT_MS == 180_000
            assert str(INVENTORY_STATEMENT_TIMEOUT_MS) in legacy_run["timeout_settings"]
            assert [e["phase"] for e in legacy_run["phase_events"]] == [
                "read_contract",
                "stats_sql_error",
            ]
            assert legacy_run["phase_events"][0]["elapsed_ms"] < 5_000
            assert legacy_run["phase_events"][1]["sqlstate"] == "57014"
            assert legacy_run["phase_events"][1]["elapsed_ms"] >= 175_000

            legacy_sql, legacy_params = legacy_run["captured_stats"][0]
            legacy_explained = client.query_one(
                "EXPLAIN (FORMAT JSON) " + legacy_sql,
                legacy_params,
            )["QUERY PLAN"][0]
            legacy_plan_shape = _summarize_explain_plan(legacy_explained)
            assert "transaction_snapshot_source" in legacy_plan_shape["cte_scans"]
            assert "authoritative_order_days" in legacy_plan_shape["cte_scans"]

            # 2. Shipped candidate on the exact same DB, data, and settings completes well under 180000ms.
            ModelReadyViewInstaller(client).install()
            assert _pin_pg16_benchmark_settings(connection) == settings
            shipped_run = _run_instrumented_inventory(client, spec)
            assert shipped_run["error"] is None
            shipped_inventory = shipped_run["result"]
            assert shipped_inventory is not None
            assert shipped_inventory.installer_sha256 == shipped_sha
            assert shipped_inventory.ready is True
            assert shipped_inventory.total_row_count == scenario["rows"]
            assert shipped_inventory.eligible_row_count > 0
            assert shipped_inventory.labeled_row_count == shipped_inventory.eligible_row_count
            assert shipped_inventory.tenant_count == num_tenants
            assert shipped_run["total_inventory_ms"] < INVENTORY_STATEMENT_TIMEOUT_MS
            assert [e["phase"] for e in shipped_run["phase_events"]] == [
                "read_contract",
                "stats_sql",
                "read_contract",
            ]
            assert str(INVENTORY_STATEMENT_TIMEOUT_MS) in shipped_run["timeout_settings"]

            shipped_release_run = _run_instrumented_inventory(client, spec, via_release=True)
            assert shipped_release_run["error"] is None
            for key, value in shipped_inventory.to_dict().items():
                assert shipped_release_run["result"][key] == value

            shipped_sql, shipped_params = shipped_run["captured_stats"][0]
            shipped_explained = client.query_one(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + shipped_sql,
                shipped_params,
            )["QUERY PLAN"][0]
            shipped_plan = _summarize_explain_plan(shipped_explained)
            assert shipped_plan["transaction_snapshot_source_total_scans"] == 0
            assert set(shipped_plan["cte_scans"]["transaction_source"]["loops"]) == {1}
            if model_key == "heatzone":
                _assert_heatzone_sets_are_shared(shipped_explained)
            else:
                assert set(shipped_plan["cte_scans"]["transaction_day_snapshots"]["loops"]) == {1}
                assert shipped_plan["materialized_order_days_total_scans"] == 1

            record_property(
                f"{model_key}_inventory_180s_reproduction",
                json.dumps(
                    {
                        "settings": settings,
                        "fixed_clock": fixed_clock.isoformat(),
                        "dataset": dataset,
                        "legacy_timeout": {
                            "installer_sha256": legacy_sha,
                            "total_inventory_ms": legacy_run["total_inventory_ms"],
                            "phase_events": legacy_run["phase_events"],
                            "error_message": legacy_message,
                            "plan_shape": legacy_plan_shape,
                            "explain": legacy_explained,
                        },
                        "shipped": {
                            "installer_sha256": shipped_sha,
                            "total_inventory_ms": shipped_run["total_inventory_ms"],
                            "phase_events": shipped_run["phase_events"],
                            "release_total_inventory_ms": shipped_release_run["total_inventory_ms"],
                            "release_phase_events": shipped_release_run["phase_events"],
                            "inventory": shipped_inventory.to_dict(),
                            "plan": shipped_plan,
                            "explain": shipped_explained,
                        },
                    }
                ),
            )


# The SQL of #2277, whose heatzone inventory DEV cancelled at 180000 ms.
POST_2277_COMMIT = "05c50890f2ff70d6566306ab547f7087a24e2614"
POST_2277_SHA256 = "6e44fe588df390419475d953b2b8f69e3a40fb807896432cbba84c19a18bacc1"
REPOSITORY = Path(__file__).parents[2]
RUN_EVIDENCE = REPOSITORY / "docs/evidence/runtime/ODP-DEV-ORDER-RUN-SETTLEMENT-261223"

# Totals read back from DEV with that SQL installed (workflow run 52709064728).
RECEIPT_TOTALS = {
    "successful_twd_transaction_rows": 32740,
    "heatzone_cell_prerequisite_rows": 78,
    "total_store_rows": 765,
    "stores_with_opened_on": 375,
    "stores_missing_opened_on": 390,
}
LAST_DAY = date(2026, 12, 28)
# The receipt reports totals only. Every distribution below is an ASSUMPTION:
# every store with an opening date opened before the first order day (the most
# rows the totals allow), and orders spread evenly unless a case says otherwise.
#   num_days          one order run per UTC day, ending on LAST_DAY; 835 days
#                     reach back to 2024-09-15, where DEV's order history starts
#   recorded_runs     instead, the run windows recorded from DEV's Actions logs
#                     plus the delivered reread plan, orders by the plan's rows
#   tenant_skew, store_skew   Zipf exponents
#   store_snapshots   distinct source snapshots per store
#
# Measured 2026-12-30, full inventory through release.py, #2277 -> shipped. Wall
# time moves with host load; the scans of the reread chain do not:
#   days_835        cancelled at 180.0 s, no counts -> 71.2 s, 65130 rows
#   days_540         96.9 s, 582120 scans -> 49.2 s, 0 scans
#   recorded_runs    65.1 s, 591951 scans -> 31.6 s, 1695 scans
# Cause: order_run_settlements scanned that chain for nearly every pair of order
# runs before comparing their bounds, and HeatZone reads the relation three times.
# NOT explained: DEV exceeded 180 s where recorded_runs needs 65 s here. HeatZone
# also spills about 1.3 GB of sorts (SiteScore spills nothing), so slower disks
# are a candidate, but the receipt has no plan or I/O figures to confirm it.
RECEIPT_CASES = {
    "days_60": {"num_days": 60},
    "days_294": {"num_days": 294},
    "days_540": {"num_days": 540},
    "days_835": {"num_days": 835, "baseline_cancels": True},
    "tenants_skewed": {"num_days": 294, "tenants": 4, "tenant_skew": 1.5},
    "orders_concentrated": {"num_days": 294, "store_skew": 1.2},
    "store_snapshots_60": {"num_days": 294, "store_snapshots": 60},
    "recorded_runs": {"recorded_runs": True},
}


def _zipf_split(total: int, parts: int, exponent: float) -> list[int]:
    weights = [1 / (rank + 1) ** exponent for rank in range(parts)]
    edges, running = [0], 0.0
    for weight in weights:
        running += weight
        edges.append(round(total * running / sum(weights)))
    return [end - start for start, end in zip(edges, edges[1:], strict=False)]


def _copy(connection, table: str, columns: str, rows) -> None:
    with connection.cursor() as cursor, cursor.copy(
        f"COPY {table} ({columns}) FROM STDIN"
    ) as copy:
        for row in rows:
            copy.write_row(row)


def _recorded_order_runs() -> tuple[list[dict], list[tuple[datetime, datetime, float]]]:
    """DEV's recorded runs, the reread plan and the Taipei day reads, with order density."""
    utc = lambda day: datetime.fromisoformat(day).replace(tzinfo=UTC)  # noqa: E731
    recorded = json.loads((RUN_EVIDENCE / "dev-orders-runs.json").read_text())["runs"]
    plan = json.loads((RUN_EVIDENCE / "reread-plan.json").read_text())["steps"]
    runs = []
    for number, run in enumerate(recorded):
        first, end = run["partition_key"].split("__")
        runs.append({
            "id": UUID(run["run_id"]) if run["run_id"] else _id(f"receipt:run:{number}"),
            "key": run["partition_key"], "status": run["status"], "processed": run["processed"],
            "start": utc(first), "end": utc(end), "bounds": run["recorded_window"],
            "started": datetime.fromisoformat(run["started_at"]),
        })
    for number, step in enumerate(plan):
        runs.append({
            "id": _id(f"receipt:reread:{number}"), "key": f"{step['start']}__{step['end']}",
            "status": "SUCCEEDED", "processed": 1, "start": utc(step["start"]),
            "end": utc(step["end"]), "bounds": True,
            "started": datetime(2026, 12, 25, tzinfo=UTC) + timedelta(hours=number),
            "settles": step["settles"][0] if step["kind"] == "approved_settlement" else None,
        })
    day = datetime(2026, 10, 14, tzinfo=timezone(timedelta(hours=8)))
    while day.date() <= LAST_DAY + timedelta(days=1):
        end = day + timedelta(days=1)
        runs.append({
            "id": _id(f"receipt:day:{day.date()}"), "key": f"{day.date()}__{end.date()}@taipei",
            "status": "SUCCEEDED", "processed": 1, "start": day, "end": end, "bounds": True,
            "started": datetime(2026, 12, 30, tzinfo=UTC) + timedelta(minutes=len(runs)),
        })
        day = end
    density = [
        (utc(step["start"]), utc(step["end"]), step["estimated_rows"]) for step in plan
    ]
    return runs, density


def _seed_receipt_totals(
    connection,
    *,
    num_days: int = 0,
    recorded_runs: bool = False,
    tenants: int = 1,
    tenant_skew: float = 0.0,
    store_skew: float = 0.0,
    store_snapshots: int = 1,
) -> dict:
    """Synthetic rows with the receipt's totals and one case's assumed distribution."""
    totals = RECEIPT_TOTALS
    rng = random.Random(2277)
    place_run, opened_at = _id("receipt:place"), datetime(2020, 1, 1, tzinfo=UTC)
    if recorded_runs:
        runs, density = _recorded_order_runs()
        per_day: dict[datetime, float] = {}
        for start, end, rows in density:
            span = (end - start).days
            for offset in range(span):
                day = start + timedelta(days=offset)
                per_day[day] = max(per_day.get(day, 0.0), rows / span)
    else:
        days = [LAST_DAY - timedelta(days=offset) for offset in reversed(range(num_days))]
        runs = [{
            "id": _id(f"receipt:day:{day}"), "key": day.isoformat(), "status": "SUCCEEDED",
            "processed": 1, "start": _at(day, 0), "end": _at(day, 0) + timedelta(days=1),
            "bounds": True, "started": _at(day, 0) + timedelta(days=1, minutes=1),
        } for day in days]
        per_day = {_at(day, 0): 1.0 for day in days}

    stores, geography, lineage, sellers = [], [], [], []
    cells = _zipf_split(totals["heatzone_cell_prerequisite_rows"], tenants, tenant_skew)
    dated = _zipf_split(totals["stores_with_opened_on"], tenants, tenant_skew)
    undated = _zipf_split(totals["stores_missing_opened_on"], tenants, tenant_skew)
    for tenant in range(tenants):
        tenant_id = _id(f"receipt:tenant:{tenant}")
        for number in range(dated[tenant] + undated[tenant]):
            store_id, source_id = _id(f"receipt:store:{tenant}:{number}"), f"{tenant}-{number}"
            opened = opened_at.date() if number < dated[tenant] else None
            stores.append((store_id, tenant_id, "STANDARD", opened, source_id))
            geography.append((
                _id(f"receipt:geo:{tenant}:{number}"), source_id, tenant_id, store_id, "Taipei",
                "Xinyi", 25.03, 121.56, 0.95, f"89263064{number % cells[tenant]:03x}ffff",
                place_run, opened_at, opened_at,
            ))
            lineage += [(
                _id(f"receipt:store-snapshot:{tenant}:{number}:{copy}"), "place", source_id,
                place_run, tenant_id, "core.stores", store_id, opened_at,
            ) for copy in range(store_snapshots)]
            if opened:
                sellers.append((tenant_id, store_id))
    rng.shuffle(sellers)

    total = totals["successful_twd_transaction_rows"]
    shares = _zipf_split(total, len(sellers), store_skew)
    sold_by = [seller for seller, share in zip(sellers, shares, strict=True) for _ in range(share)]
    order_days = rng.choices(list(per_day), list(per_day.values()), k=total)
    transactions, authority, projected = [], [], {}
    # Lineage is insert-only: the first run that read an order keeps it.
    readers = sorted(runs, key=lambda run: run["started"])
    left = {run["id"]: run["processed"] for run in readers}
    for number, ((tenant_id, store_id), day) in enumerate(zip(sold_by, order_days, strict=True)):
        event_time = day + timedelta(seconds=rng.randrange(86_400))
        covering = [run for run in readers if run["start"] <= event_time < run["end"]]
        owner = next((run for run in covering if left[run["id"]] > 0), covering[-1])
        left[owner["id"]] -= 1
        transaction_id, snapshot = _id(f"receipt:order:{number}"), _id(f"receipt:snapshot:{number}")
        transactions.append((
            transaction_id, store_id, event_time, event_time, event_time, 150 + number % 5,
            "TWD", "succeeded",
        ))
        authority.append((transaction_id, "orders", snapshot))
        lineage.append((
            snapshot, "orders", str(number), owner["id"], tenant_id, "core.transactions",
            transaction_id, max(event_time, owner["started"]),
        ))
        projected.setdefault(owner["id"], []).append(snapshot)

    run_rows = [(
        place_run, "place", "2020-01-01", "SUCCEEDED", 1, 1, True, True, None, None, None,
        opened_at, opened_at,
    )]
    by_id = {run["id"]: run for run in runs}
    approvals = []
    for run in runs:
        clean = run["status"] == "SUCCEEDED"
        if settles := run.get("settles"):
            # The approved reread's own records cover all the stopped run projected.
            covered = projected.get(UUID(settles)) or [_id("receipt:nothing")]
            run["processed"] = len(covered)
            approvals.append((by_id[UUID(settles)], run, covered))
        read_to_eof = clean or run["status"] == "RECONCILIATION_FAILED"
        finished = None if run["status"] == "RUNNING" else run["started"] + timedelta(minutes=1)
        run["finished"] = finished
        run_rows.append((
            run["id"], "orders", run["key"], run["status"], run["processed"],
            run["processed"] if clean else 0, clean, read_to_eof, "0" * 64 if read_to_eof else None,
            run["start"] if run["bounds"] else None, run["end"] if run["bounds"] else None,
            run["started"], finished,
        ))
    _copy(
        connection, "data_plane.ingestion_runs",
        "run_id, source_kind, partition_key, status, processed_count, valid_loaded, reconciled, "
        "partition_complete, source_checksum, window_start, window_end, started_at, finished_at, "
        "quarantined_count", ((*row, 0) for row in run_rows),
    )
    _copy(connection, "core.stores",
          "store_id, tenant_id, store_format_code, opened_on, source_store_id", stores)
    _copy(connection, "data_plane.place_geography",
          "source_snapshot_id, source_id, tenant_id, store_id, city, district, latitude, "
          "longitude, geocode_confidence, h3_res_9, run_id, valid_from, observed_at", geography)
    _copy(connection, "core.transactions",
          "transaction_id, store_id, event_time, observation_time, ingested_at, net_amount, "
          "currency, transaction_status", transactions)
    _copy(connection, "data_plane.transaction_authority",
          "transaction_id, source_kind, source_snapshot_id", authority)
    _copy(connection, "data_plane.canonical_lineage",
          "source_snapshot_id, source_kind, source_id, run_id, tenant_id, canonical_table, "
          "canonical_id, projected_at", lineage)
    for stopped, reread, covered in approvals:
        connection.execute(
            """
            INSERT INTO model_ready.order_run_settlement_approvals (
                run_id, completion_run_id, run_status, run_processed_count, run_finished_at,
                completion_finished_at, reproduced_source_checksum, reread_snapshot_ids,
                reason, evidence_ref, approved_by, approved_at, recorded_by
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'SIMULATED', 'SIMULATED', 'approver',
                      now() - interval '1 minute', 'operator')
            """,
            (stopped["id"], reread["id"], stopped["status"], stopped["processed"],
             stopped["finished"], reread["finished"],
             "0" * 64 if stopped["status"] == "RECONCILIATION_FAILED" else None, covered),
        )
    connection.execute("ANALYZE")
    return {"order_runs": len(runs), "lineage_rows": len(lineage), "approved_runs": len(approvals)}


@pytest.fixture(scope="module")
def post_2277_sql(tmp_path_factory) -> Path:
    """The exact installer file of #2277, from this repository's history."""
    shown = subprocess.run(
        ["git", "show", f"{POST_2277_COMMIT}:product_ops/modeling/sql/model_ready_views.sql"],
        cwd=REPOSITORY, capture_output=True, check=False,
    )
    if shown.returncode:
        pytest.fail(f"The baseline needs commit {POST_2277_COMMIT} (git fetch origin dev)")
    path = tmp_path_factory.mktemp("post-2277") / "model_ready_views.sql"
    path.write_bytes(shown.stdout)
    return path


def _view_digest(connection) -> tuple:
    return connection.execute(
        "SELECT count(*), sum(hashtextextended(row::text, 0)::numeric), "
        "sum(hashtextextended(row::text, 2277)::numeric) "
        "FROM model_ready.heatzone_training_view AS row"
    ).fetchone()


@pytest.mark.performance
@pytest.mark.parametrize("case", tuple(RECEIPT_CASES))
def test_heatzone_inventory_with_receipt_totals_against_post_2277_sql(
    exclusive_pg16_db, post_2277_sql, record_property, case
) -> None:
    """#2277's own SQL against the shipped SQL: same rows, same data, official inventory."""
    spec = MODEL_SPECS["heatzone"]
    scenario = dict(RECEIPT_CASES[case])
    baseline_cancels = scenario.pop("baseline_cancels", False)
    evidence: dict = {"case": case, "assumed_distribution": RECEIPT_CASES[case]}
    with exclusive_pg16_db.connect() as connection:
        evidence["settings"] = _pin_pg16_benchmark_settings(connection)
        _install_minimal_authoritative_schema(connection)
        _install_sitescore_indexes(connection)
        client = _PsycopgInstallationClient(connection)
        ModelReadyViewInstaller(client).install()
        evidence["dataset"] = _seed_receipt_totals(connection, **scenario)
        counts = ModelReadyViewInstaller(client).preflight().prerequisite_counts
        assert {name: counts[name] for name in RECEIPT_TOTALS} == RECEIPT_TOTALS

        with _fixed_clock(connection):
            for version, path in (("post_2277", post_2277_sql), ("shipped", None)):
                installer = ModelReadyViewInstaller(client, **({"sql_path": path} if path else {}))
                digest = installer.install()["sql_sha256"]
                assert (digest == POST_2277_SHA256) == (version == "post_2277")
                run = _run_instrumented_inventory(client, spec, via_release=True)
                stats_sql, params = run["captured_stats"][0]
                cancelled = run["error"] is not None
                explain = "FORMAT JSON" if cancelled else "ANALYZE, BUFFERS, FORMAT JSON"
                explained = client.query_one(f"EXPLAIN ({explain}) {stats_sql}", params)[
                    "QUERY PLAN"
                ][0]
                evidence[version] = {
                    "installer_sha256": digest,
                    "phase_events": run["phase_events"],
                    "total_inventory_ms": run["total_inventory_ms"],
                    "error": str(run["error"]) if cancelled else None,
                    "inventory": run["result"],
                    "plan": _summarize_explain_plan(explained),
                    "explain": explained,
                    "row_digest": None if cancelled or baseline_cancels
                    else [str(value) for value in _view_digest(connection)],
                }
                record_property(f"heatzone_receipt_{case}_{version}", json.dumps(evidence[version]))
        record_property(
            f"heatzone_receipt_{case}",
            json.dumps({key: evidence[key] for key in
                        ("case", "assumed_distribution", "settings", "dataset")}),
        )

    baseline, shipped = evidence["post_2277"], evidence["shipped"]
    assert shipped["error"] is None
    assert shipped["total_inventory_ms"] < INVENTORY_STATEMENT_TIMEOUT_MS
    assert shipped["inventory"]["installer_sha256"] == shipped["installer_sha256"]
    assert shipped["inventory"]["eligible_row_count"] > 0 or case == "days_60"
    _assert_heatzone_sets_are_shared(shipped["explain"])
    scans = shipped["plan"]["cte_scans"]["reread"]["total_scans"]
    assert scans <= 10 * evidence["dataset"]["order_runs"]
    if baseline_cancels:
        # Cancelled means unknown: no counts at all, never zeros.
        assert baseline["inventory"] is None
        assert "MODEL_READY_INVENTORY_TIMEOUT" in baseline["error"]
        assert "no counts are known" in baseline["error"]
    elif baseline["error"] is None:
        assert baseline["plan"]["cte_scans"]["reread"]["total_scans"] > 10 * scans
        assert baseline["row_digest"] == shipped["row_digest"]
        ignored = {"installer_sha256": None}
        assert baseline["inventory"] | ignored == shipped["inventory"] | ignored
