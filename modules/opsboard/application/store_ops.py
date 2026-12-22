"""Store Ops issue lifecycle service for the Operator Console.

The service keeps the frontend-facing Store Ops contract intentionally close to
the TypeScript view model: issues, evidence, stores, and audit rows are plain
serializable dictionaries. Repositories can be in-memory or backed by the shared
SQLite document store, so the same lifecycle writes survive a product-E2E
restart when durable persistence is enabled.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import math
import threading
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NoReturn, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from modules.forecastops.domain.forecasting import (
    LIGHT_DIMENSION_SPECS,
    alert_is_unknown_observation,
    resolve_alert_dimension,
    resolve_operational_dimension,
)
from modules.opsboard.domain.store_ops_reviews import (
    WORKFLOW_RECORD_TYPES,
    ActionSubmission,
    AssignSubmission,
    CameraPurposeSubmission,
    EscalationSubmission,
    FieldReportSubmission,
    OutcomeReviewRecord,
    OutcomeSubmission,
    ReplyReviewRecord,
    ReplyReviewSubmission,
    TransferSubmission,
    TriageSubmission,
    _ReviewRecord,
    record_contract,
)
from shared.audit.events import AuditEvent, InMemoryAuditLog

IssueStatus = str
LightDimension = str
LightStatus = str

_STORE_OPS_STATE_DOC_ID = "default"
_STORE_OPS_STATE_COLLECTION = "opsboard.store_ops.state"
_STORE_OPS_IDEMPOTENCY_COLLECTION = "opsboard.store_ops.idempotency"
_STORE_OPS_WRITE_ATTEMPTS = 8
_T = TypeVar("_T")
_STORE_OPS_FIXTURE_IDS = frozenset(
    {
        "ST-008",
        "ST-014",
        "ST-021",
        "ISS-1024",
        "ISS-1021",
        "ISS-1008",
        "AUD-OPS-7001",
        "AUD-OPS-7002",
        "ATT-1024-PHOTO",
        "ATT-1024-LEASE",
        "ATT-1021-DIAG",
    }
)

_LIGHT_DIMENSIONS = ("demand", "operations", "staffing", "margin")
_LIGHT_STATUSES = ("green", "yellow", "red")
_ISSUE_STATUSES = {
    "new",
    "triaged",
    "assigned",
    "inprogress",
    "executed",
    "observing",
    "outcomeready",
    "closed",
    "waitingevidence",
    "waitingapproval",
    "escalated",
}
_ISSUE_SEVERITIES = {"low", "medium", "high", "critical"}
_ISSUE_SOURCES = {
    "googleReview",
    "csCase",
    "camera",
    "iot",
    "payment",
    "forecastOps",
    "cleaning",
    "multiSignal",
}
_PERMITTED_CAMERA_PURPOSE_KEYWORDS = (
    "incident",
    "service",
    "safety",
    "clean",
    "cleanliness",
    "payment",
    "refund",
    "device",
    "customer",
    "quality",
    "audit",
)

_SEVERITY_WEIGHT = {"critical": 4, "high": 3, "medium": 2, "low": 1}

#: Store Ops actions executed by an upstream system (device controller or
#: customer-service platform). Recording the action only requests the command;
#: whether it ran is known only from a backfilled upstream result. The window
#: is how long ODay waits for that result before the command reads ``timeout``.
_UPSTREAM_COMMAND_RESULT_WINDOWS = {
    "iotRestart": timedelta(minutes=15),
    "remoteRestart": timedelta(minutes=15),
    "customerCallback": timedelta(hours=24),
}
_COMMAND_REPORT_CLOCK_SKEW = timedelta(minutes=5)
_TERMINAL_COMMAND_RESULTS = frozenset({"succeeded", "failed", "rejected"})
_COMMAND_RESULT_AUDIT_ACTION = "issue.command-result"


class CommandResultSubmission(BaseModel):
    """An upstream reply for one requested Store Ops command.

    ``timeout`` and ``unknown`` are non-terminal: a later upstream reply may
    still settle the command. Only ``succeeded`` confirms execution.
    """

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    commandId: str = Field(min_length=1)
    resultStatus: Literal["succeeded", "failed", "rejected", "timeout", "unknown"]
    reportedAt: str
    upstreamReference: str | None = None
    resultSummary: str | None = None
    attachmentIds: list[str] = Field(default_factory=list)

    @field_validator("reportedAt")
    @classmethod
    def validate_reported_at(cls, value: str) -> str:
        if datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError("An upstream report time requires an offset")
        return value


class CommandResultAttachmentRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    id: str
    contentSha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CommandResultRecord(_ReviewRecord):
    """Persisted upstream reply, kept apart from the operator's command request."""

    action: Literal["command-result"] = "command-result"
    commandId: str
    commandActionType: str
    resultDeadlineAt: str
    receivedAfterDeadline: bool
    executionConfirmed: bool
    attachments: list[CommandResultAttachmentRef]
    submission: CommandResultSubmission
    # The reply arrived through the operator API; no live device or
    # customer-service connection is certified by this record.
    resultChannel: Literal["operator_api_backfill"] = "operator_api_backfill"
    upstreamConnection: Literal["not_verified"] = "not_verified"

    @model_validator(mode="after")
    def validate_execution_confirmation(self) -> CommandResultRecord:
        if self.executionConfirmed != (self.submission.resultStatus == "succeeded"):
            raise ValueError("Only a succeeded upstream result confirms execution")
        if self.commandActionType not in _UPSTREAM_COMMAND_RESULT_WINDOWS:
            raise ValueError("Only upstream commands accept results")
        return self


class _CommandResultReplay(Exception):
    """An identical upstream reply was already recorded; nothing is written."""

    def __init__(self, record: Mapping[str, Any]) -> None:
        super().__init__(record.get("id"))
        self.record = dict(record)


class StoreOpsError(Exception):
    """Base Store Ops service error."""


class StoreOpsNotFound(StoreOpsError):
    """Requested Store Ops resource does not exist."""


class StoreOpsConflict(StoreOpsError):
    """Lifecycle transition is invalid for the current issue state."""


class StoreOpsConcurrentWriteConflict(StoreOpsConflict):
    """The Store Ops state kept changing under a write; nothing was saved."""


class StoreOpsPolicyError(StoreOpsError):
    """Policy-controlled Store Ops action was rejected."""


class StoreOpsLiveDataUnavailable(StoreOpsError):
    """The production Store Ops repository cannot provide canonical data."""


def _validate_live_store_ops_state(state: Mapping[str, Any]) -> None:
    """Reject malformed workflow data, independently of optional health facts."""
    if not isinstance(state, Mapping):
        raise StoreOpsLiveDataUnavailable("Store Ops workflow aggregate is invalid")
    for key in ("stores", "issues", "evidence", "auditEvents"):
        rows = state.get(key)
        if not isinstance(rows, list) or not all(
            isinstance(row, Mapping) and isinstance(row.get("id"), str) and row["id"].strip()
            for row in rows
        ):
            raise StoreOpsLiveDataUnavailable(f"Store Ops {key} projection is invalid")
        if len({row["id"] for row in rows}) != len(rows):
            raise StoreOpsLiveDataUnavailable(f"Store Ops {key} has duplicate identifiers")
    for issue in state["issues"]:
        if (
            not isinstance(issue.get("storeId"), str) or not issue["storeId"].strip()
            or not isinstance(issue.get("evidenceIds", []), list)
            or not all(isinstance(key, str) for key in issue.get("evidenceIds", []))
        ):
            raise StoreOpsLiveDataUnavailable("Store Ops issue scope or evidence is invalid")
    for store in state["stores"]:
        lights = store.get("lights", {})
        if not isinstance(lights, Mapping) or any(
            value is not None and (not isinstance(value, str) or value not in _LIGHT_STATUSES)
            for value in lights.values()
        ):
            raise StoreOpsLiveDataUnavailable("Store Ops light values are invalid")
        risk = store.get("riskScore")
        if risk is not None:
            try:
                finite = not isinstance(risk, bool) and isinstance(risk, (int, float)) and math.isfinite(risk)
            except OverflowError:
                finite = False
            if not finite:
                raise StoreOpsLiveDataUnavailable("Store Ops risk score is invalid")


def _unavailable_health_slot(
    dimension: str | None = None,
    *,
    source: str | None = None,
    reason_code: str = "CANONICAL_KPI_SOURCE_UNAVAILABLE",
    message: str | None = None,
    record_ids: list[str] | None = None,
) -> dict[str, Any]:
    spec = LIGHT_DIMENSION_SPECS.get(dimension) if dimension is not None else None
    if spec is None:
        return {
            "state": "unavailable",
            "source": source,
            "reasonCode": reason_code,
            "message": message or "指標資料未取得",
        }
    slot: dict[str, Any] = {
        "state": "unavailable",
        "source": source,
        "reasonCode": reason_code,
        "message": message or f"{spec.label} 指標資料未取得",
        "dimension": spec.dimension.value,
        "label": spec.label,
        "unit": spec.unit,
        "window": spec.window,
    }
    if record_ids is not None:
        slot["recordIds"] = record_ids
    return slot


def _alert_fact(alert: Any, key: str) -> Any:
    value = alert.get(key) if isinstance(alert, Mapping) else getattr(alert, key, None)
    return getattr(value, "value", value)


