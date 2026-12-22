from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from importlib.metadata import version
from typing import Any
from uuid import uuid4

import numpy as np

from shared.governance import evidence as governed_evidence
from shared.governance.vocabularies import EvidenceLevel

# Versions (output-contract principle §5.1 of ODP-MOD-07).
ADLIFT_MODEL_VERSION = "adlift-statsmodels-matched-did-v2"
ADLIFT_FEATURE_VERSION = "matched-control-view-v1"
ADLIFT_EVIDENCE_POLICY_VERSION = "causal-evidence-level-v1"
ADLIFT_MEASUREMENT_METHOD = "DID"  # difference-in-differences (ODP-ML-05 §9)

# Parallel-trends tolerance: max divergence between treatment and control
# pre-period normalised daily growth rates before the pre-trend test fails.
DEFAULT_PRE_TREND_THRESHOLD = 0.01
MIN_PRE_TREND_POINTS = 2

# In-time placebo tolerance: max normalised pre-period split DiD divergence.
DEFAULT_PLACEBO_THRESHOLD = 0.05
MIN_PLACEBO_POINTS = 4

# Normalized confounding event vocabulary for pre-treatment control selection.
CONFOUNDING_EVENT_ALIASES: dict[str, str] = {
    "promo": "promotion",
    "promotion": "promotion",
    "concurrent_promotion": "promotion",
    "overlapping_intervention": "promotion",
    "discount_promo": "promotion",
    "campaign_promo": "promotion",
    "construction": "construction",
    "road_construction": "construction",
    "renovation": "construction",
    "roadwork": "construction",
    "store_construction": "construction",
    "downtime": "downtime",
    "outage": "downtime",
    "equipment_downtime": "downtime",
    "equipment_outage": "downtime",
    "machine_outage": "downtime",
    "closure": "downtime",
    "unknown": "unknown",
    "unobserved": "unknown",
    "missing_events": "unknown",
    "event_telemetry_missing": "unknown",
    "unverified": "unknown",
}
CONFOUNDING_EXCLUSION_EVENTS = frozenset({"promotion", "construction", "downtime"})
VALID_MATCHING_MODES = frozenset({"contextual", "baseline_revenue"})

# IROMI = incremental gross margin / ad spend (ODP-ML-05 §4, AC-07-04).
SCALE_IROMI = 1.5
CONTINUE_IROMI = 1.0

# Two-sided confidence level for the matched-pair DiD effect interval (90% CI).
DID_EFFECT_CI_ALPHA = 0.10


class AdLiftProductionExecutionError(RuntimeError):
    """Raised when production DiD data or the statsmodels runtime is unavailable."""


# The ladder is generated from packages/schemas/canonical/vocabularies.json and
# re-exported here so `from modules.adlift.domain.incrementality import
# EvidenceLevel` keeps working. AdLift v1 produces L0-L3; L4 and L5 are defined
# by the ladder but out of this module's scope to emit.
#
# It used to be declared here, with an identical copy in
# modules/intervention/domain/lifecycle.py. Two identical definitions drift the
# moment one of them is edited, and nothing was watching for that.
# Ordering for ladder comparisons; causal claims require >= L3 (ODP-ML-05 §5).
# Both are re-exported from shared.governance.evidence rather than declared
# again here. PriceOps and Growth gate on the same threshold, and a second copy
# of L3 is how a threshold change lands in one consumer and not the others --
# the same failure the ladder itself had before ODP-EVIDENCE-LEVEL-ALIGNMENT-001.
_EVIDENCE_ORDER: tuple[EvidenceLevel, ...] = governed_evidence.EVIDENCE_ORDER
CAUSAL_MIN_EVIDENCE: EvidenceLevel = governed_evidence.CAUSAL_MIN_EVIDENCE


class EvidenceInsufficiencyReason(StrEnum):
    """Why the ladder does not apply at all (ADR-0004 D3).

    Only reasons with an actual decision path live here. ADR-0004 sketched four
    codes; two of them do not belong, because they describe a *weaker* design
    rather than an unassessable one:

      NO_CONTROL           -> that is L1_BEFORE_AFTER. A before/after read is a
                              real, if weak, reading of the evidence.
      OVERLAPPING_TREATMENT -> that is L2_MATCHED_DESCRIPTIVE, which is what
                              `contamination` already produces. The campaign is
                              still measurable; the causal claim is what fails.

    The other two ADR codes, SAMPLE_TOO_SMALL and DATA_QUALITY_FAIL, have no
    decision path in this module today -- there is no minimum-sample threshold
    and no data-quality signal reaching assess_evidence(). They are deliberately
    absent rather than declared and never produced: an enum member nothing can
    emit is the shape that made `causal_candidate` survive for months
    (ODP-EVIDENCE-LEVEL-ALIGNMENT-001). Add them with their thresholds.
    """

    NO_TREATMENT_DATA = "NO_TREATMENT_DATA"


INSUFFICIENT_EVIDENCE_CARD_VALUE = "INSUFFICIENT_EVIDENCE"
"""What the single-slot report card shows when the ladder does not apply.

Deliberately not an ``EvidenceLevel`` member: it must never be comparable
against the ladder. It is the ODP-BR-AD-004 wording, so the card names the
state instead of implying a rank.
"""


@dataclass(frozen=True)
class EvidenceAssessment:
    """Assessability and strength, kept separate (ADR-0004 D3).

    `_EVIDENCE_ORDER` is an ordered tuple compared by index. Putting an
    "unrateable" member inside it would give that member a rank -- below L0
    reads as "weaker than anecdotal", when the real meaning is that the scale
    does not apply. So the ladder stays pure and assessability rides alongside.
    """

    assessable: bool
    level: EvidenceLevel | None
    insufficiency_reason: EvidenceInsufficiencyReason | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_assessable": self.assessable,
            "evidence_level": self.level.value if self.level is not None else None,
            "insufficiency_reason_code": (
                self.insufficiency_reason.value
                if self.insufficiency_reason is not None
                else None
            ),
        }


def is_causal_evidence(assessment: EvidenceAssessment) -> bool:
    """Causal claims need L3+, and need the ladder to apply in the first place."""
    if not assessment.assessable:
        return False
    return governed_evidence.meets_causal_threshold(assessment.level)


class PreTrendStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"  # not enough pre-period points to test
    NOT_TESTED = "NOT_TESTED"  # no control group to test against


class Recommendation(StrEnum):
    CONTINUE = "CONTINUE"
    SCALE = "SCALE"
    STOP = "STOP"
    CHANGE_CHANNEL = "CHANGE_CHANNEL"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class StoreContextEvent:
    """A store event with explicit validity and point-in-time knowability bounds."""

    event_type: str
    start_date: date | None = None
    end_date: date | None = None
    known_at: date | datetime | None = None
    severity: str = "confounding"
    source: str = ""
    event_id: str = ""

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> StoreContextEvent:
        raw_type = str(_first_present(data, "event_type", "type", "kind", default="unknown"))
        return cls(
            event_type=_normalize_event_type(raw_type),
            start_date=_optional_date(_first_present(data, "start_date", "started_at", default=None)),
            end_date=_optional_date(_first_present(data, "end_date", "ended_at", default=None)),
            known_at=_parse_datetime_or_date(_first_present(data, "known_at", "observed_at", default=None)),
            severity=str(data.get("severity") or "confounding"),
            source=str(data.get("source") or ""),
            event_id=str(data.get("event_id") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "start_date": self.start_date.isoformat() if self.start_date is not None else None,
            "end_date": self.end_date.isoformat() if self.end_date is not None else None,
            "known_at": self.known_at.isoformat() if self.known_at is not None else None,
            "severity": self.severity,
            "source": self.source,
            "event_id": self.event_id,
        }


@dataclass(frozen=True)
class StoreContext:
    """Pre-treatment store attributes and known/unknown event context."""

    store_id: str
    store_type: str | None = None
    store_age_days: int | None = None
    opened_date: date | None = None
    price_tier: str | None = None
    avg_price: float | None = None
    region: str | None = None
    event_status: str | None = None
    events: tuple[StoreContextEvent, ...] = ()
    context_as_of: date | datetime | None = None
    source_snapshot_ids: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, store_id: str | None = None) -> StoreContext:
        raw_events = data.get("events", ())
        events = tuple(
            item if isinstance(item, StoreContextEvent) else StoreContextEvent.from_mapping(item)
            for item in raw_events
        )
        raw_status = _optional_str(data.get("event_status"))
        return cls(
            store_id=str(store_id if store_id is not None else data["store_id"]),
            store_type=_optional_str(data.get("store_type")),
            store_age_days=_optional_int(data.get("store_age_days")),
            opened_date=_optional_date(data.get("opened_date")),
            price_tier=_optional_str(data.get("price_tier")),
            avg_price=_optional_float(data.get("avg_price")),
            region=_optional_str(data.get("region")),
            event_status=raw_status.strip().lower() if raw_status is not None else None,
            events=events,
            context_as_of=_parse_datetime_or_date(data.get("context_as_of")),
            source_snapshot_ids=_source_snapshot_lineage(data.get("source_snapshot_ids")),
        )

    @property
    def has_source_lineage(self) -> bool:
        return bool(self.source_snapshot_ids) and all(
            isinstance(snapshot, str) and snapshot.strip() for snapshot in self.source_snapshot_ids
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "store_type": self.store_type,
            "store_age_days": self.store_age_days,
            "opened_date": self.opened_date.isoformat() if self.opened_date is not None else None,
            "price_tier": self.price_tier,
            "avg_price": self.avg_price,
            "region": self.region,
            "event_status": self.event_status,
            "events": [event.to_dict() for event in self.events],
            "context_as_of": self.context_as_of.isoformat() if self.context_as_of is not None else None,
            "source_snapshot_ids": list(self.source_snapshot_ids),
        }


@dataclass(frozen=True)
class StoreDayMetric:
    store_id: str
    business_date: date
    revenue: float
    gross_margin: float = 0.0
    ad_spend: float = 0.0
    active_intervention_ids: tuple[str, ...] = ()
    source_snapshot_ids: tuple[str, ...] = ()
    store_type: str | None = None
    store_age_days: int | None = None
    avg_price: float | None = None
    price_tier: str | None = None
    context_events: tuple[str, ...] = ()
    event_status: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> StoreDayMetric:
        revenue = float(_first_present(data, "revenue", "actual_revenue", default=0.0))
        gross_margin = data.get("gross_margin")
        if gross_margin is None:
            rate = data.get("gross_margin_rate")
            gross_margin = revenue * float(rate) if rate is not None else 0.0
        raw_status = _optional_str(data.get("event_status"))
        return cls(
            store_id=str(data["store_id"]),
            business_date=_parse_date(data.get("business_date") or data.get("date")),
            revenue=revenue,
            gross_margin=float(gross_margin),
            ad_spend=float(_first_present(data, "ad_spend", "spend", default=0.0)),
            active_intervention_ids=tuple(
                str(value) for value in data.get("active_intervention_ids", ())
            ),
            source_snapshot_ids=tuple(str(value) for value in data.get("source_snapshot_ids", ())),
            store_type=_optional_str(data.get("store_type")),
            store_age_days=_optional_int(data.get("store_age_days")),
            avg_price=_optional_float(data.get("avg_price")),
            price_tier=_optional_str(data.get("price_tier")),
            context_events=tuple(
                _normalize_event_type(str(value)) for value in data.get("context_events", ())
            ),
            event_status=raw_status.strip().lower() if raw_status is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "store_id": self.store_id,
            "business_date": self.business_date.isoformat(),
            "revenue": self.revenue,
            "gross_margin": self.gross_margin,
            "ad_spend": self.ad_spend,
            "active_intervention_ids": list(self.active_intervention_ids),
            "source_snapshot_ids": list(self.source_snapshot_ids),
        }
        if self.store_type is not None:
            payload["store_type"] = self.store_type
        if self.store_age_days is not None:
            payload["store_age_days"] = self.store_age_days
        if self.avg_price is not None:
            payload["avg_price"] = self.avg_price
        if self.price_tier is not None:
            payload["price_tier"] = self.price_tier
        if self.context_events:
            payload["context_events"] = list(self.context_events)
        if self.event_status is not None:
            payload["event_status"] = self.event_status
        return payload


