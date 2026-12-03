-- ODP-NET002-LEASE-IMPLEMENTATION-001 (ODP-FR-NET-002 / Decision D18 / WP-32B)
-- Canonical store lease contracts and candidate site lease terms for NetPlan
-- hard-constraint admissibility evaluation.
--
-- Core invariants:
-- 1. early_termination_penalty and restoration_cost_estimate are NULLABLE with
--    NO default 0.0 so unmeasured fields remain NULL (fail-closed UNMEASURED)
--    and are strictly distinct from measured 0.0.
-- 2. is_simulated explicitly separates simulated pilot rows from real exports
--    while keeping the exact same production persistence and query path.

CREATE SCHEMA IF NOT EXISTS core;
CREATE SCHEMA IF NOT EXISTS expansion;

CREATE TABLE IF NOT EXISTS core.store_leases (
    tenant_id VARCHAR(128) NOT NULL,
    store_id VARCHAR(64) NOT NULL,
    lease_contract_id VARCHAR(128) NOT NULL,
    lease_start_date DATE NOT NULL,
    lease_expiry_date DATE NOT NULL,
    monthly_rent NUMERIC(12, 2) NOT NULL CHECK (monthly_rent >= 0.0),
    deposit_amount NUMERIC(12, 2) NOT NULL CHECK (deposit_amount >= 0.0),
    break_clause_allowed BOOLEAN NOT NULL,
    break_notice_months INTEGER NOT NULL CHECK (break_notice_months >= 0),
    early_termination_penalty NUMERIC(12, 2) NULL CHECK (
        early_termination_penalty IS NULL OR early_termination_penalty >= 0.0
    ),
    restoration_cost_estimate NUMERIC(12, 2) NULL CHECK (
        restoration_cost_estimate IS NULL OR restoration_cost_estimate >= 0.0
    ),
    renewal_option_flag BOOLEAN NOT NULL,
    renewal_notice_deadline_days INTEGER NULL CHECK (
        renewal_notice_deadline_days IS NULL OR renewal_notice_deadline_days >= 0
    ),
    rent_escalation_cap_rate NUMERIC(5, 4) NULL CHECK (
        rent_escalation_cap_rate IS NULL
        OR (rent_escalation_cap_rate >= 0.0 AND rent_escalation_cap_rate <= 1.0)
    ),
    landlord_consent_status VARCHAR(32) NOT NULL CHECK (
        landlord_consent_status IN ('APPROVED', 'PENDING', 'REJECTED', 'UNKNOWN')
    ),
    alteration_permitted BOOLEAN NOT NULL,
    source_system VARCHAR(64) NOT NULL CHECK (
        source_system IN (
            'ERP_SAP',
            'CLM_DOCTRACK',
            'MANUAL_VERIFIED_EXPORT',
            'SIMULATED_PILOT',
            'MOCK_FIXTURE'
        )
    ),
    source_snapshot_id VARCHAR(128) NOT NULL,
    is_simulated BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, store_id),
    CONSTRAINT chk_core_store_leases_dates CHECK (lease_expiry_date >= lease_start_date)
);

CREATE INDEX IF NOT EXISTS idx_core_store_leases_expiry
    ON core.store_leases (tenant_id, lease_expiry_date);

CREATE TABLE IF NOT EXISTS expansion.candidate_site_lease_terms (
    tenant_id VARCHAR(128) NOT NULL,
    candidate_site_id VARCHAR(64) NOT NULL,
    listing_id VARCHAR(128) NOT NULL,
    available_from DATE NULL,
    available_to DATE NULL,
    signing_deadline DATE NULL,
    target_lease_term_years INTEGER NOT NULL CHECK (target_lease_term_years >= 1),
    expected_monthly_rent NUMERIC(12, 2) NOT NULL CHECK (expected_monthly_rent >= 0.0),
    security_deposit NUMERIC(12, 2) NULL CHECK (
        security_deposit IS NULL OR security_deposit >= 0.0
    ),
    fitout_grace_days INTEGER NOT NULL DEFAULT 0 CHECK (fitout_grace_days >= 0),
    zoning_commercial_permitted BOOLEAN NOT NULL,
    source_feed_id VARCHAR(64) NOT NULL CHECK (
        source_feed_id IN (
            'PARTNER_FEED_EXPANSION',
            'ASSISTED_INTAKE_VERIFIED',
            'SIMULATED_PILOT',
            'MOCK_FIXTURE'
        )
    ),
    source_snapshot_id VARCHAR(128) NOT NULL,
    is_simulated BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, candidate_site_id),
    CONSTRAINT chk_candidate_site_leases_dates CHECK (
        available_from IS NULL OR available_to IS NULL OR available_to >= available_from
    )
);

CREATE INDEX IF NOT EXISTS idx_candidate_site_lease_terms_window
    ON expansion.candidate_site_lease_terms (tenant_id, available_from, signing_deadline);
