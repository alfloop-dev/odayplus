"""Origin, installation and measurement state of version 2 model-ready receipts.

Every row here is SIMULATED. The PostgreSQL cases use the isolated PG16 fixture and
the real path: CLI, engine, inventory, receipt file, loader, capability registry.
"""

from __future__ import annotations

import copy
import errno
import importlib.util
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Barrier, Event
from typing import Any

import pytest

from models.model_ready.contracts import MODEL_SPECS, DataBounds
from models.model_ready.storage import (
    ModelReadyDataError,
    ModelReadyInventory,
    PostgresModelReadySource,
)
from models.shared_ml import model_ready_receipt, production_contracts
from models.shared_ml.model_ready_receipt import (
    PRODUCTION_CAPABILITIES,
    RECEIPT_PATH,
    ModelReadyReceiptError,
    compute_receipt_sha256,
    load_model_ready_receipt,
    receipt_release_refusal,
)
from product_ops.modeling.model_ready_receipt import build_receipt, main, write_receipt
from tests.integration.test_model_ready_materialization import (
    _around_stats,
    _install_inventory_relation,
    _inventory_adapter,
    _PsycopgClient,
    _reinstall,
    _statement_timeout,
    _utc_at,
)

SITESCORE = MODEL_SPECS["sitescore"]
OBSERVED_AT = datetime(2026, 1, 1, tzinfo=UTC)
UNMEASURED = {
    "total_row_count": None,
    "ineligible_row_count": None,
    "unknown_eligibility_row_count": None,
    "eligible_unlabeled_row_count": None,
    "quality_measured_row_count": None,
}
COUNTS = (
    "observed_count",
    "eligible_count",
    *UNMEASURED,
    "source_snapshot_count",
)


class _Source:
    """Four measured, empty capabilities; keywords change SiteScore only."""

    def __init__(self, count: int = 0, **sitescore: Any) -> None:
        measured = (
            {
                "eligible_row_count": count,
                "labeled_row_count": count,
                "total_row_count": count,
                "quality_measured_row_count": count,
                "source_snapshot_count": 1,
                "source_snapshot_sha256": "d" * 64,
                "temporal_min": "2025-01-01",
                "temporal_max": "2025-06-30",
            }
            if count
            else {}
        )
        self.sitescore = {**measured, **sitescore}

    def inventory(self, spec: Any) -> ModelReadyInventory:
        item = ModelReadyInventory(
            model_key=spec.key,
            relation=spec.relation,
            contract_registry_exists=True,
            contract_version=spec.expected_view_version,
            contract_trainable=True,
            blocked_reason=None,
            relation_exists=True,
            available_columns=spec.required_columns,
            missing_columns=(),
            eligible_row_count=0,
            labeled_row_count=0,
            temporal_min=None,
            temporal_max=None,
            total_row_count=0,
            ineligible_row_count=0,
            unknown_eligibility_row_count=0,
            eligible_unlabeled_row_count=0,
            quality_measured_row_count=0,
            source_snapshot_count=0,
            installer_sha256="a" * 64,
        )
        return replace(item, **self.sitescore) if spec.key == "sitescore" else item


def _receipt(count: int = 0, **sitescore: Any) -> dict[str, Any]:
    return build_receipt(
        _Source(count, **sitescore), inventory_version="SIMULATED", observed_at=OBSERVED_AT
    )


def _database_receipt(count: int = 200) -> dict[str, Any]:
    """A receipt whose every fact is acceptable except the origin of its rows."""
    receipt = _receipt(count)
    receipt["observation"] = {
        "clock": "DATABASE", "isolation": "repeatable read", "snapshot": "10:12:10,11",
    }
    for item in receipt["capabilities"].values():
        if not item["observed_count"]:
            item.update(copy.deepcopy(receipt["capabilities"]["sitescore"]) | {
                key: item[key] for key in ("relation", "view_version", "expected_view_version")
            })
    return receipt


# A writer may use every name that the file system itself accepts (255 bytes).
_NAMES = {
    "short": "receipt.json",
    "220-bytes": "r" * 215 + ".json",
    "name-max": "r" * 250 + ".json",
    "multibyte-name-max": "收" * 83 + "r.json",
}


@pytest.fixture(params=_NAMES.values(), ids=_NAMES)
def receipt_name(request) -> str:
    return request.param


def _resigned(receipt: dict[str, Any], path: Any) -> dict[str, Any]:
    receipt["integrity"] = {"content_sha256": compute_receipt_sha256(receipt)}
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return load_model_ready_receipt(path)


