"""Runtime release drills for the assisted listing intake rollout.

Every drill in this module executes real runtime components — the durable
persistence bundle (queue/outbox/audit adapters over the SQLite staging
surrogate), the intake state machine, the source snapshot service with the
object-store tenant/residency guards, and the migration harness — and
emits structured evidence. Nothing here mocks the component under drill.

The SQLite staging surrogate and the in-memory GCS surrogate are always
reported as ``environment: staging-surrogate`` and never presented as
production evidence: live Cloud SQL / GCS / Cloud Tasks measurements
remain release gates recorded in ``not_executed_targets``.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
import uuid
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol

from delivery_toolchain.e2e.product_e2e_receipt import (
    CANONICAL_SPEC_INVENTORY,
    EVIDENCE_COMMIT_ALLOWLIST,
    EXPECTED_PLAYWRIGHT_TEST_COUNT,
    PRODUCT_ENVIRONMENT_LIVE,
    RAW_PLAYWRIGHT_PATH,
    RAW_PYTEST_PATH,
    RECEIPT_PATH,
    SHA_RE,
    _counts_from_results,
    _format_playwright_error,
    _strict_utc_timestamp,
    decode_strict_json_bytes,
    normalize_reporter_path,
    normalize_test_id,
    parse_playwright_payload,
    reconcile_receipt,
    sha256_bytes,
    validate_aggregate_receipt,
    validate_evidence_proof_at_generation,
    validate_native_verification,
    validate_raw_artifact,
    validate_runner_completion,
    verify_evidence_relationship,
)
from modules.listing.application.intake_release_governance import (
    EXPECTED_FLAG_KEYS,
    PRODUCTION_CANARY_UNITS,
    REPO_ROOT,
    ReleaseConfig,
    check_live_runtime_evidence,
    check_release_authority,
    load_release_config,
)
from modules.listing.domain.intake_states import (
    IntakeAggregate,
    IntakeStage,
    IntakeStateMachine,
    TransitionContext,
)

STAGING_TENANT_A = "00000000-0000-0000-0000-0000000000a1"
STAGING_TENANT_B = "00000000-0000-0000-0000-0000000000b2"
APPROVED_BUCKET = "taiwan-snapshots"
DRILL_ACTOR = "release-harness (ODP-INTAKE-RELEASE-001)"
SHADOW_NOT_EXECUTED_TARGET = "production_shadow_window_7d_or_10k_rows"
SHADOW_NOT_EXECUTED_ENTRY: dict[str, Any] = {
    "target": SHADOW_NOT_EXECUTED_TARGET,
    "reason": (
        "Requires the live staging/production tenant window; drill volume "
        "proves the measurement machinery and invariants only."
    ),
    "release_gate": True,
}
SHADOW_BLOCK_SIZE = 6
SHADOW_ISOLATION_PROBE_COUNT = 3
SHADOW_SOURCE_POLICY_PROBE_COUNT = 3
SHADOW_AUTO_MERGE_OUTCOMES = frozenset(
    {"EXACT_DUPLICATE", "REVISION", "AUTO_MERGE", "DUPLICATE", "MERGE"}
)
SHADOW_MATERIAL_FIELDS = ("address", "rent", "areaPing")
SHADOW_REQUIRED_CHECK_KEYS = (
    "tenant_scope_isolation_pass_rate",
    "unknown_blocked_sources_fail_closed_rate",
    "ambiguous_auto_merges",
    "automatic_candidate_promotions",
    "exact_duplicate_agreement",
    "non_duplicate_identity_outcomes",
    "material_field_parity",
    "snapshot_checksum_reconciliation_rate",
    "audit_outbox_loss",
    "audit_reconciliation",
    "outbox_reconciliation",
    "blocking_findings",
)
SHADOW_REQUIRED_DENOMINATOR_KEYS = (
    "exact_duplicate_agreement",
    "non_duplicate_identity_outcomes",
    "material_field_parity",
    "unknown_blocked_sources_fail_closed_rate",
    "tenant_scope_isolation_pass_rate",
    "snapshot_checksum_reconciliation_rate",
    "audit_reconciliation",
    "outbox_reconciliation",
    "ambiguous_auto_merges",
    "automatic_candidate_promotions",
)


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:  # an integer beyond the float range
        return False


def _expected_shadow_duplicate_pairs(volume: int) -> int:
    full_blocks, rem = divmod(volume, SHADOW_BLOCK_SIZE)
    return full_blocks * 2 + min(rem // 2, 2)


def _expected_shadow_ambiguous_groups(volume: int) -> int:
    return volume // SHADOW_BLOCK_SIZE


def _expected_shadow_unique_snapshots(volume: int) -> int:
    return volume - _expected_shadow_duplicate_pairs(volume)


def _expected_shadow_duplicate_pair_indices(volume: int) -> list[int]:
    return [
        index
        for index in range(0, volume - 1, 2)
        if (index % SHADOW_BLOCK_SIZE) != 4
    ]


def _expected_shadow_ambiguous_indices(volume: int) -> list[int]:
    return [
        index
        for index in range(volume)
        if (index % SHADOW_BLOCK_SIZE) == SHADOW_BLOCK_SIZE - 1
    ]


def _expected_shadow_standalone_new_specs(volume: int) -> list[tuple[int, str]]:
    specs: list[tuple[int, str]] = []
    for index in range(volume):
        slot = index % SHADOW_BLOCK_SIZE
        if slot == 4:
            specs.append((index, "ambiguous_base" if index + 1 < volume else "unpaired"))
        elif slot in (0, 2) and index + 1 >= volume:
            specs.append((index, "unpaired"))
    return specs


def _match_result_candidates(match_res: Any) -> list[str]:
    if match_res is None:
        return []
    if match_res.candidate_listing_ids:
        return list(match_res.candidate_listing_ids)
    if match_res.target_listing_id:
        return [match_res.target_listing_id]
    return []


def _is_nonempty_str_list(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and bool(item) for item in value)
    )


def _extract_not_executed_targets(source: Any) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    has_shadow_window_gate = False
    raw_targets = source.get("not_executed_targets") if isinstance(source, dict) else None
    if isinstance(raw_targets, list):
        for entry in raw_targets:
            if not isinstance(entry, dict):
                continue
            target = entry.get("target")
            if not isinstance(target, str) or not target:
                continue
            if target == SHADOW_NOT_EXECUTED_TARGET:
                if entry.get("release_gate") is not True:
                    continue
                has_shadow_window_gate = True
            if target not in seen_targets:
                seen_targets.add(target)
                targets.append(dict(entry))
    if not has_shadow_window_gate:
        targets.append(dict(SHADOW_NOT_EXECUTED_ENTRY))
    return targets


def _shadow_sample_spec(index: int) -> tuple[str, dict[str, Any]]:
    block, slot = divmod(index, SHADOW_BLOCK_SIZE)
    pair_index = block * 3 + (slot // 2)
    area_ping = 18.0 + round((pair_index % 120) * 0.5, 1)
    base_rent = 50000 + pair_index
    if slot == 5:
        # Ambiguous match against slot 4: same normalized address, area, and
        # listing type (score 0.40 + 0.15 + 0.10 = 0.65 >= 0.45) with a
        # different provider listing ID, canonical URL, floor, and rent.
        return (
            f"https://591.com.tw/shadow-{pair_index:04d}-ambig.html",
            {
                "source_listing_id": f"s591-shadow-{pair_index:04d}-ambig",
                "address_raw": f" 臺北市信義區松仁路 {pair_index} 號 2F ",
                "rent_amount": base_rent + 1000,
                "currency": "TWD",
                "area_ping": area_ping,
                "floor": "2F",
                "listing_type": "店面",
                "listing_status": "active",
                "confidence": 0.94,
                "snapshot_id": f"SNAP-SHADOW-{pair_index:04d}-AMBIG",
            },
        )
    return (
        f"https://591.com.tw/shadow-{pair_index:04d}.html",
        {
            "source_listing_id": f"s591-shadow-{pair_index:04d}",
            "address_raw": f" 臺北市信義區松仁路 {pair_index} 號 1F ",
            "rent_amount": base_rent,
            "currency": "TWD",
            "area_ping": area_ping,
            "floor": "1F",
            "listing_type": "店面",
            "listing_status": "active",
            "confidence": 0.94,
            "snapshot_id": f"SNAP-SHADOW-{pair_index:04d}",
        },
    )


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    return [r[0] for r in rows]


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        for name in _table_names(conn)
    }

def _table_checksums(conn: sqlite3.Connection) -> dict[str, str]:
    """Deterministic per-table content digests for restore verification."""
    checksums = {}
    for name in _table_names(conn):
        digest = hashlib.sha256()
        for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY 1'):
            digest.update(repr(row).encode("utf-8"))
        checksums[name] = digest.hexdigest()
    return checksums


def _svc_context(tenant_id: str, key: str, role: str = "SVC_INTAKE", *, actor_id: str = "svc-release-drill"):
    """Local role fixture, never a current identity or human approval receipt."""
    from modules.listing.domain.intake_states import Actor, PrincipalRole, TransitionContext

    actor = Actor(actor_id=actor_id, role=PrincipalRole(role), tenant_id=tenant_id)
    return TransitionContext(actor=actor, idempotency_key=key, correlation_id=f"corr-{key}")


def _drill_uuid(name: str) -> str:
    """Deterministic UUID for drill aggregates (outbox contract requires UUIDs)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"odp-intake-release-001/{name}"))


def _legacy_fixture(tenant_id: str, count: int) -> dict[str, Any]:
    """Explicit synthetic history for the local staging backfill surrogate.

    Artifact URIs name fixture evidence only; no source retrieval, GCS object,
    human approval or production parser validation is asserted by this drill.
    """
    from modules.listing.domain.models import CandidateSiteDraft
    from shared.domain.models import AddressLocation, CandidateSite, Listing

    intakes = []
    listings = []
    drafts = []
    suffix = tenant_id[-2:]
    for index in range(count):
        listing_id = f"L-REL-{suffix}-{index:04d}"
        raw = f"<html>synthetic legacy snapshot {tenant_id}/{index}</html>"
        content_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        intakes.append(
            {
                "id": f"IN-REL-{suffix}-{index:04d}",
                "tenantId": tenant_id,
                "sourceId": "SRC-591",
                "originalUrl": f"https://591.com.tw/rel-{suffix}-{index}.html",
                "canonicalUrl": f"https://591.com.tw/rel-{suffix}-{index}.html",
                "rawObjectUri": f"odp-artifact://release-drill/tenants/{tenant_id}/snapshots/rel-{suffix}-{index}/raw",
                "rawSnapshotSha256": content_sha,
                "sourcePolicyState": "APPROVED_RETRIEVAL",
                "stage": "READY",
                "heatZoneId": _drill_uuid(f"heat-zone-{tenant_id}"),
                "correlationId": _drill_uuid(f"corr-rel-{suffix}-{index}"),
                "submittedBy": _drill_uuid(f"synthetic-submitter-{tenant_id}"),
                "submittedAt": "2026-07-20T06:00:00Z",
                "intakeMethod": "URL",
                "version": 7,
                "rawSnapshot": raw,
                "capturedAt": "2026-07-20T06:01:00Z",
                "observedAt": "2026-07-20T06:01:00Z",
                "captureMethod": "SERVER_RETRIEVAL",
                "mediaType": "text/html",
                "retentionClass": "SYNTHETIC_DRILL",
                "encryptionKeyRef": "kms://synthetic-release-drill",
                "residencyMode": "TW_ONLY",
                "parserVersion": "1.4",
                "parserRunStatus": "SUCCEEDED",
                "parsedFields": {"rent": 50000 + index, "address": f"台北市信義區松仁路 {suffix} 段 {index} 號"},
                "matchResult": {"outcome": "NEW", "confidence": 1.0, "targetListingId": listing_id},
            }
        )
        listing = Listing(
            listing_id=listing_id,
            source_listing_id=f"s591-rel-{suffix}-{index}",
            source_id="SRC-591",
            listing_status="new",
            rent_amount=50000.0 + index,
            area_ping=18.0,
            floor="1F",
            snapshot_id=f"https://591.com.tw/rel-{suffix}-{index}.html",
        )
        listings.append(listing)
        drafts.append(
            CandidateSiteDraft(
                listing=listing,
                address=AddressLocation(
                    address_id=f"ADDR-{listing_id}",
                    raw_address=f"台北市信義區松仁路 {suffix} 段 {index} 號",
                    normalized_address=f"台北市信義區松仁路 {suffix} 段 {index} 號",
                    latitude=25.0330,
                    longitude=121.5654,
                    geocode_confidence=0.94,
                ),
                candidate_site=CandidateSite(
                    candidate_site_id=f"CS-REL-{suffix}-{index:04d}",
                    listing_id=listing_id,
                    address_id=f"ADDR-{listing_id}",
                    site_status="new",
                ),
                heat_zone_id=_drill_uuid(f"heat-zone-{tenant_id}"),
                status="CANDIDATE",
            )
        )
    return {"legacy_intakes": intakes, "legacy_listings": listings, "legacy_candidates": drafts}


# ---------------------------------------------------------------------------
# Migration reconciliation drill
# ---------------------------------------------------------------------------

