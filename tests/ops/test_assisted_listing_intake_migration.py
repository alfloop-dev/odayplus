from __future__ import annotations

import hashlib
import json
import re

import pytest

from modules.listing.domain.models import CandidateSiteDraft
from product_ops.migrations.assisted_listing_intake.migrate import IntakeMigrator, ensure_uuid
from shared.domain.models import AddressLocation, CandidateSite, Listing

# Mark all tests as requiring a live PostgreSQL 16 server
pytestmark = pytest.mark.requires_live_env


@pytest.fixture(scope="module")
def migration_pg_server(tmp_path_factory):
    """Always mint a local cluster; never use an application/environment DSN."""
    import pgserver
    import psycopg

    from tests.conftest import IntakePgServer, _install_pgcrypto_stub

    _install_pgcrypto_stub(pgserver)
    directory = tmp_path_factory.mktemp("migration-input-pg")
    server = pgserver.get_server(directory)
    host = re.search(r"host=([^&]+)", server.get_uri()).group(1)
    try:
        yield IntakePgServer(psycopg=psycopg, admin_params={"host": host, "dbname": "postgres", "user": "postgres"})
    finally:
        server.cleanup()


@pytest.fixture
def intake_blank_db(migration_pg_server):
    from tests.conftest import IntakeDatabase

    name = migration_pg_server.create_database()
    try:
        yield IntakeDatabase(server=migration_pg_server, dbname=name)
    finally:
        # A leaked connection fails cleanup instead of being terminated.
        with migration_pg_server.connect("postgres") as connection:
            connection.execute(f'DROP DATABASE "{name}"')


def synthetic_history(intake_id, raw=None):
    """Explicit synthetic source facts for positive fixtures, not runtime defaults."""
    raw = {"synthetic_intake": intake_id} if raw is None else raw
    return {
        "submittedBy": "10000000-0000-0000-0000-000000000001",
        "submittedAt": "2026-07-14T06:10:00Z", "intakeMethod": "URL", "stage": "READY",
        "version": 7, "rawSnapshot": raw,
        "rawObjectUri": f"odp-artifact://synthetic/{intake_id}",
        "rawSnapshotSha256": hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
        "capturedAt": "2026-07-14T06:11:00Z", "observedAt": "2026-07-14T06:11:00Z",
        "captureMethod": "SERVER_RETRIEVAL", "mediaType": "application/json", "objectGeneration": 123,
        "residencyMode": "TW_ONLY",
        "retentionClass": "STANDARD", "encryptionKeyRef": "kms://synthetic-key",
        "parserVersion": "1.4", "parserRunStatus": "SUCCEEDED",
    }


def mapped_id(conn, namespace, source_key, *, tenant="00000000-0000-0000-0000-000000000001",
              migration_ref="ODP-INTAKE-MIGRATION-001"):
    """Read the actual controlled receipt, never reimplement its ID rule."""
    rows = conn.execute("SELECT expected FROM workflow.reconciliation_findings "
        "WHERE tenant_id=%s AND migration_id=%s AND severity='INFO'", (tenant, migration_ref)).fetchall()
    targets = {entry["target_id"] for (proof,) in rows for entry in proof["mapping_manifest"]["entries"]
               if entry["namespace"] == namespace and entry["source_key"] == source_key}
    assert len(targets) == 1, (namespace, source_key)
    return targets.pop()


@pytest.fixture(name="conn")
def migration_connection(intake_blank_db):
    """Close the caller-owned connection before its database is dropped."""
    connection = intake_blank_db.connect()
    try:
        yield connection
    finally:
        connection.close()


def test_migration_schema_upgrade_and_rollback(conn) -> None:
    migrator = IntakeMigrator(conn)

    # 1. Apply schema and verify tables are created
    migrator.apply_schema()

    cur = conn.cursor()
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'intake'")
    tables = {r[0] for r in cur.fetchall()}
    assert "intakes" in tables
    assert "source_snapshots" in tables
    assert "parser_runs" in tables

    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'identity'")
    identity_tables = {r[0] for r in cur.fetchall()}
    assert "properties" in identity_tables
    assert "source_identity_edges" in identity_tables

    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'expansion'")
    expansion_tables = {r[0] for r in cur.fetchall()}
    assert "listings" in expansion_tables
    assert "listing_revisions" in expansion_tables
    assert "promotion_decisions" in expansion_tables

    # 2. Rollback schema and verify tables are dropped
    migrator.rollback_schema()
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'intake'")
    tables_after = {r[0] for r in cur.fetchall()}
    assert len(tables_after) == 0


def test_backfill_happy_path(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intakes = [
        {
            "id": "IN-2024",
            "tenantId": tenant_id,
            "sourceId": "SRC-591",
            "originalUrl": "https://591.com.tw/detail-2024.html",
            "canonicalUrl": "https://591.com.tw/detail-2024.html",
            **synthetic_history("IN-2024", {"html": "dummy raw data"}),
            "rawObjectUri": "odp-artifact://snapshots/snap-2024",
            "sourcePolicyState": "APPROVED_RETRIEVAL",
            "stage": "READY",
            "heatZoneId": ensure_uuid("HZ-01"),
            "correlationId": "corr-2024",
            "submittedAt": "2026-07-14T06:10:00Z",
            "rawSnapshot": {"html": "dummy raw data"},
            "parsedFields": {"rent": 58000, "address": "台北市信義區松仁路 96 號 1F"},
            "matchResult": {
                "outcome": "NEW",
                "confidence": 1.0,
                "targetListingId": "L-2024",
            },
        }
    ]

    listing = Listing(
        listing_id="L-2024",
        source_listing_id="s591-2024",
        source_id="SRC-591",
        listing_status="new",
        rent_amount=58000.0,
        area_ping=18.0,
        floor="1F",
        snapshot_id="https://591.com.tw/detail-2024.html",
    )
    address = AddressLocation(
        address_id="ADDR-L-2024",
        raw_address="台北市信義區松仁路 96 號 1F",
        normalized_address="台北市信義區松仁路 96 號 1F",
        latitude=25.0330,
        longitude=121.5654,
        geocode_confidence=0.94,
    )
    candidate = CandidateSite(
        candidate_site_id="CS-1001",
        listing_id="L-2024",
        address_id="ADDR-L-2024",
        site_status="new",
    )
    candidate_draft = CandidateSiteDraft(
        listing=listing,
        address=address,
        candidate_site=candidate,
        heat_zone_id="HZ-01",
        status="CANDIDATE",
    )

    legacy_listings = [listing]
    legacy_candidates = [candidate_draft]

    res = migrator.backfill(
        legacy_intakes=legacy_intakes,
        legacy_listings=legacy_listings,
        legacy_candidates=legacy_candidates,
        tenant_id=tenant_id,
        parser_release=parser_provenance(artifact_uri="gs://parser-artifacts/v1.4.tar.gz"),
    )

    assert res["counts"]["intakes_processed"] == 1
    assert res["counts"]["listings_processed"] == 1
    assert res["counts"]["candidates_processed"] == 1
    assert res["counts"]["findings"] == 0

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))

    cur.execute("SELECT original_url, processing_state FROM intake.intakes")
    rows = cur.fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "https://591.com.tw/detail-2024.html"
    assert rows[0][1] == "READY"

    cur.execute("SELECT raw_object_uri FROM intake.source_snapshots")
    snaps = cur.fetchall()
    assert len(snaps) == 1
    assert snaps[0][0] == "odp-artifact://snapshots/snap-2024"

    cur.execute("SELECT decision_type, status FROM expansion.promotion_decisions")
    proms = cur.fetchall()
    assert len(proms) == 1
    assert proms[0][0] == "LEGACY_RECONCILED"
    assert proms[0][1] == "COMPLETED"

    verify_res = migrator.verify_shadow_comparison(tenant_id)
    assert verify_res["intake_count"] == 1
    assert verify_res["listing_count"] == 1
    assert verify_res["candidate_count"] == 1
    assert verify_res["open_findings"] == 0
    assert verify_res["shadow_comparison_success"] is True


