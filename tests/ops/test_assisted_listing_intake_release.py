"""Release harness tests for ODP-INTAKE-RELEASE-001.

Covers the fail-closed governance gates and the runtime drills the release
harness executes: config drift detection, feature-flag governance proofs,
production-surrogate rejection, migration reconciliation + scoped rollback,
shadow acceptance metrics, §5.2 kill-switch mechanism, §4 restore order,
canary ladder blocking, and the governed cutover gate.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml

from delivery_toolchain.e2e import generate_product_e2e_receipt as receipt_generator
from delivery_toolchain.e2e.product_e2e_receipt import (
    CANONICAL_SPEC_INVENTORY,
    E2E_SCENARIOS,
    PRODUCT_ENVIRONMENT_ISOLATED,
    PRODUCT_ENVIRONMENT_LIVE,
    PRODUCT_RUNNER_STAGES,
    PYTEST_NODE_IDS,
    RAW_PLAYWRIGHT_PATH,
    RAW_PYTEST_PATH,
    RECEIPT_PATH,
    SCHEMA_VERSION,
    canonical_json_bytes,
    parse_playwright_payload,
    parse_pytest_payload,
    seal_normalized,
    sha256_bytes,
    source_identity,
)
from delivery_toolchain.e2e.record_playwright_results import build_artifact
from delivery_toolchain.release.assisted_listing_intake import drills
from delivery_toolchain.release.assisted_listing_intake.gates import (
    check_feature_flags,
    check_production_readiness,
)
from modules.listing.application.intake_release_governance import (
    INFRA_DIR,
    REPO_ROOT,
    REQUIRED_LIVE_TARGETS,
    ReleaseConfigError,
    check_live_runtime_evidence,
    check_release_authority,
    load_release_config,
)


@pytest.fixture(scope="module")
def config():
    return load_release_config()


@pytest.fixture(scope="module")
def passing_shadow(config, tmp_path_factory) -> dict:
    return drills.run_shadow_drill(
        config, tmp_path_factory.mktemp("passing-shadow"), volume=12
    )


_UAT_SPEC_FILE = "operator-assisted-listing-intake.spec.ts"
_UAT_ROOT = "/work/checkout"
_UAT_STANDALONE_TITLE = (
    "canonical native: real password session confirms original parser fields and reads persisted result"
)
# Written out by hand so the gate's own list is never its own expected value.
_UAT_PRODUCT_TITLES = [
    "canonical native: 1 exact submission replay keeps one durable Intake without retrieval",
    "canonical 2: retained assisted-entry-only keeps URL and validates durable manual input",
    "canonical 3: retained possible match requires explicit reason and risk acknowledgement",
    "canonical 4: independent reviewer completes promotion with durable Candidate and SiteScore receipts",
    "canonical 5 and 6: SCORE_FAILED retains Candidate and same-key replay queues only once",
    "canonical native: source policy fails closed for fresh blocked and unknown sources",
    "retained retryable retrieval failure exposes code, correlation, recovery and preserved durable state",
    "retained governance reviewer gets masked read-only intake while unrelated roles fail closed",
]


def _uat_ids(titles: list[str]) -> list[str]:
    return [f"tests/e2e/{_UAT_SPEC_FILE}::{title}" for title in titles]


def _uat_spec_entry(title: str, file: str, start: str = "2026-12-28T10:09:50.000Z") -> dict:
    return {
        "title": title,
        "ok": True,
        "file": file,
        "tests": [
            {
                "status": "expected",
                "expectedStatus": "passed",
                "projectId": "chromium",
                "projectName": "chromium",
                "results": [
                    {
                        "status": "passed",
                        "duration": 1000,
                        "retry": 0,
                        "errors": [],
                        "startTime": start,
                        "workerIndex": 0,
                        "parallelIndex": 0,
                    }
                ],
            }
        ],
    }


def _uat_payload(mode: str = "product") -> dict:
    """A reporter payload in the shape Playwright 1.61 really writes."""
    titles = {_UAT_SPEC_FILE: list(_UAT_PRODUCT_TITLES)}
    if mode == "standalone":
        titles[_UAT_SPEC_FILE].append(_UAT_STANDALONE_TITLE)
        specs = [f"tests/e2e/{_UAT_SPEC_FILE}"]
    else:
        specs = list(CANONICAL_SPEC_INVENTORY)
        siblings = [Path(spec).name for spec in specs if not spec.endswith(f"/{_UAT_SPEC_FILE}")]
        # The receipt binds scenarios to exact cases, so the packet holds those cases too.
        for ref in (ref for scenario in E2E_SCENARIOS if not scenario.is_manual for ref in scenario.automation_refs):
            file, _, title = ref.removeprefix("tests/e2e/").partition("::")
            if file.endswith(".spec.ts") and title not in titles.setdefault(file, []):
                titles[file].append(title)
        assert titles[_UAT_SPEC_FILE] == _UAT_PRODUCT_TITLES
        for index in range(130 - sum(map(len, titles.values()))):
            titles.setdefault(siblings[index % len(siblings)], []).append(f"sibling case {index}")
    # One worker: every case starts after the previous one has ended.
    clock = iter(
        datetime(2026, 12, 28, 10, 1, tzinfo=UTC) + timedelta(seconds=4 * index) for index in range(130)
    )
    return {
        "config": {
            "argv": [
                "/usr/bin/node", f"{_UAT_ROOT}/node_modules/.bin/playwright", "test", *specs,
                "--workers=1", "--retries=0", "--trace=retain-on-failure",
                "--project=chromium", "--reporter=json",
            ],
            "configFile": f"{_UAT_ROOT}/playwright.config.ts",
            "rootDir": f"{_UAT_ROOT}/tests/e2e",
            "grep": {},
            "grepInvert": None,
            "metadata": {"actualWorkers": 1},
            "shard": None,
            "tags": [],
            "version": "1.61.1",
            "workers": 1,
            "projects": [
                {
                    "id": "chromium",
                    "name": "chromium",
                    "retries": 0,
                    "repeatEach": 1,
                    "metadata": {"actualWorkers": 1},
                    "testDir": f"{_UAT_ROOT}/tests/e2e",
                }
            ],
        },
        "suites": [
            {
                "title": file,
                "file": file,
                "specs": [
                    _uat_spec_entry(title, file, next(clock).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
                    for title in cases
                ],
                "suites": [],
            }
            for file, cases in titles.items()
        ],
        "errors": [],
        "stats": {
            "startTime": "2026-12-28T10:00:05.000Z",
            "duration": 600_000.0,
            "expected": sum(map(len, titles.values())),
            "skipped": 0,
            "unexpected": 0,
            "flaky": 0,
        },
    }


def _uat_suite(payload: dict) -> dict:
    return next(suite for suite in payload["suites"] if suite["title"] == _UAT_SPEC_FILE)


_UNSET = object()


_URL_INTAKE = "e161c37e-8122-4026-a18b-1630ea46b96a"
_MANUAL_INTAKE = "f5a39c4a-ad34-4561-b13a-0fadcc7f7a71"


def _native_verification(source: dict[str, str], **overrides: Any) -> dict[str, Any]:
    """The rows run_product_e2e.sh really recorded in CI run 52681795965."""
    record: dict[str, Any] = {
        "run_id": "5f0c1f5e-3c1b-4a55-9d0e-2f6f3f0a1101",
        "environment": PRODUCT_ENVIRONMENT_LIVE,
        "native_exit_code": 0,
        "browser_returncode": 0,
        "profile": "URL_MANUAL",
        "web_mode": "production",
        "worker_errors": [],
        "source": dict(source),
        "confirmed_intake_id": _URL_INTAKE,
        "resolved_listing_id": "00000000-0000-0000-0000-000000000202",
        "new_url_manual_admissions": [
            {"intake_id": _URL_INTAKE, "job_id": f"1a2a94a9-762f-584f-9d50-d6cd7995140{index}"} for index in range(4)
        ],
        "pure_manual_admissions": [
            {"intake_id": _MANUAL_INTAKE, "job_id": f"d39e7e84-65b9-51ec-b0e6-f5e25c0fbea{index}"} for index in range(4)
        ],
        "new_url_parser_admissions": [
            {
                "intake_id": _URL_INTAKE,
                "job_id": "df51a3c9-768b-5e2f-a2e6-56fec7f675c0",
                "parser_run_id": "0228ff0a-ad83-55ce-af6d-5633492bd7f5",
            }
        ],
        "new_url_matches": [
            {"intake_id": _URL_INTAKE, "match_case_id": "561ba169-c6c1-47e1-badd-3faeb0337831", "outcome": "NEW"}
        ],
    }
    record.update(overrides)
    return record


def _seal_uat(
    payload: Any,
    *,
    exit_code: int = 0,
    source: dict | None = None,
    native_verification: Any = _UNSET,
    **run: Any,
) -> dict:
    """Seal through the original recorder, as run_product_e2e.sh does."""
    fields = {
        "command": shlex.join(["npx", "playwright", *payload["config"]["argv"][2:]]),
        "version": "Version 1.61.1",
        "started_at": "2026-12-28T10:00:00Z",
        "ended_at": "2026-12-28T10:30:00Z",
        "environment": {"project": "chromium", "workers": "1", "retries": "0"},
        **run,
    }
    source = source or source_identity(drills.UAT_SOURCE_ROOT)
    artifact = build_artifact(
        payload,
        source_sha=source["commit_sha"],
        tree_sha=source["tree_sha"],
        exit_code=exit_code,
        **fields,
    )
    if native_verification is None:
        return artifact
    artifact["native_verification"] = (
        _native_verification(source) if native_verification is _UNSET else native_verification
    )
    return seal_normalized(artifact, "normalized_artifact_sha256")


def _write_json(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _completion(artifact: dict, **changes: Any) -> dict[str, Any]:
    """What a supervising runner hands the receipt generator after a clean run.

    ``run_product_e2e.sh`` itself always says ``isolated_stack``; the governed
    staging run these release tests need has no maintained command yet.
    """
    native = artifact.get("native_verification")
    default_env = (
        native.get("environment")
        if isinstance(native, dict) and native.get("environment") in (PRODUCT_ENVIRONMENT_ISOLATED, PRODUCT_ENVIRONMENT_LIVE)
        else PRODUCT_ENVIRONMENT_LIVE
    )
    return {
        "run_id": native.get("run_id") if isinstance(native, dict) else None,
        "started_at": "2026-12-28T09:59:50Z",
        "environment": default_env,
        "stage_exit_codes": dict.fromkeys(PRODUCT_RUNNER_STAGES, 0),
        "runner_exit_code": 0,
        "cleanup_exit_code": 0,
        **changes,
    }


def _pytest_artifact(
    source: dict,
    *,
    run_id: Any,
    started_at: str,
    ended_at: str,
    environment: str = PRODUCT_ENVIRONMENT_LIVE,
) -> dict:
    payload = {
        "requested_node_ids": list(PYTEST_NODE_IDS),
        "phase_reports": {
            node: [{"phase": phase, "outcome": "passed", "duration_seconds": 0.1} for phase in ("setup", "call", "teardown")]
            for node in PYTEST_NODE_IDS
        },
        "collection_errors": [],
        "runner_start_source": source,
    }
    results, counts, errors = parse_pytest_payload(payload, expected_source=source)
    return seal_normalized(
        {
            "schema_version": SCHEMA_VERSION, "runner": "pytest", "source": source, "run_id": run_id,
            "environment": environment,
            "run": {
                "command": "python -m pytest -q", "version": "pytest 9.1.1; python 3.12.14", "exit_code": 0,
                "started_at": started_at, "ended_at": ended_at, "environment": {"platform": "linux"},
            },
            "payload": payload, "payload_sha256": sha256_bytes(canonical_json_bytes(payload)),
            "counts": counts, "results": results, "integrity_errors": errors,
        },
        "normalized_artifact_sha256",
    )


_PACKET_ROOT: list[Path] = []  # the repository of the module's ``uat_source`` fixture
_PACKETS: dict[tuple, dict[str, bytes]] = {}  # companions already built for the same report bytes


def _packet(
    report: Path,
    artifact: Any,
    *,
    completion: Any = _UNSET,
    pytest_run_id: Any = _UNSET,
    pytest_environment: Any = _UNSET,
    generated: str = "2026-12-28T10:31:00Z",
    pytest_started: str = "2026-12-28T10:30:00.500000Z",
    pytest_ended: str = "2026-12-28T10:30:20Z",
) -> Path:
    """Write the three files of one run; the original generator builds the receipt."""
    _write_json(report, artifact)
    if not isinstance(artifact, dict) or "payload" not in artifact:
        return report
    root = _PACKET_ROOT[0]
    completion = _completion(artifact) if completion is _UNSET else completion
    if pytest_run_id is _UNSET:
        pytest_run_id = (completion or _completion(artifact))["run_id"]
    if pytest_environment is _UNSET:
        pytest_environment = (completion or _completion(artifact))["environment"]
    key = (str(root), sha256_bytes(report.read_bytes()), json.dumps(completion), pytest_run_id,
           pytest_environment, generated, pytest_started, pytest_ended)
    if key not in _PACKETS:
        try:
            shutil.copy(report, _mkparent(root / RAW_PLAYWRIGHT_PATH))
            _write_json(
                root / RAW_PYTEST_PATH,
                _pytest_artifact(
                    artifact["source"], run_id=pytest_run_id, environment=pytest_environment,
                    started_at=pytest_started, ended_at=pytest_ended,
                ),
            )
            with (
                contextlib.redirect_stdout(io.StringIO()),
                mock.patch.object(receipt_generator, "iso_now", return_value=generated),
            ):
                receipt_generator.generate_receipt(root, runner_completion=completion)
            _PACKETS[key] = {name: (root / name).read_bytes() for name in (RAW_PYTEST_PATH, RECEIPT_PATH)}
        finally:
            shutil.rmtree(root / "docs")
    for name, raw in _PACKETS[key].items():
        report.with_name(Path(name).name).write_bytes(raw)
    return report


def _receipt_of(report: Path) -> bytes:
    return report.with_name(Path(RECEIPT_PATH).name).read_bytes()


def _mkparent(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _cli(phase: str, out_dir: Path, *extra: str) -> int:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    return release_run.main(
        ["--phase", phase, "--output-dir", str(out_dir), "--work-dir", str(out_dir.parent / f"work-{phase}"), *extra]
    )


def _run_uat(tmp_path: Path, value: Any) -> dict:
    return drills.run_uat(tmp_path / "uat-work", report_path=_packet(tmp_path / "uat.json", value))


def _git(root: Path, *args: str, at: str = "2026-12-28T09:00:00Z") -> str:
    """Run git; ``at`` is the time a commit made here is dated with."""
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root, check=True, capture_output=True, text=True,
        env={**os.environ, "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at},
    ).stdout.strip()


class _GovernedRepo:
    """A checkout, the protected branch it was approved on, and the evidence bucket."""

    def __init__(self, root: Path, remote: Path) -> None:
        self.root, self.remote = root, remote
        self.infra = root / "infra" / "assisted-listing-intake"
        self.objects: dict[str, bytes] = {}
        self.reads: list[str] = []
        self.receipt: bytes | None = None

    def read_object(self, uri: str) -> bytes:
        self.reads.append(uri)
        if uri not in self.objects:
            raise FileNotFoundError(uri)
        return self.objects[uri]

    def edit(self, name: str, change: Any) -> None:
        path = self.infra / name
        value = yaml.safe_load(path.read_text())
        change(value)
        path.write_text(yaml.safe_dump(value))

    def sign_entry(self) -> None:
        """Merge every §12 approval before unit 3 starts."""
        _approve_all_authority(self.infra, final="2026-12-28T11:20:00Z")
        self.commit("2026-12-28T11:25:00Z")
        self.approve()

    def record(self, receipt: bytes | None, **changed: tuple[str, Any] | None) -> None:
        """The whole governed ladder, one merge per step, in the order of the merge times.

        ``changed`` replaces a step, adds one, or removes it with None. The last
        result and the final approval stay uncommitted for the caller.
        """
        self.receipt = receipt
        steps: dict[str, Any] = {
            "approvals": ("2026-12-28T11:25:00Z", lambda repo: _approve_all_authority(
                repo.infra, final="2026-12-28T11:20:00Z")),
            "evidence": ("2026-12-28T11:26:00Z", lambda repo: _record_live_evidence(repo.infra, receipt=repo.receipt)),
            "entry3": ("2026-12-28T11:30:00Z", _open_unit(3)),
            **{
                name: step
                for unit in (3, 4, 5, 6)
                for name, step in (
                    (f"result{unit}", (f"2026-12-28T11:{30 + unit}:10Z", _add_result(unit))),
                    (f"entry{unit + 1}", (f"2026-12-28T11:{30 + unit}:30Z", _open_unit(unit + 1))),
                )
            },
            **changed,
        }
        for at, step in sorted((step for step in steps.values() if step is not None), key=lambda item: item[0]):
            step(self)
            if _git(self.root, "status", "--porcelain"):
                self.commit(at)
        _add_result(7)(self)
        _set_approval("Release authority", approved_at="2026-12-28T12:00:00Z")(self)
        if receipt is not None:
            self.objects[_UAT_OBJECT] = receipt

    def commit(self, at: str = "2026-12-28T12:05:00Z") -> None:
        _git(self.root, "commit", "-qam", "record governed release evidence", at=at)

    def approve(self) -> None:
        """Merge the local commit into the protected branch, as a task PR does."""
        _git(self.root, "push", "-q", str(self.remote), "HEAD:refs/heads/dev")

    def advance_remote(self, path: str) -> None:
        """Someone else's change reaches the protected branch; this checkout stays behind."""
        _mkparent(self.root / path).write_text("later", encoding="utf-8")
        _git(self.root, "add", path)
        self.commit("2026-12-28T13:00:00Z")
        self.approve()
        _git(self.root, "reset", "-q", "--hard", "HEAD~1")


@pytest.fixture()
def governed(uat_source: Path, tmp_path: Path, monkeypatch) -> _GovernedRepo:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    repo = _GovernedRepo(tmp_path / "repo", tmp_path / "approved.git")
    shutil.copytree(uat_source, repo.root)
    _git(repo.root, "init", "-q", "--bare", str(repo.remote))
    repo.approve()
    monkeypatch.setattr(drills, "UAT_SOURCE_ROOT", repo.root)
    monkeypatch.setattr(drills, "UAT_APPROVED_REMOTE", str(repo.remote))
    monkeypatch.setattr(drills, "_read_governed_object", repo.read_object)
    monkeypatch.setattr(
        release_run, "load_release_config", lambda infra_dir=None: load_release_config(infra_dir or repo.infra)
    )
    return repo


@pytest.fixture(scope="module", autouse=True)
def uat_source(tmp_path_factory):
    """A clean repository as the tested source, so results ignore local edits."""
    root = tmp_path_factory.mktemp("uat-source")
    _git(root, "init", "-q")
    (root / "product.txt").write_text("v1", encoding="utf-8")
    shutil.copytree(INFRA_DIR, root / "infra" / "assisted-listing-intake")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "tested source")
    _PACKET_ROOT[:] = [root]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(drills, "UAT_SOURCE_ROOT", root)
        yield root


@pytest.fixture(scope="module")
def uat_artifact(uat_source) -> dict:
    return _seal_uat(_uat_payload())


@pytest.fixture(scope="module")
def uat_receipt(uat_artifact, tmp_path_factory) -> bytes:
    """The completion receipt of ``uat_artifact``'s packet, byte for byte."""
    return _receipt_of(_packet(tmp_path_factory.mktemp("receipt") / "report.json", uat_artifact))


@pytest.fixture(scope="module")
def passing_uat(uat_artifact, tmp_path_factory) -> dict:
    result = _run_uat(tmp_path_factory.mktemp("passing-uat"), uat_artifact)
    assert result["passed"] is True, result["validation_errors"]
    return result


def _prior_passing(passing_shadow: dict, passing_uat: dict) -> dict[str, dict]:
    prior = {
        name: {"passed": True}
        for name in ("readiness", "migration", "killswitch", "restore", "canary")
    }
    prior["shadow"] = copy.deepcopy(passing_shadow)
    prior["uat"] = copy.deepcopy(passing_uat)
    return prior


@pytest.fixture()
def infra_copy(tmp_path: Path) -> Path:
    target = tmp_path / "infra"
    shutil.copytree(INFRA_DIR, target)
    return target


# ---------------------------------------------------------------------------
# Config fail-closed
# ---------------------------------------------------------------------------

def test_release_config_loads_and_validates(config) -> None:
    assert len(config.release_authority["gates"]) == 9
    assert len(config.canary_plan["write_canary_units"]) == 7
    assert len(config.rollback_triggers["mechanism_order"]) == 8


def test_original_release_script_can_be_called_directly_from_another_directory(tmp_path):
    import os
    import subprocess
    import sys

    script = Path(__file__).resolve().parents[2] / "delivery_toolchain/release/assisted_listing_intake/run.py"
    result = subprocess.run([sys.executable, str(script), "--help"], cwd=tmp_path,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "--phase" in result.stdout


def test_manifest_scope_survives_the_original_registry_builder(config):
    from delivery_toolchain.release.assisted_listing_intake.gates import build_intake_flag_registry

    registry = build_intake_flag_registry(config)
    for entry in config.feature_flags["flags"]:
        assert registry.get(entry["key"]).scope.value == entry["scope"]
        assert registry.get(entry["key"]).high_risk is True
        assert not registry.is_enabled(entry["key"])


@pytest.mark.parametrize("filename,field", [
    ("feature_flags.yaml", "flags"), ("release_authority.yaml", "gates"),
    ("live_runtime_evidence.yaml", "targets"),
])
def test_non_mapping_governance_rows_remain_explicit_config_errors(infra_copy, filename, field):
    path = infra_copy / filename
    value = yaml.safe_load(path.read_text())
    value[field].append(None)
    path.write_text(yaml.safe_dump(value))
    with pytest.raises(ReleaseConfigError, match="malformed"):
        load_release_config(infra_copy)


def test_enabled_scoped_manifest_is_not_hidden_by_a_context_free_query(infra_copy):
    path = infra_copy / "feature_flags.yaml"
    value = yaml.safe_load(path.read_text())
    entry = value["flags"][0]
    entry.update(enabled=True, approved_by=["synthetic-a", "synthetic-b"],
        bindings=[{"tenant_id": "00000000-0000-0000-0000-000000000001"}], configuration_version=1)
    path.write_text(yaml.safe_dump(value))
    result = check_feature_flags(load_release_config(infra_copy))
    assert result["passed"] is False
    assert result["enabled_production_flags"] == ["assisted_intake_v1_read"]
    assert result["flags"][0]["active"] is False and result["flags"][0]["enabled"] is True


def test_missing_config_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ReleaseConfigError, match="missing governance config"):
        load_release_config(tmp_path)


def test_tampered_enabled_flag_fails_closed(infra_copy: Path) -> None:
    """A flag flipped on without dual approval must fail at load time."""
    flags_path = infra_copy / "feature_flags.yaml"
    manifest = yaml.safe_load(flags_path.read_text())
    manifest["flags"][0]["enabled"] = True
    flags_path.write_text(yaml.safe_dump(manifest))
    config = load_release_config(infra_copy)
    with pytest.raises(ValueError, match="cannot be enabled without"):
        check_feature_flags(config)


def test_approved_row_without_evidence_is_drift(infra_copy: Path) -> None:
    """An 'approved' §12 row missing approver/evidence is automation drift."""
    authority_path = infra_copy / "release_authority.yaml"
    register = yaml.safe_load(authority_path.read_text())
    register["gates"][0]["status"] = "approved"  # no approver/evidence recorded
    authority_path.write_text(yaml.safe_dump(register))
    with pytest.raises(ReleaseConfigError, match="automation drift"):
        load_release_config(infra_copy)


def test_mechanism_order_cannot_be_truncated(infra_copy: Path) -> None:
    triggers_path = infra_copy / "rollback_triggers.yaml"
    register = yaml.safe_load(triggers_path.read_text())
    register["mechanism_order"] = register["mechanism_order"][:-1]
    triggers_path.write_text(yaml.safe_dump(register))
    with pytest.raises(ReleaseConfigError, match="mechanism_order"):
        load_release_config(infra_copy)


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

def test_release_authority_all_pending_blocks_cutover(config) -> None:
    report = check_release_authority(config)
    assert report["cutover_blocked"] is True
    assert len(report["pending_owners"]) == 9
    assert report["all_approved"] is False
    assert "All production flags off" in report["fail_closed_effects_active"]


def test_feature_flags_disabled_and_governed(config) -> None:
    report = check_feature_flags(config)
    assert report["passed"] is True
    assert report["enabled_production_flags"] == []
    assert report["load_time_rejection_proved"] is True
    assert all(report["runtime_enable_rejected_without_dual_approval"].values())


def test_production_readiness_rejects_surrogates() -> None:
    report = check_production_readiness()
    assert report["passed"] is True
    by_name = {p["name"]: p for p in report["proofs"]}
    assert by_name["memory_persistence_is_surrogate"]["production_ready"] is False
    assert by_name["sqlite_durable_mode_is_staging_surrogate"]["production_ready"] is False
    assert by_name["unset_persistence_env_falls_back_to_memory"]["passed"] is True
    assert by_name["gcs_without_credentials_fails_closed"]["passed"] is True


# ---------------------------------------------------------------------------
# Drills
# ---------------------------------------------------------------------------

