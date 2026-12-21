from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.adlift import (
    AdCampaign,
    AdLiftService,
    EvidenceLevel,
    InMemoryAdLiftRepository,
    PreTrendStatus,
    Recommendation,
    StoreDayMetric,
    run_adlift_incrementality_batch,
    run_incrementality,
)
from tests.integration._authz import ADLIFT_HEADERS, AUDIT_HEADERS

GENERATED_AT = datetime(2026, 6, 28, 9, 0, tzinfo=UTC)

PRE_DAYS = tuple(range(1, 11))  # 2026-05-01 .. 2026-05-10
CAMPAIGN_DAYS = tuple(range(11, 21))  # 2026-05-11 .. 2026-05-20
GROSS_MARGIN_RATE = 0.5


def _metric(store_id: str, day: int, revenue: float) -> StoreDayMetric:
    return StoreDayMetric(
        store_id=store_id,
        business_date=date(2026, 5, day),
        revenue=revenue,
        gross_margin=revenue * GROSS_MARGIN_RATE,
        source_snapshot_ids=(f"pos-store-{store_id}-202605{day:02d}",),
    )


def _flat_observations(
    *,
    treatment_pre: float,
    treatment_post: float,
    control_pre: float,
    control_post: float,
    treatment_stores: tuple[str, ...] = ("t1", "t2"),
    control_stores: tuple[str, ...] = ("c1", "c2"),
    contaminated_store: str | None = None,
    contaminating_intervention_id: str = "promo-999",
) -> list[StoreDayMetric]:
    metrics: list[StoreDayMetric] = []
    for store in treatment_stores:
        for day in PRE_DAYS:
            metrics.append(_metric(store, day, treatment_pre))
        for day in CAMPAIGN_DAYS:
            metric = _metric(store, day, treatment_post)
            if store == contaminated_store:
                metric = StoreDayMetric(
                    store_id=metric.store_id,
                    business_date=metric.business_date,
                    revenue=metric.revenue,
                    gross_margin=metric.gross_margin,
                    active_intervention_ids=(contaminating_intervention_id,),
                    source_snapshot_ids=metric.source_snapshot_ids,
                )
            metrics.append(metric)
    for store in control_stores:
        for day in PRE_DAYS:
            metrics.append(_metric(store, day, control_pre))
        for day in CAMPAIGN_DAYS:
            metrics.append(_metric(store, day, control_post))
    return metrics


def _campaign(
    observations: list[StoreDayMetric],
    *,
    treatment_stores: tuple[str, ...] = ("t1", "t2"),
    control_stores: tuple[str, ...] = ("c1", "c2"),
    ad_spend: float = 1_000.0,
    campaign_id: str = "camp-spring",
    store_contexts: tuple[Any, ...] | None = None,
    include_clean_context: bool = True,
) -> AdCampaign:
    from modules.adlift.domain.incrementality import StoreContext

    resolved_contexts = (
        store_contexts
        if store_contexts is not None
        else (
            tuple(
                StoreContext(
                    store_id=sid,
                    event_status="clean",
                    context_as_of=date(2026, 5, 10),
                )
                for sid in dict.fromkeys((*treatment_stores, *control_stores))
            )
            if include_clean_context
            else ()
        )
    )
    return AdCampaign(
        campaign_id=campaign_id,
        name="Spring Paid Search",
        treatment_store_ids=treatment_stores,
        candidate_control_store_ids=control_stores,
        pre_period_start=date(2026, 5, 1),
        pre_period_end=date(2026, 5, 10),
        campaign_period_start=date(2026, 5, 11),
        campaign_period_end=date(2026, 5, 20),
        ad_spend=ad_spend,
        observations=tuple(observations),
        channel="paid_search",
        audience="lapsed_members",
        campaign_intervention_id="ad-int-camp-spring",
        store_contexts=resolved_contexts,
    )


def test_difference_in_differences_isolates_ad_lift_from_market_movement() -> None:
    # Control rises +100/day (market); treatment rises +300/day (market + ad).
    observations = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_300,
        control_pre=1_000,
        control_post=1_100,
    )
    report = run_incrementality(_campaign(observations), generated_at=GENERATED_AT)

    # Matched-pair DiD per store-day = (1300-1000) - (1100-1000) = 200; 10 days x 2 pairs = 4000.
    assert report.incremental_revenue == 4_000.0
    assert report.incremental_gross_margin == 2_000.0
    # Surface revenue is the raw observed treatment campaign revenue, kept separate.
    assert report.surface_revenue == 1_300 * 10 * 2
    # IROMI = incremental gross margin / ad spend = 2000 / 1000 (uses GM, not revenue).
    assert report.iromi == 2.0
    assert report.measurement_method == "DID"
    assert report.pre_trend_status is PreTrendStatus.PASS
    assert report.evidence_level is EvidenceLevel.L3_DID_VALIDATED
    assert report.causal_claim_allowed is True
    assert report.recommendation is Recommendation.SCALE
    assert not report.contamination


def test_break_even_lift_recommends_continue() -> None:
    # Treatment +200/day vs control +100/day -> DiD 100/day; GM 50/day; iromi = 1.0.
    observations = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_200,
        control_pre=1_000,
        control_post=1_100,
    )
    report = run_incrementality(_campaign(observations), generated_at=GENERATED_AT)

    assert report.incremental_gross_margin == 1_000.0
    assert report.iromi == 1.0
    assert report.evidence_level is EvidenceLevel.L3_DID_VALIDATED
    assert report.recommendation is Recommendation.CONTINUE


def test_unprofitable_lift_recommends_stop() -> None:
    # Treatment and control move together -> DiD ~0 -> iromi below break-even.
    observations = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_050,
        control_pre=1_000,
        control_post=1_100,
    )
    report = run_incrementality(_campaign(observations), generated_at=GENERATED_AT)

    assert report.iromi < 1.0
    assert report.evidence_level is EvidenceLevel.L3_DID_VALIDATED
    assert report.recommendation is Recommendation.STOP


def test_matched_controls_pair_nearest_pre_period_level() -> None:
    observations: list[StoreDayMetric] = []
    for day in PRE_DAYS:
        observations.append(_metric("t-high", day, 1_000))
        observations.append(_metric("t-low", day, 200))
        observations.append(_metric("c-high", day, 980))
        observations.append(_metric("c-low", day, 220))
    for day in CAMPAIGN_DAYS:
        observations.append(_metric("t-high", day, 1_200))
        observations.append(_metric("t-low", day, 250))
        observations.append(_metric("c-high", day, 1_050))
        observations.append(_metric("c-low", day, 230))

    report = run_incrementality(
        _campaign(
            observations,
            treatment_stores=("t-high", "t-low"),
            control_stores=("c-high", "c-low"),
        ),
        generated_at=GENERATED_AT,
    )

    pairs = {match.treatment_store_id: match.control_store_id for match in report.matched_controls}
    assert pairs == {"t-high": "c-high", "t-low": "c-low"}
    assert set(report.control_store_ids) == {"c-high", "c-low"}


def test_pre_trend_failure_caps_evidence_at_l2_and_blocks_causal_claim() -> None:
    # Treatment trends up through the pre-period while control stays flat:
    # parallel-trends assumption is violated (ODP-ML-05 §8.3, AC-07-02).
    observations: list[StoreDayMetric] = []
    for store in ("t1", "t2"):
        for day in PRE_DAYS:
            observations.append(_metric(store, day, 1_000 + day * 50))
        for day in CAMPAIGN_DAYS:
            observations.append(_metric(store, day, 1_800))
    for store in ("c1", "c2"):
        for day in PRE_DAYS:
            observations.append(_metric(store, day, 1_000))
        for day in CAMPAIGN_DAYS:
            observations.append(_metric(store, day, 1_050))

    report = run_incrementality(_campaign(observations), generated_at=GENERATED_AT)

    assert report.pre_trend_status is PreTrendStatus.FAIL
    assert report.pre_trend.slope_divergence > report.pre_trend.threshold
    assert report.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert report.causal_claim_allowed is False
    assert report.recommendation is Recommendation.INCONCLUSIVE


def test_contamination_in_window_caps_evidence_at_l2() -> None:
    observations = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_300,
        control_pre=1_000,
        control_post=1_100,
        contaminated_store="t1",
    )
    report = run_incrementality(_campaign(observations), generated_at=GENERATED_AT)

    # Even though pre-trend passes, intervention overlap fails the balance check.
    assert report.pre_trend_status is PreTrendStatus.PASS
    assert report.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert report.causal_claim_allowed is False
    assert [finding.store_id for finding in report.contamination] == ["t1"]
    assert report.contamination[0].intervention_ids == ("promo-999",)
    assert report.contamination[0].role == "treatment"


def test_no_control_group_is_before_after_and_blocks_causal_claim() -> None:
    observations: list[StoreDayMetric] = []
    for store in ("t1", "t2"):
        for day in PRE_DAYS:
            observations.append(_metric(store, day, 1_000))
        for day in CAMPAIGN_DAYS:
            observations.append(_metric(store, day, 1_300))

    report = run_incrementality(
        _campaign(observations, control_stores=()),
        generated_at=GENERATED_AT,
    )

    assert report.control_store_ids == ()
    assert report.pre_trend_status is PreTrendStatus.NOT_TESTED
    assert report.evidence_level is EvidenceLevel.L1_BEFORE_AFTER
    assert report.causal_claim_allowed is False
    assert report.recommendation is Recommendation.INCONCLUSIVE
    # Before/after change is still reported, just not as a causal estimate.
    assert report.incremental_revenue == 300 * 10 * 2


def test_writeback_targets_interventionops_and_label_registry() -> None:
    observations = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_300,
        control_pre=1_000,
        control_post=1_100,
    )
    report = run_incrementality(_campaign(observations), generated_at=GENERATED_AT)

    writeback = report.intervention_writeback
    assert writeback["intervention_type"] == "ad_campaign"
    assert writeback["campaign_id"] == "camp-spring"
    assert writeback["evidence_level"] == "L3"
    assert writeback["iromi"] == 2.0

    label = report.label_registry_entry
    assert label["label_type"] == "ad_incrementality"
    assert label["measurement_method"] == "DID"
    assert label["incremental_gross_margin"] == 2_000.0
    assert label["label_maturity_time"] == "2026-05-20"


def test_report_card_projection_matches_component_contract() -> None:
    observations = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_300,
        control_pre=1_000,
        control_post=1_100,
    )
    report = run_incrementality(_campaign(observations), generated_at=GENERATED_AT)
    card = report.to_report_card()

    assert set(card) == {
        "campaign",
        "treatmentStores",
        "controlStores",
        "preTrendStatus",
        "incrementalRevenue",
        "incrementalGrossMargin",
        "iromi",
        "evidenceLevel",
        "continueStopRecommendation",
    }
    assert card["campaign"] == "Spring Paid Search"
    assert card["incrementalRevenue"] == 4_000.0
    assert card["evidenceLevel"] == "L3"
    assert card["continueStopRecommendation"] == "SCALE"
    assert report.to_dict()["report_card"] == card


def test_service_versions_reports_per_campaign() -> None:
    repository = InMemoryAdLiftRepository()
    service = AdLiftService(repository=repository)
    campaign = _campaign(
        _flat_observations(
            treatment_pre=1_000,
            treatment_post=1_300,
            control_pre=1_000,
            control_post=1_100,
        )
    )

    first = service.evaluate([campaign], generated_at=GENERATED_AT)
    second = service.evaluate([campaign], generated_at=GENERATED_AT)

    assert first.reports[0].report_version == 1
    assert second.reports[0].report_version == 2
    assert repository.latest_for_campaign("camp-spring").report_version == 2


def test_batch_worker_succeeds_and_serialises() -> None:
    repository = InMemoryAdLiftRepository()
    campaign = _campaign(
        _flat_observations(
            treatment_pre=1_000,
            treatment_post=1_300,
            control_pre=1_000,
            control_post=1_100,
        )
    )

    result = run_adlift_incrementality_batch(
        campaigns=[campaign],
        job_id="adlift-job-1",
        generated_at=GENERATED_AT.isoformat(),
        repository=repository,
    )

    assert result.job_id == "adlift-job-1"
    assert result.status == "succeeded"
    payload = result.to_dict()
    assert payload["reports"][0]["evidence_level"] == "L3"
    assert payload["reports"][0]["report_card"]["iromi"] == 2.0


def test_adlift_api_runs_incrementality_and_is_idempotent() -> None:
    # The audit read is scoped to the reader's tenant, so the job runs in an
    # explicit tenant that an auditor of the same tenant reads back.
    tenant = {"x-tenant-id": "tenant-adlift"}
    client = TestClient(create_app(), headers={**ADLIFT_HEADERS, **tenant})
    campaign_payload: dict = {
        "campaign_id": "camp-api-001",
        "name": "API Spring Campaign",
        "channel": "paid_search",
        "treatment_store_ids": ["t1", "t2"],
        "candidate_control_store_ids": ["c1", "c2"],
        "pre_period_start": "2026-05-01",
        "pre_period_end": "2026-05-10",
        "campaign_period_start": "2026-05-11",
        "campaign_period_end": "2026-05-20",
        "ad_spend": 1_000.0,
        "observations": [],
        "store_contexts": [
            {"store_id": sid, "event_status": "clean", "context_as_of": "2026-05-10"}
            for sid in ("t1", "t2", "c1", "c2")
        ],
    }
    for store, pre, post in (
        ("t1", 1_000, 1_300),
        ("t2", 1_000, 1_300),
        ("c1", 1_000, 1_100),
        ("c2", 1_000, 1_100),
    ):
        for day in PRE_DAYS:
            campaign_payload["observations"].append(
                {
                    "store_id": store,
                    "business_date": f"2026-05-{day:02d}",
                    "revenue": pre,
                    "gross_margin_rate": GROSS_MARGIN_RATE,
                }
            )
        for day in CAMPAIGN_DAYS:
            campaign_payload["observations"].append(
                {
                    "store_id": store,
                    "business_date": f"2026-05-{day:02d}",
                    "revenue": post,
                    "gross_margin_rate": GROSS_MARGIN_RATE,
                }
            )

    body = {"generated_at": GENERATED_AT.isoformat(), "campaigns": [campaign_payload]}
    response = client.post(
        "/adlift/incrementality-jobs",
        json=body,
        headers={"x-correlation-id": "corr-adlift-1", "Idempotency-Key": "adlift-idem-1"},
    )

    assert response.status_code == 202
    data = response.json()
    assert data["created"] is True
    assert data["correlation_id"] == "corr-adlift-1"
    report = data["reports"][0]
    assert report["incremental_revenue"] == 4_000.0
    assert report["evidence_level"] == "L3"
    assert report["report_card"]["continueStopRecommendation"] == "SCALE"
    job_id = data["job_id"]

    replay = client.post(
        "/adlift/incrementality-jobs",
        json=body,
        headers={"x-correlation-id": "corr-adlift-1", "Idempotency-Key": "adlift-idem-1"},
    )
    assert replay.json()["created"] is False
    assert replay.json()["job_id"] == job_id

    reports = client.get("/adlift/reports", params={"evidence_level": "L3"})
    assert reports.json()["count"] == 1
    fetched = client.get("/adlift/reports/camp-api-001")
    assert fetched.json()["report_version"] == 1

    audit = client.get(
        "/audit/events",
        params={"correlation_id": "corr-adlift-1"},
        headers={**AUDIT_HEADERS, **tenant},
    )
    assert audit.status_code == 200, audit.text
    assert any(
        event["event_type"] == "adlift.incrementality_evaluated.v1"
        for event in audit.json()["events"]
    )


def _api_campaign_payload(
    *, campaign_id: str, treatment_reports_during_campaign: bool
) -> dict:
    payload: dict = {
        "campaign_id": campaign_id,
        "name": f"API Campaign {campaign_id}",
        "channel": "paid_search",
        "treatment_store_ids": ["t1", "t2"],
        "candidate_control_store_ids": ["c1", "c2"],
        "pre_period_start": "2026-05-01",
        "pre_period_end": "2026-05-10",
        "campaign_period_start": "2026-05-11",
        "campaign_period_end": "2026-05-20",
        "ad_spend": 1_000.0,
        "observations": [],
        "store_contexts": [
            {"store_id": sid, "event_status": "clean", "context_as_of": "2026-05-10"}
            for sid in ("t1", "t2", "c1", "c2")
        ],
    }
    for store, pre, post in (
        ("t1", 1_000, 1_300),
        ("t2", 1_000, 1_300),
        ("c1", 1_000, 1_100),
        ("c2", 1_000, 1_100),
    ):
        is_treatment = store.startswith("t")
        for day in PRE_DAYS:
            payload["observations"].append(
                {
                    "store_id": store,
                    "business_date": f"2026-05-{day:02d}",
                    "revenue": pre,
                    "gross_margin_rate": GROSS_MARGIN_RATE,
                }
            )
        if is_treatment and not treatment_reports_during_campaign:
            continue
        for day in CAMPAIGN_DAYS:
            payload["observations"].append(
                {
                    "store_id": store,
                    "business_date": f"2026-05-{day:02d}",
                    "revenue": post,
                    "gross_margin_rate": GROSS_MARGIN_RATE,
                }
            )
    return payload


def test_report_listing_survives_an_unassessable_report() -> None:
    """One unassessable report must not break the filtered listing.

    ADR-0004 D3 made `evidence_level` optional, so `/adlift/reports` can no
    longer dereference it unconditionally. Without the guard, a single campaign
    whose treatment stores went dark turns *every* filtered call into a 500 --
    including calls asking for an entirely different level.
    """
    client = TestClient(create_app(), headers=ADLIFT_HEADERS)
    body = {
        "generated_at": GENERATED_AT.isoformat(),
        "campaigns": [
            _api_campaign_payload(
                campaign_id="camp-readable", treatment_reports_during_campaign=True
            ),
            _api_campaign_payload(
                campaign_id="camp-dark", treatment_reports_during_campaign=False
            ),
        ],
    }
    created = client.post(
        "/adlift/incrementality-jobs",
        json=body,
        headers={"Idempotency-Key": "adlift-idem-unassessable"},
    )
    assert created.status_code == 202

    reports = {
        report["campaign_id"]: report for report in created.json()["reports"]
    }
    assert reports["camp-dark"]["evidence_level"] is None
    assert reports["camp-dark"]["evidence_assessable"] is False
    assert reports["camp-dark"]["insufficiency_reason_code"] == "NO_TREATMENT_DATA"
    assert (
        reports["camp-dark"]["report_card"]["evidenceLevel"] == "INSUFFICIENT_EVIDENCE"
    )

    filtered = client.get("/adlift/reports", params={"evidence_level": "L3"})
    assert filtered.status_code == 200
    assert [item["campaign_id"] for item in filtered.json()["items"]] == [
        "camp-readable"
    ]

    unfiltered = client.get("/adlift/reports")
    assert unfiltered.status_code == 200
    assert {item["campaign_id"] for item in unfiltered.json()["items"]} == {
        "camp-readable",
        "camp-dark",
    }


def _seed_adlift_store(engine, store_id: str, tenant_id: str) -> None:
    brand_id = "00000000-0000-0000-0000-000000000002"
    addr_id = "00000000-0000-0000-0000-000000000003"
    engine.execute(
        "INSERT OR IGNORE INTO tenants (tenant_id, tenant_name, status) VALUES (?, ?, ?)",
        (tenant_id, f"Tenant {tenant_id}", "active"),
    )
    engine.execute(
        "INSERT OR IGNORE INTO brands (brand_id, tenant_id, brand_code, brand_name) VALUES (?, ?, ?, ?)",
        (brand_id, tenant_id, "BRAND-AD", "Brand Ad"),
    )
    engine.execute(
        "INSERT OR IGNORE INTO address_locations (address_id, raw_address) VALUES (?, ?)",
        (addr_id, "456 Ad Ave"),
    )
    engine.execute(
        "INSERT OR IGNORE INTO stores (store_id, tenant_id, brand_id, store_name, address_id) VALUES (?, ?, ?, ?, ?)",
        (store_id, tenant_id, brand_id, f"Store {store_id}", addr_id),
    )


def _open_and_execute_ad_case(
    workflow,
    *,
    store_id: str,
    campaign_id: str,
    tenant_id: str,
    executed_at: datetime,
    dataset_version: str = "sim-v2026.12",
):
    from datetime import timedelta

    from modules.intervention.domain.lifecycle import POLICY_VERSION, InterventionKind

    planned_start = executed_at - timedelta(hours=1)
    planned_end = executed_at + timedelta(days=14)
    case = workflow.open_case(
        store_id=store_id,
        kind=InterventionKind.AD_CAMPAIGN,
        trigger_ref=f"adlift:{campaign_id}",
        expected_outcome="incremental gross margin lift",
        planned_start=planned_start,
        planned_end=planned_end,
        created_by="mkt-creator",
        action_spec={"campaign_id": campaign_id},
        source_spec={  # Server-supplied; a caller's action_spec cannot carry it.
            "action_outcome_binding": {
                "source_module": "adlift",
                "action_ref": campaign_id,
                "tenant_id": tenant_id,
                "policy_version": POLICY_VERSION,
                "dataset_version": dataset_version,
                "external_delivery_executed": False,
                "exploration_enabled": False,
            },
        },
    )
    workflow.check_eligibility(case.intervention_id, eligible=True, actor="mkt-creator")
    workflow.propose_action(
        case.intervention_id,
        action_spec={"channel": "paid_search"},
        actor="mkt-creator",
    )
    workflow.check_conflict(case.intervention_id, actor="mkt-creator")
    workflow.submit_for_approval(case.intervention_id, actor="mkt-creator")
    workflow.approve(case.intervention_id, actor="ops-manager", reason="approved ad test")
    return workflow.execute(
        case.intervention_id, executor="ops-runner", executed_at=executed_at
    )


def test_adlift_writeback_respects_maturity_and_reads_back_from_durable_repositories(
    tmp_path,
) -> None:
    """AdLift report -> immature writeback -> mature sweep -> idempotent replay -> durable readback."""
    from datetime import timedelta

    import pytest

    from modules.intervention.application.workflow import InterventionWorkflow
    from modules.intervention.domain.lifecycle import (
        CALCULATION_VERSION,
        POLICY_VERSION,
        InterventionError,
        InterventionStatus,
    )
    from modules.intervention.workers.observation_worker import run_observation_sweep
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import (
        DurableAdLiftRepository,
        DurableInterventionRepository,
        DurableLabelRegistry,
    )

    engine = SqliteEngine(tmp_path / "adlift-writeback-durable.db")
    try:
        tenant_id = "00000000-0000-0000-0000-000000000001"
        _seed_adlift_store(engine, "t1", tenant_id)
        doc_store = SqliteDocumentStore(engine)
        adlift_repo = DurableAdLiftRepository(doc_store)
        intervention_repo = DurableInterventionRepository(doc_store)
        label_registry = DurableLabelRegistry(doc_store)
        audit_log = DurableAuditLog(engine)

        workflow = InterventionWorkflow(
            repository=intervention_repo,
            audit_log=audit_log,
            label_hooks=[label_registry],
        )
        service = AdLiftService(repository=adlift_repo, intervention_workflow=workflow)

        observations = _flat_observations(
            treatment_pre=1_000,
            treatment_post=1_300,
            control_pre=1_000,
            control_post=1_100,
        )
        # This native case is one store: compute actuals for that store only.
        observations = [metric for metric in observations if metric.store_id in {"t1", "c1"}]
        campaign = _campaign(observations, treatment_stores=("t1",), control_stores=("c1",),
            campaign_id="camp-durable-1")
        evaluated = service.evaluate([campaign], generated_at=GENERATED_AT)
        report = evaluated.reports[0]

        exec_time = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        immature_time = exec_time + timedelta(days=5)
        mature_time = exec_time + timedelta(days=22)

        case = _open_and_execute_ad_case(
            workflow,
            store_id="t1",
            campaign_id="camp-durable-1",
            tenant_id=tenant_id,
            executed_at=exec_time,
        )

        # Immature writeback stays in EVALUATING, disqualified, zeroed figures, no external delivery.
        immature_wb = service.writeback_to_intervention(
            case.intervention_id,
            campaign_id="camp-durable-1",
            actor="adlift-worker",
            report=report,
            now=immature_time,
            tenant_id=tenant_id,
            dataset_version="sim-v2026.12",
            correlation_id="corr-adlift-wb-1",
        )
        assert immature_wb.status == "EVALUATING"
        assert immature_wb.observation_mature is False
        assert immature_wb.outcome_qualified is False
        assert immature_wb.external_delivery_executed is False
        assert "observation_window_not_mature" in immature_wb.disqualification_reasons
        assert workflow.get(case.intervention_id).effect.incremental_gross_margin == 0.0

        # Mature sweep completes evaluation once and writes durable label + audit.
        events_before = len(audit_log.list_events(tenant_id=tenant_id))
        sweep = run_observation_sweep(
            workflow,
            job_id="sweep-ad-mature",
            now=mature_time,
            tenant_id=tenant_id,
            adlift_repository=adlift_repo,
            auto_evaluate=True,
            expected_policy_version=POLICY_VERSION,
            expected_dataset_version="sim-v2026.12",
            correlation_id="corr-adlift-sweep-1",
        )
        assert sweep.matured_ids == (case.intervention_id,)
        assert sweep.evaluated_ids == (case.intervention_id,)
        assert sweep.qualified_ids == (case.intervention_id,)
        assert len(audit_log.list_events(tenant_id=tenant_id)) == events_before + 1

        # Idempotent writeback replay on COMPLETED returns replayed=True without duplicate writes.
        replay = service.writeback_to_intervention(
            case.intervention_id,
            campaign_id="camp-durable-1",
            actor="adlift-worker",
            report=report,
            now=mature_time,
            tenant_id=tenant_id,
            dataset_version="sim-v2026.12",
        )
        assert replay.replayed is True
        assert replay.status == "COMPLETED"
        assert replay.outcome_qualified is True
        assert replay.external_delivery_executed is False
        assert len(audit_log.list_events(tenant_id=tenant_id)) == events_before + 1

        # A newer AdLift report version cannot overwrite an already COMPLETED intervention.
        second_report = service.evaluate([campaign], generated_at=mature_time).reports[0]
        assert second_report.report_version == 2
        with pytest.raises(InterventionError, match="cannot write back"):
            service.writeback_to_intervention(
                case.intervention_id,
                campaign_id="camp-durable-1",
                actor="adlift-worker",
                report=second_report,
                now=mature_time,
                tenant_id=tenant_id,
                dataset_version="sim-v2026.12",
            )

        # Read back from existing durable repositories by action, snapshot, window, calc version & audit.
        expected_calc = (
            f"{CALCULATION_VERSION}|adlift:"
            f"{report.model_version}:{report.feature_version}:{report.policy_version}"
        )
        readbacks = workflow.query_action_outcomes(
            tenant_id=tenant_id,
            action_ref="camp-durable-1",
            action_version="report-v1",
            snapshot_id="pos-store-t1-20260511",
            observation_start=exec_time,
            observation_end=mature_time,
            calculation_version=expected_calc,
            audit_event_id=replay.audit_event_id,
            qualified_only=True,
            mature_only=True,
        )
        assert len(readbacks) == 1
        rb = readbacks[0]
        assert rb.intervention.status is InterventionStatus.COMPLETED
        assert rb.effect is not None
        assert rb.effect.evidence_level is EvidenceLevel.L3_DID_VALIDATED
        assert rb.effect.incremental_gross_margin == 1_000.0
        assert rb.label is not None
        assert rb.label.audit_event_id == rb.effect.audit_event_id
        assert rb.label.control_store_ids == ("c1",)
        assert rb.label.external_delivery_executed is False
    finally:
        engine.close()


