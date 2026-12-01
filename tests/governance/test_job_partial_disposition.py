"""Governance and disposition verification tests for ODP-FR-SHARED-001 / PARTIAL.

Revised under ODP-SHARED001-DURABLE-ATOMIC-261201 (2026-12-01):
1. ODP-FR-SHARED-001 member completeness (6 members: 5 satisfied/VERIFIED, PARTIAL absent/BLOCKED_BY_EVIDENCE).
2. Five satisfied members resolve to shared/governance/vocabularies.py::JobStatus with VERIFIED state.
3. PARTIAL member honestly reflects status=absent and disposition.state=BLOCKED_BY_EVIDENCE after
   handle_batch_listing_intake was revised to durable all-or-nothing atomic execution, while preserving
   historical PR #1285 / PR #1302 history and recording the 2026-12-01 revision.
4. PARTIAL disposition carries complete handback metadata (HB-SHARED001-PARTIAL-001), H06 reference,
   and pre-cutover drain / non-production boundary disclosures.
5. Atomic batch handler and pre-cutover drain guard resolve and are registered in build_default_registry;
   legacy per-item checkpoint writer (checkpoint_batch_item_result) and unscoped scan helpers are absent;
   historical PARTIAL receipt derivation via derive_batch_status_and_summary remains intact.
6. Anti-counterfeiting assertions:
   - Refusal of nonexistent producer symbols.
   - Refusal of premature gate clearing (cannot mark VERIFIED or DECIDED without live production evidence / human sign-off).
   - Refusal of AI self-signed waivers or fake human signatures.
7. Governance docs (ODP_REQUIREMENT_DISPOSITIONS.md and ODP_JOB_PARTIAL_DISPOSITION_2026-09-03.md)
   preserve historical contracts and record the 2026-12-01 revision, applicable paths, and non-production boundary.
8. Historical reconciliation evidence document ODP-JOB-PARTIAL-PRODUCER-RECONCILIATION-001/README.md remains intact.
9. Clean separation of JobStatus (business outcome) and JobDeliveryState (queue mechanics).
10. check_requirement_members validator passes cleanly.
"""

from __future__ import annotations

import json

from apps.worker.oday_worker.handlers import (
    BATCH_LISTING_INTAKE_JOB_TYPE,
    LEGACY_PRE_CUTOVER_DRAIN_CODE,
    build_default_registry,
    handle_batch_listing_intake,
)
from delivery_toolchain.governance.check_requirement_members import (
    MANIFEST_PATH,
    REPO_ROOT,
    check,
    is_ai_decider,
    resolve,
)
from shared.governance.vocabularies import JobDeliveryState, JobStatus
from shared.jobs.receipts import (
    ItemError,
    ItemReceipt,
    ItemStatus,
    derive_batch_status_and_summary,
)


def _load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _get_requirement(manifest: dict, req_id: str) -> dict:
    for req in manifest.get("requirements", []):
        if req.get("id") == req_id:
            return req
    raise AssertionError(f"Requirement {req_id!r} not found in manifest")


def test_shared001_member_list_and_counts() -> None:
    manifest = _load_manifest()
    shared001 = _get_requirement(manifest, "ODP-FR-SHARED-001")

    assert shared001["member_count"] == 6
    members = shared001["members"]
    assert len(members) == 6

    by_name = {m["name"]: m for m in members}
    assert set(by_name.keys()) == {
        "QUEUED",
        "RUNNING",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
        "PARTIAL",
    }

    for name in ("QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"):
        m = by_name[name]
        assert m["status"] == "satisfied"
        assert m["disposition"]["state"] == "VERIFIED"
        assert resolve(REPO_ROOT, m["evidence"]) is None

    partial = by_name["PARTIAL"]
    assert partial["status"] == "absent"
    assert "evidence" not in partial
    assert partial["disposition"]["state"] == "BLOCKED_BY_EVIDENCE"