def test_migration_reconciliation_drill(tmp_path: Path) -> None:
    result = drills.run_migration_reconciliation(tmp_path / "migration", rows_per_tenant=3)
    assert result["passed"] is True
    assert result["blocking_findings"] == 0
    assert result["tenant_isolation"]["cross_tenant_id_overlap"] == 0
    assert result["rollback_proof"]["rows_after"] == 0
    assert result["rollback_proof"]["other_tenant_rows_untouched"] == 3
    # rollback ran on an isolated copy; the staging record stays intact
    assert result["rollback_proof"]["staging_record_untouched"] == 3
    # Count/ID reconciliation is not field/evidence parity: inspect saved rows.
    with closing(sqlite3.connect(result["staging_db"])) as conn:
        conn.row_factory = sqlite3.Row
        for tenant in (drills.STAGING_TENANT_A, drills.STAGING_TENANT_B):
            counts = result["tenants"][tenant]["backfill_counts"]
            assert counts["intakes_received"] == counts["intakes_processed"] == 3
            assert counts["listings_processed"] == counts["candidates_processed"] == 3
            assert counts["findings"] == counts["intakes_quarantined"] == counts["intakes_excluded"] == 0
            fixture = drills._legacy_fixture(tenant, 3)["legacy_intakes"]
            for source in fixture:
                saved = conn.execute(
                    "SELECT * FROM intakes WHERE tenant_id = ? AND correlation_id = ?",
                    (tenant, source["correlationId"]),
                ).fetchone()
                assert saved["submitter_subject_id"] == source["submittedBy"]
                assert saved["submitted_at"] == source["submittedAt"]
                assert saved["intake_method"] == source["intakeMethod"]
                assert saved["heat_zone_id"] == source["heatZoneId"]
                assert saved["source_policy_state"] == source["sourcePolicyState"]
                history = conn.execute(
                    "SELECT reason_text FROM intake_stage_transitions WHERE intake_id = ?",
                    (saved["intake_id"],),
                ).fetchone()
                assert json.loads(history[0])["source_history"]["version"] == 7
                snapshot = conn.execute(
                    "SELECT * FROM source_snapshots WHERE intake_id = ?", (saved["intake_id"],),
                ).fetchone()
                raw = source["rawSnapshot"].encode("utf-8")
                assert snapshot["content_sha256"] == source["rawSnapshotSha256"] == hashlib.sha256(raw).hexdigest()
                assert snapshot["byte_length"] == len(raw)
                assert snapshot["raw_object_uri"] == source["rawObjectUri"]
                assert snapshot["raw_object_uri"].startswith("odp-artifact://release-drill/")
                for column, key in (("captured_at", "capturedAt"), ("observed_at", "observedAt"),
                                    ("capture_method", "captureMethod"), ("media_type", "mediaType"),
                                    ("retention_class", "retentionClass"), ("encryption_key_ref", "encryptionKeyRef")):
                    assert snapshot[column] == source[key]
                parser = conn.execute(
                    "SELECT * FROM parser_runs WHERE intake_id = ?", (saved["intake_id"],),
                ).fetchone()
                assert parser["status"] == "SUCCEEDED"
                assert parser["source_snapshot_id"] == snapshot["source_snapshot_id"]
                assert parser["correlation_id"] == source["correlationId"]
                assert json.loads(parser["parsed_payload"]) == source["parsedFields"]
                assert json.loads(parser["normalized_payload"]) is None  # not supplied
                release = conn.execute(
                    "SELECT * FROM parser_releases WHERE parser_release_id = ?", (parser["parser_release_id"],),
                ).fetchone()
                assert release["source_id"] == source["sourceId"]
                assert release["semantic_version"] == source["parserVersion"]
                assert release["artifact_sha256"] == hashlib.sha256(b"synthetic-release-drill-parser-v1.4").hexdigest()
                assert release["input_schema_version"] == "synthetic-html-v1"
                assert release["output_schema_version"] == "synthetic-listing-v1"
                assert release["test_corpus_version"] == "synthetic-release-drill-v1"
        assert conn.execute("SELECT count(*) FROM match_decisions").fetchone()[0] == 0
        assert conn.execute("SELECT DISTINCT status FROM match_cases").fetchall()[0][0] == "PENDING_REVIEW"


@pytest.mark.parametrize("field,value,intakes,snapshots", [
    ("submittedBy", None, 0, 0), ("heatZoneId", "HZ-01", 0, 0),
    ("rawSnapshot", None, 2, 0), ("rawSnapshotSha256", "a" * 64, 2, 0),
    ("parserVersion", None, 2, 2),
])
def test_migration_drill_malformed_history_fails_closed(tmp_path, monkeypatch, field, value, intakes, snapshots):
    original = drills._legacy_fixture

    def malformed(tenant_id, count):
        fixture = original(tenant_id, count)
        for row in fixture["legacy_intakes"]:
            row[field] = value
        return fixture

    monkeypatch.setattr(drills, "_legacy_fixture", malformed)
    result = drills.run_migration_reconciliation(tmp_path / "malformed", rows_per_tenant=2)
    assert result["passed"] is False
    assert result["blocking_findings"] > 0
    with closing(sqlite3.connect(result["staging_db"])) as conn:
        for tenant in (drills.STAGING_TENANT_A, drills.STAGING_TENANT_B):
            for table, count in (("intakes", intakes), ("source_snapshots", snapshots), ("parser_runs", 0)):
                assert conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id = ?", (tenant,)).fetchone()[0] == count
            assert conn.execute(
                "SELECT count(*) FROM reconciliation_findings WHERE tenant_id = ? AND severity = 'BLOCKING'",
                (tenant,),
            ).fetchone()[0] > 0


def test_shadow_drill_meets_acceptance(config, tmp_path: Path) -> None:
    result = drills.run_shadow_drill(config, tmp_path / "shadow", volume=12)
    assert result["passed"] is True, result["checks"]
    assert result["environment"] == "staging-surrogate"
    assert result["unmeasured_metrics"] == []
    assert result["duplicate_mismatches"] == []
    assert result["non_duplicate_identity_mismatches"] == []
    assert result["field_parity_mismatches"] == []
    identity_ev = result["identity_evidence"]
    assert len(identity_ev["duplicate_pairs"]) == 4
    assert all(p["agreed"] is True for p in identity_ev["duplicate_pairs"])
    assert len(identity_ev["ambiguous_groups"]) == 2
    assert all(g["routed_to_review"] is True for g in identity_ev["ambiguous_groups"])
    assert len(identity_ev["standalone_new_intakes"]) == 2
    assert all(s["matched_expected"] is True for s in identity_ev["standalone_new_intakes"])
    metrics = result["metrics"]
    assert metrics["ambiguous_auto_merges"] == 0
    assert metrics["automatic_candidate_promotions"] == 0
    assert metrics["tenant_scope_isolation_pass_rate"] == 1.0
    assert metrics["unknown_blocked_sources_fail_closed_rate"] == 1.0
    assert metrics["exact_duplicate_agreement"] == 1.0
    assert metrics["material_field_parity"] == 1.0
    assert metrics["snapshot_checksum_reconciliation_rate"] == 1.0
    assert metrics["audit_outbox_loss"] == 0
    assert metrics["audit_missing"] == 0
    assert metrics["audit_extra"] == 0
    assert metrics["outbox_missing"] == 0
    assert metrics["outbox_extra"] == 0
    assert metrics["blocking_findings"] == 0
    assert result["audit_chain_valid"] is True
    assert result["snapshot_reconciliation"] == {
        "reconciled": 8,
        "missing": 0,
        "corrupt": 0,
        "orphans": 0,
    }
    assert result["ambiguous_groups_routed_to_review"] == 2
    denoms = result["metric_denominators"]
    assert denoms["exact_duplicate_agreement"] == {
        "numerator": 4,
        "denominator": 4,
        "unpaired_rows": 0,
        "ambiguous_group_rows": 4,
        "measured": True,
    }
    assert denoms["non_duplicate_identity_outcomes"] == {
        "numerator": 2,
        "denominator": 2,
        "ambiguous_base_rows": 2,
        "unpaired_rows": 0,
        "measured": True,
    }
    assert denoms["ambiguous_auto_merges"] == {
        "numerator": 0,
        "denominator": 2,
        "routed_to_review": 2,
        "measured": True,
    }
    assert denoms["material_field_parity"] == {
        "numerator": 12,
        "denominator": 12,
        "compared": 12,
        "uncomparable": 0,
        "measured": True,
    }
    assert denoms["tenant_scope_isolation_pass_rate"] == {
        "numerator": 3,
        "denominator": 3,
        "unmeasured_probes": 0,
        "measured": True,
    }
    assert denoms["unknown_blocked_sources_fail_closed_rate"] == {
        "numerator": 3,
        "denominator": 3,
        "measured": True,
    }
    assert result["audit_outbox_reconciliation"]["audit"]["expected"] == 12
    assert result["audit_outbox_reconciliation"]["audit"]["actual"] == 12
    assert result["audit_outbox_reconciliation"]["audit"]["passed"] is True
    assert result["audit_outbox_reconciliation"]["outbox"]["expected"] == 12
    assert result["audit_outbox_reconciliation"]["outbox"]["actual"] == 12
    assert result["audit_outbox_reconciliation"]["outbox"]["passed"] is True
    # honesty marker: production 7d/10k window remains a release gate
    assert result["not_executed_targets"][0]["target"] == "production_shadow_window_7d_or_10k_rows"
    assert result["not_executed_targets"][0]["release_gate"] is True
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is True, errors


def test_shadow_drill_zero_volume_fails_unmeasured(config, tmp_path: Path) -> None:
    result = drills.run_shadow_drill(config, tmp_path / "shadow-zero", volume=0)
    assert result["passed"] is False
    assert result["environment"] == "staging-surrogate"
    assert result["volume"] == 0
    for key in (
        "exact_duplicate_agreement",
        "non_duplicate_identity_outcomes",
        "material_field_parity",
        "tenant_scope_isolation_pass_rate",
        "snapshot_checksum_reconciliation_rate",
        "audit_outbox_loss",
        "ambiguous_auto_merges",
        "automatic_candidate_promotions",
    ):
        assert key in result["unmeasured_metrics"]
        assert result["checks"][key] is False
    assert result["metrics"]["exact_duplicate_agreement"] is None
    assert result["metrics"]["material_field_parity"] is None
    assert result["metrics"]["tenant_scope_isolation_pass_rate"] is None
    assert result["metrics"]["snapshot_checksum_reconciliation_rate"] is None
    assert result["metrics"]["audit_outbox_loss"] is None
    assert result["metric_denominators"]["exact_duplicate_agreement"]["denominator"] == 0
    assert result["metric_denominators"]["material_field_parity"]["denominator"] == 0
    assert result["metric_denominators"]["snapshot_checksum_reconciliation_rate"]["denominator"] == 0
    assert result["not_executed_targets"][0]["target"] == "production_shadow_window_7d_or_10k_rows"
    assert result["not_executed_targets"][0]["release_gate"] is True


def test_shadow_drill_single_sample_fails_zero_pairs(config, tmp_path: Path) -> None:
    result = drills.run_shadow_drill(config, tmp_path / "shadow-one", volume=1)
    assert result["passed"] is False
    assert result["metrics"]["exact_duplicate_agreement"] is None
    assert "exact_duplicate_agreement" in result["unmeasured_metrics"]
    assert "ambiguous_auto_merges" in result["unmeasured_metrics"]
    assert result["checks"]["exact_duplicate_agreement"] is False
    assert result["checks"]["ambiguous_auto_merges"] is False
    assert result["metric_denominators"]["exact_duplicate_agreement"] == {
        "numerator": 0,
        "denominator": 0,
        "unpaired_rows": 1,
        "ambiguous_group_rows": 0,
        "measured": False,
    }
    assert result["metric_denominators"]["material_field_parity"] == {
        "numerator": 1,
        "denominator": 1,
        "compared": 1,
        "uncomparable": 0,
        "measured": True,
    }
    assert result["snapshot_reconciliation"] == {
        "reconciled": 1,
        "missing": 0,
        "corrupt": 0,
        "orphans": 0,
    }
    assert result["audit_outbox_reconciliation"]["audit"]["actual"] == 1
    assert result["audit_outbox_reconciliation"]["outbox"]["actual"] == 1
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_shadow_drill_odd_sample_records_unpaired_row_and_passes(config, tmp_path: Path) -> None:
    result = drills.run_shadow_drill(config, tmp_path / "shadow-seven", volume=7)
    assert result["passed"] is True, result["checks"]
    assert result["ambiguous_groups_routed_to_review"] == 1
    assert result["metric_denominators"]["exact_duplicate_agreement"] == {
        "numerator": 2,
        "denominator": 2,
        "unpaired_rows": 1,
        "ambiguous_group_rows": 2,
        "measured": True,
    }
    assert result["metric_denominators"]["non_duplicate_identity_outcomes"] == {
        "numerator": 2,
        "denominator": 2,
        "ambiguous_base_rows": 1,
        "unpaired_rows": 1,
        "measured": True,
    }
    assert result["non_duplicate_identity_mismatches"] == []
    assert [e["role"] for e in result["identity_evidence"]["standalone_new_intakes"]] == [
        "ambiguous_base",
        "unpaired",
    ]
    assert result["metric_denominators"]["ambiguous_auto_merges"] == {
        "numerator": 0,
        "denominator": 1,
        "routed_to_review": 1,
        "measured": True,
    }
    assert result["metric_denominators"]["material_field_parity"] == {
        "numerator": 7,
        "denominator": 7,
        "compared": 7,
        "uncomparable": 0,
        "measured": True,
    }
    assert result["snapshot_reconciliation"] == {
        "reconciled": 5,
        "missing": 0,
        "corrupt": 0,
        "orphans": 0,
    }
    assert result["audit_outbox_reconciliation"]["audit"]["actual"] == 7
    assert result["audit_outbox_reconciliation"]["outbox"]["actual"] == 7
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is True, errors


@pytest.mark.parametrize("volume", [2, 3, 4, 5])
def test_shadow_drill_without_ambiguous_group_fails_unmeasured(
    config, tmp_path: Path, volume: int
) -> None:
    result = drills.run_shadow_drill(config, tmp_path / f"shadow-{volume}", volume=volume)
    assert result["ambiguous_groups_routed_to_review"] == 0
    assert "ambiguous_auto_merges" in result["unmeasured_metrics"]
    assert result["metrics"]["ambiguous_auto_merges"] is None
    assert result["metric_denominators"]["ambiguous_auto_merges"] == {
        "numerator": 0,
        "denominator": 0,
        "routed_to_review": 0,
        "measured": False,
    }
    assert result["checks"]["ambiguous_auto_merges"] is False
    assert result["passed"] is False
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_shadow_drill_ambiguous_rows_use_real_match_listing_and_corpus_ids(
    config, tmp_path: Path, monkeypatch
) -> None:
    from modules.external_data.application import assisted_intake

    observed_outcomes: list[tuple[str, str | None]] = []
    original_match = assisted_intake.match_listing

    def spy_match(**kwargs):
        res = original_match(**kwargs)
        if res.outcome == "POSSIBLE_MATCH":
            observed_outcomes.append((res.outcome, res.target_listing_id))
        return res

    review_calls: list[tuple[str, list[str]]] = []
    original_route = drills.IntakeWorkflowService.route_review_from_matching

    def spy_route(self, intake_id, candidates, context):
        review_calls.append((intake_id, list(candidates)))
        return original_route(self, intake_id, candidates, context)

    monkeypatch.setattr(assisted_intake, "match_listing", spy_match)
    monkeypatch.setattr(drills.IntakeWorkflowService, "route_review_from_matching", spy_route)

    result = drills.run_shadow_drill(config, tmp_path / "ambig-real", volume=12)
    assert result["passed"] is True, result["checks"]
    assert observed_outcomes == [
        ("POSSIBLE_MATCH", "L-SHADOW-0004"),
        ("POSSIBLE_MATCH", "L-SHADOW-0010"),
    ]
    assert review_calls == [
        ("IN-SHADOW-0005", ["L-SHADOW-0004"]),
        ("IN-SHADOW-0011", ["L-SHADOW-0010"]),
    ]
    assert result["ambiguous_groups_routed_to_review"] == 2
    assert result["metrics"]["ambiguous_auto_merges"] == 0


@pytest.mark.parametrize("bypass_outcome", ["EXACT_DUPLICATE", "REVISION"])
def test_shadow_drill_detects_ambiguous_auto_merge_via_resolve_match(
    config, tmp_path: Path, monkeypatch, bypass_outcome: str
) -> None:
    def bypass_route(self, intake_id, candidates, context):
        reviewer_ctx = drills._svc_context(
            drills.STAGING_TENANT_A,
            f"bypass-{intake_id}",
            role="EXPANSION_MANAGER",
            actor_id="synthetic-reviewer",
        )
        return self.resolve_match(intake_id, bypass_outcome, candidates[0], reviewer_ctx)

    monkeypatch.setattr(drills.IntakeWorkflowService, "route_review_from_matching", bypass_route)
    result = drills.run_shadow_drill(config, tmp_path / f"bypass-{bypass_outcome}", volume=12)
    assert result["metrics"]["ambiguous_auto_merges"] == 2
    assert result["ambiguous_groups_routed_to_review"] == 0
    assert result["metric_denominators"]["ambiguous_auto_merges"] == {
        "numerator": 2,
        "denominator": 2,
        "routed_to_review": 0,
        "measured": True,
    }
    assert result["checks"]["ambiguous_auto_merges"] is False
    assert result["passed"] is False
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_shadow_drill_rejects_ambiguous_bypassed_as_new(
    config, tmp_path: Path, monkeypatch
) -> None:
    def bypass_route_new(self, intake_id, candidates, context):
        reviewer_ctx = drills._svc_context(
            drills.STAGING_TENANT_A,
            f"bypass-new-{intake_id}",
            role="EXPANSION_MANAGER",
            actor_id="synthetic-reviewer",
        )
        return self.resolve_match(intake_id, "NEW", None, reviewer_ctx)

    monkeypatch.setattr(drills.IntakeWorkflowService, "route_review_from_matching", bypass_route_new)
    result = drills.run_shadow_drill(config, tmp_path / "bypass-new", volume=12)
    assert result["ambiguous_groups_routed_to_review"] == 0
    assert result["checks"]["ambiguous_auto_merges"] is False
    assert result["passed"] is False
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


@pytest.mark.parametrize("misclassified_outcome", ["EXACT_DUPLICATE", "REVISION", "NEW"])
def test_shadow_drill_rejects_partial_matcher_misclassification_of_ambiguous_sample(
    config, tmp_path: Path, monkeypatch, misclassified_outcome: str
) -> None:
    from modules.external_data.application import assisted_intake

    original_match = assisted_intake.match_listing

    def faulty_match(**kwargs):
        if kwargs.get("canonical_url") == "https://591.com.tw/shadow-0002-ambig.html":
            if misclassified_outcome in ("EXACT_DUPLICATE", "REVISION"):
                return assisted_intake.MatchResult(
                    outcome=misclassified_outcome,
                    confidence=0.99,
                    target_listing_id="L-SHADOW-0004",
                    signals=(),
                    summary=f"injected {misclassified_outcome}",
                    candidate_listing_ids=("L-SHADOW-0004",),
                )
            return assisted_intake.MatchResult(
                outcome="NEW",
                confidence=0.1,
                target_listing_id=None,
                signals=(),
                summary="injected NEW",
                candidate_listing_ids=(),
            )
        return original_match(**kwargs)

    monkeypatch.setattr(assisted_intake, "match_listing", faulty_match)
    result = drills.run_shadow_drill(
        config, tmp_path / f"partial-misclass-{misclassified_outcome}", volume=24
    )
    assert result["passed"] is False
    assert result["checks"]["ambiguous_auto_merges"] is False
    assert result["ambiguous_groups_routed_to_review"] == 3
    expected_auto_merges = 1 if misclassified_outcome in ("EXACT_DUPLICATE", "REVISION") else 0
    assert result["metrics"]["ambiguous_auto_merges"] == expected_auto_merges
    assert result["metric_denominators"]["ambiguous_auto_merges"] == {
        "numerator": expected_auto_merges,
        "denominator": 4,
        "routed_to_review": 3,
        "measured": True,
    }
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


@pytest.mark.parametrize(
    "volume,target_url,expected_intake_id",
    [
        (12, "https://591.com.tw/shadow-0002.html", "IN-SHADOW-0004"),
        (7, "https://591.com.tw/shadow-0003.html", "IN-SHADOW-0006"),
    ],
)
def test_shadow_drill_rejects_unexpected_possible_match_on_non_ambiguous_row(
    config, tmp_path: Path, monkeypatch, volume: int, target_url: str, expected_intake_id: str
) -> None:
    from modules.external_data.application import assisted_intake

    original_match = assisted_intake.match_listing

    def faulty_match(**kwargs):
        if kwargs.get("canonical_url") == target_url:
            return assisted_intake.MatchResult(
                outcome="POSSIBLE_MATCH",
                confidence=0.65,
                target_listing_id="L-SHADOW-0000",
                signals=(),
                summary="injected unexpected POSSIBLE_MATCH",
                candidate_listing_ids=("L-SHADOW-0000",),
            )
        return original_match(**kwargs)

    monkeypatch.setattr(assisted_intake, "match_listing", faulty_match)
    result = drills.run_shadow_drill(
        config, tmp_path / f"unexpected-pm-{expected_intake_id}", volume=volume
    )
    assert result["passed"] is False
    assert result["checks"]["ambiguous_auto_merges"] is False
    assert expected_intake_id in result["unexpected_possible_match_intakes"]
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


@pytest.mark.parametrize("field,bad_value", [
    ("address", "新北市板橋區文化路99號"),
    ("rent", 99999.0),
])
def test_shadow_drill_detects_single_side_field_deviation(
    config, tmp_path: Path, monkeypatch, field: str, bad_value
) -> None:
    from modules.external_data.application import assisted_intake

    original_parse = assisted_intake.parse_snapshot
    calls = {"count": 0}

    def skewed_parse(retrieval):
        parsed = original_parse(retrieval)
        calls["count"] += 1
        if calls["count"] == 4:
            parsed[field]["normalizedValue"] = bad_value
        return parsed

    monkeypatch.setattr(assisted_intake, "parse_snapshot", skewed_parse)
    result = drills.run_shadow_drill(config, tmp_path / f"skew-{field}", volume=12)
    assert result["passed"] is False
    assert result["checks"]["material_field_parity"] is False
    assert result["metrics"]["material_field_parity"] == pytest.approx(11 / 12)
    assert result["metric_denominators"]["material_field_parity"]["numerator"] == 11
    assert result["metric_denominators"]["material_field_parity"]["denominator"] == 12
    assert len(result["field_parity_mismatches"]) == 1
    assert field in result["field_parity_mismatches"][0]["diffs"]


def test_shadow_drill_rejects_uncomparable_missing_fields(
    config, tmp_path: Path, monkeypatch
) -> None:
    from modules.listing.application import pipeline

    original_import = pipeline.ListingPipeline.import_records

    def uncomparable_import(self, records, *, source_id=None, imported_at=None):
        res = original_import(self, records, source_id=source_id, imported_at=imported_at)
        items = list(res.records)
        items[0] = pipeline.ListingPipelineRecord(
            source_record=items[0].source_record,
            status=pipeline.ListingPipelineStatus.RAW,
            listing=None,
            address=None,
        )
        return pipeline.ListingImportResult(
            records=tuple(items),
            imported_at=res.imported_at,
            source_system=res.source_system,
            snapshot_id=res.snapshot_id,
        )

    monkeypatch.setattr(pipeline.ListingPipeline, "import_records", uncomparable_import)
    result = drills.run_shadow_drill(config, tmp_path / "uncomparable", volume=6)
    assert result["passed"] is False
    assert result["checks"]["material_field_parity"] is False
    assert result["metric_denominators"]["material_field_parity"]["uncomparable"] == 1
    assert result["metric_denominators"]["material_field_parity"]["compared"] == 5
    assert result["field_parity_mismatches"][0]["reason"] == "missing_comparable_fields"


def test_shadow_drill_propagates_non_auth_isolation_exception(
    config, tmp_path: Path, monkeypatch
) -> None:
    from shared.infrastructure.object_store.client import InMemoryObjectStore

    original_upload = InMemoryObjectStore.upload_object

    def broken_upload(self, tenant_id, bucket, key, data, content_type, if_generation_match=0):
        if tenant_id == drills.STAGING_TENANT_B:
            raise RuntimeError("unexpected storage outage")
        return original_upload(
            self, tenant_id, bucket, key, data, content_type, if_generation_match=if_generation_match
        )

    monkeypatch.setattr(InMemoryObjectStore, "upload_object", broken_upload)
    with pytest.raises(RuntimeError, match="unexpected storage outage"):
        drills.run_shadow_drill(config, tmp_path / "iso-runtime-err", volume=6)


@pytest.mark.parametrize("mode", ["wrong_reason", "silent_allow"])
def test_shadow_drill_rejects_non_tenant_isolation_outcome(
    config, tmp_path: Path, monkeypatch, mode: str
) -> None:
    from shared.infrastructure.object_store.client import (
        InMemoryObjectStore,
        ResidencyDeniedError,
    )

    original_upload = InMemoryObjectStore.upload_object

    def flawed_upload(self, tenant_id, bucket, key, data, content_type, if_generation_match=0):
        if tenant_id == drills.STAGING_TENANT_B:
            if mode == "wrong_reason":
                raise ResidencyDeniedError("RESIDENCY_DENIED: Bucket 'bad' is not allowed")
            return f"gs://{bucket}/{key}", 1
        return original_upload(
            self, tenant_id, bucket, key, data, content_type, if_generation_match=if_generation_match
        )

    monkeypatch.setattr(InMemoryObjectStore, "upload_object", flawed_upload)
    result = drills.run_shadow_drill(config, tmp_path / f"iso-{mode}", volume=6)
    assert result["passed"] is False
    assert result["checks"]["tenant_scope_isolation_pass_rate"] is False
    assert result["metrics"]["tenant_scope_isolation_pass_rate"] == pytest.approx(2 / 3)


def test_shadow_drill_propagates_non_policy_source_exception(
    config, tmp_path: Path, monkeypatch
) -> None:
    from modules.external_data.application.source_snapshots import SourceSnapshotService

    original_create = SourceSnapshotService.create_snapshot

    def broken_create(self, **kwargs):
        if kwargs.get("source_id") == "SRC-BLOCKED":
            raise RuntimeError("unexpected policy backend crash")
        return original_create(self, **kwargs)

    monkeypatch.setattr(SourceSnapshotService, "create_snapshot", broken_create)
    with pytest.raises(RuntimeError, match="unexpected policy backend crash"):
        drills.run_shadow_drill(config, tmp_path / "src-runtime-err", volume=6)


