"""End-to-end integration tests for brand-transfer observations, freshness, and SiteScore.

Task: ODP-BRAND-TRANSFER-IMPLEMENTATION-001

NOTE ON VALIDATION SCOPE:
Per the 2026-12-01 owner decision, this suite exercises the full production code
path on clearly labeled deterministic SIMULATED observations stored under
``docs/evidence/human-decisions/ODP-BRAND-TRANSFER-IMPLEMENTATION-001/simulated_brand_transfer_observations.json``,
plus parity verification with ``data_origin="measured"`` payloads. Passing this
suite validates engineering behavior on simulated inputs only — NOT real-data or
live external source validation.
"""

from __future__ import annotations

import json
import threading
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from models.shared_ml.output_contracts import SITESCORE_OUTPUT_TRANSFORM
from models.shared_ml.production_runtime import ModelInferenceResult
from models.shared_ml.registry import ModelAlias, ModelStage, ModelVersion
from models.shared_ml.scoring_binding import ModelBinding
from modules.listing.application.intake_score_delivery import ScoreAttempt
from modules.sitescore import (
    BRAND_TRANSFER_CONTRACT_VERSION,
    SIMULATED_VALIDATION_NOTICE,
    SITESCORE_FEATURE_VERSION,
    BrandTransferDataOrigin,
    BrandTransferFeatureResolver,
    BrandTransferIngestionError,
    BrandTransferIngestionService,
    BrandTransferObservation,
    BrandTransferPolicy,
    BrandTransferState,
    SiteScoreFeatureInput,
    SiteScoreRecommendation,
    SiteScoreReportService,
    SiteScoreScoringWorker,
    run_sitescore_batch_score,
    run_sitescore_reports,
    score_site,
)
from modules.sitescore.domain.brand_transfer import (
    compute_data_quality_score,
    compute_transfer_confidence,
    evaluate_brand_transfer_observation,
)
from modules.sitescore.domain.scoring import to_sitescore_model_row
from shared.domain import Brand, Store, Tenant
from shared.infrastructure.persistence import (
    DurableBrandRepository,
    DurableBrandTransferObservationRepository,
    DurableSiteScoreRepository,
    DurableStoreRepository,
    DurableTenantRepository,
    SqliteDocumentStore,
    SqliteEngine,
    build_persistence,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SIMULATED_DATASET_PATH = (
    REPO_ROOT
    / "docs"
    / "evidence"
    / "human-decisions"
    / "ODP-BRAND-TRANSFER-IMPLEMENTATION-001"
    / "simulated_brand_transfer_observations.json"
)

TENANT_A = "11111111-1111-4111-8111-111111111111"
TENANT_B = "22222222-2222-4222-8222-222222222222"

BRAND_COMP_A = "aaaa0001-0000-4000-8000-000000000001"
BRAND_EXT_A = "aaaa0002-0000-4000-8000-000000000002"
BRAND_OWNED_A = "bbbb0001-0000-4000-8000-000000000001"

BRAND_COMP_B = "cccc0001-0000-4000-8000-000000000001"
BRAND_FRANCHISE_B = "dddd0001-0000-4000-8000-000000000001"

AS_OF = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

CELL_HIGH = "8926308280fffff"
CELL_MODERATE = "8926308281fffff"
CELL_MULTI = "8926308282fffff"
CELL_OBSERVED_ZERO = "8926308283fffff"
CELL_STALE = "8926308284fffff"
CELL_INSUFFICIENT_SAMPLE = "8926308285fffff"
CELL_MISSING_RATIO = "8926308286fffff"
CELL_ABSENT = "8926308289fffff"


def _seed_tenants_and_brands(engine: SqliteEngine) -> DurableBrandRepository:
    tenants = DurableTenantRepository(engine)
    tenants.save_tenant(Tenant(tenant_id=TENANT_A, tenant_name="Simulated Tenant A"))
    tenants.save_tenant(Tenant(tenant_id=TENANT_B, tenant_name="Simulated Tenant B"))

    brands = DurableBrandRepository(engine)
    brands.save_brand(
        Brand(
            brand_id=BRAND_COMP_A,
            tenant_id=TENANT_A,
            brand_code="COMP_A",
            brand_name="Simulated Competitor A",
            brand_type="competitor",
            brand_capture_group="wash_competitors",
        )
    )
    brands.save_brand(
        Brand(
            brand_id=BRAND_EXT_A,
            tenant_id=TENANT_A,
            brand_code="EXT_A",
            brand_name="Simulated External A",
            brand_type="external",
            brand_capture_group="adjacent_retail",
        )
    )
    brands.save_brand(
        Brand(
            brand_id=BRAND_OWNED_A,
            tenant_id=TENANT_A,
            brand_code="ODAY_A",
            brand_name="ODay Owned A",
            brand_type="owned",
            brand_capture_group="oday_core",
        )
    )
    brands.save_brand(
        Brand(
            brand_id=BRAND_COMP_B,
            tenant_id=TENANT_B,
            brand_code="COMP_B",
            brand_name="Simulated Competitor B",
            brand_type="competitor",
            brand_capture_group="wash_competitors",
        )
    )
    brands.save_brand(
        Brand(
            brand_id=BRAND_FRANCHISE_B,
            tenant_id=TENANT_B,
            brand_code="ODAY_B",
            brand_name="ODay Franchise B",
            brand_type="franchise",
            brand_capture_group="oday_franchise",
        )
    )
    return brands


def _seed_format_store(
    engine: Any,
    *,
    store_id: str,
    brand_id: str,
    tenant_id: str = TENANT_A,
    store_format_code: str = "ODAY_G2",
    is_current: bool = True,
) -> None:
    DurableStoreRepository(engine).save_store(
        Store(
            store_id=store_id,
            tenant_id=tenant_id,
            brand_id=brand_id,
            store_name=f"Simulated store {store_id}",
            store_status="open",
            store_format_code=store_format_code,
            address_id=None,  # type: ignore[arg-type]
            effective_from=datetime(2026, 1, 1, tzinfo=UTC),
            effective_to=datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC),
            is_current=is_current,
        )
    )


def _base_feature(
    *,
    candidate_site_id: str,
    h3_index: str,
    tenant_id: str = TENANT_A,
    target_brand_id: str = BRAND_OWNED_A,
) -> SiteScoreFeatureInput:
    return SiteScoreFeatureInput(
        candidate_site_id=candidate_site_id,
        tenant_id=tenant_id,
        target_format_code="ODAY_G2",
        target_brand_id=target_brand_id,
        feature_snapshot_time=AS_OF,
        heat_zone_id=f"hz:{h3_index}",
        h3_index=h3_index,
        heat_zone_score=78.0,
        monthly_rent=95_000.0,
        area_ping=24.0,
        comparable_store_count=5,
        comparable_monthly_revenue_p50=420_000.0,
        buildout_capex=2_400_000.0,
        gross_margin_ratio=0.58,
        average_confidence=0.90,
        data_quality_score=0.92,
        source_snapshot_ids=("listing-sim-001",),
    )


