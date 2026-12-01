-- Migration 000037 (SQLite): Persist brand-to-brand transfer observations (ODP-BRAND-TRANSFER-IMPLEMENTATION-001)
-- Engine-neutral SQLite mirror of 000037_brand_transfer_observations.sql.
-- Measurement columns (transfer_ratio, confidence, data_quality_score, sample_size)
-- are intentionally nullable with NO synthetic defaults (never 0.15 or 1.0).

CREATE TABLE IF NOT EXISTS brand_transfer_observations (
    observation_id TEXT PRIMARY KEY,
    contract_version TEXT NOT NULL,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
    source_brand_id TEXT NOT NULL REFERENCES brands(brand_id),
    target_brand_id TEXT NOT NULL REFERENCES brands(brand_id),
    source_brand_type TEXT NOT NULL,
    target_brand_type TEXT NOT NULL,
    observation_window_start TEXT NOT NULL,
    observation_window_end TEXT NOT NULL,
    granularity TEXT NOT NULL DEFAULT 'monthly'
        CHECK (granularity IN ('daily', 'weekly', 'monthly', 'quarterly')),
    geo_cell_id TEXT NOT NULL,
    location_type TEXT NOT NULL DEFAULT 'urban'
        CHECK (location_type IN ('urban', 'suburban', 'rural', 'mixed')),
    region_code TEXT,
    store_id TEXT REFERENCES stores(store_id),
    store_format_code TEXT,
    store_age_bucket TEXT
        CHECK (store_age_bucket IS NULL OR store_age_bucket IN ('0_6m', '6_12m', '12m_plus')),
    transfer_ratio REAL
        CHECK (transfer_ratio IS NULL OR (transfer_ratio >= 0.0 AND transfer_ratio <= 1.0)),
    transfer_volume INTEGER
        CHECK (transfer_volume IS NULL OR transfer_volume >= 0),
    denominator_count INTEGER
        CHECK (denominator_count IS NULL OR denominator_count >= 0),
    denominator_definition TEXT NOT NULL DEFAULT 'active_source_brand_customers',
    sample_size INTEGER
        CHECK (sample_size IS NULL OR sample_size >= 0),
    min_sample_size INTEGER NOT NULL DEFAULT 30
        CHECK (min_sample_size >= 1),
    confidence REAL
        CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    measurement_method TEXT NOT NULL
        CHECK (measurement_method IN (
            'receipt_panel',
            'loyalty_crossover',
            'pos_transaction_matching',
            'survey_panel',
            'model_estimate',
            'unknown'
        )),
    data_quality_score REAL
        CHECK (data_quality_score IS NULL OR (data_quality_score >= 0.0 AND data_quality_score <= 1.0)),
    staleness_threshold_days INTEGER NOT NULL DEFAULT 90
        CHECK (staleness_threshold_days >= 1),
    source_reference TEXT NOT NULL,
    source_custodian TEXT NOT NULL,
    source_sha TEXT,
    ingested_at TEXT NOT NULL,
    pipeline_run_id TEXT,
    data_origin TEXT NOT NULL DEFAULT 'measured'
        CHECK (data_origin IN ('measured', 'simulated')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (source_brand_id <> target_brand_id),
    CHECK (observation_window_end >= observation_window_start),
    CHECK (denominator_count IS NULL OR denominator_count > 0
           OR (transfer_ratio IS NULL AND transfer_volume IS NULL)),
    CHECK (transfer_volume IS NULL OR denominator_count IS NULL
           OR transfer_volume <= denominator_count)
);

CREATE INDEX IF NOT EXISTS idx_brand_transfer_obs_tenant_geo_target
    ON brand_transfer_observations (tenant_id, geo_cell_id, target_brand_id, observation_window_end DESC);

CREATE INDEX IF NOT EXISTS idx_brand_transfer_obs_tenant_pair
    ON brand_transfer_observations (tenant_id, source_brand_id, target_brand_id, observation_window_end DESC);

CREATE INDEX IF NOT EXISTS idx_brand_transfer_obs_tenant_ingested
    ON brand_transfer_observations (tenant_id, ingested_at DESC);
