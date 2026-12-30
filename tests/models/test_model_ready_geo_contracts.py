from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import NamedTuple

import yaml

from product_ops.modeling.contracts import MODEL_SPECS
from product_ops.modeling.install_views import MODEL_READY_SQL_PATH


def _view_body(sql: str, relation: str, next_marker: str) -> str:
    start = sql.index(f"CREATE OR REPLACE VIEW {relation}")
    end = sql.index(next_marker, start)
    return sql[start:end]


def _assert_geographic_order_days_are_shared(sql: str, body: str) -> None:
    """Geographic views read order days from one shared EOF-proven relation."""
    assert "FROM model_ready.geographic_order_utc_days AS day" in body
    assert "FROM data_plane.ingestion_runs AS ingestion" not in re.split(
        r"authoritative_order_days AS (?:MATERIALIZED )?\(", body, maxsplit=1
    )[1].split("),", 1)[0]
    shared = _view_body(
        sql,
        "model_ready.geographic_order_utc_days",
        "CREATE OR REPLACE VIEW model_ready.forecast_store_days",
    )
    assert "ingestion.source_kind = 'orders'" in shared
    assert "ingestion.status = 'SUCCEEDED'" in shared
    assert "ingestion.reconciled" in shared
    assert "ingestion.partition_complete" in shared
    assert "ingestion.quarantined_count = 0" in shared
    assert "ingestion.processed_count = ingestion.valid_loaded" in shared
    assert "AND ingestion.finished_at IS NOT NULL" in shared
    # Recorded bounds take over from date-only labels via the common proof.
    assert "FROM model_ready.order_utc_day_proofs" in shared


def _assert_source_time_point_in_time(body: str) -> None:
    """PIT admission uses source time, never platform ingestion time.

    Backfilled history arrives long after it happened, so availability is the
    order event/observation time, the as-of place valid_from, and the close of
    each UTC order day. Completeness and sanity checks keep their run gates.
    """
    assert "greatest(\n            txn.event_time,\n            txn.observation_time,\n            geography.valid_from\n        ) AS source_available_at" in body
    assert "max((day.partition_date + 1)::timestamp AT TIME ZONE 'UTC')" in body
    assert "day.finished_at" not in body
    for ingestion_clock in (
        "lineage.projected_at,",
        "ingestion.finished_at,",
        "geography.observed_at,",
        "geography_run.finished_at\n",
        "max(greatest(lineage.projected_at, ingestion.finished_at))",
    ):
        assert ingestion_clock not in body
    # Completeness and quality checks stay on the ingestion runs.
    assert "ingestion.status = 'SUCCEEDED'" in body
    assert "AND ingestion.finished_at IS NOT NULL" in body
    assert "AND geography_run.finished_at IS NOT NULL" in body
    assert "lineage.projected_at >= txn.observation_time" in body
    assert "AND txn.observation_time >= txn.event_time" in body
    assert "AND txn.ingested_at >= txn.observation_time" in body


