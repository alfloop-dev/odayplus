from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import uuid4

from models.shared_ml.output_contracts import (
    SITESCORE_OUTPUT_TRANSFORM,
    require_output_contract,
    sitescore_90d_sum_to_monthly,
)
from modules.sitescore.domain.brand_transfer import (
    DEFAULT_MIN_SAMPLE_SIZE,
    DEFAULT_STALENESS_THRESHOLD_DAYS,
    SIMULATED_VALIDATION_NOTICE,
    BrandTransferDataOrigin,
    BrandTransferEvaluation,
    BrandTransferState,
    compute_transfer_confidence,
)
from shared.domain.models import (
    MEASUREMENT_MEASURED,
    MEASUREMENT_UNMEASURED,
    normalize_observed_count,
)

SITESCORE_MODEL_VERSION = "sitescore-baseline-v1"
SITESCORE_FEATURE_VERSION = "candidate-site-view-v2"

# Mature monthly revenue ceiling (TWD) for a fully-demanded ODay G2 site.
FORMAT_REVENUE_CAPACITY = 500_000.0
# Horizon ramp multipliers applied to the mature monthly revenue.
HORIZON_RAMP = {"m1": 0.45, "m3": 0.70, "m6": 0.90, "m12": 1.00}

# Decision thresholds (months / ratios).
GO_PAYBACK_MONTHS = 36.0
REJECT_PAYBACK_MONTHS = 72.0
GO_MIN_CONFIDENCE = 0.55
INVESTIGATE_MAX_CONFIDENCE = 0.40
GO_MIN_RENT_REASONABLENESS = 0.50
REJECT_MAX_RENT_REASONABLENESS = 0.25
GO_MAX_CANNIBALIZATION = 0.60
REJECT_MIN_CANNIBALIZATION = 0.85
PAYBACK_CAP_MONTHS = 999.0

# Brand-transfer scoring parameters (fail-closed: missing/stale/insufficient
# observations never inject a synthetic ratio and explicitly degrade confidence).
BRAND_TRANSFER_REVENUE_WEIGHT = 0.25
BRAND_TRANSFER_MISSING_CONFIDENCE_FACTOR = 0.85
BRAND_TRANSFER_STALE_CONFIDENCE_FACTOR = 0.78
BRAND_TRANSFER_INSUFFICIENT_SAMPLE_CONFIDENCE_FACTOR = 0.80
BRAND_TRANSFER_INVALID_CLASSIFICATION_CONFIDENCE_FACTOR = 0.75
BRAND_TRANSFER_INVALID_DENOMINATOR_CONFIDENCE_FACTOR = 0.75
BRAND_TRANSFER_POSITIVE_FACTOR_MIN_RATIO = 0.12


class SiteScoreRecommendation(StrEnum):
    GO = "GO"
    WAIT = "WAIT"
    REJECT = "REJECT"
    INVESTIGATE = "INVESTIGATE"


class SiteScoreFeatureInputError(ValueError):
    """An input validation error with a stable reason for the score job receipt."""

    MISSING_FEATURES = "SITESCORE_FEATURES_MISSING"
    STALE_SNAPSHOT = "SITESCORE_FEATURE_SNAPSHOT_STALE"
    INVALID_FEATURES = "SITESCORE_FEATURES_INVALID"
    CODES = (MISSING_FEATURES, STALE_SNAPSHOT, INVALID_FEATURES)

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Interval:
    """P10/P50/P90 prediction band."""

    p10: float
    p50: float
    p90: float

    def to_dict(self) -> dict[str, float]:
        return {"p10": self.p10, "p50": self.p50, "p90": self.p90}


@dataclass(frozen=True)
class RevenuePredictionBand:
    """Model-produced mature monthly revenue prediction."""

    p10: float
    p50: float
    p90: float


