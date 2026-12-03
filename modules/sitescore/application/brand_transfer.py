"""Production ingestion and SiteScore feature resolution for brand transfer.

Both deterministic simulated inputs (2026-12-01 owner decision) and future real
external data feeds enter through :class:`BrandTransferIngestionService` and are
consumed by SiteScore through :class:`BrandTransferFeatureResolver`, so
replacing simulated data with real observations requires zero code changes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from modules.sitescore.domain.brand_transfer import (
    SIMULATED_VALIDATION_NOTICE,
    BrandTransferDataOrigin,
    BrandTransferEvaluation,
    BrandTransferObservation,
    BrandTransferObservationRepository,
    BrandTransferPolicy,
    aggregate_brand_transfer_observations,
    compute_data_quality_score,
    compute_payload_sha256,
    compute_transfer_confidence,
    is_compatible_denominator_definition,
    load_brand_transfer_records_from_json,
    observation_scope_matches_format,
)
from modules.sitescore.domain.scoring import SiteScoreFeatureInput


class BrandTransferIngestionError(ValueError):
    """Raised when a brand-transfer batch violates contract or trust boundaries."""


@dataclass(frozen=True)
class BrandTransferIngestionReceipt:
    """Auditable ingestion receipt binding run identity, lineage, and origin."""

    pipeline_run_id: str
    ingested_count: int
    observation_ids: tuple[str, ...]
    source_references: tuple[str, ...]
    data_origins: tuple[str, ...]
    simulated_notice: str | None
    ingested_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "pipeline_run_id": self.pipeline_run_id,
            "ingested_count": self.ingested_count,
            "observation_ids": list(self.observation_ids),
            "source_references": list(self.source_references),
            "data_origins": list(self.data_origins),
            "simulated_notice": self.simulated_notice,
            "ingested_at": self.ingested_at.astimezone(UTC).isoformat(),
        }


class BrandTransferIngestionService:
    """Validates, binds brand classifications, computes quality, and persists."""

    def __init__(
        self,
        observation_repository: BrandTransferObservationRepository,
        brand_repository: Any,
        *,
        store_repository: Any | None = None,
        policy: BrandTransferPolicy | None = None,
    ) -> None:
        self.observation_repository = observation_repository
        self.brand_repository = brand_repository
        self.store_repository = store_repository
        self.policy = policy or BrandTransferPolicy()

    def ingest_file(
        self,
        path: str | Path,
        *,
        pipeline_run_id: str | None = None,
        ingested_at: datetime | None = None,
    ) -> BrandTransferIngestionReceipt:
        """Ingest brand-transfer records from a JSON file (simulated or real)."""
        records = load_brand_transfer_records_from_json(path)
        return self.ingest_records(
            records,
            pipeline_run_id=pipeline_run_id,
            ingested_at=ingested_at,
        )

    def ingest_records(
        self,
        records: Iterable[BrandTransferObservation | Mapping[str, Any]],
        *,
        pipeline_run_id: str | None = None,
        ingested_at: datetime | None = None,
    ) -> BrandTransferIngestionReceipt:
        """Validate and persist a batch of brand-transfer observations."""
        raw_items = list(records)
        if not raw_items:
            raise BrandTransferIngestionError("BRAND_TRANSFER_EMPTY_BATCH")

        run_id = pipeline_run_id or f"brand-transfer-ingest-{uuid4()}"
        batch_ingested_at = (ingested_at or datetime.now(UTC)).astimezone(UTC)

        validated: list[BrandTransferObservation] = []
        for item in raw_items:
            validated.append(
                self._prepare_observation(
                    item,
                    pipeline_run_id=run_id,
                    default_ingested_at=batch_ingested_at,
                )
            )

        engine = getattr(self.observation_repository, "engine", None)
        tx = getattr(engine, "transaction", None)
        try:
            if callable(tx):
                with tx():
                    for obs in validated:
                        self.observation_repository.save_observation(obs)
            else:
                for obs in validated:
                    self.observation_repository.save_observation(obs)
        except ValueError as exc:
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_TENANT_CONFLICT: {exc}"
            ) from exc

        origins = tuple(dict.fromkeys(obs.data_origin for obs in validated))
        simulated_notice = (
            SIMULATED_VALIDATION_NOTICE
            if BrandTransferDataOrigin.SIMULATED.value in origins
            else None
        )
        return BrandTransferIngestionReceipt(
            pipeline_run_id=run_id,
            ingested_count=len(validated),
            observation_ids=tuple(obs.observation_id for obs in validated),
            source_references=tuple(dict.fromkeys(obs.source_reference for obs in validated)),
            data_origins=origins,
            simulated_notice=simulated_notice,
            ingested_at=batch_ingested_at,
        )

    def _prepare_observation(
        self,
        item: BrandTransferObservation | Mapping[str, Any],
        *,
        pipeline_run_id: str,
        default_ingested_at: datetime,
    ) -> BrandTransferObservation:
        if isinstance(item, BrandTransferObservation):
            obs = item
            raw_payload: Mapping[str, Any] = obs.to_dict()
        else:
            payload = dict(item)
            lineage = payload.get("lineage")
            if isinstance(lineage, Mapping):
                lineage_copy = dict(lineage)
                lineage_copy.setdefault("ingested_at", default_ingested_at.isoformat())
                lineage_copy.setdefault("pipeline_run_id", pipeline_run_id)
                payload["lineage"] = lineage_copy
            else:
                payload.setdefault("ingested_at", default_ingested_at.isoformat())
                payload.setdefault("pipeline_run_id", pipeline_run_id)
            try:
                obs = BrandTransferObservation.from_mapping(payload)
            except (KeyError, TypeError, ValueError) as exc:
                raise BrandTransferIngestionError(f"BRAND_TRANSFER_CONTRACT_INVALID: {exc}") from exc
            raw_payload = payload

        # Point-in-time check at ingestion: cannot ingest future-dated windows.
        if obs.observation_window_end > obs.ingested_at.astimezone(UTC).date():
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_FUTURE_OBSERVATION: {obs.observation_id}"
            )

        # Statistical denominator contract: reject incompatible definitions
        # before persistence/aggregation.
        if not is_compatible_denominator_definition(
            obs.denominator_definition, policy=self.policy
        ):
            raise BrandTransferIngestionError(
                "BRAND_TRANSFER_INCOMPATIBLE_DENOMINATOR: "
                f"{obs.observation_id} ({obs.denominator_definition!r} != "
                f"{self.policy.denominator_definition!r})"
            )

        # Trust boundary: verify both brands exist, belong to the same tenant,
        # and match their preserved classification in core.brands.
        source_brand = self.brand_repository.get_brand(obs.source_brand_id)
        target_brand = self.brand_repository.get_brand(obs.target_brand_id)
        if source_brand is None or target_brand is None:
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_UNKNOWN_BRAND: {obs.observation_id}"
            )
        if source_brand.tenant_id != obs.tenant_id or target_brand.tenant_id != obs.tenant_id:
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_TENANT_MISMATCH: {obs.observation_id}"
            )
        if (
            source_brand.brand_type != obs.source_brand_type
            or target_brand.brand_type != obs.target_brand_type
        ):
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_CLASSIFICATION_MISMATCH: {obs.observation_id}"
            )
        if (
            source_brand.brand_type not in self.policy.allowed_source_brand_types
            or target_brand.brand_type not in self.policy.allowed_target_brand_types
        ):
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_CLASSIFICATION_OUT_OF_SCOPE: {obs.observation_id}"
            )

        obs = self._bind_store_scope(obs)

        effective_min_sample = max(obs.min_sample_size, self.policy.min_sample_size)
        effective_staleness = min(
            obs.staleness_threshold_days, self.policy.staleness_threshold_days
        )
        computed_conf = compute_transfer_confidence(
            obs.sample_size,
            obs.transfer_ratio,
            min_sample_size=effective_min_sample,
        )
        if computed_conf is not None and obs.confidence is not None:
            normalized_conf: float | None = round(min(computed_conf, obs.confidence), 4)
        else:
            normalized_conf = computed_conf

        freshness_at_ingest = max(
            0, (obs.ingested_at.astimezone(UTC).date() - obs.observation_window_end).days
        )
        computed_dq = compute_data_quality_score(
            obs.sample_size,
            freshness_at_ingest,
            effective_staleness,
            obs.measurement_method,
            min_sample_size=effective_min_sample,
        )
        if computed_dq is not None and obs.data_quality_score is not None:
            normalized_dq: float | None = round(min(computed_dq, obs.data_quality_score), 4)
        else:
            normalized_dq = computed_dq

        return replace(
            obs,
            confidence=normalized_conf,
            data_quality_score=normalized_dq,
            source_sha=obs.source_sha or compute_payload_sha256(raw_payload),
            pipeline_run_id=obs.pipeline_run_id or pipeline_run_id,
        )

    def _bind_store_scope(self, obs: BrandTransferObservation) -> BrandTransferObservation:
        """Verify an optional store context against the core store master.

        A store-scoped observation must reference a current store of the same
        tenant that is operated by the observation's target brand, with a
        consistent format; the format is filled from the store master so the
        measurement is only consumed for that format.
        """
        if not obs.store_id:
            return obs
        if self.store_repository is None:
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_STORE_SCOPE_UNVERIFIABLE: {obs.observation_id}"
            )
        store = self.store_repository.get_store(obs.store_id)
        if store is None or not getattr(store, "is_current", True):
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_UNKNOWN_STORE: {obs.observation_id}"
            )
        if store.tenant_id != obs.tenant_id:
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_STORE_TENANT_MISMATCH: {obs.observation_id}"
            )
        if store.brand_id != obs.target_brand_id:
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_STORE_BRAND_MISMATCH: {obs.observation_id}"
            )
        if not store.store_format_code or (
            obs.store_format_code and obs.store_format_code != store.store_format_code
        ):
            raise BrandTransferIngestionError(
                f"BRAND_TRANSFER_STORE_FORMAT_MISMATCH: {obs.observation_id}"
            )
        return replace(obs, store_format_code=store.store_format_code)


@dataclass(frozen=True)
class BrandTransferTargetBinding:
    """Outcome of binding a candidate's target format to one tenant brand."""

    target_brand_id: str
    reason: str