def test_simulated_dataset_ingests_durably_survives_restart_and_drives_counterfactual_sitescore(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "brand_transfer.sqlite3"
    engine = SqliteEngine(db_path)
    try:
        brands = _seed_tenants_and_brands(engine)
        obs_repo = DurableBrandTransferObservationRepository(engine)
        ingestion = BrandTransferIngestionService(obs_repo, brands)

        receipt = ingestion.ingest_file(
            SIMULATED_DATASET_PATH,
            pipeline_run_id="sim-run-2026-12-01",
            ingested_at=AS_OF,
        )
        assert receipt.ingested_count == 9
        assert receipt.pipeline_run_id == "sim-run-2026-12-01"
        assert receipt.data_origins == (BrandTransferDataOrigin.SIMULATED.value,)
        assert receipt.simulated_notice == SIMULATED_VALIDATION_NOTICE

        # Idempotent re-ingestion must not duplicate records.
        replay_receipt = ingestion.ingest_file(
            SIMULATED_DATASET_PATH,
            pipeline_run_id="sim-run-2026-12-01-replay",
            ingested_at=AS_OF,
        )
        assert replay_receipt.ingested_count == 9
        assert len(obs_repo.list_observations(tenant_id=TENANT_A)) == 8
        assert len(obs_repo.list_observations(tenant_id=TENANT_B)) == 1
    finally:
        engine.close()

    # Re-open SQLite DB from disk to prove durable restart survival.
    reopened = SqliteEngine(db_path)
    try:
        brands_after = DurableBrandRepository(reopened)
        obs_repo_after = DurableBrandTransferObservationRepository(reopened)
        sitescore_repo = DurableSiteScoreRepository(SqliteDocumentStore(reopened))
        resolver = BrandTransferFeatureResolver(obs_repo_after, brands_after)
        service = SiteScoreReportService(
            repository=sitescore_repo,
            require_production_model=False,
            brand_transfer_resolver=resolver,
        )

        reports = service.score_candidates(
            [
                _base_feature(candidate_site_id="CS-HIGH", h3_index=CELL_HIGH),
                _base_feature(candidate_site_id="CS-MOD", h3_index=CELL_MODERATE),
                _base_feature(candidate_site_id="CS-MULTI", h3_index=CELL_MULTI),
                _base_feature(candidate_site_id="CS-ZERO", h3_index=CELL_OBSERVED_ZERO),
                _base_feature(candidate_site_id="CS-ABSENT", h3_index=CELL_ABSENT),
            ],
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )
        by_id = {report.candidate_site_id: report for report in reports}

        high = by_id["CS-HIGH"]
        mod = by_id["CS-MOD"]
        multi = by_id["CS-MULTI"]
        zero = by_id["CS-ZERO"]
        absent = by_id["CS-ABSENT"]

        # Counterfactual sensitivity: higher transfer ratio -> higher revenue, faster payback.
        assert high.brand_transfer_state == BrandTransferState.VALID.value
        assert high.brand_transfer_ratio == pytest.approx(0.32)
        assert mod.brand_transfer_ratio == pytest.approx(0.12)
        assert multi.brand_transfer_ratio == pytest.approx((0.25 * 200 + 0.05 * 100) / 300, abs=1e-5)
        assert zero.brand_transfer_state == BrandTransferState.OBSERVED_ZERO.value
        assert zero.brand_transfer_ratio == 0.0

        assert high.m12.p50 > multi.m12.p50 > mod.m12.p50 > zero.m12.p50
        assert high.payback_p50_months < multi.payback_p50_months < mod.payback_p50_months < zero.payback_p50_months
        assert high.rent_reasonableness > mod.rent_reasonableness > zero.rent_reasonableness

        # Observed zero is a valid measurement: same revenue base as absent,
        # but strictly higher confidence and NO unmodelled warning.
        assert zero.m12.p50 == absent.m12.p50
        assert zero.confidence > absent.confidence
        assert "unmodelled_brand_transfer" not in zero.warnings
        assert "unmodelled_brand_transfer" not in zero.key_negative_factors
        assert "unmodelled_brand_transfer" in absent.warnings
        assert "unmodelled_brand_transfer" in absent.key_negative_factors
        assert absent.brand_transfer_ratio is None

        # Simulated inputs are explicitly disclosed and never eligible for training.
        for sim_report in (high, mod, multi, zero):
            assert sim_report.brand_transfer_data_origin == BrandTransferDataOrigin.SIMULATED.value
            assert sim_report.brand_transfer_simulated_notice == SIMULATED_VALIDATION_NOTICE
            assert "brand_transfer_simulated_input" in sim_report.warnings
            assert sim_report.to_dict()["brand_transfer_simulated_notice"] == SIMULATED_VALIDATION_NOTICE
            assert sim_report.to_summary_dict()["brandTransferDataOrigin"] == "simulated"
            assert any(sid.startswith("brand-transfer:") for sid in sim_report.source_snapshot_ids)

        # Positive factor emitted for strong transfer signal.
        assert "positive_brand_transfer_signal" in high.key_positive_factors
        assert "positive_brand_transfer_signal" not in zero.key_positive_factors

        # Persisted observations never default confidence or data_quality_score to 1.0.
        stored_high = obs_repo_after.get_observation(
            "10000000-0000-4000-8000-000000000001", tenant_id=TENANT_A
        )
        assert stored_high is not None
        assert stored_high.confidence is not None and 0.0 < stored_high.confidence < 1.0
        assert stored_high.data_quality_score is not None and 0.0 < stored_high.data_quality_score < 1.0
        assert stored_high.source_sha is not None and stored_high.source_sha.startswith("sha256:")
    finally:
        reopened.close()


def test_four_data_absence_states_are_distinct_and_fail_closed(tmp_path: Path) -> None:
    db_path = tmp_path / "absence_states.sqlite3"
    engine = SqliteEngine(db_path)
    try:
        brands = _seed_tenants_and_brands(engine)
        obs_repo = DurableBrandTransferObservationRepository(engine)
        BrandTransferIngestionService(obs_repo, brands).ingest_file(
            SIMULATED_DATASET_PATH,
            pipeline_run_id="sim-absence-check",
            ingested_at=AS_OF,
        )
        resolver = BrandTransferFeatureResolver(obs_repo, brands)

        eval_zero = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_OBSERVED_ZERO,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        eval_stale = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_STALE,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        eval_low_sample = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_INSUFFICIENT_SAMPLE,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        eval_missing_ratio = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_MISSING_RATIO,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        eval_absent = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_ABSENT,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )

        # 1. observed_zero: eligible valid zero with positive sample-derived confidence.
        assert eval_zero.state is BrandTransferState.OBSERVED_ZERO
        assert eval_zero.is_scoring_eligible is True
        assert eval_zero.transfer_ratio == 0.0
        assert eval_zero.confidence is not None and 0.0 < eval_zero.confidence < 1.0

        # 2. stale: freshness_days > 90 -> excluded from scoring; ratio never leaks.
        assert eval_stale.state is BrandTransferState.STALE
        assert eval_stale.is_scoring_eligible is False
        assert eval_stale.freshness_days == 152
        assert eval_stale.transfer_ratio is None
        assert eval_stale.confidence is None
        assert eval_stale.exclusion_reason == "stale_brand_transfer_observation"

        # 3. insufficient_sample: sample_size 11 < 30 -> excluded; confidence null.
        assert eval_low_sample.state is BrandTransferState.INSUFFICIENT_SAMPLE
        assert eval_low_sample.is_scoring_eligible is False
        assert eval_low_sample.transfer_ratio is None
        assert eval_low_sample.confidence is None
        assert eval_low_sample.exclusion_reason == "insufficient_brand_transfer_sample"

        # 4. missing (null ratio & absent cell): excluded; never coerced to 0.0 or 0.15.
        assert eval_missing_ratio.state is BrandTransferState.MISSING
        assert eval_missing_ratio.is_scoring_eligible is False
        assert eval_missing_ratio.transfer_ratio is None
        assert eval_absent.state is BrandTransferState.MISSING
        assert eval_absent.is_scoring_eligible is False
        assert eval_absent.transfer_ratio is None

        # Score each state through SiteScore: none of stale/insufficient/missing
        # may inject synthetic 0.15 or leak their raw ratio (0.40 / 0.45) into revenue.
        service = SiteScoreReportService(
            require_production_model=False,
            brand_transfer_resolver=resolver,
        )
        reports = {
            r.candidate_site_id: r
            for r in service.score_candidates(
                [
                    _base_feature(candidate_site_id="ZERO", h3_index=CELL_OBSERVED_ZERO),
                    _base_feature(candidate_site_id="STALE", h3_index=CELL_STALE),
                    _base_feature(candidate_site_id="LOW_N", h3_index=CELL_INSUFFICIENT_SAMPLE),
                    _base_feature(candidate_site_id="NULL_R", h3_index=CELL_MISSING_RATIO),
                    _base_feature(candidate_site_id="ABSENT", h3_index=CELL_ABSENT),
                ],
                prediction_origin_time=AS_OF,
                scored_at=AS_OF,
            )
        }
        baseline_m12 = reports["ZERO"].m12.p50
        for key in ("STALE", "LOW_N", "NULL_R", "ABSENT"):
            assert reports[key].m12.p50 == baseline_m12
            assert reports[key].brand_transfer_ratio is None
            assert reports[key].confidence < reports["ZERO"].confidence
            assert reports[key].confidence < 1.0

        assert "stale_brand_transfer_observation" in reports["STALE"].warnings
        assert "stale_brand_transfer_observation" in reports["STALE"].key_negative_factors
        assert "insufficient_brand_transfer_sample" in reports["LOW_N"].warnings
        assert "insufficient_brand_transfer_sample" in reports["LOW_N"].key_negative_factors
        assert "unmodelled_brand_transfer" in reports["NULL_R"].warnings
        assert "unmodelled_brand_transfer" in reports["ABSENT"].warnings
    finally:
        engine.close()


def test_tenant_isolation_and_brand_classification_binding(tmp_path: Path) -> None:
    db_path = tmp_path / "isolation_and_classification.sqlite3"
    engine = SqliteEngine(db_path)
    try:
        brands = _seed_tenants_and_brands(engine)
        obs_repo = DurableBrandTransferObservationRepository(engine)
        ingestion = BrandTransferIngestionService(obs_repo, brands)
        ingestion.ingest_file(SIMULATED_DATASET_PATH, ingested_at=AS_OF)

        resolver = BrandTransferFeatureResolver(obs_repo, brands)

        # Same geo_cell_id (CELL_HIGH) has ratio 0.32 for Tenant A and 0.85 for Tenant B.
        eval_a = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_HIGH,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        eval_b = resolver.evaluate_for_site(
            tenant_id=TENANT_B,
            geo_cell_id=CELL_HIGH,
            target_brand_id=BRAND_FRANCHISE_B,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        assert eval_a.transfer_ratio == pytest.approx(0.32)
        assert eval_b.transfer_ratio == pytest.approx(0.85)
        assert obs_repo.get_observation(
            "20000000-0000-4000-8000-000000000001", tenant_id=TENANT_A
        ) is None

        # Cross-tenant brand reference MUST fail closed at ingestion.
        with pytest.raises(BrandTransferIngestionError, match="BRAND_TRANSFER_TENANT_MISMATCH"):
            ingestion.ingest_records(
                [
                    {
                        "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                        "observation_id": "30000000-0000-4000-8000-000000000001",
                        "tenant_id": TENANT_A,
                        "source_brand_id": BRAND_COMP_B,  # belongs to TENANT_B
                        "target_brand_id": BRAND_OWNED_A,
                        "source_brand_type": "competitor",
                        "target_brand_type": "owned",
                        "observation_window_start": "2026-10-16",
                        "observation_window_end": "2026-11-15",
                        "geo_cell_id": CELL_HIGH,
                        "transfer_ratio": 0.2,
                        "sample_size": 100,
                        "measurement_method": "receipt_panel",
                        "source_reference": "simulated://cross-tenant-attempt",
                        "source_custodian": "test",
                        "ingested_at": AS_OF.isoformat(),
                        "data_origin": "simulated",
                    }
                ]
            )

        # Classification mismatch at ingestion MUST fail closed.
        with pytest.raises(
            BrandTransferIngestionError, match="BRAND_TRANSFER_CLASSIFICATION_MISMATCH"
        ):
            ingestion.ingest_records(
                [
                    {
                        "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                        "observation_id": "30000000-0000-4000-8000-000000000002",
                        "tenant_id": TENANT_A,
                        "source_brand_id": BRAND_COMP_A,
                        "target_brand_id": BRAND_OWNED_A,
                        "source_brand_type": "owned",  # core.brands says 'competitor'
                        "target_brand_type": "owned",
                        "observation_window_start": "2026-10-16",
                        "observation_window_end": "2026-11-15",
                        "geo_cell_id": CELL_HIGH,
                        "transfer_ratio": 0.2,
                        "sample_size": 100,
                        "measurement_method": "receipt_panel",
                        "source_reference": "simulated://classification-mismatch",
                        "source_custodian": "test",
                        "ingested_at": AS_OF.isoformat(),
                        "data_origin": "simulated",
                    }
                ]
            )

        # If a brand's classification in core.brands drifts after ingestion,
        # live evaluation MUST detect it and fail closed as INVALID_CLASSIFICATION.
        drifted = replace(brands.get_brand(BRAND_COMP_A), brand_type="owned")
        brands.save_brand(drifted)
        eval_drifted = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_HIGH,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        assert eval_drifted.state is BrandTransferState.INVALID_CLASSIFICATION
        assert eval_drifted.is_scoring_eligible is False
        assert eval_drifted.transfer_ratio is None
        assert eval_drifted.exclusion_reason == "source_brand_classification_mismatch"

        enriched_drifted, _ = resolver.enrich_feature(
            _base_feature(candidate_site_id="CS-DRIFT", h3_index=CELL_HIGH),
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
        )
        drifted_report = score_site(enriched_drifted, prediction_origin_time=AS_OF, scored_at=AS_OF)
        assert drifted_report.brand_transfer_state == BrandTransferState.INVALID_CLASSIFICATION.value
        assert drifted_report.brand_transfer_ratio is None
        assert "invalid_brand_transfer_classification" in drifted_report.warnings
    finally:
        engine.close()


def test_real_measured_data_replaces_simulated_through_same_code_path(tmp_path: Path) -> None:
    """Swapping in real measured records uses the exact same pipeline with zero code changes."""
    bundle = build_persistence(mode="durable", db_path=tmp_path / "factory.sqlite3")
    try:
        assert bundle.brand_transfer_repository is not None
        bundle.tenant_repository.save_tenant(
            Tenant(tenant_id=TENANT_A, tenant_name="Measured Parity Tenant")
        )
        bundle.brand_repository.save_brand(
            Brand(
                brand_id=BRAND_COMP_A,
                tenant_id=TENANT_A,
                brand_code="COMP_REAL",
                brand_name="Competitor Brand",
                brand_type="competitor",
            )
        )
        bundle.brand_repository.save_brand(
            Brand(
                brand_id=BRAND_OWNED_A,
                tenant_id=TENANT_A,
                brand_code="ODAY_REAL",
                brand_name="ODay Brand",
                brand_type="owned",
            )
        )

        ingestion = BrandTransferIngestionService(
            bundle.brand_transfer_repository,
            bundle.brand_repository,
        )
        measured_receipt = ingestion.ingest_records(
            [
                {
                    "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                    "observation_id": "40000000-0000-4000-8000-000000000001",
                    "tenant_id": TENANT_A,
                    "source_brand_id": BRAND_COMP_A,
                    "target_brand_id": BRAND_OWNED_A,
                    "source_brand_type": "competitor",
                    "target_brand_type": "owned",
                    "observation_period": {
                        "start": "2026-10-16",
                        "end": "2026-11-15",
                        "granularity": "monthly",
                    },
                    "geography": {"geo_cell_id": CELL_HIGH, "location_type": "urban"},
                    "transfer_metrics": {
                        "transfer_volume": 60,
                        "denominator_count": 300,
                        "sample_size": 300,
                        "min_sample_size": 30,
                        "measurement_method": "loyalty_crossover",
                    },
                    "lineage": {
                        "source_reference": "provider://future-h03-contract/v1/2026-11",
                        "source_custodian": "Future H03 Source Owner",
                        "ingested_at": "2026-11-16T00:00:00Z",
                        "data_origin": "measured",
                    },
                }
            ],
            pipeline_run_id="measured-parity-run",
            ingested_at=AS_OF,
        )
        assert measured_receipt.data_origins == (BrandTransferDataOrigin.MEASURED.value,)
        assert measured_receipt.simulated_notice is None

        resolver = BrandTransferFeatureResolver(
            bundle.brand_transfer_repository,
            bundle.brand_repository,
        )
        eval_measured = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_HIGH,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        assert eval_measured.state is BrandTransferState.VALID
        assert eval_measured.is_scoring_eligible is True
        assert eval_measured.is_training_eligible is True
        assert eval_measured.transfer_ratio == pytest.approx(0.2)
        assert eval_measured.data_origin == BrandTransferDataOrigin.MEASURED.value
        assert eval_measured.simulated_notice is None

        service = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            require_production_model=False,
            brand_transfer_resolver=resolver,
        )
        report = service.score_candidates(
            [_base_feature(candidate_site_id="CS-MEASURED-PARITY", h3_index=CELL_HIGH)],
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )[0]
        assert report.brand_transfer_state == BrandTransferState.VALID.value
        assert report.brand_transfer_ratio == pytest.approx(0.2)
        assert report.brand_transfer_data_origin == BrandTransferDataOrigin.MEASURED.value
        assert report.brand_transfer_simulated_notice is None
        assert "brand_transfer_simulated_input" not in report.warnings
        assert SIMULATED_VALIDATION_NOTICE not in report.key_negative_factors
        assert report.recommendation is SiteScoreRecommendation.GO
    finally:
        bundle.engine.close()


