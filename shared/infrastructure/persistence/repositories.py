"""Durable, SQLite-backed implementations of the product module repositories.

Each class mirrors the public surface of its ``InMemory*`` counterpart exactly
(same method names, same return values, same versioning semantics) so it is a
drop-in replacement behind the existing repository interfaces — domain and
application tests stay compatible. State lives in ``durable_documents`` via
:class:`SqliteDocumentStore`, so writes survive a process restart.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import Enum
from functools import wraps
from inspect import signature
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import UUID, uuid4

from models.shared_ml.artifact_store import (
    ArtifactRecord,
    artifact_uri,
    compute_content_digest,
    make_artifact_id,
)
from models.shared_ml.backtest import backtest_receipts_match
from models.shared_ml.model_card import ModelCard
from models.shared_ml.registry import ModelAlias, ModelRegistryError, ModelVersion
from models.shared_ml.validation import ValidationRun
from modules.adlift.domain.incrementality import IncrementalityReport
from modules.avm.domain import (
    AVM_FEATURE_VERSION_V1,
    LEGACY_UNKNOWN_QUALITY_STATUS,
    DataRoom,
    DealOutcome,
    NormalizedMargin,
    ValuationCase,
    ValuationInput,
    ValuationReport,
    rehydrate_legacy_report,
    rehydrate_legacy_valuation_card,
)
from modules.forecastops.domain.feedback import ForecastFeedback
from modules.forecastops.domain.forecasting import (
    Alert,
    ForecastOutput,
    ForecastSeries,
    InterventionHandoff,
    latest_forecast_per_store_dimension,
)
from modules.heatzone.application.absorption_outcome_recorder import (
    AbsorptionOutcomeConflictError,
    AbsorptionOutcomeWriteError,
    UnregisteredCellError,
    measurement_differences,
)
from modules.heatzone.application.merge_split_evidence import (
    AbsorptionOutcomeRecord,
    CellOutcomeSeries,
)
from modules.heatzone.domain.composition import (
    COMPOSITION_MODEL_VERSION,
    CompositionKind,
    CompositionValidationError,
    HeatZoneCompositionRecord,
    MergeSplitProposalRecord,
    ProposalStatus,
    ZoneLineage,
    approval_zone_assignments,
    parse_datetime,
    validate_composition_record,
)
from modules.heatzone.workers import HeatZoneBatchScoreResult
from modules.intervention.application.approval_contract import (
    InterventionOwnerIntegrityError,
    require_positive_intervention_version,
)
from modules.intervention.domain.lifecycle import (
    ACTIVE_INTERVENTION_STATUSES,
    Intervention,
    InterventionError,
    InterventionStatus,
    LabelRecord,
)
from modules.learninghub.domain import (
    BacktestReceipt,
    DatasetSnapshot,
    DqTriageRecord,
    InferenceComparison,
    MonitoringEvaluation,
    RetrainingRequest,
)
from modules.learninghub.infrastructure.repositories import (
    LearningHubReleaseConflict,
    ReleaseDecisionRecord,
)
from modules.listing.domain.models import CandidateSiteDraft, ListingDedupKey
from modules.netplan.domain import (
    ApprovalRecord as NetPlanApprovalRecord,
)
from modules.netplan.domain import (
    ConstraintDisclosureAcknowledgement as NetPlanConstraintDisclosureAcknowledgement,
)
from modules.netplan.domain import (
    ExecutionRecord as NetPlanExecutionRecord,
)
from modules.netplan.domain import (
    NetPlanScenario,
)
from modules.netplan.domain import (
    OutcomeRecord as NetPlanOutcomeRecord,
)
from modules.netplan.domain import (
    ScenarioSolveRecord as NetPlanScenarioSolveRecord,
)
from modules.netplan.infrastructure.repositories import ImmutableRecordError
from modules.opsboard.audit.domain.evidence import DecisionCard
from modules.priceops.domain.exploration import (
    ActivationReceipt,
    ExplorationBudgetExceededError,
    ExplorationDecision,
    ExplorationGate,
    ExplorationGateExpiredError,
    ExplorationGateRevokedError,
    PriceScope,
)
from modules.priceops.domain.pricing import (
    ApprovalRecord,
    DecisionWritebackRecord,
    InterventionTreatmentHandoff,
    LabelRegistryEntry,
    ObservationWindow,
    PlanAlreadyExistsError,
    PlanOptimization,
    PlanScenarioSimulation,
    PlanSimulation,
    PricingEffectEvaluation,
    PricingExecution,
    PricingPlan,
    RollbackPlan,
)
from modules.sitescore.domain.scoring import SiteScoreReport
from shared.audit.events import AuditEvent
from shared.domain import ForecastOutput as CanonicalForecastOutput
from shared.domain import Prediction, PredictionRun, SiteScoreRun
from shared.domain.models import (
    AddressLocation,
    Brand,
    Listing,
    Machine,
    MachineCycle,
    ManualCorrection,
    Store,
    Tenant,
    Transaction,
)
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.workflow.sitescore import RealizedSite, SiteScoreDecision
from solver.netplan import CandidateSiteLeaseTerms, StoreLeaseContract


class TenantScopeRequiredError(ValueError):
    """Raised when a production repository read omits its tenant boundary."""


class StaleRevisionError(ValueError):
    """Raised when a manual correction optimistic concurrency check fails."""


class InvalidCorrectionError(ValueError):
    """Raised when manual correction input validation fails."""


def _requires_tenant_scope(engine: Any) -> bool:
    return str(getattr(engine, "dialect", "")).lower() == "postgresql"


def _require_tenant_scope(engine: Any, tenant_id: str | None) -> str | None:
    normalized = str(tenant_id or "").strip()
    if _requires_tenant_scope(engine) and not normalized:
        raise TenantScopeRequiredError("tenant_id is required for PostgreSQL business-data reads")
    return normalized or None


def _assert_tenant_scope(record_tenant: str | None, request_tenant: str | None) -> None:
    """Fail closed unless record and caller carry the same *non-empty* tenant.

    A blank tenant is not a wildcard on either side. Rows that predate tenant
    scoping store NULL and read back as ``""``, and a caller that presents no
    tenant also normalizes to ``""``; deciding scope on equality alone lets an
    unscoped caller read and modify every unscoped legacy row. Requiring both
    sides to be non-empty keeps those rows unreachable until they are migrated
    into a real tenant.
    """
    record = str(record_tenant or "").strip()
    request = str(request_tenant or "").strip()
    if not record or not request or record != request:
        raise PermissionError("TENANT_SCOPE_DENIED")


def _nullable_tenant_id(tenant_id: str | None) -> str | None:
    """Bind a blank tenant id as SQL NULL rather than the empty string.

    ``AddressLocation.tenant_id`` defaults to ``""`` for records that predate
    tenant scoping. SQLite stores that happily, but PostgreSQL's
    ``tenant_id UUID`` column rejects ``''`` with InvalidTextRepresentation.
    NULL is the accurate representation of "no tenant" on both backends, and
    ``_row_to_address`` already reads NULL back as ``""``.
    """
    normalized = str(tenant_id or "").strip()
    return normalized or None


def _append_in_filter(
    clauses: list[str],
    params: list[Any],
    column: str,
    values: tuple[str, ...] | list[str],
) -> None:
    normalized = tuple(str(value).strip() for value in values if str(value).strip())
    if not normalized:
        return
    clauses.append(f"{column} IN ({', '.join('?' for _ in normalized)})")
    params.extend(normalized)


class DurableSiteScoreRepository:
    """Durable mirror of ``InMemorySiteScoreRepository``."""

    _C = "sitescore.reports"
    _PREDICTION_RUNS = "sitescore.prediction_runs"
    _PREDICTIONS = "sitescore.predictions"
    _SITESCORE_RUNS = "sitescore.sitescore_runs"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @property
    def engine(self) -> Any:
        return self._store.engine

    @property
    def tenant_id(self) -> str:
        return getattr(self._store, "tenant_id", "")

    @contextmanager
    def report_guard(self, candidate_site_id: str) -> Iterator[None]:
        """Serialize report version allocation for this exact tenant/candidate."""
        if not isinstance(candidate_site_id, str) or not candidate_site_id.strip():
            raise ValueError("candidate_site_id is required for a report guard")
        engine = self.engine
        with engine.lock, engine.transaction():
            if getattr(engine, "dialect", None) == "postgresql":
                key = "sitescore.reports:" + json.dumps(
                    [self.tenant_id, candidate_site_id], separators=(",", ":")
                )
                engine.query_one(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                    (key,),
                )
            yield

    def save_report(self, report: SiteScoreReport) -> SiteScoreReport:
        with self.report_guard(report.candidate_site_id):
            version = self._store.count_in_group(self._C, report.candidate_site_id) + 1
            versioned = report.with_version(
                report_version=version,
                report_id=f"sitescore-report-{uuid4()}",
            )
            self._store.append_version(
                self._C,
                versioned.report_id,
                versioned,
                group_key=versioned.candidate_site_id,
            )
            return versioned


    def latest(self, candidate_site_id: str) -> SiteScoreReport | None:
        return self._store.latest_in_group(self._C, candidate_site_id)

    def history(self, candidate_site_id: str) -> list[SiteScoreReport]:
        return self._store.list_by_group(self._C, candidate_site_id)

    def get_report(self, report_id: str) -> SiteScoreReport | None:
        return self._store.get(self._C, report_id)

    def list_latest(self) -> list[SiteScoreReport]:
        return self._store.latest_per_group(self._C)

    def save_prediction_run(self, run: PredictionRun) -> PredictionRun:
        self._store.put(self._PREDICTION_RUNS, run.prediction_run_id, run)
        return run

    def get_prediction_run(self, prediction_run_id: str) -> PredictionRun | None:
        return self._store.get(self._PREDICTION_RUNS, prediction_run_id)

    def save_prediction(self, prediction: Prediction) -> Prediction:
        self._store.append_version(
            self._PREDICTIONS,
            f"prediction-{uuid4()}",
            prediction,
            group_key=prediction.prediction_run_id,
        )
        return prediction

    def get_predictions(self, prediction_run_id: str) -> list[Prediction]:
        return self._store.list_by_group(self._PREDICTIONS, prediction_run_id)

    def save_sitescore_run(self, run: SiteScoreRun) -> SiteScoreRun:
        self._store.put(self._SITESCORE_RUNS, run.sitescore_run_id, run)
        return run

    def get_sitescore_run(self, sitescore_run_id: str) -> SiteScoreRun | None:
        return self._store.get(self._SITESCORE_RUNS, sitescore_run_id)


def _locked_avm_case_read(method):
    """Legacy disposition may write; acquire its owner before the first read."""
    method_signature = signature(method)

    @wraps(method)
    def invoke(self, *args, **kwargs):
        arguments = method_signature.bind(self, *args, **kwargs).arguments
        with self.case_transaction(arguments["case_id"]):
            return method(self, *args, **kwargs)

    return invoke


class DurableAVMRepository:
    """Durable mirror of ``InMemoryAVMRepository``."""

    _CASES = "avm.cases"
    _MARGINS = "avm.margins"
    _REPORTS = "avm.reports"
    _DATAROOMS = "avm.datarooms"
    _DEAL_OUTCOMES = "avm.deal_outcomes"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @contextmanager
    def case_transaction(self, case_id: str | None):
        """Lock before the native service first reads a mutable case.

        All native finance, valuation and DataRoom writers enter the same row
        lock. A caller waiting for another engine cannot retain an old case.
        """
        engine = self._store.engine
        with engine.transaction():
            if getattr(engine, "dialect", None) == "postgresql":
                tenant_id = getattr(self._store, "tenant_id", None)
                if tenant_id:
                    engine.query_one(
                        "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                        (f"avm-case-owner:{tenant_id}",),
                    )
                collection = (self._store._collection(self._CASES)
                              if hasattr(self._store, "_collection") else self._CASES)
                if case_id is not None:
                    engine.query_one(
                        "SELECT doc_id FROM durable_documents "
                        "WHERE collection = ? AND doc_id = ? FOR UPDATE",
                        (collection, case_id),
                    )
            elif not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def _migrate_legacy_case(self, case: ValuationCase | None) -> ValuationCase | None:
        """Stamp a durable status on cases stored before the field existed.

        Only a payload that predates ``quality_score_status`` is opaque; a case
        written by the current code carries an explicit status, and a freshly
        built input that simply omitted it is a measured input, not a legacy
        one.  Rewriting the latter would apply the legacy discount to current
        valuations.
        """

        if case is None:
            return None
        inp = case.valuation_input
        if getattr(inp, "is_pre_status_payload", False):
            legacy_status = inp.effective_quality_score_status
            feature_version = (
                inp.__dict__.get("feature_version", AVM_FEATURE_VERSION_V1)
                if hasattr(inp, "__dict__")
                else AVM_FEATURE_VERSION_V1
            )
            new_input = ValuationInput(
                store_id=inp.store_id,
                gm_ttm=inp.gm_ttm,
                forecast_gm_next_12m=inp.forecast_gm_next_12m,
                asset_book_value=inp.asset_book_value,
                equipment_fair_value=inp.equipment_fair_value,
                lease_liability=getattr(inp, "lease_liability", 0.0),
                working_capital=getattr(inp, "working_capital", 0.0),
                comparable_multiples=getattr(inp, "comparable_multiples", ()),
                liquidity_discount=getattr(inp, "liquidity_discount", 0.1),
                quality_score=getattr(inp, "quality_score", None),
                quality_score_status=legacy_status,
                source_snapshot_ids=getattr(inp, "source_snapshot_ids", ()),
                prediction_origin_time=getattr(inp, "prediction_origin_time", datetime.now(UTC)),
                equipment_depreciation_basis=getattr(inp, "equipment_depreciation_basis", None),
                equipment_original_cost=getattr(inp, "equipment_original_cost", None),
                asset_book_value_includes_equipment=getattr(
                    inp, "asset_book_value_includes_equipment", None
                ),
                useful_life_months=getattr(inp, "useful_life_months", None),
                residual_value_ratio=getattr(inp, "residual_value_ratio", None),
                depreciation_method=getattr(inp, "depreciation_method", None),
                depreciation_effective_date=getattr(inp, "depreciation_effective_date", None),
                asset_in_service_date=getattr(inp, "asset_in_service_date", None),
                feature_version=feature_version,
            )
            migrated = ValuationCase(
                case_id=case.case_id,
                store_id=case.store_id,
                status=case.status,
                valuation_input=new_input,
                created_by=case.created_by,
                created_at=case.created_at,
                status_history=case.status_history,
            )
            # Persist the marker so every later reader, including report and
            # data-room readers, observes the same legacy disposition.
            self._store.put(self._CASES, migrated.case_id, migrated)
            return migrated
        return case

    def _case_has_legacy_quality(self, case_id: str) -> bool:
        case = self.get_case(case_id)
        return bool(
            case is not None
            and case.valuation_input.effective_quality_score_status
            == LEGACY_UNKNOWN_QUALITY_STATUS
        )

    def _dispose_legacy_report(self, report: ValuationReport) -> ValuationReport:
        report = rehydrate_legacy_report(report)
        if not (
            self._case_has_legacy_quality(report.case_id)
            or report.is_legacy_quality_unknown
        ):
            return report
        disposed = report.with_legacy_quality_disposition()
        if disposed != report:
            self._store.put(
                self._REPORTS,
                report.report_id,
                disposed,
                group_key=report.case_id,
                seq=getattr(report, "valuation_version", 1),
            )
        return disposed

    def _dispose_legacy_dataroom(self, dataroom: DataRoom) -> DataRoom:
        rehydrated_card = rehydrate_legacy_valuation_card(dataroom.valuation_card)
        if rehydrated_card != dataroom.valuation_card:
            dataroom = DataRoom(
                **{**dataroom.__dict__, "valuation_card": rehydrated_card}
            )
        if not (
            self._case_has_legacy_quality(dataroom.case_id)
            or dataroom.is_legacy_quality_unknown
        ):
            return dataroom
        disposed = dataroom.with_legacy_quality_disposition()
        if disposed != dataroom:
            self._store.put(self._DATAROOMS, dataroom.case_id, disposed)
        return disposed

    def save_case(self, case: ValuationCase) -> ValuationCase:
        self._store.put(self._CASES, case.case_id, case)
        return case

    @_locked_avm_case_read
    def get_case(self, case_id: str) -> ValuationCase | None:
        return self._migrate_legacy_case(self._store.get(self._CASES, case_id))

    def list_cases(self) -> list[ValuationCase]:
        return [
            c
            for item in self._store.list_all(self._CASES)
            if (c := self.get_case(item.case_id)) is not None
        ]

    def save_margin(self, margin: NormalizedMargin) -> NormalizedMargin:
        self._store.put(self._MARGINS, margin.case_id, margin)
        return margin

    def get_margin(self, case_id: str) -> NormalizedMargin | None:
        return self._store.get(self._MARGINS, case_id)

    def save_report(self, report: ValuationReport) -> ValuationReport:
        version = self._store.count_in_group(self._REPORTS, report.case_id) + 1
        versioned = report.with_version(
            valuation_version=version,
            report_id=f"avm-report-{uuid4()}",
        )
        self._store.append_version(
            self._REPORTS,
            versioned.report_id,
            versioned,
            group_key=versioned.case_id,
        )
        return versioned

    def replace_latest_report(self, report: ValuationReport) -> ValuationReport:
        if self._store.count_in_group(self._REPORTS, report.case_id) == 0:
            self._store.put(
                self._REPORTS, report.report_id, report, group_key=report.case_id, seq=1
            )
        else:
            self._store.replace_latest_in_group(self._REPORTS, report, group_key=report.case_id)
        return report

    @_locked_avm_case_read
    def latest_report(self, case_id: str) -> ValuationReport | None:
        report = self._store.latest_in_group(self._REPORTS, case_id)
        return None if report is None else self._dispose_legacy_report(report)

    @_locked_avm_case_read
    def report_history(self, case_id: str) -> list[ValuationReport]:
        return [
            self._dispose_legacy_report(report)
            for report in self._store.list_by_group(self._REPORTS, case_id)
        ]

    def save_dataroom(self, dataroom: DataRoom) -> DataRoom:
        self._store.put(self._DATAROOMS, dataroom.case_id, dataroom)
        return dataroom

    @_locked_avm_case_read
    def get_dataroom(self, case_id: str) -> DataRoom | None:
        dataroom = self._store.get(self._DATAROOMS, case_id)
        return None if dataroom is None else self._dispose_legacy_dataroom(dataroom)

    def save_deal_outcome(self, outcome: DealOutcome) -> DealOutcome:
        self._store.put(
            self._DEAL_OUTCOMES,
            outcome.outcome_id,
            outcome,
            group_key=outcome.valuation_id,
        )
        return outcome

    def get_deal_outcome(self, outcome_id: str) -> DealOutcome | None:
        return self._store.get(self._DEAL_OUTCOMES, outcome_id)

    def get_deal_outcomes_for_valuation(self, valuation_id: str) -> list[DealOutcome]:
        return self._store.list_by_group(self._DEAL_OUTCOMES, valuation_id)

    def list_deal_outcomes(self) -> list[DealOutcome]:
        return self._store.list_all(self._DEAL_OUTCOMES)


class DurableForecastOpsRepository:
    """Durable mirror of ``InMemoryForecastOpsRepository``."""

    _SERIES = "forecastops.series"
    _FORECASTS = "forecastops.forecasts"
    _ALERTS = "forecastops.alerts"
    _HANDOFFS = "forecastops.handoffs"
    _PREDICTION_RUNS = "forecastops.prediction_runs"
    _PREDICTIONS = "forecastops.predictions"
    _CANONICAL_FORECASTS = "forecastops.canonical_forecasts"
    _FEEDBACK = "forecastops.feedback"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @staticmethod
    def _collection(base: str, tenant_id: str) -> str:
        normalized = str(tenant_id or "").strip()
        if not normalized:
            raise ValueError("tenant_id is required for ForecastOps persistence")
        return f"{base}:{normalized}"

    def save_series(self, series: ForecastSeries) -> ForecastSeries:
        self._store.put(self._collection(self._SERIES, series.tenant_id), series.store_id, series)
        return series

    def list_series(self, tenant_id: str) -> list[ForecastSeries]:
        return self._store.list_all(self._collection(self._SERIES, tenant_id))

    def get_series(self, tenant_id: str, store_id: str) -> ForecastSeries | None:
        return self._store.get(self._collection(self._SERIES, tenant_id), store_id)

    def save_forecast(self, forecast: ForecastOutput) -> ForecastOutput:
        collection = self._collection(self._FORECASTS, forecast.tenant_id)
        with self._store.engine.lock:
            existing = self._store.get(collection, forecast.forecast_output_id)
            if existing is not None:
                return existing
            if str(getattr(self._store.engine, "dialect", "")).lower() == "postgresql":
                self._store.engine.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                    (f"{collection}:{forecast.store_id}",),
                )
            # The store lock above serializes both counters. ``seq`` stays the
            # store's storage sequence (unique per group); the forecast version
            # counts per store and dimension, so another dimension's output in
            # the same batch is not a newer version of this one.
            stored = self._store.list_by_group(collection, forecast.store_id)
            versioned = forecast.with_version(
                forecast_version=sum(
                    1 for item in stored if item.target_metric == forecast.target_metric
                ) + 1,
                forecast_output_id=forecast.forecast_output_id,
            )
            self._store.put(
                collection,
                versioned.forecast_output_id,
                versioned,
                group_key=versioned.store_id,
                seq=len(stored) + 1,
            )
            return versioned

    def latest_forecasts(self, tenant_id: str) -> list[ForecastOutput]:
        """Latest output of each store and dimension, in first-insertion order."""
        return latest_forecast_per_store_dimension(
            self._store.list_all(self._collection(self._FORECASTS, tenant_id))
        )

    def history(self, tenant_id: str, store_id: str) -> list[ForecastOutput]:
        return self._store.list_by_group(self._collection(self._FORECASTS, tenant_id), store_id)

    def save_alert(self, alert: Alert) -> Alert:
        self._store.put(
            self._collection(self._ALERTS, alert.tenant_id),
            alert.alert_id,
            alert,
            group_key=alert.store_id,
        )
        return alert

    def list_alerts(self, tenant_id: str) -> list[Alert]:
        return self._store.list_all(self._collection(self._ALERTS, tenant_id))

    def list_alerts_by_store(self, tenant_id: str, store_id: str) -> list[Alert]:
        return self._store.list_by_group(self._collection(self._ALERTS, tenant_id), store_id)

    def get_alert(self, tenant_id: str, alert_id: str) -> Alert | None:
        return self._store.get(self._collection(self._ALERTS, tenant_id), alert_id)

    def save_handoff(self, handoff: InterventionHandoff) -> InterventionHandoff:
        self._store.put(
            self._collection(self._HANDOFFS, handoff.tenant_id),
            handoff.handoff_id,
            handoff,
        )
        return handoff

    def list_handoffs(self, tenant_id: str) -> list[InterventionHandoff]:
        return self._store.list_all(self._collection(self._HANDOFFS, tenant_id))

    def get_handoff(self, tenant_id: str, handoff_id: str) -> InterventionHandoff | None:
        return self._store.get(self._collection(self._HANDOFFS, tenant_id), handoff_id)

    def save_prediction_run(self, tenant_id: str, run: PredictionRun) -> PredictionRun:
        self._store.put(
            self._collection(self._PREDICTION_RUNS, tenant_id),
            run.prediction_run_id,
            run,
        )
        return run

    def get_prediction_run(self, tenant_id: str, prediction_run_id: str) -> PredictionRun | None:
        return self._store.get(
            self._collection(self._PREDICTION_RUNS, tenant_id),
            prediction_run_id,
        )

    def save_prediction(self, tenant_id: str, prediction: Prediction) -> Prediction:
        collection = self._collection(self._PREDICTIONS, tenant_id)
        existing = self._store.get(collection, prediction.prediction_id)
        if existing is not None:
            return existing
        self._store.put(
            collection,
            prediction.prediction_id,
            prediction,
            group_key=prediction.prediction_run_id,
        )
        return prediction

    def get_predictions(self, tenant_id: str, prediction_run_id: str) -> list[Prediction]:
        return self._store.list_by_group(
            self._collection(self._PREDICTIONS, tenant_id),
            prediction_run_id,
        )

    def save_canonical_forecast(
        self, tenant_id: str, forecast: CanonicalForecastOutput
    ) -> CanonicalForecastOutput:
        self._store.put(
            self._collection(self._CANONICAL_FORECASTS, tenant_id),
            forecast.forecast_output_id,
            forecast,
        )
        return forecast

    def get_canonical_forecast(
        self, tenant_id: str, forecast_output_id: str
    ) -> CanonicalForecastOutput | None:
        return self._store.get(
            self._collection(self._CANONICAL_FORECASTS, tenant_id),
            forecast_output_id,
        )

    def save_feedback(self, feedback: ForecastFeedback) -> ForecastFeedback:
        self._store.put(
            self._collection(self._FEEDBACK, feedback.tenant_id),
            feedback.feedback_id,
            feedback,
            group_key=feedback.store_id,
        )
        return feedback

    def get_feedback(self, tenant_id: str, feedback_id: str) -> ForecastFeedback | None:
        return self._store.get(self._collection(self._FEEDBACK, tenant_id), feedback_id)

    def list_feedbacks(
        self,
        tenant_id: str,
        *,
        store_id: str | None = None,
        feedback_type: str | None = None,
        status: str | None = None,
    ) -> list[ForecastFeedback]:
        collection = self._collection(self._FEEDBACK, tenant_id)
        if store_id is not None:
            items = self._store.list_by_group(collection, store_id)
        else:
            items = self._store.list_all(collection)
        if feedback_type is not None:
            norm_type = feedback_type.strip().lower()
            items = [
                fb
                for fb in items
                if getattr(fb.feedback_type, "value", str(fb.feedback_type)).lower() == norm_type
            ]
        if status is not None:
            norm_status = status.strip().lower()
            items = [
                fb
                for fb in items
                if getattr(fb.status, "value", str(fb.status)).lower() == norm_status
            ]
        return sorted(items, key=lambda fb: fb.created_at)


class DurableAdLiftRepository:
    """Durable mirror of ``InMemoryAdLiftRepository``."""

    _C = "adlift.reports"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @contextmanager
    def source_transaction(self, campaign_id: str) -> Iterator[None]:
        """Fence source saves and native consumers across independent engines.

        Canonical commands acquire campaign authority first, this report lock
        second, and native cases last. Standalone report saves need only this
        lock; version allocation and persistence are one transaction.
        """
        engine = self._store.engine
        with _atomic_write(engine):
            if getattr(engine, "dialect", "") == "postgresql":
                engine.query_one("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                    (f"adlift-report:{campaign_id}",))
            elif not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def save_report(self, report: IncrementalityReport) -> IncrementalityReport:
        with self.source_transaction(report.campaign_id):
            version = self._store.count_in_group(self._C, report.campaign_id) + 1
            versioned = report.with_version(
                report_version=version,
                report_id=f"adlift-report-{uuid4()}",
            )
            self._store.append_version(
                self._C,
                versioned.report_id,
                versioned,
                group_key=versioned.campaign_id,
            )
            return versioned

    def latest_reports(self) -> list[IncrementalityReport]:
        return self._store.latest_per_group(self._C)

    def latest_for_campaign(self, campaign_id: str) -> IncrementalityReport | None:
        return self._store.latest_in_group(self._C, campaign_id)

    def history(self, campaign_id: str) -> list[IncrementalityReport]:
        return self._store.list_by_group(self._C, campaign_id)


# ``operations.interventions`` (PostgreSQL) and ``interventions`` (SQLite) are the
# only relations this repository is allowed to write.  The upsert for each one is
# held here as a fully literal statement keyed by that identifier, so the table
# name is never interpolated into SQL and every bound value stays a parameter.
# An identifier outside this map has no statement and fails closed rather than
# being composed into a query.
_INTERVENTION_UPSERT_SQL: dict[str, str] = {
    "interventions": (
        "INSERT INTO interventions ("
        "  intervention_id, store_id, intervention_type, eligibility_status, "
        "  action_set_json, approved_action_json, start_time, end_time, "
        "  observation_start_time, observation_end_time, status, "
        "  predecessor_id, replacement_id, adjustment_json, "
        "  created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(intervention_id) DO UPDATE SET "
        "  store_id = excluded.store_id, "
        "  intervention_type = excluded.intervention_type, "
        "  eligibility_status = excluded.eligibility_status, "
        "  action_set_json = excluded.action_set_json, "
        "  approved_action_json = excluded.approved_action_json, "
        "  start_time = excluded.start_time, "
        "  end_time = excluded.end_time, "
        "  observation_start_time = excluded.observation_start_time, "
        "  observation_end_time = excluded.observation_end_time, "
        "  status = excluded.status, "
        "  predecessor_id = excluded.predecessor_id, "
        "  replacement_id = excluded.replacement_id, "
        "  adjustment_json = excluded.adjustment_json, "
        "  updated_at = CURRENT_TIMESTAMP "
        "WHERE ("
        "  (excluded.replacement_id IS NULL AND interventions.replacement_id IS NULL) OR "
        "  (excluded.replacement_id IS NOT NULL AND excluded.status = 'stopped' AND interventions.replacement_id IS NULL AND interventions.status IN ('approved', 'executing', 'observing')) OR "
        "  (interventions.replacement_id = excluded.replacement_id AND excluded.status = 'stopped')"
        ")"
    ),
    "operations.interventions": (
        "INSERT INTO operations.interventions ("
        "  intervention_id, store_id, intervention_type, eligibility_status, "
        "  action_set_json, approved_action_json, start_time, end_time, "
        "  observation_start_time, observation_end_time, status, "
        "  predecessor_id, replacement_id, adjustment_json, "
        "  created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(intervention_id) DO UPDATE SET "
        "  store_id = excluded.store_id, "
        "  intervention_type = excluded.intervention_type, "
        "  eligibility_status = excluded.eligibility_status, "
        "  action_set_json = excluded.action_set_json, "
        "  approved_action_json = excluded.approved_action_json, "
        "  start_time = excluded.start_time, "
        "  end_time = excluded.end_time, "
        "  observation_start_time = excluded.observation_start_time, "
        "  observation_end_time = excluded.observation_end_time, "
        "  status = excluded.status, "
        "  predecessor_id = excluded.predecessor_id, "
        "  replacement_id = excluded.replacement_id, "
        "  adjustment_json = excluded.adjustment_json, "
        "  updated_at = CURRENT_TIMESTAMP "
        "WHERE ("
        "  (excluded.replacement_id IS NULL AND operations.interventions.replacement_id IS NULL) OR "
        "  (excluded.replacement_id IS NOT NULL AND excluded.status = 'stopped' AND operations.interventions.replacement_id IS NULL AND operations.interventions.status IN ('approved', 'executing', 'observing')) OR "
        "  (operations.interventions.replacement_id = excluded.replacement_id AND excluded.status = 'stopped')"
        ")"
    ),
}


_INTERVENTION_EXISTS_SQL: dict[str, str] = {
    "interventions": "SELECT intervention_id FROM interventions WHERE intervention_id = ?",
    "operations.interventions": "SELECT intervention_id FROM operations.interventions WHERE intervention_id = ?",
}


_INTERVENTION_APPROVAL_PREDICATE_SQL = {
    "interventions": " AND interventions.status = ? AND interventions.store_id = excluded.store_id",
    "operations.interventions": " AND operations.interventions.status = ? AND operations.interventions.store_id = excluded.store_id",
}
_INTERVENTION_APPROVAL_READ_SQL = {
    "interventions": "SELECT store_id, status FROM interventions WHERE intervention_id = ?",
    "operations.interventions": "SELECT store_id, status FROM operations.interventions WHERE intervention_id = ? FOR UPDATE",
}


_INTERVENTION_OWNER_READ_SQL = {
    ("interventions", False): "SELECT store_id FROM interventions WHERE intervention_id = ?",
    ("interventions", True): "SELECT store_id FROM interventions WHERE intervention_id = ?",
    ("operations.interventions", False): "SELECT store_id FROM operations.interventions WHERE intervention_id = ?",
    ("operations.interventions", True): "SELECT store_id FROM operations.interventions WHERE intervention_id = ? FOR UPDATE",
}


# Ownership checks project metadata only; no business pickle is selected here.
_INTERVENTION_GROUP_OWNER_METADATA_SQL = {
    "interventions": (
        "SELECT document.doc_id, document.group_key, native.intervention_id AS canonical_id, native.store_id "
        "FROM durable_documents AS document LEFT JOIN interventions AS native "
        "ON native.intervention_id = document.doc_id "
        "WHERE document.collection = ? AND document.group_key = ? ORDER BY document.ordinal"
    ),
    "operations.interventions": (
        "SELECT document.doc_id, document.group_key, native.intervention_id AS canonical_id, native.store_id "
        "FROM durable_documents AS document LEFT JOIN operations.interventions AS native "
        "ON (document.doc_id = CAST(native.intervention_id AS TEXT) "
        "OR document.doc_id = 'intervention-' || CAST(native.intervention_id AS TEXT)) "
        "WHERE document.collection = ? AND document.group_key = ? ORDER BY document.ordinal"
    ),
}
_INTERVENTION_STORE_DOCUMENT_METADATA_SQL = {
    "interventions": (
        "SELECT document.doc_id, document.group_key, native.intervention_id AS canonical_id, native.store_id "
        "FROM interventions AS native LEFT JOIN durable_documents AS document "
        "ON document.doc_id = native.intervention_id AND document.collection = ? "
        "WHERE native.store_id = ? ORDER BY document.ordinal"
    ),
    "operations.interventions": (
        "SELECT document.doc_id, document.group_key, native.intervention_id AS canonical_id, native.store_id "
        "FROM operations.interventions AS native LEFT JOIN durable_documents AS document "
        "ON (document.doc_id = CAST(native.intervention_id AS TEXT) "
        "OR document.doc_id = 'intervention-' || CAST(native.intervention_id AS TEXT)) "
        "AND document.collection = ? WHERE native.store_id = ? ORDER BY document.ordinal"
    ),
}

# A related payload is selected only through its current relational owner and
# document index together. A metadata preflight must never be followed by a raw
# group query that could decode a newly rotated, unauthorized record.
_INTERVENTION_SCOPED_PAYLOAD_SQL = {
    "interventions": (
        "SELECT document.doc_id, document.group_key, native.intervention_id AS canonical_id, native.store_id, document.data "
        "FROM durable_documents AS document JOIN interventions AS native "
        "ON native.intervention_id = document.doc_id "
        "WHERE document.collection = ? AND document.doc_id = ? "
        "AND document.group_key = ? AND native.store_id = ?"
    ),
    "operations.interventions": (
        "SELECT document.doc_id, document.group_key, native.intervention_id AS canonical_id, native.store_id, document.data "
        "FROM durable_documents AS document JOIN operations.interventions AS native "
        "ON (document.doc_id = CAST(native.intervention_id AS TEXT) "
        "OR document.doc_id = 'intervention-' || CAST(native.intervention_id AS TEXT)) "
        "WHERE document.collection = ? AND document.doc_id = ? "
        "AND document.group_key = ? AND native.store_id = ?"
    ),
}


def _to_uuid_if_prefixed(val: str | None) -> str | None:
    if val is None:
        return None
    cleaned = val.removeprefix("intervention-")
    try:
        return str(UUID(cleaned))
    except (ValueError, AttributeError):
        return val


@contextmanager
def _atomic_write(engine: Any) -> Iterator[None]:
    """Run a group of statements as one all-or-nothing unit.

    ``engine.lock`` is a real transaction on PostgreSQL (``_TransactionalLock``
    opens one on entry) but plain serialization on SQLite, where every
    ``execute`` commits on its own -- the same code, different durability.
    Entering ``engine.transaction()`` as well closes that gap: it is a no-op
    re-entry on PostgreSQL and the actual transaction on SQLite, so on both
    engines a statement that raises part-way through leaves nothing behind.
    """
    with ExitStack() as stack:
        lock = getattr(engine, "lock", None)
        if lock is not None:
            stack.enter_context(lock)
        begin = getattr(engine, "transaction", None)
        if callable(begin):
            stack.enter_context(begin())
        yield


class DurableInterventionRepository:
    """Durable mirror of ``InMemoryInterventionRepository`` with migration-backed relational persistence."""

    _C = "intervention.interventions"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store
        self._backfill_relational_if_needed()

    @property
    def table(self) -> str:
        if str(getattr(self._store.engine, "dialect", "")).lower() == "postgresql":
            return "operations.interventions"
        return "interventions"

    def _backfill_relational_if_needed(self) -> None:
        engine = self._store.engine
        table = self.table
        is_pg = str(getattr(engine, "dialect", "")).lower() == "postgresql"
        if is_pg:
            row = engine.query_one("SELECT to_regclass(?) AS regclass", (table,))
            if not row or not row.get("regclass"):
                return
        else:
            row = engine.query_one(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            )
            if not row:
                return

        exists_statement = _INTERVENTION_EXISTS_SQL.get(table)
        if not exists_statement:
            return

        docs = self._store.list_all(self._C)
        if not docs:
            return

        with _atomic_write(engine):
            for doc in docs:
                if isinstance(doc, Intervention):
                    lookup_id = _to_uuid_if_prefixed(doc.intervention_id) if is_pg else doc.intervention_id
                    existing = engine.query_one(exists_statement, (lookup_id,))
                    if not existing:
                        self._sync_sql(doc)

    def _sync_sql(self, intervention: Intervention, *, expected_status: InterventionStatus | None = None) -> None:
        engine = self._store.engine
        table = self.table
        statement = _INTERVENTION_UPSERT_SQL.get(table)
        if statement is None:
            raise RuntimeError(
                f"intervention relational persistence has no statement for table {table!r}"
            )

        is_pg = str(getattr(engine, "dialect", "")).lower() == "postgresql"
        if is_pg:
            row = engine.query_one("SELECT to_regclass(?) AS regclass", (table,))
            if not row or not row.get("regclass"):
                raise RuntimeError(
                    f"intervention relational persistence schema is missing table {table!r}"
                )
        else:
            row = engine.query_one(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            )
            if not row:
                raise RuntimeError(
                    f"intervention relational persistence schema is missing table {table!r}"
                )

        eligibility_status = (
            "eligible"
            if intervention.eligibility and intervention.eligibility.eligible
            else ("ineligible" if intervention.eligibility else "eligible")
        )
        action_set_json = json.dumps(intervention.action_spec or {})
        approved_action_json = json.dumps(
            intervention.approval.to_dict() if intervention.approval else {}
        )
        adjustment_json = (
            json.dumps(intervention.adjustment.to_dict())
            if intervention.adjustment
            else None
        )
        obs_start = (
            intervention.observation_window.opened_at.isoformat()
            if intervention.observation_window
            else intervention.planned_start.isoformat()
        )
        obs_end = (
            intervention.observation_window.maturity_time.isoformat()
            if intervention.observation_window
            else intervention.effective_window_end().isoformat()
        )

        iid = _to_uuid_if_prefixed(intervention.intervention_id) if is_pg else intervention.intervention_id
        pred_id = _to_uuid_if_prefixed(intervention.predecessor_id) if is_pg else intervention.predecessor_id
        repl_id = _to_uuid_if_prefixed(intervention.replacement_id) if is_pg else intervention.replacement_id

        params = (
            iid,
            intervention.store_id,
            intervention.kind.value if hasattr(intervention.kind, "value") else str(intervention.kind),
            eligibility_status,
            action_set_json,
            approved_action_json,
            intervention.planned_start.isoformat(),
            intervention.planned_end.isoformat(),
            obs_start,
            obs_end,
            intervention.status.value.lower() if hasattr(intervention.status, "value") else str(intervention.status).lower(),
            pred_id,
            repl_id,
            adjustment_json,
            intervention.created_at.isoformat() if hasattr(intervention, "created_at") else datetime.now(UTC).isoformat(),
        )
        if expected_status is not None:
            statement += _INTERVENTION_APPROVAL_PREDICATE_SQL[table]
            params += (expected_status.value.lower(),)
        cursor = engine.execute(statement, params)
        if cursor.rowcount == 0:
            # SQLite / PG earlier guard read does not reserve the writer lock.
            # Check the lineage and active status in the actual UPSERT, before writing
            # the document mirror; the enclosing transaction rolls back.
            raise InterventionError(
                f"stale update: intervention {intervention.intervention_id} was already stopped and replaced or changed status"
            )

    def save(self, intervention: Intervention) -> Intervention:
        engine = self._store.engine
        is_pg = str(getattr(engine, "dialect", "")).lower() == "postgresql"
        with _atomic_write(engine):
            if is_pg:
                engine.query_one(
                    "SELECT doc_id FROM durable_documents WHERE collection = ? AND doc_id = ? FOR UPDATE",
                    (self._C, intervention.intervention_id),
                )
                row = engine.query_one(
                    "SELECT intervention_id, status, replacement_id FROM operations.interventions WHERE intervention_id = ? FOR UPDATE",
                    (_to_uuid_if_prefixed(intervention.intervention_id),),
                )
                if row and row.get("replacement_id"):
                    existing_repl = str(row.get("replacement_id"))
                    incoming_repl = _to_uuid_if_prefixed(intervention.replacement_id)
                    if incoming_repl != existing_repl or intervention.status != InterventionStatus.STOPPED:
                        raise InterventionError(
                            f"stale update: intervention {intervention.intervention_id} is already stopped and replaced by {existing_repl}"
                        )
                doc = self._store.get(self._C, intervention.intervention_id)
                if doc is not None:
                    if intervention.replacement_id is not None and intervention.status == InterventionStatus.STOPPED:
                        if doc.status not in ACTIVE_INTERVENTION_STATUSES:
                            raise InterventionError(
                                f"stale update: intervention {intervention.intervention_id} status is {doc.status.value}, cannot adjust"
                            )
                        if doc.version >= intervention.version:
                            raise InterventionError(
                                f"stale update: intervention {intervention.intervention_id} was modified concurrently (current version {doc.version}, saving version {intervention.version})"
                            )
                    elif doc.version > intervention.version:
                        raise InterventionError(
                            f"stale update: intervention {intervention.intervention_id} was modified concurrently (current version {doc.version}, saving version {intervention.version})"
                        )
            else:
                existing_repl = None
                try:
                    row = engine.query_one(
                        "SELECT intervention_id, status, replacement_id FROM interventions WHERE intervention_id = ?",
                        (intervention.intervention_id,),
                    )
                    if row and row.get("replacement_id"):
                        existing_repl = str(row.get("replacement_id"))
                except Exception:
                    pass
                doc = self._store.get(self._C, intervention.intervention_id)
                if not existing_repl and doc is not None and getattr(doc, "replacement_id", None):
                    existing_repl = str(doc.replacement_id)
                if existing_repl:
                    if intervention.replacement_id != existing_repl or intervention.status != InterventionStatus.STOPPED:
                        raise InterventionError(
                            f"stale update: intervention {intervention.intervention_id} is already stopped and replaced by {existing_repl}"
                        )
                if doc is not None:
                    if intervention.replacement_id is not None and intervention.status == InterventionStatus.STOPPED:
                        if doc.status not in ACTIVE_INTERVENTION_STATUSES:
                            raise InterventionError(
                                f"stale update: intervention {intervention.intervention_id} status is {doc.status.value}, cannot adjust"
                            )
                        if doc.version >= intervention.version:
                            raise InterventionError(
                                f"stale update: intervention {intervention.intervention_id} was modified concurrently (current version {doc.version}, saving version {intervention.version})"
                            )
                    elif doc.version > intervention.version:
                        raise InterventionError(
                            f"stale update: intervention {intervention.intervention_id} was modified concurrently (current version {doc.version}, saving version {intervention.version})"
                        )
            self._sync_sql(intervention)
            # Relational persistence is the production contract.  Write the
            # document mirror only after it succeeds so a migration/driver/FK
            # failure cannot leave a seemingly durable but unindexed aggregate.
            self._store.put(
                self._C,
                intervention.intervention_id,
                intervention,
                group_key=intervention.store_id,
            )
        return intervention

    def save_expected(
        self, intervention: Intervention, *, expected_version: int, expected_status: InterventionStatus
    ) -> Intervention:
        """CAS the exact locked approval snapshot and relational mirror together."""
        if type(expected_version) is not int or expected_version < 1:
            raise InterventionError("stale update: expected version must be a positive integer")
        with self.command_atomic():
            current = self.get(intervention.intervention_id, for_update=True)
            if current is not None:
                require_positive_intervention_version(current.version)
            require_positive_intervention_version(intervention.version)
            if (current is None or current.version != expected_version
                    or current.status != expected_status
                    or intervention.version != expected_version + 1
                    or intervention.store_id != current.store_id
                    or intervention.created_by != current.created_by):
                raise InterventionError("stale update: approval snapshot changed")
            lookup_id = (_to_uuid_if_prefixed(intervention.intervention_id)
                if self.table == "operations.interventions" else intervention.intervention_id)
            mirror = self._store.engine.query_one(_INTERVENTION_APPROVAL_READ_SQL[self.table], (lookup_id,))
            if (mirror is None or mirror["status"] != expected_status.value.lower()
                    or mirror["store_id"] != current.store_id):
                raise InterventionError("stale update: canonical approval status or store changed")
            if not self._store.replace_version(
                self._C, intervention.intervention_id, intervention, expected_version=expected_version
            ):
                raise InterventionError("stale update: approval compare-and-save lost")
            self._sync_sql(intervention, expected_status=expected_status)
        return intervention

    def lifecycle_snapshot(self, intervention_id: str, *, store_id: str) -> tuple[Intervention, bytes]:
        """Metadata-first locked read retaining the exact document CAS bytes."""
        if self.store_id_for_scope(intervention_id, for_update=True) != store_id:
            raise InterventionError("stale update: lifecycle canonical owner changed")
        current = self.get(intervention_id, for_update=True)
        if (not isinstance(current, Intervention) or current.intervention_id != intervention_id
                or current.store_id != store_id):
            raise InterventionError("stale update: lifecycle decoded owner changed")
        require_positive_intervention_version(current.version)
        row = self._store.engine.query_one(
            "SELECT data, group_key FROM durable_documents WHERE collection = ? AND doc_id = ?",
            (self._C, intervention_id))
        if row is None or row["group_key"] != store_id:
            raise InterventionError("stale update: lifecycle document owner changed")
        return current, bytes(row["data"])

    def save_transition(self, intervention: Intervention, *, transition) -> Intervention:
        from modules.intervention.application.lifecycle_command_contract import (
            validate_native_transition,
        )
        from shared.api.idempotency import request_fingerprint
        engine = self._store.engine
        if transition.engine is not engine:
            raise InterventionError("stale update: lifecycle engine changed")
        with self.command_atomic():
            current, raw = self.lifecycle_snapshot(intervention.intervention_id, store_id=transition.original.store_id)
            if raw != transition.raw or request_fingerprint(current.to_dict()) != request_fingerprint(transition.original.to_dict()):
                raise InterventionError("stale update: lifecycle raw snapshot changed")
            validate_native_transition(transition.original, intervention, command=transition.command,
                actor=transition.actor_subject_id, correlation_id=transition.correlation_id)
            lookup_id = _to_uuid_if_prefixed(intervention.intervention_id) if self.table == "operations.interventions" else intervention.intervention_id
            mirror = engine.query_one(_INTERVENTION_APPROVAL_READ_SQL[self.table], (lookup_id,))
            if mirror is None or mirror["status"] != current.status.value.lower() or mirror["store_id"] != current.store_id:
                raise InterventionError("stale update: lifecycle relational snapshot changed")
            cursor = engine.execute(
                "UPDATE durable_documents SET data = ? WHERE collection = ? AND doc_id = ? AND group_key = ? AND data = ?",
                (pickle.dumps(intervention, protocol=pickle.HIGHEST_PROTOCOL), self._C,
                 intervention.intervention_id, current.store_id, transition.raw))
            if cursor.rowcount != 1:
                raise InterventionError("stale update: lifecycle compare-and-save lost")
            self._sync_sql(intervention, expected_status=current.status)
        return intervention

    def create_if_absent(self, intervention: Intervention) -> Intervention:
        with self.command_atomic():
            # A orphan relational row also blocks a new linked creation.
            if self.store_id_for_scope(intervention.intervention_id, for_update=True) is not None:
                raise InterventionError("stale update: linked canonical intervention already exists")
            if not self._store.put_if_absent(self._C, intervention.intervention_id, intervention,
                                            group_key=intervention.store_id):
                raise InterventionError("stale update: linked intervention already exists")
            self._sync_sql(intervention)
        return intervention

    def lifecycle_cohort_preflight(self, store_id: str) -> tuple[str, ...]:
        from modules.intervention.application.lifecycle_command_contract import COHORT_LIMIT
        ids = self.list_scope_ids_by_store(store_id)
        if len(ids) > COHORT_LIMIT:
            raise InterventionOwnerIntegrityError("canonical intervention cohort exceeds finite bound")
        return ids

    def lifecycle_cohort(self, store_id: str, *, exclude_id: str) -> str:
        """Bounded full peer snapshots, with integrity checked before stale proof."""
        from shared.api.idempotency import request_fingerprint
        ids = self.lifecycle_cohort_preflight(store_id)
        snapshots = []
        for iid in sorted(ids):
            item = self._read_scoped_aggregate(iid, store_id)
            if iid != exclude_id:
                snapshots.append(item.to_dict())
        return request_fingerprint(snapshots)

    def save_conflict_proof(self, intervention: Intervention, *, tenant_id: str, cohort_sha256: str) -> None:
        from shared.api.idempotency import request_fingerprint
        self._store.put("intervention.lifecycle_conflict_proofs.v1", intervention.intervention_id,
            dict(tenant_id=tenant_id, store_id=intervention.store_id, version=intervention.version,
                 snapshot_sha256=request_fingerprint(intervention.to_dict()), cohort_sha256=cohort_sha256),
            group_key=intervention.store_id)

    def require_conflict_proof(self, intervention: Intervention, *, tenant_id: str, cohort_sha256: str) -> None:
        from shared.api.idempotency import request_fingerprint
        expected = dict(tenant_id=tenant_id, store_id=intervention.store_id, version=intervention.version,
            snapshot_sha256=request_fingerprint(intervention.to_dict()), cohort_sha256=cohort_sha256)
        if self._store.get("intervention.lifecycle_conflict_proofs.v1", intervention.intervention_id) != expected:
            raise InterventionError("stale update: conflict cohort changed; run conflict-check again")

    @contextmanager
    def atomic(self) -> Iterator[None]:
        """Commit every ``save`` made inside the block together, or none.

        An adjustment is two writes -- stop the original, open the
        replacement -- that are only meaningful as a pair, so the caller needs
        a way to say "both or neither" without knowing which engine is behind
        the store.
        """
        with _atomic_write(self._store.engine):
            yield

    @contextmanager
    def command_atomic(self) -> Iterator[None]:
        """Reserve the owned SQLite writer before strict command read/CAS."""
        engine = self._store.engine
        with _atomic_write(engine):
            if str(getattr(engine, "dialect", "")).lower() != "postgresql" and not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def store_id_for_scope(self, intervention_id: str, *, for_update: bool = False) -> str | None:
        """Resolve canonical owner metadata before reading the business aggregate."""
        engine = self._store.engine
        lookup_id = intervention_id
        if self.table == "operations.interventions":
            try:
                lookup_id = str(UUID(_to_uuid_if_prefixed(intervention_id)))
            except (ValueError, TypeError, AttributeError):
                return None
        if for_update and self.table == "operations.interventions":
            # Keep the repository's document-then-relational lock order; this
            # reads only the document id, never an unauthorized data payload.
            engine.query_one(
                "SELECT doc_id FROM durable_documents WHERE collection = ? AND doc_id = ? FOR UPDATE",
                (self._C, intervention_id),
            )
        row = engine.query_one(_INTERVENTION_OWNER_READ_SQL[(self.table, for_update)], (lookup_id,))
        return str(row["store_id"]) if row is not None else None

    def list_scope_ids_by_store(self, store_id: str) -> tuple[str, ...]:
        """Reconcile both index directions before any business aggregate read."""
        engine = self._store.engine
        group_rows = engine.query(_INTERVENTION_GROUP_OWNER_METADATA_SQL[self.table], (self._C, store_id))
        owner_rows = engine.query(_INTERVENTION_STORE_DOCUMENT_METADATA_SQL[self.table], (self._C, store_id))
        for row in [*group_rows, *owner_rows]:
            if (type(row["doc_id"]) is not str or not row["doc_id"]
                    or type(row["canonical_id"]) is not str or not row["canonical_id"]
                    or row["store_id"] != store_id or row["group_key"] != store_id):
                raise InterventionOwnerIntegrityError("canonical intervention owner/index conflict")
        group_ids = {row["doc_id"] for row in group_rows}
        owner_ids = {row["doc_id"] for row in owner_rows}
        canonical_ids = {row["canonical_id"] for row in owner_rows}
        if (group_ids != owner_ids or len(group_ids) != len(group_rows)
                or len(owner_ids) != len(owner_rows) or len(canonical_ids) != len(owner_rows)):
            raise InterventionOwnerIntegrityError("canonical intervention owner/index conflict")
        return tuple(row["doc_id"] for row in owner_rows)

    def get(self, intervention_id: str, *, for_update: bool = False) -> Intervention | None:
        if for_update:
            engine = self._store.engine
            is_pg = str(getattr(engine, "dialect", "")).lower() == "postgresql"
            if is_pg:
                row = engine.query_one(
                    "SELECT data FROM durable_documents WHERE collection = ? AND doc_id = ? FOR UPDATE",
                    (self._C, intervention_id),
                )
                if row is not None:
                    engine.query_one(
                        "SELECT intervention_id, status, replacement_id FROM operations.interventions WHERE intervention_id = ? FOR UPDATE",
                        (_to_uuid_if_prefixed(intervention_id),),
                    )
                    return pickle.loads(row["data"])
                return None
        return self._store.get(self._C, intervention_id)

    def get_for_update(self, intervention_id: str) -> Intervention | None:
        return self.get(intervention_id, for_update=True)

    def list_all(self) -> list[Intervention]:
        return self._store.list_all(self._C)

    def list_by_store(self, store_id: str) -> list[Intervention]:
        """Read related cases with canonical ownership before every decode.

        Conflict checks and the native Today producer share this entry point.
        Missing or inconsistent native ownership is a storage failure, never a
        reason to fall back to document grouping or repair records on a read.
        """
        with _atomic_write(self._store.engine):
            scoped_ids = self.list_scope_ids_by_store(store_id)
            return [self._read_scoped_aggregate(iid, store_id) for iid in scoped_ids]

    def _read_scoped_aggregate(self, intervention_id: str, store_id: str) -> Intervention:
        row = self._store.engine.query_one(
            _INTERVENTION_SCOPED_PAYLOAD_SQL[self.table],
            (self._C, intervention_id, store_id, store_id),
        )
        if (row is None or row["doc_id"] != intervention_id
                or row["store_id"] != store_id or row["group_key"] != store_id):
            raise InterventionOwnerIntegrityError("canonical intervention owner/index changed before payload read")
        item = pickle.loads(row["data"])
        if (not isinstance(item, Intervention) or item.intervention_id != intervention_id
                or item.store_id != store_id):
            raise InterventionOwnerIntegrityError("canonical intervention aggregate owner/identity conflict")
        try:
            require_positive_intervention_version(item.version)
        except InterventionError as exc:
            raise InterventionOwnerIntegrityError("canonical intervention aggregate version conflict") from exc
        return item



class DurablePriceOpsRepository:
    """Durable mirror of ``InMemoryPriceOpsRepository``."""

    _PLANS = "priceops.plans"
    _SCENARIOS = "priceops.scenario_simulations"
    _WRITEBACKS = "priceops.decision_writebacks"
    _SIMULATIONS = "priceops.simulations"
    _OPTIMIZATIONS = "priceops.optimizations"
    _APPROVALS = "priceops.approvals"
    _WINDOWS = "priceops.windows"
    _EXECUTIONS = "priceops.executions"
    _ROLLBACKS = "priceops.rollback_plans"
    _HANDOFFS = "priceops.handoffs"
    _LABELS = "priceops.label_entries"
    _EVALUATIONS = "priceops.evaluations"
    _GATES = "priceops.exploration_gates"
    _EXPLORATION_DECISIONS = "priceops.exploration_decisions"
    _ACTIVATION_RECEIPTS = "priceops.activation_receipts"

    def __init__(self, store: SqliteDocumentStore, *, canonical_exploration: Any = None) -> None:
        self._store = store
        self.canonical_exploration = canonical_exploration

    @contextmanager
    def source_transaction(self, plan_id: str) -> Iterator[None]:
        """Fence the original plan/execution/handoff/evaluation before native locks.

        Use the existing PriceOps command identity, including for standalone
        source saves. Nested entries stay in the caller's SQL transaction.
        """
        engine = self._store.engine
        with _atomic_write(engine):
            if getattr(engine, "dialect", "") == "postgresql":
                engine.query_one("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                    (f"priceops-plan:{plan_id}",))
            elif not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def insert_plan(self, plan: PricingPlan) -> PricingPlan:
        with self.source_transaction(plan.plan_id):
            if not self._store.put_if_absent(self._PLANS, plan.plan_id, plan, group_key=plan.tenant_id):
                raise PlanAlreadyExistsError("plan id already exists")
            return plan

    def save_scenario_simulation(self, scenario: PlanScenarioSimulation) -> PlanScenarioSimulation:
        self._store.put(self._SCENARIOS, scenario.scenario_id, scenario, group_key=scenario.plan_id)
        return scenario

    def get_scenario_simulation(self, scenario_id: str) -> PlanScenarioSimulation | None:
        return self._store.get(self._SCENARIOS, scenario_id)

    def save_decision_writeback(self, record: DecisionWritebackRecord) -> DecisionWritebackRecord:
        self._store.put(self._WRITEBACKS, record.decision_id, record, group_key=record.plan_id)
        return record

    def list_decision_writebacks(self, plan_id: str) -> list[DecisionWritebackRecord]:
        return self._store.list_by_group(self._WRITEBACKS, plan_id)

    def save_plan(self, plan: PricingPlan) -> PricingPlan:
        with self.source_transaction(plan.plan_id):
            self._store.put(self._PLANS, plan.plan_id, plan, group_key=plan.tenant_id)
            return plan

    def get_plan(self, plan_id: str) -> PricingPlan | None:
        return self._store.get(self._PLANS, plan_id)

    def list_plans(self) -> list[PricingPlan]:
        return self._store.list_all(self._PLANS)

    def save_simulation(self, simulation: PlanSimulation) -> PlanSimulation:
        self._store.put(self._SIMULATIONS, simulation.plan_id, simulation)
        return simulation

    def get_simulation(self, plan_id: str) -> PlanSimulation | None:
        return self._store.get(self._SIMULATIONS, plan_id)

    def save_optimization(self, optimization: PlanOptimization) -> PlanOptimization:
        self._store.put(self._OPTIMIZATIONS, optimization.plan_id, optimization)
        return optimization

    def get_optimization(self, plan_id: str) -> PlanOptimization | None:
        return self._store.get(self._OPTIMIZATIONS, plan_id)

    def save_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        self._store.put(self._APPROVALS, approval.decision_id, approval, group_key=approval.plan_id)
        return approval

    def list_approvals(self, plan_id: str) -> list[ApprovalRecord]:
        return self._store.list_by_group(self._APPROVALS, plan_id)

    def save_window(self, window: ObservationWindow) -> ObservationWindow:
        self._store.put(self._WINDOWS, window.window_id, window, group_key=window.plan_id)
        return window

    def get_window(self, plan_id: str) -> ObservationWindow | None:
        windows = self._store.list_by_group(self._WINDOWS, plan_id)
        return windows[-1] if windows else None

    def save_rollback_plan(self, rollback_plan: RollbackPlan) -> RollbackPlan:
        self._store.put(self._ROLLBACKS, rollback_plan.plan_id, rollback_plan)
        return rollback_plan

    def get_rollback_plan(self, plan_id: str) -> RollbackPlan | None:
        return self._store.get(self._ROLLBACKS, plan_id)

    def save_execution(self, execution: PricingExecution) -> PricingExecution:
        with self.source_transaction(execution.plan_id):
            self._store.put(
                self._EXECUTIONS, execution.execution_id, execution, group_key=execution.plan_id
            )
            return execution

    def get_execution(self, plan_id: str) -> PricingExecution | None:
        executions = self._store.list_by_group(self._EXECUTIONS, plan_id)
        return executions[-1] if executions else None

    def save_handoff(self, handoff: InterventionTreatmentHandoff) -> InterventionTreatmentHandoff:
        with self.source_transaction(handoff.plan_id):
            self._store.put(self._HANDOFFS, handoff.handoff_id, handoff, group_key=handoff.plan_id)
            return handoff

    def list_handoffs(self, plan_id: str) -> list[InterventionTreatmentHandoff]:
        return self._store.list_by_group(self._HANDOFFS, plan_id)

    def save_label_entry(self, entry: LabelRegistryEntry) -> LabelRegistryEntry:
        self._store.put(self._LABELS, entry.entry_id, entry, group_key=entry.plan_id)
        return entry

    def list_label_entries(self, plan_id: str) -> list[LabelRegistryEntry]:
        return self._store.list_by_group(self._LABELS, plan_id)

    def save_evaluation(self, evaluation: PricingEffectEvaluation) -> PricingEffectEvaluation:
        with self.source_transaction(evaluation.plan_id):
            self._store.put(self._EVALUATIONS, evaluation.plan_id, evaluation)
            return evaluation

    def get_evaluation(self, plan_id: str) -> PricingEffectEvaluation | None:
        return self._store.get(self._EVALUATIONS, plan_id)

    # -- exploration gates and receipts ----------------------------------
    # Production delegates authority and budget tracking to canonical
    # pricing/workflow SQL. Explicit local/test repositories retain their
    # document fixtures; those records cannot authorize production exploration.
    def save_gate(self, gate: ExplorationGate) -> ExplorationGate:
        if self.canonical_exploration is not None:
            return self.canonical_exploration.save_gate(gate)
        self._store.put(self._GATES, gate.gate_id, gate, group_key=gate.tenant_id)
        return gate

    def get_gate(self, gate_id: str, tenant_id: str | None = None) -> ExplorationGate | None:
        if self.canonical_exploration is not None:
            return self.canonical_exploration.get_gate(gate_id, tenant_id)
        gate = self._store.get(self._GATES, gate_id)
        if gate is not None and tenant_id is not None and gate.tenant_id != tenant_id:
            return None
        return gate

    def find_active_gate(
        self, scope: PriceScope, at: datetime | None = None
    ) -> ExplorationGate | None:
        if self.canonical_exploration is not None:
            return self.canonical_exploration.find_active_gate(scope, at)
        now = at or datetime.now(UTC)
        for gate in self.list_gates(tenant_id=scope.tenant_id):
            if scope.matches(gate) and gate.is_valid_at(now) and gate.remaining_budget > 0:
                return gate
        return None

    def list_gates(self, tenant_id: str | None = None) -> list[ExplorationGate]:
        if self.canonical_exploration is not None:
            return self.canonical_exploration.list_gates(tenant_id)
        if tenant_id is not None:
            return self._store.list_by_group(self._GATES, tenant_id)
        return self._store.list_all(self._GATES)

    def revoke_gate(
        self, gate_id: str, tenant_id: str, revoked_at: datetime | None = None
    ) -> ExplorationGate:
        if self.canonical_exploration is not None:
            return self.canonical_exploration.revoke_gate(gate_id, tenant_id, revoked_at)
        gate = self.get_gate(gate_id, tenant_id=tenant_id)
        if gate is None:
            raise LookupError(f"Gate {gate_id} not found for tenant {tenant_id}")
        if gate.revoked_at is not None:
            raise ExplorationGateRevokedError(
                f"Gate {gate_id} is already revoked at {gate.revoked_at}"
            )
        revoked = ExplorationGate(
            gate_id=gate.gate_id,
            tenant_id=gate.tenant_id,
            budget_limit=gate.budget_limit,
            budget_consumed=gate.budget_consumed,
            effective_from=gate.effective_from,
            effective_to=gate.effective_to,
            approved_by=gate.approved_by,
            approval_decision_id=gate.approval_decision_id,
            approval_id=gate.approval_id,
            rollback_condition=gate.rollback_condition,
            decision_policy_version_id=gate.decision_policy_version_id,
            scope_brand_id=gate.scope_brand_id,
            scope_store_group=gate.scope_store_group,
            scope_sku_group=gate.scope_sku_group,
            revoked_at=revoked_at or datetime.now(UTC),
            created_at=gate.created_at,
        )
        return self.save_gate(revoked)

    def record_exploration_decision(
        self, decision: ExplorationDecision
    ) -> ExplorationDecision:
        if self.canonical_exploration is not None:
            return self.canonical_exploration.record_exploration_decision(decision)
        gate = self.get_gate(decision.gate_id, tenant_id=decision.tenant_id)
        if gate is None:
            raise LookupError(
                f"Gate {decision.gate_id} not found for tenant {decision.tenant_id}"
            )
        if gate.revoked_at is not None:
            raise ExplorationGateRevokedError(f"Gate {gate.gate_id} is revoked")
        if not gate.is_valid_at(decision.created_at):
            raise ExplorationGateExpiredError(
                f"Gate {gate.gate_id} is outside active window at {decision.created_at}"
            )
        if decision.budget_consumed < 0:
            raise ExplorationBudgetExceededError(
                f"Gate {gate.gate_id} cannot consume a negative budget"
            )
        new_consumed = round(gate.budget_consumed + decision.budget_consumed, 4)
        if new_consumed > gate.budget_limit + 1e-6:
            raise ExplorationBudgetExceededError(
                f"Gate {gate.gate_id} budget exceeded: consumed {new_consumed} > limit {gate.budget_limit}"
            )
        self.save_gate(
            ExplorationGate(
                gate_id=gate.gate_id,
                tenant_id=gate.tenant_id,
                budget_limit=gate.budget_limit,
                budget_consumed=new_consumed,
                effective_from=gate.effective_from,
                effective_to=gate.effective_to,
                approved_by=gate.approved_by,
                approval_decision_id=gate.approval_decision_id,
                approval_id=gate.approval_id,
                rollback_condition=gate.rollback_condition,
                decision_policy_version_id=gate.decision_policy_version_id,
                scope_brand_id=gate.scope_brand_id,
                scope_store_group=gate.scope_store_group,
                scope_sku_group=gate.scope_sku_group,
                revoked_at=gate.revoked_at,
                created_at=gate.created_at,
            )
        )
        self._store.put(
            self._EXPLORATION_DECISIONS,
            decision.decision_id,
            decision,
            group_key=decision.gate_id,
        )
        return decision

    def list_exploration_decisions(
        self, gate_id: str | None = None
    ) -> list[ExplorationDecision]:
        if self.canonical_exploration is not None:
            return self.canonical_exploration.list_exploration_decisions(gate_id)
        if gate_id is not None:
            return self._store.list_by_group(self._EXPLORATION_DECISIONS, gate_id)
        return self._store.list_all(self._EXPLORATION_DECISIONS)

    def save_activation_receipt(
        self, receipt: ActivationReceipt
    ) -> ActivationReceipt:
        self._store.put(self._ACTIVATION_RECEIPTS, receipt.plan_id, receipt)
        return receipt

    def get_activation_receipt(self, plan_id: str) -> ActivationReceipt | None:
        return self._store.get(self._ACTIVATION_RECEIPTS, plan_id)


class DurableLabelRegistry:
    """Durable mirror of ``InMemoryLabelRegistry`` (intervention label hook)."""

    _C = "intervention.labels"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    def __call__(self, label: LabelRecord) -> None:
        self._store.put(self._C, label.intervention_id, label, group_key=label.store_id)

    def get(self, intervention_id: str) -> LabelRecord | None:
        return self._store.get(self._C, intervention_id)

    def list_labels(self) -> list[LabelRecord]:
        return self._store.list_all(self._C)

    def intervened_windows(self, store_id: str) -> list[LabelRecord]:
        return [
            label
            for label in self._store.list_by_group(self._C, store_id)
            if label.exclude_from_baseline
        ]


class DurableLearningHubRepository:
    """Durable mirror of ``InMemoryLearningHubRepository``.

    Implements the full :class:`LearningHubRepository` surface over
    :class:`SqliteDocumentStore`, so model versions, validation runs, model
    cards, aliases, shadow/canary/promotion/rollback state, and release
    decisions all survive a process restart. Alias pointers are stored as small
    overwritable documents (the document store has no delete; clearing an alias
    writes a ``None`` pointer), matching the in-memory mapping semantics.
    """

    _DATASETS = "learninghub.datasets"
    _DQ_TRIAGE = "learninghub.dq_triage"
    _VERSIONS = "learninghub.model_versions"
    _CARDS = "learninghub.model_cards"
    _VALIDATIONS = "learninghub.validation_runs"
    _BACKTEST_RECEIPTS = "learninghub.backtest_receipts"
    _BACKTEST_RECEIPTS_BY_ID = "learninghub.backtest_receipts_by_id"
    _ALIASES = "learninghub.aliases"
    _RELEASES = "learninghub.release_decisions"
    _RELEASE_SAGAS = "learninghub.release_sagas"
    _RELEASE_SAGA_IDEMPOTENCY = "learninghub.release_saga_idempotency"
    _RELEASE_REVISIONS = "learninghub.release_revisions"
    _MONITORING = "learninghub.monitoring_evaluations"
    _RETRAINING = "learninghub.retraining_requests"
    _COMPARISONS = "learninghub.inference_comparisons"
    _MIGRATIONS = "learninghub.migrations"
    _BACKTEST_RECEIPT_ID_MIGRATION = "backtest_receipts_by_id.v1"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store
        self._release_locks: dict[str, RLock] = {}
        self._release_locks_guard = RLock()

    @property
    def storage_path(self) -> Path:
        """Stable location used by colocated durable OSS service adapters."""
        return self._store.engine.path

    # -- datasets ---------------------------------------------------------

    def save_dataset_snapshot(self, snapshot: DatasetSnapshot) -> DatasetSnapshot:
        self._store.put(self._DATASETS, snapshot.dataset_snapshot_id, snapshot)
        return snapshot

    def get_dataset_snapshot(self, dataset_snapshot_id: str) -> DatasetSnapshot | None:
        return self._store.get(self._DATASETS, dataset_snapshot_id)

    def save_dq_triage(self, record: DqTriageRecord) -> DqTriageRecord:
        self._store.put(
            self._DQ_TRIAGE,
            record.triage_id,
            record,
            group_key=record.dataset_snapshot_id,
        )
        return record

    def list_dq_triages(self, dataset_snapshot_id: str | None = None) -> list[DqTriageRecord]:
        if dataset_snapshot_id is not None:
            records = self._store.list_by_group(self._DQ_TRIAGE, dataset_snapshot_id)
        else:
            records = self._store.list_all(self._DQ_TRIAGE)
        return sorted(records, key=lambda r: r.time, reverse=True)

    # -- model versions ---------------------------------------------------

    def save_model_version(self, model_version: ModelVersion) -> ModelVersion:
        with self.release_recovery_guard(model_version.model_name):
            self._store.put(
                self._VERSIONS,
                model_version.model_id,
                model_version,
                group_key=model_version.model_name,
            )
            return model_version

    def get_model_version(self, model_name: str, version: str) -> ModelVersion | None:
        return self._store.get(self._VERSIONS, f"{model_name}:{version}")

    def list_model_versions(self, model_name: str) -> list[ModelVersion]:
        return self._store.list_by_group(self._VERSIONS, model_name)

    def list_all_model_versions(self) -> list[ModelVersion]:
        return self._store.list_all(self._VERSIONS)

    # -- model cards ------------------------------------------------------

    def save_model_card(self, model_card: ModelCard) -> ModelCard:
        with self.release_recovery_guard(model_card.model_name):
            self._store.put(
                self._CARDS,
                f"{model_card.model_name}:{model_card.model_version}",
                model_card,
                group_key=model_card.model_name,
            )
            return model_card

    def get_model_card(self, model_name: str, version: str) -> ModelCard | None:
        return self._store.get(self._CARDS, f"{model_name}:{version}")

    # -- validation runs --------------------------------------------------

    def save_validation_run(self, validation_run: ValidationRun) -> ValidationRun:
        from modules.learninghub.infrastructure.repositories import (
            assert_validation_run_binding,
            validation_runs_match,
        )

        with self.validation_run_guard(validation_run.model_name, validation_run.validation_run_id):
            if self._store.put_if_absent(
                self._VALIDATIONS, validation_run.validation_run_id, validation_run
            ):
                return validation_run
            existing = self.get_validation_run(validation_run.validation_run_id)
            assert_validation_run_binding(existing, validation_run)
            if existing is not None and validation_runs_match(existing, validation_run):
                return existing
            self._store.put(self._VALIDATIONS, validation_run.validation_run_id, validation_run)
            return validation_run

    def get_validation_run(self, validation_run_id: str) -> ValidationRun | None:
        return self._store.get(self._VALIDATIONS, validation_run_id)

    # -- backtest receipts ------------------------------------------------

    def save_backtest_receipt(self, receipt: BacktestReceipt) -> BacktestReceipt:
        # The latest pointer and the receipt-ID history live in separate
        # collections: a caller-chosen ID such as "<model>:<version>" must not
        # overwrite, or be read back as, another receipt's latest pointer.
        with self.release_recovery_guard(receipt.model_name):
            # Convert first: this write may replace the only surviving copy of
            # a pre-split receipt.
            self.reconcile_backtest_receipt_ids()
            self._store.put(
                self._BACKTEST_RECEIPTS,
                f"{receipt.model_name}:{receipt.model_version}",
                receipt,
                group_key=receipt.model_name,
            )
            self._store.put(
                self._BACKTEST_RECEIPTS_BY_ID,
                receipt.receipt_id,
                receipt,
                group_key=receipt.model_name,
            )
            return receipt

    def get_backtest_receipt(self, model_name: str, version: str) -> BacktestReceipt | None:
        receipt = self._store.get(self._BACKTEST_RECEIPTS, f"{model_name}:{version}")
        # Before the split a receipt-ID row could overwrite a pointer whose key
        # had the same "<model>:<version>" shape. Such a row is not this
        # version's evidence: refuse it so the release gate fails closed.
        if (
            isinstance(receipt, BacktestReceipt)
            and receipt.model_name == model_name
            and receipt.model_version == version
        ):
            return receipt
        return None

    def get_backtest_receipt_by_id(self, receipt_id: str) -> BacktestReceipt | None:
        self.reconcile_backtest_receipt_ids()
        return self._store.get(self._BACKTEST_RECEIPTS_BY_ID, receipt_id)

    def list_backtest_receipts(
        self, model_name: str | None = None
    ) -> list[BacktestReceipt]:
        self.reconcile_backtest_receipt_ids()
        if model_name is None:
            return self._store.list_all(self._BACKTEST_RECEIPTS_BY_ID)
        return self._store.list_by_group(self._BACKTEST_RECEIPTS_BY_ID, model_name)

    def reconcile_backtest_receipt_ids(self) -> dict[str, Any]:
        """Move pre-split receipt-ID rows into the receipt-ID collection once.

        Runs on the first receipt-ID access, not at construction: opening a
        repository must not write to the store or require a migrated schema.

        Before the split, ``save_backtest_receipt`` wrote both the
        ``<model>:<version>`` latest pointer and the receipt-ID row into one
        collection, so a pointer-shaped ID and a pointer could overwrite each
        other. This copies every row that provably is the receipt registered
        under its ID into ``_BACKTEST_RECEIPTS_BY_ID`` and records the outcome.

        * A row keyed by its own ``receipt_id`` is the last registration of that
          ID and is authoritative.
        * A latest pointer only supplies its receipt when no ID row survived and
          every surviving pointer for that ID carries the same evidence.
        * Rows that are neither, IDs whose surviving copies disagree, and
          entries already in the ID collection with different evidence are not
          copied or overwritten. Originals stay where they are and are listed
          in the report.
        * A receipt whose every row was overwritten cannot be recovered or even
          named here. Its registration audit event still identifies it, and
          ``LearningHubService.register_backtest_receipt`` refuses its replay.

        The marker document is written in the same transaction, so the copy is
        all-or-nothing and a rerun returns the recorded report. Inserts use
        ``put_if_absent`` and never replace a receipt registered by current
        code, so a concurrent first run is also safe.
        """
        existing_report = self._store.get(self._MIGRATIONS, self._BACKTEST_RECEIPT_ID_MIGRATION)
        if existing_report is not None:
            return existing_report
        engine = self._store.engine
        with _atomic_write(engine):
            # Same cross-connection locks as release_recovery_guard: a second
            # process re-checks the marker only after this commits, so it cannot
            # replace the recorded report with its own "already present" one.
            if getattr(engine, "dialect", None) == "postgresql":
                engine.query_one(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                    (f"{self._MIGRATIONS}:{self._BACKTEST_RECEIPT_ID_MIGRATION}",),
                )
            elif not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            existing_report = self._store.get(
                self._MIGRATIONS, self._BACKTEST_RECEIPT_ID_MIGRATION
            )
            if existing_report is not None:
                return existing_report
            legacy_items = self._store.list_items(self._BACKTEST_RECEIPTS)
            id_rows: dict[str, BacktestReceipt] = {}
            pointer_copies: dict[str, list[tuple[str, BacktestReceipt]]] = {}
            unattributed: list[str] = []
            pointer_keys: set[str] = set()
            for doc_id, receipt in legacy_items:
                if not isinstance(receipt, BacktestReceipt):
                    unattributed.append(doc_id)
                    continue
                pointer_key = f"{receipt.model_name}:{receipt.model_version}"
                pointer_keys.add(pointer_key)
                if doc_id == receipt.receipt_id:
                    id_rows[doc_id] = receipt
                elif doc_id == pointer_key:
                    pointer_copies.setdefault(receipt.receipt_id, []).append((doc_id, receipt))
                else:
                    unattributed.append(doc_id)

            # Keep registration order: an ID row's position, or the first
            # surviving pointer's position when the ID row was overwritten.
            candidates: dict[str, BacktestReceipt] = {}
            conflicts: list[dict[str, Any]] = []
            visited: set[str] = set()
            for doc_id, receipt in legacy_items:
                if not isinstance(receipt, BacktestReceipt):
                    continue
                receipt_id = receipt.receipt_id
                is_id_row = doc_id == receipt_id
                is_pointer = doc_id == f"{receipt.model_name}:{receipt.model_version}"
                if receipt_id in visited or not (is_id_row or is_pointer):
                    continue
                if not is_id_row and receipt_id in id_rows:
                    continue
                visited.add(receipt_id)
                copies = pointer_copies.get(receipt_id, [])
                authoritative = id_rows.get(receipt_id)
                if authoritative is None:
                    authoritative = copies[0][1]
                    if any(not backtest_receipts_match(authoritative, r) for _, r in copies):
                        conflicts.append(
                            {
                                "receipt_id": receipt_id,
                                "reason": "latest pointers disagree and no receipt-ID row survived",
                                "legacy_doc_ids": [key for key, _ in copies],
                            }
                        )
                        continue
                else:
                    stale = [
                        key for key, r in copies if not backtest_receipts_match(authoritative, r)
                    ]
                    if stale:
                        # The ID row is authoritative for the ID; the pointer
                        # stays as that version's latest evidence.
                        conflicts.append(
                            {
                                "receipt_id": receipt_id,
                                "reason": "latest pointer differs from receipt-ID row; ID row kept",
                                "legacy_doc_ids": stale,
                            }
                        )
                candidates[receipt_id] = authoritative

            migrated: list[str] = []
            already_present: list[str] = []
            for receipt_id, receipt in candidates.items():
                inserted = self._store.put_if_absent(
                    self._BACKTEST_RECEIPTS_BY_ID,
                    receipt_id,
                    receipt,
                    group_key=receipt.model_name,
                )
                if inserted:
                    migrated.append(receipt_id)
                    continue
                current = self._store.get(self._BACKTEST_RECEIPTS_BY_ID, receipt_id)
                if isinstance(current, BacktestReceipt) and backtest_receipts_match(
                    current, receipt
                ):
                    already_present.append(receipt_id)
                else:
                    conflicts.append(
                        {
                            "receipt_id": receipt_id,
                            "reason": "receipt-ID collection already holds different evidence; kept",
                            "legacy_doc_ids": [receipt_id]
                            if receipt_id in id_rows
                            else [key for key, _ in pointer_copies.get(receipt_id, [])],
                        }
                    )

            # ID rows sitting on another version's pointer key: that version's
            # latest pointer was lost, so get_backtest_receipt refuses it.
            mismatched_pointers = sorted(
                doc_id
                for doc_id, receipt in id_rows.items()
                if doc_id in pointer_keys
                and doc_id != f"{receipt.model_name}:{receipt.model_version}"
            )
            report: dict[str, Any] = {
                "migration": self._BACKTEST_RECEIPT_ID_MIGRATION,
                "legacy_rows": len(legacy_items),
                "migrated": migrated,
                "already_present": already_present,
                "conflicts": conflicts,
                "unattributed_doc_ids": unattributed,
                "mismatched_pointer_doc_ids": mismatched_pointers,
                "completed_at": datetime.now(UTC).isoformat(),
            }
            self._store.put(self._MIGRATIONS, self._BACKTEST_RECEIPT_ID_MIGRATION, report)
            return report

    # -- aliases ----------------------------------------------------------

    def _alias_doc_id(self, model_name: str, alias: ModelAlias) -> str:
        return f"{model_name}:{alias.value}"

    def _get_alias_pointer(self, model_name: str, alias: ModelAlias) -> str | None:
        return self._store.get(self._ALIASES, self._alias_doc_id(model_name, alias))

    def _set_alias_pointer(self, model_name: str, alias: ModelAlias, version: str | None) -> None:
        with self.release_recovery_guard(model_name):
            self._store.put(
                self._ALIASES,
                self._alias_doc_id(model_name, alias),
                version,
                group_key=model_name,
            )

    def set_alias(self, model_name: str, alias: ModelAlias, version: str) -> ModelVersion:
        with self.release_recovery_guard(model_name):
            model_version = self.get_model_version(model_name, version)
            if model_version is None:
                raise ModelRegistryError(f"unknown model version {model_name}:{version}")

            previous_version = self._get_alias_pointer(model_name, alias)
            if previous_version:
                previous = self.get_model_version(model_name, previous_version)
                if previous is not None:
                    self.save_model_version(previous.with_aliases(previous.aliases - {alias}))

            self._set_alias_pointer(model_name, alias, version)
            updated = model_version.with_aliases(model_version.aliases | {alias})
            self.save_model_version(updated)
            return updated

    def clear_alias(self, model_name: str, alias: ModelAlias) -> None:
        with self.release_recovery_guard(model_name):
            version = self._get_alias_pointer(model_name, alias)
            if version is None:
                return
            self._set_alias_pointer(model_name, alias, None)
            model_version = self.get_model_version(model_name, version)
            if model_version is not None:
                self.save_model_version(model_version.with_aliases(model_version.aliases - {alias}))

    def get_alias(self, model_name: str, alias: ModelAlias) -> ModelVersion | None:
        version = self._get_alias_pointer(model_name, alias)
        if version is None:
            return None
        return self.get_model_version(model_name, version)

    # -- release decisions ------------------------------------------------

    def save_release_decision(self, decision: ReleaseDecisionRecord) -> ReleaseDecisionRecord:
        with self.release_recovery_guard(decision.model_name):
            self._store.put(self._RELEASES, decision.release_id, decision)
            return decision

    def delete_release_decision(self, release_id: str) -> None:
        with self._store.engine.lock:
            decision = self.get_release_decision(release_id)
            if decision is None:
                return
            with self.release_recovery_guard(decision.model_name):
                self._store.put(self._RELEASES, release_id, None)

    def get_release_decision(self, release_id: str) -> object | None:
        return self._store.get(self._RELEASES, release_id)

    def list_release_decisions(self) -> list[object]:
        return [
            decision for decision in self._store.list_all(self._RELEASES) if decision is not None
        ]

    def save_release_saga(self, saga):
        with self.release_recovery_guard(saga.model_name):
            from modules.learninghub.infrastructure.repositories import (
                LearningHubReleaseConflict,
                assert_release_saga_fence,
            )

            engine = self._store.engine
            pointer_id = f"{saga.model_name}:{saga.idempotency_key}"
            with engine.lock:
                if getattr(engine, "dialect", None) == "postgresql":
                    engine.query_one(
                        "SELECT doc_id FROM durable_documents "
                        "WHERE collection = ? AND doc_id = ? FOR UPDATE",
                        (self._RELEASE_SAGAS, saga.release_id),
                    )
                existing_release_id = self._store.get(
                    self._RELEASE_SAGA_IDEMPOTENCY,
                    pointer_id,
                )
                if existing_release_id is not None and existing_release_id != saga.release_id:
                    raise LearningHubReleaseConflict(
                        f"idempotency key already belongs to release {existing_release_id}"
                    )
                assert_release_saga_fence(self.get_release_saga(saga.release_id), saga)
                self._store.put(
                    self._RELEASE_SAGAS,
                    saga.release_id,
                    saga,
                    group_key=saga.model_name,
                )
                self._store.put(
                    self._RELEASE_SAGA_IDEMPOTENCY,
                    pointer_id,
                    saga.release_id,
                    group_key=saga.model_name,
                )
            return saga

    def get_release_saga(self, release_id):
        return self._store.get(self._RELEASE_SAGAS, release_id)

    def get_release_saga_by_idempotency(self, model_name, idempotency_key):
        release_id = self._store.get(
            self._RELEASE_SAGA_IDEMPOTENCY,
            f"{model_name}:{idempotency_key}",
        )
        if release_id is None:
            return None
        return self.get_release_saga(release_id)

    def list_release_sagas(self, model_name=None, *, include_terminal=True):
        sagas = (
            self._store.list_all(self._RELEASE_SAGAS)
            if model_name is None
            else self._store.list_by_group(self._RELEASE_SAGAS, model_name)
        )
        if include_terminal:
            return sagas
        return [saga for saga in sagas if not saga.terminal]

    def get_release_revision(self, model_name: str) -> int:
        value = self._store.get(self._RELEASE_REVISIONS, model_name)
        return int(value) if value is not None else 0

    @contextmanager
    def release_guard(
        self,
        model_name: str,
        *,
        expected_revision: int,
    ) -> Iterator[int]:
        with self.release_recovery_guard(model_name):
            yield from self._guard_release_revision(
                model_name,
                expected_revision=expected_revision,
            )

    @contextmanager
    def release_recovery_guard(self, model_name: str) -> Iterator[None]:
        """Hold the actual model writer key without reserving a new revision.

        Every path enters the engine lock before a per-model Python lock. The
        SQL model key then protects the same authority across engine instances
        and processes. This order also permits scoring to enter from its outer
        transaction without deadlocking with a registry writer.
        """
        engine = self._store.engine
        with engine.lock:
            with self._release_locks_guard:
                lock = self._release_locks.setdefault(model_name, RLock())
            with lock, engine.transaction():
                if getattr(engine, "dialect", None) == "postgresql":
                    engine.query_one(
                        "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                        (f"learninghub.release:{model_name}",),
                    )
                elif not engine._conn.in_transaction:
                    # SQLite has no advisory key; the instance locks above do
                    # not span connections. Take the database write lock before
                    # any read so check-then-write cannot interleave.
                    engine.execute("BEGIN IMMEDIATE")
                yield

    @contextmanager
    def release_execution_guard(self, model_name: str) -> Iterator[None]:
        """Exclude this process's other writers for a whole multi-step release.

        This deliberately opens no transaction: every saga checkpoint, audit
        event and receipt written inside must commit on its own so that a
        process exit leaves them behind for recovery. Other processes are
        excluded only within each ``release_recovery_guard`` step, so a caller
        must re-check its evidence at the start of every such step.

        Lock order matches ``release_recovery_guard``: engine, then model.
        """
        engine = self._store.engine
        # PostgreSQL's ``engine.lock`` opens a transaction on entry; take only
        # the process lock underneath it, which its transactions re-enter.
        process_lock = (
            engine.lock._lock
            if getattr(engine, "dialect", None) == "postgresql"
            else engine.lock
        )
        with process_lock:
            with self._release_locks_guard:
                lock = self._release_locks.setdefault(model_name, RLock())
            with lock:
                yield

    @contextmanager
    def backtest_receipt_guard(self, model_name: str, receipt_id: str) -> Iterator[None]:
        """Hold the model writer key, then the receipt ID shared by all models.

        Receipt IDs are global, so the model key alone lets two models pass the
        same lookup and overwrite each other. SQLite already holds the database
        write lock here; PostgreSQL needs a key for the ID itself.
        """
        engine = self._store.engine
        with self.release_recovery_guard(model_name):
            if getattr(engine, "dialect", None) == "postgresql":
                engine.query_one(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                    (f"{self._BACKTEST_RECEIPTS_BY_ID}:{receipt_id}",),
                )
            yield

    @contextmanager
    def validation_run_guard(self, model_name: str, validation_run_id: str) -> Iterator[None]:
        """Hold the model writer key, then the validation-run ID shared by all models."""

        engine = self._store.engine
        with self.release_recovery_guard(model_name):
            if getattr(engine, "dialect", None) == "postgresql":
                engine.query_one(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                    (f"{self._VALIDATIONS}:{validation_run_id}",),
                )
            yield

    def _guard_release_revision(
        self,
        model_name: str,
        *,
        expected_revision: int,
    ) -> Iterator[int]:
        current = self.get_release_revision(model_name)
        if current != expected_revision:
            raise LearningHubReleaseConflict(
                f"release revision conflict for {model_name}: "
                f"expected {expected_revision}, current {current}"
            )
        reserved = current + 1
        self._store.put(self._RELEASE_REVISIONS, model_name, reserved)
        try:
            yield reserved
        except BaseException:
            if getattr(self._store.engine, "dialect", None) != "postgresql":
                self._store.put(self._RELEASE_REVISIONS, model_name, current)
            raise

    # -- monitoring and retraining ---------------------------------------

    def save_monitoring_evaluation(self, evaluation: MonitoringEvaluation) -> MonitoringEvaluation:
        self._store.put(
            self._MONITORING,
            evaluation.evaluation_id,
            evaluation,
            group_key=evaluation.model_name,
        )
        return evaluation

    def get_monitoring_evaluation(self, evaluation_id: str) -> MonitoringEvaluation | None:
        return self._store.get(self._MONITORING, evaluation_id)

    def list_monitoring_evaluations(
        self, model_name: str | None = None
    ) -> list[MonitoringEvaluation]:
        if model_name is None:
            return self._store.list_all(self._MONITORING)
        return self._store.list_by_group(self._MONITORING, model_name)

    def save_retraining_request(self, request: RetrainingRequest) -> RetrainingRequest:
        self._store.put(
            self._RETRAINING,
            request.request_id,
            request,
            group_key=request.model_name,
        )
        return request

    def get_retraining_request(self, request_id: str) -> RetrainingRequest | None:
        return self._store.get(self._RETRAINING, request_id)

    def list_retraining_requests(self, model_name: str | None = None) -> list[RetrainingRequest]:
        if model_name is None:
            return self._store.list_all(self._RETRAINING)
        return self._store.list_by_group(self._RETRAINING, model_name)

    # -- inference comparisons -------------------------------------------

    def save_inference_comparison(self, comparison: InferenceComparison) -> InferenceComparison:
        self._store.put(
            self._COMPARISONS,
            comparison.comparison_id,
            comparison,
            group_key=comparison.model_name,
        )
        return comparison

    def get_inference_comparison(self, comparison_id: str) -> InferenceComparison | None:
        return self._store.get(self._COMPARISONS, comparison_id)

    def list_inference_comparisons(
        self, model_name: str | None = None
    ) -> list[InferenceComparison]:
        if model_name is None:
            return self._store.list_all(self._COMPARISONS)
        return self._store.list_by_group(self._COMPARISONS, model_name)


class DurableNetPlanRepository:
    """Durable mirror of ``InMemoryNetPlanRepository``."""

    _SCENARIOS = "netplan.scenarios"
    _SOLVES = "netplan.solves"
    _DISCLOSURE_ACKNOWLEDGEMENTS = "netplan.disclosure_acknowledgements"
    _APPROVALS = "netplan.approvals"
    _EXECUTIONS = "netplan.executions"
    _OUTCOMES = "netplan.outcomes"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @contextmanager
    def scenario_transaction(self, scenario_id: str | None):
        """Serialize the first read and all writes of a canonical command.

        Lock the physical document row, so another engine's ordinary native
        writer participates without relying on an Operator-only advisory lock.
        The service enters before loading scenario/solve state, never after a
        stale result has already been computed. Nested same-engine entry is safe.
        """
        engine = self._store.engine
        with engine.transaction():
            if getattr(engine, "dialect", None) == "postgresql":
                tenant_id = getattr(self._store, "tenant_id", None)
                if tenant_id:
                    # Match the existing Operator order: tenant advisory first,
                    # scenario row second. This also serializes a newly created
                    # scenario with the current implicit/latest selection.
                    engine.query_one(
                        "SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                        (f"operator-domain:network-rebalance:{tenant_id}",),
                    )
                if scenario_id is not None:
                    collection = (self._store._collection(self._SCENARIOS)
                                  if hasattr(self._store, "_collection") else self._SCENARIOS)
                    engine.query_one(
                        "SELECT doc_id FROM durable_documents "
                        "WHERE collection = ? AND doc_id = ? FOR UPDATE",
                        (collection, scenario_id),
                    )
            elif not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def save_scenario(self, scenario: NetPlanScenario) -> NetPlanScenario:
        self._store.put(self._SCENARIOS, scenario.scenario_id, scenario)
        return scenario

    def get_scenario(self, scenario_id: str) -> NetPlanScenario | None:
        return self._store.get(self._SCENARIOS, scenario_id)

    def list_scenarios(self) -> list[NetPlanScenario]:
        return self._store.list_all(self._SCENARIOS)

    def save_solve(self, solve: NetPlanScenarioSolveRecord) -> NetPlanScenarioSolveRecord:
        self._store.put(self._SOLVES, solve.scenario_id, solve)
        return solve

    def get_solve(self, scenario_id: str) -> NetPlanScenarioSolveRecord | None:
        return self._store.get(self._SOLVES, scenario_id)

    def save_disclosure_acknowledgement(
        self,
        acknowledgement: NetPlanConstraintDisclosureAcknowledgement,
    ) -> NetPlanConstraintDisclosureAcknowledgement:
        """Persist one sealed disclosure receipt without permitting rewrites."""
        if not acknowledgement.integrity_verified:
            raise ImmutableRecordError(
                f"acknowledgement {acknowledgement.acknowledgement_id} does not match "
                "its own content hash; refusing to store an unverifiable receipt"
            )
        with self._store.engine.lock:
            existing = self._store.get(
                self._DISCLOSURE_ACKNOWLEDGEMENTS,
                acknowledgement.acknowledgement_id,
            )
            if existing is not None:
                raise ImmutableRecordError(
                    f"acknowledgement {acknowledgement.acknowledgement_id} already exists "
                    "and is immutable; issue a new acknowledgement instead of rewriting it"
                )
            self._store.put(
                self._DISCLOSURE_ACKNOWLEDGEMENTS,
                acknowledgement.acknowledgement_id,
                acknowledgement,
                group_key=acknowledgement.scenario_id,
            )
        return acknowledgement

    def get_disclosure_acknowledgement(
        self,
        acknowledgement_id: str,
    ) -> NetPlanConstraintDisclosureAcknowledgement | None:
        return self._store.get(self._DISCLOSURE_ACKNOWLEDGEMENTS, acknowledgement_id)

    def list_disclosure_acknowledgements(
        self,
        scenario_id: str,
    ) -> list[NetPlanConstraintDisclosureAcknowledgement]:
        return self._store.list_by_group(self._DISCLOSURE_ACKNOWLEDGEMENTS, scenario_id)

    def save_approval(self, approval: NetPlanApprovalRecord) -> NetPlanApprovalRecord:
        self._store.put(
            self._APPROVALS,
            approval.approval_id,
            approval,
            group_key=approval.scenario_id,
        )
        return approval

    def list_approvals(self, scenario_id: str) -> list[NetPlanApprovalRecord]:
        return self._store.list_by_group(self._APPROVALS, scenario_id)

    def save_execution(self, execution: NetPlanExecutionRecord) -> NetPlanExecutionRecord:
        self._store.put(self._EXECUTIONS, execution.scenario_id, execution)
        return execution

    def get_execution(self, scenario_id: str) -> NetPlanExecutionRecord | None:
        return self._store.get(self._EXECUTIONS, scenario_id)

    def save_outcome(self, outcome: NetPlanOutcomeRecord) -> NetPlanOutcomeRecord:
        self._store.put(self._OUTCOMES, outcome.scenario_id, outcome)
        return outcome

    def get_outcome(self, scenario_id: str) -> NetPlanOutcomeRecord | None:
        return self._store.get(self._OUTCOMES, scenario_id)

    def _lease_tenant(self, tenant_id: str) -> str:
        """Resolve the tenant for a lease read/write and enforce the bound scope.

        The lease tables are queried directly on the engine rather than through
        the (partitioned) document store, so a repository built on a
        ``TenantScopedDocumentStore`` must refuse any other tenant explicitly.
        Lease rows are business data: a blank tenant is never a wildcard.
        """
        request = str(tenant_id or "").strip()
        if not request:
            raise TenantScopeRequiredError("tenant_id is required for lease records")
        bound = getattr(self._store, "tenant_id", None)
        if bound is not None:
            _assert_tenant_scope(bound, request)
        return request

    def _lease_tables(self) -> tuple[str, str]:
        if getattr(self._store.engine, "dialect", None) == "postgresql":
            return "core.store_leases", "expansion.candidate_site_lease_terms"
        return "store_leases", "candidate_site_lease_terms"

    def _sql_bool(self, value: bool) -> bool | int:
        if getattr(self._store.engine, "dialect", None) == "postgresql":
            return bool(value)
        return 1 if value else 0

    def _from_sql_bool(self, value: Any, *, field_name: str) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        raise ValueError(
            f"invalid persisted boolean for {field_name}: {value!r} ({type(value).__name__})"
        )

    def _row_to_store_lease(self, row: Any) -> StoreLeaseContract:
        return StoreLeaseContract.from_mapping(
            {
                "store_id": row["store_id"],
                "lease_contract_id": row["lease_contract_id"],
                "lease_start_date": row["lease_start_date"],
                "lease_expiry_date": row["lease_expiry_date"],
                "monthly_rent": row["monthly_rent"],
                "deposit_amount": row["deposit_amount"],
                "break_clause_allowed": self._from_sql_bool(
                    row["break_clause_allowed"], field_name="break_clause_allowed"
                ),
                "break_notice_months": row["break_notice_months"],
                "early_termination_penalty": row["early_termination_penalty"],
                "restoration_cost_estimate": row["restoration_cost_estimate"],
                "renewal_option_flag": self._from_sql_bool(
                    row["renewal_option_flag"], field_name="renewal_option_flag"
                ),
                "renewal_notice_deadline_days": row["renewal_notice_deadline_days"],
                "rent_escalation_cap_rate": row["rent_escalation_cap_rate"],
                "landlord_consent_status": row["landlord_consent_status"],
                "alteration_permitted": self._from_sql_bool(
                    row["alteration_permitted"], field_name="alteration_permitted"
                ),
                "source_system": row["source_system"],
                "source_snapshot_id": row["source_snapshot_id"],
                "is_simulated": self._from_sql_bool(
                    row["is_simulated"], field_name="is_simulated"
                ),
            }
        )

    def _row_to_candidate_lease(self, row: Any) -> CandidateSiteLeaseTerms:
        return CandidateSiteLeaseTerms.from_mapping(
            {
                "candidate_site_id": row["candidate_site_id"],
                "listing_id": row["listing_id"],
                "available_from": row["available_from"],
                "available_to": row["available_to"],
                "signing_deadline": row["signing_deadline"],
                "target_lease_term_years": row["target_lease_term_years"],
                "expected_monthly_rent": row["expected_monthly_rent"],
                "security_deposit": row["security_deposit"],
                "fitout_grace_days": row["fitout_grace_days"],
                "zoning_commercial_permitted": self._from_sql_bool(
                    row["zoning_commercial_permitted"],
                    field_name="zoning_commercial_permitted",
                ),
                "source_feed_id": row["source_feed_id"],
                "source_snapshot_id": row["source_snapshot_id"],
                "is_simulated": self._from_sql_bool(
                    row["is_simulated"], field_name="is_simulated"
                ),
            }
        )

    def save_store_lease(
        self, tenant_id: str, contract: StoreLeaseContract
    ) -> StoreLeaseContract:
        store_table, _ = self._lease_tables()
        tenant_id = self._lease_tenant(tenant_id)
        now = datetime.now(UTC).isoformat()
        self._store.engine.execute(
            f"INSERT INTO {store_table} ("  # nosec B608 -- table name from fixed dialect pair
            "  tenant_id, store_id, lease_contract_id, lease_start_date, lease_expiry_date, "
            "  monthly_rent, deposit_amount, break_clause_allowed, break_notice_months, "
            "  early_termination_penalty, restoration_cost_estimate, renewal_option_flag, "
            "  renewal_notice_deadline_days, rent_escalation_cap_rate, landlord_consent_status, "
            "  alteration_permitted, source_system, source_snapshot_id, is_simulated, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, store_id) DO UPDATE SET "
            "  lease_contract_id = excluded.lease_contract_id, "
            "  lease_start_date = excluded.lease_start_date, "
            "  lease_expiry_date = excluded.lease_expiry_date, "
            "  monthly_rent = excluded.monthly_rent, "
            "  deposit_amount = excluded.deposit_amount, "
            "  break_clause_allowed = excluded.break_clause_allowed, "
            "  break_notice_months = excluded.break_notice_months, "
            "  early_termination_penalty = excluded.early_termination_penalty, "
            "  restoration_cost_estimate = excluded.restoration_cost_estimate, "
            "  renewal_option_flag = excluded.renewal_option_flag, "
            "  renewal_notice_deadline_days = excluded.renewal_notice_deadline_days, "
            "  rent_escalation_cap_rate = excluded.rent_escalation_cap_rate, "
            "  landlord_consent_status = excluded.landlord_consent_status, "
            "  alteration_permitted = excluded.alteration_permitted, "
            "  source_system = excluded.source_system, "
            "  source_snapshot_id = excluded.source_snapshot_id, "
            "  is_simulated = excluded.is_simulated, "
            "  updated_at = excluded.updated_at",
            (
                tenant_id,
                contract.store_id,
                contract.lease_contract_id,
                contract.lease_start_date.isoformat(),
                contract.lease_expiry_date.isoformat(),
                contract.monthly_rent,
                contract.deposit_amount,
                self._sql_bool(contract.break_clause_allowed),
                contract.break_notice_months,
                contract.early_termination_penalty,
                contract.restoration_cost_estimate,
                self._sql_bool(contract.renewal_option_flag),
                contract.renewal_notice_deadline_days,
                contract.rent_escalation_cap_rate,
                contract.landlord_consent_status.value,
                self._sql_bool(contract.alteration_permitted),
                contract.source_system,
                contract.source_snapshot_id,
                self._sql_bool(contract.effective_is_simulated),
                now,
            ),
        )
        return contract

    def get_store_lease(
        self, tenant_id: str, store_id: str
    ) -> StoreLeaseContract | None:
        store_table, _ = self._lease_tables()
        tenant_id = self._lease_tenant(tenant_id)
        row = self._store.engine.query_one(
            f"SELECT * FROM {store_table} WHERE tenant_id = ? AND store_id = ?",  # nosec B608
            (tenant_id, store_id),
        )
        return self._row_to_store_lease(row) if row is not None else None

    def list_store_leases(self, tenant_id: str) -> list[StoreLeaseContract]:
        store_table, _ = self._lease_tables()
        tenant_id = self._lease_tenant(tenant_id)
        rows = self._store.engine.query(
            f"SELECT * FROM {store_table} WHERE tenant_id = ? ORDER BY store_id ASC",  # nosec B608
            (tenant_id,),
        )
        return [self._row_to_store_lease(row) for row in rows]

    def save_candidate_lease_terms(
        self, tenant_id: str, terms: CandidateSiteLeaseTerms
    ) -> CandidateSiteLeaseTerms:
        _, candidate_table = self._lease_tables()
        tenant_id = self._lease_tenant(tenant_id)
        now = datetime.now(UTC).isoformat()
        self._store.engine.execute(
            f"INSERT INTO {candidate_table} ("  # nosec B608 -- table name from fixed dialect pair
            "  tenant_id, candidate_site_id, listing_id, available_from, available_to, "
            "  signing_deadline, target_lease_term_years, expected_monthly_rent, "
            "  security_deposit, fitout_grace_days, zoning_commercial_permitted, "
            "  source_feed_id, source_snapshot_id, is_simulated, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, candidate_site_id) DO UPDATE SET "
            "  listing_id = excluded.listing_id, "
            "  available_from = excluded.available_from, "
            "  available_to = excluded.available_to, "
            "  signing_deadline = excluded.signing_deadline, "
            "  target_lease_term_years = excluded.target_lease_term_years, "
            "  expected_monthly_rent = excluded.expected_monthly_rent, "
            "  security_deposit = excluded.security_deposit, "
            "  fitout_grace_days = excluded.fitout_grace_days, "
            "  zoning_commercial_permitted = excluded.zoning_commercial_permitted, "
            "  source_feed_id = excluded.source_feed_id, "
            "  source_snapshot_id = excluded.source_snapshot_id, "
            "  is_simulated = excluded.is_simulated, "
            "  updated_at = excluded.updated_at",
            (
                tenant_id,
                terms.candidate_site_id,
                terms.listing_id,
                terms.available_from.isoformat() if terms.available_from is not None else None,
                terms.available_to.isoformat() if terms.available_to is not None else None,
                terms.signing_deadline.isoformat() if terms.signing_deadline is not None else None,
                terms.target_lease_term_years,
                terms.expected_monthly_rent,
                terms.security_deposit,
                terms.fitout_grace_days,
                self._sql_bool(terms.zoning_commercial_permitted),
                terms.source_feed_id,
                terms.source_snapshot_id,
                self._sql_bool(terms.effective_is_simulated),
                now,
            ),
        )
        return terms

    def get_candidate_lease_terms(
        self, tenant_id: str, candidate_site_id: str
    ) -> CandidateSiteLeaseTerms | None:
        _, candidate_table = self._lease_tables()
        tenant_id = self._lease_tenant(tenant_id)
        row = self._store.engine.query_one(
            f"SELECT * FROM {candidate_table} "  # nosec B608
            "WHERE tenant_id = ? AND candidate_site_id = ?",
            (tenant_id, candidate_site_id),
        )
        return self._row_to_candidate_lease(row) if row is not None else None

    def list_candidate_lease_terms(
        self, tenant_id: str
    ) -> list[CandidateSiteLeaseTerms]:
        _, candidate_table = self._lease_tables()
        tenant_id = self._lease_tenant(tenant_id)
        rows = self._store.engine.query(
            f"SELECT * FROM {candidate_table} "  # nosec B608
            "WHERE tenant_id = ? ORDER BY candidate_site_id ASC",
            (tenant_id,),
        )
        return [self._row_to_candidate_lease(row) for row in rows]


class DurableArtifactStore:
    """Durable mirror of ``InMemoryArtifactStore``.

    Content-addressed: blobs are deduplicated by SHA-256 digest in one
    collection, record metadata in another (grouped by ``model_name``). Both
    survive a process restart, so ``ModelVersion.artifact_uri`` references real,
    re-hashable bytes and the registry evidence stays tamper-evident.
    """

    _RECORDS = "model_registry.artifacts"
    _BLOBS = "model_registry.artifact_blobs"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    def put_artifact(
        self,
        *,
        model_name: str,
        version: str,
        kind: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, Any] | None = None,
    ) -> ArtifactRecord:
        digest = compute_content_digest(data)
        self._store.put(self._BLOBS, digest, bytes(data))
        record = ArtifactRecord(
            artifact_id=make_artifact_id(model_name, version, kind),
            model_name=model_name,
            version=version,
            kind=kind,
            content_digest=digest,
            size_bytes=len(data),
            content_type=content_type,
            uri=artifact_uri(digest),
            metadata=dict(metadata or {}),
        )
        self._store.put(self._RECORDS, record.artifact_id, record, group_key=model_name)
        return record

    def get_artifact(self, artifact_id: str) -> ArtifactRecord | None:
        return self._store.get(self._RECORDS, artifact_id)

    def open_artifact(self, artifact_id: str) -> bytes | None:
        record = self.get_artifact(artifact_id)
        if record is None:
            return None
        return self._store.get(self._BLOBS, record.content_digest)

    def list_artifacts(self, model_name: str) -> list[ArtifactRecord]:
        return self._store.list_by_group(self._RECORDS, model_name)

    def list_artifacts_for_version(self, model_name: str, version: str) -> list[ArtifactRecord]:
        return [record for record in self.list_artifacts(model_name) if record.version == version]

    def restore_artifact(self, artifact_id: str, record: ArtifactRecord | None) -> None:
        if record is None:
            self._store.engine.execute(
                "DELETE FROM durable_documents WHERE collection = ? AND doc_id = ?",
                (self._RECORDS, artifact_id),
            )
            return
        if record.artifact_id != artifact_id or self._store.get(
            self._BLOBS, record.content_digest
        ) is None:
            raise ValueError(f"artifact {artifact_id!r} cannot be restored to {record.uri!r}")
        self._store.put(self._RECORDS, artifact_id, record, group_key=record.model_name)

    def verify(self, artifact_id: str) -> bool:
        record = self.get_artifact(artifact_id)
        if record is None:
            return False
        blob = self._store.get(self._BLOBS, record.content_digest)
        if blob is None:
            return False
        return compute_content_digest(blob) == record.content_digest


@dataclass
class InMemoryTenantRepository:
    _tenants: dict[str, Tenant] = field(default_factory=dict)

    def save_tenant(self, tenant: Tenant) -> Tenant:
        self._tenants[tenant.tenant_id] = tenant
        return tenant

    def get_tenant(self, tenant_id: str) -> Tenant | None:
        return self._tenants.get(tenant_id)

    def list_tenants(self) -> list[Tenant]:
        return list(self._tenants.values())


class DurableTenantRepository:
    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine

    def save_tenant(self, tenant: Tenant) -> Tenant:
        from datetime import datetime

        self._engine.execute(
            "INSERT INTO tenants (tenant_id, tenant_name, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id) DO UPDATE SET "
            "  tenant_name = excluded.tenant_name, "
            "  status = excluded.status, "
            "  updated_at = CURRENT_TIMESTAMP",
            (
                tenant.tenant_id,
                tenant.tenant_name,
                tenant.status,
                tenant.created_at.isoformat()
                if isinstance(tenant.created_at, datetime)
                else str(tenant.created_at),
                datetime.now().isoformat(),
            ),
        )
        return tenant

    def get_tenant(self, tenant_id: str) -> Tenant | None:
        from datetime import datetime

        row = self._engine.query_one("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,))
        if not row:
            return None
        return Tenant(
            tenant_id=row["tenant_id"],
            tenant_name=row["tenant_name"],
            status=row["status"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def list_tenants(self) -> list[Tenant]:
        from datetime import datetime

        rows = self._engine.query("SELECT * FROM tenants ORDER BY created_at")
        return [
            Tenant(
                tenant_id=row["tenant_id"],
                tenant_name=row["tenant_name"],
                status=row["status"],
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]


@dataclass
class InMemoryBrandRepository:
    _brands: dict[str, Brand] = field(default_factory=dict)

    def save_brand(self, brand: Brand) -> Brand:
        self._brands[brand.brand_id] = brand
        return brand

    def get_brand(self, brand_id: str) -> Brand | None:
        return self._brands.get(brand_id)

    def list_brands(self) -> list[Brand]:
        return list(self._brands.values())


class DurableBrandRepository:
    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine

    def save_brand(self, brand: Brand) -> Brand:
        self._engine.execute(
            "INSERT INTO brands (brand_id, tenant_id, brand_code, brand_name, brand_type, brand_capture_group, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT(brand_id) DO UPDATE SET "
            "  tenant_id = excluded.tenant_id, "
            "  brand_code = excluded.brand_code, "
            "  brand_name = excluded.brand_name, "
            "  brand_type = excluded.brand_type, "
            "  brand_capture_group = excluded.brand_capture_group, "
            "  status = excluded.status, "
            "  updated_at = CURRENT_TIMESTAMP",
            (
                brand.brand_id,
                brand.tenant_id,
                brand.brand_code,
                brand.brand_name,
                brand.brand_type,
                brand.brand_capture_group,
                brand.status,
            ),
        )
        return brand

    def get_brand(self, brand_id: str) -> Brand | None:
        row = self._engine.query_one("SELECT * FROM brands WHERE brand_id = ?", (brand_id,))
        if not row:
            return None
        return Brand(
            brand_id=row["brand_id"],
            tenant_id=row["tenant_id"],
            brand_code=row["brand_code"],
            brand_name=row["brand_name"],
            brand_type=row["brand_type"],
            brand_capture_group=row["brand_capture_group"] or "",
            status=row["status"],
        )

    def list_brands(self) -> list[Brand]:
        rows = self._engine.query("SELECT * FROM brands")
        return [
            Brand(
                brand_id=row["brand_id"],
                tenant_id=row["tenant_id"],
                brand_code=row["brand_code"],
                brand_name=row["brand_name"],
                brand_type=row["brand_type"],
                brand_capture_group=row["brand_capture_group"] or "",
                status=row["status"],
            )
            for row in rows
        ]


@dataclass
class InMemoryManualCorrectionRepository:
    _corrections: dict[str, ManualCorrection] = field(default_factory=dict)

    def record_correction(
        self, correction: ManualCorrection, *, decision_card_json: str | None = None
    ) -> ManualCorrection:
        self._corrections[correction.correction_id] = correction
        return correction

    def delete_correction(self, correction_id: str) -> None:
        self._corrections.pop(correction_id, None)

    def get_correction(self, correction_id: str) -> ManualCorrection | None:
        return self._corrections.get(correction_id)

    def list_corrections(
        self,
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[ManualCorrection]:
        results = list(self._corrections.values())
        if entity_type:
            results = [c for c in results if c.entity_type == entity_type]
        if entity_id:
            results = [c for c in results if c.entity_id == entity_id]
        if tenant_id:
            results = [c for c in results if c.tenant_id == tenant_id]
        return sorted(results, key=lambda c: c.occurred_at, reverse=True)


class DurableManualCorrectionRepository:
    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine
        self._ensure_table()

    def _ensure_table(self) -> None:
        if _requires_tenant_scope(self._engine):
            return
        with self._engine.lock:
            self._engine.execute(
                "CREATE TABLE IF NOT EXISTS durable_manual_corrections ("
                "  correction_id TEXT PRIMARY KEY,"
                "  entity_type TEXT NOT NULL,"
                "  entity_id TEXT NOT NULL,"
                "  tenant_id TEXT NOT NULL,"
                "  field_name TEXT NOT NULL,"
                "  old_value_json TEXT NOT NULL,"
                "  new_value_json TEXT NOT NULL,"
                "  reason TEXT NOT NULL,"
                "  actor_id TEXT NOT NULL,"
                "  occurred_at TEXT NOT NULL,"
                "  source_revision INTEGER NOT NULL DEFAULT 1,"
                "  applied_revision INTEGER NOT NULL DEFAULT 2,"
                "  status TEXT NOT NULL DEFAULT 'applied',"
                "  correlation_id TEXT,"
                "  decision_card_json TEXT,"
                "  audit_event_id TEXT,"
                "  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,"
                "  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"
                ")"
            )

    def record_correction(
        self, correction: ManualCorrection, *, decision_card_json: str | None = None
    ) -> ManualCorrection:
        postgres = _requires_tenant_scope(self._engine)
        table = "odp_runtime.durable_manual_corrections" if postgres else "durable_manual_corrections"
        occurred_at_val = (
            correction.occurred_at.isoformat()
            if isinstance(correction.occurred_at, datetime)
            else str(correction.occurred_at)
        )
        self._engine.execute(
            f"INSERT INTO {table} ("
            "  correction_id, entity_type, entity_id, tenant_id, field_name, "
            "  old_value_json, new_value_json, reason, actor_id, occurred_at, "
            "  source_revision, applied_revision, status, correlation_id, "
            "  decision_card_json, audit_event_id, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT (correction_id) DO UPDATE SET "
            "  status = excluded.status, "
            "  updated_at = CURRENT_TIMESTAMP",  # nosec B608
            (
                correction.correction_id,
                correction.entity_type,
                correction.entity_id,
                correction.tenant_id,
                correction.field_name,
                json.dumps(correction.old_value, default=str),
                json.dumps(correction.new_value, default=str),
                correction.reason,
                correction.actor_id,
                occurred_at_val,
                correction.source_revision,
                correction.applied_revision,
                correction.status,
                correction.correlation_id,
                decision_card_json or "",
                correction.audit_event_id,
            ),
        )
        return correction

    def delete_correction(self, correction_id: str) -> None:
        postgres = _requires_tenant_scope(self._engine)
        table = "odp_runtime.durable_manual_corrections" if postgres else "durable_manual_corrections"
        with self._engine.lock:
            self._engine.execute(
                f"DELETE FROM {table} WHERE correction_id = ?",  # nosec B608
                (correction_id,),
            )

    def get_correction(self, correction_id: str) -> ManualCorrection | None:
        postgres = _requires_tenant_scope(self._engine)
        table = "odp_runtime.durable_manual_corrections" if postgres else "durable_manual_corrections"
        row = self._engine.query_one(
            f"SELECT * FROM {table} WHERE correction_id = ?",  # nosec B608
            (correction_id,),
        )
        if not row:
            return None
        return self._row_to_correction(row)

    def list_corrections(
        self,
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[ManualCorrection]:
        postgres = _requires_tenant_scope(self._engine)
        table = "odp_runtime.durable_manual_corrections" if postgres else "durable_manual_corrections"
        query = f"SELECT * FROM {table} WHERE 1=1"  # nosec B608
        params: list[Any] = []
        if entity_type:
            query += " AND entity_type = ?"
            params.append(entity_type)
        if entity_id:
            query += " AND entity_id = ?"
            params.append(entity_id)
        if tenant_id:
            query += " AND tenant_id = ?"
            params.append(tenant_id)
        query += " ORDER BY occurred_at DESC, applied_revision DESC"
        rows = self._engine.query(query, tuple(params))
        return [self._row_to_correction(row) for row in rows]

    def _row_to_correction(self, row: Any) -> ManualCorrection:
        occurred_at = row["occurred_at"]
        if isinstance(occurred_at, str):
            occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
        old_val = json.loads(row["old_value_json"]) if row["old_value_json"] else None
        new_val = json.loads(row["new_value_json"]) if row["new_value_json"] else None
        decision_card_json = row["decision_card_json"] or ""
        card_hash = ""
        if decision_card_json:
            try:
                card_data = json.loads(decision_card_json)
                if isinstance(card_data, dict) and "card_hash" in card_data:
                    card_hash = str(card_data["card_hash"])
                elif isinstance(card_data, dict):
                    card_data_clean = dict(card_data)
                    card_data_clean.pop("card_hash", None)
                    encoded = json.dumps(
                        card_data_clean, sort_keys=True, separators=(",", ":"), default=str
                    )
                    card_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                else:
                    card_hash = hashlib.sha256(decision_card_json.encode("utf-8")).hexdigest()
            except Exception:
                card_hash = hashlib.sha256(decision_card_json.encode("utf-8")).hexdigest()
        return ManualCorrection(
            correction_id=row["correction_id"],
            entity_type=row["entity_type"],
            entity_id=row["entity_id"],
            tenant_id=row["tenant_id"],
            field_name=row["field_name"],
            old_value=old_val,
            new_value=new_val,
            reason=row["reason"],
            actor_id=row["actor_id"],
            occurred_at=occurred_at,
            source_revision=int(row["source_revision"]),
            applied_revision=int(row["applied_revision"]),
            status=row["status"],
            correlation_id=row["correlation_id"] or "",
            decision_card_hash=card_hash,
            audit_event_id=row["audit_event_id"] or "",
        )


# Canonical AddressLocation fields a manual correction can move. The
# before/after snapshot has to cover all of them rather than only the fields the
# caller named: applying a correction preserves omitted fields (including
# geocode_precision and geocode_confidence) and derives h3 cells when coordinates
# move, so snapshots must capture the full moved state for rollback fidelity.
_CORRECTABLE_ADDRESS_FIELDS: tuple[str, ...] = (
    "raw_address",
    "normalized_address",
    "city",
    "district",
    "village",
    "road",
    "latitude",
    "longitude",
    "geocode_precision",
    "geocode_confidence",
    "h3_res_8",
    "h3_res_9",
    "h3_res_10",
)


def _build_corrected_address(
    existing: AddressLocation, updates: dict[str, Any]
) -> AddressLocation:
    """Return ``existing`` with ``updates`` applied and derived fields refreshed.

    Shared by the in-memory and durable repositories so the two write paths
    cannot drift apart on which fields a correction touches.
    """
    if "latitude" in updates:
        new_lat = float(updates["latitude"]) if updates["latitude"] is not None else None
    else:
        new_lat = float(existing.latitude) if existing.latitude is not None else None

    if "longitude" in updates:
        new_lng = float(updates["longitude"]) if updates["longitude"] is not None else None
    else:
        new_lng = float(existing.longitude) if existing.longitude is not None else None

    h3_res_8 = existing.h3_res_8
    h3_res_9 = existing.h3_res_9
    h3_res_10 = existing.h3_res_10
    if "latitude" in updates or "longitude" in updates:
        if new_lat is not None and new_lng is not None:
            try:
                import h3

                h3_res_8 = h3.latlng_to_cell(new_lat, new_lng, 8)
                h3_res_9 = h3.latlng_to_cell(new_lat, new_lng, 9)
                h3_res_10 = h3.latlng_to_cell(new_lat, new_lng, 10)
            except Exception:
                pass
        else:
            h3_res_8 = ""
            h3_res_9 = ""
            h3_res_10 = ""

    if "geocode_precision" in updates:
        new_precision = (
            str(updates["geocode_precision"])
            if updates["geocode_precision"] is not None
            else None
        )
    else:
        new_precision = existing.geocode_precision

    if "geocode_confidence" in updates:
        new_confidence = (
            float(updates["geocode_confidence"])
            if updates["geocode_confidence"] is not None
            else None
        )
    else:
        new_confidence = (
            float(existing.geocode_confidence)
            if existing.geocode_confidence is not None
            else None
        )

    return AddressLocation(
        address_id=existing.address_id,
        raw_address=updates.get("raw_address", existing.raw_address),
        normalized_address=updates.get("normalized_address", existing.normalized_address),
        city=updates.get("city", existing.city),
        district=updates.get("district", existing.district),
        village=updates.get("village", existing.village),
        road=updates.get("road", existing.road),
        latitude=new_lat,
        longitude=new_lng,
        geocode_precision=new_precision,
        geocode_confidence=new_confidence,
        h3_res_8=h3_res_8,
        h3_res_9=h3_res_9,
        h3_res_10=h3_res_10,
        manual_override_flag=True,
        tenant_id=existing.tenant_id,
        revision=existing.revision + 1,
    )


def _correction_snapshots(
    before: AddressLocation, after: AddressLocation, updates: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the self-contained ``old_value`` / ``new_value`` pair for a write.

    Covers the requested fields plus every other canonical field the write
    actually moved, so ``old_value`` alone is enough to reconstruct the
    pre-correction record.
    """
    old_value: dict[str, Any] = {
        "manual_override_flag": before.manual_override_flag,
        "revision": before.revision,
    }
    new_value: dict[str, Any] = {
        "manual_override_flag": after.manual_override_flag,
        "revision": after.revision,
    }
    for name in _CORRECTABLE_ADDRESS_FIELDS:
        old = getattr(before, name)
        new = getattr(after, name)
        if name in updates or old != new:
            old_value[name] = old
            new_value[name] = new
    return old_value, new_value