def test_adlift_writeback_rejects_same_version_changed_report_before_and_after_completion() -> None:
    from dataclasses import replace
    from datetime import timedelta

    import pytest

    from modules.intervention.application.workflow import InterventionWorkflow
    from modules.intervention.domain.lifecycle import InterventionError
    from modules.intervention.infrastructure.repositories import InMemoryLabelRegistry

    registry = InMemoryLabelRegistry()
    workflow = InterventionWorkflow(label_hooks=[registry])
    service = AdLiftService(intervention_workflow=workflow)
    campaign = _campaign(_flat_observations(
        treatment_pre=1_000, treatment_post=1_300, control_pre=1_000, control_post=1_100,
        contaminated_store="t1", treatment_stores=("t1",), control_stores=("c1",),
    ), treatment_stores=("t1",), control_stores=("c1",), campaign_id="camp-contam")
    report = service.evaluate([campaign], generated_at=GENERATED_AT).reports[0]
    assert report.contamination
    exec_time = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
    case = _open_and_execute_ad_case(
        workflow, store_id="t1", campaign_id=campaign.campaign_id,
        tenant_id="tenant-a", executed_at=exec_time,
    )
    kwargs = dict(
        campaign_id=campaign.campaign_id, actor="adlift-worker", tenant_id="tenant-a",
        dataset_version="sim-v2026.12", now=exec_time + timedelta(days=22),
    )
    for completed in (False, True):
        before = workflow.get(case.intervention_id)
        label_before = registry.get(case.intervention_id)
        events_before = len(workflow.audit_log.list_events())
        for forged in (
            replace(report, contamination=()),
            replace(report, incremental_revenue=report.incremental_revenue + 100.0),
            replace(report, source_snapshot_ids=("different-source",)),
            replace(report, store_results=(replace(report.store_results[0],
                incremental_revenue=report.store_results[0].incremental_revenue + 100.0),)),
        ):
            with pytest.raises(InterventionError, match="report content differs"):
                service.writeback_to_intervention(case.intervention_id, report=forged, **kwargs)
            assert workflow.get(case.intervention_id) == before
            assert registry.get(case.intervention_id) == label_before
            assert len(workflow.audit_log.list_events()) == events_before
        # An exact copy of the persisted report is valid; a completed replay is read-only.
        valid = service.writeback_to_intervention(case.intervention_id, report=replace(report), **kwargs)
        assert valid.replayed is completed
        assert not valid.outcome_qualified
        assert "confounder:contamination" in valid.disqualification_reasons
        assert not workflow.get(case.intervention_id).effect.can_claim_causal
        if completed:
            assert len(workflow.audit_log.list_events()) == events_before


def test_adlift_writeback_counterexamples_and_guards() -> None:
    """AdLift writeback disqualifies no-control, contaminated, outage, and dark cases; rejects cross-tenant & drift."""
    from datetime import timedelta

    import pytest

    from modules.intervention.application.workflow import InterventionWorkflow
    from modules.intervention.domain.lifecycle import (
        ConfounderEvent,
        InterventionError,
    )
    from modules.intervention.domain.lifecycle import (
        Recommendation as InterventionRecommendation,
    )
    from modules.intervention.infrastructure.repositories import (
        InMemoryInterventionRepository,
        InMemoryLabelRegistry,
    )
    from modules.intervention.workers.observation_worker import run_observation_sweep

    exec_time = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
    mature_time = exec_time + timedelta(days=22)

    def _run_case(campaign: AdCampaign, *, extra_confounders=()):
        adlift_repo = InMemoryAdLiftRepository()
        label_reg = InMemoryLabelRegistry()
        wf = InterventionWorkflow(
            repository=InMemoryInterventionRepository(),
            label_hooks=[label_reg],
        )
        svc = AdLiftService(repository=adlift_repo, intervention_workflow=wf)
        report = svc.evaluate([campaign], generated_at=GENERATED_AT).reports[0]
        case = _open_and_execute_ad_case(
            wf,
            store_id="t1",
            campaign_id=campaign.campaign_id,
            tenant_id="tenant-a",
            executed_at=exec_time,
        )
        wb = svc.writeback_to_intervention(
            case.intervention_id,
            campaign_id=campaign.campaign_id,
            actor="adlift-worker",
            report=report,
            now=mature_time,
            tenant_id="tenant-a",
            dataset_version="sim-v2026.12",
            extra_confounders=extra_confounders,
        )
        return wf, label_reg, svc, case, wb

    # 1. No control group -> disqualified, L1, INCONCLUSIVE.
    no_ctrl_obs = [
        _metric(store, day, 1_000 if day <= 10 else 1_300)
        for store in ("t1",)
        for day in (*PRE_DAYS, *CAMPAIGN_DAYS)
    ]
    wf_nc, _, _, case_nc, wb_nc = _run_case(_campaign(no_ctrl_obs,
        treatment_stores=("t1",), control_stores=(), campaign_id="camp-nc"))
    assert wb_nc.outcome_qualified is False
    assert "no_control_group" in wb_nc.disqualification_reasons
    assert wf_nc.get(case_nc.intervention_id).effect.can_claim_causal is False
    assert wf_nc.get(case_nc.intervention_id).effect.recommendation is InterventionRecommendation.INCONCLUSIVE

    # 2. Contamination (concurrent promotion) -> capped at L2, disqualified, INCONCLUSIVE.
    contam_obs = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_300,
        control_pre=1_000,
        control_post=1_100,
        contaminated_store="t1",
        contaminating_intervention_id="promo-concurrent-1",
        treatment_stores=("t1",), control_stores=("c1",),
    )
    wf_ct, reg_ct, _, case_ct, wb_ct = _run_case(_campaign(contam_obs,
        treatment_stores=("t1",), control_stores=("c1",), campaign_id="camp-contam"))
    assert wb_ct.outcome_qualified is False
    assert "confounder:contamination" in wb_ct.disqualification_reasons
    assert wf_ct.get(case_ct.intervention_id).effect.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert wf_ct.get(case_ct.intervention_id).effect.can_claim_causal is False
    assert reg_ct.get(case_ct.intervention_id).confounders[0].source_ref == "promo-concurrent-1"

    # 3. Equipment outage confounder -> capped at L2, disqualified, INCONCLUSIVE.
    clean_obs = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_300,
        control_pre=1_000,
        control_post=1_100,
        treatment_stores=("t1",), control_stores=("c1",),
    )
    outage = ConfounderEvent(
        event_id="outage-t1-1",
        kind="equipment_outage",
        store_id="t1",
        started_at=exec_time + timedelta(days=2),
        ended_at=exec_time + timedelta(days=3),
    )
    wf_out, _, _, case_out, wb_out = _run_case(
        _campaign(clean_obs, treatment_stores=("t1",), control_stores=("c1",), campaign_id="camp-outage"),
        extra_confounders=(outage,),
    )
    assert wb_out.outcome_qualified is False
    assert "confounder:equipment_outage" in wb_out.disqualification_reasons
    assert wf_out.get(case_out.intervention_id).effect.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert wf_out.get(case_out.intervention_id).effect.can_claim_causal is False

    # 4. Unassessable (NO_TREATMENT_DATA) -> L0, cannot claim effect or causal, zeroed figures.
    dark_obs = [
        _metric(store, day, 1_000)
        for store in ("t1", "c1")
        for day in PRE_DAYS
    ] + [
        _metric(store, day, 1_100)
        for store in ("c1",)
        for day in CAMPAIGN_DAYS
    ]
    wf_dk, _, _, case_dk, wb_dk = _run_case(_campaign(dark_obs,
        treatment_stores=("t1",), control_stores=("c1",), campaign_id="camp-dark-wb"))
    assert wb_dk.outcome_qualified is False
    assert "unassessable:NO_TREATMENT_DATA" in wb_dk.disqualification_reasons
    dark_eff = wf_dk.get(case_dk.intervention_id).effect
    assert dark_eff.evidence_level is EvidenceLevel.L0_ANECDOTAL
    assert dark_eff.can_claim_effect is False
    assert dark_eff.can_claim_causal is False
    assert dark_eff.incremental_gross_margin == 0.0

    # 5. Cross-tenant, version drift, and observation sweep auto-collection.
    adlift_repo = InMemoryAdLiftRepository()
    label_reg = InMemoryLabelRegistry()
    wf = InterventionWorkflow(
        repository=InMemoryInterventionRepository(),
        label_hooks=[label_reg],
    )
    svc = AdLiftService(repository=adlift_repo, intervention_workflow=wf)
    report = svc.evaluate([_campaign(clean_obs, treatment_stores=("t1",), control_stores=("c1",),
        campaign_id="camp-sweep-ad")], generated_at=GENERATED_AT).reports[0]
    case_sw = _open_and_execute_ad_case(
        wf,
        store_id="t1",
        campaign_id="camp-sweep-ad",
        tenant_id="tenant-a",
        executed_at=exec_time,
    )
    with pytest.raises(InterventionError, match="cross-tenant"):
        svc.writeback_to_intervention(
            case_sw.intervention_id,
            campaign_id="camp-sweep-ad",
            actor="adlift-worker",
            report=report,
            now=mature_time,
            tenant_id="tenant-foreign",
        )
    with pytest.raises(InterventionError, match="version drift"):
        svc.writeback_to_intervention(
            case_sw.intervention_id,
            campaign_id="camp-sweep-ad",
            actor="adlift-worker",
            report=report,
            now=mature_time,
            tenant_id="tenant-a",
            expected_dataset_version="ds-drifted",
        )

    sweep_res = run_observation_sweep(
        wf,
        job_id="sweep-ad-auto",
        now=mature_time,
        tenant_id="tenant-a",
        adlift_repository=adlift_repo,
        auto_evaluate=True,
    )
    assert sweep_res.collected_ids == ()
    assert sweep_res.evaluated_ids == ()
    assert sweep_res.skipped_ids == (case_sw.intervention_id,)
    assert "canonical campaign authority required" in sweep_res.skip_reasons[case_sw.intervention_id]
    assert label_reg.get(case_sw.intervention_id) is None
    # The explicit local/POC report path remains available, not a global latest fallback.
    svc.writeback_to_intervention(case_sw.intervention_id, campaign_id="camp-sweep-ad",
        actor="adlift-worker", report=report, now=mature_time, tenant_id="tenant-a")
    # Repeat sweep is idempotent (no-op).
    assert (
        run_observation_sweep(
            wf,
            job_id="sweep-ad-repeat",
            now=mature_time,
            tenant_id="tenant-a",
            adlift_repository=adlift_repo,
            auto_evaluate=True,
        ).evaluated_ids
        == ()
    )


@pytest.mark.parametrize("fault", ["clean", "new_readiness", "collected_new_readiness", "dataset_drift", "source_drift",
    "foreign_report", "foreign_tenant"])
def test_canonical_case_analysis_authority_shared_by_writeback_and_sweep(tmp_path, monkeypatch, fault):
    """Real authenticated native case + SQL report/readiness/audit, no ad delivery.

    An independent analysis or a same-campaign foreign report must never become
    this case's result merely by being the globally newest report.
    """
    from dataclasses import replace
    from datetime import timedelta

    from modules.adlift.domain.campaign_authority import content_digest
    from modules.intervention.application.workflow import InterventionWorkflow
    from modules.intervention.domain.lifecycle import InterventionError
    from modules.intervention.workers.observation_worker import run_observation_sweep
    from tests.integration.test_adlift_campaign_budget_authority import (
        TENANT,
        analyze,
        case,
        initialize_authority,
        lifecycle,
    )

    with case(tmp_path / (fault + ".sqlite3"), monkeypatch) as c:
        campaign, native = initialize_authority(c)
        executed_at = datetime(2026, 5, 11, tzinfo=UTC)
        response = lifecycle(c, native, "execute", actor="executor",
            extra={"executed_at": executed_at.isoformat()})
        assert response.status_code == 200, response.text
        workflow = InterventionWorkflow(repository=c.bundle.intervention_repository,
            audit_log=c.bundle.audit_log, label_hooks=[c.bundle.intervention_label_registry],
            campaign_budget_authority=c.authority)
        service = AdLiftService(repository=c.bundle.adlift_repository, intervention_workflow=workflow)
        repo = c.bundle.adlift_campaign_repository.for_tenant(TENANT)
        ready, version = repo.readiness(campaign["campaign_id"], campaign["revision"])
        assert analyze(c, campaign, key="executed-analysis", changes={
            "observations": _native_panel(campaign, treatment_post=1300)}).status_code == 202
        outcome_report = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        selected_report = None
        tenant = TENANT
        if fault == "collected_new_readiness":
            initial = service.writeback_to_intervention(native, campaign_id=campaign["campaign_id"],
                actor="outcome-worker", tenant_id=TENANT, now=executed_at + timedelta(days=5))
            assert not initial.observation_mature and not initial.outcome_qualified
        if fault in {"new_readiness", "collected_new_readiness"}:
            # The public outcome path no longer replaces approval readiness.
            # Exercise corrupted persisted approval evidence explicitly instead.
            changed = c.bundle.adlift_repository.save_report(ready.report)
            repo.save_readiness(replace(ready, report=changed,
                report_sha256=content_digest(changed.to_dict())), expected=version)
        elif fault == "dataset_drift":
            repo.save_readiness(replace(ready, declared_data_version="unbound-data-version"), expected=version)
        elif fault == "source_drift":
            changed = replace(ready.report, source_snapshot_ids=("foreign-source",))
            repo.save_readiness(replace(ready, report=changed,
                report_sha256=content_digest(changed.to_dict())), expected=version)
        elif fault == "foreign_report":
            selected_report = c.bundle.adlift_repository.save_report(replace(ready.report,
                source_snapshot_ids=("other-tenant-source",)))
        elif fault == "foreign_tenant":
            tenant = "foreign-tenant"

        mature_at = executed_at + timedelta(days=30)
        before = workflow.get(native)
        before_label = c.bundle.intervention_label_registry.get(native)
        result_events = [e for e in c.bundle.audit_log.list_events() if e.resource == f"intervention/{native}"]
        kwargs = dict(campaign_id=campaign["campaign_id"], actor="outcome-worker",
            tenant_id=tenant, report=selected_report, now=mature_at)
        if fault != "clean":
            with pytest.raises(InterventionError):
                service.writeback_to_intervention(native, **kwargs)
            assert workflow.get(native) == before
            assert c.bundle.intervention_label_registry.get(native) == before_label
            assert [e for e in c.bundle.audit_log.list_events()
                if e.resource == f"intervention/{native}"] == result_events
        else:
            first = service.writeback_to_intervention(native, **kwargs)
            assert first.outcome_qualified and first.observation_mature
            assert not first.external_delivery_executed
            frozen = workflow.get(native)
            events = c.bundle.audit_log.list_events()
            replay = service.writeback_to_intervention(native, **kwargs)
            assert replay.replayed and replay.audit_event_id == first.audit_event_id
            assert workflow.get(native) == frozen
            assert c.bundle.audit_log.list_events() == events
            readback = workflow.get_action_outcome_readback(native, tenant_id=TENANT)
            assert readback.outcome.report_id == outcome_report.report_id
            assert readback.outcome.dataset_version == ready.declared_data_version
            assert readback.label.audit_event_id == readback.effect.audit_event_id == first.audit_event_id
            return

        sweep = run_observation_sweep(workflow, job_id="canonical-source-check", now=mature_at,
            tenant_id=tenant, auto_evaluate=True, adlift_repository=c.bundle.adlift_repository)
        if fault == "foreign_report":
            # Global latest is foreign; the case's original canonical report is used.
            assert sweep.evaluated_ids == (native,)
            assert sweep.qualified_ids == (native,)
            assert workflow.get(native).outcome.report_id == outcome_report.report_id
            assert workflow.get(native).outcome.report_version == outcome_report.report_version
            assert workflow.get(native).outcome.source_snapshot_ids == outcome_report.store_results[0].source_snapshot_ids
        else:
            assert sweep.evaluated_ids == ()
            assert sweep.skipped_ids == (native,)
            assert workflow.get(native) == before
            assert c.bundle.intervention_label_registry.get(native) == before_label
            assert [e for e in c.bundle.audit_log.list_events()
                if e.resource == f"intervention/{native}"] == result_events


@pytest.mark.parametrize("entry", ["writeback", "collection", "sweep"])
def test_canonical_adlift_multi_store_actuals_are_read_from_each_original_pair(
    tmp_path, monkeypatch, entry,
):
    """Authenticated API -> model/SQL report -> unequal, attributable store results.

    Readiness and executed actuals have distinct report/job identities, and the
    actual completed job is bound to both original native cases.
    """
    from dataclasses import replace

    from modules.intervention.application.workflow import InterventionWorkflow
    from modules.intervention.workers.observation_worker import run_observation_sweep
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import DurableAdLiftRepository
    from tests.integration.test_adlift_campaign_budget_authority import (
        CONTROLS,
        TENANT,
        analyze,
        case,
        create,
        decide,
        lifecycle,
        pending,
    )
    from tests.integration.test_adlift_campaign_configuration_authority import OTHER, STORE

    path = tmp_path / (entry + "-multi-store.sqlite3")
    with case(path, monkeypatch) as c:
        campaign = create(c, stores=(STORE, OTHER))
        metrics = _flat_observations(treatment_pre=1000, treatment_post=1300,
            control_pre=1000, control_post=1100, treatment_stores=(STORE,), control_stores=(CONTROLS[0],))
        metrics += _flat_observations(treatment_pre=1000, treatment_post=1700,
            control_pre=1000, control_post=1100, treatment_stores=(OTHER,), control_stores=(CONTROLS[1],))
        metrics = [replace(metric, ad_spend=(3.0 if metric.store_id == STORE else 7.0))
            if metric.store_id in (STORE, OTHER) and metric.business_date.day in CAMPAIGN_DAYS
            else metric for metric in metrics]
        metrics = [replace(metric, event_status="clean") for metric in metrics]
        analyzed = analyze(c, campaign, changes={"observations": [m.to_dict() for m in metrics]})
        assert analyzed.status_code == 202, analyzed.text
        report = c.bundle.adlift_repository.history(campaign["campaign_id"])[0]
        assert report.incremental_revenue == 8000.0
        assert report.incremental_gross_margin == 4000.0
        assert [(row.store_id, row.incremental_revenue, row.incremental_gross_margin, row.ad_spend)
            for row in report.store_results] == [(STORE, 2000.0, 1000.0, 30.0), (OTHER, 6000.0, 3000.0, 70.0)]
        assert report.to_dict()["store_results"] == [row.to_dict() for row in report.store_results]
        natives = [pending(c, campaign, store) for store in (STORE, OTHER)]
        for native in natives:
            assert decide(c, native).status_code == 200
        for native in natives:
            executed = lifecycle(c, native, "execute", actor="executor",
                extra={"executed_at": datetime(2026, 5, 11, tzinfo=UTC).isoformat()})
            assert executed.status_code == 200, executed.text
        outcome_job = analyze(c, campaign, key="executed-multi-store",
            changes={"observations": [m.to_dict() for m in metrics]})
        assert outcome_job.status_code == 202, outcome_job.text
        readiness_report = report
        report = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        assert report.report_id != readiness_report.report_id
        reader = SqliteEngine(path)
        try:
            assert DurableAdLiftRepository(SqliteDocumentStore(reader)).history(campaign["campaign_id"]) == [readiness_report, report]
        finally:
            reader.close()
        workflow = InterventionWorkflow(repository=c.bundle.intervention_repository,
            audit_log=c.bundle.audit_log, label_hooks=[c.bundle.intervention_label_registry],
            campaign_budget_authority=c.authority)
        service = AdLiftService(repository=c.bundle.adlift_repository, intervention_workflow=workflow)
        if entry == "sweep":
            swept = run_observation_sweep(workflow, job_id="multi-store-actuals", now=GENERATED_AT,
                tenant_id=TENANT, auto_evaluate=True, adlift_repository=c.bundle.adlift_repository)
            # The analysis request already collected both cases from its receipt.
            assert swept.skipped_ids == swept.collected_ids == ()
            assert set(swept.evaluated_ids) == set(swept.qualified_ids) == set(natives)
        else:
            for native in natives:
                if entry == "collection":
                    workflow.collect_adlift_outcome(native, report=report, actor="outcome-worker", tenant_id=TENANT,
                        idempotency_key=f"adlift:{report.campaign_id}:{report.report_id}:v{report.report_version}:{native}")
                    workflow.evaluate_effect(native, actor="outcome-worker", tenant_id=TENANT, now=GENERATED_AT)
                else:
                    service.writeback_to_intervention(native, campaign_id=campaign["campaign_id"],
                        report=report, actor="outcome-worker", tenant_id=TENANT, now=GENERATED_AT)
        for native, row in zip(natives, report.store_results, strict=True):
            readback = workflow.get_action_outcome_readback(native, tenant_id=TENANT)
            assert readback.outcome.incremental_revenue == readback.effect.incremental_revenue == row.incremental_revenue
            assert readback.outcome.incremental_gross_margin == readback.effect.incremental_gross_margin == row.incremental_gross_margin
            assert readback.outcome.treatment_store_ids == (row.store_id,)
            assert readback.outcome.control_store_ids == row.control_store_ids
            assert readback.outcome.source_snapshot_ids == row.source_snapshot_ids
            assert readback.outcome.ad_spend == row.ad_spend  # No duplicated campaign budget.
            assert readback.outcome.report_id == report.report_id
            assert readback.label.audit_event_id == readback.effect.audit_event_id
            events = c.bundle.audit_log.list_events()
            assert service.writeback_to_intervention(native, campaign_id=campaign["campaign_id"],
                report=report, actor="outcome-worker", tenant_id=TENANT, now=GENERATED_AT).replayed
            assert c.bundle.audit_log.list_events() == events
        assert c.bundle.audit_log.verify_chain().ok


@pytest.mark.parametrize("fault", ["missing", "duplicate", "wrong_store", "wrong_control"])
def test_adlift_missing_or_misbound_store_actuals_never_fall_back_to_totals(fault):
    from dataclasses import replace

    from modules.intervention.application.workflow import InterventionWorkflow
    from modules.intervention.domain.lifecycle import InterventionError
    from modules.intervention.infrastructure.repositories import InMemoryLabelRegistry

    registry = InMemoryLabelRegistry()
    workflow = InterventionWorkflow(label_hooks=[registry])
    service = AdLiftService(intervention_workflow=workflow)
    report = run_incrementality(_campaign(_flat_observations(
        treatment_pre=1000, treatment_post=1300, control_pre=1000, control_post=1100)))
    rows = report.store_results
    if fault == "missing":
        rows = rows[:1]
    elif fault == "duplicate":
        rows = (rows[0], rows[0])
    elif fault == "wrong_store":
        rows = (rows[0], replace(rows[1], store_id="another-store"))
    else:
        rows = (rows[0], replace(rows[1], control_store_ids=("foreign-control",)))
    # Even a persisted legacy/malformed source is not authority to split totals.
    report = service.repository.save_report(replace(report, store_results=rows))
    case = _open_and_execute_ad_case(workflow, store_id="t2", campaign_id=report.campaign_id,
        tenant_id="tenant-a", executed_at=datetime(2026, 5, 11, tzinfo=UTC))
    before, events = workflow.get(case.intervention_id), workflow.audit_log.list_events()
    with pytest.raises(InterventionError, match="store-level results"):
        service.writeback_to_intervention(case.intervention_id, campaign_id=report.campaign_id,
            report=report, actor="outcome-worker", tenant_id="tenant-a", now=GENERATED_AT)
    assert workflow.get(case.intervention_id) == before
    assert registry.get(case.intervention_id) is None
    assert workflow.audit_log.list_events() == events


