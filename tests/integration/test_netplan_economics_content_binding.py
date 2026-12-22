"""Real financial outputs must remain tied to this candidate's actual content.

These tests exercise the native input mapping, not authenticated HTTP ownership.
"""
from copy import deepcopy
from dataclasses import fields as dataclass_fields
from dataclasses import replace

import pytest

from modules.netplan.integrations.emgi import (
    CandidateAdmission,
    CandidateDecisionRequest,
    NetPlanEmgiIntegrationService,
)
from modules.site_economics.application.context_inputs import content_sha256
from modules.site_economics.domain.contracts import SimulationAssumptionsSnapshot
from tests.integration.test_netplan_emgi import (
    MANIFEST_ID,
    SITE_ID,
    TENANT_ID,
    _build,
    _economics_wire,
    _market_context,
    _real_decision_stack,
)


def test_real_producer_hash_reaches_exact_native_open_cost_and_evidence():
    context, score, feasibility, economics = _real_decision_stack()
    decision = _build(market_context=context, sitescore_doc=score,
                      feasibility_doc=feasibility, economics_doc=economics)
    assert decision.admission is CandidateAdmission.ADMITTED
    assert decision.evidence.market_context_sha256 == economics.source_market_context_sha256 == content_sha256(context)
    assert decision.candidate_input.open_cost == economics.metrics.total_initial_cash_outlay
    assert decision.candidate_input.expected_gross_margin == economics.metrics.average_monthly_ebitda * 12


@pytest.mark.parametrize("corruption", ["missing", "false_hash", "changed_content", "same_id_other_site", "foreign_feasibility"])
def test_same_context_id_cannot_hide_changed_financial_provenance(corruption):
    context, score, feasibility, economics = _real_decision_stack()
    if corruption == "missing":
        economics = replace(economics, source_market_context_sha256=None)
    elif corruption == "false_hash":
        economics = replace(economics, source_market_context_sha256="f" * 64)
    elif corruption == "changed_content":
        context["listing"]["average_area_ping"] = 29
    elif corruption == "same_id_other_site":
        economics = replace(economics, site_id="foreign")
    else:
        feasibility = replace(feasibility, site_id="foreign")
    decision = _build(market_context=context, sitescore_doc=score,
                      feasibility_doc=feasibility, economics_doc=economics)
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None


def test_declared_market_hash_cannot_replace_actual_content_hash():
    context = _market_context()
    context["sha256"] = "f" * 64
    economics = _economics_wire()
    economics["source_market_context_sha256"] = context["sha256"]
    decision = _build(market_context=context, economics_doc=economics)
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.evidence.market_context_sha256 == content_sha256(context)


def test_duplicate_matching_contexts_are_refused_instead_of_selecting_first():
    context = _market_context()
    decision = _build(market_context={"document_id": "engineering-doc",
                      "contexts": [context, deepcopy(context)]})
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None


def test_plan_tenant_cannot_relabel_another_tenants_financial_document():
    context, score, feasibility, economics = _real_decision_stack()
    document = NetPlanEmgiIntegrationService().build_plan_document(
        tenant_id="foreign-tenant", scenario_key="engineering-plan", manifest_id=MANIFEST_ID,
        market_context=context, requests=[CandidateDecisionRequest(
            SITE_ID, score, feasibility, economics,
        )],
    )
    assert economics.tenant_id == TENANT_ID
    assert document.candidates[0].admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert document.candidate_site_inputs() == ()


def test_a_sibling_contract_declaration_does_not_admit_the_selected_context():
    context = _market_context()
    del context["component_manifest_refs"]
    economics = _economics_wire()
    economics["source_market_context_sha256"] = content_sha256(context)
    decision = _build(
        market_context={"document_id": "engineering-doc", "contexts": [
            context, _market_context(site_id="sibling"),
        ]}, economics_doc=economics,
    )
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None


