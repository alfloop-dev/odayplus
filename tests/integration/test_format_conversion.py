"""Integration and counterfactual acceptance tests for FORMAT_CONVERSION (WP-31 Stage B).

Scope & disclaimer:
- All conversion events, downtime durations, Capex, salvage/disposal values, and
  conversion ramp curves exercised here are explicitly labeled SIMULATED inputs
  (see docs/evidence/human-decisions/ODP-FORMAT-CONVERSION-IMPLEMENTATION-001/SIMULATED_ASSUMPTIONS.md).
- Passing these offline tests proves the production contract, SQLite/PostgreSQL
  migration contract, idempotency rules, and brownfield simulator arithmetic on
  simulated inputs ONLY. It does NOT claim that real H04 data was provided or
  that live/business acceptance was performed.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from modules.site_economics.application.format_conversion import (
    FormatConversionService,
    load_conversion_bundle,
)
from modules.site_economics.domain.format_conversion import (
    FORMAT_CONVERSION_EVENT_TYPE,
    ConversionRampCurveRegistry,
    FormatConversionConflictError,
    FormatConversionEvent,
    FormatConversionStoreNotFoundError,
    FormatConversionValidationError,
    validate_format_conversion_event,
)
from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    build_accepted_g2_v2,
    build_default_flagship_v1,
    build_default_g3_compact_v1,
)
from modules.site_economics.domain.models import (
    RampCurveSpec,
    SiteOperatingParameters,
    TaxSpec,
)
from modules.site_economics.domain.simulator import (
    ConversionSimulationInput,
    SimulationInput,
    SiteEconomicsSimulator,
)
from modules.site_economics.infrastructure.repositories import (
    InMemoryFormatConversionRepository,
)
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.format_conversions import (
    SqlFormatConversionRepository,
)
from shared.infrastructure.persistence.postgresql import PostgresEngine
from tests.integration.test_intake_registry_calendar_postgresql import _upgrade
from tests.site_economics_fixtures import synthetic_g2_format, synthetic_g2_registry

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = (
    ROOT
    / "docs"
    / "evidence"
    / "human-decisions"
    / "ODP-FORMAT-CONVERSION-IMPLEMENTATION-001"
)
SIMULATED_BUNDLE_PATH = EVIDENCE_DIR / "simulated-conversion-events.json"
PG_MIGRATION_PATH = ROOT / "infra" / "db" / "migrations" / "000038_store_format_conversions.sql"
SQLITE_MIGRATION_PATH = (
    ROOT / "infra" / "db" / "migrations" / "000038_store_format_conversions_sqlite.sql"
)

SIM_TENANT_ID = "11111111-1111-4111-8111-111111111111"
OTHER_TENANT_ID = "99999999-9999-4999-8999-999999999999"
SIM_BRAND_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_BRAND_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
STORE_A_ID = "22222222-2222-4222-8222-222222222201"
STORE_B_ID = "22222222-2222-4222-8222-222222222202"
STORE_C_ID = "22222222-2222-4222-8222-222222222203"
OTHER_STORE_ID = "22222222-2222-4222-8222-222222222299"


def _seed_sqlite_stores(engine: SqliteEngine) -> None:
    """Insert deterministic simulated tenants, brands, and stores for FK integrity."""
    with engine.transaction():
        for tenant_id, tenant_name in (
            (SIM_TENANT_ID, "Simulated Tenant Alpha"),
            (OTHER_TENANT_ID, "Simulated Tenant Beta"),
        ):
            engine.execute(
                "INSERT INTO tenants(tenant_id, tenant_name, status) VALUES (?, ?, 'active')",
                (tenant_id, tenant_name),
            )
        engine.execute(
            "INSERT INTO brands(brand_id, tenant_id, brand_code, brand_name) VALUES (?, ?, ?, ?)",
            (SIM_BRAND_ID, SIM_TENANT_ID, "ODAY_SIM", "ODay Simulated Brand"),
        )
        engine.execute(
            "INSERT INTO brands(brand_id, tenant_id, brand_code, brand_name) VALUES (?, ?, ?, ?)",
            (OTHER_BRAND_ID, OTHER_TENANT_ID, "ODAY_OTHER", "ODay Other Brand"),
        )
        for store_id, tenant_id, brand_id, name, fmt in (
            (STORE_A_ID, SIM_TENANT_ID, SIM_BRAND_ID, "Sim Store A", "ODAY_G3_COMPACT"),
            (STORE_B_ID, SIM_TENANT_ID, SIM_BRAND_ID, "Sim Store B", "ODAY_FLAGSHIP"),
            (STORE_C_ID, SIM_TENANT_ID, SIM_BRAND_ID, "Sim Store C", "ODAY_G3_COMPACT"),
            (OTHER_STORE_ID, OTHER_TENANT_ID, OTHER_BRAND_ID, "Other Store", "ODAY_G3_COMPACT"),
        ):
            engine.execute(
                "INSERT INTO stores(store_id, tenant_id, brand_id, store_name, store_status, store_format_code) "
                "VALUES (?, ?, ?, ?, 'open', ?)",
                (store_id, tenant_id, brand_id, name, fmt),
            )


def _flagship_operating_params() -> SiteOperatingParameters:
    return SiteOperatingParameters(
        monthly_base_rent=95_000.0,
        area_ping=45.0,
        lease_term_months=60,
        rent_free_months=0,
    )


def _compact_operating_params() -> SiteOperatingParameters:
    return SiteOperatingParameters(
        monthly_base_rent=45_000.0,
        area_ping=18.0,
        lease_term_months=60,
        rent_free_months=0,
    )


def _g2_operating_params() -> SiteOperatingParameters:
    return SiteOperatingParameters(
        monthly_base_rent=65_000.0,
        area_ping=25.0,
        lease_term_months=60,
        rent_free_months=0,
    )


def _make_event_dict(
    *,
    event_id: str | None = None,
    store_id: str = STORE_A_ID,
    tenant_id: str = SIM_TENANT_ID,
    from_format_code: str = "ODAY_G3_COMPACT",
    to_format_code: str = "ODAY_FLAGSHIP",
    remodeling_capex: float = 2_400_000.0,
    downtime_days: int = 30,
    residual_value: float | None = 360_000.0,
    disposal_cost: float | None = 95_000.0,
    daily_baseline_revenue: float | None = 14_500.0,
    ramp_months: int | None = 4,
    ramp_curve_id: str | None = "CONV-RAMP-UPGRADE-SIM-V1",
    include_idempotency_key: bool = True,
    idempotency_key: str | None = None,
    recorded_at: str = "2026-03-15T08:00:00+00:00",
) -> dict:
    payload: dict = {
        "event_id": event_id or str(uuid4()),
        "event_type": FORMAT_CONVERSION_EVENT_TYPE,
        "store_id": store_id,
        "tenant_id": tenant_id,
        "from_format_code": from_format_code,
        "to_format_code": to_format_code,
        "conversion_start_date": "2026-04-01",
        "conversion_completed_date": "2026-05-01",
        "remodeling_capex": remodeling_capex,
        "downtime_days": downtime_days,
        "residual_value": residual_value,
        "disposal_cost": disposal_cost,
        "effective_date": "2026-05-01",
        "closure_start_date": "2026-04-01",
        "closure_end_date": "2026-05-01",
        "ramp_months": ramp_months,
        "ramp_curve_id": ramp_curve_id,
        "daily_baseline_revenue": daily_baseline_revenue,
        "conversion_reason": "UPGRADE",
        "approved_by": None,
        "event_source": "simulated_store_ops_erp",
        "event_source_version": "1.0.0-simulated",
        "recorded_at": recorded_at,
        "metadata": {
            "data_provenance": "SIMULATED",
            "simulated": True,
        },
    }
    if include_idempotency_key:
        payload["idempotency_key"] = idempotency_key
    return payload


# ---------------------------------------------------------------------------
# End-to-End Production Path on Documented SIMULATED Bundle
# ---------------------------------------------------------------------------


def test_end_to_end_simulated_bundle_load_persist_restart_and_simulate(tmp_path: Path) -> None:
    """Load SIMULATED_ASSUMPTIONS bundle through the exact production path and verify restart durability."""
    db_path = tmp_path / "format_conversion.sqlite"
    engine = SqliteEngine(db_path)
    _seed_sqlite_stores(engine)

    registry = synthetic_g2_registry()
    repo = SqlFormatConversionRepository(engine, format_registry=registry)
    service = FormatConversionService(repo, format_registry=registry)

    bundle, write_results = service.load_and_ingest_bundle(SIMULATED_BUNDLE_PATH)
    assert bundle.data_provenance == "SIMULATED"
    assert len(write_results) == 4
    assert all(res.created for res in write_results)
    assert all(ev.approved_by is None for ev in bundle.events)
    assert all(ev.is_simulated_data for ev in bundle.events)

    # Re-ingesting the same bundle must be completely idempotent (zero duplicates).
    _, replay_results = service.load_and_ingest_bundle(SIMULATED_BUNDLE_PATH)
    assert all(not res.created and res.deduplicated_by == "event_id" for res in replay_results)
    engine.close()

    # Reopen SQLite database to confirm restart durability.
    reopened_engine = SqliteEngine(db_path)
    try:
        reopened_repo = SqlFormatConversionRepository(reopened_engine, format_registry=registry)
        reopened_service = FormatConversionService(reopened_repo, format_registry=registry)
        for curve in bundle.ramp_curves:
            reopened_service.register_ramp_curve(curve)

        stored = reopened_repo.list_by_tenant(SIM_TENANT_ID)
        assert len(stored) == 4

        # Case 1: ODAY_G3_COMPACT -> ODAY_FLAGSHIP
        ev1 = reopened_repo.get_by_event_id(
            "33333333-3333-4333-8333-333333333301", tenant_id=SIM_TENANT_ID
        )
        assert ev1 is not None
        res1 = reopened_service.simulate_event(ev1, _flagship_operating_params())
        assert res1.is_fully_quantified is True
        assert res1.unquantified_fields == ()
        assert res1.net_capex == pytest.approx(2_135_000.0)
        assert res1.downtime_loss == pytest.approx(435_000.0)
        assert res1.data_provenance == "SIMULATED"
        assert "SIMULATED_INPUTS_ONLY" in res1.decision.risk_flags
        assert res1.metrics is not None
        assert res1.metrics.total_initial_capex == pytest.approx(2_135_000.0)
        assert len(res1.monthly_schedule) == 60
        assert res1.monthly_schedule[0].ramp_multiplier == pytest.approx(0.65)
        assert res1.monthly_schedule[1].ramp_multiplier == pytest.approx(0.80)
        assert res1.monthly_schedule[2].ramp_multiplier == pytest.approx(0.92)
        assert res1.monthly_schedule[3].ramp_multiplier == pytest.approx(1.00)

        # Case 2: ODAY_FLAGSHIP -> ODAY_G3_COMPACT (null idempotency_key)
        ev2 = reopened_repo.get_by_event_id(
            "33333333-3333-4333-8333-333333333302", tenant_id=SIM_TENANT_ID
        )
        assert ev2 is not None
        assert ev2.idempotency_key is None
        res2 = reopened_service.simulate_event(ev2, _compact_operating_params())
        assert res2.is_fully_quantified is True
        assert res2.net_capex == pytest.approx(535_000.0)
        assert res2.downtime_loss == pytest.approx(336_000.0)
        assert res2.monthly_schedule[0].ramp_multiplier == pytest.approx(0.75)

        # Case 3: ODAY_G3_COMPACT -> ODAY_G2 (explicit 6-combo spec passes; incomplete G2 v2 refuses)
        ev3 = reopened_repo.get_by_event_id(
            "33333333-3333-4333-8333-333333333303", tenant_id=SIM_TENANT_ID
        )
        assert ev3 is not None
        res3 = reopened_service.simulate_event(
            ev3, _g2_operating_params(), target_format_spec=synthetic_g2_format()
        )
        assert res3.is_fully_quantified is True
        assert res3.net_capex == pytest.approx(1_415_000.0)
        assert res3.downtime_loss == pytest.approx(304_500.0)
        with pytest.raises(ValueError, match="ODAY_G2_CONFIGURATION_REQUIRED"):
            reopened_service.simulate_event(
                ev3, _g2_operating_params(), target_format_spec=build_accepted_g2_v2()
            )

        # Case 4: Planned event with null financial & ramp fields stays unquantified
        ev4 = reopened_repo.get_by_event_id(
            "33333333-3333-4333-8333-333333333304", tenant_id=SIM_TENANT_ID
        )
        assert ev4 is not None
        res4 = reopened_service.simulate_event(ev4, _flagship_operating_params())
        assert res4.is_fully_quantified is False
        assert set(res4.unquantified_fields) == {
            "residual_value",
            "disposal_cost",
            "daily_baseline_revenue",
            "ramp_months",
            "ramp_curve_id",
        }
        assert res4.net_capex is None
        assert res4.downtime_loss is None
        assert res4.metrics is None
        assert res4.monthly_schedule == ()
        assert "UNQUANTIFIED_CONVERSION_INPUTS" in res4.decision.risk_flags
    finally:
        reopened_engine.close()


# ---------------------------------------------------------------------------
# Acceptance Test 1: Controlled Downtime Verification (R6 single-variable)
# ---------------------------------------------------------------------------


def test_acceptance_1_controlled_downtime_lowers_year1_ncf_and_extends_payback() -> None:
    """Hold every other financial input fixed; vary ONLY downtime_days.

    Higher downtime_days MUST strictly lower Year-1 net cash flow and MUST NOT
    shorten payback. Zero-vs-30-day payback difference must be quantifiable.
    """
    simulator = SiteEconomicsSimulator()
    target_spec = build_default_flagship_v1()
    conv_ramp = RampCurveSpec(
        spec_id="CONV-RAMP-UPGRADE-SIM-V1",
        version="1.0.0-simulated",
        monthly_multipliers=(0.65, 0.80, 0.92, 1.00),
    )
    params = _flagship_operating_params()

    def run_for_downtime(days: int, *, tax_rate: float | None = None):
        spec = target_spec
        if tax_rate is not None:
            spec = replace(
                target_spec,
                tax_spec=TaxSpec(spec_id="TAX-CTRL", version="1.0.0", corporate_tax_rate=tax_rate),
            )
        return simulator.simulate_conversion(
            ConversionSimulationInput(
                store_id=STORE_A_ID,
                tenant_id=SIM_TENANT_ID,
                from_format_code="ODAY_G3_COMPACT",
                target_format_spec=spec,
                operating_params=params,
                remodeling_capex=2_400_000.0,
                downtime_days=days,
                residual_value=360_000.0,
                disposal_cost=95_000.0,
                daily_baseline_revenue=14_500.0,
                ramp_months=4,
                ramp_curve_id=conv_ramp.spec_id,
                conversion_ramp_spec=conv_ramp,
                data_provenance="SIMULATED",
            )
        )

    r0 = run_for_downtime(0)
    r15 = run_for_downtime(15)
    r30 = run_for_downtime(30)
    r45 = run_for_downtime(45)

    for res, expected_days in ((r0, 0), (r15, 15), (r30, 30), (r45, 45)):
        assert res.is_fully_quantified is True
        assert res.downtime_loss == pytest.approx(14_500.0 * expected_days)
        assert sum(res.monthly_downtime_losses) == pytest.approx(14_500.0 * expected_days, abs=0.05)

    # Strictly lower Year-1 net cash flow (both unlevered and levered) as downtime rises.
    assert r0.year1_net_unlevered_cash_flow > r15.year1_net_unlevered_cash_flow
    assert r15.year1_net_unlevered_cash_flow > r30.year1_net_unlevered_cash_flow
    assert r30.year1_net_unlevered_cash_flow > r45.year1_net_unlevered_cash_flow

    assert r0.year1_net_levered_cash_flow > r15.year1_net_levered_cash_flow
    assert r15.year1_net_levered_cash_flow > r30.year1_net_levered_cash_flow
    assert r30.year1_net_levered_cash_flow > r45.year1_net_levered_cash_flow

    # Payback must not shorten and 30d vs 0d payback difference must be quantifiable.
    assert r0.metrics is not None and r30.metrics is not None
    assert r0.metrics.simple_payback.payback_months is not None
    assert r30.metrics.simple_payback.payback_months is not None
    payback_delta = (
        r30.metrics.simple_payback.payback_months - r0.metrics.simple_payback.payback_months
    )
    assert payback_delta > 0.0
    assert r45.metrics is not None
    if not r45.metrics.simple_payback.is_censored:
        assert (
            r45.metrics.simple_payback.payback_months >= r30.metrics.simple_payback.payback_months
        )

    # Zero-tax decomposition: a 30-day closure costs the baseline downtime_loss
    # exactly once PLUS the new-format trading forgone while closed (the store is
    # closed for business, so it cannot also earn new-format revenue).
    r0_notax = run_for_downtime(0, tax_rate=0.0)
    r30_notax = run_for_downtime(30, tax_rate=0.0)
    ncf_delta = r0_notax.year1_net_unlevered_cash_flow - r30_notax.year1_net_unlevered_cash_flow

    def year1_operating_margin(res) -> float:
        return sum(item.gross_revenue - item.total_opex for item in res.monthly_schedule[:12])

    forgone_trading = year1_operating_margin(r0_notax) - year1_operating_margin(r30_notax)
    assert forgone_trading > 0.0
    assert ncf_delta == pytest.approx(14_500.0 * 30 + forgone_trading, abs=0.5)
    assert ncf_delta > 14_500.0 * 30


# ---------------------------------------------------------------------------
# Acceptance Test 2: Residual Value & Disposal Cost Verification
# ---------------------------------------------------------------------------


def test_acceptance_2_residual_value_proportionally_reduces_net_capex() -> None:
    """Higher residual_value reduces net_capex dollar-for-dollar; higher disposal_cost increases it."""
    simulator = SiteEconomicsSimulator()
    target_spec = build_default_flagship_v1()
    conv_ramp = RampCurveSpec(
        spec_id="CONV-RAMP-UPGRADE-SIM-V1",
        version="1.0.0-simulated",
        monthly_multipliers=(0.65, 0.80, 0.92, 1.00),
    )
    params = _flagship_operating_params()

    def run(*, residual: float, disposal: float):
        return simulator.simulate_conversion(
            ConversionSimulationInput(
                store_id=STORE_A_ID,
                tenant_id=SIM_TENANT_ID,
                from_format_code="ODAY_G3_COMPACT",
                target_format_spec=target_spec,
                operating_params=params,
                remodeling_capex=2_400_000.0,
                downtime_days=20,
                residual_value=residual,
                disposal_cost=disposal,
                daily_baseline_revenue=14_500.0,
                ramp_months=4,
                ramp_curve_id=conv_ramp.spec_id,
                conversion_ramp_spec=conv_ramp,
                data_provenance="SIMULATED",
            )
        )

    low_res = run(residual=0.0, disposal=95_000.0)
    mid_res = run(residual=250_000.0, disposal=95_000.0)
    high_res = run(residual=500_000.0, disposal=95_000.0)
    higher_disposal = run(residual=250_000.0, disposal=145_000.0)

    # Exact 1:1 linear reduction in net_capex and initial outlay.
    assert low_res.net_capex == pytest.approx(2_495_000.0)
    assert mid_res.net_capex == pytest.approx(2_245_000.0)
    assert high_res.net_capex == pytest.approx(1_995_000.0)
    assert low_res.net_capex - mid_res.net_capex == pytest.approx(250_000.0)
    assert mid_res.net_capex - high_res.net_capex == pytest.approx(250_000.0)
    assert higher_disposal.net_capex - mid_res.net_capex == pytest.approx(50_000.0)

    assert low_res.metrics is not None and mid_res.metrics is not None and high_res.metrics is not None
    assert low_res.metrics.total_initial_capex - mid_res.metrics.total_initial_capex == pytest.approx(
        250_000.0
    )
    assert high_res.metrics.levered_npv > mid_res.metrics.levered_npv > low_res.metrics.levered_npv
    assert (
        high_res.metrics.unlevered_npv > mid_res.metrics.unlevered_npv > low_res.metrics.unlevered_npv
    )


# ---------------------------------------------------------------------------
# Acceptance Test 3 & 3b: Replay Idempotency & Secondary idempotency_key (R7)
# ---------------------------------------------------------------------------


def test_acceptance_3_event_replay_idempotency_no_duplicate_costs(tmp_path: Path) -> None:
    """Replaying the same event_id MUST NOT duplicate stored rows or conversion cost entries."""
    engine = SqliteEngine(tmp_path / "replay.sqlite")
    _seed_sqlite_stores(engine)
    try:
        repo = SqlFormatConversionRepository(engine)
        service = FormatConversionService(repo)
        bundle = load_conversion_bundle(SIMULATED_BUNDLE_PATH)
        for curve in bundle.ramp_curves:
            service.register_ramp_curve(curve)

        payload = _make_event_dict(
            event_id="44444444-4444-4444-8444-444444444401",
            idempotency_key="replay-key-001",
        )
        first = service.ingest_event(payload)
        second = service.ingest_event(payload)
        third = service.ingest_event(payload)

        assert first.created is True and first.deduplicated_by is None
        assert second.created is False and second.deduplicated_by == "event_id"
        assert third.created is False and third.deduplicated_by == "event_id"

        summary = service.summarize_store_conversions(
            STORE_A_ID, tenant_id=SIM_TENANT_ID, operating_params=_flagship_operating_params()
        )
        assert summary.event_count == 1
        assert summary.total_remodeling_capex == pytest.approx(2_400_000.0)
        assert summary.total_net_capex == pytest.approx(2_135_000.0)
        assert summary.total_downtime_loss == pytest.approx(435_000.0)

        # Mutated payload under the same event_id MUST be rejected.
        tampered = dict(payload, remodeling_capex=9_999_999.0)
        with pytest.raises(FormatConversionConflictError):
            service.ingest_event(tampered)
    finally:
        engine.close()


def test_monetary_signed_zero_replay_roundtrip_and_invariants(tmp_path: Path) -> None:
    """Signed zero (-0.0) on any monetary field canonicalizes to 0.0 and replays cleanly over SQL.

    Uses official SIMULATED bundle case 1 (SIMULATED inputs only; not real-data
    validation). Preserves None != 0, monetary precision/range validation,
    tenant boundaries, real payload conflicts, and null secondary-key rules.
    """
    monetary_fields = (
        "remodeling_capex",
        "residual_value",
        "disposal_cost",
        "daily_baseline_revenue",
    )
    optional_monetary_fields = (
        "residual_value",
        "disposal_cost",
        "daily_baseline_revenue",
    )
    bundle = load_conversion_bundle(SIMULATED_BUNDLE_PATH)
    case1 = bundle.events[0]

    engine = SqliteEngine(tmp_path / "signed_zero.sqlite")
    _seed_sqlite_stores(engine)
    try:
        sql_repo = SqlFormatConversionRepository(engine)
        mem_repo = InMemoryFormatConversionRepository(
            known_stores={
                STORE_A_ID: SIM_TENANT_ID,
                OTHER_STORE_ID: OTHER_TENANT_ID,
            }
        )

        for repo in (sql_repo, mem_repo):
            service = FormatConversionService(repo)
            expected_count = 0

            for field in monetary_fields:
                # 1. Precision and range validation remain strict.
                for bad in (-0.01, 0.001, 1.005, 1_000_000_000_000.0, float("nan"), float("inf")):
                    with pytest.raises(FormatConversionValidationError, match=field.upper()):
                        replace(case1, event_id=str(uuid4()), idempotency_key=None, **{field: bad})

                # 2. Both +0.0 and -0.0 write canonical +0.0 and replay idempotently on event_id.
                for initial_zero, cross_zero in ((-0.0, 0.0), (0.0, -0.0)):
                    ev_id = str(uuid4())
                    event = replace(
                        case1,
                        event_id=ev_id,
                        idempotency_key=None,
                        **{field: initial_zero},
                    )
                    assert getattr(event, field) == 0.0
                    assert math.copysign(1.0, getattr(event, field)) == 1.0
                    assert "-0.0" not in event.canonical_payload_json()

                    first = service.ingest_event(event)
                    expected_count += 1
                    assert first.created is True and first.deduplicated_by is None

                    stored = repo.get_by_event_id(ev_id, tenant_id=event.tenant_id)
                    assert stored is not None
                    assert getattr(stored, field) == 0.0
                    assert math.copysign(1.0, getattr(stored, field)) == 1.0

                    # Exact replay with the same input value and cross-sign replay (+0.0 <-> -0.0 / 0).
                    replay_same = service.ingest_event(event)
                    assert replay_same.created is False and replay_same.deduplicated_by == "event_id"

                    replay_cross = service.ingest_event(replace(event, **{field: cross_zero}))
                    assert (
                        replay_cross.created is False and replay_cross.deduplicated_by == "event_id"
                    )

                    replay_int_zero = service.ingest_event(replace(event, **{field: 0}))
                    assert (
                        replay_int_zero.created is False
                        and replay_int_zero.deduplicated_by == "event_id"
                    )

                    replay_raw_dict = service.ingest_event(
                        dict(event.to_dict(), **{field: initial_zero})
                    )
                    assert (
                        replay_raw_dict.created is False
                        and replay_raw_dict.deduplicated_by == "event_id"
                    )

                    # Real numeric difference MUST still conflict.
                    with pytest.raises(FormatConversionConflictError):
                        service.ingest_event(replace(event, **{field: 0.01}))

                    # Cross-tenant reuse of event_id MUST still conflict.
                    with pytest.raises(FormatConversionConflictError):
                        service.ingest_event(
                            replace(event, tenant_id=OTHER_TENANT_ID, store_id=OTHER_STORE_ID)
                        )

                    # Optional fields: None != 0.0 / -0.0 MUST still conflict.
                    if field in optional_monetary_fields:
                        with pytest.raises(FormatConversionConflictError):
                            service.ingest_event(replace(event, **{field: None}))

                # 3. Null stored value vs -0.0 / +0.0 replay MUST still conflict (None != 0).
                if field in optional_monetary_fields:
                    null_ev = replace(
                        case1, event_id=str(uuid4()), idempotency_key=None, **{field: None}
                    )
                    assert service.ingest_event(null_ev).created is True
                    expected_count += 1
                    for zero_val in (0.0, -0.0):
                        with pytest.raises(FormatConversionConflictError):
                            service.ingest_event(replace(null_ev, **{field: zero_val}))

                # 4. Null idempotency_key NEVER collapses two distinct -0.0 events.
                distinct_a = replace(
                    case1, event_id=str(uuid4()), idempotency_key=None, **{field: -0.0}
                )
                distinct_b = replace(
                    case1, event_id=str(uuid4()), idempotency_key=None, **{field: -0.0}
                )
                assert service.ingest_event(distinct_a).created is True
                assert service.ingest_event(distinct_b).created is True
                expected_count += 2

                # 5. Non-null idempotency_key collapses -0.0 and +0.0 within the same tenant.
                sec_key = f"signed-zero-sec-{field}"
                sec_neg = replace(
                    case1, event_id=str(uuid4()), idempotency_key=sec_key, **{field: -0.0}
                )
                sec_pos = replace(
                    case1, event_id=str(uuid4()), idempotency_key=sec_key, **{field: 0.0}
                )
                assert service.ingest_event(sec_neg).created is True
                expected_count += 1
                sec_replay = service.ingest_event(sec_pos)
                assert sec_replay.created is False
                assert sec_replay.deduplicated_by == "idempotency_key"
                assert sec_replay.event.event_id == sec_neg.event_id

            assert len(repo.list_by_tenant(SIM_TENANT_ID)) == expected_count
    finally:
        engine.close()


def test_acceptance_3b_null_and_omitted_idempotency_keys_preserve_distinct_events(
    tmp_path: Path,
) -> None:
    """R7 critical test: null/omitted idempotency_key NEVER collapses distinct events; empty string rejected."""
    engine = SqliteEngine(tmp_path / "idempotency_r7.sqlite")
    _seed_sqlite_stores(engine)
    try:
        sql_repo = SqlFormatConversionRepository(engine)
        mem_repo = InMemoryFormatConversionRepository(
            known_stores={
                STORE_A_ID: SIM_TENANT_ID,
                OTHER_STORE_ID: OTHER_TENANT_ID,
            }
        )
        bundle = load_conversion_bundle(SIMULATED_BUNDLE_PATH)

        for repo in (sql_repo, mem_repo):
            service = FormatConversionService(repo)
            for curve in bundle.ramp_curves:
                service.register_ramp_curve(curve)

            # Pair 1: two distinct event_id both carrying explicit idempotency_key=None
            null_a = _make_event_dict(
                event_id="55555555-5555-4555-8555-555555555501",
                remodeling_capex=1_000_000.0,
                residual_value=100_000.0,
                disposal_cost=20_000.0,
                downtime_days=10,
                include_idempotency_key=True,
                idempotency_key=None,
            )
            null_b = _make_event_dict(
                event_id="55555555-5555-4555-8555-555555555502",
                remodeling_capex=1_200_000.0,
                residual_value=150_000.0,
                disposal_cost=30_000.0,
                downtime_days=12,
                include_idempotency_key=True,
                idempotency_key=None,
            )

            # Pair 2: two distinct event_id both OMITTING idempotency_key entirely
            omit_a = _make_event_dict(
                event_id="55555555-5555-4555-8555-555555555503",
                remodeling_capex=800_000.0,
                residual_value=80_000.0,
                disposal_cost=10_000.0,
                downtime_days=5,
                include_idempotency_key=False,
            )
            omit_b = _make_event_dict(
                event_id="55555555-5555-4555-8555-555555555504",
                remodeling_capex=900_000.0,
                residual_value=90_000.0,
                disposal_cost=15_000.0,
                downtime_days=7,
                include_idempotency_key=False,
            )

            results = service.ingest_events([null_a, null_b, omit_a, omit_b])
            assert all(res.created is True and res.deduplicated_by is None for res in results)

            summary = service.summarize_store_conversions(
                STORE_A_ID, tenant_id=SIM_TENANT_ID, operating_params=_flagship_operating_params()
            )
            assert summary.event_count == 4
            assert summary.total_remodeling_capex == pytest.approx(3_900_000.0)
            assert summary.total_net_capex == pytest.approx(
                (1_000_000 - 100_000 + 20_000)
                + (1_200_000 - 150_000 + 30_000)
                + (800_000 - 80_000 + 10_000)
                + (900_000 - 90_000 + 15_000)
            )

            # Pair 3: two distinct event_id sharing the SAME valid non-null idempotency_key MUST collapse
            sec_1 = _make_event_dict(
                event_id="55555555-5555-4555-8555-555555555511",
                remodeling_capex=500_000.0,
                residual_value=50_000.0,
                disposal_cost=10_000.0,
                downtime_days=4,
                idempotency_key="shared-valid-key-2026",
                recorded_at="2026-04-01T00:00:00+00:00",
            )
            sec_2 = _make_event_dict(
                event_id="55555555-5555-4555-8555-555555555512",
                remodeling_capex=500_000.0,
                residual_value=50_000.0,
                disposal_cost=10_000.0,
                downtime_days=4,
                idempotency_key="shared-valid-key-2026",
                recorded_at="2026-04-01T00:05:00+00:00",
            )
            r_sec1 = service.ingest_event(sec_1)
            r_sec2 = service.ingest_event(sec_2)
            assert r_sec1.created is True
            assert r_sec2.created is False
            assert r_sec2.deduplicated_by == "idempotency_key"
            assert r_sec2.event.event_id == sec_1["event_id"]

            # Same non-null idempotency_key in a DIFFERENT tenant MUST NOT collapse (tenant isolation)
            other_tenant_ev = _make_event_dict(
                event_id="55555555-5555-4555-8555-555555555599",
                store_id=OTHER_STORE_ID,
                tenant_id=OTHER_TENANT_ID,
                remodeling_capex=500_000.0,
                residual_value=50_000.0,
                disposal_cost=10_000.0,
                downtime_days=4,
                idempotency_key="shared-valid-key-2026",
            )
            r_other = service.ingest_event(other_tenant_ev)
            assert r_other.created is True

            # Empty string / whitespace idempotency_key is a validation error, never normalized to None.
            for bad_key in ("", "   "):
                bad_payload = _make_event_dict(idempotency_key=bad_key)
                with pytest.raises(FormatConversionValidationError, match="IDEMPOTENCY_KEY"):
                    service.ingest_event(bad_payload)

        # Confirm DB-level CHECK constraint also rejects empty-string idempotency_key directly.
        with pytest.raises(sqlite3.IntegrityError):
            engine.execute(
                "INSERT INTO store_format_conversions ("
                "conversion_id, event_id, event_type, store_id, tenant_id, "
                "from_format_code, to_format_code, conversion_start_date, "
                "remodeling_capex, downtime_days, event_source, event_source_version, "
                "recorded_at, idempotency_key"
                ") VALUES (?, ?, 'FORMAT_CONVERSION', ?, ?, 'ODAY_G3_COMPACT', 'ODAY_FLAGSHIP', "
                "'2026-04-01', 100000.0, 5, 'simulated_store_ops_erp', '1.0.0-simulated', "
                "'2026-04-01T00:00:00+00:00', '')",
                (str(uuid4()), str(uuid4()), STORE_A_ID, SIM_TENANT_ID),
            )
    finally:
        engine.close()


# ---------------------------------------------------------------------------
# Acceptance Test 4: Missing Data (Null != Zero; No Greenfield Ramp Fallback)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "missing_field",
    [
        "residual_value",
        "disposal_cost",
        "daily_baseline_revenue",
        "ramp_months",
        "ramp_curve_id",
    ],
)
def test_acceptance_4_null_financial_fields_marked_unquantified_not_zero(
    missing_field: str,
) -> None:
    """Any null optional financial/ramp field MUST mark result unquantified, never substitute 0 or greenfield ramp."""
    simulator = SiteEconomicsSimulator()
    target_spec = build_default_flagship_v1()
    conv_ramp = RampCurveSpec(
        spec_id="CONV-RAMP-UPGRADE-SIM-V1",
        version="1.0.0-simulated",
        monthly_multipliers=(0.65, 0.80, 0.92, 1.00),
    )

    kwargs: dict = {
        "store_id": STORE_A_ID,
        "tenant_id": SIM_TENANT_ID,
        "from_format_code": "ODAY_G3_COMPACT",
        "target_format_spec": target_spec,
        "operating_params": _flagship_operating_params(),
        "remodeling_capex": 2_400_000.0,
        "downtime_days": 30,
        "residual_value": 360_000.0,
        "disposal_cost": 95_000.0,
        "daily_baseline_revenue": 14_500.0,
        "ramp_months": 4,
        "ramp_curve_id": conv_ramp.spec_id,
        "conversion_ramp_spec": conv_ramp,
        "data_provenance": "SIMULATED",
    }
    kwargs[missing_field] = None
    if missing_field == "ramp_curve_id":
        kwargs["conversion_ramp_spec"] = None

    result = simulator.simulate_conversion(ConversionSimulationInput(**kwargs))
    assert result.is_fully_quantified is False
    assert missing_field in result.unquantified_fields
    assert f"UNQUANTIFIED:{missing_field}" in result.decision.risk_flags
    assert "UNQUANTIFIED_CONVERSION_INPUTS" in result.decision.risk_flags
    assert result.metrics is None
    assert result.monthly_schedule == ()
    assert result.year1_net_levered_cash_flow is None
    assert result.year1_net_unlevered_cash_flow is None

    if missing_field in ("residual_value", "disposal_cost"):
        assert result.net_capex is None
    if missing_field == "daily_baseline_revenue":
        assert result.downtime_loss is None


def test_conversion_ramp_curve_differs_from_greenfield_and_never_falls_back() -> None:
    """Conversion ramp curve reflects its own multipliers and unregistered curves fail closed."""
    simulator = SiteEconomicsSimulator()
    target_spec = build_default_flagship_v1()
    params = _flagship_operating_params()

    brownfield_ramp = RampCurveSpec(
        spec_id="CONV-RAMP-UPGRADE-SIM-V1",
        version="1.0.0-simulated",
        monthly_multipliers=(0.65, 0.80, 0.92, 1.00),
    )
    greenfield_like_ramp = RampCurveSpec(
        spec_id="CONV-RAMP-SLOW-CTRL-V1",
        version="1.0.0-simulated",
        monthly_multipliers=(0.40, 0.55, 0.70, 0.82, 0.90, 0.96, 1.00),
    )

    fast_res = simulator.simulate_conversion(
        ConversionSimulationInput(
            store_id=STORE_A_ID,
            tenant_id=SIM_TENANT_ID,
            from_format_code="ODAY_G3_COMPACT",
            target_format_spec=target_spec,
            operating_params=params,
            remodeling_capex=2_400_000.0,
            downtime_days=30,
            residual_value=360_000.0,
            disposal_cost=95_000.0,
            daily_baseline_revenue=14_500.0,
            ramp_months=4,
            ramp_curve_id=brownfield_ramp.spec_id,
            conversion_ramp_spec=brownfield_ramp,
            data_provenance="SIMULATED",
        )
    )
    slow_res = simulator.simulate_conversion(
        ConversionSimulationInput(
            store_id=STORE_A_ID,
            tenant_id=SIM_TENANT_ID,
            from_format_code="ODAY_G3_COMPACT",
            target_format_spec=target_spec,
            operating_params=params,
            remodeling_capex=2_400_000.0,
            downtime_days=30,
            residual_value=360_000.0,
            disposal_cost=95_000.0,
            daily_baseline_revenue=14_500.0,
            ramp_months=7,
            ramp_curve_id=greenfield_like_ramp.spec_id,
            conversion_ramp_spec=greenfield_like_ramp,
            data_provenance="SIMULATED",
        )
    )

    assert fast_res.monthly_schedule[0].gross_revenue > slow_res.monthly_schedule[0].gross_revenue
    assert fast_res.year1_net_levered_cash_flow > slow_res.year1_net_levered_cash_flow

    # Unregistered ramp_curve_id in service MUST raise instead of falling back to greenfield ramp.
    repo = InMemoryFormatConversionRepository()
    empty_ramp_registry = ConversionRampCurveRegistry()
    service = FormatConversionService(repo, ramp_registry=empty_ramp_registry)
    ev = FormatConversionEvent.from_dict(_make_event_dict(ramp_curve_id="UNREGISTERED-CURVE-V1"))
    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_UNREGISTERED"):
        service.simulate_event(ev, params)


def _official_case1_event_with_downtime(downtime_days: int) -> FormatConversionEvent:
    bundle = load_conversion_bundle(SIMULATED_BUNDLE_PATH)
    case1 = next(
        ev for ev in bundle.events if ev.event_id == "33333333-3333-4333-8333-333333333301"
    )
    return replace(case1, downtime_days=downtime_days)


def _simulate_official_case1(downtime_days: int):
    registry = synthetic_g2_registry()
    service = FormatConversionService(
        InMemoryFormatConversionRepository(), format_registry=registry
    )
    for curve in load_conversion_bundle(SIMULATED_BUNDLE_PATH).ramp_curves:
        service.register_ramp_curve(curve)
    return service.simulate_event(
        _official_case1_event_with_downtime(downtime_days), _flagship_operating_params()
    )


def test_conversion_closure_months_earn_nothing_and_ramp_starts_at_reopening() -> None:
    """Closed-for-business days earn no new-format revenue; ramp month 1 is the reopening month.

    Uses the official SIMULATED bundle case 1 through FormatConversionService and
    changes ONLY downtime_days (SIMULATED inputs; not real-data validation).
    """
    days_in_month = 365.25 / 12.0
    conv_curve = (0.65, 0.80, 0.92, 1.00)
    r0 = _simulate_official_case1(0)
    r61 = _simulate_official_case1(61)
    assert r0.is_fully_quantified is True and r61.is_fully_quantified is True

    # 61 days > two full months: months 1-2 are fully closed.
    for item in r61.monthly_schedule[:2]:
        assert item.total_cycles_count == 0.0
        assert item.gross_revenue == 0.0
        assert item.ramp_multiplier == 0.0
    assert r61.monthly_downtime_losses[:2] == (
        pytest.approx(14_500.0 * days_in_month, abs=0.01),
        pytest.approx(14_500.0 * days_in_month, abs=0.01),
    )

    # Reopening month 3 starts the conversion ramp at its first multiplier; the
    # closure did not consume ramp months.
    reopened = r61.monthly_schedule[2:6]
    assert [item.ramp_multiplier for item in reopened] == pytest.approx(list(conv_curve))
    assert [item.ramp_multiplier for item in r0.monthly_schedule[:4]] == pytest.approx(
        list(conv_curve)
    )
    assert reopened[0].total_cycles_count > 0.0
    assert reopened[0].gross_revenue > 0.0
    assert r61.monthly_downtime_losses[2] == pytest.approx(
        14_500.0 * (61 - 2 * days_in_month), abs=0.01
    )
    assert all(loss == 0.0 for loss in r61.monthly_downtime_losses[3:])
    assert sum(r61.monthly_downtime_losses) == pytest.approx(14_500.0 * 61, abs=0.05)

    # Downtime loss is charged exactly once per month (no double charge on top of
    # zero closed-day revenue).
    for item, loss in zip(r61.monthly_schedule, r61.monthly_downtime_losses, strict=True):
        assert item.ebitda == pytest.approx(item.gross_revenue - item.total_opex - loss, abs=0.02)

    assert r61.year1_net_unlevered_cash_flow < r0.year1_net_unlevered_cash_flow
    assert r61.year1_net_levered_cash_flow < r0.year1_net_levered_cash_flow


def test_conversion_partial_month_closure_prorates_operating_days() -> None:
    """A 15-day closure leaves month 1 trading only on its remaining open days."""
    days_in_month = 365.25 / 12.0
    r0 = _simulate_official_case1(0)
    r15 = _simulate_official_case1(15)

    open_share = (days_in_month - 15) / days_in_month
    m1_full, m1_partial = r0.monthly_schedule[0], r15.monthly_schedule[0]
    # Same calendar month and same reopening ramp month, so only operating days differ.
    assert m1_partial.ramp_multiplier == pytest.approx(0.65)
    assert m1_partial.gross_revenue == pytest.approx(m1_full.gross_revenue * open_share, abs=0.05)
    assert m1_partial.total_cycles_count == pytest.approx(
        m1_full.total_cycles_count * open_share, abs=0.2
    )
    assert r15.monthly_downtime_losses[0] == pytest.approx(14_500.0 * 15, abs=0.01)
    assert all(loss == 0.0 for loss in r15.monthly_downtime_losses[1:])
    # From month 2 onward both timelines trade fully on the same ramp positions.
    for full, partial in zip(r0.monthly_schedule[1:12], r15.monthly_schedule[1:12], strict=True):
        assert partial.gross_revenue == pytest.approx(full.gross_revenue, abs=0.01)


def test_conversion_ramp_curve_without_multipliers_is_rejected_not_greenfield(
    tmp_path: Path,
) -> None:
    """A conversion curve record omitting monthly_multipliers MUST NOT become a greenfield curve."""

    raw = json.loads(SIMULATED_BUNDLE_PATH.read_text(encoding="utf-8"))
    for curve in raw["ramp_curves"]:
        if curve["spec_id"] == "CONV-RAMP-UPGRADE-SIM-V1":
            del curve["monthly_multipliers"]
    broken_bundle = tmp_path / "missing-multipliers.json"
    broken_bundle.write_text(json.dumps(raw), encoding="utf-8")
    missing_multipliers = "CONVERSION_RAMP_MULTIPLIERS_REQUIRED"

    with pytest.raises(FormatConversionValidationError, match=missing_multipliers):
        load_conversion_bundle(broken_bundle)

    # Same production entry used for SIMULATED and future real H04 bundles:
    # rejected before any event is persisted or simulated.
    repo = InMemoryFormatConversionRepository(
        known_stores={
            STORE_A_ID: SIM_TENANT_ID,
            STORE_B_ID: SIM_TENANT_ID,
            STORE_C_ID: SIM_TENANT_ID,
        }
    )
    service = FormatConversionService(repo, format_registry=synthetic_g2_registry())
    with pytest.raises(FormatConversionValidationError, match=missing_multipliers):
        service.load_and_ingest_bundle(broken_bundle)
    assert repo.list_by_tenant(SIM_TENANT_ID) == []
    assert service.ramp_registry.list_ids() == []

    registry = ConversionRampCurveRegistry()
    with pytest.raises(FormatConversionValidationError, match=missing_multipliers):
        registry.load_from_dicts([{"spec_id": "CONV-X", "version": "1"}])
    for bad in ([], ["0.5"], [True], [float("nan")], [-0.1], "0.5"):
        with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
            registry.load_from_dicts(
                [{"spec_id": "CONV-X", "version": "1", "monthly_multipliers": bad}]
            )
    assert registry.list_ids() == []

    # Greenfield RampCurveSpec.from_dict keeps its existing default behaviour.
    greenfield = RampCurveSpec.from_dict({"spec_id": "GF", "version": "1"})
    assert greenfield.monthly_multipliers == (0.40, 0.55, 0.70, 0.82, 0.90, 0.96, 1.00)


@pytest.mark.parametrize(
    "bad_multipliers",
    [(), (float("nan"),), (float("inf"), 1.0), (0.65, -0.1, 1.0), (True,), ("0.5",)],
    ids=["empty", "nan", "inf", "negative", "bool", "str"],
)
def test_conversion_ramp_override_uses_shared_curve_rule_not_padding(
    bad_multipliers: tuple,
) -> None:
    """Service override and direct simulator input obey the registry curve rule.

    Official SIMULATED bundle case 1 (SIMULATED inputs only; not real-data
    validation). An invalid curve with the event's ramp_curve_id must be
    rejected exactly like ``register_ramp_curve``; it must never be padded to
    1.0 and reported as fully quantified.
    """
    bundle = load_conversion_bundle(SIMULATED_BUNDLE_PATH)
    event = _official_case1_event_with_downtime(0)
    service = FormatConversionService(
        InMemoryFormatConversionRepository(), format_registry=synthetic_g2_registry()
    )
    for curve in bundle.ramp_curves:
        service.register_ramp_curve(curve)
    params = _flagship_operating_params()
    bad = RampCurveSpec(
        spec_id=event.ramp_curve_id,
        version="1",
        monthly_multipliers=bad_multipliers,
    )

    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
        service.register_ramp_curve(bad)
    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
        service.simulate_event(event, params, conversion_ramp_spec=bad)

    direct_input = ConversionSimulationInput.from_event(
        event,
        target_format_spec=service.format_registry.get(event.to_format_code),
        operating_params=params,
        conversion_ramp_spec=bad,
    )
    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
        SiteEconomicsSimulator().simulate_conversion(direct_input)
    # A curve supplied without a ramp_curve_id is still checked, not silently used.
    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
        SiteEconomicsSimulator().simulate_conversion(replace(direct_input, ramp_curve_id=None))

    # Valid override with the same id and the existing id check are unchanged.
    registered = service.ramp_registry.get(event.ramp_curve_id)
    baseline = service.simulate_event(event, params)
    override = service.simulate_event(event, params, conversion_ramp_spec=registered)
    assert baseline.is_fully_quantified is True
    assert [m.ramp_multiplier for m in override.monthly_schedule[:4]] == pytest.approx(
        [0.65, 0.80, 0.92, 1.00]
    )
    assert override.year1_net_unlevered_cash_flow == pytest.approx(
        baseline.year1_net_unlevered_cash_flow
    )
    mismatched = replace(registered, spec_id="CONV-RAMP-OTHER-SIM-V1")
    with pytest.raises(ValueError, match="CONVERSION_RAMP_ID_MISMATCH"):
        service.simulate_event(event, params, conversion_ramp_spec=mismatched)


def test_conversion_ramp_curve_must_cover_declared_months() -> None:
    event = _official_case1_event_with_downtime(0)
    params = _flagship_operating_params()
    short = RampCurveSpec(
        spec_id=event.ramp_curve_id, version="1", monthly_multipliers=(0.65,)
    )
    service = FormatConversionService(
        InMemoryFormatConversionRepository(), format_registry=synthetic_g2_registry()
    )
    service.register_ramp_curve(short)
    direct = ConversionSimulationInput.from_event(
        event,
        target_format_spec=service.format_registry.get(event.to_format_code),
        operating_params=params,
        conversion_ramp_spec=short,
    )
    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
        service.simulate_event(event, params)
    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
        service.simulate_event(event, params, conversion_ramp_spec=short)
    with pytest.raises(FormatConversionValidationError, match="CONVERSION_RAMP_INVALID"):
        SiteEconomicsSimulator().simulate_conversion(direct)

    for ramp_months, expected in [(1, [0.65, 1.0]), (0, [1.0, 1.0])]:
        result = service.simulate_event(replace(event, ramp_months=ramp_months), params)
        assert result.is_fully_quantified is True
        assert [month.ramp_multiplier for month in result.monthly_schedule[:2]] == expected
    unknown = service.simulate_event(replace(event, ramp_months=None), params)
    assert unknown.is_fully_quantified is False
    assert "ramp_months" in unknown.unquantified_fields


# ---------------------------------------------------------------------------
# Validation, Format Registry, Trust Boundaries & Migration Contract Tests
# ---------------------------------------------------------------------------


def test_format_validation_tenant_isolation_and_fk_enforcement(tmp_path: Path) -> None:
    """Validate from!=to, TargetFormatRegistry check, FK enforcement, and tenant boundaries."""
    # 1. Same from/to format rejected
    with pytest.raises(FormatConversionValidationError, match="SAME_FORMAT"):
        FormatConversionEvent.from_dict(
            _make_event_dict(from_format_code="ODAY_FLAGSHIP", to_format_code="ODAY_FLAGSHIP")
        )

    # 2. Unregistered format code rejected by TargetFormatRegistry check
    ev_unreg = FormatConversionEvent.from_dict(
        _make_event_dict(from_format_code="ODAY_UNKNOWN_LEGACY", to_format_code="ODAY_FLAGSHIP")
    )
    with pytest.raises(FormatConversionValidationError, match="UNREGISTERED_FROM_FORMAT"):
        validate_format_conversion_event(ev_unreg, format_registry=DEFAULT_FORMAT_REGISTRY)

    # 3. Additional properties and metadata key collision rejected
    extra = _make_event_dict()
    extra["unexpected_field"] = 123
    with pytest.raises(FormatConversionValidationError, match="ADDITIONAL_PROPERTIES"):
        FormatConversionEvent.from_dict(extra)

    bad_meta = _make_event_dict()
    bad_meta["metadata"] = {"downtime_days": 5}
    with pytest.raises(FormatConversionValidationError, match="top-level field"):
        FormatConversionEvent.from_dict(bad_meta)

    # 4. FK enforcement & cross-tenant rejection in SQLite
    engine = SqliteEngine(tmp_path / "fk_tenant.sqlite")
    _seed_sqlite_stores(engine)
    try:
        repo = SqlFormatConversionRepository(engine)

        # Store belonging to OTHER_TENANT cannot be written by SIM_TENANT
        cross_tenant_ev = FormatConversionEvent.from_dict(
            _make_event_dict(store_id=OTHER_STORE_ID, tenant_id=SIM_TENANT_ID)
        )
        with pytest.raises(FormatConversionStoreNotFoundError):
            repo.record_event(cross_tenant_ev)

        # Direct SQL INSERT with non-existent store_id rejected by FK constraint
        with pytest.raises(sqlite3.IntegrityError):
            engine.execute(
                "INSERT INTO store_format_conversions ("
                "conversion_id, event_id, event_type, store_id, tenant_id, "
                "from_format_code, to_format_code, conversion_start_date, "
                "remodeling_capex, downtime_days, event_source, event_source_version, recorded_at"
                ") VALUES (?, ?, 'FORMAT_CONVERSION', ?, ?, 'ODAY_G3_COMPACT', 'ODAY_FLAGSHIP', "
                "'2026-04-01', 100000.0, 5, 'simulated_store_ops_erp', '1.0.0-simulated', "
                "'2026-04-01T00:00:00+00:00')",
                (str(uuid4()), str(uuid4()), str(uuid4()), SIM_TENANT_ID),
            )

        # Read isolation between tenants
        valid_ev = FormatConversionEvent.from_dict(_make_event_dict())
        repo.record_event(valid_ev)
        assert repo.get_by_event_id(valid_ev.event_id, tenant_id=SIM_TENANT_ID) is not None
        assert repo.get_by_event_id(valid_ev.event_id, tenant_id=OTHER_TENANT_ID) is None
        assert repo.list_by_store(STORE_A_ID, tenant_id=OTHER_TENANT_ID) == []
    finally:
        engine.close()


def test_greenfield_simulation_remains_distinct_from_brownfield_conversion() -> None:
    """New-store greenfield SimulationInput stays separate from brownfield ConversionSimulationInput."""
    simulator = SiteEconomicsSimulator()
    greenfield = simulator.simulate(
        SimulationInput(
            format_spec=build_default_g3_compact_v1(),
            operating_params=_compact_operating_params(),
        )
    )
    assert greenfield.metrics.total_initial_capex > 0
    assert greenfield.monthly_schedule[0].ramp_multiplier == pytest.approx(0.40)


def test_postgres_and_alembic_migration_contracts() -> None:
    """Verify PostgreSQL DDL, SQLite DDL, and Alembic revision 0031 contract invariants."""
    pg_sql = PG_MIGRATION_PATH.read_text(encoding="utf-8")
    sqlite_sql = SQLITE_MIGRATION_PATH.read_text(encoding="utf-8")

    # PostgreSQL invariants
    assert "CREATE TABLE IF NOT EXISTS core.store_format_conversions" in pg_sql
    assert "REFERENCES core.stores(store_id)" in pg_sql
    assert "REFERENCES core.tenants(tenant_id)" in pg_sql
    assert "UNIQUE (event_id)" in pg_sql
    assert "WHERE idempotency_key IS NOT NULL" in pg_sql
    assert "length(btrim(idempotency_key)) > 0" in pg_sql
    assert "residual_value              NUMERIC(14, 2)," in pg_sql
    assert "disposal_cost               NUMERIC(14, 2)," in pg_sql
    assert "daily_baseline_revenue      NUMERIC(14, 2)," in pg_sql

    # SQLite invariants
    assert "CREATE TABLE IF NOT EXISTS store_format_conversions" in sqlite_sql
    assert "REFERENCES stores(store_id)" in sqlite_sql
    assert "WHERE idempotency_key IS NOT NULL" in sqlite_sql

    # Alembic chain invariants
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "infra/db/migrations/alembic.ini")))
    assert "0031" in [r.revision for r in scripts.iterate_revisions("heads", "0030")]
    rev = scripts.get_revision("0031")
    assert rev is not None
    assert rev.down_revision == "0030"
    assert date(2026, 4, 1) <= date(2026, 5, 1)
    assert datetime(2026, 4, 1, tzinfo=UTC).tzinfo is not None


# ---------------------------------------------------------------------------
# Real PostgreSQL 16 regressions (SIMULATED engineering test only)
#
# These run the original PostgresEngine, SqlFormatConversionRepository and
# FormatConversionService against an isolated PostgreSQL 16 database upgraded
# through Alembic (0031 -> 000038). Inputs are the documented SIMULATED bundle
# or synthetic payloads; nothing here is real H04 data or live validation.
# ---------------------------------------------------------------------------


def _pg_engine(database) -> PostgresEngine:
    return PostgresEngine(
        database.url(),
        min_pool_size=1,
        max_pool_size=2,
        bootstrap=False,
        validate_schema=False,
    )


@pytest.fixture
def format_conversion_pg(intake_blank_db):
    _upgrade(intake_blank_db, "head")
    with intake_blank_db.connect(autocommit=True) as conn:
        for tenant_id, tenant_name in (
            (SIM_TENANT_ID, "Simulated Tenant Alpha"),
            (OTHER_TENANT_ID, "Simulated Tenant Beta"),
        ):
            conn.execute(
                "INSERT INTO core.tenants(tenant_id, tenant_name, status) VALUES (%s, %s, 'active')",
                (tenant_id, tenant_name),
            )
        for brand_id, tenant_id, code in (
            (SIM_BRAND_ID, SIM_TENANT_ID, "ODAY_SIM"),
            (OTHER_BRAND_ID, OTHER_TENANT_ID, "ODAY_OTHER"),
        ):
            conn.execute(
                "INSERT INTO core.brands(brand_id, tenant_id, brand_code, brand_name) "
                "VALUES (%s, %s, %s, %s)",
                (brand_id, tenant_id, code, code),
            )
        for store_id, tenant_id, brand_id in (
            (STORE_A_ID, SIM_TENANT_ID, SIM_BRAND_ID),
            (STORE_B_ID, SIM_TENANT_ID, SIM_BRAND_ID),
            (STORE_C_ID, SIM_TENANT_ID, SIM_BRAND_ID),
            (OTHER_STORE_ID, OTHER_TENANT_ID, OTHER_BRAND_ID),
        ):
            conn.execute(
                "INSERT INTO core.stores(store_id, tenant_id, brand_id, store_name, store_status) "
                "VALUES (%s, %s, %s, %s, 'open')",
                (store_id, tenant_id, brand_id, f"Sim {store_id[-2:]}"),
            )
    engines = (_pg_engine(intake_blank_db), _pg_engine(intake_blank_db))
    try:
        yield intake_blank_db, engines
    finally:
        for engine in engines:
            engine.close()


def _pg_rows(database, sql: str, params: tuple = ()) -> list:
    with database.connect(autocommit=True) as conn:
        return conn.execute(sql, params).fetchall()


def _race_on_committed_holder(database, engines, first_payload, second_payload, *, expect_block):
    """Let a second independent connection start writing while the first is uncommitted.

    The holder records ``first_payload`` inside an open transaction on engine 0.
    The contender records ``second_payload`` on engine 1 (its own pool and
    connection), so both observe "no existing event" before either commits.
    When ``expect_block`` is set the holder commits only after the contender
    is waiting on the shared unique key, reproducing the replay race.
    """
    holder = FormatConversionService(SqlFormatConversionRepository(engines[0]))
    contender = FormatConversionService(SqlFormatConversionRepository(engines[1]))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with engines[0].transaction():
            first = holder.ingest_event(first_payload)
            future = pool.submit(contender.ingest_event, second_payload)
            if expect_block:
                deadline = time.monotonic() + 20.0
                while True:
                    waiting = _pg_rows(
                        database,
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'",
                    )[0][0]
                    if waiting:
                        break
                    assert not future.done(), "contender finished before blocking on the unique key"
                    assert time.monotonic() < deadline, "contender never waited on the unique key"
                    time.sleep(0.05)
            else:
                future.result(timeout=30)
        return first, future


@pytest.mark.requires_live_env
def test_pg_concurrent_event_id_replay_converges_to_idempotent_receipt(format_conversion_pg):
    database, engines = format_conversion_pg
    payload = _make_event_dict(idempotency_key="pg-race-event-id")

    first, contender = _race_on_committed_holder(
        database, engines, payload, dict(payload), expect_block=True
    )
    second = contender.result(timeout=30)

    assert first.created is True and first.deduplicated_by is None
    assert second.created is False and second.deduplicated_by == "event_id"
    assert second.event.canonical_payload_json() == first.event.canonical_payload_json()
    assert _pg_rows(
        database,
        "SELECT count(*) FROM core.store_format_conversions WHERE event_id = %s",
        (payload["event_id"],),
    )[0][0] == 1


@pytest.mark.requires_live_env
def test_pg_concurrent_idempotency_key_replay_converges_within_tenant(format_conversion_pg):
    database, engines = format_conversion_pg
    first_payload = _make_event_dict(idempotency_key="pg-race-shared-key")
    second_payload = dict(first_payload, event_id=str(uuid4()))

    first, contender = _race_on_committed_holder(
        database, engines, first_payload, second_payload, expect_block=True
    )
    second = contender.result(timeout=30)

    assert first.created is True
    assert second.created is False and second.deduplicated_by == "idempotency_key"
    assert second.event.event_id == first_payload["event_id"]
    assert _pg_rows(database, "SELECT count(*) FROM core.store_format_conversions")[0][0] == 1


@pytest.mark.requires_live_env
@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("event_id_payload", lambda p: dict(p, remodeling_capex=9_999_999.0)),
        (
            "event_id_other_tenant",
            lambda p: dict(p, tenant_id=OTHER_TENANT_ID, store_id=OTHER_STORE_ID),
        ),
        (
            "idempotency_key_payload",
            lambda p: dict(p, event_id=str(uuid4()), remodeling_capex=9_999_999.0),
        ),
    ],
)
def test_pg_concurrent_real_conflicts_are_still_rejected(format_conversion_pg, label, mutate):
    database, engines = format_conversion_pg
    payload = _make_event_dict(idempotency_key=f"pg-race-conflict-{label}")

    first, contender = _race_on_committed_holder(
        database, engines, payload, mutate(payload), expect_block=True
    )

    assert first.created is True
    with pytest.raises(FormatConversionConflictError):
        contender.result(timeout=30)
    rows = _pg_rows(
        database, "SELECT event_id::text, tenant_id::text FROM core.store_format_conversions"
    )
    assert rows == [(payload["event_id"], SIM_TENANT_ID)]


@pytest.mark.requires_live_env
def test_pg_concurrent_null_idempotency_keys_and_cross_tenant_keys_stay_distinct(
    format_conversion_pg,
):
    database, engines = format_conversion_pg
    first_payload = _make_event_dict(idempotency_key=None)
    second_payload = _make_event_dict(include_idempotency_key=False)

    first, contender = _race_on_committed_holder(
        database, engines, first_payload, second_payload, expect_block=False
    )
    second = contender.result(timeout=30)
    assert first.created is True and second.created is True

    repo = SqlFormatConversionRepository(engines[0])
    shared_key = "pg-tenant-scoped-key"
    alpha = repo.record_event(
        FormatConversionEvent.from_dict(_make_event_dict(idempotency_key=shared_key))
    )
    beta = repo.record_event(
        FormatConversionEvent.from_dict(
            _make_event_dict(
                idempotency_key=shared_key,
                tenant_id=OTHER_TENANT_ID,
                store_id=OTHER_STORE_ID,
            )
        )
    )
    assert alpha.created is True and beta.created is True
    assert _pg_rows(database, "SELECT count(*) FROM core.store_format_conversions")[0][0] == 4
    assert _pg_rows(
        database,
        "SELECT count(*) FROM core.store_format_conversions WHERE idempotency_key IS NULL",
    )[0][0] == 2


@pytest.mark.requires_live_env
def test_pg_money_precision_and_replay_comparison_survive_numeric_roundtrip(
    format_conversion_pg,
):
    database, engines = format_conversion_pg
    service = FormatConversionService(SqlFormatConversionRepository(engines[0]))

    # NUMERIC(14,2) would silently round 1.005 to 1.01; the contract rejects it instead.
    for field in ("remodeling_capex", "residual_value", "disposal_cost", "daily_baseline_revenue"):
        for bad in (1.005, 0.001, 1_000_000_000_000.0):
            with pytest.raises(FormatConversionValidationError, match=field.upper()):
                service.ingest_event(_make_event_dict(**{field: bad}))
    assert _pg_rows(database, "SELECT count(*) FROM core.store_format_conversions")[0][0] == 0

    payload = _make_event_dict(
        idempotency_key="pg-precision-replay",
        remodeling_capex=1.01,
        residual_value=0.1,
        disposal_cost=999_999_999_999.99,
        daily_baseline_revenue=12_345.7,
        recorded_at="2026-03-15T16:00:00.123456+08:00",
    )
    assert service.ingest_event(payload).created is True
    replay = service.ingest_event(payload)
    assert replay.created is False and replay.deduplicated_by == "event_id"
    stored = _pg_rows(
        database,
        "SELECT remodeling_capex::text, residual_value::text, disposal_cost::text "
        "FROM core.store_format_conversions",
    )
    assert stored == [("1.01", "0.10", "999999999999.99")]

    with pytest.raises(FormatConversionConflictError):
        service.ingest_event(dict(payload, remodeling_capex=1.02))

    # Signed zero (-0.0) on all four monetary fields survives PG NUMERIC(14,2) round-trip.
    for field in ("remodeling_capex", "residual_value", "disposal_cost", "daily_baseline_revenue"):
        zero_payload = _make_event_dict(idempotency_key=None, **{field: -0.0})
        first = service.ingest_event(zero_payload)
        assert first.created is True
        replay_neg = service.ingest_event(zero_payload)
        assert replay_neg.created is False and replay_neg.deduplicated_by == "event_id"
        replay_pos = service.ingest_event(dict(zero_payload, **{field: 0.0}))
        assert replay_pos.created is False and replay_pos.deduplicated_by == "event_id"
        with pytest.raises(FormatConversionConflictError):
            service.ingest_event(dict(zero_payload, **{field: 0.01}))
        if field != "remodeling_capex":
            with pytest.raises(FormatConversionConflictError):
                service.ingest_event(dict(zero_payload, **{field: None}))


@pytest.mark.requires_live_env
def test_pg_event_replay_respects_nested_jsonb_numeric_equality(format_conversion_pg):
    database, engines = format_conversion_pg
    first_service, replay_service = (
        FormatConversionService(SqlFormatConversionRepository(engine)) for engine in engines
    )
    payload = _make_event_dict()
    payload["metadata"] = {"audit": {"values": [-0.0, 1.234567890123456e20, 1e20, 1.25, 1]}}
    first = first_service.ingest_event(payload)
    assert first.created is True
    persisted = _pg_rows(
        database,
        "SELECT metadata_json->'audit'->'values' FROM core.store_format_conversions",
    )[0][0]
    assert persisted == [0.0, 123456789012345600000, 100000000000000000000, 1.25, 1]
    assert type(persisted[1]) is int

    for values in (payload["metadata"]["audit"]["values"], persisted):
        replay = replay_service.ingest_event(dict(payload, metadata={"audit": {"values": values}}))
        assert replay.created is False and replay.deduplicated_by == "event_id"
        assert replay.event.event_id == first.event.event_id

    for idx, different in [(1, persisted[1] + 1), (2, "100000000000000000000"), (4, True)]:
        changed = list(persisted)
        changed[idx] = different
        with pytest.raises(FormatConversionConflictError):
            replay_service.ingest_event(dict(payload, metadata={"audit": {"values": changed}}))
    assert _pg_rows(database, "SELECT count(*) FROM core.store_format_conversions") == [(1,)]


@pytest.mark.requires_live_env
def test_pg_official_simulated_bundle_replays_idempotently(format_conversion_pg):
    database, engines = format_conversion_pg
    service = FormatConversionService(SqlFormatConversionRepository(engines[0]))

    bundle, first = service.load_and_ingest_bundle(SIMULATED_BUNDLE_PATH)
    assert bundle.data_provenance == "SIMULATED"
    assert all(result.created for result in first)

    restarted = FormatConversionService(SqlFormatConversionRepository(engines[1]))
    _, replay = restarted.load_and_ingest_bundle(SIMULATED_BUNDLE_PATH)
    assert [result.created for result in replay] == [False] * len(first)
    assert _pg_rows(database, "SELECT count(*) FROM core.store_format_conversions")[0][0] == len(
        first
    )
