"""Read-only transport over the durable EMGI Data Product publication store.

The data platform publishes every EMGI Data Product through one writer
(``oday_data_platform.products.publication.DurableProductPublisher``). That
writer persists, under ``{root}/{prefix}/``:

- ``index/{contract_slug}.json`` -- the per-contract version ledger;
- ``documents/{contract_slug}/{logical_key_slug}/v{version}/{sha256}.json`` --
  immutable document bytes, addressed by their SHA-256.

ODay only reads that store. This transport holds no cache: every call reloads
the ledger and re-verifies the bytes, so a restarted API process reads back the
same release, snapshot and hash the platform published. Which published
payload answers a query is decided by the existing
``InMemoryDataPlatformTransport`` matcher, so local replay and the durable
store share one matching and ambiguity rule.

Fail-closed outcomes:

- unreachable or unreadable store -> ``DataPlatformConnectionError``;
- malformed ledger, missing bytes, hash or size mismatch, two active versions
  of one logical document -> ``DataPlatformIntegrityError``;
- a ledger entry whose tenant disagrees with the tenant its document declares
  -> ``DataPlatformTenantConflictError``;
- superseded, suspended and retracted versions are never served.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from modules.external_data.infrastructure.data_platform_client import (
    DataPlatformConnectionError,
    DataPlatformIntegrityError,
    DataPlatformTenantConflictError,
    InMemoryDataPlatformTransport,
)

#: Environment names shared with the platform writer's
#: ``PUBLISHED_PRODUCTS_ROOT_ENV`` / ``PUBLISHED_PRODUCTS_PREFIX_ENV``.
PUBLISHED_PRODUCTS_ROOT_ENV = "ODAY_PUBLISHED_PRODUCTS_ROOT"
PUBLISHED_PRODUCTS_PREFIX_ENV = "ODAY_PUBLISHED_PRODUCTS_PREFIX"
DEFAULT_PUBLISHED_PRODUCTS_PREFIX = "published_products"

_ACTIVE_STATUS = "active"
_PUBLICATION_STATUSES = frozenset({"active", "superseded", "suspended", "retracted"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_REQUIRED_ENTRY_STRINGS = (
    "contract_id",
    "logical_key",
    "document_id",
    "snapshot_id",
    "document_sha256",
    "document_uri",
    "status",
)


def _contract_slug(contract_id: str) -> str:
    # Same rule as the platform writer's ``_slug`` for index file names.
    cleaned = _SAFE_SLUG_RE.sub("_", contract_id.strip()).strip("._-")
    return cleaned or "default"


def _declared_tenants(doc: Mapping[str, Any]) -> set[str]:
    tenants: set[str] = set()
    sources: list[Mapping[str, Any]] = [doc]
    meta = doc.get("metadata")
    if isinstance(meta, Mapping):
        sources.append(meta)
    for source in sources:
        for key in ("tenant_id", "tenantId"):
            value = source.get(key)
            if value is not None and str(value).strip():
                tenants.add(str(value).strip())
    return tenants


class PublishedProductStoreTransport:
    """``DataPlatformTransport`` reading the platform's durable publication store."""

    def __init__(
        self,
        root: Path | str,
        *,
        prefix: str = DEFAULT_PUBLISHED_PRODUCTS_PREFIX,
    ) -> None:
        clean_prefix = str(prefix).strip("/") or DEFAULT_PUBLISHED_PRODUCTS_PREFIX
        if ".." in PurePosixPath(clean_prefix).parts:
            raise DataPlatformIntegrityError(
                "Published products prefix must not leave the store root",
                details={"prefix": clean_prefix},
            )
        self._root = Path(root)
        self._prefix = clean_prefix

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] = os.environ
    ) -> PublishedProductStoreTransport | None:
        """The configured store, or ``None`` when no publication root is bound."""
        root = environment.get(PUBLISHED_PRODUCTS_ROOT_ENV, "").strip()
        if not root:
            return None
        prefix = environment.get(PUBLISHED_PRODUCTS_PREFIX_ENV, "").strip()
        return cls(root, prefix=prefix or DEFAULT_PUBLISHED_PRODUCTS_PREFIX)

    @property
    def store_dir(self) -> Path:
        return self._root / self._prefix

    # -- DataPlatformTransport -------------------------------------------------

    def fetch_document(
        self,
        contract_id: str,
        *,
        document_id: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any] | None:
        return self._published(contract_id).fetch_document(
            contract_id, document_id=document_id, params=params
        )

    def query_records(
        self,
        contract_id: str,
        *,
        filter_params: Mapping[str, Any] | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        return self._published(contract_id).query_records(
            contract_id, filter_params=filter_params
        )

    # -- Publication readback --------------------------------------------------

    def active_entries(self, contract_id: str) -> list[Mapping[str, Any]]:
        """Ledger entries currently served for ``contract_id``, verified for uniqueness."""
        entries = [
            entry for entry in self._load_index(contract_id) if entry["status"] == _ACTIVE_STATUS
        ]
        seen: dict[tuple[Any, ...], Mapping[str, Any]] = {}
        for entry in entries:
            key = (
                entry["logical_key"],
                entry.get("scope_principal_id"),
                entry.get("tenant_id"),
                entry.get("period_key"),
            )
            if key in seen:
                raise DataPlatformIntegrityError(
                    f"{contract_id} publication ledger has two active versions of one document",
                    details={
                        "contract_id": contract_id,
                        "logical_key": entry["logical_key"],
                        "versions": sorted([seen[key]["version"], entry["version"]]),
                        "integrity_violations": ["publication:ambiguous_active_version"],
                    },
                )
            seen[key] = entry
        return entries

    def _published(self, contract_id: str) -> InMemoryDataPlatformTransport:
        published = InMemoryDataPlatformTransport()
        for entry in self.active_entries(contract_id):
            doc = self._read_verified_document(entry)
            self._check_entry_tenant(entry, doc)
            # Stored under the ledger's logical key, never under an id taken
            # from the payload, so a document id cannot overwrite a sibling.
            published.store_document(
                contract_id, f"{entry['logical_key']}@v{entry['version']}", doc
            )
        return published

    def _load_index(self, contract_id: str) -> list[Mapping[str, Any]]:
        if not self.store_dir.is_dir():
            raise DataPlatformConnectionError(
                "Published data product store is unavailable",
                details={"contract_id": contract_id, "store": str(self.store_dir)},
            )
        index_path = self.store_dir / "index" / f"{_contract_slug(contract_id)}.json"
        try:
            raw = index_path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as err:
            raise DataPlatformConnectionError(
                f"Unable to read {contract_id} publication ledger: {err}",
                details={"contract_id": contract_id},
            ) from err
        try:
            index = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise self._ledger_error(contract_id, "ledger:unparseable") from err
        if not isinstance(index, Mapping) or index.get("contract_id") != contract_id:
            raise self._ledger_error(contract_id, "ledger:contract_mismatch")
        versions = index.get("versions")
        if not isinstance(versions, list):
            raise self._ledger_error(contract_id, "ledger:versions_missing")
        for entry in versions:
            self._validate_entry(contract_id, entry)
        return versions

    @staticmethod
    def _ledger_error(contract_id: str, violation: str) -> DataPlatformIntegrityError:
        return DataPlatformIntegrityError(
            f"{contract_id} publication ledger is corrupt",
            details={"contract_id": contract_id, "integrity_violations": [violation]},
        )

    def _validate_entry(self, contract_id: str, entry: Any) -> None:
        if not isinstance(entry, Mapping):
            raise self._ledger_error(contract_id, "ledger:entry_not_object")
        for name in _REQUIRED_ENTRY_STRINGS:
            value = entry.get(name)
            if not isinstance(value, str) or not value.strip():
                raise self._ledger_error(contract_id, f"ledger:{name}_missing")
        if entry["contract_id"] != contract_id:
            raise self._ledger_error(contract_id, "ledger:entry_contract_mismatch")
        if entry["status"] not in _PUBLICATION_STATUSES:
            raise self._ledger_error(contract_id, "ledger:status_invalid")
        if not _SHA256_RE.match(entry["document_sha256"]):
            raise self._ledger_error(contract_id, "ledger:document_sha256_invalid")
        version = entry.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise self._ledger_error(contract_id, "ledger:version_invalid")
        size = entry.get("document_size_bytes")
        if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
            raise self._ledger_error(contract_id, "ledger:document_size_invalid")

    def _document_path(self, entry: Mapping[str, Any]) -> Path:
        """Resolve a ledger document URI inside this store's ``documents/`` tree.

        The writer records an absolute URI of its own host or bucket. Only the
        part below ``{prefix}/documents/`` is used, so the store can be mounted
        anywhere while a URI can never point outside it.
        """
        uri = str(entry["document_uri"])
        marker = f"/{self._prefix}/documents/"
        _, found, relative = uri.partition(marker)
        parts = PurePosixPath(relative).parts if found else ()
        if not parts or any(part in ("..", ".", "") for part in parts) or relative.startswith("/"):
            raise DataPlatformIntegrityError(
                f"{entry['contract_id']} publication document URI is outside the store",
                details={
                    "contract_id": entry["contract_id"],
                    "logical_key": entry["logical_key"],
                    "version": entry["version"],
                    "integrity_violations": ["publication:document_uri_outside_store"],
                },
            )
        return self.store_dir.joinpath("documents", *parts)

    def _read_verified_document(self, entry: Mapping[str, Any]) -> Mapping[str, Any]:
        identity = {
            "contract_id": entry["contract_id"],
            "logical_key": entry["logical_key"],
            "version": entry["version"],
            "snapshot_id": entry["snapshot_id"],
            "document_sha256": entry["document_sha256"],
        }
        path = self._document_path(entry)
        try:
            raw = path.read_bytes()
        except FileNotFoundError as err:
            raise DataPlatformIntegrityError(
                f"{entry['contract_id']} published document bytes are missing",
                details={**identity, "integrity_violations": ["publication:document_missing"]},
            ) from err
        except OSError as err:
            raise DataPlatformConnectionError(
                f"Unable to read {entry['contract_id']} published document: {err}",
                details=identity,
            ) from err
        size = entry.get("document_size_bytes")
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != entry["document_sha256"] or (size is not None and len(raw) != size):
            raise DataPlatformIntegrityError(
                f"{entry['contract_id']} published document failed integrity verification",
                details={
                    **identity,
                    "actual_sha256": actual_sha,
                    "integrity_violations": ["publication:document_hash_mismatch"],
                },
            )
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise DataPlatformIntegrityError(
                f"{entry['contract_id']} published document is not JSON",
                details={**identity, "integrity_violations": ["publication:document_unparseable"]},
            ) from err
        if not isinstance(doc, Mapping):
            raise DataPlatformIntegrityError(
                f"{entry['contract_id']} published document is not an object",
                details={**identity, "integrity_violations": ["publication:document_not_object"]},
            )
        return doc

    @staticmethod
    def _check_entry_tenant(entry: Mapping[str, Any], doc: Mapping[str, Any]) -> None:
        ledger_tenant = entry.get("tenant_id")
        declared = _declared_tenants(doc)
        if ledger_tenant is None or not str(ledger_tenant).strip() or not declared:
            return
        if declared != {str(ledger_tenant).strip()}:
            raise DataPlatformTenantConflictError(
                f"{entry['contract_id']} publication tenant disagrees with its document",
                details={
                    "contract_id": entry["contract_id"],
                    "logical_key": entry["logical_key"],
                    "version": entry["version"],
                    "ledger_tenant_id": str(ledger_tenant).strip(),
                    "document_tenant_ids": sorted(declared),
                },
            )