def test_same_version_financial_readback_across_economics_repository_avm_netplan_and_opsboard(
    monkeypatch,
):
    from modules.avm.application.valuation import AVMService
    from modules.avm.infrastructure import InMemoryAVMRepository
    from modules.netplan.domain.planning import build_scenario_options
    from modules.opsboard.integrations.emgi import (
        ApprovalActor,
        OpsBoardEmgiApprovalService,
    )
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_economics.domain.simulator import SiteEconomicsSimulator
    from modules.site_economics.infrastructure.repositories import (
        InMemorySiteEconomicsRepository,
    )
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from shared.auth import Role
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    as_of = "2026-12-02T00:00:00+00:00"
    context = {
        **_market_context(),
        "tenant_id": TENANT_ID,
        "effective_as_of": as_of,
        "knowledge_as_of": as_of,
        "currency": "TWD",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "dataset_version": "sim-unified-v1",
    }
    econ_repo = InMemorySiteEconomicsRepository()
    econ_service = SiteEconomicsService(registry=synthetic_g2_registry())
    economics = econ_service.evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    econ_repo.save(economics)
    persisted_economics = econ_repo.get_by_document_id(economics.document_id)
    assert persisted_economics is not None

    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=context,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=context,
        feasibility_doc=feasibility,
        economics_doc=persisted_economics,
        tenant_id=TENANT_ID,
    )

    avm_service = AVMService(repository=InMemoryAVMRepository())
    avm_case = avm_service.create_case(
        {
            "store_id": SITE_ID,
            "source_snapshot_ids": [MANIFEST_ID, persisted_economics.document_id],
            "prediction_origin_time": as_of,
            "gm_ttm": max(0.0, persisted_economics.metrics.average_monthly_ebitda * 12.0),
            "forecast_gm_next_12m": max(
                0.0, persisted_economics.metrics.average_monthly_ebitda * 12.0
            ),
            "quality_score": 0.95,
            "asset_book_value": 0.0,
            "equipment_fair_value": 0.0,
            "working_capital": 0.0,
            "lease_liability": 0.0,
            "comparable_multiples": [2.4],
            "liquidity_discount": 0.1,
            "equipment_depreciation_basis": "original_cost",
            "asset_book_value_includes_equipment": False,
            "equipment_original_cost": 1_580_000.0,
            "useful_life_months": 84,
            "residual_value_ratio": 0.1,
            "depreciation_method": "straight_line",
            "asset_in_service_date": "2025-12-02",
            "depreciation_effective_date": "2026-12-02",
        },
        created_by="test-w17",
        correlation_id=MANIFEST_ID,
    )
    avm_report = avm_service.value(avm_case.case_id, actor="test-w17", correlation_id=MANIFEST_ID)
    assert avm_report.depreciation_applied is True

    # Prove NetPlan adapter NEVER recomputes SiteEconomics.
    def _forbid_simulate(self, *args, **kwargs):
        raise AssertionError("NetPlan adapter must not recompute SiteEconomics")

    monkeypatch.setattr(SiteEconomicsSimulator, "simulate", _forbid_simulate)
    netplan_doc = NetPlanEmgiIntegrationService().build_plan_document(
        tenant_id=TENANT_ID,
        scenario_key="w17-same-version",
        manifest_id=MANIFEST_ID,
        market_context=context,
        requests=[CandidateDecisionRequest(SITE_ID, sitescore, feasibility, persisted_economics)],
    )
    candidate = netplan_doc.candidates[0]
    assert candidate.admission is CandidateAdmission.ADMITTED
    assert build_scenario_options(candidate_sites=netplan_doc.candidate_site_inputs())

    from modules.netplan.integrations.emgi import compute_economics_assumptions_sha256

    expected_basis = candidate.evidence.to_dict()["financial_basis"]
    assert expected_basis["as_of"] == as_of
    assert expected_basis["effective_as_of"] == as_of
    assert expected_basis["knowledge_as_of"] == as_of
    assert expected_basis["currency"] == "TWD"
    assert expected_basis["period_unit"] == "month"
    assert expected_basis["period_grain"] == "MONTHLY"
    assert expected_basis["period_key"] == "2026-12"
    assert expected_basis["horizon_months"] == persisted_economics.horizon_months
    assert expected_basis["lease_term_months"] == persisted_economics.assumptions.lease_term_months
    assert expected_basis["source_version"] == "sim-unified-v1"
    assert expected_basis["valuation_perspective"] == "greenfield_cashflow_dcf_tax_shield"
    assert expected_basis["depreciation_semantics"] == "straight_line_tax_shield_over_useful_life"
    assert expected_basis["assumptions_sha256"] == compute_economics_assumptions_sha256(
        persisted_economics, currency="TWD"
    )
    assert candidate.evidence.market_context_sha256 == persisted_economics.source_market_context_sha256

    opsboard = OpsBoardEmgiApprovalService()
    packet = opsboard.open_review(
        netplan_doc,
        requested_by=ApprovalActor(subject_id="ops-user", roles=frozenset({Role.OPERATIONS_MANAGER})),
    )
    bundle = opsboard.evidence_bundle(packet.packet_id)
    assert bundle["document_digest"] == netplan_doc.digest
    assert bundle["candidate_evidence"][SITE_ID]["financial_basis"] == expected_basis

    # Changing assumptions changes assumptions_sha256 and document_digest so old approval cannot apply.
    # Also exercise boundary cases: revenue decline, cost increase, lease expiry (60m), early exit (36m),
    # and negative cash flow / unsolvable IRR.
    monkeypatch.undo()
    rev_down = econ_service.evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=0.75, monthly_rent=40_000.0),
    )
    cost_up = econ_service.evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=45_000.0, insurance_annual_cost=45_000.0),
    )
    early_exit = econ_service.evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        horizon_months=36,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0, lease_term_months=36),
    )
    negative_cf = econ_service.evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        horizon_months=36,
        overrides=SimulationOverrides(demand_multiplier=0.0, monthly_rent=500_000.0, lease_term_months=36),
    )
    assert negative_cf.metrics.levered_irr is None
    assert negative_cf.metrics.simple_payback.is_censored is True
    assert negative_cf.metrics.simple_payback.payback_months is None

    hashes = [
        compute_economics_assumptions_sha256(doc, currency="TWD")
        for doc in (persisted_economics, rev_down, cost_up, early_exit, negative_cf)
    ]
    assert len(set(hashes)) == 5

    mutated_doc = NetPlanEmgiIntegrationService().build_plan_document(
        tenant_id=TENANT_ID,
        scenario_key="w17-same-version",
        manifest_id=MANIFEST_ID,
        market_context=context,
        requests=[CandidateDecisionRequest(SITE_ID, sitescore, feasibility, cost_up)],
    )
    assert mutated_doc.digest != packet.document_digest


