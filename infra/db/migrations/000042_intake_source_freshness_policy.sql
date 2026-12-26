-- Declared per-source freshness periods, decided 2026-12-24 (see
-- docs/evidence/human-decisions/ODP-HUMAN-DECISION-RECORDS-001/2026-12-24-intake-source-freshness-policy.md).
-- Sources registered later get the same values from register_sources_and_parsers.
-- Fills only undeclared policies of already registered sources. It adds no
-- source and changes no other column: queued scores pin version, approvals and
-- updated_at, so touching those would refuse them.
DO $source_freshness_policy$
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
  IF (SELECT count(*) FROM pg_attribute
      WHERE attrelid = to_regclass('intake.source_registry') AND NOT attisdropped
        AND attname IN ('freshness_policy_version', 'freshness_max_age_seconds')) <> 2 THEN
    RAISE EXCEPTION 'The Intake source freshness columns are missing; apply 000041 first'
      USING ERRCODE = '55000';
  END IF;

  UPDATE intake.source_registry AS registry
  SET freshness_policy_version = 'intake-source-freshness-20261224-v1',
      freshness_max_age_seconds = declared.max_age_seconds
  FROM (VALUES
    ('SRC-591', 604800),
    ('SRC-RAKUYA', 604800),
    ('SRC-HOUSEFUN', 604800),
    ('SRC-BROKER', 1209600)
  ) AS declared (source_id, max_age_seconds)
  WHERE registry.source_id = declared.source_id
    AND registry.freshness_policy_version IS NULL
    AND registry.freshness_max_age_seconds IS NULL;
END;
$source_freshness_policy$;