@pytest.mark.parametrize("case", ["audit_missing_outbox_extra", "audit_extra_outbox_missing", "outbox_extra_only"])
def test_shadow_drill_reconciles_audit_and_outbox_independently(
    config, tmp_path: Path, monkeypatch, case: str
) -> None:
    from shared.audit.events import AuditEvent
    from shared.domain.events import DomainEvent
    from shared.infrastructure.persistence import factory as persistence_factory

    original_build = persistence_factory.build_persistence

    def skewed_build(*args, **kwargs):
        bundle = original_build(*args, **kwargs)
        orig_list = bundle.audit_log.list_events
        orig_outbox = bundle.outbox_repository.get_unpublished_events

        def fake_audit_list(*a, **kw):
            events = list(orig_list(*a, **kw))
            if case == "audit_missing_outbox_extra" and events:
                return events[1:]
            if case == "audit_extra_outbox_missing":
                extra = AuditEvent(
                    event_type="intake.shadow.extra",
                    actor="rogue",
                    action="extra",
                    resource="intake/extra",
                    outcome="SUCCESS",
                    correlation_id="corr-extra",
                )
                return [*events, extra]
            return events

        def fake_outbox_list(*a, **kw):
            events = list(orig_outbox(*a, **kw))
            if case == "audit_extra_outbox_missing" and events:
                return events[1:]
            if case in ("audit_missing_outbox_extra", "outbox_extra_only"):
                extra = DomainEvent(
                    event_type="intake.state_changed",
                    payload={"extra": True},
                    tenant_id=drills.STAGING_TENANT_A,
                    aggregate_type="intake",
                    aggregate_id=drills._drill_uuid("extra-outbox"),
                    aggregate_version=1,
                    partition_key=drills.STAGING_TENANT_A,
                    correlation_id=drills._drill_uuid("corr-extra-outbox"),
                    producer="listing_intake_service",
                    schema_ref="#/payloads/IntakeStateChangedV1",
                )
                return [*events, extra]
            return events

        monkeypatch.setattr(bundle.audit_log, "list_events", fake_audit_list)
        monkeypatch.setattr(bundle.outbox_repository, "get_unpublished_events", fake_outbox_list)
        return bundle

    monkeypatch.setattr(persistence_factory, "build_persistence", skewed_build)
    result = drills.run_shadow_drill(config, tmp_path / f"ao-{case}", volume=6)
    assert result["passed"] is False
    assert result["checks"]["audit_outbox_loss"] is False
    reconc = result["audit_outbox_reconciliation"]
    if case == "audit_missing_outbox_extra":
        assert reconc["audit"]["missing"] == 1
        assert reconc["outbox"]["extra"] == 1
        assert result["metrics"]["audit_outbox_loss"] == 1
        assert result["checks"]["audit_reconciliation"] is False
        assert result["checks"]["outbox_reconciliation"] is False
    elif case == "audit_extra_outbox_missing":
        assert reconc["audit"]["extra"] == 1
        assert reconc["outbox"]["missing"] == 1
        assert result["metrics"]["audit_outbox_loss"] == 1
        assert result["checks"]["audit_reconciliation"] is False
        assert result["checks"]["outbox_reconciliation"] is False
    else:
        assert reconc["audit"]["missing"] == 0 and reconc["audit"]["extra"] == 0
        assert reconc["outbox"]["missing"] == 0 and reconc["outbox"]["extra"] == 1
        assert result["checks"]["audit_reconciliation"] is True
        assert result["checks"]["outbox_reconciliation"] is False


@pytest.mark.parametrize("anomaly", ["corrupt", "missing", "orphan"])
def test_shadow_drill_detects_snapshot_anomalies(
    config, tmp_path: Path, monkeypatch, anomaly: str
) -> None:
    from modules.external_data.application.source_snapshots import SourceSnapshotService

    original_reconcile = SourceSnapshotService.reconcile_snapshots

    def anomalous_reconcile(self, tenant_id, bucket, context=None):
        bucket_objs = self.object_store._objects.get(bucket, {})
        first_key = next(iter(sorted(bucket_objs)))
        if anomaly == "corrupt":
            bucket_objs[first_key]["data"] = b'{"corrupted": true}'
        elif anomaly == "missing":
            del bucket_objs[first_key]
        else:
            bucket_objs[f"tenants/{tenant_id}/snapshots/orphan/raw"] = {
                "data": b"orphan",
                "generation": 1,
                "content_type": "text/plain",
                "sha256": hashlib.sha256(b"orphan").hexdigest(),
            }
        return original_reconcile(self, tenant_id, bucket, context=context)

    monkeypatch.setattr(SourceSnapshotService, "reconcile_snapshots", anomalous_reconcile)
    result = drills.run_shadow_drill(config, tmp_path / f"snap-{anomaly}", volume=6)
    assert result["passed"] is False
    assert result["checks"]["snapshot_checksum_reconciliation_rate"] is False
    snap = result["snapshot_reconciliation"]
    if anomaly == "corrupt":
        assert snap["corrupt"] >= 1
        assert result["metrics"]["blocking_findings"] >= 1
    elif anomaly == "missing":
        assert snap["missing"] >= 1
        assert result["metrics"]["blocking_findings"] >= 1
    else:
        assert snap["orphans"] == 1


def test_killswitch_and_restore_drills(config, tmp_path: Path) -> None:
    killswitch = drills.run_killswitch_rollback(config, tmp_path / "killswitch")
    assert killswitch["passed"] is True
    assert killswitch["trigger_detected"] is True  # real checksum mismatch
    assert killswitch["evidence_packet_missing_fields"] == []
    steps = {s["step"]: s for s in killswitch["mechanism_steps"]}
    assert len(steps) == 8
    assert steps[1]["new_enqueue_refused"] is True
    assert steps[3]["stale_fence_rejected"] is True
    assert steps[4]["unpublished_rows_retained"] == 2

    migration = drills.run_migration_reconciliation(tmp_path / "migration", rows_per_tenant=3)
    restore = drills.run_restore_drill(
        tmp_path / "restore", killswitch_result=killswitch, migration_result=migration
    )
    assert restore["passed"] is True, restore["steps"]
    assert restore["unresolved_differences"] == 0
    restore_steps = {s["step"]: s for s in restore["steps"]}
    assert len(restore_steps) == 9  # full §4 order
    assert restore_steps[2]["table_checksums_match"] is True
    assert restore_steps[3]["audit_chain_valid"] is True
    assert restore_steps[5]["redirect_cycles"] == 0
    assert restore_steps[6]["duplicate_active_candidates"] == 0
    assert restore_steps[7]["duplicate_idempotency_keys"] == 0


def test_restore_detects_tampered_copy(config, tmp_path: Path) -> None:
    """A corrupted staging record must surface as unresolved differences."""
    killswitch = drills.run_killswitch_rollback(config, tmp_path / "killswitch")
    migration = drills.run_migration_reconciliation(tmp_path / "migration", rows_per_tenant=3)
    # Tamper the staging record after the drill captured its checksums
    import sqlite3

    conn = sqlite3.connect(migration["staging_db"])
    try:
        conn.execute("DELETE FROM listing_revisions")
        conn.commit()
    finally:
        conn.close()
    # Recompute a stale checksum record so restore compares source-vs-copy: the
    # copy equals the tampered source, so step 2 passes, but step 6 (revision
    # pointers) must fail because listings now lack revisions.
    restore = drills.run_restore_drill(
        tmp_path / "restore", killswitch_result=killswitch, migration_result=migration
    )
    assert restore["passed"] is False
    assert restore["unresolved_differences"] >= 1


def test_write_canary_ladder_blocks_production_units(config, passing_shadow: dict, tmp_path: Path) -> None:
    shadow = copy.deepcopy(passing_shadow)
    migration = {"blocking_findings": 0}
    killswitch = {"kill_switch_verified": True}
    authority = check_release_authority(config)
    result = drills.run_write_canary(
        config,
        tmp_path / "canary",
        shadow_result=shadow,
        migration_result=migration,
        killswitch_result=killswitch,
        authority_report=authority,
    )
    assert result["passed"] is True
    assert result["shadow_validation_errors"] == []
    assert any(
        entry.get("target") == drills.SHADOW_NOT_EXECUTED_TARGET
        and entry.get("release_gate") is True
        for entry in result["not_executed_targets"]
    )
    executed = [u for u in result["units"] if u.get("executed")]
    blocked = [u for u in result["units"] if u.get("blocked")]
    assert [u["unit"] for u in executed] == [1, 2]
    assert all(u["passed"] for u in executed)
    assert [u["unit"] for u in blocked] == [3, 4, 5, 6, 7]


def test_write_canary_halts_without_killswitch_proof(config, passing_shadow: dict, tmp_path: Path) -> None:
    """Unit 2's entry gate requires the kill-switch drill to have passed."""
    authority = check_release_authority(config)
    result = drills.run_write_canary(
        config,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": False},
        authority_report=authority,
    )
    executed = [u["unit"] for u in result["units"] if u.get("executed")]
    assert executed == [1]
    assert result["passed"] is False


def test_uat_fails_closed_without_report(tmp_path: Path) -> None:
    for path in (None, tmp_path / "nope.json", tmp_path):
        result = drills.run_uat(tmp_path / "uat", report_path=path)
        assert result["passed"] is False
        assert result["denominator"] == 8
        assert result["missing_cases"] == _uat_ids(_UAT_PRODUCT_TITLES)
        assert "run_product_e2e.sh" in result["error"]
    wrong = drills.run_uat(tmp_path / "uat", spec=f"fake-tests/e2e/{_UAT_SPEC_FILE}")
    assert wrong["passed"] is False and "UAT spec must be" in wrong["error"]


@pytest.mark.parametrize("mode,target,total,specs", [("product", 8, 130, 18), ("standalone", 9, 9, 1)])
def test_uat_accepts_each_exact_runner_mode(
    tmp_path: Path, mode: str, target: int, total: int, specs: int
) -> None:
    result = _run_uat(tmp_path, _seal_uat(_uat_payload(mode)))
    assert result["passed"] is True, result["validation_errors"]
    assert result["mode"] == mode
    titles = _UAT_PRODUCT_TITLES + ([_UAT_STANDALONE_TITLE] if mode == "standalone" else [])
    for key in ("required_cases", "listed_required_cases", "executed_required_cases", "passed_required_cases"):
        assert result[key] == _uat_ids(titles), key
    assert result["denominator"] == result["intake_spec_cases"] == target
    assert result["total_cases"] == result["passed_cases"] == total
    assert result["counts"]["total_specs"] == specs
    assert result["evidence"]["exit_code"] == 0
    assert drills.validate_uat_drill_result(result) == (True, [])


@pytest.mark.parametrize("mode", ["product", "standalone"])
def test_uat_case_lists_match_the_real_playwright_selection(mode: str) -> None:
    if not (REPO_ROOT / "node_modules/@playwright/test").is_dir():
        pytest.skip("Playwright is not installed in this lane")
    env = {**os.environ, "ODP_NATIVE_BROWSER_SCENARIO_FILE": "/nonexistent/scenario.json"}
    env["ODP_OPERATOR_PRODUCT_GATE"] = "1" if mode == "product" else ""
    env.pop("PLAYWRIGHT_JSON_OUTPUT_NAME", None)
    proc = subprocess.run(
        ["npx", "playwright", "test", drills.DEFAULT_UAT_SPEC, "--list", "--project=chromium", "--reporter=json"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    suites = json.loads(proc.stdout)["suites"]
    listed = [spec["title"] for suite in suites for spec in suite["specs"]]
    titles = _UAT_PRODUCT_TITLES + ([_UAT_STANDALONE_TITLE] if mode == "standalone" else [])
    assert sorted(listed) == sorted(titles)
    assert drills._load_expected_uat_cases(mode=mode)[1] == _uat_ids(titles)


@pytest.mark.parametrize("added", [0, 1])
def test_uat_reads_the_real_recorded_reporter_shape(added: int) -> None:
    """The committed product artifact is a real run; only its age may fail it.

    The runner replaces that file, so its number of cases is not fixed here: one
    case more must read just as well.
    """
    artifact = json.loads((REPO_ROOT / RAW_PLAYWRIGHT_PATH).read_text(encoding="utf-8"))
    payload = artifact["payload"]
    recorded = artifact["counts"]["total_tests"]
    if added:
        suite = next(suite for suite in payload["suites"] if suite["specs"])
        extra = copy.deepcopy(suite["specs"][0])
        extra["title"] = "one more recorded case"
        last = max(a["started_at"] for r in artifact["results"] for a in r["attempts"])
        end = max(r["attempts"][0]["duration_ms"] for r in artifact["results"] if r["attempts"][0]["started_at"] == last)
        start = datetime.fromisoformat(last) + timedelta(milliseconds=end)
        extra["tests"][0]["results"][0].update(startTime=start.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", duration=1)
        suite["specs"].append(extra)
        payload["stats"]["expected"] += 1
    results, counts, parser_errors = parse_playwright_payload(payload, expected_project="chromium")
    root_dir, mode, errors = drills._inspect_uat_config(
        payload, artifact["run"]["command"], run_version=artifact["run"]["version"]
    )
    assert (mode, errors, parser_errors) == ("product", [], [])
    suite_info = drills._inspect_uat_suites(payload, root_dir)
    assert (suite_info["errors"], suite_info["reasons"], suite_info["conflicting"]) == ([], {}, set())
    windows, window_errors = drills._uat_windows(
        artifact["run"]["started_at"], artifact["run"]["ended_at"], payload["stats"]
    )
    assert window_errors == [] and len(windows) == 2
    assert not any(drills._uat_failure_reasons(results, windows))
    assert len(results) == counts["total_tests"] == counts["passed"] == payload["stats"]["expected"] == recorded + added
    assert counts["total_specs"] == 18


@pytest.mark.parametrize(
    "checkout", [_UAT_ROOT, "/home/runner/work/odayplus/odayplus", "/srv/tests/e2e/checkout"]
)
@pytest.mark.parametrize("absolute", [False, True])
def test_uat_accepts_both_reporter_path_forms_from_any_checkout(
    tmp_path: Path, checkout: str, absolute: bool
) -> None:
    prefix = f"{_UAT_ROOT}/tests/e2e/" if absolute else ""
    payload = _uat_payload()
    suite = _uat_suite(payload)
    for spec in suite["specs"]:
        spec["file"] = prefix + _UAT_SPEC_FILE
    moved = suite["specs"][4:]
    del suite["specs"][4:]
    for spec in moved:
        del spec["file"]
    suite["suites"] = [{"title": "group", "specs": moved, "suites": []}]
    payload = json.loads(json.dumps(payload).replace(_UAT_ROOT, checkout))
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is True, result["validation_errors"]


@pytest.mark.parametrize("level", ["suite", "spec", "both"])
@pytest.mark.parametrize(
    "bad_path",
    [
        f"subdir/{_UAT_SPEC_FILE}",
        f"evil/tests/e2e/{_UAT_SPEC_FILE}",
        f"tests/integration/{_UAT_SPEC_FILE}",
        f"../e2e/{_UAT_SPEC_FILE}",
        f"/other/checkout/tests/e2e/{_UAT_SPEC_FILE}",
        # One tests/e2e too many: a real file under the root, but not the spec.
        f"{_UAT_ROOT}/tests/e2e/tests/e2e/{_UAT_SPEC_FILE}",
        f"tests/e2e/{_UAT_SPEC_FILE}",
        f"./tests/e2e/{_UAT_SPEC_FILE}",
        f"tests\\e2e\\{_UAT_SPEC_FILE}",
        "operator-governance.spec.ts",
        123,
    ],
)
@pytest.mark.parametrize("checkout", [_UAT_ROOT, "/srv/tests/e2e/checkout"])
def test_uat_rejects_same_name_and_conflicting_files(
    tmp_path: Path, checkout: str, level: str, bad_path: Any
) -> None:
    if isinstance(bad_path, str):
        bad_path = bad_path.replace(_UAT_ROOT, checkout)
    payload = json.loads(json.dumps(_uat_payload()).replace(_UAT_ROOT, checkout))
    suite = _uat_suite(payload)
    if level in ("suite", "both"):
        suite["file"] = bad_path
    if level in ("spec", "both"):
        for spec in suite["specs"]:
            spec["file"] = bad_path
    report = _packet(tmp_path / "report.json", _seal_uat(payload))
    out_dir = tmp_path / "out"
    assert _cli("uat", out_dir, "--uat-report", str(report)) == 1
    result = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
    assert result["passed"] is False
    if bad_path == "operator-governance.spec.ts" and level == "both":
        assert "missing required UAT cases" in result["error"]  # consistent, but another spec's cases
    else:
        assert "not a canonical spec" in result["error"] or "contradicts its parent" in result["error"]
    for key in ("listed_required_cases", "executed_required_cases", "passed_required_cases", "case_results"):
        assert result[key] == [], key
    assert result["intake_spec_passed_cases"] == 0


def _config(field: str, value: Any):
    return lambda payload: payload["config"].__setitem__(field, value)


def _argv(add: list[str] | None = None, drop: str | None = None):
    def change(payload: dict) -> None:
        argv = payload["config"]["argv"]
        payload["config"]["argv"] = [item for item in argv if item != drop] + (add or [])
    return change


def _first(field: str, value: Any, *, level: str = "attempt"):
    def change(payload: dict) -> None:
        spec = _uat_suite(payload)["specs"][0]
        node = {"spec": spec, "test": spec["tests"][0], "attempt": spec["tests"][0]["results"][0]}[level]
        node[field] = value
    return change


@pytest.mark.parametrize(
    "change,expected",
    [
        (_config("rootDir", "/work/other/tests/e2e"), "configFile"),
        (_config("rootDir", "/work/checkout/tests"), "rootDir"),
        (_config("configFile", "/work/checkout/other.config.ts"), "configFile"),
        (_config("projects", [{"name": "firefox", "testDir": "/work/checkout/tests/e2e"}]), "config.projects"),
        (_config("projects", [{"name": "chromium", "testDir": "/work/x/tests/e2e"}]), "config.projects"),
        (_config("shard", {"current": 1, "total": 2}), "sharded"),
        (_config("grepInvert", {}), "sharded or filtered"),
        (_argv(add=["--grep=canonical"]), "change the selection"),
        (_argv(drop="--retries=0"), "missing required flags"),
        (_argv(drop="tests/e2e/operator-growth.spec.ts"), "neither the full product packet"),
        (lambda payload: payload.pop("errors"), "runner errors"),
        (lambda payload: payload.__setitem__("errors", [{"message": "globalTeardown failed"}]), "globalTeardown failed"),
        (_first("ok", False, level="spec"), "spec.ok"),
        (_first("ok", "true", level="spec"), "spec.ok"),
        (_first("projectName", "firefox", level="test"), "project"),
        (_first("projectId", "firefox", level="test"), "project"),
        (_first("duration", None), "duration is invalid"),
        (_first("duration", -1), "duration is invalid"),
        (_first("duration", True), "duration is invalid"),
        (_first("duration", 1e300), "duration is invalid"),
        (_first("duration", 10**400), "duration is invalid"),
        (_first("startTime", "9999-12-31T23:59:59.999Z"), "duration is invalid"),
        (lambda payload: payload["stats"].__setitem__("duration", 1e300), "stats.duration is invalid"),
        (_first("workerIndex", None), "single worker"),
        (_first("startTime", None), "startTime is invalid"),
        (_first("startTime", "2026-12-28 10:01:00"), "startTime is invalid"),
        (_first("startTime", "2026-12-28T09:59:59.000Z"), "outside the recorded runner window"),
        (_first("duration", 3_600_000), "outside the recorded runner window"),
        (_first("retry", 1), "retry must be strict int 0"),
        (_first("retry", False), "retry must be strict int 0"),
        (_first("status", {"value": "passed"}), "malformed"),
        (_first("status", ["passed"]), "malformed"),
    ],
)
def test_uat_rejects_runner_level_contradictions(tmp_path: Path, change: Any, expected: str) -> None:
    artifact = _seal_uat(_uat_payload())
    payload = artifact["payload"]
    change(payload)
    try:
        artifact = _seal_uat(payload)
    except TypeError:  # the recorder itself refuses it; hand the gate the raw edit
        pass
    result = _run_uat(tmp_path, artifact)
    assert result["passed"] is False
    assert expected in result["error"], result["error"]


def test_uat_requires_the_ninth_case_in_standalone_mode(tmp_path: Path) -> None:
    payload = _uat_payload("standalone")
    _uat_suite(payload)["specs"].pop()
    payload["stats"]["expected"] = 8
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is False
    assert result["missing_cases"] == _uat_ids([_UAT_STANDALONE_TITLE])

    # The product gate folds it into the replay case, so a ninth entry is wrong there.
    payload = _uat_payload()
    _uat_suite(payload)["specs"].append(_uat_spec_entry(_UAT_STANDALONE_TITLE, _UAT_SPEC_FILE))
    payload["stats"]["expected"] = 131
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is False
    assert result["unexpected_spec_cases"] == _uat_ids([_UAT_STANDALONE_TITLE])


@pytest.mark.parametrize(
    "case,listed,executed,passed",
    [
        ("skipped", 8, 7, 7),
        ("failed", 8, 8, 7),
        ("timedOut", 8, 8, 7),
        ("interrupted", 8, 8, 7),
        ("flaky", 8, 8, 7),
        ("expected_failure", 8, 8, 7),
        ("no_result", 8, 7, 7),
        ("no_projects", 8, 7, 7),
        ("unknown_status", 8, 7, 7),
        ("missing", 7, 7, 7),
        ("duplicate", 8, 7, 7),
        ("wrong_project", 8, 7, 7),
        ("two_projects", 8, 7, 7),
        ("wrong_lane", 8, 8, 7),
        ("overlap", 8, 8, 6),
        ("undeclared", 8, 8, 8),
        ("all_skipped", 8, 0, 0),
        ("stats", 8, 8, 8),
    ],
)
def test_uat_separates_listed_executed_and_passed_cases(
    tmp_path: Path, case: str, listed: int, executed: int, passed: int
) -> None:
    payload = _uat_payload()
    specs = _uat_suite(payload)["specs"]
    stats = payload["stats"]
    changed = specs if case == "all_skipped" else specs[:1]
    if case in ("skipped", "all_skipped"):
        for spec in changed:
            spec["tests"][0].update(status="skipped", expectedStatus="skipped")
            spec["tests"][0]["results"][0]["status"] = "skipped"
        stats.update(expected=130 - len(changed), skipped=len(changed))
    elif case in ("failed", "timedOut", "interrupted"):
        specs[0]["ok"] = False
        specs[0]["tests"][0]["status"] = "unexpected"
        specs[0]["tests"][0]["results"][0]["status"] = case
        stats.update(expected=129, unexpected=1)
    elif case == "flaky":
        attempt = specs[0]["tests"][0]["results"][0]
        specs[0]["tests"][0]["status"] = "flaky"
        specs[0]["tests"][0]["results"] = [{**attempt, "status": "failed"}, {**attempt, "retry": 1}]
        stats.update(expected=129, flaky=1)
    elif case == "expected_failure":
        specs[0]["tests"][0]["expectedStatus"] = "failed"
        specs[0]["tests"][0]["results"][0]["status"] = "failed"
    elif case == "no_result":
        specs[0]["tests"][0]["results"] = []
    elif case == "no_projects":
        specs[0]["tests"] = []
        stats["expected"] = 129
    elif case == "unknown_status":
        specs[0]["tests"][0]["results"][0]["status"] = "bogus_unknown"
        stats.update(expected=129, unexpected=1)
    elif case == "missing":
        specs.pop(0)
        stats["expected"] = 129
    elif case == "duplicate":
        specs.append(copy.deepcopy(specs[0]))
        stats["expected"] = 131
    elif case == "wrong_project":
        specs[0]["tests"][0].update(projectName="firefox", projectId="firefox")
    elif case == "two_projects":
        specs[0]["tests"].append({**specs[0]["tests"][0], "projectName": "firefox", "projectId": "firefox"})
    elif case == "wrong_lane":
        specs[0]["tests"][0]["results"][0]["parallelIndex"] = 1
    elif case == "overlap":
        specs[0]["tests"][0]["results"][0]["duration"] = 4002
    elif case == "undeclared":
        specs.append(_uat_spec_entry("fabricated case", _UAT_SPEC_FILE))
        stats["expected"] = 131
    else:
        stats["expected"] = 129
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is False
    assert result["denominator"] == 8
    assert len(result["listed_required_cases"]) == listed
    assert len(result["executed_required_cases"]) == executed
    assert len(result["passed_required_cases"]) == passed
    assert result["intake_spec_passed_cases"] == passed + (case == "undeclared")


@pytest.mark.parametrize("duration,passed", [(4000, True), (4001, True), (4001.5, False), (4002, False)])
def test_uat_single_worker_attempts_may_touch_but_not_overlap(tmp_path: Path, duration: float, passed: bool) -> None:
    """Attempts start 4 s apart; reporter times are whole milliseconds."""
    payload = _uat_payload()
    _uat_suite(payload)["specs"][0]["tests"][0]["results"][0]["duration"] = duration
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is passed, result["error"]
    assert passed or "overlaps another attempt on the single worker" in result["error"]


def test_uat_rejects_a_worker_that_ran_every_case_at_once(tmp_path: Path) -> None:
    payload = _uat_payload()
    for suite in payload["suites"]:
        for spec in suite["specs"]:
            spec["tests"][0]["results"][0]["startTime"] = "2026-12-28T10:01:00.000Z"
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is False and result["passed_required_cases"] == []


@pytest.mark.parametrize("outcome", ["failed", "missing_spec"])
def test_uat_rejects_a_product_packet_with_a_bad_sibling(tmp_path: Path, outcome: str) -> None:
    payload = _uat_payload()
    if outcome == "failed":
        spec = payload["suites"][-1]["specs"][0]
        spec["ok"] = False
        spec["tests"][0]["status"] = "unexpected"
        spec["tests"][0]["results"][0]["status"] = "failed"
        payload["stats"].update(expected=129, unexpected=1)
    else:
        payload["stats"]["expected"] -= len(payload["suites"].pop()["specs"])
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is False
    assert result["passed_required_cases"] == _uat_ids(_UAT_PRODUCT_TITLES)


def test_uat_requires_a_successful_sealed_run_of_the_current_source(
    tmp_path: Path, monkeypatch, uat_source: Path
) -> None:
    root = tmp_path / "source"
    shutil.copytree(uat_source, root)
    monkeypatch.setattr(drills, "UAT_SOURCE_ROOT", root)
    good = _seal_uat(_uat_payload())
    assert _run_uat(tmp_path, good)["passed"] is True

    bare = _run_uat(tmp_path, _uat_payload())
    assert bare["passed"] is False and "not a sealed runner artifact" in bare["error"]
    assert bare["passed_required_cases"] == _uat_ids(_UAT_PRODUCT_TITLES)  # diagnostics kept
    assert "exited 1" in _run_uat(tmp_path, _seal_uat(_uat_payload(), exit_code=1))["error"]
    edited = copy.deepcopy(good)
    edited["run"]["exit_code"] = False
    assert "hash mismatch" in _run_uat(tmp_path, edited)["error"]
    edited = copy.deepcopy(good)
    edited["results"].pop()
    refused = _run_uat(tmp_path, seal_normalized(edited, "normalized_artifact_sha256"))
    assert "do not exactly match parsed payload" in refused["error"]
    assert refused["executed_required_cases"] == refused["passed_required_cases"] == []
    late = _seal_uat(_uat_payload(), ended_at="9999-12-31T23:59:59Z")
    assert "in the future" in _run_uat(tmp_path, late)["error"]
    other = _seal_uat(_uat_payload(), command="npx playwright test")
    assert "run.command does not match" in _run_uat(tmp_path, other)["error"]
    other = _seal_uat(_uat_payload(), environment={"project": "chromium", "workers": "4", "retries": "2"})
    assert "run.environment" in _run_uat(tmp_path, other)["error"]
    unknown = _seal_uat(_uat_payload(), source={"commit_sha": "a" * 40, "tree_sha": "b" * 40})
    assert "cannot be resolved" in _run_uat(tmp_path, unknown)["error"]

    # Harness output may live in the working tree; uncommitted governance YAML must fail closed.
    out_file = root / "docs/evidence/completion/ODP-INTAKE-RELEASE-001/uat.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("record", encoding="utf-8")
    assert _run_uat(tmp_path, good)["passed"] is True

    live_yaml = root / "infra/assisted-listing-intake/live_runtime_evidence.yaml"
    live_yaml.parent.mkdir(parents=True, exist_ok=True)
    live_yaml.write_text("uncommitted: true\n", encoding="utf-8")
    dirty_gov = _run_uat(tmp_path, good)
    assert dirty_gov["passed"] is False
    assert "uncommitted governance YAML" in dirty_gov["error"]
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "record evidence")
    assert _run_uat(tmp_path, good)["passed"] is True

    (root / "product.txt").write_text("v2", encoding="utf-8")
    assert "source is stale" in _run_uat(tmp_path, good)["error"]
    _git(root, "commit", "-qam", "product change")
    assert "source is stale" in _run_uat(tmp_path, good)["error"]


_BAD_INPUTS = {
    "empty": b"",
    "bad_json": b"{not-json",
    "bad_utf8": b'{"payload": "\xff\xfe"}',
    "list": b"[]",
    "null": b"null",
    "null_payload": b'{"payload": null}',
    "deep": b"[" * 200_000,
    "duplicate_key": b'{"payload": {}, "payload": {}}',
    "not_finite": b'{"payload": NaN}',
}


@pytest.mark.parametrize("phase", ["uat", "all"])
def test_run_cli_replaces_a_green_receipt_when_the_report_is_bad(
    tmp_path: Path, capsys, passing_uat: dict, phase: str
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    inputs = _BAD_INPUTS if phase == "uat" else {"bad_utf8": _BAD_INPUTS["bad_utf8"]}
    for label, raw in inputs.items():
        _write_json(out_dir / "uat.json", passing_uat)
        report = tmp_path / f"{label}.json"
        report.write_bytes(raw)
        rc = release_run.main(
            ["--phase", phase, "--uat-report", str(report), "--output-dir", str(out_dir),
             "--work-dir", str(tmp_path / f"work-{label}")]
        )
        summary = json.loads(capsys.readouterr().out)
        assert rc == 1, label
        assert summary["phase_status"]["uat"] is False, label
        saved = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
        assert saved["passed"] is False and saved["report"] == str(report), label
        assert saved["validation_errors"], label
        if phase == "all":
            assert summary["cutover_authorized"] is False


@pytest.mark.parametrize(
    "case",
    ["valid", "all_skipped", "wrong_file", "failed", "zero_suites", "zero_specs", "no_projects", "stats"],
)
def test_run_cli_uat_checks_actual_execution_not_spec_ok(
    tmp_path: Path, capsys, case: str
) -> None:
    """Exercise the original CLI, including the two historical false greens."""
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    payload = _uat_payload("standalone")
    suite = _uat_suite(payload)
    if case == "all_skipped":
        # Playwright considers skipped specs ok, with zero unexpected tests.
        for spec in suite["specs"]:
            spec["tests"][0].update(status="skipped", expectedStatus="skipped")
            spec["tests"][0]["results"][0]["status"] = "skipped"
        payload["stats"].update(expected=0, skipped=9)
    elif case == "wrong_file":
        for node in [suite, *suite["specs"]]:
            node["file"] = f"unrelated/{_UAT_SPEC_FILE}.backup"
    elif case == "failed":
        spec = suite["specs"][0]
        spec["ok"] = False
        spec["tests"][0]["status"] = "unexpected"
        spec["tests"][0]["results"][0]["status"] = "failed"
        payload["stats"].update(expected=8, unexpected=1)
    elif case == "zero_suites":
        payload["suites"] = []
        payload["stats"]["expected"] = 0
    elif case == "zero_specs":
        suite["specs"] = []
        payload["stats"]["expected"] = 0
    elif case == "no_projects":
        suite["specs"][0]["tests"] = []
        payload["stats"]["expected"] = 8
    elif case == "stats":
        payload["stats"]["expected"] = 8
    report = _packet(tmp_path / "report.json", _seal_uat(payload))
    rc = release_run.main([
        "--phase", "uat", "--uat-report", str(report),
        "--output-dir", str(tmp_path / "out"), "--work-dir", str(tmp_path / "work"),
    ])
    summary = json.loads(capsys.readouterr().out)
    saved = json.loads((tmp_path / "out/uat.json").read_text(encoding="utf-8"))
    valid = case == "valid"
    assert rc == (0 if valid else 1)
    assert summary["phase_status"]["uat"] is saved["passed"] is valid
    assert saved["denominator"] == 9
    assert bool(saved["validation_errors"]) is not valid
    assert saved["report"] == str(report)
    if case == "all_skipped":
        assert len(saved["listed_required_cases"]) == 9
        assert saved["executed_required_cases"] == saved["passed_required_cases"] == []
    elif case == "wrong_file":
        assert saved["missing_cases"] == _uat_ids([*_UAT_PRODUCT_TITLES, _UAT_STANDALONE_TITLE])


@pytest.mark.parametrize("field", ["skipped", "unexpected", "flaky"])
def test_uat_receipt_itself_rejects_boolean_zero_stats(tmp_path: Path, field: str) -> None:
    payload = _uat_payload()
    payload["stats"][field] = False  # Python equality must not turn false into integer zero.
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is False
    assert f"stats.{field} must be a strict integer" in result["error"]


def test_direct_run_cli_uat_phase_from_another_directory(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "delivery_toolchain/release/assisted_listing_intake/run.py"),
         "--phase", "uat", "--uat-report", str(_write_json(tmp_path / "bare.json", _uat_payload())),
         "--output-dir", str(tmp_path / "out"), "--work-dir", str(tmp_path / "work")],
        cwd=tmp_path, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 1, proc.stderr
    assert "not a sealed runner artifact" in str(json.loads(proc.stdout)["uat_validation_errors"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("mode", "standalone"), ("mode", None), ("spec", "tests/e2e/operator-governance.spec.ts"),
        ("parser", "custom-parser"), ("denominator", 1), ("denominator", True), ("total_cases", 8),
        ("report", ""), ("error", "failure"), ("validation_errors", ["tampered"]),
        ("executed_required_cases", []), ("listed_required_cases", []), ("case_results", []),
        ("counts.passed", 129), ("counts.skipped", False), ("target_spec_counts.total_tests", 7),
        ("stats.expected", 1), ("evidence.exit_code", 1), ("evidence.exit_code", False),
        ("evidence.artifact_sha256", None), ("evidence.commit_sha", "HEAD"), ("evidence", None),
        ("evidence.native_verification", None), ("evidence.native_verification", []),
        ("evidence.tree_sha", "0" * 40),
        ("evidence.native_verification.native_exit_code", 1),
        ("evidence.native_verification.native_exit_code", False),
        ("evidence.native_verification.browser_returncode", 2),
        ("evidence.native_verification.run_id", " "),
        ("evidence.native_verification.source", {"commit_sha": "0" * 40, "tree_sha": "1" * 40}),
        ("evidence.native_verification.new_url_matches", []),
        ("evidence.native_verification.failure", "native verification exited 1"),
        ("evidence.command", None), ("evidence.command", "npx playwright test"), ("evidence.command", "npx 'unclosed"),
        ("evidence.command", f"npx playwright test tests/e2e/{_UAT_SPEC_FILE} --workers=1 --retries=0 "
         "--project=chromium --reporter=json"),
        ("evidence.runner_receipt", None), ("evidence.runner_receipt.receipt_sha256", None),
        ("evidence.runner_receipt.playwright_sha256", "x" * 64), ("evidence.runner_receipt.generated_at", None),
        ("evidence.runner_receipt.pytest_run", None),
        ("evidence.runner_receipt.pytest_run.started_at", "2026-12-28T09:00:00Z"),
        ("evidence.runner_receipt.runner_completion", None),
        ("evidence.runner_receipt.runner_completion.run_id", "another-run"),
        ("evidence.runner_receipt.runner_completion.stage_exit_codes.pytest", 1),
        ("evidence.runner_receipt.runner_completion.stage_exit_codes.pytest", False),
        ("evidence.runner_receipt.runner_completion.stage_exit_codes", {"playwright": 0}),
    ],
)
def test_validate_uat_drill_result_rejects_tampered_receipts(passing_uat: dict, field: str, value: Any) -> None:
    candidate = copy.deepcopy(passing_uat)
    *parents, key = field.split(".")
    node = candidate
    for parent in parents:
        node = node[parent]
    node[key] = value
    ok, errors = drills.validate_uat_drill_result(candidate)
    assert ok is False
    assert errors
    if "native_verification" in field:
        assert "native_verification" in str(errors)


@pytest.mark.parametrize("field,value", [("retry", 1), ("status", "failed"), ("duration_ms", None), ("started_at", "")])
def test_validate_uat_drill_result_rechecks_each_attempt(passing_uat: dict, field: str, value: Any) -> None:
    candidate = copy.deepcopy(passing_uat)
    candidate["case_results"][0]["attempts"][0][field] = value
    assert drills.validate_uat_drill_result(candidate)[0] is False


def test_run_cli_cutover_rejects_bad_cached_uat_receipts(
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, uat_receipt: bytes, tmp_path: Path, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)], receipt=uat_receipt)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    for name in ("readiness", "migration", "killswitch", "restore", "canary"):
        _write_json(out_dir / f"{name}.json", {"passed": True})
    _write_json(out_dir / "shadow.json", passing_shadow)
    historical = json.loads((REPO_ROOT / _EVIDENCE_BASE / "uat.json").read_text(encoding="utf-8"))
    native_failed = copy.deepcopy(passing_uat)
    native_failed["evidence"]["native_verification"]["native_exit_code"] = 1
    for label, raw, valid in (
        ("missing", None, False),
        ("malformed", b"{bad-json", False),
        ("bad_utf8", b'{"passed": true, "x": "\xff"}', False),
        ("list", b"[]", False),
        ("stub", b'{"passed": true}', False),
        ("historical", json.dumps(historical).encode(), False),
        ("native_failed", json.dumps(native_failed).encode(), False),
        ("valid", json.dumps(passing_uat).encode(), True),
    ):
        (out_dir / "uat.json").unlink(missing_ok=True)
        if raw is not None:
            (out_dir / "uat.json").write_bytes(raw)
        rc = release_run.main(
            ["--phase", "cutover", "--infra-dir", str(infra_copy), "--output-dir", str(out_dir),
             "--work-dir", str(tmp_path / "work")]
        )
        summary = json.loads(capsys.readouterr().out)
        saved = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
        assert rc == (0 if valid else 1), label
        assert summary["cutover_authorized"] is False, label  # a cached receipt never authorizes
        assert saved["drill_gates"]["uat"] is valid, label
        assert bool(saved["uat_validation_errors"]) is not valid, label


