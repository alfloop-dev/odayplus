"""Exclusive 180 s A/B of the official geo inventories: baseline view against shipped view.

Three baselines: the pre-#2230/#2277 views, the SQL of #2277 itself on data with
the totals DEV reported when that SQL still timed out (RECEIPT_CASES), and the last
SQL before Forecast confidence was measured, for the Forecast and HeatZone inventories.

The file name keeps this out of every ordinary run: `python_files = ["test_*.py"]`
means pytest only collects it when the path is given explicitly. Run it alone,
against a PostgreSQL 16 server nothing else uses, from a clean checkout of the
commit to measure, and keep the JUnit file: timings, plans and the commit are its
properties, and nothing else records them.

    INTAKE_TEST_DATABASE_URL=<dedicated PG16> uv run pytest \\
        tests/integration/benchmark_model_ready_geo_inventory.py \\
        -o junit_family=xunit1 --junitxml=<receipt>.xml; echo "exit=$?"

It measures wall clock, so it fails under parallel workers or on a server with
other clients instead of reporting a number they distorted.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import time
from dataclasses import replace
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
    _walk_plan,
)

REPOSITORY = Path(__file__).parents[2]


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


@pytest.fixture(autouse=True)
def candidate_commit(record_property) -> None:
    """Name the measured commit, and any uncommitted change to it, in the receipt."""
    for name, command in (
        ("candidate_sha", ("rev-parse", "HEAD")),
        ("candidate_uncommitted", ("status", "--porcelain", "--untracked-files=no")),
    ):
        shown = subprocess.run(
            ["git", *command], cwd=REPOSITORY, capture_output=True, text=True, check=True
        )
        record_property(name, shown.stdout.strip())


def _assert_cancelled_at_ceiling(run: dict) -> None:
    """The one accepted failure: PostgreSQL cancelled the statistics at the official limit.

    Cancelled means unknown: no counts at all, never zeros.
    """
    assert run["result"] is None
    assert isinstance(run["error"], ModelReadyDataError), repr(run["error"])
    message = str(run["error"])
    assert "MODEL_READY_INVENTORY_TIMEOUT" in message
    assert "ceiling 180000 ms" in message
    assert "no counts are known" in message
    assert run["inventory_timeout_ms"] == INVENTORY_STATEMENT_TIMEOUT_MS == 180_000
    assert str(INVENTORY_STATEMENT_TIMEOUT_MS) in run["timeout_settings"]
    assert [e["phase"] for e in run["phase_events"]] == ["read_contract", "stats_sql_error"]
    assert run["phase_events"][0]["elapsed_ms"] < 5_000
    assert run["phase_events"][1]["sqlstate"] == "57014"
    assert run["phase_events"][1]["elapsed_ms"] >= 175_000


def _assert_completed_within_ceiling(run: dict) -> None:
    assert run["error"] is None, repr(run["error"])
    assert run["result"] is not None
    assert run["inventory_timeout_ms"] == INVENTORY_STATEMENT_TIMEOUT_MS == 180_000
    assert str(INVENTORY_STATEMENT_TIMEOUT_MS) in run["timeout_settings"]
    assert [e["phase"] for e in run["phase_events"]] == [
        "read_contract",
        "stats_sql",
        "read_contract",
    ]
    assert run["total_inventory_ms"] < INVENTORY_STATEMENT_TIMEOUT_MS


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
            _assert_cancelled_at_ceiling(legacy_run)
            legacy_message = str(legacy_run["error"])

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
            _assert_completed_within_ceiling(shipped_run)
            shipped_inventory = shipped_run["result"]
            assert shipped_inventory.installer_sha256 == shipped_sha
            assert shipped_inventory.ready is True
            assert shipped_inventory.total_row_count == scenario["rows"]
            assert shipped_inventory.eligible_row_count > 0
            assert shipped_inventory.labeled_row_count == shipped_inventory.eligible_row_count
            assert shipped_inventory.tenant_count == num_tenants

            shipped_release_run = _run_instrumented_inventory(client, spec, via_release=True)
            _assert_completed_within_ceiling(shipped_release_run)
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


def _sql_at(commit: str, directory: Path) -> Path:
    """The exact installer file of one commit, from this repository's history."""
    shown = subprocess.run(
        ["git", "show", f"{commit}:product_ops/modeling/sql/model_ready_views.sql"],
        cwd=REPOSITORY, capture_output=True, check=False,
    )
    if shown.returncode:
        pytest.fail(f"The baseline needs commit {commit} (git fetch origin dev)")
    path = directory / "model_ready_views.sql"
    path.write_bytes(shown.stdout)
    return path


