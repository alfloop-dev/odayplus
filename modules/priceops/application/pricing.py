"""PriceOps application service.

Orchestrates the full plan lifecycle (ODP-MOD-06 §7): create → simulate →
optimize → approve → activate → observe → evaluate → continue/adjust/stop/
rollback. Every state-changing method drives a single ``PricingPlan`` transition
so the audit trail (``status_history``) is complete, and writes the matching
record (simulation, optimization, approval, execution, evaluation) to the
repository.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isclose, isfinite
from typing import Any
from uuid import uuid4

from models.shared_ml.production_runtime import (
    ProductionExecutionConfigurationError,
    production_execution_required,
)
from modules.priceops.domain.exploration import (
    ActivationReceipt,
    ExplorationDecision,
    ExplorationGate,
    ExplorationNotAuthorizedError,
    validate_gate_scope,
)
from modules.priceops.domain.pricing import (
    DEFAULT_NEGATIVE_IMPACT_THRESHOLD,
    PRICEOPS_POLICY_VERSION,
    PRICEOPS_SOLVER_VERSION,
    ApprovalRecord,
    DecisionWritebackRecord,
    InterventionTreatmentHandoff,
    InvalidScenarioError,
    InvalidTransitionError,
    ItemOptimization,
    ItemPlanComparison,
    ItemSimulation,
    LabelRegistryEntry,
    ObservationWindow,
    PlanOptimization,
    PlanScenarioSimulation,
    PlanSimulation,
    PlanStatus,
    PriceTreatment,
    PricingEffectEvaluation,
    PricingExecution,
    PricingPlan,
    PricingPlanComparison,
    PricingPlanItem,
    RollbackPlan,
    StorePricingActuals,
    UnavailableSimulationResultError,
    build_observation_window,
    build_rollback_plan,
    count_hard_violations,
    evaluate_effect,
    optimize_item,
    simulate_candidate_scenario,
    simulate_item,
)
from modules.priceops.infrastructure.oss_optimizer import (
    PRICEOPS_OSS_SOLVER_VERSION,
    PriceOpsProductionOptimizer,
)
from modules.priceops.infrastructure.repositories import InMemoryPriceOpsRepository
from shared.governance.vocabularies import EvidenceLevel
from solver.pricing.bandit import (
    BanditReplayContract,
    explore_price_candidate,
)
from solver.pricing.demand import simulate_price
from solver.pricing.optimizer import (
    STATUS_INFEASIBLE,
    STATUS_OPTIMAL,
    OptimizationResult,
)

# Label maturity horizon when the caller does not supply one explicitly.
DEFAULT_LABEL_MATURITY_DAYS = 28


class PlanNotFoundError(LookupError):
    """Raised when a plan_id does not resolve to a stored plan."""


class MissingRollbackPlanError(RuntimeError):
    """Raised when a plan would execute without a pre-existing rollback plan."""


class ApprovalBlockedError(RuntimeError):
    """Raised when approval would violate hard PriceOps safety gates."""


class StalePricePlanStateError(ValueError):
    """Raised when a command targets an earlier version of a price plan."""


def _gate_scope_snapshot(gate: ExplorationGate) -> dict[str, Any]:
    """Return the immutable scope fields bound into optimization metadata."""
    return {
        "tenant_id": gate.tenant_id,
        "brand_id": gate.scope_brand_id,
        "store_group": gate.scope_store_group,
        "sku_group": gate.scope_sku_group,
    }


@dataclass(frozen=True)
class ActivationResult:
    plan: PricingPlan
    execution: PricingExecution
    label_entry: LabelRegistryEntry
    handoff: InterventionTreatmentHandoff
    rollback_plan: RollbackPlan
    receipt: ActivationReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_dict(),
            "execution": self.execution.to_dict(),
            "label_entry": self.label_entry.to_dict(),
            "handoff": self.handoff.to_dict(),
            "rollback_plan": self.rollback_plan.to_dict(),
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
        }


@dataclass(frozen=True)
class EvaluationResult:
    plan: PricingPlan
    evaluation: PricingEffectEvaluation

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_dict(),
            "evaluation": self.evaluation.to_dict(),
        }


def _required_measurement_method(value: str) -> str:
    """One recorded method for the label, the evaluation and its consumers."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidScenarioError("PRICEOPS_MEASUREMENT_METHOD_REQUIRED")
    return value.strip()


