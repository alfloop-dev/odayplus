from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, TypeVar, runtime_checkable
from urllib.parse import urlparse

_T = TypeVar("_T")

from models.shared_ml.artifact_store import (
    ArtifactRecord,
    compute_content_digest,
    make_artifact_id,
)

from .contracts import (
    DataBounds,
    ModelSpec,
    ModelTrainingConfigurationError,
)

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")
_UNSET = object()

# Ceiling for one model's inventory statistics statement. The whole healthy Dev
# inventory took 131 seconds, so a single statement beyond this is not healthy.
INVENTORY_STATEMENT_TIMEOUT_MS = 180_000
_QUERY_CANCELED = "57014"
_LOCK_NOT_AVAILABLE = "55P03"
# Every fixed code the installed views can put in exclusion_reason. Only these
# names may leave the database; any other text is counted without being shown.
EXCLUSION_REASON_CODES = (
    "DAILY_HISTORY_GAP",
    "GEO_IDENTITY_MISSING",
    "IDENTITY_LINEAGE_INCOMPLETE",
    "IDENTITY_LINEAGE_NOT_POINT_IN_TIME",
    "IDENTITY_NOT_POINT_IN_TIME",
    "INSUFFICIENT_28_DAY_HISTORY",
    "LABEL_28D_PARTITION_COVERAGE_INCOMPLETE",
    "LABEL_90D_PARTITION_COVERAGE_INCOMPLETE",
    "LABEL_LINEAGE_INCOMPLETE",
    "LABEL_NOT_MATURE",
    "OPENED_ON_MISSING",
    "PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE",
    "PRIOR_CELL_HISTORY_MISSING",
    "PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME",
    "PRIOR_FEATURE_NOT_MATURE",
    "PRIOR_SOURCE_NOT_COMPLETE",
    "PROPERTY_AREA_MISSING",
    "REALIZED_PRICE_NOT_POSITIVE",
    "SOURCE_DIGEST_MISMATCH",
    "SOURCE_LICENSE_MISMATCH",
    "SOURCE_LINEAGE_INCOMPLETE",
    "SOURCE_LINEAGE_MISSING",
    "SOURCE_RUN_NOT_COMPLETE",
    "SOURCE_SCHEMA_UNVERIFIED",
    "TARGET_FORMAT_MISSING",
    "TRANSACTION_DATE_AFTER_OBSERVATION",
)
EXCLUSION_REASON_NOT_STATED = "REASON_NOT_STATED"
EXCLUSION_REASON_OTHER = "OTHER_REASON"
_EXCLUSION_CODE_SQL = (
    f"CASE WHEN exclusion_reason IS NULL THEN '{EXCLUSION_REASON_NOT_STATED}' "
    f"WHEN exclusion_reason::text IN ('{"', '".join(EXCLUSION_REASON_CODES)}') "
    f"THEN exclusion_reason::text ELSE '{EXCLUSION_REASON_OTHER}' END"
)
_SESSION_METADATA_KEYS = frozenset({"transaction_isolation"})
_SESSION_IDENTITY_KEYS = (
    "postmaster_start_time",
    "system_identifier",
    "server_addr",
    "server_port",
    "database_name",
    "database_oid",
    "session_user",
    "current_user",
    "row_security",
    "app_tenant_id",
)


class ModelReadyDataError(RuntimeError):
    """Raised when canonical model-ready data cannot satisfy a model contract."""


@dataclass(frozen=True)
class ModelReadyInventory:
    model_key: str
    relation: str
    contract_registry_exists: bool
    contract_version: str | None
    contract_trainable: bool
    blocked_reason: str | None
    relation_exists: bool
    available_columns: tuple[str, ...]
    missing_columns: tuple[str, ...]
    eligible_row_count: int
    labeled_row_count: int
    temporal_min: str | None
    temporal_max: str | None
    train_row_count: int | None = None
    validation_row_count: int | None = None
    test_row_count: int | None = None
    tenant_count: int | None = None
    source_snapshot_count: int | None = None
    # Same view_name/version only. None means the guarded stats query did not run.
    # total = eligible + ineligible (FALSE) + unknown eligibility (NULL).
    # eligible = labeled + eligible_unlabeled; label absence on excluded rows
    # is not counted again as an independent exclusion.
    total_row_count: int | None = None
    ineligible_row_count: int | None = None
    unknown_eligibility_row_count: int | None = None
    eligible_unlabeled_row_count: int | None = None
    # Labeled eligible rows whose data_quality_score and confidence were both
    # measured (a measured 0 counts). Snapshot admission refuses every other row.
    quality_measured_row_count: int | None = None
    # The registry's own digest of the installed view SQL, kept on every refusal
    # that read one. None means no well-formed digest was read, never "unchanged".
    installer_sha256: str | None = None
    # Digest of the distinct source snapshot IDs behind the labeled rows. It names
    # which snapshots were cited; it proves neither row contents nor their origin.
    source_snapshot_sha256: str | None = None
    # (code, rows) over every row that is not eligible, so the counts add up to
    # ineligible + unknown eligibility. A view states only the first reason it
    # meets. None: no such column, or not counted; empty: no row was excluded.
    exclusion_reason_counts: tuple[tuple[str, int], ...] | None = None

    @property
    def measurement_status(self) -> str:
        """Whether the row counts are measurements, not what they add up to.

        ``NOT_QUERIED``: a refusal came first, so every zero is a placeholder.
        ``PARTIAL``: labels were counted, but some of the same statement's other
        counts, or the installer digest, are unknown.
        """
        if (
            not self.contract_registry_exists
            or not self.contract_trainable
            or not self.relation_exists
            or self.missing_columns
        ):
            return "NOT_QUERIED"
        measured = (
            self.total_row_count,
            self.ineligible_row_count,
            self.unknown_eligibility_row_count,
            self.eligible_unlabeled_row_count,
            self.quality_measured_row_count,
            self.source_snapshot_count,
        )
        if self.installer_sha256 is None or None in measured:
            return "PARTIAL"
        return "COMPLETE"

    @property
    def loadable(self) -> bool:
        """The relation can be read; unmeasured rows still load as unknown."""
        return (
            self.contract_registry_exists
            and self.contract_trainable
            and self.relation_exists
            and not self.missing_columns
            and self.eligible_row_count > 0
            and self.labeled_row_count > 0
        )

    @property
    def ready(self) -> bool:
        return self.loadable and bool(self.quality_measured_row_count)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_key": self.model_key,
            "relation": self.relation,
            "contract_registry_exists": self.contract_registry_exists,
            "contract_version": self.contract_version,
            "contract_trainable": self.contract_trainable,
            "blocked_reason": self.blocked_reason,
            "relation_exists": self.relation_exists,
            "available_columns": list(self.available_columns),
            "missing_columns": list(self.missing_columns),
            "eligible_row_count": self.eligible_row_count,
            "labeled_row_count": self.labeled_row_count,
            "temporal_min": self.temporal_min,
            "temporal_max": self.temporal_max,
            "train_row_count": self.train_row_count,
            "validation_row_count": self.validation_row_count,
            "test_row_count": self.test_row_count,
            "tenant_count": self.tenant_count,
            "source_snapshot_count": self.source_snapshot_count,
            "total_row_count": self.total_row_count,
            "ineligible_row_count": self.ineligible_row_count,
            "unknown_eligibility_row_count": self.unknown_eligibility_row_count,
            "eligible_unlabeled_row_count": self.eligible_unlabeled_row_count,
            "quality_measured_row_count": self.quality_measured_row_count,
            "exclusion_reason_counts": (
                None
                if self.exclusion_reason_counts is None
                else dict(self.exclusion_reason_counts)
            ),
            "installer_sha256": self.installer_sha256,
            "source_snapshot_sha256": self.source_snapshot_sha256,
            "measurement_status": self.measurement_status,
            "ready": self.ready,
        }