@dataclass(frozen=True)
class AdCampaign:
    """An ad campaign with its treatment scope, control candidates and panel.

    Captures channel, budget (ad_spend), period and treatment scope (AC-07-01).
    """

    campaign_id: str
    name: str
    treatment_store_ids: tuple[str, ...]
    candidate_control_store_ids: tuple[str, ...]
    pre_period_start: date
    pre_period_end: date
    campaign_period_start: date
    campaign_period_end: date
    ad_spend: float
    observations: tuple[StoreDayMetric, ...]
    channel: str = "paid_search"
    audience: str | None = None
    creative: str | None = None
    # Caller-declared reference. It is descriptive only and excludes nothing.
    campaign_intervention_id: str | None = None
    # (treatment store, native case) pairs resolved by the campaign authority.
    # Never read from a request: a caller cannot declare its own exposure clean.
    verified_own_exposures: tuple[tuple[str, str], ...] = ()
    store_contexts: tuple[StoreContext, ...] = ()
    matching_mode: str = "contextual"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> AdCampaign:
        observations = tuple(
            _coerce_metric(item) for item in data.get("observations", data.get("metrics", ()))
        )
        raw_contexts = data.get("store_contexts", ())
        if isinstance(raw_contexts, Mapping):
            store_contexts = tuple(
                item
                if isinstance(item, StoreContext)
                else StoreContext.from_mapping(item, store_id=str(sid))
                for sid, item in sorted(raw_contexts.items(), key=lambda kv: str(kv[0]))
            )
        else:
            store_contexts = tuple(
                item if isinstance(item, StoreContext) else StoreContext.from_mapping(item)
                for item in raw_contexts
            )
        raw_mode = str(data.get("matching_mode") or "contextual").strip().lower()
        matching_mode = raw_mode if raw_mode in VALID_MATCHING_MODES else "contextual"
        return cls(
            campaign_id=str(data["campaign_id"]),
            name=str(data.get("name") or data["campaign_id"]),
            treatment_store_ids=tuple(str(value) for value in data.get("treatment_store_ids", ())),
            candidate_control_store_ids=tuple(
                str(value) for value in data.get("candidate_control_store_ids", ())
            ),
            pre_period_start=_parse_date(data["pre_period_start"]),
            pre_period_end=_parse_date(data["pre_period_end"]),
            campaign_period_start=_parse_date(data["campaign_period_start"]),
            campaign_period_end=_parse_date(data["campaign_period_end"]),
            ad_spend=float(_first_present(data, "ad_spend", "spend", default=0.0)),
            observations=observations,
            channel=str(data.get("channel") or "paid_search"),
            audience=_optional_str(data.get("audience")),
            creative=_optional_str(data.get("creative")),
            campaign_intervention_id=_optional_str(data.get("campaign_intervention_id")),
            store_contexts=store_contexts,
            matching_mode=matching_mode,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "name": self.name,
            "channel": self.channel,
            "audience": self.audience,
            "creative": self.creative,
            "ad_spend": self.ad_spend,
            "treatment_store_ids": list(self.treatment_store_ids),
            "candidate_control_store_ids": list(self.candidate_control_store_ids),
            "pre_period": {
                "start": self.pre_period_start.isoformat(),
                "end": self.pre_period_end.isoformat(),
            },
            "campaign_period": {
                "start": self.campaign_period_start.isoformat(),
                "end": self.campaign_period_end.isoformat(),
            },
        }


MATCHING_DIAGNOSTICS_UNAVAILABLE = "matching_diagnostics_unavailable"
"""Uncertainty reason for reports saved before matching diagnostics existed."""

# Fields added with contextual matching. A report pickled earlier never recorded
# them, so its readback must say "unknown" and not the current defaults.
CONTEXTUAL_MATCHED_CONTROL_FIELDS = (
    "revenue_distance",
    "eligibility_status",
    "match_reasons",
    "uncertainty_reasons",
    "feature_distances",
)
CONTEXTUAL_MATCHING_REPORT_FIELDS = (
    "context_sources",
    "estimation_scope",
    "matching_mode",
    "matching_window",
    "effective_control_count",
    "control_candidates",
    "matching_balance",
    "placebo_test",
    "uncertainty_reasons",
)


@dataclass(frozen=True)
class MatchedControl:
    treatment_store_id: str
    control_store_id: str
    match_distance: float
    treatment_pre_avg: float
    control_pre_avg: float
    revenue_distance: float | None = 0.0
    eligibility_status: str = "clean"  # "clean" | "degraded" | "unknown" (historical)
    match_reasons: tuple[str, ...] | None = ()
    uncertainty_reasons: tuple[str, ...] = ()
    feature_distances: dict[str, float] | None = field(default_factory=dict)

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)
        if "eligibility_status" not in state:
            self.__dict__.update(dict.fromkeys(CONTEXTUAL_MATCHED_CONTROL_FIELDS))
            self.__dict__["eligibility_status"] = "unknown"
            self.__dict__["uncertainty_reasons"] = (MATCHING_DIAGNOSTICS_UNAVAILABLE,)

    def to_dict(self) -> dict[str, Any]:
        """The recorded content; a pair saved earlier gains no field here."""
        payload = self.to_readback()
        if self.eligibility_status == "unknown":
            for name in CONTEXTUAL_MATCHED_CONTROL_FIELDS:
                del payload[name]
        return payload

    def to_readback(self) -> dict[str, Any]:
        """The recorded content with never-recorded diagnostics named unknown."""
        return {
            "treatment_store_id": self.treatment_store_id,
            "control_store_id": self.control_store_id,
            "match_distance": self.match_distance,
            "revenue_distance": self.revenue_distance,
            "treatment_pre_avg": self.treatment_pre_avg,
            "control_pre_avg": self.control_pre_avg,
            "eligibility_status": self.eligibility_status,
            "match_reasons": None if self.match_reasons is None else list(self.match_reasons),
            "uncertainty_reasons": list(self.uncertainty_reasons),
            "feature_distances": (
                None if self.feature_distances is None else dict(self.feature_distances)
            ),
        }


@dataclass(frozen=True)
class ControlCandidateDecision:
    """Selection outcome and explicit reasons for a candidate control store."""

    store_id: str
    status: str  # "matched" | "degraded_matched" | "excluded" | "unmatched"
    reasons: tuple[str, ...] = ()
    pre_avg_revenue: float | None = None
    confounding_events: tuple[str, ...] = ()
    event_status: str = "clean"  # "clean" | "confounded" | "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "status": self.status,
            "reasons": list(self.reasons),
            "pre_avg_revenue": self.pre_avg_revenue,
            "confounding_events": list(self.confounding_events),
            "event_status": self.event_status,
        }


@dataclass(frozen=True)
class MatchingBalanceSummary:
    """Pre- and post-matching balance diagnostics and effective control counts."""

    candidate_control_count: int
    eligible_control_count: int
    excluded_control_count: int
    degraded_control_count: int
    effective_control_count: int
    pre_revenue_gap_before: float | None
    pre_revenue_gap_after: float | None
    standardized_mean_diff_before: float | None
    standardized_mean_diff_after: float | None
    context_match_rate: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_control_count": self.candidate_control_count,
            "eligible_control_count": self.eligible_control_count,
            "excluded_control_count": self.excluded_control_count,
            "degraded_control_count": self.degraded_control_count,
            "effective_control_count": self.effective_control_count,
            "pre_revenue_gap_before": self.pre_revenue_gap_before,
            "pre_revenue_gap_after": self.pre_revenue_gap_after,
            "standardized_mean_diff_before": self.standardized_mean_diff_before,
            "standardized_mean_diff_after": self.standardized_mean_diff_after,
            "context_match_rate": self.context_match_rate,
        }


@dataclass(frozen=True)
class PlaceboTestResult:
    """In-time placebo DiD diagnostic run strictly inside the pre-period."""

    status: PreTrendStatus
    placebo_effect: float
    normalized_placebo_effect: float
    threshold: float
    split_date: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "placebo_effect": self.placebo_effect,
            "normalized_placebo_effect": self.normalized_placebo_effect,
            "threshold": self.threshold,
            "split_date": self.split_date.isoformat() if self.split_date is not None else None,
        }


@dataclass(frozen=True)
class ControlMatchingResult:
    matches: tuple[MatchedControl, ...]
    by_store: dict[str, list[StoreDayMetric]]
    candidate_decisions: tuple[ControlCandidateDecision, ...]
    balance: MatchingBalanceSummary
    matching_mode: str
    matching_window: dict[str, str]
    uncertainty_reasons: tuple[str, ...]
    # Pre-treatment flags on treatment stores; a treatment cannot be swapped out.
    treatment_flags: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class PreTrendResult:
    status: PreTrendStatus
    treatment_slope: float
    control_slope: float
    slope_divergence: float
    threshold: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "treatment_slope": self.treatment_slope,
            "control_slope": self.control_slope,
            "slope_divergence": self.slope_divergence,
            "threshold": self.threshold,
        }


@dataclass(frozen=True)
class ContaminationFinding:
    store_id: str
    role: str  # "treatment" | "control"
    intervention_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "role": self.role,
            "intervention_ids": list(self.intervention_ids),
        }


@dataclass(frozen=True)
class EffectInterval:
    """Confidence interval for the per-store-day matched-pair gross-margin effect.

    For the DiD design ``low``/``high`` are a t-based confidence interval around
    the mean pairwise effect and ``standard_error`` is its OLS standard error;
    for the non-causal before/after fallback the interval collapses to the point
    estimate.
    """

    metric: str
    low: float
    point: float
    high: float
    standard_error: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "low": self.low,
            "point": self.point,
            "high": self.high,
            "standard_error": self.standard_error,
        }