def test_point_in_time_contract_and_anti_default_invariants() -> None:
    # Self-transfer is rejected by the contract.
    with pytest.raises(ValueError, match="source_brand_id must differ"):
        BrandTransferObservation(
            observation_id="50000000-0000-4000-8000-000000000001",
            tenant_id=TENANT_A,
            source_brand_id=BRAND_OWNED_A,
            target_brand_id=BRAND_OWNED_A,
            source_brand_type="owned",
            target_brand_type="owned",
            observation_window_start=date(2026, 10, 16),
            observation_window_end=date(2026, 11, 15),
            geo_cell_id=CELL_HIGH,
            measurement_method="receipt_panel",
            source_reference="simulated://self-transfer",
            source_custodian="test",
            ingested_at=AS_OF,
            transfer_ratio=0.1,
            sample_size=100,
            data_origin="simulated",
        )

    # Confidence and data quality are strictly sample/recency-derived and never hardcoded 1.0.
    assert compute_transfer_confidence(29, 0.20, min_sample_size=30) is None
    conf_small = compute_transfer_confidence(40, 0.20, min_sample_size=30)
    conf_large = compute_transfer_confidence(500, 0.20, min_sample_size=30)
    assert conf_small is not None and conf_large is not None
    assert 0.0 < conf_small < conf_large < 1.0

    dq_fresh = compute_data_quality_score(200, 5, 90, "loyalty_crossover")
    dq_aging = compute_data_quality_score(200, 70, 90, "loyalty_crossover")
    assert dq_fresh is not None and dq_aging is not None
    assert 0.0 < dq_aging < dq_fresh < 1.0

    # Point-in-time safety: future observation is never used at an earlier as_of.
    obs = BrandTransferObservation(
        observation_id="50000000-0000-4000-8000-000000000002",
        tenant_id=TENANT_A,
        source_brand_id=BRAND_COMP_A,
        target_brand_id=BRAND_OWNED_A,
        source_brand_type="competitor",
        target_brand_type="owned",
        observation_window_start=date(2026, 10, 16),
        observation_window_end=date(2026, 11, 15),
        geo_cell_id=CELL_HIGH,
        measurement_method="receipt_panel",
        source_reference="simulated://pit-check",
        source_custodian="test",
        ingested_at=datetime(2026, 11, 16, 0, 0, tzinfo=UTC),
        transfer_ratio=0.25,
        sample_size=200,
        data_origin="simulated",
    )
    too_early = evaluate_brand_transfer_observation(
        obs,
        as_of=datetime(2026, 11, 10, 0, 0, tzinfo=UTC),
        policy=BrandTransferPolicy(),
    )
    assert too_early.is_scoring_eligible is False
    assert too_early.transfer_ratio is None
    assert too_early.exclusion_reason == "future_brand_transfer_observation"

    # Direct caller cannot smuggle contradictory valid state without confidence.
    contradictory = replace(
        _base_feature(candidate_site_id="CS-BAD-DIRECT", h3_index=CELL_HIGH),
        brand_transfer_state=BrandTransferState.VALID.value,
        brand_transfer_ratio=0.5,
        brand_transfer_confidence=None,
    )
    bad_report = score_site(contradictory, prediction_origin_time=AS_OF, scored_at=AS_OF)
    assert bad_report.brand_transfer_state == BrandTransferState.INSUFFICIENT_SAMPLE.value
    assert bad_report.brand_transfer_ratio is None
    assert "insufficient_brand_transfer_sample" in bad_report.warnings


