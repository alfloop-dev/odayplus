"""Financial simulation engine for ODayPlus site economics.

Performs deterministic, monthly cash flow projections, debt amortization,
tax schedules, discounted cash flow (DCF), NPV, IRR, and censored payback analysis.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from modules.site_economics.domain.format_conversion import (
    FormatConversionEvent,
    validate_conversion_ramp_curve,
)
from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    TargetFormatSpec,
    require_oday_g2_configuration,
)
from modules.site_economics.domain.models import (
    CensoringType,
    DecisionAssessment,
    EconomicsDecision,
    FinancialMetricsSummary,
    MonthlyCashFlowItem,
    PaybackOutcome,
    RampCurveSpec,
    SiteOperatingParameters,
)


@dataclass(frozen=True, slots=True)
class SimulationInput:
    """Complete inputs required for running site economics simulation."""

    format_spec: TargetFormatSpec
    operating_params: SiteOperatingParameters
    horizon_months: int = 60
    annual_discount_rate: float = 0.08
    demand_multiplier: float = 1.0
    competitor_discount: float = 0.0
    cannibalization_discount: float = 0.0
    # Complete equipment total, including explicitly priced ancillary assets.
    custom_equipment_capex: float | None = None
    custom_fitout_capex: float | None = None
    custom_debt_ratio: float | None = None
    custom_interest_rate: float | None = None
    custom_rent_amount: float | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SimulationInput:
        format_spec = (
            TargetFormatSpec.from_dict(data["format_spec"])
            if isinstance(data.get("format_spec"), Mapping)
            else DEFAULT_FORMAT_REGISTRY.get(str(data.get("format_code", "ODAY_G2")))
        )
        return cls(
            format_spec=format_spec,
            operating_params=SiteOperatingParameters.from_dict(data["operating_params"]),
            horizon_months=int(data.get("horizon_months", 60)),
            annual_discount_rate=float(data.get("annual_discount_rate", 0.08)),
            demand_multiplier=float(data.get("demand_multiplier", 1.0)),
            competitor_discount=float(data.get("competitor_discount", 0.0)),
            cannibalization_discount=float(data.get("cannibalization_discount", 0.0)),
            custom_equipment_capex=(
                float(data["custom_equipment_capex"])
                if data.get("custom_equipment_capex") is not None
                else None
            ),
            custom_fitout_capex=(
                float(data["custom_fitout_capex"])
                if data.get("custom_fitout_capex") is not None
                else None
            ),
            custom_debt_ratio=(
                float(data["custom_debt_ratio"])
                if data.get("custom_debt_ratio") is not None
                else None
            ),
            custom_interest_rate=(
                float(data["custom_interest_rate"])
                if data.get("custom_interest_rate") is not None
                else None
            ),
            custom_rent_amount=(
                float(data["custom_rent_amount"])
                if data.get("custom_rent_amount") is not None
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class SimulationResult:
    """Output of site economics simulation."""

    metrics: FinancialMetricsSummary
    decision: DecisionAssessment
    monthly_schedule: tuple[MonthlyCashFlowItem, ...]
    unlevered_cash_flows: tuple[float, ...]
    levered_cash_flows: tuple[float, ...]
    simulation_input: SimulationInput


@dataclass(frozen=True, slots=True)
class ConversionSimulationInput:
    """Inputs for brownfield store format conversion financial simulation.

    Models an existing store converting from ``from_format_code`` to
    ``target_format_spec.format_code`` with remodeling Capex, old-format asset
    residual/salvage value, disposal cost, closure downtime revenue loss, and
    an explicit conversion-specific ramp curve.

    Missing-vs-zero semantics: ``None`` on optional financial parameters means
    unknown/unmeasured and MUST NOT be substituted with ``0`` or a greenfield
    ramp curve.
    """

    store_id: str
    tenant_id: str
    from_format_code: str
    target_format_spec: TargetFormatSpec
    operating_params: SiteOperatingParameters
    remodeling_capex: float
    downtime_days: int
    residual_value: float | None = None
    disposal_cost: float | None = None
    daily_baseline_revenue: float | None = None
    ramp_months: int | None = None
    ramp_curve_id: str | None = None
    conversion_ramp_spec: RampCurveSpec | None = None
    event_id: str | None = None
    horizon_months: int = 60
    annual_discount_rate: float = 0.08
    demand_multiplier: float = 1.0
    competitor_discount: float = 0.0
    cannibalization_discount: float = 0.0
    custom_debt_ratio: float | None = None
    custom_interest_rate: float | None = None
    custom_rent_amount: float | None = None
    data_provenance: str = "UNSPECIFIED"

    @classmethod
    def from_event(
        cls,
        event: FormatConversionEvent,
        *,
        target_format_spec: TargetFormatSpec,
        operating_params: SiteOperatingParameters,
        conversion_ramp_spec: RampCurveSpec | None = None,
        horizon_months: int = 60,
        annual_discount_rate: float = 0.08,
        demand_multiplier: float = 1.0,
        competitor_discount: float = 0.0,
        cannibalization_discount: float = 0.0,
        custom_debt_ratio: float | None = None,
        custom_interest_rate: float | None = None,
        custom_rent_amount: float | None = None,
    ) -> ConversionSimulationInput:
        if target_format_spec.format_code.upper() != event.to_format_code.upper():
            raise ValueError(
                f"CONVERSION_TARGET_FORMAT_MISMATCH: event to_format_code='{event.to_format_code}' "
                f"does not match target_format_spec='{target_format_spec.format_code}'"
            )
        provenance = "SIMULATED" if event.is_simulated_data else event.event_source
        return cls(
            store_id=event.store_id,
            tenant_id=event.tenant_id,
            from_format_code=event.from_format_code,
            target_format_spec=target_format_spec,
            operating_params=operating_params,
            remodeling_capex=event.remodeling_capex,
            downtime_days=event.downtime_days,
            residual_value=event.residual_value,
            disposal_cost=event.disposal_cost,
            daily_baseline_revenue=event.daily_baseline_revenue,
            ramp_months=event.ramp_months,
            ramp_curve_id=event.ramp_curve_id,
            conversion_ramp_spec=conversion_ramp_spec,
            event_id=event.event_id,
            horizon_months=horizon_months,
            annual_discount_rate=annual_discount_rate,
            demand_multiplier=demand_multiplier,
            competitor_discount=competitor_discount,
            cannibalization_discount=cannibalization_discount,
            custom_debt_ratio=custom_debt_ratio,
            custom_interest_rate=custom_interest_rate,
            custom_rent_amount=custom_rent_amount,
            data_provenance=provenance,
        )


@dataclass(frozen=True, slots=True)
class ConversionSimulationResult:
    """Output of brownfield store format conversion financial simulation."""

    store_id: str
    tenant_id: str
    event_id: str | None
    from_format_code: str
    to_format_code: str
    is_fully_quantified: bool
    unquantified_fields: tuple[str, ...]
    remodeling_capex: float
    residual_value: float | None
    disposal_cost: float | None
    net_capex: float | None
    downtime_days: int
    daily_baseline_revenue: float | None
    downtime_loss: float | None
    ramp_months: int | None
    ramp_curve_id: str | None
    data_provenance: str
    metrics: FinancialMetricsSummary | None
    decision: DecisionAssessment
    monthly_schedule: tuple[MonthlyCashFlowItem, ...]
    monthly_downtime_losses: tuple[float, ...]
    unlevered_cash_flows: tuple[float, ...]
    levered_cash_flows: tuple[float, ...]
    year1_net_unlevered_cash_flow: float | None
    year1_net_levered_cash_flow: float | None
    simulation_input: ConversionSimulationInput


def compute_pmt(principal: float, annual_rate: float, term_months: int) -> float:
    """Compute equal monthly debt installment (PMT)."""
    if principal <= 0.0 or term_months <= 0:
        return 0.0
    monthly_rate = annual_rate / 12.0
    if monthly_rate <= 0.0:
        return principal / term_months
    factor = (1.0 + monthly_rate) ** term_months
    return principal * (monthly_rate * factor) / (factor - 1.0)


def compute_npv(cash_flows: Sequence[float], annual_discount_rate: float) -> float:
    """Compute Net Present Value from monthly cash flows (t = 0, 1, ..., N)."""
    if not cash_flows:
        return 0.0
    monthly_rate = (1.0 + annual_discount_rate) ** (1.0 / 12.0) - 1.0
    npv = 0.0
    for t, cf in enumerate(cash_flows):
        npv += cf / ((1.0 + monthly_rate) ** t)
    return npv


def compute_irr(
    cash_flows: Sequence[float],
    max_iterations: int = 300,
    tolerance: float = 1e-7,
) -> float | None:
    """Compute annualized Internal Rate of Return (IRR) using robust root finding."""
    if len(cash_flows) < 2:
        return None
    has_pos = any(cf > 0 for cf in cash_flows)
    has_neg = any(cf < 0 for cf in cash_flows)
    if not (has_pos and has_neg):
        return None

    def npv_at_r(r_m: float) -> float:
        val = 0.0
        for t, cf in enumerate(cash_flows):
            val += cf / ((1.0 + r_m) ** t)
        return val

    def d_npv_at_r(r_m: float) -> float:
        val = 0.0
        for t, cf in enumerate(cash_flows):
            if t > 0:
                val -= t * cf / ((1.0 + r_m) ** (t + 1))
        return val

    for start_r in (0.01, 0.02, 0.05, -0.02, 0.10, -0.05):
        r = start_r
        converged = False
        for _ in range(max_iterations):
            if r <= -0.99 or r > 5.0:
                break
            f = npv_at_r(r)
            if abs(f) < tolerance:
                converged = True
                break
            df = d_npv_at_r(r)
            if abs(df) < 1e-12:
                break
            step = f / df
            r -= step
        if converged and r > -0.99:
            annual_irr = ((1.0 + r) ** 12.0) - 1.0
            return annual_irr

    low, high = -0.50, 2.0
    f_low = npv_at_r(low)
    f_high = npv_at_r(high)

    if f_low * f_high > 0:
        low, high = -0.90, 5.0
        f_low = npv_at_r(low)
        f_high = npv_at_r(high)

    if f_low * f_high <= 0:
        for _ in range(max_iterations):
            mid = 0.5 * (low + high)
            f_mid = npv_at_r(mid)
            if abs(f_mid) < tolerance or (high - low) < tolerance:
                annual_irr = ((1.0 + mid) ** 12.0) - 1.0
                return annual_irr
            if f_low * f_mid <= 0:
                high = mid
                f_high = f_mid
            else:
                low = mid
                f_low = f_mid

    return None


def compute_payback(
    cash_flows: Sequence[float],
    annual_discount_rate: float | None = None,
    horizon_months: int = 60,
) -> PaybackOutcome:
    """Compute simple or discounted payback period with exact right-censoring detection."""
    if horizon_months <= 0 or not cash_flows or len(cash_flows) < 2:
        return PaybackOutcome(
            payback_months=None,
            is_censored=True,
            censoring_type=CensoringType.INSUFFICIENT_DATA,
            censored_reason=(
                "Horizon months must be greater than 0."
                if horizon_months <= 0
                else "Cash flow series is empty or has fewer than 2 periods."
            ),
            horizon_months=horizon_months,
        )

    initial_cf = cash_flows[0]
    if initial_cf >= 0:
        return PaybackOutcome(
            payback_months=0.0,
            is_censored=False,
            censoring_type=CensoringType.NOT_CENSORED,
            censored_reason=None,
            horizon_months=horizon_months,
        )

    subsequent_cfs = cash_flows[1:]
    if all(cf <= 0.0 for cf in subsequent_cfs):
        return PaybackOutcome(
            payback_months=None,
            is_censored=True,
            censoring_type=CensoringType.NEGATIVE_CASH_FLOW,
            censored_reason="All operating cash flows are negative or zero; investment never breaks even.",
            horizon_months=horizon_months,
        )

    monthly_rate = (
        ((1.0 + annual_discount_rate) ** (1.0 / 12.0) - 1.0)
        if annual_discount_rate is not None and annual_discount_rate > 0
        else 0.0
    )

    cum = initial_cf
    prev_cum = cum
    max_periods = min(len(cash_flows) - 1, horizon_months)
    for t in range(1, max_periods + 1):
        cf = cash_flows[t]
        disc_cf = cf / ((1.0 + monthly_rate) ** t) if monthly_rate > 0 else cf
        cum += disc_cf
        if cum >= 0.0:
            if disc_cf > 0:
                fraction = (-prev_cum) / disc_cf
                payback_months = (t - 1) + fraction
            else:
                payback_months = float(t)
            return PaybackOutcome(
                payback_months=round(payback_months, 2),
                is_censored=False,
                censoring_type=CensoringType.NOT_CENSORED,
                censored_reason=None,
                horizon_months=horizon_months,
            )
        prev_cum = cum

    return PaybackOutcome(
        payback_months=None,
        is_censored=True,
        censoring_type=CensoringType.RIGHT_CENSORED,
        censored_reason=f"Cumulative cash flow ({round(cum, 2)} TWD) does not reach breakeven within {horizon_months} months evaluation horizon.",
        horizon_months=horizon_months,
    )


class SiteEconomicsSimulator:
    """Deterministic financial simulator for ODayPlus laundromat stores."""

    def simulate(self, sim_input: SimulationInput) -> SimulationResult:
        if sim_input.horizon_months <= 0:
            raise ValueError(
                f"horizon_months must be greater than 0, got {sim_input.horizon_months}"
            )

        format_spec = sim_input.format_spec
        require_oday_g2_configuration(format_spec)
        params = sim_input.operating_params
        horizon = sim_input.horizon_months
        discount_rate = sim_input.annual_discount_rate

        # 1. Initial Outlay & Capital Structure
        equipment_capex = (
            sim_input.custom_equipment_capex
            if sim_input.custom_equipment_capex is not None
            else format_spec.total_equipment_capex
        )
        capital_asset_capex = sum(asset.total_capex for asset in format_spec.capital_assets)
        if format_spec.capital_assets:
            # The existing override is the complete equipment total. Preserve
            # explicitly priced assets and scale only the productive mix.
            try:
                valid = type(equipment_capex) in (int, float) and math.isfinite(equipment_capex)
            except OverflowError:
                valid = False
            if not valid or equipment_capex < capital_asset_capex:
                raise ValueError("CAPITAL_ASSET_INVALID: total equipment override cannot underfund explicitly priced capital assets")
        fitout_capex = (
            sim_input.custom_fitout_capex
            if sim_input.custom_fitout_capex is not None
            else format_spec.fitout_spec.compute_total_fitout(params.area_ping)
        )
        total_initial_capex = equipment_capex + fitout_capex

        base_rent = (
            sim_input.custom_rent_amount
            if sim_input.custom_rent_amount is not None
            else params.monthly_base_rent
        )
        deposit_amount = base_rent * params.lease_deposit_months
        pre_opening = params.pre_opening_working_capital
        total_initial_cash_outlay = total_initial_capex + deposit_amount + pre_opening

        debt_ratio = (
            sim_input.custom_debt_ratio
            if sim_input.custom_debt_ratio is not None
            else format_spec.financing_spec.debt_ratio
        )
        debt_ratio = max(0.0, min(1.0, debt_ratio))
        debt_financed = total_initial_cash_outlay * debt_ratio
        equity_investment = total_initial_cash_outlay - debt_financed

        # 2. Debt Amortization Schedule
        interest_rate = (
            sim_input.custom_interest_rate
            if sim_input.custom_interest_rate is not None
            else format_spec.financing_spec.annual_interest_rate
        )
        loan_term = format_spec.financing_spec.loan_term_months
        monthly_pmt = compute_pmt(debt_financed, interest_rate, loan_term)
        monthly_interest_rate = interest_rate / 12.0
        remaining_loan = debt_financed

        # 3. Depreciation & Amortization (Per-model useful life and residual value)
        total_catalog_mix_capex = format_spec.machine_mix.total_equipment_capex
        mix_scale = (
            (equipment_capex - capital_asset_capex) / total_catalog_mix_capex
            if total_catalog_mix_capex > 0 else 1.0
        )

        item_depr_specs: list[tuple[float, int]] = []
        if format_spec.machine_mix.items:
            for item in format_spec.machine_mix.items:
                item_capex = item.total_capex * mix_scale
                item_residual = item.total_residual_value * mix_scale
                item_depreciable = max(0.0, item_capex - item_residual)
                item_life = max(1, item.machine_model.useful_life_months)
                item_monthly_depr = item_depreciable / item_life
                item_depr_specs.append((item_monthly_depr, item_life))

            install_fee = format_spec.machine_mix.installation_and_delivery_fee * mix_scale
            install_life = max(
                (item.machine_model.useful_life_months for item in format_spec.machine_mix.items),
                default=84,
            )
            install_life = max(1, install_life)
            install_monthly_depr = install_fee / install_life
            item_depr_specs.append((install_monthly_depr, install_life))

            total_equipment_salvage = sum(
                item.total_residual_value * mix_scale for item in format_spec.machine_mix.items
            )
        else:
            salvage_ratio = format_spec.residual_spec.equipment_salvage_ratio
            productive_capex = equipment_capex - capital_asset_capex
            total_equipment_salvage = productive_capex * salvage_ratio
            depreciable = max(0.0, productive_capex - total_equipment_salvage)
            item_depr_specs.append((depreciable / 84.0, 84))

        for asset in format_spec.capital_assets:
            item_depr_specs.append(((asset.total_capex - asset.total_residual_value)
                                    / asset.useful_life_months, asset.useful_life_months))
            total_equipment_salvage += asset.total_residual_value

        fitout_salvage_ratio = format_spec.residual_spec.fitout_salvage_ratio
        if (
            type(fitout_salvage_ratio) not in (int, float)
            or not 0.0 <= fitout_salvage_ratio <= 1.0
            or not math.isfinite(fitout_salvage_ratio)
        ):
            raise ValueError("fitout_salvage_ratio must be a finite numeric fraction between 0 and 1")
        total_fitout_salvage = fitout_capex * fitout_salvage_ratio
        fitout_amort_months = min(
            params.lease_term_months, format_spec.fitout_spec.fitout_useful_life_months
        )
        monthly_fitout_amortization = (
            (fitout_capex - total_fitout_salvage) / fitout_amort_months
            if fitout_amort_months > 0 else 0.0
        )

        # 4. Month-by-month Schedule Simulation
        demand_mult = max(0.0, sim_input.demand_multiplier)
        comp_discount = max(0.0, min(0.95, sim_input.competitor_discount))
        cannib_discount = max(0.0, min(0.95, sim_input.cannibalization_discount))
        net_demand_factor = demand_mult * (1.0 - comp_discount) * (1.0 - cannib_discount)

        days_in_month = 365.25 / 12.0

        schedule: list[MonthlyCashFlowItem] = []
        unlevered_cfs: list[float] = [-total_initial_cash_outlay]
        levered_cfs: list[float] = [-equity_investment]

        cum_unlevered = -total_initial_cash_outlay
        cum_levered = -equity_investment
        cum_disc_unlevered = -total_initial_cash_outlay
        cum_disc_levered = -equity_investment
        monthly_disc_rate = (1.0 + discount_rate) ** (1.0 / 12.0) - 1.0

        tax_loss_carryforward = 0.0
        unlevered_tax_loss_carryforward = 0.0
        dscr_values: list[float] = []

        for m in range(1, horizon + 1):
            year = (m - 1) // 12 + 1
            cal_month = (params.opening_start_calendar_month + m - 2) % 12 + 1
            is_terminal = m == horizon

            ramp_factor = format_spec.ramp_spec.get_ramp_for_month(m)
            seas_factor = format_spec.seasonality_spec.get_factor_for_calendar_month(cal_month)
            composite_scale = ramp_factor * seas_factor
            effective_demand_m = net_demand_factor * composite_scale

            # Capacity cap applied per item in month m
            cycles_count = 0.0
            gross_revenue = 0.0
            util_water = 0.0
            util_elec = 0.0
            util_gas = 0.0
            detergent_cogs = 0.0
            base_monthly_machine_maint = 0.0

            for item in format_spec.machine_mix.items:
                turns_day_m = min(
                    item.machine_model.max_turns_per_day,
                    item.effective_turns_per_day * effective_demand_m,
                )
                cycles_item_m = turns_day_m * item.quantity * days_in_month
                cycles_count += cycles_item_m
                gross_revenue += cycles_item_m * item.effective_price_per_cycle
                util_water += (
                    cycles_item_m
                    * item.machine_model.water_liters_per_cycle
                    * format_spec.utilities_spec.water_rate_per_liter
                )
                util_elec += (
                    cycles_item_m
                    * item.machine_model.electricity_kwh_per_cycle
                    * format_spec.utilities_spec.electricity_rate_per_kwh
                )
                util_gas += (
                    cycles_item_m
                    * item.machine_model.gas_kg_per_cycle
                    * format_spec.utilities_spec.gas_rate_per_kg
                )
                detergent_cogs += cycles_item_m * item.machine_model.detergent_cost_per_cycle
                base_monthly_machine_maint += (
                    item.quantity * item.machine_model.monthly_maintenance_per_unit
                )

            if m <= params.rent_free_months:
                rent_expense = 0.0
            else:
                escalation_periods = (year - 1) // max(1, params.rent_escalation_interval_years)
                rent_expense = base_rent * (
                    (1.0 + params.annual_rent_escalation_pct) ** escalation_periods
                )

            util_fixed = format_spec.utilities_spec.base_monthly_meter_and_telecom
            utilities_expense = util_water + util_elec + util_gas + util_fixed

            maint_contract = format_spec.maintenance_spec.preventative_contract_monthly_base
            maint_per_unit = base_monthly_machine_maint
            maint_reserve = (
                gross_revenue * format_spec.maintenance_spec.variable_repair_reserve_ratio
            )
            maintenance_expense = maint_contract + maint_per_unit + maint_reserve

            royalty_expense = gross_revenue * params.royalty_revenue_pct
            insurance_monthly = params.insurance_annual_cost / 12.0
            cleaning_expense = params.cleaning_monthly_cost
            iot_expense = params.telemetry_iot_monthly_fee
            store_ops_expense = (
                royalty_expense
                + insurance_monthly
                + cleaning_expense
                + iot_expense
                + detergent_cogs
                + sum(asset.total_monthly_operating_cost for asset in format_spec.capital_assets)
            )

            total_opex = rent_expense + utilities_expense + maintenance_expense + store_ops_expense
            ebitda = gross_revenue - total_opex

            equip_depr = sum(monthly_d for monthly_d, life in item_depr_specs if m <= life)
            fitout_amort = monthly_fitout_amortization if m <= fitout_amort_months else 0.0
            ebit = ebitda - (equip_depr + fitout_amort)

            if m <= loan_term and remaining_loan > 0.0:
                interest_payment = remaining_loan * monthly_interest_rate
                principal_payment = min(remaining_loan, max(0.0, monthly_pmt - interest_payment))
                remaining_loan -= principal_payment
                debt_service = principal_payment + interest_payment
            else:
                interest_payment = 0.0
                principal_payment = 0.0
                debt_service = 0.0

            if debt_service > 0.0:
                dscr_m = ebitda / debt_service if debt_service > 0 else 0.0
                dscr_values.append(dscr_m)

            # Levered Tax with NOL
            taxable_income = ebit - interest_payment
            if taxable_income < 0.0:
                tax_loss_carryforward += abs(taxable_income)
                tax_expense = 0.0
            else:
                if tax_loss_carryforward > 0.0:
                    offset = min(taxable_income, tax_loss_carryforward)
                    taxable_after_offset = taxable_income - offset
                    tax_loss_carryforward -= offset
                else:
                    taxable_after_offset = taxable_income
                tax_expense = max(
                    0.0, taxable_after_offset * format_spec.tax_spec.corporate_tax_rate
                )

            net_income = taxable_income - tax_expense

            # Unlevered Tax with NOL
            if ebit < 0.0:
                unlevered_tax_loss_carryforward += abs(ebit)
                unlevered_tax = 0.0
            else:
                if unlevered_tax_loss_carryforward > 0.0:
                    unlevered_offset = min(ebit, unlevered_tax_loss_carryforward)
                    unlevered_ebit_after_offset = ebit - unlevered_offset
                    unlevered_tax_loss_carryforward -= unlevered_offset
                else:
                    unlevered_ebit_after_offset = ebit
                unlevered_tax = max(
                    0.0, unlevered_ebit_after_offset * format_spec.tax_spec.corporate_tax_rate
                )

            unlevered_op_cf = ebitda - unlevered_tax
            levered_op_cf = ebitda - tax_expense - debt_service

            # Terminal Exit Cash Flows (salvage + deposit - decommissioning - remaining loan payoff)
            terminal_salvage = 0.0
            terminal_deposit = 0.0
            terminal_decomm = 0.0
            terminal_loan_payoff = 0.0
            if is_terminal:
                terminal_salvage = total_equipment_salvage + total_fitout_salvage
                if format_spec.residual_spec.recover_lease_deposit:
                    terminal_deposit = deposit_amount
                terminal_decomm = format_spec.residual_spec.decommissioning_and_reinstatement_cost
                if remaining_loan > 0.0:
                    terminal_loan_payoff = remaining_loan
                    remaining_loan = 0.0

            terminal_net_unlevered = terminal_salvage + terminal_deposit - terminal_decomm
            terminal_net_levered = (
                terminal_salvage + terminal_deposit - terminal_decomm - terminal_loan_payoff
            )
            net_unlevered = unlevered_op_cf + terminal_net_unlevered
            net_levered = levered_op_cf + terminal_net_levered

            cum_unlevered += net_unlevered
            cum_levered += net_levered

            disc_factor = (1.0 + monthly_disc_rate) ** m
            cum_disc_unlevered += net_unlevered / disc_factor
            cum_disc_levered += net_levered / disc_factor

            unlevered_cfs.append(net_unlevered)
            levered_cfs.append(net_levered)

            item = MonthlyCashFlowItem(
                month=m,
                year=year,
                calendar_month=cal_month,
                is_terminal=is_terminal,
                ramp_multiplier=round(ramp_factor, 4),
                seasonality_multiplier=round(seas_factor, 4),
                total_cycles_count=round(cycles_count, 1),
                gross_revenue=round(gross_revenue, 2),
                rent_expense=round(rent_expense, 2),
                utilities_expense=round(utilities_expense, 2),
                maintenance_expense=round(maintenance_expense, 2),
                store_operations_expense=round(store_ops_expense, 2),
                total_opex=round(total_opex, 2),
                ebitda=round(ebitda, 2),
                equipment_depreciation=round(equip_depr, 2),
                fitout_amortization=round(fitout_amort, 2),
                ebit=round(ebit, 2),
                interest_expense=round(interest_payment, 2),
                taxable_income=round(taxable_income, 2),
                tax_expense=round(tax_expense, 2),
                net_income=round(net_income, 2),
                loan_principal_payment=round(principal_payment, 2),
                total_debt_service=round(debt_service, 2),
                remaining_loan_principal=round(remaining_loan, 2),
                unlevered_operating_cash_flow=round(unlevered_op_cf, 2),
                levered_operating_cash_flow=round(levered_op_cf, 2),
                terminal_salvage_inflow=round(terminal_salvage, 2),
                terminal_deposit_return=round(terminal_deposit, 2),
                terminal_decommissioning_outflow=round(terminal_decomm, 2),
                terminal_loan_payoff=round(terminal_loan_payoff, 2),
                net_unlevered_cash_flow=round(net_unlevered, 2),
                net_levered_cash_flow=round(net_levered, 2),
                cumulative_unlevered_cash_flow=round(cum_unlevered, 2),
                cumulative_levered_cash_flow=round(cum_levered, 2),
                cumulative_discounted_unlevered_cf=round(cum_disc_unlevered, 2),
                cumulative_discounted_levered_cf=round(cum_disc_levered, 2),
            )
            schedule.append(item)

        # 5. Valuation & Returns Metrics
        unlevered_npv = compute_npv(unlevered_cfs, discount_rate)
        levered_npv = compute_npv(levered_cfs, discount_rate)
        unlevered_irr = compute_irr(unlevered_cfs)
        levered_irr = compute_irr(levered_cfs)

        simple_payback = compute_payback(
            levered_cfs, annual_discount_rate=0.0, horizon_months=horizon
        )
        discounted_payback = compute_payback(
            levered_cfs, annual_discount_rate=discount_rate, horizon_months=horizon
        )

        avg_revenue = sum(it.gross_revenue for it in schedule) / max(1, horizon)
        avg_ebitda = sum(it.ebitda for it in schedule) / max(1, horizon)
        avg_ebitda_margin = avg_ebitda / avg_revenue if avg_revenue > 0 else 0.0
        avg_net_income = sum(it.net_income for it in schedule) / max(1, horizon)
        avg_net_margin = avg_net_income / avg_revenue if avg_revenue > 0 else 0.0

        # Breakeven Analysis (Mature baseline month at net_demand_factor)
        base_monthly_cycles = 0.0
        base_mature_gross_revenue = 0.0
        base_variable_water_cost = 0.0
        base_variable_elec_cost = 0.0
        base_variable_gas_cost = 0.0
        base_variable_detergent_cost = 0.0
        base_monthly_machine_maint = 0.0

        for item in format_spec.machine_mix.items:
            turns_day = min(
                item.machine_model.max_turns_per_day,
                item.effective_turns_per_day * net_demand_factor,
            )
            cycles_month = turns_day * item.quantity * days_in_month
            base_monthly_cycles += cycles_month
            base_mature_gross_revenue += cycles_month * item.effective_price_per_cycle
            base_variable_water_cost += (
                cycles_month
                * item.machine_model.water_liters_per_cycle
                * format_spec.utilities_spec.water_rate_per_liter
            )
            base_variable_elec_cost += (
                cycles_month
                * item.machine_model.electricity_kwh_per_cycle
                * format_spec.utilities_spec.electricity_rate_per_kwh
            )
            base_variable_gas_cost += (
                cycles_month
                * item.machine_model.gas_kg_per_cycle
                * format_spec.utilities_spec.gas_rate_per_kg
            )
            base_variable_detergent_cost += (
                cycles_month * item.machine_model.detergent_cost_per_cycle
            )
            base_monthly_machine_maint += (
                item.quantity * item.machine_model.monthly_maintenance_per_unit
            )

        fixed_opex = (
            base_rent
            + format_spec.utilities_spec.base_monthly_meter_and_telecom
            + format_spec.maintenance_spec.preventative_contract_monthly_base
            + base_monthly_machine_maint
            + (params.insurance_annual_cost / 12.0)
            + params.cleaning_monthly_cost
            + params.telemetry_iot_monthly_fee
            + sum(asset.total_monthly_operating_cost for asset in format_spec.capital_assets)
        )
        avg_cycle_price = (
            base_mature_gross_revenue / base_monthly_cycles if base_monthly_cycles > 0 else 100.0
        )
        avg_var_cost_per_cycle = (
            (
                base_variable_water_cost
                + base_variable_elec_cost
                + base_variable_gas_cost
                + base_variable_detergent_cost
            )
            / base_monthly_cycles
            if base_monthly_cycles > 0
            else 20.0
        )
        royalty_rate = params.royalty_revenue_pct
        maint_reserve_rate = format_spec.maintenance_spec.variable_repair_reserve_ratio
        unit_contribution_margin = (
            avg_cycle_price * (1.0 - royalty_rate - maint_reserve_rate) - avg_var_cost_per_cycle
        )

        be_cycles = (
            (fixed_opex + monthly_pmt) / unit_contribution_margin
            if unit_contribution_margin > 0
            else 0.0
        )
        breakeven_revenue = be_cycles * avg_cycle_price
        total_machines = max(1, format_spec.machine_mix.total_machines)
        breakeven_turns_day = be_cycles / (total_machines * days_in_month)
        max_capacity_cycles = (
            sum(
                it.quantity * it.machine_model.max_turns_per_day
                for it in format_spec.machine_mix.items
            )
            * days_in_month
        )
        breakeven_capacity_util = (
            be_cycles / max_capacity_cycles if max_capacity_cycles > 0 else 0.0
        )

        min_dscr = min(dscr_values) if dscr_values else None
        avg_dscr = sum(dscr_values) / len(dscr_values) if dscr_values else None

        avg_annual_ebit = (sum(it.ebit for it in schedule) / max(1, horizon)) * 12.0
        tax_rate = format_spec.tax_spec.corporate_tax_rate
        roic = (
            (avg_annual_ebit * (1.0 - tax_rate)) / total_initial_cash_outlay
            if total_initial_cash_outlay > 0
            else 0.0
        )

        avg_annual_levered_cf = (
            sum(it.net_levered_cash_flow for it in schedule) / max(1, horizon)
        ) * 12.0
        cash_on_cash = avg_annual_levered_cf / equity_investment if equity_investment > 0 else 0.0
        profitability_index = (
            (levered_npv + equity_investment) / equity_investment if equity_investment > 0 else 0.0
        )

        summary = FinancialMetricsSummary(
            horizon_months=horizon,
            annual_discount_rate=discount_rate,
            total_initial_capex=round(total_initial_capex, 2),
            total_initial_cash_outlay=round(total_initial_cash_outlay, 2),
            equity_investment=round(equity_investment, 2),
            debt_financed=round(debt_financed, 2),
            unlevered_npv=round(unlevered_npv, 2),
            levered_npv=round(levered_npv, 2),
            unlevered_irr=round(unlevered_irr, 4) if unlevered_irr is not None else None,
            levered_irr=round(levered_irr, 4) if levered_irr is not None else None,
            simple_payback=simple_payback,
            discounted_payback=discounted_payback,
            average_monthly_revenue=round(avg_revenue, 2),
            average_monthly_ebitda=round(avg_ebitda, 2),
            average_ebitda_margin=round(avg_ebitda_margin, 4),
            average_monthly_net_income=round(avg_net_income, 2),
            average_net_margin=round(avg_net_margin, 4),
            total_cumulative_levered_cash_flow=round(cum_levered, 2),
            total_cumulative_unlevered_cash_flow=round(cum_unlevered, 2),
            breakeven_monthly_revenue=round(breakeven_revenue, 2),
            breakeven_turns_per_day=round(breakeven_turns_day, 2),
            breakeven_capacity_utilization=round(breakeven_capacity_util, 4),
            min_dscr=round(min_dscr, 2) if min_dscr is not None else None,
            average_dscr=round(avg_dscr, 2) if avg_dscr is not None else None,
            roic_annualized=round(roic, 4),
            cash_on_cash_return_annualized=round(cash_on_cash, 4),
            profitability_index=round(profitability_index, 4),
        )

        decision = self._evaluate_decision(summary)

        return SimulationResult(
            metrics=summary,
            decision=decision,
            monthly_schedule=tuple(schedule),
            unlevered_cash_flows=tuple(unlevered_cfs),
            levered_cash_flows=tuple(levered_cfs),
            simulation_input=sim_input,
        )

    def simulate_conversion(
        self, conv_input: ConversionSimulationInput
    ) -> ConversionSimulationResult:
        """Run brownfield store format conversion financial simulation.

        Implements:
        - ``downtime_loss = daily_baseline_revenue * downtime_days``
        - ``net_capex = remodeling_capex - residual_value + disposal_cost``
        - Explicit conversion ramp curve (never falls back to greenfield ramp)
        - Closure timeline: closed days earn no new-format revenue and the
          conversion ramp starts at reopening; the baseline revenue lost while
          closed is charged once through ``downtime_loss``
        - Null != zero semantics: any missing optional financial parameter marks
          the result unquantified without zero or greenfield substitution.
        """
        if type(conv_input.horizon_months) is not int or conv_input.horizon_months <= 0:
            raise ValueError(
                f"horizon_months must be a positive integer, got {conv_input.horizon_months!r}"
            )
        if not isinstance(conv_input.store_id, str) or not conv_input.store_id.strip():
            raise ValueError("store_id must be a non-empty string")
        if not isinstance(conv_input.tenant_id, str) or not conv_input.tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        if (
            not isinstance(conv_input.from_format_code, str)
            or not conv_input.from_format_code.strip()
        ):
            raise ValueError("from_format_code must be a non-empty string")

        format_spec = conv_input.target_format_spec
        if conv_input.from_format_code.strip().upper() == format_spec.format_code.strip().upper():
            raise ValueError(
                f"CONVERSION_SAME_FORMAT: from_format_code and to_format_code must differ "
                f"('{conv_input.from_format_code}')"
            )
        require_oday_g2_configuration(format_spec)

        if (
            type(conv_input.remodeling_capex) not in (int, float)
            or not math.isfinite(float(conv_input.remodeling_capex))
            or float(conv_input.remodeling_capex) < 0.0
        ):
            raise ValueError("remodeling_capex must be a finite number >= 0")
        if type(conv_input.downtime_days) is not int or conv_input.downtime_days < 0:
            raise ValueError("downtime_days must be an integer >= 0")

        for field_name, val in (
            ("residual_value", conv_input.residual_value),
            ("disposal_cost", conv_input.disposal_cost),
            ("daily_baseline_revenue", conv_input.daily_baseline_revenue),
        ):
            if val is not None and (
                type(val) not in (int, float) or not math.isfinite(float(val)) or float(val) < 0.0
            ):
                raise ValueError(f"{field_name} must be None or a finite number >= 0")

        if conv_input.ramp_months is not None and (
            type(conv_input.ramp_months) is not int or conv_input.ramp_months < 0
        ):
            raise ValueError("ramp_months must be None or an integer >= 0")

        # Every conversion ramp curve reaching the calculation (registry lookup,
        # service override or a direct ConversionSimulationInput) passes the same
        # shared curve rule as the registry; missing multipliers are never padded.
        if conv_input.conversion_ramp_spec is not None:
            validate_conversion_ramp_curve(
                conv_input.conversion_ramp_spec, ramp_months=conv_input.ramp_months
            )

        if conv_input.ramp_curve_id is not None:
            if (
                type(conv_input.ramp_curve_id) is not str
                or not conv_input.ramp_curve_id.strip()
                or conv_input.ramp_curve_id != conv_input.ramp_curve_id.strip()
            ):
                raise ValueError("ramp_curve_id must be None or a non-empty string")
            if conv_input.conversion_ramp_spec is None:
                raise ValueError(
                    "CONVERSION_RAMP_SPEC_REQUIRED: conversion_ramp_spec must be supplied "
                    "explicitly for ramp_curve_id; greenfield ramp_spec is never substituted"
                )
            if conv_input.conversion_ramp_spec.spec_id != conv_input.ramp_curve_id:
                raise ValueError(
                    f"CONVERSION_RAMP_ID_MISMATCH: ramp_curve_id='{conv_input.ramp_curve_id}' "
                    f"does not match conversion_ramp_spec.spec_id='{conv_input.conversion_ramp_spec.spec_id}'"
                )

        days_in_month = 365.25 / 12.0
        horizon = conv_input.horizon_months
        if conv_input.downtime_days > horizon * days_in_month:
            raise ValueError(
                f"downtime_days ({conv_input.downtime_days}) exceeds simulation horizon ({horizon} months)"
            )

        remodeling_capex = float(conv_input.remodeling_capex)
        residual_value = (
            float(conv_input.residual_value) if conv_input.residual_value is not None else None
        )
        disposal_cost = (
            float(conv_input.disposal_cost) if conv_input.disposal_cost is not None else None
        )
        daily_baseline_revenue = (
            float(conv_input.daily_baseline_revenue)
            if conv_input.daily_baseline_revenue is not None
            else None
        )

        # Partial exact figures where all operands are known (never substituting None with 0).
        net_capex: float | None = (
            round(remodeling_capex - residual_value + disposal_cost, 2)
            if residual_value is not None and disposal_cost is not None
            else None
        )
        downtime_loss: float | None = (
            round(daily_baseline_revenue * conv_input.downtime_days, 2)
            if daily_baseline_revenue is not None
            else None
        )

        unquantified: list[str] = []
        if residual_value is None:
            unquantified.append("residual_value")
        if disposal_cost is None:
            unquantified.append("disposal_cost")
        if daily_baseline_revenue is None:
            unquantified.append("daily_baseline_revenue")
        if conv_input.ramp_months is None:
            unquantified.append("ramp_months")
        if conv_input.ramp_curve_id is None:
            unquantified.append("ramp_curve_id")

        if unquantified:
            risk_flags: list[str] = ["UNQUANTIFIED_CONVERSION_INPUTS"]
            for missing_field in unquantified:
                risk_flags.append(f"UNQUANTIFIED:{missing_field}")
            if conv_input.data_provenance == "SIMULATED":
                risk_flags.append("SIMULATED_INPUTS_ONLY")
            return ConversionSimulationResult(
                store_id=conv_input.store_id,
                tenant_id=conv_input.tenant_id,
                event_id=conv_input.event_id,
                from_format_code=conv_input.from_format_code,
                to_format_code=format_spec.format_code,
                is_fully_quantified=False,
                unquantified_fields=tuple(unquantified),
                remodeling_capex=round(remodeling_capex, 2),
                residual_value=round(residual_value, 2) if residual_value is not None else None,
                disposal_cost=round(disposal_cost, 2) if disposal_cost is not None else None,
                net_capex=net_capex,
                downtime_days=conv_input.downtime_days,
                daily_baseline_revenue=(
                    round(daily_baseline_revenue, 2)
                    if daily_baseline_revenue is not None
                    else None
                ),
                downtime_loss=downtime_loss,
                ramp_months=conv_input.ramp_months,
                ramp_curve_id=conv_input.ramp_curve_id,
                data_provenance=conv_input.data_provenance,
                metrics=None,
                decision=DecisionAssessment(
                    recommendation=EconomicsDecision.INVESTIGATE,
                    confidence_score=0.0,
                    reasons=(
                        "Format conversion economics are unquantified due to missing fields: "
                        + ", ".join(unquantified)
                        + ". Null values are never substituted with zero or greenfield defaults.",
                    ),
                    risk_flags=tuple(risk_flags),
                ),
                monthly_schedule=(),
                monthly_downtime_losses=(),
                unlevered_cash_flows=(),
                levered_cash_flows=(),
                year1_net_unlevered_cash_flow=None,
                year1_net_levered_cash_flow=None,
                simulation_input=conv_input,
            )

        assert net_capex is not None
        assert downtime_loss is not None
        assert daily_baseline_revenue is not None
        assert conv_input.ramp_months is not None
        assert conv_input.conversion_ramp_spec is not None

        params = conv_input.operating_params
        discount_rate = conv_input.annual_discount_rate
        ramp_months = conv_input.ramp_months
        conversion_ramp_spec = conv_input.conversion_ramp_spec

        # 1. Brownfield Initial Outlay & Capital Structure
        # Existing store conversion uses net_capex = remodeling_capex - residual_value + disposal_cost
        # without duplicating greenfield lease deposit or pre-opening working capital.
        exact_net_capex = remodeling_capex - residual_value + disposal_cost
        total_initial_capex = exact_net_capex
        total_initial_cash_outlay = exact_net_capex

        debt_ratio = (
            conv_input.custom_debt_ratio
            if conv_input.custom_debt_ratio is not None
            else format_spec.financing_spec.debt_ratio
        )
        debt_ratio = max(0.0, min(1.0, debt_ratio))
        debt_financed = max(0.0, total_initial_cash_outlay) * debt_ratio
        equity_investment = total_initial_cash_outlay - debt_financed

        # 2. Debt Amortization Schedule
        interest_rate = (
            conv_input.custom_interest_rate
            if conv_input.custom_interest_rate is not None
            else format_spec.financing_spec.annual_interest_rate
        )
        loan_term = format_spec.financing_spec.loan_term_months
        monthly_pmt = compute_pmt(debt_financed, interest_rate, loan_term)
        monthly_interest_rate = interest_rate / 12.0
        remaining_loan = debt_financed

        # 3. Depreciation & Terminal Salvage for New Remodeling Investment
        # Extends existing residual_spec path for new remodeling assets while old-format
        # asset residual_value reduces t=0 net_capex directly.
        remodel_salvage_ratio = format_spec.residual_spec.equipment_salvage_ratio
        terminal_remodel_salvage = remodeling_capex * remodel_salvage_ratio
        remodel_life_months = max(
            1,
            min(params.lease_term_months, format_spec.fitout_spec.fitout_useful_life_months),
        )
        monthly_remodel_depr = (
            max(0.0, remodeling_capex - terminal_remodel_salvage) / remodel_life_months
        )

        base_rent = (
            conv_input.custom_rent_amount
            if conv_input.custom_rent_amount is not None
            else params.monthly_base_rent
        )

        # 4. Month-by-month Brownfield Cash Flow Projection
        demand_mult = max(0.0, conv_input.demand_multiplier)
        comp_discount = max(0.0, min(0.95, conv_input.competitor_discount))
        cannib_discount = max(0.0, min(0.95, conv_input.cannibalization_discount))
        net_demand_factor = demand_mult * (1.0 - comp_discount) * (1.0 - cannib_discount)

        schedule: list[MonthlyCashFlowItem] = []
        monthly_downtime_losses: list[float] = []
        unlevered_cfs: list[float] = [-total_initial_cash_outlay]
        levered_cfs: list[float] = [-equity_investment]

        cum_unlevered = -total_initial_cash_outlay
        cum_levered = -equity_investment
        cum_disc_unlevered = -total_initial_cash_outlay
        cum_disc_levered = -equity_investment
        monthly_disc_rate = (1.0 + discount_rate) ** (1.0 / 12.0) - 1.0

        tax_loss_carryforward = 0.0
        unlevered_tax_loss_carryforward = 0.0
        dscr_values: list[float] = []

        # Closure / reopening timeline (Stage A contract): the store is closed for
        # business for ``downtime_days`` from month 1, and the post-conversion ramp
        # starts at reopening. Closed days earn no new-format cycles or revenue and
        # do not consume the conversion ramp; the foregone baseline trading is
        # charged once via ``downtime_loss = daily_baseline_revenue * downtime_days``.
        reopening_month = int(conv_input.downtime_days // days_in_month) + 1

        for m in range(1, horizon + 1):
            year = (m - 1) // 12 + 1
            cal_month = (params.opening_start_calendar_month + m - 2) % 12 + 1
            is_terminal = m == horizon

            closed_days_m = max(
                0.0, min(conv_input.downtime_days - (m - 1) * days_in_month, days_in_month)
            )
            operating_days_m = days_in_month - closed_days_m
            post_reopening_month = m - reopening_month + 1

            # Conversion-specific ramp curve ONLY (never format_spec.ramp_spec),
            # indexed from the reopening month rather than from conversion start.
            if operating_days_m <= 0.0:
                ramp_factor = 0.0
            elif ramp_months == 0 or post_reopening_month > ramp_months:
                ramp_factor = 1.0
            else:
                ramp_factor = conversion_ramp_spec.get_ramp_for_month(post_reopening_month)

            seas_factor = format_spec.seasonality_spec.get_factor_for_calendar_month(cal_month)
            composite_scale = ramp_factor * seas_factor
            effective_demand_m = net_demand_factor * composite_scale

            cycles_count = 0.0
            gross_revenue = 0.0
            util_water = 0.0
            util_elec = 0.0
            util_gas = 0.0
            detergent_cogs = 0.0
            base_monthly_machine_maint = 0.0

            for item in format_spec.machine_mix.items:
                turns_day_m = min(
                    item.machine_model.max_turns_per_day,
                    item.effective_turns_per_day * effective_demand_m,
                )
                cycles_item_m = turns_day_m * item.quantity * operating_days_m
                cycles_count += cycles_item_m
                gross_revenue += cycles_item_m * item.effective_price_per_cycle
                util_water += (
                    cycles_item_m
                    * item.machine_model.water_liters_per_cycle
                    * format_spec.utilities_spec.water_rate_per_liter
                )
                util_elec += (
                    cycles_item_m
                    * item.machine_model.electricity_kwh_per_cycle
                    * format_spec.utilities_spec.electricity_rate_per_kwh
                )
                util_gas += (
                    cycles_item_m
                    * item.machine_model.gas_kg_per_cycle
                    * format_spec.utilities_spec.gas_rate_per_kg
                )
                detergent_cogs += cycles_item_m * item.machine_model.detergent_cost_per_cycle
                base_monthly_machine_maint += (
                    item.quantity * item.machine_model.monthly_maintenance_per_unit
                )

            if m <= params.rent_free_months:
                rent_expense = 0.0
            else:
                escalation_periods = (year - 1) // max(1, params.rent_escalation_interval_years)
                rent_expense = base_rent * (
                    (1.0 + params.annual_rent_escalation_pct) ** escalation_periods
                )

            util_fixed = format_spec.utilities_spec.base_monthly_meter_and_telecom
            utilities_expense = util_water + util_elec + util_gas + util_fixed

            maint_contract = format_spec.maintenance_spec.preventative_contract_monthly_base
            maint_per_unit = base_monthly_machine_maint
            maint_reserve = (
                gross_revenue * format_spec.maintenance_spec.variable_repair_reserve_ratio
            )
            maintenance_expense = maint_contract + maint_per_unit + maint_reserve

            royalty_expense = gross_revenue * params.royalty_revenue_pct
            insurance_monthly = params.insurance_annual_cost / 12.0
            cleaning_expense = params.cleaning_monthly_cost
            iot_expense = params.telemetry_iot_monthly_fee
            store_ops_expense = (
                royalty_expense
                + insurance_monthly
                + cleaning_expense
                + iot_expense
                + detergent_cogs
                + sum(asset.total_monthly_operating_cost for asset in format_spec.capital_assets)
            )

            # Allocate downtime_loss = daily_baseline_revenue * downtime_days across closure months.
            downtime_loss_m = daily_baseline_revenue * closed_days_m
            monthly_downtime_losses.append(round(downtime_loss_m, 2))

            total_opex = rent_expense + utilities_expense + maintenance_expense + store_ops_expense
            ebitda = gross_revenue - total_opex - downtime_loss_m

            equip_depr = monthly_remodel_depr if m <= remodel_life_months else 0.0
            fitout_amort = 0.0
            ebit = ebitda - (equip_depr + fitout_amort)

            if m <= loan_term and remaining_loan > 0.0:
                interest_payment = remaining_loan * monthly_interest_rate
                principal_payment = min(remaining_loan, max(0.0, monthly_pmt - interest_payment))
                remaining_loan -= principal_payment
                debt_service = principal_payment + interest_payment
            else:
                interest_payment = 0.0
                principal_payment = 0.0
                debt_service = 0.0

            if debt_service > 0.0:
                dscr_values.append(ebitda / debt_service)

            # Levered Tax with NOL
            taxable_income = ebit - interest_payment
            if taxable_income < 0.0:
                tax_loss_carryforward += abs(taxable_income)
                tax_expense = 0.0
            else:
                if tax_loss_carryforward > 0.0:
                    offset = min(taxable_income, tax_loss_carryforward)
                    taxable_after_offset = taxable_income - offset
                    tax_loss_carryforward -= offset
                else:
                    taxable_after_offset = taxable_income
                tax_expense = max(
                    0.0, taxable_after_offset * format_spec.tax_spec.corporate_tax_rate
                )

            net_income = taxable_income - tax_expense

            # Unlevered Tax with NOL
            if ebit < 0.0:
                unlevered_tax_loss_carryforward += abs(ebit)
                unlevered_tax = 0.0
            else:
                if unlevered_tax_loss_carryforward > 0.0:
                    unlevered_offset = min(ebit, unlevered_tax_loss_carryforward)
                    unlevered_ebit_after_offset = ebit - unlevered_offset
                    unlevered_tax_loss_carryforward -= unlevered_offset
                else:
                    unlevered_ebit_after_offset = ebit
                unlevered_tax = max(
                    0.0, unlevered_ebit_after_offset * format_spec.tax_spec.corporate_tax_rate
                )

            unlevered_op_cf = ebitda - unlevered_tax
            levered_op_cf = ebitda - tax_expense - debt_service

            terminal_salvage = 0.0
            terminal_deposit = 0.0
            terminal_decomm = 0.0
            terminal_loan_payoff = 0.0
            if is_terminal:
                terminal_salvage = terminal_remodel_salvage
                terminal_decomm = format_spec.residual_spec.decommissioning_and_reinstatement_cost
                if remaining_loan > 0.0:
                    terminal_loan_payoff = remaining_loan
                    remaining_loan = 0.0

            terminal_net_unlevered = terminal_salvage + terminal_deposit - terminal_decomm
            terminal_net_levered = (
                terminal_salvage + terminal_deposit - terminal_decomm - terminal_loan_payoff
            )
            net_unlevered = unlevered_op_cf + terminal_net_unlevered
            net_levered = levered_op_cf + terminal_net_levered

            cum_unlevered += net_unlevered
            cum_levered += net_levered

            disc_factor = (1.0 + monthly_disc_rate) ** m
            cum_disc_unlevered += net_unlevered / disc_factor
            cum_disc_levered += net_levered / disc_factor

            unlevered_cfs.append(net_unlevered)
            levered_cfs.append(net_levered)

            schedule.append(
                MonthlyCashFlowItem(
                    month=m,
                    year=year,
                    calendar_month=cal_month,
                    is_terminal=is_terminal,
                    ramp_multiplier=round(ramp_factor, 4),
                    seasonality_multiplier=round(seas_factor, 4),
                    total_cycles_count=round(cycles_count, 1),
                    gross_revenue=round(gross_revenue, 2),
                    rent_expense=round(rent_expense, 2),
                    utilities_expense=round(utilities_expense, 2),
                    maintenance_expense=round(maintenance_expense, 2),
                    store_operations_expense=round(store_ops_expense, 2),
                    total_opex=round(total_opex, 2),
                    ebitda=round(ebitda, 2),
                    equipment_depreciation=round(equip_depr, 2),
                    fitout_amortization=round(fitout_amort, 2),
                    ebit=round(ebit, 2),
                    interest_expense=round(interest_payment, 2),
                    taxable_income=round(taxable_income, 2),
                    tax_expense=round(tax_expense, 2),
                    net_income=round(net_income, 2),
                    loan_principal_payment=round(principal_payment, 2),
                    total_debt_service=round(debt_service, 2),
                    remaining_loan_principal=round(remaining_loan, 2),
                    unlevered_operating_cash_flow=round(unlevered_op_cf, 2),
                    levered_operating_cash_flow=round(levered_op_cf, 2),
                    terminal_salvage_inflow=round(terminal_salvage, 2),
                    terminal_deposit_return=round(terminal_deposit, 2),
                    terminal_decommissioning_outflow=round(terminal_decomm, 2),
                    terminal_loan_payoff=round(terminal_loan_payoff, 2),
                    net_unlevered_cash_flow=round(net_unlevered, 2),
                    net_levered_cash_flow=round(net_levered, 2),
                    cumulative_unlevered_cash_flow=round(cum_unlevered, 2),
                    cumulative_levered_cash_flow=round(cum_levered, 2),
                    cumulative_discounted_unlevered_cf=round(cum_disc_unlevered, 2),
                    cumulative_discounted_levered_cf=round(cum_disc_levered, 2),
                )
            )

        # 5. Valuation & Return Metrics
        unlevered_npv = compute_npv(unlevered_cfs, discount_rate)
        levered_npv = compute_npv(levered_cfs, discount_rate)
        unlevered_irr = compute_irr(unlevered_cfs)
        levered_irr = compute_irr(levered_cfs)

        simple_payback = compute_payback(
            levered_cfs, annual_discount_rate=0.0, horizon_months=horizon
        )
        discounted_payback = compute_payback(
            levered_cfs, annual_discount_rate=discount_rate, horizon_months=horizon
        )

        avg_revenue = sum(it.gross_revenue for it in schedule) / max(1, horizon)
        avg_ebitda = sum(it.ebitda for it in schedule) / max(1, horizon)
        avg_ebitda_margin = avg_ebitda / avg_revenue if avg_revenue > 0 else 0.0
        avg_net_income = sum(it.net_income for it in schedule) / max(1, horizon)
        avg_net_margin = avg_net_income / avg_revenue if avg_revenue > 0 else 0.0

        # Breakeven analysis on mature post-conversion store
        base_monthly_cycles = 0.0
        base_mature_gross_revenue = 0.0
        base_variable_water_cost = 0.0
        base_variable_elec_cost = 0.0
        base_variable_gas_cost = 0.0
        base_variable_detergent_cost = 0.0
        base_monthly_machine_maint = 0.0

        for item in format_spec.machine_mix.items:
            turns_day = min(
                item.machine_model.max_turns_per_day,
                item.effective_turns_per_day * net_demand_factor,
            )
            cycles_month = turns_day * item.quantity * days_in_month
            base_monthly_cycles += cycles_month
            base_mature_gross_revenue += cycles_month * item.effective_price_per_cycle
            base_variable_water_cost += (
                cycles_month
                * item.machine_model.water_liters_per_cycle
                * format_spec.utilities_spec.water_rate_per_liter
            )
            base_variable_elec_cost += (
                cycles_month
                * item.machine_model.electricity_kwh_per_cycle
                * format_spec.utilities_spec.electricity_rate_per_kwh
            )
            base_variable_gas_cost += (
                cycles_month
                * item.machine_model.gas_kg_per_cycle
                * format_spec.utilities_spec.gas_rate_per_kg
            )
            base_variable_detergent_cost += (
                cycles_month * item.machine_model.detergent_cost_per_cycle
            )
            base_monthly_machine_maint += (
                item.quantity * item.machine_model.monthly_maintenance_per_unit
            )

        fixed_opex = (
            base_rent
            + format_spec.utilities_spec.base_monthly_meter_and_telecom
            + format_spec.maintenance_spec.preventative_contract_monthly_base
            + base_monthly_machine_maint
            + (params.insurance_annual_cost / 12.0)
            + params.cleaning_monthly_cost
            + params.telemetry_iot_monthly_fee
            + sum(asset.total_monthly_operating_cost for asset in format_spec.capital_assets)
        )
        avg_cycle_price = (
            base_mature_gross_revenue / base_monthly_cycles if base_monthly_cycles > 0 else 100.0
        )
        avg_var_cost_per_cycle = (
            (
                base_variable_water_cost
                + base_variable_elec_cost
                + base_variable_gas_cost
                + base_variable_detergent_cost
            )
            / base_monthly_cycles
            if base_monthly_cycles > 0
            else 20.0
        )
        unit_contribution_margin = (
            avg_cycle_price
            * (
                1.0
                - params.royalty_revenue_pct
                - format_spec.maintenance_spec.variable_repair_reserve_ratio
            )
            - avg_var_cost_per_cycle
        )

        be_cycles = (
            (fixed_opex + monthly_pmt) / unit_contribution_margin
            if unit_contribution_margin > 0
            else 0.0
        )
        breakeven_revenue = be_cycles * avg_cycle_price
        total_machines = max(1, format_spec.machine_mix.total_machines)
        breakeven_turns_day = be_cycles / (total_machines * days_in_month)
        max_capacity_cycles = (
            sum(
                it.quantity * it.machine_model.max_turns_per_day
                for it in format_spec.machine_mix.items
            )
            * days_in_month
        )
        breakeven_capacity_util = (
            be_cycles / max_capacity_cycles if max_capacity_cycles > 0 else 0.0
        )

        min_dscr = min(dscr_values) if dscr_values else None
        avg_dscr = sum(dscr_values) / len(dscr_values) if dscr_values else None

        avg_annual_ebit = (sum(it.ebit for it in schedule) / max(1, horizon)) * 12.0
        tax_rate = format_spec.tax_spec.corporate_tax_rate
        roic = (
            (avg_annual_ebit * (1.0 - tax_rate)) / total_initial_cash_outlay
            if total_initial_cash_outlay > 0
            else 0.0
        )

        avg_annual_levered_cf = (
            sum(it.net_levered_cash_flow for it in schedule) / max(1, horizon)
        ) * 12.0
        cash_on_cash = avg_annual_levered_cf / equity_investment if equity_investment > 0 else 0.0
        profitability_index = (
            (levered_npv + equity_investment) / equity_investment if equity_investment > 0 else 0.0
        )

        summary = FinancialMetricsSummary(
            horizon_months=horizon,
            annual_discount_rate=discount_rate,
            total_initial_capex=round(total_initial_capex, 2),
            total_initial_cash_outlay=round(total_initial_cash_outlay, 2),
            equity_investment=round(equity_investment, 2),
            debt_financed=round(debt_financed, 2),
            unlevered_npv=round(unlevered_npv, 2),
            levered_npv=round(levered_npv, 2),
            unlevered_irr=round(unlevered_irr, 4) if unlevered_irr is not None else None,
            levered_irr=round(levered_irr, 4) if levered_irr is not None else None,
            simple_payback=simple_payback,
            discounted_payback=discounted_payback,
            average_monthly_revenue=round(avg_revenue, 2),
            average_monthly_ebitda=round(avg_ebitda, 2),
            average_ebitda_margin=round(avg_ebitda_margin, 4),
            average_monthly_net_income=round(avg_net_income, 2),
            average_net_margin=round(avg_net_margin, 4),
            total_cumulative_levered_cash_flow=round(cum_levered, 2),
            total_cumulative_unlevered_cash_flow=round(cum_unlevered, 2),
            breakeven_monthly_revenue=round(breakeven_revenue, 2),
            breakeven_turns_per_day=round(breakeven_turns_day, 2),
            breakeven_capacity_utilization=round(breakeven_capacity_util, 4),
            min_dscr=round(min_dscr, 2) if min_dscr is not None else None,
            average_dscr=round(avg_dscr, 2) if avg_dscr is not None else None,
            roic_annualized=round(roic, 4),
            cash_on_cash_return_annualized=round(cash_on_cash, 4),
            profitability_index=round(profitability_index, 4),
        )

        base_decision = self._evaluate_decision(summary)
        if conv_input.data_provenance == "SIMULATED":
            decision = DecisionAssessment(
                recommendation=base_decision.recommendation,
                confidence_score=base_decision.confidence_score,
                reasons=(
                    *base_decision.reasons,
                    "Validated on SIMULATED inputs only; real-data and live business acceptance remain pending.",
                ),
                risk_flags=(*base_decision.risk_flags, "SIMULATED_INPUTS_ONLY"),
            )
        else:
            decision = base_decision

        y1_end = min(13, len(unlevered_cfs))
        year1_unlevered = round(sum(unlevered_cfs[1:y1_end]), 2)
        year1_levered = round(sum(levered_cfs[1:y1_end]), 2)

        return ConversionSimulationResult(
            store_id=conv_input.store_id,
            tenant_id=conv_input.tenant_id,
            event_id=conv_input.event_id,
            from_format_code=conv_input.from_format_code,
            to_format_code=format_spec.format_code,
            is_fully_quantified=True,
            unquantified_fields=(),
            remodeling_capex=round(remodeling_capex, 2),
            residual_value=round(residual_value, 2),
            disposal_cost=round(disposal_cost, 2),
            net_capex=round(exact_net_capex, 2),
            downtime_days=conv_input.downtime_days,
            daily_baseline_revenue=round(daily_baseline_revenue, 2),
            downtime_loss=round(daily_baseline_revenue * conv_input.downtime_days, 2),
            ramp_months=ramp_months,
            ramp_curve_id=conv_input.ramp_curve_id,
            data_provenance=conv_input.data_provenance,
            metrics=summary,
            decision=decision,
            monthly_schedule=tuple(schedule),
            monthly_downtime_losses=tuple(monthly_downtime_losses),
            unlevered_cash_flows=tuple(unlevered_cfs),
            levered_cash_flows=tuple(levered_cfs),
            year1_net_unlevered_cash_flow=year1_unlevered,
            year1_net_levered_cash_flow=year1_levered,
            simulation_input=conv_input,
        )

    def _evaluate_decision(self, metrics: FinancialMetricsSummary) -> DecisionAssessment:
        reasons: list[str] = []
        risk_flags: list[str] = []

        is_payback_censored = metrics.simple_payback.is_censored
        payback_months = (
            metrics.simple_payback.payback_months
            if metrics.simple_payback.payback_months is not None
            else 999.0
        )

        if is_payback_censored:
            risk_flags.append(
                f"Payback is censored ({metrics.simple_payback.censoring_type.value})"
            )

        if metrics.levered_npv < 0:
            risk_flags.append(f"Negative Levered NPV ({metrics.levered_npv:,.0f} TWD)")

        if metrics.min_dscr is not None and metrics.min_dscr < 1.15:
            risk_flags.append(
                f"Tight debt service coverage (min DSCR {metrics.min_dscr:.2f} < 1.15)"
            )

        if metrics.average_ebitda_margin < 0.25:
            risk_flags.append(
                f"Low EBITDA margin ({metrics.average_ebitda_margin * 100:.1f}% < 25%)"
            )

        if (
            not is_payback_censored
            and payback_months <= 36.0
            and metrics.levered_npv > 0
            and (metrics.levered_irr is not None and metrics.levered_irr >= 0.12)
            and (metrics.min_dscr is None or metrics.min_dscr >= 1.20)
        ):
            rec = EconomicsDecision.GO
            confidence = 0.90
            reasons.append(
                f"Strong unit economics with {payback_months:.1f} months payback and positive NPV."
            )
            reasons.append(f"Robust annualized levered IRR of {metrics.levered_irr * 100:.1f}%.")
        elif (
            not is_payback_censored
            and payback_months <= 48.0
            and metrics.levered_npv > 0
            and (metrics.levered_irr is not None and metrics.levered_irr >= 0.07)
        ):
            rec = EconomicsDecision.CONDITIONAL_GO
            confidence = 0.75
            reasons.append(
                f"Viable economics with {payback_months:.1f} months payback. Monitor initial ramp."
            )
        elif is_payback_censored or metrics.levered_npv < -200_000.0 or payback_months > 72.0:
            rec = EconomicsDecision.REJECT
            confidence = 0.85
            reasons.append(
                "Projected returns fail hurdle threshold or payback period exceeds economic ceiling."
            )
        else:
            rec = EconomicsDecision.INVESTIGATE
            confidence = 0.60
            reasons.append(
                "Marginal economics; investigate rent concession or alternative machine layout."
            )

        return DecisionAssessment(
            recommendation=rec,
            confidence_score=confidence,
            reasons=tuple(reasons),
            risk_flags=tuple(risk_flags),
        )
