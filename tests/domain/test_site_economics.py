"""Domain unit & contract tests for ODayPlus Site Economics Simulator.

Verifies acceptance criteria for ODP-ECONOMICS-001:
1. Version machine mix, CAPEX, fitout, utilities, maintenance, financing, tax, and residual value.
2. Compute monthly cash flow, NPV, IRR, and censored payback outcomes.
3. Conforms to odayplus.site-economics.v1 contract and integrates with emgi.site-market-context.v1.
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace

import pytest

from modules.site_economics import (
    CONTRACT_ID,
    CONTRACT_VERSION,
    CensoringType,
    EconomicsDecision,
    FinancingSpec,
    FitoutSpec,
    InMemorySiteEconomicsRepository,
    MachineClass,
    MachineMixItem,
    MachineMixSpec,
    MachineModelSpec,
    MaintenanceSpec,
    RampCurveSpec,
    ResidualValueSpec,
    SeasonalitySpec,
    SimulationInput,
    SimulationOverrides,
    SiteEconomicsDocument,
    SiteEconomicsService,
    SiteEconomicsSimulator,
    SiteOperatingParameters,
    TargetFormatRegistry,
    TargetFormatSpec,
    TaxSpec,
    UtilitiesCostSpec,
    compute_irr,
    compute_npv,
    compute_payback,
    compute_pmt,
    validate_site_economics_document,
)
from modules.site_economics.domain.formats import (
    DRYER_STACK_15KG_V1,
    VENDING_DETERGENT_SMART_V1,
    WASHER_LARGE_20KG_V1,
    build_accepted_g2_v2,
    build_default_g2_standard_v1,
)
from tests.site_economics_fixtures import (
    legacy_arithmetic_format,
    synthetic_g2_format,
    synthetic_g2_registry,
)


def test_original_g2_mixed_catalog_cannot_generate_new_financial_results():
    original = build_default_g2_standard_v1()
    assert original.machine_mix.machine_counts_by_class == {
        "WASHER": 5, "DRYER": 4, "COMBO": 1, "VENDING": 1,
    }
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsSimulator().simulate(SimulationInput(
            format_spec=original,
            operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25),
        ))


@pytest.mark.parametrize("area", [16.0, 25.0, 50.0])
def test_default_oday_target_never_substitutes_another_store_format(area):
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsService().evaluate_site("synthetic-g2-target", area, 0)


@pytest.mark.parametrize("kind", ["quantity", "washer", "same_capacity", "same_model", "nonfinite", "bool_quantity", "known_model_retyped"])
def test_explicit_g2_must_have_three_distinct_large_and_three_medium_combos(kind):
    spec = synthetic_g2_format()
    large, medium = spec.machine_mix.items
    if kind == "quantity":
        large = replace(large, quantity=2)
    elif kind == "washer":
        large = replace(large, machine_model=replace(large.machine_model, machine_class=MachineClass.WASHER))
    elif kind == "same_capacity":
        large = replace(large, machine_model=replace(large.machine_model, capacity_kg=medium.machine_model.capacity_kg))
    elif kind == "same_model":
        large = replace(large, machine_model=replace(large.machine_model, model_id=medium.machine_model.model_id))
    elif kind == "nonfinite":
        large = replace(large, machine_model=replace(large.machine_model, base_cycle_price=float("nan")))
    elif kind == "bool_quantity":
        large = replace(large, quantity=True)
    else:
        large = replace(large, machine_model=replace(large.machine_model, model_id=WASHER_LARGE_20KG_V1.model_id))
    bad = replace(spec, machine_mix=replace(spec.machine_mix, items=(large, medium)))
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsSimulator().simulate(SimulationInput(
            format_spec=bad,
            operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25),
        ))


def test_registered_format_version_cannot_be_replaced_with_different_financial_facts():
    registry = synthetic_g2_registry()
    spec = synthetic_g2_format()
    registry.register(spec)
    with pytest.raises(ValueError, match="TARGET_FORMAT_IMMUTABLE_VERSION"):
        registry.register(replace(spec, machine_mix=replace(spec.machine_mix,
            installation_and_delivery_fee=0)))
    assert registry.get("ODAY_G2") == spec


@pytest.mark.parametrize("field,value", [("quantity", "3"), ("quantity", 3.5),
    ("capacity_kg", True), ("unit_capex", "100"), ("base_cycle_price", False)])
def test_g2_deserialization_does_not_repair_nonmeasurements_into_valid_configuration(field, value):
    raw = synthetic_g2_format().to_dict()
    item = raw["machine_mix"]["items"][0]
    if field == "quantity":
        item[field] = value
    else:
        item["machine_model"][field] = value
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsSimulator().simulate(SimulationInput(
            format_spec=TargetFormatSpec.from_dict(raw),
            operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25),
        ))


@pytest.mark.parametrize("area", [16.0, 25.0, 50.0])
@pytest.mark.parametrize("entry", ["direct", "market_context"])
def test_explicit_six_combo_g2_runs_all_scenarios_without_area_based_format_substitution(area, entry):
    from modules.site_economics.application.context_inputs import content_sha256

    registry = synthetic_g2_registry()
    expected = registry.get("ODAY_G2")
    inputs = []

    class ObserveActualSimulator(SiteEconomicsSimulator):
        def simulate(self, value):
            inputs.append(value)
            return super().simulate(value)

    service = SiteEconomicsService(registry=registry, simulator=ObserveActualSimulator())
    if entry == "direct":
        document = service.evaluate_site("synthetic-g2", area, 0)
    else:
        context = {"context_id": "synthetic-g2-context", "identity": {"site_id": "synthetic-g2"},
            "listing": {"status": "available", "average_area_ping": area, "median_asking_rent_per_ping": 0},
            "demand": {"status": "available", "total_population": 15000, "density_per_sq_km": 8000},
            "competitor": {"status": "available", "active_competitors": 0, "competitor_density_per_sq_km": 0}}
        document = service.evaluate_site_market_context(context)
    assert document.format_code == "ODAY_G2"
    assert document.format_version == expected.format_version == "2.0.0-engineering"
    assert document.assumptions.area_ping == area
    assert document.metadata["target_format_snapshot"] == expected.to_dict()
    assert document.metadata["target_format_sha256"] == content_sha256(expected.to_dict())
    assert document.metadata["format_configuration_policy"] == "oday-g2-six-combo-v1"
    assert document.metadata["production_admission"] == "not_established_by_simulation"
    assert inputs and all(value.format_spec == expected for value in inputs)
    assert expected.machine_mix.machine_counts_by_class == {"COMBO": 6}
    assert sorted(item.quantity for item in expected.machine_mix.items) == [3, 3]
    assert len({item.machine_model.capacity_kg for item in expected.machine_mix.items}) == 2
    assert len(document.monthly_schedule) == 60
    assert set(document.scenarios) == {"base", "optimistic", "pessimistic", "stress_test"}
    validate_site_economics_document(document)
    assert SiteEconomicsDocument.from_dict(document.to_dict()).metadata == document.metadata


def test_retained_mixed_v1_roundtrip_remains_readable_without_new_calculation_authority():
    retained = build_default_g2_standard_v1()
    restored = TargetFormatSpec.from_dict(retained.to_dict())
    assert restored == retained
    assert TargetFormatRegistry().get("ODAY_G2", "1.0.0") == retained
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsService().evaluate_site("synthetic-retained", 25, 0,
            format_code="ODAY_G2", format_version="1.0.0")


def test_new_six_combo_payload_cannot_reuse_the_retained_mixed_g2_version():
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsSimulator().simulate(SimulationInput(
            format_spec=replace(synthetic_g2_format(), format_version="1.0.0"),
            operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25)))


def test_accepted_default_roundtrips_through_original_registry_without_inventing_inputs():
    import json

    from modules.site_economics.application.context_inputs import content_sha256

    registry = TargetFormatRegistry()
    spec = registry.get("ODAY_G2", "2.0.0")
    # The original immutable snapshot and zero-argument factory never change.
    assert spec == build_accepted_g2_v2() and spec.format_version == "2.0.0"
    assert content_sha256(spec.to_dict()) == (
        "ba663edcf8fd65a4e1bb3f9ad2b18ec7b8fed0503527f9901e119a5602d2f877")
    raw = json.loads(json.dumps(spec.to_dict(), allow_nan=False))
    restored = TargetFormatSpec.from_dict(raw)
    registry.register(restored)
    assert registry.get("ODAY_G2", spec.format_version) == restored == spec
    assert restored is not spec
    assert restored.machine_mix is not spec.machine_mix
    assert spec.format_version != "1.0.0"
    assert spec.machine_mix.machine_counts_by_class == {"COMBO": 6}
    for item, kg, cost, price in zip(spec.machine_mix.items,
                                   (27, 17), (730000, 630000), (150, 120), strict=True):
        model = item.machine_model
        assert item.quantity == 3
        assert (model.capacity_kg, model.unit_capex, model.base_cycle_price) == (kg, cost, price)
        assert model.cycle_minutes == 55
        assert model.max_turns_per_day == pytest.approx(1440 / 55)
        assert model.useful_life_months == 60 and model.residual_value_ratio == 0
        for field in ("baseline_turns_per_day", "water_liters_per_cycle", "electricity_kwh_per_cycle",
                      "gas_kg_per_cycle", "detergent_cost_per_cycle", "monthly_maintenance_per_unit"):
            assert getattr(model, field) is None
            assert raw["machine_mix"]["items"][spec.machine_mix.items.index(item)]["machine_model"][field] is None
    assert spec.daily_operating_hours == 24
    assert spec.machine_mix.installation_and_delivery_fee == 0
    assert spec.machine_mix.total_equipment_capex == 4_080_000
    assert {asset.asset_kind.value: asset.total_capex for asset in spec.capital_assets} == {
        "PAYMENT_SYSTEM": 100000, "KIOSK": 160000, "VENDING": 40000,
        "CAMERA_SYSTEM": 29122, "FURNITURE": 21633}
    assert all(asset.useful_life_months == 60 and asset.residual_value_ratio == 0
               and asset.monthly_fixed_operating_cost is None
               and asset.total_monthly_operating_cost is None for asset in spec.capital_assets)
    assert spec.fitout_spec.fitout_useful_life_months == 60
    assert spec.fitout_spec.compute_total_fitout(0) == spec.fitout_spec.compute_total_fitout(99) == 915245
    assert spec.total_equipment_capex + spec.fitout_spec.compute_total_fitout(0) == 5_346_000
    assert spec.package_total_untaxed == 5_546_000 == 5_346_000 + spec.unallocated_package_cost
    for key in ("target_area_ping_min", "target_area_ping_max", "recommended_area_ping",
                "utilities_spec", "maintenance_spec", "financing_spec", "tax_spec",
                "residual_spec", "ramp_spec", "seasonality_spec"):
        assert getattr(spec, key) is None and raw[key] is None
    for detail in ("水電300000→249612", "土木250000→208010", "風管100000→83204",
                   "天然氣／避雷350000→291215", "招牌／SI100000→83204",
                   "監視系統35000→29122", "家具備品26000→21633"):
        assert detail in spec.description
    raw["capital_assets"][0]["unit_capex"] += 1
    assert registry.get("ODAY_G2", "2.0.0") == spec
    with pytest.raises(ValueError, match="declared package must conserve"):
        TargetFormatSpec.from_dict(raw)
    for changed in (replace(spec, description="changed source"),
                    replace(spec, daily_operating_hours=23)):
        with pytest.raises(ValueError, match="TARGET_FORMAT_IMMUTABLE_VERSION"):
            registry.register(changed)
    historical = build_default_g2_standard_v1()
    assert registry.get("ODAY_G2", "1.0.0").to_dict() == historical.to_dict()
    assert not {"package_total_untaxed", "unallocated_package_cost", "daily_operating_hours"}.intersection(historical.to_dict())
    assert all("cycle_minutes" not in item["machine_model"] for item in historical.to_dict()["machine_mix"]["items"])


def test_accepted_fitout_zero_residual_is_versioned_partial_policy_not_a_relabel():
    import json

    registry = TargetFormatRegistry()
    original = registry.get("ODAY_G2", "2.0.0")
    current = registry.get("ODAY_G2")
    assert current == registry.get("ODAY_G2", "2.1.0") == build_accepted_g2_v2("2.1.0")
    assert current.format_version == "2.1.0"
    # Only the version, typed residual policy and its source note change.
    assert replace(current, format_version="2.0.0", residual_spec=None,
                   description=original.description) == original
    assert current.description.startswith(original.description)
    assert "G2-FITOUT-INFRASTRUCTURE-DEPRECIATION-BASIS-USER-013" in current.description
    assert current.package_total_untaxed == 5_546_000 == 5_346_000 + current.unallocated_package_cost
    assert current.fitout_spec.compute_total_fitout(0) == 915245
    assert current.fitout_spec.fitout_useful_life_months == 60
    residual = current.residual_spec
    assert residual.fitout_salvage_ratio == 0 and type(residual.fitout_salvage_ratio) is float
    for field in ("equipment_salvage_ratio", "recover_lease_deposit",
                  "decommissioning_and_reinstatement_cost"):
        assert getattr(residual, field) is None
    raw = json.loads(json.dumps(current.to_dict(), allow_nan=False))
    assert raw["residual_spec"] == {"spec_id": "RES-G2-ACCEPTED-V2", "version": "2.1.0",
        "equipment_salvage_ratio": None, "fitout_salvage_ratio": 0.0,
        "recover_lease_deposit": None, "decommissioning_and_reinstatement_cost": None}
    restored = TargetFormatSpec.from_dict(raw)
    # Known 0 stays 0; unknown stays None (never a default or bool(None) -> False).
    assert restored == current and restored.to_dict() == raw
    assert restored.residual_spec.recover_lease_deposit is None
    assert restored.residual_spec.fitout_salvage_ratio == 0
    for field in ("utilities_spec", "maintenance_spec", "financing_spec", "tax_spec",
                  "ramp_spec", "seasonality_spec"):
        assert raw[field] is None
    registry.register(restored)
    with pytest.raises(ValueError, match="TARGET_FORMAT_IMMUTABLE_VERSION"):
        registry.register(replace(current, residual_spec=replace(residual, fitout_salvage_ratio=0.1)))
    with pytest.raises(ValueError, match="TARGET_FORMAT_IMMUTABLE_VERSION"):
        registry.register(replace(original, residual_spec=residual))
    with pytest.raises(ValueError, match="TARGET_FORMAT_VERSION_UNKNOWN"):
        build_accepted_g2_v2("2.2.0")
    # A declared package must still state every residual key, known or unknown.
    for field in raw["residual_spec"]:
        incomplete = json.loads(json.dumps(raw))
        del incomplete["residual_spec"][field]
        with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
            TargetFormatSpec.from_dict(incomplete)
    # Generic omitted keys keep the legacy complete defaults.
    assert ResidualValueSpec.from_dict({"spec_id": "R", "version": "1"}) == ResidualValueSpec(
        spec_id="R", version="1", equipment_salvage_ratio=0.12, fitout_salvage_ratio=0.0,
        recover_lease_deposit=True, decommissioning_and_reinstatement_cost=60_000.0)


@pytest.mark.parametrize("version", ["2.0.0", "2.1.0"])
@pytest.mark.parametrize("entry", ["direct", "market_context", "simulator"])
@pytest.mark.parametrize("insurance", [None, 0, 3456.25])
@pytest.mark.parametrize("capex", [None, 0, 5546000])
def test_accepted_default_is_refused_at_each_original_entry_even_with_overrides(entry, insurance, capex, version):
    from unittest.mock import Mock

    spec = TargetFormatRegistry().get("ODAY_G2", version)
    untouched = spec.to_dict()
    simulator = Mock(spec=SiteEconomicsSimulator)
    service = SiteEconomicsService(simulator=simulator)
    overrides = SimulationOverrides(format_version=version, insurance_annual_cost=insurance,
        custom_equipment_capex=capex, custom_fitout_capex=capex)
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        if entry == "direct":
            service.evaluate_site("accepted-g2", 25, 0, overrides=overrides)
        elif entry == "market_context":
            service.evaluate_site_market_context({"context_id": "accepted-g2-context",
                "identity": {"site_id": "accepted-g2"},
                "listing": {"average_area_ping": 25, "median_asking_rent_per_ping": 0},
                "demand": {"total_population": 15000, "density_per_sq_km": 8000},
                "competitor": {"active_competitors": 0, "competitor_density_per_sq_km": 0}},
                overrides=overrides)
        else:
            SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
                operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25,
                    **({"insurance_annual_cost": insurance} if insurance is not None else {})),
                custom_equipment_capex=capex, custom_fitout_capex=capex))
    simulator.simulate.assert_not_called()
    assert spec.to_dict() == untouched


@pytest.mark.parametrize("field", ["utilities_spec", "maintenance_spec", "financing_spec", "tax_spec",
    "residual_spec", "ramp_spec", "seasonality_spec", "target_area_ping_min",
    "target_area_ping_max", "recommended_area_ping", "baseline_turns_per_day",
    "water_liters_per_cycle", "electricity_kwh_per_cycle", "gas_kg_per_cycle",
    "detergent_cost_per_cycle", "monthly_maintenance_per_unit", "monthly_fixed_operating_cost",
    "equipment_salvage_ratio", "fitout_salvage_ratio", "recover_lease_deposit",
    "decommissioning_and_reinstatement_cost"])
def test_each_required_unknown_independently_refuses_a_complete_engineering_g2(field):
    spec = _capital_asset_format()
    if field == "monthly_fixed_operating_cost":
        spec = replace(spec, capital_assets=(replace(spec.capital_assets[0], **{field: None}),))
    elif field in spec.residual_spec.to_dict():
        spec = replace(spec, residual_spec=replace(spec.residual_spec, **{field: None}))
    elif field in spec.machine_mix.items[0].machine_model.to_dict():
        first, second = spec.machine_mix.items
        first = replace(first, machine_model=replace(first.machine_model, **{field: None}))
        spec = replace(spec, machine_mix=replace(spec.machine_mix, items=(first, second)))
    else:
        spec = replace(spec, **{field: None})
    spec = TargetFormatSpec.from_dict(spec.to_dict())
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
            operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25),
            custom_equipment_capex=9999999, custom_fitout_capex=0))


@pytest.mark.parametrize("generic", [False, True])
def test_package_semantics_are_optional_but_conserved_and_unallocated_cost_blocks_calculation(generic):
    spec = _capital_asset_format()
    spec = replace(spec, fitout_spec=replace(spec.fitout_spec, cost_per_ping=0))
    if generic:
        spec = replace(spec, format_code="EXPLICIT_GENERIC")
    total = spec.total_equipment_capex + spec.fitout_spec.compute_total_fitout(0)
    declared = replace(spec, package_total_untaxed=total, unallocated_package_cost=0)
    declared = TargetFormatSpec.from_dict(declared.to_dict())
    params = SiteOperatingParameters(monthly_base_rent=1234, area_ping=25)
    def run(value):
        return SiteEconomicsSimulator().simulate(SimulationInput(format_spec=value, operating_params=params))
    ordinary, packaged = run(spec), run(declared)
    assert ordinary.metrics == packaged.metrics
    assert ordinary.monthly_schedule == packaged.monthly_schedule
    assert packaged.metrics.total_initial_cash_outlay == total + params.lease_deposit_amount + params.pre_opening_working_capital
    for changes in ({"package_total_untaxed": total + 1}, {"unallocated_package_cost": None},
                    {"package_total_untaxed": None}, {"unallocated_package_cost": -1}):
        with pytest.raises(ValueError, match="declared package must conserve"):
            replace(declared, **changes)
    unresolved = replace(declared, package_total_untaxed=total + 200000, unallocated_package_cost=200000)
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        run(unresolved)


@pytest.mark.parametrize("field,value", [("package_total_untaxed", "5546000"),
    ("unallocated_package_cost", True), ("daily_operating_hours", "24"),
    ("recommended_area_ping", False), ("format_version", 2), ("quantity", 3.5),
    ("model_id", "  invalid"), ("cycle_minutes", "55"), ("baseline_turns_per_day", "7"),
    ("water_liters_per_cycle", False), ("gas_kg_per_cycle", float("nan")),
    ("unit_capex", None), ("useful_life_months", 60.5), ("base_cycle_price", float("inf")),
    ("residual:fitout_salvage_ratio", "0"), ("residual:fitout_salvage_ratio", True),
    ("residual:equipment_salvage_ratio", float("nan")), ("residual:recover_lease_deposit", 0),
    ("residual:decommissioning_and_reinstatement_cost", "0"), ("residual:spec_id", None)])
def test_partial_g2_unknown_support_never_coerces_malformed_known_values(field, value):
    raw = TargetFormatRegistry().get("ODAY_G2").to_dict()
    assert raw["format_version"] == "2.1.0"
    if field.startswith("residual:"):
        raw["residual_spec"][field.removeprefix("residual:")] = value
    elif field in raw:
        raw[field] = value
    elif field == "quantity":
        raw["machine_mix"]["items"][0][field] = value
    else:
        raw["machine_mix"]["items"][0]["machine_model"][field] = value
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        TargetFormatSpec.from_dict(raw)


@pytest.mark.parametrize("entry", ["direct", "market_context", "simulator"])
@pytest.mark.parametrize("format_code", ["ODAY_G3_COMPACT", "ENGINEERING_MIXED"])
@pytest.mark.parametrize("missing", ["unallocated_package_cost", "monthly_fixed_operating_cost",
    "utilities_spec", "maintenance_spec", "financing_spec", "tax_spec", "residual_spec",
    "ramp_spec", "seasonality_spec", "baseline_turns_per_day", "water_liters_per_cycle",
    "electricity_kwh_per_cycle", "gas_kg_per_cycle", "detergent_cost_per_cycle",
    "monthly_maintenance_per_unit", "equipment_salvage_ratio", "fitout_salvage_ratio",
    "recover_lease_deposit", "decommissioning_and_reinstatement_cost"])
def test_non_g2_unresolved_inputs_refuse_at_all_original_entries(entry, format_code, missing):
    from unittest.mock import Mock

    registry = synthetic_g2_registry()
    spec = registry.get(format_code)
    spec = replace(spec, format_version="2.0.0-engineering-incomplete")
    if missing == "unallocated_package_cost":
        spec = replace(spec, fitout_spec=replace(spec.fitout_spec, cost_per_ping=0))
        classified = spec.total_equipment_capex + spec.fitout_spec.compute_total_fitout(0)
        spec = replace(spec, package_total_untaxed=classified + 200000, unallocated_package_cost=200000)
        if format_code == "ODAY_G3_COMPACT":
            assert classified == 2705000 and spec.package_total_untaxed == 2905000
    elif missing == "monthly_fixed_operating_cost":
        from modules.site_economics import CapitalAssetSpec

        spec = replace(spec, capital_assets=(CapitalAssetSpec.from_dict(dict(
            _synthetic_capital_asset_payload(), monthly_fixed_operating_cost=None)),))
    elif missing in spec.residual_spec.to_dict():
        # Partial residual knowledge with every other input complete.
        spec = replace(spec, residual_spec=replace(spec.residual_spec, **{missing: None}))
    elif missing in spec.machine_mix.items[0].machine_model.to_dict():
        first, *rest = spec.machine_mix.items
        first = replace(first, machine_model=replace(first.machine_model, **{missing: None}))
        spec = replace(spec, machine_mix=replace(spec.machine_mix, items=(first, *rest)))
    else:
        spec = replace(spec, **{missing: None})
    spec = TargetFormatSpec.from_dict(spec.to_dict())
    registry.register(spec)
    assert registry.get(format_code) == spec
    simulator = Mock(spec=SiteEconomicsSimulator)
    service = SiteEconomicsService(registry=registry, simulator=simulator)
    overrides = SimulationOverrides(format_code=format_code, insurance_annual_cost=0,
        custom_equipment_capex=9999999, custom_fitout_capex=0, debt_ratio=0, annual_interest_rate=0)
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        if entry == "direct":
            service.evaluate_site("non-g2-incomplete", 25, 0, overrides=overrides)
        elif entry == "market_context":
            service.evaluate_site_market_context({"context_id": "non-g2-context",
                "identity": {"site_id": "non-g2-incomplete"},
                "listing": {"average_area_ping": 25, "median_asking_rent_per_ping": 0},
                "demand": {"total_population": 15000, "density_per_sq_km": 8000},
                "competitor": {"active_competitors": 0, "competitor_density_per_sq_km": 0}},
                overrides=overrides)
        else:
            SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
                operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25,
                    insurance_annual_cost=0), custom_equipment_capex=9999999,
                custom_fitout_capex=0, custom_debt_ratio=0, custom_interest_rate=0))
    simulator.simulate.assert_not_called()


@pytest.mark.parametrize("format_code", ["ODAY_G2", "ODAY_G3_COMPACT", "ENGINEERING_MIXED"])
def test_complete_declared_packages_preserve_all_original_entry_calculations(format_code):
    registry = synthetic_g2_registry()
    original = registry.get(format_code)
    original = replace(original, fitout_spec=replace(original.fitout_spec, cost_per_ping=0))
    if format_code != "ODAY_G2":
        # Area/cycle guidance is not an arithmetic input for generic formats.
        original = replace(original, target_area_ping_min=None, target_area_ping_max=None,
            recommended_area_ping=None)
    total = original.total_equipment_capex + original.fitout_spec.compute_total_fitout(0)
    declared = replace(original, format_version="3.0.0-engineering-package",
        package_total_untaxed=total, unallocated_package_cost=0)
    declared = TargetFormatSpec.from_dict(declared.to_dict())
    registry.register(declared)
    service = SiteEconomicsService(registry=registry)
    direct = service.evaluate_site("complete-package", 25, 0, format_code=format_code)
    context = service.evaluate_site_market_context({"context_id": "complete-package-context",
        "identity": {"site_id": "complete-package"},
        "listing": {"average_area_ping": 25, "median_asking_rent_per_ping": 0},
        "demand": {"total_population": 15000, "density_per_sq_km": 8000},
        "competitor": {"active_competitors": 0, "competitor_density_per_sq_km": 0}},
        overrides=SimulationOverrides(format_code=format_code))
    params = SiteOperatingParameters(monthly_base_rent=0, area_ping=25)
    ordinary = SiteEconomicsSimulator().simulate(SimulationInput(format_spec=original, operating_params=params))
    packaged = SiteEconomicsSimulator().simulate(SimulationInput(format_spec=declared, operating_params=params))
    assert ordinary.metrics == packaged.metrics == direct.metrics == context.metrics
    assert ordinary.monthly_schedule == packaged.monthly_schedule == direct.monthly_schedule == context.monthly_schedule
    assert packaged.metrics.total_initial_cash_outlay == total + params.lease_deposit_amount + params.pre_opening_working_capital
    for doc in (direct, context):
        validate_site_economics_document(doc)
        assert doc.metadata["target_format_snapshot"] == declared.to_dict()
        assert set(doc.scenarios) == {"base", "optimistic", "pessimistic", "stress_test"}


@pytest.mark.parametrize("policy", ["utilities_spec", "maintenance_spec", "financing_spec",
    "tax_spec", "residual_spec", "ramp_spec", "seasonality_spec"])
def test_partial_package_unknown_policy_cannot_inherit_legacy_defaults(policy):
    raw = TargetFormatRegistry().get("ODAY_G2", "2.0.0").to_dict()
    assert raw[policy] is None
    assert TargetFormatSpec.from_dict(raw).to_dict()[policy] is None
    raw[policy] = {"spec_id": "INCOMPLETE-POLICY", "version": "1.0.0"}
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        TargetFormatSpec.from_dict(raw)


@pytest.mark.parametrize("format_code", ["ODAY_G2", "ODAY_G3_COMPACT", "ENGINEERING_MIXED"])
@pytest.mark.parametrize("section", ["machine_mix", "machine_model", "fitout_spec", "utilities_spec",
    "maintenance_spec", "financing_spec", "tax_spec", "residual_spec", "ramp_spec", "seasonality_spec"])
def test_declared_package_requires_each_supplied_subspec_field(format_code, section):
    from copy import deepcopy

    spec = synthetic_g2_registry().get(format_code)
    spec = replace(spec, fitout_spec=replace(spec.fitout_spec, cost_per_ping=0))
    total = spec.total_equipment_capex + spec.fitout_spec.compute_total_fitout(0)
    raw = replace(spec, package_total_untaxed=total, unallocated_package_cost=0).to_dict()
    assert TargetFormatSpec.from_dict(raw).to_dict() == raw
    original = raw[section] if section != "machine_model" else raw["machine_mix"]["items"][0]["machine_model"]
    for field in original:
        if field.startswith("total_"):
            continue  # Serialized derived totals are not source inputs.
        incomplete = deepcopy(raw)
        target = incomplete[section] if section != "machine_model" else incomplete["machine_mix"]["items"][0]["machine_model"]
        del target[field]
        with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
            TargetFormatSpec.from_dict(incomplete)


@pytest.mark.parametrize("format_code", ["ODAY_G2", "ODAY_G3_COMPACT"])
@pytest.mark.parametrize("section,field,value", [("residual_spec", "recover_lease_deposit", "false"),
    ("utilities_spec", "water_rate_per_liter", "0.016"), ("financing_spec", "debt_ratio", True),
    ("financing_spec", "loan_term_months", 60.5), ("maintenance_spec", "per_machine_monthly_fee", float("nan")),
    ("ramp_spec", "monthly_multipliers", [float("inf")]), ("tax_spec", "corporate_tax_rate", None)])
def test_declared_package_policies_keep_raw_types_strict(format_code, section, field, value):
    spec = synthetic_g2_registry().get(format_code)
    spec = replace(spec, fitout_spec=replace(spec.fitout_spec, cost_per_ping=0))
    raw = replace(spec, package_total_untaxed=spec.total_equipment_capex + spec.fitout_spec.compute_total_fitout(0),
        unallocated_package_cost=0).to_dict()
    raw[section][field] = value
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        TargetFormatSpec.from_dict(raw)


def test_unknown_ancillary_charge_does_not_hide_overflow_in_other_known_charges():
    from modules.site_economics import CapitalAssetSpec

    asset = CapitalAssetSpec.from_dict(_synthetic_capital_asset_payload())
    unknown = replace(asset, asset_id="UNKNOWN", monthly_fixed_operating_cost=None)
    huge = replace(asset, quantity=1, monthly_fixed_operating_cost=1e308)
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        replace(synthetic_g2_format(), capital_assets=(unknown, huge, replace(huge, asset_id="SECOND")))


def test_machine_model_and_mix_versioning() -> None:
    washer = WASHER_LARGE_20KG_V1
    assert washer.model_id == "W-20KG-V1"
    assert washer.machine_class == MachineClass.WASHER
    assert washer.unit_capex == 280_000.0
    assert washer.residual_value_per_unit == 280_000.0 * 0.12

    mix_item = MachineMixItem(machine_model=washer, quantity=3)
    assert mix_item.total_capex == 840_000.0
    assert mix_item.total_residual_value == 840_000.0 * 0.12

    mix = MachineMixSpec(
        spec_id="MIX-TEST-V1",
        version="1.0.0",
        items=(
            MachineMixItem(machine_model=washer, quantity=3),
            MachineMixItem(machine_model=DRYER_STACK_15KG_V1, quantity=4),
        ),
        installation_and_delivery_fee=50_000.0,
    )
    assert mix.total_machines == 7
    assert mix.total_equipment_capex == (3 * 280_000.0 + 4 * 310_000.0) + 50_000.0
    assert mix.machine_counts_by_class == {"WASHER": 3, "DRYER": 4}

    # Serialization roundtrip
    d = mix.to_dict()
    mix_restored = MachineMixSpec.from_dict(d)
    assert mix_restored.spec_id == mix.spec_id
    assert mix_restored.total_machines == 7
    assert mix_restored.total_equipment_capex == mix.total_equipment_capex


def test_fitout_and_opex_specs_versioning() -> None:
    fitout = FitoutSpec(
        spec_id="FIT-TEST-V1",
        version="1.0.0",
        base_fitout_cost=600_000.0,
        cost_per_ping=30_000.0,
        plumbing_upgrade_cost=200_000.0,
        electrical_upgrade_cost=200_000.0,
        gas_piping_upgrade_cost=150_000.0,
        facade_signage_cost=100_000.0,
        telemetry_smart_hub_cost=50_000.0,
    )
    total_fitout_25_ping = fitout.compute_total_fitout(25.0)
    expected_fitout = (
        600_000.0 + (25.0 * 30_000.0) + 200_000.0 + 200_000.0 + 150_000.0 + 100_000.0 + 50_000.0
    )
    assert total_fitout_25_ping == expected_fitout

    util = UtilitiesCostSpec(spec_id="UTIL-TEST", version="1.0.0")
    assert util.electricity_rate_per_kwh > 0
    assert util.water_rate_per_liter > 0

    maint = MaintenanceSpec(spec_id="MAINT-TEST", version="1.0.0")
    assert maint.preventative_contract_monthly_base > 0

    fin = FinancingSpec(
        spec_id="FIN-TEST", version="1.0.0", debt_ratio=0.60, annual_interest_rate=0.035
    )
    assert fin.monthly_interest_rate == pytest.approx(0.035 / 12.0)

    tax = TaxSpec(spec_id="TAX-TEST", version="1.0.0", corporate_tax_rate=0.20)
    assert tax.corporate_tax_rate == 0.20

    res = ResidualValueSpec(spec_id="RES-TEST", version="1.0.0", equipment_salvage_ratio=0.12)
    assert res.recover_lease_deposit is True


def test_target_format_registry_and_resolution() -> None:
    reg = TargetFormatRegistry()
    codes = reg.list_codes()
    assert "ODAY_G2" in codes
    assert "ODAY_G3_COMPACT" in codes
    assert "ODAY_FLAGSHIP" in codes

    g2 = reg.get("ODAY_G2")
    assert g2.format_code == "ODAY_G2"
    assert g2.format_version == "2.1.0"
    assert reg.get("ODAY_G2", "2.0.0").residual_spec is None
    assert g2.recommended_area_ping is None
    assert g2.package_total_untaxed == 5_546_000

    # Test area-based recommendation
    best_small = reg.find_best_format_for_area(16.0)
    assert best_small.format_code == "ODAY_G3_COMPACT"

    best_medium = reg.find_best_format_for_area(26.0)
    assert best_medium.format_code == "ODAY_G2"

    best_large = reg.find_best_format_for_area(50.0)
    assert best_large.format_code == "ODAY_FLAGSHIP"

    # Custom format registration
    custom_spec = build_default_g2_standard_v1()
    custom_v2 = TargetFormatSpec(
        format_code="ODAY_G2",
        format_name="ODay G2 Revised",
        format_version="3.0.0",
        description="Upgraded 2.0 version",
        target_area_ping_min=20.0,
        target_area_ping_max=40.0,
        recommended_area_ping=28.0,
        machine_mix=custom_spec.machine_mix,
        fitout_spec=custom_spec.fitout_spec,
        utilities_spec=custom_spec.utilities_spec,
        maintenance_spec=custom_spec.maintenance_spec,
        financing_spec=custom_spec.financing_spec,
        tax_spec=custom_spec.tax_spec,
        residual_spec=custom_spec.residual_spec,
        ramp_spec=custom_spec.ramp_spec,
        seasonality_spec=custom_spec.seasonality_spec,
    )
    reg.register(custom_v2)
    latest_g2 = reg.get("ODAY_G2")
    assert latest_g2.format_version == "3.0.0"
    v1_g2 = reg.get("ODAY_G2", "1.0.0")
    assert v1_g2.format_version == "1.0.0"


def test_pmt_npv_irr_calculations() -> None:
    # 1. PMT check: ,000,000 at 3.6% annual interest for 60 months
    # Monthly rate = 0.003
    # PMT = 1,000,000 * 0.003 * (1.003^60) / (1.003^60 - 1) ~ 18,237.49
    pmt = compute_pmt(1_000_000.0, 0.036, 60)
    assert pmt == pytest.approx(18_237.49, rel=1e-3)

    # 2. NPV check
    # Outlay -100, then +55 at t=1, +55 at t=2 at 0% discount rate = +10
    assert compute_npv([-100.0, 55.0, 55.0], 0.0) == pytest.approx(10.0)

    # 3. IRR check: -100, +60, +60 -> monthly rate is ~13.066%, annualized is ~326%
    # With 12 periods of equal cash flows: -1200, then +110 each month for 12 months
    cfs = [-1200.0] + [110.0] * 12
    irr = compute_irr(cfs)
    assert irr is not None
    assert irr > 0.0

    # Non-convergent / all negative cash flows
    assert compute_irr([-100.0, -10.0, -10.0]) is None
    assert compute_irr([100.0, 10.0, 10.0]) is None


def test_censored_payback_outcomes() -> None:
    # 1. Normal Payback: -100 at t=0, +40 at t=1, +40 at t=2, +40 at t=3
    # Payback is at t = 2.5 months
    res_normal = compute_payback([-100.0, 40.0, 40.0, 40.0], horizon_months=12)
    assert res_normal.is_censored is False
    assert res_normal.censoring_type == CensoringType.NOT_CENSORED
    assert res_normal.payback_months == pytest.approx(2.5, abs=0.05)

    # 2. Right-Censored: -100 at t=0, +10 at t=1..t=5 (sum = 50 < 100)
    res_censored = compute_payback([-100.0, 10.0, 10.0, 10.0, 10.0, 10.0], horizon_months=5)
    assert res_censored.is_censored is True
    assert res_censored.censoring_type == CensoringType.RIGHT_CENSORED
    assert res_censored.payback_months is None
    assert "does not reach breakeven" in str(res_censored.censored_reason)

    # 3. Negative cash flow: -100 at t=0, -10 at t=1..t=5
    res_neg = compute_payback([-100.0, -10.0, -5.0, -2.0], horizon_months=3)
    assert res_neg.is_censored is True
    assert res_neg.censoring_type == CensoringType.NEGATIVE_CASH_FLOW
    assert res_neg.payback_months is None
    assert "negative or zero" in str(res_neg.censored_reason)


def test_full_site_economics_simulation_schedule() -> None:
    g2_format = legacy_arithmetic_format()
    operating = SiteOperatingParameters(
        monthly_base_rent=60_000.0,
        area_ping=25.0,
        lease_term_months=60,
        lease_deposit_months=2,
        rent_free_months=1,
    )

    sim_input = SimulationInput(
        format_spec=g2_format,
        operating_params=operating,
        horizon_months=60,
        annual_discount_rate=0.08,
    )

    simulator = SiteEconomicsSimulator()
    result = simulator.simulate(sim_input)

    # Verify Schedule Length
    assert len(result.monthly_schedule) == 60
    assert len(result.unlevered_cash_flows) == 61  # Month 0 + 60 months
    assert len(result.levered_cash_flows) == 61

    # Month 0 outlays
    total_outlay = result.metrics.total_initial_cash_outlay
    equity = result.metrics.equity_investment
    debt = result.metrics.debt_financed
    assert equity + debt == pytest.approx(total_outlay)
    assert result.unlevered_cash_flows[0] == -total_outlay
    assert result.levered_cash_flows[0] == -equity

    # Month 1 checks (Rent free period)
    m1 = result.monthly_schedule[0]
    assert m1.month == 1
    assert m1.rent_expense == 0.0
    assert m1.ramp_multiplier == 0.40
    assert m1.gross_revenue > 0

    # Month 2 checks (Rent starts)
    m2 = result.monthly_schedule[1]
    assert m2.rent_expense == 60_000.0

    # Terminal Month 60 checks
    m60 = result.monthly_schedule[59]
    assert m60.is_terminal is True
    assert m60.terminal_salvage_inflow > 0
    assert m60.terminal_deposit_return == 120_000.0  # 2 months deposit of 60k
    assert m60.terminal_decommissioning_outflow > 0

    # Returns metrics
    assert result.metrics.average_monthly_revenue > 100_000.0
    assert result.metrics.average_ebitda_margin > 0.30
    assert result.metrics.breakeven_monthly_revenue > 0
    assert result.metrics.breakeven_turns_per_day > 0
    assert result.metrics.levered_npv > 0
    assert result.metrics.levered_irr is not None
    assert result.metrics.levered_irr > 0.05
    assert result.metrics.simple_payback.is_censored is False
    assert result.metrics.simple_payback.payback_months is not None
    assert result.metrics.simple_payback.payback_months < 45.0

    # Decision Recommendation
    assert result.decision.recommendation in (
        EconomicsDecision.GO,
        EconomicsDecision.CONDITIONAL_GO,
    )
    assert result.decision.confidence_score >= 0.70


def test_service_evaluate_site_and_scenarios() -> None:
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    doc = service.evaluate_site(
        site_id="SITE-TAIPEI-001",
        area_ping=25.0,
        monthly_rent=65_000.0,
        tenant_id="tenant-tw-01",
        format_code="ODAY_G2",
    )

    assert doc.contract_id == CONTRACT_ID
    assert doc.contract_version == CONTRACT_VERSION
    assert doc.site_id == "SITE-TAIPEI-001"
    assert doc.format_code == "ODAY_G2"
    assert doc.metrics.horizon_months == 60

    # Check 4 scenario sensitivity branches
    assert "base" in doc.scenarios
    assert "optimistic" in doc.scenarios
    assert "pessimistic" in doc.scenarios
    assert "stress_test" in doc.scenarios

    base_scen = doc.scenarios["base"]
    opt_scen = doc.scenarios["optimistic"]
    pess_scen = doc.scenarios["pessimistic"]

    assert opt_scen.levered_npv >= base_scen.levered_npv
    assert pess_scen.levered_npv <= base_scen.levered_npv

    # Verify document validation
    validate_site_economics_document(doc)

    # Verify JSON roundtrip
    json_str = doc.to_json()
    doc_reloaded = SiteEconomicsDocument.from_json(json_str)
    assert doc_reloaded.site_id == doc.site_id
    assert doc_reloaded.digest == doc.digest
    assert doc_reloaded.metrics.levered_npv == doc.metrics.levered_npv


def test_service_evaluate_with_site_market_context() -> None:
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    # Mock / real emgi.site-market-context.v1 payload
    mock_market_context = {
        "context_id": "ctx-tw-tp-001",
        "identity": {
            "site_id": "SITE-TP-XINYI-101",
            "site_name": "Xinyi Anhe ODay Candidate",
            "primary_h3_index": "8928308280fffff",
            "latitude": 25.033,
            "longitude": 121.555,
            "h3_resolution": 9,
        },
        "listing": {
            "average_area_ping": 28.0,
            "median_asking_rent_per_ping": 2_400.0,
            "status": "available",
        },
        "demand": {
            "total_population": 22_000.0,
            "density_per_sq_km": 14_000.0,
            "status": "available",
        },
        "competitor": {
            "active_competitors": 2,
            "competitor_density_per_sq_km": 1.5,
            "status": "available",
        },
        "rent": {
            "median_rent_per_ping": 2_400.0,
            "status": "available",
        },
        "catchment": {
            "catchment_id": "cat-001",
            "status": "available",
        },
        "coverage": {
            "overall_readiness": "ready",
            "has_gaps": False,
        },
    }

    doc = service.evaluate_site_market_context(
        market_context=mock_market_context,
        tenant_id="tenant-tw-01",
        # This existing positive-NPV arithmetic control retains every original
        # price and mixed-machine number without calling that legacy mix G2.
        overrides=SimulationOverrides(format_code="ENGINEERING_MIXED"),
    )

    assert doc.site_id == "SITE-TP-XINYI-101"
    assert doc.source_market_context_id == "ctx-tw-tp-001"
    assert doc.assumptions.area_ping == 28.0
    assert doc.assumptions.monthly_base_rent == 28.0 * 2_400.0
    assert doc.assumptions.demand_multiplier > 1.0  # Population & density uplift
    assert doc.assumptions.competitor_discount > 0.0  # 2 competitors present

    assert doc.metrics.levered_npv > 0
    assert doc.decision.recommendation in (
        EconomicsDecision.GO,
        EconomicsDecision.CONDITIONAL_GO,
        EconomicsDecision.INVESTIGATE,
    )


def test_infeasible_extreme_rent_site_rejection() -> None:
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    # Extremely exorbitant rent (300,000 TWD / month for small 15 ping space)
    doc = service.evaluate_site(
        site_id="SITE-OVERPRICED-001",
        area_ping=15.0,
        monthly_rent=300_000.0,
        tenant_id="tenant-tw-01",
    )

    # Should have negative NPV, censored or very long payback, and REJECT recommendation
    assert doc.metrics.levered_npv < 0
    assert doc.decision.recommendation == EconomicsDecision.REJECT
    assert len(doc.decision.risk_flags) > 0


def test_repository_save_and_retrieve() -> None:
    repo = InMemorySiteEconomicsRepository()
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    doc1 = service.evaluate_site(
        site_id="SITE-REPO-001",
        area_ping=24.0,
        monthly_rent=50_000.0,
    )
    doc2 = service.evaluate_site(
        site_id="SITE-REPO-001",
        area_ping=24.0,
        monthly_rent=55_000.0,
    )

    repo.save(doc1)
    repo.save(doc2)

    by_id = repo.get_by_document_id(doc1.document_id)
    assert by_id is not None
    assert by_id.document_id == doc1.document_id

    latest = repo.get_latest_by_site_id("SITE-REPO-001")
    assert latest is not None
    assert latest.document_id == doc2.document_id

    history = repo.list_by_site_id("SITE-REPO-001")
    assert len(history) == 2


def test_zero_debt_and_full_debt_financing_edge_cases() -> None:
    simulator = SiteEconomicsSimulator()
    g2 = legacy_arithmetic_format()
    operating = SiteOperatingParameters(monthly_base_rent=50_000.0, area_ping=25.0)

    # 1. 100% Equity / 0% Debt
    sim_input_equity = SimulationInput(
        format_spec=g2,
        operating_params=operating,
        custom_debt_ratio=0.0,
    )
    res_equity = simulator.simulate(sim_input_equity)
    assert res_equity.metrics.debt_financed == 0.0
    assert res_equity.metrics.equity_investment == res_equity.metrics.total_initial_cash_outlay
    assert res_equity.metrics.min_dscr is None  # No debt service
    for item in res_equity.monthly_schedule:
        assert item.total_debt_service == 0.0
        assert item.loan_principal_payment == 0.0
        assert item.interest_expense == 0.0

    # 2. 0% Interest Rate Financing
    sim_input_zero_interest = SimulationInput(
        format_spec=g2,
        operating_params=operating,
        custom_debt_ratio=0.60,
        custom_interest_rate=0.0,
    )
    res_zero_int = simulator.simulate(sim_input_zero_interest)
    assert res_zero_int.metrics.debt_financed > 0
    for item in res_zero_int.monthly_schedule:
        assert item.interest_expense == 0.0
        if item.month <= 60:
            assert item.loan_principal_payment > 0


def test_tax_loss_carryforward_behavior() -> None:
    simulator = SiteEconomicsSimulator()
    g2 = legacy_arithmetic_format()
    # High rent causing negative EBIT in year 1
    operating = SiteOperatingParameters(
        monthly_base_rent=150_000.0,
        area_ping=25.0,
        rent_free_months=0,
    )
    sim_input = SimulationInput(
        format_spec=g2,
        operating_params=operating,
    )
    res = simulator.simulate(sim_input)
    # Check that in months with negative taxable income, tax expense is strictly 0.0
    for item in res.monthly_schedule:
        if item.taxable_income <= 0.0:
            assert item.tax_expense == 0.0


def test_custom_format_composition_and_overrides() -> None:
    # Build a dedicated Pet Wash & Vending micro-store
    pet_washer = MachineModelSpec(
        model_id="PET-PRO-V1",
        machine_class=MachineClass.OTHER,
        model_name="Pet Pro Disinfection Washer",
        capacity_kg=12.0,
        unit_capex=200_000.0,
        baseline_turns_per_day=5.0,
        max_turns_per_day=16.0,
        base_cycle_price=160.0,
        useful_life_months=84,
        residual_value_ratio=0.10,
    )
    custom_mix = MachineMixSpec(
        spec_id="MIX-PET-ONLY-V1",
        version="1.0.0",
        items=(
            MachineMixItem(machine_model=pet_washer, quantity=4),
            MachineMixItem(machine_model=VENDING_DETERGENT_SMART_V1, quantity=2),
        ),
        installation_and_delivery_fee=30_000.0,
    )
    custom_format = TargetFormatSpec(
        format_code="ODAY_PET_EXPRESS",
        format_name="ODay Pet Care Express",
        format_version="1.0.0",
        description="Dedicated self-service pet grooming and washing hub",
        target_area_ping_min=10.0,
        target_area_ping_max=20.0,
        recommended_area_ping=15.0,
        machine_mix=custom_mix,
        fitout_spec=FitoutSpec(
            spec_id="FIT-PET-V1",
            version="1.0.0",
            base_fitout_cost=250_000.0,
            cost_per_ping=18_000.0,
        ),
        utilities_spec=UtilitiesCostSpec(spec_id="UTIL-PET-V1", version="1.0.0"),
        maintenance_spec=MaintenanceSpec(spec_id="MAINT-PET-V1", version="1.0.0"),
        financing_spec=FinancingSpec(spec_id="FIN-PET-V1", version="1.0.0", debt_ratio=0.50),
        tax_spec=TaxSpec(spec_id="TAX-PET-V1", version="1.0.0"),
        residual_spec=ResidualValueSpec(spec_id="RES-PET-V1", version="1.0.0"),
        ramp_spec=RampCurveSpec(spec_id="RAMP-PET-V1", version="1.0.0"),
        seasonality_spec=SeasonalitySpec(spec_id="SEAS-PET-V1", version="1.0.0"),
    )

    reg = TargetFormatRegistry()
    reg.register(custom_format)
    retrieved = reg.get("ODAY_PET_EXPRESS")
    assert retrieved.format_name == "ODay Pet Care Express"
    assert retrieved.machine_mix.total_machines == 6

    service = SiteEconomicsService(registry=reg)
    doc = service.evaluate_site(
        site_id="SITE-PET-001",
        area_ping=15.0,
        monthly_rent=35_000.0,
        format_code="ODAY_PET_EXPRESS",
    )
    assert doc.format_code == "ODAY_PET_EXPRESS"
    assert (
        doc.metrics.total_initial_capex
        == custom_format.machine_mix.total_equipment_capex
        + custom_format.fitout_spec.compute_total_fitout(15.0)
    )
    assert doc.metrics.levered_npv > 0
    assert doc.decision.recommendation in (
        EconomicsDecision.GO,
        EconomicsDecision.CONDITIONAL_GO,
        EconomicsDecision.INVESTIGATE,
    )


def test_document_validation_errors() -> None:
    with pytest.raises(ValueError, match="Invalid contract_id"):
        validate_site_economics_document({"contract_id": "invalid.contract.id"})

    with pytest.raises(ValueError, match="site_id is required"):
        validate_site_economics_document({"contract_id": CONTRACT_ID, "site_id": ""})

    with pytest.raises(ValueError, match="format_code is required"):
        validate_site_economics_document(
            {"contract_id": CONTRACT_ID, "site_id": "S1", "format_code": ""}
        )


def test_payback_search_bounded_by_horizon() -> None:
    # 84-month series: initial outlay -720, then +10 each month
    # Breakeven happens exactly at month 72
    cfs = [-720.0] + [10.0] * 84

    # Horizon 60 months: must be RIGHT_CENSORED and not search beyond month 60
    res_60 = compute_payback(cfs, horizon_months=60)
    assert res_60.is_censored is True
    assert res_60.censoring_type == CensoringType.RIGHT_CENSORED
    assert res_60.payback_months is None
    assert res_60.horizon_months == 60

    # Horizon 84 months: must find payback at month 72.0
    res_84 = compute_payback(cfs, horizon_months=84)
    assert res_84.is_censored is False
    assert res_84.censoring_type == CensoringType.NOT_CENSORED
    assert res_84.payback_months == 72.0
    assert res_84.horizon_months == 84


def test_zero_month_payback_decision_evaluation() -> None:
    simulator = SiteEconomicsSimulator()
    g2 = legacy_arithmetic_format()
    operating = SiteOperatingParameters(monthly_base_rent=50_000.0, area_ping=25.0)

    # 100% debt financing -> zero equity outlay -> 0.0 payback months
    sim_input = SimulationInput(
        format_spec=g2,
        operating_params=operating,
        custom_debt_ratio=1.0,
    )
    res = simulator.simulate(sim_input)
    assert res.metrics.simple_payback.payback_months == 0.0
    assert res.metrics.simple_payback.is_censored is False
    # Decision must NOT be REJECT due to falsy 0.0 evaluating to 999.0
    assert res.decision.recommendation in (
        EconomicsDecision.GO,
        EconomicsDecision.CONDITIONAL_GO,
    )


@pytest.fixture
def simulated_six_combo_spec() -> TargetFormatSpec:
    base = synthetic_g2_format()
    items = tuple(
        replace(item, machine_model=replace(
            item.machine_model, model_id=f"SIMULATED-{kg}KG", capacity_kg=kg,
        ))
        for item, kg in zip(base.machine_mix.items, (27, 17), strict=True)
    )
    return replace(base, format_version="2.0.0-simulated-27-17",
                   machine_mix=replace(base.machine_mix, items=items, version="simulated-27-17"))


def _simulated_case_snapshot(result):
    """Keep actual financial inputs and outputs, not just two catalog labels."""
    from modules.site_economics.application.context_inputs import content_sha256
    from modules.site_economics.domain.contracts import ENGINE_VERSION

    inputs = result.simulation_input
    basis = {
        "engine_version": ENGINE_VERSION,
        "simulation_input": {
            **asdict(inputs),
            "format_spec": inputs.format_spec.to_dict(),
            "operating_params": inputs.operating_params.to_dict(),
        },
    }
    snapshot_id = f"SIMULATED-{content_sha256(basis)}"
    return snapshot_id, {
        **basis,
        "source_snapshot_id": snapshot_id,
        "metrics": result.metrics.to_dict(),
        "monthly_schedule": [row.to_dict() for row in result.monthly_schedule],
        "unlevered_cash_flows": result.unlevered_cash_flows,
        "levered_cash_flows": result.levered_cash_flows,
    }


@pytest.mark.parametrize("lease_months", [36, 60])
def test_simulated_six_combo_warmup_cash_and_snapshot(
    simulated_six_combo_spec, record_property, lease_months,
) -> None:
    """Independent first-year posting control; no simulator cash-flow oracle."""
    spec = simulated_six_combo_spec
    params = SiteOperatingParameters(area_ping=25, monthly_base_rent=50_000,
                                     lease_term_months=lease_months)
    inputs = SimulationInput(format_spec=spec, operating_params=params, horizon_months=lease_months)
    result = SiteEconomicsSimulator().simulate(inputs)
    # Explicit engineering case: 1.58m equipment, 1.38m fitout, 100k deposit,
    # 120k working capital, 60% financing at 3.5% over 60 monthly payments.
    payment = 3_180_000 * 0.6 / sum((1 + 0.035 / 12) ** -m for m in range(1, 61))
    ramps = (0.4, 0.55, 0.7, 0.82, 0.9, 0.96) + (1.0,) * 7
    seasons = (1.15, 1.12, 1.08, 1.0, 1.05, 1.02, 0.9, 0.92, 0.95, 0.98, 1.05, 1.14, 1.15)
    cumulative_ebit = 0.0
    for m, (ramp, season) in enumerate(zip(ramps, seasons, strict=True), start=1):
        large_cycles = 3 * 7.0 * 365.25 / 12 * ramp * season
        medium_cycles = 3 * 6.5 * 365.25 / 12 * ramp * season
        revenue = large_cycles * 120 + medium_cycles * 90
        # Utilities + detergent per cycle, repair reserve and royalty revenue
        # shares, and fixed costs. Month 1 alone is rent-free.
        variable_cost = (large_cycles * (65 * 0.016 + 0.85 * 4.8 + 5)
                         + medium_cycles * (50 * 0.016 + 0.65 * 4.8 + 4)
                         + revenue * (0.025 + 0.05))
        fixed_cost = (0 if m == 1 else 50_000) + 3_000 + 4_000 + 3_000 + 20_000 / 12 + 9_000 + 2_500
        ebitda = revenue - variable_cost - fixed_cost
        cumulative_ebit += ebitda - 1_400_000 / 84 - 1_380_000 / lease_months
        # Each unlevered EBIT prefix is still in loss; interest only deepens
        # the levered loss. Neither cash flow pays tax in these 13 months.
        assert cumulative_ebit < 0
        row = result.monthly_schedule[m - 1]
        assert row.ramp_multiplier == ramp
        assert row.seasonality_multiplier == season
        assert row.gross_revenue == pytest.approx(revenue, rel=0, abs=0.005)
        assert row.ebitda == pytest.approx(ebitda, rel=0, abs=0.005)
        assert row.tax_expense == 0
        assert row.unlevered_operating_cash_flow == pytest.approx(ebitda, rel=0, abs=0.005)
        assert row.levered_operating_cash_flow == pytest.approx(ebitda - payment, rel=0, abs=0.005)
        assert result.unlevered_cash_flows[m] == pytest.approx(ebitda, rel=0, abs=1e-8)
        assert result.levered_cash_flows[m] == pytest.approx(ebitda - payment, rel=0, abs=1e-8)
    assert result.monthly_schedule[0].gross_revenue == 59_855.34
    assert result.monthly_schedule[12].gross_revenue == 149_638.36
    assert result.monthly_schedule[0].levered_operating_cash_flow == -7_648.22
    assert result.monthly_schedule[12].levered_operating_cash_flow == 17_694.22

    snapshot_id, snapshot = _simulated_case_snapshot(result)
    # Existing input deserializer must reproduce the exact financial outcome.
    replay = SiteEconomicsSimulator().simulate(SimulationInput.from_dict(snapshot["simulation_input"]))
    # Deserialization may spell an integral measurement as 25.0 rather than
    # 25; compare the full typed input and output, not JSON number spellings.
    assert replay == result
    record_property(f"simulated_warmup_{lease_months}", json.dumps(snapshot))
    for changed_spec in (
        replace(spec, ramp_spec=replace(spec.ramp_spec, monthly_multipliers=(1.0,))),
        replace(spec, financing_spec=replace(spec.financing_spec, annual_interest_rate=0.05)),
    ):
        # Same format/mix labels must not alias a different ramp or loan basis.
        assert changed_spec.format_version == spec.format_version
        assert changed_spec.machine_mix.version == spec.machine_mix.version
        changed = SiteEconomicsSimulator().simulate(replace(inputs, format_spec=changed_spec))
        changed_id, changed_snapshot = _simulated_case_snapshot(changed)
        assert changed_id != snapshot_id
        assert changed.levered_cash_flows != result.levered_cash_flows
        record_property(f"simulated_variant_{changed_id}", json.dumps(changed_snapshot))


def test_simulated_six_combo_early_exit_cash_basis(simulated_six_combo_spec, record_property) -> None:
    """SIMULATED engineering inputs only. Exit in month 36 of a 60-month loan."""
    from modules.avm.domain.valuation import (
        AVM_DEPRECIATION_VERSION,
        ValuationCase,
        build_valuation_view,
        normalize_margin,
        value_store,
    )

    spec = simulated_six_combo_spec
    items = spec.machine_mix.items
    assert [(i.machine_model.capacity_kg, i.quantity) for i in items] == [(27, 3), (17, 3)]
    params = SiteOperatingParameters(area_ping=25, monthly_base_rent=50_000, lease_term_months=36)
    inputs = SimulationInput(format_spec=spec, operating_params=params, horizon_months=36)
    result = SiteEconomicsSimulator().simulate(inputs)
    fee = spec.machine_mix.installation_and_delivery_fee
    fitout = spec.fitout_spec.compute_total_fitout(params.area_ping)
    outlay = (sum(i.total_capex for i in items) + fee + fitout
              + params.lease_deposit_amount + params.pre_opening_working_capital)
    loan = outlay * spec.financing_spec.debt_ratio
    assert result.unlevered_cash_flows[0] == pytest.approx(-outlay)
    assert result.levered_cash_flows[0] == pytest.approx(loan - outlay)
    depreciation = sum(
        (i.total_capex - i.total_residual_value) / i.machine_model.useful_life_months
        for i in items
    ) + fee / max(i.machine_model.useful_life_months for i in items)
    # Check every posted month; a first-month amount times 36 cannot detect
    # skipped postings. Each row is rounded to cents independently.
    assert len(result.monthly_schedule) == 36
    for row in result.monthly_schedule:
        assert row.equipment_depreciation == pytest.approx(depreciation, rel=0, abs=0.005)
    posted_depreciation = sum(row.equipment_depreciation for row in result.monthly_schedule)
    assert posted_depreciation == pytest.approx(600_000, rel=0, abs=36 * 0.005)

    # Value the remaining payments directly at exit, independently of the loan ledger.
    rate = spec.financing_spec.annual_interest_rate / 12
    term = spec.financing_spec.loan_term_months
    assert term == 60
    payment = loan / sum((1 + rate) ** -m for m in range(1, term + 1))
    payoff = payment * sum((1 + rate) ** -m for m in range(1, term - inputs.horizon_months + 1))
    exit_row = result.monthly_schedule[-1]
    assert all(row.terminal_loan_payoff == 0 for row in result.monthly_schedule[:-1])
    assert exit_row.terminal_loan_payoff == pytest.approx(payoff, rel=0, abs=0.01)
    residual = spec.residual_spec
    salvage = sum(i.total_residual_value for i in items) + fitout * residual.fitout_salvage_ratio
    deposit = params.lease_deposit_amount if residual.recover_lease_deposit else 0
    proceeds = salvage + deposit - residual.decommissioning_and_reinstatement_cost - payoff
    assert result.levered_cash_flows[-1] == pytest.approx(
        exit_row.levered_operating_cash_flow + proceeds, rel=0, abs=0.01
    )
    assert len(result.levered_cash_flows) == 37
    discounted = sum(
        cf / (1 + inputs.annual_discount_rate) ** (month / 12)
        for month, cf in enumerate(result.levered_cash_flows)
    )
    assert result.metrics.levered_npv == pytest.approx(discounted, rel=0, abs=0.01)

    # Compare the equipment alone. Installation has zero residual and shares
    # the machines' life here. Exit cash uses salvage, not remaining book value.
    assert {i.machine_model.useful_life_months for i in items} == {84}
    cost = sum(i.total_capex for i in items) + fee
    equipment_salvage = sum(i.total_residual_value for i in items)
    snapshot, case_snapshot = _simulated_case_snapshot(result)
    view = build_valuation_view({
        "store_id": "SIMULATED-six-combo",
        "source_snapshot_ids": [snapshot],
        "prediction_origin_time": "2026-01-01T00:00:00+00:00",
        "gm_ttm": 0, "forecast_gm_next_12m": 0, "quality_score": 1.0,
        "asset_book_value": 0, "equipment_fair_value": 0,
        "working_capital": 0, "lease_liability": 0,
        "comparable_multiples": [2.4], "liquidity_discount": 0,
        "equipment_depreciation_basis": "original_cost",
        "asset_book_value_includes_equipment": False,
        "equipment_original_cost": cost,
        "useful_life_months": 84,
        "residual_value_ratio": equipment_salvage / cost,
        "depreciation_method": "straight_line",
        "asset_in_service_date": "2023-01-01",
        "depreciation_effective_date": "2026-01-01",
    })
    case = ValuationCase.create(view, created_by="SIMULATED", correlation_id=snapshot)
    report = value_store(case, normalize_margin(case))
    asset = next(lens for lens in report.lenses if lens.lens == "asset")
    evidence = asset.evidence["depreciation"]
    assert asset.evidence["source_snapshot_ids"] == [snapshot]
    assert evidence["version"] == report.depreciation_version == AVM_DEPRECIATION_VERSION
    assert evidence["elapsed_months"] == len(result.monthly_schedule) == 36
    assert evidence["residual"] == equipment_salvage
    assert evidence["accumulated_depreciation"] == 600_000
    assert evidence["accumulated_depreciation"] == pytest.approx(posted_depreciation, rel=0, abs=36 * 0.005)
    assert asset.p50 == pytest.approx(cost - posted_depreciation, rel=0, abs=36 * 0.005)
    assert asset.p50 - equipment_salvage == pytest.approx(depreciation * 48, rel=0, abs=0.01)
    record_property("simulated_early_exit_case", json.dumps({**case_snapshot, "avm_report": report.to_dict()}))


def test_simulated_six_combo_irr_payback_unsolvable_and_avm_service_missing_fields(
    simulated_six_combo_spec, record_property,
) -> None:
    """Reconcile DCF/NPV, IRR, payback, unsolvable/censored runs, missing fields, and AVMService provenance."""
    from modules.avm.application.valuation import AVMReviewRequiredFailure, AVMService
    from modules.avm.domain.valuation import (
        AVM_DEPRECIATION_VERSION,
        AVM_FEATURE_VERSION,
        AVM_MODEL_VERSION,
        ValuationCaseStatus,
        calculate_depreciation,
    )
    from modules.avm.infrastructure import InMemoryAVMRepository

    spec = simulated_six_combo_spec
    items = spec.machine_mix.items
    simulator = SiteEconomicsSimulator()
    early_exit_res = None

    def _independent_payback(cfs: tuple[float, ...], rate: float, horizon: int) -> tuple[bool, CensoringType, float | None]:
        if cfs[0] >= 0:
            return False, CensoringType.NOT_CENSORED, 0.0
        if all(cf <= 0.0 for cf in cfs[1:]):
            return True, CensoringType.NEGATIVE_CASH_FLOW, None
        cum = cfs[0]
        prev_cum = cum
        for t in range(1, min(len(cfs) - 1, horizon) + 1):
            disc_cf = cfs[t] / ((1.0 + rate) ** (t / 12.0)) if rate > 0.0 else cfs[t]
            cum += disc_cf
            if cum >= 0.0:
                months = (t - 1) + ((-prev_cum) / disc_cf) if disc_cf > 0 else float(t)
                return False, CensoringType.NOT_CENSORED, round(months, 2)
            prev_cum = cum
        return True, CensoringType.RIGHT_CENSORED, None

    # 1. Independent DCF/NPV, IRR, and simple/discounted payback on 60m full-term & 36m early-exit.
    for term_months, demand_mult in ((60, 1.0), (60, 1.5), (36, 1.0)):
        params = SiteOperatingParameters(
            area_ping=25, monthly_base_rent=50_000, lease_term_months=term_months
        )
        sim_input = SimulationInput(
            format_spec=spec,
            operating_params=params,
            horizon_months=term_months,
            demand_multiplier=demand_mult,
        )
        res = simulator.simulate(sim_input)
        rate = sim_input.annual_discount_rate

        snapshot, case_snapshot = _simulated_case_snapshot(res)
        record_property(f"simulated_case_{snapshot}", json.dumps(case_snapshot))
        if term_months == 36:
            early_exit_res = res

        for levered, cfs, metric_npv, metric_irr in (
            (False, res.unlevered_cash_flows, res.metrics.unlevered_npv, res.metrics.unlevered_irr),
            (True, res.levered_cash_flows, res.metrics.levered_npv, res.metrics.levered_irr),
        ):
            def npv_at(annual_rate, flows=cfs):
                return sum(cf / (1 + annual_rate) ** (m / 12) for m, cf in enumerate(flows))

            assert metric_npv == pytest.approx(npv_at(rate), rel=0, abs=0.01)
            if term_months == 36 and levered:
                # A sign-changing early-exit series is not necessarily solvable.
                # For r>=0, initial outlay dominates all positive receipts; for
                # -1<r<0, the final negative payoff dominates them even after
                # discounting, as it is later than every positive receipt.
                positives = sum(cf for cf in cfs if cf > 0)
                assert positives > 0
                assert -cfs[0] > positives and -cfs[-1] > positives
                assert metric_irr is None
            else:
                # Independent annual-rate bracket, never compute_irr as oracle.
                low, high = (-0.5, 0.0) if demand_mult == 1.0 else (0.0, 1.0)
                assert npv_at(low) > 0 > npv_at(high)
                if term_months == 60 and demand_mult == 1.0 and levered:
                    assert npv_at(-0.5) == pytest.approx(7_238_623.79, abs=0.01)
                    assert npv_at(0) == pytest.approx(-963_856.93, abs=0.01)
                for _ in range(80):
                    mid = (low + high) / 2
                    if npv_at(mid) > 0:
                        low = mid
                    else:
                        high = mid
                independent_irr = (low + high) / 2
                assert npv_at(independent_irr) == pytest.approx(0, abs=0.01)
                assert metric_irr is not None
                assert metric_irr == pytest.approx(independent_irr, rel=0, abs=0.00005)
                if term_months == 60 and demand_mult == 1.0:
                    baseline = -0.25373898 if levered else -0.09149425
                    assert independent_irr == pytest.approx(baseline, rel=0, abs=1e-8)

        if (term_months, demand_mult) == (60, 1.5):
            assert res.metrics.levered_irr is not None and res.metrics.levered_irr > 0.0
            assert res.metrics.simple_payback.is_censored is False
            assert res.metrics.discounted_payback.is_censored is False

        for payback_rate, actual_payback in (
            (0.0, res.metrics.simple_payback),
            (rate, res.metrics.discounted_payback),
        ):
            exp_censored, exp_type, exp_months = _independent_payback(
                res.levered_cash_flows, payback_rate, term_months
            )
            assert actual_payback.is_censored is exp_censored
            assert actual_payback.censoring_type == exp_type
            if exp_months is None:
                assert actual_payback.payback_months is None
            else:
                assert actual_payback.payback_months == pytest.approx(exp_months, abs=0.01)

    # 2. Unsolvable IRR & censored payback (negative cash flow and right-censored short horizon).
    adverse_params = SiteOperatingParameters(
        area_ping=25, monthly_base_rent=500_000, lease_deposit_months=0, lease_term_months=36
    )
    adverse_res = simulator.simulate(
        SimulationInput(
            format_spec=spec,
            operating_params=adverse_params,
            horizon_months=36,
            demand_multiplier=0.0,
        )
    )
    assert all(cf < 0.0 for cf in adverse_res.levered_cash_flows)
    assert adverse_res.metrics.levered_irr is None
    _, adverse_snapshot = _simulated_case_snapshot(adverse_res)
    record_property("simulated_all_negative_case", json.dumps(adverse_snapshot))
    for pb in (adverse_res.metrics.simple_payback, adverse_res.metrics.discounted_payback):
        assert pb.is_censored is True
        assert pb.censoring_type == CensoringType.NEGATIVE_CASH_FLOW
        assert pb.payback_months is None

    short_res = simulator.simulate(
        SimulationInput(
            format_spec=spec,
            operating_params=SiteOperatingParameters(
                area_ping=25, monthly_base_rent=50_000, lease_term_months=60
            ),
            horizon_months=12,
            custom_debt_ratio=0.0,
        )
    )
    assert short_res.metrics.simple_payback.is_censored is True
    assert short_res.metrics.simple_payback.censoring_type == CensoringType.RIGHT_CENSORED
    assert short_res.metrics.simple_payback.payback_months is None
    _, short_snapshot = _simulated_case_snapshot(short_res)
    record_property("simulated_short_horizon_case", json.dumps(short_snapshot))

    # 3. AVMService + calculate_depreciation + missing fields + version provenance separation.
    fee = spec.machine_mix.installation_and_delivery_fee
    cost = sum(i.total_capex for i in items) + fee
    equipment_salvage = sum(i.total_residual_value for i in items)
    depreciation = sum(
        (i.total_capex - i.total_residual_value) / i.machine_model.useful_life_months
        for i in items
    ) + fee / max(i.machine_model.useful_life_months for i in items)
    assert early_exit_res is not None
    snapshot, case_snapshot = _simulated_case_snapshot(early_exit_res)
    avm_payload = {
        "store_id": "SIMULATED-six-combo-service",
        "source_snapshot_ids": [snapshot],
        "prediction_origin_time": "2026-01-01T00:00:00+00:00",
        "gm_ttm": 0,
        "forecast_gm_next_12m": 0,
        "quality_score": 1.0,
        "asset_book_value": 0,
        "equipment_fair_value": 0,
        "working_capital": 0,
        "lease_liability": 0,
        "comparable_multiples": [2.4],
        "liquidity_discount": 0,
        "equipment_depreciation_basis": "original_cost",
        "asset_book_value_includes_equipment": False,
        "equipment_original_cost": cost,
        "useful_life_months": 84,
        "residual_value_ratio": equipment_salvage / cost,
        "depreciation_method": "straight_line",
        "asset_in_service_date": "2023-01-01",
        "depreciation_effective_date": "2026-01-01",
    }

    service = AVMService(repository=InMemoryAVMRepository())
    case = service.create_case(avm_payload, created_by="SIMULATED", correlation_id=snapshot)
    report = service.value(case.case_id, actor="SIMULATED-valuer", correlation_id=snapshot)
    dep = calculate_depreciation(case.valuation_input)
    asset = next(lens for lens in report.lenses if lens.lens == "asset")

    assert report.depreciation_applied is True
    assert report.depreciation_version == dep.depreciation_version == AVM_DEPRECIATION_VERSION
    assert report.feature_version == AVM_FEATURE_VERSION
    assert report.model_version == AVM_MODEL_VERSION
    assert asset.p50 == pytest.approx(dep.asset_p50, rel=0, abs=0.01)
    assert asset.evidence["source_snapshot_ids"] == [snapshot]
    actual_depreciation = [row.equipment_depreciation for row in early_exit_res.monthly_schedule]
    assert len(actual_depreciation) == 36
    assert actual_depreciation == pytest.approx([depreciation] * 36, rel=0, abs=0.005)
    assert asset.evidence["depreciation"]["accumulated_depreciation"] == 600_000
    assert asset.evidence["depreciation"]["accumulated_depreciation"] == pytest.approx(
        sum(actual_depreciation), rel=0, abs=36 * 0.005
    )
    record_property("simulated_avm_service_case", json.dumps({**case_snapshot, "avm_report": report.to_dict()}))

    for omitted in ("equipment_original_cost", "asset_in_service_date", "useful_life_months"):
        bad_payload = dict(avm_payload)
        bad_payload.pop(omitted)
        bad_case = service.create_case(
            bad_payload, created_by="SIMULATED", correlation_id=f"{snapshot}-missing-{omitted}"
        )
        with pytest.raises(AVMReviewRequiredFailure, match=omitted):
            service.value(
                bad_case.case_id,
                actor="SIMULATED-valuer",
                correlation_id=f"{snapshot}-missing-{omitted}",
            )
        reloaded = service.get_case(bad_case.case_id)
        assert reloaded is not None and reloaded.status is ValuationCaseStatus.REVIEW_REQUIRED
        assert service.latest_report(bad_case.case_id) is None

    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        simulator.simulate(
            SimulationInput(
                format_spec=replace(spec, residual_spec=None),
                operating_params=SiteOperatingParameters(
                    area_ping=25, monthly_base_rent=50_000, lease_term_months=36
                ),
            )
        )


def test_untruncated_loan_term_when_horizon_less_than_loan_term() -> None:
    simulator = SiteEconomicsSimulator()
    g2 = legacy_arithmetic_format()
    operating = SiteOperatingParameters(monthly_base_rent=50_000.0, area_ping=25.0)

    # Horizon = 36 months, Loan term = 60 months
    sim_input = SimulationInput(
        format_spec=g2,
        operating_params=operating,
        horizon_months=36,
    )
    res = simulator.simulate(sim_input)
    # Monthly debt service should use the full 60 months loan term
    expected_loan_term = g2.financing_spec.loan_term_months
    assert expected_loan_term == 60
    debt_financed = res.metrics.debt_financed
    expected_pmt = compute_pmt(
        debt_financed, g2.financing_spec.annual_interest_rate, expected_loan_term
    )
    m1 = res.monthly_schedule[0]
    assert m1.total_debt_service == pytest.approx(expected_pmt, rel=1e-3)

    # F1 check: Terminal month 36 pays off outstanding debt
    m36 = res.monthly_schedule[35]
    assert m36.is_terminal is True
    assert m36.terminal_loan_payoff > 0.0
    # Remaining loan principal is 0 at the end of terminal exit
    assert m36.remaining_loan_principal == 0.0
    # Levered NPV must reflect the unamortized debt payoff at exit (~ -746,454 vs +181,410 uncorrected)
    assert res.metrics.levered_npv < 0
    assert res.metrics.levered_npv == pytest.approx(-746_454.34, abs=500.0)
    assert res.decision.recommendation == EconomicsDecision.REJECT


def test_per_model_depreciation_and_salvage_rates() -> None:
    # F2: Test heterogeneous machine models with different useful_life_months and residual_value_ratio
    model_a = MachineModelSpec(
        model_id="M-A",
        machine_class=MachineClass.WASHER,
        model_name="Model A",
        capacity_kg=15.0,
        unit_capex=200_000.0,
        baseline_turns_per_day=5.0,
        max_turns_per_day=15.0,
        base_cycle_price=100.0,
        useful_life_months=36,
        residual_value_ratio=0.20,  # 40,000 salvage, 160,000 depreciable over 36mo = 4,444.44/mo
    )
    model_b = MachineModelSpec(
        model_id="M-B",
        machine_class=MachineClass.DRYER,
        model_name="Model B",
        capacity_kg=15.0,
        unit_capex=300_000.0,
        baseline_turns_per_day=5.0,
        max_turns_per_day=15.0,
        base_cycle_price=100.0,
        useful_life_months=60,
        residual_value_ratio=0.10,  # 30,000 salvage, 270,000 depreciable over 60mo = 4,500.00/mo
    )
    mix = MachineMixSpec(
        spec_id="MIX-HETERO-V1",
        version="1.0.0",
        items=(
            MachineMixItem(machine_model=model_a, quantity=1),
            MachineMixItem(machine_model=model_b, quantity=1),
        ),
        installation_and_delivery_fee=0.0,
    )
    format_spec = TargetFormatSpec(
        format_code="ODAY_HETERO",
        format_name="Heterogeneous Format",
        format_version="1.0.0",
        description="Format with distinct machine lives",
        target_area_ping_min=10.0,
        target_area_ping_max=30.0,
        recommended_area_ping=20.0,
        machine_mix=mix,
        fitout_spec=FitoutSpec(
            spec_id="F1", version="1.0", base_fitout_cost=0.0, cost_per_ping=0.0
        ),
        utilities_spec=UtilitiesCostSpec(spec_id="U1", version="1.0"),
        maintenance_spec=MaintenanceSpec(spec_id="M1", version="1.0"),
        financing_spec=FinancingSpec(spec_id="FIN1", version="1.0", debt_ratio=0.0),
        tax_spec=TaxSpec(spec_id="T1", version="1.0", corporate_tax_rate=0.20),
        residual_spec=ResidualValueSpec(spec_id="R1", version="1.0"),
        ramp_spec=RampCurveSpec(spec_id="RC1", version="1.0"),
        seasonality_spec=SeasonalitySpec(spec_id="S1", version="1.0"),
    )
    simulator = SiteEconomicsSimulator()
    sim_input = SimulationInput(
        format_spec=format_spec,
        operating_params=SiteOperatingParameters(monthly_base_rent=10_000.0, area_ping=20.0),
        horizon_months=60,
    )
    res = simulator.simulate(sim_input)

    # In month 1..36, depreciation includes Model A (4,444.44) + Model B (4,500.00) = 8,944.44
    m10 = res.monthly_schedule[9]
    assert m10.equipment_depreciation == pytest.approx(4444.44 + 4500.00, rel=1e-2)

    # In month 37..60, Model A is fully depreciated, only Model B depreciates (4,500.00)
    m45 = res.monthly_schedule[44]
    assert m45.equipment_depreciation == pytest.approx(4500.00, rel=1e-2)

    # Total salvage at terminal is sum of per-model residuals (40,000 + 30,000 = 70,000)
    m60 = res.monthly_schedule[59]
    assert m60.terminal_salvage_inflow == pytest.approx(70_000.0, rel=1e-3)


def test_monthly_capacity_capping_with_ramp_and_seasonality() -> None:
    # F3: Verify that under high demand multipliers and peak seasonality, monthly cycles never exceed capacity
    g2 = legacy_arithmetic_format()
    simulator = SiteEconomicsSimulator()
    sim_input = SimulationInput(
        format_spec=g2,
        operating_params=SiteOperatingParameters(monthly_base_rent=50_000.0, area_ping=25.0),
        demand_multiplier=3.5,  # Extreme demand
        horizon_months=24,
    )
    res = simulator.simulate(sim_input)

    days_in_month = 365.25 / 12.0
    max_total_cycles_month = sum(
        item.quantity * item.machine_model.max_turns_per_day * days_in_month
        for item in g2.machine_mix.items
    )

    for item in res.monthly_schedule:
        # No month should exceed physical equipment capacity
        assert item.total_cycles_count <= max_total_cycles_month + 1e-4


def test_unlevered_tax_loss_carryforward_behavior() -> None:
    # F4: Verify unlevered tax NOL carryforward
    g2 = legacy_arithmetic_format()
    simulator = SiteEconomicsSimulator()
    # High rent in early months causing negative EBIT, then recovering
    sim_input = SimulationInput(
        format_spec=g2,
        operating_params=SiteOperatingParameters(
            monthly_base_rent=120_000.0,
            area_ping=25.0,
            rent_free_months=0,
        ),
        horizon_months=36,
    )
    res = simulator.simulate(sim_input)

    # Find first month where EBIT turns positive after initial negative months
    found_negative = False
    for item in res.monthly_schedule:
        if item.ebit < 0:
            found_negative = True
            assert item.unlevered_operating_cash_flow == item.ebitda  # tax is 0

    assert found_negative


def test_rent_override_updates_lease_deposit_and_scenarios() -> None:
    # F6: Verify rent overrides correctly update lease deposit at initial outlay and terminal return
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    doc = service.evaluate_site(
        site_id="SITE-RENT-DEP-001",
        area_ping=25.0,
        monthly_rent=80_000.0,
    )
    # Default 2 months deposit for 80k rent = 160,000 TWD
    assert doc.monthly_schedule[-1].terminal_deposit_return == 160_000.0

    # Scenarios should have corresponding deposits
    opt_scen = doc.scenarios["optimistic"]
    assert opt_scen.monthly_rent == pytest.approx(80_000.0 * 0.90)


def test_falsy_zero_rent_support() -> None:
    # F7: Verify custom_rent_amount=0.0 is preserved and not replaced with fallback
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    doc = service.evaluate_site(
        site_id="SITE-ZERO-RENT",
        area_ping=25.0,
        monthly_rent=0.0,
    )
    assert doc.assumptions.monthly_base_rent == 0.0
    for item in doc.monthly_schedule:
        assert item.rent_expense == 0.0


def test_invalid_horizon_raises_value_error() -> None:
    # F8: Verify horizon <= 0 error handling
    simulator = SiteEconomicsSimulator()
    g2 = legacy_arithmetic_format()
    with pytest.raises(ValueError, match="horizon_months must be greater than 0"):
        simulator.simulate(
            SimulationInput(
                format_spec=g2,
                operating_params=SiteOperatingParameters(
                    monthly_base_rent=50_000.0, area_ping=25.0
                ),
                horizon_months=0,
            )
        )

    payback_out = compute_payback([-100.0, 50.0, 50.0], horizon_months=0)
    assert payback_out.is_censored is True
    assert payback_out.censoring_type == CensoringType.INSUFFICIENT_DATA


def test_sensitivity_scenarios_preserve_capex_and_cannibalization_overrides() -> None:
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    overrides = SimulationOverrides(
        cannibalization_discount=0.15,
        custom_equipment_capex=1_500_000.0,
        custom_fitout_capex=800_000.0,
    )
    doc = service.evaluate_site(
        site_id="SITE-OVERRIDE-001",
        area_ping=25.0,
        monthly_rent=60_000.0,
        overrides=overrides,
    )

    assert doc.assumptions.cannibalization_discount == 0.15
    assert doc.assumptions.total_equipment_capex == 1_500_000.0
    assert doc.assumptions.total_fitout_capex == 800_000.0

    base_scen = doc.scenarios["base"]
    stress_scen = doc.scenarios["stress_test"]
    pess_scen = doc.scenarios["pessimistic"]
    opt_scen = doc.scenarios["optimistic"]

    # Stress test must have worse NPV than base case when capex/cannibalization are preserved
    assert stress_scen.levered_npv < base_scen.levered_npv
    assert pess_scen.levered_npv < base_scen.levered_npv
    assert opt_scen.levered_npv > base_scen.levered_npv


# Nonproductive fixtures below are arbitrary engineering assumptions, not any
# supplier quote, invoice basis, actual hardware measurement or financial grant.
def _synthetic_capital_asset_payload():
    return {"asset_id": "SYNTHETIC-PAYMENT-CONTROLLER", "asset_kind": "PAYMENT_SYSTEM", "version": "1.0.0-engineering",
            "quantity": 2, "unit_capex": 1234.0, "useful_life_months": 2,
            "residual_value_ratio": 0.25, "monthly_fixed_operating_cost": 37.0}


def _capital_asset_format(payload=None):
    raw = synthetic_g2_format().to_dict()
    raw["capital_assets"] = [_synthetic_capital_asset_payload() if payload is None else payload]
    return TargetFormatSpec.from_dict(raw)


def test_ancillary_asset_costs_change_cash_flow_without_creating_laundry_demand():
    base = synthetic_g2_format()
    enriched = _capital_asset_format()
    params = SiteOperatingParameters(monthly_base_rent=0, area_ping=25)
    def run(spec):
        return SiteEconomicsSimulator().simulate(SimulationInput(
            format_spec=replace(spec, tax_spec=replace(spec.tax_spec, corporate_tax_rate=0)),
            operating_params=params, horizon_months=3, custom_debt_ratio=0))
    original, actual = run(base), run(enriched)
    assert actual.metrics.total_initial_capex - original.metrics.total_initial_capex == 2468
    assert actual.unlevered_cash_flows[0] - original.unlevered_cash_flows[0] == -2468
    for a, b in zip(actual.monthly_schedule, original.monthly_schedule, strict=True):
        assert (a.total_cycles_count, a.gross_revenue, a.utilities_expense, a.maintenance_expense) == (
            b.total_cycles_count, b.gross_revenue, b.utilities_expense, b.maintenance_expense)
        assert a.store_operations_expense - b.store_operations_expense == 74
    assert [round(a.equipment_depreciation-b.equipment_depreciation, 2) for a, b in zip(
        actual.monthly_schedule, original.monthly_schedule, strict=True)] == [925.5, 925.5, 0]
    assert actual.monthly_schedule[-1].terminal_salvage_inflow - original.monthly_schedule[-1].terminal_salvage_inflow == 617
    assert [round(a-b,2) for a,b in zip(actual.unlevered_cash_flows,original.unlevered_cash_flows,strict=True)] == [-2468,-74,-74,543]


@pytest.mark.parametrize("field,value", [("quantity", True), ("quantity", 1.5),
    ("unit_capex", "1234"), ("unit_capex", float("inf")),
    ("useful_life_months", 2.5), ("residual_value_ratio", 1.1),
    ("monthly_fixed_operating_cost", -1), ("baseline_turns_per_day", 10),
    ("asset_kind", "WASHER"), ("asset_kind", "OTHER"), ("asset_kind", False)])
def test_ancillary_asset_payload_does_not_repair_or_hide_invalid_financial_inputs(field, value):
    raw = _synthetic_capital_asset_payload()
    raw[field] = value
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        _capital_asset_format(raw)


def test_ancillary_asset_must_survive_snapshot_roundtrip_and_version_guard():
    spec = _capital_asset_format()
    payload = spec.to_dict()
    assert payload["capital_assets"] == [_synthetic_capital_asset_payload()]
    assert TargetFormatSpec.from_dict(payload) == spec
    registry = TargetFormatRegistry()
    registry.register(spec)
    changed = _synthetic_capital_asset_payload()
    changed["unit_capex"] = 1235
    with pytest.raises(ValueError, match="TARGET_FORMAT_IMMUTABLE_VERSION"):
        registry.register(_capital_asset_format(changed))


def test_explicit_total_equipment_override_preserves_ancillary_cost_and_lifetime():
    spec = _capital_asset_format()
    params = SiteOperatingParameters(monthly_base_rent=0, area_ping=25)
    core = spec.machine_mix.total_equipment_capex
    overridden = SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
        operating_params=params, horizon_months=3, custom_equipment_capex=core+2468))
    ordinary = SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
        operating_params=params, horizon_months=3))
    assert overridden.monthly_schedule == ordinary.monthly_schedule
    assert overridden.metrics == ordinary.metrics
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
            operating_params=params, custom_equipment_capex=2467))


def test_ancillary_assets_do_not_waive_the_six_combo_machine_requirement():
    spec = _capital_asset_format()
    large, medium = spec.machine_mix.items
    wrong = replace(spec, machine_mix=replace(spec.machine_mix, items=(replace(large, quantity=2), medium)))
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        SiteEconomicsSimulator().simulate(SimulationInput(format_spec=wrong,
            operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25)))


def test_ancillary_only_generic_scenario_does_not_depreciate_or_salvage_assets_twice():
    spec = _capital_asset_format()
    spec = replace(spec, format_code="ENGINEERING_ASSETS_ONLY",
        machine_mix=replace(spec.machine_mix, items=(), installation_and_delivery_fee=0))
    result = SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
        operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25),
        horizon_months=3))
    assert all(row.total_cycles_count == 0 and row.gross_revenue == 0 for row in result.monthly_schedule)
    assert [row.equipment_depreciation for row in result.monthly_schedule] == [925.5,925.5,0]
    assert result.monthly_schedule[-1].terminal_salvage_inflow == 617


def test_ancillary_asset_cost_and_snapshot_reach_all_service_scenarios():
    from modules.site_economics.application.context_inputs import content_sha256

    spec = _capital_asset_format()
    registry = TargetFormatRegistry()
    registry.register(spec)
    service = SiteEconomicsService(registry=registry)
    doc = service.evaluate_site("synthetic-ancillary", 25, 0)
    assert doc.assumptions.total_equipment_capex == spec.machine_mix.total_equipment_capex + 2468
    assert doc.metadata["target_format_snapshot"] == spec.to_dict()
    assert doc.metadata["target_format_sha256"] == content_sha256(spec.to_dict())
    assert doc.metadata["production_admission"] == "not_established_by_simulation"
    assert doc.metadata["capital_assets_cost_policy"] == "explicit-nonlaundry-capital-v1"
    assert doc.metadata["ancillary_sales_admission"] == "not_established_by_capital_costs"
    assert doc.engine_version == "site-economics-simulator-v1.2.0"
    validate_site_economics_document(doc)
    restored = SiteEconomicsDocument.from_dict(doc.to_dict())
    assert restored.metadata == doc.metadata and restored.assumptions == doc.assumptions
    assert set(doc.scenarios) == {"base","optimistic","pessimistic","stress_test"}
    old_reader_shape = doc.to_dict()
    old_reader_shape.pop("engine_version")
    assert SiteEconomicsDocument.from_dict(old_reader_shape).engine_version == "site-economics-simulator-v1.1.0"


@pytest.mark.parametrize("kind", ["duplicate", "productive-id", "known-laundry-id", "non-collection", "aggregate-overflow"])
def test_capital_asset_identity_and_aggregate_conflicts_are_refused(kind):
    raw = synthetic_g2_format().to_dict()
    asset = _synthetic_capital_asset_payload()
    if kind == "duplicate":
        raw["capital_assets"] = [asset,dict(asset,version="2.0.0-engineering")]
    elif kind == "productive-id":
        raw["capital_assets"] = [dict(asset,asset_id=raw["machine_mix"]["items"][0]["machine_model"]["model_id"])]
    elif kind == "known-laundry-id":
        raw["capital_assets"] = [dict(asset,asset_id=WASHER_LARGE_20KG_V1.model_id)]
    elif kind == "non-collection":
        raw["capital_assets"] = None
    else:
        first = dict(asset,quantity=1,unit_capex=1e308)
        raw["capital_assets"] = [first,dict(first,asset_id="SYNTHETIC-SECOND-CONTROL")]
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        TargetFormatSpec.from_dict(raw)


def test_ancillary_fixed_costs_increase_all_mature_breakeven_metrics():
    base = synthetic_g2_format()
    payload = dict(_synthetic_capital_asset_payload(), quantity=1,
                   unit_capex=0, monthly_fixed_operating_cost=10_000)
    with_cost = _capital_asset_format(payload)
    params = SiteOperatingParameters(monthly_base_rent=0, area_ping=25)
    original = SiteEconomicsSimulator().simulate(SimulationInput(
        format_spec=base, operating_params=params, horizon_months=3))
    actual = SiteEconomicsSimulator().simulate(SimulationInput(
        format_spec=with_cost, operating_params=params, horizon_months=3))
    assert actual.metrics.total_initial_cash_outlay == original.metrics.total_initial_cash_outlay
    for a,b in zip(actual.monthly_schedule,original.monthly_schedule,strict=True):
        assert a.total_cycles_count == b.total_cycles_count and a.gross_revenue == b.gross_revenue
        assert a.store_operations_expense-b.store_operations_expense == 10_000
    assert actual.metrics.breakeven_monthly_revenue > original.metrics.breakeven_monthly_revenue
    assert actual.metrics.breakeven_turns_per_day > original.metrics.breakeven_turns_per_day
    assert actual.metrics.breakeven_capacity_utilization > original.metrics.breakeven_capacity_utilization


# Synthetic regression assumptions only: no supplier prices, approved fitout
# useful life/residual, production G2 admission or actual ledger is implied.
@pytest.mark.parametrize("ratio", [0.0, 0.25, 1.0])
@pytest.mark.parametrize("lease,life,horizon", [(2, 5, 4), (5, 2, 4), (5, 5, 3)])
@pytest.mark.parametrize("override", [None, 0.0, 9600.0])
def test_fitout_residual_uses_effective_cost_same_amortization_and_single_terminal(
    ratio, lease, life, horizon, override,
):
    spec = _capital_asset_format()
    spec = replace(spec,
        fitout_spec=replace(spec.fitout_spec, fitout_useful_life_months=life),
        tax_spec=replace(spec.tax_spec, corporate_tax_rate=0.0))
    params = SiteOperatingParameters(monthly_base_rent=1234, area_ping=25,
        lease_term_months=lease)
    base_input = SimulationInput(format_spec=spec, operating_params=params,
        horizon_months=horizon, custom_fitout_capex=override)
    simulator = SiteEconomicsSimulator()
    baseline = simulator.simulate(base_input)
    changed_spec = replace(spec, residual_spec=replace(spec.residual_spec,
        fitout_salvage_ratio=ratio))
    actual = simulator.simulate(replace(base_input, format_spec=changed_spec))
    cost = spec.fitout_spec.compute_total_fitout(params.area_ping) if override is None else override
    residual = cost * ratio
    months = min(lease, life)

    assert spec.residual_spec.fitout_salvage_ratio == 0.0
    assert actual.metrics.total_initial_capex == spec.total_equipment_capex + cost
    for field in ("total_initial_capex", "total_initial_cash_outlay", "equity_investment",
                  "debt_financed", "average_monthly_revenue", "average_monthly_ebitda",
                  "average_ebitda_margin", "breakeven_monthly_revenue",
                  "breakeven_turns_per_day", "breakeven_capacity_utilization"):
        assert getattr(actual.metrics, field) == getattr(baseline.metrics, field)
    assert actual.unlevered_cash_flows[0] == baseline.unlevered_cash_flows[0]
    assert actual.levered_cash_flows[0] == baseline.levered_cash_flows[0]
    if ratio == 0.0:
        assert actual.monthly_schedule == baseline.monthly_schedule
        assert actual.metrics == baseline.metrics
        assert actual.unlevered_cash_flows == baseline.unlevered_cash_flows
        assert actual.levered_cash_flows == baseline.levered_cash_flows

    for a, b in zip(actual.monthly_schedule, baseline.monthly_schedule, strict=True):
        assert b.fitout_amortization == pytest.approx(round(cost / months, 2) if b.month <= months else 0)
        assert a.fitout_amortization == pytest.approx(
            round((cost - residual) / months, 2) if a.month <= months else 0)
        for field in ("total_cycles_count", "gross_revenue", "rent_expense", "utilities_expense",
                      "maintenance_expense", "store_operations_expense", "total_opex", "ebitda",
                      "equipment_depreciation", "interest_expense", "loan_principal_payment",
                      "total_debt_service", "remaining_loan_principal", "terminal_deposit_return",
                      "terminal_decommissioning_outflow", "terminal_loan_payoff"):
            assert getattr(a, field) == getattr(b, field)
        assert a.ebit - b.ebit == pytest.approx(b.fitout_amortization - a.fitout_amortization, abs=0.02)
        # Amortization changes EBIT, never a second operating cash charge.
        assert a.tax_expense == b.tax_expense == 0
        assert a.unlevered_operating_cash_flow == b.unlevered_operating_cash_flow == a.ebitda
        assert a.levered_operating_cash_flow == b.levered_operating_cash_flow
        assert a.levered_operating_cash_flow == pytest.approx(a.ebitda - a.total_debt_service, abs=0.02)
        expected_exit_delta = residual if a.month == horizon else 0
        assert a.is_terminal == (a.month == horizon)
        assert a.terminal_salvage_inflow - b.terminal_salvage_inflow == pytest.approx(expected_exit_delta)
        assert a.net_unlevered_cash_flow - b.net_unlevered_cash_flow == pytest.approx(expected_exit_delta)
        assert a.net_levered_cash_flow - b.net_levered_cash_flow == pytest.approx(expected_exit_delta)
    # Equipment and ancillary residuals still appear exactly once alongside fitout.
    equipment_residual = (spec.machine_mix.total_residual_value
        + sum(asset.total_residual_value for asset in spec.capital_assets))
    assert sum(row.terminal_salvage_inflow for row in actual.monthly_schedule) == pytest.approx(
        equipment_residual + residual)
    assert actual.unlevered_cash_flows[1:-1] == baseline.unlevered_cash_flows[1:-1]
    assert actual.levered_cash_flows[1:-1] == baseline.levered_cash_flows[1:-1]
    assert actual.unlevered_cash_flows[-1] - baseline.unlevered_cash_flows[-1] == pytest.approx(residual)
    assert actual.levered_cash_flows[-1] - baseline.levered_cash_flows[-1] == pytest.approx(residual)


@pytest.mark.parametrize("ratio", [float("nan"), float("inf"), -float("inf"),
    -0.01, 1.01, "0.25", True, False, complex(0.25, 0), [], 10**400])
def test_fitout_residual_direct_dataclass_requires_finite_numeric_fraction(ratio):
    spec = synthetic_g2_format()
    spec = replace(spec, residual_spec=replace(spec.residual_spec, fitout_salvage_ratio=ratio))
    with pytest.raises(ValueError, match="fitout_salvage_ratio must be a finite numeric fraction between 0 and 1"):
        SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
            operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25)))


@pytest.mark.parametrize("ratio", [0, 1, -0.0])
def test_fitout_residual_numeric_fraction_endpoints_are_accepted(ratio):
    spec = synthetic_g2_format()
    spec = replace(spec, residual_spec=replace(spec.residual_spec, fitout_salvage_ratio=ratio))
    result = SiteEconomicsSimulator().simulate(SimulationInput(format_spec=spec,
        operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25),
        custom_fitout_capex=6000, horizon_months=1))
    assert result.monthly_schedule[0].fitout_amortization == 100 * (1 - ratio)
    assert result.monthly_schedule[0].terminal_salvage_inflow == spec.machine_mix.total_residual_value + 6000 * ratio


def test_fitout_residual_changes_tax_not_a_second_cash_deduction(record_testsuite_property):
    spec = legacy_arithmetic_format()
    spec = replace(spec, fitout_spec=replace(spec.fitout_spec, fitout_useful_life_months=2))
    base_input = SimulationInput(format_spec=spec,
        operating_params=SiteOperatingParameters(monthly_base_rent=0, area_ping=25,
            lease_term_months=3), horizon_months=4, custom_fitout_capex=6000,
        demand_multiplier=2.0)
    simulator = SiteEconomicsSimulator()
    baseline = simulator.simulate(base_input)
    actual = simulator.simulate(replace(base_input, format_spec=replace(spec,
        residual_spec=replace(spec.residual_spec, fitout_salvage_ratio=0.5))))
    for a, b in zip(actual.monthly_schedule, baseline.monthly_schedule, strict=True):
        assert b.taxable_income > 0 and b.ebit > 0  # No NOL obscures this control.
        tax_delta = 300 if a.month <= 2 else 0
        assert a.tax_expense - b.tax_expense == pytest.approx(tax_delta, abs=0.02)
        assert a.ebit - b.ebit == (1500 if a.month <= 2 else 0)
        assert a.ebitda == b.ebitda
        assert a.unlevered_operating_cash_flow - b.unlevered_operating_cash_flow == pytest.approx(-tax_delta, abs=0.02)
        assert a.levered_operating_cash_flow - b.levered_operating_cash_flow == pytest.approx(-tax_delta, abs=0.02)
        exit_delta = 3000 if a.is_terminal else 0
        assert a.net_unlevered_cash_flow - b.net_unlevered_cash_flow == pytest.approx(exit_delta - tax_delta, abs=0.02)
        assert a.net_levered_cash_flow - b.net_levered_cash_flow == pytest.approx(exit_delta - tax_delta, abs=0.02)
    assert actual.metrics.levered_npv == round(compute_npv(actual.levered_cash_flows, 0.08), 2)
    assert actual.metrics.unlevered_npv == round(compute_npv(actual.unlevered_cash_flows, 0.08), 2)
    record_testsuite_property("fitout_tax_proof", {
        "baseline": [row.to_dict() for row in baseline.monthly_schedule],
        "nonzero": [row.to_dict() for row in actual.monthly_schedule],
        "baseline_metrics": baseline.metrics.to_dict(), "nonzero_metrics": actual.metrics.to_dict(),
        "baseline_unlevered": baseline.unlevered_cash_flows, "nonzero_unlevered": actual.unlevered_cash_flows,
        "baseline_levered": baseline.levered_cash_flows, "nonzero_levered": actual.levered_cash_flows})


@pytest.mark.parametrize("entry", ["direct", "market_context"])
@pytest.mark.parametrize("override", [None, 9600.0])
def test_fitout_nonzero_roundtrip_reaches_actual_four_service_scenarios(
    entry, override, record_testsuite_property,
):
    from modules.site_economics.application.context_inputs import content_sha256

    spec = _capital_asset_format()
    spec = replace(spec, format_version="2.1.0-fitout-engineering",
        fitout_spec=replace(spec.fitout_spec, fitout_useful_life_months=5),
        residual_spec=replace(spec.residual_spec, version="1.1.0-engineering", fitout_salvage_ratio=0.25))
    raw = spec.to_dict()
    assert raw["residual_spec"]["fitout_salvage_ratio"] == 0.25
    assert TargetFormatSpec.from_dict(raw) == spec
    registry = TargetFormatRegistry()
    registry.register(TargetFormatSpec.from_dict(raw))
    with pytest.raises(ValueError, match="TARGET_FORMAT_IMMUTABLE_VERSION"):
        registry.register(replace(spec, residual_spec=replace(spec.residual_spec, fitout_salvage_ratio=0.5)))
    results = []

    class ObserveActualSimulator(SiteEconomicsSimulator):
        def simulate(self, value):
            result = super().simulate(value)
            results.append(result)
            return result

    service = SiteEconomicsService(registry=registry, simulator=ObserveActualSimulator())
    overrides = SimulationOverrides(custom_fitout_capex=override, lease_term_months=2)
    if entry == "direct":
        doc = service.evaluate_site("synthetic-fitout", 25, 1234,
            overrides=overrides, horizon_months=4)
    else:
        context = {"context_id": "synthetic-fitout-context", "identity": {"site_id": "synthetic-fitout"},
            "listing": {"status": "available", "average_area_ping": 25, "median_asking_rent_per_ping": 49.36},
            "demand": {"status": "available", "total_population": 15000, "density_per_sq_km": 8000},
            "competitor": {"status": "available", "active_competitors": 0, "competitor_density_per_sq_km": 0}}
        doc = service.evaluate_site_market_context(context, overrides=overrides, horizon_months=4)
    assert len(results) == 4
    assert set(doc.scenarios) == {"base", "optimistic", "pessimistic", "stress_test"}
    cost = spec.fitout_spec.compute_total_fitout(25) if override is None else override
    assert doc.assumptions.total_fitout_capex == cost
    assert doc.assumptions.lease_term_months == 2
    assert doc.metadata["target_format_snapshot"] == raw
    assert doc.metadata["target_format_sha256"] == content_sha256(raw)
    assert doc.metadata["production_admission"] == "not_established_by_simulation"
    assert doc.metadata["format_configuration_policy"] == "oday-g2-six-combo-v1"
    assert doc.engine_version == "site-economics-simulator-v1.2.0"
    assert doc.contract_version == "1.0.0"
    for name, result in zip(("base", "optimistic", "pessimistic", "stress_test"), results, strict=True):
        assert result.simulation_input.format_spec == spec
        assert result.simulation_input.custom_fitout_capex == override
        assert result.simulation_input.operating_params.lease_term_months == 2
        assert [row.fitout_amortization for row in result.monthly_schedule] == [cost * 0.75 / 2] * 2 + [0, 0]
        assert [row.terminal_salvage_inflow for row in result.monthly_schedule] == [0, 0, 0,
            spec.machine_mix.total_residual_value + sum(asset.total_residual_value for asset in spec.capital_assets) + cost * 0.25]
        assert doc.scenarios[name].levered_npv == result.metrics.levered_npv
        assert doc.scenarios[name].unlevered_npv == result.metrics.unlevered_npv
        assert doc.scenarios[name].average_monthly_ebitda == result.metrics.average_monthly_ebitda
    validate_site_economics_document(doc)
    restored = SiteEconomicsDocument.from_json(doc.to_json())
    assert restored.to_dict() == doc.to_dict()
    assert TargetFormatSpec.from_dict(restored.metadata["target_format_snapshot"]) == spec
    record_testsuite_property(f"fitout_service_proof_{entry}_{override}", {
        "document": doc.to_dict(), "scenarios": [{"metrics": result.metrics.to_dict(),
            "monthly_schedule": [row.to_dict() for row in result.monthly_schedule],
            "unlevered_cash_flows": result.unlevered_cash_flows,
            "levered_cash_flows": result.levered_cash_flows} for result in results]})


# Insurance inputs below are synthetic engineering assumptions only. They do
# not allocate the accepted supplier bundle or establish an approved G2 value.
def test_insurance_override_is_optional_and_appended_without_positional_reordering():
    from dataclasses import fields

    original_names = (
        "format_code", "format_version", "monthly_rent", "area_ping",
        "lease_term_months", "annual_discount_rate", "debt_ratio",
        "annual_interest_rate", "demand_multiplier", "competitor_discount",
        "cannibalization_discount", "custom_equipment_capex", "custom_fitout_capex",
    )
    assert tuple(field.name for field in fields(SimulationOverrides)) == (
        *original_names, "insurance_annual_cost")
    values = ("ODAY_G2", "2.0.0-engineering", 1234, 25, 36, 0.09,
        0.4, 0.02, 1.2, 0.1, 0.05, 1500000, 800000)
    old_positional = SimulationOverrides(*values)
    assert tuple(getattr(old_positional, name) for name in original_names) == values
    assert old_positional.insurance_annual_cost is None


@pytest.mark.parametrize("entry", ["direct", "market_context"])
@pytest.mark.parametrize("insurance", ["omitted", None, 0, 3456.25])
def test_insurance_service_snapshot_origin_roundtrip_and_four_real_simulations(
    entry, insurance, record_testsuite_property,
):
    import json

    from modules.site_economics.application.context_inputs import content_sha256

    registry = synthetic_g2_registry()
    expected_format = synthetic_g2_format()
    results = []

    class ObserveActualSimulator(SiteEconomicsSimulator):
        def simulate(self, value):
            result = super().simulate(value)
            results.append(result)
            return result

    service = SiteEconomicsService(registry=registry, simulator=ObserveActualSimulator())
    overrides = None if insurance == "omitted" else SimulationOverrides(insurance_annual_cost=insurance)
    context = {"context_id": "synthetic-insurance-context", "tenant_id": "synthetic-tenant",
        "identity": {"site_id": "synthetic-insurance"},
        "listing": {"status": "available", "average_area_ping": 25, "median_asking_rent_per_ping": 49.36},
        "demand": {"status": "available", "total_population": 15000, "density_per_sq_km": 8000},
        "competitor": {"status": "available", "active_competitors": 0, "competitor_density_per_sq_km": 0}}
    envelope = {"document_id": "synthetic-insurance-context-document",
        "tenant_id": "synthetic-tenant", "contexts": [context]}
    before_context = json.dumps(envelope, sort_keys=True)
    if entry == "direct":
        doc = service.evaluate_site("synthetic-insurance", 25, 1234,
            tenant_id="synthetic-tenant", overrides=overrides, horizon_months=4)
    else:
        doc = service.evaluate_site_market_context(envelope, tenant_id="synthetic-tenant",
            site_id="synthetic-insurance", overrides=overrides, horizon_months=4)
    explicit = insurance not in ("omitted", None)
    # Only the existing model default defines generic omission behavior. This
    # retained 20k is not a user-approved insurance cost or coverage assumption.
    generic_default = SiteOperatingParameters(monthly_base_rent=1234, area_ping=25)
    assert generic_default.insurance_annual_cost == 20_000
    expected_insurance = insurance if explicit else generic_default.insurance_annual_cost
    assert len(results) == 4
    assert tuple(doc.scenarios) == ("base", "optimistic", "pessimistic", "stress_test")
    assert doc.site_id == "synthetic-insurance" and doc.tenant_id == "synthetic-tenant"
    assert doc.format_code == "ODAY_G2" and doc.format_version == expected_format.format_version
    assert doc.assumptions.area_ping == 25 and doc.assumptions.monthly_base_rent == 1234
    assert doc.metadata["target_format_snapshot"] == expected_format.to_dict()
    assert doc.metadata["target_format_sha256"] == content_sha256(expected_format.to_dict())
    assert "insurance_annual_cost" not in doc.assumptions.to_dict()
    assert "insurance_annual_cost" not in doc.metadata["target_format_snapshot"]
    assert doc.metadata["production_admission"] == "not_established_by_simulation"
    assert doc.metadata["format_configuration_policy"] == "oday-g2-six-combo-v1"
    assert doc.contract_version == "1.0.0" and doc.engine_version == "site-economics-simulator-v1.2.0"
    expected_origins = {"insurance_annual_cost": "explicit_simulation_assumption"} if explicit else {}
    if entry == "market_context":
        expected_origins.update({"area_ping": "listing.average_area_ping",
            "monthly_rent": "listing.median_asking_rent_per_ping * area_ping",
            "demand_multiplier": "demand.total_population + demand.density_per_sq_km",
            "competitor_discount": "competitor.active_competitors + competitor.competitor_density_per_sq_km"})
        assert doc.source_market_context_id == context["context_id"]
        assert doc.source_market_context_sha256 == content_sha256(context)
        assert doc.metadata["source_market_context_document_id"] == envelope["document_id"]
        assert doc.metadata["source_market_context_document_sha256"] == content_sha256(envelope)
        assert doc.metadata["context_tenant_declared"] is True
        assert doc.metadata["derived_demand_mult"] == 1 and doc.metadata["derived_comp_discount"] == 0
    else:
        assert doc.source_market_context_id is None and doc.source_market_context_sha256 is None
        if not explicit:
            assert "input_origins" not in doc.metadata
    assert doc.metadata.get("input_origins", {}) == expected_origins
    assert json.dumps(envelope, sort_keys=True) == before_context
    params = results[0].simulation_input.operating_params
    assert doc.metadata["operating_parameters_snapshot"] == params.to_dict()
    assert doc.metadata["operating_parameters_snapshot"]["insurance_annual_cost"] == expected_insurance
    for name, result in zip(doc.scenarios, results, strict=True):
        assert result.simulation_input.operating_params is params
        assert result.simulation_input.operating_params.insurance_annual_cost == expected_insurance
        assert result.simulation_input.format_spec == expected_format
        assert doc.scenarios[name].average_monthly_ebitda == result.metrics.average_monthly_ebitda
        assert doc.scenarios[name].levered_npv == result.metrics.levered_npv
        assert doc.scenarios[name].unlevered_npv == result.metrics.unlevered_npv
        assert len(result.monthly_schedule) == 4
    assert doc.metrics == results[0].metrics and doc.monthly_schedule == results[0].monthly_schedule
    validate_site_economics_document(doc)
    restored = SiteEconomicsDocument.from_json(doc.to_json())
    validate_site_economics_document(json.loads(doc.to_json()))
    assert restored.to_dict() == doc.to_dict() and restored.digest == doc.digest
    record_testsuite_property(f"insurance_document_{entry}_{insurance}", json.dumps({
        "document": doc.to_dict(), "actual_simulations": [{
            "operating_params": result.simulation_input.operating_params.to_dict(),
            "metrics": result.metrics.to_dict(),
            "monthly_schedule": [row.to_dict() for row in result.monthly_schedule],
            "unlevered_cash_flows": result.unlevered_cash_flows,
            "levered_cash_flows": result.levered_cash_flows} for result in results]}, sort_keys=True))
    # A mutable document metadata dict must not be the live model's storage.
    doc.metadata["operating_parameters_snapshot"]["insurance_annual_cost"] = -1
    assert params.insurance_annual_cost == expected_insurance
    assert restored.metadata["operating_parameters_snapshot"]["insurance_annual_cost"] == expected_insurance


@pytest.mark.parametrize("entry", ["direct", "market_context"])
@pytest.mark.parametrize("lower_insurance", [0, 3456.25])
@pytest.mark.parametrize("tax_rate", [0.0, 0.2])
def test_insurance_annual_delta_changes_opex_once_not_capital_or_demand(
    entry, lower_insurance, tax_rate, record_testsuite_property,
):
    import json

    from modules.site_economics.application.context_inputs import content_sha256

    spec = synthetic_g2_format()
    spec = replace(spec, format_version="2.1.0-insurance-engineering",
        tax_spec=replace(spec.tax_spec, corporate_tax_rate=tax_rate))
    registry = synthetic_g2_registry()
    registry.register(spec)
    results = []

    class ObserveActualSimulator(SiteEconomicsSimulator):
        def simulate(self, value):
            result = super().simulate(value)
            results.append(result)
            return result

    service = SiteEconomicsService(registry=registry, simulator=ObserveActualSimulator())
    context = {"context_id": "synthetic-insurance-pair-context", "identity": {"site_id": "synthetic-insurance-pair"},
        "listing": {"status": "available", "average_area_ping": 25, "median_asking_rent_per_ping": 49.36},
        "demand": {"status": "available", "total_population": 15000, "density_per_sq_km": 8000},
        "competitor": {"status": "available", "active_competitors": 0, "competitor_density_per_sq_km": 0}}
    common = SimulationOverrides(format_code="ODAY_G2", format_version=spec.format_version,
        area_ping=25, monthly_rent=1234, lease_term_months=24, annual_discount_rate=0.09,
        debt_ratio=0.4, annual_interest_rate=0.02, demand_multiplier=1.2,
        competitor_discount=0.1, cannibalization_discount=0.05,
        custom_equipment_capex=1_500_000, custom_fitout_capex=800_000)
    docs = []
    for insurance in (lower_insurance, lower_insurance + 12000):
        overrides = replace(common, insurance_annual_cost=insurance)
        if entry == "direct":
            doc = service.evaluate_site("synthetic-insurance-pair", 99, 999,
                tenant_id="synthetic-tenant", overrides=overrides, horizon_months=36)
        else:
            doc = service.evaluate_site_market_context(context, tenant_id="synthetic-tenant",
                overrides=overrides, horizon_months=36)
        docs.append(doc)
        validate_site_economics_document(doc)
        assert SiteEconomicsDocument.from_json(doc.to_json()).to_dict() == doc.to_dict()
        assert doc.assumptions.area_ping == common.area_ping
        assert doc.assumptions.monthly_base_rent == common.monthly_rent
        assert doc.assumptions.lease_term_months == common.lease_term_months
        assert doc.annual_discount_rate == common.annual_discount_rate
        assert doc.metadata["target_format_snapshot"] == spec.to_dict()
        assert doc.metadata["target_format_sha256"] == content_sha256(spec.to_dict())
        if entry == "market_context":
            assert doc.source_market_context_sha256 == content_sha256(context)
            assert doc.source_market_context_id == context["context_id"]
    assert len(results) == 8
    assert docs[0].assumptions == docs[1].assumptions
    for name, baseline, actual in zip(docs[0].scenarios, results[:4], results[4:], strict=True):
        a_input, b_input = actual.simulation_input, baseline.simulation_input
        assert a_input == replace(b_input, operating_params=replace(b_input.operating_params,
            insurance_annual_cost=lower_insurance + 12000))
        assert a_input.custom_equipment_capex == common.custom_equipment_capex
        assert a_input.custom_fitout_capex == common.custom_fitout_capex
        assert a_input.custom_debt_ratio == common.debt_ratio
        assert a_input.annual_discount_rate == common.annual_discount_rate
        assert a_input.cannibalization_discount == common.cannibalization_discount
        assert a_input.operating_params.lease_term_months == common.lease_term_months
        assert a_input.custom_interest_rate == pytest.approx(common.annual_interest_rate + (0.015 if name == "stress_test" else 0))
        assert a_input.demand_multiplier == pytest.approx(common.demand_multiplier * {
            "base": 1, "optimistic": 1.15, "pessimistic": 0.8, "stress_test": 0.7}[name])
        assert a_input.custom_rent_amount == pytest.approx(common.monthly_rent * {
            "base": 1, "optimistic": 0.9, "pessimistic": 1, "stress_test": 1.15}[name])
        assert docs[1].scenarios[name].average_monthly_ebitda - docs[0].scenarios[name].average_monthly_ebitda == pytest.approx(-1000)
        for field in ("total_initial_capex", "total_initial_cash_outlay", "equity_investment",
                      "debt_financed", "average_monthly_revenue"):
            assert getattr(actual.metrics, field) == getattr(baseline.metrics, field)
        assert actual.metrics.average_monthly_ebitda - baseline.metrics.average_monthly_ebitda == pytest.approx(-1000)
        assert actual.metrics.breakeven_monthly_revenue > baseline.metrics.breakeven_monthly_revenue
        assert actual.metrics.breakeven_turns_per_day > baseline.metrics.breakeven_turns_per_day
        assert actual.metrics.breakeven_capacity_utilization > baseline.metrics.breakeven_capacity_utilization
        assert actual.unlevered_cash_flows[0] == baseline.unlevered_cash_flows[0]
        assert actual.levered_cash_flows[0] == baseline.levered_cash_flows[0]
        for a, b in zip(actual.monthly_schedule, baseline.monthly_schedule, strict=True):
            for field in ("month", "year", "calendar_month", "is_terminal", "ramp_multiplier",
                          "seasonality_multiplier", "total_cycles_count", "gross_revenue", "rent_expense",
                          "utilities_expense", "maintenance_expense", "equipment_depreciation",
                          "fitout_amortization", "interest_expense", "loan_principal_payment",
                          "total_debt_service", "remaining_loan_principal", "terminal_salvage_inflow",
                          "terminal_deposit_return", "terminal_decommissioning_outflow", "terminal_loan_payoff"):
                assert getattr(a, field) == getattr(b, field)
            assert a.store_operations_expense - b.store_operations_expense == pytest.approx(1000)
            assert a.total_opex - b.total_opex == pytest.approx(1000)
            assert a.ebitda - b.ebitda == pytest.approx(-1000)
            assert a.ebit - b.ebit == pytest.approx(-1000)
            assert a.levered_operating_cash_flow - b.levered_operating_cash_flow == pytest.approx(
                -1000 - (a.tax_expense - b.tax_expense), abs=0.02)
            assert a.net_levered_cash_flow - b.net_levered_cash_flow == pytest.approx(
                a.levered_operating_cash_flow - b.levered_operating_cash_flow, abs=0.02)
            assert a.net_unlevered_cash_flow - b.net_unlevered_cash_flow == pytest.approx(
                a.unlevered_operating_cash_flow - b.unlevered_operating_cash_flow, abs=0.02)
            if tax_rate == 0:
                assert a.tax_expense == b.tax_expense == 0
                assert a.unlevered_operating_cash_flow - b.unlevered_operating_cash_flow == pytest.approx(-1000)
                assert a.net_unlevered_cash_flow - b.net_unlevered_cash_flow == pytest.approx(-1000)
                assert a.net_levered_cash_flow - b.net_levered_cash_flow == pytest.approx(-1000)
        if tax_rate == 0:
            assert [a - b for a, b in zip(actual.unlevered_cash_flows, baseline.unlevered_cash_flows, strict=True)] == pytest.approx([0] + [-1000] * 36)
            assert [a - b for a, b in zip(actual.levered_cash_flows, baseline.levered_cash_flows, strict=True)] == pytest.approx([0] + [-1000] * 36)
    record_testsuite_property(f"insurance_delta_{entry}_{lower_insurance}_{tax_rate}", json.dumps({
        "documents": [doc.to_dict() for doc in docs], "actual_simulations": [{
            "operating_params": result.simulation_input.operating_params.to_dict(),
            "metrics": result.metrics.to_dict(), "schedule": [row.to_dict() for row in result.monthly_schedule],
            "unlevered_cash_flows": result.unlevered_cash_flows,
            "levered_cash_flows": result.levered_cash_flows} for result in results]}, sort_keys=True))


@pytest.mark.parametrize("entry", ["direct", "market_context"])
@pytest.mark.parametrize("insurance", [True, False, "0", -1, float("nan"), float("inf"), -float("inf"), 10**400])
def test_insurance_rejects_non_numeric_negative_nonfinite_and_overflow_before_simulation(entry, insurance):
    from modules.site_economics.application.context_inputs import SiteEconomicsInputError

    inputs = []

    class ObserveActualSimulator(SiteEconomicsSimulator):
        def simulate(self, value):
            inputs.append(value)
            return super().simulate(value)

    service = SiteEconomicsService(registry=synthetic_g2_registry(), simulator=ObserveActualSimulator())
    overrides = SimulationOverrides(insurance_annual_cost=insurance)
    with pytest.raises(SiteEconomicsInputError) as error:
        if entry == "direct":
            service.evaluate_site("synthetic-insurance-invalid", 25, 0, overrides=overrides)
        else:
            context = {"context_id": "synthetic-insurance-invalid-context", "identity": {"site_id": "synthetic-insurance-invalid"},
                "listing": {"status": "available", "average_area_ping": 25, "median_asking_rent_per_ping": 0},
                "demand": {"status": "available", "total_population": 15000, "density_per_sq_km": 8000},
                "competitor": {"status": "available", "active_competitors": 0, "competitor_density_per_sq_km": 0}}
            service.evaluate_site_market_context(context, overrides=overrides)
    assert error.value.field == "overrides.insurance_annual_cost"
    assert error.value.code == ("SITE_ECONOMICS_INPUT_REQUIRED" if type(insurance) in (bool, str) else "SITE_ECONOMICS_INPUT_INVALID")
    assert inputs == []


@pytest.mark.parametrize("entry", ["direct", "market_context"])
def test_explicit_insurance_does_not_bypass_original_g2_guard(entry):
    service = SiteEconomicsService()
    overrides = SimulationOverrides(insurance_annual_cost=0)
    with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
        if entry == "direct":
            service.evaluate_site("synthetic-insurance-guard", 25, 0, overrides=overrides)
        else:
            service.evaluate_site_market_context({"context_id": "synthetic-insurance-guard-context",
                "identity": {"site_id": "synthetic-insurance-guard"},
                "listing": {"average_area_ping": 25, "median_asking_rent_per_ping": 0},
                "demand": {"total_population": 15000, "density_per_sq_km": 8000},
                "competitor": {"active_competitors": 0, "competitor_density_per_sq_km": 0}}, overrides=overrides)


@pytest.mark.parametrize("mismatch", ["site", "tenant", "source_number"])
def test_explicit_insurance_preserves_context_identity_tenant_and_observation_checks(mismatch):
    from modules.site_economics.application.context_inputs import SiteEconomicsInputError

    context = {"context_id": "synthetic-insurance-scope-context", "tenant_id": "synthetic-tenant",
        "identity": {"site_id": "synthetic-insurance-scope"},
        "listing": {"average_area_ping": 25, "median_asking_rent_per_ping": 0},
        "demand": {"total_population": 15000, "density_per_sq_km": 8000},
        "competitor": {"active_competitors": 0, "competitor_density_per_sq_km": 0}}
    if mismatch == "source_number":
        context["listing"]["average_area_ping"] = True
    service = SiteEconomicsService(registry=synthetic_g2_registry())
    with pytest.raises(SiteEconomicsInputError) as error:
        service.evaluate_site_market_context(context,
            tenant_id="wrong-tenant" if mismatch == "tenant" else "synthetic-tenant",
            site_id="wrong-site" if mismatch == "site" else "synthetic-insurance-scope",
            overrides=SimulationOverrides(insurance_annual_cost=0))
    assert error.value.code == ("SITE_ECONOMICS_INPUT_REQUIRED" if mismatch == "source_number" else "SITE_ECONOMICS_CONTEXT_SCOPE_MISMATCH")


@pytest.mark.parametrize("entry", ["direct", "market_context"])
@pytest.mark.parametrize("debt", [0, 1])
def test_integer_numeric_roundtrip_through_real_service_and_all_four_results(
    entry, debt, record_testsuite_property,
):
    import hashlib
    import json

    from modules.site_economics.application.context_inputs import content_sha256

    # Integer source facts intentionally stay integer-encoded in the raw format
    # snapshot. This is not a change to the shared fixture or a business policy.
    spec = synthetic_g2_format()
    spec = replace(spec, format_version="2.2.0-numeric-engineering",
        tax_spec=replace(spec.tax_spec, corporate_tax_rate=0),
        residual_spec=replace(spec.residual_spec, equipment_salvage_ratio=0))
    registry = synthetic_g2_registry()
    registry.register(spec)
    format_json = json.dumps(spec.to_dict(), sort_keys=True)
    context = {"context_id": "synthetic-numeric-context", "tenant_id": "synthetic-tenant",
        "identity": {"site_id": "synthetic-numeric", "metadata": {"integer": 7, "flag": True}},
        "listing": {"average_area_ping": 25, "median_asking_rent_per_ping": 50},
        "demand": {"total_population": 15000, "density_per_sq_km": 8000},
        "competitor": {"active_competitors": 0, "competitor_density_per_sq_km": 0}}
    envelope = {"document_id": "synthetic-numeric-envelope", "tenant_id": "synthetic-tenant",
        "contexts": [context], "metadata": {"integer": 9, "flag": False}}
    context_json = json.dumps(envelope, sort_keys=True)
    results = []

    class ObserveActualSimulator(SiteEconomicsSimulator):
        def simulate(self, value):
            result = super().simulate(value)
            results.append(result)
            return result

    service = SiteEconomicsService(registry=registry, simulator=ObserveActualSimulator())
    documents = []
    for numeric_type in (int, float):
        overrides = SimulationOverrides(
            custom_equipment_capex=numeric_type(1500000), custom_fitout_capex=numeric_type(800000),
            debt_ratio=numeric_type(debt), annual_interest_rate=numeric_type(0),
            annual_discount_rate=numeric_type(0), demand_multiplier=numeric_type(1),
            competitor_discount=numeric_type(0), cannibalization_discount=numeric_type(0),
            insurance_annual_cost=numeric_type(0), lease_term_months=2)
        if entry == "direct":
            doc = service.evaluate_site("synthetic-numeric", numeric_type(25), numeric_type(1250),
                tenant_id="synthetic-tenant", overrides=overrides, horizon_months=4)
        else:
            # Explicit integers exercise the context override path, while the
            # original integer-valued observations remain content-bound as-is.
            overrides = replace(overrides, area_ping=numeric_type(25), monthly_rent=numeric_type(1250))
            doc = service.evaluate_site_market_context(envelope, tenant_id="synthetic-tenant",
                site_id="synthetic-numeric", overrides=overrides, horizon_months=4)
        documents.append(doc)
        encoded = doc.to_json()
        restored = SiteEconomicsDocument.from_json(encoded)
        validate_site_economics_document(doc)
        validate_site_economics_document(json.loads(encoded))
        assert restored.to_json() == encoded
        assert restored.digest == doc.digest == hashlib.sha256(
            json.dumps(doc.to_dict(), sort_keys=True).encode()).hexdigest()
        assert restored.to_dict() == doc.to_dict()
        assert doc.site_id == "synthetic-numeric" and doc.tenant_id == "synthetic-tenant"
        assert doc.format_code == "ODAY_G2" and doc.format_version == spec.format_version
        assert doc.metadata["target_format_sha256"] == content_sha256(spec.to_dict())
        assert json.dumps(doc.metadata["target_format_snapshot"], sort_keys=True) == format_json
        assert type(doc.metadata["target_format_snapshot"]["tax_spec"]["corporate_tax_rate"]) is int
        assert doc.metadata["production_admission"] == "not_established_by_simulation"
        if entry == "market_context":
            assert doc.source_market_context_id == context["context_id"]
            assert doc.source_market_context_sha256 == content_sha256(context)
            assert doc.metadata["source_market_context_document_sha256"] == content_sha256(envelope)
            assert doc.metadata["source_market_context_document_id"] == envelope["document_id"]
            assert doc.metadata["context_tenant_declared"] is True
            assert all(origin == "explicit_simulation_assumption" for origin in doc.metadata["input_origins"].values())
        else:
            assert doc.source_market_context_id is None and doc.source_market_context_sha256 is None
        assert restored.metadata == doc.metadata
        assert json.dumps(restored.metadata, sort_keys=True) == json.dumps(doc.metadata, sort_keys=True)
    assert len(results) == 8
    integer_doc, float_doc = documents
    assert type(integer_doc.assumptions.total_equipment_capex) is int
    assert type(integer_doc.assumptions.total_fitout_capex) is int
    assert type(integer_doc.metrics.total_initial_capex) is int
    assert type(integer_doc.monthly_schedule[-1].terminal_deposit_return) is int
    assert type(integer_doc.to_dict()["metrics"]["total_initial_capex"]) is float
    assert type(integer_doc.to_dict()["monthly_schedule"][-1]["terminal_deposit_return"]) is float
    # Metadata is deliberately outside the corrected output fields, even when
    # it contains the same rent/area amounts as the typed assumptions.
    assert type(integer_doc.metadata["operating_parameters_snapshot"]["monthly_base_rent"]) is int
    assert type(integer_doc.metadata["operating_parameters_snapshot"]["area_ping"]) is int
    assert type(integer_doc.metadata["operating_parameters_snapshot"]["lease_term_months"]) is int
    assert json.dumps(integer_doc.metadata["target_format_snapshot"], sort_keys=True) == format_json
    assert integer_doc.metrics.total_initial_capex == 2300000
    assert integer_doc.monthly_schedule[-1].terminal_deposit_return == 2500
    assert json.dumps(envelope, sort_keys=True) == context_json
    assert json.dumps(registry.get("ODAY_G2", spec.format_version).to_dict(), sort_keys=True) == format_json
    assert tuple(integer_doc.scenarios) == ("base", "optimistic", "pessimistic", "stress_test")
    for name, integer_result, float_result in zip(integer_doc.scenarios, results[:4], results[4:], strict=True):
        sim_input = integer_result.simulation_input
        assert sim_input.operating_params is results[0].simulation_input.operating_params
        assert sim_input.format_spec == spec
        assert sim_input.custom_equipment_capex == 1500000 and sim_input.custom_fitout_capex == 800000
        assert sim_input.custom_debt_ratio == debt and sim_input.annual_discount_rate == 0
        assert sim_input.custom_interest_rate == (0.015 if name == "stress_test" else 0)
        assert sim_input.operating_params.insurance_annual_cost == 0
        assert integer_result.monthly_schedule == float_result.monthly_schedule
        assert integer_result.unlevered_cash_flows == float_result.unlevered_cash_flows
        assert integer_result.levered_cash_flows == float_result.levered_cash_flows
        assert integer_result.metrics == float_result.metrics
        assert integer_result.decision == float_result.decision
        assert integer_doc.scenarios[name].levered_npv == integer_result.metrics.levered_npv
        assert integer_doc.scenarios[name].average_monthly_ebitda == integer_result.metrics.average_monthly_ebitda
        # Exercise canonical serialization of every actual scenario result,
        # not just the root document's base schedule.
        scenario_doc = replace(integer_doc, metrics=integer_result.metrics, decision=integer_result.decision,
            monthly_schedule=integer_result.monthly_schedule)
        assert SiteEconomicsDocument.from_json(scenario_doc.to_json()).to_json() == scenario_doc.to_json()
        assert SiteEconomicsDocument.from_json(scenario_doc.to_json()).digest == scenario_doc.digest
        assert json.dumps(integer_result.metrics.to_dict(), sort_keys=True) == json.dumps(float_result.metrics.to_dict(), sort_keys=True)
        assert json.dumps([row.to_dict() for row in integer_result.monthly_schedule], sort_keys=True) == json.dumps(
            [row.to_dict() for row in float_result.monthly_schedule], sort_keys=True)
        if debt == 0:
            assert integer_result.metrics.min_dscr is None and integer_result.metrics.average_dscr is None
        else:
            assert integer_result.metrics.simple_payback.payback_months == 0
    # Ignore only per-call identity/time and intentionally verbatim metadata in
    # this int-vs-float numerical control, not the financial outputs themselves.
    control = replace(float_doc, document_id=integer_doc.document_id, evaluated_at=integer_doc.evaluated_at,
        metadata=integer_doc.metadata)
    assert control.to_json() == integer_doc.to_json() and control.digest == integer_doc.digest
    record_testsuite_property(f"numeric_service_{entry}_{debt}", json.dumps({
        "documents": [doc.to_dict() for doc in documents], "actual_simulations": [{
            "metrics": result.metrics.to_dict(), "decision": result.decision.to_dict(),
            "schedule": [row.to_dict() for row in result.monthly_schedule],
            "operating_params": result.simulation_input.operating_params.to_dict(),
            "unlevered_cash_flows": result.unlevered_cash_flows,
            "levered_cash_flows": result.levered_cash_flows} for result in results]}, sort_keys=True))


@pytest.mark.parametrize("optional", [None, 0, 7])
def test_declared_numeric_output_contract_preserves_raw_metadata_and_typed_boundaries(optional):
    import hashlib
    import json
    from copy import deepcopy

    from modules.site_economics.infrastructure.durable import _validate_typed

    # Supplemental representation control, not an alternate financial result:
    # populate every declared float field with a legal integer. Real service
    # calculations are independently exercised above and by all retained R1 tests.
    doc = SiteEconomicsService(registry=synthetic_g2_registry()).evaluate_site(
        "synthetic-numeric-contract", 25, 1250, tenant_id="synthetic-tenant", horizon_months=1)
    assumption_numbers = dict.fromkeys(("monthly_base_rent", "area_ping", "total_equipment_capex",
        "total_fitout_capex", "total_initial_cash_outlay", "debt_ratio", "annual_interest_rate",
        "corporate_tax_rate", "equipment_salvage_ratio", "demand_multiplier", "competitor_discount",
        "cannibalization_discount"), 0)
    monthly_numbers = dict.fromkeys(("ramp_multiplier", "seasonality_multiplier", "total_cycles_count",
        "gross_revenue", "rent_expense", "utilities_expense", "maintenance_expense", "store_operations_expense",
        "total_opex", "ebitda", "equipment_depreciation", "fitout_amortization", "ebit", "interest_expense",
        "taxable_income", "tax_expense", "net_income", "loan_principal_payment", "total_debt_service",
        "remaining_loan_principal", "unlevered_operating_cash_flow", "levered_operating_cash_flow",
        "terminal_salvage_inflow", "terminal_deposit_return", "terminal_decommissioning_outflow",
        "terminal_loan_payoff", "net_unlevered_cash_flow", "net_levered_cash_flow", "cumulative_unlevered_cash_flow",
        "cumulative_levered_cash_flow", "cumulative_discounted_unlevered_cf", "cumulative_discounted_levered_cf"), 0)
    metric_numbers = dict.fromkeys(("annual_discount_rate", "total_initial_capex", "total_initial_cash_outlay",
        "equity_investment", "debt_financed", "unlevered_npv", "levered_npv", "average_monthly_revenue",
        "average_monthly_ebitda", "average_ebitda_margin", "average_monthly_net_income", "average_net_margin",
        "total_cumulative_levered_cash_flow", "total_cumulative_unlevered_cash_flow", "breakeven_monthly_revenue",
        "breakeven_turns_per_day", "breakeven_capacity_utilization", "roic_annualized",
        "cash_on_cash_return_annualized", "profitability_index"), 0)
    metric_optionals = dict.fromkeys(("unlevered_irr", "levered_irr", "min_dscr", "average_dscr"), optional)
    scenario_numbers = dict.fromkeys(("demand_multiplier", "competitor_discount", "monthly_rent",
        "levered_npv", "unlevered_npv", "average_monthly_ebitda"), 0)
    scenario_optionals = dict.fromkeys(("levered_irr", "simple_payback_months"), optional)
    payback = replace(doc.metrics.simple_payback, payback_months=optional)
    document = replace(doc, annual_discount_rate=0,
        assumptions=replace(doc.assumptions, **assumption_numbers),
        monthly_schedule=(replace(doc.monthly_schedule[0], **monthly_numbers),),
        metrics=replace(doc.metrics, **metric_numbers, **metric_optionals,
            simple_payback=payback, discounted_payback=payback),
        decision=replace(doc.decision, confidence_score=0),
        scenarios={name: replace(value, **scenario_numbers, **scenario_optionals) for name, value in doc.scenarios.items()},
        metadata={**doc.metadata, "raw": {"amount": 25, "flag": True, "nullable": None,
            "sequence": [0, 1, False], "nested": {"rate": 0}}})
    _validate_typed(document, SiteEconomicsDocument)
    wire = document.to_dict()
    assert type(wire["annual_discount_rate"]) is float
    for section, keys in ((wire["assumptions"], assumption_numbers), (wire["monthly_schedule"][0], monthly_numbers),
                          (wire["metrics"], metric_numbers), (wire["decision"], {"confidence_score": 0})):
        assert all(type(section[key]) is float for key in keys)
    for section, keys in ((wire["metrics"], metric_optionals), (wire["metrics"]["simple_payback"], {"payback_months": optional}),
                          (wire["metrics"]["discounted_payback"], {"payback_months": optional})):
        assert all(section[key] is None if optional is None else type(section[key]) is float for key in keys)
    for scenario in wire["scenarios"].values():
        assert all(type(scenario[key]) is float for key in scenario_numbers)
        assert all(scenario[key] is None if optional is None else type(scenario[key]) is float for key in scenario_optionals)
        assert type(scenario["is_payback_censored"]) is bool
    assert type(wire["horizon_months"]) is int and type(wire["metrics"]["horizon_months"]) is int
    assert type(wire["monthly_schedule"][0]["is_terminal"]) is bool
    assert all(type(wire["monthly_schedule"][0][key]) is int for key in ("month", "year", "calendar_month"))
    assert all(type(wire["assumptions"][key]) is int for key in (
        "loan_term_months", "lease_term_months", "lease_deposit_months", "rent_free_months"))
    assert type(wire["metrics"]["simple_payback"]["is_censored"]) is bool
    assert wire["metrics"]["simple_payback"]["censoring_type"] == payback.censoring_type.value
    assert type(wire["metrics"]["simple_payback"]["horizon_months"]) is int
    assert wire["decision"]["recommendation"] == document.decision.recommendation.value
    assert wire["decision"]["reasons"] == list(document.decision.reasons)
    assert wire["metadata"] == document.metadata
    assert json.dumps(wire["metadata"], sort_keys=True) == json.dumps(document.metadata, sort_keys=True)
    assert type(wire["metadata"]["raw"]["amount"]) is int
    encoded = document.to_json()
    restored = SiteEconomicsDocument.from_json(encoded)
    validate_site_economics_document(restored)
    assert restored.to_json() == encoded and restored.digest == document.digest
    assert document.digest == hashlib.sha256(json.dumps(wire, sort_keys=True).encode()).hexdigest()
    # Historical raw bytes/digests are evidence, never rewritten or repinned.
    # A corrected typed representation can legitimately have a DIFFERENT hash.
    raw = deepcopy(wire)
    raw["annual_discount_rate"] = 0
    raw["metrics"]["total_initial_capex"] = 0
    raw["monthly_schedule"][0]["terminal_deposit_return"] = 0
    raw_json = json.dumps(raw, sort_keys=True)
    raw_digest = hashlib.sha256(raw_json.encode()).hexdigest()
    read = SiteEconomicsDocument.from_json(raw_json)
    assert raw_digest != read.digest
    assert read.digest == document.digest
    assert json.dumps(raw, sort_keys=True) == raw_json
    assert read.metadata == raw["metadata"] and read.metadata["target_format_sha256"] == doc.metadata["target_format_sha256"]
    # Output conversion must not weaken the pre-existing typed trust boundary.
    for invalid in (True, "0", float("inf")):
        with pytest.raises(ValueError):
            _validate_typed(replace(document, annual_discount_rate=invalid), SiteEconomicsDocument)
        with pytest.raises(ValueError):
            _validate_typed(replace(document, decision=replace(document.decision, confidence_score=invalid)), SiteEconomicsDocument)
        with pytest.raises(ValueError):
            _validate_typed(replace(document, monthly_schedule=(replace(document.monthly_schedule[0], gross_revenue=invalid),)), SiteEconomicsDocument)
    with pytest.raises(ValueError):
        _validate_typed(replace(document, horizon_months=True), SiteEconomicsDocument)


# Camera/furniture values are deliberately synthetic engineering assumptions.
# Enum support supplies no supplier prices, useful-life policy, insurance-bundle
# allocation or production G2 admission; the original validation remains shared.
@pytest.mark.parametrize("kind", ["CAMERA_SYSTEM", "FURNITURE"])
def test_camera_furniture_use_original_exact_asset_fields_and_typed_validation(kind):
    from modules.site_economics import CapitalAssetKind, CapitalAssetSpec

    payload = dict(_synthetic_capital_asset_payload(),
        asset_id=f"SYNTHETIC-{kind}", asset_kind=kind)
    asset = CapitalAssetSpec.from_dict(payload)
    assert asset.asset_kind is CapitalAssetKind(kind)
    assert asset.to_dict() == payload
    assert len(asset.to_dict()) == 8
    # Representative new-kind controls through the SAME original constructor.
    for field, value in (("quantity", True), ("unit_capex", float("nan")),
                         ("useful_life_months", 0), ("monthly_fixed_operating_cost", -1)):
        with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
            CapitalAssetSpec.from_dict(dict(payload, **{field: value}))
    incomplete = dict(payload)
    incomplete.pop("useful_life_months")
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        CapitalAssetSpec.from_dict(incomplete)
    for unsupported in ("OTHER", "WASHER", "UNKNOWN"):
        with pytest.raises(ValueError, match="supported nonproductive capital asset kind"):
            CapitalAssetSpec.from_dict(dict(payload, asset_kind=unsupported))
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        replace(asset, asset_kind=MachineClass.OTHER)
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        replace(synthetic_g2_format(), capital_assets=(asset, asset))
    with pytest.raises(ValueError, match="CAPITAL_ASSET_INVALID"):
        replace(synthetic_g2_format(), capital_assets=(replace(asset,
            asset_id=WASHER_LARGE_20KG_V1.model_id),))


@pytest.mark.parametrize("entry", ["direct", "market_context"])
def test_camera_furniture_roundtrip_and_once_only_costs_in_actual_service_scenarios(
    entry, record_testsuite_property,
):
    import json

    from modules.site_economics.application.context_inputs import content_sha256

    base = synthetic_g2_format()
    base = replace(base, format_version="2.3.0-camera-furniture-engineering",
        tax_spec=replace(base.tax_spec, corporate_tax_rate=0))
    payloads = [dict(_synthetic_capital_asset_payload(),
        asset_id="SYNTHETIC-CAMERA", asset_kind="CAMERA_SYSTEM", quantity=2,
        unit_capex=1200, useful_life_months=2, residual_value_ratio=0.25,
        monthly_fixed_operating_cost=7),
        dict(_synthetic_capital_asset_payload(), asset_id="SYNTHETIC-FURNITURE",
        asset_kind="FURNITURE", quantity=3, unit_capex=800, useful_life_months=3,
        residual_value_ratio=0.5, monthly_fixed_operating_cost=11)]
    raw = dict(base.to_dict(), capital_assets=payloads)
    spec = TargetFormatSpec.from_dict(json.loads(json.dumps(raw)))
    assert spec.to_dict() == raw
    assert spec.machine_mix == base.machine_mix
    assert spec.machine_mix.machine_counts_by_class == {"COMBO": 6}
    registry = TargetFormatRegistry()
    registry.register(spec)
    registry.register(TargetFormatSpec.from_dict(raw))  # Identical replay only.
    for index in (0, 1):
        changed = list(spec.capital_assets)
        changed[index] = replace(changed[index], monthly_fixed_operating_cost=99)
        with pytest.raises(ValueError, match="TARGET_FORMAT_IMMUTABLE_VERSION"):
            registry.register(replace(spec, capital_assets=tuple(changed)))
    assert registry.get("ODAY_G2", spec.format_version) == spec

    context = {"context_id": "synthetic-camera-furniture-context",
        "tenant_id": "synthetic-tenant", "identity": {"site_id": "synthetic-camera-furniture"},
        "listing": {"average_area_ping": 25, "median_asking_rent_per_ping": 0},
        "demand": {"total_population": 15000, "density_per_sq_km": 8000},
        "competitor": {"active_competitors": 0, "competitor_density_per_sq_km": 0}}
    context_before = json.dumps(context, sort_keys=True)
    documents, runs = [], []
    # Local test registries only: no mutation of the product's global catalog.
    for selected in (base, spec):
        local_registry = TargetFormatRegistry()
        local_registry.register(selected)
        results = []

        class ObserveActualSimulator(SiteEconomicsSimulator):
            def simulate(self, value, *, observed_results=results):
                result = super().simulate(value)
                observed_results.append(result)
                return result

        service = SiteEconomicsService(registry=local_registry, simulator=ObserveActualSimulator())
        overrides = SimulationOverrides(debt_ratio=0, lease_term_months=7)
        if entry == "direct":
            doc = service.evaluate_site("synthetic-camera-furniture", 25, 0,
                tenant_id="synthetic-tenant", overrides=overrides, horizon_months=4)
        else:
            doc = service.evaluate_site_market_context(context, tenant_id="synthetic-tenant",
                overrides=overrides, horizon_months=4)
        assert len(results) == 4
        assert tuple(doc.scenarios) == ("base", "optimistic", "pessimistic", "stress_test")
        assert all(result.simulation_input.format_spec == selected for result in results)
        assert doc.metadata["target_format_snapshot"] == selected.to_dict()
        assert doc.metadata["target_format_sha256"] == content_sha256(selected.to_dict())
        assert doc.metadata["production_admission"] == "not_established_by_simulation"
        assert doc.assumptions.lease_term_months == 7
        assert doc.engine_version == "site-economics-simulator-v1.2.0"
        assert doc.contract_version == "1.0.0"
        if entry == "market_context":
            assert doc.source_market_context_sha256 == content_sha256(context)
        validate_site_economics_document(doc)
        restored = SiteEconomicsDocument.from_json(doc.to_json())
        assert restored.to_json() == doc.to_json() and restored.digest == doc.digest
        assert TargetFormatSpec.from_dict(restored.metadata["target_format_snapshot"]) == selected
        documents.append(doc)
        runs.append(results)
    assert json.dumps(context, sort_keys=True) == context_before
    assert documents[1].metadata["capital_assets_cost_policy"] == "explicit-nonlaundry-capital-v1"
    assert documents[1].metadata["ancillary_sales_admission"] == "not_established_by_capital_costs"
    assert documents[1].metadata["target_format_snapshot"]["capital_assets"] == payloads
    assert documents[1].assumptions.total_equipment_capex == base.total_equipment_capex + 4800
    for name, original, actual in zip(documents[1].scenarios, *runs, strict=True):
        assert actual.metrics.total_initial_capex - original.metrics.total_initial_capex == 4800
        assert actual.metrics.total_initial_cash_outlay - original.metrics.total_initial_cash_outlay == 4800
        assert actual.metrics.average_monthly_revenue == original.metrics.average_monthly_revenue
        assert actual.metrics.average_monthly_ebitda - original.metrics.average_monthly_ebitda == pytest.approx(-47)
        assert [a - b for a, b in zip(actual.unlevered_cash_flows,
            original.unlevered_cash_flows, strict=True)] == pytest.approx([-4800, -47, -47, -47, 1753])
        assert [a - b for a, b in zip(actual.levered_cash_flows,
            original.levered_cash_flows, strict=True)] == pytest.approx([-4800, -47, -47, -47, 1753])
        for a, b, depreciation in zip(actual.monthly_schedule, original.monthly_schedule,
                                     (1300, 1300, 400, 0), strict=True):
            for field in ("total_cycles_count", "gross_revenue", "utilities_expense",
                          "maintenance_expense", "rent_expense", "fitout_amortization"):
                assert getattr(a, field) == getattr(b, field)
            assert a.store_operations_expense - b.store_operations_expense == pytest.approx(47)
            assert a.total_opex - b.total_opex == pytest.approx(47)
            assert a.equipment_depreciation - b.equipment_depreciation == pytest.approx(depreciation, abs=0.01)
            assert a.terminal_salvage_inflow - b.terminal_salvage_inflow == (1800 if a.is_terminal else 0)
        assert documents[1].scenarios[name].levered_npv == actual.metrics.levered_npv
        assert documents[1].scenarios[name].unlevered_npv == actual.metrics.unlevered_npv
        scenario_doc = replace(documents[1], metrics=actual.metrics, decision=actual.decision,
            monthly_schedule=actual.monthly_schedule)
        assert SiteEconomicsDocument.from_json(scenario_doc.to_json()).digest == scenario_doc.digest
    import sys

    record_testsuite_property(f"camera_furniture_actual_flow_{entry}", json.dumps({
        "test_source": __file__, "interpreter": sys.executable,
        "loaded_project_sources": {name: str(module.__file__) for name, module in sys.modules.copy().items()
            if name.startswith(("modules.", "shared.", "packages.", "solver.", "tests."))
            and getattr(module, "__file__", None)},
        "documents": [doc.to_dict() for doc in documents],
        "actual_simulations": [[{"metrics": result.metrics.to_dict(),
            "schedule": [row.to_dict() for row in result.monthly_schedule],
            "unlevered_cash_flows": result.unlevered_cash_flows,
            "levered_cash_flows": result.levered_cash_flows} for result in results]
            for results in runs]}, sort_keys=True))


def test_financial_basis_version_readback_and_fail_closed_validation() -> None:
    from modules.site_economics.application.context_inputs import SiteEconomicsInputError
    from modules.site_economics.infrastructure.repositories import (
        InMemorySiteEconomicsRepository,
    )

    service = SiteEconomicsService(registry=synthetic_g2_registry())
    repo = InMemorySiteEconomicsRepository()
    as_of = "2026-12-02T00:00:00+00:00"
    context = {
        "context_id": "ctx-basis-001",
        "tenant_id": "tenant-basis-001",
        "as_of": as_of,
        "currency": "TWD",
        "period_grain": "month",
        "period_key": "2026-12",
        "dataset_version": "sim-unified-v1",
        "identity": {"site_id": "SITE-BASIS-001"},
        "listing": {"average_area_ping": 25.0, "median_asking_rent_per_ping": 2_000.0},
        "demand": {"total_population": 20_000.0, "density_per_sq_km": 12_000.0},
        "competitor": {"active_competitors": 1, "competitor_density_per_sq_km": 1.0},
        "rent": {"median_rent_per_ping": 2_000.0},
    }

    direct_doc = service.evaluate_site(
        site_id="SITE-BASIS-001",
        area_ping=25.0,
        monthly_rent=50_000.0,
        tenant_id="tenant-basis-001",
        as_of=as_of,
        currency="TWD",
        source_version="sim-unified-v1",
    )
    ctx_doc = service.evaluate_site_market_context(
        context,
        tenant_id="tenant-basis-001",
    )
    repo.save(ctx_doc)
    loaded = repo.get_by_document_id(ctx_doc.document_id)
    assert loaded is not None
    restored = SiteEconomicsDocument.from_dict(loaded.to_dict())
    for doc in (direct_doc, ctx_doc, restored):
        basis = doc.metadata["financial_basis"]
        assert basis["as_of"] == as_of
        assert basis["currency"] == "TWD"
        assert basis["period_unit"] == "month"
        assert basis["period_grain"] == "month"
        assert basis["horizon_months"] == 60
        assert basis["lease_term_months"] == 60
        assert basis["source_version"] == "sim-unified-v1"
        assert basis["assumption_version"]
        assert len(basis["assumptions_sha256"]) == 64
        assert basis["valuation_perspective"] == "greenfield_cashflow_dcf_tax_shield"
        assert basis["depreciation_semantics"] == "straight_line_tax_shield_over_useful_life"
    assert ctx_doc.metadata["financial_basis"]["period_key"] == "2026-12"
    assert restored.metadata["financial_basis"] == ctx_doc.metadata["financial_basis"]

    # Fail-closed validation on invalid/mismatched as_of, currency, and source_version.
    with pytest.raises(SiteEconomicsInputError, match="SITE_ECONOMICS_AS_OF_INVALID"):
        service.evaluate_site("SITE-BASIS-001", 25.0, 50_000.0, as_of="2026-12-02T00:00:00")
    with pytest.raises(SiteEconomicsInputError, match="SITE_ECONOMICS_AS_OF_MISMATCH"):
        service.evaluate_site_market_context(
            context, tenant_id="tenant-basis-001", as_of="2026-12-03T00:00:00+00:00"
        )
    with pytest.raises(SiteEconomicsInputError, match="SITE_ECONOMICS_CURRENCY_UNSUPPORTED"):
        service.evaluate_site("SITE-BASIS-001", 25.0, 50_000.0, currency="USD")
    with pytest.raises(SiteEconomicsInputError, match="SITE_ECONOMICS_CURRENCY_MISMATCH"):
        service.evaluate_site_market_context(
            {**context, "currency": "USD"}, tenant_id="tenant-basis-001"
        )
    with pytest.raises(SiteEconomicsInputError, match="SITE_ECONOMICS_SOURCE_VERSION_MISMATCH"):
        service.evaluate_site_market_context(
            context, tenant_id="tenant-basis-001", source_version="sim-other-v2"
        )

    # Boundary scenarios on the same versioned basis produce distinct assumption hashes.
    base_doc = service.evaluate_site_market_context(context, tenant_id="tenant-basis-001")
    rev_down = service.evaluate_site_market_context(
        context,
        tenant_id="tenant-basis-001",
        overrides=SimulationOverrides(demand_multiplier=0.75),
    )
    cost_up = service.evaluate_site_market_context(
        context,
        tenant_id="tenant-basis-001",
        overrides=SimulationOverrides(monthly_rent=75_000.0, insurance_annual_cost=45_000.0),
    )
    early_exit = service.evaluate_site_market_context(
        context,
        tenant_id="tenant-basis-001",
        horizon_months=36,
        overrides=SimulationOverrides(lease_term_months=36),
    )
    negative_cf = service.evaluate_site_market_context(
        context,
        tenant_id="tenant-basis-001",
        horizon_months=36,
        overrides=SimulationOverrides(demand_multiplier=0.0, monthly_rent=500_000.0, lease_term_months=36),
    )
    assert negative_cf.metrics.levered_irr is None
    assert negative_cf.metrics.simple_payback.is_censored is True
    assert negative_cf.metrics.simple_payback.payback_months is None
    hashes = [
        doc.metadata["financial_basis"]["assumptions_sha256"]
        for doc in (base_doc, rev_down, cost_up, early_exit, negative_cf)
    ]
    digests = [doc.digest for doc in (base_doc, rev_down, cost_up, early_exit, negative_cf)]
    assert len(set(hashes)) == 5
    assert len(set(digests)) == 5