@dataclass(frozen=True)
class SiteScoreFeatureInput:
    """Feature vector for scoring one candidate site."""

    candidate_site_id: str
    tenant_id: str = ""
    target_format_code: str = "ODAY_G2"
    feature_snapshot_time: datetime | None = None
    view_version: str = SITESCORE_FEATURE_VERSION
    heat_zone_id: str = ""
    h3_index: str = ""
    latitude: float = 0.0
    longitude: float = 0.0
    geocode_confidence: float = 0.0
    prior_90d_cell_net_revenue: float | None = None
    prior_90d_cell_transaction_count: int | None = None
    prior_90d_cell_store_count: int | None = None
    heat_zone_score: float = 0.0  # 0..100 demand signal from HeatZone Radar
    poi_demand_index: float = 0.0  # 0..1 fallback demand when heat_zone_score missing
    monthly_rent: float | None = None
    area_ping: float = 0.0
    frontage_m: float = 0.0
    competitor_count: int = 0
    own_store_count_nearby: int = 0  # cannibalization driver
    comparable_store_count: int = 0
    comparable_monthly_revenue_p50: float = 0.0
    buildout_capex: float | None = None
    gross_margin_ratio: float | None = None
    average_confidence: float | None = None
    data_quality_score: float | None = None
    source_snapshot_ids: tuple[str, ...] = ()
    target_brand_id: str = ""
    brand_transfer_ratio: float | None = None
    brand_transfer_confidence: float | None = None
    brand_transfer_quality_score: float | None = None
    brand_transfer_state: str | None = None
    brand_transfer_freshness_days: int | None = None
    brand_transfer_sample_size: int | None = None
    brand_transfer_staleness_threshold_days: int | None = None
    brand_transfer_min_sample_size: int | None = None
    brand_transfer_evaluated_at: datetime | None = None
    brand_transfer_source_references: tuple[str, ...] = ()
    brand_transfer_data_origin: str | None = None
    brand_transfer_simulated_notice: str | None = None

    @property
    def rent_per_ping(self) -> float | None:
        if self.monthly_rent is None:
            return None
        if self.area_ping <= 0:
            return 0.0
        return self.monthly_rent / self.area_ping

    def with_brand_transfer_evaluation(
        self, evaluation: BrandTransferEvaluation
    ) -> SiteScoreFeatureInput:
        """Return a copy enriched with an evaluated brand-transfer signal."""
        # Replace any previously attached brand-transfer snapshot lineage so
        # re-evaluation at a new as_of never retains stale snapshot references.
        base_snapshots = tuple(
            sid for sid in self.source_snapshot_ids if not sid.startswith("brand-transfer:")
        )
        merged_snapshots = tuple(
            dict.fromkeys((*base_snapshots, *evaluation.source_snapshot_ids))
        )
        return replace(
            self,
            brand_transfer_ratio=evaluation.transfer_ratio,
            brand_transfer_confidence=evaluation.confidence,
            brand_transfer_quality_score=evaluation.data_quality_score,
            brand_transfer_state=evaluation.state.value,
            brand_transfer_freshness_days=evaluation.freshness_days,
            brand_transfer_sample_size=evaluation.sample_size,
            brand_transfer_staleness_threshold_days=evaluation.staleness_threshold_days,
            brand_transfer_min_sample_size=evaluation.min_sample_size,
            brand_transfer_evaluated_at=evaluation.evaluated_at,
            brand_transfer_source_references=evaluation.source_references,
            brand_transfer_data_origin=evaluation.data_origin,
            brand_transfer_simulated_notice=evaluation.simulated_notice,
            source_snapshot_ids=merged_snapshots,
        )

    def without_brand_transfer(self) -> SiteScoreFeatureInput:
        """Return a copy with no target brand and no brand-transfer signal.

        Used when no target brand can be bound: every caller-supplied
        brand-transfer field and snapshot reference is dropped, so the report
        records an unmodelled (not evaluated) transfer instead of trusting it.
        """
        return replace(
            self,
            target_brand_id="",
            brand_transfer_ratio=None,
            brand_transfer_confidence=None,
            brand_transfer_quality_score=None,
            brand_transfer_state=None,
            brand_transfer_freshness_days=None,
            brand_transfer_sample_size=None,
            brand_transfer_staleness_threshold_days=None,
            brand_transfer_min_sample_size=None,
            brand_transfer_evaluated_at=None,
            brand_transfer_source_references=(),
            brand_transfer_data_origin=None,
            brand_transfer_simulated_notice=None,
            source_snapshot_ids=tuple(
                sid for sid in self.source_snapshot_ids if not sid.startswith("brand-transfer:")
            ),
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> SiteScoreFeatureInput:
        prior_rev = data.get("prior_90d_cell_net_revenue")
        prior_tx = data.get("prior_90d_cell_transaction_count")
        prior_st = data.get("prior_90d_cell_store_count")
        feat_time_raw = data.get("feature_snapshot_time")

        return cls(
            candidate_site_id=str(data["candidate_site_id"]),
            tenant_id=str(data.get("tenant_id") or ""),
            target_format_code=str(data.get("target_format_code") or "ODAY_G2"),
            feature_snapshot_time=_parse_datetime(feat_time_raw) if feat_time_raw else None,
            view_version=str(data.get("view_version") or SITESCORE_FEATURE_VERSION),
            heat_zone_id=str(data.get("heat_zone_id") or ""),
            h3_index=str(data.get("h3_index") or data.get("heat_zone_id") or ""),
            latitude=float(data.get("latitude") or 0.0),
            longitude=float(data.get("longitude") or 0.0),
            geocode_confidence=_bounded(_first_present(data, "geocode_confidence", default=0.0)),
            prior_90d_cell_net_revenue=float(prior_rev) if prior_rev is not None else None,
            prior_90d_cell_transaction_count=normalize_observed_count(prior_tx),
            prior_90d_cell_store_count=normalize_observed_count(prior_st),
            heat_zone_score=float(
                _first_present(data, "heat_zone_score", "heatZoneScore", default=0.0)
            ),
            poi_demand_index=_bounded(
                _first_present(data, "poi_demand_index", "poiDemandIndex", default=0.0)
            ),
            monthly_rent=_financial_number(
                _first_present(data, "monthly_rent", "rent_amount", "rent", default=None)
            ),
            area_ping=float(_first_present(data, "area_ping", "area", default=0.0)),
            frontage_m=float(_first_present(data, "frontage_m", "frontage", default=0.0)),
            competitor_count=int(_first_present(data, "competitor_count", default=0)),
            own_store_count_nearby=int(
                _first_present(data, "own_store_count_nearby", "own_store_count", default=0)
            ),
            comparable_store_count=int(
                _first_present(data, "comparable_store_count", "comparable_stores", default=0)
            ),
            comparable_monthly_revenue_p50=float(
                _first_present(
                    data, "comparable_monthly_revenue_p50", "comparable_revenue", default=0.0
                )
            ),
            buildout_capex=_financial_number(
                _first_present(data, "buildout_capex", "capex", default=None)
            ),
            gross_margin_ratio=_financial_number(
                _first_present(data, "gross_margin_ratio", "gross_margin", default=None),
                maximum=1,
            ),
            average_confidence=(
                _bounded(raw_conf)
                if (
                    raw_conf := _first_present(
                        data, "average_confidence", "confidence", default=None
                    )
                )
                is not None
                else None
            ),
            data_quality_score=(
                _bounded(raw_dq)
                if (
                    raw_dq := _first_present(
                        data, "data_quality_score", "data_quality", default=None
                    )
                )
                is not None
                else None
            ),
            source_snapshot_ids=tuple(str(v) for v in data.get("source_snapshot_ids", ())),
            target_brand_id=str(data.get("target_brand_id") or ""),
            brand_transfer_ratio=_financial_number(
                data.get("brand_transfer_ratio"), maximum=1.0
            ),
            brand_transfer_confidence=_financial_number(
                data.get("brand_transfer_confidence"), maximum=1.0
            ),
            brand_transfer_quality_score=_financial_number(
                data.get("brand_transfer_quality_score"), maximum=1.0
            ),
            brand_transfer_state=(
                str(data["brand_transfer_state"])
                if data.get("brand_transfer_state") is not None
                else None
            ),
            brand_transfer_freshness_days=(
                int(data["brand_transfer_freshness_days"])
                if data.get("brand_transfer_freshness_days") is not None
                and not isinstance(data.get("brand_transfer_freshness_days"), bool)
                else None
            ),
            brand_transfer_sample_size=(
                int(data["brand_transfer_sample_size"])
                if data.get("brand_transfer_sample_size") is not None
                and not isinstance(data.get("brand_transfer_sample_size"), bool)
                else None
            ),
            brand_transfer_staleness_threshold_days=(
                int(data["brand_transfer_staleness_threshold_days"])
                if data.get("brand_transfer_staleness_threshold_days") is not None
                and not isinstance(data.get("brand_transfer_staleness_threshold_days"), bool)
                else None
            ),
            brand_transfer_min_sample_size=(
                int(data["brand_transfer_min_sample_size"])
                if data.get("brand_transfer_min_sample_size") is not None
                and not isinstance(data.get("brand_transfer_min_sample_size"), bool)
                else None
            ),
            brand_transfer_evaluated_at=(
                _parse_datetime(data["brand_transfer_evaluated_at"])
                if data.get("brand_transfer_evaluated_at")
                else None
            ),
            brand_transfer_source_references=tuple(
                str(v) for v in data.get("brand_transfer_source_references", ())
            ),
            brand_transfer_data_origin=(
                str(data["brand_transfer_data_origin"])
                if data.get("brand_transfer_data_origin") is not None
                else None
            ),
            brand_transfer_simulated_notice=(
                str(data["brand_transfer_simulated_notice"])
                if data.get("brand_transfer_simulated_notice") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class SiteScoreReport:
    """Versioned SiteScore report for a candidate site."""

    sitescore_run_id: str
    candidate_site_id: str
    target_format_code: str
    recommendation: SiteScoreRecommendation
    m1: Interval
    m3: Interval
    m6: Interval
    m12: Interval
    payback_period: Interval | None
    payback_p50_months: float | None
    rent_reasonableness: float | None
    cannibalization_risk: float
    comparable_stores: int
    key_positive_factors: tuple[str, ...]
    key_negative_factors: tuple[str, ...]
    confidence: float
    model_version: str
    feature_version: str
    feature_snapshot_time: datetime
    prediction_origin_time: datetime
    scored_at: datetime
    # ``confidence`` above is the *scoring* figure and stays numeric: an
    # abstaining site is scored with the widest band and the lowest
    # recommendation tier rather than being dropped. ``confidence_status``
    # records whether that figure was measured at all, so the canonical
    # ``Prediction`` this report produces can express absence as NULL instead
    # of persisting an abstention as a measured 0.0.
    confidence_status: str = MEASUREMENT_MEASURED
    heat_zone_id: str = ""
    source_snapshot_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    report_version: int = 1
    report_id: str = field(default_factory=lambda: str(uuid4()))
    # Retain the actual legacy calculation inputs, never a current global
    # template. Historical reports without them remain readable, but their
    # finite payback alone cannot prove that inputs were supplied. These are
    # calculation assumptions, not source admission or V3 financial approval.
    buildout_capex: float | None = None
    gross_margin_ratio: float | None = None
    monthly_rent: float | None = None
    brand_transfer_state: str = BrandTransferState.MISSING.value
    brand_transfer_ratio: float | None = None
    brand_transfer_confidence: float | None = None
    brand_transfer_source_references: tuple[str, ...] = ()
    brand_transfer_data_origin: str | None = None
    brand_transfer_simulated_notice: str | None = None
    feasibility_assessment: dict[str, Any] | None = None
    economics_assessment: dict[str, Any] | None = None
    sitescore_v3_assessment: dict[str, Any] | None = None
    decision_provenance: dict[str, Any] | None = None
    missing_data_reasons: tuple[dict[str, Any], ...] = ()

    @property
    def has_financial_result(self) -> bool:
        econ = getattr(self, "economics_assessment", None)
        if isinstance(econ, Mapping) and econ.get("status") == "available":
            return True
        inputs = (
            _financial_number(getattr(self, "buildout_capex", None)),
            _financial_number(getattr(self, "gross_margin_ratio", None), maximum=1),
            _financial_number(getattr(self, "monthly_rent", None)),
        )
        if any(value is None for value in inputs) or not isinstance(self.payback_period, Interval):
            return False
        values = tuple(_financial_number(value) for value in (
            self.payback_period.p10, self.payback_period.p50, self.payback_period.p90,
            self.payback_p50_months,
        ))
        return (all(value is not None for value in values)
                and values[0] <= values[1] <= values[2] and values[1] == values[3])

    @property
    def horizons(self) -> dict[str, Interval]:
        return {"m1": self.m1, "m3": self.m3, "m6": self.m6, "m12": self.m12}

    def baseline_trajectory(self) -> dict[str, float]:
        """P50 monthly-revenue baseline used for later realization tracking."""
        return {key: interval.p50 for key, interval in self.horizons.items()}

    def with_version(self, *, report_version: int, report_id: str) -> SiteScoreReport:
        return SiteScoreReport(
            **{**self.__dict__, "report_version": report_version, "report_id": report_id}
        )

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "sitescore_run_id": self.sitescore_run_id,
            "report_id": self.report_id,
            "report_version": self.report_version,
            "candidate_site_id": self.candidate_site_id,
            "target_format_code": self.target_format_code,
            "recommendation": self.recommendation.value,
            "m1": self.m1.to_dict(),
            "m3": self.m3.to_dict(),
            "m6": self.m6.to_dict(),
            "m12": self.m12.to_dict(),
            "payback_period": self.payback_period.to_dict() if self.payback_period is not None else None,
            "payback_p50_months": self.payback_p50_months,
            "rent_reasonableness": self.rent_reasonableness,
            "cannibalization_risk": self.cannibalization_risk,
            "comparable_stores": self.comparable_stores,
            "key_positive_factors": list(self.key_positive_factors),
            "key_negative_factors": list(self.key_negative_factors),
            "confidence": self.confidence,
            "confidence_status": self.confidence_status,
            "model_version": self.model_version,
            "feature_version": self.feature_version,
            "feature_snapshot_time": self.feature_snapshot_time.isoformat(),
            "prediction_origin_time": self.prediction_origin_time.isoformat(),
            "scored_at": self.scored_at.isoformat(),
            "heat_zone_id": self.heat_zone_id,
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "warnings": list(self.warnings),
        }
        # An old unpickled report has no instance attributes for new inputs.
        # Keep its original canonical JSON/hash rather than append null keys.
        payload.update({name: self.__dict__[name] for name in
            ("buildout_capex", "gross_margin_ratio", "monthly_rent") if name in self.__dict__})
        for name in (
            "brand_transfer_state",
            "brand_transfer_ratio",
            "brand_transfer_confidence",
            "brand_transfer_data_origin",
            "brand_transfer_simulated_notice",
        ):
            if name in self.__dict__:
                payload[name] = self.__dict__[name]
        if "brand_transfer_source_references" in self.__dict__:
            payload["brand_transfer_source_references"] = list(
                self.__dict__["brand_transfer_source_references"]
            )
        for name in (
            "feasibility_assessment",
            "economics_assessment",
            "sitescore_v3_assessment",
            "decision_provenance",
        ):
            value = self.__dict__.get(name)
            if value is not None:
                payload[name] = value
        if "missing_data_reasons" in self.__dict__ and (
            bool(self.__dict__["missing_data_reasons"])
            or self.__dict__.get("sitescore_v3_assessment") is not None
        ):
            payload["missing_data_reasons"] = list(self.__dict__["missing_data_reasons"])
        return payload

    def to_summary_dict(self) -> dict[str, Any]:
        """Camel-cased shape matching the SiteScoreReportSummary contract (ODP-UX)."""
        summary: dict[str, Any] = {
            "candidateSiteId": self.candidate_site_id,
            "reportVersion": self.report_version,
            "recommendation": self.recommendation.value,
            "m1": self.m1.to_dict(),
            "m3": self.m3.to_dict(),
            "m6": self.m6.to_dict(),
            "m12": self.m12.to_dict(),
            "paybackPeriod": self.payback_period.to_dict() if self.payback_period is not None else None,
            "rentReasonableness": self.rent_reasonableness,
            "cannibalizationRisk": self.cannibalization_risk,
            "comparableStores": self.comparable_stores,
            "keyPositiveFactors": list(self.key_positive_factors),
            "keyNegativeFactors": list(self.key_negative_factors),
            "confidence": self.confidence,
            "confidenceStatus": self.confidence_status,
            "modelVersion": self.model_version,
            "featureSnapshotTime": self.feature_snapshot_time.isoformat(),
            "brandTransferState": getattr(
                self, "brand_transfer_state", BrandTransferState.MISSING.value
            ),
            "brandTransferRatio": getattr(self, "brand_transfer_ratio", None),
            "brandTransferConfidence": getattr(self, "brand_transfer_confidence", None),
            "brandTransferDataOrigin": getattr(self, "brand_transfer_data_origin", None),
            "brandTransferSimulatedNotice": getattr(
                self, "brand_transfer_simulated_notice", None
            ),
        }
        v3 = getattr(self, "sitescore_v3_assessment", None)
        feas = getattr(self, "feasibility_assessment", None)
        econ = getattr(self, "economics_assessment", None)
        prov = getattr(self, "decision_provenance", None)
        if any(item is not None for item in (v3, feas, econ, prov)):
            if isinstance(v3, Mapping):
                assessment = v3.get("assessment") if isinstance(v3.get("assessment"), Mapping) else {}
                summary["sitescoreV3"] = {
                    "documentId": v3.get("document_id"),
                    "manifestId": v3.get("manifest_id"),
                    "contractVersion": v3.get("contract_version"),
                    "decision": assessment.get("decision"),
                    "readiness": assessment.get("readiness"),
                    "availability": assessment.get("availability"),
                    "components": dict(assessment["components"])
                    if isinstance(assessment.get("components"), Mapping)
                    else None,
                    "reasons": list(assessment.get("reasons") or ()),
                    "sourceMarketContextSha256": v3.get("source_market_context_sha256"),
                }
            if isinstance(feas, Mapping):
                decision = feas.get("decision") if isinstance(feas.get("decision"), Mapping) else {}
                metadata = feas.get("metadata") if isinstance(feas.get("metadata"), Mapping) else {}
                summary["feasibility"] = {
                    "documentId": feas.get("document_id"),
                    "contractVersion": feas.get("contract_version"),
                    "recommendation": decision.get("recommendation"),
                    "reasons": list(decision.get("reasons") or ()),
                    "approvedSurveyIds": list(metadata.get("approved_survey_ids") or ()),
                    "bindingRecommendationAllowed": metadata.get("binding_recommendation_allowed"),
                    "policyVersion": metadata.get("policy_version"),
                    "sourceMarketContextId": metadata.get("source_market_context_id"),
                    "sourceMarketContextSha256": metadata.get("source_market_context_sha256"),
                }
            if isinstance(econ, Mapping):
                decision = econ.get("decision") if isinstance(econ.get("decision"), Mapping) else {}
                metrics = econ.get("metrics") if isinstance(econ.get("metrics"), Mapping) else {}
                payback = (
                    metrics.get("simple_payback")
                    if isinstance(metrics.get("simple_payback"), Mapping)
                    else {}
                )
                summary["economics"] = {
                    "status": econ.get("status"),
                    "documentId": econ.get("document_id"),
                    "contractVersion": econ.get("contract_version"),
                    "formatCode": econ.get("format_code"),
                    "formatVersion": econ.get("format_version"),
                    "assumptionVersion": econ.get("assumption_version"),
                    "engineVersion": econ.get("engine_version"),
                    "recommendation": decision.get("recommendation"),
                    "reasons": list(decision.get("reasons") or ()),
                    "riskFlags": list(decision.get("risk_flags") or ()),
                    "leveredNpv": metrics.get("levered_npv"),
                    "unleveredNpv": metrics.get("unlevered_npv"),
                    "leveredIrr": metrics.get("levered_irr"),
                    "simplePaybackMonths": payback.get("payback_months"),
                    "isPaybackCensored": payback.get("is_censored"),
                    "averageMonthlyEbitda": metrics.get("average_monthly_ebitda"),
                    "totalInitialCashOutlay": metrics.get("total_initial_cash_outlay"),
                    "missingFields": list(econ.get("missing_fields") or ()),
                    "errorCode": econ.get("error_code"),
                }
            if isinstance(prov, Mapping):
                summary["decisionProvenance"] = dict(prov)
            missing = getattr(self, "missing_data_reasons", ()) or ()
            summary["missingDataReasons"] = [dict(item) for item in missing]
        return summary


def score_sites(
    features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
    *,
    prediction_origin_time: datetime | None = None,
    scored_at: datetime | None = None,
) -> list[SiteScoreReport]:
    origin = prediction_origin_time or datetime.now(UTC)
    scored_time = scored_at or datetime.now(UTC)
    return [
        _score_feature(
            _coerce_feature(feature), prediction_origin_time=origin, scored_at=scored_time
        )
        for feature in features
    ]


def score_sites_from_model_predictions(
    features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
    predictions: Iterable[RevenuePredictionBand],
    *,
    model_version: str,
    output_transform: Mapping[str, Any] | None,
    prediction_origin_time: datetime | None = None,
    scored_at: datetime | None = None,
    model_consumes_brand_transfer: bool = False,
) -> list[SiteScoreReport]:
    """Build SiteScore reports from executable model revenue predictions.

    The revenue trajectory is supplied by the registered model rather than the
    deterministic POC baseline. Payback calculation and final decision authority
    are deferred to SiteEconomicsService, SiteFeasibilityService, and
    SiteScoreV3Service rather than legacy ``_payback()`` / ``_recommend()``.
    """

    origin = prediction_origin_time or datetime.now(UTC)
    scored_time = scored_at or datetime.now(UTC)
    feature_rows = [_coerce_feature(feature) for feature in features]
    prediction_rows = list(predictions)
    if len(feature_rows) != len(prediction_rows):
        raise ValueError("SiteScore feature and model prediction counts differ")
    transform = require_output_contract(
        output_transform,
        SITESCORE_OUTPUT_TRANSFORM,
    )
    converted_predictions: list[RevenuePredictionBand] = []
    for prediction in prediction_rows:
        p10, p50, p90 = sitescore_90d_sum_to_monthly(
            (prediction.p10, prediction.p50, prediction.p90),
            contract=transform,
        )
        converted_predictions.append(RevenuePredictionBand(p10=p10, p50=p50, p90=p90))
    prediction_rows = converted_predictions
    return [
        _score_feature(
            feature,
            prediction_origin_time=origin,
            scored_at=scored_time,
            mature_revenue_prediction=prediction,
            model_version=model_version,
            model_consumes_brand_transfer=model_consumes_brand_transfer,
            include_legacy_financials=False,
        )
        for feature, prediction in zip(feature_rows, prediction_rows, strict=True)
    ]


def score_site(
    feature: SiteScoreFeatureInput | Mapping[str, Any],
    *,
    prediction_origin_time: datetime | None = None,
    scored_at: datetime | None = None,
) -> SiteScoreReport:
    return score_sites(
        [feature], prediction_origin_time=prediction_origin_time, scored_at=scored_at
    )[0]


@dataclass(frozen=True)
class _ResolvedBrandTransfer:
    state: BrandTransferState
    effective_ratio: float | None
    effective_confidence: float | None
    data_origin: str | None
    simulated_notice: str | None
    evaluated: bool = True


def _brand_transfer_revenue_multiplier(brand_transfer_ratio: float | None) -> float:
    """Shared deterministic revenue multiplier for eligible brand-transfer ratios."""
    if brand_transfer_ratio is not None and brand_transfer_ratio > 0.0:
        return 1.0 + BRAND_TRANSFER_REVENUE_WEIGHT * brand_transfer_ratio
    return 1.0


def _resolve_brand_transfer(
    feature: SiteScoreFeatureInput,
    *,
    as_of: datetime | None = None,
) -> _ResolvedBrandTransfer:
    """Enforce fail-closed brand-transfer eligibility before scoring."""
    raw_ratio = _financial_number(feature.brand_transfer_ratio, maximum=1.0)
    raw_conf = _financial_number(feature.brand_transfer_confidence, maximum=1.0)
    if raw_conf is not None:
        raw_conf = min(0.98, raw_conf)

    origin = feature.brand_transfer_data_origin
    simulated_notice = (
        feature.brand_transfer_simulated_notice or SIMULATED_VALIDATION_NOTICE
        if origin in {BrandTransferDataOrigin.SIMULATED.value, "mixed"}
        else None
    )

    if feature.brand_transfer_state is not None:
        try:
            state = BrandTransferState(feature.brand_transfer_state)
        except ValueError:
            return _ResolvedBrandTransfer(
                state=BrandTransferState.MISSING,
                effective_ratio=None,
                effective_confidence=None,
                data_origin=origin,
                simulated_notice=simulated_notice,
            )
        if state not in {BrandTransferState.VALID, BrandTransferState.OBSERVED_ZERO}:
            return _ResolvedBrandTransfer(
                state=state,
                effective_ratio=None,
                effective_confidence=None,
                data_origin=origin,
                simulated_notice=simulated_notice,
            )
    elif raw_ratio is None:
        return _ResolvedBrandTransfer(
            state=BrandTransferState.MISSING,
            effective_ratio=None,
            effective_confidence=None,
            data_origin=origin,
            simulated_notice=simulated_notice,
            evaluated=bool(feature.target_brand_id),
        )

    if raw_ratio is None:
        return _ResolvedBrandTransfer(
            state=BrandTransferState.MISSING,
            effective_ratio=None,
            effective_confidence=None,
            data_origin=origin,
            simulated_notice=simulated_notice,
        )

    # Reject unbound caller state that lacks tenant and target brand binding.
    if not feature.tenant_id or not feature.target_brand_id:
        return _ResolvedBrandTransfer(
            state=BrandTransferState.MISSING,
            effective_ratio=None,
            effective_confidence=None,
            data_origin=origin,
            simulated_notice=simulated_notice,
        )

    effective_staleness = (
        min(feature.brand_transfer_staleness_threshold_days, DEFAULT_STALENESS_THRESHOLD_DAYS)
        if isinstance(feature.brand_transfer_staleness_threshold_days, int)
        and not isinstance(feature.brand_transfer_staleness_threshold_days, bool)
        and feature.brand_transfer_staleness_threshold_days >= 1
        else DEFAULT_STALENESS_THRESHOLD_DAYS
    )
    effective_min_sample = (
        max(feature.brand_transfer_min_sample_size, DEFAULT_MIN_SAMPLE_SIZE)
        if isinstance(feature.brand_transfer_min_sample_size, int)
        and not isinstance(feature.brand_transfer_min_sample_size, bool)
        and feature.brand_transfer_min_sample_size >= 1
        else DEFAULT_MIN_SAMPLE_SIZE
    )

    evaluated_at = feature.brand_transfer_evaluated_at
    elapsed_days = 0
    if evaluated_at is not None and as_of is not None:
        eval_utc = (
            evaluated_at.replace(tzinfo=UTC)
            if evaluated_at.tzinfo is None
            else evaluated_at.astimezone(UTC)
        )
        as_of_utc = as_of.replace(tzinfo=UTC) if as_of.tzinfo is None else as_of.astimezone(UTC)
        if as_of_utc < eval_utc:
            return _ResolvedBrandTransfer(
                state=BrandTransferState.MISSING,
                effective_ratio=None,
                effective_confidence=None,
                data_origin=origin,
                simulated_notice=simulated_notice,
            )
        elapsed_days = max(0, (as_of_utc.date() - eval_utc.date()).days)

    freshness_days = feature.brand_transfer_freshness_days
    if freshness_days is not None:
        if (
            isinstance(freshness_days, bool)
            or not isinstance(freshness_days, int)
            or freshness_days < 0
        ):
            return _ResolvedBrandTransfer(
                state=BrandTransferState.MISSING,
                effective_ratio=None,
                effective_confidence=None,
                data_origin=origin,
                simulated_notice=simulated_notice,
            )
        if freshness_days + elapsed_days > effective_staleness:
            return _ResolvedBrandTransfer(
                state=BrandTransferState.STALE,
                effective_ratio=None,
                effective_confidence=None,
                data_origin=origin,
                simulated_notice=simulated_notice,
            )

    sample_size = feature.brand_transfer_sample_size
    if sample_size is not None:
        if (
            isinstance(sample_size, bool)
            or not isinstance(sample_size, int)
            or sample_size < effective_min_sample
        ):
            return _ResolvedBrandTransfer(
                state=BrandTransferState.INSUFFICIENT_SAMPLE,
                effective_ratio=None,
                effective_confidence=None,
                data_origin=origin,
                simulated_notice=simulated_notice,
            )

    if raw_conf is None or raw_conf <= 0.0:
        return _ResolvedBrandTransfer(
            state=BrandTransferState.INSUFFICIENT_SAMPLE,
            effective_ratio=None,
            effective_confidence=None,
            data_origin=origin,
            simulated_notice=simulated_notice,
        )

    # Do not trust unbound caller payloads missing freshness, sample, or evaluation timestamp.
    if freshness_days is None or sample_size is None or evaluated_at is None:
        return _ResolvedBrandTransfer(
            state=BrandTransferState.MISSING,
            effective_ratio=None,
            effective_confidence=None,
            data_origin=origin,
            simulated_notice=simulated_notice,
        )

    max_stat_conf = compute_transfer_confidence(
        sample_size,
        raw_ratio,
        min_sample_size=effective_min_sample,
    )
    if max_stat_conf is None:
        return _ResolvedBrandTransfer(
            state=BrandTransferState.INSUFFICIENT_SAMPLE,
            effective_ratio=None,
            effective_confidence=None,
            data_origin=origin,
            simulated_notice=simulated_notice,
        )
    effective_conf = round(min(raw_conf, max_stat_conf), 4)

    normalized_state = (
        BrandTransferState.OBSERVED_ZERO if raw_ratio == 0.0 else BrandTransferState.VALID
    )
    return _ResolvedBrandTransfer(
        state=normalized_state,
        effective_ratio=raw_ratio,
        effective_confidence=effective_conf,
        data_origin=origin,
        simulated_notice=simulated_notice,
    )


def _score_feature(
    feature: SiteScoreFeatureInput,
    *,
    prediction_origin_time: datetime,
    scored_at: datetime,
    mature_revenue_prediction: RevenuePredictionBand | None = None,
    model_version: str = SITESCORE_MODEL_VERSION,
    model_consumes_brand_transfer: bool = False,
    include_legacy_financials: bool = True,
) -> SiteScoreReport:
    feature_snapshot_time, snapshot_time_missing = _resolve_feature_snapshot_time(
        feature, fallback=prediction_origin_time
    )
    demand = (
        _bounded(feature.heat_zone_score / 100.0)
        if feature.heat_zone_score
        else feature.poi_demand_index
    )
    brand_transfer = _resolve_brand_transfer(feature, as_of=prediction_origin_time)
    measured_confidence = _confidence(feature, brand_transfer=brand_transfer)
    # Abstention arithmetic stays numeric so an unmeasured site still gets the
    # widest band and the lowest recommendation tier; only the *reported*
    # figure carries the absence marker downstream.
    confidence = 0.0 if measured_confidence is None else measured_confidence
    confidence_status = (
        MEASUREMENT_UNMEASURED if measured_confidence is None else MEASUREMENT_MEASURED
    )
    if mature_revenue_prediction is None:
        mature_p50 = _mature_revenue(
            feature,
            demand,
            brand_transfer_ratio=brand_transfer.effective_ratio,
        )
        spread = (1.0 - confidence) * 0.40 + 0.12
        horizons = {key: _interval(mature_p50 * ramp, spread) for key, ramp in HORIZON_RAMP.items()}
    else:
        bt_multiplier = (
            1.0
            if model_consumes_brand_transfer
            else _brand_transfer_revenue_multiplier(brand_transfer.effective_ratio)
        )
        adjusted_p10 = max(0.0, float(mature_revenue_prediction.p10) * bt_multiplier)
        adjusted_p50 = max(0.0, float(mature_revenue_prediction.p50) * bt_multiplier)
        adjusted_p90 = max(0.0, float(mature_revenue_prediction.p90) * bt_multiplier)
        mature_p50 = adjusted_p50
        horizons = {
            key: Interval(
                p10=round(adjusted_p10 * ramp, 2),
                p50=round(adjusted_p50 * ramp, 2),
                p90=round(adjusted_p90 * ramp, 2),
            )
            for key, ramp in HORIZON_RAMP.items()
        }
    rent_reasonableness = _rent_reasonableness(feature.monthly_rent, mature_p50)
    cannibalization = _bounded(feature.own_store_count_nearby / 3.0)
    if include_legacy_financials:
        payback, payback_p50 = _payback(horizons["m12"], feature)
        recommendation = _recommend(
            payback_p50_months=payback_p50,
            gross_margin_p50=(
                horizons["m12"].p50 * feature.gross_margin_ratio - feature.monthly_rent
                if feature.gross_margin_ratio is not None and feature.monthly_rent is not None else None
            ),
            rent_reasonableness=rent_reasonableness,
            cannibalization=cannibalization,
            confidence=confidence,
            comparable_store_count=feature.comparable_store_count,
        )
    else:
        payback, payback_p50 = None, None
        recommendation = SiteScoreRecommendation.INVESTIGATE
    positives, negatives = _factors(
        demand=demand,
        rent_reasonableness=rent_reasonableness,
        cannibalization=cannibalization,
        payback_p50_months=payback_p50,
        comparable_store_count=feature.comparable_store_count,
        confidence=confidence,
        feature=feature,
        brand_transfer=brand_transfer,
    )
    return SiteScoreReport(
        sitescore_run_id=f"sitescore-run-{uuid4()}",
        candidate_site_id=feature.candidate_site_id,
        target_format_code=feature.target_format_code,
        recommendation=recommendation,
        m1=horizons["m1"],
        m3=horizons["m3"],
        m6=horizons["m6"],
        m12=horizons["m12"],
        payback_period=payback,
        payback_p50_months=payback_p50,
        rent_reasonableness=round(rent_reasonableness, 4) if rent_reasonableness is not None else None,
        cannibalization_risk=round(cannibalization, 4),
        comparable_stores=feature.comparable_store_count,
        key_positive_factors=positives,
        key_negative_factors=negatives,
        confidence=round(confidence, 4),
        confidence_status=confidence_status,
        model_version=model_version,
        feature_version=feature.view_version,
        feature_snapshot_time=feature_snapshot_time,
        prediction_origin_time=prediction_origin_time,
        scored_at=scored_at,
        heat_zone_id=feature.heat_zone_id,
        source_snapshot_ids=feature.source_snapshot_ids,
        warnings=_warnings(
            feature,
            confidence,
            feature_snapshot_time=feature_snapshot_time,
            snapshot_time_missing=snapshot_time_missing,
            financial_inputs_available=payback_p50 is not None,
            brand_transfer=brand_transfer,
        ),
        buildout_capex=feature.buildout_capex,
        gross_margin_ratio=feature.gross_margin_ratio,
        monthly_rent=feature.monthly_rent,
        brand_transfer_state=brand_transfer.state.value,
        brand_transfer_ratio=brand_transfer.effective_ratio,
        brand_transfer_confidence=brand_transfer.effective_confidence,
        brand_transfer_source_references=feature.brand_transfer_source_references,
        brand_transfer_data_origin=brand_transfer.data_origin,
        brand_transfer_simulated_notice=brand_transfer.simulated_notice,
    )


def _mature_revenue(
    feature: SiteScoreFeatureInput,
    demand: float,
    *,
    brand_transfer_ratio: float | None = None,
) -> float:
    demand_revenue = FORMAT_REVENUE_CAPACITY * demand
    if feature.comparable_monthly_revenue_p50 > 0:
        base_revenue = feature.comparable_monthly_revenue_p50 * 0.6 + demand_revenue * 0.4
    else:
        base_revenue = demand_revenue
    return base_revenue * _brand_transfer_revenue_multiplier(brand_transfer_ratio)


def _interval(p50: float, spread: float) -> Interval:
    bounded_spread = max(0.0, min(0.9, spread))
    return Interval(
        p10=round(p50 * (1.0 - bounded_spread), 2),
        p50=round(p50, 2),
        p90=round(p50 * (1.0 + bounded_spread), 2),
    )


def _payback(m12: Interval, feature: SiteScoreFeatureInput) -> tuple[Interval | None, float | None]:
    # Partial assessment retains model revenue, without manufacturing a
    # financial result from absent cost, margin or rent (original UX-03).
    if any(value is None for value in (
        feature.buildout_capex, feature.gross_margin_ratio, feature.monthly_rent,
    )):
        return None, None
    capex = feature.buildout_capex

    def months(monthly_revenue: float) -> float:
        gross_margin = monthly_revenue * feature.gross_margin_ratio - feature.monthly_rent
        if gross_margin <= 0:
            return PAYBACK_CAP_MONTHS
        return min(PAYBACK_CAP_MONTHS, round(capex / gross_margin, 2))

    # Higher revenue (p90) → faster payback (optimistic p10 of the payback band).
    return (
        Interval(p10=months(m12.p90), p50=months(m12.p50), p90=months(m12.p10)),
        months(m12.p50),
    )


def _rent_reasonableness(monthly_rent: float | None, mature_p50: float) -> float | None:
    if monthly_rent is None:
        return None
    if mature_p50 <= 0:
        return 0.0
    rent_ratio = monthly_rent / mature_p50
    return _bounded(1.0 - (rent_ratio - 0.15) / 0.30)


def _confidence(
    feature: SiteScoreFeatureInput,
    *,
    brand_transfer: _ResolvedBrandTransfer | None = None,
) -> float | None:
    # Fail closed on either quality component being unmeasured. Substituting a
    # 1.0 identity for the missing side reports an unmeasured site as measured, and
    # scores it strictly above a site whose quality was actually measured at the
    # same figure. Returning ``None`` rather than ``0.0`` keeps absence
    # distinguishable from a genuinely measured zero all the way to the
    # canonical ``Prediction`` producer boundary.
    if feature.average_confidence is None or feature.data_quality_score is None:
        return None
    confidence = _bounded(feature.average_confidence * feature.data_quality_score)
    if feature.comparable_store_count == 0:
        confidence *= 0.5
    resolved_bt = brand_transfer or _resolve_brand_transfer(feature)
    if resolved_bt.evaluated:
        if resolved_bt.state in {BrandTransferState.VALID, BrandTransferState.OBSERVED_ZERO}:
            bt_conf = resolved_bt.effective_confidence or 0.0
            confidence *= 0.85 + 0.15 * bt_conf
        elif resolved_bt.state is BrandTransferState.STALE:
            confidence *= BRAND_TRANSFER_STALE_CONFIDENCE_FACTOR
        elif resolved_bt.state is BrandTransferState.INSUFFICIENT_SAMPLE:
            confidence *= BRAND_TRANSFER_INSUFFICIENT_SAMPLE_CONFIDENCE_FACTOR
        elif resolved_bt.state is BrandTransferState.INVALID_CLASSIFICATION:
            confidence *= BRAND_TRANSFER_INVALID_CLASSIFICATION_CONFIDENCE_FACTOR
        elif resolved_bt.state is BrandTransferState.INVALID_DENOMINATOR:
            confidence *= BRAND_TRANSFER_INVALID_DENOMINATOR_CONFIDENCE_FACTOR
        else:
            confidence *= BRAND_TRANSFER_MISSING_CONFIDENCE_FACTOR
    return _bounded(confidence)


def _recommend(
    *,
    payback_p50_months: float | None,
    gross_margin_p50: float | None,
    rent_reasonableness: float | None,
    cannibalization: float,
    confidence: float,
    comparable_store_count: int,
) -> SiteScoreRecommendation:
    if confidence < INVESTIGATE_MAX_CONFIDENCE or comparable_store_count == 0:
        return SiteScoreRecommendation.INVESTIGATE
    if (
        (rent_reasonableness is not None and rent_reasonableness < REJECT_MAX_RENT_REASONABLENESS)
        or cannibalization >= REJECT_MIN_CANNIBALIZATION
    ):
        return SiteScoreRecommendation.REJECT
    if payback_p50_months is None or gross_margin_p50 is None or rent_reasonableness is None:
        return SiteScoreRecommendation.WAIT
    if gross_margin_p50 <= 0 or payback_p50_months > REJECT_PAYBACK_MONTHS:
        return SiteScoreRecommendation.REJECT
    if (
        payback_p50_months <= GO_PAYBACK_MONTHS
        and rent_reasonableness >= GO_MIN_RENT_REASONABLENESS
        and cannibalization < GO_MAX_CANNIBALIZATION
        and confidence >= GO_MIN_CONFIDENCE
    ):
        return SiteScoreRecommendation.GO
    return SiteScoreRecommendation.WAIT


def _factors(
    *,
    demand: float,
    rent_reasonableness: float | None,
    cannibalization: float,
    payback_p50_months: float | None,
    comparable_store_count: int,
    confidence: float,
    feature: SiteScoreFeatureInput,
    brand_transfer: _ResolvedBrandTransfer,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    positives: list[str] = []
    negatives: list[str] = []
    if demand >= 0.65:
        positives.append("strong_local_demand")
    if rent_reasonableness is not None and rent_reasonableness >= 0.6:
        positives.append("rent_within_benchmark")
    if payback_p50_months is not None and payback_p50_months <= GO_PAYBACK_MONTHS:
        positives.append("payback_within_target")
    if comparable_store_count >= 3:
        positives.append("sufficient_comparable_evidence")
    if (
        brand_transfer.state is BrandTransferState.VALID
        and brand_transfer.effective_ratio is not None
        and brand_transfer.effective_ratio >= BRAND_TRANSFER_POSITIVE_FACTOR_MIN_RATIO
    ):
        positives.append("positive_brand_transfer_signal")
    if demand < 0.4:
        negatives.append("weak_local_demand")
    if rent_reasonableness is not None and rent_reasonableness < REJECT_MAX_RENT_REASONABLENESS:
        negatives.append("rent_above_benchmark")
    if payback_p50_months is None:
        negatives.append("financial_inputs_unavailable")
    elif payback_p50_months > REJECT_PAYBACK_MONTHS:
        negatives.append("payback_too_long")
    if cannibalization >= 0.5:
        negatives.append("cannibalization_risk")
    if comparable_store_count == 0:
        negatives.append("no_comparable_evidence")
    if confidence < GO_MIN_CONFIDENCE:
        negatives.append("low_confidence")
    if feature.average_confidence is None:
        negatives.append("missing_source_confidence")
    if feature.data_quality_score is None:
        negatives.append("missing_data_quality_score")
    if brand_transfer.state is BrandTransferState.MISSING:
        negatives.append("unmodelled_brand_transfer")
    elif brand_transfer.state is BrandTransferState.STALE:
        negatives.append("stale_brand_transfer_observation")
    elif brand_transfer.state is BrandTransferState.INSUFFICIENT_SAMPLE:
        negatives.append("insufficient_brand_transfer_sample")
    elif brand_transfer.state is BrandTransferState.INVALID_CLASSIFICATION:
        negatives.append("invalid_brand_transfer_classification")
    elif brand_transfer.state is BrandTransferState.INVALID_DENOMINATOR:
        negatives.append("incompatible_brand_transfer_denominator")
    if brand_transfer.simulated_notice:
        # Factors are the report fields the existing scorecard projection
        # copies into the visible risks/conditions, so the simulated-only
        # provenance must travel here, not only in warnings.
        negatives.append(brand_transfer.simulated_notice)
    return tuple(positives), tuple(negatives)


def _warnings(
    feature: SiteScoreFeatureInput,
    confidence: float,
    *,
    feature_snapshot_time: datetime,
    snapshot_time_missing: bool,
    financial_inputs_available: bool,
    brand_transfer: _ResolvedBrandTransfer,
) -> tuple[str, ...]:
    warnings: list[str] = []
    if not financial_inputs_available:
        warnings.append("financial_inputs_unavailable")
    if confidence < 0.5:
        warnings.append("low_confidence")
    if feature.average_confidence is None:
        warnings.append("missing_source_confidence")
    if feature.data_quality_score is None:
        warnings.append("missing_data_quality_score")
    if brand_transfer.state is BrandTransferState.MISSING:
        warnings.append("unmodelled_brand_transfer")
    elif brand_transfer.state is BrandTransferState.STALE:
        warnings.append("stale_brand_transfer_observation")
    elif brand_transfer.state is BrandTransferState.INSUFFICIENT_SAMPLE:
        warnings.append("insufficient_brand_transfer_sample")
    elif brand_transfer.state is BrandTransferState.INVALID_CLASSIFICATION:
        warnings.append("invalid_brand_transfer_classification")
    elif brand_transfer.state is BrandTransferState.INVALID_DENOMINATOR:
        warnings.append("incompatible_brand_transfer_denominator")
    if brand_transfer.simulated_notice:
        warnings.append("brand_transfer_simulated_input")
    if not feature.source_snapshot_ids:
        warnings.append("missing_source_snapshot_ids")
    if snapshot_time_missing:
        warnings.append("missing_feature_snapshot_time")
    elif feature_snapshot_time > datetime.now(UTC):
        warnings.append("future_feature_snapshot_time")
    return tuple(warnings)


def _resolve_feature_snapshot_time(
    feature: SiteScoreFeatureInput,
    *,
    fallback: datetime,
) -> tuple[datetime, bool]:
    """Resolve the report's point-in-time instant as tz-aware UTC.

    ``SiteScoreFeatureInput.feature_snapshot_time`` is optional so the
    production model boundary can reject rows that never carried a
    point-in-time snapshot (see :func:`to_sitescore_model_row`). The
    deterministic baseline path still has to emit a concrete instant for the
    report contract, so it falls back to the prediction origin and reports the
    gap as a ``missing_feature_snapshot_time`` warning rather than presenting
    the fallback as a real snapshot.
    """

    snapshot_time = feature.feature_snapshot_time
    if snapshot_time is None:
        return fallback, True
    if snapshot_time.tzinfo is None:
        return snapshot_time.replace(tzinfo=UTC), False
    return snapshot_time, False


def _coerce_feature(
    feature: SiteScoreFeatureInput | Mapping[str, Any],
) -> SiteScoreFeatureInput:
    if isinstance(feature, SiteScoreFeatureInput):
        # Typed rows (e.g. retained candidates) keep their stored count types;
        # apply the same exact-count normalization as ``from_mapping``.
        return replace(feature,
            prior_90d_cell_transaction_count=normalize_observed_count(
                feature.prior_90d_cell_transaction_count
            ),
            prior_90d_cell_store_count=normalize_observed_count(feature.prior_90d_cell_store_count),
            monthly_rent=_financial_number(feature.monthly_rent),
            buildout_capex=_financial_number(feature.buildout_capex),
            gross_margin_ratio=_financial_number(feature.gross_margin_ratio, maximum=1),
        )
    return SiteScoreFeatureInput.from_mapping(feature)


def _financial_number(value: Any, *, maximum: float | None = None) -> float | None:
    """One normalization for explicit financial inputs and retained results."""
    if type(value) not in (int, float):
        return None
    try:
        if math.isfinite(value) and value >= 0 and (maximum is None or value <= maximum):
            return float(value)
    except OverflowError:
        pass
    return None


SITESCORE_FEATURE_MAX_AGE = timedelta(days=90)


def to_sitescore_model_row(
    feature: SiteScoreFeatureInput | Mapping[str, Any],
    *,
    as_of: datetime | None = None,
) -> Mapping[str, Any]:
    value = _coerce_feature(feature)

    missing: list[str] = []
    if not value.tenant_id:
        missing.append("tenant_id")
    if not value.target_format_code:
        missing.append("target_format_code")
    if not value.h3_index:
        missing.append("h3_index")
    # Both coordinates are required: a half-geocoded row (one axis still 0.0)
    # is not a usable point-in-time location and must not reach the model.
    if value.latitude == 0.0 or value.longitude == 0.0:
        missing.append("location(latitude/longitude)")
    # geocode_confidence is a declared feature column of the sitescore ModelSpec
    # (product_ops/modeling/contracts.py). It defaults to 0.0 both on the dataclass and
    # in from_mapping(), so an absent value is indistinguishable from "no
    # confidence" and must fail closed instead of being scored as 0.0.
    if not value.geocode_confidence:
        missing.append("geocode_confidence")
    if value.prior_90d_cell_net_revenue is None:
        missing.append("prior_90d_cell_net_revenue")
    if value.prior_90d_cell_transaction_count is None:
        missing.append("prior_90d_cell_transaction_count")
    if value.prior_90d_cell_store_count is None:
        missing.append("prior_90d_cell_store_count")
    if value.feature_snapshot_time is None:
        missing.append("feature_snapshot_time")

    if missing:
        raise SiteScoreFeatureInputError(
            SiteScoreFeatureInputError.MISSING_FEATURES,
            "SiteScore v2 model input is missing features: " + ", ".join(missing),
        )

    invalid = [
        field
        for field, count in (
            ("prior_90d_cell_transaction_count", value.prior_90d_cell_transaction_count),
            ("prior_90d_cell_store_count", value.prior_90d_cell_store_count),
        )
        if type(count) is not int or count < 0
    ]
    if invalid:
        raise SiteScoreFeatureInputError(
            SiteScoreFeatureInputError.INVALID_FEATURES,
            "SiteScore v2 model input requires nonnegative integer counts: " + ", ".join(invalid),
        )

    if (
        value.view_version != SITESCORE_FEATURE_VERSION
        or not value.source_snapshot_ids
    ):
        raise ValueError(
            f"SiteScore production model input is not a complete {SITESCORE_FEATURE_VERSION} row"
        )

    now = datetime.now(UTC)
    snap_time = value.feature_snapshot_time
    if snap_time.tzinfo is None:
        snap_time = snap_time.replace(tzinfo=UTC)

    if snap_time > now:
        raise ValueError(
            f"SiteScore v2 feature snapshot time {snap_time.isoformat()} is in the future"
        )
    if now - snap_time > SITESCORE_FEATURE_MAX_AGE:
        raise SiteScoreFeatureInputError(
            SiteScoreFeatureInputError.STALE_SNAPSHOT,
            f"SiteScore v2 feature snapshot is stale (snapshot_time={snap_time.isoformat()} exceeds max age {SITESCORE_FEATURE_MAX_AGE})",
        )
    if as_of is not None and snap_time.astimezone(UTC) > _parse_datetime(as_of).astimezone(UTC):
        raise ValueError("SiteScore v2 feature snapshot was available after the prediction origin")

    # Default to the same "now" that the snapshot age check above uses, so a
    # caller that omits the origin cannot evaluate freshness at the (older)
    # snapshot time and leak an observation that is stale at inference time.
    resolved_bt = _resolve_brand_transfer(value, as_of=as_of or now)

    return {
        "tenant_id": value.tenant_id,
        "target_format_code": value.target_format_code,
        "h3_index": value.h3_index,
        "latitude": value.latitude,
        "longitude": value.longitude,
        "geocode_confidence": value.geocode_confidence,
        "prior_90d_cell_net_revenue": value.prior_90d_cell_net_revenue,
        "prior_90d_cell_transaction_count": value.prior_90d_cell_transaction_count,
        "prior_90d_cell_store_count": value.prior_90d_cell_store_count,
        "brand_transfer_state": resolved_bt.state.value,
        "brand_transfer_ratio": resolved_bt.effective_ratio,
        "brand_transfer_confidence": resolved_bt.effective_confidence,
        "feature_snapshot_time": snap_time,
        "view_version": SITESCORE_FEATURE_VERSION,
        "source_snapshot_ids": value.source_snapshot_ids,
    }


def _bounded(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    return max(0.0, min(1.0, number))


def _first_present(data: Mapping[str, Any], *keys: str, default: Any) -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return default


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


__all__ = [
    "FORMAT_REVENUE_CAPACITY",
    "GO_PAYBACK_MONTHS",
    "REJECT_PAYBACK_MONTHS",
    "SITESCORE_FEATURE_VERSION",
    "SITESCORE_MODEL_VERSION",
    "Interval",
    "RevenuePredictionBand",
    "SiteScoreFeatureInput",
    "SiteScoreRecommendation",
    "SiteScoreReport",
    "score_site",
    "score_sites",
    "score_sites_from_model_predictions",
    "to_sitescore_model_row",
]
