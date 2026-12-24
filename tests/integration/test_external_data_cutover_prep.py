"""The retired external-source producer (ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221).

odayplus performs no external fetch: the scheduler enqueues none, the API
refuses to start one, and a job queued before the retirement dead-letters on its
first attempt. No setting restores any of it, so every old switch value is
exercised here as an input that must change nothing.
"""

from __future__ import annotations

import base64
import pickle
import zlib

import pytest

from apps.scheduler.oday_scheduler.main import (
    STORE_OPS_MATERIALIZE_JOB_TYPE,
    ODayScheduler,
    SchedulerTenantConfigurationError,
)
from apps.worker.oday_worker import handlers
from apps.worker.oday_worker.main import ODayWorker
from delivery_toolchain.e2e import seed_product_e2e_data
from modules.external_data.application.market_data_facade import MarketDataFacade
from shared.infrastructure.persistence.factory import build_persistence
from shared.jobs.queue import (
    JobDeliveryState,
    JobRecord,
    JobRequest,
    JobStatus,
    NonRetryableJobError,
)

# Retired settings, spelled out because the code no longer defines them. A
# deployment may still carry any of these values.
OLD_MODE_ENV = "ODAY_MARKET_DATA_FACADE_MODE"
OLD_KILL_SWITCH_ENV = "ODAY_MARKET_DATA_KILL_SWITCH_ACTIVE"
OLD_SETTINGS = {
    "unset": {},
    "legacy": {OLD_MODE_ENV: "LEGACY_ONLY"},
    "dual_run": {OLD_MODE_ENV: "DUAL_RUN"},
    "platform_primary": {OLD_MODE_ENV: "PLATFORM_PRIMARY"},
    "kill_switch": {OLD_MODE_ENV: "PLATFORM_PRIMARY", OLD_KILL_SWITCH_ENV: "true"},
    "unreadable": {OLD_MODE_ENV: "PLATFORM_PRIMAR"},
}
every_old_setting = pytest.mark.parametrize(
    "env", list(OLD_SETTINGS.values()), ids=list(OLD_SETTINGS)
)


# ---------------------------------------------------------------------------
# The data-platform snapshot read path
# ---------------------------------------------------------------------------


class _StubClient:
    """Minimal read-only client double; records every call it receives."""

    def __init__(self, integrity: dict | Exception) -> None:
        self._integrity = integrity
        self.calls: list[str] = []

    def verify_integrity(self) -> dict:
        self.calls.append("verify_integrity")
        if isinstance(self._integrity, Exception):
            raise self._integrity
        return self._integrity


HEALTHY_INTEGRITY = {
    "status": "healthy",
    "foundation": {
        "compatible": True,
        "release_id": "foundation-release-1",
        "semantic_version": "0.4.1",
        "contracts_checked": 7,
    },
    "product": {
        "compatible": False,
        "release_id": "product-release-1",
        "semantic_version": "0.4.1",
        "contracts_checked": 4,
    },
}


def test_snapshot_read_path_reports_published_release_provenance() -> None:
    client = _StubClient(HEALTHY_INTEGRITY)
    facade = MarketDataFacade(client=client, enforce_auth=False)

    snapshot = facade.get_platform_snapshot(correlation_id="corr-1")

    assert snapshot["source"] == "data_platform"
    assert snapshot["status"] == "healthy"
    # No mode is reported because there is no longer a mode to be in.
    assert "mode" not in snapshot
    assert "kill_switch_active" not in snapshot
    # Asserted in the payload a verifier reads back, not only in a docstring.
    assert snapshot["writes"] == 0
    assert client.calls == ["verify_integrity"]

    rows = {row["provider_id"]: row for row in snapshot["freshness"]}
    assert set(rows) == {"data_platform.foundation", "data_platform.product"}
    assert rows["data_platform.foundation"]["source_snapshot_id"] == "foundation-release-1"
    assert rows["data_platform.foundation"]["data_status"] == "FRESH"
    assert rows["data_platform.foundation"]["quality_flags"] == []
    # An incompatible arm is reported as stale rather than quietly as fresh.
    assert rows["data_platform.product"]["data_status"] == "STALE"
    assert rows["data_platform.product"]["quality_flags"] == ["release_incompatible"]
    # These are timestamps of a fetch odayplus performed; after the cutover it
    # performs none, so they stay absent instead of being invented.
    assert rows["data_platform.product"]["provider_observed_at"] is None
    assert rows["data_platform.product"]["ingested_at"] is None
    assert all(row["correlation_id"] == "corr-1" for row in snapshot["freshness"])