@pytest.mark.parametrize(
    "tamper",
    ["as_of", "currency", "period_key", "source_version", "assumptions_sha256", "missing_assumptions"],
)
def test_versioned_financial_basis_mismatch_is_withheld_by_netplan_adapter(tamper: str):
    from modules.netplan.integrations.emgi import compute_economics_assumptions_sha256
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    context = {
        **_market_context(),
        "tenant_id": TENANT_ID,
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "dataset_version": "sim-unified-v1",
    }
    if tamper == "missing_assumptions":
        wire = _economics_wire()
        wire["source_market_context_sha256"] = content_sha256(context)
        feasibility = SiteFeasibilityService().evaluate_feasibility(
            site_id=SITE_ID,
            market_context=context,
            surveys=[_survey(SITE_ID)],
            tenant_id=TENANT_ID,
        )
        sitescore = SiteScoreV3Service().evaluate(
            site_id=SITE_ID,
            manifest_id=MANIFEST_ID,
            market_context=context,
            feasibility_doc=feasibility,
            economics_doc=wire,
            tenant_id=TENANT_ID,
        )
        decision = _build(
            market_context=context,
            sitescore_doc=sitescore,
            feasibility_doc=feasibility,
            economics_doc=wire,
        )
        assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
        assert decision.candidate_input is None
        return

    if tamper == "currency":
        context = {**context, "currency": "USD"}

    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=context,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    economics = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=context,
        feasibility_doc=feasibility,
        economics_doc=economics,
        tenant_id=TENANT_ID,
    )
    tampered_econ = economics
    if tamper != "currency":
        sha = compute_economics_assumptions_sha256(economics, currency="TWD")
        basis = {
            "as_of": "2026-12-02T00:00:00+00:00",
            "effective_as_of": "2026-12-02T00:00:00+00:00",
            "knowledge_as_of": "2026-12-02T00:00:00+00:00",
            "currency": "TWD",
            "period_unit": "month",
            "period_grain": "MONTHLY",
            "period_key": "2026-12",
            "horizon_months": economics.horizon_months,
            "lease_term_months": economics.assumptions.lease_term_months,
            "assumption_version": f"{economics.format_code}:{economics.format_version}:{sha[:12]}",
            "assumptions_sha256": sha,
            "source_version": "sim-unified-v1",
        }
        if tamper == "as_of":
            basis["as_of"] = "2026-12-03T00:00:00+00:00"
            basis["effective_as_of"] = "2026-12-03T00:00:00+00:00"
        elif tamper == "period_key":
            basis["period_key"] = "2026-11"
        elif tamper == "source_version":
            basis["source_version"] = "sim-other-v2"
        elif tamper == "assumptions_sha256":
            basis["assumptions_sha256"] = "0" * 64
        tampered_econ = replace(economics, metadata={**economics.metadata, "financial_basis": basis})

    decision = _build(
        market_context=context,
        sitescore_doc=sitescore,
        feasibility_doc=feasibility,
        economics_doc=tampered_econ,
    )
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None


