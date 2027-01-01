from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from dataclasses import field as dc_field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

# Capture outer telemetry flags and disable MLflow telemetry BEFORE importing
# modules that transitively import mlflow (e.g. LearningHubService via
# mlflow_cloud_run_auth.py). Must stay ahead of third-party/repo imports.
_PRE_IMPORT_MLFLOW_DISABLE_TELEMETRY = os.environ.get("MLFLOW_DISABLE_TELEMETRY")
_PRE_IMPORT_DO_NOT_TRACK = os.environ.get("DO_NOT_TRACK")
_MLFLOW_PRELOADED_BEFORE_MODULE = "mlflow" in sys.modules
from tests.conftest import disable_mlflow_telemetry_for_tests

disable_mlflow_telemetry_for_tests()

import pytest
from fastapi.testclient import TestClient

from apps.api.app.routes.sitescore import create_sitescore_router
from apps.api.oday_api.security import dependencies as security_dependencies
from apps.api.oday_api.security.dependencies import operator_permission_decision
from delivery_toolchain.e2e.live_business_journeys import (
    EVIDENCE_LIVE,
    EVIDENCE_SIMULATED,
    JOURNEYS_BY_ID,
    Credential,
    JourneyResult,
    JourneyRunner,
    ReleaseBinding,
    journey_scope,
    parse_scope,
    run_journeys,
)
from delivery_toolchain.e2e.live_business_journeys import (
    verify_receipt as verify_journey_receipt,
)
from models.model_ready.contracts import (
    MODEL_SPECS,
    DataBounds,
    ModelTrainingConfigurationError,
    require_approval_document,
)
from models.model_ready.storage import (
    GcsArtifactStore,
    ModelReadyDataError,
    PostgresModelReadySource,
)
from models.shared_ml import (
    ModelAlias,
    model_ready_receipt,
    production_contracts,
)
from models.shared_ml.artifact_store import LocalModelArtifactStore
from models.shared_ml.model_ready_receipt import (
    HISTORICAL_SCHEMA_VERSION,
    RECEIPT_SCHEMA_VERSION,
    ModelReadyReceiptError,
    compute_receipt_sha256,
    load_model_ready_receipt,
    receipt_release_refusal,
)
from modules.learninghub import InMemoryLearningHubRepository, LearningHubService
from modules.learninghub.runtime import LearningHubRuntimeConfigurationError
from modules.opsboard.application.network_review_submission import NetworkReviewSubmissionOwner
from modules.opsboard.application.network_reviews import NetworkReviewRoleError
from modules.opsboard.audit.application.evidence_general_factory import (
    GeneralSiteScoreExportFactory,
)
from modules.opsboard.audit.application.evidence_general_preview import (
    GeneralSiteScoreEvidencePreview,
)
from modules.opsboard.audit.application.evidence_general_read import ledger_observer_coverage
from modules.opsboard.audit.application.sitescore_evidence import SiteScoreEvidenceDenied
from product_ops.modeling.install_views import MODEL_READY_SQL_PATH
from product_ops.modeling.model_ready_receipt import build_receipt, write_receipt
from product_ops.modeling.release import BoundedModelTrainingRelease
from product_ops.modeling.storage import ModelReadyInventory
from shared.auth import (
    Action,
    DataClassification,
    Principal,
    ResourceDescriptor,
    Role,
    Scope,
    rbac_allows,
)
from shared.governance import default_model_performance_drift_policy
from tests import conftest as root_conftest
from tests.integration import test_model_training_release as release_regression
from tests.integration._model_publish_flag_fixture import enable_model_publish
from tests.integration._operation_flag_fixtures import SITE_GO_FLAG, enable_operation_flag
from tests.integration.test_model_training_release import FakeGcsTransport
from tests.integration.test_operator_canonical_wiring import CanonicalHarness, _seed_candidate
from tests.unit.test_network_canonical_review_projection import report as _sitescore_report

SITESCORE = MODEL_SPECS["sitescore"]
_SIMULATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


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


@pytest.mark.parametrize("schema_version", [1, 2])
def test_tampered_or_auto_seeded_receipt_fails_closed(schema_version, tmp_path) -> None:
    receipt = _historical_receipt() if schema_version == 1 else _simulated_receipt()
    assert receipt["schema_version"] == schema_version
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


def _simulated_receipt(
    count: int = 200,
    source=None,
    *,
    observed_at: datetime = _SIMULATED_AT,
) -> dict:
    return build_receipt(
        source or _sitescore_source(count),
        inventory_version="SIMULATED-sitescore-activation-boundary",
        observed_at=observed_at,
        simulated=True,
    )


def _historical_receipt() -> dict:
    """An in-memory copy of the tracked version 1 receipt, the only genuine one.

    The writer emits version 2, so its output never stands in for version 1.
    """
    receipt = load_model_ready_receipt()
    assert receipt["schema_version"] == HISTORICAL_SCHEMA_VERSION == 1
    return receipt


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
    # The release rule reads this empty repository. There is no other service and
    # no artifact store: anything that reaches them fails loudly.
    return BoundedModelTrainingRelease(
        source=source,
        service=SimpleNamespace(repository=InMemoryLearningHubRepository()),
        artifact_store=None,
        git_sha="a" * 40,
        actor="requester",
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
    # The view's statistics measure quality on labeled rows only.
    source = _sitescore_source(200, labeled_row_count=199, quality_measured_row_count=199)
    capability = _simulated_receipt(source=source)["capabilities"]["sitescore"]
    assert (capability["eligible_count"], capability["observed_count"]) == (200, 199)
    contradictory = _sitescore_source(200, labeled_row_count=199)
    with pytest.raises(ModelReadyReceiptError, match="contradict each other"):
        _simulated_receipt(source=contradictory)


@pytest.mark.parametrize("count", [199, 200, 10_000])
def test_receipt_count_never_enables_sitescore(count, tmp_path, monkeypatch) -> None:
    """The count is one condition; lifting the disablement stays a reviewed change.

    The loader accepts this receipt: neither its age nor its SIMULATED origin
    is judged there. Both must stay visible in the evidence.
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
    assert evidence["receiptEvidence"]["sourceOrigin"] == "SIMULATED"
    assert evidence["receiptEvidence"]["releaseRefusal"]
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
        pytest.param({}, None, id="complete-but-production-blocked"),
    ],
)
def test_200_simulated_labels_do_not_replace_release_approval(changes, message) -> None:
    release = _release(_sitescore_source(200))
    assert release.inventory(SITESCORE)["trainable"] is True
    approval = {} if changes is None else _release_approval(**changes)
    if message:
        with pytest.raises(ModelTrainingConfigurationError, match=message):
            require_approval_document(
                approval, model_name=SITESCORE.model_name, version="sim-1", requested_by="requester"
            )
    else:
        assert require_approval_document(
            approval, model_name=SITESCORE.model_name, version="sim-1", requested_by="requester"
        )["decision"] == "approved"
    # Current canonical SiteScore gate precedes even ordinary approval checks.
    # Keep their validation above on the existing owner, never enable the spec.
    assert SITESCORE.production_release_enabled is False
    with pytest.raises(ModelTrainingConfigurationError, match=SITESCORE.production_block_reason):
        release.promote(
            spec=SITESCORE, version="sim-1", approval_payload=approval, rollback_target=None
        )


def _simulated_sitescore_rows(count: int = 200) -> list[dict[str, object]]:
    """Stationary synthetic rows matching model_ready.candidate_site_view."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for i in range(count):
        opened = start + timedelta(days=i)
        fmt = "flagship" if i % 2 == 0 else "express"
        bucket_idx = i % 10
        prior = 400_000.0 + bucket_idx * 30_000.0 + (80_000.0 if fmt == "flagship" else 0.0)
        noise = ((i % 5) - 2) * 5_000.0
        rows.append(
            {
                "view_name": "candidate_site_view",
                "view_version": SITESCORE.expected_view_version,
                "entity_id": f"sim-site-{i:04d}",
                "tenant_id": "SIMULATED-tenant",
                "store_id": f"sim-site-{i:04d}",
                "h3_index": "894ba06299fffff",
                "target_format_code": fmt,
                "opened_on": opened.date(),
                "feature_snapshot_time": opened - timedelta(days=1),
                "prediction_origin_time": opened,
                "label_maturity_time": opened + timedelta(days=90),
                "source_snapshot_ids": [f"sim-snap-{i:04d}"],
                "data_quality_score": 1.0,
                "confidence": 0.95,
                "is_training_eligible": True,
                "latitude": 25.033,
                "longitude": 121.565,
                "geocode_confidence": 0.95,
                "prior_90d_cell_net_revenue": prior,
                "prior_90d_cell_transaction_count": 1000 + bucket_idx * 50,
                "prior_90d_cell_store_count": 3,
                "realized_90d_net_revenue": prior * 1.05 + noise,
            }
        )
    return rows


class _SharedSiteScoreSource:
    """Delegate SiteScore inventory/load to one PostgresModelReadySource."""

    def __init__(
        self, sitescore_source: PostgresModelReadySource, *, observed_at: datetime
    ) -> None:
        self._sitescore_source = sitescore_source
        self._observed_at = observed_at
        self._other = _InventorySource()

    def inventory(self, spec):
        if spec.key == "sitescore":
            return self._sitescore_source.inventory(spec)
        return self._other.inventory(spec)

    def load(self, spec, bounds):
        assert spec.key == "sitescore"
        # Test-only binding: production load/CLI still uses its execution clock.
        return replace(self._sitescore_source.load(spec, bounds), as_of_time=self._observed_at)


class _TemporalSiteScoreQueryClient:
    """In-memory stand-in enforcing maturity cutoff and half-open SQL bounds."""

    def __init__(
        self,
        *,
        columns: tuple[str, ...],
        rows: list[dict[str, object]],
        observed_at: datetime,
        contract_version: str = SITESCORE.expected_view_version,
        installer_sha256: str = "b" * 64,
    ) -> None:
        self.columns = columns
        self.rows = rows
        self.observed_at = observed_at
        self.contract_version = contract_version
        self.installer_sha256 = installer_sha256
        self.select_calls: list[tuple[str, tuple[object, ...]]] = []

    @staticmethod
    def _opened_utc(value: object) -> datetime:
        if isinstance(value, datetime):
            return value
        return datetime(value.year, value.month, value.day, tzinfo=UTC)

    def _is_eligible(self, row: dict[str, object]) -> bool:
        return (
            row.get("view_name") == "candidate_site_view"
            and row.get("view_version") == self.contract_version
            and row.get("is_training_eligible") is True
            and row["label_maturity_time"] <= self.observed_at
        )

    def query_one(self, sql: str, params: tuple[object, ...] = ()) -> dict[str, object] | None:
        if "FROM pg_settings" in sql:
            return None  # Not PostgreSQL: there is no statement_timeout to bound.
        if "to_regclass" in sql:
            return {"relation": params[0]}
        if "FROM model_ready.view_contracts" in sql:
            return {
                "view_version": self.contract_version,
                "contract_state": "ACTIVE",
                "training_enabled": True,
                "blocked_reason": None,
                "installer_sha256": self.installer_sha256,
            }
        eligible_rows = [r for r in self.rows if self._is_eligible(r)]
        labeled_rows = [
            r for r in eligible_rows if r.get("realized_90d_net_revenue") is not None
        ]
        quality_rows = [
            r
            for r in labeled_rows
            if r.get("data_quality_score") is not None and r.get("confidence") is not None
        ]
        source_ids = sorted({key for r in labeled_rows for key in r["source_snapshot_ids"]})
        temporal_min = (
            min(r["opened_on"] for r in labeled_rows).isoformat() if labeled_rows else None
        )
        temporal_max = (
            max(r["opened_on"] for r in labeled_rows).isoformat() if labeled_rows else None
        )
        return {
            "total_count": len(self.rows),
            "eligible_count": len(eligible_rows),
            "ineligible_count": len(self.rows) - len(eligible_rows),
            "unknown_eligibility_count": 0,
            "eligible_unlabeled_count": len(eligible_rows) - len(labeled_rows),
            "labeled_count": len(labeled_rows),
            "quality_measured_count": len(quality_rows),
            "source_snapshot_count": len(source_ids),
            "source_snapshot_sha256": (
                hashlib.sha256(
                    ",".join(json.dumps(value) for value in source_ids).encode()
                ).hexdigest()
                if source_ids
                else None
            ),
            "temporal_min": temporal_min,
            "temporal_max": temporal_max,
        }

    def query(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, object]]:
        if "information_schema.columns" in sql:
            return [{"column_name": name} for name in self.columns]
        # Check the actual production SELECT, not just our own row-filter logic.
        assert " ".join(sql.split()) == (
            f"SELECT {', '.join(SITESCORE.required_columns)} "
            "FROM model_ready.candidate_site_view "
            "WHERE is_training_eligible = true "
            "AND realized_90d_net_revenue IS NOT NULL "
            "AND opened_on >= ? AND opened_on < ? "
            "ORDER BY opened_on, entity_id LIMIT ?"
        ), sql
        self.select_calls.append((sql, params))
        bounds_start, bounds_end, limit = params
        matched = [
            r
            for r in self.rows
            if self._is_eligible(r)
            and r.get("realized_90d_net_revenue") is not None
            and bounds_start <= self._opened_utc(r["opened_on"]) < bounds_end
        ]
        matched.sort(key=lambda r: (r["opened_on"], str(r["entity_id"])))
        return matched[: int(limit)]


@pytest.mark.parametrize(
    ("start_day", "end_day", "max_rows", "expected_indices"),
    [
        (1, 20, 1000, range(200)),
        (1, 19, 1000, range(199)),
        (2, 20, 1000, range(1, 200)),
        (2, 20, 7, range(1, 8)),
    ],
)
def test_sitescore_load_select_and_actual_bound_parameters(
    start_day, end_day, max_rows, expected_indices
) -> None:
    rows = _simulated_sitescore_rows(205)
    # Distinct ineligible / NULL-label rows inside the interval must not load.
    rows += [
        dict(rows[10], entity_id="ineligible", is_training_eligible=False),
        dict(rows[11], entity_id="unlabeled", realized_90d_net_revenue=None),
    ]
    observed_at = datetime(2026, 10, 17, tzinfo=UTC)
    client = _TemporalSiteScoreQueryClient(
        columns=SITESCORE.required_columns, rows=list(reversed(rows)), observed_at=observed_at
    )
    bounds = DataBounds(
        datetime(2026, 1, start_day, tzinfo=UTC),
        datetime(2026, 7, end_day, tzinfo=UTC),
        max_rows,
    )
    loaded = PostgresModelReadySource(client).load(SITESCORE, bounds)
    assert len(client.select_calls) == 1
    assert client.select_calls[0][1] == (bounds.start, bounds.end, max_rows)
    assert loaded.bounds == bounds
    assert [row["entity_id"] for row in loaded.rows] == [
        f"sim-site-{i:04d}" for i in expected_indices
    ]
    assert all(row["label_maturity_time"] <= observed_at for row in loaded.rows)


_PG16_COLUMN_TYPES = {
    "opened_on": "date",
    "feature_snapshot_time": "timestamptz",
    "prediction_origin_time": "timestamptz",
    "label_maturity_time": "timestamptz",
    "source_snapshot_ids": "text[]",
    "is_training_eligible": "boolean",
    "prior_90d_cell_transaction_count": "bigint",
    "prior_90d_cell_store_count": "bigint",
    **dict.fromkeys(
        (
            "data_quality_score", "confidence", "latitude", "longitude", "geocode_confidence",
            "prior_90d_cell_net_revenue", "realized_90d_net_revenue",
        ),
        "double precision",
    ),
}


def _install_simulated_candidate_site_view(connection, rows, *, observed_at) -> None:
    """Synthetic rows behind the contract's relation; eligibility follows the cutoff."""
    names = SITESCORE.required_columns
    columns = ", ".join(f"{name} {_PG16_COLUMN_TYPES.get(name, 'text')}" for name in names)
    connection.execute(
        "CREATE SCHEMA model_ready; "
        "CREATE TABLE model_ready.view_contracts (relation_name text, view_version text, "
        "contract_state text, training_enabled boolean, blocked_reason text, installer_sha256 text); "
        f"CREATE TABLE model_ready.simulated_sites ({columns}); "
        f"CREATE VIEW {SITESCORE.relation} AS SELECT * FROM model_ready.simulated_sites"
    )
    connection.execute(
        "INSERT INTO model_ready.view_contracts VALUES (%s, %s, 'ACTIVE', TRUE, NULL, %s)",
        (SITESCORE.relation, SITESCORE.expected_view_version, "b" * 64),
    )
    with connection.cursor() as cursor:
        cursor.executemany(
            f"INSERT INTO model_ready.simulated_sites VALUES ({', '.join(['%s'] * len(names))})",
            [
                [
                    row["label_maturity_time"] <= observed_at
                    if name == "is_training_eligible" else row[name]
                    for name in names
                ]
                for row in rows
            ],
        )