class BrandTransferFeatureResolver:
    """Resolves persisted, tenant-scoped brand transfer signals for SiteScore."""

    def __init__(
        self,
        observation_repository: BrandTransferObservationRepository,
        brand_repository: Any | None = None,
        *,
        store_repository: Any | None = None,
        policy: BrandTransferPolicy | None = None,
    ) -> None:
        self.observation_repository = observation_repository
        self.brand_repository = brand_repository
        self.store_repository = store_repository
        self.policy = policy or BrandTransferPolicy()

    def bind_target_brand(
        self,
        *,
        tenant_id: str,
        target_format_code: str,
        requested_target_brand_id: str = "",
    ) -> BrandTransferTargetBinding:
        """Bind a candidate to the tenant brand that operates its target format.

        Candidate sites record only ``target_format_code``. The authoritative
        format-to-brand binding is the tenant's current store master
        (``stores.brand_id`` / ``stores.store_format_code``) restricted to
        brands whose live classification is an allowed transfer target. The
        binding is used only when it is unique; an ambiguous or absent binding
        fails closed. A caller-supplied ``target_brand_id`` is accepted only
        when it agrees with that binding, or, where the store master carries no
        binding for the format, when it is a live same-tenant brand of an
        allowed target classification.
        """
        if not tenant_id:
            return BrandTransferTargetBinding("", "brand_transfer_target_unbound_tenant")
        allowed_targets = self._allowed_target_brands(tenant_id)
        format_brands = self._format_brands(tenant_id, target_format_code)
        bound = sorted(format_brands & allowed_targets) if format_brands is not None else []
        requested = (requested_target_brand_id or "").strip()

        if len(bound) > 1:
            return BrandTransferTargetBinding("", "brand_transfer_target_format_ambiguous")
        if len(bound) == 1:
            if requested and requested != bound[0]:
                return BrandTransferTargetBinding("", "brand_transfer_target_binding_conflict")
            return BrandTransferTargetBinding(bound[0], "store_format_binding")
        if requested:
            if allowed_targets is not None and requested not in allowed_targets:
                return BrandTransferTargetBinding("", "brand_transfer_target_brand_not_allowed")
            return BrandTransferTargetBinding(requested, "requested_target_brand")
        return BrandTransferTargetBinding("", "brand_transfer_target_format_unbound")

    def _allowed_target_brands(self, tenant_id: str) -> set[str] | None:
        if self.brand_repository is None:
            return None
        return {
            brand.brand_id
            for brand in self.brand_repository.list_brands()
            if brand.tenant_id == tenant_id
            and brand.brand_type in self.policy.allowed_target_brand_types
            and getattr(brand, "status", "active") == "active"
        }

    def _format_brands(self, tenant_id: str, target_format_code: str) -> set[str] | None:
        if self.store_repository is None or not target_format_code:
            return None
        return {
            store.brand_id
            for store in self.store_repository.list_stores(tenant_id=tenant_id)
            if store.tenant_id == tenant_id
            and store.is_current
            and store.brand_id
            and store.store_format_code == target_format_code
        }

    def evaluate_for_site(
        self,
        *,
        tenant_id: str,
        geo_cell_id: str,
        target_brand_id: str,
        as_of: datetime,
        target_format_code: str,
    ) -> BrandTransferEvaluation:
        """Evaluate persisted brand-transfer observations for one candidate site.

        Store-scoped observations count only for the candidate's target format
        and only while their store is still a current same-tenant store of the
        target brand; they never widen to area scope.
        """
        if not tenant_id:
            raise ValueError("tenant_id is required for brand transfer evaluation")
        if not geo_cell_id or not target_brand_id:
            return aggregate_brand_transfer_observations(
                (),
                tenant_id=tenant_id,
                geo_cell_id=geo_cell_id,
                target_brand_id=target_brand_id,
                as_of=as_of,
                policy=self.policy,
            )

        observations = [
            obs
            for obs in self.observation_repository.list_observations(
                tenant_id=tenant_id,
                geo_cell_id=geo_cell_id,
                target_brand_id=target_brand_id,
            )
            if observation_scope_matches_format(obs, target_format_code)
            and self._store_scope_current(obs, tenant_id=tenant_id)
        ]
        brand_classifications: dict[str, str] | None = None
        if self.brand_repository is not None:
            brand_classifications = {
                brand.brand_id: brand.brand_type
                for brand in self.brand_repository.list_brands()
                if brand.tenant_id == tenant_id
            }
        return aggregate_brand_transfer_observations(
            observations,
            tenant_id=tenant_id,
            geo_cell_id=geo_cell_id,
            target_brand_id=target_brand_id,
            as_of=as_of,
            target_format_code=target_format_code,
            policy=self.policy,
            brand_classifications=brand_classifications,
        )

    def _store_scope_current(self, obs: BrandTransferObservation, *, tenant_id: str) -> bool:
        if not obs.store_id:
            return True
        if self.store_repository is None:
            return False
        store = self.store_repository.get_store(obs.store_id)
        return (
            store is not None
            and getattr(store, "is_current", True)
            and store.tenant_id == tenant_id
            and store.brand_id == obs.target_brand_id
            and store.store_format_code == obs.store_format_code
        )

    def enrich_feature(
        self,
        feature: SiteScoreFeatureInput,
        *,
        target_brand_id: str | None = None,
        as_of: datetime | None = None,
    ) -> tuple[SiteScoreFeatureInput, BrandTransferEvaluation]:
        """Bind the target brand, then attach the evaluated signal and lineage.

        Every caller-supplied brand-transfer field on ``feature`` is replaced by
        the evaluation, so an unbound or forged pre-filled state never survives.
        """
        resolved_as_of = as_of or datetime.now(UTC)
        binding = self.bind_target_brand(
            tenant_id=feature.tenant_id,
            target_format_code=feature.target_format_code,
            requested_target_brand_id=(
                feature.target_brand_id if target_brand_id is None else target_brand_id
            ),
        )
        geo_cell_id = feature.h3_index or feature.heat_zone_id
        if not binding.target_brand_id:
            # No authoritative target brand: there is nothing to evaluate. Drop
            # any caller-supplied signal so it can never be trusted; scoring then
            # reports an unmodelled transfer with no uplift.
            evaluation = replace(
                aggregate_brand_transfer_observations(
                    (),
                    tenant_id=feature.tenant_id,
                    geo_cell_id=geo_cell_id,
                    target_brand_id="",
                    as_of=resolved_as_of,
                    policy=self.policy,
                ),
                exclusion_reason=binding.reason,
            )
            return feature.without_brand_transfer(), evaluation
        evaluation = self.evaluate_for_site(
            tenant_id=feature.tenant_id,
            geo_cell_id=geo_cell_id,
            target_brand_id=binding.target_brand_id,
            as_of=resolved_as_of,
            target_format_code=feature.target_format_code,
        )
        enriched = replace(
            feature.with_brand_transfer_evaluation(evaluation),
            target_brand_id=binding.target_brand_id,
        )
        return enriched, evaluation


__all__ = [
    "BrandTransferFeatureResolver",
    "BrandTransferIngestionError",
    "BrandTransferIngestionReceipt",
    "BrandTransferIngestionService",
    "BrandTransferTargetBinding",
]