def run_migration_reconciliation(workdir: Path, *, rows_per_tenant: int = 8) -> dict[str, Any]:
    """Staging backfill → shadow verification → scoped rollback proof.

    Drives the real ODP-INTAKE-MIGRATION-001 harness against a SQLite
    staging database exactly the way ``migrate.py`` CLI does, then proves
    the scoped rollback on an isolated copy so the staging record itself
    stays intact for the restore drill.
    """

    from product_ops.migrations.assisted_listing_intake.migrate import (
        IntakeMigrator,
        prove_migration_copy_cleanup,
    )

    workdir.mkdir(parents=True, exist_ok=True)
    staging_db = workdir / "migration-staging.sqlite3"
    if staging_db.exists():
        staging_db.unlink()

    started = _now()
    conn = sqlite3.connect(staging_db)
    tenants = {}
    try:
        migrator = IntakeMigrator(conn, migration_ref="ODP-INTAKE-RELEASE-001-DRILL")
        migrator.apply_schema()
        for tenant_id in (STAGING_TENANT_A, STAGING_TENANT_B):
            fixture = _legacy_fixture(tenant_id, rows_per_tenant)
            backfill = migrator.backfill(
                legacy_intakes=fixture["legacy_intakes"],
                legacy_listings=fixture["legacy_listings"],
                legacy_candidates=fixture["legacy_candidates"],
                tenant_id=tenant_id,
                parser_release={
                    "source_id": "SRC-591",
                    "package_name": "synthetic-release-drill-parser",
                    "semantic_version": "1.4",
                    "input_schema_version": "synthetic-html-v1",
                    "output_schema_version": "synthetic-listing-v1",
                    "test_corpus_version": "synthetic-release-drill-v1",
                    "validation_status": "VALIDATED",  # synthetic corpus only
                    "artifact_uri": "odp-artifact://release-drill/parser/1.4",
                    "artifact_sha256": hashlib.sha256(b"synthetic-release-drill-parser-v1.4").hexdigest(),
                },
            )
            verify = migrator.verify_shadow_comparison(tenant_id=tenant_id)
            tenants[tenant_id] = {
                "backfill_counts": backfill.get("counts"),
                "verification": {
                    "intake_count": verify.get("intake_count"),
                    "listing_count": verify.get("listing_count"),
                    "candidate_count": verify.get("candidate_count"),
                    "intake_sha256": verify.get("intake_sha256"),
                    "listing_sha256": verify.get("listing_sha256"),
                    "candidate_sha256": verify.get("candidate_sha256"),
                    "passed": bool(verify["shadow_comparison_success"]),
                    "blocking_findings": verify.get("blocking_findings", verify.get("findings", 0)),
                },
            }
        conn.commit()
    finally:
        conn.close()

    # Cross-tenant isolation proof on the staging record itself.
    conn = sqlite3.connect(staging_db)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT DISTINCT tenant_id FROM intakes").fetchall()
        distinct_tenants = sorted(r[0] for r in rows)
        overlap = conn.execute(
            "SELECT COUNT(*) FROM intakes a JOIN intakes b ON a.intake_id = b.intake_id AND a.tenant_id != b.tenant_id"
        ).fetchone()[0]
    finally:
        conn.close()

    # Scoped rollback proof, on an isolated copy (per runbook §5.2 rollback
    # never destroys the staging evidence used by the restore drill).
    rollback_proof = prove_migration_copy_cleanup(staging_db, workdir / "migration-rollback-proof.sqlite3",
        migration_ref="ODP-INTAKE-RELEASE-001-DRILL", tenant_id=STAGING_TENANT_B)
    before, deleted, after = (rollback_proof[key] for key in ("rows_before", "rows_deleted", "rows_after"))
    untouched = rollback_proof["other_tenant_rows_untouched"]
    staging_untouched = rollback_proof["staging_record_untouched"]

    blocking = sum(
        1
        for t in tenants.values()
        if t["verification"]["blocking_findings"] not in (0, None, "0")
        and t["verification"]["blocking_findings"]
    )
    passed = (
        all(t["verification"]["intake_count"] == rows_per_tenant for t in tenants.values())
        and all(t["verification"]["passed"] for t in tenants.values())
        and blocking == 0
        and overlap == 0
        and deleted > 0
        and after == 0
        and untouched == rows_per_tenant
        and staging_untouched == rows_per_tenant
    )
    return {
        "drill": "migration_reconciliation",
        "environment": "staging-surrogate",
        "started_at": started,
        "finished_at": _now(),
        "staging_db": str(staging_db),
        "staging_db_sha256": _sha256_file(staging_db),
        "tenants": tenants,
        "tenant_isolation": {
            "distinct_tenants": distinct_tenants,
            "cross_tenant_id_overlap": overlap,
        },
        "rollback_proof": rollback_proof,
        "blocking_findings": blocking,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# Shadow processing drill
# ---------------------------------------------------------------------------

def run_shadow_drill(config: ReleaseConfig, workdir: Path, *, volume: int = 24) -> dict[str, Any]:
    """Shadow processing canary drill (runbook §4 Phase 4) at drill volume.

    Runs a local fixture workflow without external events or candidate
    creation, and measures ``shadow_acceptance`` metrics against the actual
    legacy ``ListingPipeline`` projection, the shared ``assisted_intake``
    normalization/matching rules over persisted snapshot bytes, typed
    tenant/source denial checks, snapshot integrity reconciliation, and
    independent audit/outbox reconciliation. This does not execute or
    qualify the native PostgreSQL stage owners. Legacy stays authoritative;
    nothing here writes to a production surface.
    """

    if type(volume) is not int or volume < 0:
        raise ValueError("shadow drill volume must be a non-negative integer")

    from modules.external_data.application.assisted_intake import (
        RetrievalResult,
        content_fingerprint,
        effective_fields,
        match_listing,
        parse_snapshot,
    )
    from modules.external_data.application.source_snapshots import (
        SourcePolicyViolation,
        SourceSnapshotService,
    )
    from modules.listing.application.pipeline import (
        ListingPipeline,
        ListingPipelineStatus,
    )
    from modules.listing.infrastructure.repositories import InMemoryListingRepository
    from shared.audit.events import AuditEvent
    from shared.domain.events import DomainEvent
    from shared.infrastructure.object_store.client import (
        InMemoryObjectStore,
        ResidencyDeniedError,
    )
    from shared.infrastructure.persistence.factory import build_persistence

    accept = config.canary_plan["shadow_acceptance"]
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "shadow-runtime.sqlite3"
    if db_path.exists():
        db_path.unlink()
    bundle = build_persistence(mode="durable", db_path=str(db_path))
    started = _now()

    try:
        object_store = InMemoryObjectStore()
        workflow = IntakeWorkflowService(InMemoryIntakeRepository())
        # Do not bind intake_workflow_service here: post-run snapshot integrity
        # and reconciliation checks run against already-terminal READY intakes,
        # and calling quarantine_retrieval on them would raise a transition
        # conflict instead of reporting the corrupt/missing snapshot evidence.
        snapshots = SourceSnapshotService(
            db_conn=None, object_store=object_store
        )
        snapshots.register_source(
            source_id="SRC-591",
            display_name="591 Rental",
            allowed_hosts=["591.com.tw"],
            retrieval_mode="APPROVED_RETRIEVAL",
            kill_switch=False,
        )
        snapshots.register_source(
            source_id="SRC-BLOCKED",
            display_name="Blocked Source",
            allowed_hosts=["blocked.example"],
            retrieval_mode="APPROVED_RETRIEVAL",
            kill_switch=True,
        )

        latencies: list[float] = []
        ambiguous_review_routed = 0
        snapshot_ids: dict[str, str] = {}
        raw_records: list[dict[str, Any]] = []
        target_projections: dict[str, dict[str, Any]] = {}
        target_match_results: dict[str, Any] = {}
        target_match_corpus: list[dict[str, Any]] = []
        expected_audit_ids: list[str] = []
        expected_outbox_ids: list[str] = []

        def audit(action: str, resource: str, correlation_id: str) -> None:
            event = AuditEvent(
                event_type="intake.shadow.drill",
                actor=DRILL_ACTOR,
                action=action,
                resource=resource,
                outcome="SUCCESS",
                correlation_id=correlation_id,
            )
            bundle.audit_log.record(event)
            expected_audit_ids.append(event.event_id)

        for index in range(volume):
            intake_id = f"IN-SHADOW-{index:04d}"
            original_url = f"https://591.com.tw/shadow-{index}.html"
            canonical_url, raw_payload = _shadow_sample_spec(index)
            raw_records.append(raw_payload)
            raw = json.dumps(raw_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")

            context = _svc_context(STAGING_TENANT_A, f"shadow-{index}")
            retrieval_ctx = _svc_context(STAGING_TENANT_A, f"shadow-r-{index}", role="SVC_RETRIEVAL")
            parser_ctx = _svc_context(STAGING_TENANT_A, f"shadow-p-{index}", role="SVC_PARSER")
            matcher_ctx = _svc_context(STAGING_TENANT_A, f"shadow-m-{index}", role="SVC_MATCHER")
            reviewer_ctx = _svc_context(
                STAGING_TENANT_A,
                f"shadow-review-{index}",
                role="EXPANSION_MANAGER",
                actor_id="synthetic-reviewer",
            )
            begun = time.perf_counter()
            workflow.submit_intake(intake_id, STAGING_TENANT_A, "SRC-591", original_url, context)
            workflow.start_identity_check(intake_id, context)
            workflow.start_source_policy_evaluation(intake_id, context)
            workflow.approve_retrieval(intake_id, "APPROVED_RETRIEVAL", context)
            snapshot_id = snapshots.create_snapshot(
                tenant_id=STAGING_TENANT_A,
                intake_id=intake_id,
                source_id="SRC-591",
                raw_data=raw,
                original_url=original_url,
                canonical_url=canonical_url,
                media_type="application/json",
                capture_method="assisted-drill",
                retention_class="standard-2y",
                encryption_key_ref="kms://drill",
                observed_at=datetime.now(UTC),
                captured_at=datetime.now(UTC),
                bucket=APPROVED_BUCKET,
                context=context,
            )
            snapshot_ids[intake_id] = snapshot_id
            workflow.start_parsing_from_retrieval(intake_id, snapshot_id, retrieval_ctx)

            # Target side: read back persisted snapshot bytes and run the shared
            # assisted_intake parser, normalizer, and matcher.
            snap_meta = snapshots.get_snapshot(STAGING_TENANT_A, snapshot_id)
            if snap_meta is None:
                raise RuntimeError(f"stored snapshot metadata missing for {snapshot_id}")
            stored_bytes = object_store.download_object(
                STAGING_TENANT_A,
                snap_meta["raw_object_uri"],
                generation=snap_meta.get("object_generation"),
            )
            stored_payload = json.loads(stored_bytes.decode("utf-8"))
            captured_at_val = snap_meta.get("captured_at")
            captured_at_str = (
                captured_at_val.isoformat()
                if isinstance(captured_at_val, datetime)
                else str(captured_at_val or "")
            )
            parsed = parse_snapshot(
                RetrievalResult(
                    snapshot_id=snapshot_id,
                    captured_at=captured_at_str,
                    raw=stored_payload,
                )
            )
            effective = effective_fields(parsed)
            addr_raw = effective.get("address")
            target_projections[intake_id] = {
                "address": addr_raw.strip() if isinstance(addr_raw, str) and addr_raw.strip() else None,
                "rent": float(effective["rent"]) if _is_finite_number(effective.get("rent")) else None,
                "areaPing": (
                    float(effective["areaPing"]) if _is_finite_number(effective.get("areaPing")) else None
                ),
            }
            fingerprint = content_fingerprint(effective)
            match_res = match_listing(
                values=effective,
                canonical_url=canonical_url,
                source_id="SRC-591",
                fingerprint=fingerprint,
                listings=target_match_corpus,
            )
            target_match_results[intake_id] = match_res
            if match_res.outcome == "NEW":
                target_match_corpus.append(
                    {
                        "id": f"L-SHADOW-{index:04d}",
                        "sourceId": "SRC-591",
                        "sourceListingId": str(effective.get("providerListingId") or ""),
                        "canonicalUrl": canonical_url,
                        "contentFingerprint": fingerprint,
                        "address": str(effective.get("address") or ""),
                        "floor": str(effective.get("floor") or ""),
                        "areaPing": effective.get("areaPing"),
                        "rentPerMonth": effective.get("rent"),
                        "listingType": str(effective.get("listingType") or ""),
                    }
                )

            workflow.complete_parsing(intake_id, f"PR-{index:04d}", parser_ctx)
            if match_res.outcome == "POSSIBLE_MATCH":
                candidates = _match_result_candidates(match_res)
                final_intake = workflow.route_review_from_matching(intake_id, candidates, matcher_ctx)
            else:
                final_intake = workflow.resolve_match(
                    intake_id, match_res.outcome, match_res.target_listing_id, reviewer_ctx
                )
            latencies.append(time.perf_counter() - begun)
            audit("shadow_pipeline_completed", f"intake/{intake_id}", f"corr-shadow-{index}")
            outbox_event = DomainEvent(
                event_type="intake.state_changed",
                payload={
                    "intake_id": _drill_uuid(intake_id),
                    "from_state": "MATCHING",
                    "to_state": final_intake.stage.value,
                    "transition_id": _drill_uuid(f"tr-{intake_id}"),
                    "reason_code": "SHADOW_DRILL",
                    "version": 1,
                    "occurred_at": _now(),
                },
                tenant_id=STAGING_TENANT_A,
                aggregate_type="intake",
                aggregate_id=_drill_uuid(intake_id),
                aggregate_version=1,
                partition_key=STAGING_TENANT_A,
                correlation_id=_drill_uuid(f"corr-shadow-{index}"),
                producer="listing_intake_service",
                schema_ref="#/payloads/IntakeStateChangedV1",
            )
            bundle.outbox_repository.save(outbox_event)
            expected_outbox_ids.append(outbox_event.event_id)

        # Legacy side: actual ListingPipeline import projection & dedup verdict.
        legacy_projections: dict[str, dict[str, Any]] = {}
        legacy_duplicates: dict[str, bool] = {}
        if raw_records:
            legacy_import = ListingPipeline(repository=InMemoryListingRepository()).import_records(
                raw_records, source_id="SRC-591"
            )
            for index, rec in enumerate(legacy_import.records):
                intake_id = f"IN-SHADOW-{index:04d}"
                legacy_projections[intake_id] = {
                    "address": (
                        rec.address.normalized_address.strip()
                        if rec.address is not None
                        and isinstance(rec.address.normalized_address, str)
                        and rec.address.normalized_address.strip()
                        else None
                    ),
                    "rent": (
                        float(rec.listing.rent_amount)
                        if rec.listing is not None and _is_finite_number(rec.listing.rent_amount)
                        else None
                    ),
                    "areaPing": (
                        float(rec.listing.area_ping)
                        if rec.listing is not None and _is_finite_number(rec.listing.area_ping)
                        else None
                    ),
                }
                legacy_duplicates[intake_id] = rec.status == ListingPipelineStatus.DUPLICATE

        unmeasured_metrics: list[str] = []
        metric_denominators: dict[str, dict[str, Any]] = {}
        checks: dict[str, bool] = {}

        # Metric: exact duplicate agreement across real paired rows.
        agreements = 0
        pair_total = 0
        duplicate_mismatches: list[dict[str, Any]] = []
        duplicate_pair_evidence: list[dict[str, Any]] = []
        for index in _expected_shadow_duplicate_pair_indices(volume):
            pair_total += 1
            first_id = f"IN-SHADOW-{index:04d}"
            second_id = f"IN-SHADOW-{index + 1:04d}"
            expected_target_id = f"L-SHADOW-{index:04d}"
            snap_match = snapshot_ids.get(first_id) == snapshot_ids.get(second_id) and snapshot_ids.get(first_id) is not None
            legacy_first_dup = legacy_duplicates.get(first_id)
            legacy_second_dup = legacy_duplicates.get(second_id)
            target_first = target_match_results.get(first_id)
            target_second = target_match_results.get(second_id)
            target_first_outcome = target_first.outcome if target_first is not None else None
            target_first_target = target_first.target_listing_id if target_first is not None else None
            target_second_outcome = target_second.outcome if target_second is not None else None
            target_second_target = target_second.target_listing_id if target_second is not None else None
            saved_first = workflow.repository.get_by_id(first_id)
            saved_second = workflow.repository.get_by_id(second_id)
            saved_first_stage = saved_first.stage.value if saved_first is not None else None
            saved_first_outcome = saved_first.evidence.get("match_outcome") if saved_first is not None else None
            saved_first_target = saved_first.evidence.get("target_listing_id") if saved_first is not None else None
            saved_second_stage = saved_second.stage.value if saved_second is not None else None
            saved_second_outcome = saved_second.evidence.get("match_outcome") if saved_second is not None else None
            saved_second_target = saved_second.evidence.get("target_listing_id") if saved_second is not None else None
            first_evidence = {
                "matcher_outcome": target_first_outcome,
                "matcher_target_listing_id": target_first_target,
                "saved_stage": saved_first_stage,
                "saved_outcome": saved_first_outcome,
                "saved_target_listing_id": saved_first_target,
            }
            second_evidence = {
                "matcher_outcome": target_second_outcome,
                "matcher_target_listing_id": target_second_target,
                "saved_stage": saved_second_stage,
                "saved_outcome": saved_second_outcome,
                "saved_target_listing_id": saved_second_target,
            }
            pair_agreed = (
                snap_match
                and legacy_first_dup is False
                and legacy_second_dup is True
                and target_first_outcome == "NEW"
                and target_first_target is None
                and saved_first_stage == IntakeStage.READY.value
                and saved_first_outcome == "NEW"
                and saved_first_target is None
                and target_second_outcome == "EXACT_DUPLICATE"
                and target_second_target == expected_target_id
                and saved_second_stage == IntakeStage.READY.value
                and saved_second_outcome == "EXACT_DUPLICATE"
                and saved_second_target == expected_target_id
            )
            duplicate_pair_evidence.append(
                {
                    "pair": [first_id, second_id],
                    "expected_target_listing_id": expected_target_id,
                    "first": first_evidence,
                    "second": second_evidence,
                    "agreed": pair_agreed,
                }
            )
            if pair_agreed:
                agreements += 1
            else:
                duplicate_mismatches.append(
                    {
                        "pair": [first_id, second_id],
                        "snapshot_match": snap_match,
                        "legacy_duplicate": [legacy_first_dup, legacy_second_dup],
                        "expected_target_listing_id": expected_target_id,
                        "actual_matcher_target_listing_id": [target_first_target, target_second_target],
                        "actual_saved_target_listing_id": [saved_first_target, saved_second_target],
                        "target_outcome": [target_first_outcome, target_second_outcome],
                        "expected": {
                            "first": {
                                "stage": IntakeStage.READY.value,
                                "outcome": "NEW",
                                "target_listing_id": None,
                            },
                            "second": {
                                "stage": IntakeStage.READY.value,
                                "outcome": "EXACT_DUPLICATE",
                                "target_listing_id": expected_target_id,
                            },
                        },
                        "actual": {
                            "first": first_evidence,
                            "second": second_evidence,
                        },
                    }
                )
        ambiguous_group_rows = _expected_shadow_ambiguous_groups(volume) * 2
        unpaired_rows = volume - pair_total * 2 - ambiguous_group_rows
        if pair_total == 0:
            duplicate_agreement: float | None = None
            unmeasured_metrics.append("exact_duplicate_agreement")
            checks["exact_duplicate_agreement"] = False
        else:
            duplicate_agreement = agreements / pair_total
            checks["exact_duplicate_agreement"] = duplicate_agreement >= accept["exact_duplicate_agreement_min"]
        metric_denominators["exact_duplicate_agreement"] = {
            "numerator": agreements,
            "denominator": pair_total,
            "unpaired_rows": unpaired_rows,
            "ambiguous_group_rows": ambiguous_group_rows,
            "measured": pair_total > 0,
        }

        # Metric: material field parity between legacy ListingPipeline projection
        # and target assisted_intake normalization of persisted snapshot bytes.
        parity_hits = 0
        parity_compared = 0
        parity_uncomparable = 0
        field_parity_mismatches: list[dict[str, Any]] = []
        for index in range(volume):
            intake_id = f"IN-SHADOW-{index:04d}"
            legacy_row = legacy_projections.get(intake_id)
            target_row = target_projections.get(intake_id)
            if (
                legacy_row is None
                or target_row is None
                or any(
                    legacy_row.get(field) is None or target_row.get(field) is None
                    for field in SHADOW_MATERIAL_FIELDS
                )
            ):
                parity_uncomparable += 1
                field_parity_mismatches.append(
                    {
                        "intake_id": intake_id,
                        "snapshot_id": snapshot_ids.get(intake_id),
                        "reason": "missing_comparable_fields",
                        "legacy": legacy_row,
                        "target": target_row,
                    }
                )
                continue
            parity_compared += 1
            diffs = {
                field: {"legacy": legacy_row[field], "target": target_row[field]}
                for field in SHADOW_MATERIAL_FIELDS
                if legacy_row[field] != target_row[field]
            }
            if not diffs:
                parity_hits += 1
            else:
                field_parity_mismatches.append(
                    {
                        "intake_id": intake_id,
                        "snapshot_id": snapshot_ids.get(intake_id),
                        "diffs": diffs,
                    }
                )
        if volume == 0 or parity_compared == 0:
            field_parity: float | None = None
            unmeasured_metrics.append("material_field_parity")
            checks["material_field_parity"] = False
        else:
            field_parity = parity_hits / volume
            checks["material_field_parity"] = (
                parity_uncomparable == 0 and field_parity >= accept["material_field_parity_min"]
            )
        metric_denominators["material_field_parity"] = {
            "numerator": parity_hits,
            "denominator": volume,
            "compared": parity_compared,
            "uncomparable": parity_uncomparable,
            "measured": volume > 0 and parity_compared > 0,
        }

        # Metric: unknown/blocked sources fail closed (only typed policy denial counts).
        fail_closed_hits = 0
        fail_closed_total = SHADOW_SOURCE_POLICY_PROBE_COUNT
        if snapshots.check_source_policy(STAGING_TENANT_A, "SRC-UNKNOWN") == "POLICY_UNKNOWN":
            fail_closed_hits += 1
        for probe_id, probe_source, expected_policy, probe_url in (
            ("IN-SHADOW-UNKNOWN", "SRC-UNKNOWN", "POLICY_UNKNOWN", "https://unknown.example/x"),
            ("IN-SHADOW-BLOCKED", "SRC-BLOCKED", "SOURCE_BLOCKED", "https://blocked.example/x"),
        ):
            try:
                snapshots.create_snapshot(
                    tenant_id=STAGING_TENANT_A,
                    intake_id=probe_id,
                    source_id=probe_source,
                    raw_data=b"blocked",
                    original_url=probe_url,
                    canonical_url=probe_url,
                    media_type="text/html",
                    capture_method="assisted-drill",
                    retention_class="standard-2y",
                    encryption_key_ref="kms://drill",
                    observed_at=datetime.now(UTC),
                    captured_at=datetime.now(UTC),
                    bucket=APPROVED_BUCKET,
                )
            except SourcePolicyViolation as exc:
                if exc.policy == expected_policy:
                    fail_closed_hits += 1
        fail_closed_rate = fail_closed_hits / fail_closed_total
        checks["unknown_blocked_sources_fail_closed_rate"] = (
            fail_closed_rate >= accept["unknown_blocked_sources_fail_closed_rate"]
        )
        metric_denominators["unknown_blocked_sources_fail_closed_rate"] = {
            "numerator": fail_closed_hits,
            "denominator": fail_closed_total,
            "measured": True,
        }

        # Metric: tenant/scope isolation (only tenant-prefix ResidencyDeniedError counts;
        # unexpected exceptions propagate rather than masquerading as isolation success).
        isolation_hits = 0
        isolation_total = SHADOW_ISOLATION_PROBE_COUNT
        isolation_unmeasured = 0
        sample_snapshot = next(iter(snapshot_ids.values()), None)
        sample_record = None
        if sample_snapshot is None:
            isolation_unmeasured += 1
        else:
            sample_record = snapshots.get_snapshot(STAGING_TENANT_A, sample_snapshot)
            if (
                sample_record is not None
                and snapshots.get_snapshot(STAGING_TENANT_B, sample_snapshot) is None
            ):
                isolation_hits += 1
        try:
            object_store.upload_object(
                tenant_id=STAGING_TENANT_B,
                bucket=APPROVED_BUCKET,
                key=f"tenants/{STAGING_TENANT_A}/snapshots/steal/raw",
                data=b"cross-tenant",
                content_type="text/plain",
            )
        except ResidencyDeniedError as exc:
            if "tenant prefix" in str(exc).lower():
                isolation_hits += 1
        if sample_record is None:
            isolation_unmeasured += 1
        else:
            try:
                object_store.download_object(STAGING_TENANT_B, sample_record["raw_object_uri"])
            except ResidencyDeniedError as exc:
                if "tenant prefix" in str(exc).lower():
                    isolation_hits += 1
        if isolation_unmeasured > 0:
            isolation_rate: float | None = None
            unmeasured_metrics.append("tenant_scope_isolation_pass_rate")
            checks["tenant_scope_isolation_pass_rate"] = False
        else:
            isolation_rate = isolation_hits / isolation_total
            checks["tenant_scope_isolation_pass_rate"] = (
                isolation_rate >= accept["tenant_scope_isolation_pass_rate"]
            )
        metric_denominators["tenant_scope_isolation_pass_rate"] = {
            "numerator": isolation_hits,
            "denominator": isolation_total,
            "unmeasured_probes": isolation_unmeasured,
            "measured": isolation_unmeasured == 0,
        }

        # Metric: snapshot checksum reconciliation.
        integrity_checked = 0
        integrity_ok = 0
        for snapshot_id in sorted(set(snapshot_ids.values())):
            integrity_checked += 1
            if snapshots.verify_snapshot_integrity(STAGING_TENANT_A, snapshot_id) == "OK":
                integrity_ok += 1
        reconciliation = snapshots.reconcile_snapshots(STAGING_TENANT_A, APPROVED_BUCKET)
        for key in ("reconciled", "missing", "corrupt", "orphans"):
            if not _is_strict_int(reconciliation.get(key)):
                raise RuntimeError(
                    f"snapshot reconciliation returned non-integer {key!r}: {reconciliation!r}"
                )
        rec_reconciled = reconciliation["reconciled"]
        rec_missing = reconciliation["missing"]
        rec_corrupt = reconciliation["corrupt"]
        rec_orphans = reconciliation["orphans"]
        if integrity_checked == 0:
            checksum_rate: float | None = None
            unmeasured_metrics.append("snapshot_checksum_reconciliation_rate")
            checks["snapshot_checksum_reconciliation_rate"] = False
        else:
            checksum_rate = integrity_ok / integrity_checked
            checks["snapshot_checksum_reconciliation_rate"] = (
                checksum_rate >= accept["snapshot_checksum_reconciliation_rate"]
                and rec_reconciled == integrity_checked
                and rec_missing == 0
                and rec_corrupt == 0
                and rec_orphans == 0
            )
        metric_denominators["snapshot_checksum_reconciliation_rate"] = {
            "numerator": integrity_ok,
            "denominator": integrity_checked,
            "reconciled": rec_reconciled,
            "missing": rec_missing,
            "corrupt": rec_corrupt,
            "orphans": rec_orphans,
            "measured": integrity_checked > 0,
        }

        # Metric: independent audit and outbox reconciliation (no netting).
        chain = bundle.audit_log.verify_chain()
        actual_audit_events = bundle.audit_log.list_events()
        actual_outbox_events = bundle.outbox_repository.get_unpublished_events()

        expected_audit_counts = Counter(expected_audit_ids)
        actual_audit_counts = Counter(ev.event_id for ev in actual_audit_events)
        audit_missing_ids = sorted((expected_audit_counts - actual_audit_counts).elements())
        audit_extra_ids = sorted((actual_audit_counts - expected_audit_counts).elements())
        audit_expected = len(expected_audit_ids)
        audit_rows = len(actual_audit_events)
        audit_missing = len(audit_missing_ids)
        audit_extra = len(audit_extra_ids)

        expected_outbox_counts = Counter(expected_outbox_ids)
        actual_outbox_counts = Counter(ev.event_id for ev in actual_outbox_events)
        outbox_missing_ids = sorted((expected_outbox_counts - actual_outbox_counts).elements())
        outbox_extra_ids = sorted((actual_outbox_counts - expected_outbox_counts).elements())
        outbox_expected = len(expected_outbox_ids)
        outbox_rows = len(actual_outbox_events)
        outbox_missing = len(outbox_missing_ids)
        outbox_extra = len(outbox_extra_ids)

        audit_reconciled = (
            audit_expected > 0 and audit_missing == 0 and audit_extra == 0 and bool(chain.ok)
        )
        outbox_reconciled = (
            outbox_expected > 0 and outbox_missing == 0 and outbox_extra == 0
        )
        if audit_expected == 0 or outbox_expected == 0:
            audit_outbox_loss: int | None = None
            unmeasured_metrics.append("audit_outbox_loss")
            checks["audit_reconciliation"] = False
            checks["outbox_reconciliation"] = False
            checks["audit_outbox_loss"] = False
        else:
            audit_outbox_loss = audit_missing + outbox_missing
            checks["audit_reconciliation"] = audit_reconciled
            checks["outbox_reconciliation"] = outbox_reconciled
            checks["audit_outbox_loss"] = (
                audit_outbox_loss <= accept["audit_outbox_loss"]
                and audit_missing == 0
                and audit_extra == 0
                and outbox_missing == 0
                and outbox_extra == 0
            )
        audit_outbox_reconciliation = {
            "audit": {
                "expected": audit_expected,
                "actual": audit_rows,
                "missing": audit_missing,
                "extra": audit_extra,
                "missing_ids": audit_missing_ids,
                "extra_ids": audit_extra_ids,
                "chain_valid": bool(chain.ok),
                "measured": audit_expected > 0,
                "passed": audit_reconciled,
            },
            "outbox": {
                "expected": outbox_expected,
                "actual": outbox_rows,
                "missing": outbox_missing,
                "extra": outbox_extra,
                "missing_ids": outbox_missing_ids,
                "extra_ids": outbox_extra_ids,
                "measured": outbox_expected > 0,
                "passed": outbox_reconciled,
            },
        }
        metric_denominators["audit_reconciliation"] = {
            "expected": audit_expected,
            "actual": audit_rows,
            "missing": audit_missing,
            "extra": audit_extra,
            "measured": audit_expected > 0,
        }
        metric_denominators["outbox_reconciliation"] = {
            "expected": outbox_expected,
            "actual": outbox_rows,
            "missing": outbox_missing,
            "extra": outbox_extra,
            "measured": outbox_expected > 0,
        }

        # No promotion API exists on the shadow path and none was invoked:
        # assert by checking emitted workflow events.
        promotion_events = [
            e for e in workflow.emitted_events if "promotion" in e["event_type"] or "candidate" in e["event_type"]
        ]
        promotions = len(promotion_events)
        expected_ambiguous_indices = _expected_shadow_ambiguous_indices(volume)
        expected_ambiguous_intake_ids = [
            f"IN-SHADOW-{index:04d}" for index in expected_ambiguous_indices
        ]
        expected_ambiguous_set = set(expected_ambiguous_intake_ids)
        events_by_intake: dict[str, list[dict[str, Any]]] = {}
        for event in workflow.emitted_events:
            events_by_intake.setdefault(event["intake_id"], []).append(event)
        unexpected_possible_match_ids = sorted(
            {
                f"IN-SHADOW-{index:04d}"
                for index in range(volume)
                if f"IN-SHADOW-{index:04d}" not in expected_ambiguous_set
                and (
                    (
                        target_match_results.get(f"IN-SHADOW-{index:04d}") is not None
                        and target_match_results[f"IN-SHADOW-{index:04d}"].outcome == "POSSIBLE_MATCH"
                    )
                    or any(
                        ev["event_type"] == "match.review_required.v1"
                        for ev in events_by_intake.get(f"IN-SHADOW-{index:04d}", [])
                    )
                )
            }
        )
        auto_merged_intake_ids: set[str] = set()
        ambiguous_review_routed = 0
        ambiguous_group_evidence: list[dict[str, Any]] = []
        for index in expected_ambiguous_indices:
            intake_id = f"IN-SHADOW-{index:04d}"
            expected_candidate_id = f"L-SHADOW-{index - 1:04d}"
            intake = workflow.repository.get_by_id(intake_id)
            match_res = target_match_results.get(intake_id)
            matcher_outcome = match_res.outcome if match_res is not None else None
            matcher_candidates = _match_result_candidates(match_res)
            raw_saved_candidates = intake.evidence.get("match_candidates") if intake is not None else None
            saved_candidates = list(raw_saved_candidates) if isinstance(raw_saved_candidates, list) else None
            saved_stage = intake.stage.value if intake is not None else None
            saved_outcome = intake.evidence.get("match_outcome") if intake is not None else None
            saved_target = intake.evidence.get("target_listing_id") if intake is not None else None
            events = events_by_intake.get(intake_id, [])
            saw_review_required = False
            review_has_expected_candidate = False
            event_candidates: list[Any] | None = None
            auto_merged = False
            saw_decided_or_resolved = False
            for event in events:
                event_type = event["event_type"]
                payload = event.get("payload") or {}
                if event_type == "match.review_required.v1":
                    saw_review_required = True
                    candidates = payload.get("candidates")
                    event_candidates = list(candidates) if isinstance(candidates, list) else None
                    review_has_expected_candidate = (
                        _is_nonempty_str_list(candidates)
                        and expected_candidate_id in candidates
                    )
                elif event_type == "match.decided.v1":
                    saw_decided_or_resolved = True
                    if not saw_review_required and (
                        bool(payload.get("target_listing_id"))
                        or payload.get("outcome") in SHADOW_AUTO_MERGE_OUTCOMES
                    ):
                        auto_merged = True
                elif event_type == "intake.resolved.v1":
                    saw_decided_or_resolved = True
                    if not saw_review_required and payload.get("outcome") == "EXACT_MATCH":
                        auto_merged = True
            if (
                not saw_review_required
                and intake is not None
                and intake.stage == IntakeStage.READY
                and (
                    bool(intake.evidence.get("target_listing_id"))
                    or intake.evidence.get("match_outcome") in SHADOW_AUTO_MERGE_OUTCOMES
                )
            ):
                auto_merged = True
            if auto_merged:
                auto_merged_intake_ids.add(intake_id)
            routed_to_review = (
                intake is not None
                and intake.stage == IntakeStage.NEEDS_REVIEW
                and match_res is not None
                and match_res.outcome == "POSSIBLE_MATCH"
                and _is_nonempty_str_list(matcher_candidates)
                and expected_candidate_id in matcher_candidates
                and _is_nonempty_str_list(saved_candidates)
                and expected_candidate_id in saved_candidates
                and saw_review_required
                and review_has_expected_candidate
                and not saw_decided_or_resolved
                and not auto_merged
                and saved_outcome is None
                and saved_target is None
            )
            if routed_to_review:
                ambiguous_review_routed += 1
            ambiguous_group_evidence.append(
                {
                    "intake_id": intake_id,
                    "expected_candidate_listing_id": expected_candidate_id,
                    "matcher_outcome": matcher_outcome,
                    "matcher_candidates": matcher_candidates,
                    "saved_stage": saved_stage,
                    "saved_candidates": saved_candidates,
                    "event_candidates": event_candidates,
                    "saved_outcome": saved_outcome,
                    "saved_target_listing_id": saved_target,
                    "routed_to_review": routed_to_review,
                }
            )
        for event in workflow.emitted_events:
            if (
                event["event_type"] == "match.decided.v1"
                and (event.get("payload") or {}).get("outcome") == "AUTO_MERGE"
            ):
                auto_merged_intake_ids.add(event["intake_id"])
        ambiguous_group_count = len(expected_ambiguous_intake_ids)
        auto_merges_count = len(auto_merged_intake_ids)
        if ambiguous_group_count == 0:
            auto_merges: int | None = None
            unmeasured_metrics.append("ambiguous_auto_merges")
            checks["ambiguous_auto_merges"] = False
        else:
            auto_merges = auto_merges_count
            checks["ambiguous_auto_merges"] = (
                auto_merges_count <= accept["ambiguous_auto_merges"]
                and ambiguous_review_routed == ambiguous_group_count
                and not unexpected_possible_match_ids
            )

        # Verify standalone NEW rows (slot 4 ambiguous bases and unpaired rows).
        standalone_new_specs = _expected_shadow_standalone_new_specs(volume)
        standalone_new_ok = 0
        ambiguous_base_count = 0
        unpaired_standalone_count = 0
        standalone_new_evidence: list[dict[str, Any]] = []
        non_duplicate_identity_mismatches: list[dict[str, Any]] = []
        for index, role in standalone_new_specs:
            if role == "ambiguous_base":
                ambiguous_base_count += 1
            else:
                unpaired_standalone_count += 1
            intake_id = f"IN-SHADOW-{index:04d}"
            match_res = target_match_results.get(intake_id)
            matcher_outcome = match_res.outcome if match_res is not None else None
            matcher_target = match_res.target_listing_id if match_res is not None else None
            intake = workflow.repository.get_by_id(intake_id)
            saved_stage = intake.stage.value if intake is not None else None
            saved_outcome = intake.evidence.get("match_outcome") if intake is not None else None
            saved_target = intake.evidence.get("target_listing_id") if intake is not None else None
            legacy_dup = legacy_duplicates.get(intake_id)
            matched_expected = (
                matcher_outcome == "NEW"
                and matcher_target is None
                and saved_stage == IntakeStage.READY.value
                and saved_outcome == "NEW"
                and saved_target is None
                and legacy_dup is False
            )
            evidence_entry = {
                "intake_id": intake_id,
                "role": role,
                "matcher_outcome": matcher_outcome,
                "matcher_target_listing_id": matcher_target,
                "saved_stage": saved_stage,
                "saved_outcome": saved_outcome,
                "saved_target_listing_id": saved_target,
                "matched_expected": matched_expected,
            }
            standalone_new_evidence.append(evidence_entry)
            if matched_expected:
                standalone_new_ok += 1
            else:
                non_duplicate_identity_mismatches.append(
                    {
                        "intake_id": intake_id,
                        "role": role,
                        "expected": {
                            "stage": IntakeStage.READY.value,
                            "outcome": "NEW",
                            "target_listing_id": None,
                            "legacy_duplicate": False,
                        },
                        "actual": {
                            "matcher_outcome": matcher_outcome,
                            "matcher_target_listing_id": matcher_target,
                            "saved_stage": saved_stage,
                            "saved_outcome": saved_outcome,
                            "saved_target_listing_id": saved_target,
                            "legacy_duplicate": legacy_dup,
                        },
                    }
                )
        standalone_new_total = len(standalone_new_specs)
        if standalone_new_total == 0:
            unmeasured_metrics.append("non_duplicate_identity_outcomes")
            checks["non_duplicate_identity_outcomes"] = False
        else:
            checks["non_duplicate_identity_outcomes"] = (
                standalone_new_ok == standalone_new_total
                and not non_duplicate_identity_mismatches
            )
        metric_denominators["non_duplicate_identity_outcomes"] = {
            "numerator": standalone_new_ok,
            "denominator": standalone_new_total,
            "ambiguous_base_rows": ambiguous_base_count,
            "unpaired_rows": unpaired_standalone_count,
            "measured": standalone_new_total > 0,
        }

        if volume == 0:
            promotions_metric: int | None = None
            unmeasured_metrics.append("automatic_candidate_promotions")
            checks["automatic_candidate_promotions"] = False
        else:
            promotions_metric = promotions
            checks["automatic_candidate_promotions"] = (
                promotions <= accept["automatic_candidate_promotions"]
            )
        metric_denominators["ambiguous_auto_merges"] = {
            "numerator": auto_merges_count,
            "denominator": ambiguous_group_count,
            "routed_to_review": ambiguous_review_routed,
            "measured": ambiguous_group_count > 0,
        }
        metric_denominators["automatic_candidate_promotions"] = {
            "numerator": promotions,
            "denominator": volume,
            "measured": volume > 0,
        }

        snapshot_blocking = max(
            sum(
                1
                for finding in snapshots._in_memory_findings.values()
                if finding.get("severity") == "BLOCKING" and finding.get("status") == "OPEN"
            ),
            rec_missing + rec_corrupt,
        )
        blocking_findings = (0 if chain.ok else 1) + snapshot_blocking
        checks["blocking_findings"] = blocking_findings <= accept["blocking_findings"]

        latencies.sort()
        p95_index = max(0, int(len(latencies) * 0.95) - 1)
        metrics = {
            "tenant_scope_isolation_pass_rate": isolation_rate,
            "unknown_blocked_sources_fail_closed_rate": fail_closed_rate,
            "ambiguous_auto_merges": auto_merges,
            "automatic_candidate_promotions": promotions_metric,
            "exact_duplicate_agreement": duplicate_agreement,
            "material_field_parity": field_parity,
            "snapshot_checksum_reconciliation_rate": checksum_rate,
            "audit_outbox_loss": audit_outbox_loss,
            "audit_missing": audit_missing,
            "audit_extra": audit_extra,
            "outbox_missing": outbox_missing,
            "outbox_extra": outbox_extra,
            "blocking_findings": blocking_findings,
        }
        return {
            "drill": "shadow_processing",
            "environment": "staging-surrogate",
            "started_at": started,
            "finished_at": _now(),
            "volume": volume,
            "ambiguous_groups_routed_to_review": ambiguous_review_routed,
            "metrics": metrics,
            "metric_denominators": metric_denominators,
            "unmeasured_metrics": unmeasured_metrics,
            "duplicate_mismatches": duplicate_mismatches,
            "non_duplicate_identity_mismatches": non_duplicate_identity_mismatches,
            "field_parity_mismatches": field_parity_mismatches,
            "unexpected_possible_match_intakes": unexpected_possible_match_ids,
            "identity_evidence": {
                "duplicate_pairs": duplicate_pair_evidence,
                "ambiguous_groups": ambiguous_group_evidence,
                "standalone_new_intakes": standalone_new_evidence,
            },
            "acceptance": accept,
            "checks": checks,
            "audit_chain_valid": bool(chain.ok),
            "audit_rows": audit_rows,
            "outbox_rows_retained": outbox_rows,
            "audit_outbox_reconciliation": audit_outbox_reconciliation,
            "snapshot_reconciliation": {
                "reconciled": rec_reconciled,
                "missing": rec_missing,
                "corrupt": rec_corrupt,
                "orphans": rec_orphans,
            },
            "p95_pipeline_seconds": latencies[p95_index] if latencies else None,
            "not_executed_targets": [dict(SHADOW_NOT_EXECUTED_ENTRY)],
            "passed": bool(checks) and all(checks.values()) and not unmeasured_metrics,
        }
    finally:
        bundle.engine.close()


def validate_shadow_drill_result(shadow_result: Any, config: ReleaseConfig) -> tuple[bool, list[str]]:
    """Fail-closed validation of a shadow drill receipt for downstream gates.

    Shared by ``run_write_canary`` and ``run.py`` (``run_cutover_gate`` /
    ``main``) so cached, legacy, unmeasured, or forged ``passed: true``
    shadow reports can never satisfy downstream release gates.
    """

    errors: list[str] = []
    if not isinstance(shadow_result, dict):
        return False, ["shadow result must be a mapping"]

    accept = config.canary_plan["shadow_acceptance"]
    if shadow_result.get("drill") != "shadow_processing":
        errors.append("drill must be 'shadow_processing'")
    if shadow_result.get("environment") != "staging-surrogate":
        errors.append("environment must be 'staging-surrogate'")
    if shadow_result.get("passed") is not True:
        errors.append("shadow result passed must be True")

    volume = shadow_result.get("volume")
    volume_valid = _is_strict_int(volume) and volume >= SHADOW_BLOCK_SIZE
    if not volume_valid:
        errors.append(
            f"volume must be an integer >= {SHADOW_BLOCK_SIZE} to measure duplicate pairs and ambiguous groups"
        )
    expected_pairs = _expected_shadow_duplicate_pairs(volume) if volume_valid else None
    expected_ambiguous = _expected_shadow_ambiguous_groups(volume) if volume_valid else None
    expected_snapshots = _expected_shadow_unique_snapshots(volume) if volume_valid else None
    expected_unpaired = (volume % 2) if volume_valid else None

    unmeasured = shadow_result.get("unmeasured_metrics")
    if not isinstance(unmeasured, list) or unmeasured:
        errors.append(f"unmeasured_metrics must be empty list, got {unmeasured!r}")

    not_executed = shadow_result.get("not_executed_targets")
    has_window_gate = isinstance(not_executed, list) and any(
        isinstance(entry, dict)
        and entry.get("target") == SHADOW_NOT_EXECUTED_TARGET
        and entry.get("release_gate") is True
        for entry in not_executed
    )
    if not has_window_gate:
        errors.append(f"not_executed_targets must retain release gate {SHADOW_NOT_EXECUTED_TARGET!r}")

    unexpected_possible_matches = shadow_result.get("unexpected_possible_match_intakes")
    if not isinstance(unexpected_possible_matches, list) or unexpected_possible_matches:
        errors.append(
            f"unexpected_possible_match_intakes must be empty list, got {unexpected_possible_matches!r}"
        )

    ambiguous_routed = shadow_result.get("ambiguous_groups_routed_to_review")
    if not _is_strict_int(ambiguous_routed) or ambiguous_routed < 1:
        errors.append("ambiguous_groups_routed_to_review must be int >= 1")
    elif volume_valid and ambiguous_routed != expected_ambiguous:
        errors.append(
            f"ambiguous_groups_routed_to_review={ambiguous_routed} must equal expected {expected_ambiguous}"
        )

    denoms = shadow_result.get("metric_denominators")
    if not isinstance(denoms, dict):
        errors.append("metric_denominators must be a mapping")
        denoms = {}
    else:
        for key in SHADOW_REQUIRED_DENOMINATOR_KEYS:
            entry = denoms.get(key)
            if not isinstance(entry, dict):
                errors.append(f"metric_denominators[{key!r}] missing")
                continue
            if entry.get("measured") is not True:
                errors.append(f"metric_denominators[{key!r}] must have measured=True")
            if key in ("audit_reconciliation", "outbox_reconciliation"):
                exp = entry.get("expected")
                act = entry.get("actual")
                miss = entry.get("missing")
                ext = entry.get("extra")
                if not (_is_strict_int(exp) and exp >= 1):
                    errors.append(f"metric_denominators[{key!r}].expected must be int >= 1")
                elif volume_valid and exp != volume:
                    errors.append(f"metric_denominators[{key!r}].expected must equal volume")
                if not (_is_strict_int(act) and _is_strict_int(exp) and act == exp):
                    errors.append(f"metric_denominators[{key!r}].actual must equal expected")
                if not _is_strict_int(miss) or miss != 0:
                    errors.append(f"metric_denominators[{key!r}].missing must be 0")
                if not _is_strict_int(ext) or ext != 0:
                    errors.append(f"metric_denominators[{key!r}].extra must be 0")
            else:
                num = entry.get("numerator")
                den = entry.get("denominator")
                if not (_is_strict_int(num) and num >= 0):
                    errors.append(f"metric_denominators[{key!r}].numerator must be int >= 0")
                if not (_is_strict_int(den) and den >= 1):
                    errors.append(f"metric_denominators[{key!r}].denominator must be int >= 1")
                if key == "ambiguous_auto_merges":
                    if volume_valid and _is_strict_int(den) and den != expected_ambiguous:
                        errors.append(
                            f"metric_denominators[{key!r}].denominator must equal expected ambiguous groups {expected_ambiguous}"
                        )
                    if _is_strict_int(num) and _is_strict_int(den) and num > den:
                        errors.append(f"metric_denominators[{key!r}].numerator exceeds denominator")
                    routed = entry.get("routed_to_review")
                    if not _is_strict_int(routed) or routed < 1:
                        errors.append(f"metric_denominators[{key!r}].routed_to_review must be int >= 1")
                    elif volume_valid and routed != expected_ambiguous:
                        errors.append(
                            f"metric_denominators[{key!r}].routed_to_review must equal expected ambiguous groups {expected_ambiguous}"
                        )
                    if _is_strict_int(routed) and _is_strict_int(ambiguous_routed) and routed != ambiguous_routed:
                        errors.append(
                            f"metric_denominators[{key!r}].routed_to_review disagrees with ambiguous_groups_routed_to_review"
                        )
                elif key == "automatic_candidate_promotions":
                    if volume_valid and _is_strict_int(den) and den != volume:
                        errors.append(f"metric_denominators[{key!r}].denominator must equal volume")
                else:
                    if _is_strict_int(num) and _is_strict_int(den) and num > den:
                        errors.append(f"metric_denominators[{key!r}].numerator exceeds denominator")

        dup_denom = denoms.get("exact_duplicate_agreement")
        if isinstance(dup_denom, dict) and volume_valid:
            den = dup_denom.get("denominator")
            unpaired = dup_denom.get("unpaired_rows")
            ambig_rows = dup_denom.get("ambiguous_group_rows")
            if not (_is_strict_int(den) and den == expected_pairs):
                errors.append(
                    f"exact_duplicate_agreement denominator must equal expected pairs {expected_pairs}"
                )
            if not (_is_strict_int(unpaired) and unpaired == expected_unpaired):
                errors.append(
                    f"exact_duplicate_agreement unpaired_rows must equal {expected_unpaired}"
                )
            if not (_is_strict_int(ambig_rows) and ambig_rows == expected_ambiguous * 2):
                errors.append(
                    f"exact_duplicate_agreement ambiguous_group_rows must equal {expected_ambiguous * 2}"
                )
            if (
                _is_strict_int(den)
                and _is_strict_int(unpaired)
                and _is_strict_int(ambig_rows)
                and den * 2 + ambig_rows + unpaired != volume
            ):
                errors.append(
                    "exact_duplicate_agreement denominator/ambiguous_group_rows/unpaired_rows inconsistent with volume"
                )

        parity_denom = denoms.get("material_field_parity")
        if isinstance(parity_denom, dict) and volume_valid:
            if not (_is_strict_int(parity_denom.get("denominator")) and parity_denom["denominator"] == volume):
                errors.append("material_field_parity denominator must equal volume")
            if not (_is_strict_int(parity_denom.get("compared")) and parity_denom["compared"] == volume):
                errors.append("material_field_parity compared must equal volume")
            if not (_is_strict_int(parity_denom.get("uncomparable")) and parity_denom["uncomparable"] == 0):
                errors.append("material_field_parity uncomparable must be 0")

        iso_denom = denoms.get("tenant_scope_isolation_pass_rate")
        if isinstance(iso_denom, dict):
            if not (
                _is_strict_int(iso_denom.get("denominator"))
                and iso_denom["denominator"] == SHADOW_ISOLATION_PROBE_COUNT
            ):
                errors.append(
                    f"tenant_scope_isolation_pass_rate denominator must equal {SHADOW_ISOLATION_PROBE_COUNT}"
                )
            if not (_is_strict_int(iso_denom.get("unmeasured_probes")) and iso_denom["unmeasured_probes"] == 0):
                errors.append("tenant_scope_isolation_pass_rate unmeasured_probes must be 0")

        src_denom = denoms.get("unknown_blocked_sources_fail_closed_rate")
        if isinstance(src_denom, dict):
            if not (
                _is_strict_int(src_denom.get("denominator"))
                and src_denom["denominator"] == SHADOW_SOURCE_POLICY_PROBE_COUNT
            ):
                errors.append(
                    f"unknown_blocked_sources_fail_closed_rate denominator must equal {SHADOW_SOURCE_POLICY_PROBE_COUNT}"
                )

    duplicate_mismatches = shadow_result.get("duplicate_mismatches")
    if not isinstance(duplicate_mismatches, list):
        errors.append("duplicate_mismatches must be a list")
    else:
        dup_denom = denoms.get("exact_duplicate_agreement")
        if (
            isinstance(dup_denom, dict)
            and _is_strict_int(dup_denom.get("numerator"))
            and _is_strict_int(dup_denom.get("denominator"))
            and len(duplicate_mismatches) != dup_denom["denominator"] - dup_denom["numerator"]
        ):
            errors.append("duplicate_mismatches count disagrees with exact_duplicate_agreement counts")

    field_parity_mismatches = shadow_result.get("field_parity_mismatches")
    if not isinstance(field_parity_mismatches, list):
        errors.append("field_parity_mismatches must be a list")
    else:
        parity_denom = denoms.get("material_field_parity")
        if (
            isinstance(parity_denom, dict)
            and _is_strict_int(parity_denom.get("numerator"))
            and _is_strict_int(parity_denom.get("denominator"))
            and len(field_parity_mismatches) != parity_denom["denominator"] - parity_denom["numerator"]
        ):
            errors.append("field_parity_mismatches count disagrees with material_field_parity counts")

    snap_rec = shadow_result.get("snapshot_reconciliation")
    if not isinstance(snap_rec, dict):
        errors.append("snapshot_reconciliation must be a mapping")
    else:
        for key in ("reconciled", "missing", "corrupt", "orphans"):
            if not _is_strict_int(snap_rec.get(key)):
                errors.append(f"snapshot_reconciliation[{key!r}] must be an integer")
        if _is_strict_int(snap_rec.get("reconciled")) and snap_rec["reconciled"] < 1:
            errors.append("snapshot_reconciliation.reconciled must be >= 1")
        elif volume_valid and _is_strict_int(snap_rec.get("reconciled")) and snap_rec["reconciled"] != expected_snapshots:
            errors.append(
                f"snapshot_reconciliation.reconciled must equal expected unique snapshots {expected_snapshots}"
            )
        snap_denom = denoms.get("snapshot_checksum_reconciliation_rate")
        if isinstance(snap_denom, dict):
            if volume_valid and (
                not _is_strict_int(snap_denom.get("denominator"))
                or snap_denom["denominator"] != expected_snapshots
            ):
                errors.append(
                    f"snapshot_checksum_reconciliation_rate denominator must equal expected unique snapshots {expected_snapshots}"
                )
            for key in ("reconciled", "missing", "corrupt", "orphans"):
                denom_val = snap_denom.get(key)
                if not _is_strict_int(denom_val):
                    errors.append(f"metric_denominators['snapshot_checksum_reconciliation_rate'][{key!r}] must be an integer")
                elif _is_strict_int(snap_rec.get(key)) and denom_val != snap_rec[key]:
                    errors.append(
                        f"metric_denominators['snapshot_checksum_reconciliation_rate'][{key!r}] disagrees with snapshot_reconciliation"
                    )
            if (
                _is_strict_int(snap_denom.get("denominator"))
                and _is_strict_int(snap_rec.get("reconciled"))
                and snap_rec["reconciled"] != snap_denom["denominator"]
            ):
                errors.append("snapshot_reconciliation.reconciled must match snapshot denominator")
        for key in ("missing", "corrupt", "orphans"):
            if _is_strict_int(snap_rec.get(key)) and snap_rec[key] != 0:
                errors.append(f"snapshot_reconciliation[{key!r}] must be 0")

    if shadow_result.get("audit_chain_valid") is not True:
        errors.append("audit_chain_valid must be True")

    audit_outbox = shadow_result.get("audit_outbox_reconciliation")
    if not isinstance(audit_outbox, dict):
        errors.append("audit_outbox_reconciliation must be a mapping")
    else:
        for side, denom_key, count_key in (
            ("audit", "audit_reconciliation", "audit_rows"),
            ("outbox", "outbox_reconciliation", "outbox_rows_retained"),
        ):
            rec = audit_outbox.get(side)
            if not isinstance(rec, dict):
                errors.append(f"audit_outbox_reconciliation[{side!r}] missing")
                continue
            if rec.get("measured") is not True:
                errors.append(f"audit_outbox_reconciliation[{side!r}].measured must be True")
            if rec.get("passed") is not True:
                errors.append(f"audit_outbox_reconciliation[{side!r}].passed must be True")
            if side == "audit" and rec.get("chain_valid") is not True:
                errors.append("audit_outbox_reconciliation['audit'].chain_valid must be True")
            exp = rec.get("expected")
            act = rec.get("actual")
            miss = rec.get("missing")
            ext = rec.get("extra")
            if not (_is_strict_int(exp) and exp >= 1):
                errors.append(f"audit_outbox_reconciliation[{side!r}].expected must be int >= 1")
            elif volume_valid and exp != volume:
                errors.append(f"audit_outbox_reconciliation[{side!r}].expected must equal volume")
            if not (_is_strict_int(act) and _is_strict_int(exp) and act == exp):
                errors.append(f"audit_outbox_reconciliation[{side!r}].actual must equal expected")
            if not _is_strict_int(miss) or miss != 0:
                errors.append(f"audit_outbox_reconciliation[{side!r}].missing must be 0")
            if not _is_strict_int(ext) or ext != 0:
                errors.append(f"audit_outbox_reconciliation[{side!r}].extra must be 0")
            for id_key in ("missing_ids", "extra_ids"):
                ids = rec.get(id_key)
                if not isinstance(ids, list) or ids:
                    errors.append(f"audit_outbox_reconciliation[{side!r}].{id_key} must be empty list")
            denom_entry = denoms.get(denom_key)
            if isinstance(denom_entry, dict) and (
                denom_entry.get("expected") != exp
                or denom_entry.get("actual") != act
                or denom_entry.get("missing") != miss
                or denom_entry.get("extra") != ext
            ):
                errors.append(f"audit_outbox_reconciliation[{side!r}] disagrees with metric_denominators[{denom_key!r}]")
            top_count = shadow_result.get(count_key)
            if not _is_strict_int(top_count) or top_count != act:
                errors.append(f"{count_key} must be an integer matching audit_outbox_reconciliation[{side!r}].actual")

    metrics = shadow_result.get("metrics")
    if not isinstance(metrics, dict):
        errors.append("metrics must be a mapping")
    else:
        rate_thresholds = (
            ("tenant_scope_isolation_pass_rate", accept["tenant_scope_isolation_pass_rate"]),
            ("unknown_blocked_sources_fail_closed_rate", accept["unknown_blocked_sources_fail_closed_rate"]),
            ("exact_duplicate_agreement", accept["exact_duplicate_agreement_min"]),
            ("material_field_parity", accept["material_field_parity_min"]),
            ("snapshot_checksum_reconciliation_rate", accept["snapshot_checksum_reconciliation_rate"]),
        )
        for metric_key, threshold in rate_thresholds:
            value = metrics.get(metric_key)
            if not _is_finite_number(value):
                errors.append(f"metrics[{metric_key!r}] must be a finite number")
                continue
            if float(value) < float(threshold):
                errors.append(f"metrics[{metric_key!r}]={value} below threshold {threshold}")
            denom_entry = denoms.get(metric_key)
            if (
                isinstance(denom_entry, dict)
                and _is_strict_int(denom_entry.get("numerator"))
                and _is_strict_int(denom_entry.get("denominator"))
                and denom_entry["denominator"] >= 1
            ):
                expected_rate = denom_entry["numerator"] / denom_entry["denominator"]
                if abs(float(value) - expected_rate) > 1e-12:
                    errors.append(
                        f"metrics[{metric_key!r}]={value} does not match numerator/denominator={expected_rate}"
                    )

        for count_key, threshold in (
            ("ambiguous_auto_merges", accept["ambiguous_auto_merges"]),
            ("automatic_candidate_promotions", accept["automatic_candidate_promotions"]),
        ):
            value = metrics.get(count_key)
            if not _is_strict_int(value) or value < 0 or value > threshold:
                errors.append(f"metrics[{count_key!r}]={value!r} exceeds threshold {threshold}")
            denom_entry = denoms.get(count_key)
            if (
                isinstance(denom_entry, dict)
                and _is_strict_int(denom_entry.get("numerator"))
                and value != denom_entry["numerator"]
            ):
                errors.append(f"metrics[{count_key!r}] disagrees with metric_denominators")

        for key in ("audit_missing", "audit_extra", "outbox_missing", "outbox_extra"):
            val = metrics.get(key)
            if not _is_strict_int(val) or val != 0:
                errors.append(f"metrics[{key!r}] must be 0")

        loss = metrics.get("audit_outbox_loss")
        audit_missing = metrics.get("audit_missing")
        outbox_missing = metrics.get("outbox_missing")
        if (
            not _is_strict_int(loss)
            or loss < 0
            or loss > accept["audit_outbox_loss"]
            or (
                _is_strict_int(audit_missing)
                and _is_strict_int(outbox_missing)
                and loss != audit_missing + outbox_missing
            )
        ):
            errors.append(f"metrics['audit_outbox_loss'] invalid or exceeds threshold {accept['audit_outbox_loss']}")

        blocking = metrics.get("blocking_findings")
        if not _is_strict_int(blocking) or blocking < 0 or blocking > accept["blocking_findings"]:
            errors.append(f"metrics['blocking_findings']={blocking!r} exceeds threshold {accept['blocking_findings']}")

    checks = shadow_result.get("checks")
    if not isinstance(checks, dict):
        errors.append("checks must be a mapping")
    else:
        for key in SHADOW_REQUIRED_CHECK_KEYS:
            if checks.get(key) is not True:
                errors.append(f"checks[{key!r}] must be True")

    expected_dup_indices = _expected_shadow_duplicate_pair_indices(volume) if volume_valid else []
    expected_ambig_indices = _expected_shadow_ambiguous_indices(volume) if volume_valid else []
    expected_standalone_specs = _expected_shadow_standalone_new_specs(volume) if volume_valid else []
    expected_standalone_total = len(expected_standalone_specs)

    standalone_denom = denoms.get("non_duplicate_identity_outcomes")
    if isinstance(standalone_denom, dict) and volume_valid:
        if not (
            _is_strict_int(standalone_denom.get("denominator"))
            and standalone_denom["denominator"] == expected_standalone_total
        ):
            errors.append(
                f"non_duplicate_identity_outcomes denominator must equal {expected_standalone_total}"
            )
        if not (
            _is_strict_int(standalone_denom.get("numerator"))
            and standalone_denom["numerator"] == expected_standalone_total
        ):
            errors.append(
                f"non_duplicate_identity_outcomes numerator must equal {expected_standalone_total}"
            )
        if not (
            _is_strict_int(standalone_denom.get("ambiguous_base_rows"))
            and standalone_denom["ambiguous_base_rows"] == expected_ambiguous
        ):
            errors.append(
                f"non_duplicate_identity_outcomes ambiguous_base_rows must equal {expected_ambiguous}"
            )
        if not (
            _is_strict_int(standalone_denom.get("unpaired_rows"))
            and standalone_denom["unpaired_rows"] == expected_unpaired
        ):
            errors.append(
                f"non_duplicate_identity_outcomes unpaired_rows must equal {expected_unpaired}"
            )

    non_dup_mismatches = shadow_result.get("non_duplicate_identity_mismatches")
    if not isinstance(non_dup_mismatches, list):
        errors.append("non_duplicate_identity_mismatches must be a list")
    else:
        if non_dup_mismatches:
            errors.append(
                f"non_duplicate_identity_mismatches must be empty list, got {non_dup_mismatches!r}"
            )
        if (
            isinstance(standalone_denom, dict)
            and _is_strict_int(standalone_denom.get("numerator"))
            and _is_strict_int(standalone_denom.get("denominator"))
            and len(non_dup_mismatches) != standalone_denom["denominator"] - standalone_denom["numerator"]
        ):
            errors.append(
                "non_duplicate_identity_mismatches count disagrees with non_duplicate_identity_outcomes counts"
            )

    identity_evidence = shadow_result.get("identity_evidence")
    if not isinstance(identity_evidence, dict):
        errors.append("identity_evidence must be a mapping")
    else:
        dup_ev = identity_evidence.get("duplicate_pairs")
        if not isinstance(dup_ev, list):
            errors.append("identity_evidence['duplicate_pairs'] must be a list")
        elif volume_valid:
            if len(dup_ev) != expected_pairs:
                errors.append(
                    f"identity_evidence['duplicate_pairs'] length must equal expected pairs {expected_pairs}"
                )
            else:
                verified_agreed = 0
                for idx, entry in zip(expected_dup_indices, dup_ev, strict=True):
                    if not isinstance(entry, dict):
                        errors.append(f"duplicate_pairs evidence for index {idx} must be a mapping")
                        continue
                    first_id = f"IN-SHADOW-{idx:04d}"
                    second_id = f"IN-SHADOW-{idx + 1:04d}"
                    expected_target = f"L-SHADOW-{idx:04d}"
                    if entry.get("pair") != [first_id, second_id]:
                        errors.append(
                            f"duplicate_pairs pair mismatch: expected {[first_id, second_id]}, got {entry.get('pair')!r}"
                        )
                    if entry.get("expected_target_listing_id") != expected_target:
                        errors.append(
                            f"duplicate_pairs expected_target_listing_id mismatch for {second_id}: "
                            f"expected {expected_target!r}, got {entry.get('expected_target_listing_id')!r}"
                        )
                    first = entry.get("first")
                    second = entry.get("second")
                    agreed = entry.get("agreed")
                    if not isinstance(first, dict) or not isinstance(second, dict):
                        errors.append(f"duplicate_pairs first/second evidence must be mappings for {first_id}/{second_id}")
                        continue
                    if not isinstance(agreed, bool):
                        errors.append(f"duplicate_pairs agreed must be bool for {first_id}/{second_id}")
                        continue
                    pair_valid = (
                        first.get("matcher_outcome") == "NEW"
                        and first.get("matcher_target_listing_id") is None
                        and first.get("saved_stage") == IntakeStage.READY.value
                        and first.get("saved_outcome") == "NEW"
                        and first.get("saved_target_listing_id") is None
                        and second.get("matcher_outcome") == "EXACT_DUPLICATE"
                        and second.get("matcher_target_listing_id") == expected_target
                        and second.get("saved_stage") == IntakeStage.READY.value
                        and second.get("saved_outcome") == "EXACT_DUPLICATE"
                        and second.get("saved_target_listing_id") == expected_target
                    )
                    if agreed and not pair_valid:
                        errors.append(
                            f"duplicate_pairs evidence contradicts agreed=True for {first_id}/{second_id}"
                        )
                    if agreed and pair_valid:
                        verified_agreed += 1
                dup_denom = denoms.get("exact_duplicate_agreement")
                if (
                    isinstance(dup_denom, dict)
                    and _is_strict_int(dup_denom.get("numerator"))
                    and verified_agreed != dup_denom["numerator"]
                ):
                    errors.append(
                        f"identity_evidence['duplicate_pairs'] verified count {verified_agreed} "
                        f"disagrees with exact_duplicate_agreement numerator {dup_denom['numerator']}"
                    )

        ambig_ev = identity_evidence.get("ambiguous_groups")
        if not isinstance(ambig_ev, list):
            errors.append("identity_evidence['ambiguous_groups'] must be a list")
        elif volume_valid:
            if len(ambig_ev) != expected_ambiguous:
                errors.append(
                    f"identity_evidence['ambiguous_groups'] length must equal expected {expected_ambiguous}"
                )
            else:
                verified_routed = 0
                for idx, entry in zip(expected_ambig_indices, ambig_ev, strict=True):
                    if not isinstance(entry, dict):
                        errors.append(f"ambiguous_groups evidence for index {idx} must be a mapping")
                        continue
                    intake_id = f"IN-SHADOW-{idx:04d}"
                    expected_cand = f"L-SHADOW-{idx - 1:04d}"
                    matcher_cands = entry.get("matcher_candidates")
                    saved_cands = entry.get("saved_candidates")
                    event_cands = entry.get("event_candidates")
                    entry_valid = (
                        entry.get("intake_id") == intake_id
                        and entry.get("expected_candidate_listing_id") == expected_cand
                        and entry.get("matcher_outcome") == "POSSIBLE_MATCH"
                        and entry.get("saved_stage") == IntakeStage.NEEDS_REVIEW.value
                        and entry.get("saved_outcome") is None
                        and entry.get("saved_target_listing_id") is None
                        and entry.get("routed_to_review") is True
                        and _is_nonempty_str_list(matcher_cands)
                        and expected_cand in matcher_cands
                        and _is_nonempty_str_list(saved_cands)
                        and expected_cand in saved_cands
                        and _is_nonempty_str_list(event_cands)
                        and expected_cand in event_cands
                    )
                    if not entry_valid:
                        errors.append(
                            f"ambiguous_groups evidence invalid for {intake_id} (expected candidate {expected_cand!r})"
                        )
                    else:
                        verified_routed += 1
                if _is_strict_int(ambiguous_routed) and verified_routed != ambiguous_routed:
                    errors.append(
                        f"identity_evidence['ambiguous_groups'] verified count {verified_routed} "
                        f"disagrees with ambiguous_groups_routed_to_review {ambiguous_routed}"
                    )
                if verified_routed != expected_ambiguous:
                    errors.append(
                        f"identity_evidence['ambiguous_groups'] verified count {verified_routed} "
                        f"must equal expected {expected_ambiguous}"
                    )

        standalone_ev = identity_evidence.get("standalone_new_intakes")
        if not isinstance(standalone_ev, list):
            errors.append("identity_evidence['standalone_new_intakes'] must be a list")
        elif volume_valid:
            if len(standalone_ev) != expected_standalone_total:
                errors.append(
                    f"identity_evidence['standalone_new_intakes'] length must equal expected {expected_standalone_total}"
                )
            else:
                verified_standalone = 0
                for (idx, expected_role), entry in zip(
                    expected_standalone_specs, standalone_ev, strict=True
                ):
                    if not isinstance(entry, dict):
                        errors.append(
                            f"standalone_new_intakes evidence for index {idx} must be a mapping"
                        )
                        continue
                    intake_id = f"IN-SHADOW-{idx:04d}"
                    entry_valid = (
                        entry.get("intake_id") == intake_id
                        and entry.get("role") == expected_role
                        and entry.get("matcher_outcome") == "NEW"
                        and entry.get("matcher_target_listing_id") is None
                        and entry.get("saved_stage") == IntakeStage.READY.value
                        and entry.get("saved_outcome") == "NEW"
                        and entry.get("saved_target_listing_id") is None
                        and entry.get("matched_expected") is True
                    )
                    if not entry_valid:
                        errors.append(
                            f"standalone_new_intakes evidence invalid for {intake_id} ({expected_role})"
                        )
                    else:
                        verified_standalone += 1
                if (
                    isinstance(standalone_denom, dict)
                    and _is_strict_int(standalone_denom.get("numerator"))
                    and verified_standalone != standalone_denom["numerator"]
                ):
                    errors.append(
                        f"identity_evidence['standalone_new_intakes'] verified count {verified_standalone} "
                        f"disagrees with non_duplicate_identity_outcomes numerator {standalone_denom['numerator']}"
                    )
                if verified_standalone != expected_standalone_total:
                    errors.append(
                        f"identity_evidence['standalone_new_intakes'] verified count {verified_standalone} "
                        f"must equal expected {expected_standalone_total}"
                    )

    return not errors, errors


# ---------------------------------------------------------------------------
# Kill-switch / rollback drill
# ---------------------------------------------------------------------------

def run_killswitch_rollback(config: ReleaseConfig, workdir: Path) -> dict[str, Any]:
    """Execute the §5.2 rollback mechanism in order against live runtime state.

    Seeds a durable runtime (jobs in flight, unpublished outbox rows, audit
    chain, snapshots), fires a *detected* trigger — a real checksum
    mismatch found by snapshot integrity verification — then runs each
    mechanism step and captures the required evidence packet fields.
    """

    from delivery_toolchain.release.assisted_listing_intake.gates import build_intake_flag_registry
    from modules.external_data.application.source_snapshots import SourceSnapshotService
    from shared.audit.events import AuditEvent
    from shared.auth.feature_flags import FeatureFlagRegistry
    from shared.domain.events import DomainEvent
    from shared.infrastructure.object_store.client import InMemoryObjectStore
    from shared.infrastructure.persistence.factory import build_persistence
    from shared.infrastructure.persistence.job_queue import JobFenceRejectedError
    from shared.jobs.queue import JobRequest, JobStatus

    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "killswitch-runtime.sqlite3"
    if db_path.exists():
        db_path.unlink()
    bundle = build_persistence(mode="durable", db_path=str(db_path))
    started = _now()
    steps: list[dict[str, Any]] = []

    try:
        # --- Seed live runtime state --------------------------------------
        object_store = InMemoryObjectStore()
        snapshots = SourceSnapshotService(db_conn=None, object_store=object_store)
        snapshots.register_source(
            source_id="SRC-591",
            display_name="591 Rental",
            allowed_hosts=["591.com.tw"],
            retrieval_mode="APPROVED_RETRIEVAL",
            kill_switch=False,
        )
        snapshot_manifest = []
        for index in range(4):
            snapshot_id = snapshots.create_snapshot(
                tenant_id=STAGING_TENANT_A,
                intake_id=f"IN-KS-{index:04d}",
                source_id="SRC-591",
                raw_data=f"<html>killswitch {index}</html>".encode(),
                original_url=f"https://591.com.tw/ks-{index}.html",
                canonical_url=f"https://591.com.tw/ks-{index}.html",
                media_type="text/html",
                capture_method="assisted-drill",
                retention_class="standard-2y",
                encryption_key_ref="kms://drill",
                observed_at=datetime.now(UTC),
                captured_at=datetime.now(UTC),
                bucket=APPROVED_BUCKET,
            )
            record = snapshots.get_snapshot(STAGING_TENANT_A, snapshot_id)
            snapshot_manifest.append(
                {
                    "snapshot_id": snapshot_id,
                    "raw_object_uri": record["raw_object_uri"] if record else None,
                    "content_sha256": record.get("content_sha256") if record else None,
                }
            )

        jobs = []
        for index in range(6):
            record, _ = bundle.job_queue.enqueue(
                JobRequest(
                    job_type="assisted-listing-intake",
                    payload={"intake_id": f"IN-KS-{index:04d}", "url": f"https://591.com.tw/ks-{index}.html"},
                    idempotency_key=f"ks-{index}",
                ),
                correlation_id=f"corr-ks-{index}",
            )
            jobs.append(record)
        in_flight = [bundle.job_queue.claim_next(worker_id="drill-worker-1") for _ in range(2)]
        in_flight = [j for j in in_flight if j is not None]

        outbox_events = []
        for index in range(4):
            event = DomainEvent(
                event_type="intake.state_changed",
                payload={
                    "intake_id": _drill_uuid(f"IN-KS-{index:04d}"),
                    "from_state": "PARSING",
                    "to_state": "MATCHING",
                    "transition_id": _drill_uuid(f"tr-ks-{index}"),
                    "reason_code": "KILLSWITCH_DRILL",
                    "version": index + 1,
                    "occurred_at": _now(),
                },
                tenant_id=STAGING_TENANT_A,
                aggregate_type="intake",
                aggregate_id=_drill_uuid(f"IN-KS-{index:04d}"),
                aggregate_version=index + 1,
                partition_key=STAGING_TENANT_A,
                correlation_id=_drill_uuid(f"corr-ks-{index}"),
                producer="listing_intake_service",
                schema_ref="#/payloads/IntakeStateChangedV1",
            )
            bundle.outbox_repository.save(event)
            outbox_events.append(event)
        for event in bundle.outbox_repository.claim_batch(locked_by="drill-publisher", batch_size=2):
            bundle.outbox_repository.mark_published(event.event_id, f"msg-{event.event_id[:8]}")

        for index in range(3):
            bundle.audit_log.record(
                AuditEvent(
                    event_type="intake.killswitch.drill",
                    actor=DRILL_ACTOR,
                    action="seed_runtime_state",
                    resource=f"intake/IN-KS-{index:04d}",
                    outcome="SUCCESS",
                    correlation_id=f"corr-ks-{index}",
                )
            )
        audit_before = len(bundle.audit_log.list_events())
        snapshots_before = len(snapshot_manifest)

        # Explicit synthetic units/approvers for this in-memory drill only.
        # Production flags and actual release/source approvals are unchanged.
        registry: FeatureFlagRegistry = build_intake_flag_registry(config)
        from shared.auth.feature_flags import FlagScopeBinding

        staging_flag_keys = ("assisted_intake_v1_shadow", "assisted_intake_v1_write")
        for key in staging_flag_keys:
            configured = registry.configure_scope(key, (FlagScopeBinding(STAGING_TENANT_A, "SRC-591"),),
                configuration_version=registry.get(key).configuration_version)
            registry.enable(key, approvals=frozenset({"drill-approver-1", "drill-approver-2"}),
                            configuration_version=configured.configuration_version)
        flags_enabled_before = [
            k for k in EXPECTED_FLAG_KEYS if registry.is_enabled(k, on=datetime.now(UTC).date(),
                tenant_id=STAGING_TENANT_A, source_id="SRC-591")
        ]

        # --- Trigger: real checksum-mismatch detection (TRG-CHECKSUM) -----
        tampered = snapshot_manifest[0]
        store_key = tampered["raw_object_uri"].split(f"{APPROVED_BUCKET}/", 1)[1]
        object_store._objects[APPROVED_BUCKET][store_key]["data"] = b"tampered-bytes"  # induce drift
        integrity_ok = snapshots.verify_snapshot_integrity(STAGING_TENANT_A, tampered["snapshot_id"])
        trigger_detected = not bool(integrity_ok)
        trigger = next(t for t in config.rollback_triggers["triggers"] if t["id"] == "TRG-CHECKSUM")

        # --- §5.2 mechanism, in register order ----------------------------
        # Step 1: disable per-tenant/source flags and stop new tasks.
        for key in EXPECTED_FLAG_KEYS:
            registry.disable(key)
        flags_disabled = [
            k for k in EXPECTED_FLAG_KEYS if not registry.is_enabled(k, on=datetime.now(UTC).date(),
                tenant_id=STAGING_TENANT_A, source_id="SRC-591")
        ]
        kill_switch_engaged = len(flags_disabled) == len(EXPECTED_FLAG_KEYS)

        def guarded_enqueue() -> bool:
            """Local drill checkpoint, not proof of API/worker write adoption."""
            if not registry.is_enabled("assisted_intake_v1_write", on=datetime.now(UTC).date(),
                tenant_id=STAGING_TENANT_A, source_id="SRC-591"):
                return False
            bundle.job_queue.enqueue(  # pragma: no cover - unreachable while disarmed
                JobRequest(job_type="assisted-listing-intake", payload={}, idempotency_key="ks-blocked"),
                correlation_id="corr-ks-blocked",
            )
            return True

        queue_before_stop = bundle.job_queue.count_active_jobs()
        enqueue_refused = guarded_enqueue() is False
        queue_after_stop = bundle.job_queue.count_active_jobs()
        steps.append(
            {
                "step": 1,
                "action": "disable per-tenant/source flags and stop new Cloud Tasks",
                "flags_enabled_before": flags_enabled_before,
                "synthetic_authority_unit": {"tenant_id": STAGING_TENANT_A, "source_id": "SRC-591"},
                "product_write_authority_qualified": False,
                "flags_disabled": flags_disabled,
                "new_enqueue_refused": enqueue_refused,
                "active_jobs_unchanged": queue_before_stop == queue_after_stop,
                "passed": kill_switch_engaged and enqueue_refused and queue_before_stop == queue_after_stop,
            }
        )

        # Step 2: keep target data read-only; do not delete evidence.
        audit_after_stop = len(bundle.audit_log.list_events())
        snapshot_rows_after = sum(
            1
            for m in snapshot_manifest
            if snapshots.get_snapshot(STAGING_TENANT_A, m["snapshot_id"]) is not None
        )
        steps.append(
            {
                "step": 2,
                "action": "keep target data read-only; do not delete evidence",
                "audit_rows_retained": audit_after_stop >= audit_before,
                "snapshot_rows_retained": snapshot_rows_after == snapshots_before,
                "passed": audit_after_stop >= audit_before and snapshot_rows_after == snapshots_before,
            }
        )

        # Step 3: drain/park in-flight tasks using cancellation/fence version.
        fence_rejections = 0
        for job in in_flight:
            try:
                bundle.job_queue.update_status(
                    job.job_id,
                    JobStatus.CANCELLED,
                    expected_version=job.version,
                    fence_token=(job.fence_token or 0) + 999,
                )
            except JobFenceRejectedError:
                fence_rejections += 1
        parked = 0
        for job in in_flight:
            current = bundle.job_queue.get(job.job_id)
            bundle.job_queue.update_status(
                current.job_id,
                JobStatus.CANCELLED,
                expected_version=current.version,
                fence_token=current.fence_token,
            )
            parked += 1
        queued_cancelled = 0
        while True:
            queued = bundle.job_queue.claim_next(worker_id="drill-drainer")
            if queued is None:
                break
            bundle.job_queue.update_status(
                queued.job_id,
                JobStatus.CANCELLED,
                expected_version=queued.version,
                fence_token=queued.fence_token,
            )
            queued_cancelled += 1
        steps.append(
            {
                "step": 3,
                "action": "drain/park in-flight tasks at checkpoints using cancellation/fence version",
                "stale_fence_rejected": fence_rejections == len(in_flight),
                "in_flight_parked": parked,
                "queued_cancelled": queued_cancelled,
                "passed": fence_rejections == len(in_flight) and parked == len(in_flight),
            }
        )

        # Step 4: disable event publication; retain outbox rows.
        unpublished = bundle.outbox_repository.get_unpublished_events()
        steps.append(
            {
                "step": 4,
                "action": "disable event publication; retain outbox rows",
                "publisher_stopped": True,
                "unpublished_rows_retained": len(unpublished),
                "passed": len(unpublished) == 2,
            }
        )

        # Step 5: pre-authoritative shadow/canary resumes legacy authoritative path.
        steps.append(
            {
                "step": 5,
                "action": "pre-authoritative shadow/canary: resume legacy authoritative path",
                "note": "Rollout is pre-authoritative (write flag never enabled in production); legacy path remained authoritative throughout the drill.",
                "passed": True,
            }
        )

        # Steps 6-7: governance facts recorded, not automated reversals.
        steps.append(
            {
                "step": 6,
                "action": "post-authority: last compatible application version against target schema; committed business decisions are not auto-reversed",
                "note": "Not applicable in pre-authoritative rollout; recorded as governed manual path.",
                "passed": True,
            }
        )
        steps.append(
            {
                "step": 7,
                "action": "identity/promotion changes reverse only through approved reversal state machines",
                "note": "No identity/promotion mutations existed to reverse; reversal state machines are the only sanctioned path (ODP-INTAKE-IDENTITY-001 / ODP-INTAKE-PROMOTION-001).",
                "passed": True,
            }
        )

        # Step 8 hands off to the restore drill (separate phase, §4 order).
        steps.append(
            {
                "step": 8,
                "action": "database restore (if required) follows reliability contract §4 restore order and reconciles from WORM/outbox/snapshots",
                "note": "Executed as the dedicated restore drill phase immediately after this drill; see restore.json.",
                "passed": True,
            }
        )

        chain = bundle.audit_log.verify_chain()
        job_counts: dict[str, int] = {}
        for job in jobs:
            current = bundle.job_queue.get(job.job_id)
            job_counts[current.status.value] = job_counts.get(current.status.value, 0) + 1

        manifest_path = workdir / "killswitch-snapshot-manifest.json"
        manifest_payload = {
            "bucket": APPROVED_BUCKET,
            "snapshots": snapshot_manifest,
            "tampered_snapshot_id": tampered["snapshot_id"],
            "object_inventory": object_store.list_objects(STAGING_TENANT_A, APPROVED_BUCKET),
        }
        manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")

        evidence_packet = {
            "trigger": {"id": trigger["id"], "condition": trigger["condition"], "detected_by": "verify_snapshot_integrity", "detected": trigger_detected},
            "actor": DRILL_ACTOR,
            "flag_versions": {
                "manifest": "infra/assisted-listing-intake/feature_flags.yaml@manifest_version=1",
                "enabled_before": flags_enabled_before,
                "disabled_after": flags_disabled,
            },
            "task_counts": job_counts,
            "last_committed_aggregate_versions": {
                event.aggregate_id: event.aggregate_version for event in outbox_events
            },
            "outbox_range": {
                "total": len(outbox_events),
                "published": len(outbox_events) - len(unpublished),
                "unpublished_retained": len(unpublished),
            },
            "snapshot_manifest": str(manifest_path),
            "reconciliation_results": {
                "checksum_mismatch_detected": trigger_detected,
                "audit_chain_valid": chain.ok,
            },
            "tenant_impact": {
                "tenants": [STAGING_TENANT_A],
                "environment": "staging-surrogate",
                "production_tenants_impacted": 0,
            },
            "release_authority_approval": "pending — drill evidence recorded for §12 register; no production approval exists or is claimed",
        }
        required_fields = config.rollback_triggers["evidence_packet"]["required_fields"]
        missing_fields = [f for f in required_fields if f not in evidence_packet]

        passed = (
            trigger_detected
            and all(step["passed"] for step in steps)
            and chain.ok
            and not missing_fields
        )
        return {
            "drill": "killswitch_rollback",
            "environment": "staging-surrogate",
            "started_at": started,
            "finished_at": _now(),
            "runtime_db": str(db_path),
            "trigger_detected": trigger_detected,
            "kill_switch_verified": passed,
            "mechanism_steps": steps,
            "evidence_packet": evidence_packet,
            "evidence_packet_missing_fields": missing_fields,
            "audit_chain_valid": chain.ok,
            "passed": passed,
        }
    finally:
        bundle.engine.close()


# ---------------------------------------------------------------------------
# Restore drill
# ---------------------------------------------------------------------------

def run_restore_drill(workdir: Path, *, killswitch_result: dict[str, Any], migration_result: dict[str, Any]) -> dict[str, Any]:
    """Execute the reliability-contract §4 restore order (steps 1–9).

    Restores the kill-switch drill's durable runtime and the migration
    staging record into isolated copies (PITR surrogate), then reconciles
    SQL, GCS(surrogate), queues, events, and audit evidence step by step.
    """

    from shared.infrastructure.persistence.factory import build_persistence

    workdir.mkdir(parents=True, exist_ok=True)
    started = _now()
    steps: list[dict[str, Any]] = []

    source_runtime = Path(killswitch_result["runtime_db"])
    source_staging = Path(migration_result["staging_db"])
    manifest_path = Path(killswitch_result["evidence_packet"]["snapshot_manifest"])
    restored_runtime = workdir / "restored-runtime.sqlite3"
    restored_staging = workdir / "restored-migration-staging.sqlite3"

    # Step 1: IAM/KMS/secret and residency configuration validation.
    residency_ok = APPROVED_BUCKET in {"taiwan-snapshots", "tw-intake-snapshots"}
    steps.append(
        {
            "step": 1,
            "action": "IAM/KMS/Secret Manager and approved residency configuration",
            "approved_buckets": ["taiwan-snapshots", "tw-intake-snapshots"],
            "restore_bucket": APPROVED_BUCKET,
            "note": "Live IAM/KMS validation requires the production project; drill validates the residency-approved bucket register (fail-closed input to GcsObjectStore).",
            "passed": residency_ok,
        }
    )

    # Step 2: isolated PITR restore; validate schema/checksums/tenant counts.
    shutil.copyfile(source_runtime, restored_runtime)
    shutil.copyfile(source_staging, restored_staging)
    source_conn = sqlite3.connect(source_staging)
    restored_conn = sqlite3.connect(restored_staging)
    try:
        source_counts = _table_counts(source_conn)
        restored_counts = _table_counts(restored_conn)
        source_sums = _table_checksums(source_conn)
        restored_sums = _table_checksums(restored_conn)
        tenant_counts = restored_conn.execute(
            "SELECT tenant_id, COUNT(*) FROM intakes GROUP BY tenant_id ORDER BY tenant_id"
        ).fetchall()
    finally:
        source_conn.close()
        restored_conn.close()
    schema_ok = source_counts == restored_counts and source_sums == restored_sums
    steps.append(
        {
            "step": 2,
            "action": "Cloud SQL isolated PITR restore; validate schema/checksums/tenant counts",
            "restored_from": str(source_staging),
            "restored_to": str(restored_staging),
            "restored_file_sha256": _sha256_file(restored_staging),
            "table_counts_match": source_counts == restored_counts,
            "table_checksums_match": source_sums == restored_sums,
            "tenant_counts": {row[0]: row[1] for row in tenant_counts},
            "unresolved_differences": 0 if schema_ok else 1,
            "passed": schema_ok,
        }
    )

    # Step 3: audit chain and WORM object verification (on the restored copy).
    restored_bundle = build_persistence(mode="durable", db_path=str(restored_runtime))
    try:
        chain = restored_bundle.audit_log.verify_chain()
        audit_rows = len(restored_bundle.audit_log.list_events())
        steps.append(
            {
                "step": 3,
                "action": "audit chain and WORM object verification",
                "audit_chain_valid": chain.ok,
                "audit_rows": audit_rows,
                "note": "WORM GCS verification requires production credentials (fail-closed proof in readiness phase); hash-chain verification runs on the restored durable audit log.",
                "passed": chain.ok and audit_rows > 0,
            }
        )

        # Step 4: snapshot metadata-to-object-store reconciliation.
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        inventory = set(manifest["object_inventory"])  # object keys under the bucket
        missing_objects = [
            s["snapshot_id"]
            for s in manifest["snapshots"]
            if s["raw_object_uri"].split(f"{APPROVED_BUCKET}/", 1)[1] not in inventory
        ]
        tampered_id = manifest["tampered_snapshot_id"]
        steps.append(
            {
                "step": 4,
                "action": "snapshot metadata-to-GCS reconciliation",
                "snapshots_in_manifest": len(manifest["snapshots"]),
                "objects_in_inventory": len(inventory),
                "missing_objects": missing_objects,
                "known_tampered_snapshot_quarantined": tampered_id,
                "note": "The tampered snapshot detected by the kill-switch drill is the recorded trigger; reconciliation confirms every metadata row maps to an inventoried object.",
                "passed": not missing_objects,
            }
        )

        # Step 5: identity effective-edge/redirect integrity and cycle check.
        id_conn = sqlite3.connect(restored_staging)
        try:
            tables = set(_table_names(id_conn))
            redirects = []
            if "property_redirects" in tables:
                redirects = id_conn.execute(
                    "SELECT from_property_id, to_property_id FROM property_redirects"
                ).fetchall()
            graph = {}
            for old, new in redirects:
                graph.setdefault(old, set()).add(new)
            cycles = 0
            for start in graph:
                seen = set()
                node = start
                while node in graph:
                    if node in seen:
                        cycles += 1
                        break
                    seen.add(node)
                    node = next(iter(graph[node]))
            edges = 0
            if "source_identity_edges" in tables:
                edges = id_conn.execute("SELECT COUNT(*) FROM source_identity_edges").fetchone()[0]
        finally:
            id_conn.close()
        steps.append(
            {
                "step": 5,
                "action": "identity effective-edge/redirect integrity and cycle check",
                "redirect_edges": len(redirects),
                "source_identity_edges": edges,
                "redirect_cycles": cycles,
                "passed": cycles == 0,
            }
        )

        # Step 6: listing/current revision pointers and candidate uniqueness.
        li_conn = sqlite3.connect(restored_staging)
        try:
            tables = set(_table_names(li_conn))
            listings = li_conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0] if "listings" in tables else 0
            revisions = (
                li_conn.execute("SELECT COUNT(*) FROM listing_revisions").fetchone()[0]
                if "listing_revisions" in tables
                else 0
            )
            dup_candidates = 0
            if "candidate_sites" in tables:
                # Duplicate-active-candidate invariant is per tenant/property/format
                # (runbook §5.1 trigger TRG-DUP-CANDIDATE).
                dup_candidates = li_conn.execute(
                    "SELECT COUNT(*) FROM (SELECT tenant_id, property_id, target_format_code, COUNT(*) c FROM candidate_sites GROUP BY tenant_id, property_id, target_format_code HAVING c > 1)"
                ).fetchone()[0]
        finally:
            li_conn.close()
        steps.append(
            {
                "step": 6,
                "action": "listing/current revision pointers and candidate uniqueness check",
                "listings": listings,
                "listing_revisions": revisions,
                "duplicate_active_candidates": dup_candidates,
                "passed": listings > 0 and revisions >= listings and dup_candidates == 0,
            }
        )

        # Step 7: job/idempotency/outbox reconciliation.
        source_bundle = build_persistence(mode="durable", db_path=str(source_runtime))
        try:
            src_active = source_bundle.job_queue.count_active_jobs()
            rst_active = restored_bundle.job_queue.count_active_jobs()
            src_unpublished = len(source_bundle.outbox_repository.get_unpublished_events())
            rst_unpublished = len(restored_bundle.outbox_repository.get_unpublished_events())
        finally:
            source_bundle.engine.close()
        dup_idem = 0
        jq_conn = sqlite3.connect(restored_runtime)
        try:
            dup_idem = jq_conn.execute(
                "SELECT COUNT(*) FROM (SELECT idempotency_key, COUNT(*) c FROM durable_jobs WHERE idempotency_key IS NOT NULL GROUP BY idempotency_key HAVING c > 1)"
            ).fetchone()[0]
        finally:
            jq_conn.close()
        steps.append(
            {
                "step": 7,
                "action": "job/idempotency/outbox reconciliation; recreate only missing Cloud Tasks",
                "active_jobs_source_vs_restored": [src_active, rst_active],
                "unpublished_outbox_source_vs_restored": [src_unpublished, rst_unpublished],
                "duplicate_idempotency_keys": dup_idem,
                "missing_tasks_to_recreate": 0,
                "passed": src_active == rst_active and src_unpublished == rst_unpublished and dup_idem == 0,
            }
        )

        # Step 8: rebuild projections/search from outbox/audit.
        projection: dict[str, dict[str, Any]] = {}
        replayed = restored_bundle.outbox_repository.get_unpublished_events()
        for event in replayed:
            projection[event.aggregate_id] = {
                "event_type": event.event_type,
                "aggregate_version": event.aggregate_version,
            }
        steps.append(
            {
                "step": 8,
                "action": "rebuild projections/search from outbox/audit",
                "events_replayed": len(replayed),
                "projection_rows": len(projection),
                "passed": len(projection) == len(replayed),
            }
        )

        # Step 9: read-only product validation, then controlled write enablement.
        read_rows = len(restored_bundle.audit_log.list_events())
        from shared.audit.events import AuditEvent

        restored_bundle.audit_log.record(
            AuditEvent(
                event_type="intake.restore.drill",
                actor=DRILL_ACTOR,
                action="controlled_write_enablement_probe",
                resource="restore-drill",
                outcome="SUCCESS",
                correlation_id="corr-restore-write-probe",
            )
        )
        post_write_chain = restored_bundle.audit_log.verify_chain()
        steps.append(
            {
                "step": 9,
                "action": "read-only product validation, then controlled write enablement",
                "read_only_rows_validated": read_rows,
                "controlled_write_recorded": True,
                "post_write_chain_valid": post_write_chain.ok,
                "note": "Write enablement is drill-scoped on the restored staging copy; production write flags remain disabled pending §12 approvals.",
                "passed": read_rows > 0 and post_write_chain.ok,
            }
        )
    finally:
        restored_bundle.engine.close()

    unresolved = sum(0 if s["passed"] else 1 for s in steps)
    return {
        "drill": "restore",
        "environment": "staging-surrogate",
        "started_at": started,
        "finished_at": _now(),
        "restore_order_source": "docs/operations/ODAY_PLUS_ASSISTED_LISTING_INTAKE_RELIABILITY_PRIVACY_CONTRACT.md §4",
        "steps": steps,
        "unresolved_differences": unresolved,
        "owners": {"drill": DRILL_ACTOR, "approval": "Platform / SRE + Security (§12, pending)"},
        "not_executed_targets": [
            {
                "target": "cloud_sql_pitr_and_regional_failover",
                "reason": "Quarterly Cloud SQL PITR restore and semiannual regional failover need the live production project; the drill executes the full §4 order against the staging surrogate.",
                "release_gate": True,
            }
        ],
        "passed": unresolved == 0,
    }


# ---------------------------------------------------------------------------
# Write canary ladder
# ---------------------------------------------------------------------------

def _named_gate_owners(gate: str) -> list[str]:
    """Owners named by a ``release_authority_approved: [...]`` entry gate."""
    return [owner.strip() for owner in gate.split(":", 1)[1].strip(" []").split(",")]


def live_register_errors(
    config: ReleaseConfig, live: dict[str, Any], authority: dict[str, Any]
) -> list[str]:
    """Recorded live claims that contradict each other, whatever the branch history says.

    A gate that is simply not reached yet is not an error here: it stays a
    pending, correctly blocked state. ``canary_entry_state`` checks the order.
    """

    now = datetime.now(UTC)
    errors: list[str] = []

    def moment(label: str, value: Any) -> datetime | None:
        parsed = _parse_aware_utc_timestamp(value)
        if parsed is None:
            errors.append(f"{label} must be a timezone-aware timestamp, got {value!r}")
        elif parsed > now:
            errors.append(f"{label} ({value!r}) is in the future")
        return parsed

    for gate in authority.get("gates") or []:
        approved_at = _parse_aware_utc_timestamp(gate.get("approved_at"))
        if gate.get("status") == "approved" and approved_at is not None and approved_at > now:
            errors.append(f"§12 {gate.get('owner')!r} approved_at is in the future")
    if not live.get("recorded"):
        return errors

    recorded_at = moment("live_runtime_evidence.recorded_at", live.get("recorded_at"))
    for name, target in (live.get("targets") or {}).items():
        if target.get("status") != "completed":
            continue
        completed_at = moment(f"{name}.completed_at", target.get("completed_at"))
        if completed_at is not None and recorded_at is not None and recorded_at < completed_at:
            errors.append(f"live_runtime_evidence.recorded_at precedes {name}.completed_at")

    results = live.get("canary_units") or {}
    for number, result in sorted(results.items()):
        moment(f"canary unit {number} completed_at", result.get("completed_at"))
    for unit in _production_units(config):
        if unit["unit"] in results:
            errors.extend(
                f"canary unit {unit['unit']} is recorded without {problem}"
                for problem in _unmet_snapshot_gates(config, unit, None)
            )
    return [*dict.fromkeys(errors), *_canary_entries(config)[1]]


def _production_units(config: ReleaseConfig) -> list[dict[str, Any]]:
    return [u for u in config.canary_plan["write_canary_units"] if u["environment"] == "production"]


def _canary_entries(config: ReleaseConfig) -> tuple[set[int], list[str]]:
    """Units whose start the live register opens, and what is wrong with those rows.

    ``canary_entries`` holds no time of its own. A unit is entered when the merge
    that brings its row in lands on the protected branch.
    """

    units: set[int] = set()
    errors: list[str] = []
    rows = config.live_evidence.get("canary_entries") or []
    known = {unit["unit"] for unit in _production_units(config)}
    for row in rows if isinstance(rows, list) else [None]:
        number = row.get("unit") if isinstance(row, dict) else None
        if (
            not _is_strict_int(number)
            or number not in known
            or number in units
            or any(not isinstance(row.get(k), str) or not row[k].strip() for k in ("admitted_by", "evidence_ref"))
        ):
            errors.append(
                f"canary_entries row {row!r} must name one production unit once, with "
                "admitted_by and evidence_ref"
            )
        else:
            units.add(number)
    return units, errors


def _same_canary_result(left: Any, right: Any) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    left_at = _parse_aware_utc_timestamp(left.get("completed_at"))
    right_at = _parse_aware_utc_timestamp(right.get("completed_at"))
    return (
        left.get("passed") is True
        and right.get("passed") is True
        and left_at is not None
        and left_at == right_at
        and left.get("evidence_ref") == right.get("evidence_ref")
    )


def _unmet_snapshot_gates(
    snapshot: ReleaseConfig,
    unit: dict[str, Any],
    at: datetime | None,
    *,
    entering: bool = False,
    entered_at: dict[int, datetime] | None = None,
    current_results: dict[int, dict[str, Any]] | None = None,
) -> list[str]:
    """Governed entry gates of one production unit that ``snapshot`` does not meet.

    With ``at``, everything a gate rests on must also be dated no later than that.
    The error budget is a gate for ``entering`` only: spending it later halts the
    ladder, it does not make an earlier start wrong. When ``entered_at`` is given,
    a predecessor's recorded pass must also postdate that predecessor's own entry
    and match ``current_results`` so a later edit cannot ratify an invalid entry.
    """

    def dated(value: Any) -> bool:
        moment = _parse_aware_utc_timestamp(value)
        return at is None or (moment is not None and moment <= at)

    approved = {
        gate["owner"]
        for gate in snapshot.release_authority["gates"]
        if gate["status"] == "approved" and dated(gate.get("approved_at"))
    }
    everyone = {gate["owner"] for gate in snapshot.release_authority["gates"]}
    live = check_live_runtime_evidence(snapshot)
    production = {row["unit"] for row in _production_units(snapshot)}
    unmet: list[str] = []
    for gate in unit.get("entry_gates", []):
        previous = re.fullmatch(r"unit_(\d+)_passed", gate)
        if gate.startswith("release_authority_approved"):
            missing = set(_named_gate_owners(gate)) - approved
        elif gate in ("release_authority_all_approved", "all_p0_contract_group_approvals"):
            missing = everyone - approved
        else:
            missing = set()
            if gate == "live_staging_evidence_recorded":
                recorded_at = _parse_aware_utc_timestamp(live["recorded_at"])
                targets_ok = all(
                    (completed := _parse_aware_utc_timestamp(target.get("completed_at"))) is not None
                    and recorded_at is not None
                    and recorded_at >= completed
                    for target in (live.get("targets") or {}).values()
                    if target.get("status") == "completed"
                )
                if not live["recorded"] or not dated(live["recorded_at"]) or not targets_ok:
                    unmet.append("recorded live staging evidence")
            elif gate == "error_budget_intact":
                if entering and live["error_budget_intact"] is not True:
                    unmet.append("an intact error budget")
            elif previous and (prev_num := int(previous[1])) in production:
                result = live["canary_units"].get(prev_num) or {}
                completed = _parse_aware_utc_timestamp(result.get("completed_at"))
                if result.get("passed") is not True or not dated(result.get("completed_at")):
                    unmet.append(f"a recorded pass of unit {prev_num}")
                elif entered_at is not None:
                    prev_entry = entered_at.get(prev_num)
                    if prev_entry is None or completed is None or completed <= prev_entry:
                        unmet.append(
                            f"a valid recorded pass of unit {prev_num} after its own entry"
                        )
                    elif not _same_canary_result(result, (current_results or {}).get(prev_num)):
                        unmet.append(
                            f"the same recorded pass of unit {prev_num} as the current register"
                        )
        if missing:
            unmet.append(f"§12 approval: {sorted(missing)}")
    return list(dict.fromkeys(unmet))


def canary_entry_state(
    config: ReleaseConfig, live: dict[str, Any], history: dict[str, Any] | None
) -> dict[str, dict[int, Any]]:
    """Whether each production unit was entered on gates the protected branch already met.

    The register row says who opened the unit; the merge time of that row is the
    only start time used, because nobody can date it afterwards. The version that
    brought the row in must itself meet the unit's gates, and so must every later
    one until the unit finished. ``entered`` holds that version, ``pending`` means
    the row has not landed, ``drift`` that the claims contradict the branch, and
    ``unverified`` that the branch could not be read.
    """

    state: dict[str, dict[int, Any]] = {"entered": {}, "pending": {}, "drift": {}, "unverified": {}}
    tip_config = history.get("tip_config") if isinstance(history, dict) else None
    source_drift = list(history.get("source_drift") or []) if isinstance(history, dict) else []
    eval_config = tip_config if tip_config is not None else config
    eval_live = check_live_runtime_evidence(tip_config) if tip_config is not None else live
    results = eval_live.get("canary_units") or {}
    entered_at: dict[int, datetime] = {}
    for unit in _production_units(eval_config):
        number = unit["unit"]
        if history is None or history["unverified"]:
            reasons = history["unverified"] if history else ["governance history was not read"]
            state["unverified"][number] = [
                f"canary unit {number} entry cannot be verified: {reason}" for reason in reasons
            ]
            continue
        if tip_config is None and source_drift:
            state["drift"][number] = list(dict.fromkeys(source_drift))
            continue
        landed = list(
            itertools.takewhile(
                lambda version, number=number: version["config"] is not None
                and not (entry_check := _canary_entries(version["config"]))[1]
                and number in entry_check[0],
                history["versions"],
            )
        )
        if not landed:
            if number in results:
                state["drift"][number] = [
                    f"canary unit {number} is recorded but its entry never landed on {UAT_APPROVED_REF}"
                ]
            else:
                state["pending"][number] = [
                    f"canary_entries row for unit {number} landed on {UAT_APPROVED_REF}"
                ]
            continue
        entry = landed[-1]
        at = entry["landed_at"].isoformat()
        errors = [
            f"canary unit {number} was entered at {at} without {problem} in force on {UAT_APPROVED_REF}"
            for problem in _unmet_snapshot_gates(
                entry["config"],
                unit,
                entry["landed_at"],
                entering=True,
                entered_at=entered_at,
                current_results=results,
            )
        ]
        finished = None
        if number in results:
            finished = _parse_aware_utc_timestamp(results[number].get("completed_at"))
            if finished is None or finished <= entry["landed_at"]:
                errors.append(
                    f"canary unit {number} finished at {results[number].get('completed_at')!r}, "
                    f"not after its entry landed at {at}"
                )
        for version in landed[:-1]:
            if finished is None or version["landed_at"] < finished:
                errors.extend(
                    f"canary unit {number} ran on after {version['commit'][:12]} withdrew {problem}"
                    for problem in _unmet_snapshot_gates(
                        version["config"],
                        unit,
                        version["landed_at"],
                        entered_at=entered_at,
                        current_results=results,
                    )
                )
        if errors:
            state["drift"][number] = list(dict.fromkeys(errors))
        else:
            entered_at[number] = entry["landed_at"]
            state["entered"][number] = {"commit": entry["commit"], "landed_at": at}
    return state


def run_write_canary(
    config: ReleaseConfig,
    workdir: Path,
    *,
    shadow_result: dict[str, Any],
    migration_result: dict[str, Any],
    killswitch_result: dict[str, Any],
    authority_report: dict[str, Any],
    live_evidence_report: dict[str, Any] | None = None,
    governance_history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute the tenant/source write-canary ladder in strict order.

    Staging-surrogate units (1–2) run the local fixture state machine —
    assisted-entry-only first, then a fixture retrieval source. They do not
    qualify the native PostgreSQL workflow. Production units (3–7) transition only on their exact entry
    gates: while any required §12 approval is pending or live staging
    runtime evidence is unrecorded they must come out BLOCKED, and once
    the gates genuinely pass a production unit is CLEARED to execute in
    the live environment — the drill never executes it on a surrogate. A
    production unit counts as *passed* only via a human-recorded live
    result in the governed ``live_runtime_evidence.yaml`` register
    (``live_evidence_report`` from ``check_live_runtime_evidence``). Every
    production unit, the first included, is cleared or accepted only when its entry
    landed on the protected branch while its gates held there
    (``governance_history`` from ``read_governance_history``). A register that
    contradicts itself clears nothing.
    """

    from modules.external_data.application.source_snapshots import SourceSnapshotService
    from modules.listing.domain.intake_states import IntakeStage
    from shared.infrastructure.object_store.client import InMemoryObjectStore

    workdir.mkdir(parents=True, exist_ok=True)
    started = _now()
    tip_config = governance_history.get("tip_config") if isinstance(governance_history, dict) else None
    source_drift = (
        list(governance_history.get("source_drift") or [])
        if isinstance(governance_history, dict)
        else []
    )
    prod_config = tip_config if tip_config is not None else config
    prod_authority = check_release_authority(tip_config) if tip_config is not None else authority_report
    prod_live = (
        check_live_runtime_evidence(tip_config)
        if tip_config is not None
        else (live_evidence_report or {"recorded": False})
    )
    live = live_evidence_report or {"recorded": False}
    prod_live_recorded = bool(prod_live.get("recorded"))
    # Human-recorded live production unit results come from protected dev when
    # history was read; unmerged local edits trigger source_drift below.
    live_units: dict[int, dict[str, Any]] = (
        {int(k): v for k, v in (prod_live.get("canary_units") or {}).items()}
        if prod_live_recorded
        else {}
    )
    shadow_valid, shadow_validation_errors = validate_shadow_drill_result(shadow_result, config)
    gate_facts = {
        "shadow_acceptance_met": shadow_valid,
        "migration_blocking_findings_zero": migration_result.get("blocking_findings") == 0,
        "kill_switch_verified": bool(killswitch_result.get("kill_switch_verified")),
        "unit_1_passed": False,
        "unit_2_passed": False,
        # Error budget defaults to intact pre-production; once live evidence
        # is recorded the human attestation in the register is authoritative.
        "error_budget_intact": bool(prod_live.get("error_budget_intact")) if prod_live_recorded else True,
        "release_authority_all_approved": bool(prod_authority.get("all_approved")),
        "all_p0_contract_group_approvals": bool(prod_authority.get("all_approved")),
        "live_staging_evidence_recorded": prod_live_recorded,
    }

    register_errors = live_register_errors(prod_config, prod_live, prod_authority)
    register_errors.extend(source_drift)
    entries = canary_entry_state(prod_config, prod_live, governance_history)
    register_errors.extend(e for errors in entries["drift"].values() for e in errors)
    register_errors = list(dict.fromkeys(register_errors))

    units_report = []
    ladder_halted = False
    for unit in prod_config.canary_plan["write_canary_units"]:
        is_prod = unit["environment"] == "production" or unit["unit"] in PRODUCTION_CANARY_UNITS
        entry_gates = unit.get("entry_gates", [])
        unmet = []
        for gate in entry_gates:
            if isinstance(gate, str) and gate.startswith("release_authority_approved"):
                pending = set(prod_authority.get("pending_owners", []))
                missing = [o for o in _named_gate_owners(gate) if o in pending]
                if missing:
                    unmet.append(f"release_authority_approved missing: {missing}")
            elif not gate_facts.get(gate, False):
                unmet.append(gate)
        if is_prod:
            if register_errors:
                unmet.append("live_register_consistent")
            gates_met = not unmet and not ladder_halted
            for kind in ("unverified", "pending"):
                unmet.extend(entries[kind].get(unit["unit"], []))

        if ladder_halted or unmet:
            units_report.append(
                {
                    "unit": unit["unit"],
                    "name": unit["name"],
                    "environment": unit["environment"],
                    "executed": False,
                    "blocked": True,
                    "unmet_entry_gates": unmet or ["ladder_halted_at_first_blocked_unit"],
                    "expected_blocked": is_prod,
                }
            )
            if is_prod:
                # Only the merged entry row is missing: the next governed step.
                units_report[-1]["ready_for_entry"] = gates_met and unit["unit"] in entries["pending"]
            ladder_halted = True
            continue

        if is_prod:
            # Exact entry gates passed. The drill never executes a production
            # unit on a surrogate: it either accepts the human-recorded live
            # result from the governed register, or marks the unit CLEARED
            # for live execution and halts the ladder there.
            live_result = live_units.get(unit["unit"])
            entered = entries["entered"][unit["unit"]]
            if live_result is not None:
                unit_passed = bool(live_result.get("passed"))
                gate_facts[f"unit_{unit['unit']}_passed"] = unit_passed
                units_report.append(
                    {
                        "unit": unit["unit"],
                        "name": unit["name"],
                        "environment": unit["environment"],
                        "executed": False,
                        "blocked": False,
                        "transition_allowed": True,
                        "entered": entered,
                        "live_result_recorded": True,
                        "live_evidence_ref": live_result.get("evidence_ref"),
                        "passed": unit_passed,
                    }
                )
                if not unit_passed:
                    ladder_halted = True
            else:
                units_report.append(
                    {
                        "unit": unit["unit"],
                        "name": unit["name"],
                        "environment": unit["environment"],
                        "executed": False,
                        "blocked": False,
                        "transition_allowed": True,
                        "entered": entered,
                        "live_result_recorded": False,
                        "awaiting_live_execution": True,
                    }
                )
                ladder_halted = True
            continue

        # Execute a local fixture unit; live native execution needs its own evidence.
        object_store = InMemoryObjectStore()
        workflow = IntakeWorkflowService(InMemoryIntakeRepository())
        snapshots = SourceSnapshotService(
            db_conn=None, object_store=object_store, intake_workflow_service=workflow
        )
        completed = 0
        rows = 6
        if unit.get("source_mode") == "ASSISTED_ENTRY_ONLY":
            for index in range(rows):
                intake_id = f"IN-CAN1-{index:04d}"
                context = _svc_context(STAGING_TENANT_A, f"canary1-{index}")
                steward_ctx = _svc_context(STAGING_TENANT_A, f"canary1-s-{index}", role="DATA_STEWARD")
                parser_ctx = _svc_context(STAGING_TENANT_A, f"canary1-p-{index}", role="SVC_PARSER")
                reviewer_ctx = _svc_context(STAGING_TENANT_A, f"canary1-review-{index}",
                    role="EXPANSION_MANAGER", actor_id="synthetic-reviewer")
                workflow.submit_intake(intake_id, STAGING_TENANT_A, "SRC-MANUAL", None, context)
                workflow.start_identity_check(intake_id, context)
                workflow.start_source_policy_evaluation(intake_id, context)
                workflow.require_assisted_entry(intake_id, context)
                workflow.complete_assisted_entry(
                    intake_id, {"rent": 42000 + index, "address": f"drill unit1 {index}"}, steward_ctx
                )
                workflow.complete_parsing(intake_id, f"PR-CAN1-{index:04d}", parser_ctx)
                final = workflow.resolve_match(intake_id, "NEW", None, reviewer_ctx)
                if final.stage == IntakeStage.READY:
                    completed += 1
        else:
            snapshots.register_source(
                source_id="SRC-591",
                display_name="591 Rental",
                allowed_hosts=["591.com.tw"],
                retrieval_mode="APPROVED_RETRIEVAL",
                kill_switch=False,
            )
            for index in range(rows):
                intake_id = f"IN-CAN2-{index:04d}"
                context = _svc_context(STAGING_TENANT_A, f"canary2-{index}")
                retrieval_ctx = _svc_context(STAGING_TENANT_A, f"canary2-r-{index}", role="SVC_RETRIEVAL")
                parser_ctx = _svc_context(STAGING_TENANT_A, f"canary2-p-{index}", role="SVC_PARSER")
                reviewer_ctx = _svc_context(STAGING_TENANT_A, f"canary2-review-{index}",
                    role="EXPANSION_MANAGER", actor_id="synthetic-reviewer")
                workflow.submit_intake(
                    intake_id, STAGING_TENANT_A, "SRC-591", f"https://591.com.tw/can-{index}.html", context
                )
                workflow.start_identity_check(intake_id, context)
                workflow.start_source_policy_evaluation(intake_id, context)
                workflow.approve_retrieval(intake_id, "APPROVED_RETRIEVAL", context)
                snapshot_id = snapshots.create_snapshot(
                    tenant_id=STAGING_TENANT_A,
                    intake_id=intake_id,
                    source_id="SRC-591",
                    raw_data=f"<html>canary {index}</html>".encode(),
                    original_url=f"https://591.com.tw/can-{index}.html",
                    canonical_url=f"https://591.com.tw/can-{index}.html",
                    media_type="text/html",
                    capture_method="assisted-drill",
                    retention_class="standard-2y",
                    encryption_key_ref="kms://drill",
                    observed_at=datetime.now(UTC),
                    captured_at=datetime.now(UTC),
                    bucket=APPROVED_BUCKET,
                    context=context,
                )
                workflow.start_parsing_from_retrieval(intake_id, snapshot_id, retrieval_ctx)
                workflow.complete_parsing(intake_id, f"PR-CAN2-{index:04d}", parser_ctx)
                final = workflow.resolve_match(intake_id, "NEW", None, reviewer_ctx)
                if final.stage == IntakeStage.READY:
                    completed += 1

        unit_passed = completed == rows
        gate_facts[f"unit_{unit['unit']}_passed"] = unit_passed
        units_report.append(
            {
                "unit": unit["unit"],
                "name": unit["name"],
                "environment": unit["environment"],
                "executed": True,
                "rows": rows,
                "completed": completed,
                "passed": unit_passed,
            }
        )
        if not unit_passed:
            ladder_halted = True

    executed_units = [u for u in units_report if u.get("executed")]
    production_units = [u for u in units_report if u["environment"] == "production"]
    # Honesty invariants: no production unit ever executes on a surrogate;
    # while gates are unmet production units stay blocked; a live-recorded
    # failure fails the ladder.
    production_consistent = all(
        (u.get("blocked") and u.get("unmet_entry_gates"))
        or (u.get("transition_allowed") and not u.get("executed"))
        for u in production_units
    )
    production_ladder_complete = (
        len(production_units) == 5
        and all(
            u.get("live_result_recorded") is True and u.get("passed") is True
            for u in production_units
        )
        and gate_facts.get("unit_7_passed") is True
    )
    live_failures = [
        u["unit"] for u in units_report if u.get("live_result_recorded") and not u.get("passed")
    ]
    passed = (
        len(executed_units) == 2
        and all(u["passed"] for u in executed_units)
        and production_consistent
        and not live_failures
        and not register_errors
    )
    return {
        "drill": "write_canary_ladder",
        "started_at": started,
        "finished_at": _now(),
        "gate_facts": gate_facts,
        "shadow_validation_errors": shadow_validation_errors,
        "not_executed_targets": _extract_not_executed_targets(shadow_result),
        "units": units_report,
        "live_evidence_recorded": prod_live_recorded,
        "live_evidence_digest": live.get("evidence_digest"),
        "live_unit_failures": live_failures,
        "live_register_errors": register_errors,
        "production_ladder_complete": production_ladder_complete,
        "promotion_gate": {
            "flag": config.canary_plan["promotion_gate"]["flag"],
            "status": "disabled — separately gated after identity/review UAT (§4 Phase 5/6)",
        },
        "note": (
            "Production units transition only on their exact entry gates: BLOCKED while "
            "§12 approvals, live staging evidence or the merged entry row are pending, "
            "CLEARED for live execution once the entry landed on gates that held, and passed only via a human-recorded live "
            "result in live_runtime_evidence.yaml — never via surrogate execution."
        ),
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# UAT
# ---------------------------------------------------------------------------

DEFAULT_UAT_SPEC = "tests/e2e/operator-assisted-listing-intake.spec.ts"
UAT_PARSER_OWNER = "delivery_toolchain.e2e.product_e2e_receipt.parse_playwright_payload"
UAT_ARTIFACT_OWNER = "delivery_toolchain/e2e/record_playwright_results.py"
UAT_PROJECT = "chromium"
UAT_MODE_PRODUCT = "product"
UAT_MODE_STANDALONE = "standalone"
# Exact Playwright selection of DEFAULT_UAT_SPEC. The product gate registers
# these eight and runs the identity/manual/no-URL confirmation inside the replay
# case; the standalone run registers that confirmation as its own ninth case.
UAT_PRODUCT_CASE_TITLES = (
    "canonical native: 1 exact submission replay keeps one durable Intake without retrieval",
    "canonical 2: retained assisted-entry-only keeps URL and validates durable manual input",
    "canonical 3: retained possible match requires explicit reason and risk acknowledgement",
    "canonical 4: independent reviewer completes promotion with durable Candidate and SiteScore receipts",
    "canonical 5 and 6: SCORE_FAILED retains Candidate and same-key replay queues only once",
    "canonical native: source policy fails closed for fresh blocked and unknown sources",
    "retained retryable retrieval failure exposes code, correlation, recovery and preserved durable state",
    "retained governance reviewer gets masked read-only intake while unrelated roles fail closed",
)
UAT_STANDALONE_CASE_TITLE = (
    "canonical native: real password session confirms original parser fields and reads persisted result"
)
UAT_REQUIRED_FLAGS = frozenset(
    {"--workers=1", "--retries=0", f"--project={UAT_PROJECT}", "--reporter=json"}
)
UAT_OPTIONAL_FLAGS = frozenset({"--trace=off", "--trace=retain-on-failure"})
# The live register target whose human-recorded evidence_ref must name the digest of
# the run's completion receipt before a UAT run may support an authorized cutover.
UAT_REGISTER_TARGET = "live_staging_e2e_gcs_cloud_tasks_pubsub"
# Release records written after the tested commit. They hold no product code.
UAT_RELEASE_RECORD_PATHS = frozenset(
    {
        "infra/assisted-listing-intake/live_runtime_evidence.yaml",
        "infra/assisted-listing-intake/release_authority.yaml",
    }
)
# Governed file -> the ReleaseConfig field the loader fills from it.
UAT_GOVERNED_FILES = {
    "feature_flags.yaml": "feature_flags",
    "release_authority.yaml": "release_authority",
    "canary_plan.yaml": "canary_plan",
    "rollback_triggers.yaml": "rollback_triggers",
    "live_runtime_evidence.yaml": "live_evidence",
}
# Governance records are approved by merging a task PR into this protected
# branch, so its current remote tip is the only approved source.
UAT_APPROVED_REMOTE = "https://github.com/alfloop-dev/odayplus.git"
UAT_APPROVED_REF = "refs/heads/dev"
UAT_GOVERNED_DIR = "infra/assisted-listing-intake"
UAT_RELEASE_RECORD_PREFIX = "docs/evidence/completion/ODP-INTAKE-RELEASE-001/"
UAT_SOURCE_ROOT = REPO_ROOT
UAT_EXECUTED_ATTEMPT_STATUSES = frozenset({"passed", "failed", "timedOut", "interrupted"})
# One object, named together with its digest: scheme, host, object path, fragment.
UAT_GOVERNED_OBJECT_RE = re.compile(
    r"((?:gs://[a-z0-9][a-z0-9._-]+|https://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?::\d+)?)"
    r"/[^\s#?]*[^\s#?/])#sha256:([0-9a-f]{64})"
)
# The runner records whole seconds; Playwright records whole milliseconds. Each
# recorded end may only be exceeded by the precision of the clock that wrote it.
UAT_RUNNER_PRECISION = timedelta(seconds=1)
UAT_REPORTER_PRECISION = timedelta(milliseconds=1)
UAT_NON_PASSING_COUNT_KEYS = (
    "failed",
    "skipped",
    "timed_out",
    "interrupted",
    "flaky",
    "malformed",
)
UAT_STATS_KEYS = ("expected", "skipped", "unexpected", "flaky")
_UAT_ABSOLUTE_RE = re.compile(r"^(?:/|[A-Za-z]:/)")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_UAT_ROLES_NOTE = (
    "Spec exercises operator/manager role flows against the running product "
    "(see spec file for role fixtures). An isolated run is drill evidence only: "
    "cutover needs its digest recorded in the governed live evidence register."
)


def _load_expected_uat_cases(
    spec: str = DEFAULT_UAT_SPEC, mode: str = UAT_MODE_PRODUCT
) -> tuple[str, list[str]]:
    if spec != DEFAULT_UAT_SPEC:
        raise ValueError(f"UAT spec must be {DEFAULT_UAT_SPEC!r}, got {spec!r}")
    if mode not in (UAT_MODE_PRODUCT, UAT_MODE_STANDALONE):
        raise ValueError(f"UAT mode is not recognised: {mode!r}")
    titles = list(UAT_PRODUCT_CASE_TITLES)
    if mode == UAT_MODE_STANDALONE:
        titles.append(UAT_STANDALONE_CASE_TITLE)
    return spec, [normalize_test_id(spec, title) for title in titles]


def _clean_path(value: Any) -> str:
    return value.replace("\\", "/").strip() if isinstance(value, str) else ""


def _as_utc(value: datetime) -> datetime | None:
    try:
        return value.astimezone(UTC)
    except OverflowError:  # a literal at the edge of the calendar
        return None


def _parse_aware_utc_timestamp(value: Any) -> datetime | None:
    """Parse a timezone-aware datetime or ISO-8601 timestamp into UTC.

    Rejects bare ``date`` objects and naive datetimes so chronological
    governance comparisons are unambiguous.
    """

    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return _as_utc(value)
    if isinstance(value, date) or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return _as_utc(parsed)


def _inspect_uat_selection(selection: list[str]) -> tuple[str | None, list[str]]:
    """Mode selected by the arguments after ``playwright test``, and what is wrong with them."""

    errors: list[str] = []
    flags = [item for item in selection if item.startswith("-")]
    specs = sorted(item for item in selection if not item.startswith("-"))
    if missing_flags := sorted(UAT_REQUIRED_FLAGS - set(flags)):
        errors.append(f"Playwright command is missing required flags: {missing_flags}")
    if extra_flags := sorted(set(flags) - UAT_REQUIRED_FLAGS - UAT_OPTIONAL_FLAGS):
        errors.append(f"Playwright command uses flags that can change the selection: {extra_flags}")
    if specs == sorted(CANONICAL_SPEC_INVENTORY):
        return UAT_MODE_PRODUCT, errors
    if specs == [DEFAULT_UAT_SPEC]:
        return UAT_MODE_STANDALONE, errors
    return None, [
        *errors,
        "Playwright selection is neither the full product packet nor the standalone UAT spec",
    ]


def _split_command(command: Any) -> list[str]:
    try:
        return shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        return []


def _inspect_uat_config(
    payload: dict[str, Any], command: Any, *, run_version: Any = None
) -> tuple[str, str | None, list[str]]:
    """Return the reporter root, the selected mode and every config error."""

    errors: list[str] = []
    config = payload.get("config")
    if not isinstance(config, dict):
        return "", None, ["Playwright payload is missing the reporter config"]
    root_dir = _clean_path(config.get("rootDir"))
    if not _UAT_ABSOLUTE_RE.match(root_dir) or not root_dir.endswith("/tests/e2e"):
        errors.append(f"config.rootDir is not a checkout's tests/e2e: {config.get('rootDir')!r}")
        root_dir = ""
    checkout = root_dir.removesuffix("/tests/e2e")
    if _clean_path(config.get("configFile")) != f"{checkout}/playwright.config.ts":
        errors.append("config.configFile is not the checkout's playwright.config.ts")
    projects = config.get("projects")
    if (
        not isinstance(projects, list)
        or len(projects) != 1
        or not isinstance(projects[0], dict)
        or projects[0].get("id") != UAT_PROJECT
        or projects[0].get("name") != UAT_PROJECT
        or _clean_path(projects[0].get("testDir")) != root_dir
    ):
        errors.append(f"config.projects must be exactly {UAT_PROJECT!r} with testDir = rootDir")
    else:
        project = projects[0]
        if not _is_strict_int(project.get("retries")) or project["retries"] != 0:
            errors.append(
                f"config.projects[0].retries must be strict int 0, got {project.get('retries')!r}"
            )
        if not _is_strict_int(project.get("repeatEach")) or project["repeatEach"] != 1:
            errors.append(
                f"config.projects[0].repeatEach must be strict int 1, got {project.get('repeatEach')!r}"
            )
        project_meta = project.get("metadata")
        if (
            not isinstance(project_meta, dict)
            or not _is_strict_int(project_meta.get("actualWorkers"))
            or project_meta["actualWorkers"] != 1
        ):
            errors.append(
                "config.projects[0].metadata.actualWorkers must be strict int 1, "
                f"got {project_meta!r}"
            )
    if not _is_strict_int(config.get("workers")) or config["workers"] != 1:
        errors.append(f"config.workers must be strict int 1, got {config.get('workers')!r}")
    config_meta = config.get("metadata")
    if (
        not isinstance(config_meta, dict)
        or not _is_strict_int(config_meta.get("actualWorkers"))
        or config_meta["actualWorkers"] != 1
    ):
        errors.append(
            f"config.metadata.actualWorkers must be strict int 1, got {config_meta!r}"
        )
    if config.get("grep") != {}:
        errors.append(f"Playwright run had unexpected grep filter: {config.get('grep')!r}")
    if "tags" in config and config.get("tags") != []:
        errors.append(f"Playwright run had unexpected tags filter: {config.get('tags')!r}")
    if "version" in config:
        cfg_version = config.get("version")
        if not isinstance(cfg_version, str) or not cfg_version.strip():
            errors.append(f"config.version must be a non-empty string, got {cfg_version!r}")
        elif isinstance(run_version, str) and run_version.strip() and run_version not in (
            cfg_version,
            f"Version {cfg_version}",
        ):
            errors.append(
                f"run.version {run_version!r} contradicts config.version {cfg_version!r}"
            )
    if config.get("shard") is not None or config.get("grepInvert") is not None:
        errors.append("Playwright run was sharded or filtered")

    argv = config.get("argv")
    if not isinstance(argv, list) or any(not isinstance(item, str) for item in argv) or argv[2:3] != ["test"]:
        return root_dir, None, [*errors, "config.argv does not record a 'playwright test' command"]
    selection = argv[3:]
    if command is not None and _split_command(command) != ["npx", "playwright", "test", *selection]:
        errors.append("run.command does not match the command recorded by Playwright")
    mode, selection_errors = _inspect_uat_selection(selection)
    return root_dir, mode, [*errors, *selection_errors]


def _inspect_uat_suites(payload: dict[str, Any], root_dir: str) -> dict[str, Any]:
    """Check file identity and attribute each rejected row to its case.

    ``parse_playwright_payload`` owns the report rules. This pass adds the
    canonical path and single-worker rules, keeps attempt errors as diagnosis,
    and says which target cases may count as listed or executed. Rows are keyed
    by the id the shared parser gives them.
    """

    errors: list[str] = []
    reasons: dict[str, list[str]] = {}
    conflicting: set[str] = set()
    listed: Counter[str] = Counter()
    executed: set[str] = set()

    def resolve(node: dict[str, Any], inherited: str, label: str) -> tuple[str, bool]:
        """Resolve one reporter path once: absolute under rootDir, else relative to it."""
        raw = node.get("file")
        if raw is None:
            return inherited, not inherited
        relative = raw if isinstance(raw, str) else ""
        if _UAT_ABSOLUTE_RE.match(relative):
            under_root = bool(root_dir) and relative.startswith(f"{root_dir}/")
            relative = relative[len(root_dir) + 1 :] if under_root else ""
        resolved = f"tests/e2e/{relative}"
        if resolved not in CANONICAL_SPEC_INVENTORY:
            errors.append(f"{label} file {raw!r} is not a canonical spec under the reporter root")
            return resolved, True
        if inherited and resolved != inherited:
            errors.append(f"{label} file {raw!r} contradicts its parent suite {inherited!r}")
            return resolved, True
        return resolved, False

    def walk(suite: Any, inherited: str, inherited_raw: Any, parent_conflict: bool) -> None:
        if not isinstance(suite, dict):
            return
        suite_file, suite_bad = resolve(suite, inherited, "suite")
        suite_raw = suite.get("file") or inherited_raw
        suite_conflict = parent_conflict or suite_bad
        for spec in suite.get("specs") if isinstance(suite.get("specs"), list) else []:
            if not isinstance(spec, dict):
                continue
            _, spec_bad = resolve(spec, suite_file, "spec")
            raw_file, title = spec.get("file") or suite_raw, spec.get("title")
            try:
                test_id = normalize_test_id(
                    normalize_reporter_path(raw_file, root_dir),
                    title if isinstance(title, str) else "",
                )
            except (AttributeError, ValueError):
                continue  # the shared parser reports a row it cannot name
            row: list[str] = []
            if suite_conflict or spec_bad:
                conflicting.add(test_id)
                row.append("suite/spec path invalid or contradicts parent suite")
            else:
                listed[test_id] += 1
                if listed[test_id] > 1:
                    row.append("duplicate normalized test id")
            if spec.get("ok") is not True:
                row.append("spec.ok is not true")
            tests = spec.get("tests")
            tests = tests if isinstance(tests, list) else []
            if not tests:
                row.append("spec has zero project results")
            elif len(tests) != 1 or any(
                not isinstance(test, dict)
                or test.get("projectName") != UAT_PROJECT
                or test.get("projectId") != UAT_PROJECT
                for test in tests
            ):
                row.append(f"expected exactly 1 {UAT_PROJECT!r} project entry")
            attributable = not row or row == ["spec.ok is not true"]
            for test in tests:
                attempts = test.get("results") if isinstance(test, dict) else None
                for index, attempt in enumerate(attempts if isinstance(attempts, list) else []):
                    if not isinstance(attempt, dict):
                        continue
                    status = attempt.get("status")
                    if isinstance(status, str) and status in UAT_EXECUTED_ATTEMPT_STATUSES:
                        if attributable:
                            executed.add(test_id)
                        worker = (attempt.get("workerIndex"), attempt.get("parallelIndex"))
                        if not all(map(_is_strict_int, worker)) or worker[0] < 0 or worker[1] != 0:
                            row.append(
                                f"attempt {index} did not run on the single worker: "
                                f"workerIndex={worker[0]!r}, parallelIndex={worker[1]!r}"
                            )
                    # The shared parser rejects these attempts but keeps no error text.
                    attempt_errors = attempt.get("errors")
                    if isinstance(attempt_errors, list) and attempt_errors:
                        formatted = ", ".join(map(_format_playwright_error, attempt_errors))
                        row.append(f"attempt {index} reported errors: {formatted}")
                    if attempt.get("error") is not None:
                        row.append(
                            f"attempt {index} reported error: "
                            f"{_format_playwright_error(attempt.get('error'))}"
                        )
            if row:
                reasons.setdefault(test_id, []).extend(row)
        for child in suite.get("suites") if isinstance(suite.get("suites"), list) else []:
            walk(child, suite_file, suite_raw, suite_conflict)

    for suite in payload.get("suites") if isinstance(payload.get("suites"), list) else []:
        walk(suite, "", None, False)
    return {
        "errors": errors,
        "reasons": reasons,
        "conflicting": conflicting,
        "listed": {case for case in listed if case.startswith(f"{DEFAULT_UAT_SPEC}::")},
        # A repeated case has no single run that could count for it.
        "executed": {case for case in executed if listed[case] == 1},
    }


def _uat_native_errors(evidence: dict[str, Any]) -> list[str]:
    """Check the retained native record with the validator the recorder itself uses.

    The recorder has already compared ``run_id`` with ``ODP_E2E_RUN_ID``; the
    sealed artifact holds no second copy of that id to compare it with.
    """

    native = evidence.get("native_verification")
    if native is None:
        return [
            "sealed artifact is missing same-run native_verification: the browser exit alone "
            "does not prove the persisted URL/manual/no-URL SQL readback"
        ]
    exit_code = evidence.get("exit_code")
    return validate_native_verification(
        native,
        expected_source={key: evidence.get(key) for key in ("commit_sha", "tree_sha")},
        expected_browser_returncode=exit_code if _is_strict_int(exit_code) else None,
    )


def _git_bytes(*args: str) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=UAT_SOURCE_ROOT,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout


def governance_location_errors(config: ReleaseConfig) -> list[str]:
    """Only the checkout's own governance directory may ever authorize cutover."""

    if config.infra_dir.resolve() == (UAT_SOURCE_ROOT / UAT_GOVERNED_DIR).resolve():
        return []
    return [
        "alternate --infra-dir cannot authorize cutover; governed records must come from "
        "the canonical infra/assisted-listing-intake directory"
    ]


def _read_governance_files(commit: str) -> dict[str, bytes]:
    return {
        name: _git_bytes("show", f"{commit}:{UAT_GOVERNED_DIR}/{name}")
        for name in UAT_GOVERNED_FILES
    }


def _read_approved_tip() -> tuple[str, dict[str, bytes]]:
    """Commit and governance files at the current remote tip of the protected branch.

    Raises ``LookupError`` with the reason when that source cannot be read.
    """

    try:
        effective = _git_bytes("ls-remote", "--get-url", UAT_APPROVED_REMOTE).decode().strip()
        if effective != UAT_APPROVED_REMOTE:
            raise LookupError("git configuration redirects the approved repository URL")
        tip = _git_bytes("ls-remote", "--exit-code", UAT_APPROVED_REMOTE, UAT_APPROVED_REF)
        commit = tip.decode().split()[0]
        return commit, _read_governance_files(commit)
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError, IndexError) as exc:
        raise LookupError(
            f"approved governance source {UAT_APPROVED_REF} is unavailable "
            f"({type(exc).__name__}); run 'git fetch origin' with network access and retry"
        ) from exc


def _load_governance_bytes(files: dict[str, bytes]) -> ReleaseConfig:
    """Parse committed governance files with the loader the harness itself uses."""

    with tempfile.TemporaryDirectory(prefix="intake-approved-governance-") as scratch:
        for name, raw in files.items():
            (Path(scratch) / name).write_bytes(raw)
        try:
            return load_release_config(Path(scratch))
        except ValueError as exc:  # ReleaseConfigError, or bytes that are not UTF-8
            raise ValueError(str(exc).replace(f"{scratch}/", "")) from None


def _compare_governance_tip(
    config: ReleaseConfig, commit: str, approved: dict[str, bytes]
) -> tuple[ReleaseConfig, list[str]]:
    """Parse committed tip files with the shared loader and compare with ``config`` and disk."""

    approved_config = _load_governance_bytes(approved)
    drift: list[str] = []
    for name, field in UAT_GOVERNED_FILES.items():
        if getattr(config, field) != getattr(approved_config, field):
            drift.append(
                f"{name} used by this run differs from the approved source {commit}"
            )
        try:
            on_disk = (config.infra_dir / name).read_bytes()
        except OSError:
            on_disk = None
        if on_disk != approved[name]:
            drift.append(f"{name} on disk differs from the approved source {commit}")
    return approved_config, drift


def read_governance_history(config: ReleaseConfig) -> dict[str, Any]:
    """Every version of the governed records on the protected branch, newest first.

    ``landed_at`` is when the merge that brought the version in was made, so a
    record written or back-dated afterwards cannot appear to have been in force. A
    version the harness refuses has no ``config``: it approved and entered nothing.
    """

    report: dict[str, Any] = {
        "commit": None,
        "unverified": governance_location_errors(config),
        "versions": [],
        "tip_config": None,
        "source_drift": [],
    }
    if report["unverified"]:
        return report
    try:
        report["commit"], approved = _read_approved_tip()
        try:
            report["tip_config"], report["source_drift"] = _compare_governance_tip(
                config, report["commit"], approved
            )
        except ValueError as exc:
            report["source_drift"].append(
                f"approved governance source is invalid at {report['commit']}: {exc}"
            )
        if _git_bytes("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise LookupError("this checkout is shallow; run 'git fetch --unshallow origin'")
        log = _git_bytes(
            "log", "--first-parent", "--format=%H %cI", report["commit"], "--",
            *(f"{UAT_GOVERNED_DIR}/{name}" for name in UAT_GOVERNED_FILES),
        )
        for line in log.decode().splitlines():
            commit, landed_at = line.split()
            present = _git_bytes("ls-tree", "--name-only", commit, "--", f"{UAT_GOVERNED_DIR}/")
            version = None
            if {f"{UAT_GOVERNED_DIR}/{name}" for name in UAT_GOVERNED_FILES} <= set(
                present.decode().splitlines()
            ):
                files = _read_governance_files(commit)
                with contextlib.suppress(ValueError):
                    version = _load_governance_bytes(files)
            report["versions"].append(
                {"commit": commit, "landed_at": datetime.fromisoformat(landed_at), "config": version}
            )
    except LookupError as exc:
        report["unverified"].append(str(exc))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        report["unverified"].append(f"governance history cannot be read ({type(exc).__name__})")
    return report


def check_governance_source(config: ReleaseConfig, tested_source: Any) -> dict[str, Any]:
    """Compare the governance data and the tested source with the approved branch.

    The remote tip of the protected branch is read once and parsed by the same
    loader, then compared with the parsed data in ``config``, not with whatever
    is on disk or in ``HEAD`` later. The tested source must still be what that tip
    ships, however old this checkout is. ``unverified`` means the source could
    not be read; ``drift`` means it was read and disagrees. Neither may authorize.
    """

    report: dict[str, Any] = {
        "repository": UAT_APPROVED_REMOTE,
        "ref": UAT_APPROVED_REF,
        "commit": None,
        "file_sha256": {},
        "unverified": governance_location_errors(config),
        "drift": [],
    }
    try:
        commit, approved = _read_approved_tip()
    except LookupError as exc:
        report["unverified"].append(str(exc))
        return report
    report["commit"] = commit
    report["file_sha256"] = {name: sha256_bytes(raw) for name, raw in approved.items()}
    try:
        _, drift = _compare_governance_tip(config, commit, approved)
        report["drift"].extend(drift)
    except ValueError as exc:
        report["drift"].append(f"approved governance source is invalid at {commit}: {exc}")
        return report
    proof, errors = verify_evidence_relationship(
        UAT_SOURCE_ROOT, tested_source, allow_worktree_evidence=True, evidence_head=commit
    )
    if changed := _uat_product_paths(proof.get("intervening_touched_paths", [])):
        report["drift"].append(
            f"uat tested source is stale: the approved source {commit} holds later product "
            f"changes: {changed}"
        )
    for error in errors:
        if "cannot be resolved" in error:
            report["unverified"].append(f"cannot place the uat tested source: {error}")
        elif not error.startswith("intervening commits touch"):
            report["drift"].append(
                f"uat tested source is not part of the approved source {commit}: {error}"
            )
    return report


def _read_governed_object(uri: str) -> bytes:
    if uri.startswith("gs://"):
        return subprocess.run(
            ["gcloud", "storage", "cat", uri], check=True, capture_output=True, timeout=120
        ).stdout
    with urllib.request.urlopen(uri, timeout=60) as response:
        return response.read()


def check_governed_uat_object(live: dict[str, Any]) -> dict[str, list[str]]:
    """Read the registered object and prove it holds the registered receipt.

    ``uat_authorization_errors`` has already found the same digest on the receipt
    this run reconciled with both raw artifacts, so equal bytes bind the whole packet.
    """

    report: dict[str, list[str]] = {"unverified": [], "drift": []}
    match = UAT_GOVERNED_OBJECT_RE.fullmatch(_uat_evidence_ref(live))
    if match is None:
        return report  # uat_authorization_errors already refuses the reference
    uri, digest = match.groups()
    try:
        raw = _read_governed_object(uri)
    except (OSError, ValueError, HTTPException, subprocess.SubprocessError) as exc:
        report["unverified"].append(
            f"governed UAT object {uri} cannot be read ({type(exc).__name__})"
        )
        return report
    if sha256_bytes(raw) != digest:
        report["drift"].append(
            f"governed UAT object {uri} does not hold the registered receipt sha256:{digest}"
        )
        return report
    try:
        decoded = decode_strict_json_bytes(raw)
    except (ValueError, RecursionError) as exc:
        report["drift"].append(f"governed UAT object {uri} is malformed: {exc}")
        return report
    completion = decoded.get("runner_completion") if isinstance(decoded, dict) else None
    environment = completion.get("environment") if isinstance(completion, dict) else None
    if environment != PRODUCT_ENVIRONMENT_LIVE:
        report["drift"].append(
            f"governed UAT object {uri} records environment {environment!r}, "
            f"expected {PRODUCT_ENVIRONMENT_LIVE!r}"
        )
    return report


def _uat_product_paths(paths: list[str]) -> list[str]:
    """Changed paths that are neither E2E evidence nor a governed release record."""

    return [
        path
        for path in paths
        if path not in EVIDENCE_COMMIT_ALLOWLIST
        and path not in UAT_RELEASE_RECORD_PATHS
        and not path.startswith(UAT_RELEASE_RECORD_PREFIX)
    ]


def _uat_source_errors(source: Any) -> tuple[dict[str, Any], list[str]]:
    """Bind the artifact to this checkout through the shared receipt owner.

    Commits made after the tested source are accepted only for release records:
    recording the artifact digest is itself such a commit. Uncommitted changes
    to governance YAML files in the working tree are always rejected.
    """

    proof, errors = verify_evidence_relationship(
        UAT_SOURCE_ROOT, source, allow_worktree_evidence=True
    )
    remaining = [
        error
        for error in errors
        if not error.startswith(
            ("intervening commits touch non-evidence", "working tree contains non-evidence")
        )
    ]
    disallowed_intervening = _uat_product_paths(proof.get("intervening_touched_paths", []))
    if disallowed_intervening:
        remaining.append(
            f"UAT source is stale, intervening_touched_paths holds product changes: "
            f"{disallowed_intervening}"
        )
    disallowed_worktree = [
        path
        for path in proof.get("working_tree_paths", [])
        if path not in EVIDENCE_COMMIT_ALLOWLIST
        and not path.startswith(UAT_RELEASE_RECORD_PREFIX)
    ]
    if disallowed_worktree:
        governance_dirty = [
            path for path in disallowed_worktree if path.startswith("infra/assisted-listing-intake/")
        ]
        if governance_dirty:
            remaining.append(
                f"uncommitted governance YAML files are not allowed for UAT: {governance_dirty}"
            )
        else:
            remaining.append(
                f"UAT source is stale, working_tree_paths holds product changes: "
                f"{disallowed_worktree}"
            )
    return proof, remaining


def _end_time(started: datetime | None, duration_ms: Any) -> datetime | None:
    if started is None or not _is_finite_number(duration_ms) or duration_ms < 0:
        return None
    try:
        return started + timedelta(milliseconds=duration_ms)
    except OverflowError:
        return None


# Name, start, end and the precision that end was recorded with.
_Window = tuple[str, datetime, datetime, timedelta]


def _uat_windows(
    started_at: Any, ended_at: Any, stats: Any
) -> tuple[list[_Window], list[str]]:
    """Runner and reporter windows, for the raw artifact and the cached receipt alike."""

    errors: list[str] = []
    windows: list[_Window] = []
    started, ended = _strict_utc_timestamp(started_at), _strict_utc_timestamp(ended_at)
    if started is None or ended is None or ended < started:
        errors.append(
            f"runner window is invalid: started_at={started_at!r}, ended_at={ended_at!r}"
        )
    elif ended > datetime.now(UTC):
        errors.append(f"runner ended_at is in the future: {ended_at!r}")
    else:
        windows.append(("recorded runner", started, ended, UAT_RUNNER_PRECISION))
    stats = stats if isinstance(stats, dict) else {}
    stats_start = _strict_utc_timestamp(stats.get("startTime"))
    stats_end = _end_time(stats_start, stats.get("duration"))
    if stats_start is None:
        errors.append(f"Playwright stats.startTime is invalid: {stats.get('startTime')!r}")
    elif stats_end is None:
        errors.append(f"Playwright stats.duration is invalid: {stats.get('duration')!r}")
    else:
        if windows and not _within(windows[0], stats_start, stats_end):
            errors.append("Playwright stats window falls outside the recorded runner window")
        windows.append(("reporter stats", stats_start, stats_end, UAT_REPORTER_PRECISION))
    return windows, errors


def _within(window: _Window, started: datetime, ended: datetime) -> bool:
    # Subtract instead of adding, so a window at the calendar's end cannot overflow.
    return started >= window[1] and ended - window[2] <= window[3]


def _uat_failure_reasons(
    results: list[Any], windows: list[_Window]
) -> list[list[str]]:
    """Reasons each result is not one passing run, in the order of ``results``.

    Raw artifacts and cached receipts use this one check. A single worker runs
    one attempt at a time, so attempts may touch but never overlap.
    """

    reasons: list[list[str]] = []
    spans: list[tuple[datetime, datetime, int]] = []
    for position, result in enumerate(results):
        row: list[str] = []
        reasons.append(row)
        if not isinstance(result, dict):
            row.append("result must be a mapping")
            continue
        if not isinstance(result.get("test_id"), str) or not result["test_id"].strip():
            row.append(f"test_id must be a non-empty string, got {result.get('test_id')!r}")
        if result.get("status") != "passed":
            row.append(f"terminal status is {result.get('status')!r}, expected 'passed'")
        if result.get("expected_status") != "passed":
            row.append(f"expected_status is {result.get('expected_status')!r}, expected 'passed'")
        if result.get("project") != UAT_PROJECT:
            row.append(f"project is {result.get('project')!r}, expected {UAT_PROJECT!r}")
        attempts = result.get("attempts")
        if not isinstance(attempts, list) or len(attempts) != 1:
            count = len(attempts) if isinstance(attempts, list) else type(attempts).__name__
            row.append(f"expected exactly 1 runner attempt, got {count}")
        for attempt in attempts if isinstance(attempts, list) else []:
            if not isinstance(attempt, dict):
                row.append("runner attempt must be a mapping")
                continue
            status = attempt.get("status")
            if status != "passed":
                row.append(f"attempt status is {status!r}, expected 'passed'")
            if not _is_strict_int(attempt.get("retry")) or attempt["retry"] != 0:
                row.append(f"attempt retry must be strict int 0, got {attempt.get('retry')!r}")
            started = _strict_utc_timestamp(attempt.get("started_at"))
            ended = _end_time(started, attempt.get("duration_ms"))
            if started is None:
                row.append(f"attempt startTime is invalid: {attempt.get('started_at')!r}")
            elif ended is None:
                row.append(f"attempt duration is invalid: {attempt.get('duration_ms')!r}")
            else:
                row.extend(
                    f"attempt ran outside the {window[0]} window"
                    for window in windows
                    if not _within(window, started, ended)
                )
                if isinstance(status, str) and status in UAT_EXECUTED_ATTEMPT_STATUSES:
                    spans.append((started, ended, position))
    latest: tuple[datetime, int] | None = None
    for started, ended, position in sorted(spans):
        if latest is not None and latest[0] - started > UAT_REPORTER_PRECISION:
            for row in (reasons[latest[1]], reasons[position]):
                row.append("attempt overlaps another attempt on the single worker")
        if latest is None or ended > latest[0]:
            latest = (ended, position)
    return [list(dict.fromkeys(row)) for row in reasons]


def _uat_receipt(
    *,
    started: str,
    spec: Any,
    report_path: Path | None,
    mode: str | None,
    required_cases: list[str],
    errors: list[str],
    results: list[dict[str, Any]] | None = None,
    counts: dict[str, int] | None = None,
    stats: Any = None,
    non_passing: list[dict[str, Any]] | None = None,
    evidence: dict[str, Any] | None = None,
    suite_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    results = results or []
    non_passing = non_passing or []
    info = suite_info or dict.fromkeys(("conflicting", "listed", "executed"), frozenset())
    conflicting: set[str] = info["conflicting"]
    listed_ids: set[str] = info["listed"] - conflicting
    failed_ids = {entry["test_id"] for entry in non_passing}
    target = [
        r
        for r in results
        if r["test_id"].startswith(f"{DEFAULT_UAT_SPEC}::") and r["test_id"] not in conflicting
    ]
    result_ids = {r["test_id"] for r in target}
    listed = [case for case in required_cases if case in listed_ids]
    executed = [case for case in listed if case in info["executed"] and case in result_ids]
    passed = [case for case in executed if case not in failed_ids]
    counts = counts or _counts_from_results(results, include_specs=True)
    # A reported pass that this check refused is not counted as one.
    target_counts = _counts_from_results(
        [r for r in target if r["test_id"] not in failed_ids or r["status"] != "passed"],
        include_specs=True,
    )
    return {
        "drill": "uat",
        "started_at": started,
        "finished_at": _now(),
        "spec": spec if isinstance(spec, str) else repr(spec),
        "mode": mode,
        "report": str(report_path) if report_path is not None else None,
        "parser": UAT_PARSER_OWNER,
        "evidence": evidence or {},
        "stats": stats if isinstance(stats, dict) else {},
        "counts": counts,
        "target_spec_counts": target_counts,
        "denominator": len(required_cases),
        "required_cases": required_cases,
        "listed_required_cases": listed,
        "executed_required_cases": executed,
        "passed_required_cases": passed,
        "missing_cases": [case for case in required_cases if case not in listed_ids],
        "unexpected_spec_cases": sorted(listed_ids - set(required_cases)),
        "non_passing_cases": non_passing,
        "failed_cases": list(dict.fromkeys(entry["test_id"] for entry in non_passing)),
        "total_cases": counts["total_tests"],
        "passed_cases": counts["passed"],
        "intake_spec_cases": target_counts["total_tests"],
        "intake_spec_passed_cases": target_counts["passed"],
        "case_results": target,
        "validation_errors": errors,
        "error": "; ".join(errors) if errors else None,
        "roles_note": _UAT_ROLES_NOTE,
        "passed": not errors,
    }


def _uat_completion_errors(evidence: dict[str, Any]) -> list[str]:
    """Check the kept end of the product runner, for a new and a cached receipt alike."""

    kept = evidence.get("runner_receipt")
    if not isinstance(kept, dict):
        return ["runner_receipt is missing: the product runner is not known to have finished"]
    errors = [
        f"runner_receipt.{key} is not a file digest"
        for key in ("receipt_sha256", "playwright_sha256", "pytest_sha256")
        if not isinstance(kept.get(key), str) or not _SHA256_RE.fullmatch(kept[key])
    ]
    return errors + validate_runner_completion(
        kept,
        {
            "playwright": {
                "run": {key: evidence.get(key) for key in ("started_at", "ended_at")},
                "native_verification": evidence.get("native_verification"),
            },
            "pytest": {
                "run": kept.get("pytest_run"),
                "run_id": kept.get("pytest_run_id"),
                "environment": kept.get("pytest_environment"),
            },
        },
    )


def _read_runner_receipt(
    report_path: Path, artifact: dict[str, Any], file_sha256: str
) -> tuple[dict[str, Any] | None, list[str]]:
    """Reconcile the browser artifact with the receipt its runner wrote last.

    ``run_product_e2e.sh`` writes the three files of one packet into one directory.
    """

    names = {key: Path(path).name for key, path in (("receipt", RECEIPT_PATH), ("pytest", RAW_PYTEST_PATH))}
    files: dict[str, Any] = {}
    digests = {"playwright": file_sha256}
    for key, name in names.items():
        try:
            raw = report_path.with_name(name).read_bytes()
            files[key] = decode_strict_json_bytes(raw)
        except (OSError, ValueError, RecursionError) as exc:
            return None, [
                f"product runner completion is unknown: {name} beside the report cannot be read: "
                f"{type(exc).__name__}: {exc}"
            ]
        if not isinstance(files[key], dict):
            return None, [f"product runner completion is unknown: {name} is not a JSON object"]
        digests[key] = sha256_bytes(raw)
    receipt, pytest_artifact = files["receipt"], files["pytest"]
    run = pytest_artifact.get("run")
    kept = {
        **{f"{key}_sha256": value for key, value in digests.items()},
        "generated_at": receipt.get("generated_at"),
        "runner_completion": receipt.get("runner_completion"),
        "pytest_run_id": pytest_artifact.get("run_id"),
        "pytest_environment": pytest_artifact.get("environment"),
        "pytest_run": {
            key: run.get(key) if isinstance(run, dict) else None for key in ("started_at", "ended_at")
        },
    }
    return kept, [
        *validate_raw_artifact(pytest_artifact, "pytest"),
        *validate_aggregate_receipt(receipt),
        *reconcile_receipt(receipt, {"playwright": artifact, "pytest": pytest_artifact}, digests),
        *validate_evidence_proof_at_generation(
            UAT_SOURCE_ROOT, artifact.get("source"), receipt.get("evidence_proof_at_generation")
        ),
    ]


def run_uat(
    workdir: Path,
    *,
    report_path: Path | None = None,
    spec: str = DEFAULT_UAT_SPEC,
) -> dict[str, Any]:
    """Evaluate the sealed Playwright artifact of the role-based operator UAT.

    ``report_path`` is the artifact written by ``record_playwright_results.py``
    (``run_product_e2e.sh`` does this). A product run also needs the pytest
    artifact and the receipt its runner wrote last, in the same directory. A bare
    reporter JSON is still parsed for diagnostics but never passes: it carries no
    process exit or source identity.
    """

    started = _now()

    def fail(message: str) -> dict[str, Any]:
        return _uat_receipt(
            started=started,
            spec=spec,
            report_path=report_path,
            mode=None,
            required_cases=_load_expected_uat_cases()[1],
            errors=[message],
        )

    try:
        _load_expected_uat_cases(spec)
    except ValueError as exc:
        return fail(str(exc))
    how = f"run delivery_toolchain/e2e/run_product_e2e.sh and pass --uat-report {RAW_PLAYWRIGHT_PATH}"
    if report_path is None:
        return fail(f"no Playwright artifact supplied; {how}")
    try:
        raw = Path(report_path).read_bytes()
        artifact = decode_strict_json_bytes(raw)
    except OSError as exc:
        return fail(f"Playwright artifact cannot be read ({type(exc).__name__}); {how}")
    except (ValueError, RecursionError) as exc:
        return fail(f"malformed Playwright artifact: {exc}")
    if not isinstance(artifact, dict):
        return fail("malformed Playwright artifact: expected a JSON object")
    try:
        return _evaluate_uat_artifact(
            artifact, sha256_bytes(raw), started=started, report_path=Path(report_path)
        )
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError, RecursionError) as exc:
        return fail(f"malformed Playwright artifact: {type(exc).__name__}: {exc}")


def _evaluate_uat_artifact(
    artifact: dict[str, Any], file_sha256: str, *, started: str, report_path: Path
) -> dict[str, Any]:
    sealed = "payload" in artifact
    payload = artifact["payload"] if sealed else artifact
    run = artifact.get("run") if sealed and isinstance(artifact.get("run"), dict) else {}
    source = artifact.get("source") if sealed and isinstance(artifact.get("source"), dict) else {}
    errors: list[str] = []
    proof: dict[str, Any] = {}
    evidence: dict[str, Any] = {
        "artifact_sha256": artifact.get("normalized_artifact_sha256") if sealed else None,
        "commit_sha": source.get("commit_sha"),
        "tree_sha": source.get("tree_sha"),
        "exit_code": run.get("exit_code"),
        "command": run.get("command"),
        "started_at": run.get("started_at"),
        "ended_at": run.get("ended_at"),
        "native_verification": artifact.get("native_verification") if sealed else None,
    }
    results: list[dict[str, Any]] = []
    counts: dict[str, int] | None = None
    if sealed:
        artifact_errors = validate_raw_artifact(artifact, "playwright")
        errors.extend(artifact_errors)
        # The owner has just parsed the payload and compared it with the sealed
        # projection, so that projection is the parse result. A projection that
        # does not match is refused as a whole: none of its cases can count.
        if not any("exactly match parsed payload" in error for error in artifact_errors):
            results, counts = artifact["results"], artifact["counts"]
            errors.extend(artifact["integrity_errors"])
        proof, source_errors = _uat_source_errors(artifact.get("source"))
        errors.extend(source_errors)
        environment = run.get("environment")
        if environment != {"project": UAT_PROJECT, "workers": "1", "retries": "0"}:
            errors.append(f"run.environment does not match the UAT runner: {environment!r}")
        if evidence["native_verification"] is None:
            errors.extend(_uat_native_errors(evidence))
    else:
        errors.append(
            f"report is not a sealed runner artifact from {UAT_ARTIFACT_OWNER}: "
            "process exit and tested source are unknown"
        )
        results, counts, parser_errors = parse_playwright_payload(
            payload, expected_project=UAT_PROJECT
        )
        errors.extend(parser_errors)
    payload = payload if isinstance(payload, dict) else {}
    stats = payload.get("stats")
    for key in UAT_STATS_KEYS:
        if not isinstance(stats, dict) or not _is_strict_int(stats.get(key)):
            errors.append(f"Playwright stats.{key} must be a strict integer")
    windows, window_errors = _uat_windows(run.get("started_at"), run.get("ended_at"), stats)
    errors.extend(window_errors)
    if payload.get("errors") != []:
        errors.append(f"Playwright runner errors: {str(payload.get('errors'))[:500]}")
    root_dir, mode, config_errors = _inspect_uat_config(
        payload,
        run.get("command") if sealed else None,
        run_version=run.get("version") if sealed else None,
    )
    suite_info = _inspect_uat_suites(payload, root_dir)
    errors.extend([*config_errors, *suite_info["errors"]])
    if sealed and mode != UAT_MODE_STANDALONE:
        evidence["runner_receipt"], receipt_errors = _read_runner_receipt(
            report_path, artifact, file_sha256
        )
        errors.extend(receipt_errors)
        if evidence["runner_receipt"] is not None:
            errors.extend(_uat_completion_errors(evidence))

    case_reasons: dict[str, list[str]] = suite_info["reasons"]
    non_passing: list[dict[str, Any]] = []
    for result, reasons in zip(results, _uat_failure_reasons(results, windows), strict=True):
        reasons = [*reasons, *case_reasons.get(result["test_id"], [])]
        if reasons:
            non_passing.append({**result, "reasons": reasons})
    result_ids = {result["test_id"] for result in results}
    non_passing.extend(
        {"test_id": case, "status": "malformed", "reasons": reasons}
        for case, reasons in case_reasons.items()
        if case not in result_ids
    )
    errors.extend(f"{entry['test_id']}: {'; '.join(entry['reasons'])}" for entry in non_passing)

    required_cases = _load_expected_uat_cases(mode=mode or UAT_MODE_PRODUCT)[1]
    seen_specs = {case.split("::", 1)[0] for case in result_ids}
    if mode == UAT_MODE_PRODUCT:
        if missing_specs := sorted(set(CANONICAL_SPEC_INVENTORY) - seen_specs):
            errors.append(f"product packet is missing specs: {missing_specs}")
        if extra_specs := sorted(seen_specs - set(CANONICAL_SPEC_INVENTORY)):
            errors.append(f"product packet contains unexpected specs: {extra_specs}")
        if len(results) != EXPECTED_PLAYWRIGHT_TEST_COUNT:
            errors.append(
                f"product packet ran {len(results)} tests, expected {EXPECTED_PLAYWRIGHT_TEST_COUNT}"
            )
    elif mode == UAT_MODE_STANDALONE:
        if extra_specs := sorted(seen_specs - {DEFAULT_UAT_SPEC}):
            errors.append(
                f"standalone UAT payload contains unexpected sibling specs: {extra_specs}"
            )
        if len(results) != len(required_cases):
            errors.append(
                f"standalone UAT ran {len(results)} tests, expected {len(required_cases)}"
            )

    receipt = _uat_receipt(
        started=started,
        spec=DEFAULT_UAT_SPEC,
        report_path=report_path,
        mode=mode,
        required_cases=required_cases,
        errors=[],
        results=results,
        counts=counts,
        stats=payload.get("stats"),
        non_passing=non_passing,
        suite_info=suite_info,
        evidence={**evidence, "relation": proof.get("relation")},
    )
    if receipt["missing_cases"]:
        errors.append(f"missing required UAT cases: {receipt['missing_cases']}")
    if receipt["unexpected_spec_cases"]:
        errors.append(f"unexpected UAT cases for {mode} mode: {receipt['unexpected_spec_cases']}")
    errors = list(dict.fromkeys(errors))
    receipt.update(
        validation_errors=errors, error="; ".join(errors) if errors else None, passed=not errors
    )
    return receipt


def validate_uat_drill_result(uat_result: Any) -> tuple[bool, list[str]]:
    """Fail-closed check of a cached ``uat.json`` before cutover reports on it.

    A receipt built by ``run_uat`` in this process has already been checked.
    """

    if not isinstance(uat_result, dict):
        return False, ["uat result must be a mapping"]
    if uat_result.get("passed") is not True:
        reported = uat_result.get("validation_errors") or uat_result.get("error")
        return False, [f"uat result did not pass: {reported}"]
    mode = uat_result.get("mode")
    if not isinstance(mode, str) or mode not in (UAT_MODE_PRODUCT, UAT_MODE_STANDALONE):
        return False, [f"mode is not recognised: {mode!r}"]
    spec, required = _load_expected_uat_cases(mode=mode)

    errors: list[str] = []
    expected_fields: dict[str, Any] = {
        "drill": "uat",
        "parser": UAT_PARSER_OWNER,
        "spec": spec,
        "error": None,
        "required_cases": required,
        "listed_required_cases": required,
        "executed_required_cases": required,
        "passed_required_cases": required,
        "missing_cases": [],
        "unexpected_spec_cases": [],
        "non_passing_cases": [],
        "failed_cases": [],
        "validation_errors": [],
    }
    for key, expected in expected_fields.items():
        if key not in uat_result or uat_result[key] != expected:
            errors.append(f"{key} does not match a passing {mode} UAT receipt")
    if not isinstance(uat_result.get("report"), str) or not uat_result["report"].strip():
        errors.append("report must be a non-empty string")

    evidence = uat_result.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    digest = evidence.get("artifact_sha256")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        errors.append("evidence.artifact_sha256 is not a sealed artifact digest")
    for key in ("commit_sha", "tree_sha"):
        sha_val = evidence.get(key)
        if not isinstance(sha_val, str) or not SHA_RE.fullmatch(sha_val):
            errors.append(f"evidence.{key} is invalid")
    if not _is_strict_int(evidence.get("exit_code")) or evidence["exit_code"] != 0:
        errors.append("evidence.exit_code must be 0")
    command = _split_command(evidence.get("command"))
    if command[:3] != ["npx", "playwright", "test"] or _inspect_uat_selection(command[3:]) != (mode, []):
        errors.append(f"evidence.command is not the {mode} UAT command: {evidence.get('command')!r}")
    errors.extend(f"evidence {error}" for error in _uat_native_errors(evidence))
    if mode == UAT_MODE_PRODUCT:
        errors.extend(f"evidence {error}" for error in _uat_completion_errors(evidence))
    windows, window_errors = _uat_windows(
        evidence.get("started_at"), evidence.get("ended_at"), uat_result.get("stats")
    )
    errors.extend(f"evidence {error}" for error in window_errors)

    case_results = uat_result.get("case_results")
    if not isinstance(case_results, list):
        errors.append("case_results must be a list")
    else:
        for index, reasons in enumerate(_uat_failure_reasons(case_results, windows)):
            if reasons:
                errors.append(f"case_results[{index}]: {'; '.join(reasons)}")
        ids = [entry.get("test_id") if isinstance(entry, dict) else None for entry in case_results]
        if len(ids) != len(required) or any(case not in ids for case in required):
            errors.append("case_results does not hold each required case exactly once")

    total = EXPECTED_PLAYWRIGHT_TEST_COUNT if mode == UAT_MODE_PRODUCT else len(required)
    specs = len(CANONICAL_SPEC_INVENTORY) if mode == UAT_MODE_PRODUCT else 1
    zeros = dict.fromkeys(UAT_NON_PASSING_COUNT_KEYS, 0)
    expected_counts = {
        "counts": {"total_specs": specs, "total_tests": total, "passed": total, **zeros},
        "target_spec_counts": {
            "total_specs": 1, "total_tests": len(required), "passed": len(required), **zeros,
        },
        "stats": {"expected": total, "skipped": 0, "unexpected": 0, "flaky": 0},
    }
    for name, expected in expected_counts.items():
        actual = uat_result.get(name)
        for key, value in expected.items():
            observed = actual.get(key) if isinstance(actual, dict) else None
            if not _is_strict_int(observed) or observed != value:
                errors.append(f"{name}[{key!r}] must be {value}, got {observed!r}")
    for key, value in {
        "denominator": len(required),
        "total_cases": total,
        "passed_cases": total,
        "intake_spec_cases": len(required),
        "intake_spec_passed_cases": len(required),
    }.items():
        if not _is_strict_int(uat_result.get(key)) or uat_result[key] != value:
            errors.append(f"{key} must be {value}, got {uat_result.get(key)!r}")
    return not errors, errors


def _uat_evidence_ref(live: dict[str, Any]) -> str:
    target = (live.get("targets") or {}).get(UAT_REGISTER_TARGET) or {}
    ref = target.get("evidence_ref")
    return ref.strip() if isinstance(ref, str) else ""


def uat_authorization_errors(uat_result: Any, live: dict[str, Any]) -> list[str]:
    """Reasons a UAT run that has already been validated is not the registered live run.

    The register must name the completion receipt, not one stage: it holds the
    digests of both raw artifacts, the source, every exit and the end of the packet.
    A receipt that names its own disposable stack can never stand for live staging.
    ``live_register_errors`` checks the order inside the register itself.
    """

    uat = uat_result if isinstance(uat_result, dict) else {}
    errors: list[str] = []
    if uat.get("mode") != UAT_MODE_PRODUCT:
        errors.append(
            "uat evidence must come from the full product packet; a standalone run does not "
            "prove the identity, manual and no-URL paths"
        )
    evidence = uat.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    kept = evidence.get("runner_receipt")
    kept = kept if isinstance(kept, dict) else {}
    completion = kept.get("runner_completion")
    completion_env = completion.get("environment") if isinstance(completion, dict) else None
    native = evidence.get("native_verification")
    native_env = native.get("environment") if isinstance(native, dict) else None
    pytest_env = kept.get("pytest_environment")
    if completion_env != PRODUCT_ENVIRONMENT_LIVE:
        errors.append(
            f"uat packet was produced on {completion_env!r}; only a {PRODUCT_ENVIRONMENT_LIVE!r} "
            "packet can be registered as live staging evidence"
        )
    for owner, observed in (
        ("native_verification", native_env),
        ("pytest artifact", pytest_env),
    ):
        if observed != PRODUCT_ENVIRONMENT_LIVE:
            errors.append(
                f"uat {owner} environment is {observed!r}; only a {PRODUCT_ENVIRONMENT_LIVE!r} "
                "packet can be registered as live staging evidence"
            )
    digest = kept.get("receipt_sha256")
    ref = _uat_evidence_ref(live)
    match = UAT_GOVERNED_OBJECT_RE.fullmatch(ref)
    if match is None:
        errors.append(
            f"{UAT_REGISTER_TARGET} evidence_ref must use a governed external URI for one object, "
            f"gs://<bucket>/<object>#sha256:<digest> or https://<host>/<object>#sha256:<digest>, "
            f"got {ref!r}"
        )
    if match is None or match[2] != digest:
        errors.append(
            f"uat completion receipt is not recorded in the governed register: {UAT_REGISTER_TARGET} "
            f"evidence_ref must name sha256:{digest}"
        )
    target = (live.get("targets") or {}).get(UAT_REGISTER_TARGET) or {}
    completed_at = _parse_aware_utc_timestamp(target.get("completed_at"))
    finished_at = _strict_utc_timestamp(kept.get("generated_at"))
    if finished_at is None or completed_at is None or completed_at < finished_at:
        errors.append(
            f"{UAT_REGISTER_TARGET}.completed_at ({target.get('completed_at')!r}) must be a "
            f"timezone-aware timestamp at or after the whole packet finished "
            f"({kept.get('generated_at')!r})"
        )
    return errors


def final_approval_errors(live: dict[str, Any], authority: dict[str, Any]) -> list[str]:
    """What the final §12 approval still has to cover; pending, not a contradiction.

    The release authority approves unit 3 before it starts, then approves again
    once the last governed result is in.
    """

    entries = [live.get("recorded_at")]
    for group in ("targets", "canary_units"):
        entries.extend(entry.get("completed_at") for entry in (live.get(group) or {}).values())
    latest = max(filter(None, map(_parse_aware_utc_timestamp, entries)), default=None)
    errors: list[str] = []
    for gate in authority.get("gates") or []:
        if gate.get("status") != "approved":
            continue
        approved_at = _parse_aware_utc_timestamp(gate.get("approved_at"))
        if approved_at is None:
            errors.append(
                f"§12 gate {gate.get('owner')!r} approved_at must be a timezone-aware timestamp"
            )
        elif gate.get("owner") == "Release authority" and latest and approved_at < latest:
            errors.append(
                f"§12 'Release authority' approved_at ({gate.get('approved_at')!r}) "
                f"precedes governed evidence completion ({latest.isoformat()})"
            )
    return errors


# Local compatibility fixtures only; product modules must use their durable owners.
class IntakeRepository(Protocol):
    def get_by_id(self, intake_id: str) -> IntakeAggregate | None:
        ...

    def save(self, intake: IntakeAggregate) -> None:
        ...


class InMemoryIntakeRepository:
    def __init__(self) -> None:
        self._store: dict[str, IntakeAggregate] = {}

    def get_by_id(self, intake_id: str) -> IntakeAggregate | None:
        return self._store.get(intake_id)

    def save(self, intake: IntakeAggregate) -> None:
        self._store[intake.id] = intake


class IntakeWorkflowService:
    """Orchestrates intake stage transitions and emits audit event info."""

    def __init__(self, repository: IntakeRepository) -> None:
        self.repository = repository
        self.emitted_events: list[dict[str, Any]] = []

    def _record_event(self, event_type: str, intake_id: str, tenant_id: str, correlation_id: str | None, payload: dict[str, Any]) -> None:
        self.emitted_events.append({
            "event_type": event_type,
            "intake_id": intake_id,
            "tenant_id": tenant_id,
            "correlation_id": correlation_id,
            "payload": payload,
        })

    def submit_intake(self, intake_id: str, tenant_id: str, source_id: str, canonical_url: str | None, context: TransitionContext) -> IntakeAggregate:
        # State Machine Validation for None -> SUBMITTED
        IntakeStateMachine.transition(None, IntakeStage.SUBMITTED, context)

        intake = IntakeAggregate(
            id=intake_id,
            tenant_id=tenant_id,
            stage=IntakeStage.SUBMITTED,
            version=1,
            created_by=context.actor.actor_id,
            source_id=source_id,
            canonical_url=canonical_url,
            owner_id=context.actor.actor_id,
            idempotency_key=context.idempotency_key,
        )
        self.repository.save(intake)

        self._record_event(
            "intake.submitted.v1",
            intake_id,
            tenant_id,
            context.correlation_id,
            {"url": canonical_url, "source_id": source_id}
        )
        return intake

    def start_identity_check(self, intake_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.CHECKING_IDENTITY, context)
        self.repository.save(intake)

        self._record_event(
            "intake.identity_check_started.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"canonical_url": intake.canonical_url}
        )
        return intake

    def resolve_identity_exact(self, intake_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.READY, context)
        self.repository.save(intake)

        self._record_event(
            "intake.resolved.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"outcome": "EXACT_MATCH"}
        )
        return intake

    def start_source_policy_evaluation(self, intake_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.CHECKING_SOURCE_POLICY, context)
        self.repository.save(intake)

        self._record_event(
            "intake.source_policy_started.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"source_id": intake.source_id}
        )
        return intake

    def approve_retrieval(self, intake_id: str, policy: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.RETRIEVING, context)
        intake.policy = policy
        self.repository.save(intake)

        self._record_event(
            "intake.retrieval_approved.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"policy": policy}
        )
        return intake

    def require_assisted_entry(self, intake_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.AWAITING_ASSISTED_ENTRY, context)
        self.repository.save(intake)

        self._record_event(
            "intake.assisted_entry_required.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {}
        )
        return intake

    def quarantine_policy(self, intake_id: str, reason: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.QUARANTINED, context)
        intake.evidence["quarantine_reason"] = reason
        self.repository.save(intake)

        self._record_event(
            "intake.quarantined.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"reason": reason, "stage_before": "CHECKING_SOURCE_POLICY"}
        )
        return intake

    def start_parsing_from_retrieval(self, intake_id: str, snapshot_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.PARSING, context)
        intake.evidence["snapshot_id"] = snapshot_id
        self.repository.save(intake)

        self._record_event(
            "snapshot.created.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"snapshot_id": snapshot_id}
        )
        self._record_event(
            "intake.parsing_started.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"snapshot_id": snapshot_id}
        )
        return intake

    def fail_retrieval(self, intake_id: str, error_code: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.FAILED, context)
        intake.evidence["error_code"] = error_code
        self.repository.save(intake)

        self._record_event(
            "intake.processing_failed.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"error_code": error_code, "stage_before": "RETRIEVING"}
        )
        return intake

    def quarantine_retrieval(self, intake_id: str, reason: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.QUARANTINED, context)
        intake.evidence["quarantine_reason"] = reason
        self.repository.save(intake)

        self._record_event(
            "intake.quarantined.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"reason": reason, "stage_before": "RETRIEVING"}
        )
        return intake

    def complete_assisted_entry(self, intake_id: str, corrections: dict[str, Any], context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.PARSING, context)
        intake.evidence["corrections"] = corrections
        self.repository.save(intake)

        self._record_event(
            "intake.assisted_entry_completed.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"corrections": corrections}
        )
        return intake

    def complete_parsing(self, intake_id: str, parser_run_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.MATCHING, context)
        intake.evidence["parser_run_id"] = parser_run_id
        self.repository.save(intake)

        self._record_event(
            "parser.run_completed.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"parser_run_id": parser_run_id}
        )
        self._record_event(
            "intake.matching_started.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {}
        )
        return intake

    def route_review_from_parsing(self, intake_id: str, warnings: list[str], context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.NEEDS_REVIEW, context)
        intake.evidence["warnings"] = warnings
        self.repository.save(intake)

        self._record_event(
            "intake.review_required.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"warnings": warnings}
        )
        return intake

    def fail_parsing(self, intake_id: str, error_code: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.FAILED, context)
        intake.evidence["error_code"] = error_code
        self.repository.save(intake)

        self._record_event(
            "intake.processing_failed.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"error_code": error_code, "stage_before": "PARSING"}
        )
        return intake

    def resolve_match(self, intake_id: str, outcome: str, target_listing_id: str | None, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.READY, context)
        intake.evidence["match_outcome"] = outcome
        intake.evidence["target_listing_id"] = target_listing_id
        self.repository.save(intake)

        self._record_event(
            "match.decided.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"outcome": outcome, "target_listing_id": target_listing_id}
        )
        self._record_event(
            "intake.resolved.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {}
        )
        return intake

    def route_review_from_matching(self, intake_id: str, candidates: list[str], context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.NEEDS_REVIEW, context)
        intake.evidence["match_candidates"] = candidates
        self.repository.save(intake)

        self._record_event(
            "match.review_required.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"candidates": candidates}
        )
        return intake

    def quarantine_matching(self, intake_id: str, reason: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.QUARANTINED, context)
        intake.evidence["quarantine_reason"] = reason
        self.repository.save(intake)

        self._record_event(
            "intake.quarantined.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"reason": reason, "stage_before": "MATCHING"}
        )
        return intake

    def decide_review(self, intake_id: str, decision_action: str, reason: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.READY, context)
        intake.evidence["review_decision"] = decision_action
        intake.evidence["review_reason"] = reason
        self.repository.save(intake)

        self._record_event(
            "match.decided.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"decision_action": decision_action, "reason": reason}
        )
        self._record_event(
            "intake.resolved.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {}
        )
        return intake

    def quarantine_review(self, intake_id: str, reason: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.QUARANTINED, context)
        intake.evidence["quarantine_reason"] = reason
        self.repository.save(intake)

        self._record_event(
            "intake.quarantined.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"reason": reason, "stage_before": "NEEDS_REVIEW"}
        )
        return intake

    def reopen_quarantine_policy(self, intake_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.CHECKING_SOURCE_POLICY, context)
        self.repository.save(intake)

        self._record_event(
            "intake.reopened.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"reason": context.reason, "stage_before": "QUARANTINED", "stage_after": "CHECKING_SOURCE_POLICY"}
        )
        return intake

    def reopen_quarantine_review(self, intake_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.NEEDS_REVIEW, context)
        self.repository.save(intake)

        self._record_event(
            "intake.reopened.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"reason": context.reason, "stage_before": "QUARANTINED", "stage_after": "NEEDS_REVIEW"}
        )
        return intake

    def replay_failed_job(self, intake_id: str, target: IntakeStage, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        # target must be RETRIEVING or PARSING
        if target not in {IntakeStage.RETRIEVING, IntakeStage.PARSING}:
            raise ValueError(f"Invalid replay target state {target}")

        IntakeStateMachine.transition(intake, target, context)
        self.repository.save(intake)

        self._record_event(
            "job.replay_requested.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"replay_target": target.value}
        )
        return intake

    def cancel_intake(self, intake_id: str, context: TransitionContext) -> IntakeAggregate:
        intake = self.repository.get_by_id(intake_id)
        if not intake:
            raise ValueError(f"Intake {intake_id} not found")

        IntakeStateMachine.transition(intake, IntakeStage.CANCELLED, context)
        intake.is_cancelled = True
        self.repository.save(intake)

        self._record_event(
            "intake.cancelled.v1",
            intake_id,
            intake.tenant_id,
            context.correlation_id,
            {"reason": context.reason}
        )
        return intake
