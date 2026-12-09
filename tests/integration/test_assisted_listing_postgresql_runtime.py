from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.app.routes.listings import IntakeSubmissionReceipt, UrlIntakeRequest
from apps.api.oday_api.main import create_app
from modules.listing.application.intake_workflow_bootstrap import initialize_intake_workflow
from shared.infrastructure.persistence.assisted_listing_intake import (
    ALL_TABLES,
    AssistedIntakePersistenceConflict,
    apply_upgrade_to_database,
    manifest_checksum,
    migration_steps,
)
from shared.infrastructure.persistence.factory import build_persistence
from shared.infrastructure.persistence.postgresql import (
    _REQUIRED_RELATIONS,
    PostgresEngine,
)
from tests.intake_workflow_fixture import (
    SyntheticIntakeAuditRetention,
    SyntheticIntakeWorkflowPolicy,
)
from tests.integration._gcs_worm_stub import owned_production_gcs_worm

pytestmark = pytest.mark.requires_live_env

TENANT_ID = "00000000-0000-0000-0000-000000000001"
ACTOR_ID = "00000000-0000-0000-0000-000000000101"
REVIEWER_ID = "00000000-0000-0000-0000-000000000102"
OWNER_ID = "00000000-0000-0000-0000-000000000105"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _database_url(database) -> str:
    params = database.server.admin_params
    user = quote(str(params.get("user") or "postgres"), safe="")
    password = str(params.get("password") or "")
    credentials = user + (f":{quote(password, safe='')}" if password else "")
    host = str(params.get("host") or "127.0.0.1")
    port = str(params.get("port") or "5432")
    dbname = quote(database.dbname, safe="")
    if host.startswith("/"):
        return (
            f"postgresql://{credentials}@/{dbname}"
            f"?host={quote(host, safe='')}&port={port}"
        )
    return (
        f"postgresql://{credentials}@{host}:{port}/{dbname}"
    )


# The relations this helper stands in for. `PostgresEngine` refuses to boot
# unless every name in `_REQUIRED_RELATIONS` resolves; the ones under
# `odp_runtime.` are created by `apply_upgrade_to_database`, and everything
# else has to come from here. Naming the split explicitly lets
# `_install_canonical_runtime` assert its own coverage instead of trusting that
# whoever adds a required relation also remembers this file -- which is exactly
# what did not happen for `workflow.decision_policies`, added to
# `_REQUIRED_RELATIONS` by ODP-FORECAST-ALERT-POLICY-001 while this fixture
# stayed as it was. Nothing caught it because the marker expression that this
# branch splits kept these tests out of CI entirely.
_INTAKE_MIGRATION_SCHEMA = "odp_runtime"

_CANONICAL_STUB_DDL = """
    CREATE SCHEMA IF NOT EXISTS core;
    CREATE SCHEMA IF NOT EXISTS workflow;
    CREATE SCHEMA IF NOT EXISTS pricing;
    CREATE TABLE IF NOT EXISTS core.tenants (
        tenant_id UUID PRIMARY KEY,
        tenant_name TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL
    );
    CREATE TABLE IF NOT EXISTS core.brands (brand_id UUID PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS core.address_locations (
        address_id UUID PRIMARY KEY
    );
    CREATE TABLE IF NOT EXISTS core.stores (store_id UUID PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS core.machines (machine_id UUID PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS core.transactions (
        transaction_id UUID PRIMARY KEY
    );
    CREATE TABLE IF NOT EXISTS core.machine_cycles (cycle_id UUID PRIMARY KEY);
    -- Boot only needs the relation to resolve; the columns the decision-policy
    -- registry governs belong to its own tests, not to assisted-listing intake.
    CREATE TABLE IF NOT EXISTS workflow.decision_policies (
        policy_version_id VARCHAR(100) PRIMARY KEY
    );
    -- Relation-only boot stubs for this intake-specific fixture. Canonical
    -- exploration columns, approvals, budget triggers and FKs are verified
    -- separately against the full migrations in test_priceops_canonical_gate.
    CREATE TABLE IF NOT EXISTS workflow.decisions (decision_id UUID PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS workflow.approvals (approval_id UUID PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS pricing.exploration_gates (gate_id UUID PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS pricing.exploration_decisions (decision_id UUID PRIMARY KEY);
"""

_CANONICAL_STUB_RELATIONS = frozenset(
    re.findall(
        r"CREATE TABLE IF NOT EXISTS ([a-z_]+\.[a-z_]+)",
        _CANONICAL_STUB_DDL,
    )
)


def _install_canonical_runtime(database_url: str) -> None:
    expected = {
        relation
        for relation in _REQUIRED_RELATIONS
        if not relation.startswith(f"{_INTAKE_MIGRATION_SCHEMA}.")
    }
    uncovered = expected - _CANONICAL_STUB_RELATIONS
    if uncovered:
        raise AssertionError(
            "PostgresEngine requires relations this fixture does not create: "
            + ", ".join(sorted(uncovered))
            + ". Add them to _CANONICAL_STUB_DDL."
        )

    engine = PostgresEngine(database_url, validate_schema=False)
    try:
        engine.execute(_CANONICAL_STUB_DDL)
    finally:
        engine.close()


def _live_provider_validation() -> SimpleNamespace:
    return SimpleNamespace(
        ok=True,
        errors=(),
        mode=SimpleNamespace(value="live"),
    )


