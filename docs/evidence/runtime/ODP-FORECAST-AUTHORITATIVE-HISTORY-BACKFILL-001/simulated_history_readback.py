"""SIMULATED Forecast history readback and unified simulation contracts.

Every input here is SIMULATED. This is not real-data or live validation.

Inputs are produced by the deterministic dev seed generator from seed commit
181f614275c2 (``product_ops/data_platform/synthetic_source.py`` and
``seed_sample_mongo.coerce_dates``), materialized from git into a scratch
directory and loaded by file path, never added to the product tree.

Modes:
- ``readback``: exercises ``product_ops.data_platform.backfill.main`` ->
  ``DataPlaneRunner`` -> ``MongoSource`` -> ``PsycopgCanonicalStore`` ->
  ``model_ready`` views -> ``PostgresModelReadySource.load`` ->
  ``expand_forecast_horizon_rows`` against a disposable PostgreSQL database.
- ``manifest``: materializes the pinned 181f614275c2 dataset, validates point-in-time
  (``as_of``) boundaries, tenant/store identities, Forecast 10 vs SiteScore 360
  non-pairing audit, isolated scenario events, and source->canonical->lineage
  reconciliation with replay, writing an isolated JSON receipt (never overwriting
  the historical ``simulated_history_readback.json``).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import math
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

REPO = Path(__file__).resolve().parents[4]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from apps.data_platform.config import DataPlaneConfig  # noqa: E402
from apps.data_platform.contracts import (  # noqa: E402
    ORDERS_BUSINESS_TIMEZONE,
    REFERENCE_SNAPSHOT_SOURCE_KINDS,
    BackfillWindow,
    ProjectionBatchResult,
    QuarantineReason,
    ReconciliationResult,
    SourceEnvelope,
    SourceKind,
)
from apps.data_platform.dlt_runtime import RawLoadResult  # noqa: E402
from apps.data_platform.identifiers import (  # noqa: E402
    brand_id_for_merchant,
    machine_id_for_device,
    snapshot_id_for_content,
    store_id_for_place,
    tenant_id_for_merchant,
    transaction_id_for_source,
)
from apps.data_platform.mapping import (  # noqa: E402
    MachineIdentity,
    MappingLookup,
    MerchantIdentity,
    MissingMappingError,
    SourceContractError,
    StoreIdentity,
    _canonical_transaction_key,
    project_device,
    project_merchant,
    project_place,
    project_transaction,
)
from apps.data_platform.pipeline import DataPlaneRunner  # noqa: E402
from apps.data_platform.serialization import (  # noqa: E402
    aggregate_checksum,
    json_safe,
    parse_datetime,
    sha256_json,
)
from apps.data_platform.source import (  # noqa: E402
    SOURCE_PROJECTIONS,
    MongoSource,
    envelope_for_document,
    source_id_for_document,
)
from apps.data_platform.store import PsycopgCanonicalStore  # noqa: E402
from apps.data_platform.store_opening import (  # noqa: E402
    UnauthoritativeStoreOpeningError,
    validate_store_opening_record,
)
from models.model_ready.contracts import MODEL_SPECS, DataBounds  # noqa: E402
from models.model_ready.storage import (  # noqa: E402
    LoadedModelReadyRows,
    ModelReadyDataError,
    PostgresModelReadySource,
)
from modules.forecastops.model_contract import FORECASTOPS_HORIZON_WEEKS  # noqa: E402
from modules.learninghub.domain import DatasetQualityAdmissionError  # noqa: E402
from product_ops.data_platform import backfill  # noqa: E402
from product_ops.modeling.forecast_training import (  # noqa: E402
    HistoricalCorrectionPolicy,
    expand_forecast_horizon_samples,
)
from product_ops.modeling.install_views import (  # noqa: E402
    MODEL_READY_SQL_PATH,
    ModelReadyViewInstaller,
)

SEED_COMMIT = "181f614275c2d85a104898fd787116eee6457fc5"
GENERATOR_FILES = (
    "product_ops/data_platform/synthetic_source.py",
    "product_ops/data_platform/seed_sample_mongo.py",
)
EXPECTED_GENERATOR_SHA256: dict[str, str] = {
    "product_ops/data_platform/synthetic_source.py": (
        "86560e9419dcde011d2a0aeb5d4683bf4cd94f60ce25557661cdb86afae5a44d"
    ),
    "product_ops/data_platform/seed_sample_mongo.py": (
        "3c374ffe55b1e7e8a9626035f80dd6d332d069a330a5d653f9da2e63bd8d0210"
    ),
}
HISTORICAL_READBACK_PATH = Path(__file__).resolve().with_name("simulated_history_readback.json")
SIMULATION_SCHEMA_VERSION = "odp.simulated_snapshot_manifest.v1"
SIMULATED_LABEL = "SIMULATED"
FORECAST_MERCHANT_ID = "ODP-DEMO-FONGNIAO-001"
SITESCORE_MERCHANT_ID = "ODP-DEMO-SITESCORE-001"
DEFAULT_SEED = 20261111
DEFAULT_AS_OF = "2026-12-02T00:00:00+00:00"
ALLOWED_SCENARIO_EVENT_TYPES = frozenset({"outage", "promotion", "construction", "lease"})
SCENARIO_CONTAMINATION_KEYS = frozenset(
    {
        "scenario_id",
        "fault_injection",
        "injected_event_type",
        "isolation_channel",
        "expected_observations",
    }
)
_ORDER_TOP_LEVEL_ID_KEYS = frozenset({"_id", "id", "orderId", "transactionId"})
REFERENCE_KINDS = (SourceKind.MERCHANT, SourceKind.PLACE, SourceKind.DEVICE)
_OPENING_SOURCE_ID = "store_opening_authority"
_OPENING_AUTHORITY_TYPE = "SIMULATED_ASSUMPTION"
_QUERY_DATE_FIELDS: dict[SourceKind, tuple[str, ...]] = {
    SourceKind.MERCHANT: ("createdAt", "updatedAt"),
    SourceKind.PLACE: ("createdAt", "updatedAt"),
    SourceKind.DEVICE: ("createdAt", "updatedAt"),
    SourceKind.DEVICE_DAILY_STATISTICS: ("startDatetime", "endDatetime", "createdAt", "updatedAt"),
    SourceKind.AI_REVENUE_STATS: ("date", "createdAt", "updatedAt"),
    SourceKind.ORDERS: ("createdAt", "updatedAt"),
    SourceKind.CAMPAIGN: ("startDatetime", "endDatetime", "createdAt", "updatedAt"),
    SourceKind.PRODUCTS: ("createdAt", "updatedAt"),
    SourceKind.PROMOTIONS: ("start", "end", "createdAt", "updatedAt"),
    SourceKind.MEMBER: ("createdAt", "updatedAt"),
    SourceKind.DEVICE_LOG: ("createdAt", "updatedAt"),
}
SUPPORTED_PINNED_SOURCE_KINDS: frozenset[SourceKind] = frozenset(_QUERY_DATE_FIELDS)


def validate_supported_source_kinds(
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
) -> None:
    """Reject non-empty collections for source kinds the pinned 181f614275c2 generator never emits."""
    unsupported: list[str] = []
    for kind, docs in documents_by_kind.items():
        if not isinstance(kind, SourceKind):
            unsupported.append(repr(kind))
        elif kind not in SUPPORTED_PINNED_SOURCE_KINDS and bool(docs):
            unsupported.append(kind.value)
    if unsupported:
        raise SimulatedDataValidationError(
            "UNSUPPORTED_SOURCE_KIND",
            f"Unsupported simulated source kind(s) not produced by pinned generator {SEED_COMMIT[:12]}: "
            f"{', '.join(sorted(unsupported))}",
        )


def _native_safe_doc(document: dict[str, Any]) -> dict[str, Any]:
    """Apply native apps.data_platform.serialization.json_safe to a document."""
    safe = json_safe(document)
    if not isinstance(safe, dict):
        raise SimulatedDataValidationError(
            "INVALID_DOCUMENT", "Simulated source document must serialize to a JSON object"
        )
    return safe


def _native_id_text(value: Any) -> str:
    """Normalize an identifier via native json_safe before stringifying and stripping."""
    safe = json_safe(value)
    return str(safe or "").strip()


def _native_source_id(kind: SourceKind, document: dict[str, Any]) -> str:
    """Derive source_id from the native json_safe document, matching envelope_for_document."""
    return source_id_for_document(kind, _native_safe_doc(document))


class SimulatedDataValidationError(ValueError):
    """Fail-closed validation error for simulated data lineage, identity, or isolation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _parse_as_of(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise SimulatedDataValidationError(
                "INVALID_AS_OF", "as_of datetime must be timezone-aware"
            )
        return value.astimezone(UTC)
    text = str(value).strip()
    if not text:
        raise SimulatedDataValidationError("INVALID_AS_OF", "as_of must not be empty")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class SimulatedDatasetSpec:
    """Shared deterministic configuration for SIMULATED Forecast and SiteScore datasets."""

    profile_id: str
    dataset_version: str
    merchant_source_id: str
    store_count: int
    as_of: datetime
    devices_per_store: int = 2
    years_of_history: int = 3
    order_history_days: int = 180
    orders_per_store_per_day: int = 2
    seed: int = DEFAULT_SEED
    seed_commit: str = SEED_COMMIT
    label: str = SIMULATED_LABEL
    opening_start: date | None = None
    opening_end: date | None = None
    opening_baseline_count: int | None = None
    order_days_after_opening: int | None = None
    order_step_days: int = 1
    site_driven_demand: bool = False
    requires_extended_generator_ref: str | None = None

    def __post_init__(self) -> None:
        if self.label != SIMULATED_LABEL:
            raise SimulatedDataValidationError(
                "NON_SIMULATED_LABEL",
                f"SimulatedDatasetSpec requires label={SIMULATED_LABEL!r}, got {self.label!r}",
            )
        for field_name in ("profile_id", "dataset_version", "merchant_source_id", "seed_commit"):
            raw = getattr(self, field_name)
            normalized = raw.strip() if isinstance(raw, str) else ""
            if not normalized:
                raise SimulatedDataValidationError(
                    "INVALID_DATASET_SPEC", f"{field_name} must be non-empty"
                )
            object.__setattr__(self, field_name, normalized)
        if self.requires_extended_generator_ref is not None:
            raw_ref = self.requires_extended_generator_ref
            normalized_ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
            if not normalized_ref:
                raise SimulatedDataValidationError(
                    "INVALID_DATASET_SPEC", "requires_extended_generator_ref must be non-empty when set"
                )
            object.__setattr__(self, "requires_extended_generator_ref", normalized_ref)
        for count_name in (
            "store_count",
            "devices_per_store",
            "years_of_history",
            "order_history_days",
            "orders_per_store_per_day",
            "order_step_days",
        ):
            if int(getattr(self, count_name)) <= 0:
                raise SimulatedDataValidationError(
                    "INVALID_DATASET_SPEC", f"{count_name} must be positive"
                )
        for optional_count_name in ("opening_baseline_count", "order_days_after_opening"):
            optional_val = getattr(self, optional_count_name)
            if optional_val is not None and int(optional_val) <= 0:
                raise SimulatedDataValidationError(
                    "INVALID_DATASET_SPEC", f"{optional_count_name} must be positive when set"
                )
        if self.as_of.tzinfo is None:
            raise SimulatedDataValidationError(
                "INVALID_AS_OF", "as_of datetime must be timezone-aware"
            )
        object.__setattr__(self, "as_of", self.as_of.astimezone(UTC))
        if (
            self.opening_start is not None
            and self.opening_end is not None
            and self.opening_start > self.opening_end
        ):
            raise SimulatedDataValidationError(
                "INVALID_DATASET_SPEC", "opening_start must not exceed opening_end"
            )

    @property
    def tenant_id(self) -> uuid.UUID:
        return tenant_id_for_merchant(self.merchant_source_id)

    @property
    def brand_id(self) -> uuid.UUID:
        return brand_id_for_merchant(self.merchant_source_id)

    def unsupported_pinned_generator_fields(self) -> tuple[str, ...]:
        """Return extended generator fields that the pinned 181f614275c2 SyntheticConfig cannot realize."""
        unsupported: list[str] = []
        if self.opening_start is not None:
            unsupported.append("opening_start")
        if self.opening_end is not None:
            unsupported.append("opening_end")
        if self.opening_baseline_count is not None:
            unsupported.append("opening_baseline_count")
        if self.order_days_after_opening is not None:
            unsupported.append("order_days_after_opening")
        if self.order_step_days != 1:
            unsupported.append("order_step_days")
        if self.site_driven_demand:
            unsupported.append("site_driven_demand")
        if self.requires_extended_generator_ref is not None:
            unsupported.append("requires_extended_generator_ref")
        return tuple(unsupported)

    @property
    def is_comparison_only(self) -> bool:
        return bool(self.unsupported_pinned_generator_fields())

    def require_pinned_generator_compatible(self) -> None:
        """Refuse materializing or claiming pinned 181f614275c2 parameters for comparison-only specs."""
        unsupported = self.unsupported_pinned_generator_fields()
        if unsupported:
            ref = (
                f" (requires {self.requires_extended_generator_ref})"
                if self.requires_extended_generator_ref
                else ""
            )
            raise SimulatedDataValidationError(
                "COMPARISON_ONLY_SPEC",
                f"SimulatedDatasetSpec {self.profile_id!r} is comparison-only{ref}; "
                f"pinned generator {SEED_COMMIT[:12]} cannot realize {', '.join(unsupported)}",
            )

    def to_synthetic_config_kwargs(self) -> dict[str, Any]:
        """Return exact kwargs accepted by the pinned 181f614275c2 SyntheticConfig."""
        self.require_pinned_generator_compatible()
        return {
            "merchant_source_id": self.merchant_source_id,
            "store_count": self.store_count,
            "devices_per_store": self.devices_per_store,
            "years_of_history": self.years_of_history,
            "as_of": self.as_of,
            "order_history_days": self.order_history_days,
            "orders_per_store_per_day": self.orders_per_store_per_day,
            "seed": self.seed,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "profile_id": self.profile_id,
            "dataset_version": self.dataset_version,
            "merchant_source_id": self.merchant_source_id,
            "tenant_id": str(self.tenant_id),
            "brand_id": str(self.brand_id),
            "store_count": self.store_count,
            "devices_per_store": self.devices_per_store,
            "years_of_history": self.years_of_history,
            "as_of": self.as_of.isoformat(),
            "order_history_days": self.order_history_days,
            "orders_per_store_per_day": self.orders_per_store_per_day,
            "seed": self.seed,
            "seed_commit": self.seed_commit,
            "comparison_only": self.is_comparison_only,
            "opening_start": self.opening_start.isoformat() if self.opening_start else None,
            "opening_end": self.opening_end.isoformat() if self.opening_end else None,
            "opening_baseline_count": self.opening_baseline_count,
            "order_days_after_opening": self.order_days_after_opening,
            "order_step_days": self.order_step_days,
            "site_driven_demand": self.site_driven_demand,
            "requires_extended_generator_ref": self.requires_extended_generator_ref,
        }

    def config_sha256(self) -> str:
        return sha256_json(self.to_dict())


def forecast_simulated_spec(
    *,
    as_of: datetime | str = DEFAULT_AS_OF,
    store_count: int = 10,
    order_history_days: int = 180,
    seed: int = DEFAULT_SEED,
    dataset_version: str = "sim-unified-v1",
) -> SimulatedDatasetSpec:
    """Build the canonical Forecast 10-store SIMULATED configuration."""
    return SimulatedDatasetSpec(
        profile_id="forecast_10_store_backfill",
        dataset_version=dataset_version,
        merchant_source_id=FORECAST_MERCHANT_ID,
        store_count=store_count,
        as_of=_parse_as_of(as_of),
        devices_per_store=2,
        years_of_history=3,
        order_history_days=order_history_days,
        orders_per_store_per_day=2,
        seed=seed,
    )


def sitescore_1899_simulated_spec(
    *,
    as_of: datetime | str = "2026-10-14T00:00:00+00:00",
    store_count: int = 360,
    seed: int = DEFAULT_SEED,
    dataset_version: str = "sim-unified-v1",
) -> SimulatedDatasetSpec:
    """Build the comparison-only PR #1899 SiteScore 360-store spec (cannot materialize via 181f614275c2)."""
    return SimulatedDatasetSpec(
        profile_id="sitescore_360_store_1899",
        dataset_version=dataset_version,
        merchant_source_id=SITESCORE_MERCHANT_ID,
        store_count=store_count,
        as_of=_parse_as_of(as_of),
        devices_per_store=2,
        years_of_history=3,
        order_history_days=298,
        orders_per_store_per_day=1,
        seed=seed,
        opening_start=date(2025, 12, 20),
        opening_end=date(2026, 7, 15),
        opening_baseline_count=280,
        order_days_after_opening=90,
        order_step_days=14,
        site_driven_demand=True,
        requires_extended_generator_ref="#1899@6d0e0d9f1",
    )


def expected_store_source_ids(merchant_source_id: str, store_count: int) -> list[str]:
    """Return deterministic synthetic place source IDs emitted for a merchant."""
    return [f"{merchant_source_id}-STORE-{index + 1:03d}" for index in range(store_count)]


def build_store_inventory(
    merchant_source_id: str,
    place_source_ids: Sequence[str],
) -> list[dict[str, str]]:
    """Derive deterministic tenant and canonical store UUID inventory without forced pairing."""
    tenant_id = str(tenant_id_for_merchant(merchant_source_id))
    normalized_ids: set[str] = set()
    for raw_place_id in place_source_ids:
        place_id = _native_id_text(raw_place_id)
        if not place_id:
            raise SimulatedDataValidationError(
                "INVALID_STORE_ID", "place_source_id must be non-empty"
            )
        if place_id in normalized_ids:
            raise SimulatedDataValidationError(
                "DUPLICATE_STORE_ID", f"Duplicate place_source_id: {place_id!r}"
            )
        normalized_ids.add(place_id)
    entries = [
        {
            "label": SIMULATED_LABEL,
            "merchant_source_id": merchant_source_id,
            "tenant_id": tenant_id,
            "source_store_id": place_id,
            "store_id": str(store_id_for_place(place_id)),
        }
        for place_id in sorted(normalized_ids)
    ]
    return entries


def content_addressed_opening_snapshot_id(
    merchant_source_id: str,
    records: Sequence[dict[str, Any]],
) -> uuid.UUID:
    """Derive #1899's opening UUID from source rows, excluding the derived ID."""
    for row in records:
        if not str(row.get("store_id") or "").strip():
            raise SimulatedDataValidationError(
                "INVALID_OPENING_RECORD", "opening record requires non-empty store_id"
            )
    source_rows = [{k: v for k, v in row.items() if k != "snapshot_id"} for row in records]
    ordered = sorted(source_rows, key=lambda row: str(row["store_id"]))
    payload = json.dumps(ordered, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"odayplus/simulated-store-opening/{merchant_source_id}/{digest}"
    )


_PENDING_OPENING_SNAPSHOT_ID = uuid.UUID(int=0)


def validate_simulated_opening_records(
    merchant_source_id: str,
    records: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Validate simulated store-opening authority records via canonical store_opening rules."""
    if not records:
        raise SimulatedDataValidationError(
            "INVALID_OPENING_RECORD", "opening batch must not be empty"
        )
    expected_tenant = tenant_id_for_merchant(merchant_source_id)
    has_any_snapshot = any(row.get("snapshot_id") for row in records)
    seen_stores: set[uuid.UUID] = set()
    snapshot_ids: set[uuid.UUID] = set()

    for row in records:
        candidate = (
            row
            if has_any_snapshot
            else {**row, "snapshot_id": str(_PENDING_OPENING_SNAPSHOT_ID)}
        )
        auth = validate_store_opening_record(
            candidate,
            approved_sources={_OPENING_SOURCE_ID},
        )
        if auth.authority_type != _OPENING_AUTHORITY_TYPE:
            raise SimulatedDataValidationError(
                "NON_SIMULATED_OPENING_AUTHORITY",
                f"Expected authority_type={_OPENING_AUTHORITY_TYPE!r}, got {auth.authority_type!r}",
            )
        if auth.tenant_id != expected_tenant:
            raise SimulatedDataValidationError(
                "TENANT_OWNERSHIP_MISMATCH",
                f"Opening record tenant {str(auth.tenant_id)!r} != {str(expected_tenant)!r}",
            )
        if auth.store_id in seen_stores:
            raise SimulatedDataValidationError(
                "DUPLICATE_OPENING_STORE",
                f"Duplicate store_id in opening batch: {auth.store_id}",
            )
        seen_stores.add(auth.store_id)
        if has_any_snapshot:
            snapshot_ids.add(auth.snapshot_id)

    if has_any_snapshot:
        if len(snapshot_ids) != 1:
            raise UnauthoritativeStoreOpeningError(
                "Conflicting snapshot_id values within simulated opening batch"
            )
        snapshot_id = next(iter(snapshot_ids))
        expected_snapshot = content_addressed_opening_snapshot_id(merchant_source_id, records)
        if snapshot_id != expected_snapshot:
            raise UnauthoritativeStoreOpeningError(
                "Simulated opening snapshot_id does not match content"
            )
    else:
        snapshot_id = content_addressed_opening_snapshot_id(merchant_source_id, records)

    # Legacy v1 replay remains with StoreOpeningBackfillEngine and its captured
    # membership/bytes checks; this helper validates content-addressed batches only.
    source_rows = [{k: v for k, v in row.items() if k != "snapshot_id"} for row in records]
    ordered = sorted(source_rows, key=lambda row: str(row["store_id"]))
    payload = json.dumps(ordered, sort_keys=True).encode("utf-8")
    return {
        "label": SIMULATED_LABEL,
        "merchant_source_id": merchant_source_id,
        "tenant_id": str(expected_tenant),
        "snapshot_id": str(snapshot_id),
        "record_count": len(ordered),
        "content_sha256": hashlib.sha256(payload).hexdigest(),
    }


def compare_store_populations(
    left_spec: SimulatedDatasetSpec,
    left_place_ids: Sequence[str],
    right_spec: SimulatedDatasetSpec,
    right_place_ids: Sequence[str],
    *,
    allow_forced_pairing: bool = False,
    require_complete_populations: bool = False,
) -> dict[str, Any]:
    """Compare two SIMULATED store populations and explain exact mappable vs non-mappable basis."""
    if allow_forced_pairing:
        raise SimulatedDataValidationError(
            "FORCED_PAIRING_FORBIDDEN",
            "Forced cross-population store pairing is strictly forbidden",
        )
    left_inv = build_store_inventory(left_spec.merchant_source_id, left_place_ids)
    right_inv = build_store_inventory(right_spec.merchant_source_id, right_place_ids)
    left_complete = len(left_inv) > 0 and len(left_inv) == left_spec.store_count
    right_complete = len(right_inv) > 0 and len(right_inv) == right_spec.store_count
    populations_complete = left_complete and right_complete
    if require_complete_populations:
        if not left_complete:
            raise SimulatedDataValidationError(
                "COMPARISON_STORE_COUNT_MISMATCH",
                f"Left comparison population {left_spec.merchant_source_id!r} requires "
                f"{left_spec.store_count} stores, got {len(left_inv)}",
            )
        if not right_complete:
            raise SimulatedDataValidationError(
                "COMPARISON_STORE_COUNT_MISMATCH",
                f"Right comparison population {right_spec.merchant_source_id!r} requires "
                f"{right_spec.store_count} stores, got {len(right_inv)}",
            )

    left_exact = {(row["tenant_id"], row["source_store_id"], row["store_id"]): row for row in left_inv}
    right_exact = {(row["tenant_id"], row["source_store_id"], row["store_id"]): row for row in right_inv}

    mappable_keys = sorted(set(left_exact) & set(right_exact))
    mappable_stores = [left_exact[key] for key in mappable_keys]

    left_by_source = {row["source_store_id"]: row for row in left_inv}
    right_by_source = {row["source_store_id"]: row for row in right_inv}
    left_by_canonical = {row["store_id"]: row for row in left_inv}
    right_by_canonical = {row["store_id"]: row for row in right_inv}

    overlapping_source_ids = sorted(set(left_by_source) & set(right_by_source))
    overlapping_canonical_ids = sorted(set(left_by_canonical) & set(right_by_canonical))

    conflicts: list[dict[str, str]] = []
    for source_id in overlapping_source_ids:
        if left_by_source[source_id]["tenant_id"] != right_by_source[source_id]["tenant_id"]:
            conflicts.append(
                {
                    "conflict_type": "CROSS_TENANT_SAME_SOURCE_ID",
                    "source_store_id": source_id,
                    "left_tenant_id": left_by_source[source_id]["tenant_id"],
                    "right_tenant_id": right_by_source[source_id]["tenant_id"],
                }
            )
    for store_id in overlapping_canonical_ids:
        if left_by_canonical[store_id]["tenant_id"] != right_by_canonical[store_id]["tenant_id"]:
            conflicts.append(
                {
                    "conflict_type": "STORE_ID_TENANT_CONFLICT",
                    "store_id": store_id,
                    "left_tenant_id": left_by_canonical[store_id]["tenant_id"],
                    "right_tenant_id": right_by_canonical[store_id]["tenant_id"],
                }
            )

    non_mappable_reasons: list[str] = []
    if left_spec.tenant_id != right_spec.tenant_id:
        non_mappable_reasons.append("DIFFERENT_TENANT_IDENTITY")
    if conflicts:
        non_mappable_reasons.append("CROSS_TENANT_IDENTITY_CONFLICT")
    if not left_inv or not right_inv:
        non_mappable_reasons.append("EMPTY_STORE_POPULATION")
    if not populations_complete:
        non_mappable_reasons.append("INCOMPLETE_STORE_POPULATION")
    disjointness_verified = (
        populations_complete
        and not overlapping_source_ids
        and not overlapping_canonical_ids
    )
    if disjointness_verified:
        non_mappable_reasons.append("DISJOINT_SOURCE_AND_CANONICAL_STORE_IDS")
    if (
        left_spec.as_of != right_spec.as_of
        or left_spec.site_driven_demand != right_spec.site_driven_demand
        or left_spec.opening_baseline_count != right_spec.opening_baseline_count
        or left_spec.order_step_days != right_spec.order_step_days
        or left_spec.requires_extended_generator_ref != right_spec.requires_extended_generator_ref
    ):
        non_mappable_reasons.append("DIFFERENT_AS_OF_AND_GENERATION_LAYOUT")
    if (left_spec.opening_baseline_count is not None) != (
        right_spec.opening_baseline_count is not None
    ):
        non_mappable_reasons.append("NO_SHARED_OPENING_SNAPSHOT")

    result: dict[str, Any] = {
        "label": SIMULATED_LABEL,
        "forced_pairing_forbidden": True,
        "populations_complete": populations_complete,
        "disjointness_verified": disjointness_verified,
        "left": {
            "profile_id": left_spec.profile_id,
            "dataset_version": left_spec.dataset_version,
            "seed": left_spec.seed,
            "comparison_only": left_spec.is_comparison_only,
            "config_sha256": left_spec.config_sha256(),
            "merchant_source_id": left_spec.merchant_source_id,
            "tenant_id": str(left_spec.tenant_id),
            "store_count": len(left_inv),
            "expected_store_count": left_spec.store_count,
            "population_complete": left_complete,
            "as_of": left_spec.as_of.isoformat(),
            "store_inventory_sha256": sha256_json(left_inv),
            "store_inventory": left_inv,
        },
        "right": {
            "profile_id": right_spec.profile_id,
            "dataset_version": right_spec.dataset_version,
            "seed": right_spec.seed,
            "comparison_only": right_spec.is_comparison_only,
            "config_sha256": right_spec.config_sha256(),
            "merchant_source_id": right_spec.merchant_source_id,
            "tenant_id": str(right_spec.tenant_id),
            "store_count": len(right_inv),
            "expected_store_count": right_spec.store_count,
            "population_complete": right_complete,
            "as_of": right_spec.as_of.isoformat(),
            "requires_extended_generator_ref": right_spec.requires_extended_generator_ref,
            "store_inventory_sha256": sha256_json(right_inv),
            "store_inventory": right_inv,
        },
        "mappable_stores": mappable_stores,
        "mappable_count": len(mappable_stores),
        "unmappable_left_count": len(left_inv) - len(mappable_stores),
        "unmappable_right_count": len(right_inv) - len(mappable_stores),
        "identity_conflicts": conflicts,
        "has_identity_conflict": bool(conflicts),
        "mappable_basis": (
            ["EXACT_TENANT_SOURCE_AND_CANONICAL_STORE_MATCH"] if mappable_stores else []
        ),
        "non_mappable_reasons": non_mappable_reasons,
    }
    result["comparison_sha256"] = sha256_json(result)
    return result


@dataclass(frozen=True)
class SimulatedScenarioEvent:
    """Replayable fault-injection or business scenario event isolated from orders."""

    scenario_id: str
    event_id: str
    event_type: str
    tenant_id: str
    store_id: str
    effective_from: datetime
    effective_until: datetime
    injected_at: datetime
    expected_observations: dict[str, Any]
    label: str = SIMULATED_LABEL
    isolation_channel: str = "scenario_injection"

    def __post_init__(self) -> None:
        if self.label != SIMULATED_LABEL:
            raise SimulatedDataValidationError(
                "NON_SIMULATED_LABEL",
                f"Scenario event must carry label={SIMULATED_LABEL!r}, got {self.label!r}",
            )
        if self.isolation_channel != "scenario_injection":
            raise SimulatedDataValidationError(
                "INVALID_SCENARIO_EVENT",
                "Scenario event must stay on isolation_channel='scenario_injection'",
            )
        if self.event_type not in ALLOWED_SCENARIO_EVENT_TYPES:
            raise SimulatedDataValidationError(
                "INVALID_SCENARIO_EVENT",
                f"Unsupported scenario event_type={self.event_type!r}",
            )
        for field_name in ("scenario_id", "event_id", "tenant_id", "store_id"):
            raw = getattr(self, field_name)
            normalized = raw.strip() if isinstance(raw, str) else ""
            if not normalized:
                raise SimulatedDataValidationError(
                    "INVALID_SCENARIO_EVENT", f"{field_name} is required"
                )
            object.__setattr__(self, field_name, normalized)
        if not isinstance(self.expected_observations, dict) or not self.expected_observations:
            raise SimulatedDataValidationError(
                "INVALID_SCENARIO_EVENT",
                "expected_observations must be a non-empty mapping",
            )
        object.__setattr__(self, "expected_observations", deepcopy(self.expected_observations))
        for dt_name in ("effective_from", "effective_until", "injected_at"):
            dt_value = getattr(self, dt_name)
            if not isinstance(dt_value, datetime) or dt_value.tzinfo is None:
                raise SimulatedDataValidationError(
                    "INVALID_SCENARIO_EVENT",
                    f"{dt_name} must be a timezone-aware datetime",
                )
            object.__setattr__(self, dt_name, dt_value.astimezone(UTC))
        if self.effective_until <= self.effective_from:
            raise SimulatedDataValidationError(
                "INVALID_SCENARIO_EVENT", "effective_until must be after effective_from"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "isolation_channel": self.isolation_channel,
            "scenario_id": self.scenario_id,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "effective_from": self.effective_from.isoformat(),
            "effective_until": self.effective_until.isoformat(),
            "injected_at": self.injected_at.isoformat(),
            "expected_observations": deepcopy(self.expected_observations),
        }

    def content_sha256(self) -> str:
        return sha256_json(self.to_dict())

    def source_snapshot_id(self) -> str:
        return str(
            snapshot_id_for_content(
                "scenario_event",
                f"{self.scenario_id}:{self.event_id}",
                self.content_sha256(),
            )
        )


def _scenario_event_identity(event: SimulatedScenarioEvent) -> tuple[str, str]:
    """Return canonical normalized (scenario_id, event_id) for identity, dedupe, and isolation checks."""
    return (
        str(event.scenario_id or "").strip(),
        str(event.event_id or "").strip(),
    )


def _scenario_event_markers(events: Sequence[SimulatedScenarioEvent]) -> frozenset[str]:
    """Collect normalized scenario and event identifiers for contamination/collision guards."""
    return frozenset(
        marker
        for evt in events
        for marker in _scenario_event_identity(evt)
        if marker
    )


def _validate_unique_scenario_event_keys(events: Sequence[SimulatedScenarioEvent]) -> None:
    """Fail closed when two scenario events share the same normalized (scenario_id, event_id)."""
    seen_keys: set[tuple[str, str]] = set()
    for event in sorted(events, key=_scenario_event_identity):
        key = _scenario_event_identity(event)
        if key in seen_keys:
            raise SimulatedDataValidationError(
                "DUPLICATE_SCENARIO_EVENT", f"Duplicate scenario event key: {key}"
            )
        seen_keys.add(key)


def default_simulated_scenario_events(
    spec: SimulatedDatasetSpec,
    place_source_ids: Sequence[str],
) -> list[SimulatedScenarioEvent]:
    """Build deterministic replayable outage, promotion, construction, and lease events."""
    ordered_places = sorted(set(place_source_ids))
    if not ordered_places:
        raise SimulatedDataValidationError(
            "INVALID_SCENARIO_EVENT", "At least one place_source_id is required for scenario events"
        )
    tenant = str(spec.tenant_id)
    as_of = spec.as_of
    templates = (
        (
            "SCN-OUTAGE-001",
            "EVT-OUTAGE-001",
            "outage",
            as_of - timedelta(days=45),
            as_of - timedelta(days=44),
            {
                "zero_revenue_reason": "DEVICE_OUTAGE",
                "affected_device_index": 0,
                "excluded_from_normal_baseline": True,
            },
        ),
        (
            "SCN-PROMO-001",
            "EVT-PROMO-001",
            "promotion",
            as_of - timedelta(days=30),
            as_of - timedelta(days=16),
            {
                "discount_percentage": 20,
                "expected_uplift_direction": "positive",
                "confounder_tag": "promotion",
            },
        ),
        (
            "SCN-CONSTRUCTION-001",
            "EVT-CONSTRUCTION-001",
            "construction",
            as_of - timedelta(days=20),
            as_of - timedelta(days=5),
            {
                "access_restriction": "road_lane_closure",
                "expected_footfall_impact": "negative",
                "confounder_tag": "construction",
            },
        ),
        (
            "SCN-LEASE-001",
            "EVT-LEASE-001",
            "lease",
            as_of - timedelta(days=10),
            as_of - timedelta(days=1),
            {
                "lease_action": "renewal_notice_window",
                "constraint_scope": "netplan_multiperiod",
                "simulated_only": True,
            },
        ),
    )
    events: list[SimulatedScenarioEvent] = []
    for idx, (scn_id, evt_id, evt_type, eff_from, eff_until, expected) in enumerate(templates):
        place_id = ordered_places[idx % len(ordered_places)]
        events.append(
            SimulatedScenarioEvent(
                scenario_id=scn_id,
                event_id=evt_id,
                event_type=evt_type,
                tenant_id=tenant,
                store_id=str(store_id_for_place(place_id)),
                effective_from=eff_from,
                effective_until=eff_until,
                injected_at=eff_from,
                expected_observations=expected,
            )
        )
    return events


def filter_point_in_time_events(
    events: Sequence[SimulatedScenarioEvent],
    as_of: datetime,
) -> tuple[list[SimulatedScenarioEvent], list[dict[str, Any]]]:
    """Exclude scenario events injected or taking effect after ``as_of``."""
    cutoff = _parse_as_of(as_of)
    admitted: list[SimulatedScenarioEvent] = []
    excluded: list[dict[str, Any]] = []
    for event in events:
        scenario_id, event_id = _scenario_event_identity(event)
        if event.injected_at > cutoff or event.effective_from > cutoff:
            excluded.append(
                {
                    "scenario_id": scenario_id,
                    "event_id": event_id,
                    "reason": "FUTURE_INFORMATION_EXCLUDED",
                    "injected_at": event.injected_at.isoformat(),
                    "effective_from": event.effective_from.isoformat(),
                    "as_of": cutoff.isoformat(),
                }
            )
            continue
        admitted.append(event)
    excluded.sort(key=lambda row: (row["scenario_id"], row["event_id"], sha256_json(row)))
    return admitted, excluded


def _find_nested_scenario_contamination(
    value: Any,
    *,
    forbidden_keys: frozenset[str],
    forbidden_values: frozenset[str],
    path: str = "",
    skip_top_level_value_keys: frozenset[str] = frozenset(),
) -> list[str]:
    """Recursively detect scenario keys, channel markers, or event IDs nested in order docs."""
    hits: list[str] = []
    if isinstance(value, dict):
        for raw_key, child in sorted(value.items(), key=lambda kv: str(kv[0])):
            key_str = str(raw_key)
            key_candidates = {key_str.strip()}
            if isinstance(raw_key, bytes):
                key_candidates.add(raw_key.hex().strip())
            child_path = f"{path}.{key_str}" if path else key_str
            if any(
                candidate in forbidden_keys
                or candidate == "scenario_injection"
                or candidate in forbidden_values
                for candidate in key_candidates
            ):
                hits.append(child_path)
            if path == "" and key_str in skip_top_level_value_keys:
                if isinstance(child, (dict, list, tuple, set, frozenset)):
                    hits.extend(
                        _find_nested_scenario_contamination(
                            child,
                            forbidden_keys=forbidden_keys,
                            forbidden_values=forbidden_values,
                            path=child_path,
                        )
                    )
                elif (isinstance(child, str) and child.strip() == "scenario_injection") or (
                    _native_id_text(child) == "scenario_injection"
                ):
                    hits.append(f"{child_path}={_native_id_text(child)!r}")
                continue
            hits.extend(
                _find_nested_scenario_contamination(
                    child,
                    forbidden_keys=forbidden_keys,
                    forbidden_values=forbidden_values,
                    path=child_path,
                )
            )
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(
                _find_nested_scenario_contamination(
                    item,
                    forbidden_keys=forbidden_keys,
                    forbidden_values=forbidden_values,
                    path=f"{path}[{idx}]",
                )
            )
    elif isinstance(value, (set, frozenset)):
        for item in sorted(value, key=str):
            hits.extend(
                _find_nested_scenario_contamination(
                    item,
                    forbidden_keys=forbidden_keys,
                    forbidden_values=forbidden_values,
                    path=f"{path}[]",
                )
            )
    elif isinstance(value, bytes):
        for candidate in (value.hex().strip(), str(value).strip()):
            if candidate == "scenario_injection" or candidate in forbidden_values:
                hits.append(f"{path}={candidate!r}")
    elif isinstance(value, str):
        normalized = value.strip()
        if normalized == "scenario_injection" or normalized in forbidden_values:
            hits.append(f"{path}={normalized!r}")
    return hits


def validate_operational_order_isolation(
    orders: Sequence[dict[str, Any]],
    events: Sequence[SimulatedScenarioEvent] = (),
) -> set[str]:
    """Ensure operational orders carry no top-level or nested scenario markers and return order IDs."""
    event_markers = _scenario_event_markers(events)
    order_ids: set[str] = set()
    for doc in orders:
        safe_doc = _native_safe_doc(doc)
        hits = list(
            dict.fromkeys(
                [
                    *_find_nested_scenario_contamination(
                        doc,
                        forbidden_keys=SCENARIO_CONTAMINATION_KEYS,
                        forbidden_values=event_markers,
                        skip_top_level_value_keys=_ORDER_TOP_LEVEL_ID_KEYS,
                    ),
                    *_find_nested_scenario_contamination(
                        safe_doc,
                        forbidden_keys=SCENARIO_CONTAMINATION_KEYS,
                        forbidden_values=event_markers,
                        skip_top_level_value_keys=_ORDER_TOP_LEVEL_ID_KEYS,
                    ),
                ]
            )
        )
        if hits:
            raise SimulatedDataValidationError(
                "SCENARIO_CONTAMINATION_IN_ORDERS",
                f"Operational order {safe_doc.get('_id')!r} carries scenario contamination at {hits}",
            )
        for key in ("_id", "id", "orderId", "transactionId"):
            value = str(safe_doc.get(key) or "").strip()
            if value:
                order_ids.add(value)
        order_sid = source_id_for_document(SourceKind.ORDERS, safe_doc)
        order_ids.add(order_sid)
        tx_key = _canonical_transaction_key(SourceKind.ORDERS, safe_doc, order_sid)
        order_ids.add(tx_key)
        order_ids.add(str(transaction_id_for_source(tx_key)))
    return order_ids


def validate_and_separate_scenario_events(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    events: Sequence[SimulatedScenarioEvent],
    *,
    allow_future_events: bool = False,
    guard_events: Sequence[SimulatedScenarioEvent] | None = None,
) -> dict[str, Any]:
    """Ensure scenario events remain isolated from operational transactions and replay deterministically."""
    spec.require_pinned_generator_compatible()
    validate_supported_source_kinds(documents_by_kind)
    orders = documents_by_kind.get(SourceKind.ORDERS, [])
    isolation_events: list[SimulatedScenarioEvent] = (
        list(events) if guard_events is None else [*events, *guard_events]
    )
    if guard_events is not None:
        _validate_unique_scenario_event_keys(guard_events)
    order_ids = validate_operational_order_isolation(orders, isolation_events)

    for event in sorted(isolation_events, key=_scenario_event_identity):
        scenario_id, event_id = _scenario_event_identity(event)
        if event_id in order_ids or scenario_id in order_ids:
            raise SimulatedDataValidationError(
                "SCENARIO_ORDER_ID_COLLISION",
                f"Scenario event {scenario_id}:{event_id!r} collides with operational order ID",
            )

    expected_tenant = str(spec.tenant_id)
    valid_store_ids = {
        str(store_id_for_place(_native_source_id(SourceKind.PLACE, doc)))
        for doc in documents_by_kind.get(SourceKind.PLACE, [])
    }

    _validate_unique_scenario_event_keys(events)
    serialized_events: list[dict[str, Any]] = []
    ordered_events = sorted(events, key=_scenario_event_identity)
    for event in ordered_events:
        scenario_id, event_id = _scenario_event_identity(event)
        event_tenant = str(event.tenant_id or "").strip()
        event_store = str(event.store_id or "").strip()
        if event_tenant != expected_tenant or event_store not in valid_store_ids:
            raise SimulatedDataValidationError(
                "SCENARIO_TENANT_OR_STORE_MISMATCH",
                f"Scenario event {event_id!r} does not belong to {expected_tenant!r}",
            )
        if not allow_future_events and (
            event.injected_at > spec.as_of or event.effective_from > spec.as_of
        ):
            raise SimulatedDataValidationError(
                "FUTURE_INFORMATION_LEAKAGE",
                f"Scenario event {event_id!r} crosses as_of={spec.as_of.isoformat()}",
            )
        payload = event.to_dict()
        payload["content_sha256"] = event.content_sha256()
        payload["source_snapshot_id"] = event.source_snapshot_id()
        serialized_events.append(payload)

    return {
        "label": SIMULATED_LABEL,
        "isolation_channel": "scenario_injection",
        "excluded_from_operational_transactions": True,
        "event_count": len(serialized_events),
        "event_types_present": sorted({evt["event_type"] for evt in serialized_events}),
        "scenario_content_sha256": sha256_json(serialized_events),
        "events": serialized_events,
    }


def _operational_document_timestamps(
    kind: SourceKind,
    doc: dict[str, Any],
) -> list[tuple[str, datetime]]:
    safe_doc = _native_safe_doc(doc)
    # Native source.py resolves AI_REVENUE_STATS.source_updated_at from updatedAt,
    # then falls back to date before createdAt. When updatedAt is absent, date must
    # also obey as_of; when updatedAt is present, issuance metadata proves pre-cutoff.
    if kind is SourceKind.AI_REVENUE_STATS:
        has_updated_at = bool(str(safe_doc.get("updatedAt") or "").strip())
        fields: tuple[str, ...] = (
            ("createdAt", "updatedAt") if has_updated_at else ("createdAt", "updatedAt", "date")
        )
    else:
        fields = _QUERY_DATE_FIELDS.get(kind, ("createdAt", "updatedAt"))
    timestamps: list[tuple[str, datetime]] = []
    for field_name in fields:
        raw = safe_doc.get(field_name)
        if raw is not None and raw != "":
            timestamps.append((field_name, parse_datetime(raw, field_name=f"{kind.value}.{field_name}")))
    return timestamps


def filter_point_in_time_documents(
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    as_of: datetime,
) -> tuple[dict[SourceKind, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Exclude documents whose operational timestamps exceed ``as_of``."""
    validate_supported_source_kinds(documents_by_kind)
    cutoff = _parse_as_of(as_of)
    admitted: dict[SourceKind, list[dict[str, Any]]] = {}
    excluded: list[dict[str, Any]] = []
    for kind in sorted(documents_by_kind, key=lambda item: item.value):
        if kind not in SUPPORTED_PINNED_SOURCE_KINDS:
            continue
        docs = documents_by_kind[kind]
        kept: list[dict[str, Any]] = []
        for doc in docs:
            future_fields = [
                (name, dt.isoformat())
                for name, dt in _operational_document_timestamps(kind, doc)
                if dt > cutoff
            ]
            if future_fields:
                excluded.append(
                    {
                        "source_kind": kind.value,
                        "source_id": _native_source_id(kind, doc),
                        "reason": "FUTURE_INFORMATION_EXCLUDED",
                        "fields": dict(sorted(future_fields)),
                        "as_of": cutoff.isoformat(),
                    }
                )
                continue
            kept.append(doc)
        if kept:
            admitted[kind] = kept
    excluded.sort(key=lambda row: (row["source_kind"], row["source_id"], sha256_json(row)))
    return admitted, excluded


def validate_no_future_leakage(
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    as_of: datetime,
) -> None:
    """Fail closed if any operational document contains timestamps after ``as_of``."""
    _, excluded = filter_point_in_time_documents(documents_by_kind, as_of)
    if excluded:
        sample = excluded[0]
        raise SimulatedDataValidationError(
            "FUTURE_INFORMATION_LEAKAGE",
            f"Found {len(excluded)} future-dated operational documents beyond {as_of.isoformat()} "
            f"(first: {sample['source_kind']}:{sample['source_id']})",
        )


def _extract_ref(
    value: Any,
    *,
    kind: SourceKind | None = None,
    sid: str | None = None,
    field_name: str = "ref",
) -> str:
    safe_value = json_safe(value)
    if isinstance(safe_value, dict):
        has_under = "_id" in safe_value
        has_id = "id" in safe_value
        under_val = str(safe_value.get("_id") or "").strip() if has_under else ""
        id_val = str(safe_value.get("id") or "").strip() if has_id else ""
        context = (
            f"{kind.value} {sid!r} {field_name}"
            if kind is not None and sid is not None
            else field_name
        )
        if has_under and not under_val:
            raise SimulatedDataValidationError(
                "IDENTITY_FIELD_CONFLICT",
                f"{context} has empty '_id'",
            )
        if has_id and not id_val:
            raise SimulatedDataValidationError(
                "IDENTITY_FIELD_CONFLICT",
                f"{context} has empty 'id'",
            )
        if has_under and has_id and under_val != id_val:
            raise SimulatedDataValidationError(
                "IDENTITY_FIELD_CONFLICT",
                f"{context} has conflicting _id ({under_val!r}) and id ({id_val!r})",
            )
        return under_val or id_val
    return str(safe_value or "").strip()


def _extract_consistent_field_ref(
    kind: SourceKind,
    sid: str,
    doc: dict[str, Any],
    primary_key: str,
    alt_key: str,
) -> str:
    has_primary = primary_key in doc
    has_alt = alt_key in doc
    primary_ref = (
        _extract_ref(doc.get(primary_key), kind=kind, sid=sid, field_name=primary_key)
        if has_primary
        else ""
    )
    alt_ref = (
        _extract_ref(doc.get(alt_key), kind=kind, sid=sid, field_name=alt_key)
        if has_alt
        else ""
    )
    if has_primary and not primary_ref:
        raise SimulatedDataValidationError(
            "IDENTITY_FIELD_CONFLICT",
            f"{kind.value} {sid!r} has empty {primary_key!r}",
        )
    if has_alt and not alt_ref:
        raise SimulatedDataValidationError(
            "IDENTITY_FIELD_CONFLICT",
            f"{kind.value} {sid!r} has empty {alt_key!r}",
        )
    if has_primary and has_alt and primary_ref != alt_ref:
        raise SimulatedDataValidationError(
            "IDENTITY_FIELD_CONFLICT",
            f"{kind.value} {sid!r} has conflicting {primary_key} ({primary_ref!r}) "
            f"and {alt_key} ({alt_ref!r})",
        )
    return primary_ref or alt_ref


def validate_source_identities(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    *,
    allow_foreign_order_mongo_ids: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Validate unique source IDs, canonical transaction IDs, and single-tenant ownership."""
    spec.require_pinned_generator_compatible()
    validate_supported_source_kinds(documents_by_kind)
    normalized_foreign_mongo_ids = frozenset(
        _native_id_text(value) for value in allow_foreign_order_mongo_ids if _native_id_text(value)
    )
    safe_docs_by_kind = {
        kind: [_native_safe_doc(doc) for doc in docs]
        for kind, docs in documents_by_kind.items()
        if kind in SUPPORTED_PINNED_SOURCE_KINDS
    }
    per_kind_counts: dict[str, int] = {}
    merchant_ids: set[str] = set()
    place_ids: set[str] = set()
    device_ids: set[str] = set()
    device_place_by_id: dict[str, str] = {}

    for kind, docs in safe_docs_by_kind.items():
        seen_mongo_ids: set[str] = set()
        seen_source_ids: set[str] = set()
        seen_store_uuids: set[str] = set()
        seen_machine_uuids: set[str] = set()
        for doc in docs:
            mongo_id = str(doc.get("_id") or "").strip()
            if not mongo_id:
                raise SimulatedDataValidationError(
                    "MISSING_MONGO_ID",
                    f"{kind.value} document is missing non-empty _id",
                )
            if "id" in doc:
                raw_id = str(doc.get("id") or "").strip()
                if not raw_id or mongo_id != raw_id:
                    raise SimulatedDataValidationError(
                        "IDENTITY_FIELD_CONFLICT",
                        f"{kind.value} {mongo_id!r} has conflicting _id ({mongo_id!r}) "
                        f"and id ({raw_id!r})",
                    )
            sid = source_id_for_document(kind, doc)
            if sid in seen_source_ids:
                raise SimulatedDataValidationError(
                    "DUPLICATE_SOURCE_ID",
                    f"Duplicate source_id {sid!r} in collection {kind.value}",
                )
            seen_source_ids.add(sid)
            if mongo_id in seen_mongo_ids:
                raise SimulatedDataValidationError(
                    "DUPLICATE_MONGO_ID",
                    f"Duplicate Mongo _id {mongo_id!r} in collection {kind.value}",
                )
            seen_mongo_ids.add(mongo_id)
            if kind is SourceKind.MERCHANT:
                if sid != spec.merchant_source_id:
                    raise SimulatedDataValidationError(
                        "TENANT_OWNERSHIP_MISMATCH",
                        f"Merchant {sid!r} != expected {spec.merchant_source_id!r}",
                    )
                merchant_ids.add(sid)
            else:
                merchant_ref = _extract_consistent_field_ref(
                    kind, sid, doc, "merchant", "merchantId"
                )
                if merchant_ref != spec.merchant_source_id:
                    if not (
                        kind is SourceKind.ORDERS
                        and mongo_id in normalized_foreign_mongo_ids
                        and bool(merchant_ref)
                    ):
                        raise SimulatedDataValidationError(
                            "TENANT_OWNERSHIP_MISMATCH",
                            f"{kind.value} {sid!r} references merchant {merchant_ref!r} != {spec.merchant_source_id!r}",
                        )
            if kind is SourceKind.PLACE:
                store_uuid = str(store_id_for_place(sid))
                if store_uuid in seen_store_uuids:
                    raise SimulatedDataValidationError(
                        "DUPLICATE_CANONICAL_STORE_ID",
                        f"Duplicate canonical store_id {store_uuid} for place {sid!r}",
                    )
                seen_store_uuids.add(store_uuid)
                place_ids.add(sid)
            elif kind is SourceKind.DEVICE:
                machine_uuid = str(machine_id_for_device(sid))
                if machine_uuid in seen_machine_uuids:
                    raise SimulatedDataValidationError(
                        "DUPLICATE_CANONICAL_DEVICE_ID",
                        f"Duplicate canonical machine_id {machine_uuid} for device {sid!r}",
                    )
                seen_machine_uuids.add(machine_uuid)
                device_ids.add(sid)
        per_kind_counts[kind.value] = len(docs)

    has_non_merchant_docs = any(
        kind is not SourceKind.MERCHANT and bool(docs)
        for kind, docs in safe_docs_by_kind.items()
    )
    if has_non_merchant_docs and spec.merchant_source_id not in merchant_ids:
        raise SimulatedDataValidationError(
            "MISSING_MERCHANT_REFERENCE",
            f"Merchant {spec.merchant_source_id!r} is missing from admitted documents",
        )

    for device in safe_docs_by_kind.get(SourceKind.DEVICE, []):
        device_sid = source_id_for_document(SourceKind.DEVICE, device)
        place_ref = _extract_consistent_field_ref(
            SourceKind.DEVICE, device_sid, device, "place", "placeId"
        )
        if not place_ref or place_ref not in place_ids:
            raise SimulatedDataValidationError(
                "ORPHAN_STORE_REFERENCE",
                f"Device {device_sid!r} references unknown or unadmitted place {place_ref!r}",
            )
        device_place_by_id[device_sid] = place_ref

    seen_tx_ids: set[str] = set()
    for order in safe_docs_by_kind.get(SourceKind.ORDERS, []):
        order_sid = source_id_for_document(SourceKind.ORDERS, order)
        order_key = _canonical_transaction_key(SourceKind.ORDERS, order, order_sid)
        tx_uuid = str(transaction_id_for_source(order_key))
        if tx_uuid in seen_tx_ids:
            raise SimulatedDataValidationError(
                "DUPLICATE_TRANSACTION_ID",
                f"Duplicate canonical transaction UUID {tx_uuid} for order {order_key!r}",
            )
        seen_tx_ids.add(tx_uuid)
        place_ref = _extract_consistent_field_ref(
            SourceKind.ORDERS, order_sid, order, "place", "placeId"
        )
        if not place_ref or place_ref not in place_ids:
            raise SimulatedDataValidationError(
                "ORPHAN_STORE_REFERENCE",
                f"Order {order_key!r} references unknown or unadmitted place {place_ref!r}",
            )
        if "device" in order or "deviceId" in order:
            device_ref = _extract_consistent_field_ref(
                SourceKind.ORDERS, order_sid, order, "device", "deviceId"
            )
            if device_ref not in device_ids:
                raise SimulatedDataValidationError(
                    "ORPHAN_DEVICE_REFERENCE",
                    f"Order {order_key!r} references unknown or unadmitted device {device_ref!r}",
                )
            if device_place_by_id[device_ref] != place_ref:
                raise SimulatedDataValidationError(
                    "DEVICE_STORE_MISMATCH",
                    f"Order {order_key!r} device {device_ref!r} belongs to "
                    f"{device_place_by_id[device_ref]!r}, not {place_ref!r}",
                )

    for required_place_kind in (
        SourceKind.DEVICE_DAILY_STATISTICS,
        SourceKind.AI_REVENUE_STATS,
        SourceKind.DEVICE_LOG,
    ):
        for doc in safe_docs_by_kind.get(required_place_kind, []):
            doc_sid = source_id_for_document(required_place_kind, doc)
            place_ref = _extract_consistent_field_ref(
                required_place_kind, doc_sid, doc, "place", "placeId"
            )
            if not place_ref or place_ref not in place_ids:
                raise SimulatedDataValidationError(
                    "ORPHAN_STORE_REFERENCE",
                    f"{required_place_kind.value} {doc_sid!r} references unknown or unadmitted place {place_ref!r}",
                )
            if required_place_kind in (SourceKind.DEVICE_DAILY_STATISTICS, SourceKind.DEVICE_LOG):
                device_ref = _extract_consistent_field_ref(
                    required_place_kind, doc_sid, doc, "device", "deviceId"
                )
                if device_ref not in device_ids:
                    raise SimulatedDataValidationError(
                        "ORPHAN_DEVICE_REFERENCE",
                        f"{required_place_kind.value} {doc_sid!r} references unknown or unadmitted device {device_ref!r}",
                    )
                if device_place_by_id[device_ref] != place_ref:
                    raise SimulatedDataValidationError(
                        "DEVICE_STORE_MISMATCH",
                        f"{required_place_kind.value} {doc_sid!r} device {device_ref!r} belongs to "
                        f"{device_place_by_id[device_ref]!r}, not {place_ref!r}",
                    )

    for optional_place_kind in (SourceKind.CAMPAIGN, SourceKind.PROMOTIONS, SourceKind.MEMBER):
        for doc in safe_docs_by_kind.get(optional_place_kind, []):
            if "place" in doc or "placeId" in doc:
                doc_sid = source_id_for_document(optional_place_kind, doc)
                place_ref = _extract_consistent_field_ref(
                    optional_place_kind, doc_sid, doc, "place", "placeId"
                )
                if not place_ref or place_ref not in place_ids:
                    raise SimulatedDataValidationError(
                        "ORPHAN_STORE_REFERENCE",
                        f"{optional_place_kind.value} {doc_sid!r} references unknown or unadmitted place {place_ref!r}",
                    )

    if len(place_ids) != spec.store_count:
        raise SimulatedDataValidationError(
            "MISSING_REQUIRED_STORE_POPULATION",
            f"Expected {spec.store_count} admitted stores, found {len(place_ids)}",
        )

    return {
        "label": SIMULATED_LABEL,
        "tenant_id": str(spec.tenant_id),
        "merchant_source_id": spec.merchant_source_id,
        "store_count": len(place_ids),
        "device_count": len(device_ids),
        "distinct_transactions": len(seen_tx_ids),
        "per_kind_counts": dict(sorted(per_kind_counts.items())),
    }


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True, text=True).stdout


def _load_generator(scratch: Path) -> tuple[Any, Any, dict[str, str]]:
    scratch.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    modules: dict[str, Any] = {}
    for relative in GENERATOR_FILES:
        try:
            text = _git("show", f"{SEED_COMMIT}:{relative}")
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"Unable to load pinned generator file {relative!r} at {SEED_COMMIT}; "
                "ensure pinned seed commit history is fetched locally."
            ) from exc
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        expected = EXPECTED_GENERATOR_SHA256[relative]
        if digest != expected:
            raise ValueError(
                f"Pinned generator sha256 mismatch for {relative}: expected {expected}, got {digest}"
            )
        target = scratch / Path(relative).name
        target.write_text(text, encoding="utf-8")
        digests[relative] = digest
        name = "product_ops.data_platform." + target.stem
        spec = importlib.util.spec_from_file_location(name, target)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not create module spec for {target}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        modules[target.stem] = module
    return modules["synthetic_source"], modules["seed_sample_mongo"], digests


def _coerce_query_dates(kind: SourceKind, document: dict[str, Any]) -> dict[str, Any]:
    out = dict(document)
    for field_name in _QUERY_DATE_FIELDS.get(kind, ()):
        value = out.get(field_name)
        if isinstance(value, datetime) or (isinstance(value, str) and value.strip()):
            out[field_name] = parse_datetime(value, field_name=f"{kind.value}.{field_name}")
        elif isinstance(value, date):
            out[field_name] = parse_datetime(
                json_safe(value), field_name=f"{kind.value}.{field_name}"
            )
    return out


def _normalize_simulated_documents(
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
) -> dict[SourceKind, list[dict[str, Any]]]:
    """Normalize query/envelope timestamp fields once at entry so manifest and replay share identical snapshots."""
    validate_supported_source_kinds(documents_by_kind)
    return {
        kind: [_coerce_query_dates(kind, doc) for doc in docs]
        for kind, docs in documents_by_kind.items()
        if kind in SUPPORTED_PINNED_SOURCE_KINDS
    }


def _project_simulated_documents(
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
) -> dict[SourceKind, list[dict[str, Any]]]:
    """Apply the native Mongo field contract to manifest and reconciliation inputs."""
    return {
        kind: list(_Collection(docs).find({}, SOURCE_PROJECTIONS[kind]))
        for kind, docs in documents_by_kind.items()
    }


class _Collection:
    """Evaluates MongoSource's own query; no predicate is re-derived here."""

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        seen_ids: set[str] = set()
        for doc in documents:
            mongo_id = _native_id_text(doc.get("_id"))
            if not mongo_id:
                raise SimulatedDataValidationError(
                    "MISSING_MONGO_ID", "Mongo document is missing non-empty _id"
                )
            if mongo_id in seen_ids:
                raise SimulatedDataValidationError(
                    "DUPLICATE_MONGO_ID", f"Duplicate Mongo _id {mongo_id!r} in collection"
                )
            seen_ids.add(mongo_id)
        self.documents = sorted(documents, key=lambda d: _native_id_text(d["_id"]))
        self.queries = 0

    @classmethod
    def _match(cls, document: dict[str, Any], query: dict[str, Any]) -> bool:
        for key, condition in query.items():
            if key == "$and":
                if not all(cls._match(document, part) for part in condition):
                    return False
            elif key == "$or":
                if not any(cls._match(document, part) for part in condition):
                    return False
            else:
                value = document.get(key)
                if value is None:
                    return False
                if key == "_id":
                    value = str(json_safe(value))
                for operator, bound in condition.items():
                    bound = str(json_safe(bound)) if key == "_id" else bound
                    ok = {"$gte": value >= bound, "$lt": value < bound, "$gt": value > bound}[operator]
                    if not ok:
                        return False
        return True

    def find(self, query: dict[str, Any], projection: Any = None, **_: Any) -> _Cursor:
        self.queries += 1
        matched = [d for d in self.documents if self._match(d, query)]
        if projection:
            # MongoSource uses inclusion projections. _id is included by default.
            fields = {key for key, enabled in projection.items() if enabled}
            if projection.get("_id", 1):
                fields.add("_id")
            matched = [{key: value for key, value in doc.items() if key in fields} for doc in matched]
        return _Cursor(matched)


class _Cursor:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents

    def sort(self, *_: Any) -> _Cursor:
        return self

    def limit(self, count: int) -> _Cursor:
        self.documents = self.documents[:count]
        return self

    def batch_size(self, _: int) -> _Cursor:
        return self

    def __iter__(self):
        return iter([dict(d) for d in self.documents])

    def close(self) -> None:
        return None


class _Database(dict):
    client = SimpleNamespace(start_session=lambda **_: nullcontext())


class _Client:
    """Minimal installer/query client over one psycopg connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    @contextmanager
    def transaction(self):
        with self.connection.transaction():
            yield self

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.connection.execute(sql.replace("?", "%s"), params)

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = self.connection.execute(sql.replace("?", "%s"), params)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


class _StrictLineageCanonicalStore(MappingLookup):
    """In-memory canonical store enforcing PsycopgCanonicalStore lineage and tenant invariants."""

    def __init__(self) -> None:
        self.merchants: dict[str, MerchantIdentity] = {}
        self.places: dict[str, StoreIdentity] = {}
        self.place_geographies: dict[str, dict[str, Any]] = {}
        self.place_geography_history: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.devices: dict[str, MachineIdentity] = {}
        self.transactions: dict[uuid.UUID, dict[str, Any]] = {}
        self.raw_loaded: dict[str, list[tuple[str, str]]] = {}
        self.checkpoints: dict[tuple[SourceKind, str], str] = {}
        self.run_valid: dict[str, list[str]] = {}
        self.run_quarantine: dict[str, dict[str, str]] = {}
        self.lineage_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.canonical_owners: dict[tuple[str, str], uuid.UUID] = {}
        self.completed_runs: list[str] = []
        self.run_partition_complete: dict[str, bool] = {}
        self.run_reference_snapshot_ids: dict[str, tuple[uuid.UUID, ...] | None] = {}

    def require_merchant(self, source_merchant_id: str) -> MerchantIdentity:
        try:
            return self.merchants[source_merchant_id]
        except KeyError as exc:
            raise MissingMappingError(
                QuarantineReason.MISSING_MERCHANT_MAPPING,
                f"Missing merchant mapping for {source_merchant_id}",
            ) from exc

    def require_place(self, source_place_id: str) -> StoreIdentity:
        try:
            return self.places[source_place_id]
        except KeyError as exc:
            raise MissingMappingError(
                QuarantineReason.MISSING_PLACE_MAPPING,
                f"Missing place mapping for {source_place_id}",
            ) from exc

    def require_device(self, source_device_id: str) -> MachineIdentity:
        try:
            return self.devices[source_device_id]
        except KeyError as exc:
            raise MissingMappingError(
                QuarantineReason.MISSING_DEVICE_MAPPING,
                f"Missing device mapping for {source_device_id}",
            ) from exc

    def install(self) -> None:
        return None

    def load_raw(self, kind: SourceKind, envelopes: Sequence[SourceEnvelope]) -> RawLoadResult:
        for env in envelopes:
            self.raw_loaded.setdefault(env.run_id, []).append(
                (env.source_snapshot_id, env.content_sha256)
            )
        return RawLoadResult(kind, len(envelopes), ("strict-memory-raw",))

    def begin_run(
        self,
        run_id: str,
        source_kind: SourceKind,
        partition_key: str,
        resumed_from: str | None,
        started_at: datetime,
        *,
        window: BackfillWindow | None = None,
    ) -> None:
        del source_kind, partition_key, resumed_from, started_at, window
        self.run_valid[run_id] = []
        self.run_quarantine[run_id] = {}

    def _record_lineage(
        self,
        envelope: SourceEnvelope,
        tenant_id: uuid.UUID,
        canonical_table: str,
        canonical_id: uuid.UUID,
    ) -> None:
        owner_key = (canonical_table, str(canonical_id))
        prior_owner = self.canonical_owners.get(owner_key)
        if prior_owner is not None and prior_owner != tenant_id:
            raise ValueError(
                f"Canonical identity conflict across tenants for {canonical_table}:{canonical_id}"
            )
        self.canonical_owners[owner_key] = tenant_id

        lineage_key = (envelope.source_snapshot_id, canonical_table, str(canonical_id))
        existing = self.lineage_by_key.get(lineage_key)
        if existing is not None:
            if (
                existing["source_kind"] != envelope.source_kind.value
                or existing["source_id"] != envelope.source_id
                or existing["content_sha256"] != envelope.content_sha256
                or existing["tenant_id"] != str(tenant_id)
            ):
                raise ValueError(
                    f"Lineage snapshot conflict for {envelope.source_snapshot_id}"
                )
            return
        self.lineage_by_key[lineage_key] = {
            "source_snapshot_id": envelope.source_snapshot_id,
            "source_kind": envelope.source_kind.value,
            "source_id": envelope.source_id,
            "content_sha256": envelope.content_sha256,
            "tenant_id": str(tenant_id),
            "canonical_table": canonical_table,
            "canonical_id": str(canonical_id),
            "run_id": envelope.run_id,
        }

    def apply_batch(
        self,
        source_kind: SourceKind,
        envelopes: Sequence[SourceEnvelope],
        *,
        partition_key: str,
    ) -> ProjectionBatchResult:
        del partition_key
        valid: list[str] = []
        reasons: dict[str, int] = {}
        for envelope in envelopes:
            try:
                if source_kind is SourceKind.MERCHANT:
                    proj = project_merchant(envelope)
                    self.merchants[proj.source_id] = MerchantIdentity(
                        proj.source_id, proj.tenant_id, proj.brand_id
                    )
                    self._record_lineage(envelope, proj.tenant_id, "core.tenants", proj.tenant_id)
                elif source_kind is SourceKind.PLACE:
                    proj = project_place(envelope, self)
                    self.places[proj.source_id] = StoreIdentity(
                        proj.source_id,
                        proj.source_merchant_id,
                        proj.tenant_id,
                        proj.brand_id,
                        proj.store_id,
                    )
                    geography_version = {
                        "tenant_id": str(proj.tenant_id),
                        "store_id": str(proj.store_id),
                        "source_store_id": proj.source_id,
                        "h3_res_9": proj.h3_res_9,
                        "latitude": float(proj.latitude) if proj.latitude is not None else None,
                        "longitude": float(proj.longitude) if proj.longitude is not None else None,
                        "city": proj.city,
                        "district": proj.district,
                        "source_snapshot_id": envelope.source_snapshot_id,
                        "valid_from": proj.effective_from.astimezone(UTC).isoformat(),
                    }
                    self.place_geographies[str(proj.store_id)] = geography_version
                    history = self.place_geography_history[str(proj.store_id)]
                    if all(
                        v["source_snapshot_id"] != envelope.source_snapshot_id for v in history
                    ):
                        history.append(dict(geography_version))
                    self._record_lineage(envelope, proj.tenant_id, "core.stores", proj.store_id)
                elif source_kind is SourceKind.DEVICE:
                    proj = project_device(envelope, self)
                    self.devices[proj.source_id] = MachineIdentity(
                        proj.source_id, proj.tenant_id, proj.store_id, proj.machine_id
                    )
                    self._record_lineage(envelope, proj.tenant_id, "core.machines", proj.machine_id)
                elif source_kind is SourceKind.ORDERS:
                    proj = project_transaction(envelope, self)
                    self._record_lineage(
                        envelope, proj.tenant_id, "core.transactions", proj.transaction_id
                    )
                    self.transactions[proj.transaction_id] = {
                        "tenant_id": str(proj.tenant_id),
                        "store_id": str(proj.store_id),
                        "source_id": proj.source_id,
                        "status": proj.transaction_status,
                        "gross_amount": str(proj.gross_amount),
                        "net_amount": str(proj.net_amount),
                        "currency": proj.currency,
                        "utc_date": proj.event_time.astimezone(UTC).date().isoformat(),
                        "event_time": proj.event_time.isoformat(),
                        "observation_time": proj.observation_time.isoformat(),
                        "source_snapshot_id": envelope.source_snapshot_id,
                    }
                else:
                    raise AssertionError(f"Unsupported source kind in reconciler: {source_kind}")
            except SourceContractError as exc:
                reason = exc.reason_code.value
                reasons[reason] = reasons.get(reason, 0) + 1
                self.run_quarantine[envelope.run_id][envelope.source_snapshot_id] = reason
                continue
            checksum = f"{envelope.source_snapshot_id}:{envelope.content_sha256}"
            valid.append(checksum)
            self.run_valid[envelope.run_id].append(checksum)
        return ProjectionBatchResult(tuple(valid), reasons)

    def get_checkpoint(
        self,
        source_kind: SourceKind,
        partition_key: str,
        *,
        window: BackfillWindow | None = None,
    ) -> str | None:
        del window
        return self.checkpoints.get((source_kind, partition_key))

    def record_checkpoint(
        self,
        source_kind: SourceKind,
        partition_key: str,
        envelope: SourceEnvelope,
        processed_count: int,
    ) -> None:
        del processed_count
        self.checkpoints[(source_kind, partition_key)] = str(envelope.source_document["_id"])

    def reconcile(
        self,
        run_id: str,
        source_kind: SourceKind,
        source_count: int,
        source_checksum: str,
        valid_checksum: str,
    ) -> ReconciliationResult:
        raw_rows = self.raw_loaded.get(run_id, [])
        quarantined = self.run_quarantine.get(run_id, {})
        matched_checksums: list[str] = []
        matched_snapshot_ids: list[str] = []
        for snap_id, content_sha in raw_rows:
            if snap_id in quarantined:
                continue
            has_lineage = any(
                row["source_snapshot_id"] == snap_id
                and row["source_kind"] == source_kind.value
                and row["content_sha256"] == content_sha
                for row in self.lineage_by_key.values()
            )
            if has_lineage:
                matched_checksums.append(f"{snap_id}:{content_sha}")
                matched_snapshot_ids.append(snap_id)

        raw_checksum = aggregate_checksum([f"{snap}:{sha}" for snap, sha in raw_rows])
        canonical_checksum = aggregate_checksum(matched_checksums)
        reason_counts: dict[str, int] = {}
        for reason in quarantined.values():
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        reference_ids = (
            tuple(sorted({uuid.UUID(snap_id) for snap_id in matched_snapshot_ids}))
            if source_kind in REFERENCE_SNAPSHOT_SOURCE_KINDS
            else None
        )
        return ReconciliationResult(
            source_total=source_count,
            valid_loaded=len(self.run_valid.get(run_id, [])),
            quarantined_count=len(quarantined),
            raw_count=len(raw_rows),
            canonical_count=len(matched_checksums),
            source_checksum=source_checksum,
            raw_checksum=raw_checksum,
            valid_checksum=valid_checksum,
            canonical_checksum=canonical_checksum,
            quarantine_reason_counts=reason_counts,
            reference_snapshot_ids=reference_ids,
        )

    def complete_run(
        self,
        run_id: str,
        *,
        final_cursor: str | None = None,
        processed_count: int = 0,
        reconciliation: ReconciliationResult | None = None,
        partition_complete: bool = False,
        finished_at: datetime | None = None,
        **_: Any,
    ) -> None:
        del final_cursor, finished_at
        self.run_partition_complete[run_id] = bool(partition_complete)
        reference_ids = (
            reconciliation.reference_snapshot_ids if reconciliation is not None else None
        )
        if not (
            partition_complete
            and reconciliation is not None
            and reconciliation.reconciled
            and not reconciliation.quarantined_count
            and reference_ids is not None
            and len(reference_ids) == processed_count == reconciliation.valid_loaded
        ):
            reference_ids = None
        self.run_reference_snapshot_ids[run_id] = reference_ids
        self.completed_runs.append(run_id)

    def fail_run(self, *_: Any, **__: Any) -> None:
        return None


def _run_backfill_pass(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    store: _StrictLineageCanonicalStore,
    *,
    resume: bool,
) -> dict[str, Any]:
    config = DataPlaneConfig(
        mongo_uri="mongodb+srv://simulated@approved.example/fongniao_prod",
        postgres_dsn="postgresql://simulated@sql.example/oday",
        batch_size=5000,
        max_records_per_run=250_000,
    )
    coerced = {
        kind: [_coerce_query_dates(kind, doc) for doc in documents_by_kind.get(kind, [])]
        for kind in (*REFERENCE_KINDS, SourceKind.ORDERS)
    }
    database = _Database({kind.value: _Collection(docs) for kind, docs in coerced.items()})
    runner = DataPlaneRunner(
        config,
        source=MongoSource(config, database=database),
        raw_loader=SimpleNamespace(load=store.load_raw),
        canonical_store=store,
    )

    ref_window = BackfillWindow(
        spec.as_of - timedelta(days=1),
        spec.as_of,
        f"{(spec.as_of - timedelta(days=1)).date().isoformat()}__{spec.as_of.date().isoformat()}",
    )
    reference_runs: dict[str, dict[str, Any]] = {}
    reference_checksums: list[tuple[str, str, str, str]] = []
    reference_quarantine_counter: Counter[str] = Counter()
    for kind in REFERENCE_KINDS:
        source_count = len(coerced[kind])
        if source_count:
            summary = runner.run_partition(kind, ref_window, resume=resume)
            if summary.status != "SUCCEEDED":
                raise SimulatedDataValidationError(
                    "RECONCILIATION_FAILED", f"Reference run failed for {kind.value}"
                )
            ref_reasons = dict(summary.reconciliation.quarantine_reason_counts)
            reference_quarantine_counter.update(ref_reasons)
            reference_runs[kind.value] = {
                "source_count": source_count,
                "status": summary.status,
                "processed_count": summary.processed_count,
                "valid_loaded": summary.reconciliation.valid_loaded,
                "canonical_count": summary.reconciliation.canonical_count,
                "quarantined_count": summary.reconciliation.quarantined_count,
                "quarantine_reason_counts": ref_reasons,
                "partition_complete": store.run_partition_complete.get(summary.run_id, False),
                "reference_snapshot_sealed": (
                    store.run_reference_snapshot_ids.get(summary.run_id) is not None
                ),
            }
            reference_checksums.append(
                (
                    kind.value,
                    summary.partition_key,
                    summary.reconciliation.source_checksum,
                    summary.reconciliation.canonical_checksum,
                )
            )
        else:
            reference_runs[kind.value] = {
                "source_count": 0,
                "status": "EMPTY",
                "processed_count": 0,
                "valid_loaded": 0,
                "canonical_count": 0,
                "quarantined_count": 0,
                "quarantine_reason_counts": {},
                "partition_complete": False,
                "reference_snapshot_sealed": False,
            }

    orders = coerced[SourceKind.ORDERS]
    order_summaries = []
    if orders:
        order_days = sorted({_taipei_day(o["createdAt"]) for o in orders})
        cursor_day = order_days[0]
        last_day = order_days[-1] + timedelta(days=1)
        while cursor_day <= last_day:
            summary = runner.run_partition(
                SourceKind.ORDERS,
                BackfillWindow.for_orders_business_day(cursor_day),
                resume=resume,
            )
            order_summaries.append(summary)
            cursor_day += timedelta(days=1)

    order_quarantine_counter = sum(
        (Counter(s.reconciliation.quarantine_reason_counts) for s in order_summaries),
        Counter(),
    )
    reference_quarantined_count = sum(
        info["quarantined_count"] for info in reference_runs.values()
    )
    order_quarantined_count = sum(
        s.reconciliation.quarantined_count for s in order_summaries
    )
    combined_quarantine_counter = reference_quarantine_counter + order_quarantine_counter
    orders_all_partition_complete = all(
        store.run_partition_complete.get(s.run_id, False) for s in order_summaries
    )

    return {
        "reference_runs": reference_runs,
        "reference_checksums": reference_checksums,
        "reference_quarantined_count": reference_quarantined_count,
        "order_quarantined_count": order_quarantined_count,
        "order_runs_count": len(order_summaries),
        "order_statuses": dict(Counter(s.status for s in order_summaries)),
        "orders_all_partition_complete": orders_all_partition_complete,
        "processed_total": sum(s.processed_count for s in order_summaries),
        "quarantined_count": reference_quarantined_count + order_quarantined_count,
        "quarantine_reason_counts": dict(combined_quarantine_counter),
        "order_checksums": [
            (s.partition_key, s.reconciliation.source_checksum, s.reconciliation.canonical_checksum)
            for s in order_summaries
        ],
    }


def prepare_point_in_time_simulated_inputs(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
    *,
    filter_future: bool = False,
) -> tuple[
    dict[SourceKind, list[dict[str, Any]]],
    list[SimulatedScenarioEvent],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Normalize timestamps and enforce or filter point-in-time boundaries once for manifest, reconciliation, and replay."""
    spec.require_pinned_generator_compatible()
    _validate_unique_scenario_event_keys(scenario_events)
    normalized_docs = _normalize_simulated_documents(documents_by_kind)
    if filter_future:
        effective_docs, excluded_docs = filter_point_in_time_documents(
            normalized_docs, spec.as_of
        )
        effective_events, excluded_events = filter_point_in_time_events(
            scenario_events, spec.as_of
        )
        return effective_docs, effective_events, excluded_docs, excluded_events

    validate_no_future_leakage(normalized_docs, spec.as_of)
    _, future_events = filter_point_in_time_events(scenario_events, spec.as_of)
    if future_events:
        sample = future_events[0]
        raise SimulatedDataValidationError(
            "FUTURE_INFORMATION_LEAKAGE",
            f"Found {len(future_events)} future-dated scenario events beyond {spec.as_of.isoformat()} "
            f"(first: {sample['scenario_id']}:{sample['event_id']})",
        )
    return normalized_docs, list(scenario_events), [], []


@dataclass(frozen=True)
class SimulatedBatchCanonicalProof:
    """Canonical daily revenue, lineage, period, and geography proof for one batch."""

    tenant_id: str
    first_utc_order_date: date | None
    last_utc_order_date: date | None
    settled_utc_dates: frozenset[date]
    order_snapshot_set_checksum: str
    daily_revenue_proof_sha256: str
    daily_ledger: Mapping[tuple[str, date], Mapping[str, Any]]
    place_geographies: Mapping[str, Mapping[str, Any]]
    orders_per_kind_sha256: str = ""
    place_per_kind_sha256: str = ""
    place_snapshot_set_checksum: str = ""
    place_geography_proof_sha256: str = ""
    daily_ledger_sha256: str = ""


def _per_kind_lineage_sha256(entries: Sequence[Mapping[str, Any]]) -> str:
    """Compute the same content digest format as manifest['per_kind_sha256'][kind]."""
    normalized = sorted(
        (
            {
                "source_id": str(entry["source_id"]),
                "source_snapshot_id": str(entry["source_snapshot_id"]),
                "content_sha256": str(entry["content_sha256"]),
            }
            for entry in entries
        ),
        key=lambda item: (item["source_id"], item["source_snapshot_id"]),
    )
    return sha256_json(normalized)


def _normalize_place_geography_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    lat = entry.get("latitude")
    lon = entry.get("longitude")
    raw_valid_from = entry.get("valid_from")
    return {
        "tenant_id": str(entry["tenant_id"]),
        "store_id": str(entry["store_id"]),
        "h3_res_9": entry.get("h3_res_9"),
        "latitude": round(float(lat), 6) if lat is not None else None,
        "longitude": round(float(lon), 6) if lon is not None else None,
        "city": entry.get("city"),
        "district": entry.get("district"),
        "source_snapshot_id": str(entry["source_snapshot_id"])
        if entry.get("source_snapshot_id") is not None
        else None,
        "valid_from": _coerce_utc_datetime(raw_valid_from, field_name="valid_from").isoformat()
        if raw_valid_from not in (None, "")
        else None,
    }


def _compute_place_geography_proof_sha256(
    place_geographies: Mapping[str, Mapping[str, Any]],
) -> str:
    entries = [
        _normalize_place_geography_entry(geo)
        for _, geo in sorted(place_geographies.items(), key=lambda item: str(item[0]))
    ]
    return sha256_json(entries)


def _compute_settled_utc_dates_sha256(
    settled_utc_dates: Iterable[date | str],
) -> str:
    normalized = sorted({_coerce_date(d).isoformat() for d in settled_utc_dates})
    return sha256_json(normalized)


def _compute_reconciliation_core_sha256(
    *,
    first_utc_order_date: str | None,
    last_utc_order_date: str | None,
    settled_utc_dates_sha256: str,
    daily_revenue_proof_sha256: str,
    place_geography_proof_sha256: str,
    snapshot_set_checksum_by_kind: Mapping[str, Any],
    per_kind_sha256: Mapping[str, Any],
) -> str:
    return sha256_json(
        {
            "first_utc_order_date": first_utc_order_date,
            "last_utc_order_date": last_utc_order_date,
            "settled_utc_dates_sha256": settled_utc_dates_sha256,
            "daily_revenue_proof_sha256": daily_revenue_proof_sha256,
            "place_geography_proof_sha256": place_geography_proof_sha256,
            "snapshot_set_checksum_by_kind": dict(snapshot_set_checksum_by_kind),
            "per_kind_sha256": dict(per_kind_sha256),
        }
    )


# The one field list for the canonical daily ledger. ``_build_canonical_daily_ledger``
# emits exactly these fields, both ledger digests are generated from this list, and the
# HeatZone / transaction-volume admission reads ledger entries only through
# ``_daily_ledger_admission_view`` (which reads only these fields).
CANONICAL_DAILY_LEDGER_FIELDS: tuple[str, ...] = (
    "daily_net_revenue",
    "revenue_transaction_count",
    "source_snapshot_ids",
    "h3_res_9",
    "h3_valid_from",
    "max_event_time",
    "max_observation_time",
)
# Fields recording when the canonical run observed the source. They differ between two
# real backfills of the same content, so they are bound to that run's canonical readback
# receipt (``daily_ledger_sha256``) instead of the deterministic manifest version.
CANONICAL_DAILY_LEDGER_RUN_CLOCK_FIELDS: frozenset[str] = frozenset({"max_observation_time"})
CANONICAL_DAILY_LEDGER_CONTENT_FIELDS: tuple[str, ...] = tuple(
    name for name in CANONICAL_DAILY_LEDGER_FIELDS
    if name not in CANONICAL_DAILY_LEDGER_RUN_CLOCK_FIELDS
)
_DAILY_LEDGER_TIME_FIELDS = frozenset({"h3_valid_from", "max_event_time", "max_observation_time"})


def _normalize_daily_ledger_field(name: str, value: Any) -> Any:
    if value is None or value == "":
        return None
    try:
        if name == "daily_net_revenue":
            return round(float(value), 6)
        if name == "revenue_transaction_count":
            if isinstance(value, bool):
                raise TypeError("bool is not a transaction count")
            return int(value)
        if name == "source_snapshot_ids":
            return aggregate_checksum(sorted(str(s) for s in value))
        if name in _DAILY_LEDGER_TIME_FIELDS:
            return _coerce_utc_datetime(value, field_name=name).isoformat()
        if name == "h3_res_9":
            return str(value)
    except (SimulatedDataValidationError, TypeError, ValueError):
        # Malformed values still change the digest instead of collapsing to None.
        return f"unparsed:{value!r}"
    raise AssertionError(f"daily ledger field {name!r} is not in CANONICAL_DAILY_LEDGER_FIELDS")


def _daily_ledger_digest(
    daily_ledger: Mapping[tuple[str, date], Mapping[str, Any]],
    fields: Sequence[str],
) -> str:
    entries = [
        [
            store_id,
            day.isoformat(),
            *(_normalize_daily_ledger_field(name, entry.get(name)) for name in fields),
        ]
        for (store_id, day), entry in sorted(
            daily_ledger.items(), key=lambda item: (item[0][0], item[0][1])
        )
    ]
    return sha256_json({"fields": list(fields), "entries": entries})


def _compute_daily_revenue_proof_sha256(
    daily_ledger: Mapping[tuple[str, date], Mapping[str, Any]],
) -> str:
    """Deterministic content digest bound into the manifest version."""
    return _daily_ledger_digest(daily_ledger, CANONICAL_DAILY_LEDGER_CONTENT_FIELDS)


def _compute_daily_ledger_sha256(
    daily_ledger: Mapping[tuple[str, date], Mapping[str, Any]],
) -> str:
    """Digest of every ledger field, including run-observed clocks (canonical run receipt)."""
    return _daily_ledger_digest(daily_ledger, CANONICAL_DAILY_LEDGER_FIELDS)


def _daily_ledger_admission_view(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The only ledger read used by HeatZone and transaction-volume admission."""
    return {name: entry.get(name) for name in CANONICAL_DAILY_LEDGER_FIELDS}


def _effective_geography_at(
    versions: Sequence[Mapping[str, Any]], event_time: datetime
) -> Mapping[str, Any] | None:
    """Geography version in effect at ``event_time`` (valid_from <= event_time), as the
    HeatZone model-ready view selects it per transaction."""
    effective: Mapping[str, Any] | None = None
    for version in versions:
        valid_from = version.get("valid_from")
        if valid_from in (None, ""):
            continue
        if _coerce_utc_datetime(valid_from, field_name="valid_from") <= event_time:
            effective = version
        else:
            break
    return effective


def _build_canonical_daily_ledger(
    transactions: Iterable[Mapping[str, Any]],
    geography_history: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[tuple[str, date], dict[str, Any]]:
    """Aggregate canonical transactions into the daily ledger (one shared builder).

    ``transactions`` carry ``store_id``, ``utc_date``, ``event_time``,
    ``observation_time``, ``status``, ``currency``, ``net_amount`` and
    ``source_snapshot_id``. Each revenue transaction is attributed to the H3 cell of the
    geography version in effect at its own ``event_time``; a day whose revenue spans
    several versions, or precedes every version, keeps ``h3_res_9=None`` (unattributed,
    never guessed from the store's latest location).
    """
    ordered_history = {
        str(store_id): sorted(
            versions,
            key=lambda v: (
                _coerce_utc_datetime(v["valid_from"], field_name="valid_from")
                if v.get("valid_from") not in (None, "")
                else datetime.min.replace(tzinfo=UTC),
                str(v.get("source_snapshot_id") or ""),
            ),
        )
        for store_id, versions in geography_history.items()
    }
    revenue: dict[tuple[str, date], Decimal] = defaultdict(lambda: Decimal("0"))
    revenue_count: dict[tuple[str, date], int] = defaultdict(int)
    snapshots: dict[tuple[str, date], set[str]] = defaultdict(set)
    max_obs: dict[tuple[str, date], datetime] = {}
    max_event: dict[tuple[str, date], datetime] = {}
    cells: dict[tuple[str, date], set[tuple[str | None, str | None]]] = defaultdict(set)
    for txn in transactions:
        store_id = str(txn["store_id"])
        key = (store_id, _coerce_date(txn["utc_date"]))
        snapshots[key].add(str(txn["source_snapshot_id"]))
        obs_dt = _coerce_utc_datetime(txn["observation_time"], field_name="observation_time")
        if key not in max_obs or obs_dt > max_obs[key]:
            max_obs[key] = obs_dt
        if txn["status"] != "succeeded" or txn["currency"] != "TWD":
            continue
        revenue[key] += Decimal(str(txn["net_amount"]))
        revenue_count[key] += 1
        event_dt = _coerce_utc_datetime(txn["event_time"], field_name="event_time")
        if key not in max_event or event_dt > max_event[key]:
            max_event[key] = event_dt
        geo = _effective_geography_at(ordered_history.get(store_id, ()), event_dt)
        cells[key].add(
            (
                str(geo["h3_res_9"]) if geo is not None and geo.get("h3_res_9") else None,
                _coerce_utc_datetime(geo["valid_from"], field_name="valid_from").isoformat()
                if geo is not None
                else None,
            )
        )
    ledger: dict[tuple[str, date], dict[str, Any]] = {}
    for key, count in sorted(revenue_count.items()):
        if count <= 0:
            continue
        cell = next(iter(cells[key])) if len(cells[key]) == 1 else (None, None)
        h3_res_9, h3_valid_from = cell if cell[0] is not None else (None, None)
        entry = {
            "daily_net_revenue": float(revenue[key]),
            "revenue_transaction_count": int(count),
            "source_snapshot_ids": tuple(sorted(snapshots[key])),
            "h3_res_9": h3_res_9,
            "h3_valid_from": h3_valid_from,
            "max_event_time": max_event[key],
            "max_observation_time": max_obs[key],
        }
        assert tuple(entry) == CANONICAL_DAILY_LEDGER_FIELDS
        ledger[key] = entry
    return ledger


def _settled_utc_dates_for_taipei_order_days(order_days: Sequence[date]) -> frozenset[date]:
    if not order_days:
        return frozenset()
    first_day = min(order_days)
    last_day = max(order_days) + timedelta(days=1)
    win_start = datetime.combine(
        first_day, datetime.min.time(), tzinfo=ORDERS_BUSINESS_TIMEZONE
    ).astimezone(UTC)
    win_end = datetime.combine(
        last_day + timedelta(days=1), datetime.min.time(), tzinfo=ORDERS_BUSINESS_TIMEZONE
    ).astimezone(UTC)
    settled: set[date] = set()
    cursor = win_start.date()
    while cursor <= win_end.date():
        day_start = datetime.combine(cursor, datetime.min.time(), tzinfo=UTC)
        day_end = day_start + timedelta(days=1)
        if win_start <= day_start and day_end <= win_end:
            settled.add(cursor)
        cursor += timedelta(days=1)
    return frozenset(settled)


def _build_proof_from_strict_store(
    spec: SimulatedDatasetSpec,
    store: _StrictLineageCanonicalStore,
    *,
    order_snapshot_set_checksum: str,
    place_snapshot_set_checksum: str,
    settled_utc_dates: frozenset[date],
) -> SimulatedBatchCanonicalProof:
    expected_tenant = str(spec.tenant_id)
    tenant_transactions = [
        {
            "store_id": str(txn["store_id"]),
            "utc_date": txn["utc_date"],
            "event_time": txn["event_time"],
            "observation_time": txn["observation_time"],
            "status": txn["status"],
            "currency": txn["currency"],
            "net_amount": txn["net_amount"],
            "source_snapshot_id": txn["source_snapshot_id"],
        }
        for txn in store.transactions.values()
        if str(txn["tenant_id"]) == expected_tenant
    ]
    all_utc_dates = {date.fromisoformat(str(txn["utc_date"])) for txn in tenant_transactions}
    daily_ledger = _build_canonical_daily_ledger(
        tenant_transactions,
        {
            sid: [v for v in versions if str(v.get("tenant_id")) == expected_tenant]
            for sid, versions in store.place_geography_history.items()
        },
    )
    orders_lineage = [
        row
        for row in store.lineage_by_key.values()
        if row["source_kind"] == SourceKind.ORDERS.value and str(row["tenant_id"]) == expected_tenant
    ]
    place_lineage = [
        row
        for row in store.lineage_by_key.values()
        if row["source_kind"] == SourceKind.PLACE.value
        and row["canonical_table"] == "core.stores"
        and str(row["tenant_id"]) == expected_tenant
    ]
    place_geographies = {
        sid: dict(geo)
        for sid, geo in sorted(store.place_geographies.items())
        if str(geo.get("tenant_id")) == expected_tenant
    }
    return SimulatedBatchCanonicalProof(
        tenant_id=expected_tenant,
        first_utc_order_date=min(all_utc_dates) if all_utc_dates else None,
        last_utc_order_date=max(all_utc_dates) if all_utc_dates else None,
        settled_utc_dates=settled_utc_dates,
        order_snapshot_set_checksum=order_snapshot_set_checksum,
        daily_revenue_proof_sha256=_compute_daily_revenue_proof_sha256(daily_ledger),
        daily_ledger_sha256=_compute_daily_ledger_sha256(daily_ledger),
        daily_ledger=daily_ledger,
        place_geographies=place_geographies,
        orders_per_kind_sha256=_per_kind_lineage_sha256(orders_lineage),
        place_per_kind_sha256=_per_kind_lineage_sha256(place_lineage),
        place_snapshot_set_checksum=place_snapshot_set_checksum,
        place_geography_proof_sha256=_compute_place_geography_proof_sha256(place_geographies),
    )


def _reconcile_simulated_dataset_with_snapshots(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    *,
    replay: bool = True,
    extra_order_documents: Sequence[dict[str, Any]] = (),
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
    filter_future: bool = False,
    guard_scenario_events: Sequence[SimulatedScenarioEvent] | None = None,
    out_proof: dict[str, SimulatedBatchCanonicalProof] | None = None,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    spec.require_pinned_generator_compatible()
    all_scenario_events = tuple(scenario_events)
    _validate_unique_scenario_event_keys(all_scenario_events)
    normalized_docs = _normalize_simulated_documents(documents_by_kind)
    base_orders = list(normalized_docs.get(SourceKind.ORDERS, []))
    normalized_extra = [_coerce_query_dates(SourceKind.ORDERS, doc) for doc in extra_order_documents]
    combined_orders = [*base_orders, *normalized_extra]
    combined_docs = {**normalized_docs, SourceKind.ORDERS: combined_orders}

    base_mongo_ids = {
        _native_id_text(doc.get("_id"))
        for doc in base_orders
        if _native_id_text(doc.get("_id"))
    }
    extra_only_mongo_ids = frozenset(
        {
            _native_id_text(doc.get("_id"))
            for doc in normalized_extra
            if _native_id_text(doc.get("_id"))
        }
        - base_mongo_ids
    )

    if filter_future:
        effective_docs, excluded_docs = filter_point_in_time_documents(combined_docs, spec.as_of)
        effective_events, _ = filter_point_in_time_events(all_scenario_events, spec.as_of)
    else:
        validate_no_future_leakage(combined_docs, spec.as_of)
        effective_docs = combined_docs
        excluded_docs = []
        effective_events = list(all_scenario_events)

    isolation_guard_events = (
        all_scenario_events
        if guard_scenario_events is None
        else tuple(guard_scenario_events)
    )
    _validate_unique_scenario_event_keys(isolation_guard_events)

    # Validate pre-projection isolation and identities (including extra_order_documents),
    # then re-validate after native Mongo field projection.
    validate_operational_order_isolation(
        effective_docs.get(SourceKind.ORDERS, []), isolation_guard_events
    )
    validate_source_identities(
        spec,
        effective_docs,
        allow_foreign_order_mongo_ids=extra_only_mongo_ids,
    )
    if effective_events or isolation_guard_events:
        validate_and_separate_scenario_events(
            spec,
            effective_docs,
            effective_events,
            allow_future_events=False,
            guard_events=isolation_guard_events,
        )

    effective_docs = _project_simulated_documents(effective_docs)
    validate_operational_order_isolation(
        effective_docs.get(SourceKind.ORDERS, []), isolation_guard_events
    )
    validate_source_identities(
        spec,
        effective_docs,
        allow_foreign_order_mongo_ids=extra_only_mongo_ids,
    )
    if effective_events or isolation_guard_events:
        validate_and_separate_scenario_events(
            spec,
            effective_docs,
            effective_events,
            allow_future_events=False,
            guard_events=isolation_guard_events,
        )
    orders = list(effective_docs.get(SourceKind.ORDERS, []))

    store = _StrictLineageCanonicalStore()
    first = _run_backfill_pass(spec, effective_docs, store, resume=True)

    canonical_counts_by_kind = {
        SourceKind.MERCHANT: len(store.merchants),
        SourceKind.PLACE: len(store.places),
        SourceKind.DEVICE: len(store.devices),
    }
    reference_reconciliation: dict[str, dict[str, Any]] = {}
    for kind in REFERENCE_KINDS:
        run_info = first["reference_runs"][kind.value]
        source_count = run_info["source_count"]
        canonical_entities = canonical_counts_by_kind[kind]
        lineage_rows = [
            row for row in store.lineage_by_key.values() if row["source_kind"] == kind.value
        ]
        lineage_distinct_sources = len({row["source_id"] for row in lineage_rows})
        if source_count == 0:
            kind_reconciled = False
        else:
            kind_reconciled = (
                run_info["status"] == "SUCCEEDED"
                and run_info["partition_complete"] is True
                and (kind not in REFERENCE_SNAPSHOT_SOURCE_KINDS
                     or run_info["reference_snapshot_sealed"] is True)
                and run_info["quarantined_count"] == 0
                and run_info["processed_count"]
                == run_info["valid_loaded"]
                == run_info["canonical_count"]
                == canonical_entities
                == len(lineage_rows)
                == lineage_distinct_sources
                == source_count
            )
        reference_reconciliation[kind.value] = {
            **run_info,
            "canonical_entities": canonical_entities,
            "lineage_rows": len(lineage_rows),
            "lineage_distinct_sources": lineage_distinct_sources,
            "reconciled": kind_reconciled,
        }

    all_references_reconciled = all(
        entry["reconciled"] for entry in reference_reconciliation.values()
    )

    order_lineage = [
        row
        for row in store.lineage_by_key.values()
        if row["source_kind"] == SourceKind.ORDERS.value
    ]
    merchants_before = len(store.merchants)
    places_before = len(store.places)
    devices_before = len(store.devices)
    tx_count_before = len(store.transactions)
    lineage_before = {k: dict(v) for k, v in store.lineage_by_key.items()}

    distinct_sources = len({row["source_id"] for row in order_lineage})
    every_order_landed_once = (
        len(orders) == len(store.transactions) == len(order_lineage) == distinct_sources
        and first["quarantined_count"] == 0
        and all_references_reconciled
    )

    reference_replay_verified = False
    order_replay_verified = False
    order_replay_status = "NOT_REQUESTED"
    replay_verified = False
    replay_checksums_equal = False
    if replay:
        second = _run_backfill_pass(spec, effective_docs, store, resume=False)
        replay_checksums_equal = (
            first["reference_checksums"] == second["reference_checksums"]
            and first["order_checksums"] == second["order_checksums"]
        )
        second_refs_sealed = all(
            (kind not in REFERENCE_SNAPSHOT_SOURCE_KINDS or info["reference_snapshot_sealed"])
            and info["quarantined_count"] == 0
            and info["partition_complete"]
            and info["source_count"] > 0
            for kind in REFERENCE_KINDS
            for info in (second["reference_runs"][kind.value],)
        )
        reference_replay_verified = (
            first["reference_checksums"] == second["reference_checksums"]
            and all_references_reconciled
            and second_refs_sealed
            and second["reference_quarantined_count"] == 0
            and len(store.merchants) == merchants_before
            and len(store.places) == places_before
            and len(store.devices) == devices_before
            and store.lineage_by_key == lineage_before
        )
        order_replay_verified = (
            first["order_runs_count"] > 0
            and second["order_runs_count"] == first["order_runs_count"]
            and first["order_checksums"] == second["order_checksums"]
            and second["order_quarantined_count"] == 0
            and set(second["order_statuses"]) == {"SUCCEEDED"}
            and second["orders_all_partition_complete"]
            and every_order_landed_once
            and len(store.transactions) == tx_count_before
            and store.lineage_by_key == lineage_before
        )
        if first["order_runs_count"] == 0:
            order_replay_status = "NOT_RUN_NO_ORDERS"
        elif order_replay_verified:
            order_replay_status = "VERIFIED"
        else:
            order_replay_status = "FAILED"
        replay_verified = reference_replay_verified and order_replay_verified

    cross_day = sum(
        1
        for o in orders
        if _taipei_day(parse_datetime(o["createdAt"], field_name="orders.createdAt"))
        != _taipei_day(parse_datetime(o["updatedAt"], field_name="orders.updatedAt"))
    )
    reconciled = (
        all_references_reconciled
        and every_order_landed_once
        and first["quarantined_count"] == 0
        and (
            not orders
            or (
                set(first["order_statuses"]) == {"SUCCEEDED"}
                and first["orders_all_partition_complete"]
            )
        )
        and (
            not replay
            or (
                reference_replay_verified
                and (not orders or order_replay_verified)
            )
        )
    )

    reconciled_snapshot_digests: dict[str, list[str]] = {}
    for kind in (*REFERENCE_KINDS, SourceKind.ORDERS):
        digests = sorted(
            f"{row['source_snapshot_id']}:{row['content_sha256']}"
            for row in store.lineage_by_key.values()
            if row["source_kind"] == kind.value
        )
        reconciled_snapshot_digests[kind.value] = digests
    snapshot_set_checksum_by_kind = {
        kind_name: aggregate_checksum(digests)
        for kind_name, digests in reconciled_snapshot_digests.items()
    }

    order_days = sorted({_taipei_day(parse_datetime(o["createdAt"], field_name="orders.createdAt")) for o in orders})
    settled_utc_dates = _settled_utc_dates_for_taipei_order_days(order_days)
    proof = _build_proof_from_strict_store(
        spec,
        store,
        order_snapshot_set_checksum=snapshot_set_checksum_by_kind[SourceKind.ORDERS.value],
        place_snapshot_set_checksum=snapshot_set_checksum_by_kind[SourceKind.PLACE.value],
        settled_utc_dates=settled_utc_dates,
    )
    if out_proof is not None:
        out_proof["proof"] = proof

    return (
        {
            "label": SIMULATED_LABEL,
            "persistence_backend": "in_memory_strict_lineage_double",
            "proves_native_postgres_persistence": False,
            "excluded_future_documents_count": len(excluded_docs),
            "all_references_reconciled": all_references_reconciled,
            "reference_reconciliation": reference_reconciliation,
            "reference_quarantined_count": first["reference_quarantined_count"],
            "order_quarantined_count": first["order_quarantined_count"],
            "source_orders": len(orders),
            "canonical_transactions": len(store.transactions),
            "order_lineage_rows": len(order_lineage),
            "order_lineage_distinct_sources": distinct_sources,
            "order_lineage_owner_runs": len({row["run_id"] for row in order_lineage}),
            "cross_taipei_midnight_orders": cross_day,
            "every_order_landed_once": every_order_landed_once,
            "reconciled": reconciled,
            "reference_replay_verified": reference_replay_verified,
            "order_replay_verified": order_replay_verified,
            "order_replay_status": order_replay_status,
            "replay_verified": replay_verified,
            "replay_checksums_equal": replay_checksums_equal,
            "order_runs_count": first["order_runs_count"],
            "processed_total": first["processed_total"],
            "quarantined_count": first["quarantined_count"],
            "quarantine_reason_counts": first["quarantine_reason_counts"],
            "snapshot_set_checksum_by_kind": snapshot_set_checksum_by_kind,
            "per_kind_sha256": {
                SourceKind.ORDERS.value: proof.orders_per_kind_sha256,
                SourceKind.PLACE.value: proof.place_per_kind_sha256,
            },
            "first_utc_order_date": (
                proof.first_utc_order_date.isoformat()
                if proof.first_utc_order_date is not None
                else None
            ),
            "last_utc_order_date": (
                proof.last_utc_order_date.isoformat()
                if proof.last_utc_order_date is not None
                else None
            ),
            "settled_utc_dates": sorted(d.isoformat() for d in proof.settled_utc_dates),
            "settled_utc_dates_sha256": _compute_settled_utc_dates_sha256(proof.settled_utc_dates),
            "daily_revenue_proof_sha256": proof.daily_revenue_proof_sha256,
            # Run-bound canonical readback receipt (includes observation clocks); kept out
            # of reconciliation_core_sha256 so the manifest version stays deterministic.
            "daily_ledger_sha256": proof.daily_ledger_sha256,
            "place_geography_proof_sha256": proof.place_geography_proof_sha256,
            "place_geography_by_store": {
                sid: dict(geo) for sid, geo in sorted(proof.place_geographies.items())
            },
        },
        reconciled_snapshot_digests,
    )


def build_simulated_batch_canonical_proof(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    *,
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
    filter_future: bool = True,
) -> SimulatedBatchCanonicalProof:
    """Build canonical daily revenue, lineage, and geography proof via native DataPlaneRunner."""
    proof_holder: dict[str, SimulatedBatchCanonicalProof] = {}
    _reconcile_simulated_dataset_with_snapshots(
        spec,
        documents_by_kind,
        replay=False,
        scenario_events=scenario_events,
        filter_future=filter_future,
        out_proof=proof_holder,
    )
    return proof_holder["proof"]


def reconcile_simulated_dataset(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    *,
    replay: bool = True,
    extra_order_documents: Sequence[dict[str, Any]] = (),
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
    filter_future: bool = False,
) -> dict[str, Any]:
    """Run source->canonical->lineage reconciliation via real DataPlaneRunner + MongoSource.

    Uses ``_StrictLineageCanonicalStore`` (in-memory test double) — never proves native PostgreSQL
    persistence (``proves_native_postgres_persistence=False``).
    """
    reconciliation, _ = _reconcile_simulated_dataset_with_snapshots(
        spec,
        documents_by_kind,
        replay=replay,
        extra_order_documents=extra_order_documents,
        scenario_events=scenario_events,
        filter_future=filter_future,
    )
    return reconciliation


def _build_manifest_from_prepared_with_snapshots(
    spec: SimulatedDatasetSpec,
    effective_docs: dict[SourceKind, list[dict[str, Any]]],
    effective_events: Sequence[SimulatedScenarioEvent],
    excluded_docs: list[dict[str, Any]],
    excluded_events: list[dict[str, Any]],
    *,
    generator_digests: dict[str, str] | None = None,
    comparison_target_spec: SimulatedDatasetSpec | None = None,
    comparison_target_place_ids: Sequence[str] | None = None,
    guard_scenario_events: Sequence[SimulatedScenarioEvent] | None = None,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    spec.require_pinned_generator_compatible()
    normalized_docs = _normalize_simulated_documents(effective_docs)
    resolved_digests = dict(EXPECTED_GENERATOR_SHA256 if generator_digests is None else generator_digests)
    if spec.seed_commit != SEED_COMMIT or resolved_digests != EXPECTED_GENERATOR_SHA256:
        raise SimulatedDataValidationError(
            "PINNED_GENERATOR_MISMATCH", "Generator claim must match both complete pinned source hashes"
        )
    sorted_excluded_docs = deepcopy(
        sorted(
            excluded_docs,
            key=lambda row: (row["source_kind"], row["source_id"], sha256_json(row)),
        )
    )
    sorted_excluded_events = deepcopy(
        sorted(
            excluded_events,
            key=lambda row: (row["scenario_id"], row["event_id"], sha256_json(row)),
        )
    )
    validate_source_identities(spec, normalized_docs)
    # Do not let projection erase conflicting source identities or scenario tags.
    validate_and_separate_scenario_events(
        spec,
        normalized_docs,
        effective_events,
        guard_events=guard_scenario_events,
    )
    normalized_docs = _project_simulated_documents(normalized_docs)
    identity_summary = validate_source_identities(spec, normalized_docs)
    scenario_summary = validate_and_separate_scenario_events(
        spec,
        normalized_docs,
        effective_events,
        allow_future_events=False,
        guard_events=guard_scenario_events,
    )

    run_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"odp-sim-manifest/{spec.config_sha256()}"))
    per_kind_sha256: dict[str, str] = {}
    per_kind_snapshot_digests: dict[str, list[str]] = {}
    for kind in sorted(normalized_docs, key=lambda k: k.value):
        envelopes = [
            envelope_for_document(kind, doc, run_id=run_id, observed_at=spec.as_of)
            for doc in normalized_docs[kind]
        ]
        envelopes.sort(key=lambda env: (env.source_id, env.source_snapshot_id))
        per_kind_snapshot_digests[kind.value] = sorted(
            f"{env.source_snapshot_id}:{env.content_sha256}" for env in envelopes
        )
        per_kind_sha256[kind.value] = sha256_json(
            [
                {
                    "source_id": env.source_id,
                    "source_snapshot_id": env.source_snapshot_id,
                    "content_sha256": env.content_sha256,
                }
                for env in envelopes
            ]
        )

    place_source_ids = [
        _native_source_id(SourceKind.PLACE, doc)
        for doc in normalized_docs.get(SourceKind.PLACE, [])
    ]
    store_inventory = build_store_inventory(spec.merchant_source_id, place_source_ids)

    target_spec = comparison_target_spec
    target_places = comparison_target_place_ids
    if target_spec is None and spec.merchant_source_id == FORECAST_MERCHANT_ID:
        target_spec = sitescore_1899_simulated_spec(dataset_version=spec.dataset_version)
    elif target_spec is None and target_places is not None:
        raise SimulatedDataValidationError(
            "INVALID_COMPARISON_TARGET",
            "comparison_target_place_ids requires comparison_target_spec",
        )

    population_comparison: dict[str, Any] | None = None
    if target_spec is not None:
        resolved_target_places = (
            list(target_places)
            if target_places is not None
            else expected_store_source_ids(target_spec.merchant_source_id, target_spec.store_count)
        )
        population_comparison = compare_store_populations(
            spec,
            place_source_ids,
            target_spec,
            resolved_target_places,
            require_complete_populations=True,
        )

    population_comparison_sha256 = (
        population_comparison["comparison_sha256"]
        if population_comparison is not None
        else None
    )
    snapshot_set_checksum_by_kind = {
        kind.value: aggregate_checksum(per_kind_snapshot_digests.get(kind.value, []))
        for kind in (*REFERENCE_KINDS, SourceKind.ORDERS)
    }
    operational_content_sha256 = sha256_json(per_kind_sha256)
    manifest_core = {
        "schema_version": SIMULATION_SCHEMA_VERSION,
        "config_sha256": spec.config_sha256(),
        "generator": {"seed_commit": spec.seed_commit, "sha256": resolved_digests},
        "operational_content_sha256": operational_content_sha256,
        "scenario_content_sha256": scenario_summary["scenario_content_sha256"],
        "store_inventory_sha256": sha256_json(store_inventory),
        "store_population_comparison_sha256": population_comparison_sha256,
        "per_kind_sha256": per_kind_sha256,
        "snapshot_set_checksum_by_kind": snapshot_set_checksum_by_kind,
        "excluded_future_documents": sorted_excluded_docs,
        "excluded_future_events": sorted_excluded_events,
    }
    manifest_version_sha256 = sha256_json(manifest_core)

    return (
        {
            "schema_version": SIMULATION_SCHEMA_VERSION,
            "label": SIMULATED_LABEL,
            "statement": "SIMULATED data manifest only. Not real-data, live, cloud, or production validation.",
            "proves_real_or_live_data": False,
            "config": spec.to_dict(),
            "config_sha256": spec.config_sha256(),
            "generator": {
                "seed_commit": spec.seed_commit,
                "sha256": resolved_digests,
            },
            "operational_content_sha256": operational_content_sha256,
            "scenario_content_sha256": scenario_summary["scenario_content_sha256"],
            "store_population_comparison_sha256": population_comparison_sha256,
            "snapshot_set_checksum_by_kind": snapshot_set_checksum_by_kind,
            "manifest_version_sha256": manifest_version_sha256,
            "per_kind_counts": identity_summary["per_kind_counts"],
            "per_kind_sha256": per_kind_sha256,
            "store_inventory": store_inventory,
            "store_population_comparison": population_comparison,
            "scenario_isolation": scenario_summary,
            "excluded_future_documents": sorted_excluded_docs,
            "excluded_future_events": sorted_excluded_events,
            "downstream_contract": {
                "schema_version": SIMULATION_SCHEMA_VERSION,
                "command": (
                    "env UV_PYTHON=3.12 uv run --frozen python "
                    "docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py "
                    "--mode manifest --as-of 2026-12-02 --stores 10 --order-days 180 "
                    "--seed 20261111 --include-default-scenarios "
                    "--scratch /tmp/odp-sim-scratch --out /tmp/odp-sim-manifest.json"
                ),
                "print_schema_command": (
                    "env UV_PYTHON=3.12 uv run --frozen python "
                    "docs/evidence/runtime/ODP-FORECAST-AUTHORITATIVE-HISTORY-BACKFILL-001/simulated_history_readback.py "
                    "--print-schema"
                ),
            },
        },
        per_kind_snapshot_digests,
    )


def _build_manifest_from_prepared(
    spec: SimulatedDatasetSpec,
    effective_docs: dict[SourceKind, list[dict[str, Any]]],
    effective_events: Sequence[SimulatedScenarioEvent],
    excluded_docs: list[dict[str, Any]],
    excluded_events: list[dict[str, Any]],
    *,
    generator_digests: dict[str, str] | None = None,
    comparison_target_spec: SimulatedDatasetSpec | None = None,
    comparison_target_place_ids: Sequence[str] | None = None,
    guard_scenario_events: Sequence[SimulatedScenarioEvent] | None = None,
) -> dict[str, Any]:
    manifest, _ = _build_manifest_from_prepared_with_snapshots(
        spec,
        effective_docs,
        effective_events,
        excluded_docs,
        excluded_events,
        generator_digests=generator_digests,
        comparison_target_spec=comparison_target_spec,
        comparison_target_place_ids=comparison_target_place_ids,
        guard_scenario_events=guard_scenario_events,
    )
    return manifest


def build_simulated_snapshot_manifest(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    *,
    generator_digests: dict[str, str] | None = None,
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
    comparison_target_spec: SimulatedDatasetSpec | None = None,
    comparison_target_place_ids: Sequence[str] | None = None,
    filter_future: bool = False,
) -> dict[str, Any]:
    """Build deterministic SIMULATED manifest with content hashes, store inventory, and scenarios."""
    all_scenario_events = tuple(scenario_events)
    effective_docs, effective_events, excluded_docs, excluded_events = (
        prepare_point_in_time_simulated_inputs(
            spec,
            documents_by_kind,
            all_scenario_events,
            filter_future=filter_future,
        )
    )
    return _build_manifest_from_prepared(
        spec,
        effective_docs,
        effective_events,
        excluded_docs,
        excluded_events,
        generator_digests=generator_digests,
        comparison_target_spec=comparison_target_spec,
        comparison_target_place_ids=comparison_target_place_ids,
        guard_scenario_events=all_scenario_events,
    )


def _build_simulated_manifest_receipt_with_proof(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    *,
    generator_digests: dict[str, str] | None = None,
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
    comparison_target_spec: SimulatedDatasetSpec | None = None,
    comparison_target_place_ids: Sequence[str] | None = None,
    filter_future: bool = False,
    replay: bool = True,
) -> tuple[dict[str, Any], SimulatedBatchCanonicalProof]:
    """Build manifest + reconciliation + replay + canonical batch proof from one PIT dataset."""
    all_scenario_events = tuple(scenario_events)
    effective_docs, effective_events, excluded_docs, excluded_events = (
        prepare_point_in_time_simulated_inputs(
            spec,
            documents_by_kind,
            all_scenario_events,
            filter_future=filter_future,
        )
    )
    manifest, manifest_snapshot_digests = _build_manifest_from_prepared_with_snapshots(
        spec,
        effective_docs,
        effective_events,
        excluded_docs,
        excluded_events,
        generator_digests=generator_digests,
        comparison_target_spec=comparison_target_spec,
        comparison_target_place_ids=comparison_target_place_ids,
        guard_scenario_events=all_scenario_events,
    )
    proof_holder: dict[str, SimulatedBatchCanonicalProof] = {}
    reconciliation, reconciled_snapshot_digests = (
        _reconcile_simulated_dataset_with_snapshots(
            spec,
            effective_docs,
            replay=replay,
            scenario_events=effective_events,
            filter_future=False,
            guard_scenario_events=all_scenario_events,
            out_proof=proof_holder,
        )
    )
    proof = proof_holder["proof"]
    if (
        not reconciliation["all_references_reconciled"]
        or reconciliation["quarantined_count"] > 0
        or not reconciliation["every_order_landed_once"]
        or not reconciliation["reconciled"]
        or (replay and not reconciliation["reference_replay_verified"])
        or (
            replay
            and reconciliation["source_orders"] > 0
            and not reconciliation["order_replay_verified"]
        )
    ):
        raise SimulatedDataValidationError(
            "RECONCILIATION_FAILED",
            "Simulated reconciliation failed "
            f"(quarantined={reconciliation['quarantined_count']}, "
            f"reasons={reconciliation['quarantine_reason_counts']}, "
            f"all_references_reconciled={reconciliation['all_references_reconciled']}, "
            f"reconciled={reconciliation['reconciled']}, "
            f"reference_replay_verified={reconciliation['reference_replay_verified']}, "
            f"order_replay_verified={reconciliation['order_replay_verified']}, "
            f"order_replay_status={reconciliation['order_replay_status']}, "
            f"replay_verified={reconciliation['replay_verified']})",
        )
    for kind in (*REFERENCE_KINDS, SourceKind.ORDERS):
        manifest_count = manifest["per_kind_counts"].get(kind.value, 0)
        reconciled_count = (
            reconciliation["source_orders"]
            if kind is SourceKind.ORDERS
            else reconciliation["reference_reconciliation"][kind.value]["source_count"]
        )
        manifest_digests = manifest_snapshot_digests.get(kind.value, [])
        reconciled_digests = reconciled_snapshot_digests.get(kind.value, [])
        if reconciled_count != manifest_count or reconciled_digests != manifest_digests:
            raise SimulatedDataValidationError(
                "MANIFEST_RECONCILIATION_MISMATCH",
                f"Manifest vs reconciliation snapshot mismatch for {kind.value}: "
                f"manifest={len(manifest_digests)} (count={manifest_count}), "
                f"reconciled={len(reconciled_digests)} (count={reconciled_count})",
            )
    reconciliation["snapshot_set_verified"] = True
    empty_kind_sha = sha256_json([])
    if reconciliation["per_kind_sha256"].get(SourceKind.ORDERS.value) != manifest[
        "per_kind_sha256"
    ].get(SourceKind.ORDERS.value, empty_kind_sha) or reconciliation["per_kind_sha256"].get(
        SourceKind.PLACE.value
    ) != manifest["per_kind_sha256"].get(SourceKind.PLACE.value, empty_kind_sha):
        raise SimulatedDataValidationError(
            "MANIFEST_RECONCILIATION_MISMATCH",
            "Reconciled orders/place per_kind_sha256 does not match manifest per_kind_sha256",
        )
    if (
        reconciliation["snapshot_set_checksum_by_kind"]
        != manifest["snapshot_set_checksum_by_kind"]
    ):
        raise SimulatedDataValidationError(
            "MANIFEST_RECONCILIATION_MISMATCH",
            "Reconciled snapshot_set_checksum_by_kind does not match manifest",
        )
    reconciliation_core_sha256 = _compute_reconciliation_core_sha256(
        first_utc_order_date=reconciliation["first_utc_order_date"],
        last_utc_order_date=reconciliation["last_utc_order_date"],
        settled_utc_dates_sha256=reconciliation["settled_utc_dates_sha256"],
        daily_revenue_proof_sha256=reconciliation["daily_revenue_proof_sha256"],
        place_geography_proof_sha256=reconciliation["place_geography_proof_sha256"],
        snapshot_set_checksum_by_kind=reconciliation["snapshot_set_checksum_by_kind"],
        per_kind_sha256=reconciliation["per_kind_sha256"],
    )
    manifest["reconciliation"] = reconciliation
    manifest["reconciliation_core_sha256"] = reconciliation_core_sha256
    manifest_core = {
        "schema_version": SIMULATION_SCHEMA_VERSION,
        "config_sha256": spec.config_sha256(),
        "generator": {
            "seed_commit": manifest["generator"]["seed_commit"],
            "sha256": manifest["generator"]["sha256"],
        },
        "operational_content_sha256": manifest["operational_content_sha256"],
        "scenario_content_sha256": manifest["scenario_content_sha256"],
        "store_inventory_sha256": sha256_json(manifest["store_inventory"]),
        "store_population_comparison_sha256": manifest["store_population_comparison_sha256"],
        "per_kind_sha256": dict(manifest["per_kind_sha256"]),
        "snapshot_set_checksum_by_kind": dict(manifest["snapshot_set_checksum_by_kind"]),
        "excluded_future_documents": manifest["excluded_future_documents"],
        "excluded_future_events": manifest["excluded_future_events"],
        "reconciliation_core_sha256": reconciliation_core_sha256,
    }
    manifest["manifest_version_sha256"] = sha256_json(manifest_core)
    return manifest, proof


def build_simulated_manifest_receipt(
    spec: SimulatedDatasetSpec,
    documents_by_kind: dict[SourceKind, list[dict[str, Any]]],
    *,
    generator_digests: dict[str, str] | None = None,
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
    comparison_target_spec: SimulatedDatasetSpec | None = None,
    comparison_target_place_ids: Sequence[str] | None = None,
    filter_future: bool = False,
    replay: bool = True,
) -> dict[str, Any]:
    """Build manifest + reconciliation + replay from one shared point-in-time dataset."""
    manifest, _ = _build_simulated_manifest_receipt_with_proof(
        spec,
        documents_by_kind,
        generator_digests=generator_digests,
        scenario_events=scenario_events,
        comparison_target_spec=comparison_target_spec,
        comparison_target_place_ids=comparison_target_place_ids,
        filter_future=filter_future,
        replay=replay,
    )
    return manifest


MANIFEST_OUTPUT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "ODP Simulated Snapshot Manifest Receipt",
    "type": "object",
    "required": [
        "schema_version",
        "label",
        "statement",
        "proves_real_or_live_data",
        "config",
        "config_sha256",
        "generator",
        "operational_content_sha256",
        "scenario_content_sha256",
        "store_population_comparison_sha256",
        "manifest_version_sha256",
        "per_kind_counts",
        "per_kind_sha256",
        "store_inventory",
        "store_population_comparison",
        "scenario_isolation",
        "reconciliation",
        "excluded_future_documents",
        "excluded_future_events",
        "downstream_contract",
    ],
    "properties": {
        "schema_version": {"const": SIMULATION_SCHEMA_VERSION},
        "label": {"const": SIMULATED_LABEL},
        "proves_real_or_live_data": {"const": False},
        "config_sha256": {"type": "string", "minLength": 64},
        "operational_content_sha256": {"type": "string", "minLength": 64},
        "scenario_content_sha256": {"type": "string", "minLength": 64},
        "store_population_comparison_sha256": {"type": ["string", "null"]},
        "manifest_version_sha256": {"type": "string", "minLength": 64},
        "store_inventory": {"type": "array"},
        "scenario_isolation": {
            "type": "object",
            "required": [
                "label",
                "isolation_channel",
                "excluded_from_operational_transactions",
                "event_count",
                "event_types_present",
                "scenario_content_sha256",
                "events",
            ],
        },
        "reconciliation": {
            "type": "object",
            "required": [
                "label",
                "persistence_backend",
                "proves_native_postgres_persistence",
                "all_references_reconciled",
                "reference_reconciliation",
                "source_orders",
                "canonical_transactions",
                "order_lineage_rows",
                "order_lineage_distinct_sources",
                "every_order_landed_once",
                "reconciled",
                "reference_replay_verified",
                "order_replay_verified",
                "order_replay_status",
                "replay_verified",
                "replay_checksums_equal",
                "snapshot_set_checksum_by_kind",
                "snapshot_set_verified",
            ],
            "properties": {
                "proves_native_postgres_persistence": {"const": False},
            },
        },
    },
}


def _taipei_day(value: datetime) -> date:
    return value.astimezone(ORDERS_BUSINESS_TIMEZONE).date()


def _continuity(days: list[date]) -> dict[str, Any]:
    ordered = sorted(set(days))
    gaps = sum(1 for a, b in zip(ordered, ordered[1:], strict=False) if (b - a).days != 1)
    return {
        "count": len(ordered),
        "first": ordered[0].isoformat() if ordered else None,
        "last": ordered[-1].isoformat() if ordered else None,
        "gaps": gaps,
        "duplicates": len(days) - len(ordered),
    }


def run_manifest(args: argparse.Namespace) -> dict[str, Any]:
    """Generate pinned SIMULATED dataset, manifest, and offline runner reconciliation receipt."""
    started = time.monotonic()
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    synthetic, seeder, digests = _load_generator(scratch)
    spec = forecast_simulated_spec(
        as_of=args.as_of,
        store_count=args.stores,
        order_history_days=args.order_days,
        seed=args.seed,
        dataset_version=args.dataset_version,
    )
    dataset = synthetic.SyntheticDataset(synthetic.SyntheticConfig(**spec.to_synthetic_config_kwargs()))
    documents = seeder.bson_documents(dataset)
    admitted_places_map, _ = filter_point_in_time_documents(
        {SourceKind.PLACE: documents.get(SourceKind.PLACE, [])},
        spec.as_of,
    )
    place_ids = [
        _native_source_id(SourceKind.PLACE, doc)
        for doc in admitted_places_map.get(SourceKind.PLACE, [])
    ]
    events = (
        default_simulated_scenario_events(spec, place_ids)
        if args.include_default_scenarios and place_ids
        else []
    )
    manifest, proof = _build_simulated_manifest_receipt_with_proof(
        spec,
        documents,
        generator_digests=digests,
        scenario_events=events,
        filter_future=True,
        replay=True,
    )
    cross_module = build_cross_module_simulated_reconciliation(
        spec=spec,
        manifest=manifest,
        canonical_batch_proof=proof,
    )
    # The receipt must re-open the complete versioned financial document after it is written.
    read_back_receipt_financial_document(json.loads(json.dumps(cross_module)))
    manifest["cross_module_reconciliation"] = cross_module
    manifest["cohort_denominators"] = cross_module["cohort_denominators"]
    manifest["head_sha"] = _git("rev-parse", "HEAD").strip()
    manifest["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return manifest


OBSERVATION_STATUSES: tuple[str, ...] = (
    "positive_revenue",
    "valid_zero_net_revenue",
    "failed_or_refunded_only",
    "non_twd_only",
    "other_or_mixed_non_revenue",
    "unobserved",
    "missing_transmission",
    "outage",
)

# Status for settled, observed days whose transactions never satisfy the
# forecast_store_days revenue predicate (succeeded AND currency = 'TWD'),
# keyed by the single non-revenue reason that explains every transaction.
_SINGLE_REASON_NON_REVENUE_STATUS: dict[str, str] = {
    "failed": "failed_or_refunded_only",
    "refunded_or_voided": "failed_or_refunded_only",
    "non_twd_succeeded": "non_twd_only",
}

# Per (store, UTC day) transaction facts read from core.transactions.  The
# revenue predicate mirrors model_ready.forecast_store_days; the remaining
# columns partition every non-revenue transaction into exactly one reason so
# that the classifier never has to infer a cause.  ``?`` is the tenant id.
FORECAST_DAILY_TXN_STATS_SQL = """
SELECT
    txn.store_id,
    (txn.event_time AT TIME ZONE 'UTC')::date AS utc_date,
    count(*)::bigint AS total_txns,
    count(*) FILTER (
        WHERE txn.transaction_status = 'succeeded' AND txn.currency = 'TWD'
    )::bigint AS revenue_txns,
    coalesce(
        sum(txn.net_amount) FILTER (
            WHERE txn.transaction_status = 'succeeded' AND txn.currency = 'TWD'
        ),
        0.0
    )::double precision AS revenue_net_sum,
    count(*) FILTER (WHERE txn.transaction_status = 'failed')::bigint AS failed_txns,
    count(*) FILTER (
        WHERE txn.transaction_status IN ('refunded', 'voided')
    )::bigint AS refunded_or_voided_txns,
    count(*) FILTER (
        WHERE txn.transaction_status = 'succeeded' AND txn.currency IS DISTINCT FROM 'TWD'
    )::bigint AS non_twd_txns,
    count(*) FILTER (
        WHERE txn.transaction_status NOT IN ('succeeded', 'failed', 'refunded', 'voided')
    )::bigint AS other_status_txns
FROM core.transactions AS txn
INNER JOIN core.stores AS store ON store.store_id = txn.store_id
WHERE store.tenant_id = ?
GROUP BY txn.store_id, (txn.event_time AT TIME ZONE 'UTC')::date
"""


def _non_revenue_reason_counts(
    stats: Mapping[str, Any], *, store_id: str, day: date
) -> dict[str, int]:
    """Partition a day's non-revenue transactions by their actual status/currency."""
    total_txns = int(stats.get("total_txns") or 0)
    revenue_txns = int(stats.get("revenue_txns") or 0)
    counts = {
        "failed": int(stats.get("failed_txns") or 0),
        "refunded_or_voided": int(stats.get("refunded_or_voided_txns") or 0),
        "non_twd_succeeded": int(stats.get("non_twd_txns") or 0),
        "other_status": int(stats.get("other_status_txns") or 0),
    }
    if revenue_txns + sum(counts.values()) != total_txns:
        raise SimulatedDataValidationError(
            "UNEXPLAINED_TRANSACTION_STATUS",
            f"{store_id}:{day.isoformat()} has {total_txns} transactions but "
            f"{revenue_txns} revenue + {counts} non-revenue reasons",
        )
    return counts


def _outage_store_days(
    scenario_events: Sequence[SimulatedScenarioEvent],
) -> set[tuple[str, date]]:
    outage_days: set[tuple[str, date]] = set()
    for event in scenario_events:
        if event.event_type != "outage":
            continue
        cursor = event.effective_from.astimezone(UTC).date()
        end_date = event.effective_until.astimezone(UTC).date()
        while cursor <= end_date:
            day_start = datetime.combine(cursor, datetime.min.time(), tzinfo=UTC)
            day_end = day_start + timedelta(days=1)
            if day_start < event.effective_until and day_end > event.effective_from:
                outage_days.add((str(event.store_id), cursor))
            cursor += timedelta(days=1)
    return outage_days


def classify_forecast_store_day_observations(
    *,
    store_inventory: Sequence[Mapping[str, Any]],
    first_utc_date: date,
    last_utc_date: date,
    daily_txn_stats: Mapping[tuple[str, date], Mapping[str, Any]],
    settled_utc_dates: set[date],
    store_day_rows: Mapping[tuple[str, date], Mapping[str, Any]],
    training_rows: Mapping[tuple[str, date], Mapping[str, Any]],
    scenario_events: Sequence[SimulatedScenarioEvent] = (),
) -> dict[str, Any]:
    """Classify every UTC (store, day) without ever zero-filling unknown or non-revenue days."""
    if last_utc_date < first_utc_date:
        raise SimulatedDataValidationError(
            "INVALID_DATE_RANGE", "last_utc_date must not precede first_utc_date"
        )
    outage_days = _outage_store_days(scenario_events)
    totals: Counter[str] = Counter()
    per_store: dict[str, dict[str, Any]] = {}
    ordered_stores = sorted(
        store_inventory,
        key=lambda item: (str(item.get("source_store_id") or ""), str(item["store_id"])),
    )

    for store in ordered_stores:
        store_id = str(store["store_id"])
        source_store_id = str(store.get("source_store_id") or store_id)
        store_format_code = str(store.get("store_format_code") or "unknown")
        store_counts: Counter[str] = Counter()
        gap_days: list[dict[str, Any]] = []

        cursor = first_utc_date
        while cursor <= last_utc_date:
            key = (store_id, cursor)
            stats = daily_txn_stats.get(key, {})
            total_txns = int(stats.get("total_txns") or 0)
            revenue_txns = int(stats.get("revenue_txns") or 0)
            revenue_net_sum = float(stats.get("revenue_net_sum") or 0.0)
            reason_counts = _non_revenue_reason_counts(stats, store_id=store_id, day=cursor)

            store_day_row = store_day_rows.get(key)
            training_row = training_rows.get(key)
            if revenue_txns == 0 and (store_day_row is not None or training_row is not None):
                raise SimulatedDataValidationError(
                    "UNKNOWN_DAY_ZERO_FILLED",
                    f"forecast_store_days unexpectedly produced a row for zero-revenue/unknown day {store_id}:{cursor.isoformat()}",
                )

            settled = cursor in settled_utc_dates
            view_complete = (
                store_day_row is None
                or (
                    bool(store_day_row.get("lineage_complete"))
                    and bool(store_day_row.get("source_run_complete"))
                )
            )
            if not settled or not view_complete:
                status = "missing_transmission"
                if training_row is not None and training_row.get("is_training_eligible") is True:
                    raise SimulatedDataValidationError(
                        "UNSETTLED_DAY_MARKED_ELIGIBLE",
                        f"Unsettled/incomplete day {store_id}:{cursor.isoformat()} marked training eligible",
                    )
            elif revenue_txns > 0:
                if revenue_net_sum == 0.0:
                    if (
                        store_day_row is None
                        or float(store_day_row["daily_net_revenue"]) != 0.0
                        or int(store_day_row["transaction_count"]) != revenue_txns
                    ):
                        raise SimulatedDataValidationError(
                            "ZERO_NET_REVENUE_CONTRACT_VIOLATION",
                            f"Valid zero-net-revenue day {store_id}:{cursor.isoformat()} did not match forecast_store_days",
                        )
                    status = "valid_zero_net_revenue"
                elif revenue_net_sum > 0.0:
                    if store_day_row is None:
                        raise SimulatedDataValidationError(
                            "REVENUE_DAY_MISSING_FROM_VIEW",
                            f"Positive revenue day {store_id}:{cursor.isoformat()} missing from forecast_store_days",
                        )
                    status = "positive_revenue"
                else:
                    raise SimulatedDataValidationError(
                        "NEGATIVE_NET_REVENUE",
                        f"Unexpected negative daily net revenue for {store_id}:{cursor.isoformat()}",
                    )
            else:
                present_reasons = {reason for reason, count in reason_counts.items() if count}
                single_reason_statuses = {
                    _SINGLE_REASON_NON_REVENUE_STATUS.get(reason) for reason in present_reasons
                }
                if key in outage_days:
                    status = "outage"
                elif total_txns == 0:
                    status = "unobserved"
                elif len(single_reason_statuses) == 1 and None not in single_reason_statuses:
                    status = single_reason_statuses.pop()
                else:
                    status = "other_or_mixed_non_revenue"

            store_counts[status] += 1
            totals[status] += 1
            if status not in ("positive_revenue", "valid_zero_net_revenue"):
                gap_days.append(
                    {
                        "date": cursor.isoformat(),
                        "status": status,
                        "total_txns": total_txns,
                        "non_revenue_reason_counts": reason_counts,
                        "in_forecast_store_days": store_day_row is not None,
                        "training_eligible": bool(
                            training_row and training_row.get("is_training_eligible")
                        ),
                        "exclusion_reason": (
                            training_row.get("exclusion_reason") if training_row else None
                        ),
                    }
                )
            cursor += timedelta(days=1)

        per_store[store_id] = {
            "store_id": store_id,
            "source_store_id": source_store_id,
            "store_format_code": store_format_code,
            "status_counts": {status: store_counts[status] for status in OBSERVATION_STATUSES},
            "gap_days": gap_days,
        }

    return {
        "label": SIMULATED_LABEL,
        "first_utc_date": first_utc_date.isoformat(),
        "last_utc_date": last_utc_date.isoformat(),
        "unknown_zero_filled_count": 0,
        "totals_by_status": {status: totals[status] for status in OBSERVATION_STATUSES},
        "per_store": per_store,
    }


def _longest_contiguous_run_days(dates: Sequence[date]) -> int:
    ordered = sorted(set(dates))
    best = 0
    current = 0
    prev: date | None = None
    for day in ordered:
        current = current + 1 if prev is not None and (day - prev).days == 1 else 1
        if current > best:
            best = current
        prev = day
    return best


def build_forecast_segment_quality_report(
    *,
    model_spec: Any,
    store_inventory: Sequence[Mapping[str, Any]],
    observation_report: Mapping[str, Any],
    training_rows: Sequence[Mapping[str, Any]],
    expanded_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Summarize 4/8/12/24w segment sample coverage and explicit gap causes per store and format."""
    rows_by_store: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in training_rows:
        rows_by_store[str(row["store_id"])].append(row)

    expanded_by_store_horizon: dict[str, Counter[int]] = defaultdict(Counter)
    totals_by_horizon: Counter[int] = Counter()
    for row in expanded_rows:
        store_id = str(row["store_id"])
        horizon_weeks = int(row["horizon_weeks"])
        expanded_by_store_horizon[store_id][horizon_weeks] += 1
        totals_by_horizon[horizon_weeks] += 1

    per_store_obs = observation_report.get("per_store", {})
    ordered_stores = sorted(
        store_inventory,
        key=lambda item: (str(item.get("source_store_id") or ""), str(item["store_id"])),
    )

    per_store_entries: list[dict[str, Any]] = []
    by_format_acc: dict[str, dict[str, Any]] = {}

    for store in ordered_stores:
        store_id = str(store["store_id"])
        source_store_id = str(store.get("source_store_id") or store_id)
        store_format_code = str(store.get("store_format_code") or "unknown")
        store_training = rows_by_store.get(store_id, [])
        eligible_dates = [
            row["date"] for row in store_training if row.get("is_training_eligible") is True
        ]
        ineligible_reasons = Counter(
            str(row.get("exclusion_reason") or "UNKNOWN")
            for row in store_training
            if row.get("is_training_eligible") is not True
        )
        longest_run = _longest_contiguous_run_days(eligible_dates)
        obs_entry = per_store_obs.get(store_id, {})
        obs_counts = {
            status: int(obs_entry.get("status_counts", {}).get(status, 0))
            for status in OBSERVATION_STATUSES
        }
        calendar_days = sum(obs_counts.values())
        horizon_counts = {
            str(hw): int(expanded_by_store_horizon[store_id][hw])
            for hw in FORECASTOPS_HORIZON_WEEKS
        }
        horizon_total = sum(horizon_counts.values())
        meets_min_seg = horizon_total >= int(model_spec.minimum_segment_rows)
        meets_24w = horizon_counts.get("24", 0) > 0

        gap_reasons: list[str] = []
        if not meets_min_seg:
            gap_reasons.append("BELOW_MINIMUM_SEGMENT_ROWS")
        if not meets_24w or any(horizon_counts[str(hw)] == 0 for hw in FORECASTOPS_HORIZON_WEEKS):
            if longest_run < 168:
                for status, reason in (
                    ("failed_or_refunded_only", "FAILED_OR_REFUNDED_ONLY_GAPS_SPLIT_CONTIGUOUS_WINDOW"),
                    ("non_twd_only", "NON_TWD_ONLY_GAPS_SPLIT_CONTIGUOUS_WINDOW"),
                    ("other_or_mixed_non_revenue", "OTHER_OR_MIXED_NON_REVENUE_GAPS_SPLIT_CONTIGUOUS_WINDOW"),
                ):
                    if obs_counts[status] > 0:
                        gap_reasons.append(reason)
            if obs_counts["outage"] > 0:
                gap_reasons.append("OUTAGE_GAPS_SPLIT_CONTIGUOUS_WINDOW")
            if obs_counts["missing_transmission"] > 0:
                gap_reasons.append("MISSING_TRANSMISSION_GAPS")
            if obs_counts["unobserved"] > 0:
                gap_reasons.append("UNOBSERVED_GAPS")
            if len(eligible_dates) < 168 or (
                not meets_24w and not gap_reasons
            ):
                gap_reasons.append("HISTORY_SHORTER_THAN_168_ELIGIBLE_DAYS")

        per_store_entries.append(
            {
                "store_id": store_id,
                "source_store_id": source_store_id,
                "store_format_code": store_format_code,
                "calendar_days": calendar_days,
                "observation_status_counts": obs_counts,
                "store_days_in_view": len(store_training),
                "eligible_daily_rows": len(eligible_dates),
                "ineligible_daily_rows": len(store_training) - len(eligible_dates),
                "exclusion_reasons": dict(sorted(ineligible_reasons.items())),
                "longest_contiguous_eligible_run_days": longest_run,
                "horizon_rows_total": horizon_total,
                "horizon_rows_by_weeks": horizon_counts,
                "meets_minimum_segment_rows": meets_min_seg,
                "meets_24w_contiguous_168d": meets_24w,
                "gap_reasons": gap_reasons,
            }
        )

        fmt_bucket = by_format_acc.setdefault(
            store_format_code,
            {
                "stores": 0,
                "eligible_daily_rows": 0,
                "horizon_rows_total": 0,
                "horizon_rows_by_weeks": {str(hw): 0 for hw in FORECASTOPS_HORIZON_WEEKS},
                "stores_meeting_minimum_segment_rows": 0,
                "stores_with_24w": 0,
            },
        )
        fmt_bucket["stores"] += 1
        fmt_bucket["eligible_daily_rows"] += len(eligible_dates)
        fmt_bucket["horizon_rows_total"] += horizon_total
        for hw in FORECASTOPS_HORIZON_WEEKS:
            fmt_bucket["horizon_rows_by_weeks"][str(hw)] += horizon_counts[str(hw)]
        if meets_min_seg:
            fmt_bucket["stores_meeting_minimum_segment_rows"] += 1
        if meets_24w:
            fmt_bucket["stores_with_24w"] += 1

    by_horizon: dict[str, dict[str, Any]] = {}
    for hw in FORECASTOPS_HORIZON_WEEKS:
        key = str(hw)
        stores_with_rows = sum(
            1 for entry in per_store_entries if entry["horizon_rows_by_weeks"][key] > 0
        )
        stores_meeting_seg = sum(
            1
            for entry in per_store_entries
            if entry["horizon_rows_by_weeks"][key] >= int(model_spec.minimum_segment_rows)
        )
        by_horizon[key] = {
            "horizon_days": hw * 7,
            "row_count": int(totals_by_horizon[hw]),
            "stores_with_rows": stores_with_rows,
            "stores_meeting_minimum_segment_rows": stores_meeting_seg,
            "stores_below_minimum_segment_rows": len(per_store_entries) - stores_meeting_seg,
        }

    return {
        "thresholds": {
            "minimum_rows": int(model_spec.minimum_rows),
            "minimum_segment_rows": int(model_spec.minimum_segment_rows),
            "horizon_weeks": list(FORECASTOPS_HORIZON_WEEKS),
            "thresholds_relaxed": False,
        },
        "by_horizon": by_horizon,
        "per_store": per_store_entries,
        "by_store_format": dict(sorted(by_format_acc.items())),
    }


def _verify_24w_contiguous_windows(
    loaded_rows: Sequence[Mapping[str, Any]],
    expanded_rows: Sequence[Mapping[str, Any]],
) -> None:
    """Confirm every 24-week row spans 168 true contiguous eligible calendar days."""
    eligible_dates_by_group: dict[tuple[str, str], set[date]] = defaultdict(set)
    for row in loaded_rows:
        if row.get("is_training_eligible") is True:
            eligible_dates_by_group[(str(row["tenant_id"]), str(row["store_id"]))].add(
                row["date"]
            )
    for row in expanded_rows:
        if int(row["horizon_weeks"]) != 24:
            continue
        group_key = (str(row["tenant_id"]), str(row["store_id"]))
        origin_date = row["date"]
        available = eligible_dates_by_group.get(group_key, set())
        missing = [
            origin_date + timedelta(days=offset)
            for offset in range(168)
            if (origin_date + timedelta(days=offset)) not in available
        ]
        if missing:
            raise SimulatedDataValidationError(
                "INVALID_24W_CONTIGUOUS_WINDOW",
                f"24w row {row['entity_id']} missing {len(missing)} contiguous day(s), first={missing[0]}",
            )


def _iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _snapshot_content_sha256_excluding_clocks(rows: Sequence[Mapping[str, Any]]) -> str:
    """Digest snapshot rows without availability clocks, to tell data drift from clock drift."""
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda item: str(item["entity_id"])):
        content = {
            key: value
            for key, value in row.items()
            if not (key.endswith("_time") or key.endswith("_at"))
        }
        digest.update(json.dumps(content, sort_keys=True, default=str).encode("utf-8"))
    return digest.hexdigest()


def _persist_forecast_snapshot(
    snapshot_rows: list[Mapping[str, Any]],
    snapshot_db_path: Path,
    snapshot_run_id: str,
    snapshot_as_of: datetime,
    out_loaded_rows: dict[str, Any] | None,
) -> dict[str, Any]:
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.model_ready import (
        DatasetSnapshotMaterializer,
        DocumentStoreLineageRecorder,
    )
    from shared.infrastructure.persistence.repositories import DurableLearningHubRepository

    feature_times = [row["feature_snapshot_time"] for row in snapshot_rows]
    engine = SqliteEngine(snapshot_db_path)
    try:
        doc_store = SqliteDocumentStore(engine)
        materializer = DatasetSnapshotMaterializer(
            DurableLearningHubRepository(doc_store),
            DocumentStoreLineageRecorder(doc_store),
        )
        materialized = materializer.materialize(
            snapshot_rows,
            run_id=snapshot_run_id,
            require_training_eligible=True,
            materialized_at=snapshot_as_of,
        )
        lineage_count = len(DocumentStoreLineageRecorder(doc_store).list_all())
    finally:
        engine.close()

    reopen_engine = SqliteEngine(snapshot_db_path)
    try:
        reopen_store = SqliteDocumentStore(reopen_engine)
        reloaded = DatasetSnapshotMaterializer(
            DurableLearningHubRepository(reopen_store),
            DocumentStoreLineageRecorder(reopen_store),
        ).get(materialized.snapshot.dataset_snapshot_id)
    finally:
        reopen_engine.close()

    if reloaded is None:
        raise SimulatedDataValidationError(
            "SNAPSHOT_RELOAD_FAILED",
            f"Failed to reload dataset snapshot {materialized.snapshot.dataset_snapshot_id}",
        )
    if out_loaded_rows is not None:
        out_loaded_rows["dataset_snapshot"] = reloaded.snapshot
    return {
        "status": "materialized",
        "dataset_snapshot_id": materialized.snapshot.dataset_snapshot_id,
        "row_count": materialized.lineage.row_count,
        "entity_count": materialized.lineage.entity_count,
        "training_record_count": materialized.lineage.training_record_count,
        "excluded_record_count": materialized.lineage.excluded_record_count,
        "source_snapshot_count": len(materialized.lineage.source_snapshot_ids),
        "view_versions": dict(materialized.lineage.view_versions),
        "lineage_record_count": lineage_count,
        "content_sha256_excluding_clocks": _snapshot_content_sha256_excluding_clocks(
            snapshot_rows
        ),
        "min_feature_snapshot_time": min(feature_times).isoformat(),
        "max_feature_snapshot_time": max(feature_times).isoformat(),
        "reloaded_matches_original": (
            reloaded.snapshot.dataset_snapshot_id == materialized.snapshot.dataset_snapshot_id
            and reloaded.lineage.row_count == materialized.lineage.row_count
            and reloaded.lineage.source_snapshot_ids == materialized.lineage.source_snapshot_ids
        ),
    }


def _collect_readback_state(
    *,
    params: dict[str, Any],
    spec: SimulatedDatasetSpec,
    model_spec: Any,
    bounds: DataBounds,
    first_utc_day: date,
    last_utc_day: date,
    expected_orders: int,
    scenario_events: Sequence[SimulatedScenarioEvent],
    snapshot_db_path: Path,
    snapshot_run_id: str,
    out_loaded_rows: dict[str, Any] | None = None,
    report_quality_rejection: bool = False,
) -> dict[str, Any]:
    import psycopg

    from product_ops.modeling.release import prepare_model_rows

    with psycopg.connect(**params) as connection:
        client = _Client(connection)
        installed = ModelReadyViewInstaller(client).install()
        canonical = connection.execute(
            "SELECT count(*), (SELECT count(DISTINCT tenant_id) FROM data_plane.canonical_lineage "
            "WHERE source_kind = 'orders'), count(DISTINCT store_id) FROM core.transactions"
        ).fetchone()
        lineage = connection.execute(
            "SELECT count(*), count(DISTINCT source_id), count(DISTINCT run_id) "
            "FROM data_plane.canonical_lineage WHERE source_kind = 'orders'"
        ).fetchone()
        canonical_clocks = connection.execute(
            "SELECT min(observation_time), max(observation_time), min(ingested_at), max(ingested_at) "
            "FROM core.transactions"
        ).fetchone()
        run_states = connection.execute(
            "SELECT status, partition_complete, reconciled, count(*) FROM data_plane.ingestion_runs "
            "WHERE source_kind = 'orders' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
        ).fetchall()
        store_rows = client.query(
            "SELECT store_id, source_store_id, store_format_code "
            "FROM core.stores WHERE tenant_id = ? ORDER BY source_store_id",
            (spec.tenant_id,),
        )
        txn_stat_rows = client.query(
            FORECAST_DAILY_TXN_STATS_SQL,
            (spec.tenant_id,),
        )
        settled_utc_rows = client.query(
            """
            SELECT DISTINCT partition_date
            FROM model_ready.order_calendar_day_proofs
            WHERE calendar_timezone = 'UTC'
            """
        )
        store_days = client.query(
            """
            SELECT calendar_timezone, store_id, business_date, tenant_id,
                   daily_net_revenue, transaction_count,
                   lineage_complete, source_run_complete, source_scope_settled
            FROM model_ready.forecast_store_days
            WHERE calendar_timezone = 'UTC'
            """
        )
        training = client.query(
            "SELECT tenant_id, store_id, date, is_training_eligible, exclusion_reason "
            "FROM model_ready.forecast_training_view"
        )
        order_lineage_rows = client.query(
            """
            SELECT txn.store_id,
                   (txn.event_time AT TIME ZONE 'UTC')::date AS utc_date,
                   txn.event_time,
                   txn.transaction_status,
                   txn.currency,
                   txn.net_amount,
                   txn.observation_time,
                   lineage.source_id,
                   lineage.source_snapshot_id::text AS source_snapshot_id,
                   lineage.content_sha256
            FROM core.transactions AS txn
            INNER JOIN core.stores AS store
                ON store.store_id = txn.store_id
            INNER JOIN data_plane.canonical_lineage AS lineage
                ON lineage.canonical_table = 'core.transactions'
               AND lineage.canonical_id = txn.transaction_id
               AND lineage.tenant_id = store.tenant_id
            WHERE store.tenant_id = ?
              AND lineage.source_kind = 'orders'
            """,
            (spec.tenant_id,),
        )
        place_lineage_rows = client.query(
            """
            SELECT source_id,
                   source_snapshot_id::text AS source_snapshot_id,
                   content_sha256
            FROM data_plane.canonical_lineage
            WHERE tenant_id = ?
              AND source_kind = 'place'
              AND canonical_table = 'core.stores'
            """,
            (spec.tenant_id,),
        )
        geo_rows = client.query(
            """
            SELECT DISTINCT ON (store_id)
                   store_id, tenant_id, h3_res_9, latitude, longitude,
                   city, district, source_snapshot_id::text AS source_snapshot_id,
                   valid_from
            FROM data_plane.place_geography
            WHERE tenant_id = ?
            ORDER BY store_id, valid_from DESC, observed_at DESC
            """,
            (spec.tenant_id,),
        )
        geo_history_rows = client.query(
            """
            SELECT store_id, h3_res_9, source_snapshot_id::text AS source_snapshot_id,
                   valid_from
            FROM data_plane.place_geography
            WHERE tenant_id = ?
            ORDER BY store_id, valid_from, observed_at
            """,
            (spec.tenant_id,),
        )
        store_tenants = client.query("SELECT DISTINCT tenant_id FROM core.stores")
        if any(str(row["tenant_id"]) != str(spec.tenant_id) for row in store_tenants):
            raise SimulatedDataValidationError(
                "TENANT_OWNERSHIP_MISMATCH",
                f"Disposable database core.stores contains rows outside tenant {spec.tenant_id}",
            )
        source = PostgresModelReadySource(client)
        cohort_store_ids = sorted(str(row["store_id"]) for row in store_rows)
        model_inventories = {
            model_key: {
                **source.inventory(MODEL_SPECS[model_key]).to_dict(),
                "tenant_id": str(spec.tenant_id),
                "store_ids": list(cohort_store_ids),
            }
            for model_key in ("forecastops", "sitescore", "heatzone", "avm")
        }
        inventory = source.inventory(model_spec)
        try:
            loaded = source.load(model_spec, bounds)
            load_error = None
        except ModelReadyDataError as exc:
            loaded, load_error = None, str(exc)

    expected_tenant = str(spec.tenant_id)
    settled_utc_dates = frozenset(row["partition_date"] for row in settled_utc_rows)
    all_utc_dates: set[date] = set()
    order_snapshot_digests: set[str] = set()
    for row in order_lineage_rows:
        order_snapshot_digests.add(f"{row['source_snapshot_id']}:{row['content_sha256']}")
        all_utc_dates.add(row["utc_date"])
    geography_history: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in geo_history_rows:
        geography_history[str(row["store_id"])].append(
            {
                "h3_res_9": row["h3_res_9"],
                "source_snapshot_id": row["source_snapshot_id"],
                "valid_from": row["valid_from"],
            }
        )
    pg_daily_ledger = _build_canonical_daily_ledger(
        (
            {
                "store_id": row["store_id"],
                "utc_date": row["utc_date"],
                "event_time": row["event_time"],
                "observation_time": row["observation_time"],
                "status": row["transaction_status"],
                "currency": row["currency"],
                "net_amount": row["net_amount"],
                "source_snapshot_id": row["source_snapshot_id"],
            }
            for row in order_lineage_rows
        ),
        geography_history,
    )
    place_snapshot_digests = sorted(
        {f"{row['source_snapshot_id']}:{row['content_sha256']}" for row in place_lineage_rows}
    )
    place_geographies = {
        str(row["store_id"]): {
            "tenant_id": str(row["tenant_id"]),
            "store_id": str(row["store_id"]),
            "h3_res_9": row["h3_res_9"],
            "latitude": float(row["latitude"]) if row["latitude"] is not None else None,
            "longitude": float(row["longitude"]) if row["longitude"] is not None else None,
            "city": row["city"],
            "district": row["district"],
            "source_snapshot_id": row["source_snapshot_id"],
            "valid_from": _coerce_utc_datetime(row["valid_from"], field_name="valid_from").isoformat()
            if row["valid_from"] is not None
            else None,
        }
        for row in geo_rows
    }
    canonical_batch_proof = SimulatedBatchCanonicalProof(
        tenant_id=expected_tenant,
        first_utc_order_date=min(all_utc_dates) if all_utc_dates else None,
        last_utc_order_date=max(all_utc_dates) if all_utc_dates else None,
        settled_utc_dates=settled_utc_dates,
        order_snapshot_set_checksum=aggregate_checksum(sorted(order_snapshot_digests)),
        daily_revenue_proof_sha256=_compute_daily_revenue_proof_sha256(pg_daily_ledger),
        daily_ledger_sha256=_compute_daily_ledger_sha256(pg_daily_ledger),
        daily_ledger=pg_daily_ledger,
        place_geographies=place_geographies,
        orders_per_kind_sha256=_per_kind_lineage_sha256(order_lineage_rows),
        place_per_kind_sha256=_per_kind_lineage_sha256(place_lineage_rows),
        place_snapshot_set_checksum=aggregate_checksum(place_snapshot_digests),
        place_geography_proof_sha256=_compute_place_geography_proof_sha256(place_geographies),
    )
    if out_loaded_rows is not None:
        out_loaded_rows["canonical_batch_proof"] = canonical_batch_proof
        if loaded is not None:
            out_loaded_rows["loaded"] = loaded
            out_loaded_rows["rows"] = loaded.rows
            out_loaded_rows["as_of_time"] = loaded.as_of_time

    by_store: dict[str, list[date]] = defaultdict(list)
    utc_tenants: set[str] = set()
    store_day_map: dict[tuple[str, date], Mapping[str, Any]] = {}
    for row in store_days:
        store_id = str(row["store_id"])
        day = row["business_date"]
        by_store[store_id].append(day)
        utc_tenants.add(str(row["tenant_id"]))
        store_day_map[(store_id, day)] = row

    training_map: dict[tuple[str, date], Mapping[str, Any]] = {}
    eligible: dict[str, list[date]] = defaultdict(list)
    for row in training:
        training_map[(str(row["store_id"]), row["date"])] = row
        if row["is_training_eligible"]:
            eligible[str(row["store_id"])].append(row["date"])

    daily_txn_stats = {
        (str(row["store_id"]), row["utc_date"]): row for row in txn_stat_rows
    }
    observation_report = classify_forecast_store_day_observations(
        store_inventory=store_rows,
        first_utc_date=first_utc_day,
        last_utc_date=last_utc_day,
        daily_txn_stats=daily_txn_stats,
        settled_utc_dates=settled_utc_dates,
        store_day_rows=store_day_map,
        training_rows=training_map,
        scenario_events=scenario_events,
    )

    expanded: tuple[dict[str, Any], ...] = ()
    horizon: dict[str, Any] = {"status": "not_loaded", "load_error": load_error}
    dataset_snapshot_summary: dict[str, Any] = {"status": "not_materialized"}
    if loaded is not None:
        expansion = expand_forecast_horizon_samples(loaded.rows)
        expanded = expansion.rows
        _verify_24w_contiguous_windows(loaded.rows, expanded)
        per_horizon = Counter(int(r["horizon_weeks"]) for r in expanded)
        per_store = Counter(str(r["store_id"]) for r in expanded)
        horizon = {
            "status": "loaded",
            "relation": loaded.relation,
            "query_sha256": loaded.query_sha256,
            "daily_rows": len(loaded.rows),
            "tenants": len({str(r["tenant_id"]) for r in loaded.rows}),
            "stores": len({str(r["store_id"]) for r in loaded.rows}),
            "horizon_weeks": list(FORECASTOPS_HORIZON_WEEKS),
            "horizon_rows": len(expanded),
            "horizon_rows_by_weeks": {str(k): v for k, v in sorted(per_horizon.items())},
            "historical_correction_policy": expansion.policy.value,
            "training_rejection_reason": expansion.training_rejection_reason(),
            "affected_origin_dates": sorted(
                {s.origin_date.isoformat() for s in expansion.excluded_samples}
            ),
            "excluded_horizon_sample_count": len(expansion.excluded_samples),
            "excluded_horizon_reason_counts": dict(
                sorted(Counter(s.reason for s in expansion.excluded_samples).items())
            ),
            "excluded_horizon_samples": [s.to_dict() for s in expansion.excluded_samples],
            "minimum_rows": model_spec.minimum_rows,
            "minimum_rows_met": len(expanded) >= model_spec.minimum_rows,
            "minimum_segment_rows": model_spec.minimum_segment_rows,
            "stores_below_minimum_segment_rows": sum(
                1 for store in store_rows if per_store[str(store["store_id"])] < model_spec.minimum_segment_rows
            ),
            "inventory": inventory.to_dict(),
        }
    if loaded is not None and not expanded:
        # Every complete origin was excluded by the correction policy: keep the zero
        # admitted rows and the affected-origin receipts; training stays refused.
        dataset_snapshot_summary = {
            "status": "not_materialized",
            "training_rejection_reason": expansion.training_rejection_reason(),
            "admitted_horizon_rows": 0,
        }
    elif loaded is not None:
        snapshot_as_of = max(r["label_maturity_time"] for r in expanded)
        if snapshot_as_of > loaded.as_of_time:
            raise SimulatedDataValidationError(
                "IMMATURE_SNAPSHOT_AS_OF",
                f"Expanded snapshot label_maturity_time {snapshot_as_of.isoformat()} exceeds {loaded.as_of_time.isoformat()}",
            )
        prepared = prepare_model_rows(model_spec, replace(loaded, as_of_time=snapshot_as_of))
        snapshot_rows = [row.mapping for row in prepared]
        try:
            dataset_snapshot_summary = _persist_forecast_snapshot(
                snapshot_rows, snapshot_db_path, snapshot_run_id, snapshot_as_of, out_loaded_rows
            )
        except DatasetQualityAdmissionError as exc:
            if not report_quality_rejection or not exc.issues:
                raise
            # Use only the materializer's admission findings. Never serialize entity IDs
            # or infer a measurement from lineage, row counts or the requested horizon.
            dataset_snapshot_summary = {
                "status": "rejected",
                "reason": "DATASET_QUALITY_ADMISSION_REJECTED",
                "candidate_rows": len(snapshot_rows),
                "rows_with_missing_quality": len(exc.issues),
                "missing_field_counts": dict(
                    Counter(field for issue in exc.issues for field in issue.missing_fields)
                ),
                "admitted_horizon_rows": 0,
            }

    segment_report = build_forecast_segment_quality_report(
        model_spec=model_spec,
        store_inventory=store_rows,
        observation_report=observation_report,
        training_rows=training,
        expanded_rows=expanded,
    )

    return {
        "installed": installed,
        "canonical": {
            "transactions": canonical[0],
            "tenants": canonical[1],
            "stores": canonical[2],
            "order_lineage_rows": lineage[0],
            "order_lineage_distinct_sources": lineage[1],
            "order_lineage_owner_runs": lineage[2],
            "every_order_landed_once": canonical[0] == lineage[0] == lineage[1] == expected_orders,
        },
        "canonical_clocks": {
            "min_observation_time": _iso_or_none(canonical_clocks[0]),
            "max_observation_time": _iso_or_none(canonical_clocks[1]),
            "min_ingested_at": _iso_or_none(canonical_clocks[2]),
            "max_ingested_at": _iso_or_none(canonical_clocks[3]),
        },
        # Canonical readback receipt for the daily ledger (every field, including the
        # observation clocks this run read back from core.transactions).
        "canonical_daily_ledger": {
            "fields": list(CANONICAL_DAILY_LEDGER_FIELDS),
            "entries": len(pg_daily_ledger),
            "daily_ledger_sha256": canonical_batch_proof.daily_ledger_sha256,
            "daily_revenue_proof_sha256": canonical_batch_proof.daily_revenue_proof_sha256,
        },
        "run_states": [list(map(str, row)) for row in run_states],
        "views": {
            "sql_sha256": hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest(),
            "installed_sql_sha256": installed.get("sql_sha256"),
            "forecast_view_version": installed.get("forecast", {}).get("view_version"),
        },
        "forecast_store_days_utc": {
            "rows": len(store_days),
            "stores": len(by_store),
            "wrong_tenant_rows": sum(1 for t in utc_tenants if t != expected_tenant),
            "per_store_continuity": dict(
                Counter(json.dumps(_continuity(days), sort_keys=True) for days in by_store.values())
            ),
        },
        "forecast_training_view": {
            "rows": len(training),
            "eligible_rows": sum(1 for r in training if r["is_training_eligible"]),
            "exclusion_reasons": dict(
                Counter(
                    str(r["exclusion_reason"])
                    for r in training
                    if not r["is_training_eligible"]
                )
            ),
            "stores_with_eligible_rows": len(eligible),
            "eligible_per_store_continuity": dict(
                Counter(
                    json.dumps(_continuity(days), sort_keys=True) for days in eligible.values()
                )
            ),
        },
        "observation_status_audit": observation_report,
        "segment_quality_report": segment_report,
        "training_contract": horizon,
        "dataset_snapshot": dataset_snapshot_summary,
        "model_inventories": model_inventories,
    }


def summarize_backfill_cli_pass(
    cli_runs: Sequence[Mapping[str, Any]], *, resume: bool
) -> dict[str, Any]:
    """Keep one backfill CLI pass's per-partition processing and reconciliation receipt."""
    partitions: list[dict[str, Any]] = []
    for cli in cli_runs:
        for run_summary in cli["runs"]:
            reconciliation = run_summary["reconciliation"]
            partitions.append(
                {
                    "source_kind": run_summary["source_kind"],
                    "partition_key": run_summary["partition_key"],
                    "run_id": run_summary["run_id"],
                    "status": run_summary["status"],
                    "processed_count": int(run_summary["processed_count"]),
                    "resumed_from": run_summary["resumed_from"],
                    "reconciled": bool(reconciliation["reconciled"]),
                    "source_total": int(reconciliation["source_total"]),
                    "canonical_count": int(reconciliation["canonical_count"]),
                    "source_checksum": reconciliation["source_checksum"],
                    "canonical_checksum": reconciliation["canonical_checksum"],
                }
            )
    order_partitions = [p for p in partitions if p["source_kind"] == SourceKind.ORDERS.value]
    return {
        "resume": resume,
        "cli": [
            {
                "argv": list(cli["argv"]),
                "exit_code": cli["exit_code"],
                "status": cli["status"],
                "runs": len(cli["runs"]),
            }
            for cli in cli_runs
        ],
        "all_exit_zero": bool(cli_runs) and all(cli["exit_code"] == 0 for cli in cli_runs),
        "all_partitions_succeeded_and_reconciled": bool(partitions)
        and all(p["status"] == "SUCCEEDED" and p["reconciled"] for p in partitions),
        "partition_count": len(partitions),
        "order_partition_count": len(order_partitions),
        "order_processed_total": sum(p["processed_count"] for p in order_partitions),
        "processed_total": sum(p["processed_count"] for p in partitions),
        "resumed_partition_count": sum(1 for p in partitions if p["resumed_from"]),
        "partitions": partitions,
    }


def _partition_facts(pass_summary: Mapping[str, Any], *fields: str) -> list[tuple[Any, ...]]:
    return [
        (p["source_kind"], p["partition_key"], *(p[field] for field in fields))
        for p in pass_summary.get("partitions", [])
    ]


def evaluate_rerun_idempotency(
    *,
    first_pass: Mapping[str, Any],
    second_pass: Mapping[str, Any],
    first_state: Mapping[str, Any],
    second_state: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare a full no-resume replay with the first pass; every check must hold."""
    first_snapshot = first_state.get("dataset_snapshot", {})
    second_snapshot = second_state.get("dataset_snapshot", {})
    first_contract = first_state.get("training_contract", {})
    second_contract = second_state.get("training_contract", {})
    checks = {
        "second_pass_is_full_replay": (
            second_pass.get("resume") is False
            and second_pass.get("resumed_partition_count") == 0
        ),
        "second_pass_processed_nonempty": int(second_pass.get("order_processed_total") or 0) > 0,
        "both_passes_succeeded_and_reconciled": all(
            bool(item.get("all_exit_zero"))
            and bool(item.get("all_partitions_succeeded_and_reconciled"))
            for item in (first_pass, second_pass)
        ),
        "same_partitions": bool(_partition_facts(first_pass))
        and _partition_facts(first_pass) == _partition_facts(second_pass),
        "same_partition_processed_counts": (
            _partition_facts(first_pass, "processed_count", "source_total", "canonical_count")
            == _partition_facts(second_pass, "processed_count", "source_total", "canonical_count")
        ),
        "same_source_batch_checksums": (
            _partition_facts(first_pass, "source_checksum", "canonical_checksum")
            == _partition_facts(second_pass, "source_checksum", "canonical_checksum")
        ),
        "canonical_counts": first_state.get("canonical") == second_state.get("canonical")
        and bool(second_state.get("canonical", {}).get("every_order_landed_once")),
        # An exact replay is not a new observation: the canonical store must keep
        # the first availability of unchanged rows.
        "canonical_availability_clocks": (
            first_state.get("canonical_clocks") is not None
            and first_state.get("canonical_clocks") == second_state.get("canonical_clocks")
        ),
        "forecast_store_days_utc": (
            first_state.get("forecast_store_days_utc") == second_state.get("forecast_store_days_utc")
        ),
        "forecast_training_view": (
            first_state.get("forecast_training_view") == second_state.get("forecast_training_view")
        ),
        "observation_status_audit": (
            first_state.get("observation_status_audit")
            == second_state.get("observation_status_audit")
        ),
        "segment_quality_report": (
            first_state.get("segment_quality_report") == second_state.get("segment_quality_report")
        ),
        "horizon_rows_by_weeks": (
            first_contract.get("status") == second_contract.get("status") == "loaded"
            and first_contract.get("daily_rows") == second_contract.get("daily_rows")
            and first_contract.get("horizon_rows") == second_contract.get("horizon_rows")
            and first_contract.get("horizon_rows_by_weeks")
            == second_contract.get("horizon_rows_by_weeks")
            and first_contract.get("excluded_horizon_sample_count", 0)
            == second_contract.get("excluded_horizon_sample_count", 0)
        ),
        "dataset_snapshot_id": (
            first_snapshot.get("status") == second_snapshot.get("status") == "materialized"
            and first_snapshot.get("dataset_snapshot_id")
            == second_snapshot.get("dataset_snapshot_id")
        ),
        "dataset_snapshot_row_counts": all(
            first_snapshot.get(field) == second_snapshot.get(field)
            for field in (
                "row_count",
                "entity_count",
                "training_record_count",
                "excluded_record_count",
                "source_snapshot_count",
            )
        ),
        "dataset_snapshot_content_excluding_clocks": (
            first_snapshot.get("content_sha256_excluding_clocks") is not None
            and first_snapshot.get("content_sha256_excluding_clocks")
            == second_snapshot.get("content_sha256_excluding_clocks")
        ),
        "snapshot_reloads_match": (
            first_snapshot.get("reloaded_matches_original") is True
            and second_snapshot.get("reloaded_matches_original") is True
        ),
        "single_lineage_record": (
            first_snapshot.get("lineage_record_count") == 1
            and second_snapshot.get("lineage_record_count") == 1
        ),
    }
    if "cross_module_reconciliation_sha256" in first_state or (
        "cross_module_reconciliation_sha256" in second_state
    ):
        checks["cross_module_reconciliation_sha256"] = (
            first_state.get("cross_module_reconciliation_sha256") is not None
            and first_state.get("cross_module_reconciliation_sha256")
            == second_state.get("cross_module_reconciliation_sha256")
        )
    if "cross_module_forecast_snapshot_id" in first_state or (
        "cross_module_forecast_snapshot_id" in second_state
    ):
        checks["cross_module_forecast_snapshot_id_matches_persisted"] = (
            first_snapshot.get("dataset_snapshot_id") is not None
            and first_state.get("cross_module_forecast_snapshot_id")
            == first_snapshot.get("dataset_snapshot_id")
            == second_state.get("cross_module_forecast_snapshot_id")
            == second_snapshot.get("dataset_snapshot_id")
        )
    return {
        "verified": True,
        "idempotent": all(checks.values()),
        "failed_checks": sorted(name for name, passed in checks.items() if not passed),
        "checks": checks,
        "first_order_processed_total": first_pass.get("order_processed_total"),
        "second_order_processed_total": second_pass.get("order_processed_total"),
        "dataset_snapshot_ids": [
            first_snapshot.get("dataset_snapshot_id"),
            second_snapshot.get("dataset_snapshot_id"),
        ],
        "lineage_record_count": second_snapshot.get("lineage_record_count"),
        # Raw values behind the clock checks; dataset_snapshot_id hashes
        # feature_snapshot_time, so any drift here changes the snapshot identity.
        "clock_drift": {
            "canonical": [first_state.get("canonical_clocks"), second_state.get("canonical_clocks")],
            "feature_snapshot_time": [
                {
                    "min": item.get("min_feature_snapshot_time"),
                    "max": item.get("max_feature_snapshot_time"),
                }
                for item in (first_snapshot, second_snapshot)
            ],
        },
    }


def read_back_receipt_financial_document(cross_module: Mapping[str, Any]) -> Any:
    """Re-open the versioned SiteEconomics document from a written cross-module receipt.

    The document must reproduce its recorded digest and id, and its persisted assumptions
    must hash (without recomputing SiteEconomics) to the same assumptions_sha256, as_of,
    currency and monthly period that SiteEconomics and NetPlan reported for this batch.
    """
    from modules.netplan.integrations.emgi import compute_economics_assumptions_sha256
    from modules.site_economics.domain.contracts import (
        SiteEconomicsDocument,
        validate_site_economics_document,
    )

    artifacts = cross_module.get("run_artifacts") or {}
    raw_document = artifacts.get("economics_document")
    if not isinstance(raw_document, Mapping):
        raise SimulatedDataValidationError(
            "FINANCIAL_DOCUMENT_MISSING", "Receipt does not carry the SiteEconomics document"
        )
    try:
        document = SiteEconomicsDocument.from_dict(raw_document)
        validate_site_economics_document(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise SimulatedDataValidationError(
            "FINANCIAL_DOCUMENT_INVALID", f"Receipt SiteEconomics document is invalid: {exc}"
        ) from exc
    if (
        document.digest != artifacts.get("economics_document_digest")
        or document.document_id != artifacts.get("economics_document_id")
    ):
        raise SimulatedDataValidationError(
            "FINANCIAL_DOCUMENT_DIGEST_MISMATCH",
            "Receipt SiteEconomics document does not reproduce its recorded digest or id",
        )
    economics_basis = (cross_module.get("site_economics") or {}).get("financial_basis") or {}
    netplan_basis = (cross_module.get("netplan") or {}).get("financial_basis") or {}
    currency = economics_basis.get("currency")
    assumptions_sha = compute_economics_assumptions_sha256(document, currency=str(currency))
    if (
        assumptions_sha is None
        or assumptions_sha != economics_basis.get("assumptions_sha256")
        or assumptions_sha != netplan_basis.get("assumptions_sha256")
        or document.source_market_context_sha256 != cross_module.get("market_context_sha256")
        or economics_basis.get("period_unit") != "month"
        or economics_basis.get("as_of") != cross_module.get("as_of")
        or economics_basis.get("currency") != cross_module.get("currency")
    ):
        raise SimulatedDataValidationError(
            "FINANCIAL_DOCUMENT_VERSION_MISMATCH",
            "Receipt SiteEconomics document does not match the reported financial basis",
        )
    return document


def readback_receipt_failures(receipt: Mapping[str, Any], *, verify_rerun: bool) -> list[str]:
    """Return every reason the readback receipt must not exit 0 (empty means success)."""
    failures: list[str] = []
    if not receipt.get("canonical", {}).get("every_order_landed_once"):
        failures.append("ORDERS_NOT_LANDED_EXACTLY_ONCE")
    if not receipt.get("training_contract", {}).get("minimum_rows_met"):
        failures.append("MINIMUM_ROWS_NOT_MET")
    if set(receipt.get("order_runs", {}).get("statuses", {})) != {"SUCCEEDED"}:
        failures.append("ORDER_RUNS_NOT_ALL_SUCCEEDED")
    first_pass = receipt.get("backfill_passes", {}).get("first") or {}
    if not (
        first_pass.get("all_exit_zero")
        and first_pass.get("all_partitions_succeeded_and_reconciled")
    ):
        failures.append("FIRST_BACKFILL_PASS_NOT_RECONCILED")
    snapshot = receipt.get("dataset_snapshot", {})
    if snapshot.get("status") == "rejected":
        failures.append("DATASET_QUALITY_ADMISSION_REJECTED")
    if snapshot.get("status") != "materialized" or snapshot.get("reloaded_matches_original") is not True:
        failures.append("DATASET_SNAPSHOT_NOT_REPRODUCED")
    if "cross_module_reconciliation" in receipt:
        cross_module = receipt.get("cross_module_reconciliation") or {}
        if (
            cross_module.get("netplan", {}).get("admission") != "ADMITTED"
            or cross_module.get("netplan", {}).get("candidate_input") is None
            or cross_module.get("financial_reconciliation", {}).get("reconciled") is not True
        ):
            failures.append("CROSS_MODULE_RECONCILIATION_FAILED")
        try:
            read_back_receipt_financial_document(json.loads(json.dumps(cross_module)))
        except SimulatedDataValidationError as exc:
            failures.append(f"FINANCIAL_DOCUMENT_READBACK_FAILED:{exc.code}")
        cm_forecast = cross_module.get("forecast") or {}
        if cm_forecast.get("status") == "expanded":
            if (
                cm_forecast.get("dataset_snapshot_id") != snapshot.get("dataset_snapshot_id")
                or cm_forecast.get("snapshot_reused_from_persisted_readback") is not True
            ):
                failures.append("CROSS_MODULE_SNAPSHOT_ID_MISMATCH")
    if verify_rerun:
        rerun = receipt.get("rerun_idempotency")
        if not rerun or rerun.get("verified") is not True:
            failures.append("RERUN_NOT_VERIFIED")
        elif rerun.get("idempotent") is not True:
            failures.append(
                "RERUN_NOT_IDEMPOTENT:" + ",".join(rerun.get("failed_checks") or ["unknown"])
            )
    return failures


def run(args: argparse.Namespace) -> dict[str, Any]:
    import psycopg

    started = time.monotonic()
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    synthetic, seeder, digests = _load_generator(scratch)
    spec = forecast_simulated_spec(
        as_of=args.as_of,
        store_count=args.stores,
        order_history_days=args.order_days,
        seed=getattr(args, "seed", DEFAULT_SEED),
        dataset_version=getattr(args, "dataset_version", "sim-unified-v1"),
    )
    as_of = spec.as_of
    config_values = spec.to_synthetic_config_kwargs()
    dataset = synthetic.SyntheticDataset(synthetic.SyntheticConfig(**config_values))
    documents = seeder.bson_documents(dataset)
    orders = documents[SourceKind.ORDERS]
    cross_day = sum(1 for o in orders if _taipei_day(o["createdAt"]) != _taipei_day(o["updatedAt"]))

    effective_events: list[SimulatedScenarioEvent] = []
    scenario_isolation: dict[str, Any] | None = None
    if getattr(args, "include_default_scenarios", False):
        admitted_places_map, _ = filter_point_in_time_documents(
            {SourceKind.PLACE: documents.get(SourceKind.PLACE, [])},
            spec.as_of,
        )
        place_ids = [
            _native_source_id(SourceKind.PLACE, doc)
            for doc in admitted_places_map.get(SourceKind.PLACE, [])
        ]
        if place_ids:
            raw_events = default_simulated_scenario_events(spec, place_ids)
            effective_events, _ = filter_point_in_time_events(raw_events, spec.as_of)
            scenario_isolation = validate_and_separate_scenario_events(
                spec,
                documents,
                effective_events,
                guard_events=raw_events,
            )

    admin = psycopg.conninfo.conninfo_to_dict(args.admin_dsn)
    dbname = f"odp_fahb_sim_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(autocommit=True, **admin) as connection:
        connection.execute(f'CREATE DATABASE "{dbname}"')
    params = {**admin, "dbname": dbname}
    receipt: dict[str, Any] = {}
    snapshot_db_path = scratch / f"snapshot_{dbname}.sqlite3"
    try:
        with psycopg.connect(**params) as connection:
            migrations = REPO / "infra/db/migrations"
            for name in ("000001_baseline_canonical_schema.sql", "000002_data_domain_canonical_entities.sql"):
                connection.execute((migrations / name).read_text(encoding="utf-8"))
            connection.execute("CREATE SCHEMA fongniao_raw")
            for kind in (*REFERENCE_KINDS, SourceKind.ORDERS):
                connection.execute(
                    f"CREATE TABLE fongniao_raw.raw_{kind.value} (source_snapshot_id TEXT PRIMARY KEY, "
                    "content_sha256 TEXT NOT NULL, run_id TEXT NOT NULL)"
                )

        # Production constructor and validation; only the connection target is injected.
        config = DataPlaneConfig(
            mongo_uri="mongodb+srv://simulated@approved.example/fongniao_prod",
            postgres_dsn="postgresql://simulated@sql.example/oday",
            batch_size=5000,
            max_records_per_run=250_000,
        )
        store = PsycopgCanonicalStore(config, connection_factory=lambda: psycopg.connect(**params))
        store.install()

        def land_raw(kind: SourceKind, envelopes: Any) -> RawLoadResult:
            with psycopg.connect(**params) as connection:
                for envelope in envelopes:
                    connection.execute(
                        f"INSERT INTO fongniao_raw.raw_{kind.value} VALUES (%s, %s, %s) "
                        "ON CONFLICT (source_snapshot_id) DO UPDATE SET "
                        "run_id = EXCLUDED.run_id, content_sha256 = EXCLUDED.content_sha256",
                        (envelope.source_snapshot_id, envelope.content_sha256, envelope.run_id),
                    )
            return RawLoadResult(kind, len(envelopes), ())

        raw_loader = SimpleNamespace(load=land_raw)
        database = _Database({kind.value: _Collection(documents[kind]) for kind in (*REFERENCE_KINDS, SourceKind.ORDERS)})
        runner = DataPlaneRunner(
            config, source=MongoSource(config, database=database), raw_loader=raw_loader, canonical_store=store,
        )

        order_days = sorted({_taipei_day(o["createdAt"]) for o in orders})
        utc_days = sorted({o["createdAt"].astimezone(UTC).date() for o in orders})
        first_day, last_day = order_days[0], order_days[-1]
        first_utc_day, last_utc_day = utc_days[0], utc_days[-1]
        start = datetime.combine(first_day, datetime.min.time(), tzinfo=ORDERS_BUSINESS_TIMEZONE)
        end = datetime.combine(last_day + timedelta(days=2), datetime.min.time(), tzinfo=ORDERS_BUSINESS_TIMEZONE)
        max_partitions = str(max(400, len(order_days) + 5))

        def _run_backfill_cli_pass(*, resume: bool) -> list[dict[str, Any]]:
            runs_out: list[dict[str, Any]] = []
            with (
                mock.patch.object(DataPlaneConfig, "from_env", classmethod(lambda cls, environment=None: config)),
                mock.patch.object(DataPlaneRunner, "from_env", classmethod(lambda cls: runner)),
            ):
                for kinds, window_start, window_end in (
                    (REFERENCE_KINDS, as_of - timedelta(days=1), as_of),
                    ((SourceKind.ORDERS,), start, end),
                ):
                    argv = []
                    for kind in kinds:
                        argv += ["--kind", kind.value]
                    argv += [
                        "--start", window_start.astimezone(UTC).isoformat(),
                        "--end", window_end.astimezone(UTC).isoformat(),
                        "--partition-days", "1", "--max-partitions", max_partitions,
                    ]
                    if not resume:
                        # Full replay: ignore per-partition checkpoints so every
                        # source record is re-read and re-projected.
                        argv.append("--no-resume")
                    buffer = io.StringIO()
                    with contextlib.redirect_stdout(buffer):
                        exit_code = backfill.main(argv)
                    line = next(
                        value for value in buffer.getvalue().splitlines()
                        if value.startswith(backfill.BACKFILL_RECEIPT_PREFIX)
                    )
                    payload = json.loads(line[len(backfill.BACKFILL_RECEIPT_PREFIX):])
                    runs_out.append(
                        {
                            "argv": argv,
                            "exit_code": exit_code,
                            "status": payload["status"],
                            "runs": payload["runs"],
                        }
                    )
            return runs_out

        cli_runs = _run_backfill_cli_pass(resume=True)
        first_pass = summarize_backfill_cli_pass(cli_runs, resume=True)
        order_runs = [r for r in cli_runs[1]["runs"] if r["source_kind"] == "orders"]
        model_spec = MODEL_SPECS["forecastops"]
        bounds = DataBounds(
            datetime.combine(first_utc_day, datetime.min.time(), tzinfo=UTC),
            datetime.combine(last_utc_day + timedelta(days=1), datetime.min.time(), tzinfo=UTC),
            100_000,
        )
        manifest = build_simulated_manifest_receipt(
            spec,
            documents,
            generator_digests=digests,
            scenario_events=effective_events,
            filter_future=True,
            replay=True,
        )
        loaded_capture: dict[str, Any] = {}
        state = _collect_readback_state(
            params=params,
            spec=spec,
            model_spec=model_spec,
            bounds=bounds,
            first_utc_day=first_utc_day,
            last_utc_day=last_utc_day,
            expected_orders=len(orders),
            scenario_events=effective_events,
            snapshot_db_path=snapshot_db_path,
            snapshot_run_id=f"sim-readback-{dbname}-1",
            out_loaded_rows=loaded_capture,
            report_quality_rejection=True,
        )

        def reconcile_pass(
            observed: dict[str, Any], capture: dict[str, Any]
        ) -> dict[str, Any] | None:
            if observed["dataset_snapshot"]["status"] == "rejected":
                return None
            result = build_cross_module_simulated_reconciliation(
                spec=spec,
                manifest=manifest,
                forecast_loaded=capture.get("loaded"),
                forecast_dataset_snapshot=capture.get("dataset_snapshot"),
                canonical_batch_proof=capture.get("canonical_batch_proof"),
                canonical_daily_ledger_sha256=observed["canonical_daily_ledger"]["daily_ledger_sha256"],
                forecast_as_of_time=capture.get("as_of_time"),
                model_inventories=observed["model_inventories"],
            )
            observed["cross_module_reconciliation_sha256"] = result["reconciliation_sha256"]
            observed["cross_module_forecast_snapshot_id"] = result["forecast"].get(
                "dataset_snapshot_id"
            )
            return result

        cross_module = reconcile_pass(state, loaded_capture)
        rerun_idempotency: dict[str, Any] | None = None
        second_pass: dict[str, Any] | None = None
        if cross_module is not None and getattr(args, "verify_rerun", False):
            second_pass = summarize_backfill_cli_pass(
                _run_backfill_cli_pass(resume=False), resume=False
            )
            rerun_loaded_capture: dict[str, Any] = {}
            rerun_state = _collect_readback_state(
                params=params,
                spec=spec,
                model_spec=model_spec,
                bounds=bounds,
                first_utc_day=first_utc_day,
                last_utc_day=last_utc_day,
                expected_orders=len(orders),
                scenario_events=effective_events,
                snapshot_db_path=snapshot_db_path,
                snapshot_run_id=f"sim-readback-{dbname}-2",
                out_loaded_rows=rerun_loaded_capture,
                report_quality_rejection=True,
            )
            try:
                reconcile_pass(rerun_state, rerun_loaded_capture)
            except SimulatedDataValidationError as exc:
                rerun_state["cross_module_reconciliation_sha256"] = None
                rerun_state["cross_module_forecast_snapshot_id"] = None
                rerun_state["cross_module_reconciliation_error"] = str(exc)
            rerun_idempotency = evaluate_rerun_idempotency(
                first_pass=first_pass,
                second_pass=second_pass,
                first_state=state,
                second_state=rerun_state,
            )

        receipt = {
            "label": SIMULATED_LABEL,
            "statement": "Validated on SIMULATED data only. Not real-data, live, cloud or production validation.",
            "head_sha": _git("rev-parse", "HEAD").strip(),
            "worktree_clean": _git("status", "--porcelain", "--untracked-files=no").strip() == "",
            "manifest_version_sha256": manifest["manifest_version_sha256"],
            "generator": {
                "seed_commit": SEED_COMMIT,
                "sha256": digests,
                "config": {
                    **{k: v for k, v in config_values.items() if k != "as_of"},
                    "as_of": as_of.isoformat(),
                },
            },
            "source": {
                "orders": len(orders),
                "orders_selected_by_two_taipei_windows": cross_day,
                "stores": len(documents[SourceKind.PLACE]),
                "first_taipei_order_day": first_day.isoformat(),
                "last_taipei_order_day": last_day.isoformat(),
                "first_utc_order_day": first_utc_day.isoformat(),
                "last_utc_order_day": last_utc_day.isoformat(),
            },
            "native_origin": "product_ops.data_platform.backfill.main -> DataPlaneRunner -> MongoSource -> "
                             "PsycopgCanonicalStore -> ModelReadyViewInstaller -> PostgresModelReadySource.load "
                             "-> expand_forecast_horizon_rows -> prepare_model_rows -> DatasetSnapshotMaterializer",
            "doubles": ["in-process Mongo collection evaluating MongoSource's emitted query",
                        "raw landing writes the original raw_<kind> shape",
                        "disposable PostgreSQL database on loopback PostGIS, dropped afterwards"],
            "cli": [{"argv": c["argv"], "exit_code": c["exit_code"], "status": c["status"],
                     "runs": len(c["runs"])} for c in cli_runs],
            "order_runs": {
                "count": len(order_runs),
                "first_partition_key": order_runs[0]["partition_key"],
                "last_partition_key": order_runs[-1]["partition_key"],
                "statuses": dict(Counter(r["status"] for r in order_runs)),
                "processed_total": sum(r["processed_count"] for r in order_runs),
                "durable_states": state["run_states"],
            },
            "backfill_passes": {"first": first_pass, "second": second_pass},
            "canonical": state["canonical"],
            "views": state["views"],
            "forecast_store_days_utc": state["forecast_store_days_utc"],
            "forecast_training_view": state["forecast_training_view"],
            "observation_status_audit": state["observation_status_audit"],
            "segment_quality_report": state["segment_quality_report"],
            "training_contract": state["training_contract"],
            "dataset_snapshot": state["dataset_snapshot"],
            "model_inventories": state["model_inventories"],
            "scenario_isolation": scenario_isolation,
            "proves_training_or_model_quality": False,
        }
        if cross_module is not None:
            receipt["cross_module_reconciliation"] = cross_module
            receipt["cohort_denominators"] = cross_module["cohort_denominators"]
        if rerun_idempotency is not None:
            receipt["rerun_idempotency"] = rerun_idempotency
            if rerun_state["dataset_snapshot"]["status"] == "rejected":
                rerun_idempotency["rejected_snapshot"] = rerun_state["dataset_snapshot"]
    finally:
        with psycopg.connect(autocommit=True, **admin) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        if snapshot_db_path.exists():
            snapshot_db_path.unlink()
        receipt["disposable_database_dropped"] = True
        receipt["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return receipt


def synthetic_tenant(dataset: Any) -> Any:
    from apps.data_platform.identifiers import tenant_id_for_merchant

    return tenant_id_for_merchant(dataset.config.merchant_source_id)


def _assert_isolated_output(out_path: Path) -> None:
    if out_path.resolve() == HISTORICAL_READBACK_PATH.resolve():
        raise SimulatedDataValidationError(
            "HISTORICAL_READBACK_OVERWRITE_FORBIDDEN",
            f"Refusing to overwrite historical {HISTORICAL_READBACK_PATH}",
        )


def _default_simulated_g2_format() -> Any:
    """Explicit synthetic 6-combo engineering format without importing from tests/."""
    from modules.site_economics.domain.formats import (
        WASHER_LARGE_20KG_V1,
        WASHER_MEDIUM_14KG_V1,
        build_default_g2_standard_v1,
    )
    from modules.site_economics.domain.models import (
        MachineClass,
        MachineMixItem,
        MachineMixSpec,
    )

    large = replace(
        WASHER_LARGE_20KG_V1,
        model_id="SYNTHETIC-COMBO-LARGE",
        model_name="Synthetic large all-in-one",
        machine_class=MachineClass.COMBO,
    )
    medium = replace(
        WASHER_MEDIUM_14KG_V1,
        model_id="SYNTHETIC-COMBO-MEDIUM",
        model_name="Synthetic medium all-in-one",
        machine_class=MachineClass.COMBO,
    )
    return replace(
        build_default_g2_standard_v1(),
        format_version="2.0.0-engineering",
        format_name="Explicit synthetic six-combo engineering format",
        description="Synthetic assumptions only; no production source or financial admission",
        machine_mix=MachineMixSpec(
            spec_id="SYNTHETIC-G2-SIX-COMBOS",
            version="2.0.0-engineering",
            items=(MachineMixItem(large, 3), MachineMixItem(medium, 3)),
            installation_and_delivery_fee=80_000.0,
        ),
    )


def _validate_manifest_for_spec(
    spec: SimulatedDatasetSpec,
    manifest: Mapping[str, Any],
) -> None:
    """Verify manifest integrity, spec binding, tenant/store ownership, and PIT bounds."""
    if manifest.get("label") != SIMULATED_LABEL:
        raise SimulatedDataValidationError(
            "NON_SIMULATED_LABEL",
            "cross-module reconciliation requires a SIMULATED manifest",
        )
    if manifest.get("schema_version") != SIMULATION_SCHEMA_VERSION:
        raise SimulatedDataValidationError(
            "INVALID_MANIFEST_SCHEMA",
            f"Expected manifest schema_version={SIMULATION_SCHEMA_VERSION!r}, "
            f"got {manifest.get('schema_version')!r}",
        )
    manifest_version_sha256 = str(manifest.get("manifest_version_sha256") or "").strip()
    if not manifest_version_sha256:
        raise SimulatedDataValidationError(
            "INVALID_MANIFEST",
            "manifest_version_sha256 is required for cross-module reconciliation",
        )
    if manifest.get("config_sha256") != spec.config_sha256() or manifest.get("config") != spec.to_dict():
        raise SimulatedDataValidationError(
            "MANIFEST_SPEC_MISMATCH",
            "Manifest config does not match the supplied SimulatedDatasetSpec",
        )

    store_inventory = manifest.get("store_inventory")
    if not isinstance(store_inventory, list) or not store_inventory:
        raise SimulatedDataValidationError(
            "EMPTY_STORE_INVENTORY", "manifest store_inventory must be non-empty"
        )
    if len(store_inventory) != int(spec.store_count):
        raise SimulatedDataValidationError(
            "STORE_INVENTORY_MISMATCH",
            f"Expected {spec.store_count} stores in manifest store_inventory, got {len(store_inventory)}",
        )
    expected_tenant = str(spec.tenant_id)
    valid_store_ids: set[str] = set()
    for entry in store_inventory:
        if not isinstance(entry, Mapping):
            raise SimulatedDataValidationError(
                "STORE_INVENTORY_MISMATCH", "store_inventory entries must be mappings"
            )
        if str(entry.get("tenant_id")) != expected_tenant:
            raise SimulatedDataValidationError(
                "TENANT_OWNERSHIP_MISMATCH",
                f"Store tenant {entry.get('tenant_id')!r} != {expected_tenant!r}",
            )
        source_store_id = str(entry.get("source_store_id") or "").strip()
        store_id = str(entry.get("store_id") or "").strip()
        if (
            not source_store_id
            or entry.get("merchant_source_id") != spec.merchant_source_id
            or store_id != str(store_id_for_place(source_store_id))
            or store_id in valid_store_ids
        ):
            raise SimulatedDataValidationError(
                "STORE_INVENTORY_MISMATCH",
                f"Invalid or duplicate store inventory entry for {source_store_id!r}",
            )
        valid_store_ids.add(store_id)

    per_kind_sha256 = manifest.get("per_kind_sha256")
    if not isinstance(per_kind_sha256, Mapping):
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH", "manifest per_kind_sha256 is required"
        )
    expected_operational_sha = sha256_json(dict(per_kind_sha256))
    if manifest.get("operational_content_sha256") != expected_operational_sha:
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH",
            "manifest operational_content_sha256 does not match per_kind_sha256",
        )

    scenario_isolation = manifest.get("scenario_isolation")
    if not isinstance(scenario_isolation, Mapping):
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH", "manifest scenario_isolation is required"
        )
    scenario_events = scenario_isolation.get("events")
    if not isinstance(scenario_events, list):
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH", "manifest scenario_isolation.events must be a list"
        )
    expected_scenario_sha = sha256_json(scenario_events)
    if (
        scenario_isolation.get("scenario_content_sha256") != expected_scenario_sha
        or manifest.get("scenario_content_sha256") != expected_scenario_sha
    ):
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH",
            "manifest scenario_content_sha256 does not match scenario_isolation.events",
        )
    for evt in scenario_events:
        if not isinstance(evt, Mapping):
            raise SimulatedDataValidationError(
                "INVALID_SCENARIO_EVENT", "Serialized scenario event must be a mapping"
            )
        if str(evt.get("tenant_id")) != expected_tenant or str(evt.get("store_id")) not in valid_store_ids:
            raise SimulatedDataValidationError(
                "TENANT_OWNERSHIP_MISMATCH",
                f"Scenario event {evt.get('event_id')!r} does not belong to batch tenant/stores",
            )
        injected_at = _parse_as_of(evt["injected_at"])
        effective_from = _parse_as_of(evt["effective_from"])
        if injected_at > spec.as_of or effective_from > spec.as_of:
            raise SimulatedDataValidationError(
                "FUTURE_INFORMATION_LEAKAGE",
                f"Scenario event {evt.get('event_id')!r} crosses as_of={spec.as_of.isoformat()}",
            )

    population_comparison = manifest.get("store_population_comparison")
    population_comparison_sha256 = manifest.get("store_population_comparison_sha256")
    if population_comparison is not None:
        if not isinstance(population_comparison, Mapping):
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest store_population_comparison must be a mapping or null",
            )
        expected_comp_sha = sha256_json(
            {k: v for k, v in population_comparison.items() if k != "comparison_sha256"}
        )
        if (
            population_comparison.get("comparison_sha256") != expected_comp_sha
            or population_comparison_sha256 != expected_comp_sha
        ):
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest store_population_comparison_sha256 does not match comparison content",
            )
    elif population_comparison_sha256 is not None:
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH",
            "manifest store_population_comparison_sha256 must be null when comparison is absent",
        )

    generator = manifest.get("generator")
    if not isinstance(generator, Mapping):
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH", "manifest generator metadata is required"
        )
    excluded_future_documents = manifest.get("excluded_future_documents")
    excluded_future_events = manifest.get("excluded_future_events")
    if not isinstance(excluded_future_documents, list) or not isinstance(excluded_future_events, list):
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH",
            "manifest excluded_future_documents and excluded_future_events must be lists",
        )
    snapshot_set_checksum_by_kind = manifest.get("snapshot_set_checksum_by_kind")
    if not isinstance(snapshot_set_checksum_by_kind, Mapping):
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH",
            "manifest snapshot_set_checksum_by_kind is required",
        )
    manifest_core = {
        "schema_version": SIMULATION_SCHEMA_VERSION,
        "config_sha256": spec.config_sha256(),
        "generator": {
            "seed_commit": generator.get("seed_commit"),
            "sha256": generator.get("sha256"),
        },
        "operational_content_sha256": expected_operational_sha,
        "scenario_content_sha256": expected_scenario_sha,
        "store_inventory_sha256": sha256_json(store_inventory),
        "store_population_comparison_sha256": population_comparison_sha256,
        "per_kind_sha256": dict(per_kind_sha256),
        "snapshot_set_checksum_by_kind": dict(snapshot_set_checksum_by_kind),
        "excluded_future_documents": excluded_future_documents,
        "excluded_future_events": excluded_future_events,
    }
    if "reconciliation" in manifest:
        rec = manifest.get("reconciliation")
        if (
            not isinstance(rec, Mapping)
            or rec.get("every_order_landed_once") is not True
            or rec.get("reconciled") is not True
            or rec.get("snapshot_set_verified") is not True
        ):
            raise SimulatedDataValidationError(
                "MANIFEST_RECONCILIATION_INVALID",
                "manifest reconciliation must verify every_order_landed_once, reconciled, and snapshot_set_verified",
            )
        rec_per_kind = rec.get("per_kind_sha256")
        rec_snap_checksums = rec.get("snapshot_set_checksum_by_kind")
        rec_place_geo = rec.get("place_geography_by_store")
        empty_kind_sha = sha256_json([])
        if (
            not isinstance(rec_per_kind, Mapping)
            or rec_per_kind.get(SourceKind.ORDERS.value)
            != per_kind_sha256.get(SourceKind.ORDERS.value, empty_kind_sha)
            or rec_per_kind.get(SourceKind.PLACE.value)
            != per_kind_sha256.get(SourceKind.PLACE.value, empty_kind_sha)
        ):
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation per_kind_sha256 does not match manifest per_kind_sha256",
            )
        if (
            not isinstance(rec_snap_checksums, Mapping)
            or dict(rec_snap_checksums) != dict(snapshot_set_checksum_by_kind)
        ):
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation snapshot_set_checksum_by_kind does not match manifest",
            )
        if not isinstance(rec_place_geo, Mapping):
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation place_geography_by_store must be a mapping",
            )
        recomputed_place_geo_sha = _compute_place_geography_proof_sha256(rec_place_geo)
        if rec.get("place_geography_proof_sha256") != recomputed_place_geo_sha:
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation place_geography_proof_sha256 does not match geography content",
            )
        rec_settled_raw = rec.get("settled_utc_dates")
        if not isinstance(rec_settled_raw, list):
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation settled_utc_dates must be a list",
            )
        try:
            rec_settled_dates = [_coerce_date(d) for d in rec_settled_raw]
        except (SimulatedDataValidationError, TypeError, ValueError) as exc:
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation settled_utc_dates contains invalid dates",
            ) from exc
        if len(rec_settled_dates) != len(set(rec_settled_dates)):
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation settled_utc_dates must not contain duplicates",
            )
        if any(d > spec.as_of.date() for d in rec_settled_dates):
            raise SimulatedDataValidationError(
                "FUTURE_INFORMATION_LEAKAGE",
                f"manifest reconciliation settled_utc_dates crosses as_of={spec.as_of.date().isoformat()}",
            )
        recomputed_settled_sha = _compute_settled_utc_dates_sha256(rec_settled_dates)
        if rec.get("settled_utc_dates_sha256") != recomputed_settled_sha:
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation settled_utc_dates_sha256 does not match settled_utc_dates",
            )
        recomputed_rec_core_sha = _compute_reconciliation_core_sha256(
            first_utc_order_date=rec.get("first_utc_order_date"),
            last_utc_order_date=rec.get("last_utc_order_date"),
            settled_utc_dates_sha256=recomputed_settled_sha,
            daily_revenue_proof_sha256=str(rec.get("daily_revenue_proof_sha256") or ""),
            place_geography_proof_sha256=recomputed_place_geo_sha,
            snapshot_set_checksum_by_kind=rec_snap_checksums,
            per_kind_sha256=rec_per_kind,
        )
        if manifest.get("reconciliation_core_sha256") != recomputed_rec_core_sha:
            raise SimulatedDataValidationError(
                "MANIFEST_CONTENT_HASH_MISMATCH",
                "manifest reconciliation_core_sha256 does not match reconciliation content",
            )
        manifest_core["reconciliation_core_sha256"] = recomputed_rec_core_sha
    if sha256_json(manifest_core) != manifest_version_sha256:
        raise SimulatedDataValidationError(
            "MANIFEST_CONTENT_HASH_MISMATCH",
            "manifest_version_sha256 does not match recomputed manifest content hash",
        )


def _validate_canonical_batch_proof_for_manifest(
    spec: SimulatedDatasetSpec,
    manifest: Mapping[str, Any],
    proof: SimulatedBatchCanonicalProof,
    *,
    canonical_daily_ledger_sha256: str | None = None,
) -> bool:
    """Verify one canonical batch proof matches manifest orders, place, and content hashes.

    Returns whether the ledger's run-observed clocks are bound to a canonical readback
    receipt: ``canonical_daily_ledger_sha256`` from the caller's canonical readback, or
    else the manifest reconciliation run that produced this proof. A receipt that does
    not match is rejected; no receipt leaves the clocks unverified (callers keep any
    clock-dependent admission unknown).
    """
    expected_tenant = str(spec.tenant_id)
    valid_store_ids = {str(entry["store_id"]) for entry in manifest["store_inventory"]}
    per_kind_sha256 = manifest.get("per_kind_sha256") or {}
    snap_checksums = manifest.get("snapshot_set_checksum_by_kind") or {}
    rec = manifest.get("reconciliation")

    if proof.tenant_id != expected_tenant:
        raise SimulatedDataValidationError(
            "BATCH_PROOF_TENANT_MISMATCH",
            f"Canonical proof tenant {proof.tenant_id!r} != {expected_tenant!r}",
        )
    empty_kind_sha = sha256_json([])
    if (
        not proof.orders_per_kind_sha256
        or proof.orders_per_kind_sha256
        != per_kind_sha256.get(SourceKind.ORDERS.value, empty_kind_sha)
    ):
        raise SimulatedDataValidationError(
            "BATCH_PROOF_ORDERS_MANIFEST_MISMATCH",
            "Canonical proof orders content hash does not match manifest per_kind_sha256.orders",
        )
    if (
        not proof.place_per_kind_sha256
        or proof.place_per_kind_sha256
        != per_kind_sha256.get(SourceKind.PLACE.value, empty_kind_sha)
    ):
        raise SimulatedDataValidationError(
            "BATCH_PROOF_PLACE_MANIFEST_MISMATCH",
            "Canonical proof place content hash does not match manifest per_kind_sha256.place",
        )
    if proof.order_snapshot_set_checksum != snap_checksums.get(SourceKind.ORDERS.value):
        raise SimulatedDataValidationError(
            "BATCH_PROOF_ORDERS_MANIFEST_MISMATCH",
            "Canonical proof order snapshot-set checksum does not match manifest",
        )
    if (
        not proof.place_snapshot_set_checksum
        or proof.place_snapshot_set_checksum != snap_checksums.get(SourceKind.PLACE.value)
    ):
        raise SimulatedDataValidationError(
            "BATCH_PROOF_PLACE_MANIFEST_MISMATCH",
            "Canonical proof place snapshot-set checksum does not match manifest",
        )
    recomputed_rev_sha = _compute_daily_revenue_proof_sha256(proof.daily_ledger)
    if proof.daily_revenue_proof_sha256 != recomputed_rev_sha:
        raise SimulatedDataValidationError(
            "BATCH_PROOF_CONTENT_MISMATCH",
            "Canonical proof daily_revenue_proof_sha256 does not match daily_ledger content",
        )
    if proof.daily_ledger_sha256 != _compute_daily_ledger_sha256(proof.daily_ledger):
        raise SimulatedDataValidationError(
            "BATCH_PROOF_CONTENT_MISMATCH",
            "Canonical proof daily_ledger_sha256 does not match daily_ledger fields "
            f"{list(CANONICAL_DAILY_LEDGER_FIELDS)}",
        )
    for (sid, day), entry in proof.daily_ledger.items():
        if tuple(entry) != CANONICAL_DAILY_LEDGER_FIELDS:
            raise SimulatedDataValidationError(
                "BATCH_PROOF_CONTENT_MISMATCH",
                f"Canonical proof daily_ledger entry ({sid}, {day.isoformat()}) fields "
                f"{list(entry)} != {list(CANONICAL_DAILY_LEDGER_FIELDS)}",
            )
    if set(proof.place_geographies.keys()) != valid_store_ids:
        raise SimulatedDataValidationError(
            "BATCH_PROOF_PLACE_MANIFEST_MISMATCH",
            "Canonical proof place_geographies store set does not match manifest store_inventory",
        )
    for sid, geo in proof.place_geographies.items():
        if str(geo.get("tenant_id")) != expected_tenant or not str(
            geo.get("source_snapshot_id") or ""
        ).strip():
            raise SimulatedDataValidationError(
                "BATCH_PROOF_PLACE_MANIFEST_MISMATCH",
                f"Canonical proof place geography for {sid!r} has invalid tenant or snapshot lineage",
            )
    recomputed_place_sha = _compute_place_geography_proof_sha256(proof.place_geographies)
    if proof.place_geography_proof_sha256 != recomputed_place_sha:
        raise SimulatedDataValidationError(
            "BATCH_PROOF_CONTENT_MISMATCH",
            "Canonical proof place_geography_proof_sha256 does not match place_geographies content",
        )
    if (
        proof.first_utc_order_date is None
        or proof.last_utc_order_date is None
        or proof.first_utc_order_date > proof.last_utc_order_date
        or proof.last_utc_order_date > spec.as_of.date()
    ):
        raise SimulatedDataValidationError(
            "FORECAST_BATCH_PERIOD_INVALID",
            f"Canonical proof UTC order period {proof.first_utc_order_date}..{proof.last_utc_order_date} "
            f"is invalid for as_of={spec.as_of.date()}",
        )
    for (sid, day) in proof.daily_ledger:
        if sid not in valid_store_ids:
            raise SimulatedDataValidationError(
                "BATCH_PROOF_CONTENT_MISMATCH",
                f"Canonical proof daily_ledger store {sid!r} is not in manifest store_inventory",
            )
        if day < proof.first_utc_order_date or day > proof.last_utc_order_date or day > spec.as_of.date():
            raise SimulatedDataValidationError(
                "BATCH_PROOF_CONTENT_MISMATCH",
                f"Canonical proof daily_ledger date {day.isoformat()} is outside declared batch period",
            )
    if not isinstance(rec, Mapping):
        raise SimulatedDataValidationError(
            "MANIFEST_RECONCILIATION_REQUIRED",
            "Independent manifest reconciliation evidence is required to verify canonical_batch_proof",
        )
    rec_settled_dates = frozenset(_coerce_date(d) for d in rec["settled_utc_dates"])
    unverified_settled_dates = proof.settled_utc_dates - rec_settled_dates
    if unverified_settled_dates:
        raise SimulatedDataValidationError(
            "BATCH_PROOF_SETTLED_DATES_MISMATCH",
            "Canonical proof settled_utc_dates claims dates outside manifest reconciliation settled coverage",
        )
    rec_first = rec.get("first_utc_order_date")
    rec_last = rec.get("last_utc_order_date")
    if (
        proof.first_utc_order_date.isoformat() != rec_first
        or proof.last_utc_order_date.isoformat() != rec_last
    ):
        raise SimulatedDataValidationError(
            "FORECAST_DATE_OUT_OF_BATCH_PERIOD",
            "Canonical proof UTC order period does not match manifest reconciliation period",
        )
    if proof.daily_revenue_proof_sha256 != rec.get("daily_revenue_proof_sha256"):
        raise SimulatedDataValidationError(
            "BATCH_PROOF_CONTENT_MISMATCH",
            "Canonical proof daily revenue digest does not match manifest reconciliation",
        )
    if proof.place_geography_proof_sha256 != rec.get("place_geography_proof_sha256"):
        raise SimulatedDataValidationError(
            "BATCH_PROOF_PLACE_MANIFEST_MISMATCH",
            "Canonical proof place geography digest does not match manifest reconciliation",
        )
    expected_ledger_sha = (
        canonical_daily_ledger_sha256
        if canonical_daily_ledger_sha256 is not None
        else rec.get("daily_ledger_sha256")
    )
    if not expected_ledger_sha:
        return False
    if proof.daily_ledger_sha256 != expected_ledger_sha:
        raise SimulatedDataValidationError(
            "BATCH_PROOF_CONTENT_MISMATCH",
            "Canonical proof daily ledger (clocks, transaction counts, H3 attribution) does "
            "not match the canonical readback receipt",
        )
    return True


def _coerce_utc_datetime(value: Any, *, field_name: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif value in (None, ""):
        raise SimulatedDataValidationError(
            "INVALID_FORECAST_ROW", f"Forecast row missing {field_name}"
        )
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _coerce_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value in (None, ""):
        raise SimulatedDataValidationError("INVALID_FORECAST_ROW", "Forecast row missing date")
    return date.fromisoformat(str(value))


def _validate_forecast_daily_rows_for_batch(
    spec: SimulatedDatasetSpec,
    manifest: Mapping[str, Any],
    *,
    forecast_loaded: LoadedModelReadyRows | None = None,
    forecast_daily_rows: Sequence[Mapping[str, Any]] | None = None,
    canonical_batch_proof: SimulatedBatchCanonicalProof | None = None,
    forecast_dataset_snapshot: Any | None = None,
    as_of_time: datetime,
    historical_correction_policy: HistoricalCorrectionPolicy,
) -> tuple[Any, str | None, bool]:
    """Validate Forecast daily rows against manifest period, canonical lineage, and persisted snapshot."""
    from modules.learninghub.domain.dataset_snapshot import build_dataset_snapshot
    from product_ops.modeling.release import prepare_model_rows

    rows: Sequence[Mapping[str, Any]] = (
        forecast_loaded.rows
        if forecast_loaded is not None
        else (forecast_daily_rows if forecast_daily_rows is not None else ())
    )
    if not rows:
        raise SimulatedDataValidationError(
            "EMPTY_FORECAST_ROWS", "forecast_daily_rows must be non-empty when supplied"
        )
    rec = manifest.get("reconciliation")
    manifest_first_str = rec.get("first_utc_order_date") if isinstance(rec, Mapping) else None
    manifest_last_str = rec.get("last_utc_order_date") if isinstance(rec, Mapping) else None
    if not manifest_first_str or not manifest_last_str:
        raise SimulatedDataValidationError(
            "FORECAST_BATCH_PERIOD_MISSING",
            "Manifest reconciliation must declare first_utc_order_date and last_utc_order_date",
        )
    manifest_first = date.fromisoformat(str(manifest_first_str))
    manifest_last = date.fromisoformat(str(manifest_last_str))
    if manifest_first > manifest_last or manifest_last > spec.as_of.date():
        raise SimulatedDataValidationError(
            "FORECAST_BATCH_PERIOD_INVALID",
            f"Manifest batch period {manifest_first}..{manifest_last} is invalid for as_of={spec.as_of.date()}",
        )

    expected_tenant = str(spec.tenant_id)
    valid_store_ids = {str(entry["store_id"]) for entry in manifest["store_inventory"]}
    forecast_spec = MODEL_SPECS["forecastops"]
    for row in rows:
        row_tenant = str(row.get("tenant_id") or "").strip()
        if row_tenant != expected_tenant:
            raise SimulatedDataValidationError(
                "FORECAST_TENANT_MISMATCH",
                f"Forecast row tenant {row_tenant!r} does not match batch tenant {expected_tenant!r}",
            )
        row_store = str(row.get("store_id") or "").strip()
        if row_store not in valid_store_ids:
            raise SimulatedDataValidationError(
                "FORECAST_STORE_NOT_IN_BATCH",
                f"Forecast row store {row_store!r} is not in manifest store_inventory",
            )
        view_name = str(row.get("view_name") or "").strip().removeprefix("model_ready.")
        view_version = str(row.get("view_version") or "").strip()
        if view_name != "forecast_training_view" or view_version != forecast_spec.expected_view_version:
            raise SimulatedDataValidationError(
                "FORECAST_VIEW_VERSION_MISMATCH",
                f"Forecast row view {view_name!r}@{view_version!r} does not match "
                f"forecast_training_view@{forecast_spec.expected_view_version!r}",
            )
        row_dataset_version = row.get("dataset_version")
        if row_dataset_version not in (None, "") and str(row_dataset_version) != spec.dataset_version:
            raise SimulatedDataValidationError(
                "FORECAST_DATASET_VERSION_MISMATCH",
                f"Forecast row dataset_version {row_dataset_version!r} != {spec.dataset_version!r}",
            )
        row_date = _coerce_date(row.get("date"))
        if row_date > spec.as_of.date():
            raise SimulatedDataValidationError(
                "FUTURE_FORECAST_ROW",
                f"Forecast row date {row_date.isoformat()} exceeds batch as_of date {spec.as_of.date().isoformat()}",
            )
        if row_date < manifest_first or row_date > manifest_last:
            raise SimulatedDataValidationError(
                "FORECAST_DATE_OUT_OF_BATCH_PERIOD",
                f"Forecast row date {row_date.isoformat()} is outside manifest batch period "
                f"{manifest_first.isoformat()}..{manifest_last.isoformat()}",
            )
        for ts_field in ("feature_snapshot_time", "prediction_origin_time", "label_maturity_time"):
            ts_value = _coerce_utc_datetime(row.get(ts_field), field_name=ts_field)
            if ts_value > as_of_time:
                raise SimulatedDataValidationError(
                    "FUTURE_FORECAST_ROW",
                    f"Forecast row {ts_field}={ts_value.isoformat()} exceeds cutoff {as_of_time.isoformat()}",
                )

    if canonical_batch_proof is None:
        raise SimulatedDataValidationError(
            "FORECAST_CANONICAL_PROOF_REQUIRED",
            "Authoritative canonical_batch_proof is required to verify Forecast rows",
        )
    if canonical_batch_proof.tenant_id != expected_tenant:
        raise SimulatedDataValidationError(
            "FORECAST_TENANT_MISMATCH",
            f"Canonical proof tenant {canonical_batch_proof.tenant_id!r} != {expected_tenant!r}",
        )
    if (
        canonical_batch_proof.first_utc_order_date != manifest_first
        or canonical_batch_proof.last_utc_order_date != manifest_last
    ):
        raise SimulatedDataValidationError(
            "FORECAST_DATE_OUT_OF_BATCH_PERIOD",
            "Canonical proof UTC order period does not match manifest reconciliation period",
        )
    expected_order_checksum = (
        rec.get("snapshot_set_checksum_by_kind", {}).get(SourceKind.ORDERS.value)
        if isinstance(rec, Mapping)
        else None
    )
    if canonical_batch_proof.order_snapshot_set_checksum != expected_order_checksum:
        raise SimulatedDataValidationError(
            "FORECAST_LINEAGE_PROOF_MISMATCH",
            "Canonical proof order snapshot-set checksum does not match manifest reconciliation",
        )
    expected_daily_proof_sha = (
        rec.get("daily_revenue_proof_sha256") if isinstance(rec, Mapping) else None
    )
    if canonical_batch_proof.daily_revenue_proof_sha256 != expected_daily_proof_sha:
        raise SimulatedDataValidationError(
            "FORECAST_CONTENT_PROOF_MISMATCH",
            "Canonical proof daily revenue digest does not match manifest reconciliation",
        )

    ledger = canonical_batch_proof.daily_ledger
    for row in rows:
        row_store = str(row["store_id"])
        row_date = _coerce_date(row["date"])
        expected_day = ledger.get((row_store, row_date))
        if expected_day is None:
            raise SimulatedDataValidationError(
                "FORECAST_ROW_NOT_IN_CANONICAL_BATCH",
                f"Forecast row ({row_store}, {row_date.isoformat()}) is absent from canonical batch ledger",
            )
        try:
            actual_rev = float(row["daily_net_revenue"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SimulatedDataValidationError(
                "FORECAST_CONTENT_MISMATCH",
                f"Forecast row ({row_store}, {row_date.isoformat()}) has invalid daily_net_revenue",
            ) from exc
        if not math.isfinite(actual_rev) or not math.isclose(
            actual_rev,
            float(expected_day["daily_net_revenue"]),
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            raise SimulatedDataValidationError(
                "FORECAST_CONTENT_MISMATCH",
                f"Forecast row ({row_store}, {row_date.isoformat()}) daily_net_revenue {actual_rev} "
                f"does not match canonical batch value {expected_day['daily_net_revenue']}",
            )
        expected_window_snaps = sorted(
            {
                snap
                for offset in range(29)
                if (entry := ledger.get((row_store, row_date - timedelta(days=offset)))) is not None
                for snap in entry["source_snapshot_ids"]
            }
        )
        raw_snaps = row.get("source_snapshot_ids") or ()
        if isinstance(raw_snaps, str):
            raw_snaps = (raw_snaps,)
        actual_snaps = sorted(str(s).strip() for s in raw_snaps if str(s).strip())
        if actual_snaps != expected_window_snaps:
            raise SimulatedDataValidationError(
                "FORECAST_SOURCE_SNAPSHOT_MISMATCH",
                f"Forecast row ({row_store}, {row_date.isoformat()}) source_snapshot_ids do not match canonical lineage",
            )
        day_close = datetime.combine(row_date + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        min_label_maturity = max(
            day_close,
            _coerce_utc_datetime(
                expected_day["max_observation_time"], field_name="max_observation_time"
            ),
        )
        row_label_maturity = _coerce_utc_datetime(
            row.get("label_maturity_time"), field_name="label_maturity_time"
        )
        if row_label_maturity < min_label_maturity:
            raise SimulatedDataValidationError(
                "FORECAST_CONTENT_MISMATCH",
                f"Forecast row ({row_store}, {row_date.isoformat()}) label_maturity_time "
                f"{row_label_maturity.isoformat()} precedes canonical maturity {min_label_maturity.isoformat()}",
            )
        prior_days = [row_date - timedelta(days=offset) for offset in range(28, 0, -1)]
        if not all((row_store, d) in ledger for d in prior_days):
            raise SimulatedDataValidationError(
                "FORECAST_CONTENT_MISMATCH",
                f"Forecast row ({row_store}, {row_date.isoformat()}) lacks 28 consecutive prior days in canonical ledger",
            )
        prior_revs = [float(ledger[(row_store, d)]["daily_net_revenue"]) for d in prior_days]
        expected_features = {
            "revenue_lag_1": float(ledger[(row_store, row_date - timedelta(days=1))]["daily_net_revenue"]),
            "revenue_lag_7": float(ledger[(row_store, row_date - timedelta(days=7))]["daily_net_revenue"]),
            "rolling_mean_7": sum(prior_revs[-7:]) / 7.0,
            "rolling_mean_28": sum(prior_revs) / 28.0,
        }
        for feat_name, expected_val in expected_features.items():
            try:
                actual_val = float(row[feat_name])
            except (KeyError, TypeError, ValueError) as exc:
                raise SimulatedDataValidationError(
                    "FORECAST_CONTENT_MISMATCH",
                    f"Forecast row ({row_store}, {row_date.isoformat()}) has invalid {feat_name}",
                ) from exc
            if not math.isfinite(actual_val) or not math.isclose(
                actual_val, expected_val, rel_tol=0.0, abs_tol=1e-6
            ):
                raise SimulatedDataValidationError(
                    "FORECAST_CONTENT_MISMATCH",
                    f"Forecast row ({row_store}, {row_date.isoformat()}) {feat_name} {actual_val} "
                    f"does not match canonical batch value {expected_val}",
                )

    if forecast_loaded is None:
        raise SimulatedDataValidationError(
            "FORECAST_LOADED_ROWS_REQUIRED",
            "LoadedModelReadyRows with original query_sha256 and bounds is required to reuse snapshot identity",
        )
    if not str(forecast_loaded.query_sha256 or "").strip():
        raise SimulatedDataValidationError(
            "FORECAST_LOADED_ROWS_REQUIRED",
            "LoadedModelReadyRows must carry a non-empty query_sha256",
        )
    manifest_start_dt = datetime.combine(manifest_first, datetime.min.time(), tzinfo=UTC)
    manifest_end_dt = datetime.combine(
        manifest_last + timedelta(days=1), datetime.min.time(), tzinfo=UTC
    )
    if (
        forecast_loaded.bounds.start > manifest_start_dt
        or forecast_loaded.bounds.end < manifest_end_dt
    ):
        raise SimulatedDataValidationError(
            "FORECAST_DATE_OUT_OF_BATCH_PERIOD",
            "LoadedModelReadyRows bounds do not cover the manifest batch period",
        )

    expansion = expand_forecast_horizon_samples(
        forecast_loaded.rows,
        historical_correction_policy=historical_correction_policy,
    )
    if not expansion.rows:
        # The correction policy excluded every complete origin: no snapshot can exist, the
        # readback reports zero admitted rows with the affected-origin receipts, and the
        # training entry (expand_forecast_horizon_rows) still refuses this batch.
        if forecast_dataset_snapshot is not None:
            raise SimulatedDataValidationError(
                "FORECAST_SNAPSHOT_MISMATCH",
                f"Persisted dataset snapshot {forecast_dataset_snapshot.dataset_snapshot_id} exists "
                "for a batch with zero admitted horizon rows",
            )
        return expansion, None, False
    snapshot_as_of = max(r["label_maturity_time"] for r in expansion.rows)
    if snapshot_as_of > as_of_time:
        raise SimulatedDataValidationError(
            "IMMATURE_SNAPSHOT_AS_OF",
            f"Expanded snapshot label_maturity_time {snapshot_as_of.isoformat()} exceeds {as_of_time.isoformat()}",
        )
    prepared = prepare_model_rows(forecast_spec, replace(forecast_loaded, as_of_time=snapshot_as_of))
    expected_snapshot = build_dataset_snapshot(
        [row.mapping for row in prepared],
        require_training_eligible=True,
    )
    if forecast_dataset_snapshot is not None:
        if (
            forecast_dataset_snapshot.dataset_snapshot_id != expected_snapshot.dataset_snapshot_id
            or dict(forecast_dataset_snapshot.view_versions) != dict(expected_snapshot.view_versions)
            or forecast_dataset_snapshot.feature_snapshot_time != expected_snapshot.feature_snapshot_time
            or forecast_dataset_snapshot.prediction_origin_time != expected_snapshot.prediction_origin_time
            or forecast_dataset_snapshot.time_range != expected_snapshot.time_range
            or tuple(sorted(forecast_dataset_snapshot.source_snapshot_ids))
            != tuple(sorted(expected_snapshot.source_snapshot_ids))
            or forecast_dataset_snapshot.entity_count != expected_snapshot.entity_count
            or len(forecast_dataset_snapshot.records) != len(expected_snapshot.records)
        ):
            raise SimulatedDataValidationError(
                "FORECAST_SNAPSHOT_MISMATCH",
                f"Persisted dataset snapshot {forecast_dataset_snapshot.dataset_snapshot_id} does not match "
                f"validated batch snapshot {expected_snapshot.dataset_snapshot_id}",
            )
        persisted_records = sorted(
            forecast_dataset_snapshot.records, key=lambda r: (r.view_name, r.entity_id)
        )
        expected_records = sorted(
            expected_snapshot.records, key=lambda r: (r.view_name, r.entity_id)
        )
        for persisted_rec, expected_rec in zip(persisted_records, expected_records, strict=True):
            if not _model_ready_records_equal(persisted_rec, expected_rec):
                raise SimulatedDataValidationError(
                    "FORECAST_SNAPSHOT_MISMATCH",
                    f"Persisted snapshot record {persisted_rec.entity_id!r} content or clocks "
                    "do not match validated batch records",
                )
        return expansion, forecast_dataset_snapshot.dataset_snapshot_id, True
    return expansion, expected_snapshot.dataset_snapshot_id, False


def _values_equal_or_close(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        lf, rf = float(left), float(right)
        return math.isfinite(lf) and math.isfinite(rf) and math.isclose(
            lf, rf, rel_tol=0.0, abs_tol=1e-6
        )
    return left == right


def _mappings_equal_or_close(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    if set(left.keys()) != set(right.keys()):
        return False
    return all(_values_equal_or_close(left[k], right[k]) for k in left)


def _model_ready_records_equal(persisted: Any, expected: Any) -> bool:
    return (
        persisted.view_name == expected.view_name
        and persisted.view_version == expected.view_version
        and persisted.entity_id == expected.entity_id
        and persisted.feature_snapshot_time == expected.feature_snapshot_time
        and persisted.prediction_origin_time == expected.prediction_origin_time
        and persisted.label_maturity_time == expected.label_maturity_time
        and persisted.training_as_of_time == expected.training_as_of_time
        and tuple(sorted(persisted.source_snapshot_ids))
        == tuple(sorted(expected.source_snapshot_ids))
        and persisted.is_training_eligible == expected.is_training_eligible
        and persisted.is_scoring_eligible == expected.is_scoring_eligible
        and persisted.exclusion_reason == expected.exclusion_reason
        and _values_equal_or_close(persisted.data_quality_score, expected.data_quality_score)
        and _values_equal_or_close(persisted.confidence, expected.confidence)
        and _mappings_equal_or_close(persisted.features, expected.features)
        and _mappings_equal_or_close(persisted.labels, expected.labels)
    )


def _verify_inventory_cohort_identity(
    inv: Mapping[str, Any] | None,
    *,
    expected_tenant_id: str,
    expected_store_ids: Sequence[str],
    tenant_mismatch_code: str,
    cohort_mismatch_code: str,
    label: str,
) -> bool:
    """Validate inventory tenant & store cohort; return False when identity evidence is absent."""
    if inv is None or not expected_tenant_id or not expected_store_ids:
        return False
    inv_tenant = str(inv.get("tenant_id") or "").strip()
    if inv_tenant and inv_tenant != expected_tenant_id:
        raise SimulatedDataValidationError(
            tenant_mismatch_code,
            f"Inventory {label!r} tenant {inv_tenant!r} does not match expected {expected_tenant_id!r}",
        )
    raw_tenant_count = inv.get("tenant_count")
    if raw_tenant_count is not None and int(raw_tenant_count) > 1:
        raise SimulatedDataValidationError(
            tenant_mismatch_code,
            f"Inventory {label!r} contains {raw_tenant_count} tenants; expected single tenant {expected_tenant_id!r}",
        )
    raw_store_ids = inv.get("store_ids")
    expected_sorted = sorted(str(s) for s in expected_store_ids)
    if raw_store_ids is not None:
        if isinstance(raw_store_ids, (str, bytes)) or not isinstance(raw_store_ids, Sequence):
            raise SimulatedDataValidationError(
                cohort_mismatch_code,
                f"Inventory {label!r} store_ids must be a sequence of store IDs",
            )
        actual_sorted = sorted(str(s) for s in raw_store_ids)
        if actual_sorted != expected_sorted:
            raise SimulatedDataValidationError(
                cohort_mismatch_code,
                f"Inventory {label!r} store_ids ({len(actual_sorted)} stores) do not match "
                f"expected cohort ({len(expected_sorted)} stores)",
            )
    return bool(inv_tenant) and raw_store_ids is not None


def build_cohort_denominator_ledger(
    *,
    forecast_spec: SimulatedDatasetSpec,
    manifest: Mapping[str, Any],
    model_inventories: Mapping[str, Mapping[str, Any]] | None = None,
    forecast_eligible_daily_rows: int | None = None,
    forecast_horizon_rows_by_weeks: Mapping[str, int] | None = None,
    forecast_exclusion_reason_counts: Mapping[str, int] | None = None,
    opening_cohort_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Explicitly separate transaction, opening-only, and model-ready denominators; never default unknown to 0."""
    per_kind_counts = manifest.get("per_kind_counts") or {}
    inventories = dict(model_inventories or {})
    expected_forecast_tenant = str(forecast_spec.tenant_id)
    manifest_store_ids = sorted(
        str(entry["store_id"])
        for entry in (manifest.get("store_inventory") or ())
        if isinstance(entry, Mapping) and entry.get("store_id")
    )
    outer_cohort_complete = len(manifest_store_ids) == int(forecast_spec.store_count)
    verified_inventories: dict[str, bool] = {}
    for model_key, inv in inventories.items():
        if inv is None:
            verified_inventories[model_key] = False
            continue
        verified_inventories[model_key] = (
            _verify_inventory_cohort_identity(
                inv,
                expected_tenant_id=expected_forecast_tenant,
                expected_store_ids=manifest_store_ids,
                tenant_mismatch_code="INVENTORY_TENANT_MISMATCH",
                cohort_mismatch_code="INVENTORY_COHORT_MISMATCH",
                label=model_key,
            )
            and outer_cohort_complete
        )
    comparison = manifest.get("store_population_comparison")
    comparison_right = (
        comparison.get("right")
        if isinstance(comparison, Mapping) and isinstance(comparison.get("right"), Mapping)
        else None
    )
    comparison_reasons = (
        list(comparison.get("non_mappable_reasons") or [])
        if isinstance(comparison, Mapping)
        else []
    )

    resolved_horizon_counts: dict[str, int | None]
    if forecast_horizon_rows_by_weeks is not None:
        resolved_horizon_counts = {
            str(hw): int(forecast_horizon_rows_by_weeks.get(str(hw), 0))
            for hw in FORECASTOPS_HORIZON_WEEKS
        }
        forecast_horizon_total: int | None = sum(
            v for v in resolved_horizon_counts.values() if v is not None
        )
        horizon_status = "measured"
    else:
        resolved_horizon_counts = {str(hw): None for hw in FORECASTOPS_HORIZON_WEEKS}
        forecast_horizon_total = None
        horizon_status = "unknown_unmeasured"

    forecast_inv = inventories.get("forecastops")
    forecast_inv_verified = verified_inventories.get("forecastops", False)
    resolved_daily_rows: int | None
    if forecast_eligible_daily_rows is not None:
        resolved_daily_rows = int(forecast_eligible_daily_rows)
        daily_status = "measured"
    elif (
        forecast_inv is not None
        and forecast_inv_verified
        and forecast_inv.get("contract_trainable") is True
        and forecast_inv.get("total_row_count") is not None
    ):
        resolved_daily_rows = int(forecast_inv["eligible_row_count"])
        daily_status = "measured"
    else:
        resolved_daily_rows = None
        daily_status = "unknown_unmeasured"

    model_ready_rows: dict[str, dict[str, Any]] = {}
    for model_key in ("forecastops", "sitescore", "heatzone", "avm"):
        spec = MODEL_SPECS[model_key]
        inv = inventories.get(model_key)
        inv_verified = verified_inventories.get(model_key, False)
        if inv is not None and not inv_verified:
            model_ready_rows[model_key] = {
                "relation": spec.relation,
                "tenant_id": expected_forecast_tenant,
                "cohort_scope": "forecast_transaction_tenant_database",
                "minimum_rows": int(spec.minimum_rows),
                "measurement_status": "unknown_unmeasured",
                "contract_trainable": inv.get("contract_trainable"),
                "contract_blocked_reason": inv.get("blocked_reason"),
                "total_rows": None,
                "eligible_rows": None,
                "ineligible_rows": None,
                "unknown_eligibility_rows": None,
                "eligible_unlabeled_rows": None,
                "qualified_rows": (
                    forecast_horizon_total
                    if model_key == "forecastops" and forecast_horizon_total is not None
                    else None
                ),
                "meets_minimum_rows": (
                    forecast_horizon_total >= int(spec.minimum_rows)
                    if model_key == "forecastops" and forecast_horizon_total is not None
                    else None
                ),
                "ready": None,
                "prototype_3_row_fixture_not_equivalent_to_production_training": True,
                "exclusion_reasons": ["INVENTORY_COHORT_EVIDENCE_MISSING"],
            }
            if model_key == "forecastops":
                model_ready_rows[model_key]["horizon_rows_by_weeks"] = dict(
                    resolved_horizon_counts
                )
            continue
        if inv is not None and inv.get("contract_trainable") is False:
            blocked_reason = str(inv.get("blocked_reason") or "MODEL_READY_CONTRACT_BLOCKED")
            model_ready_rows[model_key] = {
                "relation": spec.relation,
                "tenant_id": expected_forecast_tenant,
                "cohort_scope": "forecast_transaction_tenant_database",
                "minimum_rows": int(spec.minimum_rows),
                "measurement_status": "blocked_contract",
                "contract_trainable": False,
                "contract_blocked_reason": blocked_reason,
                "total_rows": inv.get("total_row_count"),
                "eligible_rows": None,
                "ineligible_rows": None,
                "unknown_eligibility_rows": None,
                "eligible_unlabeled_rows": None,
                "qualified_rows": None,
                "meets_minimum_rows": False,
                "ready": bool(inv.get("ready", False)),
                "prototype_3_row_fixture_not_equivalent_to_production_training": True,
                "exclusion_reasons": [blocked_reason, "CONTRACT_BLOCKED_UNMEASURED"],
            }
        elif inv is not None and inv.get("total_row_count") is not None:
            labeled_rows = int(inv["labeled_row_count"])
            eligible_rows = int(inv["eligible_row_count"])
            ineligible_rows = int(inv["ineligible_row_count"])
            unknown_elig_rows = int(inv["unknown_eligibility_row_count"])
            eligible_unlabeled_rows = int(inv["eligible_unlabeled_row_count"])
            reasons: list[str] = []
            if model_key == "forecastops" and forecast_horizon_total is None:
                # Daily rows are NOT horizon-expanded training samples.
                qualified_rows: int | None = None
                meets_min: bool | None = None
                measurement_status = "unknown_unmeasured"
                reasons.append("FORECAST_HORIZON_ROWS_UNMEASURED")
            else:
                qualified_rows = (
                    forecast_horizon_total
                    if model_key == "forecastops" and forecast_horizon_total is not None
                    else labeled_rows
                )
                meets_min = qualified_rows >= int(spec.minimum_rows)
                measurement_status = "measured"
                if not meets_min:
                    reasons.append("BELOW_MODEL_MINIMUM_ROWS")
                if qualified_rows == 0:
                    reasons.append("NO_ELIGIBLE_LABELED_ROWS_IN_VIEW")
            if ineligible_rows > 0:
                reasons.append("INELIGIBLE_ROWS_PRESENT")
            if unknown_elig_rows > 0:
                reasons.append("UNKNOWN_ELIGIBILITY_ROWS_PRESENT")
            if eligible_unlabeled_rows > 0:
                reasons.append("ELIGIBLE_UNLABELED_ROWS_PRESENT")
            entry: dict[str, Any] = {
                "relation": spec.relation,
                "tenant_id": expected_forecast_tenant,
                "cohort_scope": "forecast_transaction_tenant_database",
                "minimum_rows": int(spec.minimum_rows),
                "measurement_status": measurement_status,
                "contract_trainable": True,
                "contract_blocked_reason": inv.get("blocked_reason"),
                "total_rows": int(inv["total_row_count"]),
                "eligible_rows": eligible_rows,
                "ineligible_rows": ineligible_rows,
                "unknown_eligibility_rows": unknown_elig_rows,
                "eligible_unlabeled_rows": eligible_unlabeled_rows,
                "qualified_rows": qualified_rows,
                "meets_minimum_rows": meets_min,
                "ready": bool(inv.get("ready", False)),
                "prototype_3_row_fixture_not_equivalent_to_production_training": True,
                "exclusion_reasons": reasons,
            }
            if model_key == "forecastops":
                entry["labeled_daily_rows"] = labeled_rows
                entry["horizon_rows_by_weeks"] = dict(resolved_horizon_counts)
            model_ready_rows[model_key] = entry
        elif model_key == "forecastops" and forecast_horizon_total is not None:
            meets_min = forecast_horizon_total >= int(spec.minimum_rows)
            model_ready_rows[model_key] = {
                "relation": spec.relation,
                "tenant_id": expected_forecast_tenant,
                "cohort_scope": "forecast_transaction_tenant_database",
                "minimum_rows": int(spec.minimum_rows),
                "measurement_status": "measured_from_supplied_rows",
                "contract_trainable": None,
                "contract_blocked_reason": None,
                "total_rows": None,
                "eligible_rows": resolved_daily_rows,
                "ineligible_rows": None,
                "unknown_eligibility_rows": None,
                "eligible_unlabeled_rows": None,
                "qualified_rows": forecast_horizon_total,
                "horizon_rows_by_weeks": dict(resolved_horizon_counts),
                "meets_minimum_rows": meets_min,
                "ready": None,
                "prototype_3_row_fixture_not_equivalent_to_production_training": True,
                "exclusion_reasons": (
                    ["BELOW_MODEL_MINIMUM_ROWS"] if not meets_min else []
                ),
            }
        else:
            model_ready_rows[model_key] = {
                "relation": spec.relation,
                "tenant_id": expected_forecast_tenant,
                "cohort_scope": "forecast_transaction_tenant_database",
                "minimum_rows": int(spec.minimum_rows),
                "measurement_status": "unknown_unmeasured",
                "contract_trainable": None,
                "contract_blocked_reason": None,
                "total_rows": None,
                "eligible_rows": None,
                "ineligible_rows": None,
                "unknown_eligibility_rows": None,
                "eligible_unlabeled_rows": None,
                "qualified_rows": None,
                "meets_minimum_rows": None,
                "ready": None,
                "prototype_3_row_fixture_not_equivalent_to_production_training": True,
                "exclusion_reasons": ["MODEL_READY_INVENTORY_NOT_MEASURED"],
            }

    opening_cohort: dict[str, Any]
    if comparison_right is not None:
        right_tenant_id = str(comparison_right.get("tenant_id") or "")
        right_merchant_id = str(comparison_right.get("merchant_source_id") or "")
        right_store_count = int(comparison_right["store_count"])
        right_store_ids = sorted(
            str(entry["store_id"])
            for entry in (comparison_right.get("store_inventory") or ())
            if isinstance(entry, Mapping) and entry.get("store_id")
        )
        sitescore_reasons = list(comparison_reasons)
        v1_count: int | None = None
        v2_count: int | None = None
        opening_sitescore_inv: Mapping[str, Any] | None = None
        opening_inv_verified = False
        if opening_cohort_evidence is not None:
            if (
                str(opening_cohort_evidence.get("tenant_id") or "") != right_tenant_id
                or str(opening_cohort_evidence.get("merchant_source_id") or "") != right_merchant_id
                or int(opening_cohort_evidence.get("store_count", -1)) != right_store_count
            ):
                raise SimulatedDataValidationError(
                    "OPENING_COHORT_EVIDENCE_MISMATCH",
                    "opening_cohort_evidence must match comparison_right tenant_id, merchant_source_id, and store_count",
                )
            if opening_cohort_evidence.get("store_ids") is not None:
                if sorted(str(s) for s in opening_cohort_evidence["store_ids"]) != right_store_ids:
                    raise SimulatedDataValidationError(
                        "OPENING_COHORT_EVIDENCE_MISMATCH",
                        "opening_cohort_evidence store_ids do not match comparison_right store_inventory",
                    )
            v1_count = (
                int(opening_cohort_evidence["opening_v1_count"])
                if opening_cohort_evidence.get("opening_v1_count") is not None
                else None
            )
            v2_count = (
                int(opening_cohort_evidence["opening_v2_count"])
                if opening_cohort_evidence.get("opening_v2_count") is not None
                else None
            )
            raw_opening_inv = opening_cohort_evidence.get("sitescore_inventory")
            if isinstance(raw_opening_inv, Mapping):
                opening_inv_verified = _verify_inventory_cohort_identity(
                    raw_opening_inv,
                    expected_tenant_id=right_tenant_id,
                    expected_store_ids=right_store_ids,
                    tenant_mismatch_code="OPENING_COHORT_EVIDENCE_MISMATCH",
                    cohort_mismatch_code="OPENING_COHORT_EVIDENCE_MISMATCH",
                    label="opening_cohort_evidence.sitescore_inventory",
                )
                opening_sitescore_inv = raw_opening_inv
        opening_total = (
            v1_count + v2_count if v1_count is not None and v2_count is not None else None
        )
        # Never borrow the Forecast tenant database's SiteScore inventory, and never
        # accept an opening-only inner inventory lacking verifiable tenant/store identity.
        if opening_sitescore_inv is not None and not opening_inv_verified:
            trainable_sample_count = None
            trainable_status = "unknown_unmeasured"
            is_trainable = False
            sitescore_reasons.append("OPENING_COHORT_INVENTORY_IDENTITY_MISSING")
        elif (
            opening_sitescore_inv is not None
            and opening_inv_verified
            and opening_sitescore_inv.get("contract_trainable") is True
            and opening_sitescore_inv.get("total_row_count") is not None
        ):
            trainable_sample_count: int | None = int(opening_sitescore_inv["labeled_row_count"])
            trainable_status = "measured"
            is_trainable = trainable_sample_count >= int(MODEL_SPECS["sitescore"].minimum_rows)
            if not is_trainable:
                sitescore_reasons.append("BELOW_MODEL_MINIMUM_ROWS")
            if trainable_sample_count == 0:
                sitescore_reasons.append("NO_ELIGIBLE_LABELED_ROWS_IN_VIEW")
        elif (
            opening_sitescore_inv is not None
            and opening_inv_verified
            and opening_sitescore_inv.get("contract_trainable") is False
        ):
            trainable_sample_count = None
            trainable_status = "blocked_contract"
            is_trainable = False
            sitescore_reasons.append(
                str(opening_sitescore_inv.get("blocked_reason") or "MODEL_READY_CONTRACT_BLOCKED")
            )
        else:
            trainable_sample_count = None
            trainable_status = "unknown_unmeasured"
            is_trainable = False
            sitescore_reasons.append("SITESCORE_OPENING_COHORT_INVENTORY_NOT_MEASURED")
        opening_cohort = {
            "present_in_manifest": True,
            "source": "manifest.store_population_comparison.right",
            "merchant_source_id": right_merchant_id,
            "tenant_id": right_tenant_id,
            "store_count": right_store_count,
            "comparison_only": bool(comparison_right.get("comparison_only", True)),
            "requires_extended_generator_ref": comparison_right.get(
                "requires_extended_generator_ref"
            ),
            "opening_v1_count": v1_count,
            "opening_v2_count": v2_count,
            "opening_lineage_total": opening_total,
            "opening_lineage_measurement_status": (
                "measured" if opening_total is not None else "unknown_unmeasured"
            ),
            "trainable_sample_count": trainable_sample_count,
            "trainable_sample_status": trainable_status,
            "is_trainable_cohort": is_trainable,
            "exclusion_reasons": list(dict.fromkeys(sitescore_reasons)),
        }
    else:
        opening_cohort = {
            "present_in_manifest": False,
            "source": None,
            "merchant_source_id": None,
            "tenant_id": None,
            "store_count": None,
            "comparison_only": None,
            "requires_extended_generator_ref": None,
            "opening_v1_count": None,
            "opening_v2_count": None,
            "opening_lineage_total": None,
            "opening_lineage_measurement_status": "unknown_unmeasured",
            "trainable_sample_count": None,
            "trainable_sample_status": "unknown_unmeasured",
            "is_trainable_cohort": False,
            "exclusion_reasons": ["NO_COMPARISON_POPULATION_IN_MANIFEST"],
        }

    ledger: dict[str, Any] = {
        "label": SIMULATED_LABEL,
        "dataset_version": forecast_spec.dataset_version,
        "manifest_version_sha256": manifest.get("manifest_version_sha256"),
        "denominators_kept_distinct": True,
        "forecast_transaction_cohort": {
            "merchant_source_id": forecast_spec.merchant_source_id,
            "tenant_id": str(forecast_spec.tenant_id),
            "store_count": len(manifest.get("store_inventory") or ()),
            "order_count": (
                int(per_kind_counts[SourceKind.ORDERS.value])
                if SourceKind.ORDERS.value in per_kind_counts
                else None
            ),
            "eligible_daily_rows": resolved_daily_rows,
            "eligible_daily_rows_status": daily_status,
            "horizon_rows_by_weeks": resolved_horizon_counts,
            "horizon_measurement_status": horizon_status,
            "forecast_exclusion_reason_counts": dict(
                sorted((forecast_exclusion_reason_counts or {}).items())
            ),
            "eligible_for_sitescore_training": False,
            "exclusion_reasons": (
                comparison_reasons
                if comparison_reasons
                else [
                    "NO_SHARED_OPENING_SNAPSHOT_WITH_SITESCORE_COHORT",
                    "DIFFERENT_TENANT_IDENTITY",
                ]
            ),
        },
        "sitescore_opening_only_cohort": opening_cohort,
        "model_ready_qualified_rows": model_ready_rows,
    }
    ledger["cohort_ledger_sha256"] = sha256_json(ledger)
    return ledger


def build_cross_module_simulated_reconciliation(
    *,
    spec: SimulatedDatasetSpec,
    manifest: Mapping[str, Any],
    format_spec: Any = None,
    forecast_loaded: LoadedModelReadyRows | None = None,
    forecast_daily_rows: Sequence[Mapping[str, Any]] | None = None,
    forecast_dataset_snapshot: Any | None = None,
    canonical_batch_proof: SimulatedBatchCanonicalProof | None = None,
    canonical_daily_ledger_sha256: str | None = None,
    forecast_as_of_time: datetime | None = None,
    historical_correction_policy: HistoricalCorrectionPolicy = (
        HistoricalCorrectionPolicy.EXCLUDE_AFFECTED_ORIGINS
    ),
    model_inventories: Mapping[str, Mapping[str, Any]] | None = None,
    opening_cohort_evidence: Mapping[str, Any] | None = None,
    monthly_rent: float = 40_000.0,
    area_ping: float = 28.0,
    demand_multiplier: float = 1.8,
) -> dict[str, Any]:
    """Drive SiteEconomics, Feasibility, SiteScore v3, HeatZone, AVM, NetPlan/OpsBoard, and Forecast from one SIMULATED batch."""
    from modules.avm.application.valuation import AVMService
    from modules.avm.domain.valuation import AVM_DEPRECIATION_VERSION
    from modules.avm.infrastructure import InMemoryAVMRepository
    from modules.heatzone.domain.scoring import (
        HEATZONE_FEATURE_VERSION,
        HeatZoneFeatureInput,
        score_heatzones,
    )
    from modules.netplan.domain.planning import build_scenario_options
    from modules.netplan.integrations.emgi import (
        CandidateDecisionRequest,
        NetPlanEmgiIntegrationService,
        compute_economics_assumptions_sha256,
    )
    from modules.opsboard.integrations.emgi import (
        ApprovalActor,
        OpsBoardEmgiApprovalService,
    )
    from modules.site_economics.application.context_inputs import content_sha256
    from modules.site_economics.application.service import (
        SimulationOverrides,
        SiteEconomicsService,
    )
    from modules.site_economics.domain.contracts import SiteEconomicsDocument
    from modules.site_economics.domain.formats import TargetFormatRegistry
    from modules.site_economics.infrastructure.repositories import (
        InMemorySiteEconomicsRepository,
    )
    from modules.site_feasibility.application.service import SiteFeasibilityService
    from modules.sitescore.v3.application.service import SiteScoreV3Service
    from packages.oday_data_product_contracts_client.models.site_market_context import (
        CONTRACT_ID as MARKET_CONTEXT_CONTRACT_ID,
    )
    from packages.oday_data_product_contracts_client.models.site_market_context import (
        PeriodGrain,
    )
    from shared.auth import Role

    _validate_manifest_for_spec(spec, manifest)
    ledger_clocks_verified = False
    if canonical_batch_proof is not None:
        ledger_clocks_verified = _validate_canonical_batch_proof_for_manifest(
            spec,
            manifest,
            canonical_batch_proof,
            canonical_daily_ledger_sha256=canonical_daily_ledger_sha256,
        )
    manifest_version_sha256 = str(manifest["manifest_version_sha256"])
    store_inventory = manifest["store_inventory"]
    target_store = store_inventory[0]
    tenant_id = str(spec.tenant_id)
    store_id = str(target_store["store_id"])
    source_store_id = str(target_store["source_store_id"])
    as_of_iso = spec.as_of.isoformat()
    period_key = spec.as_of.strftime("%Y-%m")
    context_id = f"ctx-{manifest_version_sha256[:16]}-{store_id}"

    forecast_summary: dict[str, Any] = {
        "status": "not_supplied",
        "dataset_version": spec.dataset_version,
        "manifest_version_sha256": manifest_version_sha256,
        "tenant_id": tenant_id,
        "target_store_id": store_id,
        "store_ids": [],
        "store_count": None,
        "target_store_present": None,
        "horizon_rows_by_weeks": {str(hw): None for hw in FORECASTOPS_HORIZON_WEEKS},
    }
    forecast_horizon_counts: dict[str, int] | None = None
    forecast_eligible_daily: int | None = None
    forecast_exclusion_counts: dict[str, int] = {}
    if forecast_loaded is not None or forecast_daily_rows is not None:
        effective_forecast_as_of = forecast_as_of_time or (
            forecast_loaded.as_of_time if forecast_loaded is not None else spec.as_of
        )
        expansion, forecast_snapshot_id, snapshot_reused = _validate_forecast_daily_rows_for_batch(
            spec,
            manifest,
            forecast_loaded=forecast_loaded,
            forecast_daily_rows=forecast_daily_rows,
            canonical_batch_proof=canonical_batch_proof,
            forecast_dataset_snapshot=forecast_dataset_snapshot,
            as_of_time=effective_forecast_as_of,
            historical_correction_policy=historical_correction_policy,
        )
        supplied_rows = forecast_loaded.rows if forecast_loaded is not None else forecast_daily_rows
        assert supplied_rows is not None
        per_hw = Counter(int(row["horizon_weeks"]) for row in expansion.rows)
        forecast_horizon_counts = {
            str(hw): int(per_hw.get(hw, 0)) for hw in FORECASTOPS_HORIZON_WEEKS
        }
        forecast_eligible_daily = len(supplied_rows)
        exp_summary = expansion.summary()
        forecast_exclusion_counts = dict(exp_summary["exclusion_reason_counts"])
        expanded_store_ids = sorted({str(row["store_id"]) for row in expansion.rows})
        forecast_summary = {
            "status": "expanded" if expansion.rows else "no_admitted_rows",
            "dataset_version": spec.dataset_version,
            "manifest_version_sha256": manifest_version_sha256,
            "dataset_snapshot_id": forecast_snapshot_id,
            "snapshot_reused_from_persisted_readback": snapshot_reused,
            "tenant_id": tenant_id,
            "target_store_id": store_id,
            "store_ids": expanded_store_ids,
            "store_count": len(expanded_store_ids),
            "target_store_present": store_id in expanded_store_ids,
            "daily_rows": forecast_eligible_daily,
            "horizon_rows_by_weeks": forecast_horizon_counts,
            **{
                k: v
                for k, v in exp_summary.items()
                if k != "excluded_samples"
            },
            "excluded_horizon_samples": exp_summary["excluded_samples"],
        }

    market_context: dict[str, Any] = {
        "context_id": context_id,
        "tenant_id": tenant_id,
        "effective_as_of": as_of_iso,
        "knowledge_as_of": as_of_iso,
        "currency": "TWD",
        "period_grain": PeriodGrain.MONTHLY.value,
        "period_key": period_key,
        "dataset_version": spec.dataset_version,
        "component_manifest_refs": [
            {
                "component_id": f"sim-component-{manifest_version_sha256[:12]}",
                "component_kind": "CUSTOM",
                "contract_id": MARKET_CONTEXT_CONTRACT_ID,
                "sha256": manifest_version_sha256,
                "feature_manifest_id": manifest_version_sha256,
            }
        ],
        "identity": {
            "site_id": store_id,
            "metadata": {
                "zoning": "commercial",
                "source_store_id": source_store_id,
                "data_label": SIMULATED_LABEL,
            },
        },
        "listing": {
            "average_area_ping": float(area_ping),
            "median_asking_rent_per_ping": float(monthly_rent) / float(area_ping),
        },
        "demand": {"total_population": 22_000.0, "density_per_sq_km": 14_000.0},
        "competitor": {"active_competitors": 2, "competitor_density_per_sq_km": 1.5},
        "rent": {"median_rent_per_ping": float(monthly_rent) / float(area_ping)},
        "catchment": {"catchment_id": f"catchment-{manifest_version_sha256[:12]}"},
        "demand_score": 0.8,
        "format_score": 0.9,
        "ramp_score": 0.85,
        "cannibalization_score": 0.1,
        "economics_score": 0.95,
        "policy_score": 1.0,
    }
    market_context_sha256 = content_sha256(market_context)

    survey = {
        "survey_id": f"sim-survey-{manifest_version_sha256[:12]}",
        "target_entity_id": store_id,
        "survey_type": "PHYSICAL_FEASIBILITY",
        "review_status": "APPROVED",
        "attributes": {
            "legal_use_restrictions": "NONE",
            "frontage_meters": 5.0,
            "utilities_power_capacity_amp": 100,
            "utilities_water_pressure_psi": 40,
            "utilities_drainage_available": True,
            "flood_risk_level": "LOW",
            "loading_zone_available": True,
            "temporary_stop_allowed": True,
        },
    }

    resolved_format = format_spec if format_spec is not None else _default_simulated_g2_format()
    registry = TargetFormatRegistry()
    registry.register(resolved_format)
    economics_repo = InMemorySiteEconomicsRepository()
    economics_doc = SiteEconomicsService(registry=registry).evaluate_site_market_context(
        market_context=market_context,
        tenant_id=tenant_id,
        overrides=SimulationOverrides(
            demand_multiplier=demand_multiplier,
            monthly_rent=monthly_rent,
            area_ping=area_ping,
        ),
    )
    economics_repo.save(economics_doc)
    reloaded_economics = economics_repo.get_by_document_id(economics_doc.document_id)
    if reloaded_economics is None:
        raise SimulatedDataValidationError(
            "ECONOMICS_READBACK_MISSING", "Saved SiteEconomicsDocument could not be read back"
        )
    # Round-trip through serialized JSON so persisted economics readback is verified independently.
    persisted_economics = SiteEconomicsDocument.from_json(reloaded_economics.to_json())
    if persisted_economics.source_market_context_sha256 != market_context_sha256:
        raise SimulatedDataValidationError(
            "ECONOMICS_CONTEXT_HASH_MISMATCH",
            "Persisted SiteEconomicsDocument market context hash mismatch",
        )
    if persisted_economics.metadata.get("source_market_context_document_sha256") != market_context_sha256:
        raise SimulatedDataValidationError(
            "ECONOMICS_DOCUMENT_HASH_MISMATCH",
            "Persisted SiteEconomicsDocument outer document hash mismatch",
        )
    econ_assumptions_sha = compute_economics_assumptions_sha256(
        persisted_economics, currency=market_context["currency"]
    )
    if econ_assumptions_sha is None:
        raise SimulatedDataValidationError(
            "ECONOMICS_ASSUMPTIONS_UNVERIFIABLE",
            "Persisted SiteEconomicsDocument assumptions snapshot is unverifiable",
        )
    # Built strictly from persisted SiteEconomicsDocument + input market context (never from NetPlan).
    economics_persisted_basis: dict[str, Any] = {
        "as_of": _parse_as_of(market_context["effective_as_of"]).isoformat(),
        "effective_as_of": _parse_as_of(market_context["effective_as_of"]).isoformat(),
        "knowledge_as_of": _parse_as_of(market_context["knowledge_as_of"]).isoformat(),
        "currency": market_context["currency"],
        "period_unit": "month",
        "period_grain": market_context["period_grain"],
        "period_key": market_context["period_key"],
        "horizon_months": persisted_economics.horizon_months,
        "lease_term_months": persisted_economics.assumptions.lease_term_months,
        "assumption_version": (
            f"{persisted_economics.format_code}:{persisted_economics.format_version}:"
            f"{econ_assumptions_sha[:12]}"
        ),
        "assumptions_sha256": econ_assumptions_sha,
        "source_version": market_context["dataset_version"],
        "valuation_perspective": "greenfield_cashflow_dcf_tax_shield",
        "depreciation_semantics": "straight_line_tax_shield_over_useful_life",
    }

    feasibility_doc = SiteFeasibilityService().evaluate_feasibility(
        site_id=store_id,
        market_context=market_context,
        surveys=[survey],
        tenant_id=tenant_id,
    )
    sitescore_doc = SiteScoreV3Service().evaluate(
        site_id=store_id,
        manifest_id=manifest_version_sha256,
        market_context=market_context,
        feasibility_doc=feasibility_doc,
        economics_doc=persisted_economics,
        tenant_id=tenant_id,
    )

    # Wire HeatZone scoring strictly by tenant, H3 cell, and calendar window (no list slicing, no zero-fill).
    rec_meta = manifest.get("reconciliation") if isinstance(manifest.get("reconciliation"), Mapping) else {}
    place_geographies: Mapping[str, Mapping[str, Any]] = (
        canonical_batch_proof.place_geographies
        if canonical_batch_proof is not None and canonical_batch_proof.place_geographies
        else (rec_meta.get("place_geography_by_store") or {})
    )
    target_geo = place_geographies.get(store_id)
    target_h3_index = (
        str(target_geo["h3_res_9"])
        if target_geo is not None
        and str(target_geo.get("tenant_id")) == tenant_id
        and target_geo.get("h3_res_9")
        else None
    )
    cell_store_ids = (
        sorted(
            sid
            for sid, geo in place_geographies.items()
            if str(geo.get("tenant_id")) == tenant_id and geo.get("h3_res_9") == target_h3_index
        )
        if target_h3_index is not None
        else []
    )
    origin_date = spec.as_of.date()
    feature_cutoff_time = datetime.combine(origin_date, datetime.min.time(), tzinfo=UTC)
    window_28d_start = origin_date - timedelta(days=29)
    window_90d_start = origin_date - timedelta(days=91)
    window_end_exclusive = origin_date - timedelta(days=1)
    expected_28d_days = {window_28d_start + timedelta(days=i) for i in range(28)}
    expected_90d_days = {window_90d_start + timedelta(days=i) for i in range(90)}

    hz_result_id: str | None = None
    if canonical_batch_proof is None or target_h3_index is None:
        hz_reasons: list[str] = []
        if not isinstance(rec_meta, Mapping) or not rec_meta:
            hz_reasons.append("MANIFEST_RECONCILIATION_MISSING")
        if canonical_batch_proof is None:
            hz_reasons.append("CANONICAL_BATCH_PROOF_MISSING")
        if target_h3_index is None:
            hz_reasons.append("TARGET_STORE_H3_MISSING")
        heatzone_summary: dict[str, Any] = {
            "status": "unknown_unmeasured",
            "heat_zone_id": None,
            "h3_index": target_h3_index,
            "tenant_id": tenant_id,
            "cell_store_ids": cell_store_ids,
            "attributed_store_ids": [],
            "dataset_version": spec.dataset_version,
            "manifest_version_sha256": manifest_version_sha256,
            "model_version": None,
            "feature_version": HEATZONE_FEATURE_VERSION,
            "state": None,
            "score": None,
            "confidence": None,
            "window_28d_start": window_28d_start.isoformat(),
            "window_90d_start": window_90d_start.isoformat(),
            "window_end_exclusive": window_end_exclusive.isoformat(),
            "window_28d_covered_days": None,
            "window_90d_covered_days": None,
            "prior_revenue_measured": False,
            "prior_28d_cell_net_revenue": None,
            "prior_90d_cell_net_revenue": None,
            "prior_90d_transaction_days": None,
            "source_snapshot_ids": [],
            "exclusion_reasons": hz_reasons,
            "reasons": [],
            "warnings": [],
        }
    else:
        if canonical_batch_proof.tenant_id != tenant_id:
            raise SimulatedDataValidationError(
                "HEATZONE_TENANT_MISMATCH",
                f"Canonical proof tenant {canonical_batch_proof.tenant_id!r} != {tenant_id!r}",
            )
        rec_settled_dates = frozenset(
            _coerce_date(d) for d in (rec_meta.get("settled_utc_dates") or ())
        )
        verified_settled_dates = canonical_batch_proof.settled_utc_dates & rec_settled_dates
        covered_28d_days = len(expected_28d_days & verified_settled_dates)
        covered_90d_days = len(expected_90d_days & verified_settled_dates)
        # Admission reads ledger entries only through the canonical field list. Each day
        # counts toward the cell of the geography in effect at its transactions'
        # event_time (h3_res_9 / h3_valid_from), never the store's latest location.
        window_entries: list[tuple[str, date, dict[str, Any]]] = []
        unattributed_28d = False
        unattributed_90d = False
        for (sid, day), raw_entry in sorted(canonical_batch_proof.daily_ledger.items()):
            if day not in expected_90d_days:
                continue
            entry = _daily_ledger_admission_view(raw_entry)
            if entry["h3_res_9"] in (None, ""):
                unattributed_90d = True
                if day in expected_28d_days:
                    unattributed_28d = True
                continue
            if str(entry["h3_res_9"]) == target_h3_index:
                window_entries.append((sid, day, entry))
        attributed_store_ids = sorted({sid for sid, _, _ in window_entries})
        rev_28d = round(
            sum(
                float(entry["daily_net_revenue"])
                for _, day, entry in window_entries
                if day in expected_28d_days
            ),
            6,
        )
        rev_90d = round(sum(float(entry["daily_net_revenue"]) for _, _, entry in window_entries), 6)
        tx_days_90d = len({day for _, day, _ in window_entries})
        tx_count_28d = sum(
            int(entry["revenue_transaction_count"])
            for _, day, entry in window_entries
            if day in expected_28d_days
        )
        tx_count_90d = sum(int(entry["revenue_transaction_count"]) for _, _, entry in window_entries)
        # Real source availability (source_available_at < feature_cutoff_time) per
        # model_ready_views.sql: greatest(event_time, observation_time, geography.valid_from)
        # of the geography version in effect at event_time. Clocks are never rewritten.
        geo_clock_missing = False
        geo_late = False
        raw_target_valid_from = target_geo.get("valid_from") if target_geo is not None else None
        if raw_target_valid_from in (None, ""):
            geo_clock_missing = True
        else:
            try:
                target_valid_from = _coerce_utc_datetime(
                    raw_target_valid_from, field_name="valid_from"
                )
            except (SimulatedDataValidationError, TypeError, ValueError):
                geo_clock_missing = True
            else:
                geo_late = target_valid_from >= feature_cutoff_time

        clock_missing_28d = False
        clock_missing_90d = False
        obs_precedes_event_28d = False
        obs_precedes_event_90d = False
        late_28d = False
        late_90d = False
        for _sid, day, entry in window_entries:
            in_28d = day in expected_28d_days
            try:
                obs_dt = _coerce_utc_datetime(
                    entry["max_observation_time"], field_name="max_observation_time"
                )
                event_dt = _coerce_utc_datetime(entry["max_event_time"], field_name="max_event_time")
                valid_from_dt = _coerce_utc_datetime(
                    entry["h3_valid_from"], field_name="h3_valid_from"
                )
            except (SimulatedDataValidationError, TypeError, ValueError):
                clock_missing_90d = True
                if in_28d:
                    clock_missing_28d = True
                continue
            if obs_dt < event_dt:
                obs_precedes_event_90d = True
                if in_28d:
                    obs_precedes_event_28d = True
            if max(event_dt, obs_dt, valid_from_dt) >= feature_cutoff_time:
                late_90d = True
                if in_28d:
                    late_28d = True

        window_28d_complete = covered_28d_days == 28
        window_90d_complete = covered_90d_days == 90
        window_28d_available = ledger_clocks_verified and not (
            geo_clock_missing
            or geo_late
            or clock_missing_28d
            or obs_precedes_event_28d
            or late_28d
            or unattributed_28d
        )
        window_90d_available = ledger_clocks_verified and not (
            geo_clock_missing
            or geo_late
            or clock_missing_90d
            or obs_precedes_event_90d
            or late_90d
            or unattributed_90d
        )
        prior_revenue_measured = (
            window_28d_complete
            and window_90d_complete
            and window_28d_available
            and window_90d_available
            and tx_days_90d > 0
        )
        if prior_revenue_measured:
            cell_snapshot_ids = sorted(
                {
                    manifest_version_sha256,
                    *(
                        str(place_geographies[sid]["source_snapshot_id"])
                        for sid in cell_store_ids
                        if place_geographies[sid].get("source_snapshot_id")
                    ),
                    *(
                        str(snap)
                        for _, _, entry in window_entries
                        for snap in entry["source_snapshot_ids"]
                    ),
                }
            )
            assert target_geo is not None
            hz_input = HeatZoneFeatureInput(
                h3_index=target_h3_index,
                tenant_id=tenant_id,
                h3_resolution=9,
                feature_snapshot_time=spec.as_of,
                view_version=HEATZONE_FEATURE_VERSION,
                poi_count=12,
                competitor_count=int(market_context["competitor"]["active_competitors"]),
                active_listing_count=3,
                median_listing_rent=float(market_context["rent"]["median_rent_per_ping"]),
                competitor_capacity=float(market_context["competitor"]["active_competitors"]) * 10.0,
                average_confidence=0.9,
                source_snapshot_ids=tuple(cell_snapshot_ids),
                existing_store_count=len(cell_store_ids),
                data_quality_score=0.95,
                admin_city=str(target_geo.get("city") or ""),
                admin_district=str(target_geo.get("district") or ""),
                cell_latitude=float(target_geo.get("latitude") or 0.0),
                cell_longitude=float(target_geo.get("longitude") or 0.0),
                prior_opened_store_count=len(cell_store_ids),
                prior_28d_cell_net_revenue=rev_28d,
                prior_90d_cell_net_revenue=rev_90d,
                prior_28d_transaction_count=tx_count_28d,
                prior_90d_transaction_count=tx_count_90d,
                prior_90d_transaction_days=tx_days_90d,
            )
            hz_result = score_heatzones(
                [hz_input],
                prediction_origin_time=spec.as_of,
                scored_at=spec.as_of,
            )[0]
            hz_result_id = hz_result.heat_zone_id
            heatzone_summary = {
                "status": "scored",
                "heat_zone_id": hz_result.heat_zone_id,
                "h3_index": hz_result.h3_index,
                "tenant_id": tenant_id,
                "cell_store_ids": cell_store_ids,
                "attributed_store_ids": attributed_store_ids,
                "dataset_version": spec.dataset_version,
                "manifest_version_sha256": manifest_version_sha256,
                "model_version": hz_result.model_version,
                "feature_version": hz_result.feature_version,
                "state": hz_result.state.value,
                "score": hz_result.score,
                "confidence": hz_result.confidence,
                "feature_snapshot_time": hz_result.feature_snapshot_time.isoformat(),
                "prediction_origin_time": hz_result.prediction_origin_time.isoformat(),
                "window_28d_start": window_28d_start.isoformat(),
                "window_90d_start": window_90d_start.isoformat(),
                "window_end_exclusive": window_end_exclusive.isoformat(),
                "window_28d_covered_days": covered_28d_days,
                "window_90d_covered_days": covered_90d_days,
                "source_snapshot_ids": list(hz_result.source_snapshot_ids),
                "prior_revenue_measured": True,
                "prior_28d_cell_net_revenue": rev_28d,
                "prior_90d_cell_net_revenue": rev_90d,
                "prior_90d_transaction_days": tx_days_90d,
                "exclusion_reasons": [],
                "reasons": list(hz_result.reasons),
                "warnings": list(hz_result.warnings),
            }
        else:
            hz_reasons = []
            if not window_28d_complete:
                hz_reasons.append("MISSING_28D_CALENDAR_DAYS")
            if not window_90d_complete:
                hz_reasons.append("MISSING_90D_CALENDAR_DAYS")
            if tx_days_90d == 0:
                hz_reasons.append("NO_CELL_OBSERVATIONS_IN_90D_WINDOW")
            if geo_clock_missing or clock_missing_90d:
                hz_reasons.append("AVAILABILITY_CLOCK_MISSING")
            if not ledger_clocks_verified:
                hz_reasons.append("AVAILABILITY_CLOCK_UNVERIFIED")
            if unattributed_90d:
                hz_reasons.append("H3_ATTRIBUTION_UNRESOLVED")
            if obs_precedes_event_90d:
                hz_reasons.append("OBSERVATION_PRECEDES_EVENT")
            if geo_late or late_90d:
                hz_reasons.append("SOURCE_AVAILABLE_AFTER_CUTOFF")
            heatzone_summary = {
                "status": "unknown_unmeasured",
                "heat_zone_id": None,
                "h3_index": target_h3_index,
                "tenant_id": tenant_id,
                "cell_store_ids": cell_store_ids,
                "attributed_store_ids": attributed_store_ids,
                "dataset_version": spec.dataset_version,
                "manifest_version_sha256": manifest_version_sha256,
                "model_version": None,
                "feature_version": HEATZONE_FEATURE_VERSION,
                "state": None,
                "score": None,
                "confidence": None,
                "window_28d_start": window_28d_start.isoformat(),
                "window_90d_start": window_90d_start.isoformat(),
                "window_end_exclusive": window_end_exclusive.isoformat(),
                "window_28d_covered_days": covered_28d_days,
                "window_90d_covered_days": covered_90d_days,
                "prior_revenue_measured": False,
                "prior_28d_cell_net_revenue": (
                    rev_28d
                    if (window_28d_complete and window_28d_available and tx_count_28d > 0)
                    else None
                ),
                "prior_90d_cell_net_revenue": None,
                "prior_90d_transaction_days": None,
                "source_snapshot_ids": [],
                "exclusion_reasons": hz_reasons,
                "reasons": [],
                "warnings": [],
            }

    items = resolved_format.machine_mix.items
    fee = float(resolved_format.machine_mix.installation_and_delivery_fee)
    capital_assets = tuple(getattr(resolved_format, "capital_assets", ()) or ())
    install_life = max((int(i.machine_model.useful_life_months) for i in items), default=84)
    machine_mix_capex = float(resolved_format.machine_mix.total_equipment_capex)
    machine_mix_salvage = sum(float(i.total_residual_value) for i in items)
    capital_assets_capex = sum(float(a.total_capex) for a in capital_assets)
    capital_assets_salvage = sum(float(a.total_residual_value) for a in capital_assets)
    economics_equipment_original_cost = float(resolved_format.total_equipment_capex)
    economics_equipment_salvage = machine_mix_salvage + capital_assets_salvage
    economics_asset_components: list[tuple[float, float, int, str, str]] = [
        (
            float(i.total_capex),
            float(i.total_residual_value),
            int(i.machine_model.useful_life_months),
            str(i.machine_model.model_id),
            str(i.machine_model.machine_class.value),
        )
        for i in items
    ]
    if fee > 0:
        economics_asset_components.append(
            (fee, 0.0, install_life, "INSTALLATION_AND_DELIVERY_FEE", "INSTALLATION_FEE")
        )
    for asset in capital_assets:
        economics_asset_components.append(
            (
                float(asset.total_capex),
                float(asset.total_residual_value),
                int(asset.useful_life_months),
                str(asset.asset_id),
                str(asset.asset_kind.value),
            )
        )
    economics_distinct_useful_lives = sorted(
        {comp_life for _, _, comp_life, _, _ in economics_asset_components}
    )
    avm_useful_life_months = (
        max(economics_distinct_useful_lives) if economics_distinct_useful_lives else 84
    )
    in_service_date = (spec.as_of.date() - timedelta(days=365)).isoformat()
    avm_service = AVMService(repository=InMemoryAVMRepository())
    avm_case = avm_service.create_case(
        {
            "store_id": store_id,
            "source_snapshot_ids": [manifest_version_sha256, persisted_economics.document_id],
            "prediction_origin_time": as_of_iso,
            "gm_ttm": max(0.0, float(persisted_economics.metrics.average_monthly_ebitda) * 12.0),
            "forecast_gm_next_12m": max(
                0.0, float(persisted_economics.metrics.average_monthly_ebitda) * 12.0
            ),
            "quality_score": 0.95,
            "asset_book_value": 0.0,
            "equipment_fair_value": 0.0,
            "working_capital": 0.0,
            "lease_liability": 0.0,
            "comparable_multiples": [2.4],
            "liquidity_discount": 0.1,
            "equipment_depreciation_basis": "original_cost",
            "asset_book_value_includes_equipment": False,
            "equipment_original_cost": economics_equipment_original_cost,
            "useful_life_months": avm_useful_life_months,
            "residual_value_ratio": (
                economics_equipment_salvage / economics_equipment_original_cost
                if economics_equipment_original_cost > 0
                else 0.0
            ),
            "depreciation_method": "straight_line",
            "asset_in_service_date": in_service_date,
            "depreciation_effective_date": spec.as_of.date().isoformat(),
        },
        created_by=SIMULATED_LABEL,
        correlation_id=manifest_version_sha256,
    )
    avm_report = avm_service.value(
        avm_case.case_id,
        actor=SIMULATED_LABEL,
        correlation_id=manifest_version_sha256,
    )
    avm_asset_lens = next(lens for lens in avm_report.lenses if lens.lens == "asset")
    avm_dep_evidence = dict(avm_asset_lens.evidence["depreciation"])
    elapsed_months = int(avm_dep_evidence["elapsed_months"])
    component_carrying_sum = 0.0
    for comp_cost, comp_salvage, comp_life, _, _ in economics_asset_components:
        comp_depr_base = max(0.0, comp_cost - comp_salvage)
        comp_acc = min(comp_depr_base, (comp_depr_base / max(1, comp_life)) * elapsed_months)
        component_carrying_sum += comp_cost - comp_acc
    component_carrying_value = round(component_carrying_sum, 2)
    avm_carrying_value = float(avm_dep_evidence["equipment_value_after_depreciation"])
    carrying_value_pooling_delta = round(avm_carrying_value - component_carrying_value, 2)
    avm_original_cost = float(avm_case.valuation_input.equipment_original_cost or 0.0)
    avm_residual_value = float(avm_dep_evidence["residual"])
    avm_dep_useful_life = int(avm_dep_evidence["useful_life_months"])
    equipment_original_cost_delta = round(avm_original_cost - economics_equipment_original_cost, 6)
    equipment_salvage_value_delta = round(
        avm_residual_value - round(economics_equipment_salvage, 2), 2
    )
    useful_life_scope_aligned = (
        len(economics_distinct_useful_lives) == 1
        and economics_distinct_useful_lives[0] == avm_dep_useful_life
    )
    cost_aligned = math.isclose(equipment_original_cost_delta, 0.0, rel_tol=0.0, abs_tol=1e-6)
    salvage_aligned = math.isclose(equipment_salvage_value_delta, 0.0, rel_tol=0.0, abs_tol=0.05)
    pooling_delta_zero = math.isclose(carrying_value_pooling_delta, 0.0, rel_tol=0.0, abs_tol=0.05)
    scope_differences: list[dict[str, Any]] = []
    if not cost_aligned:
        scope_differences.append(
            {
                "kind": "equipment_original_cost_mismatch",
                "economics_value": economics_equipment_original_cost,
                "avm_value": avm_original_cost,
                "delta": equipment_original_cost_delta,
            }
        )
    if not salvage_aligned:
        scope_differences.append(
            {
                "kind": "equipment_salvage_value_mismatch",
                "economics_value": round(economics_equipment_salvage, 2),
                "avm_value": avm_residual_value,
                "delta": equipment_salvage_value_delta,
            }
        )
    if not useful_life_scope_aligned or not pooling_delta_zero:
        for comp_cost, comp_salvage, comp_life, comp_id, comp_kind in economics_asset_components:
            if comp_life != avm_dep_useful_life:
                comp_depr_base = max(0.0, comp_cost - comp_salvage)
                comp_acc = min(
                    comp_depr_base, (comp_depr_base / max(1, comp_life)) * elapsed_months
                )
                pool_acc = min(
                    comp_depr_base, (comp_depr_base / max(1, avm_dep_useful_life)) * elapsed_months
                )
                scope_differences.append(
                    {
                        "kind": "heterogeneous_useful_life_pooled",
                        "asset_id": comp_id,
                        "asset_kind": comp_kind,
                        "original_cost": comp_cost,
                        "salvage_value": comp_salvage,
                        "useful_life_months": comp_life,
                        "avm_single_pool_useful_life_months": avm_dep_useful_life,
                        "carrying_value_pooling_delta": round(comp_acc - pool_acc, 2),
                    }
                )
    if cost_aligned and salvage_aligned and useful_life_scope_aligned and pooling_delta_zero:
        asset_scope_status = "aligned"
    elif not (cost_aligned and salvage_aligned):
        asset_scope_status = "divergent_asset_cost"
    else:
        asset_scope_status = "divergent_useful_life_pooled"
    economics_capital_assets_summary = [
        {
            "asset_id": str(asset.asset_id),
            "asset_kind": str(asset.asset_kind.value),
            "quantity": int(asset.quantity),
            "original_cost": float(asset.total_capex),
            "salvage_value": float(asset.total_residual_value),
            "useful_life_months": int(asset.useful_life_months),
        }
        for asset in capital_assets
    ]
    avm_perspective_reconciliation: dict[str, Any] = {
        "site_economics_perspective": economics_persisted_basis["valuation_perspective"],
        "site_economics_depreciation": economics_persisted_basis["depreciation_semantics"],
        "avm_perspective": "existing_asset_carrying_value_straight_line",
        "avm_depreciation_version": avm_report.depreciation_version,
        "asset_scope_status": asset_scope_status,
        "shared_equipment_original_cost": avm_original_cost if cost_aligned else None,
        "shared_useful_life_months": avm_dep_useful_life if useful_life_scope_aligned else None,
        "economics_equipment_original_cost": economics_equipment_original_cost,
        "economics_machine_mix_capex": machine_mix_capex,
        "economics_capital_assets_capex": capital_assets_capex,
        "avm_equipment_original_cost": avm_original_cost,
        "equipment_original_cost_delta": equipment_original_cost_delta,
        "economics_equipment_salvage": round(economics_equipment_salvage, 2),
        "avm_equipment_salvage": avm_residual_value,
        "equipment_salvage_value_delta": equipment_salvage_value_delta,
        "economics_distinct_useful_life_months": economics_distinct_useful_lives,
        "avm_single_pool_useful_life_months": avm_dep_useful_life,
        "useful_life_scope_aligned": useful_life_scope_aligned,
        "component_carrying_value_at_as_of": component_carrying_value,
        "avm_single_pool_carrying_value_at_as_of": avm_carrying_value,
        "carrying_value_pooling_delta": carrying_value_pooling_delta,
        "economics_capital_assets": economics_capital_assets_summary,
        "scope_differences": scope_differences,
        "avm_imports_site_economics": False,
    }

    id_seq = iter(range(1, 100))
    netplan_service = NetPlanEmgiIntegrationService(
        clock=lambda: spec.as_of,
        id_factory=lambda: f"sim-{next(id_seq):03d}",
    )
    netplan_doc = netplan_service.build_plan_document(
        tenant_id=tenant_id,
        scenario_key=f"sim-reconciliation-{spec.dataset_version}",
        manifest_id=manifest_version_sha256,
        market_context=market_context,
        requests=[
            CandidateDecisionRequest(
                site_id=store_id,
                sitescore_doc=sitescore_doc,
                feasibility_doc=feasibility_doc,
                economics_doc=persisted_economics,
            )
        ],
    )
    netplan_candidate = netplan_doc.candidates[0]
    netplan_basis = dict(netplan_candidate.evidence.financial_basis)
    solver_options = build_scenario_options(
        candidate_sites=netplan_doc.candidate_site_inputs()
    )
    opsboard_service = OpsBoardEmgiApprovalService(
        clock=lambda: spec.as_of,
        id_factory=lambda: f"sim-pkt-{next(id_seq):03d}",
    )
    review_packet = opsboard_service.open_review(
        netplan_doc,
        requested_by=ApprovalActor(
            subject_id="sim-reconciliation-operator",
            roles=frozenset({Role.OPERATIONS_MANAGER}),
        ),
    )
    evidence_bundle = opsboard_service.evidence_bundle(review_packet.packet_id)
    opsboard_basis = dict(evidence_bundle["candidate_evidence"][store_id]["financial_basis"])

    candidate_input_dict = netplan_candidate.to_dict()["candidate_input"]
    financial_checks = {
        "candidate_input_present": candidate_input_dict is not None,
        "economics_vs_netplan_basis_equal": economics_persisted_basis == netplan_basis,
        "netplan_vs_opsboard_basis_equal": netplan_basis == opsboard_basis,
        "period_unit_monthly": (
            economics_persisted_basis["period_unit"]
            == netplan_basis.get("period_unit")
            == opsboard_basis.get("period_unit")
            == "month"
        ),
        "period_grain_monthly": (
            economics_persisted_basis["period_grain"]
            == netplan_basis.get("period_grain")
            == opsboard_basis.get("period_grain")
            == PeriodGrain.MONTHLY.value
        ),
        "currency_equal": (
            economics_persisted_basis["currency"]
            == netplan_basis.get("currency")
            == opsboard_basis.get("currency")
            == "TWD"
        ),
        "as_of_equal": (
            economics_persisted_basis["as_of"]
            == netplan_basis.get("as_of")
            == opsboard_basis.get("as_of")
            == economics_persisted_basis["effective_as_of"]
            == netplan_basis.get("effective_as_of")
            == opsboard_basis.get("effective_as_of")
            == economics_persisted_basis["knowledge_as_of"]
            == netplan_basis.get("knowledge_as_of")
            == opsboard_basis.get("knowledge_as_of")
            == as_of_iso
        ),
        "format_version_equal": (
            persisted_economics.format_version
            == persisted_economics.assumptions.format_version
            == persisted_economics.metadata["target_format_snapshot"]["format_version"]
        ),
        "outlay_snapshot_equal": math.isclose(
            float(persisted_economics.metrics.total_initial_cash_outlay),
            float(persisted_economics.assumptions.total_initial_cash_outlay),
            rel_tol=0.0,
            abs_tol=1e-6,
        ),
        "economics_document_digest_equal": persisted_economics.digest == reloaded_economics.digest,
        "market_context_sha256_equal": (
            persisted_economics.source_market_context_sha256
            == netplan_candidate.evidence.market_context_sha256
            == market_context_sha256
        ),
        "document_digest_equal": netplan_doc.digest == evidence_bundle["document_digest"],
        "open_cost_equal": (
            candidate_input_dict is not None
            and float(candidate_input_dict["open_cost"])
            == float(persisted_economics.metrics.total_initial_cash_outlay)
        ),
        "expected_gross_margin_equal": (
            candidate_input_dict is not None
            and float(candidate_input_dict["expected_gross_margin"])
            == float(persisted_economics.metrics.average_monthly_ebitda) * 12.0
        ),
        "economics_equipment_capex_matches_format": math.isclose(
            float(persisted_economics.assumptions.total_equipment_capex),
            economics_equipment_original_cost,
            rel_tol=0.0,
            abs_tol=1e-6,
        ),
        "avm_depreciation_version_matches_contract": (
            avm_report.depreciation_version == AVM_DEPRECIATION_VERSION
            and avm_report.depreciation_applied is True
        ),
        "avm_as_of_equal": (
            avm_case.valuation_input.prediction_origin_time.astimezone(UTC).isoformat()
            == as_of_iso
            and avm_dep_evidence.get("effective_date") == spec.as_of.date().isoformat()
        ),
        "avm_lineage_bound": (
            manifest_version_sha256 in avm_case.valuation_input.source_snapshot_ids
            and persisted_economics.document_id in avm_case.valuation_input.source_snapshot_ids
        ),
        "avm_gm_matches_economics_annualized_ebitda": math.isclose(
            float(avm_case.valuation_input.gm_ttm),
            max(0.0, float(persisted_economics.metrics.average_monthly_ebitda) * 12.0),
            rel_tol=0.0,
            abs_tol=1e-6,
        ),
        "avm_equipment_original_cost_equal": cost_aligned,
        "avm_equipment_salvage_value_equal": salvage_aligned,
        "avm_useful_life_scope_exact_match": useful_life_scope_aligned,
        "avm_carrying_value_pooling_delta_zero": pooling_delta_zero,
        "avm_imports_site_economics_false": True,
    }
    avm_check_keys = {k for k in financial_checks if k.startswith("avm_")}
    financial_reconciliation = {
        "reconciled": all(financial_checks.values()),
        "economics_netplan_opsboard_reconciled": all(
            v for k, v in financial_checks.items() if k not in avm_check_keys
        ),
        "avm_asset_scope_reconciled": all(financial_checks[k] for k in avm_check_keys),
        "checks": financial_checks,
        "economics_persisted_basis": dict(economics_persisted_basis),
        "netplan_basis": dict(netplan_basis),
        "opsboard_basis": dict(opsboard_basis),
        "avm_reconciliation": dict(avm_perspective_reconciliation),
    }

    cohort_denominators = build_cohort_denominator_ledger(
        forecast_spec=spec,
        manifest=manifest,
        model_inventories=model_inventories,
        forecast_eligible_daily_rows=forecast_eligible_daily,
        forecast_horizon_rows_by_weeks=forecast_horizon_counts,
        forecast_exclusion_reason_counts=forecast_exclusion_counts,
        opening_cohort_evidence=opening_cohort_evidence,
    )

    deterministic_candidate_input = (
        {
            k: v
            for k, v in candidate_input_dict.items()
            if k != "source_snapshot_ids"
        }
        if candidate_input_dict is not None
        else None
    )

    deterministic_core: dict[str, Any] = {
        "label": SIMULATED_LABEL,
        "dataset_version": spec.dataset_version,
        "manifest_version_sha256": manifest_version_sha256,
        "tenant_id": tenant_id,
        "store_id": store_id,
        "source_store_id": source_store_id,
        "as_of": as_of_iso,
        "currency": economics_persisted_basis["currency"],
        "period_grain": economics_persisted_basis["period_grain"],
        "period_key": economics_persisted_basis["period_key"],
        "market_context_id": context_id,
        "market_context_sha256": market_context_sha256,
        "forecast": forecast_summary,
        "site_economics": {
            "contract_id": persisted_economics.contract_id,
            "contract_version": persisted_economics.contract_version,
            "engine_version": persisted_economics.engine_version,
            "source_market_context_id": persisted_economics.source_market_context_id,
            "source_market_context_sha256": persisted_economics.source_market_context_sha256,
            "source_market_context_document_sha256": persisted_economics.metadata.get(
                "source_market_context_document_sha256"
            ),
            "financial_basis": dict(economics_persisted_basis),
            "metrics": persisted_economics.metrics.to_dict(),
            "recommendation": persisted_economics.decision.recommendation.value,
        },
        "sitescore_v3": {
            "contract_id": sitescore_doc.contract_id,
            "contract_version": sitescore_doc.contract_version,
            "manifest_id": sitescore_doc.manifest_id,
            "readiness": sitescore_doc.assessment.readiness.value,
            "availability": sitescore_doc.assessment.availability.value,
            "decision": sitescore_doc.assessment.decision.value,
        },
        "heatzone": heatzone_summary,
        "avm": {
            "model_version": avm_report.model_version,
            "feature_version": avm_report.feature_version,
            "depreciation_version": avm_report.depreciation_version,
            "expected_depreciation_version": AVM_DEPRECIATION_VERSION,
            "depreciation_applied": avm_report.depreciation_applied,
            "fair_price": avm_report.fair_price.to_dict(),
            "asset_lens_p50": avm_asset_lens.p50,
            "asset_depreciation_evidence": avm_dep_evidence,
            "perspective_reconciliation": avm_perspective_reconciliation,
        },
        "netplan": {
            "admission": netplan_candidate.admission.value,
            "reasons": list(netplan_candidate.reasons),
            "market_context_sha256": netplan_candidate.evidence.market_context_sha256,
            "financial_basis": dict(netplan_basis),
            "policy_versions": dict(netplan_candidate.evidence.policy_versions),
            "candidate_input": deterministic_candidate_input,
            "solver_option_count": len(solver_options),
        },
        "financial_reconciliation": financial_reconciliation,
        "cohort_denominators": cohort_denominators,
    }
    return {
        **deterministic_core,
        "reconciliation_sha256": sha256_json(deterministic_core),
        "run_artifacts": {
            # Complete versioned SiteEconomics document (W13 input). It carries the run's
            # document_id/evaluated_at, so it lives outside the deterministic core; its
            # assumptions_sha256 must equal the core financial_basis on readback.
            "economics_document": persisted_economics.to_dict(),
            "economics_document_digest": persisted_economics.digest,
            "economics_document_id": persisted_economics.document_id,
            "feasibility_document_id": feasibility_doc.document_id,
            "sitescore_document_id": sitescore_doc.document_id,
            "heat_zone_id": hz_result_id,
            "avm_case_id": avm_case.case_id,
            "avm_report_id": avm_report.report_id,
            "netplan_document_id": netplan_doc.document_id,
            "netplan_document_digest": netplan_doc.digest,
            "netplan_source_snapshot_ids": (
                list(candidate_input_dict["source_snapshot_ids"])
                if candidate_input_dict is not None
                else []
            ),
            "opsboard_packet_id": review_packet.packet_id,
            "opsboard_document_digest": evidence_bundle["document_digest"],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("readback", "manifest"), default="readback")
    parser.add_argument("--admin-dsn", help="Loopback PostgreSQL admin DSN (required for --mode readback)")
    parser.add_argument("--as-of", default="2026-12-02")
    parser.add_argument("--stores", type=int, default=10)
    parser.add_argument("--order-days", type=int, default=180)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--dataset-version", default="sim-unified-v1")
    parser.add_argument("--include-default-scenarios", action="store_true")
    parser.add_argument("--verify-rerun", action="store_true")
    parser.add_argument("--print-schema", action="store_true")
    parser.add_argument("--scratch")
    parser.add_argument("--out")
    args = parser.parse_args(argv)

    if args.print_schema:
        print(json.dumps(MANIFEST_OUTPUT_SCHEMA, indent=2, ensure_ascii=False, sort_keys=True))
        return 0

    if not args.scratch or not args.out:
        parser.error("--scratch and --out are required unless --print-schema is set")
    out_path = Path(args.out)
    _assert_isolated_output(out_path)

    if args.mode == "manifest":
        manifest = run_manifest(args)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        rec = manifest["reconciliation"]
        cm = manifest.get("cross_module_reconciliation") or {}
        ok = bool(
            rec.get("every_order_landed_once")
            and rec.get("reconciled")
            and rec.get("replay_verified")
            and cm.get("netplan", {}).get("admission") == "ADMITTED"
            and cm.get("netplan", {}).get("candidate_input") is not None
            and cm.get("financial_reconciliation", {}).get("reconciled") is True
        )
        return 0 if ok else 1

    if not args.admin_dsn:
        parser.error("--admin-dsn is required when --mode readback")
    receipt = run(args)
    failures = readback_receipt_failures(receipt, verify_rerun=args.verify_rerun)
    receipt["exit_failures"] = failures
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(receipt, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