@pytest.mark.parametrize(
    ("cutoff_day", "taipei_indices"),
    [(17, range(1, 200)), (18, range(1, 201))],
    ids=["taipei-falls-to-199", "both-200-but-different-stores"],
)
def test_pg16_session_time_zone_changes_the_selected_first_and_last_day(
    isolated_intake_blank_db, cutoff_day, taipei_indices
) -> None:
    """The same rows, bounds and production client select other stores in another session zone.

    ``opened_on`` is a DATE, so PostgreSQL resolves it to midnight in the session
    zone before comparing it with the timestamptz bounds. Neither the inventory,
    the receipt nor ``query_sha256`` shows which zone was in force.
    """
    from product_ops.modeling.release import (
        _content_snapshot_id,
        _snapshot_payload,
        prepare_model_rows,
    )
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    observed_at = datetime(2026, 10, cutoff_day, tzinfo=UTC)
    bounds = DataBounds(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 20, tzinfo=UTC), 1000)
    observed = {}
    with isolated_intake_blank_db.connect() as connection:
        assert connection.info.server_version // 10_000 == 16
        directory, address = connection.execute(
            "SELECT current_setting('data_directory'), inet_server_addr()"
        ).fetchone()
        assert address is None
        assert Path(directory).name.startswith("intake-pg16-")
        _install_simulated_candidate_site_view(
            connection, list(reversed(_simulated_sitescore_rows(205))), observed_at=observed_at
        )
    for zone, other in (("UTC", "Asia/Taipei"), ("Asia/Taipei", "UTC")):
        with isolated_intake_blank_db.connect(autocommit=True) as connection:
            connection.execute(f"ALTER DATABASE \"{isolated_intake_blank_db.dbname}\" SET timezone = '{zone}'")
        engine = PostgresEngine(
            isolated_intake_blank_db.url(), min_pool_size=1, max_pool_size=1, bootstrap=False, validate_schema=False
        )
        try:
            source = _SharedSiteScoreSource(PostgresModelReadySource(engine), observed_at=observed_at)
            with engine.transaction():
                engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                inventory = _release(source).inventory(SITESCORE)
                receipt = _simulated_receipt(source=source, observed_at=observed_at)
                loaded = source.load(SITESCORE, bounds)
                # Read on the connection and in the transaction that selected the rows.
                assert engine.query_one("SELECT current_setting('TimeZone') AS zone") == {"zone": zone}
            # The contract re-check opens its own session. It refuses a zone set
            # only on the caller, but shares a database default without noticing.
            with engine.transaction():
                engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                engine.execute(f"SET LOCAL TIME ZONE '{other}'")
                with pytest.raises(ModelReadyDataError, match="VERIFICATION_ORIGIN_MISMATCH"):
                    source.load(SITESCORE, bounds)
        finally:
            engine.close()
        prepared = [row.mapping for row in prepare_model_rows(SITESCORE, loaded)]
        observed[zone] = (inventory, receipt, loaded, prepared)

    utc_inventory, utc_receipt, utc_loaded, utc_prepared = observed["UTC"]
    taipei_inventory, taipei_receipt, taipei_loaded, taipei_prepared = observed["Asia/Taipei"]

    def selected(loaded):
        return [row["entity_id"] for row in loaded.rows]

    # Exact stores in order: UTC keeps both edge days, Taipei drops the first
    # one and, once it is mature, takes the day the exclusive end should refuse.
    assert selected(utc_loaded) == [f"sim-site-{i:04d}" for i in range(200)]
    assert selected(taipei_loaded) == [f"sim-site-{i:04d}" for i in taipei_indices]
    assert str(utc_loaded.rows[0]["opened_on"]) == "2026-01-01"
    assert str(utc_loaded.rows[-1]["opened_on"]) == "2026-07-19"
    assert str(taipei_loaded.rows[0]["opened_on"]) == "2026-01-02"
    assert str(taipei_loaded.rows[-1]["opened_on"]) == f"2026-07-{cutoff_day + 2}"
    for prepared in (utc_prepared, taipei_prepared):
        assert all(row["label_maturity_time"] <= observed_at for row in prepared)
    assert (len(taipei_loaded.rows) >= SITESCORE.minimum_rows) is (cutoff_day == 18)

    # Every aggregate a reviewer sees is the same in both sessions.
    assert utc_inventory == taipei_inventory
    assert utc_inventory["labeled_row_count"] == 200 + (cutoff_day - 17)
    assert (utc_inventory["temporal_min"], utc_inventory["temporal_max"]) == (
        "2026-01-01", f"2026-07-{cutoff_day + 2}"
    )
    capability = utc_receipt["capabilities"]["sitescore"]
    assert (utc_receipt["schema_version"], capability["measurement_status"]) == (2, "COMPLETE")
    assert capability["installer_sha256"] == "b" * 64
    assert capability["source_snapshot_sha256"] is not None
    assert utc_receipt == taipei_receipt
    assert utc_loaded.query_sha256 == taipei_loaded.query_sha256

    # Shared stores hold equal instants, features and labels in both sessions.
    shared = set(selected(utc_loaded)) & set(selected(taipei_loaded))
    assert len(shared) == 199
    utc_shared, taipei_shared = (
        [row for row in rows if row["entity_id"].split(":")[0] in shared]
        for rows in (utc_prepared, taipei_prepared)
    )
    assert utc_shared == taipei_shared
    # The snapshot ID hashes the session's UTC offset too, so it differs even for
    # those equal rows: IDs are comparable only between sessions of one zone.
    assert _content_snapshot_id(_snapshot_payload(utc_shared)) != _content_snapshot_id(
        _snapshot_payload(taipei_shared)
    )
    as_utc = [
        {key: value.astimezone(UTC) if isinstance(value, datetime) else value for key, value in row.items()}
        for row in taipei_shared
    ]
    assert _snapshot_payload(as_utc) == _snapshot_payload(utc_shared)


_GATE2_LINEAGE = {
    "dataset_snapshot_id": "sitescore-snapshot-2026-07-31-v1",
    "artifact_lineage_id": "sitescore-artifact-sha256-v1",
}
_GATE2_OBSERVED_AT = datetime(2026, 12, 13, 12, tzinfo=UTC)
_GATE2_HORIZONS = ("m6", "m12")


def _gate2_records(count: int = 200, **changes) -> list[dict]:
    from tests.models.test_sitescore_prediction_source import _generate_valid_prediction_records

    return [
        {**row, **changes} for row in _generate_valid_prediction_records(count, **_GATE2_LINEAGE)
    ]


_REPORT_LABELS = (
    ("mature_label_count", "Mature Labels"),
    ("matched_prediction_count", "Matched Predictions"),
    ("prediction_coverage_ratio", "Prediction Coverage (90d)"),
    ("m6_prediction_coverage_ratio", "M6 Prediction Coverage"),
    ("m12_prediction_coverage_ratio", "M12 Prediction Coverage"),
    ("interval_bounds_coverage_ratio", "Interval Bounds Coverage"),
    ("m6_coverage_ratio", "M6 Horizon Coverage"),
    ("m12_coverage_ratio", "M12 Horizon Coverage"),
    ("p80_coverage", "P80 Coverage Ratio"),
    ("normalized_mae", "Normalized MAE (90d)"),
    ("m6_normalized_mae", "M6 Normalized MAE"),
    ("m12_normalized_mae", "M12 Normalized MAE"),
    ("mae_summary", "Normalized MAE Summary"),
)


def _assert_markdown_matches_report(report, headers, rows) -> None:
    assert headers["Gate Status"] == report.gate_status
    assert headers["Reason Code"] == report.reason_code
    assert headers["Is Governed Disabled"] == str(not report.is_gate2_passed)
    assert headers["Handback Required"] == str(not report.is_gate2_passed)
    for item_name, label in _REPORT_LABELS:
        obs, _req, status = rows[label]
        assert obs == report.items[item_name].observed
        assert status == report.items[item_name].status


def _gate2_report(
    records,
    monkeypatch,
    tmp_path,
    *,
    model_version: str = "candidate-site-view-v2",
    provenance: str = "authenticated_governed_records",
    prediction_receipt="build",
    observed_at: datetime = _GATE2_OBSERVED_AT,
    verify_now: datetime | None = None,
    supply_manifest: bool = True,
    supply_card: bool = True,
    mutate_source=None,
    mutate_receipt=None,
):
    """Run benchmark, receipt verifier, report evaluator, and write_evidence_markdown."""
    from models.sitescore.opening_outcome import (
        evaluate_sitescore_gate2_receipt_for_report,
        evaluate_sitescore_opening_outcome_benchmark,
        verify_sitescore_gate2_receipt,
    )
    from models.sitescore.prediction_source import build_sitescore_prediction_source_receipt
    from product_ops.modeling.sitescore_outcome_benchmark import write_evidence_markdown
    from tests.models.test_sitescore_opening_outcome import (
        _freeze_verifier_clock,
        _json_receipt,
        _parse_markdown_report,
    )

    _freeze_verifier_clock(monkeypatch, verify_now or observed_at)
    obs_str = observed_at.isoformat().replace("+00:00", "Z")
    lineage = {**_GATE2_LINEAGE, "model_version": model_version}
    records = [{**row, "model_version": model_version} for row in records]
    if prediction_receipt == "build":
        source = build_sitescore_prediction_source_receipt(records, **lineage, observed_at=obs_str)
        if mutate_source is not None:
            mutate_source(source)
    else:
        source = prediction_receipt
    result = evaluate_sitescore_opening_outcome_benchmark(
        records,
        prediction_receipt=source,
        provenance=provenance,
        **lineage,
        observed_at=obs_str,
    )
    receipt, card = _json_receipt(result, source)
    if mutate_receipt is not None:
        receipt, card = mutate_receipt(receipt, card)
    card_arg = card if supply_card else None
    manifest_arg = records if supply_manifest else None
    errors = verify_sitescore_gate2_receipt(
        receipt, model_card_artifact=card_arg, dataset_manifest=manifest_arg
    ).errors
    report = evaluate_sitescore_gate2_receipt_for_report(
        receipt, model_card_artifact=card_arg, dataset_manifest=manifest_arg
    )
    md_path = tmp_path / f"gate2-{uuid.uuid4().hex[:8]}.md"
    write_evidence_markdown(receipt, md_path, model_card=card_arg, dataset_manifest=manifest_arg)
    headers, rows = _parse_markdown_report(md_path.read_text(encoding="utf-8"))
    _assert_markdown_matches_report(report, headers, rows)
    summary = receipt["benchmark_summary"]
    assert (summary["is_gate2_passed"], summary["reason_code"]) == (
        result.is_gate2_passed, result.reason_code
    )
    # No Gate 2 outcome, not even a pass, enables the capability.
    assert "sitescore" in production_contracts.governed_disabled_services()
    return result, errors, report, headers, rows


@pytest.mark.parametrize(
    ("model_version", "passed", "reason"),
    [
        ("candidate-site-view-v2", True, "GATE2_CRITERIA_MET"),
        ("candidate-site-view-v1", False, "MISSING_GOVERNED_LINEAGE"),
    ],
)
def test_gate2_refuses_a_consistent_source_of_another_model_version(
    model_version, passed, reason, monkeypatch, tmp_path
) -> None:
    """A non-empty version is not enough: v1 verifies as a source and still fails."""
    result, errors, report, headers, rows = _gate2_report(
        _gate2_records(), monkeypatch, tmp_path, model_version=model_version
    )
    if passed:
        assert errors == ()
        assert report.gate_status == "PASSED"
        assert report.reason_code == "GATE2_CRITERIA_MET"
        assert rows["Mature Labels"][2] == "PASS"
        assert rows["Normalized MAE Summary"][2] == "PASS"
    else:
        # The verifier and formal report both refuse the v1 receipt.
        assert any(model_version in error and "candidate-site-view-v2" in error for error in errors)
        assert report.gate_status == "REJECTED_GOVERNED_DISABLED"
        assert report.reason_code == "UNTRUSTED_EVIDENCE"
        assert headers["Evidence Verification"] == "UNTRUSTED"
        assert rows["Mature Labels"][2] == "UNVERIFIED (UNTRUSTED_EVIDENCE)"
        assert rows["Normalized MAE Summary"][2] == "UNVERIFIED (UNTRUSTED_EVIDENCE)"
    assert result.prediction_source_verified is True
    assert result.model_version == model_version
    assert result.is_lineage_governed is passed
    assert (result.is_gate2_passed, result.reason_code) == (passed, reason)
    # Every numeric condition passes in both cases, so only the version decides.
    assert result.is_labels_sufficient and result.is_coverage_passed
    assert result.is_interval_bounds_passed and result.is_mae_passed


@pytest.mark.parametrize(("predicted", "error"), [(0.0, 0.0), (1.0, 999.0)])
@pytest.mark.parametrize("horizon", ["90d", *_GATE2_HORIZONS])
def test_gate2_zero_revenue_pairs_score_zero_or_999_per_horizon(
    horizon, predicted, error, monkeypatch, tmp_path
) -> None:
    """The denominator is the paired rows' revenue, not the whole mature population's."""
    records = _gate2_records()
    if horizon == "90d":
        for row in records:
            row.update(realized_90d_net_revenue=0.0, predicted_revenue=predicted, p50=predicted, p10=0.0, p90=2.0)
    else:
        for index, row in enumerate(records):
            # 50 of 200 stores have revenue but no prediction, so they are not pairs.
            paired = index >= 50
            row[f"realized_{horizon}_net_revenue"] = 0.0 if paired else 1_000_000.0
            row[f"predicted_{horizon}_revenue"] = predicted if paired else None
    result, errors, report, headers, rows = _gate2_report(records, monkeypatch, tmp_path)
    scores = {"90d": result.normalized_mae, "m6": result.m6_normalized_mae, "m12": result.m12_normalized_mae}
    assert scores.pop(horizon) == error
    assert all(0 < value <= 0.25 for value in scores.values())
    assert result.is_mae_passed is (error == 0.0)
    mae_label = {
        "90d": "Normalized MAE (90d)",
        "m6": "M6 Normalized MAE",
        "m12": "M12 Normalized MAE",
    }[horizon]
    if horizon == "90d" and predicted == 0.0:
        # Equal 90d values on five or more stores count as the outcome itself.
        assert result.prediction_source_verified is False
        assert result.reason_code == "MISSING_GOVERNED_LINEAGE"
        assert len(errors) == 1 and "y_pred=y_true substitution" in errors[0]
        assert report.gate_status == "REJECTED_GOVERNED_DISABLED"
        assert report.reason_code == "UNTRUSTED_EVIDENCE"
        assert headers["Evidence Verification"] == "UNTRUSTED"
        assert rows[mae_label][2] == "UNVERIFIED (UNTRUSTED_EVIDENCE)"
    else:
        assert errors == ()
        expected_reason = "GATE2_CRITERIA_MET" if error == 0.0 else "NORMALIZED_MAE_EXCEEDED"
        assert result.reason_code == expected_reason
        assert report.reason_code == expected_reason
        assert report.gate_status == ("PASSED" if error == 0.0 else "REJECTED_GOVERNED_DISABLED")
        assert rows[mae_label][0] == f"{error:.3f}"
        assert rows[mae_label][2] == ("PASS" if error == 0.0 else "FAIL")


@pytest.mark.parametrize("horizon", _GATE2_HORIZONS)
@pytest.mark.parametrize("case", ["unpredicted", "inaccurate", "not-yet-reached"])
def test_gate2_horizon_pairs_and_outcome_coverage_use_different_populations(
    horizon, case, monkeypatch, tmp_path
) -> None:
    """M6/M12 pairs and errors count every store mature for that horizon.

    Outcome coverage counts strict 90d stores only. The 100 extra stores reached
    the horizon but fail the strict 90d quality check, so they belong to the
    first population and not to the second.
    """
    records = _gate2_records(300)
    strict, extra = records[:200], records[200:]
    predicted, realized = f"predicted_{horizon}_revenue", f"realized_{horizon}_net_revenue"
    for row in extra:
        row["data_quality_score"] = 0.0
        if case == "unpredicted":
            row[predicted] = None
        elif case == "inaccurate":
            row[predicted] = row[realized] * 2
    if case == "not-yet-reached":
        # 70 strict stores are old enough for 90d but not for this horizon.
        age = {"m6": 120, "m12": 200}[horizon]
        opened = (_GATE2_OBSERVED_AT.date() - timedelta(days=age)).isoformat()
        for row in strict[:70]:
            row.update(opened_on=opened, prediction_as_of=opened, m6_days=min(age, 180), m12_days=age)
    result, errors, report, _headers, rows = _gate2_report(records, monkeypatch, tmp_path)
    assert errors == ()
    assert report.gate_status == "REJECTED_GOVERNED_DISABLED"
    tag = horizon.upper()
    mature = {"m6": result.m6_mature_count, "m12": result.m12_mature_count}[horizon]
    pairs = {"m6": result.m6_prediction_coverage_ratio, "m12": result.m12_prediction_coverage_ratio}[horizon]
    outcomes = {"m6": result.m6_coverage_ratio, "m12": result.m12_coverage_ratio}[horizon]
    error = {"m6": result.m6_normalized_mae, "m12": result.m12_normalized_mae}[horizon]
    assert result.mature_label_count == 200
    assert result.is_lineage_governed and not result.is_gate2_passed
    if case == "unpredicted":
        assert (mature, pairs, outcomes) == (300, 200 / 300, 1.0)
        assert error <= 0.25
        assert result.reason_code == report.reason_code == "PREDICTION_EVIDENCE_MISSING"
        assert rows[f"{tag} Prediction Coverage"][2] == "FAIL"
        assert rows[f"{tag} Horizon Coverage"][2] == "PASS"
        assert rows[f"{tag} Normalized MAE"][2] == "PASS"
    elif case == "inaccurate":
        assert (mature, pairs, outcomes) == (300, 1.0, 1.0)
        assert result.normalized_mae <= 0.25 < error
        assert result.reason_code == report.reason_code == "NORMALIZED_MAE_EXCEEDED"
        assert rows[f"{tag} Prediction Coverage"][2] == "PASS"
        assert rows[f"{tag} Horizon Coverage"][2] == "PASS"
        assert rows[f"{tag} Normalized MAE"][2] == "FAIL"
        assert rows["Normalized MAE (90d)"][2] == "PASS"
    else:
        assert (mature, pairs, outcomes) == (230, 1.0, 130 / 200)
        assert error <= 0.25
        assert result.reason_code == report.reason_code == "M6_M12_COVERAGE_INSUFFICIENT"
        assert rows[f"{tag} Prediction Coverage"][2] == "PASS"
        assert rows[f"{tag} Horizon Coverage"][2] == "FAIL"
        assert rows[f"{tag} Normalized MAE"][2] == "PASS"


