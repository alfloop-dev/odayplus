"""Offline CI-safe integration tests for unified SIMULATED dataset contracts and lineage.

These tests never rely on un-fetched Git history in CI and never mutate historical
``simulated_history_readback.json`` or live/cloud environments. Every dataset here
is strictly labeled ``SIMULATED``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest

from apps.data_platform.contracts import BackfillWindow, SourceKind
from apps.data_platform.identifiers import store_id_for_place
from apps.data_platform.pipeline import DataPlaneRunner
from apps.data_platform.source import MongoSource, envelope_for_document

_READBACK_PATH = (
    Path(__file__).resolve().parents[2]
    / "docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py"
)


@lru_cache(maxsize=1)
def _load_readback():
    spec = importlib.util.spec_from_file_location("odp_simulated_history_readback", _READBACK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _build_fixture_documents(
    *,
    merchant_id: str = "ODP-DEMO-FONGNIAO-001",
    store_count: int = 3,
    as_of: datetime = datetime(2026, 12, 2, 0, 0, tzinfo=UTC),
    seed: int = 20261111,
) -> dict[SourceKind, list[dict[str, Any]]]:
    """Build deterministic SIMULATED fongniao_prod-shaped docs without requiring git history."""
    opened = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    merchant_doc = {
        "_id": merchant_id,
        "id": merchant_id,
        "companyName": f"SIMULATED {merchant_id}",
        "country": "TW",
        "currency": "TWD",
        "operation": "active",
        "createdAt": opened,
        "updatedAt": opened,
    }
    places: list[dict[str, Any]] = []
    devices: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []

    for idx in range(store_count):
        place_id = f"{merchant_id}-STORE-{idx + 1:03d}"
        places.append(
            {
                "_id": place_id,
                "id": place_id,
                "title": f"Simulated Store {idx + 1}",
                "address": {
                    "city": "台北市",
                    "district": "信義區",
                    "full": f"台北市信義區示範路{idx + 1}號",
                },
                "geolocation": {"type": "Point", "coordinates": [121.568 + idx * 0.001, 25.033]},
                "merchant": {"_id": merchant_id},
                "merchantId": merchant_id,
                "operation": "active",
                "publish": True,
                "type": "laundry",
                "createdAt": opened,
                "updatedAt": opened,
            }
        )
        device_id = f"{place_id}-DEV-01"
        devices.append(
            {
                "_id": device_id,
                "id": device_id,
                "hwid": f"HW-{seed}-{idx + 1:03d}",
                "merchant": {"_id": merchant_id},
                "place": {"_id": place_id},
                "product": {"_id": "WASHER-STD"},
                "model": "FN-W200",
                "modelStatus": "online",
                "machineType": "washer",
                "enable": True,
                "connection": "online",
                "operation": "active",
                "createdAt": opened,
                "updatedAt": opened,
            }
        )
        # Regular daytime order (in UTC and Taipei).
        day_ts = as_of - timedelta(days=2, hours=10)
        order_id = f"{place_id}-ORD-{seed}-1"
        orders.append(
            {
                "_id": order_id,
                "id": order_id,
                "orderId": order_id,
                "merchant": {"_id": merchant_id},
                "place": {"_id": place_id},
                "device": {"_id": device_id},
                "amount": 120 + idx * 10,
                "currency": "TWD",
                "state": "TRADE_SUCCESS",
                "payment": {"payGateway": "linepay", "currency": "TWD"},
                "createdAt": day_ts,
                "updatedAt": day_ts + timedelta(minutes=2),
            }
        )

    # Cross-Taipei-midnight order on store 1: 23:59 Taipei (15:59 UTC) -> 00:01 Taipei (16:01 UTC).
    boundary_created = datetime(
        as_of.year, as_of.month, as_of.day, 15, 59, tzinfo=UTC
    ) - timedelta(days=2)
    boundary_id = f"{merchant_id}-STORE-001-ORD-{seed}-BOUNDARY"
    orders.append(
        {
            "_id": boundary_id,
            "id": boundary_id,
            "orderId": boundary_id,
            "merchant": {"_id": merchant_id},
            "place": {"_id": f"{merchant_id}-STORE-001"},
            "device": {"_id": f"{merchant_id}-STORE-001-DEV-01"},
            "amount": 180,
            "currency": "TWD",
            "state": "TRADE_SUCCESS",
            "payment": {"payGateway": "jkopay", "currency": "TWD"},
            "createdAt": boundary_created,
            "updatedAt": boundary_created + timedelta(minutes=2),
        }
    )

    return {
        SourceKind.MERCHANT: [merchant_doc],
        SourceKind.PLACE: places,
        SourceKind.DEVICE: devices,
        SourceKind.ORDERS: orders,
    }


def test_deterministic_rerun_produces_identical_hashes_and_detects_seed_or_as_of_change() -> None:
    readback = _load_readback()
    spec_a = readback.forecast_simulated_spec(store_count=3)
    docs_a = _build_fixture_documents(store_count=3, as_of=spec_a.as_of, seed=spec_a.seed)
    places_a = [doc["_id"] for doc in docs_a[SourceKind.PLACE]]
    events_a = readback.default_simulated_scenario_events(spec_a, places_a)

    manifest_1 = readback.build_simulated_snapshot_manifest(
        spec_a, docs_a, scenario_events=events_a
    )
    # Reversed input document/event order must produce byte-identical content hashes.
    docs_reversed = {kind: list(reversed(docs)) for kind, docs in docs_a.items()}
    manifest_2 = readback.build_simulated_snapshot_manifest(
        spec_a, docs_reversed, scenario_events=list(reversed(events_a))
    )

    assert manifest_1["label"] == "SIMULATED"
    assert manifest_1["proves_real_or_live_data"] is False
    assert manifest_1["config_sha256"] == manifest_2["config_sha256"]
    assert manifest_1["operational_content_sha256"] == manifest_2["operational_content_sha256"]
    assert manifest_1["scenario_content_sha256"] == manifest_2["scenario_content_sha256"]
    assert manifest_1["manifest_version_sha256"] == manifest_2["manifest_version_sha256"]

    spec_seed_2 = readback.forecast_simulated_spec(store_count=3, seed=20261112)
    docs_seed_2 = _build_fixture_documents(
        store_count=3, as_of=spec_seed_2.as_of, seed=spec_seed_2.seed
    )
    manifest_seed_2 = readback.build_simulated_snapshot_manifest(
        spec_seed_2,
        docs_seed_2,
        scenario_events=readback.default_simulated_scenario_events(spec_seed_2, places_a),
    )
    assert manifest_seed_2["config_sha256"] != manifest_1["config_sha256"]
    assert manifest_seed_2["operational_content_sha256"] != manifest_1["operational_content_sha256"]
    assert manifest_seed_2["manifest_version_sha256"] != manifest_1["manifest_version_sha256"]

    spec_as_of_2 = readback.forecast_simulated_spec(
        store_count=3, as_of="2026-12-03T00:00:00+00:00"
    )
    docs_as_of_2 = _build_fixture_documents(
        store_count=3, as_of=spec_as_of_2.as_of, seed=spec_as_of_2.seed
    )
    manifest_as_of_2 = readback.build_simulated_snapshot_manifest(
        spec_as_of_2,
        docs_as_of_2,
        scenario_events=readback.default_simulated_scenario_events(spec_as_of_2, places_a),
    )
    assert manifest_as_of_2["config_sha256"] != manifest_1["config_sha256"]
    assert manifest_as_of_2["manifest_version_sha256"] != manifest_1["manifest_version_sha256"]

    with pytest.raises(readback.SimulatedDataValidationError, match="NON_SIMULATED_LABEL"):
        readback.SimulatedDatasetSpec(
            profile_id="invalid",
            dataset_version="v1",
            merchant_source_id="ODP-DEMO-FONGNIAO-001",
            store_count=1,
            as_of=datetime(2026, 12, 2, tzinfo=UTC),
            label="LIVE",
        )


def test_source_to_canonical_and_lineage_reconciliation_with_idempotent_replay_and_no_duplicate_transactions() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=3)
    docs = _build_fixture_documents(store_count=3, as_of=spec.as_of, seed=spec.seed)

    rec = readback.reconcile_simulated_dataset(spec, docs, replay=True)
    assert rec["label"] == "SIMULATED"
    assert rec["source_orders"] == 4
    assert rec["canonical_transactions"] == 4
    assert rec["order_lineage_rows"] == 4
    assert rec["order_lineage_distinct_sources"] == 4
    assert rec["cross_taipei_midnight_orders"] == 1
    assert rec["every_order_landed_once"] is True
    assert rec["all_references_reconciled"] is True
    assert rec["reference_reconciliation"]["device"]["reference_snapshot_sealed"] is True
    assert rec["reconciled"] is True
    assert rec["replay_verified"] is True
    assert rec["replay_checksums_equal"] is True
    assert rec["quarantined_count"] == 0

    duplicate_order = deepcopy(docs[SourceKind.ORDERS][0])
    docs_with_dup = {
        **docs,
        SourceKind.ORDERS: [*docs[SourceKind.ORDERS], duplicate_order],
    }
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_SOURCE_ID"):
        readback.validate_source_identities(spec, docs_with_dup)


def test_forecast_10_vs_sitescore_360_store_population_comparison_forbids_forced_pairing() -> None:
    readback = _load_readback()
    forecast_spec = readback.forecast_simulated_spec(store_count=10)
    sitescore_spec = readback.sitescore_1899_simulated_spec(store_count=360)

    forecast_places = readback.expected_store_source_ids(forecast_spec.merchant_source_id, 10)
    sitescore_places = readback.expected_store_source_ids(sitescore_spec.merchant_source_id, 360)

    comparison = readback.compare_store_populations(
        forecast_spec,
        forecast_places,
        sitescore_spec,
        sitescore_places,
    )
    assert comparison["label"] == "SIMULATED"
    assert comparison["forced_pairing_forbidden"] is True
    assert comparison["left"]["store_count"] == 10
    assert comparison["right"]["store_count"] == 360
    assert comparison["mappable_count"] == 0
    assert comparison["unmappable_left_count"] == 10
    assert comparison["unmappable_right_count"] == 360
    assert comparison["mappable_basis"] == []
    assert set(comparison["non_mappable_reasons"]) >= {
        "DIFFERENT_TENANT_IDENTITY",
        "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS",
        "DIFFERENT_AS_OF_AND_GENERATION_LAYOUT",
        "NO_SHARED_OPENING_SNAPSHOT",
    }
    assert len(comparison["left"]["store_inventory"]) == 10
    assert len(comparison["right"]["store_inventory"]) == 360
    assert all(
        row.get("source_store_id") and row.get("store_id")
        for row in comparison["left"]["store_inventory"]
    )
    assert all(
        row.get("source_store_id") and row.get("store_id")
        for row in comparison["right"]["store_inventory"]
    )
    assert comparison["left"]["store_inventory_sha256"]
    assert comparison["right"]["store_inventory_sha256"]
    assert comparison["comparison_sha256"]

    # Swapping all 360 right-side disjoint IDs or changing mappable count must change manifest_version_sha256.
    docs_2 = _build_fixture_documents(store_count=2, as_of=forecast_spec.as_of, seed=forecast_spec.seed)
    forecast_2_spec = readback.forecast_simulated_spec(store_count=2)
    alt_right_places = [f"ALT-SITESCORE-STORE-{idx + 1:03d}" for idx in range(360)]
    manifest_orig_right = readback.build_simulated_snapshot_manifest(
        forecast_2_spec,
        docs_2,
        comparison_target_spec=sitescore_spec,
        comparison_target_place_ids=sitescore_places,
    )
    manifest_alt_right = readback.build_simulated_snapshot_manifest(
        forecast_2_spec,
        docs_2,
        comparison_target_spec=sitescore_spec,
        comparison_target_place_ids=alt_right_places,
    )
    assert (
        manifest_orig_right["store_population_comparison"]["right"]["store_inventory"]
        != manifest_alt_right["store_population_comparison"]["right"]["store_inventory"]
    )
    assert (
        manifest_orig_right["store_population_comparison"]["right"]["store_inventory_sha256"]
        != manifest_alt_right["store_population_comparison"]["right"]["store_inventory_sha256"]
    )
    assert (
        manifest_orig_right["store_population_comparison"]["comparison_sha256"]
        != manifest_alt_right["store_population_comparison"]["comparison_sha256"]
    )
    assert manifest_orig_right["manifest_version_sha256"] != manifest_alt_right["manifest_version_sha256"]

    same_tenant_2_spec = readback.forecast_simulated_spec(
        store_count=2, as_of="2026-12-03T00:00:00+00:00"
    )
    manifest_mappable_2 = readback.build_simulated_snapshot_manifest(
        forecast_2_spec,
        docs_2,
        comparison_target_spec=same_tenant_2_spec,
        comparison_target_place_ids=[doc["_id"] for doc in docs_2[SourceKind.PLACE]],
    )
    assert manifest_orig_right["store_population_comparison"]["mappable_count"] == 0
    assert manifest_mappable_2["store_population_comparison"]["mappable_count"] == 2
    assert manifest_orig_right["manifest_version_sha256"] != manifest_mappable_2["manifest_version_sha256"]

    # Same-tenant stores with identical source and canonical IDs DO map with explicit basis.
    same_tenant_b = readback.forecast_simulated_spec(
        store_count=5, as_of="2026-12-03T00:00:00+00:00"
    )
    same_cmp = readback.compare_store_populations(
        forecast_spec,
        forecast_places,
        same_tenant_b,
        forecast_places[:5],
    )
    assert same_cmp["mappable_count"] == 5
    assert same_cmp["unmappable_left_count"] == 5
    assert same_cmp["mappable_basis"] == ["EXACT_TENANT_SOURCE_AND_CANONICAL_STORE_MATCH"]

    with pytest.raises(readback.SimulatedDataValidationError, match="FORCED_PAIRING_FORBIDDEN"):
        readback.compare_store_populations(
            forecast_spec,
            forecast_places,
            sitescore_spec,
            sitescore_places,
            allow_forced_pairing=True,
        )


def test_cross_tenant_same_id_and_identity_conflict_fail_closed() -> None:
    readback = _load_readback()
    forecast_spec = readback.forecast_simulated_spec(store_count=2)
    sitescore_spec = readback.sitescore_1899_simulated_spec(store_count=2)

    shared_source_store_id = "SHARED-COLLISION-STORE-001"
    conflict_cmp = readback.compare_store_populations(
        forecast_spec,
        [shared_source_store_id],
        sitescore_spec,
        [shared_source_store_id],
    )
    assert conflict_cmp["has_identity_conflict"] is True
    assert conflict_cmp["mappable_count"] == 0
    assert conflict_cmp["identity_conflicts"][0]["conflict_type"] == "CROSS_TENANT_SAME_SOURCE_ID"
    assert "CROSS_TENANT_IDENTITY_CONFLICT" in conflict_cmp["non_mappable_reasons"]
    assert "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS" not in conflict_cmp["non_mappable_reasons"]

    # Cross-tenant order referencing a foreign merchant for an owned place must fail reconciliation.
    docs = _build_fixture_documents(store_count=2, as_of=forecast_spec.as_of, seed=forecast_spec.seed)
    foreign_order = deepcopy(docs[SourceKind.ORDERS][0])
    foreign_order["_id"] = "FOREIGN-TENANT-ORDER-001"
    foreign_order["id"] = "FOREIGN-TENANT-ORDER-001"
    foreign_order["orderId"] = "FOREIGN-TENANT-ORDER-001"
    foreign_order["merchant"] = {"_id": sitescore_spec.merchant_source_id}

    with pytest.raises(readback.SimulatedDataValidationError, match="TENANT_OWNERSHIP_MISMATCH"):
        readback.validate_source_identities(
            forecast_spec,
            {**docs, SourceKind.ORDERS: [*docs[SourceKind.ORDERS], foreign_order]},
        )

    rec = readback.reconcile_simulated_dataset(
        forecast_spec,
        docs,
        replay=False,
        extra_order_documents=[foreign_order],
    )
    assert rec["quarantined_count"] == 1
    assert rec["quarantine_reason_counts"] == {"TENANT_OWNERSHIP_MISMATCH": 1}
    assert rec["every_order_landed_once"] is False

    # Direct lineage identity conflict across tenants in _StrictLineageCanonicalStore raises and keeps owner.
    store = readback._StrictLineageCanonicalStore()
    docs_a = _build_fixture_documents(
        merchant_id=forecast_spec.merchant_source_id,
        store_count=1,
        as_of=forecast_spec.as_of,
    )
    readback._run_backfill_pass(forecast_spec, docs_a, store, resume=True)
    orig_lineage = dict(store.lineage_by_key)

    runner_store = readback._StrictLineageCanonicalStore()
    assert runner_store is not store
    conflicting_place_env = envelope_for_document(
        SourceKind.PLACE,
        {
            **docs_a[SourceKind.PLACE][0],
            "merchant": {"_id": sitescore_spec.merchant_source_id},
            "merchantId": sitescore_spec.merchant_source_id,
        },
        run_id="run-conflict",
        observed_at=forecast_spec.as_of,
    )
    with pytest.raises(ValueError, match="identity conflict"):
        store._record_lineage(
            conflicting_place_env,
            sitescore_spec.tenant_id,
            "core.stores",
            store_id_for_place(docs_a[SourceKind.PLACE][0]["_id"]),
        )
    assert store.lineage_by_key == orig_lineage

    # Confirm DataPlaneRunner + MongoSource stays unaffected on valid single-tenant pass.
    config = readback.DataPlaneConfig(
        mongo_uri="mongodb+srv://simulated@approved.example/fongniao_prod",
        postgres_dsn="postgresql://simulated@sql.example/oday",
        batch_size=100,
        max_records_per_run=1000,
    )
    db = readback._Database({k.value: readback._Collection(v) for k, v in docs_a.items()})
    runner = DataPlaneRunner(
        config,
        source=MongoSource(config, database=db),
        raw_loader=type("L", (), {"load": staticmethod(runner_store.load_raw)})(),
        canonical_store=runner_store,
    )
    summary = runner.run_partition(
        SourceKind.MERCHANT,
        BackfillWindow(forecast_spec.as_of - timedelta(days=1), forecast_spec.as_of, "ref-1"),
    )
    assert summary.status == "SUCCEEDED"


def test_scenario_event_injection_isolation_replay_and_all_four_event_types() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=4)
    docs = _build_fixture_documents(store_count=4, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    manifest_no_events = readback.build_simulated_snapshot_manifest(spec, docs, scenario_events=[])
    manifest_with_events = readback.build_simulated_snapshot_manifest(
        spec, docs, scenario_events=events
    )
    manifest_reordered = readback.build_simulated_snapshot_manifest(
        spec, docs, scenario_events=list(reversed(events))
    )

    assert manifest_no_events["operational_content_sha256"] == manifest_with_events["operational_content_sha256"]
    assert manifest_with_events["scenario_content_sha256"] == manifest_reordered["scenario_content_sha256"]
    isolation = manifest_with_events["scenario_isolation"]
    assert isolation["label"] == "SIMULATED"
    assert isolation["isolation_channel"] == "scenario_injection"
    assert isolation["excluded_from_operational_transactions"] is True
    assert isolation["event_types_present"] == ["construction", "lease", "outage", "promotion"]
    for evt in isolation["events"]:
        assert evt["scenario_id"].startswith("SCN-")
        assert evt["effective_from"] < evt["effective_until"]
        assert evt["expected_observations"]

    # Operational order carrying scenario contamination fails closed.
    contaminated = deepcopy(docs)
    contaminated[SourceKind.ORDERS][0]["scenario_id"] = "SCN-OUTAGE-001"
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.validate_and_separate_scenario_events(spec, contaminated, events)

    # Event ID colliding with operational order ID fails closed.
    colliding_event = readback.SimulatedScenarioEvent(
        scenario_id="SCN-COLLIDE-001",
        event_id=docs[SourceKind.ORDERS][0]["_id"],
        event_type="outage",
        tenant_id=str(spec.tenant_id),
        store_id=str(store_id_for_place(place_ids[0])),
        effective_from=spec.as_of - timedelta(days=3),
        effective_until=spec.as_of - timedelta(days=2),
        injected_at=spec.as_of - timedelta(days=3),
        expected_observations={"zero_revenue_reason": "DEVICE_OUTAGE"},
    )
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_ORDER_ID_COLLISION"):
        readback.validate_and_separate_scenario_events(spec, docs, [colliding_event])

    # Non-SIMULATED event or wrong tenant fails closed.
    with pytest.raises(readback.SimulatedDataValidationError, match="NON_SIMULATED_LABEL"):
        readback.SimulatedScenarioEvent(
            scenario_id="SCN-BAD",
            event_id="EVT-BAD",
            event_type="outage",
            tenant_id=str(spec.tenant_id),
            store_id=str(store_id_for_place(place_ids[0])),
            effective_from=spec.as_of - timedelta(days=3),
            effective_until=spec.as_of - timedelta(days=2),
            injected_at=spec.as_of - timedelta(days=3),
            expected_observations={"x": 1},
            label="REAL",
        )

    wrong_tenant_evt = readback.SimulatedScenarioEvent(
        scenario_id="SCN-TENANT",
        event_id="EVT-TENANT",
        event_type="lease",
        tenant_id=str(readback.sitescore_1899_simulated_spec().tenant_id),
        store_id=str(store_id_for_place(place_ids[0])),
        effective_from=spec.as_of - timedelta(days=3),
        effective_until=spec.as_of - timedelta(days=2),
        injected_at=spec.as_of - timedelta(days=3),
        expected_observations={"lease_action": "exit"},
    )
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_TENANT_OR_STORE_MISMATCH"):
        readback.validate_and_separate_scenario_events(spec, docs, [wrong_tenant_evt])


def test_point_in_time_future_information_exclusion_for_orders_and_scenarios() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    valid_events = readback.default_simulated_scenario_events(spec, place_ids)

    future_order = deepcopy(docs[SourceKind.ORDERS][0])
    future_order["_id"] = "FUTURE-ORDER-001"
    future_order["id"] = "FUTURE-ORDER-001"
    future_order["orderId"] = "FUTURE-ORDER-001"
    future_order["createdAt"] = spec.as_of + timedelta(hours=1)
    future_order["updatedAt"] = spec.as_of + timedelta(hours=1, minutes=2)

    docs_with_future = {
        **docs,
        SourceKind.ORDERS: [*docs[SourceKind.ORDERS], future_order],
    }
    with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_INFORMATION_LEAKAGE"):
        readback.validate_no_future_leakage(docs_with_future, spec.as_of)

    future_event = readback.SimulatedScenarioEvent(
        scenario_id="SCN-FUTURE-001",
        event_id="EVT-FUTURE-001",
        event_type="construction",
        tenant_id=str(spec.tenant_id),
        store_id=str(store_id_for_place(place_ids[0])),
        effective_from=spec.as_of + timedelta(days=1),
        effective_until=spec.as_of + timedelta(days=2),
        injected_at=spec.as_of + timedelta(days=1),
        expected_observations={"access_restriction": "future"},
    )
    with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_INFORMATION_LEAKAGE"):
        readback.validate_and_separate_scenario_events(spec, docs, [*valid_events, future_event])

    manifest = readback.build_simulated_snapshot_manifest(
        spec,
        docs_with_future,
        scenario_events=[*valid_events, future_event],
        filter_future=True,
    )
    assert manifest["per_kind_counts"]["orders"] == len(docs[SourceKind.ORDERS])
    assert manifest["excluded_future_documents"] == [
        {
            "source_kind": "orders",
            "source_id": "FUTURE-ORDER-001",
            "reason": "FUTURE_INFORMATION_EXCLUDED",
            "fields": {
                "createdAt": (spec.as_of + timedelta(hours=1)).isoformat(),
                "updatedAt": (spec.as_of + timedelta(hours=1, minutes=2)).isoformat(),
            },
            "as_of": spec.as_of.isoformat(),
        }
    ]
    assert manifest["excluded_future_events"] == [
        {
            "scenario_id": "SCN-FUTURE-001",
            "event_id": "EVT-FUTURE-001",
            "reason": "FUTURE_INFORMATION_EXCLUDED",
            "injected_at": (spec.as_of + timedelta(days=1)).isoformat(),
            "effective_from": (spec.as_of + timedelta(days=1)).isoformat(),
            "as_of": spec.as_of.isoformat(),
        }
    ]
    assert manifest["scenario_isolation"]["event_count"] == len(valid_events)

    # Reconciliation and combined receipt must use the same as_of-filtered inputs.
    with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_INFORMATION_LEAKAGE"):
        readback.reconcile_simulated_dataset(spec, docs_with_future)

    with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_INFORMATION_LEAKAGE"):
        readback.build_simulated_manifest_receipt(
            spec,
            docs_with_future,
            scenario_events=[*valid_events, future_event],
            filter_future=False,
        )

    receipt = readback.build_simulated_manifest_receipt(
        spec,
        docs_with_future,
        scenario_events=[*valid_events, future_event],
        filter_future=True,
        replay=True,
    )
    assert receipt["per_kind_counts"]["orders"] == 3
    assert receipt["reconciliation"]["source_orders"] == 3
    assert receipt["reconciliation"]["canonical_transactions"] == 3
    assert receipt["reconciliation"]["order_lineage_rows"] == 3
    assert receipt["reconciliation"]["reconciled"] is True
    assert receipt["reconciliation"]["replay_verified"] is True
    assert receipt["reconciliation"]["proves_native_postgres_persistence"] is False
    assert receipt["reconciliation"]["persistence_backend"] == "in_memory_strict_lineage_double"
    assert receipt["reconciliation"]["excluded_future_documents_count"] == 0
    assert len(receipt["excluded_future_documents"]) == 1
    assert receipt["excluded_future_documents"][0]["source_id"] == "FUTURE-ORDER-001"

    filtered_rec = readback.reconcile_simulated_dataset(
        spec, docs_with_future, filter_future=True, replay=True
    )
    assert filtered_rec["source_orders"] == 3
    assert filtered_rec["excluded_future_documents_count"] == 1


def test_manifest_cli_entrypoint_aligns_as_of_filtering_with_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    future_order = deepcopy(docs[SourceKind.ORDERS][0])
    future_order["_id"] = "FUTURE-ORDER-001"
    future_order["id"] = "FUTURE-ORDER-001"
    future_order["orderId"] = "FUTURE-ORDER-001"
    future_order["createdAt"] = spec.as_of + timedelta(hours=1)
    future_order["updatedAt"] = spec.as_of + timedelta(hours=1, minutes=2)
    docs_with_future = {
        **docs,
        SourceKind.ORDERS: [*docs[SourceKind.ORDERS], future_order],
    }

    class _StubSyntheticConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class _StubSyntheticDataset:
        def __init__(self, config: _StubSyntheticConfig) -> None:
            self.config = config

    stub_synthetic = type(
        "StubSynthetic",
        (),
        {"SyntheticConfig": _StubSyntheticConfig, "SyntheticDataset": _StubSyntheticDataset},
    )
    stub_seeder = type(
        "StubSeeder",
        (),
        {"bson_documents": staticmethod(lambda _dataset: deepcopy(docs_with_future))},
    )
    monkeypatch.setattr(
        readback,
        "_load_generator",
        lambda _scratch: (stub_synthetic, stub_seeder, dict(readback.EXPECTED_GENERATOR_SHA256)),
    )

    out_path = tmp_path / "manifest.json"
    exit_code = readback.main(
        [
            "--mode",
            "manifest",
            "--as-of",
            "2026-12-02",
            "--stores",
            "2",
            "--include-default-scenarios",
            "--scratch",
            str(tmp_path / "scratch"),
            "--out",
            str(out_path),
        ]
    )
    assert exit_code == 0
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["per_kind_counts"]["orders"] == 3
    assert payload["reconciliation"]["source_orders"] == 3
    assert payload["reconciliation"]["canonical_transactions"] == 3
    assert payload["reconciliation"]["order_lineage_rows"] == 3
    assert payload["reconciliation"]["proves_native_postgres_persistence"] is False
    assert payload["excluded_future_documents"][0]["source_id"] == "FUTURE-ORDER-001"


def test_orphan_store_and_merchant_field_conflict_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    valid_events = readback.default_simulated_scenario_events(spec, place_ids)

    # All places future-dated => 0 admitted stores => orphan devices, orders, and events must fail.
    docs_future_places = deepcopy(docs)
    for place in docs_future_places[SourceKind.PLACE]:
        place["updatedAt"] = spec.as_of + timedelta(days=1)

    with pytest.raises(readback.SimulatedDataValidationError, match="ORPHAN_STORE_REFERENCE"):
        readback.build_simulated_snapshot_manifest(
            spec,
            docs_future_places,
            scenario_events=valid_events,
            filter_future=True,
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="ORPHAN_STORE_REFERENCE"):
        readback.build_simulated_manifest_receipt(
            spec,
            docs_future_places,
            scenario_events=valid_events,
            filter_future=True,
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="ORPHAN_STORE_REFERENCE"):
        readback.reconcile_simulated_dataset(spec, docs_future_places, filter_future=True)

    with pytest.raises(
        readback.SimulatedDataValidationError, match="SCENARIO_TENANT_OR_STORE_MISMATCH"
    ):
        readback.validate_and_separate_scenario_events(
            spec,
            {**docs, SourceKind.PLACE: []},
            valid_events,
        )

    # Place with conflicting merchant._id vs merchantId must fail closed at every entry point.
    docs_conflict = deepcopy(docs)
    docs_conflict[SourceKind.PLACE][0]["merchantId"] = readback.SITESCORE_MERCHANT_ID

    with pytest.raises(readback.SimulatedDataValidationError, match="IDENTITY_FIELD_CONFLICT"):
        readback.validate_source_identities(spec, docs_conflict)
    with pytest.raises(readback.SimulatedDataValidationError, match="IDENTITY_FIELD_CONFLICT"):
        readback.build_simulated_manifest_receipt(spec, docs_conflict)
    with pytest.raises(readback.SimulatedDataValidationError, match="IDENTITY_FIELD_CONFLICT"):
        readback.reconcile_simulated_dataset(spec, docs_conflict)


def test_pinned_generator_loader_verifies_digests_and_protects_historical_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    readback = _load_readback()

    # Digest mismatch must fail closed BEFORE writing or executing scratch modules.
    monkeypatch.setattr(readback, "_git", lambda *args: "tampered-generator-source\n")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        readback._load_generator(tmp_path / "tampered")
    assert not (tmp_path / "tampered" / "synthetic_source.py").exists()

    # Missing git commit in shallow CI clones produces an explicit error rather than silent fallback.
    def _missing_commit(*args: str) -> str:
        raise subprocess.CalledProcessError(128, ["git", *args], stderr="fatal: bad object")

    monkeypatch.setattr(readback, "_git", _missing_commit)
    with pytest.raises(RuntimeError, match="181f614275c2"):
        readback._load_generator(tmp_path / "missing")

    # Overwriting historical readback JSON must be refused.
    with pytest.raises(
        readback.SimulatedDataValidationError, match="HISTORICAL_READBACK_OVERWRITE_FORBIDDEN"
    ):
        readback.main(
            [
                "--mode",
                "manifest",
                "--scratch",
                str(tmp_path / "s"),
                "--out",
                str(readback.HISTORICAL_READBACK_PATH),
            ]
        )

    # --print-schema exposes downstream JSON schema cleanly without git history.
    assert readback.main(["--print-schema"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["properties"]["schema_version"]["const"] == readback.SIMULATION_SCHEMA_VERSION
    assert schema["properties"]["label"]["const"] == "SIMULATED"
    assert hashlib.sha256(b"x").hexdigest()  # sanity check sha256 formatting availability


def test_reference_quarantine_and_incomplete_closure_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)

    # Finding 1: delete `product` from first DEVICE -> native project_device quarantines it.
    docs_bad_device = deepcopy(docs)
    del docs_bad_device[SourceKind.DEVICE][0]["product"]

    rec = readback.reconcile_simulated_dataset(spec, docs_bad_device, replay=True)
    assert rec["quarantined_count"] == 1
    assert rec["reference_quarantined_count"] == 1
    assert rec["quarantine_reason_counts"] == {"MISSING_REQUIRED_FIELD": 1}
    assert rec["reference_reconciliation"]["device"]["source_count"] == 2
    assert rec["reference_reconciliation"]["device"]["valid_loaded"] == 1
    assert rec["reference_reconciliation"]["device"]["canonical_count"] == 1
    assert rec["reference_reconciliation"]["device"]["quarantined_count"] == 1
    assert rec["reference_reconciliation"]["device"]["reference_snapshot_sealed"] is False
    assert rec["reference_reconciliation"]["device"]["reconciled"] is False
    assert rec["all_references_reconciled"] is False
    assert rec["reconciled"] is False
    assert rec["replay_verified"] is False
    assert rec["every_order_landed_once"] is False

    with pytest.raises(readback.SimulatedDataValidationError, match="RECONCILIATION_FAILED"):
        readback.build_simulated_manifest_receipt(spec, docs_bad_device, replay=True)

    # Deleting `title` from first PLACE must also fail closed at manifest receipt.
    docs_bad_place = deepcopy(docs)
    del docs_bad_place[SourceKind.PLACE][0]["title"]
    with pytest.raises(readback.SimulatedDataValidationError, match="RECONCILIATION_FAILED"):
        readback.build_simulated_manifest_receipt(spec, docs_bad_place, replay=True)


def test_explicit_comparison_target_place_ids_preserved_and_bilateral_config_bound() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    sitescore_places = readback.expected_store_source_ids(readback.SITESCORE_MERCHANT_ID, 360)

    # Finding 2a: passing only comparison_target_place_ids must keep the explicit list.
    colliding_360 = [docs[SourceKind.PLACE][0]["_id"], *sitescore_places[1:]]
    receipt_collision = readback.build_simulated_manifest_receipt(
        spec,
        docs,
        comparison_target_place_ids=colliding_360,
        replay=False,
    )
    cmp_collision = receipt_collision["store_population_comparison"]
    assert cmp_collision["has_identity_conflict"] is True
    conflict_types = {row["conflict_type"] for row in cmp_collision["identity_conflicts"]}
    assert conflict_types == {"CROSS_TENANT_SAME_SOURCE_ID", "STORE_ID_TENANT_CONFLICT"}
    assert "CROSS_TENANT_IDENTITY_CONFLICT" in cmp_collision["non_mappable_reasons"]
    assert "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS" not in cmp_collision["non_mappable_reasons"]

    # Finding 2b: changing right-side SiteScore seed must change comparison & manifest versions.
    receipt_default = readback.build_simulated_manifest_receipt(spec, docs, replay=False)
    sitescore_alt_seed = readback.sitescore_1899_simulated_spec(seed=20261112)
    receipt_alt_seed = readback.build_simulated_manifest_receipt(
        spec,
        docs,
        comparison_target_spec=sitescore_alt_seed,
        replay=False,
    )
    assert receipt_default["store_population_comparison"]["left"]["config_sha256"] == spec.config_sha256()
    assert (
        receipt_default["store_population_comparison"]["right"]["config_sha256"]
        != receipt_alt_seed["store_population_comparison"]["right"]["config_sha256"]
    )
    assert (
        receipt_default["store_population_comparison_sha256"]
        != receipt_alt_seed["store_population_comparison_sha256"]
    )
    assert (
        receipt_default["manifest_version_sha256"]
        != receipt_alt_seed["manifest_version_sha256"]
    )


def test_mongo_key_source_id_canonical_tx_and_transaction_id_scenario_collision_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    # Finding 3a: duplicate Mongo _id & id with distinct orderId fails closed.
    docs_dup_mongo = deepcopy(docs)
    docs_dup_mongo[SourceKind.ORDERS][1]["_id"] = docs_dup_mongo[SourceKind.ORDERS][0]["_id"]
    docs_dup_mongo[SourceKind.ORDERS][1]["id"] = docs_dup_mongo[SourceKind.ORDERS][0]["id"]
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_MONGO_ID"):
        readback.validate_source_identities(spec, docs_dup_mongo)
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_MONGO_ID"):
        readback.reconcile_simulated_dataset(spec, docs_dup_mongo, replay=False)
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_MONGO_ID"):
        readback.build_simulated_manifest_receipt(spec, docs_dup_mongo, replay=False)

    # Finding 3b: duplicate source_id via shared transactionId (distinct _id/id/orderId) fails closed.
    docs_dup_source = deepcopy(docs)
    docs_dup_source[SourceKind.ORDERS][0]["transactionId"] = "SHARED-SRC-TX-001"
    docs_dup_source[SourceKind.ORDERS][1]["transactionId"] = "SHARED-SRC-TX-001"
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_SOURCE_ID"):
        readback.validate_source_identities(spec, docs_dup_source)
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_SOURCE_ID"):
        readback.build_simulated_manifest_receipt(spec, docs_dup_source, replay=False)

    # Finding 3c: duplicate canonical transaction UUID via shared orderId (distinct _id/id/transactionId).
    docs_dup_tx = deepcopy(docs)
    docs_dup_tx[SourceKind.ORDERS][0]["transactionId"] = "TX-SRC-001"
    docs_dup_tx[SourceKind.ORDERS][1]["transactionId"] = "TX-SRC-002"
    docs_dup_tx[SourceKind.ORDERS][1]["orderId"] = docs_dup_tx[SourceKind.ORDERS][0]["orderId"]
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_TRANSACTION_ID"):
        readback.validate_source_identities(spec, docs_dup_tx)
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_TRANSACTION_ID"):
        readback.build_simulated_manifest_receipt(spec, docs_dup_tx, replay=False)

    # Finding 3d: order transactionId colliding with default scenario event_id EVT-OUTAGE-001 fails closed.
    docs_evt_collision = deepcopy(docs)
    docs_evt_collision[SourceKind.ORDERS][0]["transactionId"] = "EVT-OUTAGE-001"
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_ORDER_ID_COLLISION"):
        readback.validate_and_separate_scenario_events(spec, docs_evt_collision, events)
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_ORDER_ID_COLLISION"):
        readback.build_simulated_manifest_receipt(
            spec, docs_evt_collision, scenario_events=events, replay=False
        )


def test_shared_timestamp_normalization_snapshot_set_check_and_stable_future_exclusions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs_dt = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs_dt[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    # Finding 4a: ISO Z string for identical instant must match datetime snapshot & version hashes.
    docs_iso_z = deepcopy(docs_dt)
    created_dt = docs_iso_z[SourceKind.ORDERS][0]["createdAt"]
    docs_iso_z[SourceKind.ORDERS][0]["createdAt"] = created_dt.astimezone(UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    receipt_dt = readback.build_simulated_manifest_receipt(
        spec, docs_dt, scenario_events=events, replay=True
    )
    receipt_iso_z = readback.build_simulated_manifest_receipt(
        spec, docs_iso_z, scenario_events=events, replay=True
    )
    assert receipt_dt["operational_content_sha256"] == receipt_iso_z["operational_content_sha256"]
    assert receipt_dt["per_kind_sha256"] == receipt_iso_z["per_kind_sha256"]
    assert receipt_dt["manifest_version_sha256"] == receipt_iso_z["manifest_version_sha256"]
    assert (
        receipt_dt["reconciliation"]["snapshot_set_checksum_by_kind"]
        == receipt_iso_z["reconciliation"]["snapshot_set_checksum_by_kind"]
    )
    assert receipt_iso_z["reconciliation"]["snapshot_set_verified"] is True
    assert receipt_iso_z["reconciliation"]["reconciled"] is True
    assert receipt_iso_z["reconciliation"]["replay_verified"] is True

    # Finding 4b: snapshot digest mismatch with equal counts must fail closed.
    orig_reconcile = readback._reconcile_simulated_dataset_with_snapshots

    def _tampered_reconcile(*args: Any, **kwargs: Any):
        rec_payload, digests = orig_reconcile(*args, **kwargs)
        tampered = {k: list(v) for k, v in digests.items()}
        tampered["orders"][0] = f"{tampered['orders'][0]}-tampered"
        return rec_payload, tampered

    monkeypatch.setattr(readback, "_reconcile_simulated_dataset_with_snapshots", _tampered_reconcile)
    with pytest.raises(readback.SimulatedDataValidationError, match="MANIFEST_RECONCILIATION_MISMATCH"):
        readback.build_simulated_manifest_receipt(spec, docs_dt, scenario_events=events, replay=False)
    monkeypatch.undo()

    # Finding 4c: reversed input orders & events with multiple future exclusions keep identical manifest_version_sha256.
    docs_future = deepcopy(docs_dt)
    docs_future[SourceKind.ORDERS][0]["updatedAt"] = spec.as_of + timedelta(days=1)
    docs_future[SourceKind.ORDERS][1]["updatedAt"] = spec.as_of + timedelta(days=1)
    future_events = [
        readback.SimulatedScenarioEvent(
            scenario_id="SCN-FUTURE-A",
            event_id="EVT-FUTURE-A",
            event_type="outage",
            tenant_id=str(spec.tenant_id),
            store_id=str(store_id_for_place(place_ids[0])),
            effective_from=spec.as_of + timedelta(days=1),
            effective_until=spec.as_of + timedelta(days=2),
            injected_at=spec.as_of + timedelta(days=1),
            expected_observations={"zero_revenue_reason": "FUTURE_A"},
        ),
        readback.SimulatedScenarioEvent(
            scenario_id="SCN-FUTURE-B",
            event_id="EVT-FUTURE-B",
            event_type="lease",
            tenant_id=str(spec.tenant_id),
            store_id=str(store_id_for_place(place_ids[1])),
            effective_from=spec.as_of + timedelta(days=2),
            effective_until=spec.as_of + timedelta(days=3),
            injected_at=spec.as_of + timedelta(days=2),
            expected_observations={"lease_action": "FUTURE_B"},
        ),
    ]
    docs_future_rev = {kind: list(reversed(items)) for kind, items in docs_future.items()}

    manifest_fwd = readback.build_simulated_manifest_receipt(
        spec,
        docs_future,
        scenario_events=[*events, *future_events],
        filter_future=True,
        replay=True,
    )
    manifest_rev = readback.build_simulated_manifest_receipt(
        spec,
        docs_future_rev,
        scenario_events=list(reversed([*events, *future_events])),
        filter_future=True,
        replay=True,
    )
    assert manifest_fwd["operational_content_sha256"] == manifest_rev["operational_content_sha256"]
    assert manifest_fwd["excluded_future_documents"] == manifest_rev["excluded_future_documents"]
    assert manifest_fwd["excluded_future_events"] == manifest_rev["excluded_future_events"]
    assert manifest_fwd["manifest_version_sha256"] == manifest_rev["manifest_version_sha256"]


def test_native_projection_identity_collision_is_rejected_before_receipt() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2)
    first, second = docs[SourceKind.ORDERS][:2]
    del first["orderId"]
    first["transactionId"] = "TX-ONLY"
    second["orderId"] = first["_id"]
    # Pre-projection IDs are distinct. MongoSource drops transactionId for ORDERS,
    # making both native source IDs and canonical UUIDs collide.
    readback.validate_source_identities(spec, docs)
    for entry in (readback.build_simulated_snapshot_manifest,
                  readback.build_simulated_manifest_receipt,
                  readback.reconcile_simulated_dataset):
        with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_SOURCE_ID"):
            entry(spec, docs)


def test_native_projection_snapshots_match_without_losing_source_scenario_guard() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2)
    baseline = readback.build_simulated_manifest_receipt(spec, docs)
    docs[SourceKind.ORDERS][0]["transactionId"] = "TX-IGNORED-BY-NATIVE-PROJECTION"
    receipt = readback.build_simulated_manifest_receipt(spec, docs)
    assert receipt["per_kind_sha256"] == baseline["per_kind_sha256"]
    assert receipt["reconciliation"]["snapshot_set_verified"] is True
    assert receipt["reconciliation"]["replay_verified"] is True
    docs[SourceKind.ORDERS][0]["scenario_id"] = "SCN-HIDDEN-BY-PROJECTION"
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.build_simulated_manifest_receipt(spec, docs)


@pytest.mark.parametrize("missing", ["all", "one_store"])
def test_filtered_missing_store_population_cannot_report_success(missing: str) -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2)
    if missing == "all":
        for rows in docs.values():
            for row in rows:
                row["updatedAt"] = spec.as_of + timedelta(days=1)
    else:
        # Remove one entire store subtree by the as_of filter, not just its place.
        place = docs[SourceKind.PLACE][1]["_id"]
        for kind, rows in docs.items():
            for row in rows:
                if (kind is SourceKind.PLACE and row["_id"] == place) or row.get("place") == {"_id": place}:
                    row["updatedAt"] = spec.as_of + timedelta(days=1)
    for entry in (readback.build_simulated_snapshot_manifest,
                  readback.build_simulated_manifest_receipt,
                  readback.reconcile_simulated_dataset):
        with pytest.raises(readback.SimulatedDataValidationError, match="MISSING_REQUIRED_STORE_POPULATION"):
            entry(spec, docs, filter_future=True)


def test_only_executed_native_reference_kinds_can_be_sealed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2)
    receipt = readback.build_simulated_manifest_receipt(spec, docs)
    refs = receipt["reconciliation"]["reference_reconciliation"]
    assert refs["merchant"]["reconciled"] is True
    assert refs["merchant"]["reference_snapshot_sealed"] is False
    assert refs["place"]["reference_snapshot_sealed"] is True
    assert refs["device"]["reference_snapshot_sealed"] is True
    empty = readback._run_backfill_pass(spec, {}, readback._StrictLineageCanonicalStore(), resume=True)
    for info in empty["reference_runs"].values():
        assert info["status"] == "EMPTY"
        assert info["partition_complete"] is False
        assert info["reference_snapshot_sealed"] is False


def test_duplicate_comparison_stores_and_unpinned_generator_claims_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2)
    places = readback.expected_store_source_ids(readback.SITESCORE_MERCHANT_ID, 360)
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_STORE_ID"):
        readback.build_simulated_manifest_receipt(
            spec, docs, comparison_target_place_ids=[*places, places[0]]
        )
    for digests in ({}, {readback.GENERATOR_FILES[0]: "0" * 64},
                    {**readback.EXPECTED_GENERATOR_SHA256, readback.GENERATOR_FILES[0]: "0" * 64}):
        with pytest.raises(readback.SimulatedDataValidationError, match="PINNED_GENERATOR_MISMATCH"):
            readback.build_simulated_manifest_receipt(spec, docs, generator_digests=digests)


def test_nested_scenario_contamination_and_direct_reconcile_isolation_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    # Finding 1a: nested scenario dict inside payment (retained by Mongo ORDERS projection).
    docs_nested = deepcopy(docs)
    docs_nested[SourceKind.ORDERS][0]["payment"]["injection"] = events[0].to_dict()
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.build_simulated_manifest_receipt(
            spec, docs_nested, scenario_events=events, filter_future=True
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.build_simulated_snapshot_manifest(
            spec, docs_nested, scenario_events=events, filter_future=True
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.reconcile_simulated_dataset(spec, docs_nested)

    # Finding 1b: top-level scenario_id on an order must fail closed even on direct reconcile_simulated_dataset.
    docs_top = deepcopy(docs)
    docs_top[SourceKind.ORDERS][0]["scenario_id"] = "SCN-OUTAGE-001"
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.reconcile_simulated_dataset(spec, docs_top)
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.build_simulated_manifest_receipt(
            spec, docs_top, scenario_events=events, filter_future=True
        )

    # Finding 1c: smuggling scenario_id as a nested string value without scenario keys must fail closed.
    docs_smuggled_val = deepcopy(docs)
    docs_smuggled_val[SourceKind.ORDERS][0]["payment"]["note"] = events[0].scenario_id
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.build_simulated_manifest_receipt(
            spec, docs_smuggled_val, scenario_events=events, filter_future=True
        )
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.reconcile_simulated_dataset(spec, docs_smuggled_val, scenario_events=events)

    # Finding 1d: nested contamination in extra_order_documents must also fail closed.
    extra_contaminated = deepcopy(docs[SourceKind.ORDERS][0])
    extra_contaminated["_id"] = "EXTRA-CONTAMINATED-001"
    extra_contaminated["id"] = "EXTRA-CONTAMINATED-001"
    extra_contaminated["orderId"] = "EXTRA-CONTAMINATED-001"
    extra_contaminated["payment"]["injection"] = events[0].to_dict()
    with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
        readback.reconcile_simulated_dataset(
            spec, docs, extra_order_documents=[extra_contaminated], scenario_events=events
        )


def test_dual_id_reference_conflict_and_extra_order_identity_bypass_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)

    # Finding 2a: conflicting _id vs id inside merchant reference dict.
    docs_merchant_dual = deepcopy(docs)
    docs_merchant_dual[SourceKind.ORDERS][0]["merchant"]["id"] = readback.SITESCORE_MERCHANT_ID
    for fn in (
        lambda: readback.validate_source_identities(spec, docs_merchant_dual),
        lambda: readback.build_simulated_manifest_receipt(spec, docs_merchant_dual),
        lambda: readback.reconcile_simulated_dataset(spec, docs_merchant_dual),
    ):
        with pytest.raises(readback.SimulatedDataValidationError, match="IDENTITY_FIELD_CONFLICT"):
            fn()

    # Finding 2b: conflicting _id vs id inside device reference dict.
    docs_device_dual = deepcopy(docs)
    docs_device_dual[SourceKind.ORDERS][0]["device"]["id"] = docs[SourceKind.DEVICE][1]["_id"]
    for fn in (
        lambda: readback.validate_source_identities(spec, docs_device_dual),
        lambda: readback.build_simulated_manifest_receipt(spec, docs_device_dual),
        lambda: readback.reconcile_simulated_dataset(spec, docs_device_dual),
    ):
        with pytest.raises(readback.SimulatedDataValidationError, match="IDENTITY_FIELD_CONFLICT"):
            fn()

    # Finding 2c: extra_order_documents cannot bypass DEVICE_STORE_MISMATCH or dual-ID checks.
    docs_without_first = deepcopy(docs)
    mismatched_order = docs_without_first[SourceKind.ORDERS].pop(0)
    mismatched_order["device"] = {"_id": docs[SourceKind.DEVICE][1]["_id"]}
    with pytest.raises(readback.SimulatedDataValidationError, match="DEVICE_STORE_MISMATCH"):
        readback.reconcile_simulated_dataset(
            spec, docs_without_first, extra_order_documents=[mismatched_order]
        )

    extra_dual_id = deepcopy(docs[SourceKind.ORDERS][0])
    extra_dual_id["_id"] = "EXTRA-DUAL-ID-001"
    extra_dual_id["id"] = "EXTRA-DUAL-ID-001"
    extra_dual_id["orderId"] = "EXTRA-DUAL-ID-001"
    extra_dual_id["device"]["id"] = docs[SourceKind.DEVICE][1]["_id"]
    with pytest.raises(readback.SimulatedDataValidationError, match="IDENTITY_FIELD_CONFLICT"):
        readback.reconcile_simulated_dataset(spec, docs, extra_order_documents=[extra_dual_id])


def test_receipt_scenario_isolation_is_decoupled_from_mutable_event_inputs() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    raw_obs = {"zero_revenue_reason": "DEVICE_OUTAGE", "affected_device_index": 0}
    custom_event = readback.SimulatedScenarioEvent(
        scenario_id="SCN-CUSTOM-001",
        event_id="EVT-CUSTOM-001",
        event_type="outage",
        tenant_id=str(spec.tenant_id),
        store_id=str(store_id_for_place(place_ids[0])),
        effective_from=spec.as_of - timedelta(days=5),
        effective_until=spec.as_of - timedelta(days=4),
        injected_at=spec.as_of - timedelta(days=5),
        expected_observations=raw_obs,
    )
    orig_event_sha = custom_event.content_sha256()
    raw_obs["affected_device_index"] = 77
    assert custom_event.expected_observations["affected_device_index"] == 0
    assert custom_event.content_sha256() == orig_event_sha

    # Finding 3: mutating events[0].expected_observations after receipt creation must not mutate old receipt.
    receipt_1 = readback.build_simulated_manifest_receipt(
        spec, docs, scenario_events=events, filter_future=True
    )
    orig_scenario_sha = receipt_1["scenario_content_sha256"]
    orig_manifest_sha = receipt_1["manifest_version_sha256"]
    assert readback.sha256_json(receipt_1["scenario_isolation"]["events"]) == orig_scenario_sha

    events[0].expected_observations["affected_device_index"] = 99
    outage_row = next(
        row
        for row in receipt_1["scenario_isolation"]["events"]
        if row["scenario_id"] == events[0].scenario_id
    )
    assert outage_row["expected_observations"]["affected_device_index"] == 0
    assert readback.sha256_json(receipt_1["scenario_isolation"]["events"]) == orig_scenario_sha
    assert receipt_1["scenario_content_sha256"] == orig_scenario_sha
    assert receipt_1["manifest_version_sha256"] == orig_manifest_sha

    receipt_2 = readback.build_simulated_manifest_receipt(
        spec, docs, scenario_events=events, filter_future=True
    )
    assert receipt_2["scenario_content_sha256"] != orig_scenario_sha
    assert receipt_2["manifest_version_sha256"] != orig_manifest_sha
    assert (
        readback.sha256_json(receipt_2["scenario_isolation"]["events"])
        == receipt_2["scenario_content_sha256"]
    )


def test_zero_admitted_orders_distinguishes_reference_replay_from_order_replay() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    # Normal run with orders verifies both reference and order replay.
    normal_receipt = readback.build_simulated_manifest_receipt(
        spec, docs, scenario_events=events, filter_future=True, replay=True
    )
    normal_rec = normal_receipt["reconciliation"]
    assert normal_rec["reference_replay_verified"] is True
    assert normal_rec["order_replay_verified"] is True
    assert normal_rec["order_replay_status"] == "VERIFIED"
    assert normal_rec["replay_verified"] is True

    no_replay_rec = readback.reconcile_simulated_dataset(spec, docs, replay=False)
    assert no_replay_rec["reference_replay_verified"] is False
    assert no_replay_rec["order_replay_verified"] is False
    assert no_replay_rec["order_replay_status"] == "NOT_REQUESTED"
    assert no_replay_rec["replay_verified"] is False

    # All 3 orders future-dated => 0 admitted orders => reference replay verified, order replay NOT run.
    docs_all_future_orders = deepcopy(docs)
    for order in docs_all_future_orders[SourceKind.ORDERS]:
        order["updatedAt"] = spec.as_of + timedelta(days=1)

    rec = readback.reconcile_simulated_dataset(
        spec, docs_all_future_orders, filter_future=True, replay=True
    )
    assert rec["order_runs_count"] == 0
    assert rec["source_orders"] == 0
    assert rec["all_references_reconciled"] is True
    assert rec["reference_replay_verified"] is True
    assert rec["order_replay_verified"] is False
    assert rec["order_replay_status"] == "NOT_RUN_NO_ORDERS"
    assert rec["replay_verified"] is False
    assert rec["reconciled"] is True

    receipt = readback.build_simulated_manifest_receipt(
        spec, docs_all_future_orders, scenario_events=events, filter_future=True, replay=True
    )
    assert len(receipt["excluded_future_documents"]) == 3
    assert receipt["reconciliation"]["order_runs_count"] == 0
    assert receipt["reconciliation"]["reference_replay_verified"] is True
    assert receipt["reconciliation"]["order_replay_verified"] is False
    assert receipt["reconciliation"]["order_replay_status"] == "NOT_RUN_NO_ORDERS"
    assert receipt["reconciliation"]["replay_verified"] is False


def test_future_excluded_scenario_event_still_guards_order_contamination_and_id_collision() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    future_outage = replace(
        events[0],
        injected_at=spec.as_of + timedelta(days=1),
        effective_from=spec.as_of + timedelta(days=1),
        effective_until=spec.as_of + timedelta(days=2),
    )
    events_with_future = [future_outage, *events[1:]]

    # Negative case 1: nested payment field carrying a future-excluded event ID fails closed.
    docs_contaminated = deepcopy(docs)
    docs_contaminated[SourceKind.ORDERS][0]["payment"]["event_id"] = future_outage.event_id
    for entry in (
        readback.build_simulated_manifest_receipt,
        readback.build_simulated_snapshot_manifest,
        readback.reconcile_simulated_dataset,
    ):
        with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"):
            entry(spec, docs_contaminated, scenario_events=events_with_future, filter_future=True)

    # Negative case 2: orderId colliding with a future-excluded event ID fails closed,
    # even when the future event is the only scenario event supplied.
    docs_colliding = deepcopy(docs)
    docs_colliding[SourceKind.ORDERS][0]["orderId"] = future_outage.event_id
    for scenario_subset in (events_with_future, [future_outage]):
        for entry in (
            readback.build_simulated_manifest_receipt,
            readback.build_simulated_snapshot_manifest,
            readback.reconcile_simulated_dataset,
        ):
            with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_ORDER_ID_COLLISION"):
                entry(spec, docs_colliding, scenario_events=scenario_subset, filter_future=True)

    # Positive case: uncontaminated orders still exclude future events cleanly and reconcile.
    receipt = readback.build_simulated_manifest_receipt(
        spec,
        docs,
        scenario_events=events_with_future,
        filter_future=True,
        replay=True,
    )
    assert receipt["excluded_future_events"] == [
        {
            "scenario_id": future_outage.scenario_id,
            "event_id": future_outage.event_id,
            "reason": "FUTURE_INFORMATION_EXCLUDED",
            "injected_at": future_outage.injected_at.isoformat(),
            "effective_from": future_outage.effective_from.isoformat(),
            "as_of": spec.as_of.isoformat(),
        }
    ]
    assert receipt["scenario_isolation"]["event_count"] == len(events) - 1
    assert receipt["scenario_isolation"]["excluded_from_operational_transactions"] is True
    assert all(
        row["event_id"] != future_outage.event_id
        for row in receipt["scenario_isolation"]["events"]
    )
    assert receipt["reconciliation"]["snapshot_set_verified"] is True
    assert receipt["reconciliation"]["reconciled"] is True
    assert receipt["reconciliation"]["replay_verified"] is True

    reconciled = readback.reconcile_simulated_dataset(
        spec,
        docs,
        scenario_events=events_with_future,
        filter_future=True,
        replay=True,
    )
    assert reconciled["reconciled"] is True
    assert reconciled["replay_verified"] is True


def test_comparison_target_population_completeness_enforced_in_receipts_and_flagged_in_partial_comparisons() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    sitescore_places = readback.expected_store_source_ids(readback.SITESCORE_MERCHANT_ID, 360)

    # Negative cases: full manifest/receipt entrypoints reject empty, truncated, or oversized target lists.
    for bad_places in ([], sitescore_places[:-1], [*sitescore_places, "EXTRA-STORE-361"]):
        for entry in (
            readback.build_simulated_manifest_receipt,
            readback.build_simulated_snapshot_manifest,
        ):
            with pytest.raises(readback.SimulatedDataValidationError, match="COMPARISON_STORE_COUNT_MISMATCH"):
                entry(spec, docs, comparison_target_place_ids=bad_places)

    # Duplicate target ID still fails closed with DUPLICATE_STORE_ID before count checks.
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_STORE_ID"):
        readback.build_simulated_manifest_receipt(
            spec,
            docs,
            comparison_target_place_ids=[*sitescore_places, sitescore_places[0]],
        )

    # Positive case: matching explicit target spec store_count succeeds and verifies disjointness.
    sitescore_2_spec = readback.sitescore_1899_simulated_spec(store_count=2)
    receipt_2 = readback.build_simulated_manifest_receipt(
        spec,
        docs,
        comparison_target_spec=sitescore_2_spec,
        comparison_target_place_ids=sitescore_places[:2],
        replay=True,
    )
    cmp_2 = receipt_2["store_population_comparison"]
    assert cmp_2["populations_complete"] is True
    assert cmp_2["disjointness_verified"] is True
    assert cmp_2["right"]["store_count"] == 2
    assert cmp_2["right"]["expected_store_count"] == 2
    assert cmp_2["right"]["population_complete"] is True
    assert "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS" in cmp_2["non_mappable_reasons"]

    # Partial/empty direct comparisons stay allowed, mark incomplete, and never assert full disjointness.
    forecast_places = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    sitescore_360_spec = readback.sitescore_1899_simulated_spec(store_count=360)

    empty_cmp = readback.compare_store_populations(spec, forecast_places, sitescore_360_spec, [])
    assert empty_cmp["populations_complete"] is False
    assert empty_cmp["disjointness_verified"] is False
    assert empty_cmp["right"]["store_count"] == 0
    assert empty_cmp["right"]["expected_store_count"] == 360
    assert empty_cmp["right"]["population_complete"] is False
    assert "EMPTY_STORE_POPULATION" in empty_cmp["non_mappable_reasons"]
    assert "INCOMPLETE_STORE_POPULATION" in empty_cmp["non_mappable_reasons"]
    assert "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS" not in empty_cmp["non_mappable_reasons"]

    partial_cmp = readback.compare_store_populations(
        spec, forecast_places, sitescore_360_spec, sitescore_places[:-1]
    )
    assert partial_cmp["populations_complete"] is False
    assert partial_cmp["disjointness_verified"] is False
    assert partial_cmp["right"]["store_count"] == 359
    assert partial_cmp["right"]["expected_store_count"] == 360
    assert partial_cmp["right"]["population_complete"] is False
    assert "EMPTY_STORE_POPULATION" not in partial_cmp["non_mappable_reasons"]
    assert "INCOMPLETE_STORE_POPULATION" in partial_cmp["non_mappable_reasons"]
    assert "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS" not in partial_cmp["non_mappable_reasons"]

    # Partial cross-tenant conflict comparison still surfaces conflicts while flagging incompleteness.
    shared_id = "SHARED-PARTIAL-CONFLICT-001"
    partial_conflict = readback.compare_store_populations(
        spec, [shared_id], sitescore_2_spec, [shared_id]
    )
    assert partial_conflict["has_identity_conflict"] is True
    assert partial_conflict["populations_complete"] is False
    assert partial_conflict["disjointness_verified"] is False
    assert "CROSS_TENANT_IDENTITY_CONFLICT" in partial_conflict["non_mappable_reasons"]
    assert "INCOMPLETE_STORE_POPULATION" in partial_conflict["non_mappable_reasons"]
    assert "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS" not in partial_conflict["non_mappable_reasons"]


def test_scenario_id_whitespace_normalization_and_nested_dict_key_contamination_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)

    # Whitespace-padded event fields normalize cleanly at construction.
    padded_active = replace(
        events[0],
        scenario_id=f" {events[0].scenario_id} ",
        event_id=f" {events[0].event_id} ",
        tenant_id=f" {events[0].tenant_id} ",
        store_id=f" {events[0].store_id} ",
    )
    assert padded_active.scenario_id == events[0].scenario_id
    assert padded_active.event_id == events[0].event_id
    assert padded_active.tenant_id == events[0].tenant_id
    assert padded_active.store_id == events[0].store_id

    future_padded = replace(
        padded_active,
        injected_at=spec.as_of + timedelta(days=1),
        effective_from=spec.as_of + timedelta(days=1),
        effective_until=spec.as_of + timedelta(days=2),
    )

    # Finding 1a: padded event_id & padded orderId fail closed with SCENARIO_ORDER_ID_COLLISION
    # for both active and future-excluded events across all shared entrypoints.
    docs_padded_collision = deepcopy(docs)
    docs_padded_collision[SourceKind.ORDERS][0]["orderId"] = f" {events[0].event_id} "
    for scenario_set, filter_flag in (
        ([padded_active], False),
        ([future_padded], True),
    ):
        for entry in (
            readback.build_simulated_manifest_receipt,
            readback.build_simulated_snapshot_manifest,
            readback.reconcile_simulated_dataset,
        ):
            with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_ORDER_ID_COLLISION"):
                entry(spec, docs_padded_collision, scenario_events=scenario_set, filter_future=filter_flag)

    # Duplicate scenario keys (even if an unnormalized event object bypasses __init__) fail closed.
    bypassed_dup = deepcopy(events[0])
    object.__setattr__(bypassed_dup, "event_id", f" {events[0].event_id} ")
    for scenario_set, filter_flag in (
        ([events[0], bypassed_dup], False),
        (
            [
                replace(
                    events[0],
                    injected_at=spec.as_of + timedelta(days=1),
                    effective_from=spec.as_of + timedelta(days=1),
                    effective_until=spec.as_of + timedelta(days=2),
                ),
                replace(
                    bypassed_dup,
                    injected_at=spec.as_of + timedelta(days=1),
                    effective_from=spec.as_of + timedelta(days=1),
                    effective_until=spec.as_of + timedelta(days=2),
                ),
            ],
            True,
        ),
    ):
        for entry in (
            readback.build_simulated_manifest_receipt,
            readback.build_simulated_snapshot_manifest,
            readback.reconcile_simulated_dataset,
            readback.prepare_point_in_time_simulated_inputs,
        ):
            with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_SCENARIO_EVENT"):
                entry(spec, docs, scenario_events=scenario_set, filter_future=filter_flag)

    # Finding 1b: nested dict keys carrying event_id, scenario_id, forbidden keys (even padded),
    # or isolation channel markers inside payment fail closed with SCENARIO_CONTAMINATION_IN_ORDERS.
    contaminated_payloads = (
        {events[0].event_id: True},
        {f" {events[0].event_id} ": True},
        {events[0].scenario_id: True},
        {" scenario_id ": "x"},
        {"scenario_injection": True},
    )
    for payload in contaminated_payloads:
        docs_nested_key = deepcopy(docs)
        docs_nested_key[SourceKind.ORDERS][0]["payment"]["events"] = payload
        for scenario_set, filter_flag in (
            ([events[0]], False),
            ([future_padded], True),
        ):
            for entry in (
                readback.build_simulated_manifest_receipt,
                readback.build_simulated_snapshot_manifest,
                readback.reconcile_simulated_dataset,
            ):
                with pytest.raises(
                    readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"
                ):
                    entry(spec, docs_nested_key, scenario_events=scenario_set, filter_future=filter_flag)

    # Positive case: normalized padded event produces identical hashes to canonical event.
    receipt_plain = readback.build_simulated_manifest_receipt(
        spec, docs, scenario_events=[events[0]], filter_future=True, replay=True
    )
    receipt_padded = readback.build_simulated_manifest_receipt(
        spec, docs, scenario_events=[padded_active], filter_future=True, replay=True
    )
    assert receipt_plain["scenario_content_sha256"] == receipt_padded["scenario_content_sha256"]
    assert receipt_plain["manifest_version_sha256"] == receipt_padded["manifest_version_sha256"]


def test_unsupported_transaction_and_unpinned_source_kinds_fail_closed() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    events = readback.default_simulated_scenario_events(spec, place_ids)
    first_order = docs[SourceKind.ORDERS][0]

    # Finding 2: non-empty TRANSACTION (even with excluded event_id as transactionId or future-dated)
    # must fail closed at every shared entrypoint.
    docs_with_tx = deepcopy(docs)
    docs_with_tx[SourceKind.TRANSACTION] = [
        dict(
            first_order,
            _id="TX-1",
            id="TX-1",
            transactionId=events[0].event_id,
            amountPaid=120,
            payGateway="linepay",
            status="succeeded",
        )
    ]
    docs_with_future_tx = deepcopy(docs_with_tx)
    docs_with_future_tx[SourceKind.TRANSACTION][0]["updatedAt"] = spec.as_of + timedelta(days=1)

    for bad_docs in (docs_with_tx, docs_with_future_tx):
        for filter_flag in (False, True):
            with pytest.raises(readback.SimulatedDataValidationError, match="UNSUPPORTED_SOURCE_KIND"):
                readback.build_simulated_manifest_receipt(
                    spec, bad_docs, scenario_events=events, filter_future=filter_flag
                )
            with pytest.raises(readback.SimulatedDataValidationError, match="UNSUPPORTED_SOURCE_KIND"):
                readback.build_simulated_snapshot_manifest(
                    spec, bad_docs, scenario_events=events, filter_future=filter_flag
                )
            with pytest.raises(readback.SimulatedDataValidationError, match="UNSUPPORTED_SOURCE_KIND"):
                readback.reconcile_simulated_dataset(
                    spec, bad_docs, scenario_events=events, filter_future=filter_flag
                )
            with pytest.raises(readback.SimulatedDataValidationError, match="UNSUPPORTED_SOURCE_KIND"):
                readback.prepare_point_in_time_simulated_inputs(
                    spec, bad_docs, events, filter_future=filter_flag
                )
        for direct_fn in (
            lambda d=bad_docs: readback.validate_source_identities(spec, d),
            lambda d=bad_docs: readback.validate_and_separate_scenario_events(spec, d, events),
            lambda d=bad_docs: readback.filter_point_in_time_documents(d, spec.as_of),
            lambda d=bad_docs: readback.validate_no_future_leakage(d, spec.as_of),
        ):
            with pytest.raises(readback.SimulatedDataValidationError, match="UNSUPPORTED_SOURCE_KIND"):
                direct_fn()

    # Other source kinds never emitted by pinned 181f614275c2 generator also fail closed when non-empty.
    for extra_kind in (SourceKind.TRADE, SourceKind.PRODUCT, SourceKind.AI_CONSUMER_KMEANS_V1):
        docs_extra = deepcopy(docs)
        docs_extra[extra_kind] = [dict(first_order, _id=f"{extra_kind.value}-1", id=f"{extra_kind.value}-1")]
        with pytest.raises(readback.SimulatedDataValidationError, match="UNSUPPORTED_SOURCE_KIND"):
            readback.build_simulated_manifest_receipt(spec, docs_extra)

    # Positive case: empty collections for unpinned kinds remain harmless and absent from per_kind outputs.
    docs_empty_extras = {
        **docs,
        SourceKind.TRANSACTION: [],
        SourceKind.TRADE: [],
    }
    receipt = readback.build_simulated_manifest_receipt(
        spec, docs_empty_extras, scenario_events=events, filter_future=True, replay=True
    )
    assert "transaction" not in receipt["per_kind_counts"]
    assert "trade" not in receipt["per_kind_counts"]
    assert "transaction" not in receipt["per_kind_sha256"]
    assert receipt["reconciliation"]["reconciled"] is True


def test_comparison_only_sitescore_and_extended_specs_cannot_materialize_or_claim_pinned_manifest() -> None:
    readback = _load_readback()
    forecast_spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=forecast_spec.as_of, seed=forecast_spec.seed)
    sitescore_spec = readback.sitescore_1899_simulated_spec(store_count=2)

    assert forecast_spec.is_comparison_only is False
    assert sitescore_spec.is_comparison_only is True
    assert set(sitescore_spec.unsupported_pinned_generator_fields()) == {
        "opening_start",
        "opening_end",
        "opening_baseline_count",
        "order_days_after_opening",
        "order_step_days",
        "site_driven_demand",
        "requires_extended_generator_ref",
    }

    # Finding 3: sitescore_1899_simulated_spec cannot generate pinned kwargs or claim manifest/reconciliation.
    sitescore_docs = _build_fixture_documents(
        merchant_id=sitescore_spec.merchant_source_id,
        store_count=2,
        as_of=sitescore_spec.as_of,
        seed=sitescore_spec.seed,
    )
    for bad_spec in (sitescore_spec, replace(sitescore_spec, requires_extended_generator_ref=None)):
        with pytest.raises(readback.SimulatedDataValidationError, match="COMPARISON_ONLY_SPEC"):
            bad_spec.to_synthetic_config_kwargs()
        for entry in (
            lambda s=bad_spec: readback.build_simulated_manifest_receipt(s, sitescore_docs, filter_future=True),
            lambda s=bad_spec: readback.build_simulated_snapshot_manifest(s, sitescore_docs, filter_future=True),
            lambda s=bad_spec: readback.reconcile_simulated_dataset(s, sitescore_docs, filter_future=True),
            lambda s=bad_spec: readback.prepare_point_in_time_simulated_inputs(s, sitescore_docs),
            lambda s=bad_spec: readback.validate_source_identities(s, sitescore_docs),
            lambda s=bad_spec: readback.validate_and_separate_scenario_events(s, sitescore_docs, ()),
        ):
            with pytest.raises(readback.SimulatedDataValidationError, match="COMPARISON_ONLY_SPEC"):
                entry()

    # Setting any individual #1899 extended knob also marks the spec comparison-only.
    extended_overrides = (
        {"opening_start": sitescore_spec.opening_start},
        {"opening_end": sitescore_spec.opening_end},
        {"opening_baseline_count": 280},
        {"order_days_after_opening": 90},
        {"order_step_days": 14},
        {"site_driven_demand": True},
        {"requires_extended_generator_ref": "#1899@6d0e0d9f1"},
    )
    for override in extended_overrides:
        ext_spec = replace(forecast_spec, **override)
        assert ext_spec.is_comparison_only is True
        with pytest.raises(readback.SimulatedDataValidationError, match="COMPARISON_ONLY_SPEC"):
            ext_spec.to_synthetic_config_kwargs()
        with pytest.raises(readback.SimulatedDataValidationError, match="COMPARISON_ONLY_SPEC"):
            readback.build_simulated_manifest_receipt(ext_spec, docs, replay=False)

    # Positive case: comparison-only specs remain valid as population comparison targets.
    forecast_places = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    sitescore_places = readback.expected_store_source_ids(sitescore_spec.merchant_source_id, 2)
    cmp_only = readback.compare_store_populations(
        forecast_spec, forecast_places, sitescore_spec, sitescore_places
    )
    assert cmp_only["left"]["comparison_only"] is False
    assert cmp_only["right"]["comparison_only"] is True
    receipt = readback.build_simulated_manifest_receipt(
        forecast_spec,
        docs,
        comparison_target_spec=sitescore_spec,
        comparison_target_place_ids=sitescore_places,
        replay=True,
    )
    assert receipt["config"]["comparison_only"] is False
    assert receipt["store_population_comparison"]["left"]["comparison_only"] is False
    assert receipt["store_population_comparison"]["right"]["comparison_only"] is True


def test_native_json_safe_identity_and_scenario_isolation_match_backfill_envelopes() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)

    # Finding 1(i): raw bytes place ID b"AB" serializes via native json_safe to "4142"
    # and must match comparison/inventory/backfill envelopes identically.
    bytes_docs = deepcopy(docs)
    original_store0_id = bytes_docs[SourceKind.PLACE][0]["_id"]
    bytes_docs[SourceKind.PLACE][0]["_id"] = b"AB"
    bytes_docs[SourceKind.PLACE][0]["id"] = b"AB"
    for device in bytes_docs[SourceKind.DEVICE]:
        if device["place"]["_id"] == original_store0_id:
            device["place"]["_id"] = b"AB"
    for order in bytes_docs[SourceKind.ORDERS]:
        if order["place"]["_id"] == original_store0_id:
            order["place"]["_id"] = b"AB"

    target_places = readback.expected_store_source_ids(readback.SITESCORE_MERCHANT_ID, 360)
    target_places[0] = "4142"

    conflict_receipt = readback.build_simulated_manifest_receipt(
        spec,
        bytes_docs,
        comparison_target_place_ids=target_places,
        filter_future=True,
        replay=True,
    )
    expected_uuid_4142 = str(store_id_for_place("4142"))
    assert expected_uuid_4142 == "6d2b0f8a-648d-5acb-b11b-f32cc1d0dc05"
    inv_by_src = {row["source_store_id"]: row for row in conflict_receipt["store_inventory"]}
    assert "4142" in inv_by_src
    assert inv_by_src["4142"]["store_id"] == expected_uuid_4142

    cmp_conflict = conflict_receipt["store_population_comparison"]
    assert cmp_conflict["has_identity_conflict"] is True
    assert cmp_conflict["disjointness_verified"] is False
    assert "CROSS_TENANT_IDENTITY_CONFLICT" in cmp_conflict["non_mappable_reasons"]
    assert "DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS" not in cmp_conflict["non_mappable_reasons"]
    conflict_types = {row["conflict_type"] for row in cmp_conflict["identity_conflicts"]}
    assert conflict_types == {"CROSS_TENANT_SAME_SOURCE_ID", "STORE_ID_TENANT_CONFLICT"}
    assert conflict_receipt["reconciliation"]["snapshot_set_verified"] is True
    assert conflict_receipt["reconciliation"]["reconciled"] is True
    assert conflict_receipt["reconciliation"]["replay_verified"] is True

    # Duplicate normalized IDs (b"AB" vs "4142") and mismatched _id/id (b"AB" vs "b'AB'") fail closed.
    dup_bytes_docs = deepcopy(bytes_docs)
    dup_bytes_docs[SourceKind.PLACE][1]["_id"] = "4142"
    dup_bytes_docs[SourceKind.PLACE][1]["id"] = "4142"
    with pytest.raises(readback.SimulatedDataValidationError, match="DUPLICATE_SOURCE_ID"):
        readback.build_simulated_manifest_receipt(spec, dup_bytes_docs, filter_future=True)

    mismatched_id_docs = deepcopy(bytes_docs)
    mismatched_id_docs[SourceKind.PLACE][0]["id"] = "b'AB'"
    with pytest.raises(readback.SimulatedDataValidationError, match="IDENTITY_FIELD_CONFLICT"):
        readback.build_simulated_manifest_receipt(spec, mismatched_id_docs, filter_future=True)

    # Positive case: b"AB" against disjoint SiteScore 360 targets succeeds cleanly.
    disjoint_targets = readback.expected_store_source_ids(readback.SITESCORE_MERCHANT_ID, 360)
    disjoint_receipt = readback.build_simulated_manifest_receipt(
        spec,
        bytes_docs,
        comparison_target_place_ids=disjoint_targets,
        filter_future=True,
        replay=True,
    )
    assert disjoint_receipt["store_population_comparison"]["disjointness_verified"] is True
    assert disjoint_receipt["store_population_comparison"]["has_identity_conflict"] is False

    # Finding 1(ii): bytes orderId or nested payment marker colliding with future-excluded
    # event_id="4142" must fail closed across all entrypoints.
    place_ids = [doc["_id"] for doc in docs[SourceKind.PLACE]]
    base_events = readback.default_simulated_scenario_events(spec, place_ids)
    future_4142 = replace(
        base_events[0],
        event_id="4142",
        injected_at=spec.as_of + timedelta(days=1),
        effective_from=spec.as_of + timedelta(days=1),
        effective_until=spec.as_of + timedelta(days=2),
    )

    docs_bytes_order_id = deepcopy(docs)
    docs_bytes_order_id[SourceKind.ORDERS][0]["orderId"] = b"AB"
    for entry in (
        readback.build_simulated_manifest_receipt,
        readback.build_simulated_snapshot_manifest,
        readback.reconcile_simulated_dataset,
    ):
        with pytest.raises(readback.SimulatedDataValidationError, match="SCENARIO_ORDER_ID_COLLISION"):
            entry(spec, docs_bytes_order_id, scenario_events=[future_4142], filter_future=True)

    docs_bytes_payment = deepcopy(docs)
    docs_bytes_payment[SourceKind.ORDERS][0]["payment"]["event_id"] = b"AB"
    docs_bytes_payment_key = deepcopy(docs)
    docs_bytes_payment_key[SourceKind.ORDERS][0]["payment"]["events"] = {b"AB": True}
    docs_bytes_unprojected = deepcopy(docs)
    docs_bytes_unprojected[SourceKind.ORDERS][0]["unprojected_meta"] = b"AB"
    for contaminated_docs in (docs_bytes_payment, docs_bytes_payment_key, docs_bytes_unprojected):
        for entry in (
            readback.build_simulated_manifest_receipt,
            readback.build_simulated_snapshot_manifest,
            readback.reconcile_simulated_dataset,
        ):
            with pytest.raises(
                readback.SimulatedDataValidationError, match="SCENARIO_CONTAMINATION_IN_ORDERS"
            ):
                entry(spec, contaminated_docs, scenario_events=[future_4142], filter_future=True)


def test_ai_revenue_stats_future_forecast_requires_pre_cutoff_issuance_metadata() -> None:
    readback = _load_readback()
    spec = readback.forecast_simulated_spec(store_count=2)
    docs = _build_fixture_documents(store_count=2, as_of=spec.as_of, seed=spec.seed)
    first = docs[SourceKind.ORDERS][0]
    baseline_receipt = readback.build_simulated_manifest_receipt(spec, docs, filter_future=True)

    # Negative cases: future target date without updatedAt (native source.py falls back to date
    # before createdAt) must be excluded under filter_future=True and rejected when filter_future=False.
    future_forecast_cases = (
        dict(
            _id="FC-1",
            merchant=first["merchant"],
            place=first["place"],
            date=spec.as_of + timedelta(days=1),
            predict=100,
        ),
        dict(
            _id="FC-1",
            merchant=first["merchant"],
            place=first["place"],
            date=spec.as_of + timedelta(days=1),
            createdAt=spec.as_of - timedelta(hours=1),
            predict=100,
        ),
        dict(
            _id="FC-1",
            merchant=first["merchant"],
            place=first["place"],
            date=(spec.as_of + timedelta(days=1)).date(),
            predict=100,
        ),
    )
    for forecast_doc in future_forecast_cases:
        docs_future_fc = deepcopy(docs)
        docs_future_fc[SourceKind.AI_REVENUE_STATS] = [forecast_doc]

        for filter_entry in (
            readback.build_simulated_manifest_receipt,
            readback.build_simulated_snapshot_manifest,
        ):
            filtered = filter_entry(spec, docs_future_fc, filter_future=True)
            assert "ai_revenue_stats" not in filtered["per_kind_counts"]
            assert filtered["operational_content_sha256"] == baseline_receipt["operational_content_sha256"]
            assert len(filtered["excluded_future_documents"]) == 1
            excl = filtered["excluded_future_documents"][0]
            assert excl["source_kind"] == "ai_revenue_stats"
            assert excl["source_id"] == "FC-1"
            assert excl["reason"] == "FUTURE_INFORMATION_EXCLUDED"
            assert "date" in excl["fields"]

        rec_filtered = readback.reconcile_simulated_dataset(spec, docs_future_fc, filter_future=True)
        assert rec_filtered["excluded_future_documents_count"] == 1
        assert rec_filtered["reconciled"] is True

        for strict_entry in (
            lambda d=docs_future_fc: readback.build_simulated_manifest_receipt(spec, d, filter_future=False),
            lambda d=docs_future_fc: readback.build_simulated_snapshot_manifest(spec, d, filter_future=False),
            lambda d=docs_future_fc: readback.reconcile_simulated_dataset(spec, d, filter_future=False),
            lambda d=docs_future_fc: readback.validate_no_future_leakage(d, spec.as_of),
        ):
            with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_INFORMATION_LEAKAGE"):
                strict_entry()

    # Future createdAt or updatedAt on AI_REVENUE_STATS also fails closed / excludes.
    for future_ts_override in (
        {"createdAt": spec.as_of + timedelta(hours=1), "updatedAt": spec.as_of - timedelta(hours=1)},
        {"createdAt": spec.as_of - timedelta(hours=1), "updatedAt": spec.as_of + timedelta(hours=1)},
    ):
        docs_future_issued = deepcopy(docs)
        docs_future_issued[SourceKind.AI_REVENUE_STATS] = [
            dict(
                _id="FC-1",
                merchant=first["merchant"],
                place=first["place"],
                date=spec.as_of + timedelta(days=1),
                predict=100,
                **future_ts_override,
            )
        ]
        filtered_bad_issue = readback.build_simulated_manifest_receipt(
            spec, docs_future_issued, filter_future=True
        )
        assert "ai_revenue_stats" not in filtered_bad_issue["per_kind_counts"]
        assert len(filtered_bad_issue["excluded_future_documents"]) == 1
        with pytest.raises(readback.SimulatedDataValidationError, match="FUTURE_INFORMATION_LEAKAGE"):
            readback.build_simulated_manifest_receipt(spec, docs_future_issued, filter_future=False)

    # Positive case: forward target date with pre-cutoff createdAt and updatedAt is admitted.
    docs_valid_fc = deepcopy(docs)
    docs_valid_fc[SourceKind.AI_REVENUE_STATS] = [
        dict(
            _id="FC-1",
            merchant=first["merchant"],
            place=first["place"],
            date=spec.as_of + timedelta(days=1),
            createdAt=spec.as_of - timedelta(hours=1),
            updatedAt=spec.as_of - timedelta(hours=1),
            predict=100,
        )
    ]
    for filter_flag in (False, True):
        valid_receipt = readback.build_simulated_manifest_receipt(
            spec, docs_valid_fc, filter_future=filter_flag, replay=True
        )
        assert valid_receipt["per_kind_counts"]["ai_revenue_stats"] == 1
        assert valid_receipt["excluded_future_documents"] == []
        assert valid_receipt["operational_content_sha256"] != baseline_receipt["operational_content_sha256"]
        assert valid_receipt["reconciliation"]["reconciled"] is True
        assert valid_receipt["reconciliation"]["replay_verified"] is True
        assert valid_receipt["reconciliation"]["snapshot_set_verified"] is True
