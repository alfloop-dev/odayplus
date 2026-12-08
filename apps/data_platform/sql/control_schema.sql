-- ODay Plus production Mongo -> PostgreSQL data-plane control schema.
-- The installer substitutes {{control_schema}} with a validated SQL identifier.

CREATE SCHEMA IF NOT EXISTS {{control_schema}};

CREATE TABLE IF NOT EXISTS {{control_schema}}.ingestion_runs (
    run_id UUID PRIMARY KEY,
    source_database TEXT NOT NULL CHECK (source_database = 'fongniao_prod'),
    source_kind TEXT NOT NULL,
    partition_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('RUNNING', 'SUCCEEDED', 'FAILED', 'RECONCILIATION_FAILED')
    ),
    resumed_from TEXT,
    final_cursor TEXT,
    -- NULL for legacy/non-extraction metadata and snapshot source kinds.
    -- These are the actual source query bounds, not dates inferred from labels.
    window_start TIMESTAMPTZ,
    window_end TIMESTAMPTZ,
    processed_count BIGINT NOT NULL DEFAULT 0 CHECK (processed_count >= 0),
    valid_loaded BIGINT NOT NULL DEFAULT 0 CHECK (valid_loaded >= 0),
    quarantined_count BIGINT NOT NULL DEFAULT 0 CHECK (quarantined_count >= 0),
    reconciled BOOLEAN NOT NULL DEFAULT FALSE,
    partition_complete BOOLEAN NOT NULL DEFAULT FALSE,
    source_checksum TEXT,
    raw_checksum TEXT,
    canonical_checksum TEXT,
    error_type TEXT,
    error_message TEXT,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    UNIQUE (source_kind, partition_key, run_id)
);
ALTER TABLE {{control_schema}}.ingestion_runs
    ADD COLUMN IF NOT EXISTS reconciled BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS partition_complete BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS window_start TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS window_end TIMESTAMPTZ,
    -- A complete reference read retains its membership when dlt overwrites
    -- raw run IDs. Bind that evidence to the exact completion clock.
    ADD COLUMN IF NOT EXISTS reference_snapshot_ids UUID[],
    ADD COLUMN IF NOT EXISTS reference_snapshot_finished_at TIMESTAMPTZ;
DO $extraction_window_constraint$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = '{{control_schema}}.ingestion_runs'::regclass
          AND conname = 'ingestion_runs_window_bounds_check'
    ) THEN
        ALTER TABLE {{control_schema}}.ingestion_runs
            ADD CONSTRAINT ingestion_runs_window_bounds_check CHECK (
                (window_start IS NULL AND window_end IS NULL)
                OR (
                    window_start IS NOT NULL AND window_end IS NOT NULL
                    AND window_end > window_start
                )
            );
    END IF;
END;
$extraction_window_constraint$;
CREATE INDEX IF NOT EXISTS ix_data_plane_runs_partition
    ON {{control_schema}}.ingestion_runs(source_kind, partition_key, started_at DESC);

CREATE TABLE IF NOT EXISTS {{control_schema}}.checkpoints (
    source_kind TEXT NOT NULL,
    partition_key TEXT NOT NULL,
    source_cursor TEXT NOT NULL,
    source_updated_at TIMESTAMPTZ,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    closed_orders_run_id UUID,
    processed_count BIGINT NOT NULL CHECK (processed_count >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source_kind, partition_key)
);
-- Old writers may change run_id without this column. Leave old cursors
-- unproven and bind the new proof to the specific run that saved the cursor.
ALTER TABLE {{control_schema}}.checkpoints
    ADD COLUMN IF NOT EXISTS closed_orders_run_id UUID;

CREATE TABLE IF NOT EXISTS {{control_schema}}.canonical_lineage (
    source_snapshot_id UUID NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    canonical_table TEXT NOT NULL,
    canonical_id UUID NOT NULL,
    projected_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source_version BIGINT,
    PRIMARY KEY (source_snapshot_id, canonical_table, canonical_id)
);
ALTER TABLE {{control_schema}}.canonical_lineage
    ADD COLUMN IF NOT EXISTS source_version BIGINT,
    ADD COLUMN IF NOT EXISTS reference_store_id UUID;
