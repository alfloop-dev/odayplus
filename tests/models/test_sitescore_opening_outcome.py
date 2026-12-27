"""Unit & integration tests for SiteScore opening outcome M6/M12 coverage calibration benchmark & Gate 2 receipt."""

from __future__ import annotations

import copy
import dataclasses
import json
import math
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any

import pytest

from models.shared_ml.model_card import ModelCard
from models.sitescore.opening_outcome import (
    GATE2_RECEIPT_KIND,
    GATE2_RECEIPT_SCHEMA_VERSION,
    SiteScoreOpeningOutcomeBenchmarkResult,
    _ExactMaeEvidence,
    _ExactMaeMetrics,
    build_sitescore_gate2_receipt,
    build_sitescore_opening_outcome_model_card,
    compute_gate2_receipt_sha256,
    compute_handback_sha256,
    compute_model_card_sha256,
    evaluate_sitescore_opening_outcome_benchmark,
    verify_sitescore_gate2_receipt,
)
from models.sitescore.prediction_source import (
    build_sitescore_prediction_source_receipt,
    verify_sitescore_prediction_source,
)
from product_ops.modeling.sitescore_outcome_benchmark import (
    run_benchmark_from_inventory,
    write_evidence_markdown,
)


def _generate_candidate_records(
    count: int,
    *,
    eligible: bool = True,
    m6_days: int = 180,
    m12_days: int = 365,
    revenue: float = 500_000.0,
    pred_revenue: float | None = 475_000.0,
    target_format: str = "CONVENIENCE_STANDARD",
    include_m6_m12_realized: bool = False,
    include_bounds: bool = True,
    dataset_snapshot_id: str | None = None,
    model_version: str | None = None,
    artifact_lineage_id: str | None = None,
) -> list[dict]:
    records = []
    for i in range(count):
        cur_rev = (revenue + (i * 1000.0)) if revenue == 500_000.0 else revenue
        cur_pred = (cur_rev * 0.95) if pred_revenue == 475_000.0 else pred_revenue
        r = {
            "entity_id": f"tenant-001:store-{i:04d}",
            "store_id": f"store-{i:04d}",
            "target_format_code": target_format,
            "opened_on": "2025-01-01",
            "is_training_eligible": eligible,
            "realized_90d_net_revenue": cur_rev,
            "predicted_revenue": cur_pred,
            "m6_days": m6_days,
            "m12_days": m12_days,
        }
        if include_m6_m12_realized:
            r["realized_m6_net_revenue"] = (cur_rev * 2.15) + ((i % 7) * 500.0)
            r["realized_m12_net_revenue"] = (cur_rev * 4.30) + ((i % 11) * 1000.0)
            if cur_pred is not None:
                r["predicted_m6_revenue"] = (cur_pred * 2.15) + ((i % 7) * 500.0)
                r["predicted_m12_revenue"] = (cur_pred * 4.30) + ((i % 11) * 1000.0)
        if include_bounds and cur_pred is not None:
            r["p10"] = cur_pred * 0.85
            r["p90"] = cur_pred * 1.15
        if dataset_snapshot_id:
            r["dataset_snapshot_id"] = dataset_snapshot_id
        if model_version:
            r["model_version"] = model_version
        if artifact_lineage_id:
            r["artifact_lineage_id"] = artifact_lineage_id
        records.append(r)
    return records


def test_sitescore_opening_outcome_unauthenticated_provided_records_fails_closed():
    # Negative regression 1: Arbitrary provided_records fail closed as UNAUTHENTICATED_PROVENANCE
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="provided_records")

    assert result.observed_count == 220
    assert result.mature_label_count == 220
    assert not result.is_lineage_governed
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "UNAUTHENTICATED_PROVENANCE"

    handback = result.handback_payload
    assert handback["handback_required"] is True
    assert handback["reason_code"] == "UNAUTHENTICATED_PROVENANCE"
    assert "Provided records are unauthenticated" in handback["reasons"][0]


def test_sitescore_opening_outcome_90d_only_old_stores_fails_coverage():
    # Negative regression 2: Old stores (opened >365d ago) containing ONLY realized_90d_net_revenue but no M6/M12 outcomes fail coverage
    records = _generate_candidate_records(
        220,
        m6_days=500,
        m12_days=500,
        include_m6_m12_realized=False,  # No explicit realized M6/M12 outcomes
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    receipt = build_sitescore_prediction_source_receipt(
        records,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, prediction_receipt=receipt, provenance="authenticated_governed_records")

    assert result.mature_label_count == 220
    assert result.m6_coverage_ratio == 0.0
    assert result.m12_coverage_ratio == 0.0
    assert not result.is_coverage_passed
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "M6_M12_COVERAGE_INSUFFICIENT"



def test_sitescore_opening_outcome_missing_interval_bounds_fails_closed():
    # Negative regression 3: 220 mature records with M6/M12 outcomes & predictions but NO p10/p90 fail closed
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=False,  # Missing p10/p90
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.mature_label_count == 220
    assert result.interval_bounds_coverage_ratio == 0.0
    assert not result.is_interval_bounds_passed
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "MISSING_GOVERNED_LINEAGE"


def test_sitescore_opening_outcome_missing_governed_lineage_fails_closed():
    # Negative regression 4: Records missing dataset snapshot or model/artifact lineage fail closed as MISSING_GOVERNED_LINEAGE
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id=None,  # Missing snapshot
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert not result.is_lineage_governed
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "MISSING_GOVERNED_LINEAGE"


def test_sitescore_opening_outcome_arbitrary_authenticated_governed_records_fails_closed_without_authoritative_resolver():
    # Regression: Arbitrary caller-created records with authenticated_governed_records provenance and caller strings fail closed as GOVERNED_DISABLED
    # until ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001 provides an authoritative prediction-source resolver.
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="arbitrary-caller-snapshot",
        model_version="arbitrary-caller-model",
        artifact_lineage_id="arbitrary-caller-artifact",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.mature_label_count == 220
    assert not result.is_lineage_governed
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "MISSING_GOVERNED_LINEAGE"
    assert result.handback_payload["handback_required"] is True
    assert result.handback_payload["governed_disabled"] is True
    assert "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001" in result.handback_payload["reasons"][0]


def test_sitescore_opening_outcome_insufficient_labels_fails_closed():
    records = _generate_candidate_records(
        50,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    receipt = build_sitescore_prediction_source_receipt(
        records,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, prediction_receipt=receipt, provenance="authenticated_governed_records")

    assert result.observed_count == 50
    assert result.mature_label_count == 50
    assert not result.is_labels_sufficient
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "MATURE_LABELS_BELOW_THRESHOLD"

    handback = result.handback_payload
    assert handback["handback_required"] is True
    assert handback["governed_disabled"] is True
    assert handback["missing_labels_delta"] == 150
    assert handback["activation_threshold"] == 200


def test_sitescore_opening_outcome_no_predictions_fails_closed():
    records = _generate_candidate_records(
        220,
        pred_revenue=None,
        include_m6_m12_realized=True,
        include_bounds=False,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    # Remove predicted_revenue explicitly
    for r in records:
        r["predicted_revenue"] = None

    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")
    assert result.mature_label_count == 220
    assert result.prediction_coverage_ratio == 0.0
    assert not result.is_prediction_coverage_passed
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "MISSING_GOVERNED_LINEAGE"


def test_sitescore_gate2_receipt_structure_and_integrity():
    records = _generate_candidate_records(100)
    result = evaluate_sitescore_opening_outcome_benchmark(records)
    receipt = build_sitescore_gate2_receipt(result, inventory_version="candidate-site-view-v2")

    assert receipt["schema_version"] == GATE2_RECEIPT_SCHEMA_VERSION
    assert receipt["kind"] == GATE2_RECEIPT_KIND
    assert receipt["gate"] == "GATE_2"
    assert receipt["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert receipt["is_governed_disabled"] is True
    assert receipt["source_contract"] == "model_ready.candidate_site_view@candidate-site-view-v2"

    declared_hash = receipt["integrity"]["content_sha256"]
    calculated_hash = compute_gate2_receipt_sha256(receipt)
    assert declared_hash == calculated_hash


def test_sitescore_model_card_generation():
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_opening_outcome_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")
    model_card = build_sitescore_opening_outcome_model_card(result)

    assert isinstance(model_card, ModelCard)
    assert model_card.model_name == "sitescore_propensity"
    assert model_card.release_status == ("DEV" if result.is_gate2_passed else "GOVERNED_DISABLED")
    assert not model_card.is_complete
    assert not model_card.is_approved
    assert model_card.privacy_review == "UNVERIFIED"
    assert model_card.security_review == "UNVERIFIED"
    assert len(model_card.approvals) == 0

    dict_card = model_card.to_dict()
    assert dict_card["metrics_summary"]["mature_label_count"] == 220.0
    assert dict_card["metrics_summary"]["m6_coverage_ratio"] == 1.0


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ({"opened_on": "2026-09-15"}, 0),  # 89 days, even with a zero label
        ({"opened_on": "2026-09-14"}, 0),  # age-only without complete 90d window
        ({"store_age_days": 89}, 0),
        ({"store_age_days": 90}, 0),  # store_age_days alone never proves 90d window
        ({"opened_on": "2026-09-14", "store_age_days": 90}, 0),  # both age fields, still no window
        ({"opened_on": "2026-09-14", "90d_days": 90}, 1),
        ({"opened_on": "2026-09-14", "label_covered_days": 90}, 1),
        ({"opened_on": "2026-09-14", "label_covered_days": 89}, 0),
        ({"opened_on": "2026-09-14", "label_covered_days": 400}, 0),  # contradictory > observable age
        ({"opened_on": "2026-09-14", "90d_days": 400}, 0),  # contradictory > observable age
        ({"opened_on": "2026-09-14", "90d_days": 401}, 0),  # contradictory > observable age
        ({"opened_on": "2026-09-14", "store_age_days": 400, "90d_days": 400}, 0),  # contradicts opened_on
        ({"opened_on": "2026-09-15", "90d_days": 90}, 0),
        ({"m6_days": 180, "m12_days": 365}, 0),  # windows without any store age
        ({"opened_on": "2025-01-01", "m6_days": 180, "m6_covered": False}, 0),  # incomplete M6 cannot prove 90d
        ({"m6_days": 180, "m6_covered": False}, 0),  # Round-2 Blocker 1b reproducer
        ({"m12_days": 365, "m12_covered": False}, 0),  # incomplete M12 cannot prove 90d
        ({"m6_days": 180, "m6_covered": False, "m12_days": 365}, 0),
        ({"m6_days": 89, "store_age_days": 400}, 0),
        ({"m12_days": 89, "opened_on": "2025-01-01"}, 0),
        ({"90d_days": 89, "store_age_days": 400}, 0),
        ({"90d_days": 90, "store_age_days": 400}, 1),
        ({"90d_days": 90}, 0),  # a window is not a store age
        ({"opened_on": "2026-09-14", "store_age_days": 400, "90d_days": 90}, 0),  # age contradicts opened_on
        ({"opened_on": "2025-01-01", "store_age_days": 90, "90d_days": 90}, 0),  # smaller age cannot be reconciled
        ({"opened_on": "2026-09-14", "store_age_days": 90, "90d_days": 90}, 1),
        ({"90d_days": 400, "opened_on": "2026-09-15", "store_age_days": 400}, 0),
        ({"90d_days": 400, "opened_on": "2026-12-14", "store_age_days": 400}, 0),
        ({"opened_on": "2026-09-14", "data_quality_score": 1.0, "label_horizon_days": 90, "exclusion_reason": None}, 1),
        ({"opened_on": "2026-09-14", "data_quality_score": 0.0, "label_horizon_days": 90, "exclusion_reason": None}, 0),
        ({"opened_on": "2026-09-14", "data_quality_score": 1.0, "label_horizon_days": 90, "exclusion_reason": "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE"}, 0),
        ({"opened_on": "2026-09-14", "data_quality_score": 1.0, "label_horizon_days": 400, "exclusion_reason": None}, 0),
        ({"opened_on": "invalid", "store_age_days": 400, "90d_days": 90}, 0),
        ({"opened_on": "   ", "store_age_days": 400, "90d_days": 90}, 0),
        ({"opened_on": False, "store_age_days": 400, "90d_days": 90}, 0),
        ({"opened_on": "", "store_age_days": 90}, 0),  # missing opened_on + store_age_days alone
        ({"opened_on": "", "store_age_days": 90, "90d_days": 90}, 1),
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_maturity_time": "2026-12-13T00:00:00Z"}, 1),
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_maturity_time": "2026-12-13T00:00:01Z"}, 0),
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_maturity_time": "2026-12-18T00:00:00Z"}, 0),  # Day 95 at Day 90
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_maturity_time": "2026-12-12T23:59:59Z"}, 0),  # early contradiction
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_maturity_time": "2026-12-13T00:00:00"}, 0),  # naive timestamp
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_maturity_time": None}, 0),
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_maturity_time": "invalid"}, 0),
        # Store age alone fixes the opening day as well, so the label cannot mature before its day 90.
        ({"store_age_days": 90, "90d_days": 90, "label_maturity_time": "2026-12-12T23:59:59Z"}, 0),
        ({"store_age_days": 90, "90d_days": 90, "label_maturity_time": "2026-12-13T00:00:00Z"}, 1),
        ({"store_age_days": 100, "90d_days": 90, "label_maturity_time": "2026-12-02T23:59:59Z"}, 0),
        ({"store_age_days": 100, "90d_days": 90, "label_maturity_time": "2026-12-03T00:00:00Z"}, 1),
        ({"opened_on": "2026-09-04", "90d_days": 90, "label_maturity_time": "2026-12-02T23:59:59Z"}, 0),
        ({"90d_days": float("inf"), "store_age_days": 400}, 0),
        ({"90d_days": True, "store_age_days": 400}, 0),
        ({"90d_days": "90", "store_age_days": 400}, 0),
        ({"store_age_days": float("nan")}, 0),
        ({}, 0),
        # Each window alone contradicts a 90-day-old store.
        ({"opened_on": "2026-09-14", "m6_days": 180}, 0),
        ({"opened_on": "2026-09-14", "m12_days": 365}, 0),
        ({"opened_on": "2026-09-14", "data_quality_score": 1.0, "label_horizon_days": 91}, 0),
        # A valid window never hides another contradictory or invalid one.
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_covered_days": 91}, 0),
        ({"opened_on": "2026-09-14", "90d_days": 90, "data_quality_score": 1.0, "label_horizon_days": 400}, 0),
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_horizon_days": 400}, 0),
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_horizon_days": 89}, 0),
        ({"opened_on": "2026-09-14", "label_covered_days": 90, "m6_days": 180}, 0),
        ({"opened_on": "2026-09-14", "label_covered_days": 90, "m12_days": 365}, 0),
        ({"opened_on": "2026-09-14", "label_covered_days": 90, "m6_days": 89}, 0),
        ({"opened_on": "2026-09-14", "label_covered_days": 90, "m12_days": float("nan")}, 0),
        ({"opened_on": "2026-09-14", "data_quality_score": 1.0, "label_horizon_days": 90, "m6_days": 180}, 0),
        ({"opened_on": "2026-09-14", "data_quality_score": 1.0, "label_horizon_days": 90, "m12_days": 365}, 0),
        # Consistent windows stay mature.
        ({"opened_on": "2026-09-14", "90d_days": 90, "label_covered_days": 90, "m6_days": 90, "m12_days": 90}, 1),
        ({"opened_on": "2026-06-16", "m6_days": 180}, 1),
        ({"opened_on": "2025-12-13", "m12_days": 365}, 1),
        ({"opened_on": "2025-12-13", "label_covered_days": 90, "label_horizon_days": 90, "m6_days": 180, "m12_days": 365}, 1),
        ({"store_age_days": 400, "90d_days": 90, "m6_days": 100, "m6_covered": False}, 1),
        # A long window proves the first 90 days only when it observed every day the store lived in it;
        # otherwise the missing days may fall inside them.
        ({"store_age_days": 400, "m6_days": 179}, 0),
        ({"store_age_days": 400, "m12_days": 364}, 0),
        ({"store_age_days": 200, "m6_days": 120}, 0),
        ({"store_age_days": 200, "m6_days": 179, "m12_days": 199}, 0),
        ({"store_age_days": 400, "m6_days": 179, "m12_days": 365}, 1),
        ({"store_age_days": 120, "m6_days": 120}, 1),
        ({"store_age_days": 200, "m12_days": 200}, 1),
        # A nominal horizon alone proves nothing without the view's completeness score.
        ({"opened_on": "2025-12-13", "label_horizon_days": 90}, 0),
    ],
)
def test_90d_maturity_uses_age_and_complete_window_before_all_aggregates(monkeypatch, evidence, expected):
    observed = "2026-12-13T00:00:00Z"
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    records = [dict(
        is_training_eligible=True, realized_90d_net_revenue=0, predicted_revenue=0,
        p10=0, p90=0,
        realized_180d_net_revenue=0, realized_365d_net_revenue=0, **evidence,
    )]
    result = run_benchmark_from_inventory(records=records, observed_at=observed)
    assert (result.observed_count, result.eligible_count) == (1, 1)
    assert result.mature_label_count == expected
    assert result.matched_prediction_count == expected
    assert result.interval_bounds_count == expected
    assert result.in_p80_count == expected
    assert sum(segment["record_count"] for segment in result.segment_metrics) == expected
    if not expected:
        assert (result.m6_coverage_ratio, result.m12_coverage_ratio) == (0.0, 0.0)
        bound = result.m6_mature_count or result.m12_mature_count
        assert (result.mature_population_digest == "UNAVAILABLE") is not bool(bound)
        assert result.calibration_summary["measured_90d_mae"] is None
    card = build_sitescore_opening_outcome_model_card(result)
    receipt = json.loads(json.dumps(build_sitescore_gate2_receipt(result, model_card=card), allow_nan=False))
    assert receipt["handback"]["outcome_backfill_contract"]["mature_count"] == expected
    definition = receipt["handback"]["outcome_backfill_contract"]["maturity_definition"]
    assert "observable_age_days >= 90" in definition
    assert "contradictory windows exceeding observable period" in definition
    verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=records)
    assert verification.is_valid, verification.errors


@pytest.mark.parametrize("observed", ["invalid", "", 0, False, [], {}])
def test_90d_invalid_explicit_as_of_never_defaults_to_now(observed):
    result = run_benchmark_from_inventory(records=[dict(
        is_training_eligible=True, opened_on="2025-01-01", store_age_days=400, **{"90d_days": 90},
        realized_90d_net_revenue=0, realized_180d_net_revenue=0, realized_365d_net_revenue=0,
    )], observed_at=observed)
    assert (result.mature_label_count, result.m6_mature_count, result.m12_mature_count) == (0, 0, 0)
    assert not result.is_gate2_passed


def test_90d_timezone_boundary_and_receipt_recomputation(monkeypatch):
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    records = [dict(
        store_id="boundary", is_training_eligible=True, opened_on="2026-09-14T00:00:00+08:00",
        store_age_days=90, **{"90d_days": 90}, realized_90d_net_revenue=0, predicted_revenue=0,
    )]
    for observed, expected in [
        ("2026-12-13T00:00:00Z", 1),
        ("2026-12-12T20:00:00-04:00", 1),
        ("2026-12-13T08:00:00+08:00", 1),
        (datetime(2026, 12, 13, 8, tzinfo=timezone(timedelta(hours=8))), 1),
        ("2026-12-13T00:00:00+08:00", 0),
    ]:
        result = run_benchmark_from_inventory(records=records, observed_at=observed)
        assert result.mature_label_count == expected
        card = build_sitescore_opening_outcome_model_card(result)
        receipt = build_sitescore_gate2_receipt(result, model_card=card)
        verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=records)
        assert verification.is_valid, verification.errors
        # Contradictory 400/401-day windows at Day 90 must be rejected.
        for bad_days in (400, 401):
            contradictory = [dict(records[0], **{"90d_days": bad_days})]
            contradictory_result = run_benchmark_from_inventory(records=contradictory, observed_at=observed)
            assert contradictory_result.mature_label_count == 0
            if expected:
                verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=contradictory)
                assert not verification.is_valid
                assert any("mature_label_count" in error for error in verification.errors)
        # Adding a consistent window bound keeps maturity while binding the new digest.
        changed = [dict(records[0], label_covered_days=90)]
        if expected:
            changed_result = run_benchmark_from_inventory(records=changed, observed_at=observed)
            assert changed_result.mature_label_count == expected
            assert changed_result.mature_population_digest != result.mature_population_digest
            verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=changed)
            assert not verification.is_valid
        changed = [dict(records[0], opened_on="2026-09-15")]
        if expected:
            verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=changed)
            assert not verification.is_valid
            assert any("mature_label_count" in error for error in verification.errors)


def test_sitescore_opening_outcome_null_vs_zero_outcomes():
    # B1 regression test: PostgreSQL NULL realized_90d_net_revenue remains None and is excluded, while numeric 0.0 remains a mature label
    null_record = {
        "entity_id": "tenant-001:store-null",
        "store_id": "store-null",
        "target_format_code": "CONVENIENCE_STANDARD",
        "opened_on": "2025-01-01",
        "is_training_eligible": True,
        "90d_days": 90,
        "realized_90d_net_revenue": None,
    }
    zero_record = {
        "entity_id": "tenant-001:store-zero",
        "store_id": "store-zero",
        "target_format_code": "CONVENIENCE_STANDARD",
        "opened_on": "2025-01-01",
        "is_training_eligible": True,
        "90d_days": 90,
        "realized_90d_net_revenue": 0.0,
    }
    result_null = evaluate_sitescore_opening_outcome_benchmark([null_record], provenance="pg16_query")
    assert result_null.mature_label_count == 0

    result_zero = evaluate_sitescore_opening_outcome_benchmark([zero_record], provenance="pg16_query")
    assert result_zero.mature_label_count == 1


def test_sitescore_model_card_governed_disabled_unverified_semantics():
    # B2 regression test: Governed-disabled model card emits UNAVAILABLE/UNVERIFIED governance facts and omits invented approval records
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)

    assert model_card.release_status == "GOVERNED_DISABLED"
    assert model_card.dataset_snapshot_id == "UNAVAILABLE"
    assert model_card.model_version == "UNVERIFIED"
    assert model_card.validation_run_id == "UNVERIFIED"
    assert model_card.feature_set_id == "UNVERIFIED"
    assert model_card.label_set_id == "UNVERIFIED"
    assert model_card.training_period == "UNAVAILABLE"
    assert model_card.validation_period == "UNAVAILABLE"
    assert model_card.algorithm == "UNAVAILABLE"
    assert model_card.baseline == "UNAVAILABLE"
    assert model_card.explainability_method == "UNAVAILABLE"
    assert model_card.privacy_review == "UNVERIFIED"
    assert model_card.security_review == "UNVERIFIED"
    assert len(model_card.approvals) == 0
    assert not model_card.is_complete
    assert not model_card.is_approved


def test_sitescore_opening_outcome_age_alone_never_satisfies_coverage():
    # B3 regression test: Store age alone (even store_age_days = 500) NEVER satisfies M6 or M12 outcome coverage when explicit outcome fields are missing
    records = _generate_candidate_records(
        220,
        m6_days=500,
        m12_days=500,
        include_m6_m12_realized=False,
        include_bounds=True,
    )
    for r in records:
        r["opened_on"] = None
        r["store_age_days"] = 500

    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.mature_label_count == 220
    assert result.m6_coverage_ratio == 0.0
    assert result.m12_coverage_ratio == 0.0
    assert not result.is_coverage_passed
    assert not result.is_gate2_passed
    assert result.reason_code == "MISSING_GOVERNED_LINEAGE"


def test_cli_inventory_runner_and_evidence_doc(tmp_path):
    output_evidence = tmp_path / "evidence.md"

    result = run_benchmark_from_inventory(records=[])
    assert result.mature_label_count == 0
    assert not result.is_gate2_passed
    assert result.reason_code == "NO_SOURCE_INVENTORY"

    receipt = build_sitescore_gate2_receipt(result)
    write_evidence_markdown(receipt, output_evidence)

    assert output_evidence.exists()
    content = output_evidence.read_text(encoding="utf-8")
    assert "Gate 2 Receipt: SiteScore Opening Outcome Calibration Benchmark" in content
    assert "REJECTED_GOVERNED_DISABLED" in content
    assert "NO_SOURCE_INVENTORY" in content


def _project_inventory_query(sql: str, rows: list[dict[str, Any]]) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Evaluate only the query's select list: unselected or NULL-filled columns never reach the caller."""
    select_list = sql.removeprefix("SELECT ").split(" FROM model_ready.candidate_site_view c")[0].split(", ")
    names = [item.rsplit(" AS ", 1)[-1].split(".")[-1].strip('"') for item in select_list]
    return names, [
        tuple(None if item.startswith("NULL::") else row.get(name) for item, name in zip(select_list, names, strict=True))
        for row in rows
    ]


def _install_fake_inventory(
    monkeypatch, rows: list[dict[str, Any]], *, has_predictions_table: bool, cleanup_failure: str | None = None,
) -> list[str]:
    """Serve candidate_site_view rows by column name; returns the list of executed statements."""
    from types import SimpleNamespace

    import psycopg

    executed: list[str] = []

    class FakeCursor:
        def execute(self, sql: str) -> None:
            executed.append(sql)
            if "to_regclass" in sql:
                names, self._rows = ["to_regclass"], [("sitescore_predictions" if has_predictions_table else None,)]
            else:
                names, self._rows = _project_inventory_query(sql, rows)
            self.description = [SimpleNamespace(name=name) for name in names]

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._rows

        def fetchone(self) -> tuple[Any, ...]:
            return self._rows[0]

        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, *args: Any) -> None:
            if cleanup_failure == "cursor":
                raise RuntimeError("synthetic cursor cleanup failure")

    class FakeConnection:
        cursor = FakeCursor

        def __enter__(self):
            return self

        def __exit__(self, *args: Any) -> None:
            if cleanup_failure == "connection":
                raise RuntimeError("synthetic connection cleanup failure")

    monkeypatch.setattr(psycopg, "connect", lambda _: FakeConnection())
    return executed


def _handback_rows(result: SiteScoreOpeningOutcomeBenchmarkResult, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows a data owner gets by running the handback's own query."""
    names, values = _project_inventory_query(result.handback_payload["discovery_inventory_query"], rows)
    return [dict(zip(names, value, strict=True)) for value in values]


_MATRIX_OBSERVED = "2026-12-13T00:00:00Z"


def _view_row(store_id: str = "store-0", **evidence: Any) -> dict[str, Any]:
    """One complete zero-revenue candidate_site_view row, 365 days old, with backfilled horizons."""
    return {
        "entity_id": f"tenant-001:{store_id}", "store_id": store_id, "target_format_code": "STANDARD",
        "opened_on": "2025-12-13", "is_training_eligible": True, "label_maturity_time": "2026-03-13T00:00:00Z",
        "label_horizon_days": 90, "data_quality_score": 1.0, "exclusion_reason": None,
        "realized_90d_net_revenue": 0.0, "realized_180d_net_revenue": 0.0, "realized_365d_net_revenue": 0.0,
        "label_covered_days": 90, "m6_days": 180, "m12_days": 365, **evidence,
    }


def _day90_row(**evidence: Any) -> dict[str, Any]:
    """A store exactly 90 days old: only the 90d horizon can be mature."""
    return _view_row(**{
        "opened_on": "2026-09-14", "label_maturity_time": "2026-12-13T00:00:00Z", "90d_days": 90,
        "label_covered_days": None, "m6_days": None, "m12_days": None, **evidence,
    })


def _with_prediction(row: dict[str, Any], horizon: str, value: float, **overrides: Any) -> dict[str, Any]:
    """The row the predictions LEFT JOIN returns for one horizon of one store."""
    return {
        **row, "prediction_as_of": row["opened_on"], "model_version": "candidate-site-view-v2",
        "horizon_code": horizon, "predicted_revenue": value, "p10": value * 0.5, "p50": value, "p90": value * 1.5,
        "dataset_snapshot_id": "sitescore-snapshot-v1", "artifact_lineage_id": "sitescore-artifact-v1", **overrides,
    }


def _prediction_source(rows: list[dict[str, Any]]) -> dict[str, Any]:
    keys = ("entity_id", "store_id", "opened_on", "target_format_code", "horizon_code", "predicted_revenue", "p10", "p50", "p90")
    return build_sitescore_prediction_source_receipt(
        [{key: row[key] for key in keys} for row in rows], dataset_snapshot_id="sitescore-snapshot-v1",
        model_version="candidate-site-view-v2", artifact_lineage_id="sitescore-artifact-v1", observed_at=_MATRIX_OBSERVED,
    )


def _population(result: SiteScoreOpeningOutcomeBenchmarkResult) -> dict[str, Any]:
    calibration = result.calibration_summary
    return {
        "observed": result.observed_count,
        "mature": (result.mature_label_count, result.m6_mature_count, result.m12_mature_count),
        "matched": tuple(calibration[key] for key in (
            "matched_prediction_count", "m6_matched_prediction_count", "m12_matched_prediction_count")),
        "mae": tuple(calibration[f"measured_{key}_mae"] for key in ("90d", "m6", "m12")),
        "status": result.status,
        "digests": (result.mature_population_digest, result.population_aggregate_digest),
    }


def _assert_entry_points_agree(
    monkeypatch, rows: list[dict[str, Any]], *, prediction_receipt: dict[str, Any] | None = None,
    has_predictions_table: bool = False,
) -> tuple[dict[str, Any], SiteScoreOpeningOutcomeBenchmarkResult]:
    """Run direct rows, the PG cursor and the handback recomputation, each in both row orders."""
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    populations, receipts, manifests = [], [], []
    for ordered in (rows, rows[::-1]):
        direct = run_benchmark_from_inventory(records=ordered, observed_at=_MATRIX_OBSERVED)
        _install_fake_inventory(monkeypatch, ordered, has_predictions_table=has_predictions_table)
        from_pg = run_benchmark_from_inventory(
            db_url="postgresql://mock", prediction_receipt=prediction_receipt, observed_at=_MATRIX_OBSERVED,
        )
        assert from_pg.provenance == "pg16_query", from_pg.db_error
        manifest = json.loads(json.dumps(_handback_rows(from_pg, ordered)))
        recomputed = run_benchmark_from_inventory(records=manifest, observed_at=_MATRIX_OBSERVED)
        populations += [_population(result) for result in (direct, from_pg, recomputed)]
        receipts += [_json_receipt(direct), _json_receipt(from_pg, prediction_receipt)]
        manifests.append(manifest)
    assert all(population == populations[0] for population in populations), populations
    for receipt, card in receipts:
        for manifest in manifests:
            verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=manifest)
            assert verification.errors == ()
            assert verification.is_valid
    return populations[0], from_pg


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        # A. Store age: at least one verifiable age, and two ages must agree.
        pytest.param(_day90_row(), (1, 0, 0), id="A-exact-90-days-from-opened-on"),
        pytest.param(_day90_row(store_age_days=90), (1, 0, 0), id="A-both-ages-agree"),
        pytest.param(_day90_row(opened_on=None, store_age_days=90), (1, 0, 0), id="A-store-age-only"),
        pytest.param(
            _day90_row(opened_on=None, store_age_days=90, label_maturity_time="2026-12-12T23:59:59Z"),
            (0, 0, 0), id="A-store-age-only-label-before-day-90"),
        pytest.param(_day90_row(store_age_days=400), (0, 0, 0), id="A-store-age-exceeds-opening-date"),
        pytest.param(_day90_row(store_age_days=91), (0, 0, 0), id="A-store-age-one-day-over"),
        pytest.param(
            _day90_row(opened_on="2026-08-05", store_age_days=100, label_maturity_time="2026-11-03T00:00:00Z"),
            (0, 0, 0), id="A-store-age-below-opening-date"),
        pytest.param(_day90_row(opened_on=None), (0, 0, 0), id="A-window-without-any-age"),
        pytest.param(_view_row(opened_on=None), (0, 1, 1), id="A-longer-windows-are-not-a-90d-age"),
        # B. Coverage flags: false is evidence, NULL is missing.
        pytest.param(_view_row(), (1, 1, 1), id="B-flags-missing"),
        pytest.param(_view_row(**{"90d_covered": True, "m6_covered": True, "m12_covered": True}), (1, 1, 1), id="B-flags-true"),
        pytest.param(_view_row(**{"90d_covered": False, "m6_covered": False, "m12_covered": False}), (0, 0, 0), id="B-flags-false"),
        pytest.param(_view_row(**{"90d_covered": False}), (0, 1, 1), id="B-only-90d-false"),
        pytest.param(_view_row(m6_covered=False), (1, 0, 1), id="B-only-m6-false"),
        pytest.param(_view_row(m12_covered=False), (1, 1, 0), id="B-only-m12-false"),
        # Cases fixed in earlier rounds.
        pytest.param(_day90_row(**{"90d_days": 400}), (0, 0, 0), id="kept-window-too-long"),
        pytest.param(_day90_row(**{"90d_days": 89}), (0, 0, 0), id="kept-window-too-short"),
        pytest.param(_day90_row(label_covered_days=91), (0, 0, 0), id="kept-mixed-contradictory-windows"),
        pytest.param(_day90_row(label_maturity_time="2026-12-18T00:00:00Z"), (0, 0, 0), id="kept-label-matures-day-95"),
        pytest.param(_day90_row(label_maturity_time="2026-12-13T08:00:00+08:00"), (1, 0, 0), id="kept-equivalent-timezone"),
        pytest.param(_view_row(label_covered_days=89), (0, 1, 1), id="kept-independent-m6-m12-denominators"),
    ],
)
def test_entry_points_agree_on_maturity(monkeypatch, row, expected):
    population, result = _assert_entry_points_agree(monkeypatch, [row])
    assert population["mature"] == expected
    assert population["observed"] == 1
    assert result.status == "GOVERNED_DISABLED"


def test_entry_points_count_each_store_once_and_match_predictions_by_horizon(monkeypatch):
    # C. One store, a 90d prediction of 1 and an M6 prediction of 999, 90d revenue 0.
    store = _view_row()
    rows = [_with_prediction(store, "90d", 1.0), _with_prediction(store, "M6", 999.0)]
    for receipt in (_prediction_source(rows), None):
        population, result = _assert_entry_points_agree(
            monkeypatch, rows, prediction_receipt=receipt, has_predictions_table=True)
        assert population["observed"] == 1
        assert population["mature"] == (1, 1, 1)
        assert population["matched"] == (1, 1, 0)
        assert population["mae"] == (1.0, 999.0, None)
        assert result.prediction_source_verified is (receipt is not None)

    # An M6-only prediction is not a 90d prediction.
    population, _ = _assert_entry_points_agree(monkeypatch, rows[1:], has_predictions_table=True)
    assert (population["matched"], population["mae"]) == ((0, 1, 0), (None, 999.0, None))

    # Several stores and all three horizons, with different errors per horizon.
    many = [
        _with_prediction(_view_row(f"store-{index}"), horizon, value + index)
        for index in range(3) for horizon, value in (("M12", 300.0), ("90d", 10.0), ("M6", 200.0))
    ]
    population, _ = _assert_entry_points_agree(
        monkeypatch, many, prediction_receipt=_prediction_source(many), has_predictions_table=True)
    assert (population["observed"], population["mature"], population["matched"]) == (3, (3, 3, 3), (3, 3, 3))
    assert population["mae"] == (11.0, 201.0, 301.0)


def test_conflicting_predictions_for_one_horizon_are_never_picked_by_row_order(monkeypatch):
    store = _view_row()
    rows = [_with_prediction(store, "90d", 1.0), _with_prediction(store, "90d", 7.0), _with_prediction(store, "M6", 5.0)]
    population, _ = _assert_entry_points_agree(monkeypatch, rows, has_predictions_table=True)
    assert (population["observed"], population["mature"]) == (1, (1, 1, 1))
    assert (population["matched"], population["mae"]) == ((0, 1, 0), (None, 5.0, None))


def _pg_prediction_source_verified(monkeypatch, rows: list[dict[str, Any]]) -> bool:
    """Whether the PostgreSQL entry point accepts the predictions joined to these rows, in either row order."""
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    verified = set()
    for ordered in (rows, rows[::-1]):
        _install_fake_inventory(monkeypatch, ordered, has_predictions_table=True)
        result = run_benchmark_from_inventory(
            db_url="postgresql://mock", prediction_receipt=_prediction_source(rows), observed_at=_MATRIX_OBSERVED,
        )
        assert result.provenance == "pg16_query", result.db_error
        verified.add(result.prediction_source_verified)
    assert len(verified) == 1
    return verified.pop()


def _three_horizon_rows(store: dict[str, Any], prediction_90d: float) -> list[dict[str, Any]]:
    return [
        _with_prediction(store, horizon, value)
        for horizon, value in (("90d", prediction_90d), ("M6", prediction_90d * 3 + 7), ("M12", prediction_90d * 5 + 11))
    ]


@pytest.mark.parametrize("store_count", [2, 5])
def test_substitution_checks_count_each_store_outcome_once(monkeypatch, store_count):
    # Every store's M6 revenue is exactly twice its 90d revenue. Two stores are too few to call that a
    # substitution however many horizon rows the predictions join returns; five are enough in either shape.
    stores = [
        _view_row(f"store-{index}", realized_90d_net_revenue=100.0 + index, realized_180d_net_revenue=2 * (100.0 + index))
        for index in range(store_count)
    ]
    expected_verified = store_count < 5
    for rows in (
        [row for index, store in enumerate(stores) for row in _three_horizon_rows(store, 50.0 + index)],
        [_with_prediction(store, "90d", 50.0 + index) for index, store in enumerate(stores)],
    ):
        assert _pg_prediction_source_verified(monkeypatch, rows) is expected_verified

        verification = verify_sitescore_prediction_source(
            rows, prediction_receipt=_prediction_source(rows), provenance="pg16_query")
        multiplier_errors = [err for err in verification.errors if "fixed multiplier" in err]
        assert bool(multiplier_errors) is not expected_verified
        assert all(f"all {store_count} M6 outcomes" in err for err in multiplier_errors)


@pytest.mark.parametrize("store_count", [2, 5])
def test_y_pred_equals_y_true_counts_90d_predictions_per_store(monkeypatch, store_count):
    # 90d predictions equal to the 90d label: longer-horizon predictions neither hide five such stores
    # nor turn two stores into six matching rows.
    stores = [_view_row(f"store-{index}", realized_90d_net_revenue=100.0 + index) for index in range(store_count)]
    expected_verified = store_count < 5
    for rows in (
        [row for index, store in enumerate(stores) for row in _three_horizon_rows(store, 100.0 + index)],
        [_with_prediction(store, "90d", 100.0 + index) for index, store in enumerate(stores)],
    ):
        assert _pg_prediction_source_verified(monkeypatch, rows) is expected_verified

        verification = verify_sitescore_prediction_source(
            rows, prediction_receipt=_prediction_source(rows), provenance="pg16_query")
        substitution_errors = [err for err in verification.errors if "y_pred=y_true" in err]
        assert bool(substitution_errors) is not expected_verified
        assert all(f"all {store_count} predictions" in err for err in substitution_errors)