def test_b1_property_identity_preservation_and_geocodes(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    listing1 = Listing(listing_id="L-1", source_listing_id="s1", source_id="SRC-591", rent_amount=30000.0, area_ping=18.0)
    addr1 = AddressLocation(address_id="A-1", normalized_address="台北市信義區松仁路 96 號 1F", latitude=25.0330, longitude=121.5654)
    cand1 = CandidateSite(candidate_site_id="CS-1", listing_id="L-1", address_id="A-1")
    draft1 = CandidateSiteDraft(listing=listing1, address=addr1, candidate_site=cand1)

    listing2 = Listing(listing_id="L-2", source_listing_id="s2", source_id="SRC-591", rent_amount=45000.0, area_ping=18.0)
    addr2 = AddressLocation(address_id="A-2", normalized_address="台北市大安區新生南路一段 100 號 2F", latitude=25.0400, longitude=121.5300)
    cand2 = CandidateSite(candidate_site_id="CS-2", listing_id="L-2", address_id="A-2")
    draft2 = CandidateSiteDraft(listing=listing2, address=addr2, candidate_site=cand2)

    migrator.backfill(
        legacy_intakes=[],
        legacy_listings=[listing1, listing2],
        legacy_candidates=[draft1, draft2],
        tenant_id=tenant_id,
    )

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT normalized_address, latitude, longitude FROM identity.properties")
    props = cur.fetchall()

    assert len(props) == 2
    addresses = {p[0] for p in props}
    assert "台北市信義區松仁路 96 號 1F" in addresses
    assert "台北市大安區新生南路一段 100 號 2F" in addresses

    lats = {float(p[1]) for p in props}
    assert 25.0330 in lats
    assert 25.0400 in lats


def test_b1_probe_null_coordinates_and_no_fabricated_identities(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    # Address with NO latitude or longitude
    listing = Listing(listing_id="L-NO-COORDS", source_listing_id="s-nocoords", source_id="SRC-591", rent_amount=30000.0, area_ping=18.0)
    addr = AddressLocation(address_id="A-NO-COORDS", normalized_address="台北市中山區南京東路三段 2 號", latitude=None, longitude=None)
    cand = CandidateSite(candidate_site_id="CS-NO-COORDS", listing_id="L-NO-COORDS", address_id="A-NO-COORDS")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    migrator.backfill(
        legacy_intakes=[],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
    )

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT normalized_address, latitude, longitude FROM identity.properties")
    props = cur.fetchall()

    assert len(props) == 1
    assert props[0][0] == "台北市中山區南京東路三段 2 號"
    assert props[0][1] is None
    assert props[0][2] is None

    for p in props:
        assert not p[0].startswith("UNKNOWN_ADDRESS_")
        assert not p[0].startswith("REDIRECTED_PROPERTY_")


def test_b2_month_and_source_partition_filtering(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intake = {
        "id": "IN-JULY",
        **synthetic_history("IN-JULY"),
        "originalUrl": "https://591.com.tw/detail-july.html",
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "submittedAt": "2026-07-14T00:00:00Z",
        "matchResult": {"targetListingId": "L-JULY"},
    }
    listing = Listing(listing_id="L-JULY", source_listing_id="s-july", source_id="SRC-591")
    addr = AddressLocation(address_id="A-JULY", normalized_address="台北市信義區松仁路 96 號 1F")
    cand = CandidateSite(candidate_site_id="CS-JULY", listing_id="L-JULY", address_id="A-JULY")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    res_1999 = migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
        month="1999-01",
    )
    assert res_1999["counts"]["intakes_processed"] == 0
    assert res_1999["counts"]["listings_processed"] == 0
    assert res_1999["counts"]["candidates_processed"] == 0

    res_broker = migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
        source_id="SRC-BROKER",
    )
    assert res_broker["counts"]["candidates_processed"] == 0
    assert res_broker["counts"]["findings"] == 0


def test_b3_shadow_comparison_count_and_checksum_proof(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intake = {
        "id": "IN-1",
        **synthetic_history("IN-1"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-1.html",
        "submittedAt": "2026-07-14T06:10:00Z",
        "matchResult": {"targetListingId": "L-1"},
    }
    listing = Listing(listing_id="L-1", source_listing_id="s1", source_id="SRC-591", rent_amount=30000.0, area_ping=18.0)
    addr = AddressLocation(address_id="A-1", normalized_address="台北市信義區松仁路 96 號 1F")
    cand = CandidateSite(candidate_site_id="CS-1", listing_id="L-1", address_id="A-1")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
    )

    verify_before = migrator.verify_shadow_comparison(tenant_id)
    assert verify_before["shadow_comparison_success"] is True

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("DELETE FROM expansion.candidate_sites WHERE tenant_id = %s", (tenant_id,))

    verify_after = migrator.verify_shadow_comparison(tenant_id)
    assert verify_after["shadow_comparison_success"] is False
    assert verify_after["blocking_findings"] >= 1


def test_b3_probe_shadow_proof_persistence_on_fresh_migrator(conn) -> None:
    migrator1 = IntakeMigrator(conn)
    migrator1.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intake = {
        "id": "IN-FRESH",
        **synthetic_history("IN-FRESH"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-fresh.html",
        "submittedAt": "2026-07-14T06:10:00Z",
        "matchResult": {"targetListingId": "L-FRESH"},
    }
    listing = Listing(listing_id="L-FRESH", source_listing_id="s-fresh", source_id="SRC-591", rent_amount=30000.0, area_ping=18.0)
    addr = AddressLocation(address_id="A-FRESH", normalized_address="台北市信義區松仁路 96 號 1F")
    cand = CandidateSite(candidate_site_id="CS-FRESH", listing_id="L-FRESH", address_id="A-FRESH")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    migrator1.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
    )

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("DELETE FROM expansion.candidate_sites WHERE tenant_id = %s", (tenant_id,))

    migrator2 = IntakeMigrator(conn)
    verify_res = migrator2.verify_shadow_comparison(tenant_id)

    assert verify_res["candidate_count"] == 0
    assert verify_res["shadow_comparison_success"] is False
    assert verify_res["blocking_findings"] >= 1


def test_b4_snapshot_provenance_and_policy_preservation(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intake = {
        "id": "IN-PROV",
        **synthetic_history("IN-PROV", {"html": "custom snapshot text"}),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-prov.html",
        "rawObjectUri": "gs://verified-bucket/snapshots/raw-100",
        "sourcePolicyState": "AUTH_REQUIRED",
        "rawSnapshot": {"html": "custom snapshot text"},
    }

    migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
        parser_release=parser_provenance(
            semantic_version="2.0", artifact_uri="gs://verified-parser-artifacts/v2.0.tar.gz", artifact_sha256="b" * 64,
        ),
    )

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT source_policy_state FROM intake.intakes WHERE intake_id = %s", (mapped_id(conn, "intake", "IN-PROV"),))
    assert cur.fetchone()[0] == "AUTH_REQUIRED"

    cur.execute("SELECT raw_object_uri, content_sha256 FROM intake.source_snapshots WHERE intake_id = %s", (mapped_id(conn, "intake", "IN-PROV"),))
    row = cur.fetchone()
    assert row[0] == "gs://verified-bucket/snapshots/raw-100"
    assert row[1] == hashlib.sha256(json.dumps({"html": "custom snapshot text"}, sort_keys=True).encode()).hexdigest()

    cur.execute("SELECT artifact_uri, artifact_sha256, validation_status FROM intake.parser_releases WHERE semantic_version = '2.0'")
    pr_row = cur.fetchone()
    assert pr_row[0] == "gs://verified-parser-artifacts/v2.0.tar.gz"
    assert pr_row[1] == "b" * 64
    assert pr_row[2] == "VALIDATED"


def test_b5_probe_no_synthetic_intake_creation(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intake = {
        "id": "IN-REAL",
        **synthetic_history("IN-REAL"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-real.html",
        "submittedAt": "2026-07-14T06:10:00Z",
    }

    listing = Listing(listing_id="L-NO-INTAKE", source_listing_id="s-nointake", source_id="SRC-591", rent_amount=30000.0, area_ping=18.0)
    addr = AddressLocation(address_id="A-NO-INTAKE", normalized_address="台北市信義區松仁路 96 號 1F")
    cand = CandidateSite(candidate_site_id="CS-NO-INTAKE", listing_id="L-NO-INTAKE", address_id="A-NO-INTAKE")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    res = migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
    )

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT COUNT(*) FROM intake.intakes")
    intake_count = cur.fetchone()[0]

    assert intake_count == 1
    assert res["counts"]["quarantined"] >= 1
    assert res["counts"]["findings"] >= 1


def test_major_b_probe_complete_table_scoped_rollback(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intake = {
        "id": "IN-ROLLBACK",
        **synthetic_history("IN-ROLLBACK", {"html": "test snapshot"}),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-rb.html",
        "submittedAt": "2026-07-14T06:10:00Z",
        "rawSnapshot": {"html": "test snapshot"},
        "parsedFields": {"rent": 40000, "address": "台北市信義區松仁路 96 號 1F"},
        "matchResult": {"targetListingId": "L-ROLLBACK", "outcome": "NEW"},
    }
    listing = Listing(listing_id="L-ROLLBACK", source_listing_id="s-rb", source_id="SRC-591", rent_amount=40000.0, area_ping=18.0)
    addr = AddressLocation(address_id="A-ROLLBACK", normalized_address="台北市信義區松仁路 96 號 1F")
    cand = CandidateSite(candidate_site_id="CS-ROLLBACK", listing_id="L-ROLLBACK", address_id="A-ROLLBACK")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
    )

    assert conn.execute("SELECT count(*) FROM expansion.listings").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites").fetchone()[0] == 1

    # Perform scoped rollback
    migrator.rollback_migration(isolated_copy=True, tenant_id=tenant_id)

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))

    state_tables = [
        "intake.intakes",
        "intake.source_snapshots",
        "intake.parser_runs",
        "intake.intake_stage_transitions",
        "identity.properties",
        "identity.source_identity_edges",
        "identity.match_cases",
        "identity.match_candidates",
        "identity.match_decisions",
        "expansion.listings",
        "expansion.listing_revisions",
        "expansion.listing_observations",
        "expansion.promotion_decisions",
        "expansion.candidate_sites",
        "workflow.outbox_events",
    ]

    for tbl in state_tables:
        cur.execute(f"SELECT COUNT(*) FROM {tbl} WHERE tenant_id = %s", (tenant_id,))
        count = cur.fetchone()[0]
        assert count == 0, f"Leftover records found in {tbl}: {count}"

    expected, actual = conn.execute("SELECT expected,actual FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()
    assert expected["mapping_manifest"]["entries"] and actual["rollback_disposition"] == "ROLLED_BACK"
    assert actual["rolled_back_at"]
    # Audit events are append-only/WORM and preserved per contract
    cur.execute("SELECT COUNT(*) FROM audit.audit_events WHERE tenant_id = %s", (tenant_id,))
    assert cur.fetchone()[0] >= 1


def test_backfill_dry_run_does_not_commit(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intakes = [
        {
            "id": "IN-2024",
            "tenantId": tenant_id,
            "sourceId": "SRC-591",
            "originalUrl": "https://591.com.tw/detail-2024.html",
            "canonicalUrl": "https://591.com.tw/detail-2024.html",
            **synthetic_history("IN-2024"),
            "stage": "READY",
        }
    ]

    res = migrator.backfill(
        legacy_intakes=legacy_intakes,
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
        dry_run=True,
    )

    assert res["counts"]["intakes_processed"] == 1
    assert res["dry_run"] is True

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT COUNT(*) FROM intake.intakes")
    assert cur.fetchone()[0] == 0


def test_backfill_resume_skips_existing(conn) -> None:
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intakes = [
        {
            "id": "IN-2024",
            "tenantId": tenant_id,
            "sourceId": "SRC-591",
            "originalUrl": "https://591.com.tw/detail-2024.html",
            "canonicalUrl": "https://591.com.tw/detail-2024.html",
            **synthetic_history("IN-2024"),
            "stage": "READY",
        }
    ]

    migrator.backfill(
        legacy_intakes=legacy_intakes,
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
    )

    res = migrator.backfill(
        legacy_intakes=legacy_intakes,
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
        resume=True,
    )

    assert res["counts"]["intakes_processed"] == 0
    assert res["counts"]["skipped_due_to_resume"] == 1


def test_blocker3_rollback_preserves_unrelated_tenant_data(conn) -> None:
    """Verify rollback safely preserves unrelated intakes and live audit events in the same tenant."""
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    # 1. Backfill migration data
    legacy_intake = {
        "id": "IN-MIG-1",
        **synthetic_history("IN-MIG-1"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-mig.html",
        "submittedAt": "2026-07-14T06:10:00Z",
    }
    migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
    )

    # 2. Insert unrelated live intake and unrelated live audit event
    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute(
        """
        INSERT INTO intake.intakes (
            intake_id, tenant_id, heat_zone_id, submitter_subject_id,
            intake_method, original_url, canonical_url, canonical_url_sha256,
            source_id, source_policy_state, processing_state, resolved_listing_id,
            correlation_id, version, submitted_at, last_transition_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, NOW(), NOW())
        """,
        (
            ensure_uuid("IN-LIVE-001"),
            tenant_id,
            ensure_uuid("HZ-01"),
            ensure_uuid("user-1"),
            "URL",
            "https://591.com.tw/live.html",
            "https://591.com.tw/live.html",
            "sha-live",
            "SRC-591",
            "APPROVED_RETRIEVAL",
            "READY",
            None,
            ensure_uuid("corr-live"),
        ),
    )
    cur.execute(
        """
        INSERT INTO audit.audit_events (
            audit_event_id, tenant_id, sequence_no, event_type, actor_subject_id,
            action, resource_type, resource_id, decision_id, result, correlation_id,
            event_sha256, occurred_at, retained_until
        ) VALUES (%s, %s, 999, 'LIVE_EVENT', %s, 'LIVE_ACTION', 'Intake', %s, NULL, 'SUCCEEDED', %s, 'sha-audit', NOW(), NOW())
        """,
        (
            ensure_uuid("AUDIT-LIVE-001"),
            tenant_id,
            ensure_uuid("actor-live"),
            ensure_uuid("IN-LIVE-001"),
            ensure_uuid("corr-live"),
        ),
    )
    conn.commit()

    # 3. Roll back migration
    deleted_count = migrator.rollback_migration(isolated_copy=True, tenant_id=tenant_id)
    assert deleted_count >= 1

    # 4. Verify unrelated intake and audit event survived
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT intake_id FROM intake.intakes WHERE tenant_id = %s", (tenant_id,))
    surviving_intakes = [r[0] for r in cur.fetchall()]
    assert len(surviving_intakes) == 1
    assert str(surviving_intakes[0]) == ensure_uuid("IN-LIVE-001")

    cur.execute("SELECT audit_event_id, event_type FROM audit.audit_events WHERE tenant_id = %s", (tenant_id,))
    surviving_audits = cur.fetchall()
    assert len(surviving_audits) == 1
    assert str(surviving_audits[0][0]) == ensure_uuid("AUDIT-LIVE-001")
    assert surviving_audits[0][1] == "LIVE_EVENT"


def test_blocker2_month_partitioning_no_fabricated_created_at_date(conn) -> None:
    """Candidate draft with no legacy intake/timestamp must trigger INVALID_SCOPE when filtering by month."""
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()

    tenant_id = "00000000-0000-0000-0000-000000000001"

    listing = Listing(listing_id="L-NO-TS", source_listing_id="s-nots", source_id="SRC-591")
    addr = AddressLocation(address_id="A-NO-TS", normalized_address="台北市信義區松仁路 96 號 1F")
    cand = CandidateSite(candidate_site_id="CS-NO-TS", listing_id="L-NO-TS", address_id="A-NO-TS")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    res = migrator.backfill(
        legacy_intakes=[],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
        month="2026-07",
    )

    assert res["counts"]["listings_processed"] == 0
    assert res["counts"]["candidates_processed"] == 0
    assert res["counts"]["quarantined"] >= 1
    assert res["counts"]["findings"] >= 1


def test_cli_subprocess_against_pg_fixture(intake_blank_db, tmp_path) -> None:
    """CLI execution end-to-end via subprocess against PostgreSQL DSN."""
    import json
    import subprocess
    import sys

    admin_params = dict(intake_blank_db.server.admin_params)
    admin_params["dbname"] = intake_blank_db.dbname
    dsn = " ".join(f"{k}={v}" for k, v in admin_params.items())
    tenant_id = "00000000-0000-0000-0000-000000000001"
    input_file = tmp_path / "input.json"
    input_file.write_text(
        json.dumps(
            {
                "legacy_intakes": [
                    {
                        "id": "IN-CLI-1",
                        **synthetic_history("IN-CLI-1"),
                        "tenantId": tenant_id,
                        "sourceId": "SRC-591",
                        "originalUrl": "https://591.com.tw/detail-cli.html",
                        "submittedAt": "2026-07-14T06:10:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # 1. Backfill dry-run CLI
    proc_dry = subprocess.run(
        [
            sys.executable,
            "-m",
            "product_ops.migrations.assisted_listing_intake.migrate",
            "--action",
            "backfill",
            "--tenant-id",
            tenant_id,
            "--db-dsn",
            dsn,
            "--input-file",
            str(input_file),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_dry.returncode == 0, f"CLI dry-run failed stderr: {proc_dry.stderr}"
    assert "dry_run" in proc_dry.stdout

    # 2. Partitioned backfill CLI with --month and --resume
    proc_bf = subprocess.run(
        [
            sys.executable,
            "-m",
            "product_ops.migrations.assisted_listing_intake.migrate",
            "--action",
            "backfill",
            "--tenant-id",
            tenant_id,
            "--source-id",
            "SRC-591",
            "--month",
            "2026-07",
            "--db-dsn",
            dsn,
            "--input-file",
            str(input_file),
            "--resume",
        ],
        capture_output=True,
        text=True,
    )
    assert proc_bf.returncode == 0, f"CLI backfill failed stderr: {proc_bf.stderr}"
    assert "intakes_processed" in proc_bf.stdout

    # 3. Verify CLI
    proc_ver = subprocess.run(
        [
            sys.executable,
            "-m",
            "product_ops.migrations.assisted_listing_intake.migrate",
            "--action",
            "verify",
            "--tenant-id",
            tenant_id,
            "--db-dsn",
            dsn,
        ],
        capture_output=True,
        text=True,
    )
    assert proc_ver.returncode == 0, f"CLI verify failed stderr: {proc_ver.stderr}"
    assert "shadow_comparison_success" in proc_ver.stdout

    # 4. Rollback CLI with --migration-ref
    proc_rb = subprocess.run(
        [
            sys.executable,
            "-m",
            "product_ops.migrations.assisted_listing_intake.migrate",
            "--action",
            "rollback",
            "--tenant-id",
            tenant_id,
            "--migration-ref",
            "ODP-INTAKE-MIGRATION-001",
            "--db-dsn",
            dsn,
        ],
        capture_output=True,
        text=True,
    )
    assert proc_rb.returncode == 2
    assert "live rollback uses the governed release owner" in proc_rb.stderr
    with intake_blank_db.connect() as original:
        assert original.execute("SELECT count(*) FROM intake.intakes").fetchone()[0] == 1
        assert original.execute("SELECT actual FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0].get("rollback_disposition") is None


def test_cli_fail_closed_without_database_target() -> None:
    """CLI must fail closed with exit code 1 if no database DSN or sqlite-path is specified."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if "DATABASE_URL" not in k and "ODAY_" not in k and "INTAKE_" not in k}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "product_ops.migrations.assisted_listing_intake.migrate",
            "--action",
            "backfill",
            "--tenant-id",
            "00000000-0000-0000-0000-000000000001",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode != 0
    assert "Error: No database connection target provided" in proc.stderr


def test_blocker2_rollback_scoped_to_migration_ref(conn) -> None:
    """Verify rollback of MIG-REF-B does not destroy intakes or identity created by MIG-REF-A."""
    migrator_a = IntakeMigrator(conn, migration_ref="MIG-REF-A")
    migrator_a.apply_schema()
    tenant_id = "00000000-0000-0000-0000-000000000001"

    legacy_intake_a = {
        "id": "IN-A-1",
        **synthetic_history("IN-A-1"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-a1.html",
        "submittedAt": "2026-07-14T06:10:00Z",
    }
    migrator_a.backfill(
        legacy_intakes=[legacy_intake_a],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
    )

    migrator_b = IntakeMigrator(conn, migration_ref="MIG-REF-B")
    legacy_intake_b = {
        "id": "IN-B-1",
        **synthetic_history("IN-B-1"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-b1.html",
        "submittedAt": "2026-07-14T06:10:00Z",
    }
    migrator_b.backfill(
        legacy_intakes=[legacy_intake_b],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
    )

    # Roll back only MIG-REF-B
    migrator_b.rollback_migration(isolated_copy=True, migration_ref="MIG-REF-B", tenant_id=tenant_id)

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT intake_id FROM intake.intakes WHERE tenant_id = %s", (tenant_id,))
    surviving_intakes = [str(r[0]) for r in cur.fetchall()]

    assert len(surviving_intakes) == 1
    assert surviving_intakes[0] == mapped_id(conn, "intake", "IN-A-1", migration_ref="MIG-REF-A")


def test_blocker3_rollback_preserves_live_outbox_and_orphan_properties(conn) -> None:
    """Verify rollback preserves pre-existing CandidateSitePromoted outbox events and orphan properties."""
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()
    tenant_id = "00000000-0000-0000-0000-000000000001"

    cur = conn.cursor()
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))

    # Insert pre-existing property (PROP-LIVE) with no listing
    prop_live_id = ensure_uuid("PROP-LIVE")
    cur.execute(
        """
        INSERT INTO identity.properties (
            property_id, tenant_id, normalized_address, address_fingerprint, status, version
        ) VALUES (%s, %s, '台北市信義區松仁路 1 號', 'sha-live-prop', 'ACTIVE', 1)
        """,
        (prop_live_id, tenant_id),
    )

    # Insert pre-existing runtime outbox event (OB-LIVE)
    ob_live_id = ensure_uuid("OB-LIVE")
    cur.execute(
        """
        INSERT INTO workflow.outbox_events (
            outbox_event_id, tenant_id, event_id, event_type, event_version,
            aggregate_type, aggregate_id, aggregate_version, partition_key,
            payload, correlation_id, occurred_at, retention_until
        ) VALUES (%s, %s, %s, 'CandidateSitePromoted', 1, 'CandidateSite', %s, 1, %s, %s, %s, NOW(), NOW())
        """,
        (ob_live_id, tenant_id, ensure_uuid("evt-live"), ensure_uuid("CS-LIVE"), tenant_id,
         json.dumps({"candidate_site_id": ensure_uuid("CS-LIVE"), "status": "CANDIDATE"}), ensure_uuid("corr-live")),
    )
    conn.commit()

    # Backfill migration candidate
    listing = Listing(listing_id="L-MIG", source_listing_id="s-mig", source_id="SRC-591", rent_amount=30000.0, area_ping=18.0)
    addr = AddressLocation(address_id="A-MIG", normalized_address="台北市信義區松仁路 96 號 1F")
    cand = CandidateSite(candidate_site_id="CS-MIG", listing_id="L-MIG", address_id="A-MIG")
    draft = CandidateSiteDraft(listing=listing, address=addr, candidate_site=cand)

    legacy_intake = {
        "id": "IN-MIG",
        **synthetic_history("IN-MIG"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-mig.html",
        "submittedAt": "2026-07-14T06:10:00Z",
        "matchResult": {"targetListingId": "L-MIG", "outcome": "NEW"},
    }

    migrator.backfill(
        legacy_intakes=[legacy_intake],
        legacy_listings=[listing],
        legacy_candidates=[draft],
        tenant_id=tenant_id,
    )

    assert conn.execute("SELECT count(*) FROM expansion.listings").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites").fetchone()[0] == 1

    # Roll back migration
    migrator.rollback_migration(isolated_copy=True, tenant_id=tenant_id)

    # Assert live property and outbox event survived
    cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    cur.execute("SELECT property_id FROM identity.properties WHERE tenant_id = %s", (tenant_id,))
    surviving_props = [str(r[0]) for r in cur.fetchall()]
    assert len(surviving_props) == 1
    assert surviving_props[0] == prop_live_id

    cur.execute("SELECT outbox_event_id FROM workflow.outbox_events WHERE tenant_id = %s", (tenant_id,))
    surviving_outbox = [str(r[0]) for r in cur.fetchall()]
    assert len(surviving_outbox) == 1
    assert surviving_outbox[0] == ob_live_id


def test_blocker4_resume_then_verify_cutover_path(conn) -> None:
    """Verify interrupt -> resume -> verify cutover path yields shadow_comparison_success=True with 0 findings."""
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()
    tenant_id = "00000000-0000-0000-0000-000000000001"

    in1 = {
        "id": "IN-R1",
        **synthetic_history("IN-R1"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-r1.html",
        "submittedAt": "2026-07-14T06:10:00Z",
    }
    in2 = {
        "id": "IN-R2",
        **synthetic_history("IN-R2"),
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-r2.html",
        "submittedAt": "2026-07-14T06:10:00Z",
    }

    # Pass 1: backfill IN-R1
    migrator.backfill(
        legacy_intakes=[in1],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
    )

    # Pass 2: resume backfill with [IN-R1, IN-R2]
    res_resume = migrator.backfill(
        legacy_intakes=[in1, in2],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
        resume=True,
    )
    assert res_resume["counts"]["skipped_due_to_resume"] == 1
    assert res_resume["counts"]["intakes_processed"] == 1

    # Fresh migrator instance verifies shadow comparison against persisted proof
    fresh_migrator = IntakeMigrator(conn)
    verify_res = fresh_migrator.verify_shadow_comparison(tenant_id)

    assert verify_res["intake_count"] == 2
    assert verify_res["blocking_findings"] == 0
    assert verify_res["shadow_comparison_success"] is True


def test_major_c_multi_partition_checksum_and_preexisting_tenant_rows(conn) -> None:
    """Verify multi-partition backfill verifies checksums for every partition correctly."""
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()
    tenant_id = "00000000-0000-0000-0000-000000000001"

    in_jan = {
        "id": "IN-JAN",
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-jan.html",
        **synthetic_history("IN-JAN"),
        "submittedAt": "2026-01-15T06:10:00Z",
    }
    in_feb = {
        "id": "IN-FEB",
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-feb.html",
        **synthetic_history("IN-FEB"),
        "submittedAt": "2026-02-15T06:10:00Z",
    }

    # Partition 1: Jan 2026
    migrator.backfill(
        legacy_intakes=[in_jan],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
        month="2026-01",
    )

    # Partition 2: Feb 2026
    migrator.backfill(
        legacy_intakes=[in_feb],
        legacy_listings=[],
        legacy_candidates=[],
        tenant_id=tenant_id,
        month="2026-02",
    )

    verify_res = migrator.verify_shadow_comparison(tenant_id)
    assert verify_res["intake_count"] == 2
    assert verify_res["blocking_findings"] == 0
    assert verify_res["shadow_comparison_success"] is True


def test_blocker1_multi_partition_listings_and_candidates(conn) -> None:
    """BLOCKER 1 regression: two-month partitioned cutover with listings AND candidates.

    Reviewer scenario (ai-activity-log.jsonl 2026-07-21T02:30:15Z):
    - Run backfill for month 2026-01 with 1 intake + 1 listing + 1 candidate.
    - Run backfill for month 2026-02 with 1 intake + 1 listing + 1 candidate.
    - Create a fresh migrator (simulates 'verify from a fresh migrator').
    - verify_shadow_comparison must return shadow_comparison_success=True with 0 blocking findings.

    Before the fix, verify_shadow_comparison built each partition's listing actuals from
    the whole-tenant listing set filtered only by source_id (no month). With two partitions
    (both source SRC-591), each partition saw all 2 listings, producing COUNT_MISMATCH
    (expected 1, got 2) x2 and CHECKSUM_MISMATCH x2 per entity type = 8 BLOCKING findings.
    """
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()
    tenant_id = "00000000-0000-0000-0000-000000000001"

    # January partition: intake IN-JAN, listing L-JAN, candidate CS-JAN
    in_jan = {
        "id": "IN-JAN",
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-jan.html",
        **synthetic_history("IN-JAN"),
        "submittedAt": "2026-01-15T06:10:00Z",
        "matchResult": {"outcome": "NEW", "confidence": 1.0, "targetListingId": "L-JAN"},
    }
    lst_jan = Listing(
        listing_id="L-JAN",
        source_listing_id="src-jan",
        source_id="SRC-591",
        listing_status="new",
        rent_amount=30000.0,
        snapshot_id="https://591.com.tw/detail-jan.html",
     area_ping=18.0)
    addr_jan = AddressLocation(
        address_id="ADDR-JAN",
        raw_address="台北市信義區松仁路 10 號 1F",
        normalized_address="台北市信義區松仁路 10 號 1F",
        latitude=25.0330,
        longitude=121.5654,
    )
    cand_jan = CandidateSite(
        candidate_site_id="CS-JAN",
        listing_id="L-JAN",
        address_id="ADDR-JAN",
        site_status="new",
    )
    draft_jan = CandidateSiteDraft(
        listing=lst_jan,
        address=addr_jan,
        candidate_site=cand_jan,
        heat_zone_id="HZ-JAN",
        status="CANDIDATE",
    )

    # February partition: intake IN-FEB, listing L-FEB, candidate CS-FEB
    in_feb = {
        "id": "IN-FEB",
        "tenantId": tenant_id,
        "sourceId": "SRC-591",
        "originalUrl": "https://591.com.tw/detail-feb.html",
        **synthetic_history("IN-FEB"),
        "submittedAt": "2026-02-15T06:10:00Z",
        "matchResult": {"outcome": "NEW", "confidence": 1.0, "targetListingId": "L-FEB"},
    }
    lst_feb = Listing(
        listing_id="L-FEB",
        source_listing_id="src-feb",
        source_id="SRC-591",
        listing_status="new",
        rent_amount=35000.0,
        snapshot_id="https://591.com.tw/detail-feb.html",
     area_ping=18.0)
    addr_feb = AddressLocation(
        address_id="ADDR-FEB",
        raw_address="台北市大安區新生南路一段 20 號 2F",
        normalized_address="台北市大安區新生南路一段 20 號 2F",
        latitude=25.0400,
        longitude=121.5300,
    )
    cand_feb = CandidateSite(
        candidate_site_id="CS-FEB",
        listing_id="L-FEB",
        address_id="ADDR-FEB",
        site_status="new",
    )
    draft_feb = CandidateSiteDraft(
        listing=lst_feb,
        address=addr_feb,
        candidate_site=cand_feb,
        heat_zone_id="HZ-FEB",
        status="CANDIDATE",
    )

    # Partition 1: backfill January (runbook 3.2 run #1)
    r1 = migrator.backfill(
        legacy_intakes=[in_jan],
        legacy_listings=[lst_jan],
        legacy_candidates=[draft_jan],
        tenant_id=tenant_id,
        month="2026-01",
    )
    assert r1["counts"]["intakes_processed"] == 1
    assert r1["counts"]["listings_processed"] == 1
    assert r1["counts"]["candidates_processed"] == 1

    # Partition 2: backfill February (runbook 3.2 run #2)
    r2 = migrator.backfill(
        legacy_intakes=[in_feb],
        legacy_listings=[lst_feb],
        legacy_candidates=[draft_feb],
        tenant_id=tenant_id,
        month="2026-02",
    )
    assert r2["counts"]["intakes_processed"] == 1
    assert r2["counts"]["listings_processed"] == 1
    assert r2["counts"]["candidates_processed"] == 1

    # Simulate 'fresh migrator' — new instance without in-memory state, reads proofs from DB
    fresh_migrator = IntakeMigrator(conn)

    verify_res = fresh_migrator.verify_shadow_comparison(tenant_id)

    # Must be 0 blocking findings and shadow_comparison_success=True
    assert verify_res["blocking_findings"] == 0, (
        f"Expected 0 blocking findings but got {verify_res['blocking_findings']}. "
        f"Full result: {verify_res}"
    )
    assert verify_res["shadow_comparison_success"] is True
    assert verify_res["intake_count"] == 2
    assert verify_res["listing_count"] == 2
    assert verify_res["candidate_count"] == 2


def migration_input(bridge=False):
    tenant = "00000000-0000-0000-0000-000000000001"
    row = {
        "id": "IN-INPUT", "tenantId": tenant, **synthetic_history("IN-INPUT"),
        "originalUrl": "https://591.com.tw/input?tracking=synthetic",
        "canonicalUrl": "https://591.com.tw/input", "sourceId": "SRC-591",
        "sourcePolicyState": "AUTH_REQUIRED", "intakeMethod": "MANUAL",
        "stage": "NEEDS_REVIEW", "submitter": "Synthetic display label (not an ID)",
        "parsedFields": {"rent": 12345}, "normalizedFields": {"rent": 12345}, "matchResult": {"outcome": "NEW", "confidence": 0.5},
        "heatZoneId": ensure_uuid("synthetic-zone"), "brandId": ensure_uuid("synthetic-brand"),
        "regionId": ensure_uuid("synthetic-region"), "assignedAreaId": ensure_uuid("synthetic-area"),
    }
    if not bridge:
        return row
    names = {
        "id": "intake_id", "stage": "state", "originalUrl": "original_url",
        "canonicalUrl": "canonical_url", "sourceId": "source_id", "submittedBy": "submitted_by",
        "submittedAt": "submitted_at", "intakeMethod": "intake_method", "version": "version",
        "sourcePolicyState": "policy_state",
    }
    return {
        **{snake: row[camel] for camel, snake in names.items()},
        "scope": {"tenant_id": tenant, "heat_zone_id": row["heatZoneId"],
                  "brand_id": row["brandId"], "region_id": row["regionId"], "assigned_area_id": row["assignedAreaId"]},
        "operator_presentation": row,
    }


def parser_provenance(**overrides):
    return {
        "source_id": "SRC-591", "package_name": "synthetic-parser", "input_schema_version": "synthetic-input-v2",
        "output_schema_version": "synthetic-output-v3", "test_corpus_version": "synthetic-corpus-v4",
        "semantic_version": "1.4", "artifact_uri": "gs://synthetic-parser/1.4.tar.gz",
        "artifact_sha256": "c" * 64, "validation_status": "VALIDATED", **overrides,
    }


def test_legacy_bridge_field_and_evidence_parity(conn):
    """Compare actual SQL fields/evidence, not only the existing ID proof."""
    tenant = migration_input()["tenantId"]
    snapshots = []
    for bridge in (False, True):
        migrator = IntakeMigrator(conn, migration_ref=f"synthetic-parity-{bridge}")
        result = migrator.backfill([migration_input(bridge)], [], [], tenant_id=tenant, parser_release=parser_provenance())
        assert result["counts"]["intakes_processed"] == 1
        assert result["counts"]["findings"] == 0
        cur = conn.cursor()
        cur.execute("SELECT submitter_subject_id, submitted_at, intake_method, processing_state, source_id, source_policy_state, original_url, canonical_url, version, heat_zone_id FROM intake.intakes")
        intake_row = cur.fetchone()
        assert str(intake_row[0]) == synthetic_history("IN-INPUT")["submittedBy"]
        assert intake_row[1].isoformat() == "2026-07-14T06:10:00+00:00"
        assert intake_row[2:9] == ("MANUAL", "NEEDS_REVIEW", "SRC-591", "AUTH_REQUIRED", "https://591.com.tw/input?tracking=synthetic", "https://591.com.tw/input", 1)
        assert str(intake_row[9]) == ensure_uuid("synthetic-zone")
        cur.execute("SELECT brand_id, region_id, assigned_area_id FROM intake.intakes")
        assert tuple(str(value) for value in cur.fetchone()) == tuple(ensure_uuid("synthetic-" + name) for name in ("brand", "region", "area"))
        cur.execute("SELECT raw_object_uri, content_sha256, byte_length, captured_at, observed_at, capture_method, media_type, retention_class, encryption_key_ref FROM intake.source_snapshots")
        snapshot_row = cur.fetchone()
        assert snapshot_row[:2] == ("odp-artifact://synthetic/IN-INPUT", synthetic_history("IN-INPUT")["rawSnapshotSha256"])
        assert snapshot_row[2] == len(json.dumps({"synthetic_intake": "IN-INPUT"}).encode())
        assert snapshot_row[3].isoformat() == "2026-07-14T06:11:00+00:00"
        assert snapshot_row[5:] == ("SERVER_RETRIEVAL", "application/json", "STANDARD", "kms://synthetic-key")
        cur.execute("SELECT object_generation, residency_mode FROM intake.source_snapshots")
        assert cur.fetchone() == (123, "TW_ONLY")
        cur.execute("SELECT input_schema_version, output_schema_version, test_corpus_version FROM intake.parser_releases")
        assert cur.fetchone() == ("synthetic-input-v2", "synthetic-output-v3", "synthetic-corpus-v4")
        cur.execute("SELECT status, parsed_payload, normalized_payload FROM intake.parser_runs")
        parser_row = cur.fetchone()
        assert parser_row == ("SUCCEEDED", {"rent": 12345}, {"rent": 12345})
        cur.execute("SELECT reason_text, resulting_version, service_principal, occurred_at FROM intake.intake_stage_transitions")
        transition = cur.fetchone()
        history = json.loads(transition[0])["source_history"]
        assert history["version"] == 7
        assert history["submittedAt"] == "2026-07-14T06:10:00Z"
        assert transition[1:3] == (1, "migration_worker")
        assert transition[3] > intake_row[1]
        cur.execute("SELECT status FROM identity.match_cases")
        assert cur.fetchone() == ("PENDING_REVIEW",)
        cur.execute("SELECT count(*) FROM identity.match_decisions")
        assert cur.fetchone()[0] == 0
        fresh = IntakeMigrator(conn, migration_ref=migrator.migration_ref).verify_shadow_comparison(tenant)
        assert fresh["blocking_findings"] == 0
        assert fresh["shadow_comparison_success"] is True
        assert fresh["proof_scope"] == "counts_and_ids_only_not_field_or_evidence_parity"
        snapshots.append((intake_row, snapshot_row, parser_row, history))
        migrator.rollback_migration(isolated_copy=True, tenant_id=tenant)
    assert snapshots[0] == snapshots[1]


@pytest.mark.parametrize("field,value,kind", [
    ("id", "different-id", "STATE_MAPPING_CONFLICT"),
    ("tenantId", "00000000-0000-0000-0000-000000000002", "INVALID_SCOPE"),
    ("stage", "READY", "STATE_MAPPING_CONFLICT"),
    ("submittedBy", "10000000-0000-0000-0000-000000000002", "STATE_MAPPING_CONFLICT"),
    ("submittedAt", "2026-08-01T00:00:00Z", "STATE_MAPPING_CONFLICT"),
    ("intakeMethod", "URL", "STATE_MAPPING_CONFLICT"),
    ("version", 9, "STATE_MAPPING_CONFLICT"),
    ("originalUrl", "https://591.com.tw/other", "STATE_MAPPING_CONFLICT"),
    ("canonicalUrl", "https://591.com.tw/other", "STATE_MAPPING_CONFLICT"),
    ("sourceId", "SRC-BROKER", "STATE_MAPPING_CONFLICT"),
    ("sourcePolicyState", "APPROVED_RETRIEVAL", "STATE_MAPPING_CONFLICT"),
])
def test_bridge_conflicting_authoritative_aliases_are_findings(conn, field, value, kind):
    row = migration_input(True)
    row["operator_presentation"][field] = value
    tenant = row["scope"]["tenant_id"]
    result = IntakeMigrator(conn).backfill([row], [], [], tenant_id=tenant)
    assert result["counts"]["intakes_quarantined"] == 1
    cur = conn.cursor()
    for table in ("intake.intakes", "intake.source_snapshots", "intake.parser_runs", "identity.match_decisions"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    cur.execute("SELECT finding_type FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [(kind,)]
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


@pytest.mark.parametrize("field,value", [
    ("submittedAt", None), ("submittedAt", "not-a-date"), ("submittedAt", "2026-07-14T06:10:00"),
    ("submittedBy", None), ("submittedBy", "Display Name"),
    ("intakeMethod", None), ("intakeMethod", "BATCH_ASSISTED_ENTRY"),
    ("stage", None), ("stage", "COMPLETED"), ("version", 0), ("version", "7"),
    ("tenantId", None), ("tenantId", "tenant-a"), ("sourceId", None), ("sourceId", "SRC-UNKNOWN"),
])
def test_missing_or_invalid_history_never_invents_facts(conn, field, value):
    row = migration_input()
    tenant = row["tenantId"]
    row[field] = value
    row["submitter"] = "Looks like a person"
    row["firstSeenAt"] = "2026-07-14T06:10:00Z"  # Not a submission timestamp.
    result = IntakeMigrator(conn).backfill([row], [], [], tenant_id=tenant)
    assert result["counts"]["intakes_received"] == 1
    assert result["counts"]["intakes_processed"] == 0
    assert result["counts"]["intakes_quarantined"] == 1
    cur = conn.cursor()
    for table in ("intake.intakes", "intake.intake_stage_transitions", "intake.source_snapshots", "intake.parser_runs"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchone()[0] >= 1


@pytest.mark.parametrize("scope", [None, [], {"tenant_id": "wrong-tenant"}, {}, {"tenant_id": "00000000-0000-0000-0000-000000000001", "heat_zone_id": "bad-zone"}])
def test_bridge_invalid_scope_cannot_fall_back_to_presentation(conn, scope):
    row = migration_input(True)
    row["scope"] = scope
    tenant = row["operator_presentation"]["tenantId"]
    result = IntakeMigrator(conn).backfill([row], [], [], tenant_id=tenant)
    assert result["counts"]["intakes_quarantined"] == 1
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM intake.intakes")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT finding_type FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("INVALID_SCOPE",)]


@pytest.mark.parametrize("field,value,snapshots", [
    ("rawSnapshot", None, 0), ("rawSnapshot", {}, 0), ("rawSnapshot", "", 0),
    ("rawSnapshotSha256", "a" * 64, 0), ("rawObjectUri", None, 0),
    ("rawObjectUri", "unverified://placeholder/snapshot", 0),
    ("capturedAt", None, 0), ("observedAt", "not-a-date", 0),
    ("captureMethod", None, 0), ("encryptionKeyRef", None, 0),
    ("parsedFields", {}, 1), ("parsedFields", None, 1),
    ("parserVersion", None, 1), ("parserRunStatus", None, 1),
])
def test_display_defaults_and_missing_provenance_never_create_success(conn, field, value, snapshots):
    row = migration_input(True)
    row["operator_presentation"][field] = value
    tenant = row["scope"]["tenant_id"]
    result = IntakeMigrator(conn).backfill([row], [], [], tenant_id=tenant, parser_release=parser_provenance())
    assert result["counts"]["intakes_processed"] == 1
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM intake.source_snapshots")
    assert cur.fetchone()[0] == snapshots
    cur.execute("SELECT count(*) FROM intake.parser_runs")
    assert cur.fetchone()[0] == 0
    if field not in {"parsedFields"}:
        cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
        assert cur.fetchone()[0] >= 1
        assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


@pytest.mark.parametrize("release", [
    parser_provenance(source_id="SRC-BROKER"), parser_provenance(validation_status="DRAFT"),
    parser_provenance(artifact_sha256="bad"), parser_provenance(artifact_uri="unverified://parser/missing"),
    parser_provenance(source_id=None), parser_provenance(semantic_version=None),
    parser_provenance(input_schema_version=None), parser_provenance(test_corpus_version=None),
])
def test_parser_provenance_must_be_valid_and_source_bound(conn, release):
    row = migration_input()
    IntakeMigrator(conn).backfill([row], [], [], tenant_id=row["tenantId"], parser_release=release)
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM intake.source_snapshots")
    assert cur.fetchone()[0] == 1
    cur.execute("SELECT count(*) FROM intake.parser_runs")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchone()[0] >= 1


@pytest.mark.parametrize("overrides", [
    {},  # matching pre-existing release remains usable
    {"source_id": "SRC-BROKER"}, {"semantic_version": "2.0"},
    {"input_schema_version": None}, {"output_schema_version": None},
    {"test_corpus_version": None}, {"package_name": None},
    {"package_name": "different-package"}, {"input_schema_version": "different-input"},
    {"output_schema_version": "different-output"}, {"test_corpus_version": "different-corpus"},
    {"validation_status": "DRAFT"}, {"artifact_uri": "gs://other/parser.tar.gz"},
    {"artifact_sha256": "d" * 64}, {"parser_release_id": ensure_uuid("different-release")},
    {"parser_release_id": ensure_uuid("pre-existing-release")},
])
def test_parser_input_cannot_borrow_preexisting_release(conn, overrides):
    row = migration_input()
    tenant = row["tenantId"]
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()
    existing = parser_provenance(parser_release_id=ensure_uuid("pre-existing-release"))
    migrator.register_sources_and_parsers(parser_release=existing, tenant_id=tenant)
    conn.commit()

    # A new migrator must validate this call, not rely on registration or history
    # from the previous invocation. All cases start with the same VALIDATED row.
    result = IntakeMigrator(conn).backfill(
        [row], [], [], tenant_id=tenant, parser_release=parser_provenance(**overrides),
    )
    assert result["counts"]["intakes_processed"] == 1
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM intake.source_snapshots")
    assert cur.fetchone()[0] == 1
    cur.execute("SELECT source_id, package_name, semantic_version, input_schema_version, output_schema_version, artifact_uri, artifact_sha256, test_corpus_version, validation_status FROM intake.parser_releases WHERE parser_release_id = %s", (existing["parser_release_id"],))
    assert cur.fetchone() == tuple(existing[key] for key in (
        "source_id", "package_name", "semantic_version", "input_schema_version", "output_schema_version",
        "artifact_uri", "artifact_sha256", "test_corpus_version", "validation_status",
    ))
    accepted = not overrides or overrides == {"parser_release_id": existing["parser_release_id"]}
    cur.execute("SELECT parser_release_id, status FROM intake.parser_runs")
    runs = cur.fetchall()
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    blocking = cur.fetchone()[0]
    if accepted:
        assert [(str(release_id), status) for release_id, status in runs] == [(existing["parser_release_id"], "SUCCEEDED")]
        assert blocking == result["counts"]["findings"] == 0
    else:
        assert runs == []
        assert blocking >= 1
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is accepted


@pytest.mark.parametrize("bridge", [False, True])
@pytest.mark.parametrize("partition", ["tenant", "source"])
def test_malformed_excluded_history_never_enters_partition_findings(conn, bridge, partition):
    row = migration_input(bridge)
    tenant = migration_input()["tenantId"]
    if bridge:
        row["submitted_at"] = row["operator_presentation"]["submittedAt"] = None
        if partition == "tenant":
            row["scope"]["tenant_id"] = row["operator_presentation"]["tenantId"] = "00000000-0000-0000-0000-000000000002"
        else:
            row["source_id"] = row["operator_presentation"]["sourceId"] = "SRC-BROKER"
    else:
        row["submittedAt"] = None
        if partition == "tenant":
            row["tenantId"] = "00000000-0000-0000-0000-000000000002"
        else:
            row["sourceId"] = "SRC-BROKER"
    result = IntakeMigrator(conn).backfill(
        [row], [], [], tenant_id=tenant, source_id="SRC-591", parser_release=parser_provenance(),
    )
    counts = result["counts"]
    assert counts["intakes_received"] == counts["intakes_excluded"] == 1
    assert counts["intakes_processed"] == counts["intakes_quarantined"] == counts["quarantined"] == counts["findings"] == 0
    cur = conn.cursor()
    for table in ("intake.intakes", "intake.intake_stage_transitions", "intake.source_snapshots", "intake.parser_runs"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    cur.execute("SELECT tenant_id, severity, expected, actual FROM workflow.reconciliation_findings")
    findings = cur.fetchall()
    assert len(findings) == 1  # Only the aggregate count/ID proof, no excluded row history.
    saved_tenant, severity, expected, actual = findings[0]
    assert str(saved_tenant) == tenant
    assert severity == "INFO"
    assert expected == actual
    assert expected["intakes_received"] == expected["intakes_excluded"] == 1
    assert expected["intakes"] == expected["intakes_quarantined"] == 0
    serialized = json.dumps(expected)
    assert "IN-INPUT" not in serialized and "source_history" not in serialized
    assert synthetic_history("IN-INPUT")["submittedBy"] not in serialized
    assert "00000000-0000-0000-0000-000000000002" not in serialized
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is True


@pytest.mark.parametrize("invalid_scope", ["missing", "conflicting"])
def test_excluded_source_does_not_hide_untrusted_tenant_scope(conn, invalid_scope):
    row = migration_input(True)
    tenant = row["scope"]["tenant_id"]
    row["source_id"] = row["operator_presentation"]["sourceId"] = "SRC-BROKER"
    if invalid_scope == "missing":
        row["scope"].pop("tenant_id")
    else:
        row["operator_presentation"]["tenantId"] = "00000000-0000-0000-0000-000000000002"
    result = IntakeMigrator(conn).backfill(
        [row], [], [], tenant_id=tenant, source_id="SRC-591", parser_release=parser_provenance(),
    )
    assert result["counts"]["intakes_excluded"] == result["counts"]["intakes_processed"] == 0
    assert result["counts"]["intakes_quarantined"] == 1
    cur = conn.cursor()
    cur.execute("SELECT finding_type FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("INVALID_SCOPE",)]
    cur.execute("SELECT count(*) FROM intake.intakes")
    assert cur.fetchone()[0] == 0
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


def test_tenant_partition_documents_exclusion_and_dry_run_invalid_input(conn):
    row = migration_input()
    tenant = row["tenantId"]
    row["tenantId"] = "00000000-0000-0000-0000-000000000002"
    migrator = IntakeMigrator(conn)
    result = migrator.backfill([row], [], [], tenant_id=tenant)
    assert result["counts"]["intakes_received"] == result["counts"]["intakes_excluded"] == 1
    assert result["counts"]["intakes_processed"] == result["counts"]["intakes_quarantined"] == 0
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM intake.intakes")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'")
    assert cur.fetchone()[0]["intakes_excluded"] == 1
    row["tenantId"] = "not-a-tenant"
    result = migrator.backfill([row], [], [], tenant_id=tenant, dry_run=True)
    assert result["counts"]["intakes_quarantined"] == 1
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchone()[0] == 0


# Inventory is an operational read of the same migration inputs, not an export
# or another persistence path. Every fixture below is an owned local database.
INVENTORY_TENANT = "00000000-0000-0000-0000-000000000001"
INVENTORY_OTHER = "00000000-0000-0000-0000-000000000002"


@pytest.fixture
def inventory_db(intake_blank_db):
    import uuid

    from shared.infrastructure.persistence.postgresql import PostgresEngine

    with intake_blank_db.connect() as connection:
        IntakeMigrator(connection).apply_schema()
    engine = PostgresEngine(intake_blank_db.url(), validate_schema=False)
    role = "inventory_" + uuid.uuid4().hex
    try:
        with intake_blank_db.connect() as connection:
            connection.execute(f'CREATE ROLE "{role}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS')
            connection.execute('REVOKE CREATE ON SCHEMA public FROM PUBLIC')
            connection.execute(f'REVOKE CREATE, TEMPORARY ON DATABASE "{intake_blank_db.dbname}" FROM PUBLIC')
            connection.execute(f'GRANT USAGE ON SCHEMA intake, odp_runtime TO "{role}"')
            connection.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA intake, odp_runtime TO "{role}"')
        yield intake_blank_db, engine, role
    finally:
        engine.close()
        with intake_blank_db.connect() as connection:
            assert connection.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (role,),
            ).fetchone()[0] == 0
            connection.execute(f'DROP OWNED BY "{role}"')
            connection.execute(f'DROP ROLE "{role}"')


def inventory_snapshot(database):
    """Hash all application rows and catalog definitions, including evidence."""
    with database.connect() as connection:
        schemas = ("intake", "identity", "expansion", "workflow", "audit", "odp_runtime")
        relations = connection.execute(
            "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname = ANY(%s) AND c.relkind='r' ORDER BY 1,2", (list(schemas),),
        ).fetchall()
        snapshots = []
        for schema, table in relations:
            rows = connection.execute(f'SELECT to_jsonb(t) FROM "{schema}"."{table}" t ORDER BY to_jsonb(t)::text').fetchall()
            snapshots.append((schema, table, rows))
        for catalog, namespace in (("pg_class", "relnamespace"), ("pg_type", "typnamespace")):
            snapshots.append(connection.execute(
                f"SELECT to_jsonb(c) FROM {catalog} c JOIN pg_namespace n ON n.oid=c.{namespace} "
                "WHERE n.nspname = ANY(%s) ORDER BY c.oid", (list(schemas),),
            ).fetchall())
        for catalog, relation in (("pg_attribute", "attrelid"), ("pg_constraint", "conrelid"),
                                  ("pg_policy", "polrelid"), ("pg_attrdef", "adrelid"), ("pg_trigger", "tgrelid")):
            snapshots.append(connection.execute(
                f"SELECT to_jsonb(a) FROM {catalog} a JOIN pg_class c ON c.oid=a.{relation} "
                "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname = ANY(%s) "
                "ORDER BY to_jsonb(a)::text", (list(schemas),),
            ).fetchall())
    return hashlib.sha256(json.dumps(snapshots, default=str, sort_keys=True).encode()).hexdigest()


def run_inventory_cli(database, role, *selectors, tenant=INVENTORY_TENANT, expected_exit=0, libpq=False):
    import os
    import subprocess
    import sys

    if libpq:
        from psycopg.conninfo import make_conninfo

        dsn = make_conninfo(**{**database.server.admin_params, "dbname": database.dbname, "user": role})
    else:
        dsn = database.url().replace("postgres@", role + "@")
    env = {key: value for key, value in os.environ.items() if "DATABASE_URL" not in key}
    env["MLFLOW_DISABLE_AGENT_HINT"] = "1"  # Unrelated installed MLflow startup advertising.
    args = [sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate",
            "--action", "inventory", "--db-dsn", dsn, *selectors]
    if tenant is not None:
        args.extend(["--tenant-id", tenant])
    before = inventory_snapshot(database)
    proc = subprocess.run(args, capture_output=True, text=True, env=env, timeout=45)
    assert proc.returncode == expected_exit, proc.stderr + proc.stdout
    assert proc.stderr == ""
    assert len(proc.stdout) < 16000
    for secret in (dsn, "tracking=synthetic", "Synthetic display label", "kms://", "591.com.tw", "synthetic-key"):
        assert secret not in proc.stdout
    assert inventory_snapshot(database) == before
    with database.connect() as connection:
        assert connection.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (role,)).fetchone()[0] == 0
    return json.loads(proc.stdout)


def save_inventory_document(engine, value, *, bridge=False, tenant=INVENTORY_TENANT, key=None):
    from shared.infrastructure.persistence.assisted_listing_intake import DurableAssistedIntakeStore
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore

    store = PostgresDocumentStore(engine)
    intake_id = key or value.get("intake_id") or value["id"]
    if bridge:
        store.put("operator.assisted_intakes", f"{tenant}:{intake_id}",
                  DurableAssistedIntakeStore._wrap(tenant, intake_id, value))
    else:
        TenantScopedDocumentStore(store, tenant).put("operator.assisted_intakes", intake_id, value)


def seed_inventory_models(database, engine):
    """Real legacy/bridge storage and native SQL, with mirrored logical IDs."""
    legacy = migration_input()
    bridge = migration_input(True)
    save_inventory_document(engine, legacy)
    with database.connect() as connection:
        IntakeMigrator(connection).backfill([legacy], [], [], tenant_id=INVENTORY_TENANT, parser_release=parser_provenance())
        bridge["intake_id"] = bridge["operator_presentation"]["id"] = mapped_id(connection, "intake", legacy["id"])
        save_inventory_document(engine, bridge, bridge=True)
        # Native-only, different source and month (not a mirrored receipt).
        row = {**legacy, "id": "native-other", "sourceId": "SRC-BROKER", "submittedAt": "2026-08-01T01:00:00Z"}
        IntakeMigrator(connection).backfill([row], [], [], tenant_id=INVENTORY_TENANT)
        # A real foreign-tenant row and both foreign document forms must not leak.
        row = {**legacy, "id": "foreign-native", "tenantId": INVENTORY_OTHER}
        IntakeMigrator(connection).backfill([row], [], [], tenant_id=INVENTORY_OTHER)
    foreign = {**legacy, "id": "foreign-document", "tenantId": INVENTORY_OTHER}
    save_inventory_document(engine, foreign, tenant=INVENTORY_OTHER)
    foreign_bridge = migration_input(True)
    with database.connect() as connection:
        foreign_bridge["intake_id"] = foreign_bridge["operator_presentation"]["id"] = mapped_id(
            connection, "intake", "foreign-native", tenant=INVENTORY_OTHER)
    foreign_bridge["scope"]["tenant_id"] = foreign_bridge["operator_presentation"]["tenantId"] = INVENTORY_OTHER
    save_inventory_document(engine, foreign_bridge, bridge=True, tenant=INVENTORY_OTHER)


def test_inventory_real_select_only_cli_overlap_and_partitions(inventory_db):
    database, engine, role = inventory_db
    seed_inventory_models(database, engine)
    import psycopg

    # No role-level read-only default: the implementation must set READ ONLY.
    with database.connect(user=role) as connection:
        assert connection.execute("SHOW default_transaction_read_only").fetchone()[0] == "off"
        assert connection.execute("SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname=current_user").fetchone() == (False,) * 4
        assert connection.execute("SELECT has_database_privilege(current_database(), 'CREATE'), has_database_privilege(current_database(), 'TEMP')").fetchone() == (False, False)
        assert connection.execute("SELECT has_table_privilege('odp_runtime.durable_documents','SELECT'), has_table_privilege('intake.intakes','SELECT')").fetchone() == (True, True)
        for relation in ("odp_runtime.durable_documents", "intake.intakes"):
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert connection.execute("SELECT has_table_privilege(%s, %s)", (relation, privilege)).fetchone()[0] is False
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("DELETE FROM odp_runtime.durable_documents WHERE false")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("CREATE SCHEMA inventory_forbidden")
    result = run_inventory_cli(database, role)
    assert result["status"] == "complete"
    assert result["binding"]["tenant_id"] == INVENTORY_TENANT
    assert result["binding"]["read_only"] == "on"
    assert result["binding"]["isolation"] == "repeatable read"
    assert result["binding"]["snapshot"] and result["binding"]["captured_at"]
    assert result["proof_scope"] == "counts_and_ids_only_not_field_or_evidence_parity"
    assert result["partition_presence"] == "nonempty"
    assert {key: value["counts"]["selected"] for key, value in result["models"].items()} == {
        "legacy_documents": 1, "bridge_documents": 1, "native_rows": 2,
    }
    assert result["logical_ids"]["selected_union"] == 2  # Not four business receipts.
    assert set(result["logical_ids"]["overlap"].values()) == {1}
    partition = run_inventory_cli(database, role, "--source-id", "SRC-591", "--month", "2026-07", libpq=True)
    assert partition["logical_ids"]["selected_union"] == 1
    assert partition["models"]["native_rows"]["counts"] == {"observed": 2, "selected": 1, "excluded": 1, "unknown": 0}
    assert partition["binding"]["source_selector_sha256"] == hashlib.sha256(b"SRC-591").hexdigest()
    empty_partition = run_inventory_cli(database, role, "--source-id", "SRC-591", "--month", "2026-08")
    assert empty_partition["partition_presence"] == "empty"
    assert empty_partition["logical_ids"]["selected_union"] == 0
    foreign_partition = run_inventory_cli(database, role, tenant=INVENTORY_OTHER)
    assert foreign_partition["models"]["native_rows"]["counts"]["observed"] == 1
    assert foreign_partition["models"]["bridge_documents"]["counts"]["observed"] == 1


@pytest.mark.parametrize("submitted_at,utc_month,literal_month", [
    ("2026-07-01T00:30:00+08:00", "2026-06", "2026-07"),
    ("2026-06-30T23:30:00-07:00", "2026-07", "2026-06"),
])
@pytest.mark.parametrize("session_timezone", ["UTC", "Asia/Taipei"])
def test_inventory_offset_month_shared_with_backfill_and_verify(
    inventory_db, submitted_at, utc_month, literal_month, session_timezone,
):
    """Equivalent timestamptz projections must not invent conflicting history.

    Month selectors consistently mean UTC instant-month, never the serialization
    offset or the database session zone. Original source history remains intact.
    """
    from datetime import datetime

    database, engine, role = inventory_db
    legacy = migration_input()
    legacy["submittedAt"] = submitted_at
    bridge = migration_input(True)
    bridge["submitted_at"] = bridge["operator_presentation"]["submittedAt"] = submitted_at
    save_inventory_document(engine, legacy)
    with database.connect() as connection:
        connection.execute(f'ALTER ROLE "{role}" SET timezone = \'{session_timezone}\'')
        IntakeMigrator(connection).backfill(
            [legacy], [], [], tenant_id=INVENTORY_TENANT, parser_release=parser_provenance(),
        )
        bridge["intake_id"] = bridge["operator_presentation"]["id"] = mapped_id(connection, "intake", legacy["id"])
        save_inventory_document(engine, bridge, bridge=True)
    result = run_inventory_cli(database, role)
    assert result["coverage"]["scope_history_conflicting_logical_ids"] == 0
    assert result["logical_ids"]["selected_union"] == 1
    partition = run_inventory_cli(database, role, "--source-id", "SRC-591", "--month", utc_month)
    assert partition["binding"]["month_basis"] == "UTC"
    assert all(model["counts"]["selected"] == 1 for model in partition["models"].values())
    excluded = run_inventory_cli(database, role, "--month", literal_month)
    assert excluded["partition_presence"] == "empty"
    assert all(model["counts"]["excluded"] == 1 for model in excluded["models"].values())
    # Exercise original write/verify owners only in this owned synthetic DB.
    # Verify both existing unpartitioned history and a new partitioned backfill.
    with database.connect() as connection:
        connection.execute(f"SET TIME ZONE '{session_timezone}'")
        assert IntakeMigrator(connection).verify_shadow_comparison(INVENTORY_TENANT)["blocking_findings"] == 0
        before_cleanup = connection.execute("SELECT row_to_json(i) FROM intake.intakes i").fetchall()
        with pytest.raises(ValueError, match="MIGRATION_UNSUPPORTED_RUNTIME_COPY"):
            IntakeMigrator(connection).rollback_migration(isolated_copy=True, tenant_id=INVENTORY_TENANT)
        assert connection.execute("SELECT row_to_json(i) FROM intake.intakes i").fetchall() == before_cleanup
        next_batch = IntakeMigrator(connection)
        written = next_batch.backfill(
            [legacy], [], [], tenant_id=INVENTORY_TENANT, source_id="SRC-591", month=utc_month, resume=True,
            parser_release=parser_provenance(),
        )
        assert written["counts"]["intakes_processed"] == 0 and written["counts"]["skipped_due_to_resume"] == 1
        assert written["counts"]["findings"] == 0
        # Native datetime projection changes, but the instant and source text do not.
        connection.execute("SET TIME ZONE 'America/Los_Angeles'")
        native_time = connection.execute("SELECT submitted_at FROM intake.intakes").fetchone()[0]
        assert native_time == datetime.fromisoformat(submitted_at)
        history = connection.execute("SELECT reason_text FROM intake.intake_stage_transitions").fetchone()[0]
        assert json.loads(history)["source_history"]["submittedAt"] == submitted_at
        fresh = next_batch.verify_shadow_comparison(INVENTORY_TENANT)
        assert fresh["blocking_findings"] == 0
        assert fresh["shadow_comparison_success"] is True
        assert fresh["proof_scope"] == "counts_and_ids_only_not_field_or_evidence_parity"


def test_inventory_zero_missing_schema_and_denial_are_distinct(inventory_db):
    database, _, role = inventory_db
    result = run_inventory_cli(database, role)
    assert result["partition_presence"] == "empty"
    assert result["logical_ids"]["selected_union"] == 0
    assert all(value["counts"]["observed"] == 0 for value in result["models"].values())
    with database.connect() as connection:
        connection.execute(f'REVOKE SELECT ON intake.intakes FROM "{role}"')
    denied = run_inventory_cli(database, role, expected_exit=1)
    assert denied["partition_presence"] == "unknown"
    assert denied["models"]["native_rows"] == {"status": "unavailable", "counts": None, "findings": {"permission_denied": 1}}
    with database.connect() as connection:
        connection.execute("DROP SCHEMA intake CASCADE")
    absent = run_inventory_cli(database, role, expected_exit=1)
    assert absent["models"]["native_rows"]["counts"] is None
    assert absent["models"]["native_rows"]["findings"] == {"schema_absent": 1}
    assert absent["models"]["legacy_documents"]["counts"]["observed"] == 0
    with database.connect() as connection:
        connection.execute("DROP SCHEMA odp_runtime CASCADE")
    all_absent = run_inventory_cli(database, role, expected_exit=1)
    assert all_absent["partition_presence"] == "unknown"
    assert all(value["counts"] is None for value in all_absent["models"].values())


@pytest.mark.parametrize("field,value", [
    ("tenantId", None), ("tenantId", "bad-tenant"), ("tenantId", INVENTORY_OTHER),
    ("submittedAt", None), ("submittedAt", "not-historical"), ("submittedAt", "2026-07-01T00:00:00"),
    ("submittedBy", None), ("sourceId", None),
])
def test_inventory_unknown_scope_history_not_hidden_by_selectors(inventory_db, field, value):
    database, engine, role = inventory_db
    row = migration_input()
    row[field] = value
    # The legacy partition belongs to the selected tenant even when its payload
    # is missing/wrong. Neither a different source nor month can hide that fact.
    row["sourceId"] = value if field == "sourceId" else "SRC-BROKER"
    save_inventory_document(engine, row)
    result = run_inventory_cli(database, role, "--source-id", "SRC-591", "--month", "1999-01", expected_exit=1)
    assert result["models"]["legacy_documents"]["counts"] == {"observed": 1, "selected": 0, "excluded": 0, "unknown": 1}
    assert result["partition_presence"] == "unknown"
    assert result["logical_ids"]["selected_union"] is None
    assert result["models"]["legacy_documents"]["findings"]


@pytest.mark.parametrize("fault", ["scope_missing", "scope_conflict", "source_conflict", "time_conflict", "wrapper_tenant", "wrapper_key", "malformed_pickle", "malformed_shape"])
def test_inventory_bridge_corruption_is_visible(inventory_db, fault):
    database, engine, role = inventory_db
    from shared.infrastructure.persistence.assisted_listing_intake import DurableAssistedIntakeStore
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore

    row = migration_input(True)
    row["intake_id"] = row["operator_presentation"]["id"] = "3787e72f-545d-4474-b9c1-c25b80416b9c"
    key = row["intake_id"]
    wrapped = DurableAssistedIntakeStore._wrap(INVENTORY_TENANT, key, row)
    if fault == "scope_missing":
        row["scope"] = {}
    elif fault == "scope_conflict":
        row["operator_presentation"]["tenantId"] = INVENTORY_OTHER
    elif fault == "source_conflict":
        row["source_id"] = "SRC-BROKER"
    elif fault == "time_conflict":
        row["submitted_at"] = "2026-08-01T00:00:00Z"
    elif fault == "wrapper_tenant":
        wrapped["_tenant_id"] = INVENTORY_OTHER
    elif fault == "wrapper_key":
        wrapped["_state_key"] = "wrong-key"
    elif fault == "malformed_shape":
        wrapped["value"] = ["not an Intake"]
    PostgresDocumentStore(engine).put("operator.assisted_intakes", f"{INVENTORY_TENANT}:{key}", wrapped)
    if fault == "malformed_pickle":
        engine.execute("UPDATE odp_runtime.durable_documents SET data = ?", (b"not pickle: secret credentials",))
    result = run_inventory_cli(database, role, "--source-id", "SRC-591", "--month", "2026-07", expected_exit=1)
    bridge = result["models"]["bridge_documents"]
    assert bridge["status"] == "findings"
    assert bridge["counts"] == {"observed": 1, "selected": 0, "excluded": 0, "unknown": 1}
    assert bridge["findings"]
    assert "secret credentials" not in json.dumps(result)
    assert result["partition_presence"] == "unknown"


def test_inventory_limits_unattributed_and_cross_model_history(inventory_db):
    database, engine, role = inventory_db
    seed_inventory_models(database, engine)
    limited = run_inventory_cli(database, role, "--inventory-limit", "1", expected_exit=1)
    assert limited["models"]["native_rows"]["counts"] is None
    assert limited["models"]["native_rows"]["findings"] == {"row_limit_exceeded": 1}
    row = migration_input(True)
    with database.connect() as connection:
        row["intake_id"] = row["operator_presentation"]["id"] = mapped_id(connection, "intake", migration_input()["id"])
    row["source_id"] = row["operator_presentation"]["sourceId"] = "SRC-BROKER"
    save_inventory_document(engine, row, bridge=True)
    conflict = run_inventory_cli(database, role, expected_exit=1)
    assert conflict["coverage"]["scope_history_conflicting_logical_ids"] == 1
    assert conflict["logical_ids"]["selected_union"] is None
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore

    PostgresDocumentStore(engine).put("operator.assisted_intakes", "unattributed", {"not": "tenant bound"})
    unbound = run_inventory_cli(database, role, expected_exit=1)
    assert unbound["coverage"]["unattributed_bridge_keys"] == 1


@pytest.mark.parametrize("tenant,selectors", [
    (None, []), ("bad-tenant-secret", []), (INVENTORY_TENANT, ["--month", "2026-13"]),
    (INVENTORY_TENANT, ["--source-id", ""]), (INVENTORY_TENANT, ["--inventory-limit", "0"]),
    (INVENTORY_TENANT, ["--dry-run"]), (INVENTORY_TENANT, ["--resume"]),
    (INVENTORY_TENANT, ["--input-file", "secret-input.json"]),
])
def test_inventory_requires_explicit_valid_context(inventory_db, tenant, selectors):
    database, _, role = inventory_db
    result = run_inventory_cli(database, role, *selectors, tenant=tenant, expected_exit=2)
    assert result == {"action": "inventory", "status": "error", "reason": "invalid_inventory_arguments"}


def test_inventory_same_process_cleanup_on_success_and_failure(inventory_db, monkeypatch):
    from product_ops.migrations.assisted_listing_intake.migrate import _inventory_cli

    database, engine, role = inventory_db
    dsn = database.url().replace("postgres@", role + "@")
    assert _inventory_cli(dsn, INVENTORY_TENANT, source_id=None, month=None, limit=10000)["status"] == "complete"
    # Validation and transaction failures must release the pool, observed here
    # before interpreter teardown could hide a leaked connection.
    with pytest.raises(ValueError):
        _inventory_cli(dsn, "invalid-tenant", source_id=None, month=None, limit=10000)
    from shared.infrastructure.persistence.postgresql import PostgresEngine

    query_one = PostgresEngine.query_one

    def fail_binding(self, sql, params=()):
        if "AS snapshot" in sql:
            raise RuntimeError("synthetic transaction failure: secret DSN")
        return query_one(self, sql, params)

    with monkeypatch.context() as patch:
        patch.setattr(PostgresEngine, "query_one", fail_binding)
        with pytest.raises(RuntimeError, match="synthetic transaction failure"):
            _inventory_cli(dsn, INVENTORY_TENANT, source_id=None, month=None, limit=10000)
    with database.connect() as connection:
        assert connection.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (role,)).fetchone()[0] == 0
    # The existing caller-owned engine is unaffected by inventory cleanup.
    assert engine.query_one("SELECT 1 AS n")["n"] == 1


def test_inventory_one_consistent_snapshot_across_models(inventory_db, monkeypatch):
    from product_ops.migrations.assisted_listing_intake.migrate import _inventory_cli
    from shared.infrastructure.persistence.postgresql import PostgresDocumentStore

    database, engine, role = inventory_db
    seed_inventory_models(database, engine)
    original_get = PostgresDocumentStore.get
    changed = False

    def concurrent_change(self, collection, key):
        nonlocal changed
        value = original_get(self, collection, key)
        if not changed:
            changed = True
            with database.connect() as connection:
                connection.execute("UPDATE intake.intakes SET source_id = NULL WHERE tenant_id = %s", (INVENTORY_TENANT,))
        return value

    with monkeypatch.context() as patch:
        patch.setattr(PostgresDocumentStore, "get", concurrent_change)
        result = _inventory_cli(database.url().replace("postgres@", role + "@"), INVENTORY_TENANT,
                                source_id="SRC-591", month="2026-07", limit=10000)
    assert changed
    assert result["status"] == "complete"  # Native reads retain the pre-update snapshot.
    assert result["models"]["native_rows"]["counts"] == {"observed": 2, "selected": 1, "excluded": 1, "unknown": 0}
    # A fresh real CLI snapshot must expose missing native source facts, even
    # with a source/month selector. It cannot silently turn them into zero.
    current = run_inventory_cli(database, role, "--source-id", "SRC-591", "--month", "2026-07", expected_exit=1)
    assert current["models"]["native_rows"]["counts"] == {"observed": 2, "selected": 0, "excluded": 0, "unknown": 2}
    assert current["models"]["native_rows"]["findings"] == {"MISSING_EVIDENCE:sourceId": 2}


@pytest.mark.parametrize("tenant_claims", [
    {"tenantId": "00000000-0000-0000-0000-000000000002"},
    {"tenant_id": "not-a-tenant"},
    {"tenantId": "00000000-0000-0000-0000-000000000001",
     "tenant_id": "00000000-0000-0000-0000-000000000002"},
])
def test_backfill_listing_partition_never_rewrites_record_tenant(conn, tenant_claims):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-EXPLICIT-SCOPE", "sourceId": "SRC-591", "sourceListingId": "source-scope",
               "address": "Synthetic recorded listing address", **tenant_claims}
    result = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant,
                                         parser_release=parser_provenance())
    assert result["counts"]["listings_processed"] == 0
    cur = conn.cursor()
    for table in ("expansion.listings", "identity.properties", "identity.source_identity_edges"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    if tenant_claims.get("tenant_id"):
        assert result["counts"]["listings_excluded"] == 0
        cur.execute("SELECT finding_type FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
        assert cur.fetchall() == [("INVALID_SCOPE",)]
    else:
        assert result["counts"]["listings_received"] == result["counts"]["listings_excluded"] == 1


@pytest.mark.parametrize("source_claims", [
    {}, {"sourceId": ""}, {"sourceId": "SRC-591", "source_id": "SRC-BROKER"},
])
def test_backfill_listing_source_never_defaults_or_selects_conflicting_alias(conn, source_claims):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-SOURCE-FACT", "tenantId": tenant,
               "address": "Synthetic recorded source address", **source_claims}
    result = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant,
                                         parser_release=parser_provenance())
    assert result["counts"]["listings_processed"] == 0
    cur = conn.cursor()
    for table in ("expansion.listings", "identity.properties", "identity.source_identity_edges"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    cur.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("legacy_listing",)]


def test_backfill_foreign_candidate_cannot_poison_local_listing_prepass(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    foreign = "00000000-0000-0000-0000-000000000002"
    listing = {"id": "L-SHARED-LEGACY-ID", "tenantId": tenant, "sourceId": "SRC-591",
               "sourceListingId": "source-local", "address": "Synthetic local address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    candidate = {"listing": {**listing, "tenantId": foreign},
                 "candidate_site": {"candidate_site_id": "C-FOREIGN", "tenant_id": foreign},
                 "address": {"normalized_address": "Synthetic foreign address", "latitude": 1, "longitude": 2}}
    result = IntakeMigrator(conn).backfill([], [listing], [candidate], tenant_id=tenant,
                                         parser_release=parser_provenance())
    cur = conn.cursor()
    cur.execute("SELECT normalized_address FROM identity.properties ORDER BY normalized_address")
    addresses = cur.fetchall()
    cur.execute("SELECT count(*) FROM expansion.candidate_sites")
    assert (addresses, cur.fetchone()[0], result["counts"]["candidates_processed"]) == (
        [("Synthetic local address",)], 0, 0,
    )
    assert result["counts"]["candidates_received"] == result["counts"]["candidates_excluded"] == 1


@pytest.mark.parametrize("fault", ["address_tenant", "address_id", "listing_id", "source_id", "listing_source", "owner_address"])
def test_backfill_candidate_owner_conflicts_cannot_supply_listing_facts(conn, fault):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-OWNER", "tenantId": tenant, "sourceId": "SRC-591",
               "sourceListingId": "source-owner", "address": "Synthetic owner address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    candidate = {"listing": dict(listing),
                 "candidate_site": {"candidate_site_id": "C-CONFLICT", "listing_id": "L-OWNER", "address_id": "A-OWNER"},
                 "address": {"address_id": "A-OWNER", "normalized_address": "Synthetic conflicting address"}}
    if fault == "address_tenant":
        candidate["address"]["tenant_id"] = "00000000-0000-0000-0000-000000000002"
    elif fault == "address_id":
        candidate["address"]["address_id"] = "A-OTHER"
    elif fault == "listing_id":
        candidate["candidate_site"]["listing_id"] = "L-OTHER"
    elif fault == "listing_source":
        candidate["listing_source"] = "SRC-BROKER"
    elif fault == "owner_address":
        listing["addressId"] = "A-OWNER"
        candidate["listing"]["address_id"] = "A-OTHER"
        candidate["candidate_site"]["address_id"] = "A-OTHER"
        candidate["address"]["address_id"] = "A-OTHER"
    else:
        candidate["listing"]["sourceId"] = "SRC-BROKER"
    result = IntakeMigrator(conn).backfill([], [listing], [candidate], tenant_id=tenant,
                                         parser_release=parser_provenance())
    cur = conn.cursor()
    cur.execute("SELECT normalized_address FROM identity.properties ORDER BY normalized_address")
    assert cur.fetchall() == [("Synthetic owner address",)]
    assert result["counts"]["candidates_processed"] == 0
    cur.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("legacy_candidate",)]


def test_backfill_candidate_source_comes_from_actual_listing_owner_across_resume(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    intake = migration_input()
    intake["stage"] = "READY"
    intake["matchResult"] = {"outcome": "NEW", "targetListingId": "L-BROKER-OWNER"}
    listing = {"id": "L-BROKER-OWNER", "tenantId": tenant, "sourceId": "SRC-BROKER",
               "sourceListingId": "broker-owner", "address": "Synthetic broker owner address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    migrator = IntakeMigrator(conn)
    first = migrator.backfill([intake], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    assert first["counts"]["listings_processed"] == 1
    candidate = {"id": "C-OWNER-READBACK", "listingId": "L-BROKER-OWNER"}
    second = IntakeMigrator(conn).backfill([], [], [candidate], tenant_id=tenant,
                                          source_id="SRC-BROKER", resume=True, parser_release=parser_provenance())
    assert second["counts"]["candidates_processed"] == 1
    cur = conn.cursor()
    cur.execute("SELECT source_id FROM expansion.listings")
    assert cur.fetchall() == [("SRC-BROKER",)]
    cur.execute("SELECT source_id FROM intake.intakes")
    assert cur.fetchall() == [("SRC-591",)]


def test_backfill_match_target_does_not_supply_missing_listing_source(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    intake = migration_input()
    intake["matchResult"] = {"outcome": "NEW", "targetListingId": "L-UNKNOWN-ORIGIN"}
    listing = {"id": "L-UNKNOWN-ORIGIN", "tenantId": tenant, "address": "Synthetic source-unknown address"}
    result = IntakeMigrator(conn).backfill([intake], [listing], [], tenant_id=tenant,
                                         parser_release=parser_provenance())
    assert result["counts"]["intakes_processed"] == 1
    assert result["counts"]["listings_processed"] == 0
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM expansion.listings")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("legacy_listing",)]


def test_backfill_listing_resume_proof_uses_actual_owner_source(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-RESUME-OWNER", "tenantId": tenant, "sourceId": "SRC-BROKER",
               "sourceListingId": "broker-resume", "address": "Synthetic resume owner address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    first = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant,
                                         parser_release=parser_provenance())
    assert first["counts"]["listings_processed"] == 1
    changed_claim = {**listing, "sourceId": "SRC-591"}
    second = IntakeMigrator(conn).backfill([], [changed_claim], [], tenant_id=tenant,
                                          source_id="SRC-591", resume=True, parser_release=parser_provenance())
    assert second["counts"]["listings_processed"] == 0
    assert second["counts"]["skipped_due_to_resume"] == 0
    cur = conn.cursor()
    cur.execute("SELECT source_id FROM expansion.listings")
    assert cur.fetchall() == [("SRC-BROKER",)]
    cur.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("legacy_listing",)]
    cur.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO' AND expected->'selectors'->>'source_id'=%s",
                ("SRC-591",))
    assert cur.fetchone()[0]["listing_ids"] == []


def test_backfill_candidate_resume_proof_uses_saved_listing_owner(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    intake_a, intake_b = migration_input(), migration_input()
    intake_a.update(stage="READY", matchResult={"outcome": "NEW", "targetListingId": "L-RESUME-A"})
    intake_b.update(id="IN-RESUME-B", stage="READY",
                    matchResult={"outcome": "NEW", "targetListingId": "L-RESUME-B"})
    listing_a = {"id": "L-RESUME-A", "tenantId": tenant, "sourceId": "SRC-591",
                 "sourceListingId": "source-resume-a", "address": "Synthetic resume A address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    listing_b = {"id": "L-RESUME-B", "tenantId": tenant, "sourceId": "SRC-BROKER",
                 "sourceListingId": "source-resume-b", "address": "Synthetic resume B address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    candidate = {"id": "C-RESUME-SAVED-OWNER", "listingId": "L-RESUME-B"}
    first = IntakeMigrator(conn).backfill([intake_a, intake_b], [listing_a, listing_b], [candidate],
                                         tenant_id=tenant, parser_release=parser_provenance())
    assert first["counts"]["candidates_processed"] == 1
    changed_claim = {**candidate, "listingId": "L-RESUME-A"}
    second = IntakeMigrator(conn).backfill([], [], [changed_claim], tenant_id=tenant,
                                          source_id="SRC-591", resume=True, parser_release=parser_provenance())
    assert second["counts"]["candidates_processed"] == 0
    assert second["counts"]["skipped_due_to_resume"] == 0
    cur = conn.cursor()
    cur.execute("SELECT source_listing_id FROM expansion.candidate_sites")
    assert str(cur.fetchone()[0]) == mapped_id(conn, "listing", "L-RESUME-B")
    cur.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("legacy_candidate",)]
    cur.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO' AND expected->'selectors'->>'source_id'=%s",
                ("SRC-591",))
    assert cur.fetchone()[0]["candidate_ids"] == []


def test_backfill_source_excluded_listing_also_excludes_its_sourceless_candidate(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-EXCLUDED-OWNER", "tenantId": tenant, "sourceId": "SRC-BROKER",
               "sourceListingId": "broker-excluded", "address": "Synthetic excluded owner address"}
    candidate = {"id": "C-EXCLUDED-OWNER", "listingId": "L-EXCLUDED-OWNER"}
    result = IntakeMigrator(conn).backfill([], [listing], [candidate], tenant_id=tenant,
                                         source_id="SRC-591", parser_release=parser_provenance())
    assert result["counts"]["listings_received"] == result["counts"]["listings_excluded"] == 1
    assert result["counts"]["candidates_received"] == result["counts"]["candidates_excluded"] == 1
    assert result["counts"]["quarantined"] == 0
    cur = conn.cursor()
    for table in ("identity.properties", "expansion.listings", "expansion.candidate_sites"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchone()[0] == 0


def test_backfill_source_selector_cannot_choose_conflicting_primary_listing_owners(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-CONFLICTING-PRIMARY-OWNER", "tenantId": tenant, "sourceId": "SRC-591",
               "sourceListingId": "primary-owner", "address": "Synthetic primary owner address"}
    other_claim = {**listing, "sourceId": "SRC-BROKER"}
    with pytest.raises(ValueError, match="Conflicting legacy Listing source ownership"):
        IntakeMigrator(conn).backfill([], [listing, other_claim], [], tenant_id=tenant,
                                     source_id="SRC-591", parser_release=parser_provenance())
    cur = conn.cursor()
    for table in ("identity.properties", "expansion.listings", "expansion.candidate_sites"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0


@pytest.mark.parametrize("dry_run", [False, True])
def test_backfill_prepass_failure_rolls_back_metadata_findings_and_connection_reuse(conn, dry_run):
    from psycopg.pq import TransactionStatus

    tenant = "00000000-0000-0000-0000-000000000001"
    migrator = IntakeMigrator(conn)
    migrator.apply_schema()
    invalid_intake = {**migration_input(), "submittedBy": None}
    listing = {"id": "L-FAILED-PREPASS", "tenantId": tenant, "sourceId": "SRC-591",
               "address": "Synthetic failed prepass address"}
    with pytest.raises(ValueError, match="Conflicting legacy Listing source ownership"):
        migrator.backfill([invalid_intake], [listing, {**listing, "sourceId": "SRC-BROKER"}], [],
                          tenant_id=tenant, dry_run=dry_run, parser_release=parser_provenance())
    assert conn.info.transaction_status == TransactionStatus.IDLE
    cur = conn.cursor()
    for table in ("intake.source_registry", "intake.parser_releases", "workflow.reconciliation_findings",
                  "intake.intakes", "expansion.listings", "expansion.candidate_sites", "identity.properties"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    # A later successful call on this same connection must not commit the
    # failed attempt's registration or invalid-history finding.
    result = migrator.backfill([migration_input()], [], [], tenant_id=tenant,
                              parser_release=parser_provenance())
    assert result["counts"]["intakes_processed"] == 1
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["listing", "candidate", "owner_address_alias"])
def test_backfill_unselected_source_domain_errors_are_excluded_consistently(conn, kind):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-UNSELECTED-DOMAIN", "tenantId": tenant, "sourceId": "SRC-BROKER",
               "address_id": "A-ORIGINAL", "address": "Synthetic unselected address"}
    if kind in {"listing", "owner_address_alias"}:
        listings = [{**listing, "addressId": "A-CONTRADICTORY"}]
        candidates = [] if kind == "listing" else [{"id": "C-UNSELECTED", "listingId": listing["id"]}]
    else:
        listings = [listing]
        candidates = [{"listing": dict(listing),
                       "candidate_site": {"candidate_site_id": "C-UNSELECTED", "listing_id": listing["id"],
                                          "address_id": "A-CONTRADICTORY"},
                       "address": {"address_id": "A-CONTRADICTORY", "normalized_address": "Synthetic other address"}}]
    result = IntakeMigrator(conn).backfill([], listings, candidates, tenant_id=tenant,
                                         source_id="SRC-591", parser_release=parser_provenance())
    assert result["counts"]["listings_excluded"] == 1
    assert result["counts"]["candidates_excluded"] == len(candidates)
    assert result["counts"]["quarantined"] == result["counts"]["findings"] == 0
    cur = conn.cursor()
    for table in ("expansion.listings", "identity.properties", "expansion.candidate_sites"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchone()[0] == 0


def test_backfill_unselected_existing_owner_is_resolved_before_candidate_month(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-EXISTING-UNSELECTED", "tenantId": tenant, "sourceId": "SRC-BROKER",
               "address": "Synthetic native owner address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active", "sourceUrl": "https://synthetic.example.invalid/test_backfill_unselected_existing_owner_is_resolved_before_candidate_month"}
    first = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant,
                                         parser_release=parser_provenance())
    assert first["counts"]["listings_processed"] == 1
    candidate = {"id": "C-EXISTING-UNSELECTED", "listingId": listing["id"]}
    result = IntakeMigrator(conn).backfill([], [], [candidate], tenant_id=tenant, source_id="SRC-591",
                                         month="1999-01", parser_release=parser_provenance())
    assert result["counts"]["candidates_excluded"] == 1
    assert result["counts"]["candidates_processed"] == result["counts"]["quarantined"] == 0
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM expansion.candidate_sites")
    assert cur.fetchone()[0] == 0


@pytest.mark.parametrize("fault", ["listing_id", "source_id", "address_tenant"])
def test_backfill_unselected_source_cannot_hide_candidate_scope_conflicts(conn, fault):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-UNSELECTED-TRUST", "tenantId": tenant, "sourceId": "SRC-BROKER",
               "address": "Synthetic unselected owner address"}
    candidate = {"listing": dict(listing),
                 "candidate_site": {"candidate_site_id": "C-UNSELECTED-TRUST", "listing_id": listing["id"]},
                 "address": {"normalized_address": "Synthetic trust check address"}}
    if fault == "listing_id":
        candidate["candidate_site"]["listing_id"] = "L-DIFFERENT-OWNER"
    elif fault == "source_id":
        candidate["listing_source"] = "SRC-591"
    else:
        candidate["address"]["tenant_id"] = "00000000-0000-0000-0000-000000000002"
    result = IntakeMigrator(conn).backfill([], [listing], [candidate], tenant_id=tenant,
                                         source_id="SRC-591", parser_release=parser_provenance())
    assert result["counts"]["candidates_excluded"] == result["counts"]["candidates_processed"] == 0
    assert result["counts"]["quarantined"] == 1
    cur = conn.cursor()
    cur.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [("legacy_candidate",)]


def test_backfill_conflicting_primary_address_owners_fail_before_source_exclusion(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-PRIMARY-ADDRESS-CONFLICT", "tenantId": tenant, "sourceId": "SRC-BROKER",
               "address_id": "A-PRIMARY", "address": "Synthetic primary address"}
    with pytest.raises(ValueError, match="Conflicting legacy Listing address ownership"):
        IntakeMigrator(conn).backfill([], [listing, {**listing, "address_id": "A-DIFFERENT"}], [],
                                     tenant_id=tenant, source_id="SRC-591", parser_release=parser_provenance())
    cur = conn.cursor()
    for table in ("identity.properties", "expansion.listings", "expansion.candidate_sites"):
        cur.execute(f"SELECT count(*) FROM {table}")
        assert cur.fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["listing", "candidate"])
def test_backfill_unselected_claim_cannot_hide_selected_native_listing_owner(conn, kind):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-NATIVE-SOURCE-TRUST", "tenantId": tenant, "sourceId": "SRC-591",
               "address": "Synthetic native source owner address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active", "sourceUrl": "https://synthetic.example.invalid/test_backfill_unselected_claim_cannot_hide_selected_native_listing_owner"}
    first = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant,
                                         parser_release=parser_provenance())
    assert first["counts"]["listings_processed"] == 1
    claimed_owner = {**listing, "sourceId": "SRC-BROKER"}
    listings = [claimed_owner] if kind == "listing" else []
    candidates = [] if kind == "listing" else [
        {"listing": claimed_owner, "candidate_site": {"candidate_site_id": "C-NATIVE-SOURCE-TRUST",
                                                       "listing_id": listing["id"]}},
    ]
    result = IntakeMigrator(conn).backfill([], listings, candidates, tenant_id=tenant,
                                         source_id="SRC-591", resume=True, parser_release=parser_provenance())
    assert result["counts"][f"{kind}s_excluded"] == 0
    assert result["counts"]["quarantined"] == 1
    cur = conn.cursor()
    cur.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'")
    assert cur.fetchall() == [(f"legacy_{kind}",)]
    cur.execute("SELECT source_id FROM expansion.listings")
    assert cur.fetchall() == [("SRC-591",)]


@pytest.mark.parametrize("overrides", [
    {"address": None}, {"address": "   "}, {"rentPerMonth": 0}, {"rentPerMonth": -1},
    {"rentPerMonth": True}, {"rentPerMonth": "30000"}, {"rentPerMonth": float("nan")},
    {"rentPerMonth": float("inf")}, {"areaPing": 0}, {"areaPing": False}, {"areaPing": "18"},
    {"floor": "   "}, {"sourceListingId": False},
    {"rent_amount": 31000.0}, {"area_ping": 19.0}, {"source_listing_id": "conflicting-provider"},
    {"sourceUrl": False}, {"sourceUrl": 0}, {"sourceUrl": []},
    {"sourceUrl": "https://user:password@synthetic.example.invalid/listing"},
    {"sourceUrl": "https://synthetic.example.invalid/one", "originalUrl": "https://synthetic.example.invalid/two"},
    {"listing_status": "archived", "status": "active"},
    {"listing_status": "inactive"}, {"listing_status": "leased"},
    {"listing_status": "manual_review"}, {"listing_status": "duplicate"}, {"listing_status": ""},
    {"sourceListingId": None, "snapshot_id": "SNAP-OPAQUE-NOT-A-URL"},
])
def test_backfill_invalid_native_material_or_identity_never_writes_partial_corpus(conn, overrides):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-NATIVE-QUALITY", "tenantId": tenant, "sourceId": "SRC-591",
        "sourceListingId": "synthetic-recorded-provider", "address": "Synthetic native quality address",
        "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active", **overrides}
    original = json.dumps(listing, sort_keys=True)
    migrator = IntakeMigrator(conn)
    result = migrator.backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    counts = result["counts"]
    assert counts["listings_received"] == counts["listings_quarantined"] == counts["quarantined"] == 1
    assert counts["listings_processed"] == counts["listings_excluded"] == 0
    assert json.dumps(listing, sort_keys=True) == original
    for table in ("identity.properties", "expansion.listings", "expansion.listing_revisions",
                  "expansion.listing_observations", "identity.source_identity_edges"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert conn.execute("SELECT source_kind,severity FROM workflow.reconciliation_findings WHERE severity='BLOCKING'").fetchall() == [("legacy_listing", "BLOCKING")]
    proof = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0]
    assert proof["listings_received"] == proof["listings"] + proof["listings_quarantined"] + proof["listings_excluded"]
    assert proof["listing_ids"] == []
    assert migrator.verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


def test_backfill_invalid_listing_blocks_dependent_candidate_without_a_dummy_target(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-INCOMPLETE-CANDIDATE", "sourceId": "SRC-591", "sourceListingId": "synthetic-incomplete",
        "listing_status": "active", "rentPerMonth": 30000.0, "areaPing": 18.0}
    candidate = {"id": "C-INCOMPLETE-TARGET", "listingId": listing["id"]}
    result = IntakeMigrator(conn).backfill([], [listing], [candidate], tenant_id=tenant, parser_release=parser_provenance())
    counts = result["counts"]
    assert counts["listings_quarantined"] == counts["candidates_quarantined"] == 1
    assert counts["listings_processed"] == counts["candidates_processed"] == 0
    assert counts["quarantined"] == 2
    for table in ("identity.properties", "expansion.listings", "expansion.listing_revisions",
                  "identity.source_identity_edges", "expansion.promotion_decisions", "expansion.candidate_sites"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert {row[0] for row in conn.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'").fetchall()} == {"legacy_listing", "legacy_candidate"}


@pytest.mark.parametrize("state,expected", [("active", "ACTIVE"), ("new", "ACTIVE"), ("watching", "ACTIVE"),
    ("CANDIDATE", "ACTIVE"), ("ARCHIVED", "ARCHIVED"), ("stale", "STALE"), ("removed", "REMOVED"),
    ("expired", "EXPIRED"), ("quarantined", "QUARANTINED")])
def test_backfill_keeps_recorded_workflow_separate_from_provider_material(conn, state, expected):
    from modules.external_data.application.assisted_intake import content_fingerprint
    from modules.listing.application.native_intake_assisted_entry_input import (
        NativeAssistedEntryFields,
    )

    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-RECORDED-WORKFLOW", "sourceId": "SRC-591", "sourceListingId": "synthetic-workflow",
        "address": "Synthetic workflow address", "listing_status": state, "rentPerMonth": 30000.0, "areaPing": 18.0, "floor": ""}
    result = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    assert result["counts"]["listings_processed"] == 1 and result["counts"]["quarantined"] == 0
    lifecycle, values, fingerprint = conn.execute("SELECT l.lifecycle_state,r.effective_values,r.material_fingerprint "
        "FROM expansion.listings l JOIN expansion.listing_revisions r ON r.listing_revision_id=l.current_revision_id").fetchone()
    assert lifecycle == expected
    assert "listingStatus" not in values and "floor" not in values
    assert NativeAssistedEntryFields.model_validate(values).values() == values
    assert fingerprint.strip() == content_fingerprint(values)


@pytest.mark.parametrize("identity,expected_url,provider", [
    ({"sourceUrl": "HTTPS://SYNTHETIC.EXAMPLE.INVALID:443/path?q=1", "originalUrl": "https://synthetic.example.invalid/path?q=1", "snapshot_id": "SNAP-OPAQUE"}, "https://synthetic.example.invalid/path?q=1", None),
    ({"snapshot_id": "https://synthetic.example.invalid/legacy-url"}, "https://synthetic.example.invalid/legacy-url", None),
    ({"snapshot_id": "SNAP-OPAQUE", "sourceListingId": "synthetic-provider"}, None, "synthetic-provider"),
])
def test_backfill_source_identity_uses_original_url_rule_without_fabricating_edges(conn, identity, expected_url, provider):
    from modules.listing.application.native_intake_url_identity import normalize_native_intake_url

    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-RECORDED-IDENTITY", "sourceId": "SRC-591", "listing_status": "active",
        "address": "Synthetic identity address", "rentPerMonth": 30000.0, "areaPing": 18.0, **identity}
    result = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    assert result["counts"]["listings_processed"] == 1 and result["counts"]["findings"] == 0
    key, url_hash = conn.execute("SELECT source_listing_id,canonical_url_sha256 FROM expansion.listings").fetchone()
    assert key == provider
    assert url_hash == (normalize_native_intake_url(expected_url).canonical_url_sha256 if expected_url else None)
    assert conn.execute("SELECT source_entity_id,match_strategy FROM identity.source_identity_edges").fetchall() == ([(provider, "EXACT_SOURCE_KEY")] if provider else [])
    evidence = conn.execute("SELECT evidence FROM expansion.listing_observations").fetchone()[0]
    assert evidence["legacy_recorded_identity"] == identity


@pytest.mark.parametrize("fault", ["address", "floor", "fingerprint", "revision", "json_string", "json_object_string"])
@pytest.mark.parametrize("resume_kind", ["listing", "candidate"])
def test_resume_cannot_certify_old_incompatible_revision_or_reconcile_candidate(conn, fault, resume_kind):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-RESUME-QUALITY", "sourceId": "SRC-591", "sourceListingId": "synthetic-resume-quality",
        "listing_status": "active", "address": "Synthetic resume quality address", "rentPerMonth": 30000.0, "areaPing": 18.0}
    intake = {**migration_input(), "stage": "READY", "matchResult": {"outcome": "NEW", "targetListingId": listing["id"]}}
    first = IntakeMigrator(conn).backfill([intake], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    assert first["counts"]["intakes_processed"] == first["counts"]["listings_processed"] == 1
    assert first["counts"]["findings"] == 0
    if fault == "address":
        conn.execute("UPDATE expansion.listing_revisions SET effective_values=effective_values-'address'")
    elif fault == "floor":
        conn.execute("UPDATE expansion.listing_revisions SET effective_values=jsonb_set(effective_values,'{floor}',to_jsonb(''::text))")
    elif fault == "fingerprint":
        conn.execute("UPDATE expansion.listing_revisions SET material_fingerprint=%s", ("f" * 64,))
    elif fault == "json_object_string":
        actual = conn.execute("SELECT effective_values FROM expansion.listing_revisions").fetchone()[0]
        conn.execute("UPDATE expansion.listing_revisions SET effective_values=to_jsonb(%s::text)", (json.dumps(actual),))
        assert conn.execute("SELECT jsonb_typeof(effective_values),effective_values->'address' FROM expansion.listing_revisions").fetchone() == ("string", None)
    elif fault == "json_string":
        conn.execute("UPDATE expansion.listing_revisions SET effective_values=%s::jsonb", (json.dumps("not a typed material object"),))
    else:
        conn.execute("UPDATE expansion.listings SET current_revision_id=NULL")
    conn.commit()
    tables = ("identity.properties", "expansion.listings", "expansion.listing_revisions", "expansion.listing_observations", "identity.source_identity_edges")
    before = {table: conn.execute(f"SELECT row_to_json(t) FROM {table} t").fetchall() for table in tables}
    candidates = [{"id": "C-RESUME-QUALITY", "listingId": listing["id"]}] if resume_kind == "candidate" else []
    second = IntakeMigrator(conn).backfill([], [listing] if resume_kind == "listing" else [], candidates,
        tenant_id=tenant, resume=True, parser_release=parser_provenance())
    assert second["counts"][f"{resume_kind}s_processed"] == second["counts"]["skipped_due_to_resume"] == 0
    assert second["counts"][f"{resume_kind}s_quarantined"] == 1
    assert second["counts"]["quarantined"] == 1
    assert {table: conn.execute(f"SELECT row_to_json(t) FROM {table} t").fetchall() for table in tables} == before
    assert conn.execute("SELECT count(*) FROM expansion.promotion_decisions").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites").fetchone()[0] == 0
    assert conn.execute("SELECT source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'").fetchall() == [(f"legacy_{resume_kind}",)]
    expected, actual = conn.execute("SELECT expected,actual FROM workflow.reconciliation_findings WHERE severity='BLOCKING'").fetchone()
    assert "native_current_revision" in expected and actual["errors"]


@pytest.mark.parametrize("resume_kind", ["listing", "candidate"])
def test_resume_record_counts_do_not_mislabel_repeated_valid_records_as_quarantine(conn, resume_kind):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-REPEATED-VALID", "sourceId": "SRC-591", "sourceListingId": "synthetic-repeated-valid",
        "listing_status": "active", "address": "Synthetic repeated valid address", "rentPerMonth": 30000.0, "areaPing": 18.0}
    candidate = {"id": "C-REPEATED-VALID", "listingId": listing["id"]}
    intake = {**migration_input(), "stage": "READY", "matchResult": {"outcome": "NEW", "targetListingId": listing["id"]}}
    first = IntakeMigrator(conn).backfill([intake], [listing], [candidate], tenant_id=tenant, parser_release=parser_provenance())
    assert first["counts"]["listings_processed"] == first["counts"]["candidates_processed"] == 1
    second = IntakeMigrator(conn).backfill([], [listing, listing] if resume_kind == "listing" else [],
        [candidate, candidate] if resume_kind == "candidate" else [], tenant_id=tenant, resume=True, parser_release=parser_provenance())
    counts = second["counts"]
    assert counts[f"{resume_kind}s_received"] == counts[f"{resume_kind}s_mapped_records"] == counts["skipped_due_to_resume"] == 2
    assert counts[f"{resume_kind}s_processed"] == 1
    assert counts[f"{resume_kind}s_quarantined"] == counts["quarantined"] == counts[f"{resume_kind}s_excluded"] == 0
    proof = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0]
    for kind in ("listing", "candidate"):
        assert proof[f"{kind}s_received"] == proof[f"{kind}s_mapped_records"] + proof[f"{kind}s_quarantined"] + proof[f"{kind}s_excluded"]
    assert conn.execute("SELECT count(*) FROM expansion.listing_revisions").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING'").fetchone()[0] == 0


@pytest.mark.parametrize("collision", ["PROPERTY_ADDRESS", "LEGACY_RECORD_KEY"])
def test_migration_target_mapping_is_tenant_owned_not_global_legacy_value(conn, collision):
    from uuid import uuid4

    tenants = ("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002")
    for index, tenant in enumerate(tenants):
        legacy_id = str(uuid4()) if collision == "PROPERTY_ADDRESS" else "synthetic-same-legacy-listing-key"
        address = "Synthetic cross-tenant same address" if collision == "PROPERTY_ADDRESS" else f"Synthetic tenant address {index}"
        listing = {"id": legacy_id, "tenantId": tenant, "sourceId": "SRC-591", "sourceListingId": "synthetic-same-provider-key",
            "address": address, "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
        result = IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
        assert result["counts"]["listings_processed"] == 1 and result["counts"]["findings"] == 0
    rows = conn.execute("SELECT tenant_id,listing_id,property_id FROM expansion.listings ORDER BY tenant_id").fetchall()
    assert len(rows) == 2 and {str(row[0]) for row in rows} == set(tenants)
    assert len({row[1] for row in rows}) == len({row[2] for row in rows}) == 2
    assert conn.execute("SELECT count(*) FROM expansion.listings l JOIN identity.properties p ON p.property_id=l.property_id WHERE l.tenant_id<>p.tenant_id").fetchone()[0] == 0


def test_migration_distinct_batches_never_overwrite_prior_partition_receipt(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    first = migration_input()
    second = {**migration_input(), "id": "IN-DIFFERENT-MIGRATION-BATCH"}
    a = IntakeMigrator(conn, migration_ref="synthetic-original-batch-A")
    b = IntakeMigrator(conn, migration_ref="synthetic-independent-batch-B")
    assert a.backfill([first], [], [], tenant_id=tenant, parser_release=parser_provenance())["counts"]["intakes_processed"] == 1
    original = conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE migration_id=%s AND severity='INFO'",
        (a.migration_ref,)).fetchone()[0]
    assert b.backfill([second], [], [], tenant_id=tenant, parser_release=parser_provenance())["counts"]["intakes_processed"] == 1
    assert conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE finding_id=%s", (original["finding_id"],)).fetchone()[0] == original
    receipts = conn.execute("SELECT finding_id,migration_id FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchall()
    assert len(receipts) == 2 and {row[1] for row in receipts} == {a.migration_ref, b.migration_ref}
    assert len({row[0] for row in receipts}) == 2


def test_migration_listing_only_rollback_uses_owned_mapping_and_retains_lineage(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    migrator = IntakeMigrator(conn, migration_ref="synthetic-listing-only-owned-rollback")
    listing = {"id": "L-LISTING-ONLY-OWNED-ROLLBACK", "sourceId": "SRC-591", "sourceListingId": "synthetic-owned-rollback",
        "address": "Synthetic listing-only rollback address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    first = migrator.backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    assert first["counts"]["intakes_processed"] == 0 and first["counts"]["listings_processed"] == 1
    assert conn.execute("SELECT count(*) FROM expansion.listings").fetchone()[0] == 1
    migrator.rollback_migration(isolated_copy=True, tenant_id=tenant)
    for table in ("expansion.listings", "expansion.listing_revisions", "expansion.listing_observations",
                  "identity.source_identity_edges", "identity.properties"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    receipts = conn.execute("SELECT expected,actual FROM workflow.reconciliation_findings WHERE migration_id=%s AND severity='INFO'",
        (migrator.migration_ref,)).fetchall()
    assert len(receipts) == 1, "Rollback must retain the original mapping and its rollback disposition"
    manifest = receipts[0][0]["mapping_manifest"]
    assert manifest["transformation_version"] == first["mapping_manifest"]["transformation_version"]
    assert manifest["sha256"] == first["mapping_manifest"]["sha256"]
    assert {entry["namespace"] for entry in manifest["entries"]} == {"listing", "property", "revision", "observation", "edge"}
    assert all(entry["created"] and len(entry["created_row_sha256"]) == 64 for entry in manifest["entries"])
    assert receipts[0][1]["rollback_disposition"] == "ROLLED_BACK" and receipts[0][1]["rolled_back_at"]


def test_migration_equal_addresses_do_not_automatically_merge_distinct_legacy_owners(conn):
    from uuid import uuid4

    tenant = "00000000-0000-0000-0000-000000000001"
    listings = [{"id": str(uuid4()), "sourceId": "SRC-591", "sourceListingId": f"synthetic-independent-owner-{index}",
        "address": "Synthetic ambiguous same-address building", "rentPerMonth": 30000.0 + index, "areaPing": 18.0,
        "listing_status": "active"} for index in range(2)]
    result = IntakeMigrator(conn).backfill([], listings, [], tenant_id=tenant, parser_release=parser_provenance())
    assert result["counts"]["listings_processed"] == 2
    assert conn.execute("SELECT count(DISTINCT property_id) FROM expansion.listings").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING' AND finding_type='AMBIGUOUS_IDENTITY'").fetchone()[0] >= 1


def test_migration_reused_targets_remain_owned_by_original_batch_until_reference_retired(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-REUSED-MAPPING", "sourceId": "SRC-591", "sourceListingId": "synthetic-reused-map",
        "address": "Synthetic reused owned target address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    original = IntakeMigrator(conn, migration_ref="synthetic-original-owner")
    reuse = IntakeMigrator(conn, migration_ref="synthetic-reusing-batch")
    assert original.backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())["counts"]["listings_processed"] == 1
    before = conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall()
    assert reuse.backfill([], [listing], [], tenant_id=tenant, resume=True, parser_release=parser_provenance())["counts"]["listings_processed"] == 1
    proof = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE migration_id=%s AND severity='INFO'",
        (reuse.migration_ref,)).fetchone()[0]
    assert len(proof["mapping_manifest"]["entries"]) == 1 and proof["mapping_manifest"]["entries"][0]["created"] is False
    with pytest.raises(ValueError, match="MIGRATION_MAPPING_TARGET_REUSED_BY_OTHER_BATCH"):
        original.rollback_migration(isolated_copy=True, tenant_id=tenant)
    assert conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall() == before
    assert reuse.rollback_migration(isolated_copy=True, tenant_id=tenant) == 0
    assert conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall() == before
    assert original.rollback_migration(isolated_copy=True, tenant_id=tenant) > 0
    assert conn.execute("SELECT count(*) FROM expansion.listings").fetchone()[0] == 0
    assert len(conn.execute("SELECT finding_id FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchall()) == 2


@pytest.mark.parametrize("fault", ["changed", "legal_hold"])
def test_migration_owned_rollback_cannot_delete_changed_or_actually_held_target(conn, fault):
    from uuid import uuid4

    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-PROTECTED-ROLLBACK", "sourceId": "SRC-591", "sourceListingId": "synthetic-protected-rollback",
        "address": "Synthetic protected rollback address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    migrator = IntakeMigrator(conn)
    assert migrator.backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())["counts"]["listings_processed"] == 1
    target = conn.execute("SELECT listing_id FROM expansion.listings").fetchone()[0]
    if fault == "changed":
        conn.execute("UPDATE expansion.listings SET version=version+1")
    else:
        conn.execute("INSERT INTO audit.legal_holds (legal_hold_id,tenant_id,subject_type,subject_id,reason,placed_by,approved_by) "
            "VALUES (%s,%s,'listing',%s,'Synthetic active custody test',%s,%s)", (str(uuid4()), tenant, target, str(uuid4()), str(uuid4())))
    conn.commit()
    tables = ("identity.properties", "expansion.listings", "expansion.listing_revisions", "expansion.listing_observations",
        "identity.source_identity_edges", "workflow.reconciliation_findings", "audit.legal_holds")
    before = {table: conn.execute(f"SELECT row_to_json(t) FROM {table} t ORDER BY row_to_json(t)::text").fetchall() for table in tables}
    with pytest.raises(ValueError, match="MIGRATION_ROLLBACK_TARGET_CHANGED_OR_MISSING|MIGRATION_ROLLBACK_LEGAL_HOLD"):
        migrator.rollback_migration(isolated_copy=True, tenant_id=tenant)
    assert {table: conn.execute(f"SELECT row_to_json(t) FROM {table} t ORDER BY row_to_json(t)::text").fetchall() for table in tables} == before


@pytest.mark.parametrize("fault", ["unversioned", "version", "retarget", "partition"])
def test_migration_manifest_must_match_real_batch_partition_and_controlled_transform(conn, fault):
    from modules.listing.application.native_intake_retrieval_policy import canonical_sha256

    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-MAPPING-PROVENANCE", "sourceId": "SRC-591", "sourceListingId": "synthetic-map-provenance",
        "address": "Synthetic mapping provenance address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    migrator = IntakeMigrator(conn)
    migrator.backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    finding, proof = conn.execute("SELECT finding_id,expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()
    if fault == "unversioned":
        proof.pop("mapping_manifest")
    elif fault == "partition":
        proof["selectors"]["source_id"] = "different-source-selector"
    else:
        manifest = proof["mapping_manifest"]
        if fault == "version":
            manifest["transformation_version"] = "unreviewed-other-transform"
        else:
            next(entry for entry in manifest["entries"] if entry["namespace"] == "listing")["target_id"] = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
        manifest["sha256"] = canonical_sha256({key: value for key, value in manifest.items() if key != "sha256"})
    conn.execute("UPDATE workflow.reconciliation_findings SET expected=%s::jsonb WHERE finding_id=%s", (json.dumps(proof), finding))
    conn.commit()
    before = conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall()
    with pytest.raises(ValueError, match="MIGRATION_MAPPING"):
        IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant, resume=True, parser_release=parser_provenance())
    assert conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall() == before
    with pytest.raises(ValueError, match="MIGRATION_MAPPING"):
        migrator.rollback_migration(isolated_copy=True, tenant_id=tenant)
    assert conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall() == before


def test_migration_typed_source_all_selector_is_distinct_from_unselected_partition(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    migrator = IntakeMigrator(conn)
    migrator.backfill([], [], [], tenant_id=tenant)
    original = conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE severity='INFO'").fetchone()[0]
    migrator.backfill([], [], [], tenant_id=tenant, source_id="ALL")
    assert conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE finding_id=%s", (original["finding_id"],)).fetchone()[0] == original
    proofs = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchall()
    assert len(proofs) == 2 and {row[0]["selectors"]["source_id"] for row in proofs} == {None, "ALL"}


def test_migration_same_uuid_legacy_keys_remain_tenant_and_kind_owned(conn):
    legacy_key = "ec0ee043-d3e0-4427-8157-64a17fb81b87"
    tenants = ("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002")
    mapped = []
    for index, tenant in enumerate(tenants):
        intake = {**migration_input(), "id": legacy_key, "tenantId": tenant, "stage": "READY",
            "matchResult": {"outcome": "NEW", "targetListingId": legacy_key}}
        listing = {"id": legacy_key, "tenantId": tenant, "sourceId": "SRC-591", "sourceListingId": "synthetic-same-uuid",
            "address": f"Synthetic UUID tenant {index}", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
        candidate = {"id": legacy_key, "tenantId": tenant, "listingId": legacy_key}
        result = IntakeMigrator(conn).backfill([intake], [listing], [candidate], tenant_id=tenant, parser_release=parser_provenance())
        assert result["counts"]["intakes_processed"] == result["counts"]["listings_processed"] == result["counts"]["candidates_processed"] == 1
        proof = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE tenant_id=%s AND severity='INFO'", (tenant,)).fetchone()[0]
        entries = proof["mapping_manifest"]["entries"]
        targets = {entry["target_id"] for entry in entries}
        assert legacy_key not in targets and len(targets) == len(entries)
        assert all(entry["preserve_uuid"] is False and entry["created"] is True for entry in entries)
        assert {entry["source_key"] for entry in entries if entry["namespace"] in {"intake", "listing", "candidate"}} == {legacy_key}
        mapped.append(targets)
    assert mapped[0].isdisjoint(mapped[1])
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites c JOIN expansion.listings l ON l.listing_id=c.source_listing_id WHERE l.tenant_id<>c.tenant_id").fetchone()[0] == 0


def test_migration_existing_target_without_recorded_binding_is_not_claimed(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = {"id": "L-UNPROVEN-EXISTING", "sourceId": "SRC-591", "sourceListingId": "synthetic-unproven",
        "address": "Synthetic unproven existing target", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant, parser_release=parser_provenance())
    conn.execute("DELETE FROM workflow.reconciliation_findings WHERE severity='INFO'")  # Deliberate missing provenance fault.
    conn.commit()
    before = conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall()
    with pytest.raises(ValueError, match="MIGRATION_MAPPING_EXISTING_TARGET_UNPROVEN"):
        IntakeMigrator(conn).backfill([], [listing], [], tenant_id=tenant, resume=True, parser_release=parser_provenance())
    assert conn.execute("SELECT row_to_json(l) FROM expansion.listings l").fetchall() == before
    assert conn.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0] == 0


def test_migration_same_batch_partition_overlap_resumes_against_public_manifest(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    rows = [migration_input(), {**migration_input(), "id": "IN-OVERLAP-AUG", "submittedAt": "2026-08-01T00:00:00Z",
        "capturedAt": "2026-08-01T00:01:00Z", "observedAt": "2026-08-01T00:01:00Z"}]
    for month, resume in (("2026-07", False), ("2026-08", False), ("2026-07", True)):
        result = IntakeMigrator(conn).backfill(rows, [], [], tenant_id=tenant, month=month, resume=resume,
            parser_release=parser_provenance())
        assert result["counts"]["intakes_processed"] == (0 if resume else 1)
        assert result["counts"]["skipped_due_to_resume"] == (1 if resume else 0)
    assert conn.execute("SELECT count(*) FROM intake.intakes").fetchone()[0] == 2
    proofs = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchall()
    assert len(proofs) == 2
    assert all(not any(key.startswith("_") for key in entry) for (proof,) in proofs for entry in proof["mapping_manifest"]["entries"])


@pytest.mark.parametrize("column", ["expected", "actual"])
def test_migration_jsonb_string_wrapped_proof_is_not_a_typed_manifest(conn, column):
    tenant = "00000000-0000-0000-0000-000000000001"
    intake = migration_input()
    migration = IntakeMigrator(conn)
    migration.backfill([intake], [], [], tenant_id=tenant, parser_release=parser_provenance())
    proof = conn.execute(f"SELECT {column} FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0]
    conn.execute(f"UPDATE workflow.reconciliation_findings SET {column}=%s::jsonb WHERE severity='INFO'", (json.dumps(json.dumps(proof)),))
    conn.commit()
    before = conn.execute("SELECT row_to_json(i) FROM intake.intakes i").fetchall()
    with pytest.raises(ValueError, match="MIGRATION_MAPPING_TYPED_OBJECT_REQUIRED"):
        IntakeMigrator(conn).backfill([intake], [], [], tenant_id=tenant, resume=True, parser_release=parser_provenance())
    with pytest.raises(ValueError, match="MIGRATION_MAPPING_TYPED_OBJECT_REQUIRED"):
        migration.rollback_migration(isolated_copy=True, tenant_id=tenant)
    assert conn.execute("SELECT row_to_json(i) FROM intake.intakes i").fetchall() == before


def test_migration_rollback_requires_copy_and_retains_resolved_finding_and_timezone_independence(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    migration = IntakeMigrator(conn)
    migration.backfill([migration_input()], [], [], tenant_id=tenant, parser_release=parser_provenance())
    migration._create_finding(tenant, "snapshot", "synthetic-human-disposition", [], "MISSING_EVIDENCE", "WARNING",
        {"synthetic": "reviewed history"}, {"synthetic": "retained"})
    conn.execute("UPDATE workflow.reconciliation_findings SET status='RESOLVED',resolution_reason='Synthetic existing human disposition' WHERE severity<>'INFO'")
    conn.commit()
    findings = conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE severity<>'INFO'").fetchall()
    assert len(findings) == 1 and findings[0][0]["resolution_reason"] == "Synthetic existing human disposition"
    with pytest.raises(ValueError, match="MIGRATION_ISOLATED_COPY_REQUIRED"):
        migration.rollback_migration(tenant_id=tenant)
    assert conn.execute("SELECT count(*) FROM intake.intakes").fetchone()[0] == 1
    conn.execute("SET TIME ZONE 'Asia/Taipei'")
    assert migration.rollback_migration(isolated_copy=True, tenant_id=tenant) > 0
    conn.execute("SET TIME ZONE 'UTC'")  # Compare JSON rendering in the original session zone.
    assert conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE severity<>'INFO'").fetchall() == findings
    assert conn.execute("SELECT actual FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0]["rollback_disposition"] == "ROLLED_BACK"
    assert migration.rollback_migration(isolated_copy=True, tenant_id=tenant) == 0
    from psycopg.pq import TransactionStatus

    assert conn.info.transaction_status == TransactionStatus.IDLE


def test_migration_dropped_missing_match_candidate_hint_is_not_an_accepted_mapping(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    intake = {**migration_input(), "matchResult": {"outcome": "POSSIBLE_MATCH", "candidates": [
        {"listing_id": "synthetic-missing-listing", "confidence": 0.5, "evidence": {"original": "unresolved hint"}}]}}
    result = IntakeMigrator(conn).backfill([intake], [], [], tenant_id=tenant, parser_release=parser_provenance())
    assert result["counts"]["intakes_processed"] == 1
    assert conn.execute("SELECT listing_id,evidence FROM identity.match_candidates").fetchall() == [(None, {"original": "unresolved hint"})]
    proof = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0]
    assert all(entry["namespace"] != "listing" for entry in proof["mapping_manifest"]["entries"])
    assert conn.execute("SELECT status FROM identity.match_cases").fetchone()[0] == "PENDING_REVIEW"


def test_migration_new_batch_cannot_bypass_unversioned_tenant_history(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    first = IntakeMigrator(conn, migration_ref="synthetic-unversioned-existing-history")
    first.backfill([migration_input()], [], [], tenant_id=tenant, parser_release=parser_provenance())
    conn.execute("UPDATE workflow.reconciliation_findings SET expected=expected-'mapping_manifest' WHERE severity='INFO'")
    conn.commit()
    before = conn.execute("SELECT row_to_json(i) FROM intake.intakes i").fetchall()
    new_input = {**migration_input(), "id": "IN-NEW-BATCH-AFTER-UNVERSIONED"}
    with pytest.raises(ValueError, match="MIGRATION_MAPPING_MANIFEST_REQUIRED"):
        IntakeMigrator(conn, migration_ref="synthetic-different-batch-cannot-bypass").backfill(
            [new_input], [], [], tenant_id=tenant, parser_release=parser_provenance())
    assert conn.execute("SELECT row_to_json(i) FROM intake.intakes i").fetchall() == before
    assert conn.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0] == 1


def test_inventory_non_uuid_bridge_is_unknown_instead_of_a_second_legacy_mapping(inventory_db):
    database, engine, role = inventory_db
    save_inventory_document(engine, migration_input(True), bridge=True)
    result = run_inventory_cli(database, role, expected_exit=1)
    assert result["models"]["bridge_documents"]["counts"] == {"observed": 1, "selected": 0, "excluded": 0, "unknown": 1}
    assert result["models"]["bridge_documents"]["findings"] == {"MISSING_EVIDENCE:id": 1}
    assert result["logical_ids"]["selected_union"] is None


@pytest.mark.parametrize("same_tenant", [True, False])
def test_migration_copy_refuses_native_job_history_without_treating_terminal_as_unadopted(conn, same_tenant):
    from uuid import uuid4

    tenant = "00000000-0000-0000-0000-000000000001"
    other = "00000000-0000-0000-0000-000000000002"
    migration = IntakeMigrator(conn)
    migration.backfill([migration_input()], [], [], tenant_id=tenant, parser_release=parser_provenance())
    job_tenant = tenant if same_tenant else other
    if not same_tenant:
        migration.backfill([{**migration_input(), "tenantId": other}], [], [], tenant_id=other, parser_release=parser_provenance())
    target = mapped_id(conn, "intake", migration_input()["id"], tenant=job_tenant)
    conn.execute("INSERT INTO workflow.jobs (job_id,tenant_id,job_type,aggregate_type,aggregate_id,status,checkpoint,max_attempts,timeout_at,payload,correlation_id) "
        "VALUES (%s,%s,'native-intake-start','intake',%s,'SUCCEEDED','completed',3,now()+interval '1 day',%s::jsonb,%s)",
        (str(uuid4()), job_tenant, target, json.dumps({"intake_id": target, "tenant_id": job_tenant}), str(uuid4())))
    conn.commit()
    before = conn.execute("SELECT row_to_json(j) FROM workflow.jobs j").fetchall()
    if same_tenant:
        proof = conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE tenant_id=%s", (tenant,)).fetchall()
        with pytest.raises(ValueError, match="MIGRATION_UNSUPPORTED_NATIVE_HISTORY_IN_COPY"):
            migration.rollback_migration(isolated_copy=True, tenant_id=tenant)
        assert conn.execute("SELECT row_to_json(f) FROM workflow.reconciliation_findings f WHERE tenant_id=%s", (tenant,)).fetchall() == proof
        assert conn.execute("SELECT count(*) FROM intake.intakes WHERE tenant_id=%s", (tenant,)).fetchone()[0] == 1
    else:
        assert migration.rollback_migration(isolated_copy=True, tenant_id=tenant) > 0
        assert conn.execute("SELECT count(*) FROM intake.intakes WHERE tenant_id=%s", (tenant,)).fetchone()[0] == 0
        assert str(conn.execute("SELECT intake_id FROM intake.intakes WHERE tenant_id=%s", (other,)).fetchone()[0]) == target
    assert conn.execute("SELECT row_to_json(j) FROM workflow.jobs j").fetchall() == before


@pytest.mark.parametrize("fault", ["missing_id", "mismatched_id", "native_wrapper", "related_valid_event"])
def test_migration_copy_unowned_legacy_event_must_have_original_shape_and_binding(conn, fault):
    from uuid import uuid4

    tenant = "00000000-0000-0000-0000-000000000001"
    intake = {**migration_input(), "stage": "READY", "matchResult": {"outcome": "NEW", "targetListingId": "L-COPY-EVENT"}}
    listing = {"id": "L-COPY-EVENT", "sourceId": "SRC-591", "sourceListingId": "synthetic-copy-event",
        "address": "Synthetic copy event address", "rentPerMonth": 30000.0, "areaPing": 18.0, "listing_status": "active"}
    migration = IntakeMigrator(conn)
    migration.backfill([intake], [listing], [{"id": "C-COPY-EVENT", "listingId": listing["id"]}],
        tenant_id=tenant, parser_release=parser_provenance())
    own = mapped_id(conn, "candidate", "C-COPY-EVENT")
    aggregate = own if fault == "related_valid_event" else str(uuid4())
    payload = {"candidate_site_id": aggregate, "status": "CANDIDATE"}
    if fault == "missing_id":
        payload.pop("candidate_site_id")
    elif fault == "mismatched_id":
        payload["candidate_site_id"] = str(uuid4())
    elif fault == "native_wrapper":
        payload = {"event_type": "CandidateSitePromoted", "payload": payload}
    conn.execute("INSERT INTO workflow.outbox_events (outbox_event_id,tenant_id,event_id,event_type,event_version,"
        "aggregate_type,aggregate_id,aggregate_version,partition_key,payload,correlation_id,occurred_at,retention_until) "
        "VALUES (%s,%s,%s,'CandidateSitePromoted',1,'CandidateSite',%s,2,%s,%s::jsonb,%s,now(),now())",
        (str(uuid4()), tenant, str(uuid4()), aggregate, tenant, json.dumps(payload), str(uuid4())))
    conn.commit()
    tables = ("expansion.listings", "expansion.candidate_sites", "workflow.outbox_events", "workflow.reconciliation_findings")
    before = {table: conn.execute(f"SELECT row_to_json(t) FROM {table} t ORDER BY row_to_json(t)::text").fetchall() for table in tables}
    error = "MIGRATION_COPY_TARGET_HAS_UNOWNED_EVENT" if fault == "related_valid_event" else "MIGRATION_UNSUPPORTED_NATIVE_HISTORY_IN_COPY"
    with pytest.raises(ValueError, match=error):
        migration.rollback_migration(isolated_copy=True, tenant_id=tenant)
    assert {table: conn.execute(f"SELECT row_to_json(t) FROM {table} t ORDER BY row_to_json(t)::text").fetchall() for table in tables} == before


def _intake_untouched(database) -> bool:
    with database.connect() as connection:
        row = connection.execute(
            "SELECT to_regnamespace('odp_runtime'), to_regnamespace('listing'), to_regnamespace('identity')"
        ).fetchone()
    return tuple(row) == (None, None, None)


@pytest.mark.parametrize(
    ("variables", "message"),
    [
        ({"ODAY_EXPECTED_DATABASE": "oday_r1783", "ODAY_EXPECTED_DB_USER": "postgres"}, "Session database"),
        ({"ODAY_EXPECTED_DB_USER": "oday_r1783"}, "must both be set"),
    ],
)
def test_assisted_intake_upgrade_checks_session_target_before_its_first_write(
    intake_blank_db, monkeypatch, variables, message,
) -> None:
    from shared.infrastructure.persistence.assisted_listing_intake import (
        AssistedIntakeSchemaError,
        apply_upgrade_to_database,
    )

    for name in ("ODAY_EXPECTED_DATABASE", "ODAY_EXPECTED_DB_USER"):
        monkeypatch.delenv(name, raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(AssistedIntakeSchemaError, match=message):
        apply_upgrade_to_database(intake_blank_db.url())
    assert _intake_untouched(intake_blank_db)


def test_assisted_intake_upgrade_proceeds_on_the_approved_session_target(
    intake_blank_db, monkeypatch,
) -> None:
    from shared.infrastructure.persistence.assisted_listing_intake import (
        apply_upgrade_to_database,
    )

    monkeypatch.setenv("ODAY_EXPECTED_DATABASE", intake_blank_db.dbname)
    monkeypatch.setenv("ODAY_EXPECTED_DB_USER", "postgres")

    apply_upgrade_to_database(intake_blank_db.url())
    assert not _intake_untouched(intake_blank_db)


def _shared_url_intake(
    intake_id: str,
    source_id: str,
    *,
    tenant_id: str = "00000000-0000-0000-0000-000000000001",
    url: str | None = "https://591.com.tw/shared-url.html",
    target_listing_id: str | None = None,
    intake_method: str = "URL",
) -> dict:
    row = {
        **synthetic_history(intake_id, {"synthetic_intake": intake_id}),
        "id": intake_id,
        "tenantId": tenant_id,
        "sourceId": source_id,
        "intakeMethod": intake_method,
        "originalUrl": url,
        "canonicalUrl": url,
        "sourcePolicyState": "APPROVED_RETRIEVAL",
        "heatZoneId": ensure_uuid("HZ-SHARED-URL"),
    }
    if target_listing_id is not None:
        row["matchResult"] = {"outcome": "NEW", "confidence": 1.0, "targetListingId": target_listing_id}
    return row


def _shared_url_listing(
    listing_id: str,
    source_id: str,
    provider_id: str,
    *,
    tenant_id: str = "00000000-0000-0000-0000-000000000001",
    url: str | None = "https://591.com.tw/shared-url.html",
) -> dict:
    row = {
        "id": listing_id,
        "tenantId": tenant_id,
        "sourceId": source_id,
        "sourceListingId": provider_id,
        "address": f"Synthetic address {listing_id}",
        "rentPerMonth": 30000.0,
        "areaPing": 18.0,
        "listing_status": "active",
    }
    if url is not None:
        row["sourceUrl"] = url
    return row


def _assert_candidate_denominator(counts: dict, proof: dict | None = None) -> None:
    assert (
        counts["candidates_received"]
        == counts["candidates_mapped_records"] + counts["candidates_quarantined"] + counts["candidates_excluded"]
    )
    if proof is not None:
        assert (
            proof["candidates_received"]
            == proof["candidates_mapped_records"] + proof["candidates_quarantined"] + proof["candidates_excluded"]
        )


def _insert_canonical_intake(
    conn,
    *,
    tenant_id: str,
    intake_id: str,
    source_id: str | None,
    url_sha: str | None,
    resolved_listing_id: str | None = None,
    original_url: str | None = None,
) -> None:
    import sqlite3

    is_sqlite = isinstance(conn, sqlite3.Connection)
    table = "intakes" if is_sqlite else "intake.intakes"
    ph = "?" if is_sqlite else "%s"
    if not is_sqlite:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
    if source_id is not None and not is_sqlite:
        conn.execute(
            "INSERT INTO intake.source_registry (source_id, display_name, retrieval_mode, canonicalization_rule_version, "
            "allowed_hosts, policy_owner_subject_id, version) VALUES (%s, %s, 'APPROVED_RETRIEVAL', 'v1.0', %s, %s, 1) "
            "ON CONFLICT (source_id) DO NOTHING",
            (source_id, source_id, [], ensure_uuid("system")),
        )
    elif source_id is not None and is_sqlite:
        conn.execute(
            "INSERT OR IGNORE INTO source_registry (source_id, display_name, retrieval_mode, canonicalization_rule_version, "
            "allowed_hosts, policy_owner_subject_id, version) VALUES (?, ?, 'APPROVED_RETRIEVAL', 'v1.0', '[]', ?, 1)",
            (source_id, source_id, ensure_uuid("system")),
        )
    sql = (
        f"INSERT INTO {table} ("
        "intake_id, tenant_id, heat_zone_id, submitter_subject_id, intake_method, "
        "original_url, canonical_url, canonical_url_sha256, source_id, source_policy_state, "
        "processing_state, resolved_listing_id, correlation_id, version, submitted_at, last_transition_at"
        f") VALUES ({', '.join([ph] * 16)})"
    )
    conn.execute(
        sql,
        (
            intake_id,
            tenant_id,
            ensure_uuid("HZ-SYNTH"),
            ensure_uuid("10000000-0000-0000-0000-000000000001"),
            "URL" if original_url else "MANUAL",
            original_url,
            original_url,
            url_sha,
            source_id,
            "APPROVED_RETRIEVAL",
            "READY",
            resolved_listing_id,
            ensure_uuid(f"corr-{intake_id}"),
            1,
            "2026-07-14T06:10:00Z",
            "2026-07-14T06:10:00Z",
        ),
    )
    conn.commit()


@pytest.mark.parametrize("resolved", [True, False])
@pytest.mark.parametrize("order", ["first_then_second", "second_then_first"])
@pytest.mark.parametrize("separate_batches", [False, True])
def test_backfill_cross_source_same_url_order_independent_pg(conn, resolved, order, separate_batches):
    tenant = "00000000-0000-0000-0000-000000000001"
    in1 = _shared_url_intake("IN-1", "SRC-591", target_listing_id="L-1" if resolved else None)
    in2 = _shared_url_intake("IN-2", "SRC-BROKER", target_listing_id="L-2" if resolved else None)
    l1 = _shared_url_listing("L-1", "SRC-591", "prov-1")
    l2 = _shared_url_listing("L-2", "SRC-BROKER", "prov-2")
    c1 = {"id": "CS-1", "listingId": "L-1"}
    c2 = {"id": "CS-2", "listingId": "L-2"}

    intakes_seq = [in1, in2] if order == "first_then_second" else [in2, in1]
    listings_seq = [l1, l2] if order == "first_then_second" else [l2, l1]
    cands_seq = [c1, c2] if order == "first_then_second" else [c2, c1]

    migrator = IntakeMigrator(conn)
    if separate_batches:
        first_src = intakes_seq[0]["sourceId"]
        second_src = intakes_seq[1]["sourceId"]
        r1 = migrator.backfill(
            [intakes_seq[0]], [listings_seq[0]], [], tenant_id=tenant, source_id=first_src
        )
        r2 = migrator.backfill(
            [intakes_seq[1]], [listings_seq[1]], [], tenant_id=tenant, source_id=second_src
        )
        assert r1["counts"]["intakes_processed"] == r2["counts"]["intakes_processed"] == 1
        c_first = migrator.backfill(
            [intakes_seq[0]], [listings_seq[0]], [cands_seq[0]], tenant_id=tenant, source_id=first_src, resume=True
        )
        c_second = migrator.backfill(
            [intakes_seq[1]], [listings_seq[1]], [cands_seq[1]], tenant_id=tenant, source_id=second_src, resume=True
        )
        assert c_first["counts"]["candidates_processed"] == c_second["counts"]["candidates_processed"] == 1
        assert c_first["counts"]["candidates_quarantined"] == c_second["counts"]["candidates_quarantined"] == 0
        assert c_first["counts"]["candidates_mapped_records"] == c_second["counts"]["candidates_mapped_records"] == 1
        _assert_candidate_denominator(c_first["counts"])
        _assert_candidate_denominator(c_second["counts"])
    else:
        res = migrator.backfill(intakes_seq, listings_seq, cands_seq, tenant_id=tenant)
        assert res["counts"]["candidates_processed"] == 2
        assert res["counts"]["candidates_quarantined"] == 0
        assert res["counts"]["candidates_excluded"] == 0
        assert res["counts"]["candidates_mapped_records"] == 2
        _assert_candidate_denominator(res["counts"])

    expected_in1 = mapped_id(conn, "intake", "IN-1")
    expected_in2 = mapped_id(conn, "intake", "IN-2")
    expected_l1 = mapped_id(conn, "listing", "L-1")
    expected_l2 = mapped_id(conn, "listing", "L-2")

    rows = conn.execute(
        "SELECT l.source_id, p.listing_id, p.intake_id, i.source_id, c.source_listing_id, c.property_id, p.property_id "
        "FROM expansion.promotion_decisions p "
        "JOIN expansion.listings l ON l.listing_id = p.listing_id AND l.tenant_id = p.tenant_id "
        "JOIN intake.intakes i ON i.intake_id = p.intake_id AND i.tenant_id = p.tenant_id "
        "JOIN expansion.candidate_sites c ON c.promotion_decision_id = p.promotion_decision_id AND c.tenant_id = p.tenant_id "
        "ORDER BY l.source_id"
    ).fetchall()
    assert len(rows) == 2
    by_src = {r[0]: r for r in rows}
    assert str(by_src["SRC-591"][1]) == expected_l1
    assert str(by_src["SRC-591"][2]) == expected_in1
    assert by_src["SRC-591"][3] == "SRC-591"
    assert str(by_src["SRC-591"][4]) == expected_l1
    assert by_src["SRC-591"][5] == by_src["SRC-591"][6]

    assert str(by_src["SRC-BROKER"][1]) == expected_l2
    assert str(by_src["SRC-BROKER"][2]) == expected_in2
    assert by_src["SRC-BROKER"][3] == "SRC-BROKER"
    assert str(by_src["SRC-BROKER"][4]) == expected_l2
    assert by_src["SRC-BROKER"][5] == by_src["SRC-BROKER"][6]

    assert conn.execute("SELECT count(*) FROM workflow.outbox_events").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM audit.audit_events").fetchone()[0] == 2

    if separate_batches:
        for i_row, l_row, c_row in zip(intakes_seq, listings_seq, cands_seq, strict=True):
            resumed = IntakeMigrator(conn).backfill(
                [i_row], [l_row], [c_row], tenant_id=tenant, source_id=i_row["sourceId"], resume=True
            )
            assert resumed["counts"]["skipped_due_to_resume"] == 3
            assert resumed["counts"]["candidates_mapped_records"] == 1
            assert resumed["counts"]["candidates_quarantined"] == 0
            _assert_candidate_denominator(resumed["counts"])
    else:
        resumed = IntakeMigrator(conn).backfill(
            intakes_seq, listings_seq, cands_seq, tenant_id=tenant, resume=True
        )
        assert resumed["counts"]["skipped_due_to_resume"] == 6
        assert resumed["counts"]["candidates_mapped_records"] == 2
        assert resumed["counts"]["candidates_quarantined"] == 0
        _assert_candidate_denominator(resumed["counts"])

    verify = IntakeMigrator(conn).verify_shadow_comparison(tenant)
    assert verify["blocking_findings"] == 0
    assert verify["shadow_comparison_success"] is True

    assert migrator.rollback_migration(isolated_copy=True, tenant_id=tenant) > 0
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM expansion.promotion_decisions").fetchone()[0] == 0


@pytest.mark.parametrize("resolved", [True, False])
@pytest.mark.parametrize("order", ["first_then_second", "second_then_first"])
def test_backfill_cross_source_same_url_order_independent_sqlite(resolved, order):
    import sqlite3

    tenant = "00000000-0000-0000-0000-000000000001"
    in1 = _shared_url_intake("IN-1", "SRC-591", target_listing_id="L-1" if resolved else None)
    in2 = _shared_url_intake("IN-2", "SRC-BROKER", target_listing_id="L-2" if resolved else None)
    l1 = _shared_url_listing("L-1", "SRC-591", "prov-1")
    l2 = _shared_url_listing("L-2", "SRC-BROKER", "prov-2")
    c1 = {"id": "CS-1", "listingId": "L-1"}
    c2 = {"id": "CS-2", "listingId": "L-2"}

    intakes_seq = [in1, in2] if order == "first_then_second" else [in2, in1]
    listings_seq = [l1, l2] if order == "first_then_second" else [l2, l1]
    cands_seq = [c1, c2] if order == "first_then_second" else [c2, c1]

    conn = sqlite3.connect(":memory:")
    try:
        migrator = IntakeMigrator(conn)
        res = migrator.backfill(intakes_seq, listings_seq, cands_seq, tenant_id=tenant)
        assert res["counts"]["candidates_processed"] == 2
        assert res["counts"]["candidates_quarantined"] == 0
        _assert_candidate_denominator(res["counts"])
        rows = conn.execute(
            "SELECT l.source_id, i.source_id, p.intake_id "
            "FROM promotion_decisions p "
            "JOIN listings l ON l.listing_id = p.listing_id "
            "JOIN intakes i ON i.intake_id = p.intake_id "
            "ORDER BY l.source_id"
        ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [("SRC-591", "SRC-591"), ("SRC-BROKER", "SRC-BROKER")]
        verify = IntakeMigrator(conn).verify_shadow_comparison(tenant)
        assert verify["shadow_comparison_success"] is True
        assert verify["blocking_findings"] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("mode", ["resolved_two_intakes", "unlinked_same_source_two_intakes"])
@pytest.mark.parametrize("order", ["a_then_b", "b_then_a"])
def test_backfill_multiple_intakes_for_same_listing_blocked_ambiguous(conn, mode, order):
    tenant = "00000000-0000-0000-0000-000000000001"
    target = "L-AMBIG" if mode == "resolved_two_intakes" else None
    in_a = _shared_url_intake("IN-AMB-A", "SRC-591", target_listing_id=target)
    in_b = _shared_url_intake("IN-AMB-B", "SRC-591", target_listing_id=target)
    intakes_seq = [in_a, in_b] if order == "a_then_b" else [in_b, in_a]
    listing = _shared_url_listing("L-AMBIG", "SRC-591", "prov-amb")
    candidate = {"id": "CS-AMB", "listingId": "L-AMBIG"}

    res = IntakeMigrator(conn).backfill(intakes_seq, [listing], [candidate], tenant_id=tenant)
    assert res["counts"]["candidates_processed"] == 0
    assert res["counts"]["candidates_quarantined"] == 1
    assert res["counts"]["candidates_mapped_records"] == 0
    _assert_candidate_denominator(res["counts"])
    for table in ("expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events", "audit.audit_events"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    findings = conn.execute(
        "SELECT finding_type, severity, source_kind, actual FROM workflow.reconciliation_findings WHERE severity='BLOCKING'"
    ).fetchall()
    assert len(findings) == 1
    assert findings[0][0:3] == ("AMBIGUOUS_IDENTITY", "BLOCKING", "legacy_candidate")
    expected_ids = sorted([mapped_id(conn, "intake", "IN-AMB-A"), mapped_id(conn, "intake", "IN-AMB-B")])
    assert findings[0][3]["matching_intake_ids"] == expected_ids
    verify = IntakeMigrator(conn).verify_shadow_comparison(tenant)
    assert verify["shadow_comparison_success"] is False
    assert verify["blocking_findings"] >= 1


def test_backfill_candidate_without_url_explicit_vs_unlinked(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    in_exp = _shared_url_intake(
        "IN-NOURL-EXP", "SRC-591", url=None, target_listing_id="L-NOURL-EXP", intake_method="MANUAL"
    )
    in_unl = _shared_url_intake(
        "IN-NOURL-UNL", "SRC-591", url=None, target_listing_id=None, intake_method="MANUAL"
    )
    l_exp = _shared_url_listing("L-NOURL-EXP", "SRC-591", "prov-nourl-exp", url=None)
    l_unl = _shared_url_listing("L-NOURL-UNL", "SRC-591", "prov-nourl-unl", url=None)
    c_exp = {"id": "CS-NOURL-EXP", "listingId": "L-NOURL-EXP"}
    c_unl = {"id": "CS-NOURL-UNL", "listingId": "L-NOURL-UNL"}

    res = IntakeMigrator(conn).backfill([in_exp, in_unl], [l_exp, l_unl], [c_exp, c_unl], tenant_id=tenant)
    assert res["counts"]["candidates_received"] == 2
    assert res["counts"]["candidates_mapped_records"] == 1
    assert res["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(res["counts"])

    bound = conn.execute("SELECT listing_id, intake_id FROM expansion.promotion_decisions").fetchall()
    assert [(str(r[0]), str(r[1])) for r in bound] == [
        (mapped_id(conn, "listing", "L-NOURL-EXP"), mapped_id(conn, "intake", "IN-NOURL-EXP"))
    ]
    findings = conn.execute(
        "SELECT source_id, finding_type FROM workflow.reconciliation_findings WHERE severity='BLOCKING'"
    ).fetchall()
    assert findings == [("CS-NOURL-UNL", "ORPHAN_REFERENCE")]
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


@pytest.mark.parametrize("case", ["resolved_missing_source", "url_missing_source_only", "url_missing_source_alongside_valid"])
def test_backfill_candidate_intake_missing_source_blocked(conn, case):
    tenant = "00000000-0000-0000-0000-000000000001"
    url = "https://591.com.tw/shared-url.html"
    listing = _shared_url_listing("L-MISSRC", "SRC-591", "prov-missrc", url=url)
    migrator = IntakeMigrator(conn)
    intakes = []
    if case == "url_missing_source_alongside_valid":
        intakes.append(_shared_url_intake("IN-VALID-URL", "SRC-591", url=url, target_listing_id=None))
    setup = migrator.backfill(intakes, [listing], [], tenant_id=tenant)
    assert setup["counts"]["listings_processed"] == 1
    listing_uuid = mapped_id(conn, "listing", "L-MISSRC")
    url_sha = conn.execute(
        "SELECT canonical_url_sha256 FROM expansion.listings WHERE listing_id = %s", (listing_uuid,)
    ).fetchone()[0]
    _insert_canonical_intake(
        conn,
        tenant_id=tenant,
        intake_id=ensure_uuid("IN-MISSING-SOURCE-RAW"),
        source_id=None,
        url_sha=url_sha,
        resolved_listing_id=listing_uuid if case == "resolved_missing_source" else None,
        original_url=url,
    )

    res = IntakeMigrator(conn).backfill([], [], [{"id": "CS-MISSRC", "listingId": "L-MISSRC"}], tenant_id=tenant)
    assert res["counts"]["candidates_processed"] == 0
    assert res["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(res["counts"])
    for table in ("expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events", "audit.audit_events"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    findings = conn.execute(
        "SELECT finding_type, source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'"
    ).fetchall()
    assert findings == [("MISSING_EVIDENCE", "legacy_candidate")]
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


def test_backfill_candidate_cross_tenant_same_url_isolated(conn):
    tenant_a = "00000000-0000-0000-0000-000000000001"
    tenant_b = "00000000-0000-0000-0000-000000000002"
    url = "https://591.com.tw/shared-url.html"

    res_a = IntakeMigrator(conn).backfill(
        [_shared_url_intake("IN-TENANT", "SRC-591", tenant_id=tenant_a, url=url, target_listing_id="L-TENANT")],
        [_shared_url_listing("L-TENANT", "SRC-591", "prov-tenant", tenant_id=tenant_a, url=url)],
        [{"id": "CS-TENANT", "tenantId": tenant_a, "listingId": "L-TENANT"}],
        tenant_id=tenant_a,
    )
    assert res_a["counts"]["candidates_processed"] == 1

    res_b = IntakeMigrator(conn).backfill(
        [],
        [_shared_url_listing("L-TENANT", "SRC-591", "prov-tenant", tenant_id=tenant_b, url=url)],
        [{"id": "CS-TENANT", "tenantId": tenant_b, "listingId": "L-TENANT"}],
        tenant_id=tenant_b,
    )
    assert res_b["counts"]["candidates_processed"] == 0
    assert res_b["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(res_b["counts"])
    assert conn.execute("SELECT count(*) FROM expansion.promotion_decisions WHERE tenant_id=%s", (tenant_b,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites WHERE tenant_id=%s", (tenant_b,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM expansion.candidate_sites WHERE tenant_id=%s", (tenant_a,)).fetchone()[0] == 1
    b_findings = conn.execute(
        "SELECT finding_type FROM workflow.reconciliation_findings WHERE tenant_id=%s AND severity='BLOCKING'",
        (tenant_b,),
    ).fetchall()
    assert b_findings == [("ORPHAN_REFERENCE",)]
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant_a)["shadow_comparison_success"] is True
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant_b)["shadow_comparison_success"] is False


def test_backfill_candidate_url_intake_bound_to_other_listing_not_reused(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    url = "https://591.com.tw/shared-url.html"
    intake = _shared_url_intake("IN-OTHER-BOUND", "SRC-591", url=url, target_listing_id="L-OTHER")
    # expansion.listings has UNIQUE(tenant_id, source_id, canonical_url_sha256); L-OTHER is bound
    # explicitly via resolved_listing_id while L-TARGET carries the same canonical URL hash.
    l_other = _shared_url_listing("L-OTHER", "SRC-591", "prov-other", url=None)
    l_target = _shared_url_listing("L-TARGET", "SRC-591", "prov-target", url=url)

    res = IntakeMigrator(conn).backfill(
        [intake], [l_other, l_target], [{"id": "CS-TARGET", "listingId": "L-TARGET"}], tenant_id=tenant
    )
    assert res["counts"]["candidates_processed"] == 0
    assert res["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(res["counts"])
    for table in ("expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events", "audit.audit_events"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    findings = conn.execute(
        "SELECT finding_type, actual FROM workflow.reconciliation_findings WHERE severity='BLOCKING'"
    ).fetchall()
    assert len(findings) == 1
    assert findings[0][0] == "ORPHAN_REFERENCE"
    assert findings[0][1]["other_listing_intake_ids"] == [mapped_id(conn, "intake", "IN-OTHER-BOUND")]
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


def test_backfill_candidate_with_no_available_intake_blocked_before_duplicate_check(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    listing = _shared_url_listing("L-NO-INTAKE-ONLY", "SRC-591", "prov-none")
    res = IntakeMigrator(conn).backfill(
        [], [listing], [{"id": "CS-NO-INTAKE-ONLY", "listingId": "L-NO-INTAKE-ONLY"}], tenant_id=tenant
    )
    assert res["counts"]["candidates_received"] == 1
    assert res["counts"]["candidates_mapped_records"] == 0
    assert res["counts"]["candidates_quarantined"] == 1
    assert res["counts"]["candidates_excluded"] == 0
    assert res["counts"]["quarantined"] == 1
    _assert_candidate_denominator(res["counts"])
    for table in ("expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events", "audit.audit_events"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


def test_resume_quarantines_misbound_promotion_and_conserves_denominator(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    other_tenant = "00000000-0000-0000-0000-000000000002"
    in1 = _shared_url_intake("IN-RES-1", "SRC-591", target_listing_id="L-RES-1")
    in2 = _shared_url_intake("IN-RES-2", "SRC-BROKER", target_listing_id="L-RES-2")
    l1 = _shared_url_listing("L-RES-1", "SRC-591", "prov-res-1")
    l2 = _shared_url_listing("L-RES-2", "SRC-BROKER", "prov-res-2")
    c1 = {"id": "CS-RES-1", "listingId": "L-RES-1"}
    c2 = {"id": "CS-RES-2", "listingId": "L-RES-2"}
    c_excl = {"id": "CS-RES-EXCL", "tenantId": other_tenant, "listingId": "L-EXCL"}

    first = IntakeMigrator(conn).backfill([in1, in2], [l1, l2], [c1, c2], tenant_id=tenant)
    assert first["counts"]["candidates_processed"] == 2
    in1_uuid = mapped_id(conn, "intake", "IN-RES-1")
    in2_uuid = mapped_id(conn, "intake", "IN-RES-2")
    c1_uuid = mapped_id(conn, "candidate", "CS-RES-1")
    c2_uuid = mapped_id(conn, "candidate", "CS-RES-2")
    l2_uuid = mapped_id(conn, "listing", "L-RES-2")

    # Simulate a pre-fix misbinding where CS-RES-2's promotion decision points at IN-RES-1.
    conn.execute(
        "UPDATE expansion.promotion_decisions SET intake_id = %s WHERE listing_id = %s AND tenant_id = %s",
        (in1_uuid, l2_uuid, tenant),
    )
    conn.commit()
    before_cands = conn.execute(
        "SELECT row_to_json(c) FROM expansion.candidate_sites c ORDER BY candidate_site_id"
    ).fetchall()
    before_promos = conn.execute(
        "SELECT row_to_json(p) FROM expansion.promotion_decisions p ORDER BY promotion_decision_id"
    ).fetchall()

    resumed = IntakeMigrator(conn).backfill([], [], [c1, c2, c_excl], tenant_id=tenant, resume=True)
    counts = resumed["counts"]
    assert counts["candidates_received"] == 3
    assert counts["candidates_mapped_records"] == 1
    assert counts["candidates_processed"] == 1
    assert counts["skipped_due_to_resume"] == 1
    assert counts["candidates_quarantined"] == 1
    assert counts["candidates_excluded"] == 1

    proof = conn.execute(
        "SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'"
    ).fetchone()[0]
    _assert_candidate_denominator(counts, proof)
    assert proof["candidate_ids"] == [c1_uuid]
    assert c2_uuid not in proof["candidate_ids"]

    # Original persisted rows remain intact (evidence preserved, no silent rewrite).
    assert (
        conn.execute("SELECT row_to_json(c) FROM expansion.candidate_sites c ORDER BY candidate_site_id").fetchall()
        == before_cands
    )
    assert (
        conn.execute("SELECT row_to_json(p) FROM expansion.promotion_decisions p ORDER BY promotion_decision_id").fetchall()
        == before_promos
    )

    findings = conn.execute(
        "SELECT source_id, finding_type, expected, actual FROM workflow.reconciliation_findings WHERE severity='BLOCKING'"
    ).fetchall()
    assert len(findings) == 1
    assert findings[0][0] == "CS-RES-2"
    assert findings[0][1] == "STATE_MAPPING_CONFLICT"
    assert findings[0][2]["intake_id"] == in2_uuid
    assert findings[0][3]["decision_intake_id"] == in1_uuid

    verify = IntakeMigrator(conn).verify_shadow_comparison(tenant)
    assert verify["shadow_comparison_success"] is False
    assert verify["blocking_findings"] >= 1


def test_verify_shadow_detects_misbound_promotion_without_resume(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    in1 = _shared_url_intake("IN-SHD-1", "SRC-591", target_listing_id="L-SHD-1")
    in2 = _shared_url_intake("IN-SHD-2", "SRC-BROKER", target_listing_id="L-SHD-2")
    l1 = _shared_url_listing("L-SHD-1", "SRC-591", "prov-shd-1")
    l2 = _shared_url_listing("L-SHD-2", "SRC-BROKER", "prov-shd-2")
    c1 = {"id": "CS-SHD-1", "listingId": "L-SHD-1"}
    c2 = {"id": "CS-SHD-2", "listingId": "L-SHD-2"}

    IntakeMigrator(conn).backfill([in1, in2], [l1, l2], [c1, c2], tenant_id=tenant)
    in1_uuid = mapped_id(conn, "intake", "IN-SHD-1")
    l2_uuid = mapped_id(conn, "listing", "L-SHD-2")
    conn.execute(
        "UPDATE expansion.promotion_decisions SET intake_id = %s WHERE listing_id = %s AND tenant_id = %s",
        (in1_uuid, l2_uuid, tenant),
    )
    conn.commit()
    assert conn.execute("SELECT count(*) FROM workflow.reconciliation_findings WHERE status='OPEN' AND severity='BLOCKING'").fetchone()[0] == 0

    verify = IntakeMigrator(conn).verify_shadow_comparison(tenant)
    assert verify["shadow_comparison_success"] is False
    assert verify["blocking_findings"] >= 1
    findings = conn.execute(
        "SELECT finding_type, source_kind FROM workflow.reconciliation_findings WHERE severity='BLOCKING'"
    ).fetchall()
    assert findings == [("STATE_MAPPING_CONFLICT", "legacy_candidate")]


@pytest.mark.parametrize("tamper", ["property_id", "ambiguous_intake"])
def test_resume_quarantines_tampered_property_or_newly_ambiguous_intake(conn, tamper):
    tenant = "00000000-0000-0000-0000-000000000001"
    in1 = _shared_url_intake("IN-TMP-1", "SRC-591", target_listing_id="L-TMP-1")
    in2 = _shared_url_intake("IN-TMP-2", "SRC-BROKER", target_listing_id="L-TMP-2")
    l1 = _shared_url_listing("L-TMP-1", "SRC-591", "prov-tmp-1")
    l2 = _shared_url_listing("L-TMP-2", "SRC-BROKER", "prov-tmp-2")
    c1 = {"id": "CS-TMP-1", "listingId": "L-TMP-1"}
    c2 = {"id": "CS-TMP-2", "listingId": "L-TMP-2"}

    IntakeMigrator(conn).backfill([in1, in2], [l1, l2], [c1, c2], tenant_id=tenant)
    l1_uuid = mapped_id(conn, "listing", "L-TMP-1")
    l2_uuid = mapped_id(conn, "listing", "L-TMP-2")
    prop1_uuid = conn.execute("SELECT property_id FROM expansion.listings WHERE listing_id = %s", (l1_uuid,)).fetchone()[0]
    if tamper == "property_id":
        conn.execute(
            "UPDATE expansion.promotion_decisions SET property_id = %s WHERE listing_id = %s AND tenant_id = %s",
            (prop1_uuid, l2_uuid, tenant),
        )
        expected_type = "STATE_MAPPING_CONFLICT"
    else:
        _insert_canonical_intake(
            conn,
            tenant_id=tenant,
            intake_id=ensure_uuid("IN-TMP-2-EXTRA"),
            source_id="SRC-BROKER",
            url_sha=None,
            resolved_listing_id=l2_uuid,
            original_url=None,
        )
        expected_type = "AMBIGUOUS_IDENTITY"
    conn.commit()

    resumed = IntakeMigrator(conn).backfill([], [], [c2], tenant_id=tenant, resume=True)
    assert resumed["counts"]["candidates_processed"] == 0
    assert resumed["counts"]["skipped_due_to_resume"] == 0
    assert resumed["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(resumed["counts"])
    findings = conn.execute(
        "SELECT finding_type FROM workflow.reconciliation_findings WHERE severity='BLOCKING'"
    ).fetchall()
    assert findings == [(expected_type,)]
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


# ---------------------------------------------------------------------------
# Review v2/v3 regression coverage (all 6 buckets, SQLite + PG + CLI)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("other_state", ["absent", "excluded_by_source", "already_exists_on_resume"])
def test_explicit_other_listing_target_never_falls_back_by_url_sqlite_and_pg(conn, other_state):
    import sqlite3

    tenant = "00000000-0000-0000-0000-000000000001"
    url = "https://591.com.tw/explicit-other-target.html"
    in_other = _shared_url_intake("IN-EXPLICIT-OTHER", "SRC-591", url=url, target_listing_id="L-OTHER")
    l_other = _shared_url_listing("L-OTHER", "SRC-BROKER", "prov-other-excl", url=None)
    l_target = _shared_url_listing("L-TARGET", "SRC-591", "prov-target-url", url=url)
    c_target = {"id": "CS-TARGET-NO-FALLBACK", "listingId": "L-TARGET"}

    # PostgreSQL run
    pg_m = IntakeMigrator(conn)
    if other_state == "absent":
        res = pg_m.backfill([in_other], [l_target], [c_target], tenant_id=tenant)
    elif other_state == "excluded_by_source":
        res = pg_m.backfill([in_other], [l_other, l_target], [c_target], tenant_id=tenant, source_id="SRC-591")
    else:
        assert pg_m.backfill([], [l_other], [], tenant_id=tenant)["counts"]["listings_processed"] == 1
        res = pg_m.backfill([in_other], [l_target], [c_target], tenant_id=tenant, resume=True)

    assert res["counts"]["candidates_mapped_records"] == 0
    assert res["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(res["counts"])
    for table in ("expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events", "audit.audit_events"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    in_other_uuid = mapped_id(conn, "intake", "IN-EXPLICIT-OTHER")
    l_other_uuid = ensure_uuid("L-OTHER", tenant_id=tenant, namespace="listing", preserve_uuid=False)
    stored_resolved = conn.execute("SELECT resolved_listing_id FROM intake.intakes WHERE intake_id=%s", (in_other_uuid,)).fetchone()[0]
    if other_state == "already_exists_on_resume":
        assert str(stored_resolved) == l_other_uuid
    else:
        assert stored_resolved is None
    findings = conn.execute(
        "SELECT finding_type, actual FROM workflow.reconciliation_findings WHERE source_kind='legacy_candidate' AND severity='BLOCKING'"
    ).fetchall()
    assert len(findings) == 1
    assert findings[0][0] == "ORPHAN_REFERENCE"
    assert in_other_uuid in findings[0][1]["other_listing_intake_ids"]
    assert pg_m.verify_shadow_comparison(tenant)["shadow_comparison_success"] is False

    # Isolated SQLite mirror
    sq = sqlite3.connect(":memory:")
    try:
        sm = IntakeMigrator(sq)
        if other_state == "absent":
            sr = sm.backfill([in_other], [l_target], [c_target], tenant_id=tenant)
        elif other_state == "excluded_by_source":
            sr = sm.backfill([in_other], [l_other, l_target], [c_target], tenant_id=tenant, source_id="SRC-591")
        else:
            sm.backfill([], [l_other], [], tenant_id=tenant)
            sr = sm.backfill([in_other], [l_target], [c_target], tenant_id=tenant, resume=True)
        assert sr["counts"]["candidates_mapped_records"] == 0
        assert sr["counts"]["candidates_quarantined"] == 1
        assert sq.execute("SELECT count(*) FROM promotion_decisions").fetchone()[0] == 0
        assert sq.execute("SELECT count(*) FROM candidate_sites").fetchone()[0] == 0
        assert sm.verify_shadow_comparison(tenant)["shadow_comparison_success"] is False
    finally:
        sq.close()


@pytest.mark.parametrize("outcome,stage", [
    ("POSSIBLE_MATCH", "NEEDS_REVIEW"),
    ("POSSIBLE_MATCH", "READY"),
    ("NEW", "NEEDS_REVIEW"),
])
@pytest.mark.parametrize("with_url", [True, False])
def test_possible_match_or_needs_review_suggestion_never_promoted(conn, outcome, stage, with_url):
    tenant = "00000000-0000-0000-0000-000000000001"
    url = "https://591.com.tw/possible-match-suggestion.html" if with_url else None
    intake = _shared_url_intake(
        "IN-PM-SUGG", "SRC-591", url=url, target_listing_id="L-PM-SUGG", intake_method="URL" if with_url else "MANUAL"
    )
    intake["stage"] = stage
    intake["matchResult"]["outcome"] = outcome
    listing = _shared_url_listing("L-PM-SUGG", "SRC-591", "prov-pm-sugg", url=url)
    candidate = {"id": "CS-PM-SUGG", "listingId": "L-PM-SUGG"}

    res = IntakeMigrator(conn).backfill([intake], [listing], [candidate], tenant_id=tenant)
    assert res["counts"]["candidates_mapped_records"] == 0
    assert res["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(res["counts"])
    assert conn.execute("SELECT processing_state, resolved_listing_id FROM intake.intakes").fetchall() == [(stage, None)]
    for table in ("expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events", "audit.audit_events"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


@pytest.mark.parametrize("declare_target", [True, False])
@pytest.mark.parametrize("order", ["bad_first", "good_first"])
def test_raw_quarantined_missing_source_intake_blocks_url_candidate(conn, declare_target, order):
    tenant = "00000000-0000-0000-0000-000000000001"
    url = "https://591.com.tw/raw-missing-source.html"
    bad_intake = _shared_url_intake(
        "IN-RAW-BADSRC", "SRC-591", url=url, target_listing_id="L-RAW-SRC" if declare_target else None
    )
    bad_intake["sourceId"] = None
    good_intake = _shared_url_intake("IN-RAW-GOOD", "SRC-591", url=url, target_listing_id=None)
    intakes_seq = [bad_intake, good_intake] if order == "bad_first" else [good_intake, bad_intake]
    listing = _shared_url_listing("L-RAW-SRC", "SRC-591", "prov-raw-src", url=url)
    candidate = {"id": "CS-RAW-SRC", "listingId": "L-RAW-SRC"}

    migrator = IntakeMigrator(conn)
    res = migrator.backfill(intakes_seq, [listing], [candidate], tenant_id=tenant)
    assert res["counts"]["intakes_quarantined"] == 1
    assert res["counts"]["candidates_mapped_records"] == 0
    assert res["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(res["counts"])
    for table in ("expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events", "audit.audit_events"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    cand_findings = conn.execute(
        "SELECT finding_type FROM workflow.reconciliation_findings WHERE source_kind='legacy_candidate' AND severity='BLOCKING'"
    ).fetchall()
    assert cand_findings == [("MISSING_EVIDENCE",)]
    assert migrator.verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


@pytest.mark.parametrize("stage", ["resolved_stage1", "url_stage2"])
def test_sqlite_malformed_existing_intake_id_never_fabricates_uuid(stage):
    import sqlite3

    tenant = "00000000-0000-0000-0000-000000000001"
    url = "https://591.com.tw/bad-id.html"
    conn = sqlite3.connect(":memory:")
    try:
        m = IntakeMigrator(conn)
        listing = _shared_url_listing("L-BAD-ID", "SRC-591", "prov-bad-id", url=url)
        m.backfill([], [listing], [], tenant_id=tenant)
        l_uuid = conn.execute("SELECT listing_id FROM listings").fetchone()[0]
        url_sha = conn.execute("SELECT canonical_url_sha256 FROM listings").fetchone()[0]
        _insert_canonical_intake(
            conn,
            tenant_id=tenant,
            intake_id="bad-id",
            source_id="SRC-591",
            url_sha=url_sha,
            resolved_listing_id=l_uuid if stage == "resolved_stage1" else None,
            original_url=url,
        )
        res = m.backfill([], [], [{"id": "CS-BAD-ID", "listingId": "L-BAD-ID"}], tenant_id=tenant)
        assert res["counts"]["candidates_mapped_records"] == 0
        assert res["counts"]["candidates_quarantined"] == 1
        _assert_candidate_denominator(res["counts"])
        assert conn.execute("SELECT count(*) FROM promotion_decisions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM candidate_sites").fetchone()[0] == 0
        findings = conn.execute(
            "SELECT finding_type, severity, target_ids FROM reconciliation_findings WHERE source_kind='legacy_candidate' AND severity='BLOCKING'"
        ).fetchall()
        assert len(findings) == 1
        assert findings[0][0] == "STATE_MAPPING_CONFLICT"
        assert "bad-id" not in json.loads(findings[0][2])
        assert m.verify_shadow_comparison(tenant)["shadow_comparison_success"] is False
    finally:
        conn.close()


def test_duplicate_candidate_quarantined_without_failed_or_succeeded_events(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    intake = _shared_url_intake("IN-DUP-Q", "SRC-591", target_listing_id="L-DUP-Q")
    listing = _shared_url_listing("L-DUP-Q", "SRC-591", "prov-dup-q")
    c1 = {"id": "CS-DUP-1", "listingId": "L-DUP-Q"}
    c2 = {"id": "CS-DUP-2", "listingId": "L-DUP-Q"}
    c_rej = {"id": "CS-DUP-REJ", "listingId": "L-DUP-Q", "status": "REJECTED"}

    migrator = IntakeMigrator(conn)
    res = migrator.backfill([intake], [listing], [c1, c2, c_rej], tenant_id=tenant)
    counts = res["counts"]
    assert counts["candidates_received"] == 3
    assert counts["candidates_mapped_records"] == 1
    assert counts["candidates_quarantined"] == 2
    assert counts["candidates_excluded"] == 0
    _assert_candidate_denominator(counts)

    assert conn.execute("SELECT status, decision_type FROM expansion.promotion_decisions").fetchall() == [
        ("COMPLETED", "LEGACY_RECONCILED")
    ]
    assert conn.execute("SELECT status FROM expansion.candidate_sites").fetchall() == [("NEW",)]
    assert conn.execute("SELECT event_type FROM workflow.outbox_events").fetchall() == [("CandidateSitePromoted",)]
    assert conn.execute("SELECT event_type, result FROM audit.audit_events").fetchall() == [
        ("CANDIDATE_BACKFILL", "SUCCEEDED")
    ]
    dup_findings = conn.execute(
        "SELECT source_id, finding_type, severity FROM workflow.reconciliation_findings WHERE severity='BLOCKING' ORDER BY source_id"
    ).fetchall()
    assert dup_findings == [
        ("CS-DUP-2", "DUPLICATE_CANDIDATE", "BLOCKING"),
        ("CS-DUP-REJ", "STATE_MAPPING_CONFLICT", "BLOCKING"),
    ]
    assert migrator.verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


@pytest.mark.parametrize("tamper", ["failed_decision_on_same_listing", "missing_audit", "mismatched_audit", "mismatched_outbox"])
def test_resume_rejects_failed_decision_or_missing_audit_outbox(conn, tamper):
    tenant = "00000000-0000-0000-0000-000000000001"
    intake = _shared_url_intake("IN-RES-TERM", "SRC-591", target_listing_id="L-RES-TERM")
    listing = _shared_url_listing("L-RES-TERM", "SRC-591", "prov-res-term")
    c1 = {"id": "CS-TERM-1", "listingId": "L-RES-TERM"}

    migrator = IntakeMigrator(conn)
    assert migrator.backfill([intake], [listing], [c1], tenant_id=tenant)["counts"]["candidates_mapped_records"] == 1
    c1_uuid = mapped_id(conn, "candidate", "CS-TERM-1")
    l_uuid = mapped_id(conn, "listing", "L-RES-TERM")
    in_uuid = mapped_id(conn, "intake", "IN-RES-TERM")
    prop_uuid = conn.execute("SELECT property_id FROM expansion.listings WHERE listing_id=%s", (l_uuid,)).fetchone()[0]

    if tamper == "failed_decision_on_same_listing":
        dec2 = ensure_uuid("DEC-TERM-FAILED-C2")
        conn.execute(
            "INSERT INTO expansion.promotion_decisions (promotion_decision_id, tenant_id, intake_id, listing_id, property_id, "
            "target_format_code, status, proposer_subject_id, reason, gate_snapshot, decision_type, migration_ref, version) "
            "VALUES (%s, %s, %s, %s, %s, 'ODAY_G2', 'FAILED', %s, 'bad', '{}', 'LEGACY_RECONCILED', 'ODP-INTAKE-MIGRATION-001', 1)",
            (dec2, tenant, in_uuid, l_uuid, prop_uuid, ensure_uuid("system")),
        )
        conn.execute(
            "UPDATE expansion.candidate_sites SET promotion_decision_id=%s WHERE candidate_site_id=%s",
            (dec2, c1_uuid),
        )
    elif tamper == "missing_audit":
        conn.execute("DELETE FROM audit.audit_events WHERE resource_id=%s", (c1_uuid,))
    elif tamper == "mismatched_audit":
        conn.execute("UPDATE audit.audit_events SET result='FAILED' WHERE resource_id=%s", (c1_uuid,))
    else:
        conn.execute(
            "UPDATE workflow.outbox_events SET payload=%s::jsonb WHERE aggregate_id=%s",
            (json.dumps({"candidate_site_id": c1_uuid, "status": "REJECTED"}), c1_uuid),
        )
    conn.commit()

    resumed = IntakeMigrator(conn).backfill([], [], [c1], tenant_id=tenant, resume=True)
    assert resumed["counts"]["candidates_mapped_records"] == 0
    assert resumed["counts"]["candidates_quarantined"] == 1
    assert resumed["counts"]["skipped_due_to_resume"] == 0
    _assert_candidate_denominator(resumed["counts"])
    assert IntakeMigrator(conn).verify_shadow_comparison(tenant)["shadow_comparison_success"] is False


def test_shadow_rejects_simultaneous_rewrite_to_another_valid_tuple(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    in1 = _shared_url_intake("IN-SWAP-1", "SRC-591", target_listing_id="L-SWAP-1")
    in2 = _shared_url_intake("IN-SWAP-2", "SRC-BROKER", target_listing_id="L-SWAP-2")
    l1 = _shared_url_listing("L-SWAP-1", "SRC-591", "prov-swap-1")
    l2 = _shared_url_listing("L-SWAP-2", "SRC-BROKER", "prov-swap-2")
    c1 = {"id": "CS-SWAP-1", "listingId": "L-SWAP-1"}

    migrator = IntakeMigrator(conn)
    assert migrator.backfill([in1, in2], [l1, l2], [c1], tenant_id=tenant)["counts"]["candidates_mapped_records"] == 1
    c1_uuid = mapped_id(conn, "candidate", "CS-SWAP-1")
    p1_uuid = mapped_id(conn, "promotion", "CS-SWAP-1")
    l2_uuid = mapped_id(conn, "listing", "L-SWAP-2")
    in2_uuid = mapped_id(conn, "intake", "IN-SWAP-2")
    prop2_uuid = conn.execute("SELECT property_id FROM expansion.listings WHERE listing_id=%s", (l2_uuid,)).fetchone()[0]

    # Simultaneously rewrite C1 and its promotion P1 to another valid (L2, P2, I2) preserving IDs and counts.
    conn.execute(
        "UPDATE expansion.candidate_sites SET source_listing_id=%s, property_id=%s WHERE candidate_site_id=%s",
        (l2_uuid, prop2_uuid, c1_uuid),
    )
    conn.execute(
        "UPDATE expansion.promotion_decisions SET listing_id=%s, property_id=%s, intake_id=%s WHERE promotion_decision_id=%s",
        (l2_uuid, prop2_uuid, in2_uuid, p1_uuid),
    )
    conn.commit()

    verify = IntakeMigrator(conn).verify_shadow_comparison(tenant)
    assert verify["candidate_count"] == 1
    assert verify["shadow_comparison_success"] is False
    assert verify["blocking_findings"] >= 1
    findings = conn.execute(
        "SELECT finding_type FROM workflow.reconciliation_findings WHERE source_kind='legacy_candidate' AND severity='BLOCKING'"
    ).fetchall()
    assert findings == [("STATE_MAPPING_CONFLICT",)]


def test_persisted_proof_full_quarantine_and_partial_resume_retain_unsubmitted_c2(conn):
    tenant = "00000000-0000-0000-0000-000000000001"
    in1 = _shared_url_intake("IN-PRT-1", "SRC-591", target_listing_id="L-PRT-1")
    in2 = _shared_url_intake("IN-PRT-2", "SRC-BROKER", target_listing_id="L-PRT-2")
    l1 = _shared_url_listing("L-PRT-1", "SRC-591", "prov-prt-1")
    l2 = _shared_url_listing("L-PRT-2", "SRC-BROKER", "prov-prt-2")
    c1 = {"id": "CS-PRT-1", "listingId": "L-PRT-1"}
    c2 = {"id": "CS-PRT-2", "listingId": "L-PRT-2"}

    # Full-quarantine resume must persist 1/0/1 in PROOF-*
    m = IntakeMigrator(conn)
    assert m.backfill([in1], [l1], [c1], tenant_id=tenant)["counts"]["candidates_mapped_records"] == 1
    in1_uuid = mapped_id(conn, "intake", "IN-PRT-1")
    c1_uuid = mapped_id(conn, "candidate", "CS-PRT-1")
    wrong_fq_intake = ensure_uuid("WRONG-FQ-INTAKE")
    _insert_canonical_intake(
        conn,
        tenant_id=tenant,
        intake_id=wrong_fq_intake,
        source_id="SRC-BROKER",
        url_sha=None,
        resolved_listing_id=None,
        original_url=None,
    )
    conn.execute("UPDATE expansion.promotion_decisions SET intake_id=%s", (wrong_fq_intake,))
    conn.commit()
    r_fq = m.backfill([], [], [c1], tenant_id=tenant, resume=True)
    assert (r_fq["counts"]["candidates_received"], r_fq["counts"]["candidates_mapped_records"], r_fq["counts"]["candidates_quarantined"]) == (1, 0, 1)
    proof_fq = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0]
    assert (proof_fq["candidates_received"], proof_fq["candidates_mapped_records"], proof_fq["candidates_quarantined"]) == (1, 0, 1)
    assert proof_fq["candidate_ids"] == []
    assert c1_uuid in proof_fq["candidate_bindings"]

    # Restore valid C1, add C2, tamper C2, then partial resume with only C1
    conn.execute("UPDATE expansion.promotion_decisions SET intake_id=%s", (in1_uuid,))
    conn.commit()
    m.backfill([in1, in2], [l1, l2], [c1, c2], tenant_id=tenant, resume=True)
    c2_uuid = mapped_id(conn, "candidate", "CS-PRT-2")
    l2_uuid = mapped_id(conn, "listing", "L-PRT-2")
    conn.execute("UPDATE expansion.promotion_decisions SET intake_id=%s WHERE listing_id=%s", (in1_uuid, l2_uuid))
    conn.commit()

    m.backfill([in1, in2], [l1, l2], [c1], tenant_id=tenant, resume=True)
    proof_partial = conn.execute("SELECT expected FROM workflow.reconciliation_findings WHERE severity='INFO'").fetchone()[0]
    assert c1_uuid in proof_partial["candidate_ids"]
    assert c2_uuid in proof_partial["candidate_ids"]
    assert c2_uuid in proof_partial["candidate_bindings"]
    verify = IntakeMigrator(conn).verify_shadow_comparison(tenant)
    assert verify["shadow_comparison_success"] is False
    assert verify["blocking_findings"] >= 1


@pytest.mark.parametrize("same_listing", [False, True])
@pytest.mark.parametrize("months_order", [("2026-07", "2026-08"), ("2026-08", "2026-07")])
def test_cross_month_intake_order_independent(months_order, same_listing):
    import sqlite3

    tenant = "00000000-0000-0000-0000-000000000001"
    intakes = []
    for mo in months_order:
        target = "L-MO" if same_listing or mo == "2026-07" else "L-AUGUST"
        row = _shared_url_intake(f"IN-MO-{mo}", "SRC-591", target_listing_id=target)
        row["submittedAt"] = f"{mo}-14T06:10:00Z"
        row["capturedAt"] = f"{mo}-14T06:11:00Z"
        row["observedAt"] = f"{mo}-14T06:11:00Z"
        intakes.append(row)
    listing = _shared_url_listing("L-MO", "SRC-591", "prov-mo")
    candidate = {"id": "CS-MO", "listingId": "L-MO"}

    conn = sqlite3.connect(":memory:")
    try:
        m = IntakeMigrator(conn)
        res = m.backfill(intakes, [listing], [candidate], tenant_id=tenant, month="2026-07")
        mapped = 0 if same_listing else 1
        assert res["counts"]["candidates_mapped_records"] == mapped
        assert res["counts"]["candidates_quarantined"] == 1 - mapped
        _assert_candidate_denominator(res["counts"])
        assert conn.execute("SELECT COUNT(*) FROM promotion_decisions").fetchone()[0] == mapped
        assert m.verify_shadow_comparison(tenant)["shadow_comparison_success"] is bool(mapped)
    finally:
        conn.close()


def test_cli_verify_fails_nonzero_and_persists_blocking_findings_sqlite(tmp_path):
    import os
    import sqlite3
    import subprocess
    import sys

    tenant = "00000000-0000-0000-0000-000000000001"
    db = tmp_path / "cli-verify.sqlite3"
    inp = tmp_path / "cli-input.json"
    inp.write_text(
        json.dumps({
            "legacy_intakes": [_shared_url_intake("IN-CLI-V", "SRC-591", target_listing_id="L-CLI-V")],
            "legacy_listings": [_shared_url_listing("L-CLI-V", "SRC-591", "prov-cli-v")],
            "legacy_candidates": [{"id": "CS-CLI-V", "listingId": "L-CLI-V"}],
        }),
        encoding="utf-8",
    )
    # Reproduce CI product-db env vars to prove explicit --sqlite-path is never hijacked.
    poisoned_env = {
        **os.environ,
        "ODAY_DATABASE_URL": "postgresql://invalid.invalid/should_not_be_used",
        "INTAKE_TEST_DATABASE_URL": "postgresql://invalid.invalid/should_not_be_used",
        "DATABASE_URL": "postgresql://invalid.invalid/should_not_be_used",
    }

    both = subprocess.run(
        [
            sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate",
            "--action", "backfill", "--tenant-id", tenant,
            "--db-dsn", "postgresql://invalid.invalid/conflict",
            "--sqlite-path", str(db), "--input-file", str(inp),
        ],
        capture_output=True, text=True, check=False, env=poisoned_env,
    )
    assert both.returncode != 0

    bf = subprocess.run(
        [
            sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate",
            "--action", "backfill", "--tenant-id", tenant, "--sqlite-path", str(db), "--input-file", str(inp),
        ],
        capture_output=True, text=True, check=False, env=poisoned_env,
    )
    assert bf.returncode == 0, bf.stderr

    conn = sqlite3.connect(db)
    conn.execute("UPDATE promotion_decisions SET intake_id=?", (ensure_uuid("WRONG-CLI-V"),))
    conn.commit()
    conn.close()

    ver = subprocess.run(
        [
            sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate",
            "--action", "verify", "--tenant-id", tenant, "--sqlite-path", str(db),
        ],
        capture_output=True, text=True, check=False, env=poisoned_env,
    )
    assert ver.returncode != 0
    payload = json.loads(ver.stdout)
    assert payload["shadow_comparison_success"] is False
    assert payload["blocking_findings"] >= 1

    reopened = sqlite3.connect(db)
    try:
        persisted = reopened.execute(
            "SELECT COUNT(*) FROM reconciliation_findings WHERE severity='BLOCKING' AND status='OPEN'"
        ).fetchone()[0]
        assert persisted >= 1
    finally:
        reopened.close()


def test_cli_verify_fails_nonzero_and_persists_blocking_findings_pg(intake_blank_db, tmp_path):
    import subprocess
    import sys

    admin_params = dict(intake_blank_db.server.admin_params)
    admin_params["dbname"] = intake_blank_db.dbname
    dsn = " ".join(f"{k}={v}" for k, v in admin_params.items())
    tenant = "00000000-0000-0000-0000-000000000001"
    inp = tmp_path / "cli-pg-input.json"
    inp.write_text(
        json.dumps({
            "legacy_intakes": [_shared_url_intake("IN-CLI-PG", "SRC-591", target_listing_id="L-CLI-PG")],
            "legacy_listings": [_shared_url_listing("L-CLI-PG", "SRC-591", "prov-cli-pg")],
            "legacy_candidates": [{"id": "CS-CLI-PG", "listingId": "L-CLI-PG"}],
        }),
        encoding="utf-8",
    )
    bf = subprocess.run(
        [
            sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate",
            "--action", "backfill", "--tenant-id", tenant, "--db-dsn", dsn, "--input-file", str(inp),
        ],
        capture_output=True, text=True, check=False,
    )
    assert bf.returncode == 0, bf.stderr

    # Tamper intake binding via a separate PG connection
    with intake_blank_db.connect() as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
        in_other_id = ensure_uuid("IN-CLI-PG-OTHER")
        conn.execute(
            "INSERT INTO intake.intakes (intake_id, tenant_id, heat_zone_id, submitter_subject_id, intake_method, "
            "original_url, canonical_url, canonical_url_sha256, source_id, source_policy_state, processing_state, "
            "resolved_listing_id, correlation_id, version, submitted_at, last_transition_at) "
            "VALUES (%s, %s, %s, %s, 'MANUAL', NULL, NULL, NULL, 'SRC-591', 'APPROVED_RETRIEVAL', 'READY', NULL, %s, 1, "
            "'2026-07-14T06:10:00Z', '2026-07-14T06:10:00Z')",
            (in_other_id, tenant, ensure_uuid("HZ-CLI"), ensure_uuid("10000000-0000-0000-0000-000000000001"), ensure_uuid("corr-cli-other")),
        )
        conn.execute("UPDATE expansion.promotion_decisions SET intake_id=%s", (in_other_id,))
        conn.commit()

    ver = subprocess.run(
        [
            sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate",
            "--action", "verify", "--tenant-id", tenant, "--db-dsn", dsn,
        ],
        capture_output=True, text=True, check=False,
    )
    assert ver.returncode != 0
    payload = json.loads(ver.stdout)
    assert payload["shadow_comparison_success"] is False
    assert payload["blocking_findings"] >= 1

    with intake_blank_db.connect() as reopened:
        reopened.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
        persisted = reopened.execute(
            "SELECT COUNT(*) FROM workflow.reconciliation_findings WHERE severity='BLOCKING' AND status='OPEN'"
        ).fetchone()[0]
        assert persisted >= 1


@pytest.mark.parametrize("raw_status", ["CANDIDATE", "new", "NEW"])
def test_candidate_uppercase_new_status_persists_new_and_passes_resume_and_shadow(conn, raw_status):
    import sqlite3

    tenant = "00000000-0000-0000-0000-000000000001"
    intake = _shared_url_intake(f"IN-{raw_status}", "SRC-591", target_listing_id=f"L-{raw_status}")
    listing = _shared_url_listing(f"L-{raw_status}", "SRC-591", f"prov-{raw_status}")
    candidate = {"id": f"CS-{raw_status}", "listingId": f"L-{raw_status}", "status": raw_status}

    # PostgreSQL
    pg_m = IntakeMigrator(conn)
    res = pg_m.backfill([intake], [listing], [candidate], tenant_id=tenant)
    assert res["counts"]["candidates_mapped_records"] == 1
    assert res["counts"]["candidates_quarantined"] == 0
    _assert_candidate_denominator(res["counts"])
    assert conn.execute("SELECT status FROM expansion.candidate_sites").fetchall() == [("NEW",)]
    assert conn.execute("SELECT status FROM expansion.promotion_decisions").fetchall() == [("COMPLETED",)]

    pg_resume = IntakeMigrator(conn).backfill([intake], [listing], [candidate], tenant_id=tenant, resume=True)
    assert pg_resume["counts"]["candidates_mapped_records"] == 1
    assert pg_resume["counts"]["candidates_quarantined"] == 0
    _assert_candidate_denominator(pg_resume["counts"])
    pg_shadow = IntakeMigrator(conn).verify_shadow_comparison(tenant)
    assert pg_shadow["shadow_comparison_success"] is True
    assert pg_shadow["blocking_findings"] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM workflow.reconciliation_findings "
        "WHERE status = 'OPEN' AND NOT (source_id = 'parser_release' AND severity = 'WARNING')"
    ).fetchone()[0] == 0

    # Isolated SQLite
    sq = sqlite3.connect(":memory:")
    try:
        sm = IntakeMigrator(sq)
        sr = sm.backfill([intake], [listing], [candidate], tenant_id=tenant)
        assert sr["counts"]["candidates_mapped_records"] == 1
        assert sr["counts"]["candidates_quarantined"] == 0
        _assert_candidate_denominator(sr["counts"])
        assert sq.execute("SELECT status FROM candidate_sites").fetchall() == [("NEW",)]
        assert sq.execute("SELECT status FROM promotion_decisions").fetchall() == [("COMPLETED",)]

        sr_resume = IntakeMigrator(sq).backfill([intake], [listing], [candidate], tenant_id=tenant, resume=True)
        assert sr_resume["counts"]["candidates_mapped_records"] == 1
        assert sr_resume["counts"]["candidates_quarantined"] == 0
        _assert_candidate_denominator(sr_resume["counts"])
        sq_shadow = IntakeMigrator(sq).verify_shadow_comparison(tenant)
        assert sq_shadow["shadow_comparison_success"] is True
        assert sq_shadow["blocking_findings"] == 0
        assert sq.execute(
            "SELECT COUNT(*) FROM reconciliation_findings "
            "WHERE status = 'OPEN' AND NOT (source_id = 'parser_release' AND severity = 'WARNING')"
        ).fetchone()[0] == 0
    finally:
        sq.close()


def test_candidate_invalid_status_quarantined_without_partial_writes(conn):
    import sqlite3

    tenant = "00000000-0000-0000-0000-000000000001"
    intake = _shared_url_intake("IN-INVALID-ST", "SRC-591", target_listing_id="L-INVALID-ST")
    listing = _shared_url_listing("L-INVALID-ST", "SRC-591", "prov-invalid-st")
    candidate = {"id": "CS-INVALID-ST", "listingId": "L-INVALID-ST", "status": "UNKNOWN_STATE"}

    pg_res = IntakeMigrator(conn).backfill([intake], [listing], [candidate], tenant_id=tenant)
    assert pg_res["counts"]["candidates_mapped_records"] == 0
    assert pg_res["counts"]["candidates_quarantined"] == 1
    _assert_candidate_denominator(pg_res["counts"])
    assert conn.execute("SELECT COUNT(*) FROM expansion.candidate_sites").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM expansion.promotion_decisions").fetchone()[0] == 0

    sq = sqlite3.connect(":memory:")
    try:
        sq_res = IntakeMigrator(sq).backfill([intake], [listing], [candidate], tenant_id=tenant)
        assert sq_res["counts"]["candidates_mapped_records"] == 0
        assert sq_res["counts"]["candidates_quarantined"] == 1
        _assert_candidate_denominator(sq_res["counts"])
        assert sq.execute("SELECT COUNT(*) FROM candidate_sites").fetchone()[0] == 0
        assert sq.execute("SELECT COUNT(*) FROM promotion_decisions").fetchone()[0] == 0
    finally:
        sq.close()



# ---------------------------------------------------------------------------
# Attribution from original evidence: partition order, resume, drift, ledger
# ---------------------------------------------------------------------------

ATTRIBUTION_TENANT = "00000000-0000-0000-0000-000000000001"
ATTRIBUTION_URL = "https://591.com.tw/shared-url.html"


class _AttributionStore:
    """One isolated synthetic database, always re-read through a new connection."""

    def __init__(self, connect):
        self._connect = connect
        self.conn = connect()

    def close(self):
        self.conn.close()

    def backfill(self, intakes=(), listings=(), candidates=(), *, ref="ODP-INTAKE-MIGRATION-001", **kwargs):
        return IntakeMigrator(self.conn, migration_ref=ref).backfill(
            list(intakes), list(listings), list(candidates), tenant_id=ATTRIBUTION_TENANT, **kwargs
        )["counts"]

    def shadow(self, ref="ODP-INTAKE-MIGRATION-001"):
        return IntakeMigrator(self.conn, migration_ref=ref).verify_shadow_comparison(ATTRIBUTION_TENANT)

    def execute(self, sql, params=()):
        IntakeMigrator(self.conn)._execute(sql, params, tenant_id=ATTRIBUTION_TENANT)
        self.conn.commit()

    def read(self, sql, params=()):
        other = self._connect()
        try:
            return IntakeMigrator(other)._execute(sql, params, tenant_id=ATTRIBUTION_TENANT)
        finally:
            other.close()

    def proof(self, *, source_id=None, month=None, ref="ODP-INTAKE-MIGRATION-001"):
        rows = self.read(
            "SELECT expected FROM workflow.reconciliation_findings WHERE migration_id=%s AND severity='INFO'", (ref,))
        proofs = [json.loads(r["expected"]) if isinstance(r["expected"], str) else r["expected"] for r in rows]
        selected = {"tenant_id": ATTRIBUTION_TENANT, "source_id": source_id, "month": month}
        return next(proof for proof in proofs if proof["selectors"] == selected)

    def receipts(self):
        rows = self.read("SELECT finding_id, expected FROM workflow.reconciliation_findings WHERE severity='INFO'")
        return {str(r["finding_id"]): json.loads(r["expected"]) if isinstance(r["expected"], str) else r["expected"]
                for r in rows}

    def save_receipt(self, finding_id, receipt):
        self.execute("UPDATE workflow.reconciliation_findings SET expected=%s, actual=%s WHERE finding_id=%s",
                     (json.dumps(receipt), json.dumps(receipt), finding_id))

    def cli(self, action, *extra):
        import os
        import subprocess
        import sys

        env = {k: v for k, v in os.environ.items() if not k.endswith("DATABASE_URL")}
        return subprocess.run(
            [sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate", "--action", action,
             "--tenant-id", ATTRIBUTION_TENANT, *self.cli_target, *extra],
            capture_output=True, text=True, check=False, env=env)

    def blocking(self, source_id=None):
        rows = self.read(
            "SELECT source_id, finding_type, expected, actual FROM workflow.reconciliation_findings "
            "WHERE severity='BLOCKING' AND status='OPEN'")
        return [
            {**row, **{k: json.loads(row[k]) if isinstance(row[k], str) else row[k] for k in ("expected", "actual")}}
            for row in rows if source_id is None or row["source_id"] == source_id
        ]

    def bound(self):
        """Every persisted candidate -> the legacy Intake its promotion names."""
        rows = self.read(
            "SELECT c.candidate_site_id, p.intake_id FROM expansion.candidate_sites c "
            "JOIN expansion.promotion_decisions p ON p.promotion_decision_id = c.promotion_decision_id")
        return {str(r["candidate_site_id"]): str(r["intake_id"]) for r in rows}

    def written(self):
        return {table: self.read(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] for table in (
            "expansion.promotion_decisions", "expansion.candidate_sites", "workflow.outbox_events",
            "audit.audit_events")}


@pytest.fixture(params=["sqlite", "postgresql"])
def attribution(request, tmp_path):
    import sqlite3

    if request.param == "sqlite":
        path = tmp_path / "attribution.sqlite3"
        store = _AttributionStore(lambda: sqlite3.connect(path))
        store.cli_target = ("--sqlite-path", str(path))
    else:
        database = request.getfixturevalue("intake_blank_db")
        store = _AttributionStore(database.connect)
        store.cli_target = ("--db-dsn", database.url())
    store.engine = request.param
    try:
        yield store
    finally:
        store.close()


def _target(namespace, source_key):
    return ensure_uuid(source_key, tenant_id=ATTRIBUTION_TENANT, namespace=namespace, preserve_uuid=False)


def _dated(intake, month):
    return {**intake, "submittedAt": f"{month}-14T06:10:00Z", "capturedAt": f"{month}-14T06:11:00Z",
            "observedAt": f"{month}-14T06:11:00Z"}


def _one_case(store, suffix="1", **intake_changes):
    """I-n -> L-n -> C-n with an explicit original target."""
    intake = {**_shared_url_intake(f"I-{suffix}", "SRC-591", url=f"https://591.com.tw/case-{suffix}.html",
                                   target_listing_id=f"L-{suffix}"), **intake_changes}
    listing = _shared_url_listing(f"L-{suffix}", "SRC-591", f"prov-{suffix}", url=f"https://591.com.tw/case-{suffix}.html")
    return intake, listing, {"id": f"C-{suffix}", "listingId": f"L-{suffix}"}


EARLIER_HISTORY = ("id", "tenantId", "stage", "submittedAt", "submittedBy", "intakeMethod", "version",
                   "sourcePolicyState", "originalUrl", "canonicalUrl", "sourceId")
EARLIER_RECEIPT = {
    "tenant_id", "source_id", "month", "month_basis", "partition_key", "selectors", "mapping_manifest", "proof_scope",
    "listing_ids", "candidate_ids", "listings_mapped_records", "candidates_mapped_records",
    *(f"{kind}{part}" for kind in ("intakes", "listings", "candidates")
      for part in ("", "_sha256", "_received", "_quarantined", "_excluded")),
}


def _as_earlier_version(store):
    """Rewrite this store to exactly what the version before per-record receipts saved.

    That version kept no Intake target in the first transition, and only
    totals plus Listing and Candidate IDs in the receipt.
    """
    from modules.listing.application.native_intake_retrieval_policy import canonical_sha256
    from product_ops.migrations.assisted_listing_intake.migrate import _mapping_row_sha256

    for row in store.read("SELECT transition_id, reason_text FROM intake.intake_stage_transitions"):
        reason = json.loads(row["reason_text"])
        reason["source_history"] = {key: reason["source_history"][key] for key in EARLIER_HISTORY}
        store.execute("UPDATE intake.intake_stage_transitions SET reason_text=%s WHERE transition_id=%s",
                      (json.dumps(reason), str(row["transition_id"])))
    digests = {str(row["transition_id"]): _mapping_row_sha256(row)
               for row in store.read("SELECT * FROM intake.intake_stage_transitions")}
    for finding_id, receipt in store.receipts().items():
        earlier = {key: value for key, value in receipt.items() if key in EARLIER_RECEIPT}
        assert set(earlier) == EARLIER_RECEIPT
        manifest = earlier["mapping_manifest"]
        for entry in manifest["entries"]:
            entry["created_row_sha256"] = digests.get(entry["target_id"], entry["created_row_sha256"])
        manifest["sha256"] = canonical_sha256({key: value for key, value in manifest.items() if key != "sha256"})
        store.save_receipt(finding_id, earlier)


def _assert_conserved(proof):
    for kind in ("intakes", "listings", "candidates"):
        assert proof[f"{kind}_received"] == (
            proof[f"{kind}_mapped_records"] + proof[f"{kind}_quarantined"] + proof[f"{kind}_excluded"]
        ), kind


def _rows(proof, kind):
    return tuple(proof[f"{kind}_{name}"] for name in ("received", "mapped_records", "quarantined", "excluded"))


def _competing_case():
    explicit = _shared_url_intake("I-explicit", "SRC-BROKER", url="https://broker.example.com/other.html",
                                  target_listing_id="L1")
    by_url = _shared_url_intake("I-url", "SRC-591", url=ATTRIBUTION_URL)
    listing = _shared_url_listing("L1", "SRC-591", "prov-L1", url=ATTRIBUTION_URL)
    return explicit, by_url, listing, {"id": "C1", "listingId": "L1"}


@pytest.mark.parametrize("partition", ["source", "month", "same_partition"])
def test_explicit_target_recorded_before_its_listing_still_owns_the_candidate(attribution, partition):
    explicit, by_url, listing, candidate = _competing_case()
    first, second = {
        "source": ({"source_id": "SRC-BROKER"}, {"source_id": "SRC-591"}),
        "month": ({"month": "2026-07"}, {"month": "2026-08"}),
        "same_partition": ({}, {}),
    }[partition]
    by_url = _dated(by_url, "2026-08")
    listing = {**listing, "submittedAt": "2026-08-14T06:10:00Z"}

    attribution.backfill([explicit], [], [], **first)
    assert attribution.read("SELECT resolved_listing_id FROM intake.intakes")[0]["resolved_listing_id"] is None
    counts = attribution.backfill([by_url], [listing], [candidate], **second)
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (1, 0)
    expected = {_target("candidate", "C1"): _target("intake", "I-explicit")}
    assert attribution.bound() == expected
    assert attribution.shadow()["shadow_comparison_success"] is True

    resumed = attribution.backfill([], [], [candidate], resume=True, **second)
    assert (resumed["candidates_mapped_records"], resumed["candidates_quarantined"]) == (1, 0)
    assert attribution.bound() == expected
    shadow = attribution.shadow()
    assert shadow["shadow_comparison_success"] is True and shadow["blocking_findings"] == 0
    for selectors in (first, second):
        _assert_conserved(attribution.proof(**selectors))


@pytest.mark.parametrize("order", ["explicit_first", "url_first"])
def test_explicit_target_owns_the_candidate_within_one_batch(attribution, order):
    explicit, by_url, listing, candidate = _competing_case()
    intakes = [explicit, by_url] if order == "explicit_first" else [by_url, explicit]
    counts = attribution.backfill(intakes, [listing], [candidate])
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (1, 0)
    assert attribution.bound() == {_target("candidate", "C1"): _target("intake", "I-explicit")}
    assert attribution.shadow()["shadow_comparison_success"] is True


@pytest.mark.parametrize("partition", ["source", "month"])
def test_url_fallback_waits_for_an_explicit_owner_known_in_another_partition(attribution, partition):
    """Every partition run sees the same export, so either order ends on the same Intake."""
    explicit, by_url, listing, candidate = _competing_case()
    by_url = _dated(by_url, "2026-08")
    listing = {**listing, "submittedAt": "2026-08-14T06:10:00Z"}
    owner, other = (
        ({"source_id": "SRC-591"}, {"source_id": "SRC-BROKER"}) if partition == "source"
        else ({"month": "2026-08"}, {"month": "2026-07"})
    )
    export = ([explicit, by_url], [listing], [candidate])

    first = attribution.backfill(*export, **owner)
    assert (first["candidates_mapped_records"], first["candidates_quarantined"]) == (0, 1)
    assert set(attribution.written().values()) == {0}
    assert len(attribution.blocking("C1")) == 1
    attribution.backfill([explicit], [], [], **other)
    resumed = attribution.backfill([], [], [candidate], resume=True, **owner)
    assert (resumed["candidates_mapped_records"], resumed["candidates_quarantined"]) == (1, 0)
    assert attribution.bound() == {_target("candidate", "C1"): _target("intake", "I-explicit")}
    assert _rows(attribution.proof(**owner), "candidates") == (1, 1, 0, 0)


def test_explicit_target_arriving_after_a_url_binding_is_reported_not_accepted(attribution):
    explicit, by_url, listing, candidate = _competing_case()
    attribution.backfill([by_url], [listing], [candidate], source_id="SRC-591")
    attribution.backfill([explicit], [], [], source_id="SRC-BROKER")

    shadow = attribution.shadow()
    assert shadow["shadow_comparison_success"] is False and shadow["blocking_findings"] == 1
    resumed = attribution.backfill([], [], [candidate], source_id="SRC-591", resume=True)
    assert (resumed["candidates_mapped_records"], resumed["candidates_quarantined"]) == (0, 1)
    finding = attribution.blocking("C1")[-1]
    assert finding["finding_type"] == "STATE_MAPPING_CONFLICT"
    assert finding["expected"]["intake_id"] == _target("intake", "I-explicit")
    assert _rows(attribution.proof(source_id="SRC-591"), "candidates") == (1, 0, 1, 0)


CONFLICTING_ORIGINALS = {
    # The listing's own source is one of the contradictory recorded aliases.
    "source_alias_names_this_source": ({"sourceId": "SRC-BROKER", "source_id": "SRC-591"}, False),
    "source_alias_reversed": ({"sourceId": "SRC-591", "source_id": "SRC-BROKER"}, False),
    "url_alias_names_this_url": (
        {"canonicalUrl": "https://591.com.tw/else.html", "canonical_url": ATTRIBUTION_URL,
         "originalUrl": "https://591.com.tw/else.html"}, False),
    "one_of_two_targets_is_this_listing": (
        {"sourceId": "SRC-BROKER", "matchResult": {"outcome": "NEW", "targetListingId": "L1"},
         "resolvedListingId": "L-elsewhere"}, False),
    # Every recorded alternative belongs elsewhere: the valid case must survive.
    "both_aliases_other_sources": ({"sourceId": "SRC-BROKER", "source_id": "SRC-HOUSEFUN"}, True),
    "other_source_two_unrelated_targets": (
        {"sourceId": "SRC-BROKER", "matchResult": {"outcome": "NEW", "targetListingId": "L-else-1"},
         "resolvedListingId": "L-else-2"}, True),
    "other_source_suggestion_elsewhere": (
        {"sourceId": "SRC-BROKER", "stage": "NEEDS_REVIEW",
         "matchResult": {"outcome": "POSSIBLE_MATCH", "targetListingId": "L-else-1"}}, True),
}


@pytest.mark.parametrize("order", ["conflict_first", "valid_first"])
@pytest.mark.parametrize("case", sorted(CONFLICTING_ORIGINALS))
def test_conflicting_original_intake_blocks_only_the_listing_it_may_own(attribution, case, order):
    changes, mapped = CONFLICTING_ORIGINALS[case]
    valid = _shared_url_intake("I-valid", "SRC-591", url=ATTRIBUTION_URL)
    conflict = {**_shared_url_intake("I-conflict", "SRC-591", url=ATTRIBUTION_URL), **changes}
    listing = _shared_url_listing("L1", "SRC-591", "prov-L1", url=ATTRIBUTION_URL)
    candidate = {"id": "C1", "listingId": "L1"}
    sources = [(name, name, "APPROVED_RETRIEVAL", []) for name in ("SRC-591", "SRC-BROKER", "SRC-HOUSEFUN")]
    intakes = [conflict, valid] if order == "conflict_first" else [valid, conflict]

    counts = attribution.backfill(intakes, [listing], [candidate], sources=sources)
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == ((1, 0) if mapped else (0, 1))
    if mapped:
        assert attribution.bound() == {_target("candidate", "C1"): _target("intake", "I-valid")}
        resumed = attribution.backfill([], [], [candidate], resume=True)
        assert resumed["candidates_mapped_records"] == 1
        assert attribution.blocking("C1") == []
    else:
        assert set(attribution.written().values()) == {0}
        assert len(attribution.blocking("C1")) == 1
        assert attribution.shadow()["shadow_comparison_success"] is False


UNUSABLE_ORIGINALS = {
    "source_blocked": {"sourcePolicyState": "SOURCE_BLOCKED"},
    "possible_match": {"matchResult": {"outcome": "POSSIBLE_MATCH", "targetListingId": "L-1"}},
    "needs_review": {"stage": "NEEDS_REVIEW"},
    "cancelled": {"stage": "CANCELLED"},
    "quarantined": {"stage": "QUARANTINED"},
}


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("case", sorted(UNUSABLE_ORIGINALS))
def test_unusable_original_intake_never_completes_a_promotion(attribution, case, explicit):
    intake, listing, candidate = _one_case(attribution, **UNUSABLE_ORIGINALS[case])
    if not explicit:
        intake["matchResult"] = {k: v for k, v in intake["matchResult"].items() if k != "targetListingId"}
    counts = attribution.backfill([intake], [listing], [candidate])
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (0, 1)
    assert set(attribution.written().values()) == {0}
    assert len(attribution.blocking("C-1")) == 1
    assert attribution.shadow()["shadow_comparison_success"] is False
    assert _rows(attribution.proof(), "candidates") == (1, 0, 1, 0)


def test_retired_same_url_intake_does_not_hide_the_one_valid_case(attribution):
    retired = {**_shared_url_intake("I-retired", "SRC-591"), "stage": "CANCELLED"}
    deleted, valid = (_shared_url_intake(name, "SRC-591") for name in ("I-deleted", "I-valid"))
    listing = _shared_url_listing("L1", "SRC-591", "prov-L1")
    attribution.backfill([retired, deleted, valid], [listing], [])
    attribution.execute("UPDATE intake.intakes SET deleted_at=%s WHERE intake_id=%s",
                        ("2026-09-01T00:00:00+00:00", _target("intake", "I-deleted")))
    counts = attribution.backfill([], [], [{"id": "C1", "listingId": "L1"}], resume=True)
    assert counts["candidates_mapped_records"] == 1
    assert attribution.bound() == {_target("candidate", "C1"): _target("intake", "I-valid")}
    assert attribution.shadow()["shadow_comparison_success"] is True


def _tamper(store, case):
    """Change exactly one original fact of I-1/L-1/C-1; I-2/L-2/C-2 stay intact."""
    ids = {kind: _target(kind, f"{letter}-1") for kind, letter in (
        ("intake", "I"), ("listing", "L"), ("candidate", "C"), ("promotion", "C"), ("audit", "C"), ("outbox", "C"),
        ("transition", "I"), ("match_case", "I"))}
    other = {kind: _target(kind, f"{letter}-2") for kind, letter in (
        ("intake", "I"), ("listing", "L"), ("candidate", "C"), ("promotion", "C"))}
    if case == "transition_target":
        row = store.read("SELECT reason_text FROM intake.intake_stage_transitions WHERE transition_id=%s",
                         (ids["transition"],))[0]
        store.execute("UPDATE intake.intake_stage_transitions SET reason_text=%s WHERE transition_id=%s",
                      (row["reason_text"].replace("SRC-591", "SRC-BROKER"), ids["transition"]))
        return
    statements = {
        "intake_deleted": ("UPDATE intake.intakes SET deleted_at=%s WHERE intake_id=%s", ("2026-09-01T00:00:00+00:00", ids["intake"])),
        "intake_source": ("UPDATE intake.intakes SET source_id='SRC-BROKER' WHERE intake_id=%s", (ids["intake"],)),
        "intake_source_blocked": ("UPDATE intake.intakes SET source_policy_state='SOURCE_BLOCKED' WHERE intake_id=%s", (ids["intake"],)),
        "intake_url": ("UPDATE intake.intakes SET canonical_url_sha256=%s WHERE intake_id=%s", ("e" * 64, ids["intake"])),
        "intake_target": ("UPDATE intake.intakes SET resolved_listing_id=%s WHERE intake_id=%s", (other["listing"], ids["intake"])),
        "intake_target_cleared": ("UPDATE intake.intakes SET resolved_listing_id=NULL, processing_state='CANCELLED' WHERE intake_id=%s", (ids["intake"],)),
        "match_case_rejected": ("UPDATE identity.match_cases SET status='REJECTED' WHERE match_case_id=%s", (ids["match_case"],)),
        "match_case_outcome": ("UPDATE identity.match_cases SET outcome='QUARANTINED' WHERE match_case_id=%s", (ids["match_case"],)),
        "match_case_revision": ("UPDATE identity.match_cases SET outcome='REVISION' WHERE match_case_id=%s", (ids["match_case"],)),
        "match_case_missing": ("DELETE FROM identity.match_cases WHERE match_case_id=%s", (ids["match_case"],)),
        "intake_submitted_at": ("UPDATE intake.intakes SET submitted_at=%s WHERE intake_id=%s", ("2026-08-14T06:10:00+00:00", ids["intake"])),
        "listing_source": ("UPDATE expansion.listings SET source_id='SRC-BROKER' WHERE listing_id=%s", (ids["listing"],)),
        "listing_url": ("UPDATE expansion.listings SET canonical_url_sha256=%s WHERE listing_id=%s", ("e" * 64, ids["listing"])),
        "promotion_intake": ("UPDATE expansion.promotion_decisions SET intake_id=%s WHERE promotion_decision_id=%s", (other["intake"], ids["promotion"])),
        "promotion_listing": ("UPDATE expansion.promotion_decisions SET listing_id=%s WHERE promotion_decision_id=%s", (other["listing"], ids["promotion"])),
        "promotion_failed": ("UPDATE expansion.promotion_decisions SET status='FAILED' WHERE promotion_decision_id=%s", (ids["promotion"],)),
        "promotion_type": ("UPDATE expansion.promotion_decisions SET decision_type='STANDARD' WHERE promotion_decision_id=%s", (ids["promotion"],)),
        "candidate_decision": ("UPDATE expansion.candidate_sites SET promotion_decision_id=%s WHERE candidate_site_id=%s", (other["promotion"], ids["candidate"])),
        "candidate_rejected": ("UPDATE expansion.candidate_sites SET status='REJECTED' WHERE candidate_site_id=%s", (ids["candidate"],)),
        "candidate_missing": ("DELETE FROM expansion.candidate_sites WHERE candidate_site_id=%s", (ids["candidate"],)),
        "audit_digest": ("UPDATE audit.audit_events SET event_sha256=%s WHERE audit_event_id=%s", ("0" * 64, ids["audit"])),
        "audit_result": ("UPDATE audit.audit_events SET result='FAILED' WHERE audit_event_id=%s", (ids["audit"],)),
        "audit_decision": ("UPDATE audit.audit_events SET decision_id=%s WHERE audit_event_id=%s", (other["promotion"], ids["audit"])),
        "audit_missing": ("DELETE FROM audit.audit_events WHERE audit_event_id=%s", (ids["audit"],)),
        "outbox_status": ("UPDATE workflow.outbox_events SET payload=%s WHERE outbox_event_id=%s",
                          (json.dumps({"candidate_site_id": ids["candidate"], "status": "BOGUS_STATE"}), ids["outbox"])),
        "outbox_type": ("UPDATE workflow.outbox_events SET event_type='CandidateSiteRejected' WHERE outbox_event_id=%s", (ids["outbox"],)),
        "outbox_missing": ("DELETE FROM workflow.outbox_events WHERE outbox_event_id=%s", (ids["outbox"],)),
    }
    store.execute(*statements[case])


TAMPERED_FACTS = (
    "transition_target", "intake_deleted", "intake_source", "intake_source_blocked", "intake_url", "intake_target",
    "intake_target_cleared", "match_case_rejected", "match_case_outcome", "match_case_revision", "match_case_missing",
    "intake_submitted_at", "listing_source", "listing_url", "promotion_intake", "promotion_listing",
    "promotion_failed", "promotion_type", "candidate_decision", "candidate_rejected", "candidate_missing",
    "audit_digest", "audit_result", "audit_decision", "audit_missing", "outbox_status", "outbox_type", "outbox_missing",
)


@pytest.mark.parametrize("case", TAMPERED_FACTS)
def test_resume_and_shadow_reject_each_changed_original_fact(attribution, case):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1, c2])
    assert attribution.shadow()["shadow_comparison_success"] is True
    _tamper(attribution, case)

    shadow = attribution.shadow()
    assert shadow["shadow_comparison_success"] is False
    shadow_findings = attribution.blocking()
    assert shadow_findings and all("C-2" != f["source_id"] and _target("candidate", "C-2") != f["source_id"]
                                   for f in shadow_findings)

    before = attribution.written()
    counts = attribution.backfill([], [], [c1, c2], resume=True)
    assert (counts["candidates_received"], counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (2, 1, 1)
    assert attribution.written() == before
    assert len(attribution.blocking("C-1")) == 1 and attribution.blocking("C-2") == []
    proof = attribution.proof()
    assert _rows(proof, "candidates") == (2, 1, 1, 0)
    assert proof["candidate_ids"] == [_target("candidate", "C-2")]
    # The creator's mapping history survives the rejection of its current rows.
    kept = {(e["namespace"], e["source_key"]) for e in proof["mapping_manifest"]["entries"]}
    assert {("candidate", "C-1"), ("promotion", "C-1"), ("audit", "C-1"), ("outbox", "C-1")} <= kept
    assert attribution.shadow()["shadow_comparison_success"] is False


@pytest.mark.parametrize("case", ["audit_missing", "outbox_missing", "candidate_missing"])
def test_missing_history_of_an_unsubmitted_record_does_not_abort_the_batch(attribution, case):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1, c2])
    _tamper(attribution, case)
    counts = attribution.backfill([], [], [c2], resume=True)
    assert counts["candidates_mapped_records"] == 1
    assert _rows(attribution.proof(), "candidates")[0] == 2
    assert attribution.shadow()["shadow_comparison_success"] is False


def test_relayed_outbox_event_remains_the_same_original_evidence(attribution):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate])
    attribution.execute("UPDATE workflow.outbox_events SET published_at=%s, publish_attempts=1",
                        ("2026-09-01T00:00:00+00:00",))
    assert attribution.shadow()["shadow_comparison_success"] is True
    counts = attribution.backfill([], [], [candidate], resume=True)
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (1, 0)


@pytest.mark.parametrize("has_binding", [True, False])
def test_other_migration_reference_cannot_adopt_a_rebound_candidate(attribution, has_binding):
    (i1, l1, c1), (i2, l2, _) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1], ref="REF-A")
    if not has_binding:  # A receipt written before bindings were recorded.
        _as_earlier_version(attribution)
    property_2 = _target("property", "L-2")
    attribution.execute("UPDATE expansion.candidate_sites SET source_listing_id=%s, property_id=%s",
                        (_target("listing", "L-2"), property_2))
    attribution.execute("UPDATE expansion.promotion_decisions SET listing_id=%s, property_id=%s, intake_id=%s",
                        (_target("listing", "L-2"), property_2, _target("intake", "I-2")))

    rebound = {**c1, "listingId": "L-2"}
    counts = attribution.backfill([], [], [rebound], ref="REF-B", resume=True)
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (0, 1)
    assert len(attribution.blocking("C-1")) == 1
    assert _rows(attribution.proof(ref="REF-B"), "candidates") == (1, 0, 1, 0)
    for ref in ("REF-A", "REF-B"):
        assert attribution.shadow(ref)["shadow_comparison_success"] is False


def test_other_migration_reference_reuses_an_unchanged_candidate(attribution):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate], ref="REF-A")
    counts = attribution.backfill([intake], [listing], [candidate], ref="REF-B", resume=True)
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (1, 0)
    for ref in ("REF-A", "REF-B"):
        assert attribution.shadow(ref)["shadow_comparison_success"] is True


@pytest.mark.parametrize("resubmitted", ["intakes", "listings", "candidates", "one_of_each"])
def test_partial_resume_keeps_every_earlier_disposition(attribution, resubmitted):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    bad_intake = {**_shared_url_intake("I-bad", "SRC-591", url="https://591.com.tw/bad.html"), "stage": "NOT_A_STAGE"}
    bad_listing = {**_shared_url_listing("L-bad", "SRC-591", "prov-bad", url="https://591.com.tw/bad.html"),
                   "listing_status": "NOT_A_STATE"}
    bad_candidate = {"id": "C-bad", "listingId": "L-1", "status": "UNKNOWN_STATE"}
    foreign = "00000000-0000-0000-0000-000000000002"
    out = ({**i1, "tenantId": foreign}, {**l1, "tenantId": foreign}, {**c1, "tenantId": foreign})
    attribution.backfill([i1, i2, bad_intake, out[0]], [l1, l2, bad_listing, out[1]], [c1, c2, bad_candidate, out[2]])
    original = attribution.proof()
    for kind in ("intakes", "listings", "candidates"):
        assert _rows(original, kind) == (4, 2, 1, 1), kind

    batches = {"intakes": ([i1], [], []), "listings": ([], [l1], []), "candidates": ([], [], [c1]),
               "one_of_each": ([i1], [l1], [c1])}
    for _ in range(2):
        attribution.backfill(*batches[resubmitted], resume=True)
        resumed = attribution.proof()
        for kind in ("intakes", "listings", "candidates"):
            assert _rows(resumed, kind) == (4, 2, 1, 1), kind
            assert sorted(resumed[f"{kind[:-1]}_ids"]) == sorted(original[f"{kind[:-1]}_ids"])
        _assert_conserved(resumed)
    assert foreign not in json.dumps(resumed)


def test_partial_resume_shadow_stays_green_and_full_quarantine_is_counted(attribution):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1, c2])
    attribution.backfill([i1], [l1], [c1], resume=True)
    assert _rows(attribution.proof(), "candidates") == (2, 2, 0, 0)
    assert attribution.shadow()["shadow_comparison_success"] is True

    attribution.execute("UPDATE expansion.promotion_decisions SET status='FAILED'")
    attribution.backfill([], [], [c1], resume=True)
    assert _rows(attribution.proof(), "candidates") == (2, 1, 1, 0)
    attribution.backfill([], [], [c2], resume=True)
    proof = attribution.proof()
    assert _rows(proof, "candidates") == (2, 0, 2, 0) and proof["candidate_ids"] == []
    assert _rows(proof, "intakes") == _rows(proof, "listings") == (2, 2, 0, 0)


def test_shadow_rejects_a_receipt_whose_counts_no_longer_match_its_dispositions(attribution):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate])
    row = attribution.read("SELECT finding_id, expected FROM workflow.reconciliation_findings WHERE severity='INFO'")[0]
    proof = json.loads(row["expected"]) if isinstance(row["expected"], str) else row["expected"]
    proof["candidates_received"] = 7
    attribution.execute("UPDATE workflow.reconciliation_findings SET expected=%s WHERE finding_id=%s",
                        (json.dumps(proof), str(row["finding_id"])))
    assert attribution.shadow()["shadow_comparison_success"] is False


@pytest.mark.parametrize("resubmitted", ["listing", "candidate"])
@pytest.mark.parametrize("first_partition", ["2026-07", None])
@pytest.mark.parametrize("explicit", [True, False])
def test_resume_uses_the_original_intake_month(attribution, resubmitted, first_partition, explicit):
    intake, listing, candidate = _one_case(attribution)
    if not explicit:
        intake.pop("matchResult")
        listing = {**listing, "submittedAt": "2026-07-14T06:10:00Z"}
    first = attribution.backfill([intake], [listing], [candidate], month=first_partition)
    assert first["candidates_mapped_records"] == 1
    bare = {k: v for k, v in listing.items() if k != "submittedAt"}
    batch = ([], [bare], []) if resubmitted == "listing" else ([], [], [candidate])
    counts = attribution.backfill(*batch, month="2026-07", resume=True)
    assert (counts[f"{resubmitted}s_mapped_records"], counts[f"{resubmitted}s_quarantined"]) == (1, 0)
    _assert_conserved(attribution.proof(month="2026-07"))

    other = attribution.backfill(*batch, month="2026-08", resume=True)
    assert (other[f"{resubmitted}s_mapped_records"], other[f"{resubmitted}s_quarantined"]) == (0, 1)


INVALID_CANDIDATE_STATES = {
    "unknown": "UNKNOWN_STATE", "empty": "", "blank": " ", "array": ["NEW"], "object": {"state": "NEW"}, "number": 0,
}


@pytest.mark.parametrize("case", sorted(INVALID_CANDIDATE_STATES))
@pytest.mark.parametrize("resume", [False, True])
def test_invalid_candidate_state_is_quarantined_on_first_run_and_resume(attribution, case, resume):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    if resume:
        attribution.backfill([i1, i2], [l1, l2], [c1, c2])
        batch = ([], [], [{**c1, "status": INVALID_CANDIDATE_STATES[case]}, c2])
    else:
        batch = ([i1, i2], [l1, l2], [{**c1, "status": INVALID_CANDIDATE_STATES[case]}, c2])
    before = attribution.written() if resume else None
    counts = attribution.backfill(*batch, resume=resume)
    assert (counts["candidates_received"], counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (2, 1, 1)
    assert _rows(attribution.proof(), "candidates") == (2, 1, 1, 0)
    findings = attribution.blocking("C-1")
    assert [f["finding_type"] for f in findings] == ["STATE_MAPPING_CONFLICT"]
    if resume:
        assert attribution.written() == before
    else:
        assert _target("candidate", "C-1") not in attribution.bound()
    assert attribution.shadow()["shadow_comparison_success"] is False


@pytest.mark.parametrize("status", [None, "CANDIDATE", "new", "NEW"])
def test_valid_legacy_candidate_states_survive_first_run_and_resume(attribution, status):
    intake, listing, candidate = _one_case(attribution)
    candidate["status"] = status
    for resume in (False, True):
        counts = attribution.backfill([intake], [listing], [candidate], resume=resume)
        assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (1, 0)
    assert attribution.shadow()["shadow_comparison_success"] is True


MALFORMED_INTAKES = {
    "match_list": {"matchResult": [{"outcome": "NEW", "targetListingId": "L-1"}]},
    "match_empty_list": {"matchResult": []},
    "match_string": {"matchResult": "NEW"},
    "match_number": {"matchResult": 7},
    "match_outcome_list": {"matchResult": {"outcome": ["NEW"], "targetListingId": "L-1"}},
    "match_outcome_unknown": {"matchResult": {"outcome": "MERGED", "targetListingId": "L-1"}},
    "match_target_list": {"matchResult": {"outcome": "NEW", "targetListingId": ["L-1"]}},
    "match_confidence": {"matchResult": {"outcome": "NEW", "targetListingId": "L-1", "confidence": "high"}},
    "match_candidates": {"matchResult": {"outcome": "NEW", "targetListingId": "L-1", "candidates": {"a": 1}}},
    "stage_list": {"stage": ["READY"]},
    "stage_empty": {"stage": ""},
    "method_list": {"intakeMethod": ["URL"]},
    "policy_list": {"sourcePolicyState": ["APPROVED_RETRIEVAL"]},
}


@pytest.mark.parametrize("case", sorted(MALFORMED_INTAKES))
@pytest.mark.parametrize("resume", [False, True])
def test_malformed_intake_is_quarantined_alone(attribution, case, resume):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    if resume:
        attribution.backfill([i1, i2], [l1, l2], [c1, c2])
    counts = attribution.backfill([{**i1, **MALFORMED_INTAKES[case]}, i2], [l1, l2], [c1, c2], resume=resume)
    assert (counts["intakes_received"], counts["intakes_quarantined"]) == (2, 1)
    # On resume the stored original still proves C-1; only the malformed
    # resubmission is refused. Without an original there is nothing to prove it.
    mapped = 2 if resume else 1
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (mapped, 2 - mapped)
    assert len(attribution.blocking("I-1")) == 1 and len(attribution.blocking("C-1")) == 2 - mapped
    assert attribution.blocking("C-2") == []
    proof = attribution.proof()
    assert _rows(proof, "intakes") == (2, 1, 1, 0) and _rows(proof, "candidates") == (2, mapped, 2 - mapped, 0)
    assert len(attribution.bound()) == mapped
    assert attribution.shadow()["shadow_comparison_success"] is False


def test_resumed_intake_must_still_match_its_recorded_original(attribution):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1, c2])
    _tamper(attribution, "intake_deleted")
    moved = {**i2, "matchResult": {"outcome": "NEW", "targetListingId": "L-1"}}
    counts = attribution.backfill([i1, moved], [], [], resume=True)
    assert (counts["intakes_received"], counts["skipped_due_to_resume"], counts["intakes_quarantined"]) == (2, 0, 2)
    assert _rows(attribution.proof(), "intakes") == (2, 0, 2, 0)


def test_cli_resume_persists_the_finding_for_missing_history(tmp_path):
    import os
    import sqlite3
    import subprocess
    import sys

    database, payload = tmp_path / "cli-resume.sqlite3", tmp_path / "input.json"
    env = {k: v for k, v in os.environ.items() if not k.endswith("DATABASE_URL")}

    def run(action, *extra):
        return subprocess.run(
            [sys.executable, "-m", "product_ops.migrations.assisted_listing_intake.migrate", "--action", action,
             "--tenant-id", ATTRIBUTION_TENANT, "--sqlite-path", str(database), *extra],
            capture_output=True, text=True, check=False, env=env)

    intake, listing, candidate = _one_case(None)
    payload.write_text(json.dumps({"legacy_intakes": [intake], "legacy_listings": [listing],
                                   "legacy_candidates": [candidate]}), encoding="utf-8")
    assert run("backfill", "--input-file", str(payload)).returncode == 0
    assert run("verify").returncode == 0
    connection = sqlite3.connect(database)
    connection.execute("DELETE FROM audit_events")
    connection.commit()
    connection.close()

    payload.write_text(json.dumps({"legacy_candidates": [candidate]}), encoding="utf-8")
    resumed = run("backfill", "--resume", "--input-file", str(payload))
    assert resumed.returncode == 0, resumed.stderr
    counts = json.loads(resumed.stdout)["counts"]
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (0, 1)
    connection = sqlite3.connect(database)
    assert connection.execute("SELECT source_id FROM reconciliation_findings WHERE severity='BLOCKING' "
                              "AND status='OPEN'").fetchall() == [("C-1",)]
    connection.close()
    assert run("verify").returncode == 1


# ---------------------------------------------------------------------------
# Known competitors, lost originals, earlier receipts and unreadable evidence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("order", ["this_partition_first", "other_partition_first", "one_batch"])
@pytest.mark.parametrize("partition", ["source", "month"])
def test_two_known_explicit_owners_block_in_every_partition_order(attribution, partition, order):
    here = _shared_url_intake("I-here", "SRC-591", url="https://591.com.tw/here.html", target_listing_id="L1")
    other = _shared_url_intake("I-other", "SRC-BROKER" if partition == "source" else "SRC-591",
                               url="https://591.com.tw/other.html", target_listing_id="L1")
    if partition == "month":
        other = _dated(other, "2026-08")
    export = ([here, other], [_shared_url_listing("L1", "SRC-591", "prov-L1")], [{"id": "C1", "listingId": "L1"}])
    mine, theirs = (({"source_id": "SRC-591"}, {"source_id": "SRC-BROKER"}) if partition == "source"
                    else ({"month": "2026-07"}, {"month": "2026-08"}))
    for selectors in {"this_partition_first": (mine, theirs), "other_partition_first": (theirs, mine), "one_batch": ({},)}[order]:
        attribution.backfill(*export, **selectors)
        assert set(attribution.written().values()) == {0}
        _assert_conserved(attribution.proof(**selectors))
    selectors = {} if order == "one_batch" else mine
    resumed = attribution.backfill([], [], export[2], resume=True, **selectors)
    assert (resumed["candidates_mapped_records"], resumed["candidates_quarantined"]) == (0, 1)
    assert attribution.bound() == {} and attribution.blocking("C1")
    assert attribution.shadow()["shadow_comparison_success"] is False


@pytest.mark.parametrize("partition", ["source", "month"])
def test_known_unmigrated_owner_keeps_blocking_when_only_the_candidate_is_resent(attribution, partition):
    explicit, by_url, listing, candidate = _competing_case()
    by_url, listing = _dated(by_url, "2026-08"), {**listing, "submittedAt": "2026-08-14T06:10:00Z"}
    mine, theirs = (({"source_id": "SRC-591"}, {"source_id": "SRC-BROKER"}) if partition == "source"
                    else ({"month": "2026-08"}, {"month": "2026-07"}))
    # The batch that knew about the owner did not even carry the Candidate.
    attribution.backfill([explicit, by_url], [listing], [], **mine)
    for _ in range(2):
        counts = attribution.backfill([], [], [candidate], resume=True, **mine)
        assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (0, 1)
        assert set(attribution.written().values()) == {0}
    assert "I-explicit" not in json.dumps(attribution.proof(**mine))  # Claims carry no source record.
    attribution.backfill([explicit], [], [], **theirs)
    attribution.backfill([], [], [candidate], resume=True, **mine)
    assert attribution.bound() == {_target("candidate", "C1"): _target("intake", "I-explicit")}


@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("loss", ["transition_deleted", "transition_retargeted", "intake_deleted"])
def test_lost_original_owner_is_never_replaced_by_a_shared_url(attribution, loss, earlier):
    explicit, by_url, listing, candidate = _competing_case()
    attribution.backfill([explicit], [], [], source_id="SRC-BROKER")
    if earlier:
        _as_earlier_version(attribution)
    if loss == "transition_retargeted":
        row = attribution.read("SELECT reason_text FROM intake.intake_stage_transitions")[0]
        attribution.execute("UPDATE intake.intake_stage_transitions SET reason_text=%s", (
            row["reason_text"].replace(_target("listing", "L1"), _target("listing", "L-other")).replace(
                '"stage": "READY"', '"stage":"READY"'),))
    else:
        attribution.execute("DELETE FROM intake.intake_stage_transitions")
        if loss == "intake_deleted":
            attribution.execute("DELETE FROM identity.match_cases")
            attribution.execute("DELETE FROM intake.source_snapshots")
            attribution.execute("DELETE FROM intake.intakes")

    counts = attribution.backfill([by_url], [listing], [candidate], source_id="SRC-591")
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (0, 1)
    assert set(attribution.written().values()) == {0}
    finding = attribution.blocking("C1")[0]
    assert _target("intake", "I-explicit") in {item["record"] for item in finding["actual"]["evidence"]}
    _assert_conserved(attribution.proof(source_id="SRC-591"))
    assert attribution.shadow()["shadow_comparison_success"] is False


@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("selector", ["SRC-591", "SRC-BROKER", None])
def test_resent_candidate_cannot_leave_its_partition_by_naming_another_listing(attribution, selector, earlier):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate], source_id="SRC-591")
    attribution.backfill([], [_shared_url_listing("L-2", "SRC-BROKER", "prov-2", url="https://broker.example.com/2.html")],
                         [], source_id="SRC-BROKER")
    if earlier:
        _as_earlier_version(attribution)
    before, bound = attribution.written(), attribution.bound()
    counts = attribution.backfill([], [], [{**candidate, "listingId": "L-2"}], source_id=selector, resume=True)
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"], counts["candidates_excluded"]) == (0, 1, 0)
    assert attribution.written() == before and attribution.bound() == bound
    finding = attribution.blocking("C-1")[0]
    assert finding["actual"]["recorded_listing_id"] == _target("listing", "L-1")
    assert finding["actual"]["submitted_listing_id"] == _target("listing", "L-2")
    assert _rows(attribution.proof(source_id="SRC-591"), "candidates") == (
        (1, 0, 1, 0) if selector == "SRC-591" else (1, 1, 0, 0))
    assert attribution.shadow()["shadow_comparison_success"] is False


def test_resent_intake_cannot_leave_its_partition_by_changing_source(attribution):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate], source_id="SRC-591")
    counts = attribution.backfill([{**intake, "sourceId": "SRC-BROKER"}], [], [], source_id="SRC-591", resume=True)
    assert (counts["intakes_quarantined"], counts["intakes_excluded"]) == (1, 0)
    assert attribution.blocking("I-1")[0]["actual"]["issues"] == ["submitted_source_differs"]


def test_one_batch_naming_two_listings_for_a_candidate_maps_neither(attribution):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    counts = attribution.backfill([i1, i2], [l1, l2], [c1, {**c1, "listingId": "L-2"}, c2])
    assert (counts["candidates_received"], counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (3, 1, 2)
    assert set(attribution.bound()) == {_target("candidate", "C-2")}


@pytest.mark.parametrize("earlier", [False, True])
@pytest.mark.parametrize("record", ["intakes", "listings", "candidates"])
def test_migrated_record_cannot_be_mapped_again_in_another_month(attribution, record, earlier):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate], month="2026-07")
    if earlier:
        _as_earlier_version(attribution)
    moved = {"intakes": ([_dated(intake, "2026-08")], [], []),
             "listings": ([], [{**listing, "submittedAt": "2026-08-14T06:10:00Z"}], []),
             "candidates": ([], [], [{**candidate, "submittedAt": "2026-08-14T06:10:00Z"}])}[record]
    counts = attribution.backfill(*moved, month="2026-08", resume=True)
    assert (counts[f"{record}_mapped_records"], counts[f"{record}_quarantined"]) == (0, 1)
    assert attribution.proof(month="2026-07")[f"{record}_received"] == attribution.proof(month="2026-07")[record] == 1
    assert _rows(attribution.proof(month="2026-08"), record) == (1, 0, 1, 0)
    _assert_conserved(attribution.proof(month="2026-08"))


def test_shadow_rejects_one_record_already_counted_in_two_months(attribution):
    from product_ops.migrations.assisted_listing_intake.migrate import (
        _disposition_counts,
        _receipt_sha256,
    )

    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate], month="2026-07")
    attribution.backfill([], [], [], month="2026-08")
    finding_id, receipt = next(item for item in attribution.receipts().items() if item[1]["month"] == "2026-08")
    receipt["dispositions"]["candidates"] = {_target("candidate", "C-1"): ["mapped"]}
    receipt.update(_disposition_counts("candidates", receipt["dispositions"]["candidates"]))
    attribution.save_receipt(finding_id, {**receipt, "receipt_sha256": _receipt_sha256(receipt)})
    assert attribution.shadow()["shadow_comparison_success"] is False
    assert attribution.blocking(_target("candidate", "C-1"))[0]["actual"]["months"] == ["2026-07", "2026-08"]


@pytest.mark.parametrize("selectors", [{}, {"source_id": "SRC-591"}, {"month": "2026-07"}])
@pytest.mark.parametrize("resent", ["candidate", "intake", "everything", "everything_twice"])
def test_earlier_receipt_keeps_its_identities_and_totals(attribution, resent, selectors):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1, c2], **selectors)
    _as_earlier_version(attribution)
    assert attribution.shadow()["shadow_comparison_success"] is True
    batch = {"candidate": ([], [], [c1]), "intake": ([i1], [], [])}.get(resent, ([i1, i2], [l1, l2], [c1, c2]))
    for _ in range(2 if resent == "everything_twice" else 1):
        attribution.backfill(*batch, resume=True, **selectors)
    proof = attribution.proof(**selectors)
    for kind, letter in (("intake", "I"), ("listing", "L"), ("candidate", "C")):
        assert _rows(proof, f"{kind}s") == (2, 2, 0, 0)
        assert proof[f"{kind}_ids"] == sorted(_target(kind, f"{letter}-{n}") for n in (1, 2))
    shadow = attribution.shadow()
    assert shadow["shadow_comparison_success"] is True and shadow["blocking_findings"] == 0


def test_earlier_partial_resume_totals_are_restored_from_the_manifest(attribution):
    """The earlier version overwrote the whole partition's totals with the last partial run."""
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1, c2])
    _as_earlier_version(attribution)
    (finding_id, receipt), = attribution.receipts().items()
    for kind, kept in (("intakes", []), ("listings", []), ("candidates", [_target("candidate", "C-1")])):
        receipt.update({kind: len(kept), f"{kind}_received": len(kept),
                        f"{kind}_sha256": hashlib.sha256(",".join(kept).encode()).hexdigest()})
        if kind != "intakes":
            receipt.update({f"{kind[:-1]}_ids": kept, f"{kind}_mapped_records": len(kept)})
    attribution.save_receipt(finding_id, receipt)
    attribution.backfill([], [], [c2], resume=True)
    assert [_rows(attribution.proof(), kind) for kind in ("intakes", "listings", "candidates")] == [(2, 2, 0, 0)] * 3
    assert attribution.shadow()["shadow_comparison_success"] is True


@pytest.mark.parametrize("case", ["excluded_full", "excluded_partial", "refused_full", "refused_partial", "count", "digest"])
def test_earlier_dispositions_without_identity_are_reported_not_guessed(attribution, case):
    intake, listing, candidate = _one_case(attribution)
    extra = (_shared_url_intake("I-broker", "SRC-BROKER", url="https://broker.example.com/x.html") if "excluded" in case
             else {**_shared_url_intake("I-bad", "SRC-591", url="https://591.com.tw/bad.html"), "stage": "NOT_A_STAGE"})
    intakes = [intake] if case in {"count", "digest"} else [intake, extra]
    attribution.backfill(intakes, [listing], [candidate], source_id="SRC-591")
    _as_earlier_version(attribution)
    if case in {"count", "digest"}:
        (finding_id, receipt), = attribution.receipts().items()
        receipt.update({"intakes": 2, "intakes_received": 2} if case == "count" else {"intakes_sha256": "0" * 64})
        attribution.save_receipt(finding_id, receipt)
    batch = (intakes, [listing], [candidate]) if case.endswith("full") else ([], [], [candidate])
    attribution.backfill(*batch, source_id="SRC-591", resume=True)
    proof = attribution.proof(source_id="SRC-591")
    _assert_conserved(proof)
    assert _rows(proof, "intakes") == {"excluded": (2, 1, 0, 1), "refused": (2, 1, 1, 0)}.get(case.split("_")[0], (1, 1, 0, 0))
    anonymous = [f for f in attribution.blocking() if f["source_id"].startswith("intakes-")]
    # The findings name the refused record; nothing names an excluded one unless it is resent.
    assert bool(anonymous) is (case in {"excluded_partial", "count", "digest"})
    assert ("unattributed" in proof["dispositions"]["intakes"]) is (case == "excluded_partial")


def test_earlier_original_without_a_recorded_target_needs_the_original_again(attribution):
    explicit, by_url, listing, candidate = _competing_case()
    attribution.backfill([explicit], [], [], source_id="SRC-BROKER")
    _as_earlier_version(attribution)
    counts = attribution.backfill([by_url], [listing], [candidate], source_id="SRC-591")
    assert counts["candidates_mapped_records"] == 0 and set(attribution.written().values()) == {0}
    assert attribution.blocking("C1")[0]["actual"]["resolution_basis"] == "original_lineage"
    attribution.backfill([explicit, by_url], [listing], [candidate], source_id="SRC-591", resume=True)
    assert attribution.bound() == {_target("candidate", "C1"): _target("intake", "I-explicit")}


@pytest.mark.parametrize("case", ["listing_source", "listing_url", "match_case_revision", "match_case_missing",
                                  "intake_source", "promotion_intake", "audit_missing"])
def test_earlier_receipt_still_rejects_each_changed_original_fact(attribution, case):
    (i1, l1, c1), (i2, l2, c2) = _one_case(attribution, "1"), _one_case(attribution, "2")
    attribution.backfill([i1, i2], [l1, l2], [c1, c2])
    _as_earlier_version(attribution)
    _tamper(attribution, case)
    assert attribution.shadow()["shadow_comparison_success"] is False
    counts = attribution.backfill([], [], [c1, c2], resume=True)
    assert (counts["candidates_mapped_records"], counts["candidates_quarantined"]) == (1, 1)
    assert len(attribution.blocking("C-1")) == 1 and attribution.blocking("C-2") == []


def _damage(receipt, case):
    ledger = receipt["dispositions"]
    if case == "ledger_kind_missing":
        ledger.pop("candidates")
    elif case == "ledger_kind_null":
        ledger["candidates"] = None
    elif case == "ledger_kind_array":
        ledger["candidates"] = []
    elif case == "ledger_entry_type":
        ledger["candidates"] = {key: "mapped" for key in ledger["candidates"]}
    elif case == "ledger_missing":
        receipt.pop("dispositions")
    elif case == "ledger_null":
        receipt["dispositions"] = None
    elif case == "binding_type":
        receipt["candidate_bindings"] = {key: [] for key in receipt["candidate_bindings"]}
    elif case == "claim_changed":
        for claim in receipt["intake_claims"].values():
            claim["explicit_target"] = None
    elif case == "manifest_array":
        receipt["mapping_manifest"] = []


@pytest.mark.parametrize("case", ["ledger_kind_missing", "ledger_kind_null", "ledger_kind_array", "ledger_entry_type",
                                  "ledger_missing", "ledger_null", "binding_type", "claim_changed", "manifest_array"])
def test_cli_persists_a_finding_for_an_unreadable_receipt(attribution, tmp_path, case):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate])
    (finding_id, receipt), = attribution.receipts().items()
    _damage(receipt, case)
    attribution.save_receipt(finding_id, receipt)
    before, damaged = attribution.written(), attribution.receipts()

    verified = attribution.cli("verify")
    assert verified.returncode == 1 and "Traceback" not in verified.stderr
    assert json.loads(verified.stdout)["shadow_comparison_success"] is False
    findings = attribution.blocking()
    assert len(findings) == 1 and findings[0]["source_id"].startswith("evidence-PROOF-")
    assert findings[0]["actual"]["reason"].startswith("MIGRATION_")
    if case != "manifest_array":  # Every record the receipt still identifies stays readable.
        assert _target("candidate", "C-1") in json.dumps(findings[0]["actual"]["identified"]["candidates"])
        assert _target("intake", "I-1") in json.dumps(findings[0]["actual"]["identified"]["intakes"])

    payload = tmp_path / "resume.json"
    payload.write_text(json.dumps({"legacy_candidates": [candidate, {"id": "C-new", "listingId": "L-1"}]}), encoding="utf-8")
    assert attribution.cli("backfill", "--resume", "--input-file", str(payload)).returncode != 0
    assert len(attribution.blocking()) == 2
    assert attribution.written() == before and attribution.receipts() == damaged


@pytest.mark.parametrize("value", [["NEW"], {"outcome": "NEW"}, 7])
def test_cli_reports_a_first_transition_with_a_malformed_outcome(attribution, tmp_path, value):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate])
    reason = json.loads(attribution.read("SELECT reason_text FROM intake.intake_stage_transitions")[0]["reason_text"])
    reason["source_history"]["matchOutcome"] = value
    attribution.execute("UPDATE intake.intake_stage_transitions SET reason_text=%s", (json.dumps(reason),))

    verified = attribution.cli("verify")
    assert verified.returncode == 1 and json.loads(verified.stdout)["shadow_comparison_success"] is False
    named = attribution.blocking(_target("intake", "I-1")) + attribution.blocking(_target("candidate", "C-1"))
    assert len(named) == 2
    payload = tmp_path / "resume.json"
    payload.write_text(json.dumps({"legacy_candidates": [candidate]}), encoding="utf-8")
    resumed = attribution.cli("backfill", "--resume", "--input-file", str(payload))
    assert json.loads(resumed.stdout)["counts"]["candidates_quarantined"] == 1
    assert len(attribution.blocking("C-1")) == 1
    assert _rows(attribution.proof(), "candidates") == (1, 0, 1, 0)
    assert attribution.cli("verify").returncode == 1


@pytest.mark.parametrize("ref", ["ODP-INTAKE-MIGRATION-001", "REF-B"])
def test_unreadable_receipt_of_any_reference_stops_the_shadow(attribution, ref):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate])
    attribution.backfill([intake], [listing], [candidate], ref="REF-B", resume=True)
    finding_id, receipt = next(item for item in attribution.receipts().items()
                               if item[1]["mapping_manifest"]["migration_id"] == "ODP-INTAKE-MIGRATION-001")
    receipt["dispositions"] = None
    attribution.save_receipt(finding_id, receipt)
    assert attribution.shadow(ref)["shadow_comparison_success"] is False
    assert len(attribution.blocking()) == 1


@pytest.mark.parametrize("case", ["same_url_only", "names_another_listing", "cancelled", "corrected_later"])
def test_unrelated_known_intake_of_another_source_does_not_block(attribution, case):
    intake, listing, candidate = _one_case(attribution)
    other = _shared_url_intake("I-other", "SRC-BROKER", url=intake["originalUrl"], target_listing_id={
        "same_url_only": None, "names_another_listing": "L-elsewhere"}.get(case, "L-1"))
    if case == "cancelled":
        other["stage"] = "CANCELLED"
    if case == "corrected_later":
        attribution.backfill([intake, other], [listing], [], source_id="SRC-591")
        other = {**other, "matchResult": {**other["matchResult"], "targetListingId": "L-elsewhere"}}
    attribution.backfill([intake, other], [listing], [candidate], source_id="SRC-591", resume=case == "corrected_later")
    assert attribution.bound() == {_target("candidate", "C-1"): _target("intake", "I-1")}
    shadow = attribution.shadow()
    assert shadow["shadow_comparison_success"] is True and shadow["blocking_findings"] == 0


def test_dry_run_on_an_unreadable_receipt_writes_nothing(attribution):
    intake, listing, candidate = _one_case(attribution)
    attribution.backfill([intake], [listing], [candidate])
    (finding_id, receipt), = attribution.receipts().items()
    attribution.save_receipt(finding_id, {**receipt, "dispositions": None})
    with pytest.raises(ValueError, match="MIGRATION_RECEIPT_INVALID:dispositions"):
        attribution.backfill([], [], [candidate], resume=True, dry_run=True)
    assert attribution.blocking() == []