CREATE INDEX IF NOT EXISTS ix_data_plane_lineage_run
    ON {{control_schema}}.canonical_lineage(run_id, source_kind);
CREATE INDEX IF NOT EXISTS ix_data_plane_lineage_tenant
    ON {{control_schema}}.canonical_lineage(tenant_id, canonical_table, canonical_id);

CREATE TABLE IF NOT EXISTS {{control_schema}}.projection_failures (
    failure_id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    source_kind TEXT NOT NULL,
    partition_key TEXT NOT NULL,
    source_snapshot_ids UUID[] NOT NULL DEFAULT '{}',
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    retryable BOOLEAN NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS {{control_schema}}.quarantined_records (
    source_snapshot_id UUID PRIMARY KEY,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    partition_key TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    reason_detail TEXT NOT NULL,
    retryable BOOLEAN NOT NULL DEFAULT FALSE,
    quarantined_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_data_plane_quarantine_run
    ON {{control_schema}}.quarantined_records(run_id, source_kind, reason_code);

CREATE TABLE IF NOT EXISTS {{control_schema}}.store_daily_facts (
    source_snapshot_id UUID PRIMARY KEY,
    source_id TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    machine_id UUID NOT NULL REFERENCES core.machines(machine_id),
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL,
    gross_amount NUMERIC(16, 2) NOT NULL,
    transaction_count BIGINT NOT NULL CHECK (transaction_count >= 0),
    gateway TEXT NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (period_end > period_start)
);
CREATE INDEX IF NOT EXISTS ix_data_plane_daily_facts_store_time
    ON {{control_schema}}.store_daily_facts(tenant_id, store_id, period_start);

CREATE TABLE IF NOT EXISTS {{control_schema}}.forecast_inputs (
    source_snapshot_id UUID PRIMARY KEY,
    source_id TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    forecast_date TIMESTAMPTZ NOT NULL,
    predicted_value NUMERIC(16, 2) NOT NULL,
    output_class TEXT NOT NULL DEFAULT 'legacy_external_model_output'
        CHECK (output_class = 'legacy_external_model_output'),
    source_model_version TEXT,
    source_model_run_id TEXT,
    source_freshness_at TIMESTAMPTZ,
    observed_at TIMESTAMPTZ NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (source_model_version IS NULL AND source_model_run_id IS NULL)
);
CREATE INDEX IF NOT EXISTS ix_data_plane_forecast_inputs_store_date
    ON {{control_schema}}.forecast_inputs(tenant_id, store_id, forecast_date);

CREATE TABLE IF NOT EXISTS {{control_schema}}.domain_inputs (
    source_snapshot_id UUID PRIMARY KEY,
    source_id TEXT NOT NULL,
    input_kind TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    store_id UUID REFERENCES core.stores(store_id),
    effective_at TIMESTAMPTZ NOT NULL,
    input_payload JSONB NOT NULL,
    source_freshness_at TIMESTAMPTZ,
    observed_at TIMESTAMPTZ NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (jsonb_typeof(input_payload) = 'object')
);
CREATE INDEX IF NOT EXISTS ix_data_plane_domain_inputs
    ON {{control_schema}}.domain_inputs(input_kind, tenant_id, effective_at);

CREATE TABLE IF NOT EXISTS {{control_schema}}.learning_import_lineage (
    source_snapshot_id UUID PRIMARY KEY,
    source_id TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    run_date TIMESTAMPTZ NOT NULL,
    source_account_ref_hash TEXT NOT NULL CHECK (length(source_account_ref_hash) = 64),
    feature_snapshot JSONB NOT NULL,
    segment_id TEXT NOT NULL,
    segment_labels JSONB NOT NULL,
    output_class TEXT NOT NULL DEFAULT 'legacy_external_model_output'
        CHECK (output_class = 'legacy_external_model_output'),
    source_model_version TEXT,
    source_model_run_id TEXT,
    source_freshness_at TIMESTAMPTZ,
    observed_at TIMESTAMPTZ NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    imported_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (source_model_version IS NULL AND source_model_run_id IS NULL),
    CHECK (jsonb_typeof(feature_snapshot) = 'object'),
    CHECK (jsonb_typeof(segment_labels) = 'array')
);
CREATE INDEX IF NOT EXISTS ix_data_plane_learning_import
    ON {{control_schema}}.learning_import_lineage(tenant_id, run_date, segment_id);

CREATE TABLE IF NOT EXISTS {{control_schema}}.transaction_authority (
    transaction_id UUID PRIMARY KEY REFERENCES core.transactions(transaction_id),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('orders', 'transaction', 'trade')),
    authority_rank SMALLINT NOT NULL CHECK (authority_rank BETWEEN 1 AND 3),
    source_snapshot_id UUID NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS {{control_schema}}.place_geography (
    source_snapshot_id UUID PRIMARY KEY,
    source_id TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    raw_address TEXT,
    normalized_address TEXT,
    city TEXT,
    district TEXT,
    latitude NUMERIC(10, 7),
    longitude NUMERIC(10, 7),
    geocode_confidence NUMERIC(5, 4),
    h3_res_8 VARCHAR(15),
    h3_res_9 VARCHAR(15),
    h3_res_10 VARCHAR(15),
    h3_derivation_version TEXT,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    valid_from TIMESTAMPTZ NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((latitude IS NULL) = (longitude IS NULL))
);
ALTER TABLE {{control_schema}}.place_geography
    ADD COLUMN IF NOT EXISTS normalized_address TEXT,
    ADD COLUMN IF NOT EXISTS city TEXT,
    ADD COLUMN IF NOT EXISTS district TEXT,
    ADD COLUMN IF NOT EXISTS geocode_confidence NUMERIC(5, 4),
    ADD COLUMN IF NOT EXISTS h3_res_8 VARCHAR(15),
    ADD COLUMN IF NOT EXISTS h3_res_9 VARCHAR(15),
    ADD COLUMN IF NOT EXISTS h3_res_10 VARCHAR(15),
    ADD COLUMN IF NOT EXISTS h3_derivation_version TEXT,
    ADD COLUMN IF NOT EXISTS valid_from TIMESTAMPTZ;
UPDATE {{control_schema}}.place_geography
SET valid_from = observed_at
WHERE valid_from IS NULL;
ALTER TABLE {{control_schema}}.place_geography
    ALTER COLUMN valid_from SET NOT NULL;
CREATE INDEX IF NOT EXISTS ix_data_plane_place_geography_pit
    ON {{control_schema}}.place_geography(
        tenant_id, store_id, valid_from DESC, observed_at DESC
    );

-- Immutable live-provider geocode evidence for point-in-time geography.
-- One row per approved live geocode call; place_geography rows must reference
-- a snapshot recorded here so every coordinate is provider-attributable.
CREATE TABLE IF NOT EXISTS {{control_schema}}.geography_provider_snapshots (
    source_snapshot_id UUID PRIMARY KEY,
    provider_id TEXT NOT NULL,
    provider_request_id TEXT,
    correlation_id TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    source_id TEXT NOT NULL,
    request_address TEXT NOT NULL,
    response_payload JSONB NOT NULL,
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    admin_snapshot_id TEXT,
    admin_match BOOLEAN NOT NULL,
    quality_flags TEXT[] NOT NULL DEFAULT '{}',
    observed_at TIMESTAMPTZ NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (jsonb_typeof(response_payload) = 'object')
);
CREATE INDEX IF NOT EXISTS ix_data_plane_geography_provider_snapshots_store
    ON {{control_schema}}.geography_provider_snapshots(
        tenant_id, store_id, observed_at DESC
    );

-- Immutable live admin-boundary / POI dataset snapshots with checksum lineage
-- and derived H3 assignments. Tenant-neutral by design: records carry no
-- tenant identifier, so cross-tenant leakage is structurally impossible.
CREATE TABLE IF NOT EXISTS {{control_schema}}.geo_dataset_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    source_contract_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    record_count INTEGER NOT NULL CHECK (record_count >= 0),
    records JSONB NOT NULL,
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    h3_resolution SMALLINT,
    h3_index_map JSONB NOT NULL DEFAULT '{}'::jsonb,
    observed_at TIMESTAMPTZ NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (jsonb_typeof(records) = 'array'),
    CHECK (jsonb_typeof(h3_index_map) = 'object')
);
CREATE INDEX IF NOT EXISTS ix_data_plane_geo_dataset_snapshots_provider
    ON {{control_schema}}.geo_dataset_snapshots(provider_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS {{control_schema}}.machine_status_event_evidence (
    source_snapshot_id UUID PRIMARY KEY,
    source_id TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    store_id UUID NOT NULL REFERENCES core.stores(store_id),
    machine_id UUID NOT NULL REFERENCES core.machines(machine_id),
    status_event_id UUID NOT NULL UNIQUE
        REFERENCES core.machine_status_events(status_event_id),
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    redaction_profile TEXT NOT NULL DEFAULT 'device_log_minimized_v1'
        CHECK (redaction_profile = 'device_log_minimized_v1'),
    observation_time TIMESTAMPTZ NOT NULL,
    source_freshness_at TIMESTAMPTZ,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_data_plane_machine_status_event_evidence
    ON {{control_schema}}.machine_status_event_evidence(
        tenant_id, machine_id, observation_time DESC
    );

-- Downstream delete / tombstone propagation (ODP-DATA-PLANE-DELETE-PROPAGATION-001).
-- One row per (tenant, source kind, source id) that upstream deleted. The row is
-- both the resurrection guard for later projection upserts and the readback
-- audit record: it keeps the minimal upstream reference (snapshot id, content
-- hash, run) and the monotonic source version the delete won at. `retained_targets`
-- names the canonical tables that were deliberately tombstoned rather than
-- purged, so the audit never implies an erasure that did not happen.
CREATE TABLE IF NOT EXISTS {{control_schema}}.tombstones (
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    source_version BIGINT NOT NULL CHECK (source_version >= 0),
    purged_at TIMESTAMPTZ NOT NULL,
    propagation_mode TEXT NOT NULL CHECK (
        propagation_mode IN ('TOMBSTONE_PURGE', 'SINK_DELETE')
    ),
    tombstone_hash TEXT NOT NULL CHECK (length(tombstone_hash) = 64),
    source_snapshot_id UUID NOT NULL,
    run_id UUID NOT NULL REFERENCES {{control_schema}}.ingestion_runs(run_id),
    purged_row_count BIGINT NOT NULL DEFAULT 0 CHECK (purged_row_count >= 0),
    retained_targets TEXT[] NOT NULL DEFAULT '{}',
    replay_count BIGINT NOT NULL DEFAULT 0 CHECK (replay_count >= 0),
    context JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_observed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, entity_type, entity_id),
    CHECK (jsonb_typeof(context) = 'object')
);
CREATE INDEX IF NOT EXISTS ix_data_plane_tombstones_entity
    ON {{control_schema}}.tombstones(entity_type, entity_id, source_version DESC);

-- Scoped CDC checkpoints (ODP-CDC-SCOPED-ADAPTER-IMPLEMENTATION-001).
-- One row per (scoped collection, ordering partition). This is a different
-- table from `checkpoints` above on purpose: that one stores a batch `_id`
-- high-water mark, while a resume token is an opaque cluster position with its
-- own lifecycle, including a terminal EXPIRED state the batch cursor has no
-- equivalent of. The 34A contract names the key columns `source_id` /
-- `partition_id`; `source_id` is renamed to `source_kind` here so it cannot be
-- misread as a document id, which is what `source_id` means in every other
-- table in this schema.
--
-- `resume_token` is kept even after expiry: it is the only record of where the
-- stream actually stopped, and `last_server_timestamp` beside it is what bounds
-- the snapshot re-read that H07 decision 2 authorised. `recovery_run_id` stays
-- NULL until a batch run has actually covered that window, so an expired cursor
-- cannot be revived by simply writing a fresh token over it.
CREATE TABLE IF NOT EXISTS {{control_schema}}.cdc_checkpoints (
    source_kind TEXT NOT NULL,
    partition_id TEXT NOT NULL,
    resume_token TEXT NOT NULL,
    last_sequence_no BIGINT NOT NULL CHECK (last_sequence_no >= 0),
    last_server_timestamp TIMESTAMPTZ NOT NULL,
    processed_count BIGINT NOT NULL DEFAULT 0 CHECK (processed_count >= 0),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'STALE', 'EXPIRED', 'PAUSED')),
    expired_at TIMESTAMPTZ,
    expiry_detail TEXT NOT NULL DEFAULT '',
    recovery_run_id UUID REFERENCES {{control_schema}}.ingestion_runs(run_id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source_kind, partition_id),
    -- An expired cursor must say when it died; a live one must not claim to have.
    CHECK ((status = 'EXPIRED') = (expired_at IS NOT NULL)),
    -- A recovery run only means anything against an expiry it closes.
    CHECK (recovery_run_id IS NULL OR status = 'EXPIRED')
);
CREATE INDEX IF NOT EXISTS ix_data_plane_cdc_checkpoints_status
    ON {{control_schema}}.cdc_checkpoints(status, updated_at DESC);