def test_snapshot_read_path_emits_no_row_for_an_unverifiable_arm() -> None:
    """A row for an arm with no release id would report the cutover as healthier
    than it is."""
    client = _StubClient(
        {
            "foundation": {"compatible": True, "release_id": "foundation-release-1"},
            "product": {"compatible": True, "release_id": ""},
        }
    )
    facade = MarketDataFacade(client=client, enforce_auth=False)

    snapshot = facade.get_platform_snapshot()

    assert [row["provider_id"] for row in snapshot["freshness"]] == [
        "data_platform.foundation"
    ]


def test_snapshot_read_path_degrades_instead_of_raising() -> None:
    from modules.external_data.infrastructure.data_platform_client import (
        DataPlatformIntegrityError,
    )

    client = _StubClient(DataPlatformIntegrityError("release mismatch"))
    facade = MarketDataFacade(client=client, enforce_auth=False)

    snapshot = facade.get_platform_snapshot()

    assert snapshot["status"] == "degraded"
    assert snapshot["freshness"] == []
    assert "release mismatch" in snapshot["error"]
    assert snapshot["writes"] == 0


def test_snapshot_read_path_reaches_the_real_pinned_release() -> None:
    """Not a stub: the generated clients must resolve an actual released id."""
    from modules.external_data.infrastructure.data_platform_client import (
        DataPlatformClient,
        InMemoryDataPlatformTransport,
    )

    facade = MarketDataFacade(
        client=DataPlatformClient(transport=InMemoryDataPlatformTransport()),
        enforce_auth=False,
    )

    snapshot = facade.get_platform_snapshot(correlation_id="corr-real")

    assert snapshot["status"] == "healthy"
    assert {row["provider_id"] for row in snapshot["freshness"]} == {
        "data_platform.foundation",
        "data_platform.product",
    }
    assert all(row["source_snapshot_id"] for row in snapshot["freshness"])


# ---------------------------------------------------------------------------
# API: the retired triggers
# ---------------------------------------------------------------------------


@pytest.fixture
def api_client(monkeypatch):
    """A TestClient factory whose app is built with the old kill switch pulled.

    The retired switches were read per request, so each test then walks every
    old setting against that one running app.
    """
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app

    def build(persistence=None):
        monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
        _apply(monkeypatch, OLD_SETTINGS["kill_switch"])
        return TestClient(create_app(persistence=persistence))

    return build


