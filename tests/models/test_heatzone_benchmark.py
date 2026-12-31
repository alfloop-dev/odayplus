from __future__ import annotations

from datetime import UTC, datetime

import pytest

from models.shared_ml.model_ready_receipt import (
    RECEIPT_KIND,
    compute_receipt_sha256,
)
from models.shared_ml.production_contracts import PRODUCTION_MODEL_CONTRACTS
from product_ops.modeling.heatzone_benchmark import (
    MINIMUM_REQUIRED_LABELS,
    compute_benchmark_receipt_sha256,
    evaluate_heatzone_benchmark,
    generate_benchmark_report_md,
    generate_data_handback_json,
    generate_gate1_receipt,
    main,
    validate_gate1_receipt,
)


def _mock_inventory_receipt(count: int = 0) -> dict:
    receipt = {
        "schema_version": 1,
        "kind": RECEIPT_KIND,
        "inventory_version": "test-inventory-v1",
        "observed_at": "2026-07-30T12:00:00Z",
        "auto_seeded": False,
        "capabilities": {
            "heatzone": {
                "relation": "model_ready.heatzone_training_view",
                "view_version": "heatzone-training-view-v2",
                "observed_count": count,
                "eligible_count": count,
            }
        },
    }
    receipt["integrity"] = {"content_sha256": compute_receipt_sha256(receipt)}
    return receipt


def _mock_valid_evidence() -> dict:
    return {
        "dataset_snapshot_hash": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
        "model_artifact_hash": "b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3",
        "evaluation_split": "heatzone_test_28d_outcome_v1",
        "governed_baseline_hash": "c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
        "population_ranking_ndcg": 0.75,
        "top_k_survey_rate": 0.60,
        "baseline_population_ndcg": 0.50,
        "baseline_survey_rate": 0.30,
    }


def test_heatzone_benchmark_evaluation_fails_closed_when_labels_insufficient() -> None:
    result = evaluate_heatzone_benchmark(
        observed_labels=50,
        eligible_labels=50,
    )
    assert result["verdict"] == "FAIL_CLOSED"
    assert result["governed_disabled"] is True
    assert result["unavailable_reason"] == "DATA_CONTRACT_NOT_MATURE"
    assert result["minimum_required_labels"] == MINIMUM_REQUIRED_LABELS
    assert result["benchmark_results"]["evaluated"] is False
    assert "below the activation threshold" in result["benchmark_results"]["reason"]


def test_heatzone_benchmark_evaluation_fails_closed_when_evidence_unresolved() -> None:
    result = evaluate_heatzone_benchmark(
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.75,
        top_k_survey_rate=0.60,
        benchmark_evidence=None,
    )
    assert result["verdict"] == "FAIL_CLOSED"
    assert result["governed_disabled"] is True
    assert result["unavailable_reason"] == "BENCHMARK_EVIDENCE_NOT_RESOLVED"
    assert result["benchmark_results"]["evaluated"] is False
    assert "immutable measured benchmark evidence" in result["benchmark_results"]["reason"]


def test_heatzone_benchmark_evaluation_passes_when_sufficient_labels_evidence_and_metrics_met(tmp_path, monkeypatch) -> None:
    evidence = _mock_valid_evidence()
    auth_file = tmp_path / "AUTHORITATIVE_EVIDENCE.json"
    import json
    auth_file.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.AUTHORITATIVE_EVIDENCE_PATH", auth_file)

    result = evaluate_heatzone_benchmark(
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.75,
        top_k_survey_rate=0.60,
        benchmark_evidence=evidence,
    )
    assert result["verdict"] == "PASSED"
    assert result["governed_disabled"] is False
    assert result["unavailable_reason"] is None
    assert result["benchmark_results"]["evaluated"] is True
    assert result["benchmark_results"]["population_ranking_outperformed"] is True
    assert result["benchmark_results"]["top_k_survey_rate_improved"] is True
    assert result["benchmark_evidence"] == evidence


