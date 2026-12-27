"""Origin, installation and measurement state of version 2 model-ready receipts.

Every row here is SIMULATED. The PostgreSQL cases use the isolated PG16 fixture and
the real path: CLI, engine, inventory, receipt file, loader, capability registry.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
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


def test_historical_receipt_keeps_its_contract_and_its_bytes(monkeypatch) -> None:
    before = RECEIPT_PATH.read_bytes()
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

    with pytest.raises(FileExistsError, match="different immutable"):
        write_receipt(_receipt(), RECEIPT_PATH)
    assert RECEIPT_PATH.read_bytes() == before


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
    path = tmp_path / "receipt.json"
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