def _compose(receipt: dict[str, Any], monkeypatch: Any) -> Any:
    """Run the real capability registry against another receipt, in isolation."""
    name = "_receipt_origin_production_contracts"
    spec = importlib.util.spec_from_file_location(name, production_contracts.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(model_ready_receipt, "load_model_ready_receipt", lambda: receipt)
    spec.loader.exec_module(module)
    return module


# --- the contract, without a database -----------------------------------------


def test_installations_and_unread_states_never_share_a_receipt() -> None:
    """All six produced at most two different receipts before version 2."""
    blocked = {**UNMEASURED, "contract_trainable": False, "relation_exists": False}
    receipts = [
        _receipt(),
        _receipt(installer_sha256="c" * 64),
        _receipt(
            **{**blocked, "installer_sha256": None},
            blocked_reason="MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING",
        ),
        _receipt(**blocked, blocked_reason="TEST_DISABLED"),
        _receipt(
            **UNMEASURED, missing_columns=("x",), blocked_reason="MODEL_READY_COLUMNS_MISSING"
        ),
        _receipt(
            **blocked, contract_version="other",
            blocked_reason="MODEL_READY_CONTRACT_VERSION_MISMATCH",
        ),
    ]
    assert len({item["integrity"]["content_sha256"] for item in receipts}) == len(receipts)
    items = [item["capabilities"]["sitescore"] for item in receipts]
    assert [item["measurement_status"] for item in items] == ["COMPLETE"] * 2 + ["NOT_QUERIED"] * 4
    assert all([item[name] for name in COUNTS] == [0] * 8 for item in items[:2])
    assert all([item[name] for name in COUNTS] == [None] * 8 for item in items[2:])


@pytest.mark.parametrize("missing", [*UNMEASURED, "installer_sha256"])
def test_a_missing_measurement_is_partial_and_cannot_release(missing: str) -> None:
    receipt = _receipt(200, **{missing: None})
    item = receipt["capabilities"]["sitescore"]
    assert item["measurement_status"] == "PARTIAL"
    assert item[missing] is None
    assert item["source_snapshot_count"] == 1
    assert receipt_release_refusal(receipt, "sitescore") == "MODEL_READY_MEASUREMENT_PARTIAL"


@pytest.mark.parametrize(
    ("simulated", "origin"), [(False, "UNKNOWN"), (True, "SIMULATED")]
)
def test_no_version_2_receipt_releases_a_model(simulated, origin, tmp_path, monkeypatch) -> None:
    """Enough labels, one snapshot, no seeding: still not a verified origin."""
    receipt = _database_receipt(10_000)
    receipt["source_origin"] = origin
    loaded = _resigned(receipt, tmp_path / "receipt.json")
    assert build_receipt(
        _Source(), inventory_version="SIMULATED", simulated=simulated
    )["source_origin"] == origin

    contracts = _compose(loaded, monkeypatch)
    assert contracts.production_model_names() == {}
    assert contracts.governed_disabled_services() == {"avm", "sitescore", "heatzone"}
    evidence = contracts.PRODUCTION_MODEL_CONTRACTS[
        "sitescore"
    ].governed_disabled_binding.to_audit_dict()
    assert evidence["observedCount"] == 10_000
    assert evidence["receiptEvidence"] == {
        "receiptSha256": loaded["integrity"]["content_sha256"],
        "sourceOrigin": origin,
        "databaseSnapshot": "10:12:10,11",
        "rowScope": "ENTIRE_VIEW_VERSION",
        "measurementStatus": "COMPLETE",
        "blockedReason": None,
        "installerSha256": "a" * 64,
        "sourceSnapshotSha256": "d" * 64,
        "totalRowCount": 10_000,
        "qualityMeasuredRowCount": 10_000,
        "temporalMin": "2025-01-01",
        "temporalMax": "2025-06-30",
        "releaseRefusal": f"MODEL_READY_SOURCE_{origin}",
    }
    json.dumps(evidence)


def test_unread_capability_stays_disabled_with_unknown_counts(tmp_path, monkeypatch) -> None:
    loaded = _resigned(
        _receipt(**UNMEASURED, contract_trainable=False, blocked_reason="TEST_DISABLED"),
        tmp_path / "receipt.json",
    )
    contracts = _compose(loaded, monkeypatch)
    binding = contracts.PRODUCTION_MODEL_CONTRACTS["sitescore"].governed_disabled_binding
    assert binding.observed_count is binding.eligible_count is None
    evidence = binding.to_audit_dict()["receiptEvidence"]
    assert evidence["releaseRefusal"] == "MODEL_READY_MEASUREMENT_NOT_QUERIED"
    assert evidence["blockedReason"] == "TEST_DISABLED"
    # Unknown counts are accepted only from a receipt that says so.
    with pytest.raises(ModelReadyReceiptError, match="non-negative"):
        replace(binding, receipt_evidence=None)
    with pytest.raises(ModelReadyReceiptError, match="non-negative"):
        replace(binding, observed_count=0)


def test_historical_receipt_keeps_its_contract(monkeypatch) -> None:
    receipt = load_model_ready_receipt()
    assert receipt["schema_version"] == 1
    assert receipt["integrity"]["content_sha256"].startswith("3f1c8ec4baa1e2f0")
    assert all(receipt_release_refusal(receipt, key) is None for key in PRODUCTION_CAPABILITIES)

    contracts = _compose(receipt, monkeypatch)
    assert contracts.production_model_names() == {"forecastops": "forecast_revenue_interval"}
    for key in contracts.governed_disabled_services():
        binding = contracts.PRODUCTION_MODEL_CONTRACTS[key].governed_disabled_binding
        assert binding.receipt_evidence is None
        assert "receiptEvidence" not in binding.to_audit_dict()


@pytest.mark.parametrize("read_only", [False, True], ids=["writable", "read-only-checkout"])
def test_historical_receipt_is_never_overwritten(read_only, receipt_name, tmp_path) -> None:
    # Only a byte copy is ever a writer's target; the tracked original is read.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    target = checkout / receipt_name
    historical = RECEIPT_PATH.read_bytes()
    target.write_bytes(historical)
    if read_only:
        target.chmod(0o444)
        checkout.chmod(0o555)
    before = target.stat()
    try:
        with pytest.raises(FileExistsError, match="different immutable"):
            write_receipt(_receipt(), target)
        # Publishing the same content again needs no write access either.
        write_receipt(load_model_ready_receipt(target), target)
        after = target.stat()
        assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (
            before.st_ino, before.st_mode, before.st_mtime_ns,
        )
        assert target.read_bytes() == historical
        assert list(checkout.iterdir()) == [target]
    finally:
        checkout.chmod(0o755)


@pytest.mark.parametrize(
    "extra",
    [
        {"source_origin": "UNKNOWN"},
        {"observation": {}},
        {"row_scope": "ENTIRE_VIEW_VERSION"},
        {"capability": {"installer_sha256": "a" * 64}},
        {"capability": {"measurement_status": "COMPLETE"}},
    ],
)
def test_version_1_cannot_be_completed_afterwards(extra, tmp_path) -> None:
    receipt = load_model_ready_receipt()
    receipt["capabilities"]["sitescore"].update(extra.pop("capability", {}))
    receipt.update(extra)
    with pytest.raises(ModelReadyReceiptError, match="cannot carry version 2 evidence"):
        _resigned(receipt, tmp_path / "receipt.json")


def test_version_2_cannot_be_relabelled_as_version_1(tmp_path) -> None:
    for version in (1, True, 1.0, "2", 3, None):
        with pytest.raises(ModelReadyReceiptError):
            _resigned({**_receipt(200), "schema_version": version}, tmp_path / "receipt.json")


_EDITS = [
    ("observed_at", "2026-01-02T00:00:00Z"),
    ("source_origin", "SIMULATED"),
    ("inventory_version", "other"),
    ("installer_sha256", "e" * 64),
    ("source_snapshot_sha256", "e" * 64),
    ("temporal_max", "2025-06-29"),
    ("quality_measured_row_count", 199),
    ("source_snapshot_count", 2),
    ("total_row_count", 201),
    ("observed_count", 199),
    ("eligible_count", 201),
    ("ineligible_row_count", 1),
    ("unknown_eligibility_row_count", 1),
    ("eligible_unlabeled_row_count", 1),
    ("temporal_min", "2025-01-02"),
    ("relation", "model_ready.other_view"),
    ("view_version", "other-version"),
    ("expected_view_version", "other-version"),
    ("blocked_reason", "TEST_DISABLED"),
    ("observation", {"clock": "CALLER", "isolation": "repeatable read", "snapshot": "1:2:"}),
    ("measurement_status", "PARTIAL"),
]


@pytest.mark.parametrize(("key", "value"), _EDITS)
def test_every_fact_is_covered_by_the_integrity_hash(key, value, tmp_path) -> None:
    receipt = _receipt(200)
    target = receipt if key in receipt else receipt["capabilities"]["sitescore"]
    assert target[key] != value
    target[key] = value
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ModelReadyReceiptError, match="integrity hash mismatch"):
        load_model_ready_receipt(path)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("source_origin", "REAL", "no verified origin"),
        ("source_origin", None, "no verified origin"),
        ("row_scope", "TRAINING_BOUNDS", "row_scope"),
        ("auto_seeded", True, "auto_seeded"),
        ("observed_at", "2026-02-30T00:00:00Z", "observed_at"),
        ("observation", {"clock": "DATABASE", "isolation": None, "snapshot": None}, "observation"),
        (
            "observation",
            {"clock": "DATABASE", "isolation": "read committed", "snapshot": "1:1:"},
            "observation",
        ),
        ("unexpected", 1, "unexpected version 2 fields"),
        ("installer_sha256", None, "installer_sha256"),
        ("installer_sha256", "A" * 64, "malformed"),
        ("view_version", "other", "another view version"),
        ("measurement_status", "NOT_QUERIED", "why it was not queried"),
        ("measurement_status", "PARTIAL", "nothing is missing"),
        ("measurement_status", "VERIFIED", "unknown measurement_status"),
        ("total_row_count", None, "without every count"),
        ("source_snapshot_count", None, "without every count"),
        ("total_row_count", True, "malformed count"),
        ("total_row_count", 201, "contradict"),
        ("eligible_unlabeled_row_count", 1, "contradict"),
        ("quality_measured_row_count", 201, "contradict"),
        ("quality_measured_row_count", 0, "blocked_reason"),
        ("blocked_reason", "TEST_DISABLED", "blocked_reason"),
        ("source_snapshot_count", 0, "source snapshot digest"),
        ("source_snapshot_sha256", None, "source snapshot digest"),
        ("temporal_min", None, "data period"),
        ("temporal_min", "2025-07-01", "reversed"),
        ("temporal_max", "2025-06-30T00:00:00", "data period"),
        ("temporal_max", "2026-01-01T00:00:01Z", "ends after observed_at"),
        ("extra", 1, "unexpected fields"),
    ],
)
def test_resigned_but_contradictory_evidence_is_refused(key, value, message, tmp_path) -> None:
    receipt = _receipt(200)
    top = {*receipt, "unexpected"}
    (receipt if key in top else receipt["capabilities"]["sitescore"])[key] = value
    with pytest.raises(ModelReadyReceiptError, match=message):
        _resigned(receipt, tmp_path / "receipt.json")


def test_unread_capability_cannot_state_a_measurement(tmp_path) -> None:
    states = {**UNMEASURED, "contract_trainable": False, "blocked_reason": "TEST_DISABLED"}
    stated = [(name, 0) for name in COUNTS]
    stated += [("total_row_count", []), ("temporal_max", "2025-01-01"), ("temporal_min", {})]
    stated += [("source_snapshot_sha256", "d" * 64)]
    for key, value in stated:
        receipt = _receipt(**states)
        receipt["capabilities"]["sitescore"][key] = value
        with pytest.raises(ModelReadyReceiptError, match="not queried"):
            _resigned(receipt, tmp_path / "receipt.json")