def test_adlift_store_before_after_uses_own_panel_without_inventing_controls_or_spend():
    from modules.intervention.application.workflow import InterventionWorkflow

    observations = _flat_observations(treatment_pre=1000, treatment_post=1300,
        control_pre=1000, control_post=1100, treatment_stores=("t1",), control_stores=())
    observations += _flat_observations(treatment_pre=2000, treatment_post=2700,
        control_pre=1000, control_post=1100, treatment_stores=("t2",), control_stores=())
    workflow = InterventionWorkflow()
    service = AdLiftService(intervention_workflow=workflow)
    report = service.evaluate([_campaign(observations, control_stores=())], generated_at=GENERATED_AT).reports[0]
    assert [row.incremental_revenue for row in report.store_results] == [3000.0, 7000.0]
    for row in report.store_results:
        case = _open_and_execute_ad_case(workflow, store_id=row.store_id, campaign_id=report.campaign_id,
            tenant_id="tenant-a", executed_at=datetime(2026, 5, 11, tzinfo=UTC))
        result = service.writeback_to_intervention(case.intervention_id, campaign_id=report.campaign_id,
            report=report, actor="outcome-worker", tenant_id="tenant-a", now=GENERATED_AT)
        saved = workflow.get(case.intervention_id)
        assert saved.outcome.incremental_revenue == row.incremental_revenue
        assert saved.outcome.ad_spend == 0  # No panel spend, despite campaign budget.
        assert saved.outcome.control_store_ids == ()
        assert not result.outcome_qualified
        assert not saved.effect.can_claim_causal


def test_adlift_pooled_pretrend_pass_does_not_upgrade_opposing_store_trends():
    from dataclasses import replace

    from modules.intervention.application.workflow import InterventionWorkflow

    observations = _flat_observations(treatment_pre=1000, treatment_post=1300,
        control_pre=1000, control_post=1100)
    observations = [replace(metric, revenue=metric.revenue +
        (20 if metric.store_id == "t1" else -20) * metric.business_date.day)
        if metric.store_id in ("t1", "t2") and metric.business_date.day in PRE_DAYS
        else metric for metric in observations]
    workflow = InterventionWorkflow()
    service = AdLiftService(intervention_workflow=workflow)
    report = service.evaluate([_campaign(observations)], generated_at=GENERATED_AT).reports[0]
    assert report.pre_trend_status is PreTrendStatus.PASS
    assert all(row.pre_trend_status is PreTrendStatus.FAIL for row in report.store_results)
    for row in report.store_results:
        case = _open_and_execute_ad_case(workflow, store_id=row.store_id, campaign_id=report.campaign_id,
            tenant_id="tenant-a", executed_at=datetime(2026, 5, 11, tzinfo=UTC))
        result = service.writeback_to_intervention(case.intervention_id, campaign_id=report.campaign_id,
            report=report, actor="outcome-worker", tenant_id="tenant-a", now=GENERATED_AT)
        assert not result.outcome_qualified
        assert not workflow.get(case.intervention_id).effect.can_claim_causal


def _native_panel(campaign, *, treatment_post=1700, exposures=None):
    """Synthetic observed panel; exposures are {store_id: intervention ids}.

    Every row carries a sourced clean event status: without that coverage the
    analysis must stay below L3, whatever the levels look like.
    """
    from dataclasses import replace

    from tests.integration.test_adlift_campaign_budget_authority import CONTROLS

    stores = tuple(campaign["treatment_store_ids"])
    metrics = _flat_observations(treatment_pre=1000, treatment_post=treatment_post,
        control_pre=1000, control_post=1100, treatment_stores=stores, control_stores=CONTROLS[:len(stores)])
    metrics = [replace(metric, event_status="clean") for metric in metrics]
    return [replace(metric, active_intervention_ids=tuple((exposures or {}).get(metric.store_id, ()))).to_dict()
        if metric.business_date.day in CAMPAIGN_DAYS else metric.to_dict() for metric in metrics]


def _execute_native(c, native, executed_at=datetime(2026, 5, 11, tzinfo=UTC)):
    from tests.integration.test_adlift_campaign_budget_authority import lifecycle

    response = lifecycle(c, native, "execute", actor="executor", extra={"executed_at": executed_at.isoformat()})
    assert response.status_code == 200, response.text


def _evaluate_native(c, native, now):
    from tests.integration.test_adlift_campaign_budget_authority import lifecycle

    return lifecycle(c, native, "evaluate", actor="executor", extra={"now": now.isoformat()})