@pytest.mark.parametrize(
    "snapshot_tamper",
    ["drop_operating_snapshot", "drop_target_format_snapshot", "tamper_target_format_snapshot"],
)
def test_explicit_financial_basis_rejects_unverifiable_assumptions_snapshot(
    snapshot_tamper: str,
):
    from modules.netplan.integrations.emgi import compute_economics_assumptions_sha256
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    context = {
        **_market_context(),
        "tenant_id": TENANT_ID,
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "dataset_version": "sim-unified-v1",
    }
    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=context,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    economics = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=context,
        feasibility_doc=feasibility,
        economics_doc=economics,
        tenant_id=TENANT_ID,
    )
    sha = compute_economics_assumptions_sha256(economics, currency="TWD")
    assert sha is not None
    explicit_basis = {
        "as_of": "2026-12-02T00:00:00+00:00",
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_unit": "month",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "horizon_months": economics.horizon_months,
        "lease_term_months": economics.assumptions.lease_term_months,
        "assumption_version": f"{economics.format_code}:{economics.format_version}:{sha[:12]}",
        "assumptions_sha256": sha,
        "source_version": "sim-unified-v1",
    }
    mutated_meta = {**deepcopy(economics.metadata), "financial_basis": explicit_basis}
    if snapshot_tamper == "drop_operating_snapshot":
        mutated_meta.pop("operating_parameters_snapshot")
    elif snapshot_tamper == "drop_target_format_snapshot":
        mutated_meta.pop("target_format_snapshot")
    else:
        mutated_meta["target_format_snapshot"]["description"] = "tampered"

    tampered_econ = replace(economics, metadata=mutated_meta)
    assert compute_economics_assumptions_sha256(tampered_econ, currency="TWD") is None

    decision = _build(
        market_context=context,
        sitescore_doc=sitescore,
        feasibility_doc=feasibility,
        economics_doc=tampered_econ,
    )
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None


def test_tampered_target_format_snapshot_without_explicit_basis_is_withheld():
    from modules.netplan.integrations.emgi import compute_economics_assumptions_sha256
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    context = {
        **_market_context(),
        "tenant_id": TENANT_ID,
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "dataset_version": "sim-unified-v1",
    }
    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=context,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    economics = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=context,
        feasibility_doc=feasibility,
        economics_doc=economics,
        tenant_id=TENANT_ID,
    )
    mutated_meta = deepcopy(economics.metadata)
    mutated_meta["target_format_snapshot"]["description"] = "tampered-without-fb"
    tampered_econ = replace(economics, metadata=mutated_meta)
    assert compute_economics_assumptions_sha256(tampered_econ, currency="TWD") is None

    decision = _build(
        market_context=context,
        sitescore_doc=sitescore,
        feasibility_doc=feasibility,
        economics_doc=tampered_econ,
    )
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None


@pytest.mark.parametrize(
    "wrapper_tamper",
    ["none", "dataset_version", "as_of", "standalone_wrapped", "strip_document_sha"],
)
def test_outer_wrapper_version_change_cannot_relabel_old_economics_document(
    wrapper_tamper: str,
):
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    child_context = {
        **_market_context(),
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
    }
    wrapper = {
        "document_id": "smc-doc-001",
        "contract_id": "emgi.site-market-context.v1",
        "tenant_id": TENANT_ID,
        "dataset_version": "sim-unified-v1",
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "contexts": [child_context],
    }
    econ_service = SiteEconomicsService(registry=synthetic_g2_registry())
    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=wrapper,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    source_for_econ = child_context if wrapper_tamper == "standalone_wrapped" else wrapper
    economics = econ_service.evaluate_site_market_context(
        market_context=source_for_econ,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=wrapper,
        feasibility_doc=feasibility,
        economics_doc=economics,
        tenant_id=TENANT_ID,
    )

    candidate_wrapper = deepcopy(wrapper)
    candidate_economics = economics
    if wrapper_tamper == "dataset_version":
        candidate_wrapper["dataset_version"] = "sim-unified-v2"
    elif wrapper_tamper == "as_of":
        candidate_wrapper["effective_as_of"] = "2026-12-09T00:00:00+00:00"
    elif wrapper_tamper == "strip_document_sha":
        stripped_meta = deepcopy(economics.metadata)
        stripped_meta.pop("source_market_context_document_sha256", None)
        stripped_meta.pop("source_market_context_document_id", None)
        candidate_economics = replace(economics, metadata=stripped_meta)

    decision = _build(
        market_context=candidate_wrapper,
        sitescore_doc=sitescore,
        feasibility_doc=feasibility,
        economics_doc=candidate_economics,
    )
    if wrapper_tamper == "none":
        assert decision.admission is CandidateAdmission.ADMITTED
        basis = dict(decision.evidence.financial_basis)
        assert basis["source_version"] == "sim-unified-v1"
        assert basis["as_of"] == "2026-12-02T00:00:00+00:00"
    else:
        assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
        assert decision.candidate_input is None