def test_forecast_sql_requires_eof_proven_partitions_for_target_and_prior_days() -> None:
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    # The order proofs and Forecast store-day labels are shared views that
    # forecast_training_view reads; the contract spans all of them.
    body = _view_body(
        sql,
        "model_ready.order_run_settlements",
        "CREATE OR REPLACE VIEW model_ready.candidate_site_view",
    )
    training_view = _view_body(
        sql,
        "model_ready.forecast_training_view",
        "CREATE OR REPLACE VIEW model_ready.candidate_site_view",
    )
    # The training contract keeps UTC store-days; Taipei days are an input.
    assert "FROM model_ready.forecast_store_days\n    WHERE calendar_timezone = 'UTC'" in training_view

    assert "ingestion.source_kind = 'orders'" in body
    assert "FROM clean_order_runs AS completion" in body
    assert "INNER JOIN closed_order_segments AS predecessor ON predecessor.run_id = prefix.run_id" in body
    assert "FROM clean_order_runs AS clean" in body
    assert "completion.partition_key," in body
    assert "ingestion.reconciled" in body
    assert "WHERE segment.partition_complete" in body
    assert "ingestion.quarantined_count = 0" in body
    assert "ingestion.processed_count = ingestion.valid_loaded" in body
    assert "chunk.partition_key = completion.partition_key" in body
    # FAILED/abandoned chunks keep default zero counters, so only fully
    # succeeded chunks may read the day -- including chunks finishing after the
    # proof, which must revoke a retained earlier EOF rather than be ignored.
    assert "ingestion.status = 'SUCCEEDED'" in body
    assert "AND ingestion.finished_at IS NOT NULL" in body
    assert "clean.run_id = chunk.run_id" in body
    partition_validation = body.split("authoritative_order_partitions AS (", 1)[1].split(
        "settled_order_runs AS (", 1
    )[0]
    # Do not hide later attempts from the all-history partition veto.
    assert "chunk.finished_at <= completion.finished_at" not in partition_validation
    # Recovery must reach EOF from a later clean read of the failed boundary
    # (or from the beginning). Every predecessor matches cursor/day/time;
    # open/overlapping runs and advanced checkpoints cannot prove recovery.
    assert "chunk.status = 'FAILED'" in body
    assert "AND chunk.window_start = completion.window_start" in body
    assert "AND chunk.window_end = completion.window_end" in body
    # Only closed windows read after their end can prove EOF or recovery.
    closed_segments = body.split("closed_order_segments AS (", 1)[1].split("order_cursor_edges AS (", 1)[0]
    assert "FROM clean_order_runs\n" in closed_segments
    assert "AND started_at >= window_end" in closed_segments
    assert "AND started_at <= finished_at" in closed_segments
    assert "WITH RECURSIVE clean_order_runs AS" in body
    assert body.count("reread AS (") == 1
    assert "reread.completion_run_id = completion.run_id" in body
    assert "predecessor.final_cursor = successor.resumed_from" in body
    assert "predecessor.partition_key = successor.partition_key" in body
    assert "predecessor.source_database = successor.source_database" in body
    assert "predecessor.finished_at <= successor.started_at" in body
    assert "predecessor.started_at < successor.started_at" in body
    assert "FROM closed_order_segments AS predecessor\n    INNER JOIN closed_order_segments AS successor" in body
    assert "reread.resumed_from IS NULL" in body
    assert "AND reread.resumed_from = chunk.resumed_from" in body
    assert "AND chunk.started_at <= chunk.finished_at" in body
    # Only an approval that still matches the run and a clean full reread may
    # admit a run which never succeeded; it feeds the one settlement relation.
    approved = body.split("approved_order_runs AS (", 1)[1].split("order_run_settlement AS (", 1)[0]
    assert "FROM model_ready.order_run_settlement_approvals AS approval" in approved
    assert "INNER JOIN clean_order_runs AS completion" in approved
    assert "approval.revoked_at IS NULL" in approved
    assert "chunk.quarantined_count = 0" in approved
    assert "SELECT unnest(approval.reread_snapshot_ids)" in approved
    assert "chunk.source_checksum = approval.reproduced_source_checksum" in approved
    # Approvals are their own arm: the unapproved path never joins them, and one
    # scope rule judges both. Geo views consult it only for unsuccessful runs.
    recoverable = body.split("recoverable_order_runs AS (", 1)[1].split("order_run_settlement AS (", 1)[0]
    assert recoverable.count("UNION ALL\n    SELECT * FROM approved_order_runs") == 1
    assert body.count("approved_order_runs") == 2
    assert sql.count(
        "AND ingestion.status <> 'SUCCEEDED'\n                            AND ingestion.run_id IN ("
    ) == 2
    assert "settled_order_runs AS MATERIALIZED" not in sql
    assert sql.count("FROM model_ready.order_run_settlement_approvals") == 1
    assert "chunk.finished_at < reread.started_at" in body
    assert "failed_lineage.run_id = chunk.run_id" in body
    assert "failed_quarantine.run_id = chunk.run_id" in body
    # The orders source reads every store in one _id order, so a clean bounded
    # chunk of the day finishing at or after the proof leaves records of any
    # store unread and revokes the older EOF until a later run reaches EOF.
    assert "max(settled.finished_at) FILTER (WHERE own_eof.eof_run_id IS NULL) AS finished_at" in body
    assert "settlement.completion_run_id = completion.run_id" in body
    assert "reread.run_id = chunk.run_id" in body
    assert "ingestion.source_database = 'fongniao_prod'" in body
    assert "chunk.source_database = completion.source_database" in body
    assert "proof.run_id = ingestion.run_id" in body
    scope = body.split("orders_scope AS (", 1)[1].split("transaction_source AS (", 1)[0]
    assert "LEFT JOIN settled_order_runs AS proof USING (run_id)" in scope
    assert "bool_and(proof.finished_at IS NOT NULL)" in scope
    assert "tenant_id" not in scope.split("SELECT coalesce(", 1)[1]
    assert "orders_scope.settled AS source_scope_settled" in body
    assert "AND source_scope_settled" in training_view
    assert training_view.index("THEN 'PRIOR_SOURCE_NOT_COMPLETE'") < training_view.index(
        "WHEN NOT source_scope_settled THEN 'SOURCE_RUN_NOT_COMPLETE'"
    )
    # Exact-window suffixes cannot alias by date labels. Whole-day coverage
    # and overlapping bounded work reuse the one per-run settlement relation.
    assert "predecessor.window_start = successor.window_start" in body
    assert "predecessor.window_end = successor.window_end" in body
    assert body.count("order_run_settlement AS (") == 1
    assert "FROM order_run_settlement AS settlement" in body
    assert "INNER JOIN authoritative_order_partitions AS proof" in body
    assert "WHERE window_start < window_end" in closed_segments
    assert "completion.window_start <= chunk.window_start" in body
    assert "completion.window_end >= chunk.window_end" in body
    assert "chunk.window_start IS NULL AND chunk.window_end IS NULL" in body
    assert "bool_and(settled.run_id IS NOT NULL)" in body
    assert "chunk.window_start < witness.day_end AND chunk.window_end > witness.day_start" in body
    assert "LEFT JOIN data_plane.transaction_authority AS authority" in body
    assert "authority.source_kind = 'orders'" in body
    assert "lineage.source_snapshot_id = authority.source_snapshot_id" in body
    assert "AND ingestion.source_kind = 'orders'" in body
    assert "bool_and(\n                ingestion.source_kind = 'orders'" not in body
    # A later update of the order read by another day's updatedAt partition and
    # quarantined there (even by a FAILED chunk with default zero counters)
    # keeps the retained row incomplete until that quarantine is resolved.
    assert "FROM data_plane.quarantined_records AS quarantine" in body
    assert "quarantine.source_id = ANY(source.order_source_ids)" in body
    assert "AND quarantine.resolved_at IS NULL" in body
    assert "AND quarantine.quarantined_at >= source.source_projected_at" in body
    assert "FILTER (WHERE lineage.source_kind = 'orders') AS order_source_ids" in body
    # Every contributing orders partition (including an updatedAt partition)
    # must reach EOF independently; event-day coverage cannot replace it, and
    # each real completion clock must reach the shared daily maturity flow.
    assert "proof.run_id = ingestion.run_id" in body
    assert "proof.finished_at >= ingestion.finished_at" in body
    assert "OR partition_proof.finished_at IS NOT NULL" in body
    assert "max(partition_proof.finished_at) AS source_partition_finished_at" in body
    assert "source_txn.source_partition_finished_at" in body
    # Revenue exits must keep their source-partition and clock evidence. Filter
    # only the revenue aggregates; retain real gaps rather than zero-fill days.
    transaction_source = body.split("transaction_source AS (", 1)[1].split(
        "calendar_transactions AS (", 1
    )[0]
    assert "WHERE txn.transaction_status" not in transaction_source
    assert "AS contributes_revenue" in transaction_source
    assert "txn.transaction_status = 'succeeded' AND txn.currency = 'TWD'" in transaction_source
    assert "sum(source_txn.net_amount) FILTER (WHERE source_txn.contributes_revenue)" in body
    assert "HAVING count(*) FILTER (WHERE source_txn.contributes_revenue) > 0" in body
    assert "proof.finished_at >= transaction_daily.source_run_finished_at" not in body
    assert "            proof.finished_at,\n" in body
    assert "AND prior_complete_day_count_28 = 28" in body
    assert "'PRIOR_SOURCE_NOT_COMPLETE'" in body
    # Full-day coverage comes from actual bounds, not lossy partition labels.
    # Whole-day CLI backfills qualify; sub-day and unproven windows do not.
    daily_proof = body.split("daily_partition_proof AS (", 1)[1].split("ready_daily AS (", 1)[0]
    assert "proof.partition_key = transaction_daily.date::text" not in daily_proof
    assert "proof.calendar_timezone = transaction_daily.calendar_timezone" in daily_proof
    assert (
        "proof.window_start = transaction_daily.date::timestamp AT TIME ZONE transaction_daily.calendar_timezone"
        in daily_proof
    )
    assert (
        "proof.window_end = (transaction_daily.date + 1)::timestamp AT TIME ZONE transaction_daily.calendar_timezone"
        in daily_proof
    )
    assert "split_part(completion.partition_key, '__'" not in body
    # A per-chunk completion flag would reject legitimately resumed partitions.
    assert "bool_and(ingestion.partition_complete" not in body
    assert "'forecast-training-view-v3'::text AS view_version" in training_view