def test_heatzone_benchmark_evaluation_fails_closed_when_metrics_below_baseline(tmp_path, monkeypatch) -> None:
    evidence = _mock_valid_evidence()
    evidence["population_ranking_ndcg"] = 0.40
    evidence["top_k_survey_rate"] = 0.20
    auth_file = tmp_path / "AUTHORITATIVE_EVIDENCE.json"
    import json
    auth_file.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.AUTHORITATIVE_EVIDENCE_PATH", auth_file)

    result = evaluate_heatzone_benchmark(
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.40,  # Below 0.50
        top_k_survey_rate=0.20,        # Below 0.30
        benchmark_evidence=evidence,
    )
    assert result["verdict"] == "FAIL_CLOSED"
    assert result["governed_disabled"] is True
    assert result["unavailable_reason"] == "BENCHMARK_METRICS_NOT_MET"
    assert result["benchmark_results"]["evaluated"] is True
    assert result["benchmark_results"]["population_ranking_outperformed"] is False
    assert result["benchmark_results"]["top_k_survey_rate_improved"] is False


def test_evaluate_heatzone_benchmark_rejects_lowered_baselines() -> None:
    with pytest.raises(ValueError, match="cannot be below canonical baseline"):
        evaluate_heatzone_benchmark(
            observed_labels=250,
            eligible_labels=250,
            population_ranking_ndcg=0.75,
            top_k_survey_rate=0.60,
            baseline_population_ndcg=0.01,
        )

    with pytest.raises(ValueError, match="cannot be below canonical baseline"):
        evaluate_heatzone_benchmark(
            observed_labels=250,
            eligible_labels=250,
            population_ranking_ndcg=0.75,
            top_k_survey_rate=0.60,
            baseline_survey_rate=0.01,
        )


def test_heatzone_benchmark_evaluation_rejects_negative_or_impossible_counts() -> None:
    with pytest.raises(ValueError, match="observed_labels must be a non-negative integer"):
        evaluate_heatzone_benchmark(observed_labels=-1, eligible_labels=0)

    with pytest.raises(ValueError, match="eligible_labels must be a non-negative integer"):
        evaluate_heatzone_benchmark(observed_labels=100, eligible_labels=-5)

    with pytest.raises(ValueError, match="cannot exceed observed_labels"):
        evaluate_heatzone_benchmark(observed_labels=50, eligible_labels=100)


def test_evaluate_heatzone_benchmark_rejects_non_finite_and_out_of_domain_metrics() -> None:
    with pytest.raises(ValueError, match="in range"):
        evaluate_heatzone_benchmark(observed_labels=250, eligible_labels=250, population_ranking_ndcg=999.0)

    with pytest.raises(ValueError, match="in range"):
        evaluate_heatzone_benchmark(observed_labels=250, eligible_labels=250, top_k_survey_rate=-0.1)

    with pytest.raises(ValueError, match="finite number"):
        evaluate_heatzone_benchmark(observed_labels=250, eligible_labels=250, population_ranking_ndcg=float("nan"))

    with pytest.raises(ValueError, match="finite number"):
        evaluate_heatzone_benchmark(observed_labels=250, eligible_labels=250, top_k_survey_rate=float("inf"))


def test_generate_gate1_receipt_creates_valid_structure_and_sha256() -> None:
    now = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)
    inv = _mock_inventory_receipt()
    receipt = generate_gate1_receipt(inv, evaluated_at=now)

    assert receipt["task_id"] == "ODP-PLAN-HEATZONE-OUTCOME-001"
    assert receipt["kind"] == "heatzone-gate1-benchmark-receipt"
    assert receipt["inventory_version"] == inv["inventory_version"]
    assert receipt["inventory_observed_at"] == inv["observed_at"]
    assert receipt["inventory_sha256"] == inv["integrity"]["content_sha256"]
    assert receipt["relation"] == inv["capabilities"]["heatzone"]["relation"]
    assert receipt["contract_version"] == inv["capabilities"]["heatzone"]["view_version"]
    assert receipt["auto_seeded"] is False
    assert receipt["verdict"] == "FAIL_CLOSED"
    assert receipt["governed_disabled"] is True
    assert receipt["unavailable_reason"] == "DATA_CONTRACT_NOT_MATURE"

    # Integrity hash verification
    expected_hash = compute_benchmark_receipt_sha256(receipt)
    assert receipt["integrity"]["content_sha256"] == expected_hash

    # Validate against inventory receipt
    validate_gate1_receipt(receipt, inv)