@dataclass(frozen=True)
class LoadedModelReadyRows:
    rows: tuple[Mapping[str, Any], ...]
    relation: str
    bounds: DataBounds
    query_sha256: str
    as_of_time: datetime = field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class QueryClient(Protocol):
    def query(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]: ...

    def query_one(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> dict[str, Any] | None: ...


@runtime_checkable
class TransactionalQueryClient(QueryClient, Protocol):
    """A client that can bind several statements to one database transaction."""

    def transaction(self) -> AbstractContextManager[Any]: ...


@runtime_checkable
class ReadOnlyVerificationQueryClient(QueryClient, Protocol):
    """A client that can open a same-origin READ COMMITTED, READ ONLY check."""

    def open_readonly_verification_client(
        self, *, timeout_ms: int
    ) -> AbstractContextManager[QueryClient]: ...


@runtime_checkable
class ModelReadySource(Protocol):
    def inventory(self, spec: ModelSpec) -> ModelReadyInventory: ...

    def load(self, spec: ModelSpec, bounds: DataBounds) -> LoadedModelReadyRows: ...


@dataclass(frozen=True)
class InventoryObservation:
    """The one database snapshot in which a receipt's inventories were read.

    ``observed_at`` is the database clock just after that snapshot was taken, so
    nothing the snapshot shows was committed later. ``snapshot`` names it exactly.
    """

    observed_at: datetime
    isolation: str
    snapshot: str


class PostgresModelReadySource:
    def __init__(
        self,
        client: QueryClient,
        *,
        inventory_timeout_ms: int = INVENTORY_STATEMENT_TIMEOUT_MS,
    ) -> None:
        if inventory_timeout_ms <= 0:  # PostgreSQL reads 0 as "no limit".
            raise ModelTrainingConfigurationError("inventory_timeout_ms must be positive")
        self.client = client
        self.inventory_timeout_ms = inventory_timeout_ms

    @classmethod
    def from_database_url(cls, database_url: str) -> PostgresModelReadySource:
        from shared.infrastructure.persistence.postgresql import PostgresEngine

        # Reading an inventory must never apply the runtime store's migrations.
        return cls(PostgresEngine(database_url, bootstrap=False, validate_schema=False))

    @contextmanager
    def receipt_snapshot(self) -> Iterator[InventoryObservation | None]:
        """Hold one REPEATABLE READ, READ ONLY transaction for a whole receipt.

        Yields the database's own clock and snapshot. A client that cannot hold a
        transaction yields None: its reads share no provable instant. The view body
        is still confirmed per capability by ``inventory`` in a fresh snapshot.
        """
        client = self.client
        if not isinstance(client, TransactionalQueryClient):
            yield None
            return
        execute = getattr(client, "execute", None)
        if execute is None:
            raise ModelReadyDataError("receipt snapshot requires a client that can execute SET")
        with client.transaction():
            # A plain statement: a SELECT would already fix the default snapshot.
            execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            # This statement takes the snapshot and then, while it runs, reads the
            # clock. transaction_timestamp() is the time of BEGIN: rows committed
            # between BEGIN and here are visible, yet would look later than it.
            row = client.query_one(
                "SELECT clock_timestamp() AS observed_at, "
                "current_setting('transaction_isolation') AS isolation, "
                "current_setting('transaction_read_only') AS read_only, "
                "current_setting('server_version_num')::integer / 10000 AS major_version, "
                "pg_current_snapshot()::text AS snapshot"
            )
            if (
                row is None
                or row.get("isolation") != "repeatable read"
                or row.get("read_only") != "on"
                or row.get("major_version") != 16
            ):
                raise ModelReadyDataError(
                    "receipt snapshot requires a read-only, repeatable-read PostgreSQL 16 transaction"
                )
            observed_at = row["observed_at"]
            if isinstance(observed_at, str):  # PostgresEngine returns ISO text.
                observed_at = datetime.fromisoformat(observed_at)
            yield InventoryObservation(
                observed_at=observed_at.astimezone(UTC),
                isolation=row["isolation"],
                snapshot=row["snapshot"],
            )

    def inventory(self, spec: ModelSpec) -> ModelReadyInventory:
        schema, relation = _relation_parts(spec.relation)
        registry = self.client.query_one(
            "SELECT to_regclass(?) AS relation",
            ("model_ready.view_contracts",),
        )
        registry_exists = bool(registry and registry.get("relation"))
        if not registry_exists:
            return _blocked_inventory(
                spec,
                registry_exists=False,
                reason="MODEL_READY_CONTRACT_REGISTRY_MISSING",
            )
        contract = self._run_bounded(spec, lambda: self._read_contract(spec))
        if contract is None:
            return _blocked_inventory(
                spec,
                registry_exists=True,
                reason="MODEL_READY_CONTRACT_NOT_REGISTERED",
            )
        contract_version = str(contract.get("view_version") or "")
        installer_sha256 = _installer_digest(contract)
        if contract_version != spec.expected_view_version:
            return _blocked_inventory(
                spec,
                registry_exists=True,
                contract_version=contract_version,
                installer_sha256=installer_sha256,
                reason="MODEL_READY_CONTRACT_VERSION_MISMATCH",
            )
        if installer_sha256 is None:
            return _blocked_inventory(
                spec,
                registry_exists=True,
                contract_version=contract_version,
                reason="MODEL_READY_CONTRACT_INSTALLER_SHA_MISSING",
            )
        contract_trainable = (
            contract.get("contract_state") == "ACTIVE"
            and contract.get("training_enabled") is True
            and not contract.get("blocked_reason")
        )
        if not contract_trainable:
            return _blocked_inventory(
                spec,
                registry_exists=True,
                contract_version=contract_version,
                installer_sha256=installer_sha256,
                reason=str(contract.get("blocked_reason") or "MODEL_READY_CONTRACT_BLOCKED"),
            )
        exists = self.client.query_one(
            "SELECT r AS relation, r::oid::text AS relation_oid "
            "FROM (SELECT to_regclass(?) AS r) AS reg",
            (spec.relation,),
        )
        relation_exists = bool(exists and exists.get("relation"))
        observed_relation_oid = None if exists is None else exists.get("relation_oid")
        if not relation_exists:
            self._confirm_contract(spec, contract, expected_relation_oid=None)
            return ModelReadyInventory(
                model_key=spec.key,
                relation=spec.relation,
                contract_registry_exists=True,
                contract_version=contract_version,
                contract_trainable=True,
                blocked_reason="MODEL_READY_RELATION_MISSING",
                relation_exists=False,
                available_columns=(),
                missing_columns=spec.required_columns,
                eligible_row_count=0,
                labeled_row_count=0,
                temporal_min=None,
                temporal_max=None,
                installer_sha256=installer_sha256,
            )
        column_rows = self.client.query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
            (schema, relation),
        )
        columns = tuple(str(row["column_name"]) for row in column_rows)
        missing = tuple(name for name in spec.required_columns if name not in columns)
        if missing:
            self._confirm_contract(
                spec, contract, expected_relation_oid=observed_relation_oid
            )
            return ModelReadyInventory(
                model_key=spec.key,
                relation=spec.relation,
                contract_registry_exists=True,
                contract_version=contract_version,
                contract_trainable=True,
                blocked_reason="MODEL_READY_COLUMNS_MISSING",
                relation_exists=True,
                available_columns=columns,
                missing_columns=missing,
                eligible_row_count=0,
                labeled_row_count=0,
                temporal_min=None,
                temporal_max=None,
                installer_sha256=installer_sha256,
            )
        tenant_projection = (
            "tenant_id"
            if "tenant_id" in spec.required_columns
            else "NULL::text AS tenant_id"
        )
        exclusion_code = (
            _EXCLUSION_CODE_SQL if "exclusion_reason" in columns else "NULL::text"
        )
        # Text, because the clients disagree about how a JSON value is returned.
        exclusion_counts = (
            "(SELECT coalesce(jsonb_object_agg(exclusion_code, row_count), '{}')::text "
            "FROM (SELECT exclusion_code, count(*) AS row_count FROM scoped "
            "WHERE is_training_eligible IS NOT TRUE GROUP BY exclusion_code) AS by_code)"
            if "exclusion_reason" in columns
            else "NULL::text"
        )
        stats = (
            self._query_inventory_stats(
                spec,
                contract,
                f"WITH scoped AS MATERIALIZED ("
                f"SELECT {spec.temporal_column} AS observed_at, {tenant_projection}, "
                f"entity_id, source_snapshot_ids, is_training_eligible, "
                f"{spec.label_column} IS NOT NULL AS has_label, "
                f"data_quality_score IS NOT NULL AND confidence IS NOT NULL "
                f"AS has_quality, {exclusion_code} AS exclusion_code "
                f"FROM {spec.relation} "
                f"WHERE view_name = ? AND view_version = ?"
                f"), scoped_stats AS ("
                f"SELECT count(*) AS total_count, "
                f"count(*) FILTER (WHERE is_training_eligible IS TRUE) AS eligible_count, "
                f"count(*) FILTER (WHERE is_training_eligible IS FALSE) AS ineligible_count, "
                f"count(*) FILTER (WHERE is_training_eligible IS NULL) AS unknown_eligibility_count, "
                f"count(*) FILTER (WHERE is_training_eligible IS TRUE AND NOT has_label) "
                f"AS eligible_unlabeled_count, "
                f"count(*) FILTER (WHERE is_training_eligible IS TRUE AND has_label "
                f"AND has_quality) AS quality_measured_count FROM scoped"
                f"), eligible AS ("
                f"SELECT observed_at, tenant_id, source_snapshot_ids, ntile(5) OVER ("
                f"ORDER BY observed_at, entity_id) AS temporal_fifth "
                f"FROM scoped WHERE is_training_eligible = true AND has_label"
                f"), source_ids AS ("
                f"SELECT DISTINCT unnest(source_snapshot_ids) AS source_snapshot_id "
                f"FROM eligible"
                f") SELECT scoped_stats.*, labeled_stats.*, "
                f"{exclusion_counts} AS exclusion_reason_counts FROM scoped_stats CROSS JOIN ("
                f"SELECT count(*) AS labeled_count, "
                f"count(*) FILTER (WHERE temporal_fifth <= 3) AS train_count, "
                f"count(*) FILTER (WHERE temporal_fifth = 4) AS validation_count, "
                f"count(*) FILTER (WHERE temporal_fifth = 5) AS test_count, "
                f"count(DISTINCT tenant_id) AS tenant_count, "
                f"(SELECT count(source_snapshot_id) FROM source_ids) AS source_snapshot_count, "
                # JSON strings keep the ID boundaries; "C" keeps the order.
                f"(SELECT encode(sha256(convert_to(string_agg("
                f"to_json(source_snapshot_id::text)::text, ',' "
                f"ORDER BY source_snapshot_id::text COLLATE \"C\"), 'UTF8')), 'hex') "
                f"FROM source_ids WHERE source_snapshot_id IS NOT NULL) AS source_snapshot_sha256, "
                f"min(observed_at) AS temporal_min, "
                f"max(observed_at) AS temporal_max "
                f"FROM eligible) AS labeled_stats",
                (relation, spec.expected_view_version),
                expected_relation_oid=observed_relation_oid,
            )
            or {}
        )
        if stats.get("eligible_count") is None or stats.get("labeled_count") is None:
            raise ModelReadyDataError(
                f"{spec.key}: MODEL_READY_INVENTORY_COUNTS_UNREADABLE; the {spec.relation} "
                "statistics returned no counts, which is not a count of zero"
            )
        labeled_count = int(stats["labeled_count"])
        quality_measured_count = (
            int(stats["quality_measured_count"]) if stats.get("quality_measured_count") is not None else None
        )
        return ModelReadyInventory(
            model_key=spec.key,
            relation=spec.relation,
            contract_registry_exists=True,
            contract_version=contract_version,
            contract_trainable=True,
            blocked_reason=(
                "MODEL_READY_QUALITY_UNMEASURED"
                if labeled_count and quality_measured_count == 0
                else None
            ),
            relation_exists=True,
            available_columns=columns,
            missing_columns=(),
            eligible_row_count=int(stats["eligible_count"]),
            labeled_row_count=labeled_count,
            temporal_min=_text_timestamp(stats.get("temporal_min")),
            temporal_max=_text_timestamp(stats.get("temporal_max")),
            train_row_count=int(stats["train_count"]) if stats.get("train_count") is not None else None,
            validation_row_count=(
                int(stats["validation_count"]) if stats.get("validation_count") is not None else None
            ),
            test_row_count=int(stats["test_count"]) if stats.get("test_count") is not None else None,
            tenant_count=int(stats["tenant_count"]) if stats.get("tenant_count") is not None else None,
            source_snapshot_count=(
                int(stats["source_snapshot_count"]) if stats.get("source_snapshot_count") is not None else None
            ),
            total_row_count=int(stats["total_count"]) if stats.get("total_count") is not None else None,
            ineligible_row_count=(
                int(stats["ineligible_count"]) if stats.get("ineligible_count") is not None else None
            ),
            unknown_eligibility_row_count=(
                int(stats["unknown_eligibility_count"]) if stats.get("unknown_eligibility_count") is not None else None
            ),
            eligible_unlabeled_row_count=(
                int(stats["eligible_unlabeled_count"]) if stats.get("eligible_unlabeled_count") is not None else None
            ),
            quality_measured_row_count=quality_measured_count,
            installer_sha256=installer_sha256,
            source_snapshot_sha256=stats.get("source_snapshot_sha256"),
            exclusion_reason_counts=(
                tuple(sorted(json.loads(stats["exclusion_reason_counts"]).items()))
                if stats.get("exclusion_reason_counts") is not None
                else None
            ),
        )

    def _read_contract(
        self, spec: ModelSpec, *, client: QueryClient | None = None
    ) -> dict[str, Any] | None:
        # Capture the registry tuple version (xmin/ctid), relation/rule identity,
        # and recursive view-tree catalog fingerprint (pg_rewrite/pg_attribute).
        # - In READ COMMITTED, rereading on the same client detects committed
        #   changes and A -> B -> A rewrites without rejecting pure row locks.
        # - In a fixed snapshot (REPEATABLE READ / SERIALIZABLE), PostgreSQL
        #   cannot reliably distinguish a committed registry-only DELETE from a
        #   committed single-session FOR UPDATE / FOR SHARE lock inside the old
        #   snapshot, so callers verify the same fingerprint in a short-lived,
        #   same-origin READ COMMITTED, READ ONLY transaction.
        schema, relation = _relation_parts(spec.relation)
        target = client or self.client
        return target.query_one(
            "SELECT c.view_version, c.contract_state, c.training_enabled, "
            "c.blocked_reason, c.installer_sha256, "
            "c.xmin::text AS row_xmin, "
            "c.ctid::text AS row_ctid, "
            "current_setting('transaction_isolation') AS transaction_isolation, "
            "rel.relation_oid, "
            "rel.rule_xmin, "
            "rel.view_tree_fingerprint "
            "FROM model_ready.view_contracts AS c "
            "LEFT JOIN LATERAL ("
            "SELECT cls.oid::text AS relation_oid, "
            "rw.xmin::text AS rule_xmin, "
            "("
            "WITH RECURSIVE view_tree(relid) AS ("
            "SELECT cls.oid "
            "UNION "
            "SELECT dep_cls.oid "
            "FROM view_tree AS vt "
            "JOIN pg_catalog.pg_rewrite AS dep_rw "
            "ON dep_rw.ev_class = vt.relid AND dep_rw.rulename = '_RETURN' "
            "JOIN pg_catalog.pg_depend AS dep "
            "ON dep.classid = 'pg_catalog.pg_rewrite'::regclass "
            "AND dep.objid = dep_rw.oid "
            "AND dep.refclassid = 'pg_catalog.pg_class'::regclass "
            "AND dep.refobjid <> vt.relid "
            "JOIN pg_catalog.pg_class AS dep_cls "
            "ON dep_cls.oid = dep.refobjid AND dep_cls.relkind = 'v'"
            "), entries(entry) AS ("
            "SELECT 'v:' || vt.relid::text || ':' || COALESCE(trw.oid::text, '') "
            "|| ':' || COALESCE(trw.xmin::text, '') "
            "|| ':' || COALESCE(trw.ctid::text, '') "
            "FROM view_tree AS vt "
            "LEFT JOIN pg_catalog.pg_rewrite AS trw "
            "ON trw.ev_class = vt.relid AND trw.rulename = '_RETURN' "
            "UNION ALL "
            "SELECT 'a:' || attr.attrelid::text || ':' || attr.attnum::text "
            "|| ':' || attr.attname || ':' || attr.atttypid::text "
            "|| ':' || attr.xmin::text || ':' || attr.ctid::text "
            "FROM view_tree AS vt "
            "JOIN pg_catalog.pg_attribute AS attr "
            "ON attr.attrelid = vt.relid AND attr.attnum > 0 AND NOT attr.attisdropped"
            ") "
            "SELECT string_agg(entry, '|' ORDER BY entry) FROM entries"
            ") AS view_tree_fingerprint "
            "FROM pg_catalog.pg_class AS cls "
            "JOIN pg_catalog.pg_namespace AS ns ON ns.oid = cls.relnamespace "
            "LEFT JOIN pg_catalog.pg_rewrite AS rw "
            "ON rw.ev_class = cls.oid AND rw.rulename = '_RETURN' "
            "WHERE ns.nspname = ? AND cls.relname = ?"
            ") AS rel ON TRUE "
            "WHERE c.relation_name = ?",
            (schema, relation, spec.relation),
        )

    def _confirm_contract(
        self,
        spec: ModelSpec,
        contract: Mapping[str, Any],
        *,
        expected_relation_oid: Any = _UNSET,
    ) -> None:
        if _is_fixed_snapshot(contract):
            caller_identity, deadline = self._run_bounded_with_deadline(
                spec, lambda: _read_session_identity(self.client)
            )
            self._verify_contract_in_fresh_snapshot(
                spec,
                contract,
                caller_identity=caller_identity,
                expected_relation_oid=expected_relation_oid,
                deadline=deadline,
            )
            return
        current, _ = self._run_bounded_with_deadline(spec, lambda: self._read_contract(spec))
        _require_same_contract(
            spec,
            contract,
            current,
            expected_relation_oid=expected_relation_oid,
        )

    def _run_bounded(self, spec: ModelSpec, operation: Callable[[], _T]) -> _T:
        """Run ``operation`` under ``inventory_timeout_ms`` (or a stricter caller limit)."""
        result, _ = self._run_bounded_with_deadline(spec, operation)
        return result

    def _run_bounded_with_deadline(
        self, spec: ModelSpec, operation: Callable[[], _T]
    ) -> tuple[_T, float]:
        """Run ``operation`` under ``inventory_timeout_ms`` (or a stricter caller limit).

        A client without ``transaction()`` may still be PostgreSQL: the geography
        inventory command holds one implicit transaction. Only in-memory stand-ins,
        which report no ``statement_timeout``, run without the limit.
        """
        client = self.client
        transactional = isinstance(client, TransactionalQueryClient)
        try:
            with client.transaction() if transactional else nullcontext():
                row = client.query_one(
                    "SELECT setting FROM pg_settings WHERE name = 'statement_timeout'"
                )
                previous = None if row is None else row.get("setting")
                if previous is None:
                    if transactional:
                        raise ModelReadyDataError(f"{spec.key}: statement_timeout is unreadable")
                    limit = self.inventory_timeout_ms
                else:
                    # A stricter limit already set by the caller stays in force.
                    limit = min(
                        int(previous) or self.inventory_timeout_ms, self.inventory_timeout_ms
                    )
                    self._set_statement_timeout(limit)
                deadline = time.monotonic() + limit / 1000.0
                result = operation()
                if previous is not None:
                    # This may be nested in a caller's transaction, where a local
                    # setting would outlive this block. Failures roll it back.
                    self._set_statement_timeout(int(previous))
                return result, deadline
        except Exception as exc:
            if _sqlstate(exc) != _QUERY_CANCELED:
                raise
            raise ModelReadyDataError(
                f"{spec.key}: MODEL_READY_INVENTORY_TIMEOUT; the {spec.relation} inventory "
                f"was cancelled (ceiling {self.inventory_timeout_ms} ms) and no counts are known"
            ) from exc

    def _open_readonly_verification_client(
        self, *, timeout_ms: int
    ) -> AbstractContextManager[QueryClient]:
        if isinstance(self.client, ReadOnlyVerificationQueryClient):
            return self.client.open_readonly_verification_client(timeout_ms=timeout_ms)
        from shared.infrastructure.persistence.postgresql import (
            PostgreSQLConfigurationError,
            open_readonly_verification_client_for_psycopg_connection,
        )

        raw_conn = getattr(self.client, "_conn", None)
        if raw_conn is not None:
            return open_readonly_verification_client_for_psycopg_connection(
                raw_conn, timeout_ms=timeout_ms
            )
        raise PostgreSQLConfigurationError(
            "fixed-snapshot verification requires a verified same-origin read-only source"
        )

    def _verify_contract_in_fresh_snapshot(
        self,
        spec: ModelSpec,
        contract: Mapping[str, Any],
        *,
        caller_identity: Mapping[str, Any] | None,
        expected_relation_oid: Any,
        deadline: float,
    ) -> None:
        if caller_identity is None:
            raise ModelReadyDataError(
                f"{spec.key}: MODEL_READY_CONTRACT_VERIFICATION_UNAVAILABLE; "
                "fixed-snapshot verification requires a verified same-origin read-only source"
            )
        remaining = _remaining_timeout_ms(deadline)
        if remaining <= 0:
            raise _inventory_timeout_error(spec, self.inventory_timeout_ms)

        from shared.infrastructure.persistence.postgresql import PostgreSQLConfigurationError

        try:
            with self._open_readonly_verification_client(
                timeout_ms=remaining
            ) as verify_client:
                remaining = _remaining_timeout_ms(deadline)
                if remaining <= 0:
                    raise _inventory_timeout_error(spec, self.inventory_timeout_ms)
                verify_client.query_one(
                    "SELECT set_config('statement_timeout', ?, true), "
                    "set_config('lock_timeout', ?, true)",
                    (str(remaining), str(remaining)),
                )
                base = verify_client.query_one(
                    "SELECT "
                    "current_setting('transaction_isolation') AS transaction_isolation, "
                    "current_setting('transaction_read_only') AS transaction_read_only, "
                    "session_user::text AS session_user, "
                    "current_user::text AS current_user"
                )
                if (
                    base is None
                    or base.get("transaction_isolation") != "read committed"
                    or base.get("transaction_read_only") != "on"
                    or base.get("session_user") != caller_identity.get("session_user")
                ):
                    raise ModelReadyDataError(
                        f"{spec.key}: MODEL_READY_CONTRACT_VERIFICATION_ORIGIN_MISMATCH; "
                        "verification session does not match caller isolation, read-only mode, "
                        "or login role"
                    )
                if caller_identity.get("search_path") is not None:
                    verify_client.query_one(
                        "SELECT set_config('search_path', ?, true)",
                        (caller_identity["search_path"],),
                    )
                if caller_identity.get("row_security") is not None:
                    verify_client.query_one(
                        "SELECT set_config('row_security', ?, true)",
                        (caller_identity["row_security"],),
                    )
                caller_role = caller_identity.get("current_user")
                if caller_role is not None and caller_role != base.get("current_user"):
                    verify_client.query_one(
                        "SELECT set_config('role', ?, true)",
                        (caller_role,),
                    )
                if caller_identity.get("app_tenant_id") is not None:
                    verify_client.query_one(
                        "SELECT set_config('app.tenant_id', ?, true)",
                        (caller_identity["app_tenant_id"],),
                    )
                verify_identity = _read_session_identity(verify_client)
                if (
                    verify_identity is None
                    or verify_identity.get("transaction_isolation") != "read committed"
                    or verify_identity.get("transaction_read_only") != "on"
                    or any(
                        verify_identity.get(key) != caller_identity.get(key)
                        for key in _SESSION_IDENTITY_KEYS
                    )
                ):
                    raise ModelReadyDataError(
                        f"{spec.key}: MODEL_READY_CONTRACT_VERIFICATION_ORIGIN_MISMATCH; "
                        "verification session origin, database, role, or tenant context differs "
                        "from caller"
                    )
                if (
                    verify_identity.get("registry_oid") is None
                    or verify_identity.get("registry_oid") != caller_identity.get("registry_oid")
                ):
                    raise ModelReadyDataError(
                        f"{spec.key}: MODEL_READY_CONTRACT_CHANGED; {spec.relation} registry "
                        "relation identity changed since the caller's transaction snapshot"
                    )
                remaining = _remaining_timeout_ms(deadline)
                if remaining <= 0:
                    raise _inventory_timeout_error(spec, self.inventory_timeout_ms)
                verify_client.query_one(
                    "SELECT set_config('statement_timeout', ?, true), "
                    "set_config('lock_timeout', ?, true)",
                    (str(remaining), str(remaining)),
                )
                current = self._read_contract(spec, client=verify_client)
        except ModelReadyDataError:
            raise
        except Exception as exc:
            if _is_verification_timeout(exc):
                raise _inventory_timeout_error(spec, self.inventory_timeout_ms) from None
            if isinstance(exc, PostgreSQLConfigurationError) or (
                type(exc).__name__ == "RuntimeError"
                and "verification connection source is not configured" in str(exc)
            ):
                raise ModelReadyDataError(
                    f"{spec.key}: MODEL_READY_CONTRACT_VERIFICATION_UNAVAILABLE; "
                    "fixed-snapshot verification requires a verified same-origin read-only source"
                ) from None
            raise ModelReadyDataError(
                f"{spec.key}: MODEL_READY_CONTRACT_VERIFICATION_FAILED; "
                "same-origin read-only contract verification failed"
            ) from None

        _require_same_contract(
            spec,
            contract,
            current,
            expected_relation_oid=expected_relation_oid,
        )

    def _query_inventory_stats(
        self,
        spec: ModelSpec,
        contract: Mapping[str, Any],
        sql: str,
        params: tuple[Any, ...],
        *,
        expected_relation_oid: Any = _UNSET,
    ) -> dict[str, Any] | None:
        """Count the view's rows, then confirm ``contract``, under one time limit."""

        if _is_fixed_snapshot(contract):

            def _count_and_capture_origin() -> tuple[
                dict[str, Any] | None, dict[str, Any] | None
            ]:
                stats = self.client.query_one(sql, params)
                caller_identity = _read_session_identity(self.client)
                return stats, caller_identity

            (stats, caller_identity), deadline = self._run_bounded_with_deadline(
                spec, _count_and_capture_origin
            )
            self._verify_contract_in_fresh_snapshot(
                spec,
                contract,
                caller_identity=caller_identity,
                expected_relation_oid=expected_relation_oid,
                deadline=deadline,
            )
            return stats

        def _count_and_reread() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            stats = self.client.query_one(sql, params)
            # Still limited: this can wait for the registry while the
            # statistics statement's lock on the view is held.
            current = self._read_contract(spec)
            return stats, current

        (stats, current), _ = self._run_bounded_with_deadline(spec, _count_and_reread)
        _require_same_contract(
            spec,
            contract,
            current,
            expected_relation_oid=expected_relation_oid,
        )
        return stats

    def _set_statement_timeout(self, milliseconds: int) -> None:
        self.client.query_one(
            "SELECT set_config('statement_timeout', ?, true)", (str(milliseconds),)
        )

    def load(self, spec: ModelSpec, bounds: DataBounds) -> LoadedModelReadyRows:
        inventory = self.inventory(spec)
        if not inventory.loadable:
            missing = ", ".join(inventory.missing_columns) or "eligible labeled rows"
            reason = inventory.blocked_reason or f"missing {missing}"
            raise ModelReadyDataError(
                f"{spec.key}: model-ready relation is not trainable; {reason}"
            )
        selected_columns = list(spec.required_columns)
        if (
            spec.prior_feature_maturity_column
            and spec.prior_feature_maturity_column in inventory.available_columns
            and spec.prior_feature_maturity_column not in selected_columns
        ):
            selected_columns.append(spec.prior_feature_maturity_column)
        columns = ", ".join(selected_columns)
        sql = (
            f"SELECT {columns} FROM {spec.relation} "
            f"WHERE is_training_eligible = true "
            f"AND {spec.label_column} IS NOT NULL "
            f"AND {spec.temporal_column} >= ? "
            f"AND {spec.temporal_column} < ? "
            f"ORDER BY {spec.temporal_column}, entity_id "
            f"LIMIT ?"
        )
        rows = self.client.query(
            sql,
            (bounds.start, bounds.end, bounds.max_rows),
        )
        if not rows:
            raise ModelReadyDataError(
                f"{spec.key}: no eligible labeled rows exist inside the requested bounds"
            )
        _, relation = _relation_parts(spec.relation)
        for row in rows:
            if str(row.get("view_name") or "") != relation:
                raise ModelReadyDataError(
                    f"{spec.key}: loaded row view_name {row.get('view_name')!r} "
                    f"does not match {relation!r}"
                )
            if str(row.get("view_version") or "") != spec.expected_view_version:
                raise ModelReadyDataError(
                    f"{spec.key}: loaded row view_version {row.get('view_version')!r} "
                    f"does not match {spec.expected_view_version!r}"
                )
            if row.get("is_training_eligible") is not True:
                raise ModelReadyDataError(
                    f"{spec.key}: loaded row is not training eligible"
                )
            if (
                spec.prior_feature_maturity_column
                and spec.prior_feature_maturity_column in row
                and row[spec.prior_feature_maturity_column] is None
            ):
                raise ModelReadyDataError(
                    f"{spec.key}: loaded row is missing {spec.prior_feature_maturity_column}"
                )
        import hashlib

        # The fingerprint binds the declared model-ready contract columns. The
        # optional prior-feature maturity guard is projected and NULL-checked
        # above; the installed view version/SQL digest already binds its source.
        query_fingerprint = hashlib.sha256(
            (
                f"{spec.relation}|{','.join(spec.required_columns)}|"
                f"{bounds.start.isoformat()}|{bounds.end.isoformat()}|{bounds.max_rows}"
            ).encode()
        ).hexdigest()
        return LoadedModelReadyRows(
            rows=tuple(rows),
            relation=spec.relation,
            bounds=bounds,
            query_sha256=query_fingerprint,
        )


