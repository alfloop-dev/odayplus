-- ODay Plus model-ready contracts, version 2026-12-31.1.
--
-- Apply only after the canonical PostgreSQL and data-plane migrations/backfill.
-- This artifact creates training rows exclusively by selecting persisted source
-- records. It does not create date spines, labels, or fallback rows.

CREATE SCHEMA IF NOT EXISTS model_ready;

CREATE TABLE IF NOT EXISTS model_ready.view_contracts (
    relation_name TEXT PRIMARY KEY,
    view_name TEXT NOT NULL UNIQUE,
    view_version TEXT NOT NULL,
    source_relations TEXT[] NOT NULL,
    contract_state TEXT NOT NULL CHECK (contract_state IN ('ACTIVE', 'BLOCKED')),
    training_enabled BOOLEAN NOT NULL,
    blocked_reason TEXT,
    installer_sha256 TEXT CHECK (
        installer_sha256 IS NULL OR installer_sha256 ~ '^[0-9a-f]{64}$'
    ),
    installed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (
        (contract_state = 'ACTIVE' AND training_enabled AND blocked_reason IS NULL)
        OR
        (contract_state = 'BLOCKED' AND NOT training_enabled AND blocked_reason IS NOT NULL)
    ),
    CHECK (NOT training_enabled OR cardinality(source_relations) > 0)
);

COMMENT ON TABLE model_ready.view_contracts IS
    'Fail-closed registry for versioned model-ready relations and outcome readiness.';

-- Approved recovery of an orders run that can never qualify by itself: it
-- stopped while RUNNING, failed after projecting, or failed reconciliation.
-- A row records who approved it and what a later clean full reread contained;
-- it is written only by apps.data_platform.store.settle_order_run, and the
-- view below re-checks it on every read. The original run is never changed.
CREATE TABLE IF NOT EXISTS model_ready.order_run_settlement_approvals (
    run_id UUID NOT NULL REFERENCES data_plane.ingestion_runs(run_id),
    completion_run_id UUID NOT NULL REFERENCES data_plane.ingestion_runs(run_id),
    run_status TEXT NOT NULL CHECK (
        run_status IN ('RUNNING', 'FAILED', 'RECONCILIATION_FAILED')
    ),
    run_processed_count BIGINT NOT NULL,
    run_finished_at TIMESTAMPTZ,
    completion_finished_at TIMESTAMPTZ NOT NULL,
    -- Set when the records already known at run_finished_at, taken from the
    -- reread, reproduced the run's own recorded source checksum.
    reproduced_source_checksum TEXT CHECK (length(reproduced_source_checksum) = 64),
    reread_snapshot_ids UUID[] NOT NULL CHECK (array_position(reread_snapshot_ids, NULL) IS NULL),
    reason TEXT NOT NULL CHECK (btrim(reason) <> ''),
    evidence_ref TEXT NOT NULL CHECK (btrim(evidence_ref) <> ''),
    approved_by TEXT NOT NULL CHECK (btrim(approved_by) <> ''),
    approved_at TIMESTAMPTZ NOT NULL,
    recorded_by TEXT NOT NULL CHECK (btrim(recorded_by) <> ''),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    revoked_at TIMESTAMPTZ,
    revoked_by TEXT,
    revoke_reason TEXT,
    PRIMARY KEY (run_id, completion_run_id),
    CHECK (run_id <> completion_run_id),
    CHECK (lower(btrim(approved_by)) <> lower(btrim(recorded_by))),
    CHECK (approved_at <= recorded_at),
    CHECK ((run_status = 'RECONCILIATION_FAILED') = (reproduced_source_checksum IS NOT NULL)),
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL)
           AND (revoked_at IS NULL) = (revoke_reason IS NULL))
);

COMMENT ON TABLE model_ready.order_run_settlement_approvals IS
    'Audited approvals consumed only by model_ready.order_run_settlements. Revoke, never delete.';

CREATE OR REPLACE VIEW model_ready.order_run_settlements AS
WITH RECURSIVE clean_order_runs AS (
    -- One reconciliation rule for EOF candidates, bounded predecessors and
    -- the historical bad-run veto below. No per-chunk EOF requirement.
    SELECT ingestion.*
    FROM data_plane.ingestion_runs AS ingestion
    WHERE ingestion.source_database = 'fongniao_prod'
      AND ingestion.source_kind = 'orders'
      AND ingestion.status = 'SUCCEEDED'
      AND ingestion.reconciled
      AND ingestion.quarantined_count = 0
      AND ingestion.processed_count = ingestion.valid_loaded
      AND ingestion.finished_at IS NOT NULL
),
closed_order_segments AS (
    SELECT run_id, source_database, partition_key, window_start, window_end,
           resumed_from, final_cursor, started_at, finished_at, partition_complete
    FROM clean_order_runs
    WHERE window_start < window_end
      AND started_at >= window_end
      AND started_at <= finished_at
),
order_cursor_edges AS (
    -- Both traversals use the same source, physical scope and cursor boundary.
    SELECT predecessor.run_id AS predecessor_run_id, successor.run_id AS successor_run_id
    FROM closed_order_segments AS predecessor
    INNER JOIN closed_order_segments AS successor
        ON predecessor.source_database = successor.source_database
       AND predecessor.partition_key = successor.partition_key
       AND predecessor.window_start = successor.window_start
       AND predecessor.window_end = successor.window_end
       AND predecessor.final_cursor = successor.resumed_from
       AND predecessor.finished_at <= successor.started_at
       AND predecessor.started_at < successor.started_at
),
rooted_order_segments AS (
    SELECT run_id FROM closed_order_segments WHERE resumed_from IS NULL
    UNION
    SELECT edge.successor_run_id
    FROM rooted_order_segments AS prefix
    INNER JOIN order_cursor_edges AS edge ON edge.predecessor_run_id = prefix.run_id
),
closed_order_eofs AS (
    SELECT segment.run_id
    FROM closed_order_segments AS segment
    INNER JOIN rooted_order_segments AS rooted ON rooted.run_id = segment.run_id
    WHERE segment.partition_complete
),
reread AS (
    -- A segment must be reachable both from a closed-window start and from
    -- this EOF. Another branch with the same final cursor is not sufficient.
    SELECT completion.run_id AS completion_run_id, completion.run_id,
           completion.resumed_from, completion.started_at
    FROM closed_order_segments AS completion
    INNER JOIN closed_order_eofs AS eof ON eof.run_id = completion.run_id
    UNION
    SELECT successor.completion_run_id, predecessor.run_id,
           predecessor.resumed_from, predecessor.started_at
    FROM reread AS successor
    INNER JOIN order_cursor_edges AS edge ON edge.successor_run_id = successor.run_id
    INNER JOIN rooted_order_segments AS prefix ON prefix.run_id = edge.predecessor_run_id
    INNER JOIN closed_order_segments AS predecessor ON predecessor.run_id = prefix.run_id
),
approved_order_runs AS (
    -- An approval holds only while the run is exactly as approved, has no
    -- quarantine, stopped before a clean whole-window reread began, and every
    -- record it projected is a member of that reread. A run still marked
    -- RUNNING must be a day older than the reread: no job lasts that long, so
    -- that day stands in for the finish it never recorded.
    SELECT chunk.run_id, chunk.source_database, chunk.source_kind, chunk.partition_key,
           chunk.window_start, chunk.window_end, chunk.status, chunk.resumed_from,
           coalesce(chunk.finished_at, chunk.started_at + interval '24 hours') AS finished_at,
           approval.completion_run_id AS approved_completion_run_id,
           approval.recorded_at AS approval_recorded_at,
           (approval.reproduced_source_checksum IS NOT NULL
            AND chunk.partition_complete
            AND chunk.processed_count > 0) AS scope_reproduced
    FROM model_ready.order_run_settlement_approvals AS approval
    INNER JOIN data_plane.ingestion_runs AS chunk
        ON chunk.run_id = approval.run_id
       AND chunk.source_kind = 'orders'
       AND chunk.status = approval.run_status
       AND chunk.processed_count = approval.run_processed_count
       AND chunk.finished_at IS NOT DISTINCT FROM approval.run_finished_at
       AND (approval.run_status <> 'RECONCILIATION_FAILED'
            OR chunk.source_checksum = approval.reproduced_source_checksum)
    INNER JOIN clean_order_runs AS completion
        ON completion.run_id = approval.completion_run_id
       AND completion.finished_at = approval.completion_finished_at
       AND completion.processed_count = cardinality(approval.reread_snapshot_ids)
    WHERE approval.revoked_at IS NULL
      AND completion.resumed_from IS NULL
      AND completion.partition_complete
      AND chunk.quarantined_count = 0
      AND (chunk.finished_at IS NULL OR chunk.started_at <= chunk.finished_at)
      AND coalesce(chunk.finished_at, chunk.started_at + interval '24 hours') < completion.started_at
      AND NOT EXISTS (
          SELECT 1 FROM data_plane.quarantined_records AS chunk_quarantine
          WHERE chunk_quarantine.run_id = chunk.run_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM data_plane.canonical_lineage AS late_lineage
          WHERE late_lineage.run_id = chunk.run_id
            AND late_lineage.projected_at >= completion.started_at
      )
      AND NOT EXISTS (
          SELECT owned.source_snapshot_id FROM data_plane.canonical_lineage AS owned
          WHERE owned.run_id = chunk.run_id
          EXCEPT
          SELECT unnest(approval.reread_snapshot_ids)
      )
),
recoverable_order_runs AS (
    -- Runs a later reread may account for. Clean work and empty failures may
    -- use any covering reread; approved work only the reread it was approved
    -- with. Kept as separate arms so approvals cost nothing when there are none.
    SELECT chunk.run_id, chunk.source_database, chunk.source_kind, chunk.partition_key,
           chunk.window_start, chunk.window_end, chunk.status, chunk.resumed_from,
           chunk.finished_at,
           NULL::uuid AS approved_completion_run_id,
           NULL::timestamptz AS approval_recorded_at,
           FALSE AS scope_reproduced
    FROM data_plane.ingestion_runs AS chunk
    WHERE chunk.source_kind = 'orders'
      AND chunk.started_at <= chunk.finished_at
      AND (
          EXISTS (SELECT 1 FROM clean_order_runs AS clean WHERE clean.run_id = chunk.run_id)
          OR (
              chunk.status = 'FAILED'
              AND chunk.processed_count = 0
              AND chunk.valid_loaded = 0
              AND chunk.quarantined_count = 0
              AND NOT EXISTS (
                  SELECT 1 FROM data_plane.canonical_lineage AS failed_lineage
                  WHERE failed_lineage.run_id = chunk.run_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM data_plane.quarantined_records AS failed_quarantine
                  WHERE failed_quarantine.run_id = chunk.run_id
              )
          )
      )
    UNION ALL
    SELECT * FROM approved_order_runs
),
order_run_settlement AS (
    -- One per-run recovery relation, consumed by partition validation and by
    -- target/prior/global settlement below. Labels are not extraction identity.
    -- NULL legacy bounds cannot form a cursor edge. A fresh covering reread
    -- may account for clean legacy work (or an empty failure), but never for
    -- projected/quarantined failed work without an approved content proof.
    -- Its EOF, or the later approval, supplies the real clock.
    SELECT chunk.run_id, completion.run_id AS completion_run_id,
           greatest(chunk.finished_at, completion.finished_at, chunk.approval_recorded_at) AS finished_at
    FROM recoverable_order_runs AS chunk
    INNER JOIN clean_order_runs AS completion
        ON chunk.source_database = completion.source_database
       AND chunk.source_kind = completion.source_kind
       AND (chunk.approved_completion_run_id IS NULL
            OR chunk.approved_completion_run_id = completion.run_id)
    INNER JOIN closed_order_eofs AS eof ON eof.run_id = completion.run_id
    WHERE (
          -- The reread reproduced everything a run that reached its own EOF
          -- had read, so its recorded or lossy bounds add nothing.
          chunk.scope_reproduced
          OR (
              chunk.partition_key = completion.partition_key
              AND chunk.window_start = completion.window_start
              AND chunk.window_end = completion.window_end
              AND (
                  EXISTS (SELECT 1 FROM closed_order_eofs AS own_eof WHERE own_eof.run_id = chunk.run_id)
                  OR EXISTS (
                      SELECT 1 FROM reread
                      WHERE reread.completion_run_id = completion.run_id
                        AND (
                            reread.run_id = chunk.run_id
                            OR (
                                chunk.finished_at < reread.started_at
                                AND (
                                    reread.resumed_from IS NULL
                                    OR (chunk.status = 'FAILED'
                                        AND reread.resumed_from = chunk.resumed_from)
                                )
                            )
                        )
                  )
              )
          )
          OR (
              -- Only a from-beginning read can cover another scope. A suffix
              -- (even zero-row EOF with the same label/cursor) cannot do so.
              -- The bounds are tested first: they rule out nearly every pair of runs,
              -- and each pair left scans the whole reread chain. IS TRUE also rules
              -- out runs without recorded bounds, whose comparison is NULL.
              (
                  (completion.window_start <= chunk.window_start
                   AND completion.window_end >= chunk.window_end)
                  OR (
                      chunk.window_start IS NULL AND chunk.window_end IS NULL
                      -- Lossy legacy labels give a conservative *outer* scope
                      -- for a new covering reread, never historical bounds.
                      AND chunk.partition_key
                          ~ '^([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{4}-[0-9]{2}-[0-9]{2}__[0-9]{4}-[0-9]{2}-[0-9]{2})$'
                      AND to_char(completion.window_start AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US')
                          <= (split_part(chunk.partition_key, '__', 1) || ' 00:00:00.000000')
                      AND to_char(completion.window_end AT TIME ZONE 'UTC', 'YYYY-MM-DD')
                          > split_part(chunk.partition_key, '__',
                              CASE WHEN position('__' IN chunk.partition_key) > 0 THEN 2 ELSE 1 END)
                  )
              ) IS TRUE
              AND EXISTS (
                  SELECT 1 FROM reread
                  WHERE reread.completion_run_id = completion.run_id
                    AND reread.resumed_from IS NULL
                    AND chunk.finished_at < reread.started_at
              )
          )
      )
),
authoritative_order_partitions AS (
    -- Validate each actual window independently. Overlapping bounded work can
    -- settle through its OWN exact-window proof; it need not belong to a daily
    -- cursor chain. Later partial/bad work of the same window still revokes an
    -- old EOF, even if it projected only another tenant/store (or no lineage).
    SELECT completion.run_id, completion.source_database, completion.partition_key,
           completion.window_start, completion.window_end, completion.finished_at
    FROM clean_order_runs AS completion
    INNER JOIN closed_order_eofs AS eof ON eof.run_id = completion.run_id
    WHERE NOT EXISTS (
          SELECT 1 FROM data_plane.ingestion_runs AS chunk
          WHERE chunk.source_database = completion.source_database
            AND chunk.source_kind = completion.source_kind
            AND (
                (chunk.window_start = completion.window_start
                 AND chunk.window_end = completion.window_end)
                OR (chunk.window_start IS NULL AND chunk.partition_key = completion.partition_key)
            )
            AND NOT EXISTS (
                SELECT 1 FROM order_run_settlement AS settlement
                WHERE settlement.run_id = chunk.run_id
                  AND settlement.completion_run_id = completion.run_id
            )
      )
)
SELECT settlement.run_id, settlement.finished_at,
       proof.run_id AS eof_run_id, proof.finished_at AS eof_finished_at,
       proof.source_database, proof.window_start, proof.window_end
FROM order_run_settlement AS settlement
INNER JOIN authoritative_order_partitions AS proof
    ON proof.run_id = settlement.completion_run_id;

CREATE OR REPLACE VIEW model_ready.order_calendar_day_proofs AS
WITH authoritative_order_partitions AS (
    SELECT eof_run_id, eof_finished_at, source_database, window_start, window_end
    FROM model_ready.order_run_settlements
    WHERE run_id = eof_run_id
),
settled_order_runs AS (
    SELECT run_id, min(finished_at) AS finished_at
    FROM model_ready.order_run_settlements
    GROUP BY run_id
),
calendar_windows AS (
    SELECT proof.*,
           (window_start AT TIME ZONE 'UTC')::date AS utc_start_date,
           (window_end AT TIME ZONE 'UTC')::date AS utc_end_date,
           (window_start AT TIME ZONE 'Asia/Taipei')::date AS taipei_start_date
    FROM authoritative_order_partitions AS proof
),
taipei_days AS (
    SELECT * FROM calendar_windows
    WHERE window_start = taipei_start_date::timestamp AT TIME ZONE 'Asia/Taipei'
      AND window_end = (taipei_start_date + 1)::timestamp AT TIME ZONE 'Asia/Taipei'
),
calendar_day_witnesses AS (
    SELECT source_database, utc_start_date AS partition_date,
           ARRAY[eof_run_id::text] AS run_ids, eof_finished_at AS finished_at,
           FALSE AS taipei_pair, 'UTC'::text AS calendar_timezone
    FROM calendar_windows
    WHERE window_start = utc_start_date::timestamp AT TIME ZONE 'UTC'
      AND window_end = (utc_start_date + 1)::timestamp AT TIME ZONE 'UTC'
    UNION ALL
    SELECT preceding.source_database, preceding.utc_end_date,
           ARRAY[preceding.eof_run_id::text, following.eof_run_id::text],
           greatest(preceding.eof_finished_at, following.eof_finished_at), TRUE, 'UTC'
    FROM taipei_days AS preceding
    INNER JOIN taipei_days AS following
        ON following.source_database = preceding.source_database
       AND following.window_start = preceding.window_end
    WHERE preceding.window_start <= preceding.utc_end_date::timestamp AT TIME ZONE 'UTC'
      AND preceding.window_end > preceding.utc_end_date::timestamp AT TIME ZONE 'UTC'
      AND following.window_end >= (preceding.utc_end_date + 1)::timestamp AT TIME ZONE 'UTC'
    UNION ALL
    SELECT source_database, taipei_start_date,
           ARRAY[eof_run_id::text], eof_finished_at, FALSE, 'Asia/Taipei'
    FROM taipei_days
),
calendar_day_bounds AS (
    SELECT witness.*,
           partition_date::timestamp AT TIME ZONE calendar_timezone AS day_start,
           (partition_date + 1)::timestamp AT TIME ZONE calendar_timezone AS day_end
    FROM calendar_day_witnesses AS witness
),
settled_calendar_days AS (
    -- Exact calendar windows and paired UTC proofs use the same overlap veto.
    -- Preserve the EOF clock of bounded work which needed its own settlement.
    SELECT witness.source_database, witness.partition_date, witness.run_ids,
           greatest(witness.finished_at, overlap.finished_at) AS finished_at,
           witness.taipei_pair, witness.day_start AS window_start, witness.day_end AS window_end,
           witness.calendar_timezone
    FROM calendar_day_bounds AS witness
    LEFT JOIN LATERAL (
        SELECT bool_and(settled.run_id IS NOT NULL) AS complete,
               max(settled.finished_at) FILTER (WHERE own_eof.eof_run_id IS NULL) AS finished_at
        FROM data_plane.ingestion_runs AS chunk
        LEFT JOIN settled_order_runs AS settled ON settled.run_id = chunk.run_id
        LEFT JOIN authoritative_order_partitions AS own_eof ON own_eof.eof_run_id = chunk.run_id
        WHERE chunk.source_database = witness.source_database
          AND chunk.source_kind = 'orders'
          AND (
              (chunk.window_start < witness.day_end AND chunk.window_end > witness.day_start)
              OR (
                  chunk.window_start IS NULL
                  -- Historical date-only labels are conservative UTC spans.
                  AND split_part(chunk.partition_key, '__', 1)
                      <= ((witness.day_end - interval '1 microsecond') AT TIME ZONE 'UTC')::date::text
                  AND split_part(chunk.partition_key, '__',
                          CASE WHEN position('__' IN chunk.partition_key) > 0 THEN 2 ELSE 1 END)
                      >= (witness.day_start AT TIME ZONE 'UTC')::date::text
              )
          )
    ) AS overlap ON TRUE
    WHERE coalesce(overlap.complete, FALSE)
)
SELECT DISTINCT ON (source_database, calendar_timezone, partition_date, taipei_pair)
       source_database, partition_date, run_ids, finished_at, taipei_pair,
       window_start, window_end, calendar_timezone
FROM settled_calendar_days
ORDER BY source_database, calendar_timezone, partition_date, taipei_pair, finished_at, run_ids;

CREATE OR REPLACE VIEW model_ready.order_utc_day_proofs AS
SELECT source_database, partition_date, run_ids, finished_at, taipei_pair, window_start, window_end
FROM model_ready.order_calendar_day_proofs
WHERE calendar_timezone = 'UTC';

CREATE OR REPLACE VIEW model_ready.geographic_order_utc_days AS
WITH historical_utc_days AS (
    -- Keep the date-only compatibility rule for geographic v2 history. Once
    -- recorded bounds touch that day, trust only the common window proof.
    SELECT ingestion.partition_key::date AS partition_date,
           max(ingestion.finished_at) AS finished_at,
           array_agg(DISTINCT ingestion.run_id::text ORDER BY ingestion.run_id::text) AS run_ids
    FROM data_plane.ingestion_runs AS ingestion
    WHERE ingestion.source_database = 'fongniao_prod'
      AND ingestion.source_kind = 'orders'
      AND ingestion.status = 'SUCCEEDED'
      AND ingestion.reconciled
      AND ingestion.partition_complete
      AND ingestion.quarantined_count = 0
      AND ingestion.processed_count = ingestion.valid_loaded
      AND ingestion.finished_at IS NOT NULL
      AND ingestion.partition_key ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
      AND ingestion.window_start IS NULL AND ingestion.window_end IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM data_plane.ingestion_runs AS bounded
          WHERE bounded.source_database = ingestion.source_database
            AND bounded.source_kind = ingestion.source_kind
            AND bounded.window_start < (ingestion.partition_key::date + 1)::timestamp AT TIME ZONE 'UTC'
            AND bounded.window_end > ingestion.partition_key::date::timestamp AT TIME ZONE 'UTC'
      )
    GROUP BY ingestion.partition_key::date
),
modern_utc_days AS (
    SELECT DISTINCT ON (partition_date) partition_date, finished_at, run_ids
    FROM model_ready.order_utc_day_proofs
    ORDER BY partition_date, finished_at, taipei_pair, run_ids
)
SELECT partition_date, finished_at, run_ids FROM historical_utc_days
UNION ALL
SELECT partition_date, finished_at, run_ids FROM modern_utc_days;