def test_validate_gate1_receipt_fails_closed_on_inventory_loader_failure(monkeypatch) -> None:
    inv = _mock_inventory_receipt()
    receipt = generate_gate1_receipt(inv)

    def _mock_failing_loader():
        raise OSError("canonical inventory receipt unreadable")

    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.load_model_ready_receipt", _mock_failing_loader)

    with pytest.raises(ValueError, match="Gate 1 receipt lineage validation failed closed"):
        validate_gate1_receipt(receipt, inventory_receipt=None)


def test_gate1_receipt_validate_catches_tampered_integrity_hash() -> None:
    now = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)
    inv = _mock_inventory_receipt()
    receipt = generate_gate1_receipt(inv, evaluated_at=now)

    # Tamper with count without recomputing hash
    receipt["eligible_labels"] = 999
    with pytest.raises(ValueError, match="Gate 1 receipt integrity mismatch"):
        validate_gate1_receipt(receipt, inv)


def test_gate1_receipt_validate_rejects_forged_passed_receipt() -> None:
    now = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)
    inv = _mock_inventory_receipt()
    receipt = generate_gate1_receipt(
        inv,
        evaluated_at=now,
        observed_labels=999,
        eligible_labels=999,
        population_ranking_ndcg=0.9,
        top_k_survey_rate=0.9,
    )
    # Recompute self-consistent hash for forged receipt
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)

    # validate_gate1_receipt against actual inventory MUST fail due to count mismatch vs inventory!
    with pytest.raises(ValueError, match="Receipt observed_labels 999 does not match inventory 0"):
        validate_gate1_receipt(receipt, inv)


def test_gate1_receipt_validate_rejects_forged_passed_with_ndcg_below_baseline(tmp_path, monkeypatch) -> None:
    import json
    evidence = _mock_valid_evidence()
    auth_file = tmp_path / "AUTHORITATIVE_EVIDENCE.json"
    auth_file.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.AUTHORITATIVE_EVIDENCE_PATH", auth_file)

    inv = _mock_inventory_receipt(250)

    receipt = generate_gate1_receipt(
        inv,
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.40,  # Below 0.50 baseline
        top_k_survey_rate=0.60,
        benchmark_evidence=evidence,
    )
    # Force self-consistent PASSED claims with bad ndcg
    receipt["verdict"] = "PASSED"
    receipt["governed_disabled"] = False
    receipt["unavailable_reason"] = None
    receipt["benchmark_results"]["evaluated"] = True
    receipt["benchmark_results"]["population_ranking_outperformed"] = True
    receipt["benchmark_results"]["top_k_survey_rate_improved"] = True
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)

    with pytest.raises(ValueError, match="Verdict PASSED requires observed_ndcg"):
        validate_gate1_receipt(receipt, inv)


def test_gate1_receipt_validate_rejects_forged_passed_with_survey_rate_below_baseline(tmp_path, monkeypatch) -> None:
    import json
    evidence = _mock_valid_evidence()
    auth_file = tmp_path / "AUTHORITATIVE_EVIDENCE.json"
    auth_file.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.AUTHORITATIVE_EVIDENCE_PATH", auth_file)

    inv = _mock_inventory_receipt(250)

    receipt = generate_gate1_receipt(
        inv,
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.75,
        top_k_survey_rate=0.20,  # Below 0.30 baseline
        benchmark_evidence=evidence,
    )
    receipt["verdict"] = "PASSED"
    receipt["governed_disabled"] = False
    receipt["unavailable_reason"] = None
    receipt["benchmark_results"]["evaluated"] = True
    receipt["benchmark_results"]["population_ranking_outperformed"] = True
    receipt["benchmark_results"]["top_k_survey_rate_improved"] = True
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)

    with pytest.raises(ValueError, match="Verdict PASSED requires observed_survey_rate"):
        validate_gate1_receipt(receipt, inv)


def test_gate1_receipt_validate_rejects_metric_and_baseline_drift(tmp_path, monkeypatch) -> None:
    import json
    evidence = _mock_valid_evidence()
    auth_file = tmp_path / "AUTHORITATIVE_EVIDENCE.json"
    auth_file.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.AUTHORITATIVE_EVIDENCE_PATH", auth_file)

    inv = _mock_inventory_receipt(250)

    # Receipt observed_ndcg (0.85) drifts from authoritative evidence (0.75)
    receipt = generate_gate1_receipt(
        inv,
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.85,
        top_k_survey_rate=0.60,
        benchmark_evidence=evidence,
    )
    receipt["verdict"] = "PASSED"
    receipt["governed_disabled"] = False
    receipt["unavailable_reason"] = None
    receipt["benchmark_results"]["evaluated"] = True
    receipt["benchmark_results"]["population_ranking_outperformed"] = True
    receipt["benchmark_results"]["top_k_survey_rate_improved"] = True
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)

    with pytest.raises(ValueError, match="exact measured/baseline metrics bound to registered authoritative evidence"):
        validate_gate1_receipt(receipt, inv)


