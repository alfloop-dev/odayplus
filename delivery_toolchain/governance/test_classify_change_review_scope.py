from __future__ import annotations

import shlex

import pytest
import yaml

from delivery_toolchain.governance import classify_change_review_scope as scope

CI_JOBS = yaml.safe_load((scope.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
# `reuse_run` is set only for a dev push whose commit already passed these jobs.
NOT_REUSED = "needs.change-scope.outputs.reuse_run == ''"
PRODUCT_ONLY = f"${{{{ needs.change-scope.outputs.scope != 'development_tooling' && {NOT_REUSED} }}}}"


def orchestrator_shard_files(prefix: str) -> list[str]:
    """Paths under ``prefix`` that the always-running orchestrator shards select."""
    return sorted(
        argument
        for shard in CI_JOBS["orchestrator-shard"]["strategy"]["matrix"]["include"]
        for argument in shlex.split(shard["tests"])
        if argument.startswith(prefix)
    )


def repository_files(directory: str) -> list[str]:
    return sorted(
        path.relative_to(scope.ROOT).as_posix()
        for path in (scope.ROOT / directory).rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )


def manifest_fixture() -> dict:
    return {
        "development_tooling": {
            "include_prefixes": ["tools/"],
            "include_path_prefixes": ["scripts/tooling/"],
            "include_paths": ["config/tooling.json"],
        }
    }


def test_declared_tooling_paths_auto_qualify() -> None:
    result = scope.classify_paths(
        ["tools/check.py", "scripts/tooling/rollout.py", "config/tooling.json"],
        manifest_fixture(),
    )

    assert result["scope"] == "development_tooling"
    assert result["non_tooling_paths"] == []


def test_product_or_unknown_path_requires_product_review() -> None:
    result = scope.classify_paths(
        ["tools/check.py", "apps/api/main.py", "docs/product-contract.md"],
        manifest_fixture(),
    )

    assert result == {
        "scope": "product_or_mixed",
        "paths": ["apps/api/main.py", "docs/product-contract.md", "tools/check.py"],
        "non_tooling_paths": ["apps/api/main.py", "docs/product-contract.md"],
    }


def test_empty_change_is_not_automatically_approved() -> None:
    assert scope.classify_paths([], manifest_fixture())["scope"] == "product_or_mixed"


def test_supervisor_runtime_docs_and_ai_status_tests_are_tooling() -> None:
    manifest = scope.load_manifest()

    result = scope.classify_paths(
        [
            "docs/runbooks/supervisor-runtime-rollout.md",
            "scripts/test_ai_status.py",
        ],
        manifest,
    )

    assert result["scope"] == "development_tooling"
    assert result["non_tooling_paths"] == []


def test_canonical_ai_status_launcher_is_tooling() -> None:
    manifest = scope.load_manifest()

    result = scope.classify_paths(["scripts/ai-status.sh"], manifest)

    assert result["scope"] == "development_tooling"
    assert result["non_tooling_paths"] == []


def test_execution_control_evidence_and_orchestrator_are_tooling() -> None:
    manifest = scope.load_manifest()

    result = scope.classify_paths(
        [
            ".orchestrator/supervisor.py",
            "docs/evidence/execution-control/2026-08-27-supervisor-health.md",
            "docs/evidence/runtime/ODP-MAIN-CHECKOUT-RESYNC-001/evidence.md",
        ],
        manifest,
    )

    assert result["scope"] == "development_tooling"
    assert result["non_tooling_paths"] == []


def test_execution_control_evidence_with_product_path_requires_product_review() -> None:
    manifest = scope.load_manifest()

    result = scope.classify_paths(
        [
            ".orchestrator/supervisor.py",
            "docs/evidence/execution-control/2026-08-27-supervisor-health.md",
            "services/order-service/main.py",
        ],
        manifest,
    )

    assert result == {
        "scope": "product_or_mixed",
        "paths": [
            ".orchestrator/supervisor.py",
            "docs/evidence/execution-control/2026-08-27-supervisor-health.md",
            "services/order-service/main.py",
        ],
        "non_tooling_paths": ["services/order-service/main.py"],
    }


def test_review_gate_auto_approves_non_high_risk_dev_product_paths() -> None:
    manifest = scope.load_manifest()
    result = scope.classify_review_gate(
        [
            "apps/web/features/growth/GrowthWorkspace.tsx",
            "apps/web/src/lib/api/client.ts",
        ],
        manifest,
    )
    assert result["scope"] == "product_or_mixed"
    assert result["review_gate_mode"] == "ci_verified_dev"
    assert result["high_risk_paths"] == []


def test_review_gate_requires_reviewer_for_high_risk_trust_boundary_paths() -> None:
    manifest = scope.load_manifest()
    result = scope.classify_review_gate(
        [
            "apps/web/features/growth/GrowthWorkspace.tsx",
            "shared/auth/feature_flags.py",
            ".github/branch-protection/policy.json",
            "apps/api/oday_api/security/dependencies.py",
        ],
        manifest,
    )
    assert result["scope"] == "product_or_mixed"
    assert result["review_gate_mode"] == "high_risk_product"
    assert result["high_risk_paths"] == [
        ".github/branch-protection/policy.json",
        "apps/api/oday_api/security/dependencies.py",
        "shared/auth/feature_flags.py",
    ]


def test_review_gate_fails_closed_on_empty_or_missing_high_risk_rules() -> None:
    manifest = scope.load_manifest()
    assert scope.classify_review_gate([], manifest)["review_gate_mode"] == "high_risk_product"
    no_rules = scope.classify_review_gate(["apps/web/app/page.tsx"], manifest_fixture())
    assert no_rules["review_gate_mode"] == "high_risk_product"
    assert no_rules["high_risk_paths"] == ["apps/web/app/page.tsx"]


def test_e2e_tooling_paths_are_exactly_the_files_the_orchestrator_shards_run() -> None:
    """A tooling-only change skips every product lane, so only shard-owned files may qualify."""
    manifest = scope.load_manifest()
    shard_files = orchestrator_shard_files("tests/e2e/")
    assert CI_JOBS["orchestrator-shard"].get("if") == f"${{{{ {NOT_REUSED} }}}}"
    assert shard_files and len(shard_files) == len(set(shard_files))

    tooling = [
        path for path in repository_files("tests/e2e") if scope.is_development_tooling_path(path, manifest)
    ]

    assert tooling == shard_files
    assert scope.classify_paths(shard_files, manifest)["scope"] == "development_tooling"
    for path in shard_files:
        assert scope.classify_paths([path], manifest)["scope"] == "development_tooling"


@pytest.mark.parametrize(
    "paths",
    [
        pytest.param(["tests/e2e/_intakeScorePg.ts"], id="shared-helper"),
        pytest.param(["tests/e2e/operator-growth.spec.ts"], id="one-spec"),
        pytest.param(["tests/e2e/not-yet-written.spec.ts"], id="new-spec"),
        pytest.param(["tests/e2e/test_release_target.py"], id="product-lane-python"),
        pytest.param([".orchestrator/common.py", "tests/e2e/operator-growth.spec.ts"], id="spec-and-tooling"),
        pytest.param(
            ["tests/e2e/operator-growth.spec.ts", "tests/e2e/test_visual_audit_capture.py"],
            id="spec-and-shard-file",
        ),
    ],
)
def test_browser_test_changes_run_the_product_e2e_lanes(paths: list[str]) -> None:
    result = scope.classify_review_gate(paths, scope.load_manifest())

    assert result["scope"] == "product_or_mixed"
    # Not a tooling delivery any more, so `done_tooling` cannot close it unreviewed.
    assert result["review_gate_mode"] == "ci_verified_dev"
    for lane in ("product-e2e-acceptance", "product-e2e-supplemental", "product-lint-unit"):
        assert CI_JOBS[lane]["if"] == PRODUCT_ONLY
    assert "needs.change-scope.outputs.scope != 'development_tooling'" in CI_JOBS["product-e2e-gate"]["if"]


def test_security_tests_run_the_product_security_lane_that_owns_them() -> None:
    """Only `make security`, in a lane tooling scope skips, executes tests/security."""
    manifest = scope.load_manifest()
    assert orchestrator_shard_files("tests/security") == []
    assert CI_JOBS["product-security"]["if"] == PRODUCT_ONLY

    paths = repository_files("tests/security")

    assert "tests/security/test_rbac_abac.py" in paths
    for path in paths:
        assert scope.classify_paths([path], manifest)["scope"] == "product_or_mixed"