@pytest.mark.parametrize("service", PRODUCTION_CAPABILITIES)
def test_every_capability_must_be_accounted_for(service, tmp_path) -> None:
    receipt = _receipt()
    del receipt["capabilities"][service]
    with pytest.raises(ModelReadyReceiptError, match=f"no capability entry for '{service}'"):
        _resigned(receipt, tmp_path / "receipt.json")


def test_statistics_without_counts_are_not_a_count_of_zero() -> None:
    class _NoStatistics:
        def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
            if "to_regclass" in sql:
                return {"relation": params[0]}
            if "FROM model_ready.view_contracts" in sql:
                return {
                    "view_version": SITESCORE.expected_view_version, "contract_state": "ACTIVE",
                    "training_enabled": True, "installer_sha256": "a" * 64,
                }
            return None

        def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            return [{"column_name": name} for name in SITESCORE.required_columns]

    with pytest.raises(ModelReadyDataError, match="COUNTS_UNREADABLE"):
        PostgresModelReadySource(_NoStatistics()).inventory(SITESCORE)


# --- the same path on PostgreSQL 16 -------------------------------------------


def _install_all(client: _PsycopgClient, *, digest: str = "1" * 64) -> None:
    """One labeled, quality-measured SIMULATED row behind each capability's view."""
    for service in PRODUCTION_CAPABILITIES:
        _install_inventory_relation(
            client, MODEL_SPECS[service], sleep_seconds=0, installer_sha256=digest, quality="0.5"
        )
    client.execute("TRUNCATE model_ready.view_contracts")
    client.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS view_contracts_relation "
        "ON model_ready.view_contracts (relation_name)"
    )
    for service in PRODUCTION_CAPABILITIES:
        spec = MODEL_SPECS[service]
        client.execute(
            "INSERT INTO model_ready.view_contracts VALUES (?, ?, 'ACTIVE', TRUE, NULL, ?)",
            (spec.relation, spec.expected_view_version, digest),
        )


def _replace_view(client: _PsycopgClient, spec: Any, old: str, new: str) -> None:
    body = client.query_one("SELECT pg_get_viewdef(?::regclass) AS body", (spec.relation,))["body"]
    assert old in body, body
    client.execute(f"CREATE OR REPLACE VIEW {spec.relation} AS {body.replace(old, new)}")


@contextmanager
def _database(intake_blank_db: Any) -> Any:
    with (
        intake_blank_db.connect() as other,
        _inventory_adapter(intake_blank_db, "engine") as (engine, _),
    ):
        installer = _PsycopgClient(other)
        _install_all(installer)
        yield installer, engine


def _read(engine: Any, **options: Any) -> dict[str, Any]:
    return build_receipt(
        PostgresModelReadySource(engine), inventory_version="SIMULATED", **options
    )


@pytest.mark.requires_live_env
def test_postgresql_cli_writes_one_snapshot_that_the_loader_accepts(
    intake_blank_db, monkeypatch, tmp_path
) -> None:
    from shared.infrastructure.persistence import postgresql

    url = "postgresql://isolated@simulated.invalid/isolated"
    path = tmp_path / _NAMES["multibyte-name-max"]
    with _database(intake_blank_db) as (installer, engine):
        avm = MODEL_SPECS["avm"]
        _replace_view(installer, avm, "generate_series(1, 1)", "generate_series(1, 0)")
        _replace_view(
            installer, SITESCORE, "(0.5)::double precision AS confidence",
            "NULL::double precision AS confidence",
        )
        opened: list[dict[str, Any]] = []

        def connect(database_url: str, **options: Any) -> Any:
            assert database_url == url
            opened.append(options)
            return engine

        monkeypatch.setattr(postgresql, "PostgresEngine", connect)
        monkeypatch.setattr(engine, "close", lambda: opened.append({"closed": True}))
        monkeypatch.setenv("ODAY_DATABASE_URL", url)
        before = datetime.fromisoformat(engine.query_one("SELECT clock_timestamp() AS t")["t"])
        command = ["generate", "--inventory-version", "SIMULATED", "--output", str(path)]
        assert main(command) == 0
        after = datetime.fromisoformat(engine.query_one("SELECT clock_timestamp() AS t")["t"])

        # Reading installed nothing, migrated nothing and left no setting behind.
        assert opened == [{"bootstrap": False, "validate_schema": False}, {"closed": True}]
        assert installer.query_one("SELECT to_regnamespace('odp_runtime') AS n") == {"n": None}
        assert _statement_timeout(engine) == "0"
        assert engine.query_one("SHOW transaction_read_only") == {"transaction_read_only": "off"}

        receipt = load_model_ready_receipt(path)
        assert before <= datetime.fromisoformat(receipt["observed_at"]) <= after
        assert receipt["observation"]["clock"] == "DATABASE"
        assert receipt["source_origin"] == "UNKNOWN"
        items = receipt["capabilities"]
        assert {item["measurement_status"] for item in items.values()} == {"COMPLETE"}
        assert {item["installer_sha256"] for item in items.values()} == {"1" * 64}
        assert [items["avm"][name] for name in COUNTS] == [0] * 8
        assert items["avm"]["temporal_min"] is items["avm"]["source_snapshot_sha256"] is None
        assert items["sitescore"]["observed_count"] == 1
        assert items["sitescore"]["quality_measured_row_count"] == 0
        assert items["sitescore"]["blocked_reason"] == "MODEL_READY_QUALITY_UNMEASURED"
        assert items["heatzone"]["quality_measured_row_count"] == 1
        assert items["heatzone"]["temporal_max"] == "2026-01-01"
        assert items["heatzone"]["source_snapshot_count"] == 1
        assert _compose(receipt, monkeypatch).production_model_names() == {}

        # A later reading is another receipt; it never replaces the first one.
        written = path.read_bytes()
        with pytest.raises(FileExistsError, match="different immutable"):
            main(command)
        assert path.read_bytes() == written
        with pytest.raises(ValueError, match="cannot replace"):
            _read(engine, observed_at=OBSERVED_AT)


@pytest.mark.requires_live_env
def test_postgresql_receipts_tell_installations_apart(intake_blank_db) -> None:
    with _database(intake_blank_db) as (installer, engine):
        receipts = [_read(engine)]
        installer.execute(
            "UPDATE model_ready.view_contracts SET installer_sha256 = ?", ("2" * 64,)
        )
        receipts.append(_read(engine))
        items = [copy.deepcopy(receipt["capabilities"]) for receipt in receipts]
        digests = [{item.pop("installer_sha256") for item in found.values()} for found in items]
        assert digests == [{"1" * 64}, {"2" * 64}]
        assert items[0] == items[1]


@pytest.mark.requires_live_env
@pytest.mark.parametrize("digests", [("2" * 64,), ("2" * 64, "1" * 64)], ids=["A-B", "A-B-A"])
def test_postgresql_reinstallation_while_reading_leaves_no_receipt(
    intake_blank_db, monkeypatch, digests
) -> None:
    with _database(intake_blank_db) as (installer, engine):
        with monkeypatch.context() as patch:

            def reinstall() -> None:
                for index, digest in enumerate(digests):
                    copies = 3 if index % 2 == 0 else 1
                    _reinstall(installer, SITESCORE, copies=copies, digest=digest)

            _around_stats(patch, engine, SITESCORE, before=reinstall)
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_CONTRACT_CHANGED"):
                _read(engine)
        assert _statement_timeout(engine) == "0"
        item = _read(engine)["capabilities"]["sitescore"]
        assert item["installer_sha256"] == digests[-1]
        assert item["observed_count"] == (3 if len(digests) == 1 else 1)


@pytest.mark.requires_live_env
def test_postgresql_all_capabilities_share_the_first_snapshot(intake_blank_db, monkeypatch) -> None:
    """Rows committed during the reading belong to the next receipt."""
    with _database(intake_blank_db) as (installer, engine):
        installer.execute("CREATE TABLE public.simulated_rows (n integer)")
        installer.execute("INSERT INTO public.simulated_rows VALUES (1)")
        _replace_view(
            installer, SITESCORE, "generate_series(1, 1)",
            "generate_series(1, (SELECT n FROM public.simulated_rows))",
        )
        with monkeypatch.context() as patch:
            _around_stats(
                patch, engine, MODEL_SPECS["forecastops"],
                after=lambda: installer.execute("UPDATE public.simulated_rows SET n = 5"),
            )
            during = _read(engine)
        later = _read(engine)
        assert during["capabilities"]["sitescore"]["observed_count"] == 1
        assert later["capabilities"]["sitescore"]["observed_count"] == 5
        assert during["observation"]["snapshot"] != later["observation"]["snapshot"]
        assert during["observed_at"] < later["observed_at"]