@dataclass(frozen=True)
class GcsObject:
    bucket: str
    key: str
    generation: str
    size_bytes: int
    metadata: Mapping[str, str]


@runtime_checkable
class GcsTransport(Protocol):
    def upload(
        self,
        *,
        bucket: str,
        key: str,
        data: bytes,
        content_type: str,
        metadata: Mapping[str, str],
    ) -> GcsObject: ...

    def download(self, *, bucket: str, key: str) -> bytes: ...

    def head(self, *, bucket: str, key: str) -> GcsObject | None: ...


class GoogleCloudStorageTransport:
    def __init__(self, client: Any | None = None) -> None:
        if client is None:
            try:
                from google.cloud import storage

                client = storage.Client()
            except Exception as exc:
                raise ModelTrainingConfigurationError(
                    "Google Cloud Storage client requires workload identity "
                    "and google-cloud-storage"
                ) from exc
        self.client = client

    def upload(
        self,
        *,
        bucket: str,
        key: str,
        data: bytes,
        content_type: str,
        metadata: Mapping[str, str],
    ) -> GcsObject:
        blob = self.client.bucket(bucket).blob(key)
        blob.metadata = dict(metadata)
        try:
            blob.upload_from_string(
                data,
                content_type=content_type,
                if_generation_match=0,
                checksum="crc32c",
            )
        except Exception:
            existing = self.head(bucket=bucket, key=key)
            expected = metadata.get("sha256")
            if existing is None or existing.metadata.get("sha256") != expected:
                raise
            return existing
        blob.reload()
        return _blob_to_object(bucket, key, blob)

    def download(self, *, bucket: str, key: str) -> bytes:
        return bytes(self.client.bucket(bucket).blob(key).download_as_bytes())

    def head(self, *, bucket: str, key: str) -> GcsObject | None:
        blob = self.client.bucket(bucket).blob(key)
        try:
            blob.reload()
        except Exception as exc:
            if type(exc).__name__ in {"NotFound", "NoSuchKey"}:
                return None
            raise
        return _blob_to_object(bucket, key, blob)