CREATE OR REPLACE VIEW model_ready.forecast_store_days AS
WITH settled_order_runs AS (
    SELECT run_id, min(finished_at) AS finished_at,
           -- The EOF whose clock is used above also supplies the digests of a
           -- run that could only be settled by approval.
           (array_agg(eof_run_id ORDER BY finished_at, eof_run_id))[1] AS eof_run_id
    FROM model_ready.order_run_settlements
    GROUP BY run_id
),
owned_run_members AS (
    -- Lineage keeps one owner per snapshot: the first run that projected it.
    -- Same encoding as apps.data_platform.serialization.aggregate_checksum.
    SELECT member.run_id, count(DISTINCT member.digest) AS member_count,
           encode(sha256(convert_to(
               string_agg(DISTINCT member.digest, E'\n' ORDER BY member.digest), 'UTF8'
           )), 'hex') AS checksum
    FROM (
        SELECT lineage.run_id,
               (lineage.source_snapshot_id::text || ':' || nullif(lineage.content_sha256, ''))
                   COLLATE "C" AS digest
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS owner
            ON owner.run_id = lineage.run_id AND owner.source_kind = lineage.source_kind
    ) AS member
    GROUP BY member.run_id
),
run_digests AS (
    -- NULL: a digest is absent, so nothing is measured. FALSE: digests disagree.
    SELECT run.run_id,
           CASE
               WHEN nullif(evidence.source_checksum, '') IS NULL
                 OR nullif(evidence.raw_checksum, '') IS NULL
                 OR nullif(evidence.canonical_checksum, '') IS NULL THEN NULL
               WHEN evidence.source_checksum <> evidence.raw_checksum
                 OR evidence.raw_checksum <> evidence.canonical_checksum THEN FALSE
               -- Recompute only when lineage still holds every record the run
               -- read. A run that reread another run's snapshots owns fewer:
               -- its recorded digests stand, neither recomputed nor refuted.
               WHEN members.member_count >= evidence.processed_count
                   THEN members.checksum = evidence.canonical_checksum
               ELSE TRUE
           END AS digests_agree
    FROM data_plane.ingestion_runs AS run
    LEFT JOIN settled_order_runs AS settled
        ON settled.run_id = run.run_id AND run.status <> 'SUCCEEDED'
    INNER JOIN data_plane.ingestion_runs AS evidence
        ON evidence.run_id = coalesce(settled.eof_run_id, run.run_id)
    LEFT JOIN owned_run_members AS members ON members.run_id = evidence.run_id
),
transaction_digests AS (
    -- Joined once as a set; a reader that ignores these columns pays nothing.
    SELECT lineage.tenant_id, lineage.canonical_id,
           array_agg(DISTINCT lineage.source_snapshot_id::text)
               FILTER (WHERE NOT run_digests.digests_agree) AS mismatched_snapshot_ids,
           bool_and(
               run_digests.digests_agree IS NOT NULL
               AND nullif(lineage.content_sha256, '') IS NOT NULL
           ) AS evidence_complete
    FROM data_plane.canonical_lineage AS lineage
    INNER JOIN run_digests ON run_digests.run_id = lineage.run_id
    WHERE lineage.canonical_table = 'core.transactions'
    GROUP BY lineage.tenant_id, lineage.canonical_id
),
orders_scope AS (
    -- Mongo orders windows on createdAt OR updatedAt in global _id order.
    -- The unprojected bounded tail has no persisted tenant/store/event-day
    -- scope. Absence of target lineage cannot prove it unrelated. Fail closed
    -- across this original source authority until the SAME settlement proof
    -- qualifies every partition; another day/source EOF cannot settle it.
    -- The current veto leaves unrelated work out of store-level label clocks.
    -- Taipei scoring also needs the historical veto at its prediction cutoff:
    -- a run starting at the cutoff is outside its inputs, and a settlement
    -- exactly at that cutoff was not available before it.
    SELECT coalesce(bool_and(proof.finished_at IS NOT NULL), TRUE) AS settled,
           coalesce(
               range_agg(tstzrange(ingestion.started_at, proof.finished_at, '(]')),
               '{}'::tstzmultirange
           ) AS unsettled_during
    FROM data_plane.ingestion_runs AS ingestion
    LEFT JOIN settled_order_runs AS proof USING (run_id)
    WHERE ingestion.source_database = 'fongniao_prod'
      AND ingestion.source_kind = 'orders'
),
transaction_source AS (
    SELECT
        store.tenant_id,
        txn.transaction_id,
        txn.store_id,
        txn.event_time,
        txn.observation_time,
        txn.ingested_at,
        txn.net_amount,
        (txn.transaction_status = 'succeeded' AND txn.currency = 'TWD')
            AS contributes_revenue,
        source.source_snapshot_ids,
        (
            source.source_run_complete
            -- The orders source windows on updatedAt as well as createdAt, so
            -- a later update of an already projected order is read by another
            -- day's partition. When that update is quarantined -- including by
            -- a FAILED chunk whose counters keep their schema-default zero --
            -- the retained canonical row is stale and this day's EOF proof
            -- cannot see it; an unresolved quarantine of the same order that
            -- is no older than its newest projection keeps it incomplete.
            AND NOT EXISTS (
                SELECT 1
                FROM data_plane.quarantined_records AS quarantine
                WHERE quarantine.source_kind = 'orders'
                  AND quarantine.source_id = ANY(source.order_source_ids)
                  AND quarantine.resolved_at IS NULL
                  AND quarantine.quarantined_at >= source.source_projected_at
            )
        ) AS source_run_complete,
        source.source_run_finished_at,
        source.source_partition_finished_at,
        source.source_projected_at,
        digests.mismatched_snapshot_ids AS digest_mismatched_snapshot_ids,
        digests.evidence_complete AS digest_evidence_complete
    FROM core.transactions AS txn
    INNER JOIN core.stores AS store
        ON store.store_id = txn.store_id
    LEFT JOIN data_plane.transaction_authority AS authority
        ON authority.transaction_id = txn.transaction_id
    LEFT JOIN transaction_digests AS digests
        ON digests.tenant_id = store.tenant_id AND digests.canonical_id = txn.transaction_id
    LEFT JOIN LATERAL (
        SELECT
            array_agg(
                DISTINCT lineage.source_snapshot_id::text
                ORDER BY lineage.source_snapshot_id::text
            ) AS source_snapshot_ids,
            (
                authority.source_kind = 'orders'
                AND coalesce(
                    bool_or(
                        lineage.source_snapshot_id = authority.source_snapshot_id
                        AND ingestion.source_kind = 'orders'
                    ),
                    FALSE
                )
                -- The settlement relation alone decides an orders run: it
                -- already requires clean, or approved and proven, work.
                AND bool_and(
                    (
                        ingestion.source_kind <> 'orders'
                        AND ingestion.status = 'SUCCEEDED'
                        AND ingestion.reconciled
                        AND ingestion.quarantined_count = 0
                        AND ingestion.processed_count = ingestion.valid_loaded
                        AND ingestion.finished_at IS NOT NULL
                    )
                    OR partition_proof.finished_at IS NOT NULL
                )
            ) AS source_run_complete,
            max(ingestion.finished_at) AS source_run_finished_at,
            max(partition_proof.finished_at) AS source_partition_finished_at,
            array_agg(DISTINCT lineage.source_id)
                FILTER (WHERE lineage.source_kind = 'orders') AS order_source_ids,
            max(lineage.projected_at) AS source_projected_at
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        -- createdAt sets event_time, but updatedAt can put a correction in a
        -- different source partition. Event-day EOF cannot finish that read:
        -- require the same shared proof for every contributing orders run's
        -- actual partition, retaining earlier clean partial chunks as lineage.
        LEFT JOIN LATERAL (
            SELECT min(proof.finished_at) AS finished_at
            FROM settled_order_runs AS proof
            WHERE ingestion.source_kind = 'orders'
              AND proof.run_id = ingestion.run_id
              AND (proof.finished_at >= ingestion.finished_at OR ingestion.finished_at IS NULL)
        ) AS partition_proof ON TRUE
        WHERE lineage.tenant_id = store.tenant_id
          AND lineage.canonical_table = 'core.transactions'
          AND lineage.canonical_id = txn.transaction_id
    ) AS source ON TRUE
    -- Status/currency select revenue, not evidence. A refund or currency exit
    -- can remove revenue while another order in this day remains stale until
    -- the correction's updatedAt partition reaches EOF. Retain its identity,
    -- lineage, completion proof and real availability in the daily verdict.
),
calendar_transactions AS (
    SELECT transaction_source.*, calendar.calendar_timezone,
           (event_time AT TIME ZONE calendar.calendar_timezone)::date AS date
    FROM transaction_source
    CROSS JOIN (VALUES ('UTC'::text), ('Asia/Taipei')) AS calendar(calendar_timezone)
),
transaction_daily AS (
    SELECT
        source_txn.calendar_timezone,
        source_txn.tenant_id,
        source_txn.store_id,
        source_txn.date,
        sum(source_txn.net_amount) FILTER (WHERE source_txn.contributes_revenue)
            ::double precision AS daily_net_revenue,
        count(*) FILTER (WHERE source_txn.contributes_revenue)::bigint AS transaction_count,
        max(
            greatest(
                source_txn.observation_time,
                source_txn.ingested_at,
                source_txn.source_partition_finished_at,
                CASE WHEN source_txn.calendar_timezone = 'Asia/Taipei'
                    THEN source_txn.source_projected_at END
            )
        ) AS source_available_at,
        -- bool_and ignores NULL, so a transaction without lineage rows must
        -- be folded to FALSE rather than vanish from the daily verdict.
        coalesce(
            bool_and(coalesce(cardinality(source_txn.source_snapshot_ids), 0) > 0),
            FALSE
        )
            AS lineage_complete,
        coalesce(
            bool_and(
                coalesce(
                    source_txn.observation_time >= source_txn.event_time
                    AND source_txn.ingested_at >= source_txn.observation_time
                    AND source_txn.source_run_complete,
                    FALSE
                )
            ),
            FALSE
        ) AS transaction_runs_complete,
        -- Source snapshot IDs are UUIDs, so commas can safely separate them.
        -- Flatten after grouping to keep one authority read per transaction.
        string_agg(array_to_string(source_txn.source_snapshot_ids, ','), ',')
            AS encoded_snapshot_ids,
        string_agg(array_to_string(source_txn.digest_mismatched_snapshot_ids, ','), ',')
            AS encoded_mismatched_snapshot_ids,
        -- A transaction without lineage has no source to look evidence up for.
        bool_and(coalesce(source_txn.digest_evidence_complete, FALSE)) AS digest_evidence_complete,
        max(source_txn.source_run_finished_at) AS source_run_finished_at
    FROM calendar_transactions AS source_txn
    GROUP BY
        source_txn.calendar_timezone, source_txn.tenant_id, source_txn.store_id, source_txn.date
    -- Preserve the original revenue-day domain: an all-nonrevenue day is a
    -- real gap, not a manufactured zero label or a zero-filled feature day.
    HAVING count(*) FILTER (WHERE source_txn.contributes_revenue) > 0
),
daily_partition_proof AS (
    SELECT calendar_timezone, partition_date, window_start, window_end, min(finished_at) AS finished_at
    FROM model_ready.order_calendar_day_proofs
    GROUP BY calendar_timezone, partition_date, window_start, window_end
),
mature_daily AS (
    SELECT
        transaction_daily.calendar_timezone,
        transaction_daily.tenant_id,
        transaction_daily.store_id,
        transaction_daily.date AS business_date,
        transaction_daily.date::timestamp AT TIME ZONE transaction_daily.calendar_timezone AS window_start,
        (transaction_daily.date + 1)::timestamp AT TIME ZONE transaction_daily.calendar_timezone AS window_end,
        transaction_daily.daily_net_revenue,
        transaction_daily.transaction_count,
        day_lineage.source_snapshot_ids,
        transaction_daily.lineage_complete,
        (
            transaction_daily.transaction_runs_complete
            AND proof.finished_at IS NOT NULL
        ) AS source_run_complete,
        orders_scope.settled AS source_scope_settled,
        greatest(
            transaction_daily.source_available_at,
            transaction_daily.source_run_finished_at,
            proof.finished_at,
            (transaction_daily.date + 1)::timestamp AT TIME ZONE transaction_daily.calendar_timezone
        ) AS label_maturity_time,
        orders_scope.unsettled_during AS source_scope_unsettled_during,
        transaction_daily.digest_evidence_complete,
        string_to_array(transaction_daily.encoded_mismatched_snapshot_ids, ',')
            AS digest_mismatched_snapshot_ids
    FROM transaction_daily
    LEFT JOIN LATERAL (
        SELECT array_agg(DISTINCT snapshot_id ORDER BY snapshot_id) AS source_snapshot_ids
        FROM unnest(string_to_array(transaction_daily.encoded_snapshot_ids, ','))
            AS lineage(snapshot_id)
    ) AS day_lineage ON TRUE
    LEFT JOIN daily_partition_proof AS proof
        ON proof.calendar_timezone = transaction_daily.calendar_timezone
       AND proof.partition_date = transaction_daily.date
       AND proof.window_start = transaction_daily.date::timestamp AT TIME ZONE transaction_daily.calendar_timezone
       AND proof.window_end = (transaction_daily.date + 1)::timestamp AT TIME ZONE transaction_daily.calendar_timezone
    CROSS JOIN orders_scope
),
ready_daily AS (
    SELECT mature_daily.*,
           CASE WHEN lineage_complete AND source_run_complete AND source_scope_settled
               THEN label_maturity_time END AS orders_ready_at
    FROM mature_daily
)
SELECT calendar_timezone, tenant_id, store_id, business_date, window_start, window_end,
       daily_net_revenue, transaction_count, source_snapshot_ids, lineage_complete,
       source_run_complete, source_scope_settled, label_maturity_time, orders_ready_at,
       (CASE WHEN orders_ready_at IS NULL THEN 0.0 ELSE 1.0 END)::double precision AS data_quality_score,
       source_scope_unsettled_during, digest_evidence_complete, digest_mismatched_snapshot_ids