def _restore_from_snapshot(
    existing: AddressLocation,
    old_value: dict[str, Any],
    *,
    new_revision: int,
    manual_override_flag: bool,
) -> AddressLocation:
    """Rebuild the pre-correction record from a correction's ``old_value``.

    Snapshots written before ``_correction_snapshots`` may omit fields; those
    fall back to the current record, and missing h3 cells are recomputed from
    the restored coordinates so a cell can never disagree with its lat/lng.
    """
    restored: dict[str, Any] = {}
    for name in _CORRECTABLE_ADDRESS_FIELDS:
        restored[name] = old_value.get(name, getattr(existing, name))
    restored["latitude"] = (
        float(restored["latitude"]) if restored["latitude"] is not None else None
    )
    restored["longitude"] = (
        float(restored["longitude"]) if restored["longitude"] is not None else None
    )
    restored["geocode_confidence"] = (
        float(restored["geocode_confidence"])
        if restored["geocode_confidence"] is not None
        else None
    )
    if restored.get("geocode_precision") is not None:
        restored["geocode_precision"] = str(restored["geocode_precision"])

    coords_moved = (restored["latitude"], restored["longitude"]) != (
        existing.latitude,
        existing.longitude,
    )
    missing_cells = [
        name
        for name in ("h3_res_8", "h3_res_9", "h3_res_10")
        if name not in old_value
    ]
    if missing_cells and coords_moved:
        if restored["latitude"] is not None and restored["longitude"] is not None:
            try:
                import h3

                for name in missing_cells:
                    resolution = int(name.rsplit("_", 1)[1])
                    restored[name] = h3.latlng_to_cell(
                        restored["latitude"], restored["longitude"], resolution
                    )
            except Exception:
                pass
        else:
            for name in missing_cells:
                restored[name] = ""

    return AddressLocation(
        address_id=existing.address_id,
        manual_override_flag=manual_override_flag,
        tenant_id=existing.tenant_id,
        revision=new_revision,
        **restored,
    )


