"""Exclusive 180 s A/B of the official geo inventories: baseline view against shipped view.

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
import time
from datetime import date

import pytest

from product_ops.modeling.contracts import MODEL_SPECS
from product_ops.modeling.install_views import ModelReadyViewInstaller
from product_ops.modeling.storage import INVENTORY_STATEMENT_TIMEOUT_MS, ModelReadyDataError
from tests.integration.test_model_ready_geo_views import (
    _assert_heatzone_sets_are_shared,
    _fixed_clock,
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
