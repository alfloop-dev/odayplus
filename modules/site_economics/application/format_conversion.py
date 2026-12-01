"""Application service for brownfield store format conversion ingestion and simulation.

Coordinates event contract validation, idempotent persistence, conversion ramp
curve lookup, and brownfield financial simulation through one production path.
Simulated assumption datasets and future real H04 data exports are loaded
through the exact same ``load_conversion_bundle`` / ``ingest_events`` /
``simulate_event`` path with zero hardcoded simulated defaults in code.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from modules.site_economics.domain.format_conversion import (
    ConversionRampCurveRegistry,
    FormatConversionEvent,
    FormatConversionValidationError,
    FormatConversionWriteResult,
    parse_conversion_ramp_curve,
    validate_format_conversion_event,
)
from modules.site_economics.domain.formats import (
    DEFAULT_FORMAT_REGISTRY,
    TargetFormatRegistry,
    TargetFormatSpec,
)
from modules.site_economics.domain.models import RampCurveSpec, SiteOperatingParameters
from modules.site_economics.domain.simulator import (
    ConversionSimulationInput,
    ConversionSimulationResult,
    SiteEconomicsSimulator,
)
from modules.site_economics.infrastructure.repositories import FormatConversionRepository


@dataclass(frozen=True, slots=True)
class ConversionDataBundle:
    """Typed payload loaded from a JSON event/ramp dataset (real or SIMULATED)."""

    data_provenance: str
    ramp_curves: tuple[RampCurveSpec, ...]
    events: tuple[FormatConversionEvent, ...]


@dataclass(frozen=True, slots=True)
class StoreConversionPortfolioSummary:
    """Aggregated conversion cost and simulation summary for one store."""

    store_id: str
    tenant_id: str
    event_count: int
    total_remodeling_capex: float
    total_net_capex: float | None
    total_downtime_loss: float | None
    all_fully_quantified: bool
    unquantified_event_ids: tuple[str, ...]
    results: tuple[ConversionSimulationResult, ...]


def load_conversion_bundle(path: str | Path) -> ConversionDataBundle:
    """Load ramp curves and FORMAT_CONVERSION events from a JSON file.

    Both the documented SIMULATED dataset and future real H04 exports share
    this exact loader so real data replaces simulated inputs without code
    changes.
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise FormatConversionValidationError(
            "FORMAT_CONVERSION_BUNDLE_INVALID: top-level JSON must be an object"
        )
    provenance = str(raw.get("data_provenance") or "UNSPECIFIED")
    raw_curves = raw.get("ramp_curves") or ()
    raw_events = raw.get("events") or ()
    if not isinstance(raw_curves, list | tuple):
        raise FormatConversionValidationError(
            "FORMAT_CONVERSION_BUNDLE_INVALID: ramp_curves must be a list"
        )
    if not isinstance(raw_events, list | tuple):
        raise FormatConversionValidationError(
            "FORMAT_CONVERSION_BUNDLE_INVALID: events must be a list"
        )
    curves = tuple(parse_conversion_ramp_curve(item) for item in raw_curves)
    events = tuple(FormatConversionEvent.from_dict(item) for item in raw_events)
    return ConversionDataBundle(
        data_provenance=provenance,
        ramp_curves=curves,
        events=events,
    )