def test_gate2_prediction_source_authority_hashes_and_row_binding() -> None:
    """Exercise authoritative receipt/registry, hashes, and per-row binding checks."""
    from models.sitescore.prediction_source import (
        build_sitescore_prediction_source_receipt,
        compute_prediction_source_receipt_sha256,
        verify_sitescore_prediction_source,
    )

    records = _gate2_records(10)
    obs_str = _GATE2_OBSERVED_AT.isoformat().replace("+00:00", "Z")
    lineage = {**_GATE2_LINEAGE, "model_version": "candidate-site-view-v2"}
    valid = build_sitescore_prediction_source_receipt(records, **lineage, observed_at=obs_str)
    expected = {
        "expected_snapshot_id": lineage["dataset_snapshot_id"],
        "expected_model_version": lineage["model_version"],
        "expected_lineage_id": lineage["artifact_lineage_id"],
    }

    # Missing both authoritative sources.
    missing = verify_sitescore_prediction_source(records, **expected)
    assert (missing.is_valid, missing.reason_code) == (False, "MISSING_GOVERNED_LINEAGE")

    # Unauthenticated provenance.
    unauth = verify_sitescore_prediction_source(
        records, prediction_receipt=valid, provenance="provided_records", **expected
    )
    assert (unauth.is_valid, unauth.reason_code) == (False, "UNAUTHENTICATED_PREDICTION_PROVENANCE")

    # Invalid authority attestation / provider identity.
    bad_auth = copy.deepcopy(valid)
    bad_auth["authority_attestation"] = "caller-self-attested"
    bad_auth["integrity"]["content_sha256"] = compute_prediction_source_receipt_sha256(bad_auth)
    res_auth = verify_sitescore_prediction_source(records, prediction_receipt=bad_auth, **expected)
    assert (res_auth.is_valid, res_auth.reason_code) == (False, "UNAUTHENTICATED_PREDICTION_PROVENANCE")

    bad_prov = copy.deepcopy(valid)
    bad_prov["provider_identity"] = "caller-unverified"
    bad_prov["integrity"]["content_sha256"] = compute_prediction_source_receipt_sha256(bad_prov)
    res_prov = verify_sitescore_prediction_source(records, prediction_receipt=bad_prov, **expected)
    assert (res_prov.is_valid, res_prov.reason_code) == (False, "UNAUTHENTICATED_PREDICTION_PROVENANCE")

    # Tampered content_sha256 and records_sha256.
    bad_content = copy.deepcopy(valid)
    bad_content["integrity"]["content_sha256"] = "0" * 64
    res_content = verify_sitescore_prediction_source(records, prediction_receipt=bad_content, **expected)
    assert (res_content.is_valid, res_content.reason_code) == (False, "INTEGRITY_HASH_MISMATCH")

    bad_records_sha = copy.deepcopy(valid)
    bad_records_sha["records_sha256"] = "f" * 64
    bad_records_sha["integrity"]["records_sha256"] = "f" * 64
    bad_records_sha["integrity"]["content_sha256"] = compute_prediction_source_receipt_sha256(bad_records_sha)
    res_rsha = verify_sitescore_prediction_source(records, prediction_receipt=bad_records_sha, **expected)
    assert (res_rsha.is_valid, res_rsha.reason_code) == (False, "INTEGRITY_HASH_MISMATCH")

    # Valid model_registry_evidence positive control, plus tampered hash and wrong version.
    registry_ev = {
        "model_name": "sitescore_propensity",
        "authority_attestation": "authenticated_prediction_registry",
        "provider_identity": "authenticated_prediction_registry",
        "observed_at": obs_str,
        "prediction_receipt_hash": valid["integrity"]["content_sha256"],
        "record_count": len(records),
        "prediction_records": copy.deepcopy(valid["records"]),
        "versions": [
            {
                "version": "candidate-site-view-v2",
                "dataset_snapshot_id": lineage["dataset_snapshot_id"],
                "artifacts": [{"content_sha256": lineage["artifact_lineage_id"]}],
            }
        ],
    }
    # Align hash with registry's authority_attestation / provider_identity.
    reg_receipt = build_sitescore_prediction_source_receipt(
        records,
        **lineage,
        observed_at=obs_str,
        provider_identity="authenticated_prediction_registry",
        authority_attestation="authenticated_prediction_registry",
    )
    registry_ev["prediction_receipt_hash"] = reg_receipt["integrity"]["content_sha256"]
    res_reg = verify_sitescore_prediction_source(
        records, model_registry_evidence=registry_ev, provenance="authenticated_prediction_registry", **expected
    )
    assert res_reg.is_valid is True and res_reg.reason_code == "PREDICTION_SOURCE_VERIFIED"

    # One digest is enough (content or records) and the declared count is optional,
    # but the actual rows must still cover every evaluated record.
    for change in ({"prediction_receipt_hash": reg_receipt["records_sha256"]}, {"record_count": None}):
        res_one = verify_sitescore_prediction_source(
            records, model_registry_evidence={**registry_ev, **change},
            provenance="authenticated_prediction_registry", **expected,
        )
        assert res_one.is_valid is True, change
    short = reg_receipt["records"][:-1]
    short_hash = build_sitescore_prediction_source_receipt(
        short, **lineage, observed_at=obs_str,
        provider_identity="authenticated_prediction_registry",
        authority_attestation="authenticated_prediction_registry",
    )["integrity"]["content_sha256"]
    for change, message in (
        ({"record_count": len(records) - 1}, "record_count mismatch"),
        (
            {"record_count": None, "prediction_records": short, "prediction_receipt_hash": short_hash},
            "does not match evaluated records count",
        ),
    ):
        res_count = verify_sitescore_prediction_source(
            records, model_registry_evidence={**registry_ev, **change},
            provenance="authenticated_prediction_registry", **expected,
        )
        assert res_count.is_valid is False
        assert any(message in err for err in res_count.errors), res_count.errors

    # An entity_id the source does not know still pairs through a matching store_id.
    renamed = copy.deepcopy(records)
    renamed[0]["entity_id"] = "tenant-001:renamed"
    for evidence in (
        {"prediction_receipt": valid},
        {"model_registry_evidence": registry_ev, "provenance": "authenticated_prediction_registry"},
    ):
        assert verify_sitescore_prediction_source(renamed, **evidence, **expected).is_valid is True

    bad_reg_hash = copy.deepcopy(registry_ev)
    bad_reg_hash["prediction_receipt_hash"] = "1" * 64
    res_reg_hash = verify_sitescore_prediction_source(
        records, model_registry_evidence=bad_reg_hash, provenance="authenticated_prediction_registry", **expected
    )
    assert res_reg_hash.is_valid is False
    assert any("prediction_receipt_hash mismatch" in err for err in res_reg_hash.errors)

    bad_reg_ver = copy.deepcopy(registry_ev)
    bad_reg_ver["versions"][0]["version"] = "candidate-site-view-v1"
    res_reg_ver = verify_sitescore_prediction_source(
        records, model_registry_evidence=bad_reg_ver, provenance="authenticated_prediction_registry", **expected
    )
    assert res_reg_ver.is_valid is False
    assert any("does not contain exact requested model version" in err for err in res_reg_ver.errors)

    # Per-row binding: prediction_as_of != opened_on, duplicate row, unmatched row.
    mismatched_asof = copy.deepcopy(records)
    mismatched_asof[0]["prediction_as_of"] = "2025-01-02"
    res_asof = verify_sitescore_prediction_source(mismatched_asof, prediction_receipt=valid, **expected)
    assert res_asof.is_valid is False
    assert any("prediction_as_of" in err for err in res_asof.errors)

    dup_records = [*records, copy.deepcopy(records[0])]
    dup_receipt = build_sitescore_prediction_source_receipt(dup_records, **lineage, observed_at=obs_str)
    res_dup = verify_sitescore_prediction_source(dup_records, prediction_receipt=dup_receipt, **expected)
    assert (res_dup.is_valid, res_dup.reason_code) == (False, "DUPLICATE_PREDICTION_SOURCE")

    unmatched_records = copy.deepcopy(records)
    unmatched_records[0]["entity_id"] = "tenant-001:store-unmatched"
    unmatched_records[0]["store_id"] = "store-unmatched"
    res_unmatched = verify_sitescore_prediction_source(unmatched_records, prediction_receipt=valid, **expected)
    assert (res_unmatched.is_valid, res_unmatched.reason_code) == (False, "UNMATCHED_PREDICTION_SOURCE")


def test_gate2_manifest_report_needs_the_receipt_not_registry_evidence(monkeypatch) -> None:
    """Registry evidence passes the source layer; the manifest report never reads it."""
    from models.sitescore.opening_outcome import (
        evaluate_sitescore_gate2_receipt_for_report,
        evaluate_sitescore_opening_outcome_benchmark,
    )
    from models.sitescore.prediction_source import build_sitescore_prediction_source_receipt
    from tests.models.test_sitescore_opening_outcome import _freeze_verifier_clock, _json_receipt

    _freeze_verifier_clock(monkeypatch, _GATE2_OBSERVED_AT)
    registry = "authenticated_prediction_registry"
    obs_str = _GATE2_OBSERVED_AT.isoformat().replace("+00:00", "Z")
    lineage = {**_GATE2_LINEAGE, "model_version": "candidate-site-view-v2"}
    records = [{**row, "model_version": lineage["model_version"]} for row in _gate2_records()]
    source = build_sitescore_prediction_source_receipt(
        records, **lineage, observed_at=obs_str, provider_identity=registry, authority_attestation=registry
    )
    result = evaluate_sitescore_opening_outcome_benchmark(
        records,
        model_registry_evidence={
            "model_name": "sitescore_propensity",
            "authority_attestation": registry,
            "provider_identity": registry,
            "observed_at": obs_str,
            "prediction_receipt_hash": source["integrity"]["content_sha256"],
            "prediction_records": source["records"],
            "versions": [{
                "version": lineage["model_version"],
                "dataset_snapshot_id": lineage["dataset_snapshot_id"],
                "artifacts": [{"content_sha256": lineage["artifact_lineage_id"]}],
            }],
        },
        provenance=registry, **lineage, observed_at=obs_str,
    )
    assert (result.prediction_source_verified, result.is_gate2_passed) == (True, True)

    receipt, card = _json_receipt(result, None)
    refused = evaluate_sitescore_gate2_receipt_for_report(
        receipt, model_card_artifact=card, dataset_manifest=records
    )
    assert (refused.gate_status, refused.reason_code) == (
        "REJECTED_GOVERNED_DISABLED", "UNTRUSTED_EVIDENCE"
    )
    assert any("Missing authoritative prediction receipt" in error for error in refused.errors)

    # The same result is accepted once the source receipt travels with it, or with one row.
    inline = [{**records[0], "_prediction_receipt": source}, *records[1:]]
    for (carried, carried_card), manifest in (
        (_json_receipt(result, source), records),
        ((receipt, card), inline),
    ):
        accepted = evaluate_sitescore_gate2_receipt_for_report(
            carried, model_card_artifact=carried_card, dataset_manifest=manifest
        )
        assert (accepted.gate_status, accepted.errors) == ("PASSED", ())
    assert "sitescore" in production_contracts.governed_disabled_services()


@pytest.mark.parametrize(
    ("mutation", "bounded_rows"),
    [
        ({"p10": None, "p90": None}, 199),
        ({"p10": -1.0}, 200),
        ({"p10": 600_000.0, "p90": 400_000.0, "p50": None}, 199),
        ({"p50": 100.0}, 200),
        ({"p50": 999_999_999.0}, 200),
    ],
    ids=["missing-bounds", "negative-p10", "inverted-bounds", "p50-below-p10", "p50-above-p90"],
)
def test_gate2_single_malformed_interval_loses_lineage_despite_70pct_coverage(
    mutation, bounded_rows, monkeypatch, tmp_path
) -> None:
    """Coverage counts only finite, ordered P10/P90; the source check is stricter.

    A negative P10 or an out-of-range P50 keeps coverage at 200/200, yet every
    one of these single bad rows costs the whole receipt its lineage.
    """
    from models.sitescore.prediction_source import (
        build_sitescore_prediction_source_receipt,
        verify_sitescore_prediction_source,
    )

    records = _gate2_records(200)
    records[0].update(mutation)
    obs_str = _GATE2_OBSERVED_AT.isoformat().replace("+00:00", "Z")
    lineage = {**_GATE2_LINEAGE, "model_version": "candidate-site-view-v2"}
    source = build_sitescore_prediction_source_receipt(records, **lineage, observed_at=obs_str)
    verif = verify_sitescore_prediction_source(
        records,
        prediction_receipt=source,
        expected_snapshot_id=lineage["dataset_snapshot_id"],
        expected_model_version=lineage["model_version"],
        expected_lineage_id=lineage["artifact_lineage_id"],
    )
    assert (verif.is_valid, verif.reason_code, verif.malformed_interval_count) == (
        False, "MALFORMED_INTERVAL_BOUNDS", 1
    )

    result, errors, report, _headers, rows = _gate2_report(records, monkeypatch, tmp_path)
    assert (result.interval_bounds_count, result.mature_label_count) == (bounded_rows, 200)
    assert result.interval_bounds_coverage_ratio == bounded_rows / 200
    assert result.is_interval_bounds_passed is True
    assert result.prediction_source_verified is False
    assert result.is_lineage_governed is False
    assert result.is_gate2_passed is False
    assert result.reason_code == "MISSING_GOVERNED_LINEAGE"
    assert errors
    assert report.gate_status == "REJECTED_GOVERNED_DISABLED"
    assert report.reason_code == "MISSING_GOVERNED_LINEAGE"
    assert rows["Interval Bounds Coverage"][2] == "PASS"


def test_gate2_formal_report_marks_zero_mature_and_zero_matched_unverified(
    monkeypatch, tmp_path
) -> None:
    """Formal report renders UNVERIFIED for zero mature or zero matched instead of PASS."""
    from models.sitescore.opening_outcome import (
        evaluate_sitescore_gate2_receipt_for_report,
        evaluate_sitescore_opening_outcome_benchmark,
    )
    from product_ops.modeling.sitescore_outcome_benchmark import (
        run_benchmark_from_inventory,
        write_evidence_markdown,
    )
    from tests.models.test_sitescore_opening_outcome import (
        _freeze_verifier_clock,
        _generate_candidate_records,
        _json_receipt,
        _parse_markdown_report,
    )

    _freeze_verifier_clock(monkeypatch, _GATE2_OBSERVED_AT)
    obs_str = _GATE2_OBSERVED_AT.isoformat().replace("+00:00", "Z")

    def run_md(result, name):
        receipt, _ = _json_receipt(result)
        report = evaluate_sitescore_gate2_receipt_for_report(receipt)
        out = tmp_path / f"{name}.md"
        write_evidence_markdown(receipt, out)
        headers, rows = _parse_markdown_report(out.read_text(encoding="utf-8"))
        _assert_markdown_matches_report(report, headers, rows)
        assert "sitescore" in production_contracts.governed_disabled_services()
        return report, headers, rows

    # 1. Empty inventory (0 mature).
    empty_res = run_benchmark_from_inventory(records=[], observed_at=obs_str)
    report, headers, rows = run_md(empty_res, "empty")
    assert headers["Gate Status"] == "REJECTED_GOVERNED_DISABLED"
    assert headers["Reason Code"] == "NO_SOURCE_INVENTORY"
    for label in (
        "M6 Prediction Coverage",
        "M12 Prediction Coverage",
        "Normalized MAE (90d)",
        "M6 Normalized MAE",
        "M12 Normalized MAE",
        "Normalized MAE Summary",
    ):
        assert rows[label][2] == "UNVERIFIED (NO_MATURE_LABELS)"

    # 2. 90d-only mature (m6_mature_count == 0, m12_mature_count == 0).
    young = (_GATE2_OBSERVED_AT.date() - timedelta(days=120)).isoformat()
    only_90d = _generate_candidate_records(200, revenue=10000.0, pred_revenue=12500.0, include_m6_m12_realized=False)
    for rec in only_90d:
        rec.update(opened_on=young, store_age_days=120, m6_days=120, m12_days=120, **{"90d_days": 90})
    res_90d = evaluate_sitescore_opening_outcome_benchmark(only_90d, provenance="provided_records", observed_at=obs_str)
    assert (res_90d.mature_label_count, res_90d.m6_mature_count, res_90d.m12_mature_count) == (200, 0, 0)
    report, _headers, rows = run_md(res_90d, "only-90d")
    assert report.gate_status == "REJECTED_GOVERNED_DISABLED"
    assert rows["M6 Horizon Coverage"][2] == "FAIL"
    assert rows["M12 Horizon Coverage"][2] == "FAIL"
    assert rows["Normalized MAE (90d)"][2] == "PASS"
    for label in ("M6 Prediction Coverage", "M12 Prediction Coverage", "M6 Normalized MAE", "M12 Normalized MAE"):
        assert rows[label][0] == "N/A (0 mature)"
        assert rows[label][2] == "UNVERIFIED (NO_MATURE_LABELS)"
    assert rows["Normalized MAE Summary"][0] == "90d=PASS, M6=UNVERIFIED, M12=UNVERIFIED"
    assert rows["Normalized MAE Summary"][2] == "UNVERIFIED (NO_MATURE_LABELS)"

    # 3. 200 mature stores, zero matched predictions.
    unmatched = _generate_candidate_records(200, revenue=10000.0, pred_revenue=None, include_m6_m12_realized=True)
    for rec in unmatched:
        rec["predicted_revenue"] = None
        rec["predicted_m6_revenue"] = None
        rec["predicted_m12_revenue"] = None
    res_unmatched = evaluate_sitescore_opening_outcome_benchmark(
        unmatched, provenance="provided_records", observed_at=obs_str
    )
    assert (res_unmatched.mature_label_count, res_unmatched.matched_prediction_count) == (200, 0)
    report, _headers, rows = run_md(res_unmatched, "zero-matched")
    assert report.gate_status == "REJECTED_GOVERNED_DISABLED"
    for label in ("Normalized MAE (90d)", "M6 Normalized MAE", "M12 Normalized MAE"):
        assert rows[label][0] == "N/A (0 matched)"
        assert rows[label][2] == "UNVERIFIED (NO_MATCHED_PREDICTIONS)"
    assert rows["Normalized MAE Summary"][2] == "UNVERIFIED (NO_MATCHED_PREDICTIONS)"


@pytest.mark.parametrize(
    ("obs_offset", "accepted", "error_fragment"),
    [
        (timedelta(days=-30), True, None),
        (timedelta(seconds=300), True, None),
        (timedelta(days=-30, seconds=-1), False, "older than maximum evidence age (30 days)"),
        (timedelta(seconds=301), False, "timestamp is in the future"),
    ],
    ids=["age-30d-exact", "future-300s-exact", "age-30d-plus-1s", "future-301s"],
)
def test_gate2_receipt_freshness_boundaries_differ_from_model_ready_receipts(
    obs_offset, accepted, error_fragment, monkeypatch, tmp_path
) -> None:
    """Gate 2 enforces 30d age and +300s future skew; model-ready receipts enforce neither."""
    now = _GATE2_OBSERVED_AT
    receipt_time = now + obs_offset
    _result, errors, report, _headers, rows = _gate2_report(
        _gate2_records(), monkeypatch, tmp_path, observed_at=receipt_time, verify_now=now
    )
    if accepted:
        assert errors == ()
        assert report.gate_status == "PASSED"
    else:
        assert any(error_fragment in err for err in errors)
        assert report.gate_status == "REJECTED_GOVERNED_DISABLED"
        assert report.reason_code == "UNTRUSTED_EVIDENCE"
        assert rows["Mature Labels"][2] == "UNVERIFIED (UNTRUSTED_EVIDENCE)"

    # Contrast: the model-ready loader accepts both out-of-window timestamps in
    # either version if UTC ISO + hash match. It never compares them with a clock.
    stamp = receipt_time.isoformat().replace("+00:00", "Z")
    historical = {**_historical_receipt(), "observed_at": stamp}
    current = _simulated_receipt(200, observed_at=receipt_time)
    for schema_version, model_ready in ((1, historical), (2, current)):
        loaded = _load(model_ready, tmp_path)
        assert (loaded["schema_version"], loaded["observed_at"]) == (schema_version, stamp)
    assert "sitescore" in production_contracts.governed_disabled_services()


@pytest.fixture
def _local_learninghub_factory(tmp_path, monkeypatch, request):
    """Real MLflow, but neither inherited endpoints nor shared artifact paths.

    Install guards before constructing any client. Poison both environment and
    MLflow process settings with non-sensitive sentinels, then explicitly bind
    BOTH stores locally. Checking the actual client catches a missing override
    even if a future path stops calling the registry during training.
    """
    with _offline_learninghub(tmp_path, monkeypatch, request.node) as build_service:
        yield build_service