class _OfflineSiteScoreRuntimeStub:
    """Offline production runtime stub for counterfactual SiteScore verification."""

    def __init__(
        self,
        *,
        now: datetime,
        native_brand_transfer: bool = False,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.native_brand_transfer = native_brand_transfer
        model = ModelVersion(
            model_name="sitescore",
            version="offline-stub-2026.12.01",
            artifact_uri="gs://oday-models/sitescore/offline-stub.zip",
            dataset_snapshot_id="training-offline-stub-001",
            feature_schema_version=SITESCORE_FEATURE_VERSION,
            label_version="mature-revenue-v3",
            metrics={"mae": 8200.0},
            stage=ModelStage.PRODUCTION,
            aliases=frozenset({ModelAlias.PRODUCTION}),
            run_id="mlflow-run-offline-stub",
            git_sha="abc1234",
            approved_by="offline-test-fixture",
            approved_at=now,
        )
        self.binding = ModelBinding.from_model_version(
            "sitescore",
            model,
            artifact_sha256="sha256:" + ("b" * 64),
            engine="lightgbm.LGBMRegressor",
            mlflow_run_id="mlflow-run-offline-stub",
        )

    def infer(self, **kwargs: Any) -> ModelInferenceResult:
        self.calls.append(kwargs)
        rows = kwargs["rows"]
        if self.native_brand_transfer:
            point = tuple(
                315_000.0 * (1.0 + 0.25 * float(row.get("brand_transfer_ratio") or 0.0))
                for row in rows
            )
            lower = tuple(
                270_000.0 * (1.0 + 0.25 * float(row.get("brand_transfer_ratio") or 0.0))
                for row in rows
            )
            upper = tuple(
                360_000.0 * (1.0 + 0.25 * float(row.get("brand_transfer_ratio") or 0.0))
                for row in rows
            )
            metadata: dict[str, Any] = {
                "output_transform": dict(SITESCORE_OUTPUT_TRANSFORM),
                "feature_columns": ["tenant_id", "h3_index", "brand_transfer_ratio"],
            }
        else:
            count = len(rows)
            point = (315_000.0,) * count
            lower = (270_000.0,) * count
            upper = (360_000.0,) * count
            metadata = {"output_transform": dict(SITESCORE_OUTPUT_TRANSFORM)}
        return ModelInferenceResult(
            binding=self.binding,
            point=point,
            lower=lower,
            upper=upper,
            engine="lightgbm.LGBMRegressor",
            artifact_sha256="sha256:" + ("b" * 64),
            model_metadata=metadata,
        )


def _v2_production_feature(
    *,
    candidate_site_id: str,
    h3_index: str,
    now: datetime,
    tenant_id: str = TENANT_A,
    target_brand_id: str = BRAND_OWNED_A,
) -> dict[str, Any]:
    return {
        "candidate_site_id": candidate_site_id,
        "tenant_id": tenant_id,
        "target_format_code": "ODAY_G2",
        "target_brand_id": target_brand_id,
        "h3_index": h3_index,
        "heat_zone_id": f"hz:{h3_index}",
        "latitude": 25.033964,
        "longitude": 121.564468,
        "geocode_confidence": 0.98,
        "prior_90d_cell_net_revenue": 1_800_000.0,
        "prior_90d_cell_transaction_count": 720,
        "prior_90d_cell_store_count": 4,
        "heat_zone_score": 84.0,
        "monthly_rent": 52_000.0,
        "area_ping": 24.0,
        "comparable_store_count": 5,
        "buildout_capex": 1_800_000.0,
        "gross_margin_ratio": 0.65,
        "average_confidence": 0.90,
        "data_quality_score": 0.92,
        "feature_snapshot_time": now.isoformat(),
        "view_version": SITESCORE_FEATURE_VERSION,
        "source_snapshot_ids": ["listing-live-sim-001", "poi-live-sim-001"],
    }


def test_actual_sitescore_entrypoints_resolve_brand_transfer_without_manual_injection(
    tmp_path: Path,
) -> None:
    """Actual worker, helper, bundle, and API entry points resolve durable observations automatically."""
    from apps.api.app.routes.sitescore import SiteScoreScoreJobPayload, create_sitescore_router

    bundle = build_persistence(mode="durable", db_path=tmp_path / "actual_entry.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        ingestion = bundle.brand_transfer_ingestion_service()
        assert ingestion is not None
        ingestion.ingest_file(SIMULATED_DATASET_PATH, ingested_at=AS_OF)
        assert bundle.brand_transfer_resolver() is not None

        feature = _base_feature(candidate_site_id="CS-ENTRY-HIGH", h3_index=CELL_HIGH)

        # 1. Existing SiteScoreScoringWorker without manual brand_transfer_resolver injection.
        worker_result = SiteScoreScoringWorker(
            repository=bundle.sitescore_repository,
            require_production_model=False,
        ).run(features=[feature], prediction_origin_time=AS_OF)
        worker_report = worker_result.reports[0]
        assert worker_report.brand_transfer_state == BrandTransferState.VALID.value
        assert worker_report.brand_transfer_ratio == pytest.approx(0.32)

        # 2. run_sitescore_batch_score helper without manual resolver injection.
        batch_result = run_sitescore_batch_score(
            features=[feature],
            repository=bundle.sitescore_repository,
            prediction_origin_time=AS_OF,
            require_production_model=False,
        )
        assert batch_result.reports[0].brand_transfer_state == BrandTransferState.VALID.value
        assert batch_result.reports[0].brand_transfer_ratio == pytest.approx(0.32)

        # 3. run_sitescore_reports helper without manual resolver injection.
        helper_reports = run_sitescore_reports(
            [feature],
            repository=bundle.sitescore_repository,
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
            require_production_model=False,
        )
        assert helper_reports[0].brand_transfer_state == BrandTransferState.VALID.value
        assert helper_reports[0].brand_transfer_ratio == pytest.approx(0.32)

        # 4. Existing create_sitescore_router (/sitescore/score-jobs) without manual resolver injection.
        router = create_sitescore_router(
            repository=bundle.sitescore_repository,
            require_production_model=False,
            require_durable_jobs=False,
        )
        endpoint = next(
            route.endpoint
            for route in router.routes
            if getattr(route, "path", None) == "/sitescore/score-jobs"
        )
        req = SimpleNamespace(
            state=SimpleNamespace(correlation_id="corr-bt-entry", operator_principal=None),
            scope={},
        )
        api_payload = endpoint(
            SiteScoreScoreJobPayload(
                features=[
                    {
                        "candidate_site_id": "CS-API-HIGH",
                        "tenant_id": TENANT_A,
                        "target_brand_id": BRAND_OWNED_A,
                        "h3_index": CELL_HIGH,
                        "heat_zone_id": f"hz:{CELL_HIGH}",
                        "heat_zone_score": 78.0,
                        "monthly_rent": 95_000.0,
                        "area_ping": 24.0,
                        "comparable_store_count": 5,
                        "comparable_monthly_revenue_p50": 420_000.0,
                        "buildout_capex": 2_400_000.0,
                        "gross_margin_ratio": 0.58,
                        "average_confidence": 0.90,
                        "data_quality_score": 0.92,
                        "feature_snapshot_time": AS_OF.isoformat(),
                        "source_snapshot_ids": ["listing-sim-001"],
                    }
                ],
                prediction_origin_time=AS_OF.isoformat(),
            ),
            req,
            None,
        )
        assert api_payload["reports"][0]["brand_transfer_state"] == BrandTransferState.VALID.value
        assert api_payload["reports"][0]["brand_transfer_ratio"] == pytest.approx(0.32)

        # 5. Existing handle_intake_score worker handler without manual resolver injection.
        from modules.listing.domain.models import CandidateSiteDraft
        from modules.sitescore.application.intake_score_worker import handle_intake_score
        from shared.domain import AddressLocation, CandidateSite, Listing
        from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
        from shared.jobs.queue import JobRecord, JobStatus

        now_prod = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        recent_end = (now_prod - timedelta(days=10)).date()
        recent_start = recent_end - timedelta(days=30)
        ingestion.ingest_records(
            [
                {
                    "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                    "observation_id": "71000000-0000-4000-8000-000000000001",
                    "tenant_id": TENANT_A,
                    "source_brand_id": BRAND_COMP_A,
                    "target_brand_id": BRAND_OWNED_A,
                    "source_brand_type": "competitor",
                    "target_brand_type": "owned",
                    "observation_window_start": recent_start.isoformat(),
                    "observation_window_end": recent_end.isoformat(),
                    "geo_cell_id": CELL_HIGH,
                    "transfer_volume": 80,
                    "denominator_count": 250,
                    "sample_size": 250,
                    "measurement_method": "receipt_panel",
                    "source_reference": "simulated://intake-worker-entry",
                    "source_custodian": "SIMULATED",
                    "ingested_at": now_prod.isoformat(),
                    "data_origin": "simulated",
                }
            ],
            ingested_at=now_prod,
        )

        # The candidate records only its target format. The authoritative
        # format-to-brand binding is the tenant's current store master.
        _seed_format_store(bundle.engine, store_id="store-bt-owned-g2", brand_id=BRAND_OWNED_A)

        candidate_id = "CS-INTAKE-WORKER-HIGH"
        listing_repo = bundle.listing_repository_for_tenant(TENANT_A)
        assert listing_repo is not None
        listing_repo.save_candidate(
            CandidateSiteDraft(
                listing=Listing(
                    listing_id="listing-intake-bt-001",
                    source_id="manual",
                    source_listing_id="manual-intake-bt-001",
                    address_id="addr-intake-bt-001",
                    rent_amount=52_000.0,
                    area_ping=24.0,
                    tenant_id=TENANT_A,
                    snapshot_id="listing-intake-bt-snapshot-001",
                ),
                address=AddressLocation(
                    address_id="addr-intake-bt-001",
                    raw_address="Taipei Test Rd 1",
                    normalized_address="Taipei Test Rd 1",
                    latitude=25.033964,
                    longitude=121.564468,
                    geocode_confidence=0.98,
                    h3_res_9=CELL_HIGH,
                    tenant_id=TENANT_A,
                ),
                candidate_site=CandidateSite(
                    candidate_site_id=candidate_id,
                    listing_id="listing-intake-bt-001",
                    address_id="addr-intake-bt-001",
                    site_status="pending",
                    target_format_code="ODAY_G2",
                ),
                heat_zone_id=f"hz:{CELL_HIGH}",
                feature_snapshot_time=now_prod,
                prior_90d_cell_net_revenue=1_800_000.0,
                prior_90d_cell_transaction_count=720,
                prior_90d_cell_store_count=4,
            )
        )
        stored_draft = next(
            draft
            for draft in listing_repo.list_candidates()
            if draft.candidate_site.candidate_site_id == candidate_id
        )

        base_store = SqliteDocumentStore(bundle.engine)
        intake_bundle = replace(
            bundle,
            assisted_intake_store=SimpleNamespace(_engine=bundle.engine, _store=base_store),
        )
        intake_runtime = _OfflineSiteScoreRuntimeStub(now=now_prod, native_brand_transfer=False)
        # The real ScoreAttempt hydrates features through the canonical
        # candidate feature builder; nothing supplies target_brand_id by hand.
        attempt = ScoreAttempt(TENANT_A, candidate_id, now_prod, now_prod, {}, stored_draft)
        assert attempt.features[0].target_brand_id == ""
        committed: list[dict[str, Any]] = []
        failed: list[str] = []

        class _OfflineExecutionDelivery:
            model_admission = None

            def begin_attempt(self, _job: Any) -> Any:
                return attempt

            def commit_success(self, _job: Any, _attempt: Any, persist_fn: Any) -> None:
                with bundle.engine.transaction():
                    committed.append(persist_fn())

            def fail_attempt(self, _job: Any, _attempt: Any, *, error_code: str, retryable: bool) -> None:
                failed.append(f"{error_code}:{retryable}")

            def settle_cancelled_attempt(self, _job: Any, _attempt: Any) -> bool:
                return False

        job = JobRecord(
            job_id="81000000-0000-4000-8000-000000000001",
            job_type="sitescore.intake.score",
            payload={},
            status=JobStatus.RUNNING,
            correlation_id="corr-intake-bt-entry",
        )
        handle_intake_score(
            job,
            intake_bundle,
            model_runtime=intake_runtime,
            _execution_delivery=_OfflineExecutionDelivery(),
        )
        assert not failed
        assert len(committed) == 1
        scoped_reports = DurableSiteScoreRepository(
            TenantScopedDocumentStore(base_store, TENANT_A)
        )
        intake_report = scoped_reports.latest(candidate_id)
        assert intake_report is not None
        assert intake_report.brand_transfer_state == BrandTransferState.VALID.value
        assert intake_report.brand_transfer_ratio == pytest.approx(0.32)
        assert intake_report.m12.p50 == pytest.approx(round(106_531.25 * 1.08, 2))
        assert intake_runtime.calls[0]["rows"][0]["brand_transfer_ratio"] == pytest.approx(0.32)
    finally:
        bundle.engine.close()


def test_production_model_path_consumes_brand_transfer_counterfactually(
    tmp_path: Path,
) -> None:
    """Production model rows and model-backed reports consume eligible brand transfer monotonically."""
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    recent_end = (now - timedelta(days=10)).date()
    recent_start = recent_end - timedelta(days=30)
    stale_end = (now - timedelta(days=150)).date()
    stale_start = stale_end - timedelta(days=30)

    bundle = build_persistence(mode="durable", db_path=tmp_path / "prod_counterfactual.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        ingestion = bundle.brand_transfer_ingestion_service()
        assert ingestion is not None
        ingestion.ingest_records(
            [
                {
                    "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                    "observation_id": "70000000-0000-4000-8000-000000000001",
                    "tenant_id": TENANT_A,
                    "source_brand_id": BRAND_COMP_A,
                    "target_brand_id": BRAND_OWNED_A,
                    "source_brand_type": "competitor",
                    "target_brand_type": "owned",
                    "observation_window_start": recent_start.isoformat(),
                    "observation_window_end": recent_end.isoformat(),
                    "geo_cell_id": CELL_HIGH,
                    "transfer_volume": 80,
                    "denominator_count": 250,
                    "sample_size": 250,
                    "measurement_method": "receipt_panel",
                    "source_reference": "simulated://prod-counterfactual-high",
                    "source_custodian": "SIMULATED",
                    "ingested_at": now.isoformat(),
                    "data_origin": "simulated",
                },
                {
                    "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                    "observation_id": "70000000-0000-4000-8000-000000000002",
                    "tenant_id": TENANT_A,
                    "source_brand_id": BRAND_COMP_A,
                    "target_brand_id": BRAND_OWNED_A,
                    "source_brand_type": "competitor",
                    "target_brand_type": "owned",
                    "observation_window_start": recent_start.isoformat(),
                    "observation_window_end": recent_end.isoformat(),
                    "geo_cell_id": CELL_MODERATE,
                    "transfer_volume": 24,
                    "denominator_count": 200,
                    "sample_size": 200,
                    "measurement_method": "receipt_panel",
                    "source_reference": "simulated://prod-counterfactual-mod",
                    "source_custodian": "SIMULATED",
                    "ingested_at": now.isoformat(),
                    "data_origin": "simulated",
                },
                {
                    "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                    "observation_id": "70000000-0000-4000-8000-000000000003",
                    "tenant_id": TENANT_A,
                    "source_brand_id": BRAND_COMP_A,
                    "target_brand_id": BRAND_OWNED_A,
                    "source_brand_type": "competitor",
                    "target_brand_type": "owned",
                    "observation_window_start": recent_start.isoformat(),
                    "observation_window_end": recent_end.isoformat(),
                    "geo_cell_id": CELL_OBSERVED_ZERO,
                    "transfer_volume": 0,
                    "denominator_count": 160,
                    "sample_size": 160,
                    "measurement_method": "receipt_panel",
                    "source_reference": "simulated://prod-counterfactual-zero",
                    "source_custodian": "SIMULATED",
                    "ingested_at": now.isoformat(),
                    "data_origin": "simulated",
                },
                {
                    "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                    "observation_id": "70000000-0000-4000-8000-000000000004",
                    "tenant_id": TENANT_A,
                    "source_brand_id": BRAND_COMP_A,
                    "target_brand_id": BRAND_OWNED_A,
                    "source_brand_type": "competitor",
                    "target_brand_type": "owned",
                    "observation_window_start": stale_start.isoformat(),
                    "observation_window_end": stale_end.isoformat(),
                    "geo_cell_id": CELL_STALE,
                    "transfer_volume": 100,
                    "denominator_count": 200,
                    "sample_size": 200,
                    "measurement_method": "receipt_panel",
                    "source_reference": "simulated://prod-counterfactual-stale",
                    "source_custodian": "SIMULATED",
                    "ingested_at": now.isoformat(),
                    "data_origin": "simulated",
                },
            ],
            ingested_at=now,
        )

        features = [
            _v2_production_feature(candidate_site_id="PROD-HIGH", h3_index=CELL_HIGH, now=now),
            _v2_production_feature(candidate_site_id="PROD-MOD", h3_index=CELL_MODERATE, now=now),
            _v2_production_feature(candidate_site_id="PROD-ZERO", h3_index=CELL_OBSERVED_ZERO, now=now),
            _v2_production_feature(candidate_site_id="PROD-STALE", h3_index=CELL_STALE, now=now),
            _v2_production_feature(candidate_site_id="PROD-ABSENT", h3_index=CELL_ABSENT, now=now),
        ]

        # 1. Existing v2 model runtime stub (does not natively include brand_transfer_ratio):
        #    production model rows still carry validated brand_transfer_* fields,
        #    production report revenue reflects eligible transfer monotonically, and
        #    production economics fail closed without emgi.site-market-context.v1 / ODAY_G2 config.
        v2_stub = _OfflineSiteScoreRuntimeStub(now=now, native_brand_transfer=False)
        prod_result = SiteScoreScoringWorker(
            repository=bundle.sitescore_repository,
            model_runtime=v2_stub,
            runtime_mode="production",
        ).run(features=features, prediction_origin_time=now)
        rows = v2_stub.calls[0]["rows"]
        assert rows[0]["brand_transfer_ratio"] == pytest.approx(0.32)
        assert rows[0]["brand_transfer_state"] == BrandTransferState.VALID.value
        assert rows[2]["brand_transfer_ratio"] == 0.0
        assert rows[2]["brand_transfer_state"] == BrandTransferState.OBSERVED_ZERO.value
        assert rows[0] != rows[2]
        # Stale and absent cells MUST NOT leak a ratio into model rows.
        assert rows[3]["brand_transfer_state"] == BrandTransferState.STALE.value
        assert rows[3]["brand_transfer_ratio"] is None
        assert rows[4]["brand_transfer_state"] == BrandTransferState.MISSING.value
        assert rows[4]["brand_transfer_ratio"] is None

        by_id = {report.candidate_site_id: report for report in prod_result.reports}
        assert by_id["PROD-ZERO"].m12.p50 == pytest.approx(106_531.25)
        assert by_id["PROD-STALE"].m12.p50 == pytest.approx(106_531.25)
        assert by_id["PROD-ABSENT"].m12.p50 == pytest.approx(106_531.25)
        assert by_id["PROD-MOD"].m12.p50 == pytest.approx(round(106_531.25 * 1.03, 2))
        assert by_id["PROD-HIGH"].m12.p50 == pytest.approx(round(106_531.25 * 1.08, 2))
        assert (
            by_id["PROD-HIGH"].m12.p50
            > by_id["PROD-MOD"].m12.p50
            > by_id["PROD-ZERO"].m12.p50
            == by_id["PROD-STALE"].m12.p50
            == by_id["PROD-ABSENT"].m12.p50
        )
        assert by_id["PROD-ZERO"].confidence > by_id["PROD-ABSENT"].confidence
        assert by_id["PROD-ZERO"].confidence > by_id["PROD-STALE"].confidence
        for site_id in ("PROD-HIGH", "PROD-MOD", "PROD-ZERO", "PROD-STALE", "PROD-ABSENT"):
            report = by_id[site_id]
            assert report.payback_period is None
            assert report.payback_p50_months is None
            assert report.has_financial_result is False
            assert report.economics_assessment is not None
            assert report.economics_assessment["status"] == "unavailable"
            assert "financial_inputs_unavailable" in report.warnings

        # 2. Model stub declaring native brand_transfer_ratio consumption does not double-count.
        native_stub = _OfflineSiteScoreRuntimeStub(now=now, native_brand_transfer=True)
        native_result = SiteScoreScoringWorker(
            repository=bundle.sitescore_repository,
            model_runtime=native_stub,
            runtime_mode="production",
        ).run(features=[features[0], features[2]], prediction_origin_time=now)
        native_high, native_zero = native_result.reports
        assert native_high.m12.p50 == pytest.approx(round(106_531.25 * 1.08, 2))
        assert native_zero.m12.p50 == pytest.approx(106_531.25)
    finally:
        bundle.engine.close()


def test_prefilled_and_forged_brand_transfer_state_cannot_bypass_gates(
    tmp_path: Path,
) -> None:
    """Reused, drifted, forged, or unbound pre-filled brand-transfer state fails closed."""
    bundle = build_persistence(mode="durable", db_path=tmp_path / "revalidation.sqlite3")
    try:
        brands = _seed_tenants_and_brands(bundle.engine)
        ingestion = bundle.brand_transfer_ingestion_service()
        assert ingestion is not None
        ingestion.ingest_file(SIMULATED_DATASET_PATH, ingested_at=AS_OF)

        resolver = bundle.brand_transfer_resolver()
        assert resolver is not None
        feature = _base_feature(candidate_site_id="CS-REUSE", h3_index=CELL_HIGH)
        enriched, _ = resolver.enrich_feature(
            feature, target_brand_id=BRAND_OWNED_A, as_of=AS_OF
        )
        assert enriched.brand_transfer_state == BrandTransferState.VALID.value
        assert enriched.brand_transfer_ratio == pytest.approx(0.32)

        service = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            require_production_model=False,
        )

        # 1. Reusing a feature evaluated valid on 2026-11-30 at 2027-03-01 MUST become stale.
        future = datetime(2027, 3, 1, tzinfo=UTC)
        reused_service_report = service.infer_candidates(
            [enriched], prediction_origin_time=future, scored_at=future
        ).reports[0]
        assert reused_service_report.brand_transfer_state == BrandTransferState.STALE.value
        assert reused_service_report.brand_transfer_ratio is None
        assert "stale_brand_transfer_observation" in reused_service_report.warnings

        # Even direct domain scoring without a resolver MUST age freshness against as_of.
        reused_direct_report = score_site(
            enriched, prediction_origin_time=future, scored_at=future
        )
        assert reused_direct_report.brand_transfer_state == BrandTransferState.STALE.value
        assert reused_direct_report.brand_transfer_ratio is None

        # 2. Forged raw valid state with freshness_days=999 and sample_size=1 MUST fail closed.
        forged_absent = replace(
            _base_feature(candidate_site_id="CS-FORGED-ABSENT", h3_index=CELL_ABSENT),
            brand_transfer_state=BrandTransferState.VALID.value,
            brand_transfer_ratio=0.9,
            brand_transfer_confidence=0.9,
            brand_transfer_freshness_days=999,
            brand_transfer_sample_size=1,
        )
        # Through SiteScoreReportService, resolver overrides forged fields with DB truth (missing).
        service_forged_absent = service.infer_candidates(
            [forged_absent], prediction_origin_time=AS_OF, scored_at=AS_OF
        ).reports[0]
        assert service_forged_absent.brand_transfer_state == BrandTransferState.MISSING.value
        assert service_forged_absent.brand_transfer_ratio is None

        # On CELL_HIGH, resolver replaces forged 0.9 with persisted 0.32 (never trusts 0.9).
        forged_high = replace(forged_absent, candidate_site_id="CS-FORGED-HIGH", h3_index=CELL_HIGH)
        service_forged_high = service.infer_candidates(
            [forged_high], prediction_origin_time=AS_OF, scored_at=AS_OF
        ).reports[0]
        assert service_forged_high.brand_transfer_state == BrandTransferState.VALID.value
        assert service_forged_high.brand_transfer_ratio == pytest.approx(0.32)

        # Direct domain scoring without resolver also rejects stale/low-sample/unbound forged inputs.
        direct_forged_stale = score_site(
            forged_absent, prediction_origin_time=AS_OF, scored_at=AS_OF
        )
        assert direct_forged_stale.brand_transfer_state == BrandTransferState.STALE.value
        assert direct_forged_stale.brand_transfer_ratio is None

        direct_forged_low_sample = score_site(
            replace(forged_absent, brand_transfer_freshness_days=10, brand_transfer_sample_size=1),
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )
        assert (
            direct_forged_low_sample.brand_transfer_state
            == BrandTransferState.INSUFFICIENT_SAMPLE.value
        )
        assert direct_forged_low_sample.brand_transfer_ratio is None

        direct_forged_unbound = score_site(
            replace(
                _base_feature(candidate_site_id="CS-FORGED-UNBOUND", h3_index=CELL_ABSENT),
                brand_transfer_state=BrandTransferState.VALID.value,
                brand_transfer_ratio=0.9,
                brand_transfer_confidence=0.9,
            ),
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )
        assert direct_forged_unbound.brand_transfer_state == BrandTransferState.MISSING.value
        assert direct_forged_unbound.brand_transfer_ratio is None

        # Model row conversion also rejects forged stale/low-sample inputs.
        now = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        forged_v2 = _v2_production_feature(
            candidate_site_id="CS-FORGED-V2", h3_index=CELL_ABSENT, now=now
        ) | {
            "brand_transfer_state": "valid",
            "brand_transfer_ratio": 0.9,
            "brand_transfer_confidence": 0.9,
            "brand_transfer_freshness_days": 999,
            "brand_transfer_sample_size": 1,
        }
        model_row = to_sitescore_model_row(forged_v2, as_of=now)
        assert model_row["brand_transfer_state"] == BrandTransferState.STALE.value
        assert model_row["brand_transfer_ratio"] is None

        # 3. Live brand classification drift invalidates a previously enriched feature on replay.
        brands.save_brand(replace(brands.get_brand(BRAND_COMP_A), brand_type="owned"))
        drifted_replay = service.infer_candidates(
            [enriched], prediction_origin_time=AS_OF, scored_at=AS_OF
        ).reports[0]
        assert (
            drifted_replay.brand_transfer_state
            == BrandTransferState.INVALID_CLASSIFICATION.value
        )
        assert drifted_replay.brand_transfer_ratio is None
    finally:
        bundle.engine.close()


def test_atomic_tenant_ownership_prevents_concurrent_same_id_overwrite(
    tmp_path: Path,
) -> None:
    """Simultaneous same-ID ingestion by two tenants cannot overwrite or mix tenant ownership."""
    raw_records = json.loads(SIMULATED_DATASET_PATH.read_text(encoding="utf-8"))["observations"]
    tenant_a_record = deepcopy(raw_records[0])
    tenant_b_record = deepcopy(raw_records[-1])
    shared_obs_id = tenant_a_record["observation_id"]
    tenant_b_record["observation_id"] = shared_obs_id

    # 1. Deterministic interleaving: Tenant A commits on an independent connection
    #    right before Tenant B's atomic UPSERT executes.
    interleave_db = tmp_path / "interleave.sqlite3"
    engine = SqliteEngine(interleave_db)
    try:
        brands = _seed_tenants_and_brands(engine)
        repo = DurableBrandTransferObservationRepository(engine)
        service = BrandTransferIngestionService(repo, brands)

        original_execute = engine.execute
        armed = [True]

        def interleave_before_upsert(sql: str, params: tuple = ()):
            if armed[0] and sql.startswith("INSERT INTO brand_transfer_observations"):
                armed[0] = False
                # Tenant A commits first on a separate engine/connection before B executes.
                engine_a = SqliteEngine(interleave_db)
                try:
                    service_a = BrandTransferIngestionService(
                        DurableBrandTransferObservationRepository(engine_a),
                        DurableBrandRepository(engine_a),
                    )
                    service_a.ingest_records(
                        [deepcopy(tenant_a_record)],
                        pipeline_run_id="race-a",
                        ingested_at=AS_OF,
                    )
                finally:
                    engine_a.close()
            return original_execute(sql, params)

        engine.execute = interleave_before_upsert  # type: ignore[method-assign]
        with pytest.raises(BrandTransferIngestionError, match="belongs to another tenant"):
            service.ingest_records([tenant_b_record], pipeline_run_id="race-b", ingested_at=AS_OF)
        engine.execute = original_execute  # type: ignore[method-assign]

        stored = engine.query_one(
            "SELECT tenant_id, source_brand_id, target_brand_id, transfer_ratio "
            "FROM brand_transfer_observations WHERE observation_id = ?",
            (shared_obs_id,),
        )
        assert stored is not None
        assert stored["tenant_id"] == TENANT_A
        assert stored["source_brand_id"] == BRAND_COMP_A
        assert stored["target_brand_id"] == BRAND_OWNED_A
        assert stored["transfer_ratio"] == pytest.approx(0.32)
    finally:
        engine.close()

    # 2. Real simultaneous multi-threaded ingestion racing on the same observation_id.
    db_path = tmp_path / "concurrent_race.sqlite3"
    init_engine = SqliteEngine(db_path)
    try:
        _seed_tenants_and_brands(init_engine)
    finally:
        init_engine.close()

    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, str]] = []
    outcomes_lock = threading.Lock()

    def worker(label: str, record: dict[str, Any]) -> None:
        local_engine = SqliteEngine(db_path)
        try:
            local_service = BrandTransferIngestionService(
                DurableBrandTransferObservationRepository(local_engine),
                DurableBrandRepository(local_engine),
            )
            barrier.wait(timeout=5.0)
            local_service.ingest_records([record], pipeline_run_id=f"thread-{label}", ingested_at=AS_OF)
            with outcomes_lock:
                outcomes.append((label, "ok"))
        except BrandTransferIngestionError:
            with outcomes_lock:
                outcomes.append((label, "rejected"))
        finally:
            local_engine.close()

    t1 = threading.Thread(target=worker, args=("A", deepcopy(tenant_a_record)))
    t2 = threading.Thread(target=worker, args=("B", deepcopy(tenant_b_record)))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert sorted(status for _, status in outcomes) == ["ok", "rejected"]
    winner = next(label for label, status in outcomes if status == "ok")

    verify_engine = SqliteEngine(db_path)
    try:
        row = verify_engine.query_one(
            "SELECT tenant_id, source_brand_id, target_brand_id, transfer_ratio "
            "FROM brand_transfer_observations WHERE observation_id = ?",
            (shared_obs_id,),
        )
        assert row is not None
        if winner == "A":
            assert row["tenant_id"] == TENANT_A
            assert row["source_brand_id"] == BRAND_COMP_A
            assert row["target_brand_id"] == BRAND_OWNED_A
            assert row["transfer_ratio"] == pytest.approx(0.32)
        else:
            assert row["tenant_id"] == TENANT_B
            assert row["source_brand_id"] == BRAND_COMP_B
            assert row["target_brand_id"] == BRAND_FRANCHISE_B
            assert row["transfer_ratio"] == pytest.approx(0.85)
    finally:
        verify_engine.close()