def _apply(monkeypatch, env: dict[str, str]) -> None:
    for name in (OLD_MODE_ENV, OLD_KILL_SWITCH_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


API_HEADERS = {
    "x-subject-id": "cutover-test-operator",
    "x-roles": "data_owner",
    "x-tenant-id": "tenant-cutover",
    "x-correlation-id": "corr-cutover",
}


def test_both_triggers_are_gone_under_every_old_setting(api_client, monkeypatch) -> None:
    bundle = build_persistence()
    client = api_client(bundle)

    for setting, env in OLD_SETTINGS.items():
        _apply(monkeypatch, env)
        manual = client.post(
            "/external-data/ingestion-runs",
            headers=API_HEADERS,
            json={"provider_id": "listing.partner_feed", "schedule_id": "manual"},
        )
        queued = client.post(
            "/jobs",
            headers={**API_HEADERS, "Idempotency-Key": f"retired-fetch-{setting}"},
            json={
                "job_type": "external-fetch",
                "payload": {"provider_id": "listing.partner_feed"},
            },
        )

        assert manual.status_code == 410, setting
        assert manual.json()["error"]["code"] == "external_fetch_decommissioned", setting
        assert "next_action" in manual.json()["error"], setting
        assert queued.status_code == 410, setting
        assert "external_fetch_decommissioned" in queued.text, setting

    assert bundle.ingestion_run_store.list_runs() == []
    assert bundle.job_queue.claim_next() is None


def test_manual_trigger_is_gone_before_the_body_is_judged(api_client) -> None:
    """A 422 would tell the caller to fix the request and try again."""
    client = api_client()

    for body in ({}, {"unexpected": 1}, []):
        response = client.post(
            "/external-data/ingestion-runs", headers=API_HEADERS, json=body
        )
        assert response.status_code == 410, body


# ---------------------------------------------------------------------------
# API: freshness
# ---------------------------------------------------------------------------


def _freshness(client):
    return client.get("/external-data/freshness", headers=API_HEADERS)


def test_freshness_is_served_from_the_platform_under_every_old_setting(
    api_client, monkeypatch
) -> None:
    client = api_client()

    for setting, env in OLD_SETTINGS.items():
        _apply(monkeypatch, env)
        response = _freshness(client)

        assert response.status_code == 200, setting
        body = response.json()
        assert body["availability"]["source"] == "data_platform", setting
        assert body["correlation_id"] == "corr-cutover", setting
        assert {row["provider_id"] for row in body["freshness"]} == {
            "data_platform.foundation",
            "data_platform.product",
        }, setting
        assert "cutover" not in body, setting
        assert "dual_run" not in body, setting


def _with_facade(monkeypatch, facade) -> None:
    # `main.py` imports the factory inside its composition function, so the
    # route module is where the binding has to be replaced.
    import apps.api.app.routes.external_data as routes

    real = routes.create_external_data_router

    def replaced(**kwargs):
        kwargs["market_data_facade"] = facade
        return real(**kwargs)

    monkeypatch.setattr(routes, "create_external_data_router", replaced)


def test_freshness_reports_an_unwired_platform_arm_instead_of_inventing_one(
    api_client, monkeypatch
) -> None:
    """A deployment with no bound transport must say so, not serve an empty read."""
    _with_facade(monkeypatch, None)

    body = _freshness(api_client()).json()

    assert body["freshness"] == []
    assert body["availability"] == {
        "status": "UNAVAILABLE",
        "reason_code": "PLATFORM_FACADE_NOT_WIRED",
        "source": "data_platform",
    }


def test_freshness_reports_a_failing_platform_read_as_unavailable(
    api_client, monkeypatch
) -> None:
    class _Broken:
        def get_platform_snapshot(self, **_kwargs):
            raise RuntimeError("platform read exploded")

    _with_facade(monkeypatch, _Broken())

    response = _freshness(api_client())

    assert response.status_code == 200
    body = response.json()
    assert body["freshness"] == []
    assert body["availability"]["reason_code"] == "PLATFORM_SNAPSHOT_READ_FAILED"


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------


class _LiveStoreOps:
    is_live = True


@every_old_setting
def test_scheduler_enqueues_no_external_fetch_under_every_old_setting(
    env: dict[str, str],
) -> None:
    scheduler = ODayScheduler(
        persistence=build_persistence(), tenant_id="tenant-cutover", env=env
    )

    scheduler.run_once()

    assert scheduler.recurring_job_types() == ()
    assert scheduler.job_queue.claim_next() is None


def test_scheduler_still_enqueues_its_other_recurring_work() -> None:
    from types import SimpleNamespace

    bundle = build_persistence()
    scheduler = ODayScheduler(
        persistence=SimpleNamespace(
            job_queue=bundle.job_queue,
            tenant_repository=bundle.tenant_repository,
            store_ops_repository=_LiveStoreOps(),
        ),
        tenant_id="tenant-cutover",
        env={},
    )

    scheduler.run_once()

    job = scheduler.job_queue.claim_next()
    assert job is not None
    assert job.job_type == STORE_OPS_MATERIALIZE_JOB_TYPE
    assert job.payload["tenant_id"] == "tenant-cutover"


def test_scheduler_still_reports_a_missing_tenant() -> None:
    """A deployment that lost its tenant is misconfigured whether or not there
    is work to enqueue."""
    scheduler = ODayScheduler(persistence=build_persistence(), tenant_id="", env={})

    with pytest.raises(SchedulerTenantConfigurationError):
        scheduler.run_once()


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


OLD_JOB_PAYLOAD = {
    "tenant_id": "tenant-cutover",
    "provider_id": "listing.partner_feed",
    "schedule_id": "hourly-listing",
}


class _ExplodingPersistence:
    """Any attribute read means the handler started doing ingestion work."""

    def __getattr__(self, name: str):
        raise AssertionError(f"retired handler must not touch persistence.{name}")


@pytest.mark.parametrize("provider_mode", ["live", "disabled"])
@every_old_setting
def test_handler_refuses_without_touching_persistence(
    monkeypatch, env: dict[str, str], provider_mode: str
) -> None:
    _apply(monkeypatch, env)
    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", provider_mode)
    job = JobRecord(
        job_type=handlers.EXTERNAL_FETCH_JOB_TYPE,
        payload=dict(OLD_JOB_PAYLOAD),
        correlation_id="corr-cutover",
    )

    with pytest.raises(NonRetryableJobError) as excinfo:
        handlers.handle_external_fetch(job, _ExplodingPersistence())

    message = str(excinfo.value)
    assert message.startswith("external_fetch_decommissioned:")
    assert "listing.partner_feed" in message


def test_external_fetch_stays_registered() -> None:
    """An unregistered type would retry to an opaque 'unknown job type' instead
    of dead-lettering on the first attempt with the operator's reason."""
    registry = handlers.build_default_registry()

    assert registry.get(handlers.EXTERNAL_FETCH_JOB_TYPE) is handlers.handle_external_fetch


@pytest.mark.parametrize("mode", ["memory", "durable"])
def test_a_job_queued_before_the_retirement_dead_letters_on_its_first_attempt(
    mode: str, tmp_path
) -> None:
    bundle = (
        build_persistence(mode="memory")
        if mode == "memory"
        else build_persistence(mode="durable", db_path=tmp_path / "queue.sqlite3")
    )
    old_job, _ = bundle.job_queue.enqueue(
        JobRequest(
            job_type=handlers.EXTERNAL_FETCH_JOB_TYPE,
            payload=dict(OLD_JOB_PAYLOAD),
            idempotency_key="external-fetch:listing.partner_feed:old-window",
        ),
        correlation_id="corr-old",
    )
    next_job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="after-retirement", payload={}, idempotency_key="next"),
        correlation_id="corr-next",
    )
    registry = handlers.build_default_registry()
    processed: list[str] = []
    registry.register("after-retirement", lambda job, _persistence: processed.append(job.job_id))
    worker = ODayWorker(persistence=bundle, registry=registry)

    assert worker.run_once() is True

    dead = bundle.job_queue.get(old_job.job_id)
    assert dead.status == JobStatus.FAILED
    assert dead.delivery_state == JobDeliveryState.DEAD_LETTER
    assert "external_fetch_decommissioned" in dead.error_message
    assert "_retry_count" not in dead.payload

    # The next tick reaches the job behind it, and nothing is left to claim.
    assert worker.run_once() is True
    assert processed == [next_job.job_id]
    assert bundle.job_queue.get(next_job.job_id).status == JobStatus.SUCCEEDED
    assert worker.run_once() is False
    assert bundle.job_queue.get(old_job.job_id).status == JobStatus.FAILED
    assert bundle.ingestion_run_store.list_runs() == []