def _count_and_date_views_by(installer: _PsycopgClient) -> None:
    """Every capability counts public.simulated_sales; AVM's period is its real timestamps."""
    installer.execute("CREATE TABLE public.simulated_sales (at timestamptz NOT NULL)")
    for service in PRODUCTION_CAPABILITIES:
        spec = MODEL_SPECS[service]
        body = installer.query_one(
            "SELECT pg_get_viewdef(?::regclass) AS body", (spec.relation,)
        )["body"]
        changes = {
            "generate_series(1, 1)":
                "generate_series(1, (SELECT count(*)::integer FROM public.simulated_sales))",
        }
        if service == "avm":
            changes[f"'2026-01-01'::date AS {spec.temporal_column}"] = (
                f"(SELECT max(at) FROM public.simulated_sales) AS {spec.temporal_column}"
            )
        for old, new in changes.items():
            assert old in body, body
            body = body.replace(old, new)
        # A column's type cannot be replaced in place.
        installer.execute(f"DROP VIEW {spec.relation}")
        installer.execute(f"CREATE VIEW {spec.relation} AS {body}")


@pytest.mark.requires_live_env
def test_postgresql_observation_time_covers_every_row_its_snapshot_shows(
    intake_blank_db, monkeypatch, tmp_path
) -> None:
    """BEGIN is earlier than the snapshot: a row committed in between is visible."""

    def sell(at: str = "clock_timestamp()") -> datetime:
        row = installer.query_one(
            f"INSERT INTO public.simulated_sales VALUES ({at}) RETURNING at"
        )
        return row["at"].astimezone(UTC)

    with _database(intake_blank_db) as (installer, engine):
        _count_and_date_views_by(installer)
        execute, query_one = engine.execute, engine.query_one
        order: list[str] = []
        seen: dict[str, datetime] = {}

        def after_set(sql: str, params: tuple[Any, ...] = ()) -> Any:
            result = execute(sql, params)
            if sql.startswith("SET TRANSACTION"):
                order.append("set")
                seen["visible"] = sell()
            return result

        def after_first_select(sql: str, params: tuple[Any, ...] = ()) -> Any:
            row = query_one(sql, params)
            if order == ["set"]:
                order.append("snapshot")
                began = query_one("SELECT transaction_timestamp() AS t")["t"]
                seen["began"] = datetime.fromisoformat(began).astimezone(UTC)
                seen["invisible"] = sell()
            return row

        with monkeypatch.context() as patch:
            patch.setattr(engine, "execute", after_set)
            patch.setattr(engine, "query_one", after_first_select)
            receipt = _read(engine)
        assert order == ["set", "snapshot"]
        path = tmp_path / "receipt.json"
        write_receipt(receipt, path)
        receipt = load_model_ready_receipt(path)

        observed_at = datetime.fromisoformat(receipt["observed_at"])
        assert seen["began"] < seen["visible"] < observed_at < seen["invisible"]
        items = receipt["capabilities"]
        assert {service: item["observed_count"] for service, item in items.items()} == dict.fromkeys(
            PRODUCTION_CAPABILITIES, 1
        )
        assert datetime.fromisoformat(items["avm"]["temporal_max"]) == seen["visible"]
        assert _statement_timeout(engine) == "0"

        later = _read(engine)["capabilities"]
        assert {item["observed_count"] for item in later.values()} == {2}
        assert datetime.fromisoformat(later["avm"]["temporal_max"]) == seen["invisible"]

        # The period check itself is as strict as before.
        sell("clock_timestamp() + interval '1 minute'")
        with pytest.raises(ModelReadyReceiptError, match="after observed_at"):
            _read(engine)


@pytest.mark.requires_live_env
def test_postgresql_every_capability_of_a_receipt_is_bounded(intake_blank_db) -> None:
    with _database(intake_blank_db) as (installer, engine):
        for service in PRODUCTION_CAPABILITIES:
            _install_all_again(installer)
            _replace_view(installer, MODEL_SPECS[service], "pg_sleep((0)::", "pg_sleep((30)::")
            with pytest.raises(ModelReadyDataError, match=f"{service}: MODEL_READY_INVENTORY_TIMEOUT"):
                build_receipt(
                    PostgresModelReadySource(engine, inventory_timeout_ms=2_000),
                    inventory_version="SIMULATED",
                )
            assert _statement_timeout(engine) == "0"


@pytest.mark.requires_live_env
def test_postgresql_unread_capability_is_recorded_and_the_others_are_measured(
    intake_blank_db,
) -> None:
    contracts, relation = "model_ready.view_contracts", SITESCORE.relation
    where = f"WHERE relation_name = '{relation}'"
    with _database(intake_blank_db) as (installer, engine):
        for change, reason, digest in (
            (f"UPDATE {contracts} SET view_version = 'other' {where}",
             "MODEL_READY_CONTRACT_VERSION_MISMATCH", "1" * 64),
            (f"UPDATE {contracts} SET installer_sha256 = NULL {where}",
             "MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING", None),
            (f"UPDATE {contracts} SET training_enabled = FALSE, blocked_reason = 'OFF' {where}",
             "OFF", "1" * 64),
            (f"DROP VIEW {relation}", "MODEL_READY_RELATION_MISSING", "1" * 64),
            (f"ALTER VIEW {relation} RENAME COLUMN {SITESCORE.label_column} TO renamed",
             "MODEL_READY_COLUMNS_MISSING", "1" * 64),
        ):
            _install_all_again(installer)
            installer.execute(change)
            items = _read(engine)["capabilities"]
            item = items.pop("sitescore")
            assert (item["measurement_status"], item["blocked_reason"]) == ("NOT_QUERIED", reason)
            assert item["installer_sha256"] == digest
            assert [item[name] for name in COUNTS] == [None] * 8
            assert {other["measurement_status"] for other in items.values()} == {"COMPLETE"}

        for change, message in (
            (f"DELETE FROM {contracts} {where}", "view version is unavailable"),
            (f"DROP TABLE {contracts}", "view_contracts is unavailable"),
        ):
            _install_all_again(installer)
            installer.execute(change)
            with pytest.raises(RuntimeError, match=message):
                _read(engine)


def _install_all_again(installer: _PsycopgClient) -> None:
    installer.execute("DROP SCHEMA IF EXISTS model_ready CASCADE")
    _install_all(installer)


@pytest.mark.requires_live_env
def test_postgresql_first_registry_read_is_bounded(intake_blank_db) -> None:
    """A locked registry ends in the inventory's own refusal, not in an open wait."""
    with _database(intake_blank_db) as (installer, engine), installer.connection.transaction():
        installer.execute("LOCK TABLE model_ready.view_contracts IN ACCESS EXCLUSIVE MODE")
        for read in (
            lambda source: source.inventory(SITESCORE),
            lambda source: build_receipt(source, inventory_version="SIMULATED"),
        ):
            with pytest.raises(ModelReadyDataError, match="MODEL_READY_INVENTORY_TIMEOUT"):
                read(PostgresModelReadySource(engine, inventory_timeout_ms=300))
            assert _statement_timeout(engine) == "0"


@pytest.mark.requires_live_env
def test_postgresql_source_digest_names_the_set_of_cited_snapshots(intake_blank_db) -> None:
    current = "ARRAY['snapshot-1'::text]"
    seen: dict[str, tuple[int, str | None]] = {}
    with _database(intake_blank_db) as (installer, engine):
        source = PostgresModelReadySource(engine)
        for ids in (
            "ARRAY['a'::text, 'b'::text]", "ARRAY['b'::text, 'a'::text, 'b'::text, NULL::text]",
            "ARRAY['a,b'::text]", "ARRAY['a\",\"b'::text]", "ARRAY[NULL::text]",
        ):
            _replace_view(installer, SITESCORE, current, ids)
            item = source.inventory(SITESCORE)
            seen[ids] = (item.source_snapshot_count, item.source_snapshot_sha256)
            body = installer.query_one(
                "SELECT pg_get_viewdef(?::regclass) AS body", (SITESCORE.relation,)
            )["body"]
            current = body[body.index("ARRAY["): body.index(" AS source_snapshot_ids")]
    first, reordered, comma, quoted, absent = seen.values()
    assert first == reordered and first[0] == 2
    assert len({first[1], comma[1], quoted[1]}) == 3
    assert absent == (0, None)