FROM ready_daily;

COMMENT ON VIEW model_ready.forecast_store_days IS
    'Tenant/store revenue by UTC or Taipei business day. orders_ready_at attests transaction proof only; it does not attest reference-data freshness.';

CREATE OR REPLACE VIEW model_ready.forecast_reference_days AS
WITH latest_attempts AS (
    -- These are unbounded full snapshots. A newer attempt can change any
    -- reference, including when it was invoked with a different partition key.
    SELECT DISTINCT ON (source_kind) *
    FROM data_plane.ingestion_runs
    WHERE source_database = 'fongniao_prod' AND source_kind IN ('place', 'device')
    ORDER BY source_kind, started_at DESC, run_id
),
reference_runs AS (
    SELECT attempt.*
    FROM latest_attempts AS attempt
    WHERE attempt.status = 'SUCCEEDED'
      AND attempt.reconciled AND attempt.partition_complete
      AND attempt.resumed_from IS NULL
      AND attempt.window_start IS NULL AND attempt.window_end IS NULL
      AND attempt.quarantined_count = 0
      AND attempt.processed_count = attempt.valid_loaded
      AND cardinality(attempt.reference_snapshot_ids) = attempt.processed_count
      AND array_position(attempt.reference_snapshot_ids, NULL) IS NULL
      AND attempt.reference_snapshot_finished_at = attempt.finished_at
      AND attempt.started_at <= attempt.finished_at
      AND NOT EXISTS (
          SELECT 1
          FROM data_plane.ingestion_runs AS other
          WHERE other.source_database = attempt.source_database
            AND other.source_kind = attempt.source_kind
            AND other.run_id <> attempt.run_id
            AND (
                other.started_at = attempt.started_at
                OR other.status = 'RUNNING'
                OR other.finished_at IS NULL
                OR other.finished_at > attempt.started_at
            )
      )
),
reference_pairs AS (
    SELECT place.run_id AS place_run_id, device.run_id AS device_run_id,
           place.finished_at AS place_finished_at, device.finished_at AS device_finished_at,
           business_day.business_date
    FROM reference_runs AS place
    CROSS JOIN reference_runs AS device
    CROSS JOIN LATERAL (
        SELECT (place.started_at AT TIME ZONE 'Asia/Taipei')::date - 1 AS business_date
    ) AS business_day
    WHERE place.source_kind = 'place' AND device.source_kind = 'device'
      AND place.partition_key = to_char(business_day.business_date, 'YYYY-MM-DD')
      AND device.partition_key = place.partition_key
      AND device.started_at >= (business_day.business_date + 1)::timestamp AT TIME ZONE 'Asia/Taipei'
),
reference_members AS NOT MATERIALIZED (
    SELECT member.*,
           (
               original.source_database = reference.source_database
               AND original.source_kind = reference.source_kind
               AND member.projected_at <= reference.finished_at
               AND NOT EXISTS (
                   SELECT 1 FROM data_plane.quarantined_records AS quarantine
                   WHERE quarantine.source_kind = member.source_kind
                     AND quarantine.source_id = member.source_id
                     AND quarantine.resolved_at IS NULL
                     AND quarantine.quarantined_at >= member.projected_at
               )
               AND NOT EXISTS (
                   SELECT 1 FROM data_plane.tombstones AS tombstone
                   WHERE tombstone.tenant_id = member.tenant_id
                     AND tombstone.entity_type = member.source_kind
                     AND tombstone.entity_id = member.source_id
                     AND (member.source_version IS NULL OR tombstone.source_version >= member.source_version)
               )
           ) AS member_valid
    FROM reference_runs AS reference
    INNER JOIN data_plane.canonical_lineage AS member
        ON member.source_snapshot_id = ANY(reference.reference_snapshot_ids)
       AND member.source_kind = reference.source_kind
       AND member.canonical_table = CASE reference.source_kind
            WHEN 'place' THEN 'core.stores' ELSE 'core.machines' END
    LEFT JOIN data_plane.ingestion_runs AS original ON original.run_id = member.run_id
)
SELECT proof.business_date, store.tenant_id, store.store_id,
       proof.place_run_id, proof.device_run_id,
       greatest(proof.place_finished_at, proof.device_finished_at) AS reference_ready_at,
       least(store.effective_to, devices.effective_to) AS reference_effective_until,
       ARRAY(
           SELECT snapshot_id
           FROM unnest(array_prepend(place.snapshot_id, devices.snapshot_ids)) AS snapshot(snapshot_id)
           ORDER BY snapshot_id
       ) AS reference_snapshot_ids