def test_sitescore_sql_has_fixed_mature_horizon_and_strict_prior_features() -> None:
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    body = _view_body(
        sql,
        "model_ready.candidate_site_view",
        "CREATE OR REPLACE VIEW model_ready.heatzone_training_view",
    )

    assert "90::integer AS label_horizon_days" in body
    assert "AS realized_90d_net_revenue" in body
    assert "source_txn.event_time >= anchor.feature_cutoff_time" in body
    assert "anchor.feature_cutoff_time + interval '90 days'" in body
    assert "anchor.feature_cutoff_time - interval '91 days'" in body
    assert "anchor.feature_cutoff_time - interval '1 day'" in body
    assert "anchor.feature_cutoff_time - interval '90 days'" not in body
    assert "day.partition_date >= anchor.opened_on - 91" in body
    assert "day.partition_date < anchor.opened_on - 1" in body
    assert "day.partition_date >= anchor.opened_on - 90" not in body
    assert "source_txn.store_id <> anchor.store_id" in body
    assert "source_txn.tenant_id = anchor.tenant_id" in body
    assert "source_txn.h3_index = anchor.h3_index" in body
    assert "count(DISTINCT lineage.canonical_table) = 2" in body
    assert "FROM data_plane.place_geography AS place" in body
    assert "place.valid_from <= txn.event_time" in body
    assert "place.valid_from <=" in body
    assert "INNER JOIN data_plane.transaction_authority AS authority" in body
    assert "authority.source_kind = 'orders'" in body
    _assert_geographic_order_days_are_shared(sql, body)
    assert "prior_covered_days = 90" in body
    assert "label_covered_days = 90" in body
    _assert_source_time_point_in_time(body)
    # SiteScore anchors at opened_on 00:00: the prior window closes and the
    # store identity may be created exactly at the cutoff, so admission is
    # as-of (<=) and only evidence after the opening instant is excluded.
    assert "geography.valid_from AS identity_available_at" in body
    assert "source_txn.source_available_at <= anchor.feature_cutoff_time" in body
    assert "identity_available_at <= feature_cutoff_time" in body
    assert "prior_available_at <= feature_cutoff_time" in body
    assert "prior_run_available_at <= feature_cutoff_time" in body
    assert "feature_snapshot_time <= feature_cutoff_time" in body
    assert "WHEN identity_available_at > feature_cutoff_time" in body
    assert "OR prior_available_at > feature_cutoff_time" in body
    assert "identity_available_at < feature_cutoff_time" not in body
    assert "identity_available_at >= feature_cutoff_time" not in body
    assert "feature_cutoff_time AS prediction_origin_time" in body
    assert "label_maturity_time AS feature_snapshot_time" not in body
    assert "label_maturity_time + interval '1 microsecond'" not in body
    assert "label_maturity_time <= CURRENT_TIMESTAMP" in body
    assert "count(*) = 0" in body
    assert "coalesce(sum(source_txn.net_amount), 0)" in body
    assert "label_transaction_count > 0" not in body
    assert "REALIZED_REVENUE_LABEL_MISSING" not in body
    assert "MATURE_CANDIDATE_SITE_OUTCOME_RELATION_MISSING" not in sql