def _rollback_override_flag(
    old_value: dict[str, Any], other_applied: list[ManualCorrection]
) -> bool:
    """Decide the override flag a rollback restores.

    Rollback is top-of-stack only, so ``old_value`` is by construction the state
    immediately before this correction and is authoritative -- including for a
    record that was already flagged before any tracked correction existed.
    Corrections written before snapshots carried the flag fall back to whether
    any other correction is still applied.
    """
    flag = old_value.get("manual_override_flag")
    if flag is not None:
        return bool(flag)
    return len(other_applied) > 0


@dataclass
class InMemoryAddressLocationRepository:
    _addresses: dict[str, AddressLocation] = field(default_factory=dict)
    _corrections: InMemoryManualCorrectionRepository = field(
        default_factory=InMemoryManualCorrectionRepository
    )

    def save_address(self, address: AddressLocation) -> AddressLocation:
        self._addresses[address.address_id] = address
        return address

    def get_address(self, address_id: str) -> AddressLocation | None:
        return self._addresses.get(address_id)

    def list_addresses(self, tenant_id: str | None = None) -> list[AddressLocation]:
        results = list(self._addresses.values())
        if tenant_id:
            results = [a for a in results if (a.tenant_id or "") == tenant_id]
        return results

    def get_corrections(
        self, address_id: str, *, correction_repo: Any = None
    ) -> list[ManualCorrection]:
        repo = correction_repo or self._corrections
        return repo.list_corrections(entity_type="address_location", entity_id=address_id)

    def apply_correction(
        self,
        address_id: str,
        *,
        updates: dict[str, Any],
        reason: str,
        actor_id: str,
        tenant_id: str = "",
        expected_revision: int | None = None,
        correlation_id: str | None = None,
        risk_acknowledged: bool = False,
        audit_log: Any = None,
        correction_repo: Any = None,
    ) -> tuple[AddressLocation, ManualCorrection, DecisionCard]:
        if not actor_id or not actor_id.strip():
            raise InvalidCorrectionError("Authenticated actor_id is required")
        if not reason or len(reason.strip()) < 5:
            raise InvalidCorrectionError(
                "Correction reason is required and must be at least 5 characters"
            )

        existing = self.get_address(address_id)
        if existing is None:
            raise KeyError(f"AddressLocation {address_id} not found")

        req_tenant = tenant_id or ""
        _assert_tenant_scope(existing.tenant_id, req_tenant)

        if expected_revision is not None and existing.revision != expected_revision:
            raise StaleRevisionError(
                f"STALE_REVISION: expected revision {expected_revision} but current is {existing.revision}"
            )

        new_address = _build_corrected_address(existing, updates)
        new_revision = new_address.revision
        old_value, new_value = _correction_snapshots(existing, new_address, updates)

        correction_id = str(uuid4())
        audit_event_id = str(uuid4())
        corr_id = correlation_id or str(uuid4())
        now_dt = datetime.now(UTC)

        decision_card = DecisionCard(
            decision_id=f"dec-corr-{correction_id}",
            decision_type="MANUAL_CORRECTION",
            module="listing",
            title=f"Manual correction for address_location {address_id}",
            subject_ref=f"address_location:{address_id}",
            outcome="APPLIED",
            owner=actor_id,
            decided_at=now_dt,
            rationale=reason.strip(),
            input_snapshot_id=f"rev:{existing.revision}",
            audit_event_ids=(audit_event_id,),
            policy_refs=("ODP-INT-006:manual_correction",),
            evidence_refs=(f"correction:{correction_id}",),
            risk_flags=() if risk_acknowledged else ("MANUAL_OVERRIDE",),
            metrics={
                "old_value": old_value,
                "new_value": new_value,
                "fields": list(updates.keys()),
            },
        )

        correction = ManualCorrection(
            correction_id=correction_id,
            entity_type="address_location",
            entity_id=address_id,
            tenant_id=existing.tenant_id,
            field_name=",".join(updates.keys()),
            old_value=old_value,
            new_value=new_value,
            reason=reason.strip(),
            actor_id=actor_id,
            occurred_at=now_dt,
            source_revision=existing.revision,
            applied_revision=new_revision,
            status="applied",
            correlation_id=corr_id,
            decision_card_hash=decision_card.content_hash(),
            audit_event_id=audit_event_id,
        )

        repo = correction_repo or self._corrections
        try:
            repo.record_correction(
                correction, decision_card_json=json.dumps(decision_card.to_dict())
            )

            if audit_log is not None:
                audit_event = AuditEvent(
                    event_id=audit_event_id,
                    event_type="canonical.manual_correction",
                    actor=actor_id,
                    action="manual_override",
                    resource=f"address_location:{address_id}",
                    outcome="SUCCESS",
                    correlation_id=corr_id,
                    metadata={
                        "entity_type": "address_location",
                        "entity_id": address_id,
                        "tenant_id": existing.tenant_id,
                        "correction_id": correction_id,
                        "fields_updated": list(updates.keys()),
                        "old_value": old_value,
                        "new_value": new_value,
                        "reason": reason.strip(),
                        "source_revision": existing.revision,
                        "applied_revision": new_revision,
                        "decision_card": decision_card.to_dict(),
                    },
                    occurred_at=now_dt,
                )
                audit_log.record(audit_event)

            self.save_address(new_address)
        except Exception:
            if hasattr(repo, "delete_correction"):
                repo.delete_correction(correction_id)
            raise
        return new_address, correction, decision_card

    def rollback_correction(
        self,
        address_id: str,
        correction_id: str,
        *,
        reason: str,
        actor_id: str,
        tenant_id: str = "",
        expected_revision: int | None = None,
        correlation_id: str | None = None,
        audit_log: Any = None,
        correction_repo: Any = None,
    ) -> tuple[AddressLocation, ManualCorrection, DecisionCard]:
        if not actor_id or not actor_id.strip():
            raise InvalidCorrectionError("Authenticated actor_id is required")
        if not reason or len(reason.strip()) < 5:
            raise InvalidCorrectionError(
                "Rollback reason is required and must be at least 5 characters"
            )

        existing = self.get_address(address_id)
        if existing is None:
            raise KeyError(f"AddressLocation {address_id} not found")

        req_tenant = tenant_id or ""
        _assert_tenant_scope(existing.tenant_id, req_tenant)

        if expected_revision is not None and existing.revision != expected_revision:
            raise StaleRevisionError(
                f"STALE_REVISION: expected revision {expected_revision} but current is {existing.revision}"
            )

        repo = correction_repo or self._corrections
        correction = repo.get_correction(correction_id)
        if correction is None or correction.entity_id != address_id:
            raise KeyError(f"Correction {correction_id} not found for address {address_id}")

        _assert_tenant_scope(correction.tenant_id, req_tenant)

        if correction.status != "applied":
            raise ValueError(
                f"Correction {correction_id} is already in status {correction.status}"
            )

        all_corrections = repo.list_corrections(
            entity_type="address_location", entity_id=address_id
        )
        applied_corrections = [c for c in all_corrections if c.status == "applied"]
        if not applied_corrections:
            raise ValueError(f"No applied corrections found for address {address_id}")

        latest_applied = max(applied_corrections, key=lambda c: c.applied_revision)
        if correction.correction_id != latest_applied.correction_id:
            raise ValueError(
                f"ROLLBACK_ORDER_VIOLATION: Only latest applied correction '{latest_applied.correction_id}' (revision {latest_applied.applied_revision}) can be rolled back; '{correction_id}' is not top-of-stack."
            )

        old_val = correction.old_value or {}
        new_revision = existing.revision + 1

        other_applied = [
            c
            for c in repo.list_corrections(entity_type="address_location", entity_id=address_id)
            if c.correction_id != correction_id and c.status == "applied"
        ]
        manual_override_flag = _rollback_override_flag(old_val, other_applied)

        restored_address = _restore_from_snapshot(
            existing,
            old_val,
            new_revision=new_revision,
            manual_override_flag=manual_override_flag,
        )

        rollback_old_value, rollback_new_value = _correction_snapshots(
            existing, restored_address, old_val
        )

        audit_event_id = str(uuid4())
        corr_id = correlation_id or str(uuid4())
        now_dt = datetime.now(UTC)

        rollback_card = DecisionCard(
            decision_id=f"dec-rollback-{correction_id}",
            decision_type="MANUAL_CORRECTION_ROLLBACK",
            module="listing",
            title=f"Rollback manual correction {correction_id} for address_location {address_id}",
            subject_ref=f"address_location:{address_id}",
            outcome="ROLLED_BACK",
            owner=actor_id,
            decided_at=now_dt,
            rationale=reason.strip(),
            input_snapshot_id=f"rev:{existing.revision}",
            audit_event_ids=(audit_event_id,),
            policy_refs=("ODP-INT-006:manual_correction_rollback",),
            evidence_refs=(f"correction:{correction_id}",),
            metrics={
                "old_value": rollback_old_value,
                "new_value": rollback_new_value,
                "restored_fields": list(old_val.keys()),
                "manual_override_flag": manual_override_flag,
            },
        )

        from dataclasses import replace

        updated_correction = replace(correction, status="rolled_back")
        try:
            repo.record_correction(
                updated_correction, decision_card_json=json.dumps(rollback_card.to_dict())
            )

            if audit_log is not None:
                audit_event = AuditEvent(
                    event_id=audit_event_id,
                    event_type="canonical.manual_correction_rollback",
                    actor=actor_id,
                    action="rollback_manual_override",
                    resource=f"address_location:{address_id}",
                    outcome="ROLLED_BACK",
                    correlation_id=corr_id,
                    metadata={
                        "entity_type": "address_location",
                        "entity_id": address_id,
                        "tenant_id": existing.tenant_id,
                        "correction_id": correction_id,
                        "old_value": rollback_old_value,
                        "new_value": rollback_new_value,
                        "restored_values": old_val,
                        "fields_updated": list(old_val.keys()),
                        "reason": reason.strip(),
                        "source_revision": existing.revision,
                        "applied_revision": new_revision,
                        "decision_card": rollback_card.to_dict(),
                    },
                    occurred_at=now_dt,
                )
                audit_log.record(audit_event)

            self.save_address(restored_address)
        except Exception:
            repo.record_correction(correction)
            raise
        return restored_address, updated_correction, rollback_card


