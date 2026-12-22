"""Stage B SQL/owner controls; synthetic registered inference, not real ML/PG.

The existing Forecast HTTP fixture runs the original Forecast writer and
retains its exact canonical joins. Its observations, snapshot IDs and model
artifact are explicitly engineering values; none becomes verified raw input.
"""
from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import timedelta

import pytest

from modules.forecastops.application.root_cause_evidence import ScopedDiagnosticEvidenceReader
from modules.forecastops.domain.root_cause import (
    CAUSE_CATEGORIES,
    DiagnosticEvidenceConflict,
    DiagnosticEvidenceDenied,
    DiagnosticEvidenceJob,
    DiagnosticEvidenceUnavailable,
)
from modules.forecastops.infrastructure.root_cause_repository import (
    DurableDiagnosticEvidenceRepository,
)
from shared.auth import DataClassification, Principal, Role, Scope
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.repositories import (
    DurableInterventionRepository,
    DurableStoreRepository,
)
from tests.integration._forecast_output_fixtures import rebound_output
from tests.integration.test_store_ops_current_forecast import (
    ORIGIN,
    STORE,
    TENANT,
)
from tests.integration.test_store_ops_current_forecast import (
    case as case,
)


@pytest.fixture
def diagnostic(case):
    # The Store Ops materializer writes only on a PG-dialect owner, so the
    # shared fixture observes that dialect while it materializes. Every
    # diagnostic owner then reads the same real SQLite file on its SQLite
    # path (the intervention owner's SQL keys on the dialect). Real PG is
    # covered by test_forecastops_diagnostic_evidence_postgresql.py.
    case.engine.dialect = "sqlite"
    # Exact owned canonical store rows, not a fake/unbound store repository.
    case.engine.execute("INSERT INTO tenants(tenant_id, tenant_name) VALUES (?, ?)", (TENANT, "Engineering"))
    case.engine.execute(
        "INSERT INTO brands(brand_id, tenant_id, brand_code, brand_name) VALUES (?, ?, ?, ?)",
        ("forecast-brand", TENANT, "engineering-forecast", "Engineering"),
    )
    case.engine.execute(
        "INSERT INTO address_locations(address_id, raw_address) VALUES (?, ?)",
        ("engineering-forecast-address", "Engineering only"),
    )
    stores = DurableStoreRepository(case.engine)
    stores.save_store(replace(case.stores.get_store(STORE), address_id="engineering-forecast-address"))
    evidence = DurableDiagnosticEvidenceRepository(case.documents)
    reader = ScopedDiagnosticEvidenceReader(
        engine=case.engine, forecasts=case.forecasts, issues=case.state,
        stores=stores, evidence=evidence, audit=case.audit,
        interventions=DurableInterventionRepository(case.documents),
    )
    principal = Principal(
        subject_id="engineering-diagnostic-reader", roles=frozenset({Role.OPERATIONS_MANAGER}),
        scope=Scope(tenant_id=TENANT, brand_ids=frozenset({"forecast-brand"}),
                    region_ids=frozenset({"north"}), store_ids=frozenset({STORE}),
                    modules=frozenset({"operator_console"}), clearance=DataClassification.CONFIDENTIAL),
    )
    return case, reader, principal


def _read(value, principal=None):
    case, reader, actor = value
    return reader.read_current(principal=principal or actor, issue_id=case.issue_id,
                               correlation_id="engineering-diagnostic-read")


def _rows(case):
    return {
        "documents": [dict(row) for row in case.engine.query(
            "SELECT * FROM durable_documents ORDER BY collection, doc_id")],
        "jobs": [dict(row) for row in case.engine.query("SELECT * FROM durable_jobs ORDER BY job_id")],
    }


def test_actual_saved_forecast_zero_is_recorded_but_no_independent_observation_or_cause(diagnostic):
    case, _, _ = diagnostic
    before, calls = _rows(case), case.inference.calls
    value = _read(diagnostic)
    facts = {row.name: row for row in value.facts}
    assert facts["actualRevenue"].value == 0.0
    assert facts["actualRevenue"].source_id == case.output.forecast_output_id
    assert facts["actualRevenue"].source_kind == "recorded_forecast_result"
    assert value.unknown_categories == CAUSE_CATEGORIES
    data = value.to_dict()
    assert data["cause_candidates"] is data["evidence_strength"] is data["data_confidence"] is None
    assert all(row["verification"] == "unverified_reference"
               for row in data["source_snapshot_references"])
    assert all(row["independent_observation_verified"] is False for row in data["facts"])
    assert value.feature_snapshot_time <= value.prediction_origin_time == ORIGIN
    assert dict(value.versions)["policy_version_id"] == case.alert.policy_version_id
    assert dict(value.versions)["model_id"] == case.output.model_version
    assert _rows(case) == before and case.inference.calls == calls
    with pytest.raises(FrozenInstanceError):
        value.store_id = "caller-store"
    with pytest.raises(FrozenInstanceError):
        value.facts[0].value = 999.0


@pytest.mark.parametrize("axis,value", [
    ("store_ids", frozenset({"different-store"})),
    ("brand_ids", frozenset({"different-brand"})),
    ("region_ids", frozenset({"different-region"})),
    ("modules", frozenset({"avm"})),
    ("clearance", DataClassification.PUBLIC),
])
def test_current_scope_reduction_denies_before_evidence_return_or_business_write(diagnostic, axis, value):
    case, _, principal = diagnostic
    before = _rows(case)
    principal = replace(principal, scope=replace(principal.scope, **{axis: value}))
    with pytest.raises(DiagnosticEvidenceDenied):
        _read(diagnostic, principal)
    assert _rows(case) == before
    denied = [event for event in case.audit.list_events(tenant_id=TENANT)
              if event.event_type == "security.authorization" and event.outcome == "deny"]
    assert len(denied) == 1 and denied[0].actor == principal.subject_id


