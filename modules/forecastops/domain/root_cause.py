"""Immutable diagnostic inputs and the versioned Stage C evidence judgement.

MOD04/ML03/UX04 distinguish evidence from candidate ranking. A saved Forecast
value is recorded model evidence; a source snapshot ID alone does not verify
the underlying observation, bytes or point-in-time availability.

The envelope stays evidence only: it never carries a cause. Stage C judges each
of the eleven cause families from that envelope with one named, versioned rule
method. A non-unknown judgement cites the recorded source id/version/time it
read and the calculation it made; a family without an admitted, in-window,
point-in-time source stays ``unknown``. A judgement is co-occurrence in the
diagnostic window, never an estimated causal effect or a validated accuracy.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

CAUSE_CATEGORIES = (
    "Revenue Residual", "Store-age Ramp", "Seasonality", "Equipment Availability",
    "Cost Unit", "Customer Experience", "Price", "Ad", "Promotion", "Competitor",
    "External Shock",
)
EVIDENCE_SCHEMA = "forecast-diagnostic-evidence-v2"

# Which recorded source kinds may speak for which family. A family absent here
# (Seasonality, Competitor) has no admitted owner and always stays unknown.
DIMENSION_WINDOW_SOURCE = "recorded_forecast_alert_window"
DIMENSION_EVENT_SOURCE = "recorded_operational_event"
STORE_PROFILE_SOURCE = "canonical_store_profile"
INTERVENTION_SOURCE = "intervention_execution"
CONFOUNDER_SOURCE = "intervention_confounder"
DIMENSION_FAMILIES = {
    "revenue": "Revenue Residual", "unit_cost": "Cost Unit",
    "cs_topic": "Customer Experience", "equipment_downtime": "Equipment Availability",
}
INTERVENTION_FAMILIES = {
    "PROMOTION": "Promotion", "PRICE_CHANGE": "Price",
    "AD_CAMPAIGN": "Ad", "EXTERNAL_SHOCK": "External Shock",
}
CONFOUNDER_FAMILIES = {"road_construction": "External Shock"}
_FAMILY_SOURCES = {
    **{family: (DIMENSION_WINDOW_SOURCE, DIMENSION_EVENT_SOURCE)
       for family in DIMENSION_FAMILIES.values()},
    "Store-age Ramp": (STORE_PROFILE_SOURCE,),
    "Promotion": (INTERVENTION_SOURCE,), "Price": (INTERVENTION_SOURCE,),
    "Ad": (INTERVENTION_SOURCE,), "External Shock": (INTERVENTION_SOURCE, CONFOUNDER_SOURCE),
}
_READINGS = {
    DIMENSION_WINDOW_SOURCE: ("abnormal", "normal", "unassessed"),
    DIMENSION_EVENT_SOURCE: ("recorded",),
    STORE_PROFILE_SOURCE: ("recorded",),
    INTERVENTION_SOURCE: ("executed", "unexecuted"),
    CONFOUNDER_SOURCE: ("recorded",),
}


class DiagnosticEvidenceUnavailable(RuntimeError):
    """The actual owner/source cannot establish the diagnostic input."""


class DiagnosticEvidenceDenied(PermissionError):
    """Current authenticated object scope does not permit this input."""


class DiagnosticEvidenceConflict(RuntimeError):
    """An immutable identity cannot be rebound to different evidence."""


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _aware(value: object) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _scalar(value: object) -> bool:
    if value is None or type(value) in (str, bool):
        return True
    return type(value) in (int, float) and math.isfinite(value)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True)
class RecordedDiagnosticFact:
    name: str
    value: str | int | float | None
    source_kind: str
    source_id: str
    source_version: str
    recorded_at: datetime

    def __post_init__(self) -> None:
        if not all(_text(value) for value in (
            self.name, self.source_kind, self.source_id, self.source_version,
        )) or not _aware(self.recorded_at):
            raise ValueError("Diagnostic fact requires an exact recorded source")
        if self.value is not None and type(self.value) not in (str, int, float):
            raise ValueError("Diagnostic fact value is not a recorded scalar")
        if type(self.value) in (int, float) and not math.isfinite(self.value):
            raise ValueError("Diagnostic fact must be finite")

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "recorded_at": self.recorded_at.isoformat(),
                "independent_observation_verified": False}


@dataclass(frozen=True)
class RecordedDiagnosticSignal:
    """One recorded, same-tenant source reading for exactly one cause family.

    The reader copies it from an existing owner (Forecast alert/output, store
    master, intervention workflow); no request or caller supplies it.
    """

    family: str
    source_kind: str
    source_id: str
    source_version: str
    recorded_at: datetime
    observed_start: datetime
    observed_end: datetime
    reading: str
    attributes: tuple[tuple[str, str | int | float | bool | None], ...] = ()

    def __post_init__(self) -> None:
        if (self.family not in _FAMILY_SOURCES
                or self.source_kind not in _FAMILY_SOURCES[self.family]
                or self.reading not in _READINGS[self.source_kind]):
            raise ValueError("Diagnostic signal has no admitted owner for this family")
        if not all(_text(value) for value in (self.source_id, self.source_version)):
            raise ValueError("Diagnostic signal requires an exact recorded source")
        if (not all(_aware(value) for value in (
                self.recorded_at, self.observed_start, self.observed_end))
                or self.observed_start > self.observed_end):
            raise ValueError("Diagnostic signal requires an aware observed interval")
        if (type(self.attributes) is not tuple
                or any(type(row) is not tuple or len(row) != 2 or not _text(row[0])
                       or not _scalar(row[1]) for row in self.attributes)
                or len({key for key, _ in self.attributes}) != len(self.attributes)):
            raise ValueError("Diagnostic signal attributes are not recorded scalars")

    def attribute(self, key: str) -> object:
        return dict(self.attributes).get(key)

    def to_dict(self) -> dict[str, object]:
        return {
            "family": self.family, "source_kind": self.source_kind,
            "source_id": self.source_id, "source_version": self.source_version,
            "recorded_at": self.recorded_at.isoformat(),
            "observed_start": self.observed_start.isoformat(),
            "observed_end": self.observed_end.isoformat(),
            "reading": self.reading, "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class DiagnosticEvidenceEnvelope:
    tenant_id: str
    store_id: str
    issue_id: str
    workflow_version: int
    alert_id: str
    forecast_output_id: str
    prediction_run_id: str
    forecast_version: int
    prediction_origin_time: datetime
    feature_snapshot_time: datetime
    scored_at: datetime
    source_snapshot_ids: tuple[str, ...]
    versions: tuple[tuple[str, str], ...]
    facts: tuple[RecordedDiagnosticFact, ...]
    window_start: datetime
    window_end: datetime
    signals: tuple[RecordedDiagnosticSignal, ...]
    unknown_categories: tuple[str, ...] = CAUSE_CATEGORIES
    schema_version: str = EVIDENCE_SCHEMA

    def __post_init__(self) -> None:
        if not all(_text(value) for value in (
            self.tenant_id, self.store_id, self.issue_id, self.alert_id,
            self.forecast_output_id, self.prediction_run_id,
        )) or self.issue_id != "ISS-FC-" + self.alert_id:
            raise ValueError("Diagnostic evidence requires exact tenant/store/issue/source IDs")
        if any(type(value) is not int or value < 1 for value in (
            self.workflow_version, self.forecast_version,
        )):
            raise ValueError("Diagnostic evidence requires retained versions")
        if not all(_aware(value) for value in (
            self.prediction_origin_time, self.feature_snapshot_time, self.scored_at,
        )) or self.feature_snapshot_time > self.prediction_origin_time:
            raise ValueError("Diagnostic evidence has invalid point-in-time execution metadata")
        if (type(self.source_snapshot_ids) is not tuple or not self.source_snapshot_ids
                or not all(_text(value) for value in self.source_snapshot_ids)
                or len(set(self.source_snapshot_ids)) != len(self.source_snapshot_ids)):
            raise ValueError("Diagnostic evidence requires unique saved snapshot references")
        if (type(self.versions) is not tuple or not self.versions
                or any(type(row) is not tuple or len(row) != 2
                       or not all(_text(value) for value in row) for row in self.versions)
                or len({key for key, _ in self.versions}) != len(self.versions)):
            raise ValueError("Diagnostic evidence versions are not immutable unique bindings")
        if (type(self.facts) is not tuple or not self.facts
                or not all(type(row) is RecordedDiagnosticFact for row in self.facts)
                or len({row.name for row in self.facts}) != len(self.facts)):
            raise ValueError("Diagnostic evidence facts are not immutable unique records")
        for fact in self.facts:
            fact.__post_init__()
        if (not _aware(self.window_start) or not _aware(self.window_end)
                or not self.window_start < self.window_end <= self.prediction_origin_time):
            raise ValueError("Diagnostic window must end at or before the prediction origin")
        if (type(self.signals) is not tuple
                or not all(type(row) is RecordedDiagnosticSignal for row in self.signals)
                or len({(row.family, row.source_kind, row.source_id) for row in self.signals})
                != len(self.signals)):
            raise ValueError("Diagnostic signals are not immutable unique records")
        for signal in self.signals:
            signal.__post_init__()
            # Point-in-time admission is the reader's duty; a later record can
            # never be retained as evidence known at the prediction origin.
            if signal.recorded_at > self.prediction_origin_time:
                raise ValueError("Diagnostic signal was recorded after the prediction origin")
        if self.unknown_categories != CAUSE_CATEGORIES or self.schema_version != EVIDENCE_SCHEMA:
            raise ValueError("Evidence collection does not produce cause candidates")

    def source_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version, "tenant_id": self.tenant_id,
            "store_id": self.store_id, "issue_id": self.issue_id, "alert_id": self.alert_id,
            "forecast_output_id": self.forecast_output_id,
            "prediction_run_id": self.prediction_run_id, "forecast_version": self.forecast_version,
            "prediction_origin_time": self.prediction_origin_time.isoformat(),
            "feature_snapshot_time": self.feature_snapshot_time.isoformat(),
            "scored_at": self.scored_at.isoformat(),
            "source_snapshot_references": [{"id": value, "verification": "unverified_reference"}
                                           for value in self.source_snapshot_ids],
            "versions": dict(self.versions), "facts": [row.to_dict() for row in self.facts],
            "observation_window": {"start": self.window_start.isoformat(),
                                   "end": self.window_end.isoformat()},
            "signals": [row.to_dict() for row in self.signals],
            "unknown_categories": list(self.unknown_categories),
            "cause_candidates": None, "evidence_strength": None, "data_confidence": None,
        }

    @property
    def source_sha256(self) -> str:
        return hashlib.sha256(_canonical(self.source_dict()).encode()).hexdigest()

    @property
    def evidence_id(self) -> str:
        return "diagnostic-evidence-" + str(uuid5(
            NAMESPACE_URL, _canonical([
                self.schema_version, self.tenant_id, self.store_id, self.issue_id,
                self.alert_id, self.forecast_output_id, self.prediction_run_id, self.forecast_version,
            ]),
        ))

    def to_dict(self) -> dict[str, object]:
        return {**self.source_dict(), "evidence_id": self.evidence_id,
                "workflow_version": self.workflow_version, "source_sha256": self.source_sha256}


@dataclass(frozen=True)
class DiagnosticEvidenceJob:
    """Future worker command contains source identity, never caller metric values."""

    tenant_id: str
    store_id: str
    issue_id: str
    expected_source_sha256: str

    def __post_init__(self) -> None:
        if not all(_text(value) for value in (self.tenant_id, self.store_id, self.issue_id)):
            raise ValueError("Diagnostic job requires explicit owned source IDs")
        if (not isinstance(self.expected_source_sha256, str)
                or len(self.expected_source_sha256) != 64
                or any(value not in "0123456789abcdef" for value in self.expected_source_sha256)):
            raise ValueError("Diagnostic job requires an exact expected source hash")

    @classmethod
    def from_payload(cls, payload: object) -> DiagnosticEvidenceJob:
        fields = {"tenant_id", "store_id", "issue_id", "expected_source_sha256"}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise ValueError("Diagnostic job accepts source identity only")
        return cls(**payload)

    def require_source(self, evidence: DiagnosticEvidenceEnvelope) -> None:
        if (type(evidence) is not DiagnosticEvidenceEnvelope
                or (evidence.tenant_id, evidence.store_id, evidence.issue_id, evidence.source_sha256)
                != (self.tenant_id, self.store_id, self.issue_id, self.expected_source_sha256)):
            raise DiagnosticEvidenceConflict("Diagnostic worker source has changed")


@dataclass(frozen=True)
class RootCauseMethodConfiguration:
    """Explicit method lineage; a method refuses any configuration but its own."""

    method_id: str
    method_version: str
    parameter_sha256: str
    feature_schema_version: str
    evaluation_dataset_id: str

    def __post_init__(self) -> None:
        if not all(_text(value) for value in (
            self.method_id, self.method_version, self.feature_schema_version, self.evaluation_dataset_id,
        )) or (not isinstance(self.parameter_sha256, str) or len(self.parameter_sha256) != 64
               or any(value not in "0123456789abcdef" for value in self.parameter_sha256)):
            raise ValueError("Root-cause method requires explicit versioned validation lineage")


class VersionedRootCauseMethod(Protocol):
    """Stage C contract: a named, versioned, deterministic judgement method."""

    method_id: str
    method_version: str
    parameter_sha256: str

    def analyze(
        self, evidence: DiagnosticEvidenceEnvelope, configuration: RootCauseMethodConfiguration,
    ) -> object: ...


SUPPORTED, CONTRADICTED, UNKNOWN = "supported", "contradicted", "unknown"
# Wire vocabulary: ROOT_CAUSE_EVIDENCE_ROLES in the web client must list the
# same roles, or it refuses the whole assessment (contract test pins both).
CAUSE_EVIDENCE_ROLES = (
    "supporting", "contradicting", "source_event", "pending_execution",
    "excluded_unassessed", "excluded_stale",
)
_COMMON_LIMITATION = ("Co-occurrence with the diagnostic window only; no causal effect "
                      "is estimated and no accuracy is validated.")


@dataclass(frozen=True)
class CauseEvidenceReference:
    """Exact recorded source a judgement read, and the role it played."""

    role: str
    source_kind: str
    source_id: str
    source_version: str
    recorded_at: datetime
    observed_start: datetime
    observed_end: datetime

    def __post_init__(self) -> None:
        if self.role not in CAUSE_EVIDENCE_ROLES:
            raise ValueError("Cause evidence requires a known role")

    @classmethod
    def of(cls, role: str, signal: RecordedDiagnosticSignal) -> CauseEvidenceReference:
        return cls(role, signal.source_kind, signal.source_id, signal.source_version,
                   signal.recorded_at, signal.observed_start, signal.observed_end)

    def to_dict(self) -> dict[str, object]:
        return {"role": self.role, "source_kind": self.source_kind, "source_id": self.source_id,
                "source_version": self.source_version, "recorded_at": self.recorded_at.isoformat(),
                "observed_start": self.observed_start.isoformat(),
                "observed_end": self.observed_end.isoformat()}


@dataclass(frozen=True)
class CauseJudgement:
    category: str
    state: str
    reason_code: str
    rationale: str
    calculation: tuple[tuple[str, str | int | float | bool | None], ...]
    evidence: tuple[CauseEvidenceReference, ...]
    limitations: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.category not in CAUSE_CATEGORIES or self.state not in (SUPPORTED, CONTRADICTED, UNKNOWN):
            raise ValueError("Cause judgement requires a known family and state")
        if self.state != UNKNOWN and not any(
                row.role in ("supporting", "contradicting") for row in self.evidence):
            raise ValueError("A non-unknown judgement must cite its recorded source")
        if not _text(self.reason_code) or not _text(self.rationale):
            raise ValueError("Cause judgement requires a reason")

    def to_dict(self) -> dict[str, object]:
        return {"category": self.category, "state": self.state, "reason_code": self.reason_code,
                "rationale": self.rationale, "calculation": dict(self.calculation),
                "evidence": [row.to_dict() for row in self.evidence],
                "limitations": list(self.limitations)}


@dataclass(frozen=True)
class RootCauseAssessment:
    """Derived on read from retained evidence; never a separately saved record."""

    method_id: str
    method_version: str
    parameter_sha256: str
    evidence_id: str
    source_sha256: str
    prediction_origin_time: datetime
    window_start: datetime
    window_end: datetime
    judgements: tuple[CauseJudgement, ...]
    # Exact identity of the judged evidence, copied from the envelope, so a
    # consumer can check the judgement belongs to the Forecast it shows.
    tenant_id: str
    store_id: str
    issue_id: str
    alert_id: str
    forecast_output_id: str

    def __post_init__(self) -> None:
        if tuple(row.category for row in self.judgements) != CAUSE_CATEGORIES:
            raise ValueError("Assessment must judge every cause family exactly once")
        if not all(_text(value) for value in (
                self.tenant_id, self.store_id, self.issue_id, self.alert_id, self.forecast_output_id)):
            raise ValueError("Assessment requires the judged evidence identity")

    @property
    def assessment_id(self) -> str:
        return "root-cause-assessment-" + str(uuid5(NAMESPACE_URL, _canonical([
            self.method_id, self.method_version, self.parameter_sha256,
            self.evidence_id, self.source_sha256,
        ])))

    def to_dict(self) -> dict[str, object]:
        return {
            "assessment_id": self.assessment_id, "method_id": self.method_id,
            "tenant_id": self.tenant_id, "store_id": self.store_id, "issue_id": self.issue_id,
            "alert_id": self.alert_id, "forecast_output_id": self.forecast_output_id,
            "method_version": self.method_version, "parameter_sha256": self.parameter_sha256,
            "evidence_id": self.evidence_id, "source_sha256": self.source_sha256,
            "prediction_origin_time": self.prediction_origin_time.isoformat(),
            "observation_window": {"start": self.window_start.isoformat(),
                                   "end": self.window_end.isoformat()},
            "causal_effect_estimated": False, "accuracy_validated": False,
            "judgements": [row.to_dict() for row in self.judgements],
        }


def _overlap_seconds(start: datetime, end: datetime, window_start: datetime, window_end: datetime) -> float:
    return max((min(end, window_end) - max(start, window_start)).total_seconds(), 0.0)


def _in_window(signal: RecordedDiagnosticSignal, start: datetime, end: datetime) -> bool:
    if signal.observed_start == signal.observed_end:
        return start <= signal.observed_start <= end
    return signal.observed_start < end and signal.observed_end > start


def _coverage(signals, start: datetime, end: datetime) -> float:
    """Share of the window covered by the union of the signals' intervals."""
    spans = sorted((max(row.observed_start, start), min(row.observed_end, end)) for row in signals)
    covered, cursor = 0.0, start
    for low, high in spans:
        low = max(low, cursor)
        if high > low:
            covered += (high - low).total_seconds()
            cursor = high
    return round(covered / (end - start).total_seconds(), 4)