class DurableAddressLocationRepository:
    def __init__(
        self,
        engine: SqliteEngine,
        *,
        correction_repo: DurableManualCorrectionRepository | None = None,
        audit_log: Any = None,
    ) -> None:
        self._engine = engine
        self._correction_repo = correction_repo or DurableManualCorrectionRepository(engine)
        self._audit_log = audit_log
        self._ensure_columns()

    def _ensure_columns(self) -> None:
        if _requires_tenant_scope(self._engine):
            return
        with self._engine.lock:
            existing = {
                row["name"]
                for row in self._engine.query("PRAGMA table_info(address_locations)")
            }
            if "tenant_id" not in existing:
                self._engine.execute("ALTER TABLE address_locations ADD COLUMN tenant_id TEXT")
            if "revision" not in existing:
                self._engine.execute(
                    "ALTER TABLE address_locations ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
                )

    def save_address(self, address: AddressLocation) -> AddressLocation:
        postgres = _requires_tenant_scope(self._engine)
        if postgres:
            if address.longitude is not None and address.latitude is not None:
                geom_expression = "ST_SetSRID(ST_MakePoint(?, ?), 4326)"
                geom_params: tuple[Any, ...] = (address.longitude, address.latitude)
            else:
                geom_expression = "CAST(NULL AS geometry)"
                geom_params = ()
        else:
            geom_expression = "?"
            geom_params = (address.raw_address,)
        self._engine.execute(
            "INSERT INTO address_locations ("
            "  address_id, raw_address, normalized_address, city, district, village, road, "
            "  latitude, longitude, geom, geocode_precision, geocode_confidence, "
            "  h3_res_8, h3_res_9, h3_res_10, manual_override_flag, tenant_id, revision, created_at, updated_at"
            f") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, {geom_expression}, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT(address_id) DO UPDATE SET "
            "  raw_address = excluded.raw_address, "
            "  normalized_address = excluded.normalized_address, "
            "  city = excluded.city, "
            "  district = excluded.district, "
            "  village = excluded.village, "
            "  road = excluded.road, "
            "  latitude = excluded.latitude, "
            "  longitude = excluded.longitude, "
            "  geom = excluded.geom, "
            "  geocode_precision = excluded.geocode_precision, "
            "  geocode_confidence = excluded.geocode_confidence, "
            "  h3_res_8 = excluded.h3_res_8, "
            "  h3_res_9 = excluded.h3_res_9, "
            "  h3_res_10 = excluded.h3_res_10, "
            "  manual_override_flag = excluded.manual_override_flag, "
            "  tenant_id = excluded.tenant_id, "
            "  revision = excluded.revision, "
            "  updated_at = CURRENT_TIMESTAMP",  # nosec B608
            (
                address.address_id,
                address.raw_address,
                address.normalized_address,
                address.city,
                address.district,
                address.village,
                address.road,
                address.latitude,
                address.longitude,
                *geom_params,
                address.geocode_precision,
                address.geocode_confidence,
                address.h3_res_8,
                address.h3_res_9,
                address.h3_res_10,
                bool(address.manual_override_flag),
                _nullable_tenant_id(address.tenant_id),
                address.revision,
            ),
        )
        return address

    def _claim_revision(
        self, address: AddressLocation, *, from_revision: int, tenant_id: str
    ) -> bool:
        """Move the row to ``address`` only while it still sits at ``from_revision``.

        ``engine.lock`` is a handle-local lock: two API processes, or two engines
        over the same database, each hold their own, so read-check-write is not
        atomic across writers and both would accept the same
        ``expected_revision``. Folding the revision bump into one conditional
        UPDATE pushes the compare-and-set down into the database, where the
        losing writer matches zero rows instead of silently overwriting the
        winner. Returns ``True`` only when this writer owns the new revision.

        ``tenant_id`` is matched but never assigned: a correction may move a
        record's contents, never its tenant.
        """
        postgres = _requires_tenant_scope(self._engine)
        if postgres:
            if address.longitude is not None and address.latitude is not None:
                geom_expression = "ST_SetSRID(ST_MakePoint(?, ?), 4326)"
                geom_params: tuple[Any, ...] = (address.longitude, address.latitude)
            else:
                geom_expression = "CAST(NULL AS geometry)"
                geom_params = ()
        else:
            geom_expression = "?"
            geom_params = (address.raw_address,)
        result = self._engine.execute(
            "UPDATE address_locations SET "
            "  raw_address = ?, normalized_address = ?, city = ?, district = ?, "
            "  village = ?, road = ?, latitude = ?, longitude = ?, "
            f"  geom = {geom_expression}, "
            "  geocode_precision = ?, geocode_confidence = ?, "
            "  h3_res_8 = ?, h3_res_9 = ?, h3_res_10 = ?, "
            "  manual_override_flag = ?, revision = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE address_id = ? AND revision = ? AND tenant_id = ?",  # nosec B608
            (
                address.raw_address,
                address.normalized_address,
                address.city,
                address.district,
                address.village,
                address.road,
                address.latitude,
                address.longitude,
                *geom_params,
                address.geocode_precision,
                address.geocode_confidence,
                address.h3_res_8,
                address.h3_res_9,
                address.h3_res_10,
                bool(address.manual_override_flag),
                address.revision,
                address.address_id,
                from_revision,
                tenant_id,
            ),
        )
        return int(getattr(result, "rowcount", 0)) == 1

    @contextmanager
    def _compensate_claim_on_failure(
        self,
        previous: AddressLocation,
        claimed: AddressLocation,
        *,
        repo: Any = None,
        correction_id: str | None = None,
    ) -> Iterator[None]:
        """Undo an already-claimed revision if its correction/audit writes fail.

        The revision is claimed before the correction record and audit event so
        a writer that loses the race leaves nothing behind. If writing the correction
        or recording the audit event fails, we compensate by restoring the address row
        to ``previous`` and deleting the un-audited correction record.
        """
        try:
            yield
        except Exception:
            self._claim_revision(
                previous,
                from_revision=claimed.revision,
                tenant_id=previous.tenant_id,
            )
            if repo is not None and correction_id is not None:
                try:
                    if hasattr(repo, "delete_correction"):
                        repo.delete_correction(correction_id)
                except Exception:
                    pass
            raise

    @contextmanager
    def _compensate_rollback_on_failure(
        self,
        previous: AddressLocation,
        claimed: AddressLocation,
        *,
        repo: Any = None,
        original_correction: ManualCorrection | None = None,
    ) -> Iterator[None]:
        """Undo an already-claimed rollback revision if its correction/audit writes fail."""
        try:
            yield
        except Exception:
            self._claim_revision(
                previous,
                from_revision=claimed.revision,
                tenant_id=previous.tenant_id,
            )
            if repo is not None and original_correction is not None:
                try:
                    repo.record_correction(original_correction)
                except Exception:
                    pass
            raise

    def get_address(self, address_id: str) -> AddressLocation | None:
        row = self._engine.query_one(
            "SELECT * FROM address_locations WHERE address_id = ?", (address_id,)
        )
        if not row:
            return None
        return self._row_to_address(row)

    def list_addresses(self, tenant_id: str | None = None) -> list[AddressLocation]:
        if tenant_id:
            rows = self._engine.query(
                "SELECT * FROM address_locations WHERE tenant_id = ?",
                (tenant_id,),
            )
        else:
            rows = self._engine.query("SELECT * FROM address_locations")
        return [self._row_to_address(row) for row in rows]

    def _row_to_address(self, row: Any) -> AddressLocation:
        tenant_id = str(row["tenant_id"] or "") if "tenant_id" in row.keys() else ""
        revision = int(row["revision"] or 1) if "revision" in row.keys() else 1
        return AddressLocation(
            address_id=row["address_id"],
            raw_address=row["raw_address"],
            normalized_address=row["normalized_address"] or "",
            city=row["city"] or "",
            district=row["district"] or "",
            village=row["village"] or "",
            road=row["road"] or "",
            latitude=float(row["latitude"]) if row["latitude"] is not None else None,
            longitude=float(row["longitude"]) if row["longitude"] is not None else None,
            geocode_precision=row["geocode_precision"] if row["geocode_precision"] is not None else "manual",
            geocode_confidence=float(row["geocode_confidence"])
            if row["geocode_confidence"] is not None
            else None,
            h3_res_8=row["h3_res_8"] or "",
            h3_res_9=row["h3_res_9"] or "",
            h3_res_10=row["h3_res_10"] or "",
            manual_override_flag=bool(row["manual_override_flag"]),
            tenant_id=tenant_id,
            revision=revision,
        )

    def get_corrections(
        self, address_id: str, *, correction_repo: Any = None
    ) -> list[ManualCorrection]:
        repo = correction_repo or self._correction_repo
        return repo.list_corrections(entity_type="address_location", entity_id=address_id)

    def apply_correction(
        self,
        address_id: str,
        *,
        updates: dict[str, Any],
        reason: str,
        actor_id: str,
        tenant_id: str = "",
        expected_revision: int | None = None,
        correlation_id: str | None = None,
        risk_acknowledged: bool = False,
        audit_log: Any = None,
        correction_repo: Any = None,
    ) -> tuple[AddressLocation, ManualCorrection, DecisionCard]:
        if not actor_id or not actor_id.strip():
            raise InvalidCorrectionError("Authenticated actor_id is required")
        if not reason or len(reason.strip()) < 5:
            raise InvalidCorrectionError(
                "Correction reason is required and must be at least 5 characters"
            )

        with self._engine.lock:
            existing = self.get_address(address_id)
            if existing is None:
                raise KeyError(f"AddressLocation {address_id} not found")

            req_tenant = tenant_id or ""
            _assert_tenant_scope(existing.tenant_id, req_tenant)

            if expected_revision is not None and existing.revision != expected_revision:
                raise StaleRevisionError(
                    f"STALE_REVISION: expected revision {expected_revision} but current is {existing.revision}"
                )

            new_address = _build_corrected_address(existing, updates)
            new_revision = new_address.revision
            old_value, new_value = _correction_snapshots(existing, new_address, updates)

            # Claim the revision in the database before writing any audit or
            # correction record, so a writer that lost the race leaves no trail
            # of a correction it never actually applied.
            if not self._claim_revision(
                new_address,
                from_revision=existing.revision,
                tenant_id=existing.tenant_id,
            ):
                raise StaleRevisionError(
                    f"STALE_REVISION: address_location {address_id} moved past revision "
                    f"{existing.revision} before this correction could be applied"
                )

            correction_id = str(uuid4())
            audit_event_id = str(uuid4())
            corr_id = correlation_id or str(uuid4())
            now_dt = datetime.now(UTC)

            decision_card = DecisionCard(
                decision_id=f"dec-corr-{correction_id}",
                decision_type="MANUAL_CORRECTION",
                module="listing",
                title=f"Manual correction for address_location {address_id}",
                subject_ref=f"address_location:{address_id}",
                outcome="APPLIED",
                owner=actor_id,
                decided_at=now_dt,
                rationale=reason.strip(),
                input_snapshot_id=f"rev:{existing.revision}",
                audit_event_ids=(audit_event_id,),
                policy_refs=("ODP-INT-006:manual_correction",),
                evidence_refs=(f"correction:{correction_id}",),
                risk_flags=() if risk_acknowledged else ("MANUAL_OVERRIDE",),
                metrics={
                    "old_value": old_value,
                    "new_value": new_value,
                    "fields": list(updates.keys()),
                },
            )

            correction = ManualCorrection(
                correction_id=correction_id,
                entity_type="address_location",
                entity_id=address_id,
                tenant_id=existing.tenant_id,
                field_name=",".join(updates.keys()),
                old_value=old_value,
                new_value=new_value,
                reason=reason.strip(),
                actor_id=actor_id,
                occurred_at=now_dt,
                source_revision=existing.revision,
                applied_revision=new_revision,
                status="applied",
                correlation_id=corr_id,
                decision_card_hash=decision_card.content_hash(),
                audit_event_id=audit_event_id,
            )

            repo = correction_repo or self._correction_repo
            active_audit_log = audit_log or self._audit_log
            with self._compensate_claim_on_failure(
                existing, new_address, repo=repo, correction_id=correction_id
            ):
                repo.record_correction(
                    correction, decision_card_json=json.dumps(decision_card.to_dict())
                )

                if active_audit_log is not None:
                    audit_event = AuditEvent(
                        event_id=audit_event_id,
                        event_type="canonical.manual_correction",
                        actor=actor_id,
                        action="manual_override",
                        resource=f"address_location:{address_id}",
                        outcome="SUCCESS",
                        correlation_id=corr_id,
                        metadata={
                            "entity_type": "address_location",
                            "entity_id": address_id,
                            "tenant_id": existing.tenant_id,
                            "correction_id": correction_id,
                            "fields_updated": list(updates.keys()),
                            "old_value": old_value,
                            "new_value": new_value,
                            "reason": reason.strip(),
                            "source_revision": existing.revision,
                            "applied_revision": new_revision,
                            "decision_card": decision_card.to_dict(),
                        },
                        occurred_at=now_dt,
                    )
                    active_audit_log.record(audit_event)

            return new_address, correction, decision_card

    def rollback_correction(
        self,
        address_id: str,
        correction_id: str,
        *,
        reason: str,
        actor_id: str,
        tenant_id: str = "",
        expected_revision: int | None = None,
        correlation_id: str | None = None,
        audit_log: Any = None,
        correction_repo: Any = None,
    ) -> tuple[AddressLocation, ManualCorrection, DecisionCard]:
        if not actor_id or not actor_id.strip():
            raise InvalidCorrectionError("Authenticated actor_id is required")
        if not reason or len(reason.strip()) < 5:
            raise InvalidCorrectionError(
                "Rollback reason is required and must be at least 5 characters"
            )

        with self._engine.lock:
            existing = self.get_address(address_id)
            if existing is None:
                raise KeyError(f"AddressLocation {address_id} not found")

            req_tenant = tenant_id or ""
            _assert_tenant_scope(existing.tenant_id, req_tenant)

            if expected_revision is not None and existing.revision != expected_revision:
                raise StaleRevisionError(
                    f"STALE_REVISION: expected revision {expected_revision} but current is {existing.revision}"
                )

            repo = correction_repo or self._correction_repo
            correction = repo.get_correction(correction_id)
            if correction is None or correction.entity_id != address_id:
                raise KeyError(f"Correction {correction_id} not found for address {address_id}")

            _assert_tenant_scope(correction.tenant_id, req_tenant)

            if correction.status != "applied":
                raise ValueError(
                    f"Correction {correction_id} is already in status {correction.status}"
                )

            all_corrections = repo.list_corrections(
                entity_type="address_location", entity_id=address_id
            )
            applied_corrections = [c for c in all_corrections if c.status == "applied"]
            if not applied_corrections:
                raise ValueError(f"No applied corrections found for address {address_id}")

            latest_applied = max(applied_corrections, key=lambda c: c.applied_revision)
            if correction.correction_id != latest_applied.correction_id:
                raise ValueError(
                    f"ROLLBACK_ORDER_VIOLATION: Only latest applied correction '{latest_applied.correction_id}' (revision {latest_applied.applied_revision}) can be rolled back; '{correction_id}' is not top-of-stack."
                )

            old_val = correction.old_value or {}
            new_revision = existing.revision + 1

            other_applied = [
                c
                for c in repo.list_corrections(entity_type="address_location", entity_id=address_id)
                if c.correction_id != correction_id and c.status == "applied"
            ]
            manual_override_flag = _rollback_override_flag(old_val, other_applied)

            restored_address = _restore_from_snapshot(
                existing,
                old_val,
                new_revision=new_revision,
                manual_override_flag=manual_override_flag,
            )

            rollback_old_value, rollback_new_value = _correction_snapshots(
                existing, restored_address, old_val
            )

            # Same compare-and-set as apply_correction: a rollback that raced a
            # concurrent write must not rewind the winner's revision.
            if not self._claim_revision(
                restored_address,
                from_revision=existing.revision,
                tenant_id=existing.tenant_id,
            ):
                raise StaleRevisionError(
                    f"STALE_REVISION: address_location {address_id} moved past revision "
                    f"{existing.revision} before this rollback could be applied"
                )

            audit_event_id = str(uuid4())
            corr_id = correlation_id or str(uuid4())
            now_dt = datetime.now(UTC)

            rollback_card = DecisionCard(
                decision_id=f"dec-rollback-{correction_id}",
                decision_type="MANUAL_CORRECTION_ROLLBACK",
                module="listing",
                title=f"Rollback manual correction {correction_id} for address_location {address_id}",
                subject_ref=f"address_location:{address_id}",
                outcome="ROLLED_BACK",
                owner=actor_id,
                decided_at=now_dt,
                rationale=reason.strip(),
                input_snapshot_id=f"rev:{existing.revision}",
                audit_event_ids=(audit_event_id,),
                policy_refs=("ODP-INT-006:manual_correction_rollback",),
                evidence_refs=(f"correction:{correction_id}",),
                metrics={
                    "old_value": rollback_old_value,
                    "new_value": rollback_new_value,
                    "restored_fields": list(old_val.keys()),
                    "manual_override_flag": manual_override_flag,
                },
            )

            from dataclasses import replace

            updated_correction = replace(correction, status="rolled_back")
            repo = correction_repo or self._correction_repo
            active_audit_log = audit_log or self._audit_log
            with self._compensate_rollback_on_failure(
                existing, restored_address, repo=repo, original_correction=correction
            ):
                repo.record_correction(
                    updated_correction, decision_card_json=json.dumps(rollback_card.to_dict())
                )

                if active_audit_log is not None:
                    audit_event = AuditEvent(
                        event_id=audit_event_id,
                        event_type="canonical.manual_correction_rollback",
                        actor=actor_id,
                        action="rollback_manual_override",
                        resource=f"address_location:{address_id}",
                        outcome="ROLLED_BACK",
                        correlation_id=corr_id,
                        metadata={
                            "entity_type": "address_location",
                            "entity_id": address_id,
                            "tenant_id": existing.tenant_id,
                            "correction_id": correction_id,
                            "old_value": rollback_old_value,
                            "new_value": rollback_new_value,
                            "restored_values": old_val,
                            "fields_updated": list(old_val.keys()),
                            "reason": reason.strip(),
                            "source_revision": existing.revision,
                            "applied_revision": new_revision,
                            "decision_card": rollback_card.to_dict(),
                        },
                        occurred_at=now_dt,
                    )
                    active_audit_log.record(audit_event)

            return restored_address, updated_correction, rollback_card