def test_foreign_tenant_and_unauthenticated_principal_do_not_read_retained_evidence(diagnostic):
    case, reader, principal = diagnostic
    retained = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture")
    before = _rows(case)
    for denied in (replace(principal, authenticated=False),
                   replace(principal, scope=replace(principal.scope, tenant_id="other-tenant"))):
        with pytest.raises(DiagnosticEvidenceDenied):
            reader.read_retained(principal=denied, evidence_id=retained.evidence_id,
                                 correlation_id="denied-retained")
    assert _rows(case) == before


@pytest.mark.parametrize("change", ["future_feature_cutoff", "missing_snapshot_reference", "wrong_policy"])
def test_actual_retained_PIT_and_source_contradictions_are_unavailable(diagnostic, change):
    case, _, _ = diagnostic
    if change == "future_feature_cutoff":
        run = case.forecasts.get_prediction_run(TENANT, case.output.prediction_run_id)
        case.forecasts.save_prediction_run(TENANT, replace(run, feature_snapshot_time=ORIGIN + timedelta(seconds=1)))
    elif change == "missing_snapshot_reference":
        case.documents.put(case.forecasts._collection(case.forecasts._FORECASTS, TENANT),
                           case.output.forecast_output_id, rebound_output(case.output, source_snapshot_ids=()),
                           group_key=STORE, seq=case.output.forecast_version)
    else:
        case.forecasts.save_alert(replace(case.alert, policy_version_id="unrelated-policy"))
    before = _rows(case)
    with pytest.raises(DiagnosticEvidenceUnavailable):
        _read(diagnostic)
    assert _rows(case) == before


def test_current_canonical_store_owner_is_rechecked_for_retained_read(diagnostic):
    case, reader, principal = diagnostic
    retained = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture")
    reader.stores.save_store(replace(reader.stores.get_store(STORE), is_current=False))
    before = _rows(case)
    with pytest.raises(DiagnosticEvidenceDenied):
        reader.read_retained(principal=principal, evidence_id=retained.evidence_id,
                             correlation_id="store-revoked")
    assert _rows(case) == before


def test_immutable_capture_replay_and_reopen_preserve_exact_body(diagnostic):
    case, reader, principal = diagnostic
    first = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture")
    second = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture-replay")
    assert second == first
    events = [row for row in case.audit.list_events(tenant_id=TENANT)
              if row.event_type == "forecastops.diagnostic_evidence.recorded"]
    assert len(events) == 1 and events[0].actor == principal.subject_id
    other = SqliteEngine(case.engine.path)
    try:
        reopened = DurableDiagnosticEvidenceRepository(SqliteDocumentStore(other))
        assert reopened.get(TENANT, first.evidence_id) == first
        assert reopened.get("other-tenant", first.evidence_id) is None
    finally:
        other.close()


def test_actual_audit_failure_rolls_back_new_evidence_without_claiming_WORM_ack(diagnostic, monkeypatch):
    case, reader, principal = diagnostic
    before = _rows(case)
    record = case.audit.record

    def fail(event):
        if event.event_type == "forecastops.diagnostic_evidence.recorded":
            raise RuntimeError("engineering audit failure")
        return record(event)

    monkeypatch.setattr(case.audit, "record", fail)
    with pytest.raises(RuntimeError, match="engineering audit failure"):
        reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture-failure")
    assert _rows(case) == before


@pytest.mark.parametrize("owner", ["forecasts", "issues", "stores", "evidence", "audit", "interventions"])
def test_another_engine_cannot_be_composed_as_same_diagnostic_owner(diagnostic, tmp_path, owner):
    case, reader, _ = diagnostic
    other = SqliteEngine(tmp_path / "other-owner.sqlite")
    try:
        from modules.opsboard.application.store_ops import DurableStoreOpsRepository
        from shared.infrastructure.persistence.audit_log import DurableAuditLog
        from shared.infrastructure.persistence.repositories import DurableForecastOpsRepository

        documents = SqliteDocumentStore(other)
        wrong = {"forecasts": DurableForecastOpsRepository(documents),
                 "issues": DurableStoreOpsRepository(documents),
                 "stores": DurableStoreRepository(other),
                 "evidence": DurableDiagnosticEvidenceRepository(documents),
                 "audit": DurableAuditLog(other),
                 "interventions": DurableInterventionRepository(documents)}
        values = {"engine": case.engine, "forecasts": reader.forecasts, "issues": reader.issues,
                  "stores": reader.stores, "evidence": reader.evidence, "audit": reader.audit,
                  "interventions": reader.interventions}
        values[owner] = wrong[owner]
        with pytest.raises(DiagnosticEvidenceUnavailable, match="same SQL owner"):
            ScopedDiagnosticEvidenceReader(**values)
    finally:
        other.close()


def test_two_actual_SQL_owners_cannot_rebind_the_same_saved_source_identity(diagnostic):
    case, reader, principal = diagnostic
    first = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture")
    changed = replace(first, facts=(replace(first.facts[0], value=123.0), *first.facts[1:]))
    assert changed.evidence_id == first.evidence_id
    assert changed.source_sha256 != first.source_sha256
    other = SqliteEngine(case.engine.path)
    try:
        reopened = DurableDiagnosticEvidenceRepository(SqliteDocumentStore(other))
        with pytest.raises(DiagnosticEvidenceConflict):
            reopened.save(changed)
        assert reopened.get(TENANT, first.evidence_id) == first
    finally:
        other.close()