FROM reference_pairs AS proof
CROSS JOIN core.stores AS store
INNER JOIN LATERAL (
    SELECT min(member.source_snapshot_id::text) AS snapshot_id
    FROM reference_members AS member
    WHERE member.source_kind = 'place'
      AND member.tenant_id = store.tenant_id
      AND member.canonical_id = store.store_id
      AND member.source_id = store.source_store_id
    HAVING count(*) = 1 AND bool_and(coalesce(member.member_valid, FALSE))
) AS place ON TRUE
INNER JOIN LATERAL (
    SELECT array_agg(member.source_snapshot_id::text) AS snapshot_ids,
           array_agg(member.canonical_id) AS machine_ids,
           min(machine.effective_to) FILTER (WHERE current_machine.effective)
               AS effective_to
    FROM reference_members AS member
    LEFT JOIN core.machines AS machine ON machine.machine_id = member.canonical_id
    CROSS JOIN LATERAL (
        SELECT machine.machine_status <> 'retired'
            AND machine.effective_from <= proof.device_finished_at
            AND proof.device_finished_at < machine.effective_to AS effective
    ) AS current_machine
    WHERE member.source_kind = 'device'
      AND member.tenant_id = store.tenant_id
      AND member.reference_store_id = store.store_id
    HAVING count(*) FILTER (WHERE current_machine.effective) > 0
       AND count(*) = count(DISTINCT member.canonical_id)
       AND bool_and(coalesce(
           member.member_valid AND machine.store_id = store.store_id
           AND machine.source_machine_id = member.source_id
           AND machine.updated_at <= proof.device_finished_at
           AND machine.machine_status IN ('active', 'inactive', 'maintenance', 'retired'),
           FALSE
       ))
) AS devices ON TRUE
WHERE store.is_current
  AND store.updated_at <= proof.place_finished_at
  AND store.effective_from <= proof.place_finished_at
  AND greatest(proof.place_finished_at, proof.device_finished_at)
      < least(store.effective_to, devices.effective_to)
  AND NOT EXISTS (
      SELECT 1
      FROM core.machines AS expected
      WHERE expected.store_id = store.store_id
        AND expected.machine_status <> 'retired'
        AND proof.device_finished_at < expected.effective_to
        AND (
            expected.updated_at > proof.device_finished_at
            OR (
                expected.effective_from <= proof.device_finished_at
                AND NOT (expected.machine_id = ANY(devices.machine_ids))
            )
        )
  );

COMMENT ON VIEW model_ready.forecast_reference_days IS
    'Current Taipei reference admission. Join on tenant, store and business_date; require reference_ready_at < scoring cutoff < reference_effective_until.';

CREATE OR REPLACE VIEW model_ready.forecast_training_view AS
WITH mature_daily AS (
    SELECT tenant_id, store_id, business_date AS date, daily_net_revenue, source_snapshot_ids,
           lineage_complete, source_run_complete, source_scope_settled, label_maturity_time,
           data_quality_score, digest_evidence_complete, digest_mismatched_snapshot_ids
    FROM model_ready.forecast_store_days
    WHERE calendar_timezone = 'UTC'
),
causal_window AS (
    -- Rows are unique per tenant/store/date, so each frame below is a calendar
    -- range of prior days, not a row count: a missing day stays missing.
    SELECT
        daily.*,
        max(daily_net_revenue) OVER (
            store_history RANGE BETWEEN '1 day' PRECEDING AND '1 day' PRECEDING
        ) AS revenue_lag_1,
        max(daily_net_revenue) OVER (
            store_history RANGE BETWEEN '7 days' PRECEDING AND '7 days' PRECEDING
        ) AS revenue_lag_7,
        avg(daily_net_revenue) OVER (
            store_history RANGE BETWEEN '7 days' PRECEDING AND '1 day' PRECEDING
        ) AS rolling_mean_7,
        avg(daily_net_revenue) OVER prior_28_days AS rolling_mean_28,
        (count(*) OVER prior_28_days)::integer AS prior_day_count_28,
        (count(*) FILTER (WHERE lineage_complete AND source_run_complete)
            OVER prior_28_days)::integer AS prior_complete_day_count_28,
        max(label_maturity_time) OVER prior_28_days AS prior_feature_maturity_time,
        -- Same comma-safe UUID encoding as forecast_store_days: a window
        -- aggregate cannot be DISTINCT, so the IDs are deduplicated below.
        string_agg(array_to_string(source_snapshot_ids, ','), ',') OVER label_and_prior_28_days
            AS encoded_window_snapshot_ids,
        string_agg(array_to_string(digest_mismatched_snapshot_ids, ','), ',')
            OVER label_and_prior_28_days AS encoded_window_mismatched_ids,
        bool_and(digest_evidence_complete) OVER label_and_prior_28_days
            AS window_digest_evidence_complete
    FROM mature_daily AS daily
    WINDOW
        store_history AS (PARTITION BY tenant_id, store_id ORDER BY date),
        prior_28_days AS (
            store_history RANGE BETWEEN '28 days' PRECEDING AND '1 day' PRECEDING
        ),
        label_and_prior_28_days AS (
            store_history RANGE BETWEEN '28 days' PRECEDING AND CURRENT ROW
        )
),
point_in_time AS (
    SELECT
        causal_window.*,
        lineage_window.source_snapshot_ids AS lineage_window_snapshot_ids,
        cardinality(lineage_window.source_snapshot_ids) AS window_snapshot_count,
        -- Normally there is no mismatch, and then nothing is unpacked.
        CASE WHEN encoded_window_mismatched_ids IS NULL THEN 0 ELSE (
            SELECT count(DISTINCT snapshot_id)
            FROM unnest(string_to_array(encoded_window_mismatched_ids, ',')) AS mismatched(snapshot_id)
        ) END AS window_mismatched_snapshot_count
    FROM causal_window
    LEFT JOIN LATERAL (
        SELECT array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
            AS source_snapshot_ids
        FROM unnest(string_to_array(causal_window.encoded_window_snapshot_ids, ','))
            AS lineage(snapshot_id)
    ) AS lineage_window ON TRUE
)
SELECT
    'forecast_training_view'::text AS view_name,
    'forecast-training-view-v4'::text AS view_version,
    concat(tenant_id::text, ':', store_id::text, ':', date::text) AS entity_id,
    tenant_id,
    store_id,
    date,
    greatest(label_maturity_time, prior_feature_maturity_time)
        AS feature_snapshot_time,
    greatest(label_maturity_time, prior_feature_maturity_time)
        + interval '1 microsecond' AS prediction_origin_time,
    label_maturity_time,
    daily_net_revenue,
    revenue_lag_1,
    revenue_lag_7,
    rolling_mean_7,
    rolling_mean_28,
    lineage_window_snapshot_ids AS source_snapshot_ids,
    data_quality_score,
    -- Reconciliation coverage of the label day and prior 28 days, not predictive
    -- confidence: distinct source snapshots whose recorded digests agree, over
    -- all of them. One snapshot without evidence leaves the row unmeasured.
    CASE WHEN window_digest_evidence_complete AND window_snapshot_count > 0
        THEN (window_snapshot_count - window_mismatched_snapshot_count)::double precision
            / window_snapshot_count
    END AS confidence,
    (
        lineage_complete
        AND source_run_complete
        AND cardinality(lineage_window_snapshot_ids) > 0
        AND prior_day_count_28 = 28
        AND prior_complete_day_count_28 = 28
        AND source_scope_settled
        AND window_mismatched_snapshot_count = 0
        AND revenue_lag_1 IS NOT NULL
        AND revenue_lag_7 IS NOT NULL
        AND rolling_mean_7 IS NOT NULL
        AND rolling_mean_28 IS NOT NULL
        AND label_maturity_time <= CURRENT_TIMESTAMP
        AND prior_feature_maturity_time IS NOT NULL
        AND prior_feature_maturity_time <= CURRENT_TIMESTAMP
    ) AS is_training_eligible,
    FALSE AS is_scoring_eligible,
    CASE
        WHEN NOT lineage_complete THEN 'SOURCE_LINEAGE_INCOMPLETE'
        WHEN NOT source_run_complete THEN 'SOURCE_RUN_NOT_COMPLETE'
        WHEN cardinality(lineage_window_snapshot_ids) = 0 THEN 'SOURCE_LINEAGE_MISSING'
        WHEN prior_complete_day_count_28 <> prior_day_count_28
            THEN 'PRIOR_SOURCE_NOT_COMPLETE'
        WHEN window_mismatched_snapshot_count > 0 THEN 'SOURCE_DIGEST_MISMATCH'
        WHEN prior_day_count_28 <> 28 THEN 'INSUFFICIENT_28_DAY_HISTORY'
        WHEN revenue_lag_1 IS NULL OR revenue_lag_7 IS NULL
            THEN 'DAILY_HISTORY_GAP'
        WHEN label_maturity_time > CURRENT_TIMESTAMP THEN 'LABEL_NOT_MATURE'
        WHEN prior_feature_maturity_time IS NULL
          OR prior_feature_maturity_time > CURRENT_TIMESTAMP
            THEN 'PRIOR_FEATURE_NOT_MATURE'
        -- Keep known target/prior defects precise before reporting unknown
        -- source scope; do not relabel a known bad prior input as target failure.
        WHEN NOT source_scope_settled THEN 'SOURCE_RUN_NOT_COMPLETE'
        ELSE NULL
    END AS exclusion_reason,
    prior_feature_maturity_time
FROM point_in_time;

COMMENT ON VIEW model_ready.forecast_training_view IS
    'v4: tenant/store daily revenue labels from core.transactions; all features use only prior dates. confidence is source reconciliation coverage, not predictive confidence.';

