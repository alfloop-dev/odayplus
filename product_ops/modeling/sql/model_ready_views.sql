-- ODay Plus model-ready contracts, version 2026-07-26.1.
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

CREATE OR REPLACE VIEW model_ready.forecast_training_view AS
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
reread AS (
    -- The same cursor-linked suffix proves both bounded-chunk settlement and
    -- empty-failure recovery. Keep this proof shared, including its source,
    -- exact partition and non-overlapping run intervals.
    SELECT completion.run_id AS completion_run_id, completion.run_id,
           completion.source_database, completion.partition_key,
           completion.window_start, completion.window_end,
           completion.resumed_from, completion.started_at
    FROM clean_order_runs AS completion
    WHERE completion.partition_complete
      AND completion.window_start < completion.window_end
      AND completion.started_at <= completion.finished_at
    UNION
    SELECT successor.completion_run_id, predecessor.run_id,
           predecessor.source_database, predecessor.partition_key,
           predecessor.window_start, predecessor.window_end,
           predecessor.resumed_from, predecessor.started_at
    FROM clean_order_runs AS predecessor
    INNER JOIN reread AS successor
        ON predecessor.source_database = successor.source_database
       AND predecessor.partition_key = successor.partition_key
       AND predecessor.window_start = successor.window_start
       AND predecessor.window_end = successor.window_end
       AND predecessor.final_cursor = successor.resumed_from
       AND predecessor.finished_at <= successor.started_at
       AND predecessor.started_at < successor.started_at
    WHERE predecessor.started_at <= predecessor.finished_at
),
order_run_settlement AS (
    -- One per-run recovery relation, consumed by partition validation and by
    -- target/prior/global settlement below. Labels are not extraction identity.
    -- NULL legacy bounds cannot form a cursor edge. A fresh covering reread
    -- may account for clean legacy work (or an empty failure), but never for
    -- projected/quarantined failed work. Its EOF supplies the real clock.
    SELECT chunk.run_id, completion.run_id AS completion_run_id,
           greatest(chunk.finished_at, completion.finished_at) AS finished_at
    FROM data_plane.ingestion_runs AS chunk
    INNER JOIN clean_order_runs AS completion
        ON chunk.source_database = completion.source_database
       AND chunk.source_kind = completion.source_kind
    WHERE completion.partition_complete
      AND completion.window_start < completion.window_end
      AND completion.started_at <= completion.finished_at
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
      AND (
          (
              chunk.partition_key = completion.partition_key
              AND chunk.window_start = completion.window_start
              AND chunk.window_end = completion.window_end
              AND (
                  (chunk.status = 'SUCCEEDED' AND chunk.partition_complete)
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
              EXISTS (
                  SELECT 1 FROM reread
                  WHERE reread.completion_run_id = completion.run_id
                    AND reread.resumed_from IS NULL
                    AND chunk.finished_at < reread.started_at
              )
              AND (
                  (completion.window_start <= chunk.window_start
                   AND completion.window_end >= chunk.window_end)
                  OR (
                      chunk.window_start IS NULL AND chunk.window_end IS NULL
                      -- Lossy legacy labels give a conservative *outer* scope
                      -- for a new covering reread, never historical bounds.
                      AND chunk.partition_key
                          ~ '^([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{4}-[0-9]{2}-[0-9]{2}__[0-9]{4}-[0-9]{2}-[0-9]{2})$'
                      AND to_char(completion.window_start AT TIME ZONE 'UTC', 'YYYY-MM-DD')
                          <= split_part(chunk.partition_key, '__', 1)
                      AND to_char(completion.window_end AT TIME ZONE 'UTC', 'YYYY-MM-DD')
                          > split_part(chunk.partition_key, '__',
                              CASE WHEN position('__' IN chunk.partition_key) > 0 THEN 2 ELSE 1 END)
                  )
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
    WHERE completion.partition_complete
      AND completion.window_start < completion.window_end
      AND completion.started_at <= completion.finished_at
      AND NOT EXISTS (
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
),
settled_order_runs AS (
    -- Reuse the same recovery rule, but only with independently valid EOFs.
    SELECT settlement.run_id, min(settlement.finished_at) AS finished_at
    FROM order_run_settlement AS settlement
    INNER JOIN authoritative_order_partitions AS proof
        ON proof.run_id = settlement.completion_run_id
    GROUP BY settlement.run_id
),
orders_scope AS (
    -- Mongo orders windows on createdAt OR updatedAt in global _id order.
    -- The unprojected bounded tail has no persisted tenant/store/event-day
    -- scope. Absence of target lineage cannot prove it unrelated. Fail closed
    -- across this original source authority until the SAME settlement proof
    -- qualifies every partition; another day/source EOF cannot settle it.
    -- This is a veto, not an all-history clock: once genuinely unrelated work
    -- is accounted for, only contributing record/partition clocks flow below.
    SELECT NOT EXISTS (
        SELECT 1 FROM data_plane.ingestion_runs AS ingestion
        WHERE ingestion.source_database = 'fongniao_prod'
          AND ingestion.source_kind = 'orders'
          AND NOT EXISTS (
              SELECT 1 FROM settled_order_runs AS proof
              WHERE proof.run_id = ingestion.run_id
          )
    ) AS settled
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
        source.source_partition_finished_at
    FROM core.transactions AS txn
    INNER JOIN core.stores AS store
        ON store.store_id = txn.store_id
    LEFT JOIN data_plane.transaction_authority AS authority
        ON authority.transaction_id = txn.transaction_id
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
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.reconciled
                    AND ingestion.quarantined_count = 0
                    AND ingestion.processed_count = ingestion.valid_loaded
                    AND ingestion.finished_at IS NOT NULL
                    AND (
                        ingestion.source_kind <> 'orders'
                        OR partition_proof.finished_at IS NOT NULL
                    )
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
              AND proof.finished_at >= ingestion.finished_at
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
daily_source_ids AS (
    SELECT
        transaction_source.tenant_id,
        transaction_source.store_id,
        (transaction_source.event_time AT TIME ZONE 'UTC')::date AS date,
        array_agg(DISTINCT source_snapshot_id ORDER BY source_snapshot_id)
            AS source_snapshot_ids
    FROM transaction_source
    CROSS JOIN LATERAL unnest(
        coalesce(transaction_source.source_snapshot_ids, ARRAY[]::text[])
    ) AS source_snapshot_id
    GROUP BY
        transaction_source.tenant_id,
        transaction_source.store_id,
        (transaction_source.event_time AT TIME ZONE 'UTC')::date
),
transaction_daily AS (
    SELECT
        source_txn.tenant_id,
        source_txn.store_id,
        (source_txn.event_time AT TIME ZONE 'UTC')::date AS date,
        sum(source_txn.net_amount) FILTER (WHERE source_txn.contributes_revenue)
            ::double precision AS daily_net_revenue,
        count(*) FILTER (WHERE source_txn.contributes_revenue)::bigint AS transaction_count,
        max(
            greatest(
                source_txn.observation_time,
                source_txn.ingested_at,
                source_txn.source_partition_finished_at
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
        daily_source_ids.source_snapshot_ids,
        max(source_txn.source_run_finished_at) AS source_run_finished_at
    FROM transaction_source AS source_txn
    LEFT JOIN daily_source_ids
        ON daily_source_ids.tenant_id = source_txn.tenant_id
       AND daily_source_ids.store_id = source_txn.store_id
       AND daily_source_ids.date =
            (source_txn.event_time AT TIME ZONE 'UTC')::date
    GROUP BY
        source_txn.tenant_id,
        source_txn.store_id,
        (source_txn.event_time AT TIME ZONE 'UTC')::date,
        daily_source_ids.source_snapshot_ids
    -- Preserve the original revenue-day domain: an all-nonrevenue day is a
    -- real gap, not a manufactured zero label or a zero-filled feature day.
    HAVING count(*) FILTER (WHERE source_txn.contributes_revenue) > 0
),
daily_partition_proof AS (
    -- Actual UTC-day bounds establish full-day coverage, not the scheduling
    -- label: the original backfill CLI uses start__end even for whole days.
    -- Separately account for overlapping work through the same
    -- settlement proof, carrying a bounded overlapping EOF's actual clock.
    -- A fully accounted unrelated window only removes the global veto; it
    -- cannot replace missing day coverage or rewrite contributing clocks.
    SELECT
        transaction_daily.tenant_id,
        transaction_daily.store_id,
        transaction_daily.date,
        greatest(min(proof.finished_at), max(overlap.finished_at)) AS finished_at
    FROM transaction_daily
    INNER JOIN authoritative_order_partitions AS proof
        ON proof.window_start = transaction_daily.date::timestamp AT TIME ZONE 'UTC'
       AND proof.window_end = (transaction_daily.date + 1)::timestamp AT TIME ZONE 'UTC'
    LEFT JOIN LATERAL (
        SELECT bool_and(settled.run_id IS NOT NULL) AS complete,
               max(settled.finished_at) FILTER (
                   WHERE NOT chunk.partition_complete OR chunk.status <> 'SUCCEEDED'
               ) AS finished_at
        FROM data_plane.ingestion_runs AS chunk
        LEFT JOIN settled_order_runs AS settled ON settled.run_id = chunk.run_id
        WHERE chunk.source_database = proof.source_database
          AND chunk.source_kind = 'orders'
          AND (
              (chunk.window_start < proof.window_end AND chunk.window_end > proof.window_start)
              OR (chunk.window_start IS NULL AND transaction_daily.date::text
                  BETWEEN split_part(chunk.partition_key, '__', 1)
                      AND split_part(chunk.partition_key, '__',
                          CASE WHEN position('__' IN chunk.partition_key) > 0 THEN 2 ELSE 1 END))
          )
    ) AS overlap ON TRUE
    WHERE coalesce(overlap.complete, FALSE)
    GROUP BY
        transaction_daily.tenant_id,
        transaction_daily.store_id,
        transaction_daily.date
),
mature_daily AS (
    SELECT
        transaction_daily.*,
        (
            transaction_daily.transaction_runs_complete
            AND partition_proof.finished_at IS NOT NULL
        ) AS source_run_complete,
        greatest(
            transaction_daily.source_available_at,
            transaction_daily.source_run_finished_at,
            partition_proof.finished_at,
            (transaction_daily.date + 1)::timestamp AT TIME ZONE 'UTC'
        ) AS label_maturity_time
    FROM transaction_daily
    LEFT JOIN daily_partition_proof AS partition_proof
        ON partition_proof.tenant_id = transaction_daily.tenant_id
       AND partition_proof.store_id = transaction_daily.store_id
       AND partition_proof.date = transaction_daily.date
),
point_in_time AS (
    SELECT
        target.*,
        causal.revenue_lag_1,
        causal.revenue_lag_7,
        causal.rolling_mean_7,
        causal.rolling_mean_28,
        causal.prior_day_count_28,
        causal.prior_complete_day_count_28,
        causal.prior_feature_maturity_time,
        lineage_window.source_snapshot_ids AS lineage_window_snapshot_ids
    FROM mature_daily AS target
    LEFT JOIN LATERAL (
        SELECT
            max(prior.daily_net_revenue)
                FILTER (WHERE prior.date = target.date - 1) AS revenue_lag_1,
            max(prior.daily_net_revenue)
                FILTER (WHERE prior.date = target.date - 7) AS revenue_lag_7,
            avg(prior.daily_net_revenue)
                FILTER (WHERE prior.date >= target.date - 7) AS rolling_mean_7,
            avg(prior.daily_net_revenue) AS rolling_mean_28,
            count(*)::integer AS prior_day_count_28,
            count(*) FILTER (
                WHERE prior.lineage_complete AND prior.source_run_complete
            )::integer AS prior_complete_day_count_28,
            max(prior.label_maturity_time) AS prior_feature_maturity_time
        FROM mature_daily AS prior
        WHERE prior.tenant_id = target.tenant_id
          AND prior.store_id = target.store_id
          AND prior.date >= target.date - 28
          AND prior.date < target.date
    ) AS causal ON TRUE
    LEFT JOIN LATERAL (
        SELECT array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
            AS source_snapshot_ids
        FROM (
            SELECT unnest(coalesce(target.source_snapshot_ids, ARRAY[]::text[]))
                AS snapshot_id
            UNION ALL
            SELECT unnest(coalesce(prior.source_snapshot_ids, ARRAY[]::text[]))
                AS snapshot_id
            FROM mature_daily AS prior
            WHERE prior.tenant_id = target.tenant_id
              AND prior.store_id = target.store_id
              AND prior.date >= target.date - 28
              AND prior.date < target.date
        ) AS lineage_ids
    ) AS lineage_window ON TRUE
)
SELECT
    'forecast_training_view'::text AS view_name,
    'forecast-training-view-v2'::text AS view_version,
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
    CASE
        WHEN lineage_complete AND source_run_complete AND orders_scope.settled THEN 1.0
        ELSE 0.0
    END::double precision AS data_quality_score,
    1.0::double precision AS confidence,
    (
        lineage_complete
        AND source_run_complete
        AND cardinality(lineage_window_snapshot_ids) > 0
        AND prior_day_count_28 = 28
        AND prior_complete_day_count_28 = 28
        AND orders_scope.settled
        AND revenue_lag_1 IS NOT NULL
        AND revenue_lag_7 IS NOT NULL
        AND rolling_mean_7 IS NOT NULL
        AND rolling_mean_28 IS NOT NULL
        AND label_maturity_time <= CURRENT_TIMESTAMP
        AND greatest(label_maturity_time, prior_feature_maturity_time)
            < greatest(label_maturity_time, prior_feature_maturity_time)
                + interval '1 microsecond'
    ) AS is_training_eligible,
    FALSE AS is_scoring_eligible,
    CASE
        WHEN NOT lineage_complete THEN 'SOURCE_LINEAGE_INCOMPLETE'
        WHEN NOT source_run_complete THEN 'SOURCE_RUN_NOT_COMPLETE'
        WHEN cardinality(lineage_window_snapshot_ids) = 0 THEN 'SOURCE_LINEAGE_MISSING'
        WHEN prior_complete_day_count_28 <> prior_day_count_28
            THEN 'PRIOR_SOURCE_NOT_COMPLETE'
        WHEN prior_day_count_28 <> 28 THEN 'INSUFFICIENT_28_DAY_HISTORY'
        WHEN revenue_lag_1 IS NULL OR revenue_lag_7 IS NULL
            THEN 'DAILY_HISTORY_GAP'
        WHEN label_maturity_time > CURRENT_TIMESTAMP THEN 'LABEL_NOT_MATURE'
        -- Keep known target/prior defects precise before reporting unknown
        -- source scope; do not relabel a known bad prior input as target failure.
        WHEN NOT orders_scope.settled THEN 'SOURCE_RUN_NOT_COMPLETE'
        ELSE NULL
    END AS exclusion_reason
FROM point_in_time
CROSS JOIN orders_scope;

COMMENT ON VIEW model_ready.forecast_training_view IS
    'v2: tenant/store daily revenue labels from core.transactions; all features use only prior dates.';

CREATE OR REPLACE VIEW model_ready.candidate_site_view AS
WITH authoritative_order_days AS (
    SELECT
        tenant.tenant_id,
        ingestion.partition_key::date AS partition_date,
        max(ingestion.finished_at) AS finished_at,
        array_agg(DISTINCT ingestion.run_id::text ORDER BY ingestion.run_id::text)
            AS run_ids
    FROM data_plane.ingestion_runs AS ingestion
    CROSS JOIN (
        SELECT DISTINCT tenant_id
        FROM core.stores
    ) AS tenant
    WHERE ingestion.source_kind = 'orders'
      AND ingestion.status = 'SUCCEEDED'
      AND ingestion.reconciled
      AND ingestion.partition_complete
      AND ingestion.quarantined_count = 0
      AND ingestion.processed_count = ingestion.valid_loaded
      AND ingestion.finished_at IS NOT NULL
      AND ingestion.partition_key ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    GROUP BY tenant.tenant_id, ingestion.partition_key::date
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
        geography.h3_res_9 AS h3_index,
        source.source_snapshot_ids,
        source.lineage_complete,
        source.source_available_at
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
            place.observed_at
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
            array_append(
                array_agg(
                    DISTINCT lineage.source_snapshot_id::text
                    ORDER BY lineage.source_snapshot_id::text
                ),
                geography.source_snapshot_id::text
            ) AS source_snapshot_ids,
            (
                count(DISTINCT lineage.canonical_table) = 2
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.finished_at IS NOT NULL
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
            ) AS lineage_complete,
            max(
                greatest(
                    lineage.projected_at,
                    ingestion.finished_at,
                    txn.observation_time,
                    txn.ingested_at,
                    geography.observed_at,
                    geography_run.finished_at
                )
            ) AS source_available_at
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
transaction_snapshot_source AS (
    SELECT
        source_txn.tenant_id,
        source_txn.transaction_id,
        source_txn.store_id,
        source_txn.event_time,
        source_txn.h3_index,
        snapshot_id
    FROM transaction_source AS source_txn
    CROSS JOIN LATERAL unnest(
        coalesce(source_txn.source_snapshot_ids, ARRAY[]::text[])
    ) AS snapshot_id
),
store_anchor AS (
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
        identity_source.identity_relation_count,
        identity_source.lineage_complete AS identity_lineage_complete,
        identity_source.source_available_at AS identity_available_at
    FROM core.stores AS store
    LEFT JOIN LATERAL (
        SELECT
            place.source_snapshot_id,
            place.run_id,
            place.latitude,
            place.longitude,
            place.geocode_confidence,
            place.h3_res_9,
            place.observed_at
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
            ) AS lineage_complete,
            max(greatest(
                lineage.projected_at,
                ingestion.finished_at,
                geography.observed_at,
                geography_run.finished_at
            ))
                AS source_available_at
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
evaluated AS (
    SELECT
        anchor.*,
        prior.prior_90d_cell_net_revenue,
        prior.prior_90d_cell_transaction_count,
        prior.prior_90d_cell_store_count,
        prior_snapshots.source_snapshot_ids AS prior_snapshot_ids,
        prior.lineage_complete AS prior_lineage_complete,
        prior.source_available_at AS prior_available_at,
        label.realized_90d_net_revenue,
        label.label_transaction_count,
        label_snapshots.source_snapshot_ids AS label_snapshot_ids,
        label.lineage_complete AS label_lineage_complete,
        label.source_available_at AS label_available_at,
        prior_coverage.covered_days AS prior_covered_days,
        prior_coverage.run_ids AS prior_run_ids,
        prior_coverage.source_available_at AS prior_run_available_at,
        label_coverage.covered_days AS label_covered_days,
        label_coverage.run_ids AS label_run_ids,
        label_coverage.source_available_at AS label_run_available_at
    FROM store_anchor AS anchor
    LEFT JOIN LATERAL (
        SELECT
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS prior_90d_cell_net_revenue,
            count(*)::bigint AS prior_90d_cell_transaction_count,
            count(DISTINCT source_txn.store_id)::integer
                AS prior_90d_cell_store_count,
            (
                count(*) > 0
                AND bool_and(
                    source_txn.lineage_complete
                    AND source_txn.source_available_at < anchor.feature_cutoff_time
                )
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        WHERE source_txn.tenant_id = anchor.tenant_id
          AND source_txn.h3_index = anchor.h3_index
          AND source_txn.store_id <> anchor.store_id
          AND source_txn.event_time >=
                anchor.feature_cutoff_time - interval '90 days'
          AND source_txn.event_time < anchor.feature_cutoff_time
    ) AS prior ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = anchor.tenant_id
          AND snapshot.h3_index = anchor.h3_index
          AND snapshot.store_id <> anchor.store_id
          AND snapshot.event_time >=
                anchor.feature_cutoff_time - interval '90 days'
          AND snapshot.event_time < anchor.feature_cutoff_time
    ) AS prior_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS realized_90d_net_revenue,
            count(*)::bigint AS label_transaction_count,
            (
                count(*) = 0
                OR bool_and(source_txn.lineage_complete)
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        WHERE source_txn.tenant_id = anchor.tenant_id
          AND source_txn.store_id = anchor.store_id
          AND source_txn.event_time >= anchor.feature_cutoff_time
          AND source_txn.event_time <
                anchor.feature_cutoff_time + interval '90 days'
    ) AS label ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = anchor.tenant_id
          AND snapshot.store_id = anchor.store_id
          AND snapshot.event_time >= anchor.feature_cutoff_time
          AND snapshot.event_time <
                anchor.feature_cutoff_time + interval '90 days'
    ) AS label_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            max(day.finished_at) AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = anchor.tenant_id
          AND day.partition_date >= anchor.opened_on - 90
          AND day.partition_date < anchor.opened_on
          AND day.finished_at < anchor.feature_cutoff_time
    ) AS prior_coverage ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            max(day.finished_at) AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = anchor.tenant_id
          AND day.partition_date >= anchor.opened_on
          AND day.partition_date < anchor.opened_on + 90
    ) AS label_coverage ON TRUE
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
    LEFT JOIN LATERAL (
        SELECT array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
            AS source_snapshot_ids
        FROM (
            SELECT unnest(
                coalesce(evaluated.identity_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.prior_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.label_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
        ) AS snapshots
    ) AS provenance ON TRUE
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
        AND identity_available_at < feature_cutoff_time
        AND prior_covered_days = 90
        AND prior_lineage_complete
        AND prior_available_at < feature_cutoff_time
        AND prior_run_available_at < feature_cutoff_time
        AND feature_snapshot_time < feature_cutoff_time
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
        WHEN identity_available_at >= feature_cutoff_time
            THEN 'IDENTITY_NOT_POINT_IN_TIME'
        WHEN prior_covered_days <> 90 THEN 'PRIOR_90D_PARTITION_COVERAGE_INCOMPLETE'
        WHEN NOT prior_lineage_complete
          OR prior_available_at >= feature_cutoff_time
          OR prior_run_available_at >= feature_cutoff_time
          OR feature_snapshot_time >= feature_cutoff_time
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
    'v2: historical opened-store SiteScore rows. Label is realized TWD net revenue in the complete 90-day post-opening horizon, including legitimate zero outcomes; features and immutable geography evidence must be available strictly before opening.';

CREATE OR REPLACE VIEW model_ready.heatzone_training_view AS
WITH authoritative_order_days AS (
    SELECT
        tenant.tenant_id,
        ingestion.partition_key::date AS partition_date,
        max(ingestion.finished_at) AS finished_at,
        array_agg(DISTINCT ingestion.run_id::text ORDER BY ingestion.run_id::text)
            AS run_ids
    FROM data_plane.ingestion_runs AS ingestion
    CROSS JOIN (
        SELECT DISTINCT tenant_id
        FROM core.stores
    ) AS tenant
    WHERE ingestion.source_kind = 'orders'
      AND ingestion.status = 'SUCCEEDED'
      AND ingestion.reconciled
      AND ingestion.partition_complete
      AND ingestion.quarantined_count = 0
      AND ingestion.processed_count = ingestion.valid_loaded
      AND ingestion.finished_at IS NOT NULL
      AND ingestion.partition_key ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    GROUP BY tenant.tenant_id, ingestion.partition_key::date
),
store_source AS (
    SELECT
        store.tenant_id,
        store.store_id,
        store.opened_on,
        identity_source.source_snapshot_ids,
        identity_source.identity_relation_count,
        identity_source.lineage_complete,
        identity_source.source_available_at
    FROM core.stores AS store
    LEFT JOIN LATERAL (
        SELECT
            array_agg(
                DISTINCT lineage.source_snapshot_id::text
                ORDER BY lineage.source_snapshot_id::text
            ) AS source_snapshot_ids,
            count(DISTINCT lineage.canonical_table) AS identity_relation_count,
            (
                count(DISTINCT lineage.canonical_table) = 1
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.finished_at IS NOT NULL
                )
            ) AS lineage_complete,
            max(greatest(lineage.projected_at, ingestion.finished_at))
                AS source_available_at
        FROM data_plane.canonical_lineage AS lineage
        INNER JOIN data_plane.ingestion_runs AS ingestion
            ON ingestion.run_id = lineage.run_id
        WHERE lineage.tenant_id = store.tenant_id
          AND lineage.canonical_table = 'core.stores'
          AND lineage.canonical_id = store.store_id
    ) AS identity_source ON TRUE
    WHERE store.opened_on IS NOT NULL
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
        geography.h3_res_9 AS h3_index,
        source.source_snapshot_ids,
        source.lineage_complete,
        source.source_available_at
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
            place.observed_at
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
            array_append(
                array_agg(
                    DISTINCT lineage.source_snapshot_id::text
                    ORDER BY lineage.source_snapshot_id::text
                ),
                geography.source_snapshot_id::text
            ) AS source_snapshot_ids,
            (
                count(DISTINCT lineage.canonical_table) = 2
                AND bool_and(
                    ingestion.status = 'SUCCEEDED'
                    AND ingestion.finished_at IS NOT NULL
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
            ) AS lineage_complete,
            max(
                greatest(
                    lineage.projected_at,
                    ingestion.finished_at,
                    txn.observation_time,
                    txn.ingested_at,
                    geography.observed_at,
                    geography_run.finished_at
                )
            ) AS source_available_at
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
transaction_snapshot_source AS (
    SELECT
        source_txn.tenant_id,
        source_txn.transaction_id,
        source_txn.store_id,
        source_txn.event_time,
        source_txn.h3_index,
        snapshot_id
    FROM transaction_source AS source_txn
    CROSS JOIN LATERAL unnest(
        coalesce(source_txn.source_snapshot_ids, ARRAY[]::text[])
    ) AS snapshot_id
),
cell_origin AS (
    SELECT
        store_source.tenant_id,
        geography.h3_res_9 AS h3_index,
        day.partition_date AS origin_date,
        day.partition_date::timestamp AT TIME ZONE 'UTC'
            AS feature_cutoff_time,
        min(geography.city) AS admin_city,
        min(geography.district) AS admin_district,
        avg(geography.latitude)::double precision AS cell_latitude,
        avg(geography.longitude)::double precision AS cell_longitude,
        avg(geography.geocode_confidence)::double precision
            AS average_geocode_confidence,
        count(DISTINCT store_source.store_id)::integer
            AS prior_opened_store_count,
        bool_and(
            store_source.identity_relation_count = 1
            AND store_source.lineage_complete
            AND geography_run.status = 'SUCCEEDED'
            AND geography_run.finished_at IS NOT NULL
            AND greatest(
                store_source.source_available_at,
                geography.observed_at,
                geography_run.finished_at
            ) <
                day.partition_date::timestamp AT TIME ZONE 'UTC'
        ) AS identity_lineage_complete,
        max(greatest(
            store_source.source_available_at,
            geography.observed_at,
            geography_run.finished_at
        )) AS identity_available_at,
        array_agg(
            DISTINCT snapshot_id
            ORDER BY snapshot_id
        ) AS identity_snapshot_ids
    FROM authoritative_order_days AS day
    INNER JOIN store_source
        ON store_source.tenant_id = day.tenant_id
       AND store_source.opened_on < day.partition_date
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
            place.observed_at
        FROM data_plane.place_geography AS place
        WHERE place.tenant_id = store_source.tenant_id
          AND place.store_id = store_source.store_id
          AND place.valid_from <=
                day.partition_date::timestamp AT TIME ZONE 'UTC'
        ORDER BY place.valid_from DESC, place.observed_at DESC
        LIMIT 1
    ) AS geography ON TRUE
    INNER JOIN data_plane.ingestion_runs AS geography_run
        ON geography_run.run_id = geography.run_id
    CROSS JOIN LATERAL unnest(
        array_append(
            coalesce(store_source.source_snapshot_ids, ARRAY[]::text[]),
            geography.source_snapshot_id::text
        )
    ) AS snapshot_id
    WHERE geography.h3_res_9 IS NOT NULL
    GROUP BY
        store_source.tenant_id,
        geography.h3_res_9,
        day.partition_date
),
evaluated AS (
    SELECT
        origin.*,
        prior.prior_28d_cell_net_revenue,
        prior.prior_90d_cell_net_revenue,
        prior.prior_28d_transaction_count,
        prior.prior_90d_transaction_count,
        prior.prior_90d_transaction_days,
        prior_snapshots.source_snapshot_ids AS prior_snapshot_ids,
        prior.lineage_complete AS prior_lineage_complete,
        prior.source_available_at AS prior_available_at,
        label.realized_28d_cell_net_revenue,
        label.label_transaction_count,
        label_snapshots.source_snapshot_ids AS label_snapshot_ids,
        label.lineage_complete AS label_lineage_complete,
        label.source_available_at AS label_available_at,
        prior_coverage.covered_days AS prior_covered_days,
        prior_coverage.run_ids AS prior_run_ids,
        prior_coverage.source_available_at AS prior_run_available_at,
        label_coverage.covered_days AS label_covered_days,
        label_coverage.run_ids AS label_run_ids,
        label_coverage.source_available_at AS label_run_available_at
    FROM cell_origin AS origin
    LEFT JOIN LATERAL (
        SELECT
            coalesce(
                sum(source_txn.net_amount)
                FILTER (
                    WHERE source_txn.event_time >=
                        origin.feature_cutoff_time - interval '28 days'
                ),
                0
            )::double precision AS prior_28d_cell_net_revenue,
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS prior_90d_cell_net_revenue,
            count(*)
                FILTER (
                    WHERE source_txn.event_time >=
                        origin.feature_cutoff_time - interval '28 days'
                )::bigint AS prior_28d_transaction_count,
            count(*)::bigint AS prior_90d_transaction_count,
            count(
                DISTINCT (source_txn.event_time AT TIME ZONE 'UTC')::date
            )::integer AS prior_90d_transaction_days,
            (
                count(*) > 0
                AND bool_and(
                    source_txn.lineage_complete
                    AND source_txn.source_available_at <
                        origin.feature_cutoff_time
                )
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        WHERE source_txn.tenant_id = origin.tenant_id
          AND source_txn.h3_index = origin.h3_index
          AND source_txn.event_time >=
                origin.feature_cutoff_time - interval '90 days'
          AND source_txn.event_time < origin.feature_cutoff_time
    ) AS prior ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = origin.tenant_id
          AND snapshot.h3_index = origin.h3_index
          AND snapshot.event_time >=
                origin.feature_cutoff_time - interval '90 days'
          AND snapshot.event_time < origin.feature_cutoff_time
    ) AS prior_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            coalesce(sum(source_txn.net_amount), 0)::double precision
                AS realized_28d_cell_net_revenue,
            count(*)::bigint AS label_transaction_count,
            (
                count(*) = 0
                OR bool_and(source_txn.lineage_complete)
            ) AS lineage_complete,
            max(source_txn.source_available_at) AS source_available_at
        FROM transaction_source AS source_txn
        WHERE source_txn.tenant_id = origin.tenant_id
          AND source_txn.h3_index = origin.h3_index
          AND source_txn.event_time >= origin.feature_cutoff_time
          AND source_txn.event_time <
                origin.feature_cutoff_time + interval '28 days'
    ) AS label ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
                AS source_snapshot_ids
        FROM transaction_snapshot_source AS snapshot
        WHERE snapshot.tenant_id = origin.tenant_id
          AND snapshot.h3_index = origin.h3_index
          AND snapshot.event_time >= origin.feature_cutoff_time
          AND snapshot.event_time <
                origin.feature_cutoff_time + interval '28 days'
    ) AS label_snapshots ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            max(day.finished_at) AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = origin.tenant_id
          AND day.partition_date >= origin.origin_date - 90
          AND day.partition_date < origin.origin_date
          AND day.finished_at < origin.feature_cutoff_time
    ) AS prior_coverage ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            count(DISTINCT day.partition_date)::integer AS covered_days,
            array_agg(DISTINCT run_id ORDER BY run_id) AS run_ids,
            max(day.finished_at) AS source_available_at
        FROM authoritative_order_days AS day
        LEFT JOIN LATERAL unnest(day.run_ids) AS run_id ON TRUE
        WHERE day.tenant_id = origin.tenant_id
          AND day.partition_date >= origin.origin_date
          AND day.partition_date < origin.origin_date + 28
    ) AS label_coverage ON TRUE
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
            feature_cutoff_time + interval '28 days',
            label_available_at,
            label_run_available_at
        ) AS label_maturity_time,
        provenance.source_snapshot_ids
    FROM evaluated
    LEFT JOIN LATERAL (
        SELECT array_agg(DISTINCT snapshot_id ORDER BY snapshot_id)
            AS source_snapshot_ids
        FROM (
            SELECT unnest(
                coalesce(evaluated.identity_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.prior_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
            UNION ALL
            SELECT unnest(
                coalesce(evaluated.label_snapshot_ids, ARRAY[]::text[])
            ) AS snapshot_id
        ) AS snapshots
    ) AS provenance ON TRUE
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
    source_snapshot_ids,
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
    'v2: tenant/H3/date HeatZone rows. Label is realized TWD cell net revenue, including legitimate zero outcomes, in the next 28 complete authoritative-order days; every feature and H3 assignment uses immutable evidence available strictly before origin.';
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
    'listing-property-valuation-view-v1'::text AS view_version,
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
    1.0::double precision AS data_quality_score,
    1.0::double precision AS confidence,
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
        'forecast-training-view-v2',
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
        'listing-property-valuation-view-v1',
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