def test_original_factory_wires_actual_SQL_owner_and_memory_does_not_fallback(tmp_path, monkeypatch):
    from shared.infrastructure.persistence.factory import build_persistence

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
    monkeypatch.setenv("ODP_DEPLOY_ENV", "test")
    monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
    bundle = build_persistence(mode="durable", db_path=tmp_path / "factory-evidence.sqlite")
    try:
        reader = bundle.diagnostic_evidence_reader()
        assert reader.engine is bundle.engine is bundle.diagnostic_evidence_repository.engine
        assert reader.forecasts is bundle.forecastops_repository
        assert reader.issues is bundle.store_ops_repository
        assert reader.stores is bundle.store_repository
        assert reader.audit is bundle.audit_log
        assert reader.interventions is bundle.intervention_repository
    finally:
        bundle.engine.close()
    memory = build_persistence(mode="memory")
    assert memory.diagnostic_evidence_repository is None
    with pytest.raises(DiagnosticEvidenceUnavailable):
        memory.diagnostic_evidence_reader()


def test_worker_identity_contract_resolves_actual_evidence_and_never_accepts_metric_values(diagnostic):
    value = _read(diagnostic)
    payload = {"tenant_id": value.tenant_id, "store_id": value.store_id,
               "issue_id": value.issue_id, "expected_source_sha256": value.source_sha256}
    job = DiagnosticEvidenceJob.from_payload(payload)
    job.require_source(value)
    with pytest.raises(ValueError, match="source identity only"):
        DiagnosticEvidenceJob.from_payload({**payload, "actualRevenue": 999999})
    with pytest.raises(DiagnosticEvidenceConflict):
        job.require_source(replace(value, facts=(replace(value.facts[0], value=999999), *value.facts[1:])))


def test_retained_finite_numeric_tamper_does_not_recompute_its_integrity_claim(diagnostic):
    case, reader, principal = diagnostic
    value = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture")
    collection = reader.evidence._collection(TENANT)
    retained = case.documents.get(collection, value.evidence_id)
    changed = replace(value, facts=(replace(value.facts[0], value=999999), *value.facts[1:]))
    case.documents.put(collection, value.evidence_id, replace(retained, evidence=changed), seq=1)
    with pytest.raises(DiagnosticEvidenceUnavailable):
        reader.read_retained(principal=principal, evidence_id=value.evidence_id,
                             correlation_id="tampered-retained")


def test_workflow_version_progress_does_not_recreate_or_reset_retained_source(diagnostic):
    case, reader, principal = diagnostic
    first = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture")
    state, version = case.state.read_versioned_state()
    assert case.state.compare_and_save_state(state, expected_version=version)
    current = _read(diagnostic)
    assert current.workflow_version > first.workflow_version
    assert current.source_sha256 == first.source_sha256
    assert reader.capture(principal=principal, issue_id=case.issue_id,
                          correlation_id="after-workflow-version") == first
    retained = reader.read_retained(principal=principal, evidence_id=first.evidence_id,
                                    correlation_id="retained-current-owner")
    assert retained == first
    assert len([event for event in case.audit.list_events(tenant_id=TENANT)
                if event.event_type == "forecastops.diagnostic_evidence.recorded"]) == 1


def test_actual_insert_receipt_distinguishes_first_write_from_same_value_replay(diagnostic):
    _, reader, _ = diagnostic
    value = _read(diagnostic)
    first = reader.evidence.save_with_created(value)
    second = reader.evidence.save_with_created(value)
    assert first.created is True and second.created is False
    assert first.evidence == second.evidence == value
    assert reader.evidence.save(value) == value


@pytest.mark.parametrize("axis", ["assigned_area_ids", "heat_zone_ids"])
@pytest.mark.parametrize("operation", ["read_current", "capture", "read_retained"])
def test_explicit_unproven_area_or_heat_zone_scope_denies_all_diagnostic_reads(diagnostic, axis, operation):
    case, reader, principal = diagnostic
    retained = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="scope-setup")
    before, inference_calls = _rows(case), case.inference.calls
    old_events = {row.event_id: row for row in case.audit.list_events(tenant_id=TENANT)}
    reduced = replace(principal, scope=replace(principal.scope, **{axis: frozenset({"unrelated-restriction"})}))
    arguments = {"principal": reduced, "correlation_id": "unproven-" + axis + "-" + operation}
    arguments.update({"evidence_id": retained.evidence_id} if operation == "read_retained"
                     else {"issue_id": case.issue_id})
    with pytest.raises(DiagnosticEvidenceDenied, match="area or heat-zone scope"):
        getattr(reader, operation)(**arguments)
    assert _rows(case) == before and case.inference.calls == inference_calls
    events = {row.event_id: row for row in case.audit.list_events(tenant_id=TENANT)}
    assert {key: events[key] for key in old_events} == old_events
    added = [row for key, row in events.items() if key not in old_events]
    assert len(added) == 1
    assert (added[0].event_type, added[0].outcome, added[0].actor, added[0].correlation_id) == (
        "security.authorization", "deny", principal.subject_id, arguments["correlation_id"],
    )
    assert reader.evidence.get(TENANT, retained.evidence_id) == retained


# ---------------------------------------------------------------------------
# Stage C: traceable judgement of the eleven families (engineering simulated
# events through the original Forecast writer and the intervention owner).
# ---------------------------------------------------------------------------