def test_incompatible_denominator_definition_rejected_at_ingestion_and_evaluation(
    tmp_path: Path,
) -> None:
    """Denominator policy rejects incompatible definitions before persistence and scoring."""
    raw_records = json.loads(SIMULATED_DATASET_PATH.read_text(encoding="utf-8"))["observations"]
    wrong_denom = deepcopy(raw_records[0])
    wrong_denom["observation_id"] = "90000000-0000-4000-8000-000000000001"
    wrong_denom["geography"]["geo_cell_id"] = "review-denominator-cell"
    wrong_denom["transfer_metrics"]["denominator_definition"] = "total_transaction_amount"

    bundle = build_persistence(mode="durable", db_path=tmp_path / "denominator_policy.sqlite3")
    try:
        brands = _seed_tenants_and_brands(bundle.engine)
        obs_repo = bundle.brand_transfer_repository
        ingestion = bundle.brand_transfer_ingestion_service()
        assert obs_repo is not None and ingestion is not None

        # 1. Ingestion rejects incompatible denominator under default policy.
        with pytest.raises(
            BrandTransferIngestionError, match="BRAND_TRANSFER_INCOMPATIBLE_DENOMINATOR"
        ):
            ingestion.ingest_records([wrong_denom], ingested_at=AS_OF)
        assert obs_repo.get_observation(wrong_denom["observation_id"], tenant_id=TENANT_A) is None

        # 2. Even if persisted directly (e.g., legacy or alternate-policy feed),
        #    evaluation and SiteScore consumption reject it fail-closed.
        direct_obs = BrandTransferObservation.from_mapping(
            {
                **wrong_denom,
                "lineage": {**wrong_denom["lineage"], "ingested_at": AS_OF.isoformat()},
            }
        )
        obs_repo.save_observation(direct_obs)

        evaluation = bundle.brand_transfer_resolver().evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id="review-denominator-cell",
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        assert evaluation.state is BrandTransferState.INVALID_DENOMINATOR
        assert evaluation.is_scoring_eligible is False
        assert evaluation.is_training_eligible is False
        assert evaluation.transfer_ratio is None
        assert evaluation.confidence is None
        assert evaluation.exclusion_reason == "incompatible_brand_transfer_denominator"

        report = SiteScoreScoringWorker(
            repository=bundle.sitescore_repository,
            require_production_model=False,
        ).run(
            features=[
                _base_feature(
                    candidate_site_id="CS-WRONG-DENOM",
                    h3_index="review-denominator-cell",
                )
            ],
            prediction_origin_time=AS_OF,
        ).reports[0]
        assert report.brand_transfer_state == BrandTransferState.INVALID_DENOMINATOR.value
        assert report.brand_transfer_ratio is None
        assert "incompatible_brand_transfer_denominator" in report.warnings
        assert "incompatible_brand_transfer_denominator" in report.key_negative_factors

        # 3. Matching custom policy explicitly accepts that denominator cleanly.
        custom_policy = BrandTransferPolicy(denominator_definition="total_transaction_amount")
        custom_eval = BrandTransferFeatureResolver(
            obs_repo, brands, policy=custom_policy
        ).evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id="review-denominator-cell",
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
            target_format_code="ODAY_G2",
        )
        assert custom_eval.state is BrandTransferState.VALID
        assert custom_eval.is_scoring_eligible is True
        assert custom_eval.transfer_ratio == pytest.approx(0.32)
    finally:
        bundle.engine.close()


