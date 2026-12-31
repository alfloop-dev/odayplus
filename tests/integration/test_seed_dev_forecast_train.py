"""Offline tests for the dev seed forecast train driver's --data-origin contract."""

import json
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
START = "2025-10-13T00:00:00Z"
END = "2026-01-14T00:00:00Z"


class _FakeConn:
    def __init__(self, *, created=True, in_force=1):
        self._results = [(created,), (in_force,)]
        self.calls = []
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        row = self._results.pop(0)
        return SimpleNamespace(fetchone=lambda: row)

    def commit(self):
        self.committed = True


def _fake_registry_resources(model: str, versions: tuple[str, ...]):
    name = release.MODEL_SPECS[model].model_name
    repo = InMemoryLearningHubRepository()
    digest = "sha256:" + "b" * 64
    client = Mock()
    registry = MlflowRegistryAdapter(
        repository=repo, tracking_uri="https://mlflow.invalid", client=client
    )
    by_version = {}
    search_results = []
    for idx, version in enumerate(versions, start=1):
        snapshot = f"snapshot-{version}"
        validation_id = f"val-{version}"
        mlflow_run_id = f"mlf-{version}"
        candidate = replace(
            model_version(version, snapshot, model_name=name),
            monitoring_config={"artifact_sha256": digest, "data_origin": "SIMULATED"},
        )
        repo.save_model_version(candidate)
        repo.save_model_card(model_card(version, snapshot, validation_id, model_name=name))
        repo.save_validation_run(
            ValidationRun(
                validation_run_id=validation_id,
                model_name=name,
                model_version=version,
                dataset_snapshot_id=snapshot,
                status=ValidationStatus.PASSED,
                metrics={},
                baseline_metrics={},
            )
        )
        tags = registry._lineage_tags(candidate, mlflow_run_id=mlflow_run_id)
        raw = SimpleNamespace(
            name=name,
            version=str(idx),
            current_stage="None",
            status="READY",
            aliases=[],
            source=candidate.artifact_uri,
            tags=tags,
            run_id=mlflow_run_id,
        )
        by_version[str(idx)] = raw
        search_results.append(copy(raw))
    client.search_model_versions.return_value = search_results
    client.get_model_version.side_effect = lambda _name, ver: by_version[str(ver)]
    resources = Mock()
    resources.application.service = SimpleNamespace(repository=repo, registry=registry)
    return resources


@pytest.fixture
def invoke(monkeypatch):
    # Restore process-level bindings injected by the Actions entry point so adjacent tests stay clean.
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


@pytest.mark.parametrize("model", list(release.MODEL_SPECS))
def test_train_passes_explicit_simulated_origin_for_all_versions_and_models(
    invoke, monkeypatch, capsys, model
):
    import psycopg

    versions = ("sim-202612-a", "sim-202612-b")
    conn = _FakeConn(created=True, in_force=1)
    resources = _fake_registry_resources(model, versions)
    captured = []

    def fake_release_main(argv):
        captured.append(list(argv))
        if argv[0] == "inventory":
            print(json.dumps({"models": [{"model": model, "trainable": True}]}))
            return 0
        parsed = release._parser().parse_args(argv)
        assert parsed.command == "train"
        assert parsed.model == model
        assert parsed.start == START
        assert parsed.end == END
        assert parsed.data_origin == "simulated"
        print(
            json.dumps(
                {
                    "validation_run_id": f"val-{parsed.version}",
                    "mlflow_run_id": f"mlf-{parsed.version}",
                }
            )
        )
        return 0

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", Mock(return_value=0))
    monkeypatch.setattr(release, "main", fake_release_main)
    monkeypatch.setattr(release.ProductionTrainingSettings, "from_environment", Mock())
    monkeypatch.setattr(release, "build_production_resources", lambda _settings: resources)
    monkeypatch.setenv("ACTION", "train")
    monkeypatch.setenv("MODEL", model)
    monkeypatch.setenv("MODEL_VERSIONS", ",".join(versions))
    monkeypatch.setenv("TRAIN_START", START)
    monkeypatch.setenv("TRAIN_END", END)

    assert invoke() == 0
    assert conn.committed is True
    assert captured == [
        ["inventory", "--model", model],
        [
            "train",
            "--model",
            model,
            "--version",
            "sim-202612-a",
            "--start",
            START,
            "--end",
            END,
            "--data-origin",
            "simulated",
        ],
        [
            "train",
            "--model",
            model,
            "--version",
            "sim-202612-b",
            "--start",
            START,
            "--end",
            END,
            "--data-origin",
            "simulated",
        ],
    ]
    out = capsys.readouterr().out
    assert "RESULT: OK (registered ['sim-202612-a', 'sim-202612-b']; NOT promoted)" in out
    resources.close.assert_called_once()