@dataclass(frozen=True)
class IncrementalityEstimate:
    surface_revenue: float
    surface_gross_margin: float
    incremental_revenue: float
    incremental_gross_margin: float
    effect_interval: EffectInterval
    estimator_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StoreIncrementalityResult:
    """Observed store actuals and its original matched-pair estimate.

    Spend is observed panel spend, never an allocation of campaign budget.
    These rows live inside the versioned report, not in a second repository.
    """

    store_id: str
    incremental_revenue: float
    incremental_gross_margin: float
    ad_spend: float
    control_store_ids: tuple[str, ...]
    pre_trend_status: PreTrendStatus
    evidence_assessable: bool
    insufficiency_reason: EvidenceInsufficiencyReason | None
    source_snapshot_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "incremental_revenue": self.incremental_revenue,
            "incremental_gross_margin": self.incremental_gross_margin,
            "ad_spend": self.ad_spend,
            "control_store_ids": list(self.control_store_ids),
            "pre_trend_status": self.pre_trend_status.value,
            "evidence_assessable": self.evidence_assessable,
            "insufficiency_reason_code": (
                self.insufficiency_reason.value if self.insufficiency_reason is not None else None
            ),
            "source_snapshot_ids": list(self.source_snapshot_ids),
        }


@dataclass(frozen=True)
class IncrementalityReport:
    report_id: str
    campaign_id: str
    campaign_name: str
    channel: str
    treatment_store_ids: tuple[str, ...]
    control_store_ids: tuple[str, ...]
    matched_controls: tuple[MatchedControl, ...]
    pre_trend_status: PreTrendStatus
    pre_trend: PreTrendResult
    measurement_method: str
    surface_revenue: float
    incremental_revenue: float
    incremental_gross_margin: float
    effect_interval: EffectInterval
    iromi: float
    ad_spend: float
    evidence_level: EvidenceLevel | None
    evidence_assessable: bool
    insufficiency_reason: EvidenceInsufficiencyReason | None
    causal_claim_allowed: bool
    recommendation: Recommendation
    contamination: tuple[ContaminationFinding, ...]
    intervention_writeback: dict[str, Any]
    label_registry_entry: dict[str, Any]
    model_version: str
    feature_version: str
    policy_version: str
    generated_at: datetime
    source_snapshot_ids: tuple[str, ...] = ()
    estimator_metadata: dict[str, Any] = field(default_factory=dict)
    report_version: int = 1
    store_results: tuple[StoreIncrementalityResult, ...] = ()
    campaign_period_start: date | None = None
    campaign_period_end: date | None = None
    # None in these fields means the report predates matching diagnostics.
    matching_mode: str | None = "contextual"
    matching_window: dict[str, str] | None = field(default_factory=dict)
    effective_control_count: int | None = 0
    control_candidates: tuple[ControlCandidateDecision, ...] | None = ()
    matching_balance: MatchingBalanceSummary | None = None
    placebo_test: PlaceboTestResult | None = None
    uncertainty_reasons: tuple[str, ...] = ()
    # The dated, sourced context statements and event identities the clean,
    # excluded and contaminated verdicts were read from.
    context_sources: tuple[StoreContext, ...] | None = ()
    # The treatment stores the effect, its diagnostics and its spend denominator
    # actually describe, and the ones left without a usable control.
    estimation_scope: dict[str, Any] | None = None

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)
        self.__dict__.setdefault("estimation_scope", None)
        if "matching_mode" not in state:
            self.__dict__.update(dict.fromkeys(CONTEXTUAL_MATCHING_REPORT_FIELDS))
            self.__dict__["uncertainty_reasons"] = (MATCHING_DIAGNOSTICS_UNAVAILABLE,)

    @property
    def predates_matching_diagnostics(self) -> bool:
        return self.matching_mode is None

    @property
    def observed_window(self) -> tuple[datetime, datetime] | None:
        """UTC bounds of the inclusive daily campaign panel, end exclusive."""
        if self.campaign_period_start is None or self.campaign_period_end is None:
            return None
        return (datetime.combine(self.campaign_period_start, time.min, tzinfo=UTC),
                datetime.combine(self.campaign_period_end + timedelta(days=1), time.min, tzinfo=UTC))

    def with_version(self, *, report_version: int, report_id: str) -> IncrementalityReport:
        return IncrementalityReport(
            **{**self.__dict__, "report_version": report_version, "report_id": report_id}
        )

    def to_report_card(self) -> dict[str, Any]:
        """Project onto the ``AdLiftReportCard`` contract (component contracts §5.9).

        The card has one string slot for evidence, so an unassessable report is
        named rather than blanked: ``null`` in a display field reads as "not
        loaded yet", which is the ambiguity ODP-BR-AD-004 exists to remove.
        The machine-readable split stays in :meth:`to_dict`.
        """
        return {
            "campaign": self.campaign_name,
            "treatmentStores": list(self.treatment_store_ids),
            "controlStores": list(self.control_store_ids),
            "preTrendStatus": self.pre_trend_status.value,
            "incrementalRevenue": self.incremental_revenue,
            "incrementalGrossMargin": self.incremental_gross_margin,
            "iromi": self.iromi,
            "evidenceLevel": (
                self.evidence_level.value
                if self.evidence_level is not None
                else INSUFFICIENT_EVIDENCE_CARD_VALUE
            ),
            "continueStopRecommendation": self.recommendation.value,
        }

    def to_dict(self) -> dict[str, Any]:
        """The recorded content, which is what receipts and outcomes digest.

        A report saved before matching diagnostics existed keeps the exact
        content it was digested with: naming the gap belongs to the readback.
        """
        payload = self.to_readback()
        if self.predates_matching_diagnostics:
            for name in CONTEXTUAL_MATCHING_REPORT_FIELDS:
                del payload[name]
            payload["matched_controls"] = [match.to_dict() for match in self.matched_controls]
        return payload

    def to_readback(self) -> dict[str, Any]:
        """The recorded content with never-recorded diagnostics named unknown."""
        return {
            "report_id": self.report_id,
            "report_version": self.report_version,
            "campaign_id": self.campaign_id,
            "campaign_name": self.campaign_name,
            "channel": self.channel,
            "treatment_store_ids": list(self.treatment_store_ids),
            "control_store_ids": list(self.control_store_ids),
            "matched_controls": [match.to_readback() for match in self.matched_controls],
            "pre_trend_status": self.pre_trend_status.value,
            "pre_trend": self.pre_trend.to_dict(),
            "measurement_method": self.measurement_method,
            "surface_revenue": self.surface_revenue,
            "incremental_revenue": self.incremental_revenue,
            "incremental_gross_margin": self.incremental_gross_margin,
            "effect_interval": self.effect_interval.to_dict(),
            "estimator_metadata": self.estimator_metadata,
            "iromi": self.iromi,
            "ad_spend": self.ad_spend,
            "evidence_level": (
                self.evidence_level.value if self.evidence_level is not None else None
            ),
            "evidence_assessable": self.evidence_assessable,
            "insufficiency_reason_code": (
                self.insufficiency_reason.value
                if self.insufficiency_reason is not None
                else None
            ),
            "causal_claim_allowed": self.causal_claim_allowed,
            "recommendation": self.recommendation.value,
            "contamination": [finding.to_dict() for finding in self.contamination],
            "intervention_writeback": self.intervention_writeback,
            "label_registry_entry": self.label_registry_entry,
            "model_version": self.model_version,
            "feature_version": self.feature_version,
            "policy_version": self.policy_version,
            "generated_at": self.generated_at.isoformat(),
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "store_results": [result.to_dict() for result in self.store_results],
            "campaign_period_start": self.campaign_period_start.isoformat() if self.campaign_period_start else None,
            "campaign_period_end": self.campaign_period_end.isoformat() if self.campaign_period_end else None,
            "matching_mode": self.matching_mode,
            "matching_window": None if self.matching_window is None else dict(self.matching_window),
            "effective_control_count": self.effective_control_count,
            "control_candidates": (
                None
                if self.control_candidates is None
                else [candidate.to_dict() for candidate in self.control_candidates]
            ),
            "matching_balance": (
                self.matching_balance.to_dict() if self.matching_balance is not None else None
            ),
            "placebo_test": self.placebo_test.to_dict() if self.placebo_test is not None else None,
            "uncertainty_reasons": list(self.uncertainty_reasons),
            "context_sources": (
                None
                if self.context_sources is None
                else [context.to_dict() for context in self.context_sources]
            ),
            "estimation_scope": (
                None if self.estimation_scope is None else dict(self.estimation_scope)
            ),
            "report_card": self.to_report_card(),
        }


@dataclass(frozen=True)
class _PreTreatmentStoreProfile:
    store_id: str
    pre_avg_revenue: float
    pre_slope: float | None
    store_type: str | None
    store_age_days: int | None
    avg_price: float | None
    price_tier: str | None
    region: str | None
    has_context: bool
    confounding_events: tuple[str, ...]
    unknown_event: bool
    explicit_confounded: bool
    pre_interventions: tuple[str, ...]


def _pit_knowable_context(
    campaign: AdCampaign,
) -> tuple[dict[str, tuple[StoreContext, ...]], set[str]]:
    """Return PIT-knowable store contexts and stores with missing knowability timestamps.

    Only contexts with an explicit ``context_as_of`` on or before
    ``pre_period_end`` are accepted for pre-treatment matching. Contexts that
    lack ``context_as_of`` are never treated as clean pre-treatment evidence.
    """
    result: dict[str, list[StoreContext]] = defaultdict(list)
    missing_as_of_stores: set[str] = set()
    for ctx in sorted(campaign.store_contexts, key=_context_order_key):
        if ctx.context_as_of is None:
            missing_as_of_stores.add(ctx.store_id)
            continue
        if _as_date(ctx.context_as_of) > campaign.pre_period_end:
            continue
        result[ctx.store_id].append(ctx)
    return {sid: tuple(items) for sid, items in result.items()}, missing_as_of_stores


def _context_sources(campaign: AdCampaign, store_ids: Iterable[str]) -> tuple[StoreContext, ...]:
    """The contexts matching or contamination read, in an input-order-free order."""
    selected = set(store_ids)
    return tuple(sorted(
        (context for context in campaign.store_contexts if context.store_id in selected),
        key=_context_order_key,
    ))


def _event_is_pre_treatment_knowable(event: StoreContextEvent, campaign: AdCampaign) -> bool:
    if event.known_at is None:
        return False
    return _as_date(event.known_at) <= campaign.pre_period_end


def _event_overlaps_window(
    event: StoreContextEvent,
    *,
    window_start: date,
    window_end: date,
) -> bool:
    ev_start = event.start_date or window_start
    ev_end = event.end_date or window_end
    return ev_start <= window_end and ev_end >= window_start


