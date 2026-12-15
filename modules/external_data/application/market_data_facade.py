"""Market Data Read Facade.

Contract: `odayplus.market-data-facade.v2`.
Part of Task: `ODP-LEGACY-FACADE-001`.

This application facade provides the single unified read interface for market data products
(SiteMarketContext, MarketCellProfile, CatchmentProfile, PropertyObservation) and foundation datasets
(StoreReference, StoreDayCoverage, PlatformFoundation).

Architectural Invariants:
1. Product authorization remains in odayplus: every query evaluates the caller's Principal and tenant scope.
2. Strictly read-only semantics: zero provider credentials, zero raw HTTP fetch, zero database table writes.
3. Consumes only generated versioned contract clients (ODP-XR-CLIENT-001, ODP-XR-PRODUCT-CLIENT-001).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, NoReturn

from modules.external_data.infrastructure.data_platform_client import (
    LISTING_EVIDENCE_CONFLICTS_KEY,
    WITHDRAWN_LISTING_STATUSES,
    DataPlatformClient,
    DataPlatformClientError,
    DataPlatformDocumentNotFoundError,
    DataPlatformIntegrityError,
    DataPlatformTenantConflictError,
    DataPlatformTransport,
    DataPlatformValidationError,
    PropertyListingEvidence,
    extract_authoritative_envelope_tenants,
    extract_envelope_tenants,
    resolve_effective_listing_status,
    select_matching_catchment_profile,
    select_matching_market_cell_profile,
    select_matching_property_entity,
    select_matching_site_market_context,
    select_matching_status_history,
)
from packages.oday_data_contracts_client.models import (
    EMGIPlatformFoundationConfig,
    OperationalStartObservation,
    StoreDailyPerformance,
    StoreDayCoverage,
    StoreReference,
)
from packages.oday_data_product_contracts_client.models import (
    CatchmentProfileDocument,
    MarketCellProfileDocument,
    PropertyObservationDocument,
    SiteMarketContextDocument,
)
from packages.oday_data_product_contracts_client.models.catchment_profile import (
    CatchmentProfile,
)
from packages.oday_data_product_contracts_client.models.market_cell_profile import (
    MarketCellProfile,
)
from packages.oday_data_product_contracts_client.models.property_observation import (
    PropertyEntity,
    PropertyListingObservation,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    DomainStatus,
    PeriodGrain,
    ReadinessLevel,
    SiteCatchment,
    SiteCompetitor,
    SiteCoverage,
    SiteDemand,
    SiteEvent,
    SiteIdentity,
    SiteListing,
    SiteMarketContext,
    SiteMobility,
    SitePOI,
    SiteRent,
    SiteTraffic,
    SourceSupportSummary,
    TravelMode,
)
from shared.audit.policy import build_security_event
from shared.auth import (
    ANONYMOUS,
    AccessRequest,
    Action,
    DataClassification,
    Decision,
    Principal,
    ResourceDescriptor,
    Role,
    TenantAccessWaiver,
    TenantAccessWaiverRegistry,
    check_tenant_isolation,
)
from shared.auth.engine import AuthorizationEngine

FACADE_CONTRACT = "odayplus.market-data-facade.v2"
FACADE_VERSION = "2.0.0"

# ---------------------------------------------------------------------------
# Reversible consumer cutover switch (ODP-XR-CUTOVER-ACTIVATE-002)
# ---------------------------------------------------------------------------
# One env-driven switch decides, for every consumer of legacy external
# ingestion, whether odayplus still fetches (`LEGACY_ONLY`), fetches while the
# platform read path is exercised alongside it (`DUAL_RUN`), or has handed the
# datasets over entirely (`PLATFORM_PRIMARY`).
#
# It lives here rather than in each consumer because the API trigger, the
# scheduler tick and the worker handler have to agree on the answer. A
# scheduler that still enqueues while the worker dead-letters produces nothing
# but dead letters, so three independent readings of the environment is the one
# failure mode a cutover switch may not have.
#
# ODP-XR-CUTOVER-ACTIVATE-002 activates the cutover by setting the default to
# `PLATFORM_PRIMARY`: ODayPlus consumers read versioned data-platform snapshots
# directly, external ingestion is decommissioned by default, and legacy fetch
# paths remain available only as an emergency rollback via kill switch.

FACADE_MODE_ENV = "ODAY_MARKET_DATA_FACADE_MODE"
KILL_SWITCH_ENV = "ODAY_MARKET_DATA_KILL_SWITCH_ACTIVE"

CUTOVER_MODE_LEGACY_ONLY = "LEGACY_ONLY"
CUTOVER_MODE_DUAL_RUN = "DUAL_RUN"
CUTOVER_MODE_PLATFORM_PRIMARY = "PLATFORM_PRIMARY"

CUTOVER_MODES = (
    CUTOVER_MODE_LEGACY_ONLY,
    CUTOVER_MODE_DUAL_RUN,
    CUTOVER_MODE_PLATFORM_PRIMARY,
)
DEFAULT_CUTOVER_MODE = CUTOVER_MODE_PLATFORM_PRIMARY

#: PR #970 named the rolled-back state `LEGACY_FALLBACK`. It describes the same
#: consumer behaviour as `LEGACY_ONLY`, so it resolves to it instead of
#: becoming a fourth mode nobody can tell apart from the third.
_CUTOVER_MODE_ALIASES = {"LEGACY_FALLBACK": CUTOVER_MODE_LEGACY_ONLY}

#: Modes in which odayplus still owns external fetch: the manual API trigger,
#: the scheduler tick and the worker handler all stay live.
_LEGACY_FETCH_MODES = frozenset({CUTOVER_MODE_LEGACY_ONLY, CUTOVER_MODE_DUAL_RUN})

#: Modes in which the data-platform snapshot read path is consulted. `DUAL_RUN`
#: reads it for comparison only; `PLATFORM_PRIMARY` serves it.
_PLATFORM_READ_MODES = frozenset({CUTOVER_MODE_DUAL_RUN, CUTOVER_MODE_PLATFORM_PRIMARY})

ROLLBACK_PROBE_SITE_ID = "cutover-probe-site"
ROLLBACK_PROBE_TENANT_ID = "rollback-probe-tenant"

#: Freshness SLA reported for a platform-sourced snapshot row. The published
#: release carries no per-source SLA of its own, so the consumer states the one
#: it holds the platform to rather than inventing a number per request.
DEFAULT_SNAPSHOT_FRESHNESS_SLA_SECONDS = 24 * 60 * 60

#: Release arms the pinned client verifies, each reported as one snapshot row.
PLATFORM_SNAPSHOT_ARMS = ("foundation", "product")

# Roles inherently permitted to read market data products and foundation references
ALLOWED_MARKET_DATA_ROLES = frozenset({
    Role.PLATFORM_ADMIN,
    Role.ARCHITECTURE_OWNER,
    Role.DATA_OWNER,
    Role.MODEL_OWNER,
    Role.RELEASE_OWNER,
    Role.EXPANSION_USER,
    Role.SITE_REVIEWER,
    Role.OPERATIONS_MANAGER,
    Role.REGIONAL_SUPERVISOR,
    Role.PRICING_MANAGER,
    Role.MARKETING_MANAGER,
    Role.FINANCE_LEGAL,
    Role.COMPLIANCE_OFFICER,
    Role.RECORDS_MANAGER,
    Role.RETENTION_MANAGER,
    Role.EXECUTIVE,
    Role.FRANCHISEE,
    Role.AUDITOR,
})


class MarketDataFacadeError(Exception):
    """Base error for MarketDataFacade operations."""

    def __init__(self, message: str, *, code: str = "market_data_facade_error", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details) if details else {}


class MarketDataAuthorizationError(MarketDataFacadeError, PermissionError):
    """Raised when access to market data is denied by authorization policy."""

    def __init__(self, message: str, *, code: str = "market_data_unauthorized", details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code=code, details=details)


class MarketDataNotFoundError(MarketDataFacadeError, LookupError):
    """Raised when the requested market data entity or document does not exist."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="market_data_not_found", details=details)


