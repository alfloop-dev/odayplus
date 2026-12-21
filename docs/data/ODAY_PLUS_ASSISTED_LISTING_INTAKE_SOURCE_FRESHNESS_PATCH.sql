-- Versioned per-source evidence freshness policy, selected 2026-12-21.
-- No source receives a default maximum age; an undeclared policy reads UNKNOWN.
-- The policy is read evidence only: it grants or revokes no source access.
-- The generic PostgreSQL profile may omit this optional bounded context.
-- Skip only a wholly absent context; never repair or grant a partial install.
DO $source_freshness$
BEGIN
  IF to_regclass('intake.source_registry') IS NULL
     AND to_regclass('intake.intakes') IS NULL THEN
    RETURN;
  END IF;
  IF to_regclass('intake.source_registry') IS NULL
     OR to_regclass('intake.intakes') IS NULL THEN
    RAISE EXCEPTION 'The optional Intake context is only partially installed'
      USING ERRCODE = '55000';
  END IF;

  ALTER TABLE intake.source_registry
    ADD COLUMN IF NOT EXISTS freshness_policy_version text,
    ADD COLUMN IF NOT EXISTS freshness_max_age_seconds integer;

  ALTER TABLE intake.source_registry
    DROP CONSTRAINT IF EXISTS source_registry_freshness_policy_check;
  ALTER TABLE intake.source_registry
    ADD CONSTRAINT source_registry_freshness_policy_check CHECK (
      (freshness_policy_version IS NULL AND freshness_max_age_seconds IS NULL)
      OR (freshness_policy_version IS NOT NULL
          AND freshness_max_age_seconds IS NOT NULL
          AND btrim(freshness_policy_version) <> ''
          AND freshness_max_age_seconds > 0)
    );
END;
$source_freshness$;