def _build_pre_treatment_profile(
    store_id: str,
    *,
    campaign: AdCampaign,
    pre_metrics: Sequence[StoreDayMetric],
    contexts: Sequence[StoreContext] = (),
    missing_context_as_of: bool = False,
) -> _PreTreatmentStoreProfile:
    revenues = [m.revenue for m in pre_metrics]
    pre_avg = _mean(revenues)
    per_day: dict[date, list[float]] = defaultdict(list)
    for m in pre_metrics:
        per_day[m.business_date].append(m.revenue)
    daily_means = [_mean(vals) for _, vals in sorted(per_day.items())]
    pre_slope = _normalised_slope(daily_means) if len(daily_means) >= MIN_PRE_TREND_POINTS else None

    metric_types = [m.store_type for m in pre_metrics if m.store_type]
    metric_ages = [m.store_age_days for m in pre_metrics if m.store_age_days is not None]
    metric_prices = [m.avg_price for m in pre_metrics if m.avg_price is not None]
    metric_tiers = [m.price_tier for m in pre_metrics if m.price_tier]

    ordered_contexts = sorted(contexts, key=_context_order_key)
    store_type = next((c.store_type for c in reversed(ordered_contexts) if c.store_type is not None), None) or (
        metric_types[-1] if metric_types else None
    )
    store_age_days = next((c.store_age_days for c in reversed(ordered_contexts) if c.store_age_days is not None), None)
    if store_age_days is None:
        opened_date = next((c.opened_date for c in reversed(ordered_contexts) if c.opened_date is not None), None)
        if opened_date is not None:
            age = (campaign.pre_period_end - opened_date).days
            if age >= 0:
                store_age_days = age
    if store_age_days is None and metric_ages:
        store_age_days = metric_ages[-1]

    avg_price = next((c.avg_price for c in reversed(ordered_contexts) if c.avg_price is not None), None)
    if avg_price is None and metric_prices:
        avg_price = _mean(metric_prices)
    price_tier = next((c.price_tier for c in reversed(ordered_contexts) if c.price_tier is not None), None) or (
        metric_tiers[-1] if metric_tiers else None
    )
    region = next((c.region for c in reversed(ordered_contexts) if c.region is not None), None)

    confounding: set[str] = set()
    unknown_event = missing_context_as_of
    explicit_confounded = False
    context_reports_clean = False
    context_reports_nonclean = False

    for context in ordered_contexts:
        if context.event_status == "clean":
            # A clean statement speaks for the days up to its date. Only one made
            # at the end of the matching window covers all of it; an earlier one
            # (say, the first day) leaves the remaining days unknown.
            if _as_date(context.context_as_of) >= campaign.pre_period_end:
                context_reports_clean = True
        elif context.event_status == "unknown":
            unknown_event = True
            context_reports_nonclean = True
        elif context.event_status == "confounded":
            explicit_confounded = True
            context_reports_nonclean = True
        for ev in context.events:
            if ev.known_at is None:
                unknown_event = True
                context_reports_nonclean = True
                continue
            if not _event_is_pre_treatment_knowable(ev, campaign):
                continue
            if not _event_overlaps_window(
                ev,
                window_start=campaign.pre_period_start,
                window_end=campaign.campaign_period_end,
            ):
                continue
            norm = _normalize_event_type(ev.event_type)
            if norm in CONFOUNDING_EXCLUSION_EVENTS:
                confounding.add(norm)
            elif norm == "unknown":
                unknown_event = True
                context_reports_nonclean = True

    pre_interventions: set[str] = set()
    metric_has_nonclean = False
    for m in pre_metrics:
        if m.event_status == "unknown":
            unknown_event = True
            metric_has_nonclean = True
        elif m.event_status == "confounded":
            explicit_confounded = True
            metric_has_nonclean = True
        for raw_ev in m.context_events:
            norm = _normalize_event_type(raw_ev)
            if norm in CONFOUNDING_EXCLUSION_EVENTS:
                confounding.add(norm)
            elif norm == "unknown":
                unknown_event = True
                metric_has_nonclean = True
        for iv_id in m.active_intervention_ids:
            if iv_id:
                pre_interventions.add(iv_id)

    metrics_all_clean = (
        bool(pre_metrics)
        and all(m.event_status == "clean" for m in pre_metrics)
        and not metric_has_nonclean
    )
    verified_clean = (
        not missing_context_as_of
        and not context_reports_nonclean
        and not metric_has_nonclean
        and (context_reports_clean or metrics_all_clean)
    )
    if not verified_clean and not confounding and not explicit_confounded:
        unknown_event = True

    has_context = any(
        value is not None for value in (store_type, store_age_days, avg_price, price_tier, region)
    )
    return _PreTreatmentStoreProfile(
        store_id=store_id,
        pre_avg_revenue=pre_avg,
        pre_slope=pre_slope,
        store_type=store_type,
        store_age_days=store_age_days,
        avg_price=avg_price,
        price_tier=price_tier,
        region=region,
        has_context=has_context,
        confounding_events=tuple(sorted(confounding)),
        unknown_event=unknown_event,
        explicit_confounded=explicit_confounded,
        pre_interventions=tuple(sorted(pre_interventions)),
    )


def _compute_pair_distance(
    treatment: _PreTreatmentStoreProfile,
    candidate: _PreTreatmentStoreProfile,
    *,
    use_context: bool,
    degraded_reason: str | None,
) -> tuple[float, float, dict[str, float], tuple[str, ...]]:
    rev_dist = abs(treatment.pre_avg_revenue - candidate.pre_avg_revenue)
    if not use_context:
        reasons = ["pre_revenue_nearest"]
        if degraded_reason:
            reasons.append(degraded_reason)
        return (
            _unsigned_round(rev_dist, 6),
            _unsigned_round(rev_dist, 6),
            {"revenue_distance": _unsigned_round(rev_dist, 4)},
            tuple(reasons),
        )

    rev_denom = max(abs(treatment.pre_avg_revenue), abs(candidate.pre_avg_revenue), 1.0)
    rev_norm = rev_dist / rev_denom
    total = rev_norm * 1.0
    components: dict[str, float] = {"revenue_norm": _unsigned_round(rev_norm, 6)}
    reasons: list[str] = ["pre_revenue_aligned" if rev_norm <= 0.15 else "pre_revenue_distance"]

    if treatment.store_type is not None and candidate.store_type is not None:
        t_dist = 0.0 if treatment.store_type == candidate.store_type else 1.0
        total += t_dist * 0.8
        components["store_type"] = t_dist
        reasons.append("store_type_match" if t_dist == 0.0 else "store_type_mismatch")

    if treatment.store_age_days is not None and candidate.store_age_days is not None:
        age_dist = min(abs(treatment.store_age_days - candidate.store_age_days) / 365.0, 2.0)
        total += age_dist * 0.5
        components["store_age"] = _unsigned_round(age_dist, 6)
        reasons.append("store_age_aligned" if age_dist <= 0.5 else "store_age_gap")

    if treatment.avg_price is not None and candidate.avg_price is not None:
        p_denom = max(abs(treatment.avg_price), abs(candidate.avg_price), 1.0)
        price_dist = abs(treatment.avg_price - candidate.avg_price) / p_denom
        total += price_dist * 0.6
        components["avg_price"] = _unsigned_round(price_dist, 6)
        reasons.append("price_aligned" if price_dist <= 0.15 else "price_gap")

    if treatment.price_tier is not None and candidate.price_tier is not None:
        tier_dist = 0.0 if treatment.price_tier == candidate.price_tier else 0.5
        total += tier_dist * 0.4
        components["price_tier"] = tier_dist
        reasons.append("price_tier_match" if tier_dist == 0.0 else "price_tier_mismatch")

    if treatment.region is not None and candidate.region is not None:
        reg_dist = 0.0 if treatment.region == candidate.region else 1.0
        total += reg_dist * 0.3
        components["region"] = reg_dist
        reasons.append("region_match" if reg_dist == 0.0 else "region_mismatch")

    if treatment.pre_slope is not None and candidate.pre_slope is not None:
        slope_dist = min(abs(treatment.pre_slope - candidate.pre_slope) * 10.0, 1.0)
        total += slope_dist * 0.5
        components["pre_trend_slope"] = _unsigned_round(slope_dist, 6)
        reasons.append("pre_trend_aligned" if slope_dist <= 0.2 else "pre_trend_gap")

    if degraded_reason:
        reasons.append(degraded_reason)
    return (
        _unsigned_round(total, 6),
        _unsigned_round(rev_dist, 6),
        components,
        tuple(reasons),
    )