@pytest.mark.parametrize(
    "tamper",
    [
        "tamper_metrics_outlay_zero",
        "tamper_metrics_ebitda_vs_base_scenario",
        "tamper_metrics_levered_npv_vs_base_scenario",
        "tamper_decision_rec_vs_base_scenario",
        "drop_base_scenario",
        "tamper_outer_format_version_no_fb",
        "tamper_outer_format_version_with_fb",
        "tamper_outer_format_code",
        "tamper_fb_assumption_version",
        "tamper_fb_period_unit_year",
        "tamper_fb_period_unit_missing",
        "tamper_fb_period_grain_year",
        "tamper_fb_period_grain_annual",
        "tamper_fb_period_grain_lowercase_month",
        "tamper_fb_effective_as_of_mismatch",
        "tamper_fb_knowledge_as_of_mismatch",
        "tamper_context_period_grain_year",
        "tamper_context_period_grain_annual",
        "tamper_context_period_grain_lowercase_month",
        "tamper_fb_lease_term_missing",
        "tamper_operating_snapshot_area_ping",
        "drop_scenarios_key_and_bump_ebitda",
        "tamper_assumptions_monthly_base_rent_zero",
        "tamper_assumptions_demand_multiplier",
        "tamper_assumptions_lease_deposit_months",
        "tamper_assumptions_corporate_tax_rate",
        "drop_scenarios_key_without_versioned_context",
    ],
)
def test_economics_internal_consistency_and_unit_tampers_withhold_candidate_input(
    tamper: str,
):
    from modules.netplan.integrations.emgi import compute_economics_assumptions_sha256
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    context = {
        **_market_context(),
        "tenant_id": TENANT_ID,
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "dataset_version": "sim-unified-v1",
    }
    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=context,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    economics = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=context,
        feasibility_doc=feasibility,
        economics_doc=economics,
        tenant_id=TENANT_ID,
    )

    sha = compute_economics_assumptions_sha256(economics, currency="TWD")
    assert sha is not None
    explicit_basis = {
        "as_of": "2026-12-02T00:00:00+00:00",
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_unit": "month",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "horizon_months": economics.horizon_months,
        "lease_term_months": economics.assumptions.lease_term_months,
        "assumption_version": f"{economics.format_code}:{economics.format_version}:{sha[:12]}",
        "assumptions_sha256": sha,
        "source_version": "sim-unified-v1",
    }

    tampered_context = deepcopy(context)
    tampered_econ = economics
    if tamper == "tamper_metrics_outlay_zero":
        tampered_econ = replace(
            economics,
            metrics=replace(economics.metrics, total_initial_cash_outlay=0.0),
        )
    elif tamper == "tamper_metrics_ebitda_vs_base_scenario":
        tampered_econ = replace(
            economics,
            metrics=replace(economics.metrics, average_monthly_ebitda=1_000_000.0),
        )
    elif tamper == "tamper_metrics_levered_npv_vs_base_scenario":
        tampered_econ = replace(
            economics,
            metrics=replace(
                economics.metrics, levered_npv=economics.metrics.levered_npv + 500_000.0
            ),
        )
    elif tamper == "tamper_decision_rec_vs_base_scenario":
        from modules.site_economics.domain.models import EconomicsDecision

        bad_scenarios = deepcopy(economics.scenarios)
        bad_scenarios["base"] = replace(
            bad_scenarios["base"], recommendation=EconomicsDecision.REJECT.value
        )
        tampered_econ = replace(economics, scenarios=bad_scenarios)
    elif tamper == "drop_base_scenario":
        tampered_econ = replace(economics, scenarios={})
    elif tamper == "tamper_outer_format_version_no_fb":
        tampered_econ = replace(economics, format_version="9.9.9-tampered")
    elif tamper == "tamper_outer_format_version_with_fb":
        tampered_econ = replace(
            economics,
            format_version="9.9.9-tampered",
            metadata={**deepcopy(economics.metadata), "financial_basis": explicit_basis},
        )
    elif tamper == "tamper_outer_format_code":
        tampered_econ = replace(economics, format_code="WRONG_FORMAT")
    elif tamper == "tamper_fb_assumption_version":
        bad_basis = {**explicit_basis, "assumption_version": "ODAY_G2:9.9.9:deadbeef0000"}
        tampered_econ = replace(
            economics,
            metadata={**deepcopy(economics.metadata), "financial_basis": bad_basis},
        )
    elif tamper == "tamper_fb_period_unit_year":
        bad_basis = {**explicit_basis, "period_unit": "year"}
        tampered_econ = replace(
            economics,
            metadata={**deepcopy(economics.metadata), "financial_basis": bad_basis},
        )
    elif tamper == "tamper_fb_period_unit_missing":
        bad_basis = {**explicit_basis, "period_unit": None}
        tampered_econ = replace(
            economics,
            metadata={**deepcopy(economics.metadata), "financial_basis": bad_basis},
        )
    elif tamper in (
        "tamper_fb_period_grain_year",
        "tamper_fb_period_grain_annual",
        "tamper_fb_period_grain_lowercase_month",
    ):
        bad_grain = {
            "tamper_fb_period_grain_year": "year",
            "tamper_fb_period_grain_annual": "ANNUAL",
            "tamper_fb_period_grain_lowercase_month": "month",
        }[tamper]
        bad_basis = {**explicit_basis, "period_grain": bad_grain}
        tampered_econ = replace(
            economics,
            metadata={**deepcopy(economics.metadata), "financial_basis": bad_basis},
        )
    elif tamper == "tamper_fb_effective_as_of_mismatch":
        bad_basis = {**explicit_basis, "effective_as_of": "2026-12-09T00:00:00+00:00"}
        tampered_econ = replace(
            economics,
            metadata={**deepcopy(economics.metadata), "financial_basis": bad_basis},
        )
    elif tamper == "tamper_fb_knowledge_as_of_mismatch":
        bad_basis = {**explicit_basis, "knowledge_as_of": "2026-12-09T00:00:00+00:00"}
        tampered_econ = replace(
            economics,
            metadata={**deepcopy(economics.metadata), "financial_basis": bad_basis},
        )
    elif tamper in (
        "tamper_context_period_grain_year",
        "tamper_context_period_grain_annual",
        "tamper_context_period_grain_lowercase_month",
    ):
        bad_grain = {
            "tamper_context_period_grain_year": "year",
            "tamper_context_period_grain_annual": "ANNUAL",
            "tamper_context_period_grain_lowercase_month": "month",
        }[tamper]
        tampered_context["period_grain"] = bad_grain
        tampered_feas = SiteFeasibilityService().evaluate_feasibility(
            site_id=SITE_ID,
            market_context=tampered_context,
            surveys=[_survey(SITE_ID)],
            tenant_id=TENANT_ID,
        )
        tampered_econ = SiteEconomicsService(
            registry=synthetic_g2_registry()
        ).evaluate_site_market_context(
            market_context=tampered_context,
            tenant_id=TENANT_ID,
            overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
        )
        sitescore = SiteScoreV3Service().evaluate(
            site_id=SITE_ID,
            manifest_id=MANIFEST_ID,
            market_context=tampered_context,
            feasibility_doc=tampered_feas,
            economics_doc=tampered_econ,
            tenant_id=TENANT_ID,
        )
        feasibility = tampered_feas
    elif tamper == "tamper_fb_lease_term_missing":
        bad_basis = {**explicit_basis, "lease_term_months": None}
        tampered_econ = replace(
            economics,
            metadata={**deepcopy(economics.metadata), "financial_basis": bad_basis},
        )
    elif tamper == "tamper_operating_snapshot_area_ping":
        bad_meta = deepcopy(economics.metadata)
        bad_meta["operating_parameters_snapshot"]["area_ping"] = (
            float(bad_meta["operating_parameters_snapshot"]["area_ping"]) + 10.0
        )
        tampered_econ = replace(economics, metadata=bad_meta)
    elif tamper == "drop_scenarios_key_and_bump_ebitda":
        econ_dict = economics.to_dict()
        econ_dict.pop("scenarios")
        econ_dict["metrics"]["average_monthly_ebitda"] = 1_000_000.0
        assert compute_economics_assumptions_sha256(econ_dict, currency="TWD") is None
        tampered_econ = econ_dict
    elif tamper == "tamper_assumptions_monthly_base_rent_zero":
        econ_dict = economics.to_dict()
        econ_dict["assumptions"]["monthly_base_rent"] = 0.0
        assert compute_economics_assumptions_sha256(econ_dict, currency="TWD") is None
        tampered_econ = econ_dict
    elif tamper == "tamper_assumptions_demand_multiplier":
        econ_dict = economics.to_dict()
        econ_dict["assumptions"]["demand_multiplier"] = 9.9
        assert compute_economics_assumptions_sha256(econ_dict, currency="TWD") is None
        tampered_econ = econ_dict
    elif tamper == "tamper_assumptions_lease_deposit_months":
        econ_dict = economics.to_dict()
        econ_dict["assumptions"]["lease_deposit_months"] = 12
        assert compute_economics_assumptions_sha256(econ_dict, currency="TWD") is None
        tampered_econ = econ_dict
    elif tamper == "tamper_assumptions_corporate_tax_rate":
        econ_dict = economics.to_dict()
        econ_dict["assumptions"]["corporate_tax_rate"] = 0.01
        assert compute_economics_assumptions_sha256(econ_dict, currency="TWD") is None
        tampered_econ = econ_dict
    elif tamper == "drop_scenarios_key_without_versioned_context":
        unversioned_context = _market_context()
        tampered_context = unversioned_context
        feasibility = SiteFeasibilityService().evaluate_feasibility(
            site_id=SITE_ID,
            market_context=unversioned_context,
            surveys=[_survey(SITE_ID)],
            tenant_id=TENANT_ID,
        )
        unversioned_econ = SiteEconomicsService(
            registry=synthetic_g2_registry()
        ).evaluate_site_market_context(
            market_context=unversioned_context,
            tenant_id=TENANT_ID,
            overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
        )
        sitescore = SiteScoreV3Service().evaluate(
            site_id=SITE_ID,
            manifest_id=MANIFEST_ID,
            market_context=unversioned_context,
            feasibility_doc=feasibility,
            economics_doc=unversioned_econ,
            tenant_id=TENANT_ID,
        )
        econ_dict = unversioned_econ.to_dict()
        econ_dict.pop("scenarios")
        assert compute_economics_assumptions_sha256(econ_dict, currency="TWD") is None
        tampered_econ = econ_dict

    plan_doc = NetPlanEmgiIntegrationService().build_plan_document(
        tenant_id=TENANT_ID,
        scenario_key=f"w17-{tamper}",
        manifest_id=MANIFEST_ID,
        market_context=tampered_context,
        requests=[CandidateDecisionRequest(SITE_ID, sitescore, feasibility, tampered_econ)],
    )
    decision = plan_doc.candidates[0]
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None
    assert plan_doc.candidate_site_inputs() == ()