from modules.forecastops.application.forecasting import ForecastOpsService  # noqa: E402
from modules.forecastops.domain.forecasting import (  # noqa: E402
    CustomerServiceTopicEvent,
    EquipmentDowntimeEvent,
    ForecastInput,
    UnitCostEvent,
    default_forecast_alert_policy,
)
from modules.forecastops.domain.root_cause import (  # noqa: E402
    STAGE_C_METHOD,
    RecordedDiagnosticSignal,
    TraceableEvidenceRootCauseMethod,
)
from modules.intervention.domain.lifecycle import (  # noqa: E402
    ConfounderEvent,
    EvaluationMethod,
    ExecutionRecord,
    Intervention,
    InterventionKind,
    InterventionOutcome,
    InterventionStatus,
    ObservationWindow,
    ObservationWindowSpec,
    PretrendStatus,
)
from shared.governance import InMemoryDecisionPolicyRepository  # noqa: E402

DAY = timedelta(days=1)


def _assess(value):
    case, reader, principal = value
    return reader.assess_current(principal=principal, issue_id=case.issue_id,
                                 correlation_id="engineering-stage-c")


def _judgement(assessment, category):
    return next(row for row in assessment.judgements if row.category == category)


def _produce(case, metric, events, *, scored_at=ORIGIN, run="engineering-dimension-run"):
    service = ForecastOpsService(
        repository=case.forecasts, runtime_mode="poc",
        policy_repository=InMemoryDecisionPolicyRepository([default_forecast_alert_policy(TENANT)]),
    )
    return service.forecast(
        [ForecastInput(store_id=STORE, tenant_id=TENANT, target_metric=metric,
                       prediction_origin_time=scored_at, operational_events=tuple(events))],
        prediction_run_id=f"{run}-{metric}", scored_at=scored_at,
    )


_DIMENSION_EVENTS = {
    "unit_cost": ("Cost Unit", {
        "support": lambda d: UnitCostEvent("sim-uc", TENANT, STORE, d, 1500.0, 100.0, 10.0, ("sim-uc-snap",),
                                           data_quality_score=1.0),
        "counter": lambda d: UnitCostEvent("sim-uc", TENANT, STORE, d, 1000.0, 100.0, 10.0, ("sim-uc-snap",),
                                           data_quality_score=1.0),
        "missing": lambda d: UnitCostEvent("sim-uc", TENANT, STORE, d, 1000.0, None, 10.0, ("sim-uc-snap",),
                                           data_quality_score=1.0),
    }),
    "cs_topic": ("Customer Experience", {
        "support": lambda d: CustomerServiceTopicEvent("sim-cs", TENANT, STORE, d, "machine_stuck", 25, 100,
                                                       ("sim-cs-snap",), data_quality_score=1.0),
        "counter": lambda d: CustomerServiceTopicEvent("sim-cs", TENANT, STORE, d, "machine_stuck", 1, 100,
                                                       ("sim-cs-snap",), data_quality_score=1.0),
        "missing": lambda d: CustomerServiceTopicEvent("sim-cs", TENANT, STORE, d, "machine_stuck", 1, None,
                                                       ("sim-cs-snap",), data_quality_score=1.0),
    }),
    "equipment_downtime": ("Equipment Availability", {
        "support": lambda d: EquipmentDowntimeEvent(
            "sim-eq", TENANT, STORE, (ORIGIN - DAY).date(), "M-1", 250.0, 1000.0,
            started_at=ORIGIN - DAY + timedelta(hours=8),
            ended_at=ORIGIN - DAY + timedelta(hours=12, minutes=10),
            fault_code="E-502", source_snapshot_ids=("sim-eq-snap",), data_quality_score=1.0),
        "counter": lambda d: EquipmentDowntimeEvent(
            "sim-eq", TENANT, STORE, d, "M-1", 10.0, 1000.0, fault_code="E-100",
            source_snapshot_ids=("sim-eq-snap",), data_quality_score=1.0),
        "missing": lambda d: EquipmentDowntimeEvent(
            "sim-eq", TENANT, STORE, d, "M-1", 10.0, None, fault_code="E-100",
            source_snapshot_ids=("sim-eq-snap",), data_quality_score=1.0),
    }),
}


def test_stage_c_without_other_sources_judges_only_the_recorded_revenue_gap(diagnostic):
    case, reader, principal = diagnostic
    before = _rows(case)
    first, second = _assess(diagnostic), _assess(diagnostic)
    assert first == second and first.assessment_id == second.assessment_id
    assert _rows(case) == before  # judgement on read; no assessment repository row
    assert tuple(row.category for row in first.judgements) == CAUSE_CATEGORIES
    states = {row.category: (row.state, row.reason_code) for row in first.judgements}
    assert states["Revenue Residual"] == ("supported", "RECORDED_DIMENSION_ABNORMAL")
    for family in ("Cost Unit", "Customer Experience", "Equipment Availability"):
        assert states[family] == ("unknown", "NO_RECORDED_SIGNAL")
    for family in ("Promotion", "Price", "Ad", "External Shock"):
        assert states[family] == ("unknown", "NO_RECORDED_EVENT")
    assert states["Store-age Ramp"] == ("unknown", "STORE_OPENING_DATE_UNRECORDED")
    assert states["Seasonality"] == states["Competitor"] == ("unknown", "NO_ADMITTED_SOURCE")
    revenue = _judgement(first, "Revenue Residual")
    cited = [row for row in revenue.evidence if row.role == "supporting"]
    assert [row.source_id for row in cited] == [case.alert.alert_id]
    assert cited[0].source_version == f"{case.output.forecast_output_id}@{case.output.forecast_version}"
    assert cited[0].recorded_at == ORIGIN and cited[0].observed_end == ORIGIN
    calc = dict(revenue.calculation)
    assert calc["metric_value"] == -1.0 and calc["metric_denominator"] == 100.0
    assert calc["alert_level"] == case.alert.alert_level.value and calc["coverage_ratio"] == 1.0
    data = first.to_dict()
    assert data["causal_effect_estimated"] is False and data["accuracy_validated"] is False
    assert data["method_version"] == "stage-c-v1"
    # The evidence envelope itself never carries a cause.
    assert reader.read_current(principal=principal, issue_id=case.issue_id,
                               correlation_id="x").to_dict()["cause_candidates"] is None