@pytest.fixture(scope="module")
def post_2277_sql(tmp_path_factory) -> Path:
    return _sql_at(POST_2277_COMMIT, tmp_path_factory.mktemp("post-2277"))


def _install_older_sql(client: _PsycopgInstallationClient, path: Path) -> str:
    """Install earlier SQL over the shipped views, as a rollback has to.

    PostgreSQL cannot replace a view by one with fewer columns, and the shipped
    forecast_store_days has two more. The installer itself refuses SQL without
    the current view versions, so the file is applied directly.
    """
    sql = path.read_bytes()
    digest = hashlib.sha256(sql).hexdigest()
    with client.transaction():
        client.execute(
            "DROP VIEW model_ready.forecast_training_view, model_ready.forecast_store_days"
        )
        client.execute(sql.decode("utf-8"))
        client.execute("UPDATE model_ready.view_contracts SET installer_sha256 = ?", (digest,))
    return digest


def _view_digest(connection) -> tuple:
    return connection.execute(
        "SELECT count(*), sum(hashtextextended(row::text, 0)::numeric), "
        "sum(hashtextextended(row::text, 2277)::numeric) "
        "FROM model_ready.heatzone_training_view AS row"
    ).fetchone()


def _assert_expected_outcome(case: str, version: str, run: dict) -> None:
    """Only #2277's SQL in a `baseline_cancels` case may fail, and only by that cancellation."""
    if version == "post_2277" and RECEIPT_CASES[case].get("baseline_cancels"):
        _assert_cancelled_at_ceiling(run)
    else:
        _assert_completed_within_ceiling(run)


def _segment_measurements(explained: dict) -> dict[str, dict]:
    """Rows, loops, sorts and temporary I/O of the view's four heavy steps.

    PostgreSQL inlines cell_measures and cell_snapshots into cell_facts, where they
    are the aggregates over the cell-segment sales and snapshots. Block counts and
    times include a step's inputs. A plan without ANALYZE has only the estimates.
    """
    def subplan(name: str) -> dict:
        (node,) = (
            node for node in _walk_plan(explained["Plan"])
            if node.get("Subplan Name") == f"CTE {name}"
        )
        return node

    def aggregate_over(name: str) -> dict:
        (node,) = (
            node for node in _walk_plan(subplan("cell_facts"))
            if node["Node Type"] == "Aggregate"
            and any(source.get("CTE Name") == name for source in _walk_plan(node))
        )
        return node

    def measured(node: dict, *names: str) -> dict:
        return {name.lower().replace(" ", "_"): node.get(name) for name in names}

    return {
        segment: {
            **measured(
                node, "Node Type", "Plan Rows", "Actual Rows", "Actual Loops",
                "Actual Total Time", "Shared Hit Blocks", "Shared Read Blocks",
                "Temp Read Blocks", "Temp Written Blocks",
            ),
            "sorts": [
                measured(
                    sort, "Sort Key", "Actual Rows", "Actual Loops", "Sort Method",
                    "Sort Space Used", "Sort Space Type", "Temp Read Blocks",
                    "Temp Written Blocks",
                )
                for sort in _walk_plan(node) if sort["Node Type"] == "Sort"
            ],
        }
        for segment, node in (
            ("transaction_segment", subplan("transaction_segment")),
            ("cell_measures", aggregate_over("cell_segment_sales")),
            ("cell_snapshots", aggregate_over("cell_segment_snapshots")),
            ("cell_facts", subplan("cell_facts")),
        )
    }


def _install_receipt_case(connection, case: str) -> tuple[_PsycopgInstallationClient, dict]:
    scenario = {k: v for k, v in RECEIPT_CASES[case].items() if k != "baseline_cancels"}
    settings = _pin_pg16_benchmark_settings(connection)
    _install_minimal_authoritative_schema(connection)
    _install_sitescore_indexes(connection)
    client = _PsycopgInstallationClient(connection)
    ModelReadyViewInstaller(client).install()
    dataset = _seed_receipt_totals(connection, **scenario)
    counts = ModelReadyViewInstaller(client).preflight().prerequisite_counts
    assert {name: counts[name] for name in RECEIPT_TOTALS} == RECEIPT_TOTALS
    return client, {
        "case": case,
        "assumed_distribution": RECEIPT_CASES[case],
        "settings": settings,
        "dataset": dataset,
    }