# ---------------------------------------------------------------------------
# Retained history
# ---------------------------------------------------------------------------

# One IngestionRunRecord as the last fetching release (b8e822e149) stored it:
# zlib-compressed pickle of a successful run with one quarantined row. The bytes
# name each class by import path, which is what this guards.
STORED_RUN = (
    "eNp9VVtvG0UUTlDja+KmTQMvBfkhDynFlmOJKLXEU+pCm5KSBN4qDePdY58hu7PuzGyCkZDKQwpI89bh1/CP+BWc"
    "Ga8vSQO72tWe++07s2/X/vq7tBIuu5dmcZ6AbsPPBpTkCYu54W0+Hici4kZksi3kCLT/YtpkCpy9/3zGOc3lKUSZ"
    "it179+g396vbtSWVSyZiZ7+eeWwNwUTYSwSZyFF7zJWRoNgQIO4pftna63U73f3Ofveg86RDV8+A5NK0UPh4E2fr"
    "Y5VdiJhsvN8HtzkiJR0h+FKCUinlMueJs2WjxGgEymHN3iUf6Tgj99GEnQN5fnVrUlPbkFWrs9/qHnzfOehRXp3O"
    "4/C+JnmyLKHA2nCTa2erZz8cHvb7T/tPKTffUzaTrD077Z994+z6pZBxdun5yjhbISUwIoXlz/fusFb+p/SwEqbl"
    "cMtWPP+XTHoZkVVPxpAYTvTRir9/d6fuip539NhaEQRk7HB76qxaOPtsqhHiQ8y4cbhj16MsHSewYNylGTEt+Vhj"
    "ZkJz18LUnN2OuMwkwSS5Lq/P+V7rvs5yFcE1Fdy1D+ZDzQYa1MU8Xn2Ktzn9acK1YTqPItCaXVJnVMrVORvA0KPx"
    "2D78DwU+NH7uO7ZBCFWQBDSHBNc9Y4GvBifTsY8YZbk07mjV3nuTc0UgFHKZWzeZoWIL+iNbHSrQKCmss63bF+ky"
    "U+egdHuGzpiFbXD2k7PQlmczD33fDBnBfJOwjBV8jLu4iffwC9zBFpWyPY/IdEKQouWTsXYv3p6srmAH9+wGJZ4I"
    "M2HDhI+0e5QPbDkldT4iXH1JPaDWNmetb05bHxrT/B9Qb/GxYB8sT53eS0uqwKhJ0fRju/Xh1DWNHT9/R4hbNNfh"
    "it08mZM3D5ONmZcJASKlbS721NnNQqKCRQFLiFpdEi1gScgeAe1WudhzQuMiNtlynUma3cep0JrExHmTC+WHJCCJ"
    "aYtsiSQ56JDNnSiLKePv8CvqSBzTJHRT6ObMiDKYmtlyIXX5lcsHVyG+BD8CKnfj5fT7Zq11GqVRPDLXTjm2vH0O"
    "n+MLWy1K92p3wuGHR9Pi9xx+i8e2ltLx7W1DV4jwa9jwCEw5uyA00ridXSVmZYZ894etwQVIw8KxQ0jbXMLGnNlY"
    "/AsKFr4iiOHrArIMf/QpIscBHuFLnw3GCDjEEeKfKEj/J3rOvR2e5AMCQ4knoAwh1a7zPBaGhTQ8XZ3+B0IVjRv/"
    "hHzQ/hdB4Zg5"
)


