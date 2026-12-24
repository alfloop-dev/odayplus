"""Read-back of the external-data ingestion history (ODP-FLOW-001).

odayplus no longer ingests external sources, so every run here is written
straight to the store, as the retired ingestion left it. Acceptance covered:

- a stored run, its lineage and its quarantine are queryable, also after a
  process restart on the durable backend;
- a tenant only ever reads its own runs, and a failing store is an error rather
  than an empty or a foreign answer;
- freshness is never derived from that history.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.external_data.application.ingestion_store import (
    IngestionRunRecord,
    LineageRecord,
    QuarantineRecord,
)
from modules.external_data.connectors import ExternalProviderMode, ProviderValidationResult
from modules.external_data.workers.scheduled_fetch import SourceFreshnessEvidence
from shared.infrastructure.persistence.factory import _durable_bundle, build_persistence
from tests.integration._authz import EXTERNAL_DATA_HEADERS

WINDOW_START = datetime(2026, 6, 28, 8, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 6, 28, 9, 0, tzinfo=UTC)
TENANT = EXTERNAL_DATA_HEADERS["x-tenant-id"]


def stored_run(
    *,
    run_id: str = "run-stored",
    provider_id: str = "listing.partner_feed",
    tenant_id: str = TENANT,
    completed_at: datetime = WINDOW_END,
    quarantine_reasons: tuple[str, ...] = (),
    refusal: str = "",
) -> IngestionRunRecord:
    """A run as the retired ingestion stored it.

    One accepted row, plus one quarantined row when ``quarantine_reasons`` is
    given; or, with ``refusal``, a run that was blocked before any fetch.
    """

    def row(ordinal: int, reasons: tuple[str, ...] = ()) -> LineageRecord:
        return LineageRecord(
            contract_id="listing_raw_snapshot",
            source_system=provider_id,
            source_id=f"{provider_id}:{ordinal}",
            source_record_id=f"SRC-{run_id}-{ordinal}",
            canonical_target="canonical.listing",
            mapping_id="listing.map.v1",
            schema_version="1",
            accepted=not reasons,
            event_time=None,
            observation_time=completed_at,
            ingestion_time=completed_at,
            quarantine_reasons=reasons,
        )

    lineage: tuple[LineageRecord, ...] = ()
    if not refusal:
        lineage = (row(0),) + ((row(1, quarantine_reasons),) if quarantine_reasons else ())
    quarantine = tuple(
        QuarantineRecord(
            source_system=item.source_system,
            source_record_id=item.source_record_id,
            canonical_target=item.canonical_target,
            quarantine_reasons=item.quarantine_reasons,
            issues=({"field": "source_listing_id", "message": "free text from the source"},),
        )
        for item in lineage
        if not item.accepted
    )
    snapshot = "" if refusal else f"snapshot-{run_id}"
    data_status = "BLOCKED" if refusal else "FRESH"
    return IngestionRunRecord(
        run_id=run_id,
        provider_id=provider_id,
        schedule_id="hourly-listing",
        trigger="scheduled",
        idempotency_key=f"{provider_id}:hourly-listing:{run_id}",
        status="FAILED" if refusal else "SUCCEEDED",
        data_status=data_status,
        window_start=completed_at - timedelta(hours=1),
        window_end=completed_at,
        started_at=completed_at,
        completed_at=completed_at,
        raw_snapshot_id=snapshot,
        canonical_snapshot_id=snapshot,
        source_snapshot_id=snapshot,
        source_snapshot_ids=(snapshot,) if snapshot else (),
        provider_observed_at=None if refusal else completed_at,
        ingested_at=None if refusal else completed_at,
        last_success_watermark_before=None,
        last_success_watermark_after=None if refusal else completed_at,
        correlation_id=f"corr-{run_id}",
        accepted_count=len(lineage) - len(quarantine),
        quarantined_count=len(quarantine),
        total_count=len(lineage),
        message=f"ExternalFetchProviderConfigurationError: {refusal}" if refusal else "",
        alerts=({"reason_code": refusal, "message": "free text"},) if refusal else (),
        lineage=lineage,
        quarantine=quarantine,
        tenant_id=tenant_id,
        freshness=SourceFreshnessEvidence(
            provider_id=provider_id,
            source_snapshot_id=snapshot,
            data_status=data_status,
            provider_observed_at=None if refusal else completed_at,
            ingested_at=None if refusal else completed_at,
            freshness_sla_seconds=86_400,
            correlation_id=f"corr-{run_id}",
            quality_flags=("blocked",) if refusal else (),
        ),
    )


# -- stored runs are readable ------------------------------------------------


def test_stored_run_lineage_and_quarantine_survive_a_restart(tmp_path) -> None:
    db_path = str(tmp_path / "durable.sqlite3")
    record = stored_run(quarantine_reasons=("duplicate_idempotency_key",))
    bundle = _durable_bundle(db_path)
    try:
        bundle.ingestion_run_store_for_tenant(TENANT).save(record)
    finally:
        bundle.engine.close()

    # Simulated restart: fresh app + bundle on the same on-disk database.
    reopened = _durable_bundle(db_path)
    try:
        client = TestClient(create_app(persistence=reopened))

        listing = client.get("/external-data/ingestion-runs", headers=EXTERNAL_DATA_HEADERS)
        assert listing.status_code == 200
        assert listing.json()["count"] == 1
        assert listing.json()["items"][0]["run_id"] == record.run_id

        detail = client.get(
            f"/external-data/ingestion-runs/{record.run_id}", headers=EXTERNAL_DATA_HEADERS
        )
        assert detail.status_code == 200
        assert detail.json() == record.to_dict()
        assert [row["accepted"] for row in detail.json()["lineage"]] == [True, False]

        rows = client.get("/external-data/quarantine", headers=EXTERNAL_DATA_HEADERS).json()["items"]
        assert len(rows) == 1
        assert rows[0]["run_id"] == record.run_id
        assert rows[0]["quarantine_reasons"] == ["duplicate_idempotency_key"]
    finally:
        reopened.engine.close()


# -- freshness is not derived from the history -------------------------------


def test_stored_runs_do_not_drive_freshness(monkeypatch) -> None:
    """An old run is not evidence that a source is fresh now."""
    monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
    bundle = build_persistence()
    client = TestClient(create_app(persistence=bundle))
    cold = client.get("/external-data/freshness", headers=EXTERNAL_DATA_HEADERS).json()

    bundle.ingestion_run_store.save(stored_run())
    warm = client.get("/external-data/freshness", headers=EXTERNAL_DATA_HEADERS).json()

    assert cold["availability"]["source"] == "data_platform"
    assert warm["availability"] == cold["availability"]
    assert [row["source_snapshot_id"] for row in warm["freshness"]] == [
        row["source_snapshot_id"] for row in cold["freshness"]
    ]
    assert "snapshot-run-stored" not in str(warm)


def test_production_cold_store_fails_closed_without_live_runtime(monkeypatch) -> None:
    monkeypatch.setenv("ODP_PRODUCT_MODE", "production")
    client = TestClient(create_app())

    response = client.get("/external-data/freshness", headers=EXTERNAL_DATA_HEADERS)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "production_runtime_unavailable"
    assert "snap-expansion-20260628-0100" not in response.text


def test_live_provider_mode_never_uses_poc_freshness_fixture(monkeypatch) -> None:
    monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", "live")
    validation = ProviderValidationResult(
        mode=ExternalProviderMode.LIVE,
        correlation_id="corr-live-cold-store",
        providers=(),
    )
    client = TestClient(create_app(external_provider_validation=validation))

    response = client.get(
        "/external-data/freshness",
        headers={**EXTERNAL_DATA_HEADERS, "x-correlation-id": "corr-live-cold-store"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["availability"]["source"] == "data_platform"
    assert body["correlation_id"] == "corr-live-cold-store"
    assert "snap-expansion-20260628-0100" not in response.text


# -- tenant isolation of the read path ---------------------------------------


READ_PATHS = (
    "/api/v1/external-data/ingestion-runs",
    "/api/v1/external-data/ingestion-runs/run-{tenant}",
    "/api/v1/external-data/quarantine",
)


def test_each_tenant_reads_only_its_own_runs(tmp_path) -> None:
    bundle = _durable_bundle(str(tmp_path / "tenants.sqlite3"))
    try:
        for tenant in ("tenant-a", "tenant-b"):
            bundle.ingestion_run_store_for_tenant(tenant).save(
                stored_run(
                    run_id=f"run-{tenant}", tenant_id=tenant,
                    quarantine_reasons=("schema_mismatch",),
                )
            )
        client = TestClient(create_app(persistence=bundle))

        for tenant, other in (("tenant-a", "tenant-b"), ("tenant-b", "tenant-a")):
            headers = {**EXTERNAL_DATA_HEADERS, "x-tenant-id": tenant}
            for path in READ_PATHS:
                own = client.get(path.format(tenant=tenant), headers=headers)
                assert own.status_code == 200, own.text
                assert f"run-{tenant}" in own.text
                assert f"run-{other}" not in own.text
            foreign = client.get(READ_PATHS[1].format(tenant=other), headers=headers)
            assert foreign.status_code == 404
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("path", READ_PATHS)
def test_a_failing_tenant_store_is_an_error_on_every_request(tmp_path, monkeypatch, path) -> None:
    """No fallback to the unscoped store, and no answer kept from a good read."""
    from shared.infrastructure.persistence.factory import PersistenceBundle

    bundle = _durable_bundle(str(tmp_path / "fault.sqlite3"))
    resolve = PersistenceBundle.ingestion_run_store_for_tenant
    calls: list[str] = []

    def failing_after_first(self: Any, tenant_id: str) -> Any:
        calls.append(tenant_id)
        if len(calls) > 1:
            raise RuntimeError("Tenant store factory failure")
        return resolve(self, tenant_id)

    try:
        bundle.ingestion_run_store_for_tenant(TENANT).save(stored_run(run_id=f"run-{TENANT}"))
        bundle.ingestion_run_store.save(stored_run(run_id="run-unscoped"))
        monkeypatch.setattr(
            PersistenceBundle, "ingestion_run_store_for_tenant", failing_after_first
        )
        client = TestClient(create_app(persistence=bundle))
        url = path.format(tenant=TENANT)

        assert client.get(url, headers=EXTERNAL_DATA_HEADERS).status_code == 200
        failed = client.get(url, headers=EXTERNAL_DATA_HEADERS)

        assert failed.status_code == 500
        assert "Failed to resolve tenant-scoped ingestion store" in failed.text
        assert "run-unscoped" not in failed.text
        assert calls == [TENANT, TENANT]
    finally:
        bundle.engine.close()


# -- Governance Data Quality summary readback, isolation, RBAC & bounds -------

_FORBIDDEN_SUMMARY_KEYS = {
    "message",
    "alerts",
    "audit_events",
    "lineage",
    "quarantine",
    "raw_snapshot_id",
    "canonical_snapshot_id",
    "source_snapshot_id",
    "source_snapshot_ids",
    "idempotency_key",
    "api_idempotency_key",
    "run_id",
    "tenant_id",
    "correlation_id",
    "source_record_id",
    "canonical_target",
    "issues",
}


def test_durable_persisted_refusal_summary_omits_sensitive_evidence_and_preserves_full_caller(
    tmp_path,
) -> None:
    db_path = str(tmp_path / "dq-refusal.sqlite3")
    bundle = _durable_bundle(db_path)
    try:
        run_id = "run-refused"
        bundle.ingestion_run_store_for_tenant(TENANT).save(
            stored_run(run_id=run_id, refusal="provider_mode_disabled")
        )
    finally:
        bundle.engine.close()

    reopened = _durable_bundle(db_path)
    try:
        client = TestClient(create_app(persistence=reopened))

        summary_runs = client.get(
            "/api/v1/external-data/ingestion-runs?limit=25&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert summary_runs.status_code == 200, summary_runs.text
        runs_body = summary_runs.json()
        assert runs_body["count"] == 1
        item = runs_body["items"][0]
        assert item["provider_id"] == "listing.partner_feed"
        assert item["status"] == "FAILED"
        assert item["data_status"] == "BLOCKED"
        assert item["completed_at"] == "2026-06-28T09:00:00+00:00"
        assert item["accepted_count"] == 0
        assert item["quarantined_count"] == 0
        assert item["total_count"] == 0
        assert item["reason_codes"] == ["provider_mode_disabled"]
        assert item["quarantine_reason_codes"] == []
        assert _FORBIDDEN_SUMMARY_KEYS.isdisjoint(item.keys())
        assert "ExternalFetchProviderConfigurationError" not in summary_runs.text

        # Source refusal with zero quarantined rows keeps quarantine summary empty.
        summary_q = client.get(
            "/api/v1/external-data/quarantine?limit=50&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert summary_q.status_code == 200, summary_q.text
        assert summary_q.json() == {"items": [], "count": 0, "history_complete": True}

        # Existing full caller keeps the complete controlled evidence record.
        full_runs = client.get(
            "/api/v1/external-data/ingestion-runs?limit=100",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert full_runs.status_code == 200
        assert full_runs.json()["count"] == 1
        assert full_runs.json()["items"][0]["run_id"] == run_id
        assert full_runs.json()["items"][0]["alerts"][0]["reason_code"] == "provider_mode_disabled"
    finally:
        reopened.engine.close()


def test_durable_persisted_quarantine_summary_strips_record_ids_and_free_text(tmp_path) -> None:
    db_path = str(tmp_path / "dq-quarantine.sqlite3")
    bundle = _durable_bundle(db_path)
    try:
        record = stored_run(quarantine_reasons=("duplicate_idempotency_key",))
        source_record_id = record.quarantine[0].source_record_id
        bundle.ingestion_run_store_for_tenant(TENANT).save(record)
    finally:
        bundle.engine.close()

    reopened = _durable_bundle(db_path)
    try:
        client = TestClient(create_app(persistence=reopened))

        summary_runs = client.get(
            "/api/v1/external-data/ingestion-runs?limit=25&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert summary_runs.status_code == 200
        run_item = summary_runs.json()["items"][0]
        assert run_item["provider_id"] == "listing.partner_feed"
        assert run_item["accepted_count"] == 1
        assert run_item["quarantined_count"] == 1
        assert run_item["total_count"] == 2
        assert run_item["quarantine_reason_codes"] == ["duplicate_idempotency_key"]
        assert _FORBIDDEN_SUMMARY_KEYS.isdisjoint(run_item.keys())
        assert source_record_id not in summary_runs.text

        summary_q = client.get(
            "/api/v1/external-data/quarantine?limit=50&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert summary_q.status_code == 200
        q_body = summary_q.json()
        assert q_body["count"] == 1
        q_item = q_body["items"][0]
        assert q_item["provider_id"] == "listing.partner_feed"
        assert q_item["recorded_at"] == "2026-06-28T09:00:00+00:00"
        assert q_item["quarantine_reasons"] == ["duplicate_idempotency_key"]
        assert _FORBIDDEN_SUMMARY_KEYS.isdisjoint(q_item.keys())
        assert source_record_id not in summary_q.text

        # Existing full quarantine caller keeps row-level evidence intact.
        full_q = client.get(
            "/api/v1/external-data/quarantine",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert full_q.status_code == 200
        assert full_q.json()["count"] == 1
        assert full_q.json()["items"][0]["source_record_id"] == source_record_id
    finally:
        reopened.engine.close()


def test_external_data_readback_enforces_rbac_tenant_isolation_empty_and_limits(tmp_path) -> None:
    db_path = str(tmp_path / "dq-boundaries.sqlite3")
    bundle = _durable_bundle(db_path)
    try:
        first, second = (
            stored_run(
                run_id=f"run-{name}",
                completed_at=completed_at,
                quarantine_reasons=("duplicate_idempotency_key",),
            )
            for name, completed_at in (("first", WINDOW_START), ("second", WINDOW_END))
        )
        tenant_store = bundle.ingestion_run_store_for_tenant(TENANT)
        tenant_store.save(first)
        tenant_store.save(second)

        client = TestClient(create_app(persistence=bundle))

        # 1. Roles with operator_console:VIEW but without integration:VIEW get 403.
        for role in ("operations_manager", "auditor"):
            underprivileged = {
                "x-subject-id": f"user-{role}",
                "x-roles": role,
                "x-tenant-id": "tenant-a",
            }
            assert (
                client.get(
                    "/api/v1/external-data/ingestion-runs?summary=true",
                    headers=underprivileged,
                ).status_code
                == 403
            )
            assert (
                client.get(
                    "/api/v1/external-data/quarantine?summary=true",
                    headers=underprivileged,
                ).status_code
                == 403
            )

        # 2. Foreign tenant sees a true empty list and 404 on direct run lookup.
        tenant_b_headers = {**EXTERNAL_DATA_HEADERS, "x-tenant-id": "tenant-b"}
        assert client.get(
            "/api/v1/external-data/ingestion-runs?summary=true",
            headers=tenant_b_headers,
        ).json() == {"items": [], "count": 0, "history_complete": True}
        assert client.get(
            "/api/v1/external-data/quarantine?summary=true",
            headers=tenant_b_headers,
        ).json() == {"items": [], "count": 0, "history_complete": True}
        assert (
            client.get(
                f"/api/v1/external-data/ingestion-runs/{first.run_id}",
                headers=tenant_b_headers,
            ).status_code
            == 404
        )

        # 3. Bounded limit enforcement on both endpoints.
        bounded_runs = client.get(
            "/api/v1/external-data/ingestion-runs?limit=1&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert bounded_runs.status_code == 200
        assert bounded_runs.json()["count"] == 1
        assert bounded_runs.json()["items"][0]["completed_at"] == second.completed_at.isoformat()

        bounded_q = client.get(
            "/api/v1/external-data/quarantine?limit=1&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert bounded_q.status_code == 200
        assert bounded_q.json()["count"] == 1

        assert client.get(
            "/api/v1/external-data/ingestion-runs?limit=0&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        ).json() == {"items": [], "count": 0, "history_complete": False}
        assert client.get(
            "/api/v1/external-data/quarantine?limit=0&summary=true",
            headers=EXTERNAL_DATA_HEADERS,
        ).json() == {"items": [], "count": 0, "history_complete": False}

        for invalid_limit in (-1, 101):
            assert (
                client.get(
                    f"/api/v1/external-data/ingestion-runs?summary=true&limit={invalid_limit}",
                    headers=EXTERNAL_DATA_HEADERS,
                ).status_code
                == 422
            )
            assert (
                client.get(
                    f"/api/v1/external-data/quarantine?summary=true&limit={invalid_limit}",
                    headers=EXTERNAL_DATA_HEADERS,
                ).status_code
                == 422
            )

        # Existing callers can read complete records with explicit full limits.
        for ordinal in range(99):
            tenant_store.save(
                replace(
                    first,
                    run_id=f"compatibility-fixture-{ordinal}",
                    idempotency_key=f"compatibility-window-{ordinal}",
                )
            )
        for full_limit in (-1, 101):
            full_runs = client.get(
                f"/api/v1/external-data/ingestion-runs?limit={full_limit}",
                headers=EXTERNAL_DATA_HEADERS,
            )
            assert full_runs.status_code == 200
            assert full_runs.json()["count"] == 101
        full_quarantine = client.get(
            "/api/v1/external-data/quarantine",
            headers=EXTERNAL_DATA_HEADERS,
        )
        assert full_quarantine.status_code == 200
        assert full_quarantine.json()["count"] == 101
    finally:
        bundle.engine.close()