def test_train_never_guesses_real_from_environment(invoke, monkeypatch):
    import psycopg

    versions = ("sim-202612-a",)
    conn = _FakeConn(created=False, in_force=1)
    resources = _fake_registry_resources("forecastops", versions)
    train_argvs = []

    def fake_release_main(argv):
        if argv[0] == "inventory":
            print(json.dumps({"models": []}))
            return 0
        train_argvs.append(list(argv))
        parsed = release._parser().parse_args(argv)
        assert parsed.data_origin == "simulated"
        print(
            json.dumps(
                {
                    "validation_run_id": f"val-{parsed.version}",
                    "mlflow_run_id": f"mlf-{parsed.version}",
                }
            )
        )
        return 0

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", Mock(return_value=0))
    monkeypatch.setattr(release, "main", fake_release_main)
    monkeypatch.setattr(release.ProductionTrainingSettings, "from_environment", Mock())
    monkeypatch.setattr(release, "build_production_resources", lambda _settings: resources)
    monkeypatch.setenv("ACTION", "train")
    monkeypatch.setenv("MODEL", "forecastops")
    monkeypatch.setenv("MODEL_VERSIONS", versions[0])
    monkeypatch.setenv("TRAIN_START", START)
    monkeypatch.setenv("TRAIN_END", END)
    monkeypatch.setenv("DATA_ORIGIN", "real")

    assert invoke() == 0
    assert train_argvs == [
        [
            "train",
            "--model",
            "forecastops",
            "--version",
            "sim-202612-a",
            "--start",
            START,
            "--end",
            END,
            "--data-origin",
            "simulated",
        ]
    ]


@pytest.mark.parametrize("model", list(release.MODEL_SPECS))
def test_dev_parser_rejects_missing_data_origin(model, capsys):
    parser = release._parser()
    argv = ["train", "--model", model, "--version", "1.0.0", "--start", START, "--end", END]
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2
    assert "--data-origin" in capsys.readouterr().err


@pytest.mark.parametrize("bad_origin", ["synthetic", "dev", "", "SIMULATED"])
def test_dev_parser_rejects_invalid_data_origin(bad_origin, capsys):
    parser = release._parser()
    argv = [
        "train",
        "--model",
        "forecastops",
        "--version",
        "1.0.0",
        "--start",
        START,
        "--end",
        END,
        "--data-origin",
        bad_origin,
    ]
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2
    assert "--data-origin" in capsys.readouterr().err


@pytest.mark.parametrize("origin", ["real", "simulated"])
def test_dev_parser_accepts_explicit_real_or_simulated(origin):
    parser = release._parser()
    parsed = parser.parse_args(
        [
            "train",
            "--model",
            "forecastops",
            "--version",
            "1.0.0",
            "--start",
            START,
            "--end",
            END,
            "--data-origin",
            origin,
        ]
    )
    assert parsed.command == "train"
    assert parsed.data_origin == origin


def test_train_aborts_on_first_version_refusal_without_calling_second(invoke, monkeypatch, capsys):
    import psycopg

    conn = _FakeConn(created=True, in_force=1)
    build_resources = Mock(side_effect=AssertionError("resources must not open after refusal"))
    captured = []

    def fake_release_main(argv):
        captured.append(list(argv))
        if argv[0] == "inventory":
            print(json.dumps({"models": []}))
            return 0
        return 2

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", Mock(return_value=0))
    monkeypatch.setattr(release, "main", fake_release_main)
    monkeypatch.setattr(release, "build_production_resources", build_resources)
    monkeypatch.setenv("ACTION", "train")
    monkeypatch.setenv("MODEL", "forecastops")
    monkeypatch.setenv("MODEL_VERSIONS", "sim-v1,sim-v2")
    monkeypatch.setenv("TRAIN_START", START)
    monkeypatch.setenv("TRAIN_END", END)

    assert invoke() == 1
    assert [a[4] for a in captured if a[0] == "train"] == ["sim-v1"]
    assert captured[1][-2:] == ["--data-origin", "simulated"]
    assert "RESULT: FAILED (training sim-v1 refused or failed)" in capsys.readouterr().out
    build_resources.assert_not_called()