@pytest.mark.performance
@pytest.mark.parametrize("case", tuple(RECEIPT_CASES))
def test_heatzone_inventory_with_receipt_totals_against_post_2277_sql(
    exclusive_pg16_db, post_2277_sql, record_property, case
) -> None:
    """#2277's own SQL against the shipped SQL: same rows, same data, official inventory."""
    spec = MODEL_SPECS["heatzone"]
    baseline_cancels = RECEIPT_CASES[case].get("baseline_cancels", False)
    evidence: dict = {}
    with exclusive_pg16_db.connect() as connection:
        client, setup = _install_receipt_case(connection, case)
        record_property(f"heatzone_receipt_{case}", json.dumps(setup))

        with _fixed_clock(connection):
            for version, path in (("post_2277", post_2277_sql), ("shipped", None)):
                digest = (
                    _install_older_sql(client, path) if path
                    else ModelReadyViewInstaller(client).install()["sql_sha256"]
                )
                assert (digest == POST_2277_SHA256) == (version == "post_2277")
                assert _pin_pg16_benchmark_settings(connection) == setup["settings"]
                run = _run_instrumented_inventory(client, spec, via_release=True)
                # Record before asserting: an unexpected outcome must leave its evidence.
                record_property(
                    f"heatzone_receipt_{case}_{version}_run",
                    json.dumps({
                        "installer_sha256": digest,
                        "inventory_timeout_ms": run["inventory_timeout_ms"],
                        "timeout_settings": run["timeout_settings"],
                        "phase_events": run["phase_events"],
                        "total_inventory_ms": run["total_inventory_ms"],
                        "error": repr(run["error"]) if run["error"] else None,
                        "inventory": run["result"],
                    }),
                )
                _assert_expected_outcome(case, version, run)

                cancelled = run["error"] is not None
                stats_sql, params = run["captured_stats"][0]
                explain = "FORMAT JSON" if cancelled else "ANALYZE, BUFFERS, FORMAT JSON"
                explained = client.query_one(f"EXPLAIN ({explain}) {stats_sql}", params)[
                    "QUERY PLAN"
                ][0]
                evidence[version] = {
                    "inventory": run["result"],
                    "plan": _summarize_explain_plan(explained),
                    "segments": _segment_measurements(explained),
                    "explain": explained,
                    # Rows are compared only where both versions can return them.
                    "row_digest": None if baseline_cancels
                    else [str(value) for value in _view_digest(connection)],
                }
                record_property(
                    f"heatzone_receipt_{case}_{version}_plan", json.dumps(evidence[version])
                )
                if not cancelled:
                    assert run["result"]["installer_sha256"] == digest
                    for name, segment in evidence[version]["segments"].items():
                        assert segment["actual_loops"] == 1, name
                        assert segment["actual_rows"] > 0, name

    baseline, shipped = evidence["post_2277"], evidence["shipped"]
    assert shipped["inventory"]["eligible_row_count"] > 0 or case == "days_60"
    _assert_heatzone_sets_are_shared(shipped["explain"])
    scans = shipped["plan"]["cte_scans"]["reread"]["total_scans"]
    assert scans <= 10 * setup["dataset"]["order_runs"]
    if not baseline_cancels:
        assert baseline["plan"]["cte_scans"]["reread"]["total_scans"] > 10 * scans
        assert baseline["row_digest"] == shipped["row_digest"]
        assert int(shipped["row_digest"][0]) == shipped["inventory"]["total_row_count"]
        ignored = {"installer_sha256": None}
        assert baseline["inventory"] | ignored == shipped["inventory"] | ignored