def test_heatzone_sql_has_forward_cell_label_and_no_feature_leakage() -> None:
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    body = _view_body(
        sql,
        "model_ready.heatzone_training_view",
        "DO $official_outcome_view$",
    )

    assert "28::integer AS label_horizon_days" in body
    assert "AS realized_28d_cell_net_revenue" in body
    # One definition of each exact window bound; every measure uses its segment.
    for bound in (
        "origin.feature_cutoff_time - interval '91 days' AS prior_90d_start",
        "origin.feature_cutoff_time - interval '29 days' AS prior_28d_start",
        "origin.feature_cutoff_time - interval '1 day' AS prior_window_end",
        "origin.feature_cutoff_time + interval '28 days' AS label_window_end",
    ):
        assert body.count(bound) == 1
    assert body.count(" interval '") == 4
    assert "width_bucket(source_txn.event_time, bounds.instants) AS event_segment" in body
    assert "sales.event_segment < origin.prior_end_segment" in body
    assert "sales.event_segment >= origin.label_first_segment" in body
    assert "sales.event_segment < origin.label_end_segment" in body
    # Origins join shared per-segment sets, never the raw transactions.
    assert "transaction_snapshot_source" not in body
    assert body.count("FROM transaction_source AS source_txn") == 1
    assert "origin.feature_cutoff_time - interval '90 days'" not in body
    assert "origin.feature_cutoff_time - interval '28 days'" not in body
    assert "day.partition_date >= origin.origin_date - 91" in body
    assert "day.partition_date < origin.origin_date - 1" in body
    assert "day.partition_date >= origin.origin_date\n" in body
    assert "day.partition_date < origin.origin_date + 28" in body
    assert "day.partition_date >= origin.origin_date - 90" not in body
    for shared in ("sales", "sold", "snapshot"):
        assert f"{shared}.tenant_id = origin.tenant_id" in body
        assert f"{shared}.h3_index = origin.h3_index" in body
    assert "count(DISTINCT lineage.canonical_table) = 2" in body
    assert "FROM data_plane.place_geography AS place" in body
    assert "place.valid_from <= txn.event_time" in body
    assert "INNER JOIN data_plane.transaction_authority AS authority" in body
    assert "authority.source_kind = 'orders'" in body
    _assert_geographic_order_days_are_shared(sql, body)
    assert "prior_covered_days = 90" in body
    assert "label_covered_days = 28" in body
    _assert_source_time_point_in_time(body)
    # HeatZone already lags its prior window by a day, so it keeps strict
    # before-origin comparisons on the same source-time availability.
    opened_stores = body.split("opened_store_day AS MATERIALIZED (", 1)[1]
    opened_stores = opened_stores.split("cell_origin AS MATERIALIZED (", 1)[0]
    assert "        geography.valid_from,\n" in opened_stores
    assert "FROM opened_store_day AS opened" in body
    assert "max(opened.valid_from) AS identity_available_at" in body
    assert "day.partition_date::timestamp AT TIME ZONE 'UTC'\n                AS feature_cutoff_time" in body
    assert "AND geography.valid_from < origin.feature_cutoff_time" in body
    assert "facts.prior_available_at < facts.feature_cutoff_time" in body
    assert "identity_available_at < feature_cutoff_time" in body
    assert "prior_available_at < feature_cutoff_time" in body
    assert "prior_run_available_at < feature_cutoff_time" in body
    assert "feature_snapshot_time < feature_cutoff_time" in body
    assert "identity_available_at <= feature_cutoff_time" not in body
    assert "feature_cutoff_time AS prediction_origin_time" in body
    assert "label_maturity_time AS feature_snapshot_time" not in body
    assert "label_maturity_time + interval '1 microsecond'" not in body
    assert "label_maturity_time <= CURRENT_TIMESTAMP" in body
    assert "coalesce(facts.label_transaction_count, 0) = 0" in body
    assert "coalesce(facts.realized_28d_cell_net_revenue, 0)" in body
    assert "label_transaction_count > 0" not in body
    assert "REALIZED_CELL_REVENUE_LABEL_MISSING" not in body
    assert "POINT_IN_TIME_GEO_OUTCOME_RELATION_MISSING" not in sql