def test_benchmark_public_apis_reject_custom_authority_path_kwarg() -> None:
    inv = _mock_inventory_receipt()
    receipt = generate_gate1_receipt(inv)
    evidence = _mock_valid_evidence()

    with pytest.raises(TypeError, match="unexpected keyword argument"):
        evaluate_heatzone_benchmark(250, 250, authoritative_evidence_path="/tmp/foo.json")

    with pytest.raises(TypeError, match="unexpected keyword argument"):
        generate_gate1_receipt(inv, allow_custom_authority_path=True)

    with pytest.raises(TypeError, match="unexpected keyword argument"):
        validate_gate1_receipt(receipt, inv, authoritative_evidence_path="/tmp/foo.json")

    from product_ops.modeling.heatzone_benchmark import resolve_heatzone_benchmark_evidence
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        resolve_heatzone_benchmark_evidence(evidence, allow_custom_path=True)


def test_regression_arbitrary_path_cannot_activate_passed_verdict(tmp_path) -> None:
    import json
    attacker_evidence = _mock_valid_evidence()
    attacker_evidence["population_ranking_ndcg"] = 0.99
    attacker_evidence["top_k_survey_rate"] = 0.99
    attacker_file = tmp_path / "attacker_evidence.json"
    attacker_file.write_text(json.dumps(attacker_evidence), encoding="utf-8")

    # Attacker calls evaluate_heatzone_benchmark with attacker evidence
    # Without monkeypatching fixed AUTHORITATIVE_EVIDENCE_PATH, resolution checks fixed disk path only!
    res = evaluate_heatzone_benchmark(
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.99,
        top_k_survey_rate=0.99,
        benchmark_evidence=attacker_evidence,
    )
    assert res["verdict"] == "FAIL_CLOSED"
    assert res["governed_disabled"] is True
    assert res["unavailable_reason"] == "BENCHMARK_EVIDENCE_NOT_RESOLVED"


def test_gate1_receipt_validate_rejects_forged_passed_with_invalid_hash_format(tmp_path) -> None:
    inv = _mock_inventory_receipt(250)

    bad_evidence = {
        "dataset_snapshot_hash": "not_a_64_hex_hash",
        "model_artifact_hash": "b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3",
        "evaluation_split": "heatzone_test_28d_outcome_v1",
        "governed_baseline_hash": "c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
    }
    receipt = generate_gate1_receipt(
        inv,
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.75,
        top_k_survey_rate=0.60,
        benchmark_evidence=bad_evidence,
    )
    receipt["verdict"] = "PASSED"
    receipt["governed_disabled"] = False
    receipt["unavailable_reason"] = None
    receipt["benchmark_results"]["evaluated"] = True
    receipt["benchmark_results"]["population_ranking_outperformed"] = True
    receipt["benchmark_results"]["top_k_survey_rate_improved"] = True
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)

    with pytest.raises(ValueError, match="Verdict PASSED requires valid immutable benchmark_evidence"):
        validate_gate1_receipt(receipt, inv)


def test_gate1_receipt_validate_rejects_passed_without_benchmark_evidence() -> None:
    inv = _mock_inventory_receipt(250)

    now = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)
    receipt = generate_gate1_receipt(
        inv,
        evaluated_at=now,
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.80,
        top_k_survey_rate=0.60,
    )
    # Without benchmark_evidence, verdict is FAIL_CLOSED
    assert receipt["verdict"] == "FAIL_CLOSED"
    assert receipt["unavailable_reason"] == "BENCHMARK_EVIDENCE_NOT_RESOLVED"

    # Forcing verdict to PASSED without evidence must fail validation
    receipt["verdict"] = "PASSED"
    receipt["governed_disabled"] = False
    receipt["unavailable_reason"] = None
    receipt["benchmark_results"]["evaluated"] = True
    receipt["benchmark_results"]["population_ranking_outperformed"] = True
    receipt["benchmark_results"]["top_k_survey_rate_improved"] = True
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)
    with pytest.raises(ValueError, match="Verdict PASSED requires valid immutable benchmark_evidence"):
        validate_gate1_receipt(receipt, inv)


