"""Infrastructure repositories and data platform adapters for Market Intelligence BFF.

Contract: `odayplus.market-intelligence-api.v2`.
Task ID: `ODP-API-001`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Protocol, runtime_checkable

from modules.external_data.application.market_data_facade import (
    MarketDataAuthorizationError,
    MarketDataFacade,
    MarketDataFacadeError,
    MarketDataNotFoundError,
    MarketDataValidationError,
)
from modules.external_data.infrastructure.data_platform_client import (
    COVERAGE_CELL_PARAMS,
    DataPlatformIntegrityError,
    DataPlatformTenantConflictError,
    DataPlatformTransport,
    DataPlatformValidationError,
    check_raw_tenant_integrity,
    coverage_cell_value_matches,
    extract_authoritative_envelope_tenants,
    extract_envelope_tenants,
)
from modules.market_intelligence_api.application.auth import (
    MarketIntelligenceAuthorizationError,
    MarketIntelligenceError,
    MarketIntelligenceNotFoundError,
    MarketIntelligenceValidationError,
)
from modules.market_intelligence_api.domain.models import (
    AcquisitionPlanFilter,
    CoverageFilter,
    DataGapFilter,
)
from packages.oday_data_product_contracts_client.models.coverage_surface import (
    CoverageCell,
    CoverageSurface,
    DataGap,
    DataGapDocument,
)
from packages.oday_data_product_contracts_client.models.data_acquisition_plan import (
    DataAcquisitionPlan,
)
from packages.oday_data_product_contracts_client.models.market_cell_profile import (
    MarketCellProfile,
    MarketCellProfileDocument,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    PeriodGrain,
    SiteMarketContext,
    SiteMarketContextDocument,
)
from shared.auth import Principal


def _effective_tenant_id(
    tenant_id: str | None,
    principal: Principal | None,
) -> str | None:
    """Resolve the tenant scope used by every raw data-platform read."""
    value = tenant_id or (principal.tenant_id if principal is not None else None)
    clean_value = str(value).strip() if value is not None else ""
    return clean_value or None


def _payload_is_in_tenant_scope(
    payload: Mapping[str, Any] | None,
    tenant_id: str | None,
    *,
    contract_id: str | None = None,
) -> bool:
    """Fail closed when a raw payload cannot prove unambiguous tenant ownership."""
    if payload is None:
        return False
    all_tenants = extract_envelope_tenants(payload)
    if len(all_tenants) > 1:
        return False
    if tenant_id is None:
        return True
    return tenant_id in extract_authoritative_envelope_tenants(
        payload, contract_id=contract_id
    )


def _require_unambiguous_tenant_scope(
    payload: Mapping[str, Any] | None,
    tenant_id: str | None,
    *,
    contract_id: str,
) -> bool:
    """Return True when payload is unambiguously in ``tenant_id`` scope; raise on tenant conflicts."""
    if payload is None:
        return False
    all_tenants = extract_envelope_tenants(payload)
    if tenant_id is None:
        if len(all_tenants) > 1:
            raise MarketIntelligenceAuthorizationError(
                f"{contract_id} envelope contains conflicting tenant identifiers",
                code="cross_tenant_access_denied",
                details={"contract_id": contract_id},
            )
        return True
    auth_tenants = extract_authoritative_envelope_tenants(
        payload, contract_id=contract_id
    )
    if tenant_id not in auth_tenants:
        return False
    if len(all_tenants) > 1:
        raise MarketIntelligenceAuthorizationError(
            f"{contract_id} envelope contains conflicting tenant identifiers",
            code="cross_tenant_access_denied",
            details={"contract_id": contract_id},
        )
    return True


def _parse_acquisition_plan(raw: Mapping[str, Any]) -> DataAcquisitionPlan:
    """Validate raw acquisition-plan metadata/policy types and decode the pinned model."""
    for dict_field in ("metadata", "policy"):
        if dict_field in raw and not isinstance(raw[dict_field], Mapping):
            raise MarketIntelligenceValidationError(
                "emgi.data-acquisition-plan.v1 failed contract integrity validation",
                details={
                    "contract_id": "emgi.data-acquisition-plan.v1",
                    "integrity_violations": [f"{dict_field}:type"],
                },
            )
    try:
        return DataAcquisitionPlan.from_dict(raw)
    except Exception as err:
        raise MarketIntelligenceValidationError(
            "Failed to parse DataAcquisitionPlan",
            details={"contract_id": "emgi.data-acquisition-plan.v1"},
        ) from err


def _fetch_document_checked(
    transport: DataPlatformTransport,
    contract_id: str,
    *,
    document_id: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Fetch a raw document and translate data-platform conflict/validation errors."""
    try:
        return transport.fetch_document(contract_id, document_id=document_id, params=params)
    except DataPlatformTenantConflictError as err:
        raise MarketIntelligenceAuthorizationError(
            str(err),
            code="cross_tenant_access_denied",
            details=err.details,
        ) from err
    except DataPlatformValidationError as err:
        raise MarketIntelligenceValidationError(str(err), details=err.details) from err


