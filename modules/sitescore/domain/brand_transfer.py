"""Brand-transfer observation contract, freshness/quality gates, and evaluation.

Implements Phase B (ODP-BRAND-TRANSFER-IMPLEMENTATION-001) on top of the
Phase A contract (ODP-BRAND-TRANSFER-CONTRACT-PREP-001) and brand classification
preservation (ODP-BRAND-CLASSIFICATION-SYNC-PRESERVATION-001).

The same domain contract, validation, freshness gate, sample-size gate, and
aggregation pipeline handles both ``data_origin="simulated"`` inputs (used per
the 2026-12-01 owner decision while real H03 data is unavailable) and future
``data_origin="measured"`` real feeds without code changes.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

BRAND_TRANSFER_CONTRACT_VERSION = "1.0.0"
# Explicit compatibility rule: only schema versions whose semantics this parser
# implements are accepted. An unknown version is rejected rather than silently
# interpreted with v1 semantics.
SUPPORTED_BRAND_TRANSFER_CONTRACT_VERSIONS: frozenset[str] = frozenset(
    {BRAND_TRANSFER_CONTRACT_VERSION}
)

DEFAULT_MIN_SAMPLE_SIZE = 30
DEFAULT_STALENESS_THRESHOLD_DAYS = 90
DEFAULT_MIN_OBSERVATION_WINDOW_DAYS = 7
DEFAULT_MAX_OBSERVATION_WINDOW_DAYS = 365
DEFAULT_DENOMINATOR_DEFINITION = "active_source_brand_customers"

SIMULATED_VALIDATION_NOTICE = (
    "VALIDATED_ON_SIMULATED_DATA_ONLY: brand transfer inputs are simulated per "
    "2026-12-01 owner decision; not real-data or live validation."
)

VALID_BRAND_TYPES: frozenset[str] = frozenset(
    {"owned", "franchise", "competitor", "external"}
)
VALID_GRANULARITIES: frozenset[str] = frozenset(
    {"daily", "weekly", "monthly", "quarterly"}
)
VALID_LOCATION_TYPES: frozenset[str] = frozenset(
    {"urban", "suburban", "rural", "mixed"}
)
VALID_STORE_AGE_BUCKETS: frozenset[str] = frozenset(
    {"0_6m", "6_12m", "12m_plus"}
)
VALID_MEASUREMENT_METHODS: frozenset[str] = frozenset(
    {
        "receipt_panel",
        "loyalty_crossover",
        "pos_transaction_matching",
        "survey_panel",
        "model_estimate",
        "unknown",
    }
)
METHOD_RELIABILITY_WEIGHTS: Mapping[str, float] = {
    "loyalty_crossover": 0.90,
    "pos_transaction_matching": 0.88,
    "receipt_panel": 0.85,
    "survey_panel": 0.70,
    "model_estimate": 0.60,
    "unknown": 0.35,
}


class BrandTransferState(StrEnum):
    """Explicit disambiguation of measured and data-absence states."""

    VALID = "valid"
    OBSERVED_ZERO = "observed_zero"
    MISSING = "missing"
    STALE = "stale"
    INSUFFICIENT_SAMPLE = "insufficient_sample"
    INVALID_CLASSIFICATION = "invalid_classification"
    INVALID_DENOMINATOR = "invalid_denominator"


class BrandTransferDataOrigin(StrEnum):
    """Provenance flag separating real measured feeds from simulated inputs."""

    MEASURED = "measured"
    SIMULATED = "simulated"


@dataclass(frozen=True)
class BrandTransferPolicy:
    """Governance and statistical thresholds for brand-transfer eligibility."""

    allowed_source_brand_types: frozenset[str] = frozenset(
        {"competitor", "external", "franchise", "owned"}
    )
    allowed_target_brand_types: frozenset[str] = frozenset({"owned", "franchise"})
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE
    staleness_threshold_days: int = DEFAULT_STALENESS_THRESHOLD_DAYS
    min_observation_window_days: int = DEFAULT_MIN_OBSERVATION_WINDOW_DAYS
    max_observation_window_days: int = DEFAULT_MAX_OBSERVATION_WINDOW_DAYS
    denominator_definition: str = DEFAULT_DENOMINATOR_DEFINITION

    def __post_init__(self) -> None:
        if self.min_sample_size < 1:
            raise ValueError("min_sample_size must be >= 1")
        if self.staleness_threshold_days < 1:
            raise ValueError("staleness_threshold_days must be >= 1")
        if self.min_observation_window_days < 1:
            raise ValueError("min_observation_window_days must be >= 1")
        if self.max_observation_window_days < self.min_observation_window_days:
            raise ValueError("max_observation_window_days must be >= min_observation_window_days")
        if not self.allowed_source_brand_types.issubset(VALID_BRAND_TYPES):
            raise ValueError("allowed_source_brand_types contains unsupported brand type")
        if not self.allowed_target_brand_types.issubset(VALID_BRAND_TYPES):
            raise ValueError("allowed_target_brand_types contains unsupported brand type")
        if not isinstance(self.denominator_definition, str) or not self.denominator_definition.strip():
            raise ValueError("denominator_definition must be a non-empty string")


def is_compatible_denominator_definition(
    denominator_definition: str,
    *,
    policy: BrandTransferPolicy | None = None,
) -> bool:
    """Return True iff an observation denominator matches the active policy."""
    if not isinstance(denominator_definition, str) or not denominator_definition.strip():
        return False
    active_policy = policy or BrandTransferPolicy()
    return (
        denominator_definition.strip().lower()
        == active_policy.denominator_definition.strip().lower()
    )


@dataclass(frozen=True)
class BrandTransferObservation:
    """One tenant-scoped cross-brand transfer observation record."""

    observation_id: str
    tenant_id: str
    source_brand_id: str
    target_brand_id: str
    source_brand_type: str
    target_brand_type: str
    observation_window_start: date
    observation_window_end: date
    geo_cell_id: str
    measurement_method: str
    source_reference: str
    source_custodian: str
    ingested_at: datetime
    contract_version: str = BRAND_TRANSFER_CONTRACT_VERSION
    granularity: str = "monthly"
    location_type: str = "urban"
    region_code: str | None = None
    store_id: str | None = None
    store_format_code: str | None = None
    store_age_bucket: str | None = None
    transfer_ratio: float | None = None
    transfer_volume: int | None = None
    denominator_count: int | None = None
    denominator_definition: str = DEFAULT_DENOMINATOR_DEFINITION
    sample_size: int | None = None
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE
    confidence: float | None = None
    data_quality_score: float | None = None
    staleness_threshold_days: int = DEFAULT_STALENESS_THRESHOLD_DAYS
    source_sha: str | None = None
    pipeline_run_id: str | None = None
    data_origin: str = BrandTransferDataOrigin.MEASURED.value

    def __post_init__(self) -> None:
        for field_name in (
            "observation_id",
            "contract_version",
            "tenant_id",
            "source_brand_id",
            "target_brand_id",
            "geo_cell_id",
            "source_reference",
            "source_custodian",
            "denominator_definition",
        ):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        if self.contract_version not in SUPPORTED_BRAND_TRANSFER_CONTRACT_VERSIONS:
            raise ValueError(
                f"unsupported contract_version: {self.contract_version!r} "
                f"(supported: {sorted(SUPPORTED_BRAND_TRANSFER_CONTRACT_VERSIONS)})"
            )
        if self.source_brand_id == self.target_brand_id:
            raise ValueError("source_brand_id must differ from target_brand_id")
        if self.source_brand_type not in VALID_BRAND_TYPES:
            raise ValueError(f"unsupported source_brand_type: {self.source_brand_type!r}")
        if self.target_brand_type not in VALID_BRAND_TYPES:
            raise ValueError(f"unsupported target_brand_type: {self.target_brand_type!r}")
        if not isinstance(self.observation_window_start, date) or not isinstance(
            self.observation_window_end, date
        ):
            raise ValueError("observation window bounds must be date instances")
        if self.observation_window_end < self.observation_window_start:
            raise ValueError("observation_window_end must be >= observation_window_start")
        if self.granularity not in VALID_GRANULARITIES:
            raise ValueError(f"unsupported granularity: {self.granularity!r}")
        if self.location_type not in VALID_LOCATION_TYPES:
            raise ValueError(f"unsupported location_type: {self.location_type!r}")
        if self.store_age_bucket is not None and self.store_age_bucket not in VALID_STORE_AGE_BUCKETS:
            raise ValueError(f"unsupported store_age_bucket: {self.store_age_bucket!r}")
        if self.measurement_method not in VALID_MEASUREMENT_METHODS:
            raise ValueError(f"unsupported measurement_method: {self.measurement_method!r}")
        if self.data_origin not in {item.value for item in BrandTransferDataOrigin}:
            raise ValueError(f"unsupported data_origin: {self.data_origin!r}")
        if not isinstance(self.ingested_at, datetime) or self.ingested_at.tzinfo is None:
            raise ValueError("ingested_at must be a timezone-aware datetime")

        _validate_optional_unit_float("transfer_ratio", self.transfer_ratio)
        _validate_optional_unit_float("confidence", self.confidence)
        _validate_optional_unit_float("data_quality_score", self.data_quality_score)
        _validate_optional_nonneg_int("transfer_volume", self.transfer_volume)
        _validate_optional_nonneg_int("denominator_count", self.denominator_count)
        _validate_optional_nonneg_int("sample_size", self.sample_size)
        if type(self.min_sample_size) is not int or self.min_sample_size < 1:
            raise ValueError("min_sample_size must be an integer >= 1")
        if type(self.staleness_threshold_days) is not int or self.staleness_threshold_days < 1:
            raise ValueError("staleness_threshold_days must be an integer >= 1")
        if self.denominator_count == 0 and (
            self.transfer_ratio is not None or self.transfer_volume is not None
        ):
            # A measured fraction over an empty population is undefined; an
            # explicit zero denominator is neither a usable measurement nor
            # missing denominator metadata.
            raise ValueError(
                "denominator_count = 0 cannot carry transfer_ratio or transfer_volume"
            )
        if (
            self.transfer_volume is not None
            and self.denominator_count is not None
            and self.transfer_volume > self.denominator_count
        ):
            raise ValueError("transfer_volume cannot exceed denominator_count")
        if (
            self.transfer_volume is not None
            and self.denominator_count is not None
            and self.denominator_count > 0
            and self.transfer_ratio is not None
        ):
            expected_ratio = self.transfer_volume / self.denominator_count
            if abs(self.transfer_ratio - expected_ratio) > 1e-4:
                raise ValueError(
                    "transfer_ratio is inconsistent with transfer_volume / denominator_count"
                )

    @property
    def observation_window_days(self) -> int:
        return (self.observation_window_end - self.observation_window_start).days + 1

    @property
    def snapshot_id(self) -> str:
        return f"brand-transfer:{self.observation_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "observation_id": self.observation_id,
            "tenant_id": self.tenant_id,
            "source_brand_id": self.source_brand_id,
            "target_brand_id": self.target_brand_id,
            "source_brand_type": self.source_brand_type,
            "target_brand_type": self.target_brand_type,
            "observation_period": {
                "start": self.observation_window_start.isoformat(),
                "end": self.observation_window_end.isoformat(),
                "granularity": self.granularity,
            },
            "geography": {
                "geo_cell_id": self.geo_cell_id,
                "location_type": self.location_type,
                "region_code": self.region_code,
            },
            "store_context": {
                "store_id": self.store_id,
                "store_format_code": self.store_format_code,
                "store_age_bucket": self.store_age_bucket,
            },
            "transfer_metrics": {
                "transfer_ratio": self.transfer_ratio,
                "transfer_volume": self.transfer_volume,
                "denominator_count": self.denominator_count,
                "denominator_definition": self.denominator_definition,
                "sample_size": self.sample_size,
                "min_sample_size": self.min_sample_size,
                "confidence": self.confidence,
                "measurement_method": self.measurement_method,
            },
            "data_quality": {
                "data_quality_score": self.data_quality_score,
                "staleness_threshold_days": self.staleness_threshold_days,
            },
            "lineage": {
                "source_reference": self.source_reference,
                "source_custodian": self.source_custodian,
                "source_sha": self.source_sha,
                "ingested_at": self.ingested_at.astimezone(UTC).isoformat(),
                "pipeline_run_id": self.pipeline_run_id,
                "data_origin": self.data_origin,
            },
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> BrandTransferObservation:
        """Parse either nested contract shape or flat DB/feed mapping."""
        period = data.get("observation_period")
        period_map = period if isinstance(period, Mapping) else {}
        geo = data.get("geography")
        geo_map = geo if isinstance(geo, Mapping) else {}
        store_ctx = data.get("store_context")
        store_map = store_ctx if isinstance(store_ctx, Mapping) else {}
        metrics = data.get("transfer_metrics")
        metrics_map = metrics if isinstance(metrics, Mapping) else {}
        quality = data.get("data_quality")
        quality_map = quality if isinstance(quality, Mapping) else {}
        lineage = data.get("lineage")
        lineage_map = lineage if isinstance(lineage, Mapping) else {}

        window_start = _parse_date(
            data.get("observation_window_start", period_map.get("start"))
        )
        window_end = _parse_date(
            data.get("observation_window_end", period_map.get("end"))
        )
        ingested_at = _parse_utc_datetime(
            data.get("ingested_at", lineage_map.get("ingested_at"))
        )

        raw_volume = _optional_int(
            data.get("transfer_volume", metrics_map.get("transfer_volume"))
        )
        raw_denom = _optional_int(
            data.get("denominator_count", metrics_map.get("denominator_count"))
        )
        raw_ratio = _optional_float(
            data.get("transfer_ratio", metrics_map.get("transfer_ratio"))
        )
        if raw_ratio is None and raw_volume is not None and raw_denom is not None and raw_denom > 0:
            raw_ratio = round(raw_volume / raw_denom, 6)

        # An unknown sample size stays unknown: the population denominator is
        # not a sample count, so it must never be substituted here.
        raw_sample = _optional_int(
            data.get("sample_size", metrics_map.get("sample_size"))
        )

        raw_version = data.get("contract_version")
        if not isinstance(raw_version, str) or not raw_version.strip():
            raise ValueError("contract_version is required")

        return cls(
            contract_version=raw_version.strip(),
            observation_id=str(data["observation_id"]),
            tenant_id=str(data["tenant_id"]),
            source_brand_id=str(data["source_brand_id"]),
            target_brand_id=str(data["target_brand_id"]),
            source_brand_type=str(data["source_brand_type"]),
            target_brand_type=str(data["target_brand_type"]),
            observation_window_start=window_start,
            observation_window_end=window_end,
            granularity=str(
                data.get("granularity") or period_map.get("granularity") or "monthly"
            ),
            geo_cell_id=str(
                data.get("geo_cell_id") or geo_map.get("geo_cell_id") or ""
            ),
            location_type=str(
                data.get("location_type") or geo_map.get("location_type") or "urban"
            ),
            region_code=_optional_str(
                data.get("region_code", geo_map.get("region_code"))
            ),
            store_id=_optional_str(data.get("store_id", store_map.get("store_id"))),
            store_format_code=_optional_str(
                data.get("store_format_code", store_map.get("store_format_code"))
            ),
            store_age_bucket=_optional_str(
                data.get("store_age_bucket", store_map.get("store_age_bucket"))
            ),
            transfer_ratio=raw_ratio,
            transfer_volume=raw_volume,
            denominator_count=raw_denom,
            denominator_definition=str(
                data.get("denominator_definition")
                or metrics_map.get("denominator_definition")
                or DEFAULT_DENOMINATOR_DEFINITION
            ),
            sample_size=raw_sample,
            min_sample_size=int(
                data.get("min_sample_size")
                if data.get("min_sample_size") is not None
                else metrics_map.get("min_sample_size", DEFAULT_MIN_SAMPLE_SIZE)
            ),
            confidence=_optional_float(
                data.get("confidence", metrics_map.get("confidence"))
            ),
            measurement_method=str(
                data.get("measurement_method")
                or metrics_map.get("measurement_method")
                or ""
            ),
            data_quality_score=_optional_float(
                data.get("data_quality_score", quality_map.get("data_quality_score"))
            ),
            staleness_threshold_days=int(
                data.get("staleness_threshold_days")
                if data.get("staleness_threshold_days") is not None
                else quality_map.get(
                    "staleness_threshold_days", DEFAULT_STALENESS_THRESHOLD_DAYS
                )
            ),
            source_reference=str(
                data.get("source_reference") or lineage_map.get("source_reference") or ""
            ),
            source_custodian=str(
                data.get("source_custodian") or lineage_map.get("source_custodian") or ""
            ),
            source_sha=_optional_str(
                data.get("source_sha", lineage_map.get("source_sha"))
            ),
            ingested_at=ingested_at,
            pipeline_run_id=_optional_str(
                data.get("pipeline_run_id", lineage_map.get("pipeline_run_id"))
            ),
            data_origin=str(
                data.get("data_origin")
                or lineage_map.get("data_origin")
                or BrandTransferDataOrigin.MEASURED.value
            ),
        )


@dataclass(frozen=True)
class BrandTransferEvaluation:
    """Evaluated, fail-closed brand-transfer signal ready for SiteScore."""

    state: BrandTransferState
    is_scoring_eligible: bool
    is_training_eligible: bool
    transfer_ratio: float | None
    confidence: float | None
    data_quality_score: float | None
    freshness_days: int | None
    staleness_threshold_days: int
    sample_size: int | None
    min_sample_size: int
    exclusion_reason: str = ""
    observation_ids: tuple[str, ...] = ()
    source_references: tuple[str, ...] = ()
    source_snapshot_ids: tuple[str, ...] = ()
    data_origin: str | None = None
    simulated_notice: str | None = None
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "is_scoring_eligible": self.is_scoring_eligible,
            "is_training_eligible": self.is_training_eligible,
            "transfer_ratio": self.transfer_ratio,
            "confidence": self.confidence,
            "data_quality_score": self.data_quality_score,
            "freshness_days": self.freshness_days,
            "staleness_threshold_days": self.staleness_threshold_days,
            "sample_size": self.sample_size,
            "min_sample_size": self.min_sample_size,
            "exclusion_reason": self.exclusion_reason,
            "observation_ids": list(self.observation_ids),
            "source_references": list(self.source_references),
            "source_snapshot_ids": list(self.source_snapshot_ids),
            "data_origin": self.data_origin,
            "simulated_notice": self.simulated_notice,
            "evaluated_at": self.evaluated_at.astimezone(UTC).isoformat(),
        }


@runtime_checkable
class BrandTransferObservationRepository(Protocol):
    """Port for persisting and querying tenant-scoped brand transfer observations."""

    def save_observation(
        self, observation: BrandTransferObservation
    ) -> BrandTransferObservation: ...

    def get_observation(
        self, observation_id: str, *, tenant_id: str | None = None
    ) -> BrandTransferObservation | None: ...

    def list_observations(
        self,
        *,
        tenant_id: str,
        geo_cell_id: str | None = None,
        target_brand_id: str | None = None,
        source_brand_id: str | None = None,
    ) -> list[BrandTransferObservation]: ...

    def delete_observation(self, observation_id: str, *, tenant_id: str) -> bool: ...


def compute_transfer_confidence(
    sample_size: int | None,
    transfer_ratio: float | None,
    *,
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE,
) -> float | None:
    """Compute sample-derived precision confidence via 95% Wilson half-width.

    Returns ``None`` whenever ``sample_size`` or ``transfer_ratio`` is missing
    or below ``min_sample_size``. Never returns hardcoded ``1.0``.
    """
    if (
        sample_size is None
        or transfer_ratio is None
        or type(sample_size) is not int
        or sample_size < max(1, min_sample_size)
        or not isinstance(transfer_ratio, (int, float))
        or isinstance(transfer_ratio, bool)
        or not math.isfinite(transfer_ratio)
        or transfer_ratio < 0.0
        or transfer_ratio > 1.0
    ):
        return None
    z = 1.96
    n = float(sample_size)
    p = float(transfer_ratio)
    denom = 1.0 + (z * z) / n
    half_width = (z / denom) * math.sqrt((p * (1.0 - p)) / n + (z * z) / (4.0 * n * n))
    raw = 1.0 - min(0.95, 2.0 * half_width)
    return round(max(0.05, min(0.98, raw)), 4)


def compute_data_quality_score(
    sample_size: int | None,
    freshness_days: int | None,
    staleness_threshold_days: int,
    measurement_method: str,
    *,
    min_sample_size: int = DEFAULT_MIN_SAMPLE_SIZE,
) -> float | None:
    """Compute composite data quality from sample coverage, recency, and method.

    Returns ``None`` if sample size or freshness cannot be computed, and caps
    strictly below ``1.0`` (max ``0.95``) so absence of perfect certainty is
    never masked by a default ``1.0``.
    """
    if (
        sample_size is None
        or freshness_days is None
        or type(sample_size) is not int
        or type(freshness_days) is not int
        or sample_size < 0
        or freshness_days < 0
        or staleness_threshold_days < 1
    ):
        return None
    sample_component = min(1.0, sample_size / float(max(1, min_sample_size * 4)))
    recency_component = max(0.0, 1.0 - (freshness_days / float(staleness_threshold_days)))
    method_component = METHOD_RELIABILITY_WEIGHTS.get(measurement_method, 0.35)
    composite = 0.40 * sample_component + 0.35 * recency_component + 0.25 * method_component
    return round(max(0.0, min(0.95, composite)), 4)


def compute_payload_sha256(payload: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 digest of a normalized observation payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def evaluate_brand_transfer_observation(
    observation: BrandTransferObservation | None,
    *,
    as_of: datetime,
    policy: BrandTransferPolicy | None = None,
    brand_classifications: Mapping[str, str] | None = None,
) -> BrandTransferEvaluation:
    """Apply point-in-time, classification, freshness, and sample gates."""
    if not isinstance(as_of, datetime) or as_of.tzinfo is None:
        raise ValueError("as_of must be a timezone-aware datetime")
    as_of_utc = as_of.astimezone(UTC)
    active_policy = policy or BrandTransferPolicy()

    if observation is None:
        return BrandTransferEvaluation(
            state=BrandTransferState.MISSING,
            is_scoring_eligible=False,
            is_training_eligible=False,
            transfer_ratio=None,
            confidence=None,
            data_quality_score=None,
            freshness_days=None,
            staleness_threshold_days=active_policy.staleness_threshold_days,
            sample_size=None,
            min_sample_size=active_policy.min_sample_size,
            exclusion_reason="missing_brand_transfer_observation",
            evaluated_at=as_of_utc,
        )

    effective_staleness = min(
        observation.staleness_threshold_days, active_policy.staleness_threshold_days
    )
    effective_min_sample = max(
        observation.min_sample_size, active_policy.min_sample_size
    )
    is_simulated = observation.data_origin == BrandTransferDataOrigin.SIMULATED.value
    simulated_notice = SIMULATED_VALIDATION_NOTICE if is_simulated else None
    lineage_ids = (observation.observation_id,)
    source_refs = (observation.source_reference,)
    snapshot_ids = (observation.snapshot_id,)

    # Point-in-time check: observations ending or ingested after as_of cannot leak.
    if observation.observation_window_end > as_of_utc.date() or observation.ingested_at > as_of_utc:
        return BrandTransferEvaluation(
            state=BrandTransferState.MISSING,
            is_scoring_eligible=False,
            is_training_eligible=False,
            transfer_ratio=None,
            confidence=None,
            data_quality_score=None,
            freshness_days=None,
            staleness_threshold_days=effective_staleness,
            sample_size=observation.sample_size,
            min_sample_size=effective_min_sample,
            exclusion_reason="future_brand_transfer_observation",
            observation_ids=lineage_ids,
            source_references=source_refs,
            source_snapshot_ids=snapshot_ids,
            data_origin=observation.data_origin,
            simulated_notice=simulated_notice,
            evaluated_at=as_of_utc,
        )

    # Brand classification binding & cross-brand usable scope check.
    classification_problem = _check_classification_binding(
        observation,
        policy=active_policy,
        brand_classifications=brand_classifications,
    )
    if classification_problem is not None:
        return BrandTransferEvaluation(
            state=BrandTransferState.INVALID_CLASSIFICATION,
            is_scoring_eligible=False,
            is_training_eligible=False,
            transfer_ratio=None,
            confidence=None,
            data_quality_score=None,
            freshness_days=(as_of_utc.date() - observation.observation_window_end).days,
            staleness_threshold_days=effective_staleness,
            sample_size=observation.sample_size,
            min_sample_size=effective_min_sample,
            exclusion_reason=classification_problem,
            observation_ids=lineage_ids,
            source_references=source_refs,
            source_snapshot_ids=snapshot_ids,
            data_origin=observation.data_origin,
            simulated_notice=simulated_notice,
            evaluated_at=as_of_utc,
        )

    # Statistical denominator policy check: ratios from incompatible denominators
    # cannot be aggregated or consumed as active source-brand customer transfer.
    if not is_compatible_denominator_definition(
        observation.denominator_definition, policy=active_policy
    ):
        return BrandTransferEvaluation(
            state=BrandTransferState.INVALID_DENOMINATOR,
            is_scoring_eligible=False,
            is_training_eligible=False,
            transfer_ratio=None,
            confidence=None,
            data_quality_score=None,
            freshness_days=(as_of_utc.date() - observation.observation_window_end).days,
            staleness_threshold_days=effective_staleness,
            sample_size=observation.sample_size,
            min_sample_size=effective_min_sample,
            exclusion_reason="incompatible_brand_transfer_denominator",
            observation_ids=lineage_ids,
            source_references=source_refs,
            source_snapshot_ids=snapshot_ids,
            data_origin=observation.data_origin,
            simulated_notice=simulated_notice,
            evaluated_at=as_of_utc,
        )

    freshness_days = (as_of_utc.date() - observation.observation_window_end).days
    computed_dq = compute_data_quality_score(
        observation.sample_size,
        freshness_days,
        effective_staleness,
        observation.measurement_method,
        min_sample_size=effective_min_sample,
    )
    if computed_dq is not None and observation.data_quality_score is not None:
        effective_dq: float | None = round(min(computed_dq, observation.data_quality_score), 4)
    else:
        effective_dq = computed_dq

    # Freshness gate: stale observations are excluded from scoring.
    if freshness_days > effective_staleness:
        return BrandTransferEvaluation(
            state=BrandTransferState.STALE,
            is_scoring_eligible=False,
            is_training_eligible=False,
            transfer_ratio=None,
            confidence=None,
            data_quality_score=effective_dq,
            freshness_days=freshness_days,
            staleness_threshold_days=effective_staleness,
            sample_size=observation.sample_size,
            min_sample_size=effective_min_sample,
            exclusion_reason="stale_brand_transfer_observation",
            observation_ids=lineage_ids,
            source_references=source_refs,
            source_snapshot_ids=snapshot_ids,
            data_origin=observation.data_origin,
            simulated_notice=simulated_notice,
            evaluated_at=as_of_utc,
        )

    # Missing ratio: distinct from observed_zero (0.0).
    if observation.transfer_ratio is None:
        return BrandTransferEvaluation(
            state=BrandTransferState.MISSING,
            is_scoring_eligible=False,
            is_training_eligible=False,
            transfer_ratio=None,
            confidence=None,
            data_quality_score=effective_dq,
            freshness_days=freshness_days,
            staleness_threshold_days=effective_staleness,
            sample_size=observation.sample_size,
            min_sample_size=effective_min_sample,
            exclusion_reason="missing_brand_transfer_ratio",
            observation_ids=lineage_ids,
            source_references=source_refs,
            source_snapshot_ids=snapshot_ids,
            data_origin=observation.data_origin,
            simulated_notice=simulated_notice,
            evaluated_at=as_of_utc,
        )

    # Minimum sample gate: below threshold invalidates confidence and excludes from scoring.
    if observation.sample_size is None or observation.sample_size < effective_min_sample:
        return BrandTransferEvaluation(
            state=BrandTransferState.INSUFFICIENT_SAMPLE,
            is_scoring_eligible=False,
            is_training_eligible=False,
            transfer_ratio=None,
            confidence=None,
            data_quality_score=effective_dq,
            freshness_days=freshness_days,
            staleness_threshold_days=effective_staleness,
            sample_size=observation.sample_size,
            min_sample_size=effective_min_sample,
            exclusion_reason="insufficient_brand_transfer_sample",
            observation_ids=lineage_ids,
            source_references=source_refs,
            source_snapshot_ids=snapshot_ids,
            data_origin=observation.data_origin,
            simulated_notice=simulated_notice,
            evaluated_at=as_of_utc,
        )

    computed_confidence = compute_transfer_confidence(
        observation.sample_size,
        observation.transfer_ratio,
        min_sample_size=effective_min_sample,
    )
    assert computed_confidence is not None
    if observation.confidence is not None and observation.confidence < computed_confidence:
        effective_confidence = round(observation.confidence, 4)
    else:
        effective_confidence = computed_confidence

    state = (
        BrandTransferState.OBSERVED_ZERO
        if observation.transfer_ratio == 0.0
        else BrandTransferState.VALID
    )
    # Simulated observations may exercise the scoring path per owner decision,
    # but are never eligible for production model training.
    is_training_eligible = (
        not is_simulated
        and observation.observation_window_days >= active_policy.min_observation_window_days
        and observation.observation_window_days <= active_policy.max_observation_window_days
    )
    return BrandTransferEvaluation(
        state=state,
        is_scoring_eligible=True,
        is_training_eligible=is_training_eligible,
        transfer_ratio=round(observation.transfer_ratio, 6),
        confidence=effective_confidence,
        data_quality_score=effective_dq,
        freshness_days=freshness_days,
        staleness_threshold_days=effective_staleness,
        sample_size=observation.sample_size,
        min_sample_size=effective_min_sample,
        exclusion_reason="",
        observation_ids=lineage_ids,
        source_references=source_refs,
        source_snapshot_ids=snapshot_ids,
        data_origin=observation.data_origin,
        simulated_notice=simulated_notice,
        evaluated_at=as_of_utc,
    )


def observation_scope_matches_format(
    observation: BrandTransferObservation, target_format_code: str
) -> bool:
    """Area-scoped observations apply to any format; store-scoped ones only to theirs."""
    if not observation.store_id and not observation.store_format_code:
        return True
    return bool(target_format_code) and observation.store_format_code == target_format_code


def aggregate_brand_transfer_observations(
    observations: Iterable[BrandTransferObservation],
    *,
    tenant_id: str,
    geo_cell_id: str,
    target_brand_id: str,
    as_of: datetime,
    target_format_code: str = "",
    policy: BrandTransferPolicy | None = None,
    brand_classifications: Mapping[str, str] | None = None,
) -> BrandTransferEvaluation:
    """Resolve and aggregate tenant-scoped observations for one site/target brand.

    Selects the latest point-in-time observation per ``source_brand_id`` for the
    exact ``(tenant_id, geo_cell_id, target_brand_id)`` scope, applies all
    gates, and aggregates eligible pairs using sample-size weighting.

    A store-scoped observation (``store_id`` or ``store_format_code`` set)
    measures one store/format, not the whole area. It is used only when its
    format equals the candidate's ``target_format_code``; it is never widened
    to area scope for another (or an unknown) format.
    """
    if not isinstance(as_of, datetime) or as_of.tzinfo is None:
        raise ValueError("as_of must be a timezone-aware datetime")
    as_of_utc = as_of.astimezone(UTC)
    active_policy = policy or BrandTransferPolicy()

    scoped = [
        obs
        for obs in observations
        if obs.tenant_id == tenant_id
        and obs.geo_cell_id == geo_cell_id
        and obs.target_brand_id == target_brand_id
        and obs.observation_window_end <= as_of_utc.date()
        and obs.ingested_at <= as_of_utc
        and observation_scope_matches_format(obs, target_format_code)
    ]
    if not scoped:
        return evaluate_brand_transfer_observation(None, as_of=as_of_utc, policy=active_policy)

    # Keep the latest observation per source_brand_id (point-in-time).
    latest_by_source: dict[str, BrandTransferObservation] = {}
    for obs in scoped:
        prev = latest_by_source.get(obs.source_brand_id)
        if prev is None or (
            obs.observation_window_end,
            obs.ingested_at,
            obs.observation_id,
        ) > (
            prev.observation_window_end,
            prev.ingested_at,
            prev.observation_id,
        ):
            latest_by_source[obs.source_brand_id] = obs

    evaluations = [
        evaluate_brand_transfer_observation(
            obs,
            as_of=as_of_utc,
            policy=active_policy,
            brand_classifications=brand_classifications,
        )
        for obs in sorted(latest_by_source.values(), key=lambda item: item.source_brand_id)
    ]

    eligible = [ev for ev in evaluations if ev.is_scoring_eligible]
    if not eligible:
        # Surface the most informative failure state in deterministic priority order.
        for preferred in (
            BrandTransferState.INVALID_CLASSIFICATION,
            BrandTransferState.INVALID_DENOMINATOR,
            BrandTransferState.STALE,
            BrandTransferState.INSUFFICIENT_SAMPLE,
            BrandTransferState.MISSING,
        ):
            matched = [ev for ev in evaluations if ev.state is preferred]
            if matched:
                first = matched[0]
                origins = {ev.data_origin for ev in matched if ev.data_origin}
                merged_origin = _merge_origins(origins)
                return BrandTransferEvaluation(
                    state=preferred,
                    is_scoring_eligible=False,
                    is_training_eligible=False,
                    transfer_ratio=None,
                    confidence=None,
                    data_quality_score=min(
                        (ev.data_quality_score for ev in matched if ev.data_quality_score is not None),
                        default=None,
                    ),
                    freshness_days=max(
                        (ev.freshness_days for ev in matched if ev.freshness_days is not None),
                        default=None,
                    ),
                    staleness_threshold_days=min(ev.staleness_threshold_days for ev in matched),
                    sample_size=sum(ev.sample_size or 0 for ev in matched)
                    if any(ev.sample_size is not None for ev in matched)
                    else None,
                    min_sample_size=max(ev.min_sample_size for ev in matched),
                    exclusion_reason=first.exclusion_reason,
                    observation_ids=tuple(
                        oid for ev in matched for oid in ev.observation_ids
                    ),
                    source_references=tuple(
                        dict.fromkeys(ref for ev in matched for ref in ev.source_references)
                    ),
                    source_snapshot_ids=tuple(
                        dict.fromkeys(sid for ev in matched for sid in ev.source_snapshot_ids)
                    ),
                    data_origin=merged_origin,
                    simulated_notice=(
                        SIMULATED_VALIDATION_NOTICE
                        if merged_origin in {BrandTransferDataOrigin.SIMULATED.value, "mixed"}
                        else None
                    ),
                    evaluated_at=as_of_utc,
                )

    total_sample = sum(ev.sample_size or 0 for ev in eligible)
    weighted_ratio = sum(
        (ev.transfer_ratio or 0.0) * (ev.sample_size or 0) for ev in eligible
    ) / float(total_sample)
    weighted_confidence = sum(
        (ev.confidence or 0.0) * (ev.sample_size or 0) for ev in eligible
    ) / float(total_sample)
    dq_values = [ev.data_quality_score for ev in eligible if ev.data_quality_score is not None]
    agg_dq = round(min(dq_values), 4) if dq_values else None
    worst_freshness = max(ev.freshness_days or 0 for ev in eligible)
    origins = {ev.data_origin for ev in eligible if ev.data_origin}
    merged_origin = _merge_origins(origins)
    final_ratio = round(max(0.0, min(1.0, weighted_ratio)), 6)
    final_state = (
        BrandTransferState.OBSERVED_ZERO
        if final_ratio == 0.0
        else BrandTransferState.VALID
    )

    return BrandTransferEvaluation(
        state=final_state,
        is_scoring_eligible=True,
        is_training_eligible=all(ev.is_training_eligible for ev in eligible),
        transfer_ratio=final_ratio,
        confidence=round(min(0.98, weighted_confidence), 4),
        data_quality_score=agg_dq,
        freshness_days=worst_freshness,
        staleness_threshold_days=min(ev.staleness_threshold_days for ev in eligible),
        sample_size=total_sample,
        min_sample_size=max(ev.min_sample_size for ev in eligible),
        exclusion_reason="",
        observation_ids=tuple(oid for ev in eligible for oid in ev.observation_ids),
        source_references=tuple(
            dict.fromkeys(ref for ev in eligible for ref in ev.source_references)
        ),
        source_snapshot_ids=tuple(
            dict.fromkeys(sid for ev in eligible for sid in ev.source_snapshot_ids)
        ),
        data_origin=merged_origin,
        simulated_notice=(
            SIMULATED_VALIDATION_NOTICE
            if merged_origin in {BrandTransferDataOrigin.SIMULATED.value, "mixed"}
            else None
        ),
        evaluated_at=as_of_utc,
    )


def load_brand_transfer_records_from_json(path: str | Path) -> list[dict[str, Any]]:
    """Load observation payload mappings from a JSON file (simulated or real)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, Mapping):
        records = raw.get("observations")
        if not isinstance(records, list):
            raise ValueError("brand transfer JSON object must contain an 'observations' list")
        return [dict(item) for item in records]
    if isinstance(raw, list):
        return [dict(item) for item in raw]
    raise ValueError("brand transfer JSON payload must be a list or an object with 'observations'")