def test_gate1_receipt_validate_rejects_contradictory_verdict_states() -> None:
    inv = _mock_inventory_receipt()
    receipt = generate_gate1_receipt(inv)

    # Forge receipt to claim PASSED while keeping eligible_labels < 200
    receipt["verdict"] = "PASSED"
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)
    with pytest.raises(ValueError, match="Receipt verdict must be FAIL_CLOSED when eligible_labels"):
        validate_gate1_receipt(receipt)

    # Forge receipt to claim PASSED with governed_disabled=True
    receipt["eligible_labels"] = 250
    receipt["observed_labels"] = 250
    receipt["governed_disabled"] = True
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)
    with pytest.raises(ValueError, match="Verdict PASSED contradicts governed_disabled=True"):
        validate_gate1_receipt(receipt)


def test_gate1_receipt_validate_rejects_auto_seeded_true() -> None:
    inv = _mock_inventory_receipt()
    receipt = generate_gate1_receipt(inv)
    receipt["auto_seeded"] = True
    receipt["integrity"]["content_sha256"] = compute_benchmark_receipt_sha256(receipt)
    with pytest.raises(ValueError, match="auto_seeded must be False"):
        validate_gate1_receipt(receipt)


def test_report_md_and_handback_json_verdict_aware_when_passed_and_fail_closed(tmp_path, monkeypatch) -> None:
    import json
    evidence = _mock_valid_evidence()
    auth_file = tmp_path / "AUTHORITATIVE_EVIDENCE.json"
    auth_file.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.AUTHORITATIVE_EVIDENCE_PATH", auth_file)

    inv = _mock_inventory_receipt(250)

    passed_receipt = generate_gate1_receipt(
        inv,
        observed_labels=250,
        eligible_labels=250,
        population_ranking_ndcg=0.75,
        top_k_survey_rate=0.60,
        benchmark_evidence=evidence,
    )
    assert passed_receipt["verdict"] == "PASSED"

    report_md = generate_benchmark_report_md(passed_receipt)
    assert "**Verdict**: **✅ PASSED**" in report_md
    assert "APPROVED FOR ACTIVATION" in report_md
    assert "DATA_CONTRACT_NOT_MATURE" not in report_md

    handback_json = generate_data_handback_json(passed_receipt)
    assert handback_json["status"] == "PASSED"
    assert handback_json["handback_type"] == "GATE1_BENCHMARK_PASSED"
    assert handback_json["unavailable_reason"] is None
    assert handback_json["current_inventory"]["shortfall"] == 0

    # Fail closed receipt
    fail_receipt = generate_gate1_receipt(_mock_inventory_receipt())
    assert fail_receipt["verdict"] == "FAIL_CLOSED"

    fail_report_md = generate_benchmark_report_md(fail_receipt)
    assert "**Verdict**: **❌ FAIL CLOSED**" in fail_report_md
    assert "DATA_CONTRACT_NOT_MATURE" in fail_report_md

    fail_handback_json = generate_data_handback_json(fail_receipt)
    assert fail_handback_json["status"] == "GOVERNED_DISABLED"
    assert fail_handback_json["handback_type"] == "LABEL_INVENTORY_INSUFFICIENT"
    assert fail_handback_json["current_inventory"]["shortfall"] == 200