def test_shared001_partial_disposition_state_and_handback_metadata() -> None:
    manifest = _load_manifest()
    shared001 = _get_requirement(manifest, "ODP-FR-SHARED-001")
    by_name = {m["name"]: m for m in shared001["members"]}

    partial = by_name["PARTIAL"]
    assert partial["status"] == "absent"
    assert "evidence" not in partial

    disp = partial["disposition"]
    assert disp["state"] == "BLOCKED_BY_EVIDENCE"
    assert disp["evidence_owner"] == "Platform Infrastructure Lead"
    assert disp["next_review_date"] == "2026-10-01"
    assert "HB-SHARED001-PARTIAL-001" in partial["note"]
    assert disp.get("handback_id") == "HB-SHARED001-PARTIAL-001"
    assert "ODP_JOB_PARTIAL_DISPOSITION_2026-09-03.md" in disp["formal_handback_ref"]
    assert disp.get("reopen_trigger")
    assert disp.get("evidence_needed")
    assert disp.get("rationale")
    assert "b19513a1419497dce2ddd5054df5bbe0bd732a69" in disp["rationale"] or "b19513a1419497dce2ddd5054df5bbe0bd732a69" in partial["note"]
    assert "#1285" in partial["note"] and "#1302" in partial["note"]
    assert "2026-12-01" in partial["note"]
    assert "ODP-SHARED001-DURABLE-ATOMIC-261201" in partial["note"]
    assert "human-input-request-H06.md" in disp["evidence_needed"]
    assert "human-input-request-H06.md" in disp["reopen_trigger"]
    assert "human-input-request-H06.md" in partial["note"]

    # Preserve 2026-09-11 history entry (#1285 / #1302) AND record 2026-12-01 atomic revision
    hist = disp.get("history", [])
    entry_20260911 = next((h for h in hist if h.get("date") == "2026-09-11"), None)
    assert entry_20260911 is not None, "Must preserve historical 2026-09-11 entry"
    assert entry_20260911.get("observed_at") == "2026-09-11T00:47:47Z"
    assert entry_20260911.get("source_sha") == "b19513a1419497dce2ddd5054df5bbe0bd732a69"
    assert "2026-09-11T00:47:47Z" in entry_20260911["note"]
    assert "human-input-request-H06.md" in entry_20260911["note"]

    entry_20261201 = next((h for h in hist if h.get("date") == "2026-12-01"), None)
    assert entry_20261201 is not None, "Must record 2026-12-01 atomic batch revision"
    assert entry_20261201.get("state") == "BLOCKED_BY_EVIDENCE"
    assert entry_20261201.get("task_id") == "ODP-SHARED001-DURABLE-ATOMIC-261201"
    assert "#1285" in entry_20261201["note"] and "#1302" in entry_20261201["note"]

    # PARTIAL may NOT be claimed as DECIDED, IMPLEMENTATION_READY, or VERIFIED without human sign-off / live production evidence
    assert disp["state"] != "DECIDED"
    assert disp["state"] != "IMPLEMENTATION_READY"
    assert disp["state"] != "VERIFIED"


def test_shared001_atomic_handler_and_historical_partial_read_symbols() -> None:
    # 1. Verify atomic batch handler, pre-cutover drain constant, and historical receipt derivation resolve
    assert resolve(REPO_ROOT, "apps/worker/oday_worker/handlers.py::handle_batch_listing_intake") is None
    assert resolve(REPO_ROOT, "apps/worker/oday_worker/handlers.py::build_default_registry") is None
    assert resolve(REPO_ROOT, "apps/worker/oday_worker/handlers.py::LEGACY_PRE_CUTOVER_DRAIN_CODE") is None
    assert resolve(REPO_ROOT, "shared/jobs/receipts.py::derive_batch_status_and_summary") is None

    # Legacy per-item checkpoint writer and unscoped test-only scan helper must not remain exposed
    legacy_writer_resolution = resolve(REPO_ROOT, "apps/worker/oday_worker/handlers.py::checkpoint_batch_item_result")
    assert legacy_writer_resolution is not None
    assert "defines no 'checkpoint_batch_item_result'" in legacy_writer_resolution
    extra_scan_resolution = resolve(
        REPO_ROOT, "apps/worker/oday_worker/handlers.py::inspect_batch_listing_intake_drain_readiness"
    )
    assert extra_scan_resolution is not None
    assert "defines no 'inspect_batch_listing_intake_drain_readiness'" in extra_scan_resolution

    # 2. Verify handler registration in default runtime registry
    registry = build_default_registry()
    handler = registry.get(BATCH_LISTING_INTAKE_JOB_TYPE)
    assert handler is handle_batch_listing_intake
    assert LEGACY_PRE_CUTOVER_DRAIN_CODE == "LEGACY_PRE_CUTOVER_BATCH_DRAIN_REQUIRED"

    # 3. Verify derive_batch_status_and_summary still reads historical PARTIAL receipts accurately
    receipts = [
        ItemReceipt(
            item_id="row-001",
            item_status=ItemStatus.SUCCEEDED.value,
            attempt=1,
            result_ref="intake-001",
        ),
        ItemReceipt(
            item_id="row-002",
            item_status=ItemStatus.FAILED.value,
            attempt=1,
            error=ItemError(code="MISSING_DATA", message="Missing field", retryable=False),
        ),
    ]
    derived_status, summary = derive_batch_status_and_summary(receipts)
    assert derived_status == JobStatus.PARTIAL
    assert summary.total_count == 2
    assert summary.succeeded_count == 1
    assert summary.failed_count == 1

    # 4. Anti-counterfeiting: fake symbols must fail resolution
    fake_resolution = resolve(REPO_ROOT, "apps/worker/oday_worker/handlers.py::NonExistentBatchHandler")
    assert fake_resolution is not None
    assert "defines no 'NonExistentBatchHandler'" in fake_resolution


