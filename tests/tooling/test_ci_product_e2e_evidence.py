"""CI must retain fresh evidence, including failures, without relabeling old runs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from delivery_toolchain.e2e import collect_ci_product_e2e_evidence as collector
from delivery_toolchain.e2e.generate_product_e2e_receipt import generate_receipt
from delivery_toolchain.e2e.product_e2e_receipt import (
    CANONICAL_SPEC_INVENTORY,
    E2E_SCENARIOS,
    EXPECTED_PLAYWRIGHT_TEST_COUNT,
    PRODUCT_ENVIRONMENT,
    PRODUCT_RUNNER_STAGES,
    PYTEST_NODE_IDS,
    RAW_PLAYWRIGHT_PATH,
    RAW_PYTEST_PATH,
    RECEIPT_PATH,
    SCHEMA_VERSION,
    canonical_json_bytes,
    parse_pytest_payload,
    seal_normalized,
    sha256_bytes,
    validate_raw_artifact,
    validate_receipt_packet,
)
from delivery_toolchain.e2e.record_playwright_results import (
    build_artifact,
)
from delivery_toolchain.e2e.record_playwright_results import (
    main as record_playwright_main,
)
from tests.e2e.test_acceptance_coverage import _valid_native_verification

ROOT = Path(__file__).resolve().parents[2]
SOURCE = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}


def write_raw(root: Path, *, failed: bool = False) -> tuple[Path, dict]:
    payload = {
        "suites": [
            {
                "file": "example.spec.ts",
                "specs": [
                    {
                        "title": "retained failure" if failed else "passing result",
                        "file": "example.spec.ts",
                        "tests": [
                            {
                                "projectName": "chromium",
                                "expectedStatus": "passed",
                                "status": "unexpected" if failed else "expected",
                                "results": [
                                    {
                                        "status": "failed" if failed else "passed",
                                        "retry": 0,
                                        "duration": 12,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
        "stats": {
            "expected": 0 if failed else 1,
            "unexpected": 1 if failed else 0,
            "skipped": 0,
            "flaky": 0,
        },
    }
    artifact = build_artifact(
        payload,
        source_sha=SOURCE["commit_sha"],
        tree_sha=SOURCE["tree_sha"],
        command="playwright test",
        version="test",
        started_at="2026-10-11T00:00:00Z",
        ended_at="2026-10-11T00:00:01Z",
        exit_code=1 if failed else 0,
        environment={"project": "chromium", "workers": "1", "retries": "0"},
    )
    path = root / RAW_PLAYWRIGHT_PATH
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(artifact))
    return path, artifact


@pytest.mark.parametrize("mismatched", ["commit_sha", "tree_sha"])
def test_other_source_or_tree_is_not_exported(tmp_path, monkeypatch, mismatched):
    path, artifact = write_raw(tmp_path)
    artifact["source"][mismatched] = "c" * 40
    seal_normalized(artifact, "normalized_artifact_sha256")
    path.write_text(json.dumps(artifact))
    monkeypatch.setattr(collector, "source_identity", lambda _: SOURCE)
    output = tmp_path / "archive"
    packet = collector.collect_evidence(tmp_path, output, expect_complete=True)
    assert not (output / path.name).exists()
    assert packet["files"] == []
    assert packet["validation_errors"]
    assert any(x["reason"] == "not this checkout's source/tree" for x in packet["omitted"])


def test_failed_current_run_is_retained_byte_for_byte_as_diagnostics(tmp_path, monkeypatch):
    path, _ = write_raw(tmp_path, failed=True)
    before = path.read_bytes()
    monkeypatch.setattr(collector, "source_identity", lambda _: SOURCE)
    output = tmp_path / "archive"
    packet = collector.collect_evidence(tmp_path, output)
    assert (output / path.name).read_bytes() == before
    assert packet["files"][0]["sha256"] == sha256_bytes(before)
    assert packet["files"][0]["validation_errors"] == []
    assert packet["expected_complete_passing_packet"] is False
    assert packet["full_product_acceptance_claimed"] is False
    assert json.loads((output / path.name).read_text())["run"]["exit_code"] == 1


def test_resealed_payload_tampering_cannot_make_successful_collection(tmp_path, monkeypatch):
    path, artifact = write_raw(tmp_path)
    artifact["payload"]["stats"]["expected"] = 100
    seal_normalized(artifact, "normalized_artifact_sha256")
    path.write_text(json.dumps(artifact))
    monkeypatch.setattr(collector, "source_identity", lambda _: SOURCE)
    packet = collector.collect_evidence(tmp_path, tmp_path / "archive", expect_complete=True)
    assert any("payload hash mismatch" in x for x in packet["validation_errors"])
    assert packet["files"][0]["validation_errors"]
    assert packet["production_admission_claimed"] is False


def test_malformed_current_receipt_seal_is_retained_and_rejected(tmp_path, monkeypatch):
    path = tmp_path / RECEIPT_PATH
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "tested_source": SOURCE,
                "status": "passed",
                "exit_code": 0,
                "validation_errors": [],
                "normalized_receipt_sha256": "wrong",
            }
        )
    )
    monkeypatch.setattr(collector, "source_identity", lambda _: SOURCE)
    packet = collector.collect_evidence(tmp_path, tmp_path / "archive", expect_complete=True)
    assert any("receipt normalized hash mismatch" in x for x in packet["validation_errors"])


def test_complete_collection_still_requires_canonical_packet_validation(tmp_path, monkeypatch):
    # The checked-in packet is a historical fixture, not live acceptance proof.
    source = json.loads((ROOT / RECEIPT_PATH).read_text())["tested_source"]
    for relative in [RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, RECEIPT_PATH]:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
    monkeypatch.setattr(collector, "source_identity", lambda _: source)

    def refused(root, *, require_completion, packet_dir):
        assert root == tmp_path and require_completion
        assert packet_dir == tmp_path / "archive"
        return ["canonical generation proof refused"]

    monkeypatch.setattr(collector, "validate_receipt_packet", refused)
    packet = collector.collect_evidence(tmp_path, tmp_path / "archive", expect_complete=True)
    assert len(packet["files"]) == 3
    assert "canonical generation proof refused" in packet["validation_errors"]


def test_existing_output_is_not_reused(tmp_path):
    output = tmp_path / "archive"
    output.mkdir()
    old = output / "stale-receipt.json"
    old.write_text("old")
    with pytest.raises(ValueError, match="must be empty"):
        collector.collect_evidence(tmp_path, output)
    assert old.read_text() == "old"


def _with_attachments(path, artifact, attachments):
    result = artifact["payload"]["suites"][0]["specs"][0]["tests"][0]["results"][0]
    result["attachments"] = attachments
    artifact["payload_sha256"] = sha256_bytes(canonical_json_bytes(artifact["payload"]))
    seal_normalized(artifact, "normalized_artifact_sha256")
    path.write_text(json.dumps(artifact))


def test_first_failure_trace_is_copied_but_unreferenced_old_trace_is_not(tmp_path, monkeypatch):
    path, artifact = write_raw(tmp_path, failed=True)
    trace = tmp_path / "test-results" / "first-failure" / "trace.zip"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(b"explicit synthetic trace bytes")
    stale = tmp_path / "test-results" / "stale.zip"
    stale.write_bytes(b"old run")
    _with_attachments(path, artifact, [{"name": "trace", "contentType": "application/zip", "path": str(trace)}])
    monkeypatch.setattr(collector, "source_identity", lambda _: SOURCE)
    output = tmp_path / "archive"
    packet = collector.collect_evidence(tmp_path, output)
    assert len(packet["diagnostics"]) == 1
    evidence = packet["diagnostics"][0]
    assert (output / evidence["archive_path"]).read_bytes() == trace.read_bytes()
    assert evidence["sha256"] == sha256_bytes(trace.read_bytes())
    assert evidence["referencing_artifact_sha256"] == sha256_bytes(path.read_bytes())
    assert evidence["diagnostic_only"] is True
    assert not (output / "test-results" / "stale.zip").exists()
    assert packet["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize("kind", ["outside", "symlink", "missing", "parent_symlink"])
def test_attachment_paths_cannot_export_unrelated_files(tmp_path, monkeypatch, kind):
    path, artifact = write_raw(tmp_path, failed=True)
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("must never be exported")
    results = tmp_path / "test-results"
    results.mkdir()
    attachment = unrelated
    if kind == "symlink":
        attachment = results / "trace.zip"
        attachment.symlink_to(unrelated)
    elif kind == "missing":
        attachment = results / "missing.zip"
    elif kind == "parent_symlink":
        (results / "linked").symlink_to(tmp_path, target_is_directory=True)
        attachment = results / "linked" / "unrelated.txt"
    _with_attachments(path, artifact, [{"name": "trace", "path": str(attachment)}])
    monkeypatch.setattr(collector, "source_identity", lambda _: SOURCE)
    output = tmp_path / "archive"
    packet = collector.collect_evidence(tmp_path, output)
    assert not packet["diagnostics"]
    assert len(packet["diagnostics_omitted"]) == 1
    assert not (output / "test-results").exists()


def test_stale_source_cannot_export_even_a_real_attachment(tmp_path, monkeypatch):
    path, artifact = write_raw(tmp_path, failed=True)
    trace = tmp_path / "test-results" / "trace.zip"
    trace.parent.mkdir()
    trace.write_bytes(b"old evidence")
    _with_attachments(path, artifact, [{"name": "trace", "path": str(trace)}])
    monkeypatch.setattr(collector, "source_identity", lambda _: {**SOURCE, "commit_sha": "c" * 40})
    output = tmp_path / "archive"
    packet = collector.collect_evidence(tmp_path, output)
    assert not packet["files"] and not packet["diagnostics"]
    assert not (output / "test-results").exists()


def test_real_checkout_does_not_relabel_committed_historical_packet(tmp_path):
    # Isolate the checkout being tested: ROOT may legitimately contain fresh
    # outputs after the real producer has run, rather than historical inputs.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Evidence test",
            "-c",
            "user.email=evidence@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "isolated evidence checkout",
        ],
        cwd=checkout,
        check=True,
    )
    for relative in [RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, RECEIPT_PATH]:
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
    packet = collector.collect_evidence(checkout, tmp_path / "archive")
    assert packet["files"] == []
    assert len(packet["omitted"]) == 3
    assert all(x["reason"] == "not this checkout's source/tree" for x in packet["omitted"])


def _init_same_source_packet_repo(base: Path) -> tuple[Path, dict[str, str]]:
    repo = base / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Evidence test",
            "-c",
            "user.email=evidence@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "isolated evidence checkout",
        ],
        cwd=repo,
        check=True,
    )
    source = {
        "commit_sha": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip(),
        "tree_sha": subprocess.check_output(
            ["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True
        ).strip(),
    }
    specs_by_file: dict[str, list[str]] = {
        spec_file: [] for spec_file in CANONICAL_SPEC_INVENTORY
    }
    for scenario in E2E_SCENARIOS:
        if scenario.is_manual:
            continue
        for ref in scenario.automation_refs:
            if ".spec.ts::" not in ref:
                continue
            spec_file, title = ref.split("::", 1)
            if title not in specs_by_file[spec_file]:
                specs_by_file[spec_file].append(title)
    for spec_file, titles in specs_by_file.items():
        if not titles:
            titles.append(f"canonical pass for {spec_file}")
    seeded = sum(len(titles) for titles in specs_by_file.values())
    first_file = CANONICAL_SPEC_INVENTORY[0]
    for index in range(EXPECTED_PLAYWRIGHT_TEST_COUNT - seeded):
        specs_by_file[first_file].append(f"synthetic pass {index}")

    pw_payload: dict = {
        "suites": [
            {
                "file": spec_file,
                "specs": [
                    {
                        "file": spec_file,
                        "title": title,
                        "tests": [
                            {
                                "status": "expected",
                                "expectedStatus": "passed",
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "passed",
                                        "duration": 1,
                                        "retry": 0,
                                    }
                                ],
                            }
                        ],
                    }
                    for title in titles
                ],
                "suites": [],
            }
            for spec_file, titles in specs_by_file.items()
        ],
        "stats": {
            "expected": EXPECTED_PLAYWRIGHT_TEST_COUNT,
            "skipped": 0,
            "unexpected": 0,
            "flaky": 0,
        },
    }
    pw_artifact = build_artifact(
        pw_payload,
        source_sha=source["commit_sha"],
        tree_sha=source["tree_sha"],
        command="playwright test",
        version="1.61.1",
        started_at="2026-10-11T00:00:00Z",
        ended_at="2026-10-11T00:00:01Z",
        exit_code=0,
        environment={"project": "chromium", "workers": "1", "retries": "0"},
    )
    pw_target = repo / RAW_PLAYWRIGHT_PATH
    pw_target.parent.mkdir(parents=True, exist_ok=True)
    pw_target.write_text(
        json.dumps(pw_artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    py_payload: dict = {
        "requested_node_ids": list(PYTEST_NODE_IDS),
        "phase_reports": {
            nodeid: [
                {"phase": phase, "outcome": "passed", "duration_seconds": 0.001}
                for phase in ("setup", "call", "teardown")
            ]
            for nodeid in PYTEST_NODE_IDS
        },
        "collection_errors": [],
        "runner_start_source": source,
    }
    py_results, py_counts, py_errors = parse_pytest_payload(
        py_payload, expected_source=source
    )
    py_artifact: dict = {
        "schema_version": SCHEMA_VERSION,
        "runner": "pytest",
        "source": source,
        "run": {
            "command": "pytest",
            "version": "test",
            "started_at": "2026-10-11T00:00:00Z",
            "ended_at": "2026-10-11T00:00:01Z",
            "exit_code": 0,
            "environment": {"python": "3.12"},
        },
        "payload": py_payload,
        "payload_sha256": sha256_bytes(canonical_json_bytes(py_payload)),
        "counts": py_counts,
        "results": py_results,
        "integrity_errors": py_errors,
    }
    seal_normalized(py_artifact, "normalized_artifact_sha256")
    py_target = repo / RAW_PYTEST_PATH
    py_target.write_text(
        json.dumps(py_artifact, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    generate_receipt(repo)
    assert validate_receipt_packet(repo, allow_worktree_evidence=True) == []
    return repo, source


def _complete_the_packet(repo: Path, run_id: str = "run-1", **changes) -> None:
    """Seal the packet again the way the last step of ``run_product_e2e.sh`` does."""
    playwright, python = (json.loads((repo / path).read_text()) for path in (RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH))
    playwright["native_verification"] = _valid_native_verification(run_id=run_id, source=playwright["source"])
    python.update(run_id=run_id, environment=PRODUCT_ENVIRONMENT)
    python["run"].update(started_at="2026-10-11T00:00:02Z", ended_at="2026-10-11T00:00:03Z")
    for path, artifact in ((RAW_PLAYWRIGHT_PATH, playwright), (RAW_PYTEST_PATH, python)):
        (repo / path).write_text(json.dumps(seal_normalized(artifact, "normalized_artifact_sha256")))
    (repo / RECEIPT_PATH).unlink()
    generate_receipt(repo, runner_completion={
        "run_id": run_id, "started_at": "2026-10-10T23:59:59Z", "environment": PRODUCT_ENVIRONMENT,
        "stage_exit_codes": dict.fromkeys(PRODUCT_RUNNER_STAGES, 0), "runner_exit_code": 0, "cleanup_exit_code": 0,
        **changes,
    })


@pytest.mark.parametrize("completed", [False, True])
def test_a_successful_collection_needs_the_receipt_of_a_finished_run(
    tmp_path: Path, monkeypatch, capsys, completed: bool
) -> None:
    """A diagnosis put in place of the receipt is green in every other respect."""
    repo, _source = _init_same_source_packet_repo(tmp_path)
    if completed:
        _complete_the_packet(repo)
    assert ("runner_completion" in json.loads((repo / RECEIPT_PATH).read_text())) is completed
    assert validate_receipt_packet(repo, allow_worktree_evidence=True) == []  # how history is read
    monkeypatch.setattr(collector, "ROOT", repo)
    for arguments, code in (([], 0), (["--expect-complete"], int(not completed))):
        output = tmp_path / f"archive{len(arguments)}"
        monkeypatch.setattr(collector.sys, "argv", ["collect", "--output", str(output), *arguments])
        assert collector.main() == code
        manifest = json.loads((output / "collection.json").read_text())
        assert len(manifest["files"]) == 3 and manifest["omitted"] == []
        assert manifest["validation_errors"] == ([] if code == 0 else [
            "receipt runner_completion is missing or malformed: the product runner did not finish"])
    capsys.readouterr()


def test_a_successful_collection_refuses_an_invalid_completion(tmp_path: Path) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    _complete_the_packet(repo, cleanup_exit_code=9)
    manifest = collector.collect_evidence(repo, tmp_path / "archive", expect_complete=True)
    assert any("cleanup_exit_code is 9, expected 0" in error for error in manifest["validation_errors"])


@pytest.mark.parametrize("expect_complete", [False, True])
@pytest.mark.parametrize(("archived", "published_after", "expected"), [
    ("whole", 3, None),
    ("unfinished", 3, "cleanup_exit_code is 9, expected 0"),
    ("whole", 1, "is not the native_verification run_id"),
    ("whole", 2, "is not the native_verification run_id"),
])
def test_a_successful_collection_judges_only_what_it_archived(
    tmp_path: Path, monkeypatch, archived: str, published_after: int, expected: str | None, expect_complete: bool
) -> None:
    """Another run of the same commit publishes after the Nth file has been copied."""
    repo, _source = _init_same_source_packet_repo(tmp_path)
    names = (RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, RECEIPT_PATH)
    _complete_the_packet(repo, "run-2", cleanup_exit_code=0 if archived == "unfinished" else 9)
    if published_after < 3:  # either run alone would pass; only the mixture is wrong
        _complete_the_packet(repo, "run-2")
    later = {name: (repo / name).read_bytes() for name in names}
    _complete_the_packet(repo, "run-1", cleanup_exit_code=9 if archived == "unfinished" else 0)
    first = {name: (repo / name).read_bytes() for name in names}
    copied: list[str] = []
    write = Path.write_bytes

    def copy_then_publish(path: Path, data: bytes) -> int:
        written = write(path, data)
        if path.parent.name == "archive":
            copied.append(path.name)
            if len(copied) == published_after:
                for name, raw in later.items():
                    write(repo / name, raw)
        return written

    monkeypatch.setattr(Path, "write_bytes", copy_then_publish)
    manifest = collector.collect_evidence(repo, tmp_path / "archive", expect_complete=expect_complete)
    assert len(manifest["files"]) == len(copied) == 3
    for index, name in enumerate(names):
        kept = (tmp_path / "archive" / Path(name).name).read_bytes()
        assert kept == (first if index < published_after else later)[name]
        assert manifest["files"][index]["sha256"] == sha256_bytes(kept)
    errors = "; ".join(manifest["validation_errors"])
    if expect_complete and expected:
        assert expected in errors
    else:
        assert errors == ""  # a collection for diagnosis compares no files with each other


def _another_run(repo: Path, state: str) -> None:
    """What the next run of the same checkout has done to it by the time ``state`` names."""
    receipt = repo / RECEIPT_PATH
    receipt.unlink()  # the first thing it does
    if state == "stopped before its rename":
        for path in (RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH):
            (repo / path).write_text("results of the next run")
        receipt.with_name(f".{receipt.name}.run-2").write_text("not published yet")
    elif state == "after another commit":
        (repo / "product.txt").write_text("changed")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "add", "product.txt"], cwd=repo, check=True)
        subprocess.run([*git, "commit", "-qm", "later"], cwd=repo, check=True)


@pytest.mark.parametrize("cleanup_exit_code", [0, 9])
@pytest.mark.parametrize("state", ["receipt withdrawn", "stopped before its rename", "after another commit"])
def test_the_verdict_on_an_archive_does_not_depend_on_what_the_checkout_does_next(
    tmp_path: Path, monkeypatch, state: str, cleanup_exit_code: int
) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    _complete_the_packet(repo, cleanup_exit_code=cleanup_exit_code)
    quiet = collector.collect_evidence(repo, tmp_path / "quiet", expect_complete=True)
    assert (quiet["validation_errors"] == []) is (cleanup_exit_code == 0)

    write = Path.write_bytes

    def copy_then_run(path: Path, data: bytes) -> int:
        written = write(path, data)
        if path == tmp_path / "archive" / Path(RECEIPT_PATH).name:
            _another_run(repo, state)
        return written

    monkeypatch.setattr(Path, "write_bytes", copy_then_run)
    manifest = collector.collect_evidence(repo, tmp_path / "archive", expect_complete=True)
    for key in ("files", "omitted", "validation_errors", "checkout_source"):
        assert manifest[key] == quiet[key], key
    for _again in range(2):
        assert (validate_receipt_packet(repo, require_completion=True, packet_dir=tmp_path / "archive") == []) is (
            cleanup_exit_code == 0)


def test_the_files_of_a_checkout_are_still_judged_with_its_working_tree(tmp_path: Path) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    _complete_the_packet(repo)
    assert validate_receipt_packet(repo, allow_worktree_evidence=True) == []
    assert "evidence validation requires a clean working tree" in validate_receipt_packet(repo)
    (repo / RECEIPT_PATH).with_name("not-evidence").touch()
    assert any("working tree contains non-evidence changes" in error
        for error in validate_receipt_packet(repo, allow_worktree_evidence=True))


@pytest.mark.parametrize("expect_complete", [False, True])
@pytest.mark.parametrize("lost", [RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, RECEIPT_PATH])
def test_a_file_that_disappears_while_it_is_collected_is_named_in_the_manifest(
    tmp_path: Path, monkeypatch, capsys, lost: str, expect_complete: bool
) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    _complete_the_packet(repo)
    read = Path.read_bytes

    def withdraw_then_read(path: Path) -> bytes:
        if path == repo / lost:
            path.unlink()  # it was there when the collector looked
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", withdraw_then_read)
    monkeypatch.setattr(collector, "ROOT", repo)
    output = tmp_path / "archive"
    monkeypatch.setattr(collector.sys, "argv",
        ["collect", "--output", str(output), *["--expect-complete"] * expect_complete])
    assert collector.main() == int(expect_complete)
    capsys.readouterr()
    manifest = json.loads((output / "collection.json").read_text())
    reason = "output cannot be read: No such file or directory"
    assert manifest["omitted"] == [{"path": lost, "reason": reason}]
    assert manifest["validation_errors"] == [f"{lost}: {reason}"] * expect_complete
    kept = {RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, RECEIPT_PATH} - {lost}
    assert {item["path"] for item in manifest["files"]} == kept
    assert {path.name for path in output.iterdir()} == {Path(path).name for path in kept} | {"collection.json"}


@pytest.mark.parametrize("expect_complete", [False, True])
def test_collector_normal_same_source_packet_writes_manifest(
    tmp_path: Path, monkeypatch, expect_complete: bool
) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    if expect_complete:
        _complete_the_packet(repo)
    output = tmp_path / "archive"
    manifest = collector.collect_evidence(repo, output, expect_complete=expect_complete)
    assert (output / "collection.json").is_file()
    assert len(manifest["files"]) == 3
    assert manifest["omitted"] == []
    assert manifest["expected_complete_passing_packet"] is expect_complete
    assert manifest["validation_errors"] == []

    cli_output = tmp_path / "cli-archive"
    argv = ["collect_ci_product_e2e_evidence.py", "--output", str(cli_output)]
    if expect_complete:
        argv.append("--expect-complete")
    monkeypatch.setattr(collector, "ROOT", repo)
    monkeypatch.setattr(collector.sys, "argv", argv)
    assert collector.main() == 0
    cli_manifest = json.loads((cli_output / "collection.json").read_text(encoding="utf-8"))
    assert cli_manifest["validation_errors"] == []


@pytest.mark.parametrize("expect_complete", [False, True])
def test_collector_rejects_receipt_numeric_overflow_with_manifest(
    tmp_path: Path, monkeypatch, expect_complete: bool
) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    receipt_path = repo / RECEIPT_PATH
    text = receipt_path.read_text(encoding="utf-8")
    mutated = text.replace(
        '"status": "passed",',
        '"status": "passed",\n  "numeric_overflow": 1e400,',
        1,
    )
    assert mutated != text
    receipt_path.write_text(mutated, encoding="utf-8")

    output = tmp_path / "archive"
    manifest = collector.collect_evidence(repo, output, expect_complete=expect_complete)
    assert (output / "collection.json").is_file()
    saved = json.loads((output / "collection.json").read_text(encoding="utf-8"))
    assert saved == manifest
    assert not any(item["path"] == RECEIPT_PATH for item in manifest["files"])
    assert any(
        item["path"] == RECEIPT_PATH and "outside the finite range" in item["reason"]
        for item in manifest["omitted"]
    )
    assert len(manifest["validation_errors"]) == 1
    assert RECEIPT_PATH in manifest["validation_errors"][0]
    assert "outside the finite range" in manifest["validation_errors"][0]

    cli_output = tmp_path / "cli-archive"
    argv = ["collect_ci_product_e2e_evidence.py", "--output", str(cli_output)]
    if expect_complete:
        argv.append("--expect-complete")
    monkeypatch.setattr(collector, "ROOT", repo)
    monkeypatch.setattr(collector.sys, "argv", argv)
    assert collector.main() == (1 if expect_complete else 0)
    cli_manifest = json.loads((cli_output / "collection.json").read_text(encoding="utf-8"))
    assert cli_manifest["validation_errors"] == manifest["validation_errors"]


@pytest.mark.parametrize("expect_complete", [False, True])
def test_collector_rejects_raw_duplicate_errors_key_and_skips_attachments(
    tmp_path: Path, monkeypatch, expect_complete: bool
) -> None:
    trace_rel = Path("test-results") / "trace.zip"
    repo, _source = _init_same_source_packet_repo(tmp_path)
    trace = repo / trace_rel
    trace.parent.mkdir(parents=True)
    trace.write_bytes(b"must not be exported from invalid raw artifact")

    # Create an attachment inside test-results/ and reference it from the raw artifact
    # before injecting the duplicate errors key; collector must neither archive the
    # malformed raw file nor export its attachment.
    pw_path = repo / RAW_PLAYWRIGHT_PATH
    pw_artifact = json.loads(pw_path.read_text(encoding="utf-8"))
    pw_artifact["payload"]["suites"][0]["specs"][0]["tests"][0]["results"][0][
        "attachments"
    ] = [{"name": "trace", "contentType": "application/zip", "path": str(trace)}]
    pw_artifact["payload_sha256"] = sha256_bytes(
        canonical_json_bytes(pw_artifact["payload"])
    )
    seal_normalized(pw_artifact, "normalized_artifact_sha256")
    text = json.dumps(pw_artifact, ensure_ascii=False, indent=2) + "\n"
    mutated = text.replace(
        '"stats": {',
        '"errors": [{"message": "teardown boom"}], "errors": [],\n    "stats": {',
        1,
    )
    assert mutated != text
    pw_path.write_text(mutated, encoding="utf-8")

    output = tmp_path / "archive"
    manifest = collector.collect_evidence(repo, output, expect_complete=expect_complete)
    assert (output / "collection.json").is_file()
    assert not any(item["path"] == RAW_PLAYWRIGHT_PATH for item in manifest["files"])
    assert not (output / "test-results").exists()
    assert manifest["diagnostics"] == []
    assert any(
        item["path"] == RAW_PLAYWRIGHT_PATH and "duplicate JSON key 'errors'" in item["reason"]
        for item in manifest["omitted"]
    )
    assert len(manifest["validation_errors"]) == 1
    assert RAW_PLAYWRIGHT_PATH in manifest["validation_errors"][0]
    assert "duplicate JSON key 'errors'" in manifest["validation_errors"][0]

    cli_output = tmp_path / "cli-archive"
    argv = ["collect_ci_product_e2e_evidence.py", "--output", str(cli_output)]
    if expect_complete:
        argv.append("--expect-complete")
    monkeypatch.setattr(collector, "ROOT", repo)
    monkeypatch.setattr(collector.sys, "argv", argv)
    assert collector.main() == (1 if expect_complete else 0)
    cli_manifest = json.loads((cli_output / "collection.json").read_text(encoding="utf-8"))
    assert cli_manifest["validation_errors"] == manifest["validation_errors"]


@pytest.mark.parametrize(
    "raw_bytes,expected_fragment",
    [
        (b"\xff\xfe", "can't decode byte"),
        (b'{"schema_version": "2.0.0", "bad": NaN}', "non-standard JSON constant NaN"),
        (b'{"schema_version": "2.0.0", "bad": Infinity}', "non-standard JSON constant Infinity"),
        (b"{broken json", "malformed JSON:"),
    ],
)
@pytest.mark.parametrize("expect_complete", [False, True])
def test_collector_rejects_strict_json_violations_in_receipt(
    tmp_path: Path, raw_bytes: bytes, expected_fragment: str, expect_complete: bool
) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    (repo / RECEIPT_PATH).write_bytes(raw_bytes)
    output = tmp_path / "archive"
    manifest = collector.collect_evidence(repo, output, expect_complete=expect_complete)
    assert (output / "collection.json").is_file()
    assert not any(item["path"] == RECEIPT_PATH for item in manifest["files"])
    assert any(
        item["path"] == RECEIPT_PATH and expected_fragment in item["reason"]
        for item in manifest["omitted"]
    )
    assert any(
        RECEIPT_PATH in err and expected_fragment in err
        for err in manifest["validation_errors"]
    )


@pytest.mark.parametrize("expect_complete", [False, True])
@pytest.mark.parametrize("mutation", ["retry-bool", "retry-float", "count-bool", "count-float", "exit-bool", "exit-float", "validation-missing", "validation-type", "aggregate-count-float"])
def test_review_matrix_resealed_json_types_rejected_everywhere(tmp_path: Path, mutation: str, expect_complete: bool) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    if mutation.startswith(("retry-", "count-")):
        path = repo / RAW_PLAYWRIGHT_PATH
        raw = json.loads(path.read_text())
        if mutation.startswith("retry-"):
            raw["results"][0]["attempts"][0]["retry"] = False if mutation.endswith("bool") else 0.0
        else:
            raw["counts"]["failed"] = False if mutation.endswith("bool") else 0.0
        seal_normalized(raw, "normalized_artifact_sha256")
        path.write_text(json.dumps(raw))
        raw_errors = validate_raw_artifact(raw, "playwright", require_success=False)
        (repo / RECEIPT_PATH).unlink()
        generate_receipt(repo)
    else:
        raw_errors = None
        path = repo / RECEIPT_PATH
        receipt = json.loads(path.read_text())
        if mutation.startswith("exit-"):
            receipt["exit_code"] = False if mutation.endswith("bool") else 0.0
        elif mutation == "validation-missing":
            receipt.pop("validation_errors")
        elif mutation == "validation-type":
            receipt["validation_errors"] = {}
        else:
            receipt["aggregate_counts"]["non_passing"] = 0.0
        seal_normalized(receipt, "normalized_receipt_sha256")
        path.write_text(json.dumps(receipt))
    packet_errors = validate_receipt_packet(repo, allow_worktree_evidence=True)
    manifest = collector.collect_evidence(repo, tmp_path / "archive", expect_complete=expect_complete)
    assert json.loads((tmp_path / "archive" / "collection.json").read_text()) == manifest
    if raw_errors is not None:
        assert raw_errors, mutation
    assert packet_errors, mutation
    assert manifest["validation_errors"], mutation


@pytest.mark.parametrize("expect_complete", [False, True])
@pytest.mark.parametrize("mutation", ["long-line", "surrogate", "nul-attachment"])
def test_review_matrix_malformed_diagnostics_always_leave_manifest(tmp_path: Path, mutation: str, expect_complete: bool) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    path = repo / RAW_PLAYWRIGHT_PATH
    raw = json.loads(path.read_text())
    if mutation == "surrogate":
        # Deliberately unsealable input, as received by the collector.
        raw["run"]["exit_code"] = "\ud800"
    else:
        attempt = raw["payload"]["suites"][0]["specs"][0]["tests"][0]["results"][0]
        if mutation == "long-line":
            test = raw["payload"]["suites"][0]["specs"][0]["tests"][0]
            test["status"] = "unexpected"
            attempt["status"] = "failed"
            raw["payload"]["stats"]["expected"] -= 1
            raw["payload"]["stats"]["unexpected"] += 1
            attempt.update(error={"message": "boom", "stack": "boom\n    at /repo/tests/e2e/example.spec.ts:" + "9" * 4500 + ":1"})
        else:
            attempt["attachments"] = [{"name": "trace", "path": "test-results/\x00trace.zip"}]
        raw["payload_sha256"] = sha256_bytes(canonical_json_bytes(raw["payload"]))
        seal_normalized(raw, "normalized_artifact_sha256")
    path.write_text(json.dumps(raw), encoding="utf-8")
    manifest = collector.collect_evidence(repo, tmp_path / "archive", expect_complete=expect_complete)
    saved = json.loads((tmp_path / "archive" / "collection.json").read_text(encoding="utf-8"))
    assert saved == manifest
    assert manifest["validation_errors"] or manifest["diagnostics_omitted"]
    assert not manifest["diagnostics"]
    assert not (tmp_path / "archive" / "test-results").exists()


def test_collector_rejects_boolean_exit_code_in_receipt(tmp_path: Path) -> None:
    repo, source = _init_same_source_packet_repo(tmp_path)
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "tested_source": source,
        "status": "passed",
        "exit_code": False,
        "validation_errors": [],
    }
    seal_normalized(receipt, "normalized_receipt_sha256")
    (repo / RECEIPT_PATH).write_text(json.dumps(receipt), encoding="utf-8")
    manifest = collector.collect_evidence(repo, tmp_path / "archive", expect_complete=True)
    assert any("receipt does not record a passing aggregate execution" in e for e in manifest["validation_errors"])


@pytest.mark.parametrize("expect_complete", [False, True])
def test_collector_cli_exit_code_and_manifest_on_invalid_input(
    tmp_path: Path, monkeypatch, expect_complete: bool
) -> None:
    repo, _source = _init_same_source_packet_repo(tmp_path)
    pw_path = repo / RAW_PLAYWRIGHT_PATH
    text = pw_path.read_text(encoding="utf-8")
    pw_path.write_text(
        text.replace(
            '"stats": {',
            '"errors": [{"message": "teardown boom"}], "errors": [],\n    "stats": {',
            1,
        ),
        encoding="utf-8",
    )
    output = tmp_path / "cli-archive"
    argv = ["collect_ci_product_e2e_evidence.py", "--output", str(output)]
    if expect_complete:
        argv.append("--expect-complete")
    monkeypatch.setattr(collector, "ROOT", repo)
    monkeypatch.setattr(collector.sys, "argv", argv)
    rc = collector.main()
    assert rc == (1 if expect_complete else 0)
    manifest = json.loads((output / "collection.json").read_text(encoding="utf-8"))
    assert any(
        RAW_PLAYWRIGHT_PATH in err and "duplicate JSON key 'errors'" in err
        for err in manifest["validation_errors"]
    )


@pytest.mark.parametrize("expect_complete", [False, True])
def test_collector_rejects_stripped_full_report_with_native_stats_and_missing_errors(
    tmp_path: Path, monkeypatch, expect_complete: bool
) -> None:
    repo, source = _init_same_source_packet_repo(tmp_path)
    pw_path = repo / RAW_PLAYWRIGHT_PATH
    raw = json.loads(pw_path.read_text(encoding="utf-8"))
    raw["payload"]["stats"]["startTime"] = "2026-10-15T13:12:38.582Z"
    raw["payload"].pop("errors", None)
    raw["payload_sha256"] = sha256_bytes(canonical_json_bytes(raw["payload"]))
    # Intentionally resealed with empty integrity_errors to prove collector catches it.
    raw["integrity_errors"] = []
    seal_normalized(raw, "normalized_artifact_sha256")
    pw_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    output = tmp_path / "archive"
    manifest = collector.collect_evidence(repo, output, expect_complete=expect_complete)
    assert json.loads((output / "collection.json").read_text(encoding="utf-8")) == manifest
    assert any(
        "integrity_errors do not exactly match parsed payload" in err
        for err in manifest["validation_errors"]
    )

    cli_output = tmp_path / "cli-archive"
    argv = ["collect_ci_product_e2e_evidence.py", "--output", str(cli_output)]
    if expect_complete:
        argv.append("--expect-complete")
    monkeypatch.setattr(collector, "ROOT", repo)
    monkeypatch.setattr(collector.sys, "argv", argv)
    assert collector.main() == (1 if expect_complete else 0)
    assert json.loads((cli_output / "collection.json").read_text(encoding="utf-8"))[
        "validation_errors"
    ] == manifest["validation_errors"]


@pytest.mark.parametrize("expect_complete", [False, True])
def test_collector_retains_sanitized_native_handoff_failure_receipt(
    tmp_path: Path, monkeypatch, expect_complete: bool
) -> None:
    repo, source = _init_same_source_packet_repo(tmp_path)
    pw_path = repo / RAW_PLAYWRIGHT_PATH
    pw_payload = json.loads(pw_path.read_text(encoding="utf-8"))["payload"]
    payload_file = tmp_path / "payload.json"
    native_file = tmp_path / "native.json"
    payload_file.write_text(json.dumps(pw_payload), encoding="utf-8")
    native_file.write_text(
        json.dumps(
            {
                "run_id": "run-surrogate",
                "source": source,
                "native_exit_code": 1,
                "browser_returncode": 0,
                "worker_errors": [
                    {
                        "kind": "worker_exception",
                        "stage": "stage-\ud800",
                        "detail": "private-secret",
                    }
                ],
                "failure": "native-\ud800-failure",
            },
            ensure_ascii=True,
        ),
        encoding="utf-8",
    )
    rc = record_playwright_main(
        [
            "--payload",
            str(payload_file),
            "--output",
            str(pw_path),
            "--source-sha",
            source["commit_sha"],
            "--tree-sha",
            source["tree_sha"],
            "--command",
            "playwright test",
            "--version",
            "1.61.1",
            "--started-at",
            "2026-10-11T00:00:00Z",
            "--ended-at",
            "2026-10-11T00:00:01Z",
            "--exit-code",
            "0",
            "--project",
            "chromium",
        ],
        environ={
            "ODP_E2E_RUN_ID": "run-surrogate",
            "ODP_E2E_NATIVE_VERIFICATION_FILE": str(native_file),
        },
    )
    assert rc == 1
    before = pw_path.read_bytes()

    output = tmp_path / "archive"
    manifest = collector.collect_evidence(repo, output, expect_complete=expect_complete)
    assert json.loads((output / "collection.json").read_text(encoding="utf-8")) == manifest
    assert (output / pw_path.name).read_bytes() == before
    assert b"private-secret" not in before
    if expect_complete:
        assert any(
            "native_verification failed" in err for err in manifest["validation_errors"]
        )
    else:
        entry = next(f for f in manifest["files"] if f["path"] == RAW_PLAYWRIGHT_PATH)
        assert entry["validation_errors"] == []

    cli_output = tmp_path / "cli-archive"
    argv = ["collect_ci_product_e2e_evidence.py", "--output", str(cli_output)]
    if expect_complete:
        argv.append("--expect-complete")
    monkeypatch.setattr(collector, "ROOT", repo)
    monkeypatch.setattr(collector.sys, "argv", argv)
    assert collector.main() == (1 if expect_complete else 0)