def test_a_run_stored_by_the_last_fetching_release_is_still_readable(api_client) -> None:
    raw = zlib.decompress(base64.b64decode(STORED_RUN))
    assert b"modules.external_data.workers.scheduled_fetch" in raw
    record = pickle.loads(raw)
    bundle = build_persistence()
    bundle.ingestion_run_store.save(record)

    client = api_client(bundle)
    headers = {**API_HEADERS, "x-tenant-id": "tenant-history"}
    runs = client.get("/external-data/ingestion-runs", headers=headers)
    quarantine = client.get("/external-data/quarantine", headers=headers)

    assert record.freshness.provider_id == "listing.partner_feed"
    assert runs.status_code == 200
    assert record.run_id in runs.text
    assert quarantine.status_code == 200
    assert "missing_required_field" in quarantine.text


# ---------------------------------------------------------------------------
# E2E seeding
# ---------------------------------------------------------------------------


def test_seed_waits_for_a_real_published_platform_snapshot(monkeypatch) -> None:
    empty = {"availability": {"source": "data_platform"}, "freshness": []}
    ready = {
        "availability": {"source": "data_platform", "status": "AVAILABLE"},
        "freshness": [{"source_snapshot_id": "foundation-release-1"}],
    }
    responses = iter((empty, ready))
    monkeypatch.setattr(seed_product_e2e_data, "get_json", lambda _url: next(responses))
    monkeypatch.setattr(seed_product_e2e_data.time, "sleep", lambda _s: None)

    assert seed_product_e2e_data.wait_for_platform_freshness("http://api") == ready