def match_controls_with_diagnostics(campaign: AdCampaign) -> ControlMatchingResult:
    """Deterministic, order-invariant, strictly pre-treatment control matching.

    Only observations within ``[pre_period_start, pre_period_end]`` and
    point-in-time knowable store contexts/events are inspected. Campaign-period
    outcomes are never read here.
    """
    by_store = _group_by_store(campaign.observations)
    raw_mode = str(campaign.matching_mode or "contextual").strip().lower()
    matching_mode = raw_mode if raw_mode in VALID_MATCHING_MODES else "contextual"
    matching_window = {
        "pre_period_start": campaign.pre_period_start.isoformat(),
        "pre_period_end": campaign.pre_period_end.isoformat(),
    }

    canonical_treatments = sorted(dict.fromkeys(campaign.treatment_store_ids))
    canonical_candidates = sorted(dict.fromkeys(campaign.candidate_control_store_ids))
    treatment_set = set(canonical_treatments)
    pit_contexts, missing_as_of_stores = _pit_knowable_context(campaign)

    treatment_profiles: dict[str, _PreTreatmentStoreProfile] = {
        sid: _build_pre_treatment_profile(
            sid,
            campaign=campaign,
            pre_metrics=_in_period(by_store.get(sid, []), campaign, period="pre"),
            contexts=pit_contexts.get(sid, ()),
            missing_context_as_of=sid in missing_as_of_stores,
        )
        for sid in canonical_treatments
    }
    candidate_profiles: dict[str, _PreTreatmentStoreProfile] = {
        sid: _build_pre_treatment_profile(
            sid,
            campaign=campaign,
            pre_metrics=_in_period(by_store.get(sid, []), campaign, period="pre"),
            contexts=pit_contexts.get(sid, ()),
            missing_context_as_of=sid in missing_as_of_stores,
        )
        for sid in canonical_candidates
    }

    excluded_info: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    eligible_tier: dict[str, int] = {}
    eligible_event_status: dict[str, str] = {}

    for cid in canonical_candidates:
        profile = candidate_profiles[cid]
        exclusion_reasons: list[str] = []
        if cid in treatment_set:
            exclusion_reasons.append("treatment_store_overlap")
        if matching_mode != "baseline_revenue":
            for ev_type in profile.confounding_events:
                exclusion_reasons.append(f"confounding_event:{ev_type}")
            if profile.explicit_confounded and not profile.confounding_events:
                exclusion_reasons.append("confounding_event:unspecified")
            for iv_id in profile.pre_interventions:
                exclusion_reasons.append(f"pre_period_intervention:{iv_id}")
        if exclusion_reasons:
            excluded_info[cid] = (tuple(sorted(set(exclusion_reasons))), profile.confounding_events)
            continue
        if profile.confounding_events or profile.explicit_confounded or profile.pre_interventions:
            # Only the revenue baseline keeps such a store, and never as clean.
            eligible_tier[cid] = 1
            eligible_event_status[cid] = "confounded"
        elif profile.unknown_event:
            eligible_tier[cid] = 1
            eligible_event_status[cid] = "unknown"
        else:
            eligible_tier[cid] = 0
            eligible_event_status[cid] = "clean"

    use_context = matching_mode == "contextual" and (
        any(p.has_context for p in treatment_profiles.values())
        or any(candidate_profiles[cid].has_context for cid in eligible_tier)
    )

    candidate_pairs: list[
        tuple[int, float, float, str, str, dict[str, float], tuple[str, ...], tuple[str, ...], str]
    ] = []
    for tid in canonical_treatments:
        t_profile = treatment_profiles[tid]
        for cid, tier in eligible_tier.items():
            c_profile = candidate_profiles[cid]
            degraded = tier > 0
            distance, rev_dist, feature_distances, match_reasons = _compute_pair_distance(
                t_profile,
                c_profile,
                use_context=use_context,
                degraded_reason=(
                    f"degraded_{eligible_event_status[cid]}_event" if degraded else None
                ),
            )
            uncertainty = (
                ("confounded_event_context",)
                if eligible_event_status[cid] == "confounded"
                else ("unknown_event_context",)
                if degraded
                else ()
            )
            eligibility = "degraded" if degraded else "clean"
            candidate_pairs.append(
                (
                    tier,
                    round(distance, 8),
                    round(rev_dist, 8),
                    cid,
                    tid,
                    feature_distances,
                    match_reasons,
                    uncertainty,
                    eligibility,
                )
            )

    # Order-invariant global assignment: clean controls first, then smallest
    # distance, then smallest revenue gap, then deterministic store-ID tiebreak.
    candidate_pairs.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))

    used_treatments: set[str] = set()
    used_controls: set[str] = set()
    matched_by_treatment: dict[str, MatchedControl] = {}
    matched_control_reason: dict[str, tuple[str, tuple[str, ...]]] = {}
    for (
        _tier,
        distance,
        rev_dist,
        cid,
        tid,
        feature_distances,
        match_reasons,
        uncertainty,
        eligibility,
    ) in candidate_pairs:
        if tid in used_treatments or cid in used_controls:
            continue
        used_treatments.add(tid)
        used_controls.add(cid)
        t_avg = treatment_profiles[tid].pre_avg_revenue
        c_avg = candidate_profiles[cid].pre_avg_revenue
        matched_by_treatment[tid] = MatchedControl(
            treatment_store_id=tid,
            control_store_id=cid,
            match_distance=_unsigned_round(distance, 4),
            revenue_distance=_unsigned_round(rev_dist, 4),
            treatment_pre_avg=_unsigned_round(t_avg, 2),
            control_pre_avg=_unsigned_round(c_avg, 2),
            eligibility_status=eligibility,
            match_reasons=match_reasons,
            uncertainty_reasons=uncertainty,
            feature_distances=feature_distances,
        )
        matched_control_reason[cid] = (eligibility, match_reasons)

    matches = tuple(matched_by_treatment[tid] for tid in sorted(matched_by_treatment))

    decisions: list[ControlCandidateDecision] = []
    for cid in canonical_candidates:
        c_profile = candidate_profiles[cid]
        pre_rev = _unsigned_round(c_profile.pre_avg_revenue, 2)
        if cid in excluded_info:
            reasons, conf_events = excluded_info[cid]
            decisions.append(
                ControlCandidateDecision(
                    store_id=cid,
                    status="excluded",
                    reasons=reasons,
                    pre_avg_revenue=pre_rev,
                    confounding_events=conf_events,
                    event_status="confounded",
                )
            )
        elif cid in matched_control_reason:
            eligibility, m_reasons = matched_control_reason[cid]
            status_label = "degraded_matched" if eligibility == "degraded" else "matched"
            decisions.append(
                ControlCandidateDecision(
                    store_id=cid,
                    status=status_label,
                    reasons=m_reasons,
                    pre_avg_revenue=pre_rev,
                    confounding_events=c_profile.confounding_events,
                    event_status=eligible_event_status[cid],
                )
            )
        else:
            unmatched_reasons = (
                (
                    f"degraded_{eligible_event_status[cid]}_event",
                    "not_selected_capacity_or_distance",
                )
                if eligible_tier[cid] > 0
                else ("not_selected_capacity_or_distance",)
            )
            decisions.append(
                ControlCandidateDecision(
                    store_id=cid,
                    status="unmatched",
                    reasons=unmatched_reasons,
                    pre_avg_revenue=pre_rev,
                    confounding_events=c_profile.confounding_events,
                    event_status=eligible_event_status[cid],
                )
            )

    t_vals_all = [treatment_profiles[tid].pre_avg_revenue for tid in canonical_treatments]
    c_vals_all = [candidate_profiles[cid].pre_avg_revenue for cid in canonical_candidates]
    t_vals_matched = [treatment_profiles[m.treatment_store_id].pre_avg_revenue for m in matches]
    c_vals_matched = [candidate_profiles[m.control_store_id].pre_avg_revenue for m in matches]

    type_comparable = [
        (treatment_profiles[m.treatment_store_id].store_type, candidate_profiles[m.control_store_id].store_type)
        for m in matches
        if treatment_profiles[m.treatment_store_id].store_type is not None
        and candidate_profiles[m.control_store_id].store_type is not None
    ]
    context_match_rate = (
        _unsigned_round(
            sum(1 for t_type, c_type in type_comparable if t_type == c_type) / len(type_comparable),
            4,
        )
        if type_comparable
        else None
    )

    balance = MatchingBalanceSummary(
        candidate_control_count=len(canonical_candidates),
        eligible_control_count=len(eligible_tier),
        excluded_control_count=len(excluded_info),
        degraded_control_count=sum(1 for tier in eligible_tier.values() if tier > 0),
        effective_control_count=len(matches),
        pre_revenue_gap_before=(
            _unsigned_round(abs(_mean(t_vals_all) - _mean(c_vals_all)), 4)
            if t_vals_all and c_vals_all
            else None
        ),
        pre_revenue_gap_after=(
            _unsigned_round(abs(_mean(t_vals_matched) - _mean(c_vals_matched)), 4)
            if t_vals_matched and c_vals_matched
            else None
        ),
        standardized_mean_diff_before=_smd(t_vals_all, c_vals_all),
        standardized_mean_diff_after=_smd(t_vals_matched, c_vals_matched),
        context_match_rate=context_match_rate,
    )

    uncertainty_reasons = tuple(
        sorted({reason for m in matches for reason in m.uncertainty_reasons})
    )
    return ControlMatchingResult(
        matches=matches,
        by_store=by_store,
        candidate_decisions=tuple(decisions),
        balance=balance,
        matching_mode=matching_mode,
        matching_window=matching_window,
        uncertainty_reasons=uncertainty_reasons,
        treatment_flags={
            tid: flags
            for tid, profile in treatment_profiles.items()
            if (
                flags := (
                    *(f"event:{event}" for event in profile.confounding_events),
                    *(("event:confounded",) if profile.explicit_confounded else ()),
                    *(f"pre_period_intervention:{iv_id}" for iv_id in profile.pre_interventions),
                    *(("unknown_event_context",) if profile.unknown_event else ()),
                )
            )
        },
    )


def match_controls(
    campaign: AdCampaign,
) -> tuple[list[MatchedControl], dict[str, list[StoreDayMetric]]]:
    """Deterministic pre-treatment matching of treatment to candidate controls.

    Returns the matched pairs plus the campaign observations grouped by store, so
    callers do not regroup. Controls are matched without replacement; once
    eligible candidates run out, remaining treatment stores are left unmatched
    (ODP-ML-05 §8).
    """
    result = match_controls_with_diagnostics(campaign)
    return list(result.matches), result.by_store


def evaluate_placebo(
    campaign: AdCampaign,
    *,
    by_store: Mapping[str, list[StoreDayMetric]],
    matches: Sequence[MatchedControl],
    threshold: float = DEFAULT_PLACEBO_THRESHOLD,
) -> PlaceboTestResult:
    """In-time placebo DiD check strictly inside the pre-period."""
    if not matches:
        return PlaceboTestResult(
            status=PreTrendStatus.NOT_TESTED,
            placebo_effect=0.0,
            normalized_placebo_effect=0.0,
            threshold=threshold,
            split_date=None,
        )
    pre_dates = sorted(
        {
            metric.business_date
            for match in matches
            for store_id in (match.treatment_store_id, match.control_store_id)
            for metric in _in_period(by_store.get(store_id, []), campaign, period="pre")
        }
    )
    if len(pre_dates) < MIN_PLACEBO_POINTS:
        return PlaceboTestResult(
            status=PreTrendStatus.INCONCLUSIVE,
            placebo_effect=0.0,
            normalized_placebo_effect=0.0,
            threshold=threshold,
            split_date=None,
        )
    mid = len(pre_dates) // 2
    first_half = set(pre_dates[:mid])
    second_half = set(pre_dates[mid:])
    split_date = pre_dates[mid]

    pair_effects: list[float] = []
    treatment_first_levels: list[float] = []
    for match in matches:
        t_pre = _in_period(by_store.get(match.treatment_store_id, []), campaign, period="pre")
        c_pre = _in_period(by_store.get(match.control_store_id, []), campaign, period="pre")
        t_first = [m.revenue for m in t_pre if m.business_date in first_half]
        t_second = [m.revenue for m in t_pre if m.business_date in second_half]
        c_first = [m.revenue for m in c_pre if m.business_date in first_half]
        c_second = [m.revenue for m in c_pre if m.business_date in second_half]
        if not (t_first and t_second and c_first and c_second):
            continue
        t_first_mean = _mean(t_first)
        treatment_first_levels.append(t_first_mean)
        pair_effects.append((_mean(t_second) - t_first_mean) - (_mean(c_second) - _mean(c_first)))

    if not pair_effects:
        return PlaceboTestResult(
            status=PreTrendStatus.INCONCLUSIVE,
            placebo_effect=0.0,
            normalized_placebo_effect=0.0,
            threshold=threshold,
            split_date=split_date,
        )

    placebo_effect = _mean(pair_effects)
    baseline = max(abs(_mean(treatment_first_levels)), 1.0)
    normalized = abs(placebo_effect) / baseline
    status = PreTrendStatus.PASS if normalized <= threshold else PreTrendStatus.FAIL
    return PlaceboTestResult(
        status=status,
        placebo_effect=_unsigned_round(placebo_effect, 4),
        normalized_placebo_effect=_unsigned_round(normalized, 6),
        threshold=threshold,
        split_date=split_date,
    )


def evaluate_pre_trend(
    campaign: AdCampaign,
    *,
    by_store: Mapping[str, list[StoreDayMetric]],
    treatment_store_ids: Sequence[str],
    control_store_ids: Sequence[str],
    threshold: float = DEFAULT_PRE_TREND_THRESHOLD,
) -> PreTrendResult:
    """Parallel-trends check on normalised pre-period daily group revenue slopes."""
    if not control_store_ids:
        return PreTrendResult(
            status=PreTrendStatus.NOT_TESTED,
            treatment_slope=0.0,
            control_slope=0.0,
            slope_divergence=0.0,
            threshold=threshold,
        )
    treatment_days = _group_daily_means(campaign, by_store, treatment_store_ids, "pre")
    control_days = _group_daily_means(campaign, by_store, control_store_ids, "pre")
    if len(treatment_days) < MIN_PRE_TREND_POINTS or len(control_days) < MIN_PRE_TREND_POINTS:
        return PreTrendResult(
            status=PreTrendStatus.INCONCLUSIVE,
            treatment_slope=0.0,
            control_slope=0.0,
            slope_divergence=0.0,
            threshold=threshold,
        )
    treatment_slope = _normalised_slope([value for _, value in treatment_days])
    control_slope = _normalised_slope([value for _, value in control_days])
    divergence = abs(treatment_slope - control_slope)
    status = PreTrendStatus.PASS if divergence <= threshold else PreTrendStatus.FAIL
    return PreTrendResult(
        status=status,
        treatment_slope=round(treatment_slope, 6),
        control_slope=round(control_slope, 6),
        slope_divergence=round(divergence, 6),
        threshold=threshold,
    )


