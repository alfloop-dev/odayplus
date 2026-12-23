from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from models.shared_ml.output_contracts import ModelOutputContractError
from models.shared_ml.production_runtime import (
    ModelInferenceResult,
    ProductionModelRuntime,
    production_model_execution_required,
    require_production_runtime,
)
from modules.site_economics.application.context_inputs import (
    SiteEconomicsInputError,
    content_sha256,
    select_market_context,
)
from modules.site_economics.application.service import (
    SimulationOverrides,
    SiteEconomicsService,
)
from modules.site_economics.domain.contracts import (
    CONTRACT_ID as ECONOMICS_CONTRACT_ID,
)
from modules.site_economics.domain.contracts import (
    CONTRACT_VERSION as ECONOMICS_CONTRACT_VERSION,
)
from modules.site_economics.domain.contracts import (
    ENGINE_VERSION as ECONOMICS_ENGINE_VERSION,
)
from modules.site_economics.domain.contracts import (
    validate_site_economics_document,
)
from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    TargetFormatRegistry,
    TargetFormatSpec,
    require_oday_g2_configuration,
)
from modules.site_economics.domain.models import EconomicsDecision
from modules.site_feasibility.application.service import SiteFeasibilityService
from modules.site_feasibility.domain.contracts import (
    validate_site_feasibility_document,
)
from modules.site_feasibility.domain.models import FeasibilityDecision
from modules.sitescore.domain.scoring import (
    SITESCORE_FEATURE_VERSION,
    SITESCORE_MODEL_VERSION,
    Interval,
    RevenuePredictionBand,
    SiteScoreFeatureInput,
    SiteScoreRecommendation,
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
from modules.sitescore.v3.application.service import (
    SiteScoreV3Service,
    extract_component_score,
)
from modules.sitescore.v3.domain.contracts import validate_sitescore_v3_document
from modules.sitescore.v3.domain.models import (
    DecisionReadiness,
    ScoreAvailability,
    SiteScoreDecision,
)
from shared.domain import Prediction, PredictionRun, SiteScoreRun
from shared.domain.models import MEASUREMENT_UNMEASURED

_MANIFEST_KEYS = (
    "manifest_id",
    "product_manifest_id",
    "feature_manifest_id",
    "source_manifest_id",
    "release_id",
)
_V3_COMPONENT_FIELDS = (
    "demand_score",
    "format_score",
    "ramp_score",
    "cannibalization_score",
    "economics_score",
    "policy_score",
)
_OVERRIDE_FIELDS = (
    "format_code",
    "format_version",
    "monthly_rent",
    "area_ping",
    "lease_term_months",
    "annual_discount_rate",
    "debt_ratio",
    "annual_interest_rate",
    "demand_multiplier",
    "competitor_discount",
    "cannibalization_discount",
    "custom_equipment_capex",
    "custom_fitout_capex",
    "insurance_annual_cost",
)


@dataclass(frozen=True)
class SiteScoreDecisionContext:
    """Resolved, detached inputs for SiteFeasibility, SiteEconomics, and SiteScore v3."""

    site_id: str
    tenant_id: str
    manifest_id: str
    market_context: dict[str, Any] | None
    market_context_status: str  # "available" | "missing" | "unavailable" | "invalid"
    market_context_reason: str | None
    market_context_id: str | None
    market_context_document_id: str | None
    market_context_sha256: str | None
    surveys: tuple[dict[str, Any], ...]
    survey_revisions: tuple[dict[str, Any], ...]
    survey_status: str  # "available" | "missing" | "unavailable"
    survey_reason: str | None
    format_code: str
    format_version: str | None
    assumption_version: str | None
    format_spec_sha256: str | None
    format_status: str  # "available" | "unknown_format" | "incomplete"
    format_reason: str | None
    format_missing_fields: tuple[str, ...] = ()
    overrides: Mapping[str, Any] | None = None
    market_context_document_sha256: str | None = None

    def pin_dict(self) -> dict[str, Any]:
        """Return compact deterministic JSON-serializable pin for job & retry verification.

        The selected child hash alone misses a re-released envelope that keeps
        its document ID and child, so the whole released document hash (the
        one SiteEconomics records as its source) is pinned as well.
        """
        return {
            "manifest_id": self.manifest_id,
            "market_context_status": self.market_context_status,
            "market_context_id": self.market_context_id,
            "market_context_document_id": self.market_context_document_id,
            "market_context_sha256": self.market_context_sha256,
            "market_context_document_sha256": self.market_context_document_sha256,
            "survey_status": self.survey_status,
            "survey_revisions": [dict(row) for row in self.survey_revisions],
            "format_code": self.format_code,
            "format_version": self.format_version,
            "assumption_version": self.assumption_version,
            "format_spec_sha256": self.format_spec_sha256,
            "format_status": self.format_status,
        }


DECISION_CONTEXT_UNCHANGED = "unchanged"
DECISION_CONTEXT_SUPERSEDED = "superseded"
DECISION_CONTEXT_UNVERIFIED = "unverified"

# Statuses produced only when the released market document could not be read
# or failed validation. Every other status is a confirmed source state.
_UNVERIFIED_MARKET_CONTEXT_STATUSES = frozenset({"invalid"})


def classify_decision_context(pinned: Mapping[str, Any], current: Mapping[str, Any]) -> str:
    """Compare a recorded decision context pin with a freshly resolved one.

    ``superseded`` means the sources were confirmed re-released, so the pinned
    work can never publish and an authorized new attempt may re-pin.
    ``unverified`` means the current read or validation failed; nothing is
    known to have changed, so only the same request may be retried later.
    """
    if dict(current) == dict(pinned):
        return DECISION_CONTEXT_UNCHANGED
    if current.get("market_context_status") in _UNVERIFIED_MARKET_CONTEXT_STATUSES:
        return DECISION_CONTEXT_UNVERIFIED
    return DECISION_CONTEXT_SUPERSEDED


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_manifest_id(source: Any) -> str | None:
    if not isinstance(source, Mapping):
        return None
    for key in _MANIFEST_KEYS:
        found = _non_empty_str(source.get(key))
        if found is not None:
            return found
    refs = source.get("component_manifest_refs")
    if isinstance(refs, (list, tuple)):
        for ref in refs:
            found = _extract_manifest_id(ref)
            if found is not None:
                return found
    metadata = source.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("manifest_id", "product_manifest_id"):
            found = _non_empty_str(metadata.get(key))
            if found is not None:
                return found
    return None


def _resolve_manifest_id(root: Mapping[str, Any], selected_context: Mapping[str, Any]) -> str:
    """Resolve manifest ID from selected context first, then root metadata (never siblings)."""
    from_context = _extract_manifest_id(selected_context)
    if from_context is not None:
        return from_context
    root_without_siblings = {k: v for k, v in root.items() if k != "contexts"}
    return _extract_manifest_id(root_without_siblings) or ""


def _inspect_format_missing_fields(spec: TargetFormatSpec) -> tuple[str, ...]:
    missing: list[str] = []
    if spec.unallocated_package_cost is not None and spec.unallocated_package_cost != 0:
        missing.append("unallocated_package_cost")
    for field_name in (
        "utilities_spec",
        "maintenance_spec",
        "financing_spec",
        "tax_spec",
        "residual_spec",
        "ramp_spec",
        "seasonality_spec",
    ):
        if getattr(spec, field_name) is None:
            missing.append(field_name)
    residual = spec.residual_spec
    if residual is not None:
        for field_name in (
            "equipment_salvage_ratio",
            "fitout_salvage_ratio",
            "recover_lease_deposit",
            "decommissioning_and_reinstatement_cost",
        ):
            if getattr(residual, field_name) is None:
                missing.append(f"residual_spec.{field_name}")
    for idx, item in enumerate(spec.machine_mix.items):
        model = item.machine_model
        prefix = f"machine_mix.items[{idx}]({model.model_id})"
        if item.effective_turns_per_day is None:
            missing.append(f"{prefix}.baseline_turns_per_day")
        for field_name in (
            "water_liters_per_cycle",
            "electricity_kwh_per_cycle",
            "gas_kg_per_cycle",
            "detergent_cost_per_cycle",
            "monthly_maintenance_per_unit",
        ):
            if getattr(model, field_name) is None:
                missing.append(f"{prefix}.{field_name}")
    for asset in spec.capital_assets:
        if asset.monthly_fixed_operating_cost is None:
            missing.append(f"capital_assets[{asset.asset_id}].monthly_fixed_operating_cost")
    if spec.format_code.upper() == "ODAY_G2":
        for field_name in ("target_area_ping_min", "target_area_ping_max", "recommended_area_ping"):
            if getattr(spec, field_name) is None:
                missing.append(field_name)
        if spec.format_version == "1.0.0":
            missing.append("format_version(legacy_v1_not_admitted)")
    return tuple(missing)


def _resolve_format_state(
    registry: TargetFormatRegistry | Any,
    format_code: str,
    format_version: str | None = None,
) -> tuple[str, str | None, str | None, str | None, str, str | None, tuple[str, ...]]:
    code = (format_code or "ODAY_G2").strip() or "ODAY_G2"
    try:
        spec = registry.get(code, format_version)
    except (KeyError, ValueError) as exc:
        return (code, format_version, None, None, "unknown_format", str(exc), ("format_spec",))
    try:
        spec_sha = content_sha256(spec.to_dict())
    except (SiteEconomicsInputError, TypeError, ValueError):
        return (
            spec.format_code,
            spec.format_version,
            None,
            None,
            "unknown_format",
            "Target format specification is not finite JSON.",
            ("format_spec",),
        )
    assumption_version = f"{spec.format_code}@{spec.format_version}:{spec_sha[:12]}"
    try:
        require_oday_g2_configuration(spec)
    except ValueError as exc:
        missing_fields = _inspect_format_missing_fields(spec)
        return (
            spec.format_code,
            spec.format_version,
            assumption_version,
            spec_sha,
            "incomplete",
            str(exc),
            missing_fields,
        )
    return (
        spec.format_code,
        spec.format_version,
        assumption_version,
        spec_sha,
        "available",
        None,
        (),
    )


def resolve_decision_context(
    persistence: Any,
    *,
    tenant_id: str,
    candidate_site_id: str,
    target_format_code: str,
    target_format_version: str | None = None,
    principal: Any = None,
    actor_id: str | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> SiteScoreDecisionContext:
    """Resolve market context, physical feasibility surveys, and format/assumption version."""
    from modules.external_data.application.market_data_facade import (
        MarketDataAuthorizationError,
        MarketDataFacadeError,
        MarketDataNotFoundError,
        MarketDataValidationError,
    )
    from modules.listing.application.intake_score_delivery import ScoreDeliveryDenied
    from shared.auth import Principal, Role, Scope

    # 1. Market context (emgi.site-market-context.v1)
    market_context: dict[str, Any] | None = None
    market_context_status = "unavailable"
    market_context_reason: str | None = None
    market_context_id: str | None = None
    market_context_document_id: str | None = None
    market_context_sha256: str | None = None
    market_context_document_sha256: str | None = None
    manifest_id = ""

    facade = getattr(persistence, "market_data_facade", None)
    if facade is None:
        market_context_status = "unavailable"
        market_context_reason = "Market data facade is not configured on persistence bundle."
    else:
        effective_principal = (
            principal
            if principal is not None
            else Principal(
                subject_id=f"service:sitescore-worker:{actor_id or 'system'}",
                roles=frozenset({Role.EXPANSION_USER}),
                scope=Scope(tenant_id=tenant_id),
            )
        )
        try:
            raw_doc = facade.get_site_market_context_document(
                site_id=candidate_site_id,
                tenant_id=tenant_id,
                principal=effective_principal,
            )
        except MarketDataAuthorizationError as exc:
            raise ScoreDeliveryDenied("SITESCORE_MARKET_CONTEXT_AUTHORIZATION_DENIED") from exc
        except MarketDataNotFoundError as exc:
            market_context_status = "missing"
            market_context_reason = str(exc) or "Site market context document was not found."
        except (MarketDataValidationError, MarketDataFacadeError) as exc:
            market_context_status = "invalid"
            market_context_reason = str(exc) or "Site market context document is invalid."
        else:
            try:
                doc_mapping = (
                    dict(raw_doc) if isinstance(raw_doc, Mapping) else raw_doc.to_dict()
                )
                snapshot = select_market_context(
                    doc_mapping,
                    site_id=candidate_site_id,
                    tenant_id=tenant_id,
                )
                detached = json.loads(json.dumps(dict(doc_mapping), allow_nan=False))
                market_context = detached
                market_context_status = "available"
                market_context_id = snapshot.context_id
                market_context_document_id = snapshot.document_id
                market_context_sha256 = snapshot.sha256
                market_context_document_sha256 = snapshot.document_sha256
                manifest_id = _resolve_manifest_id(detached, snapshot.context)
            except SiteEconomicsInputError as exc:
                if exc.field == "tenant_id":
                    raise ScoreDeliveryDenied("SITESCORE_MARKET_CONTEXT_TENANT_MISMATCH") from exc
                market_context_status = "invalid"
                market_context_reason = str(exc)
            except (AttributeError, TypeError, ValueError, OverflowError, RecursionError) as exc:
                market_context_status = "invalid"
                market_context_reason = f"Site market context serialization invalid: {exc}"

    # 2. Physical feasibility surveys (modules/market_survey)
    surveys: list[dict[str, Any]] = []
    survey_revisions: list[dict[str, Any]] = []
    survey_status = "unavailable"
    survey_reason: str | None = None

    survey_repo_fn = getattr(persistence, "survey_assignment_repository_for_tenant", None)
    survey_repo = survey_repo_fn(tenant_id) if callable(survey_repo_fn) else None
    if survey_repo is None:
        survey_status = "unavailable"
        survey_reason = "Survey assignment repository is not configured for tenant."
    else:
        bundle_engine = getattr(persistence, "engine", None)
        if bundle_engine is not None and (
            getattr(survey_repo, "engine", None) is not bundle_engine
            or getattr(survey_repo, "tenant_id", None) != tenant_id
        ):
            raise ScoreDeliveryDenied("SITESCORE_SURVEY_REPOSITORY_BINDING_DENIED")
        assignments = survey_repo.list_assignments(
            tenant_id=tenant_id,
            target_entity_id=candidate_site_id,
        )
        seen_survey_ids: set[str] = set()
        for assignment in sorted(assignments, key=lambda item: str(item.survey_id or "")):
            survey_id = assignment.survey_id
            if not survey_id or survey_id in seen_survey_ids:
                continue
            seen_survey_ids.add(survey_id)
            versioned = survey_repo.get_evidence_versioned(survey_id)
            if versioned is None:
                continue
            evidence, revision = versioned
            if (
                evidence.tenant_id != tenant_id
                or evidence.target_entity_id != candidate_site_id
            ):
                raise ScoreDeliveryDenied("SITESCORE_SURVEY_EVIDENCE_BINDING_DENIED")
            evidence_dict = json.loads(json.dumps(evidence.to_dict(), allow_nan=False))
            surveys.append(evidence_dict)
            survey_revisions.append(
                {
                    "survey_id": str(evidence.survey_id),
                    "revision": int(revision),
                    "survey_type": str(evidence.survey_type.value),
                    "review_status": str(evidence.review_status.value),
                    "is_retracted": bool(evidence.is_retracted),
                    "is_superseded": bool(evidence.is_superseded),
                    "updated_at": str(evidence.updated_at),
                }
            )
        if surveys:
            survey_status = "available"
            survey_reason = None
        else:
            survey_status = "missing"
            survey_reason = "No submitted field survey evidence found for candidate site."

    # 3. Target format and assumption version (modules/site_economics)
    registry_fn = getattr(persistence, "format_registry", None)
    registry = registry_fn() if callable(registry_fn) else DEFAULT_FORMAT_REGISTRY
    (
        format_code,
        resolved_format_version,
        assumption_version,
        format_spec_sha256,
        format_status,
        format_reason,
        format_missing_fields,
    ) = _resolve_format_state(registry, target_format_code, target_format_version)

    return SiteScoreDecisionContext(
        site_id=candidate_site_id,
        tenant_id=tenant_id,
        manifest_id=manifest_id,
        market_context=market_context,
        market_context_status=market_context_status,
        market_context_reason=market_context_reason,
        market_context_id=market_context_id,
        market_context_document_id=market_context_document_id,
        market_context_sha256=market_context_sha256,
        surveys=tuple(surveys),
        survey_revisions=tuple(survey_revisions),
        survey_status=survey_status,
        survey_reason=survey_reason,
        format_code=format_code,
        format_version=resolved_format_version,
        assumption_version=assumption_version,
        format_spec_sha256=format_spec_sha256,
        format_status=format_status,
        format_reason=format_reason,
        format_missing_fields=format_missing_fields,
        market_context_document_sha256=market_context_document_sha256,
        overrides=dict(overrides) if isinstance(overrides, Mapping) else None,
    )


def _deterministic_doc_id(prefix: str, feature: SiteScoreFeatureInput, origin: datetime) -> str:
    return str(
        uuid5(
            NAMESPACE_URL,
            f"odayplus:{prefix}:{feature.tenant_id}:{feature.candidate_site_id}:{origin.isoformat()}",
        )
    )


def _simulation_overrides(ctx: SiteScoreDecisionContext) -> SimulationOverrides:
    kwargs: dict[str, Any] = {
        "format_code": ctx.format_code,
        "format_version": ctx.format_version,
    }
    if isinstance(ctx.overrides, Mapping):
        for field_name in _OVERRIDE_FIELDS:
            if field_name in ctx.overrides and ctx.overrides[field_name] is not None:
                kwargs[field_name] = ctx.overrides[field_name]
    return SimulationOverrides(**kwargs)


def _derive_payback_interval(economics_doc: Any) -> tuple[Interval | None, float | None]:
    """Return base simple payback without fabricating P10/P90 quantiles.

    SiteEconomicsService emits deterministic sensitivity scenarios (optimistic,
    base, pessimistic), not probabilistic P10/P50/P90 quantiles, and scenarios
    may be right-censored beyond the horizon. Keep ``payback_period`` as
    ``None`` and expose only the uncensored finite base simple payback months.
    """
    simple = economics_doc.metrics.simple_payback
    if simple.is_censored or simple.payback_months is None:
        return None, None
    try:
        p50 = float(simple.payback_months)
    except (TypeError, ValueError, OverflowError):
        return None, None
    if not math.isfinite(p50):
        return None, None
    return None, p50


def _unavailable_economics_payload(
    ctx: SiteScoreDecisionContext,
    *,
    document_id: str,
    evaluated_at: str,
    reasons: list[str],
    missing_fields: list[str],
    error_code: str,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "source_market_context_id": ctx.market_context_id,
        "source_market_context_sha256": ctx.market_context_sha256,
    }
    if ctx.manifest_id:
        metadata["manifest_id"] = ctx.manifest_id
    return {
        "contract_id": ECONOMICS_CONTRACT_ID,
        "contract_version": ECONOMICS_CONTRACT_VERSION,
        "engine_version": ECONOMICS_ENGINE_VERSION,
        "document_id": document_id,
        "site_id": ctx.site_id,
        "tenant_id": ctx.tenant_id,
        "status": "unavailable",
        "format_code": ctx.format_code,
        "format_version": ctx.format_version,
        "assumption_version": ctx.assumption_version,
        "evaluated_at": evaluated_at,
        "source_market_context_id": ctx.market_context_id,
        "source_market_context_sha256": ctx.market_context_sha256,
        "decision": {
            "recommendation": "UNKNOWN",
            "reasons": list(reasons),
            "risk_flags": [error_code],
        },
        "missing_fields": sorted(set(missing_fields)),
        "error_code": error_code,
        "metadata": metadata,
    }


def _recommendation_from_v3(
    v3_doc: Any,
    feasibility_doc: Any,
    economics_doc: Any | None,
) -> SiteScoreRecommendation:
    decision = v3_doc.assessment.decision
    if decision == SiteScoreDecision.GO:
        return SiteScoreRecommendation.GO
    if decision == SiteScoreDecision.NO_GO:
        return SiteScoreRecommendation.REJECT
    if (
        feasibility_doc.decision.recommendation
        in {FeasibilityDecision.FEASIBLE, FeasibilityDecision.CONDITIONAL}
        and economics_doc is not None
        and economics_doc.decision.recommendation
        in {EconomicsDecision.GO, EconomicsDecision.CONDITIONAL_GO}
        and v3_doc.assessment.availability == ScoreAvailability.AVAILABLE
    ):
        return SiteScoreRecommendation.WAIT
    return SiteScoreRecommendation.INVESTIGATE


def _collect_missing_data_reasons(
    ctx: SiteScoreDecisionContext,
    feasibility_doc: Any,
    economics_payload: Mapping[str, Any],
    v3_doc: Any,
) -> tuple[dict[str, Any], ...]:
    items: list[dict[str, Any]] = []

    def add(domain: str, field_name: str, code: str, reason: str) -> None:
        items.append(
            {
                "domain": domain,
                "field": field_name,
                "code": code,
                "reason": reason,
            }
        )

    if ctx.market_context is None:
        add(
            "market_context",
            "emgi.site-market-context.v1",
            f"MARKET_CONTEXT_{ctx.market_context_status.upper()}",
            ctx.market_context_reason or f"Market context is {ctx.market_context_status}.",
        )
    elif not ctx.manifest_id:
        add(
            "market_context",
            "manifest_id",
            "MANIFEST_ID_MISSING",
            "Market context manifest_id is missing.",
        )

    if ctx.survey_status != "available":
        add(
            "feasibility",
            "physical_feasibility_survey",
            f"SURVEY_{ctx.survey_status.upper()}",
            ctx.survey_reason or f"Physical feasibility survey is {ctx.survey_status}.",
        )

    if feasibility_doc.decision.recommendation in {
        FeasibilityDecision.UNKNOWN_REQUIRES_SURVEY,
        FeasibilityDecision.CONDITIONAL,
    }:
        for reason in feasibility_doc.decision.reasons:
            add(
                "feasibility",
                "physical_feasibility",
                feasibility_doc.decision.recommendation.value,
                reason,
            )

    if economics_payload.get("status") != "available":
        error_code = str(economics_payload.get("error_code") or "ECONOMICS_UNAVAILABLE")
        econ_missing = list(economics_payload.get("missing_fields") or ())
        if econ_missing:
            for field_name in econ_missing:
                add(
                    "economics",
                    str(field_name),
                    error_code,
                    f"Economics input '{field_name}' is missing or incomplete.",
                )
        else:
            econ_reasons = (economics_payload.get("decision") or {}).get("reasons") or ()
            for reason in econ_reasons or (error_code,):
                add("economics", "site_economics", error_code, str(reason))

    if ctx.market_context is not None and v3_doc.assessment.availability == ScoreAvailability.UNAVAILABLE_MISSING_INPUT:
        selected_ctx: Mapping[str, Any] = {}
        try:
            selected_ctx = select_market_context(
                ctx.market_context,
                site_id=ctx.site_id,
                tenant_id=ctx.tenant_id or None,
            ).context
        except (SiteEconomicsInputError, TypeError, ValueError):
            selected_ctx = ctx.market_context if isinstance(ctx.market_context, Mapping) else {}
        for field_name in _V3_COMPONENT_FIELDS:
            _, valid = extract_component_score(selected_ctx, field_name)
            if not valid:
                add(
                    "sitescore_v3",
                    field_name,
                    "COMPONENT_SCORE_MISSING",
                    f"SiteScore v3 component score '{field_name}' is missing or invalid.",
                )

    for reason in v3_doc.assessment.reasons:
        if v3_doc.assessment.readiness != DecisionReadiness.READY or (
            v3_doc.assessment.availability != ScoreAvailability.AVAILABLE
        ):
            add("sitescore_v3", "assessment", v3_doc.assessment.decision.value, reason)

    deduped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for item in items:
        key = (item["domain"], item["field"], item["code"], item["reason"])
        deduped[key] = item
    return tuple(deduped[key] for key in sorted(deduped))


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
        feasibility_service: SiteFeasibilityService | None = None,
        economics_service: SiteEconomicsService | None = None,
        sitescore_v3_service: SiteScoreV3Service | None = None,
        format_registry: TargetFormatRegistry | None = None,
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
        self.format_registry = (
            format_registry if format_registry is not None else DEFAULT_FORMAT_REGISTRY
        )
        self.feasibility_service = feasibility_service or SiteFeasibilityService()
        self.economics_service = economics_service or SiteEconomicsService(
            registry=self.format_registry
        )
        self.sitescore_v3_service = sitescore_v3_service or SiteScoreV3Service()

    def score_candidates(
        self,
        features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
        *,
        prediction_origin_time: datetime | None = None,
        scored_at: datetime | None = None,
        decision_contexts: Mapping[str, SiteScoreDecisionContext] | None = None,
    ) -> list[SiteScoreReport]:
        return list(
            self.score_candidates_with_execution(
                features,
                prediction_origin_time=prediction_origin_time,
                scored_at=scored_at,
                decision_contexts=decision_contexts,
            ).reports
        )

    def score_candidates_with_execution(
        self,
        features: Iterable[SiteScoreFeatureInput | Mapping[str, Any]],
        *,
        prediction_origin_time: datetime | None = None,
        scored_at: datetime | None = None,
        decision_contexts: Mapping[str, SiteScoreDecisionContext] | None = None,
    ) -> SiteScoreExecution:
        execution = self.infer_candidates(
            features,
            prediction_origin_time=prediction_origin_time,
            scored_at=scored_at,
            decision_contexts=decision_contexts,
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
        decision_contexts: Mapping[str, SiteScoreDecisionContext] | None = None,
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

        if self.require_production_model or decision_contexts is not None:
            reports = [
                self._compose_decision_stack(
                    feature,
                    report,
                    decision_contexts.get(feature.candidate_site_id)
                    if decision_contexts is not None
                    else None,
                    origin=origin,
                )
                for feature, report in zip(feature_rows, reports, strict=True)
            ]

        return SiteScoreExecution(
            reports=tuple(reports),
            model_inference=inference,
            prediction_origin_time=origin,
        )

    def _default_decision_context(self, feature: SiteScoreFeatureInput) -> SiteScoreDecisionContext:
        (
            format_code,
            format_version,
            assumption_version,
            format_spec_sha256,
            format_status,
            format_reason,
            format_missing_fields,
        ) = _resolve_format_state(self.format_registry, feature.target_format_code)
        return SiteScoreDecisionContext(
            site_id=feature.candidate_site_id,
            tenant_id=feature.tenant_id,
            manifest_id="",
            market_context=None,
            market_context_status="missing",
            market_context_reason="Site market context was not supplied for this scoring request.",
            market_context_id=None,
            market_context_document_id=None,
            market_context_sha256=None,
            surveys=(),
            survey_revisions=(),
            survey_status="missing",
            survey_reason="Physical feasibility survey evidence was not supplied for this scoring request.",
            format_code=format_code,
            format_version=format_version,
            assumption_version=assumption_version,
            format_spec_sha256=format_spec_sha256,
            format_status=format_status,
            format_reason=format_reason,
            format_missing_fields=format_missing_fields,
        )

    def _compose_decision_stack(
        self,
        feature: SiteScoreFeatureInput,
        base_report: SiteScoreReport,
        decision_context: SiteScoreDecisionContext | None,
        *,
        origin: datetime,
    ) -> SiteScoreReport:
        ctx = (
            decision_context
            if decision_context is not None
            else self._default_decision_context(feature)
        )
        tenant_arg = ctx.tenant_id or feature.tenant_id or None
        evaluated_at = base_report.scored_at.isoformat()

        # 1. SiteFeasibilityService (always executed, fail-closed on missing context/survey)
        raw_feasibility = self.feasibility_service.evaluate_feasibility(
            feature.candidate_site_id,
            ctx.market_context or {},
            list(ctx.surveys),
            tenant_id=tenant_arg,
        )
        feasibility_doc = replace(
            raw_feasibility,
            document_id=_deterministic_doc_id("feasibility", feature, origin),
            evaluated_at=evaluated_at,
        )
        validate_site_feasibility_document(feasibility_doc)
        feasibility_payload = feasibility_doc.to_dict()

        # 2. SiteEconomicsService (executed when market context is present; never falls back to legacy _payback)
        econ_doc_id = _deterministic_doc_id("economics", feature, origin)
        economics_doc: Any | None = None
        if ctx.market_context is None:
            economics_payload = _unavailable_economics_payload(
                ctx,
                document_id=econ_doc_id,
                evaluated_at=evaluated_at,
                reasons=[
                    ctx.market_context_reason
                    or f"Market context is {ctx.market_context_status}."
                ],
                missing_fields=["emgi.site-market-context.v1", *ctx.format_missing_fields],
                error_code=f"MARKET_CONTEXT_{ctx.market_context_status.upper()}",
            )
            payback_period, payback_p50_months = None, None
            buildout_capex = base_report.buildout_capex
            monthly_rent = base_report.monthly_rent
        else:
            try:
                raw_economics = self.economics_service.evaluate_site_market_context(
                    ctx.market_context,
                    tenant_id=ctx.tenant_id or feature.tenant_id,
                    overrides=_simulation_overrides(ctx),
                    site_id=feature.candidate_site_id,
                )
                economics_doc = replace(
                    raw_economics,
                    document_id=econ_doc_id,
                    evaluated_at=evaluated_at,
                )
                validate_site_economics_document(economics_doc)
                economics_payload = {
                    **economics_doc.to_dict(),
                    "status": "available",
                    "assumption_version": ctx.assumption_version,
                }
                payback_period, payback_p50_months = _derive_payback_interval(economics_doc)
                buildout_capex = (
                    economics_doc.assumptions.total_equipment_capex
                    + economics_doc.assumptions.total_fitout_capex
                )
                monthly_rent = economics_doc.assumptions.monthly_base_rent
            except SiteEconomicsInputError as exc:
                economics_payload = _unavailable_economics_payload(
                    ctx,
                    document_id=econ_doc_id,
                    evaluated_at=evaluated_at,
                    reasons=[str(exc)],
                    missing_fields=[exc.field, *ctx.format_missing_fields],
                    error_code=exc.code,
                )
                payback_period, payback_p50_months = None, None
                buildout_capex = base_report.buildout_capex
                monthly_rent = base_report.monthly_rent
            except (ValueError, KeyError) as exc:
                error_code = (
                    "ODAY_G2_CONFIGURATION_REQUIRED"
                    if "ODAY_G2_CONFIGURATION_REQUIRED" in str(exc)
                    else "SITE_ECONOMICS_UNAVAILABLE"
                )
                missing_fields = list(ctx.format_missing_fields) or ["format_configuration"]
                economics_payload = _unavailable_economics_payload(
                    ctx,
                    document_id=econ_doc_id,
                    evaluated_at=evaluated_at,
                    reasons=[str(exc)],
                    missing_fields=missing_fields,
                    error_code=error_code,
                )
                payback_period, payback_p50_months = None, None
                buildout_capex = base_report.buildout_capex
                monthly_rent = base_report.monthly_rent

        # 3. SiteScoreV3Service (single production decision authority)
        raw_v3 = self.sitescore_v3_service.evaluate(
            site_id=feature.candidate_site_id,
            manifest_id=ctx.manifest_id,
            market_context=ctx.market_context or {},
            feasibility_doc=feasibility_doc,
            economics_doc=economics_doc if economics_doc is not None else economics_payload,
            tenant_id=tenant_arg,
        )
        v3_doc = replace(
            raw_v3,
            document_id=_deterministic_doc_id("sitescore-v3", feature, origin),
            evaluated_at=evaluated_at,
        )
        if ctx.manifest_id and not validate_sitescore_v3_document(v3_doc):
            raise ValueError("SITESCORE_V3_DOCUMENT_INVALID")
        v3_payload = v3_doc.to_dict()

        recommendation = _recommendation_from_v3(v3_doc, feasibility_doc, economics_doc)
        missing_data_reasons = _collect_missing_data_reasons(
            ctx, feasibility_doc, economics_payload, v3_doc
        )

        # Merge source snapshot IDs while keeping listing snapshot first and deduplicated.
        merged_snapshots: list[str] = list(base_report.source_snapshot_ids)
        for extra in (
            ctx.market_context_id,
            ctx.manifest_id or None,
            *(feasibility_doc.metadata.get("approved_survey_ids") or ()),
        ):
            if isinstance(extra, str) and extra.strip() and extra not in merged_snapshots:
                merged_snapshots.append(extra)

        # Reconcile warnings & factors with economics availability (preserve confidence/brand-transfer).
        warnings = [w for w in base_report.warnings if w != "financial_inputs_unavailable"]
        if economics_doc is None:
            warnings.append("financial_inputs_unavailable")
        if feasibility_doc.decision.recommendation != FeasibilityDecision.FEASIBLE:
            warnings.append(f"feasibility_{feasibility_doc.decision.recommendation.value.lower()}")
        if v3_doc.assessment.decision != SiteScoreDecision.GO:
            warnings.append(f"sitescore_v3_{v3_doc.assessment.decision.value.lower()}")
        warnings = list(dict.fromkeys(warnings))

        positives = [p for p in base_report.key_positive_factors if p != "payback_within_target"]
        if feasibility_doc.decision.recommendation == FeasibilityDecision.FEASIBLE:
            positives.append("physical_feasibility_passed")
        if economics_doc is not None and economics_doc.decision.recommendation == EconomicsDecision.GO:
            positives.append("site_economics_go")
        positives = list(dict.fromkeys(positives))

        negatives = [
            n
            for n in base_report.key_negative_factors
            if n not in {"financial_inputs_unavailable", "payback_too_long"}
        ]
        if economics_doc is None:
            negatives.append("financial_inputs_unavailable")
        for reason in v3_doc.assessment.reasons:
            if reason not in negatives:
                negatives.append(reason)
        negatives = list(dict.fromkeys(negatives))

        decision_provenance = {
            "tenant_id": ctx.tenant_id or feature.tenant_id,
            "manifest_id": ctx.manifest_id or None,
            "market_context_status": ctx.market_context_status,
            "market_context_id": ctx.market_context_id,
            "market_context_document_id": ctx.market_context_document_id,
            "market_context_sha256": ctx.market_context_sha256,
            "survey_status": ctx.survey_status,
            "approved_survey_ids": list(feasibility_doc.metadata.get("approved_survey_ids") or ()),
            "survey_revisions": [dict(row) for row in ctx.survey_revisions],
            "format_code": ctx.format_code,
            "format_version": ctx.format_version,
            "assumption_version": ctx.assumption_version,
            "format_spec_sha256": ctx.format_spec_sha256,
            "feasibility_policy_version": feasibility_doc.metadata.get("policy_version"),
            "economics_engine_version": economics_payload.get("engine_version"),
            "sitescore_v3_contract_version": v3_doc.contract_version,
            "model_version": base_report.model_version,
            "feature_version": base_report.feature_version,
        }

        return replace(
            base_report,
            recommendation=recommendation,
            payback_period=payback_period,
            payback_p50_months=payback_p50_months,
            buildout_capex=buildout_capex,
            monthly_rent=monthly_rent,
            source_snapshot_ids=tuple(merged_snapshots),
            key_positive_factors=tuple(positives),
            key_negative_factors=tuple(negatives),
            warnings=tuple(warnings),
            feasibility_assessment=feasibility_payload,
            economics_assessment=economics_payload,
            sitescore_v3_assessment=v3_payload,
            decision_provenance=decision_provenance,
            missing_data_reasons=missing_data_reasons,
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
    decision_contexts: Mapping[str, SiteScoreDecisionContext] | None = None,
    format_registry: TargetFormatRegistry | None = None,
) -> list[SiteScoreReport]:
    return SiteScoreReportService(
        repository=repository,
        model_runtime=model_runtime,
        require_production_model=require_production_model,
        runtime_mode=runtime_mode,
        brand_transfer_resolver=brand_transfer_resolver,
        format_registry=format_registry,
    ).score_candidates(
        features,
        prediction_origin_time=prediction_origin_time,
        scored_at=scored_at,
        decision_contexts=decision_contexts,
    )


__all__ = [
    "SiteScoreDecisionContext",
    "SiteScoreExecution",
    "SiteScoreReportService",
    "resolve_decision_context",
    "run_sitescore_reports",
]
