"""Data-only PostgreSQL contract for the approved Staging snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from product_ops.deployment.release_manifest import SNAPSHOT_GCS_URI_PATTERN

if TYPE_CHECKING:
    from shared.infrastructure.persistence.postgresql import PostgresEngine

# The prepared database uses the ordinary application writers. This projection
# retains those approved rows and leaves account, session, job and raw-source
# tables out of the native snapshot.
_BASE_EXPORT_COLUMNS = {
    "core.tenants": b"tenant_id tenant_name status created_at updated_at",
    "core.brands": (
        b"brand_id tenant_id brand_code brand_name brand_type brand_capture_group status created_at updated_at"
    ),
    "core.address_locations": (
        b"address_id tenant_id raw_address normalized_address city district village road latitude longitude geom "
        b"geocode_precision geocode_confidence h3_res_8 h3_res_9 h3_res_10 manual_override_flag "
        b"created_at updated_at revision"
    ),
    "core.stores": (
        b"store_id tenant_id brand_id source_store_id store_name store_status ownership_type store_format_code "
        b"opened_on closed_on address_id region_code service_start_time service_end_time effective_from "
        b"effective_to is_current created_at updated_at"
    ),
    "operations.interventions": (
        b"intervention_id store_id intervention_type trigger_alert_id eligibility_status action_set_json "
        b"approved_action_json start_time end_time observation_start_time observation_end_time status "
        b"created_at updated_at predecessor_id replacement_id adjustment_json"
    ),
    "odp_runtime.durable_sequences": b"name counter",
    "odp_runtime.durable_documents": b"collection doc_id group_key seq ordinal correlation_id data created_at",
    "odp_runtime.durable_audit_events": (
        b"seq event_id event_type actor action resource outcome correlation_id job_id metadata_json occurred_at "
        b"sequence previous_hash event_hash signature_key_id signature_version signature_alg worm_sink_id"
    ),
}

# The native UAT snapshot contains data for the existing application schema.
# Importing SQL through Cloud SQL must not create schemas or run arbitrary SQL.
# Preserve the fields consumed by the canonical Forecast views. Source
# documents, member identifiers, serial numbers, and raw error bodies are not
# part of this projection. The approved snapshot supplies the source provenance.
_FORECAST_COPY_COLUMNS = {
    "core.machines": (
        b"machine_id store_id source_machine_id machine_status effective_from effective_to updated_at"
    ),
    "core.transactions": (
        b"transaction_id store_id machine_id event_time observation_time "
        b"ingested_at net_amount currency transaction_status source_system"
    ),
    "data_plane.ingestion_runs": (
        b"run_id source_database source_kind partition_key status resumed_from final_cursor window_start "
        b"window_end processed_count valid_loaded quarantined_count reconciled partition_complete started_at "
        b"finished_at reference_snapshot_ids reference_snapshot_finished_at"
    ),
    "data_plane.canonical_lineage": (
        b"source_snapshot_id source_kind source_id content_sha256 run_id tenant_id canonical_table canonical_id "
        b"projected_at source_version reference_store_id"
    ),
    "data_plane.transaction_authority": (
        b"transaction_id source_kind authority_rank source_snapshot_id updated_at"
    ),
    "data_plane.quarantined_records": (
        b"source_snapshot_id source_kind source_id content_sha256 run_id partition_key reason_code reason_detail "
        b"quarantined_at resolved_at"
    ),
    "data_plane.tombstones": (
        b"tenant_id entity_type entity_id source_version purged_at propagation_mode tombstone_hash "
        b"source_snapshot_id run_id first_observed_at updated_at"
    ),
}
STAGING_SNAPSHOT_FORECAST_TABLES = frozenset(_FORECAST_COPY_COLUMNS)
_FORECAST_VETO_TABLES = frozenset({"data_plane.quarantined_records", "data_plane.tombstones"})
_FORECAST_REFERENCE_KINDS = frozenset({b"place", b"device"})
_FORECAST_HISTORY_KINDS = _FORECAST_REFERENCE_KINDS | {b"orders", b"transaction", b"trade"}
_FORECAST_UUID = rb"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_FORECAST_REFERENCE_ARRAY = re.compile(rb"\{" + _FORECAST_UUID + rb"(?:," + _FORECAST_UUID + rb")*\}")
_FORECAST_STORE_COLUMNS = frozenset(b"store_id source_store_id store_status opened_on closed_on effective_from "
                                     b"effective_to is_current updated_at".split())
STAGING_SNAPSHOT_TENANT_TABLES = frozenset({
    "core.address_locations", "core.brands", "core.stores", "core.tenants", "workflow.decision_policies",
    "data_plane.canonical_lineage", "data_plane.tombstones",
})
STAGING_SNAPSHOT_STORE_SCOPE_TABLES = frozenset({
    "operations.interventions", "core.machines", "core.transactions",
})
STAGING_SNAPSHOT_COPY_TABLES = (
    frozenset(_BASE_EXPORT_COLUMNS) | STAGING_SNAPSHOT_FORECAST_TABLES | {"workflow.decision_policies"}
)
_STAGING_SNAPSHOT_COPY = re.compile(
    rb"COPY ([a-z_]+\.[a-z_]+) \(([a-z_][a-z0-9_]*(?:, [a-z_][a-z0-9_]*)*)\) FROM stdin;"
)
_STAGING_SNAPSHOT_SEQUENCE = re.compile(
    rb"SELECT pg_catalog\.setval\('odp_runtime\.durable_(?:audit_events|evidence_bundles)_seq_seq', [0-9]+, (?:true|false)\);"
)
_STAGING_SNAPSHOT_SETTINGS = frozenset({
    b"SET statement_timeout = 0;", b"SET lock_timeout = 0;", b"SET idle_in_transaction_session_timeout = 0;",
    b"SET client_encoding = 'UTF8';", b"SET standard_conforming_strings = on;", b"SET check_function_bodies = false;",
    b"SET xmloption = content;", b"SET client_min_messages = warning;", b"SET row_security = off;",
    b"SELECT pg_catalog.set_config('search_path', '', false);",
})


class StagingSnapshotValidationError(RuntimeError):
    """The admitted bytes do not meet the Staging import contract."""


def staging_snapshot_uri_error(uri: str) -> str | None:
    if uri.endswith("/") or not SNAPSHOT_GCS_URI_PATTERN.fullmatch(uri):
        return "Staging snapshot requires an unambiguous GCS object URI with a separate generation"
    if not uri.endswith(".sql"):
        return "Staging snapshot import requires a native data-only SQL object"
    return None


def valid_staging_snapshot_counts(counts: object, *, require_forecast: bool) -> bool:
    return (
        isinstance(counts, Mapping)
        and counts.get("core.tenants") == 1
        and all(
            table in STAGING_SNAPSHOT_COPY_TABLES
            and type(count) is int
            and (count > 0 or (count == 0 and table in _FORECAST_VETO_TABLES))
            for table, count in counts.items()
        )
        and (STAGING_SNAPSHOT_FORECAST_TABLES.issubset(counts) if require_forecast
             else STAGING_SNAPSHOT_FORECAST_TABLES.isdisjoint(counts))
        and counts.get("core.stores", 0) >= 10
        and counts.get("odp_runtime.durable_documents", 0) > 0
    )


def validate_staging_snapshot_sql(
    stream: Iterable[bytes], *, tenant_id: str, content_sha256: str, require_forecast: bool = False,
) -> dict[str, int]:
    """Check the held raw bytes and the data-only SQL contract before Cloud SQL sees them."""
    tenant = str(uuid.UUID(tenant_id)).encode("ascii")
    digest = hashlib.sha256()
    table = ""
    counts: dict[str, int] = {}
    column_count = 0
    tenant_column: int | None = None
    source_kind_column: int | None = None
    source_database_column: int | None = None
    reference_member_column: int | None = None
    masked_reason_column: int | None = None
    roster_kinds: set[bytes] = set()
    store_columns: frozenset[bytes] = frozenset()
    for raw in stream:
        digest.update(raw)
        if b"\0" in raw or b"\r" in raw or not raw.endswith(b"\n"):
            raise StagingSnapshotValidationError("Staging snapshot must use native PostgreSQL text COPY with LF line endings")
        line = raw[:-1]
        if table:
            if line == b"\\.":
                table = ""
                continue
            cells = line.split(b"\t")
            if len(cells) != column_count or (len(line) - len(line.rstrip(b"\\"))) % 2:
                raise StagingSnapshotValidationError("Staging snapshot contains an invalid COPY row")
            if tenant_column is not None and cells[tenant_column] != tenant:
                raise StagingSnapshotValidationError("Staging snapshot COPY rows are outside the bound release tenant")
            if source_kind_column is not None:
                kind = cells[source_kind_column]
                allowed_kinds = {b"orders"} if table == "data_plane.transaction_authority" else _FORECAST_HISTORY_KINDS
                if kind not in allowed_kinds:
                    raise StagingSnapshotValidationError("Staging Forecast snapshot contains an unsupported source kind")
                if (reference_member_column is not None and kind in _FORECAST_REFERENCE_KINDS
                        and _FORECAST_REFERENCE_ARRAY.fullmatch(cells[reference_member_column])):
                    roster_kinds.add(kind)
            if source_database_column is not None and cells[source_database_column] != b"fongniao_prod":
                raise StagingSnapshotValidationError("Staging Forecast snapshot contains a different source database")
            if masked_reason_column is not None and cells[masked_reason_column] != b"masked":
                raise StagingSnapshotValidationError("Staging Forecast quarantine detail must be masked")
            counts[table] += 1
            continue
        if not line or line.startswith(b"--") or line in _STAGING_SNAPSHOT_SETTINGS:
            continue
        if _STAGING_SNAPSHOT_SEQUENCE.fullmatch(line):
            continue
        copy = _STAGING_SNAPSHOT_COPY.fullmatch(line)
        if copy is None:
            raise StagingSnapshotValidationError("Staging snapshot contains a statement outside the data-only contract")
        table_name, column_list = copy.groups()
        table = table_name.decode("ascii")
        if table not in STAGING_SNAPSHOT_COPY_TABLES or table in counts:
            raise StagingSnapshotValidationError("Staging snapshot COPY table is unavailable in the data-only contract")
        forecast_columns = _FORECAST_COPY_COLUMNS.get(table)
        if forecast_columns is not None and not require_forecast:
            raise StagingSnapshotValidationError("Staging Forecast COPY tables require the Full release profile")
        counts[table] = 0
        columns = column_list.split(b", ")
        column_set = frozenset(columns)
        if len(column_set) != len(columns):
            raise StagingSnapshotValidationError("Staging snapshot contains duplicate COPY columns")
        if forecast_columns is not None and column_set != frozenset(forecast_columns.split()):
            raise StagingSnapshotValidationError("Staging Forecast COPY columns do not match the masked projection")
        if table == "core.stores":
            store_columns = column_set
        column_count = len(columns)
        tenant_column = columns.index(b"tenant_id") if b"tenant_id" in columns else None
        source_kind_column = None
        if forecast_columns is not None:
            source_field = b"entity_type" if table == "data_plane.tombstones" else b"source_kind"
            if source_field in column_set:
                source_kind_column = columns.index(source_field)
        source_database_column = columns.index(b"source_database") if table == "data_plane.ingestion_runs" else None
        reference_member_column = (
            columns.index(b"reference_snapshot_ids") if table == "data_plane.ingestion_runs" else None
        )
        masked_reason_column = columns.index(b"reason_detail") if table == "data_plane.quarantined_records" else None
        if table in STAGING_SNAPSHOT_TENANT_TABLES and tenant_column is None:
            raise StagingSnapshotValidationError("Staging snapshot lacks the bound tenant column")
        if table == "operations.interventions" and b"store_id" not in columns:
            raise StagingSnapshotValidationError("Staging snapshot intervention lacks its tenant-scoped store reference")
    if table:
        raise StagingSnapshotValidationError("Staging snapshot contains an unfinished COPY block")
    if not valid_staging_snapshot_counts(counts, require_forecast=require_forecast):
        if require_forecast:
            raise StagingSnapshotValidationError(
                "Full Staging snapshot requires the complete Forecast projection and complete tenant, "
                "store, and native business data"
            )
        raise StagingSnapshotValidationError("Staging snapshot must contain complete tenant, store, and native business data")
    if require_forecast:
        if not _FORECAST_STORE_COLUMNS.issubset(store_columns):
            raise StagingSnapshotValidationError("Staging Forecast COPY requires the complete store scope columns")
        if roster_kinds != _FORECAST_REFERENCE_KINDS:
            raise StagingSnapshotValidationError("Staging Forecast COPY requires place and device roster evidence")
    if f"sha256:{digest.hexdigest()}" != content_sha256:
        raise StagingSnapshotValidationError("Staging snapshot content SHA-256 does not match the admitted manifest")

    return counts



def verify_staging_snapshot_schema(engine: PostgresEngine) -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from apps.cli.oday_cli.ops import DEFAULT_ALEMBIC_CONFIG
    from shared.infrastructure.persistence.assisted_listing_intake import validate_required_tables

    engine.validate_schema()
    validate_required_tables(engine)
    config = Config(DEFAULT_ALEMBIC_CONFIG.as_posix())
    expected_head = ScriptDirectory.from_config(config).get_current_head()
    versions = engine.query("SELECT version_num FROM public.oday_plus_alembic_version")
    if not expected_head or versions != [{"version_num": expected_head}]:
        raise StagingSnapshotValidationError("Snapshot database does not report the release's migration head")
    return expected_head


def verify_staging_snapshot_tenant(engine: PostgresEngine, *, tenant_id: str) -> None:
    expected = {"tenant_id": str(uuid.UUID(tenant_id))}
    if engine.query("SELECT tenant_id FROM core.tenants LIMIT 2") != [expected]:
        raise StagingSnapshotValidationError("Snapshot database does not contain exactly the release tenant")

# Digest of the seven stock rows from the native tenant-insert triggers at this
# schema head (0034 closes four-light v1 at 2026-12-21 and adds v2). Ignore
# only tenant-derived keys and the row creation clock.
_SEEDED_POLICY_DIGEST = "91cec169cda949d8d66edeccbb16116e28df0a21285778ca827a05db6966a54f"


def verify_staging_seeded_policies(engine: PostgresEngine, *, tenant_id: str) -> None:
    rows = engine.query(
        """
        SELECT (to_jsonb(policy) - ARRAY['tenant_id', 'policy_version_id', 'created_at', 'rollback_policy_version'])
               || jsonb_build_object('rollback_policy_label', split_part(rollback_policy_version, ':', 1)) AS policy
        FROM workflow.decision_policies AS policy
        WHERE tenant_id = ?::uuid
        ORDER BY policy_label COLLATE "C"
        """,
        (tenant_id,),
    )
    payload = json.dumps(
        [json.loads(row["policy"]) for row in rows], ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    if hashlib.sha256(payload).hexdigest() != _SEEDED_POLICY_DIGEST:
        raise StagingSnapshotValidationError("Snapshot decision policies differ from the native tenant defaults")


def verify_staging_snapshot_audit(engine: PostgresEngine, *, runtime_sink_id: str | None = None) -> None:
    """Check the prepared audit scope or the restored runtime's full delivery facts."""
    from shared.audit.backlog import AuditBacklogUnavailable, DurableAuditBacklog
    from shared.audit.durable_delivery import COLLECTION as DURABLE_DELIVERY
    from shared.audit.platform_flag_delivery import COLLECTION as PLATFORM_DELIVERY
    from shared.audit.retained_delivery import COLLECTION as RETAINED_DELIVERY
    from shared.infrastructure.persistence.audit_log import DurableAuditLog

    if not DurableAuditLog(engine).verify_chain().ok:
        raise StagingSnapshotValidationError("Snapshot audit events do not form a valid audit chain")
    if runtime_sink_id is not None:
        try:
            DurableAuditBacklog(engine, runtime_sink_id).all_tenants()
        except AuditBacklogUnavailable as exc:
            raise StagingSnapshotValidationError("Snapshot audit delivery cannot be verified") from exc
        return
    # A stored event or delivery intent cannot substitute for its original
    # queued job and immutable sink. The prepared projection transports neither.
    if engine.query_one(
        """
        SELECT 1 AS linked
        FROM odp_runtime.durable_audit_events
        WHERE metadata_json ->> 'audit_delivery_job_type' IS NOT NULL
           OR metadata_json ->> 'retained_delivery_job_type' IS NOT NULL
        UNION ALL
        SELECT 1 AS linked
        FROM odp_runtime.durable_documents
        WHERE collection = ?
           OR starts_with(collection, ?)
           OR starts_with(collection, ?)
        LIMIT 1
        """,
        (PLATFORM_DELIVERY, DURABLE_DELIVERY + ".tenant.", RETAINED_DELIVERY + ".tenant."),
    ) is not None:
        raise StagingSnapshotValidationError(
            "Snapshot audit depends on source delivery state; use the original retained audit export"
        )