CREATE OR REPLACE VIEW model_ready.candidate_site_view AS
WITH authoritative_order_days AS (
    SELECT day.partition_date, day.run_ids
    FROM model_ready.geographic_order_utc_days AS day
),
materialized_order_days AS MATERIALIZED (
    SELECT partition_date, run_ids
    FROM authoritative_order_days
),
store_anchor AS MATERIALIZED (
    SELECT
        store.tenant_id,
        store.store_id,
        store.store_format_code AS target_format_code,
        store.opened_on,
        CASE
            WHEN store.opened_on IS NOT NULL
                THEN store.opened_on::timestamp AT TIME ZONE 'UTC'
            ELSE NULL
        END AS feature_cutoff_time,
        geography.latitude::double precision AS latitude,
        geography.longitude::double precision AS longitude,
        geography.geocode_confidence::double precision AS geocode_confidence,
        geography.h3_res_9 AS h3_index,
        identity_source.source_snapshot_ids AS identity_snapshot_ids,
        identity_source.store_only_snapshot_ids,
        identity_source.identity_relation_count,
        identity_source.lineage_complete AS identity_lineage_complete,
        -- The store identity exists at the source from its as-of place
        -- geography valid_from (the source place createdAt).
        geography.valid_from AS identity_available_at
    FROM core.stores AS store
    LEFT JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.latitude,
            place.longitude,
            place.geocode_confidence,
            place.h3_res_9,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store.tenant_id
          AND place.store_id = store.store_id
          AND store.opened_on IS NOT NULL
          AND place.valid_from <=
                store.opened_on::timestamp AT TIME ZONE 'UTC'
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    LEFT JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    LEFT JOIN LATERAL (
        SELECT
            array_agg(
                DISTINCT lineage.source_snapshot_id::text
                ORDER BY lineage.source_snapshot_id::text
            ) AS store_only_snapshot_ids,
            array_append(
                array_agg(
                    DISTINCT lineage.source_snapshot_id::text
                    ORDER BY lineage.source_snapshot_id::text
                ),
                geography.source_snapshot_id::text
            ) AS source_snapshot_ids,
            count(DISTINCT lineage.canonical_table) + 1
                AS identity_relation_count,
            (
                count(DISTINCT lineage.canonical_table) = 1
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.finished_at IS NOT NULL
                )
                AND geography_run.status = 'SUCCEEDED'
                AND geography_run.finished_at IS NOT NULL
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND (
                (
                    lineage.canonical_table = 'core.stores'
                    AND lineage.canonical_id = store.store_id
                )
          )
    ) AS identity_source ON TRUE
),
-- The only definition of both event windows. PostgreSQL resolves timestamptz
-- +/- days in the session time zone, so across a DST change these instants are
-- not UTC midnights; amounts, counts and snapshots must all use these columns.
store_window AS MATERIALIZED (
    SELECT
        anchor.tenant_id,
        anchor.store_id,
        anchor.h3_index,
        anchor.feature_cutoff_time,
        -- Shift the 90-day prior window to [cutoff - 91d, cutoff - 1d) so day
        -- cutoff - 2 closes at cutoff - 1d and its bounded EOF run can finish
        -- strictly before feature_cutoff_time (avoiding physical deadlock with
        -- closed_order_segments.started_at >= window_end on day cutoff - 1).
        anchor.feature_cutoff_time - interval '91 days' AS prior_window_start,
        anchor.feature_cutoff_time - interval '1 day' AS prior_window_end,
        -- The label window is [feature_cutoff_time, label_window_end).
        anchor.feature_cutoff_time + interval '90 days' AS label_window_end
    FROM store_anchor AS anchor
    WHERE anchor.feature_cutoff_time IS NOT NULL
),
tenant_window_bounds AS (
    SELECT
        tenant_id,
        min(prior_window_start) AS min_event_time,
        max(label_window_end) AS max_event_time
    FROM store_window
    GROUP BY tenant_id
),
transaction_source AS MATERIALIZED (
    SELECT
        store.tenant_id,
        txn.transaction_id,
        txn.store_id,
        txn.event_time,
        (txn.event_time AT TIME ZONE 'UTC')::date AS event_date,
        txn.observation_time,
        txn.ingested_at,
        txn.net_amount,
        geography.h3_res_9 AS h3_index,
        geography.source_snapshot_id::text AS geo_snapshot_id,
        source.txn_snapshot_ids,
        source.lineage_complete,
        -- Point-in-time availability is source time (when the order happened
        -- and was observed at the source, under the as-of store geography),
        -- never platform ingestion/projection time, so backfilled history is
        -- admitted exactly like history loaded as it happened.
        greatest(
            txn.event_time,
            txn.observation_time,
            geography.valid_from
        ) AS source_available_at
    FROM core.transactions AS txn
    INNER JOIN core.stores AS store
        ON store.store_id = txn.store_id
    INNER JOIN tenant_window_bounds AS bounds
        ON bounds.tenant_id = store.tenant_id
       AND txn.event_time >= bounds.min_event_time
       AND txn.event_time < bounds.max_event_time
    INNER JOIN data_plane.transaction_authority AS authority
        ON authority.transaction_id = txn.transaction_id
       AND authority.source_kind = 'orders'
    INNER JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.h3_res_9,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store.tenant_id
          AND place.store_id = store.store_id
          AND place.valid_from <= txn.event_time
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    INNER JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    LEFT JOIN LATERAL (
        SELECT
            array_agg(
                DISTINCT lineage.source_snapshot_id::text
                ORDER BY lineage.source_snapshot_id::text
            ) FILTER (
                WHERE lineage.canonical_table = 'core.transactions'
            ) AS txn_snapshot_ids,
            (
                count(DISTINCT lineage.canonical_table) = 2
                AND bool_and(
                    (
                        (ingestion.status = 'SUCCEEDED'
                         AND ingestion.finished_at IS NOT NULL)
                        -- Orders projected by a run that never succeeded count
                        -- only once the shared settlement relation admits it.
                        OR (ingestion.source_kind = 'orders'
                            AND ingestion.status <> 'SUCCEEDED'
                            AND ingestion.run_id IN (
                                SELECT run_id FROM model_ready.order_run_settlements
                            ))
                    )
                    AND (
                        lineage.canonical_table <> 'core.transactions'
                        OR (
                            lineage.projected_at >= txn.observation_time
                            AND txn.observation_time >= txn.event_time
                            AND txn.ingested_at >= txn.observation_time
                        )
                    )
                )
                AND geography_run.status = 'SUCCEEDED'
                AND geography_run.finished_at IS NOT NULL
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND (
                (
                    lineage.canonical_table = 'core.transactions'
                    AND lineage.canonical_id = txn.transaction_id
                )
                OR
                (
                    lineage.canonical_table = 'core.stores'
                    AND lineage.canonical_id = store.store_id
                )
          )
    ) AS source ON TRUE
    WHERE txn.transaction_status = 'succeeded'
      AND txn.currency = 'TWD'
),
prior_agg AS (
    SELECT
        anchor.tenant_id,
        anchor.store_id,
        coalesce(sum(source_txn.net_amount), 0)::double precision
            AS prior_90d_cell_net_revenue,
        count(*)::bigint AS prior_90d_cell_transaction_count,
        count(DISTINCT source_txn.store_id)::integer
            AS prior_90d_cell_store_count,
        (
            count(*) > 0
            AND bool_and(
                source_txn.lineage_complete
                AND source_txn.source_available_at <= anchor.feature_cutoff_time
            )
        ) AS lineage_complete,
        max(source_txn.source_available_at) AS source_available_at
    FROM store_window AS anchor
    INNER JOIN transaction_source AS source_txn
        ON source_txn.tenant_id = anchor.tenant_id
       AND source_txn.h3_index = anchor.h3_index
       AND source_txn.store_id <> anchor.store_id
       AND source_txn.event_time >= anchor.prior_window_start
       AND source_txn.event_time < anchor.prior_window_end
    GROUP BY anchor.tenant_id, anchor.store_id
),
label_agg AS (
    SELECT
        anchor.tenant_id,
        anchor.store_id,
        coalesce(sum(source_txn.net_amount), 0)::double precision
            AS realized_90d_net_revenue,
        count(*)::bigint AS label_transaction_count,
        (
            count(*) = 0
            OR bool_and(source_txn.lineage_complete)
        ) AS lineage_complete,
        max(source_txn.source_available_at) AS source_available_at
    FROM store_window AS anchor
    INNER JOIN transaction_source AS source_txn
        ON source_txn.tenant_id = anchor.tenant_id
       AND source_txn.store_id = anchor.store_id
       AND source_txn.event_time >= anchor.feature_cutoff_time
       AND source_txn.event_time < anchor.label_window_end
    GROUP BY anchor.tenant_id, anchor.store_id
),
-- Deduplicate repeated snapshots before any window join. event_date only sizes
-- the group; membership is decided by exact instants. A group spans at most one
-- day and each window about 90, so a window can cut a group on one side only:
-- last_event_time >= start AND first_event_time < end holds exactly when the
-- group has an event inside [start, end).
transaction_day_snapshots AS MATERIALIZED (
    SELECT
        source_txn.tenant_id,
        source_txn.store_id,
        source_txn.h3_index,
        snapshot_id,
        min(source_txn.event_time) AS first_event_time,
        max(source_txn.event_time) AS last_event_time
    FROM transaction_source AS source_txn
    CROSS JOIN LATERAL unnest(
        array_append(
            coalesce(source_txn.txn_snapshot_ids, ARRAY[]::text[]),
            source_txn.geo_snapshot_id
        )
    ) AS snapshot_id
    GROUP BY
        source_txn.tenant_id,
        source_txn.store_id,
        source_txn.h3_index,
        source_txn.event_date,
        snapshot_id
),
prior_window_snapshots AS (
    SELECT DISTINCT
        anchor.tenant_id,
        anchor.store_id,
        snapshot.store_id AS peer_store_id,
        snapshot.snapshot_id
    FROM store_window AS anchor
    INNER JOIN transaction_day_snapshots AS snapshot
        ON snapshot.tenant_id = anchor.tenant_id
       AND snapshot.h3_index = anchor.h3_index
       AND snapshot.store_id <> anchor.store_id
       AND snapshot.last_event_time >= anchor.prior_window_start
       AND snapshot.first_event_time < anchor.prior_window_end
),
prior_snapshots AS (
    SELECT tenant_id, store_id, snapshot_id
    FROM prior_window_snapshots
    UNION
    -- Every transaction carries its geography snapshot, so each peer store with
    -- an event in the window is present above and contributes its own lineage.
    SELECT
        peers.tenant_id,
        peers.store_id,
        snapshot_id
    FROM (
        SELECT DISTINCT tenant_id, store_id, peer_store_id
        FROM prior_window_snapshots
    ) AS peers
    INNER JOIN store_anchor AS peer_anchor
        ON peer_anchor.tenant_id = peers.tenant_id
       AND peer_anchor.store_id = peers.peer_store_id
    CROSS JOIN LATERAL unnest(
        coalesce(peer_anchor.store_only_snapshot_ids, ARRAY[]::text[])
    ) AS snapshot_id
),
label_snapshots AS (
    SELECT DISTINCT
        anchor.tenant_id,
        anchor.store_id,
        snapshot.snapshot_id
    FROM store_window AS anchor
    INNER JOIN transaction_day_snapshots AS snapshot
        ON snapshot.tenant_id = anchor.tenant_id
       AND snapshot.store_id = anchor.store_id
       AND snapshot.last_event_time >= anchor.feature_cutoff_time
       AND snapshot.first_event_time < anchor.label_window_end
),
store_snapshots AS (
    SELECT
        tenant_id,
        store_id,
        array_agg(snapshot_id ORDER BY snapshot_id) AS source_snapshot_ids
    FROM (
        SELECT
            anchor.tenant_id,
            anchor.store_id,
            snapshot_id
        FROM store_anchor AS anchor
        CROSS JOIN LATERAL unnest(
            coalesce(anchor.identity_snapshot_ids, ARRAY[]::text[])
        ) AS snapshot_id
        UNION
        SELECT tenant_id, store_id, snapshot_id FROM prior_snapshots
        UNION
        SELECT tenant_id, store_id, snapshot_id FROM label_snapshots
    ) AS all_snapshots
    GROUP BY tenant_id, store_id
),
opening_day_coverage AS (
    SELECT
        anchor.opened_on,
        count(DISTINCT day.partition_date) FILTER (
            WHERE day.partition_date >= anchor.opened_on - 91
              AND day.partition_date < anchor.opened_on - 1
        )::integer AS prior_covered_days,
        array_agg(DISTINCT run_id ORDER BY run_id) FILTER (
            WHERE day.partition_date >= anchor.opened_on - 91
              AND day.partition_date < anchor.opened_on - 1
        ) AS prior_run_ids,
        -- A UTC order day is available at the source once it closes.
        max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC') FILTER (
            WHERE day.partition_date >= anchor.opened_on - 91
              AND day.partition_date < anchor.opened_on - 1
        ) AS prior_run_available_at,
        count(DISTINCT day.partition_date) FILTER (
            WHERE day.partition_date >= anchor.opened_on
              AND day.partition_date < anchor.opened_on + 90
        )::integer AS label_covered_days,
        array_agg(DISTINCT run_id ORDER BY run_id) FILTER (
            WHERE day.partition_date >= anchor.opened_on
              AND day.partition_date < anchor.opened_on + 90
        ) AS label_run_ids,
        max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC') FILTER (
            WHERE day.partition_date >= anchor.opened_on
              AND day.partition_date < anchor.opened_on + 90
        ) AS label_run_available_at
    FROM (
        SELECT DISTINCT opened_on
        FROM store_anchor
        WHERE opened_on IS NOT NULL
    ) AS anchor
    INNER JOIN materialized_order_days AS day
        ON day.partition_date >= anchor.opened_on - 91
       AND day.partition_date < anchor.opened_on + 90
    LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
    GROUP BY anchor.opened_on
),
evaluated AS (
    SELECT
        anchor.*,
        coalesce(prior.prior_90d_cell_net_revenue, 0)::double precision
            AS prior_90d_cell_net_revenue,
        coalesce(prior.prior_90d_cell_transaction_count, 0)::bigint
            AS prior_90d_cell_transaction_count,
        coalesce(prior.prior_90d_cell_store_count, 0)::integer
            AS prior_90d_cell_store_count,
        CASE
            WHEN prior.store_id IS NULL THEN FALSE
            ELSE prior.lineage_complete
        END AS prior_lineage_complete,
        prior.source_available_at AS prior_available_at,
        coalesce(label.realized_90d_net_revenue, 0)::double precision
            AS realized_90d_net_revenue,
        coalesce(label.label_transaction_count, 0)::bigint
            AS label_transaction_count,
        CASE
            WHEN label.store_id IS NULL THEN TRUE
            ELSE label.lineage_complete
        END AS label_lineage_complete,
        label.source_available_at AS label_available_at,
        coalesce(coverage.prior_covered_days, 0)::integer AS prior_covered_days,
        coverage.prior_run_ids AS prior_run_ids,
        coverage.prior_run_available_at AS prior_run_available_at,
        coalesce(coverage.label_covered_days, 0)::integer AS label_covered_days,
        coverage.label_run_ids AS label_run_ids,
        coverage.label_run_available_at AS label_run_available_at
    FROM store_anchor AS anchor
    LEFT JOIN prior_agg AS prior
        ON prior.tenant_id = anchor.tenant_id
       AND prior.store_id = anchor.store_id
    LEFT JOIN label_agg AS label
        ON label.tenant_id = anchor.tenant_id
       AND label.store_id = anchor.store_id
    LEFT JOIN opening_day_coverage AS coverage
        ON coverage.opened_on = anchor.opened_on
),
materialized AS (
    SELECT
        evaluated.*,
        greatest(
            identity_available_at,
            prior_available_at,
            prior_run_available_at
        ) AS feature_snapshot_time,
        CASE
            WHEN opened_on IS NULL THEN NULL
            ELSE greatest(
                feature_cutoff_time + interval '90 days',
                label_available_at,
                label_run_available_at
            )
        END AS label_maturity_time,
        provenance.source_snapshot_ids
    FROM evaluated
    LEFT JOIN store_snapshots AS provenance
        ON provenance.tenant_id = evaluated.tenant_id
       AND provenance.store_id = evaluated.store_id
)
SELECT
    'candidate_site_view'::text AS view_name,
    'candidate-site-view-v2'::text AS view_version,
    concat(tenant_id::text, ':', store_id::text) AS entity_id,
    tenant_id,
    store_id,
    target_format_code,
    opened_on,
    feature_cutoff_time,
    feature_snapshot_time,
    feature_cutoff_time AS prediction_origin_time,
    label_maturity_time,
    identity_available_at AS feature_identity_available_at,
    prior_available_at AS feature_transaction_available_at,
    prior_run_available_at AS feature_partition_available_at,
    90::integer AS label_horizon_days,
    realized_90d_net_revenue,
    label_transaction_count,
    latitude,
    longitude,
    geocode_confidence,
    h3_index,
    prior_90d_cell_net_revenue,
    prior_90d_cell_transaction_count,
    prior_90d_cell_store_count,
    prior_run_ids AS feature_run_ids,
    label_run_ids,
    source_snapshot_ids,
    CASE
        WHEN identity_lineage_complete
         AND prior_lineage_complete
         AND label_lineage_complete
         AND prior_covered_days = 90
         AND label_covered_days = 90
            THEN 1.0
        ELSE 0.0
    END::double precision AS data_quality_score,
    CASE
        WHEN geocode_confidence IS NOT NULL THEN least(geocode_confidence, 1.0)::double precision
        ELSE NULL
    END AS confidence,
    (
        opened_on IS NOT NULL
        AND target_format_code IS NOT NULL
        AND h3_index IS NOT NULL
        AND latitude IS NOT NULL
        AND longitude IS NOT NULL
        AND identity_relation_count = 2
        AND identity_lineage_complete
        AND identity_available_at <= feature_cutoff_time
        AND prior_covered_days = 90
        AND prior_lineage_complete
        AND prior_available_at <= feature_cutoff_time
        AND prior_run_available_at <= feature_cutoff_time
        AND feature_snapshot_time <= feature_cutoff_time
        AND prior_90d_cell_transaction_count > 0
        AND label_covered_days = 90
        AND label_lineage_complete
        AND label_maturity_time <= CURRENT_TIMESTAMP
        AND cardinality(source_snapshot_ids) > 0
    ) AS is_training_eligible,
    FALSE AS is_scoring_eligible,
    CASE
        WHEN opened_on IS NULL THEN 'OPENED_ON_MISSING'
        WHEN target_format_code IS NULL THEN 'TARGET_FORMAT_MISSING'
        WHEN h3_index IS NULL OR latitude IS NULL OR longitude IS NULL
            THEN 'GEO_IDENTITY_MISSING'
        WHEN identity_relation_count <> 2 OR NOT identity_lineage_complete
            THEN 'IDENTITY_LINEAGE_INCOMPLETE'
        WHEN identity_available_at > feature_cutoff_time
            THEN 'IDENTITY_NOT_POINT_IN_TIME'
        WHEN prior_covered_days <> 90 THEN 'PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT prior_lineage_complete
          OR prior_available_at > feature_cutoff_time
          OR prior_run_available_at > feature_cutoff_time
          OR feature_snapshot_time > feature_cutoff_time
            THEN 'PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME'
        WHEN prior_90d_cell_transaction_count = 0
            THEN 'PRIOR_CELL_HISTORY_MISSING'
        WHEN label_covered_days <> 90 THEN 'LABEL_90D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT label_lineage_complete THEN 'LABEL_LINEAGE_INCOMPLETE'
        WHEN label_maturity_time > CURRENT_TIMESTAMP THEN 'LABEL_NOT_MATURE'
        WHEN cardinality(source_snapshot_ids) = 0 THEN 'SOURCE_LINEAGE_MISSING'
        ELSE NULL
    END AS exclusion_reason
