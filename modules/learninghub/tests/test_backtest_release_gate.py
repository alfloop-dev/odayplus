from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from threading import Event
from uuid import uuid4

import numpy as np
import pytest

from models.shared_ml import (
    BacktestReceipt,
    MetricThreshold,
    ModelAlias,
    ModelCardApproval,
    ValidationStatus,
    run_rolling_backtest,
)
from modules.learninghub import (
    InMemoryLearningHubRepository,
    LearningHubConflictError,
    LearningHubError,
    LearningHubService,
    MlflowRegistryAdapter,
    ReleaseType,
)
from modules.learninghub.infrastructure import ReleaseSagaState
from shared.audit import InMemoryAuditLog
from shared.audit.worm import LocalAppendOnlyWormSink
from shared.governance import (
    default_model_performance_drift_policy,
)
from shared.infrastructure.persistence import (
    DurableAuditLog,
    DurableLearningHubRepository,
    SqliteDocumentStore,
    SqliteEngine,
)
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.postgresql import PostgresEngine
from tests.integration._learninghub_fixtures import (
    DEFAULT_MODEL_NAME,
    dataset_rows,
    model_performance_policy_for_model,
    prepare_candidate,
)
from tests.integration._model_publish_flag_fixture import enable_model_publish


def _setup_service(repo=None, *, audit_log=None):
    repository = repo or InMemoryLearningHubRepository()
    audit_log = audit_log or InMemoryAuditLog()
    service = LearningHubService(
        repository=repository,
        registry=MlflowRegistryAdapter(repository),
        audit_log=audit_log,
    )
    return service, repository


def _request_release(service: LearningHubService, **kwargs):
    kwargs.setdefault(
        "expected_release_revision",
        service.repository.get_release_revision(str(kwargs["model_name"])),
    )
    kwargs.setdefault("idempotency_key", str(kwargs["approval_id"]))
    kwargs.setdefault("requested_by", "ml-owner")
    kwargs.setdefault("approved_by", "reviewer-a")
    return service.request_release(**kwargs)


def test_backtest_receipt_validation_and_serialization():
    receipt = BacktestReceipt(
        receipt_id="backtest-001",
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.0",
        dataset_snapshot_id="snapshot-001",
        code_version="git-sha-abc",
        decision_policy_version_id="policy-v1:tenant-001",
        status=ValidationStatus.PASSED,
        metrics={"normalized_mae": 0.12, "p80_coverage": 0.85},
        baseline_metrics={"normalized_mae": 0.15, "p80_coverage": 0.80},
    )
    assert receipt.passed
    as_dict = receipt.to_dict()
    assert as_dict["receipt_id"] == "backtest-001"
    assert as_dict["model_name"] == DEFAULT_MODEL_NAME
    assert as_dict["model_version"] == "1.0.0"
    assert as_dict["dataset_snapshot_id"] == "snapshot-001"
    assert as_dict["code_version"] == "git-sha-abc"
    assert as_dict["decision_policy_version_id"] == "policy-v1:tenant-001"
    assert as_dict["status"] == "PASSED"
    assert as_dict["passed"] is True

    # Missing required field raises ValueError
    with pytest.raises(ValueError, match="backtest receipt requires"):
        BacktestReceipt(
            receipt_id="",
            model_name=DEFAULT_MODEL_NAME,
            model_version="1.0.0",
            dataset_snapshot_id="snapshot-001",
            code_version="git-sha-abc",
            decision_policy_version_id="policy-v1:tenant-001",
        )


def test_backtest_receipt_serializes_nested_non_finite_values_without_changing_inputs():
    receipt = BacktestReceipt(
        receipt_id="backtest-non-finite",
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.0",
        dataset_snapshot_id="snapshot-001",
        code_version="git-sha-abc",
        decision_policy_version_id="policy-v1:tenant-001",
        status=ValidationStatus.FAILED,
        metrics={"normalized_mae": float("nan"), "zero": 0.0},
        baseline_metrics={"normalized_mae": float("inf"), "zero": 0.0},
        horizon_metrics={4: {"mae": float("-inf"), "zero": 0.0}},
        calibration_summary={"bins": [{"coverage": float("nan"), "count": 0}]},
    )

    payload = receipt.to_dict()
    assert json.loads(json.dumps(payload, allow_nan=False)) == payload
    assert payload["metrics"] == {"normalized_mae": None, "zero": 0.0}
    assert payload["baseline_metrics"] == {"normalized_mae": None, "zero": 0.0}
    assert payload["horizon_metrics"] == {"4": {"mae": None, "zero": 0.0}}
    assert payload["calibration_summary"] == {"bins": [{"coverage": None, "count": 0}]}
    assert receipt.baseline_metrics["normalized_mae"] == float("inf")
    assert receipt.horizon_metrics[4]["mae"] == float("-inf")


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("source", ["metrics", "baseline_metrics"])
@pytest.mark.parametrize("invalid_value", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "negative-inf"])
def test_non_finite_backtest_replaces_passing_receipt_and_blocks_release(
    tmp_path, monkeypatch, durable, source, invalid_value
):
    engine = SqliteEngine(str(tmp_path / "backtest.db")) if durable else None
    try:
        repository = DurableLearningHubRepository(SqliteDocumentStore(engine)) if durable else None
        audit_log = DurableAuditLog(engine) if durable else InMemoryAuditLog()
        service, repo = _setup_service(repository, audit_log=audit_log)
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        previous = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert previous.passed

        # Reject non-standard JSON before recording, matching PostgreSQL JSONB admission.
        original_record = audit_log.record

        def record_strict_json(event):
            json.dumps(event.metadata, allow_nan=False)
            return original_record(event)

        monkeypatch.setattr(audit_log, "record", record_strict_json)
        inputs = {
            "metrics": {"normalized_mae": 0.0, "p80_coverage": 0.82},
            "baseline_metrics": {"normalized_mae": 0.0, "p80_coverage": 0.78},
        }
        inputs[source]["normalized_mae"] = invalid_value
        failed = service.evaluate_backtest(
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            **inputs,
        )
        assert failed.status is ValidationStatus.FAILED
        assert not failed.passed
        assert failed.receipt_id != previous.receipt_id
        assert failed.failed_rules[0].rule_name == "backtest:normalized_mae"
        assert "finite numeric value" in failed.failed_rules[0].message
        if source == "baseline_metrics":
            assert "baseline" in failed.failed_rules[0].message
        payload = failed.to_dict()
        assert payload[source]["normalized_mae"] is None
        other_source = "baseline_metrics" if source == "metrics" else "metrics"
        assert payload[other_source]["normalized_mae"] == 0.0
        assert json.loads(json.dumps(payload, allow_nan=False)) == payload

        events = audit_log.list_events(correlation_id=failed.receipt_id)
        assert len(events) == 1
        assert events[0].event_id == failed.audit_event_id
        assert events[0].outcome == "failed"
        assert json.loads(json.dumps(events[0].metadata, allow_nan=False))[source]["normalized_mae"] is None
        stored = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert stored.receipt_id == failed.receipt_id
        assert stored.status is ValidationStatus.FAILED
        assert stored.failed_rules == failed.failed_rules
        assert repo.get_backtest_receipt_by_id(previous.receipt_id).passed
        assert repo.get_backtest_receipt_by_id(failed.receipt_id).status is ValidationStatus.FAILED

        for release_type, alias in (
            (ReleaseType.FULL, ModelAlias.PRODUCTION),
            (ReleaseType.CANARY, ModelAlias.CANARY),
        ):
            with pytest.raises(LearningHubError, match="backtest gate failed.*finite numeric value"):
                _request_release(
                    service,
                    model_name=candidate.model_name,
                    version=candidate.version,
                    release_type=release_type,
                    reason="reject non-finite backtest",
                    approval_id=f"approval-non-finite-{release_type.value}",
                    rollback_target=candidate.version,
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
            assert repo.get_alias(candidate.model_name, alias) is None
    finally:
        if engine is not None:
            engine.close()


def test_in_memory_and_durable_repository_backtest_storage():
    receipt = BacktestReceipt(
        receipt_id="backtest-001",
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.0",
        dataset_snapshot_id="snapshot-001",
        code_version="git-sha-abc",
        decision_policy_version_id="policy-v1:tenant-001",
        status=ValidationStatus.PASSED,
        metrics={"normalized_mae": 0.12},
    )

    # InMemory repository
    in_mem_repo = InMemoryLearningHubRepository()
    in_mem_repo.save_backtest_receipt(receipt)
    assert in_mem_repo.get_backtest_receipt(DEFAULT_MODEL_NAME, "1.0.0") == receipt
    assert in_mem_repo.get_backtest_receipt_by_id("backtest-001") == receipt
    assert len(in_mem_repo.list_backtest_receipts(DEFAULT_MODEL_NAME)) == 1

    # Durable SQLite repository
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test.db"
        engine = SqliteEngine(str(db_path))
        store = SqliteDocumentStore(engine)
        durable_repo = DurableLearningHubRepository(store)

        durable_repo.save_backtest_receipt(receipt)
        fetched = durable_repo.get_backtest_receipt(DEFAULT_MODEL_NAME, "1.0.0")
        assert fetched is not None
        assert fetched.receipt_id == "backtest-001"
        assert fetched.code_version == "git-sha-abc"
        assert durable_repo.get_backtest_receipt_by_id("backtest-001").receipt_id == "backtest-001"
        assert len(durable_repo.list_backtest_receipts(DEFAULT_MODEL_NAME)) == 1
        engine.close()


def test_evaluate_backtest_with_decision_policy_thresholds():
    policy = default_model_performance_drift_policy("tenant-test")
    service, _ = _setup_service()

    snapshot = service.register_dataset_snapshot(
        dataset_rows(), dataset_snapshot_id="snapshot-backtest-eval"
    )

    # Positive evaluation
    passed_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.0",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
        baseline_metrics={"normalized_mae": 0.22, "p80_coverage": 0.78},
        decision_policy=policy,
    )
    assert passed_receipt.passed
    assert passed_receipt.status is ValidationStatus.PASSED
    assert len(passed_receipt.failed_rules) == 0

    # Negative evaluation (degradation threshold breach)
    failed_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.1",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.40, "p80_coverage": 0.60},
        baseline_metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
        decision_policy=policy,
    )
    assert not failed_receipt.passed
    assert failed_receipt.status is ValidationStatus.FAILED
    assert len(failed_receipt.failed_rules) > 0


def test_full_and_canary_release_succeed_with_valid_backtest_receipt():
    service, repo = _setup_service()
    enable_model_publish(service, tenant_id='tenant-modeling')
    candidate = prepare_candidate(service, "1.0.0")

    # FULL release succeeds
    full_decision = _request_release(
        service,
        model_name=candidate.model_name,
        version=candidate.version,
        release_type=ReleaseType.FULL,
        reason="promote version with passed backtest",
        approval_id="approval-full-001",
        rollback_target="1.0.0",
        monitoring_window="48h",
        success_criteria=("low error",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        approved_by="reviewer-a",
        correlation_id="corr-full-001",
    )
    assert full_decision.release_type is ReleaseType.FULL
    assert full_decision.backtest_receipt_id is not None
    assert repo.get_alias(candidate.model_name, ModelAlias.PRODUCTION).version == "1.0.0"

    # CANARY release for v2
    v2 = prepare_candidate(service, "1.1.0")
    canary_decision = _request_release(
        service,
        model_name=v2.model_name,
        version=v2.version,
        release_type=ReleaseType.CANARY,
        reason="canary deployment for v1.1.0",
        approval_id="approval-canary-001",
        rollback_target="1.0.0",
        monitoring_window="24h",
        success_criteria=("low error",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        approved_by="reviewer-a",
        correlation_id="corr-canary-001",
    )
    assert canary_decision.release_type is ReleaseType.CANARY
    assert canary_decision.backtest_receipt_id is not None
    assert repo.get_alias(v2.model_name, ModelAlias.CANARY).version == "1.1.0"


def test_full_and_canary_fail_closed_when_backtest_receipt_is_missing():
    service, repo = _setup_service()
    candidate = prepare_candidate(service, "1.0.0")

    # Remove the backtest receipt
    repo._backtest_receipts.clear()
    repo._backtest_receipts_by_id.clear()

    with pytest.raises(LearningHubError, match="requires a recorded backtest receipt"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote without backtest receipt",
            approval_id="approval-full-002",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-002",
        )

    with pytest.raises(LearningHubError, match="requires a recorded backtest receipt"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.CANARY,
            reason="canary without backtest receipt",
            approval_id="approval-canary-002",
            rollback_target="1.0.0",
            monitoring_window="24h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-canary-002",
        )


def test_full_and_canary_fail_closed_when_backtest_receipt_is_failed():
    service, repo = _setup_service()
    candidate = prepare_candidate(service, "1.0.0")

    # Replace with a failed backtest receipt
    current_receipt = repo.get_backtest_receipt(candidate.model_name, candidate.version)
    failed_receipt = replace(
        current_receipt,
        status=ValidationStatus.FAILED,
    )
    repo.save_backtest_receipt(failed_receipt)

    with pytest.raises(LearningHubError, match="backtest gate failed"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote with failed backtest",
            approval_id="approval-full-003",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-003",
        )


def test_full_and_canary_fail_closed_on_stale_dataset_snapshot():
    service, repo = _setup_service()
    candidate = prepare_candidate(service, "1.0.0")

    # Replace receipt with mismatched snapshot
    current_receipt = repo.get_backtest_receipt(candidate.model_name, candidate.version)
    stale_receipt = replace(
        current_receipt,
        dataset_snapshot_id="stale-dataset-snapshot-999",
    )
    repo.save_backtest_receipt(stale_receipt)

    with pytest.raises(LearningHubError, match="stale backtest receipt: dataset snapshot"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote with stale snapshot",
            approval_id="approval-full-004",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-004",
        )


def test_full_and_canary_fail_closed_on_stale_code_version():
    service, repo = _setup_service()
    candidate = prepare_candidate(service, "1.0.0")

    # Replace receipt with mismatched code version (git_sha)
    current_receipt = repo.get_backtest_receipt(candidate.model_name, candidate.version)
    stale_receipt = replace(
        current_receipt,
        code_version="stale-git-sha-999",
    )
    repo.save_backtest_receipt(stale_receipt)

    with pytest.raises(LearningHubError, match="stale backtest receipt: code version"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote with stale code version",
            approval_id="approval-full-005",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-005",
        )


def test_full_and_canary_fail_closed_on_stale_policy_version():
    service, repo = _setup_service()
    candidate = prepare_candidate(service, "1.0.0")

    # Replace receipt with mismatched policy version
    current_receipt = repo.get_backtest_receipt(candidate.model_name, candidate.version)
    stale_receipt = replace(
        current_receipt,
        decision_policy_version_id="stale-policy:tenant-999",
    )
    repo.save_backtest_receipt(stale_receipt)

    with pytest.raises(LearningHubError, match="stale backtest receipt: decision policy"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote with stale policy version",
            approval_id="approval-full-006",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-006",
        )


def test_passing_backtest_cannot_bypass_model_card_and_approval_gates():
    service, repo = _setup_service()
    candidate = prepare_candidate(service, "1.0.0")

    # 1. Unapproved model card
    card = repo.get_model_card(candidate.model_name, candidate.version)
    unapproved_card = replace(
        card,
        approvals=(
            ModelCardApproval(approver="reviewer-a", role="model-review-board", decision="rejected"),
        ),
    )
    repo.save_model_card(unapproved_card)

    with pytest.raises(
        LearningHubError,
        match="(release requires approved model card|does not match a recorded model card approval)",
    ):
        _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote unapproved card",
            approval_id="approval-full-007",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-007",
        )

    # 2. Incomplete model card
    incomplete_card = replace(card, intended_use="")
    repo.save_model_card(incomplete_card)
    with pytest.raises(LearningHubError, match="release requires complete model card"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote incomplete card",
            approval_id="approval-full-008",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-008",
        )

    # 3. Self-review prohibition
    repo.save_model_card(card)
    with pytest.raises(LearningHubError, match="model release self-review is prohibited"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="self review",
            approval_id="approval-full-009",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="reviewer-a",
            approved_by="reviewer-a",
            correlation_id="corr-full-009",
        )

    # 4. Missing rollback target for FULL
    with pytest.raises(LearningHubError, match="release requires rollback target"):
        _request_release(
        service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="missing rollback target",
            approval_id="approval-full-010",
            rollback_target=None,
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            requested_by="ml-owner",
            approved_by="reviewer-a",
            correlation_id="corr-full-010",
        )


def test_shadow_and_rollback_release_behavior():
    service, repo = _setup_service()
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = prepare_candidate(service, "1.0.0")

    # Shadow release
    shadow = _request_release(
        service,
        model_name=v1.model_name,
        version=v1.version,
        release_type=ReleaseType.SHADOW,
        reason="shadow deployment",
        approval_id="approval-shadow-001",
        rollback_target=None,
        monitoring_window="24h",
        success_criteria=("latency",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        approved_by="reviewer-a",
        correlation_id="corr-shadow-001",
    )
    assert shadow.release_type is ReleaseType.SHADOW
    assert repo.get_alias(v1.model_name, ModelAlias.SHADOW).version == "1.0.0"

    # Promote v1 to Production
    _request_release(
        service,
        model_name=v1.model_name,
        version=v1.version,
        release_type=ReleaseType.FULL,
        reason="promote v1",
        approval_id="approval-full-v1",
        rollback_target="1.0.0",
        monitoring_window="48h",
        success_criteria=("low error",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        approved_by="reviewer-a",
        correlation_id="corr-full-v1",
    )

    # Promote v2 to Production
    v2 = prepare_candidate(service, "1.1.0")
    _request_release(
        service,
        model_name=v2.model_name,
        version=v2.version,
        release_type=ReleaseType.FULL,
        reason="promote v2",
        approval_id="approval-full-v2",
        rollback_target="1.0.0",
        monitoring_window="48h",
        success_criteria=("low error",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        approved_by="reviewer-a",
        correlation_id="corr-full-v2",
    )
    assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.1.0"

    # Rollback to v1
    rollback_decision = _request_release(
        service,
        model_name=v2.model_name,
        version=v2.version,
        release_type=ReleaseType.ROLLBACK,
        reason="rollback to v1",
        approval_id="approval-rollback-001",
        rollback_target="1.0.0",
        monitoring_window="48h",
        success_criteria=("restored error",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        approved_by="reviewer-a",
        correlation_id="corr-rollback-001",
    )
    assert rollback_decision.release_type is ReleaseType.ROLLBACK
    assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.0.0"


def test_evaluate_backtest_fails_closed_on_missing_required_baseline_and_preserves_policy_priority():
    policy = default_model_performance_drift_policy("tenant-test")
    service, _ = _setup_service()
    snapshot = service.register_dataset_snapshot(
        dataset_rows(), dataset_snapshot_id="snapshot-missing-baseline"
    )

    # Case A: Missing baseline for normalized_mae even when caller passes a looser threshold
    missing_one_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.0",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
        baseline_metrics={"p80_coverage": 0.78},
        thresholds=(MetricThreshold("normalized_mae", max_value=0.50),),
        decision_policy=policy,
    )
    assert missing_one_receipt.status is ValidationStatus.FAILED
    assert not missing_one_receipt.passed
    mae_failures = [
        rule for rule in missing_one_receipt.failed_rules if rule.rule_name == "backtest:normalized_mae"
    ]
    assert len(mae_failures) == 1
    assert mae_failures[0].severity is ValidationStatus.FAILED
    assert "normalized_mae" in mae_failures[0].message
    assert "baseline" in mae_failures[0].message.lower()

    # Case B: baseline_metrics=None fails both governed metrics that require degradation comparison
    none_baseline_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.1",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
        baseline_metrics=None,
        decision_policy=policy,
    )
    assert none_baseline_receipt.status is ValidationStatus.FAILED
    assert not none_baseline_receipt.passed
    failed_names = {rule.rule_name for rule in none_baseline_receipt.failed_rules}
    assert failed_names == {"backtest:normalized_mae", "backtest:p80_coverage"}

    # Case C: Non-finite baseline fails closed with traceable reason
    nan_baseline_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.2",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
        baseline_metrics={"normalized_mae": float("nan"), "p80_coverage": 0.78},
        decision_policy=policy,
    )
    assert nan_baseline_receipt.status is ValidationStatus.FAILED
    assert not nan_baseline_receipt.passed
    nan_failures = [
        rule for rule in nan_baseline_receipt.failed_rules if rule.rule_name == "backtest:normalized_mae"
    ]
    assert len(nan_failures) == 1
    assert nan_failures[0].severity is ValidationStatus.FAILED
    assert "baseline" in nan_failures[0].message.lower()
    assert "finite" in nan_failures[0].message.lower()

    # Case D: Warning absolute breach must not mask missing hard degradation baseline
    warning_not_downgrade_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.3",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
        baseline_metrics={"p80_coverage": 0.78},
        thresholds=(MetricThreshold("normalized_mae", warning_max_value=0.15),),
        decision_policy=policy,
    )
    assert warning_not_downgrade_receipt.status is ValidationStatus.FAILED
    assert not warning_not_downgrade_receipt.passed
    downgrade_failures = [
        rule
        for rule in warning_not_downgrade_receipt.failed_rules
        if rule.rule_name == "backtest:normalized_mae"
    ]
    assert len(downgrade_failures) == 1
    assert downgrade_failures[0].severity is ValidationStatus.FAILED


def test_evaluate_backtest_fails_closed_on_zero_relative_degradation_baseline():
    policy = default_model_performance_drift_policy("tenant-test")
    service, _ = _setup_service()
    snapshot = service.register_dataset_snapshot(
        dataset_rows(), dataset_snapshot_id="snapshot-zero-rel-baseline"
    )

    # Case A: Candidate passes max_value and max_degradation, but relative denominator is 0.0
    zero_rel_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.0",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.02, "p80_coverage": 0.80},
        baseline_metrics={"normalized_mae": 0.0, "p80_coverage": 0.78},
        thresholds=(
            MetricThreshold("normalized_mae", max_relative_degradation=0.10, higher_is_better=False),
        ),
        decision_policy=policy,
    )
    assert zero_rel_receipt.status is ValidationStatus.FAILED
    assert not zero_rel_receipt.passed
    rel_failures = [
        rule for rule in zero_rel_receipt.failed_rules if rule.rule_name == "backtest:normalized_mae"
    ]
    assert len(rel_failures) == 1
    assert rel_failures[0].severity is ValidationStatus.FAILED
    assert "zero" in rel_failures[0].message.lower()
    assert "relative" in rel_failures[0].message.lower()

    # Case B: Candidate is also 0.0 -> 0/0 denominator is still undefined and must fail closed
    zero_zero_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.1",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.0, "p80_coverage": 0.80},
        baseline_metrics={"normalized_mae": 0.0, "p80_coverage": 0.78},
        thresholds=(
            MetricThreshold("normalized_mae", max_relative_degradation=0.10, higher_is_better=False),
        ),
        decision_policy=policy,
    )
    assert zero_zero_receipt.status is ValidationStatus.FAILED
    assert not zero_zero_receipt.passed
    assert any(
        rule.rule_name == "backtest:normalized_mae" and rule.severity is ValidationStatus.FAILED
        for rule in zero_zero_receipt.failed_rules
    )