class PriceOpsService:
    def __init__(
        self,
        *,
        repository: InMemoryPriceOpsRepository | None = None,
        production_optimizer: PriceOpsProductionOptimizer | None = None,
        runtime_mode: str | None = None,
    ) -> None:
        self.production_required = production_execution_required(runtime_mode)
        self.strict_production_composition = runtime_mode is not None and self.production_required
        if self.strict_production_composition and (
            repository is None or isinstance(repository, InMemoryPriceOpsRepository)
        ):
            raise ProductionExecutionConfigurationError(
                "PriceOps production requires an injected durable repository"
            )
        if self.strict_production_composition and production_optimizer is None:
            raise ProductionExecutionConfigurationError(
                "PriceOps production requires an injected Optuna/CVXPY optimizer"
            )
        self.repository = repository or InMemoryPriceOpsRepository()
        self.production_optimizer = production_optimizer

    # -- creation ---------------------------------------------------------
    def create_plan(
        self,
        *,
        tenant_id: str,
        items: Iterable[PricingPlanItem],
        correlation_id: str,
        plan_id: str | None = None,
        created_at: datetime | None = None,
        created_by: str | None = None,
    ) -> PricingPlan:
        if self.production_required and not (created_by and created_by.strip()):
            raise ValueError("production pricing plans require a verified creator")
        plan = PricingPlan.create(
            tenant_id=tenant_id,
            items=tuple(items),
            correlation_id=correlation_id,
            plan_id=plan_id,
            created_at=created_at,
            created_by=created_by,
        )
        return self.repository.insert_plan(plan)

    def _validate_exploration_gate(
        self,
        plan: PricingPlan,
        gate_id: str,
        *,
        at: datetime,
        require_budget: bool,
    ) -> ExplorationGate:
        """Resolve and validate the exact gate for every repriced item.

        Gate authorization happens before invoking either the deterministic or
        production optimizer.  That ordering matters: an invalid gate must
        not reach a production solver and a valid gate must cover the concrete
        plan resources, not just the tenant or a caller-provided scope.
        """
        canonical = getattr(self.repository, "canonical_exploration", None)
        if self.production_required and canonical is None:
            raise ExplorationNotAuthorizedError("Production exploration requires canonical workflow/pricing authorization")
        gate = self.repository.get_gate(gate_id, tenant_id=plan.tenant_id)
        if gate is None:
            raise ExplorationNotAuthorizedError(
                f"Exploration gate {gate_id} not found for tenant {plan.tenant_id}"
            )
        if gate.revoked_at is not None:
            raise ExplorationNotAuthorizedError(
                f"Exploration gate {gate.gate_id} is revoked at {gate.revoked_at.isoformat()}"
            )
        if not gate.is_valid_at(at):
            raise ExplorationNotAuthorizedError(
                f"Exploration gate {gate.gate_id} is outside validity window "
                f"[{gate.effective_from.isoformat()}, {gate.effective_to.isoformat()}) "
                f"at {at.isoformat()}"
            )
        if require_budget and gate.remaining_budget <= 0:
            raise ExplorationNotAuthorizedError(
                f"Exploration gate {gate.gate_id} budget is exhausted "
                f"({gate.budget_consumed} >= {gate.budget_limit})"
            )
        validate_gate_scope(gate, tenant_id=plan.tenant_id, items=plan.items)
        if canonical is not None:
            canonical.validate_items(gate, plan.items)
        return gate

    # -- simulation -------------------------------------------------------
    def simulate(
        self,
        plan_id: str,
        *,
        actor: str = "system",
        reason: str = "demand and margin simulation",
        generated_at: datetime | None = None,
    ) -> PlanSimulation:
        plan = self._require_plan(plan_id)
        now = generated_at or datetime.now(UTC)
        items = tuple(
            ItemSimulation(
                item_id=item.item_id,
                store_id=item.store_id,
                simulation=simulate_item(item),
            )
            for item in plan.items
        )
        simulation = PlanSimulation(plan_id=plan.plan_id, items=items, generated_at=now)
        self.repository.save_simulation(simulation)
        self._advance(plan, PlanStatus.SIMULATED, actor=actor, reason=reason, occurred_at=now)
        return simulation

    # -- optimization -----------------------------------------------------
    def optimize(
        self,
        plan_id: str,
        *,
        actor: str = "system",
        reason: str = "constrained price optimization",
        optimized_at: datetime | None = None,
        exploration_gate_id: str | None = None,
        exploration_algorithm: str = "THOMPSON_SAMPLING",
        exploration_seed: int | None = None,
        exploration_history: Sequence[tuple[float, float]] | None = None,
    ) -> PlanOptimization:
        canonical = getattr(self.repository, "canonical_exploration", None)
        if exploration_gate_id is not None and self.production_required and canonical is None:
            raise ExplorationNotAuthorizedError("Production exploration requires canonical workflow/pricing authorization")
        context = canonical.transaction(exploration_gate_id, self._require_plan(plan_id).tenant_id) if canonical is not None and exploration_gate_id is not None else nullcontext()
        with context:
            return self._optimize(
                plan_id, actor=actor, reason=reason, optimized_at=optimized_at,
                exploration_gate_id=exploration_gate_id, exploration_algorithm=exploration_algorithm,
                exploration_seed=exploration_seed, exploration_history=exploration_history,
            )

    def _optimize(
        self,
        plan_id: str,
        *,
        actor: str = "system",
        reason: str = "constrained price optimization",
        optimized_at: datetime | None = None,
        exploration_gate_id: str | None = None,
        exploration_algorithm: str = "THOMPSON_SAMPLING",
        exploration_seed: int | None = None,
        exploration_history: Sequence[tuple[float, float]] | None = None,
    ) -> PlanOptimization:
        plan = self._require_plan(plan_id)
        now = optimized_at or datetime.now(UTC)
        solver_metadata: dict[str, Any] = {
            "exploration_enabled": False,
        }
        solver_version = PRICEOPS_SOLVER_VERSION

        gate: ExplorationGate | None = None
        if exploration_gate_id is not None:
            # Resolve the gate and validate every plan item before entering a
            # production solver.  This keeps the bandit and production paths
            # under one authorization boundary.
            gate = self._validate_exploration_gate(
                plan,
                exploration_gate_id,
                at=now,
                require_budget=True,
            )

        if self.production_required:
            executor = self.production_optimizer or PriceOpsProductionOptimizer()
            execution = executor.optimize(plan)
            pairs = execution.results
            solver_metadata.update(execution.metadata)
            solver_version = PRICEOPS_OSS_SOLVER_VERSION
        else:
            pairs = tuple((item, optimize_item(item)) for item in plan.items)
            solver_version = PRICEOPS_SOLVER_VERSION

        if gate is not None:
            if getattr(self.repository, "canonical_exploration", None) is not None:
                now = datetime.now(UTC)
                gate = self._validate_exploration_gate(plan, gate.gate_id, at=now, require_budget=True)
            effective_seed = exploration_seed if exploration_seed is not None else 0
            effective_history = tuple(exploration_history or ())
            bandit_candidates = [
                explore_price_candidate(
                    constraints=item.constraints,
                    baseline_demand=item.baseline_demand,
                    elasticity=item.elasticity.elasticity_value,
                    confidence=item.elasticity.confidence,
                    gate_id=gate.gate_id,
                    sku_id=item.item_id,
                    store_id=item.store_id,
                    algorithm=exploration_algorithm,
                    history=exploration_history,
                    seed=effective_seed,
                )
                for item in plan.items
            ]

            if len(bandit_candidates) != len(plan.items):
                raise ExplorationNotAuthorizedError(
                    f"exploration gate {gate.gate_id} produced an incomplete candidate set"
                )
            unsafe_candidates = [
                candidate.sku_id
                for candidate in bandit_candidates
                if not candidate.hard_constraints_satisfied
            ]
            if unsafe_candidates:
                raise ExplorationNotAuthorizedError(
                    "bandit produced hard-constraint-violating candidates: "
                    + ", ".join(unsafe_candidates)
                )
            total_exploration_cost = sum(
                float(self.repository.canonical_exploration.budget_cost(candidate.estimated_exploration_cost))
                if getattr(self.repository, "canonical_exploration", None) is not None
                else candidate.estimated_exploration_cost
                for candidate in bandit_candidates
            )
            if not gate.has_budget(total_exploration_cost):
                raise ExplorationNotAuthorizedError(
                    f"Exploration gate {gate.gate_id} budget would be exceeded: "
                    f"{gate.budget_consumed + total_exploration_cost} > {gate.budget_limit}"
                )

            # Record exploration decisions and deduct budget
            recorded_decisions = []
            for candidate in bandit_candidates:
                recorded_decisions.append(self.repository.record_exploration_decision(
                    ExplorationDecision(
                        decision_id=str(uuid4()) if getattr(self.repository, "canonical_exploration", None) is not None else f"pricing-exploration-dec-{uuid4()}",
                        gate_id=gate.gate_id,
                        tenant_id=plan.tenant_id,
                        sku_id=candidate.sku_id,
                        store_id=candidate.store_id,
                        baseline_price=candidate.baseline_price,
                        explored_price=candidate.explored_price,
                        budget_consumed=candidate.estimated_exploration_cost,
                        algorithm=candidate.algorithm,
                        created_at=now,
                        created_by=actor,
                    )
                ))

            solver_metadata["exploration_decision_ids"] = [decision.decision_id for decision in recorded_decisions]
            solver_metadata["exploration_budget_consumed"] = sum(decision.budget_consumed for decision in recorded_decisions)
            solver_metadata["exploration_enabled"] = True
            solver_metadata["gate_id"] = gate.gate_id
            solver_metadata["gate_scope"] = _gate_scope_snapshot(gate)
            solver_metadata["decision_policy_version_id"] = gate.decision_policy_version_id
            solver_metadata["exploration_algorithm"] = str(exploration_algorithm).upper()
            solver_metadata["exploration_seed"] = effective_seed
            solver_metadata["replay_contracts"] = [
                BanditReplayContract(
                    seed=effective_seed,
                    algorithm=str(exploration_algorithm).upper(),
                    baseline_price=item.constraints.current_price,
                    unit_cost=item.constraints.unit_cost,
                    baseline_demand=item.baseline_demand,
                    elasticity=item.elasticity.elasticity_value,
                    confidence=item.elasticity.confidence,
                    history=effective_history,
                ).to_dict()
                for item in plan.items
            ]
            solver_metadata["bandit_candidates"] = [c.to_dict() for c in bandit_candidates]

            # Update pairs with explored prices
            updated_pairs: list[tuple[PricingPlanItem, OptimizationResult]] = []
            for (item, opt_res), candidate in zip(pairs, bandit_candidates, strict=True):
                if abs(candidate.explored_price - item.constraints.current_price) > 1e-9:
                    sim_explored = simulate_price(
                        price=candidate.explored_price,
                        baseline_demand=item.baseline_demand,
                        baseline_price=item.constraints.current_price,
                        unit_cost=item.constraints.unit_cost,
                        elasticity=item.elasticity.elasticity_value,
                        confidence=item.elasticity.confidence,
                        applicable_min_price=item.constraints.applicable_min_price,
                        applicable_max_price=item.constraints.applicable_max_price,
                    )
                    inc_margin = round(sim_explored.expected_gross_margin - opt_res.baseline_simulation.expected_gross_margin, 4)
                    dem_change = round(sim_explored.demand.p50 - opt_res.baseline_simulation.demand.p50, 4)
                    opt_res = replace(
                        opt_res,
                        recommended_price=candidate.explored_price,
                        incremental_gross_margin=inc_margin,
                        expected_demand_change=dem_change,
                        recommended_simulation=sim_explored,
                        requires_approval=True,
                    )
                updated_pairs.append((item, opt_res))
            pairs = tuple(updated_pairs)

        item_optimizations = tuple(
            ItemOptimization(item_id=item.item_id, store_id=item.store_id, result=result)
            for item, result in pairs
        )

        total_incremental = round(sum(result.incremental_gross_margin for _, result in pairs), 4)
        violation_count = count_hard_violations(pairs)
        any_infeasible = any(result.infeasible for _, result in pairs)
        requires_approval = any(result.requires_approval for _, result in pairs)
        solver_status = STATUS_INFEASIBLE if any_infeasible else STATUS_OPTIMAL
        optimization = PlanOptimization(
            plan_id=plan.plan_id,
            items=item_optimizations,
            total_incremental_gross_margin=total_incremental,
            hard_constraint_violation_count=violation_count,
            solver_status=solver_status,
            requires_approval=requires_approval,
            solver_version=solver_version,
            optimized_at=now,
            solver_metadata=solver_metadata,
        )
        self.repository.save_optimization(optimization)
        # A rollback plan must exist before any price is executed (AC: rollback
        # plan exists before execution; ODP-OR-01 OR-007).
        self.repository.save_rollback_plan(build_rollback_plan(plan=plan, created_at=now))
        self._advance(plan, PlanStatus.OPTIMIZED, actor=actor, reason=reason, occurred_at=now)
        return optimization

    # -- approval ---------------------------------------------------------
    def submit_for_approval(
        self,
        plan_id: str,
        *,
        actor: str = "system",
        reason: str = "submitted for pilot approval",
        occurred_at: datetime | None = None,
        correlation_id: str | None = None,
        expected_status_history_count: int | None = None,
    ) -> PricingPlan:
        plan = self._require_plan(plan_id)
        if expected_status_history_count is not None and (
            plan.status is not PlanStatus.OPTIMIZED
            or len(plan.status_history) != expected_status_history_count
        ):
            raise StalePricePlanStateError("review the current plan before submitting")
        return self._advance(
            plan,
            PlanStatus.PENDING_APPROVAL,
            actor=actor,
            reason=reason,
            occurred_at=occurred_at,
            correlation_id=correlation_id,
        )

    def approval_actor_blockers(self, plan_id: str, actor_id: str, *, decision: str = "approved") -> list[str]:
        plan = self._require_plan(plan_id)
        if normalize_approval_decision(decision) != "approved":
            return []
        creator = getattr(plan, "created_by", None)
        if creator and creator == actor_id:
            return ["plan creator cannot approve their own pricing plan"]
        if self.production_required and not creator:
            return ["verified plan creator is missing; independent approval cannot be established"]
        return []

    def approve(
        self,
        plan_id: str,
        *,
        actor_id: str,
        reason: str,
        decision: str = "approved",
        approved_at: datetime | None = None,
    ) -> ApprovalRecord:
        plan = self._require_plan(plan_id)
        normalized_decision = normalize_approval_decision(decision)
        if normalized_decision not in {"approved", "rejected"}:
            raise ApprovalBlockedError("unsupported pricing approval decision")
        require_decision_reason(reason)
        if normalized_decision == "approved":
            actor_blockers = self.approval_actor_blockers(plan_id, actor_id)
            if actor_blockers:
                raise ApprovalBlockedError("; ".join(actor_blockers))
        target = (
            PlanStatus.APPROVED_FOR_PILOT if normalized_decision == "approved" else PlanStatus.STOP
        )
        if not plan.can_transition_to(target):
            raise InvalidTransitionError(
                f"cannot move plan {plan.plan_id} from {plan.status.value} to {target.value}"
            )
        if normalized_decision == "approved":
            blockers = self._approval_blockers(plan_id)
            if blockers:
                raise ApprovalBlockedError(
                    f"plan {plan_id} cannot be approved: {'; '.join(blockers)}"
                )
        now = approved_at or datetime.now(UTC)
        record = ApprovalRecord(
            decision_id=f"pricing-approval-{uuid4()}",
            plan_id=plan.plan_id,
            actor_id=actor_id,
            decision=normalized_decision,
            decision_reason=reason,
            approved_at=now,
        )
        self.repository.save_approval(record)
        self._advance(plan, target, actor=actor_id, reason=reason, occurred_at=now)
        return record

    def simulate_scenario(
        self,
        plan_id: str,
        candidate_prices: Mapping[str, float],
        *,
        actor: str = "system",
        reason: str = "candidate scenario simulation",
        scenario_id: str | None = None,
        generated_at: datetime | None = None,
    ) -> PlanScenarioSimulation:
        plan = self._require_plan(plan_id)
        now = generated_at or datetime.now(UTC)
        scenario_sim = simulate_candidate_scenario(
            plan,
            candidate_prices,
            scenario_id=scenario_id,
            generated_at=now,
        )
        self.repository.save_scenario_simulation(scenario_sim)
        return scenario_sim

    def writeback_decision(
        self,
        plan_id: str,
        *,
        actor: str,
        decision: str,
        reason: str,
        selected_scenario_id: str | None = None,
        occurred_at: datetime | None = None,
        idempotency_key: str | None = None,
        expected_status_history_count: int | None = None,
    ) -> DecisionWritebackRecord:
        plan = self._require_plan(plan_id)
        normalized_decision = (
            normalize_approval_decision(decision)
            if decision.lower() in {"approved", "rejected"}
            else decision.lower()
        )
        now = occurred_at or datetime.now(UTC)

        if normalized_decision not in {"approved", "rejected", "scenario_selected"}:
            raise ValueError("unsupported pricing decision")
        if not actor.strip() or not reason.strip():
            raise ValueError("actor and decision reason are required")

        existing_decisions = self.repository.list_decision_writebacks(plan_id)
        if idempotency_key:
            for existing in existing_decisions:
                if existing.idempotency_key == idempotency_key:
                    if (existing.actor, existing.decision, existing.reason, existing.selected_scenario_id) != (
                        actor, normalized_decision, reason, selected_scenario_id
                    ):
                        raise ValueError("decision idempotency key conflicts with the original intent")
                    return existing

        if expected_status_history_count is not None and len(plan.status_history) != expected_status_history_count:
            raise StalePricePlanStateError("review the current plan before writing a decision")

        scenario = None
        if selected_scenario_id:
            scenario = self.repository.get_scenario_simulation(selected_scenario_id)
            if scenario is None or scenario.plan_id != plan_id:
                raise ValueError("selected scenario does not belong to this plan")
        if normalized_decision == "scenario_selected" and scenario is None:
            raise ValueError("scenario selection requires a retained scenario")
        if normalized_decision in {"approved", "scenario_selected"}:
            optimization = self.repository.get_optimization(plan_id)
            if optimization is None or not optimization.is_feasible or (
                scenario is not None and not scenario.is_feasible
            ):
                raise UnavailableSimulationResultError("cannot perform decision writeback: pricing comparison or selected scenario is infeasible")
            if normalized_decision == "approved" and scenario is not None:
                optimized_prices = {item.item_id: item.result.recommended_price for item in optimization.items}
                if any(optimized_prices.get(item.item_id) != item.candidate_price for item in scenario.items):
                    raise ValueError("approval must match the optimized plan prices; select an alternative scenario without approving it")
        if normalized_decision in {"approved", "rejected"}:
            target = PlanStatus.APPROVED_FOR_PILOT if normalized_decision == "approved" else PlanStatus.STOP
            if not plan.can_transition_to(target):
                raise ValueError(f"cannot write back {normalized_decision} from {plan.status.value}")
            if normalized_decision == "approved":
                blockers = self._approval_blockers(plan_id)
                if blockers:
                    raise ApprovalBlockedError("; ".join(blockers))

        solver_version = (
            PRICEOPS_OSS_SOLVER_VERSION if self.production_required else PRICEOPS_SOLVER_VERSION
        )

        record = DecisionWritebackRecord(
            decision_id=f"pricing-decision-{uuid4()}",
            plan_id=plan.plan_id,
            actor=actor,
            decision=normalized_decision,
            reason=reason,
            selected_scenario_id=selected_scenario_id,
            policy_version=PRICEOPS_POLICY_VERSION,
            solver_version=solver_version,
            written_back_at=now,
            idempotency_key=idempotency_key,
        )

        if normalized_decision in {"approved", "rejected"}:
            self.approve(plan_id, actor_id=actor, reason=reason,
                         decision=normalized_decision, approved_at=now)
        self.repository.save_decision_writeback(record)
        return record


    # -- comparison / status snapshot ------------------------------------
    def get_plan_comparison(self, plan_id: str) -> PricingPlanComparison:
        plan = self._require_plan(plan_id)
        optimization = self.repository.get_optimization(plan_id)
        if optimization is None:
            raise PlanNotFoundError(f"plan {plan_id} has no optimization comparison")

        item_by_id = {item.item_id: item for item in plan.items}
        comparison_items: list[ItemPlanComparison] = []
        for item_optimization in optimization.items:
            item = item_by_id[item_optimization.item_id]
            result = item_optimization.result
            baseline = result.baseline_simulation
            candidate = result.recommended_simulation
            hard_failed = result.infeasible or bool(result.constraint_violations)
            constraint_status = (
                "HARD_CONSTRAINT_FAILED"
                if hard_failed
                else "SOFT_WARNING"
                if result.requires_approval
                else "PASS"
            )
            comparison_items.append(
                ItemPlanComparison(
                    item_id=item.item_id,
                    store_id=item.store_id,
                    machine_type=item.machine_type,
                    current_price=result.current_price,
                    candidate_price=result.recommended_price,
                    price_changed=result.price_changed,
                    baseline_simulation=baseline,
                    candidate_simulation=candidate,
                    expected_demand_change=result.expected_demand_change,
                    expected_revenue_change=round(candidate.revenue.p50 - baseline.revenue.p50, 4),
                    expected_gross_margin_change=result.incremental_gross_margin,
                    risk_level=result.risk_level,
                    constraint_status=constraint_status,
                    requires_approval=result.requires_approval,
                    binding_constraints=result.binding_constraints,
                    constraint_violations=result.constraint_violations,
                    safe_action_set=result.safe_action_set,
                )
            )

        approvals = self.repository.list_approvals(plan_id)
        latest_approval = approvals[-1] if approvals else None
        # A new submission or unsubmitted revision must not inherit the prior
        # round's decision; approval records remain available as full history.
        if plan.status is PlanStatus.PENDING_APPROVAL:
            approval_status = "pending_review"
        elif plan.status in {
            PlanStatus.CANDIDATE,
            PlanStatus.SIMULATED,
            PlanStatus.OPTIMIZED,
        }:
            approval_status = "not_submitted"
        elif latest_approval is not None:
            approval_status = (
                "approved" if latest_approval.is_approved else latest_approval.decision
            )
        elif plan.status in {
            PlanStatus.APPROVED_FOR_PILOT,
            PlanStatus.ACTIVE,
            PlanStatus.OBSERVING,
            PlanStatus.EVALUATED,
            PlanStatus.CONTINUE,
            PlanStatus.ADJUST,
            PlanStatus.ROLLBACK,
        }:
            approval_status = "approved"
        else:
            approval_status = "not_submitted"

        rollback_plan = self.repository.get_rollback_plan(plan_id)
        execution = self.repository.get_execution(plan_id)
        window = self.repository.get_window(plan_id)
        evaluation = self.repository.get_evaluation(plan_id)
        total_current_gross_margin = round(
            sum(item.baseline_simulation.expected_gross_margin for item in comparison_items),
            4,
        )
        total_candidate_gross_margin = round(
            sum(item.candidate_simulation.expected_gross_margin for item in comparison_items),
            4,
        )
        return PricingPlanComparison(
            plan_id=plan.plan_id,
            tenant_id=plan.tenant_id,
            plan_status=plan.status,
            status_history_count=len(plan.status_history),
            generated_at=optimization.optimized_at,
            items=tuple(comparison_items),
            total_current_gross_margin=total_current_gross_margin,
            total_candidate_gross_margin=total_candidate_gross_margin,
            total_expected_incremental_gross_margin=optimization.total_incremental_gross_margin,
            hard_constraint_violation_count=optimization.hard_constraint_violation_count,
            is_constraint_safe=optimization.is_constraint_safe,
            is_feasible=optimization.is_feasible,
            is_approvable=optimization.is_approvable and rollback_plan is not None,
            requires_approval=optimization.requires_approval
            or any(item.price_changed for item in comparison_items),
            approval_status=approval_status,
            rollback_ready=rollback_plan is not None,
            execution_status=execution.status if execution is not None else None,
            monitoring_status=window.status if window is not None else None,
            outcome_status=evaluation.recommended_next_status.value
            if evaluation is not None
            else None,
            rollback_recommended=evaluation.rollback.recommended
            if evaluation is not None
            else False,
        )

    # -- activation / execution ------------------------------------------
    def activate(
        self,
        plan_id: str,
        *,
        executor: str = "system",
        intervention_type: str = "price_adjustment",
        measurement_method: str = "before_after",
        correlation_id: str | None = None,
        executed_at: datetime | None = None,
        label_maturity_time: datetime | None = None,
    ) -> ActivationResult:
        plan = self._require_plan(plan_id)
        optimization = self.repository.get_optimization(plan_id)
        if optimization is None:
            raise PlanNotFoundError(f"plan {plan_id} has no optimization to activate")
        rollback_plan = self.repository.get_rollback_plan(plan_id)
        if rollback_plan is None:
            # Enforce "rollback plan exists before execution" (ODP-OR-01 OR-007).
            raise MissingRollbackPlanError(
                f"plan {plan_id} cannot be executed without a rollback plan"
            )
        now = executed_at or datetime.now(UTC)
        measurement_method = _required_measurement_method(measurement_method)

        # Re-validate the same authorization boundary immediately before any
        # execution records are written.  In particular, a gate that was
        # revoked or whose scope no longer covers the concrete plan must not
        # reach the price treatment path.
        exploration_enabled = bool(optimization.solver_metadata.get("exploration_enabled", False))
        gate_id = optimization.solver_metadata.get("gate_id")
        if exploration_enabled or gate_id is not None:
            if not exploration_enabled or not gate_id:
                raise ExplorationNotAuthorizedError(
                    f"plan {plan_id} has inconsistent exploration gate metadata"
                )
            gate = self._validate_exploration_gate(
                plan,
                str(gate_id),
                at=now,
                require_budget=False,
            )
            if optimization.solver_metadata.get("gate_scope") != _gate_scope_snapshot(gate):
                raise ExplorationNotAuthorizedError(
                    f"plan {plan_id} exploration gate scope changed after optimization"
                )
            if (
                optimization.solver_metadata.get("decision_policy_version_id")
                != gate.decision_policy_version_id
            ):
                raise ExplorationNotAuthorizedError(
                    f"plan {plan_id} exploration policy changed after optimization"
                )
            candidates = optimization.solver_metadata.get("bandit_candidates")
            if not isinstance(candidates, list) or len(candidates) != len(optimization.items):
                raise ExplorationNotAuthorizedError(
                    f"plan {plan_id} has no complete bandit candidate set at activation"
                )
            item_optimizations = {item.item_id: item for item in optimization.items}
            candidate_item_ids: list[str] = []
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    raise ExplorationNotAuthorizedError(
                        f"plan {plan_id} has malformed bandit candidate metadata"
                    )
                candidate_id = str(candidate.get("sku_id") or "")
                item_optimization = item_optimizations.get(candidate_id)
                explored_price = candidate.get("explored_price")
                if not isinstance(explored_price, (int, float)):
                    raise ExplorationNotAuthorizedError(
                        f"plan {plan_id} has malformed bandit candidate pricing metadata"
                    )
                candidate_item_ids.append(candidate_id)
                if (
                    not candidate_id
                    or item_optimization is None
                    or candidate.get("gate_id") != gate.gate_id
                    or candidate.get("hard_constraints_satisfied") is not True
                    or abs(
                        explored_price - item_optimization.result.recommended_price
                    )
                    > 1e-9
                ):
                    raise ExplorationNotAuthorizedError(
                        f"plan {plan_id} bandit candidate is not bound to its authorized gate"
                    )
            if set(candidate_item_ids) != set(item_optimizations):
                raise ExplorationNotAuthorizedError(
                    f"plan {plan_id} bandit candidates do not cover every plan item"
                )

        corr = correlation_id or plan.correlation_id
        item_by_id = {item.item_id: item for item in plan.items}

        treatments = tuple(
            PriceTreatment(
                item_id=item_opt.item_id,
                store_id=item_opt.store_id,
                machine_type=item_by_id[item_opt.item_id].machine_type,
                from_price=item_opt.result.current_price,
                to_price=item_opt.result.recommended_price,
                expected_incremental_gross_margin=item_opt.result.incremental_gross_margin,
            )
            for item_opt in optimization.items
            if item_opt.result.price_changed
        )
        execution = PricingExecution(
            execution_id=f"pricing-execution-{uuid4()}",
            plan_id=plan.plan_id,
            executor=executor,
            status="succeeded",
            executed_at=now,
            correlation_id=corr,
            treatments=treatments,
        )
        self.repository.save_execution(execution)

        maturity = label_maturity_time or (now + timedelta(days=DEFAULT_LABEL_MATURITY_DAYS))
        label_entry = LabelRegistryEntry(
            entry_id=f"pricing-label-{uuid4()}",
            plan_id=plan.plan_id,
            execution_id=execution.execution_id,
            label_key=f"pricing/{plan.plan_id}",
            measurement_method=measurement_method,
            label_maturity_time=maturity,
        )
        self.repository.save_label_entry(label_entry)

        handoff = InterventionTreatmentHandoff(
            handoff_id=f"pricing-intervention-handoff-{uuid4()}",
            plan_id=plan.plan_id,
            execution_id=execution.execution_id,
            intervention_type=intervention_type,
            treatments=treatments,
            label_registry_entry_id=label_entry.entry_id,
            correlation_id=corr,
            created_at=now,
        )
        self.repository.save_handoff(handoff)

        receipt_policy_version = (
            gate.decision_policy_version_id
            if exploration_enabled
            else str(
                optimization.solver_metadata.get(
                    "decision_policy_version_id", PRICEOPS_POLICY_VERSION
                )
            )
        )
        guardrails = {
            "negative_impact_threshold": DEFAULT_NEGATIVE_IMPACT_THRESHOLD,
            "stop_conditions": dict(rollback_plan.trigger_conditions),
        }
        if exploration_enabled:
            guardrails.update(
                {
                    "gate_rollback_condition": gate.rollback_condition,
                    "gate_effective_to": gate.effective_to.isoformat(),
                    "gate_scope": _gate_scope_snapshot(gate),
                }
            )

        receipt = ActivationReceipt(
            receipt_id=f"pricing-activation-receipt-{uuid4()}",
            plan_id=plan.plan_id,
            policy_version=receipt_policy_version,
            actor=executor,
            exploration_enabled=exploration_enabled,
            experiment_id=optimization.solver_metadata.get("gate_id"),
            guardrails=guardrails,
            rollback_target=rollback_plan.rollback_plan_id,
            activated_at=now,
            execution_id=execution.execution_id,
        )
        self.repository.save_activation_receipt(receipt)

        activated = self._advance(
            plan,
            PlanStatus.ACTIVE,
            actor=executor,
            reason="price treatment executed",
            correlation_id=corr,
            occurred_at=now,
        )
        return ActivationResult(
            plan=activated,
            execution=execution,
            label_entry=label_entry,
            handoff=handoff,
            rollback_plan=rollback_plan,
            receipt=receipt,
        )

    # -- observation ------------------------------------------------------
    def start_observation(
        self,
        plan_id: str,
        *,
        actor: str = "system",
        start_time: datetime | None = None,
        stop_conditions: dict[str, Any] | None = None,
    ) -> ObservationWindow:
        plan = self._require_plan(plan_id)
        start = start_time or datetime.now(UTC)
        window = build_observation_window(
            plan_id=plan.plan_id,
            start_time=start,
            stop_conditions=stop_conditions,
        )
        self.repository.save_window(window)
        self._advance(
            plan,
            PlanStatus.OBSERVING,
            actor=actor,
            reason="pilot observation window opened",
            occurred_at=start,
        )
        return window

    # -- evaluation -------------------------------------------------------
    def evaluate(
        self,
        plan_id: str,
        *,
        actual_gross_margin: float,
        incremental_revenue: float | None = None,
        store_actuals: Sequence[Mapping[str, Any]] | None = None,
        actor: str = "system",
        measurement_method: str = "before_after",
        # A rung name or None. evaluate_effect() refuses anything else rather
        # than letting a free string reach the stored evaluation (ADR-0004 D3).
        evidence_level: EvidenceLevel | str | None = None,
        negative_impact_threshold: float = DEFAULT_NEGATIVE_IMPACT_THRESHOLD,
        outcome_window: tuple[datetime, datetime] | None = None,
        generated_at: datetime | None = None,
    ) -> EvaluationResult:
        plan = self._require_plan(plan_id)
        simulation = self.repository.get_simulation(plan_id)
        optimization = self.repository.get_optimization(plan_id)
        if simulation is None or optimization is None:
            raise PlanNotFoundError(
                f"plan {plan_id} must be simulated and optimized before evaluation"
            )
        now = generated_at or datetime.now(UTC)
        measurement_method = _required_measurement_method(measurement_method)
        window = self.repository.get_window(plan_id)
        if outcome_window is not None:
            resolved_window = outcome_window
        elif window is not None:
            resolved_window = (window.start_time, window.end_time)
        else:
            resolved_window = (plan.created_at, now)

        baseline_gross_margin = simulation.expected_gross_margin
        store_ids = {item.store_id for item in plan.items}
        if not isfinite(actual_gross_margin) or (incremental_revenue is not None and not isfinite(incremental_revenue)):
            raise InvalidScenarioError("PRICEOPS_OBSERVED_ACTUALS_INVALID")
        # Keep the legacy plan-only evaluation when no observed revenue was
        # provided. It cannot be auto-collected into a native store outcome.
        actual_rows = store_actuals
        if actual_rows is None and incremental_revenue is not None and len(store_ids) == 1:
            actual_rows = [{"store_id": next(iter(store_ids)), "actual_gross_margin": actual_gross_margin,
                "incremental_revenue": incremental_revenue,
                "source_snapshot_ids": tuple(dict.fromkeys(s for item in plan.items for s in item.source_snapshot_ids))}]
        store_results = []
        if actual_rows is not None:
            if (not actual_rows or any(not isinstance(row, Mapping)
                    or not isinstance(row.get("store_id"), str) for row in actual_rows)
                    or len(actual_rows) != len(store_ids)
                    or {row.get("store_id") for row in actual_rows} != store_ids):
                raise InvalidScenarioError("PRICEOPS_STORE_ACTUALS_SET_INVALID")
            if ({(item.item_id, item.store_id) for item in simulation.items}
                    != {(item.item_id, item.store_id) for item in plan.items}
                    or len(simulation.items) != len(plan.items)
                    or any(not isfinite(item.simulation.expected_gross_margin) for item in simulation.items)):
                raise InvalidScenarioError("PRICEOPS_STORE_BASELINE_REQUIRED")
            for row in actual_rows:
                store_id = row["store_id"]
                revenue, margin = row.get("incremental_revenue"), row.get("actual_gross_margin")
                snapshots = row.get("source_snapshot_ids")
                if (type(revenue) not in (float, int) or type(margin) not in (float, int)
                        or not isfinite(revenue) or not isfinite(margin)
                        or not isinstance(snapshots, (list, tuple)) or not snapshots
                        or any(not isinstance(s, str) or not s.strip() for s in snapshots)):
                    raise InvalidScenarioError("PRICEOPS_OBSERVED_STORE_ACTUALS_REQUIRED")
                baseline = sum(item.simulation.expected_gross_margin for item in simulation.items if item.store_id == store_id)
                store_results.append(StorePricingActuals(store_id=store_id, incremental_revenue=float(revenue),
                    actual_incremental_gross_margin=round(float(margin) - baseline, 4),
                    source_snapshot_ids=tuple(dict.fromkeys(snapshots))))
            if (not isclose(sum(row["actual_gross_margin"] for row in actual_rows), actual_gross_margin,
                    rel_tol=0, abs_tol=0.0001)
                    or (incremental_revenue is not None and not isclose(
                        sum(row.incremental_revenue for row in store_results), incremental_revenue, rel_tol=0, abs_tol=0.0001))):
                raise InvalidScenarioError("PRICEOPS_STORE_ACTUALS_TOTAL_MISMATCH")
        evaluation = evaluate_effect(
            plan_id=plan.plan_id,
            baseline_gross_margin=baseline_gross_margin,
            expected_incremental_gross_margin=optimization.total_incremental_gross_margin,
            actual_gross_margin=actual_gross_margin,
            outcome_window=resolved_window,
            # An observed window that closes earlier never shortens the label
            # deadline registered for this plan at activation.
            label_maturity_time=max((resolved_window[1], *(
                entry.label_maturity_time for entry in self.repository.list_label_entries(plan_id)))),
            measurement_method=measurement_method,
            evidence_level=evidence_level,
            negative_impact_threshold=negative_impact_threshold,
            generated_at=now,
        )
        evaluation = replace(evaluation, store_results=tuple(store_results),
            store_ids=tuple(sorted(store_ids)) if store_results else ())
        self.repository.save_evaluation(evaluation)

        evaluated = self._advance(
            plan,
            PlanStatus.EVALUATED,
            actor=actor,
            reason="pilot effect evaluated",
            occurred_at=now,
        )
        final = self._advance(
            evaluated,
            evaluation.recommended_next_status,
            actor=actor,
            reason=evaluation.rollback.detail
            if evaluation.rollback.recommended
            else f"effect impact_ratio={evaluation.impact_ratio}",
            occurred_at=now,
        )
        return EvaluationResult(plan=final, evaluation=evaluation)

    # -- explicit rollback ------------------------------------------------
    def rollback(
        self,
        plan_id: str,
        *,
        actor: str,
        reason: str,
        occurred_at: datetime | None = None,
    ) -> PricingPlan:
        plan = self._require_plan(plan_id)
        return self._advance(
            plan, PlanStatus.ROLLBACK, actor=actor, reason=reason, occurred_at=occurred_at
        )

    # -- internals --------------------------------------------------------
    def _require_plan(self, plan_id: str) -> PricingPlan:
        plan = self.repository.get_plan(plan_id)
        if plan is None:
            raise PlanNotFoundError(f"plan {plan_id} not found")
        return plan

    def _advance(
        self,
        plan: PricingPlan,
        to_status: PlanStatus,
        *,
        actor: str,
        reason: str,
        correlation_id: str | None = None,
        occurred_at: datetime | None = None,
    ) -> PricingPlan:
        moved = plan.transition(
            to_status,
            actor=actor,
            reason=reason,
            correlation_id=correlation_id,
            occurred_at=occurred_at,
        )
        return self.repository.save_plan(moved)

    def _approval_blockers(self, plan_id: str) -> list[str]:
        blockers: list[str] = []
        optimization = self.repository.get_optimization(plan_id)
        if optimization is None:
            blockers.append("optimization result is missing")
        else:
            if not optimization.is_feasible:
                blockers.append("hard pricing constraint region is infeasible")
            if not optimization.is_constraint_safe:
                blockers.append("recommended price has hard constraint violations")
        if self.repository.get_rollback_plan(plan_id) is None:
            blockers.append("rollback plan is missing")
        return blockers


def require_decision_reason(reason: str) -> None:
    """Refuse an approval decision whose reason is blank.

    ``PriceOpsService.approve`` enforces this; the approve route calls it
    before reserving a command receipt so a refusal leaves the key unused.
    """
    if not reason.strip():
        raise ApprovalBlockedError("decision reason is required")


def normalize_approval_decision(decision: str) -> str:
    normalized = decision.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in {"approve", "approved"}:
        return "approved"
    if normalized in {"reject", "rejected", "request_revision", "revision_requested"}:
        return "rejected"
    return normalized


__all__ = [
    "DEFAULT_LABEL_MATURITY_DAYS",
    "ApprovalBlockedError",
    "ActivationResult",
    "EvaluationResult",
    "InvalidScenarioError",
    "MissingRollbackPlanError",
    "PlanNotFoundError",
    "PriceOpsService",
    "StalePricePlanStateError",
    "normalize_approval_decision",
    "require_decision_reason",
]