def _headers(subject_id: str, *, key: str | None = None) -> dict[str, str]:
    headers = {
        "x-subject-id": subject_id,
        "x-tenant-id": TENANT_ID,
        "x-roles": "site_reviewer,data_owner,expansion_user",
        "x-operator-role": "expansion-manager",
    }
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _retain_url_submission(app, *, key, url):
    """Persist retained V1 history through its real document/workflow owner.

    The old receipt owns a queued legacy job, not a native parser result. This
    setup never invokes either fresh HTTP URL writer.
    """
    store = app.state.assisted_intake_store
    request = UrlIntakeRequest(original_url=url, scope={"tenant_id": TENANT_ID})
    iid, jid, cid = (str(uuid4()) for _ in range(3))
    at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    intake = {
        "intake_id": iid, "state": "SUBMITTED", "intake_method": "URL",
        "scope": request.scope.model_dump(), "submitted_by": ACTOR_ID,
        "submitted_at": at, "updated_at": at, "version": 1,
        "job_id": jid, "correlation_id": cid,
        "original_url": url, "canonical_url": url, "policy_state": "POLICY_UNKNOWN",
        "fields": [], "audit": [], "processing_history": [{
            "transition_id": str(uuid4()), "from_state": None, "to_state": "SUBMITTED",
            "occurred_at": at, "actor": ACTOR_ID, "version_after": 1,
        }],
    }
    receipt = IntakeSubmissionReceipt(
        intake_id=iid, state="SUBMITTED", version=1, job_id=jid,
        correlation_id=cid, submitted_at=at,
    ).model_dump(mode="json")
    digest = hashlib.sha256(json.dumps(request.model_dump(), sort_keys=True, default=str).encode()).hexdigest()
    store.refresh(TENANT_ID)
    with store.transaction():
        store.intakes[iid] = intake
        initialize_intake_workflow(store, intake, SyntheticIntakeWorkflowPolicy())
        store.jobs[jid] = {
            "job_id": jid, "intake_id": iid, "tenant_id": TENANT_ID,
            "status": "QUEUED", "checkpoint": "RETRIEVING", "attempt": 0,
            "version": 1, "correlation_id": cid,
        }
        store.replays[f"{TENANT_ID}:{ACTOR_ID}:submitUrlIntake:_collection:{key}"] = (digest, deepcopy(receipt), 202)
        store.flush()
    return receipt


def _configure_production(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    database_url: str,
) -> None:
    monkeypatch.setenv("ODP_DEPLOY_ENV", "production")
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODP_PERSISTENCE", "postgresql")
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)
    monkeypatch.setenv(
        "ODP_INTAKE_CURSOR_SIGNING_KEY",
        "production-test-cursor-signing-key-0001",
    )
    monkeypatch.setenv(
        "ODP_AUDIT_WORM_LOCAL_PATH",
        str(tmp_path / "worm"),
    )
    monkeypatch.setenv(
        "MLFLOW_TRACKING_URI",
        f"sqlite:///{tmp_path / 'mlflow.sqlite3'}",
    )


def test_full_assisted_intake_stack_applies_and_validates(
    intake_blank_db,
) -> None:
    database_url = _database_url(intake_blank_db)

    result = apply_upgrade_to_database(database_url)

    assert result.steps == (
        "001_baseline.sql",
        "002_consistency.sql",
        "003_promotion_state.sql",
        "004_tenant_rls_lineage.sql",
        "005_decision_service_actor.sql",
        "006_workflow_schedule.sql",
        "007_workflow_pause_expectation.sql",
    )
    assert result.required_tables == ALL_TABLES
    with intake_blank_db.connect() as connection:
        missing = [
            relation
            for relation in ALL_TABLES
            if connection.execute(
                "SELECT to_regclass(%s)",
                (relation,),
            ).fetchone()[0]
            is None
        ]
    assert missing == []


def test_postgresql_batch_worker_result_survives_restart_in_live_operator_partition(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Synthetic production-mode wiring: API enqueue → worker → fresh API read."""
    from apps.worker.oday_worker.main import ODayWorker
    from shared.jobs.queue import JobStatus

    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)
    app = create_app(external_provider_validation=_live_provider_validation(), assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy())
    try:
        with TestClient(app) as client:
            enqueued = client.post(
                "/api/v1/jobs",
                json={
                    "job_type": "batch-listing-intake",
                    "payload": {"items": [{"item_id": "one", "address_raw": "Synthetic PG address"}]},
                },
                headers=_headers(ACTOR_ID),
            )
            assert enqueued.status_code == 202, enqueued.text
            bundle = app.state.persistence_bundle
            assert ODayWorker(persistence=bundle).run_once()
            completed = bundle.job_queue.get(enqueued.json()["job_id"])
            assert completed.status == JobStatus.SUCCEEDED
            intake_id = completed.payload["receipt"]["items"][0]["result_ref"]
            path = f"/api/v1/operator/network-listings/intake/{intake_id}"
            readback = client.get(path, headers=_headers(ACTOR_ID))
            assert readback.status_code == 200, readback.text
            assert readback.json()["tenantId"] == TENANT_ID
            assert readback.json()["submitter"] == ACTOR_ID
    finally:
        app.state.persistence_bundle.engine.close()

    restarted = create_app(external_provider_validation=_live_provider_validation(), assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy())
    try:
        with TestClient(restarted) as client:
            persisted = client.get(path, headers=_headers(ACTOR_ID))
            assert persisted.status_code == 200, persisted.text
            assert persisted.json()["id"] == intake_id
            assert persisted.json()["parsedFields"]["address"]["normalizedValue"] == "Synthetic PG address"
            foreign = client.get(path, headers={**_headers(ACTOR_ID), "x-tenant-id": str(uuid4())})
            assert foreign.status_code == 404
            assert restarted.state.persistence_bundle.operator_intake_repository.get_intake(intake_id) is None
    finally:
        restarted.state.persistence_bundle.engine.close()


@pytest.mark.requires_postgis  # canonical baseline DDL declares CREATE EXTENSION postgis
def test_full_stack_composes_after_canonical_migration_and_is_idempotent(
    intake_blank_db,
) -> None:
    database_url = _database_url(intake_blank_db)
    canonical_sql = (
        REPO_ROOT
        / "infra/db/migrations/000001_baseline_canonical_schema.sql"
    ).read_text(encoding="utf-8")
    with intake_blank_db.connect() as connection:
        connection.execute(canonical_sql)

    first = apply_upgrade_to_database(database_url)
    repeated = apply_upgrade_to_database(database_url)

    assert repeated == first
    with intake_blank_db.connect() as connection:
        marker = connection.execute(
            """
            SELECT manifest_sha256
            FROM odp_runtime.assisted_intake_schema_migrations
            WHERE migration_name = '001-007'
            """
        ).fetchone()
        assert marker is not None
        assert marker[0] == first.manifest_sha256
        six_step = connection.execute(
            "SELECT manifest_sha256 FROM odp_runtime.assisted_intake_schema_migrations "
            "WHERE migration_name = '001-006'"
        ).fetchone()
        assert six_step == (manifest_checksum(migration_steps()[:6]),)
        for relation, columns in {
            "expansion.listings": {
                "tenant_id",
                "property_id",
                "lifecycle_state",
                "current_revision_id",
                "version",
            },
            "expansion.candidate_sites": {
                "tenant_id",
                "property_id",
                "promotion_decision_id",
                "status",
                "version",
            },
            "audit.audit_events": {
                "tenant_id",
                "sequence_no",
                "resource_type",
                "event_sha256",
                "legal_hold",
            },
        }.items():
            schema, table = relation.split(".", maxsplit=1)
            installed = {
                row[0]
                for row in connection.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = %s AND table_name = %s
                    """,
                    (schema, table),
                ).fetchall()
            }
            assert columns <= installed


