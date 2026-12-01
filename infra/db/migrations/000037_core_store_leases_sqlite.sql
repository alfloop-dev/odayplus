-- ODP-NET002-LEASE-IMPLEMENTATION-001 (SQLite durable E2E mirror of 000037_core_store_leases.sql)
-- Preserves strict NULL vs 0.0 semantics for early_termination_penalty,
-- restoration_cost_estimate, and candidate window/deposit fields.

CREATE TABLE IF NOT EXISTS store_leases (
    tenant_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    lease_contract_id TEXT NOT NULL,
    lease_start_date TEXT NOT NULL,
    lease_expiry_date TEXT NOT NULL,
    monthly_rent REAL NOT NULL CHECK (monthly_rent >= 0.0),
    deposit_amount REAL NOT NULL CHECK (deposit_amount >= 0.0),
    break_clause_allowed INTEGER NOT NULL CHECK (break_clause_allowed IN (0, 1)),
    break_notice_months INTEGER NOT NULL CHECK (break_notice_months >= 0),
    early_termination_penalty REAL NULL CHECK (
        early_termination_penalty IS NULL OR early_termination_penalty >= 0.0
    ),
    restoration_cost_estimate REAL NULL CHECK (
        restoration_cost_estimate IS NULL OR restoration_cost_estimate >= 0.0
    ),
    renewal_option_flag INTEGER NOT NULL CHECK (renewal_option_flag IN (0, 1)),
    renewal_notice_deadline_days INTEGER NULL CHECK (
        renewal_notice_deadline_days IS NULL OR renewal_notice_deadline_days >= 0
    ),
    rent_escalation_cap_rate REAL NULL CHECK (
        rent_escalation_cap_rate IS NULL
        OR (rent_escalation_cap_rate >= 0.0 AND rent_escalation_cap_rate <= 1.0)
    ),
    landlord_consent_status TEXT NOT NULL CHECK (
        landlord_consent_status IN ('APPROVED', 'PENDING', 'REJECTED', 'UNKNOWN')
    ),
    alteration_permitted INTEGER NOT NULL CHECK (alteration_permitted IN (0, 1)),
    source_system TEXT NOT NULL CHECK (
        source_system IN (
            'ERP_SAP',
            'CLM_DOCTRACK',
            'MANUAL_VERIFIED_EXPORT',
            'SIMULATED_PILOT',
            'MOCK_FIXTURE'
        )
    ),
    source_snapshot_id TEXT NOT NULL,
    is_simulated INTEGER NOT NULL DEFAULT 0 CHECK (is_simulated IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, store_id),
    CHECK (lease_expiry_date >= lease_start_date)
);

CREATE INDEX IF NOT EXISTS idx_store_leases_expiry
    ON store_leases (tenant_id, lease_expiry_date);

CREATE TABLE IF NOT EXISTS candidate_site_lease_terms (
    tenant_id TEXT NOT NULL,
    candidate_site_id TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    available_from TEXT NULL,
    available_to TEXT NULL,
    signing_deadline TEXT NULL,
    target_lease_term_years INTEGER NOT NULL CHECK (target_lease_term_years >= 1),
    expected_monthly_rent REAL NOT NULL CHECK (expected_monthly_rent >= 0.0),
    security_deposit REAL NULL CHECK (
        security_deposit IS NULL OR security_deposit >= 0.0
    ),
    fitout_grace_days INTEGER NOT NULL DEFAULT 0 CHECK (fitout_grace_days >= 0),
    zoning_commercial_permitted INTEGER NOT NULL CHECK (zoning_commercial_permitted IN (0, 1)),
    source_feed_id TEXT NOT NULL CHECK (
        source_feed_id IN (
            'PARTNER_FEED_EXPANSION',
            'ASSISTED_INTAKE_VERIFIED',
            'SIMULATED_PILOT',
            'MOCK_FIXTURE'
        )
    ),
    source_snapshot_id TEXT NOT NULL,
    is_simulated INTEGER NOT NULL DEFAULT 0 CHECK (is_simulated IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, candidate_site_id),
    CHECK (
        available_from IS NULL OR available_to IS NULL OR available_to >= available_from
    )
);

CREATE INDEX IF NOT EXISTS idx_candidate_site_lease_terms_window
    ON candidate_site_lease_terms (tenant_id, available_from, signing_deadline);
