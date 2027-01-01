from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest

from models.shared_ml import (
    MetricThreshold,
    ModelAlias,
    ModelCardApproval,
    ModelStage,
    ModelVersion,
)
from modules.learninghub import (
    InMemoryLearningHubRepository,
    LearningHubConflictError,
    LearningHubError,
    LearningHubReleaseFenced,
    LearningHubService,
    MlflowRegistryAdapter,
    ModelReleaseDecision,
    MonitorStatus,
    RecommendedAction,
    ReleaseSagaState,
    ReleaseType,
    run_learninghub_release,
    run_learninghub_release_monitor,
)
from shared.audit import InMemoryAuditLog
from shared.audit.worm import LocalAppendOnlyWormSink
from shared.infrastructure.persistence import (
    DurableAuditLog,
    DurableLearningHubRepository,
    SqliteDocumentStore,
    SqliteEngine,
)
from shared.infrastructure.persistence.postgresql import PostgresEngine
from tests.integration._learninghub_fixtures import (
    DEFAULT_MODEL_NAME,
)
from tests.integration._learninghub_fixtures import (
    dataset_rows as _rows,
)
from tests.integration._learninghub_fixtures import (
    model_card as _model_card,
)
from tests.integration._learninghub_fixtures import (
    model_performance_policy_for_model as _policy_for_model,
)
from tests.integration._learninghub_fixtures import (
    model_version as _model_version,
)
from tests.integration._learninghub_fixtures import (
    prepare_candidate as _prepare_candidate,
)
from tests.integration._model_publish_flag_fixture import enable_model_publish


def _build_isolated_release_service(tmp_path, monkeypatch) -> LearningHubService:
    """Exercise real MLflow without ever inheriting a shared registry or artifact path."""
    from mlflow.tracking import MlflowClient

    from models.shared_ml import LocalModelArtifactStore

    tmp_path.mkdir(parents=True, exist_ok=True)
    uri = f"sqlite:///{tmp_path / 'release-mlflow.db'}"
    mlflow_artifacts = tmp_path / "mlflow-artifacts"
    mlflow_artifacts.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", uri)
    client = MlflowClient(tracking_uri=uri, registry_uri=uri)
    client.create_experiment(
        "oday-plus-learninghub",
        artifact_location=mlflow_artifacts.as_uri(),
    )
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(
        repository,
        tracking_uri=uri,
        client=client,
    )
    artifact_store = LocalModelArtifactStore(tmp_path / "model-artifacts")
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
        artifact_store=artifact_store,
    )
    enable_model_publish(service, tenant_id="tenant-modeling")
    return service


@pytest.fixture
def isolated_release_service(tmp_path, monkeypatch) -> LearningHubService:
    return _build_isolated_release_service(tmp_path, monkeypatch)


def _release_state(service: LearningHubService, model_name: str) -> dict:
    from shared.audit.policy import SECURITY_EVENT_TYPE

    repository = service.repository
    client = service.registry._require_client()
    return {
        "versions": tuple(repository.list_model_versions(model_name)),
        "aliases": {alias: repository.get_alias(model_name, alias) for alias in ModelAlias},
        "revision": repository.get_release_revision(model_name),
        "sagas": tuple(repository.list_release_sagas(model_name)),
        "decisions": tuple(repository.list_release_decisions()),
        # Keep the existing authorization audit obligation (including denied
        # requests and high-risk publish attempts); only release side effects
        # must be absent on rejection/replay.
        "audit": tuple(event for event in service.audit_log.list_events()
                       if event.event_type != SECURITY_EVENT_TYPE),
        "remote_aliases": dict(client.get_registered_model(model_name).aliases),
        "remote_versions": tuple(sorted(
            (raw.version, raw.current_stage, dict(raw.tags), tuple(raw.aliases))
            for raw in client.search_model_versions(f"name='{model_name}'")
        )),
    }


@pytest.mark.parametrize("model_key", ["sitescore", "listing_property_avm"])
@pytest.mark.parametrize("release_type", [ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL])
@pytest.mark.parametrize("entrypoint", ["service", "api"])
def test_disabled_model_release_has_no_effects(
    isolated_release_service, model_key, release_type, entrypoint,
) -> None:
    from models.model_ready.contracts import MODEL_SPECS
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    spec = MODEL_SPECS[model_key]
    service = isolated_release_service
    candidate = _prepare_candidate(
        service, "1.0.0", model_name=spec.model_name,
        decision_policy=_policy_for_model(spec.model_name),
    )
    # The synthetic fixture has passed validation/backtest and independent,
    # generic model approvals. None of those is real-label approval evidence.
    card = service.repository.get_model_card(spec.model_name, candidate.version)
    assert card.is_complete and card.is_approved
    assert service.repository.get_backtest_receipt(spec.model_name, candidate.version).passed
    # Caller-controlled claims must not override the canonical disable flag.
    service.register_model_version(
        model_version=candidate._replace(monitoring_config={"data_origin": "REAL"}),
        model_card=card,
        validation_run=service.repository.get_validation_run(card.validation_run_id),
    )
    body = _release_body(model_name=spec.model_name, release_type=release_type.value)
    client = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    before = _release_state(service, spec.model_name)
    message = f"{spec.key} production release is BLOCKED: {spec.production_block_reason}"
    if entrypoint == "service":
        with pytest.raises(LearningHubError, match=message):
            service.request_release(**{**body, "release_type": release_type, "requested_by": "ml-owner"})
    else:
        response = client.post(
            "/learninghub/releases", json=body,
            headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
        )
        assert response.status_code == 422, response.text
        assert message in response.json()["detail"]
        # The API caller sees which evidence is missing, for SiteScore only.
        gaps = response.json()["detail"].partition("; evidence gaps: ")[2]
        assert bool(gaps) is (model_key == "sitescore")
        if gaps:
            assert "MODEL_READY_RECEIPT_NOT_V2" in gaps
            assert "SITESCORE_LABEL_AUTHORITY_APPROVAL_MISSING" in gaps
            assert ("ROLLBACK_TARGET_" in gaps) is (release_type is not ReleaseType.SHADOW)
    assert _release_state(service, spec.model_name) == before


@pytest.mark.parametrize("entrypoint", ["service", "api"])
def test_disabled_model_preserves_historical_replay_and_safe_rollback(
    isolated_release_service, monkeypatch, entrypoint,
) -> None:
    from models.model_ready.contracts import MODEL_SPECS
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    service = isolated_release_service
    spec = MODEL_SPECS["sitescore"]
    for version in ("1.0.0", "2.0.0"):
        _prepare_candidate(service, version, model_name=spec.model_name)
    client = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")

    def request(body):
        if entrypoint == "service":
            return service.request_release(**{
                **body, "release_type": ReleaseType(body["release_type"]), "requested_by": "ml-owner",
            }).to_dict()
        response = client.post("/learninghub/releases", json=body, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    historical = []
    # Explicit pre-disable history, in this isolated fixture ONLY. This is not
    # real-label evidence or a current release approval. Restore the canonical
    # disabled contract before testing any present-day command.
    with monkeypatch.context() as history:
        history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
        for kind, version in (
            (ReleaseType.SHADOW, "1.0.0"), (ReleaseType.CANARY, "1.0.0"),
            (ReleaseType.FULL, "1.0.0"), (ReleaseType.FULL, "2.0.0"),
        ):
            body = _release_body(
                model_name=spec.model_name, version=version, release_type=kind.value,
                idempotency_key=f"history-{kind.value}-{version}",
                expected_release_revision=service.repository.get_release_revision(spec.model_name),
            )
            historical.append((body, request(body)))
    assert MODEL_SPECS[spec.key].production_release_enabled is False
    before = _release_state(service, spec.model_name)
    for body, receipt in historical:
        assert request(body) == receipt
    assert _release_state(service, spec.model_name) == before
    assert service.repository.get_alias(spec.model_name, ModelAlias.PRODUCTION).version == "2.0.0"

    # Reusing an old key with a changed actor/command is still a conflict, not
    # an exemption from the new-admission gate.
    body = {**historical[0][0], "reason": "changed command"}
    if entrypoint == "service":
        with pytest.raises(LearningHubConflictError, match="different release command"):
            request(body)
    else:
        response = client.post("/learninghub/releases", json=body, headers=headers)
        assert response.status_code == 409
    assert _release_state(service, spec.model_name) == before

    rollback = _release_body(
        model_name=spec.model_name, version="2.0.0", release_type="ROLLBACK",
        idempotency_key="safe-historical-rollback",
        expected_release_revision=service.repository.get_release_revision(spec.model_name),
    )
    receipt = request(rollback)
    assert receipt["to_version"] == "1.0.0"
    assert service.repository.get_alias(spec.model_name, ModelAlias.PRODUCTION).version == "1.0.0"
    after = _release_state(service, spec.model_name)
    assert request(rollback) == receipt
    assert _release_state(service, spec.model_name) == after

    # Historical alias projection repair is also not a candidate admission.
    service.registry._require_client().delete_registered_model_alias(
        spec.model_name, ModelAlias.PRODUCTION.value,
    )
    repaired = service.reconcile_alias(
        model_name=spec.model_name, alias=ModelAlias.PRODUCTION, authority="durable",
        reason="repair historical projection", requested_by="ml-owner",
        expected_release_revision=service.repository.get_release_revision(spec.model_name),
        idempotency_key="repair-historical-production",
    )
    assert repaired.resolved_version == "1.0.0"
    assert service.registry.get_by_alias(model_name=spec.model_name, alias=ModelAlias.PRODUCTION).version == "1.0.0"


def test_disabled_model_keeps_api_identity_scope_and_version_checks(isolated_release_service) -> None:
    from models.model_ready.contracts import MODEL_SPECS
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    service = isolated_release_service
    name = MODEL_SPECS["sitescore"].model_name
    _prepare_candidate(service, "1.0.0", model_name=name)
    client = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")
    before = _release_state(service, name)
    cases = [
        ({}, {}, 403, None),
        ({}, auth_headers(Role.OPERATOR_VIEWER), 403, None),
        ({"requested_by": "forged-owner"}, headers, 403, "UNTRUSTED_RELEASE_ACTOR"),
        ({"approved_by": "ml-owner"}, headers, 403, "MODEL_RELEASE_SELF_REVIEW"),
        ({"approved_by": "unrecorded-reviewer"}, headers, 422, "recorded model card approval"),
        ({"release_scope": "tenant", "tenant_id": "tenant-other"}, headers, 422, "global"),
        ({"version": "unknown"}, headers, 422, "unknown model version"),
        ({"idempotency_key": _OMIT}, headers, 428, "RELEASE_PRECONDITION_REQUIRED"),
    ]
    for overrides, actors, status, message in cases:
        response = client.post(
            "/learninghub/releases", json=_release_body(model_name=name, **overrides), headers=actors,
        )
        assert response.status_code == status, response.text
        if message:
            assert message in response.text
        assert _release_state(service, name) == before


@pytest.mark.parametrize("release_type", [ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL])
@pytest.mark.parametrize(
    "disable_at", ["intent", "model_state", "aliases_applied", "audit_recorded"]
)
def test_disabled_model_contract_is_rechecked_before_release_effects(
    isolated_release_service, monkeypatch, release_type, disable_at,
) -> None:
    from models.model_ready.contracts import MODEL_SPECS

    service = isolated_release_service
    spec = MODEL_SPECS["sitescore"]
    _prepare_candidate(service, "1.0.0", model_name=spec.model_name)
    before = _release_state(service, spec.model_name)
    # Simulate an intent admitted just before the canonical contract disabled
    # releases. The real execution path must recheck before each fenced effect
    # and before committing audit/receipt.
    monkeypatch.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
    execute = service._execute_release_saga
    save = service._save_saga

    target_state = {
        "model_state": ReleaseSagaState.MODEL_STATE_APPLIED,
        "aliases_applied": ReleaseSagaState.ALIASES_APPLIED,
        "audit_recorded": ReleaseSagaState.AUDIT_RECORDED,
    }.get(disable_at)

    def disable_before_execution(saga):
        monkeypatch.setitem(MODEL_SPECS, spec.key, spec)
        return execute(saga)

    def disable_after_state(saga, **changes):
        saved = save(saga, **changes)
        if target_state is not None and changes.get("state") is target_state:
            monkeypatch.setitem(MODEL_SPECS, spec.key, spec)
        return saved

    if disable_at == "intent":
        monkeypatch.setattr(service, "_execute_release_saga", disable_before_execution)
    else:
        monkeypatch.setattr(service, "_save_saga", disable_after_state)
    with pytest.raises(LearningHubError, match="compensated"):
        service.request_release(**{
            **_release_body(model_name=spec.model_name),
            "release_type": release_type, "requested_by": "ml-owner",
        })
    assert MODEL_SPECS[spec.key].production_release_enabled is False
    after = _release_state(service, spec.model_name)
    for field in ("versions", "aliases", "decisions", "remote_aliases", "remote_versions"):
        assert after[field] == before[field], field
    saga, = service.repository.list_release_sagas(spec.model_name)
    assert saga.state is ReleaseSagaState.COMPENSATED
    assert spec.production_block_reason in saga.last_error
    release_events = [
        event for event in service.audit_log.list_events()
        if event.event_type == "learninghub.model_release.v1"
    ]
    if disable_at in {"intent", "model_state", "aliases_applied"}:
        assert release_events == []
    else:
        compensation_events = [
            event for event in service.audit_log.list_events()
            if event.event_type == "learninghub.model_release_compensation.v1"
        ]
        assert len(compensation_events) == 1
        assert compensation_events[0].metadata["failed_audit_event_id"] == saga.audit_event_id


def test_disabled_model_rollback_rejects_drifted_previous_production_via_reconcile_api_and_service(
    isolated_release_service, monkeypatch,
) -> None:
    from models.model_ready.contracts import MODEL_SPECS
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    service = isolated_release_service
    spec = MODEL_SPECS["sitescore"]
    name = spec.model_name
    for version in ("1.0.0", "2.0.0", "3.0.0"):
        _prepare_candidate(
            service, version, model_name=name, decision_policy=_policy_for_model(name)
        )
    client = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")

    with monkeypatch.context() as history:
        history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
        for version in ("1.0.0", "2.0.0"):
            service.request_release(**{
                **_release_body(
                    model_name=name, version=version, release_type="FULL",
                    idempotency_key=f"hist-full-{version}",
                    expected_release_revision=service.repository.get_release_revision(name),
                ),
                "release_type": ReleaseType.FULL, "requested_by": "ml-owner",
            })
    assert MODEL_SPECS[spec.key].production_release_enabled is False

    def assert_rollback_rejected(version: str, target: str | None, tag: str) -> None:
        before = _release_state(service, name)
        body = _release_body(
            model_name=name, version=version, release_type="ROLLBACK",
            rollback_target=target,
            idempotency_key=f"rb-api-{tag}",
            expected_release_revision=service.repository.get_release_revision(name),
        )
        response = client.post("/learninghub/releases", json=body, headers=headers)
        assert response.status_code == 422, response.text
        assert spec.production_block_reason in response.json()["detail"]
        assert _release_state(service, name) == before

        with pytest.raises(LearningHubError, match=spec.production_block_reason):
            service.request_release(**{
                **_release_body(
                    model_name=name, version=version, release_type="ROLLBACK",
                    rollback_target=target,
                    idempotency_key=f"rb-svc-{tag}",
                    expected_release_revision=service.repository.get_release_revision(name),
                ),
                "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner",
            })
        assert _release_state(service, name) == before

    # 1. Remote PREVIOUS_PRODUCTION drifted to unreleased 3.0.0.
    raw_v3 = service.registry._require_model_version(name, "3.0.0")
    service.registry._require_client().set_registered_model_alias(
        name, ModelAlias.PREVIOUS_PRODUCTION.value, str(raw_v3.version),
    )
    before = _release_state(service, name)
    with pytest.raises(LearningHubError, match="ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED"):
        service.reconcile_alias(
            model_name=name, alias=ModelAlias.PREVIOUS_PRODUCTION, authority="remote",
            reason="drifted remote previous_production", requested_by="ml-owner",
            expected_release_revision=service.repository.get_release_revision(name),
            idempotency_key="reconcile-drifted-remote-prev",
        )
    assert _release_state(service, name) == before

    # 2. Durable PREVIOUS_PRODUCTION drifted to unreleased 3.0.0 (and both drifted).
    service.repository.set_alias(name, ModelAlias.PREVIOUS_PRODUCTION, "3.0.0")
    before = _release_state(service, name)
    with pytest.raises(LearningHubError, match="ALIAS_REPAIR_CURRENT_RELEASE_TARGET_REQUIRED"):
        service.reconcile_alias(
            model_name=name, alias=ModelAlias.PREVIOUS_PRODUCTION, authority="durable",
            reason="drifted durable previous_production", requested_by="ml-owner",
            expected_release_revision=service.repository.get_release_revision(name),
            idempotency_key="reconcile-drifted-durable-prev",
        )
    assert _release_state(service, name) == before
    assert_rollback_rejected("2.0.0", None, "drifted-none")
    assert_rollback_rejected("2.0.0", "3.0.0", "drifted-3")

    # 3. Corrupted/missing historical FULL receipt for 1.0.0 rejects rollback even if alias matches 1.0.0.
    service.repository.set_alias(name, ModelAlias.PREVIOUS_PRODUCTION, "1.0.0")
    raw_v1 = service.registry._require_model_version(name, "1.0.0")
    service.registry._require_client().set_registered_model_alias(
        name, ModelAlias.PREVIOUS_PRODUCTION.value, str(raw_v1.version),
    )
    v1_receipt = next(
        row for row in service.repository.list_release_decisions()
        if isinstance(row, ModelReleaseDecision)
        and row.model_name == name and row.to_version == "1.0.0"
    )
    service.repository.delete_release_decision(v1_receipt.release_id)
    assert_rollback_rejected("2.0.0", None, "missing-v1-receipt-none")
    assert_rollback_rejected("2.0.0", "1.0.0", "missing-v1-receipt-1")

    # 4. Single-release model with drifted durable PREVIOUS_PRODUCTION rejects rollback.
    single_name = MODEL_SPECS["listing_property_avm"].model_name
    single_spec = MODEL_SPECS["listing_property_avm"]
    for version in ("1.0.0", "2.0.0"):
        _prepare_candidate(
            service, version, model_name=single_name, decision_policy=_policy_for_model(single_name)
        )
    with monkeypatch.context() as history:
        history.setitem(
            MODEL_SPECS, single_spec.key, replace(single_spec, production_release_enabled=True)
        )
        service.request_release(**{
            **_release_body(
                model_name=single_name, version="1.0.0", release_type="FULL",
                idempotency_key="single-hist-full-1",
                expected_release_revision=service.repository.get_release_revision(single_name),
            ),
            "release_type": ReleaseType.FULL, "requested_by": "ml-owner",
        })
    service.repository.set_alias(single_name, ModelAlias.PREVIOUS_PRODUCTION, "2.0.0")
    single_before = _release_state(service, single_name)
    response = client.post(
        "/learninghub/releases",
        json=_release_body(
            model_name=single_name, version="1.0.0", release_type="ROLLBACK",
            rollback_target=None, idempotency_key="single-rb-api",
            expected_release_revision=service.repository.get_release_revision(single_name),
        ),
        headers=headers,
    )
    assert response.status_code == 422, response.text
    assert single_spec.production_block_reason in response.json()["detail"]
    assert _release_state(service, single_name) == single_before
    with pytest.raises(LearningHubError, match=single_spec.production_block_reason):
        service.request_release(**{
            **_release_body(
                model_name=single_name, version="1.0.0", release_type="ROLLBACK",
                rollback_target="2.0.0", idempotency_key="single-rb-svc",
                expected_release_revision=service.repository.get_release_revision(single_name),
            ),
            "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner",
        })
    assert _release_state(service, single_name) == single_before


class _DisabledReceiptInterrupted(BaseException):
    pass


def test_disabled_model_positive_consecutive_rollbacks_repeat_full_and_receipt_recorded_recovery(
    isolated_release_service, tmp_path, monkeypatch,
) -> None:
    from mlflow.tracking import MlflowClient

    from models.model_ready.contracts import MODEL_SPECS
    from models.shared_ml import LocalModelArtifactStore

    service = isolated_release_service
    spec = MODEL_SPECS["sitescore"]
    name = spec.model_name
    for version in ("1.0.0", "2.0.0"):
        _prepare_candidate(service, version, model_name=name, decision_policy=_policy_for_model(name))

    # Subcase A & B: 1.0.0 FULL -> 2.0.0 FULL -> repeat 2.0.0 FULL, then two consecutive rollbacks.
    with monkeypatch.context() as history:
        history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
        for key, version in (
            ("pos-full-1", "1.0.0"),
            ("pos-full-2", "2.0.0"),
            ("pos-full-2-repeat", "2.0.0"),
        ):
            service.request_release(**{
                **_release_body(
                    model_name=name, version=version, release_type="FULL",
                    rollback_target="1.0.0", idempotency_key=key,
                    expected_release_revision=service.repository.get_release_revision(name),
                ),
                "release_type": ReleaseType.FULL, "requested_by": "ml-owner",
            })
    assert MODEL_SPECS[spec.key].production_release_enabled is False

    rb1_cmd = {
        **_release_body(
            model_name=name, version="2.0.0", release_type="ROLLBACK",
            rollback_target=None, idempotency_key="pos-rb-1",
            expected_release_revision=service.repository.get_release_revision(name),
        ),
        "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner",
    }
    rb1 = service.request_release(**rb1_cmd)
    assert rb1.to_version == "1.0.0"
    assert service.repository.get_alias(name, ModelAlias.PRODUCTION).version == "1.0.0"
    assert service.repository.get_alias(name, ModelAlias.PREVIOUS_PRODUCTION).version == "2.0.0"

    rb2_cmd = {
        **_release_body(
            model_name=name, version="1.0.0", release_type="ROLLBACK",
            rollback_target=None, idempotency_key="pos-rb-2",
            expected_release_revision=service.repository.get_release_revision(name),
        ),
        "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner",
    }
    rb2 = service.request_release(**rb2_cmd)
    assert rb2.to_version == "2.0.0"
    assert service.repository.get_alias(name, ModelAlias.PRODUCTION).version == "2.0.0"
    assert service.repository.get_alias(name, ModelAlias.PREVIOUS_PRODUCTION).version == "1.0.0"

    before_replay = _release_state(service, name)
    assert service.request_release(**rb1_cmd) == rb1
    assert service.request_release(**rb2_cmd) == rb2
    assert _release_state(service, name) == before_replay

    # Subcase C: durable SQLite release interrupted at RECEIPT_RECORDED recovers/replays/repairs.
    database = tmp_path / "disabled-receipt-recovery.sqlite3"
    tracking_uri = f"sqlite:///{tmp_path / 'disabled-receipt-mlflow.sqlite3'}"
    mlflow_artifacts = tmp_path / "disabled-receipt-mlflow-artifacts"
    mlflow_artifacts.mkdir(parents=True, exist_ok=True)
    mlflow_client = MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri)
    mlflow_client.create_experiment(
        "oday-plus-learninghub",
        artifact_location=mlflow_artifacts.as_uri(),
    )
    artifacts = LocalModelArtifactStore(tmp_path / "disabled-receipt-artifacts")
    worm_root = tmp_path / "disabled-receipt-worm"
    engine = SqliteEngine(database)
    repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
    registry = MlflowRegistryAdapter(
        repository, tracking_uri=tracking_uri,
        client=mlflow_client,
    )
    durable_service = LearningHubService(
        repository=repository, registry=registry, artifact_store=artifacts,
        audit_log=DurableAuditLog(engine, worm_sink=LocalAppendOnlyWormSink(worm_root)),
        runtime_mode="poc", worker_id="original-disabled-worker",
        release_lease_seconds=0.0, recover_on_startup=False,
    )
    try:
        enable_model_publish(durable_service, tenant_id="tenant-modeling")
        _prepare_candidate(
            durable_service, "1.0.0", model_name=name, decision_policy=_policy_for_model(name)
        )
        cmd = {
            **_release_body(
                model_name=name, version="1.0.0", release_type="FULL",
                rollback_target="1.0.0", idempotency_key="durable-hist-receipt-1",
                expected_release_revision=repository.get_release_revision(name),
            ),
            "release_type": ReleaseType.FULL, "requested_by": "ml-owner",
        }
        save_saga = repository.save_release_saga
        interrupted = False

        def crash_at_receipt(saga):
            nonlocal interrupted
            saved = save_saga(saga)
            if saga.state is ReleaseSagaState.RECEIPT_RECORDED and not interrupted:
                interrupted = True
                raise _DisabledReceiptInterrupted("RECEIPT_RECORDED")
            return saved

        with monkeypatch.context() as history:
            history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
            history.setattr(repository, "save_release_saga", crash_at_receipt)
            with pytest.raises(_DisabledReceiptInterrupted):
                durable_service.request_release(**cmd)
        assert interrupted
        assert MODEL_SPECS[spec.key].production_release_enabled is False
        orphaned, = repository.list_release_sagas(name, include_terminal=False)
        assert orphaned.state is ReleaseSagaState.RECEIPT_RECORDED
        recorded = repository.get_release_decision(orphaned.release_id)
        assert recorded is not None
    finally:
        engine.close()

    reopened_engine = SqliteEngine(database)
    reopened_repo = DurableLearningHubRepository(SqliteDocumentStore(reopened_engine))
    reopened_audit = DurableAuditLog(reopened_engine, worm_sink=LocalAppendOnlyWormSink(worm_root))
    recovering = LearningHubService(
        repository=reopened_repo,
        registry=MlflowRegistryAdapter(
            reopened_repo, tracking_uri=tracking_uri,
            client=MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri),
        ),
        artifact_store=artifacts, audit_log=reopened_audit,
        runtime_mode="poc", worker_id="recovery-disabled-worker",
        release_lease_seconds=0.0, recover_on_startup=False,
    )
    try:
        recovered = recovering.recover_incomplete_releases(
            release_id=orphaned.release_id, requested_by="recovery-operator"
        )
        assert [s.state for s in recovered] == [ReleaseSagaState.COMPLETED]
        assert recovering.request_release(**cmd) == recorded
        recovering.registry._require_client().delete_registered_model_alias(
            name, ModelAlias.PRODUCTION.value
        )
        repaired = recovering.reconcile_alias(
            model_name=name, alias=ModelAlias.PRODUCTION, authority="durable",
            reason="repair committed historical release after recovery",
            requested_by="recovery-operator",
            expected_release_revision=reopened_repo.get_release_revision(name),
            idempotency_key="repair-after-receipt-recovery",
        )
        assert repaired.resolved_version == "1.0.0"
        assert recovering.registry.get_by_alias(
            model_name=name, alias=ModelAlias.PRODUCTION
        ).version == "1.0.0"
    finally:
        reopened_engine.close()


