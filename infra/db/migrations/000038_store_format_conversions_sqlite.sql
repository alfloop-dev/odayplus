-- ODP-FORMAT-CONVERSION-IMPLEMENTATION-001: SQLite alignment for store_format_conversions (000004 companion)
--
-- Mirrors PostgreSQL core.store_format_conversions for durable SQLite runtime
-- persistence: FK to stores(store_id) and tenants(tenant_id), unique event_id,
-- conditional partial unique index on (tenant_id, idempotency_key) WHERE
-- idempotency_key IS NOT NULL, and nullable financial columns with no zero
-- defaults.

CREATE TABLE IF NOT EXISTS store_format_conversions (
    conversion_id               TEXT PRIMARY KEY,
    event_id                    TEXT NOT NULL UNIQUE,
    event_type                  TEXT NOT NULL DEFAULT 'FORMAT_CONVERSION' CHECK (event_type = 'FORMAT_CONVERSION'),
    store_id                    TEXT NOT NULL REFERENCES stores(store_id),
    tenant_id                   TEXT NOT NULL REFERENCES tenants(tenant_id),
    from_format_code            TEXT NOT NULL CHECK (length(trim(from_format_code)) > 0),
    to_format_code              TEXT NOT NULL CHECK (length(trim(to_format_code)) > 0),
    conversion_start_date       TEXT NOT NULL,
    conversion_completed_date   TEXT,
    remodeling_capex            REAL NOT NULL CHECK (remodeling_capex >= 0),
    downtime_days               INTEGER NOT NULL CHECK (downtime_days >= 0),
    residual_value              REAL CHECK (residual_value IS NULL OR residual_value >= 0),
    disposal_cost               REAL CHECK (disposal_cost IS NULL OR disposal_cost >= 0),
    effective_date              TEXT,
    closure_start_date          TEXT,
    closure_end_date            TEXT,
    ramp_months                 INTEGER CHECK (ramp_months IS NULL OR ramp_months >= 0),
    ramp_curve_id               TEXT CHECK (ramp_curve_id IS NULL OR length(trim(ramp_curve_id)) > 0),
    daily_baseline_revenue      REAL CHECK (daily_baseline_revenue IS NULL OR daily_baseline_revenue >= 0),
    conversion_reason           TEXT,
    approved_by                 TEXT,
    event_source                TEXT NOT NULL CHECK (length(trim(event_source)) > 0),
    event_source_version        TEXT NOT NULL CHECK (length(trim(event_source_version)) > 0),
    recorded_at                 TEXT NOT NULL,
    idempotency_key             TEXT CHECK (idempotency_key IS NULL OR length(trim(idempotency_key)) > 0),
    metadata_json               TEXT,
    created_at                  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (upper(trim(from_format_code)) <> upper(trim(to_format_code))),
    CHECK (conversion_completed_date IS NULL OR conversion_completed_date >= conversion_start_date),
    CHECK (closure_start_date IS NULL OR closure_end_date IS NULL OR closure_end_date >= closure_start_date)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_store_format_conversions_tenant_idempotency_key
    ON store_format_conversions (tenant_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_store_format_conversions_store_date
    ON store_format_conversions (tenant_id, store_id, conversion_start_date, recorded_at);
