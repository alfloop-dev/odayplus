"""Authoritative read-model composition for the Operator Console.

Every section is read from an injected repository.  A successful empty read is
different from a repository that is absent, unsafe to query across tenants, or
temporarily failing; the response preserves that distinction instead of
turning unavailable sections into plausible-looking zeroes.
"""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Protocol

from modules.forecastops.domain.forecasting import (
    alert_is_unknown_observation,
    is_actionable_alert_level,
)
from modules.opsboard.application.today_metrics import build_today_metrics

# Exception-derived public messages share stable wording. Static dependency
# explanations and internal exception causes remain available for triage.
OPERATOR_DATA_UNAVAILABLE_MESSAGE = (
    "Operator data is temporarily unavailable. Please try again later."
)


class OperatorLiveRepositoryError(RuntimeError):
    """Raised when one of the authoritative repositories cannot be read."""


class OperatorTenantScopeRequiredError(OperatorLiveRepositoryError):
    """Raised when a live Operator read has no authorized tenant."""


@dataclass(frozen=True)
class OperatorReadScope:
    """Verified tenant and optional object scopes applied at repository reads."""

    tenant_id: str
    brand_ids: tuple[str, ...] = ()
    region_ids: tuple[str, ...] = ()
    store_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class OperatorRepositoryProbe:
    """Result of probing every repository used by the operator projection."""

    ready: bool
    checked_at: str
    repository: str
    persistence_mode: str
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "checkedAt": self.checked_at,
            "repository": self.repository,
            "persistenceMode": self.persistence_mode,
            "errors": [OPERATOR_DATA_UNAVAILABLE_MESSAGE for _ in self.errors],
        }


@dataclass(frozen=True)
class OperatorSectionAvailability:
    """Availability and provenance for one Operator projection section."""

    state: str
    source: str
    record_count: int | None
    reason_code: str | None = None
    message: str | None = None

    @property
    def available(self) -> bool:
        return self.state in {"available", "degraded"}

    @property
    def complete(self) -> bool:
        return self.state == "available"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": self.state,
            "available": self.available,
            "complete": self.complete,
            "source": self.source,
            "recordCount": self.record_count,
        }
        if self.reason_code is not None:
            payload["reasonCode"] = self.reason_code
        if self.message is not None:
            payload["message"] = self.message
        return payload


class OperatorLiveRepositoryProtocol(Protocol):
    """Injectable contract consumed by :class:`OperatorStateService`."""

    @property
    def data_origin(self) -> dict[str, Any]: ...

    def probe(self) -> OperatorRepositoryProbe: ...

    def load_state(
        self,
        *,
        tenant_id: str,
        brand_ids: tuple[str, ...] = (),
        region_ids: tuple[str, ...] = (),
        store_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]: ...