@pytest.mark.performance
@pytest.mark.parametrize(
    ("setting", "sqlstate"),
    (("temp_file_limit = '64kB'", "53400"), ("statement_timeout = '500ms'", "57014")),
    ids=("not-a-timeout", "cancelled-early"),
)
def test_no_receipt_case_accepts_an_unexpected_inventory_error(
    exclusive_pg16_db, post_2277_sql, setting, sqlstate
) -> None:
    """A real error must fail every case, including the one whose baseline is cancelled."""
    with exclusive_pg16_db.connect() as connection:
        client, _ = _install_receipt_case(connection, "days_60")
        _install_older_sql(client, post_2277_sql)
        connection.execute(f"SET {setting}")
        run = _run_instrumented_inventory(client, MODEL_SPECS["heatzone"], via_release=True)
    assert run["result"] is None
    assert run["phase_events"][-1]["phase"] == "stats_sql_error"
    assert run["phase_events"][-1]["sqlstate"] == sqlstate
    for case in RECEIPT_CASES:
        for version in ("post_2277", "shipped"):
            with pytest.raises(AssertionError):
                _assert_expected_outcome(case, version, run)


# The last SQL that reported Forecast confidence as a constant NULL.
UNMEASURED_COMMIT = "ddc0ceb1a7cb76269ddd5bf1328a4d192f5cbfd8"
UNMEASURED_SHA256 = "5699546cb65154bad9ef5f641535be24532a5bc7fc903da79506784f3a16c9fa"
UNMEASURED_VIEW_VERSION = "forecast-training-view-v3"


@pytest.mark.performance
@pytest.mark.parametrize("case", ("days_294", "orders_concentrated", "recorded_runs"))
def test_measuring_forecast_confidence_keeps_inventory_times(
    exclusive_pg16_db, tmp_path, record_property, case
) -> None:
    """The same data and server, before and after confidence is measured.

    Every run carries the digests of the lineage it owns, so the shipped view
    also recomputes them. Each version is timed twice, in the order A B B A.
    """
    baseline_sql = _sql_at(UNMEASURED_COMMIT, tmp_path)
    timings: dict[str, dict[str, list[float]]] = {}
    counts: dict[str, dict[str, dict]] = {}
    with exclusive_pg16_db.connect() as connection:
        client, setup = _install_receipt_case(connection, case)
        connection.execute(
            """
            UPDATE data_plane.ingestion_runs AS run
            SET source_checksum = owned.digest, raw_checksum = owned.digest,
                canonical_checksum = owned.digest
            FROM (
                SELECT run_id, encode(sha256(convert_to(string_agg(
                    source_snapshot_id::text || ':' || content_sha256, E'\\n'
                    ORDER BY (source_snapshot_id::text || ':' || content_sha256) COLLATE "C"
                ), 'UTF8')), 'hex') AS digest
                FROM data_plane.canonical_lineage WHERE source_kind = 'orders' GROUP BY run_id
            ) AS owned
            WHERE owned.run_id = run.run_id AND run.status = 'SUCCEEDED'
            """
        )
        connection.execute("ANALYZE data_plane.ingestion_runs")
        with _fixed_clock(connection):
            for version in ("unmeasured", "shipped", "shipped", "unmeasured"):
                if version == "shipped":
                    digest = ModelReadyViewInstaller(client).install()["sql_sha256"]
                else:
                    digest = _install_older_sql(client, baseline_sql)
                assert (digest == UNMEASURED_SHA256) == (version == "unmeasured")
                assert _pin_pg16_benchmark_settings(connection) == setup["settings"]
                for key in ("forecastops", "heatzone"):
                    spec = MODEL_SPECS[key]
                    if key == "forecastops" and version == "unmeasured":
                        spec = replace(spec, expected_view_version=UNMEASURED_VIEW_VERSION)
                    run = _run_instrumented_inventory(client, spec)
                    _assert_completed_within_ceiling(run)
                    timings.setdefault(key, {}).setdefault(version, []).append(
                        round(run["total_inventory_ms"], 1)
                    )
                    counts.setdefault(key, {})[version] = run["result"].to_dict()
    record_property(
        f"forecast_confidence_{case}",
        json.dumps({**setup, "inventory_ms": timings, "inventories": counts}, default=str),
    )
    changed = {"installer_sha256", "contract_version", "quality_measured_row_count", "ready",
               "blocked_reason"}
    for key, versions in counts.items():
        before, after = versions["unmeasured"], versions["shipped"]
        ignored = changed if key == "forecastops" else {"installer_sha256"}
        assert {k: v for k, v in before.items() if k not in ignored} == {
            k: v for k, v in after.items() if k not in ignored
        }
        # Best of two on each side; the allowance covers a shared host's noise.
        assert min(timings[key]["shipped"]) <= 1.5 * min(timings[key]["unmeasured"]), timings
    assert counts["forecastops"]["unmeasured"]["quality_measured_row_count"] == 0
