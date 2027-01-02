"""Tests for the Supervisor-side release lease issuer.

Issuance is where a lease stops being a document and becomes an authorisation,
so the interesting cases are the refusals: an unfinished dependency, a
dependency the Supervisor cannot even resolve, a registry that has not reached
the stage admitting the requested environment, and a manifest that does not
describe the candidate the registry names.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import release_lease as issuer_module
import release_lease_integration as bridge
import supervisor as supervisor_module
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from release_lease import (
    ARCHIVE_UNREADABLE,
    dependency_errors,
    issue_release_lease,
    main,
    resolve_archived_dependency_states,
)
from task_archive import archive_task_path

from delivery_toolchain.release import release_lease as native_lease
from delivery_toolchain.release.release_lease import (
    STATE_ISSUED,
    STATE_REVOKED,
    LeaseIssuanceError,
    LeaseStateStore,
    generate_keypair,
    verify_lease,
)
from delivery_toolchain.release.release_manifest import compute_manifest_digest

CANDIDATE_SHA = "e" * 40
TASK_ID = "ODP-RELEASE-DEPLOY-001"
DEPENDENCY_ID = "ODP-RELEASE-MANIFEST-GATES-001"
RELEASE_ID = "odp-20260824-001"
REPOSITORY = "example/odayplus"
STATE_URI = "gs://unit-test-dev/release-leases"
RUN_ID = "33003734045"


def build_manifest(candidate_sha: str = CANDIDATE_SHA) -> dict:
    manifest = {
        "schema_version": 1,
        "release_id": RELEASE_ID,
        "candidate_sha": candidate_sha,
        "components": {"api": {"image": "ghcr.io/example/api@sha256:" + "1" * 64}},
        "migration_digest": "sha256:" + "a" * 64,
        "data_contract_digest": "sha256:" + "b" * 64,
        "source_policy_digest": "sha256:" + "c" * 64,
        "external_sources_expected_enabled": [],
        "sbom_refs": ["oci://ghcr.io/example/sbom@sha256:" + "7" * 64],
        "signature_refs": ["oci://ghcr.io/example/sig@sha256:" + "8" * 64],
        "created_at": "2026-08-24T12:00:00+00:00",
        "created_by_workflow": "github://example/actions/runtime-release.yml/run-1",
    }
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    return manifest


def build_registry(
    manifest: dict,
    *,
    stage: str = "candidate-built",
    environment: str = "dev",
    admission_target: str = "dev",
    decision: str = "go",
) -> dict:
    return {
        "schema_version": "2.0.0",
        "release": {
            "candidate_sha": manifest["candidate_sha"],
            "manifest_digest": manifest["manifest_digest"],
            "stage": stage,
            "environment": environment,
            "admission_target": admission_target,
            "decision": decision,
        },
        "candidate_rebind": {
            "to_candidate_sha": manifest["candidate_sha"],
            "to_manifest_digest": manifest["manifest_digest"],
            "build_run": {
                "run_id": int(RUN_ID),
                "event": "workflow_dispatch",
                "phase": "build",
                "conclusion": "success",
            },
        },
        "gates": [
            {
                "id": f"gate-{index}",
                "status": "passed",
                "release_sha": manifest["candidate_sha"],
                "stage": stage,
                "environment": environment,
                "admission_target": admission_target,
                "receipts": [
                    {
                        "receipt_id": f"receipt-{index}",
                        "release_sha": manifest["candidate_sha"],
                        "result": "pass",
                    }
                ],
            }
            for index in range(7)
        ],
    }


def build_request(
    manifest: dict,
    *,
    environment: str = "dev",
    approval_id: str = "approval-cli-001",
    nonce: str = "nonce-cli-001",
    now: datetime | None = None,
) -> dict:
    stamp = (now or datetime.now(UTC)).replace(microsecond=0)
    return {
        "kind": bridge.REQUEST_KIND,
        "status": "approved",
        "task_id": TASK_ID,
        "approved_by": "Human/Ops",
        "approval_id": approval_id,
        "nonce": nonce,
        "candidate_sha": manifest["candidate_sha"],
        "manifest_digest": manifest["manifest_digest"],
        "target_environment": environment,
        "action": "deploy",
        "manifest_run_id": RUN_ID,
        "approved_at": (stamp - timedelta(minutes=1)).isoformat(),
        "expires_at": (stamp + timedelta(minutes=5)).isoformat(),
    }


def build_status(
    *,
    dependency_status: str = "done",
    depends_on: list[str] | None = None,
    request: dict | None = None,
) -> dict:
    task = {
        "id": TASK_ID,
        "task_class": "runtime_release",
        "status": "in_progress",
        "depends_on": [DEPENDENCY_ID] if depends_on is None else depends_on,
    }
    if request is not None:
        task[bridge.REQUEST_FIELD] = request
    return {
        "tasks": [
            {"id": DEPENDENCY_ID, "status": dependency_status},
            task,
        ],
        "blockers": [],
    }


def _init_git_repo(repo: Path) -> tuple:
    repo.mkdir(parents=True, exist_ok=True)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    return git, repo


def trust(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    state_dir: Path,
    tips: dict[str, str],
    *,
    status_path: Path | None = None,
    activity_path: Path | None = None,
    repo_root: Path | None = None,
) -> dict:
    """Give the CLI one trusted configuration, one remote and one store, and count what it touches.

    Only external I/O boundaries are replaced: the remote's ref answer, the GCS client,
    the status sync hook, and the key reader. Configuration, canonical request checks,
    commit-pinned evidence reading, source resolution, and ancestry are all real.
    """
    canonical_root = (repo_root or tmp_path).resolve()
    config_dir = canonical_root / ".orchestrator"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "config.json"
    effective_status = status_path or (canonical_root / "ai-status.json")
    effective_activity = activity_path or (canonical_root / "ai-activity-log.jsonl")
    settings = {
        "enabled": True,
        "secret_reference": "projects/999999999999/secrets/test-release-lease-key",
        "state_uri": "",
        "github_repository": REPOSITORY,
        "workflow": ".github/workflows/deploy-dev.yml",
        "ttl_seconds": 300,
        "environments": {
            "dev": {"state_uri": STATE_URI, "dispatch_ref": "dev"},
            "production": {"state_uri": "gs://unit-test-production/release-leases", "dispatch_ref": "release/production"},
        },
    }

    def configure(**changes) -> None:
        settings.update(changes)
        config_path.write_text(
            json.dumps({
                "paths": {
                    "status_file": str(effective_status),
                    "activity_log": str(effective_activity),
                },
                "release_lease_issuer": settings,
            }),
            encoding="utf-8",
        )

    configure()
    monkeypatch.setenv("PANTHEON_STATUS_ROOT", str(canonical_root))
    for _env_name in ("ORCH_STATUS_ROOT", "ORCH_CONFIG_PATH", "PANTHEON_CONFIG_PATH"):
        monkeypatch.delenv(_env_name, raising=False)
    monkeypatch.setattr(supervisor_module, "sync_status_pipeline", lambda config: True)
    queried: list[str] = []
    opened: list[str] = []
    keys: list[object] = []

    def remote(root, url, patterns):
        queried.append(url)
        if url != f"https://github.com/{REPOSITORY}.git":
            return None
        return [f"{sha}\trefs/heads/{ref}" for ref, sha in tips.items() if f"refs/heads/{ref}" in patterns]

    def open_store(uri, *, require_existing=False):
        opened.append(str(uri))
        return LeaseStateStore(state_dir) if uri == STATE_URI else LeaseStateStore(uri, require_existing=require_existing)

    load_key = issuer_module.load_private_key

    def count_key(**kwargs):
        keys.append(kwargs)
        return load_key(**kwargs)

    monkeypatch.setattr(bridge, "_remote_ref_lines", remote)
    monkeypatch.setattr(issuer_module, "LeaseStateStore", open_store)
    monkeypatch.setattr(issuer_module, "load_private_key", count_key)
    # Governed signer is an independent synthetic key source, not the operator's
    # private-key flag or environment. Never contact live Secret Manager.
    configured_key = load_key(key_path=tmp_path / "lease.key")
    monkeypatch.setattr(bridge, "load_private_key_from_secret_reference", lambda ref: configured_key)
    if repo_root is not None:
        monkeypatch.setattr(issuer_module, "ROOT", repo_root)
    return {"configure": configure, "config_path": config_path, "settings": settings,
            "queried": queried, "opened": opened, "keys": keys, "tips": tips}


@pytest.fixture
def supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    private_pem, public_pem = generate_keypair()
    private_key_path = tmp_path / "lease.key"
    private_key_path.write_bytes(private_pem)
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", public_pem.decode())

    repo = tmp_path / "repo"
    git, _ = _init_git_repo(repo)
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("print('candidate')\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "candidate")
    candidate_sha = git("rev-parse", "HEAD")

    manifest = build_manifest(candidate_sha=candidate_sha)
    registry = build_registry(manifest)
    ev_dir = repo / "docs/evidence/gates"
    ev_dir.mkdir(parents=True)
    manifest_path = ev_dir / "RELEASE_MANIFEST.json"
    registry_path = ev_dir / "RELEASE_GATE_REGISTRY.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    git("add", "docs/evidence/gates")
    git("commit", "-m", "evidence")
    evidence_sha = git("rev-parse", "HEAD")

    status = build_status(request=build_request(manifest))
    status_path = repo / "ai-status.json"
    activity_path = repo / "ai-activity-log.jsonl"
    status_path.write_text(json.dumps(status), encoding="utf-8")

    from delivery_toolchain.release.release_lease import load_private_key

    return {
        "tmp_path": repo,
        "candidate_sha": candidate_sha,
        "evidence_sha": evidence_sha,
        "private_key": load_private_key(key_path=private_key_path),
        "private_key_path": private_key_path,
        "public_key": load_pem_public_key(public_pem),
        "manifest": manifest,
        "manifest_path": manifest_path,
        "registry": registry,
        "registry_path": registry_path,
        "status": status,
        "status_path": status_path,
        "activity_path": activity_path,
        "state_dir": tmp_path / "release-leases",
        "trusted": trust(
            monkeypatch,
            tmp_path,
            tmp_path / "release-leases",
            {"dev": evidence_sha},
            status_path=status_path,
            activity_path=activity_path,
            repo_root=repo,
        ),
    }


def issue(supervisor: dict, **overrides) -> dict:
    store = overrides.pop("state_store", None) or LeaseStateStore(supervisor["state_dir"])
    kwargs = {
        "task_id": TASK_ID,
        "target_environment": "dev",
        "status": supervisor["status"],
        "registry": supervisor["registry"],
        "manifest": supervisor["manifest"],
        "manifest_errors": [],
        "private_key": supervisor["private_key"],
        "state_store": store,
        "root": supervisor["tmp_path"],
        "github_repository": "example/odayplus",
        "dispatch_ref": "dev",
        "dispatch_ref_sha": supervisor["evidence_sha"],
    }
    kwargs.update(overrides)
    record = issue_release_lease(**kwargs)
    assert record == store.get(record["lease_id"])
    return record["lease"]


# --------------------------------------------------------------------------
# Dependency preconditions
# --------------------------------------------------------------------------


def test_a_satisfied_dependency_graph_is_no_blocker() -> None:
    assert dependency_errors(build_status(), TASK_ID) == []


@pytest.mark.parametrize("status", ["todo", "in_progress", "review_approved", "cancelled", "completed", "unknown_status"])
def test_an_unfinished_dependency_blocks_issuance(status: str) -> None:
    errors = dependency_errors(build_status(dependency_status=status), TASK_ID)
    assert errors == [f"dependency {DEPENDENCY_ID} of {TASK_ID} is {status!r}, expected 'done'"]


def test_an_unresolvable_dependency_is_a_blocker_not_a_pass() -> None:
    errors = dependency_errors(build_status(depends_on=["ODP-GHOST-001"]), TASK_ID)
    assert any("cannot be resolved" in error for error in errors)


def test_a_dependency_id_differing_only_by_case_does_not_resolve() -> None:
    """Dependency identity is case-sensitive, because dispatch is.

    `task_archive.normalize_task_id` only strips whitespace, so the live board
    index, the archive filename and the dispatcher all treat `odp-a` and
    `ODP-A` as different tasks. An issuer that folded case would authorise a
    release against a prerequisite the dispatcher can never resolve -- the one
    outcome a fail-closed gate must not produce. Reported as unresolvable, it
    stays a fixable id mismatch instead.
    """

    status = build_status(depends_on=[DEPENDENCY_ID.lower()])
    errors = dependency_errors(status, TASK_ID)
    assert any("cannot be resolved" in error for error in errors)


def test_the_requesting_task_id_is_matched_case_sensitively() -> None:
    errors = dependency_errors(build_status(), TASK_ID.lower())
    assert errors == [
        f"task {TASK_ID.lower()} is not present in the Supervisor status document"
    ]


ARCHIVED_ID = "ODP-ARCHIVED-001"


def write_archive_snapshot(archive: Path, task_id: str, terminal_status: str) -> Path:
    """Write a snapshot the way `task_archive` writes one, not the way the
    reader used to guess.

    The previous fixtures named the file `odp-archived-001.json` and carried a
    top-level `status`. The archiver produces neither: it names the file from
    the task id verbatim and records the outcome as `terminal_status`, with the
    task preserved under `task`. Those fixtures kept these tests green while
    every real archived dependency resolved as unresolvable, so the fixture is
    now derived from `archive_task_path` and the real envelope.
    """

    path = archive / archive_task_path(task_id).name
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "task_id": task_id,
                "archived_at": "2026-08-25T16:44:53Z",
                "terminal_status": terminal_status,
                "terminal_outcome": "completed",
                "task": {"id": task_id, "status": terminal_status},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_a_dependency_completed_before_archival_still_resolves(tmp_path: Path) -> None:
    archive = tmp_path / "tasks"
    archive.mkdir()
    write_archive_snapshot(archive, ARCHIVED_ID, "done")
    status = build_status(depends_on=[ARCHIVED_ID])
    assert dependency_errors(status, TASK_ID, archive_dir=archive) == []


def test_superseded_and_invalidated_dependencies_follow_canonical_archive_rules(tmp_path: Path) -> None:
    import hashlib

    from task_archive import archive_correction_path

    board_sup = build_status(depends_on=["SUP-BOARD"])
    board_sup["tasks"].append({"id": "SUP-BOARD", "status": "done", "terminal_outcome": "superseded"})
    errors = dependency_errors(board_sup, TASK_ID)
    assert any("is 'superseded', expected 'done'" in e for e in errors)

    archive = tmp_path / "tasks"
    corr_dir = tmp_path / "corrections"
    archive.mkdir()
    corr_dir.mkdir()

    sup_path = archive / archive_task_path("SUP-ARCH").name
    sup_path.write_text(
        json.dumps({
            "version": 1,
            "task_id": "SUP-ARCH",
            "terminal_status": "done",
            "terminal_outcome": "superseded",
            "task": {"id": "SUP-ARCH", "status": "done", "terminal_outcome": "superseded"},
        }),
        encoding="utf-8",
    )
    errors = dependency_errors(build_status(depends_on=["SUP-ARCH"]), TASK_ID, archive_dir=archive)
    assert any("is 'superseded', expected 'done'" in e for e in errors)

    inv_path = write_archive_snapshot(archive, "INV-ARCH", "done")
    inv_bytes = inv_path.read_bytes()
    (corr_dir / archive_correction_path("INV-ARCH").name).write_text(
        json.dumps({
            "schema_version": 1,
            "type": "archive_recovery_invalidation",
            "task_id": "INV-ARCH",
            "actor": "test-actor",
            "coordination_task_id": "COORD-001",
            "reason": "invalidated in test",
            "evidence_ref": "test-ref",
            "invalidated_at": "2026-09-04T12:00:00Z",
            "snapshot_sha256": hashlib.sha256(inv_bytes).hexdigest(),
        }),
        encoding="utf-8",
    )
    errors = dependency_errors(build_status(depends_on=["INV-ARCH"]), TASK_ID, archive_dir=archive)
    assert any("is 'blocked', expected 'done'" in e for e in errors)

    # Evidence that exists but cannot be read is told apart from an unarchived id.
    write_archive_snapshot(archive, "CORR-TEXT", "done")
    (corr_dir / archive_correction_path("CORR-TEXT").name).write_text("{bad-json", encoding="utf-8")
    write_archive_snapshot(archive, "CORR-DIR", "done")
    (corr_dir / archive_correction_path("CORR-DIR").name).mkdir()
    (archive / archive_task_path("SNAP-TEXT").name).write_text("{bad-json", encoding="utf-8")
    (archive / archive_task_path("SNAP-DIR").name).mkdir()
    loop = archive / archive_task_path("SNAP-LOOP").name
    loop.symlink_to(loop)
    for dependency, unreadable in [
        ("CORR-TEXT", True), ("CORR-DIR", True), ("SNAP-TEXT", True), ("SNAP-DIR", True), ("SNAP-LOOP", True), ("ABSENT", False),
    ]:
        status = build_status(depends_on=[dependency])
        for kwargs in (
            {"archive_dir": archive},
            {"archived_states": resolve_archived_dependency_states(status, TASK_ID, archive)},
        ):
            errors = dependency_errors(status, TASK_ID, **kwargs)
            assert len(errors) == 1 and (ARCHIVE_UNREADABLE in errors[0]) is unreadable, dependency
            assert ("cannot be resolved" in errors[0]) is not unreadable


# What the canonical archive and correction writers record, and one change to it.
_ARCHIVE_CHANGES = {
    "intact": ({}, None),
    # Writers before the envelope left fields out; a missing field contradicts nothing.
    "no_envelope_identity": ({"task_id": ...}, None),
    "no_nested_identity": ({"task": {"status": "done"}}, None),
    "no_terminal_status": ({"terminal_status": ...}, None),
    "no_nested_status": ({"task": {"id": ARCHIVED_ID}}, None),
    "no_nested_task": ({"task": ...}, None),
    "envelope_names_another": ({"task_id": "ODP-ELSE-001"}, ARCHIVE_UNREADABLE),
    "envelope_identity_null": ({"task_id": None}, ARCHIVE_UNREADABLE),
    "nested_names_another": ({"task": {"id": "ODP-ELSE-001", "status": "done"}}, ARCHIVE_UNREADABLE),
    "both_name_another": ({"task_id": "ODP-ELSE-001", "task": {"id": "ODP-ELSE-001", "status": "done"}}, ARCHIVE_UNREADABLE),
    "terminal_only_in_nested": ({"terminal_status": "in_progress"}, ARCHIVE_UNREADABLE),
    "terminal_only_in_envelope": ({"task": {"id": ARCHIVED_ID, "status": "in_progress"}}, ARCHIVE_UNREADABLE),
}
_CORRECTION_CHANGES = {
    "intact": ({}, "is 'blocked', expected 'done'"),
    **{name: (change, ARCHIVE_UNREADABLE) for name, change in {
        "schema_true": {"schema_version": True}, "schema_text": {"schema_version": "1"}, "schema_float": {"schema_version": 1.0},
        "schema_other": {"schema_version": 2}, "time_object": {"invalidated_at": {"at": "2026-09-04"}},
        "time_number": {"invalidated_at": 7}, "time_missing": {"invalidated_at": ...}, "reason_list": {"reason": ["x"]},
        "names_another": {"task_id": "ODP-ELSE-001"}, "other_snapshot": {"snapshot_sha256": "0" * 64},
    }.items()},
}


@pytest.mark.parametrize("target, name", [
    *(("archive", name) for name in _ARCHIVE_CHANGES), *(("correction", name) for name in _CORRECTION_CHANGES),
])
def test_an_archive_or_correction_that_contradicts_itself_is_unreadable(tmp_path: Path, target: str, name: str) -> None:
    import hashlib

    from task_archive import archive_correction_path

    def changed(record: dict, change: dict) -> dict:
        return {key: value for key, value in {**record, **change}.items() if value is not ...}

    archive, corrections = tmp_path / "tasks", tmp_path / "corrections"
    archive.mkdir()
    corrections.mkdir()
    change, expected = (_ARCHIVE_CHANGES if target == "archive" else _CORRECTION_CHANGES)[name]
    snapshot = write_archive_snapshot(archive, ARCHIVED_ID, "done")
    if target == "archive":
        snapshot.write_text(json.dumps(changed(json.loads(snapshot.read_text()), change)))
    else:
        (corrections / archive_correction_path(ARCHIVED_ID).name).write_text(json.dumps(changed({
            "schema_version": 1, "type": "archive_recovery_invalidation", "task_id": ARCHIVED_ID, "actor": "test-actor",
            "coordination_task_id": "COORD-001", "reason": "test", "evidence_ref": "test-ref",
            "invalidated_at": "2026-09-04T12:00:00Z", "snapshot_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        }, change)))
    errors = dependency_errors(build_status(depends_on=[ARCHIVED_ID]), TASK_ID, archive_dir=archive)
    assert [expected in error for error in errors] == ([] if expected is None else [True])


@pytest.mark.parametrize("bad_release", ["bad-str", ["list"], 123, True])
def test_issuance_errors_handles_non_object_registry_release(bad_release: object) -> None:
    from release_lease import issuance_errors

    errors = issuance_errors(
        status=build_status(),
        registry={"schema_version": "2.0.0", "release": bad_release},
        manifest=None,
        manifest_errors=["manifest unavailable"],
        task_id=TASK_ID,
        target_environment="dev",
    )
    assert isinstance(errors, list) and errors


def test_an_archived_dependency_that_never_finished_still_blocks(tmp_path: Path) -> None:
    archive = tmp_path / "tasks"
    archive.mkdir()
    write_archive_snapshot(archive, ARCHIVED_ID, "blocked")
    status = build_status(depends_on=[ARCHIVED_ID])
    errors = dependency_errors(status, TASK_ID, archive_dir=archive)
    assert any("is 'blocked', expected 'done'" in error for error in errors)


def test_the_archive_snapshot_is_read_under_the_name_the_archiver_writes(
    tmp_path: Path,
) -> None:
    """The upper-case name is the whole bug, so pin it explicitly.

    Reading `<task-id>.json` lower-cased found nothing on a case-sensitive
    filesystem. That turned every completed, archived prerequisite into
    "cannot be resolved" and made the issuer refuse releases whose dependency
    graph `check_task_dependency_resolvability.py` reported as satisfied.
    """

    archive = tmp_path / "tasks"
    archive.mkdir()
    path = write_archive_snapshot(archive, ARCHIVED_ID, "done")
    assert path.name == f"{ARCHIVED_ID}.json"
    assert not (archive / f"{ARCHIVED_ID.lower()}.json").exists()
    assert dependency_errors(build_status(depends_on=[ARCHIVED_ID]), TASK_ID, archive_dir=archive) == []


def test_an_unknown_task_cannot_request_a_lease() -> None:
    errors = dependency_errors(build_status(), "ODP-NOT-A-TASK-001")
    assert errors == [
        "task ODP-NOT-A-TASK-001 is not present in the Supervisor status document"
    ]


def test_a_task_with_no_dependencies_is_not_blocked_by_the_graph() -> None:
    assert dependency_errors(build_status(depends_on=[]), TASK_ID) == []


# --------------------------------------------------------------------------
# Issuance
# --------------------------------------------------------------------------


def test_an_issued_lease_verifies_against_the_public_key(supervisor) -> None:
    store = LeaseStateStore(supervisor["state_dir"])
    lease = issue(supervisor, state_store=store)

    assert lease["task_id"] == TASK_ID
    assert lease["target_environment"] == "dev"
    assert store.get(lease["lease_id"])["state"] == STATE_ISSUED
    assert verify_lease(
        lease,
        public_key=supervisor["public_key"],
        state_store=store,
        expected_task_id=TASK_ID,
        expected_candidate_sha=supervisor["candidate_sha"],
        expected_manifest_digest=supervisor["manifest"]["manifest_digest"],
        expected_environment="dev",
    ) == []


def test_the_release_binding_is_derived_from_committed_truth(supervisor) -> None:
    """A caller picks the task and environment; it never asserts the artifact."""

    lease = issue(supervisor)
    assert lease["candidate_sha"] == supervisor["registry"]["release"]["candidate_sha"]
    assert lease["manifest_digest"] == supervisor["manifest"]["manifest_digest"]
    assert lease["release_id"] == supervisor["manifest"]["release_id"]


def test_every_lease_is_unique(supervisor) -> None:
    store = LeaseStateStore(supervisor["state_dir"])
    first = issue(supervisor, state_store=store)
    second = issue(supervisor, state_store=store)
    assert first["lease_id"] != second["lease_id"]
    assert first["nonce"] != second["nonce"]


def test_an_unfinished_dependency_yields_no_lease(supervisor) -> None:
    with pytest.raises(LeaseIssuanceError) as excinfo:
        issue(supervisor, status=build_status(dependency_status="in_progress"))
    assert any("expected 'done'" in error for error in excinfo.value.errors)
    assert not list(LeaseStateStore(supervisor["state_dir"]).directory.glob("*.json"))


def test_a_no_go_registry_yields_no_lease(supervisor) -> None:
    registry = build_registry(supervisor["manifest"], decision="no-go")
    with pytest.raises(LeaseIssuanceError) as excinfo:
        issue(supervisor, registry=registry)
    assert any("expected 'go'" in error for error in excinfo.value.errors)


def test_a_manifest_the_registry_does_not_name_yields_no_lease(supervisor) -> None:
    with pytest.raises(LeaseIssuanceError) as excinfo:
        issue(supervisor, manifest_errors=["manifest.candidate_sha does not match"])
    assert "manifest.candidate_sha does not match" in excinfo.value.errors


def test_staging_needs_the_dev_verified_stage(supervisor) -> None:
    with pytest.raises(LeaseIssuanceError) as excinfo:
        issue(supervisor, target_environment="staging")
    assert any("registry admits 'dev', not 'staging'" in e for e in excinfo.value.errors)

    promoted = build_registry(
        supervisor["manifest"], stage="dev-verified", admission_target="staging"
    )
    lease = issue(supervisor, target_environment="staging", registry=promoted)
    assert lease["target_environment"] == "staging"


def test_production_is_refused_until_staging_is_verified(supervisor) -> None:
    with pytest.raises(LeaseIssuanceError) as excinfo:
        issue(supervisor, target_environment="production")
    assert any("registry admits 'dev', not 'production'" in e for e in excinfo.value.errors)

    promoted = build_registry(
        supervisor["manifest"],
        stage="staging-verified",
        environment="staging",
        admission_target="production",
    )
    lease = issue(supervisor, target_environment="production", registry=promoted)
    assert lease["target_environment"] == "production"


def test_an_unknown_environment_is_refused(supervisor) -> None:
    with pytest.raises(LeaseIssuanceError) as excinfo:
        issue(supervisor, target_environment="wherever")
    assert any("target_environment 'wherever'" in error for error in excinfo.value.errors)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def cli_issue_args(supervisor: dict, output: Path, **extra) -> list[str]:
    argv = [
        "issue",
        "--task-id",
        TASK_ID,
        "--environment",
        extra.get("environment", "dev"),
        "--state-dir",
        extra.get("state_uri", STATE_URI),
        "--private-key-file",
        str(supervisor["private_key_path"]),
        "--output",
        str(output),
    ]
    if extra.get("include_dispatch_binding", True):
        github_repository = extra.get("github_repository", "example/odayplus")
        dispatch_ref = extra.get("dispatch_ref", "dev")
        dispatch_ref_sha = extra.get("dispatch_ref_sha", supervisor["evidence_sha"])
        if github_repository is not None:
            argv.extend(["--github-repository", github_repository])
        if dispatch_ref is not None:
            argv.extend(["--dispatch-ref", dispatch_ref])
        if dispatch_ref_sha is not None:
            argv.extend(["--dispatch-ref-sha", dispatch_ref_sha])
    return argv


def test_cli_issue_rejects_removed_override_flags(supervisor, capsys) -> None:
    output = supervisor["tmp_path"] / "refused.json"
    for flag in ("--status", "--registry", "--manifest", "--archive-dir", "--release-sha"):
        with pytest.raises(SystemExit) as excinfo:
            main([*cli_issue_args(supervisor, output), flag, "override"])
        assert excinfo.value.code == 2
        assert "unrecognized arguments" in capsys.readouterr().err
    assert supervisor["trusted"]["opened"] == supervisor["trusted"]["keys"] == []


def test_cli_issue_writes_a_lease_and_records_it(supervisor, monkeypatch) -> None:
    monkeypatch.chdir(supervisor["tmp_path"])
    output = supervisor["tmp_path"] / "lease.json"
    assert main(cli_issue_args(supervisor, output)) == 0

    lease = json.loads(output.read_text(encoding="utf-8"))
    record = LeaseStateStore(supervisor["state_dir"], require_existing=True).get(lease["lease_id"])
    assert record["state"] == STATE_ISSUED
    assert record["issued_by"] == ".orchestrator/release_lease.py"


def test_cli_issue_refuses_a_blocked_release(supervisor, capsys) -> None:
    supervisor["status_path"].write_text(
        json.dumps(build_status(dependency_status="blocked")), encoding="utf-8"
    )
    output = supervisor["tmp_path"] / "lease.json"
    assert main(cli_issue_args(supervisor, output)) == 1
    assert not output.exists()
    assert "release lease issuance blocked" in capsys.readouterr().err


def test_cli_revoke_then_show_reports_the_state_without_the_credential(
    supervisor, capsys
) -> None:
    output = supervisor["tmp_path"] / "lease.json"
    assert main(cli_issue_args(supervisor, output)) == 0
    lease = json.loads(output.read_text(encoding="utf-8"))
    capsys.readouterr()

    common = ["--state-dir", STATE_URI]
    assert main(["revoke", lease["lease_id"], "--reason", "candidate withdrawn", *common]) == 0
    capsys.readouterr()

    assert main(["show", lease["lease_id"], *common]) == 1
    printed = capsys.readouterr().out
    assert STATE_REVOKED in printed
    assert lease["nonce"] not in printed
    assert lease["signature"]["value"] not in printed


def test_cli_show_fails_closed_for_an_unknown_lease(supervisor, capsys) -> None:
    LeaseStateStore(supervisor["state_dir"])
    assert (
        main(["show", "lease-" + "0" * 32, "--state-dir", str(supervisor["state_dir"])]) == 1
    )
    assert "is not in the durable state store" in capsys.readouterr().err


def test_cli_issue_propagates_signed_dispatch_binding(supervisor, monkeypatch) -> None:
    monkeypatch.chdir(supervisor["tmp_path"])
    output = supervisor["tmp_path"] / "bound-lease.json"
    args = cli_issue_args(
        supervisor,
        output,
        github_repository="example/odayplus",
        dispatch_ref="dev",
        dispatch_ref_sha=supervisor["evidence_sha"],
    )
    assert main(args) == 0

    lease = json.loads(output.read_text(encoding="utf-8"))
    store = LeaseStateStore(supervisor["state_dir"], require_existing=True)
    assert lease["github_repository"] == "example/odayplus"
    assert lease["dispatch_ref"] == "dev"
    assert lease["dispatch_ref_sha"] == supervisor["evidence_sha"]
    assert verify_lease(
        lease,
        public_key=supervisor["public_key"],
        state_store=store,
        expected_task_id=TASK_ID,
        expected_candidate_sha=supervisor["candidate_sha"],
        expected_manifest_digest=supervisor["manifest"]["manifest_digest"],
        expected_environment="dev",
        expected_github_repository="example/odayplus",
        expected_dispatch_ref="dev",
        expected_dispatch_ref_sha=supervisor["evidence_sha"],
    ) == []
    assert any(
        "lease.dispatch_ref_sha" in e
        for e in verify_lease(
            lease,
            public_key=supervisor["public_key"],
            state_store=store,
            expected_dispatch_ref_sha="f" * 40,
        )
    )


@pytest.mark.parametrize(
    "missing",
    [
        {"include_dispatch_binding": False},
        {"github_repository": None},
        {"dispatch_ref": None},
        {"dispatch_ref_sha": None},
        {"github_repository": None, "dispatch_ref": None},
        {"github_repository": "bad-repo"},
        {"dispatch_ref": "a" * 40},
        {"dispatch_ref_sha": "not-a-sha"},
    ],
)
def test_cli_and_programmatic_issue_refuse_missing_or_malformed_dispatch_binding_before_store_write(
    supervisor, capsys, missing: dict,
) -> None:
    output = supervisor["tmp_path"] / "refused-lease.json"
    assert main(cli_issue_args(supervisor, output, **missing)) == 1
    assert not output.exists()
    assert not supervisor["state_dir"].exists()
    assert "release lease issuance blocked" in capsys.readouterr().err

    store = LeaseStateStore(supervisor["state_dir"])
    with pytest.raises(LeaseIssuanceError):
        issue(
            supervisor,
            state_store=store,
            **(
                {"github_repository": None, "dispatch_ref": None, "dispatch_ref_sha": None}
                if missing.get("include_dispatch_binding") is False
                else missing
            ),
        )
    assert list(store.directory.glob("*.json")) == []


_UNTRUSTED_ISSUES = {
    # case: (arguments the operator names, configuration changes, remote tips, refusal, remote is asked)
    "another_repository": ({"github_repository": "attacker/odayplus"}, {}, None, "not the repository the trusted", False),
    "another_ref": ({"dispatch_ref": "release/production"}, {}, None, "not the trusted ref of dev", False),
    "ref_in_another_case": ({"dispatch_ref": "Dev"}, {}, None, "not the trusted ref of dev", False),
    "another_environments_store": (
        {"state_uri": "gs://unit-test-production/release-leases"}, {}, None, "not the trusted store of dev", False),
    "a_local_store": ({"state_uri": "/tmp/release-leases"}, {}, None, "not the trusted store of dev", False),
    "no_store": ({"state_uri": ""}, {}, None, "not the trusted store of dev", False),
    "remote_holds_another_commit": ({}, {}, {"dev": "f" * 40}, "not the commit example/odayplus holds", True),
    "named_commit_is_not_the_tip": ({"dispatch_ref_sha": "f" * 40}, {}, None, "not the commit example/odayplus holds", True),
    "ref_absent_from_the_remote": ({}, {}, {}, "does not resolve to exactly one commit", True),
    "environment_not_mapped": (
        {}, {"environments": {"staging": {"state_uri": STATE_URI, "dispatch_ref": "dev"}}}, None, "no trusted issuer mapping", False),
    "issuer_disabled": ({}, {"enabled": False}, None, "does not enable a release lease issuer", False),
    "issuer_settings_invalid": ({}, {"github_repository": "not-a-repository"}, None, "owner/repository identifier", False),
}


@pytest.mark.parametrize("case", _UNTRUSTED_ISSUES)
def test_cli_issue_refuses_an_untrusted_source_or_store_before_any_side_effect(supervisor, capsys, case: str) -> None:
    named, changes, tips, expected, asked = _UNTRUSTED_ISSUES[case]
    trusted = supervisor["trusted"]
    trusted["configure"](**changes)
    if tips is not None:
        trusted["tips"].clear()
        trusted["tips"].update(tips)
    before = trusted["config_path"].read_bytes()
    output = supervisor["tmp_path"] / "refused.json"
    assert main(cli_issue_args(supervisor, output, **named)) == 1
    assert expected in capsys.readouterr().err
    assert trusted["opened"] == trusted["keys"] == [] and not output.exists() and not supervisor["state_dir"].exists()
    assert bool(trusted["queried"]) is asked
    assert trusted["config_path"].read_bytes() == before


def test_cli_issue_without_a_configuration_is_refused(supervisor, capsys) -> None:
    trusted = supervisor["trusted"]
    trusted["config_path"].unlink()
    assert main(cli_issue_args(supervisor, supervisor["tmp_path"] / "refused.json")) == 1
    assert "config does not exist" in capsys.readouterr().err
    assert trusted["opened"] == trusted["keys"] == trusted["queried"] == []


def test_cli_issue_refuses_a_source_that_moves_before_the_write(supervisor, monkeypatch, capsys) -> None:
    trusted, open_store = supervisor["trusted"], issuer_module.LeaseStateStore

    def moving_store(*args, **kwargs):
        store = open_store(*args, **kwargs)
        record_issued = store.record_issued

        def move(*record_args, **record_kwargs):
            trusted["tips"]["dev"] = "f" * 40
            return record_issued(*record_args, **record_kwargs)

        monkeypatch.setattr(store, "record_issued", move)
        return store

    monkeypatch.setattr(issuer_module, "LeaseStateStore", moving_store)
    output = supervisor["tmp_path"] / "moved.json"
    assert main(cli_issue_args(supervisor, output)) == 1
    err = capsys.readouterr().err
    assert ("not the commit example/odayplus holds" in err) or (bridge._DISPATCH_REF_MOVED in err), err
    assert trusted["opened"] == [STATE_URI] and not output.exists()
    assert list(supervisor["state_dir"].glob("*.json")) == []


def test_cli_never_assumes_a_store(supervisor, capsys) -> None:
    for command in (["revoke", "lease-" + "0" * 32, "--reason", "x"], ["show", "lease-" + "0" * 32],
                    ["issue", "--task-id", TASK_ID, "--environment", "dev"]):
        with pytest.raises(SystemExit):
            main(command)
        assert "--state-dir" in capsys.readouterr().err
    assert supervisor["trusted"]["opened"] == []


@pytest.mark.parametrize("configured", ["example/odayplus", "Example/ODayPlus"])
def test_repository_spelling_is_one_identity_and_everything_else_is_exact(supervisor, configured: str) -> None:
    supervisor["trusted"]["configure"](github_repository=configured)
    output = supervisor["tmp_path"] / "lease.json"
    assert main(cli_issue_args(supervisor, output, github_repository="EXAMPLE/OdayPlus")) == 0
    lease = json.loads(output.read_text(encoding="utf-8"))
    assert lease["github_repository"] == REPOSITORY

    def errors(**expected) -> list[str]:
        return verify_lease(
            lease, public_key=supervisor["public_key"], state_store=LeaseStateStore(supervisor["state_dir"]),
            **{"expected_github_repository": "Example/ODayPlus", "expected_dispatch_ref": "dev",
               "expected_dispatch_ref_sha": supervisor["evidence_sha"], **expected})

    assert errors() == []
    for field, value in (
        ("github_repository", "example/odayplus2"), ("github_repository", "other/odayplus"), ("github_repository", "odayplus"),
        ("dispatch_ref", "Dev"), ("dispatch_ref_sha", supervisor["evidence_sha"].upper()), ("dispatch_ref_sha", "f" * 40),
    ):
        refused = errors(**{f"expected_{field}": value})
        assert len(refused) == 1 and f"lease.{field}" in refused[0]


def test_the_registry_judges_the_commit_that_is_signed(supervisor) -> None:
    """The candidate itself is eligible; the commit the lease would name is not."""
    store = LeaseStateStore(supervisor["state_dir"])
    with pytest.raises(LeaseIssuanceError) as excinfo:
        issue(supervisor, state_store=store, dispatch_ref_sha="f" * 40)
    assert any("is not an ancestor of expected SHA" in error for error in excinfo.value.errors)
    assert list(store.directory.glob("*.json")) == []
    with pytest.raises(TypeError):
        issue(supervisor, state_store=store, release_sha=supervisor["candidate_sha"])


def test_cli_issue_to_admission_cutover_contract_refuses_descendant_drift_and_legacy_lease(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    import subprocess

    from delivery_toolchain.release.check_runtime_admission import (
        main as admission_main,
    )
    from delivery_toolchain.release.release_lease import build_lease, load_private_key

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('candidate')\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "candidate")
    candidate = git("rev-parse", "HEAD")

    # Point check_candidate_ancestry at the isolated temp git repo while keeping
    # the real CLI and admission code paths intact.
    import delivery_toolchain.release.check_runtime_admission as admission_mod
    from delivery_toolchain.e2e.check_release_gate_registry import (
        check_candidate_ancestry as real_ancestry,
    )

    monkeypatch.setattr(
        admission_mod,
        "check_candidate_ancestry",
        lambda c, e, _root: real_ancestry(c, e, repo),
    )

    private_pem, public_pem = generate_keypair()
    priv_path = tmp_path / "lease.key"
    pub_path = tmp_path / "lease.pub"
    priv_path.write_bytes(private_pem)
    pub_path.write_bytes(public_pem)

    manifest = build_manifest(candidate_sha=candidate)
    manifest["data_snapshot"] = {
        "id": "snap-test-001",
        "uri": "gs://odayplus-snapshots/masked/snap-test-001.tar.gz",
        "object_generation": 123,
        "content_sha256": "sha256:" + "d" * 64,
        "data_contract_digest": manifest["data_contract_digest"],
        "masked": True,
    }
    manifest["rollback_release"] = {
        "release_id": "odp-prev-001",
        "candidate_sha": "0" * 40,
        "manifest_digest": "sha256:" + "e" * 64,
        "components": {
            "api": {"image": "ghcr.io/example/api@sha256:" + "2" * 64},
            "web": {"image": "ghcr.io/example/web@sha256:" + "3" * 64},
        },
        "data_snapshot": {
            "id": "snap-prev-001",
            "uri": "gs://odayplus-snapshots/masked/snap-prev-001.tar.gz",
            "object_generation": 122,
            "content_sha256": "sha256:" + "f" * 64,
            "data_contract_digest": manifest["data_contract_digest"],
            "masked": True,
        },
    }
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    registry = build_registry(manifest)
    ev_dir = repo / "docs" / "evidence" / "gates"
    ev_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = ev_dir / "RELEASE_MANIFEST.json"
    registry_path = ev_dir / "RELEASE_GATE_REGISTRY.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    git("add", "docs/evidence/gates/RELEASE_MANIFEST.json", "docs/evidence/gates/RELEASE_GATE_REGISTRY.json")
    git("commit", "-m", "evidence 1 with registry and manifest")
    e1 = git("rev-parse", "HEAD")

    (repo / "docs" / "evidence" / "gates" / "e2.md").write_text("e2\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "evidence 2")
    e2 = git("rev-parse", "HEAD")

    (repo / "src" / "verifier.py").write_text("print('new verifier')\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "newer verifier")
    newer_verifier = git("rev-parse", "HEAD")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(issuer_module, "ROOT", repo)
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", public_pem.decode())

    status_path = repo / "ai-status.json"
    activity_path = repo / "ai-activity-log.jsonl"
    status_path.write_text(json.dumps(build_status(request=build_request(manifest))), encoding="utf-8")
    state_dir = tmp_path / "release-leases"

    trusted = trust(
        monkeypatch, tmp_path, state_dir, {"release/dev": "f" * 40},
        status_path=status_path, activity_path=activity_path, repo_root=repo,
    )
    trusted["configure"](environments={"dev": {"state_uri": STATE_URI, "dispatch_ref": "release/dev"}})

    # Non-descendant dispatch_ref_sha refused before touching store.
    bad_out = tmp_path / "bad.json"
    assert main([
        "issue", "--task-id", TASK_ID, "--environment", "dev",
        "--state-dir", STATE_URI,
        "--private-key-file", str(priv_path), "--output", str(bad_out),
        "--github-repository", "example/odayplus", "--dispatch-ref", "release/dev",
        "--dispatch-ref-sha", "f" * 40,
    ]) == 1
    assert not bad_out.exists()
    assert not state_dir.exists()

    # An old candidate does not reach a newer verifier by moving its ref there.
    trusted["tips"]["release/dev"] = newer_verifier
    assert main([
        "issue", "--task-id", TASK_ID, "--environment", "dev",
        "--state-dir", STATE_URI,
        "--private-key-file", str(priv_path), "--output", str(bad_out),
        "--github-repository", "example/odayplus", "--dispatch-ref", "release/dev",
        "--dispatch-ref-sha", newer_verifier,
    ]) == 1
    assert "touch non-evidence paths: src/verifier.py" in capsys.readouterr().err
    assert trusted["opened"] == trusted["keys"] == [] and not state_dir.exists()

    # Valid CLI issue bound to E1 succeeds.
    trusted["tips"]["release/dev"] = e1
    bound_out = tmp_path / "bound.json"
    assert main([
        "issue", "--task-id", TASK_ID, "--environment", "dev",
        "--state-dir", STATE_URI,
        "--private-key-file", str(priv_path), "--output", str(bound_out),
        "--github-repository", "example/odayplus", "--dispatch-ref", "release/dev",
        "--dispatch-ref-sha", e1,
    ]) == 0
    store = LeaseStateStore(state_dir, require_existing=True)
    bound_lease = json.loads(bound_out.read_text(encoding="utf-8"))
    assert bound_lease["dispatch_ref_sha"] == e1

    receipt_path = tmp_path / "receipt.json"
    common_admit = [
        "--environment", "dev", "--task-id", TASK_ID,
        "--lease-state-dir", str(state_dir), "--public-key-file", str(pub_path),
        "--registry", str(registry_path), "--manifest", str(manifest_path),
        "--manifest-digest", manifest["manifest_digest"], "--require-manifest-digest",
        "--dispatch-repository", "example/odayplus", "--dispatch-ref", "release/dev",
        "--require-dispatch-binding", "--receipt", str(receipt_path),
    ]

    # Compatible descendant E2 refused without consuming the lease.
    assert admission_main(["--sha", e2, "--lease-file", str(bound_out), *common_admit]) == 1
    e2_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert any("lease.dispatch_ref_sha" in e for e in e2_receipt["errors"]), e2_receipt["errors"]
    assert store.get(bound_lease["lease_id"])["state"] == STATE_ISSUED

    # A verifier from before the source binding refuses it too: upgrading only the
    # issuer admits nothing, on whichever ref still carries the old verifier.
    with monkeypatch.context() as older:
        older.setattr(native_lease, "LEASE_FIELDS", tuple(
            field for field in native_lease.LEASE_FIELDS
            if field not in ("github_repository", "dispatch_ref", "dispatch_ref_sha")))
        unbound_admit = [arg for arg in common_admit if arg != "--require-dispatch-binding"]
        assert admission_main(["--sha", e1, "--lease-file", str(bound_out), *unbound_admit]) == 1
    old_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert any("signature does not verify" in e for e in old_receipt["errors"]), old_receipt["errors"]
    assert store.get(bound_lease["lease_id"])["state"] == STATE_ISSUED

    # Exact E1 admitted and consumed once, however GitHub spells the repository; replay refused.
    common_admit[common_admit.index("example/odayplus")] = "Example/ODayPlus"
    assert admission_main(["--sha", e1, "--lease-file", str(bound_out), *common_admit]) == 0
    assert store.get(bound_lease["lease_id"])["state"] == "consumed"
    assert admission_main(["--sha", e1, "--lease-file", str(bound_out), *common_admit]) == 1

    # Legacy unbound lease refused under --require-dispatch-binding without downgrade.
    legacy = build_lease(
        task_id=TASK_ID, release_id=manifest["release_id"],
        candidate_sha=candidate, manifest_digest=manifest["manifest_digest"],
        target_environment="dev", allowed_action="deploy",
        private_key=load_private_key(key_path=priv_path),
    )
    store.record_issued(legacy)
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert admission_main(["--sha", e1, "--lease-file", str(legacy_path), *common_admit]) == 1
    legacy_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert any("lease.dispatch_ref_sha" in e for e in legacy_receipt["errors"]), legacy_receipt["errors"]
    assert store.get(legacy["lease_id"])["state"] == STATE_ISSUED


# --------------------------------------------------------------------------
# Ruling v15 regressions: clean subprocess startup, trusted canonical board,
# independent verification key, source-refusal early stop, git replacement.
# --------------------------------------------------------------------------


def test_v15_clean_subprocess_cli_starts_and_handles_refusal_and_valid_issue(tmp_path: Path) -> None:
    """README manual issue command runs in a clean Python process with zero supervisor pre-import."""
    import os
    import sys

    private_pem, public_pem = generate_keypair()
    priv_path = tmp_path / "lease.key"
    priv_path.write_bytes(private_pem)
    canonical_root = tmp_path / "canonical"
    git, _ = _init_git_repo(canonical_root)
    (canonical_root / "src").mkdir()
    (canonical_root / "src/app.py").write_text("print('clean-cli')\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "candidate")
    candidate_sha = git("rev-parse", "HEAD")

    manifest = build_manifest(candidate_sha=candidate_sha)
    registry = build_registry(manifest)
    ev_dir = canonical_root / "docs/evidence/gates"
    ev_dir.mkdir(parents=True)
    (ev_dir / "RELEASE_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (ev_dir / "RELEASE_GATE_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    git("add", "docs/evidence/gates")
    git("commit", "-m", "evidence")
    evidence_sha = git("rev-parse", "HEAD")

    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
    git("push", str(bare_remote), f"{evidence_sha}:refs/heads/dev")

    orch_dir = canonical_root / ".orchestrator"
    orch_dir.mkdir(parents=True, exist_ok=True)
    (orch_dir / "config.json").write_text(
        json.dumps({
            "paths": {
                "status_file": "ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
            },
            "release_lease_issuer": {
                "enabled": True,
                "secret_reference": "projects/999999999999/secrets/test-release-lease-key",
                "state_uri": "",
                "github_repository": REPOSITORY,
                "workflow": ".github/workflows/deploy-dev.yml",
                "ttl_seconds": 300,
                "environments": {"dev": {"state_uri": STATE_URI, "dispatch_ref": "dev"}},
            },
        }),
        encoding="utf-8",
    )
    scripts_dir = canonical_root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    launcher = scripts_dir / "ai-status.sh"
    launcher.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)

    # Provide only a minimal in-process fake google.cloud.storage backend via sitecustomize
    # so the real CLI sys.path bootstrap, canonical writer, and git checks run untouched.
    gcs_dir = tmp_path / "fake-gcs"
    gcs_dir.mkdir()
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        "import os, pathlib, sys, types\n"
        "root = pathlib.Path(os.environ['FAKE_GCS_DIR'])\n"
        "class NotFound(Exception): pass\n"
        "class PreconditionFailed(Exception): pass\n"
        "class _Blob:\n"
        "    def __init__(self, bucket, name):\n"
        "        self._bucket = bucket\n"
        "        self.name = name\n"
        "        self.generation = None\n"
        "    def _path(self):\n"
        "        p = self._bucket._root / self.name\n"
        "        p.parent.mkdir(parents=True, exist_ok=True)\n"
        "        return p\n"
        "    def reload(self):\n"
        "        p = self._path()\n"
        "        if not p.is_file():\n"
        "            raise NotFound(self.name)\n"
        "        self.generation = p.stat().st_mtime_ns\n"
        "    def download_as_text(self, if_generation_match=None):\n"
        "        p = self._path()\n"
        "        if not p.is_file():\n"
        "            raise NotFound(self.name)\n"
        "        return p.read_text(encoding='utf-8')\n"
        "    def upload_from_string(self, data, content_type=None, if_generation_match=None):\n"
        "        p = self._path()\n"
        "        if if_generation_match == 0:\n"
        "            try:\n"
        "                fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)\n"
        "            except FileExistsError as exc:\n"
        "                raise PreconditionFailed(self.name) from exc\n"
        "            with os.fdopen(fd, 'w', encoding='utf-8') as h:\n"
        "                h.write(data)\n"
        "        else:\n"
        "            if not p.is_file() or p.stat().st_mtime_ns != if_generation_match:\n"
        "                raise PreconditionFailed(self.name)\n"
        "            p.write_text(data, encoding='utf-8')\n"
        "class _Bucket:\n"
        "    def __init__(self, name):\n"
        "        self._root = root / name\n"
        "        self._root.mkdir(parents=True, exist_ok=True)\n"
        "    def exists(self): return True\n"
        "    def blob(self, name): return _Blob(self, name)\n"
        "class _Client:\n"
        "    def bucket(self, name): return _Bucket(name)\n"
        "    def list_blobs(self, bucket, prefix=''):\n"
        "        out = []\n"
        "        for p in sorted(bucket._root.rglob('*.json')):\n"
        "            rel = p.relative_to(bucket._root).as_posix()\n"
        "            if rel.startswith(prefix):\n"
        "                out.append(_Blob(bucket, rel))\n"
        "        return out\n"
        "google = types.ModuleType('google')\n"
        "cloud = types.ModuleType('google.cloud')\n"
        "storage = types.ModuleType('google.cloud.storage')\n"
        "storage.Client = _Client\n"
        "cloud.storage = storage\n"
        "google.cloud = cloud\n"
        "sys.modules['google'] = google\n"
        "sys.modules['google.cloud'] = cloud\n"
        "sys.modules['google.cloud.storage'] = storage\n",
        encoding="utf-8",
    )

    # A fixture-local executable stands in for the configured Secret Manager
    # boundary. Unknown commands/references fail closed; no host gcloud or live
    # credentials can be reached from this clean process.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_gcloud = bin_dir / "gcloud"
    fake_gcloud.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "expected = ['secrets', 'versions', 'access', 'latest', '--quiet', "
        "'--project', '999999999999', '--secret', 'test-release-lease-key']\n"
        "if sys.argv[1:] != expected: sys.exit(1)\n"
        f"sys.stdout.buffer.write(pathlib.Path({str(priv_path)!r}).read_bytes())\n",
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)

    clean_env = {
        "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PANTHEON_STATUS_ROOT": str(canonical_root),
        "ODP_RELEASE_LEASE_PUBLIC_KEY": public_pem.decode(),
        "FAKE_GCS_DIR": str(gcs_dir),
        "PYTHONPATH": str(site_dir),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{bare_remote}.insteadOf",
        "GIT_CONFIG_VALUE_0": f"https://github.com/{REPOSITORY}.git",
    }
    cli_script = Path(issuer_module.__file__).resolve()
    out_file = tmp_path / "lease.json"
    base_cmd = [
        sys.executable, str(cli_script), "issue",
        "--task-id", TASK_ID, "--environment", "dev",
        "--github-repository", REPOSITORY, "--dispatch-ref", "dev",
        "--dispatch-ref-sha", evidence_sha, "--state-dir", STATE_URI,
        "--private-key-file", str(priv_path), "--output", str(out_file),
    ]

    # 1. Blocked dependency refuses cleanly (no ModuleNotFoundError, zero lease written).
    (canonical_root / "ai-status.json").write_text(
        json.dumps(build_status(dependency_status="blocked", request=build_request(manifest))),
        encoding="utf-8",
    )
    refused = subprocess.run(base_cmd, cwd=canonical_root, env=clean_env, capture_output=True, text=True, check=False)
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "ModuleNotFoundError" not in refused.stderr
    assert "release lease issuance blocked" in refused.stderr
    assert not out_file.exists()
    assert list(gcs_dir.rglob("*.json")) == []

    # 1b. Missing independent verification public key refuses cleanly in a clean subprocess.
    (canonical_root / "ai-status.json").write_text(
        json.dumps(build_status(dependency_status="done", request=build_request(manifest))),
        encoding="utf-8",
    )
    env_no_pub = {k: v for k, v in clean_env.items() if k != "ODP_RELEASE_LEASE_PUBLIC_KEY"}
    no_pub = subprocess.run(base_cmd, cwd=canonical_root, env=env_no_pub, capture_output=True, text=True, check=False)
    assert no_pub.returncode == 1, no_pub.stdout + no_pub.stderr
    assert bridge._VERIFICATION_MATERIAL_UNAVAILABLE in no_pub.stderr
    assert not out_file.exists()
    assert list(gcs_dir.rglob("*.json")) == []

    # 1c. Mismatched independent verification public key refuses cleanly in a clean subprocess.
    _, wrong_public_pem = generate_keypair()
    env_wrong_pub = dict(clean_env, ODP_RELEASE_LEASE_PUBLIC_KEY=wrong_public_pem.decode())
    wrong_pub = subprocess.run(base_cmd, cwd=canonical_root, env=env_wrong_pub, capture_output=True, text=True, check=False)
    assert wrong_pub.returncode == 1, wrong_pub.stdout + wrong_pub.stderr
    assert bridge._VERIFICATION_MATERIAL_UNAVAILABLE in wrong_pub.stderr
    assert not out_file.exists()
    assert list(gcs_dir.rglob("*.json")) == []

    # 1d. Both operator keys match EACH OTHER but not the configured signer.
    wrong_private_pem, wrong_public_pem = generate_keypair()
    wrong_private_path = tmp_path / "unconfigured.key"
    wrong_private_path.write_bytes(wrong_private_pem)
    for key_source in ("file", "environment"):
        unauthorized_cmd = list(base_cmd)
        index = unauthorized_cmd.index("--private-key-file")
        unauthorized_env = dict(clean_env, ODP_RELEASE_LEASE_PUBLIC_KEY=wrong_public_pem.decode())
        if key_source == "file":
            unauthorized_cmd[index + 1] = str(wrong_private_path)
        else:
            del unauthorized_cmd[index:index + 2]
            unauthorized_env["ODP_RELEASE_LEASE_PRIVATE_KEY"] = wrong_private_pem.decode()
        board_before = (canonical_root / "ai-status.json").read_bytes()
        activity = canonical_root / "ai-activity-log.jsonl"
        activity_before = activity.read_bytes() if activity.exists() else None
        unauthorized = subprocess.run(
            unauthorized_cmd, cwd=canonical_root, env=unauthorized_env,
            capture_output=True, text=True, check=False,
        )
        assert unauthorized.returncode == 1, unauthorized.stdout + unauthorized.stderr
        assert bridge._VERIFICATION_MATERIAL_UNAVAILABLE in unauthorized.stderr
        assert (canonical_root / "ai-status.json").read_bytes() == board_before
        assert (activity.read_bytes() if activity.exists() else None) == activity_before
        assert not out_file.exists() and list(gcs_dir.rglob("*.json")) == []
        assert wrong_private_pem.decode().strip() not in unauthorized.stdout + unauthorized.stderr

    # 2. Valid request succeeds end-to-end in the clean subprocess.
    (canonical_root / "ai-status.json").write_text(
        json.dumps(build_status(dependency_status="done", request=build_request(manifest))),
        encoding="utf-8",
    )
    accepted = subprocess.run(base_cmd, cwd=canonical_root, env=clean_env, capture_output=True, text=True, check=False)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    issued_lease = json.loads(out_file.read_text(encoding="utf-8"))
    assert issued_lease["dispatch_ref_sha"] == evidence_sha
    assert len(list(gcs_dir.rglob("*.json"))) == 1
    board = json.loads((canonical_root / "ai-status.json").read_text(encoding="utf-8"))
    assert board["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued"
    assert board["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] == issued_lease["lease_id"]


@pytest.mark.parametrize(
    "conflict_kind",
    [
        "conflicting_status_roots",
        "orch_config_override",
        "pantheon_config_override",
        "status_file_redirect",
        "activity_log_redirect",
        "local_overlay_status_redirect",
    ],
)
def test_v15_cli_refuses_conflicting_status_root_and_config_overrides(
    supervisor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, conflict_kind: str,
) -> None:
    """Manual issue refuses any env/config redirection away from the canonical status root."""
    other = tmp_path / "other-board"
    (other / ".orchestrator").mkdir(parents=True)
    other_cfg = other / ".orchestrator" / "config.json"
    other_cfg.write_text(supervisor["trusted"]["config_path"].read_text(encoding="utf-8"), encoding="utf-8")
    trusted = supervisor["trusted"]

    if conflict_kind == "conflicting_status_roots":
        monkeypatch.setenv("ORCH_STATUS_ROOT", str(other))
    elif conflict_kind == "orch_config_override":
        monkeypatch.setenv("ORCH_CONFIG_PATH", str(other_cfg))
    elif conflict_kind == "pantheon_config_override":
        monkeypatch.setenv("PANTHEON_CONFIG_PATH", str(other_cfg))
    elif conflict_kind == "status_file_redirect":
        data = json.loads(trusted["config_path"].read_text(encoding="utf-8"))
        data["paths"]["status_file"] = str(other / "ai-status.json")
        trusted["config_path"].write_text(json.dumps(data), encoding="utf-8")
    elif conflict_kind == "activity_log_redirect":
        data = json.loads(trusted["config_path"].read_text(encoding="utf-8"))
        data["paths"]["activity_log"] = str(other / "ai-activity-log.jsonl")
        trusted["config_path"].write_text(json.dumps(data), encoding="utf-8")
    elif conflict_kind == "local_overlay_status_redirect":
        (trusted["config_path"].with_name("config.local.json")).write_text(
            json.dumps({"paths": {"status_file": str(other / "ai-status.json")}}),
            encoding="utf-8",
        )

    output = tmp_path / "refused.json"
    assert main(cli_issue_args(supervisor, output)) == 1
    assert "release lease issuance blocked" in capsys.readouterr().err
    assert trusted["opened"] == trusted["keys"] == trusted["queried"] == []
    assert not output.exists() and not supervisor["state_dir"].exists()


def test_v15_cli_requires_independent_public_key_and_refuses_wrong_signing_key_before_write(
    supervisor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    """CLI refuses missing independent verification key and rejects mismatched signing key pre-write."""
    trusted = supervisor["trusted"]
    output = tmp_path / "refused.json"

    # 1. Missing independent verification key -> refused before store open or private key load.
    monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY", raising=False)
    assert main(cli_issue_args(supervisor, output)) == 1
    assert bridge._VERIFICATION_MATERIAL_UNAVAILABLE in capsys.readouterr().err
    assert trusted["opened"] == trusted["keys"] == []
    assert not output.exists() and not supervisor["state_dir"].exists()

    # 2. Wrong signing key (does not match configured public key) -> refused BEFORE durable write.
    wrong_priv_pem, _ = generate_keypair()
    wrong_priv_path = tmp_path / "wrong.key"
    wrong_priv_path.write_bytes(wrong_priv_pem)
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", (
        supervisor["public_key"].public_bytes(
            encoding=__import__("cryptography.hazmat.primitives.serialization", fromlist=["Encoding"]).Encoding.PEM,
            format=__import__("cryptography.hazmat.primitives.serialization", fromlist=["PublicFormat"]).PublicFormat.SubjectPublicKeyInfo,
        ).decode()
    ))
    args = cli_issue_args(supervisor, output)
    args[args.index("--private-key-file") + 1] = str(wrong_priv_path)
    assert main(args) == 1
    err = capsys.readouterr().err
    assert bridge._VERIFICATION_MATERIAL_UNAVAILABLE in err, err
    assert not output.exists()
    assert not supervisor["state_dir"].exists() or list(supervisor["state_dir"].glob("*.json")) == []

    # 3. Omitting --private-key-file and env key uses secret_reference loader (with a fresh approval).
    supervisor["status_path"].write_text(
        json.dumps(build_status(request=build_request(
            supervisor["manifest"], approval_id="approval-cli-002", nonce="nonce-cli-002",
        ))),
        encoding="utf-8",
    )
    seen_refs: list[str] = []
    monkeypatch.delenv("ODP_RELEASE_LEASE_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(
        bridge,
        "load_private_key_from_secret_reference",
        lambda ref: seen_refs.append(ref) or supervisor["private_key"],
    )
    args_no_key = cli_issue_args(supervisor, output)
    idx = args_no_key.index("--private-key-file")
    del args_no_key[idx:idx + 2]
    assert main(args_no_key) == 0
    assert seen_refs == [trusted["settings"]["secret_reference"]]
    assert output.is_file()


@pytest.mark.parametrize("key_source", ["file", "environment", "configured"])
def test_v26_cli_configured_identity_accepts_each_existing_key_interface(
    supervisor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key_source: str,
) -> None:
    output = tmp_path / "authorized-lease.json"
    args = cli_issue_args(supervisor, output)
    idx = args.index("--private-key-file")
    if key_source != "file":
        del args[idx:idx + 2]
    if key_source == "environment":
        monkeypatch.setenv("ODP_RELEASE_LEASE_PRIVATE_KEY", supervisor["private_key_path"].read_text())
    else:
        monkeypatch.delenv("ODP_RELEASE_LEASE_PRIVATE_KEY", raising=False)
    refs: list[str] = []
    monkeypatch.setattr(
        bridge, "load_private_key_from_secret_reference",
        lambda ref: refs.append(ref) or supervisor["private_key"],
    )
    assert main(args) == 0
    assert refs == [supervisor["trusted"]["settings"]["secret_reference"]]
    lease = json.loads(output.read_text())
    assert native_lease.signature_errors(lease, public_key=supervisor["public_key"]) == []
    assert len(list(supervisor["state_dir"].glob("*.json"))) == 1
    # Already-delivered nonce cannot get another bearer from either CLI mode.
    assert main(args) == 1
    assert refs == [supervisor["trusted"]["settings"]["secret_reference"]]
    assert len(list(supervisor["state_dir"].glob("*.json"))) == 1


@pytest.mark.parametrize("key_source", ["file", "environment"])
def test_v26_cli_configured_signer_unavailable_is_not_an_offline_fallback(
    supervisor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, key_source: str,
) -> None:
    output = tmp_path / "no-signer-lease.json"
    args = cli_issue_args(supervisor, output)
    if key_source == "environment":
        idx = args.index("--private-key-file")
        del args[idx:idx + 2]
        monkeypatch.setenv("ODP_RELEASE_LEASE_PRIVATE_KEY", supervisor["private_key_path"].read_text())

    def unavailable(ref):
        raise bridge.SecretManagerAccessError("synthetic secret-bearing diagnostic")

    monkeypatch.setattr(bridge, "load_private_key_from_secret_reference", unavailable)
    before = supervisor["status_path"].read_bytes()
    assert main(args) == 1
    error = capsys.readouterr().err
    assert bridge._VERIFICATION_MATERIAL_UNAVAILABLE in error
    assert "secret-bearing" not in error
    assert supervisor["status_path"].read_bytes() == before
    assert not supervisor["activity_path"].exists()
    assert supervisor["trusted"]["opened"] == []
    assert not output.exists() and not supervisor["state_dir"].exists()


@pytest.mark.parametrize("key_source", ["file", "environment"])
def test_v26_cli_rejects_self_supplied_matching_keypair_before_reservation(
    supervisor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, key_source: str,
) -> None:
    """Matching operator keys do not establish the configured Secret Manager identity."""
    wrong_private, wrong_public = generate_keypair()
    wrong_file = tmp_path / "unauthorized.key"
    wrong_file.write_bytes(wrong_private)
    output = tmp_path / "unauthorized-lease.json"
    args = cli_issue_args(supervisor, output)
    idx = args.index("--private-key-file")
    if key_source == "file":
        args[idx + 1] = str(wrong_file)
    else:
        del args[idx:idx + 2]
        monkeypatch.setenv("ODP_RELEASE_LEASE_PRIVATE_KEY", wrong_private.decode())
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", wrong_public.decode())
    refs: list[str] = []
    monkeypatch.setattr(
        bridge, "load_private_key_from_secret_reference",
        lambda ref: refs.append(ref) or supervisor["private_key"],
    )
    board_before = supervisor["status_path"].read_bytes()
    activity_before = (
        supervisor["activity_path"].read_bytes() if supervisor["activity_path"].exists() else None
    )

    assert main(args) == 1
    assert bridge._VERIFICATION_MATERIAL_UNAVAILABLE in capsys.readouterr().err
    assert refs == [supervisor["trusted"]["settings"]["secret_reference"]]
    assert supervisor["trusted"]["opened"] == []
    assert not output.exists() and not supervisor["state_dir"].exists()
    assert supervisor["status_path"].read_bytes() == board_before
    assert (
        supervisor["activity_path"].read_bytes() if supervisor["activity_path"].exists() else None
    ) == activity_before


def test_v15_cli_source_refusal_stops_evidence_reads_and_ignores_git_replace(
    supervisor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    """Source mismatch stops before fetch/tree reads; local git replace cannot forge a go commit."""
    repo = supervisor["tmp_path"]
    trusted = supervisor["trusted"]
    output = tmp_path / "refused.json"

    # 1. Source SHA mismatch stops BEFORE _ensure_commit_present / _read_release_inputs.
    monkeypatch.setattr(
        bridge, "_ensure_commit_present",
        lambda *a, **kw: pytest.fail("must stop before fetching after source refusal"),
    )
    monkeypatch.setattr(
        bridge, "_read_release_inputs",
        lambda *a, **kw: pytest.fail("must stop before reading commit evidence after source refusal"),
    )
    assert main(cli_issue_args(supervisor, output, dispatch_ref_sha="f" * 40)) == 1
    assert "not the commit example/odayplus holds" in capsys.readouterr().err
    assert trusted["opened"] == trusted["keys"] == [] and not output.exists()

    # 2. Local git replace swapping a no-go commit for a forged go commit is ignored.
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    monkeypatch.undo()
    # Re-pin trusted environment after undo.
    monkeypatch.setenv("PANTHEON_STATUS_ROOT", str(repo))
    for _env_name in ("ORCH_STATUS_ROOT", "ORCH_CONFIG_PATH", "PANTHEON_CONFIG_PATH"):
        monkeypatch.delenv(_env_name, raising=False)
    monkeypatch.setattr(bridge, "_remote_ref_lines", lambda r, u, p: [f"{nogo_sha}\trefs/heads/dev"])
    monkeypatch.setattr(issuer_module, "LeaseStateStore", lambda uri, *, require_existing=False: LeaseStateStore(supervisor["state_dir"]))
    monkeypatch.setattr(issuer_module, "ROOT", repo)
    monkeypatch.setattr(supervisor_module, "sync_status_pipeline", lambda config: True)
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", (
        supervisor["public_key"].public_bytes(
            encoding=__import__("cryptography.hazmat.primitives.serialization", fromlist=["Encoding"]).Encoding.PEM,
            format=__import__("cryptography.hazmat.primitives.serialization", fromlist=["PublicFormat"]).PublicFormat.SubjectPublicKeyInfo,
        ).decode()
    ))

    go_sha = supervisor["evidence_sha"]
    nogo_reg = json.loads((repo / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json").read_text(encoding="utf-8"))
    nogo_reg["release"]["decision"] = "no-go"
    (repo / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json").write_text(json.dumps(nogo_reg), encoding="utf-8")
    git("add", "docs/evidence/gates/RELEASE_GATE_REGISTRY.json")
    git("commit", "-m", "no-go evidence")
    nogo_sha = git("rev-parse", "HEAD")
    git("replace", nogo_sha, go_sha)
    try:
        assert main(cli_issue_args(supervisor, output, dispatch_ref_sha=nogo_sha)) == 1
        assert not output.exists()
        assert not supervisor["state_dir"].exists() or list(supervisor["state_dir"].glob("*.json")) == []
    finally:
        git("replace", "-d", nogo_sha)