def _alert_opened_at_key(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            pass
    return datetime.min.replace(tzinfo=UTC)


_HEALTH_OBSERVATION_ALERT_STATUSES = frozenset({"open", "acknowledged", "in_progress", "closed"})


def project_store_ops_health(
    state: Mapping[str, Any],
    *,
    alerts_by_store: Mapping[str, Iterable[Any] | None] | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Copy workflow data; only this read's canonical alerts can supply health.

    Stored colors, source names, flags and retained issue/evidence references
    cannot establish a current observation. Each operational dimension routes
    exclusively to its own light slot so non-revenue alerts never masquerade
    as revenue demand, and unknown/missing/zero-denominator observations stay
    ``None`` (unavailable), never ``green``.
    """
    _validate_live_store_ops_state(state)
    result = _clone(state)
    for store in result["stores"]:
        slots = {dimension: _unavailable_health_slot(dimension) for dimension in _LIGHT_DIMENSIONS}
        lights: dict[str, str | None] = {dimension: None for dimension in _LIGHT_DIMENSIONS}
        by_dimension: dict[str, list[tuple[datetime, str, str | None, str | None]]] = {
            dimension: [] for dimension in _LIGHT_DIMENSIONS
        }
        invalid_store_alerts = False
        if alerts_by_store is not None and tenant_id:
            current = alerts_by_store.get(str(store["id"]))
            invalid = current is None or not isinstance(current, (list, tuple))
            for alert in current if not invalid else ():
                if (
                    _alert_fact(alert, "tenant_id") != tenant_id
                    or _alert_fact(alert, "store_id") != store["id"]
                ):
                    invalid = True
                    break
                alert_id = _alert_fact(alert, "alert_id")
                level = _alert_fact(alert, "alert_level")
                if not isinstance(alert_id, str) or not alert_id.strip() or not isinstance(level, str):
                    invalid = True
                    break
                level = level.lower()
                if level not in {"red", "orange", "yellow", "green", "unknown"}:
                    invalid = True
                    break
                status = _alert_fact(alert, "status")
                if not isinstance(status, str):
                    invalid = True
                    break
                # Health is the latest observation in time, whatever the
                # workflow did with it: closing (or backfilling) the newest
                # alert must not let an older green resurface without a new
                # observation. Issue/task projection still drops closed work.
                if status not in _HEALTH_OBSERVATION_ALERT_STATUSES:
                    continue
                spec = resolve_alert_dimension(alert)
                if spec is None:
                    # Explicit unrecognized dimension fails closed; never dump into demand.
                    continue
                is_unknown, unknown_reason = alert_is_unknown_observation(alert)
                opened_key = _alert_opened_at_key(_alert_fact(alert, "opened_at"))
                if is_unknown or level == "unknown":
                    by_dimension[spec.light_dimension].append(
                        (opened_key, alert_id, None, unknown_reason or "missing_data")
                    )
                else:
                    light_level = (
                        "red" if level == "red" else "green" if level == "green" else "yellow"
                    )
                    by_dimension[spec.light_dimension].append(
                        (opened_key, alert_id, light_level, None)
                    )
            if invalid:
                invalid_store_alerts = True
                for dim in _LIGHT_DIMENSIONS:
                    by_dimension[dim] = []
                slots["demand"]["reasonCode"] = "FORECASTOPS_OBSERVATION_UNAVAILABLE"

        any_available = False
        if not invalid_store_alerts:
            for dim in _LIGHT_DIMENSIONS:
                entries = by_dimension[dim]
                if not entries:
                    continue
                latest_ts = max(entry[0] for entry in entries)
                latest_entries = [entry for entry in entries if entry[0] == latest_ts]
                observed = [(aid, lvl) for _, aid, lvl, _ in latest_entries if lvl is not None]
                spec = LIGHT_DIMENSION_SPECS[dim]
                if observed:
                    levels = {lvl for _, lvl in observed}
                    lights[dim] = (
                        "red" if "red" in levels else "yellow" if "yellow" in levels else "green"
                    )
                    slots[dim] = {
                        "state": "available",
                        "source": spec.source,
                        "recordIds": sorted({aid for aid, _ in observed}),
                        "dimension": spec.dimension.value,
                        "label": spec.label,
                        "unit": spec.unit,
                        "window": spec.window,
                        "message": f"本次 {spec.label} 政策觀測",
                    }
                    any_available = True
                else:
                    unknown_ids = sorted({aid for _, aid, _, _ in latest_entries})
                    reason = next(
                        (r for _, _, _, r in latest_entries if r), "missing_data"
                    ).upper()
                    lights[dim] = None
                    slots[dim] = _unavailable_health_slot(
                        dim,
                        source=spec.source,
                        reason_code=reason,
                        message=f"{spec.label} 資料不足或分母無效（unknown）",
                        record_ids=unknown_ids,
                    )

        store["lights"] = lights
        store["riskScore"] = None
        store["healthAvailability"] = {
            "state": "degraded" if any_available else "unavailable",
            "complete": False,
            "lights": slots,
            "riskScore": _unavailable_health_slot(),
        }
    return result


def _health_availability(stores: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = list(stores)
    covered = sum(row.get("healthAvailability", {}).get("complete") is True for row in rows)
    warnings = sum(any(value in {"red", "yellow"} for value in row["lights"].values()) for row in rows)
    observed = any(row.get("healthAvailability", {}).get("state") == "degraded" for row in rows)
    return {
        "state": "available" if covered == len(rows) else "degraded" if observed else "unavailable",
        "complete": covered == len(rows), "totalCount": len(rows), "coveredCount": covered,
        "unavailableCount": len(rows) - covered, "warningCount": warnings,
    }


class StoreOpsRepository(Protocol):
    @property
    def is_live(self) -> bool: ...

    def get_state(self) -> dict[str, Any]: ...

    def save_state(self, state: Mapping[str, Any]) -> None: ...

    def get_idempotency_result(self, key: str) -> dict[str, Any] | None: ...

    def save_idempotency_result(self, key: str, result: Mapping[str, Any]) -> None: ...


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clone(value: Any) -> Any:
    return copy.deepcopy(value)


def _contains_fixture_signature(state: Mapping[str, Any]) -> bool:
    if not isinstance(state, Mapping):
        raise StoreOpsLiveDataUnavailable("Store Ops workflow aggregate is invalid")
    for collection in ("stores", "issues", "auditEvents"):
        rows = state.get(collection, ())
        if not isinstance(rows, (list, tuple)):
            # Shape validation owns unavailable aggregates; signature probing
            # must not turn malformed metadata into an unrelated TypeError.
            continue
        for item in rows:
            if isinstance(item, Mapping) and str(item.get("id")) in _STORE_OPS_FIXTURE_IDS:
                return True
    return False


def _seed_state() -> dict[str, Any]:
    """Return the canonical Store Ops demo state used by API and frontend."""
    return {
        "stores": [
            {
                "id": "ST-008",
                "name": "台北信義 A11",
                "district": "Xinyi",
                "city": "Taipei",
                "manager": "Mina Chen",
                "lights": {
                    "demand": "green",
                    "operations": "red",
                    "staffing": "yellow",
                    "margin": "yellow",
                },
                "riskScore": 88,
            },
            {
                "id": "ST-014",
                "name": "台北大安復興",
                "district": "Da-an",
                "city": "Taipei",
                "manager": "Leo Huang",
                "lights": {
                    "demand": "green",
                    "operations": "yellow",
                    "staffing": "green",
                    "margin": "green",
                },
                "riskScore": 52,
            },
            {
                "id": "ST-021",
                "name": "新北板橋文化",
                "district": "Banqiao",
                "city": "New Taipei",
                "manager": "An Lin",
                "lights": {
                    "demand": "yellow",
                    "operations": "yellow",
                    "staffing": "red",
                    "margin": "red",
                },
                "riskScore": 79,
            },
        ],
        "issues": [
            {
                "id": "ISS-1024",
                "title": "晚間負評與清潔分數同步惡化",
                "storeId": "ST-008",
                "storeName": "台北信義 A11",
                "status": "new",
                "severity": "critical",
                "source": "multiSignal",
                # The light this case was raised for, as its four-light evidence records.
                "sourceRef": {
                    "kind": "storeOps.evidence",
                    "id": "EV-1024-FOUR",
                    "lightDimension": "operations",
                },
                "ownerRoleId": "opsLead",
                "ownerName": "營運主管",
                "slaDueAt": "2026-07-05T11:00:00.000Z",
                "createdAt": "2026-07-05T06:24:00.000Z",
                "updatedAt": "2026-07-05T06:24:00.000Z",
                "evidenceIds": [
                    "EV-1024-GR",
                    "EV-1024-CS",
                    "EV-1024-CAM",
                    "EV-1024-IOT",
                    "EV-1024-PAY",
                    "EV-1024-FOUR",
                    "EV-1024-CLN",
                ],
                "summary": (
                    "Google one-star reviews, CS complaints, and cleaning audit all "
                    "point to a peak-hour service quality incident."
                ),
            },
            {
                "id": "ISS-1021",
                "title": "冷氣遠端重啟等待核准",
                "storeId": "ST-014",
                "storeName": "台北大安復興",
                "status": "waitingapproval",
                "severity": "high",
                "source": "iot",
                "ownerRoleId": "facilitiesLead",
                "ownerName": "工務主任",
                "slaDueAt": "2026-07-05T10:30:00.000Z",
                "createdAt": "2026-07-05T04:50:00.000Z",
                "updatedAt": "2026-07-05T07:30:00.000Z",
                "evidenceIds": ["EV-1021-IOT", "EV-1021-PAY"],
                "relatedApprovalId": "APR-502",
                "summary": (
                    "HVAC telemetry shows repeated compressor fault codes; remote "
                    "restart needs manager approval before peak traffic."
                ),
            },
            {
                "id": "ISS-1008",
                "title": "補班日人力不足觀察中",
                "storeId": "ST-021",
                "storeName": "新北板橋文化",
                "status": "observing",
                "severity": "medium",
                "source": "forecastOps",
                # The light this case was raised for, as its four-light evidence records.
                "sourceRef": {
                    "kind": "storeOps.evidence",
                    "id": "EV-1008-FOUR",
                    "lightDimension": "staffing",
                },
                "ownerRoleId": "supportLead",
                "ownerName": "客服主管",
                "slaDueAt": "2026-07-06T03:00:00.000Z",
                "createdAt": "2026-07-04T02:10:00.000Z",
                "updatedAt": "2026-07-05T01:15:00.000Z",
                "evidenceIds": ["EV-1008-FOUR", "EV-1008-CS"],
                "summary": (
                    "ForecastOps staffing light remains red after shift swap; CS queue "
                    "is improving but still above baseline."
                ),
            },
        ],
        "evidence": [
            {
                "id": "EV-1024-GR",
                "issueId": "ISS-1024",
                "kind": "googleReview",
                "title": "Google review cluster",
                "sourceLabel": "Google Reviews",
                "summary": (
                    "Three one-star reviews mention sticky tables and slow pickup "
                    "between 19:00 and 21:00."
                ),
                "polarity": "supporting",
                "confidence": 0.91,
                "occurredAt": "2026-07-04T21:22:00.000Z",
            },
            {
                "id": "EV-1024-CS",
                "issueId": "ISS-1024",
                "kind": "csCase",
                "title": "Customer service cases",
                "sourceLabel": "Zendesk POC",
                "summary": "Two refund requests match the same time window and counter lane.",
                "polarity": "supporting",
                "confidence": 0.86,
                "occurredAt": "2026-07-04T21:44:00.000Z",
            },
            {
                "id": "EV-1024-CAM",
                "issueId": "ISS-1024",
                "kind": "camera",
                "title": "Camera event placeholder",
                "sourceLabel": "Camera Access",
                "summary": "Video access is locked until an operator records a purpose for review.",
                "polarity": "neutral",
                "confidence": 0.7,
                "occurredAt": "2026-07-04T20:05:00.000Z",
                "lockedReason": "Purpose confirmation required before camera evidence can be opened.",
            },
            {
                "id": "EV-1024-IOT",
                "issueId": "ISS-1024",
                "kind": "iot",
                "title": "Dining-area sensor anomaly",
                "sourceLabel": "IoT",
                "summary": "Table-zone humidity and waste-bin fill events exceeded normal thresholds.",
                "polarity": "supporting",
                "confidence": 0.82,
                "occurredAt": "2026-07-04T20:12:00.000Z",
            },
            {
                "id": "EV-1024-PAY",
                "issueId": "ISS-1024",
                "kind": "payment",
                "title": "Payment queue slowdown",
                "sourceLabel": "Payment",
                "summary": "Median checkout time rose 34 percent during the complaint window.",
                "polarity": "supporting",
                "confidence": 0.78,
                "occurredAt": "2026-07-04T20:40:00.000Z",
            },
            {
                "id": "EV-1024-FOUR",
                "issueId": "ISS-1024",
                "kind": "forecastOps",
                "title": "ForecastOps four-light snapshot",
                "sourceLabel": "ForecastOps",
                "summary": "Operations light is red; staffing and margin lights are yellow.",
                "polarity": "supporting",
                "confidence": 0.88,
                "occurredAt": "2026-07-05T05:00:00.000Z",
            },
            {
                "id": "EV-1024-CLN",
                "issueId": "ISS-1024",
                "kind": "cleaning",
                "title": "Cleaning checklist miss",
                "sourceLabel": "Cleaning QA",
                "summary": "19:30 lobby reset checklist was not completed before the second dinner wave.",
                "polarity": "supporting",
                "confidence": 0.8,
                "occurredAt": "2026-07-04T19:40:00.000Z",
            },
            {
                "id": "EV-1021-IOT",
                "issueId": "ISS-1021",
                "kind": "iot",
                "title": "HVAC compressor code",
                "sourceLabel": "IoT",
                "summary": "Fault code C-18 repeated four times after 05:00.",
                "polarity": "supporting",
                "confidence": 0.94,
                "occurredAt": "2026-07-05T05:21:00.000Z",
            },
            {
                "id": "EV-1021-PAY",
                "issueId": "ISS-1021",
                "kind": "payment",
                "title": "No revenue drop yet",
                "sourceLabel": "Payment",
                "summary": "Morning payment volume remains inside normal band.",
                "polarity": "contrary",
                "confidence": 0.72,
                "occurredAt": "2026-07-05T07:05:00.000Z",
            },
            {
                "id": "EV-1008-FOUR",
                "issueId": "ISS-1008",
                "kind": "forecastOps",
                "title": "Staffing light red",
                "sourceLabel": "ForecastOps",
                "summary": "Forecast requires two more crew hours between 12:00 and 14:00.",
                "polarity": "supporting",
                "confidence": 0.84,
                "occurredAt": "2026-07-05T01:00:00.000Z",
            },
            {
                "id": "EV-1008-CS",
                "issueId": "ISS-1008",
                "kind": "csCase",
                "title": "Support wait improving",
                "sourceLabel": "Zendesk POC",
                "summary": "Queue wait dropped after shift swap but remains above target.",
                "polarity": "neutral",
                "confidence": 0.76,
                "occurredAt": "2026-07-05T01:10:00.000Z",
            },
        ],
        "auditEvents": [
            {
                "id": "AUD-OPS-7001",
                "occurredAt": "2026-07-05T07:28:00.000Z",
                "actorRoleId": "facilitiesLead",
                "actorName": "工務主任",
                "category": "approval",
                "action": "approval.requested",
                "targetType": "approval",
                "targetId": "APR-502",
                "message": "Store Ops approval APR-502 was requested for ISS-1021.",
                "metadata": {"issueId": "ISS-1021"},
            },
            {
                "id": "AUD-OPS-7002",
                "occurredAt": "2026-07-05T06:24:00.000Z",
                "actorRoleId": "opsLead",
                "actorName": "ForecastOps",
                "category": "workflow",
                "action": "issue.created",
                "targetType": "issue",
                "targetId": "ISS-1024",
                "message": "ISS-1024 created from payment, review, cleaning, and four-light evidence.",
                "metadata": {"issueId": "ISS-1024", "light": "operations", "lightStatus": "red"},
            },
        ],
        "attachments": [
            {
                "id": "ATT-1024-PHOTO",
                "issueId": "ISS-1024",
                "tenantId": "tenant-a",
                "filename": "site_inspection_photo_01.jpg",
                "fileType": "image/jpeg",
                "sizeBytes": 245760,
                "classification": "site_photo",
                "sensitivityLevel": "controlled",
                "uploadedBy": "opsLead",
                "uploadedAt": "2026-07-05T06:30:00.000Z",
                "storageUri": "store-ops/attachments/ISS-1024/ATT-1024-PHOTO.jpg",
                "contentBase64": "aW1hZ2UtYnl0ZXMtcGxhY2Vob2xkZXI=",
            },
            {
                "id": "ATT-1024-LEASE",
                "issueId": "ISS-1024",
                "tenantId": "tenant-a",
                "filename": "store_lease_agreement_scan.pdf",
                "fileType": "application/pdf",
                "sizeBytes": 1048576,
                "classification": "lease_scan",
                "sensitivityLevel": "controlled",
                "uploadedBy": "opsLead",
                "uploadedAt": "2026-07-05T06:35:00.000Z",
                "storageUri": "store-ops/attachments/ISS-1024/ATT-1024-LEASE.pdf",
                "contentBase64": "cGRmLWJ5dGVzLXBsYWNlaG9sZGVy",
            },
            {
                "id": "ATT-1021-DIAG",
                "issueId": "ISS-1021",
                "tenantId": "tenant-a",
                "filename": "hvac_diagnostic_log.txt",
                "fileType": "text/plain",
                "sizeBytes": 4096,
                "classification": "general",
                "sensitivityLevel": "public",
                "uploadedBy": "facilitiesLead",
                "uploadedAt": "2026-07-05T05:00:00.000Z",
                "storageUri": "store-ops/attachments/ISS-1021/ATT-1021-DIAG.txt",
                "contentBase64": "ZGlhZ25vc3RpYy1sb2ctY29udGVudA==",
            },
        ],
        "nextAuditOrdinal": 7003,
    }


def _tenant_partition(tenant_id: str) -> str:
    return hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()


class InMemoryStoreOpsRepository:
    """Single-tenant demo repository; never live, so never tenant-partitioned."""

    def __init__(self, initial_state: Mapping[str, Any] | None = None) -> None:
        self._state = _clone(initial_state or _seed_state())
        self._idempotency_results: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    @property
    def is_live(self) -> bool:
        return False

    def for_tenant(self, tenant_id: str) -> InMemoryStoreOpsRepository:
        return self

    def get_state(self) -> dict[str, Any]:
        return _clone(self._state)

    def save_state(self, state: Mapping[str, Any]) -> None:
        self._state = _clone(state)

    def update_state(self, mutate: Callable[[dict[str, Any]], _T]) -> _T:
        with self._lock:
            state = self.get_state()
            result = mutate(state)
            self.save_state(state)
            return result

    def get_idempotency_result(self, key: str) -> dict[str, Any] | None:
        result = self._idempotency_results.get(key)
        return None if result is None else _clone(result)

    def save_idempotency_result(self, key: str, result: Mapping[str, Any]) -> None:
        self._idempotency_results[key] = _clone(result)


class UnavailableStoreOpsRepository:
    """Fail-closed repository used when production wiring is incomplete."""

    def __init__(
        self,
        message: str = "Store Ops production routes require a PostgreSQL repository",
    ) -> None:
        self._message = message

    @property
    def is_live(self) -> bool:
        return False

    def for_tenant(self, tenant_id: str) -> UnavailableStoreOpsRepository:
        return self

    def _raise(self) -> NoReturn:
        raise StoreOpsLiveDataUnavailable(self._message)

    def get_state(self) -> dict[str, Any]:
        self._raise()

    def save_state(self, state: Mapping[str, Any]) -> None:
        self._raise()

    def update_state(self, mutate: Callable[[dict[str, Any]], _T]) -> _T:
        self._raise()

    def get_idempotency_result(self, key: str) -> dict[str, Any] | None:
        self._raise()

    def save_idempotency_result(self, key: str, result: Mapping[str, Any]) -> None:
        self._raise()


class DurableStoreOpsRepository:
    """Store Ops state in the shared document store, partitioned per tenant.

    A live (PostgreSQL) repository only serves a tenant-scoped instance from
    :meth:`for_tenant`: each tenant's state, idempotency results and audit trail
    live under their own opaque collection, so one tenant can neither read nor
    overwrite another's. The unscoped instance is only a factory on PostgreSQL
    and fails closed if used directly.

    Every write is a versioned compare-and-swap on the state document, so a
    write computed from a stale read is retried against the fresh state instead
    of silently replacing it (operator lifecycle writes and the recurring
    materializer can interleave freely).
    """

    def __init__(self, store: Any, *, tenant_id: str | None = None) -> None:
        self._store = store
        tenant = None if tenant_id is None else str(tenant_id).strip()
        if tenant_id is not None and not tenant:
            raise StoreOpsLiveDataUnavailable("Store Ops tenant scope must not be blank")
        bound_tenant = getattr(store, "tenant_id", None)
        self._store_tenant_id = None if bound_tenant is None else str(bound_tenant).strip()
        if bound_tenant is not None and not self._store_tenant_id:
            raise StoreOpsLiveDataUnavailable("Store Ops document-store tenant scope must not be blank")
        if self._store_tenant_id is not None and tenant not in (None, self._store_tenant_id):
            raise StoreOpsLiveDataUnavailable("Store Ops repository and document-store tenant scopes differ")
        self._tenant_id = self._store_tenant_id if self._store_tenant_id is not None else tenant

    @property
    def is_live(self) -> bool:
        engine = getattr(self._store, "engine", None)
        return str(getattr(engine, "dialect", "")).strip().lower() == "postgresql"

    @property
    def tenant_id(self) -> str | None:
        return self._tenant_id

    def for_tenant(self, tenant_id: str) -> DurableStoreOpsRepository:
        if self._tenant_id is not None and str(tenant_id).strip() != self._tenant_id:
            raise StoreOpsLiveDataUnavailable("Store Ops repository belongs to another tenant")
        return DurableStoreOpsRepository(self._store, tenant_id=tenant_id)

    def _collection(self, collection: str) -> str:
        if self._tenant_id is None or self._store_tenant_id is not None:
            return collection
        return f"{collection}.tenant.{_tenant_partition(self._tenant_id)}"

    def _require_scope(self) -> None:
        if self.is_live and self._tenant_id is None:
            raise StoreOpsLiveDataUnavailable(
                "Store Ops production state requires an authenticated tenant scope"
            )

    def read_versioned_state(self) -> tuple[dict[str, Any] | None, int | None]:
        """``(state, version)`` as persisted; ``(None, None)`` if never written.

        Neither seeds nor rejects fixture data -- the materializer, the one
        writer allowed to create the production document, decides. A read
        failure still raises :class:`StoreOpsLiveDataUnavailable`.
        """
        self._require_scope()
        collection = self._collection(_STORE_OPS_STATE_COLLECTION)
        try:
            get_versioned = getattr(self._store, "get_versioned", None)
            if get_versioned is not None:
                row = get_versioned(collection, _STORE_OPS_STATE_DOC_ID)
            else:
                state = self._store.get(collection, _STORE_OPS_STATE_DOC_ID)
                row = None if state is None else (state, 0)
        except Exception as exc:
            raise StoreOpsLiveDataUnavailable(
                f"Store Ops repository read failed: {type(exc).__name__}: {exc}"
            ) from exc
        if row is None:
            return None, None
        state, version = row
        return _clone(state), int(version)

    def compare_and_save_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_version: int | None,
    ) -> bool:
        """Persist ``state`` only if the document is still at ``expected_version``.

        ``expected_version=None`` creates the document only if it is absent.
        Returns ``False`` when another writer changed it first.
        """
        self._require_scope()
        if self.is_live and _contains_fixture_signature(state):
            raise StoreOpsLiveDataUnavailable(
                "Store Ops production writes cannot persist canonical fixture data"
            )
        if self.is_live:
            _validate_live_store_ops_state(state)
        collection = self._collection(_STORE_OPS_STATE_COLLECTION)
        compare_and_put = getattr(self._store, "compare_and_put", None)
        if compare_and_put is None:
            if self.is_live:
                raise StoreOpsLiveDataUnavailable(
                    "Store Ops production writes require a compare-and-swap document store"
                )
            self._put(collection, _STORE_OPS_STATE_DOC_ID, state)
            return True
        try:
            version = compare_and_put(
                collection,
                _STORE_OPS_STATE_DOC_ID,
                _clone(state),
                expected_version=expected_version,
            )
        except Exception as exc:
            raise StoreOpsLiveDataUnavailable(
                f"Store Ops repository write failed: {type(exc).__name__}: {exc}"
            ) from exc
        return version is not None

    def _validated(self, state: dict[str, Any] | None) -> dict[str, Any] | None:
        if state is None and self.is_live:
            raise StoreOpsLiveDataUnavailable(
                "Store Ops production state has not been materialized"
            )
        if state is not None and self.is_live and _contains_fixture_signature(state):
            raise StoreOpsLiveDataUnavailable(
                "Store Ops production state contains canonical fixture identifiers"
            )
        if state is not None and self.is_live:
            _validate_live_store_ops_state(state)
        return state

    def get_state(self) -> dict[str, Any]:
        state, _version = self.read_versioned_state()
        if self._validated(state) is None:
            state = _seed_state()
            self.compare_and_save_state(state, expected_version=None)
        return state

    def update_state(self, mutate: Callable[[dict[str, Any]], _T]) -> _T:
        """Apply ``mutate`` to the current state and save it atomically.

        On a lost race the state is re-read and ``mutate`` re-applied, so it
        must only touch the state it is given (side effects belong after the
        call). Gives up with :class:`StoreOpsConcurrentWriteConflict` after
        ``_STORE_OPS_WRITE_ATTEMPTS`` lost races, having saved nothing.
        """
        for _attempt in range(_STORE_OPS_WRITE_ATTEMPTS):
            state, version = self.read_versioned_state()
            if self._validated(state) is None:
                self.compare_and_save_state(_seed_state(), expected_version=None)
                continue
            assert state is not None
            result = mutate(state)
            if self.compare_and_save_state(state, expected_version=version):
                return result
        raise StoreOpsConcurrentWriteConflict(
            "Store Ops state changed concurrently; the write was not applied, retry"
        )

    def save_state(self, state: Mapping[str, Any]) -> None:
        """Replace the whole state (last writer wins) while still bumping its version."""
        for _attempt in range(_STORE_OPS_WRITE_ATTEMPTS):
            _current, version = self.read_versioned_state()
            if self.compare_and_save_state(state, expected_version=version):
                return
        raise StoreOpsConcurrentWriteConflict(
            "Store Ops state changed concurrently; the write was not applied, retry"
        )

    def _put(self, collection: str, doc_id: str, value: Mapping[str, Any]) -> None:
        try:
            self._store.put(collection, doc_id, _clone(value))
        except Exception as exc:
            raise StoreOpsLiveDataUnavailable(
                f"Store Ops repository write failed: {type(exc).__name__}: {exc}"
            ) from exc

    @staticmethod
    def contains_fixture_signature(state: Mapping[str, Any]) -> bool:
        return _contains_fixture_signature(state)

    def get_idempotency_result(self, key: str) -> dict[str, Any] | None:
        self._require_scope()
        try:
            result = self._store.get(self._collection(_STORE_OPS_IDEMPOTENCY_COLLECTION), key)
        except Exception as exc:
            raise StoreOpsLiveDataUnavailable(
                f"Store Ops idempotency read failed: {type(exc).__name__}: {exc}"
            ) from exc
        return None if result is None else _clone(result)

    def save_idempotency_result(self, key: str, result: Mapping[str, Any]) -> None:
        self._require_scope()
        try:
            self._store.put(
                self._collection(_STORE_OPS_IDEMPOTENCY_COLLECTION),
                key,
                _clone(result),
            )
        except Exception as exc:
            raise StoreOpsLiveDataUnavailable(
                f"Store Ops idempotency write failed: {type(exc).__name__}: {exc}"
            ) from exc


_CAMERA_TEXT_METADATA = (
    "id", "issueId", "kind", "title", "sourceLabel", "summary", "polarity", "occurredAt",
    "purpose", "cameraLocation", "timeWindow", "purposeRecordedAt", "unlockedAt",
)


def _camera_metadata_only(item: Mapping[str, Any]) -> dict[str, Any]:
    """Read existing metadata; no current media-content authority is bound here."""
    result = {key: value for key in _CAMERA_TEXT_METADATA
              if isinstance((value := item.get(key)), str)}
    confidence = item.get("confidence")
    if confidence is None or type(confidence) in (int, float) and math.isfinite(confidence):
        result["confidence"] = confidence
    retention = item.get("retentionHours")
    if type(retention) is int and 1 <= retention <= 72:
        result["retentionHours"] = retention
    reason = item.get("lockedReason")
    result["lockedReason"] = reason if isinstance(reason, str) and reason.strip() else (
        "Camera content authorization is unavailable; a recorded purpose is not an access grant."
    )
    return result


def _camera_response_metadata(result: Mapping[str, Any]) -> dict[str, Any]:
    """Keep a legacy receipt readable without reusing its media-access claims."""
    response = _clone(result)
    if isinstance(response.get("evidence"), list):
        response["evidence"] = [
            _camera_metadata_only(item)
            if isinstance(item, Mapping) and item.get("kind") == "camera" else item
            for item in response["evidence"]
        ]
    item = response.get("evidenceItem")
    if isinstance(item, Mapping) and item.get("kind") == "camera":
        response["evidenceItem"] = _camera_metadata_only(item)
    return response


class StoreOpsService:
    def __init__(
        self,
        repository: StoreOpsRepository | None = None,
        *,
        audit_log: InMemoryAuditLog | None = None,
        require_live_data: bool = False,
        actor_subject_id: str | None = None,
        forecastops_repository: Any = None,
        tenant_id: str | None = None,
    ) -> None:
        if require_live_data and (
            repository is None or not bool(getattr(repository, "is_live", False))
        ):
            self._repository = UnavailableStoreOpsRepository()
        else:
            self._repository = repository or InMemoryStoreOpsRepository()
        self._audit_log = audit_log or InMemoryAuditLog()
        self._actor_subject_id = actor_subject_id
        self._require_live_data = require_live_data
        self._forecastops_repository = forecastops_repository
        self._tenant_id = tenant_id

    def _update_state(self, mutate: Callable[[dict[str, Any]], _T]) -> _T:
        """Read-modify-write the state through the repository's atomic update."""
        update_state = getattr(self._repository, "update_state", None)
        if update_state is not None:
            return update_state(mutate)
        state = self._repository.get_state()
        result = mutate(state)
        self._repository.save_state(state)
        return result

    def snapshot(
        self,
        *,
        query: str | None = None,
        statuses: Iterable[str] = (),
        sources: Iterable[str] = (),
        severities: Iterable[str] = (),
        mine_only: bool = False,
        role_id: str = "opsLead",
        light: str | None = None,
        light_status: str | None = None,
    ) -> dict[str, Any]:
        state = self._repository.get_state()
        if self._require_live_data:
            alerts_by_store = None
            if self._forecastops_repository is not None and self._tenant_id:
                _validate_live_store_ops_state(state)
                alerts_by_store = {}
                for store in state["stores"]:
                    store_id = str(store["id"])
                    try:
                        alerts_by_store[store_id] = self._forecastops_repository.list_alerts_by_store(
                            self._tenant_id, store_id,
                        )
                    except Exception:
                        # Optional health is isolated from the native issue
                        # workflow. Do not expose exception/connection details.
                        alerts_by_store[store_id] = None
            state = project_store_ops_health(
                state, alerts_by_store=alerts_by_store, tenant_id=self._tenant_id,
            )
        stores = state["stores"]
        issues = self._filter_issues(
            state,
            query=query,
            statuses=statuses,
            sources=sources,
            severities=severities,
            mine_only=mine_only,
            role_id=role_id,
            light=light,
            light_status=light_status,
        )
        result = {
            "stores": stores,
            "issues": issues,
            "evidence": [
                _camera_metadata_only(item) if item.get("kind") == "camera" else _clone(item)
                for item in state["evidence"]
            ] if self._require_live_data or self._repository.is_live else state["evidence"],
            "auditEvents": _sorted_audit_events(state),
            # Read-time view kept beside, never inside, the persisted issue rows.
            "commandLedger": _command_ledgers(state["issues"]),
            "fourLightSummary": _four_light_summary(stores=stores, issues=state["issues"]),
            "count": len(issues),
            "filters": {
                "query": query or "",
                "statuses": list(statuses),
                "sources": list(sources),
                "severities": list(severities),
                "mineOnly": mine_only,
                "roleId": role_id,
                "light": light,
                "lightStatus": light_status,
            },
        }
        if self._require_live_data:
            result["healthAvailability"] = _health_availability(stores)
        return result

    def get_issue(self, issue_id: str) -> dict[str, Any]:
        state = self._repository.get_state()
        return _clone(_find_issue(state, issue_id))

    def issue_evidence(self, issue_id: str) -> dict[str, Any]:
        state = self._repository.get_state()
        issue = _find_issue(state, issue_id)
        evidence = [item for item in state["evidence"] if item["id"] in issue["evidenceIds"]]
        return {"issue": _clone(issue), "commands": _command_ledger(issue, now=datetime.now(UTC)), "evidence": [
            _camera_metadata_only(item) if item.get("kind") == "camera" else _clone(item)
            for item in evidence
        ] if self._require_live_data or self._repository.is_live else _clone(evidence)}

    def list_attachments(
        self,
        issue_id: str,
        masking_profile: str = "masked",
        user_roles: Iterable[str] | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        state = self._repository.get_state()
        _find_issue(state, issue_id)
        raw_attachments = state.get("attachments", [])
        result = []
        for att in raw_attachments:
            if att.get("issueId") == issue_id:
                if tenant_id and att.get("tenantId") and att.get("tenantId") != tenant_id:
                    continue
                result.append(mask_attachment(att, masking_profile=masking_profile, user_roles=user_roles))
        return result

    def get_attachment(
        self,
        issue_id: str,
        attachment_id: str,
        masking_profile: str = "masked",
        user_roles: Iterable[str] | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        state = self._repository.get_state()
        _find_issue(state, issue_id)
        for att in state.get("attachments", []):
            if att.get("issueId") == issue_id and att.get("id") == attachment_id:
                if tenant_id and att.get("tenantId") and att.get("tenantId") != tenant_id:
                    raise StoreOpsNotFound(f"attachment not found for tenant: {attachment_id}")
                if _attachment_content_integrity(att) == "mismatch":
                    raise StoreOpsLiveDataUnavailable(
                        f"attachment content does not match its recorded SHA-256: {attachment_id}"
                    )
                return mask_attachment(att, masking_profile=masking_profile, user_roles=user_roles)
        raise StoreOpsNotFound(f"attachment not found: {attachment_id}")

    def add_attachment(
        self,
        *,
        issue_id: str,
        payload: Mapping[str, Any],
        actor_role_id: str = "opsLead",
        actor_name: str | None = None,
        tenant_id: str = "tenant-a",
        correlation_id: str = "",
    ) -> dict[str, Any]:
        def mutate(state: dict[str, Any]) -> dict[str, Any]:
            _find_issue(state, issue_id)
            filename = str(payload.get("filename", "")).strip()
            if not filename:
                raise StoreOpsPolicyError("attachment filename is required")

            existing = [a for a in state.get("attachments", []) if a.get("issueId") == issue_id]
            taken_ids = {str(a.get("id")) for a in state.get("attachments", [])}
            ordinal = len(existing) + 1
            # A deleted attachment must not hand its id (and so its readback)
            # to a later upload.
            while f"ATT-{issue_id.split('-')[-1]}-{ordinal:02d}" in taken_ids:
                ordinal += 1
            att_id = f"ATT-{issue_id.split('-')[-1]}-{ordinal:02d}"
            file_type = str(payload.get("fileType", "application/octet-stream"))
            classification = str(payload.get("classification", "site_photo"))
            sensitivity = str(payload.get("sensitivityLevel", "controlled"))
            content_b64 = payload.get("contentBase64") or None
            content_sha256 = None
            if content_b64:
                content = _decode_attachment_content(content_b64)
                size_bytes = len(content)
                content_sha256 = hashlib.sha256(content).hexdigest()
            else:
                size_bytes = int(payload.get("sizeBytes", 1024))

            attachment_record = {
                "id": att_id,
                "issueId": issue_id,
                "tenantId": tenant_id,
                "filename": filename,
                "fileType": file_type,
                "sizeBytes": size_bytes,
                "classification": classification,
                "sensitivityLevel": sensitivity,
                "uploadedBy": actor_name or actor_role_id,
                "uploadedAt": _now_iso(),
                "storageUri": f"store-ops/attachments/{issue_id}/{att_id}-{filename}",
                "contentBase64": content_b64,
                "contentSha256": content_sha256,
            }
            if "attachments" not in state:
                state["attachments"] = []
            state["attachments"].append(attachment_record)

            _append_audit_event(
                state,
                actor_role_id=actor_role_id,
                actor_name=actor_name or actor_role_id,
                action="attachment.uploaded",
                category="attachment",
                message=f"Attachment {att_id} ({filename}) uploaded to issue {issue_id}.",
                metadata={
                    "issueId": issue_id,
                    "attachmentId": att_id,
                    "classification": classification,
                    "sensitivityLevel": sensitivity,
                    "filename": filename,
                    "sizeBytes": size_bytes,
                    "contentSha256": content_sha256,
                },
            )
            return attachment_record

        return mask_attachment(self._update_state(mutate), masking_profile="masked")

    def download_attachment(
        self,
        issue_id: str,
        attachment_id: str,
        masking_profile: str = "masked",
        user_roles: Iterable[str] | None = None,
        tenant_id: str | None = None,
        actor_role_id: str | None = None,
        actor_name: str | None = None,
    ) -> dict[str, Any]:
        att = self.get_attachment(
            issue_id=issue_id,
            attachment_id=attachment_id,
            masking_profile=masking_profile,
            user_roles=user_roles,
            tenant_id=tenant_id,
        )

        def mutate(state: dict[str, Any]) -> None:
            roles_list = list(user_roles or ["opsLead"])
            _append_audit_event(
                state,
                actor_role_id=actor_role_id or (roles_list[0] if roles_list else "opsLead"),
                actor_name=actor_name or (roles_list[0] if roles_list else "Operator"),
                action="attachment.downloaded",
                category="attachment",
                message=f"Attachment {attachment_id} downloaded for issue {issue_id} (masked={att.get('masked')}).",
                metadata={
                    "issueId": issue_id,
                    "attachmentId": attachment_id,
                    "masked": att.get("masked"),
                },
            )

        self._update_state(mutate)
        return att

    def delete_attachment(
        self,
        *,
        issue_id: str,
        attachment_id: str,
        actor_role_id: str = "opsLead",
        actor_name: str | None = None,
        tenant_id: str = "tenant-a",
        correlation_id: str = "",
    ) -> dict[str, Any]:
        def mutate(state: dict[str, Any]) -> None:
            _find_issue(state, issue_id)
            attachments = state.get("attachments", [])
            found_idx = -1
            for idx, att in enumerate(attachments):
                if att.get("issueId") == issue_id and att.get("id") == attachment_id:
                    if tenant_id and att.get("tenantId") and att.get("tenantId") != tenant_id:
                        raise StoreOpsNotFound(f"attachment not found for tenant: {attachment_id}")
                    found_idx = idx
                    break
            if found_idx == -1:
                raise StoreOpsNotFound(f"attachment not found: {attachment_id}")
            issue = _find_issue(state, issue_id)
            if any(
                ref.get("id") == attachment_id
                for record in issue.get("commandResults", [])
                for ref in record.get("attachments", [])
            ):
                raise StoreOpsConflict(
                    f"attachment {attachment_id} is evidence of a recorded command result"
                )

            attachments.pop(found_idx)
            _append_audit_event(
                state,
                actor_role_id=actor_role_id,
                actor_name=actor_name or actor_role_id,
                action="attachment.deleted",
                category="attachment",
                message=f"Attachment {attachment_id} deleted from issue {issue_id}.",
                metadata={
                    "issueId": issue_id,
                    "attachmentId": attachment_id,
                },
            )

        self._update_state(mutate)
        return {"success": True, "deletedAttachmentId": attachment_id}

    def transition_issue(
        self,
        *,
        issue_id: str,
        action_type: str,
        payload: Mapping[str, Any],
        correlation_id: str,
        idempotency_key: str | None = None,
        actor_role_id: str = "opsLead",
        actor_name: str = "Operator",
    ) -> dict[str, Any]:
        if idempotency_key:
            replay = self._repository.get_idempotency_result(idempotency_key)
            if replay is not None:
                replay["idempotentReplay"] = True
                return replay

        def mutate(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], AuditEvent]:
            issue = _find_issue(state, issue_id)
            previous_status = issue["status"]
            normalized_action = _normalize_action(action_type)
            source_updated_at = issue["updatedAt"]
            review_submission = None
            workflow_submission = None
            command_result = None

            if normalized_action == "triage":
                workflow_submission = self._apply_triage(issue, payload)
            elif normalized_action == "assign":
                workflow_submission = self._apply_assign(issue, payload)
            elif normalized_action == "actions":
                workflow_submission = self._apply_action(issue, payload)
            elif normalized_action == "field-report":
                workflow_submission = self._apply_field_report(issue, payload)
            elif normalized_action == "outcome":
                review_submission = self._apply_outcome(issue, payload)
            elif normalized_action == "escalate":
                workflow_submission = self._apply_escalation(issue, payload)
            elif normalized_action == "reply-review":
                review_submission = self._apply_reply_review(issue, payload)
            elif normalized_action == "transfer":
                workflow_submission = self._apply_transfer(issue, payload)
            elif normalized_action == "command-result":
                command_result = self._apply_command_result(state, issue, payload)
            else:
                raise StoreOpsNotFound(f"unknown Store Ops action: {action_type}")

            issue["updatedAt"] = _now_iso()
            audit_metadata: dict[str, Any] = {
                "issueId": issue_id,
                "previousStatus": previous_status,
                "status": issue["status"],
                "actionType": normalized_action,
                "idempotencyKey": idempotency_key,
            }
            message = f"{issue_id} {normalized_action} moved {previous_status} -> {issue['status']}."
            if command_result is not None:
                submission, command, deadline, attachment_refs = command_result
                audit_metadata.update({
                    "commandId": submission.commandId,
                    "commandActionType": command["submission"]["actionType"],
                    "resultStatus": submission.resultStatus,
                    "executionConfirmed": submission.resultStatus == "succeeded",
                    "upstreamReference": submission.upstreamReference,
                    "attachmentIds": [ref["id"] for ref in attachment_refs],
                })
                message = (
                    f"{issue_id} upstream result for command {submission.commandId}: "
                    f"{submission.resultStatus}"
                    + ("" if submission.resultStatus == "succeeded" else " (execution not confirmed)")
                    + f"; issue {previous_status} -> {issue['status']}."
                )
            audit = _append_audit_event(
                state,
                action=f"issue.{normalized_action}",
                actor_role_id=actor_role_id,
                actor_name=actor_name,
                category="workflow",
                message=message,
                metadata=audit_metadata,
            )
            shared_audit = AuditEvent(
                event_type="operator.store_ops.issue_transition",
                actor=self._actor_subject_id or actor_name,
                action=normalized_action,
                resource=f"operator/store-ops/issues/{issue_id}",
                outcome="accepted",
                correlation_id=correlation_id,
                metadata=audit["metadata"],
            )
            if review_submission is not None:
                self._append_submission_record(
                    state, issue, audit, shared_audit,
                    record_type=OutcomeReviewRecord if normalized_action == "outcome" else ReplyReviewRecord,
                    history_key="outcomeReviews" if normalized_action == "outcome" else "replyReviews",
                    submission=review_submission, source_updated_at=source_updated_at,
                    actor_name=actor_name, actor_role_id=actor_role_id, correlation_id=correlation_id,
                )
            elif workflow_submission is not None:
                self._append_submission_record(
                    state, issue, audit, shared_audit,
                    record_type=WORKFLOW_RECORD_TYPES[normalized_action], history_key="workflowRecords",
                    submission=workflow_submission, source_updated_at=source_updated_at,
                    actor_name=actor_name, actor_role_id=actor_role_id, correlation_id=correlation_id,
                )
            elif command_result is not None:
                submission, command, deadline, attachment_refs = command_result
                received_at = datetime.fromisoformat(issue["updatedAt"])
                self._append_submission_record(
                    state, issue, audit, shared_audit,
                    record_type=CommandResultRecord, history_key="commandResults",
                    submission=submission, source_updated_at=source_updated_at,
                    actor_name=actor_name, actor_role_id=actor_role_id, correlation_id=correlation_id,
                    extra_fields={
                        "commandId": submission.commandId,
                        "commandActionType": command["submission"]["actionType"],
                        "resultDeadlineAt": deadline.isoformat(),
                        "receivedAfterDeadline": received_at > deadline,
                        "executionConfirmed": submission.resultStatus == "succeeded",
                        "attachments": attachment_refs,
                    },
                    hash_key="commandResultHash",
                )
            return _clone(issue), _clone(audit), shared_audit

        try:
            issue, audit, shared_audit = self._update_state(mutate)
        except _CommandResultReplay as replay:
            # The same upstream reply was already backfilled: nothing is
            # written and nothing is executed again.
            state = self._repository.get_state()
            issue = _find_issue(state, issue_id)
            original_audit = next(
                row for row in state["auditEvents"] if row["id"] == replay.record["workflowAuditId"]
            )
            result = self.snapshot()
            result.update({
                "issue": self.get_issue(issue_id),
                "auditEvent": _clone(original_audit),
                "commandResult": _clone(replay.record),
                "idempotentReplay": True,
            })
            return result
        self._audit_log.record(shared_audit)

        result = self.snapshot()
        result.update(
            {
                "issue": _clone(issue),
                "auditEvent": _clone(audit),
                "idempotentReplay": False,
            }
        )
        if _normalize_action(action_type) == "command-result":
            result["commandResult"] = _clone(issue["commandResults"][-1])
        if idempotency_key:
            self._repository.save_idempotency_result(idempotency_key, result)
        return result

    def _append_submission_record(
        self, state: Mapping[str, Any], issue: MutableMapping[str, Any],
        audit: dict[str, Any], shared_audit: AuditEvent, *, record_type: Any,
        history_key: str, submission: Any, source_updated_at: str,
        actor_name: str, actor_role_id: str, correlation_id: str,
        extra_fields: Mapping[str, Any] | None = None, hash_key: str = "reviewRecordHash",
    ) -> None:
        history = issue.get(history_key, [])
        if not isinstance(history, list):
            raise StoreOpsLiveDataUnavailable("Store Ops review history is invalid")
        evidence_ids = issue.get("evidenceIds")
        if (
            not isinstance(evidence_ids, list)
            or not all(isinstance(key, str) for key in evidence_ids)
            or not set(evidence_ids).issubset({row["id"] for row in state["evidence"]})
            or not isinstance(source_updated_at, str)
        ):
            raise StoreOpsLiveDataUnavailable("Store Ops review source is unavailable")
        try:
            record = record_type(
                id=audit["id"], issueId=issue["id"], storeId=issue["storeId"],
                actorSubjectId=self._actor_subject_id, actorName=actor_name,
                actorRoleId=actor_role_id,
                actorEvidence="authenticated_principal" if self._actor_subject_id else "caller_supplied",
                recordedAt=issue["updatedAt"], correlationId=correlation_id,
                workflowAuditId=audit["id"], auditEventId=shared_audit.event_id,
                sourceIssueUpdatedAt=source_updated_at, evidenceIds=evidence_ids,
                submission=submission, **dict(extra_fields or {}),
            ).model_dump(mode="json")
        except ValidationError as exc:
            raise StoreOpsLiveDataUnavailable("Store Ops review source is invalid") from exc
        issue[history_key] = [*history, record]
        audit["metadata"].update({
            "workflowAuditId": audit["id"],
            hash_key: _record_digest(record),
        })

    def record_camera_purpose(
        self,
        *,
        issue_id: str,
        payload: Mapping[str, Any],
        correlation_id: str,
        idempotency_key: str | None = None,
        actor_role_id: str = "opsLead",
        actor_name: str = "Operator",
    ) -> dict[str, Any]:
        if idempotency_key:
            replay = self._repository.get_idempotency_result(idempotency_key)
            if replay is not None:
                replay["idempotentReplay"] = True
                return (
                    _camera_response_metadata(replay)
                    if self._require_live_data or self._repository.is_live else replay
                )

        def mutate(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], AuditEvent]:
            issue = _find_issue(state, issue_id)
            camera_evidence = _find_camera_evidence(state, issue)
            source_updated_at = issue["updatedAt"]
            submission = _review_submission(CameraPurposeSubmission, issue, payload)
            validated_payload = submission.model_dump(exclude_none=True)
            _validate_camera_purpose(validated_payload)

            camera_evidence["purpose"] = str(validated_payload.get("purpose", "")).strip()
            camera_evidence["cameraLocation"] = str(validated_payload.get("cameraLocation", "")).strip()
            camera_evidence["timeWindow"] = str(validated_payload.get("timeWindow", "")).strip()
            camera_evidence["retentionHours"] = int(validated_payload.get("retentionHours") or 24)
            if self._require_live_data or self._repository.is_live:
                camera_evidence["purposeRecordedAt"] = _now_iso()
                camera_evidence["lockedReason"] = camera_evidence.get("lockedReason") or (
                    "Camera content authorization is unavailable; a recorded purpose is not an access grant."
                )
                camera_evidence["summary"] = "Camera evidence purpose recorded; media content is not authorized."
            else:
                # Preserve the original explicit local/POC illustration.
                camera_evidence.pop("lockedReason", None)
                camera_evidence["unlockedAt"] = _now_iso()
                camera_evidence["summary"] = (
                    "Camera evidence unlocked for a recorded, audit-scoped purpose."
                )
            issue["updatedAt"] = _now_iso()

            audit = _append_audit_event(
                state,
                action="evidence.camera_purpose.recorded",
                actor_role_id=actor_role_id,
                actor_name=actor_name,
                category="evidence",
                message=f"{issue_id} camera evidence purpose recorded before access.",
                metadata={
                    "issueId": issue_id,
                    "evidenceId": camera_evidence["id"],
                    "purpose": camera_evidence["purpose"],
                    "cameraLocation": camera_evidence["cameraLocation"],
                    "timeWindow": camera_evidence["timeWindow"],
                    "retentionHours": camera_evidence["retentionHours"],
                    "idempotencyKey": idempotency_key,
                },
            )
            shared_audit = AuditEvent(
                event_type="operator.store_ops.camera_purpose",
                actor=self._actor_subject_id or actor_name,
                action="record_camera_purpose",
                resource=f"operator/store-ops/issues/{issue_id}/evidence/{camera_evidence['id']}",
                outcome="accepted",
                correlation_id=correlation_id,
                metadata=audit["metadata"],
            )
            self._append_submission_record(
                state, issue, audit, shared_audit,
                record_type=WORKFLOW_RECORD_TYPES["camera-purpose"], history_key="workflowRecords",
                submission=submission, source_updated_at=source_updated_at,
                actor_name=actor_name, actor_role_id=actor_role_id, correlation_id=correlation_id,
            )
            return _clone(issue), _clone(camera_evidence), _clone(audit), shared_audit

        issue, camera_evidence, audit, shared_audit = self._update_state(mutate)
        self._audit_log.record(shared_audit)

        result = self.snapshot()
        result.update(
            {
                "issue": _clone(issue),
                "evidenceItem": _camera_metadata_only(camera_evidence)
                    if self._require_live_data or self._repository.is_live else _clone(camera_evidence),
                "auditEvent": _clone(audit),
                "idempotentReplay": False,
            }
        )
        if idempotency_key:
            self._repository.save_idempotency_result(idempotency_key, result)
        return result

    def _apply_triage(self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]) -> TriageSubmission:
        _require_status(issue, {"new", "waitingevidence"}, "triage")
        submission = _review_submission(TriageSubmission, issue, payload)
        payload = submission.model_dump(exclude_none=True)
        severity = payload.get("severity")
        if isinstance(severity, str) and severity in _ISSUE_SEVERITIES:
            issue["severity"] = severity
        decision = payload.get("decision")
        need_evidence = bool(payload.get("needEvidence")) or decision == "needEvidence"
        issue["status"] = "waitingevidence" if need_evidence else "triaged"
        return submission

    def _apply_assign(self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]) -> AssignSubmission:
        _require_status(issue, {"triaged"}, "assign")
        submission = _review_submission(AssignSubmission, issue, payload)
        payload = submission.model_dump(exclude_none=True)
        owner_role_id = str(payload.get("ownerRoleId") or issue["ownerRoleId"])
        owner_name = str(payload.get("ownerName") or issue["ownerName"]).strip()
        sla_due_at = str(payload.get("slaDueAt") or issue["slaDueAt"]).strip()
        issue["ownerRoleId"] = owner_role_id
        issue["ownerName"] = owner_name or issue["ownerName"]
        issue["slaDueAt"] = sla_due_at or issue["slaDueAt"]
        issue["status"] = "assigned"
        return submission

    def _apply_action(self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]) -> ActionSubmission:
        _require_status(issue, {"assigned"}, "actions")
        submission = _review_submission(ActionSubmission, issue, payload)
        payload = submission.model_dump(exclude_none=True)
        issue["status"] = (
            "waitingapproval" if bool(payload.get("requiresApproval")) else "inprogress"
        )
        return submission

    def _apply_field_report(
        self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]
    ) -> FieldReportSubmission:
        _require_status(issue, {"inprogress", "executed"}, "field-report")
        submission = _review_submission(FieldReportSubmission, issue, payload)
        payload = submission.model_dump(exclude_none=True)
        checklist_status = payload.get("checklistStatus")
        issue["status"] = "waitingevidence" if checklist_status == "blocked" else "observing"
        return submission

    def _apply_outcome(
        self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]
    ) -> OutcomeSubmission:
        _require_status(issue, {"observing", "outcomeready"}, "outcome")
        submission = _review_submission(OutcomeSubmission, issue, payload)
        outcome = submission.outcome
        close_issue = submission.closeIssue
        if outcome == "effective" and close_issue:
            issue["status"] = "closed"
        elif outcome in {"ineffective", "inconclusive"}:
            issue["status"] = "escalated"
        else:
            issue["status"] = "outcomeready"
        return submission

    def _apply_escalation(
        self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]
    ) -> EscalationSubmission:
        if issue["status"] == "closed":
            raise StoreOpsConflict("closed issues cannot be escalated")
        submission = _review_submission(EscalationSubmission, issue, payload)
        issue["status"] = "escalated"
        # A routing intent is not an actual Growth entity identifier. Preserve
        # any previously recorded relationship until a real producer changes it.
        if issue.get("relatedGrowthId") == "growth":
            issue.pop("relatedGrowthId")  # Remove the old handler's known fabricated sentinel.
        return submission

    def _apply_reply_review(
        self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]
    ) -> ReplyReviewSubmission:
        if issue["status"] == "closed":
            raise StoreOpsConflict("closed issues cannot accept reply review")
        return _review_submission(ReplyReviewSubmission, issue, payload)

    def _apply_transfer(self, issue: MutableMapping[str, Any], payload: Mapping[str, Any]) -> TransferSubmission:
        if issue["status"] == "closed":
            raise StoreOpsConflict("closed issues cannot be transferred")
        submission = _review_submission(TransferSubmission, issue, payload)
        payload = submission.model_dump(exclude_none=True)
        target_role = str(payload.get("targetRoleId") or issue["ownerRoleId"])
        target_owner = str(payload.get("targetOwnerName") or "").strip()
        issue["ownerRoleId"] = target_role
        if target_owner:
            issue["ownerName"] = target_owner
        return submission

    def _apply_command_result(
        self, state: Mapping[str, Any], issue: MutableMapping[str, Any], payload: Mapping[str, Any]
    ) -> tuple[CommandResultSubmission, Mapping[str, Any], datetime, list[dict[str, str]]]:
        """Backfill one upstream reply onto the command request it answers.

        The command request (an ``actions`` workflow record) is never edited.
        Only ``succeeded`` moves an in-progress issue to ``executed``; a
        timeout, unknown, failed or rejected reply leaves the issue where it is.
        """
        submission = _review_submission(CommandResultSubmission, issue, payload)
        command = _find_upstream_command(issue, submission.commandId)
        if command["submission"].get("requiresApproval"):
            raise StoreOpsConflict(
                f"command {submission.commandId} awaits approval and was never released upstream"
            )
        requested_at = datetime.fromisoformat(command["recordedAt"])
        reported_at = datetime.fromisoformat(submission.reportedAt)
        if reported_at < requested_at:
            raise StoreOpsPolicyError("an upstream result cannot be reported before its command")
        if reported_at > datetime.now(UTC) + _COMMAND_REPORT_CLOCK_SKEW:
            raise StoreOpsPolicyError("an upstream result cannot be reported in the future")
        previous = [
            record for record in issue.get("commandResults", [])
            if record["commandId"] == submission.commandId
        ]
        for record in previous:
            if record["submission"] == submission.model_dump(mode="json"):
                raise _CommandResultReplay(record)
        settled = [
            record for record in previous
            if record["submission"]["resultStatus"] in _TERMINAL_COMMAND_RESULTS
        ]
        if settled:
            raise StoreOpsConflict(
                f"command {submission.commandId} already settled as "
                f"{settled[-1]['submission']['resultStatus']}"
            )
        attachment_refs: list[dict[str, str]] = []
        for attachment_id in dict.fromkeys(submission.attachmentIds):
            attachment = next(
                (row for row in state.get("attachments", [])
                 if row.get("issueId") == issue["id"] and row.get("id") == attachment_id),
                None,
            )
            if attachment is None:
                raise StoreOpsNotFound(f"attachment not found: {attachment_id}")
            if _attachment_content_integrity(attachment) != "verified":
                raise StoreOpsPolicyError(
                    f"attachment {attachment_id} has no content that matches its SHA-256"
                )
            attachment_refs.append({"id": attachment_id, "contentSha256": attachment["contentSha256"]})
        if submission.resultStatus == "succeeded" and issue["status"] == "inprogress":
            issue["status"] = "executed"
        return submission, command, _command_deadline(command), attachment_refs

    def _filter_issues(
        self,
        state: Mapping[str, Any],
        *,
        query: str | None,
        statuses: Iterable[str],
        sources: Iterable[str],
        severities: Iterable[str],
        mine_only: bool,
        role_id: str,
        light: str | None,
        light_status: str | None,
    ) -> list[dict[str, Any]]:
        status_set = {status for status in statuses if status in _ISSUE_STATUSES}
        source_set = {source for source in sources if source in _ISSUE_SOURCES}
        severity_set = {severity for severity in severities if severity in _ISSUE_SEVERITIES}
        normalized_query = (query or "").strip().lower()
        normalized_light = light if light in _LIGHT_DIMENSIONS else None
        normalized_light_status = light_status if light_status in _LIGHT_STATUSES else None
        stores_by_id = {store["id"]: store for store in state["stores"]}

        filtered: list[dict[str, Any]] = []
        for issue in state["issues"]:
            _validate_review_history(state, issue)
            store = stores_by_id.get(issue["storeId"], {})
            if mine_only and issue["ownerRoleId"] != role_id:
                continue
            if status_set and issue["status"] not in status_set:
                continue
            if source_set and issue["source"] not in source_set:
                continue
            if severity_set and issue["severity"] not in severity_set:
                continue
            if normalized_light and normalized_light_status:
                if store.get("lights", {}).get(normalized_light) != normalized_light_status:
                    continue
                # A light filter lists only that dimension's own issues;
                # store-wide or other-dimension issues of the same store are
                # not part of this light.
                if _issue_light_dimension(issue) != normalized_light:
                    continue
            if normalized_query:
                haystack = " ".join(
                    [
                        str(issue.get("id", "")),
                        str(issue.get("title", "")),
                        str(issue.get("storeName", "")),
                        str(issue.get("summary", "")),
                        str(issue.get("ownerName", "")),
                        str(issue.get("status", "")),
                    ]
                ).lower()
                if normalized_query not in haystack:
                    continue
            filtered.append(_clone(issue))

        return sorted(
            filtered,
            key=lambda item: (
                -_SEVERITY_WEIGHT.get(str(item.get("severity")), 0),
                str(item.get("slaDueAt") or ""),
            ),
        )

    def _record_shared_audit(
        self,
        *,
        event_type: str,
        actor: str,
        action: str,
        resource: str,
        outcome: str,
        correlation_id: str,
        metadata: Mapping[str, Any],
    ) -> None:
        self._audit_log.record(
            AuditEvent(
                event_type=event_type,
                actor=actor,
                action=action,
                resource=resource,
                outcome=outcome,
                correlation_id=correlation_id,
                metadata=dict(metadata),
            )
        )