def test_non_disabled_model_rollback_behavior_unchanged(isolated_release_service) -> None:
    service = isolated_release_service
    name = DEFAULT_MODEL_NAME
    for version in ("1.0.0", "2.0.0"):
        _prepare_candidate(service, version, model_name=name, decision_policy=_policy_for_model(name))
    for key, version in (
        ("en-full-1", "1.0.0"),
        ("en-full-2", "2.0.0"),
        ("en-full-2-repeat", "2.0.0"),
    ):
        service.request_release(**{
            **_release_body(
                model_name=name, version=version, release_type="FULL",
                rollback_target="1.0.0", idempotency_key=key,
                expected_release_revision=service.repository.get_release_revision(name),
            ),
            "release_type": ReleaseType.FULL, "requested_by": "ml-owner",
        })
    rb1 = service.request_release(**{
        **_release_body(
            model_name=name, version="2.0.0", release_type="ROLLBACK",
            rollback_target=None, idempotency_key="en-rb-1",
            expected_release_revision=service.repository.get_release_revision(name),
        ),
        "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner",
    })
    assert rb1.to_version == "1.0.0"
    rb2 = service.request_release(**{
        **_release_body(
            model_name=name, version="1.0.0", release_type="ROLLBACK",
            rollback_target=None, idempotency_key="en-rb-2",
            expected_release_revision=service.repository.get_release_revision(name),
        ),
        "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner",
    })
    assert rb2.to_version == "2.0.0"


def _seed_sitescore_two_full_releases(service, monkeypatch):
    from models.model_ready.contracts import MODEL_SPECS

    spec = MODEL_SPECS["sitescore"]
    name = spec.model_name
    for version in ("1.0.0", "2.0.0"):
        _prepare_candidate(service, version, model_name=name, decision_policy=_policy_for_model(name))
    with monkeypatch.context() as history:
        history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
        for version in ("1.0.0", "2.0.0"):
            service.request_release(**{
                **_release_body(
                    model_name=name, version=version, release_type="FULL",
                    rollback_target="1.0.0", idempotency_key=f"seed-full-{version}",
                    expected_release_revision=service.repository.get_release_revision(name),
                ),
                "release_type": ReleaseType.FULL, "requested_by": "ml-owner",
            })
    assert MODEL_SPECS[spec.key].production_release_enabled is False
    return spec, name


@pytest.mark.parametrize("entrypoint", ["service", "api"])
def test_disabled_model_rollback_succeeds_after_reapproval_via_approval_api(
    isolated_release_service, monkeypatch, entrypoint,
) -> None:
    from modules.learninghub.application.release import _model_card_checksum
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    service = isolated_release_service
    _spec, name = _seed_sitescore_two_full_releases(service, monkeypatch)
    client = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    owner_headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")

    # Add a new governance approval and re-approve existing approver (changes full checksum).
    for subject in ("reviewer-c", "reviewer-a"):
        resp = client.post(
            f"/learninghub/models/{name}/versions/1.0.0/approval",
            json={"decision": "approved"},
            headers=auth_headers(Role.RELEASE_OWNER, subject=subject),
        )
        assert resp.status_code == 200, resp.text
    # Also update source model card approval timestamp/approver.
    resp_src = client.post(
        f"/learninghub/models/{name}/versions/2.0.0/approval",
        json={"decision": "approved"},
        headers=auth_headers(Role.RELEASE_OWNER, subject="reviewer-d"),
    )
    assert resp_src.status_code == 200, resp_src.text

    expected_card_checksum = _model_card_checksum(service.repository.get_model_card(name, "1.0.0"))
    prior_receipt = next(
        row for row in service.repository.list_release_decisions()
        if isinstance(row, ModelReleaseDecision) and row.model_name == name and row.to_version == "1.0.0"
    )
    assert expected_card_checksum != prior_receipt.model_card_checksum

    rb_body = _release_body(
        model_name=name,
        version="2.0.0",
        release_type="ROLLBACK",
        rollback_target=None,
        idempotency_key="reapproved-rollback",
        expected_release_revision=service.repository.get_release_revision(name),
    )
    if entrypoint == "service":
        receipt = service.request_release(
            **{**rb_body, "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner"}
        ).to_dict()
    else:
        api_resp = client.post("/learninghub/releases", json=rb_body, headers=owner_headers)
        assert api_resp.status_code == 201, api_resp.text
        receipt = api_resp.json()

    assert receipt["to_version"] == "1.0.0"
    assert receipt["model_card_checksum"] == expected_card_checksum
    assert service.repository.get_alias(name, ModelAlias.PRODUCTION).version == "1.0.0"
    assert service.repository.get_alias(name, ModelAlias.CHAMPION).version == "1.0.0"
    assert service.repository.get_alias(name, ModelAlias.PREVIOUS_PRODUCTION).version == "2.0.0"
    raw_v1 = service.registry._require_model_version(name, "1.0.0")
    assert raw_v1.tags["oday.model_version.model_card_checksum"] == expected_card_checksum

    # Idempotent replay remains read-only.
    after = _release_state(service, name)
    if entrypoint == "service":
        replay = service.request_release(
            **{**rb_body, "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner"}
        ).to_dict()
    else:
        replay_resp = client.post("/learninghub/releases", json=rb_body, headers=owner_headers)
        assert replay_resp.status_code == 201, replay_resp.text
        replay = replay_resp.json()
    assert replay == receipt
    assert _release_state(service, name) == after