@pytest.mark.parametrize("metric", sorted(_DIMENSION_EVENTS))
@pytest.mark.parametrize("scenario,expected", [
    ("support", ("supported", "RECORDED_DIMENSION_ABNORMAL")),
    ("counter", ("contradicted", "RECORDED_DIMENSION_WITHIN_BAND")),
    ("missing", ("unknown", None)),
])
def test_each_operational_dimension_has_support_counter_and_missing_data(diagnostic, metric, scenario, expected):
    case, _, _ = diagnostic
    family, builders = _DIMENSION_EVENTS[metric]
    event = builders[scenario]((ORIGIN - 2 * DAY).date())
    _produce(case, metric, [event])
    judgement = _judgement(_assess(diagnostic), family)
    assert judgement.state == expected[0]
    if expected[1]:
        assert judgement.reason_code == expected[1]
        window = next(row for row in judgement.evidence if row.role in ("supporting", "contradicting"))
        assert window.recorded_at == ORIGIN and window.observed_end <= ORIGIN
        source = [row for row in judgement.evidence if row.role == "source_event"]
        assert [row.source_id for row in source] == ["sim-eq" if metric == "equipment_downtime"
                                                     else "sim-uc" if metric == "unit_cost" else "sim-cs"]
        assert source[0].source_version == event.source_snapshot_ids[0]
        assert any("simulated" in text for text in judgement.limitations)
    else:
        assert not any(row.role in ("supporting", "contradicting") for row in judgement.evidence)


def test_simulated_downtime_is_traced_to_its_exact_event_machine_and_time(diagnostic):
    case, _, _ = diagnostic
    event = _DIMENSION_EVENTS["equipment_downtime"][1]["support"]((ORIGIN - 2 * DAY).date())
    _produce(case, "equipment_downtime", [event])
    judgement = _judgement(_assess(diagnostic), "Equipment Availability")
    assert judgement.state == "supported"
    detail = next(row for row in judgement.evidence if row.role == "source_event")
    assert (detail.source_id, detail.observed_start, detail.observed_end) == (
        "sim-eq", event.started_at, event.ended_at)
    _, reader, principal = diagnostic
    signal = next(row for row in reader.read_current(principal=principal, issue_id=case.issue_id,
                                                     correlation_id="x").signals
                  if row.source_id == "sim-eq")
    assert signal.attribute("machine_id") == "M-1" and signal.attribute("fault_code") == "E-502"
    recorded = next(row for row in case.forecasts.history(TENANT, STORE)
                    if row.target_metric == "equipment_downtime")
    assert dict(judgement.calculation)["metric_value"] == recorded.metric_value > 0.2


@pytest.mark.parametrize("fault", ["future", "stale"])
def test_future_or_stale_dimension_signal_is_not_root_cause_evidence(diagnostic, fault):
    case, _, _ = diagnostic
    builder = _DIMENSION_EVENTS["equipment_downtime"][1]["counter"]
    if fault == "future":
        # Scored after the issue origin: not known at the origin, never read in.
        _produce(case, "equipment_downtime", [builder((ORIGIN + DAY).date())], scored_at=ORIGIN + 3 * DAY)
        expected = "NO_RECORDED_SIGNAL"
    else:
        _produce(case, "equipment_downtime", [builder((ORIGIN - 20 * DAY).date())], scored_at=ORIGIN - 18 * DAY)
        expected = "SIGNAL_STALE"
    judgement = _judgement(_assess(diagnostic), "Equipment Availability")
    assert (judgement.state, judgement.reason_code) == ("unknown", expected)


def test_contradicting_readings_in_one_window_stay_unknown_not_majority(diagnostic):
    case, _, _ = diagnostic
    builders = _DIMENSION_EVENTS["cs_topic"][1]
    _produce(case, "cs_topic", [builders["counter"]((ORIGIN - 3 * DAY).date())],
             scored_at=ORIGIN - 2 * DAY, run="engineering-earlier")
    _produce(case, "cs_topic", [builders["support"]((ORIGIN - 2 * DAY).date())])
    judgement = _judgement(_assess(diagnostic), "Customer Experience")
    assert (judgement.state, judgement.reason_code) == ("unknown", "CONFLICTING_EVIDENCE")
    assert {row.role for row in judgement.evidence} >= {"supporting", "contradicting"}


def _intervention(kind, *, iid, executed_at=None, planned_start, planned_end, created_at=None,
                  outcome=None):
    window = ObservationWindowSpec(7, 7)
    return Intervention(
        intervention_id=iid, store_id=STORE, kind=kind,
        status=InterventionStatus.OBSERVING if executed_at else InterventionStatus.APPROVED,
        trigger_ref="engineering-simulated", expected_outcome="engineering-simulated",
        planned_start=planned_start, planned_end=planned_end, window_spec=window,
        created_by="engineering", created_at=created_at or planned_start - 5 * DAY,
        execution=ExecutionRecord(f"exec-{iid}", "engineering", executed_at, "executed", "cid")
        if executed_at else None,
        observation_window=ObservationWindow(executed_at, 7, 7) if executed_at else None,
        outcome=outcome,
    )