@pytest.mark.parametrize(
    "case",
    [
        "pending", "unbound", "other_digest", "browser_digest", "isolated",
        "repackaged_isolated_as_live", "swapped_pytest", "rebuilt_packet",
        "standalone", "skipped", "bare", "bound",
    ],
)
def test_run_cli_all_phase_authorizes_only_a_registered_product_run(
    governed: _GovernedRepo, uat_artifact: dict, tmp_path: Path, capsys, case: str
) -> None:
    report: dict = uat_artifact
    if case == "standalone":
        report = _seal_uat(_uat_payload("standalone"))
    elif case == "skipped":
        payload = _uat_payload()
        for spec in _uat_suite(payload)["specs"]:
            spec["tests"][0].update(status="skipped", expectedStatus="skipped")
            spec["tests"][0]["results"][0]["status"] = "skipped"
        payload["stats"].update(expected=122, skipped=8)
        report = _seal_uat(payload)
    elif case == "bare":
        report = _uat_payload()
    elif case in ("isolated", "repackaged_isolated_as_live"):
        report = _seal_uat(
            _uat_payload(),
            native_verification={
                **uat_artifact["native_verification"],
                "environment": PRODUCT_ENVIRONMENT_ISOLATED,
            },
        )
    completion = _completion(report, environment=PRODUCT_ENVIRONMENT_ISOLATED) if case == "isolated" else (
        _completion(report, environment=PRODUCT_ENVIRONMENT_LIVE) if case == "repackaged_isolated_as_live" else _UNSET
    )
    pytest_env = (
        PRODUCT_ENVIRONMENT_ISOLATED
        if case in ("isolated", "repackaged_isolated_as_live")
        else _UNSET
    )
    path = _packet(tmp_path / "report.json", report, completion=completion, pytest_environment=pytest_env)
    if case != "pending":
        registered = {
            "unbound": None,
            "other_digest": b"another receipt",
            # The browser file alone was enough before; it says nothing about the rest of the run.
            "browser_digest": path.read_bytes(),
            "bare": b"another receipt",
        }
        governed.record(registered[case] if case in registered else _receipt_of(path))
        governed.commit()
        governed.approve()
    if case in ("swapped_pytest", "rebuilt_packet"):
        # Green files of the same run, source and browser result, but not the registered packet.
        kept = _receipt_of(path)
        _packet(path, report, pytest_ended="2026-12-28T10:30:25Z")
        if case == "swapped_pytest":
            path.with_name(Path(RECEIPT_PATH).name).write_bytes(kept)
    out_dir = tmp_path / "out"
    rc = _cli("all", out_dir, "--uat-report", str(path))
    summary = json.loads(capsys.readouterr().out)
    cutover = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
    assert summary["phase_status"]["uat"] is (case not in ("skipped", "bare", "swapped_pytest", "repackaged_isolated_as_live"))
    assert summary["cutover_authorized"] is (case == "bound")
    assert summary["cutover_blocked"] is (case != "bound")
    # Pending gates are a correct block. A register that claims the live run is
    # complete while this evidence says otherwise is drift.
    assert rc == (0 if case in ("pending", "bound") else 1)
    assert cutover["production_flags_disabled"] is True
    assert governed.reads == ([_UAT_OBJECT] if case == "bound" else [])
    if case in ("unbound", "other_digest", "browser_digest", "rebuilt_packet"):
        assert "not recorded in the governed register" in str(cutover["evidence_contradictions"])
    elif case == "swapped_pytest":
        assert "receipt pytest artifact hash mismatch" in str(cutover["uat_validation_errors"])
    elif case == "repackaged_isolated_as_live":
        assert "environment 'live_staging' is not the native_verification environment 'isolated_stack'" in str(
            cutover["uat_validation_errors"]
        )
    elif case == "isolated":
        assert "produced on 'isolated_stack'" in str(cutover["evidence_contradictions"])
    elif case == "standalone":
        assert "full product packet" in str(cutover["evidence_contradictions"])
    elif case == "bound":
        source = cutover["governance_source"]
        assert source["commit"] == _git(governed.root, "rev-parse", "HEAD")
        assert source["file_sha256"] == {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in governed.infra.iterdir()
            if path.name in drills.UAT_GOVERNED_FILES
        }
        assert (source["drift"], source["unverified"]) == ([], [])
    elif case == "pending":
        assert cutover["evidence_contradictions"] == [] and cutover["governance_source"] is None