@pytest.mark.requires_live_env
def test_postgresql_receipt_does_not_describe_a_training_selection(intake_blank_db) -> None:
    """What has to be compared separately before a receipt can support a training run."""
    with _database(intake_blank_db) as (installer, engine):
        _reinstall(installer, SITESCORE, copies=3, digest="1" * 64)
        source = PostgresModelReadySource(engine)
        first = _read(engine)
        assert first["row_scope"] == "ENTIRE_VIEW_VERSION"
        assert first["capabilities"]["sitescore"]["observed_count"] == 3

        # The end bound is exclusive and max_rows truncates: neither is in the receipt.
        start, last, end = (_utc_at(date(2025, 12, 1)), _utc_at(date(2026, 1, 1)),
                            _utc_at(date(2026, 1, 2)))
        assert len(source.load(SITESCORE, DataBounds(start, end, 10)).rows) == 3
        assert len(source.load(SITESCORE, DataBounds(start, end, 2)).rows) == 2
        with pytest.raises(ModelReadyDataError, match="inside the requested bounds"):
            source.load(SITESCORE, DataBounds(start, last, 10))

        # Different label values with the same counts, period and cited snapshots.
        body = installer.query_one(
            "SELECT pg_get_viewdef(?::regclass) AS body", (SITESCORE.relation,)
        )["body"]
        label = f"AS {SITESCORE.label_column}"
        value = body[: body.index(label)].rsplit("\n", 1)[-1].rsplit(",", 1)[-1].strip()
        _replace_view(installer, SITESCORE, f"{value} {label}", f"(7)::double precision {label}")
        second = _read(engine)
        assert source.load(SITESCORE, DataBounds(start, end, 10)).rows[0][
            SITESCORE.label_column
        ] == 7
        assert first["capabilities"] == second["capabilities"]
        assert first["observation"] != second["observation"]


# --- P1: receipt refusal enforced at real runtime/admission/API/worker boundaries ---


class _SpyMlflowClient:
    """Reports a valid production alias if asked; records every registry call."""

    def __init__(self, model_name: str = "forecast_revenue_interval") -> None:
        self.model_name = model_name
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def get_model_version_by_alias(self, name: str, alias: str) -> Any:
        self.calls.append(("get_model_version_by_alias", (name, alias)))
        return type(
            "_Version",
            (),
            {
                "name": name,
                "version": "1",
                "current_stage": "Production",
                "aliases": [alias],
                "source": "file:///models/simulated.zip",
                "tags": {},
            },
        )()

    def get_run(self, run_id: str) -> Any:
        self.calls.append(("get_run", (run_id,)))
        return None


def _v2_refusal_case(
    case: str, tmp_path: Any, service: str = "forecastops"
) -> tuple[dict[str, Any], str]:
    """Return a validated v2 receipt and its canonical refusal for one service."""
    if case == "UNKNOWN":
        receipt = _database_receipt(200)
        receipt["source_origin"] = "UNKNOWN"
        refusal = "MODEL_READY_SOURCE_UNKNOWN"
    elif case == "SIMULATED":
        receipt = _database_receipt(200)
        receipt["source_origin"] = "SIMULATED"
        refusal = "MODEL_READY_SOURCE_SIMULATED"
    elif case == "NOT_QUERIED":
        receipt = _receipt()
        receipt["capabilities"]["forecastops"].update(
            {
                **UNMEASURED,
                "observed_count": None,
                "eligible_count": None,
                "source_snapshot_count": None,
                "source_snapshot_sha256": None,
                "temporal_min": None,
                "temporal_max": None,
                "measurement_status": "NOT_QUERIED",
                "blocked_reason": "TEST_DISABLED",
            }
        )
        refusal = "MODEL_READY_MEASUREMENT_NOT_QUERIED"
    elif case == "PARTIAL":
        receipt = _database_receipt(200)
        receipt["capabilities"]["forecastops"].update(
            {
                "installer_sha256": None,
                "measurement_status": "PARTIAL",
            }
        )
        refusal = "MODEL_READY_MEASUREMENT_PARTIAL"
    elif case == "OBSERVATION_UNBOUND":
        receipt = _receipt(200)
        receipt["capabilities"]["forecastops"].update(
            copy.deepcopy(receipt["capabilities"]["sitescore"])
            | {
                key: receipt["capabilities"]["forecastops"][key]
                for key in ("relation", "view_version", "expected_view_version")
            }
        )
        refusal = "MODEL_READY_OBSERVATION_UNBOUND"
    elif case == "QUALITY_UNMEASURED":
        receipt = _database_receipt(200)
        receipt["capabilities"]["forecastops"].update(
            {
                "quality_measured_row_count": 0,
                "blocked_reason": "MODEL_READY_QUALITY_UNMEASURED",
            }
        )
        refusal = "MODEL_READY_QUALITY_UNMEASURED"
    else:  # pragma: no cover - test helper guard
        raise ValueError(f"unknown refusal case: {case}")
    if service != "forecastops":
        item = receipt["capabilities"][service]
        receipt["capabilities"][service] = {
            **receipt["capabilities"]["forecastops"],
            **{key: item[key] for key in ("relation", "view_version", "expected_view_version")},
        }
    loaded = _resigned(receipt, tmp_path / f"receipt-{case.lower()}.json")
    return loaded, refusal


@pytest.mark.parametrize(
    "case",
    ["UNKNOWN", "SIMULATED", "NOT_QUERIED", "PARTIAL", "OBSERVATION_UNBOUND", "QUALITY_UNMEASURED"],
)
@pytest.mark.parametrize("explicit_names", [False, True], ids=["default-names", "explicit-names"])
def test_runtime_refuses_v2_receipt_before_registry_or_artifact_access(
    case: str, explicit_names: bool, tmp_path: Any, monkeypatch: Any
) -> None:
    from models.shared_ml.production_runtime import (
        MlflowProductionModelRuntime,
        ProductionModelApprovalError,
    )

    loaded, expected_refusal = _v2_refusal_case(case, tmp_path)
    assert receipt_release_refusal(loaded, "unregistered_service") == (
        "MODEL_READY_CAPABILITY_MISSING"
    )
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", loaded)

    client = _SpyMlflowClient()
    artifact_calls: list[tuple[str, str]] = []
    model_names = (
        {"forecastops": "forecast_revenue_interval", "sitescore": "sitescore_propensity"}
        if explicit_names
        else None
    )
    runtime = MlflowProductionModelRuntime(
        tracking_uri="https://mlflow.local.invalid",
        client=client,
        artifact_loader=lambda uri, tracking: artifact_calls.append((uri, tracking)) or b"",
        model_names=model_names,
    )
    for service in ("forecastops", "sitescore"):
        expected = receipt_release_refusal(loaded, service)
        assert expected is not None
        if service == "forecastops":
            assert expected == expected_refusal
        with pytest.raises(ProductionModelApprovalError) as resolve_exc:
            runtime.resolve(service=service, expected_feature_schema_version="schema-v1")
        assert resolve_exc.value.code == expected
        with pytest.raises(ProductionModelApprovalError) as admit_exc:
            runtime.read_admission(service=service, expected_feature_schema_version="schema-v1")
        assert admit_exc.value.code == expected
        with pytest.raises(ProductionModelApprovalError) as infer_exc:
            runtime.infer(
                service=service,
                rows=[],
                expected_feature_schema_version="schema-v1",
            )
        assert infer_exc.value.code == expected

    assert client.calls == []
    assert artifact_calls == []