def detect_contamination(
    campaign: AdCampaign,
    *,
    by_store: Mapping[str, list[StoreDayMetric]],
    treatment_store_ids: Sequence[str],
    control_store_ids: Sequence[str],
) -> list[ContaminationFinding]:
    """Flag stores carrying non-ad interventions inside the campaign window.

    Only the verified native case on its own treatment store is the campaign
    itself. The same identifier on a control store is still contamination.

    Overlapping interventions make the effect unidentifiable (ODP-ML-05 §8.3,
    §15.3) and cap the evidence level at L2.
    """
    findings: list[ContaminationFinding] = []
    contexts_by_store: dict[str, list[StoreContext]] = defaultdict(list)
    for ctx in campaign.store_contexts:
        contexts_by_store[ctx.store_id].append(ctx)
    roles = [(treatment_store_ids, "treatment"), (control_store_ids, "control")]
    for store_ids, role in roles:
        for store_id in store_ids:
            intervention_ids: set[str] = set()
            for metric in _in_period(by_store.get(store_id, []), campaign, period="campaign"):
                for intervention_id in metric.active_intervention_ids:
                    own = (role == "treatment"
                        and (store_id, intervention_id) in campaign.verified_own_exposures)
                    if intervention_id and not own:
                        intervention_ids.add(intervention_id)
                for raw_ev in metric.context_events:
                    norm = _normalize_event_type(raw_ev)
                    if norm in CONFOUNDING_EXCLUSION_EVENTS:
                        intervention_ids.add(f"event:{norm}")
                    elif norm == "unknown":
                        intervention_ids.add("unknown_event_context")
                if metric.event_status == "confounded":
                    intervention_ids.add("event:confounded")
                elif metric.event_status == "unknown":
                    intervention_ids.add("unknown_event_context")
            for ctx in contexts_by_store.get(store_id, ()):
                if ctx.event_status == "confounded":
                    intervention_ids.add("event:confounded")
                elif ctx.event_status == "unknown" and (
                    ctx.context_as_of is None
                    or _as_date(ctx.context_as_of) >= campaign.campaign_period_start
                ):
                    intervention_ids.add("unknown_event_context")
                for ev in ctx.events:
                    if not _event_overlaps_window(
                        ev,
                        window_start=campaign.campaign_period_start,
                        window_end=campaign.campaign_period_end,
                    ):
                        continue
                    norm = _normalize_event_type(ev.event_type)
                    if norm in CONFOUNDING_EXCLUSION_EVENTS:
                        intervention_ids.add(f"event:{norm}")
                    elif norm == "unknown":
                        intervention_ids.add("unknown_event_context")
            if intervention_ids:
                findings.append(
                    ContaminationFinding(
                        store_id=store_id,
                        role=role,
                        intervention_ids=tuple(sorted(intervention_ids)),
                    )
                )
    return findings


def assess_evidence(
    *,
    has_treatment_data: bool,
    control_store_ids: Sequence[str],
    pre_trend_status: PreTrendStatus,
    contamination: Sequence[ContaminationFinding],
    placebo_status: PreTrendStatus | None = None,
    has_control_uncertainty: bool = False,
) -> EvidenceAssessment:
    """Assess whether the ladder applies, and if so where the design lands.

    ODP-ML-05 §5, §8.3, AC-07-02 for the ladder; ADR-0004 D3 for the split
    between assessability and strength.

    No treatment data means there is nothing to read, in either direction --
    the campaign cannot be called effective *or* ineffective. This used to
    return L0_ANECDOTAL, which claims an observation was made and rated at the
    bottom of the scale. ODP-BR-AD-004 wants that case reported as
    INSUFFICIENT_EVIDENCE, and it is not the same statement as L0.
    """
    if not has_treatment_data:
        return EvidenceAssessment(
            assessable=False,
            level=None,
            insufficiency_reason=EvidenceInsufficiencyReason.NO_TREATMENT_DATA,
        )
    if not control_store_ids:
        return EvidenceAssessment(assessable=True, level=EvidenceLevel.L1_BEFORE_AFTER)
    # Matched control present. Pre-trend not cleanly passing, failed placebo,
    # control-event uncertainty, OR a balance failure (intervention overlap)
    # caps the evidence at L2 (cannot claim causality).
    if pre_trend_status is not PreTrendStatus.PASS:
        return EvidenceAssessment(
            assessable=True, level=EvidenceLevel.L2_MATCHED_DESCRIPTIVE
        )
    if placebo_status is PreTrendStatus.FAIL:
        return EvidenceAssessment(
            assessable=True, level=EvidenceLevel.L2_MATCHED_DESCRIPTIVE
        )
    if has_control_uncertainty or contamination:
        return EvidenceAssessment(
            assessable=True, level=EvidenceLevel.L2_MATCHED_DESCRIPTIVE
        )
    return EvidenceAssessment(assessable=True, level=EvidenceLevel.L3_DID_VALIDATED)


def recommend(
    *,
    assessment: EvidenceAssessment,
    iromi: float,
    scale_iromi: float = SCALE_IROMI,
    continue_iromi: float = CONTINUE_IROMI,
) -> Recommendation:
    """Continue/Stop/Scale call (ODP-ML-05 §15.2/§15.3).

    Below L3 the effect is not a causal estimate, so no continue/stop call is
    made — the report is INCONCLUSIVE until the design is strengthened. An
    unassessable campaign is INCONCLUSIVE for the same reason, one step earlier.
    """
    if not is_causal_evidence(assessment):
        return Recommendation.INCONCLUSIVE
    if iromi >= scale_iromi:
        return Recommendation.SCALE
    if iromi >= continue_iromi:
        return Recommendation.CONTINUE
    return Recommendation.STOP


def _partition_evaluable_matches(
    campaign: AdCampaign,
    by_store: Mapping[str, list[StoreDayMetric]],
    matches: Sequence[MatchedControl],
) -> tuple[list[MatchedControl], set[str]]:
    """Separate pre-treatment matched pairs that have observations in every window.

    Never mutates the pre-treatment selected control set; missing campaign or
    pre-period observations are never filled with zero during estimation.
    """
    evaluable: list[MatchedControl] = []
    missing_reasons: set[str] = set()
    for match in matches:
        t_pre = _in_period(by_store.get(match.treatment_store_id, []), campaign, period="pre")
        t_post = _in_period(by_store.get(match.treatment_store_id, []), campaign, period="campaign")
        c_pre = _in_period(by_store.get(match.control_store_id, []), campaign, period="pre")
        c_post = _in_period(by_store.get(match.control_store_id, []), campaign, period="campaign")
        if not t_pre:
            missing_reasons.add("missing_treatment_pre_observation")
        if not t_post:
            missing_reasons.add("missing_treatment_campaign_observation")
        if not c_pre:
            missing_reasons.add("missing_control_pre_observation")
        if not c_post:
            missing_reasons.add("missing_control_campaign_observation")
        if t_pre and t_post and c_pre and c_post:
            evaluable.append(match)
    return evaluable, missing_reasons