class FormatConversionService:
    """Coordinates conversion event ingestion, replay deduplication, and simulation."""

    def __init__(
        self,
        repository: FormatConversionRepository,
        *,
        format_registry: TargetFormatRegistry | None = None,
        ramp_registry: ConversionRampCurveRegistry | None = None,
        simulator: SiteEconomicsSimulator | None = None,
    ) -> None:
        self.repository = repository
        self.format_registry = format_registry or DEFAULT_FORMAT_REGISTRY
        self.ramp_registry = (
            ramp_registry if ramp_registry is not None else ConversionRampCurveRegistry()
        )
        self.simulator = simulator or SiteEconomicsSimulator()

    def register_ramp_curve(self, curve: RampCurveSpec) -> None:
        """Register an explicit brownfield conversion ramp curve."""
        self.ramp_registry.register(curve)

    def ingest_event(
        self, payload: FormatConversionEvent | Mapping[str, Any]
    ) -> FormatConversionWriteResult:
        """Validate and idempotently persist a single FORMAT_CONVERSION event."""
        event = (
            payload
            if isinstance(payload, FormatConversionEvent)
            else FormatConversionEvent.from_dict(payload)
        )
        validate_format_conversion_event(event, format_registry=self.format_registry)
        return self.repository.record_event(event)

    def ingest_events(
        self, payloads: Sequence[FormatConversionEvent | Mapping[str, Any]]
    ) -> list[FormatConversionWriteResult]:
        """Validate and idempotently persist a sequence of FORMAT_CONVERSION events."""
        return [self.ingest_event(item) for item in payloads]

    def load_and_ingest_bundle(
        self, path: str | Path
    ) -> tuple[ConversionDataBundle, list[FormatConversionWriteResult]]:
        """Load a JSON bundle (simulated or real) and ingest all curves & events."""
        bundle = load_conversion_bundle(path)
        for curve in bundle.ramp_curves:
            self.register_ramp_curve(curve)
        results = self.ingest_events(bundle.events)
        return bundle, results

    def simulate_event(
        self,
        event: FormatConversionEvent,
        operating_params: SiteOperatingParameters,
        *,
        target_format_spec: TargetFormatSpec | None = None,
        conversion_ramp_spec: RampCurveSpec | None = None,
        horizon_months: int = 60,
        annual_discount_rate: float = 0.08,
        demand_multiplier: float = 1.0,
        competitor_discount: float = 0.0,
        cannibalization_discount: float = 0.0,
        custom_debt_ratio: float | None = None,
        custom_interest_rate: float | None = None,
        custom_rent_amount: float | None = None,
    ) -> ConversionSimulationResult:
        """Simulate the brownfield financial impact of a persisted conversion event.

        Never falls back to greenfield ``target_format_spec.ramp_spec`` when
        ``event.ramp_curve_id`` is ``None`` or missing from ``ramp_registry``.
        """
        validate_format_conversion_event(event, format_registry=self.format_registry)
        resolved_target = (
            target_format_spec
            if target_format_spec is not None
            else self.format_registry.get(event.to_format_code)
        )

        resolved_ramp: RampCurveSpec | None = conversion_ramp_spec
        if resolved_ramp is None and event.ramp_curve_id is not None:
            try:
                resolved_ramp = self.ramp_registry.get(event.ramp_curve_id)
            except KeyError as exc:
                raise FormatConversionValidationError(
                    f"CONVERSION_RAMP_UNREGISTERED: ramp_curve_id '{event.ramp_curve_id}' "
                    "is not registered in ConversionRampCurveRegistry; greenfield ramp is never substituted"
                ) from exc

        sim_input = ConversionSimulationInput.from_event(
            event,
            target_format_spec=resolved_target,
            operating_params=operating_params,
            conversion_ramp_spec=resolved_ramp,
            horizon_months=horizon_months,
            annual_discount_rate=annual_discount_rate,
            demand_multiplier=demand_multiplier,
            competitor_discount=competitor_discount,
            cannibalization_discount=cannibalization_discount,
            custom_debt_ratio=custom_debt_ratio,
            custom_interest_rate=custom_interest_rate,
            custom_rent_amount=custom_rent_amount,
        )
        return self.simulator.simulate_conversion(sim_input)

    def summarize_store_conversions(
        self,
        store_id: str,
        *,
        tenant_id: str,
        operating_params: SiteOperatingParameters,
        target_format_specs: Mapping[str, TargetFormatSpec] | None = None,
        horizon_months: int = 60,
        annual_discount_rate: float = 0.08,
    ) -> StoreConversionPortfolioSummary:
        """Read deduplicated events for a store and aggregate conversion economics."""
        events = self.repository.list_by_store(store_id, tenant_id=tenant_id)
        results: list[ConversionSimulationResult] = []
        for event in events:
            override_spec = (
                target_format_specs.get(event.to_format_code.upper())
                if target_format_specs is not None
                else None
            )
            results.append(
                self.simulate_event(
                    event,
                    operating_params,
                    target_format_spec=override_spec,
                    horizon_months=horizon_months,
                    annual_discount_rate=annual_discount_rate,
                )
            )

        total_remodeling = round(sum(r.remodeling_capex for r in results), 2)
        all_net_known = all(r.net_capex is not None for r in results)
        total_net = (
            round(sum(r.net_capex for r in results if r.net_capex is not None), 2)
            if all_net_known
            else None
        )
        all_downtime_known = all(r.downtime_loss is not None for r in results)
        total_downtime = (
            round(sum(r.downtime_loss for r in results if r.downtime_loss is not None), 2)
            if all_downtime_known
            else None
        )
        unquantified_ids = tuple(
            r.event_id for r in results if not r.is_fully_quantified and r.event_id is not None
        )
        return StoreConversionPortfolioSummary(
            store_id=store_id,
            tenant_id=tenant_id,
            event_count=len(results),
            total_remodeling_capex=total_remodeling,
            total_net_capex=total_net,
            total_downtime_loss=total_downtime,
            all_fully_quantified=all(r.is_fully_quantified for r in results),
            unquantified_event_ids=unquantified_ids,
            results=tuple(results),
        )
