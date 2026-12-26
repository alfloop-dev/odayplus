from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from models.model_ready.contracts import MODEL_SPECS, ModelTrainingConfigurationError
from models.model_ready.storage import PostgresModelReadySource
from models.shared_ml import model_ready_receipt, production_contracts
from models.shared_ml.model_ready_receipt import (
    ModelReadyReceiptError,
    compute_receipt_sha256,
    load_model_ready_receipt,
)
from product_ops.modeling.model_ready_receipt import build_receipt, write_receipt
from product_ops.modeling.release import BoundedModelTrainingRelease
from product_ops.modeling.storage import ModelReadyInventory

SITESCORE = MODEL_SPECS["sitescore"]


class _InventorySource:
    """SIMULATED inventory; keyword arguments override the SiteScore row only."""

    def __init__(self, **sitescore):
        self.sitescore = sitescore

    def inventory(self, spec):
        labeled = 1303 if spec.key == "forecastops" else 0
        inventory = ModelReadyInventory(
            model_key=spec.key,
            relation=spec.relation,
            contract_registry_exists=True,
            contract_version=spec.expected_view_version,
            contract_trainable=True,
            blocked_reason=None,
            relation_exists=True,
            available_columns=spec.required_columns,
            missing_columns=(),
            eligible_row_count=labeled,
            labeled_row_count=labeled,
            temporal_min=None,
            temporal_max=None,
        )
        return replace(inventory, **self.sitescore) if spec.key == "sitescore" else inventory


def test_checked_in_receipt_is_complete_and_integrity_checked() -> None:
    receipt = load_model_ready_receipt()
    assert receipt["auto_seeded"] is False
    assert set(receipt["capabilities"]) == {
        "forecastops",
        "avm",
        "sitescore",
        "heatzone",
    }
    assert receipt["capabilities"]["avm"]["observed_count"] == 0


def test_generator_observes_inventory_and_emits_reproducible_hash() -> None:
    receipt = build_receipt(
        _InventorySource(),
        inventory_version="pg16-test-v1",
        observed_at=datetime(2026, 7, 25, tzinfo=UTC),
    )
    assert receipt["capabilities"]["forecastops"]["eligible_count"] == 1303
    assert receipt["capabilities"]["sitescore"]["observed_count"] == 0
    assert receipt["integrity"]["content_sha256"] == compute_receipt_sha256(receipt)


def test_tampered_or_auto_seeded_receipt_fails_closed(tmp_path) -> None:
    receipt = build_receipt(
        _InventorySource(),
        inventory_version="pg16-test-v1",
        observed_at=datetime(2026, 7, 25, tzinfo=UTC),
    )
    receipt["capabilities"]["avm"]["observed_count"] = 1
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ModelReadyReceiptError, match="integrity hash mismatch"):
        load_model_ready_receipt(path)

    receipt["integrity"]["content_sha256"] = compute_receipt_sha256(receipt)
    receipt["auto_seeded"] = True
    receipt["integrity"]["content_sha256"] = compute_receipt_sha256(receipt)
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ModelReadyReceiptError, match="auto_seeded"):
        load_model_ready_receipt(path)


def test_write_receipt_will_not_replace_immutable_evidence(tmp_path) -> None:
    receipt = build_receipt(
        _InventorySource(),
        inventory_version="pg16-test-v1",
        observed_at=datetime(2026, 7, 25, tzinfo=UTC),
    )
    path = tmp_path / "receipt.json"
    write_receipt(receipt, path)
    write_receipt(receipt, path)
    changed = dict(receipt, inventory_version="pg16-test-v2")
    with pytest.raises(FileExistsError):
        write_receipt(changed, path)


def _sitescore_source(count: int, **overrides) -> _InventorySource:
    return _InventorySource(
        **{
            "eligible_row_count": count,
            "labeled_row_count": count,
            "quality_measured_row_count": count,
            **overrides,
        }
    )


