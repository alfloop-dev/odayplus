from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from models.shared_ml.output_contracts import ModelOutputContractError
from models.shared_ml.production_runtime import (
    ModelInferenceResult,
    ProductionModelRuntime,
    production_model_execution_required,
    require_production_runtime,
)
from modules.sitescore.domain.scoring import (
    SITESCORE_FEATURE_VERSION,
    SITESCORE_MODEL_VERSION,
    RevenuePredictionBand,
    SiteScoreFeatureInput,
    SiteScoreReport,
    score_sites,
    score_sites_from_model_predictions,
    to_sitescore_model_row,
)
from modules.sitescore.infrastructure.repositories import (
    InMemorySiteScoreRepository,
    SiteScoreRepository,
)
from modules.sitescore.runtime import (
    SiteScoreRuntimeConfigurationError,
    sitescore_production_required,
)
from shared.domain import Prediction, PredictionRun, SiteScoreRun
from shared.domain.models import MEASUREMENT_UNMEASURED


@dataclass(frozen=True)
class SiteScoreExecution:
    reports: tuple[SiteScoreReport, ...]
    model_inference: ModelInferenceResult | None
    # The single effective prediction origin used for brand-transfer
    # enrichment, model rows, report scoring, and (by default) persistence.
    prediction_origin_time: datetime | None = None