@pytest.mark.parametrize("entrypoint", ["service", "api"])
@pytest.mark.parametrize(
    "case_kind",
    [
        "unapproved_target",
        "revoked_target_approval",
        "revoked_source_approval",
        "non_governance_approval",
        "snapshot_drift",
        "artifact_uri_drift",
    ],
)
def test_disabled_model_rollback_rejects_invalid_approval_or_immutable_drift_without_saga(
    isolated_release_service, monkeypatch, entrypoint, case_kind,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    service = isolated_release_service
    _spec, name = _seed_sitescore_two_full_releases(service, monkeypatch)
    client = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    owner_headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")

    card_v1 = service.repository.get_model_card(name, "1.0.0")
    mv_v1 = service.repository.get_model_version(name, "1.0.0")
    if case_kind == "unapproved_target":
        service.repository.save_model_card(replace(card_v1, approvals=()))
    elif case_kind == "revoked_target_approval":
        for subject in ("reviewer-a", "rollback-reviewer"):
            r = client.post(
                f"/learninghub/models/{name}/versions/1.0.0/approval",
                json={"decision": "rejected"},
                headers=auth_headers(Role.RELEASE_OWNER, subject=subject),
            )
            assert r.status_code == 200, r.text
    elif case_kind == "revoked_source_approval":
        r = client.post(
            f"/learninghub/models/{name}/versions/2.0.0/approval",
            json={"decision": "rejected"},
            headers=auth_headers(Role.RELEASE_OWNER, subject="reviewer-a"),
        )
        assert r.status_code == 200, r.text
    elif case_kind == "non_governance_approval":
        service.repository.save_model_card(
            replace(card_v1, approvals=(ModelCardApproval(approver="peer-b", role="peer-engineer"),))
        )
    elif case_kind == "snapshot_drift":
        service.repository.save_model_version(
            mv_v1._replace(dataset_snapshot_id="drifted-snapshot-999")
        )
    elif case_kind == "artifact_uri_drift":
        service.repository.save_model_version(
            mv_v1._replace(artifact_uri=f"gs://drifted-bucket/{name}/1.0.0/model")
        )

    before = _release_state(service, name)
    rb_body = _release_body(
        model_name=name,
        version="2.0.0",
        release_type="ROLLBACK",
        rollback_target=None,
        idempotency_key=f"neg-rb-{case_kind}-{entrypoint}",
        expected_release_revision=service.repository.get_release_revision(name),
    )
    if entrypoint == "service":
        with pytest.raises(LearningHubError):
            service.request_release(
                **{**rb_body, "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner"}
            )
    else:
        api_resp = client.post("/learninghub/releases", json=rb_body, headers=owner_headers)
        assert api_resp.status_code == 422, api_resp.text
    assert _release_state(service, name) == before


@pytest.mark.parametrize("entrypoint", ["service", "api"])
@pytest.mark.parametrize(
    "drift_kind",
    ["duplicate_artifact", "duplicate_lineage", "duplicate_identical", "single_mutated"],
)
def test_disabled_model_rollback_rejects_drifted_or_ambiguous_registry_target(
    isolated_release_service, monkeypatch, entrypoint, drift_kind,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    service = isolated_release_service
    spec, name = _seed_sitescore_two_full_releases(service, monkeypatch)
    client = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    owner_headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")

    mlflow_client = service.registry._require_client()
    orig_raw = service.registry._require_model_version(name, "1.0.0")
    if drift_kind == "single_mutated":
        mlflow_client.set_model_version_tag(
            name,
            str(orig_raw.version),
            "oday.model_version.dataset_snapshot_id",
            "mutated-snapshot-999",
        )
    else:
        rogue_tags = dict(orig_raw.tags)
        rogue_source = orig_raw.source
        if drift_kind == "duplicate_artifact":
            rogue_source = f"gs://rogue-bucket/{name}/1.0.0/model"
            rogue_tags["oday.model_version.artifact_uri"] = rogue_source
        elif drift_kind == "duplicate_lineage":
            rogue_tags["oday.model_version.dataset_snapshot_id"] = "rogue-snapshot-999"
            rogue_tags["oday.model_version.source_run_id"] = "rogue-run-999"
        mlflow_client.create_model_version(
            name=name,
            source=rogue_source,
            run_id=orig_raw.run_id,
            tags=rogue_tags,
        )

    before = _release_state(service, name)
    rb_body = _release_body(
        model_name=name,
        version="2.0.0",
        release_type="ROLLBACK",
        rollback_target=None,
        idempotency_key=f"rb-drift-{drift_kind}-{entrypoint}",
        expected_release_revision=service.repository.get_release_revision(name),
    )
    if entrypoint == "service":
        with pytest.raises(LearningHubError, match=spec.production_block_reason):
            service.request_release(
                **{**rb_body, "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner"}
            )
    else:
        api_resp = client.post("/learninghub/releases", json=rb_body, headers=owner_headers)
        assert api_resp.status_code == 422, api_resp.text
        assert spec.production_block_reason in api_resp.json()["detail"]
    assert _release_state(service, name) == before


def test_disabled_model_rollback_rejects_local_artifact_digest_drift(
    tmp_path, monkeypatch,
) -> None:
    from mlflow.tracking import MlflowClient

    from models.model_ready.contracts import MODEL_SPECS
    from models.shared_ml import InMemoryArtifactStore
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    spec = MODEL_SPECS["sitescore"]
    name = spec.model_name
    policy = _policy_for_model(name)

    fresh_dir = tmp_path / "digest-drift"
    fresh_dir.mkdir()
    fresh_uri = f"sqlite:///{fresh_dir / 'mlflow.db'}"
    fresh_mlflow_artifacts = fresh_dir / "mlflow-artifacts"
    fresh_mlflow_artifacts.mkdir()
    monkeypatch.setenv("MLFLOW_TRACKING_URI", fresh_uri)
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", fresh_uri)
    fresh_client = MlflowClient(tracking_uri=fresh_uri, registry_uri=fresh_uri)
    fresh_client.create_experiment(
        "oday-plus-learninghub",
        artifact_location=fresh_mlflow_artifacts.as_uri(),
    )
    repo = InMemoryLearningHubRepository()
    reg = MlflowRegistryAdapter(repo, tracking_uri=fresh_uri, client=fresh_client)
    store = InMemoryArtifactStore()
    svc = LearningHubService(
        repository=repo, registry=reg, audit_log=InMemoryAuditLog(), artifact_store=store,
    )
    enable_model_publish(svc, tenant_id="tenant-modeling")
    files = {}
    for version in ("1.0.0", "2.0.0"):
        p = fresh_dir / f"{version}.bin"
        p.write_bytes(f"authentic-{version}".encode())
        files[version] = p
        snap = svc.register_dataset_snapshot(_rows(), dataset_snapshot_id=f"{name}-dig-{version}")
        val = svc.validate_candidate(
            model_name=name,
            model_version=version,
            dataset_snapshot_id=snap.dataset_snapshot_id,
            metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
            thresholds=(
                MetricThreshold("w4_smape", max_value=0.12, warning_max_value=0.115),
                MetricThreshold("p80_coverage", min_value=0.80, warning_min_value=0.81),
                MetricThreshold("normalized_mae", max_value=0.35),
            ),
            calibration_summary={"p80_coverage": 0.82},
            decision_policy=policy,
        )
        svc.evaluate_backtest(
            model_name=name,
            model_version=version,
            dataset_snapshot_id=snap.dataset_snapshot_id,
            code_version="abc1234",
            metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
            thresholds=(
                MetricThreshold("w4_smape", max_value=0.12, warning_max_value=0.115),
                MetricThreshold("p80_coverage", min_value=0.80, warning_min_value=0.81),
                MetricThreshold("normalized_mae", max_value=0.35),
            ),
            decision_policy=policy,
            calibration_summary={"p80_coverage": 0.82},
        )
        svc.register_model_version(
            model_version=_model_version(version, snap.dataset_snapshot_id, model_name=name)._replace(
                artifact_uri=p.as_uri()
            ),
            model_card=_model_card(version, snap.dataset_snapshot_id, val.validation_run_id, model_name=name),
            validation_run=val,
        )

    with monkeypatch.context() as history:
        history.setitem(MODEL_SPECS, spec.key, replace(spec, production_release_enabled=True))
        for version in ("1.0.0", "2.0.0"):
            svc.request_release(**{
                **_release_body(
                    model_name=name, version=version, release_type="FULL",
                    rollback_target="1.0.0", idempotency_key=f"dig-full-{version}",
                    expected_release_revision=repo.get_release_revision(name),
                ),
                "release_type": ReleaseType.FULL, "requested_by": "ml-owner",
            })

    # Tamper local artifact bytes for 1.0.0 -> digest drift must reject rollback with zero saga.
    files["1.0.0"].write_bytes(b"tampered-bytes")
    before = _release_state(svc, name)
    api = _release_api_client(
        repo, reg, publish_enabled=True, artifact_store=store, audit_log=svc.audit_log,
    )
    rb_body = _release_body(
        model_name=name, version="2.0.0", release_type="ROLLBACK", rollback_target=None,
        idempotency_key="dig-rb-api", expected_release_revision=repo.get_release_revision(name),
    )
    api_resp = api.post(
        "/learninghub/releases", json=rb_body, headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner")
    )
    assert api_resp.status_code == 422, api_resp.text
    assert spec.production_block_reason in api_resp.json()["detail"]
    with pytest.raises(LearningHubError, match=spec.production_block_reason):
        svc.request_release(**{
            **rb_body, "idempotency_key": "dig-rb-svc",
            "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner",
        })
    assert _release_state(svc, name) == before


def test_isolated_release_fixture_binds_tracking_registry_and_tmp_artifacts(
    isolated_release_service, tmp_path,
) -> None:
    from pathlib import Path

    from models.model_ready.contracts import MODEL_SPECS

    service = isolated_release_service
    name = MODEL_SPECS["sitescore"].model_name
    _prepare_candidate(service, "1.0.0", model_name=name, decision_policy=_policy_for_model(name))

    assert Path(service.artifact_store.base_dir).resolve().is_relative_to(tmp_path.resolve())
    card_files = list(Path(service.artifact_store.base_dir).rglob("model_card.yaml"))
    assert len(card_files) == 1
    assert card_files[0].resolve().is_relative_to(tmp_path.resolve())

    client = service.registry._require_client()
    exp = client.get_experiment_by_name("oday-plus-learninghub")
    assert exp is not None
    assert exp.artifact_location.startswith((tmp_path / "mlflow-artifacts").resolve().as_uri())


def test_isolated_release_fixture_ignores_external_mlflow_registry_uri_and_shared_artifacts(
    tmp_path, monkeypatch,
) -> None:
    from pathlib import Path

    from mlflow.tracking import MlflowClient

    from models.model_ready.contracts import MODEL_SPECS
    from models.shared_ml import LocalModelArtifactStore
    from shared.auth import Role
    from tests.integration._authz import auth_headers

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
    service = _build_isolated_release_service(isolated_dir, monkeypatch)

    spec = MODEL_SPECS["sitescore"]
    name = spec.model_name
    _prepare_candidate(service, "1.0.0", model_name=name, decision_policy=_policy_for_model(name))

    api = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    approval_resp = api.post(
        f"/learninghub/models/{name}/versions/1.0.0/approval",
        json={"decision": "approved"},
        headers=auth_headers(Role.RELEASE_OWNER, subject="reviewer-ext"),
    )
    assert approval_resp.status_code == 200, approval_resp.text
    blocked_resp = api.post(
        "/learninghub/releases",
        json=_release_body(
            model_name=name,
            version="1.0.0",
            release_type="FULL",
            rollback_target="1.0.0",
            idempotency_key="ext-guard-blocked",
            expected_release_revision=service.repository.get_release_revision(name),
        ),
        headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
    )
    assert blocked_resp.status_code == 422, blocked_resp.text
    assert spec.production_block_reason in blocked_resp.json()["detail"]

    check_external = MlflowClient(tracking_uri=external_uri, registry_uri=external_uri)
    assert check_external.search_registered_models() == []
    assert check_external.search_model_versions("") == []

    expected_artifacts = (isolated_dir / "model-artifacts").resolve()
    assert recorded_store_dirs
    assert all(p.is_relative_to(isolated_dir.resolve()) for p in recorded_store_dirs)
    assert all(not p.is_relative_to(shared_artifacts) for p in recorded_store_dirs)
    assert recorded_writes
    assert all(p.is_relative_to(expected_artifacts) for p in recorded_writes)
    assert all(not p.is_relative_to(shared_artifacts) for p in recorded_writes)
    assert Path(service.artifact_store.base_dir).resolve() == expected_artifacts
    card_files = list(expected_artifacts.rglob("model_card.yaml"))
    assert len(card_files) == 1
    assert card_files[0].resolve().is_relative_to(expected_artifacts)

    exp = service.registry._require_client().get_experiment_by_name("oday-plus-learninghub")
    assert exp is not None
    assert exp.artifact_location.startswith((isolated_dir / "mlflow-artifacts").resolve().as_uri())


@pytest.mark.parametrize("entrypoint", ["service", "api"])
@pytest.mark.parametrize(
    "drifted_alias",
    [ModelAlias.PRODUCTION, ModelAlias.CHAMPION, ModelAlias.PREVIOUS_PRODUCTION],
)
def test_disabled_model_rollback_rejects_remote_only_alias_drift_without_writes(
    isolated_release_service, monkeypatch, entrypoint, drifted_alias,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    service = isolated_release_service
    spec, name = _seed_sitescore_two_full_releases(service, monkeypatch)
    _prepare_candidate(service, "3.0.0", model_name=name, decision_policy=_policy_for_model(name))

    client = service.registry._require_client()
    raw_v3 = service.registry._require_model_version(name, "3.0.0")
    client.set_registered_model_alias(name, drifted_alias.value, str(raw_v3.version))

    before = _release_state(service, name)
    api = _release_api_client(
        service.repository,
        service.registry,
        publish_enabled=True,
        artifact_store=service.artifact_store,
        audit_log=service.audit_log,
    )
    rb_body = _release_body(
        model_name=name,
        version="2.0.0",
        release_type="ROLLBACK",
        rollback_target="1.0.0",
        idempotency_key=f"remote-drift-{entrypoint}-{drifted_alias.value}",
        expected_release_revision=service.repository.get_release_revision(name),
    )
    if entrypoint == "service":
        with pytest.raises(LearningHubError, match=spec.production_block_reason) as exc_info:
            service.request_release(
                **{**rb_body, "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner"}
            )
        assert "alias precondition mismatch" in str(exc_info.value)
    else:
        resp = api.post(
            "/learninghub/releases",
            json=rb_body,
            headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
        )
        assert resp.status_code == 422, resp.text
        assert spec.production_block_reason in resp.json()["detail"]
        assert "alias precondition mismatch" in resp.json()["detail"]

    assert _release_state(service, name) == before

    # Reconcile the drifted remote alias back to match durable; rollback & replay succeed.
    expected_version = service.repository.get_alias(name, drifted_alias).version
    expected_raw = service.registry._require_model_version(name, expected_version)
    client.set_registered_model_alias(name, drifted_alias.value, str(expected_raw.version))
    valid_body = {
        **rb_body,
        "idempotency_key": f"valid-rb-after-reconcile-{entrypoint}-{drifted_alias.value}",
        "expected_release_revision": service.repository.get_release_revision(name),
    }
    if entrypoint == "service":
        receipt = service.request_release(
            **{**valid_body, "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner"}
        )
        replay = service.request_release(
            **{**valid_body, "release_type": ReleaseType.ROLLBACK, "requested_by": "ml-owner"}
        )
        assert replay == receipt
    else:
        ok_resp = api.post(
            "/learninghub/releases",
            json=valid_body,
            headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
        )
        assert ok_resp.status_code == 201, ok_resp.text
        replay_resp = api.post(
            "/learninghub/releases",
            json=valid_body,
            headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
        )
        assert replay_resp.status_code == 201, replay_resp.text
        assert replay_resp.json() == ok_resp.json()


def test_enabled_model_reregister_gs_version_adds_artifact_digest(
    isolated_release_service,
) -> None:
    service = isolated_release_service
    model_name = "forecast_revenue_interval"
    mv_no_sha = _model_version("1.0.0", "snap-gs-1", model_name=model_name)
    service.registry.register_model_version(mv_no_sha)

    digest = "sha256:" + "a" * 64
    mv_with_sha = replace(mv_no_sha, monitoring_config={"artifact_sha256": digest})
    updated = service.registry.register_model_version(mv_with_sha)
    assert updated.artifact_sha256 == digest


@pytest.mark.parametrize("mode", ["removed", "changed"])
def test_enabled_model_full_allows_removed_or_changed_undigested_file_artifact(
    tmp_path, monkeypatch, mode,
) -> None:
    from mlflow.tracking import MlflowClient

    from models.shared_ml import InMemoryArtifactStore, SegmentMetric

    uri = f"sqlite:///{tmp_path / 'file-art-mlflow.db'}"
    mlflow_artifacts = tmp_path / "mlflow-artifacts"
    mlflow_artifacts.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", uri)
    client = MlflowClient(tracking_uri=uri, registry_uri=uri)
    client.create_experiment("oday-plus-learninghub", artifact_location=mlflow_artifacts.as_uri())
    repo = InMemoryLearningHubRepository()
    reg = MlflowRegistryAdapter(repo, tracking_uri=uri, client=client)
    service = LearningHubService(
        repository=repo,
        registry=reg,
        audit_log=InMemoryAuditLog(),
        artifact_store=InMemoryArtifactStore(),
    )
    enable_model_publish(service, tenant_id="tenant-modeling")

    model_name = "forecast_revenue_interval"
    pol = _policy_for_model(model_name)
    art_path = tmp_path / f"model-{mode}.pkl"
    art_path.write_bytes(b"original-bytes")
    snap = service.register_dataset_snapshot(_rows(), dataset_snapshot_id=f"{model_name}-file-1.0.0")
    val = service.validate_candidate(
        model_name=model_name,
        model_version="1.0.0",
        dataset_snapshot_id=snap.dataset_snapshot_id,
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
        thresholds=(
            MetricThreshold("w4_smape", max_value=0.12, warning_max_value=0.115),
            MetricThreshold("p80_coverage", min_value=0.80, warning_min_value=0.81),
            MetricThreshold("normalized_mae", max_value=0.35),
        ),
        segment_metrics=(SegmentMetric("region", "north", {"w4_smape": 0.10}, 1),),
        calibration_summary={"p80_coverage": 0.82},
        decision_policy=pol,
    )
    service.evaluate_backtest(
        model_name=model_name,
        model_version="1.0.0",
        dataset_snapshot_id=snap.dataset_snapshot_id,
        code_version="abc1234",
        metrics={"w4_smape": 0.11, "p80_coverage": 0.82, "normalized_mae": 0.11},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78, "normalized_mae": 0.15},
        thresholds=(
            MetricThreshold("w4_smape", max_value=0.12, warning_max_value=0.115),
            MetricThreshold("p80_coverage", min_value=0.80, warning_min_value=0.81),
            MetricThreshold("normalized_mae", max_value=0.35),
        ),
        decision_policy=pol,
        calibration_summary={"p80_coverage": 0.82},
    )
    mv = replace(
        _model_version("1.0.0", snap.dataset_snapshot_id, model_name=model_name),
        artifact_uri=art_path.as_uri(),
    )
    mc = _model_card("1.0.0", snap.dataset_snapshot_id, val.validation_run_id, model_name=model_name)
    service.register_model_version(model_version=mv, model_card=mc, validation_run=val)

    if mode == "removed":
        art_path.unlink()
    else:
        art_path.write_bytes(b"modified-bytes")

    decision = service.request_release(
        model_name=model_name,
        version="1.0.0",
        release_type=ReleaseType.FULL,
        reason="enabled-file-full",
        approval_id="app-file-1",
        rollback_target="1.0.0",
        monitoring_window="7d",
        success_criteria=["ok"],
        fail_criteria=["bad"],
        requested_by="ml-owner",
        approved_by="reviewer-a",
        expected_release_revision=0,
        idempotency_key=f"enabled-file-{mode}",
    )
    assert decision.to_version == "1.0.0"
    assert all(
        saga.state is not ReleaseSagaState.COMPENSATION_FAILED
        for saga in service.repository.list_release_sagas(model_name)
    )


def test_enabled_model_full_allows_duplicate_identical_raw_versions(
    isolated_release_service,
) -> None:
    service = isolated_release_service
    model_name = "forecast_revenue_interval"
    _prepare_candidate(service, "1.0.0", model_name=model_name, decision_policy=_policy_for_model(model_name))
    client = service.registry._require_client()
    raw = service.registry._require_model_version(model_name, "1.0.0")
    client.create_model_version(
        name=model_name,
        source=raw.source,
        run_id=raw.run_id,
        tags=dict(raw.tags),
    )

    decision = service.request_release(
        model_name=model_name,
        version="1.0.0",
        release_type=ReleaseType.FULL,
        reason="enabled-dup-full",
        approval_id="app-dup-1",
        rollback_target="1.0.0",
        monitoring_window="7d",
        success_criteria=["ok"],
        fail_criteria=["bad"],
        requested_by="ml-owner",
        approved_by="reviewer-a",
        expected_release_revision=0,
        idempotency_key="enabled-dup-1",
    )
    assert decision.to_version == "1.0.0"
    assert all(
        saga.state is not ReleaseSagaState.COMPENSATION_FAILED
        for saga in service.repository.list_release_sagas(model_name)
    )


def test_enabled_model_full_allows_drifted_label_version_tag(
    isolated_release_service,
) -> None:
    service = isolated_release_service
    model_name = "forecast_revenue_interval"
    _prepare_candidate(service, "1.0.0", model_name=model_name, decision_policy=_policy_for_model(model_name))
    client = service.registry._require_client()
    raw = service.registry._require_model_version(model_name, "1.0.0")
    client.set_model_version_tag(
        model_name,
        str(raw.version),
        "oday.model_version.label_version",
        "drifted-label",
    )

    decision = service.request_release(
        model_name=model_name,
        version="1.0.0",
        release_type=ReleaseType.FULL,
        reason="enabled-label-drift-full",
        approval_id="app-lbl-1",
        rollback_target="1.0.0",
        monitoring_window="7d",
        success_criteria=["ok"],
        fail_criteria=["bad"],
        requested_by="ml-owner",
        approved_by="reviewer-a",
        expected_release_revision=0,
        idempotency_key="enabled-label-drift-1",
    )
    assert decision.to_version == "1.0.0"
    assert all(
        saga.state is not ReleaseSagaState.COMPENSATION_FAILED
        for saga in service.repository.list_release_sagas(model_name)
    )


def _request_release(service: LearningHubService, **kwargs) -> ModelReleaseDecision:
    kwargs.setdefault(
        "expected_release_revision",
        service.repository.get_release_revision(str(kwargs["model_name"])),
    )
    kwargs.setdefault("idempotency_key", str(kwargs["approval_id"]))
    # Release actors are always distinct: the requester never approves, and the
    # approver is the identity recorded on the model card.
    kwargs.setdefault("requested_by", "ml-owner")
    kwargs.setdefault("approved_by", "reviewer-a")
    return service.request_release(**kwargs)


@pytest.mark.parametrize("preview", [ReleaseType.SHADOW, ReleaseType.CANARY])
def test_preview_release_refuses_active_production_version(preview: ReleaseType) -> None:
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(repository=repository, registry=registry, audit_log=audit_log)
    enable_model_publish(service, tenant_id="tenant-modeling")
    current = _prepare_candidate(service, "1.0.0")
    _release_full(service, version=current.version, rollback_target=current.version)
    model = current.model_name
    old_revision = repository.get_release_revision(model)
    old_decisions = tuple(repository.list_release_decisions())
    old_events = tuple(audit_log.list_events())

    with pytest.raises(LearningHubError, match="requires a version other than current production"):
        _request_release(
            service,
            model_name=model,
            version=current.version,
            release_type=preview,
            reason="Current production must remain the champion during preview",
            approval_id=f"preview-current-{preview.value}",
            rollback_target=current.version,
            monitoring_window="24h",
            success_criteria=("production remains available",),
            fail_criteria=("production was moved to preview",),
        )

    assert repository.get_release_revision(model) == old_revision
    assert tuple(repository.list_release_decisions()) == old_decisions
    assert tuple(audit_log.list_events()) == old_events
    assert repository.get_alias(model, ModelAlias.PRODUCTION).version == current.version
    assert repository.get_model_version(model, current.version).stage is ModelStage.PRODUCTION
    assert registry.get_by_alias(model_name=model, alias=ModelAlias.PRODUCTION).stage is ModelStage.PRODUCTION
    preview_alias = ModelAlias.SHADOW if preview is ReleaseType.SHADOW else ModelAlias.CANARY
    assert repository.get_alias(model, preview_alias) is None


def test_learninghub_validates_releases_and_rolls_back_model_aliases() -> None:
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    service = LearningHubService(
        repository=repository,
        registry=MlflowRegistryAdapter(repository),
        audit_log=audit_log,
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")

    shadow = _request_release(
        service,
        model_name=v1.model_name,
        version=v1.version,
        release_type=ReleaseType.SHADOW,
        reason="run shadow predictions before promotion",
        approval_id="approval-shadow-001",
        rollback_target=None,
        monitoring_window="24h",
        success_criteria=("schema valid", "latency normal"),
        fail_criteria=("missing model card",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        correlation_id="corr-learninghub-1",
    )
    assert shadow.release_type is ReleaseType.SHADOW
    assert repository.get_alias(v1.model_name, ModelAlias.SHADOW).version == "1.0.0"

    _request_release(
        service,
        model_name=v1.model_name,
        version=v1.version,
        release_type=ReleaseType.FULL,
        reason="promote validated champion",
        approval_id="approval-full-001",
        rollback_target=v1.version,
        monitoring_window="48h",
        success_criteria=("smoke prediction passed",),
        fail_criteria=("p80 coverage below threshold",),
        affected_modules=("ForecastOps", "InterventionOps"),
        requested_by="ml-owner",
        correlation_id="corr-learninghub-2",
    )
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == "1.0.0"
    assert repository.get_alias(v1.model_name, ModelAlias.CHAMPION).version == "1.0.0"

    _request_release(
        service,
        model_name=v2.model_name,
        version=v2.version,
        release_type=ReleaseType.FULL,
        reason="better error and coverage than champion",
        approval_id="approval-full-002",
        rollback_target=v1.version,
        monitoring_window="48h",
        success_criteria=("smoke prediction passed", "model_version present in output"),
        fail_criteria=("coverage regression",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        correlation_id="corr-learninghub-3",
    )
    assert repository.get_alias(v2.model_name, ModelAlias.PRODUCTION).version == "1.1.0"
    assert repository.get_alias(v2.model_name, ModelAlias.PREVIOUS_PRODUCTION).version == "1.0.0"
    assert repository.get_model_version(v2.model_name, "1.1.0").stage is ModelStage.PRODUCTION

    rollback = run_learninghub_release(
        {
            "model_name": v2.model_name,
            "version": v2.version,
            "release_type": "ROLLBACK",
            "reason": "coverage watch window breached",
            "approval_id": "approval-rollback-001",
            "rollback_target": v1.version,
            "monitoring_window": "immediate",
            "success_criteria": ["alias points at previous model"],
            "fail_criteria": ["smoke prediction fails"],
            "affected_modules": ["ForecastOps"],
            "requested_by": "on-call",
            "approved_by": "reviewer-a",
            "correlation_id": "corr-learninghub-4",
            "expected_release_revision": repository.get_release_revision(v2.model_name),
            "idempotency_key": "approval-rollback-001",
        },
        service=service,
    )
    assert rollback.release_type is ReleaseType.ROLLBACK
    assert rollback.from_version == "1.1.0"
    assert rollback.to_version == "1.0.0"
    assert repository.get_alias(v2.model_name, ModelAlias.PRODUCTION).version == "1.0.0"
    assert repository.get_model_version(v2.model_name, "1.1.0").stage is ModelStage.ROLLED_BACK
    assert any(event.action == "rollback" for event in audit_log.list_events())


def test_governed_release_invokes_remote_mlflow_alias_updates() -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    candidate = _prepare_candidate(service, "1.0.0")
    client = registry._require_client()

    with patch.object(
        client,
        "set_registered_model_alias",
        wraps=client.set_registered_model_alias,
    ) as remote_set_alias:
        _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.SHADOW,
            reason="validate shadow alias projection",
            approval_id="approval-shadow-remote-001",
            rollback_target=None,
            monitoring_window="24h",
            success_criteria=("remote shadow alias resolves",),
            fail_criteria=("remote shadow alias is absent",),
        )
        _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=ReleaseType.FULL,
            reason="validate production alias projection",
            approval_id="approval-full-remote-001",
            rollback_target=candidate.version,
            monitoring_window="48h",
            success_criteria=("remote production alias resolves",),
            fail_criteria=("remote production alias is absent",),
        )

    invoked_aliases = {
        invocation.args[1]
        for invocation in remote_set_alias.call_args_list
        if invocation.args[0] == candidate.model_name
    }
    assert {
        ModelAlias.SHADOW.value,
        ModelAlias.PRODUCTION.value,
        ModelAlias.CHAMPION.value,
    } <= invoked_aliases
    assert (
        registry.get_by_alias(
            model_name=candidate.model_name,
            alias=ModelAlias.SHADOW,
        ).version
        == candidate.version
    )
    assert (
        registry.get_by_alias(
            model_name=candidate.model_name,
            alias=ModelAlias.PRODUCTION,
        ).version
        == candidate.version
    )


def test_full_alias_failure_restores_aliases_stages_and_model_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)
    v1_before = repository.get_model_version(v1.model_name, v1.version)
    v2_before = repository.get_model_version(v2.model_name, v2.version)
    decisions_before = tuple(repository.list_release_decisions())
    durable_set_alias = repository.set_alias
    failure_injected = False

    def fail_after_champion_write(
        model_name: str,
        alias: ModelAlias,
        version: str,
    ) -> ModelVersion:
        nonlocal failure_injected
        result = durable_set_alias(model_name, alias, version)
        if alias is ModelAlias.CHAMPION and not failure_injected:
            failure_injected = True
            raise RuntimeError("injected durable alias failure")
        return result

    monkeypatch.setattr(repository, "set_alias", fail_after_champion_write)

    with pytest.raises(
        LearningHubError,
        match="aliases, remote stages, and model metadata were compensated",
    ):
        _request_release(
            service,
            model_name=v2.model_name,
            version=v2.version,
            release_type=ReleaseType.FULL,
            reason="exercise alias compensation",
            approval_id="approval-full-compensation-001",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("aliases remain consistent",),
            fail_criteria=("durable alias write fails",),
        )

    assert failure_injected
    assert repository.get_model_version(v1.model_name, v1.version) == v1_before
    assert repository.get_model_version(v2.model_name, v2.version) == v2_before
    assert (
        registry._to_domain(registry._require_model_version(v1.model_name, v1.version)).stage
        is v1_before.stage
    )
    assert (
        registry._to_domain(registry._require_model_version(v2.model_name, v2.version)).stage
        is v2_before.stage
    )
    assert (
        repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version
    )
    assert repository.get_alias(v1.model_name, ModelAlias.CHAMPION).version == v1.version
    assert repository.get_alias(v1.model_name, ModelAlias.PREVIOUS_PRODUCTION) is None
    assert (
        registry.get_by_alias(
            model_name=v1.model_name,
            alias=ModelAlias.PRODUCTION,
        ).version
        == v1.version
    )
    assert (
        registry.get_by_alias(
            model_name=v1.model_name,
            alias=ModelAlias.CHAMPION,
        ).version
        == v1.version
    )
    assert (
        registry.get_by_alias(
            model_name=v1.model_name,
            alias=ModelAlias.PREVIOUS_PRODUCTION,
        )
        is None
    )
    assert tuple(repository.list_release_decisions()) == decisions_before


def test_rollback_alias_failure_restores_aliases_stages_and_model_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)
    _release_full(service, version=v2.version, rollback_target=v1.version)
    v1_before = repository.get_model_version(v1.model_name, v1.version)
    v2_before = repository.get_model_version(v2.model_name, v2.version)
    decisions_before = tuple(repository.list_release_decisions())
    durable_set_alias = repository.set_alias
    failure_injected = False

    def fail_after_champion_write(
        model_name: str,
        alias: ModelAlias,
        version: str,
    ) -> ModelVersion:
        nonlocal failure_injected
        result = durable_set_alias(model_name, alias, version)
        if (
            alias is ModelAlias.CHAMPION
            and version == v1.version
            and not failure_injected
        ):
            failure_injected = True
            raise RuntimeError("injected durable rollback alias failure")
        return result

    monkeypatch.setattr(repository, "set_alias", fail_after_champion_write)

    with pytest.raises(
        LearningHubError,
        match="aliases, remote stages, and model metadata were compensated",
    ):
        _request_release(
            service,
            model_name=v2.model_name,
            version=v2.version,
            release_type=ReleaseType.ROLLBACK,
            reason="exercise rollback compensation",
            approval_id="approval-rollback-compensation-001",
            rollback_target=v1.version,
            monitoring_window="immediate",
            success_criteria=("prior production state remains consistent",),
            fail_criteria=("durable rollback alias write fails",),
        )

    assert failure_injected
    assert repository.get_model_version(v1.model_name, v1.version) == v1_before
    assert repository.get_model_version(v2.model_name, v2.version) == v2_before
    assert (
        registry._to_domain(registry._require_model_version(v1.model_name, v1.version)).stage
        is v1_before.stage
    )
    assert (
        registry._to_domain(registry._require_model_version(v2.model_name, v2.version)).stage
        is v2_before.stage
    )
    for alias, expected_version in (
        (ModelAlias.PRODUCTION, v2.version),
        (ModelAlias.CHAMPION, v2.version),
        (ModelAlias.PREVIOUS_PRODUCTION, v1.version),
    ):
        assert repository.get_alias(v1.model_name, alias).version == expected_version
        assert (
            registry.get_by_alias(model_name=v1.model_name, alias=alias).version
            == expected_version
        )
    assert tuple(repository.list_release_decisions()) == decisions_before


def test_audit_failure_compensates_release_state_and_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=audit_log,
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)
    v1_before = repository.get_model_version(v1.model_name, v1.version)
    v2_before = repository.get_model_version(v2.model_name, v2.version)
    decisions_before = tuple(repository.list_release_decisions())
    revision_before = repository.get_release_revision(v1.model_name)
    durable_record = audit_log.record
    failure_injected = False

    def fail_release_audit_once(event):
        nonlocal failure_injected
        recorded = durable_record(event)
        if event.event_type == "learninghub.model_release.v1" and not failure_injected:
            failure_injected = True
            raise RuntimeError("injected audit write failure")
        return recorded

    monkeypatch.setattr(audit_log, "record", fail_release_audit_once)

    with pytest.raises(LearningHubError, match="durable receipt, aliases"):
        _release_full(service, version=v2.version, rollback_target=v1.version)

    assert failure_injected
    assert repository.get_release_revision(v1.model_name) == revision_before + 1
    assert tuple(repository.list_release_decisions()) == decisions_before
    assert repository.get_model_version(v1.model_name, v1.version) == v1_before
    assert repository.get_model_version(v2.model_name, v2.version) == v2_before
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == v1.version
    assert any(
        event.event_type == "learninghub.model_release_compensation.v1"
        for event in audit_log.list_events()
    )