def _simulated(signals) -> tuple[str, ...]:
    if any(row.attribute("data_provenance") not in (None, "REAL") for row in signals):
        return ("At least one cited source is engineering/simulated data, not verified field data.",)
    return ()


class TraceableEvidenceRootCauseMethod:
    """Stage C rules over recorded evidence; same evidence + version, same result.

    Window: the issue's own recorded observation window, ending at or before
    the prediction origin. Point in time: the reader admits only records known
    at the origin; this method additionally drops stale or out-of-window ones.
    Coverage: the share of the window covered by admitted signal intervals.
    Conflict: admitted abnormal and within-band readings for one family are
    ``unknown`` (CONFLICTING_EVIDENCE), never a majority vote.
    """

    method_id = "forecast-root-cause-traceable-evidence"
    method_version = "stage-c-v1"
    parameters = {
        "store_age_ramp_days": 182,
        "dimension_reading": "recorded policy alert level at run time",
        "event_rule": "recorded execution/event interval overlaps the window",
    }
    parameter_sha256 = hashlib.sha256(_canonical(parameters).encode()).hexdigest()

    @classmethod
    def configuration(cls) -> RootCauseMethodConfiguration:
        return RootCauseMethodConfiguration(
            method_id=cls.method_id, method_version=cls.method_version,
            parameter_sha256=cls.parameter_sha256, feature_schema_version=EVIDENCE_SCHEMA,
            # No labelled root-cause dataset exists; the lineage says so.
            evaluation_dataset_id="unvalidated:no-labelled-root-cause-dataset",
        )

    def analyze(
        self, evidence: DiagnosticEvidenceEnvelope, configuration: RootCauseMethodConfiguration,
    ) -> RootCauseAssessment:
        if type(evidence) is not DiagnosticEvidenceEnvelope:
            raise DiagnosticEvidenceUnavailable("Root-cause method requires typed evidence")
        if configuration != self.configuration():
            raise DiagnosticEvidenceConflict("Root-cause method configuration is not this method version")
        evidence.__post_init__()
        judgements = tuple(self._judge(category, evidence) for category in CAUSE_CATEGORIES)
        return RootCauseAssessment(
            method_id=self.method_id, method_version=self.method_version,
            parameter_sha256=self.parameter_sha256, evidence_id=evidence.evidence_id,
            source_sha256=evidence.source_sha256,
            prediction_origin_time=evidence.prediction_origin_time,
            window_start=evidence.window_start, window_end=evidence.window_end,
            judgements=judgements, tenant_id=evidence.tenant_id, store_id=evidence.store_id,
            issue_id=evidence.issue_id, alert_id=evidence.alert_id,
            forecast_output_id=evidence.forecast_output_id,
        )

    def _judge(self, category: str, evidence: DiagnosticEvidenceEnvelope) -> CauseJudgement:
        signals = tuple(row for row in evidence.signals if row.family == category)
        if category in DIMENSION_FAMILIES.values():
            return self._dimension(category, signals, evidence)
        if category == "Store-age Ramp":
            return self._store_age(signals, evidence)
        if category in _FAMILY_SOURCES:
            return self._events(category, signals, evidence)
        return CauseJudgement(
            category, UNKNOWN, "NO_ADMITTED_SOURCE",
            f"No recorded {category} source owner is admitted; the family stays unknown.",
            (), (), (_COMMON_LIMITATION, f"No admitted {category} producer exists in this version."),
        )

    def _dimension(self, category, signals, evidence) -> CauseJudgement:
        start, end, origin = evidence.window_start, evidence.window_end, evidence.prediction_origin_time
        abnormal, normal, excluded = [], [], []
        for row in signals:
            if row.source_kind != DIMENSION_WINDOW_SOURCE:
                continue
            limit = row.attribute("max_staleness_days")
            stale = (not _in_window(row, start, end) or type(limit) is not int
                     or (origin.date() - row.observed_end.date()).days > limit)
            if row.reading == "unassessed":
                excluded.append(("excluded_unassessed", row))
            elif stale:
                excluded.append(("excluded_stale", row))
            else:
                (abnormal if row.reading == "abnormal" else normal).append(row)
        details = tuple(
            row for row in signals if row.source_kind == DIMENSION_EVENT_SOURCE
            and row.attribute("window_source_id") in {item.source_id for item in abnormal + normal}
        )
        refs = (tuple(CauseEvidenceReference.of("supporting", row) for row in abnormal)
                + tuple(CauseEvidenceReference.of("contradicting", row) for row in normal)
                + tuple(CauseEvidenceReference.of("source_event", row) for row in details)
                + tuple(CauseEvidenceReference.of(role, row) for role, row in excluded))
        limitations = (_COMMON_LIMITATION,
                       "Reading is the alert level the recorded policy saved at run time; "
                       "the policy is not re-evaluated.") + _simulated(abnormal + normal)
        admitted = abnormal + normal
        calc = (("coverage_ratio", _coverage(admitted, start, end) if admitted else 0.0),
                ("admitted_signal_count", len(admitted)), ("excluded_signal_count", len(excluded)))
        if admitted:
            latest = max(admitted, key=lambda row: (row.recorded_at, row.source_id))
            calc += tuple((key, latest.attribute(key)) for key in (
                "metric_value", "metric_numerator", "metric_denominator", "alert_level",
                "alert_reason_code", "formula",
            ))
        if abnormal and normal:
            return CauseJudgement(category, UNKNOWN, "CONFLICTING_EVIDENCE",
                                  f"{len(abnormal)} recorded {category} reading(s) breach the saved "
                                  f"policy and {len(normal)} are within band in the same window.",
                                  calc, refs, limitations)
        if abnormal:
            return CauseJudgement(category, SUPPORTED, "RECORDED_DIMENSION_ABNORMAL",
                                  f"Recorded {category} window breached its saved policy level "
                                  f"{dict(calc).get('alert_level')} during the diagnostic window.",
                                  calc, refs, limitations)
        if normal:
            return CauseJudgement(category, CONTRADICTED, "RECORDED_DIMENSION_WITHIN_BAND",
                                  f"Recorded {category} window stayed within its saved policy band "
                                  "during the diagnostic window.", calc, refs, limitations)
        reason = ("SIGNAL_UNASSESSED" if any(role == "excluded_unassessed" for role, _ in excluded)
                  else "SIGNAL_STALE" if excluded else "NO_RECORDED_SIGNAL")
        return CauseJudgement(category, UNKNOWN, reason,
                              f"No in-window, assessed, point-in-time {category} reading is recorded.",
                              calc, refs, limitations)

    def _store_age(self, signals, evidence) -> CauseJudgement:
        ramp = self.parameters["store_age_ramp_days"]
        limitations = (_COMMON_LIMITATION,
                       f"Ramp window of {ramp} days is a declared, unvalidated method parameter.")
        rows = [row for row in signals if isinstance(row.attribute("opened_on"), str)]
        if len(rows) != 1:
            return CauseJudgement("Store-age Ramp", UNKNOWN, "STORE_OPENING_DATE_UNRECORDED",
                                  "No point-in-time store opening date is recorded.",
                                  (("ramp_days", ramp),), (), limitations)
        row = rows[0]
        opened = datetime.fromisoformat(str(row.attribute("opened_on"))).date()
        age = (evidence.prediction_origin_time.date() - opened).days
        calc = (("opened_on", opened.isoformat()), ("store_age_days", age), ("ramp_days", ramp),
                ("formula", "prediction_origin_date - opened_on"))
        if age < ramp:
            return CauseJudgement("Store-age Ramp", SUPPORTED, "STORE_WITHIN_RAMP_WINDOW",
                                  f"Store was {age} days old at the origin, inside the {ramp}-day ramp window.",
                                  calc, (CauseEvidenceReference.of("supporting", row),), limitations)
        return CauseJudgement("Store-age Ramp", CONTRADICTED, "STORE_BEYOND_RAMP_WINDOW",
                              f"Store was {age} days old at the origin, beyond the {ramp}-day ramp window.",
                              calc, (CauseEvidenceReference.of("contradicting", row),), limitations)

    def _events(self, category, signals, evidence) -> CauseJudgement:
        start, end = evidence.window_start, evidence.window_end
        inside, outside, pending = [], [], []
        for row in signals:
            overlaps = _in_window(row, start, end)
            if row.reading == "unexecuted":
                if overlaps:
                    pending.append(row)
            else:
                (inside if overlaps else outside).append(row)
        refs = (tuple(CauseEvidenceReference.of("supporting", row) for row in inside)
                + tuple(CauseEvidenceReference.of("pending_execution", row) for row in pending)
                + tuple(CauseEvidenceReference.of("contradicting", row) for row in outside))
        limitations = (_COMMON_LIMITATION,
                       "Covers only events recorded in the intervention workflow for this store."
                       ) + _simulated(inside + outside)
        calc = (("in_window_event_count", len(inside)),
                ("overlap_minutes", round(sum(_overlap_seconds(
                    row.observed_start, row.observed_end, start, end) for row in inside) / 60.0, 2)),
                ("coverage_ratio", _coverage(inside, start, end) if inside else 0.0),
                ("unexecuted_in_window_count", len(pending)),
                ("out_of_window_event_count", len(outside)))
        if inside:
            first = min(inside, key=lambda row: (row.observed_start, row.source_id))
            return CauseJudgement(category, SUPPORTED, "RECORDED_EVENT_IN_WINDOW",
                                  f"{len(inside)} recorded {category} event(s) overlap the window, "
                                  f"first {first.source_id} from {first.observed_start.isoformat()} "
                                  f"to {first.observed_end.isoformat()}.", calc, refs, limitations)
        if pending:
            return CauseJudgement(category, UNKNOWN, "EXECUTION_UNRECORDED",
                                  f"A {category} action was planned in the window but no execution "
                                  "was recorded by the origin.", calc, refs, limitations)
        if outside:
            return CauseJudgement(category, CONTRADICTED, "RECORDED_EVENTS_OUTSIDE_WINDOW",
                                  f"Every recorded {category} event for this store falls outside "
                                  "the diagnostic window.", calc, refs, limitations)
        return CauseJudgement(category, UNKNOWN, "NO_RECORDED_EVENT",
                              f"No point-in-time {category} event is recorded for this store.",
                              calc, refs, limitations)


STAGE_C_METHOD = TraceableEvidenceRootCauseMethod()
