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

from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from modules.sitescore import (
    BRAND_TRANSFER_CONTRACT_VERSION,
    SIMULATED_VALIDATION_NOTICE,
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
    score_site,
)
from modules.sitescore.domain.brand_transfer import (
    compute_data_quality_score,
    compute_transfer_confidence,
    evaluate_brand_transfer_observation,
)
from shared.domain import Brand, Tenant
from shared.infrastructure.persistence import (
    DurableBrandRepository,
    DurableBrandTransferObservationRepository,
    DurableSiteScoreRepository,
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
        )
        eval_stale = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_STALE,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
        )
        eval_low_sample = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_INSUFFICIENT_SAMPLE,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
        )
        eval_missing_ratio = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_MISSING_RATIO,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
        )
        eval_absent = resolver.evaluate_for_site(
            tenant_id=TENANT_A,
            geo_cell_id=CELL_ABSENT,
            target_brand_id=BRAND_OWNED_A,
            as_of=AS_OF,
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
        )
        eval_b = resolver.evaluate_for_site(
            tenant_id=TENANT_B,
            geo_cell_id=CELL_HIGH,
            target_brand_id=BRAND_FRANCHISE_B,
            as_of=AS_OF,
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
