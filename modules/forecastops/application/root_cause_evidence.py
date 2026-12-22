"""Current scoped diagnostic reader over recorded owners, plus Stage C judgement.

No request supplies values, policy versions, source snapshots or a model.
Original source IDs are references, not independently verified raw bytes or
observations. Evidence comes only from the same SQL owner, the same tenant and
the issue's store: saved Forecast alerts/outputs (all four dimensions and their
recorded source events), the canonical store opening date and the intervention
workflow's executions and recorded confounders. A record not yet known at the
prediction origin is never read in. The one versioned Stage C method judges the
eleven families from that evidence on read; nothing else is saved.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta

from modules.forecastops.domain.forecasting import resolve_operational_dimension
from modules.forecastops.domain.root_cause import (
    CONFOUNDER_FAMILIES,
    CONFOUNDER_SOURCE,
    DIMENSION_EVENT_SOURCE,
    DIMENSION_FAMILIES,
    DIMENSION_WINDOW_SOURCE,
    INTERVENTION_FAMILIES,
    INTERVENTION_SOURCE,
    STAGE_C_METHOD,
    STORE_PROFILE_SOURCE,
    DiagnosticEvidenceDenied,
    DiagnosticEvidenceEnvelope,
    DiagnosticEvidenceUnavailable,
    RecordedDiagnosticFact,
    RecordedDiagnosticSignal,
    RootCauseAssessment,
)
from modules.forecastops.infrastructure.root_cause_repository import (
    DurableDiagnosticEvidenceRepository,
)
from modules.opsboard.application.store_ops import DurableStoreOpsRepository
from modules.opsboard.application.store_ops_forecast import (
    current_issue_forecast,
    recorded_alert_forecast,
)
from shared.audit import AuditEvent
from shared.audit.policy import build_security_event
from shared.auth import (
    AccessRequest,
    Action,
    AuthorizationEngine,
    Decision,
    Environment,
    Principal,
    ResourceDescriptor,
)
from shared.infrastructure.persistence.audit_log import DurableAuditLog
from shared.infrastructure.persistence.repositories import (
    DurableForecastOpsRepository,
    DurableInterventionRepository,
    DurableStoreRepository,
)


def _time(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        raise DiagnosticEvidenceUnavailable("Recorded diagnostic timestamp must be aware")
    return result


_ENDED_WITHOUT_EXECUTION = frozenset({"REJECTED", "INELIGIBLE", "STOPPED", "ROLLED_BACK", "CLOSED"})


def _aware_or_none(value: object) -> datetime | None:
    if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None:
        return value
    return None


def _event_interval(event: dict) -> tuple[datetime, datetime] | None:
    """Recorded event span: its own bounds, else its whole business day."""
    started, ended = event.get("started_at"), event.get("ended_at")
    if isinstance(started, str) and isinstance(ended, str):
        return _time(started), _time(ended)
    if isinstance(event.get("business_date"), str):
        day = datetime.combine(datetime.fromisoformat(event["business_date"]).date(), time.min, tzinfo=UTC)
        return day, day + timedelta(days=1)
    return None


def _window(data: dict, origin: datetime) -> tuple[datetime, datetime]:
    """The issue's own recorded observation window, never a caller window."""
    spec = resolve_operational_dimension(data.get("targetMetric"))
    if spec is None:
        raise DiagnosticEvidenceUnavailable("Recorded diagnostic dimension is unknown")
    observed = data.get("observationWindow")
    if data.get("valueKind") == "observed_window":
        if not isinstance(observed, dict) or not observed.get("start") or not observed.get("end"):
            raise DiagnosticEvidenceUnavailable("Recorded observation window is unavailable")
        return _time(observed["start"]), _time(observed["end"])
    return origin - timedelta(days=spec.window_days), origin


