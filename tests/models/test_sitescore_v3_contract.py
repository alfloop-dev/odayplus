"""Domain unit and contract tests for ODayPlus SiteScore v3."""

from unittest.mock import MagicMock

import pytest

from modules.site_economics import SimulationOverrides, SiteEconomicsService
from modules.site_economics.domain.models import EconomicsDecision
from modules.site_feasibility import SiteFeasibilityService
from modules.site_feasibility.domain.models import FeasibilityDecision
from modules.sitescore.v3 import (
    CONTRACT_ID,
    CONTRACT_VERSION,
    DecisionReadiness,
    ScoreAvailability,
    SiteScoreDecision,
    SiteScoreV3Service,
    validate_sitescore_v3_document,
)
from tests.site_economics_fixtures import synthetic_g2_registry


def _decision_doc(manifest_id: str | None, recommendation: object) -> MagicMock:
    document = MagicMock()
    document.metadata = {"manifest_id": manifest_id} if manifest_id is not None else {}
    document.decision.recommendation = recommendation
    return document



def _market_context(manifest_id: str | None, *, with_scores: bool = False) -> dict[str, object]:
    context: dict[str, object] = {}
    if manifest_id is not None:
        context["manifest_id"] = manifest_id
    if with_scores:
        context.update(
            {
                "demand_score": 0.8,
                "format_score": 0.9,
                "ramp_score": 0.85,
                "cannibalization_score": 0.1,
                "economics_score": 0.95,
                "policy_score": 1.0,
            }
        )
    return context