@contextmanager
def _offline_learninghub(tmp_path, monkeypatch, node):
    """Body of ``_local_learninghub_factory``; ``monkeypatch`` undoes every change.

    Never call ``mlflow.set_tracking_uri()`` here: when the URI changes it also
    resets the tracer provider, trace destination and tracing config that the
    process already had, and restoring the URI does not bring those back.
    """
    import requests

    attempts = []

    def network_guard(kind):
        def deny_network(*args, **kwargs):
            import traceback

            attempts.append((kind, traceback.format_stack(limit=12)))
            raise AssertionError("SiteScore synthetic training must stay offline")

        return deny_network

    monkeypatch.setattr(socket, "getaddrinfo", network_guard("dns"))
    monkeypatch.setattr(socket.socket, "connect", network_guard("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", network_guard("connect_ex"))
    monkeypatch.setattr(requests.sessions.Session, "request", network_guard("http"))
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "https://tracking.sentinel.invalid")
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", "https://registry.sentinel.invalid")

    from mlflow.telemetry import client as telemetry_client
    from mlflow.tracking._model_registry import utils as registry_utils
    from mlflow.tracking._tracking_service import utils as tracking_utils

    assert telemetry_client.is_telemetry_disabled() is True
    assert telemetry_client._MLFLOW_TELEMETRY_CLIENT is None

    # monkeypatch restores globals and env without inspecting any live URI.
    uri = f"sqlite:///{tmp_path / 'mlflow.sqlite'}"
    monkeypatch.setattr(tracking_utils, "_tracking_uri", uri)
    monkeypatch.setattr(registry_utils, "_registry_uri", uri)
    # Persist each case's non-sensitive isolation bindings in its JUnit receipt.
    node.user_properties.extend([
        ("pre_import_mlflow_disable_telemetry", _PRE_IMPORT_MLFLOW_DISABLE_TELEMETRY or ""),
        ("pre_import_do_not_track", _PRE_IMPORT_DO_NOT_TRACK or ""),
        ("mlflow_preloaded_before_module", str(_MLFLOW_PRELOADED_BEFORE_MODULE).lower()),
        ("mlflow_telemetry_disabled", str(telemetry_client.is_telemetry_disabled()).lower()),
        (
            "mlflow_telemetry_client_is_none",
            str(telemetry_client._MLFLOW_TELEMETRY_CLIENT is None).lower(),
        ),
        ("offline_tracking_uri", uri),
        ("offline_registry_uri", uri),
        ("offline_model_cards", str(tmp_path / "model-cards")),
        ("offline_lineage_artifacts", (tmp_path / "mlflow-artifacts").as_uri()),
    ])
    # The application adapter reads tracking from env; registry may use either
    # MLflow's global setting or env. All four must name this test's SQLite.
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("MLFLOW_REGISTRY_URI", uri)
    clients = []

    def build_service(**kwargs):
        # Preserve the caller's repository and the real constructor/register path.
        # Never replace the service or registry with a fake success result.
        kwargs.setdefault("artifact_store", LocalModelArtifactStore(tmp_path / "model-cards"))
        service = LearningHubService(**kwargs)
        client = service.registry.client
        assert service.registry.tracking_uri == client.tracking_uri == uri
        assert client._registry_uri == client._get_registry_client().registry_uri == uri
        assert service.artifact_store.base_dir == tmp_path / "model-cards"
        if client.get_experiment_by_name(service.registry.experiment_name) is None:
            client.create_experiment(
                service.registry.experiment_name,
                artifact_location=(tmp_path / "mlflow-artifacts").as_uri(),
            )
        experiment = client.get_experiment_by_name(service.registry.experiment_name)
        assert experiment.artifact_location == (tmp_path / "mlflow-artifacts").as_uri()
        clients.append(client)
        return service

    assert attempts == [], attempts
    try:
        yield build_service
    finally:
        # Also fails if an underlying library swallowed a blocked request.
        assert attempts == [], "\n".join(
            f"{kind}: {''.join(stack)}" for kind, stack in attempts
        )
        for client in clients:
            assert client.tracking_uri == client._registry_uri == uri
        node.user_properties.extend([
            ("offline_service_count", len(clients)),
            ("offline_network_attempts", len(attempts)),
        ])


@pytest.fixture
def _local_learninghub(_local_learninghub_factory):
    return _local_learninghub_factory()


_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Everything the API composition reads to pick a deployment, store, provider or
# identity source. Tool-only settings (telemetry flags, PATH, CI) are untouched.
_RUNTIME_ENV_PREFIXES = ("ODP_", "ODAY_", "GOOGLE_", "GCP_", "MLFLOW_TRACKING_", "MLFLOW_REGISTRY_")
_RUNTIME_ENV_NAMES = ("DATABASE_URL", "APP_ENV", "ENVIRONMENT", "STAGE", "NODE_ENV")


def _isolate_runtime_bindings(monkeypatch) -> None:
    """Hide inherited runtime settings and the process-wide auth binding.

    ``default_boundary()`` calls ``build_persistence()`` whenever nothing is
    bound, even without any auth input, so an inherited ODP_PERSISTENCE reaches
    a shared store from a plain router test. monkeypatch puts back whatever the
    worker had bound; ``reset_bound_persistence()`` would discard it.
    """
    for name in list(os.environ):
        if name.startswith(_RUNTIME_ENV_PREFIXES) or name in _RUNTIME_ENV_NAMES:
            monkeypatch.delenv(name)
    monkeypatch.setenv("ODP_PERSISTENCE", "memory")
    monkeypatch.setattr(security_dependencies, "_bound_persistence", None)
    monkeypatch.setattr(security_dependencies, "_bound_audit_log", None)
    monkeypatch.setattr(security_dependencies, "_default_boundary", security_dependencies._UNSET)


@pytest.fixture(autouse=True)
def _isolated_runtime_bindings(request, monkeypatch):
    # This file is also loaded with ``-p``; leave other modules' tests alone.
    if request.module.__name__ == __name__:
        _isolate_runtime_bindings(monkeypatch)


def _clean_subprocess_env(case_root, *, flags: str | None) -> tuple[dict[str, str], object, object]:
    """Allowlisted child environment: nothing is inherited except PATH and locale.

    ``flags`` is the value of both telemetry flags, or None to leave them unset.
    """
    home, xdg = case_root / "home", case_root / "xdg"
    home.mkdir(parents=True)
    xdg.mkdir(parents=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TZ": os.environ.get("TZ", "UTC"),
        "MLFLOW_DISABLE_AGENT_HINT": "1",
    }
    if flags is not None:
        env["MLFLOW_DISABLE_TELEMETRY"] = flags
        env["DO_NOT_TRACK"] = flags
    return env, home, xdg


@pytest.fixture(autouse=True)
def _offline_sitescore_release_regression(request, monkeypatch):
    """Explicit ``-p tests.models.test_model_ready_receipt`` regression support.

    Only this existing module's SiteScore selection uses the shared offline
    factory. It runs before the test (including CLI pre-registration), not when
    the test later sets its synthetic production environment. Other modules and
    unselected release tests retain their own composition.

    Inherited live-mode settings are hidden first: with ODP_REQUIRE_LIVE_DATA,
    ODP_PRODUCT_MODE or ODP_DEPLOY_ENV set, LearningHubService refuses its
    in-memory repository and the case never reaches the promotion gate it tests.
    What a case sets for itself comes later and stays in force.
    """
    if (
        request.module.__name__ == "tests.integration.test_model_training_release"
        and "sitescore" in request.node.name.lower()
    ):
        _isolate_runtime_bindings(monkeypatch)
        factory = request.getfixturevalue("_local_learninghub_factory")
        monkeypatch.setattr(request.module, "LearningHubService", factory)


def test_complete_simulated_release_evidence_leaves_sitescore_disabled(
    tmp_path, monkeypatch, _local_learninghub
) -> None:
    """One synthetic SiteScore dataset flows through receipt, train, and promote.

    Verified here: coherent observed_at/maturity cutoff, half-open SQL bounds vs
    closed data extrema, model-release approval binding, validation/backtest/
    artifact persistence, complete ordinary approval validation, and the
    canonical fail-closed promotion gate for every release type. No test
    changes production_release_enabled or creates release aliases.
    NOT verified here (pre-release gaps): actual source/label-authority approval
    binding and executable first-release rollback; #2204 blocks promotion until
    the existing label/promotion owner implements verifiable admission.
    """
    rows = _simulated_sitescore_rows(205)
    observed_at = datetime(2026, 10, 17, tzinfo=UTC)
    prior_day_source = PostgresModelReadySource(
        _TemporalSiteScoreQueryClient(
            columns=SITESCORE.required_columns,
            rows=rows,
            observed_at=datetime(2026, 10, 16, tzinfo=UTC),
        )
    )
    prior_inv = _release(
        _SharedSiteScoreSource(
            prior_day_source, observed_at=datetime(2026, 10, 16, tzinfo=UTC)
        )
    ).inventory(SITESCORE)
    assert (prior_inv["eligible_row_count"], prior_inv["labeled_row_count"]) == (199, 199)
    assert prior_inv["trainable"] is False

    client = _TemporalSiteScoreQueryClient(
        columns=SITESCORE.required_columns,
        rows=rows,
        observed_at=observed_at,
        installer_sha256=hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest(),
    )
    shared_source = _SharedSiteScoreSource(
        PostgresModelReadySource(client), observed_at=observed_at
    )
    receipt = _simulated_receipt(source=shared_source, observed_at=observed_at)
    transport = FakeGcsTransport()
    service = _local_learninghub
    enable_model_publish(service, tenant_id="SIMULATED-tenant")
    release = BoundedModelTrainingRelease(
        source=shared_source,
        service=service,
        artifact_store=GcsArtifactStore("gs://oday-artifacts/models", transport),
        git_sha="a" * 40,
        actor="requester",
        decision_policy=default_model_performance_drift_policy(),
    )
    inv = release.inventory(SITESCORE)
    assert receipt["observed_at"] == "2026-10-17T00:00:00Z"
    assert inv["trainable"] is True
    assert inv["eligible_row_count"] == 200
    assert inv["labeled_row_count"] == 200
    assert inv["ineligible_row_count"] == 5
    assert (inv["temporal_min"], inv["temporal_max"]) == ("2026-01-01", "2026-07-19")
    assert receipt["capabilities"]["sitescore"]["view_version"] == inv["contract_version"] == SITESCORE.expected_view_version
    assert receipt["capabilities"]["sitescore"]["eligible_count"] == inv["eligible_row_count"] == 200
    assert receipt["capabilities"]["sitescore"]["observed_count"] == inv["labeled_row_count"] == 200
    assert receipt["capabilities"]["sitescore"]["measurement_status"] == "COMPLETE"
    assert receipt["capabilities"]["sitescore"]["source_snapshot_sha256"] == inv["source_snapshot_sha256"] is not None
    assert receipt["source_origin"] == "SIMULATED"

    # SQL filters opened_on < bounds.end, so [temporal_min, temporal_max) drops the last day.
    underbound = DataBounds(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 19, tzinfo=UTC), 1000)
    assert len(shared_source.load(SITESCORE, underbound).rows) == 199
    with pytest.raises(ModelReadyDataError, match="199 clean rows are below minimum 200"):
        release.train(
            spec=SITESCORE,
            version="sim-underbound",
            bounds=underbound,
            data_origin="simulated",
        )
    tighter_start = DataBounds(
        datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 7, 20, tzinfo=UTC), 1000
    )
    assert len(shared_source.load(SITESCORE, tighter_start).rows) == 199
    wider_end = DataBounds(datetime(2026, 1, 1, tzinfo=UTC), observed_at, 1000)
    wider_loaded = shared_source.load(SITESCORE, wider_end)
    assert len(wider_loaded.rows) == 200
    assert {str(r["entity_id"]) for r in wider_loaded.rows} == {
        f"sim-site-{i:04d}" for i in range(200)
    }

    bounds = DataBounds(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 20, tzinfo=UTC), 1000)
    name, repository = SITESCORE.model_name, service.repository
    previous_snapshot = None
    for version in ("sim-1", "sim-2"):
        trained = release.train(
            spec=SITESCORE,
            version=version,
            bounds=bounds,
            data_origin="simulated",
        )
        assert trained.model_name == name
        assert trained.data_origin == "SIMULATED"
        mv = repository.get_model_version(name, version)
        assert mv.feature_schema_version == SITESCORE.feature_schema_version == "candidate-site-view-v2"
        assert mv.label_version == SITESCORE.label_version == "sitescore-realized-90d-net-revenue-v1"
        assert mv.monitoring_config["data_origin"] == "SIMULATED"
        snap = repository.get_dataset_snapshot(trained.dataset_snapshot_id)
        assert len(snap.records) == 200
        assert client.select_calls[-1][1] == (bounds.start, bounds.end, bounds.max_rows)
        if previous_snapshot is not None:
            assert trained.dataset_snapshot_id == previous_snapshot.dataset_snapshot_id
            assert snap.records == previous_snapshot.records
        previous_snapshot = snap
        for rec, raw in zip(snap.records, rows[:200], strict=True):
            assert rec.training_as_of_time == observed_at
            assert rec.feature_snapshot_time == raw["feature_snapshot_time"]
            assert rec.prediction_origin_time == raw["prediction_origin_time"]
            assert rec.label_maturity_time == raw["label_maturity_time"] <= observed_at
            assert rec.features == {key: raw[key] for key in SITESCORE.feature_columns}
            assert rec.labels == {SITESCORE.label_name: raw[SITESCORE.label_column]}
            assert raw["source_snapshot_ids"][0] in rec.source_snapshot_ids
        assert {rec.entity_id for rec in snap.records} == {
            f"sim-site-{i:04d}:{(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=i)).isoformat()}"
            for i in range(200)
        }
        assert min(rec.prediction_origin_time for rec in snap.records) == datetime(
            2026, 1, 1, tzinfo=UTC
        )
        assert max(rec.prediction_origin_time for rec in snap.records) == datetime(
            2026, 7, 19, tzinfo=UTC
        )
        assert max(rec.label_maturity_time for rec in snap.records) == observed_at
        assert snap.time_range == (
            datetime(2025, 12, 31, tzinfo=UTC),
            datetime(2026, 7, 19, tzinfo=UTC),
        )
        assert snap.view_versions == {"candidate_site_view": "candidate-site-view-v2"}
        assert all(
            rec.view_name == "candidate_site_view"
            and rec.view_version == "candidate-site-view-v2"
            and "realized_90d_net_revenue" in rec.labels
            and "w4_revenue" not in rec.labels
            for rec in snap.records
        )
        # Read back real SQLite registry/run lineage, not only our repository.
        registered = service.registry.client.search_model_versions(f"name='{name}'")
        assert len(registered) == (1 if version == "sim-1" else 2)
        entry = next(
            item for item in registered
            if item.tags["oday.model_version.domain_version"] == version
        )
        assert entry.tags["oday.model_version.source_run_id"] == mv.run_id
        assert entry.tags["oday.model_version.dataset_snapshot_id"] == trained.dataset_snapshot_id
        assert entry.tags["oday.model_version.mlflow_run_id"] == entry.run_id
        run = service.registry.client.get_run(entry.run_id)
        assert run.info.artifact_uri.startswith((tmp_path / "mlflow-artifacts").as_uri())
        card = repository.get_model_card(name, version)
        saved_card = service.artifact_store.load_model_card(name, version, mv.artifact_uri)
        assert saved_card is not None and saved_card.dataset_snapshot_id == trained.dataset_snapshot_id
        assert (tmp_path / "model-cards" / name / version / "validation" / "model_card.yaml").is_file()
        assert card.feature_set_id == SITESCORE.feature_set_id
        assert card.label_set_id == SITESCORE.label_set_id
        assert card.dataset_snapshot_id == trained.dataset_snapshot_id
        backtest = repository.get_backtest_receipt(name, version)
        assert backtest is not None and backtest.passed is True
        assert backtest.dataset_snapshot_id == trained.dataset_snapshot_id
        assert backtest.calibration_summary["data_origin"] == "SIMULATED"

    assert SITESCORE.production_release_enabled is False
    mlflow_client = service.registry.client
    # Two separate stores: the service's in-memory repository (lost with this
    # process) and the SQLite MLflow registry. Neither is the production
    # PostgreSQL repository, so nothing here proves durable alias state.
    assert type(repository) is InMemoryLearningHubRepository
    before_repo_aliases = {alias: repository.get_alias(name, alias) for alias in ModelAlias}
    before_mlflow_aliases = dict(mlflow_client.get_registered_model(name).aliases)
    assert all(val is None for val in before_repo_aliases.values())
    assert before_mlflow_aliases == {}
    for alias in ModelAlias:
        assert service.registry._get_remote_alias(name, alias) is None
    before_artifacts = copy.deepcopy(transport.objects)
    before_cards = [repository.get_model_card(name, v) for v in ("sim-1", "sim-2")]
    # The offline source has no database clock. Bind the rest of the receipt that
    # measured these rows, so the rule compares it with what train() persisted.
    bound = copy.deepcopy(receipt)
    bound["observation"] = {
        "clock": "DATABASE", "isolation": "repeatable read", "snapshot": "10:10:",
    }
    bound = _load(bound, tmp_path)
    monkeypatch.setattr(model_ready_receipt, "load_model_ready_receipt", lambda: bound)
    for version in ("sim-1", "sim-2"):
        for release_type in ("shadow", "canary", "full", "rollback"):
            approval = _release_approval(
                approval_id=f"SIMULATED-{version}-{release_type}",
                model_version=version,
                approved_at="2026-10-17T00:00:00Z",
                release_type=release_type,
            )
            validated = require_approval_document(
                approval, model_name=name, version=version, requested_by="requester"
            )
            assert validated["model_version"] == version
            # Complete generic approval still cannot bypass #2204. This is a
            # missing production-admission proof, not a successful SHADOW/FULL.
            with pytest.raises(
                ModelTrainingConfigurationError, match=SITESCORE.production_block_reason
            ) as refused:
                release.promote(
                    spec=SITESCORE, version=version, approval_payload=approval,
                    rollback_target="sim-1" if version == "sim-2" else None,
                )
            # Everything the real training run persisted matches the receipt.
            assert release_regression._reported_gaps(str(refused.value)) == {
                "MODEL_READY_SOURCE_SIMULATED",
                "CANDIDATE_DATA_ORIGIN_SIMULATED_DEV_ONLY",
                "SITESCORE_LABEL_AUTHORITY_APPROVAL_MISSING",
                *(() if release_type == "shadow" else ("ROLLBACK_TARGET_MISSING",)),
            }
    after_repo_aliases = {alias: repository.get_alias(name, alias) for alias in ModelAlias}
    after_mlflow_aliases = dict(mlflow_client.get_registered_model(name).aliases)
    assert after_repo_aliases == before_repo_aliases
    assert after_mlflow_aliases == before_mlflow_aliases == {}
    for alias in ModelAlias:
        assert service.registry._get_remote_alias(name, alias) is None
    assert [repository.get_model_card(name, v) for v in ("sim-1", "sim-2")] == before_cards
    assert transport.objects == before_artifacts

    contracts = _compose_contracts(_load(receipt, tmp_path), monkeypatch)
    for registry in (contracts, production_contracts):
        assert "sitescore" in registry.governed_disabled_services()
        assert "sitescore" not in registry.production_model_names()


@pytest.mark.parametrize("auto_seeded", [True, None, 0, "false"])
def test_declared_synthetic_receipt_with_200_labels_is_refused(auto_seeded, tmp_path) -> None:
    for receipt in (_simulated_receipt(), _historical_receipt()):
        with pytest.raises(ModelReadyReceiptError, match="auto_seeded must be exactly false"):
            _load({**receipt, "auto_seeded": auto_seeded}, tmp_path)


def test_missing_receipt_or_sitescore_evidence_fails_closed(tmp_path, monkeypatch) -> None:
    with pytest.raises(ModelReadyReceiptError, match="receipt is missing"):
        load_model_ready_receipt(tmp_path / "absent.json")

    for template in (_simulated_receipt(), _historical_receipt()):
        for field, message in (
            ("eligible_count", "non-negative integer"), ("view_version", "missing"),
        ):
            receipt = copy.deepcopy(template)
            del receipt["capabilities"]["sitescore"][field]
            with pytest.raises(ModelReadyReceiptError, match=message):
                _load(receipt, tmp_path)

    # Version 2 must account for all four services, so the loader itself refuses.
    current = _simulated_receipt()
    assert current["schema_version"] == RECEIPT_SCHEMA_VERSION == 2
    del current["capabilities"]["sitescore"]
    with pytest.raises(ModelReadyReceiptError, match="no capability entry for 'sitescore'"):
        _load(current, tmp_path)

    # Historical version 1 keeps its own contract: the loader accepts a missing
    # service, then the registry refuses. Keep the stages separate, because both
    # raise the same error.
    historical = _historical_receipt()
    del historical["capabilities"]["sitescore"]
    loaded = _load(historical, tmp_path)
    assert "sitescore" not in loaded["capabilities"]
    with pytest.raises(ModelReadyReceiptError, match="no capability entry for 'sitescore'"):
        _compose_contracts(loaded, monkeypatch)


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