@dataclass
class GcsArtifactStore:
    root_uri: str
    transport: GcsTransport
    _records: dict[str, ArtifactRecord] = field(default_factory=dict)

    def __post_init__(self) -> None:
        parsed = urlparse(self.root_uri)
        if parsed.scheme.lower() != "gs" or not parsed.netloc or not parsed.path.strip("/"):
            raise ModelTrainingConfigurationError(
                "GCS artifact store requires a dedicated gs:// bucket prefix"
            )
        self.bucket = parsed.netloc
        self.prefix = parsed.path.strip("/")

    @classmethod
    def from_environment(cls, root_uri: str) -> GcsArtifactStore:
        return cls(
            root_uri=root_uri,
            transport=GoogleCloudStorageTransport(),
        )

    def put_artifact(
        self,
        *,
        model_name: str,
        version: str,
        kind: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, Any] | None = None,
    ) -> ArtifactRecord:
        digest = compute_content_digest(data)
        digest_hex = digest.removeprefix("sha256:")
        artifact_id = make_artifact_id(model_name, version, str(kind))
        key = (
            f"{self.prefix}/models/{_path_token(model_name)}/"
            f"{_path_token(version)}/{_path_token(str(kind))}/sha256/{digest_hex}"
        )
        safe_metadata = {
            "sha256": digest,
            "artifact_id": artifact_id,
            "model_name": model_name,
            "model_version": version,
            "artifact_kind": str(kind),
        }
        uploaded = self.transport.upload(
            bucket=self.bucket,
            key=key,
            data=bytes(data),
            content_type=content_type,
            metadata=safe_metadata,
        )
        uri = f"gs://{self.bucket}/{key}"
        record = ArtifactRecord(
            artifact_id=artifact_id,
            model_name=model_name,
            version=version,
            kind=str(kind),
            content_digest=digest,
            size_bytes=len(data),
            content_type=content_type,
            uri=uri,
            metadata={
                **dict(metadata or {}),
                "gcs_generation": uploaded.generation,
                "artifact_sha256": digest,
            },
        )
        self._records[artifact_id] = record
        if not self.verify(artifact_id):
            raise ModelReadyDataError(f"GCS artifact verification failed for {artifact_id}")
        return record

    def get_artifact(self, artifact_id: str) -> ArtifactRecord | None:
        return self._records.get(artifact_id)

    def open_artifact(self, artifact_id: str) -> bytes | None:
        record = self.get_artifact(artifact_id)
        if record is None:
            return None
        parsed = urlparse(record.uri)
        return self.transport.download(bucket=parsed.netloc, key=parsed.path.lstrip("/"))

    def list_artifacts(self, model_name: str) -> list[ArtifactRecord]:
        return [record for record in self._records.values() if record.model_name == model_name]

    def list_artifacts_for_version(
        self,
        model_name: str,
        version: str,
    ) -> list[ArtifactRecord]:
        return [record for record in self.list_artifacts(model_name) if record.version == version]

    def restore_artifact(self, artifact_id: str, record: ArtifactRecord | None) -> None:
        if record is None:
            self._records.pop(artifact_id, None)
            return
        if (
            record.artifact_id != artifact_id
            or not self.verify_uri(record.uri, record.content_digest)
        ):
            raise ValueError(f"artifact {artifact_id!r} cannot be restored to {record.uri!r}")
        self._records[artifact_id] = record

    def verify(self, artifact_id: str) -> bool:
        record = self.get_artifact(artifact_id)
        if record is None:
            return False
        parsed = urlparse(record.uri)
        obj = self.transport.head(bucket=parsed.netloc, key=parsed.path.lstrip("/"))
        if obj is None or obj.metadata.get("sha256") != record.content_digest:
            return False
        payload = self.transport.download(
            bucket=parsed.netloc,
            key=parsed.path.lstrip("/"),
        )
        return compute_content_digest(payload) == record.content_digest

    def verify_uri(self, uri: str, content_digest: str) -> bool:
        parsed = urlparse(uri)
        key = parsed.path.lstrip("/")
        if (
            parsed.scheme.lower() != "gs"
            or parsed.netloc != self.bucket
            or not key.startswith(f"{self.prefix}/")
        ):
            return False
        obj = self.transport.head(bucket=self.bucket, key=key)
        if obj is None or obj.metadata.get("sha256") != content_digest:
            return False
        payload = self.transport.download(bucket=self.bucket, key=key)
        return compute_content_digest(payload) == content_digest


