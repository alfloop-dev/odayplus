"""Isolated subprocess regressions for lazy ``shared.infrastructure.persistence`` exports."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INIT_PATH = REPO_ROOT / "shared" / "infrastructure" / "persistence" / "__init__.py"
HEAVY_ML_DEPS = ("pandas", "scipy", "sklearn", "mlflow", "numpy")

EXPECTED_EXPORTS: dict[str, str] = {
    "DEFAULT_DB_PATH": "shared.infrastructure.persistence.factory",
    "DEFAULT_SCHEMA_VERSION": "shared.infrastructure.persistence.model_ready",
    "MODEL_READY_SNAPSHOT_TYPE": "shared.infrastructure.persistence.model_ready",
    "BrandTransferObservationRepository": "shared.infrastructure.persistence.brand_transfer",
    "DatasetSnapshotMaterializer": "shared.infrastructure.persistence.model_ready",
    "DocumentStoreLineageRecorder": "shared.infrastructure.persistence.model_ready",
    "DurableAVMRepository": "shared.infrastructure.persistence.repositories",
    "DurableAdLiftRepository": "shared.infrastructure.persistence.repositories",
    "DurableAddressLocationRepository": "shared.infrastructure.persistence.repositories",
    "DurableArtifactStore": "shared.infrastructure.persistence.repositories",
    "DurableAuditLog": "shared.infrastructure.persistence.audit_log",
    "DurableBrandRepository": "shared.infrastructure.persistence.repositories",
    "DurableBrandTransferObservationRepository": "shared.infrastructure.persistence.brand_transfer",
    "DurableCommentRepository": "shared.infrastructure.persistence.operator_comments",
    "DurableDecisionPolicyRepository": "shared.infrastructure.persistence.decision_policy",
    "DurableDecisionStore": "shared.infrastructure.persistence.repositories",
    "DurableForecastOpsRepository": "shared.infrastructure.persistence.repositories",
    "DurableHeatZoneResultStore": "shared.infrastructure.persistence.repositories",
    "DurableInterventionRepository": "shared.infrastructure.persistence.repositories",
    "DurableJobQueue": "shared.infrastructure.persistence.job_queue",
    "DurableLabelRegistry": "shared.infrastructure.persistence.repositories",
    "DurableLearningHubRepository": "shared.infrastructure.persistence.repositories",
    "DurableListingRepository": "shared.infrastructure.persistence.repositories",
    "DurableMachineCycleRepository": "shared.infrastructure.persistence.repositories",
    "DurableMachineRepository": "shared.infrastructure.persistence.repositories",
    "DurableManualCorrectionRepository": "shared.infrastructure.persistence.repositories",
    "DurableNetPlanRepository": "shared.infrastructure.persistence.repositories",
    "DurableOutboxRepository": "shared.infrastructure.persistence.outbox",
    "DurablePriceOpsRepository": "shared.infrastructure.persistence.repositories",
    "DurableRealizedSiteStore": "shared.infrastructure.persistence.repositories",
    "DurableSiteScoreRepository": "shared.infrastructure.persistence.repositories",
    "DurableStoreOpsRepository": "modules.opsboard.application.store_ops",
    "DurableStoreRepository": "shared.infrastructure.persistence.repositories",
    "DurableTenantRepository": "shared.infrastructure.persistence.repositories",
    "DurableTransactionRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryAddressLocationRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryBrandRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryBrandTransferObservationRepository": "shared.infrastructure.persistence.brand_transfer",
    "InMemoryLineageRecorder": "shared.infrastructure.persistence.model_ready",
    "InMemoryMachineCycleRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryMachineRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryManualCorrectionRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryOutboxRepository": "shared.infrastructure.persistence.outbox",
    "InMemoryStoreRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryTenantRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryTransactionRepository": "shared.infrastructure.persistence.repositories",
    "InvalidCorrectionError": "shared.infrastructure.persistence.repositories",
    "LineageConflictError": "shared.infrastructure.persistence.model_ready",
    "LineageManifest": "shared.infrastructure.persistence.model_ready",
    "LineageRecorder": "shared.infrastructure.persistence.model_ready",
    "MaterializationError": "shared.infrastructure.persistence.model_ready",
    "MaterializedSnapshot": "shared.infrastructure.persistence.model_ready",
    "MigrationAsset": "shared.infrastructure.persistence.migrations",
    "MigrationStep": "shared.infrastructure.persistence.migrations",
    "MissingLiveInputError": "shared.infrastructure.persistence.model_ready",
    "PersistenceBundle": "shared.infrastructure.persistence.factory",
    "PostgresDocumentStore": "shared.infrastructure.persistence.postgresql",
    "PostgresEngine": "shared.infrastructure.persistence.postgresql",
    "PostgreSQLConfigurationError": "shared.infrastructure.persistence.postgresql",
    "PostgreSQLSchemaError": "shared.infrastructure.persistence.postgresql",
    "SnapshotSink": "shared.infrastructure.persistence.model_ready",
    "SqlDecisionPolicyRepository": "shared.infrastructure.persistence.decision_policy",
    "SqlFormatConversionRepository": "shared.infrastructure.persistence.format_conversions",
    "SqliteDocumentStore": "shared.infrastructure.persistence.document_store",
    "SqliteEngine": "shared.infrastructure.persistence.engine",
    "StaleRevisionError": "shared.infrastructure.persistence.repositories",
    "build_lineage_manifest": "shared.infrastructure.persistence.model_ready",
    "build_migration_manifest_checksum": "shared.infrastructure.persistence.migrations",
    "build_persistence": "shared.infrastructure.persistence.factory",
    "discover_migration_steps": "shared.infrastructure.persistence.migrations",
}


def _run_fresh_python(code: str, *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_fresh_process_migrate_import_avoids_heavy_ml_dependencies() -> None:
    code = f"""
