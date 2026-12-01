-- ODP-FORMAT-CONVERSION-IMPLEMENTATION-001: Store format conversion events (ODP-FR-SITE-001 / WP-31)
--
-- Creates canonical brownfield store format conversion event history table
-- ``core.store_format_conversions`` with:
--   - FK constraints to core.stores(store_id) and core.tenants(tenant_id)
--   - Primary unique identity on event_id (replay idempotency)
--   - Conditional secondary unique index on (tenant_id, idempotency_key)
--     WHERE idempotency_key IS NOT NULL (distinct null/omitted keys never collapse)
--   - Non-empty CHECK on idempotency_key when non-null (empty strings rejected)
--   - Nullable financial & ramp columns with NO zero/greenfield default substitution

CREATE SCHEMA IF NOT EXISTS core;

CREATE TABLE IF NOT EXISTS core.store_format_conversions (
    conversion_id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id                    UUID NOT NULL,
    event_type                  VARCHAR(50) NOT NULL DEFAULT 'FORMAT_CONVERSION',
    store_id                    UUID NOT NULL REFERENCES core.stores(store_id),
    tenant_id                   UUID NOT NULL REFERENCES core.tenants(tenant_id),
    from_format_code            VARCHAR(100) NOT NULL,
    to_format_code              VARCHAR(100) NOT NULL,
    conversion_start_date       DATE NOT NULL,
    conversion_completed_date   DATE,
    remodeling_capex            NUMERIC(14, 2) NOT NULL,
    downtime_days               INTEGER NOT NULL,
    residual_value              NUMERIC(14, 2),
    disposal_cost               NUMERIC(14, 2),
    effective_date              DATE,
    closure_start_date          DATE,
    closure_end_date            DATE,
    ramp_months                 INTEGER,
    ramp_curve_id               VARCHAR(100),
    daily_baseline_revenue      NUMERIC(14, 2),
    conversion_reason           VARCHAR(100),
    approved_by                 VARCHAR(255),
    event_source                VARCHAR(100) NOT NULL,
    event_source_version        VARCHAR(100) NOT NULL,
    recorded_at                 TIMESTAMP WITH TIME ZONE NOT NULL,
    idempotency_key             VARCHAR(255),
    metadata_json               JSONB,
    created_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT uq_store_format_conversions_event_id UNIQUE (event_id),
    CONSTRAINT chk_sfc_event_type CHECK (event_type = 'FORMAT_CONVERSION'),
    CONSTRAINT chk_sfc_formats_nonempty CHECK (
        length(btrim(from_format_code)) > 0
        AND length(btrim(to_format_code)) > 0
    ),
    CONSTRAINT chk_sfc_formats_distinct CHECK (
        upper(btrim(from_format_code)) <> upper(btrim(to_format_code))
    ),
    CONSTRAINT chk_sfc_remodeling_capex CHECK (remodeling_capex >= 0),
    CONSTRAINT chk_sfc_downtime_days CHECK (downtime_days >= 0),
    CONSTRAINT chk_sfc_residual_value CHECK (
        residual_value IS NULL OR residual_value >= 0
    ),
    CONSTRAINT chk_sfc_disposal_cost CHECK (
        disposal_cost IS NULL OR disposal_cost >= 0
    ),
    CONSTRAINT chk_sfc_ramp_months CHECK (
        ramp_months IS NULL OR ramp_months >= 0
    ),
    CONSTRAINT chk_sfc_ramp_curve_id CHECK (
        ramp_curve_id IS NULL OR length(btrim(ramp_curve_id)) > 0
    ),
    CONSTRAINT chk_sfc_daily_baseline_revenue CHECK (
        daily_baseline_revenue IS NULL OR daily_baseline_revenue >= 0
    ),
    CONSTRAINT chk_sfc_completed_after_start CHECK (
        conversion_completed_date IS NULL
        OR conversion_completed_date >= conversion_start_date
    ),
    CONSTRAINT chk_sfc_closure_order CHECK (
        closure_start_date IS NULL
        OR closure_end_date IS NULL
        OR closure_end_date >= closure_start_date
    ),
    CONSTRAINT chk_sfc_event_source_nonempty CHECK (
        length(btrim(event_source)) > 0
        AND length(btrim(event_source_version)) > 0
    ),
    CONSTRAINT chk_sfc_idempotency_key_nonempty CHECK (
        idempotency_key IS NULL OR length(btrim(idempotency_key)) > 0
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_store_format_conversions_tenant_idempotency_key
    ON core.store_format_conversions (tenant_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_store_format_conversions_store_date
    ON core.store_format_conversions (tenant_id, store_id, conversion_start_date, recorded_at);