def _blocked_inventory(
    spec: ModelSpec,
    *,
    registry_exists: bool,
    reason: str,
    contract_version: str | None = None,
    installer_sha256: str | None = None,
) -> ModelReadyInventory:
    return ModelReadyInventory(
        model_key=spec.key,
        relation=spec.relation,
        contract_registry_exists=registry_exists,
        contract_version=contract_version,
        contract_trainable=False,
        blocked_reason=reason,
        relation_exists=False,
        available_columns=(),
        missing_columns=spec.required_columns,
        eligible_row_count=0,
        labeled_row_count=0,
        temporal_min=None,
        temporal_max=None,
        installer_sha256=installer_sha256,
    )


def _is_fixed_snapshot(contract: Mapping[str, Any]) -> bool:
    return str(contract.get("transaction_isolation") or "").lower() in {
        "repeatable read",
        "serializable",
    }


def _contract_fingerprint(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value for key, value in row.items() if key not in _SESSION_METADATA_KEYS
    }


def _remaining_timeout_ms(deadline: float) -> int:
    return int((deadline - time.monotonic()) * 1000)


def _inventory_timeout_error(spec: ModelSpec, ceiling_ms: int) -> ModelReadyDataError:
    return ModelReadyDataError(
        f"{spec.key}: MODEL_READY_INVENTORY_TIMEOUT; the {spec.relation} inventory "
        f"was cancelled (ceiling {ceiling_ms} ms) and no counts are known"
    )