_EVENT_FAMILIES = {
    InterventionKind.PROMOTION: "Promotion", InterventionKind.PRICE_CHANGE: "Price",
    InterventionKind.AD_CAMPAIGN: "Ad", InterventionKind.EXTERNAL_SHOCK: "External Shock",
}


@pytest.mark.parametrize("kind", sorted(_EVENT_FAMILIES, key=str))
@pytest.mark.parametrize("scenario,expected", [
    ("support", ("supported", "RECORDED_EVENT_IN_WINDOW")),
    ("counter", ("contradicted", "RECORDED_EVENTS_OUTSIDE_WINDOW")),
    ("missing", ("unknown", "EXECUTION_UNRECORDED")),
    ("executed_after_origin", ("unknown", "EXECUTION_UNRECORDED")),
    ("created_after_origin", ("unknown", "NO_RECORDED_EVENT")),
])
def test_each_intervention_family_has_support_counter_and_missing_data(diagnostic, kind, scenario, expected):
    _, reader, _ = diagnostic
    iid = f"engineering-{kind.value.lower()}-{scenario}"
    if scenario == "support":
        value = _intervention(kind, iid=iid, executed_at=ORIGIN - 3 * DAY,
                              planned_start=ORIGIN - 3 * DAY, planned_end=ORIGIN + DAY)
    elif scenario == "counter":
        value = _intervention(kind, iid=iid, executed_at=ORIGIN - 60 * DAY,
                              planned_start=ORIGIN - 60 * DAY, planned_end=ORIGIN - 55 * DAY)
    elif scenario == "missing":
        value = _intervention(kind, iid=iid, planned_start=ORIGIN - 3 * DAY, planned_end=ORIGIN + DAY)
    elif scenario == "executed_after_origin":
        value = _intervention(kind, iid=iid, executed_at=ORIGIN + DAY,
                              planned_start=ORIGIN - 3 * DAY, planned_end=ORIGIN + 2 * DAY)
    else:
        value = _intervention(kind, iid=iid, executed_at=ORIGIN + 2 * DAY, created_at=ORIGIN + DAY,
                              planned_start=ORIGIN - 3 * DAY, planned_end=ORIGIN + 2 * DAY)
    reader.interventions.save(value)
    judgement = _judgement(_assess(diagnostic), _EVENT_FAMILIES[kind])
    assert (judgement.state, judgement.reason_code) == expected
    cited = {row.role: row for row in judgement.evidence}
    if scenario == "support":
        assert (cited["supporting"].source_id, cited["supporting"].source_version) == (iid, f"exec-{iid}")
        assert cited["supporting"].observed_start == ORIGIN - 3 * DAY
        assert cited["supporting"].recorded_at == ORIGIN - 3 * DAY
    elif scenario == "counter":
        assert cited["contradicting"].observed_end == ORIGIN - 53 * DAY
    elif scenario == "created_after_origin":
        assert judgement.evidence == ()


def test_action_rejected_before_the_origin_is_not_pending_execution(diagnostic):
    from modules.intervention.domain.lifecycle import InterventionTransition

    _, reader, _ = diagnostic
    value = _intervention(InterventionKind.PROMOTION, iid="engineering-promotion-rejected",
                          planned_start=ORIGIN - 3 * DAY, planned_end=ORIGIN + DAY)
    rejected = replace(value, status=InterventionStatus.REJECTED, history=(InterventionTransition(
        from_status=InterventionStatus.PENDING_APPROVAL, to_status=InterventionStatus.REJECTED,
        actor="engineering", action="reject", reason="engineering", at=ORIGIN - 4 * DAY),))
    reader.interventions.save(rejected)
    judgement = _judgement(_assess(diagnostic), "Promotion")
    assert (judgement.state, judgement.reason_code) == ("unknown", "NO_RECORDED_EVENT")


def _construction_outcome(*, tenant_id=TENANT, collected_at=ORIGIN - DAY, started=ORIGIN - 5 * DAY,
                          ended=ORIGIN - DAY, store_id=STORE):
    return InterventionOutcome(
        collected_at=collected_at, incremental_revenue=0.0, incremental_gross_margin=0.0,
        has_control_group=False, pretrend_status=PretrendStatus.INCONCLUSIVE,
        treatment_store_count=1, control_store_count=0,
        evaluation_method=EvaluationMethod.PRE_POST if hasattr(EvaluationMethod, "PRE_POST")
        else next(iter(EvaluationMethod)),
        tenant_id=tenant_id,
        confounders=(ConfounderEvent(
            event_id="sim-road-construction-1", kind="road_construction", store_id=store_id,
            started_at=started, ended_at=ended, source_ref="engineering-city-notice",
            description="Simulated road construction at the store entrance",
        ),),
    )


