"""Integration tests for the InterventionOps shared lifecycle (ODP-R4-001).

Covers the acceptance criteria:
- the full state surface (eligibility / action / conflict / approval / execution /
  observation / outcome / effect) exists and transitions correctly;
- an unresolved conflict blocks approval until the overlap is resolved;
- the observation window only opens at execution and cannot mature before it;
- a matured effect evaluation writes a label back to the Label Registry; and
- effect / causal claims are gated on observation maturity, a control group and
  a passing pre-trend, with the Evidence Level always attached.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.intervention import (
    ACTIVE_INTERVENTION_STATUSES,
    AdjustmentOutcome,
    AdjustmentRecord,
    CloseDisposition,
    EvaluationMethod,
    EvidenceLevel,
    InMemoryInterventionRepository,
    InMemoryLabelRegistry,
    Intervention,
    InterventionError,
    InterventionKind,
    InterventionOutcome,
    InterventionStatus,
    InterventionWorkflow,
    PretrendStatus,
    Recommendation,
    can_claim_causal,
    can_claim_effect,
    default_window_for,
    new_intervention,
    resolve_evidence_level,
    run_observation_sweep,
)
from shared.auth import Role
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.repositories import (
    _INTERVENTION_UPSERT_SQL,
    DurableInterventionRepository,
)
from tests.integration._authz import INTERVENTION_HEADERS, auth_headers

START = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
END = datetime(2026, 6, 15, 9, 0, tzinfo=UTC)
EXEC_TIME = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
# PRICE_CHANGE default window is 21 + 7 days, so maturity is 28 days after exec.
MATURE_TIME = EXEC_TIME + timedelta(days=29)
IMMATURE_TIME = EXEC_TIME + timedelta(days=3)

# Explicit-nonlive compatibility: these API lifecycle callers run with no
# verified tenant, so the intervention audit records carry no tenant. The
# lifecycle is read back through the app's own audit log; the public audit read
# only proves such unscoped records never leak through the tenant boundary.
INTERVENTION_AUDIT_READ_TENANT = "tenant-intervention-audit-reader"


def _assert_public_audit_read_withholds_unscoped(
    client: TestClient, correlation_id: str, intervention_id: str
) -> None:
    missing_tenant = client.get("/audit/events", params={"correlation_id": correlation_id})
    assert missing_tenant.status_code == 403, missing_tenant.text
    assert missing_tenant.json()["detail"]["code"] == "TENANT_SCOPE_REQUIRED"

    scoped = client.get(
        "/audit/events",
        params={"correlation_id": correlation_id},
        headers={"x-tenant-id": INTERVENTION_AUDIT_READ_TENANT},
    )
    assert scoped.status_code == 200, scoped.text
    events = scoped.json()["events"]
    assert not [e for e in events if e["resource"] == f"intervention/{intervention_id}"]
    assert all(
        e["metadata"].get("tenant_id") == INTERVENTION_AUDIT_READ_TENANT for e in events
    )


def _seed_store(engine: SqliteEngine, store_id: str = "store-durable-1") -> None:
    tenant_id = "00000000-0000-0000-0000-000000000001"
    brand_id = "00000000-0000-0000-0000-000000000002"
    addr_id = "00000000-0000-0000-0000-000000000003"
    engine.execute(
        "INSERT OR IGNORE INTO tenants (tenant_id, tenant_name, status) VALUES (?, ?, ?)",
        (tenant_id, "Tenant A", "active"),
    )
    engine.execute(
        "INSERT OR IGNORE INTO brands (brand_id, tenant_id, brand_code, brand_name) VALUES (?, ?, ?, ?)",
        (brand_id, tenant_id, "BRAND-01", "Brand A"),
    )
    engine.execute(
        "INSERT OR IGNORE INTO address_locations (address_id, raw_address) VALUES (?, ?)",
        (addr_id, "123 Main St"),
    )
    engine.execute(
        "INSERT OR IGNORE INTO stores (store_id, tenant_id, brand_id, store_name, address_id) VALUES (?, ?, ?, ?, ?)",
        (store_id, tenant_id, brand_id, "Store Durable", addr_id),
    )


def _clock(at: datetime) -> type[datetime]:
    """A server clock frozen at ``at`` for one module's ``datetime``."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at if tz is None else at.astimezone(tz)

    return Clock


def _new_workflow() -> tuple[InterventionWorkflow, InMemoryLabelRegistry]:
    registry = InMemoryLabelRegistry()
    workflow = InterventionWorkflow(
        repository=InMemoryInterventionRepository(), label_hooks=[registry]
    )
    return workflow, registry


def _open_case(
    workflow: InterventionWorkflow,
    *,
    store_id: str = "store-001",
    action_spec: dict | None = None,
):
    return workflow.open_case(
        store_id=store_id,
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="alert-7788",
        expected_outcome="recover incremental gross margin after orange alert",
        planned_start=START,
        planned_end=END,
        created_by="supervisor-a",
        action_spec=action_spec,
    )


def _drive_to_approved(workflow: InterventionWorkflow, intervention_id: str) -> None:
    workflow.check_eligibility(intervention_id, eligible=True, actor="supervisor-a")
    workflow.propose_action(
        intervention_id,
        action_spec={"price_change_pct": -5, "rollback_plan": "restore list price"},
        actor="pricing-a",
    )
    workflow.check_conflict(intervention_id, actor="pricing-a")
    workflow.submit_for_approval(intervention_id, actor="pricing-a")
    workflow.approve(intervention_id, actor="ops-manager", reason="margin recovery within band")


def _drive_to_completed(workflow: InterventionWorkflow, intervention_id: str) -> None:
    """Drive a case all the way to COMPLETED with a matured, causal outcome."""
    _drive_to_approved(workflow, intervention_id)
    workflow.execute(intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        intervention_id,
        actor="analyst-a",
        incremental_revenue=120_000.0,
        incremental_gross_margin=48_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=4,
        evaluation_method=EvaluationMethod.DID,
    )
    workflow.evaluate_effect(intervention_id, actor="analyst-a", now=MATURE_TIME)


def test_full_lifecycle_reaches_completed_with_causal_evidence_and_label() -> None:
    workflow, registry = _new_workflow()
    case = _open_case(workflow)
    assert case.status is InterventionStatus.CANDIDATE

    _drive_to_approved(workflow, case.intervention_id)
    approved = workflow.get(case.intervention_id)
    assert approved.status is InterventionStatus.APPROVED
    assert approved.approval is not None and approved.approval.approved

    # Execution opens the observation window (approval and execution are separate).
    observing = workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    assert observing.status is InterventionStatus.OBSERVING
    assert observing.execution is not None
    assert observing.observation_window is not None
    assert observing.observation_window.opened_at == EXEC_TIME

    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=120_000.0,
        incremental_gross_margin=48_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=4,
        evaluation_method=EvaluationMethod.DID,
    )

    outcome = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=MATURE_TIME)
    assert outcome.intervention.status is InterventionStatus.COMPLETED
    assert outcome.effect.evidence_level is EvidenceLevel.L3_DID_VALIDATED
    assert outcome.effect.can_claim_effect is True
    assert outcome.effect.can_claim_causal is True
    assert outcome.effect.incremental_gross_margin == 48_000.0
    assert outcome.audit_event_id

    # Label written back to the registry for ForecastOps exclusion (AC-05-05).
    label = registry.get(case.intervention_id)
    assert label is not None
    assert label.exclude_from_baseline is True
    assert label.evidence_level is EvidenceLevel.L3_DID_VALIDATED
    assert registry.intervened_windows("store-001") == [label]
    assert label.label_maturity_time == observing.observation_window.maturity_time


def test_close_completed_case_records_disposition_and_is_terminal() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_completed(workflow, case.intervention_id)
    completed = workflow.get(case.intervention_id)
    assert completed.status is InterventionStatus.COMPLETED
    # A matured-but-unclosed case is NOT terminal: it still awaits close/follow-up.
    assert completed.is_terminal is False

    closed = workflow.close_case(
        case.intervention_id,
        actor="ops-manager",
        disposition=CloseDisposition.KEEP,
        reason="positive causal effect; keep the change, no follow-up needed",
    )
    assert closed.status is InterventionStatus.CLOSED
    assert closed.is_terminal is True
    assert closed.close is not None
    assert closed.close.disposition is CloseDisposition.KEEP
    assert closed.close.has_follow_up is False
    # The effect recommendation is snapshotted onto the close record for audit.
    assert closed.close.recommendation == closed.effect.recommendation.value


def test_close_requires_reason_and_completed_state() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)

    # Cannot close a case that has not reached COMPLETED (rejects invalid state).
    with pytest.raises(InterventionError, match="cannot close"):
        workflow.close_case(
            case.intervention_id,
            actor="ops-manager",
            disposition=CloseDisposition.KEEP,
            reason="too early",
        )

    _drive_to_completed(workflow, case.intervention_id)

    # Closing is high-risk: a reason is mandatory.
    with pytest.raises(InterventionError, match="requires a reason"):
        workflow.close_case(
            case.intervention_id,
            actor="ops-manager",
            disposition=CloseDisposition.REVERT,
            reason="   ",
        )

    # A closed case cannot be closed again (CLOSED is terminal).
    workflow.close_case(
        case.intervention_id,
        actor="ops-manager",
        disposition=CloseDisposition.KEEP,
        reason="keep the change after positive matured effect",
    )
    with pytest.raises(InterventionError, match="cannot close"):
        workflow.close_case(
            case.intervention_id,
            actor="ops-manager",
            disposition=CloseDisposition.KEEP,
            reason="double close attempt",
        )


def test_close_with_follow_up_opens_linked_candidate_after_maturity() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_completed(workflow, case.intervention_id)
    original = workflow.get(case.intervention_id)

    closed = workflow.close_case(
        case.intervention_id,
        actor="ops-manager",
        disposition=CloseDisposition.ITERATE,
        reason="inconclusive channel mix; schedule a follow-up iteration",
        follow_up=True,
        follow_up_kind=InterventionKind.AD_CAMPAIGN,
    )
    assert closed.status is InterventionStatus.CLOSED
    assert closed.close.has_follow_up is True

    follow_up_id = closed.close.follow_up_intervention_id
    follow_up = workflow.get(follow_up_id)
    assert follow_up is not None
    # The follow-up is a fresh CANDIDATE for the same store, linked back and
    # scheduled after the original's observation window matures (no overlap).
    assert follow_up.status is InterventionStatus.CANDIDATE
    assert follow_up.store_id == original.store_id
    assert follow_up.kind is InterventionKind.AD_CAMPAIGN
    assert follow_up.trigger_ref == f"follow-up:{case.intervention_id}"
    assert follow_up.planned_start == original.observation_window.maturity_time


def test_conflict_blocks_approval_until_resolved() -> None:
    workflow, _ = _new_workflow()

    first = _open_case(workflow)
    _drive_to_approved(workflow, first.intervention_id)
    workflow.execute(first.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)

    # A second, overlapping intervention on the same store must surface a conflict.
    second = _open_case(workflow)
    workflow.check_eligibility(second.intervention_id, eligible=True, actor="supervisor-a")
    workflow.propose_action(
        second.intervention_id, action_spec={"campaign": "promo"}, actor="mkt-a"
    )
    conflicted = workflow.check_conflict(second.intervention_id, actor="mkt-a")
    assert conflicted.conflict is not None
    assert conflicted.conflict.has_conflict is True
    assert first.intervention_id in conflicted.conflict.conflicting_ids
    assert conflicted.conflict.blocks_approval is True

    # Approval is blocked while the conflict is unresolved.
    with pytest.raises(InterventionError, match="unresolved conflict"):
        workflow.submit_for_approval(second.intervention_id, actor="mkt-a")

    # Overriding requires an explicit resolution reason.
    with pytest.raises(InterventionError, match="resolution reason"):
        workflow.check_conflict(second.intervention_id, actor="mkt-a", allow_overlap=True)

    resolved = workflow.check_conflict(
        second.intervention_id,
        actor="ops-manager",
        allow_overlap=True,
        reason="staggered rollout accepted; treated as separate cohort",
    )
    assert resolved.conflict.resolved is True
    assert resolved.conflict.blocks_approval is False

    # Now approval can proceed.
    pending = workflow.submit_for_approval(second.intervention_id, actor="ops-manager")
    assert pending.status is InterventionStatus.PENDING_APPROVAL


def test_approval_and_execution_are_separated_and_guarded() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    workflow.check_eligibility(case.intervention_id, eligible=True, actor="supervisor-a")
    workflow.propose_action(case.intervention_id, action_spec={}, actor="pricing-a")
    workflow.check_conflict(case.intervention_id, actor="pricing-a")
    workflow.submit_for_approval(case.intervention_id, actor="pricing-a")

    # High-risk approval requires a reason (never optimistic).
    with pytest.raises(InterventionError, match="require a reason"):
        workflow.approve(case.intervention_id, actor="ops-manager", reason="")

    # Cannot execute before approval — execution is a separate, gated step.
    with pytest.raises(InterventionError, match="cannot execute"):
        workflow.execute(case.intervention_id, executor="ops-runner")

    workflow.approve(case.intervention_id, actor="ops-manager", reason="ok")
    observing = workflow.execute(case.intervention_id, executor="ops-runner")
    assert observing.status is InterventionStatus.OBSERVING


def test_observation_window_cannot_mature_before_execution() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    observing = workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    window = observing.observation_window
    assert window is not None
    # The maturity time is strictly after execution.
    assert window.maturity_time > window.opened_at
    assert window.is_mature(now=EXEC_TIME) is False
    assert window.is_mature(now=IMMATURE_TIME) is False
    assert window.is_mature(now=MATURE_TIME) is True


def test_immature_window_cannot_claim_effect() -> None:
    workflow, registry = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=90_000.0,
        incremental_gross_margin=30_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=3,
        evaluation_method=EvaluationMethod.DID,
    )

    outcome = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=IMMATURE_TIME)
    assert outcome.effect.evidence_level is EvidenceLevel.L0_ANECDOTAL
    assert outcome.effect.can_claim_effect is False
    assert outcome.effect.can_claim_causal is False
    # No effect figures are surfaced before maturity.
    assert outcome.effect.incremental_gross_margin == 0.0
    assert outcome.effect.recommendation is Recommendation.INCONCLUSIVE
    assert "observation_window_not_mature" in outcome.effect.limitations
    assert registry.get(case.intervention_id).can_claim_effect is False
    # KEY: an immature evaluate_effect must NOT advance the case to COMPLETED.
    # It must stay in EVALUATING so close_case cannot be called prematurely.
    assert outcome.intervention.status is InterventionStatus.EVALUATING


def test_immature_evaluate_then_close_is_rejected() -> None:
    """Regression: Codex2 review — immature evaluate_effect must not allow close.

    Reproduction sequence:
        1. Drive a case to OBSERVING with an outcome collected.
        2. Call evaluate_effect with now=IMMATURE_TIME (window not settled).
        3. Attempt close_case with KEEP.

    Before the fix evaluate_effect always advanced to COMPLETED even when
    observation_mature=False, which let close_case slip through to CLOSED.
    After the fix:
        - evaluate_effect with an immature window stays in EVALUATING (not COMPLETED);
        - a close_case attempt at that point raises InterventionError because the
          status check (requires COMPLETED) fails.
    """
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=50_000.0,
        incremental_gross_margin=20_000.0,
        has_control_group=False,
        pretrend_status=PretrendStatus.INCONCLUSIVE,
        treatment_store_count=1,
        control_store_count=0,
        evaluation_method=EvaluationMethod.BEFORE_AFTER,
    )

    # Immature evaluation: window has not settled.
    outcome = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=IMMATURE_TIME)
    assert outcome.effect.observation_mature is False
    # Must stay in EVALUATING — NOT COMPLETED.
    assert outcome.intervention.status is InterventionStatus.EVALUATING

    # close_case must be rejected because the status is EVALUATING, not COMPLETED.
    with pytest.raises(InterventionError, match="cannot close"):
        workflow.close_case(
            case.intervention_id,
            actor="ops-manager",
            disposition=CloseDisposition.KEEP,
            reason="attempted close on immature outcome",
        )


def test_close_defence_in_depth_rejects_immature_effect() -> None:
    """Defence-in-depth: close_case must guard effect.observation_mature even if
    the status check is somehow satisfied (e.g. via a future alternative code path).

    Simulated by creating a workflow state where the case is in COMPLETED but the
    effect has observation_mature=False — which cannot happen through the normal
    workflow after the primary fix, but we verify the guard independently.
    """
    from dataclasses import replace as dc_replace

    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_completed(workflow, case.intervention_id)
    completed = workflow.get(case.intervention_id)
    assert completed.status is InterventionStatus.COMPLETED

    # Fabricate an immature effect on an otherwise COMPLETED case to test the
    # defence-in-depth guard independently of the primary fix.
    assert completed.effect is not None
    immature_effect = dc_replace(completed.effect, observation_mature=False)
    tampered = dc_replace(completed, effect=immature_effect)
    workflow.repository.save(tampered)

    with pytest.raises(InterventionError, match="observation window has not matured"):
        workflow.close_case(
            case.intervention_id,
            actor="ops-manager",
            disposition=CloseDisposition.KEEP,
            reason="attempting close with fabricated immature effect",
        )


def test_immature_evaluate_then_mature_retry_reaches_completed() -> None:
    """Regression: Codex2 review — mature retry after immature evaluate must work.

    Full reproduction sequence from the task brief:
        1. Drive a case to OBSERVING with an outcome collected.
        2. Call evaluate_effect(now=IMMATURE_TIME) → EVALUATING, observation_mature=False.
        3. Call evaluate_effect(now=MATURE_TIME) → must succeed (NOT raise) and
           advance the case to COMPLETED so the operator can close it.

    Before the fix step 3 raised:
        InterventionError: cannot evaluate effect on intervention in status EVALUATING
    because _require_status only allowed OBSERVING.  After the fix EVALUATING is
    also accepted, making the mature-retry path reachable.
    """
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=50_000.0,
        incremental_gross_margin=20_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=5,
        control_store_count=5,
        evaluation_method=EvaluationMethod.DID,
    )

    # Step 2: immature first evaluate — case stays in EVALUATING.
    first = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=IMMATURE_TIME)
    assert first.effect.observation_mature is False
    assert first.intervention.status is InterventionStatus.EVALUATING

    # Step 3: mature retry — must NOT raise, must advance to COMPLETED.
    second = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=MATURE_TIME)
    assert second.effect.observation_mature is True
    assert second.intervention.status is InterventionStatus.COMPLETED

    # Verify the case can now be closed.
    closed = workflow.close_case(
        case.intervention_id,
        actor="ops-manager",
        disposition=CloseDisposition.KEEP,
        reason="positive effect confirmed after mature retry",
    )
    assert closed.status is InterventionStatus.CLOSED


def test_mature_without_control_is_before_after_not_causal() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=50_000.0,
        incremental_gross_margin=20_000.0,
        has_control_group=False,
        pretrend_status=PretrendStatus.INCONCLUSIVE,
        treatment_store_count=1,
        control_store_count=0,
        evaluation_method=EvaluationMethod.BEFORE_AFTER,
    )
    outcome = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=MATURE_TIME)
    assert outcome.effect.evidence_level is EvidenceLevel.L1_BEFORE_AFTER
    assert outcome.effect.can_claim_effect is True
    assert outcome.effect.can_claim_causal is False
    assert "no_control_group" in outcome.effect.limitations


@pytest.mark.parametrize("entrypoint", ["direct", "retry", "sweep", "sweep_retry"])
@pytest.mark.parametrize("control_store_count", [0, -1, 1])
@pytest.mark.parametrize("randomized", [False, True])
@pytest.mark.parametrize("replicated", [False, True])
def test_control_count_gates_evidence_across_evaluation_entrypoints(
    entrypoint: str, control_store_count: int, randomized: bool, replicated: bool
) -> None:
    workflow, registry = _new_workflow()
    writes = []
    workflow.label_hooks.append(writes.append)
    case = _open_case(workflow)
    iid = case.intervention_id
    _drive_to_approved(workflow, iid)
    workflow.execute(iid, executor="ops-runner", executed_at=EXEC_TIME)
    collected = workflow.collect_outcome(
        iid,
        actor="analyst-a",
        incremental_revenue=50_000.0,
        incremental_gross_margin=20_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=control_store_count,
        evaluation_method=EvaluationMethod.RCT if randomized else EvaluationMethod.DID,
        randomized=randomized,
        ad_spend=20_000.0,
    )
    if "retry" in entrypoint:
        first = workflow.evaluate_effect(iid, actor="analyst-a", now=IMMATURE_TIME)
        assert first.intervention.status is InterventionStatus.EVALUATING
        assert first.effect.evidence_level is EvidenceLevel.L0_ANECDOTAL
        assert not first.effect.can_claim_effect and not first.effect.can_claim_causal
        # Reuse an already stored outcome, not another collection/validation pass.
        workflow = InterventionWorkflow(
            repository=workflow.repository,
            audit_log=workflow.audit_log,
            label_hooks=workflow.label_hooks,
        )

    before_writes = len(writes)
    before_events = len(workflow.audit_log.list_events())
    if "sweep" in entrypoint:
        result = run_observation_sweep(
            workflow, job_id="count-gate", now=MATURE_TIME, auto_evaluate=True
        )
        assert result.evaluated_ids == (iid,)
        # The existing worker does not request replication promotion.
        promoted = False
    else:
        workflow.evaluate_effect(iid, actor="analyst-a", now=MATURE_TIME, replicated=replicated)
        promoted = replicated

    updated = workflow.get(iid)
    effect = updated.effect
    expected = EvidenceLevel.L1_BEFORE_AFTER
    if control_store_count > 0:
        expected = (
            EvidenceLevel.L5_POLICY_READY if promoted else
            EvidenceLevel.L4_RANDOMIZED if randomized else EvidenceLevel.L3_DID_VALIDATED
        )
    assert updated.status is InterventionStatus.COMPLETED
    assert updated.outcome == collected.outcome  # Never rewrite raw observations/flags.
    assert updated.outcome.to_dict()["control_store_count"] == control_store_count
    assert updated.outcome.has_control_group is True
    assert effect.evidence_level is expected
    assert effect.observation_mature and effect.can_claim_effect
    assert effect.can_claim_causal is (control_store_count > 0)
    assert effect.limitations == (() if control_store_count > 0 else ("empty_control_group",))
    assert effect.incremental_revenue == 50_000.0
    assert effect.incremental_gross_margin == 20_000.0
    assert effect.iromi == 1.0
    assert effect.recommendation is (
        Recommendation.CONTINUE if control_store_count > 0 else Recommendation.INCONCLUSIVE
    )
    assert effect.evaluation_method is collected.outcome.evaluation_method

    label = registry.get(iid)
    assert label == writes[-1]
    assert label.is_mature and label.exclude_from_baseline
    for field in ("evidence_level", "can_claim_effect", "can_claim_causal",
                  "incremental_revenue", "incremental_gross_margin", "iromi"):
        assert getattr(label, field) == getattr(effect, field)
    events = workflow.audit_log.list_events()
    assert len(writes) == before_writes + 1
    assert len(events) == before_events + 1
    event = next(e for e in events if e.action == "evaluate_effect" and e.outcome == "completed")
    assert event.metadata["evidence_level"] == expected.value
    assert event.metadata["can_claim_causal"] == effect.can_claim_causal
    assert event.metadata["can_claim_effect"] == effect.can_claim_effect
    assert event.metadata["recommendation"] == effect.recommendation.value
    assert event.metadata["observation_mature"] is True
    assert updated.history[-1].reason == f"evidence {expected.value}"

    repeat = run_observation_sweep(
        workflow, job_id="count-gate-repeat", now=MATURE_TIME, auto_evaluate=True
    )
    assert repeat.evaluated_ids == ()
    with pytest.raises(InterventionError):
        workflow.evaluate_effect(iid, actor="analyst-a", now=MATURE_TIME, replicated=True)
    assert len(writes) == before_writes + 1
    assert workflow.audit_log.list_events() == events


def test_pretrend_failure_caps_evidence_at_matched_descriptive() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=50_000.0,
        incremental_gross_margin=20_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.FAIL,
        treatment_store_count=1,
        control_store_count=4,
        evaluation_method=EvaluationMethod.DID,
    )
    outcome = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=MATURE_TIME)
    assert outcome.effect.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert outcome.effect.can_claim_causal is False
    assert "pretrend_fail" in outcome.effect.limitations


@pytest.mark.parametrize("mature", [False, True])
@pytest.mark.parametrize("has_control_group", [False, True])
@pytest.mark.parametrize("control_store_count", [-1, 0, 1])
@pytest.mark.parametrize("pretrend_status", list(PretrendStatus))
@pytest.mark.parametrize("randomized", [False, True])
@pytest.mark.parametrize("replicated", [False, True])
def test_evidence_level_table(
    mature: bool, has_control_group: bool, control_store_count: int,
    pretrend_status: PretrendStatus, randomized: bool, replicated: bool,
) -> None:
    outcome = InterventionOutcome(
        collected_at=EXEC_TIME,
        incremental_revenue=50_000.0,
        incremental_gross_margin=20_000.0,
        has_control_group=has_control_group,
        pretrend_status=pretrend_status,
        treatment_store_count=1,
        control_store_count=control_store_count,
        evaluation_method=EvaluationMethod.RCT if randomized else EvaluationMethod.DID,
        randomized=randomized,
    )
    valid_control = has_control_group and control_store_count > 0
    assert outcome.has_valid_control_group is valid_control
    if not mature:
        expected = EvidenceLevel.L0_ANECDOTAL
    elif not valid_control:
        expected = EvidenceLevel.L1_BEFORE_AFTER
    elif pretrend_status is not PretrendStatus.PASS:
        expected = EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    elif replicated:
        expected = EvidenceLevel.L5_POLICY_READY
    elif randomized:
        expected = EvidenceLevel.L4_RANDOMIZED
    else:
        expected = EvidenceLevel.L3_DID_VALIDATED
    assert resolve_evidence_level(mature=mature, outcome=outcome, replicated=replicated) is expected
    assert can_claim_effect(EvidenceLevel.L1_BEFORE_AFTER) is True
    assert can_claim_causal(EvidenceLevel.L2_MATCHED_DESCRIPTIVE) is False
    assert can_claim_causal(EvidenceLevel.L3_DID_VALIDATED) is True


@pytest.mark.parametrize("retry", [False, True])
def test_observation_sweep_matures_and_auto_evaluates(retry: bool) -> None:
    workflow, registry = _new_workflow()

    mature_case = _open_case(workflow, store_id="store-mature")
    _drive_to_approved(workflow, mature_case.intervention_id)
    workflow.execute(mature_case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        mature_case.intervention_id,
        actor="analyst-a",
        incremental_revenue=80_000.0,
        incremental_gross_margin=32_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=4,
        evaluation_method=EvaluationMethod.DID,
    )

    # Executed only just before the sweep, so its window is still open.
    pending_case = _open_case(workflow, store_id="store-pending")
    _drive_to_approved(workflow, pending_case.intervention_id)
    workflow.execute(pending_case.intervention_id, executor="ops-runner", executed_at=MATURE_TIME)

    missing = _open_case(workflow, store_id="store-missing").intervention_id
    _drive_to_approved(workflow, missing)
    workflow.execute(missing, executor="ops-runner", executed_at=EXEC_TIME)

    iid = mature_case.intervention_id
    if retry:
        first = workflow.evaluate_effect(iid, actor="analyst-a", now=IMMATURE_TIME)
        assert first.intervention.status is InterventionStatus.EVALUATING
        initial_label = registry.get(iid)
        assert initial_label is not None and not initial_label.is_mature

    before = workflow.audit_log.list_events()
    early = run_observation_sweep(workflow, job_id="early", now=IMMATURE_TIME, auto_evaluate=True)
    assert early.evaluated_ids == ()
    preview = run_observation_sweep(workflow, job_id="preview", now=MATURE_TIME)
    assert iid in preview.matured_ids
    assert iid in early.pending_ids
    assert preview.evaluated_ids == ()
    assert workflow.audit_log.list_events() == before

    result = run_observation_sweep(workflow, job_id="sweep-1", now=MATURE_TIME, auto_evaluate=True)
    assert set(result.matured_ids) == {iid, missing}
    assert result.pending_ids == (pending_case.intervention_id,)
    assert result.evaluated_ids == (iid,)
    assert workflow.get(missing).status is InterventionStatus.OBSERVING
    assert registry.get(missing) is None
    label = registry.get(iid)
    assert label is not None and label.is_mature
    assert workflow.get(iid).status is InterventionStatus.COMPLETED
    after = workflow.audit_log.list_events()
    assert len(after) == len(before) + 1
    assert any(
        event.resource == f"intervention/{iid}"
        and event.action == "evaluate_effect"
        and event.outcome == "completed"
        for event in after
    )

    repeat = run_observation_sweep(workflow, job_id="repeat", now=MATURE_TIME, auto_evaluate=True)
    assert repeat.evaluated_ids == ()
    assert iid not in repeat.matured_ids
    assert workflow.audit_log.list_events() == after