def _review_submission(model: Any, issue: Mapping[str, Any], payload: Mapping[str, Any]) -> Any:
    for key in ("issueId", "storeId"):
        expected = issue["id"] if key == "issueId" else issue["storeId"]
        if key in payload and payload[key] != expected:
            raise StoreOpsConflict("Store Ops review does not match its issue and store")
    if payload.get("payload") not in (None, {}):
        raise StoreOpsPolicyError("Store Ops review fields must be submitted at the top level")
    envelope = {"issueId", "issueTitle", "storeId", "storeName", "actorRoleId", "actorName", "payload"}
    try:
        return model.model_validate({key: value for key, value in payload.items() if key not in envelope})
    except ValidationError as exc:
        # Error responses identify fields without echoing customer text or draft contents.
        fields = sorted({".".join(map(str, error["loc"])) or "submission" for error in exc.errors()})
        raise StoreOpsPolicyError("Invalid Store Ops review fields: " + ", ".join(fields)) from exc


def _normalize_action(action_type: str) -> str:
    normalized = action_type.strip()
    aliases = {
        "action": "actions",
        "fieldReport": "field-report",
        "cameraPurpose": "camera-purpose",
        "replyReview": "reply-review",
        "commandResult": "command-result",
    }
    return aliases.get(normalized, normalized)