@pytest.mark.parametrize(
    "case,expected",
    [
        ("missing_native", "missing same-run native_verification"),
        ("native_exit_nonzero", "native_exit_code is 1, expected 0"),
        ("browser_rc_nonzero", "browser_returncode"),
        ("wrong_profile", "profile"),
        ("wrong_web_mode", "web_mode"),
        ("worker_errors", "worker_errors"),
        ("empty_url_manual", "new_url_manual_admissions"),
        ("empty_pure_manual", "pure_manual_admissions"),
        ("empty_parser", "new_url_parser_admissions"),
        ("empty_matches", "new_url_matches"),
        ("source_mismatch", "does not match recorded source"),
        ("source_extra_key", "does not match recorded source"),
        ("browser_rc_differs", "does not match recorded exit_code=0"),
        ("missing_run_id", "missing or unexpected fields"),
        ("blank_run_id", "run_id"),
        ("non_string_run_id", "run_id"),
        ("runner_failure_record", "native verification exited 1"),
        ("failure_beside_success", "native_verification failed: native worker failure was recorded"),
        ("unexpected_field", "missing or unexpected fields"),
        ("empty_row", "new_url_matches"),
        ("foreign_row_key", "new_url_matches"),
        ("null_row_value", "new_url_matches"),
        ("tampered_after_seal", "hash mismatch"),
    ],
)
def test_uat_rejects_missing_failed_or_tampered_native_verification(
    tmp_path: Path, uat_source: Path, capsys, case: str, expected: str
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    src = source_identity(uat_source)
    if case == "missing_native":
        artifact = _seal_uat(_uat_payload(), native_verification=None)
    elif case == "tampered_after_seal":
        artifact = _seal_uat(_uat_payload())
        artifact["native_verification"]["native_exit_code"] = 1
    elif case == "missing_run_id":
        record = _native_verification(src)
        del record["run_id"]
        artifact = _seal_uat(_uat_payload(), native_verification=record)
    elif case == "runner_failure_record":
        # The record run_product_e2e.sh writes when the SQL result is not established.
        artifact = _seal_uat(
            _uat_payload(),
            native_verification={
                "run_id": "5f0c1f5e-3c1b-4a55-9d0e-2f6f3f0a1101", "source": dict(src), "native_exit_code": 1,
                "browser_returncode": 0, "worker_errors": [], "failure": "native verification exited 1",
            },
        )
    else:
        override = {
            "native_exit_nonzero": {"native_exit_code": 1},
            "browser_rc_nonzero": {"browser_returncode": 1},
            "browser_rc_differs": {"browser_returncode": 2},
            "wrong_profile": {"profile": "UNSCOPED"},
            "wrong_web_mode": {"web_mode": "poc"},
            "worker_errors": {"worker_errors": ["NATIVE_PARSER_ROOT_DEADLINE_EXPIRED"]},
            "empty_url_manual": {"new_url_manual_admissions": []},
            "empty_pure_manual": {"pure_manual_admissions": []},
            "empty_parser": {"new_url_parser_admissions": []},
            "empty_matches": {"new_url_matches": []},
            "source_mismatch": {"source": {"commit_sha": "0" * 40, "tree_sha": "1" * 40}},
            "source_extra_key": {"source": {**src, "note": "x"}},
            "blank_run_id": {"run_id": "  "},
            "non_string_run_id": {"run_id": 101},
            "failure_beside_success": {"failure": "native worker failure was recorded"},
            "unexpected_field": {"tenant_id": "tenant-x"},
            "empty_row": {"new_url_matches": [{}]},
            "foreign_row_key": {"new_url_matches": [{"account": "x"}]},
            "null_row_value": {"new_url_matches": [{"match_case_id": None}]},
        }[case]
        artifact = _seal_uat(_uat_payload(), native_verification={**_native_verification(src), **override})

    report = _packet(tmp_path / "report.json", artifact)
    out_dir = tmp_path / "out"
    rc_uat = release_run.main(
        ["--phase", "uat", "--uat-report", str(report), "--output-dir", str(out_dir), "--work-dir", str(tmp_path / "w-u")]
    )
    summary_uat = json.loads(capsys.readouterr().out)
    saved_uat = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
    assert rc_uat == 1, case
    assert summary_uat["phase_status"]["uat"] is False, case
    assert saved_uat["passed"] is False, case
    assert expected in str(saved_uat["validation_errors"]), (case, saved_uat["validation_errors"])

    rc_all = release_run.main(
        ["--phase", "all", "--uat-report", str(report), "--output-dir", str(out_dir), "--work-dir", str(tmp_path / "w-a")]
    )
    summary_all = json.loads(capsys.readouterr().out)
    assert rc_all == 1, case
    assert summary_all["cutover_authorized"] is False, case


def _drop_identity(record: dict, group: str, field: str) -> None:
    for row in record[group]:
        del row[field]


def _other_case(record: dict, group: str) -> None:
    record[group][0]["intake_id"] = "00000000-0000-0000-0000-0000000000ff"


def _one_row_each(record: dict) -> None:
    for group in ("new_url_manual_admissions", "pure_manual_admissions", "new_url_parser_admissions", "new_url_matches"):
        del record[group][1:]


def _many_rows_each(record: dict) -> None:
    """Several parser runs of one Intake are allowed; it still has only one match case."""
    first = record["new_url_parser_admissions"][0]
    record["new_url_parser_admissions"] = [
        first, *({**first, **{key: f"{first[key]}-{index}" for key in ("job_id", "parser_run_id")}} for index in (2, 3))
    ]


def _repeat_row(record: dict, group: str, **changes: str) -> None:
    record[group].append({**record[group][0], **changes})


def _whole_group_of(record: dict, group: str, intake_id: str) -> None:
    for row in record[group]:
        row["intake_id"] = intake_id


@pytest.mark.parametrize("rows", [_one_row_each, _many_rows_each])
def test_run_cli_uat_accepts_one_or_many_native_rows_per_case(tmp_path: Path, uat_source: Path, rows: Any) -> None:
    record = _native_verification(source_identity(uat_source))
    rows(record)
    report = _packet(tmp_path / "report.json", _seal_uat(_uat_payload(), native_verification=record))
    assert _cli("uat", tmp_path / "out", "--uat-report", str(report)) == 0
    saved = json.loads((tmp_path / "out" / "uat.json").read_text(encoding="utf-8"))
    assert saved["passed"] is True and saved["validation_errors"] == []
    assert saved["evidence"]["native_verification"] == record


@pytest.mark.parametrize(
    "change,expected",
    [
        *(
            pytest.param(
                lambda r, group=group, field=field: _drop_identity(r, group, field),
                f"{group}[0] is missing {field}",
                id=f"{group}-without-{field}",
            )
            for group, fields in {
                "new_url_manual_admissions": ("intake_id", "job_id"),
                "pure_manual_admissions": ("intake_id", "job_id"),
                "new_url_parser_admissions": ("intake_id", "job_id", "parser_run_id"),
                "new_url_matches": ("intake_id", "match_case_id", "outcome"),
            }.items()
            for field in fields
        ),
        *(
            pytest.param(
                lambda r, group=group: _other_case(r, group),
                f"{group}[0] intake_id is not confirmed_intake_id",
                id=f"{group}-of-another-case",
            )
            for group in ("new_url_manual_admissions", "new_url_parser_admissions", "new_url_matches")
        ),
        pytest.param(
            lambda r: _other_case(r, "pure_manual_admissions"),
            "pure_manual_admissions rows belong to more than one intake_id",
            id="pure_manual-from-two-cases",
        ),
        pytest.param(
            lambda r: _whole_group_of(r, "pure_manual_admissions", _URL_INTAKE),
            "pure_manual_admissions[0] intake_id must differ from confirmed_intake_id",
            id="pure_manual-in-the-url-case",
        ),
        pytest.param(
            lambda r: r.update(confirmed_intake_id=_MANUAL_INTAKE),
            "new_url_matches[0] intake_id is not confirmed_intake_id",
            id="confirmed-another-case",
        ),
        *(
            pytest.param(
                lambda r, outcome=outcome: r["new_url_matches"][0].update(outcome=outcome),
                f"new_url_matches[0] outcome is '{outcome}', expected 'NEW'",
                id=f"outcome-{outcome}",
            )
            for outcome in ("POSSIBLE_MATCH", "EXACT_DUPLICATE", "new")
        ),
        *(
            pytest.param(
                lambda r, target=target: r[target][0].update(job_id=r["new_url_manual_admissions"][1]["job_id"]),
                "job_id is already used by new_url_manual_admissions[",
                id=f"job-shared-with-{target}",
            )
            for target in ("pure_manual_admissions", "new_url_parser_admissions", "new_url_manual_admissions")
        ),
        pytest.param(lambda r: _repeat_row(r, "new_url_parser_admissions", job_id="another-job"),
                     "[1] parser_run_id is already used by new_url_parser_admissions[0]", id="parser-run-twice"),
        pytest.param(lambda r: _repeat_row(r, "new_url_matches"),
                     "[1] match_case_id is already used by new_url_matches[0]", id="match-case-twice"),
        pytest.param(lambda r: _repeat_row(r, "new_url_matches", match_case_id="another-case"),
                     "holds 2 match cases for one intake_id", id="two-match-cases-of-one-intake"),
        pytest.param(lambda r: r["new_url_matches"][0].update(parser_run_id="another-run"),
                     "new_url_matches[0] parser_run_id is not in new_url_parser_admissions", id="match-of-another-run"),
        pytest.param(lambda r: r["new_url_parser_admissions"][0].update(match_case_id="another-case"),
                     "new_url_parser_admissions[0] match_case_id is not in new_url_matches", id="run-of-another-case"),
        pytest.param(lambda r: r["pure_manual_admissions"][0].update(parser_run_id=r["new_url_parser_admissions"][0]["parser_run_id"]),
                     "pure_manual_admissions[0] parser_run_id belongs to another intake_id", id="manual-refs-url-parser"),
        pytest.param(lambda r: r["pure_manual_admissions"][0].update(match_case_id=r["new_url_matches"][0]["match_case_id"]),
                     "pure_manual_admissions[0] match_case_id belongs to another intake_id", id="manual-refs-url-match"),
    ],
)
def test_run_cli_uat_refuses_native_rows_without_one_case_identity(
    tmp_path: Path, uat_source: Path, change: Any, expected: str
) -> None:
    """The shared native validator is the only reason: the browser report stays 8 of 8 green."""
    record = _native_verification(source_identity(uat_source))
    change(record)
    report = _packet(tmp_path / "report.json", _seal_uat(_uat_payload(), native_verification=record))
    out_dir = tmp_path / "out"
    assert _cli("uat", out_dir, "--uat-report", str(report)) == 1
    saved = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
    assert saved["passed"] is False
    assert any(expected in error for error in saved["validation_errors"]), saved["validation_errors"]
    # The runner's receipt repeats the refusal; nothing else is wrong.
    assert all(
        "native_verification" in error or error.startswith(("receipt does not record", "receipt carries"))
        for error in saved["validation_errors"]
    ), saved["validation_errors"]
    # The cached receipt cannot carry the refused record into the cutover gate.
    assert _cli("cutover", out_dir) == 1
    cutover = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
    assert cutover["cutover_authorized"] is False


_RUNBOOK_FAILURES = {
    # case: (stand-in that fails, message, whether the container had been requested)
    "ok": (None, None, True),
    "dirty_checkout": ("git", None, False),
    "bootstrap": ("make", None, False),
    "web_build": ("npm", None, False),
    "container_not_started": ("docker run", None, True),
    "postgis_never_ready": ("docker exec", "PostGIS was not ready", True),
    "runner": ("runner", None, True),
    "uat": ("uv", None, True),
}


@pytest.mark.parametrize("case", list(_RUNBOOK_FAILURES))
def test_runbook_uat_block_stops_at_the_first_failure_and_cleans_up(tmp_path: Path, case: str) -> None:
    """Run the whole documented block, setup included, with stand-ins for its tools."""
    failing, message, container = _RUNBOOK_FAILURES[case]
    runbook = (REPO_ROOT / "docs/runbooks/assisted-listing-intake-release.md").read_text(encoding="utf-8")
    block = next(b for b in runbook.split("```bash")[1:] if "run_product_e2e.sh" in b.split("```")[0]).split("```")[0]
    calls = tmp_path / "calls"
    for name, label in {
        "delivery_toolchain/e2e/run_product_e2e.sh": "runner", "bin/git": "git", "bin/make": "make", "bin/npm": "npm",
        "bin/docker": "docker $1", "bin/uv": "uv", "bin/sleep": "sleep",
    }.items():
        tool = tmp_path / name
        tool.parent.mkdir(parents=True, exist_ok=True)
        status = "echo ' M product.txt'; exit 0" if label == "git" else "exit 3"
        tool.write_text(
            f'#!/bin/sh\necho "{label} $*" >> "{calls}"\nif [ "{label}" = "{failing}" ]; then {status}; fi\n'
        )
        tool.chmod(0o755)
    # An earlier green packet of the same commit is still on disk.
    _write_json(tmp_path / RAW_PLAYWRIGHT_PATH, {"stale": True})
    proc = subprocess.run(
        ["bash", "-c", textwrap.dedent(block)], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env={**os.environ, "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"},
    )
    made = calls.read_text(encoding="utf-8").splitlines()
    assert (proc.returncode == 0) is (failing is None), proc.stderr
    assert any("--phase uat" in call for call in made) is (case in ("ok", "uat"))
    assert any(call.startswith("runner") for call in made) is (case in ("ok", "runner", "uat"))
    started = [call.split("--name ")[1].split()[0] for call in made if call.startswith("docker run")]
    assert bool(started) is container
    # Whatever happened, the container this block named is removed, and only that one.
    assert [call for call in made if call.startswith("docker rm")] == [f"docker rm rm -f {name}" for name in started]
    assert sum(call.startswith("docker exec") for call in made) <= 60
    if message:
        assert message in proc.stderr


def _set_uat_ref(change: Any):
    def edit(record: dict) -> None:
        target = next(t for t in record["targets"] if t["target"] == drills.UAT_REGISTER_TARGET)
        target["evidence_ref"] = change(*target["evidence_ref"].split("#"))
    return lambda repo: repo.edit("live_runtime_evidence.yaml", edit)


def _set_live(field: str, value: str, unit: int | None = None):
    def edit(record: dict) -> None:
        node = record if unit is None else next(u for u in record["canary_units"] if u["unit"] == unit)
        node[field] = value
    return lambda repo: repo.edit("live_runtime_evidence.yaml", edit)


def _set_target_time(value: str):
    return lambda repo: repo.edit(
        "live_runtime_evidence.yaml", lambda r: [t.__setitem__("completed_at", value) for t in r["targets"]]
    )


def _drop_units(*numbers: int):
    return lambda repo: repo.edit(
        "live_runtime_evidence.yaml",
        lambda r: r.__setitem__("canary_units", [u for u in r["canary_units"] if u["unit"] not in numbers]),
    )


def _ladder_stands_at(*results: int, entered: int):
    """Nothing wrong: units up to ``entered`` were opened and only ``results`` are in."""
    def edit(record: dict) -> None:
        record["canary_units"] = [u for u in record["canary_units"] if u["unit"] in results]
        record["canary_entries"] = [u for u in record["canary_entries"] if u["unit"] <= entered]
    return lambda repo: repo.edit("live_runtime_evidence.yaml", edit)


def _open_unit(number: int):
    """The entry row a task PR merges when the unit may start."""
    def edit(record: dict) -> None:
        record.setdefault("canary_entries", []).append(_entry_row(number))
    return lambda repo: repo.edit("live_runtime_evidence.yaml", edit)


def _add_result(number: int):
    return lambda repo: repo.edit("live_runtime_evidence.yaml", lambda r: r["canary_units"].append(_live_unit(number)))


def _set_approval(owner: str, **fields: Any):
    return lambda repo: repo.edit(
        "release_authority.yaml", lambda r: next(g for g in r["gates"] if g["owner"] == owner).update(fields)
    )


@pytest.mark.parametrize(
    "case,change,expected,drift",
    [
        # Approved records whose content is wrong.
        ("target_before_uat", _set_target_time("2026-12-28T10:29:00Z"), "at or after the whole packet finished", True),
        # The browser stage ended at 10:30:00; the packet, cleanup included, at 10:31:00.
        ("target_before_packet_end", _set_target_time("2026-12-28T10:30:59Z"), "at or after the whole packet finished", True),
        ("recorded_before_target", _set_live("recorded_at", "2026-12-28T10:59:00Z"), "recorded_at precedes", True),
        ("future_record", _set_live("recorded_at", "9999-12-31T23:59:59Z"), "in the future", True),
        ("calendar_edge", _set_live("recorded_at", "0001-01-01T00:00:00+14:00"), "timezone-aware", True),
        ("future_approval", _set_approval("QA", approved_at="9999-01-01T00:00:00Z"), "in the future", True),
        ("local_file_uri", _set_uat_ref(lambda uri, digest: f"file:///tmp/uat.json#{digest}"), "governed external URI", True),
        ("relative_path", _set_uat_ref(lambda uri, digest: f"docs/uat.json#{digest}"), "governed external URI", True),
        ("no_host", _set_uat_ref(lambda uri, digest: f"https:///uat.json#{digest}"), "governed external URI", True),
        ("no_bucket", _set_uat_ref(lambda uri, digest: f"gs:///uat.json#{digest}"), "governed external URI", True),
        ("no_object", _set_uat_ref(lambda uri, digest: f"gs://odp-release-evidence/#{digest}"), "governed external URI", True),
        ("detached_digest", _set_uat_ref(lambda uri, digest: f"{uri} {digest}"), "governed external URI", True),
        ("two_objects", _set_uat_ref(lambda uri, digest: f"gs://b-1/x.json,{uri}#{digest}"), "cannot be read", False),
        ("object_missing", _set_uat_ref(lambda uri, digest: f"{uri}.old#{digest}"), "cannot be read", False),
        ("object_differs", lambda repo: repo.objects.__setitem__(_UAT_OBJECT, repo.objects[_UAT_OBJECT] + b" "), "does not hold", True),
        ("object_not_json", lambda repo: repo.objects.__setitem__(_UAT_OBJECT, b"<html>login</html>"), "does not hold", True),
        # canary_plan order.
        ("unit3_before_record", _set_live("completed_at", "2026-12-28T11:14:00Z", 3), "not after its entry landed at 2026-12-28T11:30:00", True),
        ("unit3_with_entry", _set_live("completed_at", "2026-12-28T11:30:00Z", 3), "not after its entry landed at 2026-12-28T11:30:00", True),
        ("unit5_with_unit4", _set_live("completed_at", "2026-12-28T11:34:00Z", 5), "not after its entry landed at 2026-12-28T11:34:30", True),
        ("unit7_future", _set_live("completed_at", "2199-01-01T00:00:00Z", 7), "in the future", True),
        ("unit4_skipped", _drop_units(4), "unit 5 is recorded without a recorded pass of unit 4", True),
        ("entry_row_malformed", lambda repo: repo.edit("live_runtime_evidence.yaml", lambda r: r["canary_entries"].append({"unit": 3})),
         "must name one production unit once", True),
        ("unit3_unapproved", _set_approval("Security", status="pending"), "recorded without §12 approval", True),
        # Pending: nothing recorded is wrong, the ladder or the last approval is not done.
        ("units_6_7_open", _ladder_stands_at(3, 4, 5, entered=6), "canary register incomplete", False),
        ("privacy_open", lambda repo: (_ladder_stands_at(3, entered=3)(repo), _set_approval("Privacy", status="pending")(repo)),
         "approvals pending", False),
        ("final_approval_open", _set_approval("Release authority", approved_at="2026-12-28T11:20:00Z"),
         "'Release authority' approved_at", False),
    ],
)
def test_run_cli_all_separates_contradictory_claims_from_pending_gates(
    governed: _GovernedRepo, uat_artifact: dict, uat_receipt: bytes, tmp_path: Path, capsys,
    case: str, change: Any, expected: str, drift: bool,
) -> None:
    """Every production flag stays off here; that must not turn a contradiction green."""
    governed.record(uat_receipt)
    change(governed)
    if _git(governed.root, "status", "--porcelain"):
        governed.commit()
    governed.approve()
    out_dir = tmp_path / "out"
    _write_json(out_dir / "cutover.json", {"passed": True, "cutover_authorized": True, "stale_marker": "old"})
    rc = _cli("all", out_dir, "--uat-report", str(_packet(tmp_path / "report.json", uat_artifact)))
    summary = json.loads(capsys.readouterr().out)
    cutover = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
    assert "stale_marker" not in cutover
    assert summary["cutover_authorized"] is False
    assert expected in str(cutover["blocked_reasons"]), cutover["blocked_reasons"]
    assert (expected in str(cutover["evidence_contradictions"])) is drift
    assert rc == (1 if drift else 0), (summary["failed_phases"], cutover["blocked_reasons"])
    assert summary["phase_status"]["uat"] is True
    assert cutover["production_flags_disabled"] is True
    # The registered object is read only when everything that names it holds.
    assert bool(governed.reads) is (case in {
        "two_objects", "object_missing", "object_differs", "object_not_json", "units_6_7_open", "final_approval_open"})


@pytest.mark.parametrize(
    "case,expected,drift",
    [
        ("local_commit_only", "differs from the approved source", True),
        ("uncommitted", "on disk differs from the approved source", True),
        ("swapped_before_check", "used by this run differs", True),
        ("swapped_after_load", "on disk differs from the approved source", True),
        ("approval_withdrawn", "differs from the approved source", True),
        ("approved_source_invalid", "approved governance source is invalid", True),
        ("untested_commit", "is not part of the approved source", True),
        ("remote_unavailable", "is unavailable", False),
        ("branch_missing", "is unavailable", False),
        ("redirected_remote", "redirects the approved repository URL", False),
        ("alternate_infra_dir", "alternate --infra-dir", False),
        ("approved", None, False),
    ],
)
def test_cutover_binds_the_data_it_used_to_the_approved_source(
    governed: _GovernedRepo, uat_receipt: bytes, passing_shadow: dict, passing_uat: dict,
    tmp_path: Path, monkeypatch, case: str, expected: str | None, drift: bool,
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    governed.sign_entry()
    pending = {path.name: path.read_bytes() for path in governed.infra.iterdir()}
    governed.record(uat_receipt)
    recorded = {path.name: path.read_bytes() for path in governed.infra.iterdir()}
    if case != "uncommitted":
        governed.commit()
    if case not in ("local_commit_only", "uncommitted", "swapped_before_check"):
        governed.approve()
    if case == "alternate_infra_dir":
        shutil.copytree(governed.infra, tmp_path / "alternate")
    cfg = load_release_config(tmp_path / "alternate" if case == "alternate_infra_dir" else governed.infra)

    evidence = governed.infra / "live_runtime_evidence.yaml"
    if case == "swapped_before_check":
        # The unapproved record was loaded, then the approved bytes were put back.
        for name, raw in pending.items():
            (governed.infra / name).write_bytes(raw)
    elif case == "swapped_after_load":
        evidence.write_bytes(recorded["live_runtime_evidence.yaml"] + b"# edited\n")
    elif case in ("approval_withdrawn", "approved_source_invalid"):
        if case == "approval_withdrawn":
            _set_approval("Security", status="pending")(governed)
        else:
            evidence.write_text("recorded: maybe\n")
        governed.commit()
        governed.approve()
        _git(governed.root, "reset", "-q", "--hard", "HEAD~1")
    elif case == "untested_commit":
        passing_uat = copy.deepcopy(passing_uat)
        tree = _git(governed.root, "rev-parse", "HEAD^{tree}")
        passing_uat["evidence"]["commit_sha"] = _git(governed.root, "commit-tree", tree, "-m", "unreviewed")
    elif case == "remote_unavailable":
        shutil.rmtree(governed.remote)
    elif case == "branch_missing":
        _git(governed.remote, "update-ref", "-d", "refs/heads/dev")
    elif case == "redirected_remote":
        _git(governed.root, "config", f"url.{tmp_path}/other.insteadOf", str(governed.remote))

    prior = _prior_passing(passing_shadow, passing_uat)
    prior["canary"] = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    result = run_cutover_gate(cfg, tmp_path / "out", prior, fresh_phase_names=set(prior))
    assert result["cutover_authorized"] is (expected is None), result["blocked_reasons"]
    assert result["cutover_blocked"] is (expected is not None)
    assert result["passed"] is not drift, result["blocked_reasons"]
    if expected is not None:
        assert expected in str(result["evidence_contradictions" if drift else "governance_source_errors"])
        # An unproven register never gets to name an object to read.
        assert governed.reads == []
        # The source check is the only thing left that refuses this run.
        assert len(result["blocked_reasons"]) == len(
            result["evidence_contradictions"] + result["governance_source_errors"]
        )


def test_governed_object_reader_uses_the_release_identity(tmp_path: Path, monkeypatch) -> None:
    tool = tmp_path / "bin" / "gcloud"
    tool.parent.mkdir()
    tool.write_text('#!/bin/sh\n[ "$1 $2 $3" = "storage cat gs://bucket-1/uat.json" ] || exit 1\nprintf sealed\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}{os.pathsep}{os.environ['PATH']}")
    assert drills._read_governed_object("gs://bucket-1/uat.json") == b"sealed"
    with pytest.raises(subprocess.CalledProcessError):
        drills._read_governed_object("gs://bucket-1/other.json")


def _sign_all(repo: _GovernedRepo) -> None:
    _approve_all_authority(repo.infra, final="2026-12-28T11:20:00Z")


def _merge_branch(repo: _GovernedRepo, at: str, committed: str, change: Any) -> None:
    """A task branch committed at one time and merged, as GitHub does it, at another."""
    main = _git(repo.root, "symbolic-ref", "--short", "HEAD")
    _git(repo.root, "checkout", "-qb", "task-branch")
    change(repo)
    repo.commit(committed)
    _git(repo.root, "checkout", "-q", main)
    _git(repo.root, "merge", "-q", "--no-ff", "-m", "merge task PR", "task-branch", at=at)


def _merged_approvals(landed_at: str):
    """Signed and committed at 11:20-11:21; only the merge says when they came into force."""
    return (landed_at, lambda repo: _merge_branch(repo, landed_at, "2026-12-28T11:21:00Z", _sign_all))


def _only_privacy(status: str):
    return _set_approval("Privacy", status=status)


@pytest.mark.parametrize(
    "case,steps,after,expected,outcome",
    [
        ("each_unit_entered_on_met_gates", {}, None, None, "authorized"),
        ("approvals_merged_in_time", {"approvals": _merged_approvals("2026-12-28T11:25:00Z")}, None, None, "authorized"),
        # Unit 3 was entered at 11:30 and finished at 11:33:00.
        ("approvals_merged_during_unit_3", {"approvals": _merged_approvals("2026-12-28T11:31:00Z")}, None,
         "canary unit 3 was entered at 2026-12-28T11:30:00+00:00 without §12 approval", "contradiction"),
        ("approvals_merged_after_unit_7", {"approvals": _merged_approvals("2026-12-28T12:01:00Z")}, None,
         "canary unit 3 was entered at", "contradiction"),
        ("evidence_merged_during_unit_3", {
            "evidence": ("2026-12-28T11:31:00Z", lambda repo: _record_live_evidence(repo.infra, receipt=repo.receipt))}, None,
         "without recorded live staging evidence in force", "contradiction"),
        ("approval_withdrawn_during_unit_3", {
            "withdraw": ("2026-12-28T11:31:00Z", _set_approval("Security", status="pending")),
            "restore": ("2026-12-28T11:32:00Z", _set_approval("Security", status="approved"))}, None,
         "withdrew §12 approval: ['Security']", "contradiction"),
        # Unit 3 does not need Privacy; unit 4, entered at 11:33:30, needs every owner.
        ("privacy_before_unit_4", {
            "approvals": ("2026-12-28T11:25:00Z", lambda repo: (_sign_all(repo), _only_privacy("pending")(repo))),
            "privacy": ("2026-12-28T11:33:20Z", _only_privacy("approved"))}, None, None, "authorized"),
        ("privacy_during_unit_4", {
            "approvals": ("2026-12-28T11:25:00Z", lambda repo: (_sign_all(repo), _only_privacy("pending")(repo))),
            "privacy": ("2026-12-28T11:33:40Z", _only_privacy("approved"))}, None,
         "canary unit 4 was entered at 2026-12-28T11:33:30+00:00 without §12 approval: ['Privacy']", "contradiction"),
        # A later unit is entered before the branch holds its predecessor's pass.
        ("unit_5_entered_before_unit_4_result", {"entry5": ("2026-12-28T11:34:05Z", _open_unit(5))}, None,
         "canary unit 5 was entered at 2026-12-28T11:34:05+00:00 without a recorded pass of unit 4", "contradiction"),
        ("result_and_next_entry_in_one_merge", {"result4": None, "entry5": (
            "2026-12-28T11:34:30Z", lambda repo: (_add_result(4)(repo), _open_unit(5)(repo)))}, None, None, "authorized"),
        ("unit3_before_own_entry_retro_after_unit4", {
            "result3": ("2026-12-28T11:33:10Z", lambda repo: repo.edit(
                "live_runtime_evidence.yaml",
                lambda r: r["canary_units"].append({**_live_unit(3), "completed_at": "2026-12-28T11:29:00Z"}),
            )),
            "retrofix3": ("2026-12-28T11:33:40Z", _set_live("completed_at", "2026-12-28T11:34:00Z", 3)),
        }, None, "valid recorded pass of unit 3 after its own entry", "contradiction"),
        ("unit3_before_own_entry_retro_between_3_and_4", {
            "result3": ("2026-12-28T11:33:10Z", lambda repo: repo.edit(
                "live_runtime_evidence.yaml",
                lambda r: r["canary_units"].append({**_live_unit(3), "completed_at": "2026-12-28T11:29:00Z"}),
            )),
            "retrofix3": ("2026-12-28T11:33:40Z", _set_live("completed_at", "2026-12-28T11:31:00Z", 3)),
        }, None, "valid recorded pass of unit 3 after its own entry", "contradiction"),
        ("historical_duplicate_entry_deleted", {
            "entry3": ("2026-12-28T11:30:00Z", lambda repo: (_open_unit(3)(repo), _open_unit(3)(repo))),
            "dedup3": ("2026-12-28T11:33:10Z", lambda repo: repo.edit(
                "live_runtime_evidence.yaml", lambda r: r.__setitem__("canary_entries", [_entry_row(3)])
            )),
        }, None, "not after its entry landed at 2026-12-28T11:33:10", "contradiction"),
        ("budget_spent_before_unit_6", {
            "spent": ("2026-12-28T11:35:20Z", lambda repo: repo.edit("live_runtime_evidence.yaml", lambda r: r.update(error_budget_intact=False))),
            "again": ("2026-12-28T11:36:20Z", lambda repo: repo.edit("live_runtime_evidence.yaml", lambda r: r.update(error_budget_intact=True)))},
         None, "canary unit 6 was entered at 2026-12-28T11:35:30+00:00 without an intact error budget", "contradiction"),
        ("history_unavailable", {}, lambda repo: shutil.rmtree(repo.remote), "entry cannot be verified", "blocked"),
        ("shallow_checkout", {},
         lambda repo: (repo.root / ".git/shallow").write_text(_git(repo.root, "rev-list", "--max-parents=0", "HEAD") + "\n"),
         "this checkout is shallow", "blocked"),
        # The protected branch moved on while this checkout stayed at the approved commit.
        ("remote_product_change", {}, lambda repo: repo.advance_remote("product.txt"),
         "holds later product changes: ['product.txt']", "source"),
        ("record_changed_but_not_merged", {}, lambda repo: (_set_approval("QA", approver="someone-else")(repo), repo.commit()),
         "release_authority.yaml used by this run differs from the approved source", "source"),
        ("remote_release_record", {}, lambda repo: repo.advance_remote(f"{_EVIDENCE_BASE}/uat.json"), None, "authorized"),
    ],
)
def test_run_cli_all_needs_every_unit_entered_on_gates_the_branch_already_met(
    governed: _GovernedRepo, uat_artifact: dict, uat_receipt: bytes, tmp_path: Path, capsys,
    case: str, steps: dict, after: Any, expected: str | None, outcome: str,
) -> None:
    governed.record(uat_receipt, **steps)
    governed.commit()
    governed.approve()
    if after is not None:
        after(governed)
    out_dir = tmp_path / "out"
    rc = _cli("all", out_dir, "--uat-report", str(_packet(tmp_path / "report.json", uat_artifact)))
    summary = json.loads(capsys.readouterr().out)
    cutover, canary = (json.loads((out_dir / f"{name}.json").read_text(encoding="utf-8")) for name in ("cutover", "canary"))
    assert summary["phase_status"]["uat"] is True
    assert summary["cutover_authorized"] is (outcome == "authorized"), cutover["blocked_reasons"]
    assert rc == (0 if outcome in ("authorized", "blocked") else 1), cutover["blocked_reasons"]
    assert governed.reads == ([_UAT_OBJECT] if outcome == "authorized" else [])
    if expected is not None:
        assert expected in str(cutover["blocked_reasons"]), cutover["blocked_reasons"]
        assert (expected in str(cutover["evidence_contradictions"])) is (outcome != "blocked")
    production = [unit for unit in canary["units"] if unit["environment"] == "production"]
    if outcome in ("contradiction", "blocked") or case == "record_changed_but_not_merged":
        # Neither a complete ladder nor any unit that could be released.
        assert canary["production_ladder_complete"] is False
        assert cutover["production_canary"]["ladder_complete"] is False
        assert not any(unit.get("transition_allowed") for unit in production)
    else:
        assert canary["production_ladder_complete"] is True


_LATER_STEPS = dict.fromkeys([*(f"result{unit}" for unit in (3, 4, 5, 6)), *(f"entry{unit}" for unit in (4, 5, 6, 7))])


@pytest.mark.parametrize(
    "case,steps,local,cleared,ready,expected",
    [
        # Nothing has run yet: may unit 3 start?
        ("entry_landed", {}, None, True, False, None),
        ("no_entry_yet", {"entry3": None}, None, False, True, "canary_entries row for unit 3 landed on refs/heads/dev"),
        ("entry_only_local", {"entry3": None}, _open_unit(3), False, False, "live_register_consistent"),
        ("approvals_only_local", {"approvals": None}, _sign_all, False, False, "live_register_consistent"),
        ("evidence_only_local", {"evidence": None, "entry3": None},
         lambda repo: (_record_live_evidence(repo.infra), _open_unit(3)(repo)), False, False, "live_register_consistent"),
        ("local_gate_removed", {"approvals": None},
         lambda repo: repo.edit("canary_plan.yaml", lambda p: p["write_canary_units"][2].__setitem__("entry_gates", ["unit_2_passed"])),
         False, False, "live_register_consistent"),
        ("local_completed_unit_added", {}, _add_result(3), False, False, "live_register_consistent"),
        ("entered_before_approvals", {"approvals": ("2026-12-28T11:31:00Z", _sign_all)}, None, False, False,
         "live_register_consistent"),
        ("branch_unreadable", {}, lambda repo: shutil.rmtree(repo.remote), False, False, "entry cannot be verified"),
    ],
)
def test_run_cli_canary_clears_the_first_unit_only_from_the_protected_branch(
    governed: _GovernedRepo, passing_shadow: dict, uat_receipt: bytes, tmp_path: Path, capsys,
    case: str, steps: dict, local: Any, cleared: bool, ready: bool, expected: str | None,
) -> None:
    out_dir = tmp_path / "out"
    _write_json(out_dir / "shadow.json", passing_shadow)
    _write_json(out_dir / "migration.json", {"blocking_findings": 0})
    _write_json(out_dir / "killswitch.json", {"kill_switch_verified": True})
    governed.record(uat_receipt, **{**_LATER_STEPS, **steps})
    _git(governed.root, "checkout", "-q", "--", ".")  # no unit has a result yet
    governed.approve()
    if local is not None:
        local(governed)
    rc = _cli("canary", out_dir)
    capsys.readouterr()
    canary = json.loads((out_dir / "canary.json").read_text(encoding="utf-8"))
    unit3, *later = [unit for unit in canary["units"] if unit["environment"] == "production"]
    assert unit3.get("transition_allowed", False) is cleared, unit3
    assert unit3.get("ready_for_entry", False) is ready, unit3
    assert not unit3.get("live_result_recorded", False), unit3
    assert not any(unit.get("transition_allowed") for unit in later)
    if cleared:
        assert unit3["awaiting_live_execution"] is True
        assert unit3["entered"]["landed_at"] == "2026-12-28T11:30:00+00:00"
        assert unit3["entered"]["commit"] == _git(governed.root, "rev-parse", "HEAD")
    else:
        assert expected in str(unit3["unmet_entry_gates"])
    # Waiting is a correct block; an entry merged on unmet gates is a contradiction.
    assert rc == (1 if expected == "live_register_consistent" else 0), canary["live_register_errors"]


@pytest.mark.parametrize("contradiction", ["future_unit", "unit4_skipped"])
def test_canary_clears_nothing_while_the_register_contradicts_itself(
    infra_copy: Path, passing_shadow: dict, tmp_path: Path, contradiction: str
) -> None:
    units = [_live_unit(3), _live_unit(5)] if contradiction == "unit4_skipped" else [_live_unit(3)]
    if contradiction == "future_unit":
        units[0]["completed_at"] = "2199-01-01T00:00:00Z"
    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=units)
    cfg = load_release_config(infra_copy)
    result = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    assert result["passed"] is False and result["production_ladder_complete"] is False
    production = [unit for unit in result["units"] if unit["environment"] == "production"]
    assert all(unit["blocked"] and not unit.get("transition_allowed") for unit in production)
    assert "live_register_consistent" in production[0]["unmet_entry_gates"]


_OTHER_RUN = "00000000-0000-0000-0000-00000000ffff"


def _drop_file(name: str):
    return lambda report, artifact: report.with_name(Path(name).name).unlink()


def _restage(**codes: int):
    return lambda report, artifact: _packet(
        report, artifact, completion=_completion(artifact, stage_exit_codes={**dict.fromkeys(PRODUCT_RUNNER_STAGES, 0), **codes})
    )


def _other_packet(**changes: Any):
    """A packet of the same browser file whose rest differs in one point."""
    completion = {key: changes.pop(key) for key in ("runner_exit_code", "cleanup_exit_code", "environment") if key in changes}
    return lambda report, artifact: _packet(report, artifact, completion=_completion(artifact, **completion), **changes)


def _swap_browser_artifact(report: Path, artifact: dict) -> None:
    """A new green browser artifact of the same source beside the receipt of an earlier run."""
    record = {**artifact["native_verification"], "run_id": _OTHER_RUN}
    _write_json(report, seal_normalized({**artifact, "native_verification": record}, "normalized_artifact_sha256"))


def _edit_receipt(change: Any):
    def edit(report: Path, artifact: dict) -> None:
        path = report.with_name(Path(RECEIPT_PATH).name)
        receipt = json.loads(path.read_text(encoding="utf-8"))
        change(receipt)
        _write_json(path, seal_normalized(receipt, "normalized_receipt_sha256"))
    return edit


def _entry(receipt: dict, runner: str) -> dict:
    return next(item for item in receipt["artifacts"] if item["runner"] == runner)


@pytest.mark.parametrize("phase", ["uat", "all"])
@pytest.mark.parametrize(
    "case,change,expected",
    [
        # Browser and native stages are green in every case; only the rest of the run differs.
        ("complete", lambda report, artifact: None, None),
        ("interrupted_before_receipt", _drop_file(RECEIPT_PATH), "product runner completion is unknown"),
        ("pytest_artifact_missing", _drop_file(RAW_PYTEST_PATH), "product runner completion is unknown"),
        ("receipt_malformed", lambda report, artifact: report.with_name(Path(RECEIPT_PATH).name).write_bytes(b'{"a":1,"a":2}'),
         "duplicate JSON key"),
        ("pytest_stage_failed", _restage(pytest=1), "stage pytest exited 1"),
        ("recorder_stage_failed", _restage(recorder=4), "stage recorder exited 4"),
        ("rebuilt_without_runner", lambda report, artifact: _packet(report, artifact, completion=None),
         "the product runner did not finish"),
        ("older_receipt", _swap_browser_artifact, "receipt playwright artifact hash mismatch"),
        ("other_run", lambda report, artifact: _packet(report, artifact, completion=_completion(artifact, run_id=_OTHER_RUN)),
         "is not the native_verification run_id"),
        # Every stage was green; the execution around them was not.
        ("stopped_after_stages", _other_packet(runner_exit_code=143), "runner_exit_code is 143, expected 0"),
        ("cleanup_failed", _other_packet(cleanup_exit_code=9), "cleanup_exit_code is 9, expected 0"),
        ("cleanup_unknown", _other_packet(cleanup_exit_code=None), "cleanup_exit_code is None, expected 0"),
        ("environment_unknown", _other_packet(environment="staging?"), "environment is not recognised"),
        # The Python results of another execution, inside the same time window.
        ("pytest_of_another_run", _other_packet(pytest_run_id=_OTHER_RUN), "is not the pytest artifact run_id"),
        ("pytest_without_run", _other_packet(pytest_run_id=None), "is not the pytest artifact run_id None"),
        ("pytest_ends_in_the_future", _other_packet(pytest_ended="2199-01-01T00:00:00Z", generated="2199-01-01T00:00:01Z"),
         "pytest ended_at is in the future"),
        ("receipt_from_the_future", _other_packet(generated="2199-01-01T00:00:00Z"), "generated_at is in the future"),
        ("older_pytest", lambda report, artifact: _packet(
            report, artifact, pytest_started="2026-12-28T08:00:00Z", pytest_ended="2026-12-28T08:01:00Z"),
         "pytest started_at precedes playwright ended_at"),
        ("other_command", _edit_receipt(lambda r: _entry(r, "playwright").update(command="npx playwright test")),
         "receipt playwright metadata mismatch for command"),
        ("other_tree", _edit_receipt(lambda r: r["tested_source"].update(tree_sha="0" * 40)),
         "receipt tested_source does not match"),
        ("receipt_failed", _edit_receipt(lambda r: r.update(status="failed", exit_code=1)),
         "does not record a passing aggregate execution"),
    ],
)
def test_run_cli_uat_needs_the_receipt_of_a_runner_that_finished(
    uat_artifact: dict, passing_uat: dict, tmp_path: Path, capsys, phase: str, case: str, change: Any, expected: str | None
) -> None:
    if phase == "all" and case not in ("complete", "interrupted_before_receipt", "pytest_stage_failed", "older_receipt", "cleanup_failed", "pytest_of_another_run"):
        phase = "cutover"  # the receipt this report leads to is then read back from the cache
    report = _packet(tmp_path / "report.json", uat_artifact)
    change(report, json.loads(report.read_text(encoding="utf-8")))
    out_dir = tmp_path / "out"
    for name in ("uat", "cutover"):
        _write_json(out_dir / f"{name}.json", {**passing_uat, "stale_marker": "old-green"})
    rc = _cli("all" if phase == "all" else "uat", out_dir, "--uat-report", str(report))
    capsys.readouterr()
    saved = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
    assert "stale_marker" not in saved
    assert rc == (0 if expected is None else 1), saved["validation_errors"]
    assert saved["passed"] is (expected is None)
    # The browser result stays readable as a diagnosis; it is not what is missing.
    assert len(saved["passed_required_cases"]) == 8
    if expected is None:
        assert saved["evidence"]["runner_receipt"]["runner_completion"] == _completion(uat_artifact)
        assert drills.validate_uat_drill_result(saved) == (True, [])
        return
    assert expected in saved["error"], saved["error"]
    if phase == "cutover":
        assert _cli("cutover", out_dir) == 1
        capsys.readouterr()
    if phase != "uat":
        cutover = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
        assert "stale_marker" not in cutover and cutover["cutover_authorized"] is False
        assert cutover["drill_gates"]["uat"] is False


@pytest.mark.parametrize(
    "window,last_attempt,passed",
    [
        # Reporter stats end at 10:10:05.000, in milliseconds.
        ({}, "2026-12-28T10:10:04.001Z", True),
        ({}, "2026-12-28T10:10:04.002Z", False),
        ({}, "2026-12-28T10:10:04.500Z", False),
        # The runner writes whole seconds, so its end may be up to one second earlier.
        ({"ended_at": "2026-12-28T10:10:04Z"}, None, True),
        ({"ended_at": "2026-12-28T10:10:03Z"}, None, False),
    ],
)
def test_uat_applies_each_clock_precision_only_to_its_own_window(
    tmp_path: Path, window: dict, last_attempt: str | None, passed: bool
) -> None:
    payload = _uat_payload()
    if last_attempt is not None:
        payload["suites"][-1]["specs"][-1]["tests"][0]["results"][0]["startTime"] = last_attempt
    result = _run_uat(tmp_path, _seal_uat(payload, **window))
    assert result["passed"] is passed, result["validation_errors"]
    if not passed:
        assert "outside the re" in result["error"]


@pytest.mark.parametrize(
    "case", ["duplicate_passed", "not_finite", "directory", "unreadable", "report_in_closed_directory", "name_too_long"]
)
def test_run_cli_leaves_no_green_verdict_when_an_input_cannot_be_trusted_or_read(
    tmp_path: Path, passing_shadow: dict, passing_uat: dict, capsys, case: str
) -> None:
    out_dir = tmp_path / "out"
    for name in ("readiness", "migration", "killswitch", "restore", "canary"):
        _write_json(out_dir / f"{name}.json", {"passed": True})
    _write_json(out_dir / "shadow.json", passing_shadow)
    _write_json(out_dir / "cutover.json", {"passed": True, "cutover_authorized": True, "stale_marker": "old-green"})
    cached = out_dir / "uat.json"
    _write_json(cached, {**passing_uat, "stale_marker": "old-green"})
    closed = tmp_path / "closed"
    try:
        if case in ("report_in_closed_directory", "name_too_long"):
            report = closed / "report.json" if case == "report_in_closed_directory" else tmp_path / ("x" * 300)
            closed.mkdir()
            closed.chmod(0)
            assert _cli("uat", out_dir, "--uat-report", str(report)) == 1
            assert "cannot be read" in json.loads(cached.read_text(encoding="utf-8"))["error"]
        elif case == "duplicate_passed":
            # json.loads keeps the last of two contradictory verdicts.
            cached.write_bytes(b'{"passed": false, ' + json.dumps(passing_uat).encode()[1:])
        elif case == "not_finite":
            cached.write_bytes(b'{"note": NaN, ' + json.dumps(passing_uat).encode()[1:])
        else:
            cached.unlink()
            cached.mkdir() if case == "directory" else cached.write_text("{}")
            cached.chmod(0)
        capsys.readouterr()
        assert _cli("cutover", out_dir) == 1
    finally:
        closed.chmod(0o700) if closed.exists() else None
        cached.chmod(0o700)
    summary = json.loads(capsys.readouterr().out)
    saved = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
    assert "stale_marker" not in saved and saved["passed"] is saved["cutover_authorized"] is False
    assert summary["cutover_authorized"] is False
    assert saved["drill_gates"]["uat"] is False and saved["uat_validation_errors"]


@pytest.mark.parametrize("case", ["drift", "unreadable", "bad_utf8", "crash"])
def test_run_cli_replaces_old_verdicts_even_when_the_run_stops_early(
    infra_copy: Path, tmp_path: Path, monkeypatch, case: str
) -> None:
    register = infra_copy / "release_authority.yaml"
    out_dir = tmp_path / "out"
    for name in ("uat", "cutover", "release-drill-report"):
        _write_json(out_dir / f"{name}.json", {"passed": True, "cutover_authorized": True, "production_ready": True})
    if case == "drift":
        register.write_text("gates: []\n")
    elif case == "unreadable":
        register.unlink()
        register.mkdir()
    elif case == "bad_utf8":
        register.write_bytes(b"gates: \xff\n")
    else:
        def stop(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("stopped")
        monkeypatch.setattr(drills, "run_migration_reconciliation", stop)
    with pytest.raises(RuntimeError) if case == "crash" else contextlib.nullcontext():
        assert _cli("all", out_dir, "--infra-dir", str(infra_copy)) == 2
    for name in ("uat", "cutover", "release-drill-report"):
        saved = json.loads((out_dir / f"{name}.json").read_text(encoding="utf-8"))
        assert saved["passed"] is False and saved.get("cutover_authorized", False) is False, name
        assert "production_ready" not in saved


@pytest.mark.parametrize("case", ["first_output_blocked", "closed_directory", "first_result_not_written"])
def test_run_cli_all_that_cannot_write_leaves_no_verdict_that_counts(
    tmp_path: Path, monkeypatch, capsys, case: str
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    old = {"passed": True, "cutover_authorized": True, "production_ready": True}
    for name in ("cutover", "release-drill-report"):
        _write_json(out_dir / f"{name}.json", old)
    first = out_dir / "readiness.json"
    if case == "first_output_blocked":
        first.mkdir()
    elif case == "closed_directory":
        out_dir.chmod(0o500)
    else:
        write = release_run._write

        def full_disk(directory: Path, name: str, payload: dict) -> None:
            if name == "readiness" and "release_authority" in payload:
                raise OSError(28, "No space left on device")
            write(directory, name, payload)

        monkeypatch.setattr(release_run, "_write", full_disk)
    if case != "first_result_not_written":
        monkeypatch.setattr(release_run, "run_readiness", lambda *_args: pytest.fail("a phase ran"))
    try:
        with pytest.raises(OSError) if case == "first_result_not_written" else contextlib.nullcontext():
            assert _cli("all", out_dir) == 2
    finally:
        out_dir.chmod(0o700)
    printed = capsys.readouterr()
    saved = {name: json.loads((out_dir / f"{name}.json").read_text()) for name in ("cutover", "release-drill-report")}
    if case == "closed_directory":
        # Nothing could be replaced, so the run itself has to disown what is there.
        assert saved["cutover"] == old
        assert all(name in printed.err for name in ("cutover.json", "release-drill-report.json"))
    else:
        assert all(row["passed"] is row["cutover_authorized"] is False for row in saved.values()), saved
    if case != "first_result_not_written":
        verdict = json.loads(printed.out)
        assert verdict["passed"] is verdict["cutover_authorized"] is False and "earlier files" in verdict["error"]

    # Once the directory works again the same command gives a verdict of its own.
    monkeypatch.undo()
    if first.is_dir():
        first.rmdir()
    assert _cli("cutover", out_dir) == 1
    capsys.readouterr()
    again = json.loads((out_dir / "cutover.json").read_text())
    assert again["cutover_authorized"] is False and "checked_at" in again


def _put(node: dict, path: tuple[str, ...], value: Any) -> None:
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value


def _attempt(**fields: Any):
    return lambda receipt: receipt["case_results"][0]["attempts"][0].update(fields)


@pytest.mark.parametrize(
    "label,mutator",
    [
        ("test_id_array", lambda d: d["case_results"][0].__setitem__("test_id", ["nested", "array"])),
        ("test_id_object", lambda d: d["case_results"][0].__setitem__("test_id", {"nested": "object"})),
        ("mode_array", lambda d: d.__setitem__("mode", ["product"])),
        ("digest_array", lambda d: d["evidence"].__setitem__("artifact_sha256", ["bad"])),
        ("attempt_status_object", lambda d: d["case_results"][0]["attempts"][0].__setitem__("status", {"ok": True})),
        ("attempts_scalar", lambda d: d["case_results"][0].__setitem__("attempts", 1)),
        ("stats_list", lambda d: d.__setitem__("stats", [])),
        ("huge_duration", _attempt(duration_ms=1e300)),
        ("huge_integer_duration", _attempt(duration_ms=10**400)),
        ("huge_stats_duration", lambda d: d["stats"].__setitem__("duration", 1e300)),
        ("calendar_end", _attempt(started_at="9999-12-31T23:59:59.999Z")),
        ("runner_calendar_end", lambda d: d["evidence"].__setitem__("ended_at", "9999-12-31T23:59:59Z")),
        ("before_runner", _attempt(started_at="2026-12-28T09:59:59.000Z")),
        ("after_runner", _attempt(started_at="2026-12-28T10:31:00.000Z")),
        ("outside_stats", _attempt(started_at="2026-12-28T10:29:00.000Z")),
        ("overlap", _attempt(duration_ms=4002)),
        # The reporter's own clock has milliseconds: its window ends at 10:10:05.000.
        ("half_second_after_stats", _attempt(started_at="2026-12-28T10:10:04.500Z")),
        ("command_missing", lambda d: d["evidence"].pop("command")),
        ("command_of_other_mode", lambda d: d["evidence"].__setitem__(
            "command", f"npx playwright test tests/e2e/{_UAT_SPEC_FILE} --workers=1 --retries=0 --project=chromium --reporter=json")),
        ("runner_stage_failed", lambda d: d["evidence"]["runner_receipt"]["runner_completion"]["stage_exit_codes"].update(pytest=1)),
        ("runner_receipt_missing", lambda d: d["evidence"].pop("runner_receipt")),
        *(
            (f"runner_receipt_{label}", lambda d, path=path, value=value: _put(d["evidence"]["runner_receipt"], path, value))
            for label, path, value in (
                ("exit", ("runner_completion", "runner_exit_code"), 143),
                ("cleanup", ("runner_completion", "cleanup_exit_code"), 9),
                ("pytest_run_id", ("pytest_run_id",), "00000000-0000-0000-0000-00000000ffff"),
                ("future_pytest", ("pytest_run", "ended_at"), "2199-01-01T00:00:00Z"),
                ("future_end", ("generated_at",), "2199-01-01T00:00:00Z"),
            )
        ),
    ],
)
def test_run_cli_cutover_overwrites_green_receipt_on_a_bad_cached_uat(
    tmp_path: Path, passing_shadow: dict, passing_uat: dict, capsys, label: str, mutator: Any
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    for name in ("readiness", "migration", "killswitch", "restore", "canary"):
        _write_json(out_dir / f"{name}.json", {"passed": True})
    _write_json(out_dir / "shadow.json", passing_shadow)
    # Seed a stale green cutover.json that MUST be overwritten on failure.
    _write_json(out_dir / "cutover.json", {"passed": True, "cutover_authorized": True, "stale_marker": "old-green"})

    bad_uat = copy.deepcopy(passing_uat)
    mutator(bad_uat)
    _write_json(out_dir / "uat.json", bad_uat)

    rc = release_run.main(["--phase", "cutover", "--output-dir", str(out_dir), "--work-dir", str(tmp_path / "work")])
    summary = json.loads(capsys.readouterr().out)
    saved = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
    assert rc == 1, label
    assert summary["cutover_authorized"] is False, label
    assert "stale_marker" not in saved, label
    assert saved["passed"] is False, label
    assert saved["cutover_authorized"] is False, label
    assert saved["drill_gates"]["uat"] is False, label
    assert saved["uat_validation_errors"], label


_RUNNER_CHAIN = {
    # case: (handoff, recorder, diagnosis kept in uat.json)
    "same_run": (0, 0, None),
    "native_exit_nonzero": (1, 1, "native verification exited 1"),
    "worker_failure": (1, 1, "native worker failure was recorded"),
    "no_result": (1, 1, "supplied no readable result"),
    "other_run_id": (0, 1, "run_id does not match ODP_E2E_RUN_ID"),
    "other_source": (0, 1, "source/tree does not match recorded source"),
    "dropped_rows": (0, 1, "new_url_matches must be a non-empty list"),
    "browser_failed": (1, 1, "native verification and Playwright exits disagree"),
    "standalone_recorder": (0, 0, "missing same-run native_verification"),
}


@pytest.mark.parametrize("case", list(_RUNNER_CHAIN))
def test_product_runner_record_decides_uat_cache_and_cutover(
    uat_source: Path, passing_shadow: dict, tmp_path: Path, capsys, monkeypatch, case: str
) -> None:
    """One record: real writer, run_product_e2e.sh handoff, recorder, UAT CLI, cached cutover CLI."""
    from delivery_toolchain.e2e import record_playwright_results
    from delivery_toolchain.release.assisted_listing_intake import run as release_run
    from tests.support.intake_score_synthetic import (
        NATIVE_VERIFICATION_ADMISSION_KEYS,
        write_native_verification_result,
    )

    handoff_rc, recorder_rc, diagnosis = _RUNNER_CHAIN[case]
    runner = (REPO_ROOT / "delivery_toolchain/e2e/run_product_e2e.sh").read_text(encoding="utf-8")
    handoff = runner.split('"$native_status" "$playwright_status" <<\'PY\'\n', 1)[1].split("\nPY\n", 1)[0]
    source = source_identity(uat_source)
    env = {
        **os.environ,
        "ODP_E2E_RUN_ID": "5f0c1f5e-3c1b-4a55-9d0e-2f6f3f0a1101",
        "ODP_E2E_TESTED_SOURCE_SHA": source["commit_sha"],
        "ODP_E2E_TESTED_TREE_SHA": source["tree_sha"],
    }
    result, failure, native = (tmp_path / f"{name}.json" for name in ("result", "failure", "native"))
    if case != "no_result":
        evidence = {
            key: value for key, value in _native_verification(source).items()
            if key not in ("run_id", "source", "native_exit_code", "profile", "environment")
        }
        for key in NATIVE_VERIFICATION_ADMISSION_KEYS:
            evidence[key] = [{**row, "account": "must-not-leak"} for row in evidence[key]]
        write_native_verification_result(evidence, profile="URL_MANUAL", destination=result, environ=env)
    if case == "worker_failure":
        _write_json(failure, {"first_failure": {"kind": "worker", "stage": "match", "account": "must-not-leak"}})
    browser_exit = 1 if case == "browser_failed" else 0
    native_exit = 1 if case == "native_exit_nonzero" else 0
    handed = subprocess.run(
        [sys.executable, "-c", handoff, str(result), str(failure), str(native), str(native_exit), str(browser_exit)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert handed.returncode == handoff_rc, handed.stderr
    record = json.loads(native.read_text(encoding="utf-8"))
    if case == "other_source":
        record["source"]["tree_sha"] = "0" * 40
    elif case == "dropped_rows":
        record["new_url_matches"] = []
    _write_json(native, record)

    recorder_env = {**env, "ODP_E2E_NATIVE_VERIFICATION_FILE": str(native)}
    if case == "other_run_id":
        recorder_env["ODP_E2E_RUN_ID"] = "00000000-0000-0000-0000-00000000ffff"
    elif case == "standalone_recorder":
        del recorder_env["ODP_E2E_RUN_ID"], recorder_env["ODP_E2E_NATIVE_VERIFICATION_FILE"]
    payload = _uat_payload()  # every browser case is green in every row of this table
    report = tmp_path / "raw_playwright_results.json"
    assert record_playwright_results.main(
        ["--payload", str(_write_json(tmp_path / "payload.json", payload)), "--output", str(report),
         "--source-sha", source["commit_sha"], "--tree-sha", source["tree_sha"],
         "--command", shlex.join(["npx", "playwright", *payload["config"]["argv"][2:]]),
         "--version", "Version 1.61.1", "--started-at", "2026-12-28T10:00:00Z",
         "--ended-at", "2026-12-28T10:30:00Z", "--exit-code", str(browser_exit),
         "--project", "chromium", "--workers", "1", "--retries", "0"],
        environ=recorder_env,
    ) == recorder_rc
    recorded = report.read_bytes()
    _packet(report, json.loads(recorded))
    assert json.loads(report.read_bytes()) == json.loads(recorded)

    out_dir = tmp_path / "out"
    for name in ("readiness", "migration", "killswitch", "restore", "canary"):
        _write_json(out_dir / f"{name}.json", {"passed": True})
    _write_json(out_dir / "shadow.json", passing_shadow)
    repo_infra = uat_source / "infra" / "assisted-listing-intake"
    monkeypatch.setattr(
        release_run, "load_release_config", lambda infra_dir=None: load_release_config(infra_dir or repo_infra)
    )
    capsys.readouterr()
    common = ["--output-dir", str(out_dir), "--work-dir", str(tmp_path / "work")]
    uat_rc = release_run.main(["--phase", "uat", "--uat-report", str(report), *common])
    summary = json.loads(capsys.readouterr().out)
    saved = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
    cutover_rc = release_run.main(["--phase", "cutover", *common])
    capsys.readouterr()
    cutover = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))

    valid = diagnosis is None
    assert uat_rc == cutover_rc == (0 if valid else 1), saved["validation_errors"]
    assert summary["phase_status"]["uat"] is saved["passed"] is cutover["drill_gates"]["uat"] is valid
    assert cutover["cutover_authorized"] is False
    assert (saved["denominator"], len(saved["passed_required_cases"])) == (8, 8)
    assert "must-not-leak" not in report.read_text(encoding="utf-8")
    kept = saved["evidence"]["native_verification"]
    if valid:
        assert kept == record and kept["run_id"] == env["ODP_E2E_RUN_ID"]
        assert kept["environment"] == PRODUCT_ENVIRONMENT_ISOLATED
        return
    assert diagnosis in saved["error"], saved["error"]
    assert diagnosis in str(cutover["uat_validation_errors"])
    if case == "standalone_recorder":
        assert kept is None
    else:
        assert diagnosis in kept["failure"]
        assert kept["native_exit_code"] == (native_exit if case != "other_run_id" and case != "other_source" else None)
    if case == "worker_failure":
        assert kept["worker_errors"] == [{"kind": "worker", "stage": "match"}]


def test_run_cli_uat_rejects_standalone_with_extra_canonical_sibling(tmp_path: Path, capsys) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    payload = _uat_payload("standalone")
    payload["suites"].append(
        {
            "title": "operator-governance.spec.ts",
            "file": "operator-governance.spec.ts",
            "specs": [_uat_spec_entry("extra sibling case", "operator-governance.spec.ts")],
            "suites": [],
        }
    )
    payload["stats"]["expected"] = 10
    report = _packet(tmp_path / "standalone-sibling.json", _seal_uat(payload))
    out_dir = tmp_path / "out"
    rc = release_run.main(
        ["--phase", "uat", "--uat-report", str(report), "--output-dir", str(out_dir), "--work-dir", str(tmp_path / "work")]
    )
    summary = json.loads(capsys.readouterr().out)
    saved = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
    assert rc == 1
    assert summary["phase_status"]["uat"] is False
    assert saved["passed"] is False
    assert saved["validation_errors"]
    assert summary["uat_validation_errors"] == saved["validation_errors"]
    assert "unexpected sibling specs" in saved["error"]


@pytest.mark.parametrize(
    "change,expected",
    [
        (_config("workers", 2), "config.workers"),
        (_config("metadata", {"actualWorkers": 2}), "actualWorkers"),
        (_config("grep", {"source": "foo"}), "grep filter"),
        (_config("tags", ["@smoke"]), "tags filter"),
        (_config("version", "1.50.0"), "contradicts config.version"),
        (lambda p: p["config"]["projects"][0].__setitem__("retries", 1), "retries"),
        (lambda p: p["config"]["projects"][0].__setitem__("repeatEach", 2), "repeatEach"),
        (lambda p: p["config"]["projects"][0].__setitem__("metadata", {"actualWorkers": 2}), "actualWorkers"),
        (_first("errors", [{"message": "attempt error on pass"}]), "attempt error on pass"),
        (_first("errors", "not-a-list"), "errors must be a list"),
        (_first("error", {"message": "singular error"}), "singular error"),
        (lambda p: _uat_suite(p)["specs"][0]["tests"][0]["results"][0].pop("errors"), "attempt 0 errors is missing"),
        (lambda p: p["stats"].__setitem__("startTime", "2026-12-28T09:59:59.000Z"), "stats window"),
        (lambda p: p["stats"].__setitem__("duration", 2_000_000.0), "stats window"),
        (_first("startTime", "2026-12-28T10:00:01.000Z"), "stats window"),
        (_first("duration", 700_000), "stats window"),
        (_first("startTime", "2026-12-28T10:10:04.500Z"), "outside the reporter stats window"),
    ],
)
def test_uat_rejects_reporter_config_attempt_error_and_stats_window_contradictions(
    tmp_path: Path, change: Any, expected: str
) -> None:
    artifact = _seal_uat(_uat_payload())
    payload = artifact["payload"]
    change(payload)
    result = _run_uat(tmp_path, _seal_uat(payload))
    assert result["passed"] is False
    assert expected in result["error"], result["error"]


def test_uat_denominator_excludes_wrong_path_and_conflicts(tmp_path: Path) -> None:
    # Wrong path on all target specs -> listed=0, executed=0, passed=0, missing=8
    bad_path_payload = _uat_payload()
    suite = _uat_suite(bad_path_payload)
    suite["file"] = f"evil/tests/e2e/{_UAT_SPEC_FILE}"
    for spec in suite["specs"]:
        spec["file"] = f"evil/tests/e2e/{_UAT_SPEC_FILE}"
    bad_path_res = _run_uat(tmp_path / "wrong-path", _seal_uat(bad_path_payload))
    assert bad_path_res["passed"] is False
    assert bad_path_res["listed_required_cases"] == []
    assert bad_path_res["executed_required_cases"] == []
    assert bad_path_res["passed_required_cases"] == []
    assert len(bad_path_res["missing_cases"]) == 8

    # Suite says governance while spec says intake -> conflicting spec excluded from listed/executed/passed
    conflict_payload = _uat_payload()
    conflict_suite = _uat_suite(conflict_payload)
    conflict_suite["file"] = "operator-governance.spec.ts"
    conflict_res = _run_uat(tmp_path / "conflict", _seal_uat(conflict_payload))
    assert conflict_res["passed"] is False
    assert conflict_res["listed_required_cases"] == []
    assert conflict_res["executed_required_cases"] == []
    assert conflict_res["passed_required_cases"] == []
    assert len(conflict_res["missing_cases"]) == 8


# ---------------------------------------------------------------------------
# Live runtime evidence register (governed cutover path)
# ---------------------------------------------------------------------------

_EVIDENCE_BASE = "docs/evidence/completion/ODP-INTAKE-RELEASE-001"
_UAT_OBJECT = "gs://odp-release-evidence/intake-v1/live/PRODUCT_E2E_EXECUTION_RECEIPT.json"


def _approve_all_authority(
    infra: Path, *, entry: str = "2026-12-28T11:20:00Z", final: str = "2026-12-28T12:00:00Z"
) -> None:
    """Simulate the owners approving every §12 row before unit 3 (11:33).

    The release authority signs its own row again after unit 7 (11:37).
    """
    authority_path = infra / "release_authority.yaml"
    register = yaml.safe_load(authority_path.read_text())
    for gate in register["gates"]:
        gate["status"] = "approved"
        gate["approver"] = "release-authority@example.com"
        gate["approved_at"] = final if gate["owner"] == "Release authority" else entry
        gate["evidence_ref"] = f"{_EVIDENCE_BASE}/release-drill-report.json"
    authority_path.write_text(yaml.safe_dump(register))


def _record_live_evidence(
    infra: Path, *, canary_units=None, error_budget: bool = True, receipt: bytes | None = None
) -> None:
    """Simulate the human release authority recording live runtime evidence."""
    path = infra / "live_runtime_evidence.yaml"
    record = yaml.safe_load(path.read_text())
    record["recorded"] = True
    record["recorded_by"] = "release-authority@example.com"
    record["recorded_at"] = "2026-12-28T11:15:00Z"
    record["evidence_ref"] = "gs://odp-release-evidence/intake-v1/live/"
    record["error_budget_intact"] = error_budget
    for target in record["targets"]:
        target["status"] = "completed"
        target["completed_at"] = "2026-12-28T11:00:00Z"
        target["evidence_ref"] = f"gs://odp-release-evidence/intake-v1/live/{target['target']}.json"
        if receipt and target["target"] == "live_staging_e2e_gcs_cloud_tasks_pubsub":
            target["evidence_ref"] = f"{_UAT_OBJECT}#sha256:{sha256_bytes(receipt)}"
    record["canary_units"] = canary_units or []
    path.write_text(yaml.safe_dump(record))


def _entry_row(unit: int) -> dict:
    return {
        "unit": unit,
        "admitted_by": "release-authority@example.com",
        "evidence_ref": f"gs://odp-release-evidence/intake-v1/live/canary-entry-{unit}.json",
    }


def _history(cfg: Any, *, opened: bool = True) -> dict[str, Any]:
    """The branch history of a ladder that reached the results in ``cfg`` one merge at a time."""
    authority = copy.deepcopy(cfg.release_authority)
    for gate in authority["gates"]:
        gate["approved_at"] = "2026-12-28T11:20:00Z"
    results = sorted(cfg.live_evidence.get("canary_units") or [], key=lambda row: row["unit"])
    versions = []
    for index in range(len(results) + 1):
        if index == 5 or (index and not results[index - 1]["passed"]):
            break  # nothing is opened after unit 7 or after a failed unit
        live = {
            **copy.deepcopy(cfg.live_evidence),
            "canary_units": copy.deepcopy(results[:index]),
            "canary_entries": [_entry_row(unit) for unit in range(3, 4 + index)] if opened else [],
        }
        landed_at = datetime(2026, 12, 28, 11, 32 + index, 30, tzinfo=UTC)
        config = dataclasses.replace(cfg, release_authority=authority, live_evidence=live)
        versions.insert(0, {"commit": f"{index}" * 40, "landed_at": landed_at, "config": config})
    return {"commit": versions[0]["commit"], "unverified": [], "versions": versions}


def _live_unit(unit: int, passed: bool = True) -> dict:
    return {
        "unit": unit,
        "passed": passed,
        "completed_at": f"2026-12-28T11:{30 + unit}:00Z",
        "evidence_ref": f"gs://odp-release-evidence/intake-v1/live/canary-unit-{unit}.json",
    }


@pytest.mark.parametrize("location,field,invalid", [
    ("authority", "approver", True), ("authority", "approved_at", True),
    ("authority", "evidence_ref", True), ("authority", "approver", ["synthetic-actor"]),
    ("authority", "evidence_ref", "   "), ("live", "recorded_by", True),
    ("live", "recorded_at", True), ("live", "evidence_ref", True),
    ("live", "recorded_at", "not-a-timestamp"),
    ("target", "completed_at", True), ("target", "evidence_ref", True),
    ("canary", "completed_at", True), ("canary", "evidence_ref", True),
])
def test_governed_attestation_requires_actual_actor_time_and_evidence_shapes(infra_copy, location, field, invalid):
    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=[_live_unit(3)])
    path = infra_copy / ("release_authority.yaml" if location == "authority" else "live_runtime_evidence.yaml")
    document = yaml.safe_load(path.read_text())
    target = (document["gates"][0] if location == "authority" else document["targets"][0] if location == "target"
              else document["canary_units"][0] if location == "canary" else document)
    target[field] = invalid
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ReleaseConfigError, match="automation drift"):
        load_release_config(infra_copy)


def test_live_evidence_default_not_recorded(config) -> None:
    report = check_live_runtime_evidence(config)
    assert report["recorded"] is False
    assert report["missing_targets"] == list(REQUIRED_LIVE_TARGETS)
    assert report["canary_units"] == {}
    assert report["production_canary_complete"] is False
    assert report["missing_canary_units"] == [3, 4, 5, 6, 7]
    assert len(report["evidence_digest"]) == 64


def test_live_evidence_recorded_without_attestation_is_drift(infra_copy: Path) -> None:
    """recorded: true without the human attestation fields must fail closed."""
    path = infra_copy / "live_runtime_evidence.yaml"
    record = yaml.safe_load(path.read_text())
    record["recorded"] = True  # no recorded_by/recorded_at/evidence_ref
    path.write_text(yaml.safe_dump(record))
    with pytest.raises(ReleaseConfigError, match="automation drift"):
        load_release_config(infra_copy)


def test_live_evidence_recorded_with_pending_target_is_drift(infra_copy: Path) -> None:
    """recorded: true while a required live target is still pending fails closed."""
    _record_live_evidence(infra_copy)
    path = infra_copy / "live_runtime_evidence.yaml"
    record = yaml.safe_load(path.read_text())
    record["targets"][0]["status"] = "pending"
    record["targets"][0]["completed_at"] = None
    record["targets"][0]["evidence_ref"] = None
    path.write_text(yaml.safe_dump(record))
    with pytest.raises(ReleaseConfigError, match="not completed"):
        load_release_config(infra_copy)


def test_live_evidence_completed_target_without_evidence_is_drift(infra_copy: Path) -> None:
    path = infra_copy / "live_runtime_evidence.yaml"
    record = yaml.safe_load(path.read_text())
    record["targets"][0]["status"] = "completed"  # no completed_at/evidence_ref
    path.write_text(yaml.safe_dump(record))
    with pytest.raises(ReleaseConfigError, match="automation drift"):
        load_release_config(infra_copy)


def test_live_evidence_unrecorded_cannot_smuggle_claims(infra_copy: Path) -> None:
    """recorded: false with live canary results present is a broken record."""
    path = infra_copy / "live_runtime_evidence.yaml"
    record = yaml.safe_load(path.read_text())
    record["canary_units"] = [_live_unit(3)]
    path.write_text(yaml.safe_dump(record))
    with pytest.raises(ReleaseConfigError, match="automation drift"):
        load_release_config(infra_copy)


def test_live_evidence_canary_unit_without_evidence_is_drift(infra_copy: Path) -> None:
    unit = _live_unit(3)
    unit["evidence_ref"] = None
    _record_live_evidence(infra_copy, canary_units=[unit])
    with pytest.raises(ReleaseConfigError, match="automation drift"):
        load_release_config(infra_copy)


def test_live_evidence_rejects_non_production_canary_unit(infra_copy: Path) -> None:
    _record_live_evidence(infra_copy, canary_units=[_live_unit(2)])
    with pytest.raises(ReleaseConfigError, match="not a production unit"):
        load_release_config(infra_copy)


def test_live_evidence_digest_accepts_yaml_timestamps(infra_copy: Path) -> None:
    _record_live_evidence(infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)])
    path = infra_copy / "live_runtime_evidence.yaml"
    record = yaml.safe_load(path.read_text())
    timestamp = datetime(2026, 7, 23, tzinfo=UTC)
    record["recorded_at"] = timestamp
    for target in record["targets"]:
        target["completed_at"] = timestamp
    for unit in record["canary_units"]:
        unit["completed_at"] = timestamp
    path.write_text(yaml.safe_dump(record))

    report = check_live_runtime_evidence(load_release_config(infra_copy))
    assert report["production_canary_complete"] is True
    assert len(report["evidence_digest"]) == 64


def test_canary_blocked_with_approvals_but_no_live_evidence(
    infra_copy: Path, passing_shadow: dict, tmp_path: Path
) -> None:
    """All §12 rows approved but no live evidence: unit 3 must stay blocked."""
    _approve_all_authority(infra_copy)
    cfg = load_release_config(infra_copy)
    authority = check_release_authority(cfg)
    assert authority["all_approved"] is True
    result = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=authority,
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg, opened=False),
    )
    unit3 = next(u for u in result["units"] if u["unit"] == 3)
    assert unit3["blocked"] is True
    assert "live_staging_evidence_recorded" in unit3["unmet_entry_gates"]
    assert result["passed"] is True  # consistent fail-closed state


