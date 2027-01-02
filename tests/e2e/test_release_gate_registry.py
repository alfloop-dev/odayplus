"""Fail-closed tests for the Gate 0-6 release gate registry and its validator.

Two things are pinned here. First, the committed registry is internally
consistent *and* still records NO-GO: no gate may be cleared while it has no
receipt bound to the release candidate SHA. Second, every fail-closed rule in
``delivery_toolchain/e2e/check_release_gate_registry.py`` actually rejects the mutation it
is supposed to reject -- a validator that silently accepts a missing owner, a
stale receipt, or an evidence-free "passed" gate is worse than no validator.

Mutation cases start from the committed registry and change exactly one thing,
so a rule that stops working shows up as a test failure rather than as a green
release.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "delivery_toolchain/e2e/check_release_gate_registry.py"
PRODUCT_GATE = ROOT / "delivery_toolchain/e2e/check_product_release_gate.py"
REGISTRY = ROOT / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json"
REGISTRY_README = ROOT / "docs/evidence/gates/README.md"

# Derived, not pinned: the release candidate is rebound whenever a new build
# produces a manifest, and a pinned literal here turns every rebind into a
# spurious suite failure that says nothing about the checker under test.
CANDIDATE_SHA = json.loads(REGISTRY.read_text(encoding="utf-8"))["release"]["candidate_sha"]
OTHER_SHA = "0123456789abcdef0123456789abcdef01234567"


def load_checker_module():
    spec = importlib.util.spec_from_file_location("check_release_gate_registry", CHECKER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_committed_registry() -> dict[str, Any]:
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


def blocked_registry_baseline() -> dict[str, Any]:
    """Return a normalized baseline registry where all gates are blocked with zero receipts.

    This preserves the committed candidate/manifest/evidence coordinates, but normalizes
    the test posture (no-go decision, no human_signoff, all 7 gates blocked with explicit
    test blockers, no deviations or justifications) so tests do not depend on the current
    transient posture of docs/evidence/gates/RELEASE_GATE_REGISTRY.json.
    """
    registry = copy.deepcopy(load_committed_registry())
    candidate_sha = registry.get("release", {}).get("candidate_sha", CANDIDATE_SHA)
    release = registry.get("release", {})
    release.update({
        "decision": "no-go",
        "decision_owner": release.get("decision_owner") or "Human/Ops",
        "decision_date": release.get("decision_date") or "2026-07-30",
        "decision_note": "Normalized test baseline with all gates blocked",
    })
    release.pop("human_signoff", None)

    for index, gate in enumerate(registry.get("gates", [])):
        gate.update({
            "status": "blocked",
            "status_date": gate.get("status_date") or "2026-08-26",
            "release_sha": candidate_sha,
            "receipts": [],
            "blockers": [f"test blocker for {gate.get('id', f'gate-{index}')}"],
        })
        gate.pop("justification", None)
        gate.pop("deviation", None)
    return registry


def staged_registry_fixture() -> dict[str, Any]:
    """Return a deepcopied registry with rollout §6.1 staged gate distribution.

    dev boundary: gate-0 (Code Gate), gate-1 (Contract Gate), gate-4 (Security and Privacy Gate)
    staging boundary: gate-2 (Data Gate)
    production boundary: gate-3 (Model and Solver Gate), gate-5 (E2E, Performance and UAT Gate), gate-6 (Ops, Release and Audit Gate)
    """
    registry = blocked_registry_baseline()
    for index in (0, 1, 4):
        registry["gates"][index].update({
            "stage": "candidate-built",
            "environment": "dev",
            "admission_target": "dev",
        })
    registry["gates"][2].update({
        "stage": "dev-verified",
        "environment": "dev",
        "admission_target": "staging",
    })
    for index in (3, 5, 6):
        registry["gates"][index].update({
            "stage": "staging-verified",
            "environment": "staging",
            "admission_target": "production",
        })
    registry["release"].update({
        "stage": "candidate-built",
        "environment": "dev",
        "admission_target": "dev",
    })
    return registry


def mutated(mutate, *, base: dict[str, Any] | None = None) -> dict[str, Any]:
    registry = copy.deepcopy(base if base is not None else blocked_registry_baseline())
    mutate(registry)
    return registry


def errors_for(registry: dict[str, Any]) -> list[str]:
    module = load_checker_module()
    return module.validate_registry(registry, ROOT)


def clear_gate(gate: dict[str, Any], *, artifact: str = "docs/evidence/gates/README.md") -> None:
    """Turn a gate into a fully attested passing gate."""
    gate["status"] = "passed"
    gate["blockers"] = []
    gate.pop("justification", None)
    gate.pop("deviation", None)
    release_sha = gate.get("release_sha") or CANDIDATE_SHA
    gate["receipts"] = [
        {
            "receipt_id": f"{gate['id']}-receipt-001",
            "release_sha": release_sha,
            "result": "pass",
            "recorded_at": "2026-07-30T12:00:00Z",
            "recorded_by": "Human/Ops",
            "artifact": artifact,
        }
    ]


def clear_all_gates(registry: dict[str, Any]) -> None:
    for gate in registry["gates"]:
        clear_gate(gate)


def run_checker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def run_product_gate(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(PRODUCT_GATE), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


# --- committed state -------------------------------------------------------


def test_committed_registry_is_internally_consistent() -> None:
    assert errors_for(load_committed_registry()) == []


def test_committed_registry_declares_gate_0_through_gate_6() -> None:
    registry = load_committed_registry()
    ids = [gate["id"] for gate in registry["gates"]]

    assert ids == [f"gate-{index}" for index in range(7)]


def test_every_gate_records_status_owner_reviewer_date_evidence_and_release_sha() -> None:
    registry = load_committed_registry()
    module = load_checker_module()

    for gate in registry["gates"]:
        assert gate["status"] in module.ALLOWED_STATUSES
        assert gate["owner"].strip()
        assert gate["reviewer"].strip()
        assert gate["reviewer"] != gate["owner"]
        assert module.is_valid_date(gate["status_date"])
        assert gate["evidence"], f"{gate['id']} must cite evidence"
        assert gate["release_sha"] == registry["release"]["candidate_sha"]


def test_committed_registry_matches_recorded_decision_and_gates() -> None:
    registry = load_committed_registry()
    module = load_checker_module()

    assert registry["release"]["decision"] in module.ALLOWED_DECISIONS
    for gate in registry["gates"]:
        if module.is_cleared(gate):
            if gate["status"] in ("passed", "passed-with-deviation"):
                assert gate["receipts"], f"{gate['id']} is attested and must carry receipts"
            assert not gate["blockers"], f"{gate['id']} is cleared and must not carry blockers"
        else:
            assert gate["blockers"], f"{gate['id']} is open and must name what blocks it"


def test_blocked_baseline_records_no_go_with_zero_receipts() -> None:
    registry = blocked_registry_baseline()
    module = load_checker_module()

    assert registry["release"]["decision"] == "no-go"
    assert module.blocking_gates(registry) == [f"gate-{index}" for index in range(7)]
    for gate in registry["gates"]:
        assert gate["receipts"] == []
        assert gate["blockers"]


def test_committed_registry_is_bound_to_an_exact_release_sha() -> None:
    module = load_checker_module()
    candidate_sha = load_committed_registry()["release"]["candidate_sha"]

    assert module.SHA_PATTERN.fullmatch(candidate_sha)


# --- release decision consistency -----------------------------------------


def test_go_decision_without_cleared_gates_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["release"]["decision"] = "go"
        registry["release"]["human_signoff"] = {"approver": "Human/Ops", "date": "2026-07-30"}

    assert any("not cleared" in error for error in errors_for(mutated(mutate)))


def test_go_decision_requires_human_signoff() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        clear_all_gates(registry)
        registry["release"]["decision"] = "go"
        registry["release"].pop("human_signoff", None)

    errors = errors_for(mutated(mutate))

    assert any("human_signoff" in error for error in errors)


def test_fully_attested_go_registry_is_accepted() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        clear_all_gates(registry)
        registry["release"]["decision"] = "go"
        registry["release"]["human_signoff"] = {"approver": "Human/Ops", "date": "2026-07-30"}

    assert errors_for(mutated(mutate)) == []


def test_staging_and_prod_gates_do_not_block_dev_go_decision() -> None:
    """Staged admission: blocked staging/prod gates do not backward-block dev boundary."""
    registry = staged_registry_fixture()
    # Clear only dev boundary gates (e.g. gate-0, gate-1, gate-4)
    for index in (0, 1, 4):
        clear_gate(registry["gates"][index])
    # Staging and production boundary gates remain blocked with valid blockers
    registry["release"]["stage"] = "candidate-built"
    registry["release"]["environment"] = "dev"
    registry["release"]["admission_target"] = "dev"
    registry["release"]["decision"] = "go"
    registry["release"]["human_signoff"] = {"approver": "Human/Ops", "date": "2026-07-30"}

    assert errors_for(registry) == []


def test_dev_go_decision_requires_dev_boundary_gates_cleared() -> None:
    """Dev admission fails closed if a dev boundary gate is open."""
    registry = staged_registry_fixture()
    for index in (0, 4):
        clear_gate(registry["gates"][index])
    # gate-1 is explicitly kept blocked
    registry["gates"][1]["status"] = "blocked"
    registry["gates"][1]["blockers"] = ["contract compatibility open"]
    registry["gates"][1]["receipts"] = []
    registry["release"]["stage"] = "candidate-built"
    registry["release"]["environment"] = "dev"
    registry["release"]["admission_target"] = "dev"
    registry["release"]["decision"] = "go"
    registry["release"]["human_signoff"] = {"approver": "Human/Ops", "date": "2026-07-30"}

    errors = errors_for(registry)
    assert any("gate-1" in error for error in errors)


def test_blocking_gates_filters_by_target() -> None:
    registry = staged_registry_fixture()
    module = load_checker_module()
    # Staged gates mapped per rollout plan §6.1
    assert module.blocking_gates(registry, target="dev") == ["gate-0", "gate-1", "gate-4"]
    assert module.blocking_gates(registry, target="staging") == ["gate-2"]
    assert module.blocking_gates(registry, target="production") == ["gate-3", "gate-5", "gate-6"]
    # Without target filter, all uncleared gates block
    assert module.blocking_gates(registry) == [f"gate-{i}" for i in range(7)]

    # If gate-2 is assigned to dev, target=dev includes gate-2
    registry["gates"][2].update({
        "stage": "candidate-built",
        "environment": "dev",
        "admission_target": "dev",
    })
    assert "gate-2" in module.blocking_gates(registry, target="dev")
    assert module.blocking_gates(registry, target="staging") == []


def test_go_decision_with_no_gates_bound_to_admission_target_is_rejected() -> None:
    """Fail-closed guard: GO decision is rejected if no gate is bound to release.admission_target."""
    def mutate(registry: dict[str, Any]) -> None:
        # All 7 gates are cleared and explicitly bound to dev
        clear_all_gates(registry)
        for gate in registry["gates"]:
            gate.update({
                "stage": "candidate-built",
                "environment": "dev",
                "admission_target": "dev",
            })
        # Release targets staging, but 0 gates are bound to staging
        registry["release"]["stage"] = "dev-verified"
        registry["release"]["environment"] = "dev"
        registry["release"]["admission_target"] = "staging"
        registry["release"]["decision"] = "go"
        registry["release"]["human_signoff"] = {"approver": "Human/Ops", "date": "2026-07-30"}

    module = load_checker_module()
    target_registry = mutated(mutate)
    errors = module.validate_registry(target_registry)
    assert any("no gate is bound to admission_target 'staging'" in error for error in errors)
    report = module.build_report(target_registry, errors)
    assert report["release_state"] == "NO-GO"


def test_blocked_gates_with_unmatched_target_fails_closed_under_require_go(tmp_path: Path) -> None:
    """When all gates are blocked and bound to dev, staging GO target fails closed and does not exit 0."""
    registry = blocked_registry_baseline()
    for gate in registry["gates"]:
        gate.update({
            "stage": "candidate-built",
            "environment": "dev",
            "admission_target": "dev",
        })
    registry["release"]["stage"] = "dev-verified"
    registry["release"]["environment"] = "dev"
    registry["release"]["admission_target"] = "staging"
    registry["release"]["decision"] = "go"
    registry["release"]["human_signoff"] = {"approver": "Human/Ops", "date": "2026-07-30"}

    module = load_checker_module()
    errors = module.validate_registry(registry)
    assert any("no gate is bound to admission_target 'staging'" in error for error in errors)
    report = module.build_report(registry, errors)
    assert report["release_state"] == "NO-GO"
    assert report["integrity_errors"] == errors

    reg_path = tmp_path / "reg.json"
    reg_path.write_text(json.dumps(registry), encoding="utf-8")
    result = run_checker("--registry", str(reg_path), "--require-go")
    assert result.returncode == 1
    assert "NO-GO" in result.stdout or "no gate is bound" in result.stdout


def test_unknown_decision_value_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["release"]["decision"] = "conditional-go"

    assert any("release.decision" in error for error in errors_for(mutated(mutate)))


# --- gate field integrity --------------------------------------------------


def test_missing_owner_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][0]["owner"] = ""

    assert any("gate-0.owner" in error for error in errors_for(mutated(mutate)))


def test_reviewer_equal_to_owner_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][2]["reviewer"] = registry["gates"][2]["owner"]

    assert any("gate-2.reviewer" in error for error in errors_for(mutated(mutate)))


def test_dropped_status_date_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        del registry["gates"][1]["status_date"]

    errors = errors_for(mutated(mutate))

    assert any("gate-1 missing required field: status_date" in error for error in errors)


def test_non_iso_status_date_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][1]["status_date"] = "30/07/2026"

    assert any("gate-1.status_date" in error for error in errors_for(mutated(mutate)))


def test_unknown_gate_status_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][3]["status"] = "probably-fine"

    assert any("gate-3.status" in error for error in errors_for(mutated(mutate)))


def test_short_or_uppercase_release_sha_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["release"]["candidate_sha"] = CANDIDATE_SHA[:7]

    assert any("candidate_sha" in error for error in errors_for(mutated(mutate)))

    def mutate_case(registry: dict[str, Any]) -> None:
        registry["release"]["candidate_sha"] = CANDIDATE_SHA.upper()

    assert any("candidate_sha" in error for error in errors_for(mutated(mutate_case)))


def test_gate_pinned_to_a_different_sha_than_the_candidate_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][4]["release_sha"] = OTHER_SHA

    errors = errors_for(mutated(mutate))

    assert any("does not match the release candidate" in error for error in errors)


def test_wrong_gate_count_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"] = registry["gates"][:6]

    assert any("exactly 7 gates" in error for error in errors_for(mutated(mutate)))


def test_renumbered_gate_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][5]["id"] = "gate-7"

    errors = errors_for(mutated(mutate))

    assert any("gates[5].id must be 'gate-5'" in error for error in errors)


def test_open_gate_without_blockers_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][0]["blockers"] = []

    errors = errors_for(mutated(mutate))

    assert any("must name at least one blocker" in error for error in errors)


def test_empty_required_checks_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][6]["required_checks"] = []

    assert any("required_checks" in error for error in errors_for(mutated(mutate)))


# --- evidence and receipt integrity ---------------------------------------


def test_evidence_pointing_at_a_missing_path_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        registry["gates"][0]["evidence"].append(
            {
                "kind": "doc",
                "ref": "docs/evidence/gates/DOES_NOT_EXIST.md",
                "description": "imaginary evidence",
            }
        )

    errors = errors_for(mutated(mutate))

    assert any("references a path that does not exist" in error for error in errors)


def test_passed_gate_without_evidence_or_receipt_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        gate = registry["gates"][0]
        gate["status"] = "passed"
        gate["blockers"] = []
        gate["evidence"] = []
        gate["receipts"] = []

    errors = errors_for(mutated(mutate))

    assert any("requires at least one evidence entry" in error for error in errors)
    assert any("no passing receipt bound to release SHA" in error for error in errors)


def test_passed_gate_with_a_stale_receipt_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        gate = registry["gates"][1]
        clear_gate(gate)
        gate["receipts"][0]["release_sha"] = OTHER_SHA

    errors = errors_for(mutated(mutate))

    assert any("is stale: bound to" in error for error in errors)
    assert any("no passing receipt bound to release SHA" in error for error in errors)


def test_passed_gate_whose_receipt_artifact_is_missing_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        clear_gate(registry["gates"][2], artifact="docs/evidence/gates/no-such-receipt.json")

    errors = errors_for(mutated(mutate))

    assert any("artifact does not exist" in error for error in errors)


def test_passed_gate_with_a_failing_receipt_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        gate = registry["gates"][3]
        clear_gate(gate)
        gate["receipts"][0]["result"] = "fail"

    errors = errors_for(mutated(mutate))

    assert any("carries a failing receipt" in error for error in errors)


def test_receipt_missing_recorded_by_or_timestamp_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        gate = registry["gates"][4]
        clear_gate(gate)
        gate["receipts"][0]["recorded_by"] = ""
        gate["receipts"][0]["recorded_at"] = "yesterday"

    errors = errors_for(mutated(mutate))

    assert any("recorded_by" in error for error in errors)
    assert any("recorded_at" in error for error in errors)


def test_passed_gate_still_carrying_blockers_is_rejected() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        gate = registry["gates"][5]
        clear_gate(gate)
        gate["blockers"] = ["live staging proof still missing"]

    errors = errors_for(mutated(mutate))

    assert any("must not carry open blockers" in error for error in errors)


def test_not_applicable_gate_requires_a_justification() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        gate = registry["gates"][3]
        gate["status"] = "not-applicable"
        gate["blockers"] = []
        gate.pop("justification", None)

    errors = errors_for(mutated(mutate))

    assert any("requires a non-empty justification" in error for error in errors)


def test_not_applicable_gate_with_justification_allows_empty_receipts() -> None:
    """NA is a valid cleared state when justified, without an attestation receipt."""
    registry = blocked_registry_baseline()
    gate = registry["gates"][3]
    gate["status"] = "not-applicable"
    gate["blockers"] = []
    gate["receipts"] = []
    gate["justification"] = "Not applicable to this release boundary"

    assert errors_for(registry) == []


def test_passed_with_deviation_requires_an_approved_deviation() -> None:
    def mutate(registry: dict[str, Any]) -> None:
        gate = registry["gates"][6]
        clear_gate(gate)
        gate["status"] = "passed-with-deviation"
        gate.pop("deviation", None)

    errors = errors_for(mutated(mutate))

    assert any("requires a deviation object" in error for error in errors)

    def mutate_partial(registry: dict[str, Any]) -> None:
        gate = registry["gates"][6]
        clear_gate(gate)
        gate["status"] = "passed-with-deviation"
        gate["deviation"] = {"description": "watch window shortened", "approver": "Human/Ops"}
        gate["deviation"].pop("review_by", None)

    errors = errors_for(mutated(mutate_partial))

    assert any("deviation missing required field: review_by" in error for error in errors)


# --- loader and CLI --------------------------------------------------------


def test_missing_registry_file_fails_closed(tmp_path: Path) -> None:
    module = load_checker_module()
    missing = tmp_path / "RELEASE_GATE_REGISTRY.json"

    assert module.main(["--registry", str(missing)]) == 1


def test_malformed_registry_json_fails_closed(tmp_path: Path) -> None:
    module = load_checker_module()
    broken = tmp_path / "RELEASE_GATE_REGISTRY.json"
    broken.write_text("{ not json", encoding="utf-8")

    assert module.main(["--registry", str(broken)]) == 1


def test_registry_that_is_a_json_list_fails_closed(tmp_path: Path) -> None:
    module = load_checker_module()
    wrong_shape = tmp_path / "RELEASE_GATE_REGISTRY.json"
    wrong_shape.write_text("[]", encoding="utf-8")

    assert module.main(["--registry", str(wrong_shape)]) == 1


def test_cli_accepts_the_committed_registry() -> None:
    result = run_checker()
    assert result.returncode == 0, result.stdout + result.stderr

    report = json.loads(run_checker("--json").stdout)
    assert report["release_state"] in ("GO", "NO-GO")
    assert f"RELEASE STATE: {report['release_state']}" in result.stdout


def test_cli_require_go_rejects_synthetic_blocked_registry(tmp_path: Path) -> None:
    reg_path = tmp_path / "blocked.json"
    reg_path.write_text(json.dumps(blocked_registry_baseline()), encoding="utf-8")
    result = run_checker("--registry", str(reg_path), "--require-go")

    assert result.returncode == 1
    assert "NO-GO" in result.stdout


def test_cli_require_go_matches_committed_registry_posture() -> None:
    committed = load_committed_registry()
    module = load_checker_module()
    target = committed.get("release", {}).get("admission_target")
    is_go = (
        committed.get("release", {}).get("decision") == "go"
        and not module.blocking_gates(committed, target=target)
        and not module.validate_registry(committed)
    )
    result = run_checker("--require-go")
    if is_go:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "RELEASE STATE: GO" in result.stdout
    else:
        assert result.returncode == 1
        assert "NO-GO" in result.stdout


def test_cli_expected_sha_mismatch_fails_closed() -> None:
    result = run_checker("--expected-sha", OTHER_SHA)

    assert result.returncode == 1
    assert "not an ancestor" in result.stdout or "--expected-sha" in result.stdout


def test_cli_expected_sha_ancestry_evidence_only_descendant_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_checker_module()
    candidate_sha = load_committed_registry()["release"]["candidate_sha"]
    expected_sha = OTHER_SHA

    def mock_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "log" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="docs/evidence/gates/RELEASE_GATE_REGISTRY.json\n"
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(subprocess, "run", mock_run)
    errors = module.check_candidate_ancestry(candidate_sha, expected_sha, ROOT)

    assert errors == []


def test_cli_expected_sha_ancestry_non_evidence_descendant_fails_closed(
    tmp_path: Path,
) -> None:
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "docs" / "evidence").mkdir(parents=True)
    (repo / "docs" / "evidence" / "init.md").write_text("init\n", encoding="utf-8")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    (repo / "src").mkdir(parents=True)
    (repo / "src" / "feature.py").write_text("print('new feature')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "intervening non-evidence product change")
    head_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, head_sha, repo)

    assert any("intervening commits touch non-evidence paths" in err for err in errors)
    assert any("src/feature.py" in err for err in errors)


def test_cli_expected_sha_ancestry_merge_commit_product_change_fails_closed(
    tmp_path: Path,
) -> None:
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "docs" / "evidence").mkdir(parents=True)
    (repo / "docs" / "evidence" / "init.md").write_text("init\n")
    (repo / "app.py").write_text("print('v1')\n")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    run_git("checkout", "-b", "branch-a")
    (repo / "docs" / "evidence" / "a.md").write_text("evidence a\n")
    run_git("add", ".")
    run_git("commit", "-m", "branch-a commit")

    run_git("checkout", "master")
    (repo / "docs" / "evidence" / "b.md").write_text("evidence b\n")
    run_git("add", ".")
    run_git("commit", "-m", "branch-b commit")

    run_git("merge", "branch-a", "--no-ff", "-m", "merge commit")
    (repo / "app.py").write_text("print('v2')\n")
    run_git("add", "app.py")
    run_git("commit", "--amend", "--no-edit")
    merge_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, merge_sha, repo)
    assert any("intervening commits touch non-evidence paths" in err for err in errors)
    assert any("app.py" in err for err in errors)


def test_cli_expected_sha_ancestry_stale_second_parent_evidence_merge_passes(
    tmp_path: Path,
) -> None:
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "base.txt").write_text("base\n")
    run_git("add", ".")
    run_git("commit", "-m", "base commit")

    run_git("checkout", "-b", "stale-task-branch")
    (repo / "docs" / "evidence" / "completion" / "ODP-OC-R4-006").mkdir(parents=True)
    (repo / "docs" / "evidence" / "completion" / "ODP-OC-R4-006" / "receipt.json").write_text(
        '{"status": "ok"}\n'
    )
    run_git("add", ".")
    run_git("commit", "-m", "add evidence on task branch")

    run_git("checkout", "master")
    (repo / "apps" / "api").mkdir(parents=True)
    (repo / "apps" / "api" / "server.py").write_text("print('api')\n")
    run_git("add", ".")
    run_git("commit", "-m", "candidate product change")
    candidate_sha = run_git("rev-parse", "HEAD")

    run_git("merge", "stale-task-branch", "--no-ff", "-m", "merge evidence task branch")
    merge_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, merge_sha, repo)
    assert errors == []


def test_is_evidence_path_accepts_generated_boundary_inventory() -> None:
    """Regression: docs/audits/code-boundary-inventory.csv is evidence-only."""
    module = load_checker_module()
    assert module.is_evidence_path("docs/audits/code-boundary-inventory.csv")
    # Sibling audit files must be rejected — the exception is scoped to inventory only
    assert not module.is_evidence_path("docs/audits/some-other-audit.json")
    assert not module.is_evidence_path("docs/audits/security-scan.csv")
    # Product paths must still be rejected
    assert not module.is_evidence_path("apps/api/server.py")
    assert not module.is_evidence_path("src/feature.py")
    # Build paths must still be rejected
    assert not module.is_evidence_path("Makefile")
    assert not module.is_evidence_path("Dockerfile")
    assert not module.is_evidence_path("delivery_toolchain/release/release_manifest.py")


def test_is_evidence_path_exempts_only_the_supervisor_control_plane() -> None:
    """Control-plane merges must not void a candidate; release tooling must."""
    module = load_checker_module()
    for path in (
        ".orchestrator/supervisor.py",
        ".orchestrator/dispatch_engine.py",
        ".orchestrator/task-briefs/ODP-X.md",
        "scripts/ai_status.py",
        "scripts/test_ai_status.py",
        "scripts/ai-status.sh",
        "scripts/orchestrator/rollout_supervisor_runtime.py",
    ):
        assert module.is_evidence_path(path), path
    # What the Runtime Release jobs read from the dispatch ref, or ship.
    for path in (
        ".github/workflows/deploy-dev.yml",
        ".github/actions/setup/action.yml",
        "delivery_toolchain/e2e/check_release_gate_registry.py",
        "delivery_toolchain/release/check_runtime_admission.py",
        "product_ops/deployment/staging_lifecycle.py",
        "infra/terraform/modules/ephemeral_staging/main.tf",
        "pyproject.toml",
        "uv.lock",
        "scripts/ops/grant_dev_operations_manager.cjs",
        "scripts/ai_status_helper.py",
        "apps/api/oday_api/main.py",
    ):
        assert not module.is_evidence_path(path), path


@pytest.mark.parametrize(
    "destination",
    [".orchestrator/gate.py", "scripts/orchestrator/gate.py", "docs/evidence/gate.py"],
)
def test_candidate_ancestry_refuses_refused_path_renamed_under_exemption(
    tmp_path: Path, destination: str
) -> None:
    """Moving a refused file under an exempt prefix still touches its source."""
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    source = "delivery_toolchain/release/gate.py"
    (repo / source).parent.mkdir(parents=True)
    (repo / source).write_text("def gate():\n    return 'refuse'\n" * 8, encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    (repo / destination).parent.mkdir(parents=True, exist_ok=True)
    run_git("mv", source, destination)
    run_git("commit", "-m", "move the gate")
    head_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, head_sha, repo)

    assert any(source in err for err in errors), errors


@pytest.mark.parametrize(
    "detour",
    [".orchestrator/gate.py", "scripts/orchestrator/gate.py", "docs/evidence/gate.py"],
)
def test_candidate_ancestry_refuses_rename_out_and_back(
    tmp_path: Path, detour: str
) -> None:
    """A refused file moved out under an exempt prefix and back leaves an empty
    net diff, but the intervening first-parent commits still touched it."""
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    source = "delivery_toolchain/release/gate.py"
    (repo / source).parent.mkdir(parents=True)
    (repo / source).write_text("def gate():\n    return 'refuse'\n" * 8, encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    (repo / detour).parent.mkdir(parents=True, exist_ok=True)
    run_git("mv", source, detour)
    run_git("commit", "-m", "move the gate out")
    run_git("mv", detour, source)
    run_git("commit", "-m", "move the gate back")
    head_sha = run_git("rev-parse", "HEAD")

    assert run_git("diff", "--name-only", candidate_sha, head_sha) == ""

    errors = module.check_candidate_ancestry(candidate_sha, head_sha, repo)

    assert any("intervening commits touch non-evidence paths" in err for err in errors), errors
    assert any(source in err for err in errors), errors


def test_candidate_ancestry_passes_rename_within_evidence(tmp_path: Path) -> None:
    """Disabling rename detection must not refuse a move between evidence paths."""
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (repo / "docs" / "evidence").mkdir(parents=True)
    (repo / "docs" / "evidence" / "receipt.md").write_text("receipt\n" * 8, encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    (repo / "docs" / "release").mkdir(parents=True)
    run_git("mv", "docs/evidence/receipt.md", "docs/release/receipt.md")
    run_git("commit", "-m", "move the receipt")
    head_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, head_sha, repo)

    assert errors == []


def test_cli_expected_sha_ancestry_inventory_only_merge_descendant_passes(
    tmp_path: Path,
) -> None:
    """Regression ODP-RUNTIME-RELEASE-ANCESTRY-INVENTORY-002: a rollout PR whose
    merge commit brings in only docs/audits/code-boundary-inventory.csv from a
    task branch, with the candidate as first parent, must pass the ancestry check."""
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "initial")

    # Create the release candidate on master
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    # Inventory-only branch from the pre-candidate base
    run_git("checkout", "-b", "inventory-branch", "HEAD~1")
    (repo / "docs" / "audits").mkdir(parents=True)
    (repo / "docs" / "audits" / "code-boundary-inventory.csv").write_text(
        "path,boundary\napp.py,product\n", encoding="utf-8"
    )
    run_git("add", ".")
    run_git("commit", "-m", "regenerate boundary inventory")

    # Merge inventory branch into candidate (candidate is first parent)
    run_git("checkout", "master")
    run_git("merge", "inventory-branch", "--no-ff", "-m", "merge inventory")
    merge_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, merge_sha, repo)
    assert errors == []


def test_cli_expected_sha_ancestry_inventory_plus_product_change_fails_closed(
    tmp_path: Path,
) -> None:
    """Inventory changes alone pass, but inventory + product changes still fail closed."""
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    # Both inventory and product change — must fail closed
    (repo / "docs" / "audits").mkdir(parents=True)
    (repo / "docs" / "audits" / "code-boundary-inventory.csv").write_text(
        "path,boundary\napp.py,product\n", encoding="utf-8"
    )
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "inventory + product change")
    head_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, head_sha, repo)
    assert any("intervening commits touch non-evidence paths" in err for err in errors)
    assert any("app.py" in err for err in errors)


def test_cli_expected_sha_ancestry_sibling_audit_file_rejected(
    tmp_path: Path,
) -> None:
    """Regression: only code-boundary-inventory.csv is accepted; sibling audit
    files under docs/audits/ must still fail closed."""
    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    # Intervening commit touches only a sibling audit file (not inventory)
    (repo / "docs" / "audits").mkdir(parents=True)
    (repo / "docs" / "audits" / "some-other-audit.json").write_text(
        '{"audit": "data"}\n', encoding="utf-8"
    )
    run_git("add", ".")
    run_git("commit", "-m", "add sibling audit file")
    head_sha = run_git("rev-parse", "HEAD")

    errors = module.check_candidate_ancestry(candidate_sha, head_sha, repo)
    assert any("intervening commits touch non-evidence paths" in err for err in errors)
    assert any("docs/audits/some-other-audit.json" in err for err in errors)


def test_check_candidate_ancestry_ignores_git_replace_and_never_mutates_process_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check_candidate_ancestry scopes --no-replace-objects to its own git subprocesses."""
    import os
    import threading

    module = load_checker_module()
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")

    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('candidate')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate_sha = run_git("rev-parse", "HEAD")

    (repo / "src" / "app.py").write_text("print('smuggled')\n", encoding="utf-8")
    (repo / "docs" / "evidence" / "gates").mkdir(parents=True)
    (repo / "docs" / "evidence" / "gates" / "e1.md").write_text("ev\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "smuggled change")
    drift_sha = run_git("rev-parse", "HEAD")

    run_git("checkout", "--detach", candidate_sha)
    (repo / "docs" / "evidence" / "gates").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "evidence" / "gates" / "e1.md").write_text("ev\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "forged clean evidence")
    clean_sha = run_git("rev-parse", "HEAD")

    # Rename non-evidence file under docs/evidence/ must also be rejected.
    run_git("checkout", "--detach", candidate_sha)
    (repo / "docs" / "evidence" / "gates").mkdir(parents=True, exist_ok=True)
    run_git("mv", "src/app.py", "docs/evidence/gates/moved.py")
    run_git("commit", "-m", "rename non-evidence into evidence")
    rename_sha = run_git("rev-parse", "HEAD")

    # Merge commit introducing non-evidence change on side branch must be rejected.
    run_git("checkout", "--detach", candidate_sha)
    (repo / "src" / "side.py").write_text("print('side')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "side branch code")
    side_sha = run_git("rev-parse", "HEAD")
    run_git("checkout", "--detach", clean_sha)
    run_git("merge", "--no-ff", "-m", "merge side code", side_sha)
    merge_sha = run_git("rev-parse", "HEAD")

    run_git("replace", drift_sha, clean_sha)
    monkeypatch.delenv("GIT_NO_REPLACE_OBJECTS", raising=False)
    sibling_env_values: list[str | None] = []
    results: dict[str, list[str]] = {}
    barrier = threading.Barrier(2, timeout=10)

    def run_ancestry() -> None:
        barrier.wait()
        results["drift"] = module.check_candidate_ancestry(candidate_sha, drift_sha, repo)
        results["clean"] = module.check_candidate_ancestry(candidate_sha, clean_sha, repo)
        results["rename"] = module.check_candidate_ancestry(candidate_sha, rename_sha, repo)
        results["merge"] = module.check_candidate_ancestry(candidate_sha, merge_sha, repo)

    def run_sibling_env_probe() -> None:
        barrier.wait()
        for _ in range(5):
            proc = subprocess.run(
                [sys.executable, "-c", "import os; print(os.environ.get('GIT_NO_REPLACE_OBJECTS', 'UNSET'))"],
                capture_output=True, text=True, check=True,
            )
            sibling_env_values.append(proc.stdout.strip())

    try:
        t1 = threading.Thread(target=run_ancestry)
        t2 = threading.Thread(target=run_sibling_env_probe)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)
        assert not t1.is_alive() and not t2.is_alive()
    finally:
        run_git("replace", "-d", drift_sha)

    assert "GIT_NO_REPLACE_OBJECTS" not in os.environ
    assert sibling_env_values == ["UNSET"] * 5
    assert results["clean"] == []
    assert any("src/app.py" in err for err in results["drift"]), results["drift"]
    assert any("src/app.py" in err for err in results["rename"]), results["rename"]
    assert any("src/side.py" in err for err in results["merge"]), results["merge"]


def test_cli_expected_sha_match_passes() -> None:
    result = run_checker("--expected-sha", CANDIDATE_SHA)

    assert result.returncode == 0, result.stdout + result.stderr


def test_product_gate_accepts_expected_sha() -> None:
    result = run_product_gate("--dev-merge", "--expected-sha", CANDIDATE_SHA)

    assert result.returncode == 0, result.stdout + result.stderr


def test_cli_json_report_matches_committed_registry() -> None:
    result = run_checker("--json")
    report = json.loads(result.stdout)
    committed = load_committed_registry()
    module = load_checker_module()
    target = committed.get("release", {}).get("admission_target")
    expected_cleared = [
        gate.get("id") for gate in committed.get("gates", []) if module.is_cleared(gate)
    ]
    expected_blocking = module.blocking_gates(committed, target=target)
    is_go = (
        committed.get("release", {}).get("decision") == "go"
        and len([g for g in committed.get("gates", []) if target is None or g.get("admission_target") == target]) > 0
        and not expected_blocking
        and not module.validate_registry(committed)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert report["candidate_sha"] == committed["release"]["candidate_sha"]
    assert report["cleared_gates"] == expected_cleared
    assert report["blocking_gates"] == expected_blocking
    assert report["integrity_errors"] == []
    assert report["release_state"] == ("GO" if is_go else "NO-GO")


def test_cli_json_report_filters_by_admission_target(tmp_path: Path) -> None:
    """CLI JSON report correctly scopes blocking gates to each staged admission target."""
    staged = staged_registry_fixture()

    # Dev target: gates 0, 1, 4
    staged["release"]["stage"] = "candidate-built"
    staged["release"]["environment"] = "dev"
    staged["release"]["admission_target"] = "dev"
    dev_path = tmp_path / "dev_reg.json"
    dev_path.write_text(json.dumps(staged), encoding="utf-8")
    dev_res = run_checker("--registry", str(dev_path), "--json")
    assert dev_res.returncode == 0, dev_res.stdout + dev_res.stderr
    dev_report = json.loads(dev_res.stdout)
    assert dev_report["integrity_errors"] == []
    assert dev_report["blocking_gates"] == ["gate-0", "gate-1", "gate-4"]

    # Staging target: gate 2
    staged["release"]["stage"] = "dev-verified"
    staged["release"]["environment"] = "dev"
    staged["release"]["admission_target"] = "staging"
    staging_path = tmp_path / "staging_reg.json"
    staging_path.write_text(json.dumps(staged), encoding="utf-8")
    staging_res = run_checker("--registry", str(staging_path), "--json")
    assert staging_res.returncode == 0, staging_res.stdout + staging_res.stderr
    staging_report = json.loads(staging_res.stdout)
    assert staging_report["integrity_errors"] == []
    assert staging_report["blocking_gates"] == ["gate-2"]

    # Production target: gates 3, 5, 6
    staged["release"]["stage"] = "staging-verified"
    staged["release"]["environment"] = "staging"
    staged["release"]["admission_target"] = "production"
    prod_path = tmp_path / "prod_reg.json"
    prod_path.write_text(json.dumps(staged), encoding="utf-8")
    prod_res = run_checker("--registry", str(prod_path), "--json")
    assert prod_res.returncode == 0, prod_res.stdout + prod_res.stderr
    prod_report = json.loads(prod_res.stdout)
    assert prod_report["integrity_errors"] == []
    assert prod_report["blocking_gates"] == ["gate-3", "gate-5", "gate-6"]


def test_cli_reports_integrity_errors_for_a_tampered_registry(tmp_path: Path) -> None:
    registry = mutated(lambda reg: reg["gates"][0].pop("owner"))
    tampered = tmp_path / "RELEASE_GATE_REGISTRY.json"
    tampered.write_text(json.dumps(registry), encoding="utf-8")

    result = run_checker("--registry", str(tampered))

    assert result.returncode == 1
    assert "gate-0 missing required field: owner" in result.stdout


# --- wiring ----------------------------------------------------------------


def test_registry_is_documented_and_wired_into_the_release_gate() -> None:
    readme = REGISTRY_README.read_text(encoding="utf-8")
    release_gate = (ROOT / "delivery_toolchain/e2e/check_product_release_gate.py").read_text(
        encoding="utf-8"
    )
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    for token in (
        "docs/evidence/gates/RELEASE_GATE_REGISTRY.json",
        "delivery_toolchain/e2e/check_release_gate_registry.py",
    ):
        assert token in readme
        assert token in release_gate

    assert "check_release_gate_registry.py" in makefile


def test_dev_merge_gate_accepts_valid_registry_and_require_go_checks_packet() -> None:
    dev_merge = run_product_gate("--dev-merge")
    assert dev_merge.returncode == 0, dev_merge.stdout + dev_merge.stderr
    assert "dev merge gate static checks passed" in dev_merge.stdout

    # Under --require-go, check_product_release_gate.py requires both a GO registry
    # and a complete acceptance receipt packet. It must fail closed if either is missing.
    production_release = run_product_gate("--require-go")
    committed = load_committed_registry()
    module = load_checker_module()
    target = committed.get("release", {}).get("admission_target")
    is_go = (
        committed.get("release", {}).get("decision") == "go"
        and not module.blocking_gates(committed, target=target)
        and not module.validate_registry(committed)
    )
    if not is_go:
        assert production_release.returncode == 1
        assert "NO-GO" in production_release.stdout or "product release gate failed" in production_release.stdout


def test_ci_and_promotion_workflows_use_separate_gate_modes() -> None:
    ci_workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    promotion_workflow = (ROOT / ".github/workflows/promote-dev-to-main.yml").read_text(
        encoding="utf-8"
    )
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    assert "run: make product-e2e-gate" in ci_workflow
    assert "run: make product-release-gate" not in ci_workflow
    assert 'EXPECTED_SHA="${{ github.event.workflow_run.head_sha }}"' in promotion_workflow
    assert "PROMOTION_SHA" in promotion_workflow
    assert "Promotion SHA drift detected" in promotion_workflow
    assert "github.event.workflow_run.head_sha" in promotion_workflow
    assert "check_product_release_gate.py --dev-merge" in makefile
    assert "check_product_release_gate.py --require-go" in makefile


def test_ci_is_not_a_deployment_authority() -> None:
    ci_workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    runtime_workflow_text = (ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")
    runtime_workflow = yaml.safe_load(runtime_workflow_text)
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    assert "run: make product-e2e-gate" in ci_workflow
    assert "run: make product-release-gate" not in ci_workflow
    triggers = runtime_workflow.get(True, runtime_workflow.get("on", {}))
    assert "workflow_dispatch" in triggers
    assert "push" not in triggers
    assert "Validate supervisor release admission" in runtime_workflow_text
    assert "check_runtime_admission.py" in runtime_workflow_text
    assert "check_product_release_gate.py --dev-merge" in makefile
    assert "check_product_release_gate.py --require-go" in makefile


def test_registry_does_not_report_archived_done_tasks_as_open() -> None:
    blockers = "\n".join(
        blocker
        for gate in load_committed_registry()["gates"]
        for blocker in gate.get("blockers", [])
    )
    for task_id in (
        "ODP-PLAN-SOLVER-RUNTIME-COMPAT-001",
        "ODP-PLAN-HEATZONE-OUTCOME-001",
        "ODP-PLAN-NETPLAN-ACCEPTANCE-001",
        "ODP-PLAN-OSS-LICENSE-GATE-001",
        "ODP-PLAN-DEFERRED-OSS-ADR-001",
        "ODP-PLAN-ACCEPTANCE-REAL-EXEC-001",
        "ODP-PLAN-CANONICAL-SHELL-LIVE-001",
    ):
        assert f"{task_id} is open" not in blockers