def test_train_aborts_on_second_version_refusal_without_printing_state(
    invoke, monkeypatch, capsys
):
    import psycopg

    conn = _FakeConn(created=True, in_force=1)
    build_resources = Mock(side_effect=AssertionError("resources must not open after refusal"))
    captured = []

    def fake_release_main(argv):
        captured.append(list(argv))
        if argv[0] == "inventory":
            print(json.dumps({"models": []}))
            return 0
        if argv[4] == "sim-v1":
            print(json.dumps({"validation_run_id": "val-1", "mlflow_run_id": "mlf-1"}))
            return 0
        return 2

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", Mock(return_value=0))
    monkeypatch.setattr(release, "main", fake_release_main)
    monkeypatch.setattr(release, "build_production_resources", build_resources)
    monkeypatch.setenv("ACTION", "train")
    monkeypatch.setenv("MODEL", "forecastops")
    monkeypatch.setenv("MODEL_VERSIONS", "sim-v1,sim-v2")
    monkeypatch.setenv("TRAIN_START", START)
    monkeypatch.setenv("TRAIN_END", END)

    assert invoke() == 1
    train_calls = [a for a in captured if a[0] == "train"]
    assert len(train_calls) == 2
    assert [a[4] for a in train_calls] == ["sim-v1", "sim-v2"]
    assert all(a[-2:] == ["--data-origin", "simulated"] for a in train_calls)
    assert "RESULT: FAILED (training sim-v2 refused or failed)" in capsys.readouterr().out
    build_resources.assert_not_called()


def test_train_with_real_parser_exits_2_if_origin_missing(invoke, monkeypatch):
    import psycopg

    conn = _FakeConn(created=True, in_force=1)

    def parser_only_release_main(argv):
        if argv[0] == "inventory":
            print(json.dumps({"models": []}))
            return 0
        # Invoke the real dev parser; raises SystemExit(2) if --data-origin is absent or invalid.
        release._parser().parse_args(argv)
        return 2

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", Mock(return_value=0))
    monkeypatch.setattr(release, "main", parser_only_release_main)
    monkeypatch.setenv("ACTION", "train")
    monkeypatch.setenv("MODEL", "forecastops")
    monkeypatch.setenv("MODEL_VERSIONS", "sim-v1")
    monkeypatch.setenv("TRAIN_START", START)
    monkeypatch.setenv("TRAIN_END", END)

    # On the patched driver, parser succeeds and returns 2 -> driver returns 1.
    # On the unpatched driver, parser raises SystemExit(2).
    assert invoke() == 1


def test_train_requires_model_versions(invoke, monkeypatch, capsys):
    import psycopg

    conn = _FakeConn(created=True, in_force=1)
    captured = []

    def fake_release_main(argv):
        captured.append(list(argv))
        print(json.dumps({"models": []}))
        return 0

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", Mock(return_value=0))
    monkeypatch.setattr(release, "main", fake_release_main)
    monkeypatch.setenv("ACTION", "train")
    monkeypatch.setenv("MODEL", "forecastops")
    monkeypatch.setenv("MODEL_VERSIONS", "")
    monkeypatch.setenv("TRAIN_START", START)
    monkeypatch.setenv("TRAIN_END", END)

    assert invoke() == 1
    assert captured == [["inventory", "--model", "forecastops"]]
    assert "RESULT: FAILED (no MODEL_VERSIONS given for training)" in capsys.readouterr().out


def test_train_stops_when_drift_policy_not_seeded(invoke, monkeypatch, capsys):
    import psycopg

    conn = _FakeConn(created=True, in_force=0)
    view_main = Mock(side_effect=AssertionError("install_views must not run"))
    release_main = Mock(side_effect=AssertionError("release.main must not run"))

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", view_main)
    monkeypatch.setattr(release, "main", release_main)
    monkeypatch.setenv("ACTION", "train")
    monkeypatch.setenv("MODEL", "forecastops")
    monkeypatch.setenv("MODEL_VERSIONS", "sim-v1")
    monkeypatch.setenv("TRAIN_START", START)
    monkeypatch.setenv("TRAIN_END", END)

    assert invoke() == 1
    assert "RESULT: FAILED (platform drift policy not seeded by trigger)" in capsys.readouterr().out
    view_main.assert_not_called()
    release_main.assert_not_called()