def _require_status(issue: Mapping[str, Any], allowed: set[str], action: str) -> None:
    status = str(issue.get("status"))
    if status not in allowed:
        allowed_list = ", ".join(sorted(allowed))
        raise StoreOpsConflict(
            f"{action} is invalid for issue {issue.get('id')} in status {status}; expected {allowed_list}"
        )


def mask_attachment(
    attachment: Mapping[str, Any],
    masking_profile: str = "masked",
    user_roles: Iterable[str] | None = None,
) -> dict[str, Any]:
    item = _clone(dict(attachment))
    item["contentIntegrity"] = _attachment_content_integrity(attachment)
    classification = str(item.get("classification", "general")).lower()
    sensitivity = str(item.get("sensitivityLevel", "controlled")).lower()
    is_controlled = (
        classification in ("site_photo", "lease_scan", "controlled_document")
        or sensitivity in ("controlled", "restricted")
    )
    roles = set(user_roles or [])
    unmasked_roles = {
        "operations_manager",
        "compliance_officer",
        "finance_legal",
        "auditor",
        "platform_admin",
        "data_owner",
        "privacy_admin",
        "unmasked",
        "attachments.unmasked",
    }
    has_unmasked_scope = bool(roles & unmasked_roles)

    if is_controlled and (masking_profile == "masked" or not has_unmasked_scope):
        att_id = item.get("id", "ATT-UNKNOWN")
        class_label = classification.upper().replace("_", "-")
        filename = str(item.get("filename", ""))
        ext = filename.split(".")[-1] if "." in filename else "dat"
        item["filename"] = f"[MASKED-{class_label}-{att_id}.{ext}]"
        item["storageUri"] = f"[MASKED-STORAGE-URI-{att_id}]"
        if "contentBase64" in item and item["contentBase64"] is not None:
            item["contentBase64"] = "[MASKED-CONTROLLED-DATA-FR-SHARED-007]"
        item["masked"] = True
        item["maskedReason"] = "FR-SHARED-007 controlled data sensitivity masking applied"
    else:
        item["masked"] = False
        item["maskedReason"] = None

    return item


