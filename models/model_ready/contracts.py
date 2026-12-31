from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import UUID

from models.shared_ml import ModelAlias, compute_content_digest, model_ready_receipt
from models.shared_ml.output_contracts import (
    HEATZONE_OUTPUT_TRANSFORM,
    SITESCORE_OUTPUT_TRANSFORM,
)
from models.shared_ml.production_contracts import PRODUCTION_MODEL_CONTRACTS
from modules.forecastops.model_contract import (
    FORECASTOPS_FEATURE_SCHEMA_ID,
    FORECASTOPS_LABEL_NAME,
    FORECASTOPS_MODEL_FEATURES,
)

_LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1"}
_CLOUD_SQL_SOCKET_RE = re.compile(r"^/cloudsql/[a-z][a-z0-9-]{4,29}:[a-z0-9-]+:[a-z][a-z0-9-]+$")
_PLACEHOLDER_TOKENS = (
    "<",
    ">",
    "change-me",
    "changeme",
    "example",
    "placeholder",
    "your-",
)
MAX_TRAINING_ROWS = 250_000


class ModelTrainingConfigurationError(RuntimeError):
    """Raised when production model training cannot be bound safely."""


class ModelKind(StrEnum):
    REGRESSION = "regression"
    SURVIVAL = "survival"


@dataclass(frozen=True)
class DataBounds:
    start: datetime
    end: datetime
    max_rows: int

    def __post_init__(self) -> None:
        start = _aware(self.start)
        end = _aware(self.end)
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        if start >= end:
            raise ModelTrainingConfigurationError("training start must precede end")
        if self.max_rows < 2 or self.max_rows > MAX_TRAINING_ROWS:
            raise ModelTrainingConfigurationError(
                f"max_rows must be between 2 and {MAX_TRAINING_ROWS}"
            )

    @classmethod
    def parse(cls, *, start: str, end: str, max_rows: int) -> DataBounds:
        try:
            return cls(
                start=datetime.fromisoformat(start.replace("Z", "+00:00")),
                end=datetime.fromisoformat(end.replace("Z", "+00:00")),
                max_rows=max_rows,
            )
        except ValueError as exc:
            raise ModelTrainingConfigurationError(
                "training bounds must be ISO-8601 timestamps"
            ) from exc


@dataclass(frozen=True)
class ModelSpec:
    key: str
    model_name: str
    relation: str
    expected_view_version: str
    kind: ModelKind
    algorithm: str
    label_name: str
    label_column: str
    label_version: str
    feature_schema_version: str
    feature_set_id: str
    label_set_id: str
    temporal_column: str
    segment_column: str
    feature_columns: tuple[str, ...]
    minimum_rows: int
    holdout_fraction: float
    minimum_segment_rows: int
    max_normalized_mae: float
    min_p80_coverage: float
    intended_use: str
    not_intended_use: str
    risk_level: str = "R3"
    event_column: str | None = None
    label_maturity_column: str | None = None
    prior_feature_maturity_column: str | None = None
    scope_columns: tuple[str, ...] = ()
    output_transform: Mapping[str, Any] = field(default_factory=dict)
    production_release_enabled: bool = True
    production_block_reason: str | None = None
    derived_feature_columns: tuple[str, ...] = ()
    #: Feature columns whose combined value keeps rows in one backtest fold.
    #: Required when rows of one entity overlap (forecast horizon windows).
    backtest_group_columns: tuple[str, ...] = ()

    @property
    def required_columns(self) -> tuple[str, ...]:
        common = (
            "view_name",
            "view_version",
            "entity_id",
            "feature_snapshot_time",
            "prediction_origin_time",
            "source_snapshot_ids",
            "data_quality_score",
            "confidence",
            "is_training_eligible",
        )
        optional_event = (self.event_column,) if self.event_column else ()
        optional_maturity = (self.label_maturity_column,) if self.label_maturity_column else ()
        # Survival rows must carry the canonical deal-outcome identity and
        # fields.  Duration/sold are projected from this relation; callers may
        # not manufacture a second liquidity-label source in the trainer.
        outcome_columns = (
            (
                "outcome_id",
                "valuation_id",
                "settlement_price",
                "settlement_date",
                "no_deal_reason_code",
                "deal_terms",
                "source_authority",
            )
            if self.kind is ModelKind.SURVIVAL
            else ()
        )
        return tuple(
            dict.fromkeys(
                (
                    *common,
                    self.temporal_column,
                    self.segment_column,
                    self.label_column,
                    *optional_event,
                    *optional_maturity,
                    *outcome_columns,
                    *self.scope_columns,
                    *(
                        name
                        for name in self.feature_columns
                        if name not in self.derived_feature_columns
                    ),
                )
            )
        )