@pytest.mark.parametrize("flags", [
    {},
    {"90d_covered": True, "m6_covered": True, "m12_covered": True},
    {"90d_covered": True, "m6_covered": True, "m12_covered": True, "store_age_days": 365},
])
def test_six_complete_zero_revenue_rows_verify_with_and_without_a_prediction_source(monkeypatch, flags):
    # D. Runner and verifier read the same rows the same way.
    stores = [_view_row(f"store-{index}", **flags) for index in range(6)]
    rows = [_with_prediction(store, "90d", 10.0 + index) for index, store in enumerate(stores)]
    population, result = _assert_entry_points_agree(
        monkeypatch, rows, prediction_receipt=_prediction_source(rows), has_predictions_table=True)
    assert population["mature"] == (6, 6, 6)
    assert result.prediction_source_verified
    assert result.reason_code == "MATURE_LABELS_BELOW_THRESHOLD"

    population, result = _assert_entry_points_agree(monkeypatch, stores)
    assert population["mature"] == (6, 6, 6)
    assert not result.prediction_source_verified
    assert (result.status, result.reason_code) == ("GOVERNED_DISABLED", "MISSING_GOVERNED_LINEAGE")


def test_inventory_db_rows_apply_same_fixed_90d_maturity(monkeypatch):
    def _row(store_id: str, opened_on: str, revenue: float, matured: str, quality: float = 1.0, reason: str | None = None):
        return {
            "entity_id": store_id, "store_id": store_id, "target_format_code": "STANDARD", "opened_on": opened_on,
            "is_training_eligible": True, "realized_90d_net_revenue": revenue, "label_maturity_time": matured,
            "label_horizon_days": 90, "data_quality_score": quality, "exclusion_reason": reason,
        }

    view_rows = [
        # Opened Day -89 -> rejected at Day 90
        _row("young", "2026-09-15", 0.0, "2026-12-14T00:00:00Z"),
        # Opened Day -90, label available Day 95 -> rejected at Day 90, admitted at Day 95
        _row("day95", "2026-09-14", 100.0, "2026-12-18T00:00:00Z"),
        # Incomplete 90d window -> rejected even at Day 95
        _row("incomplete", "2026-09-14", 0.0, "2026-12-13T00:00:00Z", quality=0.0),
        _row("excl-incomplete", "2026-09-14", 0.0, "2026-12-13T00:00:00Z", reason="LABEL_90D_PARTITION_COVERAGE_INCOMPLETE"),
        # Complete window, legitimate zero revenue, matured Day 90 -> admitted at Day 90
        _row("mature-zero", "2026-09-14", 0.0, "2026-12-13T00:00:00Z"),
    ]
    executed_queries = _install_fake_inventory(monkeypatch, view_rows, has_predictions_table=False)
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 18, 12, tzinfo=UTC))

    day90 = run_benchmark_from_inventory(
        db_url="postgresql://mock", observed_at="2026-12-13T00:00:00Z",
    )
    assert day90.provenance == "pg16_query"
    assert day90.observed_count == 5
    # Source eligibility is preserved (all 5 canonical rows have is_training_eligible=True);
    # only mature-zero satisfies the Day-90 cutoff and complete-window contract.
    assert day90.eligible_count == 5
    assert day90.mature_label_count == 1
    assert day90.observed_at == "2026-12-13T00:00:00Z"
    assert day90.realized_revenue_sum == 0

    handback_sql_rows = _handback_rows(day90, view_rows)
    day90_from_handback = run_benchmark_from_inventory(
        records=handback_sql_rows, observed_at="2026-12-13T00:00:00Z",
    )
    assert (
        day90_from_handback.observed_count,
        day90_from_handback.eligible_count,
        day90_from_handback.mature_label_count,
        day90_from_handback.realized_revenue_sum,
        day90_from_handback.mature_population_digest,
        day90_from_handback.population_aggregate_digest,
    ) == (
        day90.observed_count,
        day90.eligible_count,
        day90.mature_label_count,
        day90.realized_revenue_sum,
        day90.mature_population_digest,
        day90.population_aggregate_digest,
    )
    hb_card_90 = build_sitescore_opening_outcome_model_card(day90_from_handback)
    hb_receipt_90 = json.loads(json.dumps(build_sitescore_gate2_receipt(day90_from_handback, model_card=hb_card_90), allow_nan=False))
    hb_verif_90 = verify_sitescore_gate2_receipt(
        hb_receipt_90, model_card_artifact=hb_card_90, dataset_manifest=handback_sql_rows,
    )
    assert hb_verif_90.is_valid, hb_verif_90.errors
    pg_card_90 = build_sitescore_opening_outcome_model_card(day90)
    pg_receipt_90 = json.loads(json.dumps(build_sitescore_gate2_receipt(day90, model_card=pg_card_90), allow_nan=False))
    pg_verif_90 = verify_sitescore_gate2_receipt(
        pg_receipt_90, model_card_artifact=pg_card_90, dataset_manifest=handback_sql_rows,
    )
    # Without a prediction receipt the disabled verdict recomputes cleanly and stays disabled.
    assert pg_verif_90.errors == ()
    assert (day90.status, day90.reason_code) == ("GOVERNED_DISABLED", "MISSING_GOVERNED_LINEAGE")

    assert executed_queries[-1] == day90.handback_payload["discovery_inventory_query"]

    day95 = run_benchmark_from_inventory(
        db_url="postgresql://mock", observed_at="2026-12-18T00:00:00Z",
    )
    day95_tz = run_benchmark_from_inventory(
        db_url="postgresql://mock", observed_at="2026-12-18T08:00:00+08:00",
    )
    assert day95.provenance == "pg16_query"
    assert day95.eligible_count == 5
    # At Day 95 (2026-12-18), young (opened 2026-09-15, matured 2026-12-14),
    # day95 (matured 2026-12-18), and mature-zero are all mature; incomplete & excl-incomplete remain excluded.
    assert day95.mature_label_count == 3
    assert day95.realized_revenue_sum == 100.0
    assert day95_tz.mature_label_count == 3
    assert day95_tz.mature_population_digest == day95.mature_population_digest

    day95_from_handback = run_benchmark_from_inventory(
        records=handback_sql_rows, observed_at="2026-12-18T00:00:00Z",
    )
    assert day95_from_handback.mature_population_digest == day95.mature_population_digest
    hb_card_95 = build_sitescore_opening_outcome_model_card(day95_from_handback)
    hb_receipt_95 = json.loads(json.dumps(build_sitescore_gate2_receipt(day95_from_handback, model_card=hb_card_95), allow_nan=False))
    hb_verif_95 = verify_sitescore_gate2_receipt(
        hb_receipt_95, model_card_artifact=hb_card_95, dataset_manifest=handback_sql_rows,
    )
    assert hb_verif_95.is_valid, hb_verif_95.errors
    for mutation in (
        {"data_quality_score": 0.5},
        {"label_horizon_days": 89},
        {"exclusion_reason": "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE"},
        {"label_maturity_time": "2026-12-19T00:00:00Z"},
    ):
        tampered = [dict(r) for r in handback_sql_rows]
        tampered[4].update(mutation)
        tampered_verif = verify_sitescore_gate2_receipt(
            hb_receipt_95, model_card_artifact=hb_card_95, dataset_manifest=tampered,
        )
        assert not tampered_verif.is_valid, mutation


def test_inventory_with_predictions_table_reconciles_with_its_handback_query(monkeypatch):
    from tests.models.test_sitescore_prediction_source import _generate_valid_prediction_records

    observed = "2026-12-13T00:00:00Z"
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    predictions = _generate_valid_prediction_records(3)
    source = build_sitescore_prediction_source_receipt(
        predictions, dataset_snapshot_id="sitescore-snapshot-2026-07-31-v1", model_version="candidate-site-view-v2",
        artifact_lineage_id="sitescore-artifact-sha256-v1", observed_at=observed,
    )
    view_rows = [
        {
            **{key: value for key, value in record.items() if not key.startswith(("realized_m", "predicted_m"))},
            "label_maturity_time": datetime(2025, 4, 1, tzinfo=UTC), "label_horizon_days": 90,
            "data_quality_score": 1.0, "exclusion_reason": None, "label_covered_days": 90,
            "m6_days": 180, "m12_days": 365,
            "realized_90d_net_revenue": 0 if index == 0 else record["realized_90d_net_revenue"],
            "realized_180d_net_revenue": 0, "realized_365d_net_revenue": 0,
        }
        for index, record in enumerate(predictions)
    ]
    for has_table, matched in ((True, 3), (False, 0)):
        executed = _install_fake_inventory(monkeypatch, view_rows, has_predictions_table=has_table)
        prediction_receipt = source if has_table else None
        result = run_benchmark_from_inventory(
            db_url="postgresql://mock", prediction_receipt=prediction_receipt, observed_at=observed,
        )
        assert result.provenance == "pg16_query"
        assert (result.mature_label_count, result.m6_mature_count, result.m12_mature_count) == (3, 3, 3)
        assert (result.matched_prediction_count, result.interval_bounds_count) == (matched, matched)
        assert result.prediction_source_verified is has_table

        handback = result.handback_payload
        assert handback["discovery_inventory_query"] == executed[-1]
        assert handback["outcome_backfill_contract"]["discovery_inventory_query"] == executed[-1]
        manifest = _handback_rows(result, view_rows)
        receipt, card = _json_receipt(result, prediction_receipt)
        verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=manifest)
        assert verification.errors == ()
        assert result.status == "GOVERNED_DISABLED"

        # A manifest read through a different query is not the receipt's population.
        for lost in ("realized_180d_net_revenue", "m12_days", "label_covered_days"):
            dropped = [{**row, lost: None} for row in manifest]
            assert any(
                "authoritative dataset manifest" in e
                for e in verify_sitescore_gate2_receipt(
                    receipt, model_card_artifact=card, dataset_manifest=dropped,
                ).errors
            ), lost

        for query in ("SELECT 1;", None):
            forged = copy.deepcopy(receipt)
            for container in (forged["handback"], forged["benchmark_summary"]["handback_payload"]):
                container["discovery_inventory_query"] = query
                container["outcome_backfill_contract"]["discovery_inventory_query"] = query
            forged = _rebind_receipt_hashes(forged, card)
            assert any(
                "discovery_inventory_query" in e
                for e in verify_sitescore_gate2_receipt(
                    forged, model_card_artifact=card, dataset_manifest=manifest,
                ).errors
            )


@pytest.mark.requires_live_env
def test_inventory_and_handback_query_run_against_the_real_postgresql_view(intake_blank_db, monkeypatch):
    """The canonical query runs on the deployed view and, unchanged, picks up backfilled columns."""
    from tests.integration.test_model_ready_geo_views import (
        MODEL_READY_SQL,
        _install_minimal_authoritative_schema,
        _rows_as_dicts,
        _seed_point_in_time_history,
    )

    observed = "2026-12-13T00:00:00Z"
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))

    def _run(connection, prediction_receipt=None):
        result = run_benchmark_from_inventory(
            db_url=intake_blank_db.url(), prediction_receipt=prediction_receipt, observed_at=observed,
        )
        assert result.provenance == "pg16_query", result.db_error
        manifest = _rows_as_dicts(connection, result.handback_payload["discovery_inventory_query"])
        receipt, card = _json_receipt(result, prediction_receipt)
        errors = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=manifest).errors
        return result, manifest, errors

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        _, target_a, _, target_c, _ = _seed_point_in_time_history(connection)
        connection.execute(MODEL_READY_SQL)

        deployed, manifest, errors = _run(connection)
        assert errors == ()
        eligible = {str(row["store_id"]) for row in manifest if row["is_training_eligible"]}
        assert {str(target_a), str(target_c)} <= eligible
        assert deployed.mature_label_count == len(eligible)  # target_c is a legitimate zero-revenue label
        assert (deployed.m6_mature_count, deployed.m12_mature_count) == (0, 0)

        connection.execute(
            """
            ALTER VIEW model_ready.candidate_site_view RENAME TO candidate_site_view_deployed;
            CREATE VIEW model_ready.candidate_site_view AS
                SELECT deployed.*, 0::numeric AS realized_180d_net_revenue, 0::numeric AS realized_365d_net_revenue,
                       90 AS label_covered_days, 180 AS m6_days, 365 AS m12_days
                FROM model_ready.candidate_site_view_deployed deployed;
            """
        )
        backfilled, _, errors = _run(connection)
        assert errors == ()
        assert backfilled.discovery_inventory_query == deployed.discovery_inventory_query
        assert (backfilled.mature_label_count, backfilled.m6_mature_count, backfilled.m12_mature_count) == (
            (len(eligible),) * 3
        )

        connection.execute(
            """
            CREATE TABLE model_ready.sitescore_predictions AS
                SELECT entity_id, store_id, opened_on AS prediction_as_of, 'candidate-site-view-v2'::text AS model_version,
                       '90d'::text AS horizon_code, 10::double precision AS predicted_revenue, 0::double precision AS p10,
                       20::double precision AS p90, 10::double precision AS p50,
                       'sitescore-snapshot-v1'::text AS dataset_snapshot_id, 'sitescore-artifact-v1'::text AS artifact_lineage_id
                FROM model_ready.candidate_site_view;
            """
        )
        predicted, manifest, errors = _run(connection)
        assert errors == ()
        assert (predicted.matched_prediction_count, predicted.interval_bounds_count) == ((len(eligible),) * 2)
        assert not predicted.prediction_source_verified  # table rows alone are not an authority

        source = build_sitescore_prediction_source_receipt(
            [
                {**{k: r[k] for k in ("entity_id", "target_format_code", "predicted_revenue", "p10", "p90", "p50")},
                 "store_id": str(r["store_id"]), "opened_on": str(r["opened_on"])}
                for r in manifest
            ],
            dataset_snapshot_id="sitescore-snapshot-v1", model_version="candidate-site-view-v2",
            artifact_lineage_id="sitescore-artifact-v1", observed_at=observed,
        )
        verified, _, errors = _run(connection, source)
        assert errors == ()
        assert verified.prediction_source_verified


@pytest.mark.requires_live_env
def test_entry_points_agree_on_the_real_postgresql_view(intake_blank_db, monkeypatch):
    """Cases A to D on the deployed view: the database query, its rows and its handback agree."""
    from tests.integration.test_model_ready_geo_views import (
        MODEL_READY_SQL,
        _install_minimal_authoritative_schema,
        _rows_as_dicts,
        _seed_point_in_time_history,
    )

    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    age = "(DATE '2026-12-13' - deployed.opened_on)"
    windows = {"90d_days": "90", "m6_days": "180", "m12_days": "365"}
    revenue = {"realized_180d_net_revenue": "0::numeric", "realized_365d_net_revenue": "0::numeric"}

    def _flags(value: str) -> dict[str, str]:
        return {"90d_covered": value, "m6_covered": value, "m12_covered": value}

    with intake_blank_db.connect() as connection:
        _install_minimal_authoritative_schema(connection)
        _seed_point_in_time_history(connection)
        connection.execute(MODEL_READY_SQL)
        connection.execute("ALTER VIEW model_ready.candidate_site_view RENAME TO candidate_site_view_deployed")

        def _backfill(columns: dict[str, str], view_overrides: str = "{}") -> None:
            """Add backfilled columns to the deployed view, optionally replacing some of its own values."""
            added = "".join(f', {sql} AS "{name}"' for name, sql in columns.items())
            connection.execute("DROP VIEW IF EXISTS model_ready.candidate_site_view")
            connection.execute(
                f"""
                CREATE VIEW model_ready.candidate_site_view AS
                SELECT deployed.*{added}
                FROM model_ready.candidate_site_view_deployed source
                CROSS JOIN LATERAL jsonb_populate_record(
                    NULL::model_ready.candidate_site_view_deployed, to_jsonb(source) || '{view_overrides}'::jsonb
                ) deployed
                """
            )

        def _check(prediction_receipt: dict[str, Any] | None = None):
            result = run_benchmark_from_inventory(
                db_url=intake_blank_db.url(), prediction_receipt=prediction_receipt, observed_at=_MATRIX_OBSERVED,
            )
            assert result.provenance == "pg16_query", result.db_error
            rows = _rows_as_dicts(connection, result.handback_payload["discovery_inventory_query"])
            handback = json.loads(json.dumps(rows, default=str))
            receipt, card = _json_receipt(result, prediction_receipt)
            for ordered in (rows, rows[::-1], handback, handback[::-1]):
                direct = run_benchmark_from_inventory(records=ordered, observed_at=_MATRIX_OBSERVED)
                assert _population(direct) == _population(result)
                verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=ordered)
                assert verification.errors == ()
            assert result.status == "GOVERNED_DISABLED"
            return result, rows, _population(result)

        _backfill({})
        _, rows, population = _check()
        eligible = sum(1 for row in rows if row["is_training_eligible"])
        assert eligible >= 2
        assert population["mature"] == (eligible, 0, 0)

        everyone, nobody = (eligible,) * 3, (0, 0, 0)
        # A. Store age.
        for store_age, expected in ((age, everyone), (f"{age} + 1", (0, eligible, eligible)), (f"{age} - 1", (0, eligible, eligible))):
            _backfill({**windows, **revenue, "store_age_days": store_age})
            assert _check()[2]["mature"] == expected, store_age
        _backfill({"90d_days": "90"}, '{"opened_on": null}')
        assert _check()[2]["mature"] == nobody
        # B. Coverage flags.
        for value, expected in (("NULL::boolean", everyone), ("true", everyone), ("false", nobody)):
            _backfill({**windows, **revenue, **_flags(value)})
            assert _check()[2]["mature"] == expected, value
        # Windows against a store exactly 90 days old: none may exceed its age.
        day90 = '{"opened_on": "2026-09-14", "label_maturity_time": "2026-12-13T00:00:00+00:00"}'
        for columns, expected in (
            ({"90d_days": "90"}, (eligible, 0, 0)),
            ({"90d_days": "90", "store_age_days": age}, (eligible, 0, 0)),
            ({"90d_days": "90", "store_age_days": "400"}, nobody),  # the reported age contradicts opened_on
            ({"90d_days": "90", "m6_days": "180"}, nobody),
            ({"90d_days": "90", "m12_days": "365"}, nobody),
            ({"label_covered_days": "400"}, nobody),
        ):
            _backfill({**revenue, **columns}, day90)
            assert _check()[2]["mature"] == expected, columns
        # A partial long window may miss days inside the first 90, so it proves no 90d label. The view's
        # completeness score is cleared so only the long windows can prove the 90d window.
        for columns, expected in (
            ({"m6_days": "179"}, (0, 0, eligible)),
            ({"m6_days": "179", "m12_days": "365"}, (eligible, 0, eligible)),
        ):
            _backfill({**revenue, **columns}, '{"data_quality_score": null}')
            assert _check()[2]["mature"] == expected, columns
        # D. Without a predictions table the disabled verdict recomputes without errors.
        _backfill({**windows, **revenue})
        result, _, _ = _check()
        assert result.reason_code == "MISSING_GOVERNED_LINEAGE"

        # C. One prediction per horizon and store.
        connection.execute(
            """
            CREATE TABLE model_ready.sitescore_predictions AS
                SELECT entity_id, store_id, opened_on AS prediction_as_of, 'candidate-site-view-v2'::text AS model_version,
                       horizon.code AS horizon_code, horizon.value AS predicted_revenue, 0::double precision AS p10,
                       horizon.value * 2 AS p90, horizon.value AS p50,
                       'sitescore-snapshot-v1'::text AS dataset_snapshot_id, 'sitescore-artifact-v1'::text AS artifact_lineage_id
                FROM model_ready.candidate_site_view
                CROSS JOIN (VALUES ('90d'::text, 1::double precision), ('M6', 999), ('M12', 5)) AS horizon (code, value);
            """
        )
        result, rows, population = _check()
        stores = len({str(row["store_id"]) for row in rows})
        assert len(rows) == 3 * stores
        assert (population["observed"], population["mature"], population["matched"]) == (stores, everyone, everyone)
        assert population["mae"][1:] == (999.0, 5.0)
        assert not result.prediction_source_verified
        # D. The same rows with an authoritative prediction receipt.
        verified, _, with_source = _check(_prediction_source([
            {**row, "store_id": str(row["store_id"]), "opened_on": str(row["opened_on"])} for row in rows
        ]))
        assert verified.prediction_source_verified
        assert with_source == population


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "90", 90.5, True])
@pytest.mark.parametrize("field", ["label_covered_days", "label_horizon_days", "m6_days", "m12_days", "data_quality_score"])
def test_inventory_normalization_keeps_invalid_evidence_visible(monkeypatch, field, bad):
    row = {
        "store_id": "s", "is_training_eligible": True, "opened_on": "2026-09-14", "realized_90d_net_revenue": 0,
        "label_maturity_time": "2026-12-13T00:00:00Z", "label_covered_days": 90, "label_horizon_days": 90,
        "data_quality_score": 1.0,
    }
    for evidence, expected in ((row, 1), ({**row, field: bad}, 0)):
        _install_fake_inventory(monkeypatch, [evidence], has_predictions_table=False)
        from_pg = run_benchmark_from_inventory(db_url="postgresql://mock", observed_at="2026-12-13T00:00:00Z")
        from_rows = run_benchmark_from_inventory(records=[evidence], observed_at="2026-12-13T00:00:00Z")
        assert (from_pg.mature_label_count, from_rows.mature_label_count) == (expected, expected)


def test_90d_day95_label_maturity_cutoff_timezone_and_receipt_recomputation(monkeypatch):
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 18, 12, tzinfo=UTC))
    base_record = {
        "store_id": "day95-store",
        "is_training_eligible": True,
        "opened_on": "2026-09-14",
        "90d_days": 90,
        "label_covered_days": 90,
        "label_maturity_time": "2026-12-18T00:00:00Z",
        "realized_90d_net_revenue": 0.0,
        "predicted_revenue": 0.0,
        "p10": 0.0,
        "p90": 0.0,
    }
    # At Day 90 and 1s before Day 95 cutoff -> rejected
    for early in ("2026-12-13T00:00:00Z", "2026-12-17T23:59:59Z"):
        early_res = run_benchmark_from_inventory(records=[base_record], observed_at=early)
        assert early_res.mature_label_count == 0
        assert early_res.mature_population_digest == "UNAVAILABLE"

    # At exact Day 95 across equivalent timezones -> admitted with identical digests
    digests = set()
    agg_digests = set()
    for obs, mat_ts in [
        ("2026-12-18T00:00:00Z", "2026-12-18T00:00:00Z"),
        ("2026-12-18T08:00:00+08:00", "2026-12-18T08:00:00+08:00"),
        ("2026-12-17T20:00:00-04:00", "2026-12-17T20:00:00-04:00"),
    ]:
        recs = [dict(base_record, label_maturity_time=mat_ts)]
        res = run_benchmark_from_inventory(records=recs, observed_at=obs)
        assert res.mature_label_count == 1
        digests.add(res.mature_population_digest)
        agg_digests.add(res.population_aggregate_digest)
        card = build_sitescore_opening_outcome_model_card(res)
        receipt = json.loads(json.dumps(build_sitescore_gate2_receipt(res, model_card=card), allow_nan=False))
        verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=recs)
        assert verif.is_valid, verif.errors

        # Mutating label_maturity_time or label_covered_days in manifest breaks verification
        mutated_mat = [dict(recs[0], label_maturity_time="2026-12-18T00:00:01Z")]
        assert not verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=mutated_mat).is_valid
        mutated_cov = [dict(recs[0], label_covered_days=91)]
        assert not verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=mutated_cov).is_valid

        # Rolling receipt observed_at back to Day 90 with rebound hashes must fail recomputation
        rolled = copy.deepcopy(receipt)
        rolled["observed_at"] = "2026-12-13T00:00:00Z"
        rolled["benchmark_summary"]["observed_at"] = "2026-12-13T00:00:00Z"
        rolled_card = copy.deepcopy(card.to_dict())
        rolled_card["created_at"] = "2026-12-13T00:00:00+00:00"
        rolled = _rebind_receipt_hashes(rolled, rolled_card)
        rolled_verif = verify_sitescore_gate2_receipt(rolled, model_card_artifact=rolled_card, dataset_manifest=recs)
        assert not rolled_verif.is_valid
        assert any("mature_label_count" in e for e in rolled_verif.errors)

    assert len(digests) == 1
    assert len(agg_digests) == 1


def test_inventory_sql_contract_matches_model_ready_views_sql():
    import re
    from pathlib import Path

    from models.sitescore.opening_outcome import build_discovery_inventory_sql

    sql_path = Path(__file__).resolve().parents[2] / "product_ops/modeling/sql/model_ready_views.sql"
    sql_text = sql_path.read_text(encoding="utf-8")
    start = sql_text.index("CREATE OR REPLACE VIEW model_ready.candidate_site_view AS")
    end = sql_text.index("COMMENT ON VIEW model_ready.candidate_site_view IS", start)
    view_sql = sql_text[start:end]
    select_start = view_sql.rfind("\nSELECT\n")
    select_body = view_sql[select_start:view_sql.rfind("\nFROM materialized;")]
    canonical_cols = set(re.findall(r"\bAS\s+([a-z_][a-z0-9_]*)\s*(?:,|$)", select_body))
    for bare_col in ("tenant_id", "store_id", "target_format_code", "opened_on", "feature_cutoff_time",
                     "feature_snapshot_time", "label_maturity_time", "realized_90d_net_revenue",
                     "label_transaction_count", "latitude", "longitude", "geocode_confidence",
                     "h3_index", "prior_90d_cell_net_revenue", "prior_90d_cell_transaction_count",
                     "prior_90d_cell_store_count", "label_run_ids", "source_snapshot_ids"):
        if re.search(rf"^\s*{bare_col}\s*(?:,|$)", select_body, re.M):
            canonical_cols.add(bare_col)

    for has_predictions_table in (False, True):
        query = build_discovery_inventory_sql(has_predictions_table=has_predictions_table)
        assert "CURRENT_DATE" not in query
        assert ("model_ready.sitescore_predictions" in query) is has_predictions_table
        for required_col in ("label_maturity_time", "label_horizon_days", "data_quality_score", "exclusion_reason"):
            assert f"c.{required_col}" in query
        # Backfill columns are absent from the view today, so they must not be referenced directly.
        for backfill_col in ("realized_180d_net_revenue", "realized_365d_net_revenue", "m6_days", "m12_days"):
            assert f" AS {backfill_col}" in query
        referenced_cols = set(re.findall(r"\bc\.([a-z_][a-z0-9_]*)\b", query))
        assert referenced_cols.issubset(canonical_cols), referenced_cols - canonical_cols