def _simulated_receipt(count: int = 200, source=None) -> dict:
    return build_receipt(
        source or _sitescore_source(count),
        inventory_version="SIMULATED-sitescore-activation-boundary",
        observed_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _load(receipt: dict, tmp_path) -> dict:
    """Load through the real loader with a self-consistent integrity hash."""
    receipt["integrity"] = {"content_sha256": compute_receipt_sha256(receipt)}
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return load_model_ready_receipt(path)


def _compose_contracts(receipt: dict, monkeypatch):
    """Execute the real capability registry against another receipt, in isolation."""
    name = "_sitescore_activation_production_contracts"
    spec = importlib.util.spec_from_file_location(name, production_contracts.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(model_ready_receipt, "load_model_ready_receipt", lambda: receipt)
    spec.loader.exec_module(module)
    return module


def _release(source: _InventorySource) -> BoundedModelTrainingRelease:
    # No service or artifact store: anything that reaches them fails loudly.
    return BoundedModelTrainingRelease(
        source=source, service=None, artifact_store=None, git_sha="a" * 40, actor="requester"
    )


@pytest.mark.parametrize(
    ("overrides", "minimum_rows_satisfied", "trainable"),
    [
        pytest.param({"count": 199}, False, False, id="199"),
        pytest.param({"count": 200}, True, True, id="200"),
        # The view's eligibility flag alone is not a label.
        pytest.param(
            {"count": 200, "labeled_row_count": 199, "quality_measured_row_count": 199},
            False,
            False,
            id="199-labeled",
        ),
        pytest.param(
            {"count": 200, "quality_measured_row_count": 199}, True, False, id="199-measured"
        ),
        pytest.param(
            {"count": 200, "quality_measured_row_count": None}, True, False, id="unmeasured"
        ),
        pytest.param({"count": 200, "contract_trainable": False}, True, False, id="blocked"),
    ],
)
def test_sitescore_inventory_boundary(overrides, minimum_rows_satisfied, trainable) -> None:
    item = _release(_sitescore_source(**overrides)).inventory(SITESCORE)
    assert item["minimum_rows"] == 200
    assert item["minimum_rows_satisfied"] is minimum_rows_satisfied
    assert item["trainable"] is trainable


def test_receipt_keeps_eligible_and_labeled_sitescore_counts_apart() -> None:
    receipt = _simulated_receipt(source=_sitescore_source(200, labeled_row_count=199))
    capability = receipt["capabilities"]["sitescore"]
    assert (capability["eligible_count"], capability["observed_count"]) == (200, 199)


@pytest.mark.parametrize("count", [199, 200, 10_000])
def test_receipt_count_never_enables_sitescore(count, tmp_path, monkeypatch) -> None:
    """The count is one condition; lifting the disablement stays a reviewed change.

    The loader accepts this receipt: neither its age nor the word SIMULATED in
    its version is judged there. Both must stay visible in the evidence.
    """
    contracts = _compose_contracts(_load(_simulated_receipt(count), tmp_path), monkeypatch)
    contract = contracts.PRODUCTION_MODEL_CONTRACTS["sitescore"]
    evidence = contract.governed_disabled_binding.to_audit_dict()

    assert "sitescore" in contracts.governed_disabled_services()
    assert "sitescore" not in contracts.production_model_names()
    assert contract.unavailable_reason == "DATA_CONTRACT_NOT_MATURE"
    assert (evidence["eligibleCount"], evidence["activationThreshold"]) == (count, 200)
    assert evidence["inventoryVersion"] == "SIMULATED-sitescore-activation-boundary"
    assert evidence["observedAt"] == "2026-01-01T00:00:00Z"
    assert "independent label-authority approval" in evidence["activationGate"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        pytest.param(None, "approval document is incomplete", id="missing"),
        pytest.param({"decision": "pending"}, "decision is not approved", id="undecided"),
        pytest.param({"approver": "requester"}, "self-review is prohibited", id="self-review"),
        pytest.param({"model_version": "sim-0"}, "does not bind", id="other-version"),
        pytest.param({"role": "label-authority"}, "approval role must be", id="label-role"),
        pytest.param({"role": "automated-validation-gate"}, "approval role must be", id="gate"),
        pytest.param({}, "existing approved rollback target", id="no-rollback"),
    ],
)
def test_200_simulated_labels_do_not_replace_release_approval(changes, message) -> None:
    release = _release(_sitescore_source(200))
    assert release.inventory(SITESCORE)["trainable"] is True
    approval = {} if changes is None else {
        "approval_id": "SIMULATED-approval",
        "model_name": SITESCORE.model_name,
        "model_version": "sim-1",
        "decision": "approved",
        "approver": "simulated-reviewer",
        "role": "model-review-board",
        "approved_at": "2026-01-01T00:00:00Z",
        "release_type": "full",
        "reason": "SIMULATED",
        **changes,
    }
    with pytest.raises(ModelTrainingConfigurationError, match=message):
        release.promote(
            spec=SITESCORE, version="sim-1", approval_payload=approval, rollback_target=None
        )


@pytest.mark.parametrize("auto_seeded", [True, None, 0, "false"])
def test_declared_synthetic_receipt_with_200_labels_is_refused(auto_seeded, tmp_path) -> None:
    with pytest.raises(ModelReadyReceiptError, match="auto_seeded must be exactly false"):
        _load({**_simulated_receipt(), "auto_seeded": auto_seeded}, tmp_path)


def test_missing_receipt_or_sitescore_evidence_fails_closed(tmp_path, monkeypatch) -> None:
    with pytest.raises(ModelReadyReceiptError, match="receipt is missing"):
        load_model_ready_receipt(tmp_path / "absent.json")

    for field, message in (("eligible_count", "non-negative integer"), ("view_version", "missing")):
        receipt = _simulated_receipt()
        del receipt["capabilities"]["sitescore"][field]
        with pytest.raises(ModelReadyReceiptError, match=message):
            _load(receipt, tmp_path)

    # The loader does not list required services; composing the registry does.
    receipt = _simulated_receipt()
    del receipt["capabilities"]["sitescore"]
    with pytest.raises(RuntimeError, match="no capability entry for 'sitescore'"):
        _compose_contracts(_load(receipt, tmp_path), monkeypatch)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"contract_registry_exists": False}, "view_contracts is unavailable"),
        ({"contract_version": None}, "view version is unavailable"),
    ],
)
def test_receipt_generation_refuses_unidentified_sitescore_source(overrides, message) -> None:
    with pytest.raises(RuntimeError, match=f"sitescore: .*{message}"):
        _simulated_receipt(source=_sitescore_source(200, **overrides))


def test_other_view_version_is_recorded_as_found_with_unread_zero_counts() -> None:
    """A version mismatch stops the row query: this 0 means "not counted"."""

    class _OtherVersionClient:
        def query_one(self, sql, params=()):
            if "to_regclass" in sql:
                return {"relation": params[0]}
            assert "FROM model_ready.view_contracts" in sql
            return {"view_version": "SIMULATED-other-version"}

        def query(self, sql, params=()):
            raise AssertionError("rows of another view version must not be read")

    source = PostgresModelReadySource(_OtherVersionClient())
    assert source.inventory(SITESCORE).blocked_reason == "MODEL_READY_CONTRACT_VERSION_MISMATCH"
    capability = _simulated_receipt(source=source)["capabilities"]["sitescore"]
    assert capability["view_version"] == "SIMULATED-other-version" != SITESCORE.expected_view_version
    assert (capability["eligible_count"], capability["observed_count"]) == (0, 0)