def test_listing_property_valuation_view_sql_contract() -> None:
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    body = sql.split(
        "CREATE OR REPLACE VIEW model_ready.listing_property_valuation_view AS", 1
    )[1].split("$listing_property_view$", 1)[0]
    assert "'listing-property-valuation-view-v2'::text AS view_version" in body
    assert "NULL::double precision AS data_quality_score" in body
    assert "NULL::double precision AS confidence" in body
    assert "1.0::double precision AS data_quality_score" not in body
    assert "1.0::double precision AS confidence" not in body
    assert "license_id = 'government-open-data-license-v1'" in body
    assert "ingestion_status = 'SUCCEEDED'" in body


def test_supported_geo_contracts_are_active_only_after_views_are_declared() -> None:
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")
    registry_offset = sql.index("INSERT INTO model_ready.view_contracts")

    assert sql.index("CREATE OR REPLACE VIEW model_ready.candidate_site_view") < registry_offset
    assert sql.index("CREATE OR REPLACE VIEW model_ready.heatzone_training_view") < registry_offset
    for relation, version in (
        ("model_ready.candidate_site_view", "candidate-site-view-v2"),
        ("model_ready.heatzone_training_view", "heatzone-training-view-v2"),
    ):
        registry_entry = sql[registry_offset:]
        assert f"'{relation}'" in registry_entry
        assert f"'{version}'" in registry_entry
        assert "'ACTIVE'" in registry_entry
        assert "TRUE" in registry_entry


def test_geo_model_specs_match_the_sql_contract_versions_and_labels() -> None:
    sitescore = MODEL_SPECS["sitescore"]
    heatzone = MODEL_SPECS["heatzone"]

    assert sitescore.relation == "model_ready.candidate_site_view"
    assert sitescore.expected_view_version == "candidate-site-view-v2"
    assert sitescore.label_column == "realized_90d_net_revenue"
    assert sitescore.temporal_column == "opened_on"
    assert sitescore.minimum_rows == 200

    assert heatzone.relation == "model_ready.heatzone_training_view"
    assert heatzone.expected_view_version == "heatzone-training-view-v2"
    assert heatzone.label_column == "realized_28d_cell_net_revenue"
    assert heatzone.temporal_column == "origin_date"
    assert heatzone.minimum_rows == 200


def test_dbt_views_do_not_coalesce_confidence_to_fake_perfect() -> None:
    dbt_dir = Path("pipelines/dbt/models/model_ready")
    candidate_sql = (dbt_dir / "candidate_site_view.sql").read_text(encoding="utf-8")
    geo_grid_sql = (dbt_dir / "geo_grid_view.sql").read_text(encoding="utf-8")

    # candidate_site_view uses explicit CASE WHEN checking both components
    assert "then least(listings.confidence, address_locations.geocode_confidence)" in candidate_sql
    assert "else null" in candidate_sql
    assert "as confidence" in candidate_sql
    assert "coalesce(listings.confidence, 1.0)" not in candidate_sql
    assert "coalesce(address_locations.geocode_confidence, 1.0)" not in candidate_sql

    # geo_grid_view uses explicit CASE WHEN checking both components
    assert "then least(poi_counts.poi_confidence, competitor_counts.competitor_confidence)" in geo_grid_sql
    assert "else null" in geo_grid_sql
    assert "as confidence" in geo_grid_sql
    assert "coalesce(poi_counts.poi_confidence, 1.0)" not in geo_grid_sql
    assert "coalesce(competitor_counts.competitor_confidence, 1.0)" not in geo_grid_sql