def test_shared001_partial_gate_protection_and_anti_counterfeiting() -> None:
    # 1. Verify AI decider detection blocks AI agents from self-signing requirement waivers
    assert is_ai_decider("Antigravity") is True
    assert is_ai_decider("Codex") is True
    assert is_ai_decider("Claude") is True
    assert is_ai_decider("Gemini") is True
    assert is_ai_decider("Platform Infrastructure Lead") is False
    assert is_ai_decider("Human/Ops (Architecture Board)") is False

    # 2. Verify that manifest PARTIAL member does not have AI decider or DECIDED state
    manifest = _load_manifest()
    shared001 = _get_requirement(manifest, "ODP-FR-SHARED-001")
    partial = next(m for m in shared001["members"] if m["name"] == "PARTIAL")
    disp = partial["disposition"]
    assert disp["state"] == "BLOCKED_BY_EVIDENCE"
    assert "decider" not in disp


def test_shared001_reconciliation_evidence_document() -> None:
    doc_path = REPO_ROOT / "docs" / "evidence" / "human-decisions" / "ODP-JOB-PARTIAL-PRODUCER-RECONCILIATION-001" / "README.md"
    assert doc_path.is_file(), f"Reconciliation README must exist at {doc_path}"

    content = doc_path.read_text(encoding="utf-8")
    assert "ODP-JOB-PARTIAL-PRODUCER-RECONCILIATION-001" in content
    assert "b19513a1419497dce2ddd5054df5bbe0bd732a69" in content
    assert "2026-09-11T00:47:47Z" in content
    assert "handle_batch_listing_intake" in content
    assert "build_default_registry" in content
    assert "derive_batch_status_and_summary" in content
    assert "human-input-request-H06.md" in content
    assert "HB-SHARED001-PARTIAL-001" in content
    assert "BLOCKED_BY_EVIDENCE" in content
    assert "test_durable_partial_batch.py" in content


def test_shared001_governance_docs_record_20261201_atomic_revision_and_contracts() -> None:
    handback_doc = REPO_ROOT / "docs" / "evidence" / "ODP_JOB_PARTIAL_DISPOSITION_2026-09-03.md"
    assert handback_doc.is_file(), "Handback document must exist"

    content = handback_doc.read_text(encoding="utf-8")
    assert "HB-SHARED001-PARTIAL-001" in content
    assert "ODP-FR-SHARED-001" in content
    assert "BLOCKED_BY_EVIDENCE" in content
    assert "pathway_a_implementation" in content
    assert "pathway_b_formal_amendment_or_waiver" in content
    assert "狀態轉移與業務結果模型契約" in content
    assert "明細收據與成員識別架構契約" in content
    assert "重試契約（不重做成功項）" in content
    assert "型別與概念邊界分離" in content or "型別分離" in content
    assert "2026-12-01" in content
    assert "ODP-SHARED001-DURABLE-ATOMIC-261201" in content
    assert "#1285" in content and "#1302" in content
    assert "/api/v1/intake-batches" in content and "/api/v1/intake-batches/xlsx/commit" in content
    assert "LEGACY_PRE_CUTOVER_BATCH_DRAIN_REQUIRED" in content
    assert "/api/v1/jobs/{job_id}" in content and "/api/v1/audit/events" in content
    assert "inspect_batch_listing_intake_drain_readiness" not in content

    dispositions_doc = REPO_ROOT / "docs" / "governance" / "ODP_REQUIREMENT_DISPOSITIONS.md"
    disp_content = dispositions_doc.read_text(encoding="utf-8")
    section = disp_content.split("### 4.5 `ODP-FR-SHARED-001`", 1)[1].split("### 4.6 ", 1)[0]
    assert "`status: absent`" in section
    assert "`BLOCKED_BY_EVIDENCE`" in section
    assert "2026-12-01" in section
    assert "ODP-SHARED001-DURABLE-ATOMIC-261201" in section
    assert "#1285" in section and "#1302" in section
    assert "HTTP 207" in section and "xlsx/commit" in section
    assert "LEGACY_PRE_CUTOVER_BATCH_DRAIN_REQUIRED" in section


def test_job_status_and_delivery_state_type_separation() -> None:
    outcome_values = {s.value for s in JobStatus}
    assert outcome_values == {"queued", "running", "succeeded", "failed", "cancelled", "partial"}

    delivery_values = {d.value for d in JobDeliveryState}
    assert delivery_values == {"retrying", "dead_letter"}

    assert outcome_values.isdisjoint(delivery_values)


def test_check_requirement_members_passes_with_zero_failures() -> None:
    failures, tally = check(REPO_ROOT, MANIFEST_PATH, reference_date=None)
    assert failures == [], f"check_requirement_members returned failures: {failures}"
    manifest = _load_manifest()
    total_reqs = len(manifest.get("requirements", []))
    total_members = sum(len(r.get("members", [])) for r in manifest.get("requirements", []))
    assert tally["requirements"] == total_reqs
    assert tally["requirements"] >= 6
    assert tally["members"] == total_members
    assert tally["dispositions"]["BLOCKED_BY_EVIDENCE"] >= 1
