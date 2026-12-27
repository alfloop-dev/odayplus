from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sys
from dataclasses import dataclass, replace
from dataclasses import field as dc_field
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from apps.api.app.routes.sitescore import create_sitescore_router
from delivery_toolchain.e2e.live_business_journeys import (
    EVIDENCE_SIMULATED,
    JOURNEYS_BY_ID,
    Credential,
    JourneyResult,
    JourneyRunner,
    ReleaseBinding,
    journey_scope,
    parse_scope,
)
from models.model_ready.contracts import MODEL_SPECS, ModelTrainingConfigurationError
from models.model_ready.storage import GcsArtifactStore, PostgresModelReadySource
from models.shared_ml import (
    ModelAlias,
    compute_content_digest,
    model_ready_receipt,
    production_contracts,
)
from models.shared_ml.model_ready_receipt import (
    ModelReadyReceiptError,
    compute_receipt_sha256,
    load_model_ready_receipt,
)
from modules.learninghub import LearningHubService
from product_ops.modeling.model_ready_receipt import build_receipt, write_receipt
from product_ops.modeling.release import BoundedModelTrainingRelease
from product_ops.modeling.storage import ModelReadyInventory
from tests.integration._learninghub_fixtures import prepare_candidate
from tests.integration._model_publish_flag_fixture import enable_model_publish
from tests.integration._operation_flag_fixtures import SITE_GO_FLAG, enable_operation_flag
from tests.integration.test_model_training_release import FakeGcsTransport, FakeQueryClient
from tests.integration.test_operator_canonical_wiring import CanonicalHarness, _seed_candidate
from tests.unit.test_network_canonical_review_projection import report as _sitescore_report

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