class SiteScoreReportService:
    """Scores candidate sites and persists versioned reports.

    POC scoring may use the deterministic baseline. Production scoring requires
    an executable registered OSS model and never falls back to that baseline.
    Persistence assigns the durable, monotonically increasing
    ``report_version`` per candidate site (see repository).
    """

    def __init__(
        self,
        *,
        repository: SiteScoreRepository | None = None,
        model_runtime: ProductionModelRuntime | None = None,
        require_production_model: bool | None = None,
        runtime_mode: str | None = None,
        brand_transfer_resolver: Any = None,
    ) -> None:
        self.production_required = sitescore_production_required(runtime_mode)
        if self.production_required and (
            repository is None or isinstance(repository, InMemorySiteScoreRepository)
        ):
            raise SiteScoreRuntimeConfigurationError(
                "SiteScore production requires an injected durable repository"
            )
        self.repository = repository or InMemorySiteScoreRepository()
        self.model_runtime = model_runtime
        self.brand_transfer_resolver = (
            brand_transfer_resolver
            if brand_transfer_resolver is not None
            else _default_brand_transfer_resolver(self.repository)
        )
        self.require_production_model = (
            self.production_required or production_model_execution_required()
            if require_production_model is None
            else self.production_required or require_production_model
        )

    def score_candidates(
        self,
        features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
        *,
        prediction_origin_time: datetime | None = None,
        scored_at: datetime | None = None,
    ) -> list[SiteScoreReport]:
        return list(
            self.score_candidates_with_execution(
                features,
                prediction_origin_time=prediction_origin_time,
                scored_at=scored_at,
            ).reports
        )

    def score_candidates_with_execution(
        self,
        features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
        *,
        prediction_origin_time: datetime | None = None,
        scored_at: datetime | None = None,
    ) -> SiteScoreExecution:
        execution = self.infer_candidates(
            features,
            prediction_origin_time=prediction_origin_time,
            scored_at=scored_at,
        )
        return self.persist_execution(
            execution, prediction_origin_time=execution.prediction_origin_time,
        )

    def infer_candidates(
        self,
        features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
        *,
        prediction_origin_time: datetime | None = None,
        scored_at: datetime | None = None,
    ) -> SiteScoreExecution:
        """Compute an execution without writing reports or prediction lineage.

        Durable job handlers can run external inference outside their SQL
        transaction, then persist only after rechecking lease and authority.
        """
        # Resolve one effective origin before enrichment so the brand-transfer
        # point-in-time evaluation, the native model rows, report scoring, and
        # persistence all see the same instant when the caller omits it.
        origin = prediction_origin_time or datetime.now(UTC)
        feature_rows = self._enrich_brand_transfer(
            list(features),
            prediction_origin_time=origin,
        )
        inference: ModelInferenceResult | None = None
        if self.require_production_model:
            runtime = require_production_runtime(
                self.model_runtime,
                service="sitescore",
            )
            inference = runtime.infer(
                service="sitescore",
                rows=[
                    to_sitescore_model_row(feature, as_of=origin)
                    for feature in feature_rows
                ],
                expected_feature_schema_version=SITESCORE_FEATURE_VERSION,
            )
            # The output transform is model evidence, not an optional hint. A
            # runtime that returns no metadata mapping (or a non-mapping) must
            # fail closed here: passing output_transform=None onwards would
            # surface as a generic "transform missing" error and hide the fact
            # that the registered model returned nothing to check against.
            metadata = inference.model_metadata
            if not isinstance(metadata, Mapping):
                raise ModelOutputContractError(
                    "sitescore production inference returned model_metadata of "
                    f"type {type(metadata).__name__}; refusing to score without "
                    "a declared output transform"
                )
            if "output_transform" not in metadata:
                raise ModelOutputContractError(
                    "sitescore production inference declared no output_transform; "
                    "refusing to score with an unknown revenue horizon"
                )
            reports = score_sites_from_model_predictions(
                feature_rows,
                [
                    RevenuePredictionBand(p10=lower, p50=point, p90=upper)
                    for lower, point, upper in zip(
                        inference.lower,
                        inference.point,
                        inference.upper,
                        strict=True,
                    )
                ],
                model_version=inference.binding.model_id,
                output_transform=metadata.get("output_transform"),
                prediction_origin_time=origin,
                scored_at=scored_at,
                model_consumes_brand_transfer=_model_consumes_brand_transfer(metadata),
            )
        else:
            reports = score_sites(
                feature_rows,
                prediction_origin_time=origin,
                scored_at=scored_at,
            )
        return SiteScoreExecution(
            reports=tuple(reports),
            model_inference=inference,
            prediction_origin_time=origin,
        )

    def _enrich_brand_transfer(
        self,
        features: list[SiteScoreFeatureInput | Mapping[str, Any]],
        *,
        prediction_origin_time: datetime,
    ) -> list[SiteScoreFeatureInput | Mapping[str, Any]]:
        enriched: list[SiteScoreFeatureInput | Mapping[str, Any]] = []
        for raw in features:
            coerced = (
                raw
                if isinstance(raw, SiteScoreFeatureInput)
                else SiteScoreFeatureInput.from_mapping(raw)
            )
            if self.brand_transfer_resolver is None:
                # No stored observation or live classification can verify
                # caller-supplied transfer fields (e.g. before the observation
                # schema exists), so they are dropped, never trusted.
                enriched.append(coerced.without_brand_transfer())
                continue
            # Always bind the target brand and re-evaluate through the
            # authoritative resolver at the effective origin, tenant scope, and
            # live brand classifications; pre-filled caller brand-transfer
            # fields are always replaced, never trusted.
            resolved, _ = self.brand_transfer_resolver.enrich_feature(
                coerced,
                as_of=prediction_origin_time,
            )
            enriched.append(resolved)
        return enriched

    def persist_execution(
        self,
        execution: SiteScoreExecution,
        *,
        prediction_origin_time: datetime | None = None,
        prediction_run_id: str | None = None,
    ) -> SiteScoreExecution:
        """Persist a computed execution inside the caller's transaction.

        This method does not claim job ownership. A job caller must first lock
        and validate its canonical checkpoint and active delivery fence.
        """
        inference = execution.model_inference
        if self.require_production_model and inference is None:
            raise ModelOutputContractError(
                "SiteScore production persistence requires an admitted model execution"
            )
        saved_reports = self._persist_reports(
            execution.reports,
            prediction_origin_time=prediction_origin_time or execution.prediction_origin_time,
            model_version_id=(inference.binding.model_id if inference else SITESCORE_MODEL_VERSION),
            prediction_run_id=prediction_run_id,
        )
        return SiteScoreExecution(
            reports=tuple(saved_reports),
            model_inference=inference,
            prediction_origin_time=prediction_origin_time or execution.prediction_origin_time,
        )

    def _persist_reports(
        self,
        reports: Iterable[SiteScoreReport],
        *,
        prediction_origin_time: datetime | None,
        model_version_id: str,
        prediction_run_id: str | None = None,
    ) -> list[SiteScoreReport]:
        saved_reports = [self.repository.save_report(report) for report in reports]

        if saved_reports:
            run_id = prediction_run_id or f"pred-run-sitescore-{uuid4()}"
            origin = prediction_origin_time or datetime.now(UTC)
            run = PredictionRun(
                prediction_run_id=run_id,
                model_version_id=model_version_id,
                feature_snapshot_time=origin,
                prediction_origin_time=origin,
                prediction_horizon="m12",
                run_status="succeeded",
            )
            self.repository.save_prediction_run(run)

            for report in saved_reports:
                run_summary = SiteScoreRun(
                    sitescore_run_id=report.sitescore_run_id,
                    candidate_site_id=report.candidate_site_id,
                    target_format_code=report.target_format_code,
                    prediction_run_id=run_id,
                    m1_p10=report.m1.p10,
                    m1_p50=report.m1.p50,
                    m1_p90=report.m1.p90,
                    m3_p10=report.m3.p10,
                    m3_p50=report.m3.p50,
                    m3_p90=report.m3.p90,
                    m6_p10=report.m6.p10,
                    m6_p50=report.m6.p50,
                    m6_p90=report.m6.p90,
                    m12_p10=report.m12.p10,
                    m12_p50=report.m12.p50,
                    m12_p90=report.m12.p90,
                    payback_p50_months=report.payback_p50_months,
                    decision_recommendation=report.recommendation.value.lower(),
                )
                self.repository.save_sitescore_run(run_summary)

                prediction = Prediction(
                    prediction_run_id=run_id,
                    entity_type="candidate_site",
                    entity_id=report.candidate_site_id,
                    target_name="revenue",
                    p10_value=report.m12.p10,
                    p50_value=report.m12.p50,
                    p90_value=report.m12.p90,
                    unit="TWD",
                    # An abstaining report scores with a numeric 0.0 but was
                    # never measured; persisting that as the canonical
                    # confidence would be indistinguishable from a measured
                    # zero, so absence crosses this boundary as NULL.
                    confidence=(
                        None
                        if report.confidence_status == MEASUREMENT_UNMEASURED
                        else report.confidence
                    ),
                    confidence_status=report.confidence_status,
                )
                self.repository.save_prediction(prediction)

        return saved_reports