def test_canary_blocked_with_live_evidence_but_pending_approvals(
    infra_copy: Path, passing_shadow: dict, tmp_path: Path
) -> None:
    """Live evidence recorded but §12 pending: unit 3 must stay blocked."""
    _record_live_evidence(infra_copy)
    cfg = load_release_config(infra_copy)
    result = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg, opened=False),
    )
    unit3 = next(u for u in result["units"] if u["unit"] == 3)
    assert unit3["blocked"] is True
    assert any("release_authority_approved missing" in g for g in unit3["unmet_entry_gates"])
    assert result["passed"] is True


def test_canary_unit3_cleared_when_exact_gates_pass(
    infra_copy: Path, passing_shadow: dict, tmp_path: Path
) -> None:
    """Approvals + live evidence (no live unit results yet): unit 3 is CLEARED
    for live execution, never executed on a surrogate; units 4-7 wait on it."""
    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy)
    cfg = load_release_config(infra_copy)
    result = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    unit3 = next(u for u in result["units"] if u["unit"] == 3)
    assert unit3["blocked"] is False
    assert unit3["transition_allowed"] is True
    assert unit3["executed"] is False
    assert unit3["awaiting_live_execution"] is True
    unit4 = next(u for u in result["units"] if u["unit"] == 4)
    assert unit4["blocked"] is True
    assert result["production_ladder_complete"] is False
    assert result["passed"] is True


