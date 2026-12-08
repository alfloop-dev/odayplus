-- Migration: 000010_store_opening_authority_lineage.sql
-- Store Opening Authority & Lineage Schema (ODP-STORE-OPENING-001)
-- Applied by Alembic revision 0033 (ODP-STORE-OPENING-LINEAGE-MIGRATION-261208).
--
-- Order. The ledger references core.tenants / core.stores (Alembic 0001) and
-- intake.source_snapshots / intake.source_registry, which belong to the
-- separately ordered assisted intake stack
-- (infra/db/migrations/assisted_listing_intake, applied by the migration runner
-- after `alembic upgrade head`). This file never creates or repairs intake
-- tables. As with 000034, a wholly absent intake context is skipped and a
-- partially installed one fails closed. A database that installs the intake
-- stack after this revision has run must re-apply this idempotent file once the
-- intake stack is in place; existing environments already carry the intake
-- stack, so revision 0033 creates the ledger directly there.
--
-- data_plane.ingestion_runs and data_plane.canonical_lineage, which the
-- backfill engine also writes, are owned by apps/data_platform/sql/control_schema.sql
-- and are deliberately not defined here.

-- Index on core.stores for tenant-scoped opened_on queries
CREATE INDEX IF NOT EXISTS idx_stores_tenant_opened_on
    ON core.stores(tenant_id, opened_on);

DO $store_opening_lineage$
BEGIN
    IF to_regclass('intake.source_registry') IS NULL
       AND to_regclass('intake.source_snapshots') IS NULL THEN
        RETURN;
    END IF;
    IF to_regclass('intake.source_registry') IS NULL
       OR to_regclass('intake.source_snapshots') IS NULL THEN
        RAISE EXCEPTION 'The optional Intake context is only partially installed'
            USING ERRCODE = '55000';
    END IF;

    -- Store opening authority lineage ledger
    CREATE TABLE IF NOT EXISTS intake.store_opening_authority_lineage (
        lineage_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        source_snapshot_id UUID NOT NULL REFERENCES intake.source_snapshots(source_snapshot_id),
        source_id TEXT NOT NULL REFERENCES intake.source_registry(source_id),
        tenant_id UUID NOT NULL REFERENCES core.tenants(tenant_id),
        store_id UUID NOT NULL REFERENCES core.stores(store_id),
        opened_on DATE NOT NULL,
        authority_type VARCHAR(100) NOT NULL,
        provenance_note TEXT,
        content_sha256 VARCHAR(64) NOT NULL,
        projected_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT uq_store_opening_snapshot UNIQUE (source_snapshot_id, store_id)
    );

    CREATE INDEX IF NOT EXISTS idx_store_opening_lineage_tenant
        ON intake.store_opening_authority_lineage(tenant_id, store_id);

    -- Register only when the ledger exists, so a skipped intake context is not
    -- recorded as applied.
    IF to_regclass('odp_runtime.schema_migrations') IS NOT NULL THEN
        INSERT INTO odp_runtime.schema_migrations (migration_id, applied_at)
        VALUES ('000010_store_opening_authority_lineage', CURRENT_TIMESTAMP)
        ON CONFLICT (migration_id) DO NOTHING;
    END IF;
END;
$store_opening_lineage$;