def test_inventory_cli_preserves_explicit_observation_date(tmp_path, monkeypatch):
    from product_ops.modeling.sitescore_outcome_benchmark import main

    for key in ("ODAY_DATABASE_URL", "ODP_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    observed = "2026-12-13T00:00:00Z"
    receipt_path = tmp_path / "receipt.json"
    card_path = tmp_path / "card.json"
    assert main([
        "--observed-at", observed, "--output-receipt", str(receipt_path),
        "--output-model-card", str(card_path), "--output-evidence", str(tmp_path / "evidence.md"),
    ]) == 0
    receipt = json.loads(receipt_path.read_text())
    assert receipt["observed_at"] == observed
    assert receipt["benchmark_summary"]["observed_at"] == observed
    assert receipt["is_governed_disabled"] is True
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    verification = verify_sitescore_gate2_receipt(
        receipt, model_card_artifact=json.loads(card_path.read_text()), dataset_manifest=[],
    )
    assert verification.is_valid, verification.errors


def test_sitescore_opening_outcome_db_unreachable_fails_closed():
    result = run_benchmark_from_inventory(db_url="postgresql://nouser:nopass@127.0.0.1:1/nodb")
    assert result.provenance == "unreachable_db"
    assert result.reason_code == "DB_INVENTORY_UNREACHABLE"
    assert result.status == "GOVERNED_DISABLED"
    assert not result.is_gate2_passed
    assert result.db_error is not None

    receipt = build_sitescore_gate2_receipt(result)
    assert receipt["provenance"] == "unreachable_db"
    assert receipt["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert receipt["handback"]["reason_code"] == "DB_INVENTORY_UNREACHABLE"
    assert "PostgreSQL model-ready inventory database query failed" in receipt["handback"]["reasons"][0]


def test_sitescore_opening_outcome_no_source_fails_closed():
    result = run_benchmark_from_inventory(db_url=None, records=None)
    assert result.provenance == "no_source"
    assert result.reason_code == "NO_SOURCE_INVENTORY"
    assert result.status == "GOVERNED_DISABLED"
    assert not result.is_gate2_passed


def test_sitescore_opening_outcome_legitimate_zero_outcomes_counted_as_mature_labels():
    # Fix B1 regression test: 220 eligible records with legitimate zero outcomes (0.0) are counted as mature labels and M6/M12 covered
    records = _generate_candidate_records(
        220,
        revenue=0.0,  # Legitimate zero revenue outcome
        include_m6_m12_realized=False,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    for r in records:
        r["realized_m6_net_revenue"] = 0.0
        r["realized_m12_net_revenue"] = 0.0

    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.observed_count == 220
    assert result.eligible_count == 220
    assert result.mature_label_count == 220  # Legitimate zero outcomes must count as mature labels!
    assert result.m6_coverage_ratio == 1.0  # Legitimate zero M6 outcomes covered
    assert result.m12_coverage_ratio == 1.0  # Legitimate zero M12 outcomes covered


def test_sitescore_opening_outcome_negative_values_excluded_by_policy():
    # Negative-value policy regression test: Negative revenue outcomes (-50.0) are excluded from mature label evaluation
    records = _generate_candidate_records(
        10,
        revenue=-50.0,
        include_m6_m12_realized=False,
        dataset_snapshot_id="snapshot_sitescore_v2",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.observed_count == 10
    assert result.eligible_count == 10
    assert result.mature_label_count == 0  # Negative outcomes excluded per policy


def test_sitescore_opening_outcome_zero_outcome_cohort_non_zero_mae_fails_closed():
    # Fix B1 regression test: 220 eligible records with zero outcome (0.0) but non-zero predictions (100,000.0) must fail closed as NORMALIZED_MAE_EXCEEDED instead of normalizing to 0.0
    records = _generate_candidate_records(
        220,
        revenue=0.0,
        pred_revenue=100_000.0,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    receipt = build_sitescore_prediction_source_receipt(
        records,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, prediction_receipt=receipt, provenance="authenticated_governed_records")

    assert result.mature_label_count == 220
    assert result.normalized_mae == 999.0  # Zero-denominator fail closed
    assert not result.is_mae_passed
    assert not result.is_gate2_passed
    assert result.status == "GOVERNED_DISABLED"
    assert result.reason_code == "NORMALIZED_MAE_EXCEEDED"
    assert any("exceeds maximum threshold" in r for r in result.handback_payload["reasons"])


def test_sitescore_opening_outcome_zero_outcome_cohort_zero_mae_allowed():
    # Fix B1 regression test: Zero outcome (0.0) with zero prediction (0.0) yields normalized MAE 0.0
    records = _generate_candidate_records(
        220,
        revenue=0.0,
        pred_revenue=0.0,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.mature_label_count == 220
    assert result.normalized_mae == 0.0
    assert result.is_mae_passed


def test_sitescore_opening_outcome_handback_contains_backfill_metadata(tmp_path):
    # Fix B2 regression test: Gate 2 handback payload and markdown evidence expose split outcome backfill and prediction source resolver contracts, executable SQL, and receipt requirement
    from pathlib import Path

    result = run_benchmark_from_inventory(db_url=None, records=None)
    handback = result.handback_payload

    assert handback["handback_required"] is True
    assert handback["backfill_owner"] == "Human/Ops"
    assert handback["backfill_task_id"] == "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001"
    assert handback["prediction_source_task_id"] == "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001"

    # Verify task registrations against repo-tracked canonical ledger docs/evidence/DEVELOPMENT_PLAN_GAP_EXECUTION_TASKS_2026-07-30.md
    gap_tasks_path = (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "evidence"
        / "DEVELOPMENT_PLAN_GAP_EXECUTION_TASKS_2026-07-30.md"
    )
    gap_tasks_content = gap_tasks_path.read_text(encoding="utf-8")
    assert handback["backfill_task_id"] in gap_tasks_content
    assert handback["prediction_source_task_id"] in gap_tasks_content

    # Verify split contract payloads
    outcome_contract = handback["outcome_backfill_contract"]
    assert outcome_contract["owner"] == "Human/Ops"
    assert outcome_contract["task_id"] == "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001"
    assert "realized_180d_net_revenue" in outcome_contract["required_fields"]
    assert "realized_365d_net_revenue" in outcome_contract["required_fields"]

    pred_contract = handback["prediction_source_contract"]
    assert pred_contract["task_id"] == "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001"
    for col in ["predicted_revenue", "p10", "p90", "dataset_snapshot_id", "model_version", "artifact_lineage_id"]:
        assert col in pred_contract["required_fields"]

    # Verify executable query contract matches current candidate_site_view schema
    query = handback["discovery_inventory_query"]
    assert "model_ready.candidate_site_view" in query
    for baseline_col in [
        "entity_id",
        "store_id",
        "target_format_code",
        "opened_on",
        "is_training_eligible",
        "realized_90d_net_revenue",
    ]:
        assert baseline_col in query

    assert handback["backfill_receipt_required"] is True

    receipt = build_sitescore_gate2_receipt(result)
    output_evidence = tmp_path / "evidence_b2.md"
    write_evidence_markdown(receipt, output_evidence)

    content = output_evidence.read_text(encoding="utf-8")
    assert "- **Backfill Owner**: `Human/Ops`" in content
    assert "- **Backfill Task ID**: `ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001`" in content
    assert "- **Prediction Source Task ID**: `ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001`" in content
    assert "- **Discovery Inventory Query**:" in content
    assert "- **Backfill Receipt Required**: `True`" in content


def test_sitescore_opening_outcome_non_finite_inputs_rejected_b1():
    # B1 regression test: Non-finite outcomes, predictions, and interval bounds are rejected before calculation
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    # Inject NaN / Inf / -Inf into records
    records[0]["predicted_revenue"] = float("nan")
    records[1]["p10"] = float("-inf")
    records[1]["p90"] = float("inf")
    records[2]["realized_90d_net_revenue"] = float("inf")

    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    # Record 2 with realized_90d_net_revenue = inf must be excluded from mature_label_count
    assert result.mature_label_count == 219
    # Record 0 with predicted_revenue = nan must be excluded from matched_prediction_count
    assert result.matched_prediction_count == 218
    # All ratios and metrics must be finite numbers
    assert math.isfinite(result.normalized_mae)
    assert math.isfinite(result.prediction_coverage_ratio)
    assert math.isfinite(result.interval_bounds_coverage_ratio)

    receipt = build_sitescore_gate2_receipt(result)

    # Verify JSON serialization strictness with allow_nan=False
    import json
    json_str = json.dumps(receipt, allow_nan=False)
    assert "NaN" not in json_str
    assert "Infinity" not in json_str


def test_sitescore_opening_outcome_matched_population_alignment_b2():
    # B2 regression test: MAE and mean_y denominator are computed over the exact same matched population
    # 154 matched records (70%) with realized = 100, predicted = 200 (error = 100)
    matched = _generate_candidate_records(
        154,
        revenue=100.0,
        pred_revenue=200.0,
        include_m6_m12_realized=True,
        include_bounds=True,
    )
    # 66 unmatched records with realized = 1,000,000 and predicted = None
    unmatched = _generate_candidate_records(
        66,
        revenue=1_000_000.0,
        pred_revenue=None,
        include_m6_m12_realized=True,
        include_bounds=True,
    )
    for r in unmatched:
        r["predicted_revenue"] = None

    records = matched + unmatched
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.mature_label_count == 220
    assert result.matched_prediction_count == 154
    assert result.prediction_coverage_ratio == 0.70
    assert result.matched_mean_y == 100.0
    # Matched MAE = 100.0, matched mean_y = 100.0 => normalized_mae = 1.0 (fails threshold <= 0.25!)
    assert result.normalized_mae == 1.0
    assert not result.is_mae_passed
    assert not result.is_gate2_passed


def test_sitescore_gate2_receipt_verifier_rejects_forged_active_and_drift_b3():
    # B3 regression test: verify_sitescore_gate2_receipt rejects forged ACTIVE verdicts and count/hash drift
    from models.sitescore.opening_outcome import verify_sitescore_gate2_receipt

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # Genuine failing receipt verifies as valid (reasons explain it is GOVERNED_DISABLED)
    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=model_card)
    assert verif.is_valid is True
    assert verif.reason_code == "RECEIPT_VALIDATED"

    # Forgery attempt 1: Mutate gate_status to PASSED and recompute integrity hash
    forged_receipt_1 = json.loads(json.dumps(receipt))
    forged_receipt_1["gate_status"] = "PASSED"
    from models.sitescore.opening_outcome import compute_gate2_receipt_sha256
    forged_receipt_1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(forged_receipt_1)

    verif_forged_1 = verify_sitescore_gate2_receipt(forged_receipt_1, model_card_artifact=model_card)
    assert verif_forged_1.is_valid is False
    assert verif_forged_1.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("Forged ACTIVE or PASSED verdict" in e for e in verif_forged_1.errors)

    # Forgery attempt 2: Mutate is_governed_disabled to False and recompute hash
    forged_receipt_2 = json.loads(json.dumps(receipt))
    forged_receipt_2["is_governed_disabled"] = False
    forged_receipt_2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(forged_receipt_2)

    verif_forged_2 = verify_sitescore_gate2_receipt(forged_receipt_2, model_card_artifact=model_card)
    assert verif_forged_2.is_valid is False
    assert verif_forged_2.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    # Corruption test: Hash mismatch without recomputing integrity hash
    corrupted_receipt = json.loads(json.dumps(receipt))
    corrupted_receipt["inventory_version"] = "corrupted-version"

    verif_corrupt = verify_sitescore_gate2_receipt(corrupted_receipt, model_card_artifact=model_card)
    assert verif_corrupt.is_valid is False
    assert verif_corrupt.reason_code == "INTEGRITY_HASH_MISMATCH"


def test_sitescore_model_card_prevents_caller_invented_governance_facts_b4():
    # B4 regression test: Model card ignores caller-supplied governance facts when benchmark is unverified/governed-disabled
    from models.shared_ml.model_card import ModelCardApproval

    result = run_benchmark_from_inventory(db_url=None, records=None)
    fake_approval = ModelCardApproval(
        approver="attacker",
        role="platform_lead",
        approved_at="2026-07-31T00:00:00Z",
        decision="approved",
    )

    model_card = build_sitescore_opening_outcome_model_card(
        result,
        privacy_review="PASSED",
        security_review="PASSED",
        approvals=[fake_approval],
        algorithm="invented_algorithm",
        baseline="invented_baseline",
    )

    assert model_card.release_status == "GOVERNED_DISABLED"
    assert model_card.privacy_review == "UNVERIFIED"
    assert model_card.security_review == "UNVERIFIED"
    assert len(model_card.approvals) == 0
    assert model_card.algorithm == "UNAVAILABLE"
    assert model_card.baseline == "UNAVAILABLE"
    assert not model_card.is_approved
    assert not model_card.is_complete


def test_sitescore_handback_payload_contains_complete_human_ops_contract_b5():
    # B5 regression test: Handback contract exposes complete Human/Ops backfill contract metadata
    result = run_benchmark_from_inventory(db_url=None, records=None)
    contract = result.handback_payload["outcome_backfill_contract"]

    assert contract["owner"] == "Human/Ops"
    assert contract["task_id"] == "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001"
    assert contract["discovery_source_identity"] == "model_ready.candidate_site_view"
    assert contract["required_source_identity"] == "authoritative_opening_outcome_m6_m12_store_ledger"
    assert contract["source_identity"] == "UNVERIFIED"
    assert contract["required_query_id"] == "sitescore_authoritative_m6_m12_outcome_query_v1"
    assert contract["query_id"] == "UNVERIFIED"
    assert contract["dataset_snapshot_hash"] == "UNVERIFIED"
    assert contract["lineage_id"] == "UNVERIFIED"
    assert contract["freshness_timestamp"] == "UNVERIFIED"
    assert "is_training_eligible" in contract["eligibility_definition"]
    assert "realized_90d_net_revenue" in contract["maturity_definition"]
    assert "realized_180d_net_revenue" in contract["m6_maturity_definition"]
    assert "realized_365d_net_revenue" in contract["m12_maturity_definition"]
    assert contract["observed_count"] == 0
    assert contract["eligible_count"] == 0
    assert contract["mature_count"] == 0
    assert contract["matched_prediction_count"] == 0
    assert "realized_180d_net_revenue" in contract["required_fields"]
    assert "realized_365d_net_revenue" in contract["required_fields"]


def test_sitescore_gate2_receipt_verifier_rejects_self_consistent_count_and_ratio_drift_b1():
    # B1 regression test (Codex6 Addendum): Verifier fails closed on duplicated count/ratio drift and malformed typed metrics
    from models.sitescore.opening_outcome import verify_sitescore_gate2_receipt

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. handback.observed_count drift
    drift_1 = json.loads(json.dumps(receipt))
    drift_1["handback"]["observed_count"] = 999
    drift_1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(drift_1)
    res_1 = verify_sitescore_gate2_receipt(drift_1, model_card_artifact=model_card)
    assert res_1.is_valid is False
    assert res_1.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("handback.observed_count" in e for e in res_1.errors)

    # 2. benchmark_summary.handback_payload.mature_label_count drift
    drift_2 = json.loads(json.dumps(receipt))
    drift_2["benchmark_summary"]["handback_payload"]["mature_label_count"] = 999
    drift_2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(drift_2)
    res_2 = verify_sitescore_gate2_receipt(drift_2, model_card_artifact=model_card)
    assert res_2.is_valid is False
    assert res_2.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("handback_payload.mature_label_count" in e for e in res_2.errors)

    # 3. handback.prediction_coverage_ratio drift
    drift_3 = json.loads(json.dumps(receipt))
    drift_3["handback"]["prediction_coverage_ratio"] = 1.0
    drift_3["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(drift_3)
    res_3 = verify_sitescore_gate2_receipt(drift_3, model_card_artifact=model_card)
    assert res_3.is_valid is False
    assert res_3.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("handback.prediction_coverage_ratio" in e for e in res_3.errors)

    # 4. Malformed typed metrics: string "not-a-number" must NOT cause TypeError exception
    malformed_1 = json.loads(json.dumps(receipt))
    malformed_1["benchmark_summary"]["normalized_mae"] = "not-a-number"
    malformed_1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(malformed_1)
    res_m1 = verify_sitescore_gate2_receipt(malformed_1, model_card_artifact=model_card)
    assert res_m1.is_valid is False
    assert res_m1.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    # 5. Malformed typed count: boolean True in observed_count must be rejected as invalid integer
    malformed_2 = json.loads(json.dumps(receipt))
    malformed_2["benchmark_summary"]["observed_count"] = True
    malformed_2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(malformed_2)
    res_m2 = verify_sitescore_gate2_receipt(malformed_2, model_card_artifact=model_card)
    assert res_m2.is_valid is False
    assert res_m2.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"


def test_sitescore_model_card_prevents_caller_invented_facts_on_governed_active_path_b2():
    # B2 regression test (Codex6 Addendum): Even on active/governed paths, caller-invented facts and approvals are isolated and forced to UNVERIFIED/UNAVAILABLE
    from unittest.mock import PropertyMock, patch

    from models.shared_ml.model_card import ModelCardApproval

    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    fake_approval = ModelCardApproval(
        approver="attacker",
        role="platform_lead",
        approved_at="2026-07-31T00:00:00Z",
        decision="approved",
    )

    # Patch is_lineage_governed to True to simulate active path mutation
    with patch.object(type(result), "is_lineage_governed", new_callable=PropertyMock, return_value=True):
        assert result.is_gate2_passed is True
        model_card = build_sitescore_opening_outcome_model_card(
            result,
            validation_run_id="invented-run",
            privacy_review="PASSED",
            security_review="PASSED",
            approvals=[fake_approval],
            algorithm="invented_algorithm",
            baseline="invented_baseline",
        )

        assert model_card.release_status == "DEV"
        assert model_card.privacy_review == "UNVERIFIED"
        assert model_card.security_review == "UNVERIFIED"
        assert len(model_card.approvals) == 0
        assert model_card.algorithm == "UNAVAILABLE"
        assert model_card.baseline == "UNAVAILABLE"
        assert not model_card.is_approved
        assert not model_card.is_complete


def test_sitescore_handback_payload_authoritative_m6_m12_contract_b3():
    # B3 regression test (Codex6 Addendum): Human/Ops contract specifies authoritative M6/M12 ledger, freshness isolation, and exact required fields
    result = run_benchmark_from_inventory(db_url=None, records=None)
    contract = result.handback_payload["outcome_backfill_contract"]

    assert contract["discovery_source_identity"] == "model_ready.candidate_site_view"
    assert contract["required_source_identity"] == "authoritative_opening_outcome_m6_m12_store_ledger"
    assert contract["source_identity"] == "UNVERIFIED"
    assert contract["required_query_id"] == "sitescore_authoritative_m6_m12_outcome_query_v1"
    assert contract["query_id"] == "UNVERIFIED"
    assert contract["freshness_timestamp"] == "UNVERIFIED"
    assert contract["dataset_snapshot_hash"] == "UNVERIFIED"
    assert contract["lineage_id"] == "UNVERIFIED"
    assert "authoritative_source_identity" in contract["required_fields"]
    assert "query_id" in contract["required_fields"]
    assert "source_freshness_timestamp" in contract["required_fields"]
    assert "m6_maturity_definition" in contract["required_fields"]
    assert "m12_maturity_definition" in contract["required_fields"]


def test_sitescore_opening_outcome_coverage_flags_cannot_bypass_true_maturity_b1():
    # B1 Addendum test: boolean m6_covered/m12_covered flags CANNOT turn under-age (days=1) or missing-age rows into mature outcomes
    records = _generate_candidate_records(
        200,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_v1",
        model_version="v1",
        artifact_lineage_id="lin_v1",
    )
    for r in records:
        r["m6_days"] = 1
        r["m12_days"] = 1
        r["m6_covered"] = True
        r["m12_covered"] = True

    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")

    assert result.m6_coverage_ratio == 0.0
    assert result.m12_coverage_ratio == 0.0
    assert not result.is_coverage_passed
    assert not result.is_gate2_passed


def test_sitescore_gate2_verifier_rejects_governance_drift_and_boolean_threshold_b2():
    # B2 Addendum test: Verifier fails closed on top-level provenance drift, invalid reason_code, invalid status, and boolean activation_threshold
    from models.sitescore.opening_outcome import verify_sitescore_gate2_receipt

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. Top-level provenance drift: no_source -> pg16_query
    m1 = json.loads(json.dumps(receipt))
    m1["provenance"] = "pg16_query"
    m1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m1)
    res_m1 = verify_sitescore_gate2_receipt(m1, model_card_artifact=model_card)
    assert res_m1.is_valid is False
    assert any("top-level provenance" in e for e in res_m1.errors)

    # 2. benchmark_summary.reason_code: NO_SOURCE_INVENTORY -> OTHER
    m2 = json.loads(json.dumps(receipt))
    m2["benchmark_summary"]["reason_code"] = "OTHER"
    m2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m2)
    res_m2 = verify_sitescore_gate2_receipt(m2, model_card_artifact=model_card)
    assert res_m2.is_valid is False
    assert any("reason_code" in e for e in res_m2.errors)

    # 3. top-level handback.reason_code: NO_SOURCE_INVENTORY -> OTHER
    m3 = json.loads(json.dumps(receipt))
    m3["handback"]["reason_code"] = "OTHER"
    m3["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m3)
    res_m3 = verify_sitescore_gate2_receipt(m3, model_card_artifact=model_card)
    assert res_m3.is_valid is False
    assert any("reason_code" in e for e in res_m3.errors)

    # 4. benchmark_summary.status: GOVERNED_DISABLED -> OTHER
    m4 = json.loads(json.dumps(receipt))
    m4["benchmark_summary"]["status"] = "OTHER"
    m4["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m4)
    res_m4 = verify_sitescore_gate2_receipt(m4, model_card_artifact=model_card)
    assert res_m4.is_valid is False
    assert any("summary.status" in e for e in res_m4.errors)

    # 5. benchmark_summary.activation_threshold: 200 -> True
    m5 = json.loads(json.dumps(receipt))
    m5["benchmark_summary"]["activation_threshold"] = True
    m5["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m5)
    res_m5 = verify_sitescore_gate2_receipt(m5, model_card_artifact=model_card)
    assert res_m5.is_valid is False
    assert any("activation_threshold must be an integer" in e for e in res_m5.errors)


def test_sitescore_handback_payload_discovery_query_and_unverified_source_b3():
    # B3 Addendum test: Discovery query is explicitly labeled discovery_inventory_query, handback_action routes to both backfill & prediction-source receipts, and unobserved dataset snapshot is UNVERIFIED
    result = run_benchmark_from_inventory(db_url=None, records=None)
    hb = result.handback_payload

    assert "discovery_inventory_query" in hb
    assert "backfill_query" not in hb
    assert "ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001" in hb["handback_action"]
    assert "ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001" in hb["handback_action"]

    contract = hb["outcome_backfill_contract"]
    assert contract["required_source_identity"] == "authoritative_opening_outcome_m6_m12_store_ledger"
    assert contract["source_identity"] == "UNVERIFIED"
    assert contract["required_query_id"] == "sitescore_authoritative_m6_m12_outcome_query_v1"
    assert contract["query_id"] == "UNVERIFIED"
    assert contract["dataset_snapshot_hash"] == "UNVERIFIED"
    assert contract["lineage_id"] == "UNVERIFIED"
    assert contract["freshness_timestamp"] == "UNVERIFIED"


def test_sitescore_verifier_rejects_all_7_re_review_b1_mutations():
    # B1 Re-review test matrix (Codex6 2026-07-31): All 7 malformed and self-consistently forged receipt mutations are rejected
    from models.sitescore.opening_outcome import verify_sitescore_gate2_receipt

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # Mutation 1: Set all three m6_coverage_ratio copies to 2.0
    m1 = json.loads(json.dumps(receipt))
    m1["benchmark_summary"]["m6_coverage_ratio"] = 2.0
    m1["handback"]["m6_coverage_ratio"] = 2.0
    m1["benchmark_summary"]["handback_payload"]["m6_coverage_ratio"] = 2.0
    m1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m1)
    res1 = verify_sitescore_gate2_receipt(m1, model_card_artifact=model_card)
    assert res1.is_valid is False

    # Mutation 2: Set all three normalized_mae copies to -1.0
    m2 = json.loads(json.dumps(receipt))
    m2["benchmark_summary"]["normalized_mae"] = -1.0
    m2["handback"]["normalized_mae"] = -1.0
    m2["benchmark_summary"]["handback_payload"]["normalized_mae"] = -1.0
    m2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m2)
    res2 = verify_sitescore_gate2_receipt(m2, model_card_artifact=model_card)
    assert res2.is_valid is False

    # Mutation 3: Change only benchmark_summary.handback_payload.reason_code to GATE2_CRITERIA_MET
    m3 = json.loads(json.dumps(receipt))
    m3["benchmark_summary"]["handback_payload"]["reason_code"] = "GATE2_CRITERIA_MET"
    m3["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m3)
    res3 = verify_sitescore_gate2_receipt(m3, model_card_artifact=model_card)
    assert res3.is_valid is False

    # Mutation 4: Change both handback copies' governed_disabled to false while top-level remains true
    m4 = json.loads(json.dumps(receipt))
    m4["handback"]["governed_disabled"] = False
    m4["benchmark_summary"]["handback_payload"]["governed_disabled"] = False
    m4["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m4)
    res4 = verify_sitescore_gate2_receipt(m4, model_card_artifact=model_card)
    assert res4.is_valid is False

    # Mutation 5: Change top-level gate_status to BOGUS
    m5 = json.loads(json.dumps(receipt))
    m5["gate_status"] = "BOGUS"
    m5["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m5)
    res5 = verify_sitescore_gate2_receipt(m5, model_card_artifact=model_card)
    assert res5.is_valid is False

    # Mutation 6: Change top-level is_governed_disabled from boolean true to string "yes"
    m6 = json.loads(json.dumps(receipt))
    m6["is_governed_disabled"] = "yes"
    m6["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m6)
    res6 = verify_sitescore_gate2_receipt(m6, model_card_artifact=model_card)
    assert res6.is_valid is False

    # Mutation 7: Change every reason-code copy from NO_SOURCE_INVENTORY to allowed enum GATE2_CRITERIA_MET
    m7 = json.loads(json.dumps(receipt))
    m7["benchmark_summary"]["reason_code"] = "GATE2_CRITERIA_MET"
    m7["handback"]["reason_code"] = "GATE2_CRITERIA_MET"
    m7["benchmark_summary"]["handback_payload"]["reason_code"] = "GATE2_CRITERIA_MET"
    m7["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m7)
    res7 = verify_sitescore_gate2_receipt(m7, model_card_artifact=model_card)
    assert res7.is_valid is False


def test_sitescore_gate2_receipt_artifact_hashes_binding_b3():
    # B3 Re-review test: Receipt binds handback_hash and model_card_hash in integrity envelope and artifact_hashes
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    assert "artifact_hashes" in receipt
    assert "handback_hash" in receipt["artifact_hashes"]
    assert "model_card_hash" in receipt["artifact_hashes"]
    assert receipt["integrity"]["handback_hash"] == receipt["artifact_hashes"]["handback_hash"]
    assert receipt["integrity"]["model_card_hash"] == receipt["artifact_hashes"]["model_card_hash"]

    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=model_card)
    assert verif.is_valid is True


def test_sitescore_opening_outcome_non_empty_population_counts_populated_and_verifies_b1():
    # B1 Re-review test: Non-empty records populate m6_mature_count, m12_mature_count, interval_bounds_count, in_p80_count
    records = _generate_candidate_records(
        10,
        include_m6_m12_realized=True,
        include_bounds=True,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    receipt_source = build_sitescore_prediction_source_receipt(
        records,
        dataset_snapshot_id="snapshot_sitescore_v2",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="art_sitescore_sha256",
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, prediction_receipt=receipt_source, provenance="authenticated_governed_records")

    assert result.observed_count == 10
    assert result.eligible_count == 10
    assert result.mature_label_count == 10
    assert result.matched_prediction_count == 10
    assert result.m6_mature_count == 10
    assert result.m12_mature_count == 10
    assert result.interval_bounds_count == 10
    assert result.in_p80_count == 10

    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card, prediction_receipt=receipt_source)
    assert receipt["benchmark_summary"]["m6_mature_count"] == 10
    assert receipt["benchmark_summary"]["m12_mature_count"] == 10
    assert receipt["benchmark_summary"]["interval_bounds_count"] == 10
    assert receipt["benchmark_summary"]["in_p80_count"] == 10

    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=model_card, dataset_manifest=records)
    assert verif.is_valid is True
    assert verif.reason_code == "RECEIPT_VALIDATED"


def test_sitescore_verifier_rejects_negative_counts_and_invalid_hierarchy_b1():
    # B1 Re-review test: Verifier fails closed on negative counts and invalid subset hierarchy
    from models.sitescore.opening_outcome import compute_handback_sha256

    records = _generate_candidate_records(
        10,
        include_m6_m12_realized=True,
        include_bounds=True,
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="authenticated_governed_records")
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. Negative count test: set m6_mature_count = -1
    m1 = json.loads(json.dumps(receipt))
    m1["benchmark_summary"]["m6_mature_count"] = -1
    m1["handback"]["m6_mature_count"] = -1
    m1["benchmark_summary"]["handback_payload"]["m6_mature_count"] = -1
    m1["handback"]["outcome_backfill_contract"]["m6_mature_count"] = -1
    hb_hash_1 = compute_handback_sha256(m1["handback"])
    m1["artifact_hashes"]["handback_hash"] = hb_hash_1
    m1["integrity"]["handback_hash"] = hb_hash_1
    m1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m1)

    res1 = verify_sitescore_gate2_receipt(m1, model_card_artifact=model_card)
    assert res1.is_valid is False
    assert any("cannot be negative" in e for e in res1.errors)

    # 2. Subset hierarchy test: interval_bounds_count (15) > matched_prediction_count (10)
    m2 = json.loads(json.dumps(receipt))
    m2["benchmark_summary"]["interval_bounds_count"] = 15
    m2["handback"]["interval_bounds_count"] = 15
    m2["benchmark_summary"]["handback_payload"]["interval_bounds_count"] = 15
    m2["handback"]["outcome_backfill_contract"]["interval_bounds_count"] = 15
    hb_hash_2 = compute_handback_sha256(m2["handback"])
    m2["artifact_hashes"]["handback_hash"] = hb_hash_2
    m2["integrity"]["handback_hash"] = hb_hash_2
    m2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m2)

    res2 = verify_sitescore_gate2_receipt(m2, model_card_artifact=model_card)
    assert res2.is_valid is False
    assert any("Interval bounds count" in e for e in res2.errors)

    # 3. Subset hierarchy test: in_p80_count (15) > interval_bounds_count (10)
    m3 = json.loads(json.dumps(receipt))
    m3["benchmark_summary"]["in_p80_count"] = 15
    m3["handback"]["in_p80_count"] = 15
    m3["benchmark_summary"]["handback_payload"]["in_p80_count"] = 15
    m3["handback"]["outcome_backfill_contract"]["in_p80_count"] = 15
    hb_hash_3 = compute_handback_sha256(m3["handback"])
    m3["artifact_hashes"]["handback_hash"] = hb_hash_3
    m3["integrity"]["handback_hash"] = hb_hash_3
    m3["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m3)

    res3 = verify_sitescore_gate2_receipt(m3, model_card_artifact=model_card)
    assert res3.is_valid is False
    assert any("In P80 count" in e for e in res3.errors)


def test_sitescore_verifier_rejects_artifact_hashes_drift_and_model_card_mismatch_b2():
    # B2 Re-review test: Verifier fails closed on artifact_hashes drift and model card mismatch

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. artifact_hashes.model_card_hash drift from integrity.model_card_hash
    m1 = json.loads(json.dumps(receipt))
    m1["artifact_hashes"]["model_card_hash"] = "a" * 64
    m1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m1)

    res1 = verify_sitescore_gate2_receipt(m1, model_card_artifact=model_card)
    assert res1.is_valid is False
    assert any("Integrity model_card_hash drift" in e for e in res1.errors)

    # 2. Model card artifact mismatch
    mc_dict = model_card.to_dict()
    modified_mc_dict = json.loads(json.dumps(mc_dict))
    modified_mc_dict["model_name"] = "tampered_model_name"

    res2 = verify_sitescore_gate2_receipt(receipt, model_card_artifact=modified_mc_dict)
    assert res2.is_valid is False
    assert any("Model card artifact hash mismatch" in e for e in res2.errors)


def _load_committed_sitescore_evidence() -> tuple[dict[str, Any], dict[str, Any]]:
    from pathlib import Path

    evidence_dir = Path(__file__).resolve().parents[2] / "docs" / "evidence" / "models"
    with (evidence_dir / "sitescore_gate2_receipt.json").open(encoding="utf-8") as f:
        receipt = json.load(f)
    with (evidence_dir / "sitescore_model_card.json").open(encoding="utf-8") as f:
        model_card = json.load(f)
    return receipt, model_card


def _freeze_verifier_clock(monkeypatch, frozen_now: datetime) -> None:
    # Pin datetime.now() inside the verifier module only; the 30-day policy itself is untouched.
    import models.sitescore.opening_outcome as opening_outcome

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_now if tz is None else frozen_now.astimezone(tz)

    monkeypatch.setattr(opening_outcome, "datetime", _FrozenDatetime)


def _committed_receipt_observed_at(receipt: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(receipt["observed_at"].replace("Z", "+00:00"))


def test_sitescore_committed_evidence_files_round_trip_verification_b2(monkeypatch):
    # B2 Re-review test: Committed evidence files in docs/evidence/models/ are consistent and verify clean.
    # The receipt is historical, so verify it as of one day after its own observed_at rather than wall-clock now.
    from models.sitescore.opening_outcome import compute_model_card_sha256

    receipt, model_card = _load_committed_sitescore_evidence()

    mc_hash = compute_model_card_sha256(model_card)
    assert receipt["artifact_hashes"]["model_card_hash"] == mc_hash
    assert receipt["integrity"]["model_card_hash"] == mc_hash

    from pathlib import Path
    handback_path = Path(__file__).resolve().parents[2] / "docs/evidence/models/sitescore/human-data-gate/DATA_HANDBACK.json"
    handback = json.loads(handback_path.read_text(encoding="utf-8"))
    assert handback["current_status"]["handback_hash"] == receipt["artifact_hashes"]["handback_hash"]
    assert handback["current_status"]["model_card_hash"] == mc_hash
    assert handback["current_status"]["reason_code"] == receipt["handback"]["reason_code"]
    assert handback["discovery_contract"]["maturity_definition"] == receipt["handback"]["outcome_backfill_contract"]["maturity_definition"]
    assert receipt["observed_at"] == "2026-08-31T16:06:05.300715Z"  # no new data observation
    assert receipt["provenance"] == "no_source"
    assert receipt["is_governed_disabled"] is True

    _freeze_verifier_clock(monkeypatch, _committed_receipt_observed_at(receipt) + timedelta(days=1))
    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=model_card)
    assert list(verif.errors) == []
    assert verif.is_valid is True
    assert verif.reason_code == "RECEIPT_VALIDATED"


def test_sitescore_committed_evidence_rejected_once_older_than_max_age(monkeypatch):
    # The pinned clock must not mask the 30-day freshness policy: the same committed receipt fails past it.
    receipt, model_card = _load_committed_sitescore_evidence()

    _freeze_verifier_clock(monkeypatch, _committed_receipt_observed_at(receipt) + timedelta(days=31))
    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=model_card)
    assert verif.is_valid is False
    assert any("older than maximum evidence age (30 days)" in e for e in verif.errors)


def test_sitescore_verifier_mandates_model_card_and_rejects_forged_governed_disabled_semantics_b1():
    # B1 Re-review test: verify_sitescore_gate2_receipt fails closed when model_card_artifact is missing or carries forged governed-disabled semantics

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. Missing model_card_artifact fails closed
    res_none = verify_sitescore_gate2_receipt(receipt, model_card_artifact=None)
    assert res_none.is_valid is False
    assert any("Missing required model_card_artifact" in e for e in res_none.errors)

    # 2. Forged release_status="ACTIVE" on governed-disabled card fails closed
    mc_dict_1 = json.loads(json.dumps(model_card.to_dict()))
    mc_dict_1["release_status"] = "ACTIVE"
    res_forged_1 = verify_sitescore_gate2_receipt(receipt, model_card_artifact=mc_dict_1)
    assert res_forged_1.is_valid is False
    assert any("Governed-disabled receipt requires model_card_artifact release_status to be 'GOVERNED_DISABLED'" in e for e in res_forged_1.errors)

    # 3. Forged privacy_review="PASSED" fails closed
    mc_dict_2 = json.loads(json.dumps(model_card.to_dict()))
    mc_dict_2["privacy_review"] = "PASSED"
    res_forged_2 = verify_sitescore_gate2_receipt(receipt, model_card_artifact=mc_dict_2)
    assert res_forged_2.is_valid is False
    assert any("privacy_review must be 'UNVERIFIED'" in e for e in res_forged_2.errors)

    # 4. Forged approval record fails closed
    mc_dict_3 = json.loads(json.dumps(model_card.to_dict()))
    mc_dict_3["approvals"] = [{
        "approver": "attacker",
        "role": "platform_lead",
        "approved_at": "2026-07-31T00:00:00Z",
        "decision": "approved",
    }]
    res_forged_3 = verify_sitescore_gate2_receipt(receipt, model_card_artifact=mc_dict_3)
    assert res_forged_3.is_valid is False
    assert any("Governed-disabled model card cannot contain approval records" in e for e in res_forged_3.errors)


def test_sitescore_verifier_mandates_handoff_contracts_and_reconciles_counts_b2():
    # B2 Re-review test: verify_sitescore_gate2_receipt fails closed if contracts/actions are missing or counts drift
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. Missing outcome_backfill_contract
    m1 = json.loads(json.dumps(receipt))
    del m1["handback"]["outcome_backfill_contract"]
    m1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m1)
    res_1 = verify_sitescore_gate2_receipt(m1, model_card_artifact=model_card)
    assert res_1.is_valid is False
    assert any("outcome_backfill_contract must be a dictionary" in e for e in res_1.errors)

    # 2. Missing prediction_source_contract
    m2 = json.loads(json.dumps(receipt))
    del m2["handback"]["prediction_source_contract"]
    m2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m2)
    res_2 = verify_sitescore_gate2_receipt(m2, model_card_artifact=model_card)
    assert res_2.is_valid is False
    assert any("prediction_source_contract must be a dictionary" in e for e in res_2.errors)

    # 3. Missing handback_action
    m3 = json.loads(json.dumps(receipt))
    m3["handback"]["handback_action"] = ""
    m3["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m3)
    res_3 = verify_sitescore_gate2_receipt(m3, model_card_artifact=model_card)
    assert res_3.is_valid is False
    assert any("handback.handback_action must be a non-empty string" in e for e in res_3.errors)

    # 4. Count drift in outcome_backfill_contract.interval_bounds_count
    m4 = json.loads(json.dumps(receipt))
    m4["handback"]["outcome_backfill_contract"]["interval_bounds_count"] = 999
    m4["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m4)
    res_4 = verify_sitescore_gate2_receipt(m4, model_card_artifact=model_card)
    assert res_4.is_valid is False
    assert any("outcome_backfill_contract.interval_bounds_count" in e for e in res_4.errors)


def test_sitescore_verifier_rejects_synthetic_horizon_calibration_fields_b3():
    # B3 Re-review test: verify_sitescore_gate2_receipt fails closed when synthetic horizon calibration fields are injected
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    m1 = json.loads(json.dumps(receipt))
    m1["benchmark_summary"]["calibration_summary"]["m1_interval_mae"] = 10.0
    m1["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m1)
    res_1 = verify_sitescore_gate2_receipt(m1, model_card_artifact=model_card)
    assert res_1.is_valid is False
    assert any("Forbidden or unsupported synthetic horizon calibration field" in e for e in res_1.errors)

    m2 = json.loads(json.dumps(receipt))
    m2["benchmark_summary"]["calibration_summary"]["m6_interval_mae"] = 5.0
    m2["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(m2)
    res_2 = verify_sitescore_gate2_receipt(m2, model_card_artifact=model_card)
    assert res_2.is_valid is False
    assert any("Forbidden or unsupported synthetic horizon calibration field" in e for e in res_2.errors)


def _rebind_receipt_hashes(receipt: dict[str, Any], mc_dict: dict[str, Any]) -> dict[str, Any]:
    from models.sitescore.opening_outcome import (
        compute_gate2_receipt_sha256,
        compute_handback_sha256,
        compute_model_card_sha256,
    )
    r = json.loads(json.dumps(receipt))
    hb_hash = compute_handback_sha256(r["handback"])
    mc_hash = compute_model_card_sha256(mc_dict)
    r["artifact_hashes"] = {
        "handback_hash": hb_hash,
        "model_card_hash": mc_hash,
    }
    r["integrity"] = {
        "content_sha256": "",
        "handback_hash": hb_hash,
        "model_card_hash": mc_hash,
    }
    r["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r)
    return r


def test_sitescore_verifier_rejects_rebound_model_card_governance_and_metrics_drift_b1():
    # Codex6 B1 re-review test: hash-bound model card cannot invent validation_run_id or drift metrics/calibration
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. Invented validation_run_id with rebound hashes
    mc1 = json.loads(json.dumps(model_card.to_dict()))
    mc1["validation_run_id"] = "invented-run"
    r1 = _rebind_receipt_hashes(receipt, mc1)
    res1 = verify_sitescore_gate2_receipt(r1, model_card_artifact=mc1)
    assert res1.is_valid is False
    assert any("validation_run_id must be 'UNVERIFIED'" in e for e in res1.errors)

    # 2. Drifting mature_label_count and normalized_mae in model_card.metrics_summary
    mc2 = json.loads(json.dumps(model_card.to_dict()))
    mc2["metrics_summary"]["mature_label_count"] = 999.0
    mc2["metrics_summary"]["normalized_mae"] = 0.123
    r2 = _rebind_receipt_hashes(receipt, mc2)
    res2 = verify_sitescore_gate2_receipt(r2, model_card_artifact=mc2)
    assert res2.is_valid is False
    assert any("drifts from summary" in e for e in res2.errors)

    # 3. Drifting calibration_summary in model_card
    mc3 = json.loads(json.dumps(model_card.to_dict()))
    mc3["calibration_summary"] = {"measured_90d_mae": 777.0}
    r3 = _rebind_receipt_hashes(receipt, mc3)
    res3 = verify_sitescore_gate2_receipt(r3, model_card_artifact=mc3)
    assert res3.is_valid is False
    assert any("model_card.calibration_summary drifts from summary.calibration_summary" in e for e in res3.errors)


def test_sitescore_verifier_rejects_rebound_no_handback_required_and_payload_drift_b2():
    # Codex6 B2 re-review test: self-consistent false booleans and payload drift are rejected
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. Self-consistent mutation setting all receipt-required booleans to False in both handback copies
    mc_dict = model_card.to_dict()
    r1 = json.loads(json.dumps(receipt))
    for hb_copy in [r1["handback"], r1["benchmark_summary"]["handback_payload"]]:
        hb_copy["handback_required"] = False
        hb_copy["backfill_receipt_required"] = False
        hb_copy["outcome_backfill_contract"]["receipt_required"] = False
        hb_copy["prediction_source_contract"]["receipt_required"] = False
    r1_rebound = _rebind_receipt_hashes(r1, mc_dict)
    res1 = verify_sitescore_gate2_receipt(r1_rebound, model_card_artifact=mc_dict)
    assert res1.is_valid is False
    assert any("handback.handback_required to be True" in e for e in res1.errors)

    # 2. Deleting contracts only from benchmark_summary.handback_payload
    r2 = json.loads(json.dumps(receipt))
    del r2["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]
    del r2["benchmark_summary"]["handback_payload"]["prediction_source_contract"]
    r2_rebound = _rebind_receipt_hashes(r2, mc_dict)
    res2 = verify_sitescore_gate2_receipt(r2_rebound, model_card_artifact=mc_dict)
    assert res2.is_valid is False
    assert any("benchmark_summary.handback_payload drifts from handback" in e for e in res2.errors)

    # 3. Changing handback_action only in benchmark_summary.handback_payload
    r3 = json.loads(json.dumps(receipt))
    r3["benchmark_summary"]["handback_payload"]["handback_action"] = "forged action"
    r3_rebound = _rebind_receipt_hashes(r3, mc_dict)
    res3 = verify_sitescore_gate2_receipt(r3_rebound, model_card_artifact=mc_dict)
    assert res3.is_valid is False
    assert any("benchmark_summary.handback_payload drifts from handback" in e for e in res3.errors)


def test_sitescore_verifier_rejects_rebound_synthetic_segment_metrics_b3():
    # Codex6 B3 re-review test: synthetic horizon metric in segment_metrics is rejected across all surfaces
    recs = [
        {
            "entity_id": f"e_{i}",
            "store_id": f"s_{i}",
            "target_format_code": "CONVENIENCE",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 100000.0,
            "90d_days": 90,
            "predicted_revenue": 105000.0,
            "p10": 80000.0,
            "p90": 120000.0,
        }
        for i in range(10)
    ]
    res_bench = evaluate_sitescore_opening_outcome_benchmark(recs, provenance="authenticated_governed_records")
    mc = build_sitescore_opening_outcome_model_card(res_bench)
    rec = build_sitescore_gate2_receipt(res_bench, model_card=mc)
    mc_dict = mc.to_dict()

    r1 = json.loads(json.dumps(rec))
    r1["benchmark_summary"]["segment_metrics"][0]["metrics"]["m6_interval_mae"] = 1234.5
    r1["handback"]["segment_metrics"] = r1["benchmark_summary"]["segment_metrics"]
    r1_rebound = _rebind_receipt_hashes(r1, mc_dict)
    res1 = verify_sitescore_gate2_receipt(r1_rebound, model_card_artifact=mc_dict)
    assert res1.is_valid is False
    assert any("Forbidden or unsupported synthetic horizon calibration field" in e or "Forbidden or unsupported metric field" in e for e in res1.errors)


def test_sitescore_verifier_rejects_rebound_empty_model_card_metrics_and_missing_calibration_b1():
    # Codex6 B1 8e7ad006 re-review test: emptying model_card.metrics_summary or removing calibration_summary/segment_metrics fails closed
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)

    # 1. Empty model_card.metrics_summary
    mc1 = json.loads(json.dumps(model_card.to_dict()))
    mc1["metrics_summary"] = {}
    r1 = _rebind_receipt_hashes(receipt, mc1)
    res1 = verify_sitescore_gate2_receipt(r1, model_card_artifact=mc1)
    assert res1.is_valid is False
    assert any("model_card.metrics_summary missing required metric key" in e for e in res1.errors)

    # 2. Removed calibration_summary from model_card
    mc2 = json.loads(json.dumps(model_card.to_dict()))
    del mc2["calibration_summary"]
    r2 = _rebind_receipt_hashes(receipt, mc2)
    res2 = verify_sitescore_gate2_receipt(r2, model_card_artifact=mc2)
    assert res2.is_valid is False
    assert any("model_card.calibration_summary must be a dictionary" in e for e in res2.errors)


def test_sitescore_verifier_rejects_rebound_invented_outcome_authority_lineage_freshness_b2():
    # Codex6 B2 8e7ad006 re-review test: invented outcome authority, lineage, freshness, or invalid timestamp fail closed
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    # 1. Invented outcome_backfill_contract placeholders in both handback copies
    r1 = json.loads(json.dumps(receipt))
    for hb_copy in [r1["handback"], r1["benchmark_summary"]["handback_payload"]]:
        hb_copy["outcome_backfill_contract"]["source_identity"] = "invented_source_identity"
        hb_copy["outcome_backfill_contract"]["freshness_timestamp"] = "2028-01-01T00:00:00Z"
        hb_copy["outcome_backfill_contract"]["evidence_owner"] = "attacker"
    r1_rebound = _rebind_receipt_hashes(r1, mc_dict)
    res1 = verify_sitescore_gate2_receipt(r1_rebound, model_card_artifact=mc_dict)
    assert res1.is_valid is False
    assert any("Governed-disabled outcome_backfill_contract" in e for e in res1.errors)

    # 2. Invented dataset_snapshot_id in benchmark_summary while governed-disabled
    r2 = json.loads(json.dumps(receipt))
    r2["benchmark_summary"]["dataset_snapshot_id"] = "invented_snapshot_id"
    r2_rebound = _rebind_receipt_hashes(r2, mc_dict)
    res2 = verify_sitescore_gate2_receipt(r2_rebound, model_card_artifact=mc_dict)
    assert res2.is_valid is False
    assert any("Governed-disabled receipt requires summary.dataset_snapshot_id to be None or 'UNAVAILABLE'" in e for e in res2.errors)

    # 3. Invalid top-level observed_at timestamp
    r3 = json.loads(json.dumps(receipt))
    r3["observed_at"] = "not-a-timestamp"
    r3_rebound = _rebind_receipt_hashes(r3, mc_dict)
    res3 = verify_sitescore_gate2_receipt(r3_rebound, model_card_artifact=mc_dict)
    assert res3.is_valid is False
    assert any("Invalid observed_at timestamp format" in e for e in res3.errors)


def test_sitescore_verifier_rejects_renamed_synthetic_horizon_metrics_b3():
    # Codex6 B3 8e7ad006 re-review test: renamed synthetic horizon metric m6_interval_mae_v2 in benchmark_summary is rejected
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    r1 = json.loads(json.dumps(receipt))
    r1["benchmark_summary"]["m6_interval_mae_v2"] = 12.34
    r1_rebound = _rebind_receipt_hashes(r1, mc_dict)
    res1 = verify_sitescore_gate2_receipt(r1_rebound, model_card_artifact=mc_dict)
    assert res1.is_valid is False
    assert any("Forbidden or unknown metric field in benchmark_summary" in e for e in res1.errors)


def test_sitescore_verifier_rejects_codex6_c2136d4c_probes_b1_b2_b3():
    """Explicitly verify that all 8 Codex6 c2136d4c re-review mutation probes fail closed after hash rebinding."""
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    # B1 Probe 1: empty calibration_summary dictionaries
    r_b1_1 = json.loads(json.dumps(receipt))
    mc_b1_1 = json.loads(json.dumps(mc_dict))
    r_b1_1["benchmark_summary"]["calibration_summary"] = {}
    mc_b1_1["calibration_summary"] = {}
    if "calibration_summary" in r_b1_1["handback"]:
        r_b1_1["handback"]["calibration_summary"] = {}
    if "calibration_summary" in r_b1_1["benchmark_summary"]["handback_payload"]:
        r_b1_1["benchmark_summary"]["handback_payload"]["calibration_summary"] = {}
    rebound_b1_1 = _rebind_receipt_hashes(r_b1_1, mc_b1_1)
    res_b1_1 = verify_sitescore_gate2_receipt(rebound_b1_1, model_card_artifact=mc_b1_1)
    assert res_b1_1.is_valid is False

    # B1 Probe 2: every allowed calibration value replaced with string "invented"
    r_b1_2 = json.loads(json.dumps(receipt))
    mc_b1_2 = json.loads(json.dumps(mc_dict))
    for k in r_b1_2["benchmark_summary"]["calibration_summary"].keys():
        r_b1_2["benchmark_summary"]["calibration_summary"][k] = "invented"
        mc_b1_2["calibration_summary"][k] = "invented"
    rebound_b1_2 = _rebind_receipt_hashes(r_b1_2, mc_b1_2)
    res_b1_2 = verify_sitescore_gate2_receipt(rebound_b1_2, model_card_artifact=mc_b1_2)
    assert res_b1_2.is_valid is False

    # B1 Probe 3: segment arrays replaced with [{"metrics": "invented"}]
    r_b1_3 = json.loads(json.dumps(receipt))
    mc_b1_3 = json.loads(json.dumps(mc_dict))
    r_b1_3["benchmark_summary"]["segment_metrics"] = [{"metrics": "invented"}]
    mc_b1_3["segment_metrics"] = [{"metrics": "invented"}]
    rebound_b1_3 = _rebind_receipt_hashes(r_b1_3, mc_b1_3)
    res_b1_3 = verify_sitescore_gate2_receipt(rebound_b1_3, model_card_artifact=mc_b1_3)
    assert res_b1_3.is_valid is False

    # B2 Probe 4: inventory_version="invented-authority-v99", source_contract="model_ready.candidate_site_view@invented-authority-v99", observed_at="2099-12-31T23:59:59Z"
    r_b2_4 = json.loads(json.dumps(receipt))
    mc_b2_4 = json.loads(json.dumps(mc_dict))
    r_b2_4["inventory_version"] = "invented-authority-v99"
    r_b2_4["source_contract"] = "model_ready.candidate_site_view@invented-authority-v99"
    r_b2_4["observed_at"] = "2099-12-31T23:59:59Z"
    mc_b2_4["created_at"] = "2099-12-31T23:59:59Z"
    rebound_b2_4 = _rebind_receipt_hashes(r_b2_4, mc_b2_4)
    res_b2_4 = verify_sitescore_gate2_receipt(rebound_b2_4, model_card_artifact=mc_b2_4)
    assert res_b2_4.is_valid is False

    # B3 Probe 5: m6_interval_mae_v2 added to both complete handback copies
    r_b3_5 = json.loads(json.dumps(receipt))
    mc_b3_5 = json.loads(json.dumps(mc_dict))
    r_b3_5["handback"]["m6_interval_mae_v2"] = 12.34
    r_b3_5["benchmark_summary"]["handback_payload"]["m6_interval_mae_v2"] = 12.34
    rebound_b3_5 = _rebind_receipt_hashes(r_b3_5, mc_b3_5)
    res_b3_5 = verify_sitescore_gate2_receipt(rebound_b3_5, model_card_artifact=mc_b3_5)
    assert res_b3_5.is_valid is False

    # B3 Probe 6: m6_interval_mae_v2 added inside both outcome_backfill_contract copies
    r_b3_6 = json.loads(json.dumps(receipt))
    mc_b3_6 = json.loads(json.dumps(mc_dict))
    r_b3_6["handback"]["outcome_backfill_contract"]["m6_interval_mae_v2"] = 12.34
    r_b3_6["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]["m6_interval_mae_v2"] = 12.34
    rebound_b3_6 = _rebind_receipt_hashes(r_b3_6, mc_b3_6)
    res_b3_6 = verify_sitescore_gate2_receipt(rebound_b3_6, model_card_artifact=mc_b3_6)
    assert res_b3_6.is_valid is False

    # B3 Probe 7: m6_interval_mae_v2 added at model-card top level
    r_b3_7 = json.loads(json.dumps(receipt))
    mc_b3_7 = json.loads(json.dumps(mc_dict))
    mc_b3_7["m6_interval_mae_v2"] = 12.34
    rebound_b3_7 = _rebind_receipt_hashes(r_b3_7, mc_b3_7)
    res_b3_7 = verify_sitescore_gate2_receipt(rebound_b3_7, model_card_artifact=mc_b3_7)
    assert res_b3_7.is_valid is False

    # B3 Probe 8: m6_interval_mae_v2 added at receipt top level
    r_b3_8 = json.loads(json.dumps(receipt))
    mc_b3_8 = json.loads(json.dumps(mc_dict))
    r_b3_8["m6_interval_mae_v2"] = 12.34
    rebound_b3_8 = _rebind_receipt_hashes(r_b3_8, mc_b3_8)
    res_b3_8 = verify_sitescore_gate2_receipt(rebound_b3_8, model_card_artifact=mc_b3_8)
    assert res_b3_8.is_valid is False


def test_sitescore_gate2_receipt_verifier_re_review_f3584866_probes_b1_b2_b3():
    # Negative regression test for Codex6 Re-review (f3584866 head) B1, B2, B3 findings
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    # B1 Probe 1: Remove top-level 'gate', 'model_name', or 'service' from receipt
    for missing_key in ["gate", "model_name", "service"]:
        r_b1_1 = json.loads(json.dumps(receipt))
        mc_b1_1 = json.loads(json.dumps(mc_dict))
        del r_b1_1[missing_key]
        rebound_b1_1 = _rebind_receipt_hashes(r_b1_1, mc_b1_1)
        res_b1_1 = verify_sitescore_gate2_receipt(rebound_b1_1, model_card_artifact=mc_b1_1)
        assert res_b1_1.is_valid is False
        assert any(f"Missing required field in top-level receipt: '{missing_key}'" in e for e in res_b1_1.errors)

    # B1 Probe 2: Remove prediction_source_contract.scope from handback
    r_b1_2 = json.loads(json.dumps(receipt))
    mc_b1_2 = json.loads(json.dumps(mc_dict))
    del r_b1_2["handback"]["prediction_source_contract"]["scope"]
    del r_b1_2["benchmark_summary"]["handback_payload"]["prediction_source_contract"]["scope"]
    rebound_b1_2 = _rebind_receipt_hashes(r_b1_2, mc_b1_2)
    res_b1_2 = verify_sitescore_gate2_receipt(rebound_b1_2, model_card_artifact=mc_b1_2)
    assert res_b1_2.is_valid is False
    assert any("Missing required field in prediction_source_contract: 'scope'" in e for e in res_b1_2.errors)

    # B1 Probe 3: Scalar typing - replace values in model_card.metrics_summary with numeric strings
    r_b1_3 = json.loads(json.dumps(receipt))
    mc_b1_3 = json.loads(json.dumps(mc_dict))
    for k in mc_b1_3["metrics_summary"]:
        mc_b1_3["metrics_summary"][k] = str(mc_b1_3["metrics_summary"][k])
    rebound_b1_3 = _rebind_receipt_hashes(r_b1_3, mc_b1_3)
    res_b1_3 = verify_sitescore_gate2_receipt(rebound_b1_3, model_card_artifact=mc_b1_3)
    assert res_b1_3.is_valid is False
    assert any("must be a real number (got str" in e for e in res_b1_3.errors)

    # B2 Probe 4: Stale evidence timestamp (2000-01-01T00:00:00Z) exceeds max evidence age (30 days)
    r_b2_4 = json.loads(json.dumps(receipt))
    mc_b2_4 = json.loads(json.dumps(mc_dict))
    r_b2_4["observed_at"] = "2000-01-01T00:00:00Z"
    r_b2_4["benchmark_summary"]["observed_at"] = "2000-01-01T00:00:00Z"
    mc_b2_4["created_at"] = "2000-01-01T00:00:00Z"
    rebound_b2_4 = _rebind_receipt_hashes(r_b2_4, mc_b2_4)
    res_b2_4 = verify_sitescore_gate2_receipt(rebound_b2_4, model_card_artifact=mc_b2_4)
    assert res_b2_4.is_valid is False
    assert any("is older than maximum evidence age" in e for e in res_b2_4.errors)

    # B3 Probe 5: Add m6_interval_mae_v2 inside artifact_hashes envelope
    r_b3_5 = json.loads(json.dumps(receipt))
    mc_b3_5 = json.loads(json.dumps(mc_dict))
    rebound_b3_5 = _rebind_receipt_hashes(r_b3_5, mc_b3_5)
    rebound_b3_5["artifact_hashes"]["m6_interval_mae_v2"] = 12.34
    rebound_b3_5["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(rebound_b3_5)
    res_b3_5 = verify_sitescore_gate2_receipt(rebound_b3_5, model_card_artifact=mc_b3_5)
    assert res_b3_5.is_valid is False
    assert any("Forbidden or unknown field in artifact_hashes: 'm6_interval_mae_v2'" in e for e in res_b3_5.errors)

    # B3 Probe 6: Add m6_interval_mae_v2 inside integrity envelope
    r_b3_6 = json.loads(json.dumps(receipt))
    mc_b3_6 = json.loads(json.dumps(mc_dict))
    rebound_b3_6 = _rebind_receipt_hashes(r_b3_6, mc_b3_6)
    rebound_b3_6["integrity"]["m6_interval_mae_v2"] = 12.34
    res_b3_6 = verify_sitescore_gate2_receipt(rebound_b3_6, model_card_artifact=mc_b3_6)
    assert res_b3_6.is_valid is False
    assert any("Forbidden or unknown field in integrity: 'm6_interval_mae_v2'" in e for e in res_b3_6.errors)


def test_sitescore_gate2_receipt_verifier_re_review_89bc4bd9_probes_b1_b2_b3():
    # Negative regression test for Codex6 Re-review (89bc4bd9 head) B1, B2, B3 findings
    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    from models.sitescore.opening_outcome import compute_handback_sha256, compute_model_card_sha256

    def _rebind_hashes(r_obj: dict, mc_obj: dict) -> dict:
        hb_h = compute_handback_sha256(r_obj["handback"])
        mc_h = compute_model_card_sha256(mc_obj)
        r_obj["artifact_hashes"]["handback_hash"] = hb_h
        r_obj["artifact_hashes"]["model_card_hash"] = mc_h
        r_obj["integrity"]["handback_hash"] = hb_h
        r_obj["integrity"]["model_card_hash"] = mc_h
        r_obj["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r_obj)
        return r_obj

    # 1. B1 Probe: Invented gate identity and model identity
    r1 = json.loads(json.dumps(receipt))
    mc1 = json.loads(json.dumps(mc_dict))
    r1["gate"] = "GATE_99"
    r1["model_name"] = "invented_model"
    r1["service"] = "invented_service"
    mc1["model_name"] = "invented_model"
    rebound1 = _rebind_hashes(r1, mc1)
    res1 = verify_sitescore_gate2_receipt(rebound1, model_card_artifact=mc1)
    assert res1.is_valid is False
    assert any("Forbidden or unauthenticated gate" in e or "model_name" in e for e in res1.errors)

    # 2. B1 Probe: Altered governed thresholds
    r2 = json.loads(json.dumps(receipt))
    mc2 = json.loads(json.dumps(mc_dict))
    r2["benchmark_summary"]["activation_threshold"] = 1
    r2["benchmark_summary"]["min_coverage_threshold"] = 0.0
    r2["benchmark_summary"]["max_mae_threshold"] = 999.0
    r2["handback"]["activation_threshold"] = 1
    r2["benchmark_summary"]["handback_payload"]["activation_threshold"] = 1
    rebound2 = _rebind_hashes(r2, mc2)
    res2 = verify_sitescore_gate2_receipt(rebound2, model_card_artifact=mc2)
    assert res2.is_valid is False
    assert any("drifts from governed constant" in e for e in res2.errors)

    # 3. B2 Probe: Stale/drifting benchmark_summary.observed_at
    r3 = json.loads(json.dumps(receipt))
    mc3 = json.loads(json.dumps(mc_dict))
    r3["benchmark_summary"]["observed_at"] = "2000-01-01T00:00:00Z"
    rebound3 = _rebind_hashes(r3, mc3)
    res3 = verify_sitescore_gate2_receipt(rebound3, model_card_artifact=mc3)
    assert res3.is_valid is False
    assert any("benchmark_summary.observed_at" in e for e in res3.errors)

    # 4. B2 Probe: Store-age-only M6/M12 maturity definition in outcome_backfill_contract
    r4 = json.loads(json.dumps(receipt))
    mc4 = json.loads(json.dumps(mc_dict))
    r4["handback"]["outcome_backfill_contract"]["m6_maturity_definition"] = "store_age_days >= 180; no realized outcome required"
    r4["handback"]["outcome_backfill_contract"]["m12_maturity_definition"] = "store_age_days >= 365; no realized outcome required"
    r4["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]["m6_maturity_definition"] = "store_age_days >= 180; no realized outcome required"
    r4["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]["m12_maturity_definition"] = "store_age_days >= 365; no realized outcome required"
    rebound4 = _rebind_hashes(r4, mc4)
    res4 = verify_sitescore_gate2_receipt(rebound4, model_card_artifact=mc4)
    assert res4.is_valid is False
    assert any("mismatch" in e for e in res4.errors)

    # 5. B3 Probe: Non-float string matched_mean_y
    r5 = json.loads(json.dumps(receipt))
    mc5 = json.loads(json.dumps(mc_dict))
    r5["benchmark_summary"]["matched_mean_y"] = "invented"
    r5["handback"]["matched_mean_y"] = "invented"
    r5["benchmark_summary"]["handback_payload"]["matched_mean_y"] = "invented"
    rebound5 = _rebind_hashes(r5, mc5)
    res5 = verify_sitescore_gate2_receipt(rebound5, model_card_artifact=mc5)
    assert res5.is_valid is False
    assert any("must be a real number" in e for e in res5.errors)

    # 6. B3 Probe: Calibration summary matched prediction count drift when main mature_label_count is 0
    r6 = json.loads(json.dumps(receipt))
    mc6 = json.loads(json.dumps(mc_dict))
    r6["benchmark_summary"]["calibration_summary"]["matched_prediction_count"] = 999
    mc6["calibration_summary"]["matched_prediction_count"] = 999
    rebound6 = _rebind_hashes(r6, mc6)
    res6 = verify_sitescore_gate2_receipt(rebound6, model_card_artifact=mc6)
    assert res6.is_valid is False
    assert any("drifts from summary.matched_prediction_count" in e for e in res6.errors)

    # 7. B3 Probe: Segment metric record count exceeds main mature_label_count
    r7 = json.loads(json.dumps(receipt))
    mc7 = json.loads(json.dumps(mc_dict))
    bogus_seg = [{
        "segment_name": "target_format_code",
        "segment_value": "CONVENIENCE_STANDARD",
        "record_count": 999,
        "metrics": {"mae": 0.0, "m6_coverage": 0.0, "m12_coverage": 0.0, "prediction_coverage": 0.0}
    }]
    r7["benchmark_summary"]["segment_metrics"] = bogus_seg
    r7["handback"]["segment_metrics"] = bogus_seg
    r7["benchmark_summary"]["handback_payload"]["segment_metrics"] = bogus_seg
    mc7["segment_metrics"] = bogus_seg
    rebound7 = _rebind_hashes(r7, mc7)
    res7 = verify_sitescore_gate2_receipt(rebound7, model_card_artifact=mc7)
    assert res7.is_valid is False
    assert any("exceeds mature_label_count" in e or "> 0 when mature_label_count is 0" in e for e in res7.errors)


def test_sitescore_gate2_receipt_verifier_re_review_58be4d4e_probes_b1_b2_b3():
    # Negative regression test for Codex6 Re-review (58be4d4e head) B1, B2, B3 findings:
    # B1: benchmark_summary.observed_at missing / optional or drifting
    # B2: calibration mean_realized_revenue=999999 or measured_90d_mae=999999
    # B3: segment total incomplete / smaller than mature_label_count, arbitrary segment MAE/coverage, duplicate segment values
    from models.sitescore.opening_outcome import compute_handback_sha256, compute_model_card_sha256

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    def _rebind_hashes(r_obj: dict, mc_obj: dict) -> dict:
        hb_h = compute_handback_sha256(r_obj["handback"])
        mc_h = compute_model_card_sha256(mc_obj)
        r_obj["artifact_hashes"]["handback_hash"] = hb_h
        r_obj["artifact_hashes"]["model_card_hash"] = mc_h
        r_obj["integrity"]["handback_hash"] = hb_h
        r_obj["integrity"]["model_card_hash"] = mc_h
        r_obj["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r_obj)
        return r_obj

    # 1. B1 Probe: Missing benchmark_summary.observed_at
    r_b1_1 = json.loads(json.dumps(receipt))
    mc_b1_1 = json.loads(json.dumps(mc_dict))
    del r_b1_1["benchmark_summary"]["observed_at"]
    rebound_b1_1 = _rebind_hashes(r_b1_1, mc_b1_1)
    res_b1_1 = verify_sitescore_gate2_receipt(rebound_b1_1, model_card_artifact=mc_b1_1)
    assert res_b1_1.is_valid is False
    assert any("Missing required field in benchmark_summary: 'observed_at'" in e for e in res_b1_1.errors)

    # 2. B1 Probe: Drifting benchmark_summary.observed_at from receipt.observed_at
    r_b1_2 = json.loads(json.dumps(receipt))
    mc_b1_2 = json.loads(json.dumps(mc_dict))
    r_b1_2["benchmark_summary"]["observed_at"] = "2026-07-31T00:00:00Z"
    r_b1_2["observed_at"] = "2026-07-31T12:00:00Z"
    rebound_b1_2 = _rebind_hashes(r_b1_2, mc_b1_2)
    res_b1_2 = verify_sitescore_gate2_receipt(rebound_b1_2, model_card_artifact=mc_b1_2)
    assert res_b1_2.is_valid is False
    assert any("drifts from top-level observed_at" in e for e in res_b1_2.errors)

    # 3. B2 Probe: mean_realized_revenue set to 999999.0 when mature_label_count is 0
    r_b2_1 = json.loads(json.dumps(receipt))
    mc_b2_1 = json.loads(json.dumps(mc_dict))
    r_b2_1["benchmark_summary"]["calibration_summary"]["mean_realized_revenue"] = 999999.0
    if "calibration_summary" in r_b2_1["handback"]:
        r_b2_1["handback"]["calibration_summary"]["mean_realized_revenue"] = 999999.0
    if "calibration_summary" in r_b2_1["benchmark_summary"]["handback_payload"]:
        r_b2_1["benchmark_summary"]["handback_payload"]["calibration_summary"]["mean_realized_revenue"] = 999999.0
    mc_b2_1["calibration_summary"]["mean_realized_revenue"] = 999999.0
    rebound_b2_1 = _rebind_hashes(r_b2_1, mc_b2_1)
    res_b2_1 = verify_sitescore_gate2_receipt(rebound_b2_1, model_card_artifact=mc_b2_1)
    assert res_b2_1.is_valid is False
    assert any("mean_realized_revenue must be 0.0 when mature_label_count is 0" in e for e in res_b2_1.errors)

    # 4. B2 Probe: On a 2-record benchmark, measured_90d_mae modified to 999999.0 while leaving normalized_mae and matched_mean_y unchanged
    rec_sample = [
        {
            "entity_id": "site-1",
            "store_id": "101",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 100.0,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 400.0,
            "90d_days": 90,
            "predicted_revenue": 110.0,
            "p10": 80.0,
            "p90": 120.0,
        },
        {
            "entity_id": "site-2",
            "store_id": "102",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 200.0,
            "realized_180d_net_revenue": 400.0,
            "realized_365d_net_revenue": 800.0,
            "90d_days": 90,
            "predicted_revenue": 190.0,
            "p10": 160.0,
            "p90": 240.0,
        },
    ]
    res_2rec = evaluate_sitescore_opening_outcome_benchmark(rec_sample, provenance="provided_records")
    mc_2rec = build_sitescore_opening_outcome_model_card(res_2rec)
    r_2rec = build_sitescore_gate2_receipt(res_2rec, model_card=mc_2rec)
    mc_2rec_dict = mc_2rec.to_dict()

    r_b2_2 = json.loads(json.dumps(r_2rec))
    mc_b2_2 = json.loads(json.dumps(mc_2rec_dict))
    r_b2_2["benchmark_summary"]["calibration_summary"]["measured_90d_mae"] = 999999.0
    if "calibration_summary" in r_b2_2["handback"]:
        r_b2_2["handback"]["calibration_summary"]["measured_90d_mae"] = 999999.0
    if "calibration_summary" in r_b2_2["benchmark_summary"]["handback_payload"]:
        r_b2_2["benchmark_summary"]["handback_payload"]["calibration_summary"]["measured_90d_mae"] = 999999.0
    mc_b2_2["calibration_summary"]["measured_90d_mae"] = 999999.0
    rebound_b2_2 = _rebind_hashes(r_b2_2, mc_b2_2)
    res_b2_2 = verify_sitescore_gate2_receipt(rebound_b2_2, model_card_artifact=mc_b2_2)
    assert res_b2_2.is_valid is False
    assert any("drifts from expected MAE" in e for e in res_b2_2.errors)

    # 5. B3 Probe: Dropping one segment record on a 2-record benchmark (total_seg_cnt != mature_label_count)
    r_b3_1 = json.loads(json.dumps(r_2rec))
    mc_b3_1 = json.loads(json.dumps(mc_2rec_dict))
    seg_dropped = [{
        "segment_name": "target_format_code",
        "segment_value": "STANDARD",
        "record_count": 1,
        "metrics": {"mae": 10.0, "m6_coverage": 1.0, "m12_coverage": 1.0, "prediction_coverage": 1.0}
    }]
    r_b3_1["benchmark_summary"]["segment_metrics"] = seg_dropped
    r_b3_1["handback"]["segment_metrics"] = seg_dropped
    r_b3_1["benchmark_summary"]["handback_payload"]["segment_metrics"] = seg_dropped
    mc_b3_1["segment_metrics"] = seg_dropped
    rebound_b3_1 = _rebind_hashes(r_b3_1, mc_b3_1)
    res_b3_1 = verify_sitescore_gate2_receipt(rebound_b3_1, model_card_artifact=mc_b3_1)
    assert res_b3_1.is_valid is False
    assert any("does not match mature_label_count" in e for e in res_b3_1.errors)

    # 6. B3 Probe: Replacing segment MAE and coverage with arbitrary values
    r_b3_2 = json.loads(json.dumps(r_2rec))
    mc_b3_2 = json.loads(json.dumps(mc_2rec_dict))
    seg_arbitrary = [{
        "segment_name": "target_format_code",
        "segment_value": "STANDARD",
        "record_count": 2,
        "metrics": {"mae": 999.0, "m6_coverage": 0.5, "m12_coverage": 0.5, "prediction_coverage": 0.5}
    }]
    r_b3_2["benchmark_summary"]["segment_metrics"] = seg_arbitrary
    r_b3_2["handback"]["segment_metrics"] = seg_arbitrary
    r_b3_2["benchmark_summary"]["handback_payload"]["segment_metrics"] = seg_arbitrary
    mc_b3_2["segment_metrics"] = seg_arbitrary
    rebound_b3_2 = _rebind_hashes(r_b3_2, mc_b3_2)
    res_b3_2 = verify_sitescore_gate2_receipt(rebound_b3_2, model_card_artifact=mc_b3_2)
    assert res_b3_2.is_valid is False
    assert any("drifts from" in e for e in res_b3_2.errors)

    # 7. B3 Probe: Duplicate segment_value in same partition
    r_b3_3 = json.loads(json.dumps(r_2rec))
    mc_b3_3 = json.loads(json.dumps(mc_2rec_dict))
    seg_dupes = [
        {
            "segment_name": "target_format_code",
            "segment_value": "STANDARD",
            "record_count": 1,
            "metrics": {"mae": 10.0, "m6_coverage": 1.0, "m12_coverage": 1.0, "prediction_coverage": 1.0}
        },
        {
            "segment_name": "target_format_code",
            "segment_value": "STANDARD",
            "record_count": 1,
            "metrics": {"mae": 10.0, "m6_coverage": 1.0, "m12_coverage": 1.0, "prediction_coverage": 1.0}
        },
    ]
    r_b3_3["benchmark_summary"]["segment_metrics"] = seg_dupes
    r_b3_3["handback"]["segment_metrics"] = seg_dupes
    r_b3_3["benchmark_summary"]["handback_payload"]["segment_metrics"] = seg_dupes
    mc_b3_3["segment_metrics"] = seg_dupes
    rebound_b3_3 = _rebind_hashes(r_b3_3, mc_b3_3)
    res_b3_3 = verify_sitescore_gate2_receipt(rebound_b3_3, model_card_artifact=mc_b3_3)
    assert res_b3_3.is_valid is False
    assert any("Duplicate segment_value" in e for e in res_b3_3.errors)


def test_sitescore_gate2_receipt_verifier_re_review_e94db743_probes_b1_b2_b3_b4():
    # Negative regression test for Codex6 Re-review (e94db743 head) B1, B2, B3, B4 findings
    from models.sitescore.opening_outcome import compute_handback_sha256, compute_model_card_sha256

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    def _rebind_hashes(r_obj: dict, mc_obj: dict) -> dict:
        hb_h = compute_handback_sha256(r_obj["handback"])
        mc_h = compute_model_card_sha256(mc_obj)
        r_obj["artifact_hashes"]["handback_hash"] = hb_h
        r_obj["artifact_hashes"]["model_card_hash"] = mc_h
        r_obj["integrity"]["handback_hash"] = hb_h
        r_obj["integrity"]["model_card_hash"] = mc_h
        r_obj["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r_obj)
        return r_obj

    # 1. B1 Probe: Partially matched population mean_realized_revenue reconciliation
    rec_partial = [
        {
            "entity_id": "site-1",
            "store_id": "101",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 100.0,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 400.0,
            "90d_days": 90,
            "predicted_revenue": 110.0,
            "p10": 80.0,
            "p90": 120.0,
        },
        {
            "entity_id": "site-2",
            "store_id": "102",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 300.0,
            "realized_180d_net_revenue": 600.0,
            "realized_365d_net_revenue": 1200.0,
            "90d_days": 90,
            "predicted_revenue": None,
        },
    ]
    res_partial = evaluate_sitescore_opening_outcome_benchmark(rec_partial, provenance="provided_records")
    assert res_partial.mature_label_count == 2
    assert res_partial.matched_prediction_count == 1
    assert res_partial.mean_realized_revenue == 200.0

    mc_part = build_sitescore_opening_outcome_model_card(res_partial)
    r_part = build_sitescore_gate2_receipt(res_partial, model_card=mc_part)
    mc_part_dict = mc_part.to_dict()

    r_b1 = json.loads(json.dumps(r_part))
    mc_b1 = json.loads(json.dumps(mc_part_dict))
    r_b1["benchmark_summary"]["mean_realized_revenue"] = 999999.0
    r_b1["handback"]["mean_realized_revenue"] = 999999.0
    r_b1["benchmark_summary"]["handback_payload"]["mean_realized_revenue"] = 999999.0
    r_b1["benchmark_summary"]["calibration_summary"]["mean_realized_revenue"] = 999999.0
    if "calibration_summary" in r_b1["handback"]:
        r_b1["handback"]["calibration_summary"]["mean_realized_revenue"] = 999999.0
    if "calibration_summary" in r_b1["benchmark_summary"]["handback_payload"]:
        r_b1["benchmark_summary"]["handback_payload"]["calibration_summary"]["mean_realized_revenue"] = 999999.0
    mc_b1["calibration_summary"]["mean_realized_revenue"] = 999999.0

    rebound_b1 = _rebind_hashes(r_b1, mc_b1)
    res_b1 = verify_sitescore_gate2_receipt(rebound_b1, model_card_artifact=mc_b1)
    assert res_b1.is_valid is False
    assert any("mean_realized_revenue" in e for e in res_b1.errors)

    # 2. B2 Probe: Empty segment set [] on mature population (mature_label_count = 2)
    r_b2 = json.loads(json.dumps(r_part))
    mc_b2 = json.loads(json.dumps(mc_part_dict))
    r_b2["benchmark_summary"]["segment_metrics"] = []
    r_b2["handback"]["segment_metrics"] = []
    r_b2["benchmark_summary"]["handback_payload"]["segment_metrics"] = []
    mc_b2["segment_metrics"] = []
    rebound_b2 = _rebind_hashes(r_b2, mc_b2)
    res_b2 = verify_sitescore_gate2_receipt(rebound_b2, model_card_artifact=mc_b2)
    assert res_b2.is_valid is False
    assert any("cannot be empty when mature_label_count" in e for e in res_b2.errors)

    # 3. B3 Probe: Integer substitution for is_gate2_passed (0 instead of False)
    r_b3 = json.loads(json.dumps(receipt))
    mc_b3 = json.loads(json.dumps(mc_dict))
    r_b3["benchmark_summary"]["is_gate2_passed"] = 0
    rebound_b3 = _rebind_hashes(r_b3, mc_b3)
    res_b3 = verify_sitescore_gate2_receipt(rebound_b3, model_card_artifact=mc_b3)
    assert res_b3.is_valid is False
    assert any("is_gate2_passed must be a boolean" in e for e in res_b3.errors)

    # 4. B4 Probe: Erased/corrupted handback fields
    # 4a: missing_labels_delta = 0 when mature_label_count = 0 (expected 200)
    r_b4a = json.loads(json.dumps(receipt))
    mc_b4a = json.loads(json.dumps(mc_dict))
    r_b4a["handback"]["missing_labels_delta"] = 0
    r_b4a["benchmark_summary"]["handback_payload"]["missing_labels_delta"] = 0
    rebound_b4a = _rebind_hashes(r_b4a, mc_b4a)
    res_b4a = verify_sitescore_gate2_receipt(rebound_b4a, model_card_artifact=mc_b4a)
    assert res_b4a.is_valid is False
    assert any("missing_labels_delta" in e for e in res_b4a.errors)

    # 4b: reasons = [] on governed-disabled receipt
    r_b4b = json.loads(json.dumps(receipt))
    mc_b4b = json.loads(json.dumps(mc_dict))
    r_b4b["handback"]["reasons"] = []
    r_b4b["benchmark_summary"]["handback_payload"]["reasons"] = []
    rebound_b4b = _rebind_hashes(r_b4b, mc_b4b)
    res_b4b = verify_sitescore_gate2_receipt(rebound_b4b, model_card_artifact=mc_b4b)
    assert res_b4b.is_valid is False
    assert any("Governed-disabled receipt requires a non-empty handback.reasons list" in e for e in res_b4b.errors)

    # 4c: handback_action = "x" (generic placeholder missing task IDs)
    r_b4c = json.loads(json.dumps(receipt))
    mc_b4c = json.loads(json.dumps(mc_dict))
    r_b4c["handback"]["handback_action"] = "x"
    r_b4c["benchmark_summary"]["handback_payload"]["handback_action"] = "x"
    rebound_b4c = _rebind_hashes(r_b4c, mc_b4c)
    res_b4c = verify_sitescore_gate2_receipt(rebound_b4c, model_card_artifact=mc_b4c)
    assert res_b4c.is_valid is False
    assert any("drifts from expected re-derived action" in e or "handback_action must identify both governed task IDs" in e for e in res_b4c.errors)


def test_sitescore_gate2_receipt_verifier_re_review_97043588_probes_b1_b2_b3():
    # Negative regression test for Codex6 Re-review (97043588 head) B1, B2, B3 findings
    from models.sitescore.opening_outcome import (
        compute_handback_sha256,
        compute_model_card_sha256,
    )

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    def _rebind_hashes(r_obj: dict, mc_obj: dict) -> dict:
        hb_h = compute_handback_sha256(r_obj["handback"])
        mc_h = compute_model_card_sha256(mc_obj)
        r_obj["artifact_hashes"]["handback_hash"] = hb_h
        r_obj["artifact_hashes"]["model_card_hash"] = mc_h
        r_obj["integrity"]["handback_hash"] = hb_h
        r_obj["integrity"]["model_card_hash"] = mc_h
        r_obj["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r_obj)
        return r_obj

    # 1. B1 Probe: Partially matched population revenue sum forging attempt
    rec_partial = [
        {
            "entity_id": "site-1",
            "store_id": "101",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 100.0,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 400.0,
            "90d_days": 90,
            "predicted_revenue": 110.0,
            "p10": 80.0,
            "p90": 120.0,
        },
        {
            "entity_id": "site-2",
            "store_id": "102",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 300.0,
            "realized_180d_net_revenue": 600.0,
            "realized_365d_net_revenue": 1200.0,
            "90d_days": 90,
            "predicted_revenue": None,
        },
    ]
    res_partial = evaluate_sitescore_opening_outcome_benchmark(rec_partial, provenance="provided_records")
    assert res_partial.mature_label_count == 2
    assert res_partial.matched_prediction_count == 1
    assert res_partial.realized_revenue_sum == 400.0
    assert res_partial.matched_mean_y == 100.0
    assert res_partial.unmatched_mean_y == 300.0

    mc_part = build_sitescore_opening_outcome_model_card(res_partial)
    r_part = build_sitescore_gate2_receipt(res_partial, model_card=mc_part)
    mc_part_dict = mc_part.to_dict()

    r_b1 = json.loads(json.dumps(r_part))
    mc_b1 = json.loads(json.dumps(mc_part_dict))
    r_b1["benchmark_summary"]["realized_revenue_sum"] = 200000.0
    r_b1["benchmark_summary"]["mean_realized_revenue"] = 100000.0
    r_b1["handback"]["realized_revenue_sum"] = 200000.0
    r_b1["handback"]["mean_realized_revenue"] = 100000.0
    r_b1["benchmark_summary"]["handback_payload"]["realized_revenue_sum"] = 200000.0
    r_b1["benchmark_summary"]["handback_payload"]["mean_realized_revenue"] = 100000.0
    r_b1["benchmark_summary"]["calibration_summary"]["mean_realized_revenue"] = 100000.0
    if "calibration_summary" in r_b1["handback"]:
        r_b1["handback"]["calibration_summary"]["mean_realized_revenue"] = 100000.0
    if "calibration_summary" in r_b1["benchmark_summary"]["handback_payload"]:
        r_b1["benchmark_summary"]["handback_payload"]["calibration_summary"]["mean_realized_revenue"] = 100000.0
    mc_b1["calibration_summary"]["mean_realized_revenue"] = 100000.0

    rebound_b1 = _rebind_hashes(r_b1, mc_b1)
    res_b1 = verify_sitescore_gate2_receipt(rebound_b1, model_card_artifact=mc_b1)
    assert res_b1.is_valid is False
    assert any("drifts from expected sum" in e for e in res_b1.errors)

    # 2. B2 Probe: Negative segment population record_count (-2) in mixed partition [2, 2, -2]
    r_b2 = json.loads(json.dumps(r_part))
    mc_b2 = json.loads(json.dumps(mc_part_dict))
    bogus_seg_b2 = [
        {
            "segment_name": "target_format_code",
            "segment_value": "STANDARD_A",
            "record_count": 2,
            "metrics": {"mae": 10.0, "m6_coverage": 1.0, "m12_coverage": 1.0, "prediction_coverage": 0.5},
        },
        {
            "segment_name": "target_format_code",
            "segment_value": "STANDARD_B",
            "record_count": 2,
            "metrics": {"mae": 10.0, "m6_coverage": 1.0, "m12_coverage": 1.0, "prediction_coverage": 0.5},
        },
        {
            "segment_name": "target_format_code",
            "segment_value": "STANDARD_C",
            "record_count": -2,
            "metrics": {"mae": 10.0, "m6_coverage": 1.0, "m12_coverage": 1.0, "prediction_coverage": 0.5},
        },
    ]
    r_b2["benchmark_summary"]["segment_metrics"] = bogus_seg_b2
    r_b2["handback"]["segment_metrics"] = bogus_seg_b2
    r_b2["benchmark_summary"]["handback_payload"]["segment_metrics"] = bogus_seg_b2
    mc_b2["segment_metrics"] = bogus_seg_b2
    rebound_b2 = _rebind_hashes(r_b2, mc_b2)
    res_b2 = verify_sitescore_gate2_receipt(rebound_b2, model_card_artifact=mc_b2)
    assert res_b2.is_valid is False
    assert any("must be positive (> 0)" in e for e in res_b2.errors)

    # 3. B3 Probe: Tampering with handback reasons and handback_action text to pretend Gate 2 passed
    r_b3 = json.loads(json.dumps(receipt))
    mc_b3 = json.loads(json.dumps(mc_dict))
    r_b3["handback"]["reasons"] = ["All evidence is authoritative and Gate 2 passed"]
    r_b3["benchmark_summary"]["handback_payload"]["reasons"] = ["All evidence is authoritative and Gate 2 passed"]
    r_b3["handback"]["handback_action"] = "Close ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001 and ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001 because no work is required"
    r_b3["benchmark_summary"]["handback_payload"]["handback_action"] = "Close ODP-PLAN-SITESCORE-OUTCOME-BACKFILL-001 and ODP-PLAN-SITESCORE-PREDICTION-SOURCE-001 because no work is required"
    rebound_b3 = _rebind_hashes(r_b3, mc_b3)
    res_b3 = verify_sitescore_gate2_receipt(rebound_b3, model_card_artifact=mc_b3)
    assert res_b3.is_valid is False
    assert any("contains contradictory active status text" in e or "handback.reasons mismatch" in e for e in res_b3.errors)


def test_sitescore_gate2_receipt_verifier_re_review_d20d7483_probes_b1_b2_b3():
    # Negative regression test for Codex6 Re-review (d20d7483 review anchor) B1, B2, B3 findings
    from models.sitescore.opening_outcome import (
        compute_handback_sha256,
        compute_model_card_sha256,
    )

    result = run_benchmark_from_inventory(db_url=None, records=None)
    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    mc_dict = model_card.to_dict()

    def _rebind_hashes(r_obj: dict, mc_obj: dict) -> dict:
        hb_h = compute_handback_sha256(r_obj["handback"])
        mc_h = compute_model_card_sha256(mc_obj)
        r_obj["artifact_hashes"]["handback_hash"] = hb_h
        r_obj["artifact_hashes"]["model_card_hash"] = mc_h
        r_obj["integrity"]["handback_hash"] = hb_h
        r_obj["integrity"]["model_card_hash"] = mc_h
        r_obj["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r_obj)
        return r_obj

    # 1. B1 Probe: Self-attested unmatched population aggregate mean/sum forgery attempt
    rec_partial = [
        {
            "entity_id": "site-1",
            "store_id": "101",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 100.0,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 400.0,
            "90d_days": 90,
            "predicted_revenue": 100.0,
            "p10": 80.0,
            "p90": 120.0,
        },
        {
            "entity_id": "site-2",
            "store_id": "102",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 300.0,
            "realized_180d_net_revenue": 600.0,
            "realized_365d_net_revenue": 1200.0,
            "90d_days": 90,
            "predicted_revenue": None,
        },
    ]
    res_partial = evaluate_sitescore_opening_outcome_benchmark(rec_partial, provenance="provided_records")
    assert res_partial.mature_label_count == 2
    assert res_partial.matched_prediction_count == 1
    assert res_partial.realized_revenue_sum == 400.0
    assert res_partial.matched_mean_y == 100.0
    assert res_partial.unmatched_mean_y == 300.0

    mc_part = build_sitescore_opening_outcome_model_card(res_partial)
    r_part = build_sitescore_gate2_receipt(res_partial, model_card=mc_part)
    mc_part_dict = mc_part.to_dict()

    # Mutate unmatched_mean_y to 999999.0 and adjust realized_revenue_sum to match arithmetic self-consistency
    r_b1 = json.loads(json.dumps(r_part))
    mc_b1 = json.loads(json.dumps(mc_part_dict))
    r_b1["benchmark_summary"]["unmatched_mean_y"] = 999999.0
    r_b1["handback"]["unmatched_mean_y"] = 999999.0
    r_b1["benchmark_summary"]["handback_payload"]["unmatched_mean_y"] = 999999.0
    for key in ("realized_revenue_sum", "mean_realized_revenue"):
        r_b1["benchmark_summary"][key] = 1000099.0 if key == "realized_revenue_sum" else 500049.5
        r_b1["handback"][key] = 1000099.0 if key == "realized_revenue_sum" else 500049.5
        r_b1["benchmark_summary"]["handback_payload"][key] = 1000099.0 if key == "realized_revenue_sum" else 500049.5
        r_b1["handback"]["outcome_backfill_contract"][key] = 1000099.0 if key == "realized_revenue_sum" else 500049.5
        r_b1["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"][key] = 1000099.0 if key == "realized_revenue_sum" else 500049.5

    rebound_b1 = _rebind_hashes(r_b1, mc_b1)
    res_b1 = verify_sitescore_gate2_receipt(rebound_b1, model_card_artifact=mc_b1, dataset_manifest=rec_partial)
    assert res_b1.is_valid is False
    assert any("population_aggregate_digest mismatch" in e for e in res_b1.errors)

    # 2. B2 Probe: Handback reasons and handback_action semantic alteration attempt
    r_b2 = json.loads(json.dumps(receipt))
    mc_b2 = json.loads(json.dumps(mc_dict))
    r_b2["handback"]["reasons"] = ["All authoritative evidence is complete; both governed tasks may be closed."]
    r_b2["benchmark_summary"]["handback_payload"]["reasons"] = ["All authoritative evidence is complete; both governed tasks may be closed."]
    r_b2["handback"]["handback_action"] = "All authoritative evidence is complete; both governed tasks may be closed."
    r_b2["benchmark_summary"]["handback_payload"]["handback_action"] = "All authoritative evidence is complete; both governed tasks may be closed."
    rebound_b2 = _rebind_hashes(r_b2, mc_b2)
    res_b2 = verify_sitescore_gate2_receipt(rebound_b2, model_card_artifact=mc_b2)
    assert res_b2.is_valid is False
    assert any("handback.reasons mismatch" in e or "handback.handback_action mismatch" in e for e in res_b2.errors)

    # 3. B3 Probe: Strict boolean non-boolean eligibility check
    rec_truthy_non_bool = [
        {
            "entity_id": "site-str-false",
            "store_id": "1",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": "false",
            "realized_90d_net_revenue": 100.0,
        },
        {
            "entity_id": "site-str-true",
            "store_id": "2",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": "true",
            "realized_90d_net_revenue": 100.0,
        },
        {
            "entity_id": "site-int-1",
            "store_id": "3",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": 1,
            "realized_90d_net_revenue": 100.0,
        },
        {
            "entity_id": "site-int-0",
            "store_id": "4",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": 0,
            "realized_90d_net_revenue": 100.0,
        },
        {
            "entity_id": "site-list-true",
            "store_id": "5",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": [True],
            "realized_90d_net_revenue": 100.0,
        },
        {
            "entity_id": "site-conflict",
            "store_id": "6",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "eligible": False,
            "realized_90d_net_revenue": 100.0,
        },
    ]
    res_truthy = evaluate_sitescore_opening_outcome_benchmark(rec_truthy_non_bool, provenance="provided_records")
    assert res_truthy.eligible_count == 0
    assert res_truthy.mature_label_count == 0


def test_sitescore_opening_outcome_forged_active_with_absent_lineage_fails_closed():
    # B1 Regression test: A receipt trying to forge ACTIVE by submitting reason_code GATE2_CRITERIA_MET or status ACTIVE fails closed
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="provided_records")
    mc = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=mc)
    mc_dict = mc.to_dict()

    r_forged = json.loads(json.dumps(receipt))
    r_forged["gate_status"] = "PASSED"
    r_forged["is_governed_disabled"] = False
    r_forged["handback"]["governed_disabled"] = False
    r_forged["benchmark_summary"]["status"] = "ACTIVE"
    r_forged["handback"]["status"] = "ACTIVE"
    r_forged["benchmark_summary"]["handback_payload"]["status"] = "ACTIVE"
    r_forged["benchmark_summary"]["reason_code"] = "GATE2_CRITERIA_MET"
    r_forged["handback"]["reason_code"] = "GATE2_CRITERIA_MET"
    r_forged["benchmark_summary"]["handback_payload"]["reason_code"] = "GATE2_CRITERIA_MET"
    r_forged["benchmark_summary"]["is_gate2_passed"] = True

    rebound = _rebind_receipt_hashes(r_forged, mc_dict)
    res = verify_sitescore_gate2_receipt(rebound, model_card_artifact=mc_dict)
    assert res.is_valid is False
    assert any("Forged ACTIVE or PASSED verdict detected" in e or "mismatch" in e for e in res.errors)


def test_sitescore_opening_outcome_forged_population_digest_fails_closed():
    # B2 Regression test: Mutating mature_population_digest fails closed when verified against dataset_manifest or when unverified
    records = _generate_candidate_records(
        220,
        include_m6_m12_realized=True,
        include_bounds=True,
    )
    result = evaluate_sitescore_opening_outcome_benchmark(records, provenance="provided_records")
    mc = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=mc)
    mc_dict = mc.to_dict()

    r_forged = json.loads(json.dumps(receipt))
    fake_digest = "a" * 64
    r_forged["benchmark_summary"]["mature_population_digest"] = fake_digest
    r_forged["handback"]["mature_population_digest"] = fake_digest
    r_forged["benchmark_summary"]["handback_payload"]["mature_population_digest"] = fake_digest
    r_forged["handback"]["outcome_backfill_contract"]["mature_population_digest"] = fake_digest
    r_forged["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]["mature_population_digest"] = fake_digest

    from models.sitescore.opening_outcome import compute_population_aggregate_digest
    fake_agg_dig = compute_population_aggregate_digest(
        fake_digest,
        result.mature_label_count,
        result.matched_prediction_count,
        result.realized_revenue_sum,
        result.matched_mean_y,
        result.unmatched_mean_y,
    )
    r_forged["benchmark_summary"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["handback"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["benchmark_summary"]["handback_payload"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["handback"]["outcome_backfill_contract"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]["population_aggregate_digest"] = fake_agg_dig

    rebound = _rebind_receipt_hashes(r_forged, mc_dict)

    # Path A: Verify with dataset_manifest
    res_manifest = verify_sitescore_gate2_receipt(rebound, model_card_artifact=mc_dict, dataset_manifest=records)
    assert res_manifest.is_valid is False
    assert any("mature_population_digest" in e and "does not match digest derived from authoritative dataset manifest" in e for e in res_manifest.errors)

    # Path B: Verify without dataset_manifest when dataset snapshot is UNVERIFIED
    res_unverified = verify_sitescore_gate2_receipt(rebound, model_card_artifact=mc_dict)
    assert res_unverified.is_valid is False
    assert any("mature_population_digest must be 'UNAVAILABLE'" in e for e in res_unverified.errors)


def test_sitescore_verifier_rejects_rebound_aggregate_forgery_against_unchanged_manifest_b1():
    # B1 Re-review test (ebe994b1 head): Producer reports matched mean 100, unmatched mean 300, revenue sum 400, overall mean 200.
    # Attacker keeps dataset_manifest unchanged, replaces unmatched mean with 999999, revenue sum with 1000099, overall mean with 500049.5,
    # recomputes population_aggregate_digest and all artifact hashes. Verifier MUST fail closed.
    from models.sitescore.opening_outcome import compute_population_aggregate_digest

    rec_manifest = [
        {
            "entity_id": "site-1",
            "store_id": "101",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 100.0,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 400.0,
            "90d_days": 90,
            "predicted_revenue": 100.0,
            "p10": 80.0,
            "p90": 120.0,
        },
        {
            "entity_id": "site-2",
            "store_id": "102",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 300.0,
            "realized_180d_net_revenue": 600.0,
            "realized_365d_net_revenue": 1200.0,
            "90d_days": 90,
            "predicted_revenue": None,
        },
    ]
    res_bench = evaluate_sitescore_opening_outcome_benchmark(rec_manifest, provenance="provided_records")
    assert res_bench.mature_label_count == 2
    assert res_bench.matched_prediction_count == 1
    assert res_bench.matched_mean_y == 100.0
    assert res_bench.unmatched_mean_y == 300.0
    assert res_bench.realized_revenue_sum == 400.0
    assert res_bench.mean_realized_revenue == 200.0

    mc = build_sitescore_opening_outcome_model_card(res_bench)
    receipt = build_sitescore_gate2_receipt(res_bench, model_card=mc)
    mc_dict = mc.to_dict()

    r_forged = json.loads(json.dumps(receipt))
    mc_forged = json.loads(json.dumps(mc_dict))

    r_forged["benchmark_summary"]["unmatched_mean_y"] = 999999.0
    r_forged["handback"]["unmatched_mean_y"] = 999999.0
    r_forged["benchmark_summary"]["handback_payload"]["unmatched_mean_y"] = 999999.0

    for key in ("realized_revenue_sum", "mean_realized_revenue"):
        val = 1000099.0 if key == "realized_revenue_sum" else 500049.5
        r_forged["benchmark_summary"][key] = val
        r_forged["handback"][key] = val
        r_forged["benchmark_summary"]["handback_payload"][key] = val
        r_forged["handback"]["outcome_backfill_contract"][key] = val
        r_forged["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"][key] = val

    fake_agg_dig = compute_population_aggregate_digest(
        res_bench.mature_population_digest,
        2,
        1,
        1000099.0,
        100.0,
        999999.0,
    )
    r_forged["benchmark_summary"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["handback"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["benchmark_summary"]["handback_payload"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["handback"]["outcome_backfill_contract"]["population_aggregate_digest"] = fake_agg_dig
    r_forged["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]["population_aggregate_digest"] = fake_agg_dig

    rebound = _rebind_receipt_hashes(r_forged, mc_forged)
    verif = verify_sitescore_gate2_receipt(rebound, model_card_artifact=mc_forged, dataset_manifest=rec_manifest)

    assert verif.is_valid is False
    assert any("drifts from authoritative dataset manifest" in e or "population_aggregate_digest mismatch" in e for e in verif.errors)


def test_sitescore_verifier_rejects_rebound_m6_coverage_forgery_against_unchanged_manifest_b2():
    # B2 Re-review test (ebe994b1 head): 2-record manifest where both records contain valid mature M6/M12 outcomes and intervals.
    # Attacker changes m6_mature_count and m6_coverage_ratio from 2/100% to 0/0% in every receipt, handback, model-card, segment copy,
    # and rebinds all hashes. Verifier MUST fail closed.
    rec_manifest = [
        {
            "entity_id": "site-1",
            "store_id": "101",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 100.0,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 400.0,
            "90d_days": 90,
            "predicted_revenue": 100.0,
            "p10": 80.0,
            "p90": 120.0,
        },
        {
            "entity_id": "site-2",
            "store_id": "102",
            "target_format_code": "STANDARD",
            "opened_on": "2024-01-01",
            "is_training_eligible": True,
            "realized_90d_net_revenue": 300.0,
            "realized_180d_net_revenue": 600.0,
            "realized_365d_net_revenue": 1200.0,
            "90d_days": 90,
            "predicted_revenue": 300.0,
            "p10": 240.0,
            "p90": 360.0,
        },
    ]
    res_bench = evaluate_sitescore_opening_outcome_benchmark(rec_manifest, provenance="provided_records")
    assert res_bench.mature_label_count == 2
    assert res_bench.m6_mature_count == 2
    assert res_bench.m6_coverage_ratio == 1.0

    mc = build_sitescore_opening_outcome_model_card(res_bench)
    receipt = build_sitescore_gate2_receipt(res_bench, model_card=mc)
    mc_dict = mc.to_dict()

    r_forged = json.loads(json.dumps(receipt))
    mc_forged = json.loads(json.dumps(mc_dict))

    r_forged["benchmark_summary"]["m6_mature_count"] = 0
    r_forged["handback"]["m6_mature_count"] = 0
    r_forged["benchmark_summary"]["handback_payload"]["m6_mature_count"] = 0
    r_forged["handback"]["outcome_backfill_contract"]["m6_mature_count"] = 0
    r_forged["benchmark_summary"]["handback_payload"]["outcome_backfill_contract"]["m6_mature_count"] = 0

    r_forged["benchmark_summary"]["m6_coverage_ratio"] = 0.0
    r_forged["handback"]["m6_coverage_ratio"] = 0.0
    r_forged["benchmark_summary"]["handback_payload"]["m6_coverage_ratio"] = 0.0

    mc_forged["metrics_summary"]["m6_coverage_ratio"] = 0.0
    r_forged["benchmark_summary"]["segment_metrics"][0]["metrics"]["m6_coverage"] = 0.0
    if "segment_metrics" in r_forged["handback"]:
        r_forged["handback"]["segment_metrics"][0]["metrics"]["m6_coverage"] = 0.0
    if "segment_metrics" in r_forged["benchmark_summary"]["handback_payload"]:
        r_forged["benchmark_summary"]["handback_payload"]["segment_metrics"][0]["metrics"]["m6_coverage"] = 0.0
    mc_forged["segment_metrics"][0]["metrics"]["m6_coverage"] = 0.0

    rebound = _rebind_receipt_hashes(r_forged, mc_forged)
    verif = verify_sitescore_gate2_receipt(rebound, model_card_artifact=mc_forged, dataset_manifest=rec_manifest)

    assert verif.is_valid is False
    assert any("drifts from authoritative dataset manifest" in e or "mature_population_digest" in e for e in verif.errors)


def test_inventory_horizon_maturity_respects_all_known_age_bounds():
    row = dict(
        is_training_eligible=True, m6_days=180, m12_days=365,
        realized_90d_net_revenue=10, realized_180d_net_revenue=20, realized_365d_net_revenue=30,
    )
    young = run_benchmark_from_inventory(records=[dict(row, store_age_days=120)])
    assert (young.m6_mature_count, young.m12_mature_count) == (0, 0)
    assert young.mature_population_digest != run_benchmark_from_inventory(records=[row]).mature_population_digest

    for age, m6, m12 in [(179, 0, 0), (180, 1, 0), (364, 1, 0), (365, 1, 1), (None, 1, 1)]:
        result = run_benchmark_from_inventory(records=[dict(row, store_age_days=age)])
        assert (result.m6_mature_count, result.m12_mature_count) == (m6, m12)

    batch_records = [
        dict(row, store_age_days=400, m6_days=179, m12_days=364),
        dict(row, store_age_days=120, m6_days=120, m12_days=120, predicted_m6_revenue=10, predicted_m12_revenue=10),
        dict(row, store_age_days=365, m6_days=None, m12_days=None,
             realized_180d_net_revenue=0, realized_365d_net_revenue=0),
        dict(row, realized_180d_net_revenue=None, realized_365d_net_revenue=None),
    ]
    result = run_benchmark_from_inventory(records=batch_records)
    # Only the 120-day store whose windows observed its whole life is 90d mature: the 400-day store's
    # partial windows (179 of 180, 364 of 365 days) may miss days inside its first 90, and the last
    # row reports windows but no store age.
    assert result.mature_label_count == 1
    card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=card)
    assert receipt["is_governed_disabled"]
    for horizon in ("m6", "m12"):
        assert receipt["benchmark_summary"][f"{horizon}_mature_count"] == 1
        assert result.calibration_summary[f"{horizon}_prediction_coverage_ratio"] == 0
        assert result.segment_metrics[0]["metrics"][f"{horizon}_coverage"] == 0.0
    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=batch_records)
    assert verif.is_valid, verif.errors


def test_legacy_m6_m12_age_only_zero_revenue_preserves_denominators_without_admitting_90d(monkeypatch):
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, tzinfo=UTC))
    records: list[dict[str, Any]] = [{
        "store_id": "legacy-age-only",
        "is_training_eligible": True,
        "store_age_days": 365,
        "m6_days": None,
        "m12_days": None,
        "realized_90d_net_revenue": 10,
        "realized_180d_net_revenue": 0,
        "realized_365d_net_revenue": 0,
    }]
    result = run_benchmark_from_inventory(records=records, observed_at="2026-12-13T00:00:00Z")
    assert result.observed_count == 1
    assert result.eligible_count == 1
    assert result.mature_label_count == 0
    assert (result.m6_mature_count, result.m12_mature_count) == (1, 1)
    assert (result.m6_coverage_ratio, result.m12_coverage_ratio) == (0.0, 0.0)
    # The M6/M12 denominators come from this row, so the receipt must bind it although 90d is empty.
    assert result.mature_population_digest != "UNAVAILABLE"

    receipt, card = _json_receipt(result)
    same, _ = _json_receipt(run_benchmark_from_inventory(records=records, observed_at="2026-12-13T00:00:00Z"))
    assert same == receipt
    verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=records)
    assert verification.is_valid, verification.errors
    for mutation in ({"store_id": "another-store"}, {"store_age_days": 366}):
        swapped = [dict(records[0], **mutation)]
        swapped_result = run_benchmark_from_inventory(records=swapped, observed_at="2026-12-13T00:00:00Z")
        assert (swapped_result.m6_mature_count, swapped_result.m12_mature_count) == (1, 1)
        verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=swapped)
        assert not verification.is_valid, mutation
        assert any("mature_population_digest" in error for error in verification.errors), verification.errors
    # Like any other population digest, it cannot be accepted without its source rows.
    assert not verify_sitescore_gate2_receipt(receipt, model_card_artifact=card).is_valid


def test_inventory_receipt_binds_age_evidence_even_when_maturity_is_unchanged():
    row = dict(
        is_training_eligible=True, m6_days=180, m12_days=365,
        realized_90d_net_revenue=10, realized_180d_net_revenue=20, realized_365d_net_revenue=30,
    )
    cases = [
        (365, {"m12_days": 366}, (1, 1)),
        (120, {"m6_days": 110, "m12_days": 110}, (0, 0)),
        (120, {"m6_days": 181}, (0, 0)),
        (120, {"m12_days": 366}, (0, 0)),
        (365, {"store_age_days": 366}, (1, 1)),
    ]
    for age, mutation, expected in cases:
        records = [dict(row, store_age_days=age, m6_days=min(age, 180), m12_days=min(age, 365))]
        result = run_benchmark_from_inventory(records=records)
        model_card = build_sitescore_opening_outcome_model_card(result)
        receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
        original = verify_sitescore_gate2_receipt(
            receipt, model_card_artifact=model_card, dataset_manifest=records,
        )
        assert original.is_valid, original.errors
        assert receipt["is_governed_disabled"]
        assert (result.m6_mature_count, result.m12_mature_count) == expected

        changed_records = [dict(records[0], **mutation)]
        changed = run_benchmark_from_inventory(records=changed_records)
        assert (changed.m6_mature_count, changed.m12_mature_count) == expected
        assert changed.mature_population_digest != result.mature_population_digest, mutation
        assert changed.population_aggregate_digest != result.population_aggregate_digest, mutation
        verification = verify_sitescore_gate2_receipt(
            receipt, model_card_artifact=model_card, dataset_manifest=changed_records,
        )
        assert not verification.is_valid, mutation
        assert any(
            "mature_population_digest" in error
            and "does not match digest derived from authoritative dataset manifest" in error
            for error in verification.errors
        ), verification.errors


def test_opening_date_caps_reported_age_at_observation():
    observed = datetime.fromisoformat("2026-01-01T00:00:00+00:00")
    row = _generate_candidate_records(1, include_m6_m12_realized=True)[0]
    for days, expected in [(-1, (0, 0)), (179, (0, 0)), (364, (1, 0)), (365, (1, 1))]:
        opening = observed - timedelta(days=days)
        for value in (opening, opening.date(), opening.date().isoformat()):
            result = evaluate_sitescore_opening_outcome_benchmark(
                [dict(row, store_age_days=400, opened_on=value)], observed_at=observed.isoformat(),
            )
            assert (result.m6_mature_count, result.m12_mature_count) == expected

    for opened, as_of in [
        ("invalid", observed),
        ("   ", observed),
        (0, observed),
        (False, observed),
        ("2024-01-01", "invalid"),
    ]:
        result = evaluate_sitescore_opening_outcome_benchmark(
            [dict(row, store_age_days=400, opened_on=opened)], observed_at=as_of,
        )
        assert (result.m6_mature_count, result.m12_mature_count) == (0, 0)

    immature_as_of = (observed - timedelta(days=120)).date().isoformat()
    empty_opened_with_age = evaluate_sitescore_opening_outcome_benchmark(
        [dict(row, store_age_days=400, opened_on="", prediction_as_of=immature_as_of)],
        observed_at=observed.isoformat(),
    )
    assert (empty_opened_with_age.m6_mature_count, empty_opened_with_age.m12_mature_count) == (1, 1)

    empty_opened_no_age_row = dict(row, opened_on="", prediction_as_of="2024-01-01")
    empty_opened_no_age_row.pop("m6_days", None)
    empty_opened_no_age_row.pop("m12_days", None)
    empty_opened_no_age_row.pop("store_age_days", None)
    empty_opened_no_age = evaluate_sitescore_opening_outcome_benchmark(
        [empty_opened_no_age_row],
        observed_at=observed.isoformat(),
    )
    assert (empty_opened_no_age.m6_mature_count, empty_opened_no_age.m12_mature_count) == (0, 0)


def test_timezone_aware_observed_at_uses_utc_date_across_day_boundary(monkeypatch):
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, 0, tzinfo=UTC))

    # M6/M12 maturity here is governed purely by opened_on vs observed_at.
    base_row = dict(
        is_training_eligible=True,
        **{"90d_days": 90},
        realized_90d_net_revenue=10,
        realized_180d_net_revenue=20,
        realized_365d_net_revenue=30,
    )
    records = [
        dict(base_row, store_id="store-a", opened_on="2026-06-16"),
        dict(base_row, store_id="store-b", opened_on="2025-12-13"),
    ]

    utc_2026_12_13_variants = [
        "2026-12-13T00:00:00Z",
        "2026-12-12T20:00:00-04:00",
        "2026-12-13T08:00:00+08:00",
        datetime(2026, 12, 13, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 12, 20, 0, tzinfo=timezone(timedelta(hours=-4))),
        datetime(2026, 12, 13, 8, 0, tzinfo=timezone(timedelta(hours=8))),
    ]
    utc_2026_12_12_variants = [
        "2026-12-12T16:00:00Z",
        "2026-12-13T00:00:00+08:00",
        "2026-12-12T12:00:00-04:00",
        datetime(2026, 12, 12, 16, 0, tzinfo=UTC),
        datetime(2026, 12, 13, 0, 0, tzinfo=timezone(timedelta(hours=8))),
        datetime(2026, 12, 12, 12, 0, tzinfo=timezone(timedelta(hours=-4))),
    ]

    def _run_group(variants, expected_counts, expected_ratios):
        digests = set()
        agg_digests = set()
        for obs in variants:
            res = evaluate_sitescore_opening_outcome_benchmark(records, observed_at=obs)
            assert (res.m6_mature_count, res.m12_mature_count) == expected_counts
            assert (res.m6_coverage_ratio, res.m12_coverage_ratio) == expected_ratios
            assert res.calibration_summary["m6_prediction_coverage_ratio"] == 0.0
            assert res.calibration_summary["m12_prediction_coverage_ratio"] == 0.0
            assert res.segment_metrics[0]["metrics"]["m6_coverage"] == expected_ratios[0]
            assert res.segment_metrics[0]["metrics"]["m12_coverage"] == expected_ratios[1]

            digests.add(res.mature_population_digest)
            agg_digests.add(res.population_aggregate_digest)

            mc = build_sitescore_opening_outcome_model_card(res)
            receipt = build_sitescore_gate2_receipt(res, model_card=mc)
            verif = verify_sitescore_gate2_receipt(
                receipt, model_card_artifact=mc, dataset_manifest=records,
            )
            assert verif.is_valid is True, verif.errors
            assert verif.reason_code == "RECEIPT_VALIDATED"
            summary = receipt["benchmark_summary"]
            assert (summary["m6_mature_count"], summary["m12_mature_count"]) == expected_counts
            assert (summary["m6_coverage_ratio"], summary["m12_coverage_ratio"]) == expected_ratios
            assert summary["mature_population_digest"] == res.mature_population_digest
            assert summary["population_aggregate_digest"] == res.population_aggregate_digest

        assert len(digests) == 1
        assert len(agg_digests) == 1
        return next(iter(digests)), next(iter(agg_digests))

    dig_dec13, agg_dec13 = _run_group(utc_2026_12_13_variants, (2, 1), (1.0, 0.5))
    dig_dec12, agg_dec12 = _run_group(utc_2026_12_12_variants, (1, 0), (0.5, 0.0))
    assert dig_dec13 != dig_dec12
    assert agg_dec13 != agg_dec12

    # Bidirectional cross-day opened_on comparison:
    # observed_at uses UTC date, while opened_on preserves its authoritative calendar date.
    positive_offset_variants = [
        ("2026-06-17", "2025-12-14"),
        ("2026-06-17T00:00:00+08:00", "2025-12-14T00:00:00+08:00"),
        (
            datetime(2026, 6, 17, 0, 0, tzinfo=timezone(timedelta(hours=8))),
            datetime(2025, 12, 14, 0, 0, tzinfo=timezone(timedelta(hours=8))),
        ),
    ]
    pos_digests = set()
    for m6_open, m12_open in positive_offset_variants:
        pos_records = [
            dict(base_row, store_id="store-a", opened_on=m6_open),
            dict(base_row, store_id="store-b", opened_on=m12_open),
        ]
        res_dec13 = evaluate_sitescore_opening_outcome_benchmark(
            pos_records, observed_at="2026-12-13T00:00:00Z",
        )
        assert (res_dec13.m6_mature_count, res_dec13.m12_mature_count) == (1, 0)
        assert (res_dec13.m6_coverage_ratio, res_dec13.m12_coverage_ratio) == (0.5, 0.0)
        pos_digests.add(res_dec13.mature_population_digest)

        mc_dec13 = build_sitescore_opening_outcome_model_card(res_dec13)
        receipt_dec13 = build_sitescore_gate2_receipt(res_dec13, model_card=mc_dec13)
        verif_dec13 = verify_sitescore_gate2_receipt(
            receipt_dec13, model_card_artifact=mc_dec13, dataset_manifest=pos_records,
        )
        assert verif_dec13.is_valid is True, verif_dec13.errors
        assert verif_dec13.reason_code == "RECEIPT_VALIDATED"

        res_dec14 = evaluate_sitescore_opening_outcome_benchmark(
            pos_records, observed_at="2026-12-14T00:00:00Z",
        )
        assert (res_dec14.m6_mature_count, res_dec14.m12_mature_count) == (2, 1)
    assert len(pos_digests) == 3  # raw opened_on strings/datetimes remain distinct in manifest

    negative_offset_variants = [
        ("2026-06-15", "2025-12-12"),
        ("2026-06-15T20:00:00-04:00", "2025-12-12T20:00:00-04:00"),
        (
            datetime(2026, 6, 15, 20, 0, tzinfo=timezone(timedelta(hours=-4))),
            datetime(2025, 12, 12, 20, 0, tzinfo=timezone(timedelta(hours=-4))),
        ),
    ]
    for m6_open, m12_open in negative_offset_variants:
        neg_records = [
            dict(base_row, store_id="store-a", opened_on=m6_open),
            dict(base_row, store_id="store-b", opened_on=m12_open),
        ]
        res_dec12 = evaluate_sitescore_opening_outcome_benchmark(
            neg_records, observed_at="2026-12-12T16:00:00Z",
        )
        assert (res_dec12.m6_mature_count, res_dec12.m12_mature_count) == (2, 1)
        assert (res_dec12.m6_coverage_ratio, res_dec12.m12_coverage_ratio) == (1.0, 0.5)

        mc_dec12 = build_sitescore_opening_outcome_model_card(res_dec12)
        receipt_dec12 = build_sitescore_gate2_receipt(res_dec12, model_card=mc_dec12)
        verif_dec12 = verify_sitescore_gate2_receipt(
            receipt_dec12, model_card_artifact=mc_dec12, dataset_manifest=neg_records,
        )
        assert verif_dec12.is_valid is True, verif_dec12.errors
        assert verif_dec12.reason_code == "RECEIPT_VALIDATED"

        res_dec11 = evaluate_sitescore_opening_outcome_benchmark(
            neg_records, observed_at="2026-12-11T16:00:00Z",
        )
        assert (res_dec11.m6_mature_count, res_dec11.m12_mature_count) == (1, 0)

    # Naive observed_at preserves literal calendar date
    for naive_obs in ("2026-12-13T00:00:00", datetime(2026, 12, 13, 0, 0)):
        res_naive = evaluate_sitescore_opening_outcome_benchmark(records, observed_at=naive_obs)
        assert (res_naive.m6_mature_count, res_naive.m12_mature_count) == (2, 1)


_NO_MANIFEST_OBSERVED_AT = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def _exact_result(
    segments: tuple[tuple[int, int, str, str], ...],
    *,
    unmatched_revenue: str = "0",
    m6_mature: int | None = None,
    m12_mature: int | None = None,
    horizon_ratio: str = "0.1",
) -> SiteScoreOpeningOutcomeBenchmarkResult:
    """Build a governed, digest-less result from exact (records, matched, MAE, mean revenue) segments."""
    sums = {
        f"FORMAT_{index}": _ExactMaeMetrics(matched, matched * Fraction(mae), matched * Fraction(mean))
        for index, (_, matched, mae, mean) in enumerate(segments)
    }
    main = _ExactMaeMetrics(
        sum(m.count for m in sums.values()),
        sum((m.abs_error_sum for m in sums.values()), Fraction(0)),
        sum((m.realized_revenue_sum for m in sums.values()), Fraction(0)),
    )
    mature = sum(records for records, *_ in segments)
    m6_mature = mature if m6_mature is None else m6_mature
    m12_mature = mature if m12_mature is None else m12_mature
    m6, m12 = (_ExactMaeMetrics(n, n * 100 * Fraction(horizon_ratio), Fraction(n * 100)) for n in (m6_mature, m12_mature))
    evidence = _ExactMaeEvidence(main, m6, m12, Fraction(unmatched_revenue), sums)
    total = evidence.realized_revenue_sum
    unmatched_mean = Fraction(unmatched_revenue) / (mature - main.count) if mature > main.count else Fraction(0)
    coverage = main.count / mature
    return SiteScoreOpeningOutcomeBenchmarkResult(
        observed_count=mature,
        eligible_count=mature,
        mature_label_count=mature,
        m6_coverage_ratio=m6_mature / mature,
        m12_coverage_ratio=m12_mature / mature,
        normalized_mae=main.normalized_mae,
        p80_coverage=coverage,
        prediction_coverage_ratio=coverage,
        interval_bounds_coverage_ratio=coverage,
        matched_prediction_count=main.count,
        m6_mature_count=m6_mature,
        m12_mature_count=m12_mature,
        interval_bounds_count=main.count,
        in_p80_count=main.count,
        matched_mean_y=main.mean_y,
        unmatched_mean_y=float(unmatched_mean),
        realized_revenue_sum=float(total),
        mean_realized_revenue=float(total / mature),
        dataset_snapshot_id="snap-1",
        model_version="candidate-site-view-v2",
        artifact_lineage_id="lin-1",
        provenance="authenticated_governed_records",
        prediction_source_verified=True,
        prediction_receipt_hash="a" * 64,
        segment_metrics=tuple(
            {
                "segment_name": "target_format_code",
                "segment_value": value,
                "record_count": records,
                "metrics": {
                    "mae": float(round(metrics.mae_exact or Fraction(0), 2)),
                    "m6_coverage": round(m6_mature / mature, 4),
                    "m12_coverage": round(m12_mature / mature, 4),
                    "prediction_coverage": round(metrics.count / records, 4),
                },
            }
            for (records, *_), (value, metrics) in zip(segments, sums.items(), strict=True)
        ),
        calibration_summary={
            **evidence.calibration_display(),
            "m6_prediction_coverage_ratio": 1.0,
            "m12_prediction_coverage_ratio": 1.0,
            "matched_mean_realized_revenue": float(round(main.mean_y_exact, 2)),
            "unmatched_mean_realized_revenue": float(round(unmatched_mean, 2)),
            "prediction_coverage_ratio": round(coverage, 4),
            "interval_bounds_coverage_ratio": round(coverage, 4),
            "p80_coverage_ratio": round(coverage, 4),
            "mean_realized_revenue": float(round(total / mature, 2)),
        },
        observed_at=_NO_MANIFEST_OBSERVED_AT.isoformat().replace("+00:00", "Z"),
        _normalized_mae_exact=main.normalized_mae_exact,
        _m6_normalized_mae_exact=m6.normalized_mae_exact,
        _m12_normalized_mae_exact=m12.normalized_mae_exact,
        _exact_mae_evidence=evidence,
    )


def _json_receipt(
    result: SiteScoreOpeningOutcomeBenchmarkResult,
    prediction_receipt: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the card and receipt, then round-trip both through JSON."""
    card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=card, prediction_receipt=prediction_receipt)
    return json.loads(json.dumps(receipt)), json.loads(json.dumps(card.to_dict()))


def _without_digests(result: SiteScoreOpeningOutcomeBenchmarkResult) -> SiteScoreOpeningOutcomeBenchmarkResult:
    """Population digests cannot be confirmed without a manifest, so the verifier requires them absent."""
    return dataclasses.replace(
        result, mature_population_digest="UNAVAILABLE", population_aggregate_digest="UNAVAILABLE",
    )


def _tampered(
    receipt: dict[str, Any],
    card: dict[str, Any],
    changes: dict[tuple[Any, ...], Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Change summary fields wherever the receipt and card repeat them, then rebind every hash."""
    receipt, card = copy.deepcopy((receipt, card))
    for path, value in changes.items():
        for root in (
            receipt["benchmark_summary"], receipt["handback"], receipt["handback"]["outcome_backfill_contract"],
            card, card["metrics_summary"],
        ):
            target = root
            try:
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]]
            except (KeyError, IndexError, TypeError):
                continue
            target[path[-1]] = value
    receipt["benchmark_summary"]["handback_payload"] = copy.deepcopy(receipt["handback"])
    hashes = {
        "handback_hash": compute_handback_sha256(receipt["handback"]),
        "model_card_hash": compute_model_card_sha256(card),
    }
    receipt["artifact_hashes"].update(hashes)
    receipt["integrity"].update(hashes)
    receipt["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(receipt)
    return receipt, card


def test_mixed_population_receipt_precision_and_threshold_verification(monkeypatch):
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, 0, tzinfo=UTC))

    # 1. Mixed-population original receipt round-trip (repeating decimals 2/3, 1/3)
    base_row = dict(
        is_training_eligible=True,
        m6_days=180,
        m12_days=365,
        realized_90d_net_revenue=10,
        realized_180d_net_revenue=20,
        realized_365d_net_revenue=30,
    )
    records = [
        dict(base_row, store_id="s-120", store_age_days=120, m6_days=120, m12_days=120),
        dict(base_row, store_id="s-180", store_age_days=180, m12_days=180),
        dict(base_row, store_id="s-365", store_age_days=365),
    ]
    result = run_benchmark_from_inventory(records=records)
    assert (result.mature_label_count, result.m6_mature_count, result.m12_mature_count) == (3, 2, 1)
    assert result.m6_coverage_ratio == 2 / 3
    assert result.m12_coverage_ratio == 1 / 3

    model_card = build_sitescore_opening_outcome_model_card(result)
    receipt = build_sitescore_gate2_receipt(result, model_card=model_card)
    summary = receipt["benchmark_summary"]
    handback = receipt["handback"]
    mc_dict = model_card.to_dict()

    for container in (summary, handback, summary["handback_payload"], mc_dict["metrics_summary"]):
        assert container["m6_coverage_ratio"] == 0.6667
        assert container["m12_coverage_ratio"] == 0.3333

    verif = verify_sitescore_gate2_receipt(
        receipt, model_card_artifact=model_card, dataset_manifest=records,
    )
    assert verif.is_valid is True, verif.errors
    assert verif.reason_code == "RECEIPT_VALIDATED"

    # 2. Strict verifier still rejects unrounded or drifted ratio copies
    mc_unrounded = copy.deepcopy(mc_dict)
    mc_unrounded["metrics_summary"]["m6_coverage_ratio"] = 2 / 3
    r_mc_drift = copy.deepcopy(receipt)
    new_mc_hash = compute_model_card_sha256(mc_unrounded)
    r_mc_drift["artifact_hashes"]["model_card_hash"] = new_mc_hash
    r_mc_drift["integrity"]["model_card_hash"] = new_mc_hash
    r_mc_drift["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r_mc_drift)
    verif_mc_drift = verify_sitescore_gate2_receipt(
        r_mc_drift, model_card_artifact=mc_unrounded, dataset_manifest=records,
    )
    assert verif_mc_drift.is_valid is False
    assert verif_mc_drift.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("model_card.metrics_summary.m6_coverage_ratio" in err for err in verif_mc_drift.errors)

    r_hb_drift = copy.deepcopy(receipt)
    r_hb_drift["handback"]["m6_coverage_ratio"] = 2 / 3
    r_hb_drift["benchmark_summary"]["handback_payload"]["m6_coverage_ratio"] = 2 / 3
    new_hb_hash = compute_handback_sha256(r_hb_drift["handback"])
    r_hb_drift["artifact_hashes"]["handback_hash"] = new_hb_hash
    r_hb_drift["integrity"]["handback_hash"] = new_hb_hash
    r_hb_drift["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(r_hb_drift)
    verif_hb_drift = verify_sitescore_gate2_receipt(
        r_hb_drift, model_card_artifact=model_card, dataset_manifest=records,
    )
    assert verif_hb_drift.is_valid is False
    assert verif_hb_drift.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("handback.m6_coverage_ratio" in err for err in verif_hb_drift.errors)

    # 3. Exact threshold precision is preserved even when 4-decimal rounding reaches 0.7 from below
    # 0.69999 < 0.70, rounds to 0.7 at 4 decimals
    near_thresh_result = _exact_result(((100_000, 100_000, "10", "100"),), m6_mature=69_999)
    assert near_thresh_result.is_coverage_passed is False
    assert near_thresh_result.is_gate2_passed is False
    assert near_thresh_result.reason_code == "M6_M12_COVERAGE_INSUFFICIENT"
    assert near_thresh_result.to_dict()["m6_coverage_ratio"] == 0.7
    assert near_thresh_result.handback_payload["m6_coverage_ratio"] == 0.7

    near_mc = build_sitescore_opening_outcome_model_card(near_thresh_result)
    assert near_mc.to_dict()["metrics_summary"]["m6_coverage_ratio"] == 0.7
    near_receipt = build_sitescore_gate2_receipt(near_thresh_result, model_card=near_mc)
    near_verif = verify_sitescore_gate2_receipt(near_receipt, model_card_artifact=near_mc)
    assert near_verif.is_valid is True, near_verif.errors
    assert near_verif.reason_code == "RECEIPT_VALIDATED"

    # Forging PASSED/ACTIVE on the same 69999/100000 counts must be rejected
    forged_receipt = copy.deepcopy(near_receipt)
    forged_receipt["gate_status"] = "PASSED"
    forged_receipt["is_governed_disabled"] = False
    forged_receipt["benchmark_summary"]["is_gate2_passed"] = True
    forged_receipt["benchmark_summary"]["status"] = "ACTIVE"
    forged_receipt["benchmark_summary"]["reason_code"] = "GATE2_CRITERIA_MET"
    forged_receipt["handback"]["handback_required"] = False
    forged_receipt["handback"]["governed_disabled"] = False
    forged_receipt["handback"]["reason_code"] = "GATE2_CRITERIA_MET"
    forged_receipt["benchmark_summary"]["handback_payload"] = copy.deepcopy(forged_receipt["handback"])
    forged_hb_hash = compute_handback_sha256(forged_receipt["handback"])
    forged_receipt["artifact_hashes"]["handback_hash"] = forged_hb_hash
    forged_receipt["integrity"]["handback_hash"] = forged_hb_hash
    forged_receipt["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(forged_receipt)
    forged_verif = verify_sitescore_gate2_receipt(forged_receipt, model_card_artifact=near_mc)
    assert forged_verif.is_valid is False
    assert forged_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("is_gate2_passed mismatch" in err for err in forged_verif.errors)


def _forge_active_governed_receipt(
    receipt: dict[str, Any],
    model_card: ModelCard | dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    forged_receipt = copy.deepcopy(receipt)
    forged_mc = copy.deepcopy(model_card.to_dict() if hasattr(model_card, "to_dict") else model_card)
    summary = forged_receipt["benchmark_summary"]
    handback = forged_receipt["handback"]

    forged_receipt["gate_status"] = "PASSED"
    forged_receipt["is_governed_disabled"] = False
    summary["is_gate2_passed"] = True
    summary["status"] = "ACTIVE"
    summary["reason_code"] = "GATE2_CRITERIA_MET"
    handback["handback_required"] = False
    handback["governed_disabled"] = False
    handback["reason_code"] = "GATE2_CRITERIA_MET"
    handback["reasons"] = []
    handback["handback_action"] = "SiteScore opening outcome M6/M12 coverage calibration benchmark passed Gate 2."
    summary["handback_payload"] = copy.deepcopy(handback)

    forged_mc["release_status"] = "DEV"
    hb_hash = compute_handback_sha256(handback)
    mc_hash = compute_model_card_sha256(forged_mc)
    forged_receipt["artifact_hashes"]["handback_hash"] = hb_hash
    forged_receipt["artifact_hashes"]["model_card_hash"] = mc_hash
    forged_receipt["integrity"]["handback_hash"] = hb_hash
    forged_receipt["integrity"]["model_card_hash"] = mc_hash
    forged_receipt["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(forged_receipt)
    return forged_receipt, forged_mc


def test_horizon_prediction_coverage_and_mae_align_across_evaluator_handback_and_verifier(monkeypatch):
    from tests.models.test_sitescore_prediction_source import _generate_valid_prediction_records

    observed_dt = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    observed_at = observed_dt.isoformat().replace("+00:00", "Z")
    _freeze_verifier_clock(monkeypatch, observed_dt)
    immature_open_date = (observed_dt.date() - timedelta(days=120)).isoformat()

    snap = "sitescore-snapshot-2026-07-31-v1"
    ver = "candidate-site-view-v2"
    lin = "sitescore-artifact-sha256-v1"

    def _make_records(count: int = 200, *, with_immature_first: bool = True) -> list[dict[str, Any]]:
        recs = _generate_valid_prediction_records(
            count,
            dataset_snapshot_id=snap,
            model_version=ver,
            artifact_lineage_id=lin,
            include_outcomes=True,
        )
        if with_immature_first:
            recs[0].update(store_age_days=120, m6_days=120, m12_days=120)
            recs[0]["opened_on"] = immature_open_date
            recs[0]["prediction_as_of"] = immature_open_date
        return recs

    def _run_governed(recs: list[dict[str, Any]]):
        pred_receipt = build_sitescore_prediction_source_receipt(
            recs,
            dataset_snapshot_id=snap,
            model_version=ver,
            artifact_lineage_id=lin,
            observed_at=observed_at,
        )
        res = evaluate_sitescore_opening_outcome_benchmark(
            recs,
            prediction_receipt=pred_receipt,
            provenance="authenticated_governed_records",
            dataset_snapshot_id=snap,
            model_version=ver,
            artifact_lineage_id=lin,
            observed_at=observed_at,
        )
        mc = build_sitescore_opening_outcome_model_card(res, version=ver)
        receipt = build_sitescore_gate2_receipt(
            res,
            inventory_version=ver,
            model_card=mc,
            prediction_receipt=pred_receipt,
        )
        verif = verify_sitescore_gate2_receipt(
            receipt,
            model_card_artifact=mc,
            dataset_manifest=recs,
        )
        return res, mc, receipt, verif

    # Control group: excluding record 0 leaves 199 mature M6/M12 labels, all predictions retained -> ACTIVE / PASSED
    ctrl_recs = _make_records(200)
    ctrl_res, ctrl_mc, ctrl_receipt, ctrl_verif = _run_governed(ctrl_recs)
    assert (ctrl_res.mature_label_count, ctrl_res.m6_mature_count, ctrl_res.m12_mature_count) == (200, 199, 199)
    assert ctrl_res.is_gate2_passed is True
    assert ctrl_res.status == "ACTIVE"
    assert ctrl_res.reason_code == "GATE2_CRITERIA_MET"
    assert ctrl_receipt["gate_status"] == "PASSED"
    assert ctrl_receipt["is_governed_disabled"] is False
    assert ctrl_verif.is_valid is True, ctrl_verif.errors
    assert ctrl_verif.reason_code == "RECEIPT_VALIDATED"

    for horizon in ("m6", "m12"):
        h_label = horizon.upper()
        pred_key = f"predicted_{horizon}_revenue"
        real_key = f"realized_{horizon}_net_revenue"

        # Case 1a: Keep horizon predictions only on first 140 of 200; excluding record 0 yields 139/199 < 70%
        cov_recs = _make_records(200)
        for idx in range(140, 200):
            cov_recs[idx].pop(pred_key, None)
        cov_res, cov_mc, cov_receipt, cov_verif = _run_governed(cov_recs)
        assert cov_res.calibration_summary[f"{horizon}_matched_prediction_count"] == 139
        assert cov_res.is_prediction_coverage_passed is False
        assert cov_res.is_gate2_passed is False
        assert cov_res.status == "GOVERNED_DISABLED"
        assert cov_res.reason_code == "PREDICTION_EVIDENCE_MISSING"
        assert cov_receipt["gate_status"] == "REJECTED_GOVERNED_DISABLED"
        assert cov_res.handback_payload["reasons"] == [
            f"{h_label} prediction coverage (69.8%) is below threshold (70.0%)"
        ]
        assert cov_verif.is_valid is True, cov_verif.errors
        assert cov_verif.reason_code == "RECEIPT_VALIDATED"

        # Case 1b: Horizon realized=10000, record 0 pred=10000, others pred=12510 -> normalized MAE 0.251 > 0.25
        mae_hi_recs = _make_records(200)
        for idx, rec in enumerate(mae_hi_recs):
            rec[real_key] = 10000.0
            rec[pred_key] = 10000.0 if idx == 0 else 12510.0
        mae_hi_res, mae_hi_mc, mae_hi_receipt, mae_hi_verif = _run_governed(mae_hi_recs)
        assert mae_hi_res.calibration_summary[f"{horizon}_normalized_mae"] == 0.251
        assert mae_hi_res.is_mae_passed is False
        assert mae_hi_res.is_gate2_passed is False
        assert mae_hi_res.status == "GOVERNED_DISABLED"
        assert mae_hi_res.reason_code == "NORMALIZED_MAE_EXCEEDED"
        assert mae_hi_res.handback_payload["reasons"] == [
            f"{h_label} normalized MAE (0.251) exceeds maximum threshold (0.250)"
        ]
        assert mae_hi_verif.is_valid is True, mae_hi_verif.errors
        assert mae_hi_verif.reason_code == "RECEIPT_VALIDATED"

        # Case 2: Horizon realized=10000, preds 12800, 12501, rest 12500 -> unrounded 497501/1990000 > 0.25 (rounds to 0.25)
        mae_edge_recs = _make_records(200)
        for idx, rec in enumerate(mae_edge_recs):
            rec[real_key] = 10000.0
            if idx == 0:
                rec[pred_key] = 12800.0
            elif idx == 1:
                rec[pred_key] = 12501.0
            else:
                rec[pred_key] = 12500.0
        mae_edge_res, mae_edge_mc, mae_edge_receipt, mae_edge_verif = _run_governed(mae_edge_recs)
        assert mae_edge_res.calibration_summary[f"{horizon}_normalized_mae"] == 0.25
        assert math.isclose(getattr(mae_edge_res, f"{horizon}_normalized_mae"), 497501 / 1990000, rel_tol=0.0, abs_tol=1e-12)
        assert getattr(mae_edge_res, f"{horizon}_normalized_mae") > 0.25
        assert mae_edge_res.is_mae_passed is False
        assert mae_edge_res.is_gate2_passed is False
        assert mae_edge_res.status == "GOVERNED_DISABLED"
        assert mae_edge_res.reason_code == "NORMALIZED_MAE_EXCEEDED"
        assert mae_edge_receipt["gate_status"] == "REJECTED_GOVERNED_DISABLED"
        assert mae_edge_res.handback_payload["reasons"] == [
            f"{h_label} normalized MAE (0.250) exceeds maximum threshold (0.250)"
        ]
        assert mae_edge_verif.is_valid is True, mae_edge_verif.errors
        assert mae_edge_verif.reason_code == "RECEIPT_VALIDATED"

        forged_mae_receipt, forged_mae_mc = _forge_active_governed_receipt(mae_edge_receipt, mae_edge_mc)
        forged_mae_verif = verify_sitescore_gate2_receipt(
            forged_mae_receipt,
            model_card_artifact=forged_mae_mc,
            dataset_manifest=mae_edge_recs,
        )
        assert forged_mae_verif.is_valid is False
        assert forged_mae_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any("is_gate2_passed mismatch" in err for err in forged_mae_verif.errors)

        # Case 3: Horizon prediction coverage rounds to 0.70 from below (1402/2003 = 0.699950... < 0.70)
        cov_edge_recs = _make_records(2004)
        for idx in range(1403, 2004):
            cov_edge_recs[idx].pop(pred_key, None)
        cov_edge_res, cov_edge_mc, cov_edge_receipt, cov_edge_verif = _run_governed(cov_edge_recs)
        assert cov_edge_res.calibration_summary[f"{horizon}_matched_prediction_count"] == 1402
        assert cov_edge_res.calibration_summary[f"{horizon}_prediction_coverage_ratio"] == 0.7
        assert getattr(cov_edge_res, f"{horizon}_prediction_coverage_ratio") == 1402 / 2003
        assert cov_edge_res.is_prediction_coverage_passed is False
        assert cov_edge_res.is_gate2_passed is False
        assert cov_edge_res.reason_code == "PREDICTION_EVIDENCE_MISSING"
        assert cov_edge_res.handback_payload["reasons"] == [
            f"{h_label} prediction coverage (70.0%) is below threshold (70.0%)"
        ]
        assert cov_edge_verif.is_valid is True, cov_edge_verif.errors
        assert cov_edge_verif.reason_code == "RECEIPT_VALIDATED"

        forged_cov_receipt, forged_cov_mc = _forge_active_governed_receipt(cov_edge_receipt, cov_edge_mc)
        forged_cov_verif = verify_sitescore_gate2_receipt(
            forged_cov_receipt,
            model_card_artifact=forged_cov_mc,
            dataset_manifest=cov_edge_recs,
        )
        assert forged_cov_verif.is_valid is False
        assert forged_cov_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any("is_gate2_passed mismatch" in err for err in forged_cov_verif.errors)

        # No-manifest verifier path derives the same exact horizon coverage from the receipt's own evidence
        no_manifest_res = _without_digests(cov_edge_res)
        assert no_manifest_res.is_prediction_coverage_passed is False
        assert no_manifest_res.reason_code == "PREDICTION_EVIDENCE_MISSING"
        no_manifest_mc = build_sitescore_opening_outcome_model_card(no_manifest_res, version=ver)
        no_manifest_receipt = build_sitescore_gate2_receipt(
            no_manifest_res,
            inventory_version=ver,
            model_card=no_manifest_mc,
        )
        no_manifest_verif = verify_sitescore_gate2_receipt(
            no_manifest_receipt,
            model_card_artifact=no_manifest_mc,
        )
        assert no_manifest_verif.is_valid is True, no_manifest_verif.errors
        assert no_manifest_verif.reason_code == "RECEIPT_VALIDATED"

        forged_no_manifest_receipt, forged_no_manifest_mc = _forge_active_governed_receipt(
            no_manifest_receipt,
            no_manifest_mc,
        )
        forged_no_manifest_verif = verify_sitescore_gate2_receipt(
            forged_no_manifest_receipt,
            model_card_artifact=forged_no_manifest_mc,
        )
        assert forged_no_manifest_verif.is_valid is False
        assert forged_no_manifest_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any("is_gate2_passed mismatch" in err for err in forged_no_manifest_verif.errors)

        # Case 4: Exact passing boundaries (140/200 == 0.70 coverage and 0.25 normalized MAE) pass Gate 2
        pass_edge_recs = _make_records(200, with_immature_first=False)
        for idx, rec in enumerate(pass_edge_recs):
            rec[real_key] = 10000.0
            if idx < 140:
                rec[pred_key] = 12500.0
            else:
                rec.pop(pred_key, None)
        pass_edge_res, _, pass_edge_receipt, pass_edge_verif = _run_governed(pass_edge_recs)
        assert pass_edge_res.calibration_summary[f"{horizon}_prediction_coverage_ratio"] == 0.7
        assert pass_edge_res.calibration_summary[f"{horizon}_normalized_mae"] == 0.25
        assert pass_edge_res.is_gate2_passed is True
        assert pass_edge_res.status == "ACTIVE"
        assert pass_edge_res.reason_code == "GATE2_CRITERIA_MET"
        assert pass_edge_receipt["gate_status"] == "PASSED"
        assert pass_edge_verif.is_valid is True, pass_edge_verif.errors
        assert pass_edge_verif.reason_code == "RECEIPT_VALIDATED"

        # Case 5: Decimal monetary amounts yielding exact 0.25 normalized MAE (1000000.08 vs 1250000.10) pass Gate 2
        dec_eq_recs = _make_records(200)
        for rec in dec_eq_recs:
            rec[real_key] = 1000000.08
            rec[pred_key] = 1250000.10
        dec_eq_res, _, dec_eq_receipt, dec_eq_verif = _run_governed(dec_eq_recs)
        assert (dec_eq_res.mature_label_count, dec_eq_res.m6_mature_count, dec_eq_res.m12_mature_count) == (200, 199, 199)
        assert dec_eq_res.calibration_summary[f"{horizon}_matched_prediction_count"] == 199
        assert dec_eq_res.calibration_summary[f"measured_{horizon}_mae"] == 250000.02
        assert dec_eq_res.calibration_summary[f"{horizon}_normalized_mae"] == 0.25
        assert getattr(dec_eq_res, f"{horizon}_normalized_mae") == 0.25
        assert dec_eq_res.is_mae_passed is True
        assert dec_eq_res.is_gate2_passed is True
        assert dec_eq_res.status == "ACTIVE"
        assert dec_eq_res.reason_code == "GATE2_CRITERIA_MET"
        assert dec_eq_receipt["gate_status"] == "PASSED"
        assert dec_eq_receipt["is_governed_disabled"] is False
        assert dec_eq_verif.is_valid is True, dec_eq_verif.errors
        assert dec_eq_verif.reason_code == "RECEIPT_VALIDATED"

        # Case 6: Decimal monetary amounts slightly over 0.25 (1000000.08 vs 1250000.11) still fail Gate 2
        dec_over_recs = _make_records(200)
        for rec in dec_over_recs:
            rec[real_key] = 1000000.08
            rec[pred_key] = 1250000.11
        dec_over_res, dec_over_mc, dec_over_receipt, dec_over_verif = _run_governed(dec_over_recs)
        assert (dec_over_res.mature_label_count, dec_over_res.m6_mature_count, dec_over_res.m12_mature_count) == (200, 199, 199)
        assert dec_over_res.calibration_summary[f"{horizon}_matched_prediction_count"] == 199
        assert dec_over_res.calibration_summary[f"measured_{horizon}_mae"] == 250000.03
        assert dec_over_res.calibration_summary[f"{horizon}_normalized_mae"] == 0.25
        assert getattr(dec_over_res, f"{horizon}_normalized_mae") > 0.25
        assert dec_over_res.is_mae_passed is False
        assert dec_over_res.is_gate2_passed is False
        assert dec_over_res.status == "GOVERNED_DISABLED"
        assert dec_over_res.reason_code == "NORMALIZED_MAE_EXCEEDED"
        assert dec_over_receipt["gate_status"] == "REJECTED_GOVERNED_DISABLED"
        assert dec_over_receipt["is_governed_disabled"] is True
        assert dec_over_res.handback_payload["reasons"] == [
            f"{h_label} normalized MAE (0.250) exceeds maximum threshold (0.250)"
        ]
        assert dec_over_verif.is_valid is True, dec_over_verif.errors
        assert dec_over_verif.reason_code == "RECEIPT_VALIDATED"

        forged_dec_over_receipt, forged_dec_over_mc = _forge_active_governed_receipt(dec_over_receipt, dec_over_mc)
        forged_dec_over_verif = verify_sitescore_gate2_receipt(
            forged_dec_over_receipt,
            model_card_artifact=forged_dec_over_mc,
            dataset_manifest=dec_over_recs,
        )
        assert forged_dec_over_verif.is_valid is False
        assert forged_dec_over_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any("is_gate2_passed mismatch" in err for err in forged_dec_over_verif.errors)

    # 90d decimal exact-boundary check (1000000.08 vs 1250000.10 passes; 1000000.08 vs 1250000.11 fails)
    d90_eq_recs = _make_records(200)
    for rec in d90_eq_recs:
        rec["realized_90d_net_revenue"] = 1000000.08
        rec["predicted_revenue"] = 1250000.10
        rec["p10"] = 900000.0
        rec["p50"] = 1250000.10
        rec["p90"] = 1300000.0
    d90_eq_res, _, d90_eq_receipt, d90_eq_verif = _run_governed(d90_eq_recs)
    assert d90_eq_res.calibration_summary["measured_90d_mae"] == 250000.02
    assert d90_eq_res.normalized_mae == 0.25
    assert d90_eq_res.is_mae_passed is True
    assert d90_eq_res.is_gate2_passed is True
    assert d90_eq_res.reason_code == "GATE2_CRITERIA_MET"
    assert d90_eq_receipt["gate_status"] == "PASSED"
    assert d90_eq_verif.is_valid is True, d90_eq_verif.errors
    assert d90_eq_verif.reason_code == "RECEIPT_VALIDATED"

    d90_over_recs = _make_records(200)
    for rec in d90_over_recs:
        rec["realized_90d_net_revenue"] = 1000000.08
        rec["predicted_revenue"] = 1250000.11
        rec["p10"] = 900000.0
        rec["p50"] = 1250000.11
        rec["p90"] = 1300000.0
    d90_over_res, d90_over_mc, d90_over_receipt, d90_over_verif = _run_governed(d90_over_recs)
    assert d90_over_res.calibration_summary["measured_90d_mae"] == 250000.03
    assert d90_over_res.normalized_mae > 0.25
    assert d90_over_res.is_mae_passed is False
    assert d90_over_res.is_gate2_passed is False
    assert d90_over_res.reason_code == "NORMALIZED_MAE_EXCEEDED"
    assert d90_over_receipt["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert d90_over_res.handback_payload["reasons"] == [
        "Normalized MAE (0.250) exceeds maximum threshold (0.250)"
    ]
    assert d90_over_verif.is_valid is True, d90_over_verif.errors
    assert d90_over_verif.reason_code == "RECEIPT_VALIDATED"

    forged_d90_receipt, forged_d90_mc = _forge_active_governed_receipt(d90_over_receipt, d90_over_mc)
    forged_d90_verif = verify_sitescore_gate2_receipt(
        forged_d90_receipt,
        model_card_artifact=forged_d90_mc,
        dataset_manifest=d90_over_recs,
    )
    assert forged_d90_verif.is_valid is False
    assert forged_d90_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("is_gate2_passed mismatch" in err for err in forged_d90_verif.errors)


def test_monetary_aggregate_precision_and_receipt_roundtrip(monkeypatch):
    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, 0, tzinfo=UTC))

    # 1. Exact 6-record Reopen #6 reproducer via run_benchmark_from_inventory (mean 600.15 / 6 = 100.025 -> 100.02)
    records = [
        {
            "store_id": str(i),
            "is_training_eligible": True,
            "store_age_days": 120 if i == 0 else 365,
            "m6_days": 120 if i == 0 else 180,
            "m12_days": 120 if i == 0 else 365,
            "realized_90d_net_revenue": 100.15 if i == 5 else 100.00,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 300.0,
            "predicted_revenue": 0.0,
        }
        for i in range(6)
    ]
    res = run_benchmark_from_inventory(records=records)
    assert (res.mature_label_count, res.matched_prediction_count, res.m6_mature_count, res.m12_mature_count) == (6, 6, 5, 5)
    assert res.matched_mean_y == 100.025
    assert res.mean_realized_revenue == 100.025
    assert res.realized_revenue_sum == 600.15

    mc = build_sitescore_opening_outcome_model_card(res)
    receipt = build_sitescore_gate2_receipt(res, model_card=mc)
    receipt_rt = json.loads(json.dumps(receipt))
    mc_rt = json.loads(json.dumps(mc.to_dict()))

    summary_rt = receipt_rt["benchmark_summary"]
    hb_rt = receipt_rt["handback"]
    assert summary_rt["realized_revenue_sum"] == 600.15
    assert hb_rt["realized_revenue_sum"] == 600.15
    assert summary_rt["matched_mean_y"] == 100.02
    assert summary_rt["mean_realized_revenue"] == 100.02
    assert hb_rt["matched_mean_y"] == 100.02
    assert hb_rt["mean_realized_revenue"] == 100.02
    assert summary_rt["calibration_summary"]["matched_mean_realized_revenue"] == 100.02
    assert summary_rt["calibration_summary"]["mean_realized_revenue"] == 100.02
    assert summary_rt["calibration_summary"]["measured_90d_mae"] == 100.02
    assert summary_rt["segment_metrics"][0]["metrics"]["mae"] == 100.02

    verif = verify_sitescore_gate2_receipt(receipt_rt, model_card_artifact=mc_rt, dataset_manifest=records)
    assert verif.is_valid is True, verif.errors
    assert verif.reason_code == "RECEIPT_VALIDATED"

    # Tampering mean_realized_revenue to 100.03 with recomputed hashes must still fail strictly
    tampered_receipt = copy.deepcopy(receipt_rt)
    tampered_mc = copy.deepcopy(mc_rt)
    tampered_receipt["benchmark_summary"]["mean_realized_revenue"] = 100.03
    tampered_receipt["handback"]["mean_realized_revenue"] = 100.03
    tampered_receipt["benchmark_summary"]["handback_payload"]["mean_realized_revenue"] = 100.03
    tampered_receipt["benchmark_summary"]["calibration_summary"]["mean_realized_revenue"] = 100.03
    tampered_receipt["handback"]["handback_required"] = True
    tampered_hb_hash = compute_handback_sha256(tampered_receipt["handback"])
    tampered_mc["calibration_summary"]["mean_realized_revenue"] = 100.03
    tampered_mc_hash = compute_model_card_sha256(tampered_mc)
    tampered_receipt["artifact_hashes"]["handback_hash"] = tampered_hb_hash
    tampered_receipt["artifact_hashes"]["model_card_hash"] = tampered_mc_hash
    tampered_receipt["integrity"]["handback_hash"] = tampered_hb_hash
    tampered_receipt["integrity"]["model_card_hash"] = tampered_mc_hash
    tampered_receipt["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(tampered_receipt)
    tampered_verif = verify_sitescore_gate2_receipt(
        tampered_receipt, model_card_artifact=tampered_mc, dataset_manifest=records,
    )
    assert tampered_verif.is_valid is False
    assert tampered_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    # 2a. Mixed matched/unmatched half-cent rounding: 4 matched (mean 100.025 -> 100.02) + 4 unmatched (mean 200.025 -> 200.02)
    mixed_records = [
        {
            "store_id": f"m-{i}",
            "is_training_eligible": True,
            "store_age_days": 365,
            "m6_days": 180,
            "m12_days": 365,
            "realized_90d_net_revenue": 100.10 if i == 3 else 100.00,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 300.0,
            "predicted_revenue": 0.0,
        }
        for i in range(4)
    ] + [
        {
            "store_id": f"u-{i}",
            "is_training_eligible": True,
            "store_age_days": 365,
            "m6_days": 180,
            "m12_days": 365,
            "realized_90d_net_revenue": 200.10 if i == 3 else 200.00,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 300.0,
            "predicted_revenue": None,
        }
        for i in range(4)
    ]
    mixed_res = run_benchmark_from_inventory(records=mixed_records)
    mixed_mc = build_sitescore_opening_outcome_model_card(mixed_res)
    mixed_receipt = build_sitescore_gate2_receipt(mixed_res, model_card=mixed_mc)
    mixed_receipt_rt = json.loads(json.dumps(mixed_receipt))
    mixed_mc_rt = json.loads(json.dumps(mixed_mc.to_dict()))
    assert mixed_receipt_rt["benchmark_summary"]["matched_mean_y"] == 100.02
    assert mixed_receipt_rt["benchmark_summary"]["unmatched_mean_y"] == 200.02
    assert mixed_receipt_rt["benchmark_summary"]["realized_revenue_sum"] == 1200.20
    assert mixed_receipt_rt["benchmark_summary"]["mean_realized_revenue"] == 150.02
    mixed_verif = verify_sitescore_gate2_receipt(
        mixed_receipt_rt, model_card_artifact=mixed_mc_rt, dataset_manifest=mixed_records,
    )
    assert mixed_verif.is_valid is True, mixed_verif.errors
    assert mixed_verif.reason_code == "RECEIPT_VALIDATED"

    # 2b. Exact 0.05 sum-recomputation boundary: 10 matched ([20.00]*9 + [20.25], sum=200.25, mean=20.025 -> 20.02, 20.02*10=200.20)
    boundary_records = [
        {
            "store_id": f"b-{i}",
            "is_training_eligible": True,
            "store_age_days": 365,
            "m6_days": 180,
            "m12_days": 365,
            "realized_90d_net_revenue": 20.25 if i == 9 else 20.00,
            "realized_180d_net_revenue": 200.0,
            "realized_365d_net_revenue": 300.0,
            "predicted_revenue": 0.0,
        }
        for i in range(10)
    ]
    boundary_res = run_benchmark_from_inventory(records=boundary_records)
    boundary_mc = build_sitescore_opening_outcome_model_card(boundary_res)
    boundary_receipt = build_sitescore_gate2_receipt(boundary_res, model_card=boundary_mc)
    boundary_receipt_rt = json.loads(json.dumps(boundary_receipt))
    boundary_mc_rt = json.loads(json.dumps(boundary_mc.to_dict()))
    assert boundary_receipt_rt["benchmark_summary"]["realized_revenue_sum"] == 200.25
    assert boundary_receipt_rt["benchmark_summary"]["matched_mean_y"] == 20.02
    assert boundary_receipt_rt["benchmark_summary"]["mean_realized_revenue"] == 20.02
    boundary_verif = verify_sitescore_gate2_receipt(
        boundary_receipt_rt, model_card_artifact=boundary_mc_rt, dataset_manifest=boundary_records,
    )
    assert boundary_verif.is_valid is True, boundary_verif.errors
    assert boundary_verif.reason_code == "RECEIPT_VALIDATED"


def test_mixed_population_manifest_sum_recomputation_and_tamper_rejection(monkeypatch):
    from models.sitescore.opening_outcome import compute_population_aggregate_digest

    _freeze_verifier_clock(monkeypatch, datetime(2026, 12, 13, 12, 0, tzinfo=UTC))

    def _tamper_realized_revenue_sum(
        receipt_obj: dict[str, Any],
        mc_obj: dict[str, Any],
        new_sum: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        tampered_rec = copy.deepcopy(receipt_obj)
        tampered_mc = copy.deepcopy(mc_obj)
        summary = tampered_rec["benchmark_summary"]
        handback = tampered_rec["handback"]

        summary["realized_revenue_sum"] = new_sum
        handback["realized_revenue_sum"] = new_sum

        new_agg_dig = compute_population_aggregate_digest(
            summary["mature_population_digest"],
            summary["mature_label_count"],
            summary["matched_prediction_count"],
            new_sum,
            summary["matched_mean_y"],
            summary["unmatched_mean_y"],
        )
        summary["population_aggregate_digest"] = new_agg_dig
        handback["population_aggregate_digest"] = new_agg_dig
        handback["outcome_backfill_contract"]["population_aggregate_digest"] = new_agg_dig
        summary["handback_payload"] = copy.deepcopy(handback)

        hb_hash = compute_handback_sha256(handback)
        mc_hash = compute_model_card_sha256(tampered_mc)
        tampered_rec["artifact_hashes"]["handback_hash"] = hb_hash
        tampered_rec["artifact_hashes"]["model_card_hash"] = mc_hash
        tampered_rec["integrity"]["handback_hash"] = hb_hash
        tampered_rec["integrity"]["model_card_hash"] = mc_hash
        tampered_rec["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(tampered_rec)
        return tampered_rec, tampered_mc

    # 1. 200-record mixed population reproducer (matched 10.025 -> 10.02, unmatched 20.025 -> 20.02, sum 3005.00 vs 3004.00)
    records_200 = [
        {
            "store_id": str(i),
            "is_training_eligible": True,
            "store_age_days": 120 if i == 0 else 365,
            "m6_days": 120 if i == 0 else 180,
            "m12_days": 120 if i == 0 else 365,
            "realized_90d_net_revenue": (12.50 if i == 99 else 10.00) if i < 100 else (22.50 if i == 199 else 20.00),
            "realized_180d_net_revenue": 200,
            "realized_365d_net_revenue": 300,
            "predicted_revenue": 0 if i < 100 else None,
        }
        for i in range(200)
    ]
    res_200 = run_benchmark_from_inventory(records=records_200)
    assert (
        res_200.mature_label_count,
        res_200.matched_prediction_count,
        res_200.m6_mature_count,
        res_200.m12_mature_count,
    ) == (200, 100, 199, 199)

    mc_200 = build_sitescore_opening_outcome_model_card(res_200)
    rec_200 = build_sitescore_gate2_receipt(res_200, model_card=mc_200)
    rec_200_rt = json.loads(json.dumps(rec_200))
    mc_200_rt = json.loads(json.dumps(mc_200.to_dict()))
    assert rec_200_rt["benchmark_summary"]["matched_mean_y"] == 10.02
    assert rec_200_rt["benchmark_summary"]["unmatched_mean_y"] == 20.02
    assert rec_200_rt["benchmark_summary"]["realized_revenue_sum"] == 3005.0
    assert rec_200_rt["benchmark_summary"]["mean_realized_revenue"] == 15.02

    verif_200 = verify_sitescore_gate2_receipt(
        rec_200_rt, model_card_artifact=mc_200_rt, dataset_manifest=records_200,
    )
    assert verif_200.is_valid is True, verif_200.errors
    assert verif_200.reason_code == "RECEIPT_VALIDATED"

    # 2. 6+6 mixed population reproducer (matched 100.025 -> 100.02, unmatched 200.025 -> 200.02, sum 1800.30 vs 1800.24)
    records_12 = [
        {
            "store_id": str(i),
            "is_training_eligible": True,
            "store_age_days": 120 if i == 0 else 365,
            "m6_days": 120 if i == 0 else 180,
            "m12_days": 120 if i == 0 else 365,
            "realized_90d_net_revenue": (100.15 if i == 5 else 100.00) if i < 6 else (200.15 if i == 11 else 200.00),
            "realized_180d_net_revenue": 200,
            "realized_365d_net_revenue": 300,
            "predicted_revenue": 0 if i < 6 else None,
        }
        for i in range(12)
    ]
    res_12 = run_benchmark_from_inventory(records=records_12)
    assert (
        res_12.mature_label_count,
        res_12.matched_prediction_count,
        res_12.m6_mature_count,
        res_12.m12_mature_count,
    ) == (12, 6, 11, 11)

    mc_12 = build_sitescore_opening_outcome_model_card(res_12)
    rec_12 = build_sitescore_gate2_receipt(res_12, model_card=mc_12)
    rec_12_rt = json.loads(json.dumps(rec_12))
    mc_12_rt = json.loads(json.dumps(mc_12.to_dict()))
    assert rec_12_rt["benchmark_summary"]["matched_mean_y"] == 100.02
    assert rec_12_rt["benchmark_summary"]["unmatched_mean_y"] == 200.02
    assert rec_12_rt["benchmark_summary"]["realized_revenue_sum"] == 1800.3
    assert rec_12_rt["benchmark_summary"]["mean_realized_revenue"] == 150.02

    verif_12 = verify_sitescore_gate2_receipt(
        rec_12_rt, model_card_artifact=mc_12_rt, dataset_manifest=records_12,
    )
    assert verif_12.is_valid is True, verif_12.errors
    assert verif_12.reason_code == "RECEIPT_VALIDATED"

    # 3. Tampered realized_revenue_sum must be rejected strictly on both 200-record and 12-record manifests
    for bad_sum_200 in (3005.01, 3004.00):
        tampered_200, tampered_mc_200 = _tamper_realized_revenue_sum(rec_200_rt, mc_200_rt, bad_sum_200)
        tampered_verif_200 = verify_sitescore_gate2_receipt(
            tampered_200, model_card_artifact=tampered_mc_200, dataset_manifest=records_200,
        )
        assert tampered_verif_200.is_valid is False
        assert tampered_verif_200.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any("summary.realized_revenue_sum" in err for err in tampered_verif_200.errors)
        assert any("population_aggregate_digest mismatch" in err for err in tampered_verif_200.errors)
        assert any("drifts from expected sum" in err for err in tampered_verif_200.errors)

    for bad_sum_12 in (1800.24, 1800.31):
        tampered_12, tampered_mc_12 = _tamper_realized_revenue_sum(rec_12_rt, mc_12_rt, bad_sum_12)
        tampered_verif_12 = verify_sitescore_gate2_receipt(
            tampered_12, model_card_artifact=tampered_mc_12, dataset_manifest=records_12,
        )
        assert tampered_verif_12.is_valid is False
        assert tampered_verif_12.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any("summary.realized_revenue_sum" in err for err in tampered_verif_12.errors)
        assert any("drifts from expected sum" in err for err in tampered_verif_12.errors)


def test_exact_90d_mae_zero_denominator_and_segment_mae_receipt_verification(monkeypatch):
    from tests.models.test_sitescore_prediction_source import _generate_valid_prediction_records

    observed_dt = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    observed_at = observed_dt.isoformat().replace("+00:00", "Z")
    _freeze_verifier_clock(monkeypatch, observed_dt)
    immature_open_date = (observed_dt.date() - timedelta(days=120)).isoformat()

    snap = "sitescore-snapshot-2026-07-31-v1"
    ver = "candidate-site-view-v2"
    lin = "sitescore-artifact-sha256-v1"

    def _rebind(receipt_obj: dict[str, Any], mc_obj: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        rec = copy.deepcopy(receipt_obj)
        mc_copy = copy.deepcopy(mc_obj)
        rec["benchmark_summary"]["handback_payload"] = copy.deepcopy(rec["handback"])
        hb_hash = compute_handback_sha256(rec["handback"])
        mc_hash = compute_model_card_sha256(mc_copy)
        rec["artifact_hashes"]["handback_hash"] = hb_hash
        rec["artifact_hashes"]["model_card_hash"] = mc_hash
        rec["integrity"]["handback_hash"] = hb_hash
        rec["integrity"]["model_card_hash"] = mc_hash
        rec["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(rec)
        return rec, mc_copy

    def _set_measured_90d_mae(
        receipt_obj: dict[str, Any], mc_obj: dict[str, Any], value: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        rec = copy.deepcopy(receipt_obj)
        mc_copy = copy.deepcopy(mc_obj)
        rec["benchmark_summary"]["calibration_summary"]["measured_90d_mae"] = value
        mc_copy["calibration_summary"]["measured_90d_mae"] = value
        return _rebind(rec, mc_copy)

    def _set_segment_mae(
        receipt_obj: dict[str, Any], mc_obj: dict[str, Any], value: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        rec = copy.deepcopy(receipt_obj)
        mc_copy = copy.deepcopy(mc_obj)
        rec["benchmark_summary"]["segment_metrics"][0]["metrics"]["mae"] = value
        mc_copy["segment_metrics"][0]["metrics"]["mae"] = value
        return _rebind(rec, mc_copy)

    # 1. Reopen #8 Case 1: tiny non-zero matched_mean_y (0.005 rounds to 0.00) with non-zero MAE (0.01)
    tiny_records = [
        {
            "store_id": "0",
            "is_training_eligible": True,
            "store_age_days": 120,
            "m6_days": 120,
            "m12_days": 120,
            "realized_90d_net_revenue": 0,
            "realized_180d_net_revenue": 20,
            "realized_365d_net_revenue": 30,
            "predicted_revenue": 0.01,
        },
        {
            "store_id": "1",
            "is_training_eligible": True,
            "store_age_days": 365,
            "m6_days": 180,
            "m12_days": 365,
            "realized_90d_net_revenue": 0.01,
            "realized_180d_net_revenue": 20,
            "realized_365d_net_revenue": 30,
            "predicted_revenue": 0.02,
        },
    ]
    tiny_res = run_benchmark_from_inventory(records=tiny_records)
    assert (tiny_res.m6_mature_count, tiny_res.m12_mature_count) == (1, 1)
    tiny_mc = build_sitescore_opening_outcome_model_card(tiny_res)
    tiny_receipt = build_sitescore_gate2_receipt(tiny_res, model_card=tiny_mc)
    tiny_receipt_rt = json.loads(json.dumps(tiny_receipt))
    tiny_mc_rt = json.loads(json.dumps(tiny_mc.to_dict()))
    assert tiny_receipt_rt["benchmark_summary"]["matched_mean_y"] == 0.0
    assert tiny_receipt_rt["benchmark_summary"]["calibration_summary"]["measured_90d_mae"] == 0.01
    assert tiny_receipt_rt["benchmark_summary"]["normalized_mae"] == 2.0

    tiny_verif = verify_sitescore_gate2_receipt(
        tiny_receipt_rt, model_card_artifact=tiny_mc_rt, dataset_manifest=tiny_records,
    )
    assert tiny_verif.is_valid is True, tiny_verif.errors
    assert tiny_verif.reason_code == "RECEIPT_VALIDATED"

    tiny_tampered_mae, tiny_tampered_mc = _set_measured_90d_mae(tiny_receipt_rt, tiny_mc_rt, 0.02)
    tiny_tampered_verif = verify_sitescore_gate2_receipt(
        tiny_tampered_mae, model_card_artifact=tiny_tampered_mc, dataset_manifest=tiny_records,
    )
    assert tiny_tampered_verif.is_valid is False
    assert tiny_tampered_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("measured_90d_mae" in err for err in tiny_tampered_verif.errors)

    tiny_tampered_manifest = copy.deepcopy(tiny_records)
    tiny_tampered_manifest[0]["realized_90d_net_revenue"] = 0.01
    tiny_manifest_verif = verify_sitescore_gate2_receipt(
        tiny_receipt_rt, model_card_artifact=tiny_mc_rt, dataset_manifest=tiny_tampered_manifest,
    )
    assert tiny_manifest_verif.is_valid is False
    assert tiny_manifest_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    # 2. Reopen #8 Case 2: active governed path where 4-decimal normalized_mae * mean differs > 0.05 from exact main MAE
    active_records = _generate_valid_prediction_records(
        200,
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        include_outcomes=True,
    )
    for idx, rec in enumerate(active_records):
        pred = 12000.06 if idx % 2 == 0 else 12000.05
        rec["realized_90d_net_revenue"] = 10000
        rec["predicted_revenue"] = pred
        rec["p50"] = pred
        rec["p10"] = 9000
        rec["p90"] = 13000
    active_records[0].update(store_age_days=120, m6_days=120, m12_days=120)
    active_records[0]["opened_on"] = immature_open_date
    active_records[0]["prediction_as_of"] = immature_open_date

    active_pred_receipt = build_sitescore_prediction_source_receipt(
        active_records,
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        observed_at=observed_at,
    )
    active_res = evaluate_sitescore_opening_outcome_benchmark(
        active_records,
        prediction_receipt=active_pred_receipt,
        provenance="authenticated_governed_records",
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        observed_at=observed_at,
    )
    assert active_res.prediction_source_verified is True
    assert (active_res.m6_mature_count, active_res.m12_mature_count) == (199, 199)
    assert active_res.is_gate2_passed is True

    active_mc = build_sitescore_opening_outcome_model_card(active_res, version=ver)
    active_receipt = build_sitescore_gate2_receipt(
        active_res, inventory_version=ver, model_card=active_mc, prediction_receipt=active_pred_receipt,
    )
    active_receipt_rt = json.loads(json.dumps(active_receipt))
    active_mc_rt = json.loads(json.dumps(active_mc.to_dict()))
    assert active_receipt_rt["gate_status"] == "PASSED"
    assert active_receipt_rt["benchmark_summary"]["normalized_mae"] == 0.2
    assert active_receipt_rt["benchmark_summary"]["calibration_summary"]["measured_90d_mae"] == 2000.06
    assert active_receipt_rt["benchmark_summary"]["segment_metrics"][0]["metrics"]["mae"] == 2000.06

    active_verif = verify_sitescore_gate2_receipt(
        active_receipt_rt, model_card_artifact=active_mc_rt, dataset_manifest=active_records,
    )
    assert active_verif.is_valid is True, active_verif.errors
    assert active_verif.reason_code == "RECEIPT_VALIDATED"

    for bad_seg_mae in (2000.00, 2000.07):
        tampered_seg_rec, tampered_seg_mc = _set_segment_mae(active_receipt_rt, active_mc_rt, bad_seg_mae)
        tampered_seg_verif = verify_sitescore_gate2_receipt(
            tampered_seg_rec, model_card_artifact=tampered_seg_mc, dataset_manifest=active_records,
        )
        assert tampered_seg_verif.is_valid is False
        assert tampered_seg_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any("weighted segment MAE" in err or "drifts from authoritative dataset manifest" in err for err in tampered_seg_verif.errors)

    tampered_90d_rec, tampered_90d_mc = _set_measured_90d_mae(active_receipt_rt, active_mc_rt, 2000.00)
    tampered_90d_verif = verify_sitescore_gate2_receipt(
        tampered_90d_rec, model_card_artifact=tampered_90d_mc, dataset_manifest=active_records,
    )
    assert tampered_90d_verif.is_valid is False
    assert tampered_90d_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
    assert any("measured_90d_mae" in err for err in tampered_90d_verif.errors)

    tampered_pred_rec = copy.deepcopy(active_receipt_rt)
    tampered_pred_rec["prediction_receipt"]["records"][0]["predicted_revenue"] = 11000.0
    tampered_pred_verif = verify_sitescore_gate2_receipt(
        tampered_pred_rec, model_card_artifact=active_mc_rt, dataset_manifest=active_records,
    )
    assert tampered_pred_verif.is_valid is False

    tampered_active_manifest = copy.deepcopy(active_records)
    tampered_active_manifest[0]["realized_90d_net_revenue"] = 9999.0
    tampered_manifest_verif = verify_sitescore_gate2_receipt(
        active_receipt_rt, model_card_artifact=active_mc_rt, dataset_manifest=tampered_active_manifest,
    )
    assert tampered_manifest_verif.is_valid is False
    assert tampered_manifest_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    # 3a. True zero realized revenue + zero prediction must validate and reject non-zero MAE tampering
    zero_zero_records = [
        {
            "store_id": "0",
            "is_training_eligible": True,
            "store_age_days": 365,
            "m6_days": 180,
            "m12_days": 365,
            "realized_90d_net_revenue": 0.0,
            "realized_180d_net_revenue": 0.0,
            "realized_365d_net_revenue": 0.0,
            "predicted_revenue": 0.0,
        },
    ]
    zz_res = run_benchmark_from_inventory(records=zero_zero_records)
    zz_mc = build_sitescore_opening_outcome_model_card(zz_res)
    zz_receipt = build_sitescore_gate2_receipt(zz_res, model_card=zz_mc)
    zz_receipt_rt = json.loads(json.dumps(zz_receipt))
    zz_mc_rt = json.loads(json.dumps(zz_mc.to_dict()))
    zz_verif = verify_sitescore_gate2_receipt(
        zz_receipt_rt, model_card_artifact=zz_mc_rt, dataset_manifest=zero_zero_records,
    )
    assert zz_verif.is_valid is True, zz_verif.errors
    assert zz_verif.reason_code == "RECEIPT_VALIDATED"

    zz_tampered_rec, zz_tampered_mc = _set_measured_90d_mae(zz_receipt_rt, zz_mc_rt, 0.01)
    zz_tampered_verif = verify_sitescore_gate2_receipt(
        zz_tampered_rec, model_card_artifact=zz_tampered_mc, dataset_manifest=zero_zero_records,
    )
    assert zz_tampered_verif.is_valid is False
    assert zz_tampered_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    # 3b. True zero realized revenue + non-zero prediction fails closed (normalized_mae=999.0), validates original receipt, and rejects tampering/forged PASSED
    zero_nonzero_records = _generate_valid_prediction_records(
        200,
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        include_outcomes=True,
    )
    for rec in zero_nonzero_records:
        rec["realized_90d_net_revenue"] = 0.0
        rec["predicted_revenue"] = 1000.0
        rec["p50"] = 1000.0
        rec["p10"] = 0.0
        rec["p90"] = 1500.0
    zero_nonzero_records[0].update(store_age_days=120, m6_days=120, m12_days=120)
    zero_nonzero_records[0]["opened_on"] = immature_open_date
    zero_nonzero_records[0]["prediction_as_of"] = immature_open_date

    zn_pred_receipt = build_sitescore_prediction_source_receipt(
        zero_nonzero_records,
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        observed_at=observed_at,
    )
    zn_res = evaluate_sitescore_opening_outcome_benchmark(
        zero_nonzero_records,
        prediction_receipt=zn_pred_receipt,
        provenance="authenticated_governed_records",
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        observed_at=observed_at,
    )
    assert zn_res.reason_code == "NORMALIZED_MAE_EXCEEDED"
    assert zn_res.normalized_mae == 999.0
    assert zn_res.calibration_summary["measured_90d_mae"] == 1000.0

    zn_mc = build_sitescore_opening_outcome_model_card(zn_res, version=ver)
    zn_receipt = build_sitescore_gate2_receipt(
        zn_res, inventory_version=ver, model_card=zn_mc, prediction_receipt=zn_pred_receipt,
    )
    zn_receipt_rt = json.loads(json.dumps(zn_receipt))
    zn_mc_rt = json.loads(json.dumps(zn_mc.to_dict()))
    assert zn_receipt_rt["gate_status"] == "REJECTED_GOVERNED_DISABLED"

    zn_verif = verify_sitescore_gate2_receipt(
        zn_receipt_rt, model_card_artifact=zn_mc_rt, dataset_manifest=zero_nonzero_records,
    )
    assert zn_verif.is_valid is True, zn_verif.errors
    assert zn_verif.reason_code == "RECEIPT_VALIDATED"

    zn_tampered_mae_rec, zn_tampered_mae_mc = _set_measured_90d_mae(zn_receipt_rt, zn_mc_rt, 0.0)
    zn_tampered_mae_verif = verify_sitescore_gate2_receipt(
        zn_tampered_mae_rec, model_card_artifact=zn_tampered_mae_mc, dataset_manifest=zero_nonzero_records,
    )
    assert zn_tampered_mae_verif.is_valid is False
    assert zn_tampered_mae_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    zn_tampered_seg_rec, zn_tampered_seg_mc = _set_segment_mae(zn_receipt_rt, zn_mc_rt, 0.0)
    zn_tampered_seg_verif = verify_sitescore_gate2_receipt(
        zn_tampered_seg_rec, model_card_artifact=zn_tampered_seg_mc, dataset_manifest=zero_nonzero_records,
    )
    assert zn_tampered_seg_verif.is_valid is False
    assert zn_tampered_seg_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"

    forged_passed_rec = copy.deepcopy(zn_receipt_rt)
    forged_passed_rec["gate_status"] = "PASSED"
    forged_passed_rec["is_governed_disabled"] = False
    forged_passed_rec["benchmark_summary"]["status"] = "ACTIVE"
    forged_passed_rec["benchmark_summary"]["is_gate2_passed"] = True
    forged_passed_rec["benchmark_summary"]["reason_code"] = "GATE2_CRITERIA_MET"
    forged_passed_rec["handback"]["reason_code"] = "GATE2_CRITERIA_MET"
    forged_passed_rec["handback"]["handback_required"] = False
    forged_passed_rec["handback"]["governed_disabled"] = False
    forged_passed_rec, forged_passed_mc = _rebind(forged_passed_rec, zn_mc_rt)
    forged_passed_verif = verify_sitescore_gate2_receipt(
        forged_passed_rec, model_card_artifact=forged_passed_mc, dataset_manifest=zero_nonzero_records,
    )
    assert forged_passed_verif.is_valid is False
    assert forged_passed_verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"


def test_no_manifest_receipt_rejects_negative_revenue_means(monkeypatch):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    receipt, card = _json_receipt(_exact_result(((200, 160, "5", "50"),), unmatched_revenue="12000"))
    assert receipt["gate_status"] == "PASSED"
    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card)
    assert verif.is_valid is True, verif.errors

    # Both pairs still reconcile to the displayed 20,000 total.
    for matched, unmatched, field in ((-100.0, 900.0, "matched_mean_y"), (200.0, -300.0, "unmatched_mean_y")):
        bad = _tampered(receipt, card, {
            ("matched_mean_y",): matched,
            ("unmatched_mean_y",): unmatched,
            ("calibration_summary", "matched_mean_realized_revenue"): matched,
            ("calibration_summary", "unmatched_mean_realized_revenue"): unmatched,
        })
        verif = verify_sitescore_gate2_receipt(bad[0], model_card_artifact=bad[1])
        assert verif.is_valid is False
        assert verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any(f"summary.{field} cannot be negative" in err for err in verif.errors)
        assert any(f"summary.{field}" in err and "exact_mae_evidence" in err for err in verif.errors)

    # A matched group with no revenue and no error stays valid next to unmatched revenue.
    receipt, card = _json_receipt(_exact_result(((200, 160, "0", "0"),), unmatched_revenue="20000"))
    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card)
    assert verif.is_valid is True, verif.errors


@pytest.mark.parametrize("horizon", ["90d", "m6", "m12"])
@pytest.mark.parametrize(("predicted", "passed"), [(12500.00, True), (12500.01, False), (12501.00, False)])
def test_no_manifest_threshold_verdict_matches_manifest(monkeypatch, horizon, predicted, passed):
    """2500.01 / 10000 = 0.250001 displays as 0.25 but must stay above the limit without a manifest."""
    from tests.models.test_sitescore_prediction_source import _generate_valid_prediction_records

    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    observed_at = _NO_MANIFEST_OBSERVED_AT.isoformat().replace("+00:00", "Z")
    young = (_NO_MANIFEST_OBSERVED_AT.date() - timedelta(days=120)).isoformat()
    lineage = {
        "dataset_snapshot_id": "sitescore-snapshot-2026-07-31-v1",
        "model_version": "candidate-site-view-v2",
        "artifact_lineage_id": "sitescore-artifact-sha256-v1",
    }
    records = _generate_valid_prediction_records(200, **lineage, include_outcomes=True)
    records[0].update(store_age_days=120, m6_days=120, m12_days=120, opened_on=young, prediction_as_of=young)
    for index, record in enumerate(records):
        record.update(realized_90d_net_revenue=100, predicted_revenue=95, p50=95, p10=90, p90=110)
        if horizon == "90d":
            record.update(
                realized_90d_net_revenue=10000, predicted_revenue=predicted, p50=predicted, p10=9000, p90=13000,
            )
        else:
            record[f"realized_{horizon}_net_revenue"] = 10000
            record[f"predicted_{horizon}_revenue"] = 10000 if index == 0 else predicted
    source = build_sitescore_prediction_source_receipt(records, **lineage, observed_at=observed_at)
    result = evaluate_sitescore_opening_outcome_benchmark(
        records, prediction_receipt=source, provenance="authenticated_governed_records", **lineage, observed_at=observed_at,
    )
    assert (result.mature_label_count, result.m6_mature_count, result.m12_mature_count) == (200, 199, 199)
    assert result.is_gate2_passed is passed
    assert result.reason_code == ("GATE2_CRITERIA_MET" if passed else "NORMALIZED_MAE_EXCEEDED")

    for candidate, manifest in ((result, records), (_without_digests(result), None)):
        receipt, card = _json_receipt(candidate, source)
        ratio = (
            receipt["benchmark_summary"]["normalized_mae"] if horizon == "90d"
            else receipt["benchmark_summary"]["calibration_summary"][f"{horizon}_normalized_mae"]
        )
        assert ratio == (0.25 if predicted < 12501 else 0.2501)
        verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=manifest)
        assert verif.is_valid is True, verif.errors
        assert verif.reason_code == "RECEIPT_VALIDATED"
        if not passed:
            forged, forged_card = _forge_active_governed_receipt(receipt, card)
            verif = verify_sitescore_gate2_receipt(forged, model_card_artifact=forged_card, dataset_manifest=manifest)
            assert verif.is_valid is False
            assert any("is_gate2_passed mismatch" in err for err in verif.errors)

    # A receipt still carrying a population digest cannot have it confirmed without the manifest.
    receipt, card = _json_receipt(result, source)
    verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card)
    assert verif.is_valid is False
    assert any("mature_population_digest must be 'UNAVAILABLE'" in err for err in verif.errors)


def test_no_manifest_segment_mae_is_checked_against_exact_sums(monkeypatch):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)

    def _segment_mae(index: int) -> tuple[Any, ...]:
        return ("segment_metrics", index, "metrics", "mae")

    # One 0.01 error over 105,000 matches leaves the mean, ratio and main MAE all displayed as 0.
    tiny = _json_receipt(_exact_result(
        ((1, 1, "0.01", "210"), (104_999, 104_999, "0", "0"), (45_000, 0, "0", "0")), unmatched_revenue="240",
    ))
    summary = tiny[0]["benchmark_summary"]
    assert (summary["matched_mean_y"], summary["normalized_mae"]) == (0.0, 0.0)
    assert summary["calibration_summary"]["measured_90d_mae"] == 0.0

    # 149.96 / 600 is inside the 25% limit, 150.01 / 600 is not.
    inside = _json_receipt(_exact_result(((10_000, 10_000, "149.96", "600"),) * 2))
    assert inside[0]["gate_status"] == "PASSED"
    outside = _exact_result(((10_000, 10_000, "150.01", "600"),) * 2)
    assert outside.reason_code == "NORMALIZED_MAE_EXCEEDED"

    partial = _json_receipt(_exact_result(((200, 160, "5", "50"),), unmatched_revenue="12000"))
    for receipt, card in (tiny, inside, _json_receipt(outside), partial):
        verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card)
        assert verif.is_valid is True, verif.errors

    sums = ("exact_mae_evidence", "segments", "FORMAT_0", "abs_error_sum")
    for (receipt, card), changes, expected in (
        (tiny, {_segment_mae(0): 0.02}, "'FORMAT_0' mae (0.02) drifts"),
        (tiny, {_segment_mae(0): 0.02, sums: "1/50"}, "abs_error_sum does not add up"),
        (tiny, {_segment_mae(0): 0.02, sums: "1/50", ("exact_mae_evidence", "matched_90d", "abs_error_sum"): "1/50"},
         "summary.normalized_mae (0.0) drifts"),
        (inside, {_segment_mae(0): 150.01, _segment_mae(1): 150.01}, "weighted segment MAE"),
        (partial, {_segment_mae(0): 5.10, ("calibration_summary", "measured_90d_mae"): 5.10}, "measured_90d_mae"),
    ):
        bad = _tampered(receipt, card, changes)
        verif = verify_sitescore_gate2_receipt(bad[0], model_card_artifact=bad[1])
        assert verif.is_valid is False, changes
        assert verif.reason_code == "FORGED_ACTIVE_OR_MALFORMED_RECEIPT"
        assert any(expected in err for err in verif.errors), verif.errors

    # Consistently declaring 150.01 as PASSED is still decided by the recomputed ratio.
    forged, forged_card = _forge_active_governed_receipt(*_json_receipt(outside))
    verif = verify_sitescore_gate2_receipt(forged, model_card_artifact=forged_card)
    assert verif.is_valid is False
    assert any("is_gate2_passed mismatch" in err for err in verif.errors)


def test_no_manifest_receipt_without_usable_exact_evidence_is_refused(monkeypatch):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    result = _exact_result(((200, 160, "5", "50"),), unmatched_revenue="12000")

    for passed in (True, False):
        candidate = result if passed else dataclasses.replace(result, provenance="provided_records")
        receipt, card = _json_receipt(dataclasses.replace(candidate, _exact_mae_evidence=None))
        assert (receipt["gate_status"] == "PASSED") is passed
        verif = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card)
        assert verif.is_valid is False
        assert verif.reason_code == "INSUFFICIENT_EXACT_EVIDENCE"
        assert len(verif.errors) == 1 and "dataset_manifest" in verif.errors[0]

    receipt, card = _json_receipt(result)
    evidence = ("exact_mae_evidence",)
    for path, value in (
        (evidence, None),
        (evidence, {}),
        ((*evidence, "segments"), []),
        ((*evidence, "matched_90d", "matched_count"), True),
        ((*evidence, "matched_90d", "matched_count"), 160.0),
        *(((*evidence, "matched_90d", "abs_error_sum"), bad) for bad in (800, "800.0", "-800", "1600/2", "0800", "1/0", "nan")),
        ((*evidence, "m6", "matched_count"), 0),
    ):
        bad = _tampered(receipt, card, {path: value})
        verif = verify_sitescore_gate2_receipt(bad[0], model_card_artifact=bad[1])
        assert verif.is_valid is False, (path, value)
        assert any("Invalid benchmark_summary.exact_mae_evidence" in err for err in verif.errors), (path, value, verif.errors)

    for path, value, expected in (
        ((*evidence, "matched_90d", "matched_count"), 201, "does not fit mature_label_count"),
        ((*evidence, "m12", "matched_count"), 199, "m12_matched_prediction_count"),
        ((*evidence, "m6", "abs_error_sum"), "1", "m6_normalized_mae"),
        ((*evidence, "unmatched_revenue_sum"), "12001", "realized_revenue_sum"),
        ((*evidence, "segments"), {}, "has no exact_mae_evidence"),
    ):
        bad = _tampered(receipt, card, {path: value})
        verif = verify_sitescore_gate2_receipt(bad[0], model_card_artifact=bad[1])
        assert verif.is_valid is False, (path, value)
        assert any(expected in err for err in verif.errors), (path, value, verif.errors)


def test_manifest_verification_accepts_receipts_without_exact_evidence_but_rejects_drifted_ones():
    records = [
        dict(
            store_id=str(index), target_format_code="A", is_training_eligible=True, store_age_days=365, **{"90d_days": 90},
            realized_90d_net_revenue=10, realized_180d_net_revenue=20, realized_365d_net_revenue=30, predicted_revenue=11,
        )
        for index in range(3)
    ]
    receipt, card = _json_receipt(run_benchmark_from_inventory(records=records))
    assert receipt["benchmark_summary"]["exact_mae_evidence"]["matched_90d"] == {
        "matched_count": 3, "abs_error_sum": "3", "realized_revenue_sum": "30",
    }

    legacy = copy.deepcopy(receipt)
    del legacy["benchmark_summary"]["exact_mae_evidence"]
    legacy["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(legacy)
    for candidate in (receipt, legacy):
        verif = verify_sitescore_gate2_receipt(candidate, model_card_artifact=card, dataset_manifest=records)
        assert verif.is_valid is True, verif.errors

    bad = _tampered(receipt, card, {("exact_mae_evidence", "matched_90d", "abs_error_sum"): "2"})
    verif = verify_sitescore_gate2_receipt(bad[0], model_card_artifact=bad[1], dataset_manifest=records)
    assert verif.is_valid is False
    assert "summary.exact_mae_evidence drifts from authoritative dataset manifest" in verif.errors


def test_governed_binding_ignores_unverified_caller_horizon_predictions_on_shrunk_population(monkeypatch):
    from tests.models.test_sitescore_prediction_source import _generate_valid_prediction_records

    observed_dt = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    observed_at = observed_dt.isoformat().replace("+00:00", "Z")
    _freeze_verifier_clock(monkeypatch, observed_dt)
    immature_date = (observed_dt.date() - timedelta(days=120)).isoformat()

    snap = "sitescore-snapshot-2026-07-31-v1"
    ver = "candidate-site-view-v2"
    lin = "sitescore-artifact-sha256-v1"

    def _make_200_records() -> list[dict[str, Any]]:
        recs = _generate_valid_prediction_records(
            200,
            dataset_snapshot_id=snap,
            model_version=ver,
            artifact_lineage_id=lin,
            include_outcomes=True,
        )
        for idx, rec in enumerate(recs):
            rec["horizon_code"] = "90d"
            rec["m6_days"] = 200
            rec["m12_days"] = 380
            if idx < 2:
                rec.update(store_age_days=120, m6_days=120, m12_days=120)
                rec["opened_on"] = immature_date
                rec["prediction_as_of"] = immature_date
        return recs

    def _run_and_verify(
        caller_records: list[dict[str, Any]],
        source_records: list[dict[str, Any]],
    ):
        pred_receipt = build_sitescore_prediction_source_receipt(
            source_records,
            dataset_snapshot_id=snap,
            model_version=ver,
            artifact_lineage_id=lin,
            observed_at=observed_at,
        )
        res = evaluate_sitescore_opening_outcome_benchmark(
            caller_records,
            prediction_receipt=pred_receipt,
            provenance="authenticated_governed_records",
            dataset_snapshot_id=snap,
            model_version=ver,
            artifact_lineage_id=lin,
            observed_at=observed_at,
        )
        mc = build_sitescore_opening_outcome_model_card(res, version=ver)
        receipt = build_sitescore_gate2_receipt(
            res,
            inventory_version=ver,
            model_card=mc,
            prediction_receipt=pred_receipt,
        )
        receipt_rt = json.loads(json.dumps(receipt))
        mc_rt = json.loads(json.dumps(mc.to_dict()))
        verif = verify_sitescore_gate2_receipt(
            receipt_rt,
            model_card_artifact=mc_rt,
            dataset_manifest=caller_records,
        )
        return res, receipt_rt, verif

    # Case A: Source receipt only provides M6/M12 predictions on indices 2..139 (138/198 < 70%);
    # caller retains an unverified extra index 140 (which would falsely reach 139/198 >= 70%).
    source_138 = _make_200_records()
    caller_139 = _make_200_records()
    for idx, rec in enumerate(source_138):
        if not (2 <= idx <= 139):
            rec.pop("predicted_m6_revenue", None)
            rec.pop("predicted_m12_revenue", None)
    for idx, rec in enumerate(caller_139):
        if not (2 <= idx <= 140):
            rec.pop("predicted_m6_revenue", None)
            rec.pop("predicted_m12_revenue", None)

    res_a, receipt_a, verif_a = _run_and_verify(caller_139, source_138)
    assert res_a.mature_label_count == 200
    assert (res_a.m6_mature_count, res_a.m12_mature_count) == (198, 198)
    assert res_a.calibration_summary["m6_matched_prediction_count"] == 138
    assert res_a.calibration_summary["m12_matched_prediction_count"] == 138
    assert res_a.is_prediction_coverage_passed is False
    assert res_a.is_gate2_passed is False
    assert res_a.status == "GOVERNED_DISABLED"
    assert res_a.reason_code == "PREDICTION_EVIDENCE_MISSING"
    assert receipt_a["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_a.is_valid is True, verif_a.errors
    assert verif_a.reason_code == "RECEIPT_VALIDATED"

    # Case B: Control where caller removes the extra index 140 -> identical disabled outcome
    caller_138 = _make_200_records()
    for idx, rec in enumerate(caller_138):
        if not (2 <= idx <= 139):
            rec.pop("predicted_m6_revenue", None)
            rec.pop("predicted_m12_revenue", None)
    res_b, receipt_b, verif_b = _run_and_verify(caller_138, source_138)
    assert res_b.calibration_summary["m6_matched_prediction_count"] == 138
    assert res_b.calibration_summary["m12_matched_prediction_count"] == 138
    assert res_b.is_gate2_passed is False
    assert res_b.status == "GOVERNED_DISABLED"
    assert receipt_b["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_b.is_valid is True, verif_b.errors
    assert verif_b.reason_code == "RECEIPT_VALIDATED"

    # Case C: Source omits M6/M12 predictions on all 200 records while caller supplies 139 records
    source_0 = _make_200_records()
    for rec in source_0:
        rec.pop("predicted_m6_revenue", None)
        rec.pop("predicted_m12_revenue", None)
    res_c, receipt_c, verif_c = _run_and_verify(caller_139, source_0)
    assert res_c.calibration_summary["m6_matched_prediction_count"] == 0
    assert res_c.calibration_summary["m12_matched_prediction_count"] == 0
    assert res_c.is_prediction_coverage_passed is False
    assert res_c.is_gate2_passed is False
    assert res_c.status == "GOVERNED_DISABLED"
    assert receipt_c["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_c.is_valid is True, verif_c.errors
    assert verif_c.reason_code == "RECEIPT_VALIDATED"

    # Case D: Positive control where authoritative source genuinely provides 139/198 (> 70%)
    source_139 = _make_200_records()
    for idx, rec in enumerate(source_139):
        if not (2 <= idx <= 140):
            rec.pop("predicted_m6_revenue", None)
            rec.pop("predicted_m12_revenue", None)
    res_d, receipt_d, verif_d = _run_and_verify(caller_139, source_139)
    assert res_d.calibration_summary["m6_matched_prediction_count"] == 139
    assert res_d.calibration_summary["m12_matched_prediction_count"] == 139
    assert res_d.is_prediction_coverage_passed is True
    assert res_d.is_gate2_passed is True
    assert res_d.status == "ACTIVE"
    assert receipt_d["gate_status"] == "PASSED"
    assert verif_d.is_valid is True, verif_d.errors
    assert verif_d.reason_code == "RECEIPT_VALIDATED"

    # Case E: Legitimate same-horizon sources (horizon_code M6 / M12) remain preserved while unverified cross-horizon caller fields are cleared
    m6_source = _make_200_records()
    m6_caller = _make_200_records()
    for rec in m6_source:
        rec["horizon_code"] = "M6"
        rec["predicted_revenue"] = rec["predicted_m6_revenue"]
        rec.pop("predicted_m6_revenue", None)
        rec.pop("predicted_m12_revenue", None)
    for rec in m6_caller:
        rec["horizon_code"] = "M6"
        rec.pop("predicted_m6_revenue", None)
        # Caller injects unverified predicted_m12_revenue absent from source
    res_e_m6, _, verif_e_m6 = _run_and_verify(m6_caller, m6_source)
    assert res_e_m6.calibration_summary["m6_matched_prediction_count"] == 198
    assert res_e_m6.calibration_summary["m12_matched_prediction_count"] == 0
    assert res_e_m6.is_gate2_passed is False
    assert verif_e_m6.is_valid is True, verif_e_m6.errors

    m12_source = _make_200_records()
    m12_caller = _make_200_records()
    for rec in m12_source:
        rec["horizon_code"] = "M12"
        rec["predicted_revenue"] = rec["predicted_m12_revenue"]
        rec.pop("predicted_m6_revenue", None)
        rec.pop("predicted_m12_revenue", None)
    for rec in m12_caller:
        rec["horizon_code"] = "M12"
        rec.pop("predicted_m12_revenue", None)
        # Caller injects unverified predicted_m6_revenue absent from source
    res_e_m12, _, verif_e_m12 = _run_and_verify(m12_caller, m12_source)
    assert res_e_m12.calibration_summary["m12_matched_prediction_count"] == 198
    assert res_e_m12.calibration_summary["m6_matched_prediction_count"] == 0
    assert res_e_m12.is_gate2_passed is False
    assert verif_e_m12.is_valid is True, verif_e_m12.errors

    # Case F: Authoritative source opened_on consistent with prediction_as_of prevents period-override bypass
    # when caller omits opened_on, while truly missing opened_on is never inferred from arbitrary prediction_as_of.
    def _make_source_opened_on_200_records(*, omit_idx139_opened: bool = False) -> list[dict[str, Any]]:
        recs = _make_200_records()
        for idx, rec in enumerate(recs):
            rec.pop("store_age_days", None)
            rec["m6_days"], rec["m12_days"] = (200, 380) if idx <= 138 else (120, 120)
            if idx <= 138:
                rec["opened_on"] = "2025-01-01"
                rec["prediction_as_of"] = "2025-01-01"
            else:
                rec["opened_on"] = immature_date
                rec["prediction_as_of"] = immature_date
                rec.pop("predicted_m6_revenue", None)
                rec.pop("predicted_m12_revenue", None)
        if omit_idx139_opened:
            # Without any known opening date, the reported store age is the only age evidence.
            recs[139].pop("opened_on", None)
            recs[139].update(m6_days=200, m12_days=380, store_age_days=380)
        return recs

    source_opened_full = _make_source_opened_on_200_records()
    caller_opened_full = _make_source_opened_on_200_records()
    res_f_base, receipt_f_base, verif_f_base = _run_and_verify(caller_opened_full, source_opened_full)
    assert (res_f_base.m6_mature_count, res_f_base.m12_mature_count) == (139, 139)
    assert res_f_base.is_gate2_passed is False
    assert res_f_base.status == "GOVERNED_DISABLED"
    assert receipt_f_base["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_f_base.is_valid is True, verif_f_base.errors
    assert verif_f_base.reason_code == "RECEIPT_VALIDATED"

    caller_opened_omitted = _make_source_opened_on_200_records(omit_idx139_opened=True)
    res_f_omitted, receipt_f_omitted, verif_f_omitted = _run_and_verify(caller_opened_omitted, source_opened_full)
    assert res_f_omitted.prediction_source_verified is True
    assert (res_f_omitted.m6_mature_count, res_f_omitted.m12_mature_count) == (139, 139)
    assert res_f_omitted.calibration_summary["m6_matched_prediction_count"] == 139
    assert res_f_omitted.calibration_summary["m12_matched_prediction_count"] == 139
    assert res_f_omitted.is_gate2_passed is False
    assert res_f_omitted.status == "GOVERNED_DISABLED"
    assert receipt_f_omitted["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_f_omitted.is_valid is True, verif_f_omitted.errors
    assert verif_f_omitted.reason_code == "RECEIPT_VALIDATED"

    source_truly_missing = _make_source_opened_on_200_records(omit_idx139_opened=True)
    caller_truly_missing = _make_source_opened_on_200_records(omit_idx139_opened=True)
    res_f_missing, receipt_f_missing, verif_f_missing = _run_and_verify(caller_truly_missing, source_truly_missing)
    assert (res_f_missing.m6_mature_count, res_f_missing.m12_mature_count) == (140, 140)
    assert res_f_missing.is_gate2_passed is True
    assert res_f_missing.status == "ACTIVE"
    assert receipt_f_missing["gate_status"] == "PASSED"
    assert verif_f_missing.is_valid is True, verif_f_missing.errors
    assert verif_f_missing.reason_code == "RECEIPT_VALIDATED"

    # With neither an opening date nor a store age, observation windows no longer make the 200th label mature.
    ageless = copy.deepcopy(caller_truly_missing)
    ageless[139].pop("store_age_days")
    res_f_ageless, _, verif_f_ageless = _run_and_verify(ageless, ageless)
    assert res_f_ageless.mature_label_count == 199
    assert (res_f_ageless.m6_mature_count, res_f_ageless.m12_mature_count) == (140, 140)
    assert res_f_ageless.reason_code == "MATURE_LABELS_BELOW_THRESHOLD"
    assert verif_f_ageless.is_valid is True, verif_f_ageless.errors

    unverified_missing_opened = evaluate_sitescore_opening_outcome_benchmark(
        [
            {
                "store_id": "missing-opened-0",
                "is_training_eligible": True,
                "prediction_as_of": immature_date,
                "m6_days": 200,
                "m12_days": 380,
                "realized_90d_net_revenue": 10.0,
                "realized_180d_net_revenue": 20.0,
                "realized_365d_net_revenue": 30.0,
            }
        ],
        observed_at=observed_at,
    )
    assert (unverified_missing_opened.m6_mature_count, unverified_missing_opened.m12_mature_count) == (1, 1)

    # Case G: Negative M6/M12 predictions are excluded per non-negative contract while zero values remain valid
    def _make_case_d_records() -> list[dict[str, Any]]:
        recs = _make_200_records()
        for idx, rec in enumerate(recs):
            if not (2 <= idx <= 140):
                rec.pop("predicted_m6_revenue", None)
                rec.pop("predicted_m12_revenue", None)
        return recs

    neg_m6_source = _make_case_d_records()
    neg_m6_caller = _make_case_d_records()
    neg_m6_source[140]["predicted_m6_revenue"] = -1.0
    neg_m6_caller[140]["predicted_m6_revenue"] = -1.0
    res_g_m6, receipt_g_m6, verif_g_m6 = _run_and_verify(neg_m6_caller, neg_m6_source)
    assert (res_g_m6.m6_mature_count, res_g_m6.m12_mature_count) == (198, 198)
    assert res_g_m6.calibration_summary["m6_matched_prediction_count"] == 138
    assert res_g_m6.calibration_summary["m12_matched_prediction_count"] == 139
    assert res_g_m6.is_prediction_coverage_passed is False
    assert res_g_m6.is_gate2_passed is False
    assert res_g_m6.status == "GOVERNED_DISABLED"
    assert res_g_m6.reason_code == "PREDICTION_EVIDENCE_MISSING"
    assert receipt_g_m6["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_g_m6.is_valid is True, verif_g_m6.errors
    assert verif_g_m6.reason_code == "RECEIPT_VALIDATED"

    neg_m12_source = _make_case_d_records()
    neg_m12_caller = _make_case_d_records()
    neg_m12_source[140]["predicted_m12_revenue"] = -1.0
    neg_m12_caller[140]["predicted_m12_revenue"] = -1.0
    res_g_m12, receipt_g_m12, verif_g_m12 = _run_and_verify(neg_m12_caller, neg_m12_source)
    assert (res_g_m12.m6_mature_count, res_g_m12.m12_mature_count) == (198, 198)
    assert res_g_m12.calibration_summary["m6_matched_prediction_count"] == 139
    assert res_g_m12.calibration_summary["m12_matched_prediction_count"] == 138
    assert res_g_m12.is_prediction_coverage_passed is False
    assert res_g_m12.is_gate2_passed is False
    assert res_g_m12.status == "GOVERNED_DISABLED"
    assert res_g_m12.reason_code == "PREDICTION_EVIDENCE_MISSING"
    assert receipt_g_m12["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_g_m12.is_valid is True, verif_g_m12.errors
    assert verif_g_m12.reason_code == "RECEIPT_VALIDATED"

    zero_horizon_source = _make_case_d_records()
    zero_horizon_caller = _make_case_d_records()
    zero_horizon_source[140]["predicted_m6_revenue"] = 0.0
    zero_horizon_source[140]["predicted_m12_revenue"] = 0.0
    zero_horizon_caller[140]["predicted_m6_revenue"] = 0.0
    zero_horizon_caller[140]["predicted_m12_revenue"] = 0.0
    res_g_zero, receipt_g_zero, verif_g_zero = _run_and_verify(zero_horizon_caller, zero_horizon_source)
    assert res_g_zero.calibration_summary["m6_matched_prediction_count"] == 139
    assert res_g_zero.calibration_summary["m12_matched_prediction_count"] == 139
    assert res_g_zero.is_prediction_coverage_passed is True
    assert res_g_zero.is_gate2_passed is True
    assert res_g_zero.status == "ACTIVE"
    assert receipt_g_zero["gate_status"] == "PASSED"
    assert verif_g_zero.is_valid is True, verif_g_zero.errors
    assert verif_g_zero.reason_code == "RECEIPT_VALIDATED"

    # Case H: Canonical empty-string opened_on ("") emitted by prediction_source receipts
    # must be treated identically to missing None in source binding and get_days_elapsed.
    def _eval_and_verify_with_receipt(
        caller_records: list[dict[str, Any]],
        pred_receipt: dict[str, Any],
    ):
        res = evaluate_sitescore_opening_outcome_benchmark(
            caller_records,
            prediction_receipt=pred_receipt,
            provenance="authenticated_governed_records",
            dataset_snapshot_id=snap,
            model_version=ver,
            artifact_lineage_id=lin,
            observed_at=observed_at,
        )
        mc = build_sitescore_opening_outcome_model_card(res, version=ver)
        receipt = build_sitescore_gate2_receipt(
            res,
            inventory_version=ver,
            model_card=mc,
            prediction_receipt=pred_receipt,
        )
        receipt_rt = json.loads(json.dumps(receipt))
        mc_rt = json.loads(json.dumps(mc.to_dict()))
        verif = verify_sitescore_gate2_receipt(
            receipt_rt,
            model_card_artifact=mc_rt,
            dataset_manifest=caller_records,
        )
        return res, receipt_rt, verif

    # H1: Missing opened_on on 2 mature records with store_age_days=380 and prediction_as_of=2025-01-01.
    # Receipt records serialize missing opened_on as "", which must preserve 200 mature count and stay GOVERNED_DISABLED.
    missing_opened_orig = _generate_valid_prediction_records(
        200,
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        include_outcomes=True,
    )
    for idx, rec in enumerate(missing_opened_orig):
        rec["horizon_code"] = "90d"
        if idx >= 139:
            rec.pop("predicted_m6_revenue", None)
            rec.pop("predicted_m12_revenue", None)
        if idx in (198, 199):
            rec.pop("opened_on", None)
            rec["store_age_days"] = 380  # the only age these rows report, consistent with m12_days

    pred_receipt_h1 = build_sitescore_prediction_source_receipt(
        missing_opened_orig,
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        observed_at=observed_at,
    )
    assert pred_receipt_h1["records"][198]["opened_on"] == ""
    assert pred_receipt_h1["records"][199]["opened_on"] == ""

    res_h1_orig, receipt_h1_orig, verif_h1_orig = _eval_and_verify_with_receipt(
        missing_opened_orig, pred_receipt_h1,
    )
    res_h1_rec, receipt_h1_rec, verif_h1_rec = _eval_and_verify_with_receipt(
        copy.deepcopy(pred_receipt_h1["records"]), pred_receipt_h1,
    )
    for res_h1, receipt_h1, verif_h1 in [
        (res_h1_orig, receipt_h1_orig, verif_h1_orig),
        (res_h1_rec, receipt_h1_rec, verif_h1_rec),
    ]:
        assert res_h1.prediction_source_verified is True
        assert (res_h1.m6_mature_count, res_h1.m12_mature_count) == (200, 200)
        assert res_h1.calibration_summary["m6_matched_prediction_count"] == 139
        assert res_h1.calibration_summary["m12_matched_prediction_count"] == 139
        assert res_h1.is_prediction_coverage_passed is False
        assert res_h1.is_gate2_passed is False
        assert res_h1.status == "GOVERNED_DISABLED"
        assert res_h1.reason_code == "PREDICTION_EVIDENCE_MISSING"
        assert receipt_h1["gate_status"] == "REJECTED_GOVERNED_DISABLED"
        assert verif_h1.is_valid is True, verif_h1.errors
        assert verif_h1.reason_code == "RECEIPT_VALIDATED"
    assert res_h1_rec.mature_population_digest == res_h1_orig.mature_population_digest
    assert res_h1_rec.population_aggregate_digest == res_h1_orig.population_aggregate_digest

    # H2: Reverse control on source_truly_missing — using pred_receipt["records"] (opened_on="")
    # must still preserve 140 mature count and never infer prediction_as_of as opened_on.
    pred_receipt_h2 = build_sitescore_prediction_source_receipt(
        source_truly_missing,
        dataset_snapshot_id=snap,
        model_version=ver,
        artifact_lineage_id=lin,
        observed_at=observed_at,
    )
    h2_rec_idx139 = next(
        rec for rec in pred_receipt_h2["records"] if rec.get("store_id") == "store-0139"
    )
    assert h2_rec_idx139["opened_on"] == ""
    assert h2_rec_idx139["prediction_as_of"] == immature_date

    res_h2, receipt_h2, verif_h2 = _eval_and_verify_with_receipt(
        copy.deepcopy(pred_receipt_h2["records"]), pred_receipt_h2,
    )
    assert res_h2.prediction_source_verified is True
    assert (res_h2.m6_mature_count, res_h2.m12_mature_count) == (140, 140)
    assert res_h2.is_gate2_passed is True
    assert res_h2.status == "ACTIVE"
    assert receipt_h2["gate_status"] == "PASSED"
    assert verif_h2.is_valid is True, verif_h2.errors
    assert verif_h2.reason_code == "RECEIPT_VALIDATED"
    assert res_h2.mature_population_digest == res_f_missing.mature_population_digest
    assert res_h2.population_aggregate_digest == res_f_missing.population_aggregate_digest

    # H3: Authoritative opened_on binds onto caller when caller provides canonical opened_on="".
    caller_empty_opened = _make_source_opened_on_200_records()
    caller_empty_opened[139]["opened_on"] = ""
    res_h3, receipt_h3, verif_h3 = _run_and_verify(caller_empty_opened, source_opened_full)
    assert res_h3.prediction_source_verified is True
    assert (res_h3.m6_mature_count, res_h3.m12_mature_count) == (139, 139)
    assert res_h3.is_gate2_passed is False
    assert res_h3.status == "GOVERNED_DISABLED"
    assert res_h3.reason_code == "M6_M12_COVERAGE_INSUFFICIENT"
    assert receipt_h3["gate_status"] == "REJECTED_GOVERNED_DISABLED"
    assert verif_h3.is_valid is True, verif_h3.errors
    assert verif_h3.reason_code == "RECEIPT_VALIDATED"


def _parse_markdown_report(content: str) -> tuple[dict[str, str], dict[str, tuple[str, str, str]]]:
    """Parse header key-value bullets and table rows from write_evidence_markdown output."""
    headers: dict[str, str] = {}
    rows: dict[str, tuple[str, str, str]] = {}
    for line in content.splitlines():
        if line.startswith("- **") and "**: `" in line and line.endswith("`"):
            key, val = line[4:-1].split("**: `", 1)
            headers[key] = val
        elif line.startswith("| ") and not line.startswith("| Metric ") and not line.startswith("| ---"):
            parts = [part.strip() for part in line.strip("|").split("|")]
            if len(parts) == 4:
                rows[parts[0]] = (parts[1], parts[2], parts[3])
    return headers, rows


def _build_horizon_threshold_fixture(
    horizon: str,
    predicted: float,
    *,
    count: int = 200,
    provenance: str = "authenticated_governed_records",
    include_bounds: bool = True,
    m6_mature_limit: int | None = None,
    immature_tail: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any], SiteScoreOpeningOutcomeBenchmarkResult]:
    from tests.models.test_sitescore_prediction_source import _generate_valid_prediction_records

    observed_at = _NO_MANIFEST_OBSERVED_AT.isoformat().replace("+00:00", "Z")
    young = (_NO_MANIFEST_OBSERVED_AT.date() - timedelta(days=120)).isoformat()
    lineage = {
        "dataset_snapshot_id": "sitescore-snapshot-2026-07-31-v1",
        "model_version": "candidate-site-view-v2",
        "artifact_lineage_id": "sitescore-artifact-sha256-v1",
    }
    records = _generate_valid_prediction_records(count, **lineage, include_outcomes=True)
    if m6_mature_limit is None:
        records[0].update(store_age_days=120, m6_days=120, m12_days=120, opened_on=young, prediction_as_of=young)
    else:
        for idx, rec in enumerate(records):
            if idx >= m6_mature_limit:
                rec.update(store_age_days=120, m6_days=120, m12_days=120, opened_on=young, prediction_as_of=young)
    too_young = (_NO_MANIFEST_OBSERVED_AT.date() - timedelta(days=60)).isoformat()
    for record in records[count - immature_tail:]:
        record.update(store_age_days=60, m6_days=60, m12_days=60, opened_on=too_young, prediction_as_of=too_young)
    for index, record in enumerate(records):
        record.update(realized_90d_net_revenue=100, predicted_revenue=95, p50=95, p10=90, p90=110)
        if horizon == "90d":
            record.update(
                realized_90d_net_revenue=10000, predicted_revenue=predicted, p50=predicted, p10=9000, p90=13500,
            )
        else:
            record[f"realized_{horizon}_net_revenue"] = 10000
            record[f"predicted_{horizon}_revenue"] = 10000 if (m6_mature_limit is None and index == 0) else predicted
        if not include_bounds:
            record["p10"] = None
            record["p90"] = None
    source = build_sitescore_prediction_source_receipt(records, **lineage, observed_at=observed_at)
    result = evaluate_sitescore_opening_outcome_benchmark(
        records,
        prediction_receipt=source,
        provenance=provenance,
        **lineage,
        observed_at=observed_at,
    )
    return records, source, result


@pytest.mark.parametrize("horizon", ["90d", "m6", "m12"])
@pytest.mark.parametrize(
    ("predicted", "passed", "expected_exact"),
    [
        (12500.00, True, None),
        (12500.01, False, "250001/1000000"),
        (12501.00, False, "2501/10000"),
        (13000.00, False, None),
    ],
)
def test_markdown_report_horizon_mae_matrix_matches_exact_verdict(
    tmp_path,
    monkeypatch,
    horizon,
    predicted,
    passed,
    expected_exact,
):
    """Report rows and summary must match exact per-horizon MAE verdict with and without manifest."""
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    records, source, result = _build_horizon_threshold_fixture(horizon, predicted)
    assert result.is_gate2_passed is passed
    assert result.reason_code == ("GATE2_CRITERIA_MET" if passed else "NORMALIZED_MAE_EXCEEDED")

    label_by_horizon = {
        "90d": "Normalized MAE (90d)",
        "m6": "M6 Normalized MAE",
        "m12": "M12 Normalized MAE",
    }
    cases = (
        ("with_manifest", result, records),
        ("no_manifest_fresh", result, None),
        ("no_manifest_without_digests", _without_digests(result), None),
    )
    for case_name, candidate, manifest in cases:
        receipt, _ = _json_receipt(candidate, source)
        out = tmp_path / f"{horizon}_{predicted}_{case_name}.md"
        write_evidence_markdown(receipt, out, dataset_manifest=manifest)
        headers, rows = _parse_markdown_report(out.read_text(encoding="utf-8"))

        assert headers["Gate Status"] == ("PASSED" if passed else "REJECTED_GOVERNED_DISABLED")
        assert headers["Reason Code"] == ("GATE2_CRITERIA_MET" if passed else "NORMALIZED_MAE_EXCEEDED")
        assert headers["Is Governed Disabled"] == str(not passed)
        assert headers["Handback Required"] == str(not passed)
        assert "Evidence Verification" not in headers

        for h_key, row_label in label_by_horizon.items():
            obs_text, thresh_text, status_text = rows[row_label]
            assert thresh_text == "<= 0.250"
            if h_key == horizon:
                assert status_text == ("PASS" if passed else "FAIL")
                if expected_exact is not None:
                    assert f"exact: {expected_exact} > 0.250" in obs_text
                elif predicted == 13000.00:
                    assert obs_text == "0.300"
                else:
                    assert obs_text == "0.250"
            else:
                assert status_text == "PASS"

        summary_obs, _, summary_status = rows["Normalized MAE Summary"]
        expected_summary_obs = ", ".join(
            f"{tag}={'PASS' if (h_key != horizon or passed) else 'FAIL'}"
            for h_key, tag in (("90d", "90d"), ("m6", "M6"), ("m12", "M12"))
        )
        assert summary_obs == expected_summary_obs
        assert summary_status == ("PASS" if passed else "FAIL (GOVERNED_DISABLED)")


def test_markdown_report_other_gate2_failures_do_not_distort_valid_mae(tmp_path, monkeypatch):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)

    # 1. Unauthenticated provenance: Gate 2 rejected, valid per-horizon MAEs stay PASS.
    rec_unauth, src_unauth, res_unauth = _build_horizon_threshold_fixture(
        "90d", 12500.00, provenance="provided_records",
    )
    assert res_unauth.reason_code == "UNAUTHENTICATED_PROVENANCE"
    receipt_unauth, _ = _json_receipt(res_unauth, src_unauth)
    out_unauth = tmp_path / "unauth.md"
    write_evidence_markdown(receipt_unauth, out_unauth, dataset_manifest=rec_unauth)
    headers, rows = _parse_markdown_report(out_unauth.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Reason Code"] == "UNAUTHENTICATED_PROVENANCE"
    for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary"):
        assert rows[label][2] == "PASS"

    # 2. Fewer than 200 mature labels: Mature Labels fails, valid MAEs stay PASS.
    rec_small, src_small, res_small = _build_horizon_threshold_fixture("90d", 12500.00, count=50)
    assert res_small.reason_code == "MATURE_LABELS_BELOW_THRESHOLD"
    receipt_small, _ = _json_receipt(res_small, src_small)
    out_small = tmp_path / "small.md"
    write_evidence_markdown(receipt_small, out_small, dataset_manifest=rec_small)
    headers, rows = _parse_markdown_report(out_small.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Reason Code"] == "MATURE_LABELS_BELOW_THRESHOLD"
    assert rows["Mature Labels"][2] == "FAIL (GOVERNED_DISABLED)"
    for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary"):
        assert rows[label][2] == "PASS"

    # 3. Missing interval bounds: bounds & P80 fail, lineage fails closed, valid MAEs stay PASS.
    rec_nobounds, src_nobounds, res_nobounds = _build_horizon_threshold_fixture(
        "90d", 12500.00, include_bounds=False,
    )
    assert res_nobounds.reason_code == "MISSING_GOVERNED_LINEAGE"
    receipt_nobounds, _ = _json_receipt(res_nobounds, src_nobounds)
    out_nobounds = tmp_path / "nobounds.md"
    write_evidence_markdown(receipt_nobounds, out_nobounds, dataset_manifest=rec_nobounds)
    headers, rows = _parse_markdown_report(out_nobounds.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Reason Code"] == "MISSING_GOVERNED_LINEAGE"
    assert rows["Interval Bounds Coverage"][2] == "FAIL"
    assert rows["P80 Coverage Ratio"][2] == "FAIL"
    for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary"):
        assert rows[label][2] == "PASS"

    # 4. Low M6/M12 horizon coverage (100/200 = 50%): horizon coverage fails, valid MAEs & pred coverage stay PASS.
    rec_lowcov, src_lowcov, res_lowcov = _build_horizon_threshold_fixture(
        "m6", 12500.00, m6_mature_limit=100,
    )
    assert res_lowcov.reason_code == "M6_M12_COVERAGE_INSUFFICIENT"
    receipt_lowcov, _ = _json_receipt(res_lowcov, src_lowcov)
    out_lowcov = tmp_path / "lowcov.md"
    write_evidence_markdown(receipt_lowcov, out_lowcov, dataset_manifest=rec_lowcov)
    headers, rows = _parse_markdown_report(out_lowcov.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Reason Code"] == "M6_M12_COVERAGE_INSUFFICIENT"
    assert rows["M6 Horizon Coverage"][2] == "FAIL"
    assert rows["M12 Horizon Coverage"][2] == "FAIL"
    assert rows["M6 Prediction Coverage"][2] == "PASS"
    assert rows["M12 Prediction Coverage"][2] == "PASS"
    for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary"):
        assert rows[label][2] == "PASS"


def test_markdown_report_no_mature_samples_and_no_matches_never_pass(tmp_path, monkeypatch):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    observed_at = _NO_MANIFEST_OBSERVED_AT.isoformat().replace("+00:00", "Z")

    # 1. Empty inventory: no mature samples anywhere -> UNVERIFIED (NO_MATURE_LABELS).
    empty_res = run_benchmark_from_inventory(records=[], observed_at=observed_at)
    empty_receipt, _ = _json_receipt(empty_res)
    out_empty = tmp_path / "empty.md"
    write_evidence_markdown(empty_receipt, out_empty)
    headers, rows = _parse_markdown_report(out_empty.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Reason Code"] == "NO_SOURCE_INVENTORY"
    for label in (
        "M6 Prediction Coverage",
        "M12 Prediction Coverage",
        "Normalized MAE (90d)",
        "M6 Normalized MAE",
        "M12 Normalized MAE",
        "Normalized MAE Summary",
    ):
        assert rows[label][2] == "UNVERIFIED (NO_MATURE_LABELS)"

    # 2. 90d-only mature (200 stores aged 120d): 90d MAE PASS, M6/M12 & summary UNVERIFIED (NO_MATURE_LABELS).
    young = (_NO_MANIFEST_OBSERVED_AT.date() - timedelta(days=120)).isoformat()
    records_90d = _generate_candidate_records(200, revenue=10000.0, pred_revenue=12500.0, include_m6_m12_realized=False)
    for rec in records_90d:
        rec.update(opened_on=young, store_age_days=120, m6_days=120, m12_days=120, **{"90d_days": 90})
    res_90d = evaluate_sitescore_opening_outcome_benchmark(records_90d, provenance="provided_records", observed_at=observed_at)
    assert (res_90d.mature_label_count, res_90d.m6_mature_count, res_90d.m12_mature_count) == (200, 0, 0)
    receipt_90d, _ = _json_receipt(res_90d)
    out_90d = tmp_path / "only_90d.md"
    write_evidence_markdown(receipt_90d, out_90d)
    _, rows = _parse_markdown_report(out_90d.read_text(encoding="utf-8"))
    assert rows["Normalized MAE (90d)"][2] == "PASS"
    for label in (
        "M6 Prediction Coverage",
        "M12 Prediction Coverage",
        "M6 Normalized MAE",
        "M12 Normalized MAE",
        "Normalized MAE Summary",
    ):
        assert rows[label][2] == "UNVERIFIED (NO_MATURE_LABELS)"
    assert rows["Normalized MAE Summary"][0] == "90d=PASS, M6=UNVERIFIED, M12=UNVERIFIED"

    # 3. 200 mature with 0 matched predictions -> UNVERIFIED (NO_MATCHED_PREDICTIONS).
    records_unmatched = _generate_candidate_records(200, revenue=10000.0, pred_revenue=None, include_m6_m12_realized=True)
    for rec in records_unmatched:
        rec["predicted_revenue"] = None
        rec["predicted_m6_revenue"] = None
        rec["predicted_m12_revenue"] = None
    res_unmatched = evaluate_sitescore_opening_outcome_benchmark(
        records_unmatched, provenance="provided_records", observed_at=observed_at,
    )
    assert res_unmatched.mature_label_count == 200
    assert res_unmatched.matched_prediction_count == 0
    receipt_unmatched, _ = _json_receipt(res_unmatched)
    out_unmatched = tmp_path / "no_matches.md"
    write_evidence_markdown(receipt_unmatched, out_unmatched)
    _, rows = _parse_markdown_report(out_unmatched.read_text(encoding="utf-8"))
    for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary"):
        assert rows[label][2] == "UNVERIFIED (NO_MATCHED_PREDICTIONS)"


def test_markdown_report_missing_or_untrusted_evidence_never_passes(tmp_path, monkeypatch):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)

    # 1. Legacy receipt missing exact_mae_evidence (0.25 passing data).
    pass_records, pass_source, pass_result = _build_horizon_threshold_fixture("90d", 12500.00)
    pass_receipt, pass_card = _json_receipt(pass_result, pass_source)
    legacy_pass = copy.deepcopy(pass_receipt)
    del legacy_pass["benchmark_summary"]["exact_mae_evidence"]
    legacy_pass["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(legacy_pass)

    # Without manifest: missing exact evidence cannot show PASS and rejects declared PASSED.
    out_legacy_no_manifest = tmp_path / "legacy_pass_no_manifest.md"
    write_evidence_markdown(legacy_pass, out_legacy_no_manifest)
    headers, rows = _parse_markdown_report(out_legacy_no_manifest.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Declared Gate Status (Rejected)"] == "PASSED"
    assert headers["Reason Code"] == "INSUFFICIENT_EXACT_EVIDENCE"
    assert headers["Evidence Verification"] == "UNTRUSTED"
    for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary"):
        assert rows[label][2] == "UNVERIFIED (MISSING_EXACT_EVIDENCE)"

    # With manifest: exact evidence is reconstructed -> 0.25 PASS, 0.250001 FAIL.
    out_legacy_with_manifest = tmp_path / "legacy_pass_with_manifest.md"
    write_evidence_markdown(legacy_pass, out_legacy_with_manifest, dataset_manifest=pass_records)
    headers, rows = _parse_markdown_report(out_legacy_with_manifest.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "PASSED"
    assert "Evidence Verification" not in headers
    assert rows["Normalized MAE (90d)"][2] == "PASS"

    fail_records, fail_source, fail_result = _build_horizon_threshold_fixture("90d", 12500.01)
    fail_receipt, fail_card = _json_receipt(fail_result, fail_source)
    legacy_fail = copy.deepcopy(fail_receipt)
    del legacy_fail["benchmark_summary"]["exact_mae_evidence"]
    legacy_fail["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(legacy_fail)
    out_legacy_fail_manifest = tmp_path / "legacy_fail_with_manifest.md"
    write_evidence_markdown(legacy_fail, out_legacy_fail_manifest, dataset_manifest=fail_records)
    headers, rows = _parse_markdown_report(out_legacy_fail_manifest.read_text(encoding="utf-8"))
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert rows["Normalized MAE (90d)"][2] == "FAIL"
    assert "exact: 250001/1000000 > 0.250" in rows["Normalized MAE (90d)"][0]

    drifted_manifest = copy.deepcopy(pass_records)
    drifted_manifest[0]["realized_90d_net_revenue"] = 10001.0

    # 2. Malformed, drifted, broken-integrity, tampered-threshold, or drifted-manifest receipts -> UNTRUSTED.
    tamper_cases: list[tuple[str, dict[str, Any], list[dict[str, Any]] | None]] = [
        ("malformed_empty", _tampered(pass_receipt, pass_card, {("exact_mae_evidence",): {}})[0], None),
        (
            "malformed_sum",
            _tampered(pass_receipt, pass_card, {("exact_mae_evidence", "matched_90d", "abs_error_sum"): "800.0"})[0],
            None,
        ),
        (
            "drifted_evidence",
            _tampered(pass_receipt, pass_card, {("exact_mae_evidence", "m6", "abs_error_sum"): "1"})[0],
            None,
        ),
        (
            "tampered_threshold",
            _tampered(fail_receipt, fail_card, {("max_mae_threshold",): 0.99})[0],
            None,
        ),
        (
            "drifted_manifest",
            pass_receipt,
            drifted_manifest,
        ),
    ]
    broken_hash = copy.deepcopy(pass_receipt)
    broken_hash["integrity"]["content_sha256"] = "0" * 64
    tamper_cases.append(("broken_hash", broken_hash, None))

    for name, bad_receipt, manifest in tamper_cases:
        out_bad = tmp_path / f"bad_{name}.md"
        write_evidence_markdown(bad_receipt, out_bad, dataset_manifest=manifest)
        headers, rows = _parse_markdown_report(out_bad.read_text(encoding="utf-8"))
        assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED", name
        assert headers["Reason Code"] == "UNTRUSTED_EVIDENCE", name
        assert headers["Evidence Verification"] == "UNTRUSTED", name
        for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary"):
            assert rows[label][2] == "UNVERIFIED (UNTRUSTED_EVIDENCE)", (name, label)

    # 3. Forged PASSED verdict on 0.250001 failing receipt must still show FAIL and UNTRUSTED.
    forged_receipt, _ = _forge_active_governed_receipt(fail_receipt, fail_card)
    for suffix, manifest in (("no_manifest", None), ("with_manifest", fail_records)):
        out_forged = tmp_path / f"forged_{suffix}.md"
        write_evidence_markdown(forged_receipt, out_forged, dataset_manifest=manifest)
        headers, rows = _parse_markdown_report(out_forged.read_text(encoding="utf-8"))
        assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
        assert headers["Declared Gate Status (Rejected)"] == "PASSED"
        assert headers["Reason Code"] == "NORMALIZED_MAE_EXCEEDED"
        assert headers["Evidence Verification"] == "UNTRUSTED"
        assert rows["Normalized MAE (90d)"][2] == "FAIL"
        assert "exact: 250001/1000000 > 0.250" in rows["Normalized MAE (90d)"][0]
        assert rows["Normalized MAE Summary"][2] == "FAIL (GOVERNED_DISABLED)"


_REPORT_MAE_LABELS = ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE", "Normalized MAE Summary")


def _report(tmp_path, receipt: Any, **artifacts: Any) -> tuple[dict[str, str], dict[str, tuple[str, str, str]], str]:
    out = tmp_path / "report.md"
    write_evidence_markdown(receipt, out, **artifacts)
    content = out.read_text(encoding="utf-8")
    return *_parse_markdown_report(content), content


def _rehashed(receipt: dict[str, Any]) -> dict[str, Any]:
    receipt["integrity"]["content_sha256"] = compute_gate2_receipt_sha256(receipt)
    return receipt


def test_markdown_report_rejects_every_receipt_the_formal_verifier_rejects(tmp_path, monkeypatch):
    """Identity, schema, artifact and freshness checks come from the verifier, so the report cannot skip one."""
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    records, source, result = _build_horizon_threshold_fixture("90d", 12500.00)
    receipt, card = _json_receipt(result, source)
    artifacts = {"model_card": card, "dataset_manifest": records}
    assert verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=records).is_valid
    headers, rows, content = _report(tmp_path, receipt, **artifacts)
    assert headers["Gate Status"] == "PASSED"
    assert "UNTRUSTED" not in content and "Not Confirmed" not in content
    assert all(status in {"PASS", "INFO"} for _, _, status in rows.values())

    # Without the artifacts the same receipt still reports its verdict but names what was not confirmed.
    headers, _, content = _report(tmp_path, receipt)
    assert headers["Gate Status"] == "PASSED"
    assert "Not Confirmed" in content and "Missing required model_card_artifact" in content

    def _set(*path: str, value: Any):
        def _apply(bad: dict[str, Any]) -> None:
            target = bad
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
        return _apply

    mutations = {
        "schema_version": _set("schema_version", value="forged/v9"),
        "kind": _set("kind", value="other"),
        "gate": _set("gate", value="GATE_9"),
        "model_name": _set("model_name", value="other_model"),
        "service": _set("service", value="other_service"),
        "inventory_version": _set("inventory_version", value="candidate-site-view-v1"),
        "source_contract": _set("source_contract", value="model_ready.other@v1"),
        "stale_observed_at": _set("observed_at", value="2026-01-01T00:00:00Z"),
        "unknown_field": _set("synthetic_metric", value=0.1),
        "artifact_hashes_missing": lambda bad: bad.pop("artifact_hashes"),
        "handback_hash": _set("artifact_hashes", "handback_hash", value="0" * 64),
        "model_card_hash_format": _set("artifact_hashes", "model_card_hash", value="not-a-hash"),
        "integrity_model_card_hash": _set("integrity", "model_card_hash", value="0" * 64),
        "forged_population_digest": lambda bad: [
            part.update(mature_population_digest="0" * 64)
            for part in (bad["benchmark_summary"], bad["handback"], bad["handback"]["outcome_backfill_contract"])
        ],
    }
    for name, mutate in mutations.items():
        bad = copy.deepcopy(receipt)
        mutate(bad)
        _rehashed(bad)
        for supplied in ({}, artifacts):
            headers, rows, _ = _report(tmp_path, bad, **supplied)
            assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED", name
            assert headers["Is Governed Disabled"] == "True", name
            assert headers["Reason Code"] == "UNTRUSTED_EVIDENCE", name
            assert headers["Evidence Verification"] == "UNTRUSTED", name
            assert not any(status == "PASS" for _, _, status in rows.values()), name

    # A card that is not the one the receipt is bound to is a mismatch, not a missing artifact.
    headers, rows, _ = _report(tmp_path, receipt, model_card={**card, "owner": "someone-else"})
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert rows["Normalized MAE Summary"][2] == "UNVERIFIED (UNTRUSTED_EVIDENCE)"


def test_markdown_report_contradicted_verdict_never_shows_passed(tmp_path, monkeypatch):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    records, source, result = _build_horizon_threshold_fixture("90d", 12500.00)
    receipt, card = _json_receipt(result, source)

    def _reason(bad: dict[str, Any]) -> None:
        bad.update(_tampered(bad, card, {("reason_code",): "NORMALIZED_MAE_EXCEEDED"})[0])

    def _summary_reason_only(bad: dict[str, Any]) -> None:
        bad["benchmark_summary"]["reason_code"] = "NORMALIZED_MAE_EXCEEDED"

    # The exact MAE still stands when only a declared verdict is wrong; a receipt whose own sections
    # disagree is not evidence for anything.
    for mutate, mae_status in (
        (_reason, "PASS"),
        (_summary_reason_only, "UNVERIFIED (UNTRUSTED_EVIDENCE)"),
        (lambda bad: bad["benchmark_summary"].update(is_gate2_passed=False), "PASS"),
        (lambda bad: bad["benchmark_summary"].update(status="GOVERNED_DISABLED"), "PASS"),
        (lambda bad: bad.update(gate_status="REJECTED_GOVERNED_DISABLED"), "UNVERIFIED (UNTRUSTED_EVIDENCE)"),
        (lambda bad: bad.update(is_governed_disabled=True), "UNVERIFIED (UNTRUSTED_EVIDENCE)"),
    ):
        bad = copy.deepcopy(receipt)
        mutate(bad)
        _rehashed(bad)
        for supplied in ({}, {"model_card": card, "dataset_manifest": records}):
            headers, rows, _ = _report(tmp_path, bad, **supplied)
            assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
            assert headers["Is Governed Disabled"] == headers["Handback Required"] == "True"
            assert headers["Reason Code"] == "UNTRUSTED_EVIDENCE"
            assert headers["Evidence Verification"] == "UNTRUSTED"
            assert [rows[label][2] for label in _REPORT_MAE_LABELS] == [mae_status] * 4


@pytest.mark.parametrize("bad_value", [None, [], "handback", 7])
def test_markdown_report_malformed_sections_render_unverified(tmp_path, monkeypatch, bad_value):
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    _, source, result = _build_horizon_threshold_fixture("90d", 12500.00, count=5)
    receipt, _ = _json_receipt(result, source)
    malformed = [{**copy.deepcopy(receipt), key: bad_value} for key in ("handback", "benchmark_summary", "integrity")]
    bad_reasons = copy.deepcopy(receipt)
    bad_reasons["handback"]["reasons"] = bad_value
    for bad in (*malformed, bad_reasons, bad_value):
        if isinstance(bad, dict) and isinstance(bad["integrity"], dict):
            _rehashed(bad)
        headers, rows, _ = _report(tmp_path, bad)
        assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
        assert headers["Evidence Verification"] == "UNTRUSTED"
        for label in _REPORT_MAE_LABELS:
            assert rows[label] == ("UNVERIFIED", rows[label][1], "UNVERIFIED (UNTRUSTED_EVIDENCE)")


@pytest.mark.parametrize(("horizon_mature", "passed"), [(17500, True), (17499, False)])
def test_markdown_report_horizon_coverage_boundary_without_manifest(tmp_path, monkeypatch, horizon_mature, passed):
    """17500/25000 passes and 17499/25000 fails although both receipts round the horizon ratio to about 70%."""
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    records, source, result = _build_horizon_threshold_fixture(
        "90d", 12500.00, count=25001, m6_mature_limit=horizon_mature, immature_tail=1,
    )
    assert (result.eligible_count, result.mature_label_count) == (25001, 25000)
    assert (result.m6_mature_count, result.m12_mature_count) == (horizon_mature, horizon_mature)
    assert result.is_gate2_passed is passed
    receipt, card = _json_receipt(result, source)
    assert receipt["benchmark_summary"]["m6_coverage_ratio"] == 0.7

    for manifest in (records, None):
        headers, rows, content = _report(tmp_path, receipt, model_card=card, dataset_manifest=manifest)
        ambiguous = manifest is None and passed
        assert headers["Gate Status"] == ("REJECTED_GOVERNED_DISABLED" if ambiguous else receipt["gate_status"]), content
        assert headers["Reason Code"] == ("INSUFFICIENT_EXACT_EVIDENCE" if ambiguous else result.reason_code), content
        assert "Evidence Verification" not in headers, content
        if ambiguous:
            assert headers["Declared Gate Status (Rejected)"] == "PASSED"
            assert headers["Is Governed Disabled"] == headers["Handback Required"] == "True"
        expected = ("PASS" if passed else "FAIL") if manifest is not None else (
            "UNVERIFIED (ROUNDED_COVERAGE)" if passed else "FAIL"
        )
        assert rows["M6 Horizon Coverage"][2] == rows["M12 Horizon Coverage"][2] == expected
        assert [rows[label][2] for label in _REPORT_MAE_LABELS] == ["PASS"] * 4
        assert rows["Prediction Coverage (90d)"][2] == "PASS"
        assert rows["M6 Prediction Coverage"][2] == rows["M12 Prediction Coverage"][2] == "PASS"
        verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=manifest)
        if manifest is not None:
            assert verification.is_valid, verification.errors
        else:
            # The public verifier still requires an authoritative manifest for these digests.
            # Missing artifacts are not contradictions in the report's threshold evidence.
            assert verification.errors and all("must be 'UNAVAILABLE'" in err for err in verification.errors)
            stripped, stripped_card = _json_receipt(_without_digests(result), source)
            verification = verify_sitescore_gate2_receipt(stripped, model_card_artifact=stripped_card)
            assert verification.is_valid, verification.errors

    if not passed:
        forged, forged_card = _forge_active_governed_receipt(receipt, card)
        verification = verify_sitescore_gate2_receipt(forged, model_card_artifact=forged_card)
        assert not verification.is_valid
        assert any("gate_status mismatch" in err for err in verification.errors)
        headers, _, _ = _report(tmp_path, forged)
        assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
        assert headers["Evidence Verification"] == "UNTRUSTED"


@pytest.mark.parametrize(("predicted", "status"), [(12500.00, "PASS"), (12500.01, "FAIL")])
def test_markdown_report_from_cli_verifies_against_fetched_inventory(tmp_path, monkeypatch, predicted, status):
    """The real CLI hands its card and fetched rows to the report, so nothing is left unconfirmed."""
    from product_ops.modeling.sitescore_outcome_benchmark import main

    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    rows = [
        _with_prediction(_view_row(f"store-{idx}", realized_90d_net_revenue=10000.0), "90d", predicted)
        for idx in range(200)
    ]
    _install_fake_inventory(monkeypatch, rows, has_predictions_table=True)
    evidence = tmp_path / "evidence.md"
    assert main([
        "--db-url", "postgresql://mock", "--observed-at", "2026-12-13T00:00:00Z",
        "--output-receipt", str(tmp_path / "receipt.json"), "--output-model-card", str(tmp_path / "card.json"),
        "--output-evidence", str(evidence),
    ]) == 0
    content = evidence.read_text(encoding="utf-8")
    headers, table = _parse_markdown_report(content)
    assert "Not Confirmed" not in content and "UNTRUSTED" not in content, content
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Reason Code"] == "MISSING_GOVERNED_LINEAGE"
    assert table["Normalized MAE (90d)"][2] == status
    assert "does not approve or activate a model" in content


@pytest.mark.parametrize("cleanup_failure", ["cursor", "connection"])
def test_markdown_cli_cleanup_failure_keeps_final_receipt_manifest_consistent(tmp_path, monkeypatch, cleanup_failure):
    from product_ops.modeling.sitescore_outcome_benchmark import main

    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    rows = [_with_prediction(_view_row("synthetic-store", realized_90d_net_revenue=10000), "90d", 12500)]
    _install_fake_inventory(monkeypatch, rows, has_predictions_table=True, cleanup_failure=cleanup_failure)
    receipt_path, card_path, evidence = (tmp_path / name for name in ("receipt.json", "card.json", "evidence.md"))
    assert main([
        "--db-url", "postgresql://mock", "--observed-at", "2026-12-13T00:00:00Z",
        "--output-receipt", str(receipt_path), "--output-model-card", str(card_path),
        "--output-evidence", str(evidence),
    ]) == 0
    receipt, card = json.loads(receipt_path.read_text()), json.loads(card_path.read_text())
    headers, table = _parse_markdown_report(evidence.read_text())
    assert receipt["provenance"] == "unreachable_db"
    assert receipt["handback"]["reason_code"] == headers["Reason Code"] == "DB_INVENTORY_UNREACHABLE"
    assert receipt["benchmark_summary"]["observed_count"] == 0
    assert card["release_status"] == "GOVERNED_DISABLED"
    assert verify_sitescore_gate2_receipt(receipt, model_card_artifact=card).is_valid
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert "Evidence Verification" not in headers
    assert not any(status == "PASS" for _, _, status in table.values())
    assert f"synthetic {cleanup_failure} cleanup failure" in headers["Database Error"]

    # The caller's handoff container remains empty too, independently of Markdown rendering.
    fetched: list[dict[str, Any]] = []
    result = run_benchmark_from_inventory(db_url="postgresql://mock", observed_at=_MATRIX_OBSERVED, fetched_rows=fetched)
    assert result.reason_code == "DB_INVENTORY_UNREACHABLE"
    assert fetched == []


@pytest.mark.parametrize("missing_bounds", [False, True])
def test_markdown_source_substitution_is_not_trusted_as_mae_evidence(tmp_path, monkeypatch, missing_bounds):
    """A synthetic substitution remains invalid even if the same source also lacks intervals."""
    _freeze_verifier_clock(monkeypatch, _NO_MANIFEST_OBSERVED_AT)
    rows = [
        _with_prediction(_view_row(f"synthetic-{idx}", realized_90d_net_revenue=100 + idx), "90d", 100 + idx)
        for idx in range(5)
    ]
    if missing_bounds:
        for row in rows:
            row.update(p10=None, p90=None)
    source = _prediction_source(rows)
    result = evaluate_sitescore_opening_outcome_benchmark(
        rows, prediction_receipt=source, provenance="pg16_query", observed_at=_MATRIX_OBSERVED,
    )
    assert not result.prediction_source_verified
    receipt, card = _json_receipt(result, source)
    verification = verify_sitescore_gate2_receipt(receipt, model_card_artifact=card, dataset_manifest=rows)
    assert not verification.is_valid
    assert any("y_pred=y_true" in err for err in verification.errors)
    headers, table, _ = _report(tmp_path, receipt, model_card=card, dataset_manifest=rows)
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Evidence Verification"] == "UNTRUSTED"
    assert table["Normalized MAE (90d)"][2] == "UNVERIFIED (UNTRUSTED_EVIDENCE)"
    assert table["Normalized MAE Summary"][2] != "PASS"