def test_decision_failure_after_write_removes_receipt_and_compensates_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=audit_log,
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)
    v1_before = repository.get_model_version(v1.model_name, v1.version)
    v2_before = repository.get_model_version(v2.model_name, v2.version)
    decisions_before = tuple(repository.list_release_decisions())
    revision_before = repository.get_release_revision(v1.model_name)
    durable_save_decision = repository.save_release_decision
    failure_injected = False

    def fail_after_decision_write(decision):
        nonlocal failure_injected
        saved = durable_save_decision(decision)
        if decision.to_version == v2.version and not failure_injected:
            failure_injected = True
            raise RuntimeError("injected decision receipt failure")
        return saved

    monkeypatch.setattr(repository, "save_release_decision", fail_after_decision_write)

    with pytest.raises(LearningHubError, match="durable receipt, aliases"):
        _release_full(service, version=v2.version, rollback_target=v1.version)

    assert failure_injected
    assert repository.get_release_revision(v1.model_name) == revision_before + 1
    assert tuple(repository.list_release_decisions()) == decisions_before
    assert repository.get_model_version(v1.model_name, v1.version) == v1_before
    assert repository.get_model_version(v2.model_name, v2.version) == v2_before
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == v1.version
    compensation_events = [
        event
        for event in audit_log.list_events()
        if event.event_type == "learninghub.model_release_compensation.v1"
    ]
    assert len(compensation_events) == 1
    assert compensation_events[0].metadata["release_revision"] == revision_before + 1


def test_alias_read_is_side_effect_free_and_reconcile_is_explicit(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from models.shared_ml import LocalModelArtifactStore
    from shared.auth.feature_flags import DEFAULT_FLAGS, FeatureFlagRegistry
    from tests.integration.test_real_domain_operation_feature_flags import (
        MODEL_FLAG,
        _app,
        _disable,
        _enable,
    )

    # This callback alone owns one explicit flag policy and tracking database.
    # Registering a model is not a canonical production release approval.
    flags = FeatureFlagRegistry(dict(DEFAULT_FLAGS))
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository, tracking_uri="sqlite:///" + str(tmp_path / "own-existing-alias-fixture-mlflow.sqlite3"))
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
        artifact_store=LocalModelArtifactStore(tmp_path / "own-existing-alias-artifacts"),
        feature_flags=flags, runtime_mode="poc",
    )
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    with TestClient(_app(flags, service.audit_log, None, monkeypatch,
                         tenant="synthetic-existing-alias-tenant")) as admin:
        _enable(admin, MODEL_FLAG)
        _release_full(service, version=v1.version, rollback_target=v1.version)
        _release_full(service, version=v2.version, rollback_target=v1.version)
        _disable(admin, MODEL_FLAG)
    repair_start_revision = repository.get_release_revision(v1.model_name)
    repository.set_alias(v1.model_name, ModelAlias.PRODUCTION, v1.version)
    remote_v2 = registry._require_model_version(v2.model_name, v2.version)
    registry._require_client().set_registered_model_alias(
        v2.model_name,
        ModelAlias.PRODUCTION.value,
        str(remote_v2.version),
    )

    remote_read = registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    )
    assert remote_read.version == v2.version
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version

    reconciled_remote = service.reconcile_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
        authority="remote",
        reason="repair durable projection from MLflow",
        requested_by="registry-operator",
        expected_release_revision=repair_start_revision,
        idempotency_key="reconcile-remote-001",
    )
    assert reconciled_remote.resolved_version == v2.version
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v2.version
    replayed_remote = service.reconcile_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
        authority="remote",
        reason="repair durable projection from MLflow",
        requested_by="registry-operator",
        expected_release_revision=repair_start_revision,
        idempotency_key="reconcile-remote-001",
    )
    assert replayed_remote.release_id == reconciled_remote.release_id
    with pytest.raises(LearningHubError, match="different release command"):
        service.reconcile_alias(
            model_name=v1.model_name,
            alias=ModelAlias.PRODUCTION,
            authority="remote",
            reason="different reconciliation request",
            requested_by="registry-operator",
            expected_release_revision=repair_start_revision,
            idempotency_key="reconcile-remote-001",
        )

    # The old target can become current again only through the real existing
    # approved rollback operation, which remains available while the flag is off.
    _request_release(service, model_name=v2.model_name, version=v2.version,
        release_type=ReleaseType.ROLLBACK, reason="Canonical rollback before projection repair",
        approval_id="actual-rollback-before-durable-repair", rollback_target=v1.version,
        monitoring_window="48h", success_criteria=("restore approved model",),
        fail_criteria=("measured regression",))
    registry._require_client().set_registered_model_alias(
        v2.model_name, ModelAlias.PRODUCTION.value, str(remote_v2.version))
    repository.set_alias(v1.model_name, ModelAlias.PRODUCTION, v1.version)
    reconciled_durable = service.reconcile_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
        authority="durable",
        reason="repair MLflow projection from durable registry",
        requested_by="registry-operator",
        expected_release_revision=repository.get_release_revision(v1.model_name),
        idempotency_key="reconcile-durable-001",
    )
    assert reconciled_durable.resolved_version == v1.version
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == v1.version
    events = [
        event
        for event in service.audit_log.list_events()
        if event.event_type == "learninghub.alias_reconciliation.v1"
    ]
    assert len(events) == 2


def test_governed_alias_reconciliation_compensates_remote_and_durable_snapshots(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    from fastapi.testclient import TestClient

    from models.shared_ml import LocalModelArtifactStore
    from shared.auth.feature_flags import DEFAULT_FLAGS, FeatureFlagRegistry
    from tests.integration.test_real_domain_operation_feature_flags import (
        MODEL_FLAG,
        _app,
        _disable,
        _enable,
    )

    # This callback alone owns one explicit flag policy and tracking database.
    # Registering a model is not a canonical production release approval.
    flags = FeatureFlagRegistry(dict(DEFAULT_FLAGS))
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository, tracking_uri="sqlite:///" + str(tmp_path / "own-existing-alias-fixture-mlflow.sqlite3"))
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
        artifact_store=LocalModelArtifactStore(tmp_path / "own-existing-alias-artifacts"),
        feature_flags=flags, runtime_mode="poc",
    )
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    with TestClient(_app(flags, service.audit_log, None, monkeypatch,
                         tenant="synthetic-existing-alias-tenant")) as admin:
        _enable(admin, MODEL_FLAG)
        _release_full(service, version=v1.version, rollback_target=v1.version)
        _release_full(service, version=v2.version, rollback_target=v1.version)
        _disable(admin, MODEL_FLAG)
    repair_start_revision = repository.get_release_revision(v1.model_name)
    repository.set_alias(v1.model_name, ModelAlias.PRODUCTION, v1.version)
    remote_v2 = registry._require_model_version(v2.model_name, v2.version)
    registry._require_client().set_registered_model_alias(
        v2.model_name,
        ModelAlias.PRODUCTION.value,
        str(remote_v2.version),
    )
    reconcile = registry._reconcile_alias_unsafe

    def fail_after_reconciliation(**kwargs):
        reconcile(**kwargs)
        raise RuntimeError("injected reconciliation receipt failure")

    monkeypatch.setattr(registry, "_reconcile_alias_unsafe", fail_after_reconciliation)
    with pytest.raises(LearningHubError, match="failed and was compensated"):
        service.reconcile_alias(
            model_name=v1.model_name,
            alias=ModelAlias.PRODUCTION,
            authority="remote",
            reason="exercise governed compensation",
            requested_by="registry-operator",
            expected_release_revision=repair_start_revision,
            idempotency_key="reconcile-compensation-001",
        )

    assert repository.get_alias(
        v1.model_name,
        ModelAlias.PRODUCTION,
    ).version == v1.version
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == v2.version
    saga = repository.get_release_saga_by_idempotency(
        v1.model_name,
        "reconcile-compensation-001",
    )
    assert saga is not None
    assert saga.state is ReleaseSagaState.COMPENSATED


def test_release_idempotency_revision_global_scope_and_approval_tags() -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    command = {
        "model_name": v1.model_name,
        "version": v1.version,
        "release_type": ReleaseType.FULL,
        "reason": "governed global promotion",
        "approval_id": "approval-idempotent-001",
        "rollback_target": v1.version,
        "monitoring_window": "48h",
        "success_criteria": ("runtime resolves approval",),
        "fail_criteria": ("approval tag missing",),
        "approved_by": "reviewer-a",
        "expected_release_revision": 0,
        "idempotency_key": "release-idempotent-001",
    }

    first = service.request_release(**command)
    replay = service.request_release(
        **{**command, "correlation_id": "retry-after-lost-response"}
    )

    assert replay.release_id == first.release_id
    assert len(repository.list_release_decisions()) == 1
    assert repository.get_release_revision(v1.model_name) == 1
    runtime_version = registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    )
    assert runtime_version is not None
    assert runtime_version.approved_by == "reviewer-a"
    assert runtime_version.approved_at is not None
    assert runtime_version.monitoring_config["release_scope"] == "global"

    with pytest.raises(LearningHubError, match="different release command"):
        service.request_release(**{**command, "reason": "different command"})
    with pytest.raises(LearningHubError, match="production model aliases are global"):
        service.request_release(
            **{
                **command,
                "idempotency_key": "tenant-release-001",
                "release_scope": "tenant",
                "tenant_id": "tenant-a",
            }
        )


def test_release_worker_requires_revision_and_idempotency_binding() -> None:
    service = LearningHubService()
    payload = {
        "model_name": "forecast_revenue_interval",
        "version": "1.0.0",
        "release_type": "FULL",
        "reason": "must remain bound",
        "approval_id": "approval-worker-binding-001",
        "rollback_target": "1.0.0",
    }
    with pytest.raises(ValueError, match="expected_release_revision"):
        run_learninghub_release(payload, service=service)
    with pytest.raises(ValueError, match="idempotency_key"):
        run_learninghub_release(
            {**payload, "expected_release_revision": 0},
            service=service,
        )
    bound = {
        **payload,
        "expected_release_revision": 0,
        "idempotency_key": "approval-worker-binding-001",
    }
    with pytest.raises(ValueError, match="requested_by"):
        run_learninghub_release(bound, service=service)
    with pytest.raises(ValueError, match="approved_by"):
        run_learninghub_release({**bound, "requested_by": "ml-owner"}, service=service)


def test_rollback_rejects_stale_command_and_produces_one_production_version() -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    never_production = _prepare_candidate(service, "1.2.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)

    with pytest.raises(LearningHubError, match="approved previous production version"):
        _request_release(
            service,
            model_name=v1.model_name,
            version=v1.version,
            release_type=ReleaseType.ROLLBACK,
            reason="a first production release has no predecessor",
            approval_id="approval-rollback-no-previous",
            rollback_target=v2.version,
            monitoring_window="immediate",
            success_criteria=("current alias remains",),
            fail_criteria=("new model became production",),
        )
    assert repository.get_alias(v1.model_name, ModelAlias.PREVIOUS_PRODUCTION) is None
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version

    _release_full(service, version=v2.version, rollback_target=never_production.version)

    with pytest.raises(
        LearningHubError,
        match="rollback command version must equal current production",
    ):
        _request_release(
            service,
            model_name=v1.model_name,
            version=v1.version,
            release_type=ReleaseType.ROLLBACK,
            reason="stale rollback command",
            approval_id="approval-stale-rollback-001",
            rollback_target=v1.version,
            monitoring_window="immediate",
            success_criteria=("never executes",),
            fail_criteria=("stale command accepted",),
        )

    before_revision = repository.get_release_revision(v2.model_name)
    with pytest.raises(LearningHubError, match="approved previous production version"):
        _request_release(
            service,
            model_name=v2.model_name,
            version=v2.version,
            release_type=ReleaseType.ROLLBACK,
            reason="reject a model that has not served as production",
            approval_id="approval-rollback-nonproduction",
            rollback_target=never_production.version,
            monitoring_window="immediate",
            success_criteria=("previous alias remains",),
            fail_criteria=("new model became production",),
        )
    assert repository.get_release_revision(v2.model_name) == before_revision
    assert not repository.list_release_sagas(v2.model_name, include_terminal=False)
    assert repository.get_alias(v2.model_name, ModelAlias.PRODUCTION).version == v2.version
    assert repository.get_alias(v2.model_name, ModelAlias.PREVIOUS_PRODUCTION).version == v1.version
    assert registry.get_by_alias(model_name=v2.model_name, alias=ModelAlias.PRODUCTION).version == v2.version

    previous = repository.get_alias(v2.model_name, ModelAlias.PREVIOUS_PRODUCTION)
    assert previous is not None
    repository.save_model_version(previous.with_stage(ModelStage.BLOCKED))
    with pytest.raises(LearningHubError, match="rollback target is blocked"):
        _request_release(
            service,
            model_name=v2.model_name,
            version=v2.version,
            release_type=ReleaseType.ROLLBACK,
            reason="a blocked previous model may not serve again",
            approval_id="approval-rollback-blocked-previous",
            rollback_target=v1.version,
            monitoring_window="immediate",
            success_criteria=("current alias remains",),
            fail_criteria=("blocked model became production",),
        )
    assert repository.get_release_revision(v2.model_name) == before_revision
    repository.save_model_version(previous)

    receipt = _request_release(
        service,
        model_name=v2.model_name,
        version=v2.version,
        release_type=ReleaseType.ROLLBACK,
        reason="restore approved previous production",
        approval_id="approval-rollback-correct-001",
        rollback_target=None,
        monitoring_window="immediate",
        success_criteria=("one production version",),
        fail_criteria=("multiple production versions",),
        approved_by="rollback-reviewer",
    )

    assert receipt.from_version == v2.version
    assert receipt.to_version == v1.version
    assert receipt.dataset_snapshot_id == v1.dataset_snapshot_id
    production_versions = [
        version
        for version in repository.list_model_versions(v1.model_name)
        if version.stage is ModelStage.PRODUCTION
    ]
    assert [version.version for version in production_versions] == [v1.version]
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).approved_by == "rollback-reviewer"


class _ProcessInterrupted(BaseException):
    pass


@pytest.mark.parametrize(
    ("crash_state", "expected_state"),
    (
        (ReleaseSagaState.INTENT_RECORDED, ReleaseSagaState.COMPENSATED),
        (ReleaseSagaState.MODEL_STATE_APPLIED, ReleaseSagaState.COMPENSATED),
        (ReleaseSagaState.ALIASES_APPLIED, ReleaseSagaState.COMPENSATED),
        (ReleaseSagaState.AUDIT_RECORDED, ReleaseSagaState.COMPENSATED),
        (ReleaseSagaState.RECEIPT_RECORDED, ReleaseSagaState.COMPLETED),
    ),
)
def test_release_saga_survives_process_interruption_and_recovers(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    crash_state: ReleaseSagaState,
    expected_state: ReleaseSagaState,
) -> None:
    database = tmp_path / f"release-{crash_state.value}.sqlite3"
    worm_root = tmp_path / f"worm-{crash_state.value}"
    engine = SqliteEngine(database)
    repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
    service = LearningHubService(
        repository=repository,
        registry=MlflowRegistryAdapter(repository),
        audit_log=DurableAuditLog(
            engine,
            worm_sink=LocalAppendOnlyWormSink(worm_root),
        ),
        # The interrupted process leaves no live lease behind, which is what
        # makes its orphaned saga eligible for takeover by the next worker.
        release_lease_seconds=0.0,
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)
    save_saga = repository.save_release_saga
    crashed = False

    def interrupt_after_persist(saga):
        nonlocal crashed
        saved = save_saga(saga)
        if (
            saga.command.get("version") == v2.version
            and saga.state is crash_state
            and (crash_state is not ReleaseSagaState.INTENT_RECORDED or saga.attempt == 1)
            and not crashed
        ):
            crashed = True
            raise _ProcessInterrupted(crash_state.value)
        return saved

    monkeypatch.setattr(repository, "save_release_saga", interrupt_after_persist)
    with pytest.raises(_ProcessInterrupted):
        _request_release(
            service,
            model_name=v2.model_name,
            version=v2.version,
            release_type=ReleaseType.FULL,
            reason=f"crash after {crash_state.value}",
            approval_id=f"approval-crash-{crash_state.value}",
            rollback_target=v1.version,
            monitoring_window="48h",
            success_criteria=("recover deterministically",),
            fail_criteria=("orphaned remote mutation",),
        )
    assert crashed
    release_id = repository.list_release_sagas(
        v2.model_name,
        include_terminal=False,
    )[0].release_id
    engine.close()

    reopened_engine = SqliteEngine(database)
    reopened_repository = DurableLearningHubRepository(
        SqliteDocumentStore(reopened_engine)
    )
    reopened_service = LearningHubService(
        repository=reopened_repository,
        registry=MlflowRegistryAdapter(reopened_repository),
        audit_log=DurableAuditLog(
            reopened_engine,
            worm_sink=LocalAppendOnlyWormSink(worm_root),
        ),
    )
    try:
        recovered = reopened_service.recover_incomplete_releases(
            release_id=release_id,
        )
        assert recovered[0].state is expected_state
        production = reopened_repository.get_alias(
            v1.model_name,
            ModelAlias.PRODUCTION,
        )
        assert production is not None
        if expected_state is ReleaseSagaState.COMPLETED:
            assert production.version == v2.version
            assert reopened_repository.get_release_decision(release_id) is not None
        else:
            assert production.version == v1.version
            assert reopened_repository.get_release_decision(release_id) is None
        assert reopened_service.audit_log.verify_chain().ok
        assert list(worm_root.rglob("*.json"))
    finally:
        reopened_engine.close()


def test_compensation_failure_is_persisted_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    service = LearningHubService(
        repository=repository,
        registry=MlflowRegistryAdapter(repository),
        audit_log=audit_log,
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)

    monkeypatch.setattr(
        service,
        "_restore_release_state",
        lambda **_: ["remote-stage:1.1.0=RuntimeError: restore failed"],
    )
    monkeypatch.setattr(
        repository,
        "save_release_decision",
        lambda _: (_ for _ in ()).throw(RuntimeError("receipt write failed")),
    )
    with pytest.raises(LearningHubError, match="compensation is incomplete"):
        _release_full(service, version=v2.version, rollback_target=v1.version)

    saga = repository.list_release_sagas(v1.model_name)[-1]
    assert saga.state is ReleaseSagaState.COMPENSATION_FAILED
    events = [
        event
        for event in audit_log.list_events()
        if event.event_type == "learninghub.model_release_compensation.v1"
    ]
    assert events[-1].outcome == "compensation_failed"
    assert events[-1].metadata["compensation_errors"]