def verify_staging_forecast_scope(engine: PostgresEngine, *, tenant_id: str) -> None:
    """Verify imported links using the already-bound target database."""
    from apps.data_platform.contracts import SourceKind
    from apps.data_platform.deletion import TRANSACTION_AUTHORITY_RANKS

    result = engine.query_one(
        """
        WITH scoped_entities AS (
            SELECT 'core.stores' AS canonical_table, 'place' AS source_kind,
                   store_id AS canonical_id, store_id
            FROM core.stores WHERE tenant_id = ?::uuid
            UNION ALL
            SELECT 'core.machines', 'device', machine.machine_id, machine.store_id
            FROM core.machines AS machine
            JOIN core.stores AS store USING (store_id) WHERE store.tenant_id = ?::uuid
            UNION ALL
            SELECT 'core.transactions', 'orders', txn.transaction_id, txn.store_id
            FROM core.transactions AS txn
            JOIN core.stores AS store USING (store_id) WHERE store.tenant_id = ?::uuid
        ), latest_references AS (
            SELECT DISTINCT ON (source_kind) source_kind, reference_snapshot_ids
            FROM data_plane.ingestion_runs
            WHERE source_database = 'fongniao_prod' AND source_kind IN ('place', 'device')
            ORDER BY source_kind, started_at DESC, run_id
        )
        SELECT NOT (
            EXISTS (
                SELECT 1 FROM core.transactions AS txn
                LEFT JOIN core.machines AS machine USING (machine_id)
                LEFT JOIN data_plane.transaction_authority AS authority USING (transaction_id)
                WHERE txn.source_system IS DISTINCT FROM 'fongniao_prod'
                   OR authority.transaction_id IS NULL
                   OR (txn.machine_id IS NOT NULL AND machine.store_id IS DISTINCT FROM txn.store_id)
            )
            OR EXISTS (
                SELECT 1 FROM data_plane.canonical_lineage AS link
                JOIN data_plane.ingestion_runs AS run USING (run_id)
                LEFT JOIN scoped_entities AS entity
                  ON entity.canonical_table = link.canonical_table
                 AND entity.canonical_id = link.canonical_id
                 AND (
                     entity.source_kind = link.source_kind OR
                     (entity.canonical_table = 'core.transactions' AND link.source_kind IN ('transaction', 'trade'))
                 )
                WHERE entity.canonical_id IS NULL
                   OR run.source_database IS DISTINCT FROM 'fongniao_prod'
                   OR run.source_kind IS DISTINCT FROM link.source_kind
                   OR (link.reference_store_id IS NOT NULL AND link.reference_store_id <> entity.store_id)
            )
            OR EXISTS (
                SELECT 1 FROM data_plane.transaction_authority AS authority
                LEFT JOIN data_plane.canonical_lineage AS link
                  ON link.source_snapshot_id = authority.source_snapshot_id
                 AND link.canonical_id = authority.transaction_id
                 AND link.source_kind = authority.source_kind
                 AND link.canonical_table = 'core.transactions'
                WHERE link.source_snapshot_id IS NULL
                   OR authority.source_kind IS DISTINCT FROM 'orders'
                   OR authority.authority_rank <> ?
            )
            OR (SELECT count(*) FROM latest_references WHERE cardinality(reference_snapshot_ids) > 0) <> 2
            OR EXISTS (
                SELECT 1 FROM data_plane.ingestion_runs
                WHERE source_database IS DISTINCT FROM 'fongniao_prod'
            )
            OR EXISTS (
                SELECT 1 FROM latest_references AS reference
                CROSS JOIN LATERAL unnest(reference.reference_snapshot_ids) AS member(snapshot_id)
                LEFT JOIN data_plane.canonical_lineage AS link
                  ON link.source_snapshot_id = member.snapshot_id AND link.source_kind = reference.source_kind
                GROUP BY reference.source_kind, member.snapshot_id
                HAVING count(link.source_snapshot_id) <> 1
                    OR (reference.source_kind = 'device'
                        AND count(link.reference_store_id) <> 1)
            )
            OR EXISTS (
                SELECT 1 FROM data_plane.quarantined_records AS quarantine
                JOIN data_plane.ingestion_runs AS run USING (run_id)
                WHERE quarantine.source_kind IS DISTINCT FROM run.source_kind
                   OR quarantine.partition_key IS DISTINCT FROM run.partition_key
            )
            OR EXISTS (
                SELECT 1 FROM data_plane.tombstones AS tombstone
                JOIN data_plane.ingestion_runs AS run USING (run_id)
                WHERE tombstone.entity_type IS DISTINCT FROM run.source_kind
            )
        ) AS valid
        """,
        (tenant_id, tenant_id, tenant_id, TRANSACTION_AUTHORITY_RANKS[SourceKind.ORDERS]),
    )
    if result != {"valid": True}:
        raise StagingSnapshotValidationError("Staging Forecast scope or lineage does not match the release database")