def _is_verification_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if _sqlstate(exc) in {_QUERY_CANCELED, _LOCK_NOT_AVAILABLE}:
        return True
    message = str(exc).lower()
    return "timeout expired" in message or "timed out" in message


def _read_session_identity(client: QueryClient) -> dict[str, Any] | None:
    return client.query_one(
        "SELECT "
        "current_setting('transaction_isolation') AS transaction_isolation, "
        "current_setting('transaction_read_only') AS transaction_read_only, "
        "pg_catalog.pg_postmaster_start_time()::text AS postmaster_start_time, "
        "CASE "
        "WHEN pg_catalog.has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE') "
        "THEN (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) "
        "ELSE NULL "
        "END AS system_identifier, "
        "pg_catalog.inet_server_addr()::text AS server_addr, "
        "pg_catalog.inet_server_port()::text AS server_port, "
        "current_database() AS database_name, "
        "(SELECT oid::text FROM pg_catalog.pg_database WHERE datname = current_database()) "
        "AS database_oid, "
        "session_user::text AS session_user, "
        "current_user::text AS current_user, "
        "current_setting('row_security') AS row_security, "
        "current_setting('app.tenant_id', true) AS app_tenant_id, "
        "current_setting('search_path') AS search_path, "
        "("
        "SELECT cls.oid::text "
        "FROM pg_catalog.pg_class AS cls "
        "JOIN pg_catalog.pg_namespace AS ns ON ns.oid = cls.relnamespace "
        "WHERE ns.nspname = 'model_ready' AND cls.relname = 'view_contracts'"
        ") AS registry_oid"
    )