def test_observation_sweep_mature_retry_preserves_no_control_guardrail() -> None:
    workflow, registry = _new_workflow()
    case = _open_case(workflow, store_id="store-no-ctrl")
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=50_000.0,
        incremental_gross_margin=20_000.0,
        has_control_group=False,
        pretrend_status=PretrendStatus.INCONCLUSIVE,
        treatment_store_count=1,
        control_store_count=0,
        evaluation_method=EvaluationMethod.BEFORE_AFTER,
    )

    first = workflow.evaluate_effect(case.intervention_id, actor="analyst-a", now=IMMATURE_TIME)
    assert first.intervention.status is InterventionStatus.EVALUATING
    assert first.effect.evidence_level is EvidenceLevel.L0_ANECDOTAL
    assert first.effect.can_claim_effect is False
    assert first.effect.can_claim_causal is False

    result = run_observation_sweep(
        workflow, job_id="sweep-no-ctrl", now=MATURE_TIME, auto_evaluate=True
    )
    assert case.intervention_id in result.matured_ids
    assert result.evaluated_ids == (case.intervention_id,)

    updated = workflow.get(case.intervention_id)
    assert updated.status is InterventionStatus.COMPLETED
    assert updated.effect is not None
    assert updated.effect.evidence_level is EvidenceLevel.L1_BEFORE_AFTER
    assert updated.effect.can_claim_effect is True
    assert updated.effect.can_claim_causal is False
    assert "no_control_group" in updated.effect.limitations

    label = registry.get(case.intervention_id)
    assert label is not None
    assert label.is_mature is True
    assert label.evidence_level is EvidenceLevel.L1_BEFORE_AFTER
    assert label.can_claim_effect is True
    assert label.can_claim_causal is False


@pytest.mark.parametrize("control_store_count", [None, 0, -1, 4])
@pytest.mark.parametrize("promoted", [False, True])
def test_api_drives_full_lifecycle_with_conflict_and_label(
    control_store_count: int | None, promoted: bool
) -> None:
    omit_count = control_store_count is None
    control_store_count = control_store_count or 0
    app = create_app()
    client = TestClient(app, headers=INTERVENTION_HEADERS)

    create = client.post(
        "/interventions",
        json={
            "store_id": "store-api-1",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-api",
            "expected_outcome": "recover GM",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "supervisor-a",
        },
        headers={"x-correlation-id": "corr-iv-1", "Idempotency-Key": "iv-idem-1"},
    )
    assert create.status_code == 201
    body = create.json()
    assert body["created"] is True
    assert body["status"] == "CANDIDATE"
    iid = body["intervention_id"]

    # Idempotent replay returns the same case without creating a new one.
    replay = client.post(
        "/interventions",
        json={
            "store_id": "store-api-1",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-api",
            "expected_outcome": "recover GM",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "supervisor-a",
        },
        headers={"Idempotency-Key": "iv-idem-1"},
    )
    assert replay.json()["created"] is False
    assert replay.json()["intervention_id"] == iid

    conflict = client.post(
        "/interventions",
        json={
            "store_id": "store-api-1",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "different-alert",
            "expected_outcome": "recover GM",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "supervisor-a",
        },
        headers={"Idempotency-Key": "iv-idem-1"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    client.post(f"/interventions/{iid}/eligibility", json={"eligible": True, "actor": "s"})
    client.post(f"/interventions/{iid}/action", json={"action_spec": {"pct": -5}, "actor": "p"})
    client.post(f"/interventions/{iid}/conflict-check", json={"actor": "p"})

    # Approval without a reason is rejected (high risk).
    no_reason = client.post(f"/interventions/{iid}/submit", json={"actor": "p"})
    assert no_reason.status_code == 200
    bad = client.post(
        f"/interventions/{iid}/approve", json={"action": "APPROVE", "actor": "m", "reason": ""}
    )
    assert bad.status_code == 422

    # Cannot execute before approval.
    early = client.post(f"/interventions/{iid}/execute", json={"executor": "r"})
    assert early.status_code == 422

    corr = {"x-correlation-id": "corr-iv-1"}
    approve = client.post(
        f"/interventions/{iid}/approve",
        json={"action": "APPROVE", "actor": "m", "reason": "approved"},
        headers=corr,
    )
    assert approve.status_code == 200
    assert approve.json()["status"] == "APPROVED"

    execute = client.post(
        f"/interventions/{iid}/execute",
        json={"executor": "r", "executed_at": EXEC_TIME.isoformat()},
        headers=corr,
    )
    assert execute.status_code == 200
    assert execute.json()["status"] == "OBSERVING"

    client.post(
        f"/interventions/{iid}/outcomes",
        json={
            "actor": "a",
            "incremental_revenue": 100_000,
            "incremental_gross_margin": 40_000,
            "has_control_group": True,
            "pretrend_status": "PASS",
            "treatment_store_count": 1,
            **({} if omit_count else {"control_store_count": control_store_count}),
            "evaluation_method": "RCT" if promoted else "DID",
            "randomized": promoted,
        },
    )
    evaluate = client.post(
        f"/interventions/{iid}/evaluate",
        json={"actor": "a", "now": MATURE_TIME.isoformat(), "replicated": promoted},
        headers={"x-correlation-id": "corr-iv-1"},
    )
    assert evaluate.status_code == 200
    eff = evaluate.json()
    assert eff["status"] == "COMPLETED"
    expected = "L1" if control_store_count <= 0 else "L5" if promoted else "L3"
    assert eff["effect"]["evidence_level"] == expected
    assert eff["effect"]["can_claim_causal"] is (control_store_count > 0)
    assert eff["effect"]["limitations"] == ([] if control_store_count > 0 else ["empty_control_group"])
    assert eff["effect"]["can_claim_effect"] is True
    assert eff["effect"]["incremental_gross_margin"] == 40_000
    assert eff["effect"]["recommendation"] == ("CONTINUE" if control_store_count > 0 else "INCONCLUSIVE")
    assert eff["intervention"]["outcome"]["control_store_count"] == control_store_count
    assert eff["intervention"]["outcome"]["has_control_group"] is True

    label = client.get(f"/interventions/{iid}/label")
    assert label.status_code == 200
    assert label.json()["exclude_from_baseline"] is True
    assert label.json()["evidence_level"] == expected
    assert label.json()["can_claim_causal"] is (control_store_count > 0)
    event = next(e for e in app.state.audit_log.list_events(correlation_id="corr-iv-1")
                 if e.resource == f"intervention/{iid}" and e.action == "evaluate_effect")
    assert event.metadata["evidence_level"] == expected
    assert event.metadata["can_claim_causal"] is (control_store_count > 0)

    actions = {
        e.action
        for e in app.state.audit_log.list_events(correlation_id="corr-iv-1")
        if e.resource == f"intervention/{iid}"
    }
    assert {"create", "approve", "execute", "evaluate_effect"} <= actions
    _assert_public_audit_read_withholds_unscoped(client, "corr-iv-1", iid)


def test_api_conflict_blocks_submit() -> None:
    client = TestClient(create_app(), headers=INTERVENTION_HEADERS)

    def _create() -> str:
        resp = client.post(
            "/interventions",
            json={
                "store_id": "store-api-2",
                "kind": "AD_CAMPAIGN",
                "expected_outcome": "lift",
                "planned_start": START.isoformat(),
                "planned_end": END.isoformat(),
                "created_by": "s",
            },
        )
        return resp.json()["intervention_id"]

    first = _create()
    for path, payload in (
        ("eligibility", {"eligible": True, "actor": "s"}),
        ("action", {"action_spec": {}, "actor": "p"}),
        ("conflict-check", {"actor": "p"}),
        ("submit", {"actor": "p"}),
        ("approve", {"action": "APPROVE", "actor": "m", "reason": "ok"}),
        ("execute", {"executor": "r", "executed_at": EXEC_TIME.isoformat()}),
    ):
        assert client.post(f"/interventions/{first}/{path}", json=payload).status_code == 200

    second = _create()
    client.post(f"/interventions/{second}/eligibility", json={"eligible": True, "actor": "s"})
    client.post(f"/interventions/{second}/action", json={"action_spec": {}, "actor": "p"})
    conflict = client.post(f"/interventions/{second}/conflict-check", json={"actor": "p"})
    assert conflict.json()["conflict"]["has_conflict"] is True

    blocked = client.post(f"/interventions/{second}/submit", json={"actor": "p"})
    assert blocked.status_code == 422


def test_api_close_case_with_follow_up_and_audit() -> None:
    app = create_app()
    client = TestClient(app, headers=INTERVENTION_HEADERS)
    corr = {"x-correlation-id": "corr-iv-close"}

    create = client.post(
        "/interventions",
        json={
            "store_id": "store-api-close",
            "kind": "PRICE_CHANGE",
            "expected_outcome": "recover GM",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "s",
        },
        headers=corr,
    )
    iid = create.json()["intervention_id"]
    for path, payload in (
        ("eligibility", {"eligible": True, "actor": "s"}),
        ("action", {"action_spec": {"pct": -5}, "actor": "p"}),
        ("conflict-check", {"actor": "p"}),
        ("submit", {"actor": "p"}),
        ("approve", {"action": "APPROVE", "actor": "m", "reason": "ok"}),
        ("execute", {"executor": "r", "executed_at": EXEC_TIME.isoformat()}),
        (
            "outcomes",
            {
                "actor": "a",
                "incremental_revenue": 100_000,
                "incremental_gross_margin": 40_000,
                "has_control_group": True,
                "pretrend_status": "PASS",
                "treatment_store_count": 1,
                "control_store_count": 4,
                "evaluation_method": "DID",
            },
        ),
    ):
        assert (
            client.post(f"/interventions/{iid}/{path}", json=payload, headers=corr).status_code
            == 200
        )
    assert (
        client.post(
            f"/interventions/{iid}/evaluate",
            json={"actor": "a", "now": MATURE_TIME.isoformat()},
            headers=corr,
        ).status_code
        == 200
    )

    # Closing requires a valid disposition; an unknown one is a domain 422.
    bad = client.post(
        f"/interventions/{iid}/close",
        json={"actor": "m", "disposition": "NOT_A_DISPOSITION", "reason": "x"},
    )
    assert bad.status_code == 422

    close = client.post(
        f"/interventions/{iid}/close",
        json={
            "actor": "ops-manager",
            "disposition": "ITERATE",
            "reason": "iterate with a follow-up campaign after positive matured effect",
            "follow_up": True,
        },
        headers=corr,
    )
    assert close.status_code == 200
    closed = close.json()
    assert closed["status"] == "CLOSED"
    assert closed["close"]["disposition"] == "ITERATE"
    follow_up_id = closed["close"]["follow_up_intervention_id"]
    assert follow_up_id

    follow_up = client.get(f"/interventions/{follow_up_id}")
    assert follow_up.status_code == 200
    assert follow_up.json()["status"] == "CANDIDATE"
    assert follow_up.json()["trigger_ref"] == f"follow-up:{iid}"

    actions = {
        e.action
        for e in app.state.audit_log.list_events(correlation_id="corr-iv-close")
        if e.resource == f"intervention/{iid}"
    }
    assert "close" in actions
    _assert_public_audit_read_withholds_unscoped(client, "corr-iv-close", iid)


def test_assignment_lifecycle_and_audit() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    assert case.assigned_to is None
    assert case.version == 1

    assigned = workflow.assign_case(
        case.intervention_id,
        assignee="operator-jane",
        actor="supervisor-a",
        role="STORE_OPERATOR",
    )
    assert assigned.assigned_to == "operator-jane"
    assert assigned.assigned_by == "supervisor-a"
    assert assigned.assignment_role == "STORE_OPERATOR"
    assert assigned.assigned_at is not None
    assert assigned.version == 2

    unassigned = workflow.unassign_case(case.intervention_id, actor="supervisor-a")
    assert unassigned.assigned_to is None
    assert unassigned.version == 3

    # Close the case and verify terminal case cannot be assigned
    _drive_to_completed(workflow, case.intervention_id)
    workflow.close_case(
        case.intervention_id,
        actor="ops-manager",
        disposition=CloseDisposition.KEEP,
        reason="done",
    )
    terminal = workflow.get(case.intervention_id)
    assert terminal.is_terminal is True
    with pytest.raises(InterventionError, match="cannot assign terminal intervention"):
        workflow.assign_case(
            case.intervention_id, assignee="op-x", actor="supervisor-a"
        )


def test_stale_update_concurrency_conflict_detected() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)

    # Attempt assignment with expected_version mismatch
    with pytest.raises(InterventionError, match="stale update: expected version 99"):
        workflow.assign_case(
            case.intervention_id,
            assignee="op-y",
            actor="supervisor-a",
            expected_version=99,
        )


def test_api_assignment_rbac_and_inbox_deep_link_filtering() -> None:
    client = TestClient(create_app(), headers=INTERVENTION_HEADERS)

    create = client.post(
        "/interventions",
        json={
            "store_id": "store-assign-1",
            "kind": "PRICE_CHANGE",
            "expected_outcome": "recover margin",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "supervisor-a",
        },
    )
    iid = create.json()["intervention_id"]

    # Negative RBAC check: unauthorized caller (without required permission) is rejected with HTTP 403
    unauth_client = TestClient(create_app(), headers=auth_headers(Role.AUDITOR))
    forbidden_assign = unauth_client.post(
        f"/interventions/{iid}/assign",
        json={"assignee": "op-hero", "actor": "supervisor-a"},
    )
    assert forbidden_assign.status_code == 403

    forbidden_unassign = unauth_client.post(
        f"/interventions/{iid}/unassign",
        json={"actor": "supervisor-a"},
    )
    assert forbidden_unassign.status_code == 403

    # Assign case
    assign = client.post(
        f"/interventions/{iid}/assign",
        json={
            "assignee": "op-hero",
            "actor": "supervisor-a",
            "role": "OPERATOR",
            "expected_version": 1,
        },
    )
    assert assign.status_code == 200
    res = assign.json()
    assert res["assigned_to"] == "op-hero"
    assert res["version"] == 2

    # Stale assignment attempt (expected_version mismatch) returns HTTP 409
    stale = client.post(
        f"/interventions/{iid}/assign",
        json={
            "assignee": "op-another",
            "actor": "supervisor-a",
            "expected_version": 1,
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "STALE_UPDATE_CONFLICT"

    # Deep-linkable inbox filtering query
    inbox = client.get(
        "/interventions",
        params={"assigned_to": "op-hero", "store_id": "store-assign-1", "kind": "PRICE_CHANGE"},
    )
    assert inbox.status_code == 200
    items = inbox.json()["items"]
    assert len(items) == 1
    assert items[0]["intervention_id"] == iid

    # Invalid query parameters return HTTP 422 instead of 500
    bad_status = client.get("/interventions", params={"status": "NOT_A_STATUS"})
    assert bad_status.status_code == 422

    bad_kind = client.get("/interventions", params={"kind": "NOT_A_KIND"})
    assert bad_kind.status_code == 422

    # Unassign case
    unassign = client.post(
        f"/interventions/{iid}/unassign",
        json={"actor": "supervisor-a", "expected_version": 2},
    )
    assert unassign.status_code == 200
    assert unassign.json()["assigned_to"] is None


def test_recommendation_vocabulary_includes_adjust_and_distinguishes_others() -> None:
    """ODP-FR-INTV-006: Canonical vocabulary distinguishes ADJUST from CONTINUE, STOP, SCALE, CHANGE_CHANNEL."""
    assert Recommendation.ADJUST == "ADJUST"
    assert Recommendation.CONTINUE == "CONTINUE"
    assert Recommendation.STOP == "STOP"
    assert Recommendation.SCALE == "SCALE"
    assert Recommendation.CHANGE_CHANNEL == "CHANGE_CHANNEL"
    assert Recommendation.INCONCLUSIVE == "INCONCLUSIVE"
    all_recs = {r.value for r in Recommendation}
    assert len(all_recs) == 6
    assert "ADJUST" in all_recs
    assert callable(InterventionWorkflow.rollback)
    assert callable(InterventionWorkflow.stop)
    assert callable(InterventionWorkflow.adjust_case)


def test_adjust_case_workflow_lineage_and_recreate(monkeypatch) -> None:
    """ODP-FR-INTV-006: Stop-plus-recreate replacement with durable lineage & audit."""
    from modules.intervention.domain import lifecycle

    repo = InMemoryInterventionRepository()
    workflow = InterventionWorkflow(repository=repo)

    # 1. Drive initial intervention to OBSERVING
    case = workflow.open_case(
        store_id="store-adj-1",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="alert-price-001",
        expected_outcome="increase gross margin by 5%",
        planned_start=START,
        planned_end=END,
        created_by="ops-mgr-a",
        action_spec={"price_change_pct": -5, "rollback_plan": "revert to standard price"},
    )
    _drive_to_approved(workflow, case.intervention_id)
    case = workflow.execute(case.intervention_id, executor="field-op-1",
        executed_at=EXEC_TIME - timedelta(days=10))
    assert case.status is InterventionStatus.OBSERVING

    # 2. Adjust active intervention. It stops before the replacement executes,
    # so the two treatments do not share a day.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "datetime", _clock(EXEC_TIME - timedelta(hours=1)))
        adj_outcome = workflow.adjust_case(
            case.intervention_id,
            actor="pricing-lead-1",
            reason="deepen discount to 8% due to local competitor promo",
            action_spec={"price_change_pct": -8},
            rollback_plan="restore baseline tier",
            expected_version=case.version,
        )

    assert isinstance(adj_outcome, AdjustmentOutcome)
    # Predecessor verification
    stopped_orig = adj_outcome.original
    assert stopped_orig.status is InterventionStatus.STOPPED
    assert stopped_orig.is_terminal is True
    assert stopped_orig.replacement_id == adj_outcome.replacement.intervention_id
    assert isinstance(stopped_orig.adjustment, AdjustmentRecord)
    assert stopped_orig.adjustment.predecessor_id == case.intervention_id
    assert stopped_orig.adjustment.replacement_id == adj_outcome.replacement.intervention_id
    assert stopped_orig.adjustment.actor == "pricing-lead-1"
    assert stopped_orig.adjustment.reason == "deepen discount to 8% due to local competitor promo"
    assert stopped_orig.adjustment.rollback_plan == "restore baseline tier"
    assert stopped_orig.adjustment.policy_version == stopped_orig.policy_version

    # Replacement verification
    repl = adj_outcome.replacement
    assert repl.status is InterventionStatus.CANDIDATE
    assert repl.is_terminal is False
    assert repl.predecessor_id == case.intervention_id
    assert repl.trigger_ref == f"adjust:{case.intervention_id}"
    assert repl.store_id == "store-adj-1"
    assert repl.kind is InterventionKind.PRICE_CHANGE
    assert repl.action_spec["price_change_pct"] == -8
    assert repl.action_spec["rollback_plan"] == "restore baseline tier"
    assert repl.adjustment is not None
    assert repl.adjustment.predecessor_id == case.intervention_id
    assert repl.adjustment.replacement_id == repl.intervention_id

    # Audit records verification
    events = workflow.audit_log.list_events()
    adjust_events = [e for e in events if e.action == "adjust"]
    assert len(adjust_events) == 1
    assert adjust_events[0].resource == f"intervention/{case.intervention_id}"
    assert adjust_events[0].metadata["replacement_id"] == repl.intervention_id

    create_events = [
        e for e in events if e.action == "create" and e.resource == f"intervention/{repl.intervention_id}"
    ]
    assert len(create_events) == 1
    assert create_events[0].metadata["predecessor_id"] == case.intervention_id

    # 3. Complete lifecycle on replacement case
    repl = workflow.check_eligibility(repl.intervention_id, eligible=True, actor="ops-mgr-a")
    repl = workflow.propose_action(
        repl.intervention_id,
        actor="ops-mgr-a",
        action_spec={"price_change_pct": -8, "rollback_plan": "restore baseline tier"},
    )
    repl = workflow.check_conflict(repl.intervention_id, actor="ops-mgr-a")
    repl = workflow.submit_for_approval(repl.intervention_id, actor="ops-mgr-a")
    repl = workflow.approve(repl.intervention_id, actor="regional-sup-1", reason="approved replacement")
    repl = workflow.execute(repl.intervention_id, executor="field-op-1", executed_at=EXEC_TIME)
    repl = workflow.collect_outcome(
        repl.intervention_id,
        actor="measurer",
        incremental_revenue=15000.0,
        incremental_gross_margin=6000.0,
        treatment_store_count=1,
        control_store_count=4,
        evaluation_method=EvaluationMethod.SYNTHETIC_CONTROL,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
    )
    eval_outcome = workflow.evaluate_effect(repl.intervention_id, actor="measurer", now=MATURE_TIME)
    assert eval_outcome.effect.recommendation is Recommendation.CONTINUE
    closed = workflow.close_case(
        repl.intervention_id,
        actor="ops-mgr-a",
        disposition=CloseDisposition.KEEP,
        reason="adjustment successfully completed and measured",
    )
    assert closed.status is InterventionStatus.CLOSED


def test_adjust_terminal_interventions_rejected() -> None:
    """ODP-FR-INTV-006: Adjusting terminal interventions (STOPPED, ROLLED_BACK, CLOSED, REJECTED, INELIGIBLE) is rejected."""
    repo = InMemoryInterventionRepository()
    workflow = InterventionWorkflow(repository=repo)

    # 1. STOPPED case
    case = workflow.open_case(
        store_id="s1",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="t1",
        expected_outcome="outcome",
        planned_start=START,
        planned_end=END,
        created_by="ops",
    )
    _drive_to_approved(workflow, case.intervention_id)
    stopped = workflow.stop(case.intervention_id, actor="ops", reason="cancel")
    assert stopped.status is InterventionStatus.STOPPED

    with pytest.raises(InterventionError, match="cannot adjust on intervention in status STOPPED"):
        workflow.adjust_case(stopped.intervention_id, actor="ops", reason="try adjust")

    # 2. ROLLED_BACK case
    case2 = workflow.open_case(
        store_id="s2",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="t2",
        expected_outcome="outcome",
        planned_start=START,
        planned_end=END,
        created_by="ops",
    )
    _drive_to_approved(workflow, case2.intervention_id)
    case2 = workflow.execute(case2.intervention_id, executor="op", executed_at=EXEC_TIME)
    rb = workflow.rollback(case2.intervention_id, actor="ops", reason="adverse")
    assert rb.status is InterventionStatus.ROLLED_BACK

    with pytest.raises(InterventionError, match="cannot adjust on intervention in status ROLLED_BACK"):
        workflow.adjust_case(rb.intervention_id, actor="ops", reason="try adjust")

    # 3. REJECTED case
    case3 = workflow.open_case(
        store_id="s3",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="t3",
        expected_outcome="outcome",
        planned_start=START,
        planned_end=END,
        created_by="ops",
    )
    workflow.check_eligibility(case3.intervention_id, eligible=True, actor="ops")
    workflow.propose_action(case3.intervention_id, action_spec={"pct": -5}, actor="ops")
    workflow.check_conflict(case3.intervention_id, actor="ops")
    workflow.submit_for_approval(case3.intervention_id, actor="ops")
    rejected = workflow.reject(case3.intervention_id, actor="sup", reason="bad")
    assert rejected.status is InterventionStatus.REJECTED

    with pytest.raises(InterventionError, match="cannot adjust on intervention in status REJECTED"):
        workflow.adjust_case(rejected.intervention_id, actor="ops", reason="try adjust")


def test_adjust_stale_version_and_empty_reason_rejected() -> None:
    """ODP-FR-INTV-006: Stale version mismatch and empty reasons are rejected."""
    repo = InMemoryInterventionRepository()
    workflow = InterventionWorkflow(repository=repo)
    case = workflow.open_case(
        store_id="s1",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="t1",
        expected_outcome="outcome",
        planned_start=START,
        planned_end=END,
        created_by="ops",
    )

    _drive_to_approved(workflow, case.intervention_id)
    approved = workflow.get(case.intervention_id)

    # Stale version check
    with pytest.raises(InterventionError, match=f"stale update: expected version 99, current is {approved.version}"):
        workflow.adjust_case(
            case.intervention_id,
            actor="ops",
            reason="valid reason",
            expected_version=99,
        )

    # Empty reason check
    with pytest.raises(InterventionError, match="adjusting an intervention requires a reason"):
        workflow.adjust_case(
            case.intervention_id,
            actor="ops",
            reason="   ",
        )


def test_stop_and_rollback_workflow_and_validation() -> None:
    """ODP-FR-INTV-006: Direct stop and rollback operations transition to terminal status."""
    repo = InMemoryInterventionRepository()
    workflow = InterventionWorkflow(repository=repo)

    case = workflow.open_case(
        store_id="s1",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="t1",
        expected_outcome="outcome",
        planned_start=START,
        planned_end=END,
        created_by="ops",
    )
    # Stop from CANDIDATE is disallowed (requires APPROVED, EXECUTING, OBSERVING)
    with pytest.raises(InterventionError, match="cannot stop on intervention in status CANDIDATE"):
        workflow.stop(case.intervention_id, actor="ops", reason="too early")

    # Stop requires reason
    _drive_to_approved(workflow, case.intervention_id)
    with pytest.raises(InterventionError, match="stop requires a reason"):
        workflow.stop(case.intervention_id, actor="ops", reason="")

    stopped = workflow.stop(case.intervention_id, actor="ops", reason="campaign cancelled")
    assert stopped.status is InterventionStatus.STOPPED


def test_api_adjust_production_entry_success_and_rejections() -> None:
    """ODP-FR-INTV-006: API endpoint POST /interventions/{id}/adjust handles RBAC, lineage, idempotency, and rejections."""
    app = create_app()
    client = TestClient(app, headers=INTERVENTION_HEADERS)

    # 1. Create and drive intervention to EXECUTING
    created = client.post(
        "/interventions",
        json={
            "store_id": "store-api-adj-1",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-100",
            "expected_outcome": "boost revenue",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
            "action_spec": {"price_change_pct": -5, "rollback_plan": "revert"},
        },
    )
    assert created.status_code == 201
    iid = created.json()["intervention_id"]

    client.post(f"/interventions/{iid}/eligibility", json={"eligible": True, "actor": "ops-hero"})
    client.post(f"/interventions/{iid}/action", json={"action_spec": {"price_change_pct": -5}, "actor": "ops-hero"})
    client.post(f"/interventions/{iid}/conflict-check", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid}/submit", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid}/approve", json={"action": "APPROVE", "actor": "sup-hero", "reason": "approved"})
    client.post(f"/interventions/{iid}/execute", json={"executor": "field-op", "executed_at": EXEC_TIME.isoformat()})

    # 2. RBAC check: AUDITOR cannot adjust (HTTP 403)
    auditor_client = TestClient(app, headers=auth_headers(Role.AUDITOR))
    unauth_adj = auditor_client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "auditor-1",
            "reason": "try unauthorized adjust",
        },
    )
    assert unauth_adj.status_code == 403

    # A regional supervisor may execute an intervention but may not create the
    # replacement that Adjust opens. The route must reject this combination
    # before the workflow writes lineage or lifecycle audit events.
    regional_client = TestClient(
        app,
        headers=auth_headers(Role.REGIONAL_SUPERVISOR, subject="regional-only"),
    )
    lifecycle_events_before = [
        event
        for event in app.state.audit_log.list_events()
        if event.event_type == "intervention.lifecycle.v1"
        and event.resource == f"intervention/{iid}"
        and event.action == "adjust"
    ]
    regional_adj = regional_client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "regional-only",
            "reason": "try adjust without create permission",
        },
    )
    assert regional_adj.status_code == 403
    unchanged = client.get(f"/interventions/{iid}")
    assert unchanged.status_code == 200
    assert unchanged.json()["status"] == "OBSERVING"
    assert unchanged.json()["replacement_id"] is None
    assert unchanged.json()["adjustment"] is None
    lifecycle_events_after = [
        event
        for event in app.state.audit_log.list_events()
        if event.event_type == "intervention.lifecycle.v1"
        and event.resource == f"intervention/{iid}"
        and event.action == "adjust"
    ]
    assert lifecycle_events_after == lifecycle_events_before

    # 3. Stale update rejection (HTTP 409)
    stale_adj = client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "ops-hero",
            "reason": "adjust pricing",
            "expected_version": 999,
        },
    )
    assert stale_adj.status_code == 409
    assert stale_adj.json()["detail"]["code"] == "STALE_UPDATE_CONFLICT"

    # 4. Missing reason rejection (HTTP 422)
    empty_reason = client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "ops-hero",
            "reason": "",
        },
    )
    assert empty_reason.status_code == 422

    # 5. Successful Adjust with Idempotency Key
    idem_key = "adj-idem-key-001"
    adj_res = client.post(
        f"/interventions/{iid}/adjust",
        headers={"Idempotency-Key": idem_key},
        json={
            "actor": "pricing-director",
            "reason": "strategic discount adjustment",
            "action_spec": {"price_change_pct": -12},
            "rollback_plan": "tier baseline restore",
        },
    )
    assert adj_res.status_code == 200
    adj_data = adj_res.json()
    assert adj_data["original_status"] == "STOPPED"
    assert adj_data["replacement_status"] == "CANDIDATE"
    repl_id = adj_data["replacement_intervention_id"]
    assert repl_id != iid

    # Verify original details
    assert adj_data["original"]["replacement_id"] == repl_id
    assert adj_data["original"]["adjustment"]["predecessor_id"] == iid
    assert adj_data["original"]["adjustment"]["replacement_id"] == repl_id
    assert adj_data["original"]["adjustment"]["reason"] == "strategic discount adjustment"

    # Verify replacement details
    assert adj_data["replacement"]["predecessor_id"] == iid
    assert adj_data["replacement"]["action_spec"]["price_change_pct"] == -12
    assert adj_data["replacement"]["action_spec"]["rollback_plan"] == "tier baseline restore"

    # 6. Idempotency replay check
    replay_res = client.post(
        f"/interventions/{iid}/adjust",
        headers={"Idempotency-Key": idem_key},
        json={
            "actor": "pricing-director",
            "reason": "strategic discount adjustment",
            "action_spec": {"price_change_pct": -12},
            "rollback_plan": "tier baseline restore",
        },
    )
    assert replay_res.status_code == 200
    assert replay_res.json()["replacement_intervention_id"] == repl_id

    # 7. Reject adjust on already STOPPED original (HTTP 422)
    terminal_adj = client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "pricing-director",
            "reason": "another adjust attempt",
        },
    )
    assert terminal_adj.status_code == 422
    assert "cannot adjust on intervention in status STOPPED" in terminal_adj.json()["detail"]

    # 8. Query replacement case from API
    repl_get = client.get(f"/interventions/{repl_id}")
    assert repl_get.status_code == 200
    assert repl_get.json()["predecessor_id"] == iid
    assert repl_get.json()["status"] == "CANDIDATE"