def test_postgresql_model_ready_views_propagate_null_confidence() -> None:
    sql = MODEL_READY_SQL_PATH.read_text(encoding="utf-8")

    candidate_body = _view_body(
        sql,
        "model_ready.candidate_site_view",
        "CREATE OR REPLACE VIEW model_ready.heatzone_training_view",
    )
    assert "least(coalesce(geocode_confidence, 0.0), 1.0)" not in candidate_body
    assert (
        "WHEN geocode_confidence IS NOT NULL THEN least(geocode_confidence, 1.0)::double precision"
        in candidate_body
    )
    assert "ELSE NULL" in candidate_body

    heatzone_body = _view_body(
        sql,
        "model_ready.heatzone_training_view",
        "DO $official_outcome_view$",
    )
    assert "least(coalesce(average_geocode_confidence, 0.0), 1.0)" not in heatzone_body
    assert (
        "WHEN average_geocode_confidence IS NOT NULL THEN least(average_geocode_confidence, 1.0)::double precision"
        in heatzone_body
    )
    assert "ELSE NULL" in heatzone_body


class LiteralAuditEntry(NamedTuple):
    source_layer: str
    view_name: str
    column_name: str
    classification: str
    nullable: bool
    rationale: str


AUDITED_LITERALS: list[LiteralAuditEntry] = [
    # DBT views
    LiteralAuditEntry("dbt", "candidate_site_view", "confidence", "Measurement", True, "Empirical geocoding and listing quality measurement; NULL when absent."),
    LiteralAuditEntry("dbt", "candidate_site_view", "data_quality_score", "Derived Rule", False, "Rule derived from rent > 0 and geocode >= 0.5."),
    LiteralAuditEntry("dbt", "geo_grid_view", "confidence", "Measurement", True, "Empirical POI and competitor confidence measurement; NULL when absent."),
    LiteralAuditEntry("dbt", "geo_grid_view", "data_quality_score", "Derived Rule", False, "Rule derived from H3 index non-null presence."),
    LiteralAuditEntry("dbt", "forecast_training_view", "data_quality_score", "Derived Rule", False, "PIT observation time constraint rule."),
    LiteralAuditEntry("dbt", "store_machine_timeseries_view", "data_quality_score", "Derived Rule", False, "Both transaction and machine-cycle rows must be present, and the transaction aggregate must satisfy the feature snapshot bounds."),
    LiteralAuditEntry("dbt", "store_machine_timeseries_view", "available_minutes", "Physical Constant", False, "24 * 60 = 1440 minutes per day invariant."),
    LiteralAuditEntry("dbt", "intervention_panel_view", "data_quality_score", "Derived Rule", False, "Temporal observation window validity rule."),
    LiteralAuditEntry("dbt", "intervention_panel_view", "confidence", "Derived Rule", False, "ML-05 Evidence Ladder causal tier mapping."),
    LiteralAuditEntry("dbt", "intervention_panel_view", "treatment_intensity", "Derived Contract", False, "Baseline 1.0 multiplier for unscaled intervention."),
    LiteralAuditEntry("dbt", "intervention_panel_view", "eligibility_score", "Derived Rule", False, "Status tier mapping rule."),
    LiteralAuditEntry("dbt", "valuation_view", "data_quality_score", "Derived Rule", False, "Non-negative financial input verification rule."),
    LiteralAuditEntry("dbt", "valuation_view", "confidence", "Derived Contract", False, "Baseline 0.8 valuation confidence specification."),
    LiteralAuditEntry("dbt", "valuation_view", "forecast_confidence", "Derived Contract", False, "Baseline 0.8 forecast confidence specification."),
    LiteralAuditEntry("dbt", "network_plan_view", "data_quality_score", "Derived Rule", False, "Solver status optimal/feasible predicate rule."),
    LiteralAuditEntry("dbt", "network_plan_view", "confidence", "Derived Rule", False, "MIP/CP-SAT solver convergence confidence mapping."),
    LiteralAuditEntry("dbt", "network_plan_view", "risk_score", "Derived Rule", False, "Action risk level mapping rule."),
    LiteralAuditEntry("dbt", "brand_transfer_view", "data_quality_score", "Derived Rule", False, "The output score is 1.0 only when both brand identifiers are present in the source pair."),
    LiteralAuditEntry("dbt", "brand_transfer_view", "transfer_ratio", "Benchmark Constant", False, "Retail customer brand transfer baseline parameter."),
    LiteralAuditEntry("dbt", "ramp_curve_view", "data_quality_score", "Derived Rule", False, "The output score is 1.0 only for a stored entity whose effective_from is within the feature snapshot."),
    LiteralAuditEntry("dbt", "ramp_curve_view", "ramp_up_ratio", "Benchmark Constant", False, "6-month store ramp-up ratio benchmark baseline."),
    LiteralAuditEntry("dbt", "matched_control_view", "data_quality_score", "Derived Rule", False, "The output score is 1.0 only when both treated and control store identifiers are present."),
    LiteralAuditEntry("dbt", "matched_control_view", "match_score", "Benchmark Constant", False, "Synthetic matching similarity benchmark baseline."),
    # PostgreSQL product views
    LiteralAuditEntry("postgresql", "model_ready.forecast_store_days", "data_quality_score", "Derived Rule", False, "Full canonical lineage and ingestion completion audit rule."),
    LiteralAuditEntry("postgresql", "model_ready.forecast_training_view", "confidence", "Derived Contract", False, "The production view filters succeeded TWD transactions and requires canonical lineage and completed ingestion runs before the contract score is emitted."),
    LiteralAuditEntry("postgresql", "model_ready.candidate_site_view", "data_quality_score", "Derived Rule", False, "90-day prior/label partition completeness audit rule."),
    LiteralAuditEntry("postgresql", "model_ready.candidate_site_view", "confidence", "Measurement", True, "Empirical geocode confidence bounded by 1.0 max; NULL when unmeasured."),
    LiteralAuditEntry("postgresql", "model_ready.heatzone_training_view", "data_quality_score", "Derived Rule", False, "90-day prior and 28-day forward partition completeness audit rule."),
    LiteralAuditEntry("postgresql", "model_ready.heatzone_training_view", "confidence", "Measurement", True, "Empirical average geocode confidence bounded by 1.0 max; NULL when unmeasured."),
    LiteralAuditEntry("postgresql", "model_ready.listing_property_valuation_view", "data_quality_score", "Derived Contract", False, "Verified government open data (MOI/NTPC) deed transactions."),
    LiteralAuditEntry("postgresql", "model_ready.listing_property_valuation_view", "confidence", "Derived Contract", False, "Official government property sale deed registration contract."),
]