def test_runtime_rejects_unmapped_service_without_fallback_under_v1(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from models.shared_ml.production_runtime import (
        MlflowProductionModelRuntime,
        ProductionModelRegistryError,
    )

    historical = load_model_ready_receipt()
    assert historical["schema_version"] == 1
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", historical)

    client = _SpyMlflowClient()
    empty_runtime = MlflowProductionModelRuntime(
        tracking_uri="https://mlflow.local.invalid",
        client=client,
        model_names={},
    )
    with pytest.raises(ProductionModelRegistryError, match="no configured production model mapping"):
        empty_runtime.resolve(service="forecastops", expected_feature_schema_version="schema-v1")

    default_runtime = MlflowProductionModelRuntime(
        tracking_uri="https://mlflow.local.invalid",
        client=client,
    )
    with pytest.raises(ProductionModelRegistryError, match="no configured production model mapping"):
        default_runtime.read_admission(
            service="sitescore", expected_feature_schema_version="schema-v1"
        )
    assert client.calls == []


def test_admission_port_refuses_v2_receipt_before_guard_or_registry(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from models.shared_ml.current_model_admission import CurrentModelAdmissionPort
    from models.shared_ml.production_runtime import ProductionModelApprovalError

    loaded, expected_refusal = _v2_refusal_case("UNKNOWN", tmp_path)
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", loaded)

    guard_calls: list[str] = []
    read_calls: list[dict[str, Any]] = []
    engine = type("_PgStubEngine", (), {"dialect": "postgresql"})()
    store = type("_StubStore", (), {"engine": engine})()

    class _SpyRepo:
        _store = store

        @contextmanager
        def release_recovery_guard(self, model_name: str) -> Any:
            guard_calls.append(model_name)
            yield

    class _SpyRuntime:
        model_names = {"sitescore": "sitescore_propensity"}

        def read_admission(self, **kwargs: Any) -> dict[str, Any]:
            read_calls.append(kwargs)
            return {}

    port = CurrentModelAdmissionPort(
        runtime=_SpyRuntime(),
        registry_repository=_SpyRepo(),
        engine=engine,
    )
    with pytest.raises(ProductionModelApprovalError) as exc_info:
        port.read(service="sitescore", expected_feature_schema_version="schema-v1")
    assert exc_info.value.code == receipt_release_refusal(loaded, "sitescore")
    assert expected_refusal == "MODEL_READY_SOURCE_UNKNOWN"
    assert guard_calls == []
    assert read_calls == []


@pytest.mark.parametrize("case", ["UNKNOWN", "SIMULATED", "NOT_QUERIED", "PARTIAL"])
def test_api_composition_refuses_v2_receipt_without_touching_mlflow(
    case: str, tmp_path: Any, monkeypatch: Any
) -> None:
    from types import SimpleNamespace

    from apps.api.oday_api.main import create_app
    from models.shared_ml.production_runtime import MlflowProductionModelRuntime
    from shared.infrastructure.persistence.factory import _durable_bundle
    from tests.production_composition_binding import bind_offline_score_participants

    loaded, expected_refusal = _v2_refusal_case(case, tmp_path)
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", loaded)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")

    client = _SpyMlflowClient()
    artifact_calls: list[tuple[str, str]] = []
    runtime = MlflowProductionModelRuntime(
        tracking_uri="https://mlflow.local.invalid",
        client=client,
        artifact_loader=lambda uri, tracking: artifact_calls.append((uri, tracking)) or b"",
    )
    monkeypatch.setattr(
        MlflowProductionModelRuntime,
        "from_environment",
        classmethod(lambda _cls, **_kwargs: runtime),
    )

    bundle = bind_offline_score_participants(
        _durable_bundle(tmp_path / f"api-refusal-{case.lower()}.sqlite3")
    )
    try:
        app = create_app(
            persistence=bundle,
            external_provider_validation=SimpleNamespace(
                mode=SimpleNamespace(value="live"),
                ok=True,
                errors=(),
            ),
        )
    finally:
        bundle.engine.close()

    assert client.calls == []
    assert artifact_calls == []
    assert app.state.scoring_bindings == {}
    forecastops = app.state.production_model_capabilities["forecastops"]
    assert forecastops["available"] is False
    assert forecastops["reasonCode"] == expected_refusal
    assert expected_refusal in (app.state.production_model_error or "")


def test_worker_entrypoints_refuse_v2_receipt_without_touching_mlflow(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from dataclasses import replace as dc_replace
    from datetime import timedelta

    from apps.worker.oday_worker.handlers import handle_forecast
    from models.shared_ml.production_runtime import (
        MlflowProductionModelRuntime,
        ProductionModelApprovalError,
    )
    from modules.forecastops import default_forecast_alert_policy
    from modules.forecastops.domain.forecasting import ForecastSeries, StoreDayObservation
    from modules.forecastops.model_contract import (
        FORECASTOPS_LATEST_OBSERVATION_LAG_DAYS,
        FORECASTOPS_MIN_HISTORY_DAYS,
    )
    from modules.heatzone.domain import HEATZONE_FEATURE_VERSION
    from modules.heatzone.workers.scoring_worker import run_heatzone_batch_score
    from shared.governance import InMemoryDecisionPolicyRepository
    from shared.infrastructure.persistence.factory import _durable_bundle
    from shared.jobs.queue import JobRecord

    loaded, expected_refusal = _v2_refusal_case("UNKNOWN", tmp_path)
    monkeypatch.setattr(production_contracts, "MODEL_READY_RECEIPT", loaded)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")

    client = _SpyMlflowClient()
    artifact_calls: list[tuple[str, str]] = []
    runtime = MlflowProductionModelRuntime(
        tracking_uri="https://mlflow.local.invalid",
        client=client,
        artifact_loader=lambda uri, tracking: artifact_calls.append((uri, tracking)) or b"",
    )
    monkeypatch.setattr(
        MlflowProductionModelRuntime,
        "from_environment",
        classmethod(lambda _cls, **_kwargs: runtime),
    )

    origin = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
    end_date = origin.date() - timedelta(days=FORECASTOPS_LATEST_OBSERVATION_LAG_DAYS)
    start_date = end_date - timedelta(days=FORECASTOPS_MIN_HISTORY_DAYS - 1)
    observations = tuple(
        StoreDayObservation(
            store_id="store-1",
            business_date=start_date + timedelta(days=idx),
            actual_revenue=100_000.0 + idx * 100.0,
            machine_cycles=20 + idx,
            data_quality_score=0.95,
            source_snapshot_ids=(f"snap-{idx:02d}",),
        )
        for idx in range(FORECASTOPS_MIN_HISTORY_DAYS)
    )
    series = ForecastSeries(tenant_id="tenant-1", store_id="store-1", observations=observations)

    bundle = _durable_bundle(tmp_path / "forecast-worker.sqlite3")
    bundle = dc_replace(
        bundle,
        forecastops_policy_repository=InMemoryDecisionPolicyRepository(
            [default_forecast_alert_policy("tenant-1")]
        ),
    )
    bundle.forecastops_repository.save_series(series)
    job = JobRecord(
        job_type="forecast",
        payload={
            "tenant_id": "tenant-1",
            "store_id": "store-1",
            "prediction_origin_time": origin.isoformat(),
        },
        correlation_id="corr-receipt-refusal",
    )
    try:
        with pytest.raises(ProductionModelApprovalError) as forecast_exc:
            handle_forecast(job, bundle)
    finally:
        bundle.engine.close()
    assert forecast_exc.value.code == expected_refusal

    with pytest.raises(ProductionModelApprovalError) as heatzone_exc:
        run_heatzone_batch_score(
            features=[
                {
                    "h3_index": "h3-live-001",
                    "tenant_id": "tenant-1",
                    "h3_resolution": 9,
                    "cell_latitude": 25.033,
                    "cell_longitude": 121.565,
                    "average_geocode_confidence": 0.98,
                    "prior_opened_store_count": 1,
                    "prior_28d_cell_net_revenue": 80_000.0,
                    "prior_90d_cell_net_revenue": 250_000.0,
                    "prior_28d_transaction_count": 12,
                    "prior_90d_transaction_count": 40,
                    "prior_90d_transaction_days": 24,
                    "poi_count": 4,
                    "source_snapshot_ids": ["poi-live"],
                    "feature_snapshot_time": origin.isoformat(),
                    "view_version": HEATZONE_FEATURE_VERSION,
                }
            ],
            model_runtime=runtime,
            require_production_model=True,
        )
    assert heatzone_exc.value.code == receipt_release_refusal(loaded, "heatzone")
    assert client.calls == []
    assert artifact_calls == []


# --- P2: PARTIAL capabilities still validate every known fact -----------------


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "installer_sha256": None,
            "quality_measured_row_count": None,
            "temporal_min": None,
            "temporal_max": None,
        },
        {
            "total_row_count": None,
            "temporal_min": "2025-01-01",
            "temporal_max": None,
        },
        {
            "total_row_count": None,
            "temporal_min": None,
            "temporal_max": "2025-06-30",
        },
        {
            "installer_sha256": None,
            "observed_count": 0,
            "eligible_count": 0,
            "total_row_count": 0,
            "quality_measured_row_count": 0,
            "source_snapshot_count": 0,
            "source_snapshot_sha256": None,
            "temporal_min": None,
            "temporal_max": None,
        },
        {
            "total_row_count": None,
            "ineligible_row_count": None,
            "unknown_eligibility_row_count": None,
            "eligible_unlabeled_row_count": None,
            "quality_measured_row_count": None,
            "temporal_min": None,
            "temporal_max": None,
        },
    ],
    ids=[
        "missing-installer-and-null-period",
        "only-temporal-min-known",
        "only-temporal-max-known",
        "zero-row-partial-missing-installer",
        "all-optional-counts-unknown",
    ],
)
def test_partial_capability_accepts_unknown_nulls_when_known_facts_agree(
    overrides: dict[str, Any], tmp_path: Any
) -> None:
    receipt = _receipt(200)
    item = receipt["capabilities"]["sitescore"]
    item["measurement_status"] = "PARTIAL"
    item.update(overrides)
    loaded = _resigned(receipt, tmp_path / "partial-valid.json")
    assert loaded["capabilities"]["sitescore"]["measurement_status"] == "PARTIAL"
    assert receipt_release_refusal(loaded, "sitescore") == "MODEL_READY_MEASUREMENT_PARTIAL"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"installer_sha256": None, "temporal_min": 123, "temporal_max": None}, "data period"),
        (
            {"installer_sha256": None, "temporal_min": None, "temporal_max": "not-a-date"},
            "data period",
        ),
        (
            {
                "installer_sha256": None,
                "temporal_min": "2025-01-01T00:00:00",
                "temporal_max": None,
            },
            "data period",
        ),
        (
            {
                "installer_sha256": None,
                "temporal_min": "2025-07-01",
                "temporal_max": "2025-06-30",
            },
            "reversed",
        ),
        (
            {
                "installer_sha256": None,
                "temporal_min": "2026-01-02",
                "temporal_max": None,
            },
            "starts after observed_at",
        ),
        (
            {
                "installer_sha256": None,
                "temporal_min": None,
                "temporal_max": "2026-01-01T00:00:01Z",
            },
            "ends after observed_at",
        ),
        (
            {
                "installer_sha256": None,
                "observed_count": 0,
                "eligible_count": 0,
                "total_row_count": 0,
                "quality_measured_row_count": 0,
                "source_snapshot_count": 0,
                "source_snapshot_sha256": None,
                "temporal_min": "2025-01-01",
                "temporal_max": None,
            },
            "data period without rows",
        ),
        (
            {
                "installer_sha256": None,
                "observed_count": 0,
                "eligible_count": 0,
                "total_row_count": 0,
                "quality_measured_row_count": 0,
                "source_snapshot_count": 0,
                "source_snapshot_sha256": None,
                "temporal_min": None,
                "temporal_max": "2025-01-01",
            },
            "data period without rows",
        ),
        (
            {
                "eligible_unlabeled_row_count": None,
                "observed_count": 201,
                "eligible_count": 200,
            },
            "contradict",
        ),
        (
            {
                "installer_sha256": None,
                "eligible_unlabeled_row_count": 1,
            },
            "contradict",
        ),
        (
            {
                "installer_sha256": None,
                "total_row_count": 201,
            },
            "contradict",
        ),
        (
            {
                "unknown_eligibility_row_count": None,
                "ineligible_row_count": 1,
                "total_row_count": 200,
            },
            "contradict",
        ),
        (
            {
                "ineligible_row_count": None,
                "unknown_eligibility_row_count": 1,
                "total_row_count": 200,
            },
            "contradict",
        ),
        (
            {
                "installer_sha256": None,
                "quality_measured_row_count": 201,
            },
            "contradict",
        ),
        (
            {
                "installer_sha256": None,
                "quality_measured_row_count": 0,
                "blocked_reason": None,
            },
            "blocked_reason",
        ),
        (
            {
                "installer_sha256": None,
                "quality_measured_row_count": 200,
                "blocked_reason": "MODEL_READY_QUALITY_UNMEASURED",
            },
            "blocked_reason",
        ),
        (
            {
                "quality_measured_row_count": None,
                "blocked_reason": "MODEL_READY_QUALITY_UNMEASURED",
            },
            "blocked_reason",
        ),
        (
            {
                "installer_sha256": None,
                "source_snapshot_count": 0,
                "source_snapshot_sha256": "d" * 64,
            },
            "source snapshot digest",
        ),
        (
            {
                "installer_sha256": None,
                "source_snapshot_count": 1,
                "source_snapshot_sha256": None,
            },
            "source snapshot digest",
        ),
        (
            {
                "installer_sha256": None,
                "observed_count": 0,
                "eligible_count": 0,
                "total_row_count": 0,
                "quality_measured_row_count": 0,
                "source_snapshot_count": 0,
                "source_snapshot_sha256": "d" * 64,
                "temporal_min": None,
                "temporal_max": None,
            },
            "source snapshot digest",
        ),
    ],
)
def test_partial_capability_rejects_invalid_or_contradictory_known_facts(
    overrides: dict[str, Any], message: str, tmp_path: Any
) -> None:
    receipt = _receipt(200)
    item = receipt["capabilities"]["sitescore"]
    item["measurement_status"] = "PARTIAL"
    item.update(overrides)
    with pytest.raises(ModelReadyReceiptError, match=message):
        _resigned(receipt, tmp_path / "partial-invalid.json")