_EXPORT_ORDER_KEYS = {
    "data_plane.canonical_lineage": b"source_snapshot_id canonical_table canonical_id",
    "data_plane.tombstones": b"tenant_id entity_type entity_id",
    "odp_runtime.durable_documents": b"collection doc_id",
}


def export_prepared_staging_snapshot(
    database_url: str, *, tenant_id: str, destination: Path,
) -> tuple[str, dict[str, int]]:
    """Freeze an approved, already-masked, release-owned database into native COPY."""
    from psycopg import sql

    from shared.infrastructure.persistence.postgresql import (
        PostgresEngine,
        expected_session_target,
        verify_session_target,
    )

    if expected_session_target() is None:
        raise StagingSnapshotValidationError("The prepared snapshot database and role must be configured")
    if destination.exists() or destination.is_symlink():
        raise StagingSnapshotValidationError("The snapshot output already exists")
    if destination.suffix != ".sql":
        raise StagingSnapshotValidationError("The native snapshot output must be a .sql file")

    engine = PostgresEngine(database_url, bootstrap=False, validate_schema=False)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w+b", dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
            with engine.transaction(), engine._connection() as connection:
                engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                verify_session_target(connection)
                engine.execute("SET LOCAL TIME ZONE 'UTC'")
                engine.execute("SET LOCAL DateStyle TO ISO, YMD")
                engine.execute("SET LOCAL bytea_output TO 'hex'")
                # A row-level policy that would hide data makes this export fail.
                engine.execute("SET LOCAL row_security TO off")
                verify_staging_snapshot_schema(engine)
                verify_staging_snapshot_tenant(engine, tenant_id=tenant_id)
                verify_staging_seeded_policies(engine, tenant_id=tenant_id)
                verify_staging_snapshot_audit(engine)
                verify_staging_forecast_scope(engine, tenant_id=tenant_id)
                for table in sorted(STAGING_SNAPSHOT_TENANT_TABLES):
                    identifier = sql.Identifier(*table.split("."))
                    foreign = connection.execute(
                        sql.SQL("SELECT 1 FROM {} WHERE tenant_id IS DISTINCT FROM %s::uuid LIMIT 1").format(identifier),
                        (tenant_id,),
                    ).fetchone()
                    if foreign is not None:
                        raise StagingSnapshotValidationError("Prepared snapshot has rows outside the release tenant")
                # The current native scope does not contain operations.alerts.
                if engine.query_one(
                    "SELECT 1 AS unsupported FROM operations.interventions WHERE trigger_alert_id IS NOT NULL LIMIT 1"
                ) is not None:
                    raise StagingSnapshotValidationError("Prepared snapshot has an intervention with an out-of-scope alert")
                for table, projection in (_BASE_EXPORT_COLUMNS | _FORECAST_COPY_COLUMNS).items():
                    fields = projection.split()
                    identifier = sql.Identifier(*table.split("."))
                    query = sql.SQL("COPY (SELECT {} FROM {} ORDER BY {}) TO STDOUT").format(
                        sql.SQL(", ").join(sql.Identifier(field.decode()) for field in fields),
                        identifier,
                        sql.SQL(", ").join(sql.Identifier(field.decode()) for field in
                                           _EXPORT_ORDER_KEYS.get(table, fields[0]).split()),
                    )
                    with connection.cursor() as cursor, cursor.copy(query) as stream:
                        first = stream.read()
                        if not first and table not in STAGING_SNAPSHOT_FORECAST_TABLES:
                            continue
                        output.write(b"COPY " + table.encode() + b" (" + b", ".join(fields) + b") FROM stdin;\n")
                        if first:
                            output.write(first)
                        for row in stream:
                            output.write(row)
                        output.write(b"\\.\n")
                audit = engine.query_one("SELECT max(seq) AS high FROM odp_runtime.durable_audit_events")
                if audit is not None and audit["high"] is not None:
                    output.write(
                        b"SELECT pg_catalog.setval('odp_runtime.durable_audit_events_seq_seq', "
                        + str(audit["high"]).encode("ascii") + b", true);\n"
                    )
            output.seek(0)
            content_sha256 = f"sha256:{hashlib.file_digest(output, 'sha256').hexdigest()}"
            output.seek(0)
            counts = validate_staging_snapshot_sql(
                output, tenant_id=tenant_id, content_sha256=content_sha256, require_forecast=True,
            )
        os.link(temporary, destination)
        return content_sha256, counts
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        engine.close()