def test_evaluate_backtest_distinguishes_warning_degradation_pure_absolute_and_zero_non_relative_baseline():
    policy = default_model_performance_drift_policy("tenant-test")
    service, _ = _setup_service()
    snapshot = service.register_dataset_snapshot(
        dataset_rows(), dataset_snapshot_id="snapshot-distinguish-modes"
    )

    # Case A1: Pure absolute threshold in policy (avm_liquidity.observed_event_rate has min_value only)
    abs_policy_receipt = service.evaluate_backtest(
        model_name="avm_liquidity",
        model_version="1.0.0",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "observed_event_rate": 0.05},
        baseline_metrics={"normalized_mae": 0.22},
        decision_policy=policy,
    )
    assert abs_policy_receipt.status is ValidationStatus.PASSED
    assert abs_policy_receipt.passed
    assert abs_policy_receipt.failed_rules == ()

    # Case A2: Extra caller pure-absolute threshold without baseline passes
    abs_caller_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.1",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80, "w4_smape": 0.12},
        baseline_metrics={"normalized_mae": 0.22, "p80_coverage": 0.78},
        thresholds=(MetricThreshold("w4_smape", max_value=0.20),),
        decision_policy=policy,
    )
    assert abs_caller_receipt.status is ValidationStatus.PASSED
    assert abs_caller_receipt.passed
    assert abs_caller_receipt.failed_rules == ()

    # Case B: Zero baseline is valid for non-relative degradation bounds
    zero_non_rel_pass = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.2",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.03, "p80_coverage": 0.80},
        baseline_metrics={"normalized_mae": 0.0, "p80_coverage": 0.78},
        decision_policy=policy,
    )
    assert zero_non_rel_pass.status is ValidationStatus.PASSED
    assert zero_non_rel_pass.passed
    assert zero_non_rel_pass.failed_rules == ()

    zero_non_rel_fail = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.3",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.08, "p80_coverage": 0.80},
        baseline_metrics={"normalized_mae": 0.0, "p80_coverage": 0.78},
        decision_policy=policy,
    )
    assert zero_non_rel_fail.status is ValidationStatus.FAILED
    assert not zero_non_rel_fail.passed
    assert any(
        rule.rule_name == "backtest:normalized_mae"
        and rule.severity is ValidationStatus.FAILED
        and "exceeds maximum allowed 0.05" in rule.message
        for rule in zero_non_rel_fail.failed_rules
    )

    # Case C1: Warning-only degradation missing baseline produces WARNING with traceable reason
    warn_missing_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.4",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80, "w4_smape": 0.12},
        baseline_metrics={"normalized_mae": 0.22, "p80_coverage": 0.78},
        thresholds=(
            MetricThreshold(
                "w4_smape",
                max_value=0.20,
                warning_max_degradation=0.02,
                higher_is_better=False,
            ),
        ),
        decision_policy=policy,
    )
    assert warn_missing_receipt.status is ValidationStatus.WARNING
    assert not warn_missing_receipt.passed
    warn_missing_rules = [
        rule for rule in warn_missing_receipt.failed_rules if rule.rule_name == "backtest:w4_smape"
    ]
    assert len(warn_missing_rules) == 1
    assert warn_missing_rules[0].severity is ValidationStatus.WARNING
    assert "baseline" in warn_missing_rules[0].message.lower()

    # Case C2: Warning-only relative degradation with zero baseline produces WARNING with traceable reason
    warn_zero_rel_receipt = service.evaluate_backtest(
        model_name=DEFAULT_MODEL_NAME,
        model_version="1.0.5",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        code_version="git-sha-abc",
        metrics={"normalized_mae": 0.20, "p80_coverage": 0.80, "w4_smape": 0.12},
        baseline_metrics={"normalized_mae": 0.22, "p80_coverage": 0.78, "w4_smape": 0.0},
        thresholds=(
            MetricThreshold(
                "w4_smape",
                max_value=0.20,
                warning_max_relative_degradation=0.10,
                higher_is_better=False,
            ),
        ),
        decision_policy=policy,
    )
    assert warn_zero_rel_receipt.status is ValidationStatus.WARNING
    assert not warn_zero_rel_receipt.passed
    warn_zero_rules = [
        rule for rule in warn_zero_rel_receipt.failed_rules if rule.rule_name == "backtest:w4_smape"
    ]
    assert len(warn_zero_rules) == 1
    assert warn_zero_rules[0].severity is ValidationStatus.WARNING
    assert "zero" in warn_zero_rules[0].message.lower()
    assert "relative" in warn_zero_rules[0].message.lower()