def _default_brand_transfer_resolver(repository: Any) -> Any:
    """Wire durable brand-transfer resolution from a SQL-backed SiteScore repository."""
    engine = getattr(repository, "engine", None)
    if engine is None:
        return None
    if not all(
        callable(getattr(engine, attr, None)) for attr in ("query", "query_one", "execute")
    ):
        return None
    from modules.sitescore.application.brand_transfer import BrandTransferFeatureResolver
    from shared.infrastructure.persistence.brand_transfer import (
        DurableBrandTransferObservationRepository,
        brand_transfer_schema_available,
    )

    if not brand_transfer_schema_available(engine):
        return None
    from shared.infrastructure.persistence.repositories import (
        DurableBrandRepository,
        DurableStoreRepository,
    )

    return BrandTransferFeatureResolver(
        DurableBrandTransferObservationRepository(engine),
        DurableBrandRepository(engine),
        store_repository=DurableStoreRepository(engine),
    )


def _model_consumes_brand_transfer(metadata: Mapping[str, Any]) -> bool:
    if metadata.get("consumes_brand_transfer") is True:
        return True
    feature_columns = metadata.get("feature_columns")
    return isinstance(feature_columns, (list, tuple, set, frozenset)) and (
        "brand_transfer_ratio" in feature_columns
    )


def _feature_mapping(
    feature: SiteScoreFeatureInput | Mapping[str, Any],
) -> Mapping[str, Any]:
    if isinstance(feature, Mapping):
        return feature
    return dict(feature.__dict__)


def run_sitescore_reports(
    features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
    *,
    repository: SiteScoreRepository | None = None,
    prediction_origin_time: datetime | None = None,
    scored_at: datetime | None = None,
    model_runtime: ProductionModelRuntime | None = None,
    require_production_model: bool | None = None,
    runtime_mode: str | None = None,
    brand_transfer_resolver: Any = None,
) -> list[SiteScoreReport]:
    return SiteScoreReportService(
        repository=repository,
        model_runtime=model_runtime,
        require_production_model=require_production_model,
        runtime_mode=runtime_mode,
        brand_transfer_resolver=brand_transfer_resolver,
    ).score_candidates(
        features,
        prediction_origin_time=prediction_origin_time,
        scored_at=scored_at,
    )


__all__ = ["SiteScoreExecution", "SiteScoreReportService", "run_sitescore_reports"]