def test_other_view_version_is_not_queried_which_differs_from_a_measured_zero(
    tmp_path, monkeypatch
) -> None:
    """Rows of another version are never read, and the receipt never calls that zero."""

    class _OtherVersionClient:
        """Reports a statement_timeout, as PostgreSQL does, so the read is bounded."""

        def __init__(self):
            self.calls = []

        def query_one(self, sql, params=()):
            if "FROM pg_settings" in sql:
                return {"setting": "0"}
            if "set_config('statement_timeout'" in sql:
                self.calls.append(("timeout", *params))
                return {"set_config": params[0]}
            if "to_regclass" in sql:
                return {"relation": params[0]}
            assert "FROM model_ready.view_contracts" in sql, sql
            self.calls.append(("contract", params[-1]))
            return {"view_version": "SIMULATED-other-version", "installer_sha256": "a" * 64}

        def query(self, sql, params=()):
            raise AssertionError("rows of another view version must not be read")

    client = _OtherVersionClient()
    source = PostgresModelReadySource(client, inventory_timeout_ms=1_234)
    assert source.inventory(SITESCORE).blocked_reason == "MODEL_READY_CONTRACT_VERSION_MISMATCH"
    # The only read ran under the inventory limit, and the caller's was restored.
    assert client.calls == [
        ("timeout", "1234"), ("contract", SITESCORE.relation), ("timeout", "0"),
    ]

    receipt = _load(
        _simulated_receipt(source=_SharedSiteScoreSource(source, observed_at=_SIMULATED_AT)),
        tmp_path,
    )
    capability = receipt["capabilities"]["sitescore"]
    assert capability["view_version"] == "SIMULATED-other-version"
    assert capability["expected_view_version"] == SITESCORE.expected_view_version
    assert capability["installer_sha256"] == "a" * 64
    assert capability["measurement_status"] == "NOT_QUERIED"
    assert capability["blocked_reason"] == "MODEL_READY_CONTRACT_VERSION_MISMATCH"
    assert {key for key, value in capability.items() if value is None} == {
        "eligible_count", "observed_count", "total_row_count", "ineligible_row_count",
        "unknown_eligibility_row_count", "eligible_unlabeled_row_count",
        "quality_measured_row_count", "source_snapshot_count", "source_snapshot_sha256",
        "temporal_min", "temporal_max",
    }
    assert receipt_release_refusal(receipt, "sitescore") == "MODEL_READY_MEASUREMENT_NOT_QUERIED"

    # The expected version over an empty view was read, and its zeros are zeros.
    empty = _TemporalSiteScoreQueryClient(
        columns=SITESCORE.required_columns, rows=[], observed_at=_SIMULATED_AT
    )
    measured = _load(
        _simulated_receipt(
            source=_SharedSiteScoreSource(
                PostgresModelReadySource(empty), observed_at=_SIMULATED_AT
            )
        ),
        tmp_path,
    )
    zero = measured["capabilities"]["sitescore"]
    assert (zero["measurement_status"], zero["blocked_reason"]) == ("COMPLETE", None)
    assert (zero["eligible_count"], zero["observed_count"], zero["total_row_count"]) == (0, 0, 0)

    for loaded, count, message in (
        (receipt, None, "although it was not queried"),
        (measured, 0, "must be a non-negative integer"),
    ):
        contracts = _compose_contracts(loaded, monkeypatch)
        binding = contracts.PRODUCTION_MODEL_CONTRACTS["sitescore"].governed_disabled_binding
        assert binding.observed_count == binding.eligible_count == count
        assert "sitescore" not in contracts.production_model_names()
        # Swapping an unread count for a zero, or the reverse, is refused.
        forged = copy.deepcopy(loaded)
        forged["capabilities"]["sitescore"]["observed_count"] = 0 if count is None else None
        with pytest.raises(ModelReadyReceiptError, match=message):
            _load(forged, tmp_path)


def test_inventory_and_receipt_distinguish_installations() -> None:
    """Each installed SQL digest yields its own receipt, even over identical rows.

    Neither a SQL digest nor the aggregate fields prove selected row contents.
    All synthetic rows are mature at this fixture's fixed observation cutoff.
    Version 1 never recorded a digest, and none may be added to it afterwards.
    """
    observed_at = datetime(2026, 10, 17, tzinfo=UTC)
    outputs = []
    for digest in ("a" * 64, "c" * 64, "a" * 64):
        client = _TemporalSiteScoreQueryClient(
            columns=SITESCORE.required_columns,
            rows=_simulated_sitescore_rows(200),
            observed_at=observed_at,
            installer_sha256=digest,
        )
        source = _SharedSiteScoreSource(PostgresModelReadySource(client), observed_at=observed_at)
        item = _release(source).inventory(SITESCORE)
        receipt = _simulated_receipt(source=source, observed_at=observed_at)
        assert receipt["schema_version"] == 2
        assert receipt["observed_at"] == "2026-10-17T00:00:00Z"
        capability = receipt["capabilities"]["sitescore"]
        assert capability["measurement_status"] == "COMPLETE"
        assert capability["installer_sha256"] == item["installer_sha256"] == digest
        assert capability["view_version"] == item["contract_version"]
        assert capability["eligible_count"] == item["eligible_row_count"] == 200
        assert capability["observed_count"] == item["labeled_row_count"] == 200
        assert (item["temporal_min"], item["temporal_max"]) == ("2026-01-01", "2026-07-19")
        outputs.append((item, receipt))
    (first_item, first_receipt), (second_item, second_receipt), (_, third_receipt) = outputs
    assert {key for key in first_item if first_item[key] != second_item[key]} == {
        "installer_sha256"
    }
    first, second = (item["capabilities"]["sitescore"] for item in (first_receipt, second_receipt))
    assert {key for key in first if first[key] != second[key]} == {"installer_sha256"}
    assert first_receipt["integrity"] != second_receipt["integrity"]
    # Same installation, same facts: the digest is what told the receipts apart.
    assert third_receipt == first_receipt
    assert "installer_sha256" not in _historical_receipt()["capabilities"]["sitescore"]