def test_all_1_0_literals_in_model_ready_views_are_classified_and_audited() -> None:
    dbt_dir = Path("pipelines/dbt/models/model_ready")
    sql_files = sorted(dbt_dir.glob("*.sql"))
    assert len(sql_files) == 10

    # Every dbt view has audited and classified literal usages
    audited_dbt_views = {entry.view_name for entry in AUDITED_LITERALS if entry.source_layer == "dbt"}
    assert {f.stem for f in sql_files} == audited_dbt_views

    # Check classification taxonomy
    valid_classes = {
        "Measurement",
        "Derived Rule",
        "Derived Contract",
        "Physical Constant",
        "Benchmark Constant",
    }
    for entry in AUDITED_LITERALS:
        assert entry.classification in valid_classes, f"Invalid class for {entry}"
        assert entry.rationale != "", f"Empty rationale for {entry}"

    # Verify measurement classification nullability invariants
    for entry in AUDITED_LITERALS:
        if entry.classification == "Measurement":
            assert entry.nullable is True, f"Measurement {entry.view_name}.{entry.column_name} must be nullable"
        else:
            assert entry.nullable is False, f"Non-measurement {entry.view_name}.{entry.column_name} should not be nullable"

    # The audit must be anchored to the SQL, rather than merely validating a
    # hand-maintained list.  Every 1.0 token is assigned to the output column
    # in the SELECT item that contains it, then matched to an audit entry.
    observed: Counter[tuple[str, str, str]] = Counter()
    for sql_path, source_layer in [
        *[(path, "dbt") for path in sql_files],
        (MODEL_READY_SQL_PATH, "postgresql"),
    ]:
        sql = sql_path.read_text(encoding="utf-8")
        for literal in re.finditer(r"\b1\.0\b", sql):
            item = _select_item_containing_literal(sql, literal.start())
            alias_match = re.search(r"\bas\s+([a-z_][a-z0-9_]*)\s*$", item, re.IGNORECASE | re.DOTALL)
            assert alias_match is not None, (
                f"Could not identify output alias for 1.0 in {sql_path}: {item.strip()}"
            )
            if source_layer == "dbt":
                view_name = sql_path.stem
            else:
                view_matches = list(
                    re.finditer(
                        r"CREATE\s+OR\s+REPLACE\s+VIEW\s+([a-z0-9_.]+)\s+AS",
                        sql[: literal.start()],
                        re.IGNORECASE,
                    )
                )
                assert view_matches, f"Could not identify PostgreSQL view for {literal.group()}"
                view_name = view_matches[-1].group(1)
            observed[(source_layer, view_name, alias_match.group(1).lower())] += 1

    audited = Counter(
        (entry.source_layer, entry.view_name, entry.column_name)
        for entry in AUDITED_LITERALS
    )
    assert observed, "The SQL corpus must contain audited 1.0 literals"
    for key, count in observed.items():
        assert audited[key] >= count, (
            f"SQL literal coverage is missing for {key}: observed {count}, "
            f"audited {audited[key]}"
        )