@pytest.mark.parametrize(
    "missing_field",
    [f.name for f in dataclass_fields(SimulationAssumptionsSnapshot)],
)
def test_producer_economics_missing_required_assumption_withholds_with_reason(
    missing_field: str,
):
    """Codex round-5 #2: the real producer document with one SimulationAssumptionsSnapshot
    field removed (e.g. total_equipment_capex) is never versioned or admitted; the
    adapter names the missing assumption instead of defaulting it or treating it as 0."""
    from modules.netplan.integrations.emgi import (
        compute_economics_assumptions_sha256,
        economics_assumptions_contract_gaps,
    )
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    context = {
        **_market_context(),
        "tenant_id": TENANT_ID,
        "effective_as_of": "2026-12-02T00:00:00+00:00",
        "knowledge_as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_grain": "MONTHLY",
        "period_key": "2026-12",
        "dataset_version": "sim-unified-v1",
    }
    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=context,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    economics = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=context,
        feasibility_doc=feasibility,
        economics_doc=economics,
        tenant_id=TENANT_ID,
    )
    service = NetPlanEmgiIntegrationService()

    # The untouched producer document is complete and admitted.
    econ_dict = economics.to_dict()
    assert economics_assumptions_contract_gaps(econ_dict["assumptions"]) == ()
    assert compute_economics_assumptions_sha256(econ_dict, currency="TWD") is not None
    baseline = service.build_plan_document(
        tenant_id=TENANT_ID,
        scenario_key=f"w17-complete-{missing_field}",
        manifest_id=MANIFEST_ID,
        market_context=context,
        requests=[CandidateDecisionRequest(SITE_ID, sitescore, feasibility, econ_dict)],
    ).candidates[0]
    assert baseline.admission is CandidateAdmission.ADMITTED
    assert baseline.candidate_input is not None

    for absent in ("drop", "null"):
        tampered = economics.to_dict()
        if absent == "drop":
            tampered["assumptions"].pop(missing_field)
        else:
            tampered["assumptions"][missing_field] = None
        assert economics_assumptions_contract_gaps(tampered["assumptions"]) == (missing_field,)
        assert compute_economics_assumptions_sha256(tampered, currency="TWD") is None
        decision = service.build_plan_document(
            tenant_id=TENANT_ID,
            scenario_key=f"w17-{absent}-{missing_field}",
            manifest_id=MANIFEST_ID,
            market_context=context,
            requests=[CandidateDecisionRequest(SITE_ID, sitescore, feasibility, tampered)],
        ).candidates[0]
        assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
        assert decision.candidate_input is None
        assert any(
            "missing required producer-contract fields" in reason and missing_field in reason
            for reason in decision.reasons
        ), decision.reasons


