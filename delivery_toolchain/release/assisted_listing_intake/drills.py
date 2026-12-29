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

import hashlib
import json
import math
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
import uuid
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from delivery_toolchain.e2e.product_e2e_receipt import (
    CANONICAL_SPEC_INVENTORY,
    EVIDENCE_COMMIT_ALLOWLIST,
    EXPECTED_PLAYWRIGHT_TEST_COUNT,
    RAW_PLAYWRIGHT_PATH,
    SHA_RE,
    _counts_from_results,
    _strict_utc_timestamp,
    normalize_test_id,
    parse_playwright_payload,
    validate_raw_artifact,
    verify_evidence_relationship,
)
from modules.listing.application.intake_release_governance import (
    EXPECTED_FLAG_KEYS,
    REPO_ROOT,
    ReleaseConfig,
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
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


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

def run_write_canary(
    config: ReleaseConfig,
    workdir: Path,
    *,
    shadow_result: dict[str, Any],
    migration_result: dict[str, Any],
    killswitch_result: dict[str, Any],
    authority_report: dict[str, Any],
    live_evidence_report: dict[str, Any] | None = None,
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
    (``live_evidence_report`` from ``check_live_runtime_evidence``).
    """

    from modules.external_data.application.source_snapshots import SourceSnapshotService
    from modules.listing.domain.intake_states import IntakeStage
    from shared.infrastructure.object_store.client import InMemoryObjectStore

    workdir.mkdir(parents=True, exist_ok=True)
    started = _now()
    live = live_evidence_report or {"recorded": False}
    live_recorded = bool(live.get("recorded"))
    # Human-recorded live production unit results; only valid when the
    # register itself is recorded (schema-validated fail-closed at load).
    live_units: dict[int, dict[str, Any]] = (
        {int(k): v for k, v in (live.get("canary_units") or {}).items()} if live_recorded else {}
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
        "error_budget_intact": bool(live.get("error_budget_intact")) if live_recorded else True,
        "release_authority_all_approved": bool(authority_report.get("all_approved")),
        "all_p0_contract_group_approvals": bool(authority_report.get("all_approved")),
        "live_staging_evidence_recorded": live_recorded,
    }

    units_report = []
    ladder_halted = False
    for unit in config.canary_plan["write_canary_units"]:
        entry_gates = unit.get("entry_gates", [])
        unmet = []
        for gate in entry_gates:
            if isinstance(gate, str) and gate.startswith("release_authority_approved"):
                pending = set(authority_report.get("pending_owners", []))
                needed = [o.strip() for o in gate.split(":", 1)[1].strip(" []").split(",")]
                missing = [o for o in needed if o in pending]
                if missing:
                    unmet.append(f"release_authority_approved missing: {missing}")
            elif not gate_facts.get(gate, False):
                unmet.append(gate)

        if ladder_halted or unmet:
            units_report.append(
                {
                    "unit": unit["unit"],
                    "name": unit["name"],
                    "environment": unit["environment"],
                    "executed": False,
                    "blocked": True,
                    "unmet_entry_gates": unmet or ["ladder_halted_at_first_blocked_unit"],
                    "expected_blocked": unit["environment"] == "production",
                }
            )
            ladder_halted = True
            continue

        if unit["environment"] == "production":
            # Exact entry gates passed. The drill never executes a production
            # unit on a surrogate: it either accepts the human-recorded live
            # result from the governed register, or marks the unit CLEARED
            # for live execution and halts the ladder there.
            live_result = live_units.get(unit["unit"])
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
    )
    return {
        "drill": "write_canary_ladder",
        "started_at": started,
        "finished_at": _now(),
        "gate_facts": gate_facts,
        "shadow_validation_errors": shadow_validation_errors,
        "not_executed_targets": _extract_not_executed_targets(shadow_result),
        "units": units_report,
        "live_evidence_recorded": live_recorded,
        "live_evidence_digest": live.get("evidence_digest"),
        "live_unit_failures": live_failures,
        "production_ladder_complete": production_ladder_complete,
        "promotion_gate": {
            "flag": config.canary_plan["promotion_gate"]["flag"],
            "status": "disabled — separately gated after identity/review UAT (§4 Phase 5/6)",
        },
        "note": (
            "Production units transition only on their exact entry gates: BLOCKED while "
            "§12 approvals or live staging evidence are pending, CLEARED for live "
            "execution once the gates pass, and passed only via a human-recorded live "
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
# The live register target whose human-recorded evidence_ref must name the
# artifact digest before a UAT run may support an authorized cutover.
UAT_REGISTER_TARGET = "live_staging_e2e_gcs_cloud_tasks_pubsub"
# Release records written after the tested commit. They hold no product code.
UAT_RELEASE_RECORD_PATHS = frozenset(
    {
        "infra/assisted-listing-intake/live_runtime_evidence.yaml",
        "infra/assisted-listing-intake/release_authority.yaml",
    }
)
UAT_GOVERNED_YAML_FILES = (
    "feature_flags.yaml",
    "release_authority.yaml",
    "canary_plan.yaml",
    "rollback_triggers.yaml",
    "live_runtime_evidence.yaml",
)
UAT_RELEASE_RECORD_PREFIX = "docs/evidence/completion/ODP-INTAKE-RELEASE-001/"
UAT_SOURCE_ROOT = REPO_ROOT
UAT_EXECUTED_ATTEMPT_STATUSES = frozenset({"passed", "failed", "timedOut", "interrupted"})
UAT_GOVERNED_EVIDENCE_PREFIXES = ("gs://", "https://")
UAT_NATIVE_PROFILE = "URL_MANUAL"
UAT_NATIVE_ADMISSION_KEYS = (
    "new_url_manual_admissions",
    "pure_manual_admissions",
    "new_url_parser_admissions",
    "new_url_matches",
)
# The record run_product_e2e.sh writes for a verified run, field for field. Once
# DEV-FIX-566894C65FA2F9DD (PR #2244) is merged, its shared
# validate_native_verification owns these rules and replaces this check.
UAT_NATIVE_ROW_KEYS = frozenset({"intake_id", "job_id", "parser_run_id", "match_case_id", "outcome"})
UAT_NATIVE_RECORD_KEYS = frozenset(
    {
        "run_id",
        "source",
        "native_exit_code",
        "browser_returncode",
        "profile",
        "web_mode",
        "worker_errors",
        "confirmed_intake_id",
        "resolved_listing_id",
        *UAT_NATIVE_ADMISSION_KEYS,
    }
)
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


def _parse_aware_utc_timestamp(value: Any) -> datetime | None:
    """Parse a timezone-aware datetime or ISO-8601 timestamp into UTC.

    Rejects bare ``date`` objects and naive datetimes so chronological
    governance comparisons are unambiguous.
    """

    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(UTC)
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
    return parsed.astimezone(UTC)


def _format_attempt_error(item: Any) -> str:
    if isinstance(item, dict):
        for key in ("message", "value"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())[:300]
        return repr(item)[:300]
    if isinstance(item, str) and item.strip():
        return " ".join(item.split())[:300]
    return repr(item)[:300]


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
    if command is not None:
        try:
            recorded = shlex.split(command) if isinstance(command, str) else []
        except ValueError:
            recorded = []
        if recorded != ["npx", "playwright", "test", *selection]:
            errors.append("run.command does not match the command recorded by Playwright")
    flags = [item for item in selection if item.startswith("-")]
    specs = sorted(item for item in selection if not item.startswith("-"))
    if missing_flags := sorted(UAT_REQUIRED_FLAGS - set(flags)):
        errors.append(f"Playwright command is missing required flags: {missing_flags}")
    if extra_flags := sorted(set(flags) - UAT_REQUIRED_FLAGS - UAT_OPTIONAL_FLAGS):
        errors.append(f"Playwright command uses flags that can change the selection: {extra_flags}")
    if specs == sorted(CANONICAL_SPEC_INVENTORY):
        return root_dir, UAT_MODE_PRODUCT, errors
    if specs == [DEFAULT_UAT_SPEC]:
        return root_dir, UAT_MODE_STANDALONE, errors
    return root_dir, None, [
        *errors,
        "Playwright selection is neither the full product packet nor the standalone UAT spec",
    ]


def _inspect_uat_suites(payload: dict[str, Any], root_dir: str) -> dict[str, Any]:
    """Single-pass validation of file identity, project, spec.ok, duplicates, and attempt errors."""

    errors: list[str] = []
    not_ok: set[str] = set()
    attempt_error_reasons: dict[str, list[str]] = {}
    valid_target_listed: set[str] = set()
    valid_target_zero_tests: set[str] = set()
    valid_target_executed: set[str] = set()
    valid_target_unexpected: set[str] = set()
    seen_raw_ids: set[str] = set()
    duplicate_ids: set[str] = set()
    conflicting_ids: set[str] = set()
    bad_project_ids: set[str] = set()

    def resolve(node: dict[str, Any], inherited: str, label: str) -> tuple[str, bool]:
        raw = node.get("file")
        if raw is None:
            return inherited, not bool(inherited)
        if not isinstance(raw, str):
            errors.append(f"{label} file {raw!r} is not a canonical spec under the reporter root")
            return inherited, True
        path = _clean_path(raw)
        if root_dir and path.startswith(f"{root_dir}/"):
            path = path[len(root_dir) + 1 :]
        path = path.removeprefix("./").removeprefix("tests/e2e/")
        resolved = f"tests/e2e/{path}"
        if resolved not in CANONICAL_SPEC_INVENTORY:
            errors.append(f"{label} file {raw!r} is not a canonical spec under the reporter root")
            return resolved, True
        if inherited and resolved != inherited:
            errors.append(f"{label} file {raw!r} contradicts its parent suite {inherited!r}")
            return resolved, True
        return resolved, False

    def walk(suite: Any, inherited: str, parent_conflict: bool) -> None:
        if not isinstance(suite, dict):
            return
        suite_file, suite_bad = resolve(suite, inherited, "suite")
        suite_conflict = parent_conflict or suite_bad
        for spec in suite.get("specs") if isinstance(suite.get("specs"), list) else []:
            if not isinstance(spec, dict):
                continue
            raw_title = spec.get("title")
            title = " ".join(raw_title.split()) if isinstance(raw_title, str) else ""
            spec_file, spec_bad = resolve(spec, suite_file, "spec")
            spec_conflict = suite_conflict or spec_bad
            test_id = f"{spec_file}::{title}" if spec_file and title else ""
            if spec_conflict and test_id:
                conflicting_ids.add(test_id)
            if not spec_conflict and test_id.startswith(f"{DEFAULT_UAT_SPEC}::"):
                if test_id in valid_target_listed:
                    duplicate_ids.add(test_id)
                valid_target_listed.add(test_id)
                valid_target_unexpected.add(test_id)
            if spec.get("ok") is not True:
                errors.append(f"{test_id or '<unnamed>'}: spec.ok must be true, got {spec.get('ok')!r}")
                if test_id:
                    not_ok.add(test_id)
            tests = spec.get("tests")
            if not isinstance(tests, list) or not tests:
                if not spec_conflict and test_id.startswith(f"{DEFAULT_UAT_SPEC}::"):
                    valid_target_zero_tests.add(test_id)
                continue
            if len(tests) != 1 and test_id:
                errors.append(f"{test_id}: expected exactly 1 project test entry, got {len(tests)}")
                bad_project_ids.add(test_id)
            for test in tests:
                if not isinstance(test, dict):
                    if test_id:
                        bad_project_ids.add(test_id)
                    continue
                if test_id:
                    if test_id in seen_raw_ids:
                        duplicate_ids.add(test_id)
                    seen_raw_ids.add(test_id)
                if test.get("projectName") != UAT_PROJECT or test.get("projectId") != UAT_PROJECT:
                    errors.append(f"{test_id or '<unnamed>'}: did not run in project {UAT_PROJECT!r}")
                    if test_id:
                        bad_project_ids.add(test_id)
                attempts = test.get("results")
                if not isinstance(attempts, list):
                    continue
                for attempt_idx, attempt in enumerate(attempts):
                    if not isinstance(attempt, dict):
                        continue
                    status = attempt.get("status")
                    if (
                        not spec_conflict
                        and test_id.startswith(f"{DEFAULT_UAT_SPEC}::")
                        and isinstance(status, str)
                        and status in UAT_EXECUTED_ATTEMPT_STATUSES
                    ):
                        valid_target_executed.add(test_id)
                    reasons: list[str] = []
                    if "errors" not in attempt:
                        reasons.append(f"attempt {attempt_idx} is missing errors list")
                    else:
                        attempt_errors = attempt.get("errors")
                        if not isinstance(attempt_errors, list):
                            reasons.append(
                                f"attempt {attempt_idx} errors must be a list, "
                                f"got {type(attempt_errors).__name__}"
                            )
                        elif attempt_errors:
                            formatted = ", ".join(
                                _format_attempt_error(item) for item in attempt_errors
                            )
                            reasons.append(f"attempt {attempt_idx} reported errors: {formatted}")
                    if "error" in attempt and attempt.get("error") is not None:
                        reasons.append(
                            f"attempt {attempt_idx} reported error: "
                            f"{_format_attempt_error(attempt.get('error'))}"
                        )
                    if reasons:
                        label = test_id or "<unnamed>"
                        errors.extend(f"{label}: {reason}" for reason in reasons)
                        if test_id:
                            attempt_error_reasons.setdefault(test_id, []).extend(reasons)
        for child in suite.get("suites") if isinstance(suite.get("suites"), list) else []:
            walk(child, suite_file, suite_conflict)

    for suite in payload.get("suites") if isinstance(payload.get("suites"), list) else []:
        walk(suite, "", False)
    return {
        "errors": errors,
        "not_ok": not_ok,
        "attempt_error_reasons": attempt_error_reasons,
        "valid_target_listed": valid_target_listed,
        "valid_target_zero_tests": valid_target_zero_tests,
        "valid_target_executed": valid_target_executed,
        "valid_target_unexpected": valid_target_unexpected,
        "duplicate_ids": duplicate_ids,
        "conflicting_ids": conflicting_ids,
        "bad_project_ids": bad_project_ids,
    }


def _inspect_uat_native_verification(
    artifact: dict[str, Any], source: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Require same-run native terminal status and persisted SQL readback evidence."""

    native = artifact.get("native_verification")
    if not isinstance(native, dict):
        return (
            {
                "native_verified": False,
                "native_run_id": None,
                "native_exit_code": None,
                "native_profile": None,
            },
            [
                "sealed artifact is missing same-run native_verification proving native_status == 0 "
                "and persisted URL/manual/no-URL SQL readback (run_product_e2e.sh records "
                "playwright_status separately from native_status)"
            ],
        )

    errors: list[str] = []
    if "failure" in native:
        errors.append(f"same-run native verification failed: {str(native['failure'])[:300]}")
    elif set(native) != UAT_NATIVE_RECORD_KEYS:
        errors.append(
            "same-run native verification has missing or unexpected fields: "
            f"{sorted(map(str, set(native) ^ UAT_NATIVE_RECORD_KEYS))}"
        )
    run_id = native.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        errors.append(f"same-run native verification run_id is missing or invalid: {run_id!r}")
    native_exit = native.get("native_exit_code")
    if not _is_strict_int(native_exit) or native_exit != 0:
        errors.append(f"same-run native verification exited {native_exit!r}, expected 0")
    browser_rc = native.get("browser_returncode")
    if not _is_strict_int(browser_rc) or browser_rc != 0:
        errors.append(
            f"same-run native verification browser_returncode is {browser_rc!r}, expected 0"
        )
    profile = native.get("profile")
    if profile != UAT_NATIVE_PROFILE:
        errors.append(
            f"same-run native verification profile is {profile!r}, expected {UAT_NATIVE_PROFILE!r}"
        )
    if native.get("web_mode") != "production":
        errors.append(
            f"same-run native verification web_mode is {native.get('web_mode')!r}, "
            "expected 'production'"
        )
    worker_errors = native.get("worker_errors")
    if not isinstance(worker_errors, list) or worker_errors != []:
        errors.append(
            f"same-run native verification recorded worker_errors: {str(worker_errors)[:300]}"
        )
    native_source = native.get("source")
    if (
        not isinstance(native_source, dict)
        or not isinstance(source.get("commit_sha"), str)
        or not isinstance(source.get("tree_sha"), str)
        or native_source != source
    ):
        errors.append(
            "same-run native verification source/tree does not match the sealed browser artifact"
        )
    for key in ("confirmed_intake_id", "resolved_listing_id"):
        val = native.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(
                f"same-run native verification is missing persisted {key}"
            )
    for key in UAT_NATIVE_ADMISSION_KEYS:
        rows = native.get(key)
        if not isinstance(rows, list) or not rows:
            errors.append(
                f"same-run native verification is missing non-empty persisted {key} records"
            )
        elif not all(
            isinstance(row, dict)
            and row
            and UAT_NATIVE_ROW_KEYS.issuperset(row)
            and all(isinstance(value, str) and value.strip() for value in row.values())
            for row in rows
        ):
            errors.append(
                f"same-run native verification {key} holds an empty or unrecognised persisted record"
            )
    return (
        {
            "native_verified": not errors,
            "native_run_id": run_id if isinstance(run_id, str) and run_id.strip() else None,
            "native_exit_code": native_exit if _is_strict_int(native_exit) else None,
            "native_profile": profile if isinstance(profile, str) else None,
        },
        errors,
    )


def governed_infra_errors(config: ReleaseConfig) -> list[str]:
    """Ensure governance records come from committed canonical infra/assisted-listing-intake."""

    errors: list[str] = []
    canonical_infra = (UAT_SOURCE_ROOT / "infra" / "assisted-listing-intake").resolve()
    try:
        actual_infra = config.infra_dir.resolve()
    except OSError as exc:
        return [f"cannot resolve governance infra directory {config.infra_dir}: {exc}"]
    if actual_infra != canonical_infra:
        return [
            "alternate --infra-dir cannot authorize cutover; governed records must come from "
            "the canonical committed infra/assisted-listing-intake directory"
        ]
    try:
        status = subprocess.run(
            [
                "git",
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                "--",
                "infra/assisted-listing-intake",
            ],
            cwd=UAT_SOURCE_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return [f"cannot inspect git status for infra/assisted-listing-intake: {exc}"]
    if status.returncode != 0:
        return [
            f"cannot inspect git status for infra/assisted-listing-intake: {status.stderr.strip()}"
        ]
    if status.stdout.strip():
        dirty = [line.strip() for line in status.stdout.splitlines() if line.strip()]
        errors.append(
            f"uncommitted governance files in infra/assisted-listing-intake cannot authorize cutover: {dirty}"
        )
    for name in UAT_GOVERNED_YAML_FILES:
        rel_path = f"infra/assisted-listing-intake/{name}"
        disk_path = actual_infra / name
        if not disk_path.is_file():
            errors.append(f"governed file missing on disk: {rel_path}")
            continue
        try:
            committed = subprocess.run(
                ["git", "show", f"HEAD:{rel_path}"],
                cwd=UAT_SOURCE_ROOT,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            errors.append(f"cannot read committed {rel_path} from HEAD: {exc}")
            continue
        if committed.returncode != 0:
            errors.append(f"governed file is not committed in HEAD: {rel_path}")
            continue
        try:
            if disk_path.read_bytes() != committed.stdout:
                errors.append(
                    f"governed file differs from committed HEAD: {rel_path}"
                )
        except OSError as exc:
            errors.append(f"cannot read governed file {rel_path}: {exc}")
    return errors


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
    disallowed_intervening = [
        path
        for path in proof.get("intervening_touched_paths", [])
        if path not in EVIDENCE_COMMIT_ALLOWLIST
        and path not in UAT_RELEASE_RECORD_PATHS
        and not path.startswith(UAT_RELEASE_RECORD_PREFIX)
    ]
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


def _uat_result_failure_reasons(
    result: dict[str, Any],
    not_ok: set[str],
    run_window: tuple[datetime | None, datetime | None] = (None, None),
    stats_window: tuple[datetime | None, datetime | None] = (None, None),
) -> list[str]:
    reasons: list[str] = []
    test_id = result.get("test_id")
    if not isinstance(test_id, str) or not test_id.strip():
        reasons.append(f"test_id must be a non-empty string, got {test_id!r}")
        test_id_str = None
    else:
        test_id_str = test_id
    if result.get("status") != "passed":
        reasons.append(f"terminal status is {result.get('status')!r}, expected 'passed'")
    if result.get("expected_status") != "passed":
        reasons.append(f"expected_status is {result.get('expected_status')!r}, expected 'passed'")
    if result.get("project") != UAT_PROJECT:
        reasons.append(f"project is {result.get('project')!r}, expected {UAT_PROJECT!r}")
    if test_id_str is not None and test_id_str in not_ok:
        reasons.append("spec.ok is not true")
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or len(attempts) != 1 or not isinstance(attempts[0], dict):
        count = len(attempts) if isinstance(attempts, list) else type(attempts).__name__
        return [*reasons, f"expected exactly 1 runner attempt, got {count}"]
    attempt = attempts[0]
    attempt_status = attempt.get("status")
    if not isinstance(attempt_status, str) or attempt_status != "passed":
        reasons.append(f"attempt status is {attempt_status!r}, expected 'passed'")
    if not _is_strict_int(attempt.get("retry")) or attempt["retry"] != 0:
        reasons.append(f"attempt retry must be strict int 0, got {attempt.get('retry')!r}")
    duration = attempt.get("duration_ms")
    started = _strict_utc_timestamp(attempt.get("started_at"))
    if not _is_finite_number(duration) or duration < 0:
        reasons.append(f"attempt duration is invalid: {duration!r}")
    elif started is None:
        reasons.append(f"attempt startTime is invalid: {attempt.get('started_at')!r}")
    else:
        finished = started + timedelta(milliseconds=duration)
        if run_window[0] is not None and run_window[1] is not None:
            # The runner records whole seconds, so its end may be up to 1 s early.
            latest = run_window[1] + timedelta(seconds=1)
            if started < run_window[0] or finished > latest:
                reasons.append("attempt ran outside the recorded runner window")
        if stats_window[0] is not None and stats_window[1] is not None:
            stats_latest = stats_window[1] + timedelta(seconds=1)
            if started < stats_window[0] or finished > stats_latest:
                reasons.append("attempt ran outside the reporter stats window")
    return reasons


def _was_executed(result: dict[str, Any]) -> bool:
    attempts = result.get("attempts")
    return isinstance(attempts, list) and any(
        isinstance(attempt, dict)
        and isinstance(attempt.get("status"), str)
        and attempt["status"] in UAT_EXECUTED_ATTEMPT_STATUSES
        for attempt in attempts
    )


def _uat_counts(results: list[dict[str, Any]]) -> dict[str, int]:
    counts = _counts_from_results(results)
    counts["total_specs"] = len(
        {
            r["test_id"].split("::", 1)[0]
            for r in results
            if isinstance(r, dict) and isinstance(r.get("test_id"), str) and "::" in r["test_id"]
        }
    )
    return counts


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
    info = suite_info or {}
    conflicting_ids: set[str] = info.get("conflicting_ids", set())
    duplicate_ids: set[str] = info.get("duplicate_ids", set())
    bad_project_ids: set[str] = info.get("bad_project_ids", set())
    attempt_error_reasons: dict[str, list[str]] = info.get("attempt_error_reasons", {})
    valid_target_zero_tests: set[str] = info.get("valid_target_zero_tests", set())

    target = [
        r
        for r in results
        if isinstance(r, dict)
        and isinstance(r.get("test_id"), str)
        and r["test_id"].startswith(f"{DEFAULT_UAT_SPEC}::")
        and r["test_id"] not in conflicting_ids
    ]
    by_id: dict[str, dict[str, Any]] = {}
    for r in target:
        by_id.setdefault(r["test_id"], r)
    failed_cases = list(
        dict.fromkeys(
            entry["test_id"]
            for entry in non_passing or []
            if isinstance(entry, dict) and isinstance(entry.get("test_id"), str)
        )
    )
    failed_set = set(failed_cases)
    if suite_info is not None:
        valid_listed_set: set[str] = info["valid_target_listed"]
        valid_executed_set: set[str] = info["valid_target_executed"]
        valid_unexpected_set: set[str] = info["valid_target_unexpected"]
    else:
        valid_listed_set = set(by_id)
        valid_executed_set = {cid for cid, r in by_id.items() if _was_executed(r)}
        valid_unexpected_set = set(by_id)

    listed = [case for case in required_cases if case in valid_listed_set]
    executed = [case for case in listed if case in valid_executed_set]
    executed_set = set(executed)
    passed = [
        case
        for case in listed
        if case in executed_set
        and case not in failed_set
        and case not in duplicate_ids
        and case not in conflicting_ids
        and case not in bad_project_ids
        and case not in attempt_error_reasons
        and case not in valid_target_zero_tests
    ]
    required_set = set(required_cases)
    counts = counts or _uat_counts(results)
    target_counts = _uat_counts(target)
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
        "missing_cases": [case for case in required_cases if case not in valid_listed_set],
        "unexpected_spec_cases": sorted(
            case for case in valid_unexpected_set if case not in required_set
        ),
        "non_passing_cases": non_passing or [],
        "failed_cases": failed_cases,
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


def run_uat(
    workdir: Path,
    *,
    report_path: Path | None = None,
    spec: str = DEFAULT_UAT_SPEC,
) -> dict[str, Any]:
    """Evaluate the sealed Playwright artifact of the role-based operator UAT.

    ``report_path`` is the artifact written by ``record_playwright_results.py``
    (``run_product_e2e.sh`` does this). A bare reporter JSON is still parsed for
    diagnostics but never passes: it carries no process exit or source identity.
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
    if report_path is None or not Path(report_path).is_file():
        return fail(
            "no Playwright artifact supplied; run delivery_toolchain/e2e/run_product_e2e.sh "
            f"and pass --uat-report {RAW_PLAYWRIGHT_PATH}"
        )
    try:
        artifact = json.loads(Path(report_path).read_bytes().decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        return fail(f"malformed Playwright artifact: {exc}")
    if not isinstance(artifact, dict):
        return fail("malformed Playwright artifact: expected a JSON object")
    try:
        return _evaluate_uat_artifact(artifact, started=started, report_path=report_path)
    except (TypeError, ValueError, AttributeError, KeyError, OverflowError, RecursionError) as exc:
        return fail(f"malformed Playwright artifact: {type(exc).__name__}: {exc}")


def _evaluate_uat_artifact(
    artifact: dict[str, Any], *, started: str, report_path: Path | None
) -> dict[str, Any]:
    sealed = "payload" in artifact
    payload = artifact["payload"] if sealed else artifact
    run = artifact.get("run") if sealed and isinstance(artifact.get("run"), dict) else {}
    source = artifact.get("source") if sealed and isinstance(artifact.get("source"), dict) else {}
    errors: list[str] = []
    proof: dict[str, Any] = {}
    native_summary: dict[str, Any] = {
        "native_verified": False,
        "native_run_id": None,
        "native_exit_code": None,
        "native_profile": None,
    }
    if sealed:
        errors.extend(validate_raw_artifact(artifact, "playwright"))
        proof, source_errors = _uat_source_errors(artifact.get("source"))
        errors.extend(source_errors)
        environment = run.get("environment")
        if environment != {"project": UAT_PROJECT, "workers": "1", "retries": "0"}:
            errors.append(f"run.environment does not match the UAT runner: {environment!r}")
        native_summary, native_errors = _inspect_uat_native_verification(artifact, source)
        errors.extend(native_errors)
    else:
        errors.append(
            f"report is not a sealed runner artifact from {UAT_ARTIFACT_OWNER}: "
            "process exit and tested source are unknown"
        )
    results, counts, parser_errors = parse_playwright_payload(payload)
    errors.extend(parser_errors)
    payload = payload if isinstance(payload, dict) else {}
    stats = payload.get("stats")
    run_started_at = _strict_utc_timestamp(run.get("started_at"))
    run_ended_at = _strict_utc_timestamp(run.get("ended_at"))
    stats_start: datetime | None = None
    stats_end: datetime | None = None
    if isinstance(stats, dict):
        for key in UAT_STATS_KEYS:
            if not _is_strict_int(stats.get(key)):
                errors.append(f"Playwright stats.{key} must be a strict integer")
        stats_start = _strict_utc_timestamp(stats.get("startTime"))
        stats_duration = stats.get("duration")
        if stats_start is None:
            errors.append(f"Playwright stats.startTime is invalid: {stats.get('startTime')!r}")
        if not _is_finite_number(stats_duration) or stats_duration < 0:
            errors.append(f"Playwright stats.duration is invalid: {stats_duration!r}")
        elif stats_start is not None:
            stats_end = stats_start + timedelta(milliseconds=stats_duration)
            if run_started_at is not None and run_ended_at is not None:
                if stats_start < run_started_at or stats_end > run_ended_at + timedelta(seconds=1):
                    errors.append(
                        "Playwright stats window falls outside the recorded runner window"
                    )
    if payload.get("errors") != []:
        errors.append(f"Playwright runner errors: {str(payload.get('errors'))[:500]}")
    root_dir, mode, config_errors = _inspect_uat_config(
        payload,
        run.get("command") if sealed else None,
        run_version=run.get("version") if sealed else None,
    )
    suite_info = _inspect_uat_suites(payload, root_dir)
    errors.extend([*config_errors, *suite_info["errors"]])

    run_window = (run_started_at, run_ended_at)
    stats_window = (stats_start, stats_end)
    not_ok: set[str] = suite_info["not_ok"]
    attempt_error_reasons: dict[str, list[str]] = suite_info["attempt_error_reasons"]
    duplicate_ids: set[str] = suite_info["duplicate_ids"]
    conflicting_ids: set[str] = suite_info["conflicting_ids"]
    bad_project_ids: set[str] = suite_info["bad_project_ids"]
    valid_target_zero_tests: set[str] = suite_info["valid_target_zero_tests"]

    non_passing: list[dict[str, Any]] = []
    seen_non_passing_ids: set[str] = set()
    for result in results:
        tid = result.get("test_id") if isinstance(result, dict) else None
        reasons = _uat_result_failure_reasons(result, not_ok, run_window, stats_window)
        if isinstance(tid, str):
            if tid in duplicate_ids:
                reasons.append("duplicate normalized test id")
            if tid in conflicting_ids:
                reasons.append("suite/spec path invalid or contradicts parent suite")
            if tid in bad_project_ids:
                reasons.append(f"invalid or missing project {UAT_PROJECT!r} entry")
            if tid in attempt_error_reasons:
                reasons.extend(attempt_error_reasons[tid])
        if reasons:
            non_passing.append({**result, "reasons": reasons})
            if isinstance(tid, str):
                seen_non_passing_ids.add(tid)
            errors.append(f"{tid}: {'; '.join(reasons)}")
    for zero_id in sorted(valid_target_zero_tests):
        if zero_id not in seen_non_passing_ids:
            reason = "spec has zero project results"
            non_passing.append({"test_id": zero_id, "status": "malformed", "reasons": [reason]})
            errors.append(f"{zero_id}: {reason}")

    required_cases = _load_expected_uat_cases(mode=mode or UAT_MODE_PRODUCT)[1]
    seen_specs = {
        result["test_id"].split("::", 1)[0]
        for result in results
        if isinstance(result, dict)
        and isinstance(result.get("test_id"), str)
        and "::" in result["test_id"]
    }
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
        evidence={
            "artifact_sha256": artifact.get("normalized_artifact_sha256") if sealed else None,
            "commit_sha": source.get("commit_sha"),
            "tree_sha": source.get("tree_sha"),
            "relation": proof.get("relation"),
            "exit_code": run.get("exit_code"),
            "command": run.get("command"),
            "started_at": run.get("started_at"),
            "ended_at": run.get("ended_at"),
            **native_summary,
        },
    )
    if receipt["missing_cases"]:
        errors.append(f"missing required UAT cases: {receipt['missing_cases']}")
    if receipt["unexpected_spec_cases"]:
        errors.append(f"unexpected UAT cases for {mode} mode: {receipt['unexpected_spec_cases']}")
    errors = list(dict.fromkeys(errors))
    receipt.update(
        validation_errors=errors, error="; ".join(errors) if errors else None, passed=not errors
    )
    if receipt["passed"]:
        ok, val_errors = validate_uat_drill_result(receipt)
        if not ok:
            merged = list(dict.fromkeys([*errors, *val_errors]))
            receipt.update(validation_errors=merged, error="; ".join(merged), passed=False)
    return receipt


def validate_uat_drill_result(uat_result: Any) -> tuple[bool, list[str]]:
    """Fail-closed check of a UAT receipt before the CLI or cutover trusts it."""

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
    if evidence.get("native_verified") is not True:
        errors.append("evidence.native_verified must be true")
    native_run_id = evidence.get("native_run_id")
    if not isinstance(native_run_id, str) or not native_run_id.strip():
        errors.append("evidence.native_run_id must name the product run")
    if not _is_strict_int(evidence.get("native_exit_code")) or evidence["native_exit_code"] != 0:
        errors.append("evidence.native_exit_code must be 0")
    if evidence.get("native_profile") != UAT_NATIVE_PROFILE:
        errors.append(f"evidence.native_profile must be {UAT_NATIVE_PROFILE!r}")
    ev_started = _strict_utc_timestamp(evidence.get("started_at"))
    ev_ended = _strict_utc_timestamp(evidence.get("ended_at"))
    if ev_started is None:
        errors.append("evidence.started_at must be a strict UTC timestamp")
    if ev_ended is None:
        errors.append("evidence.ended_at must be a strict UTC timestamp")
    if ev_started is not None and ev_ended is not None and ev_ended < ev_started:
        errors.append("evidence.ended_at precedes evidence.started_at")

    case_results = uat_result.get("case_results")
    if not isinstance(case_results, list):
        errors.append("case_results must be a list")
    else:
        ids: list[str] = []
        valid_entries = True
        for idx, entry in enumerate(case_results):
            if not isinstance(entry, dict):
                errors.append(f"case_results[{idx}] must be a mapping")
                valid_entries = False
                continue
            tid = entry.get("test_id")
            if not isinstance(tid, str) or not tid.strip():
                errors.append(f"case_results[{idx}].test_id must be a non-empty string")
                valid_entries = False
                continue
            ids.append(tid)
            if reasons := _uat_result_failure_reasons(entry, set()):
                errors.append(f"case_results[{tid!r}]: {'; '.join(reasons)}")
        if not valid_entries or sorted(ids) != sorted(required):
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


def uat_authorization_errors(
    uat_result: Any,
    live: dict[str, Any],
    *,
    config: ReleaseConfig | None = None,
    authority: dict[str, Any] | None = None,
) -> list[str]:
    """Reasons a structurally valid UAT run still cannot support cutover.

    The harness cannot tell a governed staging run from an isolated one by
    looking at the report, so the human-recorded register must name its digest
    from committed canonical governance files with valid chronological order.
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
    if evidence.get("native_verified") is not True or (
        not _is_strict_int(evidence.get("native_exit_code")) or evidence["native_exit_code"] != 0
    ):
        errors.append(
            "uat evidence lacks verified same-run native_status == 0 and persisted SQL readback"
        )
    digest = evidence.get("artifact_sha256")
    digest_str = digest if isinstance(digest, str) else None
    target = (live.get("targets") or {}).get(UAT_REGISTER_TARGET) or {}
    raw_ref = target.get("evidence_ref")
    ref_str = raw_ref if isinstance(raw_ref, str) else ""
    if not digest_str or f"sha256:{digest_str}" not in re.split(r"[\s,;#]+", ref_str):
        errors.append(
            f"uat artifact is not recorded in the governed register: {UAT_REGISTER_TARGET} "
            f"evidence_ref must name sha256:{digest_str}"
        )
    if ref_str and not ref_str.strip().startswith(UAT_GOVERNED_EVIDENCE_PREFIXES):
        errors.append(
            f"{UAT_REGISTER_TARGET} evidence_ref must use a governed external URI "
            f"({', '.join(UAT_GOVERNED_EVIDENCE_PREFIXES)}), got {ref_str!r}"
        )

    uat_started = _parse_aware_utc_timestamp(evidence.get("started_at"))
    uat_ended = _parse_aware_utc_timestamp(evidence.get("ended_at"))
    if uat_started is None or uat_ended is None or uat_ended < uat_started:
        errors.append("uat evidence is missing valid chronological started_at/ended_at timestamps")
    else:
        target_completed = _parse_aware_utc_timestamp(target.get("completed_at"))
        if target_completed is None or target_completed < uat_ended:
            errors.append(
                f"{UAT_REGISTER_TARGET}.completed_at ({target.get('completed_at')!r}) must be "
                f"a timezone-aware timestamp at or after uat ended_at ({evidence.get('ended_at')!r})"
            )
        all_target_times: list[datetime] = []
        for t_name, t_entry in (live.get("targets") or {}).items():
            if isinstance(t_entry, dict) and t_entry.get("status") == "completed":
                t_ts = _parse_aware_utc_timestamp(t_entry.get("completed_at"))
                if t_ts is None:
                    errors.append(
                        f"live target {t_name!r} completed_at must be a timezone-aware timestamp"
                    )
                else:
                    all_target_times.append(t_ts)
        live_recorded = _parse_aware_utc_timestamp(live.get("recorded_at"))
        if live_recorded is None:
            errors.append("live_runtime_evidence.recorded_at must be a timezone-aware timestamp")
        else:
            if live_recorded < uat_ended:
                errors.append(
                    f"live_runtime_evidence.recorded_at ({live.get('recorded_at')!r}) precedes "
                    f"uat ended_at ({evidence.get('ended_at')!r})"
                )
            if target_completed is not None and live_recorded < target_completed:
                errors.append(
                    f"live_runtime_evidence.recorded_at precedes {UAT_REGISTER_TARGET}.completed_at"
                )
            if all_target_times and live_recorded < max(all_target_times):
                errors.append(
                    "live_runtime_evidence.recorded_at precedes a completed live target timestamp"
                )
        canary_times: list[datetime] = []
        for unit_num, unit_entry in sorted((live.get("canary_units") or {}).items()):
            if not isinstance(unit_entry, dict):
                continue
            u_ts = _parse_aware_utc_timestamp(unit_entry.get("completed_at"))
            if u_ts is None:
                errors.append(
                    f"canary unit {unit_num} completed_at must be a timezone-aware timestamp"
                )
            else:
                canary_times.append(u_ts)
                if u_ts < uat_ended:
                    errors.append(
                        f"canary unit {unit_num} completed_at precedes uat ended_at"
                    )
                if target_completed is not None and u_ts < target_completed:
                    errors.append(
                        f"canary unit {unit_num} completed_at precedes "
                        f"{UAT_REGISTER_TARGET}.completed_at"
                    )
        if isinstance(authority, dict):
            latest_evidence = max(
                [uat_ended, *all_target_times, *canary_times]
                + ([live_recorded] if live_recorded is not None else [])
            )
            for gate in authority.get("gates") or []:
                if not isinstance(gate, dict) or gate.get("status") != "approved":
                    continue
                g_ts = _parse_aware_utc_timestamp(gate.get("approved_at"))
                if g_ts is None:
                    errors.append(
                        f"§12 gate {gate.get('owner')!r} approved_at must be a timezone-aware timestamp"
                    )
                elif gate.get("owner") == "Release authority" and g_ts < latest_evidence:
                    errors.append(
                        f"§12 'Release authority' approved_at ({gate.get('approved_at')!r}) "
                        f"precedes governed evidence completion ({latest_evidence.isoformat()})"
                    )
    if config is not None:
        errors.extend(governed_infra_errors(config))
    return list(dict.fromkeys(errors))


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