def run_incrementality(
    campaign: AdCampaign | Mapping[str, Any],
    *,
    generated_at: datetime | None = None,
    pre_trend_threshold: float = DEFAULT_PRE_TREND_THRESHOLD,
    scale_iromi: float = SCALE_IROMI,
    continue_iromi: float = CONTINUE_IROMI,
    require_statsmodels: bool = False,
) -> IncrementalityReport:
    campaign = _coerce_campaign(campaign)
    generated = generated_at or datetime.now(UTC)
    if require_statsmodels:
        if not campaign.candidate_control_store_ids:
            raise AdLiftProductionExecutionError(
                "production AdLift requires an eligible control group; "
                "before/after fallback is prohibited"
            )
        missing_lineage = [
            f"{metric.store_id}:{metric.business_date.isoformat()}"
            for metric in campaign.observations
            if not metric.source_snapshot_ids
        ]
        if missing_lineage:
            raise AdLiftProductionExecutionError(
                "production AdLift observations are missing source snapshot lineage"
            )

    matching = match_controls_with_diagnostics(campaign)
    matches = list(matching.matches)
    by_store = matching.by_store
    evaluable_matches, missing_obs_reasons = _partition_evaluable_matches(campaign, by_store, matches)
    if require_statsmodels and not evaluable_matches:
        raise AdLiftProductionExecutionError("production AdLift could not create matched controls")
    control_store_ids = tuple(match.control_store_id for match in evaluable_matches)
    treatment_store_ids = campaign.treatment_store_ids
    # The effect is estimated only for treatment stores with a usable pair, so
    # its diagnostics, contamination checks and spend denominator read that same
    # cohort. Without any pair the before/after read covers every store (L1).
    matched_treatments = {match.treatment_store_id for match in evaluable_matches}
    cohort = (
        tuple(sid for sid in dict.fromkeys(treatment_store_ids) if sid in matched_treatments)
        if evaluable_matches
        else tuple(dict.fromkeys(treatment_store_ids))
    )
    uncovered = tuple(sid for sid in dict.fromkeys(treatment_store_ids) if sid not in cohort)
    if uncovered:
        estimated_ad_spend = round(sum(
            metric.ad_spend
            for metric in _period_metrics(campaign, by_store, cohort, "campaign")
        ), 2)
        spend_basis = "cohort_observed_panel_spend"
    else:
        estimated_ad_spend = campaign.ad_spend
        spend_basis = "campaign_ad_spend"
    estimation_scope = {
        "estimated_treatment_store_ids": list(cohort),
        "uncovered_treatment_store_ids": list(uncovered),
        "estimated_ad_spend": estimated_ad_spend,
        "spend_basis": spend_basis,
    }

    pre_trend = evaluate_pre_trend(
        campaign,
        by_store=by_store,
        treatment_store_ids=cohort,
        control_store_ids=control_store_ids,
        threshold=pre_trend_threshold,
    )
    placebo_test = evaluate_placebo(
        campaign,
        by_store=by_store,
        matches=evaluable_matches,
    )
    contamination = list(
        detect_contamination(
            campaign,
            by_store=by_store,
            treatment_store_ids=cohort,
            control_store_ids=control_store_ids,
        )
    )
    # Pre-treatment flags cap the claim exactly like campaign-window overlap does.
    flags_by_store = {(f.role, f.store_id): set(f.intervention_ids) for f in contamination}
    for store_id, flags in matching.treatment_flags.items():
        if store_id in cohort:
            flags_by_store.setdefault(("treatment", store_id), set()).update(flags)
    for match in evaluable_matches:
        if match.uncertainty_reasons:
            flags_by_store.setdefault(("control", match.control_store_id), set()).update(
                match.uncertainty_reasons
            )
    contamination = [
        ContaminationFinding(store_id=store_id, role=role, intervention_ids=tuple(sorted(flags)))
        for role, store_ids in (("treatment", cohort), ("control", control_store_ids))
        for store_id in dict.fromkeys(store_ids)
        if (flags := flags_by_store.get((role, store_id)))
    ]

    try:
        estimate = _estimate_incrementality(
            campaign,
            by_store=by_store,
            matches=evaluable_matches,
            treatment_store_ids=cohort,
        )
    except Exception as exc:
        if require_statsmodels:
            raise AdLiftProductionExecutionError(
                "production statsmodels DiD execution failed"
            ) from exc
        raise
    if require_statsmodels and estimate.estimator_metadata.get("library") != "statsmodels":
        raise AdLiftProductionExecutionError(
            "production AdLift did not execute the statsmodels DiD contract"
        )
    iromi = (
        round(estimate.incremental_gross_margin / estimated_ad_spend, 4)
        if estimated_ad_spend > 0
        else 0.0
    )

    has_treatment_data = any(
        _in_period(by_store.get(store_id, []), campaign, period="campaign")
        for store_id in cohort
    )
    uncertainty_reasons = {
        reason
        for match in evaluable_matches
        for reason in match.uncertainty_reasons
    } | missing_obs_reasons
    if uncovered:
        # A pair for part of the campaign does not support a claim about all of it.
        uncertainty_reasons.add("partial_treatment_coverage")
    for finding in contamination:
        if "unknown_event_context" in finding.intervention_ids:
            uncertainty_reasons.add("unknown_event_context")
    matching_balance = replace(
        matching.balance,
        effective_control_count=len(evaluable_matches),
    )
    assessment = assess_evidence(
        has_treatment_data=has_treatment_data,
        control_store_ids=control_store_ids,
        pre_trend_status=pre_trend.status,
        contamination=contamination,
        placebo_status=placebo_test.status,
        has_control_uncertainty=bool(uncertainty_reasons),
    )
    evidence_level = assessment.level
    causal_claim_allowed = is_causal_evidence(assessment)
    recommendation = recommend(
        assessment=assessment,
        iromi=iromi,
        scale_iromi=scale_iromi,
        continue_iromi=continue_iromi,
    )

    context_sources = _context_sources(
        campaign, (*treatment_store_ids, *campaign.candidate_control_store_ids)
    )
    source_snapshot_ids = tuple(
        snapshot_id
        for source in (*campaign.observations, *context_sources)
        for snapshot_id in source.source_snapshot_ids
    )

    intervention_writeback = _build_intervention_writeback(
        campaign,
        evidence_level=evidence_level,
        estimate=estimate,
        iromi=iromi,
        recommendation=recommendation,
        causal_claim_allowed=causal_claim_allowed,
    )
    label_registry_entry = _build_label_registry_entry(
        campaign,
        evidence_level=evidence_level,
        estimate=estimate,
        iromi=iromi,
        generated_at=generated,
        causal_claim_allowed=causal_claim_allowed,
    )

    evaluable_control_ids = {match.control_store_id for match in evaluable_matches}
    dropped_control_reasons: dict[str, list[str]] = defaultdict(list)
    for match in matches:
        if match.control_store_id in evaluable_control_ids:
            continue
        if not _in_period(by_store.get(match.control_store_id, []), campaign, period="pre"):
            dropped_control_reasons[match.control_store_id].append("missing_control_pre_observation")
        if not _in_period(by_store.get(match.control_store_id, []), campaign, period="campaign"):
            dropped_control_reasons[match.control_store_id].append("missing_control_campaign_observation")
    control_candidates = tuple(
        replace(
            candidate,
            reasons=tuple(dict.fromkeys((*candidate.reasons, *dropped_control_reasons[candidate.store_id]))),
        )
        if candidate.store_id in dropped_control_reasons
        else candidate
        for candidate in matching.candidate_decisions
    )

    return IncrementalityReport(
        report_id=f"adlift-report-{uuid4()}",
        campaign_id=campaign.campaign_id,
        campaign_name=campaign.name,
        channel=campaign.channel,
        treatment_store_ids=treatment_store_ids,
        control_store_ids=control_store_ids,
        matched_controls=tuple(evaluable_matches),
        pre_trend_status=pre_trend.status,
        pre_trend=pre_trend,
        measurement_method=ADLIFT_MEASUREMENT_METHOD,
        surface_revenue=estimate.surface_revenue,
        incremental_revenue=estimate.incremental_revenue,
        incremental_gross_margin=estimate.incremental_gross_margin,
        effect_interval=estimate.effect_interval,
        iromi=iromi,
        ad_spend=campaign.ad_spend,
        evidence_level=evidence_level,
        evidence_assessable=assessment.assessable,
        insufficiency_reason=assessment.insufficiency_reason,
        causal_claim_allowed=causal_claim_allowed,
        recommendation=recommendation,
        contamination=tuple(contamination),
        intervention_writeback=intervention_writeback,
        label_registry_entry=label_registry_entry,
        model_version=ADLIFT_MODEL_VERSION,
        feature_version=ADLIFT_FEATURE_VERSION,
        policy_version=ADLIFT_EVIDENCE_POLICY_VERSION,
        generated_at=generated,
        campaign_period_start=campaign.campaign_period_start,
        campaign_period_end=campaign.campaign_period_end,
        source_snapshot_ids=source_snapshot_ids,
        matching_mode=matching.matching_mode,
        matching_window=matching.matching_window,
        effective_control_count=len(evaluable_matches),
        control_candidates=control_candidates,
        matching_balance=matching_balance,
        placebo_test=placebo_test,
        uncertainty_reasons=tuple(sorted(uncertainty_reasons)),
        context_sources=context_sources,
        estimation_scope=estimation_scope,
        store_results=tuple(
            _store_incrementality_result(
                campaign,
                store_id=store_id,
                by_store=by_store,
                matches=matches,
                pre_trend_threshold=pre_trend_threshold,
                campaign_placebo_status=placebo_test.status,
            )
            for store_id in treatment_store_ids
        ),
        estimator_metadata=(
            {
                **estimate.estimator_metadata,
                "execution_mode": "production_oss",
                "library_version": version("statsmodels"),
                "model_version": ADLIFT_MODEL_VERSION,
            }
            if require_statsmodels
            else estimate.estimator_metadata
        ),
    )


def _store_incrementality_result(
    campaign: AdCampaign, *, store_id: str,
    by_store: Mapping[str, list[StoreDayMetric]], matches: Sequence[MatchedControl],
    pre_trend_threshold: float,
    campaign_placebo_status: PreTrendStatus = PreTrendStatus.NOT_TESTED,
) -> StoreIncrementalityResult:
    # Use the original pre-treatment match, filtering out pairs missing window observations.
    store_matches = tuple(match for match in matches if match.treatment_store_id == store_id)
    evaluable_matches, missing_reasons = _partition_evaluable_matches(campaign, by_store, store_matches)
    controls = tuple(match.control_store_id for match in evaluable_matches)
    estimate = _estimate_incrementality(campaign, by_store=by_store,
        matches=evaluable_matches, treatment_store_ids=(store_id,))
    pre_trend = evaluate_pre_trend(campaign, by_store=by_store,
        treatment_store_ids=(store_id,), control_store_ids=controls, threshold=pre_trend_threshold)
    placebo_test = evaluate_placebo(campaign, by_store=by_store, matches=evaluable_matches)
    contamination = detect_contamination(campaign, by_store=by_store,
        treatment_store_ids=(store_id,), control_store_ids=controls)
    has_uncertainty = bool(missing_reasons) or any(
        match.eligibility_status == "degraded" for match in evaluable_matches
    )
    effective_pretrend_status = (
        PreTrendStatus.FAIL
        if (
            pre_trend.status is PreTrendStatus.FAIL
            or placebo_test.status is PreTrendStatus.FAIL
            or campaign_placebo_status is PreTrendStatus.FAIL
        )
        else pre_trend.status
    )
    assessment = assess_evidence(
        has_treatment_data=bool(_in_period(by_store.get(store_id, []), campaign, period="campaign")),
        control_store_ids=controls,
        pre_trend_status=effective_pretrend_status,
        contamination=contamination,
        placebo_status=placebo_test.status,
        has_control_uncertainty=has_uncertainty,
    )
    snapshots = tuple(dict.fromkeys(tuple(
        snapshot for metric in campaign.observations
        if metric.store_id in (store_id, *controls)
        and (campaign.pre_period_start <= metric.business_date <= campaign.pre_period_end
            or campaign.campaign_period_start <= metric.business_date <= campaign.campaign_period_end)
        for snapshot in metric.source_snapshot_ids
    ) + tuple(
        snapshot for context in _context_sources(campaign, (store_id, *controls))
        for snapshot in context.source_snapshot_ids
    )))
    return StoreIncrementalityResult(
        store_id=store_id, incremental_revenue=estimate.incremental_revenue,
        incremental_gross_margin=estimate.incremental_gross_margin,
        ad_spend=round(sum(metric.ad_spend
            for metric in _in_period(by_store.get(store_id, []), campaign, period="campaign")), 2),
        control_store_ids=controls, pre_trend_status=effective_pretrend_status,
        evidence_assessable=assessment.assessable, insufficiency_reason=assessment.insufficiency_reason,
        source_snapshot_ids=snapshots,
    )


def evaluate_campaigns(
    campaigns: Iterable[AdCampaign | Mapping[str, Any]],
    *,
    generated_at: datetime | None = None,
) -> list[IncrementalityReport]:
    return [run_incrementality(campaign, generated_at=generated_at) for campaign in campaigns]


def _estimate_incrementality(
    campaign: AdCampaign,
    *,
    by_store: Mapping[str, list[StoreDayMetric]],
    matches: Sequence[MatchedControl],
    treatment_store_ids: Sequence[str],
) -> IncrementalityEstimate:
    """Matched-pair difference-in-differences (ODP-ML-05 §9.1).

    Effect = (Treated_Post - Treated_Pre) - (Control_Post - Control_Pre), per
    store-day, scaled by the treatment store's observed campaign days. Surface
    revenue (raw observed) is kept separate from the incremental estimate so the
    report can show both (AC-07-03).
    """
    treatment_campaign = _period_metrics(campaign, by_store, treatment_store_ids, "campaign")
    surface_revenue = round(sum(metric.revenue for metric in treatment_campaign), 2)
    surface_gross_margin = round(sum(metric.gross_margin for metric in treatment_campaign), 2)

    evaluable_matches, _ = _partition_evaluable_matches(campaign, by_store, matches)
    if not evaluable_matches:
        # No evaluable control pair: report the before/after change (non-causal, L1).
        treatment_pre = _period_metrics(campaign, by_store, treatment_store_ids, "pre")
        rev_delta = _mean(_revenue_values(treatment_campaign)) - _mean(
            _revenue_values(treatment_pre)
        )
        gm_delta = _mean(_margin_values(treatment_campaign)) - _mean(_margin_values(treatment_pre))
        store_days = len(treatment_campaign)
        point = round(gm_delta, 4)
        return IncrementalityEstimate(
            surface_revenue=surface_revenue,
            surface_gross_margin=surface_gross_margin,
            incremental_revenue=round(rev_delta * store_days, 2),
            incremental_gross_margin=round(gm_delta * store_days, 2),
            effect_interval=EffectInterval(
                metric="before_after_gm_per_store_day", low=point, point=point, high=point
            ),
            estimator_metadata={
                "library": None,
                "estimator": "before_after_difference",
                "causal": False,
                "sample_size": store_days,
                "effective_control_count": 0,
            },
        )

    revenue_effects: list[float] = []
    gm_effects: list[float] = []
    treated_campaign_days: list[int] = []
    for match in evaluable_matches:
        t_pre = _period_metrics(campaign, by_store, [match.treatment_store_id], "pre")
        t_post = _period_metrics(campaign, by_store, [match.treatment_store_id], "campaign")
        c_pre = _period_metrics(campaign, by_store, [match.control_store_id], "pre")
        c_post = _period_metrics(campaign, by_store, [match.control_store_id], "campaign")

        rev_did = (_mean(_revenue_values(t_post)) - _mean(_revenue_values(t_pre))) - (
            _mean(_revenue_values(c_post)) - _mean(_revenue_values(c_pre))
        )
        gm_did = (_mean(_margin_values(t_post)) - _mean(_margin_values(t_pre))) - (
            _mean(_margin_values(c_post)) - _mean(_margin_values(c_pre))
        )
        campaign_days = len(t_post)
        revenue_effects.append(rev_did)
        gm_effects.append(gm_did)
        treated_campaign_days.append(campaign_days)

    revenue_fit = _fit_statsmodels_matched_did(
        revenue_effects,
        treated_campaign_days,
        metric="did_revenue_per_store_day",
    )
    margin_fit = _fit_statsmodels_matched_did(
        gm_effects,
        treated_campaign_days,
        metric="did_gm_per_store_day",
    )

    return IncrementalityEstimate(
        surface_revenue=surface_revenue,
        surface_gross_margin=surface_gross_margin,
        incremental_revenue=round(revenue_fit.total_effect, 2),
        incremental_gross_margin=round(margin_fit.total_effect, 2),
        effect_interval=margin_fit.interval,
        estimator_metadata={
            "library": "statsmodels",
            "estimator": "WLS",
            "design": "matched_pair_difference_in_differences",
            "formula": "pair_did_effect ~ 1",
            "weights": "treated_campaign_days",
            "pair_count": len(gm_effects),
            "effective_control_count": len(evaluable_matches),
            "treated_campaign_days": sum(treated_campaign_days),
        },
    )