def test_canary_full_ladder_transitions_on_recorded_live_results(
    infra_copy: Path, passing_shadow: dict, tmp_path: Path
) -> None:
    """Approved + live evidence + recorded live unit results: the whole
    ladder transitions — and still no production unit executes locally."""
    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)])
    cfg = load_release_config(infra_copy)
    result = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    production = [u for u in result["units"] if u["environment"] == "production"]
    assert all(u["live_result_recorded"] for u in production)
    assert all(u["passed"] for u in production)
    assert all(u["executed"] is False for u in production)
    assert result["gate_facts"]["unit_7_passed"] is True
    assert result["live_unit_failures"] == []
    assert result["production_ladder_complete"] is True
    assert result["passed"] is True


def test_canary_recorded_live_failure_fails_ladder(
    infra_copy: Path, passing_shadow: dict, tmp_path: Path
) -> None:
    """A live-recorded unit failure halts the ladder and fails the drill."""
    _approve_all_authority(infra_copy)
    _record_live_evidence(
        infra_copy, canary_units=[_live_unit(3), _live_unit(4, passed=False)]
    )
    cfg = load_release_config(infra_copy)
    result = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    unit4 = next(u for u in result["units"] if u["unit"] == 4)
    assert unit4["live_result_recorded"] is True
    assert unit4["passed"] is False
    unit5 = next(u for u in result["units"] if u["unit"] == 5)
    assert unit5["blocked"] is True
    assert result["live_unit_failures"] == [4]
    assert result["production_ladder_complete"] is False
    assert result["passed"] is False


def test_cutover_blocked_without_live_evidence_even_when_approved(
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    cfg = load_release_config(infra_copy)
    prior = _prior_passing(passing_shadow, passing_uat)
    result = run_cutover_gate(cfg, tmp_path, prior, fresh_phase_names=set(prior))
    assert result["cutover_blocked"] is True
    assert result["cutover_authorized"] is False
    assert any("no live staging runtime evidence" in r for r in result["blocked_reasons"])
    assert not any("§12 approvals pending" in r for r in result["blocked_reasons"])
    assert result["passed"] is True  # fail-closed state, no drift


def test_cutover_authorized_when_approvals_and_live_evidence_recorded(
    governed: _GovernedRepo, passing_shadow: dict, passing_uat: dict, uat_receipt: bytes, tmp_path: Path
) -> None:
    """Cutover unblocks only after approved records, valid chronology and the full live ladder."""
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    governed.record(uat_receipt)
    governed.commit()
    governed.approve()
    cfg = load_release_config(governed.infra)
    prior = _prior_passing(passing_shadow, passing_uat)
    prior["canary"] = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    result = run_cutover_gate(cfg, tmp_path, prior, fresh_phase_names=set(prior))
    assert result["cutover_blocked"] is False
    assert result["cutover_authorized"] is True
    assert result["blocked_reasons"] == []
    assert result["passed"] is True

    # A failed drill still blocks the authorized path.
    prior["restore"] = {"passed": False}
    result = run_cutover_gate(cfg, tmp_path, prior, fresh_phase_names=set(prior))
    assert result["cutover_blocked"] is True
    assert result["cutover_authorized"] is False
    assert result["passed"] is False


def test_cutover_rejects_forged_cached_canary_summary(
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    _record_live_evidence(
        infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)]
    )
    cfg = load_release_config(infra_copy)
    live = check_live_runtime_evidence(cfg)
    prior = _prior_passing(passing_shadow, passing_uat)
    prior["canary"] = {
        "passed": True,
        "production_ladder_complete": True,
        "live_evidence_digest": live["evidence_digest"],
    }

    result = run_cutover_gate(cfg, tmp_path, prior)
    assert result["production_canary"]["register_complete"] is True
    assert result["production_canary"]["drill_complete"] is True
    assert result["cutover_authorized"] is False
    assert any(
        "requires fresh in-process drill results" in reason
        for reason in result["blocked_reasons"]
    )


def test_cutover_blocks_until_all_live_canary_results_are_recorded(
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, uat_receipt: bytes, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, receipt=uat_receipt)
    cfg = load_release_config(infra_copy)
    canary = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    prior = _prior_passing(passing_shadow, passing_uat)
    forged_canary = dict(canary)
    forged_canary["production_ladder_complete"] = True
    prior["canary"] = forged_canary
    result = run_cutover_gate(cfg, tmp_path, prior, fresh_phase_names=set(prior))
    assert canary["production_ladder_complete"] is False
    assert result["cutover_authorized"] is False
    assert result["production_canary"]["drill_complete"] is True
    assert result["production_canary"]["register_complete"] is False
    assert any("production canary register incomplete" in reason for reason in result["blocked_reasons"])
    assert result["passed"] is True


def test_cutover_rejects_stale_canary_evidence(
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)])
    original_cfg = load_release_config(infra_copy)
    stale_canary = drills.run_write_canary(
        original_cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(original_cfg),
        live_evidence_report=check_live_runtime_evidence(original_cfg),
        governance_history=_history(original_cfg),
    )

    evidence_path = infra_copy / "live_runtime_evidence.yaml"
    evidence = yaml.safe_load(evidence_path.read_text())
    evidence["evidence_ref"] = "gs://odp-release-evidence/intake-v1/live/re-attested/"
    evidence_path.write_text(yaml.safe_dump(evidence))
    current_cfg = load_release_config(infra_copy)
    prior = _prior_passing(passing_shadow, passing_uat)
    prior["canary"] = stale_canary
    result = run_cutover_gate(
        current_cfg, tmp_path, prior, fresh_phase_names=set(prior)
    )
    assert stale_canary["production_ladder_complete"] is True
    assert result["cutover_authorized"] is False
    assert any("evidence is stale" in reason for reason in result["blocked_reasons"])


def test_cutover_blocks_when_live_error_budget_is_exhausted(
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    _record_live_evidence(
        infra_copy,
        canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)],
        error_budget=False,
    )
    cfg = load_release_config(infra_copy)
    canary = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
        governance_history=_history(cfg),
    )
    prior = _prior_passing(passing_shadow, passing_uat)
    forged_canary = dict(canary)
    forged_canary["production_ladder_complete"] = True
    prior["canary"] = forged_canary
    result = run_cutover_gate(cfg, tmp_path, prior, fresh_phase_names=set(prior))
    assert canary["production_ladder_complete"] is False
    assert result["cutover_authorized"] is False
    assert result["production_canary"]["drill_complete"] is True
    assert result["production_canary"]["register_complete"] is False
    assert result["production_canary"]["error_budget_intact"] is False
    assert any("production canary register incomplete" in reason for reason in result["blocked_reasons"])