def _product_read_params(
    *,
    resource_key: str | None = None,
    resource_id: str | None = None,
    period_grain: PeriodGrain | str | None = None,
    period_key: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Build the raw query used to prove a facade product read is scoped."""
    params: dict[str, Any] = {}
    if resource_key is not None and resource_id is not None:
        params[resource_key] = resource_id
    if period_grain is not None:
        params["period_grain"] = str(
            period_grain.value if isinstance(period_grain, PeriodGrain) else period_grain
        )
    if period_key is not None:
        params["period_key"] = period_key
    if tenant_id is not None:
        params["tenant_id"] = tenant_id
    return params


def _require_scoped_product_document(
    transport: DataPlatformTransport,
    contract_id: str,
    *,
    document_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    tenant_id: str | None,
    resource_id: str | None,
) -> None:
    """Require raw product evidence before returning a facade projection."""
    raw = _fetch_document_checked(
        transport, contract_id, document_id=document_id, params=params
    )
    if not _require_unambiguous_tenant_scope(raw, tenant_id, contract_id=contract_id):
        raise MarketIntelligenceNotFoundError(
            f"Unscoped {contract_id} read rejected (resource_id={resource_id})",
            details={
                "contract_id": contract_id,
                "resource_id": resource_id,
                "tenant_id": tenant_id,
            },
        )


def _coverage_cell_predicates(filters: CoverageFilter | None) -> dict[str, str]:
    """Collect the coverage-cell predicates a caller actually supplied.

    Every one of these names is a `CoverageCell` field, not a surface
    envelope field, so they narrow which cells the surface reports.
    """
    if filters is None:
        return {}
    predicates: dict[str, str] = {}
    for name in COVERAGE_CELL_PARAMS:
        value = getattr(filters, name, None)
        if value:
            predicates[name] = str(value)
    return predicates


def _coverage_cell_matches(cell: CoverageCell, predicates: Mapping[str, str]) -> bool:
    """True when a cell satisfies every supplied predicate."""
    return all(
        coverage_cell_value_matches(name, getattr(cell, name, None), value)
        for name, value in predicates.items()
    )


def _project_coverage_surface(
    surface: CoverageSurface,
    *,
    predicates: Mapping[str, str],
    limit: int,
    surface_id: str | None,
) -> CoverageSurface:
    """Narrow a stored surface to the cells the query asked for.

    Filtering is applied here as well as in the transport so the semantics
    hold for any transport, including one that ignores query parameters and
    returns the whole document. A filter that matches no cell is an empty
    result, not a surface served with cells the caller excluded.

    Contract-level aggregates (`state_breakdown`, `freshness`,
    `search_completeness`) are left exactly as the producer published them:
    they describe the whole surface and the BFF cannot honestly recompute
    them from an embedded cell subset. The projection is reported in
    `metadata.cell_query` instead.
    """
    if not predicates and limit <= 0:
        return surface

    matched = [cell for cell in surface.cells if _coverage_cell_matches(cell, predicates)]
    if predicates and not matched:
        raise MarketIntelligenceNotFoundError(
            f"No coverage cell matches the query (surface_id={surface.surface_id}, "
            f"filters={dict(predicates)})",
            details={
                "surface_id": surface_id or surface.surface_id,
                "filters": dict(predicates),
            },
        )

    visible = matched[:limit] if limit > 0 else matched
    if not predicates and len(visible) == len(surface.cells):
        return surface

    metadata = dict(surface.metadata)
    metadata["cell_query"] = {
        "filters": dict(predicates),
        "limit": limit if limit > 0 else None,
        "cell_count_published": len(surface.cells),
        "cell_count_matched": len(matched),
        "cell_count_returned": len(visible),
        "truncated_by_limit": len(visible) < len(matched),
    }
    return replace(surface, cells=visible, metadata=metadata)


@runtime_checkable
class MarketIntelligenceRepository(Protocol):
    """Protocol for Market Intelligence data access."""

    def get_site_context(
        self,
        site_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> SiteMarketContext: ...

    def get_site_context_document(
        self,
        document_id: str | None = None,
        *,
        site_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> SiteMarketContextDocument: ...

    def get_market_cell_profile(
        self,
        cell_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> MarketCellProfile: ...

    def get_market_cell_profile_document(
        self,
        document_id: str | None = None,
        *,
        cell_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> MarketCellProfileDocument: ...

    def get_coverage_surface(
        self,
        surface_id: str | None = None,
        *,
        filters: CoverageFilter | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> CoverageSurface: ...

    def list_data_gaps(
        self,
        *,
        filters: DataGapFilter | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> list[DataGap]: ...

    def get_data_gap(
        self,
        gap_id: str,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> DataGap: ...

    def list_acquisition_plans(
        self,
        *,
        filters: AcquisitionPlanFilter | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> list[DataAcquisitionPlan]: ...

    def get_acquisition_plan(
        self,
        plan_id: str,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> DataAcquisitionPlan: ...

    def save_acquisition_plan(
        self,
        plan: DataAcquisitionPlan,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> DataAcquisitionPlan: ...


class DataPlatformMarketIntelligenceRepository:
    """Production data access adapter delegating to MarketDataFacade and DataPlatformTransport."""

    def __init__(
        self,
        facade: MarketDataFacade,
        *,
        transport: DataPlatformTransport | None = None,
    ) -> None:
        self._facade = facade
        self._transport = transport or facade.client.transport
        self._local_plans: dict[tuple[str | None, str], DataAcquisitionPlan] = {}

    @property
    def facade(self) -> MarketDataFacade:
        return self._facade

    @property
    def transport(self) -> DataPlatformTransport:
        return self._transport

    def get_site_context(
        self,
        site_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> SiteMarketContext:
        try:
            context = self._facade.get_site_market_context(
                site_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=tenant_id,
                principal=principal,
            )
            effective_tenant = _effective_tenant_id(tenant_id, principal)
            _require_scoped_product_document(
                self._transport,
                "emgi.site-market-context.v1",
                params=_product_read_params(
                    resource_key="site_id",
                    resource_id=site_id,
                    period_grain=period_grain,
                    period_key=period_key,
                    tenant_id=effective_tenant,
                ),
                tenant_id=effective_tenant,
                resource_id=site_id,
            )
            return context
        except MarketDataAuthorizationError as err:
            if err.code == "missing_tenant":
                raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
            raise MarketIntelligenceAuthorizationError(
                str(err), code=err.code, details=err.details
            ) from err
        except MarketDataNotFoundError as err:
            raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
        except MarketDataValidationError as err:
            raise MarketIntelligenceValidationError(str(err), details=err.details) from err
        except MarketDataFacadeError as err:
            raise MarketIntelligenceError(str(err), code=err.code, details=err.details) from err

    def get_site_context_document(
        self,
        document_id: str | None = None,
        *,
        site_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> SiteMarketContextDocument:
        try:
            document = self._facade.get_site_market_context_document(
                document_id=document_id,
                site_id=site_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=tenant_id,
                principal=principal,
            )
            effective_tenant = _effective_tenant_id(tenant_id, principal)
            _require_scoped_product_document(
                self._transport,
                "emgi.site-market-context.v1",
                document_id=document_id,
                params=_product_read_params(
                    resource_key="site_id",
                    resource_id=site_id,
                    period_grain=period_grain,
                    period_key=period_key,
                    tenant_id=effective_tenant,
                ),
                tenant_id=effective_tenant,
                resource_id=document_id or site_id,
            )
            return document
        except MarketDataAuthorizationError as err:
            if err.code == "missing_tenant":
                raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
            raise MarketIntelligenceAuthorizationError(
                str(err), code=err.code, details=err.details
            ) from err
        except MarketDataNotFoundError as err:
            raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
        except MarketDataValidationError as err:
            raise MarketIntelligenceValidationError(str(err), details=err.details) from err
        except MarketDataFacadeError as err:
            raise MarketIntelligenceError(str(err), code=err.code, details=err.details) from err

    def get_market_cell_profile(
        self,
        cell_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> MarketCellProfile:
        try:
            profile = self._facade.get_market_cell_profile(
                cell_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=tenant_id,
                principal=principal,
            )
            effective_tenant = _effective_tenant_id(tenant_id, principal)
            _require_scoped_product_document(
                self._transport,
                "emgi.market-cell-profile.v1",
                params=_product_read_params(
                    resource_key="cell_id",
                    resource_id=cell_id,
                    period_grain=period_grain,
                    period_key=period_key,
                    tenant_id=effective_tenant,
                ),
                tenant_id=effective_tenant,
                resource_id=cell_id,
            )
            return profile
        except MarketDataAuthorizationError as err:
            if err.code == "missing_tenant":
                raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
            raise MarketIntelligenceAuthorizationError(
                str(err), code=err.code, details=err.details
            ) from err
        except MarketDataNotFoundError as err:
            raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
        except MarketDataValidationError as err:
            raise MarketIntelligenceValidationError(str(err), details=err.details) from err
        except MarketDataFacadeError as err:
            raise MarketIntelligenceError(str(err), code=err.code, details=err.details) from err

    def get_market_cell_profile_document(
        self,
        document_id: str | None = None,
        *,
        cell_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> MarketCellProfileDocument:
        try:
            document = self._facade.get_market_cell_profile_document(
                document_id=document_id,
                cell_id=cell_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=tenant_id,
                principal=principal,
            )
            effective_tenant = _effective_tenant_id(tenant_id, principal)
            _require_scoped_product_document(
                self._transport,
                "emgi.market-cell-profile.v1",
                document_id=document_id,
                params=_product_read_params(
                    resource_key="cell_id",
                    resource_id=cell_id,
                    period_grain=period_grain,
                    period_key=period_key,
                    tenant_id=effective_tenant,
                ),
                tenant_id=effective_tenant,
                resource_id=document_id or cell_id,
            )
            return document
        except MarketDataAuthorizationError as err:
            if err.code == "missing_tenant":
                raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
            raise MarketIntelligenceAuthorizationError(
                str(err), code=err.code, details=err.details
            ) from err
        except MarketDataNotFoundError as err:
            raise MarketIntelligenceNotFoundError(str(err), details=err.details) from err
        except MarketDataValidationError as err:
            raise MarketIntelligenceValidationError(str(err), details=err.details) from err
        except MarketDataFacadeError as err:
            raise MarketIntelligenceError(str(err), code=err.code, details=err.details) from err

    def get_coverage_surface(
        self,
        surface_id: str | None = None,
        *,
        filters: CoverageFilter | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> CoverageSurface:
        effective_tenant = _effective_tenant_id(tenant_id, principal)
        predicates = _coverage_cell_predicates(filters)
        limit = filters.limit if filters else 0

        params: dict[str, Any] = dict(predicates)
        if effective_tenant:
            params["tenant_id"] = effective_tenant

        raw = _fetch_document_checked(
            self._transport,
            "emgi.coverage-surface.v1",
            document_id=surface_id,
            params=params if params else None,
        )
        if not _require_unambiguous_tenant_scope(
            raw, effective_tenant, contract_id="emgi.coverage-surface.v1"
        ):
            raise MarketIntelligenceNotFoundError(
                f"CoverageSurface not found (surface_id={surface_id}, params={params})",
                details={"surface_id": surface_id, "params": params},
            )
        try:
            self._facade.client.validate_product_version_envelope(
                "emgi.coverage-surface.v1", raw, model_name="CoverageSurface"
            )
        except DataPlatformValidationError as err:
            raise MarketIntelligenceValidationError(str(err), details=err.details) from err
        except DataPlatformIntegrityError as err:
            raise MarketIntelligenceError(str(err), code=err.code, details=err.details) from err
        try:
            surface = CoverageSurface.from_dict(raw)
        except Exception as err:
            raise MarketIntelligenceValidationError(
                "Failed to parse CoverageSurface",
                details={"contract_id": "emgi.coverage-surface.v1"},
            ) from err
        try:
            check_raw_tenant_integrity("emgi.coverage-surface.v1", raw, surface)
        except DataPlatformTenantConflictError as err:
            raise MarketIntelligenceAuthorizationError(
                str(err),
                code="cross_tenant_access_denied",
                details=err.details,
            ) from err
        try:
            self._facade.client.validate_coverage_surface(surface, requested_surface_id=surface_id)
        except DataPlatformValidationError as err:
            raise MarketIntelligenceValidationError(str(err), details=err.details) from err
        return _project_coverage_surface(
            surface,
            predicates=predicates,
            limit=limit,
            surface_id=surface_id,
        )

    def list_data_gaps(
        self,
        *,
        filters: DataGapFilter | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> list[DataGap]:
        params: dict[str, Any] = {}
        effective_tenant = _effective_tenant_id(tenant_id, principal)
        if effective_tenant:
            params["tenant_id"] = effective_tenant
        raw = _fetch_document_checked(
            self._transport, "emgi.data-gap.v1", params=params if params else None
        )
        gaps: list[DataGap] = []
        if _require_unambiguous_tenant_scope(
            raw, effective_tenant, contract_id="emgi.data-gap.v1"
        ):
            try:
                self._facade.client.validate_product_version_envelope(
                    "emgi.data-gap.v1", raw, model_name="DataGapDocument"
                )
                doc = DataGapDocument.from_dict(raw)
                self._facade.client.validate_data_gap_document(doc)
                gaps = list(doc.gaps)
            except DataPlatformValidationError as err:
                raise MarketIntelligenceValidationError(str(err), details=err.details) from err
            except DataPlatformIntegrityError as err:
                raise MarketIntelligenceError(str(err), code=err.code, details=err.details) from err
            except Exception as err:
                raise MarketIntelligenceValidationError(
                    "Failed to parse DataGapDocument",
                    details={"contract_id": "emgi.data-gap.v1"},
                ) from err
        else:
            # Fallback: check query_records
            records = self._transport.query_records(
                "emgi.data-gap.v1", filter_params=params if params else None
            )
            for rec in records:
                if not _require_unambiguous_tenant_scope(
                    rec, effective_tenant, contract_id="emgi.data-gap.v1"
                ):
                    continue
                try:
                    self._facade.client.validate_product_version_envelope(
                        "emgi.data-gap.v1", rec, model_name="DataGap", schema_model="DataGap"
                    )
                    gap = DataGap.from_dict(rec)
                    self._facade.client.validate_data_gap(gap)
                    gaps.append(gap)
                except DataPlatformValidationError as err:
                    raise MarketIntelligenceValidationError(str(err), details=err.details) from err
                except DataPlatformIntegrityError as err:
                    raise MarketIntelligenceError(str(err), code=err.code, details=err.details) from err
                except Exception as err:
                    raise MarketIntelligenceValidationError(
                        "Failed to parse DataGap",
                        details={"contract_id": "emgi.data-gap.v1"},
                    ) from err

        by_gap_id: dict[str, DataGap] = {}
        for g in gaps:
            existing = by_gap_id.get(g.gap_id)
            if existing is not None:
                if existing != g:
                    raise MarketIntelligenceValidationError(
                        f"Ambiguous duplicate DataGap records for gap_id={g.gap_id}",
                        details={
                            "contract_id": "emgi.data-gap.v1",
                            "gap_id": g.gap_id,
                            "integrity_violations": ["gaps:ambiguous_target"],
                        },
                    )
                continue
            by_gap_id[g.gap_id] = g
        gaps = list(by_gap_id.values())

        # Apply filters
        if filters:
            if filters.domain:
                gaps = [g for g in gaps if g.domain == filters.domain]
            if filters.gap_kind:
                gaps = [g for g in gaps if g.gap_kind == filters.gap_kind]
            if filters.reason_code:
                gaps = [g for g in gaps if g.reason_code == filters.reason_code]
            if filters.limit > 0:
                gaps = gaps[: filters.limit]

        return gaps

    def get_data_gap(
        self,
        gap_id: str,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> DataGap:
        all_gaps = self.list_data_gaps(tenant_id=tenant_id, principal=principal)
        distinct: list[DataGap] = []
        for g in all_gaps:
            if g.gap_id == gap_id and not any(existing == g for existing in distinct):
                distinct.append(g)
        if len(distinct) > 1:
            raise MarketIntelligenceValidationError(
                f"Ambiguous duplicate DataGap records for gap_id={gap_id}",
                details={
                    "contract_id": "emgi.data-gap.v1",
                    "gap_id": gap_id,
                    "integrity_violations": ["gaps:ambiguous_target"],
                },
            )
        if len(distinct) == 1:
            return distinct[0]
        raise MarketIntelligenceNotFoundError(
            f"Data gap not found: gap_id={gap_id}",
            details={"gap_id": gap_id},
        )

    def _collect_acquisition_plans(
        self,
        *,
        plan_id: str | None = None,
        site_context_id: str | None = None,
        effective_tenant: str | None = None,
    ) -> list[DataAcquisitionPlan]:
        if effective_tenant is not None:
            local_matches: list[DataAcquisitionPlan] = [
                p
                for (t_id, p_id), p in self._local_plans.items()
                if t_id == effective_tenant and (plan_id is None or p_id == plan_id)
            ]
        else:
            local_matches = [
                p
                for (_, p_id), p in self._local_plans.items()
                if plan_id is None or p_id == plan_id
            ]
        plans_by_id: dict[str, DataAcquisitionPlan] = {}
        plans: list[DataAcquisitionPlan] = []

        def _merge_plan(candidate: DataAcquisitionPlan) -> None:
            if plan_id is not None and candidate.plan_id != plan_id:
                return
            existing = plans_by_id.get(candidate.plan_id)
            if existing is not None:
                if existing != candidate:
                    raise MarketIntelligenceValidationError(
                        f"Ambiguous duplicate DataAcquisitionPlan for plan_id={candidate.plan_id}",
                        details={
                            "contract_id": "emgi.data-acquisition-plan.v1",
                            "plan_id": candidate.plan_id,
                            "integrity_violations": ["plans:ambiguous_target"],
                        },
                    )
                return
            plans_by_id[candidate.plan_id] = candidate
            plans.append(candidate)

        for local_plan in local_matches:
            _merge_plan(local_plan)

        params: dict[str, Any] = {}
        if plan_id is not None:
            params["plan_id"] = plan_id
        if site_context_id:
            params["site_context_id"] = site_context_id
        if effective_tenant:
            params["tenant_id"] = effective_tenant

        raw = _fetch_document_checked(
            self._transport,
            "emgi.data-acquisition-plan.v1",
            document_id=plan_id,
            params=params if params else None,
        )
        if _require_unambiguous_tenant_scope(
            raw, effective_tenant, contract_id="emgi.data-acquisition-plan.v1"
        ):
            assert raw is not None
            _merge_plan(_parse_acquisition_plan(raw))

        records = self._transport.query_records(
            "emgi.data-acquisition-plan.v1", filter_params=params if params else None
        )
        for rec in records:
            if not _require_unambiguous_tenant_scope(
                rec, effective_tenant, contract_id="emgi.data-acquisition-plan.v1"
            ):
                continue
            _merge_plan(_parse_acquisition_plan(rec))

        return plans

    def list_acquisition_plans(
        self,
        *,
        filters: AcquisitionPlanFilter | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> list[DataAcquisitionPlan]:
        effective_tenant = _effective_tenant_id(tenant_id, principal)
        plans = self._collect_acquisition_plans(
            site_context_id=filters.site_context_id if filters else None,
            effective_tenant=effective_tenant,
        )

        if filters:
            if filters.status:
                plans = [
                    p
                    for p in plans
                    if p.status.value == filters.status or p.status == filters.status
                ]
            if filters.site_context_id:
                plans = [p for p in plans if p.site_context_id == filters.site_context_id]
            if filters.coverage_surface_id:
                plans = [p for p in plans if p.coverage_surface_id == filters.coverage_surface_id]
            if filters.limit > 0:
                plans = plans[: filters.limit]

        return plans

    def get_acquisition_plan(
        self,
        plan_id: str,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> DataAcquisitionPlan:
        effective_tenant = _effective_tenant_id(tenant_id, principal)
        plans = self._collect_acquisition_plans(
            plan_id=plan_id,
            effective_tenant=effective_tenant,
        )
        if len(plans) > 1:
            raise MarketIntelligenceValidationError(
                f"Ambiguous duplicate DataAcquisitionPlan for plan_id={plan_id}",
                details={
                    "contract_id": "emgi.data-acquisition-plan.v1",
                    "plan_id": plan_id,
                    "integrity_violations": ["plans:ambiguous_target"],
                },
            )
        if len(plans) == 1:
            return plans[0]
        raise MarketIntelligenceNotFoundError(
            f"DataAcquisitionPlan not found: plan_id={plan_id}",
            details={"plan_id": plan_id, "tenant_id": effective_tenant}
            if effective_tenant
            else {"plan_id": plan_id},
        )

    def save_acquisition_plan(
        self,
        plan: DataAcquisitionPlan,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
    ) -> DataAcquisitionPlan:
        effective_tenant = tenant_id or (principal.tenant_id if principal is not None else None)
        self._local_plans[(effective_tenant, plan.plan_id)] = plan
        return plan


__all__ = [
    "DataPlatformMarketIntelligenceRepository",
    "MarketIntelligenceRepository",
]