@dataclass
class InMemoryStoreRepository:
    _stores: dict[str, Store] = field(default_factory=dict)

    def save_store(self, store: Store) -> Store:
        self._stores[store.store_id] = store
        return store

    def get_store(self, store_id: str) -> Store | None:
        return self._stores.get(store_id)

    def list_stores(
        self,
        *,
        tenant_id: str | None = None,
        brand_ids: tuple[str, ...] = (),
        region_codes: tuple[str, ...] = (),
        store_ids: tuple[str, ...] = (),
    ) -> list[Store]:
        stores = list(self._stores.values())
        if tenant_id:
            stores = [store for store in stores if store.tenant_id == tenant_id]
        if brand_ids:
            stores = [store for store in stores if store.brand_id in brand_ids]
        if region_codes:
            stores = [store for store in stores if store.region_code in region_codes]
        if store_ids:
            stores = [store for store in stores if store.store_id in store_ids]
        return stores


class DurableStoreRepository:
    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine

    def save_store(self, store: Store) -> Store:
        from datetime import date, datetime, time

        opened_on = (
            store.opened_on.isoformat() if isinstance(store.opened_on, date) else store.opened_on
        )
        closed_on = (
            store.closed_on.isoformat() if isinstance(store.closed_on, date) else store.closed_on
        )
        service_start_time = (
            store.service_start_time.isoformat()
            if isinstance(store.service_start_time, time)
            else store.service_start_time
        )
        service_end_time = (
            store.service_end_time.isoformat()
            if isinstance(store.service_end_time, time)
            else store.service_end_time
        )
        effective_from = (
            store.effective_from.isoformat()
            if isinstance(store.effective_from, datetime)
            else store.effective_from
        )
        effective_to = (
            store.effective_to.isoformat()
            if isinstance(store.effective_to, datetime)
            else store.effective_to
        )

        self._engine.execute(
            "INSERT INTO stores ("
            "  store_id, tenant_id, brand_id, source_store_id, store_name, store_status, "
            "  ownership_type, store_format_code, opened_on, closed_on, address_id, region_code, "
            "  service_start_time, service_end_time, effective_from, effective_to, is_current, "
            "  created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT(store_id) DO UPDATE SET "
            "  tenant_id = excluded.tenant_id, "
            "  brand_id = excluded.brand_id, "
            "  source_store_id = excluded.source_store_id, "
            "  store_name = excluded.store_name, "
            "  store_status = excluded.store_status, "
            "  ownership_type = excluded.ownership_type, "
            "  store_format_code = excluded.store_format_code, "
            "  opened_on = excluded.opened_on, "
            "  closed_on = excluded.closed_on, "
            "  address_id = excluded.address_id, "
            "  region_code = excluded.region_code, "
            "  service_start_time = excluded.service_start_time, "
            "  service_end_time = excluded.service_end_time, "
            "  effective_from = excluded.effective_from, "
            "  effective_to = excluded.effective_to, "
            "  is_current = excluded.is_current, "
            "  updated_at = CURRENT_TIMESTAMP",
            (
                store.store_id,
                store.tenant_id,
                store.brand_id,
                store.source_store_id,
                store.store_name,
                store.store_status,
                store.ownership_type,
                store.store_format_code,
                opened_on,
                closed_on,
                store.address_id,
                store.region_code,
                service_start_time,
                service_end_time,
                effective_from,
                effective_to,
                bool(store.is_current),
            ),
        )
        return store

    def get_store(self, store_id: str) -> Store | None:
        from datetime import date, datetime, time

        row = self._engine.query_one("SELECT * FROM stores WHERE store_id = ?", (store_id,))
        if not row:
            return None
        return Store(
            store_id=row["store_id"],
            tenant_id=row["tenant_id"],
            brand_id=row["brand_id"],
            source_store_id=row["source_store_id"] or "",
            store_name=row["store_name"],
            store_status=row["store_status"],
            ownership_type=row["ownership_type"],
            store_format_code=row["store_format_code"] or "",
            opened_on=date.fromisoformat(row["opened_on"]) if row["opened_on"] else None,
            closed_on=date.fromisoformat(row["closed_on"]) if row["closed_on"] else None,
            address_id=row["address_id"] or "",
            region_code=row["region_code"] or "",
            service_start_time=time.fromisoformat(row["service_start_time"]),
            service_end_time=time.fromisoformat(row["service_end_time"]),
            effective_from=datetime.fromisoformat(row["effective_from"]),
            effective_to=datetime.fromisoformat(row["effective_to"]),
            is_current=bool(row["is_current"]),
        )

    def list_stores(
        self,
        *,
        tenant_id: str | None = None,
        brand_ids: tuple[str, ...] = (),
        region_codes: tuple[str, ...] = (),
        store_ids: tuple[str, ...] = (),
    ) -> list[Store]:
        from datetime import date, datetime, time

        tenant_id = _require_tenant_scope(self._engine, tenant_id)
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        _append_in_filter(clauses, params, "brand_id", brand_ids)
        _append_in_filter(clauses, params, "region_code", region_codes)
        _append_in_filter(clauses, params, "store_id", store_ids)
        where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        # where_clause contains only fixed column predicates from this method.
        rows = self._engine.query(
            f"SELECT * FROM stores{where_clause} ORDER BY store_id",  # nosec B608
            tuple(params),
        )
        return [
            Store(
                store_id=row["store_id"],
                tenant_id=row["tenant_id"],
                brand_id=row["brand_id"],
                source_store_id=row["source_store_id"] or "",
                store_name=row["store_name"],
                store_status=row["store_status"],
                ownership_type=row["ownership_type"],
                store_format_code=row["store_format_code"] or "",
                opened_on=date.fromisoformat(row["opened_on"]) if row["opened_on"] else None,
                closed_on=date.fromisoformat(row["closed_on"]) if row["closed_on"] else None,
                address_id=row["address_id"] or "",
                region_code=row["region_code"] or "",
                service_start_time=time.fromisoformat(row["service_start_time"]),
                service_end_time=time.fromisoformat(row["service_end_time"]),
                effective_from=datetime.fromisoformat(row["effective_from"]),
                effective_to=datetime.fromisoformat(row["effective_to"]),
                is_current=bool(row["is_current"]),
            )
            for row in rows
        ]