def test_api_stop_and_rollback_endpoints() -> None:
    """ODP-FR-INTV-006: API endpoints POST /interventions/{id}/stop and POST /interventions/{id}/rollback."""
    app = create_app()
    client = TestClient(app, headers=INTERVENTION_HEADERS)

    # 1. Stop endpoint test
    created1 = client.post(
        "/interventions",
        json={
            "store_id": "store-api-stop-1",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-201",
            "expected_outcome": "boost revenue",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )
    assert created1.status_code == 201
    iid1 = created1.json()["intervention_id"]
    client.post(f"/interventions/{iid1}/eligibility", json={"eligible": True, "actor": "ops-hero"})
    client.post(f"/interventions/{iid1}/action", json={"action_spec": {"price_change_pct": -5}, "actor": "ops-hero"})
    client.post(f"/interventions/{iid1}/conflict-check", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid1}/submit", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid1}/approve", json={"action": "APPROVE", "actor": "sup-hero", "reason": "approved"})

    # Unauthorized stop
    auditor_client = TestClient(app, headers=auth_headers(Role.AUDITOR))
    unauth_stop = auditor_client.post(f"/interventions/{iid1}/stop", json={"actor": "auditor", "reason": "stop"})
    assert unauth_stop.status_code == 403

    # Authorized stop
    stop_res = client.post(f"/interventions/{iid1}/stop", json={"actor": "ops-hero", "reason": "cancelled due to supply issue"})
    assert stop_res.status_code == 200
    assert stop_res.json()["status"] == "STOPPED"

    # 2. Rollback endpoint test
    created2 = client.post(
        "/interventions",
        json={
            "store_id": "store-api-rb-1",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-202",
            "expected_outcome": "boost revenue",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )
    assert created2.status_code == 201
    iid2 = created2.json()["intervention_id"]
    client.post(f"/interventions/{iid2}/eligibility", json={"eligible": True, "actor": "ops-hero"})
    client.post(f"/interventions/{iid2}/action", json={"action_spec": {"price_change_pct": -5}, "actor": "ops-hero"})
    client.post(f"/interventions/{iid2}/conflict-check", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid2}/submit", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid2}/approve", json={"action": "APPROVE", "actor": "sup-hero", "reason": "approved"})
    client.post(f"/interventions/{iid2}/execute", json={"executor": "field-op", "executed_at": EXEC_TIME.isoformat()})

    # Unauthorized rollback
    unauth_rb = auditor_client.post(f"/interventions/{iid2}/rollback", json={"actor": "auditor", "reason": "rollback"})
    assert unauth_rb.status_code == 403

    # Authorized rollback
    rb_res = client.post(f"/interventions/{iid2}/rollback", json={"actor": "ops-hero", "reason": "adverse price reaction observed"})
    assert rb_res.status_code == 200
    assert rb_res.json()["status"] == "ROLLED_BACK"


def test_durable_intervention_repository_persists_adjust_lineage(tmp_path: pytest.TempPathFactory) -> None:
    """ODP-FR-INTV-006: DurableInterventionRepository preserves predecessor_id, replacement_id, and adjustment records."""
    db_file = tmp_path / "durable_interventions.db"
    engine = SqliteEngine(db_file)
    _seed_store(engine, store_id="store-durable-1")
    store = SqliteDocumentStore(engine)
    repo = DurableInterventionRepository(store)

    workflow = InterventionWorkflow(repository=repo)
    case = workflow.open_case(
        store_id="store-durable-1",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="alert-durable-001",
        expected_outcome="improve margin",
        planned_start=START,
        planned_end=END,
        created_by="ops-mgr",
        action_spec={"price_change_pct": -5, "rollback_plan": "restore standard price"},
    )
    _drive_to_approved(workflow, case.intervention_id)
    case = workflow.execute(case.intervention_id, executor="op", executed_at=EXEC_TIME)

    adj_outcome = workflow.adjust_case(
        case.intervention_id,
        actor="ops-mgr",
        reason="durable adjustment test",
        action_spec={"price_change_pct": -7},
        rollback_plan="durable rollback plan",
    )

    # Re-instantiate repository over same database to ensure persistent durability
    fresh_engine = SqliteEngine(db_file)
    fresh_store = SqliteDocumentStore(fresh_engine)
    fresh_repo = DurableInterventionRepository(fresh_store)

    read_orig = fresh_repo.get(case.intervention_id)
    assert read_orig is not None
    assert read_orig.status is InterventionStatus.STOPPED
    assert read_orig.replacement_id == adj_outcome.replacement.intervention_id
    assert read_orig.adjustment is not None
    assert read_orig.adjustment.reason == "durable adjustment test"
    assert read_orig.adjustment.rollback_plan == "durable rollback plan"

    read_repl = fresh_repo.get(adj_outcome.replacement.intervention_id)
    assert read_repl is not None
    assert read_repl.status is InterventionStatus.CANDIDATE
    assert read_repl.predecessor_id == case.intervention_id
    assert read_repl.adjustment is not None
    assert read_repl.adjustment.reason == "durable adjustment test"

    store_cases = fresh_repo.list_by_store("store-durable-1")
    assert len(store_cases) == 2
    case_ids = {c.intervention_id for c in store_cases}
    assert case.intervention_id in case_ids
    assert adj_outcome.replacement.intervention_id in case_ids


def test_active_intervention_statuses_allowlist_definition() -> None:
    """ODP-FR-INTV-006: ACTIVE_INTERVENTION_STATUSES contains APPROVED, EXECUTING, OBSERVING only."""
    assert ACTIVE_INTERVENTION_STATUSES == frozenset(
        {
            InterventionStatus.APPROVED,
            InterventionStatus.EXECUTING,
            InterventionStatus.OBSERVING,
        }
    )
    # Ensure pre-activation, evaluation, completed, and terminal states are excluded
    non_active = {
        InterventionStatus.CANDIDATE,
        InterventionStatus.ELIGIBILITY_CHECKING,
        InterventionStatus.ELIGIBLE,
        InterventionStatus.INELIGIBLE,
        InterventionStatus.ACTION_PROPOSED,
        InterventionStatus.CONFLICT_CHECKING,
        InterventionStatus.PENDING_APPROVAL,
        InterventionStatus.REJECTED,
        InterventionStatus.EVALUATING,
        InterventionStatus.COMPLETED,
        InterventionStatus.CLOSED,
        InterventionStatus.STOPPED,
        InterventionStatus.ROLLED_BACK,
    }
    for status in non_active:
        assert status not in ACTIVE_INTERVENTION_STATUSES


def test_adjust_workflow_rejects_pre_activation_and_evaluation_states_without_lineage_or_audit() -> None:
    """ODP-FR-INTV-006: Adjust rejects CANDIDATE, ELIGIBLE, PENDING_APPROVAL, EVALUATING, COMPLETED, etc.
    and guarantees no replacement, no lineage, and no audit write on rejection.
    """
    repo = InMemoryInterventionRepository()
    workflow = InterventionWorkflow(repository=repo)

    # 1. CANDIDATE
    cand = workflow.open_case(
        store_id="s-cand",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="t-cand",
        expected_outcome="outcome",
        planned_start=START,
        planned_end=END,
        created_by="ops",
    )
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status CANDIDATE"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on candidate")

    # Assert no mutation
    assert workflow.get(cand.intervention_id).status is InterventionStatus.CANDIDATE
    assert workflow.get(cand.intervention_id).replacement_id is None
    assert workflow.get(cand.intervention_id).adjustment is None
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before

    # 2. ELIGIBLE
    workflow.check_eligibility(cand.intervention_id, eligible=True, actor="ops")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.ELIGIBLE
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status ELIGIBLE"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on eligible")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.ELIGIBLE
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before

    # 3. ACTION_PROPOSED
    workflow.propose_action(cand.intervention_id, action_spec={"pct": -5}, actor="ops")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.ACTION_PROPOSED
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status ACTION_PROPOSED"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on action proposed")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.ACTION_PROPOSED
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before

    # 4. CONFLICT_CHECKING
    workflow.check_conflict(cand.intervention_id, actor="ops")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.CONFLICT_CHECKING
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status CONFLICT_CHECKING"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on conflict checking")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.CONFLICT_CHECKING
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before

    # 5. PENDING_APPROVAL
    workflow.submit_for_approval(cand.intervention_id, actor="ops")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.PENDING_APPROVAL
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status PENDING_APPROVAL"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on pending approval")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.PENDING_APPROVAL
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before

    # 6. EVALUATING (immature evaluation)
    workflow.approve(cand.intervention_id, actor="sup", reason="approved")
    workflow.execute(cand.intervention_id, executor="runner", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        cand.intervention_id,
        actor="analyst",
        incremental_revenue=10000.0,
        incremental_gross_margin=4000.0,
        has_control_group=False,
        pretrend_status=PretrendStatus.INCONCLUSIVE,
        treatment_store_count=1,
        control_store_count=0,
        evaluation_method=EvaluationMethod.BEFORE_AFTER,
    )
    workflow.evaluate_effect(cand.intervention_id, actor="analyst", now=IMMATURE_TIME)
    assert workflow.get(cand.intervention_id).status is InterventionStatus.EVALUATING
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status EVALUATING"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on evaluating")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.EVALUATING
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before

    # 7. COMPLETED
    workflow.evaluate_effect(cand.intervention_id, actor="analyst", now=MATURE_TIME)
    assert workflow.get(cand.intervention_id).status is InterventionStatus.COMPLETED
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status COMPLETED"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on completed")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.COMPLETED
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before

    # 8. CLOSED
    workflow.close_case(
        cand.intervention_id,
        actor="ops-mgr",
        disposition=CloseDisposition.KEEP,
        reason="closed after completion",
    )
    assert workflow.get(cand.intervention_id).status is InterventionStatus.CLOSED
    events_before = len(workflow.audit_log.list_events())
    with pytest.raises(InterventionError, match="cannot adjust on intervention in status CLOSED"):
        workflow.adjust_case(cand.intervention_id, actor="ops", reason="try adjust on closed")
    assert workflow.get(cand.intervention_id).status is InterventionStatus.CLOSED
    assert len(workflow.list_all()) == 1
    assert len(workflow.audit_log.list_events()) == events_before


def test_adjust_workflow_allowed_active_states() -> None:
    """ODP-FR-INTV-006: Adjust succeeds from APPROVED, EXECUTING, and OBSERVING."""
    # Test APPROVED
    repo1 = InMemoryInterventionRepository()
    wf1 = InterventionWorkflow(repository=repo1)
    case1 = _open_case(wf1, store_id="s-appr")
    _drive_to_approved(wf1, case1.intervention_id)
    assert wf1.get(case1.intervention_id).status is InterventionStatus.APPROVED
    adj1 = wf1.adjust_case(case1.intervention_id, actor="ops", reason="adjust from approved")
    assert adj1.original.status is InterventionStatus.STOPPED
    assert adj1.replacement.status is InterventionStatus.CANDIDATE
    assert adj1.replacement.predecessor_id == case1.intervention_id

    # Test EXECUTING
    repo_exec = InMemoryInterventionRepository()
    wf_exec = InterventionWorkflow(repository=repo_exec)
    case_exec = _open_case(wf_exec, store_id="s-exec")
    _drive_to_approved(wf_exec, case_exec.intervention_id)
    approved_exec = wf_exec.get(case_exec.intervention_id)
    case_exec_inst = approved_exec.with_transition(
        to_status=InterventionStatus.EXECUTING,
        actor="ops",
        action="execute",
        reason="executing",
    )
    repo_exec.save(case_exec_inst)
    adj_exec = wf_exec.adjust_case(case_exec_inst.intervention_id, actor="ops", reason="adjust from executing")
    assert adj_exec.original.status is InterventionStatus.STOPPED
    assert adj_exec.replacement.status is InterventionStatus.CANDIDATE

    # Test OBSERVING
    repo2 = InMemoryInterventionRepository()
    wf2 = InterventionWorkflow(repository=repo2)
    case2 = _open_case(wf2, store_id="s-obs")
    _drive_to_approved(wf2, case2.intervention_id)
    wf2.execute(case2.intervention_id, executor="runner", executed_at=EXEC_TIME)
    assert wf2.get(case2.intervention_id).status is InterventionStatus.OBSERVING
    adj2 = wf2.adjust_case(case2.intervention_id, actor="ops", reason="adjust from observing")
    assert adj2.original.status is InterventionStatus.STOPPED
    assert adj2.replacement.status is InterventionStatus.CANDIDATE
    assert adj2.replacement.predecessor_id == case2.intervention_id


def test_api_adjust_production_entry_rejects_pre_activation_and_evaluation_states_without_lineage() -> None:
    """ODP-FR-INTV-006: API rejects adjusting non-active states (CANDIDATE, PENDING_APPROVAL, EVALUATING, COMPLETED)
    and verifies rejection leaves case unmodified without creating replacement lineage.
    """
    app = create_app()
    client = TestClient(app, headers=INTERVENTION_HEADERS)

    # 1. Create CANDIDATE intervention
    created = client.post(
        "/interventions",
        json={
            "store_id": "store-api-adj-reg",
            "kind": "PRICE_CHANGE",
            "expected_outcome": "boost margin",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )
    assert created.status_code == 201
    iid = created.json()["intervention_id"]

    # Attempt adjust on CANDIDATE
    cand_adj = client.post(
        f"/interventions/{iid}/adjust",
        json={"actor": "ops-hero", "reason": "adjust on candidate"},
    )
    assert cand_adj.status_code == 422
    assert "cannot adjust on intervention in status CANDIDATE" in cand_adj.json()["detail"]

    # Verify no replacement was created in list
    cases = client.get("/interventions", params={"store_id": "store-api-adj-reg"}).json()["items"]
    assert len(cases) == 1
    assert cases[0]["status"] == "CANDIDATE"
    assert cases[0]["replacement_id"] is None

    # Drive to PENDING_APPROVAL
    client.post(f"/interventions/{iid}/eligibility", json={"eligible": True, "actor": "ops-hero"})
    client.post(f"/interventions/{iid}/action", json={"action_spec": {"pct": -5}, "actor": "ops-hero"})
    client.post(f"/interventions/{iid}/conflict-check", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid}/submit", json={"actor": "ops-hero"})

    # Attempt adjust on PENDING_APPROVAL
    pending_adj = client.post(
        f"/interventions/{iid}/adjust",
        json={"actor": "ops-hero", "reason": "adjust on pending approval"},
    )
    assert pending_adj.status_code == 422
    assert "cannot adjust on intervention in status PENDING_APPROVAL" in pending_adj.json()["detail"]

    # Verify still only 1 case
    cases = client.get("/interventions", params={"store_id": "store-api-adj-reg"}).json()["items"]
    assert len(cases) == 1
    assert cases[0]["status"] == "PENDING_APPROVAL"

    # Drive to APPROVED -> Adjust should SUCCEED
    client.post(f"/interventions/{iid}/approve", json={"action": "APPROVE", "actor": "sup-hero", "reason": "approved"})
    appr_adj = client.post(
        f"/interventions/{iid}/adjust",
        json={"actor": "ops-hero", "reason": "adjust on approved"},
    )
    assert appr_adj.status_code == 200
    adj_data = appr_adj.json()
    assert adj_data["original_status"] == "STOPPED"
    assert adj_data["replacement_status"] == "CANDIDATE"
    repl_id = adj_data["replacement_intervention_id"]
    assert repl_id != iid

    # Now there are 2 cases
    cases = client.get("/interventions", params={"store_id": "store-api-adj-reg"}).json()["items"]
    assert len(cases) == 2
    case_ids = {c["intervention_id"] for c in cases}
    assert case_ids == {iid, repl_id}


def test_canonical_uuid_generation_for_intervention_and_adjustment() -> None:
    """ODP-FR-INTV-006: Generated intervention IDs and replacement IDs are valid canonical UUIDs."""
    workflow, _ = _new_workflow()
    case = _open_case(workflow, store_id="store-uuid-001")
    # Verify case ID is valid UUID
    parsed_case_uuid = UUID(case.intervention_id)
    assert str(parsed_case_uuid) == case.intervention_id

    _drive_to_approved(workflow, case.intervention_id)
    adj = workflow.adjust_case(
        case.intervention_id,
        actor="ops-tester",
        reason="canonical uuid test",
        rollback_plan="restore",
    )
    # Verify replacement ID is valid UUID
    parsed_repl_uuid = UUID(adj.replacement.intervention_id)
    assert str(parsed_repl_uuid) == adj.replacement.intervention_id
    assert adj.replacement.intervention_id != case.intervention_id

    # Verify lineage IDs are valid UUIDs
    assert adj.replacement.predecessor_id == case.intervention_id
    assert str(UUID(adj.replacement.predecessor_id)) == case.intervention_id
    assert adj.original.replacement_id == adj.replacement.intervention_id
    assert str(UUID(adj.original.replacement_id)) == adj.replacement.intervention_id


def test_durable_intervention_persistence_sql_table_lineage_and_audit(tmp_path: pytest.TempPathFactory) -> None:
    """ODP-FR-INTV-006: DurableInterventionRepository persists predecessor_id, replacement_id,
    and adjustment audit payload directly into the relational SQL interventions table."""
    db_file = tmp_path / "durable_interventions_sql.db"
    engine = SqliteEngine(db_file)
    _seed_store(engine, store_id="store-durable-sql-1")
    store = SqliteDocumentStore(engine)
    repo = DurableInterventionRepository(store)

    workflow = InterventionWorkflow(repository=repo)
    case = workflow.open_case(
        store_id="store-durable-sql-1",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="alert-durable-sql-001",
        expected_outcome="recover margin via durable SQL persistence",
        planned_start=START,
        planned_end=END,
        created_by="ops-admin",
        action_spec={"price_change_pct": -4, "rollback_plan": "revert price"},
    )
    _drive_to_approved(workflow, case.intervention_id)
    case = workflow.execute(case.intervention_id, executor="runner", executed_at=EXEC_TIME)

    adj = workflow.adjust_case(
        case.intervention_id,
        actor="ops-lead",
        reason="market condition changed, adjust strategy",
        action_spec={"price_change_pct": -8},
        rollback_plan={"strategy": "reset", "threshold": 0.05},
    )

    # 1. Query the SQL table rows directly via engine
    orig_row = engine.query_one(
        "SELECT * FROM interventions WHERE intervention_id = ?", (case.intervention_id,)
    )
    assert orig_row is not None
    assert orig_row["status"] == "stopped"
    assert orig_row["replacement_id"] == adj.replacement.intervention_id
    assert orig_row["store_id"] == "store-durable-sql-1"
    assert orig_row["intervention_type"] == "PRICE_CHANGE"

    orig_adj = json.loads(orig_row["adjustment_json"])
    assert orig_adj["predecessor_id"] == case.intervention_id
    assert orig_adj["replacement_id"] == adj.replacement.intervention_id
    assert orig_adj["actor"] == "ops-lead"
    assert orig_adj["reason"] == "market condition changed, adjust strategy"
    assert orig_adj["policy_version"] == workflow.policy_version
    assert orig_adj["rollback_plan"] == {"strategy": "reset", "threshold": 0.05}

    repl_row = engine.query_one(
        "SELECT * FROM interventions WHERE intervention_id = ?", (adj.replacement.intervention_id,)
    )
    assert repl_row is not None
    assert repl_row["status"] == "candidate"
    assert repl_row["predecessor_id"] == case.intervention_id
    assert repl_row["store_id"] == "store-durable-sql-1"

    repl_adj = json.loads(repl_row["adjustment_json"])
    assert repl_adj["predecessor_id"] == case.intervention_id
    assert repl_adj["replacement_id"] == adj.replacement.intervention_id
    assert repl_adj["actor"] == "ops-lead"
    assert repl_adj["reason"] == "market condition changed, adjust strategy"

    # 2. Verify round-trip re-instantiation
    fresh_engine = SqliteEngine(db_file)
    fresh_store = SqliteDocumentStore(fresh_engine)
    fresh_repo = DurableInterventionRepository(fresh_store)

    reloaded_orig = fresh_repo.get(case.intervention_id)
    assert reloaded_orig is not None
    assert reloaded_orig.status is InterventionStatus.STOPPED
    assert reloaded_orig.replacement_id == adj.replacement.intervention_id
    assert reloaded_orig.adjustment is not None
    assert reloaded_orig.adjustment.reason == "market condition changed, adjust strategy"

    reloaded_repl = fresh_repo.get(adj.replacement.intervention_id)
    assert reloaded_repl is not None
    assert reloaded_repl.status is InterventionStatus.CANDIDATE
    assert reloaded_repl.predecessor_id == case.intervention_id
    assert reloaded_repl.adjustment is not None


def test_durable_intervention_repository_fails_closed_without_relational_schema(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """A missing migration must not leave a document-only intervention."""
    engine = SqliteEngine(tmp_path / "missing_intervention_schema.db")
    engine.execute("DROP TABLE interventions")
    repo = DurableInterventionRepository(SqliteDocumentStore(engine))
    case = _open_case(InterventionWorkflow(repository=InMemoryInterventionRepository()))

    with pytest.raises(RuntimeError, match="schema is missing table 'interventions'"):
        repo.save(case)

    assert repo.get(case.intervention_id) is None


def test_intervention_upsert_statements_are_literal_and_allowlisted() -> None:
    """The relational upsert must never interpolate a table identifier into SQL.

    Each dialect-selected relation carries its own literal statement, so a table
    name can only reach the database by being one of the two allowed keys.
    """
    assert set(_INTERVENTION_UPSERT_SQL) == {"interventions", "operations.interventions"}
    for table, statement in _INTERVENTION_UPSERT_SQL.items():
        assert statement.startswith(f"INSERT INTO {table} (")
        # Values are bound, never formatted in.
        assert "{" not in statement and "%s" not in statement
        assert statement.count("?") == 15


def test_durable_intervention_repository_fails_closed_for_unallowlisted_table(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relation outside the allowlist has no statement and must not be composed."""
    engine = SqliteEngine(tmp_path / "unallowlisted_intervention_table.db")
    _seed_store(engine, store_id="store-durable-1")
    repo = DurableInterventionRepository(SqliteDocumentStore(engine))
    monkeypatch.setattr(
        type(repo), "table", property(lambda self: "interventions_shadow")
    )
    case = _open_case(InterventionWorkflow(repository=InMemoryInterventionRepository()))

    with pytest.raises(RuntimeError, match="no statement for table 'interventions_shadow'"):
        repo.save(case)

    assert repo.get(case.intervention_id) is None


def test_api_production_entry_relational_write_failure_does_not_leave_document(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relational driver failure is observable and cannot create a half-write."""
    engine = SqliteEngine(tmp_path / "failed_intervention_write.db")
    _seed_store(engine, store_id="store-api-write-failure")
    store = SqliteDocumentStore(engine)
    repo = DurableInterventionRepository(store)
    original_execute = engine.execute

    def fail_intervention_write(sql: str, params: tuple = ()):
        if sql.lstrip().upper().startswith("INSERT INTO INTERVENTIONS"):
            raise RuntimeError("relational intervention write failed")
        return original_execute(sql, params)

    monkeypatch.setattr(engine, "execute", fail_intervention_write)
    app = create_app(intervention_repository=repo)
    client = TestClient(
        app,
        headers=INTERVENTION_HEADERS,
        raise_server_exceptions=False,
    )

    response = client.post(
        "/interventions",
        json={
            "store_id": "store-api-write-failure",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-write-failure",
            "expected_outcome": "must not be document-only",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )

    assert response.status_code == 500
    assert repo.list_all() == []
    assert engine.query_one(
        "SELECT intervention_id FROM interventions WHERE store_id = ?",
        ("store-api-write-failure",),
    ) is None


def test_api_production_entry_durable_persistence_roundtrip(tmp_path: pytest.TempPathFactory) -> None:
    """ODP-FR-INTV-006: API production entry with DurableInterventionRepository verifies
    end-to-end adjust workflow and SQL persistence round-trip."""
    db_file = tmp_path / "durable_api_interventions.db"
    engine = SqliteEngine(db_file)
    _seed_store(engine, store_id="store-api-durable-01")
    store = SqliteDocumentStore(engine)
    repo = DurableInterventionRepository(store)

    app = create_app(intervention_repository=repo)
    client = TestClient(app, headers=INTERVENTION_HEADERS)

    # 1. Create case via API
    create_res = client.post(
        "/interventions",
        json={
            "store_id": "store-api-durable-01",
            "kind": "PRICE_CHANGE",
            "expected_outcome": "boost revenue by 10%",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )
    assert create_res.status_code == 201
    iid = create_res.json()["intervention_id"]
    assert str(UUID(iid)) == iid

    # 2. Drive to APPROVED via API
    client.post(f"/interventions/{iid}/eligibility", json={"eligible": True, "actor": "ops-hero"})
    client.post(f"/interventions/{iid}/action", json={"action_spec": {"price_change_pct": -5}, "actor": "ops-hero"})
    client.post(f"/interventions/{iid}/conflict-check", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid}/submit", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid}/approve", json={"action": "APPROVE", "actor": "sup-hero", "reason": "approved"})

    # 3. Adjust via API
    adj_res = client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "ops-hero",
            "reason": "pricing response to competitor discount",
            "action_spec": {"price_change_pct": -10},
            "rollback_plan": "revert to base list price",
        },
    )
    assert adj_res.status_code == 200
    adj_data = adj_res.json()
    assert adj_data["original_status"] == "STOPPED"
    assert adj_data["replacement_status"] == "CANDIDATE"
    repl_id = adj_data["replacement_intervention_id"]
    assert str(UUID(repl_id)) == repl_id

    # 4. Verify SQL table directly
    orig_sql = engine.query_one("SELECT * FROM interventions WHERE intervention_id = ?", (iid,))
    assert orig_sql is not None
    assert orig_sql["status"] == "stopped"
    assert orig_sql["replacement_id"] == repl_id
    adj_audit = json.loads(orig_sql["adjustment_json"])
    assert adj_audit["reason"] == "pricing response to competitor discount"
    assert adj_audit["actor"] == "ops-hero"
    assert adj_audit["rollback_plan"] == "revert to base list price"

    repl_sql = engine.query_one("SELECT * FROM interventions WHERE intervention_id = ?", (repl_id,))
    assert repl_sql is not None
    assert repl_sql["status"] == "candidate"
    assert repl_sql["predecessor_id"] == iid


def _insert_intervention_row(
    engine: SqliteEngine, intervention_id: str, store_id: str, status: str = "candidate"
) -> None:
    """Minimal direct row insert used to exercise engine-level transactions."""
    engine.execute(
        "INSERT INTO interventions ("
        "  intervention_id, store_id, start_time, end_time, "
        "  observation_start_time, observation_end_time, status"
        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            intervention_id,
            store_id,
            START.isoformat(),
            END.isoformat(),
            START.isoformat(),
            END.isoformat(),
            status,
        ),
    )


def _intervention_row(engine: SqliteEngine, intervention_id: str):
    return engine.query_one(
        "SELECT * FROM interventions WHERE intervention_id = ?", (intervention_id,)
    )


def test_sqlite_engine_transaction_is_all_or_nothing(tmp_path) -> None:
    """ODP-FR-INTV-006: the durable engine can group writes, not just serialize them.

    ``execute`` commits per statement, so without a real transaction a
    multi-row invariant cannot survive a failure half way through.
    """
    engine = SqliteEngine(tmp_path / "engine_transaction.db")
    _seed_store(engine, store_id="store-engine-txn")

    with engine.transaction():
        _insert_intervention_row(engine, "txn-commit-a", "store-engine-txn")
        _insert_intervention_row(engine, "txn-commit-b", "store-engine-txn")
    assert _intervention_row(engine, "txn-commit-a") is not None
    assert _intervention_row(engine, "txn-commit-b") is not None

    with pytest.raises(RuntimeError, match="rolled back"):
        with engine.transaction():
            _insert_intervention_row(engine, "txn-abort-a", "store-engine-txn")
            # Visible to this transaction before it aborts...
            assert _intervention_row(engine, "txn-abort-a") is not None
            _insert_intervention_row(engine, "txn-abort-b", "store-engine-txn")
            raise RuntimeError("group rolled back")
    # ...and gone afterwards, including the write that already "succeeded".
    assert _intervention_row(engine, "txn-abort-a") is None
    assert _intervention_row(engine, "txn-abort-b") is None

    # A nested block joins the outer transaction instead of committing early.
    with pytest.raises(RuntimeError, match="outer rolled back"):
        with engine.transaction():
            _insert_intervention_row(engine, "txn-outer", "store-engine-txn")
            with engine.transaction():
                _insert_intervention_row(engine, "txn-inner", "store-engine-txn")
            raise RuntimeError("outer rolled back")
    assert _intervention_row(engine, "txn-outer") is None
    assert _intervention_row(engine, "txn-inner") is None

    # Ordinary writes outside a transaction still commit on their own.
    _insert_intervention_row(engine, "txn-autocommit", "store-engine-txn")
    assert _intervention_row(engine, "txn-autocommit") is not None
    engine.close()


def test_adjust_lineage_write_is_atomic_when_the_stop_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure on the second write must not leave a live replacement behind.

    The replacement is saved first so its ``predecessor_id`` resolves, so a
    failure stopping the original is precisely the case that would otherwise
    leave two active cases for one store and one-way lineage.
    """
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    repo = workflow.repository
    approved = repo.get(case.intervention_id)
    audit_before = len(workflow.audit_log.list_events())

    unpatched_save = repo.save

    def fail_the_stop(intervention):
        if intervention.status is InterventionStatus.STOPPED:
            raise RuntimeError("relational stop write failed")
        return unpatched_save(intervention)

    monkeypatch.setattr(repo, "save", fail_the_stop)
    with pytest.raises(RuntimeError, match="relational stop write failed"):
        workflow.adjust_case(
            case.intervention_id,
            actor="ops-hero",
            reason="competitor cut price again",
            action_spec={"price_change_pct": -12},
        )
    monkeypatch.undo()

    # No replacement anywhere: not by id, not in the per-store index.
    assert [item.intervention_id for item in repo.list_all()] == [case.intervention_id]
    assert repo.list_by_store(case.store_id) == [approved]

    # The original is untouched and still adjustable.
    still_active = repo.get(case.intervention_id)
    assert still_active.status is InterventionStatus.APPROVED
    assert still_active.replacement_id is None
    assert still_active.adjustment is None
    assert still_active.version == approved.version

    # A rolled-back adjustment leaves no audit trace of a replacement.
    assert len(workflow.audit_log.list_events()) == audit_before

    # And the retry after the injected fault still succeeds.
    outcome = workflow.adjust_case(
        case.intervention_id,
        actor="ops-hero",
        reason="competitor cut price again",
        action_spec={"price_change_pct": -12},
    )
    assert outcome.original.status is InterventionStatus.STOPPED
    assert outcome.original.replacement_id == outcome.replacement.intervention_id
    assert outcome.replacement.predecessor_id == case.intervention_id


class _NonAtomicInterventionRepository:
    """Repository surface without the atomic pair-write contract."""

    def __init__(self) -> None:
        self._inner = InMemoryInterventionRepository()

    def save(self, intervention):
        return self._inner.save(intervention)

    def get(self, intervention_id: str):
        return self._inner.get(intervention_id)

    def list_all(self):
        return self._inner.list_all()

    def list_by_store(self, store_id: str):
        return self._inner.list_by_store(store_id)


def test_adjust_refuses_a_repository_that_cannot_write_the_pair_atomically() -> None:
    """Degrading to two independent saves is what produces half lineage."""
    repo = _NonAtomicInterventionRepository()
    workflow = InterventionWorkflow(repository=repo)
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    audit_before = len(workflow.audit_log.list_events())

    with pytest.raises(InterventionError, match="atomic"):
        workflow.adjust_case(
            case.intervention_id,
            actor="ops-hero",
            reason="cannot be persisted as a pair",
        )

    assert [item.intervention_id for item in repo.list_all()] == [case.intervention_id]
    assert repo.get(case.intervention_id).status is InterventionStatus.APPROVED
    assert repo.get(case.intervention_id).replacement_id is None
    assert len(workflow.audit_log.list_events()) == audit_before


def test_api_adjust_relational_stop_failure_leaves_no_half_lineage(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production entry: a driver failure stopping the original rolls the whole adjust back.

    Exercises the same ordering hazard through API -> workflow -> durable
    persistence, where the replacement upsert and its document mirror have
    already been written when the stop write fails.
    """
    engine = SqliteEngine(tmp_path / "adjust_stop_failure.db")
    _seed_store(engine, store_id="store-adjust-atomic")
    store = SqliteDocumentStore(engine)
    repo = DurableInterventionRepository(store)

    app = create_app(intervention_repository=repo)
    client = TestClient(
        app, headers=INTERVENTION_HEADERS, raise_server_exceptions=False
    )

    create_res = client.post(
        "/interventions",
        json={
            "store_id": "store-adjust-atomic",
            "kind": "PRICE_CHANGE",
            "expected_outcome": "hold margin through the promo window",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )
    assert create_res.status_code == 201
    iid = create_res.json()["intervention_id"]
    client.post(f"/interventions/{iid}/eligibility", json={"eligible": True, "actor": "ops-hero"})
    client.post(
        f"/interventions/{iid}/action",
        json={"action_spec": {"price_change_pct": -5}, "actor": "ops-hero"},
    )
    client.post(f"/interventions/{iid}/conflict-check", json={"actor": "ops-hero"})
    client.post(f"/interventions/{iid}/submit", json={"actor": "ops-hero"})
    client.post(
        f"/interventions/{iid}/approve",
        json={"action": "APPROVE", "actor": "sup-hero", "reason": "approved"},
    )

    approved_row = _intervention_row(engine, iid)
    assert approved_row["status"] == "approved"

    # Fail only the upsert that stops the original -- the second of the pair,
    # after the replacement row and its document mirror are already written.
    unpatched_execute = engine.execute

    def fail_the_stop_upsert(sql: str, params: tuple = ()):
        if "INTO interventions" in sql and len(params) > 10 and params[10] == "stopped":
            raise RuntimeError("relational stop write failed")
        return unpatched_execute(sql, params)

    monkeypatch.setattr(engine, "execute", fail_the_stop_upsert)
    adjust_res = client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "ops-hero",
            "reason": "competitor cut price again",
            "action_spec": {"price_change_pct": -12},
        },
    )
    monkeypatch.undo()

    assert adjust_res.status_code == 500

    # The original is exactly as it was: still approved, no lineage, no audit payload.
    after_row = _intervention_row(engine, iid)
    assert after_row["status"] == "approved"
    assert after_row["replacement_id"] is None
    assert after_row["adjustment_json"] is None

    # The replacement was rolled back out of both the relation and the document mirror.
    assert [
        row["intervention_id"]
        for row in engine.query("SELECT intervention_id FROM interventions")
    ] == [iid]
    assert (
        engine.query_one(
            "SELECT intervention_id FROM interventions WHERE predecessor_id = ?", (iid,)
        )
        is None
    )
    assert [item.intervention_id for item in repo.list_all()] == [iid]
    assert [item.intervention_id for item in repo.list_by_store("store-adjust-atomic")] == [iid]

    # The retry after the injected fault completes and writes full lineage.
    retry_res = client.post(
        f"/interventions/{iid}/adjust",
        json={
            "actor": "ops-hero",
            "reason": "competitor cut price again",
            "action_spec": {"price_change_pct": -12},
        },
    )
    assert retry_res.status_code == 200
    replacement_id = retry_res.json()["replacement_intervention_id"]
    assert _intervention_row(engine, iid)["replacement_id"] == replacement_id
    assert _intervention_row(engine, replacement_id)["predecessor_id"] == iid
    engine.close()