MODEL_SPECS: dict[str, ModelSpec] = {
    "forecastops": ModelSpec(
        key="forecastops",
        model_name=PRODUCTION_MODEL_CONTRACTS["forecastops"].model_name or "",
        relation="model_ready.forecast_training_view",
        # Installed SQL contract, versioned apart from the model feature schema:
        # v4 measures confidence as source reconciliation coverage and keeps NULL
        # for missing digests; the features did not change.
        expected_view_version="forecast-training-view-v4",
        kind=ModelKind.REGRESSION,
        algorithm="lightgbm_regressor",
        label_name=FORECASTOPS_LABEL_NAME,
        label_column="daily_net_revenue",
        label_version="forecast-horizon-average-revenue-v1",
        feature_schema_version=FORECASTOPS_FEATURE_SCHEMA_ID,
        feature_set_id="fs_forecastops_horizon_revenue_v1",
        label_set_id="ls_forecastops_horizon_average_revenue_v1",
        temporal_column="date",
        label_maturity_column="label_maturity_time",
        prior_feature_maturity_column="prior_feature_maturity_time",
        segment_column="store_id",
        feature_columns=FORECASTOPS_MODEL_FEATURES,
        derived_feature_columns=("horizon_weeks",),
        scope_columns=("tenant_id", "store_id"),
        backtest_group_columns=("tenant_id", "store_id"),
        minimum_rows=90,
        holdout_fraction=0.20,
        minimum_segment_rows=7,
        max_normalized_mae=0.35,
        min_p80_coverage=0.65,
        intended_use="ForecastOps store-level daily net revenue interval planning",
        not_intended_use=(
            "Automated store closure, employee decisions, or unsupervised financial commitments"
        ),
    ),
    "avm": ModelSpec(
        key="avm",
        model_name=PRODUCTION_MODEL_CONTRACTS["avm"].model_name or "",
        relation="model_ready.valuation_view",
        expected_view_version="valuation-view-v1",
        kind=ModelKind.REGRESSION,
        algorithm="lightgbm_quantile",
        label_name="realized_transaction_price",
        label_column="realized_transaction_price",
        label_version="avm-realized-transaction-price-v1",
        feature_schema_version="valuation-view-v1",
        feature_set_id="fs_avm_realized_value_v1",
        label_set_id="ls_avm_realized_value_v1",
        temporal_column="realized_transaction_at",
        label_maturity_column="realized_transaction_at",
        segment_column="store_id",
        feature_columns=(
            "tenant_id",
            "store_id",
            "gm_ttm",
            "gm_fwd_p10",
            "gm_fwd_p50",
            "gm_fwd_p90",
            "asset_book_value",
            "lease_remaining_months",
            "rent_amount",
            "forecast_confidence",
            "comparable_count",
        ),
        scope_columns=("tenant_id", "store_id"),
        minimum_rows=120,
        holdout_fraction=0.20,
        minimum_segment_rows=5,
        max_normalized_mae=0.30,
        min_p80_coverage=0.70,
        intended_use="Human-reviewed asset valuation range support",
        not_intended_use="Automatic acquisition, disposal, or binding fair-value approval",
        risk_level="R4",
    ),
    "listing_property_avm": ModelSpec(
        key="listing_property_avm",
        model_name="listing_property_avm",
        relation="model_ready.listing_property_valuation_view",
        # v2 reports unmeasured quality/confidence as NULL; features unchanged.
        expected_view_version="listing-property-valuation-view-v2",
        kind=ModelKind.REGRESSION,
        algorithm="lightgbm_quantile",
        label_name="realized_transaction_price",
        label_column="realized_transaction_price",
        label_version="listing-property-realized-transaction-price-v1",
        feature_schema_version="listing-property-valuation-view-v1",
        feature_set_id="fs_listing_property_official_sale_v1",
        label_set_id="ls_listing_property_official_sale_v1",
        temporal_column="realized_transaction_at",
        label_maturity_column="label_maturity_time",
        segment_column="market_segment",
        feature_columns=(
            "municipality",
            "district",
            "transaction_target",
            "land_area_sqm",
            "building_area_sqm",
            "room_count",
            "hall_count",
            "bathroom_count",
            "building_type",
            "main_use",
            "main_material",
            "building_age_years",
            "completion_year_known",
            "parking_area_sqm",
            "has_elevator",
            "elevator_known",
        ),
        scope_columns=(
            "source_id",
            "authority_partition",
            "source_variant_id",
            "municipality",
            "district",
        ),
        minimum_rows=120,
        holdout_fraction=0.20,
        minimum_segment_rows=5,
        max_normalized_mae=0.30,
        min_p80_coverage=0.70,
        intended_use=(
            "Human-reviewed Taiwan listing-property valuation research from "
            "official realized sale outcomes"
        ),
        not_intended_use=(
            "DealRoom AVM runtime scoring, automatic acquisition or disposal, "
            "binding fair-value approval, or time-on-market inference"
        ),
        risk_level="R4",
        production_release_enabled=False,
        production_block_reason=(
            "NO_PRODUCTION_RUNTIME_CONSUMER_OR_LIVE_INFERENCE_SMOKE"
        ),
    ),
    "sitescore": ModelSpec(
        key="sitescore",
        model_name=PRODUCTION_MODEL_CONTRACTS["sitescore"].model_name or "",
        relation="model_ready.candidate_site_view",
        expected_view_version="candidate-site-view-v2",
        kind=ModelKind.REGRESSION,
        algorithm="catboost_regressor",
        label_name="realized_90d_net_revenue",
        label_column="realized_90d_net_revenue",
        label_version="sitescore-realized-90d-net-revenue-v1",
        feature_schema_version="candidate-site-view-v2",
        feature_set_id="fs_sitescore_opened_store_pit_v2",
        label_set_id="ls_sitescore_realized_90d_revenue_v1",
        temporal_column="opened_on",
        label_maturity_column="label_maturity_time",
        segment_column="target_format_code",
        feature_columns=(
            "tenant_id",
            "target_format_code",
            "h3_index",
            "latitude",
            "longitude",
            "geocode_confidence",
            "prior_90d_cell_net_revenue",
            "prior_90d_cell_transaction_count",
            "prior_90d_cell_store_count",
        ),
        scope_columns=("tenant_id", "store_id", "h3_index"),
        minimum_rows=200,
        holdout_fraction=0.20,
        minimum_segment_rows=10,
        max_normalized_mae=0.25,
        min_p80_coverage=0.70,
        intended_use="Human-reviewed Candidate Site prioritization",
        not_intended_use="Automatic site promotion, lease approval, or ambiguous identity merge",
        risk_level="R4",
        output_transform=SITESCORE_OUTPUT_TRANSFORM,
        # Stays disabled until a named label authority and an approval format are
        # decided. release_evidence_gaps checks what can be verified before that.
        production_release_enabled=False,
        production_block_reason=(
            "SITESCORE_REAL_LABEL_EVIDENCE_AND_INDEPENDENT_APPROVAL_REQUIRED"
        ),
    ),
    "heatzone": ModelSpec(
        key="heatzone",
        model_name=PRODUCTION_MODEL_CONTRACTS["heatzone"].model_name or "",
        relation="model_ready.heatzone_training_view",
        expected_view_version="heatzone-training-view-v2",
        kind=ModelKind.REGRESSION,
        algorithm="catboost_regressor",
        label_name="realized_28d_cell_net_revenue",
        label_column="realized_28d_cell_net_revenue",
        label_version="heatzone-realized-28d-cell-net-revenue-v1",
        feature_schema_version="heatzone-training-view-v2",
        feature_set_id="fs_heatzone_cell_pit_v2",
        label_set_id="ls_heatzone_realized_28d_cell_revenue_v1",
        temporal_column="origin_date",
        label_maturity_column="label_maturity_time",
        segment_column="h3_index",
        feature_columns=(
            "tenant_id",
            "h3_index",
            "h3_resolution",
            "cell_latitude",
            "cell_longitude",
            "average_geocode_confidence",
            "prior_opened_store_count",
            "prior_28d_cell_net_revenue",
            "prior_90d_cell_net_revenue",
            "prior_28d_transaction_count",
            "prior_90d_transaction_count",
            "prior_90d_transaction_days",
        ),
        scope_columns=("tenant_id", "h3_index"),
        minimum_rows=200,
        holdout_fraction=0.20,
        minimum_segment_rows=10,
        max_normalized_mae=0.30,
        min_p80_coverage=0.65,
        intended_use="Human-reviewed HeatZone expansion-priority ranking",
        not_intended_use=(
            "Automatic property acquisition, Candidate Site promotion, or source-policy override"
        ),
        risk_level="R4",
        output_transform=HEATZONE_OUTPUT_TRANSFORM,
    ),
    "avm-liquidity": ModelSpec(
        key="avm-liquidity",
        model_name="avm_liquidity",
        relation="model_ready.avm_liquidity_training_view",
        expected_view_version="avm-liquidity-training-view-v1",
        kind=ModelKind.SURVIVAL,
        algorithm="lifelines_coxph",
        label_name="duration_days",
        label_column="duration_days",
        label_version="avm-liquidity-observed-sale-v1",
        feature_schema_version="avm-liquidity-training-view-v1",
        feature_set_id="fs_avm_liquidity_v1",
        label_set_id="ls_avm_liquidity_v1",
        temporal_column="observation_date",
        segment_column="market_segment",
        feature_columns=(
            "tenant_id",
            "store_id",
            "rent_per_ping",
            "area_ping",
            "frontage_m",
            "price_to_gm",
            "listing_age_days",
        ),
        scope_columns=("tenant_id", "store_id"),
        event_column="sold",
        label_maturity_column="observation_date",
        minimum_rows=150,
        holdout_fraction=0.20,
        minimum_segment_rows=10,
        max_normalized_mae=0.45,
        min_p80_coverage=0.0,
        intended_use="Human-reviewed liquidity horizon estimation for AVM",
        not_intended_use="Automatic sale, acquisition, or binding valuation decision",
        risk_level="R4",
    ),
}