import json, sys
import product_ops.migrations.assisted_listing_intake.migrate as migrate

forbidden = {list(HEAVY_ML_DEPS + ("shared.infrastructure.persistence.model_ready", "shared.infrastructure.persistence.repositories", "modules.learninghub"))}
loaded = [name for name in forbidden if name in sys.modules]
print(json.dumps({{"loaded": loaded, "module": migrate.__name__}}))
"""
    proc = _run_fresh_python(code, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["module"] == "product_ops.migrations.assisted_listing_intake.migrate"
    assert payload["loaded"] == []


def test_fresh_process_migrate_cli_help_avoids_heavy_ml_dependencies() -> None:
    cli_proc = subprocess.run(
        [sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cli_proc.returncode == 0, cli_proc.stdout + cli_proc.stderr
    assert "--action" in cli_proc.stdout

    inproc_code = f"""
import json, runpy, sys
sys.argv = ["migrate", "--help"]
try:
    runpy.run_module("product_ops.migrations.assisted_listing_intake.migrate", run_name="__main__")
except SystemExit as exc:
    exit_code = exc.code
else:
    raise AssertionError("expected SystemExit from --help")

loaded = [name for name in {list(HEAVY_ML_DEPS)} if name in sys.modules]
print(json.dumps({{"exit_code": exit_code, "loaded": loaded}}))
"""
    proc = _run_fresh_python(inproc_code, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["exit_code"] == 0
    assert payload["loaded"] == []


def test_fresh_process_package_import_submodules_dir_and_unknown_names() -> None:
    code = f"""
import json, sys
import shared.infrastructure.persistence as persistence

expected_names = {sorted(EXPECTED_EXPORTS)}
assert len(persistence.__all__) == 70
assert len(set(persistence.__all__)) == 70
assert sorted(persistence.__all__) == expected_names
assert dir(persistence) == sorted(persistence.__all__)

forbidden_after_pkg = {list(HEAVY_ML_DEPS + ("shared.infrastructure.persistence.model_ready", "shared.infrastructure.persistence.repositories", "shared.infrastructure.persistence.factory"))}
loaded_after_pkg = [name for name in forbidden_after_pkg if name in sys.modules]
assert loaded_after_pkg == [], loaded_after_pkg

missing_name = "__unknown_persistence_export__"
try:
    getattr(persistence, missing_name)
except AttributeError as exc:
    attr_err = str(exc)
else:
    raise AssertionError("expected AttributeError for unknown attribute")
assert "shared.infrastructure.persistence" in attr_err
assert missing_name in attr_err

try:
    exec("from shared.infrastructure.persistence import __unknown_persistence_export__", {{}})
except ImportError as exc:
    import_err = str(exc)
else:
    raise AssertionError("expected ImportError for unknown from-import")
assert missing_name in import_err

from shared.infrastructure.persistence import assisted_listing_intake
import shared.infrastructure.persistence.engine as engine_submod

assert assisted_listing_intake is sys.modules["shared.infrastructure.persistence.assisted_listing_intake"]
assert engine_submod is sys.modules["shared.infrastructure.persistence.engine"]

loaded_after_submods = [name for name in forbidden_after_pkg if name in sys.modules]
assert loaded_after_submods == [], loaded_after_submods