def test_production_api_boots_with_postgresql_and_fails_on_missing_intake_schema(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    database_url = _database_url(intake_blank_db)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)

    with pytest.raises(
        RuntimeError,
        match="Assisted Listing Intake schema is incomplete",
    ):
        create_app(external_provider_validation=_live_provider_validation(), assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy())

    apply_upgrade_to_database(database_url)
    app = create_app(
        external_provider_validation=_live_provider_validation(),
        assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy(),
    )
    try:
        assert app.state.persistence_bundle.mode == "postgresql"
        assert app.state.persistence_bundle.is_production is True
        assert app.state.assisted_intake_store is not None
    finally:
        app.state.persistence_bundle.engine.close()


def test_assisted_intake_http_state_survives_postgresql_restart(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)

    app = create_app(
        external_provider_validation=_live_provider_validation(),
        assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy(),
    )
    client = TestClient(app)
    submit_key = f"production-submit-{uuid4()}"
    retained = _retain_url_submission(app, key=submit_key, url="https://example.com/listings/production-1")
    submitted = client.post(
        "/api/v1/intakes/url",
        json={
            "original_url": "https://example.com/listings/production-1",
            "scope": {"tenant_id": TENANT_ID},
        },
        headers=_headers(ACTOR_ID, key=submit_key),
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.headers["Idempotency-Replayed"] == "true"
    receipt = submitted.json()
    assert receipt == retained

    assigned = client.put(
        f"/api/v1/intakes/{receipt['intake_id']}/assignment",
        json={
            "owner_subject_id": OWNER_ID,
            "owner_role": "data-steward",
            "due_at": "2026-07-30T12:00:00Z",
            "reason": "Production persistence verification",
        },
        headers={
            **_headers(ACTOR_ID, key=f"production-assign-{uuid4()}"),
            "If-Match": 'W/"1"',
        },
    )
    assert assigned.status_code == 200, assigned.text

    state = app.state.assisted_intake_store
    state.refresh(TENANT_ID)
    state.intakes[receipt["intake_id"]]["state"] = "NEEDS_REVIEW"
    state.intakes[receipt["intake_id"]]["version"] += 1
    state.flush()
    corrected = client.post(
        f"/api/v1/intakes/{receipt['intake_id']}/corrections",
        json={
            "field_path": "address",
            "corrected_value": "台北市信義區測試路 1 號",
            "reason": "Identity correction restart verification",
            "risk_acknowledged": True,
        },
        headers={
            **_headers(ACTOR_ID, key=f"production-correction-{uuid4()}"),
            "If-Match": f'W/"{state.intakes[receipt["intake_id"]]["version"]}"',
        },
    )
    assert corrected.status_code == 201, corrected.text
    correction = corrected.json()
    app.state.persistence_bundle.engine.close()

    restarted = create_app(
        external_provider_validation=_live_provider_validation(),
        assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy(),
    )
    restarted_client = TestClient(restarted)
    try:
        detail = restarted_client.get(
            f"/api/v1/intakes/{receipt['intake_id']}",
            headers=_headers(ACTOR_ID),
        )
        assert detail.status_code == 200, detail.text
        assert detail.json()["assignment_id"] == assigned.json()["assignment_id"]

        job = restarted_client.get(
            f"/api/v1/jobs/{receipt['job_id']}/receipt",
            headers=_headers(ACTOR_ID),
        )
        assert job.status_code == 200, job.text
        assert job.json()["job_id"] == receipt["job_id"]

        decision = restarted_client.get(
            f"/api/v1/identity-decisions/{correction['correction_id']}",
            headers=_headers(ACTOR_ID),
        )
        assert decision.status_code == 200, decision.text
        assert decision.json()["status"] == "PENDING_REVIEW"

        reviewed = restarted_client.post(
            (
                "/api/v1/identity-decisions/"
                f"{correction['correction_id']}/actions/review"
            ),
            json={
                "decision": "APPROVE",
                "reason": "Independent reviewer confirms durable correction",
                "risk_acknowledged": True,
            },
            headers={
                **_headers(
                    REVIEWER_ID,
                    key=f"production-review-{uuid4()}",
                ),
                "If-Match": 'W/"1"',
            },
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["status"] == "APPROVED"
    finally:
        restarted.state.persistence_bundle.engine.close()


def test_assisted_intake_rejects_stale_multi_instance_write(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    monkeypatch.setenv("ODAY_DATABASE_URL", database_url)

    first = build_persistence(mode="postgresql")
    second = build_persistence(mode="postgresql")
    intake_id = str(uuid4())
    try:
        first.assisted_intake_store.refresh(TENANT_ID)
        first.assisted_intake_store.intakes[intake_id] = {
            "intake_id": intake_id,
            "state": "SUBMITTED",
            "version": 1,
        }
        first.assisted_intake_store.flush()

        first.assisted_intake_store.refresh(TENANT_ID)
        second.assisted_intake_store.refresh(TENANT_ID)
        first.assisted_intake_store.intakes[intake_id]["state"] = "PARSING"
        second.assisted_intake_store.intakes[intake_id]["state"] = "FAILED"

        first.assisted_intake_store.flush()
        with pytest.raises(
            AssistedIntakePersistenceConflict,
            match="Concurrent Assisted Intake update",
        ):
            second.assisted_intake_store.flush()

        second.assisted_intake_store.refresh(TENANT_ID)
        assert second.assisted_intake_store.intakes[intake_id]["state"] == "PARSING"
    finally:
        first.engine.close()
        second.engine.close()


def test_initial_workflow_and_evidence_survive_postgresql_restart(intake_blank_db, monkeypatch, tmp_path):
    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)
    policy = SyntheticIntakeWorkflowPolicy()
    app = create_app(external_provider_validation=_live_provider_validation(), assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=policy)
    key = f"synthetic-workflow-restart-{uuid4()}"
    body = {"original_url": "https://example.invalid/workflow-restart", "scope": {"tenant_id": TENANT_ID}}
    try:
        retained = _retain_url_submission(app, key=key, url=body["original_url"])
        with TestClient(app) as client:
            submitted = client.post("/api/v1/intakes/url", json=body, headers=_headers(ACTOR_ID, key=key))
            assert submitted.status_code == 200 and submitted.json() == retained, submitted.text
            assert submitted.headers["Idempotency-Replayed"] == "true"
            intake_id = submitted.json()["intake_id"]
            detail = client.get(f"/api/v1/intakes/{intake_id}", headers=_headers(ACTOR_ID)).json()
            assignment_id, sla_id = detail["assignment_id"], detail["sla_instance_id"]
            assert detail["assignment_status"] == "UNASSIGNED" and detail["sla_state"] == "ON_TRACK"
            state = app.state.assisted_intake_store
            state.refresh(TENANT_ID)
            assert len(state.assignments) == len(state.slas) == 1
            assert len(state.workflow_audits) == 3 and len(state.workflow_outbox) == 2
            audit_ids, event_ids = set(state.workflow_audits), set(state.workflow_outbox)
    finally:
        app.state.persistence_bundle.engine.close()
    restarted = create_app(external_provider_validation=_live_provider_validation(), assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=policy)
    try:
        with TestClient(restarted) as client:
            detail = client.get(f"/api/v1/intakes/{intake_id}", headers=_headers(ACTOR_ID))
            assert detail.status_code == 200
            assert detail.json()["assignment_id"] == assignment_id and detail.json()["sla_instance_id"] == sla_id
            replay = client.post("/api/v1/intakes/url", json=body, headers=_headers(ACTOR_ID, key=key))
            assert replay.status_code == 200 and replay.json() == submitted.json()
            state = restarted.state.assisted_intake_store
            state.refresh(TENANT_ID)
            assert set(state.workflow_audits) == audit_ids and set(state.workflow_outbox) == event_ids
            state.refresh(str(uuid4()))
            assert not state.intakes and not state.assignments and not state.slas
            assert not state.workflow_audits and not state.workflow_outbox
    finally:
        restarted.state.persistence_bundle.engine.close()


def test_partial_database_flush_rolls_back_workflow_and_retry_is_fresh(intake_blank_db, monkeypatch, tmp_path):
    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)
    app = create_app(external_provider_validation=_live_provider_validation(), assisted_intake_audit_retention=SyntheticIntakeAuditRetention(), assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy())
    store = app.state.assisted_intake_store
    original_put = store._store.put
    calls = 0

    def failing_put(*args, **kwargs):
        nonlocal calls
        calls += 1
        original_put(*args, **kwargs)
        if calls == 3:
            raise RuntimeError("synthetic crash after three SQL writes")

    key = f"synthetic-workflow-flush-{uuid4()}"
    # New supported manual work still proves physical SQL rollback and retry.
    # Do not reopen retired HTTP URL creation merely to arrange a fixture.
    body = {"batch_id": str(uuid4()), "method": "MANUAL", "scope": {"tenant_id": TENANT_ID},
            "rows": [{"address_raw": "Synthetic workflow flush address"}]}
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            with monkeypatch.context() as patch:
                patch.setattr(store._store, "put", failing_put)
                failed = client.post("/api/v1/intake-batches", json=body, headers=_headers(ACTOR_ID, key=key))
            assert failed.status_code == 500, failed.text
            assert calls == 3
            store.refresh(TENANT_ID)
            for name in ("intakes", "jobs", "assignments", "slas", "replays", "workflow_audits", "workflow_outbox"):
                assert not getattr(store, name), name
            retried = client.post("/api/v1/intake-batches", json=body, headers=_headers(ACTOR_ID, key=key))
            assert retried.status_code == 202, retried.text
            store.refresh(TENANT_ID)
            assert len(store.intakes) == len(store.assignments) == len(store.slas) == len(store.replays) == 1
            assert not store.jobs
            assert len(store.workflow_audits) == 3 and len(store.workflow_outbox) == 2
            committed = deepcopy(tuple(getattr(store, name) for name in (
                "intakes", "assignments", "slas", "replays", "workflow_audits", "workflow_outbox",
            )))
            replayed = client.post("/api/v1/intake-batches", json=body, headers=_headers(ACTOR_ID, key=key))
            assert replayed.status_code == 202 and replayed.json() == retried.json()
            store.refresh(TENANT_ID)
            assert tuple(getattr(store, name) for name in (
                "intakes", "assignments", "slas", "replays", "workflow_audits", "workflow_outbox",
            )) == committed
    finally:
        app.state.persistence_bundle.engine.close()


def test_postgresql_batch_atomic_mvcc_isolation_and_mixed_batch_contrast(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Isolated PostgreSQL: uncommitted batch writes are invisible to other connections; mixed batch rolls back while 207/XLSX stay per-item."""
    from unittest.mock import patch

    from apps.worker.oday_worker.handlers import (
        BATCH_LISTING_INTAKE_JOB_TYPE,
        _default_batch_listing_item_executor,
        batch_listing_intake_id,
    )
    from apps.worker.oday_worker.main import ODayWorker
    from shared.jobs.queue import JobDeliveryState, JobStatus

    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)

    app = create_app(
        external_provider_validation=_live_provider_validation(),
        assisted_intake_audit_retention=SyntheticIntakeAuditRetention(),
        assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy(),
    )
    observer = build_persistence(mode="postgresql")
    try:
        with TestClient(app) as client:
            bundle = app.state.persistence_bundle
            # Part A: All-success atomic commit with mid-transaction MVCC visibility check
            enqueued = client.post(
                "/api/v1/jobs",
                json={
                    "job_type": BATCH_LISTING_INTAKE_JOB_TYPE,
                    "payload": {
                        "items": [
                            {"item_id": "pg-1", "address_raw": "Synthetic PG atomic 1"},
                            {"item_id": "pg-2", "address_raw": "Synthetic PG atomic 2"},
                        ]
                    },
                },
                headers=_headers(ACTOR_ID),
            )
            assert enqueued.status_code == 202, enqueued.text
            job_id = enqueued.json()["job_id"]
            intake_1_id = batch_listing_intake_id(TENANT_ID, job_id, "pg-1")
            observed_mid_tx: dict[str, Any] = {}

            def observing_executor(item, tenant, p, **ctx):
                res = _default_batch_listing_item_executor(item, tenant, p, **ctx)
                if item["item_id"] == "pg-1":
                    # Inside the open PostgreSQL transaction, row 1 exists in this tx,
                    # but another PostgreSQL connection MUST NOT see it before commit!
                    assert p.operator_intake_repository_for_tenant(tenant).get_intake(intake_1_id) is not None
                    observed_mid_tx["observer_intakes"] = observer.operator_intake_repository_for_tenant(tenant).list_intakes()
                    with intake_blank_db.connect() as raw_conn:
                        observed_mid_tx["raw_doc_count"] = raw_conn.execute(
                            "SELECT COUNT(*) FROM odp_runtime.durable_documents WHERE doc_id = %s",
                            (intake_1_id,),
                        ).fetchone()[0]
                    observed_mid_tx["observer_job_status"] = observer.job_queue.get(job_id).status
                return res

            with patch(
                "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
                side_effect=observing_executor,
            ):
                assert ODayWorker(persistence=bundle, heartbeat_interval_seconds=60.0).run_once() is True

            assert observed_mid_tx["observer_intakes"] == []
            assert observed_mid_tx["raw_doc_count"] == 0
            assert observed_mid_tx["observer_job_status"] == JobStatus.RUNNING

            # After commit, observer connection immediately sees both rows, audit, and SUCCEEDED
            committed_job = observer.job_queue.get(job_id)
            assert committed_job is not None and committed_job.status == JobStatus.SUCCEEDED
            assert len(observer.operator_intake_repository_for_tenant(TENANT_ID).list_intakes()) == 2
            assert any(
                evt.event_type == "batch.listing_intake.completed" and evt.job_id == job_id
                for evt in observer.audit_log.list_events(tenant_id=TENANT_ID)
            )

            # Drain any transactional WORM delivery job so next worker.run_once claims the mixed batch
            while ODayWorker(persistence=bundle, audit_only=True, heartbeat_interval_seconds=60.0).run_once():
                pass

            # Part B: Same mixed batch -> durable all-or-nothing rollback vs sync HTTP 207 & XLSX per-item
            mixed_rows = [
                {"item_id": "mix-1", "address_raw": "Synthetic PG mixed 1", "rent_amount": 55000, "area_ping": 20.0, "floor": "1F"},
                {"item_id": "mix-2", "address_raw": "Synthetic PG mixed 2", "rent_amount": 60000, "area_ping": 22.0, "floor": "1F"},
                {"item_id": "mix-3", "address_raw": "", "rent_amount": 50000, "area_ping": 18.0, "floor": "1F"},
            ]
            mixed_enq = client.post(
                "/api/v1/jobs",
                json={"job_type": BATCH_LISTING_INTAKE_JOB_TYPE, "payload": {"items": mixed_rows}},
                headers=_headers(ACTOR_ID),
            )
            assert mixed_enq.status_code == 202, mixed_enq.text
            mixed_job_id = mixed_enq.json()["job_id"]
            mixed_1_id = batch_listing_intake_id(TENANT_ID, mixed_job_id, "mix-1")
            saw_uncommitted_isolation = False

            def mixed_observer(item, tenant, p, **ctx):
                nonlocal saw_uncommitted_isolation
                res = _default_batch_listing_item_executor(item, tenant, p, **ctx)
                if item["item_id"] == "mix-1":
                    assert p.operator_intake_repository_for_tenant(tenant).get_intake(mixed_1_id) is not None
                    assert observer.operator_intake_repository_for_tenant(tenant).get_intake(mixed_1_id) is None
                    saw_uncommitted_isolation = True
                return res

            with patch(
                "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
                side_effect=mixed_observer,
            ):
                assert ODayWorker(persistence=bundle, heartbeat_interval_seconds=60.0).run_once() is True

            assert saw_uncommitted_isolation is True
            mixed_done = observer.job_queue.get(mixed_job_id)
            assert mixed_done is not None
            assert mixed_done.status == JobStatus.FAILED
            assert mixed_done.delivery_state == JobDeliveryState.DEAD_LETTER
            assert observer.operator_intake_repository_for_tenant(TENANT_ID).get_intake(mixed_1_id) is None
            assert len(observer.operator_intake_repository_for_tenant(TENANT_ID).list_intakes()) == 2
            assert mixed_done.payload["receipt"]["summary"]["succeeded_count"] == 0
            assert all(it["result_ref"] is None for it in mixed_done.payload["receipt"]["items"])

            sync_rows = [
                {
                    "address_raw": row["address_raw"],
                    "rent_amount": row["rent_amount"],
                    "area_ping": row["area_ping"],
                    "floor": row["floor"],
                }
                for row in mixed_rows
            ]
            resp_207 = client.post(
                "/api/v1/intake-batches",
                json={"batch_id": str(uuid4()), "method": "MANUAL", "scope": {"tenant_id": TENANT_ID}, "rows": sync_rows},
                headers=_headers(ACTOR_ID, key=f"pg-207-contrast-{uuid4()}"),
            )
            assert resp_207.status_code == 207, resp_207.text
            assert (resp_207.json()["accepted_count"], resp_207.json()["rejected_count"]) == (2, 1)

            resp_xlsx = client.post(
                "/api/v1/intake-batches/xlsx/commit",
                json={"batch_id": f"pg-xlsx-{uuid4().hex[:8]}", "scope": {"tenant_id": TENANT_ID}, "rows": sync_rows},
                headers=_headers(ACTOR_ID, key=f"pg-xlsx-contrast-{uuid4()}"),
            )
            assert resp_xlsx.status_code == 202, resp_xlsx.text
            assert (resp_xlsx.json()["accepted_count"], resp_xlsx.json()["rejected_count"]) == (2, 1)
    finally:
        observer.engine.close()
        app.state.persistence_bundle.engine.close()


@pytest.mark.parametrize("loss_kind", ["cancel", "fence_loss", "version_loss"])
def test_postgresql_batch_concurrent_cancel_fence_and_version_loss_rollback(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    loss_kind: str,
) -> None:
    """Isolated PostgreSQL: concurrent cancel/fence/version loss on a second connection rolls back uncommitted business writes."""
    from unittest.mock import patch

    from apps.worker.oday_worker.handlers import (
        BATCH_LISTING_INTAKE_EXECUTION_MODE,
        BATCH_LISTING_INTAKE_JOB_TYPE,
        _default_batch_listing_item_executor,
        batch_listing_intake_id,
    )
    from apps.worker.oday_worker.main import ODayWorker
    from shared.jobs.queue import JobRequest, JobStatus

    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)

    worker_bundle = build_persistence(mode="postgresql")
    observer_bundle = build_persistence(mode="postgresql")
    try:
        record, _ = worker_bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": TENANT_ID,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [
                        {"item_id": "c-1", "address_raw": "Synthetic PG concurrent 1"},
                        {"item_id": "c-2", "address_raw": "Synthetic PG concurrent 2"},
                    ],
                },
            ),
            correlation_id=f"pg-concurrent-{loss_kind}",
        )
        intake_1_id = batch_listing_intake_id(TENANT_ID, record.job_id, "c-1")
        injected = False
        stale_errors: list[str] = []

        def interleaved_executor(item, tenant, p, **ctx):
            nonlocal injected
            res = _default_batch_listing_item_executor(item, tenant, p, **ctx)
            if item["item_id"] == "c-1" and not injected:
                injected = True
                # Observer connection must not see uncommitted row 1
                assert observer_bundle.operator_intake_repository_for_tenant(tenant).get_intake(intake_1_id) is None
                # Mutate durable_jobs from the second PostgreSQL connection while worker tx is open
                if loss_kind == "cancel":
                    observer_bundle.job_queue.update_status(record.job_id, JobStatus.CANCELLED)
                elif loss_kind == "fence_loss":
                    observer_bundle.engine.execute(
                        "UPDATE durable_jobs SET fence_token = fence_token + 1, version = version + 1 WHERE job_id = ?",
                        (record.job_id,),
                    )
                else:
                    observer_bundle.engine.execute(
                        "UPDATE durable_jobs SET version = version + 1 WHERE job_id = ?",
                        (record.job_id,),
                    )
            return res

        worker = ODayWorker(persistence=worker_bundle, heartbeat_interval_seconds=60.0)
        with patch(
            "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
            side_effect=interleaved_executor,
        ), patch.object(
            worker, "_record_stale_worker", side_effect=lambda j, e: stale_errors.append(str(e))
        ):
            assert worker.run_once() is True

        assert injected is True
        # ZERO business rows and ZERO completion audits committed!
        assert observer_bundle.operator_intake_repository_for_tenant(TENANT_ID).list_intakes() == []
        assert not any(
            evt.event_type == "batch.listing_intake.completed" and evt.job_id == record.job_id
            for evt in observer_bundle.audit_log.list_events(tenant_id=TENANT_ID)
        )
        final_job = observer_bundle.job_queue.get(record.job_id)
        assert final_job is not None
        if loss_kind == "cancel":
            assert final_job.status == JobStatus.CANCELLED
            assert final_job.payload["receipt"]["summary"]["succeeded_count"] == 0
        else:
            assert final_job.status == JobStatus.RUNNING
            assert len(stale_errors) == 1
    finally:
        worker_bundle.engine.close()
        observer_bundle.engine.close()


def test_postgresql_batch_transient_retry_recovery_and_historical_partial_readback(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Isolated PostgreSQL: transient timeout rolls back -> RETRYING -> safe retry commits; historical PARTIAL stays read-only."""
    from unittest.mock import patch

    from apps.worker.oday_worker.handlers import (
        BATCH_LISTING_INTAKE_JOB_TYPE,
        _default_batch_listing_item_executor,
        batch_listing_intake_id,
        build_batch_listing_intake_service,
    )
    from apps.worker.oday_worker.main import ODayWorker
    from shared.jobs.queue import JobDeliveryState, JobRequest, JobStatus
    from shared.jobs.receipts import (
        DurableJobReceipt,
        ItemError,
        ItemReceipt,
        ItemStatus,
        derive_batch_status_and_summary,
    )

    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)

    app = create_app(
        external_provider_validation=_live_provider_validation(),
        assisted_intake_audit_retention=SyntheticIntakeAuditRetention(),
        assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy(),
    )
    observer = build_persistence(mode="postgresql")
    try:
        with TestClient(app) as client:
            bundle = app.state.persistence_bundle
            enq = client.post(
                "/api/v1/jobs",
                json={
                    "job_type": BATCH_LISTING_INTAKE_JOB_TYPE,
                    "payload": {
                        "items": [
                            {"item_id": "t-1", "address_raw": "Synthetic PG retry 1"},
                            {"item_id": "t-2", "address_raw": "Synthetic PG retry 2"},
                        ]
                    },
                },
                headers=_headers(ACTOR_ID),
            )
            assert enq.status_code == 202, enq.text
            job_id = enq.json()["job_id"]

            failed_once = False

            def transient_pg_executor(item, tenant, p, **ctx):
                nonlocal failed_once
                if item["item_id"] == "t-2" and not failed_once:
                    failed_once = True
                    # Row 1 is in tx but invisible to observer
                    assert observer.operator_intake_repository_for_tenant(tenant).list_intakes() == []
                    raise TimeoutError("synthetic PG timeout on row 2")
                return _default_batch_listing_item_executor(item, tenant, p, **ctx)

            worker = ODayWorker(persistence=bundle, heartbeat_interval_seconds=60.0)
            with patch(
                "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
                side_effect=transient_pg_executor,
            ):
                assert worker.run_once() is True
                retrying = observer.job_queue.get(job_id)
                assert retrying.status == JobStatus.QUEUED
                assert retrying.delivery_state == JobDeliveryState.RETRYING
                assert observer.operator_intake_repository_for_tenant(TENANT_ID).list_intakes() == []
                assert retrying.payload["receipt"]["summary"]["succeeded_count"] == 0
                assert all(it["result_ref"] is None for it in retrying.payload["receipt"]["items"])

                assert worker.run_once() is True

            done = observer.job_queue.get(job_id)
            assert done.status == JobStatus.SUCCEEDED
            assert done.delivery_state is None
            assert len(observer.operator_intake_repository_for_tenant(TENANT_ID).list_intakes()) == 2

            # Seed historical PARTIAL job on PostgreSQL and verify read-only preservation
            hist_rec, _ = bundle.job_queue.enqueue(
                JobRequest(
                    job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                    payload={
                        "tenant_id": TENANT_ID,
                        "submitter": ACTOR_ID,
                        "items": [
                            {"item_id": "hp-1", "address_raw": "Historical PG 1"},
                            {"item_id": "hp-2", "address_raw": "Historical PG 2"},
                        ],
                    },
                ),
                correlation_id="corr-pg-hist-partial",
            )
            hp1_id = batch_listing_intake_id(TENANT_ID, hist_rec.job_id, "hp-1")
            build_batch_listing_intake_service(TENANT_ID, bundle).record_batch_assisted_entry(
                intake_id=hp1_id,
                tenant_id=TENANT_ID,
                row={"item_id": "hp-1", "address_raw": "Historical PG 1"},
                source_id="SRC-BATCH-IMPORT",
                correlation_id="corr-pg-hist-partial",
                actor_name=ACTOR_ID,
            )
            hp_items = (
                ItemReceipt("hp-1", ItemStatus.SUCCEEDED.value, 1, result_ref=hp1_id),
                ItemReceipt("hp-2", ItemStatus.FAILED.value, 1, error=ItemError("TIMEOUT", "old", retryable=True)),
            )
            _, hp_summary = derive_batch_status_and_summary(hp_items)
            hp_receipt = DurableJobReceipt(
                job_id=hist_rec.job_id,
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                tenant_id=TENANT_ID,
                status="PARTIAL",
                summary=hp_summary,
                items=hp_items,
                created_at=hist_rec.created_at.isoformat(),
                completed_at=datetime.now(UTC).isoformat(),
            )
            bundle.job_queue.update_status(
                hist_rec.job_id,
                JobStatus.PARTIAL,
                payload={**hist_rec.payload, "receipt": hp_receipt.to_dict(), "summary": hp_summary.to_dict()},
            )

            hist_get = client.get(f"/api/v1/jobs/{hist_rec.job_id}", headers=_headers(ACTOR_ID))
            assert hist_get.status_code == 200
            assert hist_get.json()["status"] == "partial"
            assert hist_get.json()["payload"]["receipt"]["summary"]["succeeded_count"] == 1
            hist_retry = client.post(f"/api/v1/jobs/{hist_rec.job_id}/retries", headers=_headers(ACTOR_ID))
            assert hist_retry.status_code == 409
            assert hist_retry.json()["detail"]["code"] == "LEGACY_PARTIAL_DRAIN_REQUIRED"

            observed_hist = observer.job_queue.get(hist_rec.job_id)
            assert observed_hist is not None and observed_hist.status == JobStatus.PARTIAL
            assert observer.operator_intake_repository_for_tenant(TENANT_ID).get_intake(hp1_id) is not None
    finally:
        observer.engine.close()
        app.state.persistence_bundle.engine.close()


def test_postgresql_batch_sql_heartbeat_interleaving_has_no_lock_inversion(
    intake_blank_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Isolated PostgreSQL: active 0.01s heartbeat with slow batch transaction never deadlocks."""
    import threading
    import time
    from unittest.mock import patch

    from apps.worker.oday_worker.handlers import (
        BATCH_LISTING_INTAKE_EXECUTION_MODE,
        BATCH_LISTING_INTAKE_JOB_TYPE,
        _default_batch_listing_item_executor,
        build_batch_listing_intake_service,
    )
    from apps.worker.oday_worker.main import ODayWorker
    from shared.jobs.queue import JobRequest, JobStatus

    database_url = _database_url(intake_blank_db)
    apply_upgrade_to_database(database_url)
    _install_canonical_runtime(database_url)
    _configure_production(monkeypatch, tmp_path, database_url)

    worker_bundle = build_persistence(mode="postgresql")
    observer_bundle = build_persistence(mode="postgresql")
    try:
        record, _ = worker_bundle.job_queue.enqueue(
            JobRequest(
                job_type=BATCH_LISTING_INTAKE_JOB_TYPE,
                payload={
                    "tenant_id": TENANT_ID,
                    "execution_mode": BATCH_LISTING_INTAKE_EXECUTION_MODE,
                    "items": [
                        {"item_id": "pg-hb-1", "address_raw": "Synthetic PG heartbeat 1"},
                        {"item_id": "pg-hb-2", "address_raw": "Synthetic PG heartbeat 2"},
                    ],
                },
            ),
            correlation_id="pg-sql-heartbeat-lock-order",
        )
        worker = ODayWorker(persistence=worker_bundle, heartbeat_interval_seconds=0.01)
        heartbeat_ticks: list[int] = []
        stale_errors: list[str] = []
        real_heartbeat = worker_bundle.job_queue.heartbeat

        def counting_heartbeat(job_id: str, expected_version: int, fence_token: int) -> int:
            new_ver = real_heartbeat(job_id, expected_version=expected_version, fence_token=fence_token)
            heartbeat_ticks.append(new_ver)
            return new_ver

        def slow_setup_service(tenant: str, persistence: Any) -> Any:
            time.sleep(0.05)
            return build_batch_listing_intake_service(tenant, persistence)

        def delayed_executor(item, tenant, p, **ctx):
            res = _default_batch_listing_item_executor(item, tenant, p, **ctx)
            if item["item_id"] == "pg-hb-1":
                time.sleep(0.3)
            return res

        run_result: list[bool] = []
        run_error: list[BaseException] = []

        def run_worker() -> None:
            try:
                run_result.append(worker.run_once())
            except BaseException as exc:  # pragma: no cover - surfaced below
                run_error.append(exc)

        with patch.object(worker_bundle.job_queue, "heartbeat", side_effect=counting_heartbeat), patch(
            "apps.worker.oday_worker.handlers.build_batch_listing_intake_service",
            side_effect=slow_setup_service,
        ), patch(
            "apps.worker.oday_worker.handlers._default_batch_listing_item_executor",
            side_effect=delayed_executor,
        ), patch.object(
            worker, "_record_stale_worker", side_effect=lambda j, e: stale_errors.append(str(e))
        ):
            t = threading.Thread(target=run_worker)
            t.start()
            t.join(timeout=10.0)
            assert not t.is_alive(), "PostgreSQL heartbeat lock inversion deadlocked worker thread"

        assert run_error == []
        assert run_result == [True]
        assert stale_errors == []
        assert len(heartbeat_ticks) >= 1
        settled = observer_bundle.job_queue.get(record.job_id)
        assert settled is not None
        assert settled.status == JobStatus.SUCCEEDED
        assert settled.delivery_state is None
        assert len(observer_bundle.operator_intake_repository_for_tenant(TENANT_ID).list_intakes()) == 2
        assert any(
            evt.event_type == "batch.listing_intake.completed" and evt.job_id == record.job_id
            for evt in observer_bundle.audit_log.list_events(tenant_id=TENANT_ID)
        )
    finally:
        worker_bundle.engine.close()
        observer_bundle.engine.close()


_PRODUCTION_GCS_CALLBACKS = frozenset([
    'test_postgresql_batch_worker_result_survives_restart_in_live_operator_partition',
    'test_production_api_boots_with_postgresql_and_fails_on_missing_intake_schema',
    'test_assisted_intake_http_state_survives_postgresql_restart',
    'test_initial_workflow_and_evidence_survive_postgresql_restart',
    'test_partial_database_flush_rolls_back_workflow_and_retry_is_fresh',
    'test_postgresql_batch_atomic_mvcc_isolation_and_mixed_batch_contrast',
    'test_postgresql_batch_concurrent_cancel_fence_and_version_loss_rollback',
    'test_postgresql_batch_transient_retry_recovery_and_historical_partial_readback',
    'test_postgresql_batch_sql_heartbeat_interleaving_has_no_lock_inversion',
])


@pytest.fixture(autouse=True)
def _owned_gcs_for_original_production_callbacks(request, monkeypatch):
    if request.node.originalname not in _PRODUCTION_GCS_CALLBACKS:
        yield
        return
    with owned_production_gcs_worm(monkeypatch):
        yield