@pytest.mark.parametrize(
    "case",
    ["UNKNOWN", "SIMULATED", "NOT_QUERIED", "PARTIAL", "OBSERVATION_UNBOUND", "QUALITY_UNMEASURED"],
)
def test_gate1_refuses_v2_before_counts_or_successful_benchmark(case, tmp_path, monkeypatch) -> None:
    import json

    from tests.models.test_model_ready_receipt_origin import _v2_refusal_case

    inventory, refusal = _v2_refusal_case(case, tmp_path, service="heatzone")
    # Construct a previously valid PASSED Gate 1 with authoritative measured
    # benchmark evidence, then try to rebind it to an inadmissible v2 inventory.
    evidence = _mock_valid_evidence()
    authority = tmp_path / "benchmark-evidence.json"
    authority.write_text(json.dumps(evidence), encoding="utf-8")
    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.AUTHORITATIVE_EVIDENCE_PATH", authority)
    historical = _mock_inventory_receipt(200)
    passed = generate_gate1_receipt(
        historical, population_ranking_ndcg=0.75, top_k_survey_rate=0.60,
        benchmark_evidence=evidence,
    )
    assert passed["verdict"] == "PASSED"
    validate_gate1_receipt(passed, historical)

    def must_not_evaluate(**kwargs):
        pytest.fail("inadmissible receipt reached benchmark evaluation")

    monkeypatch.setattr("product_ops.modeling.heatzone_benchmark.evaluate_heatzone_benchmark", must_not_evaluate)
    with pytest.raises(ValueError, match=refusal):
        generate_gate1_receipt(
            inventory, observed_labels=10_000, eligible_labels=10_000,
            population_ranking_ndcg=0.99, top_k_survey_rate=0.99,
            benchmark_evidence=evidence,
        )
    # Even null counts must reach canonical refusal, not int(None)/count errors.
    passed.update(
        inventory_version=inventory["inventory_version"],
        inventory_observed_at=inventory["observed_at"],
        inventory_sha256=inventory["integrity"]["content_sha256"],
        observed_labels=inventory["capabilities"]["heatzone"]["observed_count"],
        eligible_labels=inventory["capabilities"]["heatzone"]["eligible_count"],
    )
    passed["integrity"] = {"content_sha256": compute_benchmark_receipt_sha256(passed)}
    with pytest.raises(ValueError, match=refusal):
        validate_gate1_receipt(passed, inventory)


@pytest.mark.parametrize("version", [1, True, 1.0, "1", 3, None])
def test_gate1_cannot_treat_relabelled_v2_as_historical_v1(version, tmp_path) -> None:
    from tests.models.test_model_ready_receipt_origin import _v2_refusal_case

    inventory, _ = _v2_refusal_case("UNKNOWN", tmp_path, service="heatzone")
    inventory["schema_version"] = version
    inventory["integrity"] = {"content_sha256": compute_receipt_sha256(inventory)}
    gate = generate_gate1_receipt(_mock_inventory_receipt())
    with pytest.raises(ValueError, match="not trustworthy"):
        generate_gate1_receipt(inventory)
    with pytest.raises(ValueError, match="not trustworthy"):
        validate_gate1_receipt(gate, inventory)


def test_gate1_checks_inventory_integrity_even_for_direct_inputs(tmp_path) -> None:
    from tests.models.test_model_ready_receipt_origin import _v2_refusal_case

    inventory, _ = _v2_refusal_case("UNKNOWN", tmp_path, service="heatzone")
    gate = generate_gate1_receipt(_mock_inventory_receipt())
    inventory["capabilities"]["heatzone"]["observed_count"] += 1
    with pytest.raises(ValueError, match="integrity hash mismatch"):
        generate_gate1_receipt(inventory)
    with pytest.raises(ValueError, match="integrity hash mismatch"):
        validate_gate1_receipt(gate, inventory)


def test_heatzone_production_contract_remains_governed_disabled() -> None:
    contract = PRODUCTION_MODEL_CONTRACTS["heatzone"]
    assert contract.service == "heatzone"
    assert contract.model_name == "heatzone_priority"
    assert contract.unavailable_reason == "DATA_CONTRACT_NOT_MATURE"
    assert contract.governed_disabled_binding is not None
    assert contract.governed_disabled_binding.reason_code == "DATA_CONTRACT_NOT_MATURE"
    assert contract.governed_disabled_binding.activation_threshold == MINIMUM_REQUIRED_LABELS


def test_generate_and_verify_cli(tmp_path) -> None:
    receipt_file = tmp_path / "receipt.json"
    report_file = tmp_path / "report.md"
    handback_file = tmp_path / "handback.json"

    # Run generate via CLI
    ret = main([
        "generate",
        "--receipt-output", str(receipt_file),
        "--report-output", str(report_file),
        "--handback-output", str(handback_file),
    ])
    assert ret == 0
    assert receipt_file.exists()
    assert report_file.exists()
    assert handback_file.exists()

    # Run verify via CLI
    ret_verify = main([
        "verify",
        "--receipt-output", str(receipt_file),
    ])
    assert ret_verify == 0