-- Scoped CDC staging table (H07 decision 5: the Dagster-resident sensor writes
-- straight to PostgreSQL; no Kafka, Redpanda, Pub/Sub or RabbitMQ is involved).
--
-- This is the durability boundary of the stream. A tick inserts here and moves
-- `cdc_checkpoints` in the same transaction, so the cursor can never advance
-- past a change that was not landed. `idempotency_key` is the primary key
-- rather than a unique index because collapsing a redelivered change onto the
-- existing row *is* the exactly-once guarantee, not a constraint violation to
-- be handled later.
--
-- `after_payload` holds the in-memory-projected document only. A change stream
-- returns the whole document, which is wider than the batch reader's
-- server-side projection, so `apps.data_platform.cdc.redact_change_document`
-- narrows it before this insert is even built; `redacted_fields` records what
-- was dropped so the boundary is auditable without retaining what it excluded.
-- `tenant_id` deliberately carries no foreign key: a landing table that
-- rejected an event because its merchant had not been projected yet would turn
-- an ordering artefact into data loss.
CREATE TABLE IF NOT EXISTS {{control_schema}}.cdc_staging_events (
    idempotency_key TEXT PRIMARY KEY CHECK (length(idempotency_key) = 64),
    change_id TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('orders', 'device_log')),
    source_collection TEXT NOT NULL,
    source_id TEXT NOT NULL,
    tenant_id UUID,
    operation TEXT NOT NULL CHECK (
        operation IN (
            'insert', 'update', 'replace', 'delete', 'void', 'refund',
            'withdraw', 'tombstone', 'snapshot_backfill'
        )
    ),
    partition_key TEXT NOT NULL,
    sequence_number BIGINT NOT NULL CHECK (sequence_number >= 0),
    resume_token TEXT NOT NULL,
    server_timestamp TIMESTAMPTZ NOT NULL,
    source_timestamp TIMESTAMPTZ,
    ingested_at TIMESTAMPTZ NOT NULL,
    after_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_fields TEXT[] NOT NULL DEFAULT '{}',
    removed_fields TEXT[] NOT NULL DEFAULT '{}',
    redaction_profile TEXT NOT NULL CHECK (
        redaction_profile IN ('orders_projected_v1', 'device_log_minimized_v1')
    ),
    redacted_fields TEXT[] NOT NULL DEFAULT '{}',
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    contract_version TEXT NOT NULL,
    -- NULL until the canonical projection replayed this row. A crash between
    -- staging and projection leaves it NULL, which is what makes the replay
    -- zero-loss instead of merely at-least-once in principle.
    applied_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (jsonb_typeof(after_payload) = 'object')
);
CREATE INDEX IF NOT EXISTS ix_data_plane_cdc_staging_pending
    ON {{control_schema}}.cdc_staging_events(source_kind, partition_key, sequence_number)
    WHERE applied_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_data_plane_cdc_staging_entity
    ON {{control_schema}}.cdc_staging_events(
        source_kind, source_id, server_timestamp DESC
    );
