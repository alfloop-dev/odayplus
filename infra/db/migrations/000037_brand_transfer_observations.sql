-- Migration 000037: Persist brand-to-brand transfer observations (ODP-BRAND-TRANSFER-IMPLEMENTATION-001)
-- Target: PostgreSQL 16+
-- Replaces synthetic CROSS JOIN mock baseline with real/auditable observation storage.
-- Measurement columns (transfer_ratio, confidence, data_quality_score, sample_size)
-- are intentionally nullable with NO synthetic defaults (never 0.15 or 1.0).

CREATE TABLE IF NOT EXISTS core.brand_transfer_observations (
    observation_id UUID PRIMARY KEY,
    contract_version VARCHAR(32) NOT NULL,
    tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
    source_brand_id UUID NOT NULL REFERENCES core.brands(brand_id),
    target_brand_id UUID NOT NULL REFERENCES core.brands(brand_id),
    source_brand_type VARCHAR(50) NOT NULL,
    target_brand_type VARCHAR(50) NOT NULL,
    observation_window_start DATE NOT NULL,
    observation_window_end DATE NOT NULL,
    granularity VARCHAR(32) NOT NULL DEFAULT 'monthly',
    geo_cell_id VARCHAR(128) NOT NULL,
    location_type VARCHAR(32) NOT NULL DEFAULT 'urban',
    region_code VARCHAR(100),
    store_id UUID REFERENCES core.stores(store_id),
    store_format_code VARCHAR(100),
    store_age_bucket VARCHAR(32),
    transfer_ratio NUMERIC(10, 6),
    transfer_volume INTEGER,
    denominator_count INTEGER,
    denominator_definition VARCHAR(128) NOT NULL DEFAULT 'active_source_brand_customers',
    sample_size INTEGER,
    min_sample_size INTEGER NOT NULL DEFAULT 30,
    confidence NUMERIC(10, 6),
    measurement_method VARCHAR(64) NOT NULL,
    data_quality_score NUMERIC(10, 6),
    staleness_threshold_days INTEGER NOT NULL DEFAULT 90,
    source_reference TEXT NOT NULL,
    source_custodian VARCHAR(255) NOT NULL,
    source_sha VARCHAR(128),
    ingested_at TIMESTAMP WITH TIME ZONE NOT NULL,
    pipeline_run_id VARCHAR(255),
    data_origin VARCHAR(32) NOT NULL DEFAULT 'measured',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_brand_transfer_distinct_brands CHECK (source_brand_id <> target_brand_id),
    CONSTRAINT chk_brand_transfer_window_order CHECK (observation_window_end >= observation_window_start),
    CONSTRAINT chk_brand_transfer_granularity CHECK (granularity IN ('daily', 'weekly', 'monthly', 'quarterly')),
    CONSTRAINT chk_brand_transfer_location_type CHECK (location_type IN ('urban', 'suburban', 'rural', 'mixed')),
    CONSTRAINT chk_brand_transfer_store_age_bucket CHECK (
        store_age_bucket IS NULL OR store_age_bucket IN ('0_6m', '6_12m', '12m_plus')
    ),
    CONSTRAINT chk_brand_transfer_ratio_range CHECK (
        transfer_ratio IS NULL OR (transfer_ratio >= 0.0 AND transfer_ratio <= 1.0)
    ),
    CONSTRAINT chk_brand_transfer_volume_nonneg CHECK (
        transfer_volume IS NULL OR transfer_volume >= 0
    ),
    CONSTRAINT chk_brand_transfer_denominator_nonneg CHECK (
        denominator_count IS NULL OR denominator_count >= 0
    ),
    -- A measured fraction over an empty population is undefined.
    CONSTRAINT chk_brand_transfer_zero_denominator_unmeasured CHECK (
        denominator_count IS NULL OR denominator_count > 0
        OR (transfer_ratio IS NULL AND transfer_volume IS NULL)
    ),
    CONSTRAINT chk_brand_transfer_volume_within_denominator CHECK (
        transfer_volume IS NULL OR denominator_count IS NULL
        OR transfer_volume <= denominator_count
    ),
    CONSTRAINT chk_brand_transfer_sample_nonneg CHECK (
        sample_size IS NULL OR sample_size >= 0
    ),
    CONSTRAINT chk_brand_transfer_min_sample_pos CHECK (min_sample_size >= 1),
    CONSTRAINT chk_brand_transfer_confidence_range CHECK (
        confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)
    ),
    CONSTRAINT chk_brand_transfer_method CHECK (
        measurement_method IN (
            'receipt_panel',
            'loyalty_crossover',
            'pos_transaction_matching',
            'survey_panel',
            'model_estimate',
            'unknown'
        )
    ),
    CONSTRAINT chk_brand_transfer_dq_range CHECK (
        data_quality_score IS NULL OR (data_quality_score >= 0.0 AND data_quality_score <= 1.0)
    ),
    CONSTRAINT chk_brand_transfer_staleness_pos CHECK (staleness_threshold_days >= 1),
    CONSTRAINT chk_brand_transfer_data_origin CHECK (data_origin IN ('measured', 'simulated'))
);

CREATE INDEX IF NOT EXISTS idx_brand_transfer_obs_tenant_geo_target
    ON core.brand_transfer_observations (tenant_id, geo_cell_id, target_brand_id, observation_window_end DESC);

CREATE INDEX IF NOT EXISTS idx_brand_transfer_obs_tenant_pair
    ON core.brand_transfer_observations (tenant_id, source_brand_id, target_brand_id, observation_window_end DESC);

CREATE INDEX IF NOT EXISTS idx_brand_transfer_obs_tenant_ingested
    ON core.brand_transfer_observations (tenant_id, ingested_at DESC);