print(json.dumps({{"export_count": len(persistence.__all__), "loaded_after_pkg": loaded_after_pkg, "loaded_after_submods": loaded_after_submods}}))
"""
    proc = _run_fresh_python(code, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["export_count"] == 70
    assert payload["loaded_after_pkg"] == []
    assert payload["loaded_after_submods"] == []


def test_all_70_public_exports_preserve_source_identity_and_from_import() -> None:
    tree = ast.parse(INIT_PATH.read_text(encoding="utf-8"))
    top_level_imports = [
        node
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and not (isinstance(node, ast.ImportFrom) and node.module == "__future__")
    ]
    assert len(top_level_imports) == 1
    assert isinstance(top_level_imports[0], ast.ImportFrom)
    assert top_level_imports[0].module == "typing"

    parsed_exports: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "_EXPORTS"
            and isinstance(node.value, ast.Dict)
        ):
            for key, value in zip(node.value.keys, node.value.values, strict=True):
                assert isinstance(key, ast.Constant) and isinstance(key.value, str)
                assert isinstance(value, ast.Constant) and isinstance(value.value, str)
                assert key.value not in parsed_exports, f"duplicate export key: {key.value}"
                parsed_exports[key.value] = value.value

    assert len(EXPECTED_EXPORTS) == 70
    assert parsed_exports == EXPECTED_EXPORTS

    code = f"""
import importlib, json
import shared.infrastructure.persistence as persistence

expected = {EXPECTED_EXPORTS!r}
assert len(persistence.__all__) == 70
assert set(persistence.__all__) == set(expected)

verified = []
for name, module_path in expected.items():
    source_obj = getattr(importlib.import_module(module_path), name)
    attr_obj = getattr(persistence, name)
    ns = {{}}
    exec(f"from shared.infrastructure.persistence import {{name}} as imported_obj", ns)
    from_obj = ns["imported_obj"]
    assert attr_obj is source_obj, f"getattr mismatch for {{name}} from {{module_path}}"
    assert from_obj is source_obj, f"from-import mismatch for {{name}} from {{module_path}}"
    verified.append(name)

assert dir(persistence) == sorted(persistence.__all__)
print(json.dumps({{"verified_count": len(verified)}}))
"""
    proc = _run_fresh_python(code, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["verified_count"] == 70


def test_build_persistence_and_real_entry_imports_have_no_circular_import(tmp_path: Path) -> None:
    sqlite_path = tmp_path / "durable.sqlite3"
    factory_code = f"""
import json
from shared.infrastructure.persistence import DEFAULT_DB_PATH, PersistenceBundle, build_persistence
from shared.infrastructure.persistence import factory

assert DEFAULT_DB_PATH is factory.DEFAULT_DB_PATH
assert PersistenceBundle is factory.PersistenceBundle
assert build_persistence is factory.build_persistence

mem_bundle = build_persistence(mode="memory")
assert isinstance(mem_bundle, PersistenceBundle)
assert mem_bundle.mode == "memory"
assert mem_bundle.is_durable is False
assert mem_bundle.audit_log is not None

durable_bundle = build_persistence(mode="sqlite", db_path={str(sqlite_path)!r})
try:
    assert isinstance(durable_bundle, PersistenceBundle)
    assert durable_bundle.mode == "durable"
    assert durable_bundle.is_durable is True
    assert durable_bundle.audit_log is not None
finally:
    durable_bundle.engine.close()

print(json.dumps({{"memory_mode": mem_bundle.mode, "durable_mode": durable_bundle.mode}}))
"""
    proc = _run_fresh_python(factory_code, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload == {"memory_mode": "memory", "durable_mode": "durable"}

    migrations_code = """
import json
from shared.infrastructure.persistence import (
    MigrationStep,
    build_migration_manifest_checksum,
    discover_migration_steps,
)
from shared.infrastructure.persistence import migrations

assert MigrationStep is migrations.MigrationStep
assert build_migration_manifest_checksum is migrations.build_migration_manifest_checksum
assert discover_migration_steps is migrations.discover_migration_steps
print(json.dumps({"ok": True}))
"""
    mig_proc = _run_fresh_python(migrations_code, timeout=60)
    assert mig_proc.returncode == 0, mig_proc.stdout + mig_proc.stderr
    assert json.loads(mig_proc.stdout.strip().splitlines()[-1]) == {"ok": True}

    store_ops_code = """
import json
from shared.infrastructure.persistence import DurableStoreOpsRepository
from modules.opsboard.application import store_ops

assert DurableStoreOpsRepository is store_ops.DurableStoreOpsRepository
print(json.dumps({"ok": True}))
"""
    store_proc = _run_fresh_python(store_ops_code, timeout=180)
    assert store_proc.returncode == 0, store_proc.stdout + store_proc.stderr
    assert json.loads(store_proc.stdout.strip().splitlines()[-1]) == {"ok": True}