def test_query_sha256_binds_query_bounds_only_not_mutable_view_content() -> None:
    """Matching source version and bounds cannot prove identical row contents."""
    observed_at = datetime(2026, 10, 17, tzinfo=UTC)
    bounds = DataBounds(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 20, tzinfo=UTC), 1000)
    rows_a = _simulated_sitescore_rows(200)
    rows_b = copy.deepcopy(rows_a)
    rows_b[0]["realized_90d_net_revenue"] = float(rows_b[0]["realized_90d_net_revenue"]) + 1.0

    source_a = PostgresModelReadySource(
        _TemporalSiteScoreQueryClient(
            columns=SITESCORE.required_columns, rows=rows_a, observed_at=observed_at
        )
    )
    source_b = PostgresModelReadySource(
        _TemporalSiteScoreQueryClient(
            columns=SITESCORE.required_columns, rows=rows_b, observed_at=observed_at
        )
    )
    loaded_a = source_a.load(SITESCORE, bounds)
    loaded_b = source_b.load(SITESCORE, bounds)
    assert loaded_a.query_sha256 == loaded_b.query_sha256
    assert loaded_a.rows != loaded_b.rows
    assert [row["source_snapshot_ids"] for row in loaded_a.rows] == [
        row["source_snapshot_ids"] for row in loaded_b.rows
    ]
    # Neither aggregate receipt hash nor installation/source IDs prove row contents.
    inventory_a = _release(source_a).inventory(SITESCORE)
    inventory_b = _release(source_b).inventory(SITESCORE)
    assert inventory_a == inventory_b
    assert inventory_a["installer_sha256"] == inventory_b["installer_sha256"] == "b" * 64
    receipt_a = _simulated_receipt(source=source_a, observed_at=observed_at)
    receipt_b = _simulated_receipt(source=source_b, observed_at=observed_at)
    capability = receipt_a["capabilities"]["sitescore"]
    assert capability["measurement_status"] == "COMPLETE"
    assert capability["source_snapshot_sha256"] is not None
    assert receipt_a == receipt_b
    assert compute_receipt_sha256(receipt_a) == compute_receipt_sha256(receipt_b)

    # Another selection is another query, but the receipt covers the whole view
    # version and therefore says nothing about which rows a training run took.
    narrower = source_a.load(SITESCORE, replace(bounds, max_rows=199))
    assert narrower.query_sha256 != loaded_a.query_sha256
    assert (len(narrower.rows), len(loaded_a.rows)) == (199, 200)
    assert receipt_a["row_scope"] == "ENTIRE_VIEW_VERSION"
    assert _simulated_receipt(source=source_a, observed_at=observed_at) == receipt_a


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
                            "expectedDecisionVersion": 3,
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
                    json=_decide_payload(
                        decider,
                        tenant_id,
                        action=action,
                        expected_version=2,
                        # body.actor is mandatory, but persisted authorship stays principal.subject_id.
                        actor="spoofed-body-actor",
                    ),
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
                assert readback.json()["history"][-1]["actor"] == decider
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
        pytest.param("missing-body-actor", 422, "actor"),
        pytest.param("empty-body-actor", 422, "actor"),
        pytest.param("blank-approve-reason", 409, "requires a reason"),
        pytest.param("blank-reject-reason", 409, "requires a reason"),
        pytest.param(
            "missing-financial-result-on-approve",
            409,
            "GO requires the retained report's complete financial inputs and payback",
        ),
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
        target_report_id = reports[PRIMARY_TENANT].report_id
        if case == "missing-financial-result-on-approve":
            incomplete_cid = _seed_candidate(harness, PRIMARY_TENANT)
            incomplete_report = harness.sitescore(PRIMARY_TENANT).save_report(
                replace(
                    _sitescore_report(),
                    candidate_site_id=incomplete_cid,
                    buildout_capex=None,
                    payback_period=None,
                    payback_p50_months=None,
                )
            )
            target_report_id = incomplete_report.report_id
        with TestClient(app) as client:
            created = client.post(
                SITESCORE_DECISIONS_API,
                headers=_actor_headers(
                    submitter,
                    "expansion_user,site_reviewer",
                    PRIMARY_TENANT,
                    idempotency_key="idem-decide-setup",
                ),
                json=_submit_payload(target_report_id, submitter, PRIMARY_TENANT),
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
            action = "REJECT" if case == "blank-reject-reason" else "APPROVE"
            body = _decide_payload(actor, tenant, action=action, expected_version=2)

            if case == "missing-body-actor":
                body.pop("actor")
            elif case == "empty-body-actor":
                body["actor"] = ""
            elif case in {"blank-approve-reason", "blank-reject-reason"}:
                body["reason"] = "   "
            elif case == "missing-if-actor-match":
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
            detail = response.json()["detail"]
            if expected_status == 422 and isinstance(detail, list):
                assert any(expected_detail in str(err) for err in detail), detail
            else:
                assert expected_detail in str(detail)

        current = harness.decisions(PRIMARY_TENANT).get_decision(decision_id)
        assert current.status.value == "PENDING_REVIEW"
        assert current.version == 2
    finally:
        harness.close()


NETWORK_REVIEWS_API = "/api/v1/operator/network-reviews"


def test_network_ui_bound_decision_context_and_preconditions(tmp_path) -> None:
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        candidate_id = reports[PRIMARY_TENANT].candidate_site_id
        submitter = "ui-submitter-primary"
        decider = "ui-reviewer-primary"
        with TestClient(app) as client:
            sub_ctx = client.get(
                f"{NETWORK_REVIEWS_API}/candidates/{candidate_id}/submission-context",
                headers=_actor_headers(submitter, "expansion_user", PRIMARY_TENANT, include_actor_match=False),
            )
            assert sub_ctx.status_code == 200, sub_ctx.text
            submitted = client.post(
                f"{NETWORK_REVIEWS_API}/candidates/{candidate_id}/submit",
                headers=_actor_headers(
                    submitter,
                    "expansion_user",
                    PRIMARY_TENANT,
                    idempotency_key="idem-ui-submit",
                ),
                json={
                    **sub_ctx.json()["target"],
                    "submissionSummary": "Submitted via bound Network UI context",
                    "reviewerGroupId": "site_reviewer",
                    "expectedActorSubjectId": submitter,
                    "expectedTenantId": PRIMARY_TENANT,
                },
            )
            assert submitted.status_code == 200, submitted.text
            review_id = submitted.json()["review"]["decision_id"]

            dec_ctx = client.get(
                f"{NETWORK_REVIEWS_API}/{review_id}/decision-context",
                params={"candidateId": candidate_id},
                headers=_actor_headers(decider, "site_reviewer", PRIMARY_TENANT, include_actor_match=False),
            )
            assert dec_ctx.status_code == 200, dec_ctx.text
            ctx_body = dec_ctx.json()
            assert ctx_body["canDecide"] is True
            target = ctx_body["target"]
            assert set(target) == {
                "expectedCandidateId",
                "expectedCandidateDigest",
                "expectedDecisionVersion",
                "expectedReportId",
                "expectedReportVersion",
                "expectedApprovalId",
            }
            assert target["expectedDecisionVersion"] == 2

            base_body = {
                **target,
                "decision": "REJECT",
                "reason": "Independent reviewer rejected site after review",
                "conditions": "",
                "requiredData": [],
                "overrideAck": True,
                "expectedActorSubjectId": decider,
                "expectedTenantId": PRIMARY_TENANT,
            }
            dec_headers = _actor_headers(
                decider,
                "site_reviewer",
                PRIMARY_TENANT,
                idempotency_key="idem-ui-decide",
            )
            dec_headers["If-Match"] = f'W/"{target["expectedDecisionVersion"]}"'

            # Missing precondition header -> 428
            no_if_match = dict(dec_headers)
            no_if_match.pop("If-Match")
            resp = client.post(f"{NETWORK_REVIEWS_API}/{review_id}/decision", headers=no_if_match, json=base_body)
            assert resp.status_code == 428 and resp.json()["detail"] == "DECISION_PRECONDITIONS_REQUIRED"

            # Whitespace-only header calibration (network_reviews.py:171-178)
            for ws_header, ws_status, ws_detail in (
                ("Idempotency-Key", 428, "DECISION_PRECONDITIONS_REQUIRED"),
                ("If-Match", 409, "DECISION_VERSION_CONFLICT"),
                ("If-Actor-Match", 409, "ACTOR_CONTEXT_CONFLICT"),
            ):
                ws_headers = {**dec_headers, ws_header: "   "}
                if ws_header != "Idempotency-Key":
                    ws_headers["Idempotency-Key"] = f"idem-ui-ws-{ws_header}"
                ws_resp = client.post(
                    f"{NETWORK_REVIEWS_API}/{review_id}/decision",
                    headers=ws_headers,
                    json=base_body,
                )
                assert ws_resp.status_code == ws_status, (ws_header, ws_resp.text)
                assert ws_resp.json()["detail"] == ws_detail

            # Action-conditional policy errors -> 422 before write
            for bad_overrides in (
                {"reason": "too short"},
                {"decision": "WAIT", "conditions": ""},
                {"decision": "RETURN", "requiredData": []},
                {"decision": "REJECT", "overrideAck": False},
            ):
                bad_resp = client.post(
                    f"{NETWORK_REVIEWS_API}/{review_id}/decision",
                    headers={**dec_headers, "Idempotency-Key": f"idem-ui-bad-{bad_overrides}"},
                    json={**base_body, **bad_overrides},
                )
                assert bad_resp.status_code == 422, (bad_overrides, bad_resp.text)

            # Wrong expectedApprovalId -> 409 DECISION_CONTEXT_CONFLICT
            wrong_approval = client.post(
                f"{NETWORK_REVIEWS_API}/{review_id}/decision",
                headers={**dec_headers, "Idempotency-Key": "idem-ui-wrong-approval"},
                json={**base_body, "expectedApprovalId": "wrong-approval-id"},
            )
            assert wrong_approval.status_code == 409
            assert wrong_approval.json()["detail"] == "DECISION_CONTEXT_CONFLICT"

            # Still pending after every rejected attempt.
            still_pending = harness.decisions(PRIMARY_TENANT).get_decision(review_id)
            assert still_pending.status.value == "PENDING_REVIEW" and still_pending.version == 2

            # Positive bound decision -> version 3, consistent across both read endpoints.
            ok = client.post(
                f"{NETWORK_REVIEWS_API}/{review_id}/decision",
                headers=dec_headers,
                json=base_body,
            )
            assert ok.status_code == 200, ok.text
            assert ok.json()["review"]["decision_status"] == "REJECTED"
            assert ok.json()["review"]["version"] == 3

            ui_list = client.get(
                NETWORK_REVIEWS_API,
                headers=_actor_headers(decider, "site_reviewer", PRIMARY_TENANT, include_actor_match=False),
            )
            assert ui_list.status_code == 200, ui_list.text
            ui_row = next(r for r in ui_list.json()["reviews"] if r["id"] == review_id)
            assert ui_row["canonicalDecisionStatus"] == "REJECTED"

            native_read = client.get(
                f"{SITESCORE_DECISIONS_API}/{review_id}",
                headers=_actor_headers(decider, "site_reviewer", PRIMARY_TENANT, include_actor_match=False),
            )
            assert native_read.status_code == 200, native_read.text
            assert native_read.json()["decision_status"] == "REJECTED"
            assert native_read.json()["version"] == 3
    finally:
        harness.close()


def test_sitescore_step8_go_accepts_available_economics_assessment_without_legacy_fields(
    tmp_path,
) -> None:
    harness, app, _ = _sitescore_api_harness(tmp_path)
    try:
        candidate_id = _seed_candidate(harness, PRIMARY_TENANT)
        econ_report = harness.sitescore(PRIMARY_TENANT).save_report(
            replace(
                _sitescore_report(),
                candidate_site_id=candidate_id,
                buildout_capex=None,
                gross_margin_ratio=None,
                monthly_rent=None,
                payback_period=None,
                payback_p50_months=None,
                economics_assessment={"status": "available"},
            )
        )
        assert econ_report.has_financial_result is True
        with TestClient(app) as client:
            submitter = "econ-submitter"
            decider = "econ-reviewer"
            created = client.post(
                SITESCORE_DECISIONS_API,
                headers=_actor_headers(
                    submitter,
                    "expansion_user",
                    PRIMARY_TENANT,
                    idempotency_key="idem-econ-submit",
                ),
                json=_submit_payload(econ_report.report_id, submitter, PRIMARY_TENANT),
            )
            assert created.status_code == 201, created.text
            decision_id = created.json()["decision_id"]
            decided = client.post(
                f"{SITESCORE_DECISIONS_API}/{decision_id}/decision",
                headers=_actor_headers(decider, "site_reviewer", PRIMARY_TENANT),
                json=_decide_payload(decider, PRIMARY_TENANT, action="APPROVE", expected_version=2),
            )
            assert decided.status_code == 200, decided.text
            assert decided.json()["decision"]["decision_status"] == "APPROVED"
            assert decided.json()["decision"]["version"] == 3
    finally:
        harness.close()


def test_sitescore_step8_owner_enforces_clearance_module_and_candidate_listing_scope(
    tmp_path,
) -> None:
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        candidate_id = reports[PRIMARY_TENANT].candidate_site_id
        resolver = harness.bundle.network_review_resolver()
        service = resolver._factory(resolver._repository.load(PRIMARY_TENANT), PRIMARY_TENANT)
        owner = NetworkReviewSubmissionOwner(service)

        internal_actor = Principal(
            subject_id="internal-actor",
            roles=frozenset({Role.EXPANSION_USER, Role.SITE_REVIEWER}),
            scope=Scope(tenant_id=PRIMARY_TENANT, clearance=DataClassification.INTERNAL),
        )
        with pytest.raises(NetworkReviewRoleError, match="candidate classification outside actor clearance"):
            owner._candidate(candidate_id, internal_actor, action=Action.EXECUTE, module="sitescore")

        with TestClient(app) as client:
            http_internal = client.post(
                SITESCORE_DECISIONS_API,
                headers={
                    **_actor_headers(
                        "internal-http",
                        "expansion_user",
                        PRIMARY_TENANT,
                        idempotency_key="idem-internal-clearance",
                    ),
                    "x-clearance": "INTERNAL",
                },
                json=_submit_payload(reports[PRIMARY_TENANT].report_id, "internal-http", PRIMARY_TENANT),
            )
            assert http_internal.status_code == 403, http_internal.text

        only_operator_console = Principal(
            subject_id="console-only",
            roles=frozenset({Role.EXPANSION_USER, Role.SITE_REVIEWER}),
            scope=Scope(
                tenant_id=PRIMARY_TENANT,
                modules=frozenset({"operator_console"}),
                clearance=DataClassification.CONFIDENTIAL,
            ),
        )
        with pytest.raises(NetworkReviewRoleError, match="sitescore module outside actor scope"):
            owner._candidate(
                candidate_id, only_operator_console, action=Action.EXECUTE, module="sitescore"
            )

        only_sitescore = Principal(
            subject_id="sitescore-only",
            roles=frozenset({Role.EXPANSION_USER, Role.SITE_REVIEWER}),
            scope=Scope(
                tenant_id=PRIMARY_TENANT,
                modules=frozenset({"sitescore"}),
                clearance=DataClassification.CONFIDENTIAL,
            ),
        )
        with pytest.raises(NetworkReviewRoleError, match="operator module outside actor scope"):
            owner._candidate(
                candidate_id, only_sitescore, action=Action.APPROVE, module="operator_console"
            )

        out_of_region = Principal(
            subject_id="other-region-actor",
            roles=frozenset({Role.EXPANSION_USER, Role.SITE_REVIEWER}),
            scope=Scope(
                tenant_id=PRIMARY_TENANT,
                region_ids=frozenset({"other-region"}),
                clearance=DataClassification.CONFIDENTIAL,
            ),
        )
        for action in (Action.EXECUTE, Action.APPROVE):
            with pytest.raises(NetworkReviewRoleError, match="candidate listing outside actor scope"):
                owner._candidate(candidate_id, out_of_region, action=action, module="sitescore")
    finally:
        harness.close()


@pytest.mark.parametrize("tenant_id", [PRIMARY_TENANT, FOREIGN_TENANT])
def test_network_ui_submission_context_requires_execute_not_just_view(tmp_path, tenant_id) -> None:
    """Production route wiring uses EXECUTE for both submission-context and submit."""
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        candidate_id = reports[tenant_id].candidate_site_id
        path = f"{NETWORK_REVIEWS_API}/candidates/{candidate_id}"
        headers = _actor_headers("sim-view-approver", "executive", tenant_id,
                                 idempotency_key="sim-view-only-submit")
        with TestClient(app) as client:
            # executive can VIEW/APPROVE SiteScore but cannot EXECUTE it.
            assert client.get(NETWORK_REVIEWS_API, headers=headers).status_code == 200
            denied = client.get(path + "/submission-context", headers=headers)
            assert denied.status_code == 403, denied.text
            submitter = _actor_headers("sim-submit-author", "expansion_user", tenant_id)
            context = client.get(path + "/submission-context", headers=submitter)
            assert context.status_code == 200, context.text
            rejected = client.post(path + "/submit", headers=headers, json={
                **context.json()["target"],
                "expectedActorSubjectId": "sim-view-approver", "expectedTenantId": tenant_id,
                "submissionSummary": "SIMULATED view permission is not submission permission",
                "reviewerGroupId": "site_reviewer",
            })
            assert rejected.status_code == 403, rejected.text
        assert harness.decisions(tenant_id).list_decisions() == []
        assert harness.runtime.calls == []
    finally:
        harness.close()


@pytest.mark.parametrize("tenant_id", [PRIMARY_TENANT, FOREIGN_TENANT])
def test_network_ui_submit_does_not_grant_native_readback_scope(tmp_path, tenant_id) -> None:
    """Real shared owners: console-only submission is not a native read grant."""
    harness, _, reports = _sitescore_api_harness(tmp_path)
    try:
        report = reports[tenant_id]
        resolver = harness.bundle.network_review_resolver()
        service = resolver._factory(resolver._repository.load(tenant_id), tenant_id)
        owner = NetworkReviewSubmissionOwner(service)
        submitter = Principal(
            subject_id="console-only-submitter",
            roles=frozenset({Role.EXPANSION_USER}),
            scope=Scope(
                tenant_id=tenant_id,
                modules=frozenset({"operator_console"}),
                clearance=DataClassification.CONFIDENTIAL,
            ),
        )
        context = owner.context(candidate_id=report.candidate_site_id, principal=submitter)
        assert context["target"]["expectedReportId"] == report.report_id
        result = owner.submit(
            candidate_id=report.candidate_site_id,
            principal=submitter,
            target=context["target"],
            idempotency_key="sim-console-only-submit",
            correlation_id="sim-console-only-submit",
            submission_summary="SIMULATED console submission with separate native reader",
            reviewer_group_id="site_reviewer",
        )
        decision_id = result["records"]["decisionId"]
        for reader, allowed in (
            (submitter, False),
            (replace(submitter, scope=replace(submitter.scope, modules=frozenset({"sitescore"}))), True),
            (replace(submitter, scope=replace(submitter.scope, modules=frozenset({"operator_console", "sitescore"}))), True),
            (replace(submitter, scope=replace(submitter.scope, region_ids=frozenset({"outside-region"}), modules=frozenset({"sitescore"}))), False),
        ):
            if allowed:
                native = service.read_native_review(review_id=decision_id, principal=reader)
                assert native["report_id"] == report.report_id
                assert native["tenant_id"] == tenant_id
                assert native["version"] == 2
            else:
                with pytest.raises(NetworkReviewRoleError):
                    service.read_native_review(review_id=decision_id, principal=reader)
        # Reads and refused reads do not change the pending decision.
        assert harness.decisions(tenant_id).get_decision(decision_id).version == 2
    finally:
        harness.close()


@pytest.mark.parametrize(
    ("modules", "clearance", "role", "allowed"),
    [
        ({"sitescore"}, DataClassification.CONFIDENTIAL, Role.EXPANSION_USER, False),
        ({"operator_console"}, DataClassification.INTERNAL, Role.EXPANSION_USER, False),
        ({"operator_console"}, DataClassification.CONFIDENTIAL, Role.EXPANSION_USER, True),
        ({"operator_console", "sitescore"}, DataClassification.CONFIDENTIAL, Role.SITE_REVIEWER, True),
    ],
)
def test_execution_context_operator_entry_scope_contract(modules, clearance, role, allowed) -> None:
    """The production Operator VIEW guard is distinct from native report scope.

    This covers only its shared permission decision; the UUID/Intake/result
    repository checks and actual auth audit are not replaced or simulated here.
    """
    principal = Principal(
        subject_id="11111111-1111-4111-8111-111111111111",
        roles=frozenset({role}),
        scope=Scope(tenant_id=PRIMARY_TENANT, modules=frozenset(modules), clearance=clearance),
    )
    resource = ResourceDescriptor(
        type="sitescore", tenant_id=PRIMARY_TENANT, module="operator_console",
        data_classification=DataClassification.CONFIDENTIAL,
    )
    assert operator_permission_decision(principal, resource, Action.VIEW).allowed is allowed


@pytest.mark.parametrize("tenant_id", [PRIMARY_TENANT, FOREIGN_TENANT])
def test_bound_submission_preserves_original_report_pin_across_new_report(tmp_path, tenant_id) -> None:
    """A saved old context must fail CAS, not silently submit the later report."""
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        first = reports[tenant_id]
        path = f"{NETWORK_REVIEWS_API}/candidates/{first.candidate_site_id}"
        headers = _actor_headers("sim-pinned-submitter", "expansion_user", tenant_id,
                                 idempotency_key="sim-pinned-submit")
        with TestClient(app) as client:
            response = client.get(path + "/submission-context", headers=headers)
            assert response.status_code == 200, response.text
            original = response.json()["target"]
            assert original["expectedReportId"] == original["expectedLatestReportId"] == first.report_id
            assert original["expectedReportVersion"] == original["expectedLatestReportVersion"] == first.report_version
            later = harness.sitescore(tenant_id).save_report(
                replace(first, report_id="", report_version=0, model_version="SIMULATED-later-model")
            )
            assert later.report_id != first.report_id and later.report_version > first.report_version
            rejected = client.post(path + "/submit", headers=headers, json={
                **original, "expectedActorSubjectId": "sim-pinned-submitter", "expectedTenantId": tenant_id,
                "submissionSummary": "Submit only the original bound report",
                "reviewerGroupId": "site_reviewer",
            })
            assert rejected.status_code == 409, rejected.text
            assert rejected.json()["detail"] == "SUBMISSION_CONTEXT_CONFLICT"
            assert harness.decisions(tenant_id).list_decisions() == []
            current = client.get(path + "/submission-context", headers=headers)
            assert current.status_code == 200, current.text
            # A newly fetched target could legitimately select latest. The
            # handback must compare BOTH pairs to its original pin before POST;
            # server CAS is not a promise that any newly fetched target is old.
            assert current.json()["target"]["expectedReportId"] == later.report_id
            assert current.json()["target"]["expectedLatestReportId"] == later.report_id
            assert harness.runtime.calls == []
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
                        "decision_version": 3,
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
                        "decision_version": 3,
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


def _build_governance_runner(
    http: _GovernancePreflightHttp, *, document: dict | None = None
) -> JourneyRunner:
    document = copy.deepcopy(document or _preflight_governance_scope())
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


def _produce_canonical_step8_sources(tmp_path) -> tuple[dict[str, object], dict[str, object]]:
    """Produce version-3 decisions via Step 8 and resolve them through the formal source owner."""
    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        with TestClient(app) as client:
            for tenant_id, action in (
                (PRIMARY_TENANT, "APPROVE"),
                (FOREIGN_TENANT, "REJECT"),
            ):
                submitter = f"step9-submitter-{tenant_id[:8]}"
                decider = f"step9-reviewer-{tenant_id[:8]}"
                created = client.post(
                    SITESCORE_DECISIONS_API,
                    headers=_actor_headers(
                        submitter,
                        "expansion_user",
                        tenant_id,
                        idempotency_key=f"idem-step9-sub-{tenant_id[:8]}",
                    ),
                    json=_submit_payload(reports[tenant_id].report_id, submitter, tenant_id),
                )
                assert created.status_code == 201, created.text
                decision_id = created.json()["decision_id"]
                decided = client.post(
                    f"{SITESCORE_DECISIONS_API}/{decision_id}/decision",
                    headers=_actor_headers(decider, "site_reviewer", tenant_id),
                    json=_decide_payload(decider, tenant_id, action=action, expected_version=2),
                )
                assert decided.status_code == 200, decided.text
                assert decided.json()["decision"]["version"] == 3
                persisted = harness.decisions(tenant_id).get_decision(decision_id)
                assert persisted.version == 3
                assert [t.version for t in persisted.history] == [2, 3]
                assert persisted.history[0].action == "submit"
                events = harness.bundle.audit_log.list_resource_events(
                    tenant_id=tenant_id,
                    resource=f"sitescore/decision/{decision_id}",
                    event_type="sitescore.decision.v1",
                )
                create_events = [e for e in events if e.action == "create"]
                assert len(create_events) == 1
                assert create_events[0].metadata.get("version") == 1

        factory = GeneralSiteScoreExportFactory(
            harness.bundle,
            audit_log=harness.bundle.audit_log,
            evidence_store=harness.bundle.evidence_store,
            queue=harness.bundle.job_queue,
        )
        resolved: list[dict[str, object]] = []
        for tenant_id in (PRIMARY_TENANT, FOREIGN_TENANT):
            preview = GeneralSiteScoreEvidencePreview(factory(tenant_id))
            # Single auditor/compliance_officer or clearance below CONFIDENTIAL fails closed.
            for denied_roles, clearance in (
                (frozenset({Role.AUDITOR}), DataClassification.HIGHLY_RESTRICTED),
                (frozenset({Role.COMPLIANCE_OFFICER}), DataClassification.HIGHLY_RESTRICTED),
                (
                    frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
                    DataClassification.INTERNAL,
                ),
            ):
                with pytest.raises(SiteScoreEvidenceDenied):
                    preview.sources(
                        Principal(
                            subject_id=f"denied-exporter-{tenant_id[:8]}",
                            roles=denied_roles,
                            scope=Scope(tenant_id=tenant_id, clearance=clearance),
                        )
                    )
            # CONFIDENTIAL is allowed on sources(), but ledger observer_coverage
            # requires HIGHLY_RESTRICTED to be complete for Step 9 preflight.
            conf_principal = Principal(
                subject_id=f"confidential-exporter-{tenant_id[:8]}",
                roles=frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
                scope=Scope(tenant_id=tenant_id, clearance=DataClassification.CONFIDENTIAL),
            )
            conf_sources = preview.sources(conf_principal)
            assert len(conf_sources) == 1 and conf_sources[0]["decision_version"] == 3
            conf_coverage = ledger_observer_coverage(conf_principal)
            assert conf_coverage["covers_all_classifications"] is False
            assert conf_coverage["complete"] is False
            sources_by_combo = []
            for allowed_roles in (
                frozenset({Role.AUDITOR, Role.SITE_REVIEWER}),
                frozenset({Role.COMPLIANCE_OFFICER, Role.SITE_REVIEWER}),
            ):
                exporter = Principal(
                    subject_id=f"exporter-{tenant_id[:8]}",
                    roles=allowed_roles,
                    scope=Scope(
                        tenant_id=tenant_id,
                        clearance=DataClassification.HIGHLY_RESTRICTED,
                    ),
                )
                assert ledger_observer_coverage(exporter)["complete"] is True
                srcs = preview.sources(exporter)
                assert len(srcs) == 1 and srcs[0]["decision_version"] == 3
                sources_by_combo.append(srcs[0])
            assert sources_by_combo[0] == sources_by_combo[1]
            resolved.append(sources_by_combo[0])
        return resolved[0], resolved[1]
    finally:
        harness.close()


@pytest.mark.parametrize(
    "window_mode",
    [
        pytest.param("interior-window", id="interior-window"),
        pytest.param("exact-window-boundary", id="exact-window-boundary"),
    ],
)
def test_governance_preflight_source_readback_accepts_valid_and_exact_window_boundary(
    tmp_path, window_mode
) -> None:
    home_src, foreign_src = _produce_canonical_step8_sources(tmp_path)
    p_start = datetime.fromisoformat(str(home_src["period_start"]).replace("Z", "+00:00"))
    p_end = datetime.fromisoformat(str(home_src["period_end"]).replace("Z", "+00:00"))
    if window_mode == "interior-window":
        date_from = (p_start - timedelta(days=1)).isoformat()
        date_to = (p_end + timedelta(days=1)).isoformat()
    else:
        date_from = p_start.isoformat()
        date_to = p_end.isoformat()

    document = _preflight_governance_scope()
    gov = document["journeys"]["governance"]
    gov["records"]["evidence_decision_id"] = home_src["decision_id"]
    gov["foreign_records"]["evidence_decision_id"] = foreign_src["decision_id"]
    export_body = gov["writes"]["export_evidence_package"]["body"]
    export_body["decisionId"] = home_src["decision_id"]
    export_body["expectedDecisionVersion"] = home_src["decision_version"]
    export_body["dateFrom"] = date_from
    export_body["dateTo"] = date_to

    def _bind_real_sources(state: dict) -> None:
        state["snapshot"]["decisions"][0]["id"] = home_src["decision_id"]
        state["home_sources"]["sources"] = [copy.deepcopy(home_src)]
        state["foreign_sources"]["sources"] = [copy.deepcopy(foreign_src)]

    http = _GovernancePreflightHttp(mutate=_bind_real_sources)
    runner = _build_governance_runner(http, document=document)
    payload = runner.read_record()
    assert payload is not None
    check = next(c for c in runner.result.checks if c["name"] == "read:governance_history")
    assert check["ok"] is True, check["detail"]
    captured = runner.result.captured["exporter_read"]
    assert captured["decision_id"] == home_src["decision_id"]
    assert captured["decision_version"] == 3
    assert captured["candidate_id"] == home_src["candidate_id"]
    assert captured["source_digest"] == home_src["source_digest"]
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
            lambda s: _set_source_field(s, "home_sources", "decision_version", 4),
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


def test_governance_step9_canonical_pending_projection_and_primary_rbac(tmp_path) -> None:
    exec_principal = Principal(
        subject_id="sole-exec",
        roles=frozenset({Role.EXECUTIVE}),
        scope=Scope(tenant_id=PRIMARY_TENANT),
    )
    ops_principal = Principal(
        subject_id="ops-mgr",
        roles=frozenset({Role.OPERATIONS_MANAGER}),
        scope=Scope(tenant_id=PRIMARY_TENANT),
    )
    assert rbac_allows(exec_principal, "intervention", Action.APPROVE) is False
    assert rbac_allows(ops_principal, "intervention", Action.APPROVE) is True

    harness, app, reports = _sitescore_api_harness(tmp_path)
    try:
        with TestClient(app) as client:
            created = client.post(
                SITESCORE_DECISIONS_API,
                headers=_actor_headers(
                    "gov-submitter",
                    "expansion_user",
                    PRIMARY_TENANT,
                    idempotency_key="idem-gov-pending",
                ),
                json=_submit_payload(
                    reports[PRIMARY_TENANT].report_id, "gov-submitter", PRIMARY_TENANT
                ),
            )
            assert created.status_code == 201, created.text
            decision_id = created.json()["decision_id"]

            ops_headers = _actor_headers(
                "ops-mgr",
                "operations_manager",
                PRIMARY_TENANT,
                include_actor_match=False,
            )
            snapshot = client.get("/api/v1/operator/governance/snapshot", headers=ops_headers)
            assert snapshot.status_code == 200, snapshot.text
            pending = [
                row
                for row in snapshot.json()["approvals"]
                if row.get("status") == "pending"
                and decision_id in json.dumps(row)
            ]
            assert len(pending) == 1, snapshot.json()["approvals"]
            approval_id = pending[0]["id"]

            # Pending canonical projection passes snapshot readback but is refused by /governance/decisions.
            refused = client.post(
                "/api/v1/operator/governance/decisions",
                headers=ops_headers,
                json={
                    "approvalId": approval_id,
                    "action": "approve",
                    "reason": "SIMULATED governance check",
                },
            )
            assert refused.status_code == 409, refused.text
            assert "canonical decision endpoint" in refused.json()["detail"]

            # Sole executive lacks intervention:APPROVE.
            exec_refused = client.post(
                "/api/v1/operator/governance/decisions",
                headers=_actor_headers(
                    "sole-exec",
                    "executive",
                    PRIMARY_TENANT,
                    include_actor_match=False,
                ),
                json={
                    "approvalId": approval_id,
                    "action": "approve",
                    "reason": "SIMULATED governance check",
                },
            )
            assert exec_refused.status_code == 403, exec_refused.text
    finally:
        harness.close()


def test_runtime_isolation_hides_inherited_store_and_restores_outer_binding(tmp_path) -> None:
    """Sentinels stand in for a worker that already has a store and auth bound."""
    outer = {"_bound_persistence": object(), "_bound_audit_log": object(), "_default_boundary": object()}
    shared = tmp_path / "shared"
    shared.mkdir()
    with pytest.MonkeyPatch.context() as worker:
        for name, value in outer.items():
            worker.setattr(security_dependencies, name, value)
        worker.setenv("ODP_PERSISTENCE", "durable")
        worker.setenv("ODP_DB_PATH", str(shared / "store.sqlite"))
        worker.setenv("ODP_AUTH_ISSUER", "https://issuer.sentinel.invalid")
        with pytest.MonkeyPatch.context() as isolated:
            _isolate_runtime_bindings(isolated)
            # Builds a bundle from the environment; no auth input means no boundary.
            assert security_dependencies.default_boundary() is None
            assert "ODP_DB_PATH" not in os.environ
        assert os.environ["ODP_PERSISTENCE"] == "durable"
        assert {name: getattr(security_dependencies, name) for name in outer} == outer
    assert list(shared.iterdir()) == []


# Runs in a clean interpreter: main.py builds an app at import time, so guards
# and settings must exist before that import, which no in-process fixture can
# guarantee once another test in the worker has imported it.
_MOUNT_PROBE = """
import json, socket, sys
sys.path.insert(0, sys.argv[1])
attempts = []
def deny(kind):
    def blocked(*args, **kwargs):
        attempts.append(kind)
        raise AssertionError("API composition must stay offline")
    return blocked
socket.getaddrinfo = deny("dns")
socket.socket.connect = deny("connect")
socket.socket.connect_ex = deny("connect_ex")
for call in (lambda: socket.create_connection(("guard.sentinel.invalid", 443)),
             lambda: socket.socket().connect(("127.0.0.1", 9))):
    try:
        call()
    except AssertionError:
        pass
guard_self_check, attempts[:] = list(attempts), []

from shared.infrastructure import persistence
built = []
real_build = persistence.build_persistence
def recording_build(*args, **kwargs):
    bundle = real_build(*args, **kwargs)
    built.append(bundle)
    return bundle
persistence.build_persistence = recording_build

preloaded = "apps.api.oday_api.main" in sys.modules
from apps.api.oday_api import main
from apps.api.oday_api.security import dependencies
from fastapi.testclient import TestClient
from tests.intake_workflow_fixture import SyntheticIntakeWorkflowPolicy
import mlflow.telemetry.client as telemetry

import_app = main.app
app = main.create_app(assisted_intake_workflow_policy=SyntheticIntakeWorkflowPolicy())
sample = "00000000-0000-4000-8000-000000000001"
wrong = [("POST", f"/api/v1/listings/intakes/{sample}/promotion-requests"),
         ("GET", f"/api/v1/listings/intakes/{sample}/promotion-decision"),
         ("GET", f"/api/v1/listings/promotion-decisions/{sample}"),
         ("POST", f"/api/v1/listings/promotion-decisions/{sample}/actions/review"),
         ("GET", f"/api/v1/listings/jobs/{sample}/receipt")]
with TestClient(app) as client:
    wrong_status = [client.request(method, path).status_code for method, path in wrong]
print("MOUNT_PROBE " + json.dumps({
    "main_preloaded": preloaded,
    "guard_self_check": guard_self_check,
    "network_attempts": attempts,
    "bundles": [[b.mode, b.engine is None] for b in built],
    "apps_use_bundles": [import_app.state.persistence is built[0], app.state.persistence is built[-1]],
    "bound_is_last": dependencies._bound_persistence is built[-1],
    "provider_modes": [import_app.state.provider_mode, app.state.provider_mode],
    "require_live_data": [import_app.state.require_live_data, app.state.require_live_data],
    "telemetry_off": telemetry.is_telemetry_disabled() and telemetry._MLFLOW_TELEMETRY_CLIENT is None,
    "wrong_status": wrong_status,
    # FastAPI 0.138 wraps included routers, so read the generated OpenAPI schema.
    "mounted": sorted([method.upper(), path] for path, item in app.openapi()["paths"].items()
                      for method in item if method in {"get", "post", "put", "patch", "delete"}),
}))
"""


def test_assisted_intake_promotion_and_job_receipt_mounted_paths_have_no_listings_prefix(
    tmp_path, monkeypatch
) -> None:
    # The worker "inherits" a shared store, remote MLflow and live auth; the
    # child must see none of them. Its cwd is private to expose relative writes.
    shared, work = tmp_path / "shared", tmp_path / "work"
    shared.mkdir()
    work.mkdir()
    monkeypatch.setenv("ODP_PERSISTENCE", "durable")
    monkeypatch.setenv("ODP_DB_PATH", str(shared / "store.sqlite"))
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "https://tracking.sentinel.invalid")
    monkeypatch.setenv("ODP_AUTH_ISSUER", "https://issuer.sentinel.invalid")
    names = ("_bound_persistence", "_bound_audit_log", "_default_boundary")
    outer = {name: object() for name in names}
    for name, value in outer.items():
        monkeypatch.setattr(security_dependencies, name, value)

    env, home, xdg = _clean_subprocess_env(tmp_path / "mount", flags="true")
    env |= {
        "ODP_PERSISTENCE": "memory",
        "ODP_EXTERNAL_PROVIDER_MODE": "fixture",
        "MLFLOW_TRACKING_URI": f"sqlite:///{work / 'mlflow.sqlite'}",
        "MLFLOW_REGISTRY_URI": f"sqlite:///{work / 'mlflow.sqlite'}",
        "TMPDIR": str(work),
    }
    proc = subprocess.run(
        [sys.executable, "-c", _MOUNT_PROBE, _REPO_ROOT],
        cwd=work, env=env, text=True, capture_output=True, check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    result = json.loads(
        next(line for line in proc.stdout.splitlines() if line.startswith("MOUNT_PROBE "))
        .removeprefix("MOUNT_PROBE ")
    )
    assert result["main_preloaded"] is False
    assert result["guard_self_check"] == ["dns", "connect"]
    assert result["network_attempts"] == []
    # One build while importing main, one for the explicit create_app().
    assert result["bundles"] == [["memory", True], ["memory", True]]
    assert result["apps_use_bundles"] == [True, True]
    assert result["bound_is_last"] is True
    assert result["provider_modes"] == ["fixture", "fixture"]
    assert result["require_live_data"] == [False, False]
    assert result["telemetry_off"] is True

    expected = {
        ("POST", "/api/v1/intakes/{intake_id}/promotion-requests"),
        ("GET", "/api/v1/intakes/{intake_id}/promotion-decision"),
        ("GET", "/api/v1/promotion-decisions/{promotion_decision_id}"),
        ("POST", "/api/v1/promotion-decisions/{promotion_decision_id}/actions/review"),
        ("GET", "/api/v1/jobs/{job_id}/receipt"),
    }
    wrong = {
        (method, path.replace("/api/v1/", "/api/v1/listings/", 1)) for method, path in expected
    }
    mounted = {tuple(item) for item in result["mounted"]}
    assert expected <= mounted
    assert wrong.isdisjoint(mounted)
    assert result["wrong_status"] == [404] * 5

    assert list(shared.iterdir()) == []
    assert list(home.rglob("*")) == list(xdg.rglob("*")) == []
    assert {name: getattr(security_dependencies, name) for name in names} == outer


def _install_tracing_sentinels(mp, tmp_path):
    """Give the process tracing state of its own; return a function reading it back."""
    from mlflow.entities.trace_location import MlflowExperimentLocation
    from mlflow.tracing import config as tracing_config
    from mlflow.tracing import provider as tracing
    from mlflow.tracing.processor.otel import OtelSpanProcessor
    from mlflow.tracing.utils.once import Once
    from mlflow.tracking._model_registry import utils as registry_utils
    from mlflow.tracking._tracking_service import utils as tracking_utils
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    # MLflow retires its own processors on reset, so a live exporter is part of
    # the state: putting the same provider object back would not revive it.
    exporters = []
    for owner, name, once in (
        (tracing.provider, "_isolated_tracer_provider", "_isolated_tracer_provider_once"),
        (trace, "_TRACER_PROVIDER", "_global_provider_init_once"),
    ):
        exporter = InMemorySpanExporter()
        outer_provider = TracerProvider(shutdown_on_exit=False)
        outer_provider.add_span_processor(OtelSpanProcessor(exporter, export_metrics=False))
        exporters.append((exporter, outer_provider))
        mp.setattr(owner, name, outer_provider)
        done = Once()
        done._done = True
        mp.setattr(tracing.provider, once, done)
    destinations = tracing._MLFLOW_TRACE_USER_DESTINATION
    mp.setattr(destinations, "_global_value", MlflowExperimentLocation("outer-global"))
    # A fresh ContextVar, so the worker's own context-local value is never touched.
    mp.setattr(destinations, "_context_local_value", ContextVar("outer", default=None))
    destinations._context_local_value.set(MlflowExperimentLocation("outer-context"))
    mp.setattr(
        tracing_config,
        "_MLFLOW_TRACING_CONFIG",
        tracing_config.TracingConfig(span_processors=[lambda span: None]),
    )
    outer_uri = f"sqlite:///{tmp_path / 'outer.sqlite'}"
    mp.setattr(tracking_utils, "_tracking_uri", outer_uri)
    mp.setattr(registry_utils, "_registry_uri", outer_uri)
    mp.setenv("MLFLOW_TRACKING_URI", outer_uri)
    mp.setenv("MLFLOW_REGISTRY_URI", outer_uri)

    def tracing_state():
        config = tracing_config.get_config()
        return {
            "isolated_provider": tracing.provider._isolated_tracer_provider,
            "global_provider": trace._TRACER_PROVIDER,
            "isolated_once": tracing.provider._isolated_tracer_provider_once._done,
            "global_once": tracing.provider._global_provider_init_once._done,
            "global_destination": destinations._global_value,
            "context_destination": destinations._context_local_value.get(),
            "config": config,
            "span_processors": list(config.span_processors),
            "exporters_stopped": [exporter._stopped for exporter, _ in exporters],
        }

    def uri_state():
        return (
            tracking_utils._tracking_uri,
            registry_utils._registry_uri,
            os.environ.get("MLFLOW_TRACKING_URI"),
            os.environ.get("MLFLOW_REGISTRY_URI"),
        )

    def close():
        for _exporter, outer_provider in exporters:
            outer_provider.shutdown()

    return tracing_state, uri_state, close


@pytest.mark.parametrize("default_provider_mode", ["true", "false"])
@pytest.mark.parametrize("outcome", ["success", "exception"])
def test_offline_learninghub_preserves_outer_tracing_state(
    outcome, default_provider_mode, tmp_path, request
) -> None:
    """Sentinels stand in for a worker that already configured MLflow tracing."""

    class _CaseFailed(Exception):
        pass

    with pytest.MonkeyPatch.context() as worker:
        worker.setenv("MLFLOW_USE_DEFAULT_TRACER_PROVIDER", default_provider_mode)
        tracing_state, uri_state, close = _install_tracing_sentinels(worker, tmp_path)
        try:
            before, uris_before = tracing_state(), uri_state()
            assert before["exporters_stopped"] == [False, False]
            uri = f"sqlite:///{tmp_path / 'mlflow.sqlite'}"

            def use_factory():
                with (
                    pytest.MonkeyPatch.context() as isolated,
                    _offline_learninghub(tmp_path, isolated, request.node) as build_service,
                ):
                    # The real tracking and registry stores, not just their URIs.
                    client = build_service().registry.client
                    client.create_registered_model("sentinel-model")
                    run = client.create_run(client.create_experiment("sentinel-experiment"))
                    assert client.get_run(run.info.run_id).info.run_id == run.info.run_id
                    assert uri_state() == (uri,) * 4
                    assert tracing_state() == before
                    if outcome == "exception":
                        raise _CaseFailed

            if outcome == "exception":
                with pytest.raises(_CaseFailed):
                    use_factory()
            else:
                use_factory()
            assert tracing_state() == before
            assert uri_state() == uris_before
        finally:
            close()
    assert (tmp_path / "mlflow.sqlite").is_file()
    assert not (tmp_path / "outer.sqlite").exists()


# Installed through PYTHONPATH, so it is active before pytest, a plugin, or a
# repo module can import mlflow. It records every attempt, including swallowed ones.
_OFFLINE_SITECUSTOMIZE = """
import os, socket
def _deny(kind):
    def blocked(*args, **kwargs):
        with open(os.environ["OFFLINE_SENTINEL_LOG"], "a") as log:
            log.write(kind + "\\n")
        raise OSError("offline sentinel")
    return blocked
socket.getaddrinfo = _deny("dns")
socket.socket.connect = _deny("connect")
socket.socket.connect_ex = _deny("connect_ex")
with open(os.environ["OFFLINE_SENTINEL_LOG"], "a") as log:
    log.write("installed\\n")
"""


def _run_offline_child(case_root, args, *, flags, extra_env=None):
    """Run one clean non-CI interpreter; return it with its network log and files."""
    env, home, xdg = _clean_subprocess_env(case_root, flags=flags)
    guard = case_root / "guard"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text(_OFFLINE_SITECUSTOMIZE, encoding="utf-8")
    log = case_root / "network.log"
    env |= {"PYTHONPATH": str(guard), "OFFLINE_SENTINEL_LOG": str(log), **(extra_env or {})}
    proc = subprocess.run(
        [sys.executable, *args],
        cwd=_REPO_ROOT, env=env, text=True, capture_output=True, check=False,
    )
    events = log.read_text(encoding="utf-8").split()
    assert events[:1] == ["installed"]
    attempts = [event for event in events if event != "installed"]
    config_files = [path for root in (home, xdg) for path in root.rglob("*") if path.is_file()]
    return proc, attempts, config_files


def test_unprotected_mlflow_import_is_visible_to_the_offline_sentinel(tmp_path) -> None:
    """Control: without tests.conftest, false flags do start telemetry here.

    Otherwise the empty logs and directories asserted below would prove nothing.
    """
    probe = (
        "import mlflow.telemetry.client as tc; client = tc.get_telemetry_client(); "
        "assert client is not None; client.activate(); client._config_thread.join(30)"
    )
    proc, attempts, config_files = _run_offline_child(tmp_path / "control", ["-c", probe], flags="false")
    assert proc.returncode == 0, proc.stderr
    assert [path.name for path in config_files] == ["telemetry.json"]
    assert attempts


_TELEMETRY_FLAGS = [
    pytest.param(None, None, id="flags-unset"),
    pytest.param("false", None, id="flags-false"),
    # MLflow's private switch outranks both flags, so it must not survive either.
    pytest.param("false", {"_MLFLOW_TESTING_TELEMETRY": "true"}, id="flags-false-testing-switch"),
]


@pytest.mark.parametrize(("flags", "extra_env"), _TELEMETRY_FLAGS)
@pytest.mark.parametrize("route", ["pytest-run", "pytest-plugin-collect", "direct-import"])
def test_mlflow_first_import_telemetry_isolation_in_clean_non_ci_subprocess(
    route, flags, extra_env, tmp_path
) -> None:
    import xml.etree.ElementTree as ET

    root = tmp_path / "child"
    junit = root / "junit.xml"
    pytest_args = ["-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={root / 'basetemp'}"]
    if route == "pytest-run":
        # Normal pytest startup, then the real SQLite train/register path.
        args = [
            *pytest_args,
            f"--junitxml={junit}",
            "tests/models/test_model_ready_receipt.py",
            "tests/models/test_model_ready_geo_contracts.py",
            "-k",
            "test_complete_simulated_release_evidence_leaves_sitescore_disabled",
        ]
    elif route == "pytest-plugin-collect":
        # ``-p`` imports this module before pytest loads any conftest.
        args = [
            *pytest_args,
            "--collect-only",
            "-p",
            "tests.models.test_model_ready_receipt",
            "tests/integration/test_model_training_release.py",
            "-k",
            "sitescore",
        ]
    else:
        probe = (
            "import json, os, sys; sys.path.insert(0, sys.argv[1]); "
            "import tests.models.test_model_ready_receipt as m; "
            "import mlflow.telemetry.client as tc; "
            "import mlflow.telemetry.installation_id as iid; "
            "print(json.dumps({"
            "'pre_disable': m._PRE_IMPORT_MLFLOW_DISABLE_TELEMETRY, "
            "'pre_dnt': m._PRE_IMPORT_DO_NOT_TRACK, "
            "'preloaded': m._MLFLOW_PRELOADED_BEFORE_MODULE, "
            "'flags': [os.environ.get('MLFLOW_DISABLE_TELEMETRY'), os.environ.get('DO_NOT_TRACK')], "
            "'disabled': tc.is_telemetry_disabled(), "
            "'client_none': tc._MLFLOW_TELEMETRY_CLIENT is None, "
            "'cache_none': iid._INSTALLATION_ID_CACHE is None"
            "}))"
        )
        args = ["-c", probe, _REPO_ROOT]

    proc, attempts, config_files = _run_offline_child(root, args, flags=flags, extra_env=extra_env)
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert attempts == []
    assert config_files == []

    if route == "pytest-run":
        cases = list(ET.parse(junit).getroot().iter("testcase"))
        assert len(cases) == 1
        assert [child.tag for child in cases[0] if child.tag != "properties"] == []
        props = {p.attrib["name"]: p.attrib["value"] for p in cases[0].iter("property")}
        assert props["mlflow_preloaded_before_module"] == "false"
        assert props["pre_import_mlflow_disable_telemetry"] == "true"
        assert props["pre_import_do_not_track"] == "true"
        assert props["mlflow_telemetry_disabled"] == "true"
        assert props["mlflow_telemetry_client_is_none"] == "true"
        assert props["offline_network_attempts"] == "0"
        assert props["offline_service_count"] == "1"
    elif route == "direct-import":
        assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
            "pre_disable": flags,
            "pre_dnt": flags,
            "preloaded": False,
            "flags": ["true", "true"],
            "disabled": True,
            "client_none": True,
            "cache_none": True,
        }


