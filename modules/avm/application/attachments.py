"""Verified original attachment storage adapter for AVM DataRoom cases.

Reuses the existing SurveyGcsObjectStore / SurveyWorkloadCredentials and
shared object-store residency/prefix enforcement. No second object store
backend or unverified download shortcut is created here.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any

from apps.api.oday_api.runtime_mode import live_data_required
from modules.market_survey.application.assignment_content import (
    SurveyGcsObjectStore,
    SurveyWorkloadCredentials,
)
from shared.infrastructure.object_store.client import parse_gs_uri

ALLOWED_ATTACHMENT_CONTENT_TYPES = frozenset({
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/csv",
    "application/json",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})
ALLOWED_CHECKLIST_DOCUMENT_IDS = frozenset({
    "financials",
    "assets",
    "lease",
    "comparables",
    "valuation_card",
})
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff ]+$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._\-]+$")


class AVMAttachmentProviderUnavailable(RuntimeError):
    """Raised when the configured AVM attachment storage provider is unavailable."""


class AVMAttachmentIntegrityError(RuntimeError):
    """Raised when stored attachment bytes or metadata fail hash/version checks."""


class AVMAttachmentConflictError(ValueError):
    """Raised when an attachment object write conflicts with an existing generation."""


def sanitize_attachment_filename(filename: str) -> str:
    """Validate and normalize an attachment filename for safe Content-Disposition headers."""
    if not isinstance(filename, str):
        raise ValueError("AVM_ATTACHMENT_FILENAME_INVALID")
    cleaned = filename.strip()
    if (
        not cleaned
        or len(cleaned) > 200
        or _CONTROL_CHAR_RE.search(cleaned)
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or '"' in cleaned
        or not _SAFE_FILENAME_RE.match(cleaned)
    ):
        raise ValueError("AVM_ATTACHMENT_FILENAME_INVALID")
    return cleaned


def _validate_segment(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "/" in value
        or "\\" in value
        or ".." in value
        or not _SAFE_SEGMENT_RE.match(value)
    ):
        raise ValueError(f"AVM_ATTACHMENT_{label}_INVALID")
    return value


class VerifiedAVMAttachmentContent:
    """Generation-pinned, SHA-256-verified object content adapter for AVM attachments."""

    def __init__(self, store: Any, bucket: str) -> None:
        if (
            not isinstance(bucket, str)
            or not bucket
            or bucket != bucket.strip()
            or "/" in bucket
            or " " in bucket
        ):
            raise AVMAttachmentProviderUnavailable("AVM_ATTACHMENT_BUCKET_UNAVAILABLE")
        self.store = store
        self.bucket = bucket

    @classmethod
    def configured(
        cls,
        *,
        store: Any = None,
        bucket: str | None = None,
        credentials: Any = None,
    ) -> VerifiedAVMAttachmentContent | None:
        resolved_bucket = (bucket or os.environ.get("ODP_SOURCE_SNAPSHOT_BUCKET", "")).strip()
        if store is None and not resolved_bucket:
            return None
        if live_data_required() and store is not None and not isinstance(store, SurveyGcsObjectStore):
            raise AVMAttachmentProviderUnavailable("AVM_PRODUCTION_GCS_REQUIRED")
        if store is None:
            if os.environ.get("ODP_OBJECT_STORE", "").strip() not in {"", "gcs"}:
                return None
            store = SurveyGcsObjectStore(credentials or SurveyWorkloadCredentials())
        return cls(store, resolved_bucket)

    def object_key(self, tenant_id: str, case_id: str, file_id: str, version: int) -> str:
        safe_tenant = _validate_segment(tenant_id, "TENANT")
        safe_case = _validate_segment(case_id, "CASE")
        safe_file = _validate_segment(file_id, "FILE")
        if type(version) is not int or version < 1:
            raise ValueError("AVM_ATTACHMENT_VERSION_INVALID")
        return f"tenants/{safe_tenant}/avm/cases/{safe_case}/attachments/{safe_file}/v{version}"

    def expected_uri(self, tenant_id: str, case_id: str, file_id: str, version: int) -> str:
        return f"gs://{self.bucket}/{self.object_key(tenant_id, case_id, file_id, version)}"

    def put_verified(
        self,
        *,
        tenant_id: str,
        case_id: str,
        file_id: str,
        version: int,
        data: bytes,
        content_type: str,
    ) -> tuple[str, int]:
        if not isinstance(data, bytes) or not (1 <= len(data) <= MAX_ATTACHMENT_BYTES):
            raise ValueError("AVM_ATTACHMENT_BYTES_INVALID")
        if content_type not in ALLOWED_ATTACHMENT_CONTENT_TYPES:
            raise ValueError("AVM_ATTACHMENT_CONTENT_TYPE_INVALID")
        key = self.object_key(tenant_id, case_id, file_id, version)
        uri = f"gs://{self.bucket}/{key}"
        digest = hashlib.sha256(data).hexdigest()
        try:
            received_uri, generation = self.store.upload_object(
                tenant_id,
                self.bucket,
                key,
                data,
                content_type,
                if_generation_match=0,
            )
        except ValueError as exc:
            raise AVMAttachmentConflictError("AVM_ATTACHMENT_OBJECT_CONFLICT") from exc
        except (AVMAttachmentProviderUnavailable, AVMAttachmentIntegrityError):
            raise
        except Exception as exc:
            raise AVMAttachmentProviderUnavailable("AVM_ATTACHMENT_UPLOAD_UNAVAILABLE") from exc
        if received_uri != uri or type(generation) is not int or generation < 1:
            raise AVMAttachmentIntegrityError("AVM_ATTACHMENT_INTEGRITY_UNAVAILABLE")
        self.read_verified(
            tenant_id=tenant_id,
            case_id=case_id,
            file_id=file_id,
            version=version,
            object_uri=uri,
            object_generation=generation,
            sha256=digest,
            size_bytes=len(data),
        )
        return uri, generation

    def read_verified(
        self,
        *,
        tenant_id: str,
        case_id: str,
        file_id: str,
        version: int,
        object_uri: str,
        object_generation: int,
        sha256: str,
        size_bytes: int,
    ) -> bytes:
        try:
            expected = self.expected_uri(tenant_id, case_id, file_id, version)
            bucket, _key = parse_gs_uri(object_uri)
        except ValueError as exc:
            raise AVMAttachmentIntegrityError("AVM_ATTACHMENT_INTEGRITY_UNAVAILABLE") from exc
        if (
            bucket != self.bucket
            or object_uri != expected
            or type(object_generation) is not int
            or object_generation < 1
            or type(size_bytes) is not int
            or size_bytes < 1
            or not isinstance(sha256, str)
            or not re.fullmatch(r"[a-f0-9]{64}", sha256)
        ):
            raise AVMAttachmentIntegrityError("AVM_ATTACHMENT_INTEGRITY_UNAVAILABLE")
        try:
            head = self.store.head_object(tenant_id, object_uri)
            if (
                not isinstance(head, dict)
                or type(head.get("generation")) is not int
                or head["generation"] != object_generation
                or type(head.get("size")) is not int
                or head["size"] != size_bytes
                or head.get("sha256") != sha256
            ):
                raise AVMAttachmentIntegrityError("AVM_ATTACHMENT_INTEGRITY_UNAVAILABLE")
            data = self.store.download_object(
                tenant_id, object_uri, generation=object_generation
            )
            if (
                not isinstance(data, bytes)
                or len(data) != size_bytes
                or hashlib.sha256(data).hexdigest() != sha256
            ):
                raise AVMAttachmentIntegrityError("AVM_ATTACHMENT_INTEGRITY_UNAVAILABLE")
            return data
        except AVMAttachmentIntegrityError:
            raise
        except Exception as exc:
            raise AVMAttachmentIntegrityError("AVM_ATTACHMENT_INTEGRITY_UNAVAILABLE") from exc


__all__ = [
    "ALLOWED_ATTACHMENT_CONTENT_TYPES",
    "ALLOWED_CHECKLIST_DOCUMENT_IDS",
    "AVMAttachmentConflictError",
    "AVMAttachmentIntegrityError",
    "AVMAttachmentProviderUnavailable",
    "MAX_ATTACHMENT_BYTES",
    "VerifiedAVMAttachmentContent",
    "sanitize_attachment_filename",
]