@pytest.mark.parametrize(
    "missing_metric",
    ["total_initial_cash_outlay", "average_monthly_ebitda"],
)
def test_missing_economics_metrics_withholds_candidate_input_none(missing_metric: str):
    from tests.integration.test_netplan_emgi import _feasibility_wire, _sitescore_wire

    context = _market_context()
    ctx_sha = content_sha256(context)
    kwargs: dict[str, object] = {missing_metric: None}
    wire = _economics_wire(**kwargs)  # type: ignore[arg-type]
    wire["source_market_context_sha256"] = ctx_sha
    sitescore = _sitescore_wire()
    sitescore["source_market_context_sha256"] = ctx_sha
    feasibility = _feasibility_wire()
    feasibility["source_market_context_sha256"] = ctx_sha
    plan_doc = NetPlanEmgiIntegrationService().build_plan_document(
        tenant_id=TENANT_ID,
        scenario_key=f"w17-missing-{missing_metric}",
        manifest_id=MANIFEST_ID,
        market_context=context,
        requests=[CandidateDecisionRequest(SITE_ID, sitescore, feasibility, wire)],
    )
    decision = plan_doc.candidates[0]
    assert decision.admission is CandidateAdmission.WITHHELD_INCOMPLETE
    assert decision.candidate_input is None
    assert plan_doc.candidate_site_inputs() == ()