def _candidate_draft(
    *,
    candidate_id: str,
    h3_index: str,
    snapshot_time: datetime,
    target_format_code: str = "ODAY_G2",
) -> Any:
    from modules.listing.domain.models import CandidateSiteDraft
    from shared.domain import AddressLocation, CandidateSite, Listing

    return CandidateSiteDraft(
        listing=Listing(
            listing_id=f"listing-{candidate_id}",
            snapshot_id=f"listing-snapshot-{candidate_id}",
            rent_amount=52_000.0,
            area_ping=24.0,
            tenant_id=TENANT_A,
        ),
        address=AddressLocation(
            latitude=25.033964,
            longitude=121.564468,
            geocode_confidence=0.98,
            h3_res_9=h3_index,
            tenant_id=TENANT_A,
        ),
        candidate_site=CandidateSite(
            candidate_site_id=candidate_id,
            target_format_code=target_format_code,
        ),
        heat_zone_id=f"hz:{h3_index}",
        feature_snapshot_time=snapshot_time,
        prior_90d_cell_net_revenue=1_800_000.0,
        prior_90d_cell_transaction_count=720,
        prior_90d_cell_store_count=4,
    )


def test_candidate_target_brand_binds_from_store_format_master_and_fails_closed(
    tmp_path: Path,
) -> None:
    """Canonical candidates carry only a format; the store master binds the brand.

    Absent, ambiguous, out-of-scope, and conflicting bindings fail closed to an
    unbound target with no transfer uplift. Simulated observations only.
    """
    from modules.sitescore.application.candidate_features import feature_from_candidate

    bundle = build_persistence(mode="durable", db_path=tmp_path / "format_binding.sqlite3")
    try:
        brands = _seed_tenants_and_brands(bundle.engine)
        bundle.brand_transfer_ingestion_service().ingest_file(
            SIMULATED_DATASET_PATH, ingested_at=AS_OF
        )
        resolver = bundle.brand_transfer_resolver()
        # The canonical candidate feature builder records no target brand.
        candidate_feature = feature_from_candidate(
            _candidate_draft(candidate_id="CS-FORMAT", h3_index=CELL_HIGH, snapshot_time=AS_OF),
            tenant_id=TENANT_A,
        )
        assert candidate_feature.target_brand_id == ""
        assert candidate_feature.target_format_code == "ODAY_G2"
        # Same unbound shape with deterministic POC revenue inputs for comparison.
        feature = replace(
            _base_feature(candidate_site_id="CS-FORMAT", h3_index=CELL_HIGH),
            target_brand_id="",
        )

        def score(*features: SiteScoreFeatureInput) -> list[Any]:
            return SiteScoreScoringWorker(
                repository=bundle.sitescore_repository,
                require_production_model=False,
            ).run(features=list(features), prediction_origin_time=AS_OF).reports

        # 1. No store operates the format: unbound, fail closed (no uplift).
        unbound = resolver.bind_target_brand(tenant_id=TENANT_A, target_format_code="ODAY_G2")
        assert unbound.target_brand_id == ""
        assert unbound.reason == "brand_transfer_target_format_unbound"
        unbound_report = score(feature)[0]
        assert unbound_report.brand_transfer_state == BrandTransferState.MISSING.value
        assert unbound_report.brand_transfer_ratio is None

        # Non-target classifications, other tenants, other formats, and
        # non-current store versions never create a binding.
        _seed_format_store(bundle.engine, store_id="store-comp-g2", brand_id=BRAND_COMP_A)
        _seed_format_store(
            bundle.engine, store_id="store-b-g2", brand_id=BRAND_FRANCHISE_B, tenant_id=TENANT_B
        )
        _seed_format_store(
            bundle.engine, store_id="store-owned-g1", brand_id=BRAND_OWNED_A,
            store_format_code="ODAY_G1",
        )
        _seed_format_store(
            bundle.engine, store_id="store-owned-g2-retired", brand_id=BRAND_OWNED_A,
            is_current=False,
        )
        assert resolver.bind_target_brand(
            tenant_id=TENANT_A, target_format_code="ODAY_G2"
        ).target_brand_id == ""
        assert score(feature)[0].brand_transfer_ratio is None

        # 2. Unique current owned store for the format: bound and consumed.
        _seed_format_store(bundle.engine, store_id="store-owned-g2", brand_id=BRAND_OWNED_A)
        bound = resolver.bind_target_brand(tenant_id=TENANT_A, target_format_code="ODAY_G2")
        assert bound.target_brand_id == BRAND_OWNED_A
        assert bound.reason == "store_format_binding"
        enriched, evaluation = resolver.enrich_feature(candidate_feature, as_of=AS_OF)
        assert enriched.target_brand_id == BRAND_OWNED_A
        assert evaluation.state is BrandTransferState.VALID
        assert enriched.brand_transfer_ratio == pytest.approx(0.32)
        bound_report = score(feature)[0]
        assert bound_report.brand_transfer_state == BrandTransferState.VALID.value
        assert bound_report.brand_transfer_ratio == pytest.approx(0.32)
        assert bound_report.m12.p50 > unbound_report.m12.p50

        # 3. A caller-supplied target that disagrees with the binding fails closed.
        conflict = replace(feature, target_brand_id=BRAND_EXT_A)
        conflict_enriched, conflict_eval = resolver.enrich_feature(conflict, as_of=AS_OF)
        assert conflict_enriched.target_brand_id == ""
        assert conflict_eval.state is BrandTransferState.MISSING
        assert conflict_eval.exclusion_reason == "brand_transfer_target_binding_conflict"
        assert score(conflict)[0].brand_transfer_ratio is None

        # 4. Two allowed target brands operating the same format: ambiguous.
        brands.save_brand(
            Brand(
                brand_id="bbbb0002-0000-4000-8000-000000000002",
                tenant_id=TENANT_A,
                brand_code="ODAY_A2",
                brand_name="ODay Owned A2",
                brand_type="owned",
            )
        )
        _seed_format_store(
            bundle.engine, store_id="store-owned2-g2",
            brand_id="bbbb0002-0000-4000-8000-000000000002",
        )
        ambiguous = resolver.bind_target_brand(tenant_id=TENANT_A, target_format_code="ODAY_G2")
        assert ambiguous.target_brand_id == ""
        assert ambiguous.reason == "brand_transfer_target_format_ambiguous"
        ambiguous_report = score(feature)[0]
        assert ambiguous_report.brand_transfer_state == BrandTransferState.MISSING.value
        assert ambiguous_report.brand_transfer_ratio is None
        assert ambiguous_report.m12.p50 == pytest.approx(unbound_report.m12.p50)

        # 5. Without any format binding, a requested target must still be a live
        #    same-tenant brand of an allowed target classification.
        no_format = replace(feature, target_format_code="ODAY_UNOPERATED")
        assert resolver.bind_target_brand(
            tenant_id=TENANT_A,
            target_format_code="ODAY_UNOPERATED",
            requested_target_brand_id=BRAND_COMP_A,
        ).reason == "brand_transfer_target_brand_not_allowed"
        assert resolver.bind_target_brand(
            tenant_id=TENANT_A,
            target_format_code="ODAY_UNOPERATED",
            requested_target_brand_id=BRAND_FRANCHISE_B,
        ).reason == "brand_transfer_target_brand_not_allowed"
        requested_enriched, requested_eval = resolver.enrich_feature(
            replace(no_format, target_brand_id=BRAND_OWNED_A), as_of=AS_OF
        )
        assert requested_enriched.target_brand_id == BRAND_OWNED_A
        # The simulated observations are ODAY_G2 store-format scoped; they are
        # never widened to area scope for a candidate of another format.
        assert requested_eval.state is BrandTransferState.MISSING
        assert requested_enriched.brand_transfer_ratio is None
    finally:
        bundle.engine.close()


