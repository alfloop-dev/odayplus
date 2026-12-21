"""Real financial outputs must remain tied to this candidate's actual content.

These tests exercise the native input mapping, not authenticated HTTP ownership.
"""
from copy import deepcopy
from dataclasses import replace

import pytest

from modules.netplan.integrations.emgi import (
    CandidateAdmission,
    CandidateDecisionRequest,
    NetPlanEmgiIntegrationService,
)
from modules.site_economics.application.context_inputs import content_sha256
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
        "as_of": as_of,
        "currency": "TWD",
        "period_grain": "month",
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

    expected_basis = persisted_economics.metadata["financial_basis"]
    evidence_dict = candidate.evidence.to_dict()
    assert evidence_dict["financial_basis"]["as_of"] == expected_basis["as_of"] == as_of
    assert evidence_dict["financial_basis"]["currency"] == expected_basis["currency"] == "TWD"
    assert evidence_dict["financial_basis"]["period_grain"] == "month"
    assert evidence_dict["financial_basis"]["period_key"] == "2026-12"
    assert evidence_dict["financial_basis"]["horizon_months"] == expected_basis["horizon_months"]
    assert evidence_dict["financial_basis"]["assumption_version"] == expected_basis["assumption_version"]
    assert evidence_dict["financial_basis"]["assumptions_sha256"] == expected_basis["assumptions_sha256"]
    assert evidence_dict["financial_basis"]["source_version"] == expected_basis["source_version"] == "sim-unified-v1"
    assert evidence_dict["market_context_sha256"] == persisted_economics.source_market_context_sha256

    opsboard = OpsBoardEmgiApprovalService()
    packet = opsboard.open_review(
        netplan_doc,
        requested_by=ApprovalActor(subject_id="ops-user", roles=frozenset({Role.OPERATIONS_MANAGER})),
    )
    bundle = opsboard.evidence_bundle(packet.packet_id)
    assert bundle["document_digest"] == netplan_doc.digest
    assert bundle["candidate_evidence"][SITE_ID]["financial_basis"] == evidence_dict["financial_basis"]

    # Changing an assumption changes assumptions_sha256 and document_digest so old approval cannot apply.
    monkeypatch.undo()
    mutated_economics = econ_service.evaluate_site_market_context(
        market_context=context,
        tenant_id=TENANT_ID,
        overrides=SimulationOverrides(demand_multiplier=1.8, monthly_rent=45_000.0),
    )
    mutated_doc = NetPlanEmgiIntegrationService().build_plan_document(
        tenant_id=TENANT_ID,
        scenario_key="w17-same-version",
        manifest_id=MANIFEST_ID,
        market_context=context,
        requests=[CandidateDecisionRequest(SITE_ID, sitescore, feasibility, mutated_economics)],
    )
    assert mutated_economics.metadata["financial_basis"]["assumptions_sha256"] != expected_basis["assumptions_sha256"]
    assert mutated_doc.digest != packet.document_digest


@pytest.mark.parametrize(
    "tamper",
    ["as_of", "currency", "period_key", "source_version", "assumptions_sha256", "missing_financial_basis"],
)
def test_versioned_financial_basis_mismatch_is_withheld_by_netplan_adapter(tamper: str):
    from modules.site_economics import SimulationOverrides, SiteEconomicsService
    from modules.site_feasibility import SiteFeasibilityService
    from modules.sitescore.v3 import SiteScoreV3Service
    from tests.integration.test_netplan_emgi import _survey
    from tests.site_economics_fixtures import synthetic_g2_registry

    context = {
        **_market_context(),
        "tenant_id": TENANT_ID,
        "as_of": "2026-12-02T00:00:00+00:00",
        "currency": "TWD",
        "period_grain": "month",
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
    tampered_meta = deepcopy(economics.metadata)
    if tamper == "missing_financial_basis":
        tampered_meta.pop("financial_basis")
    elif tamper == "as_of":
        tampered_meta["financial_basis"]["as_of"] = "2026-12-03T00:00:00+00:00"
    elif tamper == "currency":
        tampered_meta["financial_basis"]["currency"] = "USD"
    elif tamper == "period_key":
        tampered_meta["financial_basis"]["period_key"] = "2026-11"
    elif tamper == "source_version":
        tampered_meta["financial_basis"]["source_version"] = "sim-other-v2"
    elif tamper == "assumptions_sha256":
        tampered_meta["financial_basis"]["assumptions_sha256"] = "0" * 64
    tampered_economics = replace(economics, metadata=tampered_meta)
    decision = _build(
        market_context=context,
        sitescore_doc=sitescore,
        feasibility_doc=feasibility,
        economics_doc=tampered_economics,
    )
    assert decision.admission is CandidateAdmission.WITHHELD_PROVENANCE
    assert decision.candidate_input is None