def _check_classification_binding(
    observation: BrandTransferObservation,
    *,
    policy: BrandTransferPolicy,
    brand_classifications: Mapping[str, str] | None,
) -> str | None:
    if observation.source_brand_type not in policy.allowed_source_brand_types:
        return "disallowed_source_brand_classification"
    if observation.target_brand_type not in policy.allowed_target_brand_types:
        return "disallowed_target_brand_classification"
    if brand_classifications is not None:
        live_source_type = brand_classifications.get(observation.source_brand_id)
        live_target_type = brand_classifications.get(observation.target_brand_id)
        if live_source_type is None or live_target_type is None:
            return "unregistered_brand_classification"
        if live_source_type != observation.source_brand_type:
            return "source_brand_classification_mismatch"
        if live_target_type != observation.target_brand_type:
            return "target_brand_classification_mismatch"
        if live_source_type not in policy.allowed_source_brand_types:
            return "disallowed_source_brand_classification"
        if live_target_type not in policy.allowed_target_brand_types:
            return "disallowed_target_brand_classification"
    return None


def _merge_origins(origins: set[str]) -> str | None:
    if not origins:
        return None
    if len(origins) == 1:
        return next(iter(origins))
    return "mixed"


def _validate_optional_unit_float(name: str, value: float | None) -> None:
    if value is None:
        return
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0.0 or value > 1.0:
        raise ValueError(f"{name} must be a finite number in [0.0, 1.0]")


