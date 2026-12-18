"""Dev seed workflow readback against the product LearningHub registry adapter."""

import os
from copy import copy
from dataclasses import replace
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from models.shared_ml.validation import ValidationRun, ValidationStatus
from modules.learninghub import InMemoryLearningHubRepository, MlflowRegistryAdapter
from modules.learninghub.infrastructure import mlflow_cloud_run_auth
from product_ops.modeling import install_views, release
from tests.integration._learninghub_fixtures import model_card, model_version

DRIVER = Path(__file__).resolve().parents[2] / ".github/scripts/seed_dev_forecast_train_driver.py"


@pytest.fixture
def invoke(monkeypatch):
    # The Actions entry point runs once per process and injects these two bindings.
    # Restore them afterward so adjacent product tests retain their own bindings.
    monkeypatch.setenv("ODAY_DATABASE_URL", "")
    monkeypatch.setattr(
        mlflow_cloud_run_auth, "fetch_id_token", mlflow_cloud_run_auth.fetch_id_token
    )
    for key, value in {
        "RAW_DB_URL": "postgresql://reader@localhost/dev",
        "CLOUD_SQL_INSTANCE": "dev:region:instance",
        "MLFLOW_ID_TOKEN": "local-test",
        "ODP_MLFLOW_CLOUD_RUN_AUDIENCE": "https://mlflow.invalid",
    }.items():
        monkeypatch.setenv(key, value)
    return run_path(str(DRIVER))["main"]


@pytest.mark.parametrize("model", ["sitescore", "heatzone"])
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "missing",
        "digest",
        "stage",
        "snapshot",
        "run",
        "alias",
        "pending",
        "missing-validation",
        "failed-validation",
        "foreign-validation",
    ],
)
def test_state_reads_requested_candidate_from_both_registries(
    invoke, monkeypatch, capsys, model, failure
):
    version = "sim-202612"
    name = release.MODEL_SPECS[model].model_name
    repo = InMemoryLearningHubRepository()
    digest = "sha256:" + "b" * 64
    candidate = replace(
        model_version(version, "snapshot", model_name=name),
        monitoring_config={"artifact_sha256": digest},
    )
    repo.save_model_version(candidate)
    repo.save_model_card(model_card(version, "snapshot", "validation-run", model_name=name))
    if failure != "missing-validation":
        repo.save_validation_run(
            ValidationRun(
                validation_run_id="validation-run",
                model_name=name,
                model_version=version,
                dataset_snapshot_id="another-snapshot"
                if failure == "foreign-validation"
                else "snapshot",
                status=ValidationStatus.FAILED
                if failure == "failed-validation"
                else ValidationStatus.PASSED,
                metrics={},
                baseline_metrics={},
            )
        )
    client = Mock()
    registry = MlflowRegistryAdapter(
        repository=repo, tracking_uri="https://mlflow.invalid", client=client
    )
    tags = registry._lineage_tags(candidate, mlflow_run_id="mlflow-server-run")
    raw = SimpleNamespace(
        name=name,
        version="17",
        current_stage="None",
        status="READY",
        aliases=[],
        source=candidate.artifact_uri,
        tags=tags,
        run_id="mlflow-server-run",
    )
    if failure == "digest":
        tags[registry._tag("artifact_sha256")] = "sha256:" + "e" * 64
    elif failure == "snapshot":
        tags[registry._tag("dataset_snapshot_id")] = "different"
    elif failure == "stage":
        raw.current_stage = "Production"
    elif failure == "run":
        raw.run_id = "different-run"
    search_result = copy(raw)
    if failure == "alias":
        raw.aliases = ["champion"]
    if failure == "pending":
        raw.status = "PENDING_REGISTRATION"
    client.search_model_versions.return_value = [] if failure == "missing" else [search_result]
    client.get_model_version.return_value = raw
    resources = Mock()
    resources.application.service = SimpleNamespace(repository=repo, registry=registry)
    monkeypatch.setattr(release.ProductionTrainingSettings, "from_environment", Mock())
    monkeypatch.setattr(release, "build_production_resources", lambda settings: resources)
    monkeypatch.setenv("ACTION", "state")
    monkeypatch.setenv("MODEL", model)
    monkeypatch.setenv("MODEL_VERSIONS", version)
    assert invoke() == int(failure is not None)
    assert name in client.search_model_versions.call_args.kwargs["filter_string"]
    assert ("DEV_CANDIDATE" in capsys.readouterr().out) == (failure is None)
    resources.close.assert_called_once()


def test_inventory_runs_without_seeding_policy(invoke, monkeypatch):
    import psycopg

    monkeypatch.setenv("ACTION", "inventory")
    monkeypatch.setenv("MODEL", "sitescore")
    view_inventory = Mock(return_value=0)
    model_inventory = Mock(return_value=0)
    monkeypatch.setattr(install_views, "main", view_inventory)
    monkeypatch.setattr(release, "main", model_inventory)
    monkeypatch.setattr(
        psycopg, "connect", Mock(side_effect=AssertionError("unexpected policy write"))
    )
    assert invoke() == 0
    view_inventory.assert_called_once_with(["inventory"])
    model_inventory.assert_called_once_with(["inventory", "--model", "sitescore"])
    assert parse_qs(urlsplit(os.environ["ODAY_DATABASE_URL"]).query)["options"] == [
        "-c default_transaction_read_only=on"
    ]