@pytest.mark.parametrize("variant,expected", [
    ("in_window", ("supported", "RECORDED_EVENT_IN_WINDOW")),
    ("ended_before_window", ("contradicted", "RECORDED_EVENTS_OUTSIDE_WINDOW")),
    ("foreign_tenant", ("unknown", "NO_RECORDED_EVENT")),
    ("collected_after_origin", ("unknown", "NO_RECORDED_EVENT")),
    ("other_store", ("unknown", "NO_RECORDED_EVENT")),
])
def test_simulated_road_construction_is_traced_to_its_event_and_time(diagnostic, variant, expected):
    _, reader, _ = diagnostic
    outcome = {
        "in_window": _construction_outcome(),
        "ended_before_window": _construction_outcome(started=ORIGIN - 40 * DAY, ended=ORIGIN - 30 * DAY),
        "foreign_tenant": _construction_outcome(tenant_id="forecast-foreign-tenant"),
        "collected_after_origin": _construction_outcome(collected_at=ORIGIN + DAY),
        "other_store": _construction_outcome(store_id="forecast-other-store"),
    }[variant]
    reader.interventions.save(_intervention(
        InterventionKind.MAINTENANCE, iid="engineering-maintenance-" + variant,
        executed_at=ORIGIN - 50 * DAY, planned_start=ORIGIN - 50 * DAY, planned_end=ORIGIN - 45 * DAY,
        outcome=outcome,
    ))
    judgement = _judgement(_assess(diagnostic), "External Shock")
    assert (judgement.state, judgement.reason_code) == expected
    if variant == "in_window":
        cited = next(row for row in judgement.evidence if row.role == "supporting")
        assert (cited.source_kind, cited.source_id) == ("intervention_confounder", "sim-road-construction-1")
        assert (cited.observed_start, cited.observed_end) == (ORIGIN - 5 * DAY, ORIGIN - DAY)
        assert dict(judgement.calculation)["overlap_minutes"] == 4 * 24 * 60
    if variant == "foreign_tenant":
        _, reader, principal = diagnostic
        envelope = reader.read_current(principal=principal, issue_id=diagnostic[0].issue_id,
                                       correlation_id="x")
        assert "sim-road-construction-1" not in str(envelope.to_dict())


@pytest.mark.parametrize("opened,expected", [
    (ORIGIN - 30 * DAY, ("supported", "STORE_WITHIN_RAMP_WINDOW")),
    (ORIGIN - 400 * DAY, ("contradicted", "STORE_BEYOND_RAMP_WINDOW")),
    (None, ("unknown", "STORE_OPENING_DATE_UNRECORDED")),
    (ORIGIN + 10 * DAY, ("unknown", "STORE_OPENING_DATE_UNRECORDED")),
])
def test_store_age_ramp_reads_the_canonical_opening_date(diagnostic, opened, expected):
    _, reader, _ = diagnostic
    store = reader.stores.get_store(STORE)
    reader.stores.save_store(replace(store, opened_on=opened.date() if opened else None))
    judgement = _judgement(_assess(diagnostic), "Store-age Ramp")
    assert (judgement.state, judgement.reason_code) == expected
    if opened is not None and opened <= ORIGIN:
        calc = dict(judgement.calculation)
        assert calc["store_age_days"] == (ORIGIN - opened).days and calc["ramp_days"] == 182
        assert judgement.evidence[0].source_id == STORE


def test_revenue_residual_counter_and_missing_baseline_from_recorded_readings(diagnostic):
    _, reader, principal = diagnostic
    value = reader.read_current(principal=principal, issue_id=diagnostic[0].issue_id, correlation_id="x")
    revenue = next(row for row in value.signals if row.family == "Revenue Residual")
    rest = tuple(row for row in value.signals if row is not revenue)
    method = STAGE_C_METHOD

    def judge(signal):
        changed = replace(value, signals=tuple(sorted(
            (*rest, signal), key=lambda row: (row.family, row.source_kind, row.source_id))))
        return _judgement(method.analyze(changed, method.configuration()), "Revenue Residual")

    within = judge(replace(revenue, reading="normal", attributes=tuple(
        (key, "green" if key == "alert_level" else item) for key, item in revenue.attributes)))
    assert (within.state, within.reason_code) == ("contradicted", "RECORDED_DIMENSION_WITHIN_BAND")
    missing = judge(replace(revenue, reading="unassessed"))
    assert (missing.state, missing.reason_code) == ("unknown", "SIGNAL_UNASSESSED")


def test_retained_evidence_reproduces_the_same_versioned_judgement(diagnostic):
    case, reader, principal = diagnostic
    reader.interventions.save(_intervention(
        InterventionKind.PROMOTION, iid="engineering-promotion-retained", executed_at=ORIGIN - 3 * DAY,
        planned_start=ORIGIN - 3 * DAY, planned_end=ORIGIN + DAY))
    retained = reader.capture(principal=principal, issue_id=case.issue_id, correlation_id="capture")
    current = _assess(diagnostic)
    again = reader.assess_retained(principal=principal, evidence_id=retained.evidence_id,
                                   correlation_id="retained-assess")
    assert again == current and again.source_sha256 == retained.source_sha256
    # A later record (created after the origin) does not change what was known.
    reader.interventions.save(_intervention(
        InterventionKind.PRICE_CHANGE, iid="engineering-price-later", executed_at=ORIGIN + 2 * DAY,
        created_at=ORIGIN + DAY, planned_start=ORIGIN - 3 * DAY, planned_end=ORIGIN + 3 * DAY))
    assert reader.assess_retained(principal=principal, evidence_id=retained.evidence_id,
                                  correlation_id="retained-again") == current