# --- Per-field preservation and immutable, atomic publication -----------------


@pytest.mark.parametrize("source_count", [1, 0, None])
@pytest.mark.parametrize("other_missing", [None, "quality_measured_row_count"])
def test_partial_preserves_each_available_source_fact(source_count, other_missing, tmp_path) -> None:
    changes = {
        "source_snapshot_count": source_count,
        "source_snapshot_sha256": "d" * 64 if source_count != 0 else None,
    }
    if other_missing:
        changes[other_missing] = None
    receipt = _receipt(200, **changes)
    item = receipt["capabilities"]["sitescore"]
    assert item["source_snapshot_count"] == source_count
    assert item["measurement_status"] == (
        "PARTIAL" if source_count is None or other_missing else "COMPLETE"
    )
    path = tmp_path / "receipt.json"
    write_receipt(receipt, path)
    assert load_model_ready_receipt(path) == receipt
    item["source_snapshot_count"] = 2
    with pytest.raises(ModelReadyReceiptError, match="integrity hash mismatch"):
        model_ready_receipt.validate_model_ready_receipt(receipt)


@pytest.mark.parametrize("missing", ["omitted", "null"])
def test_storage_unknown_statistics_never_become_measured_zero(missing, monkeypatch) -> None:
    class Client:
        def query_one(self, sql, params=()):
            if "to_regclass" in sql:
                return {"relation": params[0]}
            return {
                "view_version": SITESCORE.expected_view_version,
                "contract_state": "ACTIVE", "training_enabled": True,
                "installer_sha256": "a" * 64,
            }

        def query(self, sql, params=()):
            return [
                {"column_name": name}
                for name in (*SITESCORE.required_columns, "exclusion_reason")
            ]

    source = PostgresModelReadySource(Client())
    monkeypatch.setattr(source, "_run_bounded", lambda spec, call: call())
    stats = {"eligible_count": 0, "labeled_count": 0}
    if missing == "null":
        stats.update(dict.fromkeys([
            "train_count", "validation_count", "test_count", "tenant_count",
            "source_snapshot_count", "total_count", "ineligible_count",
            "unknown_eligibility_count", "eligible_unlabeled_count", "quality_measured_count",
            "exclusion_reason_counts",
        ]))
    monkeypatch.setattr(source, "_query_inventory_stats", lambda *args, **kwargs: stats)
    inventory = source.inventory(SITESCORE)
    assert inventory.measurement_status == "PARTIAL"
    for name in (
        "train_row_count", "validation_row_count", "test_row_count", "tenant_count",
        "source_snapshot_count", *UNMEASURED, "exclusion_reason_counts",
    ):
        assert inventory.to_dict()[name] is None

    # A measured zero from the very same parser must not be lost either.
    stats.update(dict.fromkeys([
        "source_snapshot_count", "total_count", "ineligible_count",
        "unknown_eligibility_count", "eligible_unlabeled_count", "quality_measured_count",
    ], 0))
    inventory = source.inventory(SITESCORE)
    assert inventory.measurement_status == "COMPLETE"
    assert inventory.source_snapshot_count == 0
    # Unread reasons neither look like "none" nor change what was measured.
    assert inventory.to_dict()["exclusion_reason_counts"] is None
    stats["exclusion_reason_counts"] = "{}"
    counted = source.inventory(SITESCORE)
    assert counted.to_dict()["exclusion_reason_counts"] == {}
    assert replace(counted, exclusion_reason_counts=None) == inventory


