from __future__ import annotations

from delivery_toolchain.governance import classify_change_review_scope as scope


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