def test_cutover_gate_blocks_while_pending(
    config, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    prior = _prior_passing(passing_shadow, passing_uat)
    result = run_cutover_gate(
        config, tmp_path, prior, fresh_phase_names=set(prior)
    )
    assert result["cutover_blocked"] is True
    assert result["production_flags_disabled"] is True
    assert result["passed"] is True  # correctly blocked == passing state

    # A failed drill must fail the gate even while blocked.
    prior["restore"] = {"passed": False}
    result = run_cutover_gate(
        config, tmp_path, prior, fresh_phase_names=set(prior)
    )
    assert result["passed"] is False
    assert "restore" in result["failed_drills"]


def test_shadow_validation_rejects_legacy_stub_and_forged_receipts(
    config, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    old_format = {
        "drill": "shadow_processing",
        "environment": "staging-surrogate",
        "volume": 24,
        "metrics": {"exact_duplicate_agreement": 1.0},
        "checks": {"exact_duplicate_agreement": True},
        "audit_chain_valid": True,
        "snapshot_reconciliation": {"reconciled": None, "missing": None, "corrupt": None, "orphans": None},
        "not_executed_targets": [{"target": "production_shadow_window_7d_or_10k_rows", "release_gate": True}],
        "passed": True,
    }
    no_window = copy.deepcopy(passing_shadow)
    no_window["not_executed_targets"] = []
    single_forged = copy.deepcopy(passing_shadow)
    single_forged["volume"] = 1
    single_forged["passed"] = True

    for label, candidate in (
        ("stub", {"passed": True}),
        ("old_format", old_format),
        ("no_window", no_window),
        ("single_forged", single_forged),
    ):
        ok, errors = drills.validate_shadow_drill_result(candidate, config)
        assert ok is False, label
        assert errors, label

        canary = drills.run_write_canary(
            config,
            tmp_path / f"canary-{label}",
            shadow_result=candidate,
            migration_result={"blocking_findings": 0},
            killswitch_result={"kill_switch_verified": True},
            authority_report=check_release_authority(config),
        )
        assert canary["gate_facts"]["shadow_acceptance_met"] is False, label
        assert canary["passed"] is False, label
        assert canary["shadow_validation_errors"], label
        assert any(
            entry.get("target") == drills.SHADOW_NOT_EXECUTED_TARGET
            and entry.get("release_gate") is True
            for entry in canary["not_executed_targets"]
        ), label

        prior = _prior_passing(passing_shadow, passing_uat)
        prior["shadow"] = candidate
        cutover = run_cutover_gate(config, tmp_path / f"cutover-{label}", prior, fresh_phase_names=set(prior))
        assert cutover["drill_gates"]["shadow"] is False, label
        assert "shadow" in cutover["failed_drills"], label
        assert cutover["passed"] is False, label
        assert cutover["cutover_authorized"] is False, label
        assert any(
            entry.get("target") == drills.SHADOW_NOT_EXECUTED_TARGET
            and entry.get("release_gate") is True
            for entry in cutover["not_executed_targets"]
        ), label


def test_run_cli_rejects_old_incomplete_and_malformed_shadow_receipts(
    passing_uat: dict, tmp_path: Path, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    work_dir = tmp_path / "work"
    out_dir.mkdir(parents=True)

    # Seed valid sibling receipts so only shadow.json is defective.
    for name in ("readiness", "migration", "killswitch", "restore", "canary"):
        (out_dir / f"{name}.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
    (out_dir / "uat.json").write_text(json.dumps(passing_uat), encoding="utf-8")

    old_receipt = {
        "drill": "shadow_processing",
        "environment": "staging-surrogate",
        "volume": 24,
        "snapshot_reconciliation": {"reconciled": None, "missing": None, "corrupt": None, "orphans": None},
        "passed": True,
    }
    tampered_gate = copy.deepcopy(old_receipt)
    tampered_gate["not_executed_targets"] = [
        {"target": drills.SHADOW_NOT_EXECUTED_TARGET, "release_gate": False}
    ]
    shadow_path = out_dir / "shadow.json"
    for label, raw in (
        ("missing", None),
        ("old_format", json.dumps(old_receipt)),
        ("malformed_json", "{not-valid-json"),
        ("non_object", json.dumps([1, 2, 3])),
        ("tampered_release_gate_false", json.dumps(tampered_gate)),
    ):
        if raw is None:
            if shadow_path.exists():
                shadow_path.unlink()
        else:
            shadow_path.write_text(raw, encoding="utf-8")

        for phase, suffix, saved_name in (("canary", "c", "canary.json"), ("cutover", "k", "cutover.json")):
            rc = release_run.main(
                ["--phase", phase, "--output-dir", str(out_dir), "--work-dir", str(work_dir / label / suffix)]
            )
            captured = capsys.readouterr()
            assert rc == 1, f"{label}/{phase}"
            summary = json.loads(captured.out)
            assert summary["passed"] is False, f"{label}/{phase}"
            summary_targets = {entry["target"]: entry for entry in summary["not_executed_targets"]}
            assert "live_staging_and_production_canary" in summary_targets, f"{label}/{phase}"
            assert (
                summary_targets[drills.SHADOW_NOT_EXECUTED_TARGET]["release_gate"] is True
            ), f"{label}/{phase}"

            saved = json.loads((out_dir / saved_name).read_text(encoding="utf-8"))
            saved_targets = {entry["target"]: entry for entry in saved["not_executed_targets"]}
            assert (
                saved_targets[drills.SHADOW_NOT_EXECUTED_TARGET]["release_gate"] is True
            ), f"{label}/{phase}"


def test_run_cli_shadow_phase_preserves_surrogate_and_window_gate(
    tmp_path: Path, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    work_dir = tmp_path / "work"
    rc = release_run.main(
        ["--phase", "shadow", "--output-dir", str(out_dir), "--work-dir", str(work_dir)]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    summary = json.loads(captured.out)
    assert summary["passed"] is True
    assert summary["phase_status"]["shadow"] is True
    assert summary["production_ready"] is False
    assert summary["shadow_environment"] == "staging-surrogate"
    assert summary["shadow_unmeasured_metrics"] == []
    assert any(
        t.get("target") == "production_shadow_window_7d_or_10k_rows" and t.get("release_gate") is True
        for t in summary["not_executed_targets"]
    )
    saved = json.loads((out_dir / "shadow.json").read_text(encoding="utf-8"))
    assert saved["environment"] == "staging-surrogate"
    assert saved["snapshot_reconciliation"] == {
        "reconciled": 16,
        "missing": 0,
        "corrupt": 0,
        "orphans": 0,
    }
    assert saved["metric_denominators"]["exact_duplicate_agreement"]["denominator"] == 8
    assert saved["metric_denominators"]["ambiguous_auto_merges"]["denominator"] == 4
    assert saved["ambiguous_groups_routed_to_review"] == 4
    assert saved["metric_denominators"]["material_field_parity"]["denominator"] == 24


@pytest.mark.parametrize(
    "case",
    [
        "audit_outbox_shrunk_to_one",
        "duplicate_pairs_shrunk_with_unpaired",
        "snapshot_reconciled_shrunk_to_one",
        "isolation_denominator_shrunk",
        "source_policy_denominator_shrunk",
        "ambiguous_routed_zero",
        "ambiguous_routed_removed",
        "duplicate_mismatches_non_empty",
        "field_parity_mismatches_non_empty",
        "audit_rows_removed",
        "outbox_rows_removed",
        "snapshot_denom_contradicts_reconciliation",
        "unexpected_possible_match_removed",
        "unexpected_possible_match_non_empty",
        "identity_evidence_removed",
        "identity_evidence_dup_target_nope",
        "identity_evidence_dup_saved_target_other",
        "identity_evidence_dup_saved_outcome_new",
        "identity_evidence_first_saved_duplicate",
        "identity_evidence_ambig_candidate_nope",
        "identity_evidence_standalone_wrong_outcome",
        "non_duplicate_mismatches_non_empty",
    ],
)
def test_validate_shadow_drill_result_rejects_volume24_tampering(
    config, tmp_path_factory, case: str
) -> None:
    base = drills.run_shadow_drill(config, tmp_path_factory.mktemp(f"val-{case}"), volume=24)
    ok, errors = drills.validate_shadow_drill_result(base, config)
    assert ok is True, errors

    mutated = copy.deepcopy(base)
    if case == "audit_outbox_shrunk_to_one":
        mutated["audit_rows"] = 1
        mutated["outbox_rows_retained"] = 1
        for side, denom_key in (
            ("audit", "audit_reconciliation"),
            ("outbox", "outbox_reconciliation"),
        ):
            mutated["audit_outbox_reconciliation"][side]["expected"] = 1
            mutated["audit_outbox_reconciliation"][side]["actual"] = 1
            mutated["metric_denominators"][denom_key]["expected"] = 1
            mutated["metric_denominators"][denom_key]["actual"] = 1
    elif case == "duplicate_pairs_shrunk_with_unpaired":
        mutated["metric_denominators"]["exact_duplicate_agreement"]["numerator"] = 1
        mutated["metric_denominators"]["exact_duplicate_agreement"]["denominator"] = 1
        mutated["metric_denominators"]["exact_duplicate_agreement"]["unpaired_rows"] = 22
    elif case == "snapshot_reconciled_shrunk_to_one":
        mutated["snapshot_reconciliation"]["reconciled"] = 1
        snap_denom = mutated["metric_denominators"]["snapshot_checksum_reconciliation_rate"]
        snap_denom["numerator"] = 1
        snap_denom["denominator"] = 1
        snap_denom["reconciled"] = 1
    elif case == "isolation_denominator_shrunk":
        iso_denom = mutated["metric_denominators"]["tenant_scope_isolation_pass_rate"]
        iso_denom["numerator"] = 1
        iso_denom["denominator"] = 1
    elif case == "source_policy_denominator_shrunk":
        src_denom = mutated["metric_denominators"]["unknown_blocked_sources_fail_closed_rate"]
        src_denom["numerator"] = 1
        src_denom["denominator"] = 1
    elif case == "ambiguous_routed_zero":
        mutated["ambiguous_groups_routed_to_review"] = 0
    elif case == "ambiguous_routed_removed":
        mutated.pop("ambiguous_groups_routed_to_review")
    elif case == "duplicate_mismatches_non_empty":
        mutated["duplicate_mismatches"] = [{"pair": ["IN-SHADOW-0000", "IN-SHADOW-0001"]}]
    elif case == "field_parity_mismatches_non_empty":
        mutated["field_parity_mismatches"] = [{"intake_id": "IN-SHADOW-0000", "diffs": {"rent": {}}}]
    elif case == "audit_rows_removed":
        mutated.pop("audit_rows")
    elif case == "outbox_rows_removed":
        mutated.pop("outbox_rows_retained")
    elif case == "snapshot_denom_contradicts_reconciliation":
        snap_denom = mutated["metric_denominators"]["snapshot_checksum_reconciliation_rate"]
        snap_denom["missing"] = 5
        snap_denom["corrupt"] = 3
    elif case == "unexpected_possible_match_removed":
        mutated.pop("unexpected_possible_match_intakes")
    elif case == "unexpected_possible_match_non_empty":
        mutated["unexpected_possible_match_intakes"] = ["IN-SHADOW-0004"]
    elif case == "identity_evidence_removed":
        mutated.pop("identity_evidence")
    elif case == "identity_evidence_dup_target_nope":
        mutated["identity_evidence"]["duplicate_pairs"][0]["second"]["matcher_target_listing_id"] = "L-NOPE"
    elif case == "identity_evidence_dup_saved_target_other":
        mutated["identity_evidence"]["duplicate_pairs"][0]["second"]["saved_target_listing_id"] = "L-OTHER"
    elif case == "identity_evidence_dup_saved_outcome_new":
        mutated["identity_evidence"]["duplicate_pairs"][0]["second"]["saved_outcome"] = "NEW"
        mutated["identity_evidence"]["duplicate_pairs"][0]["second"]["saved_target_listing_id"] = None
    elif case == "identity_evidence_first_saved_duplicate":
        mutated["identity_evidence"]["duplicate_pairs"][0]["first"]["saved_outcome"] = "EXACT_DUPLICATE"
        mutated["identity_evidence"]["duplicate_pairs"][0]["first"]["saved_target_listing_id"] = "L-SHADOW-0000"
    elif case == "identity_evidence_ambig_candidate_nope":
        ambig = mutated["identity_evidence"]["ambiguous_groups"][0]
        ambig["matcher_candidates"] = ["L-NOPE"]
        ambig["saved_candidates"] = ["L-NOPE"]
        ambig["event_candidates"] = ["L-NOPE"]
    elif case == "identity_evidence_standalone_wrong_outcome":
        standalone = mutated["identity_evidence"]["standalone_new_intakes"][0]
        standalone["saved_outcome"] = "EXACT_DUPLICATE"
        standalone["saved_target_listing_id"] = "L-SHADOW-0000"
    elif case == "non_duplicate_mismatches_non_empty":
        mutated["non_duplicate_identity_mismatches"] = [{"intake_id": "IN-SHADOW-0004"}]

    ok, errors = drills.validate_shadow_drill_result(mutated, config)
    assert ok is False, case
    assert errors, case


@pytest.mark.parametrize(
    "case",
    ["single_pair_wrong_target", "all_pairs_same_target", "target_none"],
)
def test_shadow_drill_rejects_wrong_duplicate_target_from_matcher(
    config, tmp_path: Path, monkeypatch, case: str
) -> None:
    from modules.external_data.application import assisted_intake

    original_match = assisted_intake.match_listing

    def faulty_match(**kwargs):
        res = original_match(**kwargs)
        if res.outcome != "EXACT_DUPLICATE":
            return res
        if case == "single_pair_wrong_target":
            if kwargs.get("canonical_url") == "https://591.com.tw/shadow-0001.html":
                return assisted_intake.MatchResult(
                    outcome="EXACT_DUPLICATE",
                    confidence=1.0,
                    target_listing_id="L-SHADOW-0000",
                    signals=res.signals,
                    summary="injected wrong duplicate target",
                )
            return res
        bad_target = "L-SHADOW-0000" if case == "all_pairs_same_target" else None
        return assisted_intake.MatchResult(
            outcome="EXACT_DUPLICATE",
            confidence=1.0,
            target_listing_id=bad_target,
            signals=res.signals,
            summary=f"injected {case}",
        )

    monkeypatch.setattr(assisted_intake, "match_listing", faulty_match)
    result = drills.run_shadow_drill(config, tmp_path / f"dup-target-{case}", volume=24)
    assert result["passed"] is False
    assert result["checks"]["exact_duplicate_agreement"] is False
    if case == "single_pair_wrong_target":
        assert result["metrics"]["exact_duplicate_agreement"] == pytest.approx(7 / 8)
        assert len(result["duplicate_mismatches"]) == 1
        mismatch = result["duplicate_mismatches"][0]
        assert mismatch["pair"] == ["IN-SHADOW-0002", "IN-SHADOW-0003"]
        assert mismatch["expected_target_listing_id"] == "L-SHADOW-0002"
        assert mismatch["actual_matcher_target_listing_id"] == [None, "L-SHADOW-0000"]
        assert mismatch["actual_saved_target_listing_id"] == [None, "L-SHADOW-0000"]
    elif case == "all_pairs_same_target":
        assert result["metrics"]["exact_duplicate_agreement"] == pytest.approx(1 / 8)
        assert len(result["duplicate_mismatches"]) == 7
    else:
        assert result["metrics"]["exact_duplicate_agreement"] == 0.0
        assert len(result["duplicate_mismatches"]) == 8
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_shadow_drill_rejects_saved_target_corrupted_in_resolve_match(
    config, tmp_path: Path, monkeypatch
) -> None:
    original_resolve = drills.IntakeWorkflowService.resolve_match

    def corrupt_resolve(self, intake_id, outcome, target_listing_id, context):
        saved_target = "L-OTHER" if target_listing_id is not None else None
        return original_resolve(self, intake_id, outcome, saved_target, context)

    monkeypatch.setattr(drills.IntakeWorkflowService, "resolve_match", corrupt_resolve)
    result = drills.run_shadow_drill(config, tmp_path / "saved-target-other", volume=24)
    assert result["passed"] is False
    assert result["checks"]["exact_duplicate_agreement"] is False
    assert result["metrics"]["exact_duplicate_agreement"] == 0.0
    assert len(result["duplicate_mismatches"]) == 8
    for mismatch in result["duplicate_mismatches"]:
        assert mismatch["actual_matcher_target_listing_id"][1] == mismatch["expected_target_listing_id"]
        assert mismatch["actual_saved_target_listing_id"][1] == "L-OTHER"
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_shadow_drill_rejects_duplicate_saved_as_new(
    config, tmp_path: Path, monkeypatch
) -> None:
    original_resolve = drills.IntakeWorkflowService.resolve_match

    def save_dup_as_new(self, intake_id, outcome, target_listing_id, context):
        if outcome == "EXACT_DUPLICATE":
            return original_resolve(self, intake_id, "NEW", None, context)
        return original_resolve(self, intake_id, outcome, target_listing_id, context)

    monkeypatch.setattr(drills.IntakeWorkflowService, "resolve_match", save_dup_as_new)
    result = drills.run_shadow_drill(config, tmp_path / "dup-saved-new", volume=24)
    assert result["passed"] is False
    assert result["checks"]["exact_duplicate_agreement"] is False
    assert result["metrics"]["exact_duplicate_agreement"] == 0.0
    assert len(result["duplicate_mismatches"]) == 8
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_shadow_drill_rejects_new_listing_saved_as_exact_duplicate(
    config, tmp_path: Path, monkeypatch
) -> None:
    original_resolve = drills.IntakeWorkflowService.resolve_match

    def save_new_as_dup(self, intake_id, outcome, target_listing_id, context):
        if outcome == "NEW":
            return original_resolve(self, intake_id, "EXACT_DUPLICATE", "L-SHADOW-0000", context)
        return original_resolve(self, intake_id, outcome, target_listing_id, context)

    monkeypatch.setattr(drills.IntakeWorkflowService, "resolve_match", save_new_as_dup)
    result = drills.run_shadow_drill(config, tmp_path / "new-saved-dup", volume=24)
    assert result["passed"] is False
    assert result["checks"]["exact_duplicate_agreement"] is False
    assert result["checks"]["non_duplicate_identity_outcomes"] is False
    assert len(result["duplicate_mismatches"]) == 8
    mismatch_ids = {m["intake_id"] for m in result["non_duplicate_identity_mismatches"]}
    assert mismatch_ids == {"IN-SHADOW-0004", "IN-SHADOW-0010", "IN-SHADOW-0016", "IN-SHADOW-0022"}
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


@pytest.mark.parametrize("source", ["matcher", "route_review"])
def test_shadow_drill_rejects_ambiguous_review_with_nonexistent_candidate(
    config, tmp_path: Path, monkeypatch, source: str
) -> None:
    from modules.external_data.application import assisted_intake

    if source == "matcher":
        original_match = assisted_intake.match_listing

        def faulty_match(**kwargs):
            res = original_match(**kwargs)
            if res.outcome == "POSSIBLE_MATCH":
                return assisted_intake.MatchResult(
                    outcome="POSSIBLE_MATCH",
                    confidence=res.confidence,
                    target_listing_id="L-NOPE",
                    signals=res.signals,
                    summary="injected nonexistent candidate",
                    candidate_listing_ids=("L-NOPE",),
                )
            return res

        monkeypatch.setattr(assisted_intake, "match_listing", faulty_match)
    else:
        original_route = drills.IntakeWorkflowService.route_review_from_matching

        def faulty_route(self, intake_id, candidates, context):
            return original_route(self, intake_id, ["L-NOPE"], context)

        monkeypatch.setattr(drills.IntakeWorkflowService, "route_review_from_matching", faulty_route)

    result = drills.run_shadow_drill(config, tmp_path / f"ambig-nope-{source}", volume=24)
    assert result["passed"] is False
    assert result["checks"]["ambiguous_auto_merges"] is False
    assert result["ambiguous_groups_routed_to_review"] == 0
    assert result["metric_denominators"]["ambiguous_auto_merges"]["routed_to_review"] == 0
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_shadow_drill_rejects_unpaired_row_misclassified_as_exact_duplicate(
    config, tmp_path: Path, monkeypatch
) -> None:
    from modules.external_data.application import assisted_intake

    original_match = assisted_intake.match_listing

    def faulty_match(**kwargs):
        if kwargs.get("canonical_url") == "https://591.com.tw/shadow-0003.html":
            return assisted_intake.MatchResult(
                outcome="EXACT_DUPLICATE",
                confidence=1.0,
                target_listing_id="L-SHADOW-0000",
                signals=(),
                summary="injected false duplicate on unpaired row",
            )
        return original_match(**kwargs)

    monkeypatch.setattr(assisted_intake, "match_listing", faulty_match)
    result = drills.run_shadow_drill(config, tmp_path / "unpaired-false-dup", volume=7)
    assert result["passed"] is False
    assert result["checks"]["non_duplicate_identity_outcomes"] is False
    mismatched_ids = [m["intake_id"] for m in result["non_duplicate_identity_mismatches"]]
    assert mismatched_ids == ["IN-SHADOW-0006"]
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is False
    assert errors


def test_run_cli_rejects_wrong_duplicate_target_in_shadow_and_canary(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run
    from modules.external_data.application import assisted_intake

    original_match = assisted_intake.match_listing

    def wrong_target_match(**kwargs):
        res = original_match(**kwargs)
        if res.outcome == "EXACT_DUPLICATE":
            return assisted_intake.MatchResult(
                outcome="EXACT_DUPLICATE",
                confidence=1.0,
                target_listing_id="L-NOPE",
                signals=res.signals,
                summary="injected L-NOPE target",
            )
        return res

    monkeypatch.setattr(assisted_intake, "match_listing", wrong_target_match)
    out_dir = tmp_path / "out"
    work_dir = tmp_path / "work"

    rc_shadow = release_run.main(
        ["--phase", "shadow", "--output-dir", str(out_dir), "--work-dir", str(work_dir / "shadow")]
    )
    capsys.readouterr()
    assert rc_shadow == 1
    saved_shadow = json.loads((out_dir / "shadow.json").read_text(encoding="utf-8"))
    assert saved_shadow["passed"] is False
    assert saved_shadow["metrics"]["exact_duplicate_agreement"] == 0.0
    assert len(saved_shadow["duplicate_mismatches"]) == 8

    (out_dir / "migration.json").write_text(json.dumps({"blocking_findings": 0, "passed": True}), encoding="utf-8")
    (out_dir / "killswitch.json").write_text(json.dumps({"kill_switch_verified": True, "passed": True}), encoding="utf-8")
    rc_canary = release_run.main(
        ["--phase", "canary", "--output-dir", str(out_dir), "--work-dir", str(work_dir / "canary")]
    )
    capsys.readouterr()
    assert rc_canary == 1
    saved_canary = json.loads((out_dir / "canary.json").read_text(encoding="utf-8"))
    assert saved_canary["passed"] is False
    assert saved_canary["gate_facts"]["shadow_acceptance_met"] is False


def test_previous_version_shadow_receipt_without_identity_evidence_is_rejected(
    config, passing_shadow: dict, passing_uat: dict, tmp_path: Path, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    legacy_v2 = copy.deepcopy(passing_shadow)
    legacy_v2.pop("identity_evidence")
    legacy_v2.pop("non_duplicate_identity_mismatches")
    legacy_v2["checks"].pop("non_duplicate_identity_outcomes")
    legacy_v2["metric_denominators"].pop("non_duplicate_identity_outcomes")

    ok, errors = drills.validate_shadow_drill_result(legacy_v2, config)
    assert ok is False
    assert any("identity_evidence" in err for err in errors)
    assert any("non_duplicate_identity_outcomes" in err for err in errors)

    canary = drills.run_write_canary(
        config,
        tmp_path / "canary-v2",
        shadow_result=legacy_v2,
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(config),
    )
    assert canary["passed"] is False
    assert canary["gate_facts"]["shadow_acceptance_met"] is False

    prior = _prior_passing(passing_shadow, passing_uat)
    prior["shadow"] = legacy_v2
    cutover = run_cutover_gate(config, tmp_path / "cutover-v2", prior, fresh_phase_names=set(prior))
    assert cutover["passed"] is False
    assert cutover["drill_gates"]["shadow"] is False

    out_dir = tmp_path / "cli-out"
    work_dir = tmp_path / "cli-work"
    out_dir.mkdir(parents=True)
    for name in ("readiness", "migration", "killswitch", "restore", "canary"):
        (out_dir / f"{name}.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
    (out_dir / "uat.json").write_text(json.dumps(passing_uat), encoding="utf-8")
    (out_dir / "shadow.json").write_text(json.dumps(legacy_v2), encoding="utf-8")
    for phase in ("canary", "cutover"):
        rc = release_run.main(
            ["--phase", phase, "--output-dir", str(out_dir), "--work-dir", str(work_dir / phase)]
        )
        capsys.readouterr()
        assert rc == 1, phase


@pytest.mark.parametrize("volume", [6, 7, 11, 12, 13, 24, 25])
def test_shadow_drill_valid_volumes_pass_with_identity_evidence(
    config, tmp_path: Path, volume: int
) -> None:
    result = drills.run_shadow_drill(config, tmp_path / f"valid-vol-{volume}", volume=volume)
    assert result["passed"] is True, result["checks"]
    ok, errors = drills.validate_shadow_drill_result(result, config)
    assert ok is True, errors


def test_run_cli_canary_preserves_shadow_window_not_executed_target(
    tmp_path: Path, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    work_dir = tmp_path / "work"
    assert (
        release_run.main(
            ["--phase", "shadow", "--output-dir", str(out_dir), "--work-dir", str(work_dir / "shadow")]
        )
        == 0
    )
    (out_dir / "migration.json").write_text(json.dumps({"blocking_findings": 0, "passed": True}), encoding="utf-8")
    (out_dir / "killswitch.json").write_text(json.dumps({"kill_switch_verified": True, "passed": True}), encoding="utf-8")
    capsys.readouterr()

    rc = release_run.main(
        ["--phase", "canary", "--output-dir", str(out_dir), "--work-dir", str(work_dir / "canary")]
    )
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    summary = json.loads(captured.out)
    targets = {entry["target"]: entry for entry in summary["not_executed_targets"]}
    assert "live_staging_and_production_canary" in targets
    assert targets["production_shadow_window_7d_or_10k_rows"]["release_gate"] is True

    saved_canary = json.loads((out_dir / "canary.json").read_text(encoding="utf-8"))
    assert any(
        entry.get("target") == "production_shadow_window_7d_or_10k_rows"
        and entry.get("release_gate") is True
        for entry in saved_canary["not_executed_targets"]
    )


def test_run_write_concurrent_writers_publish_complete_json(tmp_path: Path) -> None:
    import concurrent.futures
    import threading

    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    target = out_dir / "canary.json"
    corrupt: list[str] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            if target.exists():
                try:
                    data = json.loads(target.read_text(encoding="utf-8"))
                    assert "writer" in data and len(data["pad"]) == 2048
                except Exception as exc:  # pragma: no cover - captured for assertion
                    corrupt.append(f"{type(exc).__name__}: {exc}")

    def writer(wid: int) -> None:
        for index in range(30):
            release_run._write(out_dir, "canary", {"writer": wid, "index": index, "pad": "y" * 2048})

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            for future in [executor.submit(writer, wid) for wid in range(4)]:
                future.result()
    finally:
        stop.set()
        thread.join()
    assert corrupt == []
    assert [path.name for path in out_dir.iterdir()] == ["canary.json"]


@pytest.mark.parametrize("bad_dep", ["killswitch", "migration"])
@pytest.mark.parametrize("raw", ["{not-valid-json", "[1, 2, 3]"])
def test_run_cli_restore_reports_invalid_receipt_error(
    tmp_path: Path, capsys, bad_dep: str, raw: str
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    work_dir = tmp_path / "work"
    out_dir.mkdir(parents=True)
    for dep in ("killswitch", "migration"):
        content = raw if dep == bad_dep else json.dumps({"passed": True})
        (out_dir / f"{dep}.json").write_text(content, encoding="utf-8")

    rc = release_run.main(
        ["--phase", "restore", "--output-dir", str(out_dir), "--work-dir", str(work_dir)]
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "KeyError" not in captured.err
    assert f"malformed existing {bad_dep}.json" in captured.err


def test_original_migration_cleanup_cli_uses_new_copy_and_preserves_wal_source(tmp_path):
    import subprocess
    import sys

    from product_ops.migrations.assisted_listing_intake.migrate import IntakeMigrator

    result = drills.run_migration_reconciliation(tmp_path / "original-drill", rows_per_tenant=1)
    source = Path(result["staging_db"])
    copy = tmp_path / "cli-rollback-proof.sqlite3"
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        IntakeMigrator(writer, migration_ref="ODP-INTAKE-RELEASE-001-DRILL")._create_finding(
            drills.STAGING_TENANT_B, "snapshot", "synthetic-committed-WAL-evidence", [], "MISSING_EVIDENCE", "WARNING",
            {"original": "source WAL proof"}, {"original": "retain"})
        writer.commit()
        before = hashlib.sha256(writer.serialize()).hexdigest()
        command = [sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate", "--action", "rollback",
            "--sqlite-path", str(source), "--rollback-copy-path", str(copy), "--tenant-id", drills.STAGING_TENANT_B,
            "--migration-ref", "ODP-INTAKE-RELEASE-001-DRILL"]
        executed = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert executed.returncode == 0, executed.stdout + executed.stderr
        proof = json.loads(executed.stdout)
        assert proof["rows_before"] == proof["staging_record_untouched"] == proof["other_tenant_rows_untouched"] == 1
        assert proof["rows_after"] == 0 and proof["rows_deleted"] > 0
        assert proof["source_unchanged"] is True and proof["live_rollback_qualified"] is False
        assert proof["source_snapshot_sha256_before"] == proof["source_snapshot_sha256_after"] == before
        with closing(sqlite3.connect(copy)) as saved:
            assert saved.execute("SELECT count(*) FROM reconciliation_findings WHERE source_id='synthetic-committed-WAL-evidence'").fetchone()[0] == 1
            disposition = json.loads(saved.execute("SELECT actual FROM reconciliation_findings WHERE severity='INFO' AND tenant_id=?",
                (drills.STAGING_TENANT_B,)).fetchone()[0])
            assert disposition["rollback_disposition"] == "ROLLED_BACK"
        copy_hash = hashlib.sha256(copy.read_bytes()).hexdigest()
        retry = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert retry.returncode == 1 and json.loads(retry.stdout)["reason"] == "isolated_copy_proof_failed"
        assert hashlib.sha256(copy.read_bytes()).hexdigest() == copy_hash
        command[command.index("--rollback-copy-path") + 1] = str(source)
        same_path = subprocess.run(command, capture_output=True, text=True, timeout=30)
        assert same_path.returncode == 1
        assert hashlib.sha256(writer.serialize()).hexdigest() == before