def test_adjust_case_rollback_plan_resolution_consistency_and_conflict() -> None:
    """ODP-FR-INTV-006: rollback_plan in action_spec or arguments resolves consistently,
    preserves explicit empty values, and rejects conflicting values."""
    workflow, _ = _new_workflow()
    case = _open_case(workflow, action_spec={"price_change_pct": -5, "rollback_plan": "initial plan"})
    _drive_to_approved(workflow, case.intervention_id)

    # 1. Action spec overrides rollback_plan without top-level arg
    adj1 = workflow.adjust_case(
        case.intervention_id,
        actor="ops-lead",
        reason="adjust plan in action_spec",
        action_spec={"price_change_pct": -10, "rollback_plan": "new spec plan"},
    )
    assert adj1.replacement.action_spec["rollback_plan"] == "new spec plan"
    assert adj1.replacement.adjustment is not None
    assert adj1.replacement.adjustment.rollback_plan == "new spec plan"
    assert adj1.original.adjustment is not None
    assert adj1.original.adjustment.rollback_plan == "new spec plan"
    events = workflow.audit_log.list_events()
    stop_event = next(e for e in events if e.action == "adjust" and e.resource == f"intervention/{case.intervention_id}")
    create_event = next(e for e in events if e.action == "create" and e.resource == f"intervention/{adj1.replacement.intervention_id}")
    assert stop_event.metadata.get("rollback_plan") == "new spec plan"
    assert create_event.metadata.get("rollback_plan") == "new spec plan"

    # 2. Explicit empty string is preserved and not coalesced
    case2 = _open_case(workflow, action_spec={"price_change_pct": -5, "rollback_plan": "initial plan"})
    _drive_to_approved(workflow, case2.intervention_id)
    adj2 = workflow.adjust_case(
        case2.intervention_id,
        actor="ops-lead",
        reason="clear rollback plan explicitly",
        rollback_plan="",
    )
    assert adj2.replacement.action_spec["rollback_plan"] == ""
    assert adj2.replacement.adjustment.rollback_plan == ""
    assert adj2.original.adjustment.rollback_plan == ""

    # 3. Conflicting rollback_plan raises InterventionError
    case3 = _open_case(workflow, action_spec={"price_change_pct": -5, "rollback_plan": "initial plan"})
    _drive_to_approved(workflow, case3.intervention_id)
    with pytest.raises(InterventionError, match="conflicting rollback_plan"):
        workflow.adjust_case(
            case3.intervention_id,
            actor="ops-lead",
            reason="conflicting plans",
            rollback_plan="plan_a",
            action_spec={"rollback_plan": "plan_b"},
        )