def test_omitted_prediction_origin_uses_one_effective_origin_for_model_and_report(
    tmp_path: Path,
) -> None:
    """Without an explicit origin, the native model never receives a ratio stale at inference."""
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    snapshot = now - timedelta(days=60)
    window_end = (now - timedelta(days=100)).date()
    ingested = now - timedelta(days=61)

    bundle = build_persistence(mode="durable", db_path=tmp_path / "default_origin.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        bundle.brand_transfer_ingestion_service().ingest_records(
            [
                {
                    "contract_version": BRAND_TRANSFER_CONTRACT_VERSION,
                    "observation_id": "72000000-0000-4000-8000-000000000001",
                    "tenant_id": TENANT_A,
                    "source_brand_id": BRAND_COMP_A,
                    "target_brand_id": BRAND_OWNED_A,
                    "source_brand_type": "competitor",
                    "target_brand_type": "owned",
                    "observation_window_start": (window_end - timedelta(days=30)).isoformat(),
                    "observation_window_end": window_end.isoformat(),
                    "geo_cell_id": CELL_HIGH,
                    "transfer_volume": 80,
                    "denominator_count": 250,
                    "sample_size": 250,
                    "measurement_method": "receipt_panel",
                    "source_reference": "simulated://default-origin",
                    "source_custodian": "SIMULATED",
                    "ingested_at": ingested.isoformat(),
                    "data_origin": "simulated",
                }
            ],
            ingested_at=ingested,
        )
        # At the snapshot time the observation was 40 days old (valid); at
        # inference time it is 100 days old (stale).
        at_snapshot = bundle.brand_transfer_resolver().evaluate_for_site(
            tenant_id=TENANT_A, geo_cell_id=CELL_HIGH, target_brand_id=BRAND_OWNED_A,
            as_of=snapshot,
            target_format_code="ODAY_G2",
        )
        assert at_snapshot.state is BrandTransferState.VALID

        feature = _v2_production_feature(candidate_site_id="PROD-DEFAULT-ORIGIN", h3_index=CELL_HIGH, now=snapshot)

        omitted_stub = _OfflineSiteScoreRuntimeStub(now=now, native_brand_transfer=True)
        omitted = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            model_runtime=omitted_stub,
            runtime_mode="production",
        ).score_candidates_with_execution([feature])
        omitted_row = omitted_stub.calls[0]["rows"][0]
        assert omitted_row["brand_transfer_state"] == BrandTransferState.STALE.value
        assert omitted_row["brand_transfer_ratio"] is None
        omitted_report = omitted.reports[0]
        assert omitted_report.brand_transfer_state == BrandTransferState.STALE.value
        assert omitted_report.brand_transfer_ratio is None
        assert omitted_report.m12.p50 == pytest.approx(106_531.25)
        assert omitted.prediction_origin_time is not None
        assert omitted.prediction_origin_time >= now
        assert omitted_report.prediction_origin_time == omitted.prediction_origin_time

        explicit_stub = _OfflineSiteScoreRuntimeStub(now=now, native_brand_transfer=True)
        explicit_report = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            model_runtime=explicit_stub,
            runtime_mode="production",
        ).score_candidates([feature], prediction_origin_time=omitted.prediction_origin_time)[0]
        assert explicit_stub.calls[0]["rows"][0] == omitted_row
        assert explicit_report.m12.p50 == pytest.approx(omitted_report.m12.p50)

        # The model-row builder itself defaults to inference time, not snapshot time.
        assert to_sitescore_model_row(
            replace(
                SiteScoreFeatureInput.from_mapping(feature),
                brand_transfer_state=BrandTransferState.VALID.value,
                brand_transfer_ratio=0.32,
                brand_transfer_confidence=0.88,
                brand_transfer_freshness_days=40,
                brand_transfer_sample_size=250,
                brand_transfer_evaluated_at=snapshot,
            )
        )["brand_transfer_ratio"] is None
    finally:
        bundle.engine.close()


def _simulated_high_record() -> dict[str, Any]:
    payload = json.loads(SIMULATED_DATASET_PATH.read_text(encoding="utf-8"))
    return deepcopy(
        next(
            item
            for item in payload["observations"]
            if item["observation_id"] == "10000000-0000-4000-8000-000000000001"
        )
    )


def _flatten(record: dict[str, Any]) -> dict[str, Any]:
    flat = {
        key: value
        for key, value in record.items()
        if not isinstance(value, dict)
    }
    for section in ("geography", "store_context", "transfer_metrics", "data_quality", "lineage"):
        flat.update(record.get(section) or {})
    period = record.get("observation_period") or {}
    flat["observation_window_start"] = period.get("start")
    flat["observation_window_end"] = period.get("end")
    flat["granularity"] = period.get("granularity")
    return flat