def test_concurrent_releases_use_per_model_cas_without_cross_compensation() -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    candidates = (
        _prepare_candidate(service, "1.0.0"),
        _prepare_candidate(service, "1.1.0"),
    )
    ready = Barrier(2)

    def release(candidate: ModelVersion):
        ready.wait()
        try:
            return service.request_release(
                model_name=candidate.model_name,
                version=candidate.version,
                release_type=ReleaseType.FULL,
                reason=f"concurrent release {candidate.version}",
                approval_id=f"approval-concurrent-{candidate.version}",
                rollback_target=candidate.version,
                monitoring_window="48h",
                success_criteria=("single CAS winner",),
                fail_criteria=("release revision conflict",),
                expected_release_revision=0,
                idempotency_key=f"concurrent-release-{candidate.version}",
                requested_by="ml-owner",
                approved_by="reviewer-a",
            )
        except LearningHubError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(release, candidates))

    decisions = [result for result in results if isinstance(result, ModelReleaseDecision)]
    conflicts = [result for result in results if isinstance(result, LearningHubError)]
    assert len(decisions) == 1
    assert len(conflicts) == 1
    assert "release revision conflict" in str(conflicts[0])
    winner = decisions[0]
    loser = next(candidate for candidate in candidates if candidate.version != winner.to_version)
    assert winner.release_revision == 1
    assert repository.get_release_revision(winner.model_name) == 1
    assert repository.list_release_decisions() == decisions
    assert repository.get_alias(winner.model_name, ModelAlias.PRODUCTION).version == (
        winner.to_version
    )
    assert repository.get_alias(winner.model_name, ModelAlias.CHAMPION).version == (
        winner.to_version
    )
    assert registry.get_by_alias(
        model_name=winner.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == winner.to_version
    assert repository.get_model_version(winner.model_name, loser.version).stage is ModelStage.DEV


def test_durable_release_revision_rolls_back_on_failure_and_survives_restart(
    tmp_path,
) -> None:
    database = tmp_path / "learninghub-release-cas.sqlite3"
    engine = SqliteEngine(database)
    repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
    try:
        with pytest.raises(RuntimeError, match="injected guarded failure"):
            with repository.release_guard(
                "forecast_revenue_interval",
                expected_revision=0,
            ) as reserved_revision:
                assert reserved_revision == 1
                raise RuntimeError("injected guarded failure")
        assert repository.get_release_revision("forecast_revenue_interval") == 0

        with repository.release_guard(
            "forecast_revenue_interval",
            expected_revision=0,
        ) as reserved_revision:
            assert reserved_revision == 1
        assert repository.get_release_revision("forecast_revenue_interval") == 1
    finally:
        engine.close()

    reopened_engine = SqliteEngine(database)
    try:
        reopened = DurableLearningHubRepository(SqliteDocumentStore(reopened_engine))
        assert reopened.get_release_revision("forecast_revenue_interval") == 1
    finally:
        reopened_engine.close()


def _release_full(
    service: LearningHubService,
    *,
    version: str,
    rollback_target: str,
    model_name: str = "forecast_revenue_interval",
):
    return _request_release(
        service,
        model_name=model_name,
        version=version,
        release_type=ReleaseType.FULL,
        reason="promote validated champion",
        approval_id=f"approval-full-{version}",
        rollback_target=rollback_target,
        monitoring_window="48h",
        success_criteria=("p80_coverage >= 0.80",),
        fail_criteria=("p80_coverage < 0.75",),
        affected_modules=("ForecastOps",),
        requested_by="ml-owner",
        correlation_id="corr-monitor-release",
    )


def test_release_monitor_healthy_records_audit_without_recommending_rollback() -> None:
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    service = LearningHubService(repository=repository, audit_log=audit_log)
    enable_model_publish(service, tenant_id='tenant-modeling')
    _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    decision = _release_full(service, version=v2.version, rollback_target="1.0.0")

    assessment = service.monitor_release(
        release_id=decision.release_id,
        observed_metrics={"w4_smape": 0.10, "p80_coverage": 0.83},
        guardrails=(
            MetricThreshold("w4_smape", max_value=0.12),
            MetricThreshold("p80_coverage", min_value=0.75),
        ),
        correlation_id="corr-monitor-1",
    )

    assert assessment.status is MonitorStatus.HEALTHY
    assert assessment.recommended_action is RecommendedAction.NONE
    assert assessment.breaches == ()
    assert assessment.audit_event_id is not None
    monitor_events = [
        event
        for event in audit_log.list_events()
        if event.event_type == "learninghub.release_monitor.v1"
    ]
    assert len(monitor_events) == 1
    assert monitor_events[0].outcome == "healthy"


def test_release_monitor_breach_recommends_rollback_and_leaves_alias_unchanged() -> None:
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    service = LearningHubService(repository=repository, audit_log=audit_log)
    enable_model_publish(service, tenant_id='tenant-modeling')
    from models.shared_ml.registry import ModelAlias

    _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    decision = _release_full(service, version=v2.version, rollback_target="1.0.0")

    assessment = run_learninghub_release_monitor(
        {
            "release_id": decision.release_id,
            "observed_metrics": {"p80_coverage": 0.70},
            "guardrails": [{"metric_name": "p80_coverage", "min_value": 0.75}],
            "evaluated_by": "on-call-monitor",
            "correlation_id": "corr-monitor-2",
        },
        service=service,
    )

    assert assessment.status is MonitorStatus.BREACHED
    assert assessment.recommended_action is RecommendedAction.ROLLBACK
    assert [breach.metric_name for breach in assessment.breaches] == ["p80_coverage"]
    # Monitor is never optimistic: it recommends, it does not mutate the alias.
    assert (
        repository.get_alias("forecast_revenue_interval", ModelAlias.PRODUCTION).version == "1.1.0"
    )
    assert any(
        event.event_type == "learninghub.release_monitor.v1" and event.outcome == "breached"
        for event in audit_log.list_events()
    )


def test_release_monitor_api_forwards_explicit_baseline_metrics() -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    candidate = _prepare_candidate(service, "1.0.0")
    decision = _release_full(service, version=candidate.version, rollback_target=candidate.version)
    client = _release_api_client(repository, registry)

    response = client.post(
        f"/learninghub/releases/{decision.release_id}/monitor",
        json={
            "observed_metrics": {"p80_coverage": 0.70},
            # This differs from the released model's p80_coverage (0.82). If
            # the route drops this field, the model-record fallback breaches.
            "baseline_metrics": {"p80_coverage": 0.70},
            "guardrails": [
                {
                    "metric_name": "p80_coverage",
                    "min_value": 0.50,
                    "max_degradation": 0.01,
                    "higher_is_better": True,
                }
            ],
        },
        headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
    )

    assert response.status_code == 201, response.text
    assert response.json()["status"] == MonitorStatus.HEALTHY.value
    assert response.json()["breaches"] == []


def test_release_monitor_rejects_unknown_release() -> None:
    service = LearningHubService()
    with pytest.raises(LearningHubError, match="unknown release"):
        service.monitor_release(
            release_id="does-not-exist",
            observed_metrics={"p80_coverage": 0.9},
            guardrails=(MetricThreshold("p80_coverage", min_value=0.75),),
        )


def test_learninghub_blocks_release_without_passed_validation_or_model_card() -> None:
    service = LearningHubService()
    snapshot = service.register_dataset_snapshot(_rows(), dataset_snapshot_id="failed-ds")
    validation = service.validate_candidate(
        model_name="forecast_revenue_interval",
        model_version="2.0.0",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics={"w4_smape": 0.18, "p80_coverage": 0.70},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
        thresholds=(MetricThreshold("w4_smape", max_value=0.12),),
    )
    assert not validation.passed
    service.register_model_version(
        model_version=_model_version("2.0.0", snapshot.dataset_snapshot_id),
        model_card=_model_card("2.0.0", snapshot.dataset_snapshot_id, validation.validation_run_id),
        validation_run=validation,
    )

    with pytest.raises(LearningHubError, match="passed validation"):
        _request_release(
            service,
            model_name="forecast_revenue_interval",
            version="2.0.0",
            release_type=ReleaseType.FULL,
            reason="should fail",
            approval_id="approval-full-003",
            rollback_target="1.0.0",
            monitoring_window="48h",
            success_criteria=("none",),
            fail_criteria=("validation failed",),
        )


def test_release_metadata_compensation_restores_remote_governance_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed release must not leave an approval advertised in MLflow.

    Stage and alias compensation is not enough: the release also writes
    approval, approval-id, model-card, and validation tags, and a runtime that
    resolves the model from MLflow would otherwise read an approval that was
    never committed.
    """

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)
    v2_before = repository.get_model_version(v2.model_name, v2.version)
    durable_set_alias = repository.set_alias

    def fail_on_production_alias(
        model_name: str,
        alias: ModelAlias,
        version: str,
    ) -> ModelVersion:
        if alias is ModelAlias.PRODUCTION and version == v2.version:
            raise RuntimeError("injected durable alias failure")
        return durable_set_alias(model_name, alias, version)

    monkeypatch.setattr(repository, "set_alias", fail_on_production_alias)
    with pytest.raises(LearningHubError, match="model metadata were compensated"):
        _release_full(service, version=v2.version, rollback_target=v1.version)

    restored = registry._to_domain(
        registry._require_model_version(v2.model_name, v2.version)
    )
    assert restored.approved_by is None
    assert restored.approved_at is None
    assert restored.rollback_target is None
    assert dict(restored.monitoring_config) == dict(v2_before.monitoring_config)
    tags = registry._require_model_version(v2.model_name, v2.version).tags
    for governance_tag in (
        "release_id",
        "approval_id",
        "release_approved_by",
        "model_card_checksum",
        "validation_run_id",
        "validation_status",
    ):
        assert tags[f"oday.model_version.{governance_tag}"] == ""
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == v1.version


def test_recovery_skips_live_lease_and_fences_the_stale_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery is lease-gated and fenced.

    A second worker must not compensate a release the first worker is still
    driving, and once it does take an expired lease over, the first worker can
    never write to that saga again.
    """

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    audit_log = InMemoryAuditLog()
    worker_a = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=audit_log,
        worker_id="worker-a",
        release_lease_seconds=600.0,
    )
    enable_model_publish(worker_a, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(worker_a, "1.0.0")
    v2 = _prepare_candidate(worker_a, "1.1.0")
    _release_full(worker_a, version=v1.version, rollback_target=v1.version)

    save_saga = repository.save_release_saga
    crashed = False

    def interrupt_after_model_state(saga):
        nonlocal crashed
        saved = save_saga(saga)
        if (
            saga.state is ReleaseSagaState.MODEL_STATE_APPLIED
            and saga.command.get("version") == v2.version
            and not crashed
        ):
            crashed = True
            raise _ProcessInterrupted(saga.state.value)
        return saved

    monkeypatch.setattr(repository, "save_release_saga", interrupt_after_model_state)
    with pytest.raises(_ProcessInterrupted):
        _release_full(worker_a, version=v2.version, rollback_target=v1.version)
    monkeypatch.setattr(repository, "save_release_saga", save_saga)

    orphaned = repository.list_release_sagas(v2.model_name, include_terminal=False)[0]
    assert orphaned.lease_owner == "worker-a"
    assert orphaned.lease_active()

    worker_b = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=audit_log,
        worker_id="worker-b",
    )
    assert worker_b.recover_incomplete_releases(model_name=v2.model_name) == ()
    untouched = repository.get_release_saga(orphaned.release_id)
    assert untouched.state is ReleaseSagaState.MODEL_STATE_APPLIED
    assert untouched.fence_token == orphaned.fence_token
    assert any(
        event.event_type == "learninghub.model_release_recovery.v1"
        and event.outcome == "lease_held_by_live_worker"
        and event.metadata["lease_owner"] == "worker-a"
        for event in audit_log.list_events()
    )

    # The lease lapses (worker A died); only now may worker B take over.
    repository.save_release_saga(
        untouched.evolve(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    recovered = worker_b.recover_incomplete_releases(model_name=v2.model_name)
    assert [saga.state for saga in recovered] == [ReleaseSagaState.COMPENSATED]
    assert recovered[0].fence_token == orphaned.fence_token + 1
    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == v1.version

    with pytest.raises(LearningHubReleaseFenced, match="was fenced at token"):
        repository.save_release_saga(
            orphaned.evolve(state=ReleaseSagaState.ALIASES_APPLIED)
        )


def test_release_requires_an_independent_recorded_approver() -> None:
    repository = InMemoryLearningHubRepository()
    service = LearningHubService(
        repository=repository,
        registry=MlflowRegistryAdapter(repository),
        audit_log=InMemoryAuditLog(),
    )
    candidate = _prepare_candidate(service, "1.0.0")
    command = {
        "model_name": candidate.model_name,
        "version": candidate.version,
        "release_type": ReleaseType.FULL,
        "reason": "authority gate",
        "rollback_target": candidate.version,
        "monitoring_window": "48h",
        "success_criteria": ("approval is independent",),
        "fail_criteria": ("self review accepted",),
    }

    with pytest.raises(LearningHubError, match="self-review is prohibited"):
        _request_release(
            service,
            **command,
            approval_id="approval-self-review-001",
            requested_by="reviewer-a",
            approved_by="reviewer-a",
        )
    with pytest.raises(LearningHubError, match="does not match a recorded model card approval"):
        _request_release(
            service,
            **command,
            approval_id="approval-unknown-approver-001",
            requested_by="ml-owner",
            approved_by="model-review-board",
        )
    with pytest.raises(LearningHubError, match="requires an authenticated requested_by actor"):
        _request_release(
            service,
            **command,
            approval_id="approval-anonymous-001",
            requested_by="   ",
            approved_by="reviewer-a",
        )

    card = repository.get_model_card(candidate.model_name, candidate.version)
    repository.save_model_card(
        replace(
            card,
            approvals=(ModelCardApproval(approver="peer-b", role="peer-engineer"),),
        )
    )
    with pytest.raises(LearningHubError, match="governance role"):
        _request_release(
            service,
            **command,
            approval_id="approval-ungoverned-role-001",
            requested_by="ml-owner",
            approved_by="peer-b",
        )
    # Every rejection happens before the CAS boundary, so no revision is burned.
    assert repository.get_release_revision(candidate.model_name) == 0
    assert repository.list_release_sagas(candidate.model_name) == []


def test_production_release_publishes_model_card_validation_and_approval_tags() -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    candidate = _prepare_candidate(service, "1.0.0")
    decision = _release_full(
        service,
        version=candidate.version,
        rollback_target=candidate.version,
    )

    card = repository.get_model_card(candidate.model_name, candidate.version)
    validation = repository.get_validation_run(card.validation_run_id)
    tags = registry._require_model_version(
        candidate.model_name,
        candidate.version,
    ).tags
    assert tags["oday.model_version.release_id"] == decision.release_id
    assert tags["oday.model_version.release_revision"] == str(decision.release_revision)
    assert tags["oday.model_version.approval_id"] == decision.approval_id
    assert tags["oday.model_version.release_scope"] == "global"
    assert tags["oday.model_version.requested_by"] == "ml-owner"
    assert tags["oday.model_version.release_approved_by"] == "reviewer-a"
    assert tags["oday.model_version.model_card_checksum"] == decision.model_card_checksum
    assert tags["oday.model_version.validation_run_id"] == card.validation_run_id
    assert tags["oday.model_version.validation_status"] == validation.status.value
    assert tags["oday.model_version.approved_by"] == "reviewer-a"


def test_release_fails_closed_when_required_governance_tags_are_not_projected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id='tenant-modeling')
    v1 = _prepare_candidate(service, "1.0.0")
    v2 = _prepare_candidate(service, "1.1.0")
    _release_full(service, version=v1.version, rollback_target=v1.version)
    write_tags = registry._write_model_version_tags

    def drop_approval_id(model_name: str, mlflow_version: str, tags: dict[str, str]) -> None:
        write_tags(
            model_name,
            mlflow_version,
            {
                key: value
                for key, value in tags.items()
                if key != "oday.model_version.approval_id"
            },
        )

    monkeypatch.setattr(registry, "_write_model_version_tags", drop_approval_id)
    with pytest.raises(LearningHubError, match="compensated"):
        _release_full(service, version=v2.version, rollback_target=v1.version)

    assert repository.get_alias(v1.model_name, ModelAlias.PRODUCTION).version == v1.version
    assert registry.get_by_alias(
        model_name=v1.model_name,
        alias=ModelAlias.PRODUCTION,
    ).version == v1.version
    assert repository.get_model_version(v2.model_name, v2.version).stage is ModelStage.DEV


def _release_api_client(
    repository: InMemoryLearningHubRepository, registry, *, publish_enabled=False,
    artifact_store=None, audit_log=None,
):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from apps.api.app.routes.learninghub import create_learninghub_router
    from tests.integration._operation_flag_fixtures import new_operation_flags

    owner, queue = new_operation_flags(getattr(getattr(repository, "_store", None), "engine", None))
    if publish_enabled:
        from types import SimpleNamespace

        enable_model_publish(SimpleNamespace(repository=repository, feature_flags=owner,
                             job_queue=queue, audit_log=InMemoryAuditLog()),
                             tenant_id="tenant-modeling")
    app = FastAPI()

    @app.middleware("http")
    async def _correlation_id(request: Request, call_next):
        request.state.correlation_id = "corr-learninghub-api"
        return await call_next(request)

    app.include_router(
        create_learninghub_router(
            repository=repository,
            registry=registry,
            audit_log=audit_log if audit_log is not None else InMemoryAuditLog(),
            artifact_store=artifact_store,
            feature_flags=owner, job_queue=queue,
        )
    )
    return TestClient(app, raise_server_exceptions=False)


def _release_body(**overrides) -> dict[str, object]:
    body = {
        "model_name": "forecast_revenue_interval",
        "version": "1.0.0",
        "release_type": "FULL",
        "reason": "promote validated champion",
        "approval_id": "approval-api-001",
        "rollback_target": "1.0.0",
        "monitoring_window": "48h",
        "success_criteria": ["production alias resolves"],
        "fail_criteria": ["coverage regression"],
        "approved_by": "reviewer-a",
        "expected_release_revision": 0,
        "idempotency_key": "release-api-001",
    }
    body.update(overrides)
    return {key: value for key, value in body.items() if value is not _OMIT}


class _Omit:
    pass


_OMIT = _Omit()


def _registration_body(dataset_snapshot_id: str) -> dict[str, object]:
    return {
        "version": "2.0.0",
        "dataset_snapshot_id": dataset_snapshot_id,
        "metrics": {"w4_smape": 0.11, "p80_coverage": 0.82},
        "baseline_metrics": {"w4_smape": 0.15, "p80_coverage": 0.78},
        "thresholds": [
            {"metric_name": "w4_smape", "max_value": 0.12},
            {"metric_name": "p80_coverage", "min_value": 0.80},
        ],
        "feature_schema_version": "store-machine-timeseries-view-v1",
        "label_version": "forecast-w4-revenue-v1",
        "artifact_content": "forgery-regression-model",
        "rollback_target": "2.0.0",
        "model_card": {
            "owner": "ml-owner",
            "risk_level": "R3",
            "intended_use": "ForecastOps revenue interval input",
            "not_intended_use": "Automated business decisions",
            "feature_set_id": "fs_forecastops_v1",
            "label_set_id": "ls_forecastops_w4_v1",
            "training_period": "2026-01-01/2026-05-31",
            "validation_period": "2026-06-01/2026-06-27",
            "algorithm": "gradient_boosting",
            "baseline": "seasonal_naive_v1",
            "metrics_summary": {"w4_smape": 0.11, "p80_coverage": 0.82},
            "rollback_conditions": ["p80 coverage regression"],
            # This is deliberately untrusted and must never become provenance.
            "approvals": [
                {
                    "approver": "forged-reviewer",
                    "role": "model-review-board",
                    "decision": "approved",
                }
            ],
        },
    }


def test_release_api_rejects_body_forged_model_card_approval() -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    snapshot = service.register_dataset_snapshot(
        _rows(), dataset_snapshot_id="forgery-regression-training"
    )
    client = _release_api_client(repository, registry)
    owner_headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")

    registered = client.post(
        "/learninghub/models/forecast_revenue_interval/versions",
        json=_registration_body(snapshot.dataset_snapshot_id),
        headers=owner_headers,
    )
    assert registered.status_code == 201
    assert registered.json()["model_card"]["approvals"] == []

    forged_release = client.post(
        "/learninghub/releases",
        json=_release_body(
            version="2.0.0",
            rollback_target="2.0.0",
            approved_by="forged-reviewer",
            idempotency_key="forged-release",
        ),
        headers=owner_headers,
    )
    assert forged_release.status_code == 422
    assert "does not match a recorded model card approval" in forged_release.json()["detail"]

    approved = client.post(
        "/learninghub/models/forecast_revenue_interval/versions/2.0.0/approval",
        json={"decision": "approved"},
        headers=auth_headers(Role.RELEASE_OWNER, subject="trusted-reviewer"),
    )
    assert approved.status_code == 200
    assert approved.json()["approvals"][0]["approver"] == "trusted-reviewer"


def test_release_api_binds_actors_and_matches_the_409_428_contract() -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    preparer = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    _prepare_candidate(preparer, "1.0.0")
    client = _release_api_client(repository, registry, publish_enabled=True)
    headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")

    missing_precondition = client.post(
        "/learninghub/releases",
        json=_release_body(expected_release_revision=_OMIT, idempotency_key=_OMIT),
        headers=headers,
    )
    assert missing_precondition.status_code == 428
    detail = missing_precondition.json()["detail"]
    assert detail["code"] == "RELEASE_PRECONDITION_REQUIRED"
    assert "expected_release_revision" in detail["message"]
    assert "idempotency_key" in detail["message"]

    spoofed_actor = client.post(
        "/learninghub/releases",
        json=_release_body(requested_by="someone-else"),
        headers=headers,
    )
    assert spoofed_actor.status_code == 403
    assert spoofed_actor.json()["detail"]["code"] == "UNTRUSTED_RELEASE_ACTOR"

    self_review = client.post(
        "/learninghub/releases",
        json=_release_body(approved_by="ml-owner"),
        headers=headers,
    )
    assert self_review.status_code == 403
    assert self_review.json()["detail"]["code"] == "MODEL_RELEASE_SELF_REVIEW"

    created = client.post("/learninghub/releases", json=_release_body(), headers=headers)
    assert created.status_code == 201
    decision = created.json()
    # The actor is the authenticated principal, never a body-supplied string.
    assert decision["requested_by"] == "ml-owner"
    assert decision["approved_by"] == "reviewer-a"
    assert repository.get_alias("forecast_revenue_interval", ModelAlias.PRODUCTION).version == (
        "1.0.0"
    )

    replayed = client.post("/learninghub/releases", json=_release_body(), headers=headers)
    assert replayed.status_code == 201
    assert replayed.json()["release_id"] == decision["release_id"]

    reused_key = client.post(
        "/learninghub/releases",
        json=_release_body(reason="a different release command"),
        headers=headers,
    )
    assert reused_key.status_code == 409
    assert "different release command" in reused_key.json()["detail"]["message"]

    stale_revision = client.post(
        "/learninghub/releases",
        json=_release_body(idempotency_key="release-api-002"),
        headers=headers,
    )
    assert stale_revision.status_code == 409
    conflict_detail = stale_revision.json()["detail"]
    assert conflict_detail["code"] == "RELEASE_CONFLICT"
    assert "release revision conflict" in conflict_detail["message"]

    unknown_version = client.post(
        "/learninghub/releases",
        json=_release_body(
            version="9.9.9",
            expected_release_revision=1,
            idempotency_key="release-api-003",
        ),
        headers=headers,
    )
    assert unknown_version.status_code == 422

    anonymous = client.post("/learninghub/releases", json=_release_body())
    assert anonymous.status_code == 403


# Explicit Memory engineering controls; no registry/model promotion is executed.
def _monitor_input_fixture():
    repository = InMemoryLearningHubRepository()
    audit_log = InMemoryAuditLog()
    decision = ModelReleaseDecision(
        release_id="unit-monitor-existing-release", model_name="unit-owned-model",
        from_version="unit-prior", to_version="unit-current", release_type=ReleaseType.FULL,
        reason="Unit-only existing release record, not a model release operation",
        approval_id="unit-recorded-approval", rollback_target="unit-prior",
        monitoring_window="unit-window", success_criteria=("recorded owner criterion",),
        fail_criteria=("recorded owner criterion breached",),
    )
    repository.save_release_decision(decision)
    service = LearningHubService(repository=repository, audit_log=audit_log, recover_on_startup=False)
    return repository, audit_log, service, decision


@pytest.mark.parametrize(
    ("guardrails", "observed", "baseline"),
    [
        ((), {"unit_metric": 0.1}, None),
        ((MetricThreshold("unit_metric", max_value=0.2),), {"unrelated": 0.1}, None),
        ((MetricThreshold("unit_metric", max_value=0.2), MetricThreshold("missing", max_value=0.2)), {"unit_metric": 0.1}, None),
        ((MetricThreshold("unit_metric", max_value=0.2),), {"unit_metric": float("nan")}, None),
        ((MetricThreshold("unit_metric", max_value=0.2),), {"unit_metric": float("inf")}, None),
        ((MetricThreshold("unit_metric", max_value=0.2),), {"unit_metric": True}, None),
        ((MetricThreshold("unit_metric", max_value=0.2),), {"unit_metric": "0.1"}, None),
        ((MetricThreshold("unit_metric", max_degradation=0.1),), {"unit_metric": 0.1}, {"unit_metric": "0"}),
        ((MetricThreshold("unit_metric", max_degradation=0.1),), {"unit_metric": 0.1}, None),
        ((MetricThreshold("unit_metric", max_degradation=0.1),), {"unit_metric": 0.1}, {"unit_metric": float("nan")}),
        ((MetricThreshold("unit_metric", max_relative_degradation=0.1),), {"unit_metric": 0.1}, {"unit_metric": 0}),
    ],
    ids=["no-policy", "zero-matched", "partial-required", "nan", "infinity", "boolean", "string-observation", "string-baseline", "missing-baseline", "nan-baseline", "zero-relative-baseline"],
)
def test_release_monitor_incomplete_metrics_cannot_be_healthy_or_write_audit(
    guardrails, observed, baseline,
) -> None:
    repository, audit_log, service, decision = _monitor_input_fixture()
    with pytest.raises(LearningHubError, match="release monitoring"):
        service.monitor_release(
            release_id=decision.release_id, observed_metrics=observed,
            guardrails=guardrails, baseline_metrics=baseline,
        )
    assert tuple(audit_log.list_events()) == ()
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize(
    ("observed", "expected_status", "expected_action"),
    [(0.05, MonitorStatus.HEALTHY, RecommendedAction.NONE),
     (0.15, MonitorStatus.HEALTHY, RecommendedAction.NONE),
     (0.25, MonitorStatus.BREACHED, RecommendedAction.ROLLBACK)],
)
def test_release_monitor_complete_explicit_policy_preserves_warning_and_recommendation_only(
    observed, expected_status, expected_action,
) -> None:
    repository, audit_log, service, decision = _monitor_input_fixture()
    assessment = service.monitor_release(
        release_id=decision.release_id, observed_metrics={"unit_metric": observed},
        guardrails=(MetricThreshold("unit_metric", max_value=0.2, warning_max_value=0.1),),
    )
    assert assessment.status is expected_status
    assert assessment.recommended_action is expected_action
    assert len(audit_log.list_events()) == 1
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


def test_release_monitor_http_missing_required_metric_returns_422_without_model_change() -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository, _audit_log, _service, decision = _monitor_input_fixture()
    client = _release_api_client(repository, MlflowRegistryAdapter(repository))
    response = client.post(
        f"/learninghub/releases/{decision.release_id}/monitor",
        json={"observed_metrics": {"unrelated_metric": 0.1},
              "guardrails": [{"metric_name": "unit_metric", "max_value": 0.2}]},
        headers=auth_headers(Role.MODEL_OWNER, subject="unit-monitor-owner"),
    )
    assert response.status_code == 422, response.text
    assert "release monitoring metric missing" in response.json()["detail"]
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize(
    "guardrail",
    [
        MetricThreshold("unit_metric"),
        MetricThreshold("", max_value=0.2),
        MetricThreshold("  ", max_value=0.2),
        MetricThreshold("unit_metric", max_value=float("nan")),
        MetricThreshold("unit_metric", max_value=float("inf")),
        MetricThreshold("unit_metric", min_value=float("-inf")),
        MetricThreshold("unit_metric", warning_max_value=float("nan")),
        MetricThreshold("unit_metric", max_value=True),
        MetricThreshold("unit_metric", max_value="0.2"),
        MetricThreshold("unit_metric", max_degradation=-0.1),
        MetricThreshold("unit_metric", max_relative_degradation=-0.1),
        MetricThreshold("unit_metric", warning_max_degradation=-0.1),
        MetricThreshold("unit_metric", warning_max_relative_degradation=-0.1),
        MetricThreshold("unit_metric", min_value=0.3, max_value=0.2),
        MetricThreshold("unit_metric", warning_min_value=0.3, warning_max_value=0.2),
        MetricThreshold("unit_metric", min_value=0.2, warning_min_value=0.1),
        MetricThreshold("unit_metric", warning_max_value=0.3, max_value=0.2),
        MetricThreshold("unit_metric", warning_max_degradation=0.2, max_degradation=0.1),
        MetricThreshold("unit_metric", warning_max_relative_degradation=0.2, max_relative_degradation=0.1),
        MetricThreshold("unit_metric", max_value=0.2, higher_is_better="false"),
    ],
    ids=["no-bound", "empty-name", "blank-name", "nan-hard", "inf-hard", "negative-inf-hard", "nan-warning",
         "bool-bound", "string-bound", "negative-absolute-degradation", "negative-relative-degradation",
         "negative-warning-absolute", "negative-warning-relative", "reversed-hard-range", "reversed-warning-range",
         "warning-min-below-hard-min", "warning-max-above-hard-max", "warning-degradation-above-hard",
         "warning-relative-above-hard", "nonboolean-direction"],
)
def test_release_monitor_invalid_comparison_policy_cannot_be_healthy_or_write_audit(guardrail) -> None:
    repository, audit_log, service, decision = _monitor_input_fixture()
    with pytest.raises(LearningHubError, match="release monitoring"):
        service.monitor_release(
            release_id=decision.release_id, observed_metrics={"unit_metric": 0.1},
            guardrails=(guardrail,), baseline_metrics={"unit_metric": 0.1},
        )
    assert tuple(audit_log.list_events()) == ()
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize(
    ("guardrail", "observed", "baseline"),
    [(MetricThreshold("unit_metric", min_value=0), 0, None),
     (MetricThreshold("unit_metric", max_value=0), 0, None),
     (MetricThreshold("unit_metric", max_degradation=0, higher_is_better=False), 0.1, {"unit_metric": 0.1}),
     (MetricThreshold("unit_metric", max_relative_degradation=0, higher_is_better=False), 0.1, {"unit_metric": 0.1}),
     (MetricThreshold("unit_metric", max_value=0.2, warning_max_value=0), 0.1, None)],
    ids=["zero-min", "zero-max", "zero-absolute-degradation", "zero-relative-degradation", "warning-only-no-hard-breach"],
)
def test_release_monitor_zero_bounds_and_existing_warning_policy_remain_valid(
    guardrail, observed, baseline,
) -> None:
    repository, audit_log, service, decision = _monitor_input_fixture()
    assessment = service.monitor_release(
        release_id=decision.release_id, observed_metrics={"unit_metric": observed},
        guardrails=(guardrail,), baseline_metrics=baseline,
    )
    assert assessment.status is MonitorStatus.HEALTHY
    assert assessment.recommended_action is RecommendedAction.NONE
    assert len(audit_log.list_events()) == 1
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


def test_release_monitor_http_no_comparison_bound_returns_422_without_model_change() -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository, _audit_log, _service, decision = _monitor_input_fixture()
    client = _release_api_client(repository, MlflowRegistryAdapter(repository))
    response = client.post(
        f"/learninghub/releases/{decision.release_id}/monitor",
        json={"observed_metrics": {"unit_metric": 0.1}, "guardrails": [{"metric_name": "unit_metric"}]},
        headers=auth_headers(Role.MODEL_OWNER, subject="unit-monitor-owner"),
    )
    assert response.status_code == 422, response.text
    assert "release monitoring comparison bound missing" in response.json()["detail"]
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


def _monitor_raw_http_fixture():
    """Owned Memory input only; no model operation or production policy claim."""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from apps.api.app.routes.learninghub import create_learninghub_router
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository, audit_log, _service, decision = _monitor_input_fixture()
    app = FastAPI()

    @app.middleware("http")
    async def _correlation_id(request: Request, call_next):
        request.state.correlation_id = "corr-monitor-raw-wire"
        return await call_next(request)

    app.include_router(create_learninghub_router(
        repository=repository, registry=MlflowRegistryAdapter(repository), audit_log=audit_log,
    ))
    return (
        TestClient(app, raise_server_exceptions=False), repository, audit_log, decision,
        auth_headers(Role.MODEL_OWNER, subject="unit-monitor-wire-owner"),
    )


def _monitor_http_assessments_after_allow(audit_log):
    from shared.audit.policy import SECURITY_EVENT_TYPE

    events = audit_log.list_events()
    allows = [event for event in events if event.event_type == SECURITY_EVENT_TYPE]
    assessments = [event for event in events if event.event_type == "learninghub.release_monitor.v1"]
    assert len(allows) == 1
    assert allows[0].actor == "unit-monitor-wire-owner"
    assert allows[0].action == "publish" and allows[0].resource == "model"
    assert allows[0].outcome == "allow"
    assert allows[0].correlation_id == "corr-monitor-raw-wire"
    assert len(events) == len(allows) + len(assessments)
    return assessments


def _post_raw_monitor_json(client, release_id, body, headers):
    import json

    # Explicit content also exercises nonstandard NaN/Infinity tokens. Sending
    # json= would let the HTTP client's encoder reject them before the server.
    return client.post(
        f"/learninghub/releases/{release_id}/monitor", content=json.dumps(body),
        headers={**headers, "content-type": "application/json"},
    )


@pytest.mark.parametrize("field", ["observed_metrics", "baseline_metrics"])
@pytest.mark.parametrize(
    "value", [True, "0.1", float("nan"), float("inf"), float("-inf")],
    ids=["boolean", "numeric-string", "nonstandard-NaN", "nonstandard-Infinity", "nonstandard-negative-Infinity"],
)
def test_monitor_http_raw_metric_values_rejected_before_float_coercion(field, value) -> None:
    client, repository, audit_log, decision, headers = _monitor_raw_http_fixture()
    body = {
        "observed_metrics": {"unit_metric": 0.1},
        "baseline_metrics": {"unit_metric": 0.1},
        "guardrails": [{"metric_name": "unit_metric", "max_degradation": 0.2}],
    }
    body[field] = {"unit_metric": value}
    response = _post_raw_monitor_json(client, decision.release_id, body, headers)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "release monitoring metrics must be finite JSON numbers"
    assert "NaN" not in response.text and "Infinity" not in response.text
    assert _monitor_http_assessments_after_allow(audit_log) == []
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize(
    "bound_name",
    ["min_value", "max_value", "warning_min_value", "warning_max_value",
     "max_degradation", "max_relative_degradation", "warning_max_degradation", "warning_max_relative_degradation"],
)
@pytest.mark.parametrize(
    "value", [True, "0.1", float("nan"), float("inf"), float("-inf")],
    ids=["boolean", "numeric-string", "nonstandard-NaN", "nonstandard-Infinity", "nonstandard-negative-Infinity"],
)
def test_monitor_http_all_raw_bounds_rejected_before_float_coercion(bound_name, value) -> None:
    client, repository, audit_log, decision, headers = _monitor_raw_http_fixture()
    body = {
        "observed_metrics": {"unit_metric": 0.1}, "baseline_metrics": {"unit_metric": 0.1},
        "guardrails": [{"metric_name": "unit_metric", bound_name: value}],
    }
    response = _post_raw_monitor_json(client, decision.release_id, body, headers)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "release monitoring bounds must be finite JSON numbers"
    assert "NaN" not in response.text and "Infinity" not in response.text
    assert _monitor_http_assessments_after_allow(audit_log) == []
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize("value", [0, 1, "false", "true"])
def test_monitor_http_raw_direction_requires_an_actual_boolean(value) -> None:
    client, repository, audit_log, decision, headers = _monitor_raw_http_fixture()
    body = {
        "observed_metrics": {"unit_metric": 0.1},
        "guardrails": [{"metric_name": "unit_metric", "max_value": 0.2, "higher_is_better": value}],
    }
    response = _post_raw_monitor_json(client, decision.release_id, body, headers)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "release monitoring direction must be a JSON boolean"
    assert _monitor_http_assessments_after_allow(audit_log) == []
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize("field", ["observed_metrics", "baseline_metrics", "bound"])
def test_monitor_http_valid_json_numeric_overflow_is_422_without_assessment(field) -> None:
    client, repository, audit_log, decision, headers = _monitor_raw_http_fixture()
    # 1e309 is a JSON number, unlike the nonstandard NaN/Infinity controls above.
    values = {"observed_metrics": "0.1", "baseline_metrics": "0.1", "bound": "0.2"}
    values[field] = "1e309"
    wire = (
        '{"observed_metrics":{"unit_metric":' + values["observed_metrics"] + '},'
        '"baseline_metrics":{"unit_metric":' + values["baseline_metrics"] + '},'
        '"guardrails":[{"metric_name":"unit_metric","max_value":' + values["bound"] + '}]}'
    )
    response = client.post(
        f"/learninghub/releases/{decision.release_id}/monitor", content=wire,
        headers={**headers, "content-type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert "finite JSON numbers" in response.json()["detail"]
    assert "Infinity" not in response.text
    assert _monitor_http_assessments_after_allow(audit_log) == []
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize("field,omit", [
    ("observed_metrics", True), ("observed_metrics", False),
    ("guardrails", True), ("guardrails", False),
])
def test_monitor_http_original_required_inputs_remain_required(field, omit) -> None:
    client, repository, audit_log, decision, headers = _monitor_raw_http_fixture()
    body = {
        "observed_metrics": {"unit_metric": 0.1},
        "guardrails": [{"metric_name": "unit_metric", "max_value": 0.2}],
    }
    if omit:
        del body[field]
    else:
        body[field] = {} if field == "observed_metrics" else []
    response = _post_raw_monitor_json(client, decision.release_id, body, headers)
    assert response.status_code == 422, response.text
    assert _monitor_http_assessments_after_allow(audit_log) == []
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


@pytest.mark.parametrize("observed,baseline,guardrail", [
    (0, None, {"metric_name": "unit_metric", "max_value": 0, "higher_is_better": None}),
    (0, {"unit_metric": 0}, {"metric_name": "unit_metric", "max_degradation": 0, "higher_is_better": False}),
    (0.1, None, {"metric_name": "unit_metric", "max_value": 0.2, "higher_is_better": True}),
])
def test_monitor_http_real_numeric_zero_and_optional_baseline_keep_trusted_actor(
    observed, baseline, guardrail,
) -> None:
    client, repository, audit_log, decision, headers = _monitor_raw_http_fixture()
    response = _post_raw_monitor_json(client, decision.release_id, {
        "observed_metrics": {"unit_metric": observed}, "baseline_metrics": baseline,
        "guardrails": [guardrail],
    }, headers)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == MonitorStatus.HEALTHY.value
    assert response.json()["observed_metrics"] == {"unit_metric": observed}
    events = _monitor_http_assessments_after_allow(audit_log)
    assert len(events) == 1 and events[0].actor == "unit-monitor-wire-owner"
    assert events[0].correlation_id == "corr-monitor-raw-wire"
    assert repository.get_release_decision(decision.release_id) == decision
    assert repository.get_alias(decision.model_name, ModelAlias.PRODUCTION) is None


def test_register_model_version_rejects_mismatched_card_and_validation_identity() -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    snapshot = service.register_dataset_snapshot(_rows(), dataset_snapshot_id="shared-snap-reg")
    other_snapshot = service.register_dataset_snapshot(
        _rows(), dataset_snapshot_id="other-snap-reg"
    )
    thresholds = (MetricThreshold("w4_smape", max_value=0.12),)
    candidate = _model_version("2.0.0", snapshot.dataset_snapshot_id)
    valid_run = service.validate_candidate(
        model_name=candidate.model_name,
        model_version=candidate.version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics={"w4_smape": 0.10, "p80_coverage": 0.82},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
        thresholds=thresholds,
    )
    wrong_model_run = service.validate_candidate(
        model_name="other_model_name",
        model_version=candidate.version,
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics={"w4_smape": 0.10, "p80_coverage": 0.82},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
        thresholds=thresholds,
    )
    wrong_version_run = service.validate_candidate(
        model_name=candidate.model_name,
        model_version="9.9.9",
        dataset_snapshot_id=snapshot.dataset_snapshot_id,
        metrics={"w4_smape": 0.10, "p80_coverage": 0.82},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
        thresholds=thresholds,
    )
    wrong_snapshot_run = service.validate_candidate(
        model_name=candidate.model_name,
        model_version=candidate.version,
        dataset_snapshot_id=other_snapshot.dataset_snapshot_id,
        metrics={"w4_smape": 0.10, "p80_coverage": 0.82},
        baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
        thresholds=thresholds,
    )
    valid_card = _model_card(
        candidate.version,
        snapshot.dataset_snapshot_id,
        valid_run.validation_run_id,
    )

    cases = [
        (
            replace(valid_card, validation_run_id=wrong_model_run.validation_run_id),
            wrong_model_run,
            "validation run model name",
        ),
        (
            replace(valid_card, validation_run_id=wrong_version_run.validation_run_id),
            wrong_version_run,
            "validation run version",
        ),
        (
            replace(valid_card, validation_run_id=wrong_snapshot_run.validation_run_id),
            wrong_snapshot_run,
            "validation run dataset does not match model version",
        ),
        (
            replace(valid_card, model_name="other_model_name"),
            valid_run,
            "model card model name",
        ),
        (
            replace(valid_card, model_version="9.9.9"),
            valid_run,
            "model card version",
        ),
        (
            replace(valid_card, dataset_snapshot_id=other_snapshot.dataset_snapshot_id),
            valid_run,
            "model card dataset does not match model version",
        ),
        (
            replace(valid_card, validation_run_id="vr-mismatch"),
            valid_run,
            "model card validation run does not match",
        ),
    ]
    for bad_card, bad_run, expected_error in cases:
        with pytest.raises(LearningHubError, match=expected_error):
            service.register_model_version(
                model_version=candidate,
                model_card=bad_card,
                validation_run=bad_run,
            )
        assert repository.get_model_version(candidate.model_name, candidate.version) is None
        assert repository.get_model_card(candidate.model_name, candidate.version) is None

    client = _release_api_client(repository, registry)
    response = client.get(
        f"/learninghub/models/{candidate.model_name}",
        headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
    )
    assert response.status_code == 200
    assert response.json()["versions"] == []


@pytest.mark.parametrize(
    "release_type",
    [ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL],
)
@pytest.mark.parametrize(
    "mismatch_kind,error_pattern",
    [
        ("validation_model_name", "validation run model name"),
        ("validation_model_version", "validation run version"),
        ("validation_snapshot", "validation run dataset does not match model version"),
        ("card_model_name", "model card model name"),
        ("card_model_version", "model card version"),
        ("card_snapshot", "model card dataset does not match model version"),
    ],
)
def test_release_gate_rejects_mismatched_validation_and_card_after_restart(
    tmp_path,
    release_type: ReleaseType,
    mismatch_kind: str,
    error_pattern: str,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    db_path = tmp_path / "validation-binding.db"
    engine = SqliteEngine(str(db_path))
    try:
        repository = DurableLearningHubRepository(SqliteDocumentStore(engine))
        registry = MlflowRegistryAdapter(repository)
        service = LearningHubService(
            repository=repository,
            registry=registry,
            audit_log=DurableAuditLog(engine),
        )
        enable_model_publish(service, tenant_id="tenant-modeling")
        v1 = _prepare_candidate(service, "1.0.0")
        v2 = _prepare_candidate(service, "1.1.0")
        other_snapshot = service.register_dataset_snapshot(
            _rows(), dataset_snapshot_id="other-snap-gate"
        )
        card_v1 = repository.get_model_card(v1.model_name, v1.version)
        val_v1 = repository.get_validation_run(card_v1.validation_run_id)
        val_v2 = repository.get_validation_run(
            repository.get_model_card(v2.model_name, v2.version).validation_run_id
        )

        # Put a valid passing validation run on the SAME dataset snapshot under a different model.
        if mismatch_kind == "validation_model_name":
            foreign = replace(
                val_v1,
                validation_run_id="vr-foreign-model",
                model_name="other_model_name",
            )
            repository.save_validation_run(foreign)
            repository.save_model_card(
                replace(card_v1, validation_run_id=foreign.validation_run_id)
            )
        elif mismatch_kind == "validation_model_version":
            repository.save_model_card(
                replace(card_v1, validation_run_id=val_v2.validation_run_id)
            )
        elif mismatch_kind == "validation_snapshot":
            other_run = replace(
                val_v1,
                validation_run_id="vr-other-snapshot",
                dataset_snapshot_id=other_snapshot.dataset_snapshot_id,
            )
            repository.save_validation_run(other_run)
            repository.save_model_card(
                replace(card_v1, validation_run_id=other_run.validation_run_id)
            )
        elif mismatch_kind == "card_model_name":
            repository._store.put(
                repository._CARDS,
                f"{v1.model_name}:{v1.version}",
                replace(card_v1, model_name="other_model_name"),
                group_key=v1.model_name,
            )
        elif mismatch_kind == "card_model_version":
            repository._store.put(
                repository._CARDS,
                f"{v1.model_name}:{v1.version}",
                replace(card_v1, model_version="9.9.9"),
                group_key=v1.model_name,
            )
        elif mismatch_kind == "card_snapshot":
            repository.save_model_card(
                replace(card_v1, dataset_snapshot_id=other_snapshot.dataset_snapshot_id)
            )
    finally:
        engine.close()

    reopened = SqliteEngine(str(db_path))
    try:
        repository = DurableLearningHubRepository(SqliteDocumentStore(reopened))
        registry = MlflowRegistryAdapter(repository)
        service = LearningHubService(
            repository=repository,
            registry=registry,
            audit_log=DurableAuditLog(reopened),
        )
        with pytest.raises(LearningHubError, match=error_pattern):
            _request_release(
                service,
                model_name=v1.model_name,
                version=v1.version,
                release_type=release_type,
                reason="must reject mismatched validation/card identity",
                approval_id=f"approval-mismatch-{release_type.value}-{mismatch_kind}",
                rollback_target=v1.version,
                monitoring_window="48h",
                success_criteria=("binding matches",),
                fail_criteria=("binding mismatch accepted",),
            )
        assert repository.get_release_revision(v1.model_name) == 0
        assert repository.list_release_sagas(v1.model_name) == []
        for alias in ModelAlias:
            assert repository.get_alias(v1.model_name, alias) is None

        client = _release_api_client(repository, registry)
        response = client.get(
            f"/learninghub/models/{v1.model_name}",
            headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
        )
        assert response.status_code == 200
        by_version = {item["version"]: item for item in response.json()["versions"]}
        assert "validation_run" not in by_version[v1.version]
        assert by_version[v2.version]["validation_run"]["validation_run_id"] == val_v2.validation_run_id
    finally:
        reopened.close()


@pytest.mark.parametrize("field,value", [("model_name", "other-model"), ("model_version", "9.9.9")])
@pytest.mark.parametrize("phase", ["stage", "alias"])
@pytest.mark.parametrize("release_type", [ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL])
def test_release_rechecks_validation_binding_at_each_effect_boundary(
    monkeypatch, field: str, value: str, phase: str, release_type: ReleaseType,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(repository=repository, registry=registry)
    enable_model_publish(service, tenant_id="tenant-modeling")
    previous = _prepare_candidate(service, "1.0.0")
    _release_full(service, version=previous.version, rollback_target=previous.version)
    candidate = _prepare_candidate(service, "1.1.0")
    card = repository.get_model_card(candidate.model_name, candidate.version)
    validation = repository.get_validation_run(card.validation_run_id)
    save_saga = service._save_saga

    def replace_validation_after_gate(saga, **changes):
        saved = save_saga(saga, **changes)
        if ((phase == "stage" and "attempt" in changes)
            or (phase == "alias" and changes.get("state") is ReleaseSagaState.MODEL_STATE_APPLIED)):
            # Bypass repository binding check to simulate legacy storage corruption
            # and prove the saga still re-verifies binding at each effect boundary.
            repository._validation_runs[validation.validation_run_id] = replace(
                validation, **{field: value}
            )
        return saved

    monkeypatch.setattr(service, "_save_saga", replace_validation_after_gate)
    with pytest.raises(LearningHubError, match="compensated") as error:
        _request_release(
            service, model_name=candidate.model_name, version=candidate.version,
            release_type=release_type, reason="binding must be checked at each write boundary",
            approval_id=f"replace-run-{phase}-{field}", rollback_target=previous.version,
            monitoring_window="24h", success_criteria=("same validation",),
            fail_criteria=("foreign validation",),
        )
    assert "validation run" in str(error.value.__cause__)
    assert repository.get_model_version(candidate.model_name, candidate.version).stage is ModelStage.DEV
    for alias in (ModelAlias.PRODUCTION, ModelAlias.CHAMPION):
        assert repository.get_alias(candidate.model_name, alias).version == previous.version
        assert registry.get_by_alias(model_name=candidate.model_name, alias=alias).version == previous.version
    assert repository.get_alias(candidate.model_name, ModelAlias.SHADOW) is None
    assert repository.get_alias(candidate.model_name, ModelAlias.CANARY) is None
    response = _release_api_client(repository, registry).get(
        f"/learninghub/models/{candidate.model_name}",
        headers=auth_headers(Role.MODEL_OWNER, subject="ml-owner"),
    )
    assert response.status_code == 200
    by_version = {item["version"]: item for item in response.json()["versions"]}
    assert "validation_run" not in by_version[candidate.version]
    assert by_version[previous.version]["validation_run"]["model_version"] == previous.version


@pytest.mark.parametrize(
    "release_type,role,approver,expected",
    [
        ("SHADOW", "automated-validation-gate", "ml-owner", 201),
        ("SHADOW", "model-review-board", "ml-owner", 403),
        ("SHADOW", "model-owner", "ml-owner", 422),
        ("CANARY", "automated-validation-gate", "ml-owner", 403),
        ("FULL", "automated-validation-gate", "ml-owner", 403),
        ("ROLLBACK", "automated-validation-gate", "ml-owner", 403),
        ("CANARY", "automated-validation-gate", "reviewer-a", 422),
        ("FULL", "automated-validation-gate", "reviewer-a", 422),
        ("CANARY", "model-review-board", "reviewer-a", 201),
        ("FULL", "model-risk-owner", "reviewer-a", 201),
    ],
)
def test_release_api_uses_recorded_approval_policy(
    release_type: str, role: str, approver: str, expected: int,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(repository=repository, registry=registry)
    candidate = _prepare_candidate(service, "1.0.0")
    card = repository.get_model_card(candidate.model_name, candidate.version)
    repository.save_model_card(replace(card, approvals=(ModelCardApproval(approver=approver, role=role),)))
    client = _release_api_client(repository, registry, publish_enabled=True)
    headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")
    body = _release_body(release_type=release_type, approved_by=approver)
    spoofed = client.post("/learninghub/releases", json={**body, "requested_by": "other-actor"}, headers=headers)
    assert spoofed.status_code == 403
    assert spoofed.json()["detail"]["code"] == "UNTRUSTED_RELEASE_ACTOR"
    response = client.post("/learninghub/releases", json=body, headers=headers)
    assert response.status_code == expected, response.text
    if expected == 201:
        assert response.json()["requested_by"] == "ml-owner"
        assert response.json()["approved_by"] == approver
    elif expected == 403:
        assert response.json()["detail"]["code"] == "MODEL_RELEASE_SELF_REVIEW"
    else:
        assert "governance role" in response.json()["detail"]
    if expected != 201:
        assert repository.get_release_revision(candidate.model_name) == 0
        assert all(repository.get_alias(candidate.model_name, alias) is None for alias in ModelAlias)


def test_request_release_shadow_automated_gate_vs_tier2_governance_boundary() -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(
        repository=repository,
        registry=registry,
        audit_log=InMemoryAuditLog(),
    )
    enable_model_publish(service, tenant_id="tenant-modeling")
    candidate = _prepare_candidate(service, "1.0.0")
    card = repository.get_model_card(candidate.model_name, candidate.version)
    repository.save_model_card(
        replace(
            card,
            approvals=(
                ModelCardApproval(
                    approver="ml-owner",
                    role="automated-validation-gate",
                ),
            ),
        )
    )

    for prod_type in (ReleaseType.CANARY, ReleaseType.FULL):
        with pytest.raises(LearningHubError, match="self-review is prohibited"):
            _request_release(
                service,
                model_name=candidate.model_name,
                version=candidate.version,
                release_type=prod_type,
                reason="automated gate must not self-approve prod",
                approval_id=f"approval-auto-deny-{prod_type.value}",
                rollback_target=candidate.version,
                monitoring_window="48h",
                success_criteria=("ok",),
                fail_criteria=("fail",),
                requested_by="ml-owner",
                approved_by="ml-owner",
            )
        with pytest.raises(LearningHubError, match="governance role"):
            _request_release(
                service,
                model_name=candidate.model_name,
                version=candidate.version,
                release_type=prod_type,
                reason="automated gate must not approve prod even with distinct requester",
                approval_id=f"approval-auto-role-deny-{prod_type.value}",
                rollback_target=candidate.version,
                monitoring_window="48h",
                success_criteria=("ok",),
                fail_criteria=("fail",),
                requested_by="other-operator",
                approved_by="ml-owner",
            )

    decision = _request_release(
        service,
        model_name=candidate.model_name,
        version=candidate.version,
        release_type=ReleaseType.SHADOW,
        reason="tier 1 shadow automated validation gate",
        approval_id="approval-auto-shadow-ok",
        rollback_target=None,
        monitoring_window="24h",
        success_criteria=("shadow ok",),
        fail_criteria=("shadow fail",),
        requested_by="ml-owner",
        approved_by="ml-owner",
    )
    assert decision.release_type is ReleaseType.SHADOW
    assert repository.get_alias(candidate.model_name, ModelAlias.SHADOW).version == candidate.version


def _patient_sqlite_engine(path) -> SqliteEngine:
    """Wait for the other connection's whole registration, MLflow writes included.

    SQLite gives up on a held write lock after five seconds, which a loaded host
    can exceed. These cases check that writers serialize, not how fast they are;
    PostgreSQL waits on its advisory key without that limit.
    """
    engine = SqliteEngine(str(path))
    engine.execute("PRAGMA busy_timeout=120000")
    return engine


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("rebind_field", ["model_name", "model_version", "dataset_snapshot_id"])
def test_register_atomically_rejects_global_validation_run_id_rebind_and_keeps_original(
    tmp_path, durable: bool, rebind_field: str,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from modules.learninghub.infrastructure.repositories import LearningHubReleaseConflict
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    db_path = tmp_path / f"val-rebind-{rebind_field}.db"
    engine_a = _patient_sqlite_engine(db_path) if durable else None
    engine_b = _patient_sqlite_engine(db_path) if durable else None
    try:
        repo_a = (
            DurableLearningHubRepository(SqliteDocumentStore(engine_a))
            if durable
            else InMemoryLearningHubRepository()
        )
        repo_b = (
            DurableLearningHubRepository(SqliteDocumentStore(engine_b))
            if durable
            else repo_a
        )
        audit_a = DurableAuditLog(engine_a) if durable else InMemoryAuditLog()
        audit_b = DurableAuditLog(engine_b) if durable else audit_a
        service_a = LearningHubService(
            repository=repo_a, registry=MlflowRegistryAdapter(repo_a), audit_log=audit_a
        )
        service_b = (
            LearningHubService(
                repository=repo_b, registry=MlflowRegistryAdapter(repo_b), audit_log=audit_b
            )
            if durable
            else service_a
        )
        enable_model_publish(service_a, tenant_id="tenant-modeling")
        snap_a = service_a.register_dataset_snapshot(_rows(), dataset_snapshot_id="snap-bind-a")
        snap_b = service_a.register_dataset_snapshot(_rows(), dataset_snapshot_id="snap-bind-b")
        original = _prepare_candidate(service_a, "1.0.0")
        _release_full(service_a, version=original.version, rollback_target=original.version)
        orig_card = repo_a.get_model_card(original.model_name, original.version)
        orig_val = repo_a.get_validation_run(orig_card.validation_run_id)
        shared_run_id = orig_val.validation_run_id

        # Identical replay is idempotent and does not disturb original version or aliases.
        replayed = service_a.register_model_version(
            model_version=repo_a.get_model_version(original.model_name, original.version),
            model_card=orig_card,
            validation_run=orig_val,
        )
        assert replayed.version == original.version

        # Same identity with mutated evidence is rejected at register_model_version.
        with pytest.raises(LearningHubConflictError, match="different evidence"):
            service_a.register_model_version(
                model_version=original,
                model_card=orig_card,
                validation_run=replace(orig_val, metrics={"w4_smape": 0.01}),
            )

        # Build a conflicting (ModelVersion, ModelCard, ValidationRun) sharing validation_run_id.
        if rebind_field == "model_name":
            conflict_model_name = "other_bound_model"
            conflict_version = original.version
            conflict_snap = original.dataset_snapshot_id
        elif rebind_field == "model_version":
            conflict_model_name = original.model_name
            conflict_version = "9.9.9"
            conflict_snap = original.dataset_snapshot_id
        else:
            conflict_model_name = original.model_name
            conflict_version = "2.0.0"
            conflict_snap = snap_b.dataset_snapshot_id
        del snap_a

        conflict_mv = _model_version(conflict_version, conflict_snap)._replace(
            model_name=conflict_model_name
        )
        conflict_val = replace(
            orig_val,
            validation_run_id=shared_run_id,
            model_name=conflict_model_name,
            model_version=conflict_version,
            dataset_snapshot_id=conflict_snap,
        )
        conflict_card = replace(
            orig_card,
            model_name=conflict_model_name,
            model_version=conflict_version,
            dataset_snapshot_id=conflict_snap,
            validation_run_id=shared_run_id,
        )

        # Direct repository save rejects cross-identity rebind atomically.
        with pytest.raises(LearningHubReleaseConflict, match="already bound to"):
            repo_b.save_validation_run(conflict_val)

        # Concurrent register attempts serialize; conflicting candidate is rejected before writes.
        def try_register_conflict() -> str:
            try:
                service_b.register_model_version(
                    model_version=conflict_mv,
                    model_card=conflict_card,
                    validation_run=conflict_val,
                )
                return "accepted"
            except LearningHubConflictError:
                return "rejected"

        def try_replay_original() -> str:
            service_a.register_model_version(
                model_version=repo_a.get_model_version(original.model_name, original.version),
                model_card=orig_card,
                validation_run=orig_val,
            )
            return "replayed"

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_conflict = pool.submit(try_register_conflict)
            f_replay = pool.submit(try_replay_original)
            assert f_conflict.result() == "rejected"
            assert f_replay.result() == "replayed"

        assert repo_a.get_validation_run(shared_run_id) == orig_val
        assert repo_a.get_model_version(conflict_model_name, conflict_version) is None
        assert repo_a.get_model_card(conflict_model_name, conflict_version) is None
        assert repo_a.get_alias(original.model_name, ModelAlias.PRODUCTION).version == original.version
        assert repo_a.get_alias(original.model_name, ModelAlias.CHAMPION).version == original.version

        client = _release_api_client(repo_a, service_a.registry)
        headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")
        detail = client.get(f"/learninghub/models/{original.model_name}", headers=headers)
        assert detail.status_code == 200
        versions = {item["version"]: item for item in detail.json()["versions"]}
        assert list(versions.keys()) == [original.version]
        assert versions[original.version]["validation_run"]["validation_run_id"] == shared_run_id
        assert versions[original.version]["validation_run"]["model_name"] == original.model_name
        assert versions[original.version]["validation_run"]["model_version"] == original.version
        assert versions[original.version]["validation_run"]["dataset_snapshot_id"] == original.dataset_snapshot_id

        listed = client.get("/learninghub/models", headers=headers)
        assert listed.status_code == 200
        assert [item["model_name"] for item in listed.json()["items"]] == [original.model_name]
    finally:
        if engine_a is not None:
            engine_a.close()
        if engine_b is not None:
            engine_b.close()


def test_concurrent_first_register_same_validation_run_id_allows_only_one_owner(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    db_path = tmp_path / "concurrent-val-id.db"
    engine_a = _patient_sqlite_engine(db_path)
    engine_b = _patient_sqlite_engine(db_path)
    try:
        repo_a = DurableLearningHubRepository(SqliteDocumentStore(engine_a))
        repo_b = DurableLearningHubRepository(SqliteDocumentStore(engine_b))
        service_a = LearningHubService(
            repository=repo_a,
            registry=MlflowRegistryAdapter(repo_a),
            audit_log=DurableAuditLog(engine_a),
        )
        service_b = LearningHubService(
            repository=repo_b,
            registry=MlflowRegistryAdapter(repo_b),
            audit_log=DurableAuditLog(engine_b),
        )
        snap = service_a.register_dataset_snapshot(_rows(), dataset_snapshot_id="shared-race-snap")
        shared_id = "vr-global-race-001"
        base_run = service_a.validate_candidate(
            model_name="model_alpha",
            model_version="1.0.0",
            dataset_snapshot_id=snap.dataset_snapshot_id,
            metrics={"w4_smape": 0.10, "p80_coverage": 0.82},
            baseline_metrics={"w4_smape": 0.15, "p80_coverage": 0.78},
            thresholds=(MetricThreshold("w4_smape", max_value=0.12),),
        )
        run_a = replace(base_run, validation_run_id=shared_id, model_name="model_alpha")
        run_b = replace(base_run, validation_run_id=shared_id, model_name="model_beta")
        mv_a = _model_version("1.0.0", snap.dataset_snapshot_id)._replace(model_name="model_alpha")
        mv_b = _model_version("1.0.0", snap.dataset_snapshot_id)._replace(model_name="model_beta")
        card_a = _model_card("1.0.0", snap.dataset_snapshot_id, shared_id, model_name="model_alpha")
        card_b = _model_card("1.0.0", snap.dataset_snapshot_id, shared_id, model_name="model_beta")

        def register_one(service, mv, card, run) -> str:
            try:
                service.register_model_version(
                    model_version=mv, model_card=card, validation_run=run
                )
                return f"ok:{mv.model_name}"
            except LearningHubConflictError:
                return f"conflict:{mv.model_name}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(register_one, service_a, mv_a, card_a, run_a)
            fb = pool.submit(register_one, service_b, mv_b, card_b, run_b)
            results = sorted((fa.result(), fb.result()))

        assert (results == ["conflict:model_beta", "ok:model_alpha"]) or (
            results == ["conflict:model_alpha", "ok:model_beta"]
        )
        winner = "model_alpha" if "ok:model_alpha" in results else "model_beta"
        loser = "model_beta" if winner == "model_alpha" else "model_alpha"
        assert repo_a.get_validation_run(shared_id).model_name == winner
        assert repo_a.get_model_version(winner, "1.0.0") is not None
        assert repo_a.get_model_version(loser, "1.0.0") is None
        assert repo_a.get_model_card(loser, "1.0.0") is None
    finally:
        engine_a.close()
        engine_b.close()


@pytest.mark.parametrize("durable", [False, True], ids=["in-memory", "durable-sqlite"])
@pytest.mark.parametrize("release_type", [ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL])
def test_release_compensates_when_named_approval_revoked_after_stage_with_other_approval_present(
    tmp_path, monkeypatch, durable: bool, release_type: ReleaseType,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    db_path = tmp_path / f"saga-revoke-{release_type.value}.db"
    engine = SqliteEngine(str(db_path)) if durable else None
    engine_b = SqliteEngine(str(db_path)) if durable else None
    try:
        repository = (
            DurableLearningHubRepository(SqliteDocumentStore(engine))
            if durable
            else InMemoryLearningHubRepository()
        )
        registry = MlflowRegistryAdapter(repository)
        audit_log = DurableAuditLog(engine) if durable else InMemoryAuditLog()
        service = LearningHubService(
            repository=repository, registry=registry, audit_log=audit_log
        )
        enable_model_publish(service, tenant_id="tenant-modeling")
        previous = _prepare_candidate(service, "1.0.0")
        _release_full(service, version=previous.version, rollback_target=previous.version)
        candidate = _prepare_candidate(service, "1.1.0")
        card = repository.get_model_card(candidate.model_name, candidate.version)
        repository.save_model_card(
            replace(
                card,
                approvals=(
                    ModelCardApproval(approver="reviewer-a", role="model-review-board"),
                    ModelCardApproval(approver="reviewer-b", role="model-risk-owner"),
                ),
            )
        )
        if durable:
            # Use a separate SQLite connection to simulate concurrent revocation
            # between _release_effects steps without self-deadlocking on engine.lock.
            repo_b = DurableLearningHubRepository(SqliteDocumentStore(engine_b))
            client = _release_api_client(repo_b, MlflowRegistryAdapter(repo_b))
        else:
            client = _release_api_client(repository, registry)
        save_saga = service._save_saga
        revoked = False

        def revoke_named_approval_after_stage(saga, **changes):
            nonlocal revoked
            saved = save_saga(saga, **changes)
            if not revoked and changes.get("state") is ReleaseSagaState.MODEL_STATE_APPLIED:
                revoked = True
                resp = client.post(
                    f"/learninghub/models/{candidate.model_name}/versions/{candidate.version}/approval",
                    json={"decision": "rejected"},
                    headers=auth_headers(Role.RELEASE_OWNER, subject="reviewer-a"),
                )
                assert resp.status_code == 200, resp.text
                updated_card = repository.get_model_card(candidate.model_name, candidate.version)
                # Another approver remains approved, proving is_approved alone is insufficient.
                assert updated_card.is_approved is True
            return saved

        monkeypatch.setattr(service, "_save_saga", revoke_named_approval_after_stage)
        with pytest.raises(LearningHubError, match="compensated") as exc_info:
            _request_release(
                service,
                model_name=candidate.model_name,
                version=candidate.version,
                release_type=release_type,
                reason="named approval revoked after stage",
                approval_id=f"approval-revoke-{release_type.value}",
                rollback_target=previous.version,
                monitoring_window="24h",
                success_criteria=("ok",),
                fail_criteria=("revoked",),
                requested_by="ml-owner",
                approved_by="reviewer-a",
            )
        assert revoked is True
        assert "reviewer-a" in str(exc_info.value.__cause__)
        sagas = repository.list_release_sagas(candidate.model_name)
        assert sagas[-1].state is ReleaseSagaState.COMPENSATED
        assert repository.get_release_decision(sagas[-1].release_id) is None
        assert repository.get_model_version(candidate.model_name, candidate.version).stage is ModelStage.DEV
        assert repository.get_alias(candidate.model_name, ModelAlias.PRODUCTION).version == previous.version
        assert registry.get_by_alias(model_name=candidate.model_name, alias=ModelAlias.PRODUCTION).version == previous.version
        assert repository.get_alias(candidate.model_name, ModelAlias.SHADOW) is None
        assert repository.get_alias(candidate.model_name, ModelAlias.CANARY) is None
    finally:
        if engine is not None:
            engine.close()
        if engine_b is not None:
            engine_b.close()


@pytest.mark.parametrize("release_type", [ReleaseType.SHADOW, ReleaseType.CANARY, ReleaseType.FULL])
def test_release_compensates_when_card_checksum_changes_after_stage(
    monkeypatch, release_type: ReleaseType,
) -> None:
    repository = InMemoryLearningHubRepository()
    registry = MlflowRegistryAdapter(repository)
    service = LearningHubService(repository=repository, registry=registry)
    enable_model_publish(service, tenant_id="tenant-modeling")
    previous = _prepare_candidate(service, "1.0.0")
    _release_full(service, version=previous.version, rollback_target=previous.version)
    candidate = _prepare_candidate(service, "1.1.0")
    card = repository.get_model_card(candidate.model_name, candidate.version)
    save_saga = service._save_saga

    def mutate_card_after_stage(saga, **changes):
        saved = save_saga(saga, **changes)
        if changes.get("state") is ReleaseSagaState.MODEL_STATE_APPLIED:
            # Keep approvals intact so only card checksum detects the drift.
            repository.save_model_card(
                replace(card, intended_use="tampered after model state applied")
            )
        return saved

    monkeypatch.setattr(service, "_save_saga", mutate_card_after_stage)
    with pytest.raises(LearningHubError, match="compensated") as exc_info:
        _request_release(
            service,
            model_name=candidate.model_name,
            version=candidate.version,
            release_type=release_type,
            reason="card checksum drift after stage",
            approval_id=f"approval-checksum-{release_type.value}",
            rollback_target=previous.version,
            monitoring_window="24h",
            success_criteria=("ok",),
            fail_criteria=("drift",),
        )
    assert "changed" in str(exc_info.value.__cause__)
    assert repository.list_release_sagas(candidate.model_name)[-1].state is ReleaseSagaState.COMPENSATED
    assert repository.get_model_version(candidate.model_name, candidate.version).stage is ModelStage.DEV
    assert repository.get_alias(candidate.model_name, ModelAlias.PRODUCTION).version == previous.version
    assert repository.get_alias(candidate.model_name, ModelAlias.SHADOW) is None
    assert repository.get_alias(candidate.model_name, ModelAlias.CANARY) is None


_REGISTRY_BACKENDS = [
    "in-memory",
    "durable-sqlite",
    pytest.param(
        "postgresql",
        marks=pytest.mark.skipif(
            not os.environ.get("INTAKE_TEST_DATABASE_URL"),
            reason="INTAKE_TEST_DATABASE_URL is not configured",
        ),
    ),
]


def _registry_backend(backend: str, tmp_path, monkeypatch):
    """Return (engine, repository, artifact store, model name) for one backend."""
    from models.shared_ml import InMemoryArtifactStore
    from shared.infrastructure.persistence.repositories import DurableArtifactStore

    if backend == "in-memory":
        return None, InMemoryLearningHubRepository(), InMemoryArtifactStore(), DEFAULT_MODEL_NAME
    if backend == "durable-sqlite":
        engine, name = SqliteEngine(str(tmp_path / "registry.db")), DEFAULT_MODEL_NAME
    else:
        # PostgreSQL has no local path to place the default tracking store by, and
        # a shared test database keeps the models of earlier runs.
        monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'mlflow.db'}")
        engine, name = (
            PostgresEngine(
                os.environ["INTAKE_TEST_DATABASE_URL"],
                bootstrap=True, validate_schema=False, min_pool_size=1, max_pool_size=2,
            ),
            f"{DEFAULT_MODEL_NAME}_{uuid4().hex}",
        )
    store = SqliteDocumentStore(engine)
    return engine, DurableLearningHubRepository(store), DurableArtifactStore(store), name


def _registered_state(repository, registry, client, headers, model_name: str, version: str) -> dict:
    """Everything an operator or the runtime reads back about one registered version."""
    card = repository.get_model_card(model_name, version)
    evidence = client.get(f"/learninghub/models/{model_name}/evidence", headers=headers)
    detail = client.get(f"/learninghub/models/{model_name}", headers=headers)
    assert (evidence.status_code, detail.status_code) == (200, 200)
    manifest = evidence.json()
    manifest.pop("generated_at")
    return {
        "version": repository.get_model_version(model_name, version),
        "remote": registry._to_domain(registry._require_model_version(model_name, version)),
        "card": card,
        "run": repository.get_validation_run(card.validation_run_id),
        "aliases": {
            alias: (
                getattr(repository.get_alias(model_name, alias), "version", None),
                getattr(registry.get_by_alias(model_name=model_name, alias=alias), "version", None),
            )
            for alias in ModelAlias
        },
        "detail": detail.json(),
        "evidence": manifest,
        "runtime": _runtime_admission(registry, model_name),
    }


def _runtime_admission(registry, model_name: str) -> object:
    """What the production runtime admits for the model's production alias."""
    from models.shared_ml.production_runtime import MlflowProductionModelRuntime

    runtime = MlflowProductionModelRuntime(
        tracking_uri=registry.tracking_uri, client=registry.client,
        model_names={"learninghub": model_name},
    )
    production = registry.get_by_alias(model_name=model_name, alias=ModelAlias.PRODUCTION)
    if production is None:
        return None
    # Test models lack production lineage, so compare what the runtime reads
    # from the registry along with its verdict on it.
    remote = registry.client.get_model_version_by_alias(model_name, ModelAlias.PRODUCTION.value)
    read = {
        "model_version": production.version,
        "registry_version": str(remote.version),
        "stage": remote.current_stage,
        "tags": dict(remote.tags),
        "aliases": sorted(remote.aliases),
    }
    try:
        read["admission"] = runtime.read_admission(
            service="learninghub",
            expected_feature_schema_version=production.feature_schema_version,
        )
    except Exception as exc:
        read["admission"] = ("refused", type(exc).__name__, str(exc))
    return read


@pytest.mark.parametrize("backend", _REGISTRY_BACKENDS)
@pytest.mark.parametrize(
    "failure",
    [
        "artifact-lineage", "run-lineage", "remote-write", "card-write", "sql-error",
        "sql-after-remote-version", "sql-after-remote-alias", "commit-failure",
    ],
)
def test_failed_reregistration_keeps_the_registered_version_and_its_evidence(
    tmp_path, monkeypatch, backend: str, failure: str,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.app.routes.learninghub import create_learninghub_router
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    engine, repository, artifacts, name = _registry_backend(backend, tmp_path, monkeypatch)
    if failure in {"sql-error", "commit-failure"} and engine is None:
        pytest.skip("only a SQL backend can fail a statement inside its transaction")
    try:
        registry = MlflowRegistryAdapter(repository)
        service = LearningHubService(
            repository=repository, registry=registry, artifact_store=artifacts,
            audit_log=DurableAuditLog(engine) if engine is not None else InMemoryAuditLog(),
        )
        enable_model_publish(service, tenant_id="tenant-modeling")
        version = _prepare_candidate(
            service, "1.0.0", model_name=name, decision_policy=_policy_for_model(name)
        ).version
        _release_full(service, version=version, rollback_target=version, model_name=name)
        app = FastAPI()
        app.include_router(create_learninghub_router(
            repository=repository, registry=registry, artifact_store=artifacts))
        client = TestClient(app)
        headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")
        before = _registered_state(repository, registry, client, headers, name, version)
        assert before["detail"]["versions"][0]["validation_run"]["passed"] is True
        assert before["runtime"]["model_version"] == version

        # A new snapshot, run and card that agree with each other.
        snapshot = service.register_dataset_snapshot(_rows(), dataset_snapshot_id=f"{name}-replacement")
        run = replace(
            before["run"],
            validation_run_id=f"vr-{name}-replacement",
            dataset_snapshot_id=snapshot.dataset_snapshot_id,
        )
        replacement = before["version"]._replace(dataset_snapshot_id=snapshot.dataset_snapshot_id)
        card = replace(
            before["card"],
            dataset_snapshot_id=snapshot.dataset_snapshot_id,
            validation_run_id=run.validation_run_id,
        )
        expected = {
            "artifact-lineage": "immutable artifact lineage",
            "run-lineage": "immutable run lineage",
            "remote-write": "injected remote failure",
            "card-write": "injected card failure",
            "sql-error": "no_such_relation",
            "sql-after-remote-version": "no_such_relation|injected durable failure",
            "sql-after-remote-alias": "no_such_relation|injected durable failure",
            "commit-failure": "duplicate key|FOREIGN KEY constraint failed",
        }[failure]
        remote_effects = {
            "remote-write", "sql-after-remote-version", "sql-after-remote-alias", "commit-failure",
        }
        remote_writes: list[str] = []
        inner_completed = False
        write_tags = registry._write_model_version_tags

        def assert_remote_mutated() -> None:
            remote_mv = registry._require_model_version(name, version)
            assert remote_mv.tags.get(registry._tag("dataset_snapshot_id")) == snapshot.dataset_snapshot_id
            assert remote_mv.current_stage == "Staging"
            assert registry.get_by_alias(model_name=name, alias=ModelAlias.SHADOW).version == version

        if failure == "artifact-lineage":
            replacement = replacement._replace(artifact_uri="s3://models/other-artifact")
        elif failure == "run-lineage":
            replacement = replacement._replace(run_id="another-training-run")
        elif failure == "remote-write":
            transition = registry._transition_mlflow_stage

            def fail_once(*args, **kwargs):
                monkeypatch.setattr(registry, "_transition_mlflow_stage", transition)
                raise RuntimeError(expected)

            monkeypatch.setattr(registry, "_transition_mlflow_stage", fail_once)
        elif failure in {"sql-after-remote-version", "sql-after-remote-alias"}:
            # MLflow already carries the new tags, stage and an extra alias when
            # the durable write fails; PostgreSQL then aborts the transaction.
            assert before["version"].stage is ModelStage.PRODUCTION
            replacement = replacement._replace(
                stage=ModelStage.SHADOW,
                aliases=replacement.aliases | {ModelAlias.SHADOW},
            )
            method = "save_model_version" if failure.endswith("version") else "set_alias"
            durable_write = getattr(repository, method)

            def fail_durable_once(*args, **kwargs):
                monkeypatch.setattr(repository, method, durable_write)
                assert_remote_mutated()
                if engine is not None:
                    engine.execute("INSERT INTO no_such_relation VALUES (1)")
                raise RuntimeError("injected durable failure")

            monkeypatch.setattr(repository, method, fail_durable_once)
        elif failure == "commit-failure":
            # MLflow already carries the new tags, stage and an extra alias and
            # register_model_version returns cleanly; the outer database COMMIT
            # then fails on a deferred constraint violation.
            assert before["version"].stage is ModelStage.PRODUCTION
            replacement = replacement._replace(
                stage=ModelStage.SHADOW,
                aliases=replacement.aliases | {ModelAlias.SHADOW},
            )
            register_remote = registry.register_model_version

            def register_then_fail_commit(*args, **kwargs):
                nonlocal inner_completed
                result = register_remote(*args, **kwargs)
                assert_remote_mutated()
                inner_completed = True
                if getattr(engine, "dialect", None) == "postgresql":
                    engine.execute(
                        "CREATE TEMP TABLE _test_commit_fail "
                        "(k INT PRIMARY KEY DEFERRABLE INITIALLY DEFERRED) ON COMMIT DROP"
                    )
                    engine.execute("INSERT INTO _test_commit_fail VALUES (1), (1)")
                else:
                    engine.execute("PRAGMA defer_foreign_keys = ON")
                    engine.execute("CREATE TEMP TABLE _test_commit_fail_p (id INT PRIMARY KEY)")
                    engine.execute(
                        "CREATE TEMP TABLE _test_commit_fail_c "
                        "(pid INT REFERENCES _test_commit_fail_p(id))"
                    )
                    engine.execute("INSERT INTO _test_commit_fail_c VALUES (999)")
                return result

            monkeypatch.setattr(registry, "register_model_version", register_then_fail_commit)
        else:
            save_card = repository.save_model_card

            def fail_card_once(value):
                monkeypatch.setattr(repository, "save_model_card", save_card)
                if failure == "sql-error":
                    engine.execute("INSERT INTO no_such_relation VALUES (1)")
                raise RuntimeError(expected)

            monkeypatch.setattr(repository, "save_model_card", fail_card_once)

        def record_tags(*args, **kwargs):
            remote_writes.append("tags")
            return write_tags(*args, **kwargs)

        monkeypatch.setattr(registry, "_write_model_version_tags", record_tags)
        with pytest.raises(Exception, match=expected):
            service.register_model_version(
                model_version=replacement, model_card=card, validation_run=run
            )

        # Lineage and card refusals stop before MLflow; the rest leave remote
        # writes that are undone only after the transaction has ended.
        if failure == "commit-failure":
            assert inner_completed is True
        assert bool(remote_writes) is (failure in remote_effects)
        assert repository.get_validation_run(run.validation_run_id) is None
        assert _registered_state(repository, registry, client, headers, name, version) == before
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("backend", _REGISTRY_BACKENDS)
@pytest.mark.parametrize("artifact_kind", ["model", "other"], ids=["existing-slot", "new-slot"])
def test_registration_api_refusal_keeps_model_artifact_detail_and_evidence(
    tmp_path, monkeypatch, backend: str, artifact_kind: str,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    engine, repository, artifacts, name = _registry_backend(backend, tmp_path, monkeypatch)
    try:
        registry = MlflowRegistryAdapter(repository)
        service = LearningHubService(
            repository=repository, registry=registry, artifact_store=artifacts,
            audit_log=InMemoryAuditLog(),
        )
        for snapshot_id in ("api-original", "api-replacement"):
            service.register_dataset_snapshot(_rows(), dataset_snapshot_id=f"{name}-{snapshot_id}")
        client = _release_api_client(repository, registry, artifact_store=artifacts)
        headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")
        path = f"/learninghub/models/{name}/versions"
        created = client.post(
            path, json=_registration_body(f"{name}-api-original"), headers=headers
        )
        assert created.status_code == 201
        before = _registered_state(repository, registry, client, headers, name, "2.0.0")
        slot = f"{name}/2.0.0/{artifact_kind}"
        slot_before = artifacts.get_artifact(slot)
        assert (slot_before is not None) is (artifact_kind == "model")

        refused = client.post(
            path,
            json={
                **_registration_body(f"{name}-api-replacement"),
                "artifact_content": "another-model",
                "artifact_kind": artifact_kind,
            },
            headers=headers,
        )

        assert refused.status_code == 422
        assert "immutable artifact lineage" in refused.json()["detail"]
        assert artifacts.get_artifact(slot) == slot_before
        after = _registered_state(repository, registry, client, headers, name, "2.0.0")
        assert after == before
        entry = after["evidence"]["versions"][0]
        assert entry["validation_run_id"] == created.json()["validation"]["validation_run_id"]
        assert entry["artifact_uri"] in {artifact["uri"] for artifact in entry["artifacts"]}
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize(
    "backend",
    [
        "durable-sqlite",
        pytest.param(
            "postgresql",
            marks=pytest.mark.skipif(
                not os.environ.get("INTAKE_TEST_DATABASE_URL"),
                reason="INTAKE_TEST_DATABASE_URL is not configured",
            ),
        ),
    ],
)
def test_durable_artifact_store_restore_artifact_reverts_slots_and_created_at(
    tmp_path, monkeypatch, backend: str,
) -> None:
    from shared.auth import Role
    from tests.integration._authz import auth_headers

    engine, repository, artifacts, name = _registry_backend(backend, tmp_path, monkeypatch)
    try:
        registry = MlflowRegistryAdapter(repository)
        service = LearningHubService(
            repository=repository, registry=registry, artifact_store=artifacts,
            audit_log=InMemoryAuditLog(),
        )
        service.register_dataset_snapshot(_rows(), dataset_snapshot_id=f"{name}-restore-snap")
        client = _release_api_client(repository, registry, artifact_store=artifacts)
        headers = auth_headers(Role.MODEL_OWNER, subject="ml-owner")
        created = client.post(
            f"/learninghub/models/{name}/versions",
            json=_registration_body(f"{name}-restore-snap"),
            headers=headers,
        )
        assert created.status_code == 201
        before = _registered_state(repository, registry, client, headers, name, "2.0.0")
        existing_slot = f"{name}/2.0.0/model"
        new_slot = f"{name}/2.0.0/other"
        slot_before = artifacts.get_artifact(existing_slot)
        assert slot_before is not None
        assert artifacts.get_artifact(new_slot) is None

        artifacts.put_artifact(
            model_name=name, version="2.0.0", kind="model", data=b"overwritten-model"
        )
        artifacts.put_artifact(
            model_name=name, version="2.0.0", kind="other", data=b"new-slot-bytes"
        )
        assert artifacts.get_artifact(existing_slot) != slot_before
        assert artifacts.get_artifact(new_slot) is not None

        artifacts.restore_artifact(existing_slot, slot_before)
        artifacts.restore_artifact(new_slot, None)
        assert artifacts.get_artifact(existing_slot) == slot_before
        assert artifacts.get_artifact(new_slot) is None
        assert _registered_state(repository, registry, client, headers, name, "2.0.0") == before
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("backend", _REGISTRY_BACKENDS)
def test_rollback_refuses_backtest_receipt_replaced_between_intent_and_first_stage(
    tmp_path, monkeypatch, backend: str,
) -> None:
    engine, repository, _, name = _registry_backend(backend, tmp_path, monkeypatch)
    try:
        registry = MlflowRegistryAdapter(repository)
        service = LearningHubService(
            repository=repository, registry=registry,
            audit_log=DurableAuditLog(engine) if engine is not None else InMemoryAuditLog(),
        )
        enable_model_publish(service, tenant_id="tenant-modeling")
        target = _prepare_candidate(
            service, "1.0.0", model_name=name, decision_policy=_policy_for_model(name)
        )
        _release_full(
            service, version=target.version, rollback_target=target.version, model_name=name
        )
        current = _prepare_candidate(
            service, "1.1.0", model_name=name, decision_policy=_policy_for_model(name)
        )
        _release_full(
            service, version=current.version, rollback_target=target.version, model_name=name
        )
        newer_receipt_id = f"bt-newer-{name}"
        before = {v: repository.get_model_version(name, v) for v in (target.version, current.version)}
        original_receipt = repository.get_backtest_receipt(name, target.version)
        execute = service._execute_release_saga
        replace_receipt = True

        def execute_after_intent(saga):
            assert repository.get_release_saga(saga.release_id).state is ReleaseSagaState.INTENT_RECORDED
            assert saga.decision.backtest_receipt_id == original_receipt.receipt_id
            if replace_receipt:
                service.register_backtest_receipt(
                    replace(original_receipt, receipt_id=newer_receipt_id, audit_event_id=None)
                )
            return execute(saga)

        monkeypatch.setattr(service, "_execute_release_saga", execute_after_intent)

        def rollback(approval_id: str) -> ModelReleaseDecision:
            return _request_release(
                service, model_name=name, version=current.version,
                release_type=ReleaseType.ROLLBACK, reason="return to previous production",
                approval_id=approval_id, rollback_target=target.version,
                monitoring_window="immediate", success_criteria=("previous model serves",),
                fail_criteria=("receipt changed",),
            )

        with pytest.raises(LearningHubError, match="compensated") as exc_info:
            rollback("rollback-raced")

        assert "backtest receipt bound to release decision" in str(exc_info.value.__cause__)
        saga = repository.list_release_sagas(name)[-1]
        assert saga.state is ReleaseSagaState.COMPENSATED
        assert repository.get_release_decision(saga.release_id) is None
        assert {v: repository.get_model_version(name, v) for v in before} == before
        for alias, expected in (
            (ModelAlias.PRODUCTION, current.version),
            (ModelAlias.CHAMPION, current.version),
            (ModelAlias.PREVIOUS_PRODUCTION, target.version),
        ):
            assert repository.get_alias(name, alias).version == expected
            assert registry.get_by_alias(model_name=name, alias=alias).version == expected

        # A new rollback records the newer receipt and carries that same one everywhere.
        original_receipt = repository.get_backtest_receipt(name, target.version)
        replace_receipt = False
        decision = rollback("rollback-retried")
        restored = repository.get_alias(name, ModelAlias.PRODUCTION)
        assert restored.version == target.version
        assert restored.artifact_uri == target.artifact_uri
        assert decision.backtest_receipt_id == newer_receipt_id
        assert restored.monitoring_config["backtest_receipt_id"] == newer_receipt_id
    finally:
        if engine is not None:
            engine.close()


@pytest.mark.parametrize("backend", _REGISTRY_BACKENDS)
@pytest.mark.parametrize(
    "defect",
    ["failed", "wrong-snapshot", "wrong-code-version", "wrong-policy"],
)
def test_rollback_refuses_a_target_whose_latest_receipt_failed_before_intent(
    tmp_path, monkeypatch, backend: str, defect: str,
) -> None:
    from models.shared_ml import ValidationStatus

    engine, repository, _, name = _registry_backend(backend, tmp_path, monkeypatch)
    try:
        registry = MlflowRegistryAdapter(repository)
        service = LearningHubService(
            repository=repository, registry=registry,
            audit_log=DurableAuditLog(engine) if engine is not None else InMemoryAuditLog(),
        )
        enable_model_publish(service, tenant_id="tenant-modeling")
        target = _prepare_candidate(
            service, "1.0.0", model_name=name, decision_policy=_policy_for_model(name)
        )
        _release_full(
            service, version=target.version, rollback_target=target.version, model_name=name
        )
        current = _prepare_candidate(
            service, "1.1.0", model_name=name, decision_policy=_policy_for_model(name)
        )
        _release_full(
            service, version=current.version, rollback_target=target.version, model_name=name
        )
        # The target keeps its PASSED validation run and approved card, but its
        # latest backtest receipt is invalid before anyone asks for the rollback.
        passed = repository.get_backtest_receipt(name, target.version)
        overrides, expected_message = {
            "failed": ({"status": ValidationStatus.FAILED}, "backtest gate failed"),
            "wrong-snapshot": (
                {"dataset_snapshot_id": "other-snapshot"},
                "stale backtest receipt.*dataset snapshot",
            ),
            "wrong-code-version": (
                {"code_version": "0" * 40},
                "stale backtest receipt.*code version",
            ),
            "wrong-policy": (
                {"decision_policy_version_id": "other-policy-v9"},
                "stale backtest receipt.*decision policy",
            ),
        }[defect]
        invalid = service.register_backtest_receipt(
            replace(
                passed,
                receipt_id=f"bt-{defect}-{name}",
                audit_event_id=None,
                **overrides,
            )
        )
        assert repository.get_backtest_receipt(name, target.version) == invalid
        before = {v: repository.get_model_version(name, v) for v in (target.version, current.version)}
        revision_before = repository.get_release_revision(name)
        sagas_before = len(repository.list_release_sagas(name))
        runtime_before = _runtime_admission(registry, name)
        assert runtime_before["model_version"] == current.version

        with pytest.raises(LearningHubError, match=expected_message):
            _request_release(
                service, model_name=name, version=current.version,
                release_type=ReleaseType.ROLLBACK, reason="return to previous production",
                approval_id=f"rollback-{defect}-receipt", rollback_target=target.version,
                monitoring_window="immediate", success_criteria=("previous model serves",),
                fail_criteria=("receipt invalid",),
            )

        assert repository.get_release_revision(name) == revision_before
        assert len(repository.list_release_sagas(name)) == sagas_before
        assert {v: repository.get_model_version(name, v) for v in before} == before
        for alias, expected in (
            (ModelAlias.PRODUCTION, current.version),
            (ModelAlias.CHAMPION, current.version),
            (ModelAlias.PREVIOUS_PRODUCTION, target.version),
        ):
            assert repository.get_alias(name, alias).version == expected
            assert registry.get_by_alias(model_name=name, alias=alias).version == expected
        assert _runtime_admission(registry, name) == runtime_before
    finally:
        if engine is not None:
            engine.close()


def test_validation_runs_match_uses_the_shared_evidence_value_rules() -> None:
    from decimal import Decimal

    from modules.learninghub.infrastructure.repositories import validation_runs_match

    service = LearningHubService(repository=InMemoryLearningHubRepository())
    candidate = _prepare_candidate(service, "1.0.0")
    card = service.repository.get_model_card(candidate.model_name, candidate.version)
    run = service.repository.get_validation_run(card.validation_run_id)

    def pair(left, right) -> bool:
        return validation_runs_match(
            replace(run, metrics={"m": left}), replace(run, metrics={"m": right})
        )

    assert validation_runs_match(run, replace(run))
    assert pair(float("nan"), float("nan"))
    assert pair(1, 1.0) and pair(0.5, Decimal("0.5"))
    assert not pair(True, 1.0)
    assert not pair(0.0, None)
    assert not pair(float("nan"), float("inf"))
    assert pair((1, 2), (1, 2)) and not pair((1, 2), [1, 2])
    assert not validation_runs_match(run, replace(run, model_version="9.9.9"))
    assert not validation_runs_match(run, replace(run, validation_run_id="vr-other"))
