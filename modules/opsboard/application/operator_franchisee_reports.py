"""Read-only supervisor notification facts from actually persisted franchisee forms.

The personal inbox is a current-authorized view. A report/audit pair is not an
email or external delivery receipt and never invents a named recipient.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from typing import Any

from modules.opsboard.application.operator_pending_projection import _store_in_scope
from shared.auth import Principal, Role

_ALLOWED_ATTACHMENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
_ATTACHMENT_DESCRIPTOR_KEYS = frozenset({"id", "filename", "fileType", "sizeBytes", "sha256"})
_MAX_ATTACHMENTS = 10
_MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024
_MAX_FILENAME_LENGTH = 255
_HEX_LOWER = frozenset("0123456789abcdef")
_INVALID_ATTACHMENTS = object()


def _valid_safe_filename(name: Any) -> bool:
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        return False
    if len(name) > _MAX_FILENAME_LENGTH or name in {".", ".."}:
        return False
    return not any(char in "/\\\x00" or ord(char) < 32 or ord(char) == 127 for char in name)


def _admit_attachments(raw: Any) -> list[dict[str, Any]] | None | object:
    if raw is None:
        return None
    if not isinstance(raw, list) or not (1 <= len(raw) <= _MAX_ATTACHMENTS):
        return _INVALID_ATTACHMENTS
    seen_ids: set[str] = set()
    total_bytes = 0
    admitted: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or set(item.keys()) != _ATTACHMENT_DESCRIPTOR_KEYS:
            return _INVALID_ATTACHMENTS
        attachment_id = item.get("id")
        filename = item.get("filename")
        file_type = item.get("fileType")
        size_bytes = item.get("sizeBytes")
        digest = item.get("sha256")
        if (
            not isinstance(attachment_id, str)
            or not attachment_id
            or attachment_id != attachment_id.strip()
            or "/" in attachment_id
            or "\\" in attachment_id
            or attachment_id in seen_ids
            or not _valid_safe_filename(filename)
            or file_type not in _ALLOWED_ATTACHMENT_TYPES
            or isinstance(size_bytes, bool)
            or not isinstance(size_bytes, int)
            or not (1 <= size_bytes <= _MAX_ATTACHMENT_BYTES)
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in _HEX_LOWER for char in digest)
        ):
            return _INVALID_ATTACHMENTS
        total_bytes += size_bytes
        if total_bytes > _MAX_ATTACHMENT_BYTES:
            return _INVALID_ATTACHMENTS
        seen_ids.add(attachment_id)
        admitted.append({
            "id": attachment_id,
            "filename": filename,
            "fileType": file_type,
            "sizeBytes": size_bytes,
            "sha256": digest,
        })
    return admitted


def admit_supervisor_reports(
    reports: list[dict[str, Any]], audit_events: list[dict[str, Any]], *,
    principal: Principal, store_repository: Any, brand_repository: Any,
    can_read: Callable[[str], bool],
) -> dict[str, Any]:
    coverage = {"complete": False, "state": "available", "reasonCode": "CURRENT_AUTHORIZED_SUPERVISOR_REPORTS_ONLY"}
    if (not principal.authenticated or not principal.subject_id or not principal.tenant_id
        or Role.REGIONAL_SUPERVISOR not in principal.roles
        or not can_read("operator_console") or not can_read("intervention")):
        return {"records": [], "coverage": coverage}
    counts = Counter(row.get("reportId") for row in reports if isinstance(row, dict) and isinstance(row.get("reportId"), str))
    admitted = []
    incomplete = False
    for row in reports:
        if not isinstance(row, dict):
            incomplete = True
            continue
        identity, subject, store, created = (row.get(field) for field in ("reportId", "subjectId", "storeId", "createdAt"))
        if (not all(isinstance(value, str) and value.strip() for value in (identity, subject, store, created))
            or subject == "franchisee-unknown" or counts[identity] != 1
            or row.get("category") not in {"equipment", "staffing", "supply", "customer", "other"}
            or not isinstance(row.get("message"), str) or not row["message"].strip()
            or row.get("status") != "received"):
            incomplete = True
            continue
        try:
            instant = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            incomplete = True
            continue
        if instant.tzinfo is None:
            incomplete = True
            continue
        if not _store_in_scope(principal, store, store_repository, brand_repository):
            continue
        attachments = _admit_attachments(row.get("attachments")) if "attachments" in row else None
        if attachments is _INVALID_ATTACHMENTS:
            incomplete = True
            continue
        # The event corroborates the trusted saved-form actor/ID/store. It is
        # not itself the notification nor any assertion of email delivery.
        matches = [event for event in audit_events if isinstance(event, dict)
            and event.get("category") == "shell.franchisee" and event.get("action") == "report"
            and event.get("actorRoleId") == "franchisee" and event.get("actorSubjectId") == subject
            and event.get("targetType") == "report" and event.get("targetId") == identity
            and isinstance(event.get("metadata"), dict)
            and event["metadata"].get("reportId") == identity and event["metadata"].get("storeId") == store
            and event["metadata"].get("category") == row["category"]
            and event["metadata"].get("correlationId") == row.get("correlationId")
            and (
                event["metadata"].get("attachments") == attachments
                if attachments is not None
                else event["metadata"].get("attachments") is None
            )]
        if len(matches) != 1:
            incomplete = True
            continue
        projected = {key: deepcopy(row.get(key)) for key in (
            "reportId", "subjectId", "storeId", "category", "message", "status", "createdAt", "correlationId")}
        if attachments is not None:
            projected["attachments"] = deepcopy(attachments)
        admitted.append(projected)
    if incomplete:
        coverage.update(state="partial", reasonCode="SOME_PERSISTED_REPORT_PROVENANCE_UNAVAILABLE")
    return {"records": admitted, "coverage": coverage}