@dataclass
class InMemoryMachineRepository:
    _machines: dict[str, Machine] = field(default_factory=dict)

    def save_machine(self, machine: Machine) -> Machine:
        self._machines[machine.machine_id] = machine
        return machine

    def get_machine(self, machine_id: str) -> Machine | None:
        return self._machines.get(machine_id)

    def list_machines(self) -> list[Machine]:
        return list(self._machines.values())


class DurableMachineRepository:
    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine

    def save_machine(self, machine: Machine) -> Machine:
        from datetime import date, datetime

        installed_on = (
            machine.installed_on.isoformat()
            if isinstance(machine.installed_on, date)
            else machine.installed_on
        )
        removed_on = (
            machine.removed_on.isoformat()
            if isinstance(machine.removed_on, date)
            else machine.removed_on
        )
        effective_from = (
            machine.effective_from.isoformat()
            if isinstance(machine.effective_from, datetime)
            else machine.effective_from
        )
        effective_to = (
            machine.effective_to.isoformat()
            if isinstance(machine.effective_to, datetime)
            else machine.effective_to
        )

        self._engine.execute(
            "INSERT INTO machines ("
            "  machine_id, store_id, source_machine_id, machine_serial_no, equipment_brand_id, "
            "  machine_family, machine_type, capacity_kg, capacity_band, installed_on, removed_on, "
            "  machine_status, effective_from, effective_to, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT(machine_id) DO UPDATE SET "
            "  store_id = excluded.store_id, "
            "  source_machine_id = excluded.source_machine_id, "
            "  machine_serial_no = excluded.machine_serial_no, "
            "  equipment_brand_id = excluded.equipment_brand_id, "
            "  machine_family = excluded.machine_family, "
            "  machine_type = excluded.machine_type, "
            "  capacity_kg = excluded.capacity_kg, "
            "  capacity_band = excluded.capacity_band, "
            "  installed_on = excluded.installed_on, "
            "  removed_on = excluded.removed_on, "
            "  machine_status = excluded.machine_status, "
            "  effective_from = excluded.effective_from, "
            "  effective_to = excluded.effective_to, "
            "  updated_at = CURRENT_TIMESTAMP",
            (
                machine.machine_id,
                machine.store_id,
                machine.source_machine_id,
                machine.machine_serial_no,
                machine.equipment_brand_id,
                machine.machine_family,
                machine.machine_type,
                machine.capacity_kg,
                machine.capacity_band,
                installed_on,
                removed_on,
                machine.machine_status,
                effective_from,
                effective_to,
            ),
        )
        return machine

    def get_machine(self, machine_id: str) -> Machine | None:
        from datetime import date, datetime

        row = self._engine.query_one("SELECT * FROM machines WHERE machine_id = ?", (machine_id,))
        if not row:
            return None
        return Machine(
            machine_id=row["machine_id"],
            store_id=row["store_id"],
            source_machine_id=row["source_machine_id"] or "",
            machine_serial_no=row["machine_serial_no"] or "",
            equipment_brand_id=row["equipment_brand_id"] or "",
            machine_family=row["machine_family"],
            machine_type=row["machine_type"] or "",
            capacity_kg=row["capacity_kg"] or 0.0,
            capacity_band=row["capacity_band"],
            installed_on=date.fromisoformat(row["installed_on"]) if row["installed_on"] else None,
            removed_on=date.fromisoformat(row["removed_on"]) if row["removed_on"] else None,
            machine_status=row["machine_status"],
            effective_from=datetime.fromisoformat(row["effective_from"]),
            effective_to=datetime.fromisoformat(row["effective_to"]),
        )

    def list_machines(self) -> list[Machine]:
        from datetime import date, datetime

        rows = self._engine.query("SELECT * FROM machines")
        return [
            Machine(
                machine_id=row["machine_id"],
                store_id=row["store_id"],
                source_machine_id=row["source_machine_id"] or "",
                machine_serial_no=row["machine_serial_no"] or "",
                equipment_brand_id=row["equipment_brand_id"] or "",
                machine_family=row["machine_family"],
                machine_type=row["machine_type"] or "",
                capacity_kg=row["capacity_kg"] or 0.0,
                capacity_band=row["capacity_band"],
                installed_on=date.fromisoformat(row["installed_on"])
                if row["installed_on"]
                else None,
                removed_on=date.fromisoformat(row["removed_on"]) if row["removed_on"] else None,
                machine_status=row["machine_status"],
                effective_from=datetime.fromisoformat(row["effective_from"]),
                effective_to=datetime.fromisoformat(row["effective_to"]),
            )
            for row in rows
        ]


    def get_store_machine_snapshot(
        self, *, tenant_id: str, store_id: str,
        as_of: datetime,
        brand_ids: tuple[str, ...] = (), region_codes: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        from datetime import date, datetime

        tenant_id = _require_tenant_scope(self._engine, tenant_id)
        if not tenant_id or not store_id.strip():
            raise TenantScopeRequiredError("Explicit tenant and store scope required for machine facts")
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("An explicit native store observation instant is required")
        instant = as_of.astimezone(UTC).isoformat()
        clauses = [
            "store_row.tenant_id = ?", "store_row.is_current = ?",
            "store_row.effective_from <= ?", "store_row.effective_to > ?",
        ]
        params: list[Any] = [tenant_id, True, instant, instant]
        _append_in_filter(clauses, params, "store_row.store_id", (store_id,))
        _append_in_filter(clauses, params, "store_row.brand_id", brand_ids)
        _append_in_filter(clauses, params, "store_row.region_code", region_codes)
        where_clause = " AND ".join(clauses)
        rows = self._engine.query(
            "SELECT store_row.store_id AS native_store_id, "
            "store_row.tenant_id AS native_tenant_id, store_row.brand_id AS native_brand_id, "
            "store_row.region_code AS native_region_code, "
            "store_row.store_format_code AS native_store_format_code, "
            "store_row.is_current AS native_is_current, "
            "store_row.effective_from AS native_effective_from, "
            "store_row.effective_to AS native_effective_to, machine_row.* "
            "FROM stores AS store_row "
            "LEFT JOIN machines AS machine_row ON store_row.store_id = machine_row.store_id "
            f"WHERE {where_clause} ORDER BY machine_row.machine_id",  # nosec B608
            tuple(params),
        )
        if not rows:
            return None
        # One statement binds both parent metadata and child rows to the same
        # authorized native snapshot. LEFT JOIN distinguishes an empty register
        # from a parent which no longer satisfies the principal's current scope.
        parent = rows[0]
        native_store = {
            "store_id": parent["native_store_id"],
            "tenant_id": parent["native_tenant_id"],
            "brand_id": parent["native_brand_id"],
            "region_code": parent["native_region_code"],
            "store_format_code": parent["native_store_format_code"],
            "is_current": bool(parent["native_is_current"]),
            "effective_from": datetime.fromisoformat(parent["native_effective_from"]),
            "effective_to": datetime.fromisoformat(parent["native_effective_to"]),
        }
        machines = [
            Machine(
                machine_id=row["machine_id"],
                store_id=row["store_id"],
                source_machine_id=row["source_machine_id"] or "",
                machine_serial_no=row["machine_serial_no"] or "",
                equipment_brand_id=row["equipment_brand_id"] or "",
                machine_family=row["machine_family"],
                machine_type=row["machine_type"] or "",
                capacity_kg=row["capacity_kg"] or 0.0,
                capacity_band=row["capacity_band"],
                installed_on=date.fromisoformat(row["installed_on"])
                if row["installed_on"]
                else None,
                removed_on=date.fromisoformat(row["removed_on"]) if row["removed_on"] else None,
                machine_status=row["machine_status"],
                effective_from=datetime.fromisoformat(row["effective_from"]),
                effective_to=datetime.fromisoformat(row["effective_to"]),
            )
            for row in rows if row["machine_id"] is not None
        ]
        return {"store": native_store, "machines": machines}


@dataclass
class InMemoryTransactionRepository:
    _transactions: dict[str, Transaction] = field(default_factory=dict)

    def save_transaction(self, transaction: Transaction) -> Transaction:
        self._transactions[transaction.transaction_id] = transaction
        return transaction

    def get_transaction(self, transaction_id: str) -> Transaction | None:
        return self._transactions.get(transaction_id)

    def list_transactions(
        self,
        *,
        tenant_id: str | None = None,
        store_ids: tuple[str, ...] = (),
    ) -> list[Transaction]:
        # In-memory transactions carry scope through the tenant-filtered store ids.
        if tenant_id is not None and not store_ids:
            return []
        transactions = list(self._transactions.values())
        if store_ids:
            transactions = [
                transaction for transaction in transactions if transaction.store_id in store_ids
            ]
        return transactions

    def summarize_transactions(
        self,
        *,
        tenant_id: str | None = None,
        store_ids: tuple[str, ...] = (),
    ) -> tuple[int, float]:
        # In-memory transactions carry scope through the tenant-filtered store ids.
        if tenant_id is not None and not store_ids:
            return 0, 0.0
        allowed_stores = set(store_ids) if store_ids else None
        scoped = [
            transaction
            for transaction in self._transactions.values()
            if allowed_stores is None or transaction.store_id in allowed_stores
        ]

        def _is_succeeded(transaction: Transaction) -> bool:
            raw_status = transaction.transaction_status
            if isinstance(raw_status, Enum):
                raw_status = raw_status.value
            return str(raw_status or "").strip().lower() == "succeeded"

        # Built-in sum() is the summation the operator read model used before
        # (compensated for floats since Python 3.12); a running += drifts on
        # large volumes of repeated decimal amounts.
        succeeded_net_amount = sum(
            float(transaction.net_amount or 0.0)
            for transaction in scoped
            if _is_succeeded(transaction)
        )
        return len(scoped), float(succeeded_net_amount)


class DurableTransactionRepository:
    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine

    def save_transaction(self, transaction: Transaction) -> Transaction:
        from datetime import datetime

        event_time = (
            transaction.event_time.isoformat()
            if isinstance(transaction.event_time, datetime)
            else transaction.event_time
        )
        observation_time = (
            transaction.observation_time.isoformat()
            if isinstance(transaction.observation_time, datetime)
            else transaction.observation_time
        )
        payment_time = (
            transaction.payment_time.isoformat()
            if isinstance(transaction.payment_time, datetime)
            else transaction.payment_time
        )
        ingested_at = (
            transaction.ingested_at.isoformat()
            if isinstance(transaction.ingested_at, datetime)
            else transaction.ingested_at
        )

        self._engine.execute(
            "INSERT INTO transactions ("
            "  transaction_id, source_transaction_id, store_id, machine_id, member_id, "
            "  event_time, observation_time, payment_time, gross_amount, discount_amount, "
            "  net_amount, currency, payment_method, transaction_status, refund_of_transaction_id, "
            "  price_schedule_id, promotion_id, source_system, ingested_at, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT(transaction_id) DO UPDATE SET "
            "  source_transaction_id = excluded.source_transaction_id, "
            "  store_id = excluded.store_id, "
            "  machine_id = excluded.machine_id, "
            "  member_id = excluded.member_id, "
            "  event_time = excluded.event_time, "
            "  observation_time = excluded.observation_time, "
            "  payment_time = excluded.payment_time, "
            "  gross_amount = excluded.gross_amount, "
            "  discount_amount = excluded.discount_amount, "
            "  net_amount = excluded.net_amount, "
            "  currency = excluded.currency, "
            "  payment_method = excluded.payment_method, "
            "  transaction_status = excluded.transaction_status, "
            "  refund_of_transaction_id = excluded.refund_of_transaction_id, "
            "  price_schedule_id = excluded.price_schedule_id, "
            "  promotion_id = excluded.promotion_id, "
            "  source_system = excluded.source_system, "
            "  ingested_at = excluded.ingested_at, "
            "  updated_at = CURRENT_TIMESTAMP",
            (
                transaction.transaction_id,
                transaction.source_transaction_id,
                transaction.store_id,
                transaction.machine_id,
                transaction.member_id,
                event_time,
                observation_time,
                payment_time,
                transaction.gross_amount,
                transaction.discount_amount,
                transaction.net_amount,
                transaction.currency,
                transaction.payment_method,
                transaction.transaction_status,
                transaction.refund_of_transaction_id,
                transaction.price_schedule_id,
                transaction.promotion_id,
                transaction.source_system,
                ingested_at,
            ),
        )
        return transaction

    def get_transaction(self, transaction_id: str) -> Transaction | None:
        from datetime import datetime

        row = self._engine.query_one(
            "SELECT * FROM transactions WHERE transaction_id = ?", (transaction_id,)
        )
        if not row:
            return None
        return Transaction(
            transaction_id=row["transaction_id"],
            source_transaction_id=row["source_transaction_id"] or "",
            store_id=row["store_id"],
            machine_id=row["machine_id"] or None,
            member_id=row["member_id"] or None,
            event_time=datetime.fromisoformat(row["event_time"]),
            observation_time=datetime.fromisoformat(row["observation_time"]),
            payment_time=datetime.fromisoformat(row["payment_time"])
            if row["payment_time"]
            else None,
            gross_amount=row["gross_amount"],
            discount_amount=row["discount_amount"],
            net_amount=row["net_amount"],
            currency=row["currency"],
            payment_method=row["payment_method"],
            transaction_status=row["transaction_status"],
            refund_of_transaction_id=row["refund_of_transaction_id"] or None,
            price_schedule_id=row["price_schedule_id"] or None,
            promotion_id=row["promotion_id"] or None,
            source_system=row["source_system"],
            ingested_at=datetime.fromisoformat(row["ingested_at"]),
        )

    def _transaction_scope_query(
        self,
        *,
        tenant_id: str | None = None,
        store_ids: tuple[str, ...] = (),
    ) -> tuple[str, str, tuple[Any, ...]]:
        tenant_id = _require_tenant_scope(self._engine, tenant_id)
        clauses: list[str] = []
        params: list[Any] = []
        table_expression = "transactions AS transaction_row"
        if tenant_id is not None:
            table_expression += (
                " JOIN stores AS store_row ON store_row.store_id = transaction_row.store_id"
            )
            clauses.append("store_row.tenant_id = ?")
            params.append(tenant_id)
        _append_in_filter(
            clauses,
            params,
            "transaction_row.store_id",
            store_ids,
        )
        where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return table_expression, where_clause, tuple(params)

    def summarize_transactions(
        self,
        *,
        tenant_id: str | None = None,
        store_ids: tuple[str, ...] = (),
    ) -> tuple[int, float]:
        table_expression, where_clause, params = self._transaction_scope_query(
            tenant_id=tenant_id,
            store_ids=store_ids,
        )
        # Both expressions contain only fixed table names and bound predicates.
        # Sum net_amount in its column type and convert to float only once:
        # PostgreSQL core.transactions.net_amount is NUMERIC(12,2), so SUM is
        # exact; SQLite REAL SUM uses compensated (Kahan-Babuska-Neumaier)
        # summation. Both match the Python sum() over list_transactions that
        # this replaces; a per-row DOUBLE PRECISION cast drifts on large volumes.
        # SQL's default TRIM only removes spaces; match Python str.strip(),
        # including control and Unicode whitespace, on both database engines.
        strip_characters = (
            "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
            "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
            "\u2028\u2029\u202f\u205f\u3000"
        )
        row = self._engine.query_one(
            "SELECT "
            "COUNT(*) AS transaction_count, "
            "COALESCE(SUM(CASE "
            "WHEN LOWER(TRIM(COALESCE(transaction_row.transaction_status, ''), ?)) = 'succeeded' "
            "THEN COALESCE(transaction_row.net_amount, 0) "
            "ELSE 0 "
            "END), 0) AS succeeded_net_amount "
            f"FROM {table_expression}{where_clause}",  # nosec B608
            (strip_characters, *params),
        )
        if not row:
            return 0, 0.0
        return int(row["transaction_count"] or 0), float(row["succeeded_net_amount"] or 0.0)

    def list_transactions(
        self,
        *,
        tenant_id: str | None = None,
        store_ids: tuple[str, ...] = (),
    ) -> list[Transaction]:
        from datetime import datetime

        table_expression, where_clause, params = self._transaction_scope_query(
            tenant_id=tenant_id,
            store_ids=store_ids,
        )
        # Both expressions contain only fixed table names and bound predicates.
        rows = self._engine.query(
            "SELECT transaction_row.* FROM "
            f"{table_expression}{where_clause} "
            "ORDER BY transaction_row.event_time, transaction_row.transaction_id",  # nosec B608
            params,
        )
        return [
            Transaction(
                transaction_id=row["transaction_id"],
                source_transaction_id=row["source_transaction_id"] or "",
                store_id=row["store_id"],
                machine_id=row["machine_id"] or None,
                member_id=row["member_id"] or None,
                event_time=datetime.fromisoformat(row["event_time"]),
                observation_time=datetime.fromisoformat(row["observation_time"]),
                payment_time=datetime.fromisoformat(row["payment_time"])
                if row["payment_time"]
                else None,
                gross_amount=row["gross_amount"],
                discount_amount=row["discount_amount"],
                net_amount=row["net_amount"],
                currency=row["currency"],
                payment_method=row["payment_method"],
                transaction_status=row["transaction_status"],
                refund_of_transaction_id=row["refund_of_transaction_id"] or None,
                price_schedule_id=row["price_schedule_id"] or None,
                promotion_id=row["promotion_id"] or None,
                source_system=row["source_system"],
                ingested_at=datetime.fromisoformat(row["ingested_at"]),
            )
            for row in rows
        ]


@dataclass
class InMemoryMachineCycleRepository:
    _cycles: dict[str, MachineCycle] = field(default_factory=dict)

    def save_machine_cycle(self, machine_cycle: MachineCycle) -> MachineCycle:
        self._cycles[machine_cycle.cycle_id] = machine_cycle
        return machine_cycle

    def get_machine_cycle(self, cycle_id: str) -> MachineCycle | None:
        return self._cycles.get(cycle_id)

    def list_machine_cycles(self) -> list[MachineCycle]:
        return list(self._cycles.values())


class DurableMachineCycleRepository:
    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine

    def save_machine_cycle(self, machine_cycle: MachineCycle) -> MachineCycle:
        from datetime import datetime

        cycle_start_time = (
            machine_cycle.cycle_start_time.isoformat()
            if isinstance(machine_cycle.cycle_start_time, datetime)
            else machine_cycle.cycle_start_time
        )
        cycle_end_time = (
            machine_cycle.cycle_end_time.isoformat()
            if isinstance(machine_cycle.cycle_end_time, datetime)
            else machine_cycle.cycle_end_time
        )

        self._engine.execute(
            "INSERT INTO machine_cycles ("
            "  cycle_id, store_id, machine_id, transaction_id, cycle_start_time, "
            "  cycle_end_time, cycle_type, duration_sec, cycle_status, error_code, "
            "  created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) "
            "ON CONFLICT(cycle_id) DO UPDATE SET "
            "  store_id = excluded.store_id, "
            "  machine_id = excluded.machine_id, "
            "  transaction_id = excluded.transaction_id, "
            "  cycle_start_time = excluded.cycle_start_time, "
            "  cycle_end_time = excluded.cycle_end_time, "
            "  cycle_type = excluded.cycle_type, "
            "  duration_sec = excluded.duration_sec, "
            "  cycle_status = excluded.cycle_status, "
            "  error_code = excluded.error_code, "
            "  updated_at = CURRENT_TIMESTAMP",
            (
                machine_cycle.cycle_id,
                machine_cycle.store_id,
                machine_cycle.machine_id,
                machine_cycle.transaction_id,
                cycle_start_time,
                cycle_end_time,
                machine_cycle.cycle_type,
                machine_cycle.duration_sec,
                machine_cycle.cycle_status,
                machine_cycle.error_code,
            ),
        )
        return machine_cycle

    def get_machine_cycle(self, cycle_id: str) -> MachineCycle | None:
        from datetime import datetime

        row = self._engine.query_one("SELECT * FROM machine_cycles WHERE cycle_id = ?", (cycle_id,))
        if not row:
            return None
        return MachineCycle(
            cycle_id=row["cycle_id"],
            store_id=row["store_id"],
            machine_id=row["machine_id"],
            transaction_id=row["transaction_id"] or None,
            cycle_start_time=datetime.fromisoformat(row["cycle_start_time"]),
            cycle_end_time=datetime.fromisoformat(row["cycle_end_time"]),
            cycle_type=row["cycle_type"],
            duration_sec=row["duration_sec"],
            cycle_status=row["cycle_status"],
            error_code=row["error_code"] or None,
        )

    def list_machine_cycles(self) -> list[MachineCycle]:
        from datetime import datetime

        rows = self._engine.query("SELECT * FROM machine_cycles")
        return [
            MachineCycle(
                cycle_id=row["cycle_id"],
                store_id=row["store_id"],
                machine_id=row["machine_id"],
                transaction_id=row["transaction_id"] or None,
                cycle_start_time=datetime.fromisoformat(row["cycle_start_time"]),
                cycle_end_time=datetime.fromisoformat(row["cycle_end_time"]),
                cycle_type=row["cycle_type"],
                duration_sec=row["duration_sec"],
                cycle_status=row["cycle_status"],
                error_code=row["error_code"] or None,
            )
            for row in rows
        ]


class DurableHeatZoneResultStore:
    """Durable mirror of ``HeatZoneResultStore`` (ODP-FLOW-002).

    Persists each HeatZone batch-score result (the ranking) keyed by ``job_id``,
    an idempotency-key -> job_id index, and a ``latest`` pointer, so the HeatZone
    map/list/detail endpoints keep returning the last ranking — and idempotent
    replays keep returning the original job — across a process restart.
    """

    _JOBS = "heatzone.jobs"
    _IDEMPOTENCY = "heatzone.idempotency"
    _META = "heatzone.meta"
    _LATEST = "latest_job_id"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @property
    def tenant_id(self) -> str:
        return getattr(self._store, "tenant_id", "")

    def put(
        self,
        result: HeatZoneBatchScoreResult,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[HeatZoneBatchScoreResult, bool]:
        if idempotency_key:
            existing_job_id = self._store.get(self._IDEMPOTENCY, idempotency_key)
            if existing_job_id is not None:
                return self._store.get(self._JOBS, existing_job_id), False
        self._store.put(self._JOBS, result.job_id, result)
        self._store.put(self._META, self._LATEST, result.job_id)
        if idempotency_key:
            self._store.put(self._IDEMPOTENCY, idempotency_key, result.job_id)
        return result, True

    def find_by_idempotency_key(
        self, idempotency_key: str | None
    ) -> HeatZoneBatchScoreResult | None:
        if not idempotency_key:
            return None
        job_id = self._store.get(self._IDEMPOTENCY, idempotency_key)
        if job_id is None:
            return None
        return self._store.get(self._JOBS, job_id)

    def _latest(self) -> HeatZoneBatchScoreResult | None:
        job_id = self._store.get(self._META, self._LATEST)
        if job_id is None:
            return None
        return self._store.get(self._JOBS, job_id)

    def list_scores(self) -> list[dict[str, Any]]:
        latest = self._latest()
        return [] if latest is None else [score.to_dict() for score in latest.scores]

    def map_features(self) -> list[dict[str, Any]]:
        latest = self._latest()
        return [] if latest is None else [score.to_map_feature() for score in latest.scores]

    def snapshot(self, snapshot_id: str) -> HeatZoneBatchScoreResult | None:
        if snapshot_id == "latest":
            return self._latest()
        return self._store.get(self._JOBS, snapshot_id)


class DurableHeatZoneCompositionRepository:
    """Durable mirror of HeatZoneCompositionRepository executing direct SQL (ODP-HZ006-MERGE-SPLIT-IMPLEMENTATION-001)."""

    def __init__(self, engine_or_store: Any) -> None:
        if hasattr(engine_or_store, "engine"):
            self._engine = engine_or_store.engine
        elif hasattr(engine_or_store, "_store") and hasattr(engine_or_store._store, "engine"):
            self._engine = engine_or_store._store.engine
        else:
            self._engine = engine_or_store
        self._is_postgres = _requires_tenant_scope(self._engine)
        if not self._is_postgres:
            self._init_sqlite_tables()

    def _init_sqlite_tables(self) -> None:
        self._engine.execute(
            """
            CREATE TABLE IF NOT EXISTS heatzone_composition (
                composition_id TEXT PRIMARY KEY,
                zone_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                member_cell_id TEXT NOT NULL,
                composition_kind TEXT NOT NULL,
                parent_zone_id TEXT,
                decided_by TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                decision_policy_version_id TEXT NOT NULL,
                model_version TEXT NOT NULL DEFAULT 'heatzone-composition-v1',
                override_reason TEXT,
                reverted_at TEXT,
                created_at TEXT NOT NULL
            );
            """
        )
        self._engine.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_heatzone_composition_active_member
                ON heatzone_composition(tenant_id, member_cell_id) WHERE reverted_at IS NULL;
            """
        )
        self._engine.execute(
            """
            CREATE TABLE IF NOT EXISTS heatzone_proposals (
                proposal_id TEXT PRIMARY KEY,
                zone_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                composition_kind TEXT NOT NULL,
                member_cell_ids TEXT NOT NULL,
                parent_zone_id TEXT,
                ndcg_gain REAL NOT NULL DEFAULT 0.0,
                cannibalization_variance_reduction REAL NOT NULL DEFAULT 0.0,
                correlation_rho REAL NOT NULL DEFAULT 0.0,
                disconnect_index REAL NOT NULL DEFAULT 0.0,
                split_density_ratio REAL,
                child_partitions TEXT NOT NULL DEFAULT '[]',
                confidence REAL NOT NULL DEFAULT 0.0,
                model_version TEXT NOT NULL,
                policy_version_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PROPOSED',
                reasons TEXT NOT NULL DEFAULT '[]',
                warnings TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                approved_by TEXT,
                approved_at TEXT,
                rejection_reason TEXT
            );
            """
        )

    @property
    def table_composition(self) -> str:
        return "expansion.heatzone_composition" if self._is_postgres else "heatzone_composition"

    @property
    def table_proposals(self) -> str:
        return "expansion.heatzone_proposals" if self._is_postgres else "heatzone_proposals"

    def _row_to_record(self, row: Mapping[str, Any]) -> HeatZoneCompositionRecord:
        return HeatZoneCompositionRecord.from_dict(dict(row))

    def _row_to_proposal(self, row: Mapping[str, Any]) -> MergeSplitProposalRecord:
        data = dict(row)
        if isinstance(data.get("member_cell_ids"), str):
            try:
                data["member_cell_ids"] = json.loads(data["member_cell_ids"])
            except Exception:
                data["member_cell_ids"] = [data["member_cell_ids"]]
        if isinstance(data.get("reasons"), str):
            try:
                data["reasons"] = json.loads(data["reasons"])
            except Exception:
                data["reasons"] = []
        if isinstance(data.get("warnings"), str):
            try:
                data["warnings"] = json.loads(data["warnings"])
            except Exception:
                data["warnings"] = []
        if isinstance(data.get("child_partitions"), str):
            try:
                data["child_partitions"] = json.loads(data["child_partitions"])
            except Exception:
                data["child_partitions"] = []
        return MergeSplitProposalRecord.from_dict(data)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if hasattr(self._engine, "transaction"):
            with self._engine.transaction():
                yield
        elif hasattr(self._engine, "lock"):
            with self._engine.lock:
                yield
        else:
            yield

    def save_composition(self, record: HeatZoneCompositionRecord) -> HeatZoneCompositionRecord:
        validate_composition_record(record)
        if record.is_active:
            existing_active = self.get_active_for_cell(record.member_cell_id, record.tenant_id)
            if existing_active is not None and existing_active.composition_id != record.composition_id:
                raise CompositionValidationError(
                    f"cell '{record.member_cell_id}' is already an active member of zone '{existing_active.zone_id}'"
                )
        self._engine.execute(
            f"INSERT INTO {self.table_composition} ("  # nosec B608 -- table is a fixed dialect-selected relation; values are bound
            "composition_id, zone_id, tenant_id, member_cell_id, "
            "composition_kind, parent_zone_id, decided_by, decided_at, "
            "decision_policy_version_id, model_version, override_reason, "
            "reverted_at, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.composition_id,
                record.zone_id,
                record.tenant_id,
                record.member_cell_id,
                record.composition_kind.value,
                record.parent_zone_id,
                record.decided_by,
                record.decided_at.isoformat(),
                record.decision_policy_version_id,
                record.model_version,
                record.override_reason,
                record.reverted_at.isoformat() if record.reverted_at else None,
                record.created_at.isoformat(),
            ),
        )
        return record

    def save_composition_batch(
        self, records: Sequence[HeatZoneCompositionRecord]
    ) -> list[HeatZoneCompositionRecord]:
        with self._transaction():
            saved: list[HeatZoneCompositionRecord] = []
            for record in records:
                saved.append(self.save_composition(record))
            return saved

    def get_composition(self, zone_id: str, tenant_id: str) -> list[HeatZoneCompositionRecord]:
        rows = self._engine.query(
            f"SELECT * FROM {self.table_composition} WHERE zone_id = ? AND tenant_id = ? ORDER BY decided_at DESC",  # nosec B608
            (zone_id, tenant_id),
        )
        return [self._row_to_record(row) for row in rows]

    def get_active_for_cell(
        self, cell_id: str, tenant_id: str
    ) -> HeatZoneCompositionRecord | None:
        row = self._engine.query_one(
            f"SELECT * FROM {self.table_composition} WHERE member_cell_id = ? AND tenant_id = ? AND reverted_at IS NULL LIMIT 1",  # nosec B608
            (cell_id, tenant_id),
        )
        if not row:
            return None
        return self._row_to_record(row)

    def list_compositions(
        self, tenant_id: str, active_only: bool = True
    ) -> list[HeatZoneCompositionRecord]:
        clause = " AND reverted_at IS NULL" if active_only else ""
        rows = self._engine.query(
            f"SELECT * FROM {self.table_composition} WHERE tenant_id = ?{clause} ORDER BY decided_at DESC",  # nosec B608
            (tenant_id,),
        )
        return [self._row_to_record(row) for row in rows]

    def revert_composition(
        self, zone_id: str, tenant_id: str, reverted_at: datetime | None = None
    ) -> list[HeatZoneCompositionRecord]:
        now = reverted_at or datetime.now(UTC)
        with self._transaction():
            records = self.get_composition(zone_id, tenant_id)
            active = [r for r in records if r.is_active]
            if not active:
                raise CompositionValidationError(f"no active composition found for zone '{zone_id}'")

            self._engine.execute(
                f"UPDATE {self.table_composition} SET reverted_at = ? WHERE zone_id = ? AND tenant_id = ? AND reverted_at IS NULL",  # nosec B608
                (now.isoformat(), zone_id, tenant_id),
            )
            return self.get_composition(zone_id, tenant_id)

    def override_composition(
        self,
        zone_id: str,
        tenant_id: str,
        decided_by: str,
        override_reason: str,
        decision_policy_version_id: str,
        new_kind: CompositionKind | None = None,
        new_cells: Sequence[str] | None = None,
        parent_zone_id: str | None = None,
    ) -> list[HeatZoneCompositionRecord]:
        now = datetime.now(UTC)
        with self._transaction():
            records = self.get_composition(zone_id, tenant_id)
            active = [r for r in records if r.is_active]
            if not active:
                raise CompositionValidationError(f"no active composition found for zone '{zone_id}' to override")

            self.revert_composition(zone_id, tenant_id, reverted_at=now)

            effective_kind = new_kind or active[0].composition_kind
            effective_cells = new_cells or [r.member_cell_id for r in active]
            effective_parent = parent_zone_id if parent_zone_id is not None else active[0].parent_zone_id

            created: list[HeatZoneCompositionRecord] = []
            for cell_id in effective_cells:
                record = HeatZoneCompositionRecord(
                    zone_id=zone_id,
                    tenant_id=tenant_id,
                    member_cell_id=cell_id,
                    composition_kind=effective_kind,
                    parent_zone_id=effective_parent,
                    decided_by=decided_by,
                    decided_at=now,
                    decision_policy_version_id=decision_policy_version_id,
                    model_version=COMPOSITION_MODEL_VERSION,
                    override_reason=override_reason,
                    reverted_at=None,
                    created_at=now,
                )
                created.append(self.save_composition(record))
            return created

    def get_lineage(self, zone_id: str, tenant_id: str) -> ZoneLineage | None:
        records = self.get_composition(zone_id, tenant_id)
        if not records:
            return None

        sorted_records = sorted(records, key=lambda r: r.decided_at, reverse=True)
        active_records = [r for r in sorted_records if r.is_active]
        latest_record = active_records[0] if active_records else sorted_records[0]
        member_cells = tuple(sorted({r.member_cell_id for r in (active_records or sorted_records)}))

        return ZoneLineage(
            zone_id=zone_id,
            tenant_id=tenant_id,
            composition_kind=latest_record.composition_kind,
            member_cell_ids=member_cells,
            parent_zone_id=latest_record.parent_zone_id,
            decided_by=latest_record.decided_by,
            decided_at=latest_record.decided_at,
            decision_policy_version_id=latest_record.decision_policy_version_id,
            model_version=latest_record.model_version,
            override_reason=latest_record.override_reason,
            reverted_at=latest_record.reverted_at,
            is_active=len(active_records) > 0,
            records=tuple(sorted_records),
        )

    def save_proposal(self, proposal: MergeSplitProposalRecord) -> MergeSplitProposalRecord:
        member_cells_json = json.dumps(list(proposal.member_cell_ids))
        reasons_json = json.dumps(list(proposal.reasons))
        warnings_json = json.dumps(list(proposal.warnings))
        child_partitions_json = json.dumps([list(part) for part in proposal.child_partitions])
        self._engine.execute(
            f"INSERT INTO {self.table_proposals} ("  # nosec B608 -- table is a fixed dialect-selected relation; values are bound
            "proposal_id, zone_id, tenant_id, composition_kind, "
            "member_cell_ids, parent_zone_id, ndcg_gain, "
            "cannibalization_variance_reduction, correlation_rho, "
            "disconnect_index, split_density_ratio, child_partitions, confidence, "
            "model_version, policy_version_id, status, reasons, "
            "warnings, created_at, approved_by, approved_at, rejection_reason"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(proposal_id) DO UPDATE SET "
            "status = excluded.status, "
            "approved_by = excluded.approved_by, "
            "approved_at = excluded.approved_at, "
            "rejection_reason = excluded.rejection_reason",
            (
                proposal.proposal_id,
                proposal.zone_id,
                proposal.tenant_id,
                proposal.composition_kind.value,
                member_cells_json,
                proposal.parent_zone_id,
                proposal.ndcg_gain,
                proposal.cannibalization_variance_reduction,
                proposal.correlation_rho,
                proposal.disconnect_index,
                proposal.split_density_ratio,
                child_partitions_json,
                proposal.confidence,
                proposal.model_version,
                proposal.policy_version_id,
                proposal.status.value,
                reasons_json,
                warnings_json,
                proposal.created_at.isoformat(),
                proposal.approved_by,
                proposal.approved_at.isoformat() if proposal.approved_at else None,
                proposal.rejection_reason,
            ),
        )
        return proposal

    def get_proposal(self, proposal_id: str, tenant_id: str) -> MergeSplitProposalRecord | None:
        row = self._engine.query_one(
            f"SELECT * FROM {self.table_proposals} WHERE proposal_id = ? AND tenant_id = ?",  # nosec B608
            (proposal_id, tenant_id),
        )
        if not row:
            return None
        return self._row_to_proposal(row)

    def list_proposals(
        self, tenant_id: str, status: ProposalStatus | str | None = None
    ) -> list[MergeSplitProposalRecord]:
        status_val = status.value if isinstance(status, ProposalStatus) else str(status) if status else None
        if status_val:
            rows = self._engine.query(
                f"SELECT * FROM {self.table_proposals} WHERE tenant_id = ? AND status = ? ORDER BY created_at DESC",  # nosec B608
                (tenant_id, status_val),
            )
        else:
            rows = self._engine.query(
                f"SELECT * FROM {self.table_proposals} WHERE tenant_id = ? ORDER BY created_at DESC",  # nosec B608
                (tenant_id,),
            )
        return [self._row_to_proposal(row) for row in rows]

    def approve_proposal(
        self,
        proposal_id: str,
        tenant_id: str,
        approved_by: str,
        notes: str | None = None,
    ) -> tuple[MergeSplitProposalRecord, list[HeatZoneCompositionRecord]]:
        with self._transaction():
            prop = self.get_proposal(proposal_id, tenant_id)
            if prop is None:
                raise CompositionValidationError(f"proposal '{proposal_id}' not found for tenant '{tenant_id}'")
            if prop.status != ProposalStatus.PROPOSED:
                raise CompositionValidationError(f"proposal '{proposal_id}' is already {prop.status.value}")

            now = datetime.now(UTC)
            reason = notes or f"Operator approval for proposal {proposal_id}"

            # Identify all active zones touched by the proposal's member cells
            touched_zones: set[str] = set()
            for cell_id in prop.member_cell_ids:
                active_comp = self.get_active_for_cell(cell_id, tenant_id)
                if active_comp is not None:
                    touched_zones.add(active_comp.zone_id)

            if prop.composition_kind == CompositionKind.SPLIT_CHILD and prop.parent_zone_id:
                touched_zones.add(prop.parent_zone_id)

            # Reject partial replacement: every active member cell of every touched zone
            # must be covered by the proposal.
            for zone_id in sorted(touched_zones):
                active_members = {
                    r.member_cell_id for r in self.get_composition(zone_id, tenant_id) if r.is_active
                }
                missing_siblings = active_members - set(prop.member_cell_ids)
                if missing_siblings:
                    raise CompositionValidationError(
                        f"cannot approve {prop.composition_kind.value} proposal '{prop.proposal_id}': "
                        f"partial replacement of active zone '{zone_id}' would strand "
                        f"sibling cell(s) {sorted(missing_siblings)}"
                    )

            # Soft-revert touched active zones
            for zone_id in sorted(touched_zones):
                parent_comps = self.get_composition(zone_id, tenant_id)
                if any(r.is_active for r in parent_comps):
                    self.revert_composition(zone_id, tenant_id, reverted_at=now)

            # A split lands one zone per child partition, a merge one zone; the
            # whole assignment happens inside this transaction, so an approval
            # that cannot create every child creates none of them and leaves the
            # parent standing.
            created_records: list[HeatZoneCompositionRecord] = []
            for zone_id, member_ids in approval_zone_assignments(prop):
                for cell_id in member_ids:
                    rec = HeatZoneCompositionRecord(
                        zone_id=zone_id,
                        tenant_id=tenant_id,
                        member_cell_id=cell_id,
                        composition_kind=prop.composition_kind,
                        parent_zone_id=prop.parent_zone_id,
                        decided_by=approved_by,
                        decided_at=now,
                        decision_policy_version_id=prop.policy_version_id,
                        model_version=prop.model_version,
                        override_reason=reason,
                        reverted_at=None,
                        created_at=now,
                    )
                    created_records.append(self.save_composition(rec))

            updated_prop = MergeSplitProposalRecord(
                proposal_id=prop.proposal_id,
                zone_id=prop.zone_id,
                tenant_id=prop.tenant_id,
                composition_kind=prop.composition_kind,
                member_cell_ids=prop.member_cell_ids,
                parent_zone_id=prop.parent_zone_id,
                ndcg_gain=prop.ndcg_gain,
                cannibalization_variance_reduction=prop.cannibalization_variance_reduction,
                correlation_rho=prop.correlation_rho,
                disconnect_index=prop.disconnect_index,
                confidence=prop.confidence,
                model_version=prop.model_version,
                policy_version_id=prop.policy_version_id,
                status=ProposalStatus.APPROVED,
                split_density_ratio=prop.split_density_ratio,
                child_partitions=prop.child_partitions,
                reasons=prop.reasons,
                warnings=prop.warnings,
                created_at=prop.created_at,
                approved_by=approved_by,
                approved_at=now,
                rejection_reason=None,
            )
            self.save_proposal(updated_prop)
            return updated_prop, created_records

    def reject_proposal(
        self,
        proposal_id: str,
        tenant_id: str,
        rejected_by: str,
        reason: str,
    ) -> MergeSplitProposalRecord:
        with self._transaction():
            prop = self.get_proposal(proposal_id, tenant_id)
            if prop is None:
                raise CompositionValidationError(f"proposal '{proposal_id}' not found for tenant '{tenant_id}'")
            if prop.status != ProposalStatus.PROPOSED:
                raise CompositionValidationError(f"proposal '{proposal_id}' is already {prop.status.value}")
            if not reason or not reason.strip():
                raise CompositionValidationError("Rejection requires a non-empty reason")

            now = datetime.now(UTC)
            updated_prop = MergeSplitProposalRecord(
                proposal_id=prop.proposal_id,
                zone_id=prop.zone_id,
                tenant_id=prop.tenant_id,
                composition_kind=prop.composition_kind,
                member_cell_ids=prop.member_cell_ids,
                parent_zone_id=prop.parent_zone_id,
                ndcg_gain=prop.ndcg_gain,
                cannibalization_variance_reduction=prop.cannibalization_variance_reduction,
                correlation_rho=prop.correlation_rho,
                disconnect_index=prop.disconnect_index,
                confidence=prop.confidence,
                model_version=prop.model_version,
                policy_version_id=prop.policy_version_id,
                status=ProposalStatus.REJECTED,
                split_density_ratio=prop.split_density_ratio,
                child_partitions=prop.child_partitions,
                reasons=prop.reasons,
                warnings=prop.warnings,
                created_at=prop.created_at,
                approved_by=rejected_by,
                approved_at=now,
                rejection_reason=reason,
            )
            self.save_proposal(updated_prop)
            return updated_prop


def _as_date(value: Any) -> date:
    """Coerce a stored period bound to a date, whatever the driver returned."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).split("T")[0])


class DurableMergeSplitEvidenceRepository:
    """Durable reader for persisted HZ-004 absorption evidence (ODP-FR-HZ-006).

    Read-only by construction. The merge/split API must not be able to write the
    evidence it is judged against, so the outcome rows arrive from the
    absorption pipeline and this class only selects them; PostgreSQL enforces
    the same rule with an append-only trigger on the relation.
    """

    def __init__(self, engine_or_store: Any) -> None:
        if hasattr(engine_or_store, "engine"):
            self._engine = engine_or_store.engine
        elif hasattr(engine_or_store, "_store") and hasattr(engine_or_store._store, "engine"):
            self._engine = engine_or_store._store.engine
        else:
            self._engine = engine_or_store
        self._is_postgres = _requires_tenant_scope(self._engine)
        if not self._is_postgres:
            self._init_sqlite_tables()

    def _init_sqlite_tables(self) -> None:
        self._engine.execute(
            """
            CREATE TABLE IF NOT EXISTS heatzone_absorption_outcomes (
                outcome_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                geo_cell_id TEXT NOT NULL,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                original_demand REAL NOT NULL,
                absorbed_demand REAL NOT NULL,
                remaining_demand REAL NOT NULL,
                absorption_ratio REAL NOT NULL,
                absorbing_store_count INTEGER NOT NULL,
                under_realized INTEGER NOT NULL DEFAULT 0,
                barrier_side TEXT,
                barrier_description TEXT,
                basis_source_ids TEXT NOT NULL,
                basis_at TEXT NOT NULL,
                absorption_policy_version_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        # `h3_cells` is not created here: the SQLite engine already bootstraps
        # the geo tables from 000004, and shadowing that definition with a
        # narrower one would silently diverge from the relation the geo pipeline
        # writes.
        self._engine.execute(
            """
            CREATE TABLE IF NOT EXISTS h3_cell_adjacency (
                adjacency_id TEXT PRIMARY KEY,
                cell_id TEXT NOT NULL,
                neighbor_cell_id TEXT NOT NULL,
                k_ring INTEGER NOT NULL DEFAULT 1,
                CHECK (cell_id < neighbor_cell_id),
                UNIQUE (cell_id, neighbor_cell_id)
            );
            """
        )

    @property
    def table_outcomes(self) -> str:
        return (
            "expansion.heatzone_absorption_outcomes"
            if self._is_postgres
            else "heatzone_absorption_outcomes"
        )

    @property
    def table_cells(self) -> str:
        return "geo.h3_cells" if self._is_postgres else "h3_cells"

    @property
    def table_adjacency(self) -> str:
        return "geo.h3_cell_adjacency" if self._is_postgres else "h3_cell_adjacency"

    def _row_to_outcome(self, row: Mapping[str, Any]) -> AbsorptionOutcomeRecord:
        data = dict(row)
        basis = data.get("basis_source_ids")
        if isinstance(basis, str):
            try:
                basis = json.loads(basis)
            except json.JSONDecodeError:
                basis = [basis]
        side = data.get("barrier_side")
        return AbsorptionOutcomeRecord(
            cell_id=str(data["geo_cell_id"]),
            period_start=_as_date(data["period_start"]),
            period_end=_as_date(data["period_end"]),
            original_demand=float(data["original_demand"]),
            absorbed_demand=float(data["absorbed_demand"]),
            remaining_demand=float(data["remaining_demand"]),
            absorption_ratio=float(data["absorption_ratio"]),
            absorbing_store_count=int(data["absorbing_store_count"]),
            basis_source_ids=tuple(str(item) for item in (basis or ())),
            absorption_policy_version_id=str(data["absorption_policy_version_id"]),
            basis_at=parse_datetime(data["basis_at"]),
            under_realized=bool(data.get("under_realized")),
            barrier_side=str(side) if side else None,
            barrier_description=str(data.get("barrier_description") or ""),
        )

    def list_absorption_outcomes(self, tenant_id: str) -> list[AbsorptionOutcomeRecord]:
        rows = self._engine.query(
            f"SELECT * FROM {self.table_outcomes} WHERE tenant_id = ? "  # nosec B608 -- fixed dialect-selected relation; values are bound
            "ORDER BY geo_cell_id, period_start",
            (tenant_id,),
        )
        return [self._row_to_outcome(row) for row in rows]

    def get_cell(self, tenant_id: str, cell_id: str) -> Any | None:
        from modules.heatzone.infrastructure.absorption_evidence_repository import CellRegistration

        row = self._engine.query_one(
            f"SELECT geo_cell_id, h3_index, admin_city, admin_district "  # nosec B608 -- fixed dialect-selected relation; values are bound
            f"FROM {self.table_cells} WHERE geo_cell_id = ?",
            (cell_id,),
        )
        if not row:
            return None
        rec = dict(row)
        return CellRegistration(
            cell_id=str(rec["geo_cell_id"]),
            h3_index=str(rec.get("h3_index") or ""),
            admin_city=str(rec.get("admin_city") or ""),
            admin_district=str(rec.get("admin_district") or ""),
        )

    def _get_tenant_target_cell_ids(self, tenant_id: str) -> set[str]:
        target_cells: set[str] = set()
        try:
            rows = self._engine.query(
                f"SELECT DISTINCT geo_cell_id FROM {self.table_outcomes} WHERE tenant_id = ?",  # nosec B608
                (tenant_id,),
            )
            for r in rows:
                target_cells.add(str(r["geo_cell_id"]))
        except Exception:
            pass

        comp_table = (
            "expansion.heatzone_composition"
            if self._is_postgres
            else "heatzone_composition"
        )
        try:
            rows = self._engine.query(
                f"SELECT DISTINCT member_cell_id FROM {comp_table} WHERE tenant_id = ? AND reverted_at IS NULL",  # nosec B608
                (tenant_id,),
            )
            for r in rows:
                target_cells.add(str(r["member_cell_id"]))
        except Exception:
            pass

        scores_table = (
            "expansion.heatzone_scores"
            if self._is_postgres
            else "heatzone_scores"
        )
        try:
            rows = self._engine.query(
                f"SELECT DISTINCT geo_cell_id FROM {scores_table} WHERE tenant_id = ?",  # nosec B608
                (tenant_id,),
            )
            for r in rows:
                target_cells.add(str(r["geo_cell_id"]))
        except Exception:
            pass

        return target_cells

    def list_cells(self, tenant_id: str) -> list[CellOutcomeSeries]:
        target_cells = self._get_tenant_target_cell_ids(tenant_id)
        adjacency_edges = self.list_adjacency(tenant_id)
        graph_cells = {cell for edge in adjacency_edges for cell in edge}
        all_cell_ids = sorted(target_cells | graph_cells)
        if not all_cell_ids:
            return []

        outcomes = self.list_absorption_outcomes(tenant_id)
        placeholders = ", ".join("?" for _ in all_cell_ids)
        rows = self._engine.query(
            f"SELECT geo_cell_id, h3_index, admin_city, admin_district "  # nosec B608 -- fixed dialect-selected relation; values are bound
            f"FROM {self.table_cells} WHERE geo_cell_id IN ({placeholders})",
            tuple(all_cell_ids),
        )
        identities = {}
        for row in rows:
            # sqlite3.Row has no .get, so normalise before reading optionals.
            record = dict(row)
            identities[str(record["geo_cell_id"])] = (
                str(record.get("h3_index") or ""),
                str(record.get("admin_city") or ""),
                str(record.get("admin_district") or ""),
            )

        whole: dict[str, list[AbsorptionOutcomeRecord]] = {}
        sided: dict[str, list[AbsorptionOutcomeRecord]] = {}
        for outcome in outcomes:
            bucket = sided if outcome.barrier_side else whole
            bucket.setdefault(outcome.cell_id, []).append(outcome)

        series: list[CellOutcomeSeries] = []
        for cell_id in all_cell_ids:
            # A cell the geo registry does not know is dropped rather than
            # defaulted: without its admin identity the cross-boundary rule
            # cannot be applied, and merging across it would be a guess.
            identity = identities.get(cell_id)
            if identity is None:
                continue
            h3_index, admin_city, admin_district = identity
            series.append(
                CellOutcomeSeries(
                    cell_id=cell_id,
                    h3_index=h3_index,
                    admin_city=admin_city,
                    admin_district=admin_district,
                    outcomes=tuple(
                        sorted(whole.get(cell_id, []), key=lambda o: o.period_start)
                    ),
                    side_outcomes=tuple(
                        sorted(
                            sided.get(cell_id, []),
                            key=lambda o: (o.barrier_side or "", o.period_start),
                        )
                    ),
                )
            )
        return series

    def list_adjacency(self, tenant_id: str) -> list[tuple[str, str]]:
        target_cells = self._get_tenant_target_cell_ids(tenant_id)
        if not target_cells:
            return []
        placeholders = ", ".join("?" for _ in target_cells)
        rows = self._engine.query(
            f"SELECT cell_id, neighbor_cell_id FROM {self.table_adjacency} "  # nosec B608
            f"WHERE cell_id IN ({placeholders}) OR neighbor_cell_id IN ({placeholders})",
            (*target_cells, *target_cells),
        )
        edges: set[tuple[str, str]] = set()
        for row in rows:
            left = str(row["cell_id"])
            right = str(row["neighbor_cell_id"])
            # Adjacency is geographic and tenant-scoped to target region;
            # candidate pairs will be filtered when evaluating co-movement.
            edges.add((left, right) if left <= right else (right, left))
        return sorted(edges)


class DurableAbsorptionOutcomeWriter:
    """Append-only durable sink for computed HZ-004 outcomes (ODP-FR-HZ-006).

    A separate class from `DurableMergeSplitEvidenceRepository` on purpose. The
    reader is what the merge/split request path resolves, so keeping the INSERT
    off that object means no route that evaluates or approves a composition has
    a writer for the evidence it is judged against, even by accident.

    Re-recording a period is a no-op when the stored row agrees and a refusal
    when it does not. A pipeline re-run should be safe; a pipeline that now
    computes a different number for a period a merge was already decided on is
    a finding, not something to overwrite -- PostgreSQL would reject the UPDATE
    anyway, and refusing here says why rather than surfacing a trigger error.
    """

    def __init__(self, engine_or_store: Any) -> None:
        # Share the reader's engine resolution and its SQLite bootstrap, so the
        # writer cannot end up pointed at a relation the reader does not see.
        self._reader = DurableMergeSplitEvidenceRepository(engine_or_store)
        self._engine = self._reader._engine
        self._is_postgres = self._reader._is_postgres

    @property
    def table_outcomes(self) -> str:
        return self._reader.table_outcomes

    def _find_existing(
        self, tenant_id: str, outcome: AbsorptionOutcomeRecord
    ) -> AbsorptionOutcomeRecord | None:
        side_clause = (
            "barrier_side IS NULL" if outcome.barrier_side is None else "barrier_side = ?"
        )
        params: tuple[Any, ...] = (
            tenant_id,
            outcome.cell_id,
            outcome.period_start.isoformat(),
            outcome.period_end.isoformat(),
        )
        if outcome.barrier_side is not None:
            params = (*params, outcome.barrier_side)
        row = self._engine.query_one(
            f"SELECT * FROM {self.table_outcomes} WHERE tenant_id = ? AND geo_cell_id = ? "  # nosec B608
            f"AND period_start = ? AND period_end = ? AND {side_clause}",
            params,
        )
        if not row:
            return None
        return self._reader._row_to_outcome(row)

    def _cell_is_registered(self, cell_id: str) -> bool:
        return (
            self._engine.query_one(
                f"SELECT 1 FROM {self._reader.table_cells} WHERE geo_cell_id = ?",  # nosec B608
                (cell_id,),
            )
            is not None
        )

    def append_absorption_outcome(
        self, tenant_id: str, outcome: AbsorptionOutcomeRecord
    ) -> AbsorptionOutcomeRecord:
        if not outcome.basis_source_ids:
            raise AbsorptionOutcomeWriteError(
                f"absorption outcome for cell {outcome.cell_id} carries no basis snapshot ids; "
                "HZ-004 outcomes must be traceable to their source"
            )

        if not self._cell_is_registered(outcome.cell_id):
            # PostgreSQL refuses this through the geo.h3_cells foreign key.
            # Checking it here means SQLite refuses it the same way and says
            # why, rather than accepting a row the evidence reader's join then
            # silently drops.
            raise UnregisteredCellError(
                f"cell '{outcome.cell_id}' is not a registered geo cell; HZ-004 outcomes "
                "attach to cells the geo pipeline published, not to identifiers a caller "
                "invents"
            )

        existing = self._find_existing(tenant_id, outcome)
        if existing is not None:
            differing = measurement_differences(existing, outcome)
            if differing:
                raise AbsorptionOutcomeConflictError(
                    f"cell {outcome.cell_id} already holds a different recorded outcome for "
                    f"{outcome.period_start.isoformat()}..{outcome.period_end.isoformat()} "
                    f"(side={outcome.barrier_side}); differing: {sorted(differing)}. HZ-004 "
                    "history is append-only, so a recomputation that disagrees is a finding, "
                    "not an update"
                )
            return existing

        self._engine.execute(
            f"INSERT INTO {self.table_outcomes} ("  # nosec B608 -- table is a fixed dialect-selected relation; values are bound
            "outcome_id, tenant_id, geo_cell_id, period_start, period_end, "
            "original_demand, absorbed_demand, remaining_demand, absorption_ratio, "
            "absorbing_store_count, under_realized, barrier_side, barrier_description, "
            "basis_source_ids, basis_at, absorption_policy_version_id, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(uuid4()),
                tenant_id,
                outcome.cell_id,
                outcome.period_start.isoformat(),
                outcome.period_end.isoformat(),
                outcome.original_demand,
                outcome.absorbed_demand,
                outcome.remaining_demand,
                outcome.absorption_ratio,
                outcome.absorbing_store_count,
                outcome.under_realized,
                outcome.barrier_side,
                outcome.barrier_description,
                json.dumps(list(outcome.basis_source_ids)),
                outcome.basis_at.isoformat(),
                outcome.absorption_policy_version_id,
                datetime.now(UTC).isoformat(),
            ),
        )
        return outcome


class DurableListingRepository:
    """Durable mirror of ``InMemoryListingRepository`` (ODP-FLOW-002).

    Dedup keys (source and property) live in their own collection so
    ``has_duplicate`` still rejects a re-imported listing after a restart, and
    converted candidate sites persist so the SiteScore inbox survives one too.
    """

    _LISTINGS = "listing.listings"
    _ADDRESSES = "listing.addresses"
    _CANDIDATES = "listing.candidates"
    _DEDUP = "listing.dedup_keys"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @property
    def tenant_id(self) -> str:
        return getattr(self._store, "tenant_id", "")

    def native_sql_tenant(self) -> str | None:
        """Return the tenant only when this port can read normalized SQL owners.

        This is the single native-ownership capability for the candidate
        read/save port; callers holding another repository never probe SQL.
        """
        from shared.infrastructure.persistence.canonical_intakes_sql import (
            _valid_uuid,
            native_intake_tables_available,
        )

        engine = getattr(self._store, "engine", None)
        if engine is None or getattr(engine, "dialect", None) != "postgresql":
            return None
        tenant = _valid_uuid(self.tenant_id)
        if tenant is None:
            return None
        if not native_intake_tables_available(engine):
            return None
        return tenant

    def has_duplicate(self, key: ListingDedupKey) -> bool:
        return (
            self._store.get(self._DEDUP, key.source_key) is not None
            or self._store.get(self._DEDUP, key.property_key) is not None
        )

    def save_listing(
        self, listing: Listing, address: AddressLocation | None = None, key: ListingDedupKey | None = None
    ) -> None:
        native_tenant = self.native_sql_tenant()
        if native_tenant is not None:
            from shared.infrastructure.persistence.canonical_intakes_sql import (
                is_native_sql_owned,
                prove_native_listing_candidate_relation,
            )

            engine = self._store.engine
            with engine.lock:
                if is_native_sql_owned(engine, native_tenant, listing_id=listing.listing_id):
                    if listing.listing_status == "candidate":
                        prove_native_listing_candidate_relation(
                            engine,
                            native_tenant,
                            listing_id=listing.listing_id,
                            candidate_site_id=getattr(listing, "candidate_site_id", None),
                            promotion_decision_id=getattr(listing, "promotion_decision_id", None),
                        )
                        return
                    raise ValueError("NATIVE_LISTING_DIRECT_MUTATION_DENIED")
        if address is None or key is None:
            raise ValueError("address and key are required for retained document listing save")
        self._store.put(self._LISTINGS, listing.listing_id, listing)
        self._store.put(self._ADDRESSES, address.address_id, address)
        self._store.put(self._DEDUP, key.source_key, True)
        self._store.put(self._DEDUP, key.property_key, True)

    @contextmanager
    def candidate_guard(self, candidate_id: str) -> Iterator[None]:
        """Owned review writes and ordinary candidate writers share this fence.

        Report publishers acquire report_guard before this guard. Review owners
        use that same order; this primitive never acquires a report/job lock.
        """
        engine = self._store.engine
        with engine.lock, engine.transaction():
            if getattr(engine, "dialect", None) == "postgresql":
                key = "listing.candidate:" + json.dumps([self.tenant_id, candidate_id], separators=(",", ":"))
                engine.query_one("SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked", (key,))
            elif not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def save_candidate(self, candidate: CandidateSiteDraft) -> None:
        # A report/delivery refresh owns score fields, never the human review
        # pointer or lifecycle. Preserve those fields from the physical row so
        # a stale full draft cannot erase a concurrently committed submission.
        from copy import deepcopy
        from dataclasses import replace
        candidate_id = candidate.candidate_site.candidate_site_id
        with self.candidate_guard(candidate_id):
            native_tenant = self.native_sql_tenant()
            if native_tenant is not None:
                from shared.infrastructure.persistence.canonical_intakes_sql import (
                    is_native_sql_owned,
                    save_native_candidate_cas,
                )

                engine = self._store.engine
                promo_id = getattr(candidate.candidate_site, "promotion_decision_id", None)
                if getattr(candidate, "parent_owner", None) == "native_sql" or is_native_sql_owned(
                    engine, native_tenant, candidate_site_id=candidate_id, promotion_decision_id=promo_id,
                ):
                    save_native_candidate_cas(engine, native_tenant, candidate)
                    return
            existing = self._store.get(self._CANDIDATES, candidate_id)
            if existing is not None and (existing.review_id or existing.candidate_site.site_status in {"approved", "opened"}):
                candidate = deepcopy(candidate)
                candidate.review_id = existing.review_id
                candidate.candidate_site = replace(candidate.candidate_site, site_status=existing.candidate_site.site_status)
            self._store.put(self._CANDIDATES, candidate_id, candidate)

    def save_review_candidate(self, candidate: CandidateSiteDraft, *, expected_review_id: str | None,
                              expected_state: str) -> None:
        candidate_id = candidate.candidate_site.candidate_site_id
        with self.candidate_guard(candidate_id):
            native_tenant = self.native_sql_tenant()
            if native_tenant is not None:
                from shared.infrastructure.persistence.canonical_intakes_sql import (
                    is_native_sql_owned,
                    reconstruct_native_candidate_draft,
                    save_native_candidate_cas,
                )

                engine = self._store.engine
                if is_native_sql_owned(engine, native_tenant, candidate_site_id=candidate_id):
                    current = reconstruct_native_candidate_draft(
                        engine, native_tenant, candidate_id, document_store=self._store, lock_mode=2,
                    )
                    if current is None or current.review_id != expected_review_id:
                        raise ValueError("CANDIDATE_REVIEW_PRECONDITION_CONFLICT")
                    save_native_candidate_cas(
                        engine, native_tenant, candidate, expected_state=expected_state,
                    )
                    return
            existing = self._store.get(self._CANDIDATES, candidate_id)
            if (existing is None or existing.review_id != expected_review_id
                    or existing.candidate_site.site_status != expected_state):
                raise ValueError("CANDIDATE_REVIEW_PRECONDITION_CONFLICT")
            self._store.put(self._CANDIDATES, candidate_id, candidate)

    def get_candidate(self, candidate_id: str) -> CandidateSiteDraft | None:
        native_tenant = self.native_sql_tenant()
        if native_tenant is not None:
            from shared.infrastructure.persistence.canonical_intakes_sql import (
                reconstruct_native_candidate_draft,
            )

            engine = self._store.engine
            with engine.lock:
                candidate = reconstruct_native_candidate_draft(
                    engine, native_tenant, candidate_id, document_store=self._store,
                )
                if candidate is not None:
                    return candidate
        return self._store.get(self._CANDIDATES, candidate_id)

    def list_candidates(self) -> list[CandidateSiteDraft]:
        native_tenant = self.native_sql_tenant()
        if native_tenant is not None:
            from shared.infrastructure.persistence.canonical_intakes_sql import (
                list_native_candidate_drafts,
            )

            engine = self._store.engine
            with engine.lock:
                native = list_native_candidate_drafts(engine, native_tenant, document_store=self._store)
                native_ids = {item.candidate_site.candidate_site_id for item in native}
                retained = [
                    item for item in self._store.list_all(self._CANDIDATES)
                    if item.candidate_site.candidate_site_id not in native_ids
                ]
                return [*native, *retained]
        return self._store.list_all(self._CANDIDATES)

    def list_listings(self) -> list[Listing]:
        """Project retained listings plus native listings owned by an SQL candidate.

        Native identity/intake rows without a candidate_sites relation were never
        part of this candidate-facing listing projection; they stay out of it
        (and their ids still suppress any same-id document row). Candidate-owned
        native rows fail closed exactly like ``list_candidates``.
        """
        native_tenant = self.native_sql_tenant()
        if native_tenant is not None:
            from modules.listing.domain.intake_states import DomainValidationError
            from shared.infrastructure.persistence.canonical_intakes_sql import (
                _ensure_tenant_context,
                load_native_listing_bundle,
                prove_native_listing_candidate_relation,
            )

            engine = self._store.engine
            with engine.lock:
                _ensure_tenant_context(engine, native_tenant)
                native_ids = {
                    str(row["listing_id"]) for row in engine.query(
                        "SELECT listing_id FROM expansion.listings WHERE tenant_id=?",
                        (native_tenant,),
                    )
                }
                rows = engine.query(
                    "SELECT source_listing_id AS listing_id,min(created_at) AS first_candidate_at "
                    "FROM expansion.candidate_sites WHERE tenant_id=? "
                    "GROUP BY source_listing_id ORDER BY first_candidate_at,source_listing_id",
                    (native_tenant,),
                )
                native: list[Listing] = []
                for row in rows:
                    lid = str(row["listing_id"])
                    native_ids.add(lid)
                    try:
                        prove_native_listing_candidate_relation(engine, native_tenant, listing_id=lid)
                        has_cand = True
                    except DomainValidationError:
                        has_cand = False
                    bundle = load_native_listing_bundle(
                        engine, native_tenant, lid,
                        domain_status="candidate" if has_cand else None,
                    )
                    native.append(bundle["domain_listing"])
                retained = [
                    item for item in self._store.list_all(self._LISTINGS)
                    if item.listing_id not in native_ids
                ]
                return [*native, *retained]
        return self._store.list_all(self._LISTINGS)

    def get_listing(self, listing_id: str) -> Listing | None:
        native_tenant = self.native_sql_tenant()
        if native_tenant is not None:
            from modules.listing.domain.intake_states import DomainValidationError
            from shared.infrastructure.persistence.canonical_intakes_sql import (
                is_native_sql_owned,
                load_native_listing_bundle,
                prove_native_listing_candidate_relation,
            )

            engine = self._store.engine
            with engine.lock:
                if is_native_sql_owned(engine, native_tenant, listing_id=listing_id):
                    try:
                        prove_native_listing_candidate_relation(engine, native_tenant, listing_id=listing_id)
                        has_cand = True
                    except DomainValidationError:
                        has_cand = False
                    bundle = load_native_listing_bundle(
                        engine, native_tenant, listing_id,
                        domain_status="candidate" if has_cand else None,
                    )
                    return bundle["domain_listing"]
        return self._store.get(self._LISTINGS, listing_id)

    def native_listing_history(self, listing_id: str) -> dict[str, Any] | None:
        """Return a listing's SQL revisions and corrections, or ``None`` when SQL does not own it."""
        native_tenant = self.native_sql_tenant()
        if native_tenant is None:
            return None
        from shared.infrastructure.persistence.canonical_intakes_sql import (
            is_native_sql_owned,
            load_native_listing_history,
        )

        engine = self._store.engine
        with engine.lock, engine.transaction():
            if not is_native_sql_owned(engine, native_tenant, listing_id=listing_id):
                return None
            return load_native_listing_history(engine, native_tenant, listing_id)

    def get_address(self, address_id: str) -> AddressLocation | None:
        native_tenant = self.native_sql_tenant()
        if native_tenant is not None:
            from shared.infrastructure.persistence.canonical_intakes_sql import (
                _row_to_domain_address,
                _valid_uuid,
            )

            aid = _valid_uuid(address_id)
            if aid is not None:
                engine = self._store.engine
                with engine.lock:
                    row = engine.query_one(
                        "SELECT address_id,raw_address,normalized_address,city,district,village,road,"
                        "latitude,longitude,geocode_precision,geocode_confidence,h3_res_8,h3_res_9,h3_res_10,"
                        "manual_override_flag,tenant_id,revision FROM core.address_locations "
                        "WHERE address_id=? AND tenant_id=?",
                        (aid, native_tenant),
                    )
                    if row is not None:
                        return _row_to_domain_address(row)
        return self._store.get(self._ADDRESSES, address_id)

    def clear(self) -> None:
        for collection in (self._LISTINGS, self._ADDRESSES, self._CANDIDATES, self._DEDUP):
            self._store.delete_collection(collection)


class DurableDecisionStore:
    """Durable mirror of ``InMemoryDecisionStore`` (ODP-FLOW-002).

    Persists each open/terminal SiteScore decision and the frozen source report
    it was opened against, so ``/sitescore/decisions/{id}`` and an approval's
    realization inputs resolve correctly after a restart.
    """

    _DECISIONS = "sitescore.decisions"
    _REPORTS = "sitescore.decision_reports"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @property
    def engine(self) -> Any:
        return self._store.engine

    @property
    def tenant_id(self) -> str:
        return getattr(self._store, "tenant_id", "")

    def save_decision(self, decision: SiteScoreDecision) -> None:
        self._store.put(self._DECISIONS, decision.decision_id, decision)

    def save_report(self, decision_id: str, report: SiteScoreReport) -> None:
        """Every retained-report writer shares the immutable insert contract."""
        self.retain_report_once(decision_id, report)

    def retain_report_once(self, decision_id: str, report: SiteScoreReport) -> None:
        if not self._store.put_if_absent(self._REPORTS, decision_id, report):
            if self.get_report(decision_id) != report:
                raise ValueError("DECISION_RETAINED_REPORT_IMMUTABLE")

    def save_decision_version(self, decision: SiteScoreDecision, *, expected_version: int) -> None:
        base = getattr(self._store, "_store", self._store)
        collection = (self._store._collection(self._DECISIONS)
                      if hasattr(self._store, "_collection") else self._DECISIONS)
        if not base.replace_version(collection, decision.decision_id, decision, expected_version=expected_version):
            raise ValueError("DECISION_VERSION_CONFLICT")

    def get_decision(self, decision_id: str) -> SiteScoreDecision | None:
        return self._store.get(self._DECISIONS, decision_id)

    def get_report(self, decision_id: str) -> SiteScoreReport | None:
        return self._store.get(self._REPORTS, decision_id)

    def list_decisions(self) -> list[SiteScoreDecision]:
        return self._store.list_all(self._DECISIONS)


class DurableApprovalRepository:
    """Actual generic workflow signatures, keyed by their own approval UUID."""

    _COLLECTION = "workflow.approvals"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @property
    def engine(self) -> Any:
        return self._store.engine

    @property
    def tenant_id(self) -> str:
        return getattr(self._store, "tenant_id", "")

    def save(self, approval: Any) -> None:
        from shared.domain.models import Approval
        if not isinstance(approval, Approval) or approval.approval_status not in {
            "pending", "approved", "rejected", "returned", "escalated",
        } or not isinstance(approval.decision_id, str) or not approval.decision_id.strip() or not isinstance(
            approval.approval_id, str
        ) or not approval.approval_id.strip() or approval.approval_id == approval.decision_id:
            raise ValueError("canonical approval requires its own identity and an existing generic status")
        self._store.put(self._COLLECTION, approval.approval_id, approval)

    def get(self, approval_id: str) -> Any | None:
        return self._store.get(self._COLLECTION, approval_id)


class DurableRealizedSiteStore:
    """Durable mirror of ``InMemoryRealizedSiteStore`` (ODP-FLOW-002).

    Keyed by ``candidate_site_id`` so a realized approval keeps appearing in
    ``/sitescore/realized`` after a restart, matching the durable audit trail.
    """

    _C = "sitescore.realized"

    def __init__(self, store: SqliteDocumentStore) -> None:
        self._store = store

    @property
    def tenant_id(self) -> str:
        return getattr(self._store, "tenant_id", "")

    def put(self, site: RealizedSite) -> None:
        self._store.put(self._C, site.candidate_site_id, site)

    def get(self, candidate_site_id: str) -> RealizedSite | None:
        return self._store.get(self._C, candidate_site_id)

    def list_realized(self) -> list[RealizedSite]:
        return self._store.list_all(self._C)


__all__ = [
    "DurableAVMRepository",
    "DurableAdLiftRepository",
    "DurableArtifactStore",
    "DurableApprovalRepository",
    "DurableDecisionStore",
    "DurableForecastOpsRepository",
    "DurableHeatZoneCompositionRepository",
    "DurableHeatZoneResultStore",
    "DurableInterventionRepository",
    "DurableLabelRegistry",
    "DurableLearningHubRepository",
    "DurableListingRepository",
    "DurableMergeSplitEvidenceRepository",
    "DurableNetPlanRepository",
    "DurablePriceOpsRepository",
    "DurableRealizedSiteStore",
    "DurableSiteScoreRepository",
    "InMemoryTenantRepository",
    "DurableTenantRepository",
    "InMemoryBrandRepository",
    "DurableBrandRepository",
    "InMemoryAddressLocationRepository",
    "DurableAddressLocationRepository",
    "InMemoryStoreRepository",
    "DurableStoreRepository",
    "InMemoryMachineRepository",
    "DurableMachineRepository",
    "InMemoryTransactionRepository",
    "DurableTransactionRepository",
    "InMemoryMachineCycleRepository",
    "DurableMachineCycleRepository",
]