def test_concurrent_adjust_stale_update_conflict_only_one_succeeds(tmp_path: pytest.TempPathFactory) -> None:
    """ODP-FR-INTV-006: Concurrent adjust requests on the same active intervention
    with the same expected version reject stale revisions. Exactly one succeeds,
    one fails with STALE_UPDATE_CONFLICT (409), exactly one replacement is persisted,
    and only one successful audit event is appended."""
    engine = SqliteEngine(tmp_path / "concurrent_adjust.db")
    _seed_store(engine, store_id="store-concurrent-01")
    store = SqliteDocumentStore(engine)
    repo = DurableInterventionRepository(store)

    app = create_app(intervention_repository=repo)
    client = TestClient(app, headers=INTERVENTION_HEADERS)

    # 1. Create and drive to approved
    res = client.post(
        "/interventions",
        json={
            "store_id": "store-concurrent-01",
            "kind": "PRICE_CHANGE",
            "expected_outcome": "concurrency test",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-admin",
        },
    )
    assert res.status_code == 201
    iid = res.json()["intervention_id"]
    client.post(f"/interventions/{iid}/eligibility", json={"eligible": True, "actor": "ops-admin"})
    client.post(f"/interventions/{iid}/action", json={"action_spec": {"price_change_pct": -5}, "actor": "ops-admin"})
    client.post(f"/interventions/{iid}/conflict-check", json={"actor": "ops-admin"})
    client.post(f"/interventions/{iid}/submit", json={"actor": "ops-admin"})
    approve_res = client.post(f"/interventions/{iid}/approve", json={"action": "APPROVE", "actor": "sup-admin", "reason": "approved"})
    assert approve_res.status_code == 200
    current_version = approve_res.json()["version"]

    # 2. Run two concurrent adjust requests with the same expected version
    barrier = threading.Barrier(2)
    results = []

    def run_adjust(worker_id: int):
        barrier.wait()
        c = TestClient(
            app,
            headers=auth_headers(
                Role.OPERATIONS_MANAGER,
                Role.REGIONAL_SUPERVISOR,
                subject=f"worker-{worker_id}",
            ),
        )
        response = c.post(
            f"/interventions/{iid}/adjust",
            json={
                "actor": f"worker-{worker_id}",
                "reason": f"adjust by worker {worker_id}",
                "action_spec": {"price_change_pct": -5 * worker_id},
                "expected_version": current_version,
            },
        )
        results.append((worker_id, response.status_code, response.json()))

    threads = [threading.Thread(target=run_adjust, args=(1,)), threading.Thread(target=run_adjust, args=(2,))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 3. Assert exactly one 200 and one 409
    status_codes = sorted([r[1] for r in results])
    assert status_codes == [200, 409], f"Results were: {results}"

    conflict_res = next(r[2] for r in results if r[1] == 409)
    assert conflict_res["detail"]["code"] == "STALE_UPDATE_CONFLICT"

    success_res = next(r[2] for r in results if r[1] == 200)
    replacement_id = success_res["replacement_intervention_id"]

    # 4. Verify DB has exactly 2 rows: original (stopped) and the 1 winning replacement
    all_rows = engine.query("SELECT intervention_id, status, predecessor_id, replacement_id FROM interventions")
    assert len(all_rows) == 2
    orig_row = next(r for r in all_rows if r["intervention_id"] == iid)
    assert orig_row["status"] == "stopped"
    assert orig_row["replacement_id"] == replacement_id

    repl_row = next(r for r in all_rows if r["intervention_id"] == replacement_id)
    assert repl_row["status"] == "candidate"
    assert repl_row["predecessor_id"] == iid
    engine.close()


def test_in_memory_adjust_barrier_interleaved_write_safety() -> None:
    """ODP-FR-INTV-006: InMemoryInterventionRepository thread safety and atomic rollback
    does not overwrite or erase concurrent successful saves from another thread."""
    repo = InMemoryInterventionRepository()
    workflow = InterventionWorkflow(repository=repo)
    case_a = _open_case(workflow, store_id="store-a")
    _drive_to_approved(workflow, case_a.intervention_id)

    entered_atomic = threading.Event()
    b_attempted = threading.Event()
    thread_exceptions = []

    case_c_id = str(uuid4())
    case_c = new_intervention(
        store_id="store-c",
        kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="trigger-c",
        expected_outcome="outcome c",
        planned_start=START,
        planned_end=END,
        created_by="worker-c",
        intervention_id=case_c_id,
    )

    def thread_a_worker():
        try:
            with repo.atomic():
                # save replacement for case_a
                repl_a = new_intervention(
                    store_id=case_a.store_id,
                    kind=case_a.kind,
                    trigger_ref="adjust:a",
                    expected_outcome="outcome a",
                    planned_start=START,
                    planned_end=END,
                    created_by="worker-a",
                    predecessor_id=case_a.intervention_id,
                )
                repo.save(repl_a)
                entered_atomic.set()
                # wait until thread b attempts save
                b_attempted.wait(timeout=5)
                # inject error to trigger rollback in thread a
                raise RuntimeError("Thread A simulated crash")
        except RuntimeError as exc:
            if str(exc) != "Thread A simulated crash":
                thread_exceptions.append(("Thread A", exc))
        except Exception as exc:
            thread_exceptions.append(("Thread A", exc))

    def thread_b_worker():
        try:
            entered_atomic.wait(timeout=5)
            # Thread B signals it is attempting save, then calls repo.save(case_c).
            # Because Thread A holds repo._lock, Thread B blocks until Thread A's atomic
            # block exits (and rolls back). Then Thread B acquires the lock and saves case_c.
            b_attempted.set()
            repo.save(case_c)
        except Exception as exc:
            thread_exceptions.append(("Thread B", exc))

    t_a = threading.Thread(target=thread_a_worker)
    t_b = threading.Thread(target=thread_b_worker)
    t_a.start()
    t_b.start()
    t_a.join()
    t_b.join()

    assert thread_exceptions == [], f"Unexpected thread exceptions: {thread_exceptions}"
    # Verify that case_c was persisted and not erased by Thread A's rollback
    assert repo.get(case_c_id) is not None
    assert case_c_id in [i.intervention_id for i in repo.list_all()]
    # Verify case_a has no half-written replacement
    all_ids = [i.intervention_id for i in repo.list_all()]
    assert case_a.intervention_id in all_ids
    assert len(all_ids) == 2  # case_a and case_c only


def test_api_production_entry_document_write_failure_rolls_back_relational_row(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ODP-FR-INTV-006: If document write fails after relational write in save(),
    the entire transaction is rolled back so no relational row or unindexed state is left."""
    engine = SqliteEngine(tmp_path / "failed_doc_write.db")
    _seed_store(engine, store_id="store-doc-failure")
    store = SqliteDocumentStore(engine)
    repo = DurableInterventionRepository(store)

    real_put = store.put

    def fail_document_put(*args, **kwargs):
        raise RuntimeError("document store write failed")

    monkeypatch.setattr(store, "put", fail_document_put)
    app = create_app(intervention_repository=repo)
    client = TestClient(app, headers=INTERVENTION_HEADERS, raise_server_exceptions=False)

    # 1. Test case creation rollback
    response = client.post(
        "/interventions",
        json={
            "store_id": "store-doc-failure",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-doc-failure",
            "expected_outcome": "must roll back relational row on doc failure",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )
    assert response.status_code == 500
    assert repo.list_all() == []
    assert engine.query_one(
        "SELECT intervention_id FROM interventions WHERE store_id = ?",
        ("store-doc-failure",),
    ) is None

    # 2. Test status transition rollback
    monkeypatch.setattr(store, "put", real_put)
    res = client.post(
        "/interventions",
        json={
            "store_id": "store-doc-failure",
            "kind": "PRICE_CHANGE",
            "trigger_ref": "alert-doc-failure-2",
            "expected_outcome": "transition rollback test",
            "planned_start": START.isoformat(),
            "planned_end": END.isoformat(),
            "created_by": "ops-hero",
        },
    )
    assert res.status_code == 201
    iid = res.json()["intervention_id"]

    # Re-enable document failure for next transition
    monkeypatch.setattr(store, "put", fail_document_put)
    trans_res = client.post(
        f"/interventions/{iid}/eligibility",
        json={"eligible": True, "actor": "ops-admin"},
    )
    assert trans_res.status_code == 500

    # Verify relational row remains in original state and was NOT updated
    row = engine.query_one("SELECT eligibility_status FROM interventions WHERE intervention_id = ?", (iid,))
    assert row is not None
    assert row["eligibility_status"] == "eligible"


def test_sqlite_engine_commit_failure_rolls_back_transaction(tmp_path: pytest.TempPathFactory) -> None:
    """ODP-FR-INTV-006: Outermost commit failure in SqliteEngine.transaction rolls back
    the open transaction, preventing subsequent writes from committing previous failed writes."""
    db_file = tmp_path / "commit_failure_engine.db"
    engine = SqliteEngine(db_file)
    _seed_store(engine, store_id="store-commit-fail")

    real_conn = engine._conn
    commit_failed = False

    class FailingConn:
        def __getattr__(self, name):
            return getattr(real_conn, name)

        def commit(self):
            nonlocal commit_failed
            if not commit_failed:
                commit_failed = True
                raise RuntimeError("simulated disk I/O commit failure")
            return real_conn.commit()

        def rollback(self):
            return real_conn.rollback()

    engine._conn = FailingConn()

    # Attempt a grouped transaction that fails during commit
    with pytest.raises(RuntimeError, match="simulated disk I/O commit failure"):
        with engine.transaction():
            _insert_intervention_row(engine, "fail-row-1", "store-commit-fail")
            _insert_intervention_row(engine, "fail-row-2", "store-commit-fail")

    engine._conn = real_conn

    # Now execute an unrelated ordinary write
    _insert_intervention_row(engine, "unrelated-success-row", "store-commit-fail")

    # Assert that the failed rows were rolled back and NOT committed by the subsequent write
    assert _intervention_row(engine, "fail-row-1") is None
    assert _intervention_row(engine, "fail-row-2") is None
    assert _intervention_row(engine, "unrelated-success-row") is not None
    engine.close()


def test_durable_intervention_repository_backfills_pre_upgrade_legacy_documents(tmp_path: pytest.TempPathFactory) -> None:
    """ODP-FR-INTV-006: DurableInterventionRepository automatically backfills legacy document-only
    interventions (including legacy ID prefixes like intervention-<uuid>) into the relational table
    so subsequent adjustments and FK relationships succeed."""
    db_file = tmp_path / "legacy_backfill.db"
    engine = SqliteEngine(db_file)
    _seed_store(engine, store_id="store-legacy-01")
    store = SqliteDocumentStore(engine)

    # 1. Directly insert legacy documents into durable_documents without relational table entries
    legacy_id_1 = f"intervention-{uuid4()}"
    legacy_case_1 = Intervention(
        intervention_id=legacy_id_1,
        store_id="store-legacy-01",
        kind=InterventionKind.PRICE_CHANGE,
        status=InterventionStatus.APPROVED,
        trigger_ref="alert-legacy-1",
        expected_outcome="legacy outcome",
        planned_start=START,
        planned_end=END,
        window_spec=default_window_for(InterventionKind.PRICE_CHANGE),
        created_by="legacy-admin",
        created_at=START,
    )
    store.put("intervention.interventions", legacy_id_1, legacy_case_1, group_key="store-legacy-01")

    # Verify relational table is initially empty
    assert engine.query("SELECT * FROM interventions") == []

    # 2. Instantiate DurableInterventionRepository (triggers backfill)
    repo = DurableInterventionRepository(store)

    # Verify relational table now contains the legacy intervention
    row = engine.query_one("SELECT * FROM interventions WHERE intervention_id = ?", (legacy_id_1,))
    assert row is not None
    assert row["status"] == "approved"
    assert row["store_id"] == "store-legacy-01"

    # 3. Execute an adjust workflow on the legacy case
    workflow = InterventionWorkflow(repository=repo)
    outcome = workflow.adjust_case(
        legacy_id_1,
        actor="ops-upgrader",
        reason="adjust legacy case after upgrade",
        action_spec={"price_change_pct": -7},
        rollback_plan="revert legacy",
    )

    # Verify replacement is created and linked in relational table
    repl_row = engine.query_one("SELECT * FROM interventions WHERE intervention_id = ?", (outcome.replacement.intervention_id,))
    assert repl_row is not None
    assert repl_row["predecessor_id"] == legacy_id_1
    assert repl_row["status"] == "candidate"

    orig_row = engine.query_one("SELECT * FROM interventions WHERE intervention_id = ?", (legacy_id_1,))
    assert orig_row["status"] == "stopped"
    assert orig_row["replacement_id"] == outcome.replacement.intervention_id
    engine.close()


def test_adjust_lineage_cannot_be_erased_by_stale_aggregate_in_memory_and_sqlite(
    tmp_path: pytest.TempPathFactory,
) -> None:
    """ODP-FR-INTV-006 Finding 1 regression: Saving a stale snapshot (replacement_id=None
    or status != STOPPED) after an intervention has been adjusted and replaced is rejected
    by repository lock/CAS checks across InMemory and SQLite backends, preserving durable lineage."""
    # 1. InMemory repository
    in_mem_repo = InMemoryInterventionRepository()
    wf_mem = InterventionWorkflow(repository=in_mem_repo)
    case_mem = _open_case(wf_mem, store_id="store-mem-lineage")
    _drive_to_approved(wf_mem, case_mem.intervention_id)
    stale_mem_snapshot = wf_mem.get(case_mem.intervention_id)
    assert stale_mem_snapshot.replacement_id is None

    # Adjust case_mem
    outcome_mem = wf_mem.adjust_case(
        case_mem.intervention_id,
        actor="ops-adjuster",
        reason="adjust in memory",
        action_spec={"price_change_pct": -8},
    )
    stopped_mem = in_mem_repo.get(case_mem.intervention_id)
    assert stopped_mem.status == InterventionStatus.STOPPED
    assert stopped_mem.replacement_id == outcome_mem.replacement.intervention_id

    # Attempt to overwrite with stale snapshot (e.g. stale assign/save)
    from dataclasses import replace
    stale_modified = replace(stale_mem_snapshot, assigned_to="stale-assignee")
    with pytest.raises(InterventionError, match="already stopped and replaced by"):
        in_mem_repo.save(stale_modified)

    # Verify original remains STOPPED with replacement_id
    persisted_mem = in_mem_repo.get(case_mem.intervention_id)
    assert persisted_mem.status == InterventionStatus.STOPPED
    assert persisted_mem.replacement_id == outcome_mem.replacement.intervention_id

    # 2. SQLite repository
    engine = SqliteEngine(tmp_path / "stale_lineage_sqlite.db")
    _seed_store(engine, store_id="store-sqlite-lineage")
    store = SqliteDocumentStore(engine)
    sql_repo = DurableInterventionRepository(store)
    wf_sql = InterventionWorkflow(repository=sql_repo)
    case_sql = _open_case(wf_sql, store_id="store-sqlite-lineage")
    _drive_to_approved(wf_sql, case_sql.intervention_id)
    stale_sql_snapshot = wf_sql.get(case_sql.intervention_id)

    outcome_sql = wf_sql.adjust_case(
        case_sql.intervention_id,
        actor="ops-adjuster",
        reason="adjust in sqlite",
        action_spec={"price_change_pct": -8},
    )
    stopped_sql = sql_repo.get(case_sql.intervention_id)
    assert stopped_sql.status == InterventionStatus.STOPPED
    assert stopped_sql.replacement_id == outcome_sql.replacement.intervention_id

    # Attempt to overwrite with stale snapshot
    stale_sql_modified = replace(stale_sql_snapshot, assigned_to="stale-assignee")
    with pytest.raises(InterventionError, match="already stopped and replaced by"):
        sql_repo.save(stale_sql_modified)

    # Verify relational table and document store remain STOPPED with replacement_id
    row = engine.query_one("SELECT status, replacement_id FROM interventions WHERE intervention_id = ?", (case_sql.intervention_id,))
    assert row["status"] == "stopped"
    assert row["replacement_id"] == outcome_sql.replacement.intervention_id

    persisted_sql = sql_repo.get(case_sql.intervention_id)
    assert persisted_sql.status == InterventionStatus.STOPPED
    assert persisted_sql.replacement_id == outcome_sql.replacement.intervention_id
    engine.close()


def test_sqlite_stale_save_cannot_erase_adjust_after_guard_read(tmp_path, monkeypatch):
    """Force the old check/write window across two independent connections."""
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    engine_a = SqliteEngine(tmp_path / "interleaved-lineage.db")
    _seed_store(engine_a, store_id="lineage-race")
    engine_b = SqliteEngine(tmp_path / "interleaved-lineage.db")
    repo_a = DurableInterventionRepository(SqliteDocumentStore(engine_a))
    repo_b = DurableInterventionRepository(SqliteDocumentStore(engine_b))
    workflow_a = InterventionWorkflow(repository=repo_a)
    workflow_b = InterventionWorkflow(repository=repo_b)
    original = _open_case(workflow_a, store_id="lineage-race")
    _drive_to_approved(workflow_a, original.intervention_id)
    stale = replace(repo_a.get(original.intervention_id), assigned_to="stale-writer")
    read_done = threading.Event()
    resume_save = threading.Event()
    sync_sql = repo_a._sync_sql

    def paused_sync(case):
        if case.intervention_id == original.intervention_id:
            read_done.set()
            assert resume_save.wait(10), "test never released stale writer"
        return sync_sql(case)

    monkeypatch.setattr(repo_a, "_sync_sql", paused_sync)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            stale_save = pool.submit(repo_a.save, stale)
            try:
                assert read_done.wait(10), "ordinary save never reached its write"
                outcome = workflow_b.adjust_case(original.intervention_id, actor="adjuster", reason="concurrent adjust")
            finally:
                resume_save.set()
            with pytest.raises(InterventionError, match="stale update"):
                stale_save.result(timeout=10)
        stored = repo_b.get(original.intervention_id)
        assert stored.status == InterventionStatus.STOPPED
        assert stored.replacement_id == outcome.replacement.intervention_id
        row = engine_b.query_one("SELECT status, replacement_id, adjustment_json FROM interventions WHERE intervention_id = ?", (original.intervention_id,))
        assert row["status"] == "stopped"
        assert row["replacement_id"] == stored.replacement_id
        assert json.loads(row["adjustment_json"]) == stored.adjustment.to_dict()
        replacement = repo_b.get(stored.replacement_id)
        assert replacement.predecessor_id == original.intervention_id
        row = engine_b.query_one("SELECT predecessor_id FROM interventions WHERE intervention_id = ?", (stored.replacement_id,))
        assert row["predecessor_id"] == original.intervention_id
    finally:
        engine_a.close()
        engine_b.close()


@pytest.mark.parametrize("field", ["planned_start", "planned_end"])
@pytest.mark.parametrize("value", ["not-a-date", "2026-02-30T12:00:00Z"])
def test_adjust_invalid_date_returns_422_without_writes(field, value):
    app = create_app()
    workflow = app.state.intervention_workflow
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    before = workflow.get(case.intervention_id).to_dict()
    audit_before = [event for event in app.state.audit_log.list_events() if event.event_type == "intervention.lifecycle.v1"]
    client = TestClient(app, headers=INTERVENTION_HEADERS, raise_server_exceptions=False)
    response = client.post(f"/interventions/{case.intervention_id}/adjust", json={"actor": "ops", "reason": "invalid time", field: value})
    assert response.status_code == 422, response.text
    assert workflow.get(case.intervention_id).to_dict() == before
    assert [event for event in app.state.audit_log.list_events() if event.event_type == "intervention.lifecycle.v1"] == audit_before


def test_sqlite_adjust_revalidation_stale_window_rejected_against_competitor_stop(tmp_path, monkeypatch):
    """ODP-FR-INTV-006: SQLite Adjust revalidation window against competitor Stop.

    If Connection A reads an active case (vN, APPROVED) during adjust_case but is paused before
    writes, and Connection B concurrently commits a Stop (vN+1, STOPPED, replacement_id=NULL),
    Connection A must be rejected with 409 STALE_UPDATE_CONFLICT upon resumption.
    No replacement intervention or Adjust success audit is created, and Connection B's STOPPED
    state and history are fully preserved in SQL and document persistence.
    """
    from concurrent.futures import ThreadPoolExecutor

    engine_a = SqliteEngine(tmp_path / "sqlite-adjust-race-stop.db")
    _seed_store(engine_a, store_id="lineage-race-stop")
    engine_b = SqliteEngine(tmp_path / "sqlite-adjust-race-stop.db")
    repo_a = DurableInterventionRepository(SqliteDocumentStore(engine_a))
    repo_b = DurableInterventionRepository(SqliteDocumentStore(engine_b))
    app_a = create_app(intervention_repository=repo_a)
    app_b = create_app(intervention_repository=repo_b)
    workflow_a = app_a.state.intervention_workflow

    original = _open_case(workflow_a, store_id="lineage-race-stop")
    _drive_to_approved(workflow_a, original.intervention_id)
    case_id = original.intervention_id

    revalidation_done = threading.Event()
    resume_adjust = threading.Event()
    real_save = repo_a.save

    def paused_save(case):
        if case.predecessor_id == case_id or case.intervention_id == case_id:
            revalidation_done.set()
            assert resume_adjust.wait(10), "test never released adjust worker"
        return real_save(case)

    monkeypatch.setattr(repo_a, "save", paused_save)

    client_a = TestClient(app_a, headers=INTERVENTION_HEADERS, raise_server_exceptions=False)
    client_b = TestClient(app_b, headers=INTERVENTION_HEADERS, raise_server_exceptions=False)

    try:
        # Each app builds its route table lazily on its first request (seconds
        # under CI load). Pay that with a read on both apps before the timed
        # read/save interleaving, so the competing command is not a cold start.
        for client in (client_a, client_b):
            warm = client.get(f"/interventions/{case_id}")
            assert warm.status_code == 200, warm.text
        with ThreadPoolExecutor(max_workers=1) as pool:
            future_a = pool.submit(
                client_a.post,
                f"/interventions/{case_id}/adjust",
                json={"actor": "adjuster-a", "reason": "adjust in race", "action_spec": {"price_change_pct": -5}},
            )
            try:
                assert revalidation_done.wait(10), "adjust never reached its save window"
                res_b = client_b.post(
                    f"/interventions/{case_id}/stop",
                    json={"actor": "stopper-b", "reason": "competitor stop"},
                )
                assert res_b.status_code == 200, res_b.text
            finally:
                resume_adjust.set()

            res_a = future_a.result(timeout=10)
            assert res_a.status_code == 409, res_a.text
            assert res_a.json()["detail"]["code"] == "STALE_UPDATE_CONFLICT"

        persisted = repo_b.get(case_id)
        assert persisted.status == InterventionStatus.STOPPED
        assert persisted.replacement_id is None

        row = engine_b.query_one("SELECT status, replacement_id FROM interventions WHERE intervention_id = ?", (case_id,))
        assert row["status"] == "stopped"
        assert row["replacement_id"] is None

        all_cases = repo_b.list_all()
        assert len(all_cases) == 1
        assert all_cases[0].intervention_id == case_id

        sql_rows = engine_b.query("SELECT intervention_id FROM interventions")
        assert len(sql_rows) == 1
        assert sql_rows[0]["intervention_id"] == case_id

        audit_events = [e for e in app_a.state.audit_log.list_events() if e.resource == f"intervention/{case_id}"]
        adjust_success_events = [e for e in audit_events if e.action == "adjust" and e.outcome == "stopped"]
        assert len(adjust_success_events) == 0
    finally:
        engine_a.close()
        engine_b.close()


def test_sqlite_adjust_revalidation_stale_window_rejected_against_competitor_assignment(tmp_path, monkeypatch):
    """ODP-FR-INTV-006: SQLite Adjust revalidation window against competitor Assignment.

    If Connection A reads an active case (vN, APPROVED) during adjust_case but is paused before
    writes, and Connection B concurrently commits an assignment (vN+1, assigned_to='worker-b'),
    Connection A must be rejected with 409 STALE_UPDATE_CONFLICT upon resumption due to version CAS.
    Connection B's assignment and history are fully preserved.
    """
    from concurrent.futures import ThreadPoolExecutor

    engine_a = SqliteEngine(tmp_path / "sqlite-adjust-race-assign.db")
    _seed_store(engine_a, store_id="lineage-race-assign")
    engine_b = SqliteEngine(tmp_path / "sqlite-adjust-race-assign.db")
    repo_a = DurableInterventionRepository(SqliteDocumentStore(engine_a))
    repo_b = DurableInterventionRepository(SqliteDocumentStore(engine_b))
    app_a = create_app(intervention_repository=repo_a)
    app_b = create_app(intervention_repository=repo_b)
    workflow_a = app_a.state.intervention_workflow

    original = _open_case(workflow_a, store_id="lineage-race-assign")
    _drive_to_approved(workflow_a, original.intervention_id)
    case_id = original.intervention_id
    initial_version = workflow_a.get(case_id).version

    revalidation_done = threading.Event()
    resume_adjust = threading.Event()
    real_save = repo_a.save

    def paused_save(case):
        if case.predecessor_id == case_id or case.intervention_id == case_id:
            revalidation_done.set()
            assert resume_adjust.wait(10), "test never released adjust worker"
        return real_save(case)

    monkeypatch.setattr(repo_a, "save", paused_save)

    client_a = TestClient(app_a, headers=INTERVENTION_HEADERS, raise_server_exceptions=False)
    client_b = TestClient(app_b, headers=INTERVENTION_HEADERS, raise_server_exceptions=False)

    try:
        # Each app builds its route table lazily on its first request (seconds
        # under CI load). Pay that with a read on both apps before the timed
        # read/save interleaving, so the competing command is not a cold start.
        for client in (client_a, client_b):
            warm = client.get(f"/interventions/{case_id}")
            assert warm.status_code == 200, warm.text
        with ThreadPoolExecutor(max_workers=1) as pool:
            future_a = pool.submit(
                client_a.post,
                f"/interventions/{case_id}/adjust",
                json={"actor": "adjuster-a", "reason": "adjust in race", "action_spec": {"price_change_pct": -5}},
            )
            try:
                assert revalidation_done.wait(10), "adjust never reached its save window"
                res_b = client_b.post(
                    f"/interventions/{case_id}/assign",
                    json={"actor": "lead-b", "assignee": "worker-b", "expected_version": initial_version},
                )
                assert res_b.status_code == 200, res_b.text
            finally:
                resume_adjust.set()

            res_a = future_a.result(timeout=10)
            assert res_a.status_code == 409, res_a.text
            assert res_a.json()["detail"]["code"] == "STALE_UPDATE_CONFLICT"

        persisted = repo_b.get(case_id)
        assert persisted.assigned_to == "worker-b"
        assert persisted.version == initial_version + 1
        assert persisted.replacement_id is None

        all_cases = repo_b.list_all()
        assert len(all_cases) == 1
        assert all_cases[0].intervention_id == case_id

        audit_events = [e for e in app_a.state.audit_log.list_events() if e.resource == f"intervention/{case_id}"]
        adjust_success_events = [e for e in audit_events if e.action == "adjust" and e.outcome == "stopped"]
        assert len(adjust_success_events) == 0
    finally:
        engine_a.close()
        engine_b.close()


def test_adjust_date_overflow_year_9999_returns_422_without_writes():
    """ODP-FR-INTV-006: Adjust with planned_start at max timestamp without planned_end
    derives an overflowing planned_end and returns 422 UNPROCESSABLE_ENTITY without mutating data or writing audit.
    """
    app = create_app()
    workflow = app.state.intervention_workflow
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    before = workflow.get(case.intervention_id).to_dict()
    audit_before = [event for event in app.state.audit_log.list_events() if event.event_type == "intervention.lifecycle.v1"]
    client = TestClient(app, headers=INTERVENTION_HEADERS, raise_server_exceptions=False)

    response = client.post(
        f"/interventions/{case.intervention_id}/adjust",
        json={
            "actor": "ops",
            "reason": "extreme date test",
            "planned_start": "9999-12-31T23:59:59.999999Z",
        },
    )
    assert response.status_code == 422, response.text
    assert workflow.get(case.intervention_id).to_dict() == before
    assert [event for event in app.state.audit_log.list_events() if event.event_type == "intervention.lifecycle.v1"] == audit_before


@pytest.mark.parametrize("source_days,settlement_days", [(21, 21), (35, 35), (21, 42)])
def test_priceops_handoff_action_outcome_maturity_sweep_and_durable_readback(
    tmp_path, source_days, settlement_days
) -> None:
    """PriceOps action -> Intervention approval/execution -> maturity sweep -> durable readback."""
    from modules.intervention.domain.lifecycle import (
        CALCULATION_VERSION,
        POLICY_VERSION,
        ControlGroupSpec,
    )
    from modules.priceops import (
        PriceConstraints,
        PriceElasticityEstimate,
        PriceOpsService,
        PricingPlanItem,
    )
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.repositories import (
        DurableLabelRegistry,
        DurablePriceOpsRepository,
    )

    engine = SqliteEngine(tmp_path / "priceops-action-outcome.db")
    try:
        store_id = "store-priceops-durable"
        tenant_id = "00000000-0000-0000-0000-000000000001"
        _seed_store(engine, store_id=store_id)
        doc_store = SqliteDocumentStore(engine)
        intervention_repo = DurableInterventionRepository(doc_store)
        label_registry = DurableLabelRegistry(doc_store)
        audit_log = DurableAuditLog(engine)
        priceops_repo = DurablePriceOpsRepository(doc_store)

        workflow = InterventionWorkflow(
            repository=intervention_repo,
            audit_log=audit_log,
            label_hooks=[label_registry],
            priceops_repository=priceops_repo,
        )
        priceops = PriceOpsService(repository=priceops_repo)

        item = PricingPlanItem.create(
            store_id=store_id,
            machine_type="washer-20kg",
            constraints=PriceConstraints(
                unit_cost=3.0,
                current_price=5.0,
                margin_floor_ratio=0.2,
                max_increase_pct=0.2,
                max_decrease_pct=0.2,
                price_ladder_step=0.5,
            ),
            baseline_demand=1000.0,
            elasticity=PriceElasticityEstimate(
                elasticity_value=-1.2,
                confidence=0.85,
                prediction_origin_time=START,
            ),
            source_snapshot_ids=("snap-pos-001", "snap-pos-002"),
        )
        plan = priceops.create_plan(
            tenant_id=tenant_id,
            items=[item],
            correlation_id="corr-priceops-1",
            created_at=START,
            created_by="pricing-analyst",
        )
        sim = priceops.simulate(plan.plan_id, generated_at=START)
        opt = priceops.optimize(plan.plan_id, optimized_at=START)
        priceops.submit_for_approval(plan.plan_id, actor="pricing-analyst", occurred_at=START)
        priceops.approve(
            plan.plan_id,
            actor_id="pricing-approver",
            reason="margin guardrail verified",
            approved_at=START,
        )
        activation = priceops.activate(
            plan.plan_id,
            executor="ops-runner",
            correlation_id="corr-priceops-1",
            executed_at=EXEC_TIME,
        )
        priceops.start_observation(plan.plan_id, start_time=EXEC_TIME)
        eval_res = priceops.evaluate(
            plan.plan_id,
            actual_gross_margin=sim.expected_gross_margin + opt.total_incremental_gross_margin,
            measurement_method="did",
            evidence_level=EvidenceLevel.L3_DID_VALIDATED,
            outcome_window=(EXEC_TIME, EXEC_TIME + timedelta(days=21)),
            generated_at=MATURE_TIME,
        )

        from dataclasses import replace

        evaluation = replace(
            eval_res.evaluation,
            outcome_window=(EXEC_TIME, EXEC_TIME + timedelta(days=source_days)),
            label_maturity_time=EXEC_TIME + timedelta(days=settlement_days),
            generated_at=max(MATURE_TIME, EXEC_TIME + timedelta(days=source_days)),
        )
        priceops_repo.save_evaluation(evaluation)
        [label_entry] = priceops_repo.list_label_entries(plan.plan_id)
        label_deadline = max(evaluation.label_maturity_time, label_entry.label_maturity_time)
        mature_time = max(MATURE_TIME, label_deadline)

        # Consuming PriceOps handoff starts at CANDIDATE; approval cannot be bypassed.
        with workflow.verified_command_context(tenant_id=tenant_id, actor_subject_id="ops-runner"):
            case = workflow.open_case_from_priceops(
                handoff=activation.handoff,
                store_id=store_id,
                created_by="ops-runner",
                planned_start=START,
                planned_end=END,
                expected_outcome="lift store gross margin without constraint violation",
                tenant_id=tenant_id,
                dataset_version="sim-v2026.12",
                source_snapshot_ids=("snap-pos-001", "snap-pos-002"),
                action_version=activation.execution.execution_id,
                rollback_plan_id=activation.rollback_plan.rollback_plan_id,
                idempotency_key="handoff-idem-1",
            )
        assert case.status is InterventionStatus.CANDIDATE
        with pytest.raises(InterventionError, match="cannot execute"):
            workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)

        # Standard approval & execution.
        workflow.check_eligibility(case.intervention_id, eligible=True, actor="supervisor-a")
        workflow.propose_action(
            case.intervention_id,
            action_spec={"rollback_plan": activation.rollback_plan.rollback_plan_id},
            actor="pricing-analyst",
        )
        workflow.check_conflict(case.intervention_id, actor="pricing-analyst")
        workflow.submit_for_approval(case.intervention_id, actor="pricing-analyst")
        workflow.approve(case.intervention_id, actor="ops-manager", reason="approved price pilot")
        observing = workflow.execute(
            case.intervention_id,
            executor="ops-runner",
            executed_at=EXEC_TIME,
            correlation_id="corr-exec-1",
        )
        assert observing.status is InterventionStatus.OBSERVING

        # Collect PriceOps outcome with qualified matched controls.
        collected = workflow.collect_priceops_outcome(
            case.intervention_id,
            evaluation=evaluation,
            actor="analyst-a",
            incremental_revenue=25_000.0,
            has_control_group=True,
            pretrend_status=PretrendStatus.PASS,
            treatment_store_ids=(store_id,),
            control_store_ids=("store-ctrl-1", "store-ctrl-2"),
            control_group=ControlGroupSpec(
                control_store_ids=("store-ctrl-1", "store-ctrl-2"),
                matched_pairs=((store_id, "store-ctrl-1"),),
                matching_method="nearest_pre_average",
                pretrend_status=PretrendStatus.PASS,
            ),
            source_snapshot_ids=("snap-pos-003",),
            dataset_version="sim-v2026.12",
            action_version=activation.execution.execution_id,
            tenant_id=tenant_id,
            idempotency_key="outcome-priceops-1",
            correlation_id="corr-outcome-1",
        )
        assert collected.outcome is not None
        assert collected.outcome.action_ref == plan.plan_id
        assert collected.outcome.action_version == activation.execution.execution_id
        assert collected.outcome.exposure is not None
        assert collected.outcome.exposure.external_delivery_executed is False
        assert collected.outcome.exposure.exploration_enabled is False
        assert collected.outcome.exposure.exposure_start == evaluation.outcome_window[0]
        assert collected.outcome.exposure.exposure_end == evaluation.outcome_window[1]
        persisted = intervention_repo.get(case.intervention_id).outcome
        assert persisted.source_outcome_window == evaluation.outcome_window
        assert persisted.source_label_maturity_time == label_deadline

        # Immature sweep does not evaluate or write a qualified label.
        early_sweep = run_observation_sweep(
            workflow,
            job_id="sweep-early",
            now=IMMATURE_TIME,
            tenant_id=tenant_id,
            auto_evaluate=True,
        )
        assert early_sweep.pending_ids == (case.intervention_id,)
        assert early_sweep.evaluated_ids == ()
        assert label_registry.get(case.intervention_id) is None

        # Explicit immature evaluate stays in EVALUATING, disqualified, and cannot close.
        immature_eval = workflow.evaluate_effect(
            case.intervention_id,
            actor="analyst-a",
            now=IMMATURE_TIME,
            tenant_id=tenant_id,
            correlation_id="corr-immature-1",
        )
        assert immature_eval.intervention.status is InterventionStatus.EVALUATING
        assert immature_eval.effect.observation_mature is False
        assert immature_eval.effect.outcome_qualified is False
        assert immature_eval.effect.can_claim_effect is False
        assert immature_eval.effect.can_claim_causal is False
        assert "observation_window_not_mature" in immature_eval.effect.disqualification_reasons

        if mature_time > MATURE_TIME:
            # The native 21+7-day window cannot override the source deadline.
            before_source_maturity = workflow.evaluate_effect(
                case.intervention_id, actor="analyst-a", now=MATURE_TIME, tenant_id=tenant_id,
            )
            assert before_source_maturity.intervention.status is InterventionStatus.EVALUATING
            assert not before_source_maturity.effect.observation_mature
            assert not before_source_maturity.effect.can_claim_effect
            assert not before_source_maturity.effect.can_claim_causal
            assert not before_source_maturity.effect.outcome_qualified
            assert not before_source_maturity.label.is_mature
            assert before_source_maturity.label.outcome_window_end == evaluation.outcome_window[1]
            assert before_source_maturity.label.label_maturity_time == mature_time
            event = audit_log.get_event(before_source_maturity.audit_event_id, tenant_id=tenant_id)
            assert event.metadata["observation_mature"] is False
            assert event.metadata["label_maturity_time"] == mature_time.isoformat()
            assert not workflow.query_action_outcomes(
                tenant_id=tenant_id, action_ref=plan.plan_id, label_matured_by=MATURE_TIME,
            )
            waiting = run_observation_sweep(
                workflow, job_id="source-pending", now=MATURE_TIME, auto_evaluate=True,
                tenant_id=tenant_id,
            )
            assert waiting.pending_ids == (case.intervention_id,)
            assert not waiting.evaluated_ids

        # Mature sweep finishes evaluation once and writes durable label & audit.
        events_before_mature = len(audit_log.list_events(tenant_id=tenant_id))
        mature_sweep = run_observation_sweep(
            workflow,
            job_id="sweep-mature",
            now=mature_time,
            tenant_id=tenant_id,
            auto_evaluate=True,
            expected_policy_version=POLICY_VERSION,
            expected_dataset_version="sim-v2026.12",
            correlation_id="corr-mature-1",
        )
        assert mature_sweep.matured_ids == (case.intervention_id,)
        assert mature_sweep.evaluated_ids == (case.intervention_id,)
        assert mature_sweep.qualified_ids == (case.intervention_id,)
        assert mature_sweep.disqualified_ids == ()
        events_after_mature = len(audit_log.list_events(tenant_id=tenant_id))
        assert events_after_mature == events_before_mature + 1

        # Repeat sweep is a strict no-op (result written once).
        repeat_sweep = run_observation_sweep(
            workflow,
            job_id="sweep-repeat",
            now=mature_time,
            tenant_id=tenant_id,
            auto_evaluate=True,
        )
        assert repeat_sweep.evaluated_ids == ()
        assert len(audit_log.list_events(tenant_id=tenant_id)) == events_after_mature

        # Read back from existing durable repositories by action, snapshot, window, calc version & audit.
        expected_calc = f"{CALCULATION_VERSION}|priceops:did"
        by_action = workflow.query_action_outcomes(
            tenant_id=tenant_id,
            action_ref=plan.plan_id,
            action_version=activation.execution.execution_id,
            snapshot_id="snap-pos-001",
            observation_start=EXEC_TIME,
            observation_end=mature_time,
            calculation_version=expected_calc,
            qualified_only=True,
            mature_only=True,
        )
        assert len(by_action) == 1
        readback = by_action[0]
        assert readback.intervention.status is InterventionStatus.COMPLETED
        assert readback.effect is not None and readback.effect.outcome_qualified is True
        assert readback.effect.evidence_level is EvidenceLevel.L3_DID_VALIDATED
        assert readback.label is not None
        assert readback.label.audit_event_id == readback.effect.audit_event_id
        assert readback.label.external_delivery_executed is False
        assert readback.label.outcome_window_start == evaluation.outcome_window[0]
        assert readback.label.outcome_window_end == evaluation.outcome_window[1]
        assert readback.label.label_maturity_time == max(
            observing.observation_window.maturity_time, evaluation.label_maturity_time,
        )
        assert readback.label.source_snapshot_ids == (
            "snap-pos-001",
            "snap-pos-002",
            "snap-pos-003",
        )

        by_audit = workflow.query_action_outcomes(
            tenant_id=tenant_id,
            audit_event_id=readback.effect.audit_event_id,
        )
        assert len(by_audit) == 1
        assert by_audit[0].intervention.intervention_id == case.intervention_id

        # Cross-tenant readback returns empty.
        assert (
            workflow.query_action_outcomes(
                tenant_id="00000000-0000-0000-0000-000000000099",
                action_ref=plan.plan_id,
            )
            == []
        )
    finally:
        engine.close()


def test_priceops_auto_collection_does_not_invent_revenue() -> None:
    from modules.priceops.domain.pricing import evaluate_effect as evaluate_price_effect
    from modules.priceops.infrastructure.repositories import InMemoryPriceOpsRepository

    workflow, registry = _new_workflow()
    case = workflow.open_case(store_id="store-001", kind=InterventionKind.PRICE_CHANGE,
        trigger_ref="alert-7788", expected_outcome="synthetic", planned_start=START, planned_end=END,
        created_by="ops-a", source_spec={
            "action_outcome_binding": {"action_ref": "price-source", "source_module": "priceops"}})
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops", executed_at=EXEC_TIME)
    repo = InMemoryPriceOpsRepository()
    evaluation = evaluate_price_effect(
        plan_id="price-source", baseline_gross_margin=100.0,
        expected_incremental_gross_margin=40.0, actual_gross_margin=140.0,
        outcome_window=(EXEC_TIME, EXEC_TIME + timedelta(days=35)),
        label_maturity_time=EXEC_TIME + timedelta(days=42), generated_at=MATURE_TIME,
        measurement_method="did",
    )
    repo.save_evaluation(evaluation)
    before = workflow.get(case.intervention_id)
    events_before = len(workflow.audit_log.list_events())
    result = run_observation_sweep(
        workflow, job_id="missing-revenue", now=EXEC_TIME + timedelta(days=43),
        auto_evaluate=True, priceops_repository=repo,
    )
    assert result.collected_ids == ()
    assert result.evaluated_ids == ()
    assert result.skipped_ids == (case.intervention_id,)
    assert "requires observed incremental revenue" in result.skip_reasons[case.intervention_id]
    assert workflow.get(case.intervention_id) == before
    assert len(workflow.audit_log.list_events()) == events_before
    assert registry.get(case.intervention_id) is None

    # Zero is an observed value, not missing data; never replace it with GM.
    kwargs = dict(
        evaluation=evaluation, actor="analyst", incremental_revenue=0.0,
        has_control_group=True, control_store_ids=("control-1",),
        pretrend_status=PretrendStatus.PASS, idempotency_key="price-revenue",
    )
    collected = workflow.collect_priceops_outcome(case.intervention_id, **kwargs)
    assert collected.outcome.incremental_revenue == 0.0
    assert collected.outcome.incremental_gross_margin == 40.0
    assert workflow.collect_priceops_outcome(case.intervention_id, **kwargs) == collected

    from dataclasses import replace

    for changed in (
        replace(evaluation, label_maturity_time=EXEC_TIME + timedelta(days=43)),
        replace(evaluation, outcome_window=(EXEC_TIME, EXEC_TIME + timedelta(days=36))),
    ):
        with pytest.raises(InterventionError, match="idempotency conflict"):
            workflow.collect_priceops_outcome(case.intervention_id, **{**kwargs, "evaluation": changed})
    waiting = run_observation_sweep(
        workflow, job_id="waiting-settlement", now=MATURE_TIME, auto_evaluate=True,
        priceops_repository=repo,
    )
    assert waiting.pending_ids == (case.intervention_id,)
    assert waiting.evaluated_ids == ()
    completed = run_observation_sweep(
        workflow, job_id="settled", now=EXEC_TIME + timedelta(days=42), auto_evaluate=True,
        priceops_repository=repo,
    )
    assert completed.qualified_ids == (case.intervention_id,)
    assert registry.get(case.intervention_id).incremental_revenue == 0.0
    assert registry.get(case.intervention_id).incremental_gross_margin == 40.0


@pytest.mark.parametrize("invalid_period,invalid_maturity", [
    ((EXEC_TIME - timedelta(days=1), END), END),
    ((END, EXEC_TIME), END),
    ((EXEC_TIME, END), EXEC_TIME),
    ((EXEC_TIME.replace(tzinfo=None), END), END),
    ((EXEC_TIME, END), END.replace(tzinfo=None)),
])
def test_priceops_rejects_invalid_source_period_without_writes(invalid_period, invalid_maturity) -> None:
    from modules.priceops.domain.pricing import evaluate_effect as evaluate_price_effect

    workflow, registry = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    before = workflow.execute(case.intervention_id, executor="ops", executed_at=EXEC_TIME)
    events_before = len(workflow.audit_log.list_events())
    evaluation = evaluate_price_effect(
        plan_id="price-source", baseline_gross_margin=100.0,
        expected_incremental_gross_margin=40.0, actual_gross_margin=140.0,
        outcome_window=invalid_period, label_maturity_time=invalid_maturity,
    )
    with pytest.raises(InterventionError, match="invalid source"):
        workflow.collect_priceops_outcome(
            case.intervention_id, evaluation=evaluation, actor="analyst", incremental_revenue=100.0,
        )
    assert workflow.get(case.intervention_id) == before
    assert len(workflow.audit_log.list_events()) == events_before
    assert registry.get(case.intervention_id) is None


@pytest.mark.parametrize(
    "control_count,control_ids,group_ids,qualified",
    [
        (0, ("control-store",), None, False),
        (0, (), ("control-store",), False),
        (1, ("control-store",), None, True),
        (2, (), (), False),
        (2, ("control-store",), (), False),
    ],
)
def test_control_population_qualification_and_evidence_share_one_decision(
    control_count, control_ids, group_ids, qualified
) -> None:
    from modules.intervention.domain.lifecycle import ControlGroupSpec

    workflow, registry = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops", executed_at=EXEC_TIME)
    workflow.collect_outcome(
        case.intervention_id,
        actor="analyst",
        incremental_revenue=100.0,
        incremental_gross_margin=40.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=control_count,
        control_store_ids=control_ids,
        control_group=(ControlGroupSpec(control_store_ids=group_ids)
            if group_ids is not None else None),
        evaluation_method=EvaluationMethod.DID,
        randomized=True,
    )
    result = workflow.evaluate_effect(
        case.intervention_id, actor="analyst", now=MATURE_TIME, replicated=True
    )
    assert result.effect.outcome_qualified is qualified
    assert result.effect.can_claim_causal is qualified
    assert result.effect.evidence_level is (
        EvidenceLevel.L5_POLICY_READY if qualified else EvidenceLevel.L1_BEFORE_AFTER
    )
    assert ("empty_control_group" in result.effect.disqualification_reasons) is not qualified
    assert registry.get(case.intervention_id).can_claim_causal is qualified
    event = next(event for event in workflow.audit_log.list_events()
        if event.event_id == result.audit_event_id)
    assert event.metadata["outcome_qualified"] is qualified
    assert event.metadata["can_claim_causal"] is qualified


def test_action_outcome_counterexamples_disqualify_and_block_causal_claims() -> None:
    """Counterexamples: no control, control overlap, concurrent promotion, and equipment outage."""
    from modules.intervention.domain.lifecycle import ConfounderEvent, ControlGroupSpec

    # 1. No control group -> disqualified, L1, INCONCLUSIVE.
    wf1, reg1 = _new_workflow()
    c_no_ctrl = _open_case(wf1, store_id="store-no-ctrl-ce")
    _drive_to_approved(wf1, c_no_ctrl.intervention_id)
    wf1.execute(c_no_ctrl.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    wf1.collect_outcome(
        c_no_ctrl.intervention_id,
        actor="analyst-a",
        incremental_revenue=15_000.0,
        incremental_gross_margin=6_000.0,
        has_control_group=False,
        pretrend_status=PretrendStatus.INCONCLUSIVE,
        treatment_store_count=1,
        control_store_count=0,
        evaluation_method=EvaluationMethod.BEFORE_AFTER,
    )
    res_no_ctrl = wf1.evaluate_effect(c_no_ctrl.intervention_id, actor="analyst-a", now=MATURE_TIME)
    assert res_no_ctrl.effect.outcome_qualified is False
    assert res_no_ctrl.effect.can_claim_causal is False
    assert res_no_ctrl.effect.recommendation is Recommendation.INCONCLUSIVE
    assert "no_control_group" in res_no_ctrl.effect.disqualification_reasons
    assert reg1.get(c_no_ctrl.intervention_id).outcome_qualified is False

    # 2. Control group overlaps treatment store -> disqualified, L1, INCONCLUSIVE.
    wf2, _ = _new_workflow()
    c_overlap = _open_case(wf2, store_id="store-ctrl-overlap")
    _drive_to_approved(wf2, c_overlap.intervention_id)
    wf2.execute(c_overlap.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    wf2.collect_outcome(
        c_overlap.intervention_id,
        actor="analyst-a",
        incremental_revenue=15_000.0,
        incremental_gross_margin=6_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=1,
        evaluation_method=EvaluationMethod.DID,
        treatment_store_ids=("store-ctrl-overlap",),
        control_store_ids=("store-ctrl-overlap",),
        control_group=ControlGroupSpec(
            control_store_ids=("store-ctrl-overlap",),
            pretrend_status=PretrendStatus.PASS,
        ),
    )
    res_overlap = wf2.evaluate_effect(c_overlap.intervention_id, actor="analyst-a", now=MATURE_TIME)
    assert res_overlap.effect.outcome_qualified is False
    assert res_overlap.effect.can_claim_causal is False
    assert res_overlap.effect.evidence_level is EvidenceLevel.L1_BEFORE_AFTER
    assert res_overlap.effect.recommendation is Recommendation.INCONCLUSIVE
    assert "control_overlaps_treatment" in res_overlap.effect.disqualification_reasons

    # 3. Concurrent promotion confounder -> capped at L2, disqualified, INCONCLUSIVE.
    wf3, reg3 = _new_workflow()
    c_promo = _open_case(wf3, store_id="store-promo-conf")
    _drive_to_approved(wf3, c_promo.intervention_id)
    wf3.execute(c_promo.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    wf3.collect_outcome(
        c_promo.intervention_id,
        actor="analyst-a",
        incremental_revenue=45_000.0,
        incremental_gross_margin=18_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=2,
        evaluation_method=EvaluationMethod.DID,
        treatment_store_ids=("store-promo-conf",),
        control_store_ids=("store-ctrl-a", "store-ctrl-b"),
        confounders=(
            ConfounderEvent(
                event_id="conf-promo-1",
                kind="concurrent_promotion",
                store_id="store-promo-conf",
                started_at=EXEC_TIME + timedelta(days=2),
                ended_at=EXEC_TIME + timedelta(days=5),
                description="weekend flash discount",
            ),
        ),
    )
    res_promo = wf3.evaluate_effect(c_promo.intervention_id, actor="analyst-a", now=MATURE_TIME)
    assert res_promo.effect.outcome_qualified is False
    assert res_promo.effect.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert res_promo.effect.can_claim_causal is False
    assert res_promo.effect.recommendation is Recommendation.INCONCLUSIVE
    assert "confounder:concurrent_promotion" in res_promo.effect.disqualification_reasons
    assert reg3.get(c_promo.intervention_id).confounders[0].event_id == "conf-promo-1"

    # 4. Overlapping executed PROMOTION intervention auto-detected as confounder.
    wf4, _ = _new_workflow()
    target = _open_case(wf4, store_id="store-overlap-promo")
    _drive_to_approved(wf4, target.intervention_id)
    wf4.execute(target.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    wf4.collect_outcome(
        target.intervention_id,
        actor="analyst-a",
        incremental_revenue=30_000.0,
        incremental_gross_margin=12_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=2,
        evaluation_method=EvaluationMethod.DID,
        treatment_store_ids=("store-overlap-promo",),
        control_store_ids=("store-ctrl-x", "store-ctrl-y"),
    )
    other_promo = wf4.open_case(
        store_id="store-overlap-promo",
        kind=InterventionKind.PROMOTION,
        trigger_ref="promo-overlap",
        expected_outcome="promo lift",
        planned_start=START,
        planned_end=END,
        created_by="mkt-a",
    )
    wf4.check_eligibility(other_promo.intervention_id, eligible=True, actor="mkt-a")
    wf4.propose_action(other_promo.intervention_id, action_spec={}, actor="mkt-a")
    wf4.check_conflict(
        other_promo.intervention_id,
        actor="ops-manager",
        allow_overlap=True,
        reason="overlap test",
    )
    wf4.submit_for_approval(other_promo.intervention_id, actor="mkt-a")
    wf4.approve(other_promo.intervention_id, actor="ops-manager", reason="approved")
    wf4.execute(
        other_promo.intervention_id,
        executor="ops-runner",
        executed_at=EXEC_TIME + timedelta(days=1),
    )
    res_auto_promo = wf4.evaluate_effect(
        target.intervention_id, actor="analyst-a", now=MATURE_TIME
    )
    assert res_auto_promo.effect.outcome_qualified is False
    assert res_auto_promo.effect.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert res_auto_promo.effect.can_claim_causal is False
    assert "confounder:concurrent_promotion" in res_auto_promo.effect.disqualification_reasons

    # 5. Equipment outage confounder -> capped at L2, disqualified, INCONCLUSIVE.
    wf5, _ = _new_workflow()
    c_outage = _open_case(wf5, store_id="store-outage")
    _drive_to_approved(wf5, c_outage.intervention_id)
    wf5.execute(c_outage.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)
    wf5.collect_outcome(
        c_outage.intervention_id,
        actor="analyst-a",
        incremental_revenue=10_000.0,
        incremental_gross_margin=4_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=2,
        evaluation_method=EvaluationMethod.DID,
        treatment_store_ids=("store-outage",),
        control_store_ids=("store-ctrl-1", "store-ctrl-2"),
    )
    res_outage = wf5.evaluate_effect(
        c_outage.intervention_id,
        actor="analyst-a",
        now=MATURE_TIME,
        extra_confounders=(
            ConfounderEvent(
                event_id="outage-washer-3",
                kind="equipment_outage",
                store_id="store-outage",
                started_at=EXEC_TIME + timedelta(days=4),
                ended_at=EXEC_TIME + timedelta(days=6),
                description="27kg washer compressor outage",
            ),
        ),
    )
    assert res_outage.effect.outcome_qualified is False
    assert res_outage.effect.evidence_level is EvidenceLevel.L2_MATCHED_DESCRIPTIVE
    assert res_outage.effect.can_claim_causal is False
    assert res_outage.effect.recommendation is Recommendation.INCONCLUSIVE
    assert "confounder:equipment_outage" in res_outage.effect.disqualification_reasons


def test_action_outcome_guards_idempotency_tenant_version_drift_and_no_bandit() -> None:
    """Reject bandit activation, cross-tenant, version drift, and conflicting replays."""
    from modules.intervention.domain.lifecycle import ActionExposure

    workflow, registry = _new_workflow()

    # Bandit activation is prohibited at handoff, open_case, propose_action, and outcome exposure.
    handoff = {
        "plan_id": "plan-bandit-1",
        "handoff_id": "handoff-bandit-1",
        "execution_id": "exec-bandit-1",
        "treatments": (),
        "label_registry_entry_id": "lbl-1",
        "correlation_id": "corr-1",
    }
    with pytest.raises(InterventionError, match="bandit exploration"):
        workflow.open_case_from_priceops(
            handoff=handoff,
            store_id="store-guard",
            created_by="creator-a",
            planned_start=START,
            planned_end=END,
            expected_outcome="test",
            exploration_enabled=True,
        )
    with pytest.raises(InterventionError, match="bandit exploration"):
        workflow.open_case(
            store_id="store-guard",
            kind=InterventionKind.PRICE_CHANGE,
            trigger_ref="t1",
            expected_outcome="test",
            planned_start=START,
            planned_end=END,
            created_by="creator-a",
            action_spec={"exploration_enabled": True},
        )

    # Idempotent PriceOps handoff replay & conflict rejection.
    case = workflow.open_case_from_priceops(
        handoff=handoff,
        store_id="store-guard",
        created_by="creator-a",
        planned_start=START,
        planned_end=END,
        expected_outcome="lift margin",
        tenant_id="tenant-alpha",
        dataset_version="ds-v1",
        source_snapshot_ids=("snap-1",),
        action_version="act-v1",
        idempotency_key="priceops-handoff-key",
    )
    replay_case = workflow.open_case_from_priceops(
        handoff=handoff,
        store_id="store-guard",
        created_by="creator-a",
        planned_start=START,
        planned_end=END,
        expected_outcome="lift margin",
        tenant_id="tenant-alpha",
        dataset_version="ds-v1",
        source_snapshot_ids=("snap-1",),
        action_version="act-v1",
        idempotency_key="priceops-handoff-key",
    )
    assert replay_case.intervention_id == case.intervention_id
    assert len(workflow.list_by_store("store-guard")) == 1

    with pytest.raises(InterventionError, match="idempotency conflict"):
        workflow.open_case_from_priceops(
            handoff=handoff,
            store_id="store-guard",
            created_by="creator-a",
            planned_start=START,
            planned_end=END,
            expected_outcome="lift margin",
            tenant_id="tenant-alpha",
            dataset_version="ds-v2-changed",
            source_snapshot_ids=("snap-1",),
            action_version="act-v1",
            idempotency_key="priceops-handoff-key",
        )

    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops-runner", executed_at=EXEC_TIME)

    # Bandit exposure rejected.
    with pytest.raises(InterventionError, match="bandit exploration"):
        workflow.collect_outcome(
            case.intervention_id,
            actor="analyst-a",
            incremental_revenue=1000.0,
            incremental_gross_margin=400.0,
            has_control_group=True,
            pretrend_status=PretrendStatus.PASS,
            treatment_store_count=1,
            control_store_count=1,
            evaluation_method=EvaluationMethod.DID,
            exposure=ActionExposure(
                source_module="priceops",
                action_ref="plan-bandit-1",
                action_version="act-v1",
                execution_id="exec-bandit-1",
                exploration_enabled=True,
            ),
        )

    # Cross-tenant collect rejected.
    with pytest.raises(InterventionError, match="cross-tenant"):
        workflow.collect_outcome(
            case.intervention_id,
            actor="analyst-a",
            incremental_revenue=1000.0,
            incremental_gross_margin=400.0,
            has_control_group=True,
            pretrend_status=PretrendStatus.PASS,
            treatment_store_count=1,
            control_store_count=1,
            evaluation_method=EvaluationMethod.DID,
            tenant_id="tenant-beta",
        )

    # Version drift rejections (policy, action_version, dataset_version, snapshot_ids).
    for kwargs in (
        {"expected_policy_version": "policy-drifted"},
        {"expected_action_version": "act-drifted"},
        {"expected_dataset_version": "ds-drifted"},
        {"expected_snapshot_ids": ("snap-different",)},
    ):
        with pytest.raises(InterventionError, match="version drift"):
            workflow.collect_outcome(
                case.intervention_id,
                actor="analyst-a",
                incremental_revenue=1000.0,
                incremental_gross_margin=400.0,
                has_control_group=True,
                pretrend_status=PretrendStatus.PASS,
                treatment_store_count=1,
                control_store_count=1,
                evaluation_method=EvaluationMethod.DID,
                tenant_id="tenant-alpha",
                **kwargs,
            )

    # Operator numbers cannot stand in for the bound PriceOps record, even when
    # they name its module; nothing is written before the source itself arrives.
    observing, events_before = workflow.get(case.intervention_id), workflow.audit_log.list_events()
    for claimed in ({}, {"source_module": "priceops"}, {"source_module": "manual", "source_record_sha256": "0" * 64}):
        with pytest.raises(InterventionError, match="source-bound"):
            workflow.collect_outcome(
                case.intervention_id,
                actor="analyst-a",
                incremental_revenue=999_999.0,
                incremental_gross_margin=999_999.0,
                has_control_group=True,
                pretrend_status=PretrendStatus.PASS,
                treatment_store_count=1,
                control_store_count=2,
                evaluation_method=EvaluationMethod.DID,
                tenant_id="tenant-alpha",
                **claimed,
            )
    assert workflow.get(case.intervention_id) == observing
    assert workflow.audit_log.list_events() == events_before

    # Valid source collect + idempotent replay + conflicting replay.
    source = {"source_module": "priceops", "source_record_sha256": "a" * 64}
    collected = workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=20_000.0,
        incremental_gross_margin=8_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=2,
        evaluation_method=EvaluationMethod.DID,
        treatment_store_ids=("store-guard",),
        control_store_ids=("ctrl-1", "ctrl-2"),
        tenant_id="tenant-alpha",
        idempotency_key="collect-idem-1",
        **source,
    )
    events_after_collect = len(workflow.audit_log.list_events())
    replay_collect = workflow.collect_outcome(
        case.intervention_id,
        actor="analyst-a",
        incremental_revenue=20_000.0,
        incremental_gross_margin=8_000.0,
        has_control_group=True,
        pretrend_status=PretrendStatus.PASS,
        treatment_store_count=1,
        control_store_count=2,
        evaluation_method=EvaluationMethod.DID,
        treatment_store_ids=("store-guard",),
        control_store_ids=("ctrl-1", "ctrl-2"),
        tenant_id="tenant-alpha",
        idempotency_key="collect-idem-1",
        **source,
    )
    assert replay_collect == collected
    assert len(workflow.audit_log.list_events()) == events_after_collect

    with pytest.raises(InterventionError, match="idempotency conflict"):
        workflow.collect_outcome(
            case.intervention_id,
            actor="analyst-a",
            incremental_revenue=99_999.0,
            incremental_gross_margin=8_000.0,
            has_control_group=True,
            pretrend_status=PretrendStatus.PASS,
            treatment_store_count=1,
            control_store_count=2,
            evaluation_method=EvaluationMethod.DID,
            treatment_store_ids=("store-guard",),
            control_store_ids=("ctrl-1", "ctrl-2"),
            tenant_id="tenant-alpha",
            idempotency_key="collect-idem-1",
            **source,
        )

    # A different key cannot replace the collected source result either.
    with pytest.raises(InterventionError, match="already collected"):
        workflow.collect_outcome(
            case.intervention_id,
            actor="analyst-a",
            incremental_revenue=99_999.0,
            incremental_gross_margin=8_000.0,
            has_control_group=True,
            pretrend_status=PretrendStatus.PASS,
            treatment_store_count=1,
            control_store_count=2,
            evaluation_method=EvaluationMethod.DID,
            tenant_id="tenant-alpha",
            idempotency_key="collect-idem-replacement",
            **source,
        )
    assert workflow.get(case.intervention_id) == collected

    # Cross-tenant & version-drift evaluate rejected.
    with pytest.raises(InterventionError, match="cross-tenant"):
        workflow.evaluate_effect(
            case.intervention_id,
            actor="analyst-a",
            now=MATURE_TIME,
            tenant_id="tenant-beta",
        )
    with pytest.raises(InterventionError, match="version drift"):
        workflow.evaluate_effect(
            case.intervention_id,
            actor="analyst-a",
            now=MATURE_TIME,
            tenant_id="tenant-alpha",
            expected_dataset_version="ds-drifted",
        )

    # Observation sweep skips foreign tenant with explicit reason, then evaluates matching tenant.
    foreign_sweep = run_observation_sweep(
        workflow,
        job_id="sweep-foreign",
        now=MATURE_TIME,
        tenant_id="tenant-beta",
        auto_evaluate=True,
    )
    assert foreign_sweep.evaluated_ids == ()
    assert case.intervention_id in foreign_sweep.skipped_ids
    assert foreign_sweep.skip_reasons[case.intervention_id] == "cross_tenant"

    ok_eval = workflow.evaluate_effect(
        case.intervention_id,
        actor="analyst-a",
        now=MATURE_TIME,
        tenant_id="tenant-alpha",
    )
    assert ok_eval.intervention.status is InterventionStatus.COMPLETED
    assert ok_eval.effect.outcome_qualified is True
    assert registry.get(case.intervention_id).outcome_qualified is True

    # Post-COMPLETED re-evaluation or new outcome writeback is rejected.
    with pytest.raises(InterventionError, match="cannot evaluate effect"):
        workflow.evaluate_effect(
            case.intervention_id,
            actor="analyst-a",
            now=MATURE_TIME,
            tenant_id="tenant-alpha",
        )
    with pytest.raises(InterventionError, match="cannot collect outcome"):
        workflow.collect_outcome(
            case.intervention_id,
            actor="analyst-a",
            incremental_revenue=25_000.0,
            incremental_gross_margin=9_000.0,
            has_control_group=True,
            pretrend_status=PretrendStatus.PASS,
            treatment_store_count=1,
            control_store_count=2,
            evaluation_method=EvaluationMethod.DID,
            tenant_id="tenant-alpha",
            idempotency_key="collect-idem-2",
            **source,
        )


@pytest.fixture
def priceops_native_handoff(tmp_path, monkeypatch, request):
    """Authenticated PriceOps commands, canonical masters, native SQL owner.

    Entirely synthetic isolated SQL proof, not external price execution.
    """
    from types import SimpleNamespace

    from fastapi import FastAPI

    from apps.api.app.routes.interventions import create_interventions_router
    from apps.api.app.routes.priceops import create_priceops_router
    from apps.api.oday_api.routes.feature_flags import create_feature_flags_router
    from apps.api.oday_api.security import dependencies
    from modules.opsboard.auth import AuthBoundaryConfig, AuthenticationBoundary
    from shared.api.errors import install_error_handlers
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.feature_flags import DurableFeatureFlagRegistry
    from shared.infrastructure.persistence.job_queue import DurableJobQueue
    from shared.infrastructure.persistence.repositories import (
        DurableBrandRepository,
        DurableLabelRegistry,
        DurablePriceOpsRepository,
        DurableStoreRepository,
    )
    from tests.integration.test_priceops_activation_feature_flag import (
        ISSUER,
        SIGNING_KEY,
        headers,
    )
    from tests.integration.test_priceops_command_authority import proposal

    parameter = getattr(request, "param", 2)
    backend = parameter.get("backend", "sqlite") if isinstance(parameter, dict) else "sqlite"
    count = parameter.get("count", 2) if isinstance(parameter, dict) else parameter
    path = tmp_path / "native-handoff.sqlite"
    tenant = "00000000-0000-0000-0000-000000000001"
    brand = "00000000-0000-0000-0000-000000000002"
    store_ids = ("native-store-a", "native-store-b")
    if backend == "postgresql":
        from shared.infrastructure.persistence.postgresql import PostgresEngine
        from tests.integration.test_postgresql_persistence import _provision_canonical_schema

        database = request.getfixturevalue("intake_blank_db")
        _provision_canonical_schema(database)
        def open_engine():
            return PostgresEngine(database.url(), validate_schema=False)
        store_ids = ("00000000-0000-0000-0000-00000000000a", "00000000-0000-0000-0000-00000000000b")
    else:
        def open_engine():
            return SqliteEngine(path)
    engine = open_engine()
    try:
        if backend == "postgresql":
            from shared.domain.models import AddressLocation, Brand, Store, Tenant
            from shared.infrastructure.persistence.repositories import (
                DurableAddressLocationRepository,
                DurableTenantRepository,
            )
            address = "00000000-0000-0000-0000-000000000003"
            DurableTenantRepository(engine).save_tenant(Tenant(tenant_id=tenant, tenant_name="Synthetic"))
            DurableBrandRepository(engine).save_brand(Brand(brand_id=brand, tenant_id=tenant,
                brand_code="SYNTHETIC", brand_name="Synthetic"))
            DurableAddressLocationRepository(engine).save_address(AddressLocation(address_id=address, raw_address="Synthetic"))
            for identity in store_ids:
                DurableStoreRepository(engine).save_store(Store(store_id=identity, tenant_id=tenant,
                    brand_id=brand, store_name="Synthetic", address_id=address))
        else:
            for identity in store_ids:
                _seed_store(engine, identity)
        store = SqliteDocumentStore(engine)
        audit = DurableAuditLog(engine)
        flags = DurableFeatureFlagRegistry(store)
        flags.initialize_defaults()
        queue = DurableJobQueue(engine, flags=flags)
        prices = DurablePriceOpsRepository(store)
        natives = DurableInterventionRepository(store)
        labels = DurableLabelRegistry(store)
        workflow = InterventionWorkflow(repository=natives, audit_log=audit, label_hooks=[labels])
        stores, brands = DurableStoreRepository(engine), DurableBrandRepository(engine)
        boundary = AuthenticationBoundary(AuthBoundaryConfig(
            issuer=ISSUER, audiences=frozenset({"activation-api"}),
            signing_keys={SIGNING_KEY.kid: SIGNING_KEY},
            principal_mappings={
                actor: {"roles": [role], "scope": {"tenant_id": scope_tenant}}
                for actor, role, scope_tenant in (
                    ("pricer", "pricing_manager", tenant),
                    ("reviewer", "pricing_manager", tenant),
                    ("operations", "operations_manager", tenant),
                    ("operations-b", "operations_manager", tenant),
                    ("supervisor", "regional_supervisor", tenant),
                    ("foreign-pricer", "pricing_manager", "foreign-tenant"),
                    ("admin-a", "platform_admin", tenant),
                    ("admin-b", "platform_admin", tenant),
                )
            } | {"adjuster": {"roles": ["operations_manager", "regional_supervisor"],
                "scope": {"tenant_id": tenant}}},
        ))
        monkeypatch.setattr(dependencies, "default_boundary", lambda: boundary)
        app = FastAPI()
        app.state.feature_flag_registry = flags
        app.state.job_queue = queue
        install_error_handlers(app)

        @app.middleware("http")
        async def correlation(request, call_next):
            request.state.correlation_id = request.headers.get("x-correlation-id", "00000000-0000-0000-0000-000000000004")
            return await call_next(request)

        app.include_router(create_feature_flags_router(
            registry=flags, audit_log=audit, boundary=boundary, queue=queue,
        ))
        app.include_router(create_priceops_router(
            repository=prices, audit_log=audit, job_queue=queue,
            require_durable_commands=True, runtime_mode="poc",
            store_repository=stores, brand_repository=brands, intervention_workflow=workflow,
        ))
        app.include_router(create_interventions_router(
            workflow=workflow, store_repository=stores, brand_repository=brands,
            label_registry=labels, job_queue=queue, require_durable_commands=True,
        ))
        client = TestClient(app, headers=headers("pricer"), raise_server_exceptions=False)
        body = proposal("durable-plan", store_id=store_ids[0], brand_id=brand)
        body["tenant_id"] = tenant
        body["items"][0]["source_snapshot_ids"] = ["synthetic-price-input-a"]
        if count == 2:
            body["items"].append({**body["items"][0], "item_id": "second-item",
                "store_id": store_ids[1], "source_snapshot_ids": ["synthetic-price-input-b"]})
        # A fixed-price item has no executed treatment and must not create a case.
        body["items"].append({**body["items"][0], "item_id": "unchanged-item",
            "machine_type": "washer", "min_price": 80, "max_price": 80})
        response = client.post("/priceops/plans", json=body)
        assert response.status_code == 201, response.text
        for suffix in ("simulate", "optimize", "submit"):
            response = client.post(f"/priceops/plans/durable-plan/{suffix}",
                json={"reason": "synthetic handoff preparation"})
            assert response.status_code == 200, response.text
        response = client.post("/priceops/plans/durable-plan/approve", headers=headers("reviewer"),
            json={"actor_id": "forged", "reason": "independent synthetic price approval"})
        assert response.status_code == 200, response.text
        yield SimpleNamespace(engine=engine, client=client, repository=prices, workflow=workflow,
            audit=audit, flags=flags, tenant=tenant, labels=labels, path=path, stores=store_ids, open_engine=open_engine)
    finally:
        engine.close()


def test_priceops_activate_native_candidates_are_atomic_scoped_and_replayable(priceops_native_handoff):
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from tests.integration.test_priceops_activation_feature_flag import (
        PLAN,
        enable_with_two_verified_admins,
        headers,
    )
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    before = effects(c.engine)
    body = {"executor": "forged", "executed_at": EXEC_TIME.isoformat()}
    denied = c.client.post(PLAN + "/activate", json=body)
    assert denied.status_code == 403
    assert effects(c.engine) == before and c.workflow.list_all() == []
    enable_with_two_verified_admins(c)
    before = effects(c.engine)
    denied = c.client.post(PLAN + "/activate", headers=headers("foreign-pricer"), json=body)
    assert denied.status_code == 404
    assert effects(c.engine) == before
    first = c.client.post(PLAN + "/activate", headers={"Idempotency-Key": "native-activation"}, json=body)
    assert first.status_code == 200, first.text
    payload = first.json()
    assert len(payload["intervention_ids"]) == 2
    cases = c.workflow.list_all()
    assert {case.store_id for case in cases} == {"native-store-a", "native-store-b"}
    assert len(payload["handoff"]["treatments"]) == 2
    for case in cases:
        assert case.status is InterventionStatus.CANDIDATE
        assert case.created_by == "pricer" and case.approval is None and case.execution is None
        assert case.outcome is None and c.labels.get(case.intervention_id) is None
        binding = case.action_spec["action_outcome_binding"]
        assert binding["execution_id"] == payload["execution"]["execution_id"]
        assert binding["handoff_id"] == payload["handoff"]["handoff_id"]
        assert binding["tenant_id"] == c.tenant and binding["exploration_enabled"] is False
        assert binding["external_delivery_executed"] is False
        assert binding["source_snapshot_ids"] == ["synthetic-price-input-" + case.store_id[-1]]
        readback = c.client.get("/interventions/" + case.intervention_id, headers=headers("operations"))
        assert readback.status_code == 200, readback.text
        assert readback.json()["action_spec"] == case.to_dict()["action_spec"]
        # A pricing role does not acquire native execution/approval permissions.
        refused = c.client.post(f"/interventions/{case.intervention_id}/execute", json={"executor": "forged"})
        assert refused.status_code == 403, refused.text
        events = [event for event in c.audit.list_events(tenant_id=c.tenant)
            if event.resource == f"intervention/{case.intervention_id}"]
        assert len(events) == 1 and events[0].action == "create"
        assert events[0].actor == "pricer"
        assert events[0].metadata["actor_evidence"] == "authenticated_principal.v1"

    before = effects(c.engine)
    replay = c.client.post(PLAN + "/activate", headers={"Idempotency-Key": "native-activation"}, json=body)
    assert replay.status_code == 200 and replay.json()["idempotent_replay"] is True
    assert replay.json()["intervention_ids"] == payload["intervention_ids"]
    assert replay.json()["audit_event_id"] == payload["audit_event_id"]
    assert effects(c.engine) == before and c.workflow.list_all() == cases
    # A separate durable reader, not the writer's in-memory object, sees the cases/audit.
    reopened = SqliteEngine(c.path)
    try:
        repository = DurableInterventionRepository(SqliteDocumentStore(reopened))
        for case in cases:
            assert repository.get(case.intervention_id) == case
        assert DurableAuditLog(reopened).verify_chain().ok
    finally:
        reopened.close()


@pytest.mark.parametrize("fault", ["second_case_write", "missing_lineage", "wrong_native_engine", "exploration"])
def test_priceops_activate_handoff_failure_rolls_back_business_audit_and_receipt(
    priceops_native_handoff, tmp_path, monkeypatch, fault,
):
    from dataclasses import replace

    from tests.integration.test_priceops_activation_feature_flag import (
        PLAN,
        enable_with_two_verified_admins,
    )
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    enable_with_two_verified_admins(c)
    other = None
    if fault == "second_case_write":
        original = c.workflow.repository.save
        count = 0

        def fail_second(case):
            nonlocal count
            count += 1
            if count == 2:
                raise RuntimeError("synthetic second native write failure")
            return original(case)

        monkeypatch.setattr(c.workflow.repository, "save", fail_second)
    elif fault == "missing_lineage":
        plan = c.repository.get_plan("durable-plan")
        c.repository.save_plan(replace(plan, items=tuple(
            replace(item, source_snapshot_ids=()) if item.store_id == "native-store-b" else item
            for item in plan.items)))
    elif fault == "wrong_native_engine":
        other = SqliteEngine(tmp_path / "unrelated-native.sqlite")
        c.workflow.repository = DurableInterventionRepository(SqliteDocumentStore(other))
    else:
        optimization = c.repository.get_optimization("durable-plan")
        # The real service rejects incomplete exploration authorization before
        # it can be activated; this is not an authorized bandit execution.
        c.repository.save_optimization(replace(optimization,
            solver_metadata={**optimization.solver_metadata, "exploration_enabled": True}))
    try:
        before = effects(c.engine)
        response = c.client.post(PLAN + "/activate", headers={"Idempotency-Key": "failed-native"},
            json={"executor": "forged", "executed_at": EXEC_TIME.isoformat()})
        assert response.status_code == (503 if fault == "wrong_native_engine" else 500 if fault == "second_case_write" else 422), response.text
        assert effects(c.engine) == before
        assert c.repository.get_execution("durable-plan") is None
        assert c.repository.get_plan("durable-plan").status.value == "approved_for_pilot"
        assert c.workflow.list_all() == []
    finally:
        if other is not None:
            other.close()


def _priceops_native_command(c, iid, route, extra, *, actor=None):
    """One real strict lifecycle command with its own freshly read context."""
    from tests.integration.test_priceops_activation_feature_flag import headers

    actor = actor or ("supervisor" if route in {"execute", "outcomes", "evaluate"} else "operations")
    context = c.client.get(f"/interventions/{iid}/command-context",
        params={"command": route}, headers=headers(actor))
    assert context.status_code == 200, context.text
    snapshot = context.json()
    return c.client.post(f"/interventions/{iid}/{route}", json={"actor": "forged", "executor": "forged", **extra,
        "expected_version": snapshot["version"], "command_context": snapshot,
        "expectedActorSubjectId": actor, "expectedTenantId": c.tenant},
        headers={**headers(actor), "Idempotency-Key": str(uuid4()),
            "If-Match": f'W/"{snapshot["version"]}"', "If-Actor-Match": actor,
            "x-correlation-id": str(uuid4())})


def _priceops_activate_and_observe(c, *, native_observe=True, activation=None, before_action=None):
    """Use authenticated native reads, contexts, independent approval and execution."""
    from tests.integration.test_priceops_activation_feature_flag import (
        PLAN,
        enable_with_two_verified_admins,
        headers,
    )

    enable_with_two_verified_admins(c)
    response = c.client.post(PLAN + "/activate", json={"executed_at": EXEC_TIME.isoformat(), **(activation or {})})
    assert response.status_code == 200, response.text
    ids = response.json()["intervention_ids"]
    response = c.client.post(PLAN + "/observation", json={"start_time": EXEC_TIME.isoformat()})
    assert response.status_code == 200, response.text
    if not native_observe:
        return ids
    for iid in ids:
        def command(route, extra, iid=iid):
            response = _priceops_native_command(c, iid, route, extra)
            assert response.status_code == 200, response.text

        for route, body in [("eligibility", {"eligible": True}), ("action", {"action_spec": {}}),
                ("conflict-check", {"allow_overlap": False}), ("submit", {})]:
            if route == "action" and before_action is not None:
                before_action(iid)
            command(route, body)
        read = c.client.get(f"/interventions/{iid}", headers=headers("operations"))
        assert read.status_code == 200, read.text
        value = read.json()
        response = c.client.post(f"/interventions/{iid}/approve", json={"action": "APPROVE",
            "reason": "Independent synthetic native approval after pricing handoff",
            "expected_version": value["version"], "expectedActorSubjectId": "operations",
            "expectedTenantId": c.tenant, "review_context": value["review_context"]},
            headers={**headers("operations"), "Idempotency-Key": str(uuid4()),
                "If-Match": f'W/"{value["version"]}"', "If-Actor-Match": "operations",
                "x-correlation-id": str(uuid4())})
        assert response.status_code == 200, response.text
        command("execute", {"executed_at": EXEC_TIME.isoformat()})
    return ids


def _priceops_observed_evaluation():
    return {"actual_gross_margin": 9000, "incremental_revenue": 127.5,
        "generated_at": (EXEC_TIME + timedelta(days=35)).isoformat(),
        "outcome_window_start": EXEC_TIME.isoformat(),
        "outcome_window_end": (EXEC_TIME + timedelta(days=35)).isoformat()}


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_priceops_evaluate_collects_observed_revenue_then_sweep_uses_source_maturity(priceops_native_handoff):
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.repositories import DurableLabelRegistry
    from tests.integration.test_priceops_activation_feature_flag import PLAN, headers
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    body = _priceops_observed_evaluation()
    request_headers = {"Idempotency-Key": "observed-evaluation", "x-correlation-id": "observed-source-evaluation"}
    response = c.client.post(PLAN + "/evaluate", json=body, headers=request_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["intervention_ids"] == [iid]
    source = c.repository.get_evaluation("durable-plan")
    assert source.store_ids == ("native-store-a",)
    assert source.store_results[0].incremental_revenue == 127.5
    case = c.workflow.get(iid)
    assert case.status is InterventionStatus.OBSERVING
    assert case.outcome.incremental_revenue == 127.5
    assert case.outcome.incremental_gross_margin == source.actual_incremental_gross_margin
    assert case.outcome.report_id == payload["evaluation"]["evaluation_id"]
    assert case.outcome.source_outcome_window == source.outcome_window
    assert case.outcome.source_label_maturity_time == source.label_maturity_time
    assert case.history[-1].actor == "pricer"
    assert c.labels.get(iid) is None
    events = c.audit.list_events(correlation_id=request_headers["x-correlation-id"], tenant_id=c.tenant)
    collected_events = [e for e in events if e.action == "collect_outcome"]
    assert len(collected_events) == 1
    assert collected_events[0].metadata["actor_evidence"] == "authenticated_principal.v1"
    before = effects(c.engine)
    replay = c.client.post(PLAN + "/evaluate", json=body, headers=request_headers)
    assert replay.status_code == 200 and replay.json()["idempotent_replay"] is True
    assert replay.json()["intervention_ids"] == [iid]
    assert replay.json()["audit_event_id"] == payload["audit_event_id"]
    assert effects(c.engine) == before and c.workflow.get(iid) == case
    conflict = c.client.post(PLAN + "/evaluate", json={**body, "incremental_revenue": 999}, headers=request_headers)
    assert conflict.status_code == 409 and effects(c.engine) == before
    denied = c.client.post(PLAN + "/evaluate", json=body, headers=headers("foreign-pricer"))
    assert denied.status_code == 404 and effects(c.engine) == before
    for day in (29, 35):
        sweep = run_observation_sweep(c.workflow, job_id=f"observed-price-{day}",
            now=EXEC_TIME + timedelta(days=day), tenant_id=c.tenant, auto_evaluate=True,
            priceops_repository=c.repository)
        if day == 29:
            assert sweep.pending_ids == (iid,) and not sweep.evaluated_ids
            assert c.labels.get(iid) is None
        else:
            assert sweep.evaluated_ids == sweep.disqualified_ids == (iid,)
            assert not sweep.collected_ids
    reader = SqliteEngine(c.path)
    try:
        store = SqliteDocumentStore(reader)
        saved = DurableInterventionRepository(store).get(iid)
        label = DurableLabelRegistry(store).get(iid)
        assert saved.outcome == case.outcome and saved.status is InterventionStatus.COMPLETED
        assert label.outcome_window_end == EXEC_TIME + timedelta(days=35)
        assert label.incremental_revenue == 127.5 and not label.can_claim_causal
        assert not label.outcome_qualified and "no_control_group" in label.disqualification_reasons
        assert any(e.event_id == label.audit_event_id for e in DurableAuditLog(reader).list_events(tenant_id=c.tenant))
        assert DurableAuditLog(reader).verify_chain().ok
    finally:
        reader.close()


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_priceops_native_commands_cannot_clear_or_replace_the_source_binding(priceops_native_handoff):
    """/action and /adjust share one refusal; an unchanged binding stays legal."""
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff

    def attack(iid):
        original = c.workflow.get(iid)
        spec = original.action_spec
        binding = spec["action_outcome_binding"]
        for changed in (
            {"action_outcome_binding": {}},
            {"action_outcome_binding": None},
            {"action_outcome_binding": {**binding, "handoff_id": ""}},
            {"action_outcome_binding": {**binding, "label_registry_entry_id": "other-label"}},
            {"action_outcome_binding": {**binding, "source_module": "manual"}},
            {"priceops_plan_id": "other-plan"},
            {"priceops_handoff_id": None},
            {"priceops_execution_id": "other-execution"},
            {"label_registry_entry_id": "other-label"},
        ):
            before = effects(c.engine)
            refused = _priceops_native_command(c, iid, "action", {"action_spec": changed})
            assert refused.status_code == 422, (changed, refused.text)
            assert "source binding" in refused.text
            assert effects(c.engine) == before and c.workflow.get(iid) == original

    [iid] = _priceops_activate_and_observe(c, before_action=attack)
    observing = c.workflow.get(iid)
    before = effects(c.engine)
    refused = _priceops_native_command(c, iid, "adjust", {"reason": "strip the pricing source",
        "action_spec": {"action_outcome_binding": {}}}, actor="adjuster")
    assert refused.status_code == 422 and "source binding" in refused.text, refused.text
    with pytest.raises(InterventionError, match="source binding"):
        c.workflow.adjust_case(iid, actor="supervisor", reason="strip the pricing source",
            action_spec={"action_outcome_binding": {}})
    assert effects(c.engine) == before and c.workflow.get(iid) == observing


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_manual_outcomes_neither_preempt_nor_overwrite_a_priceops_source(priceops_native_handoff):
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.repositories import DurableLabelRegistry
    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    manual = {"incremental_revenue": 999999, "incremental_gross_margin": 999999, "has_control_group": True,
        "pretrend_status": "PASS", "treatment_store_count": 1, "control_store_count": 4,
        "evaluation_method": "DID"}

    def refused():
        case, before = c.workflow.get(iid), effects(c.engine)
        response = _priceops_native_command(c, iid, "outcomes", manual)
        assert response.status_code == 422, response.text
        assert "source-bound" in response.text
        assert effects(c.engine) == before and c.workflow.get(iid) == case

    refused()  # Before the source: the single result slot must stay free.
    response = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert response.status_code == 200, response.text
    collected = c.workflow.get(iid).outcome
    refused()  # After the source: its report identity and digest survive.
    completed = _priceops_native_command(c, iid, "evaluate",
        {"now": (EXEC_TIME + timedelta(days=35)).isoformat()})
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "COMPLETED"
    reader = SqliteEngine(c.path)
    try:
        store = SqliteDocumentStore(reader)
        saved, label = DurableInterventionRepository(store).get(iid), DurableLabelRegistry(store).get(iid)
        assert saved.outcome == collected and saved.outcome.source_record_sha256
        assert saved.outcome.report_id == label.report_id == response.json()["evaluation"]["evaluation_id"]
        assert label.incremental_revenue == 127.5 and not label.can_claim_causal
        actions = [event.action for event in DurableAuditLog(reader).list_events(tenant_id=c.tenant)
            if event.resource == f"intervention/{iid}"]
        assert actions.count("collect_outcome") == actions.count("evaluate_effect") == 1
        assert DurableAuditLog(reader).verify_chain().ok
    finally:
        reader.close()


def _open_manual(c, *, kind="PRICE_CHANGE", store=None, key="manual-price", action_spec=None):
    from tests.integration.test_priceops_activation_feature_flag import headers

    return c.client.post("/interventions", json={"store_id": store or c.stores[1], "kind": kind,
        "trigger_ref": "priceops:durable-plan", "expected_outcome": "operator measured price effect",
        "planned_start": START.isoformat(), "planned_end": END.isoformat(), "created_by": "forged",
        **({} if action_spec is None else {"action_spec": action_spec})},
        headers={**headers("operations"), "Idempotency-Key": key})


def _execute_manual(c, *, executed_at=EXEC_TIME, refused_action=None, **opening):
    """An unbound case through the authenticated routes, up to observation."""
    from tests.integration.test_priceops_activation_feature_flag import headers

    opened = _open_manual(c, **opening)
    assert opened.status_code == 201, opened.text
    iid = opened.json()["intervention_id"]
    for route, body, status in [("eligibility", {"eligible": True}, 200),
            *([("action", {"action_spec": refused_action}, 422)] if refused_action else []),
            ("action", {"action_spec": {"discount": 5}}, 200),
            ("conflict-check", {"allow_overlap": True, "reason": "Synthetic overlap under test"}, 200),
            ("submit", {}, 200)]:
        response = _priceops_native_command(c, iid, route, body)
        assert response.status_code == status, (route, response.text)
    value = c.client.get(f"/interventions/{iid}", headers=headers("operations-b")).json()
    approved = c.client.post(f"/interventions/{iid}/approve", json={"action": "APPROVE",
        "reason": "Independent synthetic manual price approval", "expected_version": value["version"],
        "expectedActorSubjectId": "operations-b", "expectedTenantId": c.tenant,
        "review_context": value["review_context"]}, headers={**headers("operations-b"),
            "Idempotency-Key": str(uuid4()), "If-Match": f'W/"{value["version"]}"',
            "If-Actor-Match": "operations-b", "x-correlation-id": str(uuid4())})
    assert approved.status_code == 200, approved.text
    executed = _priceops_native_command(c, iid, "execute", {"executed_at": executed_at.isoformat()})
    assert executed.status_code == 200, executed.text
    return iid


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_unbound_manual_price_case_keeps_operator_outcomes_next_to_priceops(priceops_native_handoff):
    """The source guard is about bound cases, not about PRICE_CHANGE itself."""
    c = priceops_native_handoff
    iid = _execute_manual(c, refused_action={"action_outcome_binding": {"source_module": "priceops",
        "action_ref": "durable-plan", "handoff_id": "forged-handoff"}})
    for revenue in (10, 20):  # Operators may still correct an unbound observation.
        collected = _priceops_native_command(c, iid, "outcomes", {"incremental_revenue": revenue,
            "incremental_gross_margin": revenue / 2, "evaluation_method": "BEFORE_AFTER"})
        assert collected.status_code == 200, collected.text
        assert collected.json()["outcome"]["incremental_revenue"] == revenue
    completed = _priceops_native_command(c, iid, "evaluate", {"now": (EXEC_TIME + timedelta(days=30)).isoformat()})
    assert completed.status_code == 200 and completed.json()["status"] == "COMPLETED", completed.text
    label = c.labels.get(iid)
    assert label.incremental_revenue == 20
    # An operator's figure is not published under the pricing module's name.
    assert label.source_module == "intervention" and label.action_ref == ""


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_manual_case_cannot_be_opened_with_a_pricing_identity(priceops_native_handoff):
    """Creation is a caller boundary too; only the handoff supplies these fields."""
    from dataclasses import replace

    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    binding = c.workflow.get(iid).action_spec["action_outcome_binding"]
    unproven = {key: binding[key] for key in ("source_module", "action_ref", "action_version", "source_snapshot_ids")}
    before = effects(c.engine)
    for number, spec in enumerate(({"action_outcome_binding": unproven}, {"action_outcome_binding": binding},
            {"action_outcome_binding": {}}, {"action_outcome_binding": None}, {"priceops_plan_id": "durable-plan"},
            {"priceops_handoff_id": binding["handoff_id"]}, {"priceops_execution_id": binding["execution_id"]},
            {"label_registry_entry_id": binding["label_registry_entry_id"]})):
        refused = _open_manual(c, store=c.stores[0], key=f"forged-{number}", action_spec=spec)
        assert refused.status_code == 422 and "source binding" in refused.text, (spec, refused.text)
        assert effects(c.engine) == before
    # A row that already claims the plan without its handoff stays refused, and
    # neither it nor an honest manual case takes the plan's place.
    honest = _open_manual(c, store=c.stores[0], key="honest")
    assert honest.status_code == 201, honest.text
    claimed = _execute_manual(c, store=c.stores[0], key="claimed")
    case = c.workflow.get(claimed)
    c.workflow.repository.save(replace(case, version=case.version + 1,
        action_spec={**case.action_spec, "action_outcome_binding": unproven}))
    manual = _priceops_native_command(c, claimed, "outcomes", {"incremental_revenue": 999999,
        "incremental_gross_margin": 999999, "has_control_group": True, "pretrend_status": "PASS",
        "treatment_store_count": 1, "control_store_count": 4, "evaluation_method": "DID"})
    assert manual.status_code == 422 and "source-bound" in manual.text, manual.text
    collected = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert collected.status_code == 200 and collected.json()["intervention_ids"] == [iid], collected.text
    assert c.workflow.get(claimed).outcome is None and c.labels.get(claimed) is None


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_adjusting_a_priceops_case_is_refused_so_its_result_keeps_one_recipient(priceops_native_handoff):
    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    case, before = c.workflow.get(iid), effects(c.engine)
    events = len(c.audit.list_events(tenant_id=c.tenant))
    for body in ({"reason": "only a reason"}, {"reason": "new discount", "action_spec": {"discount": 8}},
            {"reason": "same source", "action_spec": dict(case.action_spec)}):
        refused = _priceops_native_command(c, iid, "adjust", body, actor="adjuster")
        assert refused.status_code == 422 and "source binding" in refused.text, refused.text
        assert effects(c.engine) == before and c.workflow.get(iid) == case
    assert not [e for e in c.audit.list_events(tenant_id=c.tenant)[events:]
        if e.event_type == "intervention.lifecycle.v1"]
    assert [item.intervention_id for item in c.workflow.list_by_store(case.store_id)] == [iid]
    collected = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert collected.status_code == 200 and collected.json()["intervention_ids"] == [iid], collected.text
    # A case without a source still follows the original stop-and-recreate path.
    manual = _execute_manual(c)
    adjusted = _priceops_native_command(c, manual, "adjust", {"reason": "operator correction"}, actor="adjuster")
    assert adjusted.status_code == 200 and adjusted.json()["original_status"] == "STOPPED", adjusted.text


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_a_future_evaluation_time_cannot_settle_a_label_early(priceops_native_handoff, monkeypatch):
    from modules.intervention.application import workflow as workflow_module
    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    deadline = datetime.now(UTC) + timedelta(days=1)
    [iid] = _priceops_activate_and_observe(c, activation={"label_maturity_time": deadline.isoformat()})
    response = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert response.status_code == 200, response.text
    case, before = c.workflow.get(iid), effects(c.engine)
    refused = _priceops_native_command(c, iid, "evaluate", {"now": deadline.isoformat()})
    assert refused.status_code == 422 and "server clock" in refused.text, refused.text
    with pytest.raises(InterventionError, match="server clock"):
        run_observation_sweep(c.workflow, job_id="early", now=deadline, tenant_id=c.tenant, auto_evaluate=True,
            priceops_repository=c.repository)
    with pytest.raises(InterventionError, match="timezone"):
        c.workflow.evaluate_effect(iid, actor="worker", tenant_id=c.tenant, now=MATURE_TIME.replace(tzinfo=None))
    assert effects(c.engine) == before and c.workflow.get(iid) == case and c.labels.get(iid) is None
    # Looking back, and evaluating now, stay legal; neither has settled.
    for now in (MATURE_TIME.isoformat(), None):
        early = _priceops_native_command(c, iid, "evaluate", {"now": now})
        assert early.status_code == 200 and early.json()["status"] == "EVALUATING", early.text
        assert early.json()["label"]["is_mature"] is False
    with monkeypatch.context() as patch:  # The same request, once the day has come.
        patch.setattr(workflow_module, "datetime", _clock(deadline + timedelta(minutes=1)))
        settled = _priceops_native_command(c, iid, "evaluate", {"now": deadline.isoformat()})
    assert settled.status_code == 200 and settled.json()["status"] == "COMPLETED", settled.text
    label = c.labels.get(iid)
    assert label.is_mature and label.label_maturity_time == deadline
    [event] = [e for e in c.audit.list_events(tenant_id=c.tenant) if e.event_id == label.audit_event_id]
    assert event.metadata["observation_mature"] is True


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
@pytest.mark.parametrize("ending", ["stop", "rollback"])
def test_a_promotion_that_ran_still_confounds_after_it_is_ended(priceops_native_handoff, ending):
    """Ending a promotion does not take its days back out of the figures."""
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.repositories import DurableLabelRegistry

    c = priceops_native_handoff
    target = _execute_manual(c)
    promotion = _execute_manual(c, kind="PROMOTION", key="promotion", executed_at=EXEC_TIME + timedelta(days=1))
    collected = _priceops_native_command(c, target, "outcomes", {"incremental_revenue": 30000,
        "incremental_gross_margin": 12000, "has_control_group": True, "pretrend_status": "PASS",
        "treatment_store_count": 1, "control_store_count": 2, "evaluation_method": "DID"})
    assert collected.status_code == 200, collected.text
    ended = _priceops_native_command(c, promotion, ending, {"reason": "ended before the target is evaluated"},
        actor="supervisor")
    assert ended.status_code == 200, ended.text
    evaluated = _priceops_native_command(c, target, "evaluate", {"now": MATURE_TIME.isoformat()})
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["effect"]["evidence_level"] == "L2"
    reader = SqliteEngine(c.path)
    try:
        label = DurableLabelRegistry(SqliteDocumentStore(reader)).get(target)
        assert label.is_mature and not label.outcome_qualified and not label.can_claim_causal
        assert label.disqualification_reasons == ("confounder:concurrent_promotion",)
        [confounder] = label.confounders
        assert confounder.source_ref == promotion and confounder.started_at == EXEC_TIME + timedelta(days=1)
        [event] = [e for e in DurableAuditLog(reader).list_events(tenant_id=c.tenant)
            if e.event_id == label.audit_event_id]
        assert event.metadata["confounder_ids"] == [f"overlap:{promotion}"]
        assert event.metadata["outcome_qualified"] is False
    finally:
        reader.close()


@pytest.mark.parametrize("ended_day,overlaps", [(-3, False), (2, True), (60, True), (None, True)])
def test_ended_promotion_confounds_only_while_it_was_in_force(monkeypatch, ended_day, overlaps) -> None:
    """Executed five days before the target; the end date decides, not the status."""
    from modules.intervention.domain import lifecycle

    workflow, registry = _new_workflow()
    promotion = workflow.open_case(store_id="store-001", kind=InterventionKind.PROMOTION, trigger_ref="promo",
        expected_outcome="promo lift", planned_start=START - timedelta(days=5), planned_end=END, created_by="mkt-a")
    _drive_to_approved(workflow, promotion.intervention_id)
    workflow.execute(promotion.intervention_id, executor="ops", executed_at=EXEC_TIME - timedelta(days=5))
    if ended_day is not None:
        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "datetime", _clock(EXEC_TIME + timedelta(days=ended_day)))
            workflow.stop(promotion.intervention_id, actor="ops", reason="promotion ended")
    target = _open_case(workflow)
    workflow.check_eligibility(target.intervention_id, eligible=True, actor="a")
    workflow.propose_action(target.intervention_id, action_spec={}, actor="a")
    workflow.check_conflict(target.intervention_id, actor="a", allow_overlap=True, reason="overlap under test")
    workflow.submit_for_approval(target.intervention_id, actor="a")
    workflow.approve(target.intervention_id, actor="ops-manager", reason="approved")
    workflow.execute(target.intervention_id, executor="ops", executed_at=EXEC_TIME)
    workflow.collect_outcome(target.intervention_id, actor="analyst", incremental_revenue=30_000.0,
        incremental_gross_margin=12_000.0, has_control_group=True, pretrend_status="PASS",
        treatment_store_count=1, control_store_count=2, evaluation_method="DID")
    result = workflow.evaluate_effect(target.intervention_id, actor="analyst", now=MATURE_TIME)
    assert result.effect.outcome_qualified is not overlaps
    assert registry.get(target.intervention_id).can_claim_causal is not overlaps
    assert ("confounder:concurrent_promotion" in result.effect.disqualification_reasons) is overlaps


def test_treatment_stopped_before_it_started_was_never_exposed() -> None:
    workflow, _ = _new_workflow()
    case = _open_case(workflow)
    _drive_to_approved(workflow, case.intervention_id)
    workflow.execute(case.intervention_id, executor="ops", executed_at=datetime.now(UTC) + timedelta(days=3))
    assert workflow.stop(case.intervention_id, actor="ops", reason="cancelled").exposure_period() is None


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_days_before_the_price_execution_never_enter_its_result(priceops_native_handoff):
    """Native observation opened a day before the new price actually applied."""
    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    priced_at = EXEC_TIME + timedelta(days=1)
    [iid] = _priceops_activate_and_observe(c, activation={"executed_at": priced_at.isoformat()})
    assert c.workflow.get(iid).execution.executed_at == EXEC_TIME
    transport = {"Idempotency-Key": "priced-evaluation"}
    before, case = effects(c.engine), c.workflow.get(iid)
    refused = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation(), headers=transport)
    assert refused.status_code == 422 and "before the price execution" in refused.text, refused.text
    assert effects(c.engine) == before and c.workflow.get(iid) == case
    assert c.repository.get_evaluation("durable-plan") is None
    accepted = c.client.post(PLAN + "/evaluate", json={**_priceops_observed_evaluation(),
        "outcome_window_start": priced_at.isoformat()}, headers=transport)
    assert accepted.status_code == 200, accepted.text
    completed = _priceops_native_command(c, iid, "evaluate", {"now": (EXEC_TIME + timedelta(days=40)).isoformat()})
    assert completed.status_code == 200 and completed.json()["status"] == "COMPLETED", completed.text
    assert c.labels.get(iid).outcome_window_start == priced_at


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_measurement_method_is_refused_before_the_only_result_is_bound(priceops_native_handoff, blank):
    from dataclasses import replace

    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    body, transport = _priceops_observed_evaluation(), {"Idempotency-Key": "method-evaluation"}
    before, case = effects(c.engine), c.workflow.get(iid)
    refused = c.client.post(PLAN + "/evaluate", json={**body, "measurement_method": blank}, headers=transport)
    assert refused.status_code == 400 and "MEASUREMENT_METHOD_REQUIRED" in refused.text, refused.text
    assert effects(c.engine) == before and c.workflow.get(iid) == case
    accepted = c.client.post(PLAN + "/evaluate", json={**body, "measurement_method": " did "}, headers=transport)
    assert accepted.status_code == 200, accepted.text
    assert c.repository.get_evaluation("durable-plan").measurement_method == "did"
    # An evaluation stored by an earlier version is refused by the sweep too,
    # without filling the slot that its corrected record needs.
    collected, source = c.workflow.get(iid), c.repository.get_evaluation("durable-plan")
    c.workflow.repository.save(replace(collected, version=collected.version + 1, outcome=None))
    c.repository.save_evaluation(replace(source, measurement_method=blank))
    sweep = run_observation_sweep(c.workflow, job_id="blank-method", now=EXEC_TIME + timedelta(days=40),
        tenant_id=c.tenant, auto_evaluate=True, priceops_repository=c.repository)
    assert "measurement method" in sweep.skip_reasons[iid] and not sweep.collected_ids
    assert c.workflow.get(iid).outcome is None
    c.repository.save_evaluation(source)
    sweep = run_observation_sweep(c.workflow, job_id="stored-method", now=EXEC_TIME + timedelta(days=40),
        tenant_id=c.tenant, auto_evaluate=True, priceops_repository=c.repository)
    assert sweep.collected_ids == sweep.evaluated_ids == (iid,)
    assert c.labels.get(iid).measurement_method == "did"


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
@pytest.mark.parametrize("entry", ["api", "sweep"])
def test_priceops_activation_label_deadline_outlives_the_evaluated_window(priceops_native_handoff, entry):
    """Day 35 is the observed cut-off; the activation promised a day-60 label."""
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.repositories import DurableLabelRegistry
    from tests.integration.test_priceops_activation_feature_flag import PLAN

    c = priceops_native_handoff
    deadline = EXEC_TIME + timedelta(days=60)
    [iid] = _priceops_activate_and_observe(c, activation={"label_maturity_time": deadline.isoformat()})
    response = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert response.status_code == 200, response.text
    assert response.json()["evaluation"]["label_maturity_time"] == deadline.isoformat()
    collected = c.workflow.get(iid).outcome
    assert collected.source_outcome_window == (EXEC_TIME, EXEC_TIME + timedelta(days=35))
    assert collected.source_label_maturity_time == deadline

    def evaluate(day):
        now = EXEC_TIME + timedelta(days=day)
        if entry == "sweep":
            return run_observation_sweep(c.workflow, job_id=f"deadline-{day}", now=now, tenant_id=c.tenant,
                auto_evaluate=True, priceops_repository=c.repository)
        result = _priceops_native_command(c, iid, "evaluate", {"now": now.isoformat()})
        assert result.status_code == 200, result.text
        return result.json()

    for day in (35, 59):
        early = evaluate(day)
        if entry == "sweep":
            assert early.pending_ids == (iid,) and not early.evaluated_ids
            assert c.labels.get(iid) is None
        else:
            assert early["status"] == "EVALUATING" and early["effect"]["observation_mature"] is False
            assert early["effect"]["can_claim_effect"] is False and early["label"]["is_mature"] is False
            assert early["label"]["label_maturity_time"] == deadline.isoformat()
        assert c.workflow.get(iid).status is not InterventionStatus.COMPLETED
    evaluate(60)
    reader = SqliteEngine(c.path)
    try:
        store = SqliteDocumentStore(reader)
        saved, label = DurableInterventionRepository(store).get(iid), DurableLabelRegistry(store).get(iid)
        assert saved.status is InterventionStatus.COMPLETED and saved.outcome == collected
        assert label.is_mature and label.label_maturity_time == deadline
        assert label.outcome_window_end == EXEC_TIME + timedelta(days=35)
        # The label's own measured period finds it; settlement is asked separately.
        period = {"tenant_id": c.tenant, "action_ref": "durable-plan",
            "observation_start": label.outcome_window_start, "observation_end": label.outcome_window_end}
        [found] = c.workflow.query_action_outcomes(**period)
        assert found.intervention.intervention_id == iid and found.label == label
        assert c.workflow.query_action_outcomes(**period, label_matured_by=deadline) == [found]
        for narrower in ({"observation_end": label.outcome_window_end - timedelta(seconds=1)},
                {"observation_start": label.outcome_window_start + timedelta(seconds=1)},
                {"label_matured_by": deadline - timedelta(seconds=1)}):
            assert c.workflow.query_action_outcomes(**{**period, **narrower}) == []
        [event] = [e for e in DurableAuditLog(reader).list_events(tenant_id=c.tenant)
            if e.event_id == label.audit_event_id]
        assert event.metadata["label_maturity_time"] == deadline.isoformat()
        assert DurableAuditLog(reader).verify_chain().ok
    finally:
        reader.close()


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
@pytest.mark.parametrize("fault", ["generated_before_window_end", "window_before_execution", "window_in_the_future"])
def test_incompatible_priceops_times_are_refused_before_the_only_result_is_bound(priceops_native_handoff, fault):
    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    future = datetime.now(UTC) + timedelta(days=30)
    changed = {
        "generated_before_window_end": {"generated_at": (EXEC_TIME + timedelta(days=22)).isoformat()},
        "window_before_execution": {"outcome_window_start": (EXEC_TIME - timedelta(hours=9)).isoformat()},
        "window_in_the_future": {"outcome_window_end": future.isoformat(),
            "generated_at": (future + timedelta(days=1)).isoformat()},
    }[fault]
    transport = {"Idempotency-Key": "timed-evaluation"}
    before, case = effects(c.engine), c.workflow.get(iid)
    refused = c.client.post(PLAN + "/evaluate", json={**_priceops_observed_evaluation(), **changed}, headers=transport)
    assert refused.status_code == 422 and "outcome window" in refused.text, refused.text
    assert effects(c.engine) == before and c.workflow.get(iid) == case
    assert c.repository.get_evaluation("durable-plan") is None
    accepted = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation(), headers=transport)
    assert accepted.status_code == 200, accepted.text
    completed = _priceops_native_command(c, iid, "evaluate", {"now": (EXEC_TIME + timedelta(days=35)).isoformat()})
    assert completed.status_code == 200 and completed.json()["status"] == "COMPLETED", completed.text


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
@pytest.mark.parametrize("phase", ["collection", "evaluation"])
@pytest.mark.parametrize("fault", ["missing", "foreign_plan", "foreign_execution", "other_handoff_label", "deadline"])
def test_priceops_label_entry_identity_is_checked_at_collection_and_evaluation(
    priceops_native_handoff, phase, fault,
):
    from dataclasses import replace

    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    body, transport = _priceops_observed_evaluation(), {"Idempotency-Key": "label-identity"}
    if phase == "evaluation":
        assert c.client.post(PLAN + "/evaluate", json=body, headers=transport).status_code == 200
    [entry] = c.repository.list_label_entries("durable-plan")
    [handoff] = c.repository.list_handoffs("durable-plan")
    store = c.repository._store
    if fault == "missing":
        c.engine.execute("DELETE FROM durable_documents WHERE collection = ? AND doc_id = ?",
            (c.repository._LABELS, entry.entry_id))
    elif fault == "foreign_plan":
        store.put(c.repository._LABELS, entry.entry_id, replace(entry, plan_id="other-plan"), group_key="durable-plan")
    elif fault == "foreign_execution":
        c.repository.save_label_entry(replace(entry, execution_id="other-execution"))
    elif fault == "other_handoff_label":
        c.repository.save_label_entry(replace(entry, entry_id="other-label"))
        c.repository.save_handoff(replace(handoff, label_registry_entry_id="other-label"))
    else:
        c.repository.save_label_entry(replace(entry, label_maturity_time=EXEC_TIME + timedelta(days=90)))
    before, case = effects(c.engine), c.workflow.get(iid)
    if phase == "collection":
        response = c.client.post(PLAN + "/evaluate", json=body, headers=transport)
        if fault == "deadline":  # The current bound entry owns the deadline until collection.
            assert response.status_code == 200, response.text
            assert c.workflow.get(iid).outcome.source_label_maturity_time == EXEC_TIME + timedelta(days=90)
            return
    else:
        response = _priceops_native_command(c, iid, "evaluate",
            {"now": (EXEC_TIME + timedelta(days=36)).isoformat()})
    assert response.status_code == 422 and "source" in response.text, response.text
    assert effects(c.engine) == before and c.workflow.get(iid) == case
    assert c.labels.get(iid) is None


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
@pytest.mark.parametrize("fault", ["missing_revenue", "unapproved", "binding", "native_write", "native_audit", "source_audit", "receipt"])
def test_priceops_evaluation_handoff_refusal_or_failure_is_atomic_and_retryable(
    priceops_native_handoff, monkeypatch, fault,
):
    from dataclasses import replace

    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c, native_observe=fault != "unapproved")
    body = _priceops_observed_evaluation()
    if fault == "missing_revenue":
        body.pop("incremental_revenue")
    elif fault == "binding":
        case = c.workflow.get(iid)
        spec = {**case.action_spec, "action_outcome_binding": {
            **case.action_spec["action_outcome_binding"], "execution_id": "other-execution"}}
        c.workflow.repository.save(replace(case, action_spec=spec))
    elif fault == "native_write":
        original = c.workflow.repository.save_transition

        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("synthetic native outcome write failure")

        monkeypatch.setattr(c.workflow.repository, "save_transition", fail)
    elif fault in {"native_audit", "source_audit"}:
        original = c.audit.record

        def fail(event):
            result = original(event)
            if ((fault == "native_audit" and event.action == "collect_outcome")
                    or (fault == "source_audit" and event.event_type == "priceops.evaluated.v1")):
                raise RuntimeError("synthetic audit write failure")
            return result

        monkeypatch.setattr(c.audit, "record", fail)
    elif fault == "receipt":
        original = c.engine.execute

        def fail(sql, params=()):
            result = original(sql, params)
            if "UPDATE" in sql.upper() and "job" in sql and any(
                    isinstance(param, str) and '"intervention_ids"' in param for param in params):
                raise RuntimeError("synthetic evaluation receipt failure")
            return result

        monkeypatch.setattr(c.engine, "execute", fail)
    before, case = effects(c.engine), c.workflow.get(iid)
    response = c.client.post(PLAN + "/evaluate", json=body, headers={"Idempotency-Key": "retry-evaluation"})
    expected_status = 422 if fault in {"missing_revenue", "unapproved", "binding"} else 503 if fault == "receipt" else 500
    assert response.status_code == expected_status, response.text
    assert effects(c.engine) == before and c.workflow.get(iid) == case
    assert c.repository.get_evaluation("durable-plan") is None
    assert c.repository.get_plan("durable-plan").status.value == "observing"
    assert c.labels.get(iid) is None
    if fault in {"native_write", "native_audit", "source_audit", "receipt"}:
        if fault == "native_write":
            monkeypatch.setattr(c.workflow.repository, "save_transition", original)
        elif fault == "receipt":
            monkeypatch.setattr(c.engine, "execute", original)
        else:
            monkeypatch.setattr(c.audit, "record", original)
        retry = c.client.post(PLAN + "/evaluate", json=body, headers={"Idempotency-Key": "retry-evaluation"})
        assert retry.status_code == 200, retry.text
        assert c.workflow.get(iid).outcome.report_id == retry.json()["evaluation"]["evaluation_id"]


def test_priceops_multi_store_evaluation_never_replicates_an_aggregate(priceops_native_handoff):
    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    ids = _priceops_activate_and_observe(c, native_observe=False)
    before = effects(c.engine)
    response = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert response.status_code == 422 and response.json()["detail"] == "PRICEOPS_STORE_LEVEL_EVALUATION_REQUIRED"
    assert effects(c.engine) == before and c.repository.get_evaluation("durable-plan") is None
    assert all(c.workflow.get(iid).outcome is None for iid in ids)


def _priceops_store_actuals(c):
    """Unequal synthetic observations; baseline stays owned by the simulation."""
    simulation = c.repository.get_simulation("durable-plan")
    rows = []
    for store_id, revenue, delta in ((c.stores[0], 0.0, 150.0), (c.stores[1], 4500.0, -75.0)):
        baseline = sum(item.simulation.expected_gross_margin for item in simulation.items if item.store_id == store_id)
        rows.append({"store_id": store_id, "incremental_revenue": revenue,
            "actual_gross_margin": baseline + delta, "source_snapshot_ids": ["synthetic-observed-" + store_id[-1]]})
    return {**_priceops_observed_evaluation(), "store_actuals": rows,
        "actual_gross_margin": sum(row["actual_gross_margin"] for row in rows), "incremental_revenue": 4500.0}


def test_priceops_store_actuals_api_persists_unequal_values_and_replays_once(priceops_native_handoff):
    import hashlib
    import json

    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.repositories import (
        DurableLabelRegistry,
        DurablePriceOpsRepository,
    )
    from tests.integration.test_priceops_activation_feature_flag import PLAN, headers
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    ids = _priceops_activate_and_observe(c)
    body = _priceops_store_actuals(c)
    request_headers = {"Idempotency-Key": "store-observed", "x-correlation-id": "store-observed-source"}
    response = c.client.post(PLAN + "/evaluate", json=body, headers=request_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload["intervention_ids"]) == set(ids)
    expected = {"native-store-a": (0.0, 150.0), "native-store-b": (4500.0, -75.0)}
    reader = SqliteEngine(c.path)
    try:
        store = SqliteDocumentStore(reader)
        source = DurablePriceOpsRepository(store).get_evaluation("durable-plan")
        assert source.to_dict() == payload["evaluation"]
        digest = hashlib.sha256(json.dumps(payload["evaluation"], sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        assert source.actual_incremental_gross_margin == 75.0
        assert source.store_ids == ("native-store-a", "native-store-b")
        assert {row.store_id: (row.incremental_revenue, row.actual_incremental_gross_margin)
            for row in source.store_results} == expected
        native = DurableInterventionRepository(store)
        for iid in ids:
            case = native.get(iid)
            revenue, margin = expected[case.store_id]
            assert case.status is InterventionStatus.OBSERVING
            assert (case.outcome.incremental_revenue, case.outcome.incremental_gross_margin) == (revenue, margin)
            assert case.outcome.treatment_store_ids == (case.store_id,)
            assert case.outcome.report_id == source.evaluation_id
            assert case.outcome.source_outcome_window == source.outcome_window
            assert case.outcome.source_record_sha256 == digest
            assert case.to_dict()["outcome"]["source_record_sha256"] == digest
            [collected] = [event for event in DurableAuditLog(reader).list_events(tenant_id=c.tenant)
                if event.resource == f"intervention/{iid}" and event.action == "collect_outcome"]
            assert collected.metadata["source_record_sha256"] == digest
            assert "synthetic-observed-" + case.store_id[-1] in case.outcome.source_snapshot_ids
            assert "synthetic-observed-" + ("b" if case.store_id.endswith("a") else "a") not in case.outcome.source_snapshot_ids
        before = effects(c.engine)
        replay = c.client.post(PLAN + "/evaluate", json=body, headers=request_headers)
        assert replay.status_code == 200 and replay.json()["idempotent_replay"] is True
        assert replay.json()["audit_event_id"] == payload["audit_event_id"]
        assert effects(c.engine) == before
        changed = {**body, "store_actuals": [{**body["store_actuals"][0], "incremental_revenue": 1.0}, body["store_actuals"][1]]}
        conflict = c.client.post(PLAN + "/evaluate", json=changed, headers=request_headers)
        assert conflict.status_code == 409 and effects(c.engine) == before
        foreign = c.client.post(PLAN + "/evaluate", json=body, headers=headers("foreign-pricer"))
        assert foreign.status_code == 404 and effects(c.engine) == before
        early = run_observation_sweep(c.workflow, job_id="store-price-29", now=EXEC_TIME + timedelta(days=29),
            tenant_id=c.tenant, auto_evaluate=True, priceops_repository=c.repository)
        assert set(early.pending_ids) == set(ids) and not early.evaluated_ids
        mature = run_observation_sweep(c.workflow, job_id="store-price-35", now=EXEC_TIME + timedelta(days=35),
            tenant_id=c.tenant, auto_evaluate=True, priceops_repository=c.repository)
        assert set(mature.evaluated_ids) == set(mature.disqualified_ids) == set(ids)
        assert not mature.qualified_ids
        for iid in ids:
            case = native.get(iid)
            label = DurableLabelRegistry(store).get(iid)
            assert case.status is InterventionStatus.COMPLETED
            assert (label.incremental_revenue, label.incremental_gross_margin) == expected[case.store_id]
            assert not label.can_claim_causal and "no_control_group" in label.disqualification_reasons
            assert label.outcome_window_end == source.outcome_window[1]
            events = DurableAuditLog(reader).list_events(tenant_id=c.tenant)
            assert any(event.event_id == label.audit_event_id for event in events)
            assert len([event for event in events if event.resource == f"intervention/{iid}"
                and event.action == "collect_outcome"]) == 1
        after = effects(c.engine)
        again = c.client.post(PLAN + "/evaluate", json=body, headers=request_headers)
        assert again.status_code == 200 and again.json()["idempotent_replay"] is True
        assert effects(c.engine) == after
        assert DurableAuditLog(reader).verify_chain().ok
    finally:
        reader.close()


@pytest.mark.parametrize("priceops_native_handoff", [2, {"backend": "postgresql", "count": 2}], indirect=True)
def test_priceops_store_actuals_invalid_sets_and_second_write_are_atomic(priceops_native_handoff, monkeypatch):
    from copy import deepcopy

    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    ids = _priceops_activate_and_observe(c)
    body = _priceops_store_actuals(c)
    before = effects(c.engine)
    for fault in ("missing", "duplicate", "foreign", "no_revenue", "no_lineage", "margin_total", "revenue_total"):
        invalid = deepcopy(body)
        if fault == "missing":
            invalid["store_actuals"].pop()
        elif fault == "duplicate":
            invalid["store_actuals"][1] = invalid["store_actuals"][0]
        elif fault == "foreign":
            invalid["store_actuals"][1]["store_id"] = "unrelated-store"
        elif fault == "no_revenue":
            invalid["store_actuals"][0].pop("incremental_revenue")
        elif fault == "no_lineage":
            invalid["store_actuals"][0]["source_snapshot_ids"] = []
        elif fault == "margin_total":
            invalid["actual_gross_margin"] += 1
        else:
            invalid["incremental_revenue"] += 1
        denied = c.client.post(PLAN + "/evaluate", json=invalid, headers={"Idempotency-Key": "store-atomic"})
        assert denied.status_code == (422 if fault in {"no_revenue", "no_lineage"} else 400), (fault, denied.text)
        assert effects(c.engine) == before
        assert c.repository.get_evaluation("durable-plan") is None
        assert all(c.workflow.get(iid).outcome is None for iid in ids)
    original = c.workflow.repository.save_transition
    count = 0

    def fail_second(*args, **kwargs):
        nonlocal count
        result = original(*args, **kwargs)
        count += 1
        if count == 2:
            raise RuntimeError("synthetic second store outcome failure")
        return result

    monkeypatch.setattr(c.workflow.repository, "save_transition", fail_second)
    failed = c.client.post(PLAN + "/evaluate", json=body, headers={"Idempotency-Key": "store-atomic"})
    assert failed.status_code == 500, failed.text
    assert effects(c.engine) == before
    assert c.repository.get_evaluation("durable-plan") is None
    assert all(c.workflow.get(iid).outcome is None for iid in ids)
    monkeypatch.setattr(c.workflow.repository, "save_transition", original)
    retry = c.client.post(PLAN + "/evaluate", json=body, headers={"Idempotency-Key": "store-atomic"})
    assert retry.status_code == 200, retry.text
    assert set(retry.json()["intervention_ids"]) == set(ids)


@pytest.mark.parametrize("fault", ["same_id_content", "foreign_plan", "execution", "handoff", "snapshots", "missing_owner"])
def test_priceops_native_collection_verifies_canonical_source_without_writes(priceops_native_handoff, fault):
    from dataclasses import replace

    from modules.priceops.application.pricing import PriceOpsService
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    ids = _priceops_activate_and_observe(c)
    body = _priceops_store_actuals(c)
    source = PriceOpsService(repository=c.repository, runtime_mode="poc").evaluate("durable-plan",
        actual_gross_margin=body["actual_gross_margin"], incremental_revenue=body["incremental_revenue"],
        store_actuals=body["store_actuals"], generated_at=EXEC_TIME + timedelta(days=35),
        outcome_window=(EXEC_TIME, EXEC_TIME + timedelta(days=35))).evaluation
    case = c.workflow.get(ids[0])
    supplied = source
    if fault == "same_id_content":
        supplied = replace(source, store_results=tuple(replace(row, incremental_revenue=999) for row in source.store_results))
    elif fault == "foreign_plan":
        c.repository.save_plan(replace(c.repository.get_plan("durable-plan"), tenant_id="other-tenant"))
    elif fault == "execution":
        execution = c.repository.get_execution("durable-plan")
        c.repository.save_execution(replace(execution, executor="unverified-actor"))
    elif fault == "handoff":
        [handoff] = c.repository.list_handoffs("durable-plan")
        c.repository.save_handoff(replace(handoff, execution_id="other-execution"))
    elif fault == "snapshots":
        plan = c.repository.get_plan("durable-plan")
        c.repository.save_plan(replace(plan, items=tuple(replace(item, source_snapshot_ids=("other-input",)) for item in plan.items)))
    elif fault == "missing_owner":
        c.workflow.priceops_repository = None
    before = effects(c.engine)
    with pytest.raises(InterventionError, match="priceops .*source"):
        c.workflow.collect_priceops_outcome(case.intervention_id, evaluation=supplied,
            actor="observation-worker", tenant_id=c.tenant)
    assert effects(c.engine) == before
    assert all(c.workflow.get(iid).outcome is None and c.labels.get(iid) is None for iid in ids)


@pytest.mark.parametrize("entry", ["direct", "api", "sweep"])
@pytest.mark.parametrize("fault", ["revenue", "margin", "observed_snapshots", "window", "maturity", "method",
    "report_id", "foreign_plan", "execution", "handoff", "input_snapshots", "missing_owner",
    "reused_snapshot", "source_metadata", "removed_rows", "missing_digest"])
def test_priceops_evaluation_rechecks_source_after_collection_without_writes(priceops_native_handoff, entry, fault):
    """The native outcome is not continuing authority for a changed source."""
    from dataclasses import replace
    from uuid import uuid4

    from tests.integration.test_priceops_activation_feature_flag import PLAN, headers
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    ids = _priceops_activate_and_observe(c)
    response = c.client.post(PLAN + "/evaluate", json=_priceops_store_actuals(c))
    assert response.status_code == 200, response.text
    source = c.repository.get_evaluation("durable-plan")
    if entry == "api":
        # A previously authorized transport context is not source authority.
        context = c.client.get(f"/interventions/{ids[0]}/command-context",
            params={"command": "evaluate"}, headers=headers("supervisor"))
        assert context.status_code == 200, context.text
        snapshot = context.json()
    if fault in {"revenue", "margin", "observed_snapshots"}:
        field, value = {"revenue": ("incremental_revenue", 999.0),
            "margin": ("actual_incremental_gross_margin", 999.0),
            "observed_snapshots": ("source_snapshot_ids", ("changed-observation",))}[fault]
        c.repository.save_evaluation(replace(source, store_results=tuple(
            replace(row, **{field: value}) for row in source.store_results)))
    elif fault == "window":
        c.repository.save_evaluation(replace(source, outcome_window=(EXEC_TIME, EXEC_TIME + timedelta(days=45))))
    elif fault == "maturity":
        c.repository.save_evaluation(replace(source, label_maturity_time=EXEC_TIME + timedelta(days=45)))
    elif fault == "method":
        c.repository.save_evaluation(replace(source, measurement_method="changed-method"))
    elif fault == "report_id":
        c.repository.save_evaluation(replace(source, evaluation_id="changed-report"))
    elif fault == "foreign_plan":
        c.repository.save_plan(replace(c.repository.get_plan("durable-plan"), tenant_id="other-tenant"))
    elif fault == "execution":
        c.repository.save_execution(replace(c.repository.get_execution("durable-plan"), executor="changed-executor"))
    elif fault == "handoff":
        [handoff] = c.repository.list_handoffs("durable-plan")
        c.repository.save_handoff(replace(handoff, execution_id="changed-execution"))
    elif fault == "input_snapshots":
        plan = c.repository.get_plan("durable-plan")
        c.repository.save_plan(replace(plan, items=tuple(
            replace(item, source_snapshot_ids=("changed-input",)) for item in plan.items)))
    elif fault == "reused_snapshot":
        c.repository.save_evaluation(replace(source, store_results=tuple(
            replace(row, source_snapshot_ids=("synthetic-price-input-" + row.store_id[-1],))
            for row in source.store_results)))
    elif fault == "source_metadata":
        c.repository.save_evaluation(replace(source, generated_at=source.generated_at + timedelta(seconds=1)))
    elif fault == "removed_rows":
        margin = c.workflow.get(ids[0]).outcome.incremental_gross_margin
        c.repository.save_evaluation(replace(source, store_results=(), store_ids=(), actual_incremental_gross_margin=margin))
    elif fault == "missing_digest":
        for iid in ids:
            case = c.workflow.get(iid)
            c.workflow.repository.save(replace(case, outcome=replace(case.outcome, source_record_sha256="")))
        if entry == "api":
            # Mutating native bytes invalidates the old transport digest too.
            # Even a fresh context must not legitimize a missing source digest.
            context = c.client.get(f"/interventions/{ids[0]}/command-context",
                params={"command": "evaluate"}, headers=headers("supervisor"))
            assert context.status_code == 200, context.text
            snapshot = context.json()
    else:
        c.workflow.priceops_repository = None

    cases = [c.workflow.get(iid) for iid in ids]
    before = effects(c.engine)
    now = EXEC_TIME + timedelta(days=36)
    if entry == "direct":
        with pytest.raises(InterventionError, match="priceops .*source"):
            c.workflow.evaluate_effect(ids[0], actor="observation-worker", now=now, tenant_id=c.tenant)
    elif entry == "sweep":
        result = run_observation_sweep(c.workflow, job_id="changed-price-source", now=now,
            tenant_id=c.tenant, auto_evaluate=True, priceops_repository=c.repository)
        assert set(result.skipped_ids) == set(ids)
        assert not result.evaluated_ids and not result.qualified_ids and not result.collected_ids
        assert all("source" in result.skip_reasons[iid] for iid in ids)
    else:
        response = c.client.post(f"/interventions/{ids[0]}/evaluate", json={"actor": "forged", "now": now.isoformat(),
            "expected_version": snapshot["version"], "command_context": snapshot,
            "expectedActorSubjectId": "supervisor", "expectedTenantId": c.tenant},
            headers={**headers("supervisor"), "Idempotency-Key": str(uuid4()),
                "If-Match": f'W/"{snapshot["version"]}"', "If-Actor-Match": "supervisor",
                "x-correlation-id": str(uuid4())})
        assert response.status_code == 422, response.text
        assert "source" in response.json()["detail"]
    assert effects(c.engine) == before
    assert [c.workflow.get(iid) for iid in ids] == cases
    assert all(c.labels.get(iid) is None for iid in ids)


@pytest.mark.parametrize("priceops_native_handoff", [1], indirect=True)
def test_priceops_immature_retry_rechecks_original_source_digest(priceops_native_handoff):
    from dataclasses import replace

    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    response = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert response.status_code == 200, response.text
    source = c.repository.get_evaluation("durable-plan")
    early = c.workflow.evaluate_effect(iid, actor="observation-worker", tenant_id=c.tenant,
        now=EXEC_TIME + timedelta(days=29))
    assert early.intervention.status is InterventionStatus.EVALUATING and not early.label.is_mature
    c.repository.save_evaluation(replace(source, generated_at=source.generated_at + timedelta(seconds=1)))
    before, case, label = effects(c.engine), c.workflow.get(iid), c.labels.get(iid)
    with pytest.raises(InterventionError, match="priceops .*source"):
        c.workflow.evaluate_effect(iid, actor="observation-worker", tenant_id=c.tenant,
            now=EXEC_TIME + timedelta(days=36))
    assert effects(c.engine) == before and c.workflow.get(iid) == case and c.labels.get(iid) == label
    # Restoring the exact source permits the existing mature retry, not a new case.
    c.repository.save_evaluation(source)
    mature = c.workflow.evaluate_effect(iid, actor="observation-worker", tenant_id=c.tenant,
        now=EXEC_TIME + timedelta(days=36))
    assert mature.intervention.status is InterventionStatus.COMPLETED and mature.label.is_mature
    assert mature.intervention.outcome == early.intervention.outcome
    assert mature.label.outcome_window_end == source.outcome_window[1]


@pytest.mark.parametrize("priceops_native_handoff", [1, {"backend": "postgresql", "count": 1}], indirect=True)
@pytest.mark.parametrize("source_kind", ["plan", "execution", "handoff", "evaluation"])
def test_priceops_source_replacement_waits_through_native_evaluation(priceops_native_handoff, monkeypatch, source_kind):
    """Independent SQL writer cannot replace an already-verified source mid-write."""
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Event

    from shared.infrastructure.persistence.repositories import DurablePriceOpsRepository
    from tests.integration.test_priceops_activation_feature_flag import PLAN

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    response = c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation())
    assert response.status_code == 200, response.text
    source = c.repository.get_evaluation("durable-plan")
    plan = c.repository.get_plan("durable-plan")
    execution = c.repository.get_execution("durable-plan")
    [handoff] = c.repository.list_handoffs("durable-plan")
    reader = c.open_engine()
    writer = DurablePriceOpsRepository(SqliteDocumentStore(reader))
    checked, release, attempted, saved = Event(), Event(), Event(), Event()
    original = c.workflow._require_priceops_source

    def pause_after_verification(*args, **kwargs):
        original(*args, **kwargs)
        checked.set()
        assert release.wait(10), "consumer release timed out"

    def replace_source():
        attempted.set()
        if source_kind == "plan":
            writer.save_plan(replace(plan, tenant_id="changed-tenant"))
        elif source_kind == "execution":
            writer.save_execution(replace(execution, executor="changed-executor"))
        elif source_kind == "handoff":
            writer.save_handoff(replace(handoff, execution_id="changed-execution"))
        else:
            writer.save_evaluation(replace(source, generated_at=source.generated_at + timedelta(seconds=1)))
        saved.set()

    monkeypatch.setattr(c.workflow, "_require_priceops_source", pause_after_verification)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            consumer = pool.submit(c.workflow.evaluate_effect, iid, actor="observation-worker",
                now=EXEC_TIME + timedelta(days=35), tenant_id=c.tenant)
            try:
                assert checked.wait(10), "source verification was not reached"
                replacement = pool.submit(replace_source)
                assert attempted.wait(10)
                assert not saved.wait(0.25), "source changed before native label/audit committed"
            finally:
                release.set()
            result = consumer.result(timeout=10)
            replacement.result(timeout=10)
        assert result.intervention.status is InterventionStatus.COMPLETED
        assert saved.is_set()
        assert c.labels.get(iid).audit_event_id
        assert c.audit.verify_chain().ok
    finally:
        reader.close()


@pytest.mark.parametrize("priceops_native_handoff", [{"backend": "postgresql", "count": 1}], indirect=True)
def test_priceops_command_context_waits_for_source_before_locking_native(priceops_native_handoff, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from shared.infrastructure.persistence.repositories import DurablePriceOpsRepository
    from tests.integration.test_priceops_activation_feature_flag import headers

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    holder_engine, probe = c.open_engine(), c.open_engine()
    holder = DurablePriceOpsRepository(SqliteDocumentStore(holder_engine))
    held, release, attempting = Event(), Event(), Event()
    original = c.repository.source_transaction

    @contextmanager
    def mark_attempt(plan_id):
        attempting.set()
        with original(plan_id):
            yield

    def hold_source():
        with holder.source_transaction("durable-plan"):
            held.set()
            assert release.wait(10)

    monkeypatch.setattr(c.repository, "source_transaction", mark_attempt)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            holding = pool.submit(hold_source)
            try:
                assert held.wait(10)
                context = pool.submit(c.client.get, f"/interventions/{iid}/command-context",
                    params={"command": "evaluate"}, headers=headers("supervisor"))
                assert attempting.wait(10)
                # The waiting context must not own native rows already. This
                # third SQL handle would time out under the old reverse order.
                with probe.transaction():
                    probe.execute("SET LOCAL lock_timeout = '500ms'")
                    assert DurableInterventionRepository(SqliteDocumentStore(probe)).get(iid, for_update=True)
            finally:
                release.set()
            holding.result(timeout=10)
            response = context.result(timeout=10)
            assert response.status_code == 200, response.text
    finally:
        probe.close()
        holder_engine.close()


@pytest.mark.parametrize("priceops_native_handoff", [1, {"backend": "postgresql", "count": 1}], indirect=True)
def test_priceops_native_evaluation_failure_rolls_back_labels_audit_and_worm(priceops_native_handoff, tmp_path, monkeypatch):
    from shared.audit.worm import LocalAppendOnlyWormSink
    from tests.integration.test_priceops_activation_feature_flag import PLAN
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    [iid] = _priceops_activate_and_observe(c)
    assert c.client.post(PLAN + "/evaluate", json=_priceops_observed_evaluation()).status_code == 200
    original_case = c.workflow.get(iid)
    before, audits = effects(c.engine), c.audit.list_events()
    sink_path = tmp_path / "synthetic-outcome-worm"
    c.audit._worm_sink = LocalAppendOnlyWormSink(sink_path)
    record = c.audit.record

    def fail_after_audit(event):
        result = record(event)
        if event.action == "evaluate_effect":
            raise RuntimeError("synthetic native evaluation failure after audit/outbox append")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(c.audit, "record", fail_after_audit)
        with pytest.raises(RuntimeError, match="synthetic native evaluation failure"):
            c.workflow.evaluate_effect(iid, actor="observation-worker", tenant_id=c.tenant,
                now=EXEC_TIME + timedelta(days=35))
    assert effects(c.engine) == before
    assert c.audit.list_events() == audits
    assert c.workflow.get(iid) == original_case and c.labels.get(iid) is None
    assert list(sink_path.rglob("*.json")) == []
    result = c.workflow.evaluate_effect(iid, actor="observation-worker", tenant_id=c.tenant,
        now=EXEC_TIME + timedelta(days=35))
    assert c.labels.get(iid).audit_event_id == result.audit_event_id
    assert len([event for event in c.audit.list_events() if event.action == "evaluate_effect"]) == 1
    assert list(sink_path.rglob("*.json")) == []  # Durable delivery, not an external send.
    assert c.audit.verify_chain().ok


def test_priceops_sweep_reads_persisted_store_actuals_without_revenue_override(priceops_native_handoff):
    from dataclasses import replace

    from modules.priceops.application.pricing import PriceOpsService
    from shared.infrastructure.persistence.repositories import DurablePriceOpsRepository
    from tests.integration.test_priceops_atomic_commands import effects

    c = priceops_native_handoff
    ids = _priceops_activate_and_observe(c)
    body = _priceops_store_actuals(c)
    # The original source service can finish before a native collector runs.
    # A separate SQL reader, not a passed-in revenue override, feeds the worker.
    result = PriceOpsService(repository=c.repository, runtime_mode="poc").evaluate("durable-plan",
        actual_gross_margin=body["actual_gross_margin"], incremental_revenue=body["incremental_revenue"],
        store_actuals=body["store_actuals"], generated_at=EXEC_TIME + timedelta(days=35),
        outcome_window=(EXEC_TIME, EXEC_TIME + timedelta(days=35)))
    source = result.evaluation
    case = next(c.workflow.get(iid) for iid in ids if c.workflow.get(iid).store_id == "native-store-a")
    first, second = source.store_results
    for rows in ((), (first,), (first, first), (replace(first, store_id="other-store"), second),
            (replace(first, source_snapshot_ids=()), second)):
        before = effects(c.engine)
        with pytest.raises(InterventionError, match="priceops .*actuals"):
            c.workflow.collect_priceops_outcome(case.intervention_id, evaluation=replace(source, store_results=rows),
                actor="observation-worker", tenant_id=c.tenant)
        assert effects(c.engine) == before and c.workflow.get(case.intervention_id).outcome is None
    with pytest.raises(InterventionError, match="revenue differs"):
        c.workflow.collect_priceops_outcome(case.intervention_id, evaluation=source, incremental_revenue=999,
            actor="observation-worker", tenant_id=c.tenant)
    reader = SqliteEngine(c.path)
    try:
        source_repository = DurablePriceOpsRepository(SqliteDocumentStore(reader))
        assert source_repository.get_evaluation("durable-plan") == source
        early = run_observation_sweep(c.workflow, job_id="source-price-29", now=EXEC_TIME + timedelta(days=29),
            tenant_id=c.tenant, auto_evaluate=True, priceops_repository=source_repository)
        assert set(early.collected_ids) == set(early.pending_ids) == set(ids)
        assert not early.evaluated_ids
        for iid in ids:
            outcome = c.workflow.get(iid).outcome
            expected = (0.0, 150.0) if c.workflow.get(iid).store_id.endswith("a") else (4500.0, -75.0)
            assert (outcome.incremental_revenue, outcome.incremental_gross_margin) == expected
            assert c.labels.get(iid) is None
        mature = run_observation_sweep(c.workflow, job_id="source-price-35", now=EXEC_TIME + timedelta(days=35),
            tenant_id=c.tenant, auto_evaluate=True, priceops_repository=source_repository)
        assert set(mature.evaluated_ids) == set(mature.disqualified_ids) == set(ids)
        assert not mature.collected_ids
        before = effects(c.engine)
        replay = run_observation_sweep(c.workflow, job_id="source-price-replay", now=EXEC_TIME + timedelta(days=36),
            tenant_id=c.tenant, auto_evaluate=True, priceops_repository=source_repository)
        assert not replay.collected_ids and not replay.evaluated_ids
        assert effects(c.engine) == before
    finally:
        reader.close()
