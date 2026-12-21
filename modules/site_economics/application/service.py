"""Application service for site economics simulation and decision document generation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from modules.site_economics.application.context_inputs import (
    INPUT_POLICY_VERSION,
    SiteEconomicsInputError,
    compute_assumptions_sha256,
    content_sha256,
    context_number,
    numeric_input,
    select_market_context,
)
from modules.site_economics.domain.contracts import (
    ENGINE_VERSION,
    ScenarioSummary,
    SimulationAssumptionsSnapshot,
    SiteEconomicsDocument,
)
from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    TargetFormatRegistry,
    TargetFormatSpec,
    require_oday_g2_configuration,
)
from modules.site_economics.domain.models import (
    FinancialMetricsSummary,
    SiteOperatingParameters,
)
from modules.site_economics.domain.simulator import (
    SimulationInput,
    SimulationResult,
    SiteEconomicsSimulator,
)

try:
    from packages.oday_data_product_contracts_client.models.site_market_context import (
        SiteMarketContext,
        SiteMarketContextDocument,
    )
except ImportError:
    SiteMarketContext = Any  # type: ignore[misc,assignment]
    SiteMarketContextDocument = Any  # type: ignore[misc,assignment]


_SUPPORTED_CURRENCIES = frozenset({"TWD"})


def _normalize_as_of(value: str | datetime, field: str) -> str:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip() and value == value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SiteEconomicsInputError("SITE_ECONOMICS_AS_OF_INVALID", field) from exc
    else:
        raise SiteEconomicsInputError("SITE_ECONOMICS_AS_OF_INVALID", field)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SiteEconomicsInputError("SITE_ECONOMICS_AS_OF_INVALID", field)
    return parsed.astimezone(UTC).isoformat()


def _strict_optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or not value or value != value.strip():
        raise SiteEconomicsInputError("SITE_ECONOMICS_IDENTITY_INVALID", field)
    return value


def _resolve_financial_basis(
    *,
    evaluated_at: str,
    horizon_months: int,
    lease_term_months: int,
    annual_discount_rate: float,
    format_spec: TargetFormatSpec,
    assumptions: SimulationAssumptionsSnapshot,
    target_format_sha256: str,
    operating_parameters_snapshot: Mapping[str, Any],
    as_of: str | datetime | None = None,
    currency: str | None = None,
    source_version: str | None = None,
    assumption_version: str | None = None,
    context_data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    explicit_as_of = _normalize_as_of(as_of, "as_of") if as_of is not None else None
    ctx_as_of_raw = context_data.get("as_of") if context_data is not None else None
    ctx_as_of = _normalize_as_of(ctx_as_of_raw, "market_context.as_of") if ctx_as_of_raw is not None else None
    if explicit_as_of is not None and ctx_as_of is not None and explicit_as_of != ctx_as_of:
        raise SiteEconomicsInputError("SITE_ECONOMICS_AS_OF_MISMATCH", "as_of")
    resolved_as_of = explicit_as_of or ctx_as_of or _normalize_as_of(evaluated_at, "evaluated_at")

    if currency is not None:
        explicit_currency = _strict_optional_text(currency, "currency")
        if explicit_currency not in _SUPPORTED_CURRENCIES:
            raise SiteEconomicsInputError("SITE_ECONOMICS_CURRENCY_UNSUPPORTED", "currency")
        resolved_currency = explicit_currency
    else:
        resolved_currency = "TWD"

    if context_data is not None and context_data.get("currency") is not None:
        ctx_currency = _strict_optional_text(context_data.get("currency"), "market_context.currency")
        if ctx_currency != resolved_currency:
            raise SiteEconomicsInputError("SITE_ECONOMICS_CURRENCY_MISMATCH", "currency")

    ctx_period_grain = (
        _strict_optional_text(context_data.get("period_grain"), "market_context.period_grain")
        if context_data is not None
        else None
    )
    period_grain = ctx_period_grain if ctx_period_grain is not None else "month"
    period_key = (
        _strict_optional_text(context_data.get("period_key"), "market_context.period_key")
        if context_data is not None
        else None
    )

    ctx_ds = (
        _strict_optional_text(context_data.get("dataset_version"), "market_context.dataset_version")
        if context_data is not None
        else None
    )
    ctx_sv = (
        _strict_optional_text(context_data.get("source_version"), "market_context.source_version")
        if context_data is not None
        else None
    )
    ctx_pv = (
        _strict_optional_text(context_data.get("product_version"), "market_context.product_version")
        if context_data is not None
        else None
    )
    if ctx_ds is not None and ctx_sv is not None and ctx_ds != ctx_sv:
        raise SiteEconomicsInputError("SITE_ECONOMICS_SOURCE_VERSION_MISMATCH", "source_version")
    ctx_version = ctx_ds if ctx_ds is not None else (ctx_sv if ctx_sv is not None else ctx_pv)
    explicit_sv = _strict_optional_text(source_version, "source_version")
    if explicit_sv is not None and ctx_version is not None and explicit_sv != ctx_version:
        raise SiteEconomicsInputError("SITE_ECONOMICS_SOURCE_VERSION_MISMATCH", "source_version")
    resolved_source_version = explicit_sv if explicit_sv is not None else ctx_version

    assumptions_sha256 = compute_assumptions_sha256(
        assumptions=assumptions.to_dict(),
        target_format_sha256=target_format_sha256,
        operating_parameters_snapshot=operating_parameters_snapshot,
        horizon_months=int(horizon_months),
        annual_discount_rate=float(annual_discount_rate),
        currency=resolved_currency,
    )
    explicit_av = _strict_optional_text(assumption_version, "assumption_version")
    resolved_assumption_version = (
        explicit_av
        if explicit_av is not None
        else f"{format_spec.format_code}:{format_spec.format_version}:{assumptions_sha256[:12]}"
    )

    return {
        "as_of": resolved_as_of,
        "currency": resolved_currency,
        "period_unit": "month",
        "period_grain": period_grain,
        "period_key": period_key,
        "horizon_months": int(horizon_months),
        "lease_term_months": int(lease_term_months),
        "assumption_version": resolved_assumption_version,
        "assumptions_sha256": assumptions_sha256,
        "source_version": resolved_source_version,
        "valuation_perspective": "greenfield_cashflow_dcf_tax_shield",
        "depreciation_semantics": "straight_line_tax_shield_over_useful_life",
    }


def _format_metadata(
    spec: TargetFormatSpec, operating_params: SiteOperatingParameters
) -> dict[str, Any]:
    snapshot = spec.to_dict()
    metadata = {"target_format_snapshot": snapshot,
        "operating_parameters_snapshot": operating_params.to_dict(),
        "target_format_sha256": content_sha256(snapshot),
        "format_configuration_policy": "oday-g2-six-combo-v1" if spec.format_code.upper() == "ODAY_G2" else "explicit-generic-format-v1",
        "production_admission": "not_established_by_simulation"}
    if spec.capital_assets:
        metadata["capital_assets_cost_policy"] = "explicit-nonlaundry-capital-v1"
        metadata["ancillary_sales_admission"] = "not_established_by_capital_costs"
    return metadata


@dataclass(frozen=True, slots=True)
class SimulationOverrides:
    """Explicit simulation assumptions applied on top of observed inputs and model policy."""

    format_code: str | None = None
    format_version: str | None = None
    monthly_rent: float | None = None
    area_ping: float | None = None
    lease_term_months: int | None = None
    annual_discount_rate: float | None = None
    debt_ratio: float | None = None
    annual_interest_rate: float | None = None
    demand_multiplier: float | None = None
    competitor_discount: float | None = None
    cannibalization_discount: float | None = None
    custom_equipment_capex: float | None = None
    custom_fitout_capex: float | None = None
    insurance_annual_cost: float | None = None


class SiteEconomicsService:
    """High-level service coordinating format resolution, context intake, and simulation."""

    def __init__(
        self,
        registry: TargetFormatRegistry | None = None,
        simulator: SiteEconomicsSimulator | None = None,
    ) -> None:
        self.registry = registry or DEFAULT_FORMAT_REGISTRY
        self.simulator = simulator or SiteEconomicsSimulator()

    def evaluate_site(
        self,
        site_id: str,
        area_ping: float,
        monthly_rent: float,
        tenant_id: str = "",
        format_code: str | None = None,
        format_version: str | None = None,
        overrides: SimulationOverrides | None = None,
        horizon_months: int = 60,
        annual_discount_rate: float = 0.08,
        *,
        as_of: str | datetime | None = None,
        currency: str | None = None,
        source_version: str | None = None,
        assumption_version: str | None = None,
    ) -> SiteEconomicsDocument:
        """Evaluate site economics from direct physical / financial parameters."""
        eff_area = (
            overrides.area_ping if overrides and overrides.area_ping is not None else area_ping
        )
        eff_rent = (
            overrides.monthly_rent
            if overrides and overrides.monthly_rent is not None
            else monthly_rent
        )
        eff_format_code = (
            overrides.format_code
            if overrides and overrides.format_code is not None
            else (format_code or "ODAY_G2")
        )
        eff_format_version = (
            overrides.format_version
            if overrides and overrides.format_version is not None
            else format_version
        )

        format_spec = self.registry.get(eff_format_code, eff_format_version)
        require_oday_g2_configuration(format_spec)

        operating_overrides = {}
        origins = {}
        if overrides and overrides.insurance_annual_cost is not None:
            operating_overrides["insurance_annual_cost"] = numeric_input(
                overrides.insurance_annual_cost, "overrides.insurance_annual_cost"
            )
            origins["insurance_annual_cost"] = "explicit_simulation_assumption"

        operating_params = SiteOperatingParameters(
            monthly_base_rent=eff_rent,
            area_ping=eff_area,
            lease_term_months=(
                overrides.lease_term_months
                if overrides and overrides.lease_term_months is not None
                else 60
            ),
            **operating_overrides,
        )

        sim_input = SimulationInput(
            format_spec=format_spec,
            operating_params=operating_params,
            horizon_months=horizon_months,
            annual_discount_rate=(
                overrides.annual_discount_rate
                if overrides and overrides.annual_discount_rate is not None
                else annual_discount_rate
            ),
            demand_multiplier=(
                overrides.demand_multiplier
                if overrides and overrides.demand_multiplier is not None
                else 1.0
            ),
            competitor_discount=(
                overrides.competitor_discount
                if overrides and overrides.competitor_discount is not None
                else 0.0
            ),
            cannibalization_discount=(
                overrides.cannibalization_discount
                if overrides and overrides.cannibalization_discount is not None
                else 0.0
            ),
            custom_equipment_capex=overrides.custom_equipment_capex if overrides else None,
            custom_fitout_capex=overrides.custom_fitout_capex if overrides else None,
            custom_debt_ratio=overrides.debt_ratio if overrides else None,
            custom_interest_rate=overrides.annual_interest_rate if overrides else None,
            custom_rent_amount=eff_rent,
        )

        base_res = self.simulator.simulate(sim_input)
        scenarios = self._generate_scenarios(sim_input, base_res=base_res)

        assumptions = self._build_assumptions_snapshot(sim_input, base_res.metrics)
        evaluated_at = datetime.now(UTC).isoformat()
        fmt_meta = _format_metadata(format_spec, operating_params)
        financial_basis = _resolve_financial_basis(
            evaluated_at=evaluated_at,
            horizon_months=horizon_months,
            lease_term_months=operating_params.lease_term_months,
            annual_discount_rate=sim_input.annual_discount_rate,
            format_spec=format_spec,
            assumptions=assumptions,
            target_format_sha256=fmt_meta["target_format_sha256"],
            operating_parameters_snapshot=fmt_meta["operating_parameters_snapshot"],
            as_of=as_of,
            currency=currency,
            source_version=source_version,
            assumption_version=assumption_version,
        )

        return SiteEconomicsDocument(
            document_id=f"econ-doc-{site_id}-{uuid4().hex[:8]}",
            site_id=site_id,
            tenant_id=tenant_id,
            format_code=format_spec.format_code,
            format_version=format_spec.format_version,
            evaluated_at=evaluated_at,
            horizon_months=horizon_months,
            annual_discount_rate=sim_input.annual_discount_rate,
            metrics=base_res.metrics,
            decision=base_res.decision,
            assumptions=assumptions,
            monthly_schedule=base_res.monthly_schedule,
            scenarios=scenarios,
            engine_version=ENGINE_VERSION,
            metadata={
                **fmt_meta,
                "financial_basis": financial_basis,
                **({"input_origins": origins} if origins else {}),
            },
        )

    def evaluate_site_market_context(
        self,
        market_context: SiteMarketContext | SiteMarketContextDocument | Mapping[str, Any],
        tenant_id: str = "",
        overrides: SimulationOverrides | None = None,
        horizon_months: int = 60,
        annual_discount_rate: float = 0.08,
        *,
        site_id: str | None = None,
        as_of: str | datetime | None = None,
        currency: str | None = None,
        source_version: str | None = None,
        assumption_version: str | None = None,
    ) -> SiteEconomicsDocument:
        """Evaluate site economics using released emgi.site-market-context.v1 contract model."""
        snapshot = select_market_context(market_context, site_id=site_id, tenant_id=tenant_id)
        ctx_data, site_id, ctx_id = snapshot.context, snapshot.site_id, snapshot.context_id
        numeric_input(horizon_months, "horizon_months", exclusive=True, integer=True)
        numeric_input(annual_discount_rate, "annual_discount_rate")
        origins: dict[str, str] = {}

        def explicit(name, **bounds):
            value = getattr(overrides, name, None)
            if value is None:
                return None
            numeric_input(value, "overrides." + name, **bounds)
            origins[name] = "explicit_simulation_assumption"
            return value

        eff_area = explicit("area_ping", exclusive=True)
        if eff_area is None:
            eff_area = context_number(ctx_data, "listing", "average_area_ping", exclusive=True)
            origins["area_ping"] = "listing.average_area_ping"
        eff_rent = explicit("monthly_rent")
        if eff_rent is None:
            listing = ctx_data.get("listing", {})
            domain, field = ("listing", "median_asking_rent_per_ping") if (
                isinstance(listing, dict) and listing.get("median_asking_rent_per_ping") is not None
            ) else ("rent", "median_rent_per_ping")
            rent_per_ping = context_number(ctx_data, domain, field)
            eff_rent = numeric_input(eff_area * rent_per_ping, "monthly_rent")
            origins["monthly_rent"] = domain + "." + field + " * area_ping"

        derived_demand_mult = None
        demand_multiplier = explicit("demand_multiplier")
        if demand_multiplier is None:
            total_pop = context_number(ctx_data, "demand", "total_population")
            density = context_number(ctx_data, "demand", "density_per_sq_km")
            # Existing reviewed model normalizers, never substitutes for facts.
            pop_factor = max(0.5, min(1.8, (total_pop / 15_000.0) ** 0.5))
            dense_factor = max(0.7, min(1.5, (density / 8_000.0) ** 0.3))
            derived_demand_mult = round(pop_factor * dense_factor, 3)
            demand_multiplier = derived_demand_mult
            origins["demand_multiplier"] = "demand.total_population + demand.density_per_sq_km"

        derived_comp_discount = None
        competitor_discount = explicit("competitor_discount", maximum=1)
        if competitor_discount is None:
            active_comps = context_number(ctx_data, "competitor", "active_competitors", integer=True)
            comp_density = context_number(ctx_data, "competitor", "competitor_density_per_sq_km")
            derived_comp_discount = round(min(0.35, active_comps * 0.04 + comp_density * 0.02), 3)
            competitor_discount = derived_comp_discount
            origins["competitor_discount"] = "competitor.active_competitors + competitor.competitor_density_per_sq_km"

        # Explicit assumptions may replace missing observations, but their
        # origin remains visible; this method grants no production admission.
        for name in ("custom_equipment_capex", "custom_fitout_capex", "annual_interest_rate", "annual_discount_rate"):
            explicit(name)
        explicit("debt_ratio", maximum=1)
        explicit("cannibalization_discount", maximum=1)
        explicit("lease_term_months", exclusive=True, integer=True)
        insurance_annual_cost = explicit("insurance_annual_cost")
        operating_overrides = (
            {"insurance_annual_cost": insurance_annual_cost}
            if insurance_annual_cost is not None else {}
        )

        eff_format_code = (
            overrides.format_code
            if overrides and overrides.format_code is not None
            else "ODAY_G2"
        )
        eff_format_version = (
            overrides.format_version if overrides and overrides.format_version is not None else None
        )

        format_spec = self.registry.get(eff_format_code, eff_format_version)
        require_oday_g2_configuration(format_spec)

        operating_params = SiteOperatingParameters(
            monthly_base_rent=eff_rent,
            area_ping=eff_area,
            lease_term_months=(
                overrides.lease_term_months
                if overrides and overrides.lease_term_months is not None
                else 60
            ),
            **operating_overrides,
        )

        sim_input = SimulationInput(
            format_spec=format_spec,
            operating_params=operating_params,
            horizon_months=horizon_months,
            annual_discount_rate=(
                overrides.annual_discount_rate
                if overrides and overrides.annual_discount_rate is not None
                else annual_discount_rate
            ),
            demand_multiplier=demand_multiplier,
            competitor_discount=competitor_discount,
            cannibalization_discount=(
                overrides.cannibalization_discount
                if overrides and overrides.cannibalization_discount is not None
                else 0.0
            ),
            custom_equipment_capex=overrides.custom_equipment_capex if overrides else None,
            custom_fitout_capex=overrides.custom_fitout_capex if overrides else None,
            custom_debt_ratio=overrides.debt_ratio if overrides else None,
            custom_interest_rate=overrides.annual_interest_rate if overrides else None,
            custom_rent_amount=eff_rent,
        )

        base_res = self.simulator.simulate(sim_input)
        scenarios = self._generate_scenarios(sim_input, base_res=base_res)

        assumptions = self._build_assumptions_snapshot(sim_input, base_res.metrics)
        evaluated_at = datetime.now(UTC).isoformat()
        fmt_meta = _format_metadata(format_spec, operating_params)
        financial_basis = _resolve_financial_basis(
            evaluated_at=evaluated_at,
            horizon_months=horizon_months,
            lease_term_months=operating_params.lease_term_months,
            annual_discount_rate=sim_input.annual_discount_rate,
            format_spec=format_spec,
            assumptions=assumptions,
            target_format_sha256=fmt_meta["target_format_sha256"],
            operating_parameters_snapshot=fmt_meta["operating_parameters_snapshot"],
            as_of=as_of,
            currency=currency,
            source_version=source_version,
            assumption_version=assumption_version,
            context_data=ctx_data,
        )

        return SiteEconomicsDocument(
            document_id=f"econ-doc-{site_id}-{uuid4().hex[:8]}",
            site_id=site_id,
            tenant_id=tenant_id,
            format_code=format_spec.format_code,
            format_version=format_spec.format_version,
            evaluated_at=evaluated_at,
            horizon_months=horizon_months,
            annual_discount_rate=sim_input.annual_discount_rate,
            source_market_context_id=ctx_id,
            source_market_context_sha256=snapshot.sha256,
            metrics=base_res.metrics,
            decision=base_res.decision,
            assumptions=assumptions,
            monthly_schedule=base_res.monthly_schedule,
            scenarios=scenarios,
            engine_version=ENGINE_VERSION,
            metadata={
                **fmt_meta,
                "financial_basis": financial_basis,
                "input_policy_version": INPUT_POLICY_VERSION,
                "input_origins": origins,
                "source_market_context_document_id": snapshot.document_id,
                "source_market_context_document_sha256": snapshot.document_sha256,
                "context_tenant_declared": snapshot.tenant_declared,
                "derived_demand_mult": derived_demand_mult,
                "derived_comp_discount": derived_comp_discount,
            },
        )

    def _generate_scenarios(
        self, base_input: SimulationInput, base_res: SimulationResult | None = None
    ) -> dict[str, ScenarioSummary]:
        scenarios: dict[str, ScenarioSummary] = {}

        base_rent = (
            base_input.custom_rent_amount
            if base_input.custom_rent_amount is not None
            else base_input.operating_params.monthly_base_rent
        )

        # 1. Base Case
        if base_res is None:
            base_res = self.simulator.simulate(base_input)

        scenarios["base"] = ScenarioSummary(
            scenario_name="Base Case",
            description="Standard baseline projection using current market context.",
            demand_multiplier=base_input.demand_multiplier,
            competitor_discount=base_input.competitor_discount,
            monthly_rent=base_rent,
            levered_npv=base_res.metrics.levered_npv,
            unlevered_npv=base_res.metrics.unlevered_npv,
            levered_irr=base_res.metrics.levered_irr,
            simple_payback_months=base_res.metrics.simple_payback.payback_months,
            is_payback_censored=base_res.metrics.simple_payback.is_censored,
            average_monthly_ebitda=base_res.metrics.average_monthly_ebitda,
            recommendation=base_res.decision.recommendation.value,
        )

        # 2. Optimistic Case (+15% demand, -10% rent)
        opt_rent = base_rent * 0.90
        opt_input = SimulationInput(
            format_spec=base_input.format_spec,
            operating_params=base_input.operating_params,
            horizon_months=base_input.horizon_months,
            annual_discount_rate=base_input.annual_discount_rate,
            demand_multiplier=base_input.demand_multiplier * 1.15,
            competitor_discount=max(0.0, base_input.competitor_discount * 0.7),
            cannibalization_discount=base_input.cannibalization_discount,
            custom_equipment_capex=base_input.custom_equipment_capex,
            custom_fitout_capex=base_input.custom_fitout_capex,
            custom_rent_amount=opt_rent,
            custom_debt_ratio=base_input.custom_debt_ratio,
            custom_interest_rate=base_input.custom_interest_rate,
        )
        opt_res = self.simulator.simulate(opt_input)
        scenarios["optimistic"] = ScenarioSummary(
            scenario_name="Optimistic Growth",
            description="Favorable location with +15% demand uplift and successful rent negotiation (-10%).",
            demand_multiplier=opt_input.demand_multiplier,
            competitor_discount=opt_input.competitor_discount,
            monthly_rent=opt_rent,
            levered_npv=opt_res.metrics.levered_npv,
            unlevered_npv=opt_res.metrics.unlevered_npv,
            levered_irr=opt_res.metrics.levered_irr,
            simple_payback_months=opt_res.metrics.simple_payback.payback_months,
            is_payback_censored=opt_res.metrics.simple_payback.is_censored,
            average_monthly_ebitda=opt_res.metrics.average_monthly_ebitda,
            recommendation=opt_res.decision.recommendation.value,
        )

        # 3. Pessimistic Case (-20% demand, +15% competitor impact)
        pess_input = SimulationInput(
            format_spec=base_input.format_spec,
            operating_params=base_input.operating_params,
            horizon_months=base_input.horizon_months,
            annual_discount_rate=base_input.annual_discount_rate,
            demand_multiplier=base_input.demand_multiplier * 0.80,
            competitor_discount=min(0.50, base_input.competitor_discount + 0.15),
            cannibalization_discount=base_input.cannibalization_discount,
            custom_equipment_capex=base_input.custom_equipment_capex,
            custom_fitout_capex=base_input.custom_fitout_capex,
            custom_rent_amount=base_rent,
            custom_debt_ratio=base_input.custom_debt_ratio,
            custom_interest_rate=base_input.custom_interest_rate,
        )
        pess_res = self.simulator.simulate(pess_input)
        scenarios["pessimistic"] = ScenarioSummary(
            scenario_name="Pessimistic Headwinds",
            description="Adverse local conditions with -20% demand volume and aggressive competitor opening.",
            demand_multiplier=pess_input.demand_multiplier,
            competitor_discount=pess_input.competitor_discount,
            monthly_rent=base_rent,
            levered_npv=pess_res.metrics.levered_npv,
            unlevered_npv=pess_res.metrics.unlevered_npv,
            levered_irr=pess_res.metrics.levered_irr,
            simple_payback_months=pess_res.metrics.simple_payback.payback_months,
            is_payback_censored=pess_res.metrics.simple_payback.is_censored,
            average_monthly_ebitda=pess_res.metrics.average_monthly_ebitda,
            recommendation=pess_res.decision.recommendation.value,
        )

        # 4. Stress Test (-30% demand, +15% rent, +1.5% interest rate)
        stress_rent = base_rent * 1.15
        stress_interest_rate = (
            base_input.custom_interest_rate
            if base_input.custom_interest_rate is not None
            else base_input.format_spec.financing_spec.annual_interest_rate
        ) + 0.015
        stress_input = SimulationInput(
            format_spec=base_input.format_spec,
            operating_params=base_input.operating_params,
            horizon_months=base_input.horizon_months,
            annual_discount_rate=base_input.annual_discount_rate,
            demand_multiplier=base_input.demand_multiplier * 0.70,
            competitor_discount=min(0.60, base_input.competitor_discount + 0.20),
            cannibalization_discount=base_input.cannibalization_discount,
            custom_equipment_capex=base_input.custom_equipment_capex,
            custom_fitout_capex=base_input.custom_fitout_capex,
            custom_rent_amount=stress_rent,
            custom_debt_ratio=base_input.custom_debt_ratio,
            custom_interest_rate=stress_interest_rate,
        )
        stress_res = self.simulator.simulate(stress_input)
        scenarios["stress_test"] = ScenarioSummary(
            scenario_name="Macro Stress Test",
            description="Severe stagflation: -30% demand, +15% rent increase, and +150bps rate shock.",
            demand_multiplier=stress_input.demand_multiplier,
            competitor_discount=stress_input.competitor_discount,
            monthly_rent=stress_rent,
            levered_npv=stress_res.metrics.levered_npv,
            unlevered_npv=stress_res.metrics.unlevered_npv,
            levered_irr=stress_res.metrics.levered_irr,
            simple_payback_months=stress_res.metrics.simple_payback.payback_months,
            is_payback_censored=stress_res.metrics.simple_payback.is_censored,
            average_monthly_ebitda=stress_res.metrics.average_monthly_ebitda,
            recommendation=stress_res.decision.recommendation.value,
        )

        return scenarios

    def _build_assumptions_snapshot(
        self, sim_input: SimulationInput, metrics: FinancialMetricsSummary
    ) -> SimulationAssumptionsSnapshot:
        format_spec = sim_input.format_spec
        params = sim_input.operating_params
        return SimulationAssumptionsSnapshot(
            format_code=format_spec.format_code,
            format_version=format_spec.format_version,
            monthly_base_rent=(
                sim_input.custom_rent_amount
                if sim_input.custom_rent_amount is not None
                else params.monthly_base_rent
            ),
            area_ping=params.area_ping,
            total_equipment_capex=(
                sim_input.custom_equipment_capex
                if sim_input.custom_equipment_capex is not None
                else format_spec.total_equipment_capex
            ),
            total_fitout_capex=(
                sim_input.custom_fitout_capex
                if sim_input.custom_fitout_capex is not None
                else format_spec.fitout_spec.compute_total_fitout(params.area_ping)
            ),
            total_initial_cash_outlay=metrics.total_initial_cash_outlay,
            debt_ratio=(
                sim_input.custom_debt_ratio
                if sim_input.custom_debt_ratio is not None
                else format_spec.financing_spec.debt_ratio
            ),
            annual_interest_rate=(
                sim_input.custom_interest_rate
                if sim_input.custom_interest_rate is not None
                else format_spec.financing_spec.annual_interest_rate
            ),
            loan_term_months=format_spec.financing_spec.loan_term_months,
            corporate_tax_rate=format_spec.tax_spec.corporate_tax_rate,
            equipment_salvage_ratio=format_spec.residual_spec.equipment_salvage_ratio,
            demand_multiplier=sim_input.demand_multiplier,
            competitor_discount=sim_input.competitor_discount,
            cannibalization_discount=sim_input.cannibalization_discount,
            lease_term_months=params.lease_term_months,
            lease_deposit_months=params.lease_deposit_months,
            rent_free_months=params.rent_free_months,
        )