@dataclass(frozen=True)
class ProductionTrainingSettings:
    database_url: str
    mlflow_tracking_uri: str
    artifact_root: str
    git_sha: str
    actor: str

    @classmethod
    def from_environment(cls) -> ProductionTrainingSettings:
        settings = cls(
            database_url=os.getenv("ODAY_DATABASE_URL", "").strip(),
            mlflow_tracking_uri=os.getenv("MLFLOW_TRACKING_URI", "").strip(),
            artifact_root=os.getenv(
                "ODP_MODEL_ARTIFACT_ROOT",
                os.getenv("MLFLOW_DEFAULT_ARTIFACT_ROOT", ""),
            ).strip(),
            git_sha=os.getenv("ODP_RELEASE_COMMIT_SHA", "").strip(),
            actor=os.getenv("ODP_MODEL_TRAINING_ACTOR", "").strip(),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        require_production_database_url(self.database_url)
        _require_remote_url(
            self.mlflow_tracking_uri,
            field="MLFLOW_TRACKING_URI",
            schemes={"https"},
        )
        _require_gcs_root(self.artifact_root)
        if not self.git_sha or len(self.git_sha) < 7:
            raise ModelTrainingConfigurationError(
                "ODP_RELEASE_COMMIT_SHA must identify the exact source commit"
            )
        _reject_placeholder(self.git_sha, "ODP_RELEASE_COMMIT_SHA")
        if not self.actor:
            raise ModelTrainingConfigurationError("ODP_MODEL_TRAINING_ACTOR is required")
        _reject_placeholder(self.actor, "ODP_MODEL_TRAINING_ACTOR")

    def redacted_summary(self) -> dict[str, str]:
        database = urlparse(self.database_url)
        registry = urlparse(self.mlflow_tracking_uri)
        artifacts = urlparse(self.artifact_root)
        return {
            "database_host": database.hostname or "",
            "database_name": database.path.lstrip("/"),
            "mlflow_host": registry.hostname or "",
            "artifact_bucket": artifacts.netloc,
            "artifact_prefix": artifacts.path.lstrip("/"),
            "git_sha": self.git_sha,
            "actor": self.actor,
        }


def require_approval_document(
    payload: dict[str, object],
    *,
    model_name: str,
    version: str,
    requested_by: str,
) -> dict[str, str]:
    prohibited_keys = sorted(
        key
        for key in payload
        if any(
            marker in key.lower()
            for marker in ("credential", "cookie", "password", "private_key", "secret", "token")
        )
    )
    if prohibited_keys:
        raise ModelTrainingConfigurationError(
            "approval document contains prohibited credential fields: " + ", ".join(prohibited_keys)
        )
    required = {
        "approval_id",
        "model_name",
        "model_version",
        "decision",
        "approver",
        "role",
        "approved_at",
        "release_type",
        "reason",
    }
    missing = sorted(key for key in required if not str(payload.get(key, "")).strip())
    if missing:
        raise ModelTrainingConfigurationError(
            "approval document is incomplete: " + ", ".join(missing)
        )
    normalized = {key: str(payload[key]).strip() for key in required}
    if normalized["model_name"] != model_name or normalized["model_version"] != version:
        raise ModelTrainingConfigurationError(
            "approval document does not bind the requested model version"
        )
    if normalized["decision"].lower() != "approved":
        raise ModelTrainingConfigurationError("approval decision is not approved")
    release_type = normalized["release_type"].lower()
    if release_type not in {
        "shadow",
        "canary",
        "full",
        "rollback",
    }:
        raise ModelTrainingConfigurationError("approval release_type is unsupported")
    _reject_placeholder(normalized["approver"], "approval approver")
    if release_type == "shadow":
        allowed_roles = {"model-review-board", "model-risk-owner", "automated-validation-gate"}
        if normalized["role"] not in allowed_roles:
            raise ModelTrainingConfigurationError(
                "approval role must be model-review-board, model-risk-owner, or automated-validation-gate for shadow"
            )
        if normalized["role"] != "automated-validation-gate" and normalized["approver"] == requested_by:
            raise ModelTrainingConfigurationError("model release self-review is prohibited")
    else:
        if normalized["approver"] == requested_by:
            raise ModelTrainingConfigurationError("model release self-review is prohibited")
        if normalized["role"] not in {"model-review-board", "model-risk-owner"}:
            raise ModelTrainingConfigurationError(
                "approval role must be model-review-board or model-risk-owner"
            )
    try:
        approved_at = datetime.fromisoformat(normalized["approved_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ModelTrainingConfigurationError("approval approved_at must be ISO-8601") from exc
    if approved_at.tzinfo is None:
        raise ModelTrainingConfigurationError("approval approved_at must include timezone")
    return normalized


def require_production_database_url(value: str) -> str:
    normalized = value.strip()
    _require_remote_url(
        normalized,
        field="ODAY_DATABASE_URL",
        schemes={"postgres", "postgresql"},
    )
    return normalized


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _require_remote_url(value: str, *, field: str, schemes: set[str]) -> None:
    if not value:
        raise ModelTrainingConfigurationError(f"{field} is required")
    _reject_placeholder(value, field)
    parsed = urlparse(value)
    if parsed.scheme.lower() not in schemes:
        raise ModelTrainingConfigurationError(f"{field} must use {', '.join(sorted(schemes))}")
    socket_hosts = parse_qs(parsed.query).get("host", ())
    cloud_sql_socket = (
        field == "ODAY_DATABASE_URL"
        and parsed.hostname is None
        and parsed.username is not None
        and len(socket_hosts) == 1
        and bool(_CLOUD_SQL_SOCKET_RE.fullmatch(socket_hosts[0]))
    )
    if not cloud_sql_socket and (parsed.hostname or "").lower() in _LOCAL_HOSTS:
        raise ModelTrainingConfigurationError(f"{field} rejects localhost")
    if field == "ODAY_DATABASE_URL" and (not parsed.path or parsed.path == "/"):
        raise ModelTrainingConfigurationError(f"{field} must name a database")


def _require_gcs_root(value: str) -> None:
    if not value:
        raise ModelTrainingConfigurationError("ODP_MODEL_ARTIFACT_ROOT is required")
    _reject_placeholder(value, "ODP_MODEL_ARTIFACT_ROOT")
    parsed = urlparse(value)
    if parsed.scheme.lower() != "gs" or not parsed.netloc or not parsed.path.strip("/"):
        raise ModelTrainingConfigurationError(
            "ODP_MODEL_ARTIFACT_ROOT must be a dedicated gs:// bucket prefix"
        )


def _reject_placeholder(value: str, field: str) -> None:
    lowered = value.lower()
    if any(token in lowered for token in _PLACEHOLDER_TOKENS):
        raise ModelTrainingConfigurationError(f"{field} contains placeholder material")


def canonical_json(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=_json_default,
        allow_nan=False,
    ).encode()


def _json_default(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def snapshot_payload(rows: Sequence[Mapping[str, Any]]) -> bytes:
    return b"\n".join(canonical_json(row) for row in rows) + b"\n"


def content_snapshot_id(payload: bytes) -> str:
    """Bind the snapshot id to every stored value, labels and features included.

    The shared default id covers lineage and timestamps only, so a corrected or
    broken reload of the same sources would overwrite the earlier snapshot.
    """
    return f"ds_{compute_content_digest(payload).removeprefix('sha256:')[:32]}"


def compress_snapshot(payload: bytes) -> bytes:
    """The stored form of a training snapshot; its digest is recorded with the candidate."""
    return gzip.compress(payload, compresslevel=9, mtime=0)


_MODEL_READY_SQL = (
    Path(__file__).resolve().parents[2] / "product_ops/modeling/sql/model_ready_views.sql"
)
_RECORD_FIELDS = (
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
)
_ENTITY_DAY = re.compile(r":(\d{4}-\d{2}-\d{2})T00:00:00\+00:00$")
# No candidate records these, and no approval format exists that could state them.
_LABEL_APPROVAL_GAP = (
    "SITESCORE_LABEL_AUTHORITY_APPROVAL_MISSING (would have to bind receipt_sha256, "
    "installer_sha256, row content, selection bounds, max_rows and session time zone)"
)


def release_evidence_gaps(
    spec: ModelSpec,
    repository: Any,
    *,
    version: str,
    release_type: str,
    rollback_target: str | None,
) -> tuple[str, ...]:
    """What is missing or contradictory before a SiteScore version may be released.

    The one rule for every release entry. It only reads, and only the persisted
    candidate and the verified inventory receipt: claims in an approval document
    are never an input. The receipt counts a whole view version while training
    reads a bounded part of it, so equal scope is measured, never assumed.

    The result is never empty for SiteScore, because no decision names a label
    authority or an approval format. Other models have no label evidence rule.
    """
    if spec.key != "sitescore":
        return ()
    receipt, gaps = _receipt_gaps(spec)
    gaps += _candidate_gaps(spec, repository, version, receipt)
    if release_type != "SHADOW":
        gaps += _rollback_gaps(repository, version, release_type, rollback_target)
    return (*dict.fromkeys(gaps), _LABEL_APPROVAL_GAP)


def blocked_release_message(spec: ModelSpec, gaps: Sequence[str] = ()) -> str:
    reason = spec.production_block_reason or "PRODUCTION_RELEASE_NOT_ENABLED"
    message = (
        f"{spec.key} production release is BLOCKED: {reason}; "
        "training and backtest artifacts may not receive release aliases"
    )
    return f"{message}; evidence gaps: {', '.join(gaps)}" if gaps else message


def _compare(gaps: list[str], name: str, recorded: Any, expected: Any) -> None:
    if recorded in (None, ""):
        gaps.append(f"{name}_MISSING")
    elif recorded != expected:
        gaps.append(f"{name}_MISMATCH")


def _receipt_gaps(spec: ModelSpec) -> tuple[Mapping[str, Any] | None, list[str]]:
    """Judge the receipt itself; None when nothing in it can be compared."""
    try:
        receipt = model_ready_receipt.load_model_ready_receipt()
    except model_ready_receipt.ModelReadyReceiptError:
        return None, ["MODEL_READY_RECEIPT_UNVERIFIED"]
    if receipt["schema_version"] != model_ready_receipt.RECEIPT_SCHEMA_VERSION:
        return None, ["MODEL_READY_RECEIPT_NOT_V2"]
    gaps = [
        # The first refusal hides later ones, so the origin is always added.
        model_ready_receipt.receipt_release_refusal(receipt, spec.key),
        f"MODEL_READY_SOURCE_{receipt['source_origin']}",
    ]
    item = receipt["capabilities"][spec.key]
    _compare(gaps, "RECEIPT_RELATION", item["relation"], spec.relation)
    _compare(gaps, "RECEIPT_VIEW_VERSION", item["view_version"], spec.expected_view_version)
    try:
        installed = hashlib.sha256(_MODEL_READY_SQL.read_bytes()).hexdigest()
    except OSError:
        gaps.append("RELEASE_VIEW_SQL_UNREADABLE")
    else:
        _compare(gaps, "RECEIPT_INSTALLER_SHA256", item["installer_sha256"], installed)
    for name in ("source_snapshot_sha256", "temporal_min", "temporal_max"):
        if item[name] is None:
            gaps.append(f"RECEIPT_{name.upper()}_MISSING")
    for name in ("observed_count", "quality_measured_row_count"):
        if item[name] is None:
            gaps.append(f"RECEIPT_{name.upper()}_MISSING")
        elif item[name] < spec.minimum_rows:
            gaps.append(f"RECEIPT_{name.upper()}_BELOW_MINIMUM")
    return receipt, [gap for gap in gaps if gap]


def _candidate_gaps(
    spec: ModelSpec, repository: Any, version: str, receipt: Mapping[str, Any] | None
) -> list[str]:
    candidate = repository.get_model_version(spec.model_name, version)
    if candidate is None:
        return ["CANDIDATE_NOT_REGISTERED"]
    gaps: list[str] = []
    snapshot_id = candidate.dataset_snapshot_id
    card = repository.get_model_card(spec.model_name, version)
    backtest = repository.get_backtest_receipt(spec.model_name, version)
    _compare(
        gaps, "CANDIDATE_CARD_DATASET_SNAPSHOT", card and card.dataset_snapshot_id, snapshot_id
    )
    _compare(
        gaps,
        "CANDIDATE_BACKTEST_DATASET_SNAPSHOT",
        backtest and backtest.dataset_snapshot_id,
        snapshot_id,
    )
    _compare(
        gaps,
        "CANDIDATE_FEATURE_SCHEMA_VERSION",
        candidate.feature_schema_version,
        spec.feature_schema_version,
    )
    _compare(gaps, "CANDIDATE_LABEL_VERSION", candidate.label_version, spec.label_version)

    # REAL is the trainer's own declaration. It can only add a gap, never close one.
    origin = candidate.monitoring_config.get("data_origin")
    _compare(
        gaps,
        "CANDIDATE_BACKTEST_DATA_ORIGIN",
        backtest and backtest.calibration_summary.get("data_origin"),
        origin,
    )
    if origin not in ("REAL", "SIMULATED"):
        gaps.append("CANDIDATE_DATA_ORIGIN_MISSING")
    elif origin == "SIMULATED":
        gaps.append("CANDIDATE_DATA_ORIGIN_SIMULATED_DEV_ONLY")
    elif receipt is not None and receipt["source_origin"] == "SIMULATED":
        gaps.append("CANDIDATE_DATA_ORIGIN_MISMATCH")

    snapshot = repository.get_dataset_snapshot(snapshot_id)
    if snapshot is None or not snapshot.records:
        return [*gaps, "CANDIDATE_DATASET_SNAPSHOT_MISSING"]
    records = snapshot.records
    try:
        payload = snapshot_payload(
            [{name: getattr(record, name) for name in _RECORD_FIELDS} for record in records]
        )
    except (TypeError, ValueError):
        gaps.append("CANDIDATE_DATASET_SNAPSHOT_UNREADABLE")
    else:
        _compare(
            gaps, "CANDIDATE_DATASET_SNAPSHOT_CONTENT", snapshot_id, content_snapshot_id(payload)
        )
        _compare(
            gaps,
            "CANDIDATE_DATASET_SNAPSHOT_SHA256",
            candidate.monitoring_config.get("dataset_snapshot_sha256"),
            compute_content_digest(compress_snapshot(payload)),
        )
    if {(record.view_name, record.view_version) for record in records} != {
        (spec.relation.rpartition(".")[2], spec.expected_view_version)
    }:
        gaps.append("CANDIDATE_VIEW_VERSION_MISMATCH")
    if any(record.labels.get(spec.label_name) is None for record in records):
        gaps.append("CANDIDATE_LABEL_MISSING")
    if len({record.entity_id for record in records}) != len(records):
        gaps.append("CANDIDATE_ROWS_DUPLICATED")

    # Training adds one lineage id, naming its query, to the ids the view cited.
    query_id = re.compile(rf"postgres:{re.escape(spec.relation)}:sha256:[0-9a-f]{{64}}")
    cited = {source_id for record in records for source_id in record.source_snapshot_ids}
    queries = {source_id for source_id in cited if query_id.fullmatch(source_id)}
    if len(queries) != 1 or any(
        queries.isdisjoint(record.source_snapshot_ids) for record in records
    ):
        gaps.append("CANDIDATE_QUERY_LINEAGE_MISSING")
    if receipt is None:
        return gaps

    item = receipt["capabilities"][spec.key]
    if item["source_snapshot_sha256"] is not None:
        # The same encoding as the inventory SQL: JSON strings in "C" order.
        encoded = ",".join(
            json.dumps(source_id, ensure_ascii=False) for source_id in sorted(cited - queries)
        )
        _compare(
            gaps,
            "CANDIDATE_SOURCE_SNAPSHOT_SHA256",
            hashlib.sha256(encoded.encode()).hexdigest() if encoded else None,
            item["source_snapshot_sha256"],
        )
    if item["observed_count"] is not None:
        _compare(gaps, "CANDIDATE_ROW_SCOPE", len(records), item["observed_count"])
    days = [match and match[1] for match in (_ENTITY_DAY.search(r.entity_id) for r in records)]
    if None in days:
        gaps.append("CANDIDATE_DATA_PERIOD_MISSING")
    elif None not in (item["temporal_min"], item["temporal_max"]):
        _compare(
            gaps,
            "CANDIDATE_DATA_PERIOD",
            (min(days), max(days)),
            (item["temporal_min"], item["temporal_max"]),
        )
    observed_at = datetime.fromisoformat(receipt["observed_at"].replace("Z", "+00:00"))
    cutoffs = {record.training_as_of_time for record in records}
    if None in cutoffs:
        gaps.append("CANDIDATE_TRAINING_CUTOFF_MISSING")
    elif cutoffs != {observed_at}:
        gaps.append("CANDIDATE_TRAINING_CUTOFF_MISMATCH")
    maturities = [record.label_maturity_time for record in records]
    if None in maturities:
        gaps.append("CANDIDATE_LABEL_MATURITY_MISSING")
    elif max(maturities) > observed_at:
        gaps.append("CANDIDATE_LABEL_MATURITY_AFTER_RECEIPT")
    return gaps


def _rollback_gaps(
    repository: Any, version: str, release_type: str, rollback_target: str | None
) -> list[str]:
    """Require another approved version that a later ROLLBACK can really restore.

    ROLLBACK restores PREVIOUS_PRODUCTION. FULL moves the current PRODUCTION
    there, so before a FULL or CANARY release that is the version to name.
    """
    model_name = PRODUCTION_MODEL_CONTRACTS["sitescore"].model_name or ""
    is_rollback = release_type == "ROLLBACK"
    restorable = repository.get_alias(
        model_name, ModelAlias.PREVIOUS_PRODUCTION if is_rollback else ModelAlias.PRODUCTION
    )
    if rollback_target == version:
        return ["ROLLBACK_TARGET_IS_THE_RELEASED_VERSION"]
    if restorable is None or not (rollback_target or is_rollback):
        return ["ROLLBACK_TARGET_MISSING"]
    if restorable.version != (rollback_target or restorable.version):
        return ["ROLLBACK_TARGET_NOT_PREVIOUS_PRODUCTION"]
    if restorable.version == version:
        return ["ROLLBACK_TARGET_IS_THE_RELEASED_VERSION"]
    card = repository.get_model_card(model_name, restorable.version)
    validation = card and repository.get_validation_run(card.validation_run_id)
    if not (card and card.is_complete and card.is_approved and validation and validation.passed):
        return ["ROLLBACK_TARGET_NOT_APPROVED"]
    return []


__all__ = [
    "MAX_TRAINING_ROWS",
    "MODEL_SPECS",
    "DataBounds",
    "ModelKind",
    "ModelSpec",
    "ModelTrainingConfigurationError",
    "ProductionTrainingSettings",
    "blocked_release_message",
    "canonical_json",
    "compress_snapshot",
    "content_snapshot_id",
    "release_evidence_gaps",
    "require_approval_document",
    "require_production_database_url",
    "snapshot_payload",
]