def test_method_refuses_another_configuration_and_unowned_family_signals(diagnostic):
    _, reader, principal = diagnostic
    value = reader.read_current(principal=principal, issue_id=diagnostic[0].issue_id, correlation_id="x")
    configuration = TraceableEvidenceRootCauseMethod.configuration()
    with pytest.raises(DiagnosticEvidenceConflict):
        STAGE_C_METHOD.analyze(value, replace(configuration, parameter_sha256="0" * 64))
    with pytest.raises(DiagnosticEvidenceConflict):
        STAGE_C_METHOD.analyze(value, replace(configuration, method_version="stage-c-v0"))
    for family in ("Seasonality", "Competitor"):
        with pytest.raises(ValueError, match="no admitted owner"):
            RecordedDiagnosticSignal(family, "intervention_confounder", "x", "1", ORIGIN, ORIGIN,
                                     ORIGIN, "recorded")
    with pytest.raises(ValueError, match="after the prediction origin"):
        replace(value, signals=(replace(value.signals[0], recorded_at=ORIGIN + DAY),))


def _issue(case):
    state, _ = case.state.read_versioned_state()
    return next(row for row in state["issues"] if row["id"] == case.issue_id)


def test_store_ops_forecast_read_shows_traceable_judgements_of_its_own_forecast(diagnostic):
    from modules.opsboard.application.store_ops_forecast import (
        current_issue_forecast,
        with_root_cause,
    )

    case, _, _ = diagnostic
    event = _DIMENSION_EVENTS["equipment_downtime"][1]["support"]((ORIGIN - 2 * DAY).date())
    _produce(case, "equipment_downtime", [event])
    assessment = _assess(diagnostic)
    plain = current_issue_forecast(issue=_issue(case), tenant_id=TENANT,
                                   repository=case.forecasts, engine=case.engine)
    assert plain["data"]["rootCause"]["reason"] == "ROOT_CAUSE_CANDIDATE_UNPRODUCED"
    shown = with_root_cause(current_issue_forecast(issue=_issue(case), tenant_id=TENANT,
                                                   repository=case.forecasts, engine=case.engine),
                            assessment, tenant_id=TENANT)
    assert {key: value for key, value in shown["data"].items() if key != "rootCause"} == {
        key: value for key, value in plain["data"].items() if key != "rootCause"}
    root = shown["data"]["rootCause"]
    assert (root["state"], root["reason"]) == ("assessed", None)
    assert root["assessmentId"] == assessment.assessment_id
    assert (root["methodId"], root["methodVersion"]) == (assessment.method_id, "stage-c-v1")
    assert root["evidenceId"] == assessment.evidence_id and root["sourceSha256"] == assessment.source_sha256
    assert root["causalEffectEstimated"] is False and root["accuracyValidated"] is False
    assert [row["category"] for row in root["judgements"]] == list(CAUSE_CATEGORIES)
    for shown_row, judged in zip(root["judgements"], assessment.judgements, strict=True):
        assert (shown_row["state"], shown_row["reasonCode"], shown_row["rationale"]) == (
            judged.state, judged.reason_code, judged.rationale)
        assert shown_row["limitations"] == list(judged.limitations)
        if judged.state != "unknown":
            assert any(ref["role"] in ("supporting", "contradicting") and ref["sourceId"]
                       and ref["sourceVersion"] and ref["recordedAt"] for ref in shown_row["evidence"])
    equipment = next(row for row in root["judgements"] if row["category"] == "Equipment Availability")
    assert equipment["state"] == "supported"
    source = next(ref for ref in equipment["evidence"] if ref["role"] == "source_event")
    assert (source["sourceId"], source["sourceVersion"]) == ("sim-eq", "sim-eq-snap")
    assert (source["observedStart"], source["observedEnd"]) == (
        event.started_at.isoformat(), event.ended_at.isoformat())
    assert equipment["calculation"]["metric_value"] > 0.2
    seasonality = next(row for row in root["judgements"] if row["category"] == "Seasonality")
    assert (seasonality["state"], seasonality["evidence"]) == ("unknown", [])


@pytest.mark.parametrize("field,value", [
    ("tenant_id", "other-tenant"), ("store_id", "other-store"), ("issue_id", "ISS-FC-other"),
    ("alert_id", "other-alert"), ("forecast_output_id", "other-output"),
    ("prediction_origin_time", ORIGIN - DAY),
])
def test_store_ops_forecast_read_never_shows_another_forecasts_judgement(diagnostic, field, value):
    from modules.opsboard.application.store_ops_forecast import (
        current_issue_forecast,
        with_root_cause,
    )

    case, _, _ = diagnostic
    foreign = replace(_assess(diagnostic), **{field: value})

    def shown(assessment):
        return with_root_cause(current_issue_forecast(
            issue=_issue(case), tenant_id=TENANT, repository=case.forecasts, engine=case.engine,
        ), assessment, tenant_id=TENANT)["data"]["rootCause"]

    assert shown(foreign) == {
        "state": "unavailable", "reason": "ROOT_CAUSE_SOURCE_MISMATCH",
        "causeCandidate": None, "evidenceStrength": None, "dataConfidence": None}
    assert shown(_assess(diagnostic).to_dict())["reason"] == "ROOT_CAUSE_SOURCE_MISMATCH"
    # The reader denied or could not read: unavailable, never another judgement.
    assert shown(None) == {
        "state": "unavailable", "reason": "ROOT_CAUSE_EVIDENCE_UNAVAILABLE",
        "causeCandidate": None, "evidenceStrength": None, "dataConfidence": None}
    unrecorded = {"status": "unavailable", "reason": "CURRENT_FORECAST_SOURCE_UNAVAILABLE",
                  "issueId": case.issue_id, "storeId": STORE, "data": None}
    assert with_root_cause(dict(unrecorded), _assess(diagnostic), tenant_id=TENANT) == unrecorded