def test_adlift_analysis_receipt_reaches_native_outcome_retry_and_readback_through_the_api(tmp_path, monkeypatch):
    """Analysis -> authorized case -> native evaluate, with no service call in between."""
    import hashlib
    import json

    from modules.intervention.domain.lifecycle import CALCULATION_VERSION, InterventionStatus
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import (
        DurableAdLiftRepository,
        DurableInterventionRepository,
        DurableLabelRegistry,
    )
    from tests.integration.test_adlift_campaign_budget_authority import (
        TENANT,
        _headers,
        analyze,
        business,
        case,
        initialize_authority,
    )

    path = tmp_path / "post-execution.sqlite3"
    with case(path, monkeypatch) as c:
        campaign, native = initialize_authority(c)
        repo = c.bundle.adlift_campaign_repository.for_tenant(TENANT)
        readiness, _ = repo.readiness(campaign["campaign_id"], campaign["revision"])
        _execute_native(c, native)
        # Nothing to evaluate until the executed actuals arrive.
        assert _evaluate_native(c, native, GENERATED_AT).status_code == 422
        panel = {"observations": _native_panel(campaign)}
        job = analyze(c, campaign, key="executed-outcome", changes=panel)
        assert job.status_code == 202, job.text
        actual = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        assert actual.incremental_revenue != readiness.report.incremental_revenue
        assert repo.readiness(campaign["campaign_id"], campaign["revision"])[0] == readiness
        displayed = c.client.get("/adlift/reports/" + campaign["campaign_id"], headers=_headers("marketer"))
        assert displayed.status_code == 200 and displayed.json()["report_id"] == actual.report_id

        collected = c.client.get("/interventions/" + native, headers=_headers("ops")).json()
        assert collected["status"] == "OBSERVING" and collected["effect"] is None
        assert collected["outcome"]["report_id"] == actual.report_id
        state = business(c)
        replay = analyze(c, campaign, key="executed-outcome", changes=panel)
        assert replay.status_code == 202 and replay.json()["created"] is False
        assert analyze(c, campaign, key="second-outcome", changes=panel).status_code == 409
        assert business(c) == state

        # 21 May closes the observed panel, not the native 14+7 day window.
        early = _evaluate_native(c, native, datetime(2026, 5, 21, tzinfo=UTC))
        assert early.status_code == 200, early.text
        assert early.json()["status"] == "EVALUATING"
        assert early.json()["effect"]["observation_mature"] is False
        assert early.json()["effect"]["can_claim_causal"] is False
        assert early.json()["label"]["is_mature"] is False
        mature = _evaluate_native(c, native, datetime(2026, 6, 1, tzinfo=UTC))
        assert mature.status_code == 200, mature.text
        assert mature.json()["status"] == "COMPLETED" and mature.json()["effect"]["outcome_qualified"] is True

        def result():  # A replay is authorized (and that is audited), never recomputed.
            return (c.bundle.intervention_repository.get(native), c.bundle.intervention_label_registry.get(native),
                [e for e in c.bundle.audit_log.list_events(tenant_id=TENANT) if e.event_type == "intervention.lifecycle.v1"])
        state = result()
        exact = c.client.post(str(mature.request.url), content=mature.request.content, headers=mature.request.headers)
        assert exact.status_code == 200 and exact.json()["idempotent_replay"] is True
        assert result() == state

    reader = SqliteEngine(path)
    try:
        store = SqliteDocumentStore(reader)
        saved, label = DurableInterventionRepository(store).get(native), DurableLabelRegistry(store).get(native)
        assert DurableAdLiftRepository(store).history(campaign["campaign_id"])[-1] == actual
        row = actual.store_results[0]
        digest = hashlib.sha256(json.dumps(actual.to_dict(), sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        outcome = saved.outcome
        assert saved.status is InterventionStatus.COMPLETED
        assert outcome.to_dict() == collected["outcome"]  # Written once, never rewritten by a retry.
        assert outcome.source_record_sha256 == digest
        assert outcome.incremental_revenue == label.incremental_revenue == row.incremental_revenue
        assert outcome.action_ref == saved.effect.action_ref == label.action_ref == campaign["campaign_id"]
        assert outcome.action_version == label.action_version == f"report-v{actual.report_version}"
        assert outcome.report_id == label.report_id == actual.report_id
        assert outcome.source_snapshot_ids == label.source_snapshot_ids == row.source_snapshot_ids
        assert outcome.dataset_version == label.dataset_version == readiness.declared_data_version
        assert outcome.calculation_version == label.calculation_version
        assert outcome.calculation_version.startswith(CALCULATION_VERSION + "|adlift:")
        assert outcome.source_outcome_window == (
            datetime(2026, 5, 11, tzinfo=UTC), datetime(2026, 5, 21, tzinfo=UTC))
        assert label.is_mature and label.outcome_qualified and label.label_maturity_time == datetime(2026, 6, 1, tzinfo=UTC)
        assert not label.external_delivery_executed
        audit = DurableAuditLog(reader)
        events = [e for e in audit.list_events(tenant_id=TENANT) if e.resource == f"intervention/{native}"]
        [collect] = [e for e in events if e.action == "collect_outcome"]
        assert collect.actor == "marketer" and collect.metadata["source_record_sha256"] == digest
        assert collect.metadata["actor_evidence"] == "authenticated_principal.v1"
        evaluations = [e for e in events if e.action == "evaluate_effect"]
        assert [e.outcome for e in evaluations] == ["evaluating", "completed"]
        assert label.audit_event_id == saved.effect.audit_event_id == evaluations[-1].event_id
        assert audit.verify_chain().ok
        assert reader.query("SELECT * FROM durable_outbox_events WHERE event_type = ?",
            ("adlift.campaign_started",)) == []
    finally:
        reader.close()


def test_receipt_digest_ignores_only_the_sign_jsonb_drops_from_zero():
    from modules.adlift.domain.campaign_authority import content_digest

    stored, readback = {"rows": [{"slope": -0.0, "lift": -1.5}]}, {"rows": [{"slope": 0.0, "lift": -1.5}]}
    assert content_digest(stored) == content_digest(readback)
    for changed in ({"slope": 0.0, "lift": 1.5}, {"slope": None, "lift": -1.5}, {"slope": 1e-9, "lift": -1.5},
            {"slope": False, "lift": -1.5}):
        assert content_digest({"rows": [changed]}) != content_digest(readback)


def _native_api_on_postgresql(database, monkeypatch):
    """Point the authenticated campaign harness at the production SQL dialect."""
    from uuid import NAMESPACE_URL, UUID, uuid5

    from shared.infrastructure.persistence import engine as engines
    from shared.infrastructure.persistence.postgresql import PostgresEngine
    from tests.integration import test_adlift_campaign_budget_authority as native_api
    from tests.integration.test_postgresql_persistence import _provision_canonical_schema

    def canonical(value):  # PostgreSQL master data is keyed by UUID.
        try:
            return str(UUID(value))
        except ValueError:
            return str(uuid5(NAMESPACE_URL, value))

    _provision_canonical_schema(database)
    # The harness bundle's repositories are dialect-neutral; only its engine changes.
    # This database carries the canonical schema, not the separate intake migration.
    monkeypatch.setattr(engines, "SqliteEngine",
        lambda _path: PostgresEngine(database.url(), validate_schema=False))
    for name in ("STORE", "OTHER"):
        monkeypatch.setattr(native_api, name, canonical(getattr(native_api, name)))
    monkeypatch.setattr(native_api, "CONTROLS", tuple(map(canonical, native_api.CONTROLS)))

    def keyed(model):
        return lambda **values: model(**{
            key: canonical(value) if key in {"store_id", "brand_id", "address_id"} else value
            for key, value in values.items()})

    for name in ("Store", "Brand", "AddressLocation"):
        monkeypatch.setattr(native_api, name, keyed(getattr(native_api, name)))
    return native_api


def test_adlift_native_outcome_flow_holds_on_postgresql(intake_blank_db, tmp_path, monkeypatch):
    """The same authenticated routes on the production SQL dialect and lock path."""
    native_api = _native_api_on_postgresql(intake_blank_db, monkeypatch)
    stores = (native_api.STORE, native_api.OTHER)
    with native_api.case(tmp_path / "audit-owner", monkeypatch) as c:
        assert c.bundle.engine.dialect == "postgresql"
        campaign = native_api.create(c, stores=stores)
        assert native_api.analyze(c, campaign).status_code == 202
        natives = [native_api.pending(c, campaign, store) for store in stores]
        for native in natives:
            assert native_api.decide(c, native).status_code == 200
        for native in natives:
            _execute_native(c, native)
        panel = {"observations": _native_panel(campaign)}
        early = native_api.analyze(c, campaign, key="executed-outcome", changes=panel)
        assert early.status_code == 202, early.text
        report = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        assert native_api.analyze(c, campaign, key="another-outcome", changes=panel).status_code == 409
        # The stored receipt stays readable and replays exactly after JSONB storage.
        receipt = c.client.get("/adlift/incrementality-jobs/" + early.json()["job_id"],
            headers=native_api._headers("marketer"))
        assert receipt.status_code == 200, receipt.text
        replay = native_api.analyze(c, campaign, key="executed-outcome", changes=panel)
        assert replay.status_code == 202 and replay.json()["created"] is False, replay.text
        for native in natives:
            waiting = _evaluate_native(c, native, datetime(2026, 5, 21, tzinfo=UTC))
            assert waiting.status_code == 200 and waiting.json()["status"] == "EVALUATING", waiting.text
            done = _evaluate_native(c, native, datetime(2026, 6, 1, tzinfo=UTC))
            assert done.status_code == 200 and done.json()["status"] == "COMPLETED", done.text
    with native_api.case(tmp_path / "audit-owner", monkeypatch, seed=False) as reopened:
        for native, row in zip(natives, report.store_results, strict=True):
            saved = reopened.bundle.intervention_repository.get(native)
            label = reopened.bundle.intervention_label_registry.get(native)
            assert saved.outcome.report_id == label.report_id == report.report_id
            assert saved.outcome.incremental_revenue == label.incremental_revenue == row.incremental_revenue
            assert label.is_mature and label.outcome_qualified
        events = [e for e in reopened.bundle.audit_log.list_events(tenant_id=native_api.TENANT)
            if e.event_type == "intervention.lifecycle.v1" and e.action == "collect_outcome"]
        assert sorted(e.resource for e in events) == sorted(f"intervention/{native}" for native in natives)
        assert reopened.bundle.audit_log.verify_chain().ok


def test_application_composes_adlift_analysis_with_the_native_outcome_workflow(tmp_path, monkeypatch):
    """The shipped factory, not only this suite's router harness, joins both owners."""
    from apps.api.app.routes import adlift
    from tests.integration.test_adlift_campaign_budget_authority import _durable_bundle

    composed, original = {}, adlift.create_adlift_router

    def capture(**kwargs):
        composed.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(adlift, "create_adlift_router", capture)
    bundle = _durable_bundle(tmp_path / "composition.sqlite3")
    try:
        app = create_app(persistence=bundle)
        workflow = composed["intervention_workflow"]
        assert workflow is app.state.intervention_workflow
        assert workflow.campaign_budget_authority is composed["campaign_budget_authority"]
        assert workflow.repository is bundle.intervention_repository
    finally:
        bundle.engine.close()


def test_adlift_analysis_collects_each_store_case_or_nothing(tmp_path, monkeypatch):
    """Two stores, one receipt: a failed second case leaves no report, receipt or outcome."""
    from tests.integration.test_adlift_campaign_budget_authority import (
        TENANT,
        analyze,
        business,
        case,
        create,
        decide,
        pending,
    )
    from tests.integration.test_adlift_campaign_configuration_authority import OTHER, STORE

    with case(tmp_path / "two-store-collection.sqlite3", monkeypatch) as c:
        campaign = create(c, stores=(STORE, OTHER))
        assert analyze(c, campaign).status_code == 202
        natives = [pending(c, campaign, store) for store in (STORE, OTHER)]
        for native in natives:
            assert decide(c, native).status_code == 200
        for native in natives:
            _execute_native(c, native)
        panel = {"observations": _native_panel(campaign, exposures={
            STORE: (natives[0],), OTHER: (natives[1],)})}
        original, collected = c.bundle.audit_log.record, []

        def fail_second_collection(event):
            result = original(event)
            if event.action == "collect_outcome":
                collected.append(event)
                if len(collected) == 2:
                    raise RuntimeError("synthetic second collection audit failure")
            return result

        before = business(c)
        with monkeypatch.context() as patch:
            patch.setattr(c.bundle.audit_log, "record", fail_second_collection)
            with pytest.raises(RuntimeError, match="second collection"):
                analyze(c, campaign, key="executed-two-store", changes=panel)
        assert len(collected) == 2 and business(c) == before
        assert all(c.bundle.intervention_repository.get(native).outcome is None for native in natives)
        assert analyze(c, campaign, key="executed-two-store", changes=panel).status_code == 202
        report = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        assert report.contamination == ()  # Each store's own native case, not a foreign exposure.
        for native, row in zip(natives, report.store_results, strict=True):
            assert c.bundle.intervention_repository.get(native).outcome.incremental_revenue == row.incremental_revenue
            done = _evaluate_native(c, native, GENERATED_AT)
            assert done.status_code == 200 and done.json()["effect"]["outcome_qualified"] is True, done.text
            assert c.bundle.intervention_label_registry.get(native).tenant_id == TENANT
        assert c.bundle.audit_log.verify_chain().ok


def test_manual_outcomes_neither_preempt_nor_overwrite_an_adlift_source(tmp_path, monkeypatch):
    from tests.integration.test_adlift_campaign_budget_authority import (
        analyze,
        business,
        case,
        initialize_authority,
        lifecycle,
    )

    with case(tmp_path / "manual-adlift.sqlite3", monkeypatch) as c:
        campaign, native = initialize_authority(c)
        _execute_native(c, native)

        def refused():
            before, saved = business(c), c.bundle.intervention_repository.get(native)
            response = lifecycle(c, native, "outcomes", actor="executor", extra={
                "incremental_revenue": 999999, "incremental_gross_margin": 999999, "has_control_group": True,
                "pretrend_status": "PASS", "treatment_store_count": 1, "control_store_count": 4,
                "evaluation_method": "DID"})
            assert response.status_code == 422 and "source-bound" in response.text, response.text
            assert business(c) == before and c.bundle.intervention_repository.get(native) == saved

        refused()
        assert analyze(c, campaign, key="executed-outcome", changes={
            "observations": _native_panel(campaign)}).status_code == 202
        refused()
        completed = _evaluate_native(c, native, GENERATED_AT)
        assert completed.status_code == 200 and completed.json()["effect"]["outcome_qualified"] is True


@pytest.mark.parametrize("claim", ["control_promo", "own_id_on_control", "treatment_promo", "treatment_outage",
    "own_id_on_treatment", "unclaimed_own_id", "no_control"])
def test_only_the_native_case_on_its_own_store_is_self_exposure(tmp_path, monkeypatch, claim):
    """A caller naming promo-1 as the campaign does not make the promotion disappear."""
    from tests.integration.test_adlift_campaign_budget_authority import (
        CONTROLS,
        analyze,
        case,
        initialize_authority,
    )
    from tests.integration.test_adlift_campaign_configuration_authority import STORE

    with case(tmp_path / (claim + ".sqlite3"), monkeypatch) as c:
        campaign, native = initialize_authority(c)
        _execute_native(c, native)
        exposures, named, found = {
            "control_promo": ({CONTROLS[0]: ("promo-1",)}, "promo-1", [(CONTROLS[0], "control", ("promo-1",))]),
            "own_id_on_control": ({CONTROLS[0]: (native,)}, native, [(CONTROLS[0], "control", (native,))]),
            "treatment_promo": ({STORE: (native, "promo-1")}, "promo-1", [(STORE, "treatment", ("promo-1",))]),
            "treatment_outage": ({STORE: ("outage-1",)}, "outage-1", [(STORE, "treatment", ("outage-1",))]),
            "own_id_on_treatment": ({STORE: (native,)}, native, []),
            "unclaimed_own_id": ({STORE: (native,)}, None, []),
            "no_control": ({}, None, []),
        }[claim]
        rows = _native_panel(campaign, exposures=exposures)
        changes = {"observations": rows, "campaign_intervention_id": named}
        if claim == "no_control":
            changes.update(candidate_control_store_ids=[],
                observations=[row for row in rows if row["store_id"] == STORE])
        job = analyze(c, campaign, key="executed-" + claim, changes=changes)
        assert job.status_code == 202, job.text
        report = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        assert [(f.store_id, f.role, f.intervention_ids) for f in report.contamination] == found
        result = _evaluate_native(c, native, GENERATED_AT)
        assert result.status_code == 200 and result.json()["status"] == "COMPLETED", result.text
        clean = claim in {"own_id_on_treatment", "unclaimed_own_id"}
        label = c.bundle.intervention_label_registry.get(native)
        assert result.json()["effect"]["outcome_qualified"] is label.outcome_qualified is clean
        assert label.can_claim_causal is clean
        if not clean:
            assert ("no_control_group" if claim == "no_control" else "confounder:contamination") \
                in label.disqualification_reasons


@pytest.mark.parametrize("fault", ["executed_after_period_start", "generated_before_period_end",
    "generated_at_period_end", "generated_before_execution"])
def test_incompatible_outcome_times_are_refused_before_the_only_result_is_bound(tmp_path, monkeypatch, fault):
    import json

    from tests.integration.test_adlift_campaign_budget_authority import (
        TENANT,
        _headers,
        analyze,
        business,
        case,
        initialize_authority,
    )

    with case(tmp_path / (fault + ".sqlite3"), monkeypatch) as c:
        campaign, native = initialize_authority(c)
        _execute_native(c, native, datetime(2026, 5, 11, 9 if fault == "executed_after_period_start" else 0, tzinfo=UTC))
        body = json.loads(analyze(c, campaign).request.content)  # Read-only readiness replay.
        body["campaigns"][0]["observations"] = _native_panel(campaign)
        generated = {"generated_before_period_end": datetime(2026, 5, 12, tzinfo=UTC),
            "generated_at_period_end": datetime(2026, 5, 20, 23, 59, tzinfo=UTC),
            "generated_before_execution": datetime(2026, 5, 10, tzinfo=UTC)}.get(fault, GENERATED_AT)
        repo = c.bundle.adlift_campaign_repository.for_tenant(TENANT)
        transport = {**_headers("marketer"), "Idempotency-Key": "timed-outcome"}
        before, events = business(c), c.bundle.audit_log.list_events(tenant_id=TENANT)
        refused = c.client.post("/adlift/incrementality-jobs",
            json={**body, "generated_at": generated.isoformat()}, headers=transport)
        assert refused.status_code == 409, refused.text
        assert business(c) == before
        assert [e for e in c.bundle.audit_log.list_events(tenant_id=TENANT)
            if not e.event_type.startswith("security.")] == [
                e for e in events if not e.event_type.startswith("security.")]
        assert repo.native_round(campaign["campaign_id"], campaign["revision"])[0].outcome is None
        assert c.bundle.intervention_repository.get(native).outcome is None
        if fault == "executed_after_period_start":
            return  # No panel of this configuration can exclude the unexecuted hours.
        accepted = c.client.post("/adlift/incrementality-jobs",
            json={**body, "generated_at": datetime(2026, 5, 21, tzinfo=UTC).isoformat()}, headers=transport)
        assert accepted.status_code == 202 and accepted.json()["created"] is True, accepted.text
        done = _evaluate_native(c, native, GENERATED_AT)
        assert done.status_code == 200 and done.json()["effect"]["outcome_qualified"] is True, done.text


def test_future_outcome_period_is_refused_even_when_the_caller_claims_a_later_clock(tmp_path, monkeypatch):
    """generated_at is caller metadata; it cannot certify days that have not happened."""
    import json

    from modules.adlift.application import campaign_authority
    from tests.integration.test_adlift_campaign_budget_authority import (
        _headers,
        analyze,
        business,
        case,
        initialize_authority,
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 5, 12, tzinfo=UTC)

    with case(tmp_path / "future-claim.sqlite3", monkeypatch) as c:
        campaign, native = initialize_authority(c)
        _execute_native(c, native)
        headers = {**_headers("marketer"), "Idempotency-Key": "future-claim"}
        body = {**json.loads(analyze(c, campaign).request.content), "generated_at": GENERATED_AT.isoformat()}
        before = business(c)
        with monkeypatch.context() as patch:
            patch.setattr(campaign_authority, "datetime", Clock)
            refused = c.client.post("/adlift/incrementality-jobs", json=body, headers=headers)
        assert refused.status_code == 409, refused.text
        assert business(c) == before
        assert c.client.post("/adlift/incrementality-jobs", json=body, headers=headers).status_code == 202


def test_foreign_tenant_and_configuration_drift_never_evaluate_a_collected_adlift_outcome(tmp_path, monkeypatch):
    from tests.integration.test_adlift_campaign_budget_authority import (
        _headers,
        analyze,
        business,
        case,
        initialize_authority,
        lifecycle,
        revise,
    )

    with case(tmp_path / "drift.sqlite3", monkeypatch) as c:
        campaign, native = initialize_authority(c)
        _execute_native(c, native)
        assert analyze(c, campaign, key="executed-outcome").status_code == 202
        c.mappings["foreign"] = {"roles": ["regional_supervisor"],
            "scope": {"tenant_id": "5c98871d-723c-4ade-94e3-e91b1c06459c"}}
        before, saved = business(c), c.bundle.intervention_repository.get(native)
        for method, url in (("get", f"/interventions/{native}"),
                ("get", f"/interventions/{native}/command-context?command=evaluate"),
                ("post", f"/interventions/{native}/evaluate")):
            kwargs = {"json": {"actor": "foreign", "now": GENERATED_AT.isoformat()}} if method == "post" else {}
            denied = getattr(c.client, method)(url, headers=_headers("foreign"), **kwargs)
            assert denied.status_code in {401, 403, 404}, denied.text
        assert business(c) == before
        revise(c, campaign, "999.99")  # A new declared_data_version supersedes the evaluated one.
        before = business(c)
        context = c.client.get(f"/interventions/{native}/command-context", params={"command": "evaluate"},
            headers=_headers("executor"))
        if context.status_code == 200:
            refused = lifecycle(c, native, "evaluate", actor="executor", extra={"now": GENERATED_AT.isoformat()})
            assert refused.status_code in {409, 422}, refused.text
        assert business(c) == before
        assert c.bundle.intervention_repository.get(native) == saved
        assert c.bundle.intervention_label_registry.get(native) is None


@pytest.mark.parametrize("phase", ["not_executed", "pre_execution_timestamp"])
def test_native_round_does_not_reclassify_pre_execution_analysis_as_outcome(tmp_path, monkeypatch, phase):
    import json

    from tests.integration.test_adlift_campaign_budget_authority import (
        TENANT,
        _headers,
        analyze,
        case,
        initialize_authority,
        lifecycle,
    )

    with case(tmp_path / (phase + ".sqlite3"), monkeypatch) as c:
        campaign, native = initialize_authority(c)
        initial = analyze(c, campaign)  # Read-only replay of original readiness.
        assert initial.status_code == 202
        body = json.loads(initial.request.content)
        if phase == "pre_execution_timestamp":
            assert lifecycle(c, native, "execute", actor="executor", extra={
                "executed_at": datetime(2026, 5, 11, tzinfo=UTC).isoformat(),
            }).status_code == 200
            body["generated_at"] = datetime(2026, 5, 10, tzinfo=UTC).isoformat()
        repo = c.bundle.adlift_campaign_repository.for_tenant(TENANT)
        before_round = repo.native_round(campaign["campaign_id"], campaign["revision"])
        before_ready = repo.readiness(campaign["campaign_id"], campaign["revision"])
        before_reports = c.bundle.adlift_repository.history(campaign["campaign_id"])
        rejected = c.client.post("/adlift/incrementality-jobs", json=body,
            headers={**_headers("marketer"), "Idempotency-Key": "invalid-outcome"})
        assert rejected.status_code == 409, rejected.text
        assert repo.native_round(campaign["campaign_id"], campaign["revision"]) == before_round
        assert repo.readiness(campaign["campaign_id"], campaign["revision"]) == before_ready
        assert c.bundle.adlift_repository.history(campaign["campaign_id"]) == before_reports
        assert c.bundle.intervention_repository.get(native).outcome is None


@pytest.fixture
def canonical_adlift_writeback(tmp_path, monkeypatch):
    """Real authenticated native setup and durable source, no ad delivery."""
    from types import SimpleNamespace

    from modules.intervention.application.workflow import InterventionWorkflow
    from tests.integration.test_adlift_campaign_budget_authority import (
        TENANT,
        analyze,
        case,
        initialize_authority,
        lifecycle,
    )

    path = tmp_path / "atomic-writeback.sqlite3"
    with case(path, monkeypatch) as c:
        campaign, native = initialize_authority(c)
        response = lifecycle(c, native, "execute", actor="executor",
            extra={"executed_at": datetime(2026, 5, 11, tzinfo=UTC).isoformat()})
        assert response.status_code == 200, response.text
        assert analyze(c, campaign, key="executed-actuals", changes={
            "observations": _native_panel(campaign, treatment_post=1300)}).status_code == 202
        workflow = InterventionWorkflow(repository=c.bundle.intervention_repository,
            audit_log=c.bundle.audit_log, label_hooks=[c.bundle.intervention_label_registry],
            campaign_budget_authority=c.authority)
        service = AdLiftService(repository=c.bundle.adlift_repository, intervention_workflow=workflow)
        yield SimpleNamespace(c=c, campaign=campaign, native=native, tenant=TENANT,
            path=path, workflow=workflow, service=service)


@pytest.mark.parametrize("entry", ["writeback", "collection", "sweep", "evaluate"])
@pytest.mark.parametrize("fault", ["readiness_report", "missing_receipt", "foreign_receipt",
    "incomplete_receipt", "changed_receipt", "changed_report", "changed_store_result"])
def test_native_outcome_requires_unchanged_post_execution_report_and_completed_receipt(
    canonical_adlift_writeback, entry, fault,
):
    from copy import deepcopy
    from dataclasses import replace

    from modules.intervention.domain.lifecycle import InterventionError
    from modules.intervention.workers.observation_worker import run_observation_sweep
    from shared.jobs.queue import JobStatus

    f = canonical_adlift_writeback
    bundle = f.c.bundle
    repo = bundle.adlift_campaign_repository.for_tenant(f.tenant)
    native, _ = repo.native_round(f.campaign["campaign_id"], f.campaign["revision"])
    ready, _ = repo.readiness(f.campaign["campaign_id"], f.campaign["revision"])
    report = bundle.adlift_repository.history(f.campaign["campaign_id"])[-1]
    job = bundle.job_queue.get(native.outcome["job_id"])
    if fault == "missing_receipt":
        bundle.engine.execute("DELETE FROM durable_jobs WHERE job_id = ?", (job.job_id,))
    elif fault in {"foreign_receipt", "incomplete_receipt", "changed_receipt"}:
        payload = deepcopy(job.payload)
        if fault == "foreign_receipt":
            payload["tenant_id"] = "foreign-tenant"
        elif fault == "incomplete_receipt":
            payload["receipt"] = None
        else:
            payload["receipt"]["reports"][0]["incremental_revenue"] += 1
        bundle.job_queue.update_status(job.job_id, JobStatus.SUCCEEDED, payload=payload,
            expected_version=job.version, fence_token=job.fence_token)
    elif fault in {"changed_report", "changed_store_result"}:
        changed = (replace(report, incremental_revenue=report.incremental_revenue + 1)
            if fault == "changed_report" else replace(report, store_results=(
                replace(report.store_results[0], store_id="foreign-store"),)))
        bundle.adlift_repository._store.put(bundle.adlift_repository._C, report.report_id,
            changed, group_key=report.campaign_id)
    if fault == "readiness_report":
        if entry in {"sweep", "evaluate"}:
            # No executed receipt binding: neither consumer may use readiness.
            repo.save_native_round(replace(native, version=native.version + 1, outcome=None),
                expected=native.version)
        report = ready.report
    tables = ("durable_documents", "interventions", "durable_audit_events", "durable_jobs",
        "durable_sequences", "durable_outbox_events")
    before = {table: [tuple(r) for r in bundle.engine.query("SELECT * FROM " + table)] for table in tables}
    if entry == "sweep":
        result = run_observation_sweep(f.workflow, job_id="reject-invalid-outcome", now=GENERATED_AT,
            tenant_id=f.tenant, auto_evaluate=True, adlift_repository=bundle.adlift_repository)
        assert result.skipped_ids == (f.native,)
        assert result.collected_ids == result.evaluated_ids == ()
    else:
        with pytest.raises(InterventionError, match="CAMPAIGN_"):
            if entry == "evaluate":
                f.workflow.evaluate_effect(f.native, actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)
            elif entry == "collection":
                f.workflow.collect_adlift_outcome(f.native, report=report, actor="outcome-worker", tenant_id=f.tenant)
            else:
                f.service.writeback_to_intervention(f.native, campaign_id=f.campaign["campaign_id"],
                    report=report, actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)
    assert {table: [tuple(r) for r in bundle.engine.query("SELECT * FROM " + table)] for table in tables} == before
    assert bundle.intervention_label_registry.get(f.native) is None


@pytest.mark.parametrize("entry", ["writeback", "sweep", "completed_replay", "evaluate"])
@pytest.mark.parametrize("fault", ["treatment_tenant", "control_tenant", "brand_tenant",
    "treatment_brand", "control_brand", "inactive_store", "missing_ownership", "forged_ownership"])
def test_canonical_adlift_consumers_recheck_panel_store_and_brand_ownership(
    canonical_adlift_writeback, entry, fault,
):
    """Real SQL ownership changes must not add native outcomes, labels or audit.

    The same-tenant brand-transfer cases need the frozen analysis ownership,
    not just another tenant equality test. Both matched controls and treatment
    stores are part of this source boundary, including on completed replays.
    """
    from dataclasses import replace

    from modules.intervention.domain.lifecycle import InterventionError
    from modules.intervention.workers.observation_worker import run_observation_sweep
    from shared.domain.models import Brand, Tenant
    from tests.integration.test_adlift_campaign_budget_authority import CONTROLS

    f = canonical_adlift_writeback
    bundle = f.c.bundle
    original_store = bundle.intervention_repository.get(f.native).store_id
    if entry == "completed_replay":
        completed = f.service.writeback_to_intervention(f.native, campaign_id=f.campaign["campaign_id"],
            actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)
        assert completed.outcome_qualified
    repo = bundle.adlift_campaign_repository.for_tenant(f.tenant)
    ready, version = repo.readiness(f.campaign["campaign_id"], f.campaign["revision"])
    if fault in {"missing_ownership", "forged_ownership"}:
        owners = () if fault == "missing_ownership" else tuple(
            (store_id, tenant_id, "forged-brand") for store_id, tenant_id, _ in ready.store_ownership)
        repo.save_readiness(replace(ready, store_ownership=owners), expected=version)
    else:
        foreign = "5c98871d-723c-4ade-94e3-e91b1c06459c"
        bundle.tenant_repository.save_tenant(Tenant(tenant_id=foreign, tenant_name="Synthetic foreign tenant"))
        store_id = CONTROLS[0] if fault.startswith("control_") else original_store
        store = bundle.store_repository.get_store(store_id)
        if fault.endswith("_tenant") and fault != "brand_tenant":
            bundle.store_repository.save_store(replace(store, tenant_id=foreign))
        elif fault == "brand_tenant":
            brand = bundle.brand_repository.get_brand(store.brand_id)
            bundle.brand_repository.save_brand(replace(brand, tenant_id=foreign))
        elif fault.endswith("_brand"):
            bundle.brand_repository.save_brand(Brand(brand_id="synthetic-reassigned-brand",
                tenant_id=f.tenant, brand_code="reassigned", brand_name="Synthetic reassigned brand"))
            bundle.store_repository.save_store(replace(store, brand_id="synthetic-reassigned-brand"))
        else:
            bundle.store_repository.save_store(replace(store, is_current=False))

    tables = ("durable_documents", "interventions", "durable_audit_events", "durable_jobs",
        "durable_sequences", "durable_outbox_events")
    before = {table: [tuple(row) for row in bundle.engine.query("SELECT * FROM " + table)] for table in tables}
    if entry == "sweep":
        result = run_observation_sweep(f.workflow, job_id="ownership-recheck", now=GENERATED_AT,
            tenant_id=f.tenant, auto_evaluate=True, adlift_repository=bundle.adlift_repository)
        assert result.collected_ids == result.evaluated_ids == result.qualified_ids == ()
        assert result.skipped_ids == (f.native,)
    else:
        with pytest.raises(InterventionError, match="CAMPAIGN_"):
            if entry == "evaluate":
                f.workflow.evaluate_effect(f.native, actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)
            else:
                f.service.writeback_to_intervention(f.native, campaign_id=f.campaign["campaign_id"],
                    actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)
    assert {table: [tuple(row) for row in bundle.engine.query("SELECT * FROM " + table)] for table in tables} == before
    assert bundle.audit_log.verify_chain().ok


@pytest.mark.parametrize("entry", ["writeback", "sweep"])
@pytest.mark.parametrize("failure", ["label", "evaluation_audit", "delivery_job"])
def test_canonical_adlift_result_failure_rolls_back_every_effect_and_retries(
    canonical_adlift_writeback, tmp_path, monkeypatch, entry, failure,
):
    from modules.intervention.workers.observation_worker import run_observation_sweep
    from shared.audit.durable_delivery import JOB_TYPE
    from shared.audit.worm import LocalAppendOnlyWormSink
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import (
        DurableInterventionRepository,
        DurableLabelRegistry,
    )

    f = canonical_adlift_writeback
    c = f.c
    worm = tmp_path / "synthetic-worm"
    c.bundle.audit_log._worm_sink = LocalAppendOnlyWormSink(worm)
    collected = f.workflow.get(f.native).outcome
    assert collected is not None  # The analysis receipt already bound this result.

    def invoke():
        if entry == "writeback":
            return f.service.writeback_to_intervention(f.native, campaign_id=f.campaign["campaign_id"],
                actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)
        return run_observation_sweep(f.workflow, job_id="atomic-adlift", now=GENERATED_AT,
            actor="outcome-worker", tenant_id=f.tenant, auto_evaluate=True,
            adlift_repository=c.bundle.adlift_repository)

    tables = ("durable_documents", "interventions", "durable_audit_events", "durable_jobs",
        "durable_sequences", "durable_outbox_events")
    before = {table: [tuple(r) for r in c.bundle.engine.query("SELECT * FROM " + table)] for table in tables}
    with monkeypatch.context() as patch:
        if failure == "label":
            original = DurableLabelRegistry.__call__

            def fail(self, label):
                original(self, label)
                raise RuntimeError("synthetic label failure after write")

            patch.setattr(DurableLabelRegistry, "__call__", fail)
        elif failure == "delivery_job":
            original = c.bundle.job_queue.enqueue

            def fail(request, **kwargs):
                result = original(request, **kwargs)
                if request.job_type == JOB_TYPE:
                    raise RuntimeError("synthetic delivery failure after write")
                return result

            patch.setattr(c.bundle.job_queue, "enqueue", fail)
        else:
            original = c.bundle.audit_log.record

            def fail(event):
                result = original(event)
                if event.action == "evaluate_effect":
                    raise RuntimeError("synthetic audit failure after write")
                return result

            patch.setattr(c.bundle.audit_log, "record", fail)
        with pytest.raises(RuntimeError, match="synthetic"):
            invoke()
    assert {table: [tuple(r) for r in c.bundle.engine.query("SELECT * FROM " + table)] for table in tables} == before
    assert not list(worm.rglob("*.json"))
    reader = SqliteEngine(f.path)
    try:
        repository = DurableInterventionRepository(SqliteDocumentStore(reader))
        assert repository.get(f.native) == f.workflow.get(f.native)
        assert repository.get(f.native).outcome == collected
        assert DurableLabelRegistry(SqliteDocumentStore(reader)).get(f.native) is None
        assert DurableAuditLog(reader).verify_chain().ok
    finally:
        reader.close()
    result = invoke()
    if entry == "writeback":
        assert result.outcome_qualified and result.observation_mature
        replay = invoke()
        assert replay.replayed and replay.audit_event_id == result.audit_event_id
    else:
        assert result.collected_ids == ()  # Never collected a second time.
        assert result.evaluated_ids == result.qualified_ids == (f.native,)
        assert invoke().evaluated_ids == ()
    readback = f.workflow.get_action_outcome_readback(f.native, tenant_id=f.tenant)
    assert readback.outcome == collected
    assert readback.label.audit_event_id == readback.effect.audit_event_id
    assert not list(worm.rglob("*.json"))  # Only same-transaction delivery intents, never external calls.
    assert c.bundle.audit_log.verify_chain().ok


@pytest.mark.parametrize("second_entry", ["writeback", "analysis"])
def test_canonical_adlift_source_lock_survives_concurrent_real_engine_writer(
    canonical_adlift_writeback, monkeypatch, second_entry,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from modules.intervention.application.workflow import InterventionWorkflow
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import DurableInterventionRepository
    from tests.integration.test_adlift_campaign_budget_authority import analyze, case

    f = canonical_adlift_writeback
    verified, release, attempted = Event(), Event(), Event()
    with case(f.path, monkeypatch, seed=False) as right:
        reader = SqliteEngine(f.path)
        right_workflow = InterventionWorkflow(repository=right.bundle.intervention_repository,
            audit_log=right.bundle.audit_log, label_hooks=[right.bundle.intervention_label_registry],
            campaign_budget_authority=right.authority)
        right_service = AdLiftService(repository=right.bundle.adlift_repository, intervention_workflow=right_workflow)
        original_verify = f.c.authority.report_for_intervention
        original_execute = right.bundle.engine.execute

        def pause_after_source_verification(*args, **kwargs):
            result = original_verify(*args, **kwargs)
            verified.set()
            assert release.wait(10), "test failed to release canonical source writer"
            return result

        def mark_attempted_write(sql, params=()):
            if sql == "BEGIN IMMEDIATE":
                attempted.set()
            return original_execute(sql, params)

        monkeypatch.setattr(f.c.authority, "report_for_intervention", pause_after_source_verification)
        monkeypatch.setattr(right.bundle.engine, "execute", mark_attempted_write)

        def write(service):
            return service.writeback_to_intervention(f.native, campaign_id=f.campaign["campaign_id"],
                actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(write, f.service)
                try:
                    assert verified.wait(10), "first writer never reached canonical report boundary"
                    second = pool.submit(write, right_service) if second_entry == "writeback" else pool.submit(
                        analyze, right, f.campaign, key="concurrent-report-refresh")
                    assert attempted.wait(10), "second writer never attempted SQL writer lock"
                    assert not second.done()
                    # A third real WAL reader sees the collected outcome but no
                    # uncommitted effect while its source is being reverified.
                    stored = DurableInterventionRepository(SqliteDocumentStore(reader)).get(f.native)
                    assert stored.outcome is not None and stored.effect is None
                finally:
                    release.set()
                result = first.result(timeout=15)
                concurrent = second.result(timeout=15)
            assert result.outcome_qualified and result.observation_mature
            if second_entry == "writeback":
                assert concurrent.replayed and concurrent.audit_event_id == result.audit_event_id
            else:
                assert concurrent.status_code == 409, concurrent.text  # Frozen outcome cannot be replaced.
            readback = right_workflow.get_action_outcome_readback(f.native, tenant_id=f.tenant)
            assert readback.label.audit_event_id == readback.effect.audit_event_id == result.audit_event_id
            events = [e for e in readback.audit_events if e.action == "evaluate_effect"]
            assert len(events) == 1
            assert right.bundle.audit_log.verify_chain().ok
        finally:
            release.set()
            reader.close()


@pytest.mark.parametrize("owner", ["missing_labels", "foreign_labels", "foreign_audit", "foreign_native", "foreign_reports"])
def test_canonical_adlift_writeback_rejects_nonatomic_owners(canonical_adlift_writeback, tmp_path, owner):
    from modules.intervention.domain.lifecycle import InterventionError
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import (
        DurableAdLiftRepository,
        DurableInterventionRepository,
        DurableLabelRegistry,
    )

    f = canonical_adlift_writeback
    engine = SqliteEngine(tmp_path / "foreign-owner.sqlite3")
    try:
        store = SqliteDocumentStore(engine)
        before = f.c.bundle.intervention_repository.get(f.native)
        events = f.c.bundle.audit_log.list_events()
        if owner == "missing_labels":
            f.workflow.label_hooks = []
        elif owner == "foreign_labels":
            f.workflow.label_hooks = [DurableLabelRegistry(store)]
        elif owner == "foreign_audit":
            f.workflow.audit_log = DurableAuditLog(engine)
        elif owner == "foreign_native":
            f.workflow.repository = DurableInterventionRepository(store)
        else:
            f.service.repository = DurableAdLiftRepository(store)
        with pytest.raises(InterventionError, match="SAME_SQL_OWNER_REQUIRED|canonical report owner"):
            f.service.writeback_to_intervention(f.native, campaign_id=f.campaign["campaign_id"],
                actor="outcome-worker", tenant_id=f.tenant, now=GENERATED_AT)
        assert f.c.bundle.intervention_repository.get(f.native) == before
        assert f.c.bundle.intervention_label_registry.get(f.native) is None
        assert f.c.bundle.audit_log.list_events() == events
    finally:
        engine.close()


def test_canonical_adlift_writeback_revalidates_source_after_waiting_for_analysis(
    canonical_adlift_writeback, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from tests.integration.test_adlift_campaign_budget_authority import analyze, case

    f = canonical_adlift_writeback
    saved, release, attempted = Event(), Event(), Event()
    with case(f.path, monkeypatch, seed=False) as right:
        original_save = right.bundle.adlift_repository.save_report
        original_execute = f.c.bundle.engine.execute

        def pause_after_report_save(report):
            result = original_save(report)
            saved.set()
            assert release.wait(10), "test failed to release source analysis"
            return result

        def mark_attempted_write(sql, params=()):
            if sql == "BEGIN IMMEDIATE":
                attempted.set()
            return original_execute(sql, params)

        monkeypatch.setattr(right.bundle.adlift_repository, "save_report", pause_after_report_save)
        monkeypatch.setattr(f.c.bundle.engine, "execute", mark_attempted_write)
        before = f.workflow.get(f.native)
        with ThreadPoolExecutor(max_workers=2) as pool:
            analysis = pool.submit(analyze, right, f.campaign, key="winning-source-analysis")
            try:
                assert saved.wait(10), "analysis never acquired source transaction"
                writeback = pool.submit(f.service.writeback_to_intervention, f.native,
                    campaign_id=f.campaign["campaign_id"], actor="outcome-worker", tenant_id=f.tenant,
                    now=GENERATED_AT)
                assert attempted.wait(10), "writeback never attempted source transaction"
                assert not writeback.done()
            finally:
                release.set()
            assert analysis.result(timeout=15).status_code == 409
            assert writeback.result(timeout=15).outcome_qualified
        assert f.workflow.get(f.native).execution == before.execution
        assert f.c.bundle.intervention_label_registry.get(f.native) is not None
        assert len([e for e in f.c.bundle.audit_log.list_events()
            if e.resource == f"intervention/{f.native}" and e.action == "evaluate_effect"]) == 1


@pytest.mark.parametrize("fault", [
    "missing_treatment_day", "missing_control_day", "missing_control", "duplicate_day",
    "duplicate_replaces_gap", "out_of_period", "overlapping_periods", "duplicate_control",
    "treatment_is_control", "omitted_revenue", "omitted_margin", "nonfinite_revenue",
    "nonfinite_margin", "nonfinite_spend", "negative_spend", "null_snapshot", "string_snapshots",
])
def test_canonical_adlift_analysis_requires_complete_observed_panel_before_worker(
    tmp_path, monkeypatch, fault,
):
    """Authenticated API -> canonical source -> original worker/receipt, no ads.

    A bad panel must not replace the real readiness or persist a partial report,
    label, outcome or completed job. The failed key remains usable with real data.
    """
    import copy
    import json

    from tests.integration.test_adlift_campaign_budget_authority import (
        CONTROLS,
        TENANT,
        _headers,
        analyze,
        business,
        case,
        create,
    )

    with case(tmp_path / (fault + ".sqlite3"), monkeypatch) as c:
        campaign = create(c)
        initial = analyze(c, campaign)
        assert initial.status_code == 202, initial.text
        valid_body = json.loads(initial.request.content)
        body = copy.deepcopy(valid_body)
        item = body["campaigns"][0]
        rows = item["observations"]
        if fault == "missing_treatment_day":
            rows.pop(0)
        elif fault == "missing_control_day":
            rows.pop()
        elif fault == "missing_control":
            item["observations"] = [row for row in rows if row["store_id"] != CONTROLS[0]]
        elif fault == "duplicate_day":
            rows.append(copy.deepcopy(rows[0]))
        elif fault == "duplicate_replaces_gap":
            rows[1] = copy.deepcopy(rows[0])
        elif fault == "out_of_period":
            rows[0]["business_date"] = "2026-04-30"
        elif fault == "overlapping_periods":
            item["pre_period_end"] = "2026-05-11"
        elif fault == "duplicate_control":
            item["candidate_control_store_ids"] *= 2
        elif fault == "treatment_is_control":
            item["candidate_control_store_ids"].append(item["treatment_store_ids"][0])
        elif fault == "omitted_revenue":
            del rows[0]["revenue"]
        elif fault == "omitted_margin":
            del rows[0]["gross_margin"]
        elif fault == "nonfinite_revenue":
            rows[0]["revenue"] = "NaN"
        elif fault == "nonfinite_margin":
            rows[0]["gross_margin"] = "Infinity"
        elif fault == "nonfinite_spend":
            item["ad_spend"] = "Infinity"
        elif fault == "negative_spend":
            rows[0]["ad_spend"] = -1
        elif fault == "null_snapshot":
            rows[0]["source_snapshot_ids"] = [None]
        elif fault == "string_snapshots":
            rows[0]["source_snapshot_ids"] = "not-a-snapshot-array"
        before = business(c)
        before_events = [event for event in c.bundle.audit_log.list_events(tenant_id=TENANT)
            if event.event_type == "adlift.campaign_pretrend_evaluated.v1"]
        headers = {**_headers("marketer"), "Idempotency-Key": "panel-retry"}
        rejected = c.client.post("/adlift/incrementality-jobs", json=body, headers=headers)
        assert rejected.status_code == 422, rejected.text
        # Preserve the router's existing public CampaignInvalid contract.
        assert rejected.json()["detail"] == "CAMPAIGN_ANALYSIS_INPUT_INVALID"
        assert business(c) == before
        assert [event for event in c.bundle.audit_log.list_events(tenant_id=TENANT)
            if event.event_type == "adlift.campaign_pretrend_evaluated.v1"] == before_events
        assert c.bundle.intervention_repository.list_all() == []
        retried = c.client.post("/adlift/incrementality-jobs", json=valid_body, headers=headers)
        assert retried.status_code == 202, retried.text
        assert retried.json()["created"] is True
        report = retried.json()["reports"][0]
        assert report["report_version"] == 2  # Rejection never reached save_report.
        ready = c.bundle.adlift_campaign_repository.for_tenant(TENANT).readiness(
            campaign["campaign_id"], campaign["revision"])[0]
        assert ready.report.to_dict() == report
        replay = c.client.post("/adlift/incrementality-jobs", json=valid_body, headers=headers)
        assert replay.status_code == 202 and replay.json()["created"] is False
        assert replay.json()["reports"] == retried.json()["reports"]


@pytest.mark.parametrize("mode", ["zeroes", "aliases", "no_control"])
def test_canonical_adlift_complete_panel_preserves_zero_alias_and_no_control_semantics(
    tmp_path, monkeypatch, mode,
):
    """Observed zero is data; missing control still never claims causality."""
    from tests.integration.test_adlift_campaign_budget_authority import analyze, case, create

    with case(tmp_path / (mode + ".sqlite3"), monkeypatch) as c:
        campaign = create(c)
        stores = tuple(campaign["treatment_store_ids"])
        metrics = _flat_observations(treatment_pre=1000, treatment_post=1300,
            control_pre=1000, control_post=1100, treatment_stores=stores,
            control_stores=("synthetic-campaign-control-0",))
        changes = {}
        rows = [metric.to_dict() for metric in metrics]
        if mode == "zeroes":
            for row in rows:
                row.update(revenue=0, gross_margin=0, ad_spend=0)
        elif mode == "aliases":
            for row in rows:
                row["actual_revenue"] = row.pop("revenue")
                row.pop("gross_margin")
                row["gross_margin_rate"] = GROSS_MARGIN_RATE
        else:
            changes["candidate_control_store_ids"] = []
            rows = [row for row in rows if row["store_id"] in stores]
        response = analyze(c, campaign, changes={**changes, "observations": rows}, key=mode)
        assert response.status_code == 202, response.text
        report = response.json()["reports"][0]
        if mode == "zeroes":
            assert report["surface_revenue"] == report["incremental_gross_margin"] == 0
        elif mode == "no_control":
            assert report["causal_claim_allowed"] is False
            assert report["control_store_ids"] == []
        else:
            assert report["incremental_revenue"] == 2000
            assert report["incremental_gross_margin"] == 1000


@pytest.fixture(params=["sqlite", "postgresql"])
def adlift_source_engines(request, tmp_path):
    """Two independent handles, with a private database for each PG case."""
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    if request.param == "sqlite":
        path = tmp_path / "report-source-lock.sqlite3"
        left, right = SqliteEngine(path), SqliteEngine(path)
    else:
        database = request.getfixturevalue("intake_blank_db")
        left = PostgresEngine(database.url(), validate_schema=False)
        right = PostgresEngine(database.url(), bootstrap=False, validate_schema=False)
    try:
        yield left, right
    finally:
        right.close()
        left.close()


def test_durable_adlift_source_saves_allocate_versions_under_one_cross_connection_lock(
    adlift_source_engines, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.repositories import DurableAdLiftRepository

    left, right = [DurableAdLiftRepository(SqliteDocumentStore(engine)) for engine in adlift_source_engines]
    report = run_incrementality(_campaign(_flat_observations(treatment_pre=1000, treatment_post=1300,
        control_pre=1000, control_post=1100)), generated_at=GENERATED_AT)
    initial = left.save_report(report)
    counted, release, attempted, finished = Event(), Event(), Event(), Event()
    count = left._store.count_in_group

    def pause_after_count(*args, **kwargs):
        result = count(*args, **kwargs)
        counted.set()
        assert release.wait(10), "source writer was not released"
        return result

    def concurrent_save():
        attempted.set()
        try:
            return right.save_report(report)
        finally:
            finished.set()

    monkeypatch.setattr(left._store, "count_in_group", pause_after_count)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(left.save_report, report)
        try:
            assert counted.wait(10)
            second = pool.submit(concurrent_save)
            assert attempted.wait(10)
            assert not finished.wait(0.2), "second source writer bypassed the source lock"
        finally:
            release.set()
        saved = (first.result(timeout=15), second.result(timeout=15))
    assert [item.report_version for item in saved] == [2, 3]
    assert right.history(report.campaign_id) == [initial, *saved]


def test_durable_adlift_source_consumer_and_save_share_the_same_lock(adlift_source_engines):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.repositories import DurableAdLiftRepository

    left, right = [DurableAdLiftRepository(SqliteDocumentStore(engine)) for engine in adlift_source_engines]
    report = run_incrementality(_campaign(_flat_observations(treatment_pre=1000, treatment_post=1300,
        control_pre=1000, control_post=1100)), generated_at=GENERATED_AT)
    initial = left.save_report(report)
    attempted, finished = Event(), Event()

    def save():
        attempted.set()
        try:
            return right.save_report(report)
        finally:
            finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with left.source_transaction(report.campaign_id):
            assert left.history(report.campaign_id) == [initial]
            writer = pool.submit(save)
            assert attempted.wait(10)
            assert not finished.wait(0.2)
            assert left.history(report.campaign_id) == [initial]
        assert writer.result(timeout=15).report_version == 2
    assert len(right.history(report.campaign_id)) == 2


@contextmanager
def _pre_ownership_writer(c, monkeypatch):
    """Write the rows the release before store actuals and panel ownership wrote.

    Its report had no store rows or period, its selection, readiness and audit
    had no ownership, and its digests kept the sign of -0.0.
    """
    from dataclasses import replace

    from modules.adlift.application import campaign_authority as authority_module
    from modules.adlift.application import incrementality as service_module
    from modules.adlift.domain import campaign_authority as domain
    from modules.adlift.domain.incrementality import IncrementalityReport

    added = {"store_results", "campaign_period_start", "campaign_period_end"}
    current = {"to_dict": IncrementalityReport.to_dict, "run": service_module.run_incrementality,
        "binding": c.authority._analysis_receipt_binding, "readiness": authority_module.CampaignReadiness,
        "record": c.bundle.audit_log.record, "verified": c.authority._verified_readiness}

    def binding(*args):
        value = current["binding"](*args)
        for selected in value["selections"]:
            selected.pop("store_ownership")
        return value

    def record(event):
        metadata = {k: v for k, v in event.metadata.items() if k != "store_ownership_sha256"}
        return current["record"](replace(event, metadata=metadata))

    with monkeypatch.context() as patch:
        patch.setattr(IncrementalityReport, "to_dict",
            lambda self: {k: v for k, v in current["to_dict"](self).items() if k not in added})
        patch.setattr(service_module, "run_incrementality", lambda *args, **kwargs: replace(
            current["run"](*args, **kwargs), store_results=(), campaign_period_start=None, campaign_period_end=None))
        patch.setattr(authority_module, "content_digest", domain._signed_digest)
        patch.setattr(authority_module, "CampaignReadiness",
            lambda **values: current["readiness"](**{**values, "store_ownership": ()}))
        patch.setattr(c.authority, "_analysis_receipt_binding", binding)
        patch.setattr(c.bundle.audit_log, "record", record)
        # That release also let its own analysis open and approve a round.
        patch.setattr(c.authority, "_verified_readiness",
            lambda *args, **kwargs: current["verified"](*args, read_only=True))
        yield


def _second_campaign(c, native_api):
    created = c.client.post(native_api.BASE, json={**native_api.PAYLOAD, "name": "Synthetic second campaign",
        "treatment_store_ids": [native_api.OTHER], "period_start": "2026-05-11", "period_end": "2026-05-20"},
        headers={**native_api._headers("marketer"), "Idempotency-Key": "synthetic-second"})
    assert created.status_code == 201, created.text
    return created.json()


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_reports_stored_before_panel_ownership_stay_readable_next_to_new_ones(
        tmp_path, monkeypatch, request, backend):
    import json

    from tests.integration import test_adlift_campaign_budget_authority as native_api

    if backend == "postgresql":
        native_api = _native_api_on_postgresql(request.getfixturevalue("intake_blank_db"), monkeypatch)
    path, headers = tmp_path / "mixed.sqlite3", native_api._headers
    with native_api.case(path, monkeypatch) as c:
        older = native_api.create(c, stores=(native_api.STORE,))
        with _pre_ownership_writer(c, monkeypatch):
            first = native_api.analyze(c, older)
        assert first.status_code == 202, first.text
        assert "store_results" not in first.json()["reports"][0] and "-0.0" in first.text
        ready, _ = c.bundle.adlift_campaign_repository.for_tenant(native_api.TENANT).readiness(
            older["campaign_id"], older["revision"])
        assert ready.store_ownership == () and ready.report.store_results == ()
        newer = _second_campaign(c, native_api)
        assert native_api.analyze(c, newer, key="second").status_code == 202

    with native_api.case(path, monkeypatch, seed=False) as c:
        before = native_api.business(c)

        def read():
            replay = c.client.post("/adlift/incrementality-jobs", json=json.loads(first.request.content),
                headers={**headers("marketer"), "Idempotency-Key": "analysis-1"})
            receipt = c.client.get("/adlift/incrementality-jobs/" + first.json()["job_id"], headers=headers("marketer"))
            listed = c.client.get("/adlift/reports", headers=headers("marketer"))
            detail = c.client.get("/adlift/reports/" + older["campaign_id"], headers=headers("marketer"))
            return replay, receipt, listed, detail

        replay, receipt, listed, detail = read()
        assert replay.status_code == 202 and replay.json()["created"] is False, replay.text
        assert receipt.status_code == 200, receipt.text
        assert replay.json()["reports"] == receipt.json()["reports"] == first.json()["reports"]
        assert listed.status_code == 200, listed.text
        assert {item["campaign_id"] for item in listed.json()["items"]} == {older["campaign_id"], newer["campaign_id"]}
        assert detail.status_code == 200 and detail.json()["report_id"] == first.json()["reports"][0]["report_id"]
        assert detail.json()["store_results"] == []  # Absent evidence reads as absent.
        changed = json.loads(first.request.content)
        changed["campaigns"][0]["ad_spend"] += 1
        assert c.client.post("/adlift/incrementality-jobs", json=changed,
            headers={**headers("marketer"), "Idempotency-Key": "analysis-1"}).status_code == 409
        # Today's grants still decide, down to a single revoked control store.
        c.mappings["marketer"]["scope"]["store_ids"] = [native_api.STORE]
        replay, receipt, listed, detail = read()
        assert (replay.status_code, receipt.status_code, detail.status_code) == (403, 403, 404)
        assert listed.json() == {"items": [], "count": 0}
        c.mappings["marketer"]["scope"] = {"tenant_id": "6ba4fc89-e62c-413a-bdac-c4ad049ef83d"}
        for path_ in ("/adlift/incrementality-jobs/" + first.json()["job_id"], "/adlift/reports/" + older["campaign_id"]):
            assert c.client.get(path_, headers=headers("marketer")).status_code == 404
        assert c.client.get("/adlift/reports", headers=headers("marketer")).json()["count"] == 0
        assert native_api.business(c) == before


@pytest.mark.parametrize("stripped", ["readiness", "report", "selection"])
def test_a_current_analysis_cannot_pass_as_one_without_ownership_evidence(tmp_path, monkeypatch, stripped):
    import json
    from dataclasses import replace

    from tests.integration import test_adlift_campaign_budget_authority as native_api

    with native_api.case(tmp_path / "stripped.sqlite3", monkeypatch) as c:
        campaign = native_api.create(c)
        job = native_api.analyze(c, campaign).json()
        if stripped == "selection":
            row = c.bundle.engine.query_one("SELECT * FROM durable_jobs WHERE job_id = ?", (job["job_id"],))
            [column] = [k for k in dict(row) if isinstance(row[k], str) and "_canonical_adlift_bound_job" in row[k]]
            stored = json.loads(row[column])

            def strip(value):
                if isinstance(value, dict):
                    return {k: strip(v) for k, v in value.items() if k != "store_ownership"}
                return [strip(v) for v in value] if isinstance(value, list) else value

            c.bundle.engine.execute(f"UPDATE durable_jobs SET {column} = ? WHERE job_id = ?",
                (json.dumps(strip(stored)), job["job_id"]))
            assert c.client.get("/adlift/incrementality-jobs/" + job["job_id"],
                headers=native_api._headers("marketer")).status_code == 503
            assert native_api.analyze(c, campaign).status_code == 503
            return
        repo = c.bundle.adlift_campaign_repository.for_tenant(native_api.TENANT)
        ready, version = repo.readiness(campaign["campaign_id"], campaign["revision"])
        report = ready.report if stripped == "readiness" else replace(ready.report, store_results=(),
            campaign_period_start=None, campaign_period_end=None)
        repo.save_readiness(replace(ready, store_ownership=(), report=report), expected=version)
        assert c.client.get("/adlift/reports", headers=native_api._headers("marketer")).status_code in {409, 503}


def test_an_analysis_without_ownership_evidence_never_supports_a_new_result(tmp_path, monkeypatch):
    """Readable history, but no new case, approval or outcome until re-analysed."""
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    with native_api.case(tmp_path / "old-round.sqlite3", monkeypatch) as c:
        campaign = native_api.create(c)
        with _pre_ownership_writer(c, monkeypatch):
            assert native_api.analyze(c, campaign).status_code == 202
        refused = native_api.open_native(c, campaign)
        assert refused.status_code == 409, refused.text
        with _pre_ownership_writer(c, monkeypatch):
            native = native_api.pending(c, campaign)
            assert native_api.decide(c, native).status_code == 200
            _execute_native(c, native)
        before = native_api.business(c)
        outcome = native_api.analyze(c, campaign, key="executed-outcome",
            changes={"observations": _native_panel(campaign)})
        assert outcome.status_code == 409, outcome.text
        assert _evaluate_native(c, native, GENERATED_AT).status_code == 422
        assert native_api.business(c) == before
        assert c.bundle.intervention_repository.get(native).outcome is None
        assert c.bundle.intervention_label_registry.get(native) is None
        assert c.client.get("/adlift/reports", headers=native_api._headers("marketer")).json()["count"] == 1
        # The existing revision path records ownership and admits a new round.
        revised = native_api.revise(c, campaign, "900.00")
        assert native_api.analyze(c, revised).status_code == 202
        assert native_api.open_native(c, revised).status_code == 201


def test_adjusting_a_campaign_case_is_refused_so_the_round_keeps_its_recipient(tmp_path, monkeypatch):
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    with native_api.case(tmp_path / "adjust.sqlite3", monkeypatch) as c:
        campaign, native = native_api.initialize_authority(c)
        _execute_native(c, native)
        c.mappings["executor"]["roles"] = ["regional_supervisor", "operations_manager"]
        case, before = c.bundle.intervention_repository.get(native), native_api.business(c)
        refused = native_api.lifecycle(c, native, "adjust", actor="executor", extra={"reason": "only a reason"})
        assert refused.status_code == 422 and "source binding" in refused.text, refused.text
        assert native_api.business(c) == before and c.bundle.intervention_repository.get(native) == case
        collected = native_api.analyze(c, campaign, key="executed-outcome",
            changes={"observations": _native_panel(campaign)})
        assert collected.status_code == 202, collected.text
        assert c.bundle.intervention_repository.get(native).outcome is not None


def test_closed_panel_cannot_settle_the_native_window_through_a_future_clock(tmp_path, monkeypatch):
    """Server day 22 May: the panel has closed, the native 14+7 days have not."""
    from modules.intervention.application import workflow as workflow_module
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 5, 22, tzinfo=UTC)

    with native_api.case(tmp_path / "early-claim.sqlite3", monkeypatch) as c:
        campaign, native = native_api.initialize_authority(c)
        _execute_native(c, native)
        assert native_api.analyze(c, campaign, key="executed-outcome",
            changes={"observations": _native_panel(campaign)}).status_code == 202
        before = native_api.business(c)
        with monkeypatch.context() as patch:
            patch.setattr(workflow_module, "datetime", Clock)
            refused = _evaluate_native(c, native, datetime(2026, 6, 1, tzinfo=UTC))
            assert refused.status_code == 422 and "server clock" in refused.text, refused.text
            assert native_api.business(c) == before
            waiting = _evaluate_native(c, native, datetime(2026, 5, 22, tzinfo=UTC))
            assert waiting.status_code == 200 and waiting.json()["status"] == "EVALUATING", waiting.text
        done = _evaluate_native(c, native, datetime(2026, 6, 1, tzinfo=UTC))
        assert done.status_code == 200 and done.json()["status"] == "COMPLETED", done.text
        assert c.bundle.intervention_label_registry.get(native).is_mature


def test_match_controls_equidistant_and_multi_treatment_order_invariant_and_no_future_leakage() -> None:
    """Equidistant ties, multi-treatment order, and future outcome mutations cannot alter matches."""
    from modules.adlift.domain.incrementality import match_controls_with_diagnostics

    def _obs(levels: dict[str, float], *, future_boost: dict[str, float] | None = None) -> list[StoreDayMetric]:
        rows: list[StoreDayMetric] = []
        for sid, rev in levels.items():
            for day in PRE_DAYS:
                rows.append(_metric(sid, day, rev))
            boost = (future_boost or {}).get(sid, 0.0)
            for day in CAMPAIGN_DAYS:
                rows.append(_metric(sid, day, rev + boost))
        return rows

    base_obs = _obs({"t1": 100.0, "c-low": 90.0, "c-high": 110.0})
    mutated_obs = _obs({"t1": 100.0, "c-low": 90.0, "c-high": 110.0}, future_boost={"c-high": 99_999.0, "c-low": -50.0})
    seen: list[tuple[tuple[str, str], ...]] = []
    for obs in (base_obs, mutated_obs):
        for cand_order in (("c-low", "c-high"), ("c-high", "c-low")):
            camp = _campaign(obs, treatment_stores=("t1",), control_stores=cand_order, campaign_id="camp-tie")
            res = match_controls_with_diagnostics(camp)
            seen.append(tuple((m.treatment_store_id, m.control_store_id) for m in res.matches))
            assert res.balance.effective_control_count == len(res.matches) == 1
    assert len(set(seen)) == 1

    multi_obs = _obs({"t1": 100.0, "t2": 105.0, "c1": 102.0, "c2": 200.0})
    multi_mutated = _obs({"t1": 100.0, "t2": 105.0, "c1": 102.0, "c2": 200.0}, future_boost={"c1": 50_000.0})
    multi_seen: list[tuple[tuple[str, str], ...]] = []
    for obs in (multi_obs, multi_mutated):
        for tr_order in (("t1", "t2"), ("t2", "t1")):
            for cand_order in (("c1", "c2"), ("c2", "c1")):
                camp = _campaign(obs, treatment_stores=tr_order, control_stores=cand_order, campaign_id="camp-multi")
                res = match_controls_with_diagnostics(camp)
                multi_seen.append(tuple((m.treatment_store_id, m.control_store_id) for m in res.matches))
    assert len(set(multi_seen)) == 1
    assert multi_seen[0] == (("t1", "c1"), ("t2", "c2"))


def test_match_controls_uses_pre_treatment_context_and_preserves_revenue_baseline() -> None:
    """Contextual mode aligns store type/age/price; explicit baseline_revenue mode uses revenue only."""
    from modules.adlift.domain.incrementality import StoreContext

    observations: list[StoreDayMetric] = []
    for sid, pre, post in (
        ("t1", 1_000.0, 1_300.0),
        ("c-wrong-context", 1_005.0, 1_100.0),
        ("c-right-context", 1_050.0, 1_100.0),
        ("c-far", 2_000.0, 2_100.0),
    ):
        for day in PRE_DAYS:
            observations.append(_metric(sid, day, pre))
        for day in CAMPAIGN_DAYS:
            observations.append(_metric(sid, day, post))

    contexts = (
        StoreContext(store_id="t1", store_type="metro", store_age_days=400, avg_price=150.0, price_tier="mid", region="north", event_status="clean", context_as_of=date(2026, 5, 10)),
        StoreContext(store_id="c-wrong-context", store_type="suburb", store_age_days=40, avg_price=90.0, price_tier="budget", region="south", event_status="clean", context_as_of=date(2026, 5, 10)),
        StoreContext(store_id="c-right-context", store_type="metro", store_age_days=390, avg_price=148.0, price_tier="mid", region="north", event_status="clean", context_as_of=date(2026, 5, 10)),
        StoreContext(store_id="c-far", store_type="metro", store_age_days=410, avg_price=150.0, price_tier="mid", region="north", event_status="clean", context_as_of=date(2026, 5, 10)),
    )

    contextual = AdCampaign(
        campaign_id="camp-ctx",
        name="Context Match",
        treatment_store_ids=("t1",),
        candidate_control_store_ids=("c-wrong-context", "c-right-context", "c-far"),
        pre_period_start=date(2026, 5, 1),
        pre_period_end=date(2026, 5, 10),
        campaign_period_start=date(2026, 5, 11),
        campaign_period_end=date(2026, 5, 20),
        ad_spend=1_000.0,
        observations=tuple(observations),
        store_contexts=contexts,
        matching_mode="contextual",
    )
    report_ctx = run_incrementality(contextual, generated_at=GENERATED_AT)
    assert report_ctx.control_store_ids == ("c-right-context",)
    assert report_ctx.effective_control_count == len(report_ctx.control_store_ids) == len(report_ctx.matched_controls)
    assert report_ctx.estimator_metadata["effective_control_count"] == report_ctx.effective_control_count
    assert report_ctx.estimator_metadata["pair_count"] == report_ctx.effective_control_count
    assert "store_type_match" in report_ctx.matched_controls[0].match_reasons
    assert report_ctx.matching_balance is not None
    assert report_ctx.matching_balance.pre_revenue_gap_after <= report_ctx.matching_balance.pre_revenue_gap_before
    assert report_ctx.matching_balance.context_match_rate == 1.0

    baseline = AdCampaign(**{**contextual.__dict__, "matching_mode": "baseline_revenue"})
    report_base = run_incrementality(baseline, generated_at=GENERATED_AT)
    assert report_base.matching_mode == "baseline_revenue"
    assert report_base.control_store_ids == ("c-wrong-context",)


def test_match_controls_excludes_promo_construction_downtime_and_downgrades_unknown_events() -> None:
    """Confounded candidates are excluded with reasons; unknown events degrade and block causal claims."""
    from modules.adlift.domain.incrementality import StoreContext, StoreContextEvent

    observations: list[StoreDayMetric] = []
    for sid, pre, post in (
        ("t1", 1_000.0, 1_300.0),
        ("c-promo", 1_000.0, 1_100.0),
        ("c-build", 1_001.0, 1_100.0),
        ("c-down", 1_002.0, 1_100.0),
        ("c-unknown", 1_010.0, 1_100.0),
        ("c-clean", 1_020.0, 1_100.0),
        ("c-future-surprise", 1_003.0, 1_100.0),
    ):
        for day in PRE_DAYS:
            observations.append(_metric(sid, day, pre))
        for day in CAMPAIGN_DAYS:
            observations.append(_metric(sid, day, post))

    base_contexts = (
        StoreContext(store_id="t1", event_status="clean", context_as_of=date(2026, 5, 10)),
        StoreContext(store_id="c-promo", context_as_of=date(2026, 5, 10), events=(StoreContextEvent(event_type="promo", start_date=date(2026, 5, 11), known_at=date(2026, 5, 9)),)),
        StoreContext(store_id="c-build", context_as_of=date(2026, 5, 10), events=(StoreContextEvent(event_type="construction", start_date=date(2026, 5, 2), known_at=date(2026, 5, 2)),)),
        StoreContext(store_id="c-down", context_as_of=date(2026, 5, 10), events=(StoreContextEvent(event_type="outage", start_date=date(2026, 5, 5), known_at=date(2026, 5, 5)),)),
        StoreContext(store_id="c-unknown", context_as_of=date(2026, 5, 10), event_status="unknown"),
        StoreContext(store_id="c-clean", context_as_of=date(2026, 5, 10), event_status="clean"),
        # Surprise event only learned AFTER pre_period_end: must NOT leak into matching.
        StoreContext(store_id="c-future-surprise", context_as_of=date(2026, 5, 10), event_status="clean", events=(StoreContextEvent(event_type="promotion", start_date=date(2026, 5, 12), known_at=date(2026, 5, 12)),)),
    )

    camp_with_clean = AdCampaign(
        campaign_id="camp-events",
        name="Event Filtering",
        treatment_store_ids=("t1",),
        candidate_control_store_ids=("c-promo", "c-build", "c-down", "c-unknown", "c-clean", "c-future-surprise"),
        pre_period_start=date(2026, 5, 1),
        pre_period_end=date(2026, 5, 10),
        campaign_period_start=date(2026, 5, 11),
        campaign_period_end=date(2026, 5, 20),
        ad_spend=1_000.0,
        observations=tuple(observations),
        store_contexts=base_contexts,
    )
    report = run_incrementality(camp_with_clean, generated_at=GENERATED_AT)
    decisions = {d.store_id: d for d in report.control_candidates}
    assert decisions["c-promo"].status == "excluded" and "confounding_event:promotion" in decisions["c-promo"].reasons
    assert decisions["c-build"].status == "excluded" and "confounding_event:construction" in decisions["c-build"].reasons
    assert decisions["c-down"].status == "excluded" and "confounding_event:downtime" in decisions["c-down"].reasons
    # Future-only event was NOT excluded pre-treatment, and IS caught as campaign-window contamination.
    assert decisions["c-future-surprise"].status == "matched"
    assert report.control_store_ids == ("c-future-surprise",)
    assert any(f.store_id == "c-future-surprise" and "event:promotion" in f.intervention_ids for f in report.contamination)
    assert report.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert report.causal_claim_allowed is False

    # Unknown-only candidate: degraded match, explicit uncertainty, L2 cap, INCONCLUSIVE.
    camp_unknown_only = AdCampaign(
        campaign_id="camp-unknown",
        name="Unknown Only",
        treatment_store_ids=("t1",),
        candidate_control_store_ids=("c-promo", "c-unknown"),
        pre_period_start=date(2026, 5, 1),
        pre_period_end=date(2026, 5, 10),
        campaign_period_start=date(2026, 5, 11),
        campaign_period_end=date(2026, 5, 20),
        ad_spend=1_000.0,
        observations=tuple(observations),
        store_contexts=base_contexts,
    )
    unk_report = run_incrementality(camp_unknown_only, generated_at=GENERATED_AT)
    unk_decisions = {d.store_id: d for d in unk_report.control_candidates}
    assert unk_decisions["c-unknown"].status == "degraded_matched"
    assert "unknown_event_context" in unk_report.uncertainty_reasons
    assert unk_report.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert unk_report.causal_claim_allowed is False
    assert unk_report.recommendation is Recommendation.INCONCLUSIVE

    # All candidates excluded -> effective_control_count == 0, L1 before/after, non-causal.
    camp_none = AdCampaign(
        campaign_id="camp-none",
        name="All Excluded",
        treatment_store_ids=("t1",),
        candidate_control_store_ids=("c-promo", "c-build", "c-down"),
        pre_period_start=date(2026, 5, 1),
        pre_period_end=date(2026, 5, 10),
        campaign_period_start=date(2026, 5, 11),
        campaign_period_end=date(2026, 5, 20),
        ad_spend=1_000.0,
        observations=tuple(observations),
        store_contexts=base_contexts,
    )
    none_report = run_incrementality(camp_none, generated_at=GENERATED_AT)
    assert none_report.control_store_ids == ()
    assert none_report.effective_control_count == 0
    assert none_report.estimator_metadata["effective_control_count"] == 0
    assert none_report.evidence_level is EvidenceLevel.L1_BEFORE_AFTER
    assert none_report.causal_claim_allowed is False
    assert none_report.recommendation is Recommendation.INCONCLUSIVE


def test_placebo_test_passes_parallel_pre_period_and_blocks_pre_period_shock() -> None:
    """In-time placebo check passes steady pre-period and blocks causal claims on a pre-period shock."""
    clean = run_incrementality(
        _campaign(_flat_observations(treatment_pre=1_000, treatment_post=1_300, control_pre=1_000, control_post=1_100)),
        generated_at=GENERATED_AT,
    )
    assert clean.placebo_test is not None
    assert clean.placebo_test.status is PreTrendStatus.PASS
    assert clean.causal_claim_allowed is True

    # Step jump in second half of pre-period (same linear slope divergence might still fail or pass,
    # placebo catches the split shift explicitly).
    shock_obs: list[StoreDayMetric] = []
    for sid in ("t1", "t2"):
        for day in PRE_DAYS:
            shock_obs.append(_metric(sid, day, 1_000.0 if day <= 5 else 1_250.0))
        for day in CAMPAIGN_DAYS:
            shock_obs.append(_metric(sid, day, 1_400.0))
    for sid in ("c1", "c2"):
        for day in PRE_DAYS:
            shock_obs.append(_metric(sid, day, 1_000.0))
        for day in CAMPAIGN_DAYS:
            shock_obs.append(_metric(sid, day, 1_050.0))
    shock_report = run_incrementality(_campaign(shock_obs, campaign_id="camp-placebo-fail"), generated_at=GENERATED_AT)
    assert shock_report.placebo_test is not None
    assert shock_report.placebo_test.status is PreTrendStatus.FAIL
    assert shock_report.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert shock_report.causal_claim_allowed is False
    assert shock_report.recommendation is Recommendation.INCONCLUSIVE


# A reader both owners already admit; the refusals have their own tests below.
_OWNER_READS = {"authorize_adlift": lambda: True, "authorize_intervention": lambda _case: True}


def test_growth_action_maps_to_persisted_adlift_report_job_sweep_idempotency_and_tenant_scope(
    monkeypatch,
) -> None:
    """Growth Action reads back persisted AdLift report/job, sweep maturity, idempotency, and tenant scope."""
    from datetime import timedelta

    from modules.intervention.workers.observation_worker import run_observation_sweep
    from modules.opsboard.application import growth as growth_module

    app = create_app(external_provider_validation=lambda: None)
    tenant = "tenant-a"
    other_tenant = "tenant-other"
    adlift_hdr = {**ADLIFT_HEADERS, "x-tenant-id": tenant}
    growth_hdr = {
        "X-Subject-Id": "growth-operator",
        "X-Roles": "operations_manager,marketing_manager",
        "X-Tenant-Id": tenant,
    }
    other_hdr = {**growth_hdr, "X-Tenant-Id": other_tenant}
    client = TestClient(app)

    # 1. Run a real persisted AdLift job via the existing /adlift/incrementality-jobs API.
    campaign_payload = _api_campaign_payload(campaign_id="camp-growth-link-1", treatment_reports_during_campaign=True)
    job_resp = client.post(
        "/adlift/incrementality-jobs",
        json={"generated_at": GENERATED_AT.isoformat(), "campaigns": [campaign_payload]},
        headers={**adlift_hdr, "Idempotency-Key": "adlift-growth-job-1"},
    )
    assert job_resp.status_code == 202, job_resp.text
    job_id = job_resp.json()["job_id"]
    report_id = job_resp.json()["reports"][0]["report_id"]

    # 2. Open and execute a native AD_CAMPAIGN intervention (initially immature).
    exec_time = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
    workflow = app.state.intervention_workflow
    case = _open_and_execute_ad_case(
        workflow,
        store_id="t1",
        campaign_id="camp-growth-link-1",
        tenant_id=tenant,
        executed_at=exec_time,
    )

    # 3. Create a linked Growth action; retrying with the same Idempotency-Key must NOT duplicate.
    create_body = {
        "name": "春季搜尋廣告活動（模擬）",
        "segmentId": "seg-metro-dinner",
        "objective": "驗證 AdLift 報表與行動讀回",
        "targetLift": 2.0,
        "kind": "adlift",
        "campaignId": "camp-growth-link-1",
        "adliftJobId": job_id,
        "interventionId": case.intervention_id,
    }
    created = client.post(
        "/api/v1/operator/growth/actions",
        json=create_body,
        headers={**growth_hdr, "Idempotency-Key": "growth-link-idem-1"},
    )
    assert created.status_code == 200, created.text
    action_id = created.json()["id"]
    replayed = client.post(
        "/api/v1/operator/growth/actions",
        json=create_body,
        headers={**growth_hdr, "Idempotency-Key": "growth-link-idem-1"},
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["id"] == action_id
    assert replayed.json()["idempotentReplay"] is True

    # 4. Before observation sweep matures: maturityStatus is IMMATURE and closeout is blocked.
    class _ImmatureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return exec_time + timedelta(days=5)

    monkeypatch.setattr(growth_module, "datetime", _ImmatureClock)
    detail_immature = client.get(f"/api/v1/operator/growth/actions/{action_id}", headers=growth_hdr)
    assert detail_immature.status_code == 200, detail_immature.text
    adlift_data = detail_immature.json()["adlift"]
    assert adlift_data["status"] == "AVAILABLE"
    assert adlift_data["campaignId"] == "camp-growth-link-1"
    assert adlift_data["jobId"] == job_id
    assert adlift_data["reportId"] == report_id
    assert adlift_data["reportVersion"] == 1
    assert adlift_data["effectiveControlCount"] == 2
    assert adlift_data["preTrendStatus"] == "PASS"
    assert adlift_data["placeboStatus"] == "PASS"
    assert adlift_data["dataSource"] == "SIMULATED"
    assert adlift_data["banditEnabled"] is False
    assert adlift_data["maturityStatus"] == "IMMATURE"
    assert adlift_data["observationMature"] is False
    assert detail_immature.json()["closeoutGate"]["canClose"] is False

    # The same action read with a Growth grant only: this unbound receipt still
    # belongs to AdLift, whose own GET refuses the same person.
    ops_only = {**growth_hdr, "X-Subject-Id": "growth-only", "X-Roles": "operations_manager"}
    assert client.get(f"/adlift/incrementality-jobs/{job_id}", headers=ops_only).status_code == 403
    refused = client.get(f"/api/v1/operator/growth/actions/{action_id}", headers=ops_only)
    assert refused.status_code == 200 and report_id not in refused.text, refused.text
    assert refused.json()["adlift"]["accessDeniedReasons"] == ["adlift_view_denied"]
    assert refused.json()["adlift"]["status"] == "UNAVAILABLE"
    assert "incrementalRevenue" not in refused.json()["adlift"]
    assert refused.json()["closeoutGate"]["canClose"] is False
    monkeypatch.setattr(growth_module, "datetime", datetime)

    # 5. Immature observation sweep keeps case pending; mature sweep processes it cleanly.
    immature_sweep = run_observation_sweep(
        workflow,
        job_id="sweep-growth-immature",
        now=exec_time + timedelta(days=5),
        tenant_id=tenant,
    )
    assert case.intervention_id in immature_sweep.pending_ids

    # Collect the SAME persisted AdLift report bound to job_id (report_version=1).
    persisted_report = app.state.adlift_repository.latest_for_campaign("camp-growth-link-1")
    assert persisted_report is not None and persisted_report.report_id == report_id
    workflow.collect_adlift_outcome(
        case.intervention_id,
        report=persisted_report,
        actor="adlift-worker",
        dataset_version="sim-v2026.12",
        tenant_id=tenant,
    )
    mature_sweep = run_observation_sweep(
        workflow,
        job_id="sweep-growth-mature",
        now=exec_time + timedelta(days=22),
        tenant_id=tenant,
        auto_evaluate=True,
    )
    assert case.intervention_id in mature_sweep.matured_ids
    assert case.intervention_id in mature_sweep.evaluated_ids
    assert case.intervention_id in mature_sweep.qualified_ids

    detail_mature = client.get(f"/api/v1/operator/growth/actions/{action_id}", headers=growth_hdr)
    assert detail_mature.status_code == 200, detail_mature.text
    adlift_mature = detail_mature.json()["adlift"]
    assert adlift_mature["maturityStatus"] == "MATURE"
    assert adlift_mature["observationMature"] is True
    assert adlift_mature["outcomeQualified"] is True
    assert adlift_mature["auditEventId"]

    # 6. Cross-tenant isolation: HTTP layer rejects foreign tenant; service readback refuses foreign job/case.
    other_http = client.get(f"/api/v1/operator/growth/actions/{action_id}", headers=other_hdr)
    assert other_http.status_code == 403, other_http.text

    from modules.opsboard.application.growth import (
        GrowthConflict,
        GrowthService,
        enrich_action_with_adlift,
    )

    other_service = GrowthService(
        adlift_repository=app.state.adlift_repository,
        adlift_job_queue=app.state.job_queue,
        intervention_workflow=workflow,
        tenant_id=other_tenant,
    )
    with pytest.raises(GrowthConflict, match="intervention_tenant_mismatch"):
        other_service.create_action(
            name="跨租戶不可見測試",
            segment_id="seg-metro-dinner",
            objective="驗證跨租戶不得讀取他租戶報表與案件",
            target_lift=2.0,
            kind="adlift",
            campaign_id="camp-growth-link-1",
            adlift_job_id=job_id,
            intervention_id=case.intervention_id,
            actor_name="other-operator",
            tenant_id=other_tenant,
            idempotency_key="growth-link-other-tenant",
            adlift_context=_OWNER_READS,
        )
    other_readback = enrich_action_with_adlift(
        {
            "id": "growth-foreign-readback",
            "campaignId": "camp-growth-link-1",
            "adliftJobId": job_id,
            "interventionId": case.intervention_id,
            "status": "OUTCOME_READY",
        },
        adlift_repository=app.state.adlift_repository,
        job_queue=app.state.job_queue,
        intervention_workflow=workflow,
        tenant_id=other_tenant,
        **_OWNER_READS,
    )
    assert other_readback["adlift"]["status"] == "UNAVAILABLE"
    assert other_readback["adlift"]["reportId"] is None
    assert "intervention_tenant_mismatch" in other_readback["adlift"]["mismatchReasons"]

    # 7. Action linked to a no-control AdLift report cannot claim effectiveness or close.
    no_ctrl_payload = {
        **_api_campaign_payload(campaign_id="camp-growth-no-ctrl", treatment_reports_during_campaign=True),
        "candidate_control_store_ids": [],
    }
    nc_job = client.post(
        "/adlift/incrementality-jobs",
        json={"generated_at": GENERATED_AT.isoformat(), "campaigns": [no_ctrl_payload]},
        headers={**adlift_hdr, "Idempotency-Key": "adlift-growth-nc-job"},
    )
    assert nc_job.status_code == 202, nc_job.text
    nc_action = client.post(
        "/api/v1/operator/growth/actions",
        json={
            "name": "缺對照活動",
            "segmentId": "seg-metro-dinner",
            "objective": "驗證缺對照不得宣稱有效",
            "targetLift": 1.0,
            "kind": "adlift",
            "campaignId": "camp-growth-no-ctrl",
            "adliftJobId": nc_job.json()["job_id"],
        },
        headers={**growth_hdr, "Idempotency-Key": "growth-nc-idem"},
    )
    nc_detail = client.get(f"/api/v1/operator/growth/actions/{nc_action.json()['id']}", headers=growth_hdr)
    assert nc_detail.status_code == 200
    assert nc_detail.json()["adlift"]["effectiveControlCount"] == 0
    assert nc_detail.json()["adlift"]["causalClaimAllowed"] is False
    assert nc_detail.json()["closeoutGate"]["canClose"] is False


@contextmanager
def _origin_dev_content(monkeypatch):
    """Serialize reports as origin/dev did, before matching diagnostics existed."""
    from modules.adlift.domain.incrementality import (
        CONTEXTUAL_MATCHED_CONTROL_FIELDS,
        CONTEXTUAL_MATCHING_REPORT_FIELDS,
        IncrementalityReport,
        MatchedControl,
    )

    def without(original, fields):
        return lambda self: {k: v for k, v in original(self).items() if k not in fields}

    with monkeypatch.context() as patch:
        patch.setattr(MatchedControl, "to_readback",
            without(MatchedControl.to_readback, CONTEXTUAL_MATCHED_CONTROL_FIELDS))
        patch.setattr(IncrementalityReport, "to_readback",
            without(IncrementalityReport.to_readback, CONTEXTUAL_MATCHING_REPORT_FIELDS))
        yield


def _strip_to_origin_dev_pickles(c, campaign):
    """Leave the stored reports exactly as an origin/dev process pickled them."""
    from dataclasses import replace

    from modules.adlift.domain.incrementality import (
        CONTEXTUAL_MATCHED_CONTROL_FIELDS,
        CONTEXTUAL_MATCHING_REPORT_FIELDS,
    )
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    repository = c.bundle.adlift_repository
    stored = repository.history(campaign["campaign_id"])
    for report in stored:
        for item, fields in ((report, CONTEXTUAL_MATCHING_REPORT_FIELDS),
                *((match, CONTEXTUAL_MATCHED_CONTROL_FIELDS) for match in report.matched_controls)):
            for name in fields:
                item.__dict__.pop(name, None)
        repository._store.append_version(repository._C, report.report_id, report, group_key=report.campaign_id)
    tenant_repo = c.bundle.adlift_campaign_repository.for_tenant(native_api.TENANT)
    ready, version = tenant_repo.readiness(campaign["campaign_id"], campaign["revision"])
    [first] = [report for report in stored if report.report_id == ready.report.report_id]
    tenant_repo.save_readiness(replace(ready, report=first), expected=version)


def _native_workflow(c):
    from modules.intervention.application.workflow import InterventionWorkflow

    return InterventionWorkflow(repository=c.bundle.intervention_repository, audit_log=c.bundle.audit_log,
        label_hooks=[c.bundle.intervention_label_registry], campaign_budget_authority=c.authority)


def test_outcome_collected_before_the_upgrade_is_still_evaluated_by_the_sweep(tmp_path, monkeypatch) -> None:
    """An origin/dev outcome waiting for maturity keeps the source digest it was collected with."""
    import hashlib
    import json

    from modules.intervention.workers.observation_worker import run_observation_sweep
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    path = tmp_path / "collected-before-upgrade.sqlite3"
    with native_api.case(path, monkeypatch) as c, _origin_dev_content(monkeypatch):
        campaign, native = native_api.initialize_authority(c)
        _execute_native(c, native)
        job = native_api.analyze(c, campaign, key="dev-outcome", changes={"observations": _native_panel(campaign)})
        assert job.status_code == 202 and "matching_mode" not in job.json()["reports"][0], job.text
        _strip_to_origin_dev_pickles(c, campaign)

    with native_api.case(path, monkeypatch, seed=False) as c:
        collected = c.bundle.intervention_repository.get(native)
        report = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        assert report.predates_matching_diagnostics
        assert collected.status.value == "OBSERVING" and collected.outcome.report_id == report.report_id
        assert collected.outcome.source_record_sha256 == hashlib.sha256(json.dumps(job.json()["reports"][0],
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        sweep = run_observation_sweep(_native_workflow(c), job_id="after-upgrade", auto_evaluate=True,
            now=datetime(2026, 6, 1, tzinfo=UTC), tenant_id=native_api.TENANT)
        assert sweep.evaluated_ids == (native,) and not sweep.skip_reasons, sweep.to_dict()
        settled = c.bundle.intervention_repository.get(native)
        assert settled.status.value == "COMPLETED" and settled.outcome == collected.outcome


def test_legacy_origin_dev_pickled_report_and_job_readback_and_replay(tmp_path, monkeypatch) -> None:
    """Reports and bound jobs saved in origin/dev's pickle schema still read back and replay."""
    import json

    from modules.adlift.domain.incrementality import (
        CONTEXTUAL_MATCHED_CONTROL_FIELDS,
        CONTEXTUAL_MATCHING_REPORT_FIELDS,
    )
    from modules.opsboard.application.growth import _closeout_gate, enrich_action_with_adlift
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    path, headers = tmp_path / "legacy-dev-pickle.sqlite3", native_api._headers
    with native_api.case(path, monkeypatch) as c:
        campaign = native_api.create(c, stores=(native_api.STORE,))
        with _origin_dev_content(monkeypatch):
            first = native_api.analyze(c, campaign)
        assert first.status_code == 202, first.text
        report_id = first.json()["reports"][0]["report_id"]
        job_id = first.json()["job_id"]
        assert "matching_window" not in first.json()["reports"][0]
        assert "feature_distances" not in first.json()["reports"][0]["matched_controls"][0]
        _strip_to_origin_dev_pickles(c, campaign)

    # Re-open with a fresh process-like bundle on the same SQLite file.
    with native_api.case(path, monkeypatch, seed=False) as c:
        before = native_api.business(c)
        listed = c.client.get("/adlift/reports", headers=headers("marketer"))
        detail = c.client.get("/adlift/reports/" + campaign["campaign_id"], headers=headers("marketer"))
        receipt = c.client.get("/adlift/incrementality-jobs/" + job_id, headers=headers("marketer"))
        replay = c.client.post(
            "/adlift/incrementality-jobs",
            json=json.loads(first.request.content),
            headers={**headers("marketer"), "Idempotency-Key": "analysis-1"},
        )
        assert listed.status_code == 200 and listed.json()["count"] == 1, listed.text
        assert detail.status_code == 200 and detail.json()["report_id"] == report_id, detail.text
        assert receipt.status_code == 200 and receipt.json()["reports"][0]["report_id"] == report_id, receipt.text
        assert replay.status_code == 202 and replay.json()["created"] is False, replay.text
        assert replay.json()["job_id"] == job_id
        assert replay.json()["reports"] == first.json()["reports"]

        # GET and the original receipt agree on everything that was recorded;
        # what never was recorded reads as unknown, not as a clean match.
        recorded = first.json()["reports"][0]
        unknown = "matching_diagnostics_unavailable"
        for item in (detail.json(), listed.json()["items"][0]):
            assert {k: item[k] for k in recorded if k != "matched_controls"} == {
                k: v for k, v in recorded.items() if k != "matched_controls"}
            assert {k: item[k] for k in item if k not in recorded} == {
                **dict.fromkeys(CONTEXTUAL_MATCHING_REPORT_FIELDS), "uncertainty_reasons": [unknown]}
            for now, then in zip(item["matched_controls"], recorded["matched_controls"], strict=True):
                assert {k: now[k] for k in then} == then
                assert {k: now[k] for k in now if k not in then} == {
                    **dict.fromkeys(CONTEXTUAL_MATCHED_CONTROL_FIELDS),
                    "eligibility_status": "unknown", "uncertainty_reasons": [unknown]}

        # Growth shows the recorded numbers but cannot claim them as causal.
        action = enrich_action_with_adlift(
            {"id": "growth-legacy", "campaignId": campaign["campaign_id"], "status": "OUTCOME_READY"},
            adlift_repository=c.bundle.adlift_repository,
            tenant_id=native_api.TENANT,
            **_OWNER_READS,
        )
        assert action["adlift"]["status"] == "AVAILABLE" and action["adlift"]["reportId"] == report_id
        assert action["adlift"]["effectiveControlCount"] is None
        assert action["adlift"]["matchingMode"] is None
        assert action["adlift"]["uncertaintyReasons"] == [unknown]
        assert action["adlift"]["causalClaimAllowed"] is False
        action["adlift"].update(maturityStatus="MATURE", observationMature=True)
        assert _closeout_gate(action)["canClose"] is False
        assert native_api.business(c) == before


def test_missing_control_campaign_observation_is_excluded_not_zeroed() -> None:
    """Exact PR #2023 minimal repro: missing control campaign observations never become 0 revenue."""
    from modules.adlift.domain.incrementality import StoreContext, match_controls_with_diagnostics

    observations: list[StoreDayMetric] = []
    for day in (1, 2, 3, 4):
        observations.append(_metric("t1", day, 1_000.0))
        observations.append(_metric("c1", day, 1_000.0))
    for day in (11, 12, 13, 14):
        observations.append(_metric("t1", day, 1_000.0))
    # Intentionally NO campaign-period observations for control store c1.

    campaign = AdCampaign(
        campaign_id="camp-missing-control-post",
        name="Missing Control Campaign Post",
        treatment_store_ids=("t1",),
        candidate_control_store_ids=("c1",),
        pre_period_start=date(2026, 5, 1),
        pre_period_end=date(2026, 5, 4),
        campaign_period_start=date(2026, 5, 11),
        campaign_period_end=date(2026, 5, 14),
        ad_spend=100.0,
        observations=tuple(observations),
        store_contexts=(
            StoreContext(store_id="t1", event_status="clean", context_as_of=date(2026, 5, 4)),
            StoreContext(store_id="c1", event_status="clean", context_as_of=date(2026, 5, 4)),
        ),
    )
    pre_match = match_controls_with_diagnostics(campaign)
    assert [(m.treatment_store_id, m.control_store_id) for m in pre_match.matches] == [("t1", "c1")]

    report = run_incrementality(campaign, generated_at=GENERATED_AT)

    # Pre-treatment selection is preserved in control_candidates with explicit drop reason.
    cand_map = {d.store_id: d for d in report.control_candidates}
    assert cand_map["c1"].status == "matched"
    assert "missing_control_campaign_observation" in cand_map["c1"].reasons
    # Estimation, effective matched set, and evidence exclude the pair with missing campaign observations.
    assert report.matched_controls == ()
    assert report.control_store_ids == ()
    assert report.effective_control_count == 0
    assert report.matching_balance is not None and report.matching_balance.effective_control_count == 0
    assert report.estimator_metadata["effective_control_count"] == 0
    assert report.incremental_revenue == 0.0
    assert report.incremental_gross_margin == 0.0
    assert report.evidence_level is EvidenceLevel.L1_BEFORE_AFTER
    assert report.causal_claim_allowed is False
    assert report.recommendation is Recommendation.INCONCLUSIVE
    assert "missing_control_campaign_observation" in report.uncertainty_reasons
    assert report.store_results[0].control_store_ids == ()


def test_w16_pit_knowability_missing_coverage_and_campaign_confounded_guards() -> None:
    """Reject missing knowability timestamps, missing event coverage, and campaign-window confounded."""
    from modules.adlift.domain.incrementality import StoreContext, StoreContextEvent

    observations = _flat_observations(
        treatment_pre=1_000,
        treatment_post=1_300,
        control_pre=1_000,
        control_post=1_100,
        treatment_stores=("t1",),
        control_stores=("c1",),
    )

    # 1. Missing store_contexts entirely => unknown, NOT clean, capped at L2.
    no_ctx = run_incrementality(
        _campaign(observations, treatment_stores=("t1",), control_stores=("c1",), include_clean_context=False),
        generated_at=GENERATED_AT,
    )
    decisions_no_ctx = {d.store_id: d for d in no_ctx.control_candidates}
    assert decisions_no_ctx["c1"].event_status == "unknown"
    assert decisions_no_ctx["c1"].status == "degraded_matched"
    assert "unknown_event_context" in no_ctx.uncertainty_reasons
    assert no_ctx.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert no_ctx.causal_claim_allowed is False

    # 2. Context without context_as_of => rejected as PIT-knowable clean evidence.
    missing_as_of = run_incrementality(
        _campaign(
            observations,
            treatment_stores=("t1",),
            control_stores=("c1",),
            store_contexts=(
                StoreContext(store_id="t1", event_status="clean", context_as_of=date(2026, 5, 10)),
                StoreContext(store_id="c1", event_status="clean", context_as_of=None),
            ),
        ),
        generated_at=GENERATED_AT,
    )
    assert {d.store_id: d for d in missing_as_of.control_candidates}["c1"].event_status == "unknown"
    assert missing_as_of.causal_claim_allowed is False

    # 3. Event without known_at => NOT assumed knowable pre-treatment; treated as uncertainty.
    missing_known_at = run_incrementality(
        _campaign(
            observations,
            treatment_stores=("t1",),
            control_stores=("c1",),
            store_contexts=(
                StoreContext(store_id="t1", event_status="clean", context_as_of=date(2026, 5, 10)),
                StoreContext(
                    store_id="c1",
                    event_status="clean",
                    context_as_of=date(2026, 5, 10),
                    events=(StoreContextEvent(event_type="promotion", start_date=date(2026, 5, 2), known_at=None),),
                ),
            ),
        ),
        generated_at=GENERATED_AT,
    )
    assert {d.store_id: d for d in missing_known_at.control_candidates}["c1"].status == "degraded_matched"
    assert missing_known_at.causal_claim_allowed is False

    # 4. Complete parallel data with explicit campaign-period confounded on metric => L2, non-causal.
    metric_confounded_obs = [
        StoreDayMetric(
            **{**m.__dict__, "event_status": "confounded"}
        )
        if m.store_id == "c1" and m.business_date == date(2026, 5, 15)
        else m
        for m in observations
    ]
    metric_conf = run_incrementality(
        _campaign(metric_confounded_obs, treatment_stores=("t1",), control_stores=("c1",)),
        generated_at=GENERATED_AT,
    )
    assert any(f.store_id == "c1" and "event:confounded" in f.intervention_ids for f in metric_conf.contamination)
    assert metric_conf.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert metric_conf.causal_claim_allowed is False
    assert metric_conf.recommendation is Recommendation.INCONCLUSIVE

    # 5. Complete parallel data with explicit campaign-period confounded on StoreContext => L2, non-causal.
    ctx_conf = run_incrementality(
        _campaign(
            observations,
            treatment_stores=("t1",),
            control_stores=("c1",),
            store_contexts=(
                StoreContext(store_id="t1", event_status="clean", context_as_of=date(2026, 5, 10)),
                StoreContext(store_id="c1", event_status="clean", context_as_of=date(2026, 5, 10)),
                StoreContext(store_id="c1", event_status="confounded", context_as_of=date(2026, 5, 15)),
            ),
        ),
        generated_at=GENERATED_AT,
    )
    assert any(f.store_id == "c1" and "event:confounded" in f.intervention_ids for f in ctx_conf.contamination)
    assert ctx_conf.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert ctx_conf.causal_claim_allowed is False
    assert ctx_conf.recommendation is Recommendation.INCONCLUSIVE


def test_campaign_authority_wires_canonical_intervention_events_into_analysis(tmp_path, monkeypatch) -> None:
    """run_bound_analysis merges canonical intervention events without trusting request contexts alone."""
    from modules.intervention.domain.lifecycle import (
        Intervention,
        InterventionKind,
        InterventionStatus,
        ObservationWindowSpec,
    )
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    with native_api.case(tmp_path / "canonical-events.sqlite3", monkeypatch) as c:
        campaign = native_api.create(c, stores=(native_api.STORE,))
        # Seed a canonical MAINTENANCE intervention on control store 0 created before pre_period_end.
        ctrl_0 = native_api.CONTROLS[0]
        ctrl_1 = native_api.CONTROLS[1]
        maint = Intervention(
            intervention_id="int-canon-maint-0",
            store_id=ctrl_0,
            kind=InterventionKind.MAINTENANCE,
            status=InterventionStatus.OBSERVING,
            trigger_ref="scheduled_maintenance",
            expected_outcome="Scheduled maintenance",
            window_spec=ObservationWindowSpec(outcome_window_days=14, maturity_buffer_days=3),
            created_by="ops",
            planned_start=datetime(2026, 5, 2, 0, 0, tzinfo=UTC),
            planned_end=datetime(2026, 5, 15, 23, 59, tzinfo=UTC),
            created_at=datetime(2026, 5, 1, 8, 0, tzinfo=UTC),
        )
        c.bundle.intervention_repository.save(maint)
        obs = _flat_observations(
            treatment_pre=1_000,
            treatment_post=1_300,
            control_pre=1_000,
            control_post=1_100,
            treatment_stores=(native_api.STORE,),
            control_stores=(ctrl_0, ctrl_1),
        )

        def analyzed(key, coverage):
            resp = native_api.analyze(
                c,
                campaign,
                key=key,
                changes={
                    "candidate_control_store_ids": [ctrl_0, ctrl_1],
                    "observations": [m.to_dict() for m in obs],
                    "store_contexts": [
                        {"store_id": sid, "event_status": "clean", "context_as_of": as_of,
                         "source_snapshot_ids": snapshots}
                        for sid, as_of, snapshots in coverage
                    ],
                },
            )
            assert resp.status_code == 202, resp.text
            report = resp.json()["reports"][0]
            decisions = {d["store_id"]: d for d in report["control_candidates"]}
            # The recorded maintenance excludes store 0 whatever the request says.
            assert decisions[ctrl_0]["status"] == "excluded"
            assert "confounding_event:downtime" in decisions[ctrl_0]["reasons"]
            assert report["control_store_ids"] == [ctrl_1]
            return report, decisions[ctrl_1]

        sourced = ["events-2026-05-10"]
        everyone = (native_api.STORE, ctrl_0, ctrl_1)
        # No recorded event for store 1 is not evidence that nothing happened.
        # An unsourced, outdated or half-missing statement does not settle it.
        for key, coverage, control_status in (
            ("no-coverage", [], "unknown"),
            ("unsourced", [(sid, "2026-05-10", []) for sid in everyone], "unknown"),
            ("outdated", [(sid, "2026-04-30", sourced) for sid in everyone], "unknown"),
            ("control-missing", [(native_api.STORE, "2026-05-10", sourced)], "unknown"),
            ("treatment-missing", [(ctrl_1, "2026-05-10", sourced)], "clean"),
        ):
            report, control = analyzed(key, coverage)
            assert control["event_status"] == control_status, key
            assert control["status"] == ("matched" if control_status == "clean" else "degraded_matched"), key
            assert "unknown_event_context" in report["uncertainty_reasons"], key
            assert report["evidence_level"] == "L2", key
            assert report["causal_claim_allowed"] is False, key
            assert report["recommendation"] == "INCONCLUSIVE", key

        report, control = analyzed("covered", [(sid, "2026-05-10", sourced) for sid in everyone])
        assert control["status"] == "matched" and control["event_status"] == "clean"
        assert report["uncertainty_reasons"] == [] and report["contamination"] == []
        assert report["evidence_level"] == "L3" and report["causal_claim_allowed"] is True

        # The saved report names what the clean and excluded verdicts were read
        # from, not only the revenue rows, and so does the store's own result.
        saved = c.client.get("/adlift/reports/" + campaign["campaign_id"], headers=native_api._headers("marketer"))
        assert saved.status_code == 200 and saved.json()["report_id"] == report["report_id"], saved.text
        sources = saved.json()["context_sources"]
        assert sources == report["context_sources"]
        assert {ctx["store_id"] for ctx in sources if ctx["event_status"] == "clean"
            and ctx["source_snapshot_ids"] == sourced} == set(everyone)
        assert [(ctx["store_id"], event["event_id"], event["source"]) for ctx in sources
            for event in ctx["events"]] == [(ctrl_0, "int-canon-maint-0", "canonical:interventions")]
        assert set(sourced) < set(saved.json()["source_snapshot_ids"])
        assert set(sourced) < set(saved.json()["store_results"][0]["source_snapshot_ids"])


@pytest.mark.parametrize("fault", ["treatment_unknown", "treatment_pre_event", "treatment_pre_intervention",
    "baseline_confounded"])
def test_pre_treatment_flags_without_campaign_overlap_still_cap_the_claim(fault) -> None:
    """A treatment store cannot be swapped out, and the revenue baseline hides no confounder."""
    from dataclasses import replace

    from modules.adlift.domain.incrementality import StoreContext, StoreContextEvent

    as_of = date(2026, 5, 10)
    pre_only = StoreContextEvent(event_type="promotion", start_date=date(2026, 5, 2),
        end_date=date(2026, 5, 4), known_at=date(2026, 5, 1))
    contexts = {sid: StoreContext(store_id=sid, event_status="clean", context_as_of=as_of) for sid in ("t1", "c1")}
    mode, flag, flagged = "contextual", "unknown_event_context", "t1"
    if fault == "treatment_unknown":
        contexts["t1"] = StoreContext(store_id="t1", event_status="unknown", context_as_of=as_of)
    elif fault == "treatment_pre_event":
        contexts["t1"], flag = StoreContext(store_id="t1", events=(pre_only,), context_as_of=as_of), "event:promotion"
    elif fault == "treatment_pre_intervention":
        flag = "pre_period_intervention:int-price-change"
    else:
        contexts["c1"] = StoreContext(store_id="c1", events=(pre_only,), context_as_of=as_of)
        mode, flag, flagged = "baseline_revenue", "confounded_event_context", "c1"
    observations = _flat_observations(treatment_pre=1_000, treatment_post=1_300, control_pre=1_000,
        control_post=1_100, treatment_stores=("t1",), control_stores=("c1",))
    if fault == "treatment_pre_intervention":
        observations = [replace(m, active_intervention_ids=("int-price-change",))
            if m.store_id == "t1" and m.business_date.day == 3 else m for m in observations]
    campaign = _campaign(observations, treatment_stores=("t1",), control_stores=("c1",),
        store_contexts=tuple(contexts.values()))
    report = run_incrementality(AdCampaign(**{**campaign.__dict__, "matching_mode": mode}), generated_at=GENERATED_AT)

    assert report.control_store_ids == ("c1",)
    assert {f.store_id: f.intervention_ids for f in report.contamination} == {flagged: (flag,)}
    assert report.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert report.causal_claim_allowed is False
    assert report.control_candidates[0].event_status == ("confounded" if flagged == "c1" else "clean")


def _canonical_coverage(sid, as_of, snapshots):
    return {"store_id": sid, "event_status": "clean", "context_as_of": as_of, "source_snapshot_ids": snapshots}


def test_clean_coverage_needs_valid_sources_spanning_the_matching_window(tmp_path, monkeypatch) -> None:
    """(A) A [null], blank or unparseable source, or a first-day-only statement, leaves coverage unknown."""
    from modules.adlift.domain.incrementality import StoreContext
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    first_day = run_incrementality(_campaign(_flat_observations(treatment_pre=1_000, treatment_post=1_300,
        control_pre=1_000, control_post=1_100, treatment_stores=("t1",), control_stores=("c1",)),
        treatment_stores=("t1",), control_stores=("c1",), store_contexts=(
            StoreContext(store_id="t1", event_status="clean", context_as_of=date(2026, 5, 10)),
            StoreContext(store_id="c1", event_status="clean", context_as_of=date(2026, 5, 1)))),
        generated_at=GENERATED_AT)
    assert first_day.control_candidates[0].event_status == "unknown"
    assert first_day.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert first_day.causal_claim_allowed is False

    with native_api.case(tmp_path / "coverage-sources.sqlite3", monkeypatch) as c:
        campaign = native_api.create(c, stores=(native_api.STORE,))
        ctrl = native_api.CONTROLS[1]
        obs = _flat_observations(treatment_pre=1_000, treatment_post=1_300, control_pre=1_000,
            control_post=1_100, treatment_stores=(native_api.STORE,), control_stores=(ctrl,))
        everyone = (native_api.STORE, ctrl)
        valid = ["events-2026-05-10"]
        for key, as_of, snapshots, status, level in (
            ("null-source", "2026-05-10", [None], "unknown", "L2"),
            ("blank-source", "2026-05-10", ["", "  "], "unknown", "L2"),
            ("mixed-source", "2026-05-10", ["events-2026-05-10", None], "unknown", "L2"),
            ("string-source", "2026-05-10", "events-2026-05-10", "unknown", "L2"),
            ("object-source", "2026-05-10", [{"id": "events-2026-05-10"}], "unknown", "L2"),
            ("first-day-only", "2026-05-01", valid, "unknown", "L2"),
            ("whole-window", "2026-05-10", valid, "clean", "L3"),
        ):
            resp = native_api.analyze(c, campaign, key="coverage-" + key, changes={
                "candidate_control_store_ids": [ctrl], "observations": [m.to_dict() for m in obs],
                "store_contexts": [_canonical_coverage(sid, as_of, snapshots) for sid in everyone]})
            assert resp.status_code == 202, (key, resp.text)
            report = resp.json()["reports"][0]
            control = {d["store_id"]: d for d in report["control_candidates"]}[ctrl]
            assert control["event_status"] == status, key
            assert report["evidence_level"] == level, key
            assert report["causal_claim_allowed"] is (level == "L3"), key
            if status == "unknown":
                assert "unknown_event_context" in report["uncertainty_reasons"], key


def _seed_control_case(c, *, case_id, store_id, status, history, created_at, approval=None, version=1):
    from modules.intervention.domain.lifecycle import (
        ApprovalRecord,
        Intervention,
        InterventionKind,
        InterventionTransition,
        ObservationWindowSpec,
    )

    case = Intervention(
        intervention_id=case_id, store_id=store_id, kind=InterventionKind.PROMOTION, status=status,
        trigger_ref="synthetic_control_promotion", expected_outcome="Synthetic control-store promotion",
        window_spec=ObservationWindowSpec(outcome_window_days=7, maturity_buffer_days=1), created_by="ops",
        planned_start=datetime(2026, 5, 12, tzinfo=UTC), planned_end=datetime(2026, 5, 18, 23, 59, tzinfo=UTC),
        created_at=created_at, version=version,
        approval=None if approval is None else ApprovalRecord(approved=True, actor_id="reviewer",
            decision_reason="synthetic", approved_at=approval, policy_version="v1"),
        history=tuple(InterventionTransition(from_status=src, to_status=dst, actor="ops", action=dst.value.lower(),
            reason="synthetic", at=at) for src, dst, at in history))
    c.bundle.intervention_repository.save(case)


def test_post_cutoff_case_events_leave_the_control_set_unchanged(tmp_path, monkeypatch) -> None:
    """(B) Matching reads the case status provable at the cutoff; later approval/stop is contamination only."""
    from modules.intervention.domain.lifecycle import InterventionStatus as S
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    created = datetime(2026, 5, 5, 9, 0, tzinfo=UTC)
    pending = [(S.CANDIDATE, S.PENDING_APPROVAL, created)]
    approved_pre = [*pending, (S.PENDING_APPROVAL, S.APPROVED, datetime(2026, 5, 8, 9, 0, tzinfo=UTC))]
    after_cutoff = datetime(2026, 5, 12, 9, 0, tzinfo=UTC)
    scenarios = {
        # Pending at the cutoff: approval on 05-12 cannot have shaped the control set.
        "approved-after-cutoff": (
            dict(status=S.PENDING_APPROVAL, history=pending),
            dict(status=S.APPROVED, history=[*pending, (S.PENDING_APPROVAL, S.APPROVED, after_cutoff)],
                 approval=after_cutoff, version=2)),
        # Approved at the cutoff: stopping it on 05-12 cannot readmit the store.
        "stopped-after-cutoff": (
            dict(status=S.APPROVED, history=approved_pre, approval=approved_pre[-1][2]),
            dict(status=S.STOPPED, history=[*approved_pre, (S.APPROVED, S.STOPPED, after_cutoff)],
                 approval=approved_pre[-1][2], version=2)),
    }
    for name, (at_cutoff, later) in scenarios.items():
        with native_api.case(tmp_path / f"cutoff-{name}.sqlite3", monkeypatch) as c:
            campaign = native_api.create(c, stores=(native_api.STORE,))
            ctrl = native_api.CONTROLS[1]
            obs = _flat_observations(treatment_pre=1_000, treatment_post=1_300, control_pre=1_000,
                control_post=1_100, treatment_stores=(native_api.STORE,), control_stores=(ctrl,))
            coverage = [_canonical_coverage(sid, "2026-05-10", ["events-2026-05-10"])
                for sid in (native_api.STORE, ctrl)]

            changes = {"candidate_control_store_ids": [ctrl], "observations": [m.to_dict() for m in obs],
                "store_contexts": coverage}
            runs = []
            for step, seeded in enumerate((at_cutoff, later)):
                _seed_control_case(c, case_id="int-control-promo", store_id=ctrl, created_at=created, **seeded)
                resp = native_api.analyze(c, campaign, key=f"cutoff-{name}-{step}", changes=changes)
                assert resp.status_code == 202, (name, resp.text)
                report = resp.json()["reports"][0]
                runs.append((report, [(d["store_id"], d["status"], d["event_status"], d["reasons"])
                    for d in report["control_candidates"]]))
            (first, first_set), (second, second_set) = runs
            assert second_set == first_set, name
            assert second["control_store_ids"] == first["control_store_ids"], name
            if name == "approved-after-cutoff":
                # The store stays the control; the post-cutoff promotion contaminates the claim.
                assert first["control_store_ids"] == [ctrl] and first["evidence_level"] == "L3"
                assert {f["store_id"]: f["intervention_ids"] for f in second["contamination"]} == {
                    ctrl: ["event:promotion"]}
                assert second["evidence_level"] == "L2" and second["causal_claim_allowed"] is False
            else:
                assert first_set[0][1] == "excluded" and "confounding_event:promotion" in first_set[0][3]


def test_partial_control_coverage_reports_the_estimated_cohort_and_never_claims_the_campaign() -> None:
    """(C) One of two treatment stores matched: the report names its cohort and makes no campaign claim."""
    from dataclasses import replace

    from modules.adlift.domain.incrementality import StoreContext, StoreContextEvent

    observations = []
    for m in _flat_observations(treatment_pre=1_000, treatment_post=1_300, control_pre=1_000,
            control_post=1_100, treatment_stores=("t1", "t2"), control_stores=("c1", "c2")):
        day = m.business_date.day
        if m.store_id == "t2" and day in PRE_DAYS:
            # Diverging pre-trend outside the estimated cohort.
            m = replace(m, revenue=600.0 + 80.0 * day, gross_margin=(600.0 + 80.0 * day) * GROSS_MARGIN_RATE)
        if m.store_id in ("t1", "t2") and day in CAMPAIGN_DAYS:
            m = replace(m, ad_spend=40.0 if m.store_id == "t1" else 60.0)
        observations.append(m)
    promo = StoreContextEvent(event_type="promotion", start_date=date(2026, 5, 12), end_date=date(2026, 5, 15),
        known_at=date(2026, 5, 3))
    contexts = (
        *(StoreContext(store_id=sid, event_status="clean", context_as_of=date(2026, 5, 10))
          for sid in ("t1", "t2", "c1")),
        StoreContext(store_id="c2", events=(promo,), context_as_of=date(2026, 5, 10)),
    )
    report = run_incrementality(_campaign(observations, store_contexts=contexts), generated_at=GENERATED_AT)

    assert report.control_store_ids == ("c1",)
    assert report.estimation_scope == {
        "estimated_treatment_store_ids": ["t1"],
        "uncovered_treatment_store_ids": ["t2"],
        "estimated_ad_spend": 400.0,
        "spend_basis": "cohort_observed_panel_spend",
    }
    assert report.to_dict()["estimation_scope"] == report.estimation_scope
    # The diagnostics, the effect and its denominator describe the same cohort.
    assert report.pre_trend_status is PreTrendStatus.PASS
    assert report.surface_revenue == 1_300 * 10
    assert report.incremental_gross_margin == 1_000.0
    assert report.iromi == 2.5
    # Half the campaign has no counterfactual: no campaign-wide causal claim.
    assert "partial_treatment_coverage" in report.uncertainty_reasons
    assert report.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert report.causal_claim_allowed is False
    assert report.recommendation is Recommendation.INCONCLUSIVE
    assert report.label_registry_entry["causal_claim_allowed"] is False

    full = run_incrementality(_campaign(_flat_observations(treatment_pre=1_000, treatment_post=1_300,
        control_pre=1_000, control_post=1_100)), generated_at=GENERATED_AT)
    assert full.estimation_scope["uncovered_treatment_store_ids"] == []
    assert full.estimation_scope["spend_basis"] == "campaign_ad_spend"
    assert full.evidence_level is EvidenceLevel.L3_DID_VALIDATED


def test_same_day_context_snapshots_match_the_same_control_in_any_order() -> None:
    """(D) 08:00 and 18:00 snapshots of one store and day are ordered by time, not by array position."""
    from modules.adlift.domain.incrementality import StoreContext, match_controls_with_diagnostics

    observations = _flat_observations(treatment_pre=1_000, treatment_post=1_300, control_pre=1_000,
        control_post=1_100, treatment_stores=("t1",), control_stores=("c1", "c2"))
    morning = StoreContext(store_id="t1", event_status="clean", avg_price=100.0,
        context_as_of=datetime(2026, 5, 10, 8, 0, tzinfo=UTC), source_snapshot_ids=("price-t1-0800",))
    evening = StoreContext(store_id="t1", event_status="clean", avg_price=200.0,
        context_as_of=datetime(2026, 5, 10, 18, 0, tzinfo=UTC), source_snapshot_ids=("price-t1-1800",))
    controls = (
        StoreContext(store_id="c1", event_status="clean", avg_price=100.0, context_as_of=date(2026, 5, 10)),
        StoreContext(store_id="c2", event_status="clean", avg_price=200.0, context_as_of=date(2026, 5, 10)),
    )
    results = []
    for order in ((morning, evening), (evening, morning)):
        for ctrl_order in (controls, controls[::-1]):
            campaign = _campaign(observations, treatment_stores=("t1",), control_stores=("c1", "c2"),
                store_contexts=(*order, *ctrl_order))
            matching = match_controls_with_diagnostics(campaign)
            report = run_incrementality(campaign, generated_at=GENERATED_AT)
            results.append(([m.to_dict() for m in matching.matches], report.control_store_ids,
                [ctx.to_dict() for ctx in report.context_sources]))
    assert all(result == results[0] for result in results)
    # The latest snapshot before the cutoff (18:00, price 200) is the one matched on.
    assert results[0][1] == ("c2",)


def test_placebo_failure_blocks_intervention_sweep_and_growth_outcome_and_refresh(monkeypatch) -> None:
    """A placebo-failing report stays non-causal after sweep AND cannot write EFFECTIVE to Growth/Decision Log."""
    from datetime import timedelta

    from modules.intervention.domain.lifecycle import PretrendStatus
    from modules.intervention.workers.observation_worker import run_observation_sweep

    app = create_app(external_provider_validation=lambda: None)
    tenant = "tenant-a"
    adlift_hdr = {**ADLIFT_HEADERS, "x-tenant-id": tenant}
    growth_hdr = {
        "X-Subject-Id": "growth-operator",
        "X-Roles": "operations_manager,marketing_manager",
        "X-Tenant-Id": tenant,
    }
    client = TestClient(app)

    # Construct a campaign with a pre-period split shock so placebo FAILs while lift looks positive.
    obs: list[StoreDayMetric] = []
    for day in PRE_DAYS:
        obs.append(_metric("t1", day, 1_000.0 if day <= 5 else 1_250.0))
        obs.append(_metric("c1", day, 1_000.0))
    for day in CAMPAIGN_DAYS:
        obs.append(_metric("t1", day, 1_450.0))
        obs.append(_metric("c1", day, 1_050.0))

    camp_payload = {
        "campaign_id": "camp-placebo-block",
        "name": "Placebo Fail Campaign",
        "channel": "paid_search",
        "treatment_store_ids": ["t1"],
        "candidate_control_store_ids": ["c1"],
        "pre_period_start": "2026-05-01",
        "pre_period_end": "2026-05-10",
        "campaign_period_start": "2026-05-11",
        "campaign_period_end": "2026-05-20",
        "ad_spend": 500.0,
        "observations": [m.to_dict() for m in obs],
        "store_contexts": [
            {"store_id": "t1", "event_status": "clean", "context_as_of": "2026-05-10"},
            {"store_id": "c1", "event_status": "clean", "context_as_of": "2026-05-10"},
        ],
    }
    job_resp = client.post(
        "/adlift/incrementality-jobs",
        json={"generated_at": GENERATED_AT.isoformat(), "campaigns": [camp_payload]},
        headers={**adlift_hdr, "Idempotency-Key": "adlift-placebo-job"},
    )
    assert job_resp.status_code == 202, job_resp.text
    job_id = job_resp.json()["job_id"]
    report_dict = job_resp.json()["reports"][0]
    assert report_dict["placebo_test"]["status"] == "FAIL"
    assert report_dict["store_results"][0]["pre_trend_status"] == "FAIL"
    assert report_dict["causal_claim_allowed"] is False

    report_obj = app.state.adlift_repository.latest_for_campaign("camp-placebo-block")
    exec_time = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
    workflow = app.state.intervention_workflow
    case = _open_and_execute_ad_case(
        workflow,
        store_id="t1",
        campaign_id="camp-placebo-block",
        tenant_id=tenant,
        executed_at=exec_time,
    )
    workflow.collect_adlift_outcome(
        case.intervention_id,
        report=report_obj,
        actor="adlift-worker",
        dataset_version="sim-v2026.12",
        tenant_id=tenant,
    )
    sweep = run_observation_sweep(
        workflow,
        job_id="sweep-placebo-mature",
        now=exec_time + timedelta(days=25),
        tenant_id=tenant,
        auto_evaluate=True,
    )
    assert case.intervention_id in sweep.matured_ids
    matured = workflow.get(case.intervention_id)
    assert matured is not None and matured.effect is not None
    assert matured.effect.pretrend_status is PretrendStatus.FAIL
    assert matured.effect.outcome_qualified is False
    assert matured.effect.can_claim_causal is False
    assert matured.effect.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE

    # Create Growth action linked to this exact failing report/job/intervention and observe it.
    created = client.post(
        "/api/v1/operator/growth/actions",
        json={
            "name": "Placebo 失敗測試活動",
            "segmentId": "seg-metro-dinner",
            "objective": "驗證 placebo 失敗不得寫入有效",
            "targetLift": 2.0,
            "kind": "adlift",
            "campaignId": "camp-placebo-block",
            "adliftJobId": job_id,
            "interventionId": case.intervention_id,
        },
        headers={**growth_hdr, "Idempotency-Key": "growth-placebo-create"},
    )
    assert created.status_code == 200, created.text
    action_id = created.json()["id"]
    # Advance through the Growth lifecycle the workspace drives, up to OBSERVING.
    sub = client.post(
        f"/api/v1/operator/growth/actions/{action_id}/submit",
        json={},
        headers={**growth_hdr, "Idempotency-Key": "growth-placebo-submit"},
    )
    assert sub.status_code == 200, sub.text
    appr_id = sub.json()["approval"]["id"]
    dec = client.post(
        f"/api/v1/operator/growth/approvals/{appr_id}/decision",
        json={"decision": "approved", "reason": "Approve synthetic test"},
        headers={**growth_hdr, "Idempotency-Key": "growth-placebo-appr"},
    )
    assert dec.status_code == 200, dec.text
    exec_hdr = {
        "X-Subject-Id": "growth-executor",
        "X-Roles": "regional_supervisor",
        "X-Tenant-Id": tenant,
    }
    run_t = client.post(
        f"/api/v1/operator/growth/actions/{action_id}/transition",
        json={"targetStatus": "EXECUTED"},
        headers={**exec_hdr, "Idempotency-Key": "growth-placebo-run"},
    )
    assert run_t.status_code == 200, run_t.text
    obs_t = client.post(
        f"/api/v1/operator/growth/actions/{action_id}/transition",
        json={"targetStatus": "OBSERVING"},
        headers={**exec_hdr, "Idempotency-Key": "growth-placebo-obs"},
    )
    assert obs_t.status_code == 200, obs_t.text

    # Fast-forward Growth clock past the 14-day observation window.
    from modules.opsboard.application import growth as growth_module

    class _MatureGrowthClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz or UTC) + timedelta(days=20)

    monkeypatch.setattr(growth_module, "datetime", _MatureGrowthClock)

    # A caller-supplied lift or rung the saved report does not show is refused.
    for key, numbers in (("lift", {"observedLift": 12.0}), ("rung", {"evidenceLevel": "L3"})):
        contradicted = client.post(
            f"/api/v1/operator/growth/actions/{action_id}/outcome",
            json={"outcome": "EFFECTIVE", "requiredAction": "CLOSE", **numbers,
                  "rationale": "Caller numbers that the report does not support"},
            headers={**growth_hdr, "Idempotency-Key": f"growth-placebo-contradicted-{key}"},
        )
        assert contradicted.status_code == 409, contradicted.text
        assert "ADLIFT_OUTCOME_CONTRADICTS_REPORT" in contradicted.text
    assert client.get(f"/api/v1/operator/growth/actions/{action_id}", headers=growth_hdr).json()["status"] == "OBSERVING"

    # Asking for EFFECTIVE on the matured placebo-failing report persists INCONCLUSIVE.
    outcome_resp = client.post(
        f"/api/v1/operator/growth/actions/{action_id}/outcome",
        json={
            "outcome": "EFFECTIVE",
            "requiredAction": "CLOSE",
            "rationale": "Attempted causal claim on placebo-failed report",
        },
        headers={**growth_hdr, "Idempotency-Key": "growth-placebo-outcome"},
    )
    assert outcome_resp.status_code == 200, outcome_resp.text
    out_body = outcome_resp.json()
    assert out_body["growth_outcome"] == "INCONCLUSIVE"
    assert out_body["status"] != "CLOSED"
    assert out_body["closeoutGate"]["canClose"] is False
    assert out_body["decision"]["verdict"] == "判定待判定"

    refreshed = client.get(f"/api/v1/operator/growth/actions/{action_id}", headers=growth_hdr)
    assert refreshed.status_code == 200
    assert refreshed.json()["growthOutcome"] == "INCONCLUSIVE"
    assert refreshed.json()["evidenceLevel"] == "L2"
    assert refreshed.json()["status"] != "CLOSED"
    decisions = client.get("/api/v1/operator/growth/decisions", headers=growth_hdr).json()["items"]
    assert all(
        d["verdict"] != "判定有效" for d in decisions if d["ref"] == action_id
    )


def test_growth_rejects_mismatched_campaign_job_report_and_intervention() -> None:
    """Growth refuses stitching Campaign A with Job B, unrelated interventions, or drifted report versions."""
    app = create_app(external_provider_validation=lambda: None)
    tenant = "tenant-a"
    adlift_hdr = {**ADLIFT_HEADERS, "x-tenant-id": tenant}
    growth_hdr = {
        "X-Subject-Id": "growth-operator",
        "X-Roles": "operations_manager,marketing_manager",
        "X-Tenant-Id": tenant,
    }
    client = TestClient(app)

    job_a = client.post(
        "/adlift/incrementality-jobs",
        json={
            "generated_at": GENERATED_AT.isoformat(),
            "campaigns": [_api_campaign_payload(campaign_id="camp-A", treatment_reports_during_campaign=True)],
        },
        headers={**adlift_hdr, "Idempotency-Key": "job-A"},
    ).json()
    job_b = client.post(
        "/adlift/incrementality-jobs",
        json={
            "generated_at": GENERATED_AT.isoformat(),
            "campaigns": [_api_campaign_payload(campaign_id="camp-B", treatment_reports_during_campaign=True)],
        },
        headers={**adlift_hdr, "Idempotency-Key": "job-B"},
    ).json()
    case_b = _open_and_execute_ad_case(
        app.state.intervention_workflow,
        store_id="t1",
        campaign_id="camp-B",
        tenant_id=tenant,
        executed_at=datetime(2026, 5, 11, 9, 0, tzinfo=UTC),
    )

    # 1. Campaign A + Job B rejected on create.
    bad_job = client.post(
        "/api/v1/operator/growth/actions",
        json={
            "name": "錯配 Job",
            "segmentId": "seg-metro-dinner",
            "objective": "reject job mismatch",
            "targetLift": 1.0,
            "kind": "adlift",
            "campaignId": "camp-A",
            "adliftJobId": job_b["job_id"],
        },
        headers={**growth_hdr, "Idempotency-Key": "mismatch-job"},
    )
    assert bad_job.status_code == 409, bad_job.text
    assert "job_campaign_mismatch" in bad_job.text

    # 2. Campaign A + Intervention bound to Campaign B rejected on create.
    bad_intv = client.post(
        "/api/v1/operator/growth/actions",
        json={
            "name": "錯配 Intervention",
            "segmentId": "seg-metro-dinner",
            "objective": "reject intervention mismatch",
            "targetLift": 1.0,
            "kind": "adlift",
            "campaignId": "camp-A",
            "adliftJobId": job_a["job_id"],
            "interventionId": case_b.intervention_id,
        },
        headers={**growth_hdr, "Idempotency-Key": "mismatch-intv"},
    )
    assert bad_intv.status_code == 409, bad_intv.text
    assert "intervention_campaign_mismatch" in bad_intv.text

    # 3. Pinned wrong report version rejected on create.
    bad_ver = client.post(
        "/api/v1/operator/growth/actions",
        json={
            "name": "錯配報表版本",
            "segmentId": "seg-metro-dinner",
            "objective": "reject report version mismatch",
            "targetLift": 1.0,
            "kind": "adlift",
            "campaignId": "camp-A",
            "adliftJobId": job_a["job_id"],
            "adliftReportVersion": 99,
        },
        headers={**growth_hdr, "Idempotency-Key": "mismatch-ver"},
    )
    assert bad_ver.status_code == 409, bad_ver.text
    assert "report_version_mismatch" in bad_ver.text

    # 4. Readback helper also refuses pre-existing corrupted action links without stitching.
    from modules.opsboard.application.growth import enrich_action_with_adlift

    stitched = enrich_action_with_adlift(
        {
            "id": "growth-corrupt-1",
            "campaignId": "camp-A",
            "adliftJobId": job_b["job_id"],
            "interventionId": case_b.intervention_id,
            "status": "OUTCOME_READY",
        },
        adlift_repository=app.state.adlift_repository,
        job_queue=app.state.job_queue,
        intervention_workflow=app.state.intervention_workflow,
        tenant_id=tenant,
        **_OWNER_READS,
    )
    assert stitched["adlift"]["status"] == "UNAVAILABLE"
    assert stitched["adlift"]["reportId"] is None
    assert stitched["adlift"]["observationMature"] is None
    assert stitched["adlift"]["auditEventId"] is None
    assert stitched["adlift"]["causalClaimAllowed"] is False
    assert stitched["adlift"]["mismatchReasons"]

    # 5. A requested job or intervention nobody can read is refused, even though
    #    campaign A's own report exists and could be shown on its own.
    linked = {"id": "growth-unreadable", "campaignId": "camp-A", "status": "OUTCOME_READY"}
    owners = {
        "adlift_repository": app.state.adlift_repository,
        "job_queue": app.state.job_queue,
        "intervention_workflow": app.state.intervention_workflow,
        "tenant_id": tenant,
        **_OWNER_READS,
    }
    for link, missing_owner, reason in (
        ({"adliftJobId": "job-gone"}, None, "job_not_found"),
        ({"adliftJobId": job_a["job_id"]}, "job_queue", "job_unverifiable"),
        ({"interventionId": case_b.intervention_id}, None, "intervention_campaign_mismatch"),
        ({"interventionId": case_b.intervention_id}, "intervention_workflow", "intervention_unverifiable"),
    ):
        refused = enrich_action_with_adlift(
            {**linked, **link}, **{k: v for k, v in owners.items() if k != missing_owner}
        )["adlift"]
        assert refused["status"] == "UNAVAILABLE" and refused["reportId"] is None, reason
        assert refused["causalClaimAllowed"] is False, reason
        assert refused["mismatchReasons"] == [reason]


GROWTH = "/api/v1/operator/growth"


def _mount_growth(c):
    """The real Growth router over the native fixture's own durable owners."""
    from apps.api.app.routes.operator_modules.growth import create_growth_sub_router
    from apps.api.oday_api.security import dependencies
    from modules.opsboard.application.growth import GrowthService
    from shared.auth import Action
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    engine = dependencies.build_engine(audit_log=c.bundle.audit_log)

    def guard(action, resource="intervention"):
        return dependencies.require_operator_permission(resource, action, engine=engine)

    state = c.client.app.state
    state.audit_log, state.adlift_repository = c.bundle.audit_log, c.bundle.adlift_repository
    state.intervention_workflow, state.require_live_data = _native_workflow(c), True
    c.client.app.include_router(create_growth_sub_router(GrowthService(tenant_id=native_api.TENANT),
        require_view_permission_fn=guard(Action.VIEW, dependencies.OPERATOR_CONSOLE_RESOURCE),
        require_permission_fn=guard(Action.CREATE), require_approval_permission_fn=guard(Action.APPROVE),
        require_transition_permission_fn=guard(Action.EXECUTE)), prefix="/api/v1/operator")
    both = ["operations_manager", "marketing_manager"]
    c.mappings["growth-owner"] = {"roles": both, "scope": {"tenant_id": native_api.TENANT}}
    # Holds both roles, but for another store of the same tenant.
    c.mappings["growth-elsewhere"] = {"roles": both,
        "scope": {"tenant_id": native_api.TENANT, "store_ids": [native_api.OTHER]}}


def _growth_post(c, path, body, *, actor="growth-owner"):
    from uuid import NAMESPACE_URL, uuid5

    from tests.integration import test_adlift_campaign_budget_authority as native_api

    return c.client.post(GROWTH + path, json=body, headers={**native_api._headers(actor),
        "Idempotency-Key": str(uuid5(NAMESPACE_URL, f"{actor}:{path}:{sorted(body.items())}"))})


def _growth_draft(c, link, **kwargs):
    return _growth_post(c, "/actions", {"name": "模擬活動", "segmentId": "seg-metro-dinner",
        "objective": "同一行動讀回正式結果", "targetLift": 2.0, "kind": "adlift", **link}, **kwargs)


def _growth_read(c, action_id, *, actor="growth-owner"):
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    response = c.client.get(f"{GROWTH}/actions/{action_id}", headers=native_api._headers(actor))
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("linked_by", ["campaign", "readiness_job", "readiness_report"])
def test_one_growth_action_goes_from_draft_to_its_matured_formal_result(tmp_path, monkeypatch, linked_by) -> None:
    """A draft made on pre-execution evidence reads back the executed round's one outcome."""
    from datetime import timedelta

    from modules.intervention.workers.observation_worker import run_observation_sweep
    from modules.opsboard.application import growth as growth_module
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    with native_api.case(tmp_path / f"growth-{linked_by}.sqlite3", monkeypatch) as c:
        _mount_growth(c)
        campaign = native_api.create(c)
        analysis = native_api.analyze(c, campaign)
        assert analysis.status_code == 202, analysis.text
        readiness = analysis.json()["reports"][0]
        link = {"campaignId": campaign["campaign_id"], **{
            "campaign": {}, "readiness_job": {"adliftJobId": analysis.json()["job_id"]},
            "readiness_report": {"adliftReportId": readiness["report_id"],
                "adliftReportVersion": readiness["report_version"]}}[linked_by]}
        draft = _growth_draft(c, link)
        assert draft.status_code == 200, draft.text
        action_id = draft.json()["id"]
        # Only what the caller named is bound; the report it saw is audit.
        assert {k: draft.json()[k] for k in ("adliftJobId", "adliftReportId", "adliftReportVersion")} == {
            k: link.get(k) for k in ("adliftJobId", "adliftReportId", "adliftReportVersion")}
        before = _growth_read(c, action_id)["adlift"]
        assert (before["reportId"], before["reportStage"]) == (readiness["report_id"], "READINESS")
        assert before["causalClaimAllowed"] is False

        native = native_api.pending(c, campaign)
        assert native_api.decide(c, native).status_code == 200
        approval = _growth_post(c, f"/actions/{action_id}/submit", {})
        assert approval.status_code == 200, approval.text
        assert _growth_post(c, f"/approvals/{approval.json()['approval']['id']}/decision",
            {"decision": "approved", "reason": "模擬核准"}).status_code == 200
        started = datetime(2026, 5, 11, tzinfo=UTC)
        monkeypatch.setattr(growth_module, "_now_iso", lambda: started.isoformat())
        for target in ("EXECUTED", "OBSERVING"):
            moved = _growth_post(c, f"/actions/{action_id}/transition", {"targetStatus": target}, actor="executor")
            assert moved.status_code == 200, moved.text
        _execute_native(c, native)

        # Elapsed windows alone never turn approval evidence into a result.
        monkeypatch.setattr(growth_module, "_now_iso", lambda: (started + timedelta(days=22)).isoformat())
        waiting = _growth_read(c, action_id)
        assert waiting["status"] == "OBSERVING" and waiting["observation"]["status"] == "MATURE"
        assert waiting["adlift"]["reportStage"] == "READINESS"
        assert waiting["closeoutGate"]["canClose"] is False and waiting["closeoutGate"]["outcome"] == "PENDING"

        job = native_api.analyze(c, campaign, key="formal", changes={"observations": _native_panel(campaign)})
        assert job.status_code == 202, job.text
        formal = job.json()["reports"][0]
        assert formal["report_id"] != readiness["report_id"]
        assert formal["report_version"] > readiness["report_version"]
        collected = _growth_read(c, action_id)
        assert (collected["adlift"]["reportId"], collected["adlift"]["reportStage"]) == (formal["report_id"], "OUTCOME")
        assert collected["adlift"]["mismatchReasons"] == []
        assert "outcome_not_evaluated" in collected["adlift"]["disqualificationReasons"]
        assert collected["closeoutGate"]["canClose"] is False

        sweep = run_observation_sweep(_native_workflow(c), job_id="growth-formal", auto_evaluate=True,
            now=datetime(2026, 6, 1, tzinfo=UTC), tenant_id=native_api.TENANT)
        assert sweep.qualified_ids == (native,), sweep.to_dict()
        result = _growth_read(c, action_id)["adlift"]
        assert (result["reportId"], result["reportVersion"], result["jobId"], result["readinessReportId"]) == (
            formal["report_id"], formal["report_version"], job.json()["job_id"], readiness["report_id"])
        assert result["interventionId"] == native and result["interventionIds"] == [native]
        assert result["maturityStatus"] == "MATURE" and result["outcomeQualified"] is True
        assert result["auditEventId"] == c.bundle.intervention_repository.get(native).effect.audit_event_id
        assert result["causalClaimAllowed"] is True and result["incrementalRevenue"] == formal["incremental_revenue"]
        # The verdict basis is the saved report itself: its lift over the counterfactual and its rung.
        lift = round(formal["incremental_revenue"] / (formal["surface_revenue"] - formal["incremental_revenue"]) * 100, 2)
        assert formal["evidence_level"] == "L3"
        assert (result["observedLift"], result["evidenceLevel"]) == (lift, "L3")
        matured = _growth_read(c, action_id)
        # Still OBSERVING: the workspace judges it from here, with no separate OUTCOME_READY step.
        assert matured["status"] == "OBSERVING"
        assert matured["closeoutGate"] == {**matured["closeoutGate"], "outcome": "EFFECTIVE", "canClose": True}

        for numbers in ({"observedLift": 12.0}, {"evidenceLevel": "L2"}, {"observedLift": lift, "evidenceLevel": "L2"}):
            contradicted = _growth_post(c, f"/actions/{action_id}/outcome", {"outcome": "EFFECTIVE",
                "requiredAction": "CLOSE", "rationale": "與報表不符的數值", **numbers})
            assert contradicted.status_code == 409, contradicted.text
            assert "ADLIFT_OUTCOME_CONTRADICTS_REPORT" in contradicted.text
        assert _growth_read(c, action_id)["status"] == "OBSERVING"

        closed = _growth_post(c, f"/actions/{action_id}/outcome", {"outcome": "EFFECTIVE", "requiredAction": "CLOSE",
            "rationale": "模擬正式結果"})
        assert closed.status_code == 200 and closed.json()["status"] == "CLOSED", closed.text
        assert closed.json()["auditEvent"]["metadata"]["observedLift"] == lift
        assert closed.json()["auditEvent"]["metadata"]["evidenceLevel"] == "L3"
        # Restating the report's own numbers is not a contradiction.
        restated = _growth_post(c, f"/actions/{action_id}/outcome", {"outcome": "EFFECTIVE", "requiredAction": "CLOSE",
            "observedLift": lift, "evidenceLevel": "L3", "rationale": "模擬正式結果（重述）"})
        assert restated.status_code == 200 and restated.json()["status"] == "CLOSED", restated.text
        assert closed.json()["auditEvent"]["metadata"]["adliftReportId"] == formal["report_id"]
        final = _growth_read(c, action_id)
        assert (final["observedLift"], final["evidenceLevel"]) == (lift, "L3")
        # The closed verdict now names its exact evidence.
        assert (final["adliftReportId"], final["adliftReportVersion"], final["adliftJobId"]) == (
            formal["report_id"], formal["report_version"], job.json()["job_id"])
        assert final["adlift"]["reportId"] == formal["report_id"] and final["closeoutGate"]["canClose"] is True
        assert [i.intervention_id for i in c.bundle.intervention_repository.list_all()] == [native]


def test_growth_report_version_without_identity_is_a_controlled_refusal(tmp_path, monkeypatch) -> None:
    """(E) adliftReportVersion alone names no report: create and transition answer 409, never 500."""
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    with native_api.case(tmp_path / "growth-version-only.sqlite3", monkeypatch) as c:
        _mount_growth(c)
        listed = c.client.get(GROWTH + "/actions", headers=native_api._headers("growth-owner")).json()["count"]
        refused = _growth_draft(c, {"adliftReportVersion": 1})
        assert refused.status_code == 409, refused.text
        assert "report_identity_required" in refused.text
        assert c.client.get(GROWTH + "/actions", headers=native_api._headers("growth-owner")).json()["count"] == listed

        draft = _growth_draft(c, {})
        assert draft.status_code == 200, draft.text
        action_id = draft.json()["id"]
        approval = _growth_post(c, f"/actions/{action_id}/submit", {})
        assert approval.status_code == 200, approval.text
        assert _growth_post(c, f"/approvals/{approval.json()['approval']['id']}/decision",
            {"decision": "approved", "reason": "模擬核准"}).status_code == 200
        moved = _growth_post(c, f"/actions/{action_id}/transition",
            {"targetStatus": "EXECUTED", "adliftReportVersion": 1}, actor="executor")
        assert moved.status_code == 409, moved.text
        assert "report_identity_required" in moved.text
        assert _growth_read(c, action_id)["status"] == "APPROVED"


def test_growth_reads_and_writes_keep_the_adlift_and_intervention_owners_authority(tmp_path, monkeypatch) -> None:
    """Growth access opens neither the AdLift report nor a case outside the caller's stores."""
    from tests.integration import test_adlift_campaign_budget_authority as native_api

    with native_api.case(tmp_path / "growth-authority.sqlite3", monkeypatch) as c:
        _mount_growth(c)
        campaign, native = native_api.initialize_authority(c)
        report = c.bundle.adlift_repository.history(campaign["campaign_id"])[-1]
        by_campaign = _growth_draft(c, {"campaignId": campaign["campaign_id"]})
        by_case = _growth_draft(c, {"interventionId": native})
        assert by_campaign.status_code == by_case.status_code == 200, by_case.text
        by_campaign, by_case = by_campaign.json()["id"], by_case.json()["id"]
        # The native owners' own answers to the same people.
        for path, actor in (("/adlift/reports/" + campaign["campaign_id"], "ops"),
                ("/interventions/" + native, "marketer"), ("/interventions/" + native, "growth-elsewhere")):
            assert c.client.get(path, headers=native_api._headers(actor)).status_code == 403, (path, actor)

        owner = _growth_read(c, by_case)["adlift"]
        assert owner["reportId"] == report.report_id and owner["interventionStatus"] == "APPROVED"
        assert owner["accessDeniedReasons"] == []

        # Growth and intervention grants, no AdLift VIEW: the case, never the report.
        for action_id in (by_campaign, by_case):
            view = _growth_read(c, action_id, actor="ops")
            assert report.report_id not in str(view) and "incrementalRevenue" not in view["adlift"]
            assert view["adlift"]["accessDeniedReasons"] == ["adlift_view_denied"]
            assert view["adlift"]["reportEndpoint"] is None and view["closeoutGate"]["canClose"] is False
        assert view["adlift"]["interventionStatus"] == "APPROVED"

        # AdLift VIEW, no intervention VIEW: the report, never the case.
        view = _growth_read(c, by_campaign, actor="marketer")
        assert view["adlift"]["reportId"] == report.report_id and native not in str(view)
        assert view["adlift"]["accessDeniedReasons"] == ["intervention_view_denied"]
        assert view["adlift"]["maturityStatus"] == "UNAVAILABLE" and view["adlift"]["causalClaimAllowed"] is False

        # Both roles for another store: neither owner's object scope admits it.
        view = _growth_read(c, by_case, actor="growth-elsewhere")
        assert report.report_id not in str(view) and view["adlift"]["interventionStatus"] is None
        assert view["adlift"]["accessDeniedReasons"] == ["intervention_view_denied"]
        assert view["adlift"]["status"] == "UNAVAILABLE" and view["closeoutGate"]["canClose"] is False

        # No command may lean on evidence its caller cannot read.
        listed = c.client.get(GROWTH + "/actions", headers=native_api._headers("growth-owner")).json()["count"]
        for link, actor, reason in (({"campaignId": campaign["campaign_id"]}, "ops", "adlift_view_denied"),
                ({"interventionId": native}, "growth-elsewhere", "intervention_view_denied")):
            refused = _growth_draft(c, link, actor=actor)
            assert refused.status_code == 403 and reason in refused.text, refused.text
        assert c.client.get(GROWTH + "/actions", headers=native_api._headers("growth-owner")).json()["count"] == listed
        denials = [e for e in c.bundle.audit_log.list_events() if e.outcome == "deny" and e.actor in {
            "ops", "marketer", "growth-elsewhere"}]
        assert {e.actor for e in denials} == {"ops", "marketer", "growth-elsewhere"}


def test_growth_outcome_is_refused_without_adlift_view(monkeypatch) -> None:
    """A verdict on an AdLift-linked action needs the reader of its evidence, and changes nothing without one."""
    from modules.opsboard.application.growth import GrowthForbidden, GrowthService

    service = GrowthService(tenant_id="tenant-a")
    service._find_action("growth-7001")["campaignId"] = "camp-linked"
    before = service.export_state()
    with pytest.raises(GrowthForbidden, match="adlift_view_denied"):
        service.write_outcome(action_id="growth-7001", outcome="EFFECTIVE", required_action="CLOSE",
            observed_lift=9.0, evidence_level="L3", rationale="無權讀取證據", tenant_id="tenant-a",
            adlift_context={"authorize_intervention": lambda _case: True})
    assert service.export_state() == before