def _require_same_contract(
    spec: ModelSpec,
    contract: Mapping[str, Any],
    current: Mapping[str, Any] | None,
    *,
    expected_relation_oid: Any = _UNSET,
) -> None:
    """Refuse what was read from the view unless ``contract`` still describes it.

    A view and its registry row are replaced in one commit, so a view read that saw
    a later installation is always followed by a different registry row (or tuple
    version / relation OID / recursive view-tree fingerprint), or in a fixed snapshot
    by a mismatch when rechecked in a fresh same-origin READ COMMITTED, READ ONLY
    transaction.
    """
    relation_changed = (
        expected_relation_oid is not _UNSET
        and current is not None
        and "relation_oid" in current
        and current.get("relation_oid") != expected_relation_oid
    )
    if (
        current is None
        or _contract_fingerprint(current) != _contract_fingerprint(contract)
        or relation_changed
    ):
        raise ModelReadyDataError(
            f"{spec.key}: MODEL_READY_CONTRACT_CHANGED; {spec.relation} was reinstalled "
            "or disabled during its inventory, or since the caller's transaction "
            "snapshot, and no counts are known"
        )


def _sqlstate(exc: BaseException) -> str | None:
    """Extract a PostgreSQL SQLSTATE from psycopg, psycopg2, or pg8000 exceptions."""
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if isinstance(sqlstate, str) and sqlstate:
        return sqlstate
    if exc.args:
        first = exc.args[0]
        if isinstance(first, Mapping):
            code = first.get("C")
            if isinstance(code, str) and code:
                return code
        if isinstance(first, BaseException) and first is not exc:
            return _sqlstate(first)
    return None