_LIVE_MODE_SETTINGS = [
    pytest.param({"ODP_REQUIRE_LIVE_DATA": "true"}, id="require-live-data"),
    pytest.param({"ODP_PRODUCT_MODE": "production"}, id="product-mode"),
    pytest.param({"ODP_DEPLOY_ENV": "production"}, id="deploy-production"),
    pytest.param({"ODP_DEPLOY_ENV": "staging"}, id="deploy-staging"),
    pytest.param(
        {
            "ODP_REQUIRE_LIVE_DATA": "true",
            "ODP_PRODUCT_MODE": "production",
            "ODP_DEPLOY_ENV": "production",
        },
        id="combined",
    ),
]


@pytest.mark.parametrize("inherited", _LIVE_MODE_SETTINGS)
def test_release_plugin_hides_inherited_live_mode_only_for_sitescore_cases(
    inherited, request
) -> None:
    original_service = release_regression.LearningHubService
    plugin = _offline_sitescore_release_regression.__wrapped__

    def as_request(test_name):
        return SimpleNamespace(
            module=release_regression,
            node=SimpleNamespace(name=test_name),
            getfixturevalue=request.getfixturevalue,
        )

    with pytest.MonkeyPatch.context() as worker:
        for name, value in inherited.items():
            worker.setenv(name, value)
        # Control: this is where the selection stopped before the isolation.
        with pytest.raises(LearningHubRuntimeConfigurationError, match="durable repository"):
            release_regression._promotion_application()

        with pytest.MonkeyPatch.context() as unselected:
            plugin(as_request("test_avm_promotion"), unselected)
            assert {name: os.environ.get(name) for name in inherited} == inherited
            assert release_regression.LearningHubService is original_service

        with pytest.MonkeyPatch.context() as selected:
            plugin(as_request("test_sitescore_promotion"), selected)
            assert not set(inherited) & set(os.environ)
            # The original case: it fails unless promote() itself refuses.
            release_regression.test_sitescore_promotion_blocks_all_release_types_with_zero_side_effects(
                "shadow", "model-review-board", "reviewer-17", None
            )
        assert {name: os.environ.get(name) for name in inherited} == inherited
        assert release_regression.LearningHubService is original_service