def test_exclusion_reasons_do_not_enter_the_receipt() -> None:
    changes = {"total_row_count": 203, "ineligible_row_count": 3}
    assert _receipt(200, **changes) == _receipt(
        200, **changes, exclusion_reason_counts=(("LABEL_NOT_MATURE", 3),)
    )


def _write_in_child(target: Path, receipt: dict[str, Any], *, umask: int, setup: str = "") -> int:
    """Run the real writer in its own process, so that umask is never shared."""
    program = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from product_ops.modeling.model_ready_receipt import write_receipt\n"
        "umask = int(sys.argv[2])\n"
        "os.umask(umask)\n"
        f"{setup}\n"
        "write_receipt(json.load(sys.stdin), Path(sys.argv[1]))\n"
        "assert os.umask(umask) == umask, 'the writer changed the process umask'\n"
    )
    return subprocess.run(
        [sys.executable, "-c", program, str(target), str(umask)],
        input=json.dumps(receipt), text=True, cwd=Path(__file__).resolve().parents[2],
        timeout=120, check=False,
    ).returncode


@pytest.mark.parametrize(
    ("umask", "mode"), [(0o022, 0o644), (0o027, 0o640), (0o077, 0o600)], ids=["022", "027", "077"]
)
def test_published_receipt_has_the_permissions_the_umask_allows(
    umask, mode, receipt_name, tmp_path
) -> None:
    target = tmp_path / receipt_name
    receipt = _receipt(200)
    assert _write_in_child(target, receipt, umask=umask) == 0
    assert stat.S_IMODE(target.stat().st_mode) == mode
    assert load_model_ready_receipt(target) == receipt
    assert list(tmp_path.iterdir()) == [target]
    # An identical publication under another umask keeps the published file as it is.
    published = target.stat()
    assert _write_in_child(target, receipt, umask=0) == 0
    after = target.stat()
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (
        published.st_ino, published.st_mode, published.st_mtime_ns,
    )


def test_killed_writer_publishes_nothing_and_does_not_block_a_retry(
    receipt_name, tmp_path
) -> None:
    target = tmp_path / receipt_name
    receipt = _receipt()
    # No cleanup runs in a killed process: its private file stays, never the target.
    killed = "os.link = lambda *args: os._exit(9)"
    assert _write_in_child(target, receipt, umask=0o022, setup=killed) == 9
    (orphan,) = tmp_path.iterdir()
    assert orphan != target
    left_behind = orphan.read_bytes()
    write_receipt(receipt, target)
    assert load_model_ready_receipt(target) == receipt
    # The retry removes only what it created itself.
    assert orphan.read_bytes() == left_behind
    assert set(tmp_path.iterdir()) == {orphan, target}


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("failure", ["write", "fsync", "publish"])
def test_receipt_publication_failure_is_clean_and_retryable(
    failure, error, receipt_name, tmp_path, monkeypatch
) -> None:
    from product_ops.modeling import model_ready_receipt as generator

    target = tmp_path / receipt_name
    foreign = tmp_path / ".receipt-another-writer.tmp"
    foreign.write_text("another writer's private file", encoding="utf-8")
    receipt = _receipt()
    reached = []

    def fail(*args, **kwargs):
        reached.append(failure)
        raise error(f"interrupted {failure}")

    with monkeypatch.context() as patch:
        if failure == "write":
            original = Path.open

            def interrupted_open(self, mode="r", *args, **kwargs):
                stream = original(self, mode, *args, **kwargs)
                if mode == "x":
                    write = stream.write

                    def partial(text):
                        write(text[:40])
                        stream.flush()
                        fail()

                    stream.write = partial
                return stream

            patch.setattr(Path, "open", interrupted_open)
        else:
            patch.setattr(generator.os, "fsync" if failure == "fsync" else "link", fail)
        with pytest.raises(error, match="interrupted"):
            write_receipt(receipt, target)
    assert reached == [failure]
    assert list(tmp_path.iterdir()) == [foreign]
    write_receipt(receipt, target)
    assert load_model_ready_receipt(target) == receipt
    assert set(tmp_path.iterdir()) == {foreign, target}
    assert foreign.read_text(encoding="utf-8") == "another writer's private file"


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_private_file_is_created_exclusively(kind, tmp_path, monkeypatch) -> None:
    from product_ops.modeling import model_ready_receipt as generator

    monkeypatch.setattr(generator.secrets, "token_hex", lambda size: "occupied")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("not ours", encoding="utf-8")
    occupied = tmp_path / ".receipt-occupied.tmp"
    if kind == "file":
        occupied.write_text("not ours", encoding="utf-8")
    else:
        occupied.symlink_to(elsewhere)
    with pytest.raises(FileExistsError):
        write_receipt(_receipt(), tmp_path / "receipt.json")
    assert occupied.is_symlink() is (kind == "symlink")
    assert occupied.read_text(encoding="utf-8") == elsewhere.read_text(encoding="utf-8") == "not ours"
    assert set(tmp_path.iterdir()) == {elsewhere, occupied}


@pytest.mark.parametrize("overtaken", [False, True], ids=["new", "v1-arrives-meanwhile"])
def test_readers_never_see_an_incomplete_receipt(
    overtaken, receipt_name, tmp_path, monkeypatch
) -> None:
    target = tmp_path / receipt_name
    historical = RECEIPT_PATH.read_bytes()
    receipt = _receipt()
    written, release = Event(), Event()
    original = os.fsync

    def pause_before_publication(fd):
        original(fd)
        written.set()
        assert release.wait(10), "test did not release writer"

    monkeypatch.setattr(os, "fsync", pause_before_publication)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(write_receipt, receipt, target)
        try:
            assert written.wait(10), "writer did not complete private file"
            assert not target.exists()
            if overtaken:
                # Past the writer's first look: only the link itself can refuse now.
                target.write_bytes(historical)
        finally:
            release.set()
        if overtaken:
            with pytest.raises(FileExistsError, match="different immutable"):
                future.result(timeout=10)
        else:
            future.result(timeout=10)
            assert load_model_ready_receipt(target) == receipt
    if overtaken:
        assert target.read_bytes() == historical
        assert load_model_ready_receipt(target)["schema_version"] == 1
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("different", [False, True], ids=["identical", "different"])
def test_concurrent_receipt_publishers_are_idempotent_or_refused(
    different, receipt_name, tmp_path, monkeypatch
) -> None:
    target = tmp_path / receipt_name
    receipts = [_receipt(), _receipt(installer_sha256="b" * 64) if different else _receipt()]
    barrier = Barrier(2)
    original = os.link

    def simultaneous_publish(source, destination):
        barrier.wait(timeout=10)
        original(source, destination)

    monkeypatch.setattr(os, "link", simultaneous_publish)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write_receipt, item, target) for item in receipts]
        errors = []
        for future in futures:
            try:
                future.result(timeout=10)
            except FileExistsError as exc:
                errors.append(exc)
    assert len(errors) == int(different)
    assert load_model_ready_receipt(target) in receipts
    assert list(tmp_path.iterdir()) == [target]


def test_name_the_file_system_refuses_leaves_nothing_behind(tmp_path) -> None:
    assert {len(os.fsencode(name)) for name in _NAMES.values()} == {12, 220, 255}
    assert os.pathconf(tmp_path, "PC_NAME_MAX") == 255
    for name in ("r" * 251 + ".json", "收" * 84 + ".json"):
        with pytest.raises(OSError) as refused:
            write_receipt(_receipt(), tmp_path / name)
        assert refused.value.errno == errno.ENAMETOOLONG
        assert list(tmp_path.iterdir()) == []