class MarketDataValidationError(MarketDataFacadeError, ValueError):
    """Raised when data platform payload fails contract schema validation."""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code="market_data_validation_error", details=details)


_extract_envelope_tenants = extract_envelope_tenants
_extract_authoritative_envelope_tenants = extract_authoritative_envelope_tenants


def _extract_envelope_tenant(envelope: Any) -> str | None:
    all_tenants = extract_envelope_tenants(envelope)
    auth_tenants = extract_authoritative_envelope_tenants(envelope)
    if len(auth_tenants) == 1 and all_tenants <= auth_tenants:
        return next(iter(auth_tenants))
    return None


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def kill_switch_active(env: Mapping[str, str] | None = None) -> bool:
    """True when the operator has pulled the rollback lever."""
    raw = str(_env_source(env).get(KILL_SWITCH_ENV, "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def resolve_cutover_mode(env: Mapping[str, str] | None = None) -> str:
    """Return the effective cutover mode for this process, right now.

    Callers must resolve per request / per tick rather than caching at start-up:
    the point of the switch is that an operator can move a running deployment
    back to legacy without a redeploy.

    The kill switch is evaluated before the configured mode is validated. It is
    the emergency lever, so a rollback must not be blocked by a typo in the very
    variable the operator is rolling back from.

    Raises:
        MarketDataValidationError: the configured mode is not one this
            deployment knows. Refusing beats guessing: silently continuing to
            fetch while an operator believes they cut over is the failure this
            switch exists to prevent.
    """
    source = _env_source(env)
    if kill_switch_active(source):
        return CUTOVER_MODE_LEGACY_ONLY

    raw = str(source.get(FACADE_MODE_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_CUTOVER_MODE
    normalized = raw.upper()
    normalized = _CUTOVER_MODE_ALIASES.get(normalized, normalized)
    if normalized not in CUTOVER_MODES:
        raise MarketDataValidationError(
            f"Unsupported {FACADE_MODE_ENV}={raw!r}: expected one of "
            + ", ".join(CUTOVER_MODES),
            details={
                "env_var": FACADE_MODE_ENV,
                "value": raw,
                "supported": list(CUTOVER_MODES),
            },
        )
    return normalized


def legacy_external_fetch_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True while odayplus still owns external fetch (manual, scheduled, worker)."""
    return resolve_cutover_mode(env) in _LEGACY_FETCH_MODES


def platform_read_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True when the data-platform snapshot read path should be consulted."""
    return resolve_cutover_mode(env) in _PLATFORM_READ_MODES


def cutover_state(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Operator-facing description of the switch, for responses and logs.

    Reports both the configured and the effective mode so a pulled kill switch
    is visible as a rollback rather than as someone having edited the config.
    """
    source = _env_source(env)
    killed = kill_switch_active(source)
    effective = resolve_cutover_mode(source)
    configured = str(source.get(FACADE_MODE_ENV, "") or "").strip().upper()
    configured = _CUTOVER_MODE_ALIASES.get(configured, configured) or DEFAULT_CUTOVER_MODE
    return {
        "mode": effective,
        "configured_mode": configured,
        "kill_switch_active": killed,
        "legacy_external_fetch_enabled": effective in _LEGACY_FETCH_MODES,
        "platform_read_enabled": effective in _PLATFORM_READ_MODES,
    }


_GLOBAL_FOUNDATION_RESOURCE_TYPES = frozenset({
    "platform_foundation_config",
    "store_reference",
    "store_coverage",
    "store_performance",
    "operational_start",
})


class MarketDataFacade:
    """Application facade providing unified, authorized read access to EMGI data platform products.

    Contract: `odayplus.market-data-facade.v2`.
    """

    def __init__(
        self,
        client: DataPlatformClient | None = None,
        auth_engine: AuthorizationEngine | None = None,
        *,
        transport: DataPlatformTransport | None = None,
        enforce_auth: bool = True,
        waiver_registry: TenantAccessWaiverRegistry | None = None,
    ) -> None:
        if client is not None:
            self._client = client
        elif transport is not None:
            self._client = DataPlatformClient(transport=transport)
        else:
            raise MarketDataFacadeError(
                "MarketDataFacade requires an explicit DataPlatformClient or DataPlatformTransport.",
                code="missing_client",
            )
        self._auth_engine = auth_engine if auth_engine is not None else AuthorizationEngine()
        self._enforce_auth = enforce_auth
        self._waiver_registry = waiver_registry

    @property
    def client(self) -> DataPlatformClient:
        return self._client

    @property
    def auth_engine(self) -> AuthorizationEngine:
        return self._auth_engine

    @property
    def contract(self) -> str:
        return FACADE_CONTRACT

    @property
    def version(self) -> str:
        return FACADE_VERSION

    # -----------------------------------------------------------------------
    # Authorization & Governance
    # -----------------------------------------------------------------------

    def _authorize_read(
        self,
        resource_type: str,
        resource_id: str | None,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        classification: DataClassification = DataClassification.CONFIDENTIAL,
        waiver: TenantAccessWaiver | str | None = None,
        record_allow_audit: bool = True,
    ) -> str | None:
        """Enforce odayplus product authorization and tenant isolation rules.

        Returns:
            The effective tenant_id to be forwarded to downstream client queries.
        """
        if not self._enforce_auth and principal is None:
            return tenant_id

        if principal is None:
            raise MarketDataAuthorizationError(
                "Authentication required: no principal provided for market data read",
                code="authentication_required",
                details={"resource_type": resource_type, "resource_id": resource_id},
            )

        clean_tenant = str(tenant_id).strip() if tenant_id else ""
        access = AccessRequest(
            principal=principal,
            action=Action.VIEW,
            resource=ResourceDescriptor(
                type=resource_type,
                resource_id=resource_id,
                tenant_id=clean_tenant or None,
                data_classification=classification,
            ),
        )

        if not principal.authenticated:
            decision = Decision.deny("Principal is not authenticated", policy_id="authenticated")
            if hasattr(self._auth_engine, "audit_log"):
                self._auth_engine.audit_log.record(build_security_event(access, decision))
            raise MarketDataAuthorizationError(
                "Principal is not authenticated",
                code="unauthenticated_principal",
                details={"subject_id": principal.subject_id, "resource_type": resource_type},
            )

        # 1. Tenant Isolation using the shared fail-closed guard
        is_foundation = resource_type in _GLOBAL_FOUNDATION_RESOURCE_TYPES
        tenant_decision = None
        if not (is_foundation and not clean_tenant):
            tenant_decision = check_tenant_isolation(
                principal=principal,
                resource_tenant_id=clean_tenant or None,
                resource_type=resource_type,
                resource_id=resource_id,
                waiver=waiver,
                waiver_registry=self._waiver_registry,
            )
            if not tenant_decision.allowed:
                if hasattr(self._auth_engine, "audit_log"):
                    self._auth_engine.audit_log.record(
                        build_security_event(access, tenant_decision)
                    )
                code = (
                    "missing_tenant"
                    if "missing" in tenant_decision.reason.lower()
                    else "cross_tenant_access_denied"
                )
                raise MarketDataAuthorizationError(
                    tenant_decision.reason,
                    code=code,
                    details={
                        "principal_tenant_id": principal.tenant_id,
                        "resource_tenant_id": clean_tenant or None,
                        "resource_id": resource_id,
                        "policy_id": tenant_decision.policy_id,
                    },
                )

        # 2. RBAC / Role Check - Every caller must have at least one allowed role
        has_allowed_role = any(role in ALLOWED_MARKET_DATA_ROLES for role in principal.roles)
        if not has_allowed_role:
            role_names = [getattr(r, "value", str(r)) for r in principal.roles]
            decision = Decision.deny(
                f"Principal {principal.subject_id!r} with roles {role_names} is not authorized for market data",
                policy_id="rbac",
            )
            if hasattr(self._auth_engine, "audit_log"):
                self._auth_engine.audit_log.record(build_security_event(access, decision))
            raise MarketDataAuthorizationError(
                f"Principal {principal.subject_id!r} with roles {role_names} is not authorized for market data",
                code="role_unauthorized",
                details={"subject_id": principal.subject_id, "roles": role_names},
            )

        # 3. Data classification clearance check
        if not principal.scope.permits_classification(classification):
            decision = Decision.deny(
                f"Principal clearance {principal.scope.clearance.name} insufficient for {classification.name} data",
                policy_id="data_classification",
            )
            if hasattr(self._auth_engine, "audit_log"):
                self._auth_engine.audit_log.record(build_security_event(access, decision))
            raise MarketDataAuthorizationError(
                f"Principal clearance {principal.scope.clearance.name} insufficient for {classification.name} data",
                code="insufficient_clearance",
                details={"clearance": principal.scope.clearance.value, "required": classification.value},
            )

        # 4. Mandatory immutable audit recording for authorized reads (when requested)
        if record_allow_audit:
            decision = (
                tenant_decision
                if (tenant_decision and "cross_tenant_waiver" in tenant_decision.obligations)
                else Decision.allow("authorized")
            )
            if hasattr(self._auth_engine, "audit_log"):
                self._auth_engine.audit_log.record(build_security_event(access, decision))

        return clean_tenant or None

    def _record_audit(
        self,
        resource_type: str,
        resource_id: str | None,
        *,
        tenant_id: str | None,
        principal: Principal | None,
        classification: DataClassification,
        decision: Decision,
    ) -> None:
        if not hasattr(self._auth_engine, "audit_log"):
            return
        access = AccessRequest(
            principal=principal if principal is not None else ANONYMOUS,
            action=Action.VIEW,
            resource=ResourceDescriptor(
                type=resource_type,
                resource_id=resource_id,
                tenant_id=tenant_id,
                data_classification=classification,
            ),
        )
        self._auth_engine.audit_log.record(build_security_event(access, decision))

    @staticmethod
    def _reject_retracted_time_contract(contract_id: str, time_contract: Any) -> None:
        if time_contract is None:
            return
        retracted_at = getattr(time_contract, "retracted_at", None)
        if retracted_at is not None and str(retracted_at).strip():
            raise MarketDataValidationError(
                "Published foundation record has been retracted",
                details={"contract_id": contract_id, "reason": "record_retracted"},
            )

    def _record_foundation_allow_audit(
        self,
        resource_type: str,
        resource_id: str | None,
        *,
        principal: Principal | None,
        classification: DataClassification = DataClassification.CONFIDENTIAL,
    ) -> None:
        if not self._enforce_auth and principal is None:
            return
        self._record_audit(
            resource_type,
            resource_id,
            tenant_id=None,
            principal=principal,
            classification=classification,
            decision=Decision.allow("authorized"),
        )

    def _handle_tenant_conflict_error(
        self,
        resource_type: str,
        resource_id: str | None,
        err: DataPlatformTenantConflictError,
        *,
        principal: Principal | None = None,
        classification: DataClassification = DataClassification.CONFIDENTIAL,
    ) -> NoReturn:
        if self._enforce_auth or principal is not None:
            decision = Decision.deny(
                "Resource envelope contains conflicting tenant identifiers",
                policy_id="tenant_isolation",
            )
            self._record_audit(
                resource_type,
                resource_id,
                tenant_id=None,
                principal=principal,
                classification=classification,
                decision=decision,
            )
            raise MarketDataAuthorizationError(
                decision.reason,
                code="cross_tenant_access_denied",
                details={
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "policy_id": decision.policy_id,
                },
            ) from err
        raise MarketDataValidationError(str(err), details=err.details) from err

    def _check_envelope_tenant(
        self,
        resource_type: str,
        resource_id: str | None,
        envelope: Any,
        *,
        requested_tenant_id: str | None = None,
        principal: Principal | None = None,
        classification: DataClassification = DataClassification.CONFIDENTIAL,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> tuple[str | None, Decision] | None:
        """Validate envelope tenant ownership and return the pending allow audit tuple."""
        if not self._enforce_auth and principal is None:
            return None

        all_tenants = _extract_envelope_tenants(envelope)
        auth_tenants = _extract_authoritative_envelope_tenants(envelope)
        is_foundation = resource_type in _GLOBAL_FOUNDATION_RESOURCE_TYPES

        if len(all_tenants) > 1:
            decision = Decision.deny(
                "Resource envelope contains conflicting tenant identifiers",
                policy_id="tenant_isolation",
            )
            self._record_audit(
                resource_type,
                resource_id,
                tenant_id=None,
                principal=principal,
                classification=classification,
                decision=decision,
            )
            raise MarketDataAuthorizationError(
                decision.reason,
                code="cross_tenant_access_denied",
                details={
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "policy_id": decision.policy_id,
                },
            )

        if is_foundation:
            clean_envelope_tenant = (
                next(iter(auth_tenants))
                if auth_tenants
                else (next(iter(all_tenants)) if all_tenants else "")
            )
        else:
            clean_envelope_tenant = next(iter(auth_tenants)) if auth_tenants else ""
        clean_requested = str(requested_tenant_id).strip() if requested_tenant_id else ""

        if (
            clean_requested
            and clean_envelope_tenant
            and clean_envelope_tenant != clean_requested
        ):
            decision = Decision.deny(
                "Resource envelope tenant does not match requested tenant scope",
                policy_id="tenant_isolation",
            )
            self._record_audit(
                resource_type,
                resource_id,
                tenant_id=clean_envelope_tenant,
                principal=principal,
                classification=classification,
                decision=decision,
            )
            raise MarketDataAuthorizationError(
                decision.reason,
                code="cross_tenant_access_denied",
                details={
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "policy_id": decision.policy_id,
                },
            )

        # Fail closed: non-foundation product resources must have a verified tenant in their envelope
        if not is_foundation and not clean_envelope_tenant:
            decision = Decision.deny(
                "Resource tenant missing or undefined in target envelope: tenant isolation requires verified resource tenant",
                policy_id="tenant_isolation",
            )
            self._record_audit(
                resource_type,
                resource_id,
                tenant_id=None,
                principal=principal,
                classification=classification,
                decision=decision,
            )
            raise MarketDataAuthorizationError(
                decision.reason,
                code="missing_tenant",
                details={
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "policy_id": decision.policy_id,
                },
            )

        if not (is_foundation and not clean_envelope_tenant):
            tenant_decision = check_tenant_isolation(
                principal=principal,
                resource_tenant_id=clean_envelope_tenant or None,
                resource_type=resource_type,
                resource_id=resource_id,
                waiver=waiver,
                waiver_registry=self._waiver_registry,
            )
            if not tenant_decision.allowed:
                self._record_audit(
                    resource_type,
                    resource_id,
                    tenant_id=clean_envelope_tenant or None,
                    principal=principal,
                    classification=classification,
                    decision=tenant_decision,
                )
                code = (
                    "missing_tenant"
                    if "missing" in tenant_decision.reason.lower()
                    else "cross_tenant_access_denied"
                )
                raise MarketDataAuthorizationError(
                    tenant_decision.reason,
                    code=code,
                    details={
                        "principal_tenant_id": principal.tenant_id if principal else None,
                        "resource_tenant_id": clean_envelope_tenant or None,
                        "resource_id": resource_id,
                        "policy_id": tenant_decision.policy_id,
                    },
                )
            decision = (
                tenant_decision
                if "cross_tenant_waiver" in tenant_decision.obligations
                else Decision.allow("authorized")
            )
            return (clean_envelope_tenant or None, decision)
        return (None, Decision.allow("authorized"))

    def _verify_envelope_and_audit(
        self,
        resource_type: str,
        resource_id: str | None,
        envelope: Any,
        *,
        requested_tenant_id: str | None = None,
        principal: Principal | None = None,
        classification: DataClassification = DataClassification.CONFIDENTIAL,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> None:
        """Derive tenant from the target resource envelope and enforce fail-closed tenant isolation."""
        pending = self._check_envelope_tenant(
            resource_type,
            resource_id,
            envelope,
            requested_tenant_id=requested_tenant_id,
            principal=principal,
            classification=classification,
            waiver=waiver,
        )
        if pending is not None:
            resolved_tenant, decision = pending
            self._record_audit(
                resource_type,
                resource_id,
                tenant_id=resolved_tenant,
                principal=principal,
                classification=classification,
                decision=decision,
            )

    # -----------------------------------------------------------------------
    # Product Reads: Site Market Context (emgi.site-market-context.v1)
    # -----------------------------------------------------------------------

    def get_site_market_context(
        self,
        site_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> SiteMarketContext:
        """Authorized read of a single SiteMarketContext for a site."""
        effective_tenant_id = self._authorize_read(
            "site_market_context",
            site_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_site_market_context_document(
                site_id=site_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=effective_tenant_id,
            )
            pending_audit = self._check_envelope_tenant(
                "site_market_context",
                site_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            normalized_grain = (
                PeriodGrain(period_grain) if isinstance(period_grain, str) else period_grain
            )
            ctx = select_matching_site_market_context(
                doc.contexts,
                site_id=site_id,
                period_grain=normalized_grain,
                period_key=period_key,
            )
            if ctx is None:
                raise DataPlatformDocumentNotFoundError(
                    f"SiteMarketContext not found for site_id={site_id}, period_grain={normalized_grain.value}, period_key={period_key}",
                    details={
                        "site_id": site_id,
                        "period_grain": normalized_grain.value,
                        "period_key": period_key,
                        "tenant_id": effective_tenant_id,
                    },
                )
            if pending_audit is not None:
                resolved_tenant, decision = pending_audit
                self._record_audit(
                    "site_market_context",
                    site_id,
                    tenant_id=resolved_tenant,
                    principal=principal,
                    classification=DataClassification.CONFIDENTIAL,
                    decision=decision,
                )
            return ctx
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Site market context not found for site_id={site_id}: {err}", details=err.details
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "site_market_context", site_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid site market context schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

    def get_site_market_context_document(
        self,
        document_id: str | None = None,
        *,
        site_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> SiteMarketContextDocument:
        """Authorized read of a complete SiteMarketContextDocument."""
        effective_tenant_id = self._authorize_read(
            "site_market_context_document",
            document_id or site_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_site_market_context_document(
                document_id=document_id,
                site_id=site_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=effective_tenant_id,
            )
            self._verify_envelope_and_audit(
                "site_market_context_document",
                document_id or site_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            return doc
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Site market context document not found: {err}", details=err.details
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "site_market_context_document",
                document_id or site_id,
                err,
                principal=principal,
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid site market context document schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

    # -----------------------------------------------------------------------
    # Product Reads: Market Cell Profile (emgi.market-cell-profile.v1)
    # -----------------------------------------------------------------------

    def get_market_cell_profile(
        self,
        cell_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> MarketCellProfile:
        """Authorized read of a single MarketCellProfile for an H3 cell."""
        effective_tenant_id = self._authorize_read(
            "market_cell_profile",
            cell_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_market_cell_profile_document(
                cell_id=cell_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=effective_tenant_id,
            )
            pending_audit = self._check_envelope_tenant(
                "market_cell_profile",
                cell_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            normalized_grain = (
                PeriodGrain(period_grain) if isinstance(period_grain, str) else period_grain
            )
            cell = select_matching_market_cell_profile(
                doc.cells,
                cell_id=cell_id,
                period_grain=normalized_grain,
                period_key=period_key,
            )
            if cell is None:
                raise DataPlatformDocumentNotFoundError(
                    f"MarketCellProfile not found for cell_id={cell_id}, period_grain={normalized_grain.value}, period_key={period_key}",
                    details={
                        "cell_id": cell_id,
                        "period_grain": normalized_grain.value,
                        "period_key": period_key,
                        "tenant_id": effective_tenant_id,
                    },
                )
            if pending_audit is not None:
                resolved_tenant, decision = pending_audit
                self._record_audit(
                    "market_cell_profile",
                    cell_id,
                    tenant_id=resolved_tenant,
                    principal=principal,
                    classification=DataClassification.CONFIDENTIAL,
                    decision=decision,
                )
            return cell
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Market cell profile not found for cell_id={cell_id}: {err}", details=err.details
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "market_cell_profile", cell_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid market cell profile schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

    def get_market_cell_profile_document(
        self,
        document_id: str | None = None,
        *,
        cell_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> MarketCellProfileDocument:
        """Authorized read of a complete MarketCellProfileDocument."""
        effective_tenant_id = self._authorize_read(
            "market_cell_profile_document",
            document_id or cell_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_market_cell_profile_document(
                document_id=document_id,
                cell_id=cell_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=effective_tenant_id,
            )
            self._verify_envelope_and_audit(
                "market_cell_profile_document",
                document_id or cell_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            return doc
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Market cell profile document not found: {err}", details=err.details
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "market_cell_profile_document",
                document_id or cell_id,
                err,
                principal=principal,
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid market cell profile document schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

    # -----------------------------------------------------------------------
    # Product Reads: Catchment Profile (emgi.catchment-profile.v1)
    # -----------------------------------------------------------------------

    def get_catchment_profile(
        self,
        catchment_id: str,
        *,
        period_grain: PeriodGrain | str = PeriodGrain.MONTHLY,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> CatchmentProfile:
        """Authorized read of a single CatchmentProfile."""
        effective_tenant_id = self._authorize_read(
            "catchment_profile",
            catchment_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_catchment_profile_document(
                catchment_id=catchment_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=effective_tenant_id,
            )
            pending_audit = self._check_envelope_tenant(
                "catchment_profile",
                catchment_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            normalized_grain = (
                PeriodGrain(period_grain) if isinstance(period_grain, str) else period_grain
            )
            prof = select_matching_catchment_profile(
                doc.profiles,
                catchment_id=catchment_id,
                period_grain=normalized_grain,
                period_key=period_key,
            )
            if prof is None:
                raise DataPlatformDocumentNotFoundError(
                    f"CatchmentProfile not found for catchment_id={catchment_id}, period_grain={normalized_grain.value}, period_key={period_key}",
                    details={
                        "catchment_id": catchment_id,
                        "period_grain": normalized_grain.value,
                        "period_key": period_key,
                        "tenant_id": effective_tenant_id,
                    },
                )
            if pending_audit is not None:
                resolved_tenant, decision = pending_audit
                self._record_audit(
                    "catchment_profile",
                    catchment_id,
                    tenant_id=resolved_tenant,
                    principal=principal,
                    classification=DataClassification.CONFIDENTIAL,
                    decision=decision,
                )
            return prof
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Catchment profile not found for catchment_id={catchment_id}: {err}",
                details=err.details,
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "catchment_profile", catchment_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid catchment profile schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

    def get_catchment_profile_document(
        self,
        document_id: str | None = None,
        *,
        catchment_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> CatchmentProfileDocument:
        """Authorized read of a complete CatchmentProfileDocument."""
        effective_tenant_id = self._authorize_read(
            "catchment_profile_document",
            document_id or catchment_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_catchment_profile_document(
                document_id=document_id,
                catchment_id=catchment_id,
                period_grain=period_grain,
                period_key=period_key,
                tenant_id=effective_tenant_id,
            )
            self._verify_envelope_and_audit(
                "catchment_profile_document",
                document_id or catchment_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            return doc
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Catchment profile document not found: {err}", details=err.details
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "catchment_profile_document",
                document_id or catchment_id,
                err,
                principal=principal,
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid catchment profile document schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

    # -----------------------------------------------------------------------
    # Product Reads: Property & Listing Observation (emgi.property-observation.v1)
    # -----------------------------------------------------------------------

    def get_property_entity(
        self,
        property_id: str,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> PropertyEntity:
        """Authorized read of a canonical real estate property entity."""
        effective_tenant_id = self._authorize_read(
            "property_entity",
            property_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_property_observation_document(
                property_id=property_id,
                tenant_id=effective_tenant_id,
            )
            pending_audit = self._check_envelope_tenant(
                "property_entity",
                property_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            prop = select_matching_property_entity(doc.properties, property_id=property_id)
            if prop is None:
                raise DataPlatformDocumentNotFoundError(
                    f"PropertyEntity not found for property_id={property_id}",
                    details={"property_id": property_id, "tenant_id": effective_tenant_id},
                )
            if pending_audit is not None:
                resolved_tenant, decision = pending_audit
                self._record_audit(
                    "property_entity",
                    property_id,
                    tenant_id=resolved_tenant,
                    principal=principal,
                    classification=DataClassification.CONFIDENTIAL,
                    decision=decision,
                )
            return prop
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Property entity not found for property_id={property_id}: {err}",
                details=err.details,
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "property_entity", property_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid property entity schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

    def get_listing_observation(
        self,
        listing_id: str,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> PropertyListingObservation:
        """Authorized read of a property listing observation."""
        evidence = self._read_property_listing_evidence(
            "listing_observation",
            listing_id=listing_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
        )
        assert evidence.listing_observation is not None
        return evidence.listing_observation

    def get_property_listing_evidence(
        self,
        *,
        listing_id: str | None = None,
        source_listing_id: str | None = None,
        property_id: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> PropertyListingEvidence:
        """Authorized read of one listing/property with its status across related documents."""
        return self._read_property_listing_evidence(
            "property_observation_document",
            listing_id=listing_id,
            source_listing_id=source_listing_id,
            property_id=property_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
        )

    def _read_property_listing_evidence(
        self,
        resource_type: str,
        *,
        listing_id: str | None = None,
        source_listing_id: str | None = None,
        property_id: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> PropertyListingEvidence:
        """Resolve evidence, authorizing each contributing document before use.

        An allow audit is recorded per contributing document, and only once the
        evidence as a whole has been accepted.
        """
        resource_id = listing_id or source_listing_id or property_id
        effective_tenant_id = self._authorize_read(
            resource_type,
            resource_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        checked: list[
            tuple[PropertyObservationDocument, tuple[str | None, Decision] | None]
        ] = []

        def check_document(doc: PropertyObservationDocument) -> None:
            checked.append(
                (
                    doc,
                    self._check_envelope_tenant(
                        resource_type,
                        resource_id,
                        doc,
                        requested_tenant_id=tenant_id,
                        principal=principal,
                        waiver=waiver,
                    ),
                )
            )

        try:
            evidence = self._client.resolve_property_listing_evidence(
                listing_id=listing_id,
                source_listing_id=source_listing_id,
                property_id=property_id,
                tenant_id=effective_tenant_id,
                document_check=check_document,
            )
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Property listing evidence not found for {resource_id}: {err}",
                details=err.details,
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                resource_type, resource_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid property listing evidence: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err

        for doc in evidence.documents:
            pending_audit = next(pending for seen, pending in checked if seen == doc)
            if pending_audit is not None:
                resolved_tenant, decision = pending_audit
                self._record_audit(
                    resource_type,
                    resource_id,
                    tenant_id=resolved_tenant,
                    principal=principal,
                    classification=DataClassification.CONFIDENTIAL,
                    decision=decision,
                )
        return evidence

    def _settle_document_listings(
        self,
        doc: PropertyObservationDocument,
        *,
        listing_id: str | None,
        property_id: str | None,
        tenant_id: str | None,
        document_check: Callable[[PropertyObservationDocument], None],
    ) -> PropertyObservationDocument:
        """Give each listing in the document its status across related documents.

        A listing the caller asked for by identity is refused when a related
        document withdraws or contradicts it. Any other listing (including all of
        them when reading by ``document_id``) stays readable as history, carrying
        the withdrawn status or a conflict marker that intake refuses.
        """
        settled: list[PropertyListingObservation] = []
        for obs in doc.listing_observations:
            requested = (
                (property_id is not None or listing_id is not None)
                and (property_id is None or obs.property_id == property_id)
                and (listing_id is None or listing_id in (obs.listing_obs_id, obs.source_listing_id))
            )
            try:
                own_status = resolve_effective_listing_status(
                    obs,
                    select_matching_status_history(
                        doc.status_histories, listing_obs=obs, target_prop_id=obs.property_id
                    ),
                )
                resolved = self._client.resolve_property_listing_evidence(
                    listing_id=obs.listing_obs_id,
                    source_listing_id=obs.source_listing_id,
                    property_id=obs.property_id,
                    tenant_id=tenant_id,
                    document_check=document_check,
                ).listing_observation
            except DataPlatformTenantConflictError:
                raise
            except DataPlatformValidationError as err:
                if requested:
                    raise
                conflicts = list(
                    err.details.get("integrity_violations") or ["document:related_document_invalid"]
                )
                settled.append(
                    replace(
                        obs, metadata={**obs.metadata, LISTING_EVIDENCE_CONFLICTS_KEY: conflicts}
                    )
                )
                continue
            assert resolved is not None
            if (
                requested
                and own_status not in WITHDRAWN_LISTING_STATUSES
                and resolved.listing_status in WITHDRAWN_LISTING_STATUSES
            ):
                raise DataPlatformValidationError(
                    "Listing observation is withdrawn by a related document",
                    details={
                        "contract_id": "emgi.property-observation.v1",
                        "listing_obs_id": obs.listing_obs_id,
                        "integrity_violations": ["listing_status:withdrawn_in_related_document"],
                    },
                )
            settled.append(resolved)
        return replace(doc, listing_observations=settled)

    def get_property_observation_document(
        self,
        document_id: str | None = None,
        *,
        property_id: str | None = None,
        listing_id: str | None = None,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> PropertyObservationDocument:
        """Authorized read of a complete PropertyObservationDocument.

        Listing observations carry their status across related documents, so a
        withdrawn listing is never handed out as active.
        """
        effective_tenant_id = self._authorize_read(
            "property_observation_document",
            document_id or property_id or listing_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            doc = self._client.get_property_observation_document(
                document_id=document_id,
                property_id=property_id,
                listing_id=listing_id,
                tenant_id=effective_tenant_id,
            )
            pending_audit = self._check_envelope_tenant(
                "property_observation_document",
                document_id or property_id or listing_id,
                doc,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            doc = self._settle_document_listings(
                doc,
                listing_id=listing_id,
                property_id=property_id,
                tenant_id=effective_tenant_id,
                document_check=lambda related: self._check_envelope_tenant(
                    "property_observation_document",
                    document_id or property_id or listing_id,
                    related,
                    requested_tenant_id=tenant_id,
                    principal=principal,
                    waiver=waiver,
                ),
            )
            if pending_audit is not None:
                resolved_tenant, decision = pending_audit
                self._record_audit(
                    "property_observation_document",
                    document_id or property_id or listing_id,
                    tenant_id=resolved_tenant,
                    principal=principal,
                    classification=DataClassification.CONFIDENTIAL,
                    decision=decision,
                )
            return doc
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Property observation document not found: {err}", details=err.details
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "property_observation_document",
                document_id or property_id or listing_id,
                err,
                principal=principal,
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid property observation document schema: {err}", details=err.details
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}", details=err.details
            ) from err


    # -----------------------------------------------------------------------
    # Foundation Reads: Platform Configuration & Store Performance
    # -----------------------------------------------------------------------

    def get_platform_foundation_config(
        self,
        *,
        principal: Principal | None = None,
    ) -> EMGIPlatformFoundationConfig:
        """Authorized read of EMGI Platform Foundation Configuration."""
        self._authorize_read(
            "platform_foundation_config",
            "foundation",
            principal=principal,
            record_allow_audit=False,
        )
        try:
            config = self._client.get_platform_foundation_config()
            self._record_foundation_allow_audit(
                "platform_foundation_config", "foundation", principal=principal
            )
            return config
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(f"Platform foundation config not found: {err}", details=err.details) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "platform_foundation_config", "foundation", err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(f"Invalid platform foundation config schema: {err}", details=err.details) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(f"Data platform client error: {err}", details=err.details) from err

    def get_store_reference(
        self,
        store_id: str,
        *,
        principal: Principal | None = None,
    ) -> StoreReference:
        """Authorized read of StoreReference."""
        self._authorize_read(
            "store_reference",
            store_id,
            principal=principal,
            record_allow_audit=False,
        )
        try:
            store_ref = self._client.get_store_reference(store_id)
            self._reject_retracted_time_contract("oday.store-reference.v1", store_ref.time_contract)
            self._record_foundation_allow_audit(
                "store_reference", store_id, principal=principal
            )
            return store_ref
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(f"Store reference not found for store_id={store_id}: {err}", details=err.details) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "store_reference", store_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(f"Invalid store reference schema: {err}", details=err.details) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(f"Data platform client error: {err}", details=err.details) from err

    def get_store_day_coverage(
        self,
        store_id: str,
        date_key: str,
        *,
        tenant_id: str | None = None,
        principal: Principal | None = None,
        waiver: TenantAccessWaiver | str | None = None,
    ) -> StoreDayCoverage:
        """Authorized read of StoreDayCoverage."""
        resource_id = f"{store_id}:{date_key}"
        self._authorize_read(
            "store_coverage",
            resource_id,
            tenant_id=tenant_id,
            principal=principal,
            waiver=waiver,
            record_allow_audit=False,
        )
        try:
            cov = self._client.get_store_day_coverage(store_id, date_key)
            self._verify_envelope_and_audit(
                "store_coverage",
                resource_id,
                cov,
                requested_tenant_id=tenant_id,
                principal=principal,
                waiver=waiver,
            )
            return cov
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(f"Store coverage not found for store_id={store_id}, date={date_key}: {err}", details=err.details) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "store_coverage", resource_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(f"Invalid store coverage schema: {err}", details=err.details) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(f"Data platform client error: {err}", details=err.details) from err

    def get_store_daily_performance(
        self,
        store_id: str,
        date_key: str,
        *,
        principal: Principal | None = None,
    ) -> StoreDailyPerformance:
        """Authorized read of StoreDailyPerformance."""
        resource_id = f"{store_id}:{date_key}"
        self._authorize_read(
            "store_performance",
            resource_id,
            principal=principal,
            record_allow_audit=False,
        )
        try:
            perf = self._client.get_store_daily_performance(store_id, date_key)
            self._reject_retracted_time_contract("oday.store-daily-performance.v1", perf.time_contract)
            self._record_foundation_allow_audit(
                "store_performance", resource_id, principal=principal
            )
            return perf
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(f"Store daily performance not found for store_id={store_id}, date={date_key}: {err}", details=err.details) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "store_performance", resource_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(f"Invalid store daily performance schema: {err}", details=err.details) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(f"Data platform client error: {err}", details=err.details) from err

    def get_operational_start_observation(
        self,
        store_id: str,
        *,
        principal: Principal | None = None,
    ) -> OperationalStartObservation:
        """Authorized read of OperationalStartObservation."""
        self._authorize_read(
            "operational_start",
            store_id,
            principal=principal,
            record_allow_audit=False,
        )
        try:
            op_start = self._client.get_operational_start_observation(store_id)
            self._reject_retracted_time_contract(
                "oday.operational-start-observation.v1", op_start.time_contract
            )
            self._record_foundation_allow_audit(
                "operational_start", store_id, principal=principal
            )
            return op_start
        except DataPlatformDocumentNotFoundError as err:
            raise MarketDataNotFoundError(
                f"Operational start observation not found for store_id={store_id}: {err}",
                details=err.details,
            ) from err
        except DataPlatformTenantConflictError as err:
            self._handle_tenant_conflict_error(
                "operational_start", store_id, err, principal=principal
            )
        except DataPlatformValidationError as err:
            raise MarketDataValidationError(
                f"Invalid operational start observation schema: {err}",
                details=err.details,
            ) from err
        except DataPlatformClientError as err:
            raise MarketDataFacadeError(
                f"Data platform client error: {err}",
                details=err.details,
            ) from err

    # -----------------------------------------------------------------------
    # System Diagnostics & Health
    # -----------------------------------------------------------------------

    def get_diagnostics(self) -> dict[str, Any]:
        """Return comprehensive diagnostics on the facade and underlying contract clients."""
        return {
            "facade_contract": self.contract,
            "facade_version": self.version,
            "enforce_auth": self._enforce_auth,
            "client_diagnostics": self._client.get_diagnostics(),
        }

    # -----------------------------------------------------------------------
    # Reversible Data-Platform Snapshot Read Path (ODP-XR-CUTOVER-PREP-002)
    # -----------------------------------------------------------------------

    def get_platform_snapshot(
        self,
        *,
        correlation_id: str = "",
        freshness_sla_seconds: int = DEFAULT_SNAPSHOT_FRESHNESS_SLA_SECONDS,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Describe the published platform snapshot this consumer reads.

        This is the read path the cutover moves ``/external-data/freshness``
        onto: instead of the provenance of a run odayplus performed itself, it
        reports the provenance of the release odayplus consumes. Each verified
        release arm becomes one freshness row in the same wire shape the legacy
        route already serves, so a dual run compares like with like and the
        cutover is a change of source rather than a change of contract.

        Like :meth:`check_health` and :meth:`get_diagnostics` this reads release
        identity only -- no tenant-scoped or subject data -- so it takes no
        principal. Callers that expose it over HTTP gate it with their own
        product authorization, which is what the API route does.

        No credentials, no fetch, no writes; ``writes`` is reported as ``0`` so
        the read-only claim is asserted in the payload a verifier reads back,
        not only in this docstring.
        """
        state = cutover_state(env)
        try:
            integrity = self._client.verify_integrity()
            status = "healthy"
            error: str | None = None
        except DataPlatformIntegrityError as err:
            integrity = {}
            status = "degraded"
            error = str(err)

        snapshot: dict[str, Any] = {
            "contract": self.contract,
            "version": self.version,
            "source": "data_platform",
            "status": status,
            "mode": state["mode"],
            "kill_switch_active": state["kill_switch_active"],
            "release": integrity,
            "freshness": _platform_freshness_rows(
                integrity,
                correlation_id=correlation_id,
                freshness_sla_seconds=freshness_sla_seconds,
            ),
            "writes": 0,
        }
        if error is not None:
            snapshot["error"] = error
        return snapshot

    def check_health(self) -> dict[str, Any]:
        """Check release integrity and return facade health status."""
        try:
            integrity = self._client.verify_integrity()
            return {
                "status": "healthy",
                "contract": self.contract,
                "version": self.version,
                "integrity": integrity,
            }
        except DataPlatformIntegrityError as err:
            return {
                "status": "degraded",
                "contract": self.contract,
                "version": self.version,
                "error": str(err),
            }


def _platform_freshness_rows(
    integrity: Mapping[str, Any],
    *,
    correlation_id: str,
    freshness_sla_seconds: int,
) -> list[dict[str, Any]]:
    """Map a verified release report onto legacy-shaped freshness rows.

    A row is emitted only for an arm that reported a release id. An arm the
    client could not verify has no snapshot to describe, and inventing a row
    for it would report the cutover as healthier than it is.

    ``provider_observed_at`` / ``ingested_at`` stay ``None`` on purpose: those
    are timestamps of a fetch odayplus performed, and after the cutover it
    performs none. The release id is the provenance the consumer actually holds.
    """
    rows: list[dict[str, Any]] = []
    for arm in PLATFORM_SNAPSHOT_ARMS:
        report = integrity.get(arm) or {}
        release_id = str(report.get("release_id") or "").strip()
        if not release_id:
            continue
        compatible = bool(report.get("compatible"))
        rows.append(
            {
                "provider_id": f"data_platform.{arm}",
                "source_snapshot_id": release_id,
                "data_status": "FRESH" if compatible else "STALE",
                "provider_observed_at": None,
                "ingested_at": None,
                "freshness_sla_seconds": freshness_sla_seconds,
                "correlation_id": correlation_id,
                "quality_flags": [] if compatible else ["release_incompatible"],
            }
        )
    return rows


class _RollbackProbeClient:
    """Read-only platform client double used by the subprocess rollback contract.

    The production facade receives a generated ``DataPlatformClient``. The probe
    intentionally supplies a tiny client double so it can run without
    credentials or network access while still exercising the same
    ``MarketDataFacade`` authorization and document read dispatch path.

    The document envelope carries its own tenant instead of echoing a query
    tenant. This keeps the probe-shaped input aligned with the production
    resource-derived tenant boundary, even though the probe deliberately runs
    with authorization disabled.
    """

    def get_site_market_context_document(
        self,
        document_id: str | None = None,
        *,
        site_id: str | None = None,
        period_grain: PeriodGrain | str | None = None,
        period_key: str | None = None,
        tenant_id: str | None = None,
    ) -> SiteMarketContextDocument:
        """Return a deterministic document-shaped read without network access.

        ``MarketDataFacade.get_site_market_context`` now consumes the generated
        client's document API before selecting a context. These tiny objects
        provide only the attributes that route needs, including a
        resource-owned tenant envelope; ``tenant_id`` is intentionally ignored
        so a caller cannot make the probe resource belong to its own tenant.
        """
        del tenant_id
        resolved_site_id = site_id or ROLLBACK_PROBE_SITE_ID
        resolved_grain = (
            PeriodGrain(period_grain) if isinstance(period_grain, str) else period_grain
        ) or PeriodGrain.MONTHLY
        resolved_period_key = period_key or "2026-08"
        support = SourceSupportSummary(observation_count=0, sample_count=0)
        context = SiteMarketContext(
            catchment=SiteCatchment(
                catchment_id="rollback-probe-catchment",
                cutoff_seconds=0,
                geom={},
                graph_version="rollback-probe",
                routing_engine="rollback-probe",
                status=DomainStatus.unavailable,
                travel_mode=TravelMode.pedestrian,
            ),
            competitor=SiteCompetitor(status=DomainStatus.unavailable),
            context_id="rollback-probe-context",
            coverage=SiteCoverage(
                domain_coverage={},
                overall_readiness=ReadinessLevel.unknown,
            ),
            demand=SiteDemand(status=DomainStatus.unavailable),
            event=SiteEvent(status=DomainStatus.unavailable),
            identity=SiteIdentity(
                h3_resolution=0,
                latitude=0.0,
                longitude=0.0,
                primary_h3_index="rollback-probe",
                site_id=resolved_site_id,
            ),
            listing=SiteListing(status=DomainStatus.unavailable),
            mobility=SiteMobility(status=DomainStatus.unavailable),
            period_grain=resolved_grain,
            period_key=resolved_period_key,
            poi=SitePOI(status=DomainStatus.unavailable),
            rent=SiteRent(status=DomainStatus.unavailable),
            source_support=support,
            traffic=SiteTraffic(status=DomainStatus.unavailable),
            metadata={"probe_value": 42},
        )
        return SiteMarketContextDocument(
            contexts=[context],
            document_id=document_id or "rollback-probe-document",
            generated_at="2026-08-01T00:00:00Z",
            period_grain=resolved_grain,
            period_key=resolved_period_key,
            source_support=support,
            metadata={"probe": True},
            tenant_id=ROLLBACK_PROBE_TENANT_ID,
        )

    def verify_integrity(self) -> dict[str, Any]:
        return {
            "status": "healthy",
            "foundation": {
                "compatible": True,
                "release_id": "rollback-probe-foundation",
                "semantic_version": "0.0.0",
                "contracts_checked": 0,
            },
            "product": {
                "compatible": True,
                "release_id": "rollback-probe-product",
                "semantic_version": "0.0.0",
                "contracts_checked": 0,
            },
        }


def rollback_probe(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Exercise platform-primary, dual-run and legacy-fallback read-only routing.

    This test-only hook is consumed by the producer cutover verifier in a
    subprocess. It does not instantiate provider code, access credentials,
    perform network I/O, or write snapshots. The legacy payload is stable so the
    verifier can detect corruption across repeated rollback reads.

    ``LEGACY_ONLY`` (and its ``LEGACY_FALLBACK`` alias) is the default, so an
    unconfigured deployment probes as rolled back rather than as cut over.
    """
    mode = resolve_cutover_mode(env)
    legacy_payload = {
        "contract": FACADE_CONTRACT,
        "site_id": ROLLBACK_PROBE_SITE_ID,
        "source": "legacy",
        "value": 42,
    }

    if mode == CUTOVER_MODE_LEGACY_ONLY:
        return {
            "mode": mode,
            "source": "legacy",
            "payload": legacy_payload,
            "writes": 0,
        }

    facade = MarketDataFacade(client=_RollbackProbeClient(), enforce_auth=False)
    platform_context = facade.get_site_market_context(ROLLBACK_PROBE_SITE_ID)
    platform_payload = {
        "contract": "emgi.site-market-context.v1",
        "site_id": platform_context.identity.site_id,
        "value": platform_context.metadata["probe_value"],
        "source": "platform",
    }
    if mode == CUTOVER_MODE_PLATFORM_PRIMARY:
        return {
            "mode": mode,
            "source": "platform",
            "payload": platform_payload,
            "writes": 0,
        }

    # DUAL_RUN: both arms are read and returned side by side. The verifier
    # compares them; neither one is authoritative yet, which is the whole point
    # of running the cutover in this mode before selecting PLATFORM_PRIMARY.
    return {
        "mode": mode,
        "source": "legacy",
        "payload": legacy_payload,
        "platform_payload": platform_payload,
        "snapshot": facade.get_platform_snapshot(env=env),
        "writes": 0,
    }


__all__ = [
    "ALLOWED_MARKET_DATA_ROLES",
    "CUTOVER_MODES",
    "CUTOVER_MODE_DUAL_RUN",
    "CUTOVER_MODE_LEGACY_ONLY",
    "CUTOVER_MODE_PLATFORM_PRIMARY",
    "DEFAULT_CUTOVER_MODE",
    "DEFAULT_SNAPSHOT_FRESHNESS_SLA_SECONDS",
    "FACADE_CONTRACT",
    "FACADE_MODE_ENV",
    "FACADE_VERSION",
    "KILL_SWITCH_ENV",
    "MarketDataAuthorizationError",
    "MarketDataFacade",
    "MarketDataFacadeError",
    "MarketDataNotFoundError",
    "MarketDataValidationError",
    "PLATFORM_SNAPSHOT_ARMS",
    "ROLLBACK_PROBE_SITE_ID",
    "cutover_state",
    "kill_switch_active",
    "legacy_external_fetch_enabled",
    "platform_read_enabled",
    "resolve_cutover_mode",
    "rollback_probe",
]