FROM materialized;

COMMENT ON VIEW model_ready.candidate_site_view IS
    'v2: historical opened-store SiteScore rows. Label is realized TWD net revenue in the complete 90-day post-opening horizon, including legitimate zero outcomes; features and immutable geography evidence must be available at the source (event/observation time, place valid_from, closed UTC order day) no later than the opening instant, independent of platform ingestion time.';

CREATE OR REPLACE VIEW model_ready.heatzone_training_view AS
WITH authoritative_order_days AS MATERIALIZED (
    SELECT day.partition_date, day.run_ids
    FROM model_ready.geographic_order_utc_days AS day
),
-- The only definition of the event windows, one row per origin day. PostgreSQL
-- resolves timestamptz +/- days in the session time zone, so across a DST
-- change these instants are not UTC midnights; amounts, counts and snapshots
-- must all use these columns.
origin_window AS MATERIALIZED (
    SELECT
        origin.origin_date,
        origin.feature_cutoff_time,
        -- Shift the 90-day (and nested 28-day) prior windows to end at
        -- cutoff - 1d so every prior day's closed_order_segments EOF can finish
        -- strictly before feature_cutoff_time.
        origin.feature_cutoff_time - interval '91 days' AS prior_90d_start,
        origin.feature_cutoff_time - interval '29 days' AS prior_28d_start,
        origin.feature_cutoff_time - interval '1 day' AS prior_window_end,
        -- The label window is [feature_cutoff_time, label_window_end).
        origin.feature_cutoff_time + interval '28 days' AS label_window_end
    FROM (
        SELECT DISTINCT
            day.partition_date AS origin_date,
            day.partition_date::timestamp AT TIME ZONE 'UTC'
                AS feature_cutoff_time
        FROM authoritative_order_days AS day
    ) AS origin
),
-- Every window bound of every origin, sorted. Segment n is [bound n, bound
-- n+1), so no window can cut a segment: an event is inside [start, end)
-- exactly when segment(start) <= segment(event) < segment(end).
window_bounds AS MATERIALIZED (
    SELECT array_agg(DISTINCT bound.instant ORDER BY bound.instant) AS instants
    FROM origin_window AS origin
    CROSS JOIN LATERAL (
        VALUES
            (origin.prior_90d_start),
            (origin.prior_28d_start),
            (origin.prior_window_end),
            (origin.feature_cutoff_time),
            (origin.label_window_end)
    ) AS bound (instant)
),
origin_segments AS MATERIALIZED (
    SELECT
        origin.origin_date,
        origin.feature_cutoff_time,
        origin.label_window_end,
        width_bucket(origin.prior_90d_start, bounds.instants)
            AS prior_90d_first_segment,
        width_bucket(origin.prior_28d_start, bounds.instants)
            AS prior_28d_first_segment,
        width_bucket(origin.prior_window_end, bounds.instants)
            AS prior_end_segment,
        width_bucket(origin.feature_cutoff_time, bounds.instants)
            AS label_first_segment,
        width_bucket(origin.label_window_end, bounds.instants)
            AS label_end_segment
    FROM origin_window AS origin
    CROSS JOIN window_bounds AS bounds
),
store_source AS MATERIALIZED (
    SELECT
        store.tenant_id,
        store.store_id,
        store.opened_on,
        identity_source.source_snapshot_ids,
        -- Cell averages weigh a store by its identity evidence: each distinct
        -- store snapshot plus its as-of place geography. Counted here so that
        -- the per-origin sorts do not carry the snapshot array.
        cardinality(
            coalesce(identity_source.source_snapshot_ids, ARRAY[]::uuid[])
        ) + 1 AS identity_snapshot_count,
        identity_source.identity_relation_count,
        identity_source.lineage_complete
    FROM core.stores AS store
    LEFT JOIN LATERAL (
        SELECT
            array_agg(
                DISTINCT lineage.source_snapshot_id
                ORDER BY lineage.source_snapshot_id
            ) AS source_snapshot_ids,
            count(DISTINCT lineage.canonical_table) AS identity_relation_count,
            (
                count(DISTINCT lineage.canonical_table) = 1
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.finished_at IS NOT NULL
                )
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND lineage.canonical_table = 'core.stores'
          AND lineage.canonical_id = store.store_id
    ) AS identity_source ON TRUE
),
transaction_source AS MATERIALIZED (
    SELECT
        store.tenant_id,
        txn.transaction_id,
        txn.store_id,
        txn.event_time,
        txn.observation_time,
        txn.ingested_at,
        txn.net_amount,
        geography.h3_res_9 AS h3_index,
        geography.source_snapshot_id AS geo_snapshot_id,
        source.txn_snapshot_ids,
        source.lineage_complete,
        -- Point-in-time availability is source time (when the order happened
        -- and was observed at the source, under the as-of store geography),
        -- never platform ingestion/projection time, so backfilled history is
        -- admitted exactly like history loaded as it happened.
        greatest(
            txn.event_time,
            txn.observation_time,
            geography.valid_from
        ) AS source_available_at
    FROM core.transactions AS txn
    INNER JOIN core.stores AS store
        ON store.store_id = txn.store_id
    INNER JOIN data_plane.transaction_authority AS authority
        ON authority.transaction_id = txn.transaction_id
       AND authority.source_kind = 'orders'
    INNER JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.h3_res_9,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store.tenant_id
          AND place.store_id = store.store_id
          AND place.valid_from <= txn.event_time
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    INNER JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    LEFT JOIN LATERAL (
        SELECT
            array_agg(
                DISTINCT lineage.source_snapshot_id
                ORDER BY lineage.source_snapshot_id
            ) FILTER (
                WHERE lineage.canonical_table = 'core.transactions'
            ) AS txn_snapshot_ids,
            (
                count(DISTINCT lineage.canonical_table) = 2
                AND bool_and(
                    (
                        (ingestion.status = 'SUCCEEDED'
                         AND ingestion.finished_at IS NOT NULL)
                        -- Orders projected by a run that never succeeded count
                        -- only once the shared settlement relation admits it.
                        OR (ingestion.source_kind = 'orders'
                            AND ingestion.status <> 'SUCCEEDED'
                            AND ingestion.run_id IN (
                                SELECT run_id FROM model_ready.order_run_settlements
                            ))
                    )
                    AND (
                        lineage.canonical_table <> 'core.transactions'
                        OR (
                            lineage.projected_at >= txn.observation_time
                            AND txn.observation_time >= txn.event_time
                            AND txn.ingested_at >= txn.observation_time
                        )
                    )
                )
                AND geography_run.status = 'SUCCEEDED'
                AND geography_run.finished_at IS NOT NULL
            ) AS lineage_complete
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND (
                (
                    lineage.canonical_table = 'core.transactions'
                    AND lineage.canonical_id = txn.transaction_id
                )
                OR
                (
                    lineage.canonical_table = 'core.stores'
                    AND lineage.canonical_id = store.store_id
                )
          )
    ) AS source ON TRUE
    WHERE txn.transaction_status = 'succeeded'
      AND txn.currency = 'TWD'
      AND geography.h3_res_9 IS NOT NULL
),
transaction_segment AS MATERIALIZED (
    SELECT
        source_txn.tenant_id,
        source_txn.h3_index,
        width_bucket(source_txn.event_time, bounds.instants) AS event_segment,
        (source_txn.event_time AT TIME ZONE 'UTC')::date AS event_date,
        source_txn.store_id,
        source_txn.net_amount,
        source_txn.lineage_complete,
        source_txn.source_available_at,
        source_txn.txn_snapshot_ids,
        source_txn.geo_snapshot_id
    FROM transaction_source AS source_txn
    CROSS JOIN window_bounds AS bounds
),
-- Each transaction is counted once here, before any origin joins it.
cell_segment_sales AS MATERIALIZED (
    SELECT
        source_txn.tenant_id,
        source_txn.h3_index,
        source_txn.event_segment,
        source_txn.event_date,
        sum(source_txn.net_amount) AS net_revenue,
        count(*) AS transaction_count,
        bool_and(source_txn.lineage_complete) AS lineage_complete,
        max(source_txn.source_available_at) AS source_available_at
    FROM transaction_segment AS source_txn
    GROUP BY
        source_txn.tenant_id,
        source_txn.h3_index,
        source_txn.event_segment,
        source_txn.event_date
),
-- cell_origin_id numbers each tenant, cell and origin day once, so the large
-- per-origin sets below sort and join on one integer, not on collated H3 text.
opened_store_day AS MATERIALIZED (
    SELECT
        dense_rank() OVER (
            ORDER BY store_source.tenant_id, geography.h3_res_9, origin.origin_date
        ) AS cell_origin_id,
        store_source.tenant_id,
        store_source.store_id,
        geography.h3_res_9 AS h3_index,
        origin.origin_date,
        origin.feature_cutoff_time,
        origin.label_window_end,
        origin.prior_90d_first_segment,
        origin.prior_28d_first_segment,
        origin.prior_end_segment,
        origin.label_first_segment,
        origin.label_end_segment,
        geography.source_snapshot_id AS geo_snapshot_id,
        geography.city,
        geography.district,
        geography.latitude,
        geography.longitude,
        geography.geocode_confidence,
        geography.valid_from,
        store_source.identity_snapshot_count,
        (
            store_source.identity_relation_count = 1
            AND store_source.lineage_complete
            AND geography_run.status = 'SUCCEEDED'
            AND geography_run.finished_at IS NOT NULL
            AND geography.valid_from < origin.feature_cutoff_time
        ) AS identity_lineage_complete
    FROM origin_segments AS origin
    INNER JOIN store_source
        ON store_source.opened_on < origin.origin_date
    INNER JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.h3_res_9,
            place.city,
            place.district,
            place.latitude,
            place.longitude,
            place.geocode_confidence,
            place.valid_from
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store_source.tenant_id
          AND place.store_id = store_source.store_id
          AND place.valid_from <= origin.feature_cutoff_time
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    INNER JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    WHERE geography.h3_res_9 IS NOT NULL
),
cell_origin AS MATERIALIZED (
    SELECT
        opened.cell_origin_id,
        opened.tenant_id,
        opened.h3_index,
        opened.origin_date,
        opened.feature_cutoff_time,
        opened.label_window_end,
        opened.prior_90d_first_segment,
        opened.prior_28d_first_segment,
        opened.prior_end_segment,
        opened.label_first_segment,
        opened.label_end_segment,
        min(opened.city) AS admin_city,
        min(opened.district) AS admin_district,
        (
            sum(opened.latitude * opened.identity_snapshot_count)
            / sum(opened.identity_snapshot_count)
                FILTER (WHERE opened.latitude IS NOT NULL)
        )::double precision AS cell_latitude,
        (
            sum(opened.longitude * opened.identity_snapshot_count)
            / sum(opened.identity_snapshot_count)
                FILTER (WHERE opened.longitude IS NOT NULL)
        )::double precision AS cell_longitude,
        (
            sum(opened.geocode_confidence * opened.identity_snapshot_count)
            / sum(opened.identity_snapshot_count)
                FILTER (WHERE opened.geocode_confidence IS NOT NULL)
        )::double precision AS average_geocode_confidence,
        count(DISTINCT opened.store_id)::integer AS prior_opened_store_count,
        bool_and(opened.identity_lineage_complete) AS identity_lineage_complete,
        -- Each opened store's identity exists at the source from its as-of
        -- place geography valid_from (the source place createdAt).
        max(opened.valid_from) AS identity_available_at
    FROM opened_store_day AS opened
    GROUP BY
        opened.cell_origin_id,
        opened.tenant_id,
        opened.h3_index,
        opened.origin_date,
        opened.feature_cutoff_time,
        opened.label_window_end,
        opened.prior_90d_first_segment,
        opened.prior_28d_first_segment,
        opened.prior_end_segment,
        opened.label_first_segment,
        opened.label_end_segment
),
cell_measures AS (
    SELECT
        origin.cell_origin_id,
        sum(sales.net_revenue) FILTER (
            WHERE sales.event_segment >= origin.prior_28d_first_segment
              AND sales.event_segment < origin.prior_end_segment
        ) AS prior_28d_cell_net_revenue,
        sum(sales.net_revenue) FILTER (
            WHERE sales.event_segment < origin.prior_end_segment
        ) AS prior_90d_cell_net_revenue,
        sum(sales.transaction_count) FILTER (
            WHERE sales.event_segment >= origin.prior_28d_first_segment
              AND sales.event_segment < origin.prior_end_segment
        ) AS prior_28d_transaction_count,
        sum(sales.transaction_count) FILTER (
            WHERE sales.event_segment < origin.prior_end_segment
        ) AS prior_90d_transaction_count,
        count(DISTINCT sales.event_date) FILTER (
            WHERE sales.event_segment < origin.prior_end_segment
        ) AS prior_90d_transaction_days,
        bool_and(sales.lineage_complete) FILTER (
            WHERE sales.event_segment < origin.prior_end_segment
        ) AS prior_lineage_complete,
        max(sales.source_available_at) FILTER (
            WHERE sales.event_segment < origin.prior_end_segment
        ) AS prior_available_at,
        sum(sales.net_revenue) FILTER (
            WHERE sales.event_segment >= origin.label_first_segment
        ) AS realized_28d_cell_net_revenue,
        sum(sales.transaction_count) FILTER (
            WHERE sales.event_segment >= origin.label_first_segment
        ) AS label_transaction_count,
        bool_and(sales.lineage_complete) FILTER (
            WHERE sales.event_segment >= origin.label_first_segment
        ) AS label_lineage_complete,
        max(sales.source_available_at) FILTER (
            WHERE sales.event_segment >= origin.label_first_segment
        ) AS label_available_at
    FROM cell_origin AS origin
    INNER JOIN cell_segment_sales AS sales
        ON sales.tenant_id = origin.tenant_id
       AND sales.h3_index = origin.h3_index
       AND sales.event_segment >= origin.prior_90d_first_segment
       AND sales.event_segment < origin.label_end_segment
    GROUP BY origin.cell_origin_id
),
-- Repeated snapshots collapse to one row per cell and segment before any
-- origin joins them. Store and geography snapshots are kept apart, by store,
-- because every transaction of a store would otherwise repeat all of them.
cell_segment_snapshots AS MATERIALIZED (
    SELECT DISTINCT
        source_txn.tenant_id,
        source_txn.h3_index,
        source_txn.event_segment,
        snapshot_id
    FROM transaction_segment AS source_txn
    CROSS JOIN LATERAL unnest(source_txn.txn_snapshot_ids) AS snapshot_id
),
cell_segment_stores AS MATERIALIZED (
    SELECT DISTINCT
        source_txn.tenant_id,
        source_txn.h3_index,
        source_txn.event_segment,
        source_txn.store_id,
        source_txn.geo_snapshot_id
    FROM transaction_segment AS source_txn
),
cell_origin_stores AS MATERIALIZED (
    SELECT cell_origin_id, store_id, geo_snapshot_id
    FROM opened_store_day
    UNION
    SELECT origin.cell_origin_id, sold.store_id, sold.geo_snapshot_id
    FROM cell_origin AS origin
    INNER JOIN cell_segment_stores AS sold
        ON sold.tenant_id = origin.tenant_id
       AND sold.h3_index = origin.h3_index
       AND sold.event_segment >= origin.prior_90d_first_segment
       AND sold.event_segment < origin.label_end_segment
       AND (
            sold.event_segment < origin.prior_end_segment
            OR sold.event_segment >= origin.label_first_segment
       )
),
cell_snapshots AS (
    SELECT
        cell_origin_id,
        -- Sorted and kept as uuid, which is far cheaper and smaller than text
        -- and, for canonical lower-case ids, the same order.
        array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
            AS source_snapshot_ids
    FROM (
        SELECT cell_origin_id, geo_snapshot_id AS snapshot_id
        FROM cell_origin_stores
        UNION ALL
        SELECT origin.cell_origin_id, snapshot_id
        FROM cell_origin_stores AS origin
        INNER JOIN store_source
            ON store_source.store_id = origin.store_id
        CROSS JOIN LATERAL unnest(store_source.source_snapshot_ids) AS snapshot_id
        UNION ALL
        SELECT origin.cell_origin_id, snapshot.snapshot_id
        FROM cell_origin AS origin
        INNER JOIN cell_segment_snapshots AS snapshot
            ON snapshot.tenant_id = origin.tenant_id
           AND snapshot.h3_index = origin.h3_index
           AND snapshot.event_segment >= origin.prior_90d_first_segment
           AND snapshot.event_segment < origin.label_end_segment
           AND (
                snapshot.event_segment < origin.prior_end_segment
                OR snapshot.event_segment >= origin.label_first_segment
           )
    ) AS snapshots
    GROUP BY cell_origin_id
),
-- Order days are shared by every tenant and cell, so each origin day is
-- covered once. The join always finds the origin day itself.
origin_day_coverage AS (
    SELECT
        origin.origin_date,
        count(DISTINCT day.partition_date) FILTER (
            WHERE day.partition_date < origin.origin_date - 1
        )::integer AS prior_covered_days,
        array_agg(DISTINCT run_id ORDER BY run_id) FILTER (
            WHERE day.partition_date < origin.origin_date - 1
        ) AS prior_run_ids,
        -- A UTC order day is available at the source once it closes.
        max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC') FILTER (
            WHERE day.partition_date < origin.origin_date - 1
        ) AS prior_run_available_at,
        count(DISTINCT day.partition_date) FILTER (
            WHERE day.partition_date >= origin.origin_date
        )::integer AS label_covered_days,
        array_agg(DISTINCT run_id ORDER BY run_id) FILTER (
            WHERE day.partition_date >= origin.origin_date
        ) AS label_run_ids,
        max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC') FILTER (
            WHERE day.partition_date >= origin.origin_date
        ) AS label_run_available_at
    FROM origin_window AS origin
    INNER JOIN authoritative_order_days AS day
        ON day.partition_date >= origin.origin_date - 91
       AND day.partition_date < origin.origin_date + 28
    LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
    GROUP BY origin.origin_date
),
-- Both joined sets are keyed by rows of cell_origin, so these FULL JOINs add no
-- row; they are FULL, behind a materialized CTE, because PostgreSQL can only run
-- them as hash or merge joins. The order-day proof is estimated at a row or two,
-- and with LEFT JOIN the planner rescans one set for every row of the other.
cell_facts AS MATERIALIZED (
    SELECT
        origin.*,
        measures.prior_28d_cell_net_revenue,
        measures.prior_90d_cell_net_revenue,
        measures.prior_28d_transaction_count,
        measures.prior_90d_transaction_count,
        measures.prior_90d_transaction_days,
        measures.prior_lineage_complete,
        measures.prior_available_at,
        measures.realized_28d_cell_net_revenue,
        measures.label_transaction_count,
        measures.label_lineage_complete,
        measures.label_available_at,
        provenance.source_snapshot_ids
    FROM cell_origin AS origin
    FULL JOIN cell_measures AS measures
        ON measures.cell_origin_id = origin.cell_origin_id
    FULL JOIN cell_snapshots AS provenance
        ON provenance.cell_origin_id = origin.cell_origin_id
),
evaluated AS (
    SELECT
        facts.tenant_id,
        facts.h3_index,
        facts.origin_date,
        facts.feature_cutoff_time,
        facts.label_window_end,
        facts.admin_city,
        facts.admin_district,
        facts.cell_latitude,
        facts.cell_longitude,
        facts.average_geocode_confidence,
        facts.prior_opened_store_count,
        facts.identity_lineage_complete,
        facts.identity_available_at,
        coalesce(facts.prior_28d_cell_net_revenue, 0)::double precision
            AS prior_28d_cell_net_revenue,
        coalesce(facts.prior_90d_cell_net_revenue, 0)::double precision
            AS prior_90d_cell_net_revenue,
        coalesce(facts.prior_28d_transaction_count, 0)::bigint
            AS prior_28d_transaction_count,
        coalesce(facts.prior_90d_transaction_count, 0)::bigint
            AS prior_90d_transaction_count,
        coalesce(facts.prior_90d_transaction_days, 0)::integer
            AS prior_90d_transaction_days,
        -- A window without transactions proves no prior history, while a label
        -- window without transactions is a legitimate zero outcome.
        (
            coalesce(facts.prior_90d_transaction_count, 0) > 0
            AND facts.prior_lineage_complete
            AND facts.prior_available_at < facts.feature_cutoff_time
        ) AS prior_lineage_complete,
        facts.prior_available_at,
        coalesce(facts.realized_28d_cell_net_revenue, 0)::double precision
            AS realized_28d_cell_net_revenue,
        coalesce(facts.label_transaction_count, 0)::bigint
            AS label_transaction_count,
        (
            coalesce(facts.label_transaction_count, 0) = 0
            OR facts.label_lineage_complete
        ) AS label_lineage_complete,
        facts.label_available_at,
        coverage.prior_covered_days,
        coverage.prior_run_ids,
        coverage.prior_run_available_at,
        coverage.label_covered_days,
        coverage.label_run_ids,
        coverage.label_run_available_at,
        facts.source_snapshot_ids
    FROM cell_facts AS facts
    INNER JOIN origin_day_coverage AS coverage
        ON coverage.origin_date = facts.origin_date
),
materialized AS (
    SELECT
        evaluated.*,
        greatest(
            identity_available_at,
            prior_available_at,
            prior_run_available_at
        ) AS feature_snapshot_time,
        greatest(
            label_window_end,
            label_available_at,
            label_run_available_at
        ) AS label_maturity_time
    FROM evaluated
)
SELECT
    'heatzone_training_view'::text AS view_name,
    'heatzone-training-view-v2'::text AS view_version,
    concat(tenant_id::text, ':', h3_index, ':', origin_date::text) AS entity_id,
    tenant_id,
    h3_index,
    9::integer AS h3_resolution,
    origin_date,
    feature_cutoff_time,
    feature_snapshot_time,
    feature_cutoff_time AS prediction_origin_time,
    label_maturity_time,
    identity_available_at AS feature_identity_available_at,
    prior_available_at AS feature_transaction_available_at,
    prior_run_available_at AS feature_partition_available_at,
    28::integer AS label_horizon_days,
    realized_28d_cell_net_revenue,
    label_transaction_count,
    cell_latitude,
    cell_longitude,
    average_geocode_confidence,
    prior_opened_store_count,
    prior_28d_cell_net_revenue,
    prior_90d_cell_net_revenue,
    prior_28d_transaction_count,
    prior_90d_transaction_count,
    prior_90d_transaction_days,
    admin_city,
    admin_district,
    prior_run_ids AS feature_run_ids,
    label_run_ids,
    source_snapshot_ids::text[] AS source_snapshot_ids,
    CASE
        WHEN identity_lineage_complete
         AND prior_lineage_complete
         AND label_lineage_complete
         AND prior_covered_days = 90
         AND label_covered_days = 28
            THEN 1.0
        ELSE 0.0
    END::double precision AS data_quality_score,
    CASE
        WHEN average_geocode_confidence IS NOT NULL THEN least(average_geocode_confidence, 1.0)::double precision
        ELSE NULL
    END AS confidence,
    (
        h3_index IS NOT NULL
        AND cell_latitude IS NOT NULL
        AND cell_longitude IS NOT NULL
        AND identity_lineage_complete
        AND identity_available_at < feature_cutoff_time
        AND prior_covered_days = 90
        AND prior_lineage_complete
        AND prior_available_at < feature_cutoff_time
        AND prior_run_available_at < feature_cutoff_time
        AND feature_snapshot_time < feature_cutoff_time
        AND prior_90d_transaction_count > 0
        AND label_covered_days = 28
        AND label_lineage_complete
        AND label_maturity_time <= CURRENT_TIMESTAMP
        AND cardinality(source_snapshot_ids) > 0
    ) AS is_training_eligible,
    FALSE AS is_scoring_eligible,
    CASE
        WHEN h3_index IS NULL OR cell_latitude IS NULL OR cell_longitude IS NULL
            THEN 'GEO_IDENTITY_MISSING'
        WHEN NOT identity_lineage_complete
          OR identity_available_at >= feature_cutoff_time
            THEN 'IDENTITY_LINEAGE_NOT_POINT_IN_TIME'
        WHEN prior_covered_days <> 90 THEN 'PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT prior_lineage_complete
          OR prior_available_at >= feature_cutoff_time
          OR prior_run_available_at >= feature_cutoff_time
          OR feature_snapshot_time >= feature_cutoff_time
            THEN 'PRIOR_FEATURE_LINEAGE_NOT_POINT_IN_TIME'
        WHEN prior_90d_transaction_count = 0 THEN 'PRIOR_CELL_HISTORY_MISSING'
        WHEN label_covered_days <> 28 THEN 'LABEL_28D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT label_lineage_complete THEN 'LABEL_LINEAGE_INCOMPLETE'
        WHEN label_maturity_time > CURRENT_TIMESTAMP THEN 'LABEL_NOT_MATURE'
        WHEN cardinality(source_snapshot_ids) = 0 THEN 'SOURCE_LINEAGE_MISSING'
        ELSE NULL
    END AS exclusion_reason