def test_sitescore_v3_incomplete_feasibility_prevents_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-001", FeasibilityDecision.UNKNOWN_REQUIRES_SURVEY)
    economics_doc = _decision_doc("mf-001", EconomicsDecision.GO)

    result = service.evaluate(
        site_id="SITE-001",
        manifest_id="mf-001",
        market_context=_market_context("mf-001"),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_FEASIBILITY
    assert result.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert "Feasibility is unknown, requires survey." in result.assessment.reasons
    assert result.assessment.components is None
    assert validate_sitescore_v3_document(result)



def test_sitescore_v3_incomplete_economics_prevents_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-002", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-002", "UNKNOWN")

    result = service.evaluate(
        site_id="SITE-002",
        manifest_id="mf-002",
        market_context=_market_context("mf-002"),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_ECONOMICS
    assert result.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert "Economics decision is missing." in result.assessment.reasons



def test_sitescore_v3_complete_inputs_emit_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-003", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-003", EconomicsDecision.GO)

    result = service.evaluate(
        site_id="SITE-003",
        manifest_id="mf-003",
        market_context=_market_context("mf-003", with_scores=True),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.READY
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert result.assessment.decision == SiteScoreDecision.GO
    assert result.assessment.components is not None
    assert result.assessment.components.demand_score == 0.8
    assert result.manifest_id == "mf-003"
    assert result.contract_id == CONTRACT_ID
    assert result.contract_version == CONTRACT_VERSION



def test_sitescore_v3_real_decision_producers_preserve_market_context_provenance():
    market_context = {
        "context_id": "ctx-real-001",
        "component_manifest_refs": [
            {
                "component_id": "component-real-001",
                "component_kind": "CUSTOM",
                "contract_id": "emgi.site-market-context.v1",
                "sha256": "a" * 64,
                "feature_manifest_id": "mf-real-001",
            }
        ],
        "identity": {
            "site_id": "SITE-REAL-001",
            "metadata": {"zoning": "commercial"},
        },
        "listing": {
            "average_area_ping": 28.0,
            "median_asking_rent_per_ping": 2_400.0,
        },
        "demand": {
            "total_population": 22_000.0,
            "density_per_sq_km": 14_000.0,
        },
        "competitor": {
            "active_competitors": 2,
            "competitor_density_per_sq_km": 1.5,
        },
        "rent": {"median_rent_per_ping": 2_400.0},
        "catchment": {"catchment_id": "catchment-real-001"},
        "demand_score": 0.8,
        "format_score": 0.9,
        "ramp_score": 0.85,
        "cannibalization_score": 0.1,
        "economics_score": 0.95,
        "policy_score": 1.0,
    }
    survey = {
        "survey_id": "survey-real-001",
        "target_entity_id": "SITE-REAL-001",
        "survey_type": "PHYSICAL_FEASIBILITY",
        "review_status": "APPROVED",
        "attributes": {
            "legal_use_restrictions": "NONE",
            "frontage_meters": 5.0,
            "utilities_power_capacity_amp": 100,
            "utilities_water_pressure_psi": 40,
            "utilities_drainage_available": True,
            "flood_risk_level": "LOW",
            "loading_zone_available": True,
            "temporary_stop_allowed": True,
        },
    }

    feasibility_doc = SiteFeasibilityService().evaluate_feasibility(
        site_id="SITE-REAL-001",
        market_context=market_context,
        surveys=[survey],
    )
    economics_doc = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=market_context,
        tenant_id="tenant-real-001",
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )

    assert feasibility_doc.decision.recommendation == FeasibilityDecision.FEASIBLE
    assert economics_doc.decision.recommendation == EconomicsDecision.GO

    result = SiteScoreV3Service().evaluate(
        site_id="SITE-REAL-001",
        manifest_id="mf-real-001",
        market_context=market_context,
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.READY
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert result.assessment.decision == SiteScoreDecision.GO



def test_sitescore_v3_missing_market_manifest_prevents_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-006", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-006", EconomicsDecision.GO)

    result = service.evaluate(
        site_id="SITE-006",
        manifest_id="mf-006",
        market_context={},
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_FEASIBILITY
    assert result.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert "Market context manifest is missing." in result.assessment.reasons



@pytest.mark.parametrize(
    ("document_name", "feasibility_manifest_id", "economics_manifest_id"),
    [
        ("feasibility", None, "mf-007"),
        ("economics", "mf-008", None),
    ],
)
def test_sitescore_v3_missing_input_manifest_prevents_binding_go(
    document_name: str,
    feasibility_manifest_id: str | None,
    economics_manifest_id: str | None,
):
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc(feasibility_manifest_id, FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc(economics_manifest_id, EconomicsDecision.GO)
    manifest_id = "mf-007" if document_name == "feasibility" else "mf-008"

    result = service.evaluate(
        site_id="SITE-007",
        manifest_id=manifest_id,
        market_context=_market_context(manifest_id, with_scores=True),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert any(
        f"{document_name.capitalize()} manifest is missing." in reason
        for reason in result.assessment.reasons
    )



def test_sitescore_v3_provenance_mismatch_prevents_readiness():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("stale-001", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-004", EconomicsDecision.GO)

    result = service.evaluate(
        site_id="SITE-004",
        manifest_id="mf-004",
        market_context=_market_context("mf-004"),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_FEASIBILITY
    assert result.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert any("Feasibility manifest mismatch" in reason for reason in result.assessment.reasons)



def test_sitescore_v3_conditional_feasibility_is_not_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-009", FeasibilityDecision.CONDITIONAL)
    economics_doc = _decision_doc("mf-009", EconomicsDecision.GO)

    result = service.evaluate(
        site_id="SITE-009",
        manifest_id="mf-009",
        market_context=_market_context("mf-009", with_scores=True),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_FEASIBILITY
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert "Feasibility is conditional and requires resolution." in result.assessment.reasons



def test_sitescore_v3_unrecognized_feasibility_is_fail_closed():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-014", "UNEXPECTED")
    economics_doc = _decision_doc("mf-014", EconomicsDecision.GO)

    result = service.evaluate(
        site_id="SITE-014",
        manifest_id="mf-014",
        market_context=_market_context("mf-014", with_scores=True),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_FEASIBILITY
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert result.assessment.components is not None
    assert "Feasibility decision is unrecognized: UNEXPECTED." in result.assessment.reasons



@pytest.mark.parametrize(
    "economics_recommendation",
    [
        EconomicsDecision.CONDITIONAL_GO,
        EconomicsDecision.INVESTIGATE,
    ],
)
def test_sitescore_v3_nonbinding_economics_is_not_binding_go(economics_recommendation):
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-010", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-010", economics_recommendation)

    result = service.evaluate(
        site_id="SITE-010",
        manifest_id="mf-010",
        market_context=_market_context("mf-010", with_scores=True),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_ECONOMICS
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert result.assessment.decision != SiteScoreDecision.GO



def test_sitescore_v3_known_infeasible_emits_no_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-005", FeasibilityDecision.INFEASIBLE)
    economics_doc = _decision_doc("mf-005", EconomicsDecision.REJECT)

    result = service.evaluate(
        site_id="SITE-005",
        manifest_id="mf-005",
        market_context=_market_context("mf-005", with_scores=True),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.READY
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert result.assessment.decision == SiteScoreDecision.NO_GO
    assert "Site is physically infeasible." in result.assessment.reasons



def test_sitescore_v3_missing_scores_prevent_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-011", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-011", EconomicsDecision.GO)

    result = service.evaluate(
        site_id="SITE-011",
        manifest_id="mf-011",
        market_context=_market_context("mf-011", with_scores=False),
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.READY
    assert result.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert result.assessment.components is None
    assert any(
        "Missing or invalid component scores:" in reason for reason in result.assessment.reasons
    )



def test_sitescore_v3_invalid_scores_prevent_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-012", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-012", EconomicsDecision.GO)

    market_context = _market_context("mf-012", with_scores=True)
    market_context["demand_score"] = float("nan")

    result = service.evaluate(
        site_id="SITE-012",
        manifest_id="mf-012",
        market_context=market_context,
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.INCOMPLETE_FEASIBILITY
    assert result.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT
    assert result.assessment.decision == SiteScoreDecision.INCOMPLETE
    assert result.assessment.components is None
    assert any("demand_score" in reason for reason in result.assessment.reasons)



def test_sitescore_v3_legitimate_zero_scores_emit_binding_go():
    service = SiteScoreV3Service()
    feasibility_doc = _decision_doc("mf-013", FeasibilityDecision.FEASIBLE)
    economics_doc = _decision_doc("mf-013", EconomicsDecision.GO)

    market_context = _market_context("mf-013", with_scores=True)
    market_context["demand_score"] = 0.0

    result = service.evaluate(
        site_id="SITE-013",
        manifest_id="mf-013",
        market_context=market_context,
        feasibility_doc=feasibility_doc,
        economics_doc=economics_doc,
    )

    assert result.assessment.readiness == DecisionReadiness.READY
    assert result.assessment.availability == ScoreAvailability.AVAILABLE
    assert result.assessment.decision == SiteScoreDecision.GO
    assert result.assessment.components is not None
    assert result.assessment.components.demand_score == 0.0


def _wired_context_and_survey(site_id: str, tenant_id: str, *, include_scores: bool = True):
    from modules.site_economics.application.context_inputs import content_sha256
    from modules.sitescore.application.reporting import SiteScoreDecisionContext

    ctx_payload = {
        "context_id": f"ctx-wired-{site_id}",
        "tenant_id": tenant_id,
        "component_manifest_refs": [
            {
                "component_id": f"comp-{site_id}",
                "component_kind": "CUSTOM",
                "contract_id": "emgi.site-market-context.v1",
                "sha256": "a" * 64,
                "feature_manifest_id": "mf-wired-001",
            }
        ],
        "identity": {"site_id": site_id, "metadata": {"zoning": "commercial"}},
        "listing": {"average_area_ping": 28.0, "median_asking_rent_per_ping": 2_400.0},
        "demand": {"total_population": 22_000.0, "density_per_sq_km": 14_000.0},
        "competitor": {"active_competitors": 2, "competitor_density_per_sq_km": 1.5},
        "rent": {"median_rent_per_ping": 2_400.0},
        "catchment": {"catchment_id": "catchment-wired-001"},
    }
    if include_scores:
        ctx_payload.update(
            {
                "demand_score": 0.8,
                "format_score": 0.9,
                "ramp_score": 0.85,
                "cannibalization_score": 0.1,
                "economics_score": 0.95,
                "policy_score": 1.0,
            }
        )
    survey = {
        "survey_id": f"survey-wired-{site_id}",
        "target_entity_id": site_id,
        "survey_type": "PHYSICAL_FEASIBILITY",
        "review_status": "APPROVED",
        "attributes": {
            "legal_use_restrictions": "NONE",
            "frontage_meters": 5.0,
            "utilities_power_capacity_amp": 100,
            "utilities_water_pressure_psi": 40,
            "utilities_drainage_available": True,
            "flood_risk_level": "LOW",
            "loading_zone_available": True,
            "temporary_stop_allowed": True,
        },
    }
    decision_context = SiteScoreDecisionContext(
        site_id=site_id,
        tenant_id=tenant_id,
        manifest_id="mf-wired-001",
        market_context=ctx_payload,
        market_context_status="available",
        market_context_reason=None,
        market_context_id=ctx_payload["context_id"],
        market_context_document_id=None,
        market_context_sha256=content_sha256(ctx_payload),
        surveys=(survey,),
        survey_revisions=(
            {
                "survey_id": survey["survey_id"],
                "revision": 1,
                "survey_type": "PHYSICAL_FEASIBILITY",
                "review_status": "APPROVED",
                "is_retracted": False,
                "is_superseded": False,
                "updated_at": "2026-12-21T00:00:00+00:00",
            },
        ),
        survey_status="available",
        survey_reason=None,
        format_code="ODAY_G2",
        format_version="2.0.0-engineering",
        assumption_version="ODAY_G2@2.0.0-engineering:synthetic",
        format_spec_sha256="b" * 64,
        format_status="available",
        format_reason=None,
        overrides={"demand_multiplier": 1.8, "monthly_rent": 40_000.0},
    )
    return decision_context


def test_sitescore_report_service_production_wires_all_three_services_complete_go(tmp_path):
    from modules.sitescore.application.reporting import SiteScoreReportService
    from modules.sitescore.domain.scoring import SiteScoreRecommendation
    from modules.sitescore.tests.test_sitescore_production_runtime import (
        NOW,
        RecordingRuntime,
        _feature,
        _repository,
    )

    engine, repository = _repository(tmp_path / "wired-go.sqlite3")
    try:
        feature = _feature() | {"average_confidence": 0.9, "data_quality_score": 0.9}
        ctx = _wired_context_and_survey(feature["candidate_site_id"], feature["tenant_id"])
        service = SiteScoreReportService(
            repository=repository,
            model_runtime=RecordingRuntime(),
            runtime_mode="production",
            format_registry=synthetic_g2_registry(),
        )
        first = service.score_candidates(
            [feature],
            prediction_origin_time=NOW,
            scored_at=NOW,
            decision_contexts={feature["candidate_site_id"]: ctx},
        )[0]
        second = service.score_candidates(
            [feature],
            prediction_origin_time=NOW,
            scored_at=NOW,
            decision_contexts={feature["candidate_site_id"]: ctx},
        )[0]

        assert first.recommendation == SiteScoreRecommendation.GO
        assert first.has_financial_result is True
        # Deterministic scenarios are never fabricated into probabilistic P10/P90 intervals.
        assert first.payback_period is None
        assert first.payback_p50_months == pytest.approx(
            first.economics_assessment["metrics"]["simple_payback"]["payback_months"]
        )
        assert first.buildout_capex == pytest.approx(
            first.economics_assessment["assumptions"]["total_equipment_capex"]
            + first.economics_assessment["assumptions"]["total_fitout_capex"]
        )
        assert first.monthly_rent == pytest.approx(40_000.0)
        assert first.feasibility_assessment["decision"]["recommendation"] == "FEASIBLE"
        assert first.economics_assessment["status"] == "available"
        assert first.economics_assessment["decision"]["recommendation"] == "GO"
        assert first.sitescore_v3_assessment["assessment"]["decision"] == "GO"
        assert (
            first.sitescore_v3_assessment["source_market_context_sha256"]
            == first.feasibility_assessment["metadata"]["source_market_context_sha256"]
            == first.economics_assessment["source_market_context_sha256"]
            == ctx.market_context_sha256
        )
        assert first.decision_provenance["manifest_id"] == "mf-wired-001"
        assert first.decision_provenance["approved_survey_ids"] == [f"survey-wired-{feature['candidate_site_id']}"]
        assert first.decision_provenance["assumption_version"] == ctx.assumption_version
        assert first.missing_data_reasons == ()
        # Deterministic document IDs across repeated evaluations for the same origin.
        assert first.feasibility_assessment["document_id"] == second.feasibility_assessment["document_id"]
        assert first.economics_assessment["document_id"] == second.economics_assessment["document_id"]
        assert first.sitescore_v3_assessment["document_id"] == second.sitescore_v3_assessment["document_id"]

        summary = first.to_summary_dict()
        for key in ("sitescoreV3", "feasibility", "economics", "decisionProvenance", "missingDataReasons"):
            assert key in summary
        assert summary["sitescoreV3"]["decision"] == "GO"
        assert summary["feasibility"]["recommendation"] == "FEASIBLE"
        assert summary["economics"]["status"] == "available"
        assert summary["economics"]["riskFlags"] == []
        assert summary["missingDataReasons"] == []
    finally:
        engine.close()


def test_sitescore_report_service_production_missing_context_survey_and_incomplete_g2(tmp_path):
    from modules.sitescore.application.reporting import SiteScoreReportService
    from modules.sitescore.domain.scoring import SiteScoreRecommendation
    from modules.sitescore.tests.test_sitescore_production_runtime import (
        NOW,
        RecordingRuntime,
        _feature,
        _repository,
    )

    engine, repository = _repository(tmp_path / "wired-incomplete.sqlite3")
    try:
        feature = _feature()
        service = SiteScoreReportService(
            repository=repository,
            model_runtime=RecordingRuntime(),
            runtime_mode="production",
        )
        report = service.score_candidates([feature], prediction_origin_time=NOW, scored_at=NOW)[0]
        assert report.recommendation == SiteScoreRecommendation.INVESTIGATE
        assert report.payback_period is None and report.payback_p50_months is None
        assert report.has_financial_result is False
        assert report.feasibility_assessment["decision"]["recommendation"] == "UNKNOWN_REQUIRES_SURVEY"
        assert report.economics_assessment["status"] == "unavailable"
        assert "utilities_spec" in report.economics_assessment["missing_fields"]
        assert "financing_spec" in report.economics_assessment["missing_fields"]
        assert report.sitescore_v3_assessment["assessment"]["decision"] == "INCOMPLETE"
        domains = {item["domain"] for item in report.missing_data_reasons}
        assert {"market_context", "feasibility", "economics", "sitescore_v3"} <= domains
        assert "financial_inputs_unavailable" in report.warnings
    finally:
        engine.close()


def test_sitescore_report_service_production_missing_component_scores_lists_per_field_reasons(tmp_path):
    from dataclasses import replace

    from modules.site_economics.application.context_inputs import content_sha256
    from modules.sitescore.application.reporting import SiteScoreReportService
    from modules.sitescore.domain.scoring import SiteScoreRecommendation
    from modules.sitescore.tests.test_sitescore_production_runtime import (
        NOW,
        RecordingRuntime,
        _feature,
        _repository,
    )

    engine, repository = _repository(tmp_path / "wired-missing-scores.sqlite3")
    try:
        feature = _feature() | {"average_confidence": 0.9, "data_quality_score": 0.9}
        ctx = _wired_context_and_survey(feature["candidate_site_id"], feature["tenant_id"], include_scores=True)
        trimmed = dict(ctx.market_context)
        trimmed.pop("demand_score")
        trimmed.pop("policy_score")
        ctx = replace(ctx, market_context=trimmed, market_context_sha256=content_sha256(trimmed))
        service = SiteScoreReportService(
            repository=repository,
            model_runtime=RecordingRuntime(),
            runtime_mode="production",
            format_registry=synthetic_g2_registry(),
        )
        report = service.score_candidates(
            [feature],
            prediction_origin_time=NOW,
            scored_at=NOW,
            decision_contexts={feature["candidate_site_id"]: ctx},
        )[0]
        assert report.recommendation == SiteScoreRecommendation.INVESTIGATE
        assert report.sitescore_v3_assessment["assessment"]["availability"] == "UNAVAILABLE_MISSING_INPUT"
        assert report.sitescore_v3_assessment["assessment"]["decision"] == "INCOMPLETE"
        missing_v3_fields = {
            item["field"] for item in report.missing_data_reasons if item["domain"] == "sitescore_v3"
        }
        assert "demand_score" in missing_v3_fields
        assert "policy_score" in missing_v3_fields
        assert "format_score" not in missing_v3_fields
    finally:
        engine.close()


def test_sitescore_report_backward_compatible_dict_and_digest_for_legacy_report():
    from datetime import UTC, datetime

    from modules.sitescore.domain.scoring import (
        Interval,
        SiteScoreRecommendation,
        SiteScoreReport,
    )
    from shared.audit.integrity import sha256_hex

    at = datetime(2026, 10, 13, tzinfo=UTC)
    report = SiteScoreReport(
        sitescore_run_id="legacy-run-1",
        candidate_site_id="legacy-cand-1",
        target_format_code="ODAY_G2",
        recommendation=SiteScoreRecommendation.WAIT,
        m1=Interval(100, 200, 300),
        m3=Interval(200, 300, 400),
        m6=Interval(300, 400, 500),
        m12=Interval(400, 500, 600),
        payback_period=Interval(20, 25, 30),
        payback_p50_months=25.0,
        rent_reasonableness=0.8,
        cannibalization_risk=0.1,
        comparable_stores=3,
        key_positive_factors=(),
        key_negative_factors=(),
        confidence=0.9,
        model_version="legacy-model-v1",
        feature_version="legacy-feature-v1",
        feature_snapshot_time=at,
        prediction_origin_time=at,
        scored_at=at,
        report_id="legacy-report-1",
    )
    before_dict = report.to_dict()
    before_digest = sha256_hex(before_dict)
    for new_key in (
        "feasibility_assessment",
        "economics_assessment",
        "sitescore_v3_assessment",
        "decision_provenance",
        "missing_data_reasons",
    ):
        assert new_key not in before_dict
    summary = report.to_summary_dict()
    for new_key in ("sitescoreV3", "feasibility", "economics", "decisionProvenance", "missingDataReasons"):
        assert new_key not in summary
    # Simulate an older unpickled instance missing the new dataclass attributes.
    for attr in (
        "feasibility_assessment",
        "economics_assessment",
        "sitescore_v3_assessment",
        "decision_provenance",
        "missing_data_reasons",
    ):
        object.__delattr__(report, attr)
    assert report.to_dict() == before_dict
    assert sha256_hex(report.to_dict()) == before_digest


def test_production_scoring_never_invokes_legacy_payback_or_leaks_legacy_factors(
    tmp_path,
    monkeypatch,
):
    from modules.sitescore.application.reporting import SiteScoreReportService
    from modules.sitescore.domain import scoring as scoring_module
    from modules.sitescore.tests.test_sitescore_production_runtime import (
        NOW,
        RecordingRuntime,
        _feature,
        _repository,
    )

    def _forbid(*_args, **_kwargs):
        raise AssertionError("legacy _payback/_recommend must not be called in production scoring")

    engine, repository = _repository(tmp_path / "no-legacy-payback.sqlite3")
    try:
        feature = _feature() | {
            "buildout_capex": 1_000_000.0,
            "gross_margin_ratio": 0.70,
            "monthly_rent": 30_000.0,
            "average_confidence": 0.9,
            "data_quality_score": 0.9,
        }
        service = SiteScoreReportService(
            repository=repository,
            model_runtime=RecordingRuntime(),
            runtime_mode="production",
            format_registry=synthetic_g2_registry(),
        )

        monkeypatch.setattr(scoring_module, "_payback", _forbid)
        monkeypatch.setattr(scoring_module, "_recommend", _forbid)

        # Case A: no decision_contexts (fail-closed unavailable economics, zero legacy leak)
        report_a = service.score_candidates(
            [feature],
            prediction_origin_time=NOW,
            scored_at=NOW,
        )[0]
        assert report_a.payback_period is None
        assert report_a.payback_p50_months is None
        assert report_a.has_financial_result is False
        assert report_a.economics_assessment["status"] == "unavailable"
        assert "financial_inputs_unavailable" in report_a.warnings
        assert "payback_within_target" not in report_a.key_positive_factors
        assert "payback_too_long" not in report_a.key_negative_factors

        # Case B: complete wired context (SiteEconomicsService authoritative, zero legacy leak)
        ctx = _wired_context_and_survey(
            feature["candidate_site_id"],
            feature["tenant_id"],
            include_scores=True,
        )
        report_b = service.score_candidates(
            [feature],
            prediction_origin_time=NOW,
            scored_at=NOW,
            decision_contexts={feature["candidate_site_id"]: ctx},
        )[0]
        assert report_b.economics_assessment["status"] == "available"
        assert report_b.payback_p50_months is not None
        assert "payback_within_target" not in report_b.key_positive_factors
        assert "payback_too_long" not in report_b.key_negative_factors
        assert "site_economics_go" in report_b.key_positive_factors

        # Case C: POC mode with explicit decision_contexts strips legacy payback factors in _compose_decision_stack
        monkeypatch.undo()
        poc_engine, poc_repo = _repository(tmp_path / "poc-strip-legacy-factors.sqlite3")
        try:
            poc_service = SiteScoreReportService(
                repository=poc_repo,
                runtime_mode="poc",
                format_registry=synthetic_g2_registry(),
            )
            poc_report = poc_service.score_candidates(
                [feature],
                prediction_origin_time=NOW,
                scored_at=NOW,
                decision_contexts={feature["candidate_site_id"]: ctx},
            )[0]
            assert "payback_within_target" not in poc_report.key_positive_factors
            assert "payback_too_long" not in poc_report.key_negative_factors
            assert "site_economics_go" in poc_report.key_positive_factors
        finally:
            poc_engine.close()
    finally:
        engine.close()


def test_sitescore_v3_decoded_site_market_context_document_via_data_platform_client():
    from modules.external_data.infrastructure.data_platform_client import (
        DataPlatformClient,
        InMemoryDataPlatformTransport,
    )
    from modules.sitescore.v3.application.service import extract_component_score

    site_id = "SITE-DECODED-001"
    tenant_id = "tenant-decoded-001"
    manifest_id = "mf-decoded-001"
    wire_doc = {
        "contract_version": "emgi.site-market-context.v1",
        "document_id": "smc-doc-decoded-001",
        "product_version": "0.4.1",
        "generated_at": "2026-12-21T00:00:00Z",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "tenant_id": tenant_id,
        "contexts": [
            {
                "context_id": "ctx-decoded-001",
                "period_grain": "MONTHLY",
                "period_key": "2026-12",
                "component_manifest_refs": [
                    {
                        "component_id": "comp-decoded-001",
                        "component_kind": "CUSTOM",
                        "contract_id": "emgi.site-market-context.v1",
                        "sha256": "a" * 64,
                        "feature_manifest_id": manifest_id,
                    }
                ],
                "identity": {
                    "site_id": site_id,
                    "site_name": "Decoded Test Site",
                    "latitude": 25.033964,
                    "longitude": 121.564468,
                    "primary_h3_index": "8928308280fffff",
                    "h3_resolution": 9,
                    "metadata": {"zoning": "commercial"},
                },
                "catchment": {
                    "catchment_id": "cat-decoded-001",
                    "travel_mode": "pedestrian",
                    "cutoff_seconds": 600,
                    "routing_engine": "valhalla",
                    "graph_version": "v1.0",
                    "status": "available",
                    "h3_cells": ["8928308280fffff"],
                    "h3_resolution": 9,
                    "total_cells_count": 1,
                    "geom": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [121.5, 25.0],
                                [121.6, 25.0],
                                [121.6, 25.1],
                                [121.5, 25.1],
                                [121.5, 25.0],
                            ]
                        ],
                    },
                },
                "demand": {"status": "available", "total_population": 45_000.0, "density_per_sq_km": 18_000.0},
                "poi": {"status": "available", "total_poi_count": 300},
                "competitor": {"status": "available", "active_competitors": 1, "competitor_density_per_sq_km": 0.5},
                "rent": {"status": "available", "median_rent_per_ping": 1_400.0},
                "listing": {"status": "available", "average_area_ping": 28.0, "median_asking_rent_per_ping": 1_400.0},
                "mobility": {"status": "available"},
                "traffic": {"status": "available"},
                "event": {"status": "available", "active_events_count": 0, "events": []},
                "coverage": {"overall_readiness": "ready", "domain_coverage": {"GEOGRAPHY": "complete"}, "has_gaps": False, "readiness_reasons": []},
                "source_support": {"source_dataset_ids": ["ds-1"], "observation_count": 100, "sample_count": 100},
                "metadata": {
                    "sitescore_components": {
                        "demand_score": 0.85,
                        "format_score": 0.9,
                        "ramp_score": 0.8,
                        "cannibalization_score": 0.1,
                        "economics_score": 0.9,
                        "policy_score": 1.0,
                    }
                },
            }
        ],
        "source_support": {"source_dataset_ids": ["ds-1"], "observation_count": 100, "sample_count": 100},
    }
    survey = {
        "survey_id": "survey-decoded-001",
        "target_entity_id": site_id,
        "survey_type": "PHYSICAL_FEASIBILITY",
        "review_status": "APPROVED",
        "attributes": {
            "legal_use_restrictions": "NONE",
            "frontage_meters": 5.0,
            "utilities_power_capacity_amp": 100,
            "utilities_water_pressure_psi": 40,
            "utilities_drainage_available": True,
            "flood_risk_level": "LOW",
            "loading_zone_available": True,
            "temporary_stop_allowed": True,
        },
    }

    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.site-market-context.v1", "smc-doc-decoded-001", wire_doc)
    client = DataPlatformClient(transport=transport)
    decoded = client.get_site_market_context_document(site_id=site_id, tenant_id=tenant_id)
    assert "demand_score" not in decoded.to_dict()["contexts"][0]

    feasibility_doc = SiteFeasibilityService().evaluate_feasibility(
        site_id=site_id, market_context=decoded, surveys=[survey], tenant_id=tenant_id,
    )
    economics_doc = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=decoded, tenant_id=tenant_id, site_id=site_id,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    v3_doc = SiteScoreV3Service().evaluate(
        site_id=site_id, manifest_id=manifest_id, market_context=decoded,
        feasibility_doc=feasibility_doc, economics_doc=economics_doc, tenant_id=tenant_id,
    )
    assert v3_doc.assessment.availability == ScoreAvailability.AVAILABLE
    assert v3_doc.assessment.readiness == DecisionReadiness.READY
    assert v3_doc.assessment.decision == SiteScoreDecision.GO
    assert v3_doc.assessment.components is not None
    assert v3_doc.assessment.components.demand_score == 0.85
    assert (
        v3_doc.source_market_context_sha256
        == feasibility_doc.metadata["source_market_context_sha256"]
        == economics_doc.source_market_context_sha256
    )

    # Without metadata.sitescore_components, decoded doc stays UNAVAILABLE_MISSING_INPUT / INCOMPLETE.
    empty_meta = {**wire_doc, "document_id": "smc-doc-decoded-empty", "contexts": [{**wire_doc["contexts"][0], "metadata": {}}]}
    t2 = InMemoryDataPlatformTransport()
    t2.store_document("emgi.site-market-context.v1", "smc-doc-decoded-empty", empty_meta)
    decoded_empty = DataPlatformClient(transport=t2).get_site_market_context_document(site_id=site_id, tenant_id=tenant_id)
    v3_empty = SiteScoreV3Service().evaluate(
        site_id=site_id, manifest_id=manifest_id, market_context=decoded_empty,
        feasibility_doc=feasibility_doc, economics_doc=economics_doc, tenant_id=tenant_id,
    )
    assert v3_empty.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT
    assert v3_empty.assessment.decision == SiteScoreDecision.INCOMPLETE

    # Conflicting top-level vs metadata.sitescore_components or invalid values fail closed.
    assert extract_component_score({"demand_score": 0.8, "metadata": {"sitescore_components": {"demand_score": 0.2}}}, "demand_score") == (None, False)
    assert extract_component_score({"metadata": {"sitescore_components": {"demand_score": True}}}, "demand_score") == (None, False)
    assert extract_component_score({"metadata": {"demand_score": 0.8, "sitescore_components": {"demand_score": 0.8}}}, "demand_score") == (0.8, True)
    assert extract_component_score({"metadata": {"demand_score": "0.8"}}, "demand_score") == (None, False)


def test_derive_payback_interval_preserves_unknown_and_right_censored_semantics():
    from types import SimpleNamespace

    from modules.sitescore.application.reporting import _derive_payback_interval

    # Uncensored base payback exposes only base simple payback, never fabricating P10/P90.
    uncensored_doc = SimpleNamespace(
        metrics=SimpleNamespace(simple_payback=SimpleNamespace(is_censored=False, payback_months=24.5)),
        scenarios={
            "optimistic": SimpleNamespace(is_payback_censored=False, simple_payback_months=18.0),
            "pessimistic": SimpleNamespace(is_payback_censored=True, simple_payback_months=None),
        },
    )
    assert _derive_payback_interval(uncensored_doc) == (None, 24.5)

    # Censored base payback stays (None, None) without backfilling from optimistic/horizon.
    censored_doc = SimpleNamespace(
        metrics=SimpleNamespace(simple_payback=SimpleNamespace(is_censored=True, payback_months=None)),
        scenarios={
            "optimistic": SimpleNamespace(is_payback_censored=False, simple_payback_months=40.0),
            "pessimistic": SimpleNamespace(is_payback_censored=True, simple_payback_months=None),
        },
    )
    assert _derive_payback_interval(censored_doc) == (None, None)

    # Non-finite or missing base payback stays (None, None).
    nonfinite_doc = SimpleNamespace(
        metrics=SimpleNamespace(simple_payback=SimpleNamespace(is_censored=False, payback_months=float("inf"))),
        scenarios={},
    )
    assert _derive_payback_interval(nonfinite_doc) == (None, None)