def _decode_attachment_content(content_b64: Any) -> bytes:
    if not isinstance(content_b64, str):
        raise StoreOpsPolicyError("attachment content must be base64 text")
    try:
        return base64.b64decode(content_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise StoreOpsPolicyError("attachment content is not valid base64") from exc


def _attachment_content_integrity(attachment: Mapping[str, Any]) -> str:
    """``verified`` only when the held bytes still hash to the recorded SHA-256."""
    content_b64 = attachment.get("contentBase64")
    recorded = attachment.get("contentSha256")
    if not content_b64:
        return "no_content"
    if not recorded:
        return "unhashed"
    try:
        content = base64.b64decode(str(content_b64), validate=True)
    except (binascii.Error, ValueError):
        return "mismatch"
    return "verified" if hashlib.sha256(content).hexdigest() == recorded else "mismatch"


def _find_issue(state: Mapping[str, Any], issue_id: str) -> MutableMapping[str, Any]:
    for issue in state["issues"]:
        if issue["id"] == issue_id:
            _validate_review_history(state, issue)
            return issue
    raise StoreOpsNotFound(f"issue not found: {issue_id}")


def _validate_review_history(state: Mapping[str, Any], issue: Mapping[str, Any]) -> None:
    audits = {row["id"]: row for row in state["auditEvents"]}
    for key in ("outcomeReviews", "replyReviews", "workflowRecords"):
        history = issue.get(key, [])
        if not isinstance(history, list):
            raise StoreOpsLiveDataUnavailable("Store Ops review history is invalid")
        seen = set()
        for record in history:
            try:
                record_type, action = record_contract(key, record)
                record_type.model_validate(record)
            except (ValueError, TypeError) as exc:
                raise StoreOpsLiveDataUnavailable("Store Ops review record is invalid") from exc
            audit = audits.get(record["workflowAuditId"])
            digest = _record_digest(record)
            if (
                record["id"] in seen or record["id"] != record["workflowAuditId"]
                or record["issueId"] != issue["id"] or record["storeId"] != issue["storeId"]
                or audit is None or audit["targetId"] != issue["id"] or audit["action"] != action
                or audit["metadata"].get("reviewRecordHash") != digest
            ):
                raise StoreOpsLiveDataUnavailable("Store Ops review source or audit binding is invalid")
            seen.add(record["id"])
    command_results = issue.get("commandResults", [])
    if not isinstance(command_results, list):
        raise StoreOpsLiveDataUnavailable("Store Ops command result history is invalid")
    seen = set()
    for record in command_results:
        try:
            CommandResultRecord.model_validate(record)
            command = _find_upstream_command(issue, record["commandId"])
        except (ValueError, TypeError, StoreOpsNotFound) as exc:
            raise StoreOpsLiveDataUnavailable("Store Ops command result record is invalid") from exc
        audit = audits.get(record["workflowAuditId"])
        if (
            record["id"] in seen or record["id"] != record["workflowAuditId"]
            or record["issueId"] != issue["id"] or record["storeId"] != issue["storeId"]
            or record["commandActionType"] != command["submission"]["actionType"]
            or audit is None or audit["targetId"] != issue["id"]
            or audit["action"] != _COMMAND_RESULT_AUDIT_ACTION
            or audit["metadata"].get("commandId") != record["commandId"]
            or audit["metadata"].get("resultStatus") != record["submission"]["resultStatus"]
            or audit["metadata"].get("commandResultHash") != _record_digest(record)
        ):
            raise StoreOpsLiveDataUnavailable("Store Ops command result or audit binding is invalid")
        seen.add(record["id"])


def _record_digest(record: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _find_upstream_command(issue: Mapping[str, Any], command_id: str) -> Mapping[str, Any]:
    for record in issue.get("workflowRecords", []):
        if (
            record.get("id") == command_id
            and record.get("action") == "actions"
            and record["submission"].get("actionType") in _UPSTREAM_COMMAND_RESULT_WINDOWS
        ):
            return record
    raise StoreOpsNotFound(f"upstream command not found on issue {issue.get('id')}: {command_id}")


def _command_deadline(command: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(command["recordedAt"]) + _UPSTREAM_COMMAND_RESULT_WINDOWS[
        command["submission"]["actionType"]
    ]


def _command_ledger(issue: Mapping[str, Any], *, now: datetime) -> list[dict[str, Any]]:
    """Read-time view of every upstream command on an issue and its latest reply.

    ``requested`` means ODay recorded the command and is still inside the reply
    window; it is not an execution. With no reply after the window the command
    reads ``timeout``. Only a ``succeeded`` reply sets ``executionConfirmed``.
    """
    ledger = []
    results = issue.get("commandResults", [])
    for command in issue.get("workflowRecords", []):
        if (
            command.get("action") != "actions"
            or command["submission"].get("actionType") not in _UPSTREAM_COMMAND_RESULT_WINDOWS
        ):
            continue
        deadline = _command_deadline(command)
        replies = [record for record in results if record["commandId"] == command["id"]]
        latest = replies[-1] if replies else None
        if command["submission"].get("requiresApproval"):
            status, timeout_source = "awaiting_approval", None
        elif latest is not None:
            status = latest["submission"]["resultStatus"]
            timeout_source = "upstream_reported" if status == "timeout" else None
        elif now > deadline:
            status, timeout_source = "timeout", "reply_window_elapsed"
        else:
            status, timeout_source = "requested", None
        ledger.append({
            "commandId": command["id"],
            "actionType": command["submission"]["actionType"],
            "requestedAt": command["recordedAt"],
            "resultDeadlineAt": deadline.isoformat(),
            "status": status,
            "executionConfirmed": status == "succeeded",
            "timeoutSource": timeout_source,
            "resultRecordIds": [record["id"] for record in replies],
            "latestResult": None if latest is None else {
                "id": latest["id"],
                "resultStatus": latest["submission"]["resultStatus"],
                "reportedAt": latest["submission"]["reportedAt"],
                "recordedAt": latest["recordedAt"],
                "upstreamReference": latest["submission"].get("upstreamReference"),
                "receivedAfterDeadline": latest["receivedAfterDeadline"],
                "attachments": _clone(latest["attachments"]),
            },
            "upstreamConnection": "not_verified",
        })
    return ledger


def _command_ledgers(issues: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Command ledgers keyed by issue id, for the issues that have upstream commands."""
    now = datetime.now(UTC)
    ledgers = {str(issue["id"]): _command_ledger(issue, now=now) for issue in issues}
    return {issue_id: ledger for issue_id, ledger in ledgers.items() if ledger}


def _find_camera_evidence(
    state: Mapping[str, Any], issue: Mapping[str, Any]
) -> MutableMapping[str, Any]:
    evidence_ids = set(issue.get("evidenceIds") or [])
    for item in state["evidence"]:
        if item["id"] in evidence_ids and item.get("kind") == "camera":
            return item
    raise StoreOpsNotFound(f"camera evidence not found for issue: {issue.get('id')}")


def _validate_camera_purpose(payload: Mapping[str, Any]) -> None:
    purpose = str(payload.get("purpose") or "").strip()
    if not purpose:
        raise StoreOpsPolicyError("camera purpose is required")
    if not bool(payload.get("privacyAcknowledged")):
        raise StoreOpsPolicyError("camera privacy acknowledgement is required")
    lowered = purpose.lower()
    if not any(keyword in lowered for keyword in _PERMITTED_CAMERA_PURPOSE_KEYWORDS):
        raise StoreOpsPolicyError("camera purpose is not permitted for Store Ops evidence access")
    retention_hours = int(payload.get("retentionHours") or 24)
    if retention_hours < 1 or retention_hours > 72:
        raise StoreOpsPolicyError("camera retention hours must be between 1 and 72")


def _append_audit_event(
    state: MutableMapping[str, Any],
    *,
    action: str,
    actor_role_id: str,
    actor_name: str,
    category: str,
    message: str,
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    ordinal = int(state.get("nextAuditOrdinal") or 1)
    state["nextAuditOrdinal"] = ordinal + 1
    event = {
        "id": f"AUD-OPS-{ordinal}",
        "occurredAt": _now_iso(),
        "actorRoleId": actor_role_id,
        "actorName": actor_name,
        "category": category,
        "action": action,
        "targetType": "issue",
        "targetId": str(metadata["issueId"]),
        "message": message,
        "metadata": dict(metadata),
    }
    state["auditEvents"].append(event)
    return event


def _sorted_audit_events(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    return sorted(
        _clone(state["auditEvents"]),
        key=lambda item: str(item.get("occurredAt") or ""),
        reverse=True,
    )


def _issue_light_dimension(issue: Mapping[str, Any]) -> str | None:
    source_ref = issue.get("sourceRef")
    if isinstance(source_ref, Mapping):
        light_dim = source_ref.get("lightDimension")
        if isinstance(light_dim, str) and light_dim in _LIGHT_DIMENSIONS:
            return light_dim
        dim_key = source_ref.get("dimension")
        if isinstance(dim_key, str) and dim_key.strip():
            spec = resolve_operational_dimension(dim_key)
            if spec is not None:
                return spec.light_dimension
        if issue.get("source") == "forecastOps" and source_ref.get("kind") == "forecastops.alert":
            return "demand"
    source = issue.get("source")
    if source == "iot":
        return "operations"
    if source in {"csCase", "googleReview"}:
        return "staffing"
    if source == "payment":
        return "demand"
    return None


def _four_light_summary(
    *,
    stores: Iterable[Mapping[str, Any]],
    issues: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    store_list = list(stores)
    issues_by_store: dict[str, list[Mapping[str, Any]]] = {}
    for issue in issues:
        issues_by_store.setdefault(str(issue.get("storeId")), []).append(issue)

    summary: list[dict[str, Any]] = []
    for dimension in _LIGHT_DIMENSIONS:
        counts = {status: 0 for status in _LIGHT_STATUSES}
        issue_counts = {status: 0 for status in _LIGHT_STATUSES}
        unavailable_count = 0
        for store in store_list:
            light_status = store.get("lights", {}).get(dimension)
            if light_status not in counts:
                unavailable_count += 1
                continue
            counts[light_status] += 1
            store_issues = issues_by_store.get(str(store.get("id")), [])
            # Count each issue under its own dimension only. Store-wide
            # issues with no dimension are not attributed to every light.
            issue_counts[light_status] += sum(
                1
                for issue in store_issues
                if _issue_light_dimension(issue) == dimension
            )
        spec = LIGHT_DIMENSION_SPECS[dimension]
        summary.append(
            {
                "dimension": dimension,
                "label": {
                    "demand": "Demand",
                    "operations": "Operations",
                    "staffing": "Staffing",
                    "margin": "Margin",
                }[dimension],
                "operationalDimension": spec.dimension.value,
                "operationalLabel": spec.label,
                "unit": spec.unit,
                "window": spec.window,
                "counts": counts,
                "issueCounts": issue_counts,
                "unavailableCount": unavailable_count,
            }
        )
    return summary


__all__ = [
    "DurableStoreOpsRepository",
    "InMemoryStoreOpsRepository",
    "StoreOpsConcurrentWriteConflict",
    "StoreOpsConflict",
    "StoreOpsNotFound",
    "StoreOpsPolicyError",
    "StoreOpsService",
]