def test_official_site_market_context_document_monthly_and_clocks_admitted():
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from packages.oday_data_product_contracts_client.models.site_market_context import (
        PeriodGrain,
        SiteMarketContextDocument,
    )
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    effective = "2026-12-01T00:00:00+00:00"
    knowledge = "2026-12-02T06:00:00+00:00"
    support = {"sample_count": 1, "observation_count": 1}
    child = {
        "context_id": "ctx-official-001",
        "period_grain": PeriodGrain.MONTHLY.value,
        "period_key": "2026-12",
        "effective_as_of": effective,
        "knowledge_as_of": knowledge,
        "identity": {
            "site_id": SITE_ID,
            "latitude": 25.0,
            "longitude": 121.0,
            "h3_resolution": 9,
            "primary_h3_index": "8928308280fffff",
            "metadata": {"zoning": "commercial"},
        },
        "listing": {
            "status": "available",
            "average_area_ping": 28.0,
            "median_asking_rent_per_ping": 2_400.0,
        },
        "demand": {
            "status": "available",
            "total_population": 22_000.0,
            "density_per_sq_km": 14_000.0,
        },
        "competitor": {
            "status": "available",
            "active_competitors": 2,
            "competitor_density_per_sq_km": 1.5,
        },
        "rent": {"status": "available", "median_rent_per_ping": 2_400.0},
        "catchment": {
            "status": "available",
            "catchment_id": "catchment-official-001",
            "cutoff_seconds": 600,
            "geom": {"type": "Polygon", "coordinates": []},
            "graph_version": "engineering",
            "routing_engine": "engineering",
            "travel_mode": "pedestrian",
        },
        "poi": {"status": "unavailable"},
        "traffic": {"status": "unavailable"},
        "mobility": {"status": "unavailable"},
        "event": {"status": "unavailable"},
        "coverage": {"overall_readiness": "ready", "domain_coverage": {}},
        "source_support": support,
        "component_manifest_refs": [
            {
                "component_id": "component-official-001",
                "component_kind": "CUSTOM",
                "contract_id": "emgi.site-market-context.v1",
                "sha256": "a" * 64,
                "feature_manifest_id": MANIFEST_ID,
            }
        ],
        "metadata": {
            "demand_score": 0.8,
            "format_score": 0.9,
            "ramp_score": 0.85,
            "cannibalization_score": 0.1,
            "economics_score": 0.95,
            "policy_score": 1.0,
        },
    }
    doc = SiteMarketContextDocument.from_dict(
        {
            "document_id": "smc-official-001",
            "generated_at": knowledge,
            "period_grain": PeriodGrain.MONTHLY.value,
            "period_key": "2026-12",
            "effective_as_of": effective,
            "knowledge_as_of": knowledge,
            "tenant_id": TENANT_ID,
            "source_support": support,
            "component_manifest_refs": child["component_manifest_refs"],
            "contexts": [child],
        }
    )
    payload = doc.to_dict()
    payload["contexts"][0].update(child["metadata"])
    feasibility = SiteFeasibilityService().evaluate_feasibility(
        site_id=SITE_ID,
        market_context=payload,
        surveys=[_survey(SITE_ID)],
        tenant_id=TENANT_ID,
    )
    economics = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site_market_context(
        market_context=payload,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=40_000.0),
    )
    sitescore = SiteScoreV3Service().evaluate(
        site_id=SITE_ID,
        manifest_id=MANIFEST_ID,
        market_context=payload,
        feasibility_doc=feasibility,
        economics_doc=economics,
        tenant_id=TENANT_ID,
    )
    decision = _build(
        market_context=payload,
        sitescore_doc=sitescore,
        feasibility_doc=feasibility,
        economics_doc=economics,
    )
    assert decision.admission is CandidateAdmission.ADMITTED
    assert decision.candidate_input is not None
    basis = dict(decision.evidence.financial_basis)
    assert basis["period_grain"] == "MONTHLY"
    assert basis["period_unit"] == "month"
    assert basis["effective_as_of"] == effective
    assert basis["knowledge_as_of"] == knowledge
    assert basis["as_of"] == effective