def test_release_plugin_selection_reaches_the_gate_under_inherited_live_mode(tmp_path) -> None:
    """The documented ``-p`` route, including a case that sets its own production env."""
    import xml.etree.ElementTree as ET

    root = tmp_path / "child"
    junit = root / "junit.xml"
    proc, attempts, config_files = _run_offline_child(
        root,
        [
            "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={root / 'basetemp'}",
            f"--junitxml={junit}", "-p", "tests.models.test_model_ready_receipt",
            "tests/integration/test_model_training_release.py", "-k", "sitescore_promotion and shadow",
        ],
        flags="true",
        extra_env=_LIVE_MODE_SETTINGS[-1].values[0],
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert attempts == config_files == []
    cases = list(ET.parse(junit).getroot().iter("testcase"))
    assert sorted(case.attrib["name"].partition("[")[0] for case in cases) == [
        "test_sitescore_promotion_blocks_all_release_types_with_zero_side_effects",
        "test_sitescore_promotion_blocks_all_release_types_with_zero_side_effects",
        "test_sitescore_promotion_cli_fails_closed_with_zero_side_effects",
    ]
    assert [child.tag for case in cases for child in case if child.tag != "properties"] == []


@contextmanager
def _libpq_sentinel():
    """A loopback port that records, then drops, every connection it receives."""
    listener = socket.create_server(("127.0.0.1", 0))
    hits = []

    def serve():
        while True:
            try:
                peer, _address = listener.accept()
            except OSError:
                return
            hits.append("connected")
            peer.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1], hits
    finally:
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        thread.join(10)


def _inherited_pg_settings():
    return {name: value for name, value in os.environ.items() if name.startswith("PG")}


@pytest.mark.parametrize(
    ("sources", "outcome"),
    [
        (("address",), "success"),
        (("service",), "success"),
        (("address", "service"), "exception"),
    ],
    ids=["hostaddr", "service-file", "both-with-exception"],
)
def test_ephemeral_pg16_ignores_inherited_libpq_endpoint(sources, outcome, tmp_path) -> None:
    """Creation, inventory, CLI children and cleanup stay on the scratch cluster."""
    import psycopg

    from tests.integration import test_model_ready_materialization as materialization

    class _CaseFailed(Exception):
        pass

    spec = MODEL_SPECS["forecastops"]
    with _libpq_sentinel() as (port, hits), pytest.MonkeyPatch.context() as worker:
        for name in _inherited_pg_settings():
            worker.delenv(name)
        worker.delenv(root_conftest._ENV_DSN, raising=False)
        if "address" in sources:
            worker.setenv("PGHOSTADDR", "127.0.0.1")
            worker.setenv("PGPORT", str(port))
        if "service" in sources:
            service_file = tmp_path / "pg_service.conf"
            service_file.write_text(f"[sentinel]\nhostaddr=127.0.0.1\nport={port}\n", encoding="utf-8")
            worker.setenv("PGSERVICE", "sentinel")
            worker.setenv("PGSERVICEFILE", str(service_file))
        inherited = _inherited_pg_settings()

        # Control: the same keywords the fixture passes do reach the sentinel.
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(host=str(tmp_path), dbname="postgres", user="postgres")
        assert hits
        hits.clear()

        directories = []

        def use_cluster():
            # The registered fixture function itself, with its own teardown.
            with contextmanager(root_conftest.intake_pg_server.__wrapped__)() as server:
                assert _inherited_pg_settings() == {}
                name = server.create_database()
                database = root_conftest.IntakeDatabase(server=server, dbname=name)
                with database.connect() as connection:
                    directory, address = connection.execute(
                        "SELECT current_setting('data_directory'), inet_server_addr()"
                    ).fetchone()
                    directories.append(Path(directory))
                    assert address is None
                    assert Path(directory).name.startswith("intake-pg16-")
                    client = materialization._PsycopgClient(connection)
                    materialization._install_inventory_relation(client, spec, sleep_seconds=0)
                    assert PostgresModelReadySource(client).inventory(spec).total_row_count == 1
                child = subprocess.run(
                    [
                        sys.executable, "-c",
                        "import psycopg, sys; print(psycopg.connect(sys.argv[1])"
                        ".execute('SHOW data_directory').fetchone()[0])",
                        database.url(),
                    ],
                    text=True, capture_output=True, check=False,
                )
                assert (child.returncode, child.stdout.strip()) == (0, directory), child.stderr
                server.drop_database(name)
                with server.connect("postgres") as connection:
                    remaining = connection.execute("SELECT datname FROM pg_database").fetchall()
                assert (name,) not in remaining
                if outcome == "exception":
                    raise _CaseFailed

        if outcome == "exception":
            with pytest.raises(_CaseFailed):
                use_cluster()
        else:
            use_cluster()
        assert hits == []
        assert _inherited_pg_settings() == inherited
        assert [path.exists() for path in directories] == [False]


def test_ephemeral_pg16_startup_failure_restores_libpq_settings(tmp_path, monkeypatch) -> None:
    import pgserver

    dsn = "postgresql://sentinel@127.0.0.1:1/sentinel_db"
    monkeypatch.setenv(root_conftest._ENV_DSN, dsn)
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    inherited, seen, created = _inherited_pg_settings(), [], []

    def fail_to_start(directory):
        seen.append((os.environ.get(root_conftest._ENV_DSN), _inherited_pg_settings()))
        created.append(Path(directory))
        raise RuntimeError("synthetic start failure")

    monkeypatch.setattr(pgserver, "get_server", fail_to_start)
    with pytest.raises(RuntimeError, match="synthetic start failure"):
        with contextmanager(root_conftest.isolated_intake_pg_server.__wrapped__)():
            pytest.fail("the cluster must not start")
    assert seen == [(None, {})]
    assert os.environ.get(root_conftest._ENV_DSN) == dsn
    assert _inherited_pg_settings() == inherited
    assert created and [p.exists() for p in created] == [False]


def test_governance_full_release_rejects_simulated_and_requires_live_binding() -> None:
    """Full releases reject SIMULATED execution and require matching LIVE bindings."""
    live_scope = copy.deepcopy(_simulated_governance_scope())
    live_scope["evidence_class"] = EVIDENCE_LIVE
    full_binding = ReleaseBinding(
        release_sha=live_scope["release_sha"],
        manifest_digest=live_scope["manifest_digest"],
        profile="full",
        caller_profile="full",
    )

    # Full binding accepts LIVE scope and rejects SIMULATED scope under LIVE mode.
    _journeys, header, errors = parse_scope(
        live_scope, binding=full_binding, evidence_class=EVIDENCE_LIVE
    )
    assert errors == [] and header["evidence_class"] == EVIDENCE_LIVE

    sim_scope = _simulated_governance_scope()
    _j2, _h2, sim_errors = parse_scope(
        sim_scope, binding=full_binding, evidence_class=EVIDENCE_LIVE
    )
    assert any("evidence_class" in err for err in sim_errors)

    # Runner refuses SIMULATED execution on a full manifest before any request.
    receipt = run_journeys(
        binding=full_binding,
        scope_document=sim_scope,
        selection=["governance"],
        web=SimpleNamespace(),
        web_origin="https://web.invalid",
        api=None,
        environ={},
        command=[
            "delivery_toolchain/e2e/live_business_journeys.py",
            "--journey", "governance",
            "--evidence-class", EVIDENCE_SIMULATED,
            "--expected-sha", full_binding.release_sha,
            "--expected-manifest-digest", full_binding.manifest_digest,
        ],
        now="2026-12-29T00:00:00Z",
        evidence_class=EVIDENCE_SIMULATED,
    )
    gov = receipt["journeys"]["governance"]
    assert gov["status"] == "BLOCKED"
    assert [b["check"] for b in gov["blockers"]] == ["preflight:simulated_isolation"]
    assert gov["requests"]["business_writes"] == 0

    # Full acceptance verifier refuses SIMULATED receipts even for full profile.
    checks = verify_journey_receipt(
        receipt,
        expected_sha=full_binding.release_sha,
        expected_digest=full_binding.manifest_digest,
        release_profile="full",
    )
    by_name = {c.name: c.ok for c in checks}
    assert by_name["business_journeys:evidence_class"] is False
    # A governance-only command never stands in for the six-journey full acceptance.
    assert by_name["business_journeys:complete_selection"] is False
    assert "sitescore" in production_contracts.governed_disabled_services()


def test_full_live_governance_refusal_leaves_the_other_five_journeys_running() -> None:
    """Preflight is per journey: one refusal does not make the six-journey run write-free."""
    from tests.e2e import test_live_business_journeys as offline

    scopes = offline.journey_scopes()
    del scopes["governance"]["approval_ref"]
    receipt, _web, _ui = offline.run(scope=offline.scope_document(**scopes))
    journeys = receipt["journeys"]
    governance = journeys.pop("governance")
    assert (governance["status"], governance["preflight_passed"]) == ("BLOCKED", False)
    assert governance["requests"]["business_writes"] == 0
    assert set(journeys) == {"operations", "growth", "expansion", "franchise", "intake"}
    for name, entry in journeys.items():
        assert entry["status"] == "PASSED", name
        assert entry["requests"]["business_writes"] > 0, name
    journeys["governance"] = governance

    # The gate's default exit code only reports the runtime, so the verdict must be read.
    report = offline.gate_report(receipt)
    gate = offline.fixtures.gate
    assert (report["ok"], report["full_acceptance"]["status"]) == (True, "BLOCKED")
    assert gate._report_full_acceptance(report, require=False) == 0
    assert gate._report_full_acceptance(report, require=True) == 1


def test_explicit_intake_dsn_still_selects_the_given_server(monkeypatch) -> None:
    """The CI entry point: no ephemeral cluster, and its libpq settings stay."""
    import pgserver
    import psycopg

    calls = []
    monkeypatch.setenv(root_conftest._ENV_DSN, "postgresql://ci@ci.sentinel.invalid:6543/ci_db")
    monkeypatch.setenv("PGAPPNAME", "ci-sentinel")
    monkeypatch.setattr(
        psycopg, "connect", lambda **kwargs: calls.append(kwargs) or SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(pgserver, "get_server", lambda *_args: pytest.fail("cluster started"))
    inherited = _inherited_pg_settings()
    expected = {"user": "ci", "host": "ci.sentinel.invalid", "port": "6543", "dbname": "ci_db"}
    with contextmanager(root_conftest.intake_pg_server.__wrapped__)() as server:
        assert server.admin_params == expected
        assert _inherited_pg_settings() == inherited
    assert calls == [{"autocommit": True, **expected}]


def test_explicit_intake_dsn_without_hostaddr_still_follows_inherited_pghostaddr(tmp_path) -> None:
    """Documented caveat: explicit DSN keeps PG*, so PGHOSTADDR overrides an unpinned DSN."""
    import psycopg

    with _libpq_sentinel() as (port, hits), pytest.MonkeyPatch.context() as worker:
        for name in _inherited_pg_settings():
            worker.delenv(name)
        worker.setenv(root_conftest._ENV_DSN, "postgresql://ci@ci.sentinel.invalid/ci_db")
        worker.setenv("PGHOSTADDR", "127.0.0.1")
        worker.setenv("PGPORT", str(port))
        dsn_params = psycopg.conninfo.conninfo_to_dict(os.environ[root_conftest._ENV_DSN])
        assert "hostaddr" not in dsn_params and "port" not in dsn_params
        # Because explicit DSN keeps PG*, libpq dials PGHOSTADDR/PGPORT even with host= in DSN.
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(autocommit=True, **dsn_params)
        assert hits


_BARE_PG16_SITECUSTOMIZE = """
import os, socket
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo
def _log(kind):
    with open(os.environ["BARE_PG16_NET_LOG"], "a") as fh:
        fh.write(kind + "\\n")
def _deny_dns(*args, **kwargs):
    _log("dns")
    raise OSError("external dns blocked")
def _guard_connect(real, kind):
    def wrapped(self, address):
        if self.family == socket.AF_UNIX:
            return real(self, address)
        _log(f"{kind}:{address!r}")
        raise OSError("external connect blocked")
    return wrapped
socket.getaddrinfo = _deny_dns
socket.socket.connect = _guard_connect(_real_connect, "connect")
socket.socket.connect_ex = _guard_connect(_real_connect_ex, "connect_ex")
_log("installed")
"""


def test_bare_declared_pg16_selection_ignores_inherited_dsn_and_libpq_sentinels(tmp_path) -> None:
    """Running the bare declared command with DSN, PGHOSTADDR and PGSERVICE makes 0 sentinel hits."""
    import xml.etree.ElementTree as ET

    import psycopg

    with _libpq_sentinel() as (port, hits):
        service_file = tmp_path / "pg_service.conf"
        service_file.write_text(f"[sentinel]\nhostaddr=127.0.0.1\nport={port}\n", encoding="utf-8")
        dsn = f"postgresql://sentinel@127.0.0.1:{port}/sentinel_db"
        with pytest.MonkeyPatch.context() as worker:
            for name in _inherited_pg_settings():
                worker.delenv(name)
            worker.setenv(root_conftest._ENV_DSN, dsn)
            worker.setenv("PGHOSTADDR", "127.0.0.1")
            worker.setenv("PGPORT", str(port))
            worker.setenv("PGSERVICE", "sentinel")
            worker.setenv("PGSERVICEFILE", str(service_file))
            # Control: the inherited DSN branch really does hit the sentinel.
            with pytest.raises(psycopg.OperationalError):
                psycopg.connect(autocommit=True, **psycopg.conninfo.conninfo_to_dict(dsn))
            assert hits
            hits.clear()

        guard = tmp_path / "guard"
        guard.mkdir()
        (guard / "sitecustomize.py").write_text(_BARE_PG16_SITECUSTOMIZE, encoding="utf-8")
        net_log = tmp_path / "net.log"
        junit = tmp_path / "bare-pg16.xml"
        env = os.environ.copy()
        env.update({
            root_conftest._ENV_DSN: dsn,
            "PGHOSTADDR": "127.0.0.1",
            "PGPORT": str(port),
            "PGSERVICE": "sentinel",
            "PGSERVICEFILE": str(service_file),
            "PYTHONPATH": str(guard),
            "BARE_PG16_NET_LOG": str(net_log),
        })
        proc = subprocess.run(
            [
                sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                f"--basetemp={tmp_path / 'basetemp'}",
                f"--junitxml={junit}",
                "tests/models/test_model_ready_receipt.py",
                "tests/models/test_model_ready_geo_contracts.py",
                "-k", "test_pg16_session_time_zone_changes_the_selected_first_and_last_day",
            ],
            cwd=_REPO_ROOT, env=env, text=True, capture_output=True, check=False,
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
        assert hits == []
        events = net_log.read_text(encoding="utf-8").split()
        assert events[:1] == ["installed"]
        assert [event for event in events if event != "installed"] == []
        cases = list(ET.parse(junit).getroot().iter("testcase"))
        assert len(cases) == 2
        assert [child.tag for case in cases for child in case if child.tag != "properties"] == []


@pytest.mark.parametrize("outcome", ["success", "exception"])
def test_isolated_intake_pg_server_restores_dsn_and_libpq_env(outcome, tmp_path) -> None:
    """isolated_intake_pg_server hides DSN and PG*, runs DDL locally, and restores env."""

    class _CaseFailed(Exception):
        pass

    with _libpq_sentinel() as (port, hits), pytest.MonkeyPatch.context() as worker:
        service_file = tmp_path / "pg_service.conf"
        service_file.write_text(f"[sentinel]\nhostaddr=127.0.0.1\nport={port}\n", encoding="utf-8")
        dsn = f"postgresql://sentinel@127.0.0.1:{port}/sentinel_db"
        for name in _inherited_pg_settings():
            worker.delenv(name)
        worker.setenv(root_conftest._ENV_DSN, dsn)
        worker.setenv("PGHOSTADDR", "127.0.0.1")
        worker.setenv("PGPORT", str(port))
        worker.setenv("PGSERVICE", "sentinel")
        worker.setenv("PGSERVICEFILE", str(service_file))
        expected_pg = _inherited_pg_settings()
        directories = []

        def use_isolated():
            with contextmanager(root_conftest.isolated_intake_pg_server.__wrapped__)() as server:
                assert root_conftest._ENV_DSN not in os.environ
                assert _inherited_pg_settings() == {}
                with root_conftest._scratch_intake_database(server) as db:
                    with db.connect() as conn:
                        directory, address = conn.execute(
                            "SELECT current_setting('data_directory'), inet_server_addr()"
                        ).fetchone()
                        directories.append(Path(directory))
                        assert address is None
                        assert Path(directory).name.startswith("intake-pg16-")
                        conn.execute("CREATE SCHEMA isolated_ddl_probe")
                    dbname = db.dbname
                with server.connect("postgres") as conn:
                    assert (dbname,) not in conn.execute("SELECT datname FROM pg_database").fetchall()
                if outcome == "exception":
                    raise _CaseFailed

        if outcome == "exception":
            with pytest.raises(_CaseFailed):
                use_isolated()
        else:
            use_isolated()
        assert hits == []
        assert os.environ.get(root_conftest._ENV_DSN) == dsn
        assert _inherited_pg_settings() == expected_pg
        assert [path.exists() for path in directories] == [False]


def test_verification_runner_child_inherits_telemetry_flags(tmp_path) -> None:
    runner_code = (
        "import json, os, shlex, sys; "
        "sys.path.insert(0, os.path.join(sys.argv[1], '.orchestrator')); "
        "import verification_evidence as ve; "
        "inner = \"import json, os, mlflow.telemetry.client as tc, "
        "mlflow.telemetry.installation_id as iid; "
        "print(json.dumps({'disable': os.environ.get('MLFLOW_DISABLE_TELEMETRY'), "
        "'dnt': os.environ.get('DO_NOT_TRACK'), "
        "'disabled': tc.is_telemetry_disabled(), "
        "'client_none': tc._MLFLOW_TELEMETRY_CLIENT is None, "
        "'cache_none': iid._INSTALLATION_ID_CACHE is None}))\"; "
        "cmd = f'{shlex.quote(sys.executable)} -c {shlex.quote(inner)}'; "
        "res = ve.run_verification_command(cmd, cwd=sys.argv[1], output_tail_chars=4000); "
        "print(json.dumps({'exit_code': res['exit_code'], 'tail': res['output_tail']}))"
    )
    proc, attempts, config_files = _run_offline_child(
        tmp_path / "runner", ["-c", runner_code, _REPO_ROOT], flags="true"
    )
    assert proc.returncode == 0, proc.stderr
    outer = json.loads(proc.stdout.strip().splitlines()[-1])
    assert outer["exit_code"] == 0, outer
    assert json.loads(outer["tail"].strip().splitlines()[-1]) == {
        "disable": "true",
        "dnt": "true",
        "disabled": True,
        "client_none": True,
        "cache_none": True,
    }
    assert attempts == []
    assert config_files == []
