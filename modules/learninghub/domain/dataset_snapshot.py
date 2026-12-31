from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import isfinite
from typing import Any

_GEOGRAPHIC_LABEL_WINDOWS = {
    "candidate_site_view": ("candidate-site-view-v2", "realized_90d_net_revenue", 90),
    "heatzone_training_view": ("heatzone-training-view-v2", "realized_28d_cell_net_revenue", 28),
}
# The formal preparation (product_ops.modeling.release.prepare_model_rows) adds
# ``postgres:<relation>:sha256:<query_sha256>`` to every row. It identifies the
# query that read the view, not a source snapshot, so it never counts as lineage.
_QUERY_LINEAGE_MARKER = re.compile(r"postgres:[^:\s]+:sha256:[0-9a-fA-F]+")


@dataclass(frozen=True)
class DqTriageRecord:
    triage_id: str
    dataset_snapshot_id: str
    action: str
    actor: str
    rationale: str
    time: datetime = field(default_factory=lambda: datetime.now(UTC))
    audit_event_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {
            "triage_id": self.triage_id,
            "dataset_snapshot_id": self.dataset_snapshot_id,
            "action": self.action,
            "actor": self.actor,
            "rationale": self.rationale,
            "time": self.time.isoformat(),
        }
        if self.audit_event_id:
            data["audit_event_id"] = self.audit_event_id
        return data


class DatasetSnapshotError(ValueError):
    pass


class DatasetQualityAdmissionError(DatasetSnapshotError):
    def __init__(self, message: str, *, issues: tuple[QualityAdmissionIssue, ...] = ()) -> None:
        super().__init__(message)
        self.issues = issues


class PointInTimeViolation(DatasetSnapshotError):
    pass


@dataclass(frozen=True)
class QualityAdmissionIssue:
    entity_id: str
    missing_fields: tuple[str, ...]
    row_index: int | None = None
    view_name: str | None = None

    @property
    def message(self) -> str:
        fields = ", ".join(self.missing_fields)
        return f"record '{self.entity_id}' missing quality fields: {fields}"


@dataclass(frozen=True)
class PointInTimeIssue:
    check_name: str
    message: str
    row_index: int | None = None
    field_name: str | None = None


@dataclass(frozen=True)
class ModelReadyRecord:
    view_name: str
    view_version: str
    entity_id: str
    feature_snapshot_time: datetime
    prediction_origin_time: datetime
    source_snapshot_ids: tuple[str, ...] = ()
    data_quality_score: float | None = None
    confidence: float | None = None
    is_training_eligible: bool = True
    is_scoring_eligible: bool = True
    exclusion_reason: str = ""
    features: Mapping[str, Any] = field(default_factory=dict)
    labels: Mapping[str, Any] = field(default_factory=dict)
    label_maturity_time: datetime | None = None
    training_as_of_time: datetime | None = None


@dataclass(frozen=True)
class DatasetSnapshot:
    dataset_snapshot_id: str
    view_versions: Mapping[str, str]
    entity_count: int
    feature_snapshot_time: datetime
    prediction_origin_time: datetime
    time_range: tuple[datetime, datetime]
    source_snapshot_ids: tuple[str, ...]
    records: tuple[ModelReadyRecord, ...]
    feature_set_id: str | None = None
    label_set_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def training_record_count(self) -> int:
        return sum(record.is_training_eligible for record in self.records)

    @property
    def scoring_record_count(self) -> int:
        return sum(record.is_scoring_eligible for record in self.records)