FROM materialized;

COMMENT ON VIEW model_ready.heatzone_training_view IS
    'v2: tenant/H3/date HeatZone rows. Label is realized TWD cell net revenue, including legitimate zero outcomes, in the next 28 complete authoritative-order days; every feature and H3 assignment uses immutable evidence available at the source (event/observation time, place valid_from, closed UTC order day) strictly before origin, independent of platform ingestion time.';
DO $official_outcome_view$
BEGIN
    IF to_regclass('external_data.real_estate_transactions') IS NOT NULL
       AND to_regclass('external_data.real_estate_ingestion_runs') IS NOT NULL
    THEN
        EXECUTE $listing_property_view$
CREATE OR REPLACE VIEW model_ready.listing_property_valuation_view AS
WITH ranked_official_sales AS (
    SELECT
        outcome.*,
        ingestion.dataset_id,
        ingestion.license_id,
        ingestion.parser_version,
        ingestion.schema_sha256,
        ingestion.source_snapshot_id,
        ingestion.fetched_at,
        ingestion.status AS ingestion_status,
        row_number() OVER (
            PARTITION BY
                outcome.source_id,
                outcome.authority_partition,
                outcome.source_record_id,
                outcome.source_variant_id
            ORDER BY
                ingestion.fetched_at DESC,
                outcome.transaction_id
        ) AS authority_rank
    FROM external_data.real_estate_transactions AS outcome
    INNER JOIN external_data.real_estate_ingestion_runs AS ingestion
        ON ingestion.run_id = outcome.last_seen_run_id
    WHERE ingestion.status = 'SUCCEEDED'
      AND ingestion.license_id = 'government-open-data-license-v1'
      AND (
          (
              outcome.source_id = 'tw_moi_lvr_land_a'
              AND ingestion.dataset_id = '25119'
          )
          OR
          (
              outcome.source_id = 'tw_ntpc_real_estate_sales'
              AND ingestion.dataset_id =
                  'acce802d-58cc-4dff-9e7a-9ecc517f78be'
          )
      )
),
official_sale_features AS (
    SELECT
        ranked.*,
        CASE
            WHEN ranked.completion_year IS NULL
              OR ranked.completion_year
                    > extract(year FROM ranked.transaction_date)::integer
                THEN 0
            ELSE
                extract(year FROM ranked.transaction_date)::integer
                    - ranked.completion_year
        END::double precision AS building_age_years,
        (
            ranked.completion_year IS NOT NULL
            AND ranked.completion_year
                <= extract(year FROM ranked.transaction_date)::integer
        ) AS completion_year_known,
        coalesce(ranked.has_elevator, FALSE) AS elevator_value,
        (ranked.has_elevator IS NOT NULL) AS elevator_known,
        (
            ranked.transaction_date::timestamp
            AT TIME ZONE 'Asia/Taipei'
        ) AS realized_at
    FROM ranked_official_sales AS ranked
    WHERE ranked.authority_rank = 1
)
SELECT
    'listing_property_valuation_view'::text AS view_name,
    'listing-property-valuation-view-v2'::text AS view_version,
    concat(
        'tw-official-sale:',
        source_id,
        ':',
        authority_partition,
        ':',
        source_record_id,
        ':',
        source_variant_id
    ) AS entity_id,
    source_id,
    authority_partition,
    source_variant_id,
    municipality,
    district,
    concat_ws(':', municipality, district, transaction_target)
        AS market_segment,
    transaction_target,
    realized_at AS realized_transaction_at,
    fetched_at AS feature_snapshot_time,
    fetched_at + interval '1 microsecond' AS prediction_origin_time,
    fetched_at AS label_maturity_time,
    total_price_twd::double precision AS realized_transaction_price,
    coalesce(land_area_sqm, 0)::double precision AS land_area_sqm,
    coalesce(building_area_sqm, 0)::double precision AS building_area_sqm,
    coalesce(room_count, 0)::double precision AS room_count,
    coalesce(hall_count, 0)::double precision AS hall_count,
    coalesce(bathroom_count, 0)::double precision AS bathroom_count,
    coalesce(building_type, 'UNKNOWN')::text AS building_type,
    coalesce(main_use, 'UNKNOWN')::text AS main_use,
    coalesce(main_material, 'UNKNOWN')::text AS main_material,
    building_age_years,
    completion_year_known,
    coalesce(parking_area_sqm, 0)::double precision AS parking_area_sqm,
    elevator_value AS has_elevator,
    elevator_known,
    ARRAY[source_snapshot_id]::text[] AS source_snapshot_ids,
    -- Licensed/qualified sale outcomes do not themselves measure these scores.
    NULL::double precision AS data_quality_score,
    NULL::double precision AS confidence,
    (
        ingestion_status = 'SUCCEEDED'
        AND license_id = 'government-open-data-license-v1'
        AND schema_sha256 ~ '^[0-9a-f]{64}$'
        AND source_snapshot_id ~ '^[a-z0-9_]+:sha256:[0-9a-f]{64}$'
        AND transaction_date <= (fetched_at AT TIME ZONE 'Asia/Taipei')::date
        AND total_price_twd > 0
        AND (
            coalesce(land_area_sqm, 0) > 0
            OR coalesce(building_area_sqm, 0) > 0
        )
        AND fetched_at <= CURRENT_TIMESTAMP
    ) AS is_training_eligible,
    FALSE AS is_scoring_eligible,
    CASE
        WHEN ingestion_status <> 'SUCCEEDED' THEN 'SOURCE_RUN_NOT_COMPLETE'
        WHEN license_id <> 'government-open-data-license-v1'
            THEN 'SOURCE_LICENSE_MISMATCH'
        WHEN schema_sha256 !~ '^[0-9a-f]{64}$' THEN 'SOURCE_SCHEMA_UNVERIFIED'
        WHEN source_snapshot_id !~ '^[a-z0-9_]+:sha256:[0-9a-f]{64}$'
            THEN 'SOURCE_LINEAGE_MISSING'
        WHEN transaction_date > (fetched_at AT TIME ZONE 'Asia/Taipei')::date
            THEN 'TRANSACTION_DATE_AFTER_OBSERVATION'
        WHEN total_price_twd <= 0 THEN 'REALIZED_PRICE_NOT_POSITIVE'
        WHEN coalesce(land_area_sqm, 0) <= 0
         AND coalesce(building_area_sqm, 0) <= 0
            THEN 'PROPERTY_AREA_MISSING'
        ELSE NULL
    END AS exclusion_reason
