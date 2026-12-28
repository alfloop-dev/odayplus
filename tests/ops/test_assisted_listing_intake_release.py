"""Release harness tests for ODP-INTAKE-RELEASE-001.

Covers the fail-closed governance gates and the runtime drills the release
harness executes: config drift detection, feature-flag governance proofs,
production-surrogate rejection, migration reconciliation + scoped rollback,
shadow acceptance metrics, §5.2 kill-switch mechanism, §4 restore order,
canary ladder blocking, and the governed cutover gate.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from delivery_toolchain.release.assisted_listing_intake import drills
from delivery_toolchain.release.assisted_listing_intake.gates import (
    check_feature_flags,
    check_production_readiness,
)
from modules.listing.application.intake_release_governance import (
    INFRA_DIR,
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


def _uat_spec_entry(
    title: str,
    *,
    file: str | None = None,
    ok: Any = True,
    status: str = "expected",
    expected_status: str = "passed",
    result_status: str = "passed",
    retry: Any = 0,
    attempts: list[dict] | None = None,
    tests: list[dict] | None = None,
    project_name: str = "chromium",
) -> dict:
    if tests is None:
        raw_results = (
            attempts
            if attempts is not None
            else [{"status": result_status, "duration": 10, "retry": retry}]
        )
        tests = [
            {
                "status": status,
                "expectedStatus": expected_status,
                "projectName": project_name,
                "results": raw_results,
            }
        ]
    entry: dict = {"title": title, "ok": ok, "tests": tests}
    if file is not None:
        entry["file"] = file
    return entry


def _build_valid_uat_report(
    *,
    raw_file: str = "operator-assisted-listing-intake.spec.ts",
    include_optional: bool = False,
    nested: bool = False,
    inherit_file: bool = False,
    extra_suites: list[dict] | None = None,
) -> dict:
    _norm_spec, required_cases, optional_cases = drills._load_expected_uat_cases()
    case_ids = list(required_cases) + (list(optional_cases) if include_optional else [])
    specs = [
        _uat_spec_entry(
            cid.split("::", 1)[1],
            file=None if inherit_file else raw_file,
        )
        for cid in case_ids
    ]
    if nested:
        mid = len(specs) // 2
        suite: dict = {
            "title": raw_file,
            "file": raw_file,
            "specs": specs[:mid],
            "suites": [
                {
                    "title": "nested group",
                    "specs": specs[mid:],
                    "suites": [],
                }
            ],
        }
    else:
        suite = {
            "title": raw_file,
            "file": raw_file,
            "specs": specs,
            "suites": [],
        }
    suites = [suite] + (list(extra_suites) if extra_suites else [])
    expected_count = len(case_ids)
    for extra in extra_suites or []:
        def _count_tests(node: dict) -> int:
            total = sum(len(s.get("tests") or []) for s in (node.get("specs") or []))
            for child in node.get("suites") or []:
                total += _count_tests(child)
            return total

        expected_count += _count_tests(extra)
    return {
        "suites": suites,
        "stats": {
            "expected": expected_count,
            "skipped": 0,
            "unexpected": 0,
            "flaky": 0,
        },
    }


@pytest.fixture(scope="module")
def passing_uat(tmp_path_factory) -> dict:
    report_path = tmp_path_factory.mktemp("passing-uat") / "uat-report.json"
    report_path.write_text(json.dumps(_build_valid_uat_report()), encoding="utf-8")
    result = drills.run_uat(tmp_path_factory.mktemp("passing-uat-work"), report_path=report_path)
    assert result["passed"] is True, result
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
    result = drills.run_uat(tmp_path / "uat", report_path=None)
    assert result["passed"] is False
    assert result["parser"] == drills.UAT_PARSER_OWNER
    assert result["denominator"] == 8
    assert len(result["missing_cases"]) == 8
    assert result["validation_errors"]


def test_uat_rejects_report_with_failures(tmp_path: Path) -> None:
    _norm, required_cases, _opt = drills._load_expected_uat_cases()
    target_title = required_cases[0].split("::", 1)[1]
    report = _build_valid_uat_report()
    report["suites"][0]["specs"][0] = _uat_spec_entry(
        target_title,
        file="operator-assisted-listing-intake.spec.ts",
        ok=False,
        status="unexpected",
        expected_status="passed",
        result_status="failed",
    )
    report["stats"]["expected"] = len(required_cases) - 1
    report["stats"]["unexpected"] = 1
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / "uat", report_path=path)
    assert result["passed"] is False
    assert result["failed_cases"] == [required_cases[0]]
    assert len(result["non_passing_cases"]) == 1
    assert result["non_passing_cases"][0]["status"] == "failed"
    assert result["target_spec_counts"]["failed"] == 1
    assert result["target_spec_counts"]["passed"] == len(required_cases) - 1


@pytest.mark.parametrize(
    "label,raw_file,nested,inherit_file,include_optional",
    [
        ("bare_filename", "operator-assisted-listing-intake.spec.ts", False, False, False),
        ("repo_relative", "tests/e2e/operator-assisted-listing-intake.spec.ts", False, False, False),
        ("dot_relative", "./tests/e2e/operator-assisted-listing-intake.spec.ts", False, False, False),
        ("abs_posix", "/tmp/worktree/tests/e2e/operator-assisted-listing-intake.spec.ts", False, False, False),
        ("win_relative", r"tests\e2e\operator-assisted-listing-intake.spec.ts", False, False, False),
        ("win_abs", r"C:\repo\tests\e2e\operator-assisted-listing-intake.spec.ts", False, False, False),
        ("nested_inherited_file", "operator-assisted-listing-intake.spec.ts", True, True, False),
        ("with_optional_native", "tests/e2e/operator-assisted-listing-intake.spec.ts", False, False, True),
    ],
)
def test_uat_accepts_valid_canonical_reports(
    tmp_path: Path,
    label: str,
    raw_file: str,
    nested: bool,
    inherit_file: bool,
    include_optional: bool,
) -> None:
    report = _build_valid_uat_report(
        raw_file=raw_file,
        nested=nested,
        inherit_file=inherit_file,
        include_optional=include_optional,
    )
    path = tmp_path / f"{label}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / f"work-{label}", report_path=path)
    assert result["passed"] is True, result
    expected_target = 9 if include_optional else 8
    assert result["denominator"] == 8
    assert result["intake_spec_cases"] == expected_target
    assert result["intake_spec_passed_cases"] == expected_target
    assert result["total_cases"] == expected_target
    assert result["passed_cases"] == expected_target
    assert result["missing_cases"] == []
    assert result["unexpected_spec_cases"] == []
    assert result["non_passing_cases"] == []
    assert result["failed_cases"] == []
    assert result["parser_errors"] == []
    assert result["validation_errors"] == []
    ok, errors = drills.validate_uat_drill_result(result)
    assert ok is True, errors


def test_uat_accepts_multi_spec_passing_report(tmp_path: Path) -> None:
    extra_suite = {
        "title": "operator-governance.spec.ts",
        "file": "tests/e2e/operator-governance.spec.ts",
        "specs": [_uat_spec_entry("other passing spec case", file="tests/e2e/operator-governance.spec.ts")],
        "suites": [],
    }
    report = _build_valid_uat_report(extra_suites=[extra_suite])
    path = tmp_path / "multi-pass.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / "uat", report_path=path)
    assert result["passed"] is True, result
    assert result["total_cases"] == 9
    assert result["passed_cases"] == 9
    assert result["intake_spec_cases"] == 8
    assert result["intake_spec_passed_cases"] == 8
    assert result["counts"]["total_specs"] == 2
    assert result["target_spec_counts"]["total_specs"] == 1
    ok, errors = drills.validate_uat_drill_result(result)
    assert ok is True, errors


def test_direct_run_cli_uat_phase_from_another_directory(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    report_path = tmp_path / "uat-report.json"
    out_dir = tmp_path / "out"
    report_path.write_text(json.dumps(_build_valid_uat_report()), encoding="utf-8")
    script = Path(__file__).resolve().parents[2] / "delivery_toolchain/release/assisted_listing_intake/run.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--phase",
            "uat",
            "--uat-report",
            str(report_path),
            "--output-dir",
            str(out_dir),
            "--work-dir",
            str(tmp_path / "work"),
        ],
        cwd=tmp_path,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["passed"] is True
    assert summary["phase_status"]["uat"] is True
    assert summary["uat_spec"] == drills.DEFAULT_UAT_SPEC
    assert summary["uat_validation_errors"] == []


@pytest.mark.parametrize("raw_content", ["", "{not-json", "[]", '"str"', "123", "null"])
def test_uat_rejects_malformed_or_non_object_json(tmp_path: Path, raw_content: str) -> None:
    path = tmp_path / "bad.json"
    path.write_text(raw_content, encoding="utf-8")
    result = drills.run_uat(tmp_path / "uat", report_path=path)
    assert result["passed"] is False
    assert result["validation_errors"]


def test_uat_rejects_missing_and_unreadable_report_and_invalid_spec(tmp_path: Path) -> None:
    missing = drills.run_uat(tmp_path / "uat", report_path=tmp_path / "nope.json")
    assert missing["passed"] is False
    dir_path = tmp_path / "as-dir"
    dir_path.mkdir()
    as_dir = drills.run_uat(tmp_path / "uat", report_path=dir_path)
    assert as_dir["passed"] is False
    bad_spec = drills.run_uat(
        tmp_path / "uat",
        report_path=tmp_path / "nope.json",
        spec="fake-tests/e2e/operator-assisted-listing-intake.spec.ts",
    )
    assert bad_spec["passed"] is False
    assert "not a valid canonical path" in bad_spec["error"]


@pytest.mark.parametrize(
    "bad_path",
    [
        "tests/e2e/subdir/operator-assisted-listing-intake.spec.ts",
        "tests/integration/operator-assisted-listing-intake.spec.ts",
        "fake-operator-assisted-listing-intake.spec.ts",
        "tests/e2e/operator-assisted-listing-intake-a11y.spec.ts",
        "other/operator-assisted-listing-intake.spec.ts",
        "fake-tests/e2e/operator-assisted-listing-intake.spec.ts",
        "evil/tests/e2e/operator-assisted-listing-intake.spec.ts",
        "/tmp/fake-tests/e2e/operator-assisted-listing-intake.spec.ts",
    ],
)
def test_uat_rejects_wrong_same_basename_and_spoofed_paths(tmp_path: Path, bad_path: str) -> None:
    report = _build_valid_uat_report(raw_file=bad_path)
    path = tmp_path / "spoof.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / "uat", report_path=path)
    assert result["passed"] is False, bad_path
    assert result["validation_errors"], bad_path


def test_uat_rejects_former_false_passes_via_cli(tmp_path: Path, capsys) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    _norm, required_cases, _opt = drills._load_expected_uat_cases()
    # Former false pass 1: all skipped with ok=True and unexpected=0
    fp1 = _build_valid_uat_report()
    for spec_node in fp1["suites"][0]["specs"]:
        spec_node["ok"] = True
        spec_node["tests"][0]["status"] = "skipped"
        spec_node["tests"][0]["expectedStatus"] = "skipped"
        spec_node["tests"][0]["results"] = [{"status": "skipped", "duration": 0, "retry": 0}]
    fp1["stats"] = {"expected": 0, "skipped": len(required_cases), "unexpected": 0, "flaky": 0}

    # Former false pass 2: wrong filename substring with 1 unrelated passing case
    fp2 = {
        "stats": {"expected": 1, "skipped": 0, "unexpected": 0, "flaky": 0},
        "suites": [
            {
                "file": "tests/e2e/subdir/fake-operator-assisted-listing-intake.spec.ts",
                "specs": [
                    _uat_spec_entry(
                        "unrelated case",
                        file="tests/e2e/subdir/fake-operator-assisted-listing-intake.spec.ts",
                    )
                ],
                "suites": [],
            }
        ],
    }

    # Explicit failure control
    ctrl = _build_valid_uat_report()
    ctrl["suites"][0]["specs"][0]["ok"] = False
    ctrl["suites"][0]["specs"][0]["tests"][0]["status"] = "unexpected"
    ctrl["suites"][0]["specs"][0]["tests"][0]["results"] = [
        {"status": "failed", "duration": 5, "retry": 0}
    ]
    ctrl["stats"] = {"expected": len(required_cases) - 1, "skipped": 0, "unexpected": 1, "flaky": 0}

    for label, payload in (("all_skipped", fp1), ("wrong_substring", fp2), ("explicit_fail", ctrl)):
        report_path = tmp_path / f"{label}.json"
        out_dir = tmp_path / f"out-{label}"
        work_dir = tmp_path / f"work-{label}"
        report_path.write_text(json.dumps(payload), encoding="utf-8")
        rc = release_run.main(
            [
                "--phase",
                "uat",
                "--uat-report",
                str(report_path),
                "--output-dir",
                str(out_dir),
                "--work-dir",
                str(work_dir),
            ]
        )
        captured = capsys.readouterr()
        assert rc == 1, label
        summary = json.loads(captured.out)
        assert summary["passed"] is False, label
        assert summary["phase_status"]["uat"] is False, label
        saved = json.loads((out_dir / "uat.json").read_text(encoding="utf-8"))
        assert saved["passed"] is False, label
        assert saved["validation_errors"], label


def test_uat_rejects_zero_suites_zero_tests_partial_skipped_and_unexpected(tmp_path: Path) -> None:
    _norm, required_cases, optional_cases = drills._load_expected_uat_cases()
    cases: list[tuple[str, dict]] = []

    cases.append(("zero_suites", {"suites": [], "stats": {"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 0}}))
    cases.append(
        (
            "zero_tests",
            {
                "suites": [{"title": "operator-assisted-listing-intake.spec.ts", "file": "operator-assisted-listing-intake.spec.ts", "specs": [], "suites": []}],
                "stats": {"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 0},
            },
        )
    )

    partial = _build_valid_uat_report()
    partial["suites"][0]["specs"].pop()
    partial["stats"]["expected"] = len(required_cases) - 1
    cases.append(("partial_7_of_8", partial))

    partial_plus_opt = _build_valid_uat_report(include_optional=True)
    partial_plus_opt["suites"][0]["specs"].pop(0)
    partial_plus_opt["stats"]["expected"] = len(required_cases)
    cases.append(("partial_7_req_plus_1_opt", partial_plus_opt))

    one_skipped = _build_valid_uat_report()
    one_skipped["suites"][0]["specs"][0]["tests"][0]["status"] = "skipped"
    one_skipped["suites"][0]["specs"][0]["tests"][0]["expectedStatus"] = "skipped"
    one_skipped["suites"][0]["specs"][0]["tests"][0]["results"] = [{"status": "skipped", "duration": 0, "retry": 0}]
    one_skipped["stats"]["expected"] = len(required_cases) - 1
    one_skipped["stats"]["skipped"] = 1
    cases.append(("single_skipped", one_skipped))

    undeclared = _build_valid_uat_report()
    undeclared["suites"][0]["specs"].append(
        _uat_spec_entry("fabricated undeclared case", file="operator-assisted-listing-intake.spec.ts")
    )
    undeclared["stats"]["expected"] = len(required_cases) + 1
    cases.append(("undeclared_case", undeclared))

    assert len(optional_cases) == 1
    for label, payload in cases:
        path = tmp_path / f"{label}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        result = drills.run_uat(tmp_path / f"work-{label}", report_path=path)
        assert result["passed"] is False, label
        assert result["validation_errors"], label


@pytest.mark.parametrize("case", ["empty_tests", "missing_tests", "empty_results", "missing_results", "non_object_result"])
def test_uat_rejects_missing_or_malformed_results(tmp_path: Path, case: str) -> None:
    report = _build_valid_uat_report()
    spec_node = report["suites"][0]["specs"][0]
    if case == "empty_tests":
        spec_node["tests"] = []
    elif case == "missing_tests":
        spec_node.pop("tests")
    elif case == "empty_results":
        spec_node["tests"][0]["results"] = []
    elif case == "missing_results":
        spec_node["tests"][0].pop("results")
    else:
        spec_node["tests"][0]["results"] = ["not-a-dict"]
    path = tmp_path / f"missing-{case}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / f"work-{case}", report_path=path)
    assert result["passed"] is False, case
    assert result["validation_errors"], case


@pytest.mark.parametrize("case", ["same_suite", "nested_suite", "mixed_raw_paths", "multiple_tests_entries"])
def test_uat_rejects_duplicate_test_ids(tmp_path: Path, case: str) -> None:
    report = _build_valid_uat_report()
    dup_spec = copy.deepcopy(report["suites"][0]["specs"][0])
    if case == "same_suite":
        report["suites"][0]["specs"].append(dup_spec)
    elif case == "nested_suite":
        report["suites"][0]["suites"] = [{"title": "nested", "specs": [dup_spec], "suites": []}]
    elif case == "mixed_raw_paths":
        dup_spec["file"] = "tests/e2e/operator-assisted-listing-intake.spec.ts"
        report["suites"][0]["specs"].append(dup_spec)
    else:
        report["suites"][0]["specs"][0]["tests"].append(
            copy.deepcopy(report["suites"][0]["specs"][0]["tests"][0])
        )
    report["stats"]["expected"] += 1
    path = tmp_path / f"dup-{case}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / f"work-{case}", report_path=path)
    assert result["passed"] is False, case
    assert any("duplicate" in err for err in result["parser_errors"]), case


@pytest.mark.parametrize(
    "case",
    [
        "expected_failure_matching_stats",
        "expected_failure_forged_stats",
        "flaky_two_attempts",
        "two_passed_attempts",
        "retry_1",
        "retry_bool_true",
        "retry_none",
        "timed_out",
        "interrupted",
    ],
)
def test_uat_rejects_expected_failure_retry_flaky_timeout_and_interrupted(
    tmp_path: Path, case: str
) -> None:
    _norm, required_cases, _opt = drills._load_expected_uat_cases()
    report = _build_valid_uat_report()
    target_id = required_cases[0]
    test_node = report["suites"][0]["specs"][0]["tests"][0]
    n = len(required_cases)

    if case == "expected_failure_matching_stats":
        test_node["status"] = "expected"
        test_node["expectedStatus"] = "failed"
        test_node["results"] = [{"status": "failed", "duration": 10, "retry": 0}]
        report["stats"] = {"expected": n - 1, "skipped": 0, "unexpected": 1, "flaky": 0}
    elif case == "expected_failure_forged_stats":
        test_node["status"] = "expected"
        test_node["expectedStatus"] = "failed"
        test_node["results"] = [{"status": "failed", "duration": 10, "retry": 0}]
        report["stats"] = {"expected": n, "skipped": 0, "unexpected": 0, "flaky": 0}
    elif case == "flaky_two_attempts":
        test_node["status"] = "flaky"
        test_node["results"] = [
            {"status": "failed", "duration": 10, "retry": 0},
            {"status": "passed", "duration": 12, "retry": 1},
        ]
        report["stats"] = {"expected": n - 1, "skipped": 0, "unexpected": 0, "flaky": 1}
    elif case == "two_passed_attempts":
        test_node["status"] = "expected"
        test_node["results"] = [
            {"status": "passed", "duration": 10, "retry": 0},
            {"status": "passed", "duration": 12, "retry": 1},
        ]
        report["stats"] = {"expected": n, "skipped": 0, "unexpected": 0, "flaky": 0}
    elif case == "retry_1":
        test_node["results"] = [{"status": "passed", "duration": 10, "retry": 1}]
    elif case == "retry_bool_true":
        test_node["results"] = [{"status": "passed", "duration": 10, "retry": True}]
    elif case == "retry_none":
        test_node["results"] = [{"status": "passed", "duration": 10, "retry": None}]
    elif case == "timed_out":
        report["suites"][0]["specs"][0]["ok"] = False
        test_node["status"] = "unexpected"
        test_node["results"] = [{"status": "timedOut", "duration": 120000, "retry": 0}]
        report["stats"] = {"expected": n - 1, "skipped": 0, "unexpected": 1, "flaky": 0}
    elif case == "interrupted":
        report["suites"][0]["specs"][0]["ok"] = False
        test_node["status"] = "unexpected"
        test_node["results"] = [{"status": "interrupted", "duration": 500, "retry": 0}]
        report["stats"] = {"expected": n - 1, "skipped": 0, "unexpected": 1, "flaky": 0}

    path = tmp_path / f"{case}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / f"work-{case}", report_path=path)
    assert result["passed"] is False, case
    assert target_id in result["failed_cases"], case
    assert result["non_passing_cases"], case
    if case == "timed_out":
        assert result["target_spec_counts"]["timed_out"] == 1
    elif case == "interrupted":
        assert result["target_spec_counts"]["interrupted"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "missing_stats",
        "expected_mismatch",
        "skipped_mismatch",
        "unexpected_mismatch",
        "flaky_mismatch",
        "negative_stats",
        "bool_stats",
        "spec_ok_false",
        "spec_ok_non_bool",
        "non_string_suite_file",
        "non_string_spec_file",
    ],
)
def test_uat_rejects_stats_and_metadata_contradictions(tmp_path: Path, case: str) -> None:
    report = _build_valid_uat_report()
    if case == "missing_stats":
        report.pop("stats")
    elif case == "expected_mismatch":
        report["stats"]["expected"] += 1
    elif case == "skipped_mismatch":
        report["stats"]["skipped"] = 1
    elif case == "unexpected_mismatch":
        report["stats"]["unexpected"] = 1
    elif case == "flaky_mismatch":
        report["stats"]["flaky"] = 1
    elif case == "negative_stats":
        report["stats"]["skipped"] = -1
    elif case == "bool_stats":
        report["stats"]["skipped"] = False
    elif case == "spec_ok_false":
        report["suites"][0]["specs"][0]["ok"] = False
    elif case == "spec_ok_non_bool":
        report["suites"][0]["specs"][0]["ok"] = "true"
    elif case == "non_string_suite_file":
        report["suites"][0]["file"] = 123
    elif case == "non_string_spec_file":
        report["suites"][0]["specs"][0]["file"] = ["operator-assisted-listing-intake.spec.ts"]

    path = tmp_path / f"contradict-{case}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / f"work-{case}", report_path=path)
    assert result["passed"] is False, case
    assert result["validation_errors"], case


@pytest.mark.parametrize("other_outcome", ["failed", "skipped", "flaky"])
def test_uat_rejects_multi_spec_report_with_non_passing_sibling(
    tmp_path: Path, other_outcome: str
) -> None:
    _norm, required_cases, _opt = drills._load_expected_uat_cases()
    if other_outcome == "failed":
        other_spec = _uat_spec_entry(
            "sibling failed",
            file="tests/e2e/operator-governance.spec.ts",
            ok=False,
            status="unexpected",
            result_status="failed",
        )
        stats = {"expected": len(required_cases), "skipped": 0, "unexpected": 1, "flaky": 0}
    elif other_outcome == "skipped":
        other_spec = _uat_spec_entry(
            "sibling skipped",
            file="tests/e2e/operator-governance.spec.ts",
            status="skipped",
            expected_status="skipped",
            result_status="skipped",
        )
        stats = {"expected": len(required_cases), "skipped": 1, "unexpected": 0, "flaky": 0}
    else:
        other_spec = _uat_spec_entry(
            "sibling flaky",
            file="tests/e2e/operator-governance.spec.ts",
            status="flaky",
            attempts=[
                {"status": "failed", "duration": 5, "retry": 0},
                {"status": "passed", "duration": 6, "retry": 1},
            ],
        )
        stats = {"expected": len(required_cases), "skipped": 0, "unexpected": 0, "flaky": 1}

    extra_suite = {
        "title": "operator-governance.spec.ts",
        "file": "tests/e2e/operator-governance.spec.ts",
        "specs": [other_spec],
        "suites": [],
    }
    report = _build_valid_uat_report(extra_suites=[extra_suite])
    report["stats"] = stats
    path = tmp_path / f"sibling-{other_outcome}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = drills.run_uat(tmp_path / f"work-{other_outcome}", report_path=path)
    assert result["passed"] is False, other_outcome
    assert result["intake_spec_passed_cases"] == len(required_cases)
    assert result["failed_cases"] == [f"tests/e2e/operator-governance.spec.ts::sibling {other_outcome}"]


@pytest.mark.parametrize(
    "case",
    [
        "stub",
        "historical_flaky_format",
        "missing_case_in_results",
        "nonzero_retry_in_results",
        "shrunk_denominator",
        "shrunk_counts",
        "wrong_spec",
        "wrong_parser",
        "stats_mismatch",
        "bool_stats",
        "non_empty_validation_errors",
        "non_none_error",
    ],
)
def test_validate_uat_drill_result_rejects_tampered_receipts(
    passing_uat: dict, case: str
) -> None:
    if case == "stub":
        candidate = {"passed": True}
    elif case == "historical_flaky_format":
        candidate = {
            "drill": "uat",
            "failed_cases": [],
            "intake_spec_cases": 8,
            "passed": True,
            "report": "docs/evidence/completion/ODP-INTAKE-RELEASE-001/uat-playwright-report.json",
            "spec": drills.DEFAULT_UAT_SPEC,
            "stats": {"expected": 7, "flaky": 1, "skipped": 0, "unexpected": 0},
            "total_cases": 8,
        }
    else:
        candidate = copy.deepcopy(passing_uat)
        if case == "missing_case_in_results":
            candidate["case_results"].pop()
        elif case == "nonzero_retry_in_results":
            candidate["case_results"][0]["attempts"][0]["retry"] = 1
        elif case == "shrunk_denominator":
            candidate["denominator"] = 1
        elif case == "shrunk_counts":
            candidate["counts"]["total_tests"] = 1
            candidate["counts"]["passed"] = 1
        elif case == "wrong_spec":
            candidate["spec"] = "tests/e2e/operator-governance.spec.ts"
        elif case == "wrong_parser":
            candidate["parser"] = "custom-parser"
        elif case == "stats_mismatch":
            candidate["stats"]["expected"] = 1
        elif case == "bool_stats":
            candidate["stats"]["skipped"] = False
        elif case == "non_empty_validation_errors":
            candidate["validation_errors"] = ["tampered"]
        elif case == "non_none_error":
            candidate["error"] = "failure"

    ok, errors = drills.validate_uat_drill_result(candidate)
    assert ok is False, case
    assert errors, case


def test_cutover_rejects_invalid_uat_even_when_approved_and_live(
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)])
    cfg = load_release_config(infra_copy)
    canary = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
    )
    historical_uat = {
        "drill": "uat",
        "passed": True,
        "spec": drills.DEFAULT_UAT_SPEC,
        "stats": {"expected": 7, "flaky": 1, "skipped": 0, "unexpected": 0},
        "total_cases": 8,
        "intake_spec_cases": 8,
        "failed_cases": [],
    }
    for label, bad_uat in (
        ("missing", None),
        ("stub", {"passed": True}),
        ("historical", historical_uat),
        ("failed", {**copy.deepcopy(passing_uat), "passed": False}),
    ):
        prior = _prior_passing(passing_shadow, passing_uat)
        prior["canary"] = canary
        if bad_uat is None:
            prior.pop("uat")
        else:
            prior["uat"] = bad_uat
        result = run_cutover_gate(
            cfg, tmp_path / f"cutover-{label}", prior, fresh_phase_names=set(prior)
        )
        assert result["drill_gates"]["uat"] is False, label
        assert "uat" in result["failed_drills"], label
        assert result["uat_validation_errors"], label
        assert result["cutover_blocked"] is True, label
        assert result["cutover_authorized"] is False, label
        assert result["passed"] is False, label


def test_run_cli_cutover_rejects_bad_cached_uat_receipts(
    passing_shadow: dict, tmp_path: Path, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    out_dir = tmp_path / "out"
    work_dir = tmp_path / "work"
    out_dir.mkdir(parents=True)
    for name in ("readiness", "migration", "killswitch", "restore", "canary"):
        (out_dir / f"{name}.json").write_text(json.dumps({"passed": True}), encoding="utf-8")
    (out_dir / "shadow.json").write_text(json.dumps(passing_shadow), encoding="utf-8")
    uat_path = out_dir / "uat.json"

    historical = {
        "drill": "uat",
        "passed": True,
        "stats": {"expected": 7, "flaky": 1, "skipped": 0, "unexpected": 0},
        "total_cases": 8,
        "intake_spec_cases": 8,
        "failed_cases": [],
    }
    for label, raw in (
        ("missing", None),
        ("malformed", "{bad-json"),
        ("stub", json.dumps({"passed": True})),
        ("historical", json.dumps(historical)),
    ):
        if raw is None:
            if uat_path.exists():
                uat_path.unlink()
        else:
            uat_path.write_text(raw, encoding="utf-8")
        rc = release_run.main(
            ["--phase", "cutover", "--output-dir", str(out_dir), "--work-dir", str(work_dir / label)]
        )
        captured = capsys.readouterr()
        assert rc == 1, label
        summary = json.loads(captured.out)
        assert summary["passed"] is False, label
        assert summary["cutover_authorized"] is False, label
        saved = json.loads((out_dir / "cutover.json").read_text(encoding="utf-8"))
        assert saved["drill_gates"]["uat"] is False, label
        assert saved["uat_validation_errors"], label


def test_run_cli_all_phase_uat_propagation_pending_and_approved(
    infra_copy: Path, tmp_path: Path, capsys
) -> None:
    from delivery_toolchain.release.assisted_listing_intake import run as release_run

    _norm, required_cases, _opt = drills._load_expected_uat_cases()
    valid_report = tmp_path / "valid-uat.json"
    valid_report.write_text(json.dumps(_build_valid_uat_report()), encoding="utf-8")

    # 1. Missing --uat-report -> fail closed
    rc = release_run.main(
        ["--phase", "all", "--output-dir", str(tmp_path / "all-no-uat"), "--work-dir", str(tmp_path / "w-no-uat")]
    )
    summary = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert summary["passed"] is False
    assert summary["phase_status"]["uat"] is False
    assert summary["cutover_authorized"] is False

    # 2. Invalid --uat-report (all skipped, wrong path, partial) -> fail closed
    skipped = _build_valid_uat_report()
    for s in skipped["suites"][0]["specs"]:
        s["tests"][0]["status"] = "skipped"
        s["tests"][0]["expectedStatus"] = "skipped"
        s["tests"][0]["results"] = [{"status": "skipped", "duration": 0, "retry": 0}]
    skipped["stats"] = {"expected": 0, "skipped": len(required_cases), "unexpected": 0, "flaky": 0}
    wrong_path = _build_valid_uat_report(raw_file="tests/e2e/subdir/operator-assisted-listing-intake.spec.ts")
    partial = _build_valid_uat_report()
    partial["suites"][0]["specs"].pop()
    partial["stats"]["expected"] = len(required_cases) - 1

    # Prepare approved + live evidence infra copy
    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)])

    for label, payload in (("skipped", skipped), ("wrong_path", wrong_path), ("partial", partial)):
        bad_report = tmp_path / f"bad-{label}.json"
        bad_report.write_text(json.dumps(payload), encoding="utf-8")
        # Pending governance
        rc_p = release_run.main(
            [
                "--phase", "all",
                "--uat-report", str(bad_report),
                "--output-dir", str(tmp_path / f"all-p-{label}"),
                "--work-dir", str(tmp_path / f"w-p-{label}"),
            ]
        )
        sum_p = json.loads(capsys.readouterr().out)
        assert rc_p == 1, label
        assert sum_p["phase_status"]["uat"] is False, label
        assert sum_p["cutover_authorized"] is False, label
        assert sum_p["cutover_blocked"] is True, label
        # Approved + live evidence governance must still block cutover on bad UAT
        rc_a = release_run.main(
            [
                "--phase", "all",
                "--infra-dir", str(infra_copy),
                "--uat-report", str(bad_report),
                "--output-dir", str(tmp_path / f"all-a-{label}"),
                "--work-dir", str(tmp_path / f"w-a-{label}"),
            ]
        )
        sum_a = json.loads(capsys.readouterr().out)
        assert rc_a == 1, label
        assert sum_a["phase_status"]["uat"] is False, label
        assert sum_a["cutover_authorized"] is False, label
        assert sum_a["cutover_blocked"] is True, label

    # 3. Valid isolated report + default pending governance -> exit 0, cutover blocked
    rc_ok_pending = release_run.main(
        [
            "--phase", "all",
            "--uat-report", str(valid_report),
            "--output-dir", str(tmp_path / "all-ok-pending"),
            "--work-dir", str(tmp_path / "w-ok-pending"),
        ]
    )
    sum_ok_pending = json.loads(capsys.readouterr().out)
    assert rc_ok_pending == 0
    assert sum_ok_pending["passed"] is True
    assert sum_ok_pending["phase_status"]["uat"] is True
    assert sum_ok_pending["cutover_blocked"] is True
    assert sum_ok_pending["cutover_authorized"] is False

    # 4. Valid isolated report + approved §12 + live evidence + full canary ladder -> authorized
    rc_ok_auth = release_run.main(
        [
            "--phase", "all",
            "--infra-dir", str(infra_copy),
            "--uat-report", str(valid_report),
            "--output-dir", str(tmp_path / "all-ok-auth"),
            "--work-dir", str(tmp_path / "w-ok-auth"),
        ]
    )
    sum_ok_auth = json.loads(capsys.readouterr().out)
    assert rc_ok_auth == 0
    assert sum_ok_auth["passed"] is True
    assert sum_ok_auth["phase_status"]["uat"] is True
    assert sum_ok_auth["cutover_blocked"] is False
    assert sum_ok_auth["cutover_authorized"] is True


# ---------------------------------------------------------------------------
# Live runtime evidence register (governed cutover path)
# ---------------------------------------------------------------------------

_EVIDENCE_BASE = "docs/evidence/completion/ODP-INTAKE-RELEASE-001"


def _approve_all_authority(infra: Path) -> None:
    """Simulate the human release authority approving every §12 row."""
    authority_path = infra / "release_authority.yaml"
    register = yaml.safe_load(authority_path.read_text())
    for gate in register["gates"]:
        gate["status"] = "approved"
        gate["approver"] = "release-authority@example.com"
        gate["approved_at"] = "2026-07-23T00:00:00Z"
        gate["evidence_ref"] = f"{_EVIDENCE_BASE}/release-drill-report.json"
    authority_path.write_text(yaml.safe_dump(register))


def _record_live_evidence(infra: Path, *, canary_units=None, error_budget: bool = True) -> None:
    """Simulate the human release authority recording live runtime evidence."""
    path = infra / "live_runtime_evidence.yaml"
    record = yaml.safe_load(path.read_text())
    record["recorded"] = True
    record["recorded_by"] = "release-authority@example.com"
    record["recorded_at"] = "2026-07-23T00:00:00Z"
    record["evidence_ref"] = "gs://odp-release-evidence/intake-v1/live/"
    record["error_budget_intact"] = error_budget
    for target in record["targets"]:
        target["status"] = "completed"
        target["completed_at"] = "2026-07-22T00:00:00Z"
        target["evidence_ref"] = f"gs://odp-release-evidence/intake-v1/live/{target['target']}.json"
    record["canary_units"] = canary_units or []
    path.write_text(yaml.safe_dump(record))


def _live_unit(unit: int, passed: bool = True) -> dict:
    return {
        "unit": unit,
        "passed": passed,
        "completed_at": "2026-07-22T12:00:00Z",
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
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    """Cutover unblocks only after approvals and the full live ladder."""
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy, canary_units=[_live_unit(u) for u in (3, 4, 5, 6, 7)])
    cfg = load_release_config(infra_copy)
    prior = _prior_passing(passing_shadow, passing_uat)
    prior["canary"] = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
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
    infra_copy: Path, passing_shadow: dict, passing_uat: dict, tmp_path: Path
) -> None:
    from delivery_toolchain.release.assisted_listing_intake.run import run_cutover_gate

    _approve_all_authority(infra_copy)
    _record_live_evidence(infra_copy)
    cfg = load_release_config(infra_copy)
    canary = drills.run_write_canary(
        cfg,
        tmp_path / "canary",
        shadow_result=copy.deepcopy(passing_shadow),
        migration_result={"blocking_findings": 0},
        killswitch_result={"kill_switch_verified": True},
        authority_report=check_release_authority(cfg),
        live_evidence_report=check_live_runtime_evidence(cfg),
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
