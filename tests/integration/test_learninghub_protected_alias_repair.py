"""Protected alias repair needs a completed release, not a registered candidate.

All source data, signing identities and MLflow/SQLite files are owned synthetic
engineering fixtures. Raw alias writes deliberately inject historical drift;
they are not successful release authorization or production data evidence.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from mlflow.tracking import MlflowClient

from apps.api.app.routes.learninghub import create_learninghub_router
from models.model_ready.contracts import MODEL_SPECS
from models.shared_ml import LocalModelArtifactStore, ModelAlias
from modules.learninghub import (
    InMemoryLearningHubRepository,
    LearningHubError,
    LearningHubService,
    MlflowRegistryAdapter,
    ModelReleaseDecision,
    ReleaseSagaState,
    ReleaseType,
)
from modules.learninghub.application.release import AliasReconciliationReceipt
from shared.audit import InMemoryAuditLog
from shared.audit.worm import LocalAppendOnlyWormSink
from shared.auth.feature_flags import DEFAULT_FLAGS, FeatureFlagRegistry
from shared.infrastructure.persistence import (
    DurableAuditLog,
    DurableLearningHubRepository,
    SqliteDocumentStore,
    SqliteEngine,
)
from tests.integration._learninghub_fixtures import (
    model_performance_policy_for_model,
    prepare_candidate,
)
from tests.integration._model_publish_flag_fixture import enable_model_publish
from tests.integration._operation_flag_fixtures import new_operation_flags
from tests.integration.test_real_domain_operation_feature_flags import (
    MODEL_FLAG,
    _app,
    _disable,
    _enable,
    _release_body,
)
from tests.security.test_feature_flag_admin_authorization import _headers

MODEL = "forecast_revenue_interval"


@contextmanager
def _case(tmp_path, monkeypatch, *, model_name=MODEL):
    owner = FeatureFlagRegistry(dict(DEFAULT_FLAGS))
    repository = InMemoryLearningHubRepository()
    audit = InMemoryAuditLog()
    tracking_uri = "sqlite:///" + str(tmp_path / "own-alias-repair-mlflow.sqlite3")
    mlflow_artifacts = tmp_path / "own-alias-repair-mlflow-artifacts"
    mlflow_artifacts.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", tracking_uri)
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", tracking_uri)
    mlflow_client = MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri)
    mlflow_client.create_experiment(
        "oday-plus-learninghub",
        artifact_location=mlflow_artifacts.as_uri(),
    )
    registry = MlflowRegistryAdapter(
        repository,
        tracking_uri=tracking_uri,
        client=mlflow_client,
    )
    service = LearningHubService(repository=repository, registry=registry, audit_log=audit,
        artifact_store=LocalModelArtifactStore(tmp_path / "own-model-artifacts"),
        runtime_mode="poc", feature_flags=owner)
    policy = model_performance_policy_for_model(model_name)
    for version in ("1.0.0", "1.1.0", "1.2.0"):
        prepare_candidate(service, version, model_name=model_name, decision_policy=policy)
    app = _app(owner, audit, None, monkeypatch, tenant="synthetic-model-repair-tenant")
    app.include_router(create_learninghub_router(repository=repository, registry=registry,
        audit_log=audit, artifact_store=service.artifact_store,
        runtime_mode="poc", feature_flags=owner), prefix="/api/v1")
    with TestClient(app) as client:
        yield SimpleNamespace(owner=owner, repository=repository, registry=registry,
                              service=service, audit=audit, client=client)


def _raw_remote(case, version, *, model_name=MODEL, alias=ModelAlias.PRODUCTION):
    registered = case.registry._require_model_version(model_name, version)
    case.registry._require_client().set_registered_model_alias(
        model_name, alias.value, str(registered.version))


def _aliases(case, *, model_name=MODEL, alias=ModelAlias.PRODUCTION):
    remote = case.registry.get_by_alias(model_name=model_name, alias=alias)
    durable = case.repository.get_alias(model_name, alias)
    return (remote.version if remote else None, durable.version if durable else None)


def _complete_two_releases(case):
    _enable(case.client, MODEL_FLAG)
    for revision, version in enumerate(("1.0.0", "1.1.0")):
        response = case.client.post("/api/v1/learninghub/releases",
            json=_release_body(version, revision, "canonical-full-" + version, rollback="1.0.0"),
            headers=_headers("ml-owner"))
        assert response.status_code == 201
    _disable(case.client, MODEL_FLAG)
    assert _aliases(case) == ("1.1.0", "1.1.0")


def _repair(case, authority, *, key="synthetic-repair", revision=None,
            model_name=MODEL, alias=ModelAlias.PRODUCTION):
    return case.service.reconcile_alias(model_name=model_name, alias=alias,
        authority=authority, reason="Restore already committed canonical release projection",
        requested_by="synthetic-registry-operator", idempotency_key=key,
        expected_release_revision=case.repository.get_release_revision(model_name) if revision is None else revision)


@pytest.mark.parametrize("authority", ["remote", "durable"])
@pytest.mark.parametrize("flag_enabled", [False, True])
def test_registered_unreleased_target_cannot_be_promoted_by_alias_repair(tmp_path, monkeypatch, authority, flag_enabled):
    with _case(tmp_path, monkeypatch) as case:
        if flag_enabled:
            _enable(case.client, MODEL_FLAG)
        case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0" if authority == "remote" else "1.1.0")
        _raw_remote(case, "1.1.0" if authority == "remote" else "1.0.0")
        before = _aliases(case)
        revision = case.repository.get_release_revision(MODEL)
        with pytest.raises(LearningHubError, match="ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED"):
            _repair(case, authority)
        assert _aliases(case) == before
        assert case.repository.get_release_revision(MODEL) == revision
        assert case.repository.list_release_sagas(MODEL) == []
        assert not any(event.event_type == "learninghub.alias_reconciliation.v1" for event in case.audit.list_events())


@pytest.mark.parametrize("authority", ["remote", "durable"])
def test_current_completed_target_is_repairable_while_publish_flag_off_and_replay_is_readonly(tmp_path, monkeypatch, authority):
    with _case(tmp_path, monkeypatch) as case:
        _complete_two_releases(case)
        if authority == "remote":
            case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0")
        else:
            _raw_remote(case, "1.0.0")
        before_revision = case.repository.get_release_revision(MODEL)
        repaired = _repair(case, authority, revision=before_revision)
        assert repaired.resolved_version == "1.1.0"
        assert _aliases(case) == ("1.1.0", "1.1.0")
        assert case.owner.is_enabled(MODEL_FLAG) is False
        after_revision = case.repository.get_release_revision(MODEL)
        event_count = len(case.audit.list_events())
        replay = _repair(case, authority, revision=before_revision)
        assert replay == repaired
        assert case.repository.get_release_revision(MODEL) == after_revision
        assert len(case.audit.list_events()) == event_count


@pytest.mark.parametrize("authority", ["remote", "durable"])
def test_historical_approved_version_is_not_current_repair_authority(tmp_path, monkeypatch, authority):
    with _case(tmp_path, monkeypatch) as case:
        _complete_two_releases(case)
        if authority == "remote":
            _raw_remote(case, "1.0.0")
        else:
            case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0")
        before = _aliases(case)
        revision = case.repository.get_release_revision(MODEL)
        with pytest.raises(LearningHubError, match="ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED"):
            _repair(case, authority)
        assert _aliases(case) == before
        assert case.repository.get_release_revision(MODEL) == revision


@pytest.mark.parametrize("authority", ["remote", "durable"])
def test_actual_repair_source_cannot_substitute_new_target_after_canonical_preflight(tmp_path, monkeypatch, authority):
    with _case(tmp_path, monkeypatch) as case:
        _complete_two_releases(case)
        if authority == "remote":
            case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0")
        else:
            _raw_remote(case, "1.0.0")
        snapshots = _aliases(case)
        actual = case.registry._reconcile_alias_unsafe

        def interleave(*, model_name, alias, authority, expected_target_version, **kwargs):
            assert expected_target_version == "1.1.0"
            # A deliberate outside-writer fault between preflight and the
            # genuine primitive, not a mock of the guard or its result.
            if authority == "remote":
                _raw_remote(case, "1.2.0")
            else:
                case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.2.0")
            return actual(
                model_name=model_name,
                alias=alias,
                authority=authority,
                expected_target_version=expected_target_version,
                **kwargs,
            )

        monkeypatch.setattr(case.registry, "_reconcile_alias_unsafe", interleave)
        with pytest.raises(LearningHubError, match="failed and was compensated"):
            _repair(case, authority)
        assert _aliases(case) == snapshots
        assert not any(isinstance(receipt, AliasReconciliationReceipt)
                       for receipt in case.repository.list_release_decisions())
        assert case.owner.is_enabled(MODEL_FLAG) is False


def test_resolved_rollback_receipt_can_authorize_repair_without_recreating_request_fingerprint(tmp_path, monkeypatch):
    with _case(tmp_path, monkeypatch) as case:
        _complete_two_releases(case)
        rollback = _release_body("1.1.0", 2, "canonical-rollback", kind="ROLLBACK")
        rollback["rollback_target"] = None  # Original saga resolves its recorded prior target.
        response = case.client.post("/api/v1/learninghub/releases", json=rollback, headers=_headers("ml-owner"))
        assert response.status_code == 201 and response.json()["to_version"] == "1.0.0"
        case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.1.0")
        repaired = _repair(case, "remote", key="repair-real-rollback")
        assert repaired.resolved_version == "1.0.0"
        assert _aliases(case) == ("1.0.0", "1.0.0")
        assert case.owner.is_enabled(MODEL_FLAG) is False


def test_alias_repair_keeps_original_wrong_expected_revision_refusal_without_alias_write(tmp_path, monkeypatch):
    with _case(tmp_path, monkeypatch) as case:
        _complete_two_releases(case)
        case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0")
        before = _aliases(case)
        revision = case.repository.get_release_revision(MODEL)
        audit_count = len(case.audit.list_events())
        with pytest.raises(LearningHubError, match="revision"):
            _repair(case, "remote", revision=revision - 1)
        assert _aliases(case) == before
        assert case.repository.get_release_revision(MODEL) == revision
        assert len(case.audit.list_events()) == audit_count


def _assert_completed_anchor_triplet(case, decision):
    receipt = case.repository.get_release_decision(decision.release_id)
    saga = case.repository.get_release_saga(decision.release_id)
    assert isinstance(receipt, ModelReleaseDecision)
    assert receipt == decision
    assert receipt.executed_at is not None and receipt.executed_at.utcoffset() is not None
    assert saga.state is ReleaseSagaState.COMPLETED
    assert saga.decision == receipt == saga.command["decision"]
    assert saga.decision.executed_at == receipt.executed_at == saga.command["decision"].executed_at
    assert saga.command["requested_by"] == receipt.requested_by
    assert saga.command["approved_by"] == receipt.approved_by
    return receipt


def test_completed_release_and_rollback_keep_one_recorded_anchor_and_authorize_current_alias_repair(tmp_path, monkeypatch):
    with _case(tmp_path, monkeypatch) as case:
        _complete_two_releases(case)
        receipts = [row for row in case.repository.list_release_decisions()
                    if isinstance(row, ModelReleaseDecision)]
        assert len(receipts) == 2
        for receipt in receipts:
            _assert_completed_anchor_triplet(case, receipt)
        case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0")
        repaired_full = _repair(case, "remote", key="anchored-full-repair")
        assert repaired_full.resolved_version == "1.1.0"
        assert _aliases(case) == ("1.1.0", "1.1.0")
        revision = case.repository.get_release_revision(MODEL)
        rollback = _release_body("1.1.0", revision, "anchored-canonical-rollback", kind="ROLLBACK")
        rollback["rollback_target"] = None
        response = case.client.post("/api/v1/learninghub/releases", json=rollback, headers=_headers("ml-owner"))
        assert response.status_code == 201, response.text
        assert response.json()["to_version"] == "1.0.0"
        receipt = case.repository.get_release_decision(response.json()["release_id"])
        _assert_completed_anchor_triplet(case, receipt)
        before_release_replay = (len(case.repository.list_release_decisions()),
                                 len([e for e in case.audit.list_events() if e.event_type == "learninghub.model_release.v1"]),
                                 case.repository.get_release_revision(MODEL))
        replay = case.client.post("/api/v1/learninghub/releases", json=rollback, headers=_headers("ml-owner"))
        assert replay.status_code == 201, replay.text
        assert replay.json() == response.json()
        assert len(case.repository.list_release_decisions()) == before_release_replay[0]
        # HTTP authorization remains audited; compare actual business release events.
        assert len([e for e in case.audit.list_events() if e.event_type == "learninghub.model_release.v1"]) == before_release_replay[1]
        assert case.repository.get_release_revision(MODEL) == before_release_replay[2]
        _assert_completed_anchor_triplet(case, receipt)
        case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.1.0")
        before_repair_revision = case.repository.get_release_revision(MODEL)
        repaired_rollback = _repair(case, "remote", key="anchored-rollback-repair")
        assert repaired_rollback.resolved_version == "1.0.0"
        assert _aliases(case) == ("1.0.0", "1.0.0")
        after_repair = (case.repository.get_release_revision(MODEL), len(case.audit.list_events()))
        repeated = _repair(case, "remote", key="anchored-rollback-repair", revision=before_repair_revision)
        assert repeated == repaired_rollback
        assert (case.repository.get_release_revision(MODEL), len(case.audit.list_events())) == after_repair
        assert case.owner.is_enabled(MODEL_FLAG) is False


@pytest.mark.parametrize("changed_copy", ["saga-decision", "command-decision"])
def test_completed_anchor_mismatch_refuses_alias_repair_without_mutation(tmp_path, monkeypatch, changed_copy):
    with _case(tmp_path, monkeypatch) as case:
        _complete_two_releases(case)
        receipt = max((row for row in case.repository.list_release_decisions()
                       if isinstance(row, ModelReleaseDecision)), key=lambda row: row.release_revision)
        _assert_completed_anchor_triplet(case, receipt)
        saga = case.repository.get_release_saga(receipt.release_id)
        changed = replace(receipt, executed_at=receipt.executed_at + timedelta(seconds=1))
        if changed_copy == "saga-decision":
            case.repository.save_release_saga(saga.evolve(decision=changed))
        else:
            case.repository.save_release_saga(saga.evolve(command={**saga.command, "decision": changed}))
        case.repository.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0")
        before = (_aliases(case), case.repository.get_release_revision(MODEL),
                  len(case.repository.list_release_decisions()), len(case.audit.list_events()))
        with pytest.raises(LearningHubError, match="ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED"):
            _repair(case, "remote", key="timestamp-copy-mismatch-" + changed_copy)
        assert (_aliases(case), case.repository.get_release_revision(MODEL),
                len(case.repository.list_release_decisions()), len(case.audit.list_events())) == before
        assert case.repository.get_release_decision(receipt.release_id) == receipt
        assert case.owner.is_enabled(MODEL_FLAG) is False


class _PersistedReleaseInterrupted(BaseException):
    pass


@pytest.mark.parametrize(
    "crash_state",
    [ReleaseSagaState.RECEIPT_RECORDED, ReleaseSagaState.ALIASES_APPLIED],
)
def test_real_persisted_release_recovery_preserves_requester_and_records_distinct_operator(
    tmp_path, monkeypatch, crash_state,
):
    # Owned SQLite, actual OSS MLflow and local bytes/WORM are engineering
    # fixtures. Neither a PostgreSQL result nor an external delivery is implied.
    database = tmp_path / "owned-release.sqlite3"
    tracking_uri = "sqlite:///" + str(tmp_path / "owned-mlflow.sqlite3")
    mlflow_artifacts = tmp_path / "owned-mlflow-artifacts"
    mlflow_artifacts.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", tracking_uri)
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", tracking_uri)
    mlflow_client = MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri)
    mlflow_client.create_experiment(
        "oday-plus-learninghub",
        artifact_location=mlflow_artifacts.as_uri(),
    )
    artifacts = LocalModelArtifactStore(tmp_path / "owned-model-artifacts")
    worm_root = tmp_path / "owned-worm"
    engine = SqliteEngine(database)
    repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
    registry = MlflowRegistryAdapter(
        repository, tracking_uri=tracking_uri,
        client=mlflow_client,
    )
    service = LearningHubService(
        repository=repository, registry=registry, artifact_store=artifacts,
        audit_log=DurableAuditLog(engine, worm_sink=LocalAppendOnlyWormSink(worm_root)),
        runtime_mode="poc", worker_id="original-release-worker",
        release_lease_seconds=0.0, recover_on_startup=False,
    )
    try:
        enable_model_publish(service, tenant_id="tenant-modeling")
        for version in ("1.0.0", "1.1.0"):
            prepare_candidate(service, version)

        def release_command(version):
            return dict(
                model_name=MODEL, version=version, release_type=ReleaseType.FULL,
                reason="Persist the real governed release before an owned crash",
                approval_id="owned-recovery-approval-" + version,
                rollback_target="1.0.0", monitoring_window="48h",
                success_criteria=("canonical recovery stays verifiable",),
                fail_criteria=("receipt or actor provenance changes",),
                affected_modules=("ForecastOps",), requested_by="ml-owner",
                approved_by="reviewer-a", correlation_id="owned-recovery-" + version,
                expected_release_revision=repository.get_release_revision(MODEL),
                idempotency_key="owned-recovery-key-" + version,
            )

        service.request_release(**release_command("1.0.0"))
        interrupted_command = release_command("1.1.0")
        save_saga = repository.save_release_saga
        crashed = False

        def interrupt_after_real_persist(saga):
            nonlocal crashed
            saved = save_saga(saga)
            if saga.command.get("version") == "1.1.0" and saga.state is crash_state and not crashed:
                crashed = True
                raise _PersistedReleaseInterrupted(crash_state.value)
            return saved

        monkeypatch.setattr(repository, "save_release_saga", interrupt_after_real_persist)
        with pytest.raises(_PersistedReleaseInterrupted, match=crash_state.value):
            service.request_release(**interrupted_command)
        assert crashed
        orphaned_rows = repository.list_release_sagas(MODEL, include_terminal=False)
        assert len(orphaned_rows) == 1
        orphaned = orphaned_rows[0]
        assert orphaned.state is crash_state
        assert orphaned.lease_owner == "original-release-worker"
        assert not orphaned.lease_active()
        assert orphaned.command["requested_by"] == "ml-owner"
        assert "recovery_requested_by" not in orphaned.command
        recorded_before = repository.get_release_decision(orphaned.release_id)
        if crash_state is ReleaseSagaState.RECEIPT_RECORDED:
            assert recorded_before == orphaned.decision == orphaned.command["decision"]
            assert recorded_before.executed_at is not None
        else:
            assert recorded_before is None
    finally:
        engine.close()

    # A fresh durable owner and worker read the actual saved saga after the
    # interrupted engine closes; the original save method is never bypassed.
    reopened_engine = SqliteEngine(database)
    reopened = DurableLearningHubRepository(SqliteDocumentStore(reopened_engine))
    audit = DurableAuditLog(reopened_engine, worm_sink=LocalAppendOnlyWormSink(worm_root))
    flags, queue = new_operation_flags(reopened_engine)
    recovering = LearningHubService(
        repository=reopened,
        registry=MlflowRegistryAdapter(
            reopened, tracking_uri=tracking_uri,
            client=MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri),
        ),
        artifact_store=artifacts, audit_log=audit, feature_flags=flags, job_queue=queue,
        runtime_mode="poc", worker_id="different-recovery-worker",
        release_lease_seconds=0.0, recover_on_startup=False,
    )
    case = SimpleNamespace(repository=reopened, service=recovering, registry=recovering.registry, audit=audit)
    try:
        assert recovering.worker_id != orphaned.lease_owner
        recovered = recovering.recover_incomplete_releases(
            release_id=orphaned.release_id, requested_by="different-recovery-operator",
        )
        assert len(recovered) == 1
        terminal = reopened.get_release_saga(orphaned.release_id)
        assert recovered[0] == terminal
        assert terminal.command["requested_by"] == "ml-owner"
        assert terminal.command["recovery_requested_by"] == "different-recovery-operator"
        assert terminal.command["approved_by"] == "reviewer-a"
        assert terminal.request_fingerprint == orphaned.request_fingerprint
        assert terminal.idempotency_key == orphaned.idempotency_key
        assert terminal.fence_token == orphaned.fence_token + 1
        assert terminal.lease_owner is None and terminal.lease_expires_at is None
        compensation_events = [event for event in audit.list_events()
                               if event.event_type == "learninghub.model_release_compensation.v1"
                               and event.metadata.get("release_id") == orphaned.release_id]
        if crash_state is ReleaseSagaState.RECEIPT_RECORDED:
            assert terminal.state is ReleaseSagaState.COMPLETED
            receipt = _assert_completed_anchor_triplet(case, recorded_before)
            assert receipt.requested_by == "ml-owner" and receipt.approved_by == "reviewer-a"
            assert receipt.executed_at == recorded_before.executed_at
            assert terminal.audit_event_id == receipt.audit_event_id == orphaned.audit_event_id
            assert compensation_events == []
            before_replay = (reopened.get_release_revision(MODEL),
                             len(reopened.list_release_decisions()), len(audit.list_events()))
            assert recovering.request_release(**interrupted_command) == receipt
            assert (reopened.get_release_revision(MODEL),
                    len(reopened.list_release_decisions()), len(audit.list_events())) == before_replay
            reopened.set_alias(MODEL, ModelAlias.PRODUCTION, "1.0.0")
            assert _aliases(case) == ("1.1.0", "1.0.0")
            before_repair_revision = reopened.get_release_revision(MODEL)
            repaired = _repair(case, "remote", key="owned-recovery-repair")
            assert repaired.resolved_version == "1.1.0"
            assert _aliases(case) == ("1.1.0", "1.1.0")
            after_repair = (reopened.get_release_revision(MODEL), len(audit.list_events()))
            assert _repair(case, "remote", key="owned-recovery-repair", revision=before_repair_revision) == repaired
            assert (reopened.get_release_revision(MODEL), len(audit.list_events())) == after_repair
        else:
            assert terminal.state is ReleaseSagaState.COMPENSATED
            assert reopened.get_release_decision(orphaned.release_id) is None
            assert _aliases(case) == ("1.0.0", "1.0.0")
            assert len(compensation_events) == 1
            event = compensation_events[0]
            assert event.actor == "different-recovery-operator"
            assert event.action == "compensate_release" and event.outcome == "compensated"
            assert event.correlation_id == interrupted_command["correlation_id"]
            assert event.metadata["release_revision"] == orphaned.release_revision
            assert event.metadata["failed_audit_event_id"] == orphaned.command["audit_event"].event_id
        assert audit.verify_chain().ok
        assert list(worm_root.rglob("*.json"))
    finally:
        reopened_engine.close()


def _historical_model_release(case, monkeypatch, model_key, version, *, kind="FULL", key, rollback=None):
    spec = MODEL_SPECS[model_key]
    body = {
        **_release_body(
            version,
            case.repository.get_release_revision(spec.model_name),
            key,
            kind=kind,
            rollback=rollback or version,
        ),
        "model_name": spec.model_name,
    }
    if spec.production_release_enabled:
        response = case.client.post("/api/v1/learninghub/releases", json=body, headers=_headers("ml-owner"))
        assert response.status_code == 201, response.text
        return response.json()
    with monkeypatch.context() as history:
        history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
        response = case.client.post("/api/v1/learninghub/releases", json=body, headers=_headers("ml-owner"))
        assert response.status_code == 201, response.text
        payload = response.json()
    assert MODEL_SPECS[spec.key].production_release_enabled is False
    return payload


def _repair_state(case, model_name, alias):
    return (
        _aliases(case, model_name=model_name, alias=alias),
        case.repository.get_release_revision(model_name),
        tuple(case.repository.list_release_sagas(model_name)),
        tuple(case.repository.list_release_decisions()),
        tuple(case.audit.list_events()),
    )


@pytest.mark.parametrize("authority", ["remote", "durable"])
def test_disabled_model_previous_production_drift_cannot_be_repaired_to_unreleased_candidate(
    tmp_path, monkeypatch, authority,
):
    spec = MODEL_SPECS["sitescore"]
    model_name = spec.model_name
    alias = ModelAlias.PREVIOUS_PRODUCTION

    # Subcase A: single FULL release has no committed previous production version.
    with _case(tmp_path / "single", monkeypatch, model_name=model_name) as case:
        _enable(case.client, MODEL_FLAG)
        _historical_model_release(case, monkeypatch, "sitescore", "1.0.0", key="hist-single-full-1")
        _disable(case.client, MODEL_FLAG)
        if authority == "remote":
            _raw_remote(case, "1.1.0", model_name=model_name, alias=alias)
        else:
            case.repository.set_alias(model_name, alias, "1.1.0")
        before = _repair_state(case, model_name, alias)
        with pytest.raises(LearningHubError, match="ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED"):
            _repair(case, authority, key="prev-single-drift", model_name=model_name, alias=alias)
        assert _repair_state(case, model_name, alias) == before

    # Subcase B & C: 1.0.0 -> 1.1.0 -> repeated 1.1.0 FULL; previous production stays 1.0.0.
    with _case(tmp_path / "repeat", monkeypatch, model_name=model_name) as case:
        _enable(case.client, MODEL_FLAG)
        _historical_model_release(case, monkeypatch, "sitescore", "1.0.0", key="hist-full-1")
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.1.0", key="hist-full-2", rollback="1.0.0"
        )
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.1.0", key="hist-full-2-repeat", rollback="1.0.0"
        )
        _disable(case.client, MODEL_FLAG)
        assert _aliases(case, model_name=model_name, alias=alias) == ("1.0.0", "1.0.0")

        for drifted_version in ("1.2.0", "1.1.0"):
            if authority == "remote":
                _raw_remote(case, drifted_version, model_name=model_name, alias=alias)
            else:
                case.repository.set_alias(model_name, alias, drifted_version)
            before = _repair_state(case, model_name, alias)
            with pytest.raises(LearningHubError, match="ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED"):
                _repair(
                    case, authority,
                    key=f"prev-drift-{drifted_version}",
                    model_name=model_name, alias=alias,
                )
            assert _repair_state(case, model_name, alias) == before

        # Valid authority still holding 1.0.0 restores both projections and replays idempotently.
        valid_authority = "durable" if authority == "remote" else "remote"
        if authority == "remote":
            _raw_remote(case, "1.2.0", model_name=model_name, alias=alias)
            case.repository.set_alias(model_name, alias, "1.0.0")
        else:
            case.repository.set_alias(model_name, alias, "1.2.0")
            _raw_remote(case, "1.0.0", model_name=model_name, alias=alias)
        before_revision = case.repository.get_release_revision(model_name)
        repaired = _repair(
            case, valid_authority,
            key="prev-valid-repair", revision=before_revision,
            model_name=model_name, alias=alias,
        )
        assert repaired.resolved_version == "1.0.0"
        assert _aliases(case, model_name=model_name, alias=alias) == ("1.0.0", "1.0.0")
        after_repair = _repair_state(case, model_name, alias)
        replay = _repair(
            case, valid_authority,
            key="prev-valid-repair", revision=before_revision,
            model_name=model_name, alias=alias,
        )
        assert replay == repaired
        assert _repair_state(case, model_name, alias) == after_repair


@pytest.mark.parametrize("authority", ["remote", "durable"])
def test_disabled_model_shadow_alias_repair_requires_latest_committed_shadow_receipt(
    tmp_path, monkeypatch, authority,
):
    spec = MODEL_SPECS["sitescore"]
    model_name = spec.model_name
    alias = ModelAlias.SHADOW

    # Subcase A: no SHADOW receipt exists at all.
    with _case(tmp_path / "no-shadow", monkeypatch, model_name=model_name) as case:
        if authority == "remote":
            _raw_remote(case, "1.0.0", model_name=model_name, alias=alias)
        else:
            case.repository.set_alias(model_name, alias, "1.0.0")
        before = _repair_state(case, model_name, alias)
        with pytest.raises(LearningHubError, match="ALIAS_REPAIR_COMMITTED_RELEASE_REQUIRED"):
            _repair(case, authority, key="shadow-no-receipt", model_name=model_name, alias=alias)
        assert _repair_state(case, model_name, alias) == before

    # Subcase B: historical SHADOW receipt for 1.0.0 followed by FULL promotion of 1.0.0.
    with _case(tmp_path / "with-shadow", monkeypatch, model_name=model_name) as case:
        _enable(case.client, MODEL_FLAG)
        _historical_model_release(case, monkeypatch, "sitescore", "1.0.0", kind="SHADOW", key="hist-shadow-1")
        _historical_model_release(case, monkeypatch, "sitescore", "1.0.0", kind="FULL", key="hist-full-1")
        _disable(case.client, MODEL_FLAG)
        assert _aliases(case, model_name=model_name, alias=alias) == ("1.0.0", "1.0.0")

        if authority == "remote":
            _raw_remote(case, "1.1.0", model_name=model_name, alias=alias)
        else:
            case.repository.set_alias(model_name, alias, "1.1.0")
        before = _repair_state(case, model_name, alias)
        with pytest.raises(LearningHubError, match="ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED"):
            _repair(case, authority, key="shadow-wrong-candidate", model_name=model_name, alias=alias)
        assert _repair_state(case, model_name, alias) == before

        valid_authority = "durable" if authority == "remote" else "remote"
        before_revision = case.repository.get_release_revision(model_name)
        repaired = _repair(
            case, valid_authority,
            key="shadow-valid-repair", revision=before_revision,
            model_name=model_name, alias=alias,
        )
        assert repaired.resolved_version == "1.0.0"
        assert _aliases(case, model_name=model_name, alias=alias) == ("1.0.0", "1.0.0")
        after_repair = _repair_state(case, model_name, alias)
        replay = _repair(
            case, valid_authority,
            key="shadow-valid-repair", revision=before_revision,
            model_name=model_name, alias=alias,
        )
        assert replay == repaired
        assert _repair_state(case, model_name, alias) == after_repair


@pytest.mark.parametrize("authority", ["remote", "durable"])
def test_non_disabled_model_shadow_and_previous_production_alias_repair_unchanged(
    tmp_path, monkeypatch, authority,
):
    with _case(tmp_path, monkeypatch, model_name=MODEL) as case:
        _complete_two_releases(case)
        for alias, candidate in (
            (ModelAlias.SHADOW, "1.2.0"),
            (ModelAlias.PREVIOUS_PRODUCTION, "1.2.0"),
        ):
            if authority == "remote":
                _raw_remote(case, candidate, model_name=MODEL, alias=alias)
                case.repository.set_alias(MODEL, alias, "1.0.0")
            else:
                case.repository.set_alias(MODEL, alias, candidate)
                _raw_remote(case, "1.0.0", model_name=MODEL, alias=alias)
            repaired = _repair(
                case, authority,
                key=f"enabled-{alias.value}-{authority}",
                model_name=MODEL, alias=alias,
            )
            assert repaired.resolved_version == candidate
            assert _aliases(case, model_name=MODEL, alias=alias) == (candidate, candidate)


def _remote_snapshot(case, model_name: str):
    client = case.registry._require_client()
    return (
        dict(client.get_registered_model(model_name).aliases),
        tuple(
            sorted(
                (raw.version, raw.current_stage, dict(raw.tags), tuple(raw.aliases), raw.source)
                for raw in client.search_model_versions(f"name='{model_name}'")
            )
        ),
    )


@pytest.mark.parametrize("alias", [ModelAlias.SHADOW, ModelAlias.PREVIOUS_PRODUCTION])
@pytest.mark.parametrize("authority", ["remote", "durable"])
@pytest.mark.parametrize(
    "drift_kind",
    ["duplicate_artifact", "duplicate_lineage", "duplicate_identical", "single_mutated"],
)
def test_disabled_model_alias_repair_rejects_drifted_or_ambiguous_registry_target(
    tmp_path, monkeypatch, alias, authority, drift_kind,
):
    spec = MODEL_SPECS["sitescore"]
    model_name = spec.model_name
    with _case(tmp_path, monkeypatch, model_name=model_name) as case:
        _enable(case.client, MODEL_FLAG)
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.0.0", kind="SHADOW", key="reg-shadow-1"
        )
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.0.0", kind="FULL", key="reg-full-1"
        )
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.1.0", kind="FULL", key="reg-full-2", rollback="1.0.0"
        )
        _disable(case.client, MODEL_FLAG)

        client = case.registry._require_client()
        orig_raw = case.registry._require_model_version(model_name, "1.0.0")
        if drift_kind == "single_mutated":
            client.set_model_version_tag(
                model_name,
                str(orig_raw.version),
                "oday.model_version.dataset_snapshot_id",
                "mutated-snapshot-999",
            )
        else:
            rogue_tags = dict(orig_raw.tags)
            rogue_source = orig_raw.source
            if drift_kind == "duplicate_artifact":
                rogue_source = f"gs://rogue-artifacts/{model_name}/1.0.0/model"
                rogue_tags["oday.model_version.artifact_uri"] = rogue_source
            elif drift_kind == "duplicate_lineage":
                rogue_tags["oday.model_version.dataset_snapshot_id"] = "rogue-snapshot-999"
                rogue_tags["oday.model_version.source_run_id"] = "rogue-run-999"
            rogue_raw = client.create_model_version(
                name=model_name,
                source=rogue_source,
                run_id=orig_raw.run_id,
                tags=rogue_tags,
            )
            if authority == "remote":
                client.set_registered_model_alias(model_name, alias.value, str(rogue_raw.version))
            else:
                client.delete_registered_model_alias(model_name, alias.value)
        if drift_kind == "single_mutated" and authority == "durable":
            client.delete_registered_model_alias(model_name, alias.value)

        before = (_repair_state(case, model_name, alias), _remote_snapshot(case, model_name))
        with pytest.raises(LearningHubError, match="ALIAS_REPAIR_RELEASE_EVIDENCE_CONFLICT"):
            _repair(
                case,
                authority,
                key=f"reject-{alias.value}-{authority}-{drift_kind}",
                model_name=model_name,
                alias=alias,
            )
        assert (_repair_state(case, model_name, alias), _remote_snapshot(case, model_name)) == before


@pytest.mark.parametrize("authority", ["remote", "durable"])
def test_disabled_model_shadow_and_previous_repair_succeed_after_full_and_reapproval(
    tmp_path, monkeypatch, authority,
):
    spec = MODEL_SPECS["sitescore"]
    model_name = spec.model_name
    with _case(tmp_path, monkeypatch, model_name=model_name) as case:
        _enable(case.client, MODEL_FLAG)
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.0.0", kind="SHADOW", key="ok-shadow-1"
        )
        # Subsequent FULL updates governance tags on the exact same artifact.
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.0.0", kind="FULL", key="ok-full-1"
        )
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.1.0", kind="FULL", key="ok-full-2", rollback="1.0.0"
        )
        _disable(case.client, MODEL_FLAG)

        # Normal approval API updates model card approval (changes full card checksum).
        approved = case.client.post(
            f"/api/v1/learninghub/models/{model_name}/versions/1.0.0/approval",
            json={"decision": "approved"},
            headers=_headers("ml-owner"),
        )
        assert approved.status_code == 200, approved.text

        for alias in (ModelAlias.SHADOW, ModelAlias.PREVIOUS_PRODUCTION):
            if authority == "durable":
                case.registry._require_client().delete_registered_model_alias(
                    model_name, alias.value
                )
            else:
                case.repository.clear_alias(model_name, alias)
            repaired = _repair(
                case,
                authority,
                key=f"ok-repair-{alias.value}-{authority}",
                model_name=model_name,
                alias=alias,
            )
            assert repaired.resolved_version == "1.0.0"
            assert _aliases(case, model_name=model_name, alias=alias) == ("1.0.0", "1.0.0")


def test_alias_repair_fixture_ignores_external_mlflow_registry_uri_and_shared_artifacts(
    tmp_path, monkeypatch,
):
    from pathlib import Path

    shared_artifacts = Path("/tmp/model_artifacts").resolve()
    recorded_store_dirs: list[Path] = []
    recorded_writes: list[Path] = []
    orig_init = LocalModelArtifactStore.__init__
    orig_save = LocalModelArtifactStore.save_model_card

    def spy_init(self, base_dir=None):
        orig_init(self, base_dir)
        recorded_store_dirs.append(Path(self.base_dir).resolve())

    def spy_save(self, model_card, artifact_uri=None):
        saved = orig_save(self, model_card, artifact_uri=artifact_uri)
        recorded_writes.append(Path(saved).resolve())
        return saved

    monkeypatch.setattr(LocalModelArtifactStore, "__init__", spy_init)
    monkeypatch.setattr(LocalModelArtifactStore, "save_model_card", spy_save)

    external_registry = tmp_path / "external-registry.sqlite3"
    external_uri = f"sqlite:///{external_registry}"
    external_client = MlflowClient(tracking_uri=external_uri, registry_uri=external_uri)
    assert external_client.search_registered_models() == []
    assert external_client.search_model_versions("") == []

    monkeypatch.setenv("MLFLOW_REGISTRY_URI", external_uri)
    isolated_dir = tmp_path / "isolated"
    model_name = MODEL_SPECS["sitescore"].model_name
    with _case(isolated_dir, monkeypatch, model_name=model_name) as case:
        _enable(case.client, MODEL_FLAG)
        _historical_model_release(
            case, monkeypatch, "sitescore", "1.0.0", kind="SHADOW", key="ext-shadow-1"
        )
        _disable(case.client, MODEL_FLAG)

        approved = case.client.post(
            f"/api/v1/learninghub/models/{model_name}/versions/1.0.0/approval",
            json={"decision": "approved"},
            headers=_headers("ml-owner"),
        )
        assert approved.status_code == 200, approved.text

        case.registry._require_client().delete_registered_model_alias(
            model_name, ModelAlias.SHADOW.value
        )
        repaired = _repair(
            case,
            "durable",
            key="ext-repair-shadow",
            model_name=model_name,
            alias=ModelAlias.SHADOW,
        )
        assert repaired.resolved_version == "1.0.0"
        assert _aliases(case, model_name=model_name, alias=ModelAlias.SHADOW) == ("1.0.0", "1.0.0")

        expected_artifacts = (isolated_dir / "own-model-artifacts").resolve()
        assert recorded_store_dirs
        assert all(p.is_relative_to(isolated_dir.resolve()) for p in recorded_store_dirs)
        assert all(not p.is_relative_to(shared_artifacts) for p in recorded_store_dirs)
        assert recorded_writes
        assert all(p.is_relative_to(expected_artifacts) for p in recorded_writes)
        assert all(not p.is_relative_to(shared_artifacts) for p in recorded_writes)
        assert Path(case.service.artifact_store.base_dir).resolve() == expected_artifacts
        card_files = list(expected_artifacts.rglob("model_card.yaml"))
        assert len(card_files) == 3
        assert all(p.resolve().is_relative_to(expected_artifacts) for p in card_files)

        exp = case.registry._require_client().get_experiment_by_name("oday-plus-learninghub")
        assert exp is not None
        assert exp.artifact_location.startswith(
            (isolated_dir / "own-alias-repair-mlflow-artifacts").resolve().as_uri()
        )

    check_external = MlflowClient(tracking_uri=external_uri, registry_uri=external_uri)
    assert check_external.search_registered_models() == []
    assert check_external.search_model_versions("") == []


@pytest.mark.parametrize("alias", [ModelAlias.PRODUCTION, ModelAlias.CHAMPION])
@pytest.mark.parametrize("authority", ["durable", "remote"])
def test_enabled_model_alias_repair_after_reapproval_preserves_evidence_conflict_code(
    tmp_path, monkeypatch, alias, authority,
):
    from datetime import UTC, datetime

    from models.shared_ml import ModelCardApproval

    with _case(tmp_path, monkeypatch, model_name=MODEL) as case:
        _complete_two_releases(case)
        card = case.repository.get_model_card(MODEL, "1.1.0")
        case.repository.save_model_card(
            replace(
                card,
                approvals=(
                    *card.approvals,
                    ModelCardApproval(
                        approver="reviewer-reapproval",
                        role="release_owner",
                        decision="approved",
                        approved_at=datetime.now(UTC),
                    ),
                ),
            )
        )
        if authority == "durable":
            case.registry._require_client().delete_registered_model_alias(MODEL, alias.value)
        else:
            case.repository.clear_alias(MODEL, alias)

        before = _repair_state(case, MODEL, alias)
        with pytest.raises(LearningHubError, match="^ALIAS_REPAIR_RELEASE_EVIDENCE_CONFLICT$"):
            _repair(
                case,
                authority,
                key=f"enabled-reapproval-{alias.value}-{authority}",
                model_name=MODEL,
                alias=alias,
            )
        assert _repair_state(case, MODEL, alias) == before