def test_observation_contract_boundary_rejects_fabricated_sample_zero_denominator_and_unknown_version(
    tmp_path: Path,
) -> None:
    """Shared contract boundary: unknown sample stays unknown; undefined fractions and
    unsupported schema versions are rejected. Simulated records only."""
    bundle = build_persistence(mode="durable", db_path=tmp_path / "contract_boundary.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        ingestion = bundle.brand_transfer_ingestion_service()
        resolver = bundle.brand_transfer_resolver()
        obs_repo = bundle.brand_transfer_repository

        # 1. Unknown sample size (nested and flat input) is never replaced by the
        #    population denominator; it persists as NULL and resolves insufficient.
        nested = _simulated_high_record()
        nested["observation_id"] = "73000000-0000-4000-8000-000000000001"
        nested["geography"]["geo_cell_id"] = "unknown-sample-nested"
        nested["transfer_metrics"]["sample_size"] = None
        flat = _flatten(_simulated_high_record())
        flat["observation_id"] = "73000000-0000-4000-8000-000000000002"
        flat["geo_cell_id"] = "unknown-sample-flat"
        flat.pop("sample_size")
        assert "sample_size" not in flat
        ingestion.ingest_records([nested, flat], ingested_at=AS_OF)
        for obs_id, cell in (
            (nested["observation_id"], "unknown-sample-nested"),
            (flat["observation_id"], "unknown-sample-flat"),
        ):
            stored = obs_repo.get_observation(obs_id, tenant_id=TENANT_A)
            assert stored is not None
            assert stored.sample_size is None
            assert stored.denominator_count == 250
            assert stored.confidence is None
            evaluation = resolver.evaluate_for_site(
                tenant_id=TENANT_A, geo_cell_id=cell, target_brand_id=BRAND_OWNED_A, as_of=AS_OF,
                target_format_code="ODAY_G2",
            )
            assert evaluation.state is BrandTransferState.INSUFFICIENT_SAMPLE
            assert evaluation.transfer_ratio is None
            assert evaluation.confidence is None
            assert evaluation.is_scoring_eligible is False

        # 2. A zero denominator cannot carry a measured fraction (nested or flat),
        #    and volume can never exceed the denominator.
        zero_nested = _simulated_high_record()
        zero_nested["observation_id"] = "73000000-0000-4000-8000-000000000003"
        zero_nested["transfer_metrics"]["denominator_count"] = 0
        zero_flat = _flatten(zero_nested)
        zero_flat["observation_id"] = "73000000-0000-4000-8000-000000000004"
        over = _simulated_high_record()
        over["observation_id"] = "73000000-0000-4000-8000-000000000005"
        over["transfer_metrics"].update(
            {"transfer_volume": 300, "denominator_count": 250, "transfer_ratio": None}
        )
        for bad in (zero_nested, zero_flat, over):
            with pytest.raises(BrandTransferIngestionError, match="BRAND_TRANSFER_CONTRACT_INVALID"):
                ingestion.ingest_records([bad], ingested_at=AS_OF)
            assert obs_repo.get_observation(bad["observation_id"], tenant_id=TENANT_A) is None
        with pytest.raises(ValueError, match="denominator_count = 0"):
            BrandTransferObservation.from_mapping(
                {**zero_flat, "ingested_at": AS_OF.isoformat()}
            )

        # The storage CHECK enforces the same rule for writes that bypass the parser.
        valid = obs_repo.get_observation(
            "10000000-0000-4000-8000-000000000001", tenant_id=TENANT_A
        )
        assert valid is None  # the simulated batch was not ingested in this test
        template = BrandTransferObservation.from_mapping(
            {**_flatten(_simulated_high_record()), "ingested_at": AS_OF.isoformat()}
        )
        forged = replace(template, observation_id="73000000-0000-4000-8000-000000000006")
        object.__setattr__(forged, "denominator_count", 0)
        with pytest.raises(Exception, match="(?i)check constraint"):
            obs_repo.save_observation(forged)
        assert obs_repo.get_observation(forged.observation_id, tenant_id=TENANT_A) is None

        # 3. Unsupported or absent contract versions are rejected at the shared parser.
        future = _simulated_high_record()
        future["observation_id"] = "73000000-0000-4000-8000-000000000007"
        future["contract_version"] = "999.0.0"
        absent = _simulated_high_record()
        absent["observation_id"] = "73000000-0000-4000-8000-000000000008"
        absent.pop("contract_version")
        for bad in (future, absent, _flatten(future)):
            with pytest.raises(BrandTransferIngestionError, match="BRAND_TRANSFER_CONTRACT_INVALID"):
                ingestion.ingest_records([bad], ingested_at=AS_OF)
            assert obs_repo.get_observation(bad["observation_id"], tenant_id=TENANT_A) is None
        with pytest.raises(ValueError, match="unsupported contract_version"):
            replace(template, contract_version="999.0.0")
    finally:
        bundle.engine.close()


def test_brand_transfer_is_not_composed_until_observation_schema_exists(
    tmp_path: Path,
) -> None:
    """Before Alembic 0030 lands, scoring records an unmodelled transfer instead of failing."""
    bundle = build_persistence(mode="durable", db_path=tmp_path / "schema_absent.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        _seed_format_store(bundle.engine, store_id="store-owned-g2", brand_id=BRAND_OWNED_A)
        assert bundle.brand_transfer_resolver() is not None
        bundle.engine.execute("DROP TABLE brand_transfer_observations")

        assert bundle.brand_transfer_resolver() is None
        report = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            require_production_model=False,
        ).score_candidates(
            [replace(_base_feature(candidate_site_id="CS-NO-SCHEMA", h3_index=CELL_HIGH), target_brand_id="")],
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )[0]
        assert report.brand_transfer_state == BrandTransferState.MISSING.value
        assert report.brand_transfer_ratio is None
        assert "unmodelled_brand_transfer" in report.warnings
    finally:
        bundle.engine.close()


def test_simulated_provenance_reaches_the_visible_scorecard_projection(
    tmp_path: Path,
) -> None:
    """Actual ingestion -> report -> existing UI scorecard projection carries the
    simulated-only notice into the visible risks/conditions. Simulated data only."""
    from modules.opsboard.application.network_scoring import NetworkScoringService

    bundle = build_persistence(mode="durable", db_path=tmp_path / "ui_provenance.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        _seed_format_store(bundle.engine, store_id="store-owned-g2", brand_id=BRAND_OWNED_A)
        bundle.brand_transfer_ingestion_service().ingest_file(
            SIMULATED_DATASET_PATH, pipeline_run_id="sim-ui-provenance", ingested_at=AS_OF
        )
        report = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            require_production_model=False,
        ).score_candidates(
            [_base_feature(candidate_site_id="CS-UI-SIMULATED", h3_index=CELL_HIGH)],
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )[0]
        assert report.brand_transfer_state == BrandTransferState.VALID.value
        assert report.brand_transfer_ratio == pytest.approx(0.32)
        assert report.brand_transfer_data_origin == BrandTransferDataOrigin.SIMULATED.value
        assert "positive_brand_transfer_signal" in report.key_positive_factors

        card = NetworkScoringService._scorecard_from_report(report)
        assert "positive_brand_transfer_signal" in card["reasons"]
        assert SIMULATED_VALIDATION_NOTICE in card["risks"]
        assert SIMULATED_VALIDATION_NOTICE in card["conditions"]
        assert card["conditionTitle"]
        assert "VALIDATED_ON_SIMULATED_DATA_ONLY" in SIMULATED_VALIDATION_NOTICE
    finally:
        bundle.engine.close()


def test_schema_absent_service_boundary_drops_prefilled_caller_transfer_fields(
    tmp_path: Path,
) -> None:
    """Without the observation schema no resolver exists, so complete caller-supplied
    transfer fields are unverifiable and must never reach scoring."""
    bundle = build_persistence(mode="durable", db_path=tmp_path / "schema_absent_forged.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        _seed_format_store(bundle.engine, store_id="store-owned-g2", brand_id=BRAND_OWNED_A)
        bundle.engine.execute("DROP TABLE brand_transfer_observations")
        assert bundle.brand_transfer_resolver() is None

        service = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            require_production_model=False,
        )
        assert service.brand_transfer_resolver is None
        base = _base_feature(candidate_site_id="CS-NO-SCHEMA-FORGED", h3_index=CELL_HIGH)
        forged = replace(
            base,
            brand_transfer_ratio=0.9,
            brand_transfer_confidence=0.9,
            brand_transfer_quality_score=0.9,
            brand_transfer_state=BrandTransferState.VALID.value,
            brand_transfer_freshness_days=0,
            brand_transfer_sample_size=250,
            brand_transfer_staleness_threshold_days=180,
            brand_transfer_min_sample_size=30,
            brand_transfer_evaluated_at=AS_OF,
            brand_transfer_source_references=("forged",),
            brand_transfer_data_origin=BrandTransferDataOrigin.MEASURED.value,
            source_snapshot_ids=(*base.source_snapshot_ids, "brand-transfer:forged"),
        )
        forged_report, baseline_report = service.score_candidates(
            [forged, replace(base, candidate_site_id="CS-NO-SCHEMA-BASELINE")],
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )
        assert forged_report.brand_transfer_state == BrandTransferState.MISSING.value
        assert forged_report.brand_transfer_ratio is None
        assert forged_report.brand_transfer_data_origin is None
        assert "positive_brand_transfer_signal" not in forged_report.key_positive_factors
        assert "unmodelled_brand_transfer" in forged_report.warnings
        assert "brand-transfer:forged" not in forged_report.source_snapshot_ids
        assert forged_report.m12.p50 == pytest.approx(baseline_report.m12.p50)

        # The same boundary also applies as a mapping input.
        mapping_report = service.score_candidates(
            [
                {
                    **_v2_production_feature(
                        candidate_site_id="CS-NO-SCHEMA-MAPPING", h3_index=CELL_HIGH, now=AS_OF
                    ),
                    "brand_transfer_ratio": 0.9,
                    "brand_transfer_state": BrandTransferState.VALID.value,
                    "brand_transfer_sample_size": 250,
                    "brand_transfer_evaluated_at": AS_OF.isoformat(),
                    "brand_transfer_data_origin": BrandTransferDataOrigin.MEASURED.value,
                }
            ],
            prediction_origin_time=AS_OF,
            scored_at=AS_OF,
        )[0]
        assert mapping_report.brand_transfer_state == BrandTransferState.MISSING.value
        assert mapping_report.brand_transfer_ratio is None
    finally:
        bundle.engine.close()


def test_store_scoped_observation_is_bound_to_tenant_brand_and_format(
    tmp_path: Path,
) -> None:
    """Actual ingestion/resolution: a supplied store_context must be a current
    same-tenant store of the target brand, and store-scoped measurements are only
    consumed for that store format, never widened to area scope. Simulated only."""
    bundle = build_persistence(mode="durable", db_path=tmp_path / "store_scope.sqlite3")
    try:
        _seed_tenants_and_brands(bundle.engine)
        _seed_format_store(bundle.engine, store_id="store-owned-g2", brand_id=BRAND_OWNED_A)
        _seed_format_store(
            bundle.engine, store_id="store-owned-g3", brand_id=BRAND_OWNED_A,
            store_format_code="G3_COMPACT",
        )
        _seed_format_store(
            bundle.engine, store_id="store-b-g3", brand_id=BRAND_FRANCHISE_B,
            tenant_id=TENANT_B, store_format_code="G3_COMPACT",
        )
        _seed_format_store(bundle.engine, store_id="store-comp-g2", brand_id=BRAND_COMP_A)
        ingestion = bundle.brand_transfer_ingestion_service()
        resolver = bundle.brand_transfer_resolver()
        obs_repo = bundle.brand_transfer_repository

        def record(obs_id: str, cell: str, **store_context: Any) -> dict[str, Any]:
            item = _simulated_high_record()
            item["observation_id"] = obs_id
            item["geography"]["geo_cell_id"] = cell
            item["store_context"] = {"store_age_bucket": "12m_plus", **store_context}
            return item

        # 1. Incompatible store scopes are rejected before persistence.
        rejections = {
            "BRAND_TRANSFER_STORE_TENANT_MISMATCH": record(
                "74000000-0000-4000-8000-000000000001", "store-scope-a",
                store_id="store-b-g3", store_format_code="G3_COMPACT",
            ),
            "BRAND_TRANSFER_STORE_BRAND_MISMATCH": record(
                "74000000-0000-4000-8000-000000000002", "store-scope-a",
                store_id="store-comp-g2",
            ),
            "BRAND_TRANSFER_STORE_FORMAT_MISMATCH": record(
                "74000000-0000-4000-8000-000000000003", "store-scope-a",
                store_id="store-owned-g2", store_format_code="G3_COMPACT",
            ),
            "BRAND_TRANSFER_UNKNOWN_STORE": record(
                "74000000-0000-4000-8000-000000000004", "store-scope-a",
                store_id="store-does-not-exist",
            ),
        }
        for code, bad in rejections.items():
            with pytest.raises(BrandTransferIngestionError, match=code):
                ingestion.ingest_records([bad], ingested_at=AS_OF)
            assert obs_repo.get_observation(bad["observation_id"], tenant_id=TENANT_A) is None
        unverifiable = record(
            "74000000-0000-4000-8000-000000000005", "store-scope-a", store_id="store-owned-g2"
        )
        with pytest.raises(BrandTransferIngestionError, match="STORE_SCOPE_UNVERIFIABLE"):
            BrandTransferIngestionService(obs_repo, bundle.brand_repository).ingest_records(
                [unverifiable], ingested_at=AS_OF
            )

        # 2. A valid store scope takes its format from the store master and is
        #    consumed only for candidates of that format.
        scoped = record(
            "74000000-0000-4000-8000-000000000006", "store-scope-g3", store_id="store-owned-g3"
        )
        ingestion.ingest_records([scoped], ingested_at=AS_OF)
        stored = obs_repo.get_observation(scoped["observation_id"], tenant_id=TENANT_A)
        assert stored is not None
        assert stored.store_id == "store-owned-g3"
        assert stored.store_format_code == "G3_COMPACT"

        def evaluate(cell: str, fmt: str) -> Any:
            return resolver.evaluate_for_site(
                tenant_id=TENANT_A, geo_cell_id=cell, target_brand_id=BRAND_OWNED_A,
                as_of=AS_OF, target_format_code=fmt,
            )

        assert evaluate("store-scope-g3", "G3_COMPACT").state is BrandTransferState.VALID
        assert evaluate("store-scope-g3", "ODAY_G2").state is BrandTransferState.MISSING
        assert evaluate("store-scope-g3", "").state is BrandTransferState.MISSING

        g2_feature = replace(
            _base_feature(candidate_site_id="CS-STORE-SCOPE-G2", h3_index="store-scope-g3"),
            target_format_code="ODAY_G2",
        )
        report = SiteScoreReportService(
            repository=bundle.sitescore_repository,
            require_production_model=False,
            brand_transfer_resolver=resolver,
        ).score_candidates([g2_feature], prediction_origin_time=AS_OF, scored_at=AS_OF)[0]
        assert report.brand_transfer_state == BrandTransferState.MISSING.value
        assert report.brand_transfer_ratio is None

        # 3. A row that bypassed ingestion with a cross-tenant store reference is
        #    excluded at resolution, even when its stated format matches.
        template = BrandTransferObservation.from_mapping(
            {**_flatten(_simulated_high_record()), "ingested_at": AS_OF.isoformat()}
        )
        legacy = replace(
            template,
            observation_id="74000000-0000-4000-8000-000000000007",
            geo_cell_id="store-scope-legacy",
            store_id="store-b-g3",
            store_format_code="ODAY_G2",
        )
        obs_repo.save_observation(legacy)
        assert obs_repo.get_observation(legacy.observation_id, tenant_id=TENANT_A) is not None
        assert evaluate("store-scope-legacy", "ODAY_G2").state is BrandTransferState.MISSING
        retired = replace(
            legacy,
            observation_id="74000000-0000-4000-8000-000000000008",
            geo_cell_id="store-scope-retired",
            store_id="store-owned-g2",
        )
        obs_repo.save_observation(retired)
        assert evaluate("store-scope-retired", "ODAY_G2").state is BrandTransferState.VALID
        _seed_format_store(
            bundle.engine, store_id="store-owned-g2", brand_id=BRAND_OWNED_A, is_current=False
        )
        assert evaluate("store-scope-retired", "ODAY_G2").state is BrandTransferState.MISSING
    finally:
        bundle.engine.close()
