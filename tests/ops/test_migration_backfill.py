from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from apps.cli.oday_cli import ops
from apps.cli.oday_cli.ops import (
    OpsPlanError,
    build_backfill_plan,
    build_migration_plan,
    build_migration_run,
    main,
)


def test_migration_plan_indexes_revision_hashes_and_rollback() -> None:
    plan = build_migration_plan(environment="dev")

    assert plan.environment == "dev"
    assert plan.database_url_env == "ODAY_DATABASE_URL"
    assert plan.target_revision == "head"
    assert plan.dry_run is True
    assert [step.revision for step in plan.steps] == [
        "0001",
        "0002",
        "0003",
        "0004",
        "0005",
        "0006",
        "0007",
        "0008",
        "0009",
        "0010",
        "0011",
        "0012",
        "0013",
        "0014",
        "0015",
        "0016",
        "0017",
        "0018",
        "0019",
        "0020",
        "0021",
        "0022",
        "0023",
        "0024",
        "0027",
        "0028",
        "0029",
        "0030",
        "0031",
        "0032",
        "0033",
        "0034",
        "0035",
        "0036",
    ]
    assert len(plan.manifest_sha256) == 64
    assert all(len(step.sha256) == 64 for step in plan.steps)
    assert all(any(asset.role == "sql" for asset in step.assets) for step in plan.steps)
    assert plan.rollback["command"] == "alembic downgrade -1"
    deal_outcome_step = next(step for step in plan.steps if step.revision == "0006")
    assert deal_outcome_step.path.endswith("0006_avm_deal_outcomes.py")
    assert {
        asset.path
        for asset in deal_outcome_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000014_avm_deal_outcomes.sql"}
    assert len(deal_outcome_step.sha256) == 64


def test_intake_policy_calendar_ddl_is_in_the_deployment_manifest() -> None:
    from hashlib import sha256
    from pathlib import Path

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0023")
    assert step.path.endswith("0023_intake_policy_calendar_kinds.py")
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000029_intake_policy_calendar_kinds.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()


def test_intake_audit_retention_ddl_is_in_the_deployment_manifest() -> None:
    from hashlib import sha256
    from pathlib import Path

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0024")
    assert step.path.endswith("0024_intake_audit_retention_kind.py")
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000030_intake_audit_retention_kind.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()


def test_native_auth_wait_ddl_is_in_the_deployment_manifest() -> None:
    from hashlib import sha256
    from pathlib import Path

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0027")
    assert step.path.endswith("0027_native_intake_auth_wait.py")
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000034_native_intake_auth_wait.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()


def test_native_retrieval_quota_ddl_is_in_the_deployment_manifest() -> None:
    from hashlib import sha256
    from pathlib import Path

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0028")
    assert step.path.endswith("0028_native_intake_retrieval_quota.py")
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000035_native_intake_retrieval_quota.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()


def test_forecastops_feedback_ddl_is_reachable_from_alembic_head() -> None:
    """The feedback table is a named deliverable of ODP-FR-FCT-008, so its DDL
    has to be applied by a revision rather than merely sit in the migrations
    directory where only ``compute_migration_digest``'s glob would see it."""
    plan = build_migration_plan(environment="dev")
    feedback_step = next(step for step in plan.steps if step.revision == "0007")

    assert feedback_step.path.endswith("0007_forecastops_feedback.py")
    assert {
        asset.path
        for asset in feedback_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000015_forecastops_feedback.sql"}


def test_decision_policy_registry_ddl_is_reachable_from_alembic_head() -> None:
    """The four-light path is fail-closed: with no ``workflow.decision_policies``
    row to resolve, ``_alert_for()`` raises rather than falling back to the old
    literals. So a database provisioned by ``alembic upgrade head`` that never
    ran this DDL cannot raise alerts at all -- the registry has to hang off a
    revision, not just sit in the migrations directory."""
    plan = build_migration_plan(environment="dev")
    registry_step = next(step for step in plan.steps if step.revision == "0008")

    assert registry_step.path.endswith("0008_decision_policy_registry.py")
    assert {
        asset.path
        for asset in registry_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000014_decision_policy_registry.sql"}


def test_alert_precision_tracking_ddl_is_reachable_from_alembic_head() -> None:
    """ODP-FR-FCT-006: Alert precision and lead time tracking schema."""
    plan = build_migration_plan(environment="dev")
    precision_step = next(step for step in plan.steps if step.revision == "0009")

    assert precision_step.path.endswith("0009_alert_precision_tracking.py")
    assert {
        asset.path
        for asset in precision_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000016_alert_precision_tracking.sql"}


def test_model_performance_policy_migration_is_reachable_from_alembic_head() -> None:
    plan = build_migration_plan(environment="dev")
    policy_step = next(step for step in plan.steps if step.revision == "0010")

    assert policy_step.path.endswith("0010_model_performance_drift_policy.py")
    assert {
        asset.path
        for asset in policy_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000014_decision_policy_registry.sql"}


def test_prediction_drift_persistence_migration_is_reachable_from_alembic_head() -> None:
    plan = build_migration_plan(environment="dev")
    drift_step = next(step for step in plan.steps if step.revision == "0011")

    assert drift_step.path.endswith("0011_learninghub_prediction_drift.py")
    assert {
        asset.path
        for asset in drift_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000017_learninghub_prediction_drift.sql"}


def test_netplan_disclosure_migration_is_reachable_from_alembic_head() -> None:
    """The acknowledgement table has to be applied, not merely present on disk.

    `decide()` refuses when the disclosure policy does not resolve, so a
    deployment that shipped the code without this revision would not degrade to
    ungoverned approvals -- it would stop approving network plans entirely.
    """
    plan = build_migration_plan(environment="dev")
    disclosure_step = next(step for step in plan.steps if step.revision == "0012")

    assert disclosure_step.path.endswith("0012_netplan_constraint_disclosure.py")
    assert {
        asset.path
        for asset in disclosure_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000017_netplan_constraint_disclosure.sql"}


def test_work_orders_root_cause_disposition_ddl_is_reachable_from_alembic_head() -> None:
    """ODP-FR-FCT-004: WorkOrder root_cause column reserved disposition schema."""
    plan = build_migration_plan(environment="dev")
    disposition_step = next(step for step in plan.steps if step.revision == "0013")

    assert disposition_step.path.endswith("0013_work_orders_root_cause_disposition.py")
    assert {
        asset.path
        for asset in disposition_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000018_work_orders_root_cause_disposition.sql"}


def test_learninghub_backtest_receipt_ddl_is_reachable_from_alembic_head() -> None:
    """Backtest receipts must be applied by the release-gate revision."""
    plan = build_migration_plan(environment="dev")
    backtest_step = next(step for step in plan.steps if step.revision == "0014")

    assert backtest_step.path.endswith("0014_learninghub_backtest_receipts.py")
    assert {
        asset.path
        for asset in backtest_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000019_learninghub_backtest_receipts.sql"}


def test_price_exploration_gate_migration_is_reachable_from_alembic_head() -> None:
    """ODP-FR-PRICE-006: Price exploration gate and decision tracking schema."""
    plan = build_migration_plan(environment="dev")
    gate_step = next(step for step in plan.steps if step.revision == "0015")

    assert gate_step.path.endswith("0015_price_exploration_gate.py")
    assert {
        asset.path
        for asset in gate_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000020_price_exploration_gate.sql"}


def test_manual_corrections_audit_schema_migration_is_reachable_from_alembic_head() -> None:
    """ODP-INT-006: Manual corrections, audit trail and rollback schema."""
    plan = build_migration_plan(environment="dev")
    correction_step = next(step for step in plan.steps if step.revision == "0016")

    assert correction_step.path.endswith("0016_manual_corrections_audit_schema.py")
    assert {
        asset.path
        for asset in correction_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000021_manual_corrections_audit_schema.sql"}


def test_heatzone_composition_ddl_is_reachable_from_alembic_head() -> None:
    """Heatzone composition and absorption outcome DDL must be reachable from alembic head."""
    plan = build_migration_plan(environment="dev")
    heatzone_step = next(step for step in plan.steps if step.revision == "0017")

    assert heatzone_step.path.endswith("0017_heatzone_composition.py")
    assert {
        asset.path
        for asset in heatzone_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000023_heatzone_composition.sql"}


def test_avm_quality_nullable_migration_is_reachable_from_alembic_head() -> None:
    plan = build_migration_plan(environment="dev")
    quality_step = next(step for step in plan.steps if step.revision == "0018")

    assert quality_step.path.endswith("0018_avm_quality_score_nullable.py")
    assert {
        asset.path
        for asset in quality_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000024_avm_quality_score_nullable.sql"}


def test_intervention_adjust_lineage_migration_is_reachable_from_alembic_head() -> None:
    """ODP-FR-INTV-006: Replacement lineage must be applied in production."""
    plan = build_migration_plan(environment="dev")
    lineage_step = next(step for step in plan.steps if step.revision == "0019")

    assert lineage_step.path.endswith("0019_intervention_adjust_lineage.py")
    assert {
        asset.path
        for asset in lineage_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000025_intervention_adjust_lineage.sql"}


def test_canonical_measurement_nullable_migration_is_reachable_from_alembic_head() -> None:
    """ODP-CANONICAL-MEASUREMENT-NULLABLE-CUTOVER-001: 0020 nullable migration reachability."""
    plan = build_migration_plan(environment="dev")
    measurement_step = next(step for step in plan.steps if step.revision == "0020")

    assert measurement_step.path.endswith("0020_canonical_measurement_nullable.py")
    assert {
        asset.path
        for asset in measurement_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000026_canonical_measurement_nullable.sql"}


def test_machine_status_events_record_lifecycle_migration_is_reachable_from_alembic_head() -> None:
    """ODP-CDC-MACHINE-EVENT-LIFECYCLE-001: 0021 record lifecycle migration reachability."""
    plan = build_migration_plan(environment="dev")
    lifecycle_step = next(step for step in plan.steps if step.revision == "0021")

    assert lifecycle_step.path.endswith("0021_machine_status_events_record_lifecycle.py")
    assert {
        asset.path
        for asset in lifecycle_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000027_machine_status_events_record_lifecycle.sql"}


def test_invitation_acceptance_budget_migration_is_reachable_from_alembic_head() -> None:
    """The durable acceptance budget must ship through normal release migrations."""
    plan = build_migration_plan(environment="dev")
    budget_step = next(step for step in plan.steps if step.revision == "0022")

    assert budget_step.path.endswith("0022_identity_invitation_acceptance_budget.py")
    assert {
        asset.path
        for asset in budget_step.assets
        if asset.role == "sql"
    } == {"infra/db/migrations/000028_identity_invitation_acceptance_budget.sql"}
    assert len(budget_step.sha256) == 64


def test_migration_plan_uses_explicit_alembic_sql_references() -> None:
    plan = build_migration_plan(environment="dev")
    data_domain_step = next(step for step in plan.steps if step.revision == "0002")
    asset_paths = {asset.path for asset in data_domain_step.assets}

    assert "infra/db/migrations/000002_data_domain_canonical_entities.sql" in asset_paths
    assert "infra/db/migrations/000002_durable_e2e_persistence.sql" not in asset_paths


def test_identity_session_server_fields_are_part_of_alembic_head() -> None:
    plan = build_migration_plan(environment="dev")
    session_step = next(step for step in plan.steps if step.revision == "0005")
    asset_paths = {asset.path for asset in session_step.assets}

    assert "infra/db/migrations/000012_identity_session_server_secrets.sql" in asset_paths
    assert session_step.path.endswith("0005_identity_session_server_secrets.py")


def test_migration_runner_validates_manifest_without_executing() -> None:
    plan = build_migration_plan(environment="dev")
    run = build_migration_run(
        environment="dev",
        expected_manifest_sha256=plan.manifest_sha256,
    )

    assert run.dry_run is True
    assert run.returncode is None
    assert run.checksum_status == "verified"
    assert run.command == ("alembic", "-c", "infra/db/migrations/alembic.ini", "upgrade", "head")
    assert run.manifest_sha256 == plan.manifest_sha256


def test_migration_runner_rejects_manifest_mismatch() -> None:
    with pytest.raises(OpsPlanError, match="migration checksum mismatch"):
        build_migration_run(
            environment="dev",
            expected_manifest_sha256="0" * 64,
        )


def test_migration_runner_applies_full_assisted_intake_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "ODAY_DATABASE_URL",
        "postgresql+psycopg://user:pass@db/oday",
    )
    monkeypatch.setattr(
        ops.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0),
    )
    applied_urls: list[str] = []

    def apply_stack(database_url: str) -> SimpleNamespace:
        applied_urls.append(database_url)
        return SimpleNamespace(
            manifest_sha256="a" * 64,
            steps=(
                "001_baseline.sql",
                "002_consistency.sql",
                "003_promotion_state.sql",
                "004_tenant_rls_lineage.sql",
                "005_decision_service_actor.sql",
            ),
        )

    monkeypatch.setattr(ops, "apply_upgrade_to_database", apply_stack)

    run = build_migration_run(
        environment="staging",
        dry_run=False,
        include_assisted_intake=True,
    )

    assert applied_urls == ["postgresql+psycopg://user:pass@db/oday"]
    assert run.assisted_intake_schema_status == "verified"
    assert run.assisted_intake_manifest_sha256 == "a" * 64
    assert run.assisted_intake_steps == (
        "001_baseline.sql",
        "002_consistency.sql",
        "003_promotion_state.sql",
        "004_tenant_rls_lineage.sql",
        "005_decision_service_actor.sql",
    )


def test_backfill_plan_is_idempotent_for_same_inputs() -> None:
    plan = build_backfill_plan(
        environment="staging",
        job_type="model-ready-backfill",
        source_snapshot_id="txn-20260627",
        target_view="forecast_training_view",
        window_start="2026-06-01T00:00:00Z",
        window_end="2026-06-28T00:00:00Z",
    )
    repeated = build_backfill_plan(
        environment="staging",
        job_type="model-ready-backfill",
        source_snapshot_id="txn-20260627",
        target_view="forecast_training_view",
        window_start="2026-06-01T00:00:00Z",
        window_end="2026-06-28T00:00:00Z",
    )

    assert plan.idempotency_key == repeated.idempotency_key
    assert plan.quarantine_table == "operations.quarantine_forecast_training_view"
    assert "point_in_time_boundaries" in plan.checks
    assert "data_quality_threshold" in plan.checks


def test_backfill_plan_rejects_empty_or_invalid_window() -> None:
    with pytest.raises(OpsPlanError, match="window_start"):
        build_backfill_plan(
            environment="dev",
            job_type="model-ready-backfill",
            source_snapshot_id="txn-20260627",
            target_view="forecast_training_view",
            window_start="2026-06-28T00:00:00Z",
            window_end="2026-06-01T00:00:00Z",
        )


def test_cli_writes_backfill_plan_json(tmp_path) -> None:
    output = tmp_path / "backfill-plan.json"

    exit_code = main(
        [
            "backfill-plan",
            "--environment",
            "dev",
            "--job-type",
            "model-ready-backfill",
            "--source-snapshot-id",
            "machine-20260627",
            "--target-view",
            "store_machine_timeseries_view",
            "--window-start",
            "2026-06-01T00:00:00Z",
            "--window-end",
            "2026-06-28T00:00:00Z",
            "--output",
            str(output),
        ]
    )

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert exit_code == 0
    assert payload["environment"] == "dev"
    assert payload["idempotency_key"].startswith("backfill:")
    assert payload["target_view"] == "store_machine_timeseries_view"


def test_native_matching_proposal_kind_is_reachable_with_companion_sql_hash() -> None:
    from hashlib import sha256
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0029")
    assert step.path == "infra/db/migrations/versions/0029_native_matching_proposal_authority_kind.py"
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000036_native_matching_proposal_authority_kind.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()
    alembic_assets = [asset for asset in step.assets if asset.role == "alembic"]
    assert len(alembic_assets) == 1
    assert alembic_assets[0].path == step.path
    assert alembic_assets[0].sha256 == sha256(Path(step.path).read_bytes()).hexdigest()

    scripts = ScriptDirectory.from_config(Config("infra/db/migrations/alembic.ini"))
    assert scripts.get_revision("0029").down_revision == "0028"
    assert [revision.revision for revision in scripts.iterate_revisions("0029", "0028")] == ["0029"]


def test_brand_transfer_observations_ddl_is_reachable_with_companion_sql_hash() -> None:
    from hashlib import sha256
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0030")
    assert step.path == "infra/db/migrations/versions/0030_brand_transfer_observations.py"
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000037_brand_transfer_observations.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()
    alembic_assets = [asset for asset in step.assets if asset.role == "alembic"]
    assert len(alembic_assets) == 1
    assert alembic_assets[0].path == step.path
    assert alembic_assets[0].sha256 == sha256(Path(step.path).read_bytes()).hexdigest()

    scripts = ScriptDirectory.from_config(Config("infra/db/migrations/alembic.ini"))
    assert scripts.get_revision("0030").down_revision == "0029"
    assert [revision.revision for revision in scripts.iterate_revisions("0030", "0029")] == ["0030"]


def test_store_format_conversions_ddl_is_reachable_from_alembic_head() -> None:
    from hashlib import sha256
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0031")
    assert step.path == "infra/db/migrations/versions/0031_store_format_conversions.py"
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000038_store_format_conversions.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()
    alembic_assets = [asset for asset in step.assets if asset.role == "alembic"]
    assert len(alembic_assets) == 1
    assert alembic_assets[0].path == step.path
    assert alembic_assets[0].sha256 == sha256(Path(step.path).read_bytes()).hexdigest()

    scripts = ScriptDirectory.from_config(Config("infra/db/migrations/alembic.ini"))
    assert len(scripts.get_heads()) == 1
    assert scripts.get_revision("0031").down_revision == "0030"
    assert [revision.revision for revision in scripts.iterate_revisions("0031", "0029")] == [
        "0031",
        "0030",
    ]
    assert "0031" in [revision.revision for revision in scripts.iterate_revisions("head", "0029")]


def test_core_store_leases_ddl_is_reachable_with_companion_sql_hash() -> None:
    """ODP-NET002-LEASE-IMPLEMENTATION-001: 0032 store/candidate lease DDL reachability."""
    from hashlib import sha256
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0032")
    assert step.path == "infra/db/migrations/versions/0032_core_store_leases.py"
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000039_core_store_leases.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()
    alembic_assets = [asset for asset in step.assets if asset.role == "alembic"]
    assert len(alembic_assets) == 1
    assert alembic_assets[0].path == step.path
    assert alembic_assets[0].sha256 == sha256(Path(step.path).read_bytes()).hexdigest()

    scripts = ScriptDirectory.from_config(Config("infra/db/migrations/alembic.ini"))
    assert scripts.get_revision("0032").down_revision == "0031"
    assert "0032" in [revision.revision for revision in scripts.iterate_revisions("head", "0031")]


def test_store_opening_lineage_ddl_is_reachable_with_companion_sql_hash() -> None:
    """ODP-STORE-OPENING-LINEAGE-MIGRATION-261208: 000010 was referenced by no revision."""
    from hashlib import sha256
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0033")
    assert step.path == "infra/db/migrations/versions/0033_store_opening_authority_lineage.py"
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000010_store_opening_authority_lineage.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()
    alembic_assets = [asset for asset in step.assets if asset.role == "alembic"]
    assert len(alembic_assets) == 1
    assert alembic_assets[0].sha256 == sha256(Path(step.path).read_bytes()).hexdigest()
    # Exactly one revision applies 000010; it is not a second definition.
    assert [
        other.revision
        for other in plan.steps
        if any(asset.path == assets[0].path for asset in other.assets)
    ] == ["0033"]
    sql_text = Path(assets[0].path).read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS data_plane." not in sql_text
    assert "CREATE TABLE IF NOT EXISTS intake.source_" not in sql_text

    scripts = ScriptDirectory.from_config(Config("infra/db/migrations/alembic.ini"))
    assert scripts.get_revision("0033").down_revision == "0032"
    # 0033 stays on the single linear chain to head.
    assert scripts.get_heads() == ["0036"]
    assert [revision.revision for revision in scripts.iterate_revisions("head", "0032")] == [
        "0036", "0035", "0034", "0033"]


def test_native_intake_source_freshness_ddl_is_reachable_with_companion_sql_hash() -> None:
    """ODP-INTAKE-CANONICAL-FRESHNESS-261221: 0035 versioned source freshness policy."""
    from hashlib import sha256
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0035")
    assert step.path == "infra/db/migrations/versions/0035_native_intake_source_freshness.py"
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000041_native_intake_source_freshness.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()
    assert Path(assets[0].path).read_bytes() == Path(
        "docs/data/ODAY_PLUS_ASSISTED_LISTING_INTAKE_SOURCE_FRESHNESS_PATCH.sql").read_bytes()

    scripts = ScriptDirectory.from_config(Config("infra/db/migrations/alembic.ini"))
    assert scripts.get_revision("0035").down_revision == "0034"


def test_intake_source_freshness_periods_are_the_single_head_with_companion_sql_hash() -> None:
    """ODP-INTAKE-SOURCE-FRESHNESS-POLICY-261224: 0036 declares the decided periods."""
    from hashlib import sha256
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    plan = build_migration_plan(environment="dev")
    step = next(step for step in plan.steps if step.revision == "0036")
    assert step.path == "infra/db/migrations/versions/0036_intake_source_freshness_policy.py"
    assets = [asset for asset in step.assets if asset.role == "sql"]
    assert len(assets) == 1
    assert assets[0].path == "infra/db/migrations/000042_intake_source_freshness_policy.sql"
    assert assets[0].sha256 == sha256(Path(assets[0].path).read_bytes()).hexdigest()

    scripts = ScriptDirectory.from_config(Config("infra/db/migrations/alembic.ini"))
    assert scripts.get_heads() == ["0036"]
    assert scripts.get_revision("0036").down_revision == "0035"
    assert [revision.revision for revision in scripts.iterate_revisions("head", "0034")] == ["0036", "0035"]