def test_seed_fails_loudly_when_no_platform_snapshot_ever_arrives(monkeypatch) -> None:
    """An empty read must not be recorded as a successful cut-over seed."""
    empty = {"availability": {"source": "persisted"}, "freshness": []}
    monkeypatch.setattr(seed_product_e2e_data, "get_json", lambda _url: empty)
    monkeypatch.setattr(seed_product_e2e_data.time, "sleep", lambda _s: None)

    with pytest.raises(RuntimeError) as excinfo:
        seed_product_e2e_data.wait_for_platform_freshness("http://api", timeout_seconds=0.01)

    assert "no published platform snapshot" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Consumer boundary
# ---------------------------------------------------------------------------


CONSUMER_FILES = (
    "apps/api/app/routes/external_data.py",
    "apps/api/oday_api/main.py",
    "apps/scheduler/oday_scheduler/main.py",
    "apps/worker/oday_worker/handlers.py",
)

FORBIDDEN_DIRECT_REFERENCES = (
    "modules.external_data.providers",
    "modules.external_data.connectors.provider_registry",
)


@pytest.mark.parametrize("path", CONSUMER_FILES)
def test_touched_consumer_code_grows_no_direct_provider_reference(path: str) -> None:
    """The cutover moves consumers toward the facade; it must not add coupling
    on the way. Mirrors delivery_toolchain/governance/emgi-consumer-boundary.json."""
    from pathlib import Path

    text = Path(path).read_text(encoding="utf-8")

    for pattern in FORBIDDEN_DIRECT_REFERENCES:
        assert pattern not in text, f"{path} references {pattern}"


def test_the_cutover_added_no_producer_shaped_file() -> None:
    """A provider/connector/scheduler-shaped file under modules/external_data/
    would be new producer capability, which belongs to oday-data-platform."""
    import json
    import subprocess
    from pathlib import Path

    policy = json.loads(
        Path("delivery_toolchain/governance/emgi-consumer-boundary.json").read_text()
    )
    added = subprocess.run(
        ["git", "diff", "--name-status", "-M", "origin/dev", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if added.returncode != 0:  # pragma: no cover - shallow clone / detached CI
        pytest.skip("origin/dev is not available for a boundary diff")

    tokens = [
        token.lower()
        for token in policy["forbidden_added_name_tokens_under_external_data"]
    ]
    for line in added.stdout.splitlines():
        fields = line.split("\t")
        if not fields or not fields[0].startswith(("A", "C", "R")):
            continue
        path = fields[-1]
        assert not path.startswith(tuple(policy["forbidden_added_prefixes"])), path
        assert path not in set(policy["forbidden_added_paths"]), path
        if path.startswith("modules/external_data/"):
            name = Path(path).name.lower()
            assert not any(token in name for token in tokens), path