def _installer_digest(contract: Mapping[str, Any]) -> str | None:
    digest = str(contract.get("installer_sha256") or "")
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else None


def _relation_parts(value: str) -> tuple[str, str]:
    parts = value.split(".")
    if len(parts) != 2 or any(not _IDENTIFIER.fullmatch(part) for part in parts):
        raise ModelTrainingConfigurationError(
            f"model-ready relation {value!r} is not a safe schema-qualified identifier"
        )
    return parts[0], parts[1]


def _path_token(value: str) -> str:
    token = re.sub(r"[^a-zA-Z0-9_.-]", "-", value).strip(".-")
    if not token:
        raise ModelTrainingConfigurationError("artifact path token is empty")
    return token


def _text_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _blob_to_object(bucket: str, key: str, blob: Any) -> GcsObject:
    return GcsObject(
        bucket=bucket,
        key=key,
        generation=str(blob.generation),
        size_bytes=int(blob.size or 0),
        metadata=dict(blob.metadata or {}),
    )


__all__ = [
    "EXCLUSION_REASON_CODES",
    "INVENTORY_STATEMENT_TIMEOUT_MS",
    "GcsArtifactStore",
    "GcsObject",
    "GcsTransport",
    "GoogleCloudStorageTransport",
    "InventoryObservation",
    "LoadedModelReadyRows",
    "ModelReadyDataError",
    "ModelReadyInventory",
    "ModelReadySource",
    "PostgresModelReadySource",
    "QueryClient",
]