def _release_approval(**changes) -> dict[str, object]:
    return {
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
    approval = {} if changes is None else _release_approval(**changes)
    with pytest.raises(ModelTrainingConfigurationError, match=message):
        release.promote(
            spec=SITESCORE, version="sim-1", approval_payload=approval, rollback_target=None
        )


def test_complete_simulated_release_evidence_leaves_sitescore_disabled(
    tmp_path, monkeypatch
) -> None:
    """Every release gate passes in an isolated registry; only that registry changes."""
    source = _sitescore_source(200)
    transport = FakeGcsTransport()
    service = LearningHubService()
    enable_model_publish(service, tenant_id="SIMULATED-tenant")
    release = BoundedModelTrainingRelease(
        source=source,
        service=service,
        artifact_store=GcsArtifactStore("gs://oday-artifacts/models", transport),
        git_sha="abc1234",
        actor="requester",
    )
    assert release.inventory(SITESCORE)["trainable"] is True
    name, repository = SITESCORE.model_name, service.repository
    for version in ("sim-1", "sim-2"):
        candidate = prepare_candidate(service, version, model_name=name)
        # Store the bytes that the shared candidate fixture already points at.
        bucket, _, key = candidate.artifact_uri.removeprefix("gs://").partition("/")
        digest = compute_content_digest(version.encode())
        transport.upload(
            bucket=bucket,
            key=key,
            data=version.encode(),
            content_type="application/octet-stream",
            metadata={"sha256": digest},
        )
        card = repository.get_model_card(name, version)
        service.register_model_version(
            model_version=candidate._replace(monitoring_config={"artifact_sha256": digest}),
            model_card=card,
            validation_run=repository.get_validation_run(card.validation_run_id),
        )

    def promote(version, rollback_target, **changes):
        return release.promote(
            spec=SITESCORE,
            version=version,
            approval_payload=_release_approval(
                **{"approval_id": f"SIMULATED-{version}", "model_version": version, **changes}
            ),
            rollback_target=rollback_target,
        )

    # sim-1 is released first, so sim-2 has an approved version to roll back to.
    assert promote("sim-1", "sim-1")["status"] == "promoted"
    # With every other piece in place, sim-1's approval still cannot release sim-2.
    with pytest.raises(ModelTrainingConfigurationError, match="does not bind"):
        promote("sim-2", "sim-1", model_version="sim-1")
    with pytest.raises(ModelTrainingConfigurationError, match="existing approved rollback target"):
        promote("sim-2", None)
    assert repository.get_alias(name, ModelAlias.PRODUCTION).version == "sim-1"

    promoted = promote("sim-2", "sim-1")
    assert (promoted["status"], promoted["release_type"]) == ("promoted", "FULL")
    assert (promoted["version"], promoted["rollback_target"]) == ("sim-2", "sim-1")
    assert repository.get_alias(name, ModelAlias.PRODUCTION).version == "sim-2"
    assert repository.get_alias(name, ModelAlias.PREVIOUS_PRODUCTION).version == "sim-1"

    contracts = _compose_contracts(_load(_simulated_receipt(source=source), tmp_path), monkeypatch)
    for registry in (contracts, production_contracts):
        assert "sitescore" in registry.governed_disabled_services()
        assert "sitescore" not in registry.production_model_names()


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


def test_receipt_and_inventory_cannot_tell_view_installations_apart() -> None:
    """The version string survives SQL changes; the installed SQL digest is not output."""

    class _InstalledClient(FakeQueryClient):
        installer_sha256 = ""

        def query_one(self, sql, params=()):
            row = super().query_one(sql, params)
            if row and "installer_sha256" in row:
                row["installer_sha256"] = self.installer_sha256
            return row

    outputs = []
    for digest in ("a" * 64, "c" * 64):
        client = _InstalledClient(
            columns=SITESCORE.required_columns,
            rows=[{"data_quality_score": 1.0, "confidence": 1.0}] * 200,
            contract_version=SITESCORE.expected_view_version,
        )
        client.installer_sha256 = digest
        source = PostgresModelReadySource(client)
        item = _release(source).inventory(SITESCORE)
        capability = _simulated_receipt(source=source)["capabilities"]["sitescore"]
        # The fields a reviewer can compare when both come from one snapshot.
        assert capability["view_version"] == item["contract_version"]
        assert capability["eligible_count"] == item["eligible_row_count"] == 200
        assert capability["observed_count"] == item["labeled_row_count"] == 200
        assert digest not in json.dumps([item, capability])
        outputs.append((item, capability))
    assert outputs[0] == outputs[1]


def _simulated_governance_scope() -> dict:
    """Purely synthetic odp.live-business-journey-scope matching README section 4.4."""
    decision_id = "SIMULATED-decision-primary"
    return {
        "kind": "odp.live-business-journey-scope",
        "schema_version": 2,
        "evidence_class": "SIMULATED",
        "release_sha": "a" * 40,
        "manifest_digest": f"sha256:{'b' * 64}",
        "authorized_by": "simulated-owner",
        "authorization_ref": "SIMULATED-auth-ref-001",
        "journeys": {
            "governance": {
                "tenant_id": "d4fe5181-da2c-5438-bd12-230036ea6f59",
                "foreign_tenant_id": "e34f2117-de4b-478c-82fd-13c4ef428d42",
                "actors": {
                    "primary": "sim-primary",
                    "exporter": "sim-exporter",
                    "foreign_exporter": "sim-foreign-exporter",
                    "denied": "sim-denied",
                },
                "account_ids": {
                    "primary": "11111111-1111-4111-8111-111111111111",
                    "exporter": "22222222-2222-4222-8222-222222222222",
                    "foreign_exporter": "33333333-3333-4333-8333-333333333333",
                    "denied": "44444444-4444-4444-8444-444444444444",
                },
                "records": {
                    "approval_id": "SIMULATED-approval-primary",
                    "evidence_decision_id": decision_id,
                },
                "foreign_records": {
                    "approval_id": "SIMULATED-approval-foreign",
                    "evidence_decision_id": "SIMULATED-decision-foreign",
                },
                "approval_ref": "SIMULATED-gov-approval-001",
                "writes": {
                    "decision": {
                        "action": "approve",
                        "body": {
                            "action": "approve",
                            "reason": "SIMULATED governance approval",
                        },
                    },
                    "export_evidence_package": {
                        "action": "export",
                        "body": {
                            "modules": ["SiteScore"],
                            "decisionId": decision_id,
                            "expectedDecisionVersion": 1,
                            "contents": ["decision_log", "audit"],
                            "reason": "SIMULATED governance audit export",
                            "dateFrom": "2026-12-01T00:00:00Z",
                            "dateTo": "2026-12-26T23:59:59Z",
                            "format": "json",
                        },
                    },
                },
            }
        },
    }


def test_governance_handback_scope_matches_existing_validator_offline() -> None:
    document = _simulated_governance_scope()
    binding = ReleaseBinding(
        release_sha=document["release_sha"],
        manifest_digest=document["manifest_digest"],
        profile="dev-admin",
        caller_profile="dev-admin",
    )
    journeys, header, errors = parse_scope(document, binding=binding, evidence_class="SIMULATED")
    assert errors == []
    assert header["evidence_class"] == "SIMULATED"

    scope, blockers = journey_scope(JOURNEYS_BY_ID["governance"], journeys["governance"])
    assert blockers == []
    assert scope is not None
    assert scope.records["evidence_decision_id"] != scope.foreign["evidence_decision_id"]
    assert "sitescore" in production_contracts.governed_disabled_services()
    assert "sitescore" not in production_contracts.production_model_names()


def _drop_export_field(entry: dict, field: str) -> None:
    del entry["writes"]["export_evidence_package"]["body"][field]


def _set_export_field(entry: dict, field: str, value: object) -> None:
    entry["writes"]["export_evidence_package"]["body"][field] = value


def _drop_decision_action(entry: dict) -> None:
    del entry["writes"]["decision"]["body"]["action"]


def _mismatch_decision_action(entry: dict) -> None:
    entry["writes"]["decision"]["body"]["action"] = "reject"


def _rename_foreign_records(entry: dict) -> None:
    entry["foreign"] = entry.pop("foreign_records")


@pytest.mark.parametrize(
    ("mutate", "expected_fragment"),
    [
        pytest.param(
            lambda entry: _drop_export_field(entry, "contents"),
            "contents must select a unique non-empty subset",
            id="missing-contents",
        ),
        pytest.param(
            lambda entry: _drop_export_field(entry, "reason"),
            "canonical trimmed reason",
            id="missing-reason",
        ),
        pytest.param(
            lambda entry: _drop_export_field(entry, "dateFrom"),
            "valid ISO-8601 dateFrom and dateTo",
            id="missing-dateFrom",
        ),
        pytest.param(
            lambda entry: _drop_export_field(entry, "dateTo"),
            "valid ISO-8601 dateFrom and dateTo",
            id="missing-dateTo",
        ),
        pytest.param(
            lambda entry: _drop_export_field(entry, "format"),
            "format must be 'json'",
            id="missing-format",
        ),
        pytest.param(
            lambda entry: _set_export_field(entry, "format", "pdf"),
            "format must be 'json'",
            id="non-json-format",
        ),
        pytest.param(
            lambda entry: _set_export_field(entry, "dateFrom", "2026-12-27T00:00:00Z"),
            "dateFrom must not be after dateTo",
            id="reversed-window",
        ),
        pytest.param(
            _drop_decision_action,
            "writes.decision.body.action must equal the authorized action",
            id="missing-decision-body-action",
        ),
        pytest.param(
            _mismatch_decision_action,
            "writes.decision.body.action must equal the authorized action",
            id="mismatched-decision-body-action",
        ),
        pytest.param(
            _rename_foreign_records,
            "foreign_records.evidence_decision_id is required",
            id="foreign-instead-of-foreign-records",
        ),
    ],
)
def test_governance_handback_scope_rejects_missing_export_or_action_mismatch(
    mutate, expected_fragment
) -> None:
    entry = copy.deepcopy(_simulated_governance_scope()["journeys"]["governance"])
    mutate(entry)
    scope, blockers = journey_scope(JOURNEYS_BY_ID["governance"], entry)
    assert scope is None or blockers
    assert any(expected_fragment in reason for _, reason in blockers), blockers


# ---------------------------------------------------------------------------
# Step 8 offline contract tests: apps/api/app/routes/sitescore.py + NetworkReviewService
# ---------------------------------------------------------------------------

PRIMARY_TENANT = "d4fe5181-da2c-5438-bd12-230036ea6f59"
FOREIGN_TENANT = "e34f2117-de4b-478c-82fd-13c4ef428d42"
SITESCORE_DECISIONS_API = "/api/v1/sitescore/decisions"


def _actor_headers(
    subject: str,
    roles: str,
    tenant_id: str,
    *,
    if_actor_match: str | None = None,
    include_actor_match: bool = True,
    idempotency_key: str | None = None,
    correlation_id: str = "corr-sitescore-step8",
) -> dict[str, str]:
    headers = {
        "x-subject-id": subject,
        "x-roles": roles,
        "x-tenant-id": tenant_id,
        "X-Correlation-Id": correlation_id,
    }
    if include_actor_match:
        headers["If-Actor-Match"] = subject if if_actor_match is None else if_actor_match
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _submit_payload(report_id: str, subject: str, tenant_id: str, **overrides) -> dict[str, object]:
    return {
        "report_id": report_id,
        "created_by": subject,
        "submission_summary": "Recorded saved report submitted for independent review",
        "reviewer_group_id": "site_reviewer",
        "expected_actor_subject_id": subject,
        "expected_tenant_id": tenant_id,
        **overrides,
    }


def _decide_payload(
    subject: str,
    tenant_id: str,
    *,
    action: str = "APPROVE",
    expected_version: int | None = 2,
    reason: str = "Independent review decision recorded",
    **overrides,
) -> dict[str, object]:
    return {
        "action": action,
        "actor": subject,
        "reason": reason,
        "expected_version": expected_version,
        "expected_actor_subject_id": subject,
        "expected_tenant_id": tenant_id,
        **overrides,
    }


def _sitescore_api_harness(tmp_path):
    harness = CanonicalHarness(tmp_path / "sitescore-step8.sqlite")
    reports = {}
    for tenant_id in (PRIMARY_TENANT, FOREIGN_TENANT):
        candidate_id = _seed_candidate(harness, tenant_id)
        reports[tenant_id] = harness.sitescore(tenant_id).save_report(
            replace(_sitescore_report(), candidate_site_id=candidate_id)
        )
    enable_operation_flag(
        harness.bundle.feature_flag_registry,
        key=SITE_GO_FLAG,
        tenant_id=PRIMARY_TENANT,
        queue=harness.bundle.job_queue,
        audit_log=harness.bundle.audit_log,
    )
    app = harness.app()
    app.include_router(
        create_sitescore_router(
            repository=harness.sitescore(PRIMARY_TENANT),
            sitescore_repository_for_tenant=harness.sitescore,
            sitescore_decision_repository_for_tenant=harness.decisions,
            review_service_resolver=harness.bundle.network_review_resolver(),
            audit_log=harness.bundle.audit_log,
        ),
        prefix="/api/v1",
    )
    return harness, app, reports


def test_sitescore_formal_decision_flow_and_two_tenant_terminal_readback(tmp_path) -> None:
    document = _simulated_governance_scope()
    binding = ReleaseBinding(
        release_sha=document["release_sha"],
        manifest_digest=document["manifest_digest"],
        profile="dev-admin",
        caller_profile="dev-admin",
    )
    journeys, _, errors = parse_scope(document, binding=binding, evidence_class="SIMULATED")
    assert errors == []
    scope, blockers = journey_scope(JOURNEYS_BY_ID["governance"], journeys["governance"])
    assert scope is not None and blockers == []

    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        with TestClient(app) as client:
            outcomes = {}
            for tenant_id, action, expected_status in (
                (PRIMARY_TENANT, "APPROVE", "APPROVED"),
                (FOREIGN_TENANT, "REJECT", "REJECTED"),
            ):
                submitter = f"submitter-{tenant_id[:8]}"
                decider = f"reviewer-{tenant_id[:8]}"
                sub_headers = _actor_headers(
                    submitter,
                    "expansion_user",
                    tenant_id,
                    idempotency_key=f"idem-submit-{tenant_id[:8]}",
                )
                sub_body = _submit_payload(reports[tenant_id].report_id, submitter, tenant_id)
                created = client.post(SITESCORE_DECISIONS_API, headers=sub_headers, json=sub_body)
                assert created.status_code == 201, created.text
                payload = created.json()
                assert payload["decision_status"] == "PENDING_REVIEW"
                assert payload["version"] == 2
                decision_id = payload["decision_id"]

                replay = client.post(SITESCORE_DECISIONS_API, headers=sub_headers, json=sub_body)
                assert replay.status_code == 201, replay.text
                assert replay.json()["submission_receipt"]["idempotentReplay"] is True
                assert replay.json()["decision_id"] == decision_id

                dec_headers = _actor_headers(decider, "site_reviewer", tenant_id)
                decided = client.post(
                    f"{SITESCORE_DECISIONS_API}/{decision_id}/decision",
                    headers=dec_headers,
                    json=_decide_payload(decider, tenant_id, action=action, expected_version=2),
                )
                assert decided.status_code == 200, decided.text
                assert decided.json()["decision"]["decision_status"] == expected_status
                assert decided.json()["decision"]["version"] == 3

                readback = client.get(
                    f"{SITESCORE_DECISIONS_API}/{decision_id}",
                    headers=_actor_headers(decider, "site_reviewer", tenant_id),
                )
                assert readback.status_code == 200, readback.text
                assert readback.json()["decision_status"] == expected_status
                assert readback.json()["version"] == 3
                outcomes[tenant_id] = decision_id

            # Cross-tenant decision readback must fail closed with 404.
            cross_primary = client.get(
                f"{SITESCORE_DECISIONS_API}/{outcomes[FOREIGN_TENANT]}",
                headers=_actor_headers("reader-primary", "site_reviewer", PRIMARY_TENANT),
            )
            cross_foreign = client.get(
                f"{SITESCORE_DECISIONS_API}/{outcomes[PRIMARY_TENANT]}",
                headers=_actor_headers("reader-foreign", "site_reviewer", FOREIGN_TENANT),
            )
            assert cross_primary.status_code == 404
            assert cross_foreign.status_code == 404

        assert "sitescore" in production_contracts.governed_disabled_services()
        assert "sitescore" not in production_contracts.production_model_names()
    finally:
        harness.close()


@pytest.mark.parametrize(
    ("case", "expected_status", "expected_detail"),
    [
        pytest.param("missing-if-actor-match", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("mismatched-if-actor-match", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("missing-expected-actor", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("wrong-expected-tenant", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("missing-idempotency-key", 409, "IDEMPOTENCY_KEY_REQUIRED"),
        pytest.param("blank-submission-summary", 409, "SUBMISSION_SUMMARY_REQUIRED"),
        pytest.param("invalid-reviewer-group", 409, "SERVER_REVIEWER_GROUP_REQUIRED"),
        pytest.param("foreign-report-id", 404, "report not found"),
    ],
)
def test_sitescore_formal_submit_rejects_missing_binding_and_invalid_inputs_before_write(
    tmp_path, case, expected_status, expected_detail
) -> None:
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        submitter = "submitter-primary"
        headers = _actor_headers(
            submitter, "expansion_user", PRIMARY_TENANT, idempotency_key="idem-neg-submit"
        )
        body = _submit_payload(reports[PRIMARY_TENANT].report_id, submitter, PRIMARY_TENANT)
        if case == "missing-if-actor-match":
            headers.pop("If-Actor-Match")
        elif case == "mismatched-if-actor-match":
            headers["If-Actor-Match"] = "other-actor"
        elif case == "missing-expected-actor":
            body["expected_actor_subject_id"] = None
        elif case == "wrong-expected-tenant":
            body["expected_tenant_id"] = FOREIGN_TENANT
        elif case == "missing-idempotency-key":
            headers.pop("Idempotency-Key")
        elif case == "blank-submission-summary":
            body["submission_summary"] = "   "
        elif case == "invalid-reviewer-group":
            body["reviewer_group_id"] = "expansion_user"
        elif case == "foreign-report-id":
            body["report_id"] = reports[FOREIGN_TENANT].report_id

        with TestClient(app) as client:
            response = client.post(SITESCORE_DECISIONS_API, headers=headers, json=body)
            assert response.status_code == expected_status, response.text
            assert expected_detail in response.json()["detail"]
        assert harness.decisions(PRIMARY_TENANT).list_decisions() == []
    finally:
        harness.close()


def test_sitescore_formal_submit_rejects_idempotency_payload_conflict(tmp_path) -> None:
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        submitter = "submitter-primary"
        headers = _actor_headers(
            submitter, "expansion_user", PRIMARY_TENANT, idempotency_key="idem-conflict-key"
        )
        body = _submit_payload(reports[PRIMARY_TENANT].report_id, submitter, PRIMARY_TENANT)
        with TestClient(app) as client:
            first = client.post(SITESCORE_DECISIONS_API, headers=headers, json=body)
            assert first.status_code == 201, first.text
            conflict = client.post(
                SITESCORE_DECISIONS_API,
                headers=headers,
                json={**body, "submission_summary": "Conflicting payload summary"},
            )
            assert conflict.status_code == 409, conflict.text
            assert conflict.json()["detail"] == "IDEMPOTENCY_PAYLOAD_CONFLICT"
        decisions = harness.decisions(PRIMARY_TENANT).list_decisions()
        assert len(decisions) == 1
        assert decisions[0].submission_summary == body["submission_summary"]
    finally:
        harness.close()


@pytest.mark.parametrize(
    ("case", "expected_status", "expected_detail"),
    [
        pytest.param("missing-if-actor-match", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("mismatched-if-actor-match", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("mismatched-expected-actor", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("wrong-expected-tenant", 409, "ACTOR_CONTEXT_CONFLICT"),
        pytest.param("missing-expected-version", 409, "DECISION_VERSION_CONFLICT"),
        pytest.param("wrong-expected-version", 409, "DECISION_VERSION_CONFLICT"),
        pytest.param("same-actor-sod", 403, "proposer cannot approve own submission"),
        pytest.param("wrong-tenant-caller", 404, "review not found"),
        pytest.param("missing-retained-report", 409, "IMMUTABLE_RETAINED_REPORT_REQUIRED"),
    ],
)
def test_sitescore_formal_decide_rejects_conflicts_before_write(
    tmp_path, case, expected_status, expected_detail
) -> None:
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        submitter = "submitter-dual-role"
        checker = "independent-checker"
        with TestClient(app) as client:
            created = client.post(
                SITESCORE_DECISIONS_API,
                headers=_actor_headers(
                    submitter,
                    "expansion_user,site_reviewer",
                    PRIMARY_TENANT,
                    idempotency_key="idem-decide-setup",
                ),
                json=_submit_payload(reports[PRIMARY_TENANT].report_id, submitter, PRIMARY_TENANT),
            )
            assert created.status_code == 201, created.text
            decision_id = created.json()["decision_id"]

            if case == "missing-retained-report":
                harness.bundle.engine.execute(
                    "DELETE FROM durable_documents WHERE collection = ? AND doc_id = ?",
                    (
                        harness.scoped(PRIMARY_TENANT)._collection("sitescore.decision_reports"),
                        decision_id,
                    ),
                )

            actor = submitter if case == "same-actor-sod" else checker
            tenant = FOREIGN_TENANT if case == "wrong-tenant-caller" else PRIMARY_TENANT
            headers = _actor_headers(actor, "site_reviewer", tenant)
            body = _decide_payload(actor, tenant, action="APPROVE", expected_version=2)

            if case == "missing-if-actor-match":
                headers.pop("If-Actor-Match")
            elif case == "mismatched-if-actor-match":
                headers["If-Actor-Match"] = "other-actor"
            elif case == "mismatched-expected-actor":
                body["expected_actor_subject_id"] = "other-actor"
            elif case == "wrong-expected-tenant":
                body["expected_tenant_id"] = FOREIGN_TENANT
            elif case == "missing-expected-version":
                body["expected_version"] = None
            elif case == "wrong-expected-version":
                body["expected_version"] = 99

            response = client.post(
                f"{SITESCORE_DECISIONS_API}/{decision_id}/decision", headers=headers, json=body
            )
            assert response.status_code == expected_status, response.text
            assert expected_detail in response.json()["detail"]

        current = harness.decisions(PRIMARY_TENANT).get_decision(decision_id)
        assert current.status.value == "PENDING_REVIEW"
        assert current.version == 2
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# Step 9 offline contract tests: JourneyRunner governance preflight readback
# ---------------------------------------------------------------------------


@dataclass
class _FakeResponse:
    status: int
    payload: dict[str, object] = dc_field(default_factory=dict)
    cookies: dict[str, str] = dc_field(default_factory=dict)
    error: str = ""
    headers: dict[str, str] = dc_field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return bool(self.error)


def _preflight_governance_scope() -> dict:
    """Synthetic scope without surrogate markers in served payload IDs."""
    scope = copy.deepcopy(_simulated_governance_scope())
    gov = scope["journeys"]["governance"]
    gov["records"] = {
        "approval_id": "apr-primary-001",
        "evidence_decision_id": "dec-primary-001",
    }
    gov["foreign_records"] = {
        "approval_id": "apr-foreign-001",
        "evidence_decision_id": "dec-foreign-001",
    }
    gov["writes"]["export_evidence_package"]["body"]["decisionId"] = "dec-primary-001"
    return scope


def _empty_ledger(tenant_id: str) -> dict[str, object]:
    return {
        "tenant_id": tenant_id,
        "correlation_id": None,
        "tenant_retained_count": 0,
        "tenant_retained_digest": hashlib.sha256(b"[]").hexdigest(),
        "correlation_match_count": None,
        "correlation_export_ids": [],
        "observer_coverage": {
            "effective_classification": "HIGHLY_RESTRICTED",
            "required_classification": "HIGHLY_RESTRICTED",
            "covers_all_classifications": True,
            "candidate_scope": "tenant_wide",
            "restricted_candidate_axes": [],
            "covers_all_candidates": True,
            "complete": True,
        },
    }


class _GovernancePreflightHttp:
    def __init__(self, *, period_start: str = "2026-12-05T00:00:00Z", period_end: str = "2026-12-20T00:00:00Z", mutate=None):
        self.mutating_calls: list[tuple[str, str]] = []
        self.state = {
            "snapshot": {
                "tenantId": PRIMARY_TENANT,
                "approvals": [
                    {
                        "id": "apr-primary-001",
                        "status": "pending",
                        "entityRef": "site/cand-primary-001",
                    }
                ],
                "decisions": [
                    {
                        "id": "dec-primary-001",
                        "approvalId": "apr-prior-001",
                        "finalDecision": "Approved",
                        "reason": "Prior completed review",
                        "actor": "reviewer-primary",
                        "decidedAt": "2026-12-10T00:00:00Z",
                    }
                ],
                "auditRows": [
                    {
                        "category": "approval",
                        "actor": "reviewer-primary",
                        "action": "approve",
                        "entityRef": "site/cand-primary-001",
                        "correlationId": "corr-prior-001",
                    }
                ],
            },
            "home_sources": {
                "tenant_id": PRIMARY_TENANT,
                "supported_modules": ["SiteScore"],
                "supported_sections": ["decision_log", "audit"],
                "sources": [
                    {
                        "decision_id": "dec-primary-001",
                        "decision_version": 1,
                        "candidate_id": "cand-primary-001",
                        "source_digest": "a" * 64,
                        "period_start": period_start,
                        "period_end": period_end,
                    }
                ],
            },
            "foreign_sources": {
                "tenant_id": FOREIGN_TENANT,
                "supported_modules": ["SiteScore"],
                "supported_sections": ["decision_log", "audit"],
                "sources": [
                    {
                        "decision_id": "dec-foreign-001",
                        "decision_version": 1,
                        "candidate_id": "cand-foreign-001",
                        "source_digest": "c" * 64,
                        "period_start": "2026-12-05T00:00:00Z",
                        "period_end": "2026-12-20T00:00:00Z",
                    }
                ],
            },
            "home_exports": {"tenant_id": PRIMARY_TENANT, "exports": [], "count": 0},
            "foreign_exports": {"tenant_id": FOREIGN_TENANT, "exports": [], "count": 0},
            "home_ledger": _empty_ledger(PRIMARY_TENANT),
            "foreign_ledger": _empty_ledger(FOREIGN_TENANT),
            "home_packages": {"tenant_id": PRIMARY_TENANT, "items": [], "count": 0},
            "foreign_packages": {"tenant_id": FOREIGN_TENANT, "items": [], "count": 0},
        }
        if mutate is not None:
            mutate(self.state)

    def request(
        self,
        method: str,
        path: str,
        *,
        headers=None,
        body=None,
        authenticated: bool = False,
        follow_redirects: bool = False,
    ) -> _FakeResponse:
        if method != "GET":
            self.mutating_calls.append((method, path))
        req_headers = {k.lower(): v for k, v in (headers or {}).items()}
        cookie = req_headers.get("cookie", "")
        is_foreign = "session=fe" in cookie
        corr = req_headers.get("x-correlation-id", "")

        if path == "/api/v1/operator/governance/snapshot":
            return _FakeResponse(200, copy.deepcopy(self.state["snapshot"]))
        if path == "/api/v1/audit/evidence/sources":
            key = "foreign_sources" if is_foreign else "home_sources"
            return _FakeResponse(200, copy.deepcopy(self.state[key]))
        if path == "/api/v1/audit/evidence/exports":
            key = "foreign_exports" if is_foreign else "home_exports"
            return _FakeResponse(200, copy.deepcopy(self.state[key]))
        if path == "/api/v1/audit/evidence/ledger":
            key = "foreign_ledger" if is_foreign else "home_ledger"
            return _FakeResponse(200, copy.deepcopy(self.state[key]))
        if path == "/api/v1/operator/governance/evidence-packages":
            key = "foreign_packages" if is_foreign else "home_packages"
            payload = copy.deepcopy(self.state[key])
            payload["correlation_id"] = corr
            return _FakeResponse(200, payload)
        return _FakeResponse(404, {"detail": f"unexpected path {path}"})


def _build_governance_runner(http: _GovernancePreflightHttp) -> JourneyRunner:
    document = _preflight_governance_scope()
    binding = ReleaseBinding(
        release_sha=document["release_sha"],
        manifest_digest=document["manifest_digest"],
        profile="dev-admin",
        caller_profile="dev-admin",
    )
    journeys, _, errors = parse_scope(document, binding=binding, evidence_class=EVIDENCE_SIMULATED)
    assert errors == []
    spec = JOURNEYS_BY_ID["governance"]
    scope, blockers = journey_scope(spec, journeys["governance"])
    assert scope is not None and blockers == []
    creds = {slot: Credential(username=f"user-{slot}", password="unused-offline-password") for slot in spec.actors}
    result = JourneyResult(journey_id=spec.journey_id, selector=spec.selector)
    runner = JourneyRunner(
        spec,
        web=http,
        web_origin="https://web.offline.invalid",
        scope=scope,
        binding=binding,
        credentials=creds,
        run_id="run-preflight-test",
        result=result,
        evidence_class=EVIDENCE_SIMULATED,
    )
    runner.cookies = {
        "primary": {"session": "p"},
        "exporter": {"session": "e"},
        "foreign_exporter": {"session": "fe"},
        "denied": {"session": "d"},
    }
    return runner


@pytest.mark.parametrize(
    ("period_start", "period_end"),
    [
        pytest.param("2026-12-05T00:00:00Z", "2026-12-20T00:00:00Z", id="interior-window"),
        pytest.param("2026-12-01T00:00:00Z", "2026-12-26T23:59:59Z", id="exact-window-boundary"),
    ],
)
def test_governance_preflight_source_readback_accepts_valid_and_exact_window_boundary(
    period_start, period_end
) -> None:
    http = _GovernancePreflightHttp(period_start=period_start, period_end=period_end)
    runner = _build_governance_runner(http)
    payload = runner.read_record()
    assert payload is not None
    check = next(c for c in runner.result.checks if c["name"] == "read:governance_history")
    assert check["ok"] is True, check["detail"]
    captured = runner.result.captured["exporter_read"]
    assert captured["decision_id"] == "dec-primary-001"
    assert captured["decision_version"] == 1
    assert captured["candidate_id"] == "cand-primary-001"
    assert captured["source_digest"] == "a" * 64
    assert runner.http.writes_armed is False
    assert http.mutating_calls == []
    assert "sitescore" in production_contracts.governed_disabled_services()
    assert "sitescore" not in production_contracts.production_model_names()


def _duplicate_first_source(state: dict, key: str) -> None:
    state[key]["sources"].append(copy.deepcopy(state[key]["sources"][0]))


def _append_cross_tenant_source(state: dict, dst_key: str, src_key: str) -> None:
    state[dst_key]["sources"].append(copy.deepcopy(state[src_key]["sources"][0]))


def _set_source_field(state: dict, key: str, field_name: str, value: object) -> None:
    state[key]["sources"][0][field_name] = value


@pytest.mark.parametrize(
    ("mutate", "expected_fragment", "expected_dep"),
    [
        pytest.param(
            lambda s: s["home_sources"].__setitem__("sources", []),
            "expected exactly 1 canonical source",
            "business-data",
            id="home-source-missing",
        ),
        pytest.param(
            lambda s: _duplicate_first_source(s, "home_sources"),
            "expected exactly 1 canonical source",
            "business-data",
            id="home-source-duplicate",
        ),
        pytest.param(
            lambda s: s["foreign_sources"].__setitem__("sources", []),
            "expected exactly 1 foreign canonical source",
            "business-data",
            id="foreign-source-missing",
        ),
        pytest.param(
            lambda s: _duplicate_first_source(s, "foreign_sources"),
            "expected exactly 1 foreign canonical source",
            "business-data",
            id="foreign-source-duplicate",
        ),
        pytest.param(
            lambda s: _append_cross_tenant_source(s, "home_sources", "foreign_sources"),
            "foreign decision visible in home evidence sources",
            "tenant-isolation",
            id="cross-tenant-leak-home",
        ),
        pytest.param(
            lambda s: _append_cross_tenant_source(s, "foreign_sources", "home_sources"),
            "home decision visible in foreign evidence sources",
            "tenant-isolation",
            id="cross-tenant-leak-foreign",
        ),
        pytest.param(
            lambda s: s["home_sources"].__setitem__("tenant_id", FOREIGN_TENANT),
            "canonical evidence response carries a foreign tenant",
            "tenant-isolation",
            id="wrong-tenant-payload",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "home_sources", "candidate_id", ""),
            "source candidate_id missing",
            "business-data",
            id="home-missing-candidate",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "foreign_sources", "candidate_id", ""),
            "foreign source candidate_id missing",
            "business-data",
            id="foreign-missing-candidate",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "home_sources", "decision_version", True),
            "source decision_version invalid",
            "business-data",
            id="home-invalid-version-bool",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "home_sources", "decision_version", 2),
            "source decision_version does not match expected_decision_version",
            "business-data",
            id="home-version-mismatch",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "foreign_sources", "decision_version", 0),
            "foreign source decision_version invalid",
            "business-data",
            id="foreign-invalid-version",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "home_sources", "source_digest", "A" * 64),
            "source source_digest must be 64 lowercase hex",
            "business-data",
            id="home-invalid-digest",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "foreign_sources", "source_digest", "abc"),
            "foreign source source_digest must be 64 lowercase hex",
            "business-data",
            id="foreign-invalid-digest",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "home_sources", "period_start", "2026-11-30T23:59:59Z"),
            "source period must lie within requested [from_time, to_time]",
            "business-data",
            id="home-period-before-window",
        ),
        pytest.param(
            lambda s: _set_source_field(s, "home_sources", "period_end", "2026-12-27T00:00:00Z"),
            "source period must lie within requested [from_time, to_time]",
            "business-data",
            id="home-period-after-window",
        ),
        pytest.param(
            lambda s: s["home_sources"]["sources"][0].update(
                period_start="2026-12-21T00:00:00Z", period_end="2026-12-10T00:00:00Z"
            ),
            "source period must lie within requested [from_time, to_time]",
            "business-data",
            id="home-period-reversed",
        ),
        pytest.param(
            lambda s: s["foreign_sources"]["sources"][0].update(
                period_start="2026-12-21T00:00:00Z", period_end="2026-12-10T00:00:00Z"
            ),
            "foreign source period_start/period_end invalid",
            "business-data",
            id="foreign-period-reversed",
        ),
    ],
)
def test_governance_preflight_source_readback_blocks_before_write(
    mutate, expected_fragment, expected_dep
) -> None:
    http = _GovernancePreflightHttp(mutate=mutate)
    runner = _build_governance_runner(http)
    assert runner.read_record() is None
    check = next(c for c in runner.result.checks if c["name"] == "read:governance_history")
    assert check["ok"] is False
    assert expected_fragment in check["detail"], check["detail"]
    assert any(
        b.get("check") == "read:governance_history" and b.get("dependency") == expected_dep
        for b in runner.result.blockers
    ), runner.result.blockers
    assert runner.http.writes_armed is False
    assert http.mutating_calls == []