def _enum_value(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _record_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return deepcopy(value)
    if hasattr(value, "to_dict"):
        result = value.to_dict()
        return deepcopy(result) if isinstance(result, dict) else {}
    if is_dataclass(value):
        return asdict(value)
    return {
        key: deepcopy(item)
        for key, item in vars(value).items()
        if not key.startswith("_")
    }


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


def _status(value: Any) -> str:
    return str(_enum_value(value) or "").strip()


def _roles(*role_ids: str) -> list[str]:
    return list(role_ids)


def _is_surfaced_forecast_alert(alert: Any) -> bool:
    """Whether a ForecastOps alert row belongs in the active operator views.

    Only actionable, measurable alerts may reach the work queue, risk snapshot
    or notifications. GREEN and UNKNOWN rows are retained scoring outcomes,
    not work; closed alerts are done.
    """

    if _status(_value(alert, "status")).lower() == "closed":
        return False
    return (
        is_actionable_alert_level(_status(_value(alert, "alert_level")))
        and not alert_is_unknown_observation(alert)[0]
    )


def _forecast_alert_issue_id(
    alert: Any, store_ops_issues: list[dict[str, Any]] | None,
) -> str | None:
    """The one Store Ops issue materialized from this ForecastOps alert.

    Use only issues already read through the same request's tenant/store
    projection. The sourceRef join is the materializer's real identity
    relation, never a guessed string prefix or the first visible issue.
    """

    alert_id = str(_value(alert, "alert_id"))
    matches = [
        issue for issue in (store_ops_issues or [])
        if isinstance(issue, dict)
        and isinstance(issue.get("id"), str) and issue["id"].strip()
        and issue.get("storeId") == str(_value(alert, "store_id"))
        and isinstance(issue.get("sourceRef"), dict)
        and issue["sourceRef"].get("kind") == "forecastops.alert"
        and issue["sourceRef"].get("id") == alert_id
    ]
    return matches[0]["id"] if len(matches) == 1 else None


_FORECAST_LEVEL_LABELS = {"red": "紅燈", "orange": "橙燈", "yellow": "黃燈"}


def _forecast_alert_signal(alert: Any, level: str) -> str:
    """Readable risk-rail signal built only from the alert's own fields."""

    parts = [f"ForecastOps {_FORECAST_LEVEL_LABELS.get(level, level or 'alert')}"]
    evidence = _value(alert, "evidence_json") or {}
    gap = evidence.get("sitescore_gap_ratio") if isinstance(evidence, dict) else None
    if isinstance(gap, (int, float)) and not isinstance(gap, bool) and math.isfinite(gap):
        parts.append(f"營收較 SiteScore 基準 {gap:+.0%}")
    else:
        reason = str(_value(alert, "alert_reason_code") or "").strip()
        if reason:
            parts.append(reason)
    return "・".join(parts)


_INTERVENTION_TERMINAL = {
    "INELIGIBLE",
    "REJECTED",
    "CLOSED",
    "STOPPED",
    "ROLLED_BACK",
}
_INTERVENTION_APPROVAL = {"PENDING_APPROVAL"}
_DECISION_PENDING = {"DRAFT", "SYSTEM_RECOMMENDED", "PENDING_REVIEW"}
_LISTING_REVIEW = {"manual_review", "stale"}
_INGESTION_PROBLEM = {"failed", "partial", "quarantined", "degraded"}


class OperatorLiveRepository:
    """Compose the operator read model from a persistence bundle.

    The bundle may be backed by PostgreSQL in production or a durable test
    adapter in integration tests.  The repository deliberately depends on the
    bundle's public repository methods rather than on SQL or storage details.
    """

    def __init__(self, persistence: Any) -> None:
        self._persistence = persistence
        self._mode = str(getattr(persistence, "mode", "unknown")).strip().lower()

    @property
    def data_origin(self) -> dict[str, Any]:
        return {
            "kind": "authoritative",
            "sourceId": "operator-live-repository",
            "repository": type(self).__name__,
            "persistenceMode": self._mode,
            "completeness": "request-scoped",
        }

    def load_heat_zones(self, *, tenant_id: str) -> dict[str, Any]:
        """Read one native tenant source without loading unrelated workspaces."""
        scope = self._require_scope(tenant_id=tenant_id, brand_ids=(), region_ids=(), store_ids=())
        repository, _error = self._tenant_scoped_repository("heatzone_store", scope)
        if repository is None:
            rows, available = [], False
        else:
            rows, section = self._read_list("heat_zones", repository, "list_scores")
            available = section.complete
        return {"tenantId": scope.tenant_id, "persistenceMode": self._mode,
                "source": "heatzone_store.list_scores", "state": "available" if available else "unavailable",
                "rows": [_record_dict(row) for row in rows] if available else []}

    @staticmethod
    def _require_scope(
        *,
        tenant_id: str,
        brand_ids: tuple[str, ...],
        region_ids: tuple[str, ...],
        store_ids: tuple[str, ...],
    ) -> OperatorReadScope:
        normalized_tenant = str(tenant_id or "").strip()
        if not normalized_tenant:
            raise OperatorTenantScopeRequiredError(
                "authorized tenant_id is required for Operator live reads"
            )
        return OperatorReadScope(
            tenant_id=normalized_tenant,
            brand_ids=tuple(sorted({value for value in brand_ids if value})),
            region_ids=tuple(sorted({value for value in region_ids if value})),
            store_ids=tuple(sorted({value for value in store_ids if value})),
        )

    @staticmethod
    def _call(
        name: str,
        repository: Any,
        method_name: str,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        method = getattr(repository, method_name, None)
        if not callable(method):
            raise OperatorLiveRepositoryError(
                f"{name}: missing tenant-scoped {method_name}()"
            )
        try:
            return method(*args, **kwargs)
        except Exception as exc:
            raise OperatorLiveRepositoryError(
                f"{name}: {type(exc).__name__}: {exc}"
            ) from exc

    @staticmethod
    def _available(
        source: str,
        records: Any,
    ) -> OperatorSectionAvailability:
        count = records if isinstance(records, int) else len(records)
        return OperatorSectionAvailability(
            state="available",
            source=source,
            record_count=int(count),
        )

    @staticmethod
    def _unavailable(
        source: str,
        *,
        reason_code: str,
        message: str,
    ) -> OperatorSectionAvailability:
        return OperatorSectionAvailability(
            state="unavailable",
            source=source,
            record_count=None,
            reason_code=reason_code,
            message=message,
        )

    @staticmethod
    def _degraded(
        source: str,
        records: Any,
        *,
        reason_code: str,
        message: str,
    ) -> OperatorSectionAvailability:
        count = records if isinstance(records, int) else len(records)
        return OperatorSectionAvailability(
            state="degraded",
            source=source,
            record_count=int(count),
            reason_code=reason_code,
            message=message,
        )

    def _read_list(
        self,
        section: str,
        repository: Any,
        method_name: str,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> tuple[list[Any], OperatorSectionAvailability]:
        source = f"{type(repository).__name__}.{method_name}"
        try:
            records = list(
                self._call(
                    section,
                    repository,
                    method_name,
                    *args,
                    **kwargs,
                )
            )
        except OperatorLiveRepositoryError:
            return [], self._unavailable(
                source,
                reason_code=f"OPERATOR_{section.upper()}_UNAVAILABLE",
                message=OPERATOR_DATA_UNAVAILABLE_MESSAGE,
            )
        return records, self._available(source, records)

    def _tenant_scoped_repository(
        self,
        attribute: str,
        scope: OperatorReadScope,
    ) -> tuple[Any | None, str | None]:
        """Resolve a repository without ever enumerating an unscoped document set."""

        if not scope.tenant_id or not scope.tenant_id.strip():
            return None, "tenant_id is required to resolve a tenant-scoped repository"

        tenant_id = scope.tenant_id.strip()

        provider = getattr(
            self._persistence,
            f"{attribute}_for_tenant",
            None,
        )
        if callable(provider):
            try:
                repo = provider(tenant_id)
                if repo is not None:
                    return repo, None
            except Exception:
                return None, OPERATOR_DATA_UNAVAILABLE_MESSAGE

        repository = getattr(self._persistence, attribute, None)
        if repository is not None:
            repo_tenant_id = str(getattr(repository, "tenant_id", "") or "").strip()
            if repo_tenant_id == tenant_id:
                return repository, None

            store = getattr(repository, "_store", None)
            if store is not None:
                base_store = getattr(store, "_store", store)
                if (
                    hasattr(base_store, "get")
                    and hasattr(base_store, "put")
                    and hasattr(base_store, "list_all")
                ):
                    from shared.infrastructure.persistence.operator_domains import (
                        TenantScopedDocumentStore,
                    )

                    try:
                        scoped_store = TenantScopedDocumentStore(base_store, tenant_id)
                        scoped_repo = type(repository)(scoped_store)
                        return scoped_repo, None
                    except Exception:
                        return None, OPERATOR_DATA_UNAVAILABLE_MESSAGE

        return None, f"tenant-aware repository for {attribute} is not configured"

    def _read_sources(self, scope: OperatorReadScope) -> dict[str, Any]:
        sections: dict[str, OperatorSectionAvailability] = {}
        stores, sections["stores"] = self._read_list(
            "stores",
            self._persistence.store_repository,
            "list_stores",
            tenant_id=scope.tenant_id,
            brand_ids=scope.brand_ids,
            region_codes=scope.region_ids,
            store_ids=scope.store_ids,
        )
        visible_store_ids = tuple(
            sorted(str(_value(store, "store_id")) for store in stores)
        )
        transaction_net = 0.0
        if not sections["stores"].available:
            sections["transactions"] = self._unavailable(
                "transaction_repository.summarize_transactions",
                reason_code="OPERATOR_STORES_DEPENDENCY_UNAVAILABLE",
                message="transactions require an available tenant-scoped store set",
            )
        elif not visible_store_ids:
            # No transactions can belong to an empty authorized store set.
            sections["transactions"] = self._available(sections["stores"].source, 0)
        else:
            tx_repo = self._persistence.transaction_repository
            tx_source = f"{type(tx_repo).__name__}.summarize_transactions"
            try:
                tx_count, tx_net = self._call(
                    "transactions",
                    tx_repo,
                    "summarize_transactions",
                    tenant_id=scope.tenant_id,
                    store_ids=visible_store_ids,
                )
                transaction_count = int(tx_count)
                transaction_net = float(tx_net)
            except (OperatorLiveRepositoryError, TypeError, ValueError):
                transaction_net = 0.0
                sections["transactions"] = self._unavailable(
                    tx_source,
                    reason_code="OPERATOR_TRANSACTIONS_UNAVAILABLE",
                    message=OPERATOR_DATA_UNAVAILABLE_MESSAGE,
                )
            else:
                sections["transactions"] = self._available(tx_source, transaction_count)

        interventions: list[Any] = []
        alerts: list[Any] = []
        intervention_errors: list[str] = []
        alert_errors: list[str] = []
        if sections["stores"].available:
            for store_id in visible_store_ids:
                try:
                    interventions.extend(
                        self._call(
                            "interventions",
                            self._persistence.intervention_repository,
                            "list_by_store",
                            store_id,
                        )
                    )
                except OperatorLiveRepositoryError as exc:
                    intervention_errors.append(str(exc))
                try:
                    alerts.extend(
                        self._call(
                            "forecast_alerts",
                            self._persistence.forecastops_repository,
                            "list_alerts_by_store",
                            scope.tenant_id,
                            store_id,
                        )
                    )
                except OperatorLiveRepositoryError as exc:
                    alert_errors.append(str(exc))
            sections["interventions"] = (
                self._degraded(
                    "intervention_repository.list_by_store",
                    interventions,
                    reason_code="OPERATOR_INTERVENTIONS_PARTIAL",
                    message=OPERATOR_DATA_UNAVAILABLE_MESSAGE,
                )
                if intervention_errors
                else self._available(
                    "intervention_repository.list_by_store",
                    interventions,
                )
            )
            sections["forecastAlerts"] = (
                self._degraded(
                    "forecastops_repository.list_alerts_by_store",
                    alerts,
                    reason_code="OPERATOR_FORECAST_ALERTS_PARTIAL",
                    message=OPERATOR_DATA_UNAVAILABLE_MESSAGE,
                )
                if alert_errors
                else self._available(
                    "forecastops_repository.list_alerts_by_store",
                    alerts,
                )
            )
        else:
            sections["interventions"] = self._unavailable(
                "intervention_repository.list_by_store",
                reason_code="OPERATOR_STORES_DEPENDENCY_UNAVAILABLE",
                message="interventions require an available tenant-scoped store set",
            )
            sections["forecastAlerts"] = self._unavailable(
                "forecastops_repository.list_alerts_by_store",
                reason_code="OPERATOR_STORES_DEPENDENCY_UNAVAILABLE",
                message="forecast alerts require an available tenant-scoped store set",
            )

        listing_repository, listing_error = self._tenant_scoped_repository(
            "listing_repository",
            scope,
        )
        if listing_repository is None:
            listings = []
            candidates = []
            message = listing_error or "tenant-aware listing repository is unavailable"
            sections["listings"] = self._unavailable(
                "listing_repository.list_listings",
                reason_code="OPERATOR_TENANT_LISTINGS_UNAVAILABLE",
                message=message,
            )
            sections["candidates"] = self._unavailable(
                "listing_repository.list_candidates",
                reason_code="OPERATOR_TENANT_CANDIDATES_UNAVAILABLE",
                message=message,
            )
        else:
            listings, sections["listings"] = self._read_list(
                "listings",
                listing_repository,
                "list_listings",
            )
            candidates, sections["candidates"] = self._read_list(
                "candidates",
                listing_repository,
                "list_candidates",
            )

        decision_repository, decision_error = self._tenant_scoped_repository(
            "sitescore_decision_store",
            scope,
        )
        if decision_repository is None:
            decisions = []
            sections["siteScoreDecisions"] = self._unavailable(
                "sitescore_decision_store.list_decisions",
                reason_code="OPERATOR_TENANT_SITESCORE_DECISIONS_UNAVAILABLE",
                message=decision_error
                or "tenant-aware SiteScore decision repository is unavailable",
            )
        else:
            decisions, sections["siteScoreDecisions"] = self._read_list(
                "sitescore_decisions",
                decision_repository,
                "list_decisions",
            )

        ingestion_repository, ingestion_error = self._tenant_scoped_repository(
            "ingestion_run_store",
            scope,
        )
        if ingestion_repository is None:
            ingestion_runs = []
            sections["ingestionRuns"] = self._unavailable(
                "ingestion_run_store.list_runs",
                reason_code="OPERATOR_TENANT_INGESTION_RUNS_UNAVAILABLE",
                message=ingestion_error
                or "tenant-aware ingestion run store is unavailable",
            )
        else:
            ingestion_runs, sections["ingestionRuns"] = self._read_list(
                "ingestion_runs",
                ingestion_repository,
                "list_runs",
            )

        heatzone_repository, heatzone_error = self._tenant_scoped_repository(
            "heatzone_store",
            scope,
        )
        if heatzone_repository is None:
            heatzones = []
            sections["heatZones"] = self._unavailable(
                "heatzone_store.list_scores",
                reason_code="OPERATOR_TENANT_HEATZONES_UNAVAILABLE",
                message=heatzone_error
                or "tenant-aware HeatZone store is unavailable",
            )
        else:
            heatzones, sections["heatZones"] = self._read_list(
                "heat_zones",
                heatzone_repository,
                "list_scores",
            )

        store_ops_issues: list[dict[str, Any]] = []
        issue_source = "store_ops_repository.get_state"
        issue_repository, issue_error = self._tenant_scoped_repository(
            "store_ops_repository", scope
        )
        if not sections["stores"].complete or issue_repository is None or not bool(getattr(issue_repository, "is_live", False)):
            sections["storeOpsIssues"] = self._unavailable(
                issue_source,
                reason_code="OPERATOR_STORE_OPS_ISSUES_UNAVAILABLE",
                message=issue_error or "live issue repository and complete store scope are required",
            )
        else:
            try:
                issue_state = issue_repository.get_state()
                issue_rows = issue_state["issues"]
                if not isinstance(issue_rows, list) or not all(
                    isinstance(issue, dict)
                    and isinstance(issue.get("storeId"), str)
                    and issue["storeId"].strip()
                    for issue in issue_rows
                ):
                    raise ValueError("issue state lacks explicit store scope")
                store_ops_issues = [
                    deepcopy(issue) for issue in issue_rows
                    if issue["storeId"] in visible_store_ids
                ]
            except Exception:
                sections["storeOpsIssues"] = self._unavailable(
                    issue_source,
                    reason_code="OPERATOR_STORE_OPS_ISSUES_UNAVAILABLE",
                    message=OPERATOR_DATA_UNAVAILABLE_MESSAGE,
                )
            else:
                sections["storeOpsIssues"] = self._available(issue_source, store_ops_issues)

        survey_repository, survey_error = self._tenant_scoped_repository(
            "survey_assignment_repository", scope
        )
        if survey_repository is None:
            survey_assignments = []
            survey_section = self._unavailable(
                "survey_assignment_repository.list_assignments",
                reason_code="OPERATOR_SURVEY_ASSIGNMENTS_UNAVAILABLE",
                message=survey_error or "tenant-scoped Survey assignment owner is unavailable",
            )
        else:
            survey_assignments, survey_section = self._read_list(
                "survey_assignments", survey_repository, "list_assignments"
            )

        audit_events, sections["auditEvents"] = self._read_list(
            "audit_events",
            self._persistence.audit_log,
            "list_events",
            tenant_id=scope.tenant_id,
        )
        try:
            active_jobs = int(
                self._call(
                    "active_jobs",
                    self._persistence.job_queue,
                    "count_active_jobs",
                    tenant_id=scope.tenant_id,
                )
            )
        except OperatorLiveRepositoryError:
            active_jobs = 0
            sections["activeJobs"] = self._unavailable(
                "job_queue.count_active_jobs",
                reason_code="OPERATOR_ACTIVE_JOBS_UNAVAILABLE",
                message=OPERATOR_DATA_UNAVAILABLE_MESSAGE,
            )
        else:
            sections["activeJobs"] = self._available(
                "active_jobs",
                active_jobs,
            )
        return {
            "stores": stores,
            "successful_transaction_net": transaction_net,
            "interventions": interventions,
            "forecast_alerts": alerts,
            "listings": listings,
            "candidates": candidates,
            "sitescore_decisions": decisions,
            "ingestion_runs": ingestion_runs,
            "heatzones": heatzones,
            "survey_assignments": survey_assignments,
            "survey_section": survey_section,
            "audit_events": audit_events,
            "active_jobs": active_jobs,
            "store_ops_issues": store_ops_issues,
            "sections": sections,
        }

    def probe(self) -> OperatorRepositoryProbe:
        errors: tuple[str, ...] = ()
        try:
            engine = getattr(self._persistence, "engine", None)
            if engine is not None and callable(getattr(engine, "query_one", None)):
                engine.query_one("SELECT 1 AS ready")
            else:
                self._call(
                    "stores",
                    self._persistence.store_repository,
                    "list_stores",
                    tenant_id="__operator_probe__",
                )
        except Exception as exc:
            errors = (f"{type(exc).__name__}: {exc}",)
        return OperatorRepositoryProbe(
            ready=not errors,
            checked_at=datetime.now(UTC).isoformat(),
            repository=type(self).__name__,
            persistence_mode=self._mode,
            errors=errors,
        )

    def load_state(
        self,
        *,
        tenant_id: str,
        brand_ids: tuple[str, ...] = (),
        region_ids: tuple[str, ...] = (),
        store_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        scope = self._require_scope(
            tenant_id=tenant_id,
            brand_ids=brand_ids,
            region_ids=region_ids,
            store_ids=store_ids,
        )
        sources = self._read_sources(scope)
        stores = list(sources["stores"])
        interventions = list(sources["interventions"])
        alerts = list(sources["forecast_alerts"])
        listings = list(sources["listings"])
        candidates = list(sources["candidates"])
        decisions = list(sources["sitescore_decisions"])
        ingestion_runs = list(sources["ingestion_runs"])
        audit_events = list(sources["audit_events"])
        sections: dict[str, OperatorSectionAvailability] = dict(
            sources["sections"]
        )
        risk_rows, sections["riskRows"] = self._project_risk_rows(
            stores,
            interventions,
            alerts,
            sections,
        )

        queue = [
            *self._store_ops_tasks(sources["store_ops_issues"]),
            *self._alert_tasks(alerts, sources["store_ops_issues"]),
            *self._intervention_tasks(interventions),
            *self._listing_tasks(listings),
            *self._candidate_tasks(candidates),
            *self._ingestion_tasks(ingestion_runs),
        ]
        approvals = [
            *self._sitescore_approvals(decisions),
            *self._intervention_approvals(interventions),
        ]
        notifications = [
            *self._alert_notifications(alerts, sources["store_ops_issues"]),
            *self._ingestion_notifications(ingestion_runs),
        ]
        audit_feed = self._audit_feed(audit_events)
        transaction_net = float(sources["successful_transaction_net"])
        open_listings = sum(
            1
            for item in listings
            if _status(_value(item, "listing_status")).lower() == "active"
        )

        section_payload = {
            name: availability.to_dict()
            for name, availability in sections.items()
        }
        unavailable_sections = sorted(
            name
            for name, availability in sections.items()
            if availability.state == "unavailable"
        )
        degraded_sections = sorted(
            name
            for name, availability in sections.items()
            if availability.state == "degraded"
        )
        available_sections = sorted(
            name
            for name, availability in sections.items()
            if availability.available
        )
        data_mode = (
            "unavailable"
            if not available_sections
            else "degraded"
            if unavailable_sections or degraded_sections
            else "live"
        )
        record_counts = {
            name: availability.record_count
            for name, availability in sections.items()
        }
        record_counts["successfulTransactionNet"] = transaction_net
        record_counts["openListings"] = open_listings
        queue_availability = (
            "degraded"
            if any(
                sections[name].state != "available"
                for name in (
                    "storeOpsIssues",
                    "forecastAlerts",
                    "interventions",
                    "listings",
                    "candidates",
                    "ingestionRuns",
                )
            )
            else "available"
        )
        approval_availability = (
            "degraded"
            if any(
                sections[name].state != "available"
                for name in ("siteScoreDecisions", "interventions")
            )
            else "available"
        )
        notification_availability = (
            "degraded"
            if any(
                sections[name].state != "available"
                for name in ("forecastAlerts", "ingestionRuns")
            )
            else "available"
        )
        section_payload["workQueue"] = {
            "state": queue_availability,
            "available": True,
            "complete": queue_availability == "available",
            "source": "operator-work-queue-projection",
            "recordCount": len(queue),
            **(
                {
                    "reasonCode": "OPERATOR_WORK_QUEUE_PARTIAL",
                    "message": "one or more task sources are unavailable",
                }
                if queue_availability == "degraded"
                else {}
            ),
        }
        section_payload["approvals"] = {
            "state": approval_availability,
            "available": True,
            "complete": approval_availability == "available",
            "source": "operator-approval-projection",
            "recordCount": len(approvals),
            **(
                {
                    "reasonCode": "OPERATOR_APPROVALS_PARTIAL",
                    "message": "one or more approval sources are unavailable",
                }
                if approval_availability == "degraded"
                else {}
            ),
        }
        section_payload["notifications"] = {
            "state": notification_availability,
            "available": True,
            "complete": notification_availability == "available",
            "source": "operator-notification-projection",
            "recordCount": len(notifications),
            **(
                {
                    "reasonCode": "OPERATOR_NOTIFICATIONS_PARTIAL",
                    "message": "one or more notification sources are unavailable",
                }
                if notification_availability == "degraded"
                else {}
            ),
        }
        record_counts.update(
            {
                "workQueue": len(queue),
                "approvals": len(approvals),
                "notifications": len(notifications),
            }
        )
        # Separate retained Task Center facts from the intentionally active-only
        # work queue. Admission to the new view is request-local at the API.
        from modules.opsboard.application.operator_tasks import build_task_center_records

        return {
            "taskCenterRecords": build_task_center_records(sources),
            "_meta": {
                "source": "operator-live-repository",
                "generatedAt": datetime.now(UTC).isoformat(),
                "recordCounts": record_counts,
                "scopeLabel": f"{len(stores)} stores",
                "tenantId": scope.tenant_id,
                "dataMode": data_mode,
                "complete": data_mode == "live",
                "sections": section_payload,
                "unavailableSections": unavailable_sections,
                "degradedSections": degraded_sections,
                "dataOrigin": {
                    **self.data_origin,
                    "kind": "authoritative" if data_mode == "live" else data_mode,
                    "complete": data_mode == "live",
                },
            },
            "kpis": build_today_metrics(
                issues=(sources["store_ops_issues"] if sections["storeOpsIssues"].complete else None),
                approvals_count=(len(approvals) if approval_availability == "available" else None),
                now=datetime.now(UTC),
            ),
            "todayIssues": sources["store_ops_issues"] if sections["storeOpsIssues"].complete else None,
            "workQueue": queue,
            "decisions": approvals,
            "riskRows": risk_rows,
            "auditFeed": audit_feed,
            "notifications": notifications,
        }

    def _project_risk_rows(
        self,
        stores: list[Any],
        interventions: list[Any],
        alerts: list[Any],
        sections: dict[str, OperatorSectionAvailability],
    ) -> tuple[list[dict[str, Any]], OperatorSectionAvailability]:
        source = "operator-tenant-risk-projection"
        if (
            not sections.get("stores", self._unavailable("", reason_code="", message="")).available
            or not sections.get("interventions", self._unavailable("", reason_code="", message="")).available
            or not sections.get("forecastAlerts", self._unavailable("", reason_code="", message="")).available
        ):
            return [], self._unavailable(
                source,
                reason_code="OPERATOR_STORES_DEPENDENCY_UNAVAILABLE",
                message="risk projection requires stores, interventions, and forecastAlerts sections to be available",
            )

        # Rows follow the Today rail's ShellRiskRow contract: one store label,
        # a readable signal and a tone. No store risk score is measured yet
        # (Store Ops keeps riskScore unavailable), so score is None rather
        # than a number the rail would plot as if it were real.
        store_names = {
            str(_value(store, "store_id")): str(_value(store, "store_name") or "").strip()
            for store in stores
        }

        def store_label(store_id: str) -> str:
            return store_names.get(store_id) or store_id

        rows: list[dict[str, Any]] = []
        for alert in alerts:
            if not _is_surfaced_forecast_alert(alert):
                continue
            level = _status(_value(alert, "alert_level")).lower()
            alert_id = str(_value(alert, "alert_id"))
            store_id = str(_value(alert, "store_id"))
            rows.append(
                {
                    "id": f"risk-{alert_id}",
                    "storeId": store_id,
                    "label": store_label(store_id),
                    "score": None,
                    "signal": _forecast_alert_signal(alert, level),
                    "tone": "danger" if level in {"critical", "red"} else "warning",
                    "roles": _roles("ops-lead", "field-lead", "pm-audit"),
                }
            )
        for intervention in interventions:
            status = _status(_value(intervention, "status")).upper()
            if status in _INTERVENTION_TERMINAL:
                continue
            intervention_id = str(_value(intervention, "intervention_id"))
            kind = _status(_value(intervention, "kind"))
            store_id = str(_value(intervention, "store_id"))
            rows.append(
                {
                    "id": f"risk-{intervention_id}",
                    "storeId": store_id,
                    "label": store_label(store_id),
                    "score": None,
                    "signal": f"{kind} intervention",
                    "tone": "warning" if status == "PENDING_APPROVAL" else "info",
                    "roles": _roles(
                        "ops-lead",
                        "marketing-manager",
                        "field-lead",
                        "pm-audit",
                    ),
                }
            )
        return rows, self._available(source, rows)

    def _store_ops_tasks(self, issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
        tabs = {
            "new": "triage",
            "triaged": "assign",
            "assigned": "actions",
            "inprogress": "actions",
            "executed": "outcome",
            "observing": "outcome",
            "outcomeready": "outcome",
            "waitingevidence": "evidence",
            "waitingapproval": "actions",
            "escalated": "outcome",
        }
        rows = []
        for issue in issues:
            status = str(issue.get("status", ""))
            if status not in tabs or not isinstance(issue.get("id"), str):
                continue
            rows.append(
                {
                    "id": issue["id"],
                    "title": str(issue.get("title", "")),
                    "description": str(issue.get("summary", "")),
                    "meta": str(issue.get("storeName", "")),
                    "owner": str(issue.get("ownerName", "")).strip() or "未指派",
                    "status": status,
                    "time": str(issue.get("slaDueAt", "")),
                    "tone": "danger"
                    if issue.get("severity") == "critical"
                    else "warning"
                    if issue.get("severity") == "high"
                    else "neutral",
                    "workspace": "store",
                    "roles": _roles("ops-lead", "cs-lead", "field-lead"),
                    "target": {"workspace": "store", "entityId": issue["id"], "tab": tabs[status]},
                }
            )
        return rows

    def _alert_tasks(
        self, alerts: list[Any], store_ops_issues: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for alert in alerts:
            if not _is_surfaced_forecast_alert(alert):
                continue
            status = _status(_value(alert, "status")).lower()
            level = _status(_value(alert, "alert_level")).lower()
            alert_id = str(_value(alert, "alert_id"))
            store_id = str(_value(alert, "store_id"))
            # Once the alert has its one materialized Store Ops issue, that
            # issue is the work item (its own status/owner/SLA row); listing
            # the alert as well would show the same work twice. Without an
            # issue the alert stays visible and opens the Store workspace only.
            if _forecast_alert_issue_id(alert, store_ops_issues) is not None:
                continue
            rows.append(
                {
                    "id": alert_id,
                    "title": str(_value(alert, "alert_reason_code")),
                    "description": f"Forecast alert for store {store_id}",
                    "meta": store_id,
                    "owner": "ForecastOps",
                    "status": status,
                    "time": _iso(_value(alert, "opened_at")),
                    "tone": "danger" if level in {"critical", "red"} else "warning",
                    "workspace": "store",
                    "roles": _roles("ops-lead", "field-lead", "pm-audit"),
                    "tags": ["ForecastOps", level],
                    "target": {"workspace": "store"},
                }
            )
        return rows

    def _intervention_tasks(self, interventions: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for intervention in interventions:
            status = _status(_value(intervention, "status")).upper()
            if status in _INTERVENTION_TERMINAL:
                continue
            intervention_id = str(_value(intervention, "intervention_id"))
            kind = _status(_value(intervention, "kind"))
            store_id = str(_value(intervention, "store_id"))
            workspace = "today"
            rows.append(
                {
                    "id": intervention_id,
                    "title": f"{kind} intervention",
                    "description": str(_value(intervention, "expected_outcome", "")),
                    "meta": (
                        f"{store_id} · "
                        f"{_value(intervention, 'trigger_ref', '')}"
                    ).strip(" ·"),
                    "owner": str(_value(intervention, "created_by", "")),
                    "status": status,
                    "time": _iso(_value(intervention, "created_at")),
                    "tone": "warning" if status == "PENDING_APPROVAL" else "info",
                    "workspace": workspace,
                    "roles": _roles("ops-lead"),
                    "tags": ["Intervention", kind],
                    "target": {
                        "workspace": workspace,
                        "entityId": intervention_id,
                        "tab": "interventions",
                    },
                }
            )
        return rows

    def _listing_tasks(self, listings: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for listing in listings:
            status = _status(_value(listing, "listing_status")).lower()
            if status not in _LISTING_REVIEW:
                continue
            listing_id = str(_value(listing, "listing_id"))
            rows.append(
                {
                    "id": listing_id,
                    "title": "Listing requires review",
                    "description": str(_value(listing, "source_listing_id", "")),
                    "meta": str(_value(listing, "source_id", "")),
                    "owner": "Expansion",
                    "status": status,
                    "time": "",
                    "tone": "warning",
                    "workspace": "network",
                    "roles": _roles(
                        "ops-lead",
                        "expansion-manager",
                        "expansion-staff",
                        "pm-audit",
                    ),
                    "tags": ["Listing", status],
                    "target": {
                        "workspace": "network",
                        "entityId": listing_id,
                        "tab": "review",
                    },
                }
            )
        return rows

    def _candidate_tasks(self, candidates: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for candidate in candidates:
            candidate_site = _value(candidate, "candidate_site")
            candidate_id = str(_value(candidate_site, "candidate_site_id"))
            status = _status(_value(candidate_site, "site_status")).lower()
            if status not in {"new", "screened", "scored", "visited"}:
                continue
            rows.append(
                {
                    "id": candidate_id,
                    "title": "Candidate site review",
                    "description": str(_value(candidate, "recommendation", "")),
                    "meta": str(_value(candidate, "heat_zone_id", "")),
                    "owner": str(_value(candidate_site, "created_by", "")),
                    "status": status,
                    "time": _iso(_value(candidate_site, "created_at")),
                    "tone": "info",
                    "workspace": "network",
                    "roles": _roles(
                        "ops-lead",
                        "expansion-manager",
                        "expansion-staff",
                        "pm-audit",
                    ),
                    "tags": ["CandidateSite", status],
                    "target": {
                        "workspace": "network",
                        "entityId": candidate_id,
                        "tab": "review",
                    },
                }
            )
        return rows

    def _ingestion_tasks(self, runs: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for run in runs:
            status = _status(_value(run, "status")).lower()
            quarantined = int(_value(run, "quarantined_count", 0) or 0)
            if status not in _INGESTION_PROBLEM and quarantined == 0:
                continue
            run_id = str(_value(run, "run_id"))
            rows.append(
                {
                    "id": run_id,
                    "title": "External ingestion requires review",
                    "description": str(_value(run, "message", "")),
                    "meta": str(_value(run, "provider_id", "")),
                    "owner": "Data Operations",
                    "status": status,
                    "time": _iso(_value(run, "completed_at")),
                    "tone": "danger" if status == "failed" else "warning",
                    "workspace": "govern",
                    "roles": _roles("ops-lead", "pm-audit"),
                    "tags": ["ExternalData", status],
                    "target": {
                        "workspace": "govern",
                        "entityId": run_id,
                        "tab": "data-quality",
                    },
                }
            )
        return rows

    def _sitescore_approvals(self, decisions: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for decision in decisions:
            status = _status(_value(decision, "status")).upper()
            if status not in _DECISION_PENDING:
                continue
            decision_id = str(_value(decision, "decision_id"))
            candidate_id = str(_value(decision, "candidate_site_id"))
            rows.append(
                {
                    "id": decision_id,
                    "title": "SiteScore decision",
                    "meta": candidate_id,
                    "status": status,
                    "cta": "進行審核",
                    "tone": "warning",
                    "roles": _roles(
                        "ops-lead",
                        "expansion-manager",
                        "pm-audit",
                    ),
                    "target": {
                        "workspace": "network",
                        "entityId": candidate_id,
                        "tab": "review",
                        "candidateId": candidate_id,
                        "reviewId": decision_id,
                    },
                }
            )
        return rows

    def _intervention_approvals(self, interventions: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for intervention in interventions:
            status = _status(_value(intervention, "status")).upper()
            if status not in _INTERVENTION_APPROVAL:
                continue
            intervention_id = str(_value(intervention, "intervention_id"))
            rows.append(
                {
                    "id": intervention_id,
                    "title": "Intervention approval",
                    "meta": _status(_value(intervention, "kind")),
                    "status": status,
                    "cta": "開啟完整干預審查",
                    "tone": "warning",
                    "roles": _roles("ops-lead"),
                    "target": {
                        "workspace": "today",
                        "entityId": intervention_id,
                        "tab": "interventions",
                    },
                }
            )
        return rows

    def _alert_notifications(
        self, alerts: list[Any], store_ops_issues: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for alert in alerts:
            if not _is_surfaced_forecast_alert(alert):
                continue
            level = _status(_value(alert, "alert_level")).lower()
            alert_id = str(_value(alert, "alert_id"))
            issue_id = _forecast_alert_issue_id(alert, store_ops_issues)
            rows.append(
                {
                    "id": f"notification-{alert_id}",
                    "category": "alert",
                    "occurredAt": _iso(_value(alert, "opened_at")) or None,
                    "title": str(_value(alert, "alert_reason_code")),
                    "detail": f"Store {_value(alert, 'store_id')}",
                    "tone": "danger" if level in {"critical", "red"} else "warning",
                    "roles": _roles("ops-lead", "field-lead", "pm-audit"),
                    "sourceEntity": {"kind": "forecastops.alert", "id": alert_id},
                    "sourceDetail": {
                        "state": "available" if issue_id else "unavailable",
                        "reasonCode": None if issue_id else "STORE_OPS_SOURCE_ISSUE_UNRESOLVED",
                    },
                    # Keep declared workspace scope for franchisee filtering even
                    # when no authorized issue detail can be resolved.
                    "target": {
                        "workspace": "store",
                        **({"entityId": issue_id, "tab": "forecastOps"} if issue_id else {}),
                    },
                }
            )
        return rows

    def _ingestion_notifications(self, runs: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for run in runs:
            status = _status(_value(run, "status")).lower()
            quarantined = int(_value(run, "quarantined_count", 0) or 0)
            if status not in _INGESTION_PROBLEM and quarantined == 0:
                continue
            run_id = str(_value(run, "run_id"))
            rows.append(
                {
                    "id": f"notification-{run_id}",
                    "category": "job",
                    "occurredAt": _iso(_value(run, "completed_at")) or None,
                    "title": "External data ingestion",
                    "detail": str(_value(run, "message", status)),
                    "tone": "danger" if status == "failed" else "warning",
                    "roles": _roles("ops-lead", "pm-audit"),
                    "sourceEntity": {"kind": "external_data.ingestion_run", "id": run_id},
                    "sourceDetail": {
                        "state": "unavailable",
                        "reasonCode": "INGESTION_RUN_DETAIL_NOT_IMPLEMENTED",
                    },
                    # No ingestion-run detail consumer exists in the current
                    # Governance tabs. Never route a run id into approvals.
                    "target": {"workspace": "govern"},
                }
            )
        return rows

    def _audit_feed(self, events: list[Any]) -> list[dict[str, Any]]:
        ordered = sorted(
            events,
            key=lambda item: _iso(_value(item, "occurred_at")),
            reverse=True,
        )
        rows: list[dict[str, Any]] = []
        for event in ordered[:20]:
            payload = _record_dict(event)
            rows.append(
                {
                    "actor": str(payload.get("actor", "")),
                    "category": str(payload.get("event_type", "Audit trail")),
                    "detail": (
                        f"{payload.get('action', '')} "
                        f"{payload.get('resource', '')}: "
                        f"{payload.get('outcome', payload.get('result', ''))}"
                    ).strip(),
                    "time": str(payload.get("occurred_at", "")),
                    "auditEventId": str(payload.get("event_id", "")),
                    "correlationId": str(payload.get("correlation_id", "")),
                    "roles": _roles("ops-lead", "pm-audit"),
                }
            )
        return rows


__all__ = [
    "OPERATOR_DATA_UNAVAILABLE_MESSAGE",
    "OperatorLiveRepository",
    "OperatorLiveRepositoryError",
    "OperatorLiveRepositoryProtocol",
    "OperatorRepositoryProbe",
]