@dataclass(frozen=True)
class _StatsmodelsDiDFit:
    total_effect: float
    interval: EffectInterval


def _fit_statsmodels_matched_did(
    effects: Sequence[float],
    treated_campaign_days: Sequence[int],
    *,
    metric: str,
) -> _StatsmodelsDiDFit:
    """Estimate the weighted matched-pair DiD effect with statsmodels WLS."""
    try:
        import statsmodels.api as sm
    except ModuleNotFoundError as exc:
        raise RuntimeError("statsmodels is required for matched-control DiD estimation") from exc

    usable = [
        (float(effect), int(days))
        for effect, days in zip(effects, treated_campaign_days, strict=True)
        if days > 0
    ]
    if not usable:
        interval = EffectInterval(metric=metric, low=0.0, point=0.0, high=0.0)
        return _StatsmodelsDiDFit(total_effect=0.0, interval=interval)

    outcome = np.asarray([effect for effect, _days in usable], dtype=float)
    weights = np.asarray([days for _effect, days in usable], dtype=float)
    fit = sm.WLS(outcome, np.ones((len(usable), 1)), weights=weights).fit()
    point_value = float(fit.params[0])
    total_effect = point_value * float(np.sum(weights))
    point = round(point_value, 4)
    if len(usable) < 2:
        return _StatsmodelsDiDFit(
            total_effect=total_effect,
            interval=EffectInterval(metric=metric, low=point, point=point, high=point),
        )

    standard_error_value = float(fit.bse[0])
    if not np.isfinite(standard_error_value):
        standard_error_value = 0.0
    standard_error = round(standard_error_value, 6)
    if standard_error == 0.0:
        low = high = point
    else:
        low_value, high_value = (
            float(bound) for bound in fit.conf_int(alpha=DID_EFFECT_CI_ALPHA)[0]
        )
        low, high = round(low_value, 4), round(high_value, 4)
    return _StatsmodelsDiDFit(
        total_effect=total_effect,
        interval=EffectInterval(
            metric=metric,
            low=low,
            point=point,
            high=high,
            standard_error=standard_error,
        ),
    )


def _build_intervention_writeback(
    campaign: AdCampaign,
    *,
    evidence_level: EvidenceLevel | None,
    estimate: IncrementalityEstimate,
    iromi: float,
    recommendation: Recommendation,
    causal_claim_allowed: bool,
) -> dict[str, Any]:
    """Writeback packet for InterventionOps (AC-07-05); composes with ODP-R4-001."""
    return {
        "intervention_type": "ad_campaign",
        "campaign_id": campaign.campaign_id,
        "campaign_intervention_id": campaign.campaign_intervention_id,
        "treatment_store_ids": list(campaign.treatment_store_ids),
        "incremental_gross_margin": estimate.incremental_gross_margin,
        "iromi": iromi,
        "evidence_level": evidence_level.value if evidence_level is not None else None,
        "causal_claim_allowed": causal_claim_allowed,
        "recommendation": recommendation.value,
    }


def _build_label_registry_entry(
    campaign: AdCampaign,
    *,
    evidence_level: EvidenceLevel | None,
    estimate: IncrementalityEstimate,
    iromi: float,
    generated_at: datetime,
    causal_claim_allowed: bool,
) -> dict[str, Any]:
    """Outcome label for the Label Registry (AC-07-05, output-contract §5.1)."""
    return {
        "campaign_id": campaign.campaign_id,
        "label_type": "ad_incrementality",
        "measurement_method": ADLIFT_MEASUREMENT_METHOD,
        "incremental_revenue": estimate.incremental_revenue,
        "incremental_gross_margin": estimate.incremental_gross_margin,
        "iromi": iromi,
        "evidence_level": evidence_level.value if evidence_level is not None else None,
        "causal_claim_allowed": causal_claim_allowed,
        "label_maturity_time": campaign.campaign_period_end.isoformat(),
        "labeled_at": generated_at.isoformat(),
    }


def _group_daily_means(
    campaign: AdCampaign,
    by_store: Mapping[str, list[StoreDayMetric]],
    store_ids: Sequence[str],
    period: str,
) -> list[tuple[date, float]]:
    per_day: dict[date, list[float]] = defaultdict(list)
    for store_id in store_ids:
        for metric in _in_period(by_store.get(store_id, []), campaign, period=period):
            per_day[metric.business_date].append(metric.revenue)
    return [(day, _mean(values)) for day, values in sorted(per_day.items())]


def _period_metrics(
    campaign: AdCampaign,
    by_store: Mapping[str, list[StoreDayMetric]],
    store_ids: Sequence[str],
    period: str,
) -> list[StoreDayMetric]:
    metrics: list[StoreDayMetric] = []
    for store_id in store_ids:
        metrics.extend(_in_period(by_store.get(store_id, []), campaign, period=period))
    return metrics


def _in_period(
    metrics: Iterable[StoreDayMetric], campaign: AdCampaign, *, period: str
) -> list[StoreDayMetric]:
    if period == "pre":
        start, end = campaign.pre_period_start, campaign.pre_period_end
    else:
        start, end = campaign.campaign_period_start, campaign.campaign_period_end
    return [metric for metric in metrics if start <= metric.business_date <= end]


def _revenues(
    metrics: Iterable[StoreDayMetric], campaign: AdCampaign, *, period: str
) -> list[float]:
    return _revenue_values(_in_period(metrics, campaign, period=period))


def _revenue_values(metrics: Iterable[StoreDayMetric]) -> list[float]:
    return [metric.revenue for metric in metrics]


def _margin_values(metrics: Iterable[StoreDayMetric]) -> list[float]:
    return [metric.gross_margin for metric in metrics]


def _group_by_store(
    metrics: Iterable[StoreDayMetric],
) -> dict[str, list[StoreDayMetric]]:
    grouped: dict[str, list[StoreDayMetric]] = defaultdict(list)
    for metric in metrics:
        grouped[metric.store_id].append(metric)
    for items in grouped.values():
        items.sort(key=lambda metric: metric.business_date)
    return grouped


def _normalised_slope(values: Sequence[float]) -> float:
    slope = _least_squares_slope(values)
    level = _mean(values)
    if level <= 0:
        return 0.0
    return slope / level


def _least_squares_slope(values: Sequence[float]) -> float:
    """Ordinary-least-squares slope of ``values`` against their index.

    Backed by ``numpy.polyfit`` (degree-1 least squares) so the pre-trend test
    uses the library implementation rather than a hand-rolled normal equation.
    """
    n = len(values)
    if n < 2:
        return 0.0
    index = np.arange(n, dtype=float)
    slope = np.polyfit(index, np.asarray(values, dtype=float), 1)[0]
    return float(slope)


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def _coerce_campaign(item: AdCampaign | Mapping[str, Any]) -> AdCampaign:
    if isinstance(item, AdCampaign):
        return item
    return AdCampaign.from_mapping(item)


def _coerce_metric(item: StoreDayMetric | Mapping[str, Any]) -> StoreDayMetric:
    if isinstance(item, StoreDayMetric):
        return item
    return StoreDayMetric.from_mapping(item)


def _normalize_event_type(raw: str) -> str:
    cleaned = raw.strip().lower()
    if not cleaned:
        return "unknown"
    return CONFOUNDING_EVENT_ALIASES.get(cleaned, cleaned)


def _unsigned_round(value: float, digits: int) -> float:
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0.0 else rounded


def _smd(treatment_values: Sequence[float], control_values: Sequence[float]) -> float | None:
    if not treatment_values or not control_values:
        return None
    diff = abs(_mean(treatment_values) - _mean(control_values))
    if diff == 0.0:
        return 0.0
    t_var = float(np.var(np.asarray(treatment_values, dtype=float), ddof=1)) if len(treatment_values) >= 2 else 0.0
    c_var = float(np.var(np.asarray(control_values, dtype=float), ddof=1)) if len(control_values) >= 2 else 0.0
    pooled = float(np.sqrt((t_var + c_var) / 2.0))
    if pooled == 0.0:
        return _unsigned_round(diff / max(abs(_mean(treatment_values)), abs(_mean(control_values)), 1.0), 6)
    return _unsigned_round(diff / pooled, 6)


def _as_date(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


def _source_snapshot_lineage(raw: Any) -> tuple[str, ...]:
    """Snapshot identities from a raw payload, checked before any conversion.

    Only a list of non-blank strings names a source. ``[null]``, blanks, a bare
    string (which would iterate into characters) or nested objects name none,
    and one bad entry voids the whole claim rather than being dropped from it.
    """
    if not isinstance(raw, (list, tuple)) or not raw:
        return ()
    if any(not isinstance(item, str) or not item.strip() for item in raw):
        return ()
    return tuple(raw)


def _as_utc_instant(value: date | datetime | None) -> datetime:
    """A total order for date and datetime statements; a bare date is its day start."""
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return datetime.combine(value, time.min, tzinfo=UTC)


def _context_order_key(context: StoreContext) -> tuple[Any, ...]:
    """Full statement time, then a unique content key: never the array position."""
    return (
        context.store_id,
        _as_utc_instant(context.context_as_of),
        context.source_snapshot_ids,
        repr(context.to_dict()),
    )


def _parse_datetime_or_date(value: Any) -> date | datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    if "T" in raw or " " in raw:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return date.fromisoformat(raw)


def _optional_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    return _parse_date(value)


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    return int(value)


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    return float(value)


def _parse_date(value: date | datetime | str | None) -> date:
    if value is None:
        return datetime.now(UTC).date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _first_present(data: Mapping[str, Any], *keys: str, default: Any) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default