def _validate_optional_nonneg_int(name: str, value: int | None) -> None:
    if value is None:
        return
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("boolean value is not a valid integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        return int(value.strip())
    raise ValueError(f"invalid integer value: {value!r}")


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("boolean value is not a valid float")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"non-finite float value: {value!r}")
    return result


def _parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        return date.fromisoformat(value.strip())
    raise ValueError(f"invalid date value: {value!r}")


def _parse_utc_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    else:
        raise ValueError(f"invalid datetime value: {value!r}")
    if parsed.tzinfo is None:
        raise ValueError("datetime value must be timezone-aware")
    return parsed.astimezone(UTC)


__all__ = [
    "BRAND_TRANSFER_CONTRACT_VERSION",
    "DEFAULT_DENOMINATOR_DEFINITION",
    "DEFAULT_MAX_OBSERVATION_WINDOW_DAYS",
    "DEFAULT_MIN_OBSERVATION_WINDOW_DAYS",
    "DEFAULT_MIN_SAMPLE_SIZE",
    "DEFAULT_STALENESS_THRESHOLD_DAYS",
    "METHOD_RELIABILITY_WEIGHTS",
    "SIMULATED_VALIDATION_NOTICE",
    "SUPPORTED_BRAND_TRANSFER_CONTRACT_VERSIONS",
    "VALID_BRAND_TYPES",
    "VALID_GRANULARITIES",
    "VALID_LOCATION_TYPES",
    "VALID_MEASUREMENT_METHODS",
    "VALID_STORE_AGE_BUCKETS",
    "BrandTransferDataOrigin",
    "BrandTransferEvaluation",
    "BrandTransferObservation",
    "BrandTransferObservationRepository",
    "BrandTransferPolicy",
    "BrandTransferState",
    "aggregate_brand_transfer_observations",
    "compute_data_quality_score",
    "compute_payload_sha256",
    "compute_transfer_confidence",
    "evaluate_brand_transfer_observation",
    "is_compatible_denominator_definition",
    "load_brand_transfer_records_from_json",
    "observation_scope_matches_format",
]