def _select_item_containing_literal(sql: str, literal_offset: int) -> str:
    """Return the top-level SELECT item containing a numeric literal."""
    lowered = sql.lower()
    select_start = lowered.rfind("select", 0, literal_offset)
    assert select_start >= 0, "A literal must occur inside a SELECT list"

    depth = 0
    quote: str | None = None
    item_start = select_start + len("select")
    item_end: int | None = None
    index = item_start
    while index < len(sql):
        char = sql[index]
        if not quote and sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = len(sql) if newline < 0 else newline + 1
            continue
        if quote:
            if char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            if index < literal_offset:
                item_start = index + 1
            elif item_end is None:
                item_end = index
                break
        elif depth == 0 and lowered.startswith("from", index):
            boundary = index + len("from")
            if (index == 0 or not (lowered[index - 1].isalnum() or lowered[index - 1] == "_")) and (
                boundary == len(lowered) or not (lowered[boundary].isalnum() or lowered[boundary] == "_")
            ):
                item_end = index
                break
        index += 1

    assert item_end is not None, "Could not find SELECT item boundary"
    assert item_start <= literal_offset <= item_end
    return sql[item_start:item_end]


def test_dbt_schema_yaml_defines_all_models_and_nullable_confidence() -> None:
    schema_file = Path("pipelines/dbt/models/model_ready/schema.yml")
    assert schema_file.exists()
    content = yaml.safe_load(schema_file.read_text(encoding="utf-8"))

    models = {m["name"]: m for m in content["models"]}
    assert len(models) == 10

    def column(model_name: str, column_name: str) -> dict[str, object]:
        return next(c for c in models[model_name]["columns"] if c["name"] == column_name)

    def assert_nullable(model_name: str, column_name: str) -> None:
        tests = column(model_name, column_name).get("tests", [])
        assert "not_null" not in tests, f"{model_name}.{column_name} must remain nullable"

    for model_name in (
        "candidate_site_view",
        "geo_grid_view",
        "store_machine_timeseries_view",
        "brand_transfer_view",
        "ramp_curve_view",
        "matched_control_view",
    ):
        assert_nullable(model_name, "confidence")

    for model_name, column_name in (
        ("candidate_site_view", "is_training_eligible"),
        ("candidate_site_view", "is_scoring_eligible"),
        ("network_plan_view", "entity_id"),
        ("network_plan_view", "planning_entity_id"),
    ):
        assert_nullable(model_name, column_name)


def test_dbt_nullable_contracts_and_derived_quality_rules_match_sql() -> None:
    dbt_dir = Path("pipelines/dbt/models/model_ready")
    forecast = (dbt_dir / "forecast_training_view.sql").read_text(encoding="utf-8")
    assert "and transaction_status = 'succeeded'" in forecast
    assert "null::numeric as confidence" in forecast

    store_machine = (dbt_dir / "store_machine_timeseries_view.sql").read_text(encoding="utf-8")
    assert "t.store_id is not null" in store_machine
    assert "c.store_id is not null" in store_machine
    assert "null::numeric as confidence" in store_machine

    for view_name, identifiers in (
        ("brand_transfer_view", ("source_brand_id", "target_brand_id")),
        ("ramp_curve_view", ("store_id", "effective_from")),
        ("matched_control_view", ("treated_store_id", "control_store_id")),
    ):
        sql = (dbt_dir / f"{view_name}.sql").read_text(encoding="utf-8")
        assert "then 1.0" in sql
        assert "null::numeric as confidence" in sql
        for identifier in identifiers:
            assert identifier in sql


def test_resolved_model_ready_sql_exemptions_are_removed() -> None:
    exemptions = json.loads(
        Path("delivery_toolchain/governance/measurement_default_exemptions.json").read_text(
            encoding="utf-8"
        )
    )["exemptions"]
    assert not any(
        entry["field"].startswith("pipelines/dbt/models/model_ready/")
        for entry in exemptions
    )


def test_model_ready_field_lineage_doc_exists_and_covers_all_views() -> None:
    lineage_doc = Path("docs/data/MODEL_READY_FIELD_LINEAGE.md")
    assert lineage_doc.exists()
    content = lineage_doc.read_text(encoding="utf-8")

    expected_views = [
        "candidate_site_view",
        "geo_grid_view",
        "forecast_training_view",
        "store_machine_timeseries_view",
        "intervention_panel_view",
        "valuation_view",
        "network_plan_view",
        "brand_transfer_view",
        "ramp_curve_view",
        "matched_control_view",
        "listing_property_valuation_view",
    ]
    for view in expected_views:
        assert view in content