def test_inventory_action_unchanged(invoke, monkeypatch):
    import psycopg

    view_main = Mock(return_value=0)
    release_main = Mock(return_value=0)
    monkeypatch.setattr(install_views, "main", view_main)
    monkeypatch.setattr(release, "main", release_main)
    monkeypatch.setattr(
        psycopg, "connect", Mock(side_effect=AssertionError("unexpected policy write"))
    )
    monkeypatch.setenv("ACTION", "inventory")
    monkeypatch.setenv("MODEL", "forecastops")

    assert invoke() == 0
    view_main.assert_called_once_with(["inventory"])
    release_main.assert_called_once_with(["inventory", "--model", "forecastops"])
    assert parse_qs(urlsplit(os.environ["ODAY_DATABASE_URL"]).query)["options"] == [
        "-c default_transaction_read_only=on"
    ]


def test_install_views_action_unchanged(invoke, monkeypatch):
    import psycopg

    view_main = Mock(return_value=0)
    release_main = Mock(side_effect=AssertionError("release.main must not run"))
    monkeypatch.setattr(install_views, "main", view_main)
    monkeypatch.setattr(release, "main", release_main)
    monkeypatch.setattr(
        psycopg, "connect", Mock(side_effect=AssertionError("unexpected policy write"))
    )
    monkeypatch.setenv("ACTION", "install-views")
    monkeypatch.setenv("MODEL", "forecastops")

    assert invoke() == 0
    view_main.assert_called_once_with(["install"])
    release_main.assert_not_called()


def test_promote_action_unchanged_and_stops_on_refusal(invoke, monkeypatch, capsys):
    import psycopg

    conn = _FakeConn(created=False, in_force=1)
    captured = []

    def fake_release_main(argv):
        captured.append(list(argv))
        if argv[0] == "inventory":
            print(json.dumps({"models": []}))
            return 0
        return 2

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: conn)
    monkeypatch.setattr(install_views, "main", Mock(return_value=0))
    monkeypatch.setattr(release, "main", fake_release_main)
    monkeypatch.setenv("ACTION", "promote")
    monkeypatch.setenv("MODEL", "forecastops")
    monkeypatch.setenv(
        "PROMOTIONS",
        "2026.07.24.1:/tmp/approval.json:2026.07.20.1;2026.07.25.1:/tmp/approval2.json",
    )

    assert invoke() == 1
    assert captured == [
        ["inventory", "--model", "forecastops"],
        [
            "promote",
            "--model",
            "forecastops",
            "--version",
            "2026.07.24.1",
            "--approval-file",
            "/tmp/approval.json",
            "--rollback-target",
            "2026.07.20.1",
        ],
    ]
    assert "--data-origin" not in captured[1]
    assert "RESULT: FAILED (promotion of 2026.07.24.1 refused)" in capsys.readouterr().out


def test_state_rejects_all_model_without_side_effects(invoke, monkeypatch, capsys):
    import psycopg

    view_main = Mock(side_effect=AssertionError("install_views must not run"))
    release_main = Mock(side_effect=AssertionError("release.main must not run"))
    monkeypatch.setattr(install_views, "main", view_main)
    monkeypatch.setattr(release, "main", release_main)
    monkeypatch.setattr(
        psycopg, "connect", Mock(side_effect=AssertionError("unexpected policy write"))
    )
    monkeypatch.setenv("ACTION", "state")
    monkeypatch.setenv("MODEL", "all")

    assert invoke() == 1
    assert "RESULT: FAILED (state requires a single known model)" in capsys.readouterr().out
    view_main.assert_not_called()
    release_main.assert_not_called()


def test_unknown_action_rejected_before_mlflow_or_db(invoke, monkeypatch, capsys):
    import psycopg

    monkeypatch.delenv("MLFLOW_ID_TOKEN", raising=False)
    monkeypatch.setattr(
        psycopg, "connect", Mock(side_effect=AssertionError("unexpected DB connect"))
    )
    monkeypatch.setenv("ACTION", "unknown")

    assert invoke() == 1
    assert "RESULT: FAILED (unknown ACTION 'unknown')" in capsys.readouterr().out