FROM official_sale_features;
$listing_property_view$;

        EXECUTE $listing_property_comment$
COMMENT ON VIEW model_ready.listing_property_valuation_view IS
    'v1: official MOI/NTPC property-sale research outcomes; not the DealRoom AVM runtime contract.'
$listing_property_comment$;
    ELSE
        EXECUTE
            'DROP VIEW IF EXISTS model_ready.listing_property_valuation_view';
    END IF;
END
$official_outcome_view$;

INSERT INTO model_ready.view_contracts (
    relation_name,
    view_name,
    view_version,
    source_relations,
    contract_state,
    training_enabled,
    blocked_reason,
    updated_at
) VALUES
    (
        'model_ready.forecast_training_view',
        'forecast_training_view',
        'forecast-training-view-v4',
        ARRAY[
            'core.transactions',
            'core.stores',
            'data_plane.canonical_lineage',
            'data_plane.ingestion_runs',
            'data_plane.transaction_authority',
            'data_plane.quarantined_records'
        ],
        'ACTIVE',
        TRUE,
        NULL,
        CURRENT_TIMESTAMP
    ),
    (
        'model_ready.valuation_view',
        'valuation_view',
        'valuation-view-v1',
        ARRAY[]::text[],
        'BLOCKED',
        FALSE,
        'MATURE_REALIZED_TRANSACTION_OUTCOME_RELATION_MISSING',
        CURRENT_TIMESTAMP
    ),
    (
        'model_ready.listing_property_valuation_view',
        'listing_property_valuation_view',
        'listing-property-valuation-view-v2',
        CASE
            WHEN to_regclass('external_data.real_estate_transactions') IS NOT NULL
             AND to_regclass('external_data.real_estate_ingestion_runs') IS NOT NULL
            THEN ARRAY[
                'external_data.real_estate_transactions',
                'external_data.real_estate_ingestion_runs'
            ]
            ELSE ARRAY[]::text[]
        END,
        CASE
            WHEN to_regclass('external_data.real_estate_transactions') IS NOT NULL
             AND to_regclass('external_data.real_estate_ingestion_runs') IS NOT NULL
            THEN 'ACTIVE'
            ELSE 'BLOCKED'
        END,
        (
            to_regclass('external_data.real_estate_transactions') IS NOT NULL
            AND to_regclass('external_data.real_estate_ingestion_runs') IS NOT NULL
        ),
        CASE
            WHEN to_regclass('external_data.real_estate_transactions') IS NOT NULL
             AND to_regclass('external_data.real_estate_ingestion_runs') IS NOT NULL
            THEN NULL
            ELSE 'OFFICIAL_REAL_ESTATE_OUTCOME_RELATION_MISSING'
        END,
        CURRENT_TIMESTAMP
    ),
    (
        'model_ready.candidate_site_view',
        'candidate_site_view',
        'candidate-site-view-v2',
        ARRAY[
            'core.stores',
            'core.transactions',
            'data_plane.canonical_lineage',
            'data_plane.ingestion_runs',
            'data_plane.place_geography',
            'data_plane.transaction_authority'
        ],
        'ACTIVE',
        TRUE,
        NULL,
        CURRENT_TIMESTAMP
    ),
    (
        'model_ready.heatzone_training_view',
        'heatzone_training_view',
        'heatzone-training-view-v2',
        ARRAY[
            'core.stores',
            'core.transactions',
            'data_plane.canonical_lineage',
            'data_plane.ingestion_runs',
            'data_plane.place_geography',
            'data_plane.transaction_authority'
        ],
        'ACTIVE',
        TRUE,
        NULL,
        CURRENT_TIMESTAMP
    ),
    (
        'model_ready.avm_liquidity_training_view',
        'avm_liquidity_training_view',
        'avm-liquidity-training-view-v1',
        ARRAY[]::text[],
        'BLOCKED',
        FALSE,
        'OFFICIAL_SALE_OUTCOME_HAS_NO_MARKETING_INTERVAL',
        CURRENT_TIMESTAMP
    )
ON CONFLICT (relation_name) DO UPDATE SET
    view_name = EXCLUDED.view_name,
    view_version = EXCLUDED.view_version,
    source_relations = EXCLUDED.source_relations,
    contract_state = EXCLUDED.contract_state,
    training_enabled = EXCLUDED.training_enabled,
    blocked_reason = EXCLUDED.blocked_reason,
    updated_at = CURRENT_TIMESTAMP;

-- The general liquidity contract also remains unavailable without a
-- MATURE_LIQUIDITY_EVENT_RELATION_MISSING authority; official sale outcomes
-- add the stricter absence of a marketing interval recorded above.