def _parse_datetime(value: Any, *, field_name: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif value not in (None, ""):
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    else:
        raise DatasetSnapshotError(f"{field_name} is required")
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _parse_float_or_none(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return float(value)


def _source_snapshot_ids(value: Any) -> tuple[str, ...]:
    """Read raw lineage identifiers without manufacturing identity from bad types.

    The raw types only exist here: stringifying first turned ``[[]]`` into the
    identifier ``"[]"`` and ``[False]`` into ``"False"``, which no later
    admission check could tell apart from an actual source snapshot.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    if not isinstance(value, (list, tuple, set, frozenset)) or any(
        item is not None and not isinstance(item, str) for item in value
    ):
        raise DatasetSnapshotError(
            "source_snapshot_ids must be a string or a flat collection of string identifiers"
        )
    return tuple(item for item in value if item)


def model_ready_record_from_mapping(row: Mapping[str, Any]) -> ModelReadyRecord:
    source_snapshot_ids = _source_snapshot_ids(row.get("source_snapshot_ids"))
    known_fields = {
        "view_name",
        "view_version",
        "entity_id",
        "feature_snapshot_time",
        "prediction_origin_time",
        "source_snapshot_ids",
        "data_quality_score",
        "confidence",
        "is_training_eligible",
        "is_scoring_eligible",
        "exclusion_reason",
        "features",
        "labels",
        "label_maturity_time",
        "training_as_of_time",
    }
    features = dict(row.get("features") or {})
    for key, value in row.items():
        if key not in known_fields:
            features[key] = value
    label_maturity_time = row.get("label_maturity_time")
    training_as_of_time = row.get("training_as_of_time")
    return ModelReadyRecord(
        view_name=str(row["view_name"]),
        view_version=str(row["view_version"]),
        entity_id=str(row["entity_id"]),
        feature_snapshot_time=_parse_datetime(
            row["feature_snapshot_time"], field_name="feature_snapshot_time"
        ),
        prediction_origin_time=_parse_datetime(
            row["prediction_origin_time"], field_name="prediction_origin_time"
        ),
        source_snapshot_ids=source_snapshot_ids,
        data_quality_score=_parse_float_or_none(row.get("data_quality_score")),
        confidence=_parse_float_or_none(row.get("confidence")),
        is_training_eligible=bool(row.get("is_training_eligible", True)),
        is_scoring_eligible=bool(row.get("is_scoring_eligible", True)),
        exclusion_reason=str(row.get("exclusion_reason") or ""),
        features=features,
        labels=dict(row.get("labels") or {}),
        label_maturity_time=(
            _parse_datetime(label_maturity_time, field_name="label_maturity_time")
            if label_maturity_time not in (None, "")
            else None
        ),
        training_as_of_time=(
            _parse_datetime(training_as_of_time, field_name="training_as_of_time")
            if training_as_of_time not in (None, "")
            else None
        ),
    )


def validate_quality_admission(
    records: Iterable[ModelReadyRecord | Mapping[str, Any]],
) -> tuple[QualityAdmissionIssue, ...]:
    issues: list[QualityAdmissionIssue] = []
    checked_records = tuple(
        row if isinstance(row, ModelReadyRecord) else model_ready_record_from_mapping(row)
        for row in records
    )
    for row_index, record in enumerate(checked_records):
        missing: list[str] = []
        if record.data_quality_score is None:
            missing.append("data_quality_score")
        if record.confidence is None:
            missing.append("confidence")
        if missing:
            issues.append(
                QualityAdmissionIssue(
                    entity_id=record.entity_id,
                    missing_fields=tuple(missing),
                    row_index=row_index,
                    view_name=record.view_name,
                )
            )
    return tuple(issues)


def validate_point_in_time(
    records: Iterable[ModelReadyRecord | Mapping[str, Any]],
) -> tuple[PointInTimeIssue, ...]:
    issues: list[PointInTimeIssue] = []
    checked_records = tuple(
        row if isinstance(row, ModelReadyRecord) else model_ready_record_from_mapping(row)
        for row in records
    )
    for row_index, record in enumerate(checked_records):
        if record.feature_snapshot_time > record.prediction_origin_time:
            issues.append(
                PointInTimeIssue(
                    "feature_snapshot_after_prediction_origin",
                    "feature_snapshot_time must not be after prediction_origin_time",
                    row_index,
                    "feature_snapshot_time",
                )
            )
        geographic_contract = _GEOGRAPHIC_LABEL_WINDOWS.get(
            record.view_name.removeprefix("model_ready.")
        )
        geographic_label = geographic_contract is not None and bool(
            record.labels or record.label_maturity_time
            or (record.view_version == geographic_contract[0] and record.is_training_eligible)
        )
        if geographic_label or (
            record.label_maturity_time and record.label_maturity_time > record.feature_snapshot_time
        ):
            issues.extend(_future_label_maturity_issues(record, row_index))
        for field_name in ("event_time", "observation_time", "available_from"):
            value = record.features.get(field_name)
            if value in (None, ""):
                continue
            timestamp = _parse_datetime(value, field_name=field_name)
            upper_bound = (
                record.prediction_origin_time
                if field_name == "event_time"
                else record.feature_snapshot_time
            )
            if timestamp > upper_bound:
                issues.append(
                    PointInTimeIssue(
                        f"{field_name}_after_allowed_time",
                        f"{field_name} violates point-in-time boundary",
                        row_index,
                        field_name,
                    )
                )
        available_to = record.features.get("available_to")
        if available_to not in (None, ""):
            timestamp = _parse_datetime(available_to, field_name="available_to")
            if timestamp <= record.feature_snapshot_time:
                issues.append(
                    PointInTimeIssue(
                        "available_to_before_snapshot",
                        "available_to must be after feature_snapshot_time",
                        row_index,
                        "available_to",
                    )
                )
    return tuple(issues)


def _future_label_maturity_issues(
    record: ModelReadyRecord, row_index: int
) -> tuple[PointInTimeIssue, ...]:
    """Gate labels that mature after the feature snapshot behind leakage evidence.

    Forecast horizon labels are only observable after the prediction origin, so
    maturity after the feature snapshot is legitimate — but only when the row
    proves no leakage: a declared ``horizon_weeks`` observation window that
    bounds the maturity time, and a ``training_as_of_time`` cutoff showing the
    label had matured before it entered training. Rows without both pieces of
    evidence keep the strict point-in-time rejection. Geographic v2 contracts
    instead require the full 90/28-day window and permit actual late settlement
    up to the training cutoff; view, version and label must match exactly,
    features must strictly precede the origin and source lineage is mandatory.
    """
    # Geographic v2 labels observe a complete post-origin window, unlike
    # Forecast's bounded horizon maturity. Late settlement is valid evidence:
    # never clamp it back to the window end or to the feature snapshot.
    contract = _GEOGRAPHIC_LABEL_WINDOWS.get(record.view_name.removeprefix("model_ready."))
    if contract is not None:
        version, label, days = contract
        issues: list[PointInTimeIssue] = []
        # Same causal order and lineage rule as the formal training preparation
        # (product_ops.modeling.release): features strictly precede the origin
        # and every row names its actual source snapshots.
        if record.feature_snapshot_time >= record.prediction_origin_time:
            issues.append(PointInTimeIssue(
                "feature_snapshot_not_before_prediction_origin",
                "geographic training requires feature_snapshot_time before prediction_origin_time",
                row_index,
                "feature_snapshot_time",
            ))
        source_ids = tuple(source_id.strip() for source_id in record.source_snapshot_ids)
        if not source_ids or not all(source_ids) or all(
            _QUERY_LINEAGE_MARKER.fullmatch(source_id) for source_id in source_ids
        ):
            issues.append(PointInTimeIssue(
                "geographic_source_lineage_missing",
                "geographic training requires actual source_snapshot_ids lineage "
                "beyond the model-ready query marker",
                row_index,
                "source_snapshot_ids",
            ))
        if record.view_version != version or set(record.labels) != {label}:
            issues.append(PointInTimeIssue(
                "label_window_contract_mismatch",
                "future geographic label requires the declared v2 view and matching label",
                row_index,
                "labels",
            ))
        label_value = record.labels.get(label)
        try:
            finite_label = not isinstance(label_value, bool) and isfinite(float(label_value))
        except (TypeError, ValueError, OverflowError):
            finite_label = False
        if not finite_label:
            issues.append(PointInTimeIssue(
                "label_value_missing_or_nonfinite",
                f"geographic training requires a finite numeric label: {label}",
                row_index,
                "labels",
            ))
        window_end = record.prediction_origin_time + timedelta(days=days)
        if record.label_maturity_time is None or record.label_maturity_time < window_end:
            issues.append(PointInTimeIssue(
                "label_maturity_before_complete_window",
                f"label_maturity_time must cover the complete {days}-day observation window",
                row_index,
                "label_maturity_time",
            ))
        if record.training_as_of_time is None:
            issues.append(PointInTimeIssue(
                "label_missing_training_cutoff_evidence",
                "future-maturing label requires training_as_of_time cutoff evidence",
                row_index,
                "training_as_of_time",
            ))
        else:
            if record.prediction_origin_time > record.training_as_of_time:
                issues.append(PointInTimeIssue(
                    "prediction_origin_after_training_cutoff",
                    "prediction_origin_time must not be after training_as_of_time",
                    row_index,
                    "prediction_origin_time",
                ))
            if record.label_maturity_time and record.label_maturity_time > record.training_as_of_time:
                issues.append(PointInTimeIssue(
                    "label_not_mature_at_training_cutoff",
                    "label_maturity_time must not be after training_as_of_time",
                    row_index,
                    "label_maturity_time",
                ))
        return tuple(issues)

    horizon_raw = record.features.get("horizon_weeks")
    try:
        horizon_weeks = float(horizon_raw) if horizon_raw not in (None, "") else None
    except (TypeError, ValueError):
        horizon_weeks = None
    if (
        record.view_name.removeprefix("model_ready.") != "forecast_training_view"
        or horizon_weeks is None or horizon_weeks <= 0
    ):
        return (
            PointInTimeIssue(
                "label_not_mature",
                "label_maturity_time must not be after feature_snapshot_time",
                row_index,
                "label_maturity_time",
            ),
        )

    issues: list[PointInTimeIssue] = []
    horizon_end = record.prediction_origin_time + timedelta(weeks=horizon_weeks)
    if record.label_maturity_time and record.label_maturity_time > horizon_end:
        issues.append(
            PointInTimeIssue(
                "label_maturity_outside_horizon",
                "label_maturity_time must stay within the declared horizon observation window",
                row_index,
                "label_maturity_time",
            )
        )
    if record.training_as_of_time is None:
        issues.append(
            PointInTimeIssue(
                "label_missing_training_cutoff_evidence",
                "future-maturing label requires training_as_of_time cutoff evidence",
                row_index,
                "training_as_of_time",
            )
        )
    elif record.label_maturity_time and record.label_maturity_time > record.training_as_of_time:
        issues.append(
            PointInTimeIssue(
                "label_not_mature_at_training_cutoff",
                "label_maturity_time must not be after training_as_of_time",
                row_index,
                "label_maturity_time",
            )
        )
    return tuple(issues)


def build_dataset_snapshot(
    rows: Iterable[ModelReadyRecord | Mapping[str, Any]],
    *,
    dataset_snapshot_id: str | None = None,
    require_training_eligible: bool = False,
    feature_set_id: str | None = None,
    label_set_id: str | None = None,
) -> DatasetSnapshot:
    records = tuple(
        row if isinstance(row, ModelReadyRecord) else model_ready_record_from_mapping(row)
        for row in rows
    )
    if not records:
        raise DatasetSnapshotError("dataset snapshot requires at least one record")

    quality_issues = validate_quality_admission(records)
    if quality_issues:
        detail = "; ".join(issue.message for issue in quality_issues)
        raise DatasetQualityAdmissionError(
            f"dataset snapshot admission rejected: {detail}", issues=quality_issues
        )

    issues = validate_point_in_time(records)
    if issues:
        detail = "; ".join(issue.message for issue in issues)
        raise PointInTimeViolation(detail)

    if require_training_eligible and not any(record.is_training_eligible for record in records):
        raise DatasetSnapshotError("dataset snapshot has no training-eligible records")

    view_versions = {record.view_name: record.view_version for record in records}
    source_snapshot_ids = tuple(
        sorted({snapshot_id for record in records for snapshot_id in record.source_snapshot_ids})
    )
    feature_times = tuple(record.feature_snapshot_time for record in records)
    origin_times = tuple(record.prediction_origin_time for record in records)
    snapshot_id = dataset_snapshot_id or _stable_snapshot_id(records)

    return DatasetSnapshot(
        dataset_snapshot_id=snapshot_id,
        view_versions=view_versions,
        entity_count=len({record.entity_id for record in records}),
        feature_snapshot_time=max(feature_times),
        prediction_origin_time=max(origin_times),
        time_range=(min(feature_times), max(origin_times)),
        source_snapshot_ids=source_snapshot_ids,
        records=records,
        feature_set_id=feature_set_id,
        label_set_id=label_set_id,
    )


def _stable_snapshot_id(records: Sequence[ModelReadyRecord]) -> str:
    digest = sha256()
    for record in sorted(records, key=lambda item: (item.view_name, item.entity_id)):
        digest.update(record.view_name.encode())
        digest.update(record.view_version.encode())
        digest.update(record.entity_id.encode())
        digest.update(record.feature_snapshot_time.isoformat().encode())
        digest.update(record.prediction_origin_time.isoformat().encode())
        for snapshot_id in sorted(record.source_snapshot_ids):
            digest.update(snapshot_id.encode())
    return f"ds_{digest.hexdigest()[:16]}"


__all__ = [
    "DatasetQualityAdmissionError",
    "DatasetSnapshot",
    "DatasetSnapshotError",
    "DqTriageRecord",
    "ModelReadyRecord",
    "PointInTimeIssue",
    "PointInTimeViolation",
    "QualityAdmissionIssue",
    "build_dataset_snapshot",
    "model_ready_record_from_mapping",
    "validate_point_in_time",
    "validate_quality_admission",
]