class ScopedDiagnosticEvidenceReader:
    def __init__(self, *, engine, forecasts, issues, stores, evidence, audit, interventions) -> None:
        if (engine is None or not isinstance(forecasts, DurableForecastOpsRepository)
                or not isinstance(issues, DurableStoreOpsRepository)
                or not isinstance(stores, DurableStoreRepository)
                or not isinstance(evidence, DurableDiagnosticEvidenceRepository)
                or not isinstance(audit, DurableAuditLog)
                or not isinstance(interventions, DurableInterventionRepository)
                or any(owner is not engine for owner in (
                    forecasts._store.engine, issues._store.engine, stores._engine,
                    evidence.engine, audit._engine, interventions._store.engine,
                ))):
            raise DiagnosticEvidenceUnavailable("Diagnostic repositories require the same SQL owner")
        self.engine, self.forecasts, self.issues = engine, forecasts, issues
        self.stores, self.evidence, self.audit = stores, evidence, audit
        self.interventions = interventions

    @contextmanager
    def _transaction(self, principal, resource_id: str, correlation_id: str):
        try:
            with self.engine.transaction():
                yield
        except DiagnosticEvidenceDenied:
            # AuthorizationEngine's in-transaction denial was rolled back.
            # Retain the real denied attempt after rollback, with no source data.
            if isinstance(principal, Principal):
                self.audit.record(build_security_event(AccessRequest(
                    principal=principal, action=Action.VIEW,
                    resource=ResourceDescriptor(type="operator_console", resource_id=resource_id,
                                                tenant_id=principal.tenant_id, module="operator_console"),
                    environment=Environment(attributes={"correlation_id": correlation_id}),
                ), Decision.deny("Current diagnostic scope is denied")))
            raise

    def _issue(self, principal: Principal, issue_id: str, correlation_id: str):
        if (not isinstance(principal, Principal) or not principal.authenticated
                or not principal.subject_id.strip() or not principal.tenant_id
                or not isinstance(issue_id, str) or not issue_id.strip()
                or not isinstance(correlation_id, str) or not correlation_id.strip()):
            raise DiagnosticEvidenceDenied("Authenticated diagnostic scope is required")
        # No canonical Store-to-area/zone owner is available to prove these
        # explicit restrictions. Default ABAC does not inspect either axis.
        if principal.scope.assigned_area_ids or principal.scope.heat_zone_ids:
            raise DiagnosticEvidenceDenied("Diagnostic area or heat-zone scope cannot be established")
        # The public versioned read does not seed the legacy POC aggregate.
        state, version = self.issues.for_tenant(principal.tenant_id).read_versioned_state()
        if not isinstance(state, dict) or type(version) is not int or version < 1:
            raise DiagnosticEvidenceUnavailable("Diagnostic workflow source is not materialized")
        rows = state.get("issues")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise DiagnosticEvidenceUnavailable("Diagnostic workflow source is invalid")
        matches = [row for row in rows if row.get("id") == issue_id]
        if len(matches) != 1 or not isinstance(matches[0].get("storeId"), str):
            raise DiagnosticEvidenceDenied("Diagnostic issue is not available")
        issue = matches[0]
        store = self.stores.get_store(issue["storeId"])
        if store is None or store.tenant_id != principal.tenant_id or not store.is_current:
            raise DiagnosticEvidenceDenied("Diagnostic issue is not available")
        access = AccessRequest(
            principal=principal, action=Action.VIEW,
            resource=ResourceDescriptor(
                type="operator_console", resource_id=issue_id, module="operator_console",
                tenant_id=store.tenant_id, store_id=store.store_id,
                brand_id=store.brand_id, region_id=store.region_code,
            ),
            environment=Environment(attributes={"correlation_id": correlation_id}),
        )
        if not AuthorizationEngine(audit_log=self.audit).authorize(access).allowed:
            raise DiagnosticEvidenceDenied("Current diagnostic issue scope is denied")
        return issue, version, store

    def _recorded(self, principal: Principal, issue_id: str, correlation_id: str):
        issue, version, store = self._issue(principal, issue_id, correlation_id)
        projection = current_issue_forecast(
            issue=issue, tenant_id=principal.tenant_id,
            repository=self.forecasts, engine=self.engine,
        )
        data = projection.get("data")
        if projection.get("status") != "recorded" or not isinstance(data, dict):
            raise DiagnosticEvidenceUnavailable("Exact recorded Forecast source is unavailable")
        policy, model = data["policy"], data["modelBinding"]
        versions = (("forecast_feature", data["featureVersion"]),
                    ("policy_id", policy["id"]), ("policy_version", policy["version"]),
                    ("policy_version_id", policy["versionId"]))
        if model is not None:
            versions += tuple((key, value) for key, value in (
                ("model_id", model["model_id"]),
                ("model_version", model["model_version"]),
                ("model_name", model["model_name"]), ("model_stage", model["model_stage"]),
                ("model_dataset_snapshot", model["dataset_snapshot_id"]),
                ("model_label_version", model["label_version"]),
                ("model_artifact_sha256", model["artifact_sha256"]),
                ("model_feature_schema", model["feature_schema_version"]),
            ))
            versions += tuple(("model_" + key, model[key]) for key in (
                "registry_version", "source_run_id", "mlflow_run_id", "binding_resolved_at",
            ) if model[key] is not None)
        else:
            # An observed operational window: its recorded rule producer is the
            # version owner; it is never presented as a trained model.
            producer = data["producerBinding"]
            versions += (("producer_kind", producer["producerKind"]),
                         ("producer_name", producer["producerName"]),
                         ("producer_version", producer["producerVersion"]))
        scored_at = _time(data["scoredAt"])
        facts = tuple(RecordedDiagnosticFact(
            name=name, value=data[name], source_kind="recorded_forecast_result",
            source_id=data["forecastOutputId"], source_version=str(data["forecastVersion"]),
            recorded_at=scored_at,
        ) for name in (
            "actualRevenue", "siteScoreBaselineP50", "siteScoreGapRatio",
            "trajectoryClass", "dataQualityScore", "dataStalenessDays",
        ))
        # Each turning-point output is recorded with its own calibration status
        # and unobserved reason, so the heuristic index never reads as a
        # probability and an unobserved value never reads as zero.
        facts += tuple(RecordedDiagnosticFact(
            name=f"{output}.{key}", value=data[output][key],
            source_kind="recorded_forecast_result", source_id=data["forecastOutputId"],
            source_version=str(data["forecastVersion"]), recorded_at=scored_at,
        ) for output in ("turningPointIndex", "turningPointCalibratedProbability")
            for key in ("value", "calibrationStatus", "unobservedReason"))
        facts += tuple(RecordedDiagnosticFact(
            name=f"forecast.w{row['horizonWeeks']}.{quantile}", value=row[quantile],
            source_kind="recorded_forecast_result", source_id=data["forecastOutputId"],
            source_version=str(data["forecastVersion"]), recorded_at=scored_at,
        ) for row in data["bands"] for quantile in ("p10", "p50", "p90"))
        alert = data["alertAtRun"]
        if alert["state"] == "recorded":
            facts += tuple(RecordedDiagnosticFact(
                name="alert." + key, value=alert["data"][key], source_kind="recorded_forecast_alert",
                source_id=data["alertId"], source_version=policy["versionId"],
                recorded_at=_time(alert["data"]["openedAt"]),
            ) for key in ("level", "reasonCode"))
        origin = _time(data["predictionOriginTime"])
        window_start, window_end = _window(data, origin)
        signals = (self._dimension_signals(principal.tenant_id, issue["storeId"], origin)
                   + self._store_signals(store, origin)
                   + self._intervention_signals(principal.tenant_id, issue["storeId"], origin))
        return DiagnosticEvidenceEnvelope(
            tenant_id=principal.tenant_id, store_id=issue["storeId"], issue_id=issue_id,
            workflow_version=version, alert_id=data["alertId"],
            forecast_output_id=data["forecastOutputId"], prediction_run_id=data["predictionRunId"],
            forecast_version=data["forecastVersion"],
            prediction_origin_time=origin,
            feature_snapshot_time=_time(data["featureSnapshotTime"]), scored_at=scored_at,
            source_snapshot_ids=tuple(data["sourceSnapshotIds"]), versions=versions, facts=facts,
            window_start=window_start, window_end=window_end,
            signals=tuple(sorted(signals, key=lambda row: (row.family, row.source_kind, row.source_id))),
        )

    def _dimension_signals(self, tenant_id: str, store_id: str, origin: datetime):
        """Every saved same-store alert that the shared projection verifies.

        A record scored after the origin was not known then and is not read in.
        """
        signals, events = [], {}
        alerts = self.forecasts.list_alerts_by_store(tenant_id, store_id)
        for alert_id in sorted({alert.alert_id for alert in alerts}):
            projection = recorded_alert_forecast(
                alert_id=alert_id, store_id=store_id, tenant_id=tenant_id,
                repository=self.forecasts, engine=self.engine,
            )
            data = projection.get("data")
            if projection.get("status") != "recorded" or not isinstance(data, dict):
                continue
            scored_at = _time(data["scoredAt"])
            family = DIMENSION_FAMILIES.get(data["targetMetric"])
            spec = resolve_operational_dimension(data["targetMetric"])
            if scored_at > origin or family is None or spec is None:
                continue
            try:
                start, end = _window(data, _time(data["predictionOriginTime"]))
            except DiagnosticEvidenceUnavailable:
                continue
            alert, quality = data["alertAtRun"], data["qualityAtRun"]
            level = alert["data"]["level"] if alert["state"] == "recorded" else None
            reason = alert["data"]["reasonCode"] if alert["state"] == "recorded" else None
            reading = ("normal" if level == "green" and reason == "within_expected_band"
                       else "abnormal" if level in ("yellow", "orange", "red")
                       and reason == spec.alert_reason_code else "unassessed")
            if data["targetMetric"] == "revenue" and data["siteScoreBaselineP50"] is None:
                reading = "unassessed"
            limit = (quality["data"]["maxStalenessDays"] if quality["state"] == "recorded"
                     else spec.default_max_staleness_days)
            signals.append(RecordedDiagnosticSignal(
                family=family, source_kind=DIMENSION_WINDOW_SOURCE, source_id=alert_id,
                source_version=f"{data['forecastOutputId']}@{data['forecastVersion']}",
                recorded_at=scored_at, observed_start=start, observed_end=end, reading=reading,
                attributes=(
                    ("forecast_output_id", data["forecastOutputId"]),
                    ("prediction_run_id", data["predictionRunId"]),
                    ("policy_version_id", data["policy"]["versionId"]),
                    ("alert_level", level), ("alert_reason_code", reason),
                    ("metric_value", data["metricValue"]),
                    ("metric_numerator", data["metricNumerator"]),
                    ("metric_denominator", data["metricDenominator"]),
                    ("formula", data["dimension"]["formulaLabel"]),
                    ("max_staleness_days", limit),
                    ("data_provenance", data["dataProvenance"]),
                    ("source_event_ids", ",".join(data["sourceEventIds"])),
                ),
            ))
            for event in data["calculationDetails"].get("source_events") or ():
                interval = _event_interval(event) if isinstance(event, dict) else None
                if (interval is None or not isinstance(event.get("event_id"), str)
                        or event.get("tenant_id") != tenant_id or event.get("store_id") != store_id
                        or interval[1] > origin):
                    continue
                events.setdefault((family, event["event_id"]), RecordedDiagnosticSignal(
                    family=family, source_kind=DIMENSION_EVENT_SOURCE, source_id=event["event_id"],
                    source_version=",".join(event.get("source_snapshot_ids") or ()) or "unversioned",
                    recorded_at=scored_at, observed_start=interval[0], observed_end=interval[1],
                    reading="recorded",
                    attributes=(("window_source_id", alert_id),
                                ("data_provenance", event.get("data_provenance"))) + tuple(
                        (key, event[key]) for key in (
                            "business_date", "machine_id", "fault_code", "topic",
                            "topic_case_count", "downtime_minutes", "total_cost", "service_units",
                        ) if key in event),
                ))
        return tuple(signals) + tuple(events.values())

    @staticmethod
    def _store_signals(store, origin: datetime):
        """Canonical opening date; an opening after the origin is not a fact then."""
        if store.opened_on is None or store.opened_on > origin.date():
            return ()
        opened = datetime.combine(store.opened_on, time.min, tzinfo=UTC)
        return (RecordedDiagnosticSignal(
            family="Store-age Ramp", source_kind=STORE_PROFILE_SOURCE, source_id=store.store_id,
            source_version=str(store.effective_from.isoformat()), recorded_at=opened,
            observed_start=opened, observed_end=opened, reading="recorded",
            attributes=(("opened_on", store.opened_on.isoformat()),),
        ),)

    def _intervention_signals(self, tenant_id: str, store_id: str, origin: datetime):
        """Intervention workflow records as known at the origin, same tenant only.

        Execution after the origin is still unexecuted at the origin; a stop
        recorded after the origin does not shorten the known exposure; an
        outcome (and its confounders) collected after the origin is unknown.
        """
        signals, confounders = [], {}
        for case in sorted(self.interventions.list_by_store(store_id), key=lambda row: row.intervention_id):
            if case.store_id != store_id:
                continue
            outcome = case.outcome
            tenants = {value for value in (
                getattr(outcome, "tenant_id", None),
                getattr(getattr(outcome, "exposure", None), "tenant_id", None),
            ) if value is not None}
            if tenants - {tenant_id}:
                continue
            created = _aware_or_none(case.created_at)
            family = INTERVENTION_FAMILIES.get(getattr(case.kind, "value", str(case.kind)))
            if family is not None and created is not None and created <= origin:
                executed = _aware_or_none(getattr(case.execution, "executed_at", None))
                window = case.observation_window
                if executed is not None and executed <= origin and window is not None:
                    start, end = window.opened_at, max(case.planned_end, window.outcome_window_end)
                    stops = [row.at for row in case.history
                             if getattr(row.to_status, "value", None) in ("STOPPED", "ROLLED_BACK")
                             and _aware_or_none(row.at) is not None and row.at <= origin]
                    if stops:
                        end = min(stops)
                    reading, recorded = "executed", executed
                elif any(getattr(row.to_status, "value", None) in _ENDED_WITHOUT_EXECUTION
                         and _aware_or_none(row.at) is not None and row.at <= origin
                         for row in case.history):
                    # Rejected/withdrawn before the origin: never pending there.
                    start = end = None
                else:
                    start, end, reading, recorded = case.planned_start, case.planned_end, "unexecuted", created
                if (_aware_or_none(start) is not None and _aware_or_none(end) is not None
                        and start <= end):
                    signals.append(RecordedDiagnosticSignal(
                        family=family, source_kind=INTERVENTION_SOURCE, source_id=case.intervention_id,
                        source_version=(case.execution.execution_id if reading == "executed"
                                        else "unexecuted@" + case.policy_version),
                        recorded_at=recorded, observed_start=start, observed_end=end, reading=reading,
                        attributes=(("kind", getattr(case.kind, "value", str(case.kind))),
                                    ("planned_start", case.planned_start.isoformat()),
                                    ("planned_end", case.planned_end.isoformat()),
                                    ("trigger_ref", case.trigger_ref)),
                    ))
            collected = _aware_or_none(getattr(outcome, "collected_at", None))
            if outcome is None or collected is None or collected > origin:
                continue
            for event in outcome.confounders:
                confounder_family = CONFOUNDER_FAMILIES.get(str(event.kind).lower())
                if (confounder_family is None or event.store_id != store_id
                        or _aware_or_none(event.started_at) is None
                        or _aware_or_none(event.ended_at) is None or event.started_at > origin
                        or event.ended_at < event.started_at):
                    continue
                confounders.setdefault(event.event_id, RecordedDiagnosticSignal(
                    family=confounder_family, source_kind=CONFOUNDER_SOURCE, source_id=event.event_id,
                    source_version=f"{case.intervention_id}@outcome:{collected.isoformat()}",
                    recorded_at=collected, observed_start=event.started_at,
                    observed_end=event.ended_at, reading="recorded",
                    attributes=(("kind", event.kind), ("source_ref", event.source_ref),
                                ("description", event.description),
                                ("intervention_id", case.intervention_id)),
                ))
        return tuple(signals) + tuple(confounders.values())

    def _read(self, principal: Principal, issue_id: str, correlation_id: str):
        try:
            return self._recorded(principal, issue_id, correlation_id)
        except (DiagnosticEvidenceDenied, DiagnosticEvidenceUnavailable):
            raise
        except Exception as exc:
            # SQL/shape failures must escape the transaction for rollback.
            raise DiagnosticEvidenceUnavailable("Diagnostic source read unavailable") from exc

    def read_current(self, *, principal: Principal, issue_id: str, correlation_id: str):
        """No diagnostic/business rows are written by this read; Auth005 is real."""
        with self._transaction(principal, issue_id, correlation_id):
            return self._read(principal, issue_id, correlation_id)

    def capture(self, *, principal: Principal, issue_id: str, correlation_id: str):
        """Derive and retain actual sources, never accept a caller fact envelope."""
        with self._transaction(principal, issue_id, correlation_id):
            value = self._read(principal, issue_id, correlation_id)
            return self._retain(value, principal=principal, correlation_id=correlation_id)

    def _retain(self, value: DiagnosticEvidenceEnvelope, *, principal: Principal, correlation_id: str):
        """Write boundary after actual current-source admission, in its SQL tx.

        The atomic INSERT outcome, not an earlier existence read, owns the
        domain audit. A losing PG writer may receive the winner's same value.
        """
        with self.engine.transaction():
            receipt = self.evidence.save_with_created(value)
            if receipt.created:
                self.audit.record(AuditEvent(
                    event_type="forecastops.diagnostic_evidence.recorded",
                    actor=principal.subject_id, action="record_diagnostic_evidence",
                    resource=receipt.evidence.evidence_id, outcome="recorded", correlation_id=correlation_id,
                    metadata={"tenant_id": receipt.evidence.tenant_id, "store_id": receipt.evidence.store_id,
                              "issue_id": receipt.evidence.issue_id, "source_sha256": receipt.evidence.source_sha256,
                              "independent_observation_verified": False},
                ))
            return receipt.evidence

    def read_retained(self, *, principal: Principal, evidence_id: str, correlation_id: str):
        with self._transaction(principal, evidence_id, correlation_id):
            if (not isinstance(principal, Principal) or not principal.authenticated
                    or not principal.subject_id.strip() or not principal.tenant_id):
                raise DiagnosticEvidenceDenied("Authenticated diagnostic scope is required")
            value = self.evidence.get(principal.tenant_id, evidence_id)
            if value is None:
                raise DiagnosticEvidenceDenied("Diagnostic evidence is not available")
            current = self._read(principal, value.issue_id, correlation_id)
            if current.source_sha256 != value.source_sha256:
                raise DiagnosticEvidenceUnavailable("Retained diagnostic source no longer matches")
            return value

    def assess_current(self, *, principal: Principal, issue_id: str, correlation_id: str,
                       method=STAGE_C_METHOD) -> RootCauseAssessment:
        """Stage C judgement of the current evidence; nothing is written."""
        value = self.read_current(principal=principal, issue_id=issue_id, correlation_id=correlation_id)
        return method.analyze(value, method.configuration())

    def assess_retained(self, *, principal: Principal, evidence_id: str, correlation_id: str,
                        method=STAGE_C_METHOD) -> RootCauseAssessment:
        """Re-derive the same versioned judgement from verified retained evidence."""
        value = self.read_retained(principal=principal, evidence_id=evidence_id,
                                   correlation_id=correlation_id)
        return method.analyze(value, method.configuration())