def test_release_gate_rejects_backtest_receipt_from_missing_baseline_or_zero_relative_denominator():
    policy = default_model_performance_drift_policy()
    service, repo = _setup_service()
    enable_model_publish(service, tenant_id="tenant-modeling")
    candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)

    # Missing normalized_mae baseline produces FAILED receipt and blocks FULL and CANARY
    missing_receipt = service.evaluate_backtest(
        model_name=candidate.model_name,
        model_version=candidate.version,
        dataset_snapshot_id=candidate.dataset_snapshot_id,
        code_version=candidate.git_sha,
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
        decision_policy=policy,
        calibration_summary={"p80_coverage": 0.82},
    )
    assert missing_receipt.status is ValidationStatus.FAILED

    with pytest.raises(LearningHubError, match="backtest gate failed.*normalized_mae.*baseline"):
        _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="reject missing baseline backtest receipt",
            approval_id="approval-missing-baseline-full",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            correlation_id="corr-missing-baseline-full",
        )
    assert repo.get_alias(candidate.model_name, ModelAlias.PRODUCTION) is None

    with pytest.raises(LearningHubError, match="backtest gate failed.*normalized_mae.*baseline"):
        _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.CANARY,
            reason="reject missing baseline backtest receipt canary",
            approval_id="approval-missing-baseline-canary",
            rollback_target="1.0.0",
            monitoring_window="24h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            correlation_id="corr-missing-baseline-canary",
        )
    assert repo.get_alias(candidate.model_name, ModelAlias.CANARY) is None

    # Zero relative denominator produces FAILED receipt and blocks FULL
    zero_rel_receipt = service.evaluate_backtest(
        model_name=candidate.model_name,
        model_version=candidate.version,
        dataset_snapshot_id=candidate.dataset_snapshot_id,
        code_version=candidate.git_sha,
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.02},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.0},
        thresholds=(
            MetricThreshold("normalized_mae", max_relative_degradation=0.10, higher_is_better=False),
        ),
        decision_policy=policy,
        calibration_summary={"p80_coverage": 0.82},
    )
    assert zero_rel_receipt.status is ValidationStatus.FAILED

    with pytest.raises(LearningHubError, match="backtest gate failed.*zero.*relative"):
        _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="reject zero relative denominator backtest receipt",
            approval_id="approval-zero-rel-full",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            correlation_id="corr-zero-rel-full",
        )
    assert repo.get_alias(candidate.model_name, ModelAlias.PRODUCTION) is None

    # Valid non-zero baseline produces PASSED receipt and allows FULL promotion
    valid_receipt = service.evaluate_backtest(
        model_name=candidate.model_name,
        model_version=candidate.version,
        dataset_snapshot_id=candidate.dataset_snapshot_id,
        code_version=candidate.git_sha,
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
        thresholds=(
            MetricThreshold("normalized_mae", max_relative_degradation=0.10, higher_is_better=False),
        ),
        decision_policy=policy,
        calibration_summary={"p80_coverage": 0.82},
    )
    assert valid_receipt.passed

    decision = _request_release(
        service,
        model_name=candidate.model_name,
        version=candidate.version,
        release_type=ReleaseType.FULL,
        reason="promote after valid backtest receipt",
        approval_id="approval-valid-after-failure",
        rollback_target="1.0.0",
        monitoring_window="48h",
        success_criteria=("low error",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
        correlation_id="corr-valid-after-failure",
    )
    assert decision.backtest_receipt_id == valid_receipt.receipt_id
    assert repo.get_alias(candidate.model_name, ModelAlias.PRODUCTION).version == "1.0.0"


def _setup_backend_service(tmp_path, durable: bool):
    engine = SqliteEngine(str(tmp_path / "backtest-horizon.db")) if durable else None
    repository = DurableLearningHubRepository(SqliteDocumentStore(engine)) if durable else None
    audit_log = DurableAuditLog(engine) if durable else InMemoryAuditLog()
    service, repo = _setup_service(repository, audit_log=audit_log)
    return engine, audit_log, service, repo


def _wrap_strict_json_audit(monkeypatch, audit_log) -> None:
    original_record = audit_log.record

    def record_strict_json(event):
        json.dumps(event.metadata, allow_nan=False)
        return original_record(event)

    monkeypatch.setattr(audit_log, "record", record_strict_json)


def _submit_backtest_via_entry(
    service: LearningHubService,
    *,
    entry: str,
    model_name: str,
    model_version: str,
    dataset_snapshot_id: str,
    code_version: str,
    decision_policy,
    horizon_metrics,
    metrics=None,
    baseline_metrics=None,
    receipt_id: str | None = None,
):
    overall_metrics = metrics or {"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11}
    overall_baseline = baseline_metrics or {
        "w4_smape": 0.15,
        "p80_coverage": 0.78,
        "normalized_mae": 0.15,
    }
    if entry == "evaluate_backtest":
        return service.evaluate_backtest(
            model_name=model_name,
            model_version=model_version,
            dataset_snapshot_id=dataset_snapshot_id,
            code_version=code_version,
            metrics=overall_metrics,
            baseline_metrics=overall_baseline,
            decision_policy=decision_policy,
            horizon_metrics=horizon_metrics,
            calibration_summary={"p80_coverage": 0.82},
            receipt_id=receipt_id,
        )
    receipt = BacktestReceipt(
        receipt_id=receipt_id or f"backtest-direct-{model_version}",
        model_name=model_name,
        model_version=model_version,
        dataset_snapshot_id=dataset_snapshot_id,
        code_version=code_version,
        decision_policy_version_id=decision_policy.policy_version_id,
        status=ValidationStatus.PASSED,
        metrics=overall_metrics,
        baseline_metrics=overall_baseline,
        horizon_metrics=horizon_metrics,
        calibration_summary={"p80_coverage": 0.82},
    )
    return service.register_backtest_receipt(receipt)


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize(
    "invalid_value",
    [float("nan"), float("inf"), float("-inf")],
    ids=["nan", "inf", "negative-inf"],
)
def test_non_finite_horizon_metrics_replace_passing_receipt_and_block_release(
    tmp_path, monkeypatch, durable, entry, invalid_value
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        previous = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert previous is not None and previous.passed

        _wrap_strict_json_audit(monkeypatch, audit_log)
        failed = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            horizon_metrics={4: {"mae": invalid_value, "zero": 0.0}},
            receipt_id="backtest-non-finite-horizon",
        )
        assert failed.status is ValidationStatus.FAILED
        assert not failed.passed
        assert failed.receipt_id != previous.receipt_id
        horizon_rules = [
            rule for rule in failed.failed_rules if rule.rule_name == "backtest:horizon:4:mae"
        ]
        assert len(horizon_rules) == 1
        assert horizon_rules[0].severity is ValidationStatus.FAILED
        assert "finite numeric value" in horizon_rules[0].message

        payload = failed.to_dict()
        assert json.loads(json.dumps(payload, allow_nan=False)) == payload
        assert payload["horizon_metrics"] == {"4": {"mae": None, "zero": 0.0}}

        events = audit_log.list_events(correlation_id=failed.receipt_id)
        assert len(events) == 1
        assert events[0].event_id == failed.audit_event_id
        assert events[0].outcome == "failed"
        assert (
            json.loads(json.dumps(events[0].metadata, allow_nan=False))["horizon_metrics"]
            == {"4": {"mae": None, "zero": 0.0}}
        )

        stored = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert stored is not None
        assert stored.receipt_id == failed.receipt_id
        assert stored.status is ValidationStatus.FAILED
        assert stored.failed_rules == failed.failed_rules
        assert stored.audit_event_id == failed.audit_event_id
        assert repo.get_backtest_receipt_by_id(previous.receipt_id).passed
        assert repo.get_backtest_receipt_by_id(failed.receipt_id).status is ValidationStatus.FAILED

        for release_type, alias in (
            (ReleaseType.FULL, ModelAlias.PRODUCTION),
            (ReleaseType.CANARY, ModelAlias.CANARY),
        ):
            with pytest.raises(LearningHubError, match="backtest gate failed.*finite numeric value"):
                _request_release(
                    service,
                    model_name=candidate.model_name,
                    version=candidate.version,
                    release_type=release_type,
                    reason="reject non-finite horizon backtest",
                    approval_id=f"approval-non-finite-horizon-{release_type.value}",
                    rollback_target=candidate.version,
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
            assert repo.get_alias(candidate.model_name, alias) is None
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize(
    ("horizon_metrics", "expected_str_mae", "expect_non_finite"),
    [
        ({4: {"mae": 0.10}, "4": {"mae": 0.12}}, 0.12, False),
        ({"4": {"mae": 0.12}, 4: {"mae": 0.10}}, 0.12, False),
        ({4: {"mae": 0.10}, "4": {"mae": 0.10}}, 0.10, False),
        ({4: {"mae": float("nan")}, "4": {"mae": 0.12}}, 0.12, True),
    ],
    ids=["int-then-str", "str-then-int", "identical-values", "collision-plus-nan"],
)
def test_colliding_horizon_keys_fail_without_silent_overwrite_and_block_release(
    tmp_path, monkeypatch, durable, entry, horizon_metrics, expected_str_mae, expect_non_finite
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        previous = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert previous is not None and previous.passed

        _wrap_strict_json_audit(monkeypatch, audit_log)
        failed = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            horizon_metrics=horizon_metrics,
            receipt_id="backtest-colliding-horizon",
        )
        assert failed.status is ValidationStatus.FAILED
        assert not failed.passed
        assert failed.receipt_id != previous.receipt_id

        collision_rules = [
            rule for rule in failed.failed_rules if rule.rule_name == "backtest:horizon:4"
        ]
        assert len(collision_rules) == 1
        assert "colliding keys" in collision_rules[0].message
        assert "'4'" in collision_rules[0].message

        if expect_non_finite:
            non_finite_rules = [
                rule for rule in failed.failed_rules if rule.rule_name == "backtest:horizon:4:mae"
            ]
            assert len(non_finite_rules) == 1
            assert "finite numeric value" in non_finite_rules[0].message

        payload = failed.to_dict()
        assert json.loads(json.dumps(payload, allow_nan=False)) == payload
        assert len(payload["horizon_metrics"]) == 2
        assert payload["horizon_metrics"]["4 (str:'4')"] == {"mae": expected_str_mae}
        if expect_non_finite:
            assert payload["horizon_metrics"]["4 (int:4)"] == {"mae": None}
        else:
            assert payload["horizon_metrics"]["4 (int:4)"] == {"mae": 0.10}
        assert failed.horizon_metrics["4"] == {"mae": expected_str_mae}
        assert 4 in failed.horizon_metrics

        events = audit_log.list_events(correlation_id=failed.receipt_id)
        assert len(events) == 1
        assert events[0].outcome == "failed"
        assert len(events[0].metadata["horizon_metrics"]) == 2

        stored = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert stored is not None
        assert stored.receipt_id == failed.receipt_id
        assert stored.status is ValidationStatus.FAILED
        assert stored.failed_rules == failed.failed_rules

        for release_type, alias in (
            (ReleaseType.FULL, ModelAlias.PRODUCTION),
            (ReleaseType.CANARY, ModelAlias.CANARY),
        ):
            with pytest.raises(LearningHubError, match="backtest gate failed.*colliding keys"):
                _request_release(
                    service,
                    model_name=candidate.model_name,
                    version=candidate.version,
                    release_type=release_type,
                    reason="reject colliding horizon keys",
                    approval_id=f"approval-colliding-horizon-{release_type.value}",
                    rollback_target=candidate.version,
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
            assert repo.get_alias(candidate.model_name, alias) is None
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize(
    ("bad_horizons", "expected_pattern"),
    [
        ({4: {"mae": float("nan")}}, "backtest gate failed.*finite numeric value"),
        ({4: {"mae": 0.10}, "4": {"mae": 0.12}}, "backtest gate failed.*colliding keys"),
    ],
    ids=["bypassed-nan", "bypassed-collision"],
)
def test_release_gate_rejects_bypassed_invalid_horizon_receipt_in_storage(
    tmp_path, durable, bad_horizons, expected_pattern
):
    engine, _, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        candidate = prepare_candidate(service, "1.0.0")
        current = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert current is not None

        tampered = replace(current)
        object.__setattr__(tampered, "horizon_metrics", bad_horizons)
        assert tampered.status is ValidationStatus.PASSED
        repo.save_backtest_receipt(tampered)

        for release_type, alias in (
            (ReleaseType.FULL, ModelAlias.PRODUCTION),
            (ReleaseType.CANARY, ModelAlias.CANARY),
        ):
            with pytest.raises(LearningHubError, match=expected_pattern):
                _request_release(
                    service,
                    model_name=candidate.model_name,
                    version=candidate.version,
                    release_type=release_type,
                    reason="reject bypassed invalid horizon receipt",
                    approval_id=f"approval-bypassed-{release_type.value}",
                    rollback_target=candidate.version,
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
            assert repo.get_alias(candidate.model_name, alias) is None
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_valid_horizon_metrics_zero_values_optionality_policy_priority_and_version_boundaries(
    tmp_path, durable
):
    engine, _, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        v1 = prepare_candidate(service, "1.0.0", decision_policy=policy)

        # 1. Valid zero-value and multi-horizon metrics via both entry points pass & read back identically
        for entry, receipt_id in (
            ("evaluate_backtest", "backtest-valid-eval"),
            ("register_backtest_receipt", "backtest-valid-direct"),
        ):
            passed = _submit_backtest_via_entry(
                service,
                entry=entry,
                model_name=v1.model_name,
                model_version=v1.version,
                dataset_snapshot_id=v1.dataset_snapshot_id,
                code_version=v1.git_sha,
                decision_policy=policy,
                horizon_metrics={4: {"mae": 0.0, "rmse": 0.0}, "8": {"mae": 0.12}},
                receipt_id=receipt_id,
            )
            assert passed.status is ValidationStatus.PASSED
            assert passed.passed
            assert passed.failed_rules == ()
            assert passed.to_dict()["horizon_metrics"] == {
                "4": {"mae": 0.0, "rmse": 0.0},
                "8": {"mae": 0.12},
            }
            stored = repo.get_backtest_receipt(v1.model_name, v1.version)
            assert stored is not None
            assert stored.receipt_id == receipt_id
            assert stored.passed
            assert stored.to_dict()["horizon_metrics"] == {
                "4": {"mae": 0.0, "rmse": 0.0},
                "8": {"mae": 0.12},
            }

        # 2. Optional horizon_metrics (None or {}) remains valid
        for opt_idx, opt_horizons in enumerate((None, {})):
            opt_receipt = service.evaluate_backtest(
                model_name=v1.model_name,
                model_version=f"1.0.0-opt-{opt_idx}",
                dataset_snapshot_id=v1.dataset_snapshot_id,
                code_version=v1.git_sha,
                metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
                baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
                decision_policy=policy,
                horizon_metrics=opt_horizons,
            )
            assert opt_receipt.passed
            assert opt_receipt.failed_rules == ()

        # 3. Policy priority preserved with valid or invalid horizon_metrics
        policy_fail_receipt = service.evaluate_backtest(
            model_name=v1.model_name,
            model_version="1.0.0-policy-fail",
            dataset_snapshot_id=v1.dataset_snapshot_id,
            code_version=v1.git_sha,
            metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
            baseline_metrics={"p80_coverage": 0.78},
            thresholds=(MetricThreshold("normalized_mae", max_value=0.50),),
            decision_policy=policy,
            horizon_metrics={4: {"mae": 0.0}},
        )
        assert policy_fail_receipt.status is ValidationStatus.FAILED
        assert policy_fail_receipt.failed_rules[0].rule_name == "backtest:normalized_mae"

        warn_only_receipt = service.evaluate_backtest(
            model_name=v1.model_name,
            model_version="1.0.0-warn",
            dataset_snapshot_id=v1.dataset_snapshot_id,
            code_version=v1.git_sha,
            metrics={"normalized_mae": 0.20, "p80_coverage": 0.80, "w4_smape": 0.12},
            baseline_metrics={"normalized_mae": 0.22, "p80_coverage": 0.78},
            thresholds=(
                MetricThreshold(
                    "w4_smape",
                    max_value=0.20,
                    warning_max_degradation=0.02,
                    higher_is_better=False,
                ),
            ),
            decision_policy=policy,
            horizon_metrics={4: {"mae": 0.10}},
        )
        assert warn_only_receipt.status is ValidationStatus.WARNING

        escalated_receipt = service.evaluate_backtest(
            model_name=v1.model_name,
            model_version="1.0.0-escalated",
            dataset_snapshot_id=v1.dataset_snapshot_id,
            code_version=v1.git_sha,
            metrics={"normalized_mae": 0.20, "p80_coverage": 0.80, "w4_smape": 0.12},
            baseline_metrics={"normalized_mae": 0.22, "p80_coverage": 0.78},
            thresholds=(
                MetricThreshold(
                    "w4_smape",
                    max_value=0.20,
                    warning_max_degradation=0.02,
                    higher_is_better=False,
                ),
            ),
            decision_policy=policy,
            horizon_metrics={4: {"mae": float("nan")}},
        )
        assert escalated_receipt.status is ValidationStatus.FAILED
        assert [r.rule_name for r in escalated_receipt.failed_rules] == [
            "backtest:w4_smape",
            "backtest:horizon:4:mae",
        ]

        # 4. Version boundary: invalid receipt on 2.0.0 must not affect 1.0.0 promotion
        other_invalid = _submit_backtest_via_entry(
            service,
            entry="register_backtest_receipt",
            model_name=v1.model_name,
            model_version="2.0.0",
            dataset_snapshot_id=v1.dataset_snapshot_id,
            code_version=v1.git_sha,
            decision_policy=policy,
            horizon_metrics={4: {"mae": float("inf")}},
            receipt_id="backtest-other-version-invalid",
        )
        assert other_invalid.status is ValidationStatus.FAILED
        assert repo.get_backtest_receipt(v1.model_name, "1.0.0").passed

        decision = _request_release(
            service,
            model_name=v1.model_name,
            version=v1.version,
            release_type=ReleaseType.FULL,
            reason="promote 1.0.0 with valid horizon metrics",
            approval_id="approval-valid-horizon-v1",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
        )
        assert decision.backtest_receipt_id == "backtest-valid-direct"
        assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.0.0"

        # 5. Stale source/version boundary still enforced even when horizon_metrics is valid
        v2 = prepare_candidate(service, "1.1.0", decision_policy=policy)
        stale_v2 = service.evaluate_backtest(
            model_name=v2.model_name,
            model_version=v2.version,
            dataset_snapshot_id=v1.dataset_snapshot_id,
            code_version=v2.git_sha,
            metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
            decision_policy=policy,
            horizon_metrics={4: {"mae": 0.11}},
        )
        assert stale_v2.passed
        with pytest.raises(LearningHubError, match="stale backtest receipt: dataset snapshot"):
            _request_release(
                service,
                model_name=v2.model_name,
                version=v2.version,
                release_type=ReleaseType.FULL,
                reason="reject stale snapshot with valid horizon metrics",
                approval_id="approval-stale-snapshot-v2",
                rollback_target="1.0.0",
                monitoring_window="48h",
                success_criteria=("low error",),
                fail_criteria=("drift",),
                affected_modules=("ForecastOps",),
            )
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_isolated_rollback_with_invalid_and_valid_horizon_receipts(tmp_path, durable):
    engine, _, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        v1 = prepare_candidate(service, "1.0.0", decision_policy=policy)
        service.evaluate_backtest(
            model_name=v1.model_name,
            model_version=v1.version,
            dataset_snapshot_id=v1.dataset_snapshot_id,
            code_version=v1.git_sha,
            metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
            decision_policy=policy,
            horizon_metrics={4: {"mae": 0.09}, 8: {"mae": 0.12}},
        )
        _request_release(
            service,
            model_name=v1.model_name,
            version=v1.version,
            release_type=ReleaseType.FULL,
            reason="promote v1 to production",
            approval_id="approval-rollback-suite-v1",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
        )
        assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.0.0"

        v2 = prepare_candidate(service, "1.1.0", decision_policy=policy)
        bad_v2 = service.evaluate_backtest(
            model_name=v2.model_name,
            model_version=v2.version,
            dataset_snapshot_id=v2.dataset_snapshot_id,
            code_version=v2.git_sha,
            metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
            decision_policy=policy,
            horizon_metrics={4: {"mae": float("nan")}, "4": {"mae": 0.11}},
        )
        assert bad_v2.status is ValidationStatus.FAILED

        for release_type in (ReleaseType.FULL, ReleaseType.CANARY):
            with pytest.raises(LearningHubError, match="backtest gate failed"):
                _request_release(
                    service,
                    model_name=v2.model_name,
                    version=v2.version,
                    release_type=release_type,
                    reason="block invalid horizon v2",
                    approval_id=f"approval-rollback-block-v2-{release_type.value}",
                    rollback_target="1.0.0",
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
        assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.0.0"
        assert repo.get_alias(v1.model_name, ModelAlias.CANARY) is None

        good_v2 = service.evaluate_backtest(
            model_name=v2.model_name,
            model_version=v2.version,
            dataset_snapshot_id=v2.dataset_snapshot_id,
            code_version=v2.git_sha,
            metrics={"w4_smape": 0.10, "p80_coverage": 0.83, "normalized_mae": 0.10},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
            decision_policy=policy,
            horizon_metrics={4: {"mae": 0.08}, 8: {"mae": 0.10}},
        )
        assert good_v2.passed

        _request_release(
            service,
            model_name=v2.model_name,
            version=v2.version,
            release_type=ReleaseType.FULL,
            reason="promote valid v2",
            approval_id="approval-rollback-suite-v2",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
        )
        assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.1.0"

        rollback_decision = _request_release(
            service,
            model_name=v2.model_name,
            version=v2.version,
            release_type=ReleaseType.ROLLBACK,
            reason="isolated rollback verification to v1",
            approval_id="approval-rollback-suite-undo",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("restored error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
        )
        assert rollback_decision.release_type is ReleaseType.ROLLBACK
        assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.0.0"
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize(
    ("horizon_metrics", "expected_serialized"),
    [
        (
            {4: {"mae": float("nan")}, "4": {"mae": 0.12}, "4 (int:4)": {"mae": 0.09}},
            {
                "4 (int:4)#1": {"mae": None},
                "4 (str:'4')": {"mae": 0.12},
                "4 (int:4)": {"mae": 0.09},
            },
        ),
        (
            {"4 (int:4)": {"mae": 0.09}, "4": {"mae": 0.12}, 4: {"mae": float("nan")}},
            {
                "4 (int:4)": {"mae": 0.09},
                "4 (str:'4')": {"mae": 0.12},
                "4 (int:4)#1": {"mae": None},
            },
        ),
        (
            {
                4: {"mae": float("nan")},
                "4": {"mae": 0.12},
                "4 (int:4)": {"mae": 0.09},
                "4 (int:4)#1": {"mae": 0.07},
            },
            {
                "4 (int:4)#2": {"mae": None},
                "4 (str:'4')": {"mae": 0.12},
                "4 (int:4)": {"mae": 0.09},
                "4 (int:4)#1": {"mae": 0.07},
            },
        ),
        (
            {
                "4 (int:4)#1": {"mae": 0.07},
                "4 (int:4)": {"mae": 0.09},
                "4": {"mae": 0.12},
                4: {"mae": float("nan")},
            },
            {
                "4 (int:4)#1": {"mae": 0.07},
                "4 (int:4)": {"mae": 0.09},
                "4 (str:'4')": {"mae": 0.12},
                "4 (int:4)#2": {"mae": None},
            },
        ),
    ],
    ids=[
        "3-key-forward",
        "3-key-reverse",
        "4-key-suffixed-forward",
        "4-key-suffixed-reverse",
    ],
)
def test_colliding_horizon_keys_preserve_disambiguated_and_suffixed_keys_in_forward_and_reverse_order(
    tmp_path, monkeypatch, durable, entry, horizon_metrics, expected_serialized
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        previous = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert previous is not None and previous.passed

        _wrap_strict_json_audit(monkeypatch, audit_log)
        failed = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            horizon_metrics=horizon_metrics,
            receipt_id="backtest-colliding-reserved-keys",
        )
        assert failed.status is ValidationStatus.FAILED
        assert not failed.passed

        collision_rules = [
            rule for rule in failed.failed_rules if rule.rule_name == "backtest:horizon:4"
        ]
        non_finite_rules = [
            rule for rule in failed.failed_rules if rule.rule_name == "backtest:horizon:4:mae"
        ]
        assert len(collision_rules) == 1
        assert "colliding keys" in collision_rules[0].message
        assert len(non_finite_rules) == 1
        assert "finite numeric value" in non_finite_rules[0].message

        assert len(failed.horizon_metrics) == len(expected_serialized)
        payload = failed.to_dict()
        assert json.loads(json.dumps(payload, allow_nan=False)) == payload
        assert payload["horizon_metrics"] == expected_serialized

        events = audit_log.list_events(correlation_id=failed.receipt_id)
        assert len(events) == 1
        assert events[0].outcome == "failed"
        assert events[0].metadata["horizon_metrics"] == expected_serialized

        stored = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert stored is not None
        assert len(stored.horizon_metrics) == len(expected_serialized)
        assert stored.to_dict()["horizon_metrics"] == expected_serialized
        assert stored.failed_rules == failed.failed_rules

        for release_type, alias in (
            (ReleaseType.FULL, ModelAlias.PRODUCTION),
            (ReleaseType.CANARY, ModelAlias.CANARY),
        ):
            with pytest.raises(LearningHubError, match="backtest gate failed.*colliding keys"):
                _request_release(
                    service,
                    model_name=candidate.model_name,
                    version=candidate.version,
                    release_type=release_type,
                    reason="reject colliding reserved horizon keys",
                    approval_id=f"approval-colliding-reserved-{release_type.value}",
                    rollback_target=candidate.version,
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
            assert repo.get_alias(candidate.model_name, alias) is None
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
def test_post_registration_horizon_mutation_is_isolated_consistently_across_backends(
    tmp_path, monkeypatch, durable, entry
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)

        _wrap_strict_json_audit(monkeypatch, audit_log)
        caller_horizons: dict[str | int, dict[str, float]] = {4: {"mae": 0.1}}
        registered = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            horizon_metrics=caller_horizons,
            receipt_id="backtest-isolated-mutation",
        )
        assert registered.passed
        assert registered.status is ValidationStatus.PASSED

        # Mutate both caller input and returned receipt nested containers after registration.
        caller_horizons[4]["mae"] = float("nan")
        caller_horizons[8] = {"mae": float("inf")}
        registered.horizon_metrics[4]["mae"] = float("nan")
        registered.horizon_metrics[12] = {"mae": float("-inf")}

        events = audit_log.list_events(correlation_id=registered.receipt_id)
        assert len(events) == 1
        assert events[0].outcome == "passed"
        assert events[0].metadata["horizon_metrics"] == {"4": {"mae": 0.1}}

        stored = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert stored is not None
        assert stored.passed is True
        assert stored.status is ValidationStatus.PASSED
        assert stored.failed_rules == ()
        assert stored.horizon_metrics == {4: {"mae": 0.1}}
        assert stored.to_dict()["horizon_metrics"] == {"4": {"mae": 0.1}}

        canary_decision = _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.CANARY,
            reason="promote canary despite caller mutation",
            approval_id="approval-isolated-mutation-canary",
            rollback_target=candidate.version,
            monitoring_window="24h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            correlation_id="corr-isolated-mutation-canary",
        )
        assert canary_decision.backtest_receipt_id == registered.receipt_id
        assert repo.get_alias(candidate.model_name, ModelAlias.CANARY).version == candidate.version

        full_decision = _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="promote full despite caller mutation",
            approval_id="approval-isolated-mutation-full",
            rollback_target=candidate.version,
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
            correlation_id="corr-isolated-mutation-full",
        )
        assert full_decision.backtest_receipt_id == registered.receipt_id
        assert repo.get_alias(candidate.model_name, ModelAlias.PRODUCTION).version == candidate.version
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize(
    "raw_pred",
    [np.float32("nan"), np.float32("inf"), np.float32("-inf")],
    ids=["float32-nan", "float32-inf", "float32-neg-inf"],
)
def test_rolling_backtest_non_finite_float32_horizon_metrics_record_failed_audit_and_block_release(
    tmp_path, monkeypatch, durable, entry, raw_pred
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        previous = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert previous is not None and previous.passed

        horizon_metrics = run_rolling_backtest(
            lambda history, n: [raw_pred] * n,
            [1.0] * 9,
            [4],
            5,
        )
        assert isinstance(horizon_metrics[4]["mape"], np.float32)
        assert isinstance(horizon_metrics[4]["mae"], np.float32)

        _wrap_strict_json_audit(monkeypatch, audit_log)
        failed = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=candidate.model_name,
            model_version=candidate.version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            horizon_metrics=horizon_metrics,
            receipt_id="backtest-rolling-float32-non-finite",
        )
        assert failed.status is ValidationStatus.FAILED
        assert not failed.passed
        assert failed.receipt_id != previous.receipt_id

        failed_rule_names = {rule.rule_name for rule in failed.failed_rules}
        assert {
            "backtest:horizon:4:mape",
            "backtest:horizon:4:rmse",
            "backtest:horizon:4:mae",
        } <= failed_rule_names
        for rule in failed.failed_rules:
            if rule.rule_name.startswith("backtest:horizon:4:"):
                assert "finite numeric value" in rule.message

        # Preserve original evidence on the receipt object.
        assert isinstance(failed.horizon_metrics[4]["mape"], np.float32)
        assert isinstance(failed.horizon_metrics[4]["mae"], np.float32)
        assert not math.isfinite(float(failed.horizon_metrics[4]["mape"]))

        payload = failed.to_dict()
        assert json.loads(json.dumps(payload, allow_nan=False)) == payload
        assert payload["horizon_metrics"] == {"4": {"mape": None, "rmse": None, "mae": None}}

        events = audit_log.list_events(correlation_id=failed.receipt_id)
        assert len(events) == 1
        assert events[0].event_id == failed.audit_event_id
        assert events[0].outcome == "failed"
        assert (
            json.loads(json.dumps(events[0].metadata, allow_nan=False))["horizon_metrics"]
            == {"4": {"mape": None, "rmse": None, "mae": None}}
        )

        stored = repo.get_backtest_receipt(candidate.model_name, candidate.version)
        assert stored is not None
        assert stored.receipt_id == failed.receipt_id
        assert stored.status is ValidationStatus.FAILED
        assert stored.failed_rules == failed.failed_rules
        assert stored.audit_event_id == failed.audit_event_id
        assert stored.to_dict()["horizon_metrics"] == {"4": {"mape": None, "rmse": None, "mae": None}}
        assert repo.get_backtest_receipt_by_id(previous.receipt_id).passed

        for release_type, alias in (
            (ReleaseType.FULL, ModelAlias.PRODUCTION),
            (ReleaseType.CANARY, ModelAlias.CANARY),
        ):
            with pytest.raises(LearningHubError, match="backtest gate failed.*finite numeric value"):
                _request_release(
                    service,
                    model_name=candidate.model_name,
                    version=candidate.version,
                    release_type=release_type,
                    reason="reject float32 non-finite rolling backtest",
                    approval_id=f"approval-rolling-f32-{release_type.value}",
                    rollback_target=candidate.version,
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
            assert repo.get_alias(candidate.model_name, alias) is None
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
def test_rolling_backtest_finite_and_zero_numpy_and_decimal_numeric_types_preserve_evidence_and_strict_json(
    tmp_path, monkeypatch, durable, entry
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        v1 = prepare_candidate(service, "1.0.0", decision_policy=policy)
        _wrap_strict_json_audit(monkeypatch, audit_log)

        # Case A: Finite zero np.float32 values pass, preserve raw type, and serialize to 0.0.
        zero_horizons = run_rolling_backtest(
            lambda history, n: [np.float32(1.0)] * n,
            [1.0] * 9,
            [4],
            5,
        )
        assert isinstance(zero_horizons[4]["mae"], np.float32)

        zero_receipt = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=v1.model_name,
            model_version=v1.version,
            dataset_snapshot_id=v1.dataset_snapshot_id,
            code_version=v1.git_sha,
            decision_policy=policy,
            horizon_metrics=zero_horizons,
            receipt_id="backtest-rolling-float32-zero",
        )
        assert zero_receipt.status is ValidationStatus.PASSED
        assert zero_receipt.passed
        assert zero_receipt.failed_rules == ()
        assert isinstance(zero_receipt.horizon_metrics[4]["mae"], np.float32)
        assert float(zero_receipt.horizon_metrics[4]["mae"]) == 0.0

        zero_payload = zero_receipt.to_dict()
        assert json.loads(json.dumps(zero_payload, allow_nan=False)) == zero_payload
        assert zero_payload["horizon_metrics"] == {"4": {"mape": 0.0, "rmse": 0.0, "mae": 0.0}}
        for metric_val in zero_payload["horizon_metrics"]["4"].values():
            assert type(metric_val) is float

        zero_events = audit_log.list_events(correlation_id=zero_receipt.receipt_id)
        assert len(zero_events) == 1
        assert zero_events[0].outcome == "passed"
        assert zero_events[0].metadata["horizon_metrics"] == {
            "4": {"mape": 0.0, "rmse": 0.0, "mae": 0.0}
        }

        stored_zero = repo.get_backtest_receipt(v1.model_name, v1.version)
        assert stored_zero is not None
        assert stored_zero.receipt_id == zero_receipt.receipt_id
        assert stored_zero.passed
        assert stored_zero.to_dict()["horizon_metrics"] == {
            "4": {"mape": 0.0, "rmse": 0.0, "mae": 0.0}
        }

        canary_decision = _request_release(
            service,
            model_name=v1.model_name,
            version=v1.version,
            release_type=ReleaseType.CANARY,
            reason="promote canary with float32 zero horizon metrics",
            approval_id="approval-rolling-f32-zero-canary",
            rollback_target=v1.version,
            monitoring_window="24h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
        )
        assert canary_decision.backtest_receipt_id == zero_receipt.receipt_id
        assert repo.get_alias(v1.model_name, ModelAlias.CANARY).version == v1.version

        full_decision = _request_release(
            service,
            model_name=v1.model_name,
            version=v1.version,
            release_type=ReleaseType.FULL,
            reason="promote full with float32 zero horizon metrics",
            approval_id="approval-rolling-f32-zero-full",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
        )
        assert full_decision.backtest_receipt_id == zero_receipt.receipt_id
        assert repo.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version

        # Case B: Finite non-zero np.float32, Decimal, np.int64, and np.bool_ preserve evidence and strict JSON.
        v2 = prepare_candidate(service, "1.1.0", decision_policy=policy)
        finite_horizons = run_rolling_backtest(
            lambda history, n: [np.float32(1.25)] * n,
            [1.0] * 9,
            [np.int64(4)],
            5,
        )
        combined_horizons = {
            **finite_horizons,
            8: {
                "mae": Decimal("0.25"),
                "zero": Decimal("0.0"),
                "count": np.int64(5),
            },
        }
        if entry == "evaluate_backtest":
            finite_receipt = service.evaluate_backtest(
                model_name=v2.model_name,
                model_version=v2.version,
                dataset_snapshot_id=v2.dataset_snapshot_id,
                code_version=v2.git_sha,
                metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
                baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
                decision_policy=policy,
                horizon_metrics=combined_horizons,
                calibration_summary={"ok": np.bool_(True), "bins": np.int32(10)},
                receipt_id="backtest-rolling-mixed-finite",
            )
        else:
            finite_receipt = service.register_backtest_receipt(
                BacktestReceipt(
                    receipt_id="backtest-rolling-mixed-finite",
                    model_name=v2.model_name,
                    model_version=v2.version,
                    dataset_snapshot_id=v2.dataset_snapshot_id,
                    code_version=v2.git_sha,
                    decision_policy_version_id=policy.policy_version_id,
                    status=ValidationStatus.PASSED,
                    metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
                    baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
                    horizon_metrics=combined_horizons,
                    calibration_summary={"ok": np.bool_(True), "bins": np.int32(10)},
                )
            )
        assert finite_receipt.passed
        assert finite_receipt.failed_rules == ()
        assert isinstance(finite_receipt.horizon_metrics[np.int64(4)]["mae"], np.float32)
        assert isinstance(finite_receipt.horizon_metrics[8]["mae"], Decimal)
        assert isinstance(finite_receipt.horizon_metrics[8]["count"], np.int64)

        finite_payload = finite_receipt.to_dict()
        assert json.loads(json.dumps(finite_payload, allow_nan=False)) == finite_payload
        assert finite_payload["horizon_metrics"] == {
            "4": {"mape": 0.25, "rmse": 0.25, "mae": 0.25},
            "8": {"mae": 0.25, "zero": 0.0, "count": 5},
        }
        assert finite_payload["calibration_summary"] == {"ok": True, "bins": 10}
        assert type(finite_payload["calibration_summary"]["ok"]) is bool
        assert type(finite_payload["calibration_summary"]["bins"]) is int

        finite_events = audit_log.list_events(correlation_id=finite_receipt.receipt_id)
        assert len(finite_events) == 1
        assert finite_events[0].outcome == "passed"
        assert finite_events[0].metadata["horizon_metrics"] == finite_payload["horizon_metrics"]

        stored_finite = repo.get_backtest_receipt(v2.model_name, v2.version)
        assert stored_finite is not None
        assert stored_finite.receipt_id == finite_receipt.receipt_id
        assert stored_finite.passed

        # Case C: Mixed non-finite Decimal/float32 fails closed, preserves finite/zero values, and blocks promotion.
        mixed_bad = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=v2.model_name,
            model_version=v2.version,
            dataset_snapshot_id=v2.dataset_snapshot_id,
            code_version=v2.git_sha,
            decision_policy=policy,
            horizon_metrics={
                4: {
                    "mae": Decimal("NaN"),
                    "rmse": np.float32("inf"),
                    "zero": np.float32(0.0),
                    "finite": np.float32(0.25),
                }
            },
            receipt_id="backtest-rolling-mixed-bad",
        )
        assert mixed_bad.status is ValidationStatus.FAILED
        assert not mixed_bad.passed
        assert isinstance(mixed_bad.horizon_metrics[4]["mae"], Decimal)
        assert isinstance(mixed_bad.horizon_metrics[4]["rmse"], np.float32)

        mixed_payload = mixed_bad.to_dict()
        assert json.loads(json.dumps(mixed_payload, allow_nan=False)) == mixed_payload
        assert mixed_payload["horizon_metrics"] == {
            "4": {"mae": None, "rmse": None, "zero": 0.0, "finite": 0.25}
        }

        mixed_events = audit_log.list_events(correlation_id=mixed_bad.receipt_id)
        assert len(mixed_events) == 1
        assert mixed_events[0].outcome == "failed"
        assert mixed_events[0].metadata["horizon_metrics"] == {
            "4": {"mae": None, "rmse": None, "zero": 0.0, "finite": 0.25}
        }

        for release_type, alias in (
            (ReleaseType.FULL, ModelAlias.PRODUCTION),
            (ReleaseType.CANARY, ModelAlias.CANARY),
        ):
            with pytest.raises(LearningHubError, match="backtest gate failed.*finite numeric value"):
                _request_release(
                    service,
                    model_name=v2.model_name,
                    version=v2.version,
                    release_type=release_type,
                    reason="reject mixed non-finite decimal/float32",
                    approval_id=f"approval-mixed-bad-{release_type.value}",
                    rollback_target=v1.version,
                    monitoring_window="48h",
                    success_criteria=("low error",),
                    fail_criteria=("drift",),
                    affected_modules=("ForecastOps",),
                )
            assert repo.get_alias(v2.model_name, alias).version == v1.version
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize("release_type,alias", [
    (ReleaseType.FULL, ModelAlias.PRODUCTION),
    (ReleaseType.CANARY, ModelAlias.CANARY),
])
@pytest.mark.parametrize("replacement_passed", [False, True], ids=["failed", "passed"])
def test_replaced_receipt_between_reservation_and_execution(
    tmp_path, monkeypatch, durable, entry, release_type, alias, replacement_passed
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        original = repo.get_backtest_receipt(name, version)
        assert original.passed
        execute = service._execute_release_saga
        mutations = []
        for method in (
            "sync_release_metadata", "transition_stage", "set_alias", "clear_alias",
            "_restore_alias_versions_unsafe", "restore_release_metadata",
        ):
            original_method = getattr(service.registry, method)

            def track(*args, _method=method, _original=original_method, **kwargs):
                mutations.append(_method)
                return _original(*args, **kwargs)

            monkeypatch.setattr(service.registry, method, track)

        def interleave(saga):
            assert saga.command["decision"].backtest_receipt_id == original.receipt_id
            with ThreadPoolExecutor(max_workers=1) as pool:
                failed = pool.submit(
                    _submit_backtest_via_entry,
                    service,
                    entry=entry,
                    model_name=name,
                    model_version=version,
                    dataset_snapshot_id=candidate.dataset_snapshot_id,
                    code_version=candidate.git_sha,
                    decision_policy=policy,
                    horizon_metrics={4: {"mae": 0.1 if replacement_passed else math.nan}},
                    receipt_id="replacement-between-reservation-and-execution",
                ).result(timeout=10)
            assert failed.passed is replacement_passed
            assert repo.get_backtest_receipt(name, version).receipt_id == failed.receipt_id
            expected_outcome = "passed" if replacement_passed else "failed"
            assert audit_log.list_events(correlation_id=failed.receipt_id)[0].outcome == expected_outcome
            return execute(saga)

        monkeypatch.setattr(service, "_execute_release_saga", interleave)
        with pytest.raises(LearningHubError) as rejected:
            _request_release(
                service,
                model_name=name,
                version=version,
                release_type=release_type,
                reason="reject superseded backtest",
                approval_id="approval-superseded",
                rollback_target=version,
                monitoring_window="48h",
                success_criteria=("low error",),
                fail_criteria=("drift",),
                affected_modules=("ForecastOps",),
            )
        assert "backtest" in str(rejected.value.__cause__ or rejected.value).lower()
        assert repo.get_alias(name, alias) is None
        assert repo.get_backtest_receipt(name, version).passed is replacement_passed
        assert mutations == []  # Not even compensation may touch remote aliases/stages.
        assert repo.get_release_revision(name) == 1  # Execution must not reserve twice.
        saga = repo.get_release_saga_by_idempotency(name, "approval-superseded")
        assert saga.state is ReleaseSagaState.COMPENSATED
        assert saga.lease_owner is None
        assert "backtest" in saga.last_error.lower()
        assert repo.get_release_decision(saga.release_id) is None
        monkeypatch.setattr(service, "_execute_release_saga", execute)
        with pytest.raises(LearningHubError, match="COMPENSATED"):
            _request_release(
                service, model_name=name, version=version, release_type=release_type,
                reason="reject superseded backtest", approval_id="approval-superseded",
                rollback_target=version, monitoring_window="48h",
                success_criteria=("low error",), fail_criteria=("drift",),
                affected_modules=("ForecastOps",), expected_release_revision=0,
            )
        assert mutations == []
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize("release_type,alias", [
    (ReleaseType.FULL, ModelAlias.PRODUCTION),
    (ReleaseType.CANARY, ModelAlias.CANARY),
])
def test_receipt_registration_waits_until_release_effects_complete(
    tmp_path, monkeypatch, durable, entry, release_type, alias
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        original = repo.get_backtest_receipt(name, version)
        revision = repo.get_release_revision(name)
        governance = service._release_governance_metadata
        set_alias = service.registry.set_alias
        writer_started = Event()
        writer_finished = Event()
        receipt_id = "failed-during-release-effects"
        jobs = []

        def register():
            writer_started.set()
            try:
                return _submit_backtest_via_entry(
                    service, entry=entry, model_name=name, model_version=version,
                    dataset_snapshot_id=candidate.dataset_snapshot_id,
                    code_version=candidate.git_sha, decision_policy=policy,
                    horizon_metrics={4: {"mae": math.nan}}, receipt_id=receipt_id,
                )
            finally:
                writer_finished.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            def checked_governance(**kwargs):
                metadata = governance(**kwargs)
                jobs.append(pool.submit(register))
                assert writer_started.wait(timeout=5)
                # Bounded wait gives the other thread a chance to complete if
                # registration is not protected (the in-memory backend too).
                assert not writer_finished.wait(timeout=0.1)
                return metadata

            def checked_alias(**kwargs):
                assert not writer_finished.is_set()
                assert repo.get_backtest_receipt(name, version).receipt_id == original.receipt_id
                assert audit_log.list_events(correlation_id=receipt_id) == []
                return set_alias(**kwargs)

            monkeypatch.setattr(service, "_release_governance_metadata", checked_governance)
            monkeypatch.setattr(service.registry, "set_alias", checked_alias)
            decision = _request_release(
                service, model_name=name, version=version, release_type=release_type,
                reason="serialize backtest registration", approval_id="approval-locked",
                rollback_target=version, monitoring_window="48h",
                success_criteria=("low error",), fail_criteria=("drift",),
            )
            failed = jobs[0].result(timeout=10)  # Release and writer must both finish.

        assert failed.status is ValidationStatus.FAILED
        assert decision.backtest_receipt_id == original.receipt_id
        assert repo.get_alias(name, alias).version == version
        config = repo.get_model_version(name, version).monitoring_config
        assert config["backtest_receipt_id"] == original.receipt_id
        assert config["backtest_status"] == "PASSED"
        assert repo.get_backtest_receipt(name, version).receipt_id == failed.receipt_id
        assert audit_log.list_events(correlation_id=receipt_id)[0].outcome == "failed"
        assert repo.get_release_revision(name) == revision + 1
        saga = repo.get_release_saga(decision.release_id)
        assert saga.state is ReleaseSagaState.COMPLETED
        assert repo.get_release_decision(decision.release_id) == decision
        replay = _request_release(
            service, model_name=name, version=version, release_type=release_type,
            reason="serialize backtest registration", approval_id="approval-locked",
            rollback_target=version, monitoring_window="48h",
            success_criteria=("low error",), fail_criteria=("drift",),
            expected_release_revision=revision,
        )
        assert replay == decision  # Existing committed replay is not a new release.
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            _request_release(
                service, model_name=name, version=version, release_type=release_type,
                reason="new release must see failure", approval_id="approval-after-locked",
                rollback_target=version, monitoring_window="48h",
                success_criteria=("low error",), fail_criteria=("drift",),
            )
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
def test_replayed_old_passing_receipt_cannot_supersede_failed_backtest(
    tmp_path, durable, entry, release_type
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        old = repo.get_backtest_receipt(name, version)
        assert old.passed
        inputs = dict(
            entry=entry,
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
        )
        failed = _submit_backtest_via_entry(
            service, **inputs, receipt_id="failed-1", horizon_metrics={4: {"mae": math.nan}}
        )
        assert failed.status is ValidationStatus.FAILED
        if entry == "register_backtest_receipt":
            # Exact replays (with or without the server-assigned audit ID) are idempotent.
            assert service.register_backtest_receipt(old) == old
            assert service.register_backtest_receipt(replace(old, audit_event_id=None)) == old
            failed_replay = replace(failed, audit_event_id=None)
            assert service.register_backtest_receipt(failed_replay).receipt_id == failed.receipt_id
        else:
            # A fresh evaluation under a historical ID is different evidence.
            with pytest.raises(LearningHubConflictError, match="different evidence"):
                _submit_backtest_via_entry(
                    service, **inputs, receipt_id=old.receipt_id,
                    horizon_metrics=dict(old.horizon_metrics),
                )
        with pytest.raises(LearningHubConflictError, match="different evidence"):
            service.register_backtest_receipt(replace(old, code_version="different"))
        with pytest.raises(LearningHubConflictError, match="different evidence"):
            service.register_backtest_receipt(replace(old, audit_event_id="forged-audit"))

        release = dict(
            model_name=name,
            version=version,
            release_type=release_type,
            reason="check latest backtest",
            approval_id="approval-replay",
            rollback_target=version,
            monitoring_window="48h",
            success_criteria=("low error",),
            fail_criteria=("drift",),
            affected_modules=("ForecastOps",),
        )
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            _request_release(service, **release)
        assert len(audit_log.list_events(correlation_id=old.receipt_id)) == 1
        assert len(audit_log.list_events(correlation_id=failed.receipt_id)) == 1
        assert repo.get_backtest_receipt_by_id(old.receipt_id) == old
        latest = repo.get_backtest_receipt(name, version)
        assert latest.receipt_id == failed.receipt_id and not latest.passed

        fresh = _submit_backtest_via_entry(
            service, **inputs, receipt_id="fresh-2", horizon_metrics={4: {"mae": 0.1}}
        )
        assert fresh.passed
        decision = _request_release(service, **release)
        assert decision.backtest_receipt_id == fresh.receipt_id
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_registration_uses_snapshot_when_horizon_metrics_mutate_while_waiting_for_lock(
    tmp_path, monkeypatch, durable
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        receipt = BacktestReceipt(
            receipt_id="waiting",
            model_name=DEFAULT_MODEL_NAME,
            model_version="1.1.0",
            dataset_snapshot_id="snapshot",
            code_version="abc",
            decision_policy_version_id="v1",
            horizon_metrics={4: {"mae": 0.1}},
        )
        waiting = Event()
        guard = repo.release_recovery_guard

        def observed_guard(model_name):
            waiting.set()
            return guard(model_name)

        monkeypatch.setattr(repo, "release_recovery_guard", observed_guard)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with guard(receipt.model_name):
                future = pool.submit(service.register_backtest_receipt, receipt)
                assert waiting.wait(5)
                receipt.horizon_metrics[4]["mae"] = math.nan
            saved = future.result(timeout=5)
        (event,) = audit_log.list_events(correlation_id=receipt.receipt_id)
        assert event.event_id == saved.audit_event_id
        assert event.outcome == "passed" and saved.passed
        assert event.metadata["horizon_metrics"] == {"4": {"mae": 0.1}}
        assert saved.horizon_metrics == {4: {"mae": 0.1}}
        assert repo.get_backtest_receipt_by_id(saved.receipt_id) == saved
        assert repo.get_backtest_receipt(saved.model_name, saved.model_version) == saved
        # The caller's mutated object is now different evidence under the same ID.
        with pytest.raises(LearningHubConflictError, match="different evidence"):
            service.register_backtest_receipt(replace(receipt))
        assert len(audit_log.list_events(correlation_id=receipt.receipt_id)) == 1
        assert repo.get_backtest_receipt_by_id(saved.receipt_id) == saved
    finally:
        if engine is not None:
            engine.close()


def _release_kwargs(name, version, release_type, approval_id):
    return dict(
        model_name=name,
        version=version,
        release_type=release_type,
        reason="check latest backtest",
        approval_id=approval_id,
        rollback_target=version,
        monitoring_window="48h",
        success_criteria=("low error",),
        fail_criteria=("drift",),
        affected_modules=("ForecastOps",),
    )


@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
def test_durable_replay_check_and_write_cannot_interleave_across_connections(
    tmp_path, monkeypatch, release_type
):
    engine_a, audit_a, service_a, repo_a = _setup_backend_service(tmp_path, True)
    engine_b, _audit_b, service_b, repo_b = _setup_backend_service(tmp_path, True)
    try:
        enable_model_publish(service_a, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service_a, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        passed = BacktestReceipt(
            receipt_id="backtest-cross-connection-pass",
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy_version_id=policy.policy_version_id,
            status=ValidationStatus.PASSED,
            metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
            horizon_metrics={4: {"mae": 0.1}},
            calibration_summary={"p80_coverage": 0.82},
        )
        looked_up, resume = Event(), Event()
        lookup = repo_b.get_backtest_receipt_by_id

        def pause_after_lookup(receipt_id):
            found = lookup(receipt_id)
            if receipt_id == passed.receipt_id:
                looked_up.set()
                assert resume.wait(5)
            return found

        monkeypatch.setattr(repo_b, "get_backtest_receipt_by_id", pause_after_lookup)

        def replay_then_fail():
            replay = service_a.register_backtest_receipt(passed)
            failed = _submit_backtest_via_entry(
                service_a,
                entry="evaluate_backtest",
                model_name=name,
                model_version=version,
                dataset_snapshot_id=candidate.dataset_snapshot_id,
                code_version=candidate.git_sha,
                decision_policy=policy,
                receipt_id="failed-1",
                horizon_metrics={4: {"mae": math.nan}},
            )
            return replay, failed

        with ThreadPoolExecutor(max_workers=2) as pool:
            b_future = pool.submit(service_b.register_backtest_receipt, passed)
            assert looked_up.wait(5)
            a_future = pool.submit(replay_then_fail)
            time.sleep(0.5)
            # B holds the database write lock from lookup to save.
            assert not a_future.done()
            resume.set()
            registered = b_future.result(timeout=10)
            replay, failed = a_future.result(timeout=10)

        assert replay == registered
        assert failed.status is ValidationStatus.FAILED
        assert len(audit_a.list_events(correlation_id=passed.receipt_id)) == 1
        assert len(audit_a.list_events(correlation_id=failed.receipt_id)) == 1
        latest = repo_a.get_backtest_receipt(name, version)
        assert latest.receipt_id == failed.receipt_id and not latest.passed
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            _request_release(
                service_a, **_release_kwargs(name, version, release_type, "approval-cross")
            )
        for alias in (ModelAlias.PRODUCTION, ModelAlias.CANARY):
            current = repo_a.get_alias(name, alias)
            assert current is None or current.version != version
    finally:
        engine_a.close()
        engine_b.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
def test_receipt_id_shaped_like_latest_pointer_key_is_kept_separate(
    tmp_path, durable, entry, release_type
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        old = repo.get_backtest_receipt(name, version)
        assert old.passed
        pointer_shaped_id = f"{name}:{version}"
        assert repo.get_backtest_receipt_by_id(pointer_shaped_id) is None

        failed = _submit_backtest_via_entry(
            service,
            entry=entry,
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            receipt_id=pointer_shaped_id,
            horizon_metrics={4: {"mae": math.nan}},
        )

        assert failed.status is ValidationStatus.FAILED
        (event,) = audit_log.list_events(correlation_id=pointer_shaped_id)
        assert event.outcome == "failed" and event.event_id == failed.audit_event_id
        assert len(audit_log.list_events(correlation_id=old.receipt_id)) == 1
        stored = repo.get_backtest_receipt_by_id(pointer_shaped_id)
        assert stored.receipt_id == pointer_shaped_id and not stored.passed
        assert stored.audit_event_id == failed.audit_event_id
        assert repo.get_backtest_receipt_by_id(old.receipt_id) == old
        latest = repo.get_backtest_receipt(name, version)
        assert latest.receipt_id == pointer_shaped_id and not latest.passed
        listed = {r.receipt_id for r in repo.list_backtest_receipts(name)}
        assert pointer_shaped_id in listed
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            _request_release(
                service, **_release_kwargs(name, version, release_type, "approval-pointer-id")
            )
        for alias in (ModelAlias.PRODUCTION, ModelAlias.CANARY):
            current = repo.get_alias(name, alias)
            assert current is None or current.version != version
    finally:
        if engine is not None:
            engine.close()


_LEGACY_RECEIPTS = DurableLearningHubRepository._BACKTEST_RECEIPTS
_RECEIPTS_BY_ID = DurableLearningHubRepository._BACKTEST_RECEIPTS_BY_ID
_MIGRATIONS = DurableLearningHubRepository._MIGRATIONS


def _legacy_receipt(receipt_id, version, *, status=ValidationStatus.PASSED, **kwargs):
    return BacktestReceipt(
        receipt_id=receipt_id,
        model_name=DEFAULT_MODEL_NAME,
        model_version=version,
        dataset_snapshot_id="snapshot",
        code_version="abc",
        decision_policy_version_id="v1",
        status=status,
        **kwargs,
    )


def _legacy_save(store, receipt):
    """Replay the pre-split save: pointer then ID row in one collection."""
    for key in (f"{receipt.model_name}:{receipt.model_version}", receipt.receipt_id):
        store.put(_LEGACY_RECEIPTS, key, receipt, group_key=receipt.model_name)


def _strip_to_legacy_layout(engine):
    """Rewrite an isolated test database into the pre-split layout."""
    store = SqliteDocumentStore(engine)
    for receipt_id, receipt in store.list_items(_RECEIPTS_BY_ID):
        store.put(_LEGACY_RECEIPTS, receipt_id, receipt, group_key=receipt.model_name)
    with engine.transaction():
        engine.execute("DELETE FROM durable_documents WHERE collection = ?", (_RECEIPTS_BY_ID,))
        engine.execute("DELETE FROM durable_documents WHERE collection = ?", (_MIGRATIONS,))


def test_legacy_receipt_rows_convert_once_with_reconciliation_report(tmp_path):
    m = DEFAULT_MODEL_NAME
    engine = SqliteEngine(str(tmp_path / "legacy.db"))
    try:
        store = SqliteDocumentStore(engine)
        a = _legacy_receipt("legacy-a", "1.0.0")
        b_old = _legacy_receipt("legacy-b-old", "1.1.0")
        b_new = _legacy_receipt(
            "legacy-b-new",
            "1.1.0",
            status=ValidationStatus.FAILED,
            horizon_metrics={4: {"mae": math.nan}},
        )
        # D's pointer is later overwritten by C, whose ID has D's pointer shape.
        d = _legacy_receipt("legacy-d", "1.2.0")
        c = _legacy_receipt(f"{m}:1.2.0", "1.0.1")
        # E's ID row is later overwritten by F's pointer: only E's pointer survives.
        e = _legacy_receipt(f"{m}:1.3.0", "1.0.2")
        f = _legacy_receipt("legacy-f", "1.3.0")
        # Same ID re-registered for another version with different evidence.
        g1 = _legacy_receipt("legacy-g", "1.0.3")
        g2 = _legacy_receipt("legacy-g", "1.0.4", status=ValidationStatus.FAILED)
        for receipt in (a, b_old, b_new, d, c, e, f, g1, g2):
            _legacy_save(store, receipt)
        # Rows that belong to no key they sit under stay untouched.
        stray = _legacy_receipt("not-this-key", "9.9.9")
        store.put(_LEGACY_RECEIPTS, "stray", stray, group_key=m)
        store.put(_LEGACY_RECEIPTS, "junk", {"not": "a receipt"}, group_key=m)
        # An ID collection row written before the marker with other evidence.
        x_legacy = _legacy_receipt("legacy-x", "1.0.5")
        x_current = _legacy_receipt("legacy-x", "1.0.5", status=ValidationStatus.FAILED)
        _legacy_save(store, x_legacy)
        store.put(_RECEIPTS_BY_ID, "legacy-x", x_current, group_key=m)
        legacy_before = store.list_items(_LEGACY_RECEIPTS)

        # Before conversion only the pre-marker ID row is in the ID collection.
        assert [k for k, _ in store.list_items(_RECEIPTS_BY_ID)] == ["legacy-x"]
        assert store.get(_MIGRATIONS, DurableLearningHubRepository._BACKTEST_RECEIPT_ID_MIGRATION) is None

        repo = DurableLearningHubRepository(store)
        report = repo.reconcile_backtest_receipt_ids()

        assert report["legacy_rows"] == len(legacy_before)
        assert report["migrated"] == [
            "legacy-a",
            "legacy-b-old",
            "legacy-b-new",
            f"{m}:1.2.0",  # keeps the ordinal of D's earlier pointer row
            "legacy-d",
            f"{m}:1.3.0",
            "legacy-f",
            "legacy-g",
        ]
        assert report["already_present"] == []
        conflicts = {c["receipt_id"]: c for c in report["conflicts"]}
        assert set(conflicts) == {"legacy-g", "legacy-x"}
        assert conflicts["legacy-g"]["legacy_doc_ids"] == [f"{m}:1.0.3"]
        assert conflicts["legacy-x"]["legacy_doc_ids"] == ["legacy-x"]
        assert report["unattributed_doc_ids"] == ["stray", "junk"]
        assert report["mismatched_pointer_doc_ids"] == [f"{m}:1.2.0"]

        # ID readback: every provable receipt, NaN evidence intact.
        assert repo.get_backtest_receipt_by_id("legacy-a") == a
        assert repo.get_backtest_receipt_by_id("legacy-b-old") == b_old
        stored_b_new = repo.get_backtest_receipt_by_id("legacy-b-new")
        assert stored_b_new.status is ValidationStatus.FAILED
        assert math.isnan(stored_b_new.horizon_metrics[4]["mae"])
        assert repo.get_backtest_receipt_by_id("legacy-d") == d
        assert repo.get_backtest_receipt_by_id(f"{m}:1.2.0") == c
        assert repo.get_backtest_receipt_by_id(f"{m}:1.3.0") == e
        assert repo.get_backtest_receipt_by_id("legacy-g") == g2
        assert repo.get_backtest_receipt_by_id("legacy-x") == x_current
        # No fallback to the latest-pointer collection.
        for pointer_or_stray in (f"{m}:1.0.0", f"{m}:1.1.0", "stray", "junk", "not-this-key"):
            assert repo.get_backtest_receipt_by_id(pointer_or_stray) is None

        # Latest pointers: matched ones read back, overwritten ones fail closed.
        assert repo.get_backtest_receipt(m, "1.0.0") == a
        assert repo.get_backtest_receipt(m, "1.1.0").receipt_id == "legacy-b-new"
        assert repo.get_backtest_receipt(m, "1.0.3") == g1
        assert repo.get_backtest_receipt(m, "1.2.0") is None
        assert repo.get_backtest_receipt(m, "1.3.0") == f

        expected_ids = [
            "legacy-x",
            "legacy-a",
            "legacy-b-old",
            "legacy-b-new",
            f"{m}:1.2.0",  # keeps the ordinal of D's earlier pointer row
            "legacy-d",
            f"{m}:1.3.0",
            "legacy-f",
            "legacy-g",
        ]
        assert [r.receipt_id for r in repo.list_backtest_receipts(m)] == expected_ids
        assert [r.receipt_id for r in repo.list_backtest_receipts()] == expected_ids
        # Originals stay as they were.
        assert [k for k, _ in store.list_items(_LEGACY_RECEIPTS)] == [k for k, _ in legacy_before]

        # Rerun: same instance, a new instance and a new connection are no-ops.
        assert repo.reconcile_backtest_receipt_ids() == report
        assert DurableLearningHubRepository(store).reconcile_backtest_receipt_ids() == report
        engine_2 = SqliteEngine(str(tmp_path / "legacy.db"))
        try:
            repo_2 = DurableLearningHubRepository(SqliteDocumentStore(engine_2))
            assert repo_2.reconcile_backtest_receipt_ids() == report
            assert [r.receipt_id for r in repo_2.list_backtest_receipts(m)] == expected_ids
        finally:
            engine_2.close()
        assert len(store.list_items(_RECEIPTS_BY_ID)) == len(expected_ids)
    finally:
        engine.close()


def test_legacy_reconciliation_rolls_back_as_one_unit(tmp_path, monkeypatch):
    engine = SqliteEngine(str(tmp_path / "legacy-rollback.db"))
    try:
        store = SqliteDocumentStore(engine)
        for receipt in (
            _legacy_receipt("legacy-a", "1.0.0"),
            _legacy_receipt("legacy-b", "1.1.0"),
        ):
            _legacy_save(store, receipt)
        original_put = store.put

        def fail_marker(collection, *args, **kwargs):
            if collection == _MIGRATIONS:
                raise RuntimeError("marker write interrupted")
            return original_put(collection, *args, **kwargs)

        monkeypatch.setattr(store, "put", fail_marker)
        with pytest.raises(RuntimeError, match="marker write interrupted"):
            DurableLearningHubRepository(store).get_backtest_receipt_by_id("legacy-a")
        assert store.list_items(_RECEIPTS_BY_ID) == []
        assert store.get(_MIGRATIONS, DurableLearningHubRepository._BACKTEST_RECEIPT_ID_MIGRATION) is None

        monkeypatch.setattr(store, "put", original_put)
        repo = DurableLearningHubRepository(store)
        assert repo.reconcile_backtest_receipt_ids()["migrated"] == ["legacy-a", "legacy-b"]
    finally:
        engine.close()


@pytest.mark.parametrize(
    "backend",
    [
        "sqlite",
        pytest.param(
            "postgresql",
            marks=pytest.mark.skipif(
                not os.environ.get("INTAKE_TEST_DATABASE_URL"),
                reason="INTAKE_TEST_DATABASE_URL is not configured",
            ),
        ),
    ],
)
def test_concurrent_first_conversion_keeps_one_report(tmp_path, monkeypatch, backend):
    # Private collection names: a shared test database keeps its own marker.
    suffix = uuid4().hex
    names = {
        attr: f"{getattr(DurableLearningHubRepository, attr)}.{suffix}"
        for attr in ("_BACKTEST_RECEIPTS", "_BACKTEST_RECEIPTS_BY_ID", "_MIGRATIONS")
    }
    for attr, name in names.items():
        monkeypatch.setattr(DurableLearningHubRepository, attr, name)

    def connect():
        if backend == "sqlite":
            return SqliteEngine(str(tmp_path / "concurrent-conversion.db"))
        return PostgresEngine(
            os.environ["INTAKE_TEST_DATABASE_URL"],
            bootstrap=True,
            validate_schema=False,
            min_pool_size=1,
            max_pool_size=2,
        )

    engine_a = connect()
    engine_b = connect()
    try:
        store_a, store_b = SqliteDocumentStore(engine_a), SqliteDocumentStore(engine_b)
        for receipt_id, version in (("legacy-a", "1.0.0"), ("legacy-b", "1.1.0")):
            receipt = _legacy_receipt(receipt_id, version)
            for key in (f"{receipt.model_name}:{version}", receipt_id):
                store_a.put(
                    names["_BACKTEST_RECEIPTS"], key, receipt, group_key=receipt.model_name
                )
        scanned, resume = Event(), Event()
        list_items = store_a.list_items

        def pause_after_scan(collection):
            rows = list_items(collection)
            if collection == names["_BACKTEST_RECEIPTS"]:
                scanned.set()
                assert resume.wait(10)
            return rows

        monkeypatch.setattr(store_a, "list_items", pause_after_scan)

        def convert(store):
            return DurableLearningHubRepository(store).reconcile_backtest_receipt_ids()

        with ThreadPoolExecutor(max_workers=2) as pool:
            a_future = pool.submit(convert, store_a)
            try:
                assert scanned.wait(10)
                b_future = pool.submit(convert, store_b)
                time.sleep(0.5)
                # A holds the conversion lock from marker check to marker write.
                assert not b_future.done()
            finally:
                resume.set()
            report_a, report_b = a_future.result(timeout=20), b_future.result(timeout=20)

        assert report_a["migrated"] == ["legacy-a", "legacy-b"]
        assert report_a["legacy_rows"] == 4
        assert report_a["already_present"] == report_a["conflicts"] == []
        assert report_b == report_a
        assert [k for k, _ in store_b.list_items(names["_BACKTEST_RECEIPTS_BY_ID"])] == [
            "legacy-a",
            "legacy-b",
        ]
    finally:
        with engine_a.transaction():
            for name in names.values():
                engine_a.execute("DELETE FROM durable_documents WHERE collection = ?", (name,))
        engine_a.close()
        engine_b.close()


@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
def test_converted_legacy_history_rejects_superseded_pass_replay(tmp_path, release_type):
    db = tmp_path / "legacy-release.db"
    engine = SqliteEngine(str(db))
    try:
        audit_log = DurableAuditLog(engine)
        repo = DurableLearningHubRepository(SqliteDocumentStore(engine))
        service, repo = _setup_service(repo, audit_log=audit_log)
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        passed = repo.get_backtest_receipt(name, version)
        assert passed.passed
        failed = _submit_backtest_via_entry(
            service,
            entry="evaluate_backtest",
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            receipt_id="failed-legacy",
            horizon_metrics={4: {"mae": math.nan}},
        )
        assert failed.status is ValidationStatus.FAILED
        _strip_to_legacy_layout(engine)
    finally:
        engine.close()

    engine = SqliteEngine(str(db))
    try:
        audit_log = DurableAuditLog(engine)
        repo = DurableLearningHubRepository(SqliteDocumentStore(engine))
        service, repo = _setup_service(repo, audit_log=audit_log)
        report = repo.reconcile_backtest_receipt_ids()
        assert passed.receipt_id in report["migrated"]
        assert failed.receipt_id in report["migrated"]
        assert report["conflicts"] == []

        replay = service.register_backtest_receipt(replace(passed))
        assert replay.receipt_id == passed.receipt_id
        assert len(audit_log.list_events(correlation_id=passed.receipt_id)) == 1
        latest = repo.get_backtest_receipt(name, version)
        assert latest.receipt_id == failed.receipt_id and not latest.passed
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            _request_release(
                service, **_release_kwargs(name, version, release_type, "approval-legacy")
            )
        for alias in (ModelAlias.PRODUCTION, ModelAlias.CANARY):
            current = repo.get_alias(name, alias)
            assert current is None or current.version != version
    finally:
        engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize(
    "rewritten",
    [math.inf, -math.inf, None, 0.0],
    ids=["positive-inf", "negative-inf", "none", "zero"],
)
def test_same_id_replay_keeps_nan_idempotent_and_rejects_other_non_finite_evidence(
    tmp_path, durable, rewritten
):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        failed = _submit_backtest_via_entry(
            service,
            entry="evaluate_backtest",
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            receipt_id="failed-1",
            horizon_metrics={4: {"mae": math.nan}},
        )
        assert failed.status is ValidationStatus.FAILED

        # A byte-for-byte replay with a fresh NaN object stays idempotent.
        nan_replay = replace(failed, audit_event_id=None, horizon_metrics={4: {"mae": float("nan")}})
        assert service.register_backtest_receipt(nan_replay).receipt_id == failed.receipt_id

        with pytest.raises(LearningHubConflictError, match="different evidence"):
            service.register_backtest_receipt(
                replace(failed, audit_event_id=None, horizon_metrics={4: {"mae": rewritten}})
            )
        assert len(audit_log.list_events(correlation_id=failed.receipt_id)) == 1
        stored = repo.get_backtest_receipt_by_id(failed.receipt_id)
        assert math.isnan(stored.horizon_metrics[4]["mae"])
        assert stored.audit_event_id == failed.audit_event_id
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
def test_tenant_legacy_pass_cannot_release_a_failed_version(tmp_path, entry, release_type):
    db = str(tmp_path / "tenant-legacy.db")
    policy = default_model_performance_drift_policy()
    partitions = ("tenant-a", "tenant-b", None)

    def connect(engine, tenant):
        store = SqliteDocumentStore(engine)
        if tenant is not None:
            store = TenantScopedDocumentStore(store, tenant)
        repo = DurableLearningHubRepository(store)
        service, _ = _setup_service(repo, audit_log=DurableAuditLog(engine))
        enable_model_publish(service, tenant_id="tenant-modeling")
        return store, service, repo

    engine = SqliteEngine(db)
    try:
        legacy = {}
        for tenant in partitions:
            store, service, repo = connect(engine, tenant)
            candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
            name, version = candidate.model_name, candidate.version
            passed = repo.get_backtest_receipt(name, version)
            # Rebuild this partition as the pre-split layout: an older receipt
            # under the same ID in every partition, then the candidate's own.
            older = _legacy_receipt("legacy", "1.0.0", metrics={"w4_smape": len(legacy) / 10})
            for collection in (_LEGACY_RECEIPTS, _RECEIPTS_BY_ID, _MIGRATIONS):
                store.delete_collection(collection)
            for receipt in (older, passed):
                _legacy_save(store, receipt)
            legacy[tenant] = [older, passed]
    finally:
        engine.close()

    engine = SqliteEngine(db)
    try:
        # Converting one partition neither reads nor converts the others.
        _, service_a, repo_a = connect(engine, "tenant-a")
        older, passed = legacy["tenant-a"]
        assert repo_a.get_backtest_receipt_by_id("legacy") == older
        for tenant in ("tenant-b", None):
            store, _, _ = connect(engine, tenant)
            assert store.list_all(_RECEIPTS_BY_ID) == store.list_all(_MIGRATIONS) == []

        failed = _submit_backtest_via_entry(
            service_a,
            entry=entry,
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            receipt_id="failed-1",
            horizon_metrics={4: {"mae": math.nan}},
        )
        assert failed.status is ValidationStatus.FAILED
        # Replaying the converted pass keeps the failure as latest evidence.
        assert service_a.register_backtest_receipt(passed) == passed
        assert repo_a.get_backtest_receipt(name, version).receipt_id == "failed-1"
        assert [r.receipt_id for r in repo_a.list_backtest_receipts(name)] == [
            "legacy",
            passed.receipt_id,
            "failed-1",
        ]
        release = _release_kwargs(name, version, release_type, "approval-tenant")
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            _request_release(service_a, **release)
        alias = ModelAlias.PRODUCTION if release_type is ReleaseType.FULL else ModelAlias.CANARY
        assert repo_a.get_alias(name, alias) is None

        for tenant in ("tenant-b", None):
            _, service, repo = connect(engine, tenant)
            older, passed = legacy[tenant]
            assert repo.get_backtest_receipt_by_id("failed-1") is None
            assert repo.list_backtest_receipts(name) == [older, passed]
            assert repo.get_backtest_receipt(name, version) == passed
            # All partitions share one model registry, so only one may release here.
            if tenant is not None:
                decision = _request_release(service, **release)
                assert decision.backtest_receipt_id == passed.receipt_id
        assert repo_a.get_alias(name, alias) is None
    finally:
        engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_refused_replay_keeps_receipt_history_order(tmp_path, durable):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        passed = repo.get_backtest_receipt(name, version)
        _submit_backtest_via_entry(
            service,
            entry="register_backtest_receipt",
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            receipt_id="failed-1",
            horizon_metrics={4: {"mae": math.nan}},
        )
        other_model = replace(passed, receipt_id="other", model_name="forecast_b", audit_event_id=None)
        service.register_backtest_receipt(other_model)
        expected = [passed.receipt_id, "failed-1", "other"]
        assert [r.receipt_id for r in repo.list_backtest_receipts()] == expected
        events = len(audit_log.list_events())

        for changes in ({"code_version": "other"}, {"model_name": "forecast_b"}):
            with pytest.raises(LearningHubConflictError, match="different evidence"):
                service.register_backtest_receipt(replace(passed, **changes))
            assert [r.receipt_id for r in repo.list_backtest_receipts()] == expected
            assert [r.receipt_id for r in repo.list_backtest_receipts(name)] == expected[:2]
            assert repo.get_backtest_receipt_by_id(passed.receipt_id) == passed
            assert repo.get_backtest_receipt(name, version).receipt_id == "failed-1"
            assert len(audit_log.list_events()) == events
    finally:
        if engine is not None:
            engine.close()


_DIFFERENT_NUMBERS = {
    "float32": (np.float32(0.1), 0.100000004),
    "float16": (np.float16(0.1), 0.09998),
    "float64-int": (np.float64(2**53), 2**53 + 1),
    "float32-int": (np.float32(2**24), 2**24 + 1),
    "longdouble": (np.nextafter(np.longdouble(1), np.longdouble(2)), 1.0),
    "complex64": (np.complex64(0.1), complex(0.100000004)),
    "decimal": (Decimal("0.1"), 0.1),
    "bool": (True, 1.0),
    "opposite-infinities": (np.float32("inf"), -math.inf),
    "infinity-nan": (np.float32("inf"), math.nan),
    "tiny-zero": (np.float64(5e-324), np.float32(0.0)),
}
_SAME_NUMBERS = {
    "float32": (np.float32(0.1), float(np.float32(0.1))),
    "longdouble": (np.longdouble(0.1), 0.1),
    "int64": (np.int64(2**53 + 1), 2**53 + 1),
    "decimal": (Decimal("0.5"), np.float32(0.5)),
    "nan": (np.float32("nan"), math.nan),
    "complex-nan": (complex(math.nan, 1), np.complex64(complex(math.nan, 1))),
    "positive-inf": (np.float32("inf"), math.inf),
    "negative-inf": (np.longdouble("-inf"), -math.inf),
    "zero": (np.float32(0.0), 0.0),
    "signed-zero": (np.float32(-0.0), 0),
}


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("swapped", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize(
    ("pair", "same"),
    [(pair, False) for pair in _DIFFERENT_NUMBERS.values()]
    + [(pair, True) for pair in _SAME_NUMBERS.values()],
    ids=[f"differs-{key}" for key in _DIFFERENT_NUMBERS] + [f"same-{key}" for key in _SAME_NUMBERS],
)
def test_same_id_replay_compares_exact_numeric_evidence(tmp_path, durable, swapped, pair, same):
    registered, replayed = reversed(pair) if swapped else pair
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        # calibration_summary carries no gate rule, so only the raw value differs.
        def receipt(value):
            return _legacy_receipt(
                "numeric",
                "1.0.0",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                status=ValidationStatus.FAILED,
                calibration_summary={"nested": [{"value": value}]},
            )

        first = service.register_backtest_receipt(receipt(registered))
        assert service.register_backtest_receipt(receipt(registered)).audit_event_id == first.audit_event_id
        if same:
            replay = service.register_backtest_receipt(receipt(replayed))
            assert replay.audit_event_id == first.audit_event_id
        else:
            with pytest.raises(LearningHubConflictError, match="different evidence"):
                service.register_backtest_receipt(receipt(replayed))
        assert len(audit_log.list_events(correlation_id="numeric")) == 1
        stored = repo.get_backtest_receipt_by_id("numeric")
        (kept,) = stored.calibration_summary["nested"]
        assert type(kept["value"]) is type(registered)
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("swapped", [False, True], ids=["forward", "reverse"])
def test_same_id_replay_rejects_rounded_horizon_metric(tmp_path, durable, swapped):
    registered, replayed = np.float32(0.1), 0.100000004
    if swapped:
        registered, replayed = replayed, registered
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        receipt = _legacy_receipt("rounded", "1.0.0", horizon_metrics={4: {"mae": registered}})
        first = service.register_backtest_receipt(receipt)
        assert first.passed
        assert service.register_backtest_receipt(receipt).audit_event_id == first.audit_event_id
        with pytest.raises(LearningHubConflictError, match="different evidence"):
            service.register_backtest_receipt(
                replace(receipt, horizon_metrics={4: {"mae": replayed}})
            )
        (event,) = audit_log.list_events(correlation_id="rounded")
        stored = repo.get_backtest_receipt_by_id("rounded").to_dict()["horizon_metrics"]
        assert stored == event.metadata["horizon_metrics"] == {"4": {"mae": float(registered)}}
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("entry", ["evaluate_backtest", "register_backtest_receipt"])
@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
def test_overwritten_legacy_pass_cannot_be_registered_again_as_a_new_backtest(
    tmp_path, entry, release_type
):
    engine, _, service, repo = _setup_backend_service(tmp_path, True)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        inputs = dict(
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
        )
        passing = dict(entry="evaluate_backtest", horizon_metrics={4: {"mae": 0.1}})
        # P's ID equals its own latest-pointer key, so Q overwrote its only row.
        p = _submit_backtest_via_entry(
            service, **inputs, **passing, receipt_id=f"{name}:{version}"
        )
        q = _submit_backtest_via_entry(service, **inputs, **passing, receipt_id="next-pass")
        assert p.passed and q.passed
        _strip_to_legacy_layout(engine)
        _legacy_save(SqliteDocumentStore(engine), q)
    finally:
        engine.close()

    engine, audit_log, service, repo = _setup_backend_service(tmp_path, True)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        assert repo.get_backtest_receipt_by_id(p.receipt_id) is None
        assert repo.get_backtest_receipt_by_id(q.receipt_id) == q
        (registered,) = audit_log.list_events(correlation_id=p.receipt_id)
        assert registered.event_id == p.audit_event_id
        failed = _submit_backtest_via_entry(
            service,
            **inputs,
            entry=entry,
            receipt_id="failed-1",
            horizon_metrics={4: {"mae": math.nan}},
        )
        assert failed.status is ValidationStatus.FAILED

        for replay in (p, replace(p, audit_event_id=None), replace(p, code_version="other")):
            with pytest.raises(LearningHubConflictError, match="already registered"):
                service.register_backtest_receipt(replay)
        with pytest.raises(LearningHubConflictError, match="already registered"):
            _submit_backtest_via_entry(service, **inputs, **passing, receipt_id=p.receipt_id)

        assert audit_log.list_events(correlation_id=p.receipt_id) == [registered]
        assert repo.get_backtest_receipt_by_id(p.receipt_id) is None
        latest = repo.get_backtest_receipt(name, version)
        assert latest.receipt_id == failed.receipt_id and not latest.passed
        release = _release_kwargs(name, version, release_type, "approval-overwritten")
        with pytest.raises(LearningHubError, match="backtest gate failed"):
            _request_release(service, **release)

        # A real new backtest still restores admission, including a first use of
        # an ID shaped like another version's latest pointer.
        fresh = _submit_backtest_via_entry(
            service, **inputs, **passing, receipt_id=f"{name}:9.9.9"
        )
        decision = _request_release(service, **release)
        assert decision.backtest_receipt_id == fresh.receipt_id
        assert repo.get_backtest_receipt_by_id(decision.backtest_receipt_id) == fresh
    finally:
        engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_receipt_claiming_unmatched_audit_identity_is_not_a_new_backtest(tmp_path, durable):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        candidate = prepare_candidate(service, "1.1.0")
        name, version = candidate.model_name, candidate.version
        current = repo.get_backtest_receipt(name, version)
        events = len(audit_log.list_events())
        # Neither the store nor the audit trail knows the ID, yet the receipt
        # carries an audit identity that only a past registration can assign.
        with pytest.raises(LearningHubConflictError, match="already registered"):
            service.register_backtest_receipt(replace(current, receipt_id="renamed-history"))
        assert len(audit_log.list_events()) == events
        assert repo.get_backtest_receipt_by_id("renamed-history") is None
        assert repo.get_backtest_receipt(name, version) == current
    finally:
        if engine is not None:
            engine.close()


_POSTGRES_BACKEND = pytest.param(
    "postgresql",
    marks=pytest.mark.skipif(
        not os.environ.get("INTAKE_TEST_DATABASE_URL"),
        reason="INTAKE_TEST_DATABASE_URL is not configured",
    ),
)


@pytest.mark.parametrize("backend", ["in-memory", "sqlite", _POSTGRES_BACKEND])
@pytest.mark.parametrize("first", ["failed", "passed"])
def test_two_models_cannot_interleave_registration_of_one_receipt_id(
    tmp_path, monkeypatch, backend, first
):
    if backend == "postgresql":
        # PostgreSQL has no local path to place the default tracking store by.
        monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'mlflow.db'}")
    engines = []
    # Unique per run: a shared test database keeps earlier receipts and audit.
    suffix = uuid4().hex if backend == "postgresql" else ""

    def connect(shared=None):
        if backend == "in-memory":
            repo, audit = shared or (InMemoryLearningHubRepository(), InMemoryAuditLog())
        else:
            engine = (
                SqliteEngine(str(tmp_path / "shared-run.db"))
                if backend == "sqlite"
                else PostgresEngine(
                    os.environ["INTAKE_TEST_DATABASE_URL"],
                    bootstrap=True,
                    validate_schema=False,
                    min_pool_size=1,
                    max_pool_size=2,
                )
            )
            engines.append(engine)
            repo = DurableLearningHubRepository(SqliteDocumentStore(engine))
            audit = DurableAuditLog(engine)
        return repo, audit, _setup_service(repo, audit_log=audit)[0]

    try:
        repo_a, audit, service_a = connect()
        repo_b, _, service_b = connect((repo_a, audit))
        policy = default_model_performance_drift_policy()
        shared_id = f"shared-run-1{suffix}"

        def submit(service, model_name, entry, value):
            return _submit_backtest_via_entry(
                service,
                entry=entry,
                model_name=model_name,
                model_version=version,
                dataset_snapshot_id=snapshot_id,
                code_version="abc",
                decision_policy=policy,
                receipt_id=shared_id,
                horizon_metrics={4: {"mae": value}},
            )

        snapshot_id = f"snapshot-{suffix or 'shared'}"
        service_a.register_dataset_snapshot(dataset_rows(), dataset_snapshot_id=snapshot_id)
        version = f"1.1.0{suffix}"
        model_a, model_b = DEFAULT_MODEL_NAME, "forecast_b"
        calls = {
            "failed": (service_b, model_b, "register_backtest_receipt", math.nan),
            "passed": (service_a, model_a, "evaluate_backtest", 0.1),
        }
        second = "passed" if first == "failed" else "failed"
        first_repo = repo_b if first == "failed" else repo_a

        looked_up, resume = Event(), Event()
        lookup = first_repo.get_backtest_receipt_by_id

        def pause_first_lookup(receipt_id):
            found = lookup(receipt_id)
            if not looked_up.is_set():
                looked_up.set()
                assert resume.wait(10)
            return found

        monkeypatch.setattr(first_repo, "get_backtest_receipt_by_id", pause_first_lookup)
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner = pool.submit(submit, *calls[first])
            try:
                assert looked_up.wait(10), winner.exception(timeout=0)
                loser = pool.submit(submit, *calls[second])
                time.sleep(0.5)
                # The receipt ID stays reserved from lookup to save.
                assert not loser.done()
            finally:
                resume.set()
            registered = winner.result(timeout=20)
            with pytest.raises(LearningHubConflictError, match="different evidence"):
                loser.result(timeout=20)

        (event,) = audit.list_events(correlation_id=shared_id)
        assert event.event_id == registered.audit_event_id
        assert event.outcome == first
        winner_model, loser_model = calls[first][1], calls[second][1]
        for repo in (repo_a, repo_b):
            stored = repo.get_backtest_receipt_by_id(shared_id)
            assert (stored.model_name, stored.model_version) == (winner_model, version)
            assert stored.passed is (first == "passed")
            assert repo.get_backtest_receipt(winner_model, version).receipt_id == shared_id
            assert repo.get_backtest_receipt(loser_model, version) is None
        # The same evidence replays without another audit event.
        assert service_b.register_backtest_receipt(registered).audit_event_id == event.event_id
        assert len(audit.list_events(correlation_id=shared_id)) == 1
    finally:
        for engine in engines:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
def test_release_requires_latest_receipt_to_read_back_by_its_own_id(
    tmp_path, durable, release_type
):
    engine, _, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version
        mine = repo.get_backtest_receipt(name, version)
        # Earlier code let another model overwrite the shared receipt ID.
        other = replace(mine, model_name="forecast_b", status=ValidationStatus.FAILED)
        repo.save_backtest_receipt(other)
        assert repo.get_backtest_receipt(name, version) == mine
        release = _release_kwargs(name, version, release_type, "approval-shared-id")
        with pytest.raises(LearningHubError, match="does not read back as the same evidence"):
            _request_release(service, **release)
        assert repo.get_backtest_receipt(name, version) == mine
        assert repo.get_backtest_receipt_by_id(mine.receipt_id) == other

        fresh = _submit_backtest_via_entry(
            service,
            entry="evaluate_backtest",
            model_name=name,
            model_version=version,
            dataset_snapshot_id=candidate.dataset_snapshot_id,
            code_version=candidate.git_sha,
            decision_policy=policy,
            receipt_id="fresh-after-collision",
            horizon_metrics={4: {"mae": 0.0}},
        )
        decision = _request_release(service, **release)
        assert decision.backtest_receipt_id == fresh.receipt_id
        read_back = repo.get_backtest_receipt_by_id(decision.backtest_receipt_id)
        assert (read_back.model_name, read_back.model_version) == (name, version)
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_receipt_history_lists_the_same_on_both_backends(tmp_path, durable):
    engine, _, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        for receipt_id, version in (("one", "1.0.0"), ("two", "1.0.0"), ("three", "1.1.0")):
            service.register_backtest_receipt(_legacy_receipt(receipt_id, version))
        assert [r.receipt_id for r in repo.list_backtest_receipts(DEFAULT_MODEL_NAME)] == [
            "one",
            "two",
            "three",
        ]
        assert len(repo.list_backtest_receipts()) == 3
        assert repo.list_backtest_receipts("other-model") == []
    finally:
        if engine is not None:
            engine.close()


def test_constructing_the_repository_writes_nothing_until_receipts_are_used(tmp_path):
    engine = SqliteEngine(str(tmp_path / "lazy.db"))
    try:
        store = SqliteDocumentStore(engine)
        repo = DurableLearningHubRepository(store)
        assert repo.get_backtest_receipt(DEFAULT_MODEL_NAME, "1.0.0") is None
        assert engine.query("SELECT doc_id FROM durable_documents") == []

        # An empty tenant partition has nothing to convert.
        tenant_repo = DurableLearningHubRepository(TenantScopedDocumentStore(store, "tenant-a"))
        receipt = _legacy_receipt("tenant-receipt", "1.0.0")
        tenant_repo.save_backtest_receipt(receipt)
        assert tenant_repo.get_backtest_receipt_by_id("tenant-receipt") == receipt
        assert repo.get_backtest_receipt_by_id("tenant-receipt") is None

        # Writing a latest pointer first converts the legacy row it replaces.
        legacy_db = SqliteEngine(str(tmp_path / "lazy-legacy.db"))
        try:
            legacy_store = SqliteDocumentStore(legacy_db)
            only_pointer = _legacy_receipt("pointer-only", "1.0.0")
            legacy_store.put(
                _LEGACY_RECEIPTS,
                f"{DEFAULT_MODEL_NAME}:1.0.0",
                only_pointer,
                group_key=DEFAULT_MODEL_NAME,
            )
            legacy_repo = DurableLearningHubRepository(legacy_store)
            legacy_repo.save_backtest_receipt(_legacy_receipt("newer", "1.0.0"))
            assert legacy_repo.get_backtest_receipt_by_id("pointer-only") == only_pointer
            assert legacy_repo.get_backtest_receipt(DEFAULT_MODEL_NAME, "1.0.0").receipt_id == "newer"
        finally:
            legacy_db.close()
    finally:
        engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("read", ["latest", "by-id", "history"])
def test_mutating_a_receipt_read_back_cannot_rewrite_registered_evidence(tmp_path, durable, read):
    engine, audit_log, service, repo = _setup_backend_service(tmp_path, durable)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        name, version = candidate.model_name, candidate.version

        def submit(entry, receipt_id, value):
            return _submit_backtest_via_entry(
                service,
                entry=entry,
                model_name=name,
                model_version=version,
                dataset_snapshot_id=candidate.dataset_snapshot_id,
                code_version=candidate.git_sha,
                decision_policy=policy,
                receipt_id=receipt_id,
                horizon_metrics={4: {"mae": value}},
            )

        def read_back(receipt_id):
            copies = {
                "latest": repo.get_backtest_receipt(name, version),
                "by-id": repo.get_backtest_receipt_by_id(receipt_id),
                "history": next(
                    r for r in repo.list_backtest_receipts(name) if r.receipt_id == receipt_id
                ),
            }
            assert {r.receipt_id for r in copies.values()} == {receipt_id}
            return copies

        def rewrite_and_replay(receipt_id, value):
            stolen = read_back(receipt_id)[read]
            stolen.horizon_metrics[4]["mae"] = value
            stolen.metrics["w4_smape"] = 0.0
            stolen.calibration_summary["p80_coverage"] = 0.0
            with pytest.raises(LearningHubConflictError, match="different evidence"):
                service.register_backtest_receipt(stolen)
            assert len(audit_log.list_events(correlation_id=receipt_id)) == 1
            return read_back(receipt_id).values()

        submit("evaluate_backtest", "failed-1", math.nan)
        for stored in rewrite_and_replay("failed-1", math.inf):
            assert math.isnan(stored.horizon_metrics[4]["mae"])
            assert stored.metrics["w4_smape"] == 0.11
            assert not stored.passed
        for release_type in (ReleaseType.CANARY, ReleaseType.FULL):
            with pytest.raises(LearningHubError, match="backtest gate failed"):
                _request_release(
                    service, **_release_kwargs(name, version, release_type, f"f-{release_type}")
                )

        submit("register_backtest_receipt", "pass-2", 0.1)
        for stored in rewrite_and_replay("pass-2", 0.9):
            assert stored.horizon_metrics == {4: {"mae": 0.1}}
            assert stored.calibration_summary == {"p80_coverage": 0.82}
        # The object handed to the repository is not the stored one either.
        saved = repo.save_backtest_receipt(repo.get_backtest_receipt(name, version))
        saved.horizon_metrics[4]["mae"] = math.nan
        for release_type in (ReleaseType.CANARY, ReleaseType.FULL):
            decision = _request_release(
                service, **_release_kwargs(name, version, release_type, f"p-{release_type}")
            )
            assert decision.backtest_receipt_id == "pass-2"
        (event,) = audit_log.list_events(correlation_id="pass-2")
        evidence = repo.get_backtest_receipt_by_id("pass-2").to_dict()["horizon_metrics"]
        assert evidence == event.metadata["horizon_metrics"] == {"4": {"mae": 0.1}}
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("failing", ["audit", "save"])
def test_failed_registration_leaves_no_receipt_and_no_worm_record(
    tmp_path, monkeypatch, durable, failing
):
    worm_root = tmp_path / "worm"
    worm = LocalAppendOnlyWormSink(worm_root)
    engine = SqliteEngine(str(tmp_path / "atomic.db")) if durable else None
    repo = (
        DurableLearningHubRepository(SqliteDocumentStore(engine))
        if durable
        else InMemoryLearningHubRepository()
    )
    audit_log = (
        DurableAuditLog(engine, worm_sink=worm) if durable else InMemoryAuditLog(worm_sink=worm)
    )
    service, _ = _setup_service(repo, audit_log=audit_log)
    try:
        first = service.register_backtest_receipt(_legacy_receipt("first", "1.0.0"))
        records = sorted(worm_root.rglob("*.json"))

        def fail(*_args):
            raise OSError("storage unavailable")

        with monkeypatch.context() as broken:
            if failing == "audit":
                broken.setattr(worm, "write_audit_event", fail)
            else:
                broken.setattr(repo, "save_backtest_receipt", fail)
            with pytest.raises(OSError, match="storage unavailable"):
                service.register_backtest_receipt(_legacy_receipt("second", "1.0.0"))
        assert repo.get_backtest_receipt_by_id("second") is None
        assert repo.get_backtest_receipt(first.model_name, "1.0.0") == first
        assert [r.receipt_id for r in repo.list_backtest_receipts()] == ["first"]
        assert audit_log.list_events(correlation_id="second") == []
        assert sorted(worm_root.rglob("*.json")) == records

        retried = service.register_backtest_receipt(_legacy_receipt("second", "1.0.0"))
        (event,) = audit_log.list_events(correlation_id="second")
        assert event.event_id == retried.audit_event_id
        assert len(list(worm_root.rglob("*.json"))) == len(records) + 1
    finally:
        if engine is not None:
            engine.close()


def _connect_release_process(config: dict[str, str]):
    """One independent connection to shared durable state, as a process has."""
    engine = (
        SqliteEngine(config["database"])
        if config["backend"] == "sqlite"
        else PostgresEngine(
            os.environ["INTAKE_TEST_DATABASE_URL"],
            bootstrap=True,
            validate_schema=False,
            min_pool_size=1,
            max_pool_size=2,
        )
    )
    repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
    service = LearningHubService(
        repository=repository,
        registry=MlflowRegistryAdapter(repository, tracking_uri=config["tracking_uri"]),
        audit_log=DurableAuditLog(engine, worm_sink=LocalAppendOnlyWormSink(config["worm"])),
        # A lost process leaves no live lease, so recovery may claim its saga.
        release_lease_seconds=0.0,
    )
    return engine, service


def _release_process_config(tmp_path, backend: str) -> dict[str, str]:
    return {
        "backend": backend,
        "database": str(tmp_path / "release.db"),
        "tracking_uri": f"sqlite:///{tmp_path / 'mlflow.db'}",
        "worm": str(tmp_path / "worm"),
        # Unique per run: a shared test database keeps earlier models.
        "model_name": f"forecast_exit_{uuid4().hex}",
    }


_EXIT_CODE = 75


def _release_then_exit(config_json: str) -> None:
    """Child process: release 1.1.0 and exit without cleanup at ``exit_at``."""
    config = json.loads(config_json)
    exit_at = config["exit_at"]
    _, service = _connect_release_process(config)
    enable_model_publish(service, tenant_id="tenant-modeling")

    def exit_after(owner, method, matches):
        original = getattr(owner, method)

        def wrapped(*args, **kwargs):
            result = original(*args, **kwargs)
            if matches(*args, **kwargs):
                os._exit(_EXIT_CODE)
            return result

        setattr(owner, method, wrapped)

    if exit_at == "first-alias":
        exit_after(service.registry, "set_alias", lambda **_: True)
    elif exit_at == "release-audit":
        exit_after(
            service.audit_log,
            "record",
            lambda event: event.event_type == "learninghub.model_release.v1",
        )
    else:
        exit_after(
            service.repository,
            "save_release_saga",
            lambda saga: saga.state.value == exit_at and saga.attempt == 1,
        )
    release_type = ReleaseType(config["release_type"])
    _request_release(
        service, **_release_kwargs(config["model_name"], "1.1.0", release_type, "exit-release")
    )


@pytest.mark.parametrize("backend", ["sqlite", _POSTGRES_BACKEND])
@pytest.mark.parametrize(
    ("release_type", "exit_at", "checkpoint", "recovered_state"),
    [
        (ReleaseType.FULL, "INTENT_RECORDED", "INTENT_RECORDED", "COMPENSATED"),
        (ReleaseType.FULL, "MODEL_STATE_APPLIED", "MODEL_STATE_APPLIED", "COMPENSATED"),
        (ReleaseType.FULL, "first-alias", "MODEL_STATE_APPLIED", "COMPENSATED"),
        (ReleaseType.FULL, "ALIASES_APPLIED", "ALIASES_APPLIED", "COMPENSATED"),
        (ReleaseType.FULL, "release-audit", "ALIASES_APPLIED", "COMPENSATED"),
        (ReleaseType.FULL, "AUDIT_RECORDED", "AUDIT_RECORDED", "COMPENSATED"),
        (ReleaseType.FULL, "RECEIPT_RECORDED", "RECEIPT_RECORDED", "COMPLETED"),
        (ReleaseType.CANARY, "RECEIPT_RECORDED", "RECEIPT_RECORDED", "COMPLETED"),
    ],
)
def test_release_checkpoints_survive_process_exit(
    tmp_path, backend, release_type, exit_at, checkpoint, recovered_state
):
    config = _release_process_config(tmp_path, backend)
    name = config["model_name"]
    alias = ModelAlias.PRODUCTION if release_type is ReleaseType.FULL else ModelAlias.CANARY
    engine, service = _connect_release_process(config)
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = model_performance_policy_for_model(name)
        for version in ("1.0.0", "1.1.0"):
            prepare_candidate(service, version, model_name=name, decision_policy=policy)
        _request_release(service, **_release_kwargs(name, "1.0.0", ReleaseType.FULL, "first"))
        previous = service.repository.get_alias(name, alias)
    finally:
        engine.close()

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from modules.learninghub.tests import test_backtest_release_gate as gate; "
            "gate._release_then_exit(sys.argv[1])",
            json.dumps({**config, "exit_at": exit_at, "release_type": release_type.value}),
        ],
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert child.returncode == _EXIT_CODE, child.stderr

    engine, service = _connect_release_process(config)
    repo = service.repository
    try:
        (saga,) = repo.list_release_sagas(name, include_terminal=False)
        # Every checkpoint the lost process saw committed is still there.
        assert (saga.state.value, saga.attempt) == (checkpoint, 1)
        decided = exit_at == "RECEIPT_RECORDED"
        audited = decided or exit_at in {"release-audit", "AUDIT_RECORDED"}
        assert (repo.get_release_decision(saga.release_id) is not None) is decided
        release_event_id = saga.command["audit_event"].event_id

        def sql_events():
            return {
                row["event_id"]: row["sequence"]
                for row in engine.query("SELECT event_id, sequence FROM durable_audit_events")
            }

        def worm_events():
            envelopes = [
                json.loads(path.read_text(encoding="utf-8"))
                for path in Path(config["worm"]).rglob("*.json")
            ]
            return [(envelope["record_id"], envelope["sequence"]) for envelope in envelopes]

        assert (release_event_id in sql_events()) is audited

        (recovered,) = service.recover_incomplete_releases(release_id=saga.release_id)
        assert recovered.state.value == recovered_state
        completed = recovered_state == "COMPLETED"
        expected = "1.1.0" if completed else previous.version
        assert repo.get_alias(name, alias).version == expected
        assert service.registry.get_by_alias(model_name=name, alias=alias).version == expected
        decision = repo.get_release_decision(saga.release_id)
        assert (decision is not None) is completed
        if completed:
            assert decision.backtest_receipt_id == repo.get_backtest_receipt(name, "1.1.0").receipt_id
            assert decision.audit_event_id == release_event_id

        # SQL and WORM agree: no orphaned WORM object, no reused sequence.
        assert (release_event_id in sql_events()) is audited
        exported = worm_events()
        assert len({sequence for _, sequence in exported}) == len(exported)
        stored = sql_events()
        assert all(stored.get(event_id) == sequence for event_id, sequence in exported)
        assert (release_event_id in dict(exported)) is audited
        assert service.audit_log.verify_chain().ok
    finally:
        engine.close()


@pytest.mark.parametrize("backend", ["sqlite", _POSTGRES_BACKEND])
@pytest.mark.parametrize("release_type", [ReleaseType.FULL, ReleaseType.CANARY])
@pytest.mark.parametrize("interleaved", ["failed", "passed", "fenced"])
def test_another_connection_between_release_steps_stops_the_alias_switch(
    tmp_path, monkeypatch, backend, release_type, interleaved
):
    config = _release_process_config(tmp_path, backend)
    name = config["model_name"]
    alias = ModelAlias.PRODUCTION if release_type is ReleaseType.FULL else ModelAlias.CANARY
    engine_a, service_a = _connect_release_process(config)
    engine_b, service_b = _connect_release_process(config)
    try:
        enable_model_publish(service_a, tenant_id="tenant-modeling")
        policy = model_performance_policy_for_model(name)
        for version in ("1.0.0", "1.1.0"):
            candidate = prepare_candidate(
                service_a, version, model_name=name, decision_policy=policy
            )
        _request_release(service_a, **_release_kwargs(name, "1.0.0", ReleaseType.FULL, "first"))
        previous = service_a.repository.get_alias(name, alias)
        before = service_a.repository.get_model_version(name, "1.1.0")
        save_saga = service_a.repository.save_release_saga
        switched, interleavings = [], []

        def interleave_after_model_state(saga):
            saved = save_saga(saga)
            if saga.state is ReleaseSagaState.MODEL_STATE_APPLIED and not interleavings:
                if interleaved == "fenced":
                    interleavings.extend(
                        service_b.recover_incomplete_releases(release_id=saga.release_id)
                    )
                else:
                    interleavings.append(
                        _submit_backtest_via_entry(
                            service_b,
                            entry="evaluate_backtest",
                            model_name=name,
                            model_version="1.1.0",
                            dataset_snapshot_id=candidate.dataset_snapshot_id,
                            code_version=candidate.git_sha,
                            decision_policy=policy,
                            receipt_id=f"{name}-{interleaved}",
                            horizon_metrics={
                                4: {"mae": math.nan if interleaved == "failed" else 0.1}
                            },
                        )
                    )
            return saved

        monkeypatch.setattr(service_a.repository, "save_release_saga", interleave_after_model_state)
        set_alias = service_a.registry.set_alias
        monkeypatch.setattr(
            service_a.registry,
            "set_alias",
            lambda **kwargs: switched.append(kwargs) or set_alias(**kwargs),
        )
        with pytest.raises(LearningHubError) as rejected:
            _request_release(service_a, **_release_kwargs(name, "1.1.0", release_type, "second"))

        assert len(interleavings) == 1
        assert switched == []
        cause = str(rejected.value.__cause__)
        assert {
            "failed": "backtest gate failed",
            "passed": "superseded",
            "fenced": "fenced at token",
        }[interleaved] in cause
        for service in (service_a, service_b):
            stored = service.repository.get_alias(name, alias)
            remote = service.registry.get_by_alias(model_name=name, alias=alias)
            expected = previous.version if previous is not None else None
            assert getattr(stored, "version", None) == expected
            assert getattr(remote, "version", None) == expected
            assert service.repository.get_model_version(name, "1.1.0").stage is before.stage
        saga = service_b.repository.get_release_saga_by_idempotency(name, "second")
        assert saga.state is ReleaseSagaState.COMPENSATED
        assert service_b.repository.get_release_decision(saga.release_id) is None
        if interleaved != "fenced":
            latest = service_a.repository.get_backtest_receipt(name, "1.1.0")
            assert latest.receipt_id == interleavings[0].receipt_id
        if interleaved == "passed":
            decision = _request_release(
                service_a, **_release_kwargs(name, "1.1.0", release_type, "third")
            )
            assert decision.backtest_receipt_id == interleavings[0].receipt_id
            assert service_b.repository.get_alias(name, alias).version == "1.1.0"
    finally:
        engine_a.close()
        engine_b.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_passing_backtest_receipt_cannot_bypass_validation_model_or_version_binding(
    tmp_path: Path, durable: bool
) -> None:
    engine = SqliteEngine(str(tmp_path / "backtest-val-bind.db")) if durable else None
    try:
        repository = (
            DurableLearningHubRepository(SqliteDocumentStore(engine))
            if durable
            else InMemoryLearningHubRepository()
        )
        audit_log = DurableAuditLog(engine) if durable else InMemoryAuditLog()
        service, repository = _setup_service(repository, audit_log=audit_log)
        enable_model_publish(service, tenant_id="tenant-modeling")
        v1 = prepare_candidate(service, "1.0.0")
        v2 = prepare_candidate(service, "1.1.0")
        card_v1 = repository.get_model_card(v1.model_name, v1.version)
        val_v1 = repository.get_validation_run(card_v1.validation_run_id)
        val_v2_same_snap = replace(
            val_v1,
            validation_run_id="vr-v2-same-snapshot",
            model_version=v2.version,
        )
        assert repository.get_backtest_receipt(v1.model_name, v1.version).passed

        # Register path rejects another version's or model's validation run on same snapshot.
        foreign_val = replace(
            val_v1,
            validation_run_id="vr-foreign-backtest",
            model_name="other_model_name",
        )
        for bad_run, expected_error in (
            (val_v2_same_snap, "validation run version"),
            (foreign_val, "validation run model name"),
        ):
            with pytest.raises(LearningHubError, match=expected_error):
                service.register_model_version(
                    model_version=v1,
                    model_card=replace(card_v1, validation_run_id=bad_run.validation_run_id),
                    validation_run=bad_run,
                )

        # Even with a valid passing backtest receipt, release gate rejects mismatched validation run.
        repository.save_validation_run(val_v2_same_snap)
        repository.save_validation_run(foreign_val)
        for bad_run, expected_error in (
            (val_v2_same_snap, "validation run version"),
            (foreign_val, "validation run model name"),
        ):
            repository.save_model_card(
                replace(card_v1, validation_run_id=bad_run.validation_run_id)
            )
            with pytest.raises(LearningHubError, match=expected_error):
                _request_release(
                    service,
                    model_name=v1.model_name,
                    version=v1.version,
                    release_type=ReleaseType.FULL,
                    reason="mismatched validation run with passing backtest",
                    approval_id=f"approval-val-bind-{bad_run.validation_run_id}",
                    rollback_target=v1.version,
                    monitoring_window="48h",
                    success_criteria=("ok",),
                    fail_criteria=("fail",),
                )
            assert repository.get_release_revision(v1.model_name) == 0
            assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION) is None
        if durable:
            reopened = SqliteEngine(str(tmp_path / "backtest-val-bind.db"))
            try:
                reopened_repo = DurableLearningHubRepository(SqliteDocumentStore(reopened))
                assert reopened_repo.get_alias(v1.model_name, ModelAlias.PRODUCTION) is None
                assert reopened_repo.get_release_revision(v1.model_name) == 0
            finally:
                reopened.close()
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
def test_shadow_rejects_failed_backtest_while_qualified_auto_gate_passes(
    tmp_path: Path, durable: bool
) -> None:
    engine = SqliteEngine(str(tmp_path / "shadow-backtest.db")) if durable else None
    try:
        repository = (
            DurableLearningHubRepository(SqliteDocumentStore(engine))
            if durable
            else InMemoryLearningHubRepository()
        )
        audit_log = DurableAuditLog(engine) if durable else InMemoryAuditLog()
        service, repo = _setup_service(repository, audit_log=audit_log)
        enable_model_publish(service, tenant_id="tenant-modeling")
        policy = default_model_performance_drift_policy()
        failed_candidate = prepare_candidate(service, "1.0.0", decision_policy=policy)
        good_candidate = prepare_candidate(service, "1.1.0", decision_policy=policy)
        assert repo.get_backtest_receipt(failed_candidate.model_name, "1.0.0").passed

        # Re-evaluating the unreleased DEV candidate to FAILED supersedes its PASSED receipt.
        failed = service.evaluate_backtest(
            model_name=failed_candidate.model_name,
            model_version="1.0.0",
            dataset_snapshot_id=failed_candidate.dataset_snapshot_id,
            code_version=failed_candidate.git_sha,
            metrics={"normalized_mae": 0.90, "p80_coverage": 0.40},
            baseline_metrics={"normalized_mae": 0.20, "p80_coverage": 0.80},
            decision_policy=policy,
        )
        assert failed.status is ValidationStatus.FAILED

        card = repo.get_model_card(failed_candidate.model_name, "1.0.0")
        repo.save_model_card(
            replace(
                card,
                approvals=tuple(card.approvals)
                + (
                    ModelCardApproval(
                        approver="ml-owner", role="automated-validation-gate"
                    ),
                ),
            )
        )
        for requested_by, approved_by, approval_id in (
            ("ml-owner", "reviewer-a", "shadow-failed-human"),
            ("ml-owner", "ml-owner", "shadow-failed-auto"),
        ):
            with pytest.raises(LearningHubError, match="backtest gate failed"):
                _request_release(
                    service,
                    model_name=failed_candidate.model_name,
                    version="1.0.0",
                    release_type=ReleaseType.SHADOW,
                    reason="must reject failed retrain even for shadow",
                    approval_id=approval_id,
                    rollback_target=None,
                    monitoring_window="24h",
                    success_criteria=("ok",),
                    fail_criteria=("failed",),
                    requested_by=requested_by,
                    approved_by=approved_by,
                )
        assert repo.get_alias(failed_candidate.model_name, ModelAlias.SHADOW) is None

        # A separate qualified candidate still passes SHADOW with automated-validation-gate.
        good_card = repo.get_model_card(good_candidate.model_name, "1.1.0")
        repo.save_model_card(
            replace(
                good_card,
                approvals=tuple(good_card.approvals)
                + (
                    ModelCardApproval(
                        approver="ml-owner", role="automated-validation-gate"
                    ),
                ),
            )
        )
        decision = _request_release(
            service,
            model_name=good_candidate.model_name,
            version="1.1.0",
            release_type=ReleaseType.SHADOW,
            reason="qualified shadow automated gate",
            approval_id="shadow-qualified-auto",
            rollback_target=None,
            monitoring_window="24h",
            success_criteria=("ok",),
            fail_criteria=("drift",),
            requested_by="ml-owner",
            approved_by="ml-owner",
        )
        assert decision.release_type is ReleaseType.SHADOW
        assert repo.get_alias(good_candidate.model_name, ModelAlias.SHADOW).version == "1.1.0"
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("backend", ["in-memory", "sqlite", _POSTGRES_BACKEND])
@pytest.mark.parametrize("rebind_field", ["model_name", "model_version", "dataset_snapshot_id"])
def test_validation_run_id_rebind_rejected_atomically_across_backends(
    tmp_path: Path, backend: str, rebind_field: str
) -> None:
    from modules.learninghub.infrastructure.repositories import LearningHubReleaseConflict

    engine = None
    try:
        if backend == "in-memory":
            repo = InMemoryLearningHubRepository()
            audit_log = InMemoryAuditLog()
            service = LearningHubService(
                repository=repo, registry=MlflowRegistryAdapter(repo), audit_log=audit_log
            )
        else:
            config = _release_process_config(tmp_path, backend)
            engine, service = _connect_release_process(config)
            repo = service.repository
        model_name = (
            DEFAULT_MODEL_NAME if backend == "in-memory" else config["model_name"]
        )
        policy = model_performance_policy_for_model(model_name)
        candidate = prepare_candidate(
            service, "1.0.0", model_name=model_name, decision_policy=policy
        )
        orig_card = repo.get_model_card(model_name, "1.0.0")
        orig_run = repo.get_validation_run(orig_card.validation_run_id)
        assert orig_run is not None

        # Identical replay is idempotent.
        assert repo.save_validation_run(orig_run) == orig_run

        changes = {
            "model_name": {"model_name": "other_model_rebind"},
            "model_version": {"model_version": "9.9.9"},
            "dataset_snapshot_id": {"dataset_snapshot_id": "other-snapshot-rebind"},
        }[rebind_field]
        conflict_run = replace(orig_run, **changes)
        with pytest.raises(LearningHubReleaseConflict, match="already bound to"):
            repo.save_validation_run(conflict_run)
        assert repo.get_validation_run(orig_run.validation_run_id) == orig_run
    finally:
        if engine is not None:
            engine.close()
