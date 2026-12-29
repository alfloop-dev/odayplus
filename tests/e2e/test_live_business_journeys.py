"""Fail-closed behaviour of the six live business journeys (ODP-BUSINESS-LIVE-E2E-COVERAGE-001).

OFFLINE FIXTURES ONLY. ``BusinessWeb`` below is an in-process double of the
deployed Web BFF used to prove the *runner's* decisions; it is never live
evidence. Every receipt the runner seals from it is still checked by
``verify_receipt``, and the live acceptance itself belongs to
ODP-BUSINESS-LIVE-E2E-ACCEPTANCE-001 against the real deployment.

Each test starts from a world where all six journeys pass, breaks exactly one
business fact, and asserts (a) the journey does not pass, (b) it names the
dependency an operator must repair, and (c) where the failure is a missing
admission, no business write and no worker/provider trigger left the runner.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import urllib.parse
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

import pytest

from delivery_toolchain.release import release_manifest
from modules.netplan.application.production import NETPLAN_PRODUCTION_SOLVER_VERSION

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "delivery_toolchain/e2e/live_business_journeys.py"
GATE_TESTS = ROOT / "tests/e2e/test_live_e2e_gate.py"

# Matches tests/e2e/test_live_e2e_gate.py so the gate integration below can
# reuse that suite's passing live-deployment doubles unchanged.
SHA = "b" * 40
NOW = "2026-10-08T07:00:00Z"
WEB_ORIGIN = "https://oday-web.dev.alfloop.internal"
#: The controlled Dev simulation tenant: the only one a SIMULATED run may use.
TENANT = "d4fe5181-da2c-5438-bd12-230036ea6f59"
FOREIGN_TENANT = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
AUTH_PATHS = {"/login", "/auth/session", "/auth/logout"}


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bj = _load("live_business_journeys_under_test", RUNNER)


#: Everything the receipt may only hold once the persisted histories and the audit event
#: have confirmed the export.
EXPORT_CAPTURE_KEYS = (
    "evidence_export_id",
    "evidence_export_audit_event_id",
    "evidence_export_source_digest",
    "evidence_export_bundle_checksum",
    "evidence_export_artifact_sha256",
    "evidence_export_record_hash",
    "exporter_readback",
)


def _assert_no_unconfirmed_export_saved(entry: dict[str, Any]) -> None:
    assert "export_evidence_package" not in entry["write_readbacks"]
    assert not set(EXPORT_CAPTURE_KEYS) & set(entry["captured"])
    assert not [ref for ref in entry["audit_refs"] if ref["write"] == "export_evidence_package"]


# ---------------------------------------------------------------------------
# Offline Web BFF double (NOT live evidence)
# ---------------------------------------------------------------------------


@dataclass
class Resp:
    status: int
    payload: dict[str, Any] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    error: str = ""
    location: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return bool(self.error)


@dataclass
class Ctx:
    actor: str
    roles: frozenset[str]
    method: str
    path: str
    query: dict[str, str]
    body: dict[str, Any]
    headers: dict[str, str]
    match: re.Match[str]


ACCOUNTS: dict[str, frozenset[str]] = {
    # operations
    "ops.manager": frozenset({"operations_manager"}),
    "field.supervisor": frozenset({"regional_supervisor"}),
    "foreign.ops": frozenset({"operations_manager"}),
    # growth
    "pricing.manager": frozenset({"pricing_manager"}),
    "marketing.manager": frozenset({"marketing_manager"}),
    "ops.analyst": frozenset({"operations_manager"}),
    # expansion
    "network.planner": frozenset({"executive"}),
    "network.approver": frozenset({"executive"}),
    "expansion.analyst": frozenset({"marketing_manager"}),
    # governance
    "governance.lead": frozenset({"operations_manager"}),
    "governance.auditor": frozenset({"auditor", "site_reviewer"}),
    "governance.compliance": frozenset({"compliance_officer", "site_reviewer"}),
    "foreign.auditor": frozenset({"auditor", "site_reviewer"}),
    "governance.bare_auditor": frozenset({"auditor"}),
    "governance.bare_compliance": frozenset({"compliance_officer"}),
    "growth.marketer": frozenset({"marketing_manager"}),
    # franchise
    "franchisee.owner": frozenset({"franchisee"}),
    "ops.regional": frozenset({"operations_manager"}),
    # intake
    "intake.manager": frozenset({"site_reviewer", "expansion_user"}),
    "pricing.analyst": frozenset({"pricing_manager"}),
    # SIMULATED only: each tenant's identity reader, and a role no journey names as ``denied``
    "dev.admin": frozenset({"platform_admin"}),
    "foreign.admin": frozenset({"platform_admin"}),
    "sim-viewer-denied": frozenset({"operator_viewer"}),
}

ACCOUNT_TENANTS: dict[str, str] = {
    "foreign.ops": FOREIGN_TENANT,
    "foreign.auditor": FOREIGN_TENANT,
    "foreign.admin": FOREIGN_TENANT,
}


def tenant_of(username: str) -> str:
    return ACCOUNT_TENANTS.get(username, TENANT)


#: journey -> slot -> account (the scope authorizes exactly these).
ACTORS: dict[str, dict[str, str]] = {
    "operations": {
        "primary": "ops.manager",
        "foreign_reader": "foreign.ops",
        "denied": "field.supervisor",
    },
    "growth": {
        "primary": "pricing.manager",
        "marketer": "marketing.manager",
        "denied": "ops.analyst",
    },
    "expansion": {
        "primary": "network.planner",
        "approver": "network.approver",
        "denied": "expansion.analyst",
    },
    "governance": {
        "primary": "governance.lead",
        "exporter": "governance.auditor",
        "foreign_exporter": "foreign.auditor",
        "denied": "growth.marketer",
    },
    "franchise": {"primary": "franchisee.owner", "denied": "ops.regional"},
    "intake": {"primary": "intake.manager", "denied": "pricing.analyst"},
}


def account_id(username: str) -> str:
    return str(uuid5(NAMESPACE_DNS, username))


def uuid4_like(name: str) -> str:
    """A repeatable UUID that carries the version and variant bits of ``uuid4()``."""
    return str(UUID(bytes=uuid5(NAMESPACE_DNS, name).bytes, version=4))


def export_uuid(kind: str, sequence: int) -> str:
    """Stable UUIDs in the form the formal retained export issues (``str(uuid4())``)."""
    return uuid4_like(f"offline-evidence-{kind}-{sequence:04d}")


def password_for(username: str) -> str:
    return f"Pw!{username}#2026-q4"


def credential_env(journeys: dict[str, dict[str, str]] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for journey_id, slots in (journeys or ACTORS).items():
        spec = bj.JOURNEYS_BY_ID[journey_id]
        for slot, username in slots.items():
            prefix = spec.env_prefix(slot)
            env[f"{prefix}_USERNAME"] = username
            env[f"{prefix}_PASSWORD"] = password_for(username)
    return env


def price_result(action: str, plan: dict[str, Any], actor: str, correlation_id: Any) -> dict[str, Any]:
    """OFFLINE numbers in the native result shapes of modules/priceops/domain/pricing.py."""

    band = {"p10": 90.0, "p50": 100.0, "p90": 110.0}
    keys = [{"item_id": item["item_id"], "store_id": item["store_id"]} for item in plan["items"]]
    simulated = {
        "price": 50.0, "unit_cost": 20.0, "demand": band, "revenue": band, "gross_margin": band,
        "expected_gross_margin": 100.0, "downside_gross_margin": 90.0,
        "applicable_min_price": 40.0, "applicable_max_price": 60.0, "is_extrapolated": False,
    }
    if action == "simulate":
        return deepcopy({
            "plan_id": plan["plan_id"], "items": [{**key, **simulated} for key in keys],
            "expected_gross_margin": 100.0 * len(keys), "generated_at": NOW,
        })
    if action == "optimize":
        return deepcopy({
            "plan_id": plan["plan_id"],
            "items": [{
                **key, "recommended_price": 52.0, "current_price": 50.0, "price_changed": True,
                "incremental_gross_margin": 4.0, "expected_demand_change": -1.0,
                "baseline_simulation": simulated, "recommended_simulation": simulated,
                "safe_action_set": [50.0, 52.0], "candidates": [], "solver_status": "optimal",
                "risk_level": "low", "requires_approval": True, "binding_constraints": [],
                "constraint_violations": [], "infeasible": False, "diagnostics": [],
                "solver_version": "priceops-optuna-cvxpy-v1",
            } for key in keys],
            "total_incremental_gross_margin": 4.0 * len(keys),
            "hard_constraint_violation_count": 0, "is_constraint_safe": True,
            "is_feasible": True, "is_approvable": True, "solver_status": "optimal",
            "requires_approval": True, "solver_version": "priceops-optuna-cvxpy-v1",
            "solver_metadata": {
                "exploration_enabled": False, "mode": "production_oss",
                "solver_version": "priceops-optuna-cvxpy-v1", "status": "optimal",
                "source_snapshot_ids": sorted(
                    {snap for item in plan["items"] for snap in item["source_snapshot_ids"]}
                ),
            },
            "optimized_at": NOW,
        })
    return {
        "execution_id": "pricing-execution-1", "plan_id": plan["plan_id"], "executor": actor,
        "status": "succeeded", "executed_at": NOW, "correlation_id": correlation_id,
        "treatments": [{
            "item_id": item["item_id"], "store_id": item["store_id"],
            "machine_type": "washer_12kg", "from_price": item["current_price"],
            "to_price": item["recommended_price"],
            "expected_incremental_gross_margin": item["incremental_gross_margin"],
        } for item in plan["optimization"]["items"] if item["price_changed"]],
    }


#: What the real route guards record as ``security.authorization``: the RBAC
#: action and the bare resource type, never the URL. Checked against the real
#: application by ``test_runner_authorizations_are_what_the_product_records``.
GUARDS: tuple[tuple[str, str, str, str], ...] = (
    ("GET", r".*/operator/store-ops/issues/[^/]+", "view", "operator_console"),
    ("POST", r".*/operator/store-ops/issues/[^/]+/[^/]+", "create", "intervention"),
    ("GET", r".*/priceops/plans/[^/]+", "view", "priceops"),
    ("POST", r".*/priceops/plans/[^/]+/submit", "create", "priceops"),
    ("POST", r".*/priceops/plans/[^/]+/approve", "approve", "priceops"),
    ("POST", r".*/priceops/plans/[^/]+/(?:simulate|optimize|activate)", "execute", "priceops"),
    ("GET", r".*/adlift/.+", "view", "adlift"),
    ("POST", r".*/adlift/incrementality-jobs", "create", "adlift"),
    ("GET", r".*/netplan/scenarios/[^/]+", "view", "netplan"),
    ("POST", r".*/netplan/scenarios/[^/]+/submit", "create", "netplan"),
    ("POST", r".*/netplan/scenarios/[^/]+/decide", "approve", "netplan"),
    ("GET", r".*/operator/network-rebalance", "view", "listing"),
    ("POST", r".*/operator/network-rebalance/stores/[^/]+/netplan/solve", "update", "listing"),
    ("GET", r".*/operator/governance/snapshot", "view", "operator_console"),
    ("GET", r".*/operator/governance/evidence-packages", "view", "operator_console"),
    ("POST", r".*/operator/governance/decisions", "approve", "intervention"),
    ("POST", r".*/operator/governance/evidence-package", "export", "audit"),
    ("GET", r".*/audit/evidence/exports", "view", "audit"),
    ("GET", r".*/audit/evidence/sources", "export", "audit"),
    ("GET", r".*/audit/evidence/ledger", "export", "audit"),
    ("POST", r".*/audit/evidence/export", "export", "audit"),
    ("GET", r".*/operator/shell/franchisee", "view", "franchisee_portal"),
    ("POST", r".*/operator/shell/franchisee/reports", "create", "franchisee_portal"),
    ("GET", r".*/operator/network-listings(?:/intake/[^/]+)?", "view", "listing"),
    ("POST", r".*/operator/network-listings/intake/[^/]+/decide", "update", "listing"),
    ("POST", r".*/canonical-intakes", "create", "listing_collection"),
    ("GET", r".*/canonical-intakes/[^/]+", "view", "intake"),
)


def guard_of(method: str, path: str) -> tuple[str, str]:
    return next(
        (action, resource)
        for verb, pattern, action, resource in GUARDS
        if verb == method and re.fullmatch(pattern, path)
    )


class BusinessWeb:
    """Stateful double of the deployed Web origin and its ``/api/v1`` BFF."""

    def __init__(self) -> None:
        self.release_identity = {
            "release_sha": SHA, "release_profile": "full", "release_profile_valid": True,
            "manifest_digest": DIGEST, "web_release_sha": SHA,
            "web_release_profile": "full", "web_manifest_digest": DIGEST,
        }
        self.admins: set[str] = {"dev.admin", "foreign.admin"}
        #: What each tenant's own identity administration reads serve.
        self.identity_users: dict[str, list[dict[str, Any]]] = {}
        self.identity_events: dict[str, list[dict[str, Any]]] = {}
        self.account_roles = dict(ACCOUNTS)
        self.calls: list[tuple[str, str, str]] = []
        self.audit: list[dict[str, Any]] = []
        self.handlers: list[tuple[str, re.Pattern[str], Callable[[Ctx], Resp]]] = []
        self.job_status = "succeeded"
        self.open_rbac: set[str] = set()
        self.cross_tenant_leak: set[str] = set()
        self.non_durable: set[str] = set()
        self.drop_audit: set[str] = set()
        self.write_response_audit_only: set[str] = set()
        self.policy_open = False
        self.policy_pending_reads = 0
        self.policy_bodies: list[dict[str, Any]] = []
        self._event = 0
        #: authorization event id -> the request path it was recorded for.
        self.authorized_paths: dict[str, str] = {}

        self.issue = {
            "id": "SO-ISS-1001",
            "storeId": "ST-0412",
            "tenantId": TENANT,
            "status": "new",
            "severity": "low",
            "ownerRoleId": "opsLead", "ownerName": "Offline owner",
            "slaDueAt": NOW, "relatedGrowthId": None,
            "updatedAt": NOW,
            "evidenceIds": [],
            "workflowRecords": [],
            "outcomeReviews": [],
            "replyReviews": [],
            "history": [{"status": "new", "at": "2026-10-07T09:00:00Z"}],
        }
        #: The other tenant's own issue (isolated fictional data), or None for no such record.
        self.foreign_issue: dict[str, Any] | None = {
            **deepcopy(self.issue),
            "id": "SO-ISS-9901",
            "storeId": "ST-0990",
            "tenantId": FOREIGN_TENANT,
            "title": "Offline other-tenant issue",
        }
        self.plan = {
            "plan_id": "PLN-2001",
            "tenant_id": TENANT,
            "status": "optimized",
            "status_history": [
                {
                    "from_status": before,
                    "to_status": after,
                    "actor": account_id(ACTORS["growth"]["primary"]),
                    "reason": reason,
                    "occurred_at": NOW,
                    "correlation_id": f"offline-prior-{after}",
                }
                for before, after, reason in (
                    ("candidate", "simulated", "demand and margin simulation"),
                    ("simulated", "optimized", "constrained price optimization"),
                )
            ],
            "items": [
                {
                    "item_id": "ITEM-1",
                    "store_id": "ST-0412",
                    "machine_type": "washer_12kg",
                    "source_snapshot_ids": ["snap-201"],
                }
            ],
            "created_by": account_id("pricing.author"),
            "approvals": [],
            "simulation": None,
            "optimization": None,
            "execution": None,
        }
        # An ``optimized`` plan natively holds the optimization that moved it there.
        self.plan["optimization"] = price_result(
            "optimize", self.plan, account_id(ACTORS["growth"]["primary"]), None
        )
        self.scenario: dict[str, Any] = {
            "scenario_id": "NP-SCN-31",
            "tenant_id": TENANT,
            "correlation_id": "corr-netplan-scenario-31",
            "status": "draft",
            "status_history": [],
            "options_by_entity": {"RB-801": ["C-1", "C-2"]},
            "model_version": "sitescore-2026.09",
            "feature_version": "fs-14",
            "solver_version": "netplan-ortools-mip-v1",
            "approvals": [],
            # OFFLINE stand-in; the actual GET computes policy/solve/ack readiness.
            "solve": {
                "scenario_id": "NP-SCN-31",
                "model_version": "sitescore-2026.09",
                "problem_hash": "f" * 64,
                "is_stale": False,
                "result": {
                    "solver_status": "optimal",
                    "infeasible": False,
                    "solver_version": NETPLAN_PRODUCTION_SOLVER_VERSION,
                    "modelled_constraint_classes": ["CAPITAL"],
                    "unmodelled_constraint_classes": ["LEASE"],
                },
                "execution_metadata": {
                    "mode": "production_oss",
                    "model_version": "sitescore-2026.09",
                    "feature_version": "fs-14",
                    "engines": {
                        "authoritative": {
                            "library": "ortools",
                            "solver": "CP-SAT",
                            "contract_version": NETPLAN_PRODUCTION_SOLVER_VERSION,
                            "status": "optimal",
                        }
                    },
                },
            },
            "approval_disclosure_readiness": {
                "ready": True, "scenario_id": "NP-SCN-31", "tenant_id": TENANT,
                "solver_problem_hash": "f" * 64, "selected_candidate_id": "NP-SCN-31",
                "policy_version_id": f"network-disclosure-2026.09:{TENANT}",
                "requires_acknowledgement": True, "acknowledgement_id": "ACK-NP-31",
                "checked_at": NOW,
            },
        }
        self.rebalance = {
            "id": "RB-801", "storeId": "RB-801", "status": "avmready",
            "canonicalNetPlanScenarioIds": ["NP-SCN-31"],
            "netPlanScenarios": [], "netPlanJob": None,
        }
        self.listings = [{"id": "L-2024", "tenantId": TENANT,
                          "sourceId": "broker-desk", "status": "new", "snapshotId": "snap-0",
                          "sourceEvidence": ["snap-0"],
                          "sourceUrl": "https://broker.example.invalid/listing/2024",
                          "sourceListingId": "2024", "heatZoneId": "HZ-01",
                          "address": "Offline road 24",
                          "rentPerMonth": 52000.0, "areaPing": 20.0, "floor": "1F"}]
        self.governance = {
            "approvals": [
                {
                    "id": "GOV-APR-4001",
                    "status": "pending",
                    "kind": "price_exception",
                    "entityRef": "ISS-1",
                }
            ],
            "decisions": [],
            "auditRows": [],
            "evidencePackages": [],
        }
        self.evidence_source = {
            "decision_id": "sitescore-decision-7001",
            "decision_version": 3,
            "candidate_id": "cand-7001",
            "decided_at": "2026-07-02T12:00:00+00:00",
            "period_start": "2026-06-15T00:00:00+00:00",
            "period_end": "2026-07-02T12:00:00+00:00",
            "source_digest": "a" * 64,
        }
        self.foreign_evidence_source = {
            "decision_id": "sitescore-decision-foreign-9001",
            "decision_version": 2,
            "candidate_id": "cand-foreign-9001",
            "decided_at": "2026-07-02T12:00:00+00:00",
            "period_start": "2026-06-15T00:00:00+00:00",
            "period_end": "2026-07-02T12:00:00+00:00",
            "source_digest": "f" * 64,
        }
        self.evidence_exports: list[dict[str, Any]] = []
        self.store = {
            "store": {"id": "ST-0412"},
            "meta": {
                "scope": {
                    "storeId": "ST-0412",
                    "subjectId": account_id(ACTORS["franchise"]["primary"]),
                }
            },
            "reports": [],
        }
        self.report = {
            "report_id": "ALR-76",
            "report_version": 1,
            "campaign_id": "CMP-3001",
            "campaign_name": "Q4 Offline Incrementality Campaign",
            "model_version": "adlift-statsmodels-matched-did-v2",
            "feature_version": "matched-control-view-v1",
            "estimator_metadata": {
                "library": "statsmodels",
                "library_version": "0.14.0",
                "estimator": "WLS",
                "design": "matched_pair_difference_in_differences",
                "execution_mode": "production_oss",
                "model_version": "adlift-statsmodels-matched-did-v2",
            },
            "source_snapshot_ids": ["snap-201"],
            "treatment_store_ids": ["ST-0412"],
            "control_store_ids": ["ST-0413"],
            "matched_controls": [
                {
                    "treatment_store_id": "ST-0412",
                    "control_store_id": "ST-0413",
                    "match_distance": 0.05,
                    "treatment_pre_avg": 1000.0,
                    "control_pre_avg": 995.0,
                }
            ],
            "report_card": {
                "campaign": "Q4 Offline Incrementality Campaign",
                "treatmentStores": ["ST-0412"],
                "controlStores": ["ST-0413"],
            },
            "generated_at": NOW,
        }
        self.intake = {
            "id": "LI-6001",
            "tenantId": TENANT,
            "sourceId": "broker-desk",
            "policy": "ASSISTED_ENTRY_ONLY",
            "intakeMethod": "ASSISTED_MANUAL",
            "originalUrl": "https://broker.example.invalid/listing/6001",
            "snapshotId": "snap-1",
            "heatZoneId": "HZ-01",
            "parsedFields": {
                "address": {"normalizedValue": "Offline road 1"},
                "providerListingId": {"normalizedValue": "6001"},
                "rent": {"normalizedValue": 54000.0},
                "areaPing": {"normalizedValue": 22.0},
                "floor": {"normalizedValue": "2F"},
            },
            "stage": "READY",
            "version": 3,
            "auditEvents": [],
            # MatchResult.to_dict of modules/external_data assisted_intake.
            "matchResult": {
                "outcome": "REVISION",
                "outcomeLabel": "版本更新",
                "confidence": 0.92,
                "targetListingId": "L-2024",
                "agreeingSignals": [
                    {"key": "normalizedAddress", "label": "地址", "agrees": True, "detail": "相同"}
                ],
                "contradictingSignals": [
                    {"key": "rent", "label": "租金", "agrees": False, "detail": "不同"}
                ],
                "summary": "與既有物件 L-2024 相同，欄位有更新。",
            },
        }
        # OFFLINE metadata only: shaped like the existing native DTOs. This
        # does not execute a worker, create a SQL graph or qualify live policy.
        self.policy_submission = {
            key: str(uuid5(NAMESPACE_DNS, "offline-policy-" + key)) for key in (
                "intake_id", "transition_id", "audit_event_id", "outbox_event_id", "correlation_id")}
        self.policy_submission.update(processing_state="SUBMITTED", intake_method="URL", version=1, submitted_at=NOW)
        states = ["SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "QUARANTINED"]
        transitions = [{
            "transition_id": self.policy_submission["transition_id"] if index == 1 else str(uuid5(NAMESPACE_DNS, f"offline-policy-transition-{index}")),
            "sequence_no": index, "from_state": states[index - 2] if index > 1 else None,
            "to_state": state, "actor_subject_id": account_id(ACTORS["intake"]["primary"]) if index == 1 else None,
            # The native writers: canonical_intakes_sql.submit, then the start,
            # identity and source-policy workers.
            "service_principal": {2: "native-intake-start", 3: "native-intake-identity",
                                  4: "native-intake-source-policy"}.get(index),
            "permission": {1: "intake.create", 2: "intake.process",
                           3: "source_policy.evaluate", 4: "intake.quarantine"}[index],
            "reason_code": "SOURCE_ACCESS_BLOCKED" if index == 4 else None,
            "expected_version": index - 1 if index > 1 else None, "resulting_version": index,
            "job_id": str(uuid5(NAMESPACE_DNS, f"offline-policy-job-{index}")) if index > 1 else None,
            "source_policy_version": 7 if index >= 3 else None,
            "parser_release_id": None, "source_snapshot_id": None, "match_case_id": None,
            "correlation_id": self.policy_submission["correlation_id"],
            "causation_id": (
                None
                if index == 1
                else (
                    self.policy_submission["outbox_event_id"]
                    if index == 2
                    else str(uuid5(NAMESPACE_DNS, f"offline-policy-causation-{index}"))
                )
            ),
            "occurred_at": NOW,
        } for index, state in enumerate(states, 1)]
        self.policy_intake = {
            "intake_id": self.policy_submission["intake_id"], "tenant_id": TENANT,
            "submitter_subject_id": account_id(ACTORS["intake"]["primary"]),
            "intake_method": "URL", "processing_state": "QUARANTINED", "version": 4,
            "submitted_at": NOW, "correlation_id": self.policy_submission["correlation_id"],
            "scope": {axis: None for axis in ("brand_id", "region_id", "assigned_area_id", "heat_zone_id")},
            "resolution": None, "workflow": None,
            "source_info": {"source_id": "blocked-portal", "recorded_policy_state": "SOURCE_BLOCKED",
                "last_transition_at": NOW, "completed_at": None,
                "url_fields": [{"field_path": field, "classification": "CONFIDENTIAL", "effective":
                    "https://blocked-portal.example.invalid/listing-8812", "masked": False, "mask_reason_code": None}
                    for field in ("originalUrl", "canonicalUrl")]},
            "processing_history": {"intake_id": self.policy_submission["intake_id"], "intake_version": 4,
                "through_sequence": 4, "items": transitions, "next_cursor": None, "previous_cursor": None},
            "processing_evidence": {"intake_id": self.policy_submission["intake_id"], "intake_version": 4,
                "through_at": NOW, "observed_at": NOW, "items": [], "next_cursor": None, "previous_cursor": None},
        }
        self._routes()

    # -- plumbing -----------------------------------------------------------

    def route(self, method: str, pattern: str, handler: Callable[[Ctx], Resp]) -> None:
        self.handlers.append((method, re.compile(pattern), handler))

    @property
    def business_writes(self) -> list[tuple[str, str, str]]:
        return [
            call
            for call in self.calls
            if call[0] in MUTATING and urllib.parse.urlsplit(call[1]).path not in AUTH_PATHS
        ]

    def writes_to(self, fragment: str) -> list[tuple[str, str, str]]:
        return [call for call in self.business_writes if fragment in call[1]]

    def event(
        self,
        ctx: Ctx,
        event_type: str,
        journey: str,
        job_id: str | None = None,
        *,
        action: str = "",
        resource: str = "",
        reason: str = "",
        outcome: str = "accepted",
        metadata: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> str:
        self._event += 1
        event_id = event_id or f"evt-{self._event:04d}"
        if journey not in self.drop_audit and journey not in self.write_response_audit_only:
            event_metadata: dict[str, Any] = {"tenant_id": TENANT}
            if reason:
                event_metadata["reason"] = reason
            if metadata:
                event_metadata.update(metadata)
            self.audit.append(
                {
                    "event_id": event_id,
                    "event_type": event_type,
                    "actor": account_id(ctx.actor),
                    "action": action,
                    "resource": resource,
                    "outcome": outcome,
                    "correlation_id": ctx.headers.get("x-correlation-id"),
                    "job_id": job_id,
                    "metadata": event_metadata,
                }
            )
        return event_id

    def denied(self, ctx: Ctx, journey: str, roles: set[str]) -> Resp | None:
        if journey in self.open_rbac or ctx.roles & roles:
            return None
        return Resp(403, {"error": {"code": "FORBIDDEN"}})

    def request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        body: Any = None,
        headers: Any = None,
        follow_redirects: bool = True,
    ) -> Resp:
        assert authenticated is False, "the journey runner must never send an API bearer"
        assert follow_redirects is False
        headers = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
        cookie = headers.get("cookie", "")
        actor = cookie.split("odp_session=sess-", 1)[1] if "odp_session=sess-" in cookie else ""
        self.calls.append((method, path, actor))
        parts = urllib.parse.urlsplit(path)
        bare = parts.path
        body = dict(body or {})
        if bare == "/login":
            username = str(body.get("username") or "")
            if username in ACCOUNTS and body.get("password") == password_for(username):
                return Resp(
                    200,
                    {"ok": True, "subject": username, "returnTo": body.get("returnTo")},
                    cookies={"odp_session": f"sess-{username}"},
                )
            return Resp(401, {"ok": False, "error": "invalid_credentials"})
        if bare == "/auth/session":
            # The real route returns the server-side account UUID, not the username.
            return Resp(200, {"subject": account_id(actor)}) if actor else Resp(401, {})
        if not actor:
            return Resp(401, {"error": {"code": "unauthenticated"}})
        if method in MUTATING and not headers.get("idempotency-key"):
            return Resp(400, {"error": {"code": "IDEMPOTENCY_KEY_REQUIRED"}})
        if bare == bj.RELEASE_IDENTITY_PATH:
            return Resp(200, deepcopy(self.release_identity))
        if bare == bj.PRINCIPAL_PATH:
            roles = self.account_roles[actor] | (
                {"platform_admin"} if actor in self.admins else set()
            )
            return Resp(
                200,
                {
                    "account_id": account_id(actor),
                    "tenant_id": tenant_of(actor),
                    "roles": sorted(roles),
                },
            )
        if bare == "/api/v1/operator/users":
            return (
                Resp(200, {"users": deepcopy(self.identity_users.get(tenant_of(actor), []))})
                if actor in self.admins else Resp(403, {})
            )
        if bare == bj.IDENTITY_AUDIT_PATH:
            return (
                Resp(200, {"events": deepcopy(self.identity_events.get(tenant_of(actor), []))})
                if actor in self.admins else Resp(403, {})
            )
        query = dict(urllib.parse.parse_qsl(parts.query))
        for verb, pattern, handler in self.handlers:
            match = pattern.fullmatch(bare)
            if verb == method and match:
                ctx = Ctx(actor, ACCOUNTS[actor], method, bare, query, body, headers, match)
                result = handler(ctx)
                actor_tenant = tenant_of(actor)
                if result.status < 400 and bare != "/api/v1/audit/events":
                    self._event += 1
                    action, resource = guard_of(method, bare)
                    self.authorized_paths[f"authz-{self._event}"] = bare
                    self.audit.append(
                        {
                            "event_id": f"authz-{self._event}",
                            "event_type": "security.authorization",
                            "outcome": "allow",
                            "actor": account_id(actor),
                            "action": action,
                            "resource": resource,
                            "correlation_id": headers.get("x-correlation-id"),
                            "metadata": {
                                "tenant_id": actor_tenant,
                                "reason": f"role permits {action} on {resource}",
                            },
                        }
                    )
                elif (
                    method == "POST"
                    and bare in {"/api/v1/audit/evidence/export", "/api/v1/operator/governance/evidence-package"}
                    and result.status == 403
                ):
                    self._event += 1
                    self.audit.append(
                        {
                            "event_id": f"authz-{self._event}",
                            "event_type": "security.authorization",
                            "outcome": "deny",
                            "actor": account_id(actor),
                            "action": "export",
                            "resource": "audit",
                            "correlation_id": headers.get("x-correlation-id"),
                            "metadata": {
                                "tenant_id": actor_tenant,
                                "reason": "role does not permit export on audit",
                            },
                        }
                    )
                elif (
                    method == "POST"
                    and bare in {"/api/v1/audit/evidence/export", "/api/v1/operator/governance/evidence-package"}
                    and result.status == 404
                    and ctx.roles & {"auditor", "compliance_officer"}
                ):
                    self._event += 1
                    self.audit.append(
                        {
                            "event_id": f"authz-{self._event}",
                            "event_type": "security.authorization",
                            "outcome": "allow",
                            "actor": account_id(actor),
                            "action": "export",
                            "resource": "audit",
                            "correlation_id": headers.get("x-correlation-id"),
                            "metadata": {
                                "tenant_id": actor_tenant,
                                "reason": "role permits export on audit",
                            },
                        }
                    )
                return deepcopy(result)
        raise AssertionError(f"unrouted journey request: {method} {path}")

    # -- routes -------------------------------------------------------------

    def _routes(self) -> None:  # noqa: C901 - one table of business routes
        v1 = "/api/v1"

        def audit_events(ctx: Ctx) -> Resp:
            wanted = ctx.query.get("correlation_id")
            actor_tenant = tenant_of(ctx.actor)
            return Resp(
                200,
                {
                    "events": [
                        e
                        for e in self.audit
                        if e["correlation_id"] == wanted
                        and e.get("metadata", {}).get("tenant_id", TENANT) == actor_tenant
                    ]
                },
            )

        self.route("GET", f"{v1}/audit/events", audit_events)

        # operations ---------------------------------------------------------
        def read_issue(ctx: Ctx) -> Resp:
            # Like the real tenant-scoped get_issue: another tenant's issue and one that
            # never existed are the same 404.
            for issue in (self.issue, self.foreign_issue):
                if issue is not None and issue["id"] == ctx.match.group(1) and (
                    issue["tenantId"] == tenant_of(ctx.actor)
                    or "operations" in self.cross_tenant_leak
                ):
                    return Resp(200, {"issue": issue})
            return Resp(404, {"detail": f"issue not found: {ctx.match.group(1)}"})

        def transition(ctx: Ctx) -> Resp:
            if ctx.headers.get("x-operator-role") != "ops-lead":
                return Resp(403, {})
            refused = self.denied(ctx, "operations", {"operations_manager", "executive"})
            if refused:
                return refused
            if ctx.match.group(1) != self.issue["id"]:
                return Resp(404, {})
            action = ctx.match.group(2)
            workflow_audit_id = f"AUD-OPS-{self._event + 1}"
            issue_view = deepcopy(self.issue)
            if action == "transfer":
                issue_view["ownerRoleId"] = ctx.body.get("targetRoleId") or issue_view["ownerRoleId"]
                if ctx.body.get("targetOwnerName"):
                    issue_view["ownerName"] = ctx.body["targetOwnerName"].strip()
            else:
                if action == "triage" and ctx.body.get("severity") in {
                    "low",
                    "medium",
                    "high",
                    "critical",
                }:
                    issue_view["severity"] = ctx.body["severity"]
                issue_view["status"] = f"{action}d" if action.endswith("e") else f"{action}ed"
                issue_view.setdefault("history", []).append({"status": issue_view["status"], "by": ctx.actor})
            issue_view["updatedAt"] = NOW
            envelope_keys = {"issueId", "issueTitle", "storeId", "storeName", "actorRoleId", "actorName", "payload"}
            submission = {
                key: (value.strip() if isinstance(value, str) else value)
                for key, value in ctx.body.items()
                if key not in envelope_keys
            }
            history_key = "outcomeReviews" if action == "outcome" else "workflowRecords"
            self._event += 1
            event_id = f"evt-{self._event:04d}"
            record: dict[str, Any] = {
                "id": workflow_audit_id,
                "issueId": issue_view["id"],
                "storeId": issue_view["storeId"],
                "actorSubjectId": account_id(ctx.actor),
                "actorName": ctx.body.get("actorName") or "營運主管",
                "actorRoleId": ctx.body.get("actorRoleId") or "opsLead",
                "actorEvidence": "authenticated_principal",
                "recordedAt": NOW,
                "correlationId": ctx.headers.get("x-correlation-id"),
                "workflowAuditId": workflow_audit_id,
                "auditEventId": event_id,
                "sourceIssueUpdatedAt": self.issue.get("updatedAt", NOW),
                "evidenceIds": list(issue_view.get("evidenceIds", [])),
                "submission": submission,
            }
            if action != "outcome":
                record["action"] = action
                record.update(bj.STORE_OPS_WORKFLOW_FIXED_FIELDS.get(action, {}))
            issue_view.setdefault(history_key, []).append(record)
            review_record_hash = hashlib.sha256(
                json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
            ).hexdigest()
            audit_meta = {
                "tenant_id": TENANT,
                "actor_subject_id": account_id(ctx.actor),
                "issueId": issue_view["id"],
                "actionType": action,
                "workflowAuditId": workflow_audit_id,
                "reviewRecordHash": review_record_hash,
            }
            if "operations" not in self.non_durable:
                self.issue = issue_view
            if "operations" not in self.drop_audit and "operations" not in self.write_response_audit_only:
                self.audit.append(
                    {
                        "event_id": event_id,
                        "event_type": "operator.store_ops.issue_transition",
                        "actor": account_id(ctx.actor),
                        "action": action,
                        "resource": f"operator/store-ops/issues/{issue_view['id']}",
                        "outcome": "accepted",
                        "correlation_id": ctx.headers.get("x-correlation-id"),
                        "job_id": None,
                        "metadata": audit_meta,
                    }
                )
            return Resp(
                200,
                {
                    "issue": issue_view,
                    "auditEvent": {
                        "id": workflow_audit_id,
                        "metadata": {
                            "issueId": issue_view["id"],
                            "actionType": action,
                            "workflowAuditId": workflow_audit_id,
                            "reviewRecordHash": review_record_hash,
                        },
                    },
                },
            )

        self.route("GET", rf"{v1}/operator/store-ops/issues/([^/]+)", read_issue)
        self.route("POST", rf"{v1}/operator/store-ops/issues/([^/]+)/([^/]+)", transition)

        # growth -------------------------------------------------------------
        def read_plan(ctx: Ctx) -> Resp:
            if ctx.match.group(1) == self.plan["plan_id"] or "growth" in self.cross_tenant_leak:
                return Resp(200, self.plan)
            return Resp(404, {})

        def adlift_report(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "growth", {"marketing_manager"})
            return refused or Resp(200, self.report)

        def price_action(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "growth", {"pricing_manager"})
            if refused:
                return refused
            if ctx.match.group(1) != self.plan["plan_id"]:
                return Resp(404, {})
            price_act = ctx.match.group(2)
            reason = (
                ctx.body["reason"].strip()
                if isinstance(ctx.body.get("reason"), str) and ctx.body["reason"].strip()
                else bj.PRICEOPS_DEFAULT_REASONS.get(price_act, "")
            )
            approval: dict[str, Any] | None = None
            if price_act == "approve":
                # ApprovalRecord.to_dict, the native root of the approve response.
                approval = {
                    "decision_id": f"pricing-approval-{len(self.plan['approvals']) + 1}",
                    "plan_id": self.plan["plan_id"],
                    "actor_id": account_id(ctx.actor),
                    "decision": {"approve": "approved", "reject": "rejected"}.get(
                        ctx.body["decision"], ctx.body["decision"]
                    ),
                    "decision_reason": reason,
                    "approved_at": NOW,
                    "policy_version": "brand-pricing-policy-v1",
                }
            computed: dict[str, Any] | None = None
            if price_act in bj.PRICEOPS_RESULTS:
                computed = price_result(
                    price_act, self.plan, account_id(ctx.actor), ctx.headers.get("x-correlation-id")
                )
            if "growth" not in self.non_durable:
                if approval is not None:
                    self.plan["approvals"].append(deepcopy(approval))
                if computed is not None:
                    self.plan[bj.PRICEOPS_RESULTS[price_act][0]] = deepcopy(computed)
                prev_status = self.plan["status"]
                target_status = {
                    "simulate": "simulated",
                    "optimize": "optimized",
                    "submit": "pending_approval",
                    "activate": "active",
                }.get(price_act)
                if price_act == "approve":
                    decision = str(ctx.body.get("decision") or "").strip().lower()
                    target_status = "approved_for_pilot" if decision in {"approve", "approved"} else "stop"
                assert target_status is not None
                self.plan["status"] = target_status
                self.plan["status_history"].append(
                    {
                        "from_status": prev_status,
                        "to_status": target_status,
                        "actor": account_id(ctx.actor),
                        "reason": reason,
                        "occurred_at": NOW,
                        "correlation_id": ctx.headers.get("x-correlation-id"),
                    }
                )
            audit_action = {
                "submit": "submit",
                "approve": str(ctx.body.get("decision") or "approve"),
                "activate": "execute",
                "simulate": "simulate",
                "optimize": "run_model",
            }.get(price_act, price_act)
            event_id = self.event(
                ctx,
                bj.PRICEOPS_AUDIT_EVENTS[price_act],
                "growth",
                action=audit_action,
                resource=f"priceops/plans/{self.plan['plan_id']}",
                reason=reason,
                metadata={
                    "plan_id": self.plan["plan_id"],
                    **({"decision_id": approval["decision_id"]} if approval else {}),
                },
            )
            # The native replies: ActivationResult, a computed result, an
            # ApprovalRecord, or (submit) the plan itself.
            reply = (
                {"plan": self.plan, "execution": computed}
                if price_act == "activate"
                else computed or approval or {
                    key: value for key, value in self.plan.items()
                    if key not in {"approvals", "simulation", "optimization", "execution"}
                }
            )
            return Resp(
                200,
                {
                    **deepcopy(reply),
                    "audit_event_id": event_id,
                    "correlation_id": ctx.headers.get("x-correlation-id"),
                },
            )

        def adlift_job(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "growth", {"marketing_manager"})
            if refused:
                return refused
            event_id = self.event(
                ctx,
                "adlift.incrementality_evaluated.v1",
                "growth",
                "ALJ-77",
                action="run_model",
                resource="adlift/incrementality-job",
                reason=ctx.body["reason"].strip()
                if isinstance(ctx.body.get("reason"), str) and ctx.body["reason"].strip()
                else "",
            )
            self.report = {**self.report, "report_id": "ALR-77", "report_version": 2}
            return Resp(
                202,
                {
                    "job_id": "ALJ-77",
                    "status": "queued",
                    "audit_event_id": event_id,
                    "correlation_id": ctx.headers.get("x-correlation-id"),
                },
            )

        def adlift_job_status(ctx: Ctx) -> Resp:
            return Resp(
                200,
                {"job_id": ctx.match.group(1), "status": self.job_status, "reports": [self.report]},
            )

        self.route("GET", rf"{v1}/priceops/plans/([^/]+)", read_plan)
        self.route("GET", rf"{v1}/adlift/reports/([^/]+)", adlift_report)
        self.route("POST", rf"{v1}/priceops/plans/([^/]+)/([^/]+)", price_action)
        self.route("POST", rf"{v1}/adlift/incrementality-jobs", adlift_job)
        self.route("GET", rf"{v1}/adlift/incrementality-jobs/([^/]+)", adlift_job_status)

        # expansion ----------------------------------------------------------
        def read_scenario(ctx: Ctx) -> Resp:
            own = ctx.match.group(1) == self.scenario["scenario_id"]
            if own or "expansion" in self.cross_tenant_leak:
                return Resp(200, self.scenario)
            return Resp(404, {})

        def scenario_step(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "expansion", {"executive"})
            if refused:
                return refused
            step = ctx.match.group(2)
            durable = "expansion" not in self.non_durable
            prev_status = self.scenario["status"]
            if step == "solve" and durable:
                self.scenario.update(
                    {
                        "status": "solved",
                        "selected_candidate_id": None,
                        "solve": {
                            "scenario_id": self.scenario["scenario_id"],
                            "result": {
                                "objective": 1.25,
                                "unmodelled_constraint_classes": ["lease_terms"],
                            },
                            "model_version": self.scenario.get("model_version"),
                            "problem_hash": self.scenario["solve"]["problem_hash"],
                            "is_stale": False,
                        },
                    }
                )
            elif step == "submit" and durable:
                self.scenario["status"] = "pending_approval"
                self.scenario["selected_candidate_id"] = self.scenario["scenario_id"]
            elif step == "decide" and durable:
                self.scenario["status"] = ctx.body.get("decision")
                self.scenario["approvals"].append(
                    {
                        "approval_id": f"NP-APP-{len(self.scenario['approvals']) + 1}",
                        "scenario_id": self.scenario["scenario_id"],
                        "actor_id": ctx.body.get("actor_id"),
                        "approval_principal_id": ctx.body.get("actor_id"),
                        "approval_receipt_id": ctx.body.get("approval_receipt_id"),
                        "decision": ctx.body.get("decision"),
                        "reason": ctx.body.get("reason"), "decided_at": NOW,
                        "authentic_approval_verified": True,
                        "solver_problem_hash": self.scenario["solve"]["problem_hash"],
                        "selected_candidate_id": self.scenario["approval_disclosure_readiness"]["selected_candidate_id"],
                        "disclosure_policy_version_id": self.scenario["approval_disclosure_readiness"]["policy_version_id"],
                        "disclosure_acknowledgement_id": self.scenario["approval_disclosure_readiness"]["acknowledgement_id"],
                        "approved_by": ctx.actor,
                        "modelled_constraint_classes": ["CAPITAL"],
                        "unmodelled_constraint_classes": ["LEASE"],
                    }
                )
            if durable:
                self.scenario["status_history"].append(
                    {
                        "from_status": prev_status,
                        "to_status": self.scenario["status"],
                        "actor": (
                            ctx.body.get("actor_id")
                            if step == "decide"
                            else account_id(ctx.actor)
                        ),
                        "reason": (
                            ctx.body.get("reason")
                            if step == "decide"
                            else str(
                                ctx.body.get("reason")
                                or "submitted for network planning approval"
                            ).strip()
                        ),
                        "occurred_at": NOW,
                        "correlation_id": self.scenario["correlation_id"],
                    }
                )
            event_type = {"solve": "netplan.solved", "submit": "netplan.submitted"}.get(
                step, f"netplan.{ctx.body.get('decision')}"
            )
            audit_action = {
                "solve": "run_solver",
                "submit": "submit",
                "decide": str(ctx.body.get("decision") or ""),
            }[step]
            event_id = self.event(
                ctx,
                event_type,
                "expansion",
                action=audit_action,
                resource=f"netplan/scenarios/{self.scenario['scenario_id']}/{step}",
                reason=str(ctx.body.get("reason") or "submitted for network planning approval").strip(),
                metadata={"scenario_id": self.scenario["scenario_id"]},
            )
            # Canonical decide returns ApprovalRecord.to_dict at the root;
            # only GET scenario includes the approvals array.
            if step == "decide":
                return Resp(200, {**self.scenario["approvals"][-1],
                                  "audit_event_id": event_id,
                                  "correlation_id": ctx.headers.get("x-correlation-id")})
            return Resp(
                200,
                {
                    **deepcopy(self.scenario),
                    "audit_event_id": event_id,
                    "correlation_id": ctx.headers.get("x-correlation-id"),
                },
            )

        def operator_solve(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "expansion", {"executive"})
            if refused:
                return refused
            if ctx.match.group(1) != self.rebalance["id"]:
                return Resp(404, {})
            if "expansion" not in self.non_durable:
                prev_status = self.scenario["status"]
                prev_exec_meta = deepcopy(
                    self.scenario.get("solve", {}).get("execution_metadata", {})
                )
                exec_meta: dict[str, Any] = {
                    "mode": "production_oss",
                    "model_version": self.scenario["model_version"],
                    "feature_version": self.scenario["feature_version"],
                    "engines": {
                        "authoritative": {
                            "library": "ortools",
                            "solver": "CP-SAT",
                            "contract_version": NETPLAN_PRODUCTION_SOLVER_VERSION,
                            "status": "optimal",
                        }
                    },
                }
                if isinstance(prev_exec_meta, dict) and "lease_admissibility" in prev_exec_meta:
                    exec_meta["lease_admissibility"] = prev_exec_meta["lease_admissibility"]
                self.scenario.update({
                    "status": "solved", "selected_candidate_id": None,
                    "solve": {"scenario_id": self.scenario["scenario_id"],
                              "solved_at": NOW, "model_version": self.scenario["model_version"],
                              "problem_hash": self.scenario["solve"]["problem_hash"],
                              "is_stale": False,
                              "result": {"solver_status": "optimal",
                                         "infeasible": False,
                                         "solver_version": NETPLAN_PRODUCTION_SOLVER_VERSION,
                                         "modelled_constraint_classes": ["CAPITAL"],
                                         "unmodelled_constraint_classes": ["LEASE"]},
                              "execution_metadata": exec_meta},
                })
                self.scenario["status_history"].append(
                    {
                        "from_status": prev_status,
                        "to_status": "solved",
                        "actor": account_id(ctx.actor),
                        "reason": ctx.body["reason"].strip()
                        if isinstance(ctx.body.get("reason"), str) and ctx.body["reason"].strip()
                        else "",
                        "occurred_at": NOW,
                        "correlation_id": self.scenario["correlation_id"],
                    }
                )
                self.rebalance.update({
                    "status": "netplanreview", "selectedScenarioId": None,
                    "netPlanJob": {
                        "id": self.scenario["scenario_id"],
                        "status": "optimal",
                        "completedAt": NOW,
                        "modelVersion": self.scenario["model_version"],
                        "featureVersion": self.scenario["feature_version"],
                        "solverVersion": NETPLAN_PRODUCTION_SOLVER_VERSION,
                    },
                    "netPlanScenarios": [{"id": self.scenario["scenario_id"],
                                          "modelledConstraintClasses": ["CAPITAL"],
                                          "unmodelledConstraintClasses": ["LEASE"],
                                          "solverStatus": "optimal",
                                          "solverVersion": NETPLAN_PRODUCTION_SOLVER_VERSION,
                                          "isStale": False,
                                          "isInfeasible": False,
                                          "leaseDataProvenance": None}],
                })
            event_id = self.event(
                ctx,
                "rebalance.netplan.solved",
                "expansion",
                action="rebalance.netplan.solved",
                resource=f"operator/network-rebalance/stores/{self.rebalance['id']}",
                reason=ctx.body["reason"].strip()
                if isinstance(ctx.body.get("reason"), str) and ctx.body["reason"].strip()
                else "",
                metadata={
                    "scenarioId": self.scenario["scenario_id"],
                    "solverStatus": "optimal",
                    "solverVersion": NETPLAN_PRODUCTION_SOLVER_VERSION,
                },
            )
            return Resp(
                200,
                {
                    "store": self.rebalance,
                    "auditEvent": (
                        {"id": None}
                        if "expansion" in self.drop_audit
                        else {
                            "id": event_id,
                            "occurredAt": NOW,
                            "actorRoleId": "expansionManager",
                            "actorName": ctx.actor,
                            "category": "workflow",
                            "action": "rebalance.netplan.solved",
                            "targetType": "rebalanceStore",
                            "targetId": self.rebalance["id"],
                            "correlationId": ctx.headers.get("x-correlation-id"),
                            "metadata": {
                                "scenarioId": self.scenario["scenario_id"],
                                "solverStatus": "optimal",
                                "solverVersion": NETPLAN_PRODUCTION_SOLVER_VERSION,
                                "alternativeCount": 1,
                            },
                        }
                    ),
                    "correlationId": ctx.headers.get("x-correlation-id"),
                },
            )

        self.route("GET", rf"{v1}/operator/network-rebalance", lambda ctx: Resp(200, {"stores": [self.rebalance]}))
        self.route("POST", rf"{v1}/operator/network-rebalance/stores/([^/]+)/netplan/solve", operator_solve)
        self.route("GET", rf"{v1}/netplan/scenarios/([^/]+)", read_scenario)
        self.route("POST", rf"{v1}/netplan/scenarios/([^/]+)/(solve|submit|decide)", scenario_step)

        # governance ---------------------------------------------------------
        def _gov_operator_role_allowed(ctx: Ctx) -> str | None:
            from apps.api.oday_api.security.dependencies import _OPERATOR_ROLE_BY_PLATFORM_ROLE
            from shared.auth import Role

            allowed: set[str] = set()
            for role_name in ctx.roles:
                try:
                    allowed.update(_OPERATOR_ROLE_BY_PLATFORM_ROLE.get(Role(role_name), ()))
                except ValueError:
                    continue
            if not allowed:
                return None
            requested = ctx.headers.get("x-operator-role", "").strip()
            if requested:
                return requested if requested in allowed else None
            return sorted(allowed)[0]

        def snapshot(ctx: Ctx) -> Resp:
            return Resp(200, self.governance)

        def _has_canonical_source_access(roles: frozenset[str]) -> bool:
            return bool(roles & {"site_reviewer", "expansion_user", "executive"})

        def _project_operator_package_row(row: dict[str, Any]) -> dict[str, Any]:
            export_id = row["export_id"]
            audit_event_id = (
                row["_audit_event_id"] if "_audit_event_id" in row else f"evt-{export_id}"
            )
            correlation_id = (
                row["_correlation_id"] if "_correlation_id" in row else f"corr-{export_id}"
            )
            bundle_checksum = (
                row["_bundle_checksum"]
                if "_bundle_checksum" in row
                else hashlib.sha256(f"bundle:{export_id}".encode()).hexdigest()
            )
            record_hash = (
                row["_record_hash"]
                if "_record_hash" in row
                else hashlib.sha256(f"record:{export_id}".encode()).hexdigest()
            )
            return {
                "id": export_id,
                "range": f"{row['period_start']} – {row['period_end']}",
                "mod": "SiteScore",
                "fmt": "json",
                "t": row["generated_at"],
                "by": row.get("_requested_by"),
                "module": "SiteScore",
                "entityRef": row["decision_id"],
                "decisionId": row["decision_id"],
                "decisionVersion": row.get("_decision_version", self.evidence_source["decision_version"]),
                "sections": list(row.get("_sections", ["decision_log", "audit"])),
                "reason": row["reason"],
                "programLabel": row.get("_program_label"),
                "auditEventId": audit_event_id,
                "correlationId": correlation_id,
                "sourceDigest": row.get("_source_digest"),
                "artifactSha256": row.get("_artifact_sha256"),
                "bundleChecksum": bundle_checksum,
                "recordHash": record_hash,
                "classification": row["classification"],
                "retentionPolicy": bj.OPERATOR_EXPORT_RETENTION_CLASS,
                "retainUntil": row["retain_until"],
                "legalHold": row["legal_hold"],
                "purgedAt": row["purged_at"],
                "deliveryStatus": row["delivery_status"],
                "externalAcknowledged": row["external_acknowledged"],
                "downloadReady": row["download_ready"],
            }

        def list_evidence_packages(ctx: Ctx) -> Resp:
            if _gov_operator_role_allowed(ctx) is None:
                return Resp(403, {"error": {"code": "FORBIDDEN"}})
            actor_tenant = tenant_of(ctx.actor)
            items = [
                _project_operator_package_row(row)
                for row in self.evidence_exports
                if row.get("_requested_by") == account_id(ctx.actor)
                and row.get("_tenant_id", TENANT) == actor_tenant
            ]
            return Resp(
                200,
                {
                    "items": items,
                    "count": len(items),
                    "correlation_id": ctx.headers.get("x-correlation-id"),
                },
            )

        def decision(ctx: Ctx) -> Resp:
            if ctx.body.get("action") not in {"approve", "return", "reject"}:
                return Resp(422, {})
            refused = self.denied(ctx, "governance", {"operations_manager", "executive"})
            if refused:
                return refused
            approval = next(
                (a for a in self.governance["approvals"] if a["id"] == ctx.body.get("approvalId")),
                None,
            )
            if approval is None and "governance" not in self.cross_tenant_leak:
                return Resp(404, {"error": {"code": "NOT_FOUND"}})
            if approval is not None and "governance" not in self.non_durable:
                approval["status"] = {
                    "approve": "approved",
                    "return": "returned",
                    "reject": "rejected",
                }[ctx.body["action"]]
                self.governance["decisions"].append({
                    "id": "DEC-1", "approvalId": approval["id"],
                    "finalDecision": {"approve": "Approved", "return": "Returned", "reject": "Rejected"}[ctx.body["action"]],
                    "reason": ctx.body.get("reason") or "",
                    "actor": ctx.body.get("actorName"), "decidedAt": NOW,
                })
            if "governance" not in self.drop_audit:
                self.governance["auditRows"].append(
                    {
                        "id": "AUD-GOV-1",
                        "category": "approval",
                        "correlationId": ctx.headers.get("x-correlation-id"),
                        "actor": ctx.body.get("actorName"),
                        "action": {"approve": "決策核准", "return": "決策退回", "reject": "決策駁回"}[ctx.body["action"]],
                        "entityRef": (approval or {}).get("entityRef") or ctx.body.get("approvalId"),
                        "reason": ctx.body.get("reason") or "",
                    }
                )
            return Resp(
                200,
                {
                    "approvalId": ctx.body.get("approvalId"),
                    "action": ctx.body["action"],
                    "status": {"approve": "approved", "return": "returned", "reject": "rejected"}[ctx.body["action"]],
                    "finalDecision": {"approve": "Approved", "return": "Returned", "reject": "Rejected"}[ctx.body["action"]],
                    "decision": {"id": "DEC-1", "approvalId": ctx.body.get("approvalId"),
                                 "finalDecision": {"approve": "Approved", "return": "Returned", "reject": "Rejected"}[ctx.body["action"]],
                                 "reason": ctx.body.get("reason") or "符合風險與預算規範",
                                 "actor": ctx.body.get("actorName"), "decidedAt": NOW},
                    "correlation_id": ctx.headers.get("x-correlation-id"),
                },
            )

        def _record_retained_export(
            ctx: Ctx,
            *,
            decision_id: str,
            decision_version: int,
            sections: list[str],
            reason: str,
            from_time: str,
            to_time: str,
            program_label: str | None = None,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            sequence = len(self.evidence_exports) + 1
            export_id = export_uuid("export", sequence)
            artifact_sha = hashlib.sha256(
                json.dumps(
                    {
                        "decision_id": decision_id,
                        "sections": sections,
                        "reason": reason,
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            record_hash = hashlib.sha256(f"{export_id}:{artifact_sha}".encode()).hexdigest()
            bundle_checksum = hashlib.sha256(f"bundle:{record_hash}".encode()).hexdigest()
            corr = ctx.headers.get("x-correlation-id")
            audit_journey = (
                "governance" if "governance" in self.drop_audit else "governance_export"
            )
            audit_event_id = self.event(
                ctx,
                "audit.evidence_export.v1",
                audit_journey,
                action="export",
                resource=f"audit-evidence/{export_id}",
                reason=reason,
                outcome="success",
                event_id=export_uuid("audit", sequence),
                metadata={
                    "tenant_id": tenant_of(ctx.actor),
                    "purpose": reason,
                    "decision_id": decision_id,
                    "candidate_id": self.evidence_source["candidate_id"],
                    "selected_sections": list(sections),
                    "program_label": program_label,
                    "classification": "CONFIDENTIAL",
                    "masking_profile": "masked",
                    "artifact_sha256": artifact_sha,
                    "source_digest": self.evidence_source["source_digest"],
                    "bundle_checksum": bundle_checksum,
                    "external_acknowledged": False,
                },
            )
            row = {
                "_requested_by": account_id(ctx.actor),
                "_tenant_id": tenant_of(ctx.actor),
                "_correlation_id": corr,
                "_audit_event_id": audit_event_id,
                "_record_hash": record_hash,
                "_artifact_sha256": artifact_sha,
                "_bundle_checksum": bundle_checksum,
                "_source_digest": self.evidence_source["source_digest"],
                "_decision_version": decision_version,
                "_sections": list(sections),
                "_program_label": program_label,
                "export_id": export_id,
                "decision_id": decision_id,
                "reason": reason,
                "generated_at": "2026-10-08T07:00:00+00:00",
                "period_start": from_time,
                "period_end": to_time,
                "classification": "confidential",
                "masked": True,
                "retain_until": "2031-10-08T07:00:00+00:00",
                "legal_hold": False,
                "purged_at": None,
                "delivery_status": "pending",
                "external_acknowledged": False,
                "download_ready": False,
            }
            if (
                "governance" not in self.non_durable
                and "governance_export" not in self.non_durable
            ):
                self.evidence_exports.append(row)
            export_meta = {
                "export_id": export_id,
                "record_hash": record_hash,
                "artifact_sha256": artifact_sha,
                "artifact_bytes": 1024,
                "artifact_media_type": "application/json",
                "delivery_status": "pending",
                "external_acknowledged": False,
                "download_ready": False,
                "receipt_id": export_uuid("receipt", sequence),
                "replayed": False,
                "correlation_id": corr,
            }
            return row, export_meta

        def export_evidence_package(ctx: Ctx) -> Resp:
            # Formal operator Governance export backed by GeneralSiteScoreRetainedExport.
            selected_role = _gov_operator_role_allowed(ctx)
            if selected_role is None:
                return Resp(403, {"error": {"code": "FORBIDDEN"}})
            refused = self.denied(ctx, "governance_export", {"auditor", "compliance_officer"})
            if refused:
                return refused
            if ctx.body.get("modules") != ["SiteScore"]:
                return Resp(503, {"detail": "CANONICAL_EVIDENCE_EXPORT_REQUIRED"})
            if not _has_canonical_source_access(ctx.roles):
                return Resp(403, {"detail": "CANONICAL_EVIDENCE_SCOPE_DENIED"})
            if set(ctx.body) - bj.OPERATOR_EVIDENCE_EXPORT_FIELDS:
                return Resp(422, {"detail": "unexpected fields forbidden"})
            if not ctx.headers.get("idempotency-key", "").strip():
                return Resp(422, {"detail": "Idempotency-Key required"})
            problems = bj._governance_export_body_problems(ctx.body)
            if problems:
                fmt = str(ctx.body.get("format") or "").strip().lower()
                if fmt in {"pdf", "csv"}:
                    return Resp(503, {"detail": "CANONICAL_EVIDENCE_INPUT_REQUIRED:unimplemented_artifact_format"})
                return Resp(422, {"detail": "; ".join(problems)})
            normalized = bj.governance_export_outcome(ctx.body)
            if normalized["decision_id"] != self.evidence_source["decision_id"]:
                return Resp(404, {"detail": "retained evidence source not available"})
            if normalized["expected_decision_version"] != self.evidence_source["decision_version"]:
                return Resp(503, {"detail": "CANONICAL_EVIDENCE_VERSION_CHANGED"})
            row, export_meta = _record_retained_export(
                ctx,
                decision_id=normalized["decision_id"],
                decision_version=normalized["expected_decision_version"],
                sections=normalized["sections"],
                reason=normalized["reason"],
                from_time=normalized["from_time"],
                to_time=normalized["to_time"],
                program_label=normalized.get("program_label"),
            )
            pkg = {
                "id": export_meta["export_id"],
                "file": f"{export_meta['export_id']}.json",
                "size": f"{export_meta['artifact_bytes']} B",
                "range": f"{row['period_start']} – {row['period_end']}",
                "scope": {
                    "dateFrom": row["period_start"],
                    "dateTo": row["period_end"],
                    "modules": ["SiteScore"],
                    "contents": list(normalized["sections"]),
                },
                "format": "json",
                "actor": row["_requested_by"],
                "role": selected_role,
                "correlationId": export_meta["correlation_id"],
                "retentionPolicy": bj.OPERATOR_EXPORT_RETENTION_CLASS,
                "generatedAt": row["generated_at"],
                "decisionId": row["decision_id"],
                "decisionVersion": row["_decision_version"],
                "sections": list(normalized["sections"]),
                "reason": row["reason"],
                "programLabel": row["_program_label"],
                "auditEventId": row["_audit_event_id"],
                "sourceDigest": row["_source_digest"],
                "bundleChecksum": row["_bundle_checksum"],
                "recordHash": row["_record_hash"],
                "artifactSha256": row["_artifact_sha256"],
                "artifactBytes": export_meta["artifact_bytes"],
                "artifactMediaType": export_meta["artifact_media_type"],
                "retainUntil": row["retain_until"],
                "classification": row["classification"],
                "deliveryStatus": export_meta["delivery_status"],
                "externalAcknowledged": export_meta["external_acknowledged"],
                "downloadReady": export_meta["download_ready"],
                "receiptId": export_meta["receipt_id"],
            }
            return Resp(
                200,
                {
                    "package": pkg,
                    "export": {k: v for k, v in export_meta.items() if k != "correlation_id"},
                    "correlation_id": export_meta["correlation_id"],
                },
            )

        def list_canonical_evidence_exports(ctx: Ctx) -> Resp:
            from shared.auth import Action, Principal, Role, Scope, rbac_allows

            actor_tenant = tenant_of(ctx.actor)
            parsed_roles = frozenset(
                Role(name) for name in ctx.roles if name in Role._value2member_map_
            )
            principal = Principal(
                subject_id=account_id(ctx.actor),
                roles=parsed_roles,
                scope=Scope(tenant_id=actor_tenant),
            )
            if not rbac_allows(principal, "audit", Action.VIEW):
                return Resp(403, {"detail": "CANONICAL_EVIDENCE_SCOPE_DENIED"})
            if (
                ctx.roles & {"auditor", "compliance_officer"}
                and not _has_canonical_source_access(ctx.roles)
            ):
                return Resp(404, {"detail": "CANONICAL_EVIDENCE_SCOPE_DENIED"})
            rows = [
                {k: deepcopy(v) for k, v in row.items() if not k.startswith("_")}
                for row in self.evidence_exports
                if row.get("_requested_by") == account_id(ctx.actor)
                and row.get("_tenant_id", TENANT) == actor_tenant
            ]
            return Resp(200, {"exports": rows})

        def list_canonical_evidence_sources(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "governance_export", {"auditor", "compliance_officer"})
            if refused:
                return refused
            if not _has_canonical_source_access(ctx.roles):
                return Resp(404, {"detail": "CANONICAL_EVIDENCE_SCOPE_DENIED"})
            actor_tenant = tenant_of(ctx.actor)
            src = (
                self.foreign_evidence_source
                if actor_tenant == FOREIGN_TENANT
                else self.evidence_source
            )
            return Resp(
                200,
                {
                    "sources": [deepcopy(src)],
                    "supported_modules": ["SiteScore"],
                    "supported_sections": ["decision_log", "audit"],
                    "limits": "recorded_decision_audit_with_optional_partial_chain",
                },
            )

        def canonical_evidence_ledger(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "governance_export", {"auditor", "compliance_officer"})
            if refused:
                return refused
            raw_corr = ctx.query.get("correlation_id")
            normalized_corr: str | None = None
            if raw_corr is not None:
                if not raw_corr.strip():
                    return Resp(422, {"detail": "Actual correlation_id required"})
                normalized_corr = raw_corr.strip()
            actor_tenant = tenant_of(ctx.actor)
            tenant_rows = [
                row
                for row in self.evidence_exports
                if row.get("_tenant_id", TENANT) == actor_tenant
                or (
                    actor_tenant == FOREIGN_TENANT
                    and row.get("decision_id") == self.foreign_evidence_source["decision_id"]
                )
            ]
            digest = hashlib.sha256(
                json.dumps(
                    [
                        {
                            "record_hash": row.get("_record_hash"),
                            "correlation_id": row.get("_correlation_id"),
                            "owned_by_caller": row.get("_requested_by") == account_id(ctx.actor),
                        }
                        for row in tenant_rows
                    ],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            matched = (
                [row for row in tenant_rows if row.get("_correlation_id") == normalized_corr]
                if normalized_corr is not None
                else []
            )
            return Resp(
                200,
                {
                    "tenant_id": actor_tenant,
                    "correlation_id": normalized_corr,
                    "tenant_retained_count": len(tenant_rows),
                    "tenant_retained_digest": digest,
                    "correlation_match_count": len(matched) if normalized_corr is not None else None,
                    "correlation_export_ids": (
                        [
                            row["export_id"]
                            for row in matched
                            if row.get("_requested_by") == account_id(ctx.actor)
                        ]
                        if normalized_corr is not None
                        else []
                    ),
                    "observer_coverage": {
                        "effective_classification": "HIGHLY_RESTRICTED",
                        "required_classification": "HIGHLY_RESTRICTED",
                        "covers_all_classifications": True,
                        "candidate_scope": "tenant_wide",
                        "restricted_candidate_axes": [],
                        "covers_all_candidates": True,
                        "complete": True,
                    },
                },
            )

        def export_canonical_evidence(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "governance_export", {"auditor", "compliance_officer"})
            if refused:
                return refused
            if not ctx.headers.get("idempotency-key", "").strip():
                return Resp(422, {"detail": "Idempotency-Key required"})
            if set(ctx.body) - bj.CANONICAL_EVIDENCE_EXPORT_FIELDS:
                return Resp(422, {"detail": "extra fields forbidden"})
            if not _has_canonical_source_access(ctx.roles):
                return Resp(404, {"detail": "retained evidence source not available"})
            if ctx.body.get("decision_id") != self.evidence_source["decision_id"]:
                return Resp(404, {"detail": "retained evidence source not available"})
            if ctx.body.get("expected_decision_version") != self.evidence_source["decision_version"]:
                return Resp(503, {"detail": "CANONICAL_EVIDENCE_VERSION_CHANGED"})
            _row, export_meta = _record_retained_export(
                ctx,
                decision_id=ctx.body["decision_id"],
                decision_version=ctx.body["expected_decision_version"],
                sections=list(ctx.body["sections"]),
                reason=ctx.body["reason"],
                from_time=ctx.body["from_time"],
                to_time=ctx.body["to_time"],
                program_label=ctx.body.get("program_label"),
            )
            return Resp(201, export_meta)

        self.route("GET", rf"{v1}/operator/governance/snapshot", snapshot)
        self.route("GET", rf"{v1}/operator/governance/evidence-packages", list_evidence_packages)
        self.route("POST", rf"{v1}/operator/governance/decisions", decision)
        self.route("POST", rf"{v1}/operator/governance/evidence-package", export_evidence_package)
        self.route("GET", rf"{v1}/audit/evidence/exports", list_canonical_evidence_exports)
        self.route("GET", rf"{v1}/audit/evidence/sources", list_canonical_evidence_sources)
        self.route("GET", rf"{v1}/audit/evidence/ledger", canonical_evidence_ledger)
        self.route("POST", rf"{v1}/audit/evidence/export", export_canonical_evidence)

        # franchise ----------------------------------------------------------
        def own_store(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "franchise", {"franchisee"})
            if refused:
                return refused
            own = ctx.query.get("storeId") == self.store["store"]["id"]
            if own or "franchise" in self.cross_tenant_leak:
                return Resp(200, self.store)
            return Resp(403, {"error": {"code": "STORE_SCOPE_MISMATCH"}})

        def field_report(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "franchise", {"franchisee"})
            if refused:
                return refused
            if ctx.body.get("storeId") != self.store["store"]["id"]:
                return Resp(403, {})
            report = {"reportId": f"FR-{len(self.store['reports']) + 1}", **ctx.body,
                      "subjectId": account_id(ctx.actor), "status": "received", "createdAt": NOW,
                      "correlationId": ctx.headers.get("x-correlation-id")}
            if "franchise" not in self.non_durable:
                self.store["reports"].append(report)
            event_id = self.event(
                ctx,
                "operator.shell.franchisee.report",
                "franchise",
                action="report",
                resource=f"operator/shell/franchisee/reports/{report['reportId']}",
                metadata={
                    "reportId": report["reportId"],
                    "storeId": report["storeId"],
                    "category": report["category"],
                    "reasonDigest": bj.outcome_content_digest(
                        {"reason": str(report["message"]).strip()}
                    ),
                },
            )
            audit = (
                {
                    "id": "AUD-SHELL-1" if "franchise" in self.write_response_audit_only else event_id,
                    "metadata": {"correlationId": ctx.headers.get("x-correlation-id")},
                }
                if "franchise" not in self.drop_audit
                else {}
            )
            return Resp(201, {"report": report, "auditEvent": audit})

        self.route("GET", rf"{v1}/operator/shell/franchisee", own_store)
        self.route("POST", rf"{v1}/operator/shell/franchisee/reports", field_report)

        # intake -------------------------------------------------------------
        def read_intake(ctx: Ctx) -> Resp:
            if ctx.match.group(1) == self.intake["id"] or "intake" in self.cross_tenant_leak:
                return Resp(200, self.intake)
            return Resp(404, {})

        def decide_intake(ctx: Ctx) -> Resp:
            if ctx.body.get("action") not in {
                "create",
                "revise",
                "duplicate",
                "quarantine",
                "reject",
            } or not ctx.body.get("reason"):
                return Resp(422, {})
            if ctx.headers.get("x-operator-role") != "expansion-manager":
                return Resp(403, {})
            refused = self.denied(ctx, "intake", {"site_reviewer"})
            if refused:
                return refused
            if "if-match" not in ctx.headers:
                return Resp(428, {"detail": "PRECONDITION_REQUIRED"})
            if ctx.headers["if-match"] != f'W/"{self.intake["version"]}"':
                return Resp(409, {"detail": "VERSION_CONFLICT"})
            action = ctx.body["action"]
            # Follows NetworkListingService.decide_intake as mask_intake serves
            # it; test_intake_double_follows_the_native_decision compares both.
            before_after: dict[str, Any] = {"stage": {"before": self.intake["stage"]}}
            from modules.external_data.application.assisted_intake import effective_fields

            facts = effective_fields(self.intake["parsedFields"])
            if "intake" not in self.non_durable:
                self.intake["version"] += 1
                self.intake["stage"] = {"quarantine": "QUARANTINED", "reject": "FAILED"}.get(action, "READY")
                snapshot_id = self.intake.get("snapshotId")
                # The listing repository stores numbers, whatever the form supplied.
                facts.update({key: float(facts[key]) for key in ("rent", "areaPing")
                              if action in {"create", "revise"} and key in facts})
                match = self.intake.get("matchResult")
                retarget = {"confidence": None, "agreeingSignals": [], "contradictingSignals": []}
                if action == "create":
                    target_id = "L-2030"
                    self.listings.append({
                        "id": target_id, "tenantId": TENANT, "sourceId": self.intake["sourceId"],
                        "status": "new", "snapshotId": snapshot_id,
                        "sourceEvidence": [snapshot_id] if snapshot_id else [],
                        "sourceUrl": self.intake["originalUrl"],
                        "sourceListingId": facts.get("providerListingId") or "",
                        "heatZoneId": self.intake.get("heatZoneId"), "address": facts["address"],
                        "rentPerMonth": facts["rent"], "areaPing": facts["areaPing"],
                        "floor": facts.get("floor") or "",
                    })
                    match = {**(match or {}), **retarget, "targetListingId": target_id,
                             "outcome": "NEW", "outcomeLabel": "新物件",
                             "summary": f"已手動建立為新物件 {target_id}。"}
                    before_after["listings_count"] = {
                        "before": len(self.listings) - 1, "after": len(self.listings)}
                elif action in {"revise", "duplicate"}:
                    # The intake's own snapshot joins the target's evidence;
                    # only revise edits the facts.
                    target = self.listings[0]
                    prior = deepcopy(target)
                    if snapshot_id and snapshot_id not in target["sourceEvidence"]:
                        target["sourceEvidence"].append(snapshot_id)
                    target["status"] = "watching"
                    if action == "revise":
                        # A fact the intake does not have leaves the target's own.
                        target.update(rentPerMonth=facts.get("rent", target["rentPerMonth"]),
                                      areaPing=facts.get("areaPing", target["areaPing"]),
                                      floor=facts.get("floor", target["floor"]))
                        before_after.update({
                            change: {"before": prior[name], "after": target[name]}
                            for change, name in (("target_rent", "rentPerMonth"),
                                                 ("target_area", "areaPing"), ("target_floor", "floor"))
                        })
                        if not match:
                            match = {"targetListingId": target["id"], "confidence": None}
                        elif match.get("targetListingId") != target["id"]:
                            match = {**match, **retarget, "targetListingId": target["id"]}
                        match["summary"] = f"已手動將版本更新至既有物件 {target['id']}。"
                    else:
                        before_after["target_evidence_count"] = {
                            "before": len(prior["sourceEvidence"]),
                            "after": len(target["sourceEvidence"])}
                        match["summary"] = f"已手動標記為重複並合併至 {target['id']}。"
                    # Sync through the same Listing persistence contract as NetworkListingService.
                    target["rentPerMonth"] = float(target["rentPerMonth"])
                    target["areaPing"] = float(target["areaPing"])
                    _ = target["floor"]
                else:
                    match = dict(match) if match else {
                        "outcome": "QUARANTINED", "outcomeLabel": "已隔離", "confidence": 0.0,
                        "targetListingId": None, "agreeingSignals": [], "contradictingSignals": []}
                    if action == "quarantine":
                        match["outcome"] = "QUARANTINED"
                    match["summary"] = {"quarantine": "已手動送交隔離。原因：",
                                        "reject": "已拒絕此送件。原因："}[action] + ctx.body["reason"].strip()
                self.intake["matchResult"] = match
            before_after["stage"]["after"] = self.intake["stage"]
            if "intake" not in self.drop_audit:
                self.intake["auditEvents"].append(
                    {
                        "id": "AUD-INTAKE-1",
                        "actorName": account_id(ctx.actor),
                        "targetId": self.intake["id"],
                        "action": f"intake.decide.{ctx.body['action']}",
                        "correlationId": ctx.headers.get("x-correlation-id"),
                        "metadata": {"decision": action, "stage": self.intake["stage"],
                                     "reason": str(ctx.body.get("reason") or "").strip(),
                                     "targetListingId": (self.intake["matchResult"] or {}).get("targetListingId"),
                                     "beforeAfter": before_after},
                    }
                )
            return Resp(200, self.intake)

        def submit_native_intake(ctx: Ctx) -> Resp:
            refused = self.denied(ctx, "intake", {"site_reviewer", "expansion_user"})
            if refused:
                return refused
            assert "if-match" not in ctx.headers  # collection admission has no resource version
            self.policy_bodies.append(deepcopy(ctx.body))
            if (
                "intake" not in self.drop_audit
                and "intake_policy" not in self.drop_audit
                and "intake" not in self.write_response_audit_only
                and "intake_policy" not in self.write_response_audit_only
            ):
                self.audit.append(
                    {
                        "event_id": self.policy_submission["audit_event_id"],
                        "event_type": "intake.submitted",
                        "actor": account_id(ctx.actor),
                        "action": "intake.create",
                        "resource": f"canonical-intakes/{self.policy_submission['intake_id']}",
                        "outcome": "accepted",
                        "correlation_id": self.policy_submission["correlation_id"],
                        "metadata": {
                            "tenant_id": TENANT,
                            "intake_id": self.policy_submission["intake_id"],
                            "reason": str(ctx.body.get("reason") or "").strip(),
                        },
                    }
                )
            return Resp(201, self.policy_submission, headers={"idempotency-replayed": "false"})

        def read_native_intake(ctx: Ctx) -> Resp:
            assert ctx.query == {"include_source": "true", "include_history": "true", "include_evidence": "true"}
            if ctx.match.group(1) != self.policy_submission["intake_id"]:
                return Resp(404, {})
            row = deepcopy(self.policy_intake)
            if self.policy_pending_reads:
                self.policy_pending_reads -= 1
                row["processing_state"] = "CHECKING_SOURCE_POLICY"
            if self.policy_open:
                # A source-policy label alone cannot erase actual retrieval.
                row["processing_evidence"]["items"] = [{"kind": "SNAPSHOT"}]
            return Resp(200, row)

        self.route(
            "GET",
            rf"{v1}/operator/network-listings",
            lambda ctx: Resp(200, {"listings": self.listings}),
        )
        self.route("POST", rf"{v1}/canonical-intakes", submit_native_intake)
        self.route("GET", rf"{v1}/canonical-intakes/([^/]+)", read_native_intake)
        self.route("GET", rf"{v1}/operator/network-listings/intake/([^/]+)", read_intake)
        self.route("POST", rf"{v1}/operator/network-listings/intake/([^/]+)/decide", decide_intake)


class RuntimeApi:
    """Offline double of the side-effect-free deployed identity endpoint."""

    def __init__(
        self, *, sha: str = SHA, profile: str = "full", valid: Any = True, digest: str = ""
    ) -> None:
        self.digest = digest
        self.sha = sha
        self.profile = profile
        self.valid = valid
        self.calls: list[str] = []

    def request(self, method: str, path: str, *, authenticated: bool = True, **_: Any) -> Resp:
        assert authenticated is False
        self.calls.append(f"{method} {path}")
        if path == "/platform/version":
            return Resp(200, {"release_sha": self.sha})
        if path == bj.RELEASE_IDENTITY_PATH:
            return Resp(200, {
                "release_sha": self.sha, "release_profile": self.profile,
                "release_profile_valid": self.valid, "manifest_digest": self.digest or DIGEST,
            })
        if path == "/readiness":
            raise AssertionError("Provider-probing readiness must not be used for admission")
        raise AssertionError(f"unrouted runtime request: {method} {path}")


class Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


# ---------------------------------------------------------------------------
# Release manifest and scope authorization
# ---------------------------------------------------------------------------


def manifest(profile: str = "full", **extra: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema_version": 1,
        "candidate_sha": SHA,
        "source_repository": "alfloop-dev/odayplus",
        "images": {"api": f"oday-api@sha256:{'1' * 64}", "web": f"oday-web@sha256:{'2' * 64}"},
        **extra,
    }
    profile_block = release_manifest.build_release_profile(profile, target_environment="dev")
    if profile_block is not None:
        document["release_profile"] = profile_block
    document["manifest_digest"] = release_manifest.compute_manifest_digest(document)
    return document


FULL_MANIFEST = manifest()
DIGEST = FULL_MANIFEST["manifest_digest"]


def journey_scopes() -> dict[str, dict[str, Any]]:
    def base(journey_id: str, records: dict[str, str], foreign: dict[str, str]) -> dict[str, Any]:
        return {
            "tenant_id": TENANT,
            "foreign_tenant_id": FOREIGN_TENANT,
            "actors": dict(ACTORS[journey_id]),
            "account_ids": {
                slot: account_id(username) for slot, username in ACTORS[journey_id].items()
            },
            "records": records,
            "foreign_records": foreign,
            "writes": {},
        }

    scopes = {
        "operations": base("operations", {"issue_id": "SO-ISS-1001"}, {"issue_id": "SO-ISS-9901"}),
        "growth": base(
            "growth",
            {"plan_id": "PLN-2001", "campaign_id": "CMP-3001"},
            {"plan_id": "PLN-9902"},
        ),
        "expansion": base(
            "expansion",
            {
                "scenario_id": "NP-SCN-31",
                "rebalance_store_id": "RB-801",
                "modelled_class": "CAPITAL",
                "unmodelled_class": "LEASE",
            },
            {"scenario_id": "NP-SCN-99"},
        ),
        "governance": base(
            "governance",
            {"approval_id": "GOV-APR-4001", "evidence_decision_id": "sitescore-decision-7001"},
            {
                "approval_id": "GOV-APR-9904",
                "evidence_decision_id": "sitescore-decision-foreign-9001",
            },
        ),
        "franchise": base("franchise", {"store_id": "ST-0412"}, {"store_id": "ST-0999"}),
        "intake": base("intake", {"intake_id": "LI-6001"}, {"intake_id": "LI-9906"}),
    }
    scopes["operations"]["writes"] = {
        "transition": {"action": "triage", "body": {"notes": "Field lead to inspect the chiller"}}
    }
    scopes["growth"]["writes"] = {
        "price_action": {"action": "submit", "body": {"reason": "Q4 basket price move"}},
        "adlift_job": {
            "action": "incrementality",
            "body": {
                "campaigns": [
                    {
                        "campaign_id": "CMP-3001",
                        "name": "Q4 Offline Incrementality Campaign",
                        "channel": "paid_search",
                        "campaign_configuration_revision": 1,
                        "declared_data_version": "data-2026-10-08",
                        "source_snapshot_ids": ["snap-201"],
                        "treatment_store_ids": ["ST-0412"],
                        "candidate_control_store_ids": ["ST-0413"],
                        "pre_period_start": "2026-09-01",
                        "pre_period_end": "2026-09-14",
                        "campaign_period_start": "2026-09-15",
                        "campaign_period_end": "2026-09-28",
                        "ad_spend": 1200.0,
                        "observations": [
                            {
                                "store_id": "ST-0412",
                                "business_date": "2026-09-01",
                                "revenue": 1000.0,
                                "gross_margin": 420.0,
                                "ad_spend": 0.0,
                                "source_snapshot_ids": ["snap-201"],
                            },
                            {
                                "store_id": "ST-0413",
                                "business_date": "2026-09-01",
                                "revenue": 995.0,
                                "gross_margin": 415.0,
                                "ad_spend": 0.0,
                                "source_snapshot_ids": ["snap-201"],
                            },
                            {
                                "store_id": "ST-0412",
                                "business_date": "2026-09-15",
                                "revenue": 1150.0,
                                "gross_margin": 480.0,
                                "ad_spend": 120.0,
                                "source_snapshot_ids": ["snap-201"],
                            },
                            {
                                "store_id": "ST-0413",
                                "business_date": "2026-09-15",
                                "revenue": 998.0,
                                "gross_margin": 417.0,
                                "ad_spend": 0.0,
                                "source_snapshot_ids": ["snap-201"],
                            },
                        ],
                    }
                ],
                "reason": "Offline Q4 AdLift incrementality run",
            },
        },
    }
    scopes["expansion"]["writes"] = {
        "solve": {
            "action": "solve",
            "body": {"reason": "Offline canonical NetPlan rebalance solve"},
        },
        "submit": {"action": "submit", "body": {}},
        "decide": {"action": "approved", "body": {
            "decision": "approved", "actor_id": account_id(ACTORS["expansion"]["approver"]),
            "reason": "Offline named approval",
        }},
    }
    scopes["expansion"]["approval_ref"] = "EXP-APPROVAL-2026-118"
    scopes["governance"]["writes"] = {
        "decision": {
            "action": "approve",
            "body": {"action": "approve", "reason": "Within approved band"},
        },
        "export_evidence_package": {
            "action": "export",
            "body": {
                "dateFrom": "2026-06-01T00:00:00+00:00",
                "dateTo": "2026-07-03T23:59:59+00:00",
                "modules": ["SiteScore"],
                "contents": ["Decision Log", "Audit Trail"],
                "format": "json",
                "decisionId": "sitescore-decision-7001",
                "expectedDecisionVersion": 3,
                "reason": "Offline canonical governance audit export",
            },
        },
    }
    scopes["governance"]["approval_ref"] = "GOV-CAB-2026-77"
    scopes["franchise"]["writes"] = {
        "report": {
            "action": "report",
            "body": {"category": "equipment", "message": "Freezer temperature alarm"},
        }
    }
    scopes["intake"]["writes"] = {
        "decide": {
            "action": "create",
            "body": {
                "action": "create",
                "reason": "Broker verified",
                "riskAcknowledged": True,
                "riskSummary": "Reviewed approved manual entry",
            },
        },
        "policy_probe": {
            "source_ref": "https://blocked-portal.example.invalid/listing-8812",
            "source_id": "blocked-portal",
            "body": {
                "intake_method": "URL", "original_url": "https://blocked-portal.example.invalid/listing-8812",
                "reason": "Offline authorized blocked-source policy probe",
                "scope": {"brand_id": None, "region_id": None, "assigned_area_id": None, "heat_zone_id": None},
            },
        },
    }
    return scopes


def scope_document(**journeys: Any) -> dict[str, Any]:
    scopes = journey_scopes()
    for journey_id, value in journeys.items():
        if value is None:
            scopes.pop(journey_id)
        else:
            scopes[journey_id] = value
    return {
        "kind": bj.SCOPE_KIND,
        "schema_version": bj.SCOPE_SCHEMA_VERSION,
        "release_sha": SHA,
        "manifest_digest": DIGEST,
        "authorized_by": "ops-director",
        "authorization_ref": "CAB-2026-10-08-01",
        "journeys": scopes,
    }


class OfflineUi:
    """OFFLINE ONLY; never a live browser receipt."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def available(self) -> tuple[bool, str]:
        return True, "offline double"

    def run(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return bj.UiOutcome(
            "PASSED",
            bj.LIVE_UI_COMMAND,
            0,
            "offline fixture",
        )


_DEFAULT = object()


def run(
    web: BusinessWeb | None = None,
    *,
    manifest_doc: Any = _DEFAULT,
    expected_digest: str = DIGEST,
    scope: Any = _DEFAULT,
    selection: list[str] | None = None,
    environ: dict[str, str] | None = None,
    caller_profile: str = "",
    evidence_class: str = bj.EVIDENCE_LIVE,
    command: list[str] | None = None,
    api: Any = _DEFAULT,
    ui: Any = _DEFAULT,
    identity_provenance: Any = None,
    foreign_identity_provenance: Any = None,
) -> tuple[dict[str, Any], BusinessWeb, Any]:
    web = web or BusinessWeb()
    # The runner takes no caller readback; the deployment serves these rows, each
    # tenant's only to its own administrator.
    for tenant, rows in ((TENANT, identity_provenance), (FOREIGN_TENANT, foreign_identity_provenance)):
        if rows is not None:
            web.identity_users[tenant] = deepcopy(list(rows.users))
            web.identity_events[tenant] = deepcopy(list(rows.audit_events))
    api = RuntimeApi() if api is _DEFAULT else api
    binding = bj.bind_release(
        FULL_MANIFEST if manifest_doc is _DEFAULT else manifest_doc,
        expected_sha=SHA,
        expected_digest=expected_digest,
        caller_profile=caller_profile,
    )
    clock = Clock()
    receipt = bj.run_journeys(
        binding=binding,
        scope_document=scope_document() if scope is _DEFAULT else scope,
        selection=selection,
        web=web,
        web_origin=WEB_ORIGIN,
        api=api,
        environ=credential_env() if environ is None else environ,
        command=command if command is not None else [
            bj.RUNNER_PATH, "--evidence-class", evidence_class,
            *(f"--journey={j}" for j in selection or []),
        ],
        now=NOW,
        evidence_class=evidence_class,
        run_id="journey-bbbbbbbbbbbb-1",
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        job_deadline_seconds=60.0,
        poll_interval_seconds=5.0,
        ui_driver=OfflineUi() if ui is _DEFAULT else ui,
    )
    return receipt, web, api


def blockers(receipt: dict[str, Any], journey_id: str) -> dict[str, str]:
    return {b["check"]: b["dependency"] for b in receipt["journeys"][journey_id]["blockers"]}


def reseal(receipt: dict[str, Any]) -> dict[str, Any]:
    receipt["receipt_digest"] = bj.receipt_digest(receipt)
    return receipt


def failing_checks(receipt: Any, **overrides: Any) -> set[str]:
    kwargs = {"expected_sha": SHA, "expected_digest": DIGEST, "release_profile": "full"}
    kwargs.update(overrides)
    return {c.name for c in bj.verify_receipt(receipt, **kwargs) if not c.ok}


# ---------------------------------------------------------------------------
# Happy path: six journeys, one sealed receipt
# ---------------------------------------------------------------------------


def test_all_six_journeys_pass_and_seal_a_verifiable_receipt() -> None:
    receipt, web, _ = run()

    statuses = receipt["summary"]["statuses"]
    assert statuses == {journey_id: "PASSED" for journey_id in bj.JOURNEY_IDS}, {
        j: receipt["journeys"][j]["blockers"] for j in bj.JOURNEY_IDS
    }
    assert receipt["summary"]["status"] == "PASSED"
    assert receipt["summary"]["full_acceptance_eligible"] is True
    assert receipt["command"]["exit_code"] == 0
    assert receipt["offline_fixture"] is False
    assert failing_checks(receipt) == set()
    # Real writes really happened, each with its own audit event.
    assert web.issue["status"] == "triaged"
    assert web.scenario["status"] == "approved"
    assert web.intake["stage"] == "READY"
    assert web.intake["version"] == 4
    assert web.intake["matchResult"]["targetListingId"] == "L-2030"
    assert len(web.store["reports"]) == 1


def test_receipt_binds_release_actor_selector_and_record_identity() -> None:
    receipt, web, _ = run()

    assert receipt["source_sha"] == SHA
    assert receipt["release"]["manifest_digest"] == DIGEST
    assert receipt["release"]["sealed_release_profile"] == "full"
    assert receipt["scope_authorization"]["authorization_ref"] == "CAB-2026-10-08-01"
    expansion = receipt["journeys"]["expansion"]
    assert expansion["selector"] == "/operator?ws=network"
    assert expansion["actor"]["tenant_id"] == TENANT
    assert expansion["actor"]["subjects"]["approver"] == "network.approver"
    assert expansion["actor"]["approval_ref"] == "EXP-APPROVAL-2026-118"
    assert expansion["before"]["record_id"] == expansion["after"]["record_id"] == "NP-SCN-31"
    assert {ref["write"] for ref in expansion["audit_refs"]} == {"solve", "submit", "decide"}
    growth = receipt["journeys"]["growth"]
    expected_report_sha = bj.outcome_content_digest(web.report)
    assert growth["job_refs"] == [
        {
            "job_id": "ALJ-77",
            "status": "succeeded",
            "readback": {"job_id": "ALJ-77"},
            "post_mode": "asynchronous",
            "post_status": "queued",
            "result_readback": {"report_id": "ALR-77", "campaign_id": "CMP-3001"},
            "job_report_count": 1,
            "job_report_campaign_ids": ["CMP-3001"],
            "result_id": "ALR-77",
            "previous_result_id": "ALR-76",
            "previous_report_version": 1,
            "report_version": 2,
            "report_sha256": expected_report_sha,
            "campaign_id": "CMP-3001",
            "model_version": "adlift-statsmodels-matched-did-v2",
            "feature_version": "matched-control-view-v1",
            "estimator_execution_mode": "production_oss",
            "estimator_library": "statsmodels",
            "estimator_library_version": "0.14.0",
            "estimator_model_version": "adlift-statsmodels-matched-did-v2",
            "source_snapshot_ids": ["snap-201"],
            "treatment_store_ids": ["ST-0412"],
            "control_store_ids": ["ST-0413"],
            "matched_controls": [
                {"treatment_store_id": "ST-0412", "control_store_id": "ST-0413"}
            ],
            "report_card_treatment_stores": ["ST-0412"],
            "report_card_control_stores": ["ST-0413"],
            "generated_at": NOW,
            "campaign_configuration_revision": 1,
            "declared_data_version": "data-2026-10-08",
            "job_report_provenance": {
                "report_id": "ALR-77",
                "report_version": 2,
                "report_sha256": expected_report_sha,
                "campaign_id": "CMP-3001",
                "model_version": "adlift-statsmodels-matched-did-v2",
                "feature_version": "matched-control-view-v1",
                "estimator_execution_mode": "production_oss",
                "estimator_library": "statsmodels",
                "estimator_library_version": "0.14.0",
                "estimator_model_version": "adlift-statsmodels-matched-did-v2",
                "source_snapshot_ids": ["snap-201"],
                "treatment_store_ids": ["ST-0412"],
                "control_store_ids": ["ST-0413"],
                "matched_controls": [
                    {"treatment_store_id": "ST-0412", "control_store_id": "ST-0413"}
                ],
                "report_card_treatment_stores": ["ST-0412"],
                "report_card_control_stores": ["ST-0413"],
                "generated_at": NOW,
            },
        }
    ]
    assert growth["requests"]["worker_or_provider_triggers"] == 1
    intake = receipt["journeys"]["intake"]
    assert intake["negative_probes"] == {
        "cross_tenant_denied": True,
        "wrong_role_denied": True,
        "policy_rejected": True,
    }
    assert intake["policy_outcome"]["mode"] == "quarantined"
    assert intake["policy_outcome"]["submission"]["processing_state"] == "SUBMITTED"
    assert intake["policy_outcome"]["processing_state"] == "QUARANTINED"
    assert not web.writes_to("/network-listings/intake/submit")
    assert len(web.writes_to("/canonical-intakes")) == 1
    assert intake["requests"]["worker_or_provider_triggers"] == 1


@pytest.mark.parametrize("evidence_class", bj.EVIDENCE_CLASSES)
def test_evidence_class_must_match_scope_before_any_request(evidence_class: str) -> None:
    scope = scope_document()
    scope["evidence_class"] = (
        bj.EVIDENCE_SIMULATED if evidence_class == bj.EVIDENCE_LIVE else bj.EVIDENCE_LIVE
    )
    receipt, web, api = run(scope=scope, evidence_class=evidence_class)
    assert receipt["evidence_class"] == evidence_class
    assert receipt["summary"]["status"] == "BLOCKED"
    assert web.calls == api.calls == []
    for entry in receipt["journeys"].values():
        assert entry["first_failure"]["check"] == "scope:authorization"
        assert "evidence_class" in entry["first_failure"]["detail"]
        assert entry["requests"]["business_writes"] == 0


def test_unknown_evidence_class_refuses_before_network() -> None:
    receipt, web, api = run(evidence_class="typo")
    assert receipt["summary"]["status"] == "BLOCKED"
    assert receipt["evidence_class"] is None
    assert web.calls == api.calls == []
    assert all(e["first_failure"]["check"] == "evidence:class"
               for e in receipt["journeys"].values())


def test_runner_digest_identifies_actual_bytes_and_is_checked_after_resealing() -> None:
    import hashlib

    receipt, _, _ = run()
    assert receipt["runner"] == {
        "path": bj.RUNNER_PATH,
        "source_digest": "sha256:" + hashlib.sha256(RUNNER.read_bytes()).hexdigest(),
    }
    receipt["runner"]["source_digest"] = "sha256:" + "0" * 64
    assert failing_checks(reseal(receipt)) == {"business_journeys:runner"}
    receipt.pop("runner")
    assert failing_checks(reseal(receipt)) == {"business_journeys:runner"}


def test_first_failure_preserves_order_and_redacts_secret() -> None:
    result = bj.JourneyResult("operations", "/operator?ws=store")
    assert result.as_dict(str)["first_failure"] is None
    result.check(False, "first", "missing private-value", "business-credential")
    result.check(False, "second", "also missing", "audit")
    row = result.as_dict(bj._redactor("private-value"))
    assert row["first_failure"] == {
        "check": "first", "dependency": "business-credential", "detail": "missing <redacted>"
    }
    assert row["first_failure"]["detail"] == row["blockers"][0]["detail"]
    assert [b["check"] for b in row["blockers"]] == ["first", "second"]


def test_receipt_carries_no_password_cookie_or_token() -> None:
    receipt, _, _ = run()
    text = json.dumps(receipt)

    for username in ACCOUNTS:
        assert password_for(username) not in text
        assert f"sess-{username}" not in text
    assert bj._forbidden_keys(receipt) == []


def test_every_mutation_carries_an_idempotency_key_and_unique_correlation() -> None:
    web = BusinessWeb()
    seen: list[str] = []
    original = web.request

    def spy(method: str, path: str, **kwargs: Any) -> Resp:
        headers = kwargs.get("headers") or {}
        if method in MUTATING and path not in AUTH_PATHS:
            assert headers.get("idempotency-key", "").startswith("idem-")
            seen.append(headers["x-correlation-id"])
        return original(method, path, **kwargs)

    web.request = spy  # type: ignore[method-assign]
    run(web)
    assert seen and len(seen) == len(set(seen))


# ---------------------------------------------------------------------------
# Release binding: the sealed manifest decides, never the caller
# ---------------------------------------------------------------------------


def test_dev_admin_manifest_is_not_admitted_even_when_caller_claims_full() -> None:
    dev_manifest = manifest("dev-admin")
    receipt, web, api = run(
        manifest_doc=dev_manifest,
        expected_digest=dev_manifest["manifest_digest"],
        caller_profile="full",
    )

    assert receipt["summary"]["statuses"] == {j: "NOT_ADMITTED" for j in bj.JOURNEY_IDS}
    assert receipt["summary"]["status"] == "NOT_ADMITTED"
    assert receipt["release"]["caller_profile_override_refused"] is True
    assert receipt["release"]["full_profile_admitted"] is False
    assert receipt["command"]["exit_code"] == 1
    assert web.calls == [] and api.calls == []
    assert "business_journeys:sealed_profile" in failing_checks(reseal(receipt))


def test_core_ops_manifest_binds_but_is_not_admitted_for_full_acceptance() -> None:
    """ODP-CORE-OPS-RELEASE-PROFILE-001: known (never "unknown"), never upgraded."""

    core_manifest = manifest("core-ops")
    assert core_manifest["release_profile"]["model_readiness"] == "not_claimed"
    binding = bj.bind_release(
        core_manifest,
        expected_sha=SHA,
        expected_digest=core_manifest["manifest_digest"],
        caller_profile="full",
    )
    assert binding.valid and binding.profile == "core-ops"
    assert binding.full_admitted is False

    receipt, web, api = run(
        manifest_doc=core_manifest,
        expected_digest=core_manifest["manifest_digest"],
        caller_profile="full",
    )

    assert receipt["summary"]["statuses"] == {j: "NOT_ADMITTED" for j in bj.JOURNEY_IDS}
    assert receipt["summary"]["status"] == "NOT_ADMITTED"
    assert receipt["release"]["sealed_release_profile"] == "core-ops"
    assert receipt["release"]["full_profile_admitted"] is False
    assert receipt["command"]["exit_code"] == 1
    assert web.calls == [] and api.calls == []


def test_dev_admin_release_reports_no_full_admission_in_the_verifier() -> None:
    receipt, _, _ = run()

    checks = bj.verify_receipt(
        receipt, expected_sha=SHA, expected_digest=DIGEST, release_profile="dev-admin"
    )
    assert [(c.name, c.ok, c.dependency) for c in checks] == [
        ("business_journeys:admission", False, "release-profile")
    ]


@pytest.mark.parametrize(
    ("manifest_doc", "expected_digest"),
    [
        (None, DIGEST),
        (manifest(candidate_sha="c" * 40), DIGEST),
        (FULL_MANIFEST, "sha256:" + "0" * 64),
        ({**FULL_MANIFEST, "images": {}}, DIGEST),
    ],
    ids=["no-manifest", "other-candidate", "other-digest", "tampered-manifest"],
)
def test_unbound_release_blocks_before_any_request(manifest_doc: Any, expected_digest: str) -> None:
    receipt, web, api = run(manifest_doc=manifest_doc, expected_digest=expected_digest)

    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert all("release:manifest_binding" in blockers(receipt, j) for j in bj.JOURNEY_IDS)
    assert web.calls == [] and api.calls == []


@pytest.mark.parametrize(
    "api",
    [RuntimeApi(sha="c" * 40), RuntimeApi(profile="dev-admin"), RuntimeApi(valid=False), None],
    ids=["served-sha-drift", "served-profile-drift", "served-profile-invalid", "no-api"],
)
def test_runtime_preflight_refusal_proves_zero_writes(api: Any) -> None:
    receipt, web, _ = run(api=api)

    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert web.calls == []
    for journey_id in bj.JOURNEY_IDS:
        requests = receipt["journeys"][journey_id]["requests"]
        assert requests["business_writes"] == 0
        assert requests["worker_or_provider_triggers"] == 0


def test_preflight_guard_refuses_a_mutation_before_writes_are_armed() -> None:
    ledger = bj.RequestLedger()
    guarded = bj.LedgerHttp(BusinessWeb(), ledger)

    with pytest.raises(bj.PreflightViolation):
        guarded.request("POST", "/api/v1/netplan/scenarios/NP-SCN-31/solve", body={})
    assert ledger.business_writes == 0


# ---------------------------------------------------------------------------
# Missing admission -> BLOCKED with the named dependency, zero writes
# ---------------------------------------------------------------------------


def _zero_writes(receipt: dict[str, Any], web: BusinessWeb, journey_id: str) -> None:
    requests = receipt["journeys"][journey_id]["requests"]
    assert requests["business_writes"] == 0
    assert requests["worker_or_provider_triggers"] == 0
    assert web.business_writes == []


def test_missing_scope_authorization_blocks_every_journey() -> None:
    receipt, web, _ = run(scope=None)

    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert all("scope:authorization" in blockers(receipt, j) for j in bj.JOURNEY_IDS)
    assert web.calls == []


def test_scope_bound_to_another_release_blocks() -> None:
    scope = scope_document()
    scope["release_sha"] = "c" * 40

    receipt, web, _ = run(scope=scope)
    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert web.calls == []


def test_missing_business_credential_blocks_with_its_env_name() -> None:
    env = credential_env()
    env.pop("ODP_LIVE_JOURNEY_GROWTH_MARKETER_PASSWORD")

    receipt, web, _ = run(selection=["growth"], environ=env)
    entry = receipt["journeys"]["growth"]
    assert entry["status"] == "BLOCKED"
    assert entry["blockers"][0]["dependency"] == "business-credential"
    assert "ODP_LIVE_JOURNEY_GROWTH_MARKETER_USERNAME" in entry["blockers"][0]["detail"]
    assert web.calls == []
    _zero_writes(receipt, web, "growth")


def test_missing_approver_credential_blocks_on_named_approval() -> None:
    env = credential_env()
    env.pop("ODP_LIVE_JOURNEY_EXPANSION_APPROVER_USERNAME")

    receipt, web, _ = run(selection=["expansion"], environ=env)
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    assert set(blockers(receipt, "expansion").values()) == {"named-approval"}
    _zero_writes(receipt, web, "expansion")


def test_missing_named_approval_reference_blocks() -> None:
    scopes = journey_scopes()
    scopes["governance"].pop("approval_ref")

    receipt, web, _ = run(
        selection=["governance"], scope=scope_document(governance=scopes["governance"])
    )
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    assert "named-approval" in blockers(receipt, "governance").values()
    _zero_writes(receipt, web, "governance")


def test_missing_policy_probe_blocks_intake_on_source() -> None:
    scopes = journey_scopes()
    scopes["intake"]["writes"].pop("policy_probe")

    receipt, web, _ = run(selection=["intake"], scope=scope_document(intake=scopes["intake"]))
    assert receipt["journeys"]["intake"]["status"] == "BLOCKED"
    assert "source" in blockers(receipt, "intake").values()
    _zero_writes(receipt, web, "intake")


def test_scope_action_outside_the_journey_vocabulary_blocks() -> None:
    scopes = journey_scopes()
    scopes["operations"]["writes"]["transition"]["action"] = "delete"

    receipt, web, _ = run(
        selection=["operations"], scope=scope_document(operations=scopes["operations"])
    )
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    assert "scope-authorization" in blockers(receipt, "operations").values()
    _zero_writes(receipt, web, "operations")


def test_foreign_tenant_must_differ_from_the_authorized_tenant() -> None:
    scopes = journey_scopes()
    scopes["franchise"]["foreign_tenant_id"] = TENANT

    receipt, web, _ = run(
        selection=["franchise"], scope=scope_document(franchise=scopes["franchise"])
    )
    assert receipt["journeys"]["franchise"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "franchise")


def test_credential_for_an_unauthorized_account_blocks() -> None:
    env = credential_env()
    env["ODP_LIVE_JOURNEY_OPERATIONS_USERNAME"] = "ops.analyst"
    env["ODP_LIVE_JOURNEY_OPERATIONS_PASSWORD"] = password_for("ops.analyst")

    receipt, web, _ = run(selection=["operations"], environ=env)
    assert blockers(receipt, "operations") == {
        "preflight:primary_credential": "scope-authorization"
    }
    assert web.calls == []


def test_platform_admin_is_never_promoted_into_a_business_role() -> None:
    web = BusinessWeb()
    web.admins.add("governance.lead")

    receipt, web, _ = run(web, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    assert blockers(receipt, "governance") == {"actor:primary_authoritative_roles": "business-role"}
    _zero_writes(receipt, web, "governance")


@pytest.mark.parametrize("wrong_subject", ["franchisee.owner", "22222222-2222-4222-8222-222222222222", None])
def test_business_session_requires_the_scope_authorized_account_id(wrong_subject: Any) -> None:
    class WrongSessionWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if path == "/auth/session" and response.status == 200:
                response.payload["subject"] = wrong_subject
            return response

    receipt, web, _ = run(WrongSessionWeb(), selection=["franchise"])

    assert blockers(receipt, "franchise") == {
        "session:primary_resolves_account": "business-credential",
    }
    _zero_writes(receipt, web, "franchise")


def test_wrong_password_blocks_on_business_credential() -> None:
    env = credential_env()
    env["ODP_LIVE_JOURNEY_FRANCHISE_PASSWORD"] = "wrong-password-value"

    receipt, web, _ = run(selection=["franchise"], environ=env)
    assert blockers(receipt, "franchise") == {
        "session:primary_password_login": "business-credential"
    }
    assert "wrong-password-value" not in json.dumps(receipt)
    _zero_writes(receipt, web, "franchise")


@pytest.mark.parametrize(
    "subject",
    [
        pytest.param(ACTORS["operations"]["primary"], id="username"),
        pytest.param(account_id("ops.analyst"), id="other-account-uuid"),
        pytest.param("", id="empty"),
    ],
)
def test_session_that_does_not_name_the_actor_account_uuid_blocks(subject: str) -> None:
    web = BusinessWeb()
    request = web.request

    def served(method: str, path: str, **kwargs: Any) -> Resp:
        response = request(method, path, **kwargs)
        return Resp(200, {"subject": subject}) if path == "/auth/session" else response

    web.request = served  # type: ignore[method-assign]
    receipt, web, _ = run(web, selection=["operations"])
    assert blockers(receipt, "operations") == {
        "session:primary_resolves_account": "business-credential"
    }
    _zero_writes(receipt, web, "operations")


def test_missing_model_provenance_blocks_expansion_on_model() -> None:
    web = BusinessWeb()
    del web.scenario["solver_version"]

    receipt, web, _ = run(web, selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    assert blockers(receipt, "expansion") == {"read:read_scenario:model_provenance": "model"}
    _zero_writes(receipt, web, "expansion")


def test_unapproved_listing_source_blocks_intake_on_source() -> None:
    web = BusinessWeb()
    web.intake["policy"] = "SOURCE_BLOCKED"

    receipt, web, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "BLOCKED"
    assert set(blockers(receipt, "intake").values()) == {"source"}
    _zero_writes(receipt, web, "intake")


def test_governance_record_already_decided_blocks_on_business_data() -> None:
    web = BusinessWeb()
    web.governance["approvals"][0]["status"] = "approved"

    receipt, web, _ = run(web, selection=["governance"])
    assert set(blockers(receipt, "governance").values()) == {"business-data"}
    _zero_writes(receipt, web, "governance")


def test_surrogate_record_fails_as_data_binding_before_any_write() -> None:
    web = BusinessWeb()
    web.issue["storeId"] = "seed-store-01"

    receipt, web, _ = run(web, selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "FAILED"
    assert blockers(receipt, "operations") == {"read:read_issue:live": "data-binding"}
    _zero_writes(receipt, web, "operations")


# ---------------------------------------------------------------------------
# Live system misbehaves -> FAILED with the named dependency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_served_foreign_tenant_record_fails_tenant_isolation(journey_id: str) -> None:
    web = BusinessWeb()
    web.cross_tenant_leak.add(journey_id)

    receipt, web, _ = run(web, selection=[journey_id])
    assert receipt["journeys"][journey_id]["status"] == "FAILED"
    assert blockers(receipt, journey_id) == {"negative:cross_tenant_denied": "tenant-isolation"}
    assert receipt["journeys"][journey_id]["negative_probes"]["cross_tenant_denied"] is False


# -- operations: the refused foreign issue must exist in its own tenant -------
# Every tenant, account and issue below is isolated fictional data served by the
# offline double; none of it is remote business acceptance.

FOREIGN_ISSUE_PATH = "/api/v1/operator/store-ops/issues/SO-ISS-9901"


class ForeignIssueWeb(BusinessWeb):
    """Alter what ``actor`` is served for the foreign issue from its ``nth`` read on."""

    def __init__(self, actor: str, reply: Callable[[Resp], Resp], *, nth: int = 1) -> None:
        super().__init__()
        self.target, self.reply, self.nth, self.reads = actor, reply, nth, 0

    def request(self, method: str, path: str, **kwargs: Any) -> Resp:
        response = super().request(method, path, **kwargs)
        if self.calls[-1] == ("GET", FOREIGN_ISSUE_PATH, self.target):
            self.reads += 1
            if self.reads >= self.nth:
                return self.reply(response)
        return response


def _issue_reply(**values: Any) -> Callable[[Resp], Resp]:
    return lambda resp: Resp(200, {"issue": {**resp.payload["issue"], **values}})


def test_foreign_issue_that_does_not_exist_is_refused_but_proves_no_isolation() -> None:
    web = BusinessWeb()
    web.foreign_issue = None
    # The home tenant is refused exactly as for a real foreign issue: this status is all
    # the probe used to look at, so this run used to pass.
    home = web.request(
        "GET", FOREIGN_ISSUE_PATH, authenticated=False, follow_redirects=False,
        headers={"cookie": "odp_session=sess-ops.manager"},
    )
    assert home.status == 404 and home.status in bj.CROSS_TENANT_REFUSALS

    receipt, web, _ = run(web, selection=["operations"])
    entry = receipt["journeys"]["operations"]
    assert entry["status"] == "BLOCKED"
    assert blockers(receipt, "operations") == {"read:read_foreign_issue": "business-data"}
    assert entry["negative_probes"] == {} and "cross_tenant_issue" not in entry["captured"]
    _zero_writes(receipt, web, "operations")


def test_foreign_issue_is_read_by_its_owner_around_the_refusal() -> None:
    receipt, web, _ = run(selection=["operations"])
    entry = receipt["journeys"]["operations"]
    assert entry["status"] == "PASSED", entry["blockers"]
    assert [who for _, path, who in web.calls if path == FOREIGN_ISSUE_PATH] == [
        "foreign.ops", "ops.manager", "foreign.ops",
    ]
    proof = entry["captured"]["cross_tenant_issue"]
    for name in ("owner_read", "owner_reread"):
        assert {k: v for k, v in proof[name].items() if k != "correlation_id"} == {
            "status": 200, "record_id": "SO-ISS-9901", "tenant_id": FOREIGN_TENANT,
            "store_id": "ST-0990",
        }
    refusal = proof["refusal"]
    assert (refusal["status"], refusal["body_read"], refusal["content_paths"]) == (404, True, [])
    assert len({view["correlation_id"] for view in proof.values()}) == 3
    grant = entry["actor"]["verified_grants"]["foreign_reader"]
    assert grant["correlation_id"] == proof["owner_read"]["correlation_id"]
    assert (grant["tenant_id"], grant["account_ref"]) == (FOREIGN_TENANT, account_id("foreign.ops"))
    # The owner only reads; it never writes in either tenant.
    assert not [call for call in web.business_writes if call[2] == "foreign.ops"]


@pytest.mark.parametrize("reply,check", [
    pytest.param(lambda r: Resp(404, {"detail": "issue not found"}), "read:read_foreign_issue",
                 id="absent"),
    pytest.param(lambda r: Resp(403, {"detail": "forbidden"}), "read:read_foreign_issue",
                 id="owner-unauthorized"),
    pytest.param(lambda r: Resp(200, {}), "read:read_foreign_issue", id="empty"),
    pytest.param(_issue_reply(tenantId=None), "read:read_foreign_issue", id="no-tenant"),
    pytest.param(_issue_reply(storeId=""), "read:read_foreign_issue", id="no-store"),
    pytest.param(_issue_reply(title="seed-issue"), "read:read_foreign_issue", id="not-live"),
    pytest.param(_issue_reply(id="SO-ISS-9902"), "read:foreign_issue_binding", id="other-issue"),
    pytest.param(_issue_reply(tenantId=TENANT), "read:foreign_issue_binding", id="home-tenant"),
    pytest.param(_issue_reply(tenantId=str(uuid4())), "read:foreign_issue_binding",
                 id="third-tenant"),
    pytest.param(_issue_reply(storeId=["ST-0990"]), "read:foreign_issue_binding",
                 id="malformed-store"),
])
def test_foreign_issue_its_owner_cannot_confirm_blocks_before_any_write(
    reply: Callable[[Resp], Resp], check: str
) -> None:
    receipt, web, _ = run(ForeignIssueWeb("foreign.ops", reply), selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] != "PASSED"
    assert set(blockers(receipt, "operations")) == {check}
    _zero_writes(receipt, web, "operations")
    assert ("GET", FOREIGN_ISSUE_PATH, "ops.manager") not in web.calls


@pytest.mark.parametrize("store_id,passed", [("ST-0990", True), ("ST-0991", False)])
def test_foreign_issue_must_belong_to_the_scoped_foreign_store(store_id: str, passed: bool) -> None:
    scopes = journey_scopes()
    scopes["operations"]["foreign_records"]["store_id"] = store_id
    receipt, web, _ = run(
        selection=["operations"], scope=scope_document(operations=scopes["operations"])
    )
    assert (receipt["journeys"]["operations"]["status"] == "PASSED") is passed
    if not passed:
        assert blockers(receipt, "operations") == {"read:foreign_issue_binding": "business-data"}
        _zero_writes(receipt, web, "operations")


@pytest.mark.parametrize("reply", [
    pytest.param(lambda r: Resp(404, {"detail": "issue not found"}), id="vanished"),
    pytest.param(_issue_reply(id="SO-ISS-9902"), id="other-issue"),
    pytest.param(_issue_reply(tenantId=TENANT), id="moved-tenant"),
    pytest.param(_issue_reply(storeId="ST-0991"), id="moved-store"),
])
def test_foreign_issue_that_changes_identity_around_the_refusal_proves_nothing(
    reply: Callable[[Resp], Resp]
) -> None:
    receipt, web, _ = run(ForeignIssueWeb("foreign.ops", reply, nth=2), selection=["operations"])
    entry = receipt["journeys"]["operations"]
    assert entry["status"] == "BLOCKED"
    assert blockers(receipt, "operations") == {"negative:cross_tenant_denied": "business-data"}
    assert entry["negative_probes"] == {"cross_tenant_denied": False}
    _zero_writes(receipt, web, "operations")


@pytest.mark.parametrize("reply", [
    pytest.param(lambda r: Resp(404, {"detail": "no", "issue": {"id": "SO-ISS-9901"}}),
                 id="issue-in-404"),
    pytest.param(lambda r: Resp(403, {"error": {"context": [{"ownerName": "Someone"}]}}),
                 id="nested-field"),
    pytest.param(lambda r: Resp(404, {"detail": "SO-ISS-9901 belongs to ST-0990"}),
                 id="store-in-text"),
    pytest.param(lambda r: Resp(403, {"detail": f"owned by {FOREIGN_TENANT}"}),
                 id="tenant-in-text"),
    pytest.param(lambda r: Resp(404, {"detail": "Offline other-tenant issue"}),
                 id="title-in-text"),
    pytest.param(lambda r: Resp(404, {}), id="unreadable-body"),
    pytest.param(lambda r: Resp(401, {"detail": "unauthenticated"}), id="signed-out"),
    pytest.param(lambda r: Resp(422, {"detail": "invalid"}), id="not-a-refusal"),
    pytest.param(lambda r: Resp(503, {"detail": "unavailable"}), id="unavailable"),
    pytest.param(lambda r: Resp(0, {}, error="connection reset"), id="transport-error"),
])
def test_foreign_issue_refusal_must_be_explicit_and_without_content(
    reply: Callable[[Resp], Resp]
) -> None:
    receipt, web, _ = run(ForeignIssueWeb("ops.manager", reply), selection=["operations"])
    entry = receipt["journeys"]["operations"]
    assert entry["status"] == "FAILED"
    assert blockers(receipt, "operations") == {"negative:cross_tenant_denied": "tenant-isolation"}
    assert entry["negative_probes"] == {"cross_tenant_denied": False}
    _zero_writes(receipt, web, "operations")


def test_real_api_refusal_of_an_issue_is_readable_and_carries_no_content() -> None:
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app

    refused = TestClient(create_app(), raise_server_exceptions=False).get(
        FOREIGN_ISSUE_PATH,
        headers={"x-subject-id": account_id("ops.manager"), "x-roles": "operations_manager",
                 "x-tenant-id": "tenant-a", "x-operator-role": "ops-lead"},
    )
    issue = BusinessWeb().foreign_issue
    assert bj.cross_tenant_issue_refusal_problems({
        "correlation_id": "corr", "status": refused.status_code,
        "body_read": bool(refused.json()),
        "content_paths": bj.store_ops_issue_content_paths(refused.json(), issue),
    }) == []
    assert "SO-ISS-9901" in refused.text


@pytest.mark.parametrize("fault,dependency", [
    ("no-actor", "scope-authorization"), ("no-account", "scope-authorization"),
    ("no-credential", "business-credential"), ("home-account", "scope-authorization"),
])
def test_foreign_reader_missing_from_the_admission_blocks_before_any_request(
    fault: str, dependency: str
) -> None:
    entry, env = journey_scopes()["operations"], credential_env()
    prefix = bj.JOURNEYS_BY_ID["operations"].env_prefix("foreign_reader")
    assert prefix == "ODP_LIVE_JOURNEY_OPERATIONS_FOREIGN_READER"
    if fault == "no-actor":
        entry["actors"].pop("foreign_reader")
    elif fault == "no-account":
        entry["account_ids"].pop("foreign_reader")
    elif fault == "no-credential":
        env.pop(f"{prefix}_PASSWORD")
    else:
        # The primary cannot vouch for the other tenant's record itself.
        entry["actors"]["foreign_reader"] = "ops.manager"
        entry["account_ids"]["foreign_reader"] = account_id("ops.manager")
        env[f"{prefix}_USERNAME"] = "ops.manager"
        env[f"{prefix}_PASSWORD"] = password_for("ops.manager")
    receipt, web, _ = run(
        selection=["operations"], scope=scope_document(operations=entry), environ=env
    )
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    assert set(blockers(receipt, "operations").values()) == {dependency}
    assert web.calls == []


@pytest.mark.parametrize("fault", ["home-tenant", "platform-admin", "other-role"])
def test_foreign_reader_must_be_an_operations_manager_of_the_foreign_tenant(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = BusinessWeb()
    if fault == "home-tenant":
        monkeypatch.setitem(ACCOUNT_TENANTS, "foreign.ops", TENANT)
    elif fault == "platform-admin":
        web.admins.add("foreign.ops")
    else:
        web.account_roles["foreign.ops"] = frozenset({"marketing_manager"})
    receipt, web, _ = run(web, selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    assert blockers(receipt, "operations") == {
        "actor:foreign_reader_authoritative_roles": "business-role"
    }
    _zero_writes(receipt, web, "operations")
    assert not [call for call in web.calls if call[1] == FOREIGN_ISSUE_PATH]


@pytest.mark.parametrize("fault,check", [
    ("no-decision", "grant:foreign_reader_served_decision"),
    ("denied-decision", "grant:foreign_reader_served_decision"),
    ("other-account", "grant:foreign_reader_tenant_binding"),
])
def test_foreign_reader_permission_must_be_a_served_decision(fault: str, check: str) -> None:
    class DecisionWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            start = len(self.audit)
            response = super().request(method, path, **kwargs)
            if self.calls[-1] == ("GET", FOREIGN_ISSUE_PATH, "foreign.ops"):
                if fault == "no-decision":
                    del self.audit[start:]
                for row in self.audit[start:]:
                    row.update({"outcome": "deny"} if fault == "denied-decision"
                               else {"actor": account_id("foreign.auditor")})
            return response

    receipt, web, _ = run(DecisionWeb(), selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    assert set(blockers(receipt, "operations")) == {check}
    _zero_writes(receipt, web, "operations")


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_unauthorized_role_allowed_to_write_fails_authorization(journey_id: str) -> None:
    web = BusinessWeb()
    web.open_rbac.add(journey_id)

    receipt, web, _ = run(web, selection=[journey_id])
    assert receipt["journeys"][journey_id]["status"] == "FAILED"
    assert blockers(receipt, journey_id) == {"negative:wrong_role_denied": "authorization"}


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_write_that_does_not_survive_readback_fails(journey_id: str) -> None:
    web = BusinessWeb()
    web.non_durable.add(journey_id)

    receipt, _, _ = run(web, selection=[journey_id])
    assert receipt["journeys"][journey_id]["status"] == "FAILED"
    expected = {
        "expansion": "write:solve", "intake": "readback:intake_decision_outcome",
        "operations": "readback:transition_outcome", "franchise": "readback:written_record_identity",
        "governance": "readback:governance_written_decision", "growth": "readback:price_action_outcome",
    }[journey_id]
    assert expected in blockers(receipt, journey_id)


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_write_without_durable_audit_event_fails(journey_id: str) -> None:
    web = BusinessWeb()
    web.drop_audit.add(journey_id)

    receipt, _, _ = run(web, selection=[journey_id])
    assert receipt["journeys"][journey_id]["status"] == "FAILED"
    assert set(blockers(receipt, journey_id).values()) == {"audit"}


@pytest.mark.parametrize("status", ["failed", "queued"])
def test_job_that_never_succeeds_fails_on_worker(status: str) -> None:
    web = BusinessWeb()
    web.job_status = status

    receipt, _, _ = run(web, selection=["growth"])
    assert receipt["journeys"]["growth"]["status"] == "FAILED"
    assert blockers(receipt, "growth") == {"job:terminal_succeeded": "worker"}


def test_missing_disclosure_fails_expansion() -> None:
    web = BusinessWeb()
    original = web.handlers

    def strip_disclosure(ctx: Ctx) -> Resp:
        if ctx.match.group(1) != web.scenario["scenario_id"]:
            return Resp(404, {})
        payload = deepcopy(web.scenario)
        for approval in payload.get("approvals", []):
            approval.pop("unmodelled_constraint_classes", None)
        return Resp(200, payload)

    web.handlers = [
        (m, p, strip_disclosure if m == "GET" and "netplan" in p.pattern else h)
        for m, p, h in original
    ]
    receipt, _, _ = run(web, selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "FAILED"
    # The decide reply disclosed both classes, so this GET is another record.
    assert blockers(receipt, "expansion") == {
        "readback:written_record_identity": "durable-readback"
    }


def test_policy_blocked_source_accepted_with_retrieval_fails_intake() -> None:
    web = BusinessWeb()
    web.policy_open = True

    receipt, _, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "FAILED"
    assert blockers(receipt, "intake") == {"policy:blocked_source_rejected": "policy"}


@pytest.mark.parametrize("policy", ["SOURCE_BLOCKED", "POLICY_UNKNOWN"])
def test_durable_quarantine_without_retrieval_satisfies_the_policy_probe(policy: str) -> None:
    from apps.api.app.routes.canonical_intakes import CanonicalIntakeDetail, CanonicalIntakeReceipt

    web = BusinessWeb()
    web.policy_intake["source_info"]["recorded_policy_state"] = policy
    if policy == "POLICY_UNKNOWN":
        web.policy_intake["processing_history"]["items"][-1]["reason_code"] = (
            "SOURCE_POLICY_UNKNOWN"
        )
    web.policy_pending_reads = 2
    scope = scope_document()
    authored = scope["journeys"]["intake"]["writes"]["policy_probe"]["body"]
    authored["scope"]["brand_id"] = "00000000-0000-0000-0000-000000000099"
    authored["reason"] = "Explicit offline author reason, not a principal default"
    web.policy_intake["scope"] = deepcopy(authored["scope"])
    receipt, _, _ = run(web, selection=["intake"], scope=scope)
    entry = receipt["journeys"]["intake"]
    assert entry["status"] == "PASSED", blockers(receipt, "intake")
    assert entry["policy_outcome"]["mode"] == "quarantined"
    assert entry["policy_outcome"]["policy"] == policy
    assert web.policy_bodies == [authored]
    assert len([call for call in web.calls if call[0] == "GET" and "/canonical-intakes/" in call[1]]) == 3
    assert not web.writes_to("/network-listings/intake/submit")
    # Reuse the real DTOs; the offline double cannot invent legacy READY or
    # omit required native metadata while claiming to exercise this caller.
    CanonicalIntakeReceipt.model_validate(web.policy_submission)
    CanonicalIntakeDetail.model_validate(web.policy_intake)
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["intake"], entry) == []
    assert authored["reason"] not in json.dumps(entry)
    assert authored["original_url"] not in json.dumps(entry)


@pytest.mark.parametrize("fault", ["legacy_body", "reason", "scope", "axis", "scope_uuid", "source", "source_ref"])
def test_policy_probe_requires_explicit_native_authorization_before_any_write(fault: str) -> None:
    scope = scope_document()
    probe = scope["journeys"]["intake"]["writes"]["policy_probe"]
    if fault == "legacy_body":
        probe["body"] = {"url": probe["source_ref"]}
    elif fault in {"reason", "scope"}:
        probe["body"].pop(fault)
    elif fault == "axis":
        probe["body"]["scope"].pop("brand_id")
    elif fault == "scope_uuid":
        probe["body"]["scope"]["heat_zone_id"] = "HZ-01"
    elif fault == "source":
        probe.pop("source_id")
    else:
        probe["source_ref"] = "https://another.example.invalid/not-authorized"
    receipt, web, _ = run(scope=scope, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "intake")


@pytest.mark.parametrize("status", [200, 400, 401, 403, 409, 422])
def test_generic_or_legacy_fresh_refusal_is_not_source_policy_proof(status: int) -> None:
    web = BusinessWeb()
    web.handlers = [(method, pattern,
        (lambda ctx: Resp(status, {"error": {"code": "SOURCE_BLOCKED"}}))
        if method == "POST" and pattern.pattern.endswith("/canonical-intakes") else handler)
        for method, pattern, handler in web.handlers]
    receipt, _, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "FAILED"
    assert blockers(receipt, "intake") == {"policy:blocked_source_rejected": "policy"}
    assert not any(call[0] == "GET" and "/canonical-intakes/" in call[1] for call in web.calls)


@pytest.mark.parametrize("path,value", [
    ("processing_state", "READY"), ("processing_state", "AWAITING_ASSISTED_ENTRY"),
    ("tenant_id", FOREIGN_TENANT), ("submitter_subject_id", account_id("pricing.analyst")),
    ("scope.brand_id", "00000000-0000-0000-0000-000000000099"),
    ("source_info.recorded_policy_state", "APPROVED_RETRIEVAL"),
    ("source_info.source_id", "unscoped-source"), ("resolution", {"listing_id": "unexpected"}),
    ("processing_evidence", None), ("processing_evidence.intake_version", 3),
    ("processing_evidence.next_cursor", "more"), ("processing_history.previous_cursor", "earlier"),
    ("processing_history.items.2.to_state", "RETRIEVING"),
    ("processing_history.items.0.sequence_no", True),
    ("processing_history.items.3.source_policy_version", None),
    ("processing_history.items.3.source_snapshot_id", "00000000-0000-0000-0000-000000000099"),
    ("source_info.url_fields", None), ("source_info.url_fields.0.masked", True),
    ("source_info.url_fields.0.effective", "https://another.example.invalid/not-submitted"),
])
def test_native_policy_readback_requires_current_bound_no_retrieval_proof(path: str, value: Any) -> None:
    web = BusinessWeb()
    target = web.policy_intake
    parts = path.split(".")
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    target[int(parts[-1]) if isinstance(target, list) else parts[-1]] = value
    receipt, _, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "FAILED"
    assert blockers(receipt, "intake") == {"policy:blocked_source_rejected": "policy"}


@pytest.mark.parametrize("key,value", [
    ("processing_state", "READY"), ("processing_state", "QUEUED"), ("processing_state", "APPROVED"),
    ("intake_method", "MANUAL"), ("version", True), ("version", 2),
    ("audit_event_id", None), ("outbox_event_id", "legacy-event"), ("transition_id", None),
])
def test_policy_probe_requires_real_submitted_receipt_before_polling(key: str, value: Any) -> None:
    web = BusinessWeb()
    web.policy_submission[key] = value
    receipt, _, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "FAILED"
    assert blockers(receipt, "intake") == {"policy:blocked_source_rejected": "policy"}
    assert len(web.policy_bodies) == 1
    assert not any(call[0] == "GET" and "/canonical-intakes/" in call[1] for call in web.calls)


def test_native_policy_worker_wait_is_bounded_without_resubmitting() -> None:
    web = BusinessWeb()
    web.policy_pending_reads = 1000
    receipt, _, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "FAILED"
    assert len(web.policy_bodies) == 1
    assert len([call for call in web.calls if call[0] == "GET" and "/canonical-intakes/" in call[1]]) == 13


@pytest.mark.parametrize("path,value", [
    ("status", 200), ("durable", False), ("submission.processing_state", "READY"),
    ("submission.audit_event_id", None), ("record_id", "old-legacy-id"), ("tenant_id", FOREIGN_TENANT),
    ("source_id", "different-source"), ("scope", {}), ("original_url_digest", "sha256:" + "0" * 64),
    ("policy", "APPROVED_RETRIEVAL"), ("evidence_count", 1), ("evidence", {}),
    ("history.previous_cursor", "earlier"), ("transitions.2.to_state", "RETRIEVING"),
    ("transitions.0.sequence_no", True), ("transitions.3.source_policy_version", None),
])
def test_resealed_receipt_cannot_replace_native_policy_proof_with_boolean(path: str, value: Any) -> None:
    receipt, _, _ = run()
    target = receipt["journeys"]["intake"]["policy_outcome"]
    parts = path.split(".")
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    target[int(parts[-1]) if isinstance(target, list) else parts[-1]] = value
    assert "business_journey:intake" in failing_checks(reseal(receipt))


# ---------------------------------------------------------------------------
# Receipt verification (what the gate trusts)
# ---------------------------------------------------------------------------


def test_receipt_altered_after_sealing_is_rejected() -> None:
    receipt, _, _ = run(selection=["operations"])
    full, _, _ = run()
    full["journeys"]["operations"]["status"] = "PASSED"
    full["summary"]["statuses"]["growth"] = "PASSED"
    full["journeys"]["growth"]["negative_probes"]["cross_tenant_denied"] = False

    assert "business_journeys:receipt_digest" in failing_checks(full)
    assert "business_journeys:complete_selection" in failing_checks(receipt)


def test_receipt_missing_one_journey_never_claims_full_acceptance() -> None:
    receipt, _, _ = run()
    receipt["journeys"].pop("franchise")
    reseal(receipt)

    assert failing_checks(receipt) == {"business_journey:franchise"}


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_receipt_with_one_non_passing_journey_fails(journey_id: str) -> None:
    web = BusinessWeb()
    web.drop_audit.add(journey_id)
    receipt, _, _ = run(web)

    failing = failing_checks(receipt)
    assert f"business_journey:{journey_id}" in failing
    assert "business_journeys:command_exit" in failing
    assert receipt["command"]["exit_code"] == 1


def test_offline_or_secret_bearing_receipt_is_rejected() -> None:
    receipt, _, _ = run()
    offline = reseal({**deepcopy(receipt), "offline_fixture": True})
    leaky = deepcopy(receipt)
    leaky["journeys"]["operations"]["actor"]["password"] = "<redacted>"
    reseal(leaky)

    assert failing_checks(offline) == {"business_journeys:live_receipt"}
    assert failing_checks(leaky) == {"business_journeys:no_secret_fields"}


def test_receipt_for_another_release_or_manifest_is_rejected() -> None:
    receipt, _, _ = run()

    assert failing_checks(receipt, expected_sha="c" * 40) == {"business_journeys:release_sha"}
    assert failing_checks(receipt, expected_digest="sha256:" + "0" * 64) == {
        "business_journeys:manifest_digest"
    }
    assert "business_journeys:manifest_digest" in failing_checks(receipt, expected_digest="")


def test_hand_written_receipt_claims_are_cross_checked_per_journey() -> None:
    receipt, _, _ = run()
    entry = receipt["journeys"]["operations"]
    entry["audit_refs"] = []
    entry["after"] = deepcopy(entry["before"])
    reseal(receipt)

    problems = bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["operations"], entry)
    assert "record state unchanged" in problems
    assert "audit refs missing for ['transition']" in problems


def test_no_receipt_blocks_all_six_journeys() -> None:
    checks = bj.verify_receipt(
        None, expected_sha=SHA, expected_digest=DIGEST, release_profile="full"
    )

    assert not any(check.ok for check in checks)
    assert {c.name for c in checks} >= {f"business_journey:{j}" for j in bj.JOURNEY_IDS}


# ---------------------------------------------------------------------------
# Gate integration: the receipt feeds the full-acceptance claim
# ---------------------------------------------------------------------------


fixtures = _load("live_e2e_gate_fixtures_for_journeys", GATE_TESTS)


def gate_report(receipt: Any, **config: Any) -> dict[str, Any]:
    clock = fixtures.FakeClock()
    values = {"expected_manifest_digest": DIGEST, **config}
    routes = fixtures.live_routes()
    if values.get("release_profile") == "dev-admin":
        values.setdefault("expected_deployment", "dev")
    _, report = fixtures.gate.evaluate_gate(
        fixtures.config(**values),
        http=fixtures.FakeHttp(routes),
        worker_driver=fixtures.FakeWorkerDriver(),
        correlation_id=fixtures.CORRELATION_ID,
        now=fixtures.NOW,
        web_http=fixtures.passing_web_http(),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        business_journey_receipt=receipt,
    )
    return report


def test_gate_claims_full_acceptance_only_with_a_verified_six_journey_receipt() -> None:
    receipt, _, _ = run()
    report = gate_report(receipt)

    assert report["ok"] is True, report["blockers"]
    assert report["full_acceptance"]["status"] == "PASSED", report["full_acceptance"]["blockers"]
    assert report["full_acceptance"]["journeys"] == {j: "PASSED" for j in bj.JOURNEY_IDS}
    assert report["release_profile"]["full_product_acceptance_claimed"] is True


def test_gate_without_receipt_keeps_runtime_ok_but_claims_no_full_acceptance() -> None:
    report = gate_report(None)

    assert report["ok"] is True
    assert report["release_profile"]["full_product_acceptance_claimed"] is False
    full = report["full_acceptance"]
    assert full["status"] == "BLOCKED"
    assert full["journeys"] == {j: "BLOCKED" for j in bj.JOURNEY_IDS}
    assert "business-journey" in full["blocking_dependencies"]
    assert all(b["next_action"] for b in full["blockers"])


def test_gate_rejects_a_receipt_for_another_manifest_digest() -> None:
    receipt, _, _ = run()
    report = gate_report(receipt, expected_manifest_digest="sha256:" + "0" * 64)

    assert report["release_profile"]["full_product_acceptance_claimed"] is False
    assert "business_journeys:manifest_digest" in {
        b["check"] for b in report["full_acceptance"]["blockers"]
    }


def test_gate_runtime_failure_withholds_full_acceptance_even_with_a_receipt() -> None:
    receipt, _, _ = run()
    report = gate_report(receipt, expected_sha="c" * 40)

    assert report["ok"] is False
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert report["release_profile"]["full_product_acceptance_claimed"] is False


def test_gate_full_acceptance_flag_controls_the_exit_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    receipt, _, _ = run()
    claimed = gate_report(receipt)
    unclaimed = gate_report(None)

    assert fixtures.gate._report_full_acceptance(claimed, require=True) == 0
    assert fixtures.gate._report_full_acceptance(unclaimed, require=True) == 1
    assert fixtures.gate._report_full_acceptance(unclaimed, require=False) == 0
    assert "Full product acceptance: BLOCKED" in capsys.readouterr().out


def test_gate_receipt_loader_fails_closed(tmp_path: Path) -> None:
    broken = tmp_path / "receipt.json"
    broken.write_text("{not json", encoding="utf-8")

    assert fixtures.gate.load_business_journey_receipt(None)[0] is None
    assert fixtures.gate.load_business_journey_receipt(tmp_path / "absent.json")[0] is None
    payload, note = fixtures.gate.load_business_journey_receipt(broken)
    assert payload is None and "unreadable" in note


# ---------------------------------------------------------------------------
# CLI: fail closed without network when nothing is admitted
# ---------------------------------------------------------------------------


class _NoNetworkGate:
    class UrllibHttpClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def request(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the runner reached the network while not admitted")

    @staticmethod
    def _normalize_origin(url: str, *, allow_http: bool = False) -> str:
        return url.rstrip("/")


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in list(credential_env()) + [
        bj.RELEASE_MANIFEST_ENV,
        bj.MANIFEST_DIGEST_ENV,
        bj.SCOPE_ENV,
        bj.RELEASE_PROFILE_ENV,
        bj.API_URL_ENV,
        bj.WEB_URL_ENV,
        bj.EXPECTED_SHA_ENV,
    ]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bj, "_load_gate_module", lambda: _NoNetworkGate)
    return monkeypatch


def test_cli_without_inputs_writes_a_blocked_receipt(clean_env: Any, tmp_path: Path) -> None:
    output = tmp_path / "receipt.json"

    assert bj.main(["--output", str(output)]) == 1
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert set(receipt["summary"]["statuses"].values()) == {"BLOCKED"}
    assert receipt["command"]["exit_code"] == 1


def test_cli_simulated_without_runtime_keeps_all_six_not_run(
    clean_env: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "simulated.json"
    code = bj.main(["--evidence-class", "SIMULATED", "--output", str(output)])
    receipt = json.loads(output.read_text())
    assert code == receipt["command"]["exit_code"] == 1
    assert receipt["evidence_class"] == "SIMULATED"
    assert receipt["runner"] == bj.runner_identity()
    assert receipt["receipt_digest"] == bj.receipt_digest(receipt)
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert set(receipt["journeys"]) == set(bj.JOURNEY_IDS)
    for row in receipt["journeys"].values():
        assert row["status"] == "BLOCKED"
        assert row["first_failure"]["check"] == "release:manifest_binding"
        assert row["preflight_passed"] is False
        assert row["requests"]["business_writes"] == 0
        assert row["ui_checks"] == row["audit_refs"] == []
    assert "Business journeys [SIMULATED]: BLOCKED" in capsys.readouterr().out


@pytest.mark.parametrize("option", [["--evidence-class", "SIMULATED"], ["--evidence-class=SIMULATED"]])
def test_cli_full_manifest_does_not_admit_relabelled_simulated_scope(
    clean_env: Any, tmp_path: Path, option: list[str],
) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(FULL_MANIFEST))
    scope = scope_document()
    scope["evidence_class"] = "SIMULATED"
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps(scope))
    for key, value in credential_env().items():
        clean_env.setenv(key, value)
    output = tmp_path / "simulated.json"
    argv = [
        *option, "--release-manifest", str(manifest_path),
        "--expected-sha", SHA, "--expected-manifest-digest", DIGEST,
        "--scope", str(scope_path), "--web-url", WEB_ORIGIN,
        "--api-url", "https://api.invalid", "--output", str(output),
    ]
    # _NoNetworkGate raises on ANY request, including anonymous identity reads.
    assert bj.main(argv) == 1
    receipt = json.loads(output.read_text())
    assert receipt["command"]["argv"] == [bj.RUNNER_PATH, *argv]
    assert receipt["command"]["exit_code"] == 1
    assert receipt["summary"]["statuses"] == {j: "BLOCKED" for j in bj.JOURNEY_IDS}
    for row in receipt["journeys"].values():
        assert row["first_failure"]["check"] == "preflight:simulated_isolation"
        assert [b["check"] for b in row["blockers"]] == ["preflight:simulated_isolation"]
        assert row["requests"]["business_writes"] == row["requests"]["worker_or_provider_triggers"] == 0


def test_cli_rejects_abbreviated_evidence_option() -> None:
    with pytest.raises(SystemExit) as error:
        bj.parse_args(["--evidence-cl", "SIMULATED"])
    assert error.value.code == 2


def test_cli_dev_admin_manifest_with_caller_full_is_not_admitted(
    clean_env: Any, tmp_path: Path
) -> None:
    dev_manifest = manifest("dev-admin")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(dev_manifest), encoding="utf-8")
    output = tmp_path / "receipt.json"
    clean_env.setenv(bj.RELEASE_PROFILE_ENV, "full")

    code = bj.main(
        [
            "--release-manifest",
            str(manifest_path),
            "--expected-sha",
            SHA,
            "--expected-manifest-digest",
            dev_manifest["manifest_digest"],
            "--web-url",
            WEB_ORIGIN,
            "--api-url",
            "https://oday-api.dev.alfloop.internal",
            "--output",
            str(output),
        ]
    )
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert code == 1
    assert receipt["summary"]["status"] == "NOT_ADMITTED"
    assert receipt["release"]["caller_profile_override_refused"] is True


# ---------------------------------------------------------------------------
# Anti-drift: mirrors and routes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["full", "dev-admin"])
def test_manifest_mirrors_match_the_release_toolchain(profile: str) -> None:
    document = manifest(profile)

    assert bj.compute_manifest_digest(document) == release_manifest.compute_manifest_digest(
        document
    )
    assert bj.sealed_release_profile(document) == release_manifest.manifest_release_profile(
        document
    )


def test_journey_specs_are_business_journeys() -> None:
    assert bj.JOURNEY_IDS == (
        "operations",
        "growth",
        "expansion",
        "governance",
        "franchise",
        "intake",
    )
    for spec in bj.JOURNEYS:
        primary = spec.actor_roles["primary"]
        assert "platform_admin" not in set().union(*spec.actor_roles.values())
        assert primary.isdisjoint(spec.actor_roles["denied"]), spec.journey_id
        assert spec.writes and spec.cross_tenant and spec.readback
        assert set(spec.actors) == set(ACTORS[spec.journey_id])


def _route_pattern(path: str) -> re.Pattern[str]:
    return re.compile(re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path)))


def _iter_method_routes(router: Any, prefix: str = "") -> Any:
    """Mirror of ``shared.api.versioning._iter_router_paths`` keeping methods.

    FastAPI wraps an included router in ``_IncludedRouter`` (no own ``path``,
    the real router on ``original_router``, the prefix on ``include_context``).
    """

    for route in getattr(router, "routes", []):
        path = getattr(route, "path", "")
        if path:
            for method in getattr(route, "methods", None) or ():
                yield method, f"{prefix}{path}"
            continue
        nested = getattr(route, "original_router", None)
        if nested is None:
            continue
        context = getattr(route, "include_context", None)
        yield from _iter_method_routes(nested, f"{prefix}{getattr(context, 'prefix', '') or ''}")


def test_every_journey_path_is_routed_by_the_deployed_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """A renamed route would surface as a business failure instead of drift."""

    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA", raising=False)
    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import _memory_bundle

    app = create_app(persistence=_memory_bundle())
    served = [(method, _route_pattern(path)) for method, path in _iter_method_routes(app.router)]
    assert len(served) > 100, "route walker no longer reaches the included routers"

    def routed(method: str, path: str) -> bool:
        concrete = re.sub(r"\{[^}]+\}", "X-1", urllib.parse.urlsplit(path).path)
        return any(m == method and p.fullmatch(concrete) for m, p in served)

    def expand(spec: Any, template: str) -> list[str]:
        """Every action the scope may authorize must hit a served route."""

        match = re.search(r"\{write\.([a-z_]+)\.action\}", template)
        if match is None:
            return [template]
        return [
            template.replace(match.group(0), action)
            for action in sorted(spec.writes_allowed[match.group(1)])
        ]

    steps: list[tuple[str, str]] = [
        ("GET", bj.USER_ADMIN_PROBE_PATH),
        ("GET", bj.PRINCIPAL_PATH),
        ("GET", bj.AUDIT_EVENTS_PATH),
    ]
    for spec in bj.JOURNEYS:
        for step in (spec.read, *spec.writes, spec.readback, spec.cross_tenant, *spec.extra_reads):
            steps.extend((step.method, path) for path in expand(spec, step.path))
        if spec.job is not None:
            steps.append(("GET", spec.job.path))
        if spec.policy is not None:
            steps.append((spec.policy.submit.method, spec.policy.submit.path))
            steps.append(("GET", spec.policy.readback_path))
    missing = [f"{method} {path}" for method, path in steps if not routed(method, path)]
    assert missing == []


# Review R9-R14: offline contract/dependency proofs, never live acceptance.
def test_release_identity_has_real_versioned_alias_without_provider_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from shared.api.versioning import alias_paths, versioned_paths
    from shared.infrastructure.persistence.factory import _memory_bundle

    monkeypatch.setenv("ODAY_RELEASE_SHA", SHA)
    monkeypatch.setenv("ODP_RELEASE_PROFILE", "full")
    monkeypatch.setenv("ODP_RELEASE_MANIFEST_DIGEST", DIGEST)
    probes: list[Any] = []

    def offline_probe(**kwargs: Any) -> Any:
        probes.append(kwargs)
        raise AssertionError("release identity must not probe any provider")

    app = create_app(
        persistence=_memory_bundle(),
        external_provider_validation=lambda: None,
        external_provider_connectivity_probe=offline_probe,
    )
    assert alias_paths(app) == [path[len("/api/v1"):] for path in versioned_paths(app)]
    client = TestClient(app)
    headers = {"x-correlation-id": "offline-release-identity-alias"}
    versioned = client.get(bj.RELEASE_IDENTITY_PATH, headers=headers)
    alias = client.get("/platform/release-identity", headers=headers)
    assert versioned.status_code == alias.status_code == 200
    # The release payload includes a per-request clock, not deployment identity.
    versioned_body, alias_body = versioned.json(), alias.json()
    assert isinstance(versioned_body.pop("time"), str)
    assert isinstance(alias_body.pop("time"), str)
    assert versioned_body == alias_body
    assert versioned.json()["release_sha"] == SHA
    assert versioned.json()["manifest_digest"] == DIGEST
    assert "Deprecation" not in versioned.headers
    assert alias.headers["Deprecation"] == "true"
    assert alias.headers["Link"] == f'<{bj.RELEASE_IDENTITY_PATH}>; rel="successor-version"'
    assert "/platform/release-identity" not in app.openapi()["paths"]
    assert probes == []


@pytest.mark.parametrize("missing_scope", [False, True])
def test_actual_identity_preflight_never_dispatches_provider_on_refusal(
    monkeypatch: pytest.MonkeyPatch, missing_scope: bool,
) -> None:
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import _memory_bundle

    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA", raising=False)
    monkeypatch.setenv("ODAY_RELEASE_SHA", "c" * 40)
    monkeypatch.setenv("ODP_RELEASE_PROFILE", "full")
    monkeypatch.setenv("ODP_RELEASE_MANIFEST_DIGEST", DIGEST)
    probes: list[Any] = []

    def offline_probe(**kwargs: Any) -> Any:
        probes.append(kwargs)
        raise AssertionError("offline dispatch sentinel, no provider/network")

    client = TestClient(create_app(
        persistence=_memory_bundle(),
        external_provider_validation=SimpleNamespace(mode="live", ok=True, errors=()),
        external_provider_connectivity_probe=offline_probe,
    ))

    class LocalApi:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            self.calls.append(path)
            assert path == bj.RELEASE_IDENTITY_PATH
            response = client.request(method, path)
            return Resp(response.status_code, response.json())

    api = LocalApi()
    receipt, web, _ = run(api=api, scope=None if missing_scope else scope_document(), selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    assert api.calls == ([] if missing_scope else [bj.RELEASE_IDENTITY_PATH])
    assert probes == []
    _zero_writes(receipt, web, "operations")
    # Calibration: this exact deployed handler really would dispatch a provider
    # through the injected offline sentinel if the old readiness URL were used.
    client.get("/readiness")
    assert len(probes) == 1


@pytest.mark.parametrize("field,value", [
    ("release_sha", "c" * 40), ("release_profile", "dev-admin"),
    ("release_profile_valid", False), ("manifest_digest", "sha256:" + "d" * 64),
    ("web_release_sha", "c" * 40), ("web_release_profile", "dev-admin"),
    ("web_manifest_digest", ""),
])
def test_actual_bff_identity_drift_blocks_before_business_effects(field: str, value: Any) -> None:
    web = BusinessWeb()
    web.release_identity[field] = value
    receipt, _, _ = run(web, selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    assert any(path == bj.RELEASE_IDENTITY_PATH for _, path, _ in web.calls)
    _zero_writes(receipt, web, "operations")


def test_priceops_per_action_audit_matches_real_route_contract() -> None:
    from apps.api.app.routes.priceops import create_priceops_router

    router = create_priceops_router()
    endpoints = {route.path: route.endpoint for route in router.routes}
    assert set(bj.PRICEOPS_AUDIT_EVENTS) == set(bj.JOURNEYS_BY_ID["growth"].writes_allowed["price_action"])
    for action, event in bj.PRICEOPS_AUDIT_EVENTS.items():
        # Compiled, shipped endpoint contract; not strings invented by BusinessWeb.
        assert event in endpoints[f"/priceops/plans/{{plan_id}}/{action}"].__code__.co_consts


@pytest.mark.parametrize("mismatch", ["foreign-scenario", "multiple-scenarios", "wrong-store", "already-solved"])
def test_operator_solve_scope_mismatch_is_refused_before_trigger(mismatch: str) -> None:
    web = BusinessWeb()
    if mismatch == "foreign-scenario":
        web.rebalance["canonicalNetPlanScenarioIds"] = ["FOREIGN-SCENARIO"]
    elif mismatch == "multiple-scenarios":
        web.rebalance["canonicalNetPlanScenarioIds"].append("SECOND-SCENARIO")
    elif mismatch == "wrong-store":
        web.scenario["options_by_entity"] = {"OTHER-STORE": ["C-1"]}
    else:
        web.scenario["status"] = "solved"
    receipt, _, _ = run(web, selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "expansion")


def test_stale_operator_projection_never_proceeds_to_ui_or_approval() -> None:
    web = BusinessWeb()
    web.rebalance["netPlanJob"] = {"id": web.scenario["scenario_id"], "completedAt": NOW}
    ui = OfflineUi()
    receipt, _, _ = run(web, selection=["expansion"], ui=ui)
    assert blockers(receipt, "expansion") == {"write:solve:fresh_projection": "disclosure"}
    assert not ui.calls
    assert not any(path.endswith(("/submit", "/decide")) for _, path, _ in web.business_writes)


def test_real_operator_solve_projects_this_canonical_solve_over_http(tmp_path: Path) -> None:
    helpers = _load("journey_projection_contract", ROOT / "tests/integration/test_netplan_disclosure_ui_e2e.py")
    scenario, repo, _, operator, engine = helpers._canonical_surface(
        "OFFLINE-CANONICAL-SOLVE", helpers._fully_modelled_constraints(),
        database_path=tmp_path / "offline-netplan.sqlite3",
    )
    client = helpers._mount_operator_api(operator)  # Offline router/schema/CP-SAT, not authorization evidence.
    before = client.get("/api/v1/operator/network-rebalance").json()
    store_id = next(iter(scenario.options_by_entity))
    response = client.post(
        f"/api/v1/operator/network-rebalance/stores/{store_id}/netplan/solve",
        headers={"Idempotency-Key": "offline-fresh-projection", "X-Correlation-Id": "offline-solve-corr"},
        json={"actorRoleId": "expansionManager", "actorName": "offline-only"},
    )
    assert response.status_code == 200, response.text
    store = response.json()["store"]
    solve = repo.get_solve(scenario.scenario_id)
    assert store["netPlanJob"]["id"] == scenario.scenario_id
    assert store["netPlanJob"]["completedAt"] == solve.solved_at.isoformat()
    assert store["selectedScenarioId"] is None  # Cards/disclosure render without a selection write.
    assert any(row["id"] == scenario.scenario_id for row in store["netPlanScenarios"])
    after = client.get("/api/v1/operator/network-rebalance").json()
    assert bj.dig(before, f"stores[id={store_id}].netPlanJob.completedAt") is None
    assert bj.dig(after, f"stores[id={store_id}].netPlanJob.completedAt") == store["netPlanJob"]["completedAt"]
    engine.close()


def test_missing_chromium_launch_is_blocked_before_solver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    for name in ("business-ui.live.ts", "playwright.live.config.ts"):
        path = tmp_path / "tests/e2e/live" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// offline tooling fixture\n")
    (tmp_path / "node_modules/@playwright/test").mkdir(parents=True)
    children: list[Any] = []
    monkeypatch.setenv("ODP_API_INVOKER_TOKEN", "must-not-reach-browser-probe")

    def unavailable_browser(command: Any, **kwargs: Any) -> Any:
        children.append((command, kwargs))
        return SimpleNamespace(returncode=1, stdout="", stderr="offline missing browser")

    driver = bj.PlaywrightUiDriver(root=tmp_path, runner=unavailable_browser, which=lambda name: f"/offline/{name}")
    receipt, web, _ = run(selection=["expansion"], ui=driver)
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "expansion")
    assert len(children) == 1 and "chromium.launch" in children[0][0][-1]
    assert "ODP_API_INVOKER_TOKEN" not in children[0][1]["env"]


def test_ready_intake_creates_tenant_bound_listing_surviving_repository_restart(tmp_path: Path) -> None:
    from modules.opsboard.application.network_listings import NetworkListingService
    from shared.infrastructure.persistence.factory import _durable_bundle

    path = tmp_path / "offline-intake.sqlite3"
    bundle = _durable_bundle(path)
    repository = bundle.operator_intake_repository
    repository.save_intake({
        "id": "OFFLINE-DURABLE-INTAKE", "sourceId": "OFFLINE-SOURCE", "tenantId": TENANT,
        "heatZoneId": "HZ-01", "originalUrl": "https://example.invalid/offline",
        "stage": "READY", "version": 3, "parsedFields": {
            "address": {"normalizedValue": "Synthetic offline address"},
            "rent": {"normalizedValue": "54000"},
            "areaPing": {"normalizedValue": "22.5"},
        }, "auditEvents": [],
        "matchResult": {"targetListingId": "L-2024"},
    })
    from modules.listing.application.intake_authorization import authorize_intake_action
    from shared.auth import Principal, Role, Scope

    principal = Principal(account_id("intake.manager"), frozenset({Role.SITE_REVIEWER, Role.EXPANSION_USER}), Scope(tenant_id=TENANT))

    def authorize_existing(record):
        authorize_intake_action(principal, "decide", resource=record,
            operator_role_id="expansion-manager", risk_summary="Offline fixture, no retrieval", risk_acknowledged=True)

    service = NetworkListingService(bundle.listing_repository, repository, seed_fixtures=False, tenant_id=TENANT)
    before = service.get_intake("OFFLINE-DURABLE-INTAKE")
    prior_ids = {row["id"] for row in service.snapshot(tenant_id=TENANT)["listings"]}
    result = service.decide_intake(
        intake_id=before["id"], action="create", reason="Offline durable creation test",
        risk_summary="Offline fixture, no retrieval", risk_acknowledged=True,
        actor_role_id="site_reviewer", actor_name=principal.subject_id,
        idempotency_key="offline-create", correlation_id="offline-create-corr",
        if_match=f'W/"{before["version"]}"', authorize_existing=authorize_existing,
    )
    assert result["stage"] == before["stage"] == "READY"
    assert before["version"] == 3
    assert result["version"] == before["version"] + 1
    target_id = result["matchResult"]["targetListingId"]
    assert target_id not in prior_ids
    bundle.engine.close()
    restarted = _durable_bundle(path)
    rebuilt = NetworkListingService(restarted.listing_repository, restarted.operator_intake_repository,
                                    seed_fixtures=False, tenant_id=TENANT)
    saved = rebuilt.get_intake(before["id"])
    assert saved["version"] == result["version"]
    row = next(row for row in rebuilt.snapshot(tenant_id=TENANT)["listings"] if row["id"] == target_id)
    assert row["tenantId"] == TENANT and row["sourceId"] == before["sourceId"]
    assert saved["matchResult"]["targetListingId"] == target_id
    assert saved["auditEvents"][-1]["metadata"]["decision"] == "create"
    assert saved["auditEvents"][-1]["correlationId"] == "offline-create-corr"
    assert rebuilt.snapshot(tenant_id="22222222-2222-4222-8222-222222222222")["listings"] == []
    restarted.engine.close()


def test_receipt_without_fresh_solve_capture_is_refused_without_exception() -> None:
    receipt, _, _ = run()
    receipt["journeys"]["expansion"].pop("captured")
    assert "business_journey:expansion" in failing_checks(reseal(receipt))


@pytest.mark.parametrize("version", [None, True, False, 0, -1, "3", 3.5])
def test_intake_missing_or_invalid_observed_version_sends_no_commands(version) -> None:
    web = BusinessWeb()
    web.intake["version"] = version
    receipt, web, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "BLOCKED"
    assert "read:read_intake:capture:intake_version" in blockers(receipt, "intake")
    _zero_writes(receipt, web, "intake")


def test_intake_staff_cannot_be_admitted_as_final_decision_actor() -> None:
    web = BusinessWeb()
    web.account_roles[ACTORS["intake"]["primary"]] = frozenset({"expansion_user"})
    receipt, web, _ = run(web, selection=["intake"])
    assert receipt["journeys"]["intake"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "intake")


@pytest.mark.parametrize("fault", ["capture", "before", "after", "staff"])
def test_resealed_intake_receipt_requires_observed_version_and_final_role(fault: str) -> None:
    receipt, _, _ = run()
    entry = receipt["journeys"]["intake"]
    if fault == "capture":
        entry["captured"]["intake_version"] = True
    elif fault == "staff":
        entry["actor"]["verified_business_roles"]["primary"] = ["expansion_user"]
    else:
        entry[fault]["state"]["version"] = 99
    assert "business_journey:intake" in failing_checks(reseal(receipt))


@pytest.mark.parametrize("fault,expected", [("none", 200), ("missing", 428), ("stale", 409), ("staff", 422)])
def test_runner_uses_actual_legacy_http_decision_version_and_role(fault: str, expected: int) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.app.routes.operator_modules.network_listings import (
        create_network_listings_sub_router,
    )
    from apps.api.oday_api.security.dependencies import (
        build_engine,
        require_operator_permission,
        reset_bound_persistence,
    )
    from modules.opsboard.application.network_listings import (
        InMemoryAssistedIntakeRepository,
        NetworkListingService,
    )
    from shared.audit import InMemoryAuditLog
    from shared.auth import Action

    reset_bound_persistence()
    repository = InMemoryAssistedIntakeRepository()
    historical = deepcopy(BusinessWeb().intake)
    historical.update(parsedFields={}, owner=account_id("intake.manager"), submitter=account_id("intake.manager"))
    repository.save_intake(historical)
    service = NetworkListingService(intake_repository=repository, seed_fixtures=False, tenant_id=TENANT)
    audit = InMemoryAuditLog()
    engine = build_engine(audit_log=audit)
    app = FastAPI()
    app.include_router(create_network_listings_sub_router(service, audit_log=audit,
        require_view_permission_fn=require_operator_permission("listing", Action.VIEW, engine=engine),
        require_write_permission_fn=require_operator_permission("listing", Action.UPDATE, engine=engine)), prefix="/api/v1/operator")
    client = TestClient(app)
    observed: list[tuple[str | None, int]] = []

    class RealLegacyWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            base = "/api/v1/operator/network-listings/intake/"
            if path.startswith(base) and path != base + "submit":
                headers = dict(kwargs["headers"])
                actor = headers["cookie"].split("odp_session=sess-", 1)[1]
                self.calls.append((method, path, actor))
                headers.update({"x-subject-id": account_id(actor), "x-tenant-id": TENANT,
                    "x-roles": ",".join(ACCOUNTS[actor])})
                if method == "POST" and actor == ACTORS["intake"]["primary"]:
                    assert headers["if-match"] == f'W/"{historical["version"]}"'
                    if fault == "missing":
                        headers.pop("if-match")
                    elif fault == "stale":
                        headers["if-match"] = 'W/"2"'
                    elif fault == "staff":
                        headers["x-roles"], headers["x-operator-role"] = "expansion_user", "expansion-staff"
                result = client.request(method, path, headers=headers, json=kwargs.get("body"))
                self.audit.extend(event.to_dict() for event in audit.list_events())
                if method == "POST" and actor == ACTORS["intake"]["primary"]:
                    observed.append((headers.get("if-match"), result.status_code))
                return Resp(result.status_code, result.json())
            if method == "POST" and path == "/api/v1/canonical-intakes":
                assert "if-match" not in kwargs["headers"]
            return super().request(method, path, **kwargs)

    scope = scope_document()
    scope["journeys"]["intake"]["writes"]["decide"].update(action="quarantine",
        body={"action": "quarantine", "reason": "Offline historical intake decision",
            "riskSummary": "Offline no retrieval", "riskAcknowledged": True})
    before = deepcopy((repository.intakes, repository.idempotency))
    try:
        receipt, _, _ = run(web=RealLegacyWeb(), scope=scope, selection=["intake"])
        entry = receipt["journeys"]["intake"]
        assert observed == [(None if fault == "missing" else 'W/"2"' if fault == "stale" else 'W/"3"', expected)]
        if fault == "none":
            assert entry["status"] == "PASSED", entry["blockers"]
            assert entry["captured"]["intake_version"] == 3
            assert service.get_intake(historical["id"])["version"] == 4
            assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["intake"], entry) == []
        else:
            assert entry["status"] == "FAILED"
            assert (repository.intakes, repository.idempotency) == before
    finally:
        client.close()
        reset_bound_persistence()


@pytest.mark.parametrize("method", ["POST", "GET"], ids=["reply", "readback"])
@pytest.mark.parametrize("change,named", [
    (lambda i: None, None),
    (lambda i: i["parsedFields"]["address"].update(normalizedValue="Other road 2"), "parsedFields"),
    (lambda i: i["parsedFields"]["rent"].update(correctedValue=99000), "parsedFields"),
    (lambda i: i.update(originalUrl="https://other-portal.example.invalid/1"), "originalUrl"),
    (lambda i: i.update(sourceId="other-source"), "sourceId"),
    (lambda i: i.update(retryable=False), "retryable"),
    (lambda i: i.pop("heatZoneId"), "heatZoneId"),
], ids=["none", "address", "parsed", "url", "source", "field_added", "field_lost"])
def test_only_the_read_side_retry_answer_may_differ_from_the_submission(
    method: str, change: Callable[[dict[str, Any]], Any], named: str | None
) -> None:
    """Reads say ``retryAvailable`` and the decision's reply does not; nothing else may differ."""

    served: list[tuple[str, bool]] = []

    class ReadAnswersRetryWeb(BusinessWeb):
        def request(self, method_: str, path: str, **kwargs: Any) -> Resp:
            resp = deepcopy(super().request(method_, path, **kwargs))
            base = f"/api/v1/operator/network-listings/intake/{self.intake['id']}"
            if resp.status == 200 and path in {base, f"{base}/decide"}:
                if method_ == "GET":
                    resp.payload["retryAvailable"] = False
                served.append((method_, "retryAvailable" in resp.payload))
                if method_ == method and resp.payload["version"] == 4:
                    change(resp.payload)
            return resp

    receipt, _, _ = run(web=ReadAnswersRetryWeb(), selection=["intake"])
    entry = receipt["journeys"]["intake"]
    assert set(served) == {("GET", True), ("POST", False)}
    if named is None:
        assert entry["status"] == "PASSED", entry["blockers"]
        return
    assert entry["status"] == "FAILED"
    read = {**BusinessWeb().intake, "retryAvailable": False}
    other = deepcopy(BusinessWeb().intake)
    change(other)
    assert bj.intake_submission_changes(read, other) == [named]
    if named == "sourceId":  # the decision's own record names the source and is checked first
        assert entry["first_failure"]["check"] == {
            "POST": "write:decide", "GET": "readback:intake_decision_outcome"}[method]
        return
    assert entry["first_failure"]["check"] == "readback:intake_submission_unchanged"
    assert entry["first_failure"]["detail"] == f"changed=['{named}']"


# Review R1-R8: offline regressions, never live acceptance.
@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_misbound_tenant_is_refused_before_any_business_write(journey_id: str) -> None:
    scope = scope_document()
    scope["journeys"][journey_id]["tenant_id"] = "22222222-2222-4222-8222-222222222222"
    receipt, web, _ = run(scope=scope, selection=[journey_id])
    assert receipt["journeys"][journey_id]["status"] == "BLOCKED"
    assert not web.business_writes
    assert receipt["journeys"][journey_id]["requests"]["worker_or_provider_triggers"] == 0


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_read_of_another_record_is_refused_before_writes(journey_id: str) -> None:
    web = BusinessWeb()
    spec = bj.JOURNEYS_BY_ID[journey_id]
    scope = scope_document()
    scope["journeys"][journey_id]["records"][spec.record_key] = "WRONG-RECORD"
    web.cross_tenant_leak.add(journey_id)
    receipt, _, _ = run(web, scope=scope, selection=[journey_id])
    assert receipt["journeys"][journey_id]["status"] == "BLOCKED"
    assert not web.business_writes


@pytest.mark.parametrize("fault", ["missing-grant", "foreign-account"])
def test_served_permission_proof_is_required_before_arming_writes(fault: str) -> None:
    web = BusinessWeb()
    original = web.request

    def tamper(method: str, path: str, **kwargs: Any) -> Resp:
        response = original(method, path, **kwargs)
        if path.startswith(bj.AUDIT_EVENTS_PATH):
            if fault == "missing-grant":
                response.payload["events"] = []
            else:
                for event in response.payload["events"]:
                    event["actor"] = account_id("other.account")
        return response

    web.request = tamper
    receipt, _, _ = run(web, selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    assert not web.business_writes


@pytest.mark.parametrize("body", [{}, {"campaigns": []}, {"campaigns": [{"campaign_id": "OTHER"}]}])
def test_empty_or_unauthorized_adlift_campaign_never_triggers_worker(body: dict[str, Any]) -> None:
    scope = scope_document()
    scope["journeys"]["growth"]["writes"]["adlift_job"]["body"] = body
    receipt, web, _ = run(scope=scope, selection=["growth"])
    assert receipt["journeys"]["growth"]["status"] == "BLOCKED"
    assert not web.business_writes


def test_null_initial_adlift_report_blocks_before_writes() -> None:
    web = BusinessWeb()
    web.report = {}
    receipt, _, _ = run(web, selection=["growth"])
    assert receipt["journeys"]["growth"]["status"] == "BLOCKED"
    assert not web.business_writes


@pytest.mark.parametrize(
    "fault", ["empty-result", "wrong-campaign", "empty-report", "stale-report"]
)
def test_succeeded_empty_adlift_job_is_not_business_acceptance(fault: str) -> None:
    web = BusinessWeb()
    original = web.request

    def tamper(method: str, path: str, **kwargs: Any) -> Resp:
        response = original(method, path, **kwargs)
        if method == "GET" and "incrementality-jobs/" in path:
            if fault == "empty-result":
                response.payload["reports"] = []
            elif fault == "wrong-campaign":
                response.payload["reports"][0]["campaign_id"] = "OTHER"
        if method == "GET" and "/adlift/reports/" in path and web.business_writes:
            if fault == "empty-report":
                response.payload = {}
            elif fault == "stale-report":
                response.payload["report_id"] = "ALR-76"
        return response

    web.request = tamper
    receipt, _, _ = run(web, selection=["growth"])
    assert receipt["journeys"]["growth"]["status"] == "FAILED"


def test_expansion_ui_runs_after_solve_before_submit_and_approval() -> None:
    web = BusinessWeb()

    class OrderedUi(OfflineUi):
        def run(self, **kwargs: Any) -> Any:
            assert web.scenario["status"] == "solved"
            assert not web.writes_to("/submit") and not web.writes_to("/decide")
            assert any(
                s["selector"] == "scenario-disclosure-NP-SCN-31" for s in kwargs["assertions"]
            )
            return super().run(**kwargs)

    ui = OrderedUi()
    receipt, _, _ = run(web, selection=["expansion"], ui=ui)
    assert receipt["journeys"]["expansion"]["status"] == "PASSED"
    assert len(ui.calls) == 1


def test_missing_live_browser_blocks_expansion_before_any_write() -> None:
    receipt, web, _ = run(selection=["expansion"], ui=None)
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    assert not web.business_writes


def test_failed_disclosure_prevents_submit_and_approval() -> None:
    class FailedUi(OfflineUi):
        def run(self, **kwargs: Any) -> Any:
            return bj.UiOutcome("FAILED", ("npx", "playwright", "test"), 1)

    receipt, web, _ = run(selection=["expansion"], ui=FailedUi())
    assert receipt["journeys"]["expansion"]["status"] == "FAILED"
    assert not web.writes_to("/submit") and not web.writes_to("/decide")


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
@pytest.mark.parametrize("fault", ["identity", "correlation", "grant"])
def test_resealed_incomplete_evidence_cannot_pass(journey_id: str, fault: str) -> None:
    receipt, _, _ = run()
    entry = receipt["journeys"][journey_id]
    if fault == "identity":
        entry["before"].pop("record_id")
        entry["after"].pop("record_id")
    elif fault == "correlation":
        entry["correlation_ids"] = {}
        for ref in entry["audit_refs"]:
            ref.pop("correlation_id")
    else:
        entry["actor"]["verified_grants"] = {}
    assert f"business_journey:{journey_id}" in failing_checks(reseal(receipt))


def test_resealed_receipt_without_ui_is_rejected() -> None:
    receipt, _, _ = run()
    receipt["journeys"]["expansion"]["ui_checks"] = []
    assert "business_journey:expansion" in failing_checks(reseal(receipt))


@pytest.mark.parametrize("action", ["approve", "return", "reject"])
def test_governance_vocabulary_matches_actual_service(action: str) -> None:
    from apps.api.app.routes.operator_modules.governance import DecisionPayload
    from modules.opsboard.application.governance import GovernanceService

    service = GovernanceService()  # explicit OFFLINE seed; not live evidence
    approval_id = service.snapshot()["approvals"][0]["id"]
    body = DecisionPayload(
        approvalId=approval_id, action=action, reason="Offline regression justification"
    )
    response = service.decide(
        approval_id=body.approvalId,
        action=body.action,
        reason=body.reason,
        correlation_id="offline-corr",
    )
    assert response["action"] == action and response["decision"]["id"]
    assert service.snapshot()["auditRows"][0]["correlationId"] == "offline-corr"
    assert action in bj.JOURNEYS_BY_ID["governance"].writes_allowed["decision"]


@pytest.mark.parametrize("action", ["create", "revise", "duplicate", "quarantine", "reject"])
def test_intake_actual_action_vocabulary_accepts_authorized_scope(action: str) -> None:
    from modules.opsboard.application.network_listings import (
        InMemoryAssistedIntakeRepository,
        NetworkListingService,
    )

    # Actual service with explicitly offline input/repository, no retrieval.
    repository = InMemoryAssistedIntakeRepository()
    repository.save_intake(
        {
            "id": "OFFLINE-INTAKE",
            "sourceId": "OFFLINE-SOURCE",
            "tenantId": TENANT,
            "heatZoneId": "HZ-01",
            "originalUrl": "https://example.invalid/offline",
            "stage": "READY",
            "parsedFields": {
                "address": {"normalizedValue": "Synthetic manual address"},
                "rent": {"normalizedValue": "54000"},
                "areaPing": {"normalizedValue": "22"},
            },
            "auditEvents": [],
            "matchResult": {"targetListingId": "L-2024"},
        }
    )
    service = NetworkListingService(intake_repository=repository, tenant_id=TENANT)
    result = service.decide_intake(
        intake_id="OFFLINE-INTAKE",
        action=action,
        reason="Offline decision test",
        risk_summary="Offline risk disclosure",
        risk_acknowledged=True,
        actor_role_id="expansionManager",
        actor_name="offline-actor",
        idempotency_key=f"offline-{action}",
        correlation_id="offline-intake-corr",
    )
    assert result["auditEvents"][-1]["action"] == f"intake.decide.{action}"
    assert (
        service.get_intake("OFFLINE-INTAKE")["auditEvents"][-1]["correlationId"]
        == "offline-intake-corr"
    )
    scope = scope_document()
    scope["journeys"]["intake"]["writes"]["decide"]["action"] = action
    scope["journeys"]["intake"]["writes"]["decide"]["body"]["action"] = action
    if action in {"revise", "duplicate"}:
        scope["journeys"]["intake"]["records"]["target_listing_id"] = "L-2024"
        scope["journeys"]["intake"]["writes"]["decide"]["body"]["targetListingId"] = "L-2024"
    receipt, _, _ = run(selection=["intake"], scope=scope)
    assert receipt["journeys"]["intake"]["status"] == "PASSED"


def test_cli_manifest_digest_reaches_full_acceptance_verification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    receipt, _, _ = run()
    gate = fixtures.gate
    captured = {}

    def evaluate(config: Any, **kwargs: Any) -> Any:
        captured["digest"] = config.expected_manifest_digest
        failed = [
            c
            for c in bj.verify_receipt(
                receipt,
                expected_sha=config.expected_sha,
                expected_digest=config.expected_manifest_digest,
                release_profile=config.release_profile,
            )
            if not c.ok
        ]
        return [], {
            "ok": True,
            "blockers": [],
            "blocking_dependencies": [],
            "full_acceptance": {"status": "BLOCKED" if failed else "PASSED", "blockers": []},
            "release_profile": {"full_product_acceptance_claimed": not failed},
        }

    monkeypatch.setattr(gate, "evaluate_gate", evaluate)
    assert (
        gate.main(
            [
                "--api-url",
                "https://api.example.invalid",
                "--expected-sha",
                SHA,
                "--release-profile",
                "full",
                "--expected-manifest-digest",
                DIGEST,
                "--require-full-acceptance",
                "--output",
                str(tmp_path / "gate.json"),
            ]
        )
        == 0
    )
    assert captured["digest"] == DIGEST


@pytest.mark.parametrize("journey_id", bj.JOURNEY_IDS)
def test_wrong_actual_business_role_is_refused_with_zero_writes(journey_id: str) -> None:
    web = BusinessWeb()
    web.account_roles[ACTORS[journey_id]["primary"]] = frozenset({"data_owner"})
    receipt, _, _ = run(web, selection=[journey_id])
    assert receipt["journeys"][journey_id]["status"] == "BLOCKED"
    assert not web.business_writes


def test_principal_surface_returns_only_verified_self_context_and_refuses_spoofed_production_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from apps.api.oday_api.security.dependencies import reset_default_boundary
    from shared.infrastructure.persistence.factory import _memory_bundle

    # OFFLINE auth adapter regression. Construct a local app so readiness does
    # not mask the authentication layer being tested; no live business calls.
    monkeypatch.setenv("NODE_ENV", "test")
    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA", raising=False)
    monkeypatch.delenv("ODP_PRODUCT_MODE", raising=False)
    for key in ("ODP_AUTH_ISSUER", "ODP_AUTH_AUDIENCES", "ODP_AUTH_HS256_KEYS"):
        monkeypatch.delenv(key, raising=False)
    reset_default_boundary()
    client = TestClient(create_app(persistence=_memory_bundle()))
    headers = {
        "x-subject-id": account_id("ops.manager"),
        "x-roles": "operations_manager",
        "x-tenant-id": TENANT,
    }
    response = client.get(bj.PRINCIPAL_PATH, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "account_id": account_id("ops.manager"),
        "tenant_id": TENANT,
        "roles": ["operations_manager"],
    }
    assert client.get(bj.PRINCIPAL_PATH).status_code == 401
    monkeypatch.setenv("ODP_PRODUCT_MODE", "production")
    assert client.get(bj.PRINCIPAL_PATH, headers=headers).status_code == 401
    reset_default_boundary()


def test_browser_driver_records_real_exit_without_exporting_unrelated_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    calls = []

    def child(command: Any, **kwargs: Any) -> Any:
        calls.append((command, kwargs))
        return SimpleNamespace(
            returncode=1, stdout="sensitive browser output", stderr="sensitive diagnostics"
        )

    monkeypatch.setenv("ODP_API_INVOKER_TOKEN", "unrelated-secret")
    monkeypatch.setenv("ODP_LIVE_JOURNEY_GROWTH_PASSWORD", "other-password")
    driver = bj.PlaywrightUiDriver(root=tmp_path, runner=child, which=lambda name: "/usr/bin/npx")
    assert driver.available()[0] is False
    outcome = driver.run(
        check="netplan_disclosure",
        web_origin=WEB_ORIGIN,
        path="/operator?ws=network&tab=rebalance",
        credential=bj.Credential("ops.manager", "private-password"),
        assertions=[{"action": "visible", "selector": "scenario-disclosure-NP-SCN-31", "text": ""}],
    )
    assert outcome.status == "FAILED" and outcome.exit_code == 1
    assert outcome.command == bj.LIVE_UI_COMMAND
    assert "sensitive" not in outcome.detail
    assert calls[0][1]["env"]["ODP_LIVE_UI_PASSWORD"] == "private-password"
    assert "ODP_API_INVOKER_TOKEN" not in calls[0][1]["env"]
    assert "ODP_LIVE_JOURNEY_GROWTH_PASSWORD" not in calls[0][1]["env"]
    assert "private-password" not in str(calls[0][0])


def test_self_principal_uses_identity_store_roles_not_token_or_browser_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from apps.api.oday_api.security import dependencies
    from modules.opsboard.auth import AuthBoundaryConfig, AuthenticationBoundary
    from shared.auth import Role, Scope
    from shared.identity import Account, RevocationReason
    from shared.infrastructure.persistence.factory import _memory_bundle

    helpers = _load(
        "journey_auth_contract_helpers", ROOT / "tests/contract/test_api_trust_contract.py"
    )
    bundle = _memory_bundle()
    account = UUID(account_id("ops.manager"))
    bundle.identity_store.save_account(
        Account(
            account_id=account,
            tenant_id=UUID(TENANT),
            username="ops.manager",
            email="offline@example.invalid",
            status="active",
        )
    )
    bundle.identity_store.set_account_roles(account, [Role.OPERATIONS_MANAGER])
    bundle.identity_store.set_account_scope(account, Scope(tenant_id=TENANT))
    session = bundle.session_service.create_session(account_id=account, provider="local_password")
    token = helpers.make_local_jwt(
        sub=str(account),
        sid=str(session.session_id),
        tenant_id=TENANT,
        extra_claims={"roles": ["platform_admin"]},
    )
    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            audiences=frozenset({helpers.AUDIENCE}),
            local_issuer=helpers.LOCAL_ISSUER,
            local_signing_keys={"local-k1": helpers.LOCAL_KEY},
            local_audiences=frozenset({helpers.AUDIENCE}),
            identity_store=bundle.identity_store,
            session_service=bundle.session_service,
        )
    )
    monkeypatch.setenv("NODE_ENV", "test")
    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA", raising=False)
    monkeypatch.delenv("ODP_PRODUCT_MODE", raising=False)
    client = TestClient(create_app(persistence=bundle))
    monkeypatch.setattr(dependencies, "default_boundary", lambda: boundary)
    monkeypatch.setenv("ODP_PRODUCT_MODE", "production")
    headers = {
        "authorization": f"Bearer {token}",
        "x-roles": "platform_admin",
        "x-tenant-id": FOREIGN_TENANT,
    }
    response = client.get(bj.PRINCIPAL_PATH, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "account_id": str(account),
        "tenant_id": TENANT,
        "roles": ["operations_manager"],
    }
    bundle.identity_store.set_account_roles(account, [Role.DATA_OWNER])
    assert client.get(bj.PRINCIPAL_PATH, headers=headers).json()["roles"] == ["data_owner"]
    bundle.session_service.revoke_session(session.session_id, RevocationReason.ADMIN_REVOKE)
    assert client.get(bj.PRINCIPAL_PATH, headers=headers).status_code == 401


# R20-R21: read the real existing prerequisite before any trigger/mutation.
@pytest.mark.parametrize("fault", ["none", "ack_missing", "hash", "action", "no_solve", "no_policy"])
def test_real_netplan_get_disclosure_prerequisite_is_read_only(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    import copy
    from dataclasses import replace

    from apps.api.app.routes.netplan import _scenario_detail

    helpers = _load("offline_disclosure_read_only", ROOT / "tests/integration/test_netplan_disclosure_ui_e2e.py")
    scenario, repo, service, rebalance = helpers._submitted_canonical_surface("READ-ONLY-NP")
    rebalance.submit_review(
        store_id="STORE-101", reason="Offline disclosure read preparation",
        actor_role_id="expansionManager", actor_name="Offline planner",
        idempotency_key="offline-read-submit", correlation_id="offline-read-submit",
        **helpers._ACK_SUBMISSION,
    )
    if fault == "ack_missing":
        repo._disclosure_acknowledgements.clear()
    elif fault == "hash":
        repo._solves[scenario.scenario_id] = replace(repo.get_solve(scenario.scenario_id), problem_hash="0" * 64)
    elif fault == "action":
        repo._scenarios[scenario.scenario_id] = replace(repo.get_scenario(scenario.scenario_id), selected_candidate_id=f"{scenario.scenario_id}:alternative:999")
    elif fault == "no_solve":
        repo._solves.clear()
    elif fault == "no_policy":
        service.policy_repository = None
    before = copy.deepcopy({key: value for key, value in vars(repo).items() if key.startswith("_")})

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("read-only prerequisite invoked mutation/solver/authority callback")

    for name in ("solve", "decide", "acknowledge_unmodelled_constraints", "commit_unmodelled_constraint_acknowledgement"):
        monkeypatch.setattr(service, name, forbidden)
    for name in ("save_scenario", "save_solve", "save_approval", "save_disclosure_acknowledgement", "save_execution", "save_outcome"):
        monkeypatch.setattr(repo, name, forbidden)
    monkeypatch.setattr(service, "production_executor", object())
    monkeypatch.setattr(service, "approval_verifier", object())
    payload = _scenario_detail(service, scenario.scenario_id, repo.get_scenario(scenario.scenario_id).to_dict())
    proof = payload["approval_disclosure_readiness"]
    assert proof["ready"] is (fault == "none")
    assert proof["scenario_id"] == scenario.scenario_id
    assert proof["tenant_id"] == helpers.TENANT_ID
    assert {key: value for key, value in vars(repo).items() if key.startswith("_")} == before
    if fault == "none":
        assert proof["solver_problem_hash"] == repo.get_solve(scenario.scenario_id).problem_hash
        assert proof["requires_acknowledgement"] is True
        assert proof["acknowledgement_id"] in repo._disclosure_acknowledgements
        assert proof["policy_version_id"] == helpers.default_netplan_disclosure_policy(tenant_id=helpers.TENANT_ID).policy_version_id


def test_actual_missing_netplan_acknowledgement_blocks_preflight_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.api.app.routes.netplan import _scenario_detail

    helpers = _load("offline_missing_disclosure", ROOT / "tests/integration/test_netplan_disclosure_ui_e2e.py")
    monkeypatch.setattr(helpers, "TENANT_ID", TENANT)
    scenario, repo, service, _ = helpers._submitted_canonical_surface("NP-SCN-31")
    status_before = repo.get_scenario(scenario.scenario_id).status
    actual = _scenario_detail(service, scenario.scenario_id, repo.get_scenario(scenario.scenario_id).to_dict())
    assert actual["approval_disclosure_readiness"]["ready"] is False
    web = BusinessWeb()
    web.scenario["solve"]["problem_hash"] = actual["solve"]["problem_hash"]
    web.scenario["approval_disclosure_readiness"] = actual["approval_disclosure_readiness"]
    receipt, web, _ = run(web=web, selection=["expansion"])
    result = receipt["journeys"]["expansion"]
    assert result["status"] == "BLOCKED" and not result["preflight_passed"]
    assert any(check["name"] == "preflight:existing_disclosure_prerequisite" and not check["ok"] for check in result["checks"])
    _zero_writes(receipt, web, "expansion")
    assert repo.get_scenario(scenario.scenario_id).status == status_before
    assert repo.list_approvals(scenario.scenario_id) == []


@pytest.mark.parametrize("field", ["ready", "scenario_id", "tenant_id", "solver_problem_hash", "selected_candidate_id", "policy_version_id", "requires_acknowledgement", "acknowledgement_id", "checked_at", "whole-proof"])
def test_missing_or_mismatched_server_prerequisite_blocks_zero_writes(field: str) -> None:
    web = BusinessWeb()
    if field == "whole-proof":
        web.scenario.pop("approval_disclosure_readiness")
    else:
        web.scenario["approval_disclosure_readiness"].pop(field)
    receipt, web, _ = run(web=web, selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "expansion")


def test_changed_disclosure_after_solve_never_submits_or_decides() -> None:
    class ChangedDisclosure(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/netplan/solve") and response.status == 200:
                self.scenario["approval_disclosure_readiness"]["acknowledgement_id"] = "DIFFERENT-ACK"
            return response
    receipt, web, _ = run(web=ChangedDisclosure(), selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    assert not any(method == "POST" and path.endswith(("/submit", "/decide")) for method, path, _ in web.calls)


def test_expansion_approval_without_approved_scenario_cannot_pass() -> None:
    class PendingScenario(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/decide") and response.status == 200:
                self.scenario["status"] = "pending_approval"
                self.scenario["status_history"][-1]["to_status"] = "pending_approval"
            return response
    receipt, _, _ = run(web=PendingScenario(), selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "FAILED"


@pytest.mark.parametrize("fault", ["status", "before_proof", "after_proof", "before_observation", "after_observation", "ack", "hash", "policy"])
def test_resealed_expansion_needs_existing_prerequisite_and_terminal_status(fault: str) -> None:
    receipt, _, _ = run()
    entry = receipt["journeys"]["expansion"]
    if fault == "status":
        entry["after"]["state"]["status"] = "pending_approval"
        entry["after"]["state"]["status_history"] = entry["after"]["state"]["status_history"][:-1]
    elif fault in {"before_proof", "after_proof"}:
        entry["before" if fault == "before_proof" else "after"]["state"].pop("approval_disclosure_readiness")
    elif fault in {"before_observation", "after_observation"}:
        entry["captured"].pop("disclosure_checked_at_before" if fault == "before_observation" else "disclosure_checked_at_after")
    else:
        key = {"ack": "disclosure_acknowledgement_id", "hash": "solver_problem_hash", "policy": "disclosure_policy_version_id"}[fault]
        entry["after"]["state"]["approvals"][0][key] = "Unrelated value"
    assert "business_journey:expansion" in failing_checks(reseal(receipt))


def test_denied_role_probe_still_refuses_changed_disclosure_business_binding() -> None:
    class ChangedPolicyDuringDenial(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/netplan/solve") and response.status == 403:
                self.scenario["approval_disclosure_readiness"]["policy_version_id"] = "different-policy"
            return response
    receipt, web, _ = run(web=ChangedPolicyDuringDenial(), selection=["expansion"])
    result = receipt["journeys"]["expansion"]
    assert result["status"] == "FAILED"
    assert result["negative_probes"]["wrong_role_denied"] is False
    assert not any(method == "POST" and actor != ACTORS["expansion"]["denied"] and path.endswith(("/solve", "/submit", "/decide")) for method, path, actor in web.calls)


# R18-R19/R22: actual producers including successive GET observation times.
def test_real_netplan_decide_producer_is_root_approval_and_reads_same_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from starlette.requests import Request

    from apps.api.app.routes.netplan import NetPlanDecisionPayload, _run, _scenario_detail
    from shared.audit import InMemoryAuditLog

    helpers = _load("offline_netplan_root_contract", ROOT / "tests/integration/test_netplan_disclosure_ui_e2e.py")
    approver = account_id(ACTORS["expansion"]["approver"])
    monkeypatch.setattr(helpers, "APPROVAL_PRINCIPAL", approver)
    monkeypatch.setattr(helpers, "TENANT_ID", TENANT)
    scenario, repo, service, rebalance, engine = helpers._canonical_surface(
        "NP-SCN-31",
        helpers._fully_modelled_constraints(),
        database_path=tmp_path / "netplan.db",
    )
    try:
        rebalance.solve_netplan(
            store_id="STORE-101",
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-NP-SCN-31-solve",
            correlation_id="corr-NP-SCN-31-solve",
        )
        rebalance.select_scenario(
            store_id="STORE-101",
            scenario_id=scenario.scenario_id,
            actor_role_id="expansionManager",
            actor_name="王若寧",
            idempotency_key="idem-NP-SCN-31-select",
            correlation_id="corr-NP-SCN-31-select",
        )
        actual_solve_init = repo.get_solve(scenario.scenario_id)
        assert actual_solve_init is not None
        rebalance.netplan_approval_verifier = helpers._attach_verifier(
            service, scenario, actual_solve_init, receipt_id=helpers.RECEIPT_ID
        )
        rebalance.submit_review(
            store_id="STORE-101", reason="Offline producer-shape preparation",
            actor_role_id="expansionManager", actor_name="Offline planner",
            idempotency_key="offline-root-submit", correlation_id="offline-root-submit",
            **{**helpers._ACK_SUBMISSION, "acknowledgement_actor_id": approver},
        )
        audit = InMemoryAuditLog()

        class RealApprovalProducerWeb(BusinessWeb):
            def __init__(self) -> None:
                super().__init__()
                actual_solve = repo.get_solve(scenario.scenario_id)
                assert actual_solve is not None
                self.actual_result = actual_solve.result.to_dict()
                self.actual_exec_meta = deepcopy(actual_solve.execution_metadata)
                self.actual_solve_model_version = actual_solve.model_version
                self.modelled_classes = list(actual_solve.result.modelled_constraint_classes)
                self.unmodelled_classes = list(actual_solve.result.unmodelled_constraint_classes)
                self.scenario["correlation_id"] = scenario.correlation_id
                self.scenario["model_version"] = scenario.model_version
                self.scenario["feature_version"] = scenario.feature_version
                self.scenario["solver_version"] = scenario.solver_version
                self.scenario["solve"]["model_version"] = actual_solve.model_version
                self.scenario["solve"]["problem_hash"] = actual_solve.problem_hash
                self.scenario["solve"]["result"] = deepcopy(self.actual_result)
                self.scenario["solve"]["execution_metadata"] = deepcopy(self.actual_exec_meta)
                self.scenario["approval_disclosure_readiness"] = service.inspect_approval_disclosure(scenario.scenario_id)
                assert self.scenario["approval_disclosure_readiness"]["ready"] is True
                self.observed_times: list[str] = []

            def request(self, method: str, path: str, **kwargs: Any) -> Resp:
                response = super().request(method, path, **kwargs)
                if method == "POST" and path.endswith("/netplan/solve") and response.status == 200:
                    self.scenario["solve"]["model_version"] = self.actual_solve_model_version
                    self.scenario["solve"]["result"] = deepcopy(self.actual_result)
                    self.scenario["solve"]["execution_metadata"] = deepcopy(self.actual_exec_meta)
                    for target_store in (self.rebalance, response.payload.get("store", {})):
                        if isinstance(target_store.get("netPlanJob"), dict):
                            target_store["netPlanJob"]["status"] = self.actual_result["solver_status"]
                            target_store["netPlanJob"]["modelVersion"] = scenario.model_version
                            target_store["netPlanJob"]["featureVersion"] = scenario.feature_version
                            target_store["netPlanJob"]["solverVersion"] = self.actual_result[
                                "solver_version"
                            ]
                        for row in target_store.get("netPlanScenarios", []):
                            row["solverStatus"] = self.actual_result["solver_status"]
                            row["solverVersion"] = self.actual_result["solver_version"]
                            row["isInfeasible"] = self.actual_result["infeasible"]
                            row["modelledConstraintClasses"] = list(self.modelled_classes)
                            row["unmodelledConstraintClasses"] = list(self.unmodelled_classes)
                    if isinstance(response.payload.get("auditEvent"), dict):
                        meta = response.payload["auditEvent"].get("metadata")
                        if isinstance(meta, dict):
                            meta["solverStatus"] = self.actual_result["solver_status"]
                            meta["solverVersion"] = self.actual_result["solver_version"]
                if method == "GET" and path == f"/api/v1/netplan/scenarios/{scenario.scenario_id}" and response.status == 200:
                    # Consecutive actual GET producer calls must change checked_at,
                    # not business identity. BFF/auth/solve shell is still OFFLINE.
                    detail = _scenario_detail(service, scenario.scenario_id, repo.get_scenario(scenario.scenario_id).to_dict())
                    proof = detail["approval_disclosure_readiness"]
                    self.observed_times.append(proof["checked_at"])
                    self.scenario["approval_disclosure_readiness"] = proof
                    response.payload["approval_disclosure_readiness"] = proof
                if method == "POST" and path.endswith("/decide") and response.status == 200:
                    body = NetPlanDecisionPayload.model_validate(kwargs["body"])
                    request = Request({"type": "http", "method": "POST", "path": path, "headers": []})
                    request.state.correlation_id = kwargs["headers"]["x-correlation-id"]
                    # Execute the actual route's producer, actual NetPlanService and
                    # ApprovalRecord.to_dict, never a fabricated scenario response.
                    payload = _run(
                        lambda: service.decide(scenario.scenario_id, actor_id=body.actor_id,
                                               reason=body.reason, decision=body.decision,
                                               approval_receipt_id=body.approval_receipt_id,
                                               decided_at=helpers.MOMENT),
                        audit, request, "netplan.approved.v1", body.actor_id, body.decision,
                        f"netplan/scenarios/{scenario.scenario_id}/decide", scenario.scenario_id,
                    )
                    assert "approval_id" in payload and "approvals" not in payload
                    for event in reversed(self.audit):
                        if (
                            event.get("event_type") == "netplan.approved"
                            and event.get("correlation_id") == kwargs["headers"]["x-correlation-id"]
                        ):
                            event["event_id"] = payload["audit_event_id"]
                            break
                    self.scenario["approvals"] = [item.to_dict() for item in repo.list_approvals(scenario.scenario_id)]
                    actual_history = repo.get_scenario(scenario.scenario_id).to_dict()["status_history"]
                    self.scenario["status_history"][-1] = actual_history[-1]
                    return Resp(200, payload)
                return response

        scope = scope_document()
        scope["journeys"]["expansion"]["approval_ref"] = helpers.RECEIPT_ID
        receipt, web, _ = run(web=RealApprovalProducerWeb(), scope=scope, selection=["expansion"])
        result = receipt["journeys"]["expansion"]
        assert result["status"] == "PASSED"
        actual = repo.list_approvals(scenario.scenario_id)
        assert len(actual) == 1
        assert result["captured"]["approval_id"] == actual[0].approval_id
        assert result["after"]["state"]["approvals"][0] == actual[0].to_dict()
        assert (
            result["captured"]["solve_solver_version"]
            == result["captured"]["solve_authoritative_contract_version"]
            == result["after"]["state"]["solve.result.solver_version"]
            == web.actual_result["solver_version"]
            == NETPLAN_PRODUCTION_SOLVER_VERSION
        )
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["expansion"], result) == []
        assert len(web.observed_times) >= 3 and len(set(web.observed_times)) == len(web.observed_times)
        assert result["negative_probes"]["wrong_role_denied"] is True
        for stage in ("before", "after"):
            assert "checked_at" not in result[stage]["state"]["approval_disclosure_readiness"]
            assert result["captured"][f"disclosure_checked_at_{stage}"] in web.observed_times
    finally:
        if engine is not None:
            engine.close()


def _build_offline_canonical_governance_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    foreign_distinct_period_and_version: bool = False,
) -> dict[str, Any]:
    """Build real offline canonical SQLite + LocalWORM Governance & Audit Export app."""
    from datetime import UTC, datetime, timedelta

    from fastapi import Depends, FastAPI, Request
    from fastapi.testclient import TestClient

    from apps.api.app.routes.audit import create_audit_router
    from apps.api.app.routes.operator_modules.governance import create_governance_sub_router
    from apps.api.oday_api.security.dependencies import (
        build_engine,
        require_operator_permission,
        require_permission,
    )
    from modules.listing.domain.models import CandidateSiteDraft, ListingDedupKey
    from modules.opsboard.application.governance import GovernanceService
    from modules.opsboard.application.network_listings import NetworkListingService
    from modules.opsboard.application.network_reviews import NetworkReviewService
    from modules.opsboard.audit.application.evidence_general_admission import (
        GeneralSiteScoreEvidenceAdmission,
    )
    from modules.opsboard.audit.application.evidence_general_retention import (
        GeneralSiteScoreRetainedExport,
    )
    from modules.opsboard.audit.application.sitescore_evidence import (
        SiteScoreCanonicalEvidenceResolver,
        SiteScoreEvidenceUnavailable,
    )
    from modules.opsboard.audit.evidence_store import DurableEvidenceBundleStore
    from modules.opsboard.auth import (
        AuthBoundaryConfig,
        AuthenticationBoundary,
        SigningKey,
        encode_compact_jwt,
    )
    from shared.audit.durable_delivery import DurableAuditDelivery
    from shared.audit.retained_delivery import RetainedEvidenceDelivery
    from shared.audit.worm import LocalAppendOnlyWormSink
    from shared.auth import Action, Principal
    from shared.domain.models import AddressLocation, CandidateSite, Listing
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.command_receipts import (
        TenantScopedCommandReceiptStore,
    )
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.job_queue import DurableJobQueue
    from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
    from shared.infrastructure.persistence.operator_network_listings import (
        DurableAssistedIntakeRepository,
    )
    from shared.infrastructure.persistence.repositories import (
        DurableApprovalRepository,
        DurableAVMRepository,
        DurableDecisionStore,
        DurableListingRepository,
        DurableNetPlanRepository,
        DurablePriceOpsRepository,
        DurableSiteScoreRepository,
    )
    from shared.workflow.sitescore import DecisionAction, SiteScoreDecisionWorkflow
    from tests.unit.test_network_canonical_review_projection import report

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    engine = SqliteEngine(tmp_path / "canonical-governance.sqlite")
    sink = LocalAppendOnlyWormSink(tmp_path / "canonical-governance-worm")
    doc_store = SqliteDocumentStore(engine)
    audit = DurableAuditLog(engine, worm_sink=sink)
    evidence_store = DurableEvidenceBundleStore(engine, worm_sink=sink)
    queue = DurableJobQueue(engine)

    def _seed_tenant_canonical_decision(
        tenant_id: str,
        suffix: str,
        *,
        shift_days: int = 0,
        extra_revision_round: bool = False,
    ) -> dict[str, Any]:
        tenant_store = TenantScopedDocumentStore(doc_store, tenant_id)
        scores = DurableSiteScoreRepository(tenant_store)
        decisions = DurableDecisionStore(tenant_store)
        approvals = DurableApprovalRepository(tenant_store)
        listings = DurableListingRepository(tenant_store)
        intake = DurableAssistedIntakeRepository(tenant_store)
        avm_repo = DurableAVMRepository(tenant_store)
        netplan_repo = DurableNetPlanRepository(tenant_store)
        priceops_repo = DurablePriceOpsRepository(tenant_store)
        workflow = SiteScoreDecisionWorkflow(
            store=decisions, audit_log=audit, approval_store=approvals
        )
        listing_rec = Listing(
            listing_id=f"off-listing-{suffix}",
            address_id=f"off-addr-{suffix}",
            tenant_id=tenant_id,
        )
        address_rec = AddressLocation(
            address_id=f"off-addr-{suffix}",
            raw_address=f"offline canonical address {suffix}",
            tenant_id=tenant_id,
        )
        listings.save_listing(
            listing_rec,
            address_rec,
            ListingDedupKey(
                f"offline-src-{suffix}",
                f"offline-prop-{suffix}",
                f"offline canonical address {suffix}",
                0,
                0,
            ),
        )
        sample_report = report(
            candidate_id=f"offline-cand-{suffix}",
            sitescore_run_id=f"offline-run-{suffix}",
            target_format_code="offline-format",
            model_version="offline-sitescore-v3",
            feature_version="offline-feature-v3",
            source_snapshot_ids=(f"offline-snapshot-{suffix}",),
            heat_zone_id=f"offline-zone-{suffix}",
        )
        candidate = CandidateSite(
            candidate_site_id=sample_report.candidate_site_id,
            listing_id=listing_rec.listing_id,
            address_id=address_rec.address_id,
            site_status="scored",
        )
        listings.save_candidate(
            CandidateSiteDraft(listing=listing_rec, address=address_rec, candidate_site=candidate)
        )
        candidate_svc = NetworkListingService(
            listing_repository=listings,
            intake_repository=intake,
            seed_fixtures=False,
            tenant_id=tenant_id,
        )
        candidate_svc._review_decision_repository = decisions
        review_owner = NetworkReviewService(
            seed_fixtures=False,
            require_canonical=True,
            decision_repository=decisions,
            sitescore_repository=scores,
            decision_workflow=workflow,
            candidate_workflow_service=candidate_svc,
            audit_delivery_factory=lambda tenant: DurableAuditDelivery(engine, tenant, queue, sink),
        )
        frozen = scores.save_report(sample_report)
        from shared.audit import events as _audit_events_mod
        from shared.workflow import sitescore as _wf_mod

        class _ShiftedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                base = datetime.now(tz) if tz is not None else datetime.now(UTC)
                return base + timedelta(days=shift_days)

        with monkeypatch.context() as clock_patch:
            if shift_days:
                clock_patch.setattr(_wf_mod, "datetime", _ShiftedDateTime)
                clock_patch.setattr(_audit_events_mod, "datetime", _ShiftedDateTime)
            opened = workflow.open_decision(
                frozen,
                created_by=f"offline-maker-{suffix}",
                tenant_id=tenant_id,
                correlation_id=f"offline-open-cid-{suffix}",
                verified_creator=True,
            )
            workflow.submit_for_review(
                opened.decision_id,
                submitted_by=f"offline-maker-{suffix}",
                correlation_id=f"offline-submit-cid-{suffix}",
                submission_summary=f"Offline canonical review submission {suffix}",
                verified_submitter=True,
            )
            if extra_revision_round:
                workflow.decide(
                    opened.decision_id,
                    action=DecisionAction.REQUEST_REVISION,
                    actor=f"offline-reviewer-{suffix}",
                    reason=f"Offline revision round {suffix}",
                    correlation_id=f"offline-revise-cid-{suffix}",
                    network_action="RETURN",
                    required_data=("offline-supporting-evidence",),
                    actor_role_id="siteReviewer",
                )
                workflow.submit_for_review(
                    opened.decision_id,
                    submitted_by=f"offline-maker-{suffix}",
                    correlation_id=f"offline-resubmit-cid-{suffix}",
                    submission_summary=f"Offline resubmission {suffix}",
                    verified_submitter=True,
                )
            outcome = workflow.decide(
                opened.decision_id,
                action=DecisionAction.REJECT,
                actor=f"offline-reviewer-{suffix}",
                reason=f"Offline canonical decision for audit evidence export proof {suffix}",
                correlation_id=f"offline-decide-cid-{suffix}",
                network_action="REJECT",
                actor_role_id="siteReviewer",
            )
        source = SiteScoreCanonicalEvidenceResolver(
            decisions=decisions,
            reports=scores,
            approvals=approvals,
            audit_log=audit,
            review_owner=review_owner,
        )
        delivery = RetainedEvidenceDelivery(
            engine=engine,
            tenant_id=tenant_id,
            queue=queue,
            evidence_store=evidence_store,
            audit_log=audit,
        )
        receipts = TenantScopedCommandReceiptStore(
            queue, "sitescore-general-export", transaction_factory=engine.transaction
        )
        export_service = GeneralSiteScoreRetainedExport(
            GeneralSiteScoreEvidenceAdmission(source), delivery, receipts
        )
        return {
            "decisions": decisions,
            "approvals": approvals,
            "avm_repo": avm_repo,
            "netplan_repo": netplan_repo,
            "priceops_repo": priceops_repo,
            "decision": outcome.decision,
            "delivery": delivery,
            "export_service": export_service,
        }

    home_ctx = _seed_tenant_canonical_decision(TENANT, "7001")
    foreign_ctx = _seed_tenant_canonical_decision(
        FOREIGN_TENANT,
        "9001",
        shift_days=-30 if foreign_distinct_period_and_version else 0,
        extra_revision_round=foreign_distinct_period_and_version,
    )
    delivery = home_ctx["delivery"]
    # Create one pending local governance approval for the decision step.
    pending_approval = {
        "id": "GOV-APR-4001",
        "module": "Store Ops",
        "title": "Pending canonical governance approval",
        "status": "pending",
        "entityRef": "ISS-1",
    }
    gov_service = GovernanceService(
        initial_state={
            "approvals": [pending_approval],
            "decisions": [],
            "auditRows": [],
            "statusBoard": [],
            "evidencePackages": [],
        },
        seed_fixtures=False,
        sitescore_decision_repository=home_ctx["decisions"],
        sitescore_approval_repository=home_ctx["approvals"],
        avm_repository=home_ctx["avm_repo"],
        netplan_repository=home_ctx["netplan_repo"],
        priceops_repository=home_ctx["priceops_repo"],
        tenant_id=TENANT,
        require_canonical=True,
        canonical_evidence_export_provider=lambda: home_ctx["export_service"],
    )
    foreign_gov_service = GovernanceService(
        initial_state={
            "approvals": [],
            "decisions": [],
            "auditRows": [],
            "statusBoard": [],
            "evidencePackages": [],
        },
        seed_fixtures=False,
        sitescore_decision_repository=foreign_ctx["decisions"],
        sitescore_approval_repository=foreign_ctx["approvals"],
        avm_repository=foreign_ctx["avm_repo"],
        netplan_repository=foreign_ctx["netplan_repo"],
        priceops_repository=foreign_ctx["priceops_repo"],
        tenant_id=FOREIGN_TENANT,
        require_canonical=True,
        canonical_evidence_export_provider=lambda: foreign_ctx["export_service"],
    )
    gov_services = {
        TENANT: gov_service,
        FOREIGN_TENANT: foreign_gov_service,
    }

    def _gov_service_for_request(request: Request) -> GovernanceService:
        principal = getattr(request.state, "operator_principal", None)
        tenant = getattr(principal, "tenant_id", TENANT)
        selected = gov_services.get(tenant)
        if selected is None:
            raise SiteScoreEvidenceUnavailable("CANONICAL_EVIDENCE_INPUT_REQUIRED:unknown_tenant")
        return selected
    export_services = {
        TENANT: home_ctx["export_service"],
        FOREIGN_TENANT: foreign_ctx["export_service"],
    }

    def _service_for_tenant(tenant: str) -> GeneralSiteScoreRetainedExport:
        selected = export_services.get(tenant)
        if selected is None:
            raise SiteScoreEvidenceUnavailable("CANONICAL_EVIDENCE_INPUT_REQUIRED:unknown_tenant")
        return selected

    key = SigningKey(kid="offline-gov", algorithm="HS256", secret=b"offline-canonical-gov-test-key")
    principal_mappings = {
        account_id(name): {"roles": sorted(roles), "scope": {"tenant_id": TENANT}}
        for name, roles in ACCOUNTS.items()
    }
    for exp_name in ("governance.auditor", "governance.compliance"):
        if account_id(exp_name) in principal_mappings:
            principal_mappings[account_id(exp_name)]["scope"]["clearance"] = "HIGHLY_RESTRICTED"
    principal_mappings[account_id("foreign.auditor")] = {
        "roles": ["auditor", "site_reviewer"],
        "scope": {"tenant_id": FOREIGN_TENANT, "clearance": "HIGHLY_RESTRICTED"},
    }
    boundary = AuthenticationBoundary(
        AuthBoundaryConfig(
            issuer="https://offline-gov.invalid",
            audiences=frozenset({"offline-gov-api"}),
            signing_keys={key.kid: key},
            principal_mappings=principal_mappings,
        )
    )
    now = datetime.now(UTC)

    def token_for(actor: str) -> str:
        return encode_compact_jwt(
            {
                "sub": account_id(actor),
                "iss": "https://offline-gov.invalid",
                "aud": "offline-gov-api",
                "iat": now.timestamp(),
                "exp": (now + timedelta(minutes=10)).timestamp(),
            },
            key,
        )

    app = FastAPI()

    @app.middleware("http")
    async def offline_correlation(request: Request, call_next: Any) -> Any:
        request.state.correlation_id = request.headers.get("x-correlation-id", "offline")
        return await call_next(request)

    authz_engine = build_engine(audit_log=audit)
    app.include_router(
        create_audit_router(
            audit_log=audit,
            evidence_store=evidence_store,
            boundary=boundary,
            canonical_service_for_tenant=_service_for_tenant,
        ),
        prefix="/api/v1",
    )

    audit_view_principal = Depends(
        require_permission("audit", Action.VIEW, engine=authz_engine, boundary=boundary)
    )

    @app.get("/api/v1/audit/events")
    def list_audit_events(
        correlation_id: str | None = None,
        principal: Principal = audit_view_principal,
    ) -> dict[str, Any]:
        return {
            "events": [
                event.to_dict()
                for event in audit.list_events(
                    tenant_id=principal.tenant_id, correlation_id=correlation_id
                )
            ]
        }

    app.include_router(
        create_governance_sub_router(
            gov_service,
            require_view_permission_fn=require_operator_permission(
                boundary=boundary, engine=authz_engine
            ),
            require_decision_permission_fn=require_operator_permission(
                "intervention", Action.APPROVE, boundary=boundary, engine=authz_engine
            ),
            require_export_permission_fn=require_operator_permission(
                "audit", Action.EXPORT, boundary=boundary, engine=authz_engine
            ),
            service_resolver=_gov_service_for_request,
            read_service_resolver=_gov_service_for_request,
        ),
        prefix="/api/v1/operator",
    )
    return {
        "app": app,
        "client": TestClient(app, raise_server_exceptions=False),
        "engine": engine,
        "gov_service": gov_service,
        "delivery": delivery,
        "foreign_delivery": foreign_ctx["delivery"],
        "foreign_export_service": foreign_ctx["export_service"],
        "audit": audit,
        "evidence_store": evidence_store,
        "queue": queue,
        "sink": sink,
        "decision": home_ctx["decision"],
        "foreign_decision": foreign_ctx["decision"],
        "pending_approval": pending_approval,
        "token_for": token_for,
        "boundary": boundary,
    }


@pytest.mark.parametrize(
    "action,reason",
    [
        ("approve", "Offline scoped approval"),
        ("return", "Offline scoped return justification"),
        ("reject", "Offline scoped reject justification"),
    ],
)
@pytest.mark.parametrize(
    "exporter_account",
    ["governance.auditor", "governance.compliance"],
)
def test_runner_matches_actual_canonical_governance_decision_and_audit_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    reason: str,
    exporter_account: str,
) -> None:
    from datetime import UTC, timedelta, timezone

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        client = env_parts["client"]
        gov_service = env_parts["gov_service"]
        delivery = env_parts["delivery"]
        decision_obj = env_parts["decision"]
        foreign_decision_obj = env_parts["foreign_decision"]
        pending_approval = env_parts["pending_approval"]
        token_for = env_parts["token_for"]
        decided_at = decision_obj.history[-1].at
        tz_plus8 = timezone(timedelta(hours=8))
        from_time = (decided_at - timedelta(days=2)).astimezone(tz_plus8).isoformat()
        to_time = (decided_at + timedelta(days=2)).astimezone(tz_plus8).isoformat()
        expected_from_utc = (decided_at - timedelta(days=2)).astimezone(UTC).isoformat()
        expected_to_utc = (decided_at + timedelta(days=2)).astimezone(UTC).isoformat()

        # Both tenants' canonical SiteScore decisions are persisted and readable by their own exporters.
        home_sources = client.get(
            "/api/v1/audit/evidence/sources",
            headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
        )
        foreign_sources = client.get(
            "/api/v1/audit/evidence/sources",
            headers={"authorization": f"Bearer {token_for('foreign.auditor')}"},
        )
        assert home_sources.status_code == 200
        assert foreign_sources.status_code == 200
        home_ids = {row["decision_id"] for row in home_sources.json()["sources"]}
        foreign_ids = {row["decision_id"] for row in foreign_sources.json()["sources"]}
        assert home_ids == {decision_obj.decision_id}
        assert foreign_ids == {foreign_decision_obj.decision_id}
        assert decision_obj.decision_id != foreign_decision_obj.decision_id

        class RealCanonicalGovernanceWeb(BusinessWeb):
            def __init__(self) -> None:
                super().__init__()
                self.governance = gov_service.snapshot()
                self.decision_legacy_export_status: int | None = None
                self.decision_canonical_export_status: int | None = None
                self.foreign_canonical_export_status: int | None = None

            def request(self, method: str, path: str, **kwargs: Any) -> Resp:
                bare = urllib.parse.urlsplit(path).path
                if (
                    bare.startswith("/api/v1/operator/governance/")
                    or bare.startswith("/api/v1/audit/evidence/")
                    or bare == "/api/v1/audit/events"
                ):
                    headers = {
                        str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
                    }
                    cookie = headers.get("cookie", "")
                    actor = (
                        cookie.split("odp_session=sess-", 1)[1]
                        if "odp_session=sess-" in cookie
                        else ""
                    )
                    if actor:
                        req_headers = {
                            "authorization": f"Bearer {token_for(actor)}",
                            "x-correlation-id": headers.get("x-correlation-id", "offline"),
                        }
                        if headers.get("x-operator-role"):
                            req_headers["x-operator-role"] = headers["x-operator-role"]
                        if headers.get("idempotency-key"):
                            req_headers["idempotency-key"] = headers["idempotency-key"]
                        real = client.request(
                            method,
                            path,
                            json=kwargs.get("body") if method == "POST" else None,
                            headers=req_headers,
                        )
                        if (
                            method == "POST"
                            and bare.endswith("/operator/governance/evidence-package")
                            and actor == "governance.lead"
                        ):
                            self.decision_legacy_export_status = real.status_code
                        if (
                            method == "POST"
                            and bare == "/api/v1/audit/evidence/export"
                            and actor == "governance.lead"
                        ):
                            self.decision_canonical_export_status = real.status_code
                        if (
                            method == "POST"
                            and bare == "/api/v1/operator/governance/evidence-package"
                            and actor == exporter_account
                            and (kwargs.get("body") or {}).get("decisionId")
                            == foreign_decision_obj.decision_id
                        ):
                            self.foreign_canonical_export_status = real.status_code
                        try:
                            resp_payload = real.json()
                        except Exception:
                            resp_payload = {"detail": real.text}
                        return Resp(real.status_code, resp_payload)
                return super().request(method, path, **kwargs)

        scope = scope_document()
        entry = scope["journeys"]["governance"]
        entry["actors"]["exporter"] = exporter_account
        entry["account_ids"]["exporter"] = account_id(exporter_account)
        entry["records"]["approval_id"] = pending_approval["id"]
        entry["records"]["evidence_decision_id"] = decision_obj.decision_id
        entry["foreign_records"]["evidence_decision_id"] = foreign_decision_obj.decision_id
        entry["writes"]["decision"] = {
            "action": action,
            "body": {"action": action, "reason": reason},
        }
        entry["writes"]["export_evidence_package"] = {
            "action": "export",
            "body": {
                "dateFrom": from_time,
                "dateTo": to_time,
                "modules": ["SiteScore"],
                "contents": ["Decision Log", "Audit Trail"],
                "format": "json",
                "decisionId": decision_obj.decision_id,
                "expectedDecisionVersion": decision_obj.version,
                "reason": "Offline canonical governance audit export",
            },
        }
        env = credential_env()
        exp_prefix = bj.JOURNEYS_BY_ID["governance"].env_prefix("exporter")
        env[f"{exp_prefix}_USERNAME"] = exporter_account
        env[f"{exp_prefix}_PASSWORD"] = password_for(exporter_account)
        web = RealCanonicalGovernanceWeb()
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        result = receipt["journeys"]["governance"]
        assert web.decision_legacy_export_status == 403
        assert web.decision_canonical_export_status == 403
        assert web.foreign_canonical_export_status == 404
        assert result["status"] == "PASSED", result["first_failure"]
        assert result["negative_probes"]["decision_role_export_denied"] is True
        assert result["negative_probes"]["cross_tenant_export_denied"] is True
        refusal_corrs = {
            key: result["correlation_ids"][key]
            for key in (
                "decision_role_export_denied_canonical",
                "decision_role_export_denied_legacy",
                "cross_tenant_export_denied",
            )
        }
        assert len(set(refusal_corrs.values())) == 3
        home_events = delivery.audit_log.list_events(tenant_id=TENANT)
        foreign_events = delivery.audit_log.list_events(tenant_id=FOREIGN_TENANT)
        for key, corr in refusal_corrs.items():
            matched = [e for e in home_events if e.correlation_id == corr]
            assert not any(e.event_type == "audit.evidence_export.v1" for e in matched), (key, matched)
            expected_outcome = "allow" if key == "cross_tenant_export_denied" else "deny"
            expected_actor = (
                entry["account_ids"]["exporter"]
                if key == "cross_tenant_export_denied"
                else entry["account_ids"]["primary"]
            )
            assert any(
                e.event_type == "security.authorization"
                and e.outcome == expected_outcome
                and e.actor == expected_actor
                and e.action == "export"
                and e.resource == "audit"
                for e in matched
            ), (key, matched)
        assert not any(e.event_type == "audit.evidence_export.v1" for e in foreign_events)
        foreign_exports = client.get(
            "/api/v1/audit/evidence/exports",
            headers={"authorization": f"Bearer {token_for('foreign.auditor')}"},
        )
        assert foreign_exports.status_code == 200
        assert foreign_exports.json()["exports"] == []
        all_retained = list(delivery.evidence_store.list_all())
        assert len(all_retained) == 1
        actual = gov_service.snapshot()
        row = next(
            item for item in actual["decisions"] if item["id"] == result["captured"]["decision_id"]
        )
        assert row["actor"] == entry["account_ids"]["primary"]
        assert row["approvalId"] == pending_approval["id"]
        assert (
            row["finalDecision"]
            == {"approve": "Approved", "return": "Returned", "reject": "Rejected"}[action]
        )
        assert row["reason"] == reason
        assert any(
            item["id"] == result["captured"]["governance_audit_id"] for item in actual["auditRows"]
        )
        export_id = result["captured"]["evidence_export_id"]
        retained = delivery.evidence_store.get(export_id)
        assert retained is not None
        assert retained.requested_by == entry["account_ids"]["exporter"]
        assert retained.program_id == decision_obj.decision_id
        assert retained.period_start.isoformat() == expected_from_utc
        assert retained.period_end.isoformat() == expected_to_utc
        op_packages = client.get(
            "/api/v1/operator/governance/evidence-packages",
            headers={"authorization": f"Bearer {token_for(exporter_account)}"},
        )
        assert op_packages.status_code == 200
        assert len(op_packages.json()["items"]) == 1
        assert op_packages.json()["items"][0]["id"] == export_id
        assert op_packages.json()["items"][0]["range"] == f"{expected_from_utc} – {expected_to_utc}"
        export_audit = delivery.audit_log.get_event(retained.audit_event_id, tenant_id=TENANT)
        assert export_audit is not None
        assert export_audit.event_type == "audit.evidence_export.v1"
        assert export_audit.actor == entry["account_ids"]["exporter"]
        assert export_audit.resource == f"audit-evidence/{export_id}"
        assert any(
            ref["write"] == "export_evidence_package"
            and ref["event_id"] == retained.audit_event_id
            and ref["decision_id"] == decision_obj.decision_id
            for ref in result["audit_refs"]
        )
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], result) == []
    finally:
        env_parts["engine"].close()


def test_reproduce_1891_governance_export_403_and_canonical_503_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, timedelta, timezone

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        client = env_parts["client"]
        gov_service = env_parts["gov_service"]
        evidence_store = env_parts["evidence_store"]
        audit = env_parts["audit"]
        decision_obj = env_parts["decision"]
        foreign_decision_obj = env_parts["foreign_decision"]
        token_for = env_parts["token_for"]
        before_snap = gov_service.snapshot()
        before_exports = list(evidence_store.list_all())
        before_audit_count = len(audit.list_events(tenant_id=TENANT))
        decided_at = decision_obj.history[-1].at
        foreign_decided_at = foreign_decision_obj.history[-1].at
        tz_plus8 = timezone(timedelta(hours=8))
        operator_body = {
            "dateFrom": (decided_at - timedelta(days=1)).astimezone(tz_plus8).isoformat(),
            "dateTo": (decided_at + timedelta(days=1)).astimezone(tz_plus8).isoformat(),
            "modules": ["SiteScore"],
            "contents": ["Decision Log", "Audit Trail"],
            "format": "json",
            "decisionId": decision_obj.decision_id,
            "expectedDecisionVersion": decision_obj.version,
            "reason": "Offline refusal reproduction",
        }
        foreign_operator_body = {
            "dateFrom": (foreign_decided_at - timedelta(days=1)).astimezone(UTC).isoformat(),
            "dateTo": (foreign_decided_at + timedelta(days=1)).astimezone(UTC).isoformat(),
            "modules": ["SiteScore"],
            "contents": ["decision_log", "audit"],
            "format": "json",
            "decisionId": foreign_decision_obj.decision_id,
            "expectedDecisionVersion": foreign_decision_obj.version,
            "reason": "Offline cross-tenant refusal reproduction",
        }
        canonical_body = {
            "decision_id": decision_obj.decision_id,
            "expected_decision_version": decision_obj.version,
            "sections": ["decision_log", "audit"],
            "reason": "Offline refusal reproduction",
            "from_time": (decided_at - timedelta(days=1)).astimezone(UTC).isoformat(),
            "to_time": (decided_at + timedelta(days=1)).astimezone(UTC).isoformat(),
            "format": "json",
        }
        foreign_canonical_body = {
            "decision_id": foreign_decision_obj.decision_id,
            "expected_decision_version": foreign_decision_obj.version,
            "sections": ["decision_log", "audit"],
            "reason": "Offline cross-tenant refusal reproduction",
            "from_time": (foreign_decided_at - timedelta(days=1)).astimezone(UTC).isoformat(),
            "to_time": (foreign_decided_at + timedelta(days=1)).astimezone(UTC).isoformat(),
            "format": "json",
        }
        unsupported_legacy_body = dict(bj.UNSUPPORTED_LEGACY_GOVERNANCE_EXPORT_BODY)

        # Confirm the foreign-tenant decision is real and readable by its own exporter.
        foreign_sources = client.get(
            "/api/v1/audit/evidence/sources",
            headers={"authorization": f"Bearer {token_for('foreign.auditor')}"},
        )
        assert foreign_sources.status_code == 200
        assert {row["decision_id"] for row in foreign_sources.json()["sources"]} == {
            foreign_decision_obj.decision_id
        }

        # 1. Decision roles get 403 on BOTH formal operator and direct audit export routes.
        for actor, op_role in (("governance.lead", "ops-lead"), ("network.planner", "ops-lead")):
            headers = {
                "authorization": f"Bearer {token_for(actor)}",
                "x-operator-role": op_role,
                "x-correlation-id": f"corr-denied-operator-{actor}",
                "idempotency-key": f"idem-denied-operator-{actor}",
            }
            operator_resp = client.post(
                "/api/v1/operator/governance/evidence-package", json=operator_body, headers=headers
            )
            canonical_resp = client.post(
                "/api/v1/audit/evidence/export", json=canonical_body, headers=headers
            )
            assert operator_resp.status_code == 403, (
                actor,
                operator_resp.status_code,
                operator_resp.text,
            )
            assert canonical_resp.status_code == 403, (
                actor,
                canonical_resp.status_code,
                canonical_resp.text,
            )

        # 2. Authorized auditor STILL gets 503 on unsupported legacy PDF/Govern payload.
        auditor_legacy = client.post(
            "/api/v1/operator/governance/evidence-package",
            json=unsupported_legacy_body,
            headers={
                "authorization": f"Bearer {token_for('governance.auditor')}",
                "x-operator-role": "pm-audit",
                "x-correlation-id": "corr-auditor-legacy-503",
                "idempotency-key": "idem-auditor-legacy-503",
            },
        )
        assert auditor_legacy.status_code == 503
        assert "CANONICAL_EVIDENCE_EXPORT_REQUIRED" in auditor_legacy.text

        # 3. Bare auditor / compliance_officer (missing sitescore:VIEW) are denied on BOTH routes.
        for bare_actor in ("governance.bare_auditor", "governance.bare_compliance"):
            bare_headers = {
                "authorization": f"Bearer {token_for(bare_actor)}",
                "x-correlation-id": f"corr-bare-{bare_actor}",
                "idempotency-key": f"idem-bare-{bare_actor}",
            }
            bare_op_resp = client.post(
                "/api/v1/operator/governance/evidence-package",
                json=operator_body,
                headers=bare_headers,
            )
            bare_audit_resp = client.post(
                "/api/v1/audit/evidence/export",
                json=canonical_body,
                headers=bare_headers,
            )
            bare_ledger_resp = client.get(
                "/api/v1/audit/evidence/ledger",
                headers=bare_headers,
            )
            assert bare_op_resp.status_code in {403, 404}, (
                bare_actor,
                bare_op_resp.status_code,
                bare_op_resp.text,
            )
            assert bare_audit_resp.status_code == 404, (
                bare_actor,
                bare_audit_resp.status_code,
                bare_audit_resp.text,
            )
            assert bare_ledger_resp.status_code == 404, (
                bare_actor,
                bare_ledger_resp.status_code,
                bare_ledger_resp.text,
            )

        # 4. Authorized home-tenant auditor is denied (404) on the real persisted foreign decision on BOTH routes.
        cross_op_resp = client.post(
            "/api/v1/operator/governance/evidence-package",
            json=foreign_operator_body,
            headers={
                "authorization": f"Bearer {token_for('governance.auditor')}",
                "x-correlation-id": "corr-home-auditor-foreign-op-404",
                "idempotency-key": "idem-home-auditor-foreign-op-404",
            },
        )
        cross_resp = client.post(
            "/api/v1/audit/evidence/export",
            json=foreign_canonical_body,
            headers={
                "authorization": f"Bearer {token_for('governance.auditor')}",
                "x-correlation-id": "corr-home-auditor-foreign-404",
                "idempotency-key": "idem-home-auditor-foreign-404",
            },
        )
        assert cross_op_resp.status_code == 404, (cross_op_resp.status_code, cross_op_resp.text)
        assert cross_resp.status_code == 404, (cross_resp.status_code, cross_resp.text)

        # Zero side effects across all refusal probes in both tenants.
        assert gov_service.snapshot()["evidencePackages"] == before_snap["evidencePackages"]
        assert gov_service.snapshot()["auditRows"] == before_snap["auditRows"]
        assert list(evidence_store.list_all()) == before_exports
        for tenant in (TENANT, FOREIGN_TENANT):
            export_events = [
                e
                for e in audit.list_events(tenant_id=tenant)
                if e.event_type == "audit.evidence_export.v1"
            ]
            assert export_events == [], (tenant, export_events)
        assert len(audit.list_events(tenant_id=TENANT)) >= before_audit_count

        # 5. Direct /api/v1/audit/evidence/export regression remains valid (HTTP 201)
        # alongside formal POST /api/v1/operator/governance/evidence-package (HTTP 200).
        op_ok = client.post(
            "/api/v1/operator/governance/evidence-package",
            json=operator_body,
            headers={
                "authorization": f"Bearer {token_for('governance.auditor')}",
                "x-correlation-id": "corr-auditor-op-ok",
                "idempotency-key": "idem-auditor-op-ok",
            },
        )
        assert op_ok.status_code == 200, op_ok.text
        audit_ok = client.post(
            "/api/v1/audit/evidence/export",
            json=canonical_body,
            headers={
                "authorization": f"Bearer {token_for('governance.compliance')}",
                "x-correlation-id": "corr-compliance-audit-ok",
                "idempotency-key": "idem-compliance-audit-ok",
            },
        )
        assert audit_ok.status_code == 201, audit_ok.text
        assert audit_ok.json()["export_id"] != op_ok.json()["export"]["export_id"]
    finally:
        env_parts["engine"].close()


def _make_canonical_real_web(
    env_parts: dict[str, Any],
    *,
    action: str = "approve",
    reason: str = "Offline scoped approval",
    exporter_account: str = "governance.auditor",
    extra_hook: Callable[[str, str, dict[str, Any], dict[str, str], Any], Any] | None = None,
) -> tuple[Any, dict[str, Any], dict[str, str]]:
    from datetime import UTC, timedelta

    client = env_parts["client"]
    gov_service = env_parts["gov_service"]
    decision_obj = env_parts["decision"]
    foreign_decision_obj = env_parts["foreign_decision"]
    pending_approval = env_parts["pending_approval"]
    token_for = env_parts["token_for"]
    decided_at = decision_obj.history[-1].at
    from_time = (decided_at - timedelta(days=2)).astimezone(UTC).isoformat()
    to_time = (decided_at + timedelta(days=2)).astimezone(UTC).isoformat()

    class RealCanonicalWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self.governance = gov_service.snapshot()

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            if (
                bare.startswith("/api/v1/operator/governance/")
                or bare.startswith("/api/v1/audit/evidence/")
                or bare == "/api/v1/audit/events"
            ):
                headers = {
                    str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
                }
                cookie = headers.get("cookie", "")
                actor = (
                    cookie.split("odp_session=sess-", 1)[1]
                    if "odp_session=sess-" in cookie
                    else ""
                )
                if actor:
                    req_headers = {
                        "authorization": f"Bearer {token_for(actor)}",
                        "x-correlation-id": headers.get("x-correlation-id", "offline"),
                    }
                    if headers.get("x-operator-role"):
                        req_headers["x-operator-role"] = headers["x-operator-role"]
                    if headers.get("idempotency-key"):
                        req_headers["idempotency-key"] = headers["idempotency-key"]
                    real = client.request(
                        method,
                        path,
                        json=kwargs.get("body") if method == "POST" else None,
                        headers=req_headers,
                    )
                    if extra_hook is not None:
                        override = extra_hook(method, path, kwargs.get("body") or {}, req_headers, real)
                        if override is not None:
                            return override
                    try:
                        resp_payload = real.json()
                    except Exception:
                        resp_payload = {"detail": real.text}
                    return Resp(real.status_code, resp_payload)
            return super().request(method, path, **kwargs)

    scope = scope_document()
    entry = scope["journeys"]["governance"]
    entry["actors"]["exporter"] = exporter_account
    entry["account_ids"]["exporter"] = account_id(exporter_account)
    entry["actors"]["foreign_exporter"] = "foreign.auditor"
    entry["account_ids"]["foreign_exporter"] = account_id("foreign.auditor")
    entry["records"]["approval_id"] = pending_approval["id"]
    entry["records"]["evidence_decision_id"] = decision_obj.decision_id
    entry["foreign_records"]["evidence_decision_id"] = foreign_decision_obj.decision_id
    entry["writes"]["decision"] = {"action": action, "body": {"action": action, "reason": reason}}
    entry["writes"]["export_evidence_package"] = {
        "action": "export",
        "body": {
            "dateFrom": from_time,
            "dateTo": to_time,
            "modules": ["SiteScore"],
            "contents": ["Decision Log", "Audit Trail"],
            "format": "json",
            "decisionId": decision_obj.decision_id,
            "expectedDecisionVersion": decision_obj.version,
            "reason": "Offline canonical governance audit export",
        },
    }
    env = credential_env()
    exp_prefix = bj.JOURNEYS_BY_ID["governance"].env_prefix("exporter")
    env[f"{exp_prefix}_USERNAME"] = exporter_account
    env[f"{exp_prefix}_PASSWORD"] = password_for(exporter_account)
    return RealCanonicalWeb(), scope, env


def _persist_raw_retained_export(
    evidence_store: Any,
    *,
    export_id: str,
    decision_id: str,
    tenant_id: str,
    requested_by: str,
    correlation_id: str,
    audit_event_id: str = "",
) -> Any:
    from datetime import UTC, datetime, timedelta

    from shared.audit.integrity import sha256_hex
    from shared.audit.persistence import RetainedEvidence

    now = datetime.now(UTC)
    checksum = sha256_hex({"export_id": export_id, "tenant_id": tenant_id})
    return evidence_store.save(
        RetainedEvidence(
            export_id=export_id,
            program_id=decision_id,
            purpose="injected canonical offline retained side effect",
            requested_by=requested_by,
            audit_event_id=audit_event_id,
            bundle_checksum=checksum,
            data_classification="confidential",
            sensitive=False,
            export_scope="decision_log",
            retention_class="confidential_5y",
            retain_until=now + timedelta(days=365),
            generated_at=now,
            period_start=now - timedelta(days=1),
            period_end=now,
            correlation_id=correlation_id,
            bundle={
                "identity_boundary": {"tenant_id": tenant_id, "subject_id": requested_by},
                "bundle_checksum": checksum,
            },
        )
    )


@pytest.mark.parametrize(
    "probe,corr_mode",
    [
        ("canonical_403", "same_corr"),
        ("canonical_403", "unrelated_corr"),
        ("legacy_403", "same_corr"),
        ("cross_404", "same_corr"),
    ],
)
def test_canonical_offline_invisible_retained_export_fails_refusal_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: str,
    corr_mode: str,
) -> None:
    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        evidence_store = env_parts["evidence_store"]
        decision_obj = env_parts["decision"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        injected = False

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal injected
            bare = urllib.parse.urlsplit(path).path
            should_inject = (
                (
                    probe == "canonical_403"
                    and method == "POST"
                    and bare == "/api/v1/audit/evidence/export"
                    and real.status_code == 403
                )
                or (
                    probe == "legacy_403"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 403
                )
                or (
                    probe == "cross_404"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 404
                    and body.get("decisionId") == env_parts["foreign_decision"].decision_id
                )
            )
            if should_inject and not injected:
                injected = True
                corr = (
                    headers["x-correlation-id"]
                    if corr_mode == "same_corr"
                    else "corr-invisible-unrelated"
                )
                _persist_raw_retained_export(
                    evidence_store,
                    export_id=f"evd-invisible-{probe}-{corr_mode}",
                    decision_id=decision_obj.decision_id,
                    tenant_id=TENANT,
                    requested_by=account_id("governance.lead"),
                    correlation_id=corr,
                )
                # Confirm the injected retained export is genuinely invisible to history().
                for actor in ("governance.lead", "governance.auditor"):
                    hist = client.get(
                        "/api/v1/audit/evidence/exports",
                        headers={"authorization": f"Bearer {token_for(actor)}"},
                    )
                    if hist.status_code == 200:
                        assert hist.json()["exports"] == []
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert injected is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (probe, corr_mode, entry["first_failure"])
        if probe == "cross_404":
            assert blockers(receipt, "governance") == {
                "negative:cross_tenant_export_denied": "tenant-isolation"
            }
        else:
            assert blockers(receipt, "governance") == {
                "negative:decision_role_export_denied": "authorization"
            }
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize(
    "side_effect",
    [
        "foreign_retained_same_corr",
        "foreign_retained_unrelated_corr",
        "foreign_export_audit_event",
    ],
)
def test_canonical_offline_foreign_tenant_side_effect_fails_cross_tenant_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    side_effect: str,
) -> None:
    from shared.audit import AuditEvent

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        evidence_store = env_parts["evidence_store"]
        audit = env_parts["audit"]
        foreign_decision_obj = env_parts["foreign_decision"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        injected = False

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal injected
            bare = urllib.parse.urlsplit(path).path
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and real.status_code == 404
                and body.get("decisionId") == foreign_decision_obj.decision_id
                and not injected
            ):
                injected = True
                cross_corr = headers["x-correlation-id"]
                if side_effect in {"foreign_retained_same_corr", "foreign_retained_unrelated_corr"}:
                    _persist_raw_retained_export(
                        evidence_store,
                        export_id=f"evd-foreign-{side_effect}",
                        decision_id=foreign_decision_obj.decision_id,
                        tenant_id=FOREIGN_TENANT,
                        requested_by=account_id("foreign.auditor"),
                        correlation_id=(
                            cross_corr
                            if side_effect == "foreign_retained_same_corr"
                            else "corr-foreign-unrelated"
                        ),
                    )
                else:
                    audit.record(
                        AuditEvent(
                            event_type="audit.evidence_export.v1",
                            actor=account_id("foreign.auditor"),
                            action="export",
                            resource="audit-evidence/evd-foreign-audit-only",
                            outcome="success",
                            correlation_id=cross_corr,
                            metadata={"tenant_id": FOREIGN_TENANT},
                        )
                    )
                # Home-tenant auditor sees neither the foreign export nor foreign audit event.
                home_hist = client.get(
                    "/api/v1/audit/evidence/exports",
                    headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
                )
                assert home_hist.status_code == 200 and home_hist.json()["exports"] == []
                home_audit = client.get(
                    "/api/v1/audit/events",
                    params={"correlation_id": cross_corr},
                    headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
                )
                assert not any(
                    ev["event_type"] == "audit.evidence_export.v1"
                    for ev in home_audit.json()["events"]
                )
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert injected is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (side_effect, entry["first_failure"])
        assert blockers(receipt, "governance") == {
            "negative:cross_tenant_export_denied": "tenant-isolation"
        }
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize(
    "probe,fault",
    [
        ("decision_role", "exporter_exports_403"),
        ("decision_role", "exporter_exports_500"),
        ("decision_role", "exporter_exports_missing_key"),
        ("decision_role", "operator_packages_403"),
        ("decision_role", "operator_packages_500"),
        ("decision_role", "operator_packages_missing_key"),
        ("decision_role", "home_ledger_403"),
        ("decision_role", "home_ledger_500"),
        ("decision_role", "foreign_audit_403"),
        ("decision_role", "foreign_audit_500"),
        ("decision_role", "foreign_audit_missing_key"),
        ("decision_role", "foreign_audit_wrong_corr"),
        ("decision_role", "foreign_audit_missing_event_type"),
        ("decision_role", "foreign_audit_blank_event_type"),
        ("cross_tenant", "exporter_exports_403"),
        ("cross_tenant", "operator_packages_403"),
        ("cross_tenant", "foreign_operator_packages_403"),
        ("cross_tenant", "home_ledger_403"),
        ("cross_tenant", "foreign_ledger_403"),
        ("cross_tenant", "foreign_ledger_500"),
        ("cross_tenant", "foreign_audit_403"),
        ("cross_tenant", "foreign_audit_missing_event_type"),
        ("cross_tenant", "foreign_audit_missing_outcome"),
        ("cross_tenant", "foreign_exports_403"),
        ("cross_tenant", "foreign_sources_500"),
    ],
)
def test_canonical_offline_unreadable_history_ledger_or_foreign_evidence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: str,
    fault: str,
) -> None:
    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        token_for = env_parts["token_for"]
        foreign_auth = f"Bearer {token_for('foreign.auditor')}"
        home_auth = f"Bearer {token_for('governance.auditor')}"
        after_decision = False
        after_cross = False

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal after_decision, after_cross
            bare = urllib.parse.urlsplit(path).path
            auth = headers.get("authorization", "")
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and real.status_code == 403
            ):
                after_decision = True
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and real.status_code == 404
                and body.get("decisionId") == env_parts["foreign_decision"].decision_id
            ):
                after_cross = True
            active = (probe == "decision_role" and after_decision and not after_cross) or (
                probe == "cross_tenant" and after_cross
            )
            if not active or method != "GET":
                return None
            if fault == "exporter_exports_403" and bare == "/api/v1/audit/evidence/exports" and auth == home_auth:
                return Resp(403, {"detail": "forbidden"})
            if fault == "exporter_exports_500" and bare == "/api/v1/audit/evidence/exports" and auth == home_auth:
                return Resp(500, {"detail": "unavailable"})
            if fault == "exporter_exports_missing_key" and bare == "/api/v1/audit/evidence/exports" and auth == home_auth:
                return Resp(200, {})
            if fault == "operator_packages_403" and bare == "/api/v1/operator/governance/evidence-packages" and auth == home_auth:
                return Resp(403, {"detail": "forbidden"})
            if fault == "operator_packages_500" and bare == "/api/v1/operator/governance/evidence-packages" and auth == home_auth:
                return Resp(500, {"detail": "unavailable"})
            if fault == "operator_packages_missing_key" and bare == "/api/v1/operator/governance/evidence-packages" and auth == home_auth:
                return Resp(200, {})
            if fault == "foreign_operator_packages_403" and bare == "/api/v1/operator/governance/evidence-packages" and auth == foreign_auth:
                return Resp(403, {"detail": "forbidden"})
            if fault == "home_ledger_403" and bare == "/api/v1/audit/evidence/ledger" and auth == home_auth:
                return Resp(403, {"detail": "forbidden"})
            if fault == "home_ledger_500" and bare == "/api/v1/audit/evidence/ledger" and auth == home_auth:
                return Resp(500, {"detail": "unavailable"})
            if fault == "foreign_ledger_403" and bare == "/api/v1/audit/evidence/ledger" and auth == foreign_auth:
                return Resp(403, {"detail": "forbidden"})
            if fault == "foreign_ledger_500" and bare == "/api/v1/audit/evidence/ledger" and auth == foreign_auth:
                return Resp(500, {"detail": "unavailable"})
            if fault == "foreign_audit_403" and bare == "/api/v1/audit/events" and auth == foreign_auth:
                return Resp(403, {"detail": "forbidden"})
            if fault == "foreign_audit_500" and bare == "/api/v1/audit/events" and auth == foreign_auth:
                return Resp(500, {"detail": "unavailable"})
            if fault == "foreign_audit_missing_key" and bare == "/api/v1/audit/events" and auth == foreign_auth:
                return Resp(200, {})
            if fault == "foreign_audit_wrong_corr" and bare == "/api/v1/audit/events" and auth == foreign_auth:
                return Resp(
                    200,
                    {
                        "events": [
                            {
                                "event_id": "evt-wrong-corr",
                                "event_type": "audit.evidence_export.v1",
                                "actor": account_id("foreign.auditor"),
                                "action": "export",
                                "resource": "audit-evidence/evd-wrong-corr",
                                "outcome": "success",
                                "correlation_id": "corr-mismatched-foreign",
                                "metadata": {"tenant_id": FOREIGN_TENANT},
                            }
                        ]
                    },
                )
            if (
                fault
                in {
                    "foreign_audit_missing_event_type",
                    "foreign_audit_blank_event_type",
                    "foreign_audit_missing_outcome",
                }
                and bare == "/api/v1/audit/events"
                and auth == foreign_auth
            ):
                queried_corr = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get(
                    "correlation_id", [""]
                )[0]
                bad_event: dict[str, Any] = {
                    "event_id": "evt-malformed-foreign",
                    "actor": account_id("foreign.auditor"),
                    "action": "export",
                    "resource": "audit-evidence/evd-malformed-foreign",
                    "outcome": "success",
                    "correlation_id": queried_corr,
                    "metadata": {"tenant_id": FOREIGN_TENANT},
                }
                if fault == "foreign_audit_blank_event_type":
                    bad_event["event_type"] = "   "
                elif fault == "foreign_audit_missing_outcome":
                    bad_event["event_type"] = "audit.evidence_export.v1"
                    bad_event.pop("outcome")
                return Resp(200, {"events": [bad_event]})
            if fault == "foreign_exports_403" and bare == "/api/v1/audit/evidence/exports" and auth == foreign_auth:
                return Resp(403, {"detail": "forbidden"})
            if fault == "foreign_sources_500" and bare == "/api/v1/audit/evidence/sources" and auth == foreign_auth:
                return Resp(500, {"detail": "unavailable"})
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (probe, fault, entry["first_failure"])
        if probe == "decision_role":
            assert blockers(receipt, "governance") == {
                "negative:decision_role_export_denied": "authorization"
            }
            if fault in {
                "foreign_audit_missing_event_type",
                "foreign_audit_blank_event_type",
            }:
                for kind in ("canonical", "legacy"):
                    fa = entry["captured"]["decision_role_export_denied"][kind]["foreign_audit"]
                    assert fa["export_audit_event_count"] is None
                    assert fa["foreign_allow_event_count"] is None
        else:
            assert blockers(receipt, "governance") == {
                "negative:cross_tenant_export_denied": "tenant-isolation"
            }
            if fault in {
                "foreign_audit_missing_event_type",
                "foreign_audit_missing_outcome",
            }:
                fa = entry["captured"]["cross_tenant_export_denied"]["foreign_audit"]
                assert fa["export_audit_event_count"] is None
                assert fa["foreign_allow_event_count"] is None
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize("observer_slot", ["exporter", "foreign_exporter"])
@pytest.mark.parametrize(
    "scope_override",
    [
        {"clearance": "CONFIDENTIAL"},
        {"clearance": "RESTRICTED"},
        {"store_ids": ["not-this-candidate"]},
        {"brand_ids": ["not-this-brand"]},
        {"region_ids": ["not-this-region"]},
        {"assigned_area_ids": ["not-this-area"]},
        {"heat_zone_ids": ["not-this-zone"]},
    ],
)
def test_canonical_offline_baseline_insufficient_observer_coverage_blocks_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observer_slot: str,
    scope_override: dict[str, Any],
) -> None:
    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        boundary = env_parts["boundary"]
        target_actor = "governance.auditor" if observer_slot == "exporter" else "foreign.auditor"
        target_tenant = TENANT if observer_slot == "exporter" else FOREIGN_TENANT
        boundary._config.principal_mappings[account_id(target_actor)]["scope"] = {
            "tenant_id": target_tenant,
            "clearance": "HIGHLY_RESTRICTED",
            **scope_override,
        }
        web, scope, env = _make_canonical_real_web(env_parts)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "BLOCKED", (observer_slot, scope_override, entry["first_failure"])
        assert blockers(receipt, "governance") == {
            "read:governance_history": "scope-authorization"
        }
        assert entry["requests"]["business_writes"] == 0
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize(
    "probe,observer_side",
    [
        ("canonical_403", "home"),
        ("legacy_403", "home"),
        ("cross_404", "home"),
        ("cross_404", "foreign"),
    ],
)
@pytest.mark.parametrize(
    "mode",
    [
        "confidential_hidden_restricted",
        "candidate_restricted_hidden",
        "missing_observer_coverage",
        "full_observer_detects_restricted",
    ],
)
def test_canonical_offline_restricted_or_candidate_hidden_export_on_refusal_never_false_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: str,
    observer_side: str,
    mode: str,
) -> None:
    from datetime import UTC, datetime, timedelta

    from shared.audit.integrity import sha256_hex
    from shared.audit.persistence import RetainedEvidence

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        evidence_store = env_parts["evidence_store"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        boundary = env_parts["boundary"]
        decision_obj = (
            env_parts["decision"] if observer_side == "home" else env_parts["foreign_decision"]
        )
        target_tenant = TENANT if observer_side == "home" else FOREIGN_TENANT
        observer_actor = "governance.auditor" if observer_side == "home" else "foreign.auditor"
        observer_auth = f"Bearer {token_for(observer_actor)}"
        injected = False
        downgraded = False
        refusal_corr = ""
        export_id = f"evd-cov-{probe}-{observer_side}-{mode}"

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal injected, downgraded, refusal_corr
            bare = urllib.parse.urlsplit(path).path
            is_target_refusal = (
                (
                    probe == "canonical_403"
                    and method == "POST"
                    and bare == "/api/v1/audit/evidence/export"
                    and real.status_code == 403
                )
                or (
                    probe == "legacy_403"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 403
                )
                or (
                    probe == "cross_404"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 404
                    and body.get("decisionId") == env_parts["foreign_decision"].decision_id
                )
            )
            if is_target_refusal and not injected:
                injected = True
                refusal_corr = headers["x-correlation-id"]
                if mode != "missing_observer_coverage":
                    now = datetime.now(UTC)
                    is_restricted = mode in {
                        "confidential_hidden_restricted",
                        "full_observer_detects_restricted",
                    }
                    checksum = sha256_hex({"export_id": export_id, "corr": refusal_corr})
                    evidence_store.save(
                        RetainedEvidence(
                            export_id=export_id,
                            program_id=decision_obj.decision_id,
                            purpose="injected hidden same-tenant retained export",
                            requested_by="other.privileged.subject",
                            audit_event_id="",
                            bundle_checksum=checksum,
                            data_classification="restricted" if is_restricted else "confidential",
                            sensitive=is_restricted,
                            export_scope="decision_log",
                            retention_class="confidential_5y",
                            retain_until=now + timedelta(days=365),
                            generated_at=now,
                            period_start=now - timedelta(days=1),
                            period_end=now,
                            correlation_id=refusal_corr,
                            bundle={
                                "identity_boundary": {
                                    "tenant_id": target_tenant,
                                    "subject_id": "other.privileged.subject",
                                },
                                "bundle_checksum": checksum,
                            },
                        )
                    )
                    # Requester history and successful export audit remain zero.
                    hist = client.get(
                        "/api/v1/audit/evidence/exports",
                        headers={"authorization": observer_auth},
                    )
                    assert hist.status_code == 200 and hist.json()["exports"] == []
                    aud = client.get(
                        "/api/v1/audit/events",
                        params={"correlation_id": refusal_corr},
                        headers={"authorization": observer_auth},
                    )
                    assert aud.status_code == 200
                    assert not any(
                        ev["event_type"] == "audit.evidence_export.v1"
                        for ev in aud.json()["events"]
                    )
                if mode == "full_observer_detects_restricted":
                    ledger = client.get(
                        "/api/v1/audit/evidence/ledger",
                        params={"correlation_id": refusal_corr},
                        headers={"authorization": observer_auth},
                    )
                    assert ledger.status_code == 200
                    assert ledger.json()["observer_coverage"]["complete"] is True
                    assert ledger.json()["correlation_match_count"] == 1
                    assert ledger.json()["correlation_export_ids"] == []
                return None

            if (
                injected
                and not downgraded
                and method == "GET"
                and bare == "/api/v1/audit/evidence/ledger"
                and headers.get("authorization") == observer_auth
                and urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get(
                    "correlation_id", [""]
                )[0]
                == refusal_corr
            ):
                downgraded = True
                if mode == "missing_observer_coverage":
                    stripped = dict(real.json())
                    stripped.pop("observer_coverage", None)
                    return Resp(200, stripped)
                if mode == "confidential_hidden_restricted":
                    mapping = boundary._config.principal_mappings[account_id(observer_actor)]
                    prev_scope = dict(mapping["scope"])
                    mapping["scope"] = {"tenant_id": target_tenant, "clearance": "CONFIDENTIAL"}
                    try:
                        resp = client.get(path, headers={"authorization": observer_auth})
                    finally:
                        mapping["scope"] = prev_scope
                    assert resp.status_code == 200
                    assert resp.json()["correlation_match_count"] == 0
                    assert resp.json()["observer_coverage"]["complete"] is False
                    return Resp(resp.status_code, resp.json())
                if mode == "candidate_restricted_hidden":
                    mapping = boundary._config.principal_mappings[account_id(observer_actor)]
                    prev_scope = dict(mapping["scope"])
                    mapping["scope"] = {
                        "tenant_id": target_tenant,
                        "clearance": "HIGHLY_RESTRICTED",
                        "store_ids": ["not-this-candidate"],
                    }
                    try:
                        resp = client.get(path, headers={"authorization": observer_auth})
                    finally:
                        mapping["scope"] = prev_scope
                    assert resp.status_code == 200
                    assert resp.json()["correlation_match_count"] == 0
                    assert resp.json()["observer_coverage"]["complete"] is False
                    assert resp.json()["observer_coverage"]["candidate_scope"] == "restricted"
                    assert resp.json()["observer_coverage"]["restricted_candidate_axes"] == [
                        "store_ids"
                    ]
                    return Resp(resp.status_code, resp.json())
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert injected is True
        if mode != "full_observer_detects_restricted":
            assert downgraded is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (probe, observer_side, mode, entry["first_failure"])
        if probe == "cross_404":
            assert blockers(receipt, "governance") == {
                "negative:cross_tenant_export_denied": "tenant-isolation"
            }
            assert entry["negative_probes"]["cross_tenant_export_denied"] is False
        else:
            assert blockers(receipt, "governance") == {
                "negative:decision_role_export_denied": "authorization"
            }
            assert entry["negative_probes"]["decision_role_export_denied"] is False
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)
    finally:
        env_parts["engine"].close()


def test_ledger_observer_coverage_helper_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.app.routes import audit as audit_routes
    from modules.opsboard.audit.application import evidence_general_read as egr

    # Runner must not carry duplicated ledger coverage constants.
    assert not hasattr(bj, "REQUIRED_FULL_LEDGER_CLASSIFICATION")
    assert not hasattr(bj, "LEDGER_OBSERVER_COVERAGE_KEYS")
    # HTTP route validator must bind to the exact single owner in evidence_general_read.
    assert (
        audit_routes.ledger_observer_coverage_contract_problems
        is egr.ledger_observer_coverage_contract_problems
    )
    valid = {
        "effective_classification": "HIGHLY_RESTRICTED",
        "required_classification": "HIGHLY_RESTRICTED",
        "covers_all_classifications": True,
        "candidate_scope": "tenant_wide",
        "restricted_candidate_axes": [],
        "covers_all_candidates": True,
        "complete": True,
    }
    cases = [
        valid,
        None,
        {},
        {k: v for k, v in valid.items() if k != "covers_all_candidates"},
        {**valid, "extra": True},
        {**valid, "effective_classification": "CONFIDENTIAL"},
        {**valid, "effective_classification": "RESTRICTED"},
        {**valid, "required_classification": "CONFIDENTIAL"},
        {**valid, "covers_all_classifications": False},
        {**valid, "covers_all_classifications": 1},
        {**valid, "candidate_scope": "restricted"},
        {**valid, "restricted_candidate_axes": ["store_ids"]},
        {**valid, "covers_all_candidates": False},
        {**valid, "covers_all_candidates": 1},
        {**valid, "complete": False},
        {**valid, "complete": 1},
    ]
    for sample in cases:
        assert bj._ledger_observer_coverage_complete(sample) is egr.ledger_observer_coverage_complete(
            sample
        ), sample
        assert bj._ledger_observer_coverage_problems(sample) == egr.ledger_observer_coverage_problems(
            sample
        ), sample

    # Prove runtime delegation to evidence_general_read for both runner helpers
    # and that ledger_observer_coverage_problems delegates to contract_problems.
    calls: list[tuple[str, Any, Any]] = []
    orig_contract = egr.ledger_observer_coverage_contract_problems
    orig_problems = egr.ledger_observer_coverage_problems
    orig_complete = egr.ledger_observer_coverage_complete

    def spy_contract(coverage: Any, *, label: str = "ledger") -> list[str]:
        calls.append(("contract", coverage, label))
        return orig_contract(coverage, label=label)

    def spy_problems(coverage: Any, *, label: str = "ledger") -> list[str]:
        calls.append(("problems", coverage, label))
        return orig_problems(coverage, label=label)

    def spy_complete(coverage: Any) -> bool:
        calls.append(("complete", coverage, None))
        return orig_complete(coverage)

    monkeypatch.setattr(egr, "ledger_observer_coverage_contract_problems", spy_contract)
    monkeypatch.setattr(egr, "ledger_observer_coverage_problems", spy_problems)
    monkeypatch.setattr(egr, "ledger_observer_coverage_complete", spy_complete)
    assert bj._ledger_observer_coverage_problems(valid, label="probe") == []
    assert bj._ledger_observer_coverage_complete(valid) is True
    assert calls == [
        ("problems", valid, "probe"),
        ("contract", valid, "probe"),
        ("complete", valid, None),
        ("problems", valid, "ledger"),
        ("contract", valid, "ledger"),
    ]


def test_canonical_offline_cross_tenant_probe_uses_valid_foreign_selection_and_rejects_422(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy
    from datetime import UTC, datetime, timedelta

    env_parts = _build_offline_canonical_governance_app(
        tmp_path, monkeypatch, foreign_distinct_period_and_version=True
    )
    try:
        client = env_parts["client"]
        gov_service = env_parts["gov_service"]
        decision_obj = env_parts["decision"]
        foreign_decision_obj = env_parts["foreign_decision"]
        pending_approval = env_parts["pending_approval"]
        token_for = env_parts["token_for"]

        assert foreign_decision_obj.version != decision_obj.version
        assert foreign_decision_obj.version > decision_obj.version

        home_sources = client.get(
            "/api/v1/audit/evidence/sources",
            headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
        )
        foreign_sources = client.get(
            "/api/v1/audit/evidence/sources",
            headers={"authorization": f"Bearer {token_for('foreign.auditor')}"},
        )
        assert home_sources.status_code == 200
        assert foreign_sources.status_code == 200
        home_src = home_sources.json()["sources"][0]
        foreign_src = foreign_sources.json()["sources"][0]
        assert home_src["decision_id"] == decision_obj.decision_id
        assert foreign_src["decision_id"] == foreign_decision_obj.decision_id
        assert foreign_src["decision_version"] == foreign_decision_obj.version

        # Home export window covers ONLY home's source period, disjoint from foreign's period.
        home_from = (
            datetime.fromisoformat(home_src["period_start"]) - timedelta(days=1)
        ).astimezone(UTC).isoformat()
        home_to = (
            datetime.fromisoformat(home_src["period_end"]) + timedelta(days=1)
        ).astimezone(UTC).isoformat()
        assert foreign_src["period_end"] < home_from

        # Obtain home's real preview SHA-256 precondition so the probe must strip it.
        home_preview = client.post(
            "/api/v1/audit/evidence/preview",
            headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
            json={
                "decision_id": decision_obj.decision_id,
                "expected_decision_version": decision_obj.version,
                "sections": ["decision_log", "audit"],
                "reason": "Offline distinct foreign selection test",
                "from_time": home_from,
                "to_time": home_to,
                "format": "json",
            },
        )
        assert home_preview.status_code == 200
        home_doc_sha = home_preview.json()["artifact_sha256"]

        def _make_web(*, force_cross_422: bool = False) -> BusinessWeb:
            class _CrossWeb(BusinessWeb):
                def __init__(self) -> None:
                    super().__init__()
                    self.governance = gov_service.snapshot()
                    self.captured_cross_body: dict[str, Any] | None = None
                    self.captured_cross_status: int | None = None

                def request(self, method: str, path: str, **kwargs: Any) -> Resp:
                    bare = urllib.parse.urlsplit(path).path
                    if (
                        bare.startswith("/api/v1/operator/governance/")
                        or bare.startswith("/api/v1/audit/evidence/")
                        or bare == "/api/v1/audit/events"
                    ):
                        headers = {
                            str(k).lower(): str(v)
                            for k, v in dict(kwargs.get("headers") or {}).items()
                        }
                        cookie = headers.get("cookie", "")
                        actor = (
                            cookie.split("odp_session=sess-", 1)[1]
                            if "odp_session=sess-" in cookie
                            else ""
                        )
                        if actor:
                            req_headers = {
                                "authorization": f"Bearer {token_for(actor)}",
                                "x-correlation-id": headers.get("x-correlation-id", "offline"),
                            }
                            if headers.get("x-operator-role"):
                                req_headers["x-operator-role"] = headers["x-operator-role"]
                            if headers.get("idempotency-key"):
                                req_headers["idempotency-key"] = headers["idempotency-key"]
                            real = client.request(
                                method,
                                path,
                                json=kwargs.get("body") if method == "POST" else None,
                                headers=req_headers,
                            )
                            is_cross = (
                                method == "POST"
                                and bare.endswith("/operator/governance/evidence-package")
                                and actor == "governance.auditor"
                                and (kwargs.get("body") or {}).get("decisionId")
                                == foreign_decision_obj.decision_id
                            )
                            if is_cross:
                                self.captured_cross_body = dict(kwargs.get("body") or {})
                                self.captured_cross_status = real.status_code
                                if force_cross_422:
                                    return Resp(
                                        422, {"detail": "CANONICAL_EVIDENCE_PERIOD_DENIED"}
                                    )
                            try:
                                resp_payload = real.json()
                            except Exception:
                                resp_payload = {"detail": real.text}
                            return Resp(real.status_code, resp_payload)
                    return super().request(method, path, **kwargs)

            return _CrossWeb()

        scope = scope_document()
        entry = scope["journeys"]["governance"]
        entry["actors"]["exporter"] = "governance.auditor"
        entry["account_ids"]["exporter"] = account_id("governance.auditor")
        entry["records"]["approval_id"] = pending_approval["id"]
        entry["records"]["evidence_decision_id"] = decision_obj.decision_id
        entry["foreign_records"]["evidence_decision_id"] = foreign_decision_obj.decision_id
        entry["writes"]["decision"] = {
            "action": "approve",
            "body": {"action": "approve", "reason": "Offline scoped approval"},
        }
        entry["writes"]["export_evidence_package"] = {
            "action": "export",
            "body": {
                "dateFrom": home_from,
                "dateTo": home_to,
                "modules": ["SiteScore"],
                "contents": ["Decision Log", "Audit Trail"],
                "format": "json",
                "decisionId": decision_obj.decision_id,
                "expectedDecisionVersion": decision_obj.version,
                "reason": "Offline distinct foreign selection test",
                "expectedDocumentSha256": home_doc_sha,
            },
        }
        env = credential_env()
        exp_prefix = bj.JOURNEYS_BY_ID["governance"].env_prefix("exporter")
        env[f"{exp_prefix}_USERNAME"] = "governance.auditor"
        env[f"{exp_prefix}_PASSWORD"] = password_for("governance.auditor")

        web_ok = _make_web(force_cross_422=False)
        receipt_ok, _, _ = run(web=web_ok, scope=scope, environ=env, selection=["governance"])
        gov_ok = receipt_ok["journeys"]["governance"]
        assert gov_ok["status"] == "PASSED", gov_ok["first_failure"]
        assert gov_ok["negative_probes"]["cross_tenant_export_denied"] is True
        assert web_ok.captured_cross_status == 404
        assert web_ok.captured_cross_body is not None
        assert web_ok.captured_cross_body["decisionId"] == foreign_decision_obj.decision_id
        assert web_ok.captured_cross_body["expectedDecisionVersion"] == foreign_decision_obj.version
        assert web_ok.captured_cross_body["expectedDecisionVersion"] != decision_obj.version
        assert web_ok.captured_cross_body["dateFrom"] == foreign_src["period_start"]
        assert web_ok.captured_cross_body["dateTo"] == foreign_src["period_end"]
        assert "expectedDocumentSha256" not in web_ok.captured_cross_body
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], gov_ok) == []

        # Prove the exact probe body is valid for the foreign tenant's own source.
        foreign_preview_body = bj._audit_export_body_from_operator(
            web_ok.captured_cross_body, decision_id=foreign_decision_obj.decision_id
        )
        foreign_preview = client.post(
            "/api/v1/audit/evidence/preview",
            headers={"authorization": f"Bearer {token_for('foreign.auditor')}"},
            json=foreign_preview_body,
        )
        assert foreign_preview.status_code == 200

        # Generic 422 (e.g. CANONICAL_EVIDENCE_PERIOD_DENIED) with allow audit must FAIL.
        pending_approval_2 = {
            "id": "GOV-APR-4002",
            "module": "Store Ops",
            "title": "Second pending governance approval",
            "status": "pending",
            "entityRef": "ISS-2",
        }
        gov_service._state["approvals"].append(pending_approval_2)
        scope_422 = copy.deepcopy(scope)
        scope_422["journeys"]["governance"]["records"]["approval_id"] = "GOV-APR-4002"
        web_422 = _make_web(force_cross_422=True)
        receipt_422, _, _ = run(web=web_422, scope=scope_422, environ=env, selection=["governance"])
        gov_422 = receipt_422["journeys"]["governance"]
        assert gov_422["status"] == "FAILED"
        assert blockers(receipt_422, "governance") == {
            "negative:cross_tenant_export_denied": "tenant-isolation"
        }
        assert gov_422["negative_probes"]["cross_tenant_export_denied"] is False
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], gov_422)
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize("probe", ["canonical_403", "cross_404"])
@pytest.mark.parametrize(
    "mode",
    [
        "confidential_under_authorized",
        "candidate_restricted_under_authorized",
        "full_authorized_indeterminate_refused",
    ],
)
def test_canonical_offline_restricted_indeterminate_zero_oracle_and_full_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: str,
    mode: str,
) -> None:
    from datetime import UTC, datetime, timedelta

    from shared.audit.integrity import canonical_json, sha256_hex
    from shared.audit.persistence import RetainedEvidence

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        evidence_store = env_parts["evidence_store"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        boundary = env_parts["boundary"]
        decision_obj = env_parts["decision"]
        foreign_decision_obj = env_parts["foreign_decision"]
        observer_auth = f"Bearer {token_for('governance.auditor')}"
        injected = False
        checked = False
        refusal_corr = ""
        export_id = f"evd-indet-cov-{probe}-{mode}"

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal injected, checked, refusal_corr
            bare = urllib.parse.urlsplit(path).path
            is_target_refusal = (
                (
                    probe == "canonical_403"
                    and method == "POST"
                    and bare == "/api/v1/audit/evidence/export"
                    and real.status_code == 403
                )
                or (
                    probe == "cross_404"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 404
                    and body.get("decisionId") == foreign_decision_obj.decision_id
                )
            )
            if is_target_refusal and not injected:
                injected = True
                refusal_corr = headers["x-correlation-id"]
                mapping = boundary._config.principal_mappings[account_id("governance.auditor")]
                prev_scope = dict(mapping["scope"])
                before_resp = None
                if mode == "confidential_under_authorized":
                    mapping["scope"] = {"tenant_id": TENANT, "clearance": "CONFIDENTIAL"}
                elif mode == "candidate_restricted_under_authorized":
                    mapping["scope"] = {
                        "tenant_id": TENANT,
                        "clearance": "HIGHLY_RESTRICTED",
                        "store_ids": ["not-this-candidate"],
                    }
                try:
                    if mode != "full_authorized_indeterminate_refused":
                        before_resp = client.get(
                            "/api/v1/audit/evidence/ledger",
                            params={"correlation_id": refusal_corr},
                            headers={"authorization": observer_auth},
                        )
                        assert before_resp.status_code == 200
                        assert before_resp.json()["observer_coverage"]["complete"] is False
                finally:
                    mapping["scope"] = prev_scope

                now = datetime.now(UTC)
                checksum = sha256_hex({"export_id": export_id, "corr": refusal_corr})
                evidence_store.save(
                    RetainedEvidence(
                        export_id=export_id,
                        program_id=decision_obj.decision_id,
                        purpose="injected restricted indeterminate export",
                        requested_by="other.privileged.subject",
                        audit_event_id="",
                        bundle_checksum=checksum,
                        data_classification="restricted",
                        sensitive=True,
                        export_scope="decision_log",
                        retention_class="confidential_5y",
                        retain_until=now + timedelta(days=365),
                        generated_at=now,
                        period_start=now - timedelta(days=1),
                        period_end=now,
                        correlation_id=refusal_corr,
                        bundle={
                            "identity_boundary": {
                                "tenant_id": FOREIGN_TENANT,
                                "subject_id": "other.privileged.subject",
                            },
                            "export_governance": {
                                "identity_boundary": "http-principal:"
                                + canonical_json(
                                    {
                                        "subject_id": "other.privileged.subject",
                                        "tenant_id": TENANT,
                                    }
                                )
                            },
                            "bundle_checksum": checksum,
                        },
                    )
                )

                # Store baseline for the ledger call hook below.
                if before_resp is not None:
                    env_parts["_indet_before"] = before_resp.json()
                return None

            if (
                injected
                and not checked
                and method == "GET"
                and bare == "/api/v1/audit/evidence/ledger"
                and headers.get("authorization") == observer_auth
                and urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get(
                    "correlation_id", [""]
                )[0]
                == refusal_corr
            ):
                checked = True
                if mode == "full_authorized_indeterminate_refused":
                    assert real.status_code == 503
                    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in real.text
                    assert export_id not in real.text
                    assert FOREIGN_TENANT not in real.text
                    return None
                mapping = boundary._config.principal_mappings[account_id("governance.auditor")]
                prev_scope = dict(mapping["scope"])
                if mode == "confidential_under_authorized":
                    mapping["scope"] = {"tenant_id": TENANT, "clearance": "CONFIDENTIAL"}
                else:
                    mapping["scope"] = {
                        "tenant_id": TENANT,
                        "clearance": "HIGHLY_RESTRICTED",
                        "store_ids": ["not-this-candidate"],
                    }
                try:
                    resp = client.get(path, headers={"authorization": observer_auth})
                finally:
                    mapping["scope"] = prev_scope
                assert resp.status_code == 200
                assert resp.json() == env_parts["_indet_before"]
                assert resp.json()["observer_coverage"]["complete"] is False
                return Resp(resp.status_code, resp.json())
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert injected is True
        assert checked is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (probe, mode, entry["first_failure"])
        if probe == "cross_404":
            assert blockers(receipt, "governance") == {
                "negative:cross_tenant_export_denied": "tenant-isolation"
            }
            assert entry["negative_probes"]["cross_tenant_export_denied"] is False
        else:
            assert blockers(receipt, "governance") == {
                "negative:decision_role_export_denied": "authorization"
            }
            assert entry["negative_probes"]["decision_role_export_denied"] is False
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize("case_mode", ["ledger_read_exception_503", "foreign_boundary_with_home_intent"])
def test_canonical_offline_ledger_read_exception_and_foreign_boundary_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_mode: str,
) -> None:
    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        evidence_store = env_parts["evidence_store"]
        delivery = env_parts["delivery"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        triggered = False

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal triggered
            bare = urllib.parse.urlsplit(path).path
            if case_mode == "ledger_read_exception_503":
                if (
                    method == "POST"
                    and bare == "/api/v1/audit/evidence/export"
                    and real.status_code == 403
                    and not triggered
                ):
                    triggered = True

                    def _boom(*args: Any, **kwargs: Any) -> Any:
                        raise RuntimeError("injected durable ledger read failure")

                    monkeypatch.setattr(evidence_store, "list_all", _boom)
                    check_resp = client.get(
                        "/api/v1/audit/evidence/ledger",
                        params={"correlation_id": headers["x-correlation-id"]},
                        headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
                    )
                    assert check_resp.status_code == 503
            else:
                if (
                    method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 404
                    and body.get("decisionId") == env_parts["foreign_decision"].decision_id
                    and not triggered
                ):
                    triggered = True
                    cross_corr = headers["x-correlation-id"]
                    foreign_rec = _persist_raw_retained_export(
                        evidence_store,
                        export_id="evd-foreign-boundary-home-intent",
                        decision_id=env_parts["foreign_decision"].decision_id,
                        tenant_id=FOREIGN_TENANT,
                        requested_by=account_id("foreign.auditor"),
                        correlation_id=cross_corr,
                    )
                    delivery.store.put(
                        "audit.retained_evidence_delivery",
                        foreign_rec.export_id,
                        {
                            "tenant_id": TENANT,
                            "export_id": foreign_rec.export_id,
                            "bundle_checksum": foreign_rec.bundle_checksum,
                            "record_hash": foreign_rec.record_hash,
                        },
                    )
                    home_ledger = client.get(
                        "/api/v1/audit/evidence/ledger",
                        params={"correlation_id": cross_corr},
                        headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
                    )
                    assert home_ledger.status_code == 200
                    assert home_ledger.json()["tenant_retained_count"] == 0
                    assert home_ledger.json()["correlation_match_count"] == 0
                    foreign_ledger = client.get(
                        "/api/v1/audit/evidence/ledger",
                        params={"correlation_id": cross_corr},
                        headers={"authorization": f"Bearer {token_for('foreign.auditor')}"},
                    )
                    assert foreign_ledger.status_code == 200
                    assert foreign_ledger.json()["tenant_retained_count"] == 1
                    assert foreign_ledger.json()["correlation_match_count"] == 1
                    assert foreign_ledger.json()["correlation_export_ids"] == [foreign_rec.export_id]
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert triggered is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (case_mode, entry["first_failure"])
        if case_mode == "ledger_read_exception_503":
            assert blockers(receipt, "governance") == {
                "negative:decision_role_export_denied": "authorization"
            }
        else:
            assert blockers(receipt, "governance") == {
                "negative:cross_tenant_export_denied": "tenant-isolation"
            }
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize(
    "probe,direction",
    [
        ("cross_404", "foreign_boundary_legacy_home"),
        ("cross_404", "home_boundary_legacy_foreign"),
        ("canonical_403", "foreign_boundary_legacy_home"),
        ("legacy_403", "home_boundary_legacy_foreign"),
    ],
)
def test_canonical_offline_conflicting_bundle_and_legacy_tenant_fails_refusal_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: str,
    direction: str,
) -> None:
    from datetime import UTC, datetime, timedelta

    from shared.audit.integrity import canonical_json, sha256_hex
    from shared.audit.persistence import RetainedEvidence

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        evidence_store = env_parts["evidence_store"]
        decision_obj = env_parts["decision"]
        foreign_decision_obj = env_parts["foreign_decision"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        injected = False
        export_id = f"evd-conflict-{probe}-{direction}"

        if direction == "foreign_boundary_legacy_home":
            explicit_tenant, legacy_tenant = FOREIGN_TENANT, TENANT
        else:
            explicit_tenant, legacy_tenant = TENANT, FOREIGN_TENANT

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal injected
            bare = urllib.parse.urlsplit(path).path
            should_inject = (
                (
                    probe == "cross_404"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 404
                    and body.get("decisionId") == foreign_decision_obj.decision_id
                )
                or (
                    probe == "canonical_403"
                    and method == "POST"
                    and bare == "/api/v1/audit/evidence/export"
                    and real.status_code == 403
                )
                or (
                    probe == "legacy_403"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 403
                )
            )
            if should_inject and not injected:
                injected = True
                refusal_corr = headers["x-correlation-id"]
                now = datetime.now(UTC)
                subject_id = account_id(
                    "governance.auditor" if probe == "cross_404" else "governance.lead"
                )
                checksum = sha256_hex({"export_id": export_id, "corr": refusal_corr})
                evidence_store.save(
                    RetainedEvidence(
                        export_id=export_id,
                        program_id=decision_obj.decision_id,
                        purpose="injected conflicting bundle and legacy tenant boundary",
                        requested_by=subject_id,
                        audit_event_id="",
                        bundle_checksum=checksum,
                        data_classification="confidential",
                        sensitive=False,
                        export_scope="decision_log",
                        retention_class="confidential_5y",
                        retain_until=now + timedelta(days=365),
                        generated_at=now,
                        period_start=now - timedelta(days=1),
                        period_end=now,
                        correlation_id=refusal_corr,
                        bundle={
                            "identity_boundary": {
                                "tenant_id": explicit_tenant,
                                "subject_id": subject_id,
                            },
                            "export_governance": {
                                "identity_boundary": "http-principal:"
                                + canonical_json(
                                    {"subject_id": subject_id, "tenant_id": legacy_tenant}
                                )
                            },
                            "bundle_checksum": checksum,
                        },
                    )
                )
                for observer in ("governance.auditor", "foreign.auditor"):
                    ledger_resp = client.get(
                        "/api/v1/audit/evidence/ledger",
                        params={"correlation_id": refusal_corr},
                        headers={"authorization": f"Bearer {token_for(observer)}"},
                    )
                    assert ledger_resp.status_code == 503, (
                        observer,
                        ledger_resp.status_code,
                        ledger_resp.text,
                    )
                    assert "CANONICAL_EVIDENCE_LEDGER_OWNERSHIP_INDETERMINATE" in ledger_resp.text
                    assert export_id not in ledger_resp.text
                    other_tenant = FOREIGN_TENANT if observer == "governance.auditor" else TENANT
                    assert other_tenant not in ledger_resp.text
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert injected is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (probe, direction, entry["first_failure"])
        if probe == "cross_404":
            assert blockers(receipt, "governance") == {
                "negative:cross_tenant_export_denied": "tenant-isolation"
            }
            assert entry["negative_probes"]["cross_tenant_export_denied"] is False
        else:
            assert blockers(receipt, "governance") == {
                "negative:decision_role_export_denied": "authorization"
            }
            assert entry["negative_probes"]["decision_role_export_denied"] is False
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)
    finally:
        env_parts["engine"].close()


def test_canonical_offline_unrelated_two_foreign_tenants_conflict_is_unobservable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from shared.audit.integrity import canonical_json, sha256_hex
    from shared.audit.persistence import RetainedEvidence

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        evidence_store = env_parts["evidence_store"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        injected = False
        export_id = "evd-unrelated-foreign-a-b-conflict"

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal injected
            bare = urllib.parse.urlsplit(path).path
            if (
                method == "POST"
                and bare == "/api/v1/audit/evidence/export"
                and real.status_code == 403
                and not injected
            ):
                injected = True
                refusal_corr = headers["x-correlation-id"]
                now = datetime.now(UTC)
                checksum = sha256_hex({"export_id": export_id, "corr": refusal_corr})
                evidence_store.save(
                    RetainedEvidence(
                        export_id=export_id,
                        program_id="other-tenant-decision",
                        purpose="unrelated conflict between two foreign tenants",
                        requested_by="other.subject",
                        audit_event_id="",
                        bundle_checksum=checksum,
                        data_classification="confidential",
                        sensitive=False,
                        export_scope="decision_log",
                        retention_class="confidential_5y",
                        retain_until=now + timedelta(days=365),
                        generated_at=now,
                        period_start=now - timedelta(days=1),
                        period_end=now,
                        correlation_id=refusal_corr,
                        bundle={
                            "identity_boundary": {
                                "tenant_id": "other-tenant-a",
                                "subject_id": "other.subject",
                            },
                            "export_governance": {
                                "identity_boundary": "http-principal:"
                                + canonical_json(
                                    {"subject_id": "other.subject", "tenant_id": "other-tenant-b"}
                                )
                            },
                            "bundle_checksum": checksum,
                        },
                    )
                )
                for observer in ("governance.auditor", "foreign.auditor"):
                    ledger_resp = client.get(
                        "/api/v1/audit/evidence/ledger",
                        params={"correlation_id": refusal_corr},
                        headers={"authorization": f"Bearer {token_for(observer)}"},
                    )
                    assert ledger_resp.status_code == 200, (
                        observer,
                        ledger_resp.status_code,
                        ledger_resp.text,
                    )
                    assert ledger_resp.json()["correlation_match_count"] == 0
                    assert ledger_resp.json()["correlation_export_ids"] == []
                    assert export_id not in ledger_resp.text
                    assert "other-tenant-a" not in ledger_resp.text
                    assert "other-tenant-b" not in ledger_resp.text
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert injected is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "PASSED", entry["first_failure"]
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize("refusal_route", ["canonical_403", "legacy_403"])
def test_canonical_offline_foreign_export_audit_on_decision_refusal_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal_route: str,
) -> None:
    from shared.audit import AuditEvent

    env_parts = _build_offline_canonical_governance_app(tmp_path, monkeypatch)
    try:
        audit = env_parts["audit"]
        client = env_parts["client"]
        token_for = env_parts["token_for"]
        injected = False

        def hook(
            method: str, path: str, body: dict[str, Any], headers: dict[str, str], real: Any
        ) -> Any:
            nonlocal injected
            bare = urllib.parse.urlsplit(path).path
            should_inject = (
                (
                    refusal_route == "canonical_403"
                    and method == "POST"
                    and bare == "/api/v1/audit/evidence/export"
                    and real.status_code == 403
                )
                or (
                    refusal_route == "legacy_403"
                    and method == "POST"
                    and bare == "/api/v1/operator/governance/evidence-package"
                    and real.status_code == 403
                )
            )
            if should_inject and not injected:
                injected = True
                refusal_corr = headers["x-correlation-id"]
                audit.record(
                    AuditEvent(
                        event_type="audit.evidence_export.v1",
                        actor=account_id("foreign.auditor"),
                        action="export",
                        resource=f"audit-evidence/evd-foreign-{refusal_route}",
                        outcome="success",
                        correlation_id=refusal_corr,
                        metadata={"tenant_id": FOREIGN_TENANT},
                    )
                )
                home_audit = client.get(
                    "/api/v1/audit/events",
                    params={"correlation_id": refusal_corr},
                    headers={"authorization": f"Bearer {token_for('governance.auditor')}"},
                )
                assert home_audit.status_code == 200
                assert not any(
                    ev["event_type"] == "audit.evidence_export.v1"
                    for ev in home_audit.json()["events"]
                )
            return None

        web, scope, env = _make_canonical_real_web(env_parts, extra_hook=hook)
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        assert injected is True
        entry = receipt["journeys"]["governance"]
        assert entry["status"] == "FAILED", (refusal_route, entry["first_failure"])
        assert blockers(receipt, "governance") == {
            "negative:decision_role_export_denied": "authorization"
        }
        assert entry["negative_probes"]["decision_role_export_denied"] is False
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)
    finally:
        env_parts["engine"].close()


def test_governance_export_role_and_scope_failures_block_before_any_write() -> None:
    spec = bj.JOURNEYS_BY_ID["governance"]
    # 1. Missing exporter slot in scope
    scope = scope_document()
    scope["journeys"]["governance"]["actors"].pop("exporter")
    scope["journeys"]["governance"]["account_ids"].pop("exporter")
    receipt, web, _ = run(scope=scope, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "governance")

    # 2. Missing exporter credentials
    env = credential_env()
    exp_prefix = spec.env_prefix("exporter")
    env.pop(f"{exp_prefix}_PASSWORD")
    receipt, web, _ = run(environ=env, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    assert "preflight:exporter_credential" in blockers(receipt, "governance")
    _zero_writes(receipt, web, "governance")

    # 3. Duplicate exporter == primary
    scope = scope_document()
    scope["journeys"]["governance"]["actors"]["exporter"] = "governance.lead"
    scope["journeys"]["governance"]["account_ids"]["exporter"] = account_id("governance.lead")
    receipt, web, _ = run(scope=scope, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "governance")

    # 4. Exporter holding decision role or wrong role or platform_admin
    for bad_roles in (
        frozenset({"operations_manager"}),
        frozenset({"executive"}),
        frozenset({"operations_manager", "auditor"}),
        frozenset({"auditor", "platform_admin"}),
    ):
        web = BusinessWeb()
        web.account_roles["governance.auditor"] = bad_roles
        receipt, web, _ = run(web, selection=["governance"])
        assert receipt["journeys"]["governance"]["status"] == "BLOCKED", bad_roles
        assert blockers(receipt, "governance") == {"actor:exporter_authoritative_roles": "business-role"}
        _zero_writes(receipt, web, "governance")

    # 5. Primary decision actor also holding auditor violates separation
    web = BusinessWeb()
    web.account_roles["governance.lead"] = frozenset({"operations_manager", "auditor"})
    receipt, web, _ = run(web, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    assert blockers(receipt, "governance") == {"actor:primary_authoritative_roles": "business-role"}
    _zero_writes(receipt, web, "governance")

    # 5b. Missing foreign_exporter in scope, missing credentials, or bound to home tenant
    scope = scope_document()
    scope["journeys"]["governance"]["actors"].pop("foreign_exporter")
    scope["journeys"]["governance"]["account_ids"].pop("foreign_exporter")
    receipt, web, _ = run(scope=scope, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "governance")

    env = credential_env()
    fexp_prefix = spec.env_prefix("foreign_exporter")
    env.pop(f"{fexp_prefix}_PASSWORD")
    receipt, web, _ = run(environ=env, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    assert "preflight:foreign_exporter_credential" in blockers(receipt, "governance")
    _zero_writes(receipt, web, "governance")

    scope = scope_document()
    scope["journeys"]["governance"]["actors"]["foreign_exporter"] = "governance.compliance"
    scope["journeys"]["governance"]["account_ids"]["foreign_exporter"] = account_id(
        "governance.compliance"
    )
    env = credential_env()
    env[f"{fexp_prefix}_USERNAME"] = "governance.compliance"
    env[f"{fexp_prefix}_PASSWORD"] = password_for("governance.compliance")
    receipt, web, _ = run(scope=scope, environ=env, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    assert blockers(receipt, "governance") == {
        "actor:foreign_exporter_authoritative_roles": "business-role"
    }
    _zero_writes(receipt, web, "governance")

    # 6. Invalid operator export body fields and forbidden authority keys
    for mutate in (
        lambda w: w.pop("export_evidence_package"),
        lambda w: w["export_evidence_package"]["body"].update(
            dateFrom="2026-08-01T00:00:00+00:00", dateTo="2026-07-01T00:00:00+00:00"
        ),
        lambda w: w["export_evidence_package"]["body"].update(modules=["Govern"]),
        lambda w: w["export_evidence_package"]["body"].update(contents=[]),
        lambda w: w["export_evidence_package"]["body"].update(contents=["unknown"]),
        lambda w: w["export_evidence_package"]["body"].update(format="pdf"),
        lambda w: w["export_evidence_package"]["body"].update(reason="  "),
        lambda w: w["export_evidence_package"]["body"].update(expectedDecisionVersion=True),
        lambda w: w["export_evidence_package"]["body"].update(actorName="forged-actor"),
        lambda w: w["export_evidence_package"]["body"].update(role="platform-admin"),
        lambda w: w["export_evidence_package"]["body"].update(requested_by="forged-actor"),
        lambda w: w["export_evidence_package"]["body"].update(data_classification="public"),
        lambda w: w["export_evidence_package"]["body"].update(retentionPolicy="7d"),
    ):
        scope = scope_document()
        mutate(scope["journeys"]["governance"]["writes"])
        receipt, web, _ = run(scope=scope, selection=["governance"])
        assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
        _zero_writes(receipt, web, "governance")


def test_governance_decision_role_export_allowed_or_side_effect_fails_probe() -> None:
    web = BusinessWeb()
    web.open_rbac.add("governance_export")
    receipt, _, _ = run(web, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "FAILED"
    assert blockers(receipt, "governance") == {"negative:decision_role_export_denied": "authorization"}
    assert receipt["journeys"]["governance"]["negative_probes"]["decision_role_export_denied"] is False

    class SideEffectOn403Web(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            if (
                method == "POST"
                and urllib.parse.urlsplit(path).path == "/api/v1/audit/evidence/export"
                and resp.status == 403
            ):
                self.evidence_exports.append(
                    {
                        "_requested_by": account_id("governance.auditor"),
                        "export_id": "EVD-SIDE-EFFECT",
                        "decision_id": "sitescore-decision-7001",
                        "reason": "unauthorized side effect",
                        "generated_at": "2026-10-08T07:00:00+00:00",
                        "period_start": "2026-06-01T00:00:00+00:00",
                        "period_end": "2026-07-03T23:59:59+00:00",
                        "classification": "confidential",
                        "masked": True,
                        "retain_until": "2031-10-08T07:00:00+00:00",
                        "legal_hold": False,
                        "purged_at": None,
                        "delivery_status": "pending",
                        "external_acknowledged": False,
                        "download_ready": False,
                    }
                )
            return resp

    receipt2, _, _ = run(SideEffectOn403Web(), selection=["governance"])
    assert receipt2["journeys"]["governance"]["status"] == "FAILED"
    assert blockers(receipt2, "governance") == {"negative:decision_role_export_denied": "authorization"}


def test_governance_cross_tenant_export_allowed_or_side_effect_fails_probe() -> None:
    class LeakForeignExportWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            body = kwargs.get("body") or {}
            if (
                method == "POST"
                and urllib.parse.urlsplit(path).path == "/api/v1/operator/governance/evidence-package"
                and body.get("decisionId") == "sitescore-decision-foreign-9001"
            ):
                return Resp(200, {"package": {"id": "leaked-foreign-export"}, "export": {"export_id": "leaked-foreign-export"}})
            return super().request(method, path, **kwargs)

    receipt, _, _ = run(LeakForeignExportWeb(), selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "FAILED"
    assert blockers(receipt, "governance") == {
        "negative:cross_tenant_export_denied": "tenant-isolation"
    }
    assert receipt["journeys"]["governance"]["negative_probes"]["cross_tenant_export_denied"] is False


@pytest.mark.parametrize(
    "probe,fault",
    [
        ("decision_role", "retained_export_refused_actor"),
        ("decision_role", "retained_export_exporter"),
        ("decision_role", "retained_export_unrelated_corr"),
        ("decision_role", "success_export_audit_canonical"),
        ("decision_role", "success_export_audit_legacy"),
        ("decision_role", "missing_authz_audit_canonical"),
        ("decision_role", "missing_authz_audit_legacy"),
        ("decision_role", "audit_events_500"),
        ("decision_role", "sources_500"),
        ("decision_role", "exporter_exports_403"),
        ("decision_role", "ledger_403"),
        ("decision_role", "foreign_export_audit_canonical"),
        ("decision_role", "foreign_export_audit_legacy"),
        ("decision_role", "foreign_audit_403"),
        ("cross_tenant", "retained_export_foreign"),
        ("cross_tenant", "retained_export_foreign_tenant"),
        ("cross_tenant", "foreign_export_audit_event"),
        ("cross_tenant", "success_export_audit_cross_tenant"),
        ("cross_tenant", "missing_authz_audit_cross_tenant"),
        ("cross_tenant", "audit_events_500"),
        ("cross_tenant", "sources_500"),
        ("cross_tenant", "foreign_ledger_403"),
        ("cross_tenant", "foreign_audit_403"),
        ("cross_tenant", "foreign_exports_403"),
    ],
)
def test_governance_export_refusal_side_effect_audit_and_missing_evidence_fail(
    probe: str, fault: str
) -> None:
    def _retained_row(
        owner: str,
        export_id: str,
        decision_id: str,
        *,
        tenant_id: str = TENANT,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        return {
            "_requested_by": owner,
            "_tenant_id": tenant_id,
            "_correlation_id": correlation_id,
            "_record_hash": hashlib.sha256(export_id.encode()).hexdigest(),
            "export_id": export_id,
            "decision_id": decision_id,
            "reason": "injected refusal side effect",
            "generated_at": "2026-10-08T07:00:00+00:00",
            "period_start": "2026-06-01T00:00:00+00:00",
            "period_end": "2026-07-03T23:59:59+00:00",
            "classification": "confidential",
            "masked": True,
            "retain_until": "2031-10-08T07:00:00+00:00",
            "legal_hold": False,
            "purged_at": None,
            "delivery_status": "pending",
            "external_acknowledged": False,
            "download_ready": False,
        }

    class FaultyRefusalWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self.refusal_corrs: set[str] = set()
            self.cross_corr: str | None = None
            self.after_decision_probe = False
            self.after_cross_probe = False

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            headers = {str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()}
            cookie = headers.get("cookie", "")
            actor = cookie.split("odp_session=sess-", 1)[1] if "odp_session=sess-" in cookie else ""
            if method == "GET":
                if (
                    fault == "exporter_exports_403"
                    and probe == "decision_role"
                    and self.after_decision_probe
                    and bare == "/api/v1/audit/evidence/exports"
                    and actor == "governance.auditor"
                ):
                    return Resp(403, {"detail": "forbidden"})
                if (
                    fault == "ledger_403"
                    and probe == "decision_role"
                    and self.after_decision_probe
                    and bare == "/api/v1/audit/evidence/ledger"
                    and actor == "governance.auditor"
                ):
                    return Resp(403, {"detail": "forbidden"})
                if (
                    fault == "foreign_ledger_403"
                    and probe == "cross_tenant"
                    and self.after_cross_probe
                    and bare == "/api/v1/audit/evidence/ledger"
                    and actor == "foreign.auditor"
                ):
                    return Resp(403, {"detail": "forbidden"})
                if (
                    fault == "foreign_audit_403"
                    and probe == "decision_role"
                    and self.after_decision_probe
                    and bare == "/api/v1/audit/events"
                    and actor == "foreign.auditor"
                ):
                    return Resp(403, {"detail": "forbidden"})
                if (
                    fault == "foreign_audit_403"
                    and probe == "cross_tenant"
                    and self.after_cross_probe
                    and bare == "/api/v1/audit/events"
                    and actor == "foreign.auditor"
                ):
                    return Resp(403, {"detail": "forbidden"})
                if (
                    fault == "foreign_exports_403"
                    and probe == "cross_tenant"
                    and self.after_cross_probe
                    and bare == "/api/v1/audit/evidence/exports"
                    and actor == "foreign.auditor"
                ):
                    return Resp(403, {"detail": "forbidden"})
            resp = super().request(method, path, **kwargs)
            corr = headers.get("x-correlation-id", "")
            body = kwargs.get("body") or {}
            is_canonical_decision_403 = (
                method == "POST" and bare == "/api/v1/audit/evidence/export" and resp.status == 403
            )
            is_legacy_decision_403 = (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 403
            )
            is_cross_404 = (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 404
                and body.get("decisionId") == "sitescore-decision-foreign-9001"
            )
            if is_canonical_decision_403 or is_legacy_decision_403:
                self.after_decision_probe = True
                self.refusal_corrs.add(corr)
                if fault == "retained_export_refused_actor" and is_canonical_decision_403:
                    # Owned by refused account only; exporter's visible history stays empty.
                    self.evidence_exports.append(
                        _retained_row(
                            account_id("governance.lead"),
                            "EVD-REFUSED-ACTOR-SIDE-EFFECT",
                            "sitescore-decision-7001",
                            correlation_id=corr,
                        )
                    )
                elif fault == "retained_export_exporter" and is_canonical_decision_403:
                    self.evidence_exports.append(
                        _retained_row(
                            account_id("governance.auditor"),
                            "EVD-EXPORTER-SIDE-EFFECT",
                            "sitescore-decision-7001",
                            correlation_id=corr,
                        )
                    )
                elif fault == "retained_export_unrelated_corr" and is_canonical_decision_403:
                    self.evidence_exports.append(
                        _retained_row(
                            account_id("governance.lead"),
                            "EVD-UNRELATED-CORR-SIDE-EFFECT",
                            "sitescore-decision-7001",
                            correlation_id="corr-unrelated",
                        )
                    )
                elif fault == "success_export_audit_canonical" and is_canonical_decision_403:
                    self.audit.append(
                        {
                            "event_id": "evt-injected-canonical-export-success",
                            "event_type": "audit.evidence_export.v1",
                            "actor": account_id("governance.lead"),
                            "action": "export",
                            "resource": "audit-evidence/EVD-INJECTED",
                            "outcome": "success",
                            "correlation_id": corr,
                            "metadata": {"tenant_id": TENANT},
                        }
                    )
                elif fault == "success_export_audit_legacy" and is_legacy_decision_403:
                    self.audit.append(
                        {
                            "event_id": "evt-injected-legacy-export-success",
                            "event_type": "audit.evidence_export.v1",
                            "actor": account_id("governance.lead"),
                            "action": "export",
                            "resource": "audit-evidence/EVD-INJECTED-LEGACY",
                            "outcome": "success",
                            "correlation_id": corr,
                            "metadata": {"tenant_id": TENANT},
                        }
                    )
                elif fault == "foreign_export_audit_canonical" and is_canonical_decision_403:
                    self.audit.append(
                        {
                            "event_id": "evt-injected-canonical-foreign-export",
                            "event_type": "audit.evidence_export.v1",
                            "actor": account_id("foreign.auditor"),
                            "action": "export",
                            "resource": "audit-evidence/EVD-INJECTED-CANONICAL-FOREIGN",
                            "outcome": "success",
                            "correlation_id": corr,
                            "metadata": {"tenant_id": FOREIGN_TENANT},
                        }
                    )
                elif fault == "foreign_export_audit_legacy" and is_legacy_decision_403:
                    self.audit.append(
                        {
                            "event_id": "evt-injected-legacy-foreign-export",
                            "event_type": "audit.evidence_export.v1",
                            "actor": account_id("foreign.auditor"),
                            "action": "export",
                            "resource": "audit-evidence/EVD-INJECTED-LEGACY-FOREIGN",
                            "outcome": "success",
                            "correlation_id": corr,
                            "metadata": {"tenant_id": FOREIGN_TENANT},
                        }
                    )
                elif fault == "missing_authz_audit_canonical" and is_canonical_decision_403:
                    self.audit = [
                        e
                        for e in self.audit
                        if not (e.get("event_type") == "security.authorization" and e.get("correlation_id") == corr)
                    ]
                elif fault == "missing_authz_audit_legacy" and is_legacy_decision_403:
                    self.audit = [
                        e
                        for e in self.audit
                        if not (e.get("event_type") == "security.authorization" and e.get("correlation_id") == corr)
                    ]
            elif is_cross_404:
                self.after_cross_probe = True
                self.cross_corr = corr
                if fault == "retained_export_foreign":
                    self.evidence_exports.append(
                        _retained_row(
                            account_id("governance.auditor"),
                            "EVD-FOREIGN-SIDE-EFFECT",
                            "sitescore-decision-foreign-9001",
                            correlation_id=corr,
                        )
                    )
                elif fault == "retained_export_foreign_tenant":
                    self.evidence_exports.append(
                        _retained_row(
                            account_id("foreign.auditor"),
                            "EVD-FOREIGN-TENANT-SIDE-EFFECT",
                            "sitescore-decision-foreign-9001",
                            tenant_id=FOREIGN_TENANT,
                            correlation_id=corr,
                        )
                    )
                elif fault == "foreign_export_audit_event":
                    self.audit.append(
                        {
                            "event_id": "evt-injected-foreign-export-success",
                            "event_type": "audit.evidence_export.v1",
                            "actor": account_id("foreign.auditor"),
                            "action": "export",
                            "resource": "audit-evidence/EVD-INJECTED-FOREIGN-TENANT",
                            "outcome": "success",
                            "correlation_id": corr,
                            "metadata": {"tenant_id": FOREIGN_TENANT},
                        }
                    )
                elif fault == "success_export_audit_cross_tenant":
                    self.audit.append(
                        {
                            "event_id": "evt-injected-cross-export-success",
                            "event_type": "audit.evidence_export.v1",
                            "actor": account_id("governance.auditor"),
                            "action": "export",
                            "resource": "audit-evidence/EVD-INJECTED-FOREIGN",
                            "outcome": "success",
                            "correlation_id": corr,
                            "metadata": {"tenant_id": TENANT},
                        }
                    )
                elif fault == "missing_authz_audit_cross_tenant":
                    self.audit = [
                        e
                        for e in self.audit
                        if not (e.get("event_type") == "security.authorization" and e.get("correlation_id") == corr)
                    ]
            elif fault == "audit_events_500" and method == "GET" and bare == "/api/v1/audit/events":
                query_corr = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(path).query)).get("correlation_id")
                if probe == "decision_role" and query_corr in self.refusal_corrs:
                    return Resp(500, {"error": "audit_unavailable"})
                if probe == "cross_tenant" and query_corr == self.cross_corr:
                    return Resp(500, {"error": "audit_unavailable"})
            elif fault == "sources_500" and method == "GET" and bare == "/api/v1/audit/evidence/sources":
                if probe == "decision_role" and self.after_decision_probe:
                    return Resp(500, {"error": "sources_unavailable"})
                if probe == "cross_tenant" and self.after_cross_probe:
                    return Resp(500, {"error": "sources_unavailable"})
            return resp

    receipt, _, _ = run(FaultyRefusalWeb(), selection=["governance"])
    entry = receipt["journeys"]["governance"]
    assert entry["status"] == "FAILED", (probe, fault, entry["first_failure"])
    if probe == "decision_role":
        assert blockers(receipt, "governance") == {
            "negative:decision_role_export_denied": "authorization"
        }
        assert entry["negative_probes"]["decision_role_export_denied"] is False
    else:
        assert blockers(receipt, "governance") == {
            "negative:cross_tenant_export_denied": "tenant-isolation"
        }
        assert entry["negative_probes"]["cross_tenant_export_denied"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "non_durable_export",
        "drop_export_audit",
        "foreign_tenant_exports",
        "foreign_tenant_export_resp",
        "tamper_export_audit_sha256",
        "tamper_export_audit_decision_id",
        "missing_source_decision",
        "version_mismatch_source",
    ],
)
def test_governance_export_readback_tenant_and_audit_defects_fail(fault: str) -> None:
    class FaultyWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = urllib.parse.urlsplit(path).path
            if fault == "foreign_tenant_exports" and method == "GET" and bare == "/api/v1/audit/evidence/exports":
                resp.payload["tenant_id"] = FOREIGN_TENANT
            elif fault == "foreign_tenant_export_resp" and method == "POST" and bare == "/api/v1/operator/governance/evidence-package" and resp.status == 200:
                resp.payload["tenant_id"] = FOREIGN_TENANT
            elif fault == "tamper_export_audit_sha256" and method == "POST" and bare == "/api/v1/operator/governance/evidence-package" and resp.status == 200:
                next(e for e in reversed(self.audit) if e["event_type"] == "audit.evidence_export.v1")["metadata"]["artifact_sha256"] = "0" * 64
            elif fault == "tamper_export_audit_decision_id" and method == "POST" and bare == "/api/v1/operator/governance/evidence-package" and resp.status == 200:
                next(e for e in reversed(self.audit) if e["event_type"] == "audit.evidence_export.v1")["metadata"]["decision_id"] = "other-decision"
            elif fault == "missing_source_decision" and method == "GET" and bare == "/api/v1/audit/evidence/sources":
                resp.payload["sources"] = []
            elif fault == "version_mismatch_source" and method == "GET" and bare == "/api/v1/audit/evidence/sources":
                resp.payload["sources"][0]["decision_version"] = 99
            return resp

    web = FaultyWeb()
    if fault == "non_durable_export":
        web.non_durable.add("governance_export")
    elif fault == "drop_export_audit":
        web.drop_audit.add("governance_export")
    receipt, _, _ = run(web, selection=["governance"])
    entry = receipt["journeys"]["governance"]
    if fault in {"missing_source_decision", "version_mismatch_source"}:
        assert entry["status"] == "BLOCKED", (fault, entry["first_failure"])
        assert "read:governance_history" in blockers(receipt, "governance")
        return
    assert entry["status"] == "FAILED", (fault, entry["first_failure"])
    if fault == "foreign_tenant_exports":
        assert "tenant-isolation" in blockers(receipt, "governance").values()
    elif fault == "foreign_tenant_export_resp":
        assert blockers(receipt, "governance") == {
            "write:export_evidence_package:metadata": "tenant-isolation"
        }
    elif fault == "non_durable_export":
        assert "readback:exporter_evidence_exports" in blockers(receipt, "governance")
    else:
        assert "audit:export_evidence_package" in blockers(receipt, "governance")


@pytest.mark.parametrize("fault", ["status", "replacement", "finalDecision", "reason", "actor", "approvalId", "auditActor", "auditAction", "auditReason", "auditTarget", "auditCorrelation"])
def test_governance_wrong_or_replaced_decision_and_audit_cannot_pass(fault: str) -> None:
    class WrongDecision(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/governance/decisions") and response.status == 200:
                decision = self.governance["decisions"][-1]
                if fault == "status":
                    self.governance["approvals"][0]["status"] = "rejected"
                elif fault == "replacement":
                    decision.update(id="UNRELATED-DECISION", finalDecision="Rejected")
                elif fault.startswith("audit"):
                    key = {"auditActor": "actor", "auditAction": "action", "auditReason": "reason", "auditTarget": "entityRef", "auditCorrelation": "correlationId"}[fault]
                    self.governance["auditRows"][-1][key] = "Unrelated value"
                else:
                    decision[fault] = "Unrelated value"
            return response

    receipt, _, _ = run(web=WrongDecision(), selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "FAILED"


@pytest.mark.parametrize("fault", ["decision_id", "governance_audit_id", "status", "reason", "actor", "audit_action", "audit_ref"])
def test_resealed_governance_receipt_needs_current_decision_and_audit(fault: str) -> None:
    receipt, _, _ = run()
    result = receipt["journeys"]["governance"]
    if fault in {"decision_id", "governance_audit_id"}:
        result["captured"].pop(fault)
    elif fault == "status":
        result["after"]["state"]["approvals[id={record.approval_id}].status"] = "rejected"
    elif fault == "audit_action":
        result["after"]["state"]["auditRows"][0]["action"] = "決策駁回"
    elif fault == "audit_ref":
        result["audit_refs"][0]["event_id"] = "unrelated"
    else:
        result["after"]["state"]["decisions"][0][fault] = "Unrelated value"
    assert "business_journey:governance" in failing_checks(reseal(receipt))


def test_governance_caller_actor_override_blocks_before_any_write() -> None:
    scope = scope_document()
    scope["journeys"]["governance"]["writes"]["decision"]["body"]["actorName"] = "Someone else"
    receipt, web, _ = run(scope=scope, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "governance")


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_governance_missing_authored_reason_blocks_before_any_write(reason) -> None:
    scope = scope_document()
    scope["journeys"]["governance"]["writes"]["decision"]["body"]["reason"] = reason
    receipt, web, _ = run(scope=scope, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "governance")


# R15-R17: bound actor/write outcomes, with explicit offline real-service proofs.
@pytest.mark.parametrize("fault", ["primary", "missing", "duplicate_account", "comment", "receipt"])
def test_netplan_decision_actor_scope_blocks_before_any_write(fault: str) -> None:
    scope = scope_document()
    entry = scope["journeys"]["expansion"]
    body = entry["writes"]["decide"]["body"]
    if fault == "primary":
        body["actor_id"] = entry["account_ids"]["primary"]
    elif fault == "missing":
        body.pop("actor_id")
    elif fault == "duplicate_account":
        entry["account_ids"]["approver"] = entry["account_ids"]["primary"]
        body["actor_id"] = entry["account_ids"]["approver"]
    elif fault == "comment":
        body["comment"] = "Not a NetPlanDecisionPayload field"
    else:
        body["approval_receipt_id"] = "another-authority-receipt"
    receipt, web, _ = run(scope=scope, selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "expansion")


def test_netplan_positive_scope_uses_actual_decision_payload() -> None:
    from apps.api.app.routes.netplan import NetPlanDecisionPayload

    entry = journey_scopes()["expansion"]
    body = NetPlanDecisionPayload.model_validate({
        **entry["writes"]["decide"]["body"], "approval_receipt_id": entry["approval_ref"],
    })
    assert body.actor_id == entry["account_ids"]["approver"] != entry["account_ids"]["primary"]
    assert body.reason
    receipt, _, _ = run(selection=["expansion"])
    result = receipt["journeys"]["expansion"]
    assert result["status"] == "PASSED"
    approval = result["after"]["state"]["approvals"][0]
    assert approval["approval_id"] == result["captured"]["approval_id"]
    assert approval["actor_id"] == approval["approval_principal_id"] == body.actor_id
    assert approval["approval_receipt_id"] == body.approval_receipt_id


@pytest.mark.parametrize("field", ["actor_id", "approval_principal_id", "approval_receipt_id", "approval_id", "reason", "authentic_approval_verified"])
def test_netplan_durable_approval_must_match_this_named_write(field: str) -> None:
    class MisboundApproval(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/decide") and response.status == 200:
                row = self.scenario["approvals"][-1]
                row[field] = False if field == "authentic_approval_verified" else "another-value"
            return response

    receipt, _, _ = run(web=MisboundApproval(), selection=["expansion"])
    assert receipt["journeys"]["expansion"]["status"] == "FAILED"


@pytest.mark.parametrize("fault", ["lost_with_concurrent", "storeId", "subjectId", "category", "message", "correlationId", "reportId", "duplicate"])
def test_franchise_requires_the_exact_new_durable_report(fault: str) -> None:
    class MisboundReport(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/franchisee/reports") and response.status < 400:
                report = self.store["reports"][-1]
                if fault == "lost_with_concurrent":
                    self.store["reports"] = [{**report, "reportId": "unrelated-concurrent-report"}]
                elif fault == "duplicate":
                    self.store["reports"].append(deepcopy(report))
                else:
                    report[fault] = "unrelated-value"
            return response

    receipt, _, _ = run(web=MisboundReport(), selection=["franchise"])
    assert receipt["journeys"]["franchise"]["status"] == "FAILED"


@pytest.mark.parametrize("journey_id,capture", [("expansion", "approval_id"), ("franchise", "report_id")])
def test_resealed_receipt_requires_written_record_capture(journey_id: str, capture: str) -> None:
    receipt, _, _ = run()
    receipt["journeys"][journey_id]["captured"].pop(capture)
    assert f"business_journey:{journey_id}" in failing_checks(reseal(receipt))


@pytest.mark.parametrize("journey_id,field", [("expansion", "actor_id"), ("expansion", "approval_principal_id"), ("expansion", "approval_receipt_id"), ("franchise", "subjectId"), ("franchise", "storeId"), ("franchise", "message"), ("franchise", "correlationId")])
def test_resealed_receipt_requires_scoped_durable_outcome(journey_id: str, field: str) -> None:
    receipt, _, _ = run()
    key = "approvals" if journey_id == "expansion" else "reports"
    receipt["journeys"][journey_id]["after"]["state"][key][0][field] = "misbound"
    assert f"business_journey:{journey_id}" in failing_checks(reseal(receipt))


@pytest.mark.parametrize(
    "body",
    [
        {"targetOwnerName": "New offline owner", "reason": "Authorized shift handoff"},
        {"targetRoleId": "facilitiesLead", "reason": "Authorized shift handoff"},
    ],
)
def test_real_storeops_transfer_is_the_durable_authorized_outcome(body: dict[str, str]) -> None:
    from modules.opsboard.application.store_ops import StoreOpsService
    from shared.audit import InMemoryAuditLog

    audit_log = InMemoryAuditLog()
    primary_actor_id = account_id(ACTORS["operations"]["primary"])
    service = StoreOpsService(
        audit_log=audit_log,
        actor_subject_id=primary_actor_id,
    )  # OFFLINE real in-memory domain implementation
    original = service.snapshot()["issues"][0]

    class RealTransferWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self.issue = {**original, "tenantId": TENANT}

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/transfer") and response.status == 200:
                corr = kwargs["headers"]["x-correlation-id"]
                self.audit = [
                    row
                    for row in self.audit
                    if not (
                        row.get("correlation_id") == corr
                        and row.get("event_type") == "operator.store_ops.issue_transition"
                    )
                ]
                written = service.transition_issue(
                    issue_id=original["id"], action_type="transfer", payload=kwargs["body"],
                    correlation_id=corr,
                )
                latest_event = audit_log.list_events()[-1]
                self.audit.append(
                    {
                        "event_id": latest_event.event_id,
                        "event_type": latest_event.event_type,
                        "actor": primary_actor_id,
                        "action": latest_event.action,
                        "resource": latest_event.resource,
                        "outcome": latest_event.outcome,
                        "correlation_id": latest_event.correlation_id,
                        "metadata": {
                            **latest_event.metadata,
                            "tenant_id": TENANT,
                            "actor_subject_id": primary_actor_id,
                        },
                    }
                )
                self.issue = {**written["issue"], "tenantId": TENANT}
                response.payload = {
                    "issue": deepcopy(self.issue),
                    "auditEvent": deepcopy(written["auditEvent"]),
                }
            return response

    scope = scope_document()
    entry = scope["journeys"]["operations"]
    entry["records"]["issue_id"] = original["id"]
    entry["writes"]["transition"] = {"action": "transfer", "body": body}
    receipt, _, _ = run(web=RealTransferWeb(), scope=scope, selection=["operations"])
    result = receipt["journeys"]["operations"]
    assert result["status"] == "PASSED"
    actual = service.get_issue(original["id"])
    assert actual["status"] == original["status"]
    assert actual.get("history") == original.get("history")
    assert (actual["ownerRoleId"], actual["ownerName"]) != (original["ownerRoleId"], original["ownerName"])
    for owner_field in ("ownerRoleId", "ownerName"):
        assert result["after"]["state"][f"issue.{owner_field}"] == actual[owner_field]


def test_noop_transfer_blocks_before_writes_and_wrong_owner_is_not_success() -> None:
    scope = scope_document()
    entry = scope["journeys"]["operations"]
    entry["writes"]["transition"] = {
        "action": "transfer",
        "body": {"targetRoleId": "opsLead", "reason": "Authorized shift handoff"},
    }
    receipt, web, _ = run(scope=scope, selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "BLOCKED"
    _zero_writes(receipt, web, "operations")
    entry["writes"]["transition"]["body"] = {
        "targetOwnerName": "Authorized offline owner",
        "reason": "Authorized shift handoff",
    }

    class WrongOwner(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/transfer") and response.status == 200:
                self.issue["ownerName"] = "Unrelated concurrent owner"
            return response

    receipt, _, _ = run(web=WrongOwner(), scope=scope, selection=["operations"])
    assert receipt["journeys"]["operations"]["status"] == "FAILED"


@pytest.mark.parametrize("platform_event", ["recorded", "missing"])
def test_runner_reads_this_real_shell_report_after_repository_restart(platform_event: str) -> None:
    from modules.opsboard.application.shell import (
        AUDIT_EVENTS,
        FRANCHISEE_REPORTS,
        InMemoryShellRepository,
        ShellService,
    )

    repo = InMemoryShellRepository()
    service = ShellService(repository=repo)  # OFFLINE domain producer/consumer

    class RealReportWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            # The double's own event is dropped: only what the real service
            # recorded in the platform audit log is served below.
            self.write_response_audit_only.add("franchise")

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if method == "POST" and path.endswith("/franchisee/reports") and response.status < 400:
                body = kwargs["body"]
                response = Resp(200, service.franchisee_report(
                    tenant_id=TENANT, subject_id=account_id(ACTORS["franchise"]["primary"]), store_id=body["storeId"],
                    category=body["category"], message=body["message"],
                    correlation_id=kwargs["headers"]["x-correlation-id"],
                    idempotency_key=kwargs["headers"]["idempotency-key"],
                ))
                restarted = ShellService(repository=repo)
                self.store["reports"] = restarted.get_franchisee_view(
                    subject_id=account_id(ACTORS["franchise"]["primary"]), store_id=body["storeId"],
                )["reports"]
                if platform_event == "recorded":
                    self.audit.extend(event.to_dict() for event in repo.audit_log.list_events())
            return response

    receipt, _, _ = run(web=RealReportWeb(), selection=["franchise"])
    result = receipt["journeys"]["franchise"]
    assert "write:report" not in blockers(receipt, "franchise")
    checks = {c["name"]: c["ok"] for c in result["checks"]}
    assert checks["readback:written_record_identity"] is True
    assert checks["readback:durable_state_change"] is True
    # One business fact: the shell projection and the platform event share an id.
    [local] = repo.list_records(AUDIT_EVENTS)
    [platform] = repo.audit_log.list_events()
    [saved] = repo.list_records(FRANCHISEE_REPORTS)
    assert local["auditEventId"] == platform.event_id
    assert saved["message"] not in str(platform.to_dict())
    if platform_event == "recorded":
        assert result["status"] == "PASSED"
        [ref] = result["audit_refs"]
        assert ref["event_id"] == platform.event_id
        assert ref["reason_digest"] == platform.metadata["reasonDigest"]
        assert ref["reason_digest"] == bj.outcome_content_digest({"reason": saved["message"]})
        assert saved["message"] not in json.dumps(ref, ensure_ascii=False)
        assert "business_journey:franchise" not in failing_checks(receipt)
        return
    # The shell projection alone is not business audit evidence.
    assert result["status"] == "FAILED"
    assert blockers(receipt, "franchise") == {"audit:report": "audit"}
    assert result["audit_refs"] == []
    assert failing_checks(receipt) >= {"business_journey:franchise", "business_journeys:command_exit"}


def test_franchise_contract_matches_real_shell_service() -> None:
    from modules.opsboard.application.shell import ShellService

    service = ShellService()  # explicit OFFLINE in-memory implementation
    response = service.get_franchisee_view(subject_id="offline-owner", store_id="ST-0412")
    assert "auditEvents" not in response
    spec = bj.JOURNEYS_BY_ID["franchise"]
    assert bj.dig(response, spec.record_id_path) == "ST-0412"
    assert bj.dig(response, "meta.scope.storeId") == "ST-0412"
    written = service.franchisee_report(
        tenant_id=TENANT,
        subject_id="offline-owner",
        store_id="ST-0412",
        category="equipment",
        message="Offline alarm regression",
        idempotency_key="offline-report",
        correlation_id="offline-report-corr",
    )
    assert written["auditEvent"]["metadata"]["correlationId"] == "offline-report-corr"
    assert (
        service.get_franchisee_view(subject_id="offline-owner", store_id="ST-0412")["reports"][0][
            "reportId"
        ]
        == written["report"]["reportId"]
    )


# ODP-FULL-ACCEPTANCE-CALLER-261021: OFFLINE subprocess controls of the original
# Bash caller, gate CLI, runtime checks and six-journey verifier. No live proof.
_DEPLOY_GATE_BASE_RECEIPT: dict[str, Any] | None = None


def _base_deploy_gate_receipt() -> dict[str, Any]:
    global _DEPLOY_GATE_BASE_RECEIPT
    if _DEPLOY_GATE_BASE_RECEIPT is None:
        receipt, _, _ = run()  # Existing six-journey OFFLINE producer/HTTP doubles.
        _DEPLOY_GATE_BASE_RECEIPT = receipt
    return deepcopy(_DEPLOY_GATE_BASE_RECEIPT)


def _run_original_final_deploy_gate(
    tmp_path: Path,
    *,
    profile: str | None,
    receipt_case: str,
    runtime_failed: bool = False,
) -> tuple[Any, dict[str, Any], dict[str, Any], list[str]]:
    import os
    import subprocess

    from tests.ops.test_bluegreen_release import offline_scheduler_resume_context

    source = (ROOT / "product_ops/deployment/deploy_cloud_run_waji.sh").read_text()
    caller = source.index("run_locked_python delivery_toolchain/e2e/check_live_e2e_gate.py")
    branch = source.rindex('if [ -n "${ODP_DEV_SMOKE_FOREGROUND_FD:-}" ]; then', 0, caller)
    commit = source.index("\nDEPLOYMENT_COMMITTED=true\n", caller)
    actual_caller = source[branch : commit + len("\nDEPLOYMENT_COMMITTED=true\n")]
    trap_start = source.index("handle_deployment_exit() {")
    trap_end = source.index("trap handle_deployment_exit EXIT", trap_start)
    actual_trap = source[trap_start : trap_end + len("trap handle_deployment_exit EXIT")]
    digest_export = next(
        line for line in source.splitlines()
        if line.startswith("export ODP_RELEASE_MANIFEST_DIGEST=")
    )

    receipt_path = tmp_path / "offline six journey receipt.json"
    if receipt_case == "malformed":
        receipt_path.write_text("{malformed")
    elif receipt_case not in {"missing-env", "missing-file"}:
        receipt = _base_deploy_gate_receipt()
        if receipt_case == "other-sha":
            receipt["source_sha"] = receipt["release"]["release_sha"] = "c" * 40
        elif receipt_case == "other-digest":
            receipt["release"]["manifest_digest"] = "sha256:" + "0" * 64
        elif receipt_case == "missing-journey":
            receipt["journeys"].pop("franchise")
        elif receipt_case == "offline-marker":
            receipt["offline_fixture"] = True
        receipt_path.write_text(json.dumps(reseal(receipt)))

    # The bridge replaces only network/worker boundaries with existing doubles.
    # It executes the original gate main/evaluator/verifier/exit rule unchanged.
    driver = tmp_path / "offline_gate_driver.py"
    driver.write_text(r'''
import json
import os
from pathlib import Path
import socket
import sys

root = Path(os.environ["PYTHONPATH"])
sys.path.insert(0, str(root))
import importlib.util

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod

fixtures = load_mod(
    "offline_original_deploy_gate_fixtures", root / "tests/e2e/test_live_e2e_gate.py"
)
gate = fixtures.gate
profile = os.environ.get("ODP_RELEASE_PROFILE", "full") or "full"
web = fixtures.passing_web_http()
routes = fixtures.live_routes()
if profile in {"core-ops", "dev-admin"}:
    limited = load_mod(
        "offline_original_limited_gate_fixtures", root / "tests/e2e/test_live_e2e_gate_dev_admin.py"
    )
    if profile == "core-ops":
        routes = limited.core_ops_api()
    else:
        routes = limited.api_routes()
        web = limited.AdminWeb(limited.web_routes())
        os.environ[gate.DEV_ADMIN_USERNAME_ENV] = limited.USERNAME
        os.environ[gate.DEV_ADMIN_PASSWORD_ENV] = limited.PASSWORD
        os.environ[gate.DEV_ADMIN_DENIED_ROLE_ENV] = limited.DENIED_ROLE
if os.environ.get("TEST_RUNTIME_FAILED") == "true":
    routes["anon GET /readiness"] = fixtures.response(503, {})

def no_network(*args, **kwargs):
    raise AssertionError("OFFLINE caller regression attempted a network connection")

socket.create_connection = no_network
gate.UrllibHttpClient = lambda *args, **kwargs: fixtures.FakeHttp(routes)
gate.CloudRunWorkerDriver = lambda **kwargs: fixtures.FakeWorkerDriver()
gate._web_client = lambda *args, **kwargs: web
gate.time.time = lambda: 1  # Same deterministic correlation as the original fixtures.
original_evaluate = gate.evaluate_gate
observed = {"argv": sys.argv[1:], "original_evaluator": original_evaluate.__code__.co_filename,
            "original_verifier": gate.business_journeys.verify_receipt.__code__.co_filename}

def observe(config, **kwargs):
    observed.update(expected_sha=config.expected_sha, expected_manifest_digest=config.expected_manifest_digest,
                    profile=config.release_profile)
    clock = fixtures.FakeClock()
    return original_evaluate(config, **kwargs, monotonic=clock.monotonic, sleep=clock.sleep)

gate.evaluate_gate = observe
assert sys.argv[1] == "delivery_toolchain/e2e/check_live_e2e_gate.py"
code = gate.main(sys.argv[2:])
observed["gate_exit"] = code
Path(os.environ["TEST_OBSERVED"]).write_text(json.dumps(observed))
raise SystemExit(code)
''')
    events = tmp_path / "events.txt"
    output = tmp_path / "actual gate report.json"
    observed = tmp_path / "observed.json"
    # Only external recovery operations are doubled. The EXIT handler and its
    # committed-state condition are the exact original shipped Bash function.
    harness = r'''
set -euo pipefail
source "$OFFLINE_RELEASE_OWNER"
DEPLOYMENT_COMMITTED=false
ROLLBACK_ARMED=true
SCHEDULER_ROLLBACK_ARMED=true
release_recovery_mode() { printf 'rollback'; }
cleanup() { printf 'cleanup committed=%s\n' "$DEPLOYMENT_COMMITTED" >> "$TEST_EVENTS"; }
run_locked_python() { "$TEST_PYTHON" "$TEST_GATE_DRIVER" "$@"; }
'''
    harness += actual_trap + "\n" + digest_export + "\n" + actual_caller
    harness += '\nprintf "commit reached\\n" >> "$TEST_EVENTS"\n'
    pycache_dir = tmp_path.parent / "deploy-gate-pycache"
    pycache_dir.mkdir(parents=True, exist_ok=True)
    environment = {
        "PATH": os.defpath,
        "PYTHONPATH": str(ROOT),
        "PYTHONPYCACHEPREFIX": str(pycache_dir),
        "TMPDIR": str(tmp_path),
        "TEST_PYTHON": sys.executable,
        "TEST_GATE_DRIVER": str(driver),
        "TEST_EVENTS": str(events),
        "TEST_OBSERVED": str(observed),
        "TEST_RUNTIME_FAILED": str(runtime_failed).lower(),
        "LIVE_E2E_API_URL": fixtures.API_URL,
        "LIVE_E2E_WEB_URL": fixtures.WEB_URL,
        "LIVE_E2E_DEPLOYMENT_MODE": "dev",
        "ODAY_RELEASE_SHA": SHA,
        "MANIFEST_DIGEST": DIGEST,
        "WORKER_CANDIDATE_JOB": "offline-worker",
        "GCP_REGION": "offline-region",
        "GCP_PROJECT": "offline-project",
        "LIVE_E2E_REPORT": str(output),
        "ODP_OPERATOR_SMOKE_BEARER_TOKEN": "offline-operator-token",
        "ODP_OPERATOR_SMOKE_ROLE": "ops_admin",
        "ODP_API_INVOKER_TOKEN": "offline-transport-token",
        "ODP_EXTERNAL_PROVIDER_MODE": "disabled" if profile in {"core-ops", "dev-admin"} else "live",
        "API_SERVICE": "offline-api",
        "WEB_SERVICE": "offline-web",
        "API_TRAFFIC_SNAPSHOT": "offline-api-before.json",
        "WEB_TRAFFIC_SNAPSHOT": "offline-web-before.json",
    }
    # Only the external cloud tools are doubled. Resume and rollback execute
    # the shipped owner against real jobs-smoke reports and stateful readbacks.
    environment.update(offline_scheduler_resume_context(
        tmp_path / "release-tools", project="offline-project", region="offline-region", release_sha=SHA,
        worker_job="offline-worker", scheduler_job="offline-scheduler",
        worker_trigger="offline-worker-schedule", scheduler_trigger="offline-scheduler-schedule",
    ))
    environment["OFFLINE_ROLLBACK_SERVICE"] = environment["API_SERVICE"]
    environment["OFFLINE_ROLLBACK_EVENTS"] = str(events)
    if profile is not None:
        environment["ODP_RELEASE_PROFILE"] = profile
    if receipt_case != "missing-env":
        environment["ODP_LIVE_BUSINESS_JOURNEY_RECEIPT"] = str(receipt_path)
    result = subprocess.run(
        ["bash", "-c", harness], cwd=ROOT, env=environment,
        # Hang guard only: dozens of child processes took about 60s on a busy host.
        capture_output=True, text=True, check=False, timeout=180,
    )
    cloud = json.loads(Path(environment["RELEASE_CLOUD_STATE"]).read_text())
    observations = json.loads(observed.read_text())
    observations["offline_scheduler_targets"] = {
        name: {"state": value["state"], "uri": value["httpTarget"]["uri"]}
        for name, value in cloud["triggers"].items()
    }
    observations["offline_service_traffic"] = {
        name: value["status"]["traffic"] for name, value in cloud["services"].items()
    }
    return (
        result, json.loads(output.read_text()), observations,
        events.read_text().splitlines(),
    )


@pytest.mark.parametrize(
    ("profile", "receipt_case", "runtime_failed", "passes", "full_status"),
    [
        (None, "missing-env", False, False, "BLOCKED"),
        ("", "missing-env", False, False, "BLOCKED"),
        ("full", "missing-file", False, False, "BLOCKED"),
        ("full", "malformed", False, False, "BLOCKED"),
        ("full", "other-sha", False, False, "BLOCKED"),
        ("full", "other-digest", False, False, "BLOCKED"),
        ("full", "missing-journey", False, False, "BLOCKED"),
        ("full", "offline-marker", False, False, "BLOCKED"),
        (None, "valid", False, True, "PASSED"),
        ("full", "valid", False, True, "PASSED"),
        ("full", "valid", True, False, "BLOCKED"),
        ("core-ops", "missing-env", False, True, "NOT_ADMITTED"),
        ("dev-admin", "missing-env", False, True, "NOT_ADMITTED"),
        ("core-ops", "missing-env", True, False, "NOT_ADMITTED"),
    ],
    ids=[
        "default-full-missing", "empty-default-full-missing", "full-missing-file",
        "full-malformed", "full-other-sha", "full-other-digest", "full-incomplete",
        "full-offline", "default-full-valid", "full-valid", "full-runtime-failure",
        "core-ops-runtime-pass", "dev-admin-runtime-pass", "core-ops-runtime-failure",
    ],
)
def test_original_deploy_caller_requires_full_verdict_before_commit(
    tmp_path: Path, record_property: Any, profile: str | None, receipt_case: str,
    runtime_failed: bool, passes: bool, full_status: str,
) -> None:
    result, report, observed, events = _run_original_final_deploy_gate(
        tmp_path, profile=profile, receipt_case=receipt_case, runtime_failed=runtime_failed,
    )
    full = (profile or "full") == "full"
    assert ("--require-full-acceptance" in observed["argv"]) is full
    assert observed["profile"] == (profile or "full")
    assert observed["expected_sha"] == SHA
    assert observed["expected_manifest_digest"] == DIGEST
    assert observed["original_evaluator"] == str(ROOT / "delivery_toolchain/e2e/check_live_e2e_gate.py")
    assert observed["original_verifier"] == str(RUNNER)
    assert report["ok"] is (not runtime_failed), report["blockers"]
    assert report["full_acceptance"]["status"] == full_status
    assert report["release_profile"]["full_product_acceptance_claimed"] is (full_status == "PASSED")
    assert result.returncode == observed["gate_exit"] == (0 if passes else 1), result.stderr
    assert events == (
        ["commit reached", "cleanup committed=true"] if passes
        else ["rollback", "cleanup committed=false"]
    )
    targets = observed["offline_scheduler_targets"]
    assert targets["offline-worker-schedule"]["state"] == "ENABLED"
    assert targets["offline-scheduler-schedule"]["state"] == "PAUSED"
    for kind in ("worker", "scheduler"):
        job = f"offline-{kind}" if passes else f"{kind}-old"
        assert targets[f"offline-{kind}-schedule"]["uri"].endswith(f"/jobs/{job}:run")
    for kind in ("api", "web"):
        service = f"offline-{kind}"
        assert observed["offline_service_traffic"][service] == [
            {"revisionName": service + ("-new" if passes else "-old"), "percent": 100}
        ]
    record_property("original_deploy_full_acceptance_caller", json.dumps({
        **observed, "receipt_case": receipt_case, "offline_regression_only": True,
        "runtime_ok": report["ok"], "full_status": full_status, "events": events,
    }, sort_keys=True))


# ---------------------------------------------------------------------------
# SIMULATED business-role invitation, acceptance, principal & store-scope tests
# ---------------------------------------------------------------------------

from shared.identity import invitation_provenance as inv_prov  # noqa: E402

SIM_ISSUER_ID = "00000000-0000-4000-8000-000000000001"
SIM_INVITE_TS = "2026-10-08T05:00:00+00:00"
SIM_ACCEPT_TS = "2026-10-08T05:15:00+00:00"
SIM_EXPIRES_TS = "2026-10-08T06:00:00+00:00"

SIMULATED_SEVEN_ACTORS: dict[str, tuple[list[str], list[str]]] = {
    "sim-ops-mgr": (["operations_manager"], []),
    "sim-pricing-mgr": (["marketing_manager", "pricing_manager"], []),
    "sim-expansion-user": (["expansion_user"], []),
    "sim-site-reviewer": (["site_reviewer"], []),
    "sim-exec-approver": (["executive"], []),
    "sim-franchisee-s1": (["franchisee"], ["ST-0412"]),
    "sim-viewer-denied": (["operator_viewer"], []),
}


def _sim_scope_axes(
    tenant_id: str = TENANT,
    *,
    store_ids: list[str] | None = None,
    clearance: str = "CONFIDENTIAL",
) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "brand_ids": [],
        "region_ids": [],
        "store_ids": sorted(store_ids or []),
        "assigned_area_ids": [],
        "heat_zone_ids": [],
        "modules": [],
        "clearance": clearance,
    }


def _make_simulated_actor_bundle(
    username: str,
    roles: list[str],
    *,
    store_ids: list[str] | None = None,
    tenant_id: str = TENANT,
    issuer_id: str = SIM_ISSUER_ID,
    seed: str = "",
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    acct = account_id(f"sim:{seed}:{username}" if seed else username)
    inv_id = str(uuid5(NAMESPACE_DNS, f"sim-inv:{seed}:{username}"))
    issue_event_id = str(uuid5(NAMESPACE_DNS, f"sim-issue:{seed}:{username}"))
    accept_event_id = str(uuid5(NAMESPACE_DNS, f"sim-accept:{seed}:{username}"))
    sorted_roles = sorted(roles)
    op_scope = _sim_scope_axes(tenant_id, store_ids=store_ids)
    preset_scope = {
        "kind": "operator-account-v1",
        "username": username,
        "display_name": f"SIMULATED {username}",
        "scope": op_scope,
        "must_change": True,
    }
    record = {
        "subject_id": acct,
        "username": username,
        "email": f"{username}@simulated.invalid",
        "name": f"SIMULATED {username}",
        "roles": list(sorted_roles),
        "scope": op_scope,
        "status": "active",
        "updated_by": issuer_id,
    }
    events = [
        {
            "event_id": issue_event_id,
            "event_type": "identity.account.invite",
            "action": "IDENTITY_ACCOUNT_INVITE",
            "outcome": "success",
            "actor": issuer_id,
            "resource": f"identity.invitation:{inv_id}",
            "correlation_id": f"identity-invitation-{inv_id}",
            "timestamp": SIM_INVITE_TS,
            "metadata": {
                "tenant_id": tenant_id,
                "invitation_id": inv_id,
                "preset_roles": list(sorted_roles),
                "preset_scope": preset_scope,
                "expires_at": SIM_EXPIRES_TS,
                "reason": "SIMULATED offline regression onboarding",
            },
        },
        {
            "event_id": accept_event_id,
            "event_type": "identity.account.accept",
            "action": "IDENTITY_ACCOUNT_ACCEPT",
            "outcome": "success",
            "actor": acct,
            "resource": f"identity.invitation:{inv_id}",
            "correlation_id": f"identity-invitation-{inv_id}",
            "timestamp": SIM_ACCEPT_TS,
            "metadata": {
                "tenant_id": tenant_id,
                "invitation_id": inv_id,
                "account_id": acct,
                "subject_id": acct,
                "roles": list(sorted_roles),
                "scope": op_scope,
                "status": "active",
                "must_change": True,
            },
        },
    ]
    principal = {
        "account_id": acct,
        "tenant_id": tenant_id,
        "roles": list(sorted_roles),
    }
    return record, events, principal


DEV_ADMIN_MANIFEST = manifest("dev-admin")
DEV_ADMIN_DIGEST = DEV_ADMIN_MANIFEST["manifest_digest"]
#: SIMULATED provenance admits no ``regional_supervisor``, so operations is denied
#: with another role the journey names.
SIMULATED_ACTORS: dict[str, dict[str, str]] = {
    **ACTORS,
    "operations": {**ACTORS["operations"], "denied": "pricing.analyst"},
}
FOREIGN_SIM_ISSUER_ID = "00000000-0000-4000-8000-000000000002"


def simulated_identity_readback(
    digest: str = DIGEST,
    *,
    tenant: str = TENANT,
    roles: dict[str, frozenset[str]] | None = None,
) -> bj.IdentityProvenanceReadback:
    """The identity rows one tenant holds, as its own administration reads serve them.

    Like the real tenant-scoped reads, they never include the other tenant's accounts.
    """
    users: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    principals: dict[str, dict[str, Any]] = {}
    names = {name for slots in SIMULATED_ACTORS.values() for name in slots.values()}
    for name in sorted({*names, "sim-viewer-denied"}):
        if tenant_of(name) != tenant:
            continue
        held = (roles or {}).get(name, ACCOUNTS[name])
        record, issued, principal = _make_simulated_actor_bundle(
            name,
            sorted(held),
            store_ids=["ST-0412"] if "franchisee" in held else [],
            tenant_id=tenant,
            issuer_id=SIM_ISSUER_ID if tenant == TENANT else FOREIGN_SIM_ISSUER_ID,
        )
        users.append(record)
        events.extend(issued)
        principals[record["subject_id"]] = principal
    return bj.IdentityProvenanceReadback(
        release_sha=SHA,
        manifest_digest=digest,
        evidence_class=bj.EVIDENCE_SIMULATED,
        tenant_id=tenant,
        users=users,
        audit_events=events,
        principals=principals,
    )


def simulated_six_journey_inputs(
    digest: str = DIGEST,
) -> tuple[dict[str, Any], dict[str, str], bj.IdentityProvenanceReadback]:
    """SIMULATED scope and credentials, plus the identity rows the simulation tenant holds."""
    scope = scope_document()
    scope["evidence_class"] = bj.EVIDENCE_SIMULATED
    scope["manifest_digest"] = digest
    for jid, slots in SIMULATED_ACTORS.items():
        scope["journeys"][jid]["actors"] = dict(slots)
        scope["journeys"][jid]["account_ids"] = {s: account_id(n) for s, n in slots.items()}
    env = {
        **credential_env(SIMULATED_ACTORS),
        bj.IDENTITY_READER_USERNAME_ENV: "dev.admin",
        bj.IDENTITY_READER_PASSWORD_ENV: password_for("dev.admin"),
        bj.FOREIGN_IDENTITY_READER_USERNAME_ENV: "foreign.admin",
        bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV: password_for("foreign.admin"),
    }
    return scope, env, simulated_identity_readback(digest)


def run_simulated(
    web: BusinessWeb | None = None,
    *,
    served: dict[str, Any] | None = None,
    **overrides: Any,
) -> tuple[dict[str, Any], BusinessWeb, Any]:
    """Run SIMULATED against an offline double of a ``dev-admin`` Dev release."""
    scope, env, readback = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    web = web or BusinessWeb()
    web.release_identity.update({
        "release_profile": "dev-admin", "web_release_profile": "dev-admin",
        "manifest_digest": DEV_ADMIN_DIGEST, "web_manifest_digest": DEV_ADMIN_DIGEST,
        **(served or {}),
    })
    return run(web, **{
        "manifest_doc": DEV_ADMIN_MANIFEST,
        "expected_digest": DEV_ADMIN_DIGEST,
        "scope": scope,
        "environ": env,
        "evidence_class": bj.EVIDENCE_SIMULATED,
        "api": RuntimeApi(profile="dev-admin", digest=DEV_ADMIN_DIGEST),
        "identity_provenance": readback,
        "foreign_identity_provenance": simulated_identity_readback(
            DEV_ADMIN_DIGEST, tenant=FOREIGN_TENANT),
        **overrides,
    })


def assert_simulated_blocked_without_effects(
    receipt: dict[str, Any], web: BusinessWeb, journeys: Any = bj.JOURNEY_IDS
) -> None:
    for jid in journeys:
        row = receipt["journeys"][jid]
        assert row["status"] == bj.STATUS_BLOCKED, (jid, row["blockers"])
        assert row["preflight_passed"] is False
        assert row["requests"]["business_writes"] == 0
        assert row["requests"]["worker_or_provider_triggers"] == 0
        assert row["audit_refs"] == row["job_refs"] == row["ui_checks"] == []
    if tuple(journeys) == bj.JOURNEY_IDS:
        assert web.business_writes == []


def test_seven_simulated_business_roles_verified_while_pure_admin_predicate_stays_admin_only() -> None:
    for username, (roles, stores) in SIMULATED_SEVEN_ACTORS.items():
        record, events, principal = _make_simulated_actor_bundle(
            username, roles, store_ids=stores, seed="unit-seven"
        )
        # Pure-admin predicate must remain strictly pure-admin-only.
        assert inv_prov.invitation_provenance(
            record,
            events,
            expected_roles=["platform_admin"],
            expected_scope={
                "tenant_id": TENANT,
                "clearance": "CONFIDENTIAL",
                **{axis: [] for axis in inv_prov.SCOPE_AXES},
            },
        ) is None

        res = inv_prov.verify_business_invitation_provenance(
            record,
            events,
            principal=principal,
            expected_tenant_id=TENANT,
            foreign_tenant_id=FOREIGN_TENANT,
            expected_account_id=record["subject_id"],
            expected_username=username,
            required_any_roles=roles,
            required_store_ids=stores,
            forbidden_store_ids=("ST-0999",),
            require_explicit_store_scope=("franchisee" in roles),
        )
        assert res.ok is True, (username, res.failures)
        assert res.failures == ()
        assert res.provenance is not None
        assert res.provenance["mode"] == "operator-invitation"
        assert res.provenance["account_id"] == record["subject_id"]
        assert res.provenance["username"] == username
        assert res.provenance["tenant_id"] == TENANT
        assert res.provenance["roles"] == sorted(roles)
        assert res.provenance["store_ids"] == sorted(stores)
        assert res.provenance["store_scoped"] is bool(stores)
        assert res.provenance["invitation_id"] == events[0]["metadata"]["invitation_id"]
        assert res.provenance["issue_event_id"] == events[0]["event_id"]
        assert res.provenance["accept_event_id"] == events[1]["event_id"]
        assert res.provenance["issuer_account_id"] == SIM_ISSUER_ID


def test_simulated_dev_admin_release_executes_through_the_live_runner() -> None:
    """Same runner, real writes and audit; all six pass and none of it is acceptance."""
    ui = OfflineUi()
    receipt, web, api = run_simulated(ui=ui)

    assert receipt["summary"]["statuses"] == {
        j: "PASSED" for j in bj.JOURNEY_IDS
    }, {j: receipt["journeys"][j]["blockers"] for j in bj.JOURNEY_IDS}
    assert receipt["evidence_class"] == bj.EVIDENCE_SIMULATED
    assert receipt["release"]["sealed_release_profile"] == "dev-admin"
    assert receipt["release"]["full_profile_admitted"] is False
    assert receipt["release"]["api_identity"]["release_profile_valid"] is True
    assert receipt["summary"]["full_acceptance_eligible"] is False
    assert receipt["command"] == {
        "argv": [bj.RUNNER_PATH, "--evidence-class", "SIMULATED"], "exit_code": 0,
    }
    assert receipt["complete_selection"] is True
    assert api.calls == [f"GET {bj.RELEASE_IDENTITY_PATH}"] and ui.calls
    assert web.issue["status"] == "triaged" and web.scenario["status"] == "approved"
    assert receipt["journeys"]["growth"]["job_refs"]
    for jid in bj.JOURNEY_IDS:
        row = receipt["journeys"][jid]
        assert row["preflight_passed"] is True and row["requests"]["business_writes"] > 0
        assert row["audit_refs"] and all(ref["event_id"] for ref in row["audit_refs"])
        assert row["release_identity"]["manifest_digest"] == DEV_ADMIN_DIGEST
        for slot in bj.JOURNEYS_BY_ID[jid].actors:
            entry = row["actor"]["invitation_provenance"][slot]
            foreign = slot in bj.FOREIGN_ACTOR_SLOTS
            assert entry["status"] == "VERIFIED"
            assert entry["tenant_id"] == (FOREIGN_TENANT if foreign else TENANT)
            assert entry["evidence_class"] == bj.EVIDENCE_SIMULATED
            assert entry["issuer_account_id"] == (
                FOREIGN_SIM_ISSUER_ID if foreign else SIM_ISSUER_ID)
    assert receipt["journeys"]["franchise"]["actor"]["invitation_provenance"]["primary"][
        "store_ids"] == ["ST-0412"]

    # Each administrator only signs in and reads; it never writes.
    reads = [
        ("GET", "/auth/session"), ("GET", bj.PRINCIPAL_PATH),
        ("GET", bj.USER_ADMIN_PROBE_PATH), ("GET", bj.IDENTITY_AUDIT_PATH),
        ("GET", bj.RELEASE_IDENTITY_PATH),
    ]
    assert [(m, p) for m, p, who in web.calls if who == "dev.admin"] == reads * 6
    # The foreign administrator is used by operations and governance alone.
    assert [(m, p) for m, p, who in web.calls if who == "foreign.admin"] == reads * 2
    for name in ("dev.admin", "foreign.admin"):
        assert password_for(name) not in json.dumps(receipt)


def test_simulated_partial_selection_exits_zero_without_acceptance() -> None:
    receipt, _, _ = run_simulated(selection=["operations", "governance"])
    assert receipt["summary"]["status"] == "PASSED"
    assert receipt["command"]["exit_code"] == 0
    assert receipt["complete_selection"] is False
    assert receipt["summary"]["full_acceptance_eligible"] is False


def test_live_run_is_not_limited_to_the_simulation_tenant_and_reads_no_identity_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bj, "SIMULATED_TENANT_ID", str(uuid4()))
    receipt, web, _ = run()
    assert receipt["summary"]["status"] == "PASSED"
    assert not [
        c for c in web.calls
        if c[2] in {"dev.admin", "foreign.admin"} or c[1] == bj.IDENTITY_AUDIT_PATH
    ]
    assert all("invitation_provenance" not in r["actor"] for r in receipt["journeys"].values())


@pytest.mark.parametrize("profile", ["full", "core-ops"])
def test_simulated_never_executes_on_a_release_that_is_not_confined_to_dev(profile: str) -> None:
    document = manifest(profile)
    digest = document["manifest_digest"]
    scope, env, _ = simulated_six_journey_inputs(digest)
    receipt, web, api = run_simulated(
        manifest_doc=document, expected_digest=digest, scope=scope, environ=env,
        caller_profile="dev-admin",
    )
    assert set(receipt["summary"]["statuses"].values()) == {
        "BLOCKED" if profile == "full" else "NOT_ADMITTED"
    }
    assert web.calls == api.calls == []


@pytest.mark.parametrize("field,value", [
    ("sha", "c" * 40), ("profile", "full"), ("profile", "core-ops"),
    ("valid", False), ("valid", "true"), ("digest", "sha256:" + "0" * 64),
])
def test_simulated_refuses_a_drifted_api_identity_before_any_sign_in(
    field: str, value: Any
) -> None:
    api = RuntimeApi(**{"profile": "dev-admin", "digest": DEV_ADMIN_DIGEST, field: value})
    receipt, web, _ = run_simulated(api=api)
    assert web.calls == []
    assert_simulated_blocked_without_effects(receipt, web)


@pytest.mark.parametrize("field,value", [
    ("release_sha", "c" * 40), ("release_profile", "full"), ("release_profile_valid", False),
    ("manifest_digest", DIGEST), ("web_release_sha", "c" * 40),
    ("web_release_profile", "full"), ("web_manifest_digest", DIGEST), ("manifest_digest", None),
])
def test_simulated_refuses_a_drifted_bff_identity_with_zero_writes(field: str, value: Any) -> None:
    receipt, web, _ = run_simulated(served={field: value})
    assert_simulated_blocked_without_effects(receipt, web)
    assert all("runtime:bff_release_binding" in blockers(receipt, j) for j in bj.JOURNEY_IDS)


def test_simulated_refuses_any_other_tenant_before_sign_in() -> None:
    scope, _, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    for entry in scope["journeys"].values():
        entry["tenant_id"] = "7d3c1a9e-5b2f-4c8d-9e1a-2b3c4d5e6f70"
    receipt, web, _ = run_simulated(scope=scope)
    assert web.calls == []
    assert_simulated_blocked_without_effects(receipt, web)
    assert all("preflight:simulated_tenant" in blockers(receipt, j) for j in bj.JOURNEY_IDS)


def test_simulated_tenant_is_confirmed_by_each_principal_not_by_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for slots in SIMULATED_ACTORS.values():
        monkeypatch.setitem(ACCOUNT_TENANTS, slots["denied"], FOREIGN_TENANT)
    scope, env, readback = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    receipt, web, _ = run_simulated(scope=scope, environ=env, identity_provenance=readback)
    assert_simulated_blocked_without_effects(receipt, web)
    assert all("actor:denied_authoritative_roles" in blockers(receipt, j) for j in bj.JOURNEY_IDS)


@pytest.mark.parametrize("fault,check", [
    ("no_credential", "identity_reader:credential"),
    ("wrong_password", "identity_reader:password_login"),
    ("not_admin", "identity_reader:principal"),
    ("other_tenant", "identity_reader:principal"),
    ("users_refused", "identity_reader:readback"),
    ("audit_refused", "identity_reader:readback"),
    ("audit_malformed", "identity_reader:readback"),
    ("no_records", "preflight:business_invitation"),
    ("no_events", "preflight:business_invitation"),
])
def test_simulated_missing_or_untrusted_identity_readback_sends_no_write(
    fault: str, check: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FaultWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if fault == "users_refused" and path == bj.USER_ADMIN_PROBE_PATH:
                return Resp(403, {})
            if fault == "audit_refused" and path == bj.IDENTITY_AUDIT_PATH:
                return Resp(503, {})
            if fault == "audit_malformed" and path == bj.IDENTITY_AUDIT_PATH:
                return Resp(200, {"events": ["not-an-event"]})
            return response

    web = FaultWeb()
    _, env, readback = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    if fault == "no_credential":
        env.pop(bj.IDENTITY_READER_PASSWORD_ENV)
    elif fault == "wrong_password":
        env[bj.IDENTITY_READER_PASSWORD_ENV] = "wrong"
    elif fault == "not_admin":
        web.admins.clear()
        web.account_roles["dev.admin"] = frozenset({"executive"})
    elif fault == "other_tenant":
        monkeypatch.setitem(ACCOUNT_TENANTS, "dev.admin", FOREIGN_TENANT)
    elif fault == "no_records":
        readback = replace(readback, users=[])
    elif fault == "no_events":
        readback = replace(readback, audit_events=[])
    receipt, web, _ = run_simulated(web, environ=env, identity_provenance=readback)
    assert_simulated_blocked_without_effects(receipt, web)
    for jid in bj.JOURNEY_IDS:
        assert check in blockers(receipt, jid)
        assert "preflight:business_invitation" in blockers(receipt, jid)
        assert "preflight:business_store_scope" in blockers(receipt, jid)


def test_simulated_platform_admin_cannot_fill_a_business_slot() -> None:
    # 1. The reader itself named as the operations actor.
    scope, env, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    scope["journeys"]["operations"]["actors"]["primary"] = "dev.admin"
    scope["journeys"]["operations"]["account_ids"]["primary"] = account_id("dev.admin")
    prefix = bj.JOURNEYS_BY_ID["operations"].env_prefix("primary")
    env[f"{prefix}_USERNAME"] = "dev.admin"
    env[f"{prefix}_PASSWORD"] = password_for("dev.admin")
    receipt, web, _ = run_simulated(scope=scope, environ=env, selection=["operations"])
    assert_simulated_blocked_without_effects(receipt, web, ("operations",))
    assert web.business_writes == []
    assert "actor:primary_authoritative_roles" in blockers(receipt, "operations")

    # 2. A business account that also holds platform_admin.
    web = BusinessWeb()
    web.admins.add("ops.manager")
    receipt, web, _ = run_simulated(web, selection=["operations"])
    assert_simulated_blocked_without_effects(receipt, web, ("operations",))
    assert web.business_writes == []

    # 3. A business account used as the identity reader.
    _, env, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    env[bj.IDENTITY_READER_USERNAME_ENV] = "ops.manager"
    env[bj.IDENTITY_READER_PASSWORD_ENV] = password_for("ops.manager")
    receipt, web, _ = run_simulated(environ=env, selection=["operations"])
    assert_simulated_blocked_without_effects(receipt, web, ("operations",))
    assert "identity_reader:principal" in blockers(receipt, "operations")
    assert web.business_writes == []


def test_simulated_identity_reader_reuses_the_live_gate_account_inputs() -> None:
    assert bj.IDENTITY_READER_USERNAME_ENV == fixtures.gate.DEV_ADMIN_USERNAME_ENV
    assert bj.IDENTITY_READER_PASSWORD_ENV == fixtures.gate.DEV_ADMIN_PASSWORD_ENV


@pytest.mark.parametrize("environment,valid", [
    ("dev", True), ("staging", False), ("production", False), ("", False), ("e2e", False),
])
def test_dev_admin_profile_is_only_served_as_valid_by_a_dev_deployment(
    environment: str, valid: bool
) -> None:
    """Why ``dev-admin`` plus ``release_profile_valid`` proves the environment."""
    from apps.api.oday_api.runtime_mode import release_profile

    served = release_profile({"ODP_DEPLOY_ENV": environment, "ODP_RELEASE_PROFILE": "dev-admin"})
    assert served["name"] == "dev-admin" and served["valid"] is valid
    if environment:
        assert (release_manifest.release_profile_errors(
            DEV_ADMIN_MANIFEST, environment=environment) == []) is valid


def _provenance_runner(jid: str, seen: dict[tuple[str, str], str] | None = None) -> Any:
    scope, _, _ = simulated_six_journey_inputs()
    spec = bj.JOURNEYS_BY_ID[jid]
    parsed, problems = bj.journey_scope(spec, scope["journeys"][jid])
    assert parsed is not None and problems == []
    return bj.JourneyRunner(
        spec, web=BusinessWeb(), web_origin=WEB_ORIGIN, scope=parsed,
        binding=bj.bind_release(FULL_MANIFEST, expected_sha=SHA, expected_digest=DIGEST),
        credentials={}, run_id="offline", result=bj.JourneyResult(jid, spec.selector),
        evidence_class=bj.EVIDENCE_SIMULATED, seen_invitation_bindings=seen,
    )


@pytest.mark.parametrize("jid", ["operations", "growth", "expansion", "intake"])
def test_simulated_runner_rejects_operator_viewer_denied_slot_outside_journey_spec(jid: str) -> None:
    scope, env, readback = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    viewer = account_id("sim-viewer-denied")
    scope["journeys"][jid]["actors"]["denied"] = "sim-viewer-denied"
    scope["journeys"][jid]["account_ids"]["denied"] = viewer
    prefix = bj.JOURNEYS_BY_ID[jid].env_prefix("denied")
    env[f"{prefix}_USERNAME"] = "sim-viewer-denied"
    env[f"{prefix}_PASSWORD"] = password_for("sim-viewer-denied")
    receipt, web, _ = run_simulated(scope=scope, environ=env, selection=[jid])
    assert_simulated_blocked_without_effects(receipt, web, (jid,))
    assert web.business_writes == []
    assert "actor:denied_authoritative_roles" in blockers(receipt, jid)

    # The provenance judgement refuses the same account on its own.
    runner = _provenance_runner(jid)
    runner.scope.account_ids["denied"] = viewer
    runner.scope.actors["denied"] = "sim-viewer-denied"
    assert runner.verify_business_invitation_provenance(
        replace(readback, manifest_digest=DIGEST)) is False
    entry = runner.result.actor["invitation_provenance"]["denied"]
    assert {"expected_role_missing", "denied_role_not_in_journey_spec"} <= set(entry["failures"])
    assert entry["missing_evidence"] == ["denied_role_not_in_journey_spec"]
    assert entry["responsible_owner"] == bj.SIMULATED_ACCEPTANCE_OWNER


@pytest.mark.parametrize(
    ("mutation", "expected_failure"),
    [
        ("missing_invite", "invite_event_missing"),
        ("missing_accept", "accept_event_missing"),
        ("missing_principal", "principal_readback_missing"),
        ("duplicate_invite", "duplicate_invite_event"),
        ("duplicate_accept", "duplicate_accept_event"),
        ("revoked", "invitation_revoked"),
        ("fake_bootstrap", "bootstrap_event_forbidden"),
        ("post_invite_roles_updated", "post_invite_mutation_present"),
        ("issuer_is_self", "issuer_mismatch"),
        ("updated_by_mismatch", "issuer_mismatch"),
        ("must_change_false", "preset_scope_invalid"),
        ("pure_admin_preset_shape", "preset_scope_invalid"),
        ("naive_timestamp", "invitation_timestamps_invalid"),
        ("expired_accept", "invitation_timestamps_invalid"),
        ("includes_platform_admin", "platform_admin_forbidden"),
        ("disallowed_role", "disallowed_business_role"),
        ("principal_role_drift", "principal_roles_mismatch"),
        ("cross_tenant_record", "cross_tenant_record"),
        ("cross_tenant_principal", "cross_tenant_principal"),
        ("franchisee_missing_store", "store_scope_missing"),
        ("franchisee_wrong_store", "store_scope_mismatch"),
        ("franchisee_cross_store", "cross_store_scope"),
    ],
)
def test_business_invitation_provenance_fails_closed_on_each_defect(
    mutation: str, expected_failure: str
) -> None:
    is_franchise = mutation.startswith("franchisee_")
    username = "sim-franchisee-s1" if is_franchise else "sim-ops-mgr"
    roles = ["franchisee"] if is_franchise else ["operations_manager"]
    stores = ["ST-0412"] if is_franchise else []
    record, events, principal = _make_simulated_actor_bundle(
        username, roles, store_ids=stores, seed=f"neg-{mutation}"
    )

    if mutation == "missing_invite":
        events.pop(0)
    elif mutation == "missing_accept":
        events.pop(1)
    elif mutation == "missing_principal":
        principal = None  # type: ignore[assignment]
    elif mutation == "duplicate_invite":
        dup = deepcopy(events[0])
        dup["event_id"] = str(uuid4())
        events.append(dup)
    elif mutation == "duplicate_accept":
        dup = deepcopy(events[1])
        dup["event_id"] = str(uuid4())
        events.append(dup)
    elif mutation == "revoked":
        events.append(
            {
                "event_id": str(uuid4()),
                "event_type": "identity.account.invitation_revoked",
                "metadata": {"invitation_id": events[0]["metadata"]["invitation_id"]},
            }
        )
    elif mutation == "fake_bootstrap":
        events.append(
            {
                "event_id": str(uuid4()),
                "event_type": "identity.account.bootstrap",
                "actor": record["subject_id"],
                "metadata": {"account_id": record["subject_id"]},
            }
        )
    elif mutation == "post_invite_roles_updated":
        events.append(
            {
                "event_id": str(uuid4()),
                "event_type": "identity.account.roles_updated",
                "actor": SIM_ISSUER_ID,
                "metadata": {"account_id": record["subject_id"], "subject_id": record["subject_id"]},
            }
        )
    elif mutation == "issuer_is_self":
        events[0]["actor"] = record["subject_id"]
    elif mutation == "updated_by_mismatch":
        record["updated_by"] = str(uuid4())
    elif mutation == "must_change_false":
        events[0]["metadata"]["preset_scope"]["must_change"] = False
        events[1]["metadata"]["must_change"] = False
    elif mutation == "pure_admin_preset_shape":
        events[0]["metadata"]["preset_scope"] = deepcopy(record["scope"])
    elif mutation == "naive_timestamp":
        events[0]["timestamp"] = "2026-10-08T05:00:00"
    elif mutation == "expired_accept":
        events[1]["timestamp"] = SIM_EXPIRES_TS
    elif mutation == "includes_platform_admin":
        record["roles"].append("platform_admin")
        principal["roles"].append("platform_admin")
    elif mutation == "disallowed_role":
        record["roles"] = ["auditor"]
        principal["roles"] = ["auditor"]
    elif mutation == "principal_role_drift":
        principal["roles"] = ["executive"]
    elif mutation == "cross_tenant_record":
        record["scope"]["tenant_id"] = FOREIGN_TENANT
    elif mutation == "cross_tenant_principal":
        principal["tenant_id"] = FOREIGN_TENANT
    elif mutation == "franchisee_missing_store":
        for target in (
            record["scope"],
            events[0]["metadata"]["preset_scope"]["scope"],
            events[1]["metadata"]["scope"],
        ):
            target["store_ids"] = []
    elif mutation == "franchisee_wrong_store":
        for target in (
            record["scope"],
            events[0]["metadata"]["preset_scope"]["scope"],
            events[1]["metadata"]["scope"],
        ):
            target["store_ids"] = ["ST-0500"]
    elif mutation == "franchisee_cross_store":
        for target in (
            record["scope"],
            events[0]["metadata"]["preset_scope"]["scope"],
            events[1]["metadata"]["scope"],
        ):
            target["store_ids"] = ["ST-0412", "ST-0999"]

    result = inv_prov.verify_business_invitation_provenance(
        record,
        events,
        principal=principal,
        expected_tenant_id=TENANT,
        foreign_tenant_id=FOREIGN_TENANT,
        expected_account_id=record["subject_id"],
        expected_username=username,
        required_any_roles=roles,
        required_store_ids=stores,
        forbidden_store_ids=("ST-0999",),
        require_explicit_store_scope=is_franchise,
    )
    assert result.ok is False
    assert result.provenance is None
    assert expected_failure in result.failures


def test_simulated_runner_rejects_duplicate_account_records_and_shared_invitations() -> None:
    # 1. Duplicate account records for one subject in identity readback.
    _, _, readback = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    ops_id = account_id(ACTORS["operations"]["primary"])
    twin = deepcopy(next(u for u in readback.users if u["subject_id"] == ops_id))
    receipt, web, _ = run_simulated(
        selection=["operations"],
        identity_provenance=replace(readback, users=[*readback.users, twin]),
    )
    assert_simulated_blocked_without_effects(receipt, web, ("operations",))
    assert web.business_writes == []
    assert blockers(receipt, "operations") == {
        "actor:primary_invitation_provenance": "business-role",
        "actor:primary_store_scope": "scope-authorization",
        "preflight:business_invitation": "business-role",
        "preflight:business_store_scope": "scope-authorization",
    }
    assert "duplicate_identity_record" in receipt["journeys"]["operations"]["actor"][
        "invitation_provenance"]["primary"]["failures"]

    # 2. Two different accounts resting on the same accept event across journeys.
    events = deepcopy(list(readback.audit_events))
    accept = {
        e["metadata"].get("account_id"): e
        for e in events if e["event_type"] == "identity.account.accept"
    }
    intake_id = account_id(ACTORS["intake"]["primary"])
    accept[intake_id]["event_id"] = accept[ops_id]["event_id"]
    receipt, web, _ = run_simulated(
        selection=["operations", "intake"],
        identity_provenance=replace(readback, audit_events=events),
    )
    assert receipt["journeys"]["operations"]["status"] == "PASSED"
    assert_simulated_blocked_without_effects(receipt, web, ("intake",))
    entry = receipt["journeys"]["intake"]["actor"]["invitation_provenance"]["primary"]
    assert entry["status"] == "FAILED"
    assert "duplicate_invitation_across_accounts" in entry["failures"]


@pytest.mark.parametrize(
    ("bad_field", "bad_value"),
    [
        ("release_sha", "0" * 40),
        ("manifest_digest", "sha256:" + "0" * 64),
        ("evidence_class", bj.EVIDENCE_LIVE),
        ("tenant_id", FOREIGN_TENANT),
    ],
)
def test_simulated_runner_refuses_mismatched_version_or_tenant_readback(
    bad_field: str, bad_value: str
) -> None:
    _, _, readback = simulated_six_journey_inputs()
    foreign = simulated_identity_readback(tenant=FOREIGN_TENANT)
    foreign_bad_value = TENANT if bad_field == "tenant_id" else bad_value
    for jid in bj.JOURNEY_IDS:
        assert _provenance_runner(jid).verify_business_invitation_provenance(
            readback, foreign) is True
        runner = _provenance_runner(jid)
        assert runner.verify_business_invitation_provenance(
            replace(readback, **{bad_field: bad_value}),
            replace(foreign, **{bad_field: foreign_bad_value}),
        ) is False
        assert {b["check"] for b in runner.result.blockers} == {
            "preflight:business_invitation", "preflight:business_store_scope",
        }
        for entry in runner.result.actor["invitation_provenance"].values():
            assert entry["status"] == "UNVERIFIED"
            assert entry["responsible_owner"] == bj.SIMULATED_ACCEPTANCE_OWNER


def _governance_entry(receipt: dict[str, Any], slot: str) -> dict[str, Any]:
    return receipt["journeys"]["governance"]["actor"]["invitation_provenance"][slot]


def _assert_governance_blocked(receipt: dict[str, Any], web: BusinessWeb) -> None:
    assert_simulated_blocked_without_effects(receipt, web, ("governance",))
    assert web.business_writes == []
    assert receipt["command"]["exit_code"] == 1


@pytest.mark.parametrize("username", ["governance.auditor", "governance.compliance"])
def test_simulated_governance_admits_either_audit_role_for_the_exporter(username: str) -> None:
    scope, env, readback = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    record, events, principal = _make_simulated_actor_bundle(username, sorted(ACCOUNTS[username]))
    if username not in {u["username"] for u in readback.users}:
        readback = replace(
            readback, users=[*readback.users, record],
            audit_events=[*readback.audit_events, *events],
        )
    scope["journeys"]["governance"]["actors"]["exporter"] = username
    scope["journeys"]["governance"]["account_ids"]["exporter"] = principal["account_id"]
    prefix = bj.JOURNEYS_BY_ID["governance"].env_prefix("exporter")
    env[f"{prefix}_USERNAME"], env[f"{prefix}_PASSWORD"] = username, password_for(username)
    receipt, web, _ = run_simulated(
        scope=scope, environ=env, identity_provenance=readback, selection=["governance"])
    assert receipt["journeys"]["governance"]["status"] == "PASSED", blockers(receipt, "governance")
    assert _governance_entry(receipt, "exporter")["roles"] == sorted(ACCOUNTS[username])
    assert web.business_writes and receipt["summary"]["full_acceptance_eligible"] is False


@pytest.mark.parametrize("audit_role", sorted(inv_prov.SIMULATED_AUDIT_ROLES))
@pytest.mark.parametrize("jid,slot", [
    (jid, slot) for jid in bj.JOURNEY_IDS for slot in bj.JOURNEYS_BY_ID[jid].actors
])
def test_audit_roles_only_pass_provenance_in_the_two_governance_exporter_slots(
    jid: str, slot: str, audit_role: str
) -> None:
    exporter = jid == "governance" and slot in {"exporter", "foreign_exporter"}
    name = SIMULATED_ACTORS[jid][slot]
    held = {name: frozenset({audit_role, "site_reviewer"}) if exporter
            else ACCOUNTS[name] | {audit_role}}
    runner = _provenance_runner(jid)
    assert runner.verify_business_invitation_provenance(
        simulated_identity_readback(roles=held),
        simulated_identity_readback(tenant=FOREIGN_TENANT, roles=held),
    ) is exporter
    entry = runner.result.actor["invitation_provenance"][slot]
    assert entry["status"] == ("VERIFIED" if exporter else "FAILED")
    if not exporter:
        assert "disallowed_business_role" in entry["failures"]


@pytest.mark.parametrize("slot,held,failure", [
    ("exporter", {"auditor", "operations_manager"}, "forbidden_role_present"),
    ("exporter", {"auditor", "executive"}, "forbidden_role_present"),
    ("exporter", {"auditor", "platform_admin"}, "platform_admin_forbidden"),
    ("exporter", {"auditor", "finance_legal"}, "disallowed_business_role"),
    ("exporter", {"site_reviewer"}, "expected_role_missing"),
    ("foreign_exporter", {"compliance_officer", "operations_manager"}, "forbidden_role_present"),
    ("foreign_exporter", {"compliance_officer", "executive"}, "forbidden_role_present"),
    ("foreign_exporter", {"compliance_officer", "platform_admin"}, "platform_admin_forbidden"),
    ("primary", {"operations_manager", "auditor"}, "forbidden_role_present"),
    ("primary", {"executive", "compliance_officer"}, "forbidden_role_present"),
    ("denied", {"marketing_manager", "auditor"}, "forbidden_role_present"),
    ("denied", {"marketing_manager", "compliance_officer"}, "forbidden_role_present"),
])
def test_simulated_governance_refuses_combined_export_and_decision_authority(
    slot: str, held: set[str], failure: str
) -> None:
    name = SIMULATED_ACTORS["governance"][slot]
    roles = {name: frozenset(held)}
    # The invitation judgement refuses it on its own ...
    runner = _provenance_runner("governance")
    assert runner.verify_business_invitation_provenance(
        simulated_identity_readback(roles=roles),
        simulated_identity_readback(tenant=FOREIGN_TENANT, roles=roles),
    ) is False
    assert failure in runner.result.actor["invitation_provenance"][slot]["failures"]
    # ... and the whole run stops before any business write.
    web = BusinessWeb()
    web.account_roles[name] = frozenset(held)
    receipt, web, _ = run_simulated(
        web, selection=["governance"],
        identity_provenance=simulated_identity_readback(DEV_ADMIN_DIGEST, roles=roles),
        foreign_identity_provenance=simulated_identity_readback(
            DEV_ADMIN_DIGEST, tenant=FOREIGN_TENANT, roles=roles),
    )
    if held == {"auditor", "finance_legal"}:  # Sign-in is LIVE's shared rule; provenance stops it.
        assert "actor:exporter_invitation_provenance" in blockers(receipt, "governance")
    else:
        assert f"actor:{slot}_authoritative_roles" in blockers(receipt, "governance")
    _assert_governance_blocked(receipt, web)


@pytest.mark.parametrize("env_name,removed", [
    (bj.FOREIGN_IDENTITY_READER_USERNAME_ENV, (bj.FOREIGN_IDENTITY_READER_USERNAME_ENV,)),
    (bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV, (bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV,)),
    ("both", (bj.FOREIGN_IDENTITY_READER_USERNAME_ENV, bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV)),
])
def test_simulated_missing_foreign_administrator_names_the_variables_not_their_values(
    env_name: str, removed: tuple[str, ...]
) -> None:
    _, env, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    for name in removed:
        env.pop(name)
    receipt, web, _ = run_simulated(environ=env)
    # Only operations and governance have an account in the foreign tenant.
    needing = ("operations", "governance")
    assert receipt["summary"]["statuses"] == {
        j: "BLOCKED" if j in needing else "PASSED" for j in bj.JOURNEY_IDS
    }
    assert_simulated_blocked_without_effects(receipt, web, needing)
    for jid in needing:
        (blocker,) = [b for b in receipt["journeys"][jid]["blockers"]
                      if b["check"] == "foreign_identity_reader:credential"]
        assert blocker["detail"] == f"missing {'/'.join(removed)}"
    assert password_for("foreign.admin") not in json.dumps(receipt)
    assert not [c for c in web.calls if c[2] == "foreign.admin"]
    # The home tenant's read never stands in for the missing one.
    assert _governance_entry(receipt, "foreign_exporter")["status"] == "UNVERIFIED"
    assert _governance_entry(receipt, "exporter")["status"] == "VERIFIED"


@pytest.mark.parametrize("fault,failure", [
    ("no_accept", "accept_event_missing"), ("no_account", "identity_record_missing"),
    ("audit_role", "disallowed_business_role"),
])
def test_simulated_foreign_reader_needs_its_own_tenants_invitation(
    fault: str, failure: str
) -> None:
    account = account_id("foreign.ops")
    rows = simulated_identity_readback(
        DEV_ADMIN_DIGEST, tenant=FOREIGN_TENANT,
        roles={"foreign.ops": frozenset({"operations_manager", "auditor"})}
        if fault == "audit_role" else None,
    )
    if fault == "no_accept":
        rows = replace(rows, audit_events=[
            e for e in rows.audit_events if e["metadata"].get("account_id") != account])
    elif fault == "no_account":
        rows = replace(rows, users=[u for u in rows.users if u["subject_id"] != account])
    receipt, web, _ = run_simulated(selection=["operations"], foreign_identity_provenance=rows)
    assert_simulated_blocked_without_effects(receipt, web, ("operations",))
    assert web.business_writes == []
    entries = receipt["journeys"]["operations"]["actor"]["invitation_provenance"]
    assert {slot: e["status"] for slot, e in entries.items()} == {
        "primary": "VERIFIED", "foreign_reader": "FAILED", "denied": "VERIFIED"}
    assert failure in entries["foreign_reader"]["failures"]


@pytest.mark.parametrize("held,verified", [
    ([], True), (["ST-0990"], True), (["ST-0412", "ST-0990"], False), (["ST-0991"], False),
])
def test_simulated_foreign_reader_store_scope_is_its_own_tenants(
    held: list[str], verified: bool
) -> None:
    scope, _, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    scope["journeys"]["operations"]["records"]["store_id"] = "ST-0412"
    scope["journeys"]["operations"]["foreign_records"]["store_id"] = "ST-0990"
    rows = simulated_identity_readback(DEV_ADMIN_DIGEST, tenant=FOREIGN_TENANT)
    record, events, _ = _make_simulated_actor_bundle(
        "foreign.ops", ["operations_manager"], store_ids=held, tenant_id=FOREIGN_TENANT,
        issuer_id=FOREIGN_SIM_ISSUER_ID,
    )
    ids = {event["event_id"] for event in events}
    rows = replace(
        rows,
        users=[*(u for u in rows.users if u["subject_id"] != record["subject_id"]), record],
        audit_events=[*(e for e in rows.audit_events if e["event_id"] not in ids), *events],
    )
    receipt, _, _ = run_simulated(
        scope=scope, selection=["operations"], foreign_identity_provenance=rows)
    entry = receipt["journeys"]["operations"]["actor"]["invitation_provenance"]["foreign_reader"]
    assert (entry["status"] == "VERIFIED") is verified, entry
    assert (receipt["journeys"]["operations"]["status"] == "PASSED") is verified


def test_simulated_swapped_tenant_administrators_are_refused_with_zero_writes() -> None:
    _, env, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    env[bj.IDENTITY_READER_USERNAME_ENV] = "foreign.admin"
    env[bj.IDENTITY_READER_PASSWORD_ENV] = password_for("foreign.admin")
    env[bj.FOREIGN_IDENTITY_READER_USERNAME_ENV] = "dev.admin"
    env[bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV] = password_for("dev.admin")
    receipt, web, _ = run_simulated(environ=env, selection=["governance"])
    _assert_governance_blocked(receipt, web)
    assert {"identity_reader:principal", "foreign_identity_reader:principal"} <= set(
        blockers(receipt, "governance"))
    # Neither administrator was allowed to read identity rows for the other tenant.
    assert not [c for c in web.calls if c[1] == bj.IDENTITY_AUDIT_PATH]


@pytest.mark.parametrize("case", ["swapped", "home_twice", "foreign_twice", "foreign_missing"])
def test_simulated_runner_never_uses_one_tenants_readback_for_the_other(case: str) -> None:
    home = simulated_identity_readback()
    foreign = simulated_identity_readback(tenant=FOREIGN_TENANT)
    first, second = {
        "swapped": (foreign, home), "home_twice": (home, home),
        "foreign_twice": (foreign, foreign), "foreign_missing": (home, None),
    }[case]
    runner = _provenance_runner("governance")
    assert runner.verify_business_invitation_provenance(first, second) is False
    entries = runner.result.actor["invitation_provenance"]
    home_ok = first is home
    assert {s: e["status"] for s, e in entries.items()} == {
        "primary": "VERIFIED" if home_ok else "UNVERIFIED",
        "exporter": "VERIFIED" if home_ok else "UNVERIFIED",
        "denied": "VERIFIED" if home_ok else "UNVERIFIED",
        "foreign_exporter": "VERIFIED" if second is foreign else "UNVERIFIED",
    }
    assert {b["check"] for b in runner.result.blockers} == {
        "preflight:business_invitation", "preflight:business_store_scope"}


@pytest.mark.parametrize("served", ["swapped", "foreign_rows_in_home", "home_rows_in_foreign"])
def test_simulated_rows_of_another_tenant_block_with_zero_writes(served: str) -> None:
    home = simulated_identity_readback(DEV_ADMIN_DIGEST)
    foreign = simulated_identity_readback(DEV_ADMIN_DIGEST, tenant=FOREIGN_TENANT)
    both = {
        "users": [*home.users, *foreign.users],
        "audit_events": [*home.audit_events, *foreign.audit_events],
    }
    rows = {
        "swapped": (foreign, home),
        "foreign_rows_in_home": (replace(home, **both), foreign),
        "home_rows_in_foreign": (home, replace(foreign, **both)),
    }[served]
    receipt, web, _ = run_simulated(
        selection=["governance"],
        identity_provenance=rows[0], foreign_identity_provenance=rows[1])
    _assert_governance_blocked(receipt, web)
    detail = next(b["detail"] for b in receipt["journeys"]["governance"]["blockers"]
                  if b["check"] == "preflight:business_invitation")
    assert "rows of another tenant are mixed into this readback" in detail


def test_simulated_governance_refuses_a_foreign_tenant_that_is_the_home_tenant() -> None:
    # 1. The scope names the simulation tenant twice.
    scope, env, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    scope["journeys"]["governance"]["foreign_tenant_id"] = TENANT
    receipt, web, _ = run_simulated(scope=scope, selection=["governance"])
    _assert_governance_blocked(receipt, web)
    assert web.calls == []
    # 2. Both administrators belong to the simulation tenant.
    env[bj.FOREIGN_IDENTITY_READER_USERNAME_ENV] = "dev.admin"
    env[bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV] = password_for("dev.admin")
    receipt, web, _ = run_simulated(environ=env, selection=["governance"])
    _assert_governance_blocked(receipt, web)
    assert "foreign_identity_reader:principal" in blockers(receipt, "governance")


@pytest.mark.parametrize("reader,slots", [
    ("dev.admin", {"primary", "exporter", "denied"}), ("foreign.admin", {"foreign_exporter"}),
])
@pytest.mark.parametrize("drift", [
    {"release_sha": "c" * 40}, {"manifest_digest": DIGEST}, {"manifest_digest": None}, None,
])
def test_simulated_each_tenants_read_is_bound_to_the_release_it_was_served_by(
    reader: str, slots: set[str], drift: dict[str, Any] | None
) -> None:
    """A rollout between the two reads is seen, because each reads the release itself."""

    class DriftWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            if path == bj.RELEASE_IDENTITY_PATH and self.calls[-1][2] == reader:
                return Resp(503, {}) if drift is None else Resp(200, {**response.payload, **drift})
            return response

    receipt, web, _ = run_simulated(DriftWeb(), selection=["governance"])
    _assert_governance_blocked(receipt, web)
    entries = receipt["journeys"]["governance"]["actor"]["invitation_provenance"]
    assert {s for s, e in entries.items() if e["status"] == "UNVERIFIED"} == slots
    assert all(entries[s]["failures"] == ["same_version_readback_mismatch"] for s in slots)


@pytest.mark.parametrize("slot", ["exporter", "foreign_exporter"])
@pytest.mark.parametrize("fault,failure", [
    ("duplicate_invite", "duplicate_invite_event"),
    ("duplicate_accept", "duplicate_accept_event"),
    ("revoked", "invitation_revoked"),
    ("no_accept", "accept_event_missing"),
    ("no_account", "identity_record_missing"),
    ("twin_account", "duplicate_identity_record"),
    ("role_changed_later", "post_invite_mutation_present"),
])
def test_simulated_exporter_invitation_faults_block_with_zero_writes(
    slot: str, fault: str, failure: str
) -> None:
    rows = {
        "exporter": simulated_identity_readback(DEV_ADMIN_DIGEST),
        "foreign_exporter": simulated_identity_readback(DEV_ADMIN_DIGEST, tenant=FOREIGN_TENANT),
    }
    account = account_id(SIMULATED_ACTORS["governance"][slot])
    users, events = list(rows[slot].users), list(rows[slot].audit_events)
    accept = next(e for e in events if e["metadata"].get("account_id") == account)
    invite = next(e for e in events if e["event_type"] == "identity.account.invite"
                  and e["metadata"]["invitation_id"] == accept["metadata"]["invitation_id"])
    if fault in {"duplicate_invite", "duplicate_accept"}:
        source = invite if fault == "duplicate_invite" else accept
        events.append({**deepcopy(source), "event_id": str(uuid4())})
    elif fault in {"revoked", "role_changed_later"}:
        kind = "invitation_revoked" if fault == "revoked" else "roles_updated"
        events.append({**deepcopy(accept), "event_id": str(uuid4()),
                       "event_type": f"identity.account.{kind}"})
    elif fault == "no_accept":
        events.remove(accept)
    elif fault == "no_account":
        users = [u for u in users if u["subject_id"] != account]
    else:
        users.append(deepcopy(next(u for u in users if u["subject_id"] == account)))
    rows[slot] = replace(rows[slot], users=users, audit_events=events)
    receipt, web, _ = run_simulated(
        selection=["governance"], identity_provenance=rows["exporter"],
        foreign_identity_provenance=rows["foreign_exporter"])
    _assert_governance_blocked(receipt, web)
    assert failure in _governance_entry(receipt, slot)["failures"]
    others = set(bj.JOURNEYS_BY_ID["governance"].actors) - {slot}
    assert {_governance_entry(receipt, other)["status"] for other in others} == {"VERIFIED"}


@pytest.mark.parametrize("fault,check", [
    ("wrong_password", "foreign_identity_reader:password_login"),
    ("not_admin", "foreign_identity_reader:principal"),
    ("slot_account", "foreign_identity_reader:principal"),
    ("users_refused", "foreign_identity_reader:readback"),
    ("audit_refused", "foreign_identity_reader:readback"),
])
def test_simulated_untrusted_foreign_administrator_sends_no_write(fault: str, check: str) -> None:
    class FaultWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            response = super().request(method, path, **kwargs)
            refused = {"users_refused": bj.USER_ADMIN_PROBE_PATH,
                       "audit_refused": bj.IDENTITY_AUDIT_PATH}.get(fault)
            return Resp(403, {}) if path == refused and self.calls[-1][2] == "foreign.admin" else response

    web = FaultWeb()
    _, env, _ = simulated_six_journey_inputs(DEV_ADMIN_DIGEST)
    if fault == "wrong_password":
        env[bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV] = "wrong"
    elif fault == "not_admin":
        web.admins.discard("foreign.admin")
        web.account_roles["foreign.admin"] = frozenset({"executive"})
    elif fault == "slot_account":
        env[bj.FOREIGN_IDENTITY_READER_USERNAME_ENV] = "foreign.auditor"
        env[bj.FOREIGN_IDENTITY_READER_PASSWORD_ENV] = password_for("foreign.auditor")
    receipt, web, _ = run_simulated(web, environ=env, selection=["governance"])
    _assert_governance_blocked(receipt, web)
    assert check in blockers(receipt, "governance")
    assert _governance_entry(receipt, "foreign_exporter")["status"] == "UNVERIFIED"


def test_netplan_runner_constant_matches_production_solver_version() -> None:
    assert bj.NETPLAN_PRODUCTION_SOLVER_VERSION == NETPLAN_PRODUCTION_SOLVER_VERSION


@pytest.mark.parametrize(
    ("solve_version", "should_pass"),
    [
        ("netplan-ortools-mip-v1", False),
        ("netplan-ortools-cp-sat-v2", False),
        (NETPLAN_PRODUCTION_SOLVER_VERSION, True),
    ],
)
def test_expansion_enforces_trusted_production_solver_version_with_consistent_outputs(
    solve_version: str,
    should_pass: bool,
) -> None:
    class ConsistentVersionWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = deepcopy(super().request(method, path, **kwargs))
            if (
                method == "POST"
                and path == "/api/v1/operator/network-rebalance/stores/RB-801/netplan/solve"
                and resp.status == 200
            ):
                self.scenario["solve"]["result"]["solver_version"] = solve_version
                self.scenario["solve"]["execution_metadata"]["engines"]["authoritative"][
                    "contract_version"
                ] = solve_version
                resp.payload["store"]["netPlanJob"]["solverVersion"] = solve_version
                resp.payload["store"]["netPlanScenarios"][0]["solverVersion"] = solve_version
                resp.payload["auditEvent"]["metadata"]["solverVersion"] = solve_version
            return resp

    web = ConsistentVersionWeb()
    assert web.scenario["solver_version"] == "netplan-ortools-mip-v1"
    web.scenario["solve"]["result"]["solver_version"] = solve_version
    web.scenario["solve"]["execution_metadata"]["engines"]["authoritative"][
        "contract_version"
    ] = solve_version
    ui = OfflineUi()
    receipt, _, _ = run(web, ui=ui)
    expansion = receipt["journeys"]["expansion"]
    report = gate_report(receipt)
    if should_pass:
        assert expansion["status"] == "PASSED"
        assert failing_checks(receipt) == set()
        assert report["full_acceptance"]["status"] == "PASSED"
        assert report["release_profile"]["full_product_acceptance_claimed"] is True
    else:
        assert expansion["status"] == "FAILED"
        assert ui.calls == []
        assert not any(
            method == "POST" and "/netplan/" in path and path.endswith(("/submit", "/decide"))
            for method, path, _ in web.calls
        )
        assert "business_journey:expansion" in failing_checks(receipt)
        assert report["full_acceptance"]["status"] == "BLOCKED"
        assert report["release_profile"]["full_product_acceptance_claimed"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "post_missing_audit_event_id",
        "post_blank_audit_event_id",
        "history_missing_audit_event_id",
        "history_mismatch_audit_event_id",
        "audit_events_mismatch_event_id_same_corr",
    ],
)
def test_governance_export_enforces_exact_audit_event_id_across_post_history_and_audit(
    fault: str,
) -> None:
    class BadExportAuditIdWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = urllib.parse.urlsplit(path).path
            if (
                fault == "post_missing_audit_event_id"
                and method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                resp.payload["package"].pop("auditEventId", None)
            elif (
                fault == "post_blank_audit_event_id"
                and method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                resp.payload["package"]["auditEventId"] = "   "
            elif (
                fault == "history_missing_audit_event_id"
                and method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and resp.status == 200
            ):
                for item in resp.payload.get("items", []):
                    item.pop("auditEventId", None)
            elif (
                fault == "history_mismatch_audit_event_id"
                and method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and resp.status == 200
            ):
                for item in resp.payload.get("items", []):
                    item["auditEventId"] = "evt-other-export-history"
            elif (
                fault == "audit_events_mismatch_event_id_same_corr"
                and method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                ev = next(
                    e
                    for e in reversed(self.audit)
                    if e["event_type"] == "audit.evidence_export.v1"
                )
                ev["event_id"] = "evt-other-audit-same-corr"
            return resp

    web = BadExportAuditIdWeb()
    receipt, _, _ = run(web, selection=["governance"])
    entry = receipt["journeys"]["governance"]
    assert entry["status"] == "FAILED", (fault, entry["first_failure"])
    failure_map = blockers(receipt, "governance")
    if fault in {"post_missing_audit_event_id", "post_blank_audit_event_id"}:
        assert (
            "write:export_evidence_package" in failure_map
            or "write:export_evidence_package:metadata" in failure_map
            or "write:export_evidence_package:capture:evidence_export_audit_event_id"
            in failure_map
        ), failure_map
    elif fault in {"history_missing_audit_event_id", "history_mismatch_audit_event_id"}:
        assert "readback:exporter_served_decision" in failure_map, failure_map
    else:
        assert "audit:export_evidence_package" in failure_map, failure_map


@pytest.mark.parametrize("status", [403, 404, 422, 503, 200])
def test_cross_tenant_export_probe_routes_through_runner_send(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    recorded_sends: list[dict[str, Any]] = []
    orig_send = bj.JourneyRunner.send

    def spy_send(
        self: bj.JourneyRunner,
        step: bj.Step,
        *,
        actor: str | None = None,
        label: str = "",
        body_override: Any = None,
    ) -> tuple[bj.Response, str]:
        if label == "cross-tenant-export":
            recorded_sends.append(
                {
                    "step": step.name,
                    "actor": actor,
                    "label": label,
                    "body_override": deepcopy(body_override),
                }
            )
        return orig_send(self, step, actor=actor, label=label, body_override=body_override)

    monkeypatch.setattr(bj.JourneyRunner, "send", spy_send)

    class ProbeStatusWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            body = kwargs.get("body") or {}
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and body.get("decisionId") == self.foreign_evidence_source["decision_id"]
            ):
                base_resp = super().request(method, path, **kwargs)
                if status == 200:
                    return Resp(200, {"export": {"export_id": "leaked"}})
                return Resp(status, {"detail": f"forced-{status}"}, base_resp.headers)
            return super().request(method, path, **kwargs)

    web = ProbeStatusWeb()
    receipt, _, _ = run(web, selection=["governance"])
    assert len(recorded_sends) == 1
    sent = recorded_sends[0]
    assert sent["step"] == "export_evidence_package"
    assert sent["actor"] == "exporter"
    body = sent["body_override"]
    assert body["decisionId"] == web.foreign_evidence_source["decision_id"]
    assert type(body["expectedDecisionVersion"]) is int
    assert body["expectedDecisionVersion"] == web.foreign_evidence_source["decision_version"]
    assert body["dateFrom"] == web.foreign_evidence_source["period_start"]
    assert body["dateTo"] == web.foreign_evidence_source["period_end"]
    assert "expectedDocumentSha256" not in body

    entry = receipt["journeys"]["governance"]
    if status in {403, 404}:
        assert entry["status"] == "PASSED", entry["first_failure"]
        assert entry["negative_probes"]["cross_tenant_export_denied"] is True
    else:
        assert entry["status"] == "FAILED", (status, entry["first_failure"])
        assert entry["negative_probes"]["cross_tenant_export_denied"] is False
        assert "negative:cross_tenant_export_denied" in blockers(receipt, "governance")


def test_canonical_governance_journey_passes_with_worker_delivery_and_legacy_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta, timezone
    from types import SimpleNamespace

    from apps.worker.oday_worker.handlers import build_default_registry
    from modules.opsboard.audit.application.evidence_export import AuditEvidenceExportService
    from modules.opsboard.audit.domain.evidence import DecisionCard, EvidenceExportRequest
    from shared.audit.integrity import canonical_json

    env_parts = _build_offline_canonical_governance_app(
        tmp_path, monkeypatch, foreign_distinct_period_and_version=True
    )
    try:
        client = env_parts["client"]
        gov_service = env_parts["gov_service"]
        engine = env_parts["engine"]
        queue = env_parts["queue"]
        evidence_store = env_parts["evidence_store"]
        audit = env_parts["audit"]
        decision_obj = env_parts["decision"]
        foreign_decision_obj = env_parts["foreign_decision"]
        pending_approval = env_parts["pending_approval"]
        token_for = env_parts["token_for"]

        # 1. Seed formal legacy exports (home + foreign) into the SAME shared store & audit log.
        legacy_svc = AuditEvidenceExportService(audit_log=audit, evidence_store=evidence_store)
        now = datetime.now(UTC)
        for prog_id, tid, sid, corr_id in (
            ("legacy-shared-home-1", TENANT, account_id("governance.auditor"), "corr-leg-shared-h"),
            ("legacy-shared-foreign-1", FOREIGN_TENANT, account_id("foreign.auditor"), "corr-leg-shared-f"),
        ):
            req = EvidenceExportRequest(
                program_id=prog_id,
                purpose=f"Legacy export {prog_id}",
                requested_by=sid,
                from_time=now - timedelta(days=2),
                to_time=now,
                correlation_ids=(corr_id,),
                export_scope="decision_cards",
                data_classification="confidential",
                sensitive=False,
                masking_profile="masked",
                identity_boundary="http-principal:"
                + canonical_json({"subject_id": sid, "tenant_id": tid}),
            )
            card = DecisionCard(
                decision_id=f"card-{prog_id}",
                decision_type="program_review",
                module="opsboard",
                title="Legacy Decision Card",
                subject_ref=prog_id,
                outcome="approved",
                owner=sid,
                decided_at=now - timedelta(days=1),
                rationale="Shared legacy export rationale",
                input_snapshot_id=f"snap-{prog_id}",
                subsidy_requirements=("DECISION",),
                approval_ref=f"apr-{prog_id}",
            )
            legacy_svc.export(req, decision_cards=(card,), generated_at=now)

        # 2. Seed pre-existing pending canonical SiteScore exports (home + foreign).
        def _seed_prior_canonical(actor_name: str, dec_obj: Any, idem_key: str, corr_id: str) -> str:
            decided_at = dec_obj.history[-1].at
            resp = client.post(
                "/api/v1/operator/governance/evidence-package",
                json={
                    "dateFrom": (decided_at - timedelta(days=2)).isoformat(),
                    "dateTo": (decided_at + timedelta(days=2)).isoformat(),
                    "modules": ["SiteScore"],
                    "contents": ["Decision Log", "Audit Trail"],
                    "format": "json",
                    "decisionId": dec_obj.decision_id,
                    "expectedDecisionVersion": dec_obj.version,
                    "reason": f"Prior pending canonical export {idem_key}",
                },
                headers={
                    "authorization": f"Bearer {token_for(actor_name)}",
                    "idempotency-key": idem_key,
                    "x-correlation-id": corr_id,
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()["export"]["export_id"]

        prior_home_export_id = _seed_prior_canonical(
            "governance.auditor", decision_obj, "prior-home-export-key", "corr-prior-home-export"
        )
        prior_foreign_export_id = _seed_prior_canonical(
            "foreign.auditor",
            foreign_decision_obj,
            "prior-foreign-export-key",
            "corr-prior-foreign-export",
        )

        # Real retained-evidence-delivery worker handler from default registry.
        worker_registry = build_default_registry()
        delivery_handler = worker_registry.get("retained-evidence-delivery")
        persistence = SimpleNamespace(
            engine=engine,
            job_queue=queue,
            evidence_store=evidence_store,
            audit_log=audit,
        )

        def _deliver_export(tenant_id: str, export_id: str) -> None:
            job = queue.get_by_idempotency_key(f"retained-evidence:{tenant_id}:{export_id}")
            assert job is not None, (tenant_id, export_id)
            delivery_handler(job, persistence)

        delivered_events: list[str] = []
        prior_delivered = False

        class DeliveringCanonicalGovernanceWeb(BusinessWeb):
            def __init__(self) -> None:
                super().__init__()
                self.governance = gov_service.snapshot()

            def request(self, method: str, path: str, **kwargs: Any) -> Resp:
                nonlocal prior_delivered
                bare = urllib.parse.urlsplit(path).path
                if (
                    bare.startswith("/api/v1/operator/governance/")
                    or bare.startswith("/api/v1/audit/evidence/")
                    or bare == "/api/v1/audit/events"
                ):
                    headers = {
                        str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
                    }
                    cookie = headers.get("cookie", "")
                    actor = (
                        cookie.split("odp_session=sess-", 1)[1]
                        if "odp_session=sess-" in cookie
                        else ""
                    )
                    # Deliver both pre-existing pending exports BEFORE refusal probe reads.
                    if (
                        not prior_delivered
                        and method == "POST"
                        and bare == "/api/v1/audit/evidence/export"
                        and actor == "governance.lead"
                    ):
                        _deliver_export(TENANT, prior_home_export_id)
                        _deliver_export(FOREIGN_TENANT, prior_foreign_export_id)
                        prior_delivered = True
                        delivered_events.append("priors")
                    if actor:
                        req_headers = {
                            "authorization": f"Bearer {token_for(actor)}",
                            "x-correlation-id": headers.get("x-correlation-id", "offline"),
                        }
                        if headers.get("x-operator-role"):
                            req_headers["x-operator-role"] = headers["x-operator-role"]
                        if headers.get("idempotency-key"):
                            req_headers["idempotency-key"] = headers["idempotency-key"]
                        real = client.request(
                            method,
                            path,
                            json=kwargs.get("body") if method == "POST" else None,
                            headers=req_headers,
                        )
                        try:
                            resp_payload = real.json()
                        except Exception:
                            resp_payload = {"detail": real.text}
                        # Deliver the newly created journey export BETWEEN POST and GET readback.
                        if (
                            method == "POST"
                            and bare == "/api/v1/operator/governance/evidence-package"
                            and real.status_code == 200
                            and actor == "governance.auditor"
                        ):
                            new_export_id = resp_payload["export"]["export_id"]
                            assert resp_payload["export"]["delivery_status"] == "pending"
                            assert resp_payload["export"]["external_acknowledged"] is False
                            assert resp_payload["export"]["download_ready"] is False
                            _deliver_export(TENANT, new_export_id)
                            delivered_events.append(f"new:{new_export_id}")
                        return Resp(real.status_code, resp_payload)
                return super().request(method, path, **kwargs)

        decided_at = decision_obj.history[-1].at
        tz_plus8 = timezone(timedelta(hours=8))
        from_time = (decided_at - timedelta(days=2)).astimezone(tz_plus8).isoformat()
        to_time = (decided_at + timedelta(days=2)).astimezone(tz_plus8).isoformat()

        scope = scope_document()
        entry = scope["journeys"]["governance"]
        entry["actors"]["exporter"] = "governance.auditor"
        entry["account_ids"]["exporter"] = account_id("governance.auditor")
        entry["records"]["approval_id"] = pending_approval["id"]
        entry["records"]["evidence_decision_id"] = decision_obj.decision_id
        entry["foreign_records"]["evidence_decision_id"] = foreign_decision_obj.decision_id
        entry["writes"]["decision"] = {
            "action": "approve",
            "body": {"action": "approve", "reason": "Offline scoped approval with worker delivery"},
        }
        entry["writes"]["export_evidence_package"] = {
            "action": "export",
            "body": {
                "dateFrom": from_time,
                "dateTo": to_time,
                "modules": ["SiteScore"],
                "contents": ["Decision Log", "Audit Trail"],
                "format": "json",
                "decisionId": decision_obj.decision_id,
                "expectedDecisionVersion": decision_obj.version,
                "reason": "Offline canonical governance export with worker delivery",
            },
        }
        env = credential_env()
        exp_prefix = bj.JOURNEYS_BY_ID["governance"].env_prefix("exporter")
        env[f"{exp_prefix}_USERNAME"] = "governance.auditor"
        env[f"{exp_prefix}_PASSWORD"] = password_for("governance.auditor")
        web = DeliveringCanonicalGovernanceWeb()
        receipt, _, _ = run(web=web, scope=scope, environ=env, selection=["governance"])
        result = receipt["journeys"]["governance"]
        assert prior_delivered is True
        assert result["status"] == "PASSED", result["first_failure"]
        assert result["negative_probes"]["decision_role_export_denied"] is True
        assert result["negative_probes"]["cross_tenant_export_denied"] is True

        export_id = result["captured"]["evidence_export_id"]
        assert f"new:{export_id}" in delivered_events

        # Prior rows started pending and finished delivered; new row finished delivered.
        before_home_row = next(
            r for r in result["captured"]["exporter_read"]["exports"]
            if r["export_id"] == prior_home_export_id
        )
        after_home_prior_row = next(
            r for r in result["captured"]["exporter_readback"]["exports"]
            if r["export_id"] == prior_home_export_id
        )
        after_home_new_row = next(
            r for r in result["captured"]["exporter_readback"]["exports"]
            if r["export_id"] == export_id
        )
        assert before_home_row["delivery_status"] == "pending"
        assert after_home_prior_row["delivery_status"] == "delivered"
        assert after_home_prior_row["external_acknowledged"] is True
        assert after_home_prior_row["download_ready"] is True
        assert after_home_new_row["delivery_status"] == "delivered"
        assert after_home_new_row["external_acknowledged"] is True
        assert after_home_new_row["download_ready"] is True

        after_op_new_row = next(
            r for r in result["captured"]["exporter_readback"]["operator_packages"]
            if r["id"] == export_id
        )
        assert after_op_new_row["deliveryStatus"] == "delivered"
        assert after_op_new_row["externalAcknowledged"] is True
        assert after_op_new_row["downloadReady"] is True
        assert after_op_new_row["auditEventId"] == result["captured"]["evidence_export_audit_event_id"]

        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], result) == []
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize(
    "bad_state",
    [
        ("delivered", False, False),
        ("delivered", True, False),
        ("delivered", False, True),
        ("pending", True, False),
        ("pending", False, True),
        ("pending", True, True),
    ],
)
def test_governance_export_readback_rejects_inconsistent_delivery_states(
    bad_state: tuple[str, bool, bool],
) -> None:
    status_val, ack_val, ready_val = bad_state

    class BadDeliveryStateWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = urllib.parse.urlsplit(path).path
            if (
                method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and resp.status == 200
            ):
                for item in resp.payload.get("items", []):
                    item["deliveryStatus"] = status_val
                    item["externalAcknowledged"] = ack_val
                    item["downloadReady"] = ready_val
            return resp

    receipt, _, _ = run(BadDeliveryStateWeb(), selection=["governance"])
    entry = receipt["journeys"]["governance"]
    assert entry["status"] == "FAILED", (bad_state, entry["first_failure"])
    assert "readback:exporter_served_decision" in blockers(receipt, "governance")


@pytest.mark.parametrize(
    "mutation",
    ["revert_delivered_to_pending", "mutate_reason_during_delivery", "inject_new_row_on_refusal"],
)
def test_governance_refusal_probe_rejects_illegal_prior_row_updates(mutation: str) -> None:
    prior_status = "delivered" if mutation == "revert_delivered_to_pending" else "pending"
    prior = {
        "_requested_by": account_id("governance.auditor"),
        "export_id": "evd-prior-delivery-check",
        "decision_id": "sitescore-decision-prior-check",
        "reason": "Prior canonical retained export",
        "generated_at": "2026-06-01T09:00:00+00:00",
        "period_start": "2026-05-01T00:00:00+00:00",
        "period_end": "2026-05-31T23:59:59+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-06-01T09:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": prior_status,
        "external_acknowledged": prior_status == "delivered",
        "download_ready": prior_status == "delivered",
    }

    class MutatingPriorWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            resp = super().request(method, path, **kwargs)
            if (
                method == "POST"
                and bare == "/api/v1/audit/evidence/export"
                and resp.status == 403
            ):
                if mutation == "revert_delivered_to_pending":
                    self.evidence_exports[0]["delivery_status"] = "pending"
                    self.evidence_exports[0]["external_acknowledged"] = False
                    self.evidence_exports[0]["download_ready"] = False
                elif mutation == "mutate_reason_during_delivery":
                    self.evidence_exports[0]["delivery_status"] = "delivered"
                    self.evidence_exports[0]["external_acknowledged"] = True
                    self.evidence_exports[0]["download_ready"] = True
                    self.evidence_exports[0]["reason"] = "tampered reason"
                elif mutation == "inject_new_row_on_refusal":
                    extra = deepcopy(self.evidence_exports[0])
                    extra["export_id"] = "evd-injected-during-refusal"
                    self.evidence_exports.append(extra)
            return resp

    web = MutatingPriorWeb()
    web.evidence_exports = [deepcopy(prior)]
    receipt, _, _ = run(web, selection=["governance"])
    entry = receipt["journeys"]["governance"]
    assert entry["status"] == "FAILED", (mutation, entry["first_failure"])
    assert "negative:decision_role_export_denied" in blockers(receipt, "governance")


def test_canonical_governance_worker_delivers_between_canonical_and_operator_readbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real worker completes pending -> delivered BETWEEN canonical GET and operator GET."""
    from datetime import UTC, datetime, timedelta, timezone
    from types import SimpleNamespace

    from apps.worker.oday_worker.handlers import build_default_registry
    from modules.opsboard.audit.application.evidence_export import AuditEvidenceExportService
    from modules.opsboard.audit.domain.evidence import DecisionCard, EvidenceExportRequest
    from shared.audit.integrity import canonical_json
    from shared.audit.persistence import GovernedEvidenceOperation, tombstone_retained_evidence

    env_parts = _build_offline_canonical_governance_app(
        tmp_path, monkeypatch, foreign_distinct_period_and_version=True
    )
    try:
        client = env_parts["client"]
        gov_service = env_parts["gov_service"]
        engine = env_parts["engine"]
        queue = env_parts["queue"]
        evidence_store = env_parts["evidence_store"]
        audit = env_parts["audit"]
        decision_obj = env_parts["decision"]
        foreign_decision_obj = env_parts["foreign_decision"]
        pending_approval = env_parts["pending_approval"]
        token_for = env_parts["token_for"]

        # Seed formal legacy exports (active home, purged home, active foreign) whose
        # program_id matches the canonical SiteScore decision_id string.
        legacy_svc = AuditEvidenceExportService(audit_log=audit, evidence_store=evidence_store)
        now = datetime.now(UTC)
        for idx, (tid, sid, corr_id, should_purge) in enumerate(
            (
                (TENANT, account_id("governance.auditor"), "corr-leg-seq-h", False),
                (TENANT, account_id("governance.auditor"), "corr-leg-seq-hp", True),
                (FOREIGN_TENANT, account_id("foreign.auditor"), "corr-leg-seq-f", False),
            )
        ):
            req = EvidenceExportRequest(
                program_id=decision_obj.decision_id,
                purpose=f"Legacy same-id export {idx}",
                requested_by=sid,
                from_time=now - timedelta(days=2),
                to_time=now,
                correlation_ids=(corr_id,),
                export_scope="decision_cards",
                data_classification="confidential",
                sensitive=False,
                masking_profile="masked",
                identity_boundary="http-principal:"
                + canonical_json({"subject_id": sid, "tenant_id": tid}),
            )
            card = DecisionCard(
                decision_id=f"card-seq-{idx}",
                decision_type="program_review",
                module="opsboard",
                title="Legacy Decision Card",
                subject_ref=decision_obj.decision_id,
                outcome="approved",
                owner=sid,
                decided_at=now - timedelta(days=1),
                rationale="Shared legacy export rationale",
                input_snapshot_id=f"snap-seq-{idx}",
                subsidy_requirements=("DECISION",),
                approval_ref=f"apr-seq-{idx}",
            )
            bundle = legacy_svc.export(req, decision_cards=(card,), generated_at=now)
            if should_purge:
                rec = evidence_store.get(bundle.export_id)
                assert rec is not None
                tomb = tombstone_retained_evidence(
                    rec,
                    context=GovernedEvidenceOperation(
                        actor="retention.bot",
                        role="retention_manager",
                        reason="expired",
                        correlation_id=f"corr-purge-{bundle.export_id}",
                        requested_at=now,
                    ),
                )
                engine.execute(
                    "UPDATE durable_evidence_bundles SET bundle_json = ?, purged_at = ?, "
                    "tombstone_hash = ?, governance_log_json = ?, governance_hash = ? "
                    "WHERE export_id = ?",
                    (
                        json.dumps(tomb.bundle),
                        tomb.purged_at.isoformat(),
                        tomb.tombstone_hash,
                        json.dumps(list(tomb.governance_log)),
                        tomb.governance_hash,
                        bundle.export_id,
                    ),
                )

        worker_registry = build_default_registry()
        delivery_handler = worker_registry.get("retained-evidence-delivery")
        persistence = SimpleNamespace(
            engine=engine,
            job_queue=queue,
            evidence_store=evidence_store,
            audit_log=audit,
        )

        created_export_id: list[str] = []
        delivered_between_reads: list[str] = []

        class BetweenReadsDeliveryWeb(BusinessWeb):
            def __init__(self) -> None:
                super().__init__()
                self.governance = gov_service.snapshot()

            def request(self, method: str, path: str, **kwargs: Any) -> Resp:
                bare = urllib.parse.urlsplit(path).path
                if (
                    bare.startswith("/api/v1/operator/governance/")
                    or bare.startswith("/api/v1/audit/evidence/")
                    or bare == "/api/v1/audit/events"
                ):
                    headers = {
                        str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
                    }
                    cookie = headers.get("cookie", "")
                    actor = (
                        cookie.split("odp_session=sess-", 1)[1]
                        if "odp_session=sess-" in cookie
                        else ""
                    )
                    if actor:
                        req_headers = {
                            "authorization": f"Bearer {token_for(actor)}",
                            "x-correlation-id": headers.get("x-correlation-id", "offline"),
                        }
                        if headers.get("x-operator-role"):
                            req_headers["x-operator-role"] = headers["x-operator-role"]
                        if headers.get("idempotency-key"):
                            req_headers["idempotency-key"] = headers["idempotency-key"]
                        real = client.request(
                            method,
                            path,
                            json=kwargs.get("body") if method == "POST" else None,
                            headers=req_headers,
                        )
                        try:
                            resp_payload = real.json()
                        except Exception:
                            resp_payload = {"detail": real.text}
                        if (
                            method == "POST"
                            and bare == "/api/v1/operator/governance/evidence-package"
                            and real.status_code == 200
                            and actor == "governance.auditor"
                        ):
                            created_export_id.append(resp_payload["export"]["export_id"])
                        # Immediately AFTER canonical GET readback returns pending, run the
                        # real delivery worker so the subsequent operator GET returns delivered.
                        if (
                            method == "GET"
                            and bare == "/api/v1/audit/evidence/exports"
                            and actor == "governance.auditor"
                            and created_export_id
                            and not delivered_between_reads
                        ):
                            eid = created_export_id[0]
                            row = next(r for r in resp_payload["exports"] if r["export_id"] == eid)
                            assert row["delivery_status"] == "pending"
                            job = queue.get_by_idempotency_key(f"retained-evidence:{TENANT}:{eid}")
                            assert job is not None
                            delivery_handler(job, persistence)
                            delivered_between_reads.append(eid)
                        return Resp(real.status_code, resp_payload)
                return super().request(method, path, **kwargs)

        decided_at = decision_obj.history[-1].at
        tz_plus8 = timezone(timedelta(hours=8))
        scope = scope_document()
        entry = scope["journeys"]["governance"]
        entry["actors"]["exporter"] = "governance.auditor"
        entry["account_ids"]["exporter"] = account_id("governance.auditor")
        entry["records"]["approval_id"] = pending_approval["id"]
        entry["records"]["evidence_decision_id"] = decision_obj.decision_id
        entry["foreign_records"]["evidence_decision_id"] = foreign_decision_obj.decision_id
        entry["writes"]["decision"] = {
            "action": "approve",
            "body": {"action": "approve", "reason": "Offline approval for sequential delivery test"},
        }
        entry["writes"]["export_evidence_package"] = {
            "action": "export",
            "body": {
                "dateFrom": (decided_at - timedelta(days=2)).astimezone(tz_plus8).isoformat(),
                "dateTo": (decided_at + timedelta(days=2)).astimezone(tz_plus8).isoformat(),
                "modules": ["SiteScore"],
                "contents": ["Decision Log", "Audit Trail"],
                "format": "json",
                "decisionId": decision_obj.decision_id,
                "expectedDecisionVersion": decision_obj.version,
                "reason": "Offline export delivered between canonical and operator GET",
            },
        }
        env = credential_env()
        exp_prefix = bj.JOURNEYS_BY_ID["governance"].env_prefix("exporter")
        env[f"{exp_prefix}_USERNAME"] = "governance.auditor"
        env[f"{exp_prefix}_PASSWORD"] = password_for("governance.auditor")
        receipt, _, _ = run(
            web=BetweenReadsDeliveryWeb(), scope=scope, environ=env, selection=["governance"]
        )
        result = receipt["journeys"]["governance"]
        assert result["status"] == "PASSED", result["first_failure"]
        eid = result["captured"]["evidence_export_id"]
        assert delivered_between_reads == [eid]
        canonical_row = next(
            r for r in result["captured"]["exporter_readback"]["exports"] if r["export_id"] == eid
        )
        operator_row = next(
            r for r in result["captured"]["exporter_readback"]["operator_packages"] if r["id"] == eid
        )
        assert canonical_row["delivery_status"] == "pending"
        assert canonical_row["external_acknowledged"] is False
        assert canonical_row["download_ready"] is False
        assert operator_row["deliveryStatus"] == "delivered"
        assert operator_row["externalAcknowledged"] is True
        assert operator_row["downloadReady"] is True
        assert operator_row["auditEventId"] == result["captured"]["evidence_export_audit_event_id"]
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], result) == []
    finally:
        env_parts["engine"].close()


@pytest.mark.parametrize(
    ("scenario", "expected_blocker"),
    [
        ("new_export_delivered_then_pending", "readback:exporter_served_decision"),
        ("prior_export_delivered_then_pending_readback", "readback:exporter_served_decision"),
        ("prior_export_delivered_then_pending_preflight", "read:governance_history"),
        ("prior_export_delivered_then_pending_refusal", "negative:decision_role_export_denied"),
        ("codex_h4_delivered_then_h5_pending", "negative:cross_tenant_export_denied"),
        ("cross_probe_h5_delivered_then_h6_pending", "negative:cross_tenant_export_denied"),
        ("cross_probe_f2_delivered_then_f3_pending", "negative:cross_tenant_export_denied"),
        ("cross_probe_f3_delivered_then_f4_pending", "negative:cross_tenant_export_denied"),
        ("cross_probe_h6_delivered_then_h7_pending", "readback:exporter_evidence_exports"),
        ("wrong_audit_event_id_on_operator_readback", "readback:exporter_served_decision"),
    ],
)
def test_governance_runner_rejects_sequential_delivery_regressions_and_wrong_audit_id(
    scenario: str,
    expected_blocker: str,
) -> None:
    prior = {
        "_requested_by": account_id("governance.auditor"),
        "export_id": "evd-prior-seq-check",
        "decision_id": "sitescore-decision-prior-seq",
        "reason": "Prior canonical retained export",
        "generated_at": "2026-06-01T09:00:00+00:00",
        "period_start": "2026-05-01T00:00:00+00:00",
        "period_end": "2026-05-31T23:59:59+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-06-01T09:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": (
            "delivered" if scenario == "prior_export_delivered_then_pending_preflight" else "pending"
        ),
        "external_acknowledged": scenario == "prior_export_delivered_then_pending_preflight",
        "download_ready": scenario == "prior_export_delivered_then_pending_preflight",
    }
    foreign_prior = {
        **deepcopy(prior),
        "_requested_by": account_id("foreign.auditor"),
        "_tenant_id": FOREIGN_TENANT,
        "export_id": "evd-foreign-prior-seq-check",
        "decision_id": "sitescore-decision-foreign-prior-seq",
        "reason": "Prior foreign canonical retained export",
        "delivery_status": "pending",
        "external_acknowledged": False,
        "download_ready": False,
    }

    class SequentialRegressionWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self._canonical_gets = 0
            self._operator_gets = 0
            self._foreign_canonical_gets = 0
            self._foreign_operator_gets = 0
            self._created_id: str | None = None

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            headers = {
                str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
            }
            cookie = headers.get("cookie", "")
            is_home_exporter = "odp_session=sess-governance.auditor" in cookie
            is_foreign_exporter = "odp_session=sess-foreign.auditor" in cookie
            resp = super().request(method, path, **kwargs)
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and is_home_exporter
                and resp.status == 200
            ):
                self._created_id = resp.payload["export"]["export_id"]
                if scenario == "new_export_delivered_then_pending":
                    target = next(r for r in self.evidence_exports if r["export_id"] == self._created_id)
                    target["delivery_status"] = "delivered"
                    target["external_acknowledged"] = True
                    target["download_ready"] = True
            elif (
                method == "GET"
                and bare == "/api/v1/audit/evidence/exports"
                and is_home_exporter
                and resp.status == 200
            ):
                self._canonical_gets += 1
                if (
                    scenario == "prior_export_delivered_then_pending_refusal"
                    and self._canonical_gets == 2
                ) or (
                    scenario == "cross_probe_h5_delivered_then_h6_pending"
                    and self._canonical_gets == 3
                ) or (
                    scenario == "prior_export_delivered_then_pending_readback"
                    and self._created_id is not None
                ):
                    for row in resp.payload["exports"]:
                        if row["export_id"] == prior["export_id"]:
                            row["delivery_status"] = "delivered"
                            row["external_acknowledged"] = True
                            row["download_ready"] = True
            elif (
                method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and is_home_exporter
                and resp.status == 200
            ):
                self._operator_gets += 1
                if (
                    scenario == "codex_h4_delivered_then_h5_pending"
                    and self._operator_gets == 2
                ) or (
                    scenario == "cross_probe_h6_delivered_then_h7_pending"
                    and self._operator_gets == 3
                ):
                    for item in resp.payload["items"]:
                        if item["id"] == prior["export_id"]:
                            item["deliveryStatus"] = "delivered"
                            item["externalAcknowledged"] = True
                            item["downloadReady"] = True
                elif (
                    scenario == "prior_export_delivered_then_pending_preflight"
                    and self._operator_gets == 1
                ) or (
                    scenario == "prior_export_delivered_then_pending_refusal"
                    and self._operator_gets == 2
                ) or (
                    scenario == "cross_probe_h5_delivered_then_h6_pending"
                    and self._operator_gets == 3
                ):
                    for item in resp.payload["items"]:
                        if item["id"] == prior["export_id"]:
                            item["deliveryStatus"] = "pending"
                            item["externalAcknowledged"] = False
                            item["downloadReady"] = False
                elif self._created_id is not None:
                    for item in resp.payload["items"]:
                        if (
                            scenario == "new_export_delivered_then_pending"
                            and item["id"] == self._created_id
                        ):
                            item["deliveryStatus"] = "pending"
                            item["externalAcknowledged"] = False
                            item["downloadReady"] = False
                        elif (
                            scenario == "prior_export_delivered_then_pending_readback"
                            and item["id"] == prior["export_id"]
                        ):
                            item["deliveryStatus"] = "pending"
                            item["externalAcknowledged"] = False
                            item["downloadReady"] = False
                        elif (
                            scenario == "wrong_audit_event_id_on_operator_readback"
                            and item["id"] == self._created_id
                        ):
                            item["auditEventId"] = "evt-wrong-audit-id"
            elif (
                method == "GET"
                and bare == "/api/v1/audit/evidence/exports"
                and is_foreign_exporter
                and resp.status == 200
            ):
                self._foreign_canonical_gets += 1
                if (
                    scenario == "cross_probe_f3_delivered_then_f4_pending"
                    and self._foreign_canonical_gets == 2
                ):
                    for row in resp.payload["exports"]:
                        if row["export_id"] == foreign_prior["export_id"]:
                            row["delivery_status"] = "delivered"
                            row["external_acknowledged"] = True
                            row["download_ready"] = True
            elif (
                method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and is_foreign_exporter
                and resp.status == 200
            ):
                self._foreign_operator_gets += 1
                if (
                    scenario == "cross_probe_f2_delivered_then_f3_pending"
                    and self._foreign_operator_gets == 1
                ):
                    for item in resp.payload["items"]:
                        if item["id"] == foreign_prior["export_id"]:
                            item["deliveryStatus"] = "delivered"
                            item["externalAcknowledged"] = True
                            item["downloadReady"] = True
            return resp

    web = SequentialRegressionWeb()
    web.evidence_exports = [deepcopy(prior), deepcopy(foreign_prior)]
    receipt, _, _ = run(web, selection=["governance"])
    entry = receipt["journeys"]["governance"]
    expected_status = (
        "BLOCKED" if scenario == "prior_export_delivered_then_pending_preflight" else "FAILED"
    )
    assert entry["status"] == expected_status, (scenario, entry["first_failure"])
    assert expected_blocker in blockers(receipt, "governance"), (
        scenario,
        blockers(receipt, "governance"),
    )


def test_governance_runner_and_receipt_accept_mid_probe_delivery_completion_home_and_foreign() -> None:
    """Valid pending -> delivered completion mid-probe passes runner and full receipt chain."""
    prior = {
        "_requested_by": account_id("governance.auditor"),
        "export_id": "evd-prior-mid-probe-home",
        "decision_id": "sitescore-decision-prior-mid-home",
        "reason": "Prior home canonical retained export",
        "generated_at": "2026-06-01T09:00:00+00:00",
        "period_start": "2026-05-01T00:00:00+00:00",
        "period_end": "2026-05-31T23:59:59+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-06-01T09:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": "pending",
        "external_acknowledged": False,
        "download_ready": False,
    }
    foreign_prior = {
        **deepcopy(prior),
        "_requested_by": account_id("foreign.auditor"),
        "_tenant_id": FOREIGN_TENANT,
        "export_id": "evd-prior-mid-probe-foreign",
        "decision_id": "sitescore-decision-prior-mid-foreign",
        "reason": "Prior foreign canonical retained export",
    }

    class MidProbeDeliveryWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self._home_canonical_gets = 0
            self._foreign_operator_gets = 0

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            headers = {
                str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
            }
            cookie = headers.get("cookie", "")
            is_home = "odp_session=sess-governance.auditor" in cookie
            is_foreign = "odp_session=sess-foreign.auditor" in cookie
            resp = super().request(method, path, **kwargs)
            if (
                method == "GET"
                and bare == "/api/v1/audit/evidence/exports"
                and is_home
                and resp.status == 200
            ):
                self._home_canonical_gets += 1
                # Complete home prior export delivery between H3 (decision probe canonical)
                # and H4 (decision probe operator).
                if self._home_canonical_gets == 2:
                    self.evidence_exports[0].update(
                        delivery_status="delivered",
                        external_acknowledged=True,
                        download_ready=True,
                    )
            elif (
                method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and is_foreign
                and resp.status == 200
            ):
                self._foreign_operator_gets += 1
                # Complete foreign prior export delivery between F2 (preflight operator)
                # and F3 (cross-tenant probe canonical).
                if self._foreign_operator_gets == 1:
                    self.evidence_exports[1].update(
                        delivery_status="delivered",
                        external_acknowledged=True,
                        download_ready=True,
                    )
            return resp

    web = MidProbeDeliveryWeb()
    web.evidence_exports = [deepcopy(prior), deepcopy(foreign_prior)]
    receipt, _, _ = run(web, selection=["governance"])
    entry = receipt["journeys"]["governance"]
    assert entry["status"] == "PASSED", entry["first_failure"]
    cap = entry["captured"]
    assert cap["exporter_read"]["exports"][0]["delivery_status"] == "pending"
    assert cap["exporter_read"]["operator_packages"][0]["deliveryStatus"] == "pending"
    assert cap["decision_role_export_denied"]["exporter_exports"][0]["delivery_status"] == "pending"
    assert (
        cap["decision_role_export_denied"]["exporter_operator_packages"][0]["deliveryStatus"]
        == "delivered"
    )
    assert cap["cross_tenant_export_denied"]["exporter_exports"][0]["delivery_status"] == "delivered"
    assert (
        cap["cross_tenant_export_denied"]["exporter_operator_packages"][0]["deliveryStatus"]
        == "delivered"
    )
    assert cap["foreign_exporter_read"]["exports"][0]["delivery_status"] == "pending"
    assert cap["foreign_exporter_read"]["operator_packages"][0]["deliveryStatus"] == "pending"
    assert cap["cross_tenant_export_denied"]["foreign_exports"][0]["delivery_status"] == "delivered"
    assert (
        cap["cross_tenant_export_denied"]["foreign_operator_packages"][0]["deliveryStatus"]
        == "delivered"
    )
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []


@pytest.mark.parametrize(
    ("target", "expected_blocker", "cap_key", "field", "count_field"),
    [
        (
            "decision_canonical",
            "negative:decision_role_export_denied",
            "decision_role_export_denied",
            "exporter_exports",
            "exporter_exports_count",
        ),
        (
            "decision_operator",
            "negative:decision_role_export_denied",
            "decision_role_export_denied",
            "exporter_operator_packages",
            "exporter_operator_packages_count",
        ),
        (
            "cross_home_canonical",
            "negative:cross_tenant_export_denied",
            "cross_tenant_export_denied",
            "exporter_exports",
            "exporter_exports_count",
        ),
        (
            "cross_home_operator",
            "negative:cross_tenant_export_denied",
            "cross_tenant_export_denied",
            "exporter_operator_packages",
            "exporter_operator_packages_count",
        ),
        (
            "cross_foreign_canonical",
            "negative:cross_tenant_export_denied",
            "cross_tenant_export_denied",
            "foreign_exports",
            "foreign_exports_count",
        ),
        (
            "cross_foreign_operator",
            "negative:cross_tenant_export_denied",
            "cross_tenant_export_denied",
            "foreign_operator_packages",
            "foreign_operator_packages_count",
        ),
        (
            "readback_operator",
            "readback:exporter_served_decision",
            "exporter_readback",
            "operator_packages",
            "operator_packages_count",
        ),
        (
            "readback_foreign_canonical",
            "readback:exporter_served_decision",
            "exporter_readback",
            "foreign_exports",
            "foreign_exports_count",
        ),
        (
            "readback_foreign_operator",
            "readback:exporter_served_decision",
            "exporter_readback",
            "foreign_operator_packages",
            "foreign_operator_packages_count",
        ),
    ],
)
def test_cli_failure_receipt_omits_unverified_raw_history_rows(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    expected_blocker: str,
    cap_key: str,
    field: str,
    count_field: str,
) -> None:
    """Finding 4: CLI failure receipts must never persist unverified cross-tenant/raw rows."""
    leaked_id = "evd-leaked-secret-row"
    leaked_reason = "TOP-SECRET-FOREIGN-ROW"

    class LeakWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self._home_canonical_gets = 0
            self._home_operator_gets = 0
            self._foreign_canonical_gets = 0
            self._foreign_operator_gets = 0

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            headers = {
                str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
            }
            cookie = headers.get("cookie", "")
            is_home = "odp_session=sess-governance.auditor" in cookie
            is_foreign = "odp_session=sess-foreign.auditor" in cookie
            resp = super().request(method, path, **kwargs)
            if method != "GET" or resp.status != 200:
                return resp

            inject_canonical = False
            inject_operator = False
            wrong_tenant = FOREIGN_TENANT if is_home else TENANT

            if bare == "/api/v1/audit/evidence/exports" and is_home:
                self._home_canonical_gets += 1
                if (target == "decision_canonical" and self._home_canonical_gets == 2) or (
                    target == "cross_home_canonical" and self._home_canonical_gets == 3
                ):
                    inject_canonical = True
            elif bare == "/api/v1/operator/governance/evidence-packages" and is_home:
                self._home_operator_gets += 1
                if (
                    (target == "decision_operator" and self._home_operator_gets == 2)
                    or (target == "cross_home_operator" and self._home_operator_gets == 3)
                    or (target == "readback_operator" and self._home_operator_gets == 4)
                ):
                    inject_operator = True
            elif bare == "/api/v1/audit/evidence/exports" and is_foreign:
                self._foreign_canonical_gets += 1
                if (target == "cross_foreign_canonical" and self._foreign_canonical_gets == 2) or (
                    target == "readback_foreign_canonical" and self._foreign_canonical_gets == 3
                ):
                    inject_canonical = True
            elif bare == "/api/v1/operator/governance/evidence-packages" and is_foreign:
                self._foreign_operator_gets += 1
                if (target == "cross_foreign_operator" and self._foreign_operator_gets == 2) or (
                    target == "readback_foreign_operator" and self._foreign_operator_gets == 3
                ):
                    inject_operator = True

            if inject_canonical:
                payload = deepcopy(resp.payload)
                payload["exports"].append(
                    {
                        "export_id": leaked_id,
                        "decision_id": "dec-leaked-foreign",
                        "tenant_id": wrong_tenant,
                        "reason": leaked_reason,
                        "generated_at": "2026-06-01T09:00:00+00:00",
                        "period_start": "2026-05-01T00:00:00+00:00",
                        "period_end": "2026-05-31T23:59:59+00:00",
                        "classification": "confidential",
                        "masked": True,
                        "retain_until": "2031-06-01T09:00:00+00:00",
                        "legal_hold": False,
                        "purged_at": None,
                        "delivery_status": "pending",
                        "external_acknowledged": False,
                        "download_ready": False,
                    }
                )
                return Resp(resp.status, payload, resp.headers)
            if inject_operator:
                payload = deepcopy(resp.payload)
                payload["items"].append(
                    {
                        "id": leaked_id,
                        "decisionId": "dec-leaked-foreign",
                        "tenantId": wrong_tenant,
                        "reason": leaked_reason,
                        "range": "2026-05-01T00:00:00+00:00 – 2026-05-31T23:59:59+00:00",
                        "t": "2026-06-01T09:00:00+00:00",
                        "retainUntil": "2031-06-01T09:00:00+00:00",
                        "legalHold": False,
                        "purgedAt": None,
                        "deliveryStatus": "pending",
                        "externalAcknowledged": False,
                        "downloadReady": False,
                    }
                )
                return Resp(resp.status, payload, resp.headers)
            return resp

    web = LeakWeb()
    api = RuntimeApi()

    class _FakeGate:
        @staticmethod
        def _normalize_origin(url: str, allow_http: bool = False) -> str:
            return url

        @staticmethod
        def UrllibHttpClient(base: str, **_kwargs: Any) -> Any:
            return web if base == WEB_ORIGIN else api

    monkeypatch.setattr(bj, "_load_gate_module", lambda: _FakeGate())
    monkeypatch.setattr(bj, "PlaywrightUiDriver", lambda: OfflineUi())

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(FULL_MANIFEST), encoding="utf-8")
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps(scope_document()), encoding="utf-8")
    output = tmp_path / f"failure-{target}.json"
    for key, value in credential_env().items():
        clean_env.setenv(key, value)

    exit_code = bj.main(
        [
            "--journey",
            "governance",
            "--release-manifest",
            str(manifest_path),
            "--expected-sha",
            SHA,
            "--expected-manifest-digest",
            DIGEST,
            "--scope",
            str(scope_path),
            "--web-url",
            WEB_ORIGIN,
            "--api-url",
            "https://api.invalid",
            "--output",
            str(output),
        ]
    )
    assert exit_code == 1
    raw_text = output.read_text(encoding="utf-8")
    receipt = json.loads(raw_text)
    entry = receipt["journeys"]["governance"]
    assert entry["status"] == "FAILED", (target, entry["first_failure"])
    assert expected_blocker in blockers(receipt, "governance"), (
        target,
        blockers(receipt, "governance"),
    )
    assert leaked_id not in raw_text, target
    assert leaked_reason not in raw_text, target
    if cap_key == "exporter_readback":
        _assert_no_unconfirmed_export_saved(entry)
    else:
        assert entry["captured"][cap_key][field] is None, target
        assert entry["captured"][cap_key][count_field] is None, target
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)


@pytest.mark.parametrize(
    "case_name,expected_blocker,captured_absent",
    [
        ("preflight_home_canonical_foreign_decision", "read:governance_history", ("exporter_read", "foreign_exporter_read")),
        ("preflight_home_operator_foreign_decision_id", "read:governance_history", ("exporter_read", "foreign_exporter_read")),
        ("preflight_home_operator_foreign_entity_ref", "read:governance_history", ("exporter_read", "foreign_exporter_read")),
        ("preflight_foreign_canonical_home_decision", "read:governance_history", ("exporter_read", "foreign_exporter_read")),
        ("preflight_foreign_operator_home_decision_id", "read:governance_history", ("exporter_read", "foreign_exporter_read")),
        ("preflight_foreign_operator_home_entity_ref", "read:governance_history", ("exporter_read", "foreign_exporter_read")),
        ("readback_canonical_foreign_decision", "readback:exporter_evidence_exports", ("exporter_readback",)),
        ("readback_canonical_wrong_tenant", "readback:exporter_evidence_exports", ("exporter_readback",)),
        ("readback_canonical_new_row_forbidden_token", "readback:exporter_evidence_exports", ("exporter_readback",)),
        ("readback_canonical_new_row_extra_field", "readback:exporter_evidence_exports", ("exporter_readback",)),
        ("readback_operator_new_row_forbidden_token", "readback:exporter_served_decision", ()),
        ("readback_operator_new_row_extra_field", "readback:exporter_served_decision", ()),
    ],
)
def test_cli_failure_receipt_preflight_and_readback_isolation_and_unapproved_fields(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    expected_blocker: str,
    captured_absent: tuple[str, ...],
) -> None:
    """Round-14 Findings 1 & 4: CLI failure receipts must never leak unapproved rows or body fragments."""
    leaked_id = "evd-r14-leaked-row"
    leaked_reason = "TOP-SECRET-R14-LEAK-REASON"
    leaked_token = "SECRET-R14-BEARER-TOK"
    leaked_extra = "UNAPPROVED-R14-EXTRA-VAL"
    home_dec = "sitescore-decision-7001"
    foreign_dec = "sitescore-decision-foreign-9001"

    class R14LeakWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self._home_canonical_gets = 0
            self._home_operator_gets = 0
            self._foreign_canonical_gets = 0
            self._foreign_operator_gets = 0

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            headers = {
                str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
            }
            cookie = headers.get("cookie", "")
            is_home = "odp_session=sess-governance.auditor" in cookie
            is_foreign = "odp_session=sess-foreign.auditor" in cookie
            resp = super().request(method, path, **kwargs)
            if method != "GET" or resp.status != 200:
                return resp

            def _canon_row(dec_id: str, *, extra_tenant: str | None = None) -> dict[str, Any]:
                row: dict[str, Any] = {
                    "export_id": leaked_id,
                    "decision_id": dec_id,
                    "reason": leaked_reason,
                    "generated_at": "2026-06-01T09:00:00+00:00",
                    "period_start": "2026-05-01T00:00:00+00:00",
                    "period_end": "2026-05-31T23:59:59+00:00",
                    "classification": "confidential",
                    "masked": True,
                    "retain_until": "2031-06-01T09:00:00+00:00",
                    "legal_hold": False,
                    "purged_at": None,
                    "delivery_status": "pending",
                    "external_acknowledged": False,
                    "download_ready": False,
                }
                if extra_tenant is not None:
                    row["tenant_id"] = extra_tenant
                return row

            def _op_row(dec_id: str, entity_ref: str) -> dict[str, Any]:
                return {
                    "id": leaked_id,
                    "decisionId": dec_id,
                    "entityRef": entity_ref,
                    "reason": leaked_reason,
                    "range": "2026-05-01T00:00:00+00:00 – 2026-05-31T23:59:59+00:00",
                    "t": "2026-06-01T09:00:00+00:00",
                    "retainUntil": "2031-06-01T09:00:00+00:00",
                    "legalHold": False,
                    "purgedAt": None,
                    "deliveryStatus": "pending",
                    "externalAcknowledged": False,
                    "downloadReady": False,
                }

            if bare == "/api/v1/audit/evidence/exports" and is_home:
                self._home_canonical_gets += 1
                payload = deepcopy(resp.payload)
                if case_name == "preflight_home_canonical_foreign_decision" and self._home_canonical_gets == 1:
                    payload["exports"].append(_canon_row(foreign_dec))
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "readback_canonical_foreign_decision" and self._home_canonical_gets == 4:
                    payload["exports"].append(_canon_row(foreign_dec))
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "readback_canonical_wrong_tenant" and self._home_canonical_gets == 4:
                    payload["exports"].append(_canon_row(home_dec, extra_tenant=FOREIGN_TENANT))
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "readback_canonical_new_row_forbidden_token" and self._home_canonical_gets == 4:
                    payload["exports"][-1]["token"] = leaked_token
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "readback_canonical_new_row_extra_field" and self._home_canonical_gets == 4:
                    payload["exports"][-1]["internal_dump"] = leaked_extra
                    return Resp(resp.status, payload, resp.headers)
            elif bare == "/api/v1/operator/governance/evidence-packages" and is_home:
                self._home_operator_gets += 1
                payload = deepcopy(resp.payload)
                if case_name == "preflight_home_operator_foreign_decision_id" and self._home_operator_gets == 1:
                    payload["items"].append(_op_row(foreign_dec, "unrelated-ref"))
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "preflight_home_operator_foreign_entity_ref" and self._home_operator_gets == 1:
                    payload["items"].append(_op_row("unrelated-dec", foreign_dec))
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "readback_operator_new_row_forbidden_token" and self._home_operator_gets == 4:
                    payload["items"][-1]["token"] = leaked_token
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "readback_operator_new_row_extra_field" and self._home_operator_gets == 4:
                    payload["items"][-1]["internal_dump"] = leaked_extra
                    return Resp(resp.status, payload, resp.headers)
            elif bare == "/api/v1/audit/evidence/exports" and is_foreign:
                self._foreign_canonical_gets += 1
                if case_name == "preflight_foreign_canonical_home_decision" and self._foreign_canonical_gets == 1:
                    payload = deepcopy(resp.payload)
                    payload["exports"].append(_canon_row(home_dec))
                    return Resp(resp.status, payload, resp.headers)
            elif bare == "/api/v1/operator/governance/evidence-packages" and is_foreign:
                self._foreign_operator_gets += 1
                payload = deepcopy(resp.payload)
                if case_name == "preflight_foreign_operator_home_decision_id" and self._foreign_operator_gets == 1:
                    payload["items"].append(_op_row(home_dec, "unrelated-ref"))
                    return Resp(resp.status, payload, resp.headers)
                if case_name == "preflight_foreign_operator_home_entity_ref" and self._foreign_operator_gets == 1:
                    payload["items"].append(_op_row("unrelated-dec", home_dec))
                    return Resp(resp.status, payload, resp.headers)
            return resp

    web = R14LeakWeb()
    api = RuntimeApi()

    class _FakeGate:
        @staticmethod
        def _normalize_origin(url: str, allow_http: bool = False) -> str:
            return url

        @staticmethod
        def UrllibHttpClient(base: str, **_kwargs: Any) -> Any:
            return web if base == WEB_ORIGIN else api

    monkeypatch.setattr(bj, "_load_gate_module", lambda: _FakeGate())
    monkeypatch.setattr(bj, "PlaywrightUiDriver", lambda: OfflineUi())

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(FULL_MANIFEST), encoding="utf-8")
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps(scope_document()), encoding="utf-8")
    output = tmp_path / f"r14-failure-{case_name}.json"
    for key, value in credential_env().items():
        clean_env.setenv(key, value)

    exit_code = bj.main(
        [
            "--journey",
            "governance",
            "--release-manifest",
            str(manifest_path),
            "--expected-sha",
            SHA,
            "--expected-manifest-digest",
            DIGEST,
            "--scope",
            str(scope_path),
            "--web-url",
            WEB_ORIGIN,
            "--api-url",
            "https://api.invalid",
            "--output",
            str(output),
        ]
    )
    assert exit_code == 1
    raw_text = output.read_text(encoding="utf-8")
    receipt = json.loads(raw_text)
    entry = receipt["journeys"]["governance"]
    assert entry["status"] == "FAILED", (case_name, entry["first_failure"])
    assert expected_blocker in blockers(receipt, "governance"), (
        case_name,
        blockers(receipt, "governance"),
    )
    for secret in (leaked_id, leaked_reason, leaked_token, leaked_extra):
        assert secret not in raw_text, (case_name, secret)
    assert bj._forbidden_keys(receipt) == [], case_name
    for absent_key in captured_absent:
        assert absent_key not in entry["captured"], (case_name, absent_key)
    if case_name.startswith("readback_"):
        _assert_no_unconfirmed_export_saved(entry)
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)


@pytest.mark.parametrize(
    "case_name,expected_blocker,expect_pass",
    [
        ("prior_program_label_object", "read:governance_history", False),
        ("prior_entity_ref_missing", "read:governance_history", False),
        ("prior_entity_ref_mismatch", "read:governance_history", False),
        ("readback_entity_ref_missing", "readback:exporter_served_decision", False),
        ("readback_entity_ref_mismatch", "readback:exporter_served_decision", False),
        ("source_decision_version_object", "read:governance_history", False),
        ("source_decision_version_string", "read:governance_history", False),
        ("prior_legal_nullables", None, True),
    ],
)
def test_round15_cli_projection_types_entity_ref_and_source_diagnostics(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    expected_blocker: str | None,
    expect_pass: bool,
) -> None:
    """Round-15 Finding 1: validate projection value types, entityRef==decisionId, and fixed diagnostics."""
    secret_obj_val = "SECRET-R15-OBJ-VALUE"
    secret_ver_val = "SECRET-R15-RAW-VER"
    prior_id = "evd-r15-prior-0001"
    prior_dec = "sitescore-decision-r15-prior"

    class R15ProjWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            if case_name.startswith("prior_"):
                row: dict[str, Any] = {
                    "_requested_by": account_id("governance.auditor"),
                    "_tenant_id": TENANT,
                    "_audit_event_id": "evt-r15-prior-0001",
                    "_correlation_id": "corr-r15-prior-0001",
                    "_bundle_checksum": "a" * 64,
                    "_record_hash": "b" * 64,
                    "_source_digest": None if case_name == "prior_legal_nullables" else "c" * 64,
                    "_artifact_sha256": None if case_name == "prior_legal_nullables" else "d" * 64,
                    "_program_label": (
                        {"nested": secret_obj_val}
                        if case_name == "prior_program_label_object"
                        else None
                    ),
                    "_decision_version": None if case_name == "prior_legal_nullables" else 1,
                    "export_id": prior_id,
                    "decision_id": prior_dec,
                    "reason": "Prior export for R15 type check",
                    "generated_at": "2026-06-01T09:00:00+00:00",
                    "period_start": "2026-05-01T00:00:00+00:00",
                    "period_end": "2026-05-31T23:59:59+00:00",
                    "classification": "confidential",
                    "masked": True,
                    "retain_until": "2031-06-01T09:00:00+00:00",
                    "legal_hold": False,
                    "purged_at": None,
                    "delivery_status": "pending",
                    "external_acknowledged": False,
                    "download_ready": False,
                }
                self.evidence_exports = [row]

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            bare = urllib.parse.urlsplit(path).path
            resp = super().request(method, path, **kwargs)
            if method != "GET" or resp.status != 200:
                return resp
            if bare == "/api/v1/operator/governance/evidence-packages":
                payload = deepcopy(resp.payload)
                items = payload.get("items")
                if isinstance(items, list) and items:
                    if case_name == "prior_entity_ref_missing":
                        for item in items:
                            if item.get("id") == prior_id:
                                item.pop("entityRef", None)
                        return Resp(resp.status, payload, resp.headers)
                    if case_name == "prior_entity_ref_mismatch":
                        for item in items:
                            if item.get("id") == prior_id:
                                item["entityRef"] = "sitescore-decision-other-mismatch"
                        return Resp(resp.status, payload, resp.headers)
                    if case_name == "readback_entity_ref_missing":
                        for item in items:
                            if item.get("id") != prior_id:
                                item.pop("entityRef", None)
                        return Resp(resp.status, payload, resp.headers)
                    if case_name == "readback_entity_ref_mismatch":
                        for item in items:
                            if item.get("id") != prior_id:
                                item["entityRef"] = "sitescore-decision-other-mismatch"
                        return Resp(resp.status, payload, resp.headers)
            elif bare == "/api/v1/audit/evidence/sources":
                if case_name in {"source_decision_version_object", "source_decision_version_string"}:
                    payload = deepcopy(resp.payload)
                    for src in payload.get("sources", []):
                        if src.get("decision_id") == "sitescore-decision-7001":
                            src["decision_version"] = (
                                {"secret": secret_ver_val}
                                if case_name == "source_decision_version_object"
                                else secret_ver_val
                            )
                    return Resp(resp.status, payload, resp.headers)
            return resp

    web = R15ProjWeb()
    api = RuntimeApi()

    class _FakeGate:
        @staticmethod
        def _normalize_origin(url: str, allow_http: bool = False) -> str:
            return url

        @staticmethod
        def UrllibHttpClient(base: str, **_kwargs: Any) -> Any:
            return web if base == WEB_ORIGIN else api

    monkeypatch.setattr(bj, "_load_gate_module", lambda: _FakeGate())
    monkeypatch.setattr(bj, "PlaywrightUiDriver", lambda: OfflineUi())

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(FULL_MANIFEST), encoding="utf-8")
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps(scope_document()), encoding="utf-8")
    output = tmp_path / f"r15-proj-{case_name}.json"
    for key, value in credential_env().items():
        clean_env.setenv(key, value)

    exit_code = bj.main(
        [
            "--journey",
            "governance",
            "--release-manifest",
            str(manifest_path),
            "--expected-sha",
            SHA,
            "--expected-manifest-digest",
            DIGEST,
            "--scope",
            str(scope_path),
            "--web-url",
            WEB_ORIGIN,
            "--api-url",
            "https://api.invalid",
            "--output",
            str(output),
        ]
    )
    raw_text = output.read_text(encoding="utf-8")
    receipt = json.loads(raw_text)
    entry = receipt["journeys"]["governance"]
    if expect_pass:
        assert exit_code == 0, entry["first_failure"]
        assert entry["status"] == "PASSED"
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []
    else:
        assert exit_code == 1, case_name
        assert entry["status"] in {"FAILED", "BLOCKED"}, (case_name, entry["status"])
        assert expected_blocker in blockers(receipt, "governance"), (
            case_name,
            blockers(receipt, "governance"),
        )
        assert secret_obj_val not in raw_text, case_name
        assert secret_ver_val not in raw_text, case_name
        if case_name.startswith("source_"):
            assert "source decision_version invalid" in raw_text, case_name
        if case_name.startswith("prior_"):
            assert "exporter_read" not in entry["captured"], case_name
        elif case_name.startswith("readback_"):
            _assert_no_unconfirmed_export_saved(entry)
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)


@pytest.mark.parametrize(
    "shared_ids,expect_pass",
    [
        (True, False),
        (False, True),
    ],
)
def test_round15_cli_cross_tenant_export_id_disjointness(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_ids: bool,
    expect_pass: bool,
) -> None:
    """Round-15 Finding 2: two tenants sharing an export_id for unrelated decisions must fail."""
    home_export_id = "evd-shared-cross-tenant-id"
    foreign_export_id = home_export_id if shared_ids else "evd-distinct-foreign-id"
    unrelated_dec = "sitescore-decision-unrelated-shared"

    def _prior(owner: str, tenant_id: str, export_id: str, dec_id: str) -> dict[str, Any]:
        return {
            "_requested_by": owner,
            "_tenant_id": tenant_id,
            "_audit_event_id": f"evt-{export_id}-{tenant_id[:6]}",
            "_correlation_id": f"corr-{export_id}-{tenant_id[:6]}",
            "_source_digest": "c" * 64,
            "_artifact_sha256": "d" * 64,
            "_bundle_checksum": "a" * 64,
            "_record_hash": "b" * 64,
            "_program_label": None,
            "_decision_version": 1,
            "export_id": export_id,
            "decision_id": dec_id,
            "reason": "Prior export for disjointness check",
            "generated_at": "2026-06-01T09:00:00+00:00",
            "period_start": "2026-05-01T00:00:00+00:00",
            "period_end": "2026-05-31T23:59:59+00:00",
            "classification": "confidential",
            "masked": True,
            "retain_until": "2031-06-01T09:00:00+00:00",
            "legal_hold": False,
            "purged_at": None,
            "delivery_status": "pending",
            "external_acknowledged": False,
            "download_ready": False,
        }

    web = BusinessWeb()
    web.evidence_exports = [
        _prior(account_id("governance.auditor"), TENANT, home_export_id, unrelated_dec),
        _prior(account_id("foreign.auditor"), FOREIGN_TENANT, foreign_export_id, unrelated_dec),
    ]
    api = RuntimeApi()

    class _FakeGate:
        @staticmethod
        def _normalize_origin(url: str, allow_http: bool = False) -> str:
            return url

        @staticmethod
        def UrllibHttpClient(base: str, **_kwargs: Any) -> Any:
            return web if base == WEB_ORIGIN else api

    monkeypatch.setattr(bj, "_load_gate_module", lambda: _FakeGate())
    monkeypatch.setattr(bj, "PlaywrightUiDriver", lambda: OfflineUi())

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(FULL_MANIFEST), encoding="utf-8")
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps(scope_document()), encoding="utf-8")
    output = tmp_path / f"r15-disjoint-{shared_ids}.json"
    for key, value in credential_env().items():
        clean_env.setenv(key, value)

    exit_code = bj.main(
        [
            "--journey",
            "governance",
            "--release-manifest",
            str(manifest_path),
            "--expected-sha",
            SHA,
            "--expected-manifest-digest",
            DIGEST,
            "--scope",
            str(scope_path),
            "--web-url",
            WEB_ORIGIN,
            "--api-url",
            "https://api.invalid",
            "--output",
            str(output),
        ]
    )
    raw_text = output.read_text(encoding="utf-8")
    receipt = json.loads(raw_text)
    entry = receipt["journeys"]["governance"]
    if expect_pass:
        assert exit_code == 0, entry["first_failure"]
        assert entry["status"] == "PASSED"
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []
    else:
        assert exit_code == 1
        assert entry["status"] in {"FAILED", "BLOCKED"}, entry["status"]
        assert blockers(receipt, "governance") == {"read:governance_history": "tenant-isolation"}
        assert "exporter_read" not in entry["captured"]
        assert "foreign_exporter_read" not in entry["captured"]
        assert home_export_id not in raw_text
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)


# ---------------------------------------------------------------------------
# Round-16: Systematic governance export invariant matrix (24 cells)
#   tenant (home, foreign)
#   x projection (canonical, operator)
#   x timepoint (pre_write, post_denial_probes, post_formal_write)
#   x checker (runner, gate)
# ---------------------------------------------------------------------------

def _r16_prior_export_row(
    owner: str,
    tenant_id: str,
    export_id: str,
    dec_id: str,
    *,
    nullable_fields: bool = False,
) -> dict[str, Any]:
    return {
        "_requested_by": owner,
        "_tenant_id": tenant_id,
        "_audit_event_id": f"evt-{export_id}",
        "_correlation_id": f"corr-{export_id}",
        "_source_digest": None if nullable_fields else "c" * 64,
        "_artifact_sha256": None if nullable_fields else "d" * 64,
        "_bundle_checksum": "a" * 64,
        "_record_hash": "b" * 64,
        "_program_label": None if nullable_fields else "prior-program",
        "_decision_version": None if nullable_fields else 1,
        "export_id": export_id,
        "decision_id": dec_id,
        "reason": "Prior export baseline",
        "generated_at": "2026-06-01T09:00:00+00:00",
        "period_start": "2026-05-01T00:00:00+00:00",
        "period_end": "2026-05-31T23:59:59+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-06-01T09:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": "pending",
        "external_acknowledged": False,
        "download_ready": False,
    }


def _r16_extra_canonical_row(export_id: str, dec_id: str, reason: str) -> dict[str, Any]:
    return {
        "export_id": export_id,
        "decision_id": dec_id,
        "reason": reason,
        "generated_at": "2026-10-08T08:00:00+00:00",
        "period_start": "2026-10-01T00:00:00+00:00",
        "period_end": "2026-10-08T00:00:00+00:00",
        "classification": "confidential",
        "masked": True,
        "retain_until": "2031-10-08T08:00:00+00:00",
        "legal_hold": False,
        "purged_at": None,
        "delivery_status": "pending",
        "external_acknowledged": False,
        "download_ready": False,
    }


def _r16_extra_operator_row(export_id: str, dec_id: str, owner: str, reason: str) -> dict[str, Any]:
    return {
        "id": export_id,
        "range": "2026-10-01T00:00:00+00:00 – 2026-10-08T00:00:00+00:00",
        "mod": "SiteScore",
        "fmt": "json",
        "t": "2026-10-08T08:00:00+00:00",
        "by": owner,
        "module": "SiteScore",
        "entityRef": dec_id,
        "decisionId": dec_id,
        "decisionVersion": 1,
        "sections": ["decision_log", "audit"],
        "reason": reason,
        "programLabel": None,
        "auditEventId": f"evt-{export_id}",
        "correlationId": f"corr-{export_id}",
        "sourceDigest": "c" * 64,
        "artifactSha256": "d" * 64,
        "bundleChecksum": "a" * 64,
        "recordHash": "b" * 64,
        "classification": "confidential",
        "retentionPolicy": bj.OPERATOR_EXPORT_RETENTION_CLASS,
        "retainUntil": "2031-10-08T08:00:00+00:00",
        "legalHold": False,
        "purgedAt": None,
        "deliveryStatus": "pending",
        "externalAcknowledged": False,
        "downloadReady": False,
    }


def _r16_seed_priors(web: BusinessWeb) -> None:
    web.evidence_exports = [
        _r16_prior_export_row(
            account_id("governance.auditor"),
            TENANT,
            "evd-r16-home-prior",
            "sitescore-decision-home-prior",
            nullable_fields=True,
        ),
        _r16_prior_export_row(
            account_id("foreign.auditor"),
            FOREIGN_TENANT,
            "evd-r16-foreign-prior",
            "sitescore-decision-foreign-prior",
            nullable_fields=True,
        ),
    ]


def _r16_run_governance(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    web: BusinessWeb,
    tag: str,
) -> tuple[int, str, dict[str, Any]]:
    api = RuntimeApi()

    class _FakeGate:
        @staticmethod
        def _normalize_origin(url: str, allow_http: bool = False) -> str:
            return url

        @staticmethod
        def UrllibHttpClient(base: str, **_kwargs: Any) -> Any:
            return web if base == WEB_ORIGIN else api

    monkeypatch.setattr(bj, "_load_gate_module", lambda: _FakeGate())
    monkeypatch.setattr(bj, "PlaywrightUiDriver", lambda: OfflineUi())

    manifest_path = tmp_path / f"manifest-{tag}.json"
    manifest_path.write_text(json.dumps(FULL_MANIFEST), encoding="utf-8")
    scope_path = tmp_path / f"scope-{tag}.json"
    scope_path.write_text(json.dumps(scope_document()), encoding="utf-8")
    output = tmp_path / f"receipt-{tag}.json"
    for key, value in credential_env().items():
        clean_env.setenv(key, value)

    rc = bj.main(
        [
            "--journey",
            "governance",
            "--release-manifest",
            str(manifest_path),
            "--expected-sha",
            SHA,
            "--expected-manifest-digest",
            DIGEST,
            "--scope",
            str(scope_path),
            "--web-url",
            WEB_ORIGIN,
            "--api-url",
            "https://api.invalid",
            "--output",
            str(output),
        ]
    )
    raw = output.read_text(encoding="utf-8")
    return rc, raw, json.loads(raw)


_R16_SENTINEL = "R16-SECRET-LEAK-TOKEN"
_R16_HOME_DEC = "sitescore-decision-7001"
_R16_FOREIGN_DEC = "sitescore-decision-foreign-9001"

# Each entry: (case_id, tenant, projection, timepoint, checker, expected_pass, mutation)
GOVERNANCE_EXPORT_INVARIANT_CASES: list[tuple[str, str, str, str, str, bool, str]] = []
for _tenant in ("home", "foreign"):
    for _proj in ("canonical", "operator"):
        for _tp in ("pre_write", "post_denial_probes", "post_formal_write"):
            for _checker in ("runner", "gate"):
                GOVERNANCE_EXPORT_INVARIANT_CASES.append(
                    (
                        f"pass__{_tenant}__{_proj}__{_tp}__{_checker}",
                        _tenant,
                        _proj,
                        _tp,
                        _checker,
                        True,
                        "none",
                    )
                )

_R16_COUNTEREXAMPLES = (
    # pre_write
    ("home", "canonical", "pre_write", "foreign_decision_leaked"),
    ("home", "operator", "pre_write", "program_label_object"),
    ("foreign", "canonical", "pre_write", "home_decision_leaked"),
    ("foreign", "operator", "pre_write", "program_label_object"),
    # post_denial_probes
    ("home", "canonical", "post_denial_probes", "unexpected_new_export"),
    ("home", "operator", "post_denial_probes", "unexpected_new_export"),
    ("foreign", "canonical", "post_denial_probes", "unexpected_new_export"),
    ("foreign", "operator", "post_denial_probes", "unexpected_new_export"),
    # post_formal_write
    ("home", "canonical", "post_formal_write", "extra_unapproved_field"),
    ("home", "operator", "post_formal_write", "bundle_checksum_mismatch"),
    ("home", "operator", "post_formal_write", "source_digest_missing"),
    ("home", "operator", "post_formal_write", "source_digest_mismatch"),
    ("foreign", "canonical", "post_formal_write", "unexpected_new_export_canonical_only"),
    ("foreign", "operator", "post_formal_write", "unexpected_new_export_operator_only"),
)
for _tenant, _proj, _tp, _mut in _R16_COUNTEREXAMPLES:
    for _checker in ("runner", "gate"):
        GOVERNANCE_EXPORT_INVARIANT_CASES.append(
            (
                f"fail__{_tenant}__{_proj}__{_tp}__{_checker}__{_mut}",
                _tenant,
                _proj,
                _tp,
                _checker,
                False,
                _mut,
            )
        )


def _r16_mutate_rows(
    rows: list[dict[str, Any]],
    *,
    tenant: str,
    projection: str,
    mutation: str,
    new_export_id: str | None = None,
) -> list[dict[str, Any]]:
    mutated = deepcopy(rows)
    owner = account_id("governance.auditor" if tenant == "home" else "foreign.auditor")
    wrong_dec = _R16_FOREIGN_DEC if tenant == "home" else _R16_HOME_DEC
    prior_dec = "sitescore-decision-home-prior" if tenant == "home" else "sitescore-decision-foreign-prior"
    if mutation in {"foreign_decision_leaked", "home_decision_leaked"}:
        mutated[0]["decision_id"] = wrong_dec
        mutated[0]["reason"] = _R16_SENTINEL
    elif mutation == "program_label_object":
        mutated[0]["programLabel"] = {"bad": _R16_SENTINEL}
    elif mutation in {
        "unexpected_new_export",
        "unexpected_new_export_canonical_only",
        "unexpected_new_export_operator_only",
    }:
        extra_id = f"evd-r16-extra-{_R16_SENTINEL}"
        if projection == "canonical":
            mutated.append(_r16_extra_canonical_row(extra_id, prior_dec, _R16_SENTINEL))
        else:
            mutated.append(_r16_extra_operator_row(extra_id, prior_dec, owner, _R16_SENTINEL))
    elif mutation == "extra_unapproved_field":
        target = next(r for r in mutated if r.get("export_id") == new_export_id) if new_export_id else mutated[-1]
        target["internal_unapproved"] = _R16_SENTINEL
    elif mutation == "bundle_checksum_mismatch":
        target = next(r for r in mutated if r.get("id") == new_export_id)
        target["bundleChecksum"] = "f" * 64
    elif mutation == "source_digest_missing":
        target = next(r for r in mutated if r.get("id") == new_export_id)
        target["sourceDigest"] = None
    elif mutation == "source_digest_mismatch":
        target = next(r for r in mutated if r.get("id") == new_export_id)
        target["sourceDigest"] = "e" * 64
    else:
        raise AssertionError(f"unknown mutation: {mutation}")
    return mutated


def _r16_gate_container(
    cap: dict[str, Any], tenant: str, projection: str, timepoint: str
) -> tuple[dict[str, Any], str, str]:
    if timepoint == "pre_write":
        key = "exporter_read" if tenant == "home" else "foreign_exporter_read"
        return (
            (cap[key], "exports", "count")
            if projection == "canonical"
            else (cap[key], "operator_packages", "operator_packages_count")
        )
    if timepoint == "post_denial_probes":
        c = cap["cross_tenant_export_denied"]
        if tenant == "home":
            return (
                (c, "exporter_exports", "exporter_exports_count")
                if projection == "canonical"
                else (c, "exporter_operator_packages", "exporter_operator_packages_count")
            )
        return (
            (c, "foreign_exports", "foreign_exports_count")
            if projection == "canonical"
            else (c, "foreign_operator_packages", "foreign_operator_packages_count")
        )
    c = cap["exporter_readback"]
    if tenant == "home":
        return (
            (c, "exports", "count")
            if projection == "canonical"
            else (c, "operator_packages", "operator_packages_count")
        )
    return (
        (c, "foreign_exports", "foreign_exports_count")
        if projection == "canonical"
        else (c, "foreign_operator_packages", "foreign_operator_packages_count")
    )


@pytest.fixture(scope="module")
def r16_baseline_governance_entry(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Build one clean passing governance receipt entry (with nullable prior rows) for gate matrix tests."""
    mp = pytest.MonkeyPatch()
    try:
        root = tmp_path_factory.mktemp("r16-gate-base")
        for k, v in credential_env().items():
            mp.setenv(k, v)
        web = BusinessWeb()
        _r16_seed_priors(web)
        api = RuntimeApi()

        class _FakeGate:
            @staticmethod
            def _normalize_origin(url: str, allow_http: bool = False) -> str:
                return url

            @staticmethod
            def UrllibHttpClient(base: str, **_kwargs: Any) -> Any:
                return web if base == WEB_ORIGIN else api

        mp.setattr(bj, "_load_gate_module", lambda: _FakeGate())
        mp.setattr(bj, "PlaywrightUiDriver", lambda: OfflineUi())
        manifest_path = root / "manifest.json"
        manifest_path.write_text(json.dumps(FULL_MANIFEST), encoding="utf-8")
        scope_path = root / "scope.json"
        scope_path.write_text(json.dumps(scope_document()), encoding="utf-8")
        output = root / "receipt.json"
        rc = bj.main(
            [
                "--journey",
                "governance",
                "--release-manifest",
                str(manifest_path),
                "--expected-sha",
                SHA,
                "--expected-manifest-digest",
                DIGEST,
                "--scope",
                str(scope_path),
                "--web-url",
                WEB_ORIGIN,
                "--api-url",
                "https://api.invalid",
                "--output",
                str(output),
            ]
        )
        receipt = json.loads(output.read_text(encoding="utf-8"))
        entry = receipt["journeys"]["governance"]
        assert rc == 0, entry["first_failure"]
        assert entry["status"] == "PASSED"
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []
        return entry
    finally:
        mp.undo()


def test_governance_export_invariant_table_covers_all_24_cells() -> None:
    expected_cells = {
        (t, p, tp, c)
        for t in ("home", "foreign")
        for p in ("canonical", "operator")
        for tp in ("pre_write", "post_denial_probes", "post_formal_write")
        for c in ("runner", "gate")
    }
    assert len(expected_cells) == 24
    pass_cells = {
        (t, p, tp, c)
        for _cid, t, p, tp, c, ok, _mut in GOVERNANCE_EXPORT_INVARIANT_CASES
        if ok
    }
    fail_cells = {
        (t, p, tp, c)
        for _cid, t, p, tp, c, ok, _mut in GOVERNANCE_EXPORT_INVARIANT_CASES
        if not ok
    }
    assert pass_cells == expected_cells
    assert fail_cells == expected_cells


@pytest.mark.parametrize(
    ("case_id", "tenant", "projection", "timepoint", "checker", "expected_pass", "mutation"),
    GOVERNANCE_EXPORT_INVARIANT_CASES,
    ids=[row[0] for row in GOVERNANCE_EXPORT_INVARIANT_CASES],
)
def test_governance_export_invariant_matrix(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    r16_baseline_governance_entry: dict[str, Any],
    case_id: str,
    tenant: str,
    projection: str,
    timepoint: str,
    checker: str,
    expected_pass: bool,
    mutation: str,
) -> None:
    if checker == "gate":
        entry = deepcopy(r16_baseline_governance_entry)
        if not expected_pass:
            cap = entry["captured"]
            container, field, count_field = _r16_gate_container(cap, tenant, projection, timepoint)
            container[field] = _r16_mutate_rows(
                container[field],
                tenant=tenant,
                projection=projection,
                mutation=mutation,
                new_export_id=cap.get("evidence_export_id"),
            )
            container[count_field] = len(container[field])
        problems = bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)
        if expected_pass:
            assert problems == [], (case_id, problems)
        else:
            assert problems, f"gate accepted invalid case {case_id}"
        return

    # runner path
    class _MutatingWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            _r16_seed_priors(self)
            self._counts: dict[tuple[str, str], int] = {}

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            if expected_pass or method != "GET" or resp.status != 200:
                return resp
            bare = urllib.parse.urlsplit(path).path
            headers = {str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()}
            cookie = headers.get("cookie", "")
            req_tenant = (
                "home"
                if "odp_session=sess-governance.auditor" in cookie
                else ("foreign" if "odp_session=sess-foreign.auditor" in cookie else "")
            )
            if req_tenant != tenant:
                return resp
            req_proj = (
                "canonical"
                if bare == "/api/v1/audit/evidence/exports"
                else ("operator" if bare == "/api/v1/operator/governance/evidence-packages" else "")
            )
            if req_proj != projection:
                return resp
            key = (req_tenant, req_proj)
            self._counts[key] = self._counts.get(key, 0) + 1
            idx = self._counts[key]
            target_idx = (
                1
                if timepoint == "pre_write"
                else ((3 if tenant == "home" else 2) if timepoint == "post_denial_probes" else (4 if tenant == "home" else 3))
            )
            if idx != target_idx:
                return resp
            payload = deepcopy(resp.payload)
            list_key = "exports" if projection == "canonical" else "items"
            new_eid = self.evidence_exports[-1]["export_id"] if self.evidence_exports else None
            payload[list_key] = _r16_mutate_rows(
                payload[list_key],
                tenant=tenant,
                projection=projection,
                mutation=mutation,
                new_export_id=new_eid,
            )
            return Resp(resp.status, payload, resp.headers)

    web = _MutatingWeb()
    rc, raw_text, receipt = _r16_run_governance(clean_env, tmp_path, monkeypatch, web, case_id)
    entry = receipt["journeys"]["governance"]
    if expected_pass:
        assert rc == 0, (case_id, entry["first_failure"])
        assert entry["status"] == "PASSED", case_id
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []
    else:
        assert rc == 1, (case_id, entry["first_failure"])
        assert entry["status"] == "FAILED", (case_id, entry["status"])
        assert _R16_SENTINEL not in raw_text, (case_id, "sentinel leaked into failure receipt")
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)


def test_governance_runner_and_gate_call_shared_history_evaluator(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both runner and journey_receipt_problems gate must invoke evaluate_governance_export_history."""
    calls: list[dict[str, Any]] = []
    real_eval = bj.evaluate_governance_export_history

    def _spy(*args: Any, **kwargs: Any) -> Any:
        calls.append({"args": args, "kwargs": kwargs})
        return real_eval(*args, **kwargs)

    monkeypatch.setattr(bj, "evaluate_governance_export_history", _spy)
    web = BusinessWeb()
    _r16_seed_priors(web)
    rc, _raw, receipt = _r16_run_governance(clean_env, tmp_path, monkeypatch, web, "shared-spy")
    entry = receipt["journeys"]["governance"]
    assert rc == 0, entry["first_failure"]
    runner_calls = len(calls)
    # 4 preflight + 2 decision_role_denied + 4 cross_tenant_denied + 4 post_formal_write = 14
    assert runner_calls == 14, runner_calls

    calls.clear()
    problems = bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)
    assert problems == []
    gate_calls = len(calls)
    assert gate_calls == 14, gate_calls


_R18_SENTINEL = "SENTINEL-RAW-EXPORT-LEAK-R18"
_R18_ALL_CAPTURE_KEYS = (
    "evidence_export_id",
    "evidence_export_audit_event_id",
    "evidence_export_source_digest",
    "evidence_export_bundle_checksum",
    "evidence_export_artifact_sha256",
    "evidence_export_record_hash",
)


@pytest.mark.parametrize(
    "case_id",
    [
        "source_digest_non_hex_sentinel",
        "source_digest_uppercase_hex",
        "source_digest_non_string",
        "source_digest_mismatched_hex64",
        "bundle_checksum_non_hex_sentinel",
        "bundle_checksum_uppercase_hex",
        "bundle_checksum_non_string",
        "export_id_mismatch_sentinel",
        "export_id_untrimmed",
        "audit_event_id_untrimmed_sentinel",
        "record_hash_non_hex_sentinel",
        "artifact_sha256_non_hex_sentinel",
        "program_label_mismatch_sentinel",
        "response_binding_decision_id_sentinel",
    ],
)
def test_round18_export_metadata_validated_before_capture_and_never_leaks_to_receipt(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
) -> None:
    """Round-17 Finding 1a: malformed POST export fields fail before captured and never leak."""

    class _BadExportPostWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = path.split("?", 1)[0]
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                payload = deepcopy(resp.payload)
                pkg = payload["package"]
                exp = payload["export"]
                if case_id == "source_digest_non_hex_sentinel":
                    pkg["sourceDigest"] = _R18_SENTINEL
                elif case_id == "source_digest_uppercase_hex":
                    pkg["sourceDigest"] = pkg["sourceDigest"].upper()
                elif case_id == "source_digest_non_string":
                    pkg["sourceDigest"] = {"bad": _R18_SENTINEL}
                elif case_id == "source_digest_mismatched_hex64":
                    pkg["sourceDigest"] = "f" * 64
                elif case_id == "bundle_checksum_non_hex_sentinel":
                    pkg["bundleChecksum"] = _R18_SENTINEL
                elif case_id == "bundle_checksum_uppercase_hex":
                    pkg["bundleChecksum"] = pkg["bundleChecksum"].upper()
                elif case_id == "bundle_checksum_non_string":
                    pkg["bundleChecksum"] = [_R18_SENTINEL]
                elif case_id == "export_id_mismatch_sentinel":
                    pkg["id"] = _R18_SENTINEL
                elif case_id == "export_id_untrimmed":
                    exp["export_id"] = f" {exp['export_id']} "
                elif case_id == "audit_event_id_untrimmed_sentinel":
                    pkg["auditEventId"] = f" {_R18_SENTINEL} "
                elif case_id == "record_hash_non_hex_sentinel":
                    exp["record_hash"] = _R18_SENTINEL
                elif case_id == "artifact_sha256_non_hex_sentinel":
                    exp["artifact_sha256"] = _R18_SENTINEL
                elif case_id == "program_label_mismatch_sentinel":
                    pkg["programLabel"] = _R18_SENTINEL
                elif case_id == "response_binding_decision_id_sentinel":
                    pkg["decisionId"] = _R18_SENTINEL
                return Resp(resp.status, payload, resp.headers)
            return resp

    web = _BadExportPostWeb()
    _r16_seed_priors(web)
    rc, raw_text, receipt = _r16_run_governance(clean_env, tmp_path, monkeypatch, web, f"r18-meta-{case_id}")
    entry = receipt["journeys"]["governance"]
    assert rc == 1, (case_id, entry["first_failure"])
    assert entry["status"] == "FAILED", case_id
    for key in _R18_ALL_CAPTURE_KEYS:
        assert key not in entry["captured"], (case_id, key, entry["captured"])
    assert "export_evidence_package" not in entry["write_readbacks"], case_id
    assert _R18_SENTINEL not in raw_text, (case_id, "sentinel leaked into serialized receipt")
    assert "write:export_evidence_package:metadata" in blockers(receipt, "governance")


@pytest.mark.parametrize(
    "surface",
    [
        "preflight_canonical",
        "readback_canonical",
        "post_export_package",
        "preflight_home_ledger",
    ],
)
def test_round18_unapproved_raw_key_names_never_leak_into_cli_failure_receipt(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    """Round-17 Finding 1b: unapproved raw mapping keys never leak via surrogatePaths."""
    bad_key = "unapproved_secret_col_r18"
    bad_val = "mock-value-r18"

    class _BadKeyWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self._canon_calls = 0

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = path.split("?", 1)[0]
            cookie = str((kwargs.get("headers") or {}).get("cookie", ""))
            is_home = "odp_session=sess-governance.auditor" in cookie
            if (
                surface == "preflight_canonical"
                and method == "GET"
                and bare == "/api/v1/audit/evidence/exports"
                and is_home
                and resp.status == 200
            ):
                self._canon_calls += 1
                if self._canon_calls == 1:
                    payload = deepcopy(resp.payload)
                    payload["exports"][0][bad_key] = bad_val
                    return Resp(resp.status, payload, resp.headers)
            elif (
                surface == "readback_canonical"
                and method == "GET"
                and bare == "/api/v1/audit/evidence/exports"
                and is_home
                and resp.status == 200
            ):
                self._canon_calls += 1
                if self._canon_calls == 4:
                    payload = deepcopy(resp.payload)
                    payload["exports"][-1][bad_key] = bad_val
                    return Resp(resp.status, payload, resp.headers)
            elif (
                surface == "post_export_package"
                and method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                payload = deepcopy(resp.payload)
                payload["package"][bad_key] = bad_val
                return Resp(resp.status, payload, resp.headers)
            elif (
                surface == "preflight_home_ledger"
                and method == "GET"
                and bare == "/api/v1/audit/evidence/ledger"
                and is_home
                and resp.status == 200
            ):
                payload = deepcopy(resp.payload)
                payload["tenant_retained_digest"] = _R18_SENTINEL
                payload[bad_key] = bad_val
                return Resp(resp.status, payload, resp.headers)
            return resp

    web = _BadKeyWeb()
    _r16_seed_priors(web)
    rc, raw_text, receipt = _r16_run_governance(clean_env, tmp_path, monkeypatch, web, f"r18-key-{surface}")
    entry = receipt["journeys"]["governance"]
    assert rc == 1 and entry["status"] == "FAILED"
    assert bad_key not in raw_text, (surface, "unapproved raw key leaked into receipt")
    assert bad_val not in raw_text, (surface, "mock value leaked into receipt")
    assert _R18_SENTINEL not in raw_text, (surface, "sentinel leaked into receipt")


@pytest.mark.parametrize("target_tenant", ["home", "foreign"])
def test_round18_existing_operator_history_actor_bound_to_resolved_exporter(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_tenant: str,
) -> None:
    """Round-17 Finding 3: stable prior operator history with wrong 'by' fails runner and gate."""
    wrong_actor = account_id("governance.compliance")

    class _WrongPriorActorWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = path.split("?", 1)[0]
            cookie = str((kwargs.get("headers") or {}).get("cookie", ""))
            is_home = "odp_session=sess-governance.auditor" in cookie
            is_foreign = "odp_session=sess-foreign.auditor" in cookie
            if (
                method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and resp.status == 200
                and ((target_tenant == "home" and is_home) or (target_tenant == "foreign" and is_foreign))
            ):
                payload = deepcopy(resp.payload)
                payload["items"][0]["by"] = wrong_actor
                return Resp(resp.status, payload, resp.headers)
            return resp

    web = _WrongPriorActorWeb()
    _r16_seed_priors(web)
    rc, raw_text, receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, web, f"r18-actor-{target_tenant}"
    )
    entry = receipt["journeys"]["governance"]
    assert rc == 1, (target_tenant, entry["first_failure"])
    assert "read:governance_history" in blockers(receipt, "governance")
    assert "operator_row_actor_mismatch" in str(entry["first_failure"]["detail"])
    assert wrong_actor not in str(entry["first_failure"]["detail"])
    assert "exporter_read" not in entry["captured"]
    assert "foreign_exporter_read" not in entry["captured"]
    assert raw_text

    # Gate also rejects a resealed valid receipt whose stable prior operator row has a wrong 'by'.
    good_web = BusinessWeb()
    _r16_seed_priors(good_web)
    good_rc, _raw, good_receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, good_web, f"r18-actor-good-{target_tenant}"
    )
    assert good_rc == 0
    tampered = deepcopy(good_receipt["journeys"]["governance"])
    cap = tampered["captured"]
    if target_tenant == "home":
        for container, key in (
            (cap["exporter_read"], "operator_packages"),
            (cap["decision_role_export_denied"], "exporter_operator_packages"),
            (cap["cross_tenant_export_denied"], "exporter_operator_packages"),
            (cap["exporter_readback"], "operator_packages"),
        ):
            container[key][0]["by"] = wrong_actor
    else:
        for container, key in (
            (cap["foreign_exporter_read"], "operator_packages"),
            (cap["cross_tenant_export_denied"], "foreign_operator_packages"),
            (cap["exporter_readback"], "foreign_operator_packages"),
        ):
            container[key][0]["by"] = wrong_actor
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], tampered)


@pytest.mark.parametrize(
    "tamper",
    [
        "both_responses_same_wrong_bundle_checksum",
        "audit_event_wrong_source_digest",
        "audit_event_wrong_bundle_checksum",
        "audit_event_missing_source_digest",
        "audit_event_missing_bundle_checksum",
    ],
)
def test_round18_audit_event_binds_source_digest_and_bundle_checksum(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    """Round-17 Finding 4: POST and operator GET agreeing on a wrong digest still fails audit check."""
    wrong_digest = "e" * 64

    class _AuditDigestWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = path.split("?", 1)[0]
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                if tamper == "both_responses_same_wrong_bundle_checksum":
                    self.evidence_exports[-1]["_bundle_checksum"] = wrong_digest
                    payload = deepcopy(resp.payload)
                    payload["package"]["bundleChecksum"] = wrong_digest
                    return Resp(resp.status, payload, resp.headers)
                ev = next(
                    e
                    for e in reversed(self.audit)
                    if e["event_type"] == "audit.evidence_export.v1"
                )
                if tamper == "audit_event_wrong_source_digest":
                    ev["metadata"]["source_digest"] = wrong_digest
                elif tamper == "audit_event_wrong_bundle_checksum":
                    ev["metadata"]["bundle_checksum"] = wrong_digest
                elif tamper == "audit_event_missing_source_digest":
                    ev["metadata"].pop("source_digest", None)
                elif tamper == "audit_event_missing_bundle_checksum":
                    ev["metadata"].pop("bundle_checksum", None)
            return resp

    web = _AuditDigestWeb()
    _r16_seed_priors(web)
    rc, _raw, receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, web, f"r18-audit-dig-{tamper}"
    )
    entry = receipt["journeys"]["governance"]
    assert rc == 1, (tamper, entry["first_failure"])
    assert entry["status"] == "FAILED", tamper
    assert "audit:export_evidence_package" in blockers(receipt, "governance")


def test_round18_foreign_readback_correlations_must_be_distinct(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-17 Finding 5: post-write foreign readback cannot reuse an earlier correlation."""
    good_web = BusinessWeb()
    _r16_seed_priors(good_web)
    good_rc, _raw, good_receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, good_web, "r18-corr-distinct"
    )
    assert good_rc == 0
    base_entry = good_receipt["journeys"]["governance"]
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], base_entry) == []

    for field_name, reused_val in (
        ("foreign_exports_correlation_id", base_entry["captured"]["foreign_exporter_read"]["correlation_id"]),
        ("foreign_operator_packages_correlation_id", base_entry["captured"]["foreign_exporter_read"]["operator_packages_correlation_id"]),
        ("operator_packages_correlation_id", base_entry["captured"]["exporter_read"]["operator_packages_correlation_id"]),
    ):
        tampered = deepcopy(base_entry)
        tampered["captured"]["exporter_readback"][field_name] = reused_val
        problems = bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], tampered)
        assert "one audit event or correlation stands for two requests" in problems, (
            field_name,
            problems,
        )


_R19_SENTINEL = "SENTINEL-RAW-R19-LEAK-VALUE"


@pytest.mark.parametrize(
    "case_id",
    [
        "body_idempotent_replay_true",
        "body_idempotent_replay_sentinel",
        "body_replayed_sentinel",
        "body_created_false",
        "body_created_sentinel",
        "nested_export_replayed_true",
        "nested_export_replayed_sentinel",
        "header_true",
        "header_sentinel",
        "header_false_comma_sentinel",
    ],
)
def test_round19_export_post_replay_uses_fixed_diagnostics_and_never_leaks(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
) -> None:
    """Round-18 Finding 1: formal export POST replay fails with fixed diagnostics and zero raw leaks."""

    class _ReplayedExportWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = urllib.parse.urlsplit(path).path
            if (
                method == "POST"
                and bare == "/api/v1/operator/governance/evidence-package"
                and resp.status == 200
            ):
                payload = deepcopy(resp.payload)
                headers = dict(resp.headers)
                if case_id == "body_idempotent_replay_true":
                    payload["idempotentReplay"] = True
                elif case_id == "body_idempotent_replay_sentinel":
                    payload["idempotentReplay"] = _R19_SENTINEL
                elif case_id == "body_replayed_sentinel":
                    payload["replayed"] = _R19_SENTINEL
                elif case_id == "body_created_false":
                    payload["created"] = False
                elif case_id == "body_created_sentinel":
                    payload["created"] = _R19_SENTINEL
                elif case_id == "nested_export_replayed_true":
                    payload["export"]["replayed"] = True
                elif case_id == "nested_export_replayed_sentinel":
                    payload["export"]["replayed"] = _R19_SENTINEL
                elif case_id == "header_true":
                    headers["Idempotency-Replayed"] = "true"
                elif case_id == "header_sentinel":
                    headers["Idempotency-Replayed"] = _R19_SENTINEL
                elif case_id == "header_false_comma_sentinel":
                    headers["Idempotency-Replayed"] = f"false, {_R19_SENTINEL}"
                return Resp(resp.status, payload, headers=headers)
            return resp

    web = _ReplayedExportWeb()
    _r16_seed_priors(web)
    rc, raw_text, receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, web, f"r19-replay-{case_id}"
    )
    entry = receipt["journeys"]["governance"]
    assert rc == 1, (case_id, entry["first_failure"])
    assert entry["status"] == "FAILED", case_id
    assert "write:export_evidence_package" in blockers(receipt, "governance"), case_id
    for key in _R18_ALL_CAPTURE_KEYS:
        assert key not in entry["captured"], (case_id, key)
    assert "export_evidence_package" not in entry["write_readbacks"], case_id
    assert _R19_SENTINEL not in raw_text, (case_id, "raw replay value leaked into receipt")
    detail = str(entry["first_failure"]["detail"])
    assert ":replayed" in detail, (case_id, detail)


def _r19_run_governance_with_scope(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    web: BusinessWeb,
    tag: str,
    scope_doc: dict[str, Any],
) -> tuple[int, str, dict[str, Any]]:
    api = RuntimeApi()

    class _FakeGate:
        @staticmethod
        def _normalize_origin(url: str, allow_http: bool = False) -> str:
            return url

        @staticmethod
        def UrllibHttpClient(base: str, **_kwargs: Any) -> Any:
            return web if base == WEB_ORIGIN else api

    monkeypatch.setattr(bj, "_load_gate_module", lambda: _FakeGate())
    monkeypatch.setattr(bj, "PlaywrightUiDriver", lambda: OfflineUi())

    manifest_path = tmp_path / f"manifest-{tag}.json"
    manifest_path.write_text(json.dumps(FULL_MANIFEST), encoding="utf-8")
    scope_path = tmp_path / f"scope-{tag}.json"
    scope_path.write_text(json.dumps(scope_doc), encoding="utf-8")
    output = tmp_path / f"receipt-{tag}.json"
    for key, value in credential_env().items():
        clean_env.setenv(key, value)

    rc = bj.main(
        [
            "--journey",
            "governance",
            "--release-manifest",
            str(manifest_path),
            "--expected-sha",
            SHA,
            "--expected-manifest-digest",
            DIGEST,
            "--scope",
            str(scope_path),
            "--web-url",
            WEB_ORIGIN,
            "--api-url",
            "https://api.invalid",
            "--output",
            str(output),
        ]
    )
    raw_text = output.read_text(encoding="utf-8")
    return rc, raw_text, json.loads(raw_text)


@pytest.mark.parametrize(
    ("request_label", "get_label", "expect_pass"),
    [
        (None, _R19_SENTINEL, False),
        ("Q4-Board-Pack", None, False),
        ("Q4-Board-Pack", _R19_SENTINEL, False),
        ("Q4-Board-Pack", "Q4-Board-Pack", True),
    ],
)
def test_round19_new_operator_history_row_program_label_must_match_request_or_null(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request_label: str | None,
    get_label: str | None,
    expect_pass: bool,
) -> None:
    """Round-18 Finding 2: new operator history row must match specified programLabel or null."""

    class _ProgramLabelWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self._home_op_gets = 0

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = urllib.parse.urlsplit(path).path
            cookie = str((kwargs.get("headers") or {}).get("cookie", ""))
            is_home = "odp_session=sess-governance.auditor" in cookie
            if (
                method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and is_home
                and resp.status == 200
            ):
                self._home_op_gets += 1
                if self._home_op_gets == 4:
                    payload = deepcopy(resp.payload)
                    payload["items"][-1]["programLabel"] = get_label
                    return Resp(resp.status, payload, headers=resp.headers)
            return resp

    scope_doc = scope_document()
    if request_label is not None:
        scope_doc["journeys"]["governance"]["writes"]["export_evidence_package"]["body"][
            "programLabel"
        ] = request_label
    web = _ProgramLabelWeb()
    _r16_seed_priors(web)
    tag = f"r19-label-{'none' if request_label is None else 'set'}-{'pass' if expect_pass else ('null' if get_label is None else 'bad')}"
    rc, raw_text, receipt = _r19_run_governance_with_scope(
        clean_env, tmp_path, monkeypatch, web, tag, scope_doc
    )
    entry = receipt["journeys"]["governance"]
    if expect_pass:
        assert rc == 0, entry["first_failure"]
        assert entry["status"] == "PASSED"
        assert entry["captured"]["exporter_readback"]["operator_packages"][-1]["programLabel"] == "Q4-Board-Pack"
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []
        return

    assert rc == 1, entry
    assert entry["status"] == "FAILED"
    assert "readback:exporter_served_decision" in blockers(receipt, "governance")
    _assert_no_unconfirmed_export_saved(entry)
    assert _R19_SENTINEL not in raw_text

    # Gate also rejects a resealed valid receipt with mismatched/unexpected programLabel.
    good_web = BusinessWeb()
    _r16_seed_priors(good_web)
    good_rc, _raw, good_receipt = _r19_run_governance_with_scope(
        clean_env, tmp_path, monkeypatch, good_web, f"{tag}-good", deepcopy(scope_doc)
    )
    assert good_rc == 0
    tampered = deepcopy(good_receipt["journeys"]["governance"])
    tampered["captured"]["exporter_readback"]["operator_packages"][-1]["programLabel"] = get_label
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], tampered)


@pytest.mark.parametrize(
    ("stage", "target_tenant", "target_idx", "expected_blocker", "cap_key", "corr_key", "count_key", "rows_key"),
    [
        ("preflight_home", "home", 1, "read:governance_history", None, None, None, None),
        ("preflight_foreign", "foreign", 1, "read:governance_history", None, None, None, None),
        (
            "decision_refusal_home",
            "home",
            2,
            "negative:decision_role_export_denied",
            "decision_role_export_denied",
            "exporter_operator_packages_correlation_id",
            "exporter_operator_packages_count",
            "exporter_operator_packages",
        ),
        (
            "cross_refusal_home",
            "home",
            3,
            "negative:cross_tenant_export_denied",
            "cross_tenant_export_denied",
            "exporter_operator_packages_correlation_id",
            "exporter_operator_packages_count",
            "exporter_operator_packages",
        ),
        (
            "cross_refusal_foreign",
            "foreign",
            2,
            "negative:cross_tenant_export_denied",
            "cross_tenant_export_denied",
            "foreign_operator_packages_correlation_id",
            "foreign_operator_packages_count",
            "foreign_operator_packages",
        ),
        (
            "readback_home",
            "home",
            4,
            "readback:exporter_served_decision",
            "exporter_readback",
            "operator_packages_correlation_id",
            "operator_packages_count",
            "operator_packages",
        ),
        (
            "readback_foreign",
            "foreign",
            3,
            "readback:exporter_served_decision",
            "exporter_readback",
            "foreign_operator_packages_correlation_id",
            "foreign_operator_packages_count",
            "foreign_operator_packages",
        ),
    ],
)
@pytest.mark.parametrize(
    "fault",
    [
        "stale_corr",
        "sentinel_corr",
        "missing_corr",
        "untrimmed_corr",
        "wrong_count",
        "bool_count",
        "missing_count",
        "sentinel_count",
    ],
)
def test_round19_operator_history_verifies_response_correlation_and_count(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    target_tenant: str,
    target_idx: int,
    expected_blocker: str,
    cap_key: str | None,
    corr_key: str | None,
    count_key: str | None,
    rows_key: str | None,
    fault: str,
) -> None:
    """Round-18 Finding 3: operator history responses must match request correlation_id and len(items)."""

    class _BadOperatorEnvelopeWeb(BusinessWeb):
        def __init__(self) -> None:
            super().__init__()
            self._op_calls: dict[str, int] = {"home": 0, "foreign": 0}
            self._earlier_corr: str | None = None

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            bare = urllib.parse.urlsplit(path).path
            headers = {
                str(k).lower(): str(v) for k, v in dict(kwargs.get("headers") or {}).items()
            }
            cookie = headers.get("cookie", "")
            req_corr = headers.get("x-correlation-id")
            if method == "GET" and bare == "/api/v1/audit/evidence/exports" and req_corr:
                if self._earlier_corr is None:
                    self._earlier_corr = req_corr
            req_tenant = (
                "home"
                if "odp_session=sess-governance.auditor" in cookie
                else ("foreign" if "odp_session=sess-foreign.auditor" in cookie else "")
            )
            if (
                method == "GET"
                and bare == "/api/v1/operator/governance/evidence-packages"
                and resp.status == 200
                and req_tenant in self._op_calls
            ):
                self._op_calls[req_tenant] += 1
                if req_tenant == target_tenant and self._op_calls[req_tenant] == target_idx:
                    payload = deepcopy(resp.payload)
                    if fault == "stale_corr":
                        payload["correlation_id"] = self._earlier_corr
                    elif fault == "sentinel_corr":
                        payload["correlation_id"] = _R19_SENTINEL
                    elif fault == "missing_corr":
                        payload.pop("correlation_id", None)
                    elif fault == "untrimmed_corr":
                        payload["correlation_id"] = f" {payload['correlation_id']} "
                    elif fault == "wrong_count":
                        payload["count"] = len(payload["items"]) + 1
                    elif fault == "bool_count":
                        payload["count"] = True
                    elif fault == "missing_count":
                        payload.pop("count", None)
                    elif fault == "sentinel_count":
                        payload["count"] = _R19_SENTINEL
                    return Resp(resp.status, payload, headers=resp.headers)
                if req_corr and self._earlier_corr is None:
                    self._earlier_corr = req_corr
            return resp

    web = _BadOperatorEnvelopeWeb()
    _r16_seed_priors(web)
    rc, raw_text, receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, web, f"r19-env-{stage}-{fault}"
    )
    entry = receipt["journeys"]["governance"]
    assert rc == 1, (stage, fault, entry["first_failure"])
    assert entry["status"] == "FAILED", (stage, fault, entry["first_failure"])
    assert expected_blocker in blockers(receipt, "governance"), (stage, fault, blockers(receipt, "governance"))
    assert _R19_SENTINEL not in raw_text, (stage, fault, "sentinel leaked into receipt")
    if cap_key is None:
        assert "exporter_read" not in entry["captured"]
        assert "foreign_exporter_read" not in entry["captured"]
    elif cap_key == "exporter_readback":
        _assert_no_unconfirmed_export_saved(entry)
    else:
        assert corr_key is not None and count_key is not None and rows_key is not None
        assert entry["captured"][cap_key][corr_key] is None, (stage, fault)
        assert entry["captured"][cap_key][count_key] is None, (stage, fault)
        assert entry["captured"][cap_key][rows_key] is None, (stage, fault)


def test_round19_operator_history_positive_records_verified_distinct_correlations_and_counts(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-18 Finding 3 positive control: all 7 operator reads record distinct verified correlations and counts."""
    web = BusinessWeb()
    _r16_seed_priors(web)
    rc, _raw, receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, web, "r19-env-positive"
    )
    entry = receipt["journeys"]["governance"]
    assert rc == 0, entry["first_failure"]
    cap = entry["captured"]
    pairs = [
        (cap["exporter_read"], "operator_packages_correlation_id", "operator_packages_count", "operator_packages"),
        (cap["foreign_exporter_read"], "operator_packages_correlation_id", "operator_packages_count", "operator_packages"),
        (cap["decision_role_export_denied"], "exporter_operator_packages_correlation_id", "exporter_operator_packages_count", "exporter_operator_packages"),
        (cap["cross_tenant_export_denied"], "exporter_operator_packages_correlation_id", "exporter_operator_packages_count", "exporter_operator_packages"),
        (cap["cross_tenant_export_denied"], "foreign_operator_packages_correlation_id", "foreign_operator_packages_count", "foreign_operator_packages"),
        (cap["exporter_readback"], "operator_packages_correlation_id", "operator_packages_count", "operator_packages"),
        (cap["exporter_readback"], "foreign_operator_packages_correlation_id", "foreign_operator_packages_count", "foreign_operator_packages"),
    ]
    seen_corrs: set[str] = set()
    for container, corr_key, count_key, rows_key in pairs:
        corr = container[corr_key]
        assert isinstance(corr, str) and corr and corr == corr.strip()
        assert corr not in seen_corrs
        seen_corrs.add(corr)
        assert type(container[count_key]) is int
        assert container[count_key] == len(container[rows_key])
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []


# -- round 20: single formal export field contract ---------------------------------------

_R20_SENTINEL = "SENTINEL-RAW-R20-CONTRACT-LEAK"
_R20_OPERATOR_HISTORY_PATH = "/api/v1/operator/governance/evidence-packages"
_R20_CANONICAL_HISTORY_PATH = "/api/v1/audit/evidence/exports"
_R20_EXPORT_POST_PATH = "/api/v1/operator/governance/evidence-package"
_R20_TENANT_COOKIES = {
    "home": "odp_session=sess-governance.auditor",
    "foreign": "odp_session=sess-foreign.auditor",
}
_R20_PRIOR_IDS = {"home": "evd-r16-home-prior", "foreign": "evd-r16-foreign-prior"}


class _R20TamperWeb(BusinessWeb):
    """Rewrite one served field consistently on every matching response (stable history)."""

    def __init__(
        self,
        *,
        path: str,
        method: str = "GET",
        tenant: str | None = None,
        row_id: str | None = None,
        section: str | None = None,
        field_name: str,
        value: Any,
    ) -> None:
        super().__init__()
        self._t_path = path
        self._t_method = method
        self._t_cookie = _R20_TENANT_COOKIES[tenant] if tenant else None
        self._t_row_id = row_id
        self._t_section = section
        self._t_field = field_name
        self._t_value = value

    def request(self, method: str, path: str, **kwargs: Any) -> Resp:
        resp = super().request(method, path, **kwargs)
        if (
            method != self._t_method
            or urllib.parse.urlsplit(path).path != self._t_path
            or resp.status != 200
        ):
            return resp
        cookie = str((kwargs.get("headers") or {}).get("cookie", ""))
        if self._t_cookie is not None and self._t_cookie not in cookie:
            return resp
        payload = deepcopy(resp.payload)
        if self._t_row_id is not None:
            rows = payload.get("items") if "items" in payload else payload.get("exports")
            id_key = "id" if "items" in payload else "export_id"
            for row in rows or []:
                if row.get(id_key) == self._t_row_id:
                    row[self._t_field] = deepcopy(self._t_value)
        else:
            payload[self._t_section][self._t_field] = deepcopy(self._t_value)
        return Resp(resp.status, payload, headers=resp.headers)


def _r20_tamper_captured_rows(
    entry: dict[str, Any], *, row_id: str, operator_format: bool, field_name: str, value: Any
) -> int:
    """Rewrite every captured copy of one history row inside a receipt entry."""
    id_key = "id" if operator_format else "export_id"
    marker = "operator_packages" if operator_format else "exports"
    touched = 0

    def walk(node: Any) -> None:
        nonlocal touched
        if isinstance(node, dict):
            for key, child in node.items():
                if (
                    isinstance(key, str)
                    and key.endswith(marker)
                    and isinstance(child, list)
                ):
                    for row in child:
                        if isinstance(row, dict) and row.get(id_key) == row_id:
                            row[field_name] = deepcopy(value)
                            touched += 1
                else:
                    walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(entry["captured"])
    return touched


@pytest.mark.parametrize(
    ("served_version", "authorized_version", "expect_pass"),
    [
        (3, 3, True),
        (3.0, 3, False),
        (True, 1, False),
        (1, 1, True),
    ],
)
def test_round20_export_post_decision_version_must_be_strict_integer(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served_version: Any,
    authorized_version: int,
    expect_pass: bool,
) -> None:
    """Round-19 Finding 1: POST package.decisionVersion rejects 3.0 and true before saving."""
    web = _R20TamperWeb(
        path=_R20_EXPORT_POST_PATH,
        method="POST",
        section="package",
        field_name="decisionVersion",
        value=served_version,
    )
    _r16_seed_priors(web)
    web.evidence_source["decision_version"] = authorized_version
    scope_doc = scope_document()
    scope_doc["journeys"]["governance"]["writes"]["export_evidence_package"]["body"][
        "expectedDecisionVersion"
    ] = authorized_version
    tag = f"r20-post-version-{type(served_version).__name__}-{authorized_version}"
    rc, _raw, receipt = _r19_run_governance_with_scope(
        clean_env, tmp_path, monkeypatch, web, tag, scope_doc
    )
    entry = receipt["journeys"]["governance"]
    if expect_pass:
        assert rc == 0, entry["first_failure"]
        assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry) == []
        saved = entry["write_readbacks"]["export_evidence_package"]["package"]
        assert type(saved["decisionVersion"]) is int
        assert saved["decisionVersion"] == authorized_version
        # ``==`` alone would accept each of these against the authorized integer.
        for forged in (float(authorized_version), True, str(authorized_version), None):
            tampered = deepcopy(entry)
            tampered["write_readbacks"]["export_evidence_package"]["package"][
                "decisionVersion"
            ] = forged
            assert bj.journey_receipt_problems(
                bj.JOURNEYS_BY_ID["governance"], tampered
            ), forged
        return
    assert rc == 1, entry
    assert entry["status"] == "FAILED"
    assert "write:export_evidence_package:metadata" in blockers(receipt, "governance")
    for key in _R18_ALL_CAPTURE_KEYS:
        assert key not in entry["captured"], key
    assert "export_evidence_package" not in entry["write_readbacks"]


_R20_DIGEST_FIELDS = ("sourceDigest", "artifactSha256", "bundleChecksum", "recordHash")


@pytest.mark.parametrize("tenant", ["home", "foreign"])
@pytest.mark.parametrize("field_name", _R20_DIGEST_FIELDS)
@pytest.mark.parametrize(
    "bad_value",
    [_R20_SENTINEL, "E" * 64, "f" * 63, "g" * 64],
    ids=["sentinel", "uppercase", "short", "nonhex"],
)
def test_round20_stable_operator_history_digest_must_be_lowercase_hex64(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tenant: str,
    field_name: str,
    bad_value: str,
) -> None:
    """Round-19 Finding 2: stable non-hex digests in either tenant's history fail runner and gate."""
    web = _R20TamperWeb(
        path=_R20_OPERATOR_HISTORY_PATH,
        tenant=tenant,
        row_id=_R20_PRIOR_IDS[tenant],
        field_name=field_name,
        value=bad_value,
    )
    _r16_seed_priors(web)
    tag = f"r20-digest-{tenant}-{field_name}-{len(bad_value)}-{bad_value[:1]}"
    rc, raw_text, receipt = _r16_run_governance(clean_env, tmp_path, monkeypatch, web, tag)
    entry = receipt["journeys"]["governance"]
    assert rc == 1, (tenant, field_name, entry["first_failure"])
    assert entry["status"] == "FAILED"
    assert "read:governance_history" in blockers(receipt, "governance")
    assert bad_value not in raw_text, "raw digest value leaked into receipt"

    good_web = BusinessWeb()
    _r16_seed_priors(good_web)
    good_rc, _good_raw, good_receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, good_web, f"{tag}-good"
    )
    assert good_rc == 0
    tampered = deepcopy(good_receipt["journeys"]["governance"])
    assert _r20_tamper_captured_rows(
        tampered,
        row_id=_R20_PRIOR_IDS[tenant],
        operator_format=True,
        field_name=field_name,
        value=bad_value,
    )
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], tampered)


def _r20_counterexample(rule: Any) -> Any:
    """One single-field contract violation per kind; strings carry the leak sentinel."""
    return {
        "hex64": "E" * 64,
        "positive_int": 3.0,
        "bool": 0,
        "instant": _R20_SENTINEL,
        "instant_range": _R20_SENTINEL,
        "enum": _R20_SENTINEL,
        "text_list": [_R20_SENTINEL, 7],
        "object": [_R20_SENTINEL],
        "trimmed_id": f" {_R20_SENTINEL} ",
        "nonempty_text": "   ",
        "text": {"leak": _R20_SENTINEL},
        "uuid": _R20_SENTINEL,
        "uuid4_text": _R20_SENTINEL,
    }[rule.kind]


def _r20_contract_cases(contract: Any) -> list[Any]:
    cases = []
    for name, rule in contract.items():
        cases.append(pytest.param(name, _r20_counterexample(rule), id=f"{name}-{rule.kind}"))
        if not rule.nullable:
            cases.append(pytest.param(name, None, id=f"{name}-null"))
    return cases


def _r20_leak_values(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, (list, dict)):
        return [_R20_SENTINEL] if _R20_SENTINEL in json.dumps(value) else []
    return []


def _r20_assert_history_tamper_rejected(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    path: str,
    operator_format: bool,
    field_name: str,
    value: Any,
) -> None:
    web = _R20TamperWeb(
        path=path, tenant="home", row_id=_R20_PRIOR_IDS["home"], field_name=field_name, value=value
    )
    _r16_seed_priors(web)
    tag = f"r20-{'op' if operator_format else 'canon'}-{field_name}-{type(value).__name__}"
    rc, raw_text, receipt = _r16_run_governance(clean_env, tmp_path, monkeypatch, web, tag)
    entry = receipt["journeys"]["governance"]
    assert rc == 1, (field_name, entry["first_failure"])
    assert entry["status"] == "FAILED"
    assert "read:governance_history" in blockers(receipt, "governance"), blockers(
        receipt, "governance"
    )
    for leaked in _r20_leak_values(value):
        assert leaked not in raw_text, (field_name, "raw history value leaked into receipt")

    good_web = BusinessWeb()
    _r16_seed_priors(good_web)
    good_rc, _good_raw, good_receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, good_web, f"{tag}-good"
    )
    assert good_rc == 0
    tampered = deepcopy(good_receipt["journeys"]["governance"])
    assert _r20_tamper_captured_rows(
        tampered,
        row_id=_R20_PRIOR_IDS["home"],
        operator_format=operator_format,
        field_name=field_name,
        value=value,
    )
    assert bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], tampered), field_name


@pytest.mark.parametrize(
    ("field_name", "value"), _r20_contract_cases(bj.OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT)
)
def test_round20_operator_history_contract_single_field_tamper_rejected(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    value: Any,
) -> None:
    """Every operator history contract field: one tamper fails the runner and the gate."""
    _r20_assert_history_tamper_rejected(
        clean_env,
        tmp_path,
        monkeypatch,
        path=_R20_OPERATOR_HISTORY_PATH,
        operator_format=True,
        field_name=field_name,
        value=value,
    )


@pytest.mark.parametrize(
    ("field_name", "value"), _r20_contract_cases(bj.CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT)
)
def test_round20_canonical_history_contract_single_field_tamper_rejected(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    value: Any,
) -> None:
    """Every canonical history contract field: one tamper fails the runner and the gate."""
    _r20_assert_history_tamper_rejected(
        clean_env,
        tmp_path,
        monkeypatch,
        path=_R20_CANONICAL_HISTORY_PATH,
        operator_format=False,
        field_name=field_name,
        value=value,
    )


# -- round 21: one POST contract, checked on both the served and the saved reply -----------

_R21_MISSING = object()
#: Correctly formatted, but issued by nothing in these runs.
_R22_OTHER_UUID = uuid4_like("offline-evidence-never-issued")
#: Canonically spelled UUIDs that ``uuid4()`` cannot return.
_R23_NOT_UUID4 = {
    "nil": "00000000-0000-0000-0000-000000000000",
    "max": "ffffffff-ffff-ffff-ffff-ffffffffffff",
    "v1": "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
    "v5": str(uuid5(NAMESPACE_DNS, "offline-evidence-not-uuid4")),
    "v4_other_variant": "3f2504e0-4f89-41d3-0a0c-0305e82c3301",
}


def _r22_traceable(value: Any) -> bool:
    """Whether finding ``value`` in a receipt can only mean that this value leaked."""
    return isinstance(value, str) and len(value) >= 20


def _r21_changed(rule: Any, value: Any) -> Any:
    """Another value the field's own type and format accept (enums: another value of the type)."""
    from datetime import datetime, timedelta

    def later(raw: str) -> str:
        return (datetime.fromisoformat(raw) + timedelta(days=1)).isoformat()

    if rule.kind == "enum":
        if type(value) is bool:
            return not value
        return [f"{value[0]}-other"] if isinstance(value, list) else f"{value}-other"
    if value is None:
        return {"positive_int": 7, "hex64": "0" * 64, "instant": "2031-01-01T00:00:00+00:00"}.get(
            rule.kind, _R20_SENTINEL
        )
    if rule.kind == "hex64":
        return "0" * 64
    if rule.kind == "positive_int":
        return value + 1
    if rule.kind == "bool":
        return not value
    if rule.kind == "instant":
        return later(value)
    if rule.kind == "instant_range":
        start, end = value.split(" – ")
        return f"{start} – {later(end)}"
    if rule.kind == "text_list":
        return [*value, _R20_SENTINEL]
    if rule.kind == "object":
        return {**value, _R20_SENTINEL: _R20_SENTINEL}
    if rule.kind == "uuid":
        return account_id("governance.lead")
    if rule.kind == "uuid4_text":
        return _R22_OTHER_UUID
    return _R20_SENTINEL


def _r21_apply(target: dict[str, Any], field_name: str, rule: Any, mode: str) -> Any:
    """Break one field of ``target`` in place; the value it now carries."""
    if mode == "missing":
        del target[field_name]
        return _R21_MISSING
    if mode == "null":
        value: Any = None
    elif mode == "wrong_type":
        value = _r20_counterexample(rule)
    else:
        assert mode == "changed"
        value = _r21_changed(rule, target.get(field_name))
        assert not bj._same_json(value, target.get(field_name)), field_name
        if rule.kind != "enum":
            assert bj._export_field_value_ok(rule, value), field_name
    target[field_name] = value
    return value


def _r21_modes(rule: Any) -> list[str]:
    modes = ["wrong_type", "changed"]
    if not rule.optional:
        modes.append("missing")
    if not rule.nullable:
        modes.append("null")
    return modes


def _r21_cases(contract: Any) -> list[Any]:
    return [(name, mode) for name, rule in contract.items() for mode in _r21_modes(rule)]


def _r21_section(payload: dict[str, Any], path: str) -> dict[str, Any]:
    for part in filter(None, path.split(".")):
        payload = payload[part]
    return payload


def _r21_problems(entry: dict[str, Any]) -> list[str]:
    return bj.journey_receipt_problems(bj.JOURNEYS_BY_ID["governance"], entry)


def _r21_run(web: BusinessWeb) -> tuple[dict[str, Any], str]:
    _r16_seed_priors(web)
    receipt, _, _ = run(web, selection=["governance"])
    return receipt["journeys"]["governance"], json.dumps(receipt)


@pytest.fixture(scope="module")
def r21_good_entry() -> dict[str, Any]:
    entry, _ = _r21_run(BusinessWeb())
    assert entry["status"] == "PASSED", entry["first_failure"]
    assert _r21_problems(entry) == []
    return entry


class _R21ReplyWeb(BusinessWeb):
    """Apply ``edit`` to every 200 reply of one route (optionally one tenant's)."""

    def __init__(self, method: str, path: str, edit: Any, *, tenant: str | None = None) -> None:
        super().__init__()
        self._match = (method, path)
        self._edit = edit
        self._cookie = _R20_TENANT_COOKIES[tenant] if tenant else ""
        self.edited = 0

    def request(self, method: str, path: str, **kwargs: Any) -> Resp:
        resp = super().request(method, path, **kwargs)
        cookie = str((kwargs.get("headers") or {}).get("cookie", ""))
        if (
            (method, urllib.parse.urlsplit(path).path) != self._match
            or resp.status != 200
            or self._cookie not in cookie
        ):
            return resp
        payload = deepcopy(resp.payload)
        if self._edit(payload):
            self.edited += 1
        return Resp(resp.status, payload, headers=resp.headers)


def test_round21_receipt_keeps_every_post_contract_field_as_served(
    r21_good_entry: dict[str, Any],
) -> None:
    saved = r21_good_entry["write_readbacks"]["export_evidence_package"]
    for path, contract in bj.GOVERNANCE_EXPORT_POST_CONTRACT.items():
        required = {name for name, rule in contract.items() if not rule.optional}
        assert set(_r21_section(saved, path)) == required, path


@pytest.mark.parametrize(
    ("path", "field_name", "mode"),
    [
        pytest.param(path, name, mode, id=f"{path or 'response'}.{name}-{mode}")
        for path, contract in bj.GOVERNANCE_EXPORT_POST_CONTRACT.items()
        for name, mode in _r21_cases(contract)
    ],
)
def test_round21_post_contract_field_defect_fails_runner_and_gate(
    r21_good_entry: dict[str, Any], path: str, field_name: str, mode: str
) -> None:
    """Every POST contract field: missing, mistyped or changed is refused on both sides."""
    rule = bj.GOVERNANCE_EXPORT_POST_CONTRACT[path][field_name]
    carried: list[Any] = []

    def edit(payload: dict[str, Any]) -> bool:
        carried.append(_r21_apply(_r21_section(payload, path), field_name, rule, mode))
        return True

    web = _R21ReplyWeb("POST", _R20_EXPORT_POST_PATH, edit)
    entry, raw = _r21_run(web)
    assert web.edited == 1
    assert entry["status"] == "FAILED"
    failed = {row["check"] for row in entry["blockers"]}
    expected_checks = (
        # Only the persisted history can contradict this value, so it is read back first.
        {"readback:exporter_evidence_exports", "readback:exporter_served_decision"}
        if mode == "changed" and rule.binding.startswith(bj.EXPORT_BINDING_HISTORY_PREFIX)
        else {"write:export_evidence_package", "write:export_evidence_package:metadata"}
    )
    assert failed & expected_checks, failed
    _assert_no_unconfirmed_export_saved(entry)
    assert _R20_SENTINEL not in raw, "refused POST value leaked into the receipt"
    (value,) = carried
    if _r22_traceable(value):
        assert value not in raw, "refused POST value leaked into the receipt"
    assert _r21_problems(entry)

    # Gate: the same defect in an otherwise passing receipt, with the derived captures
    # moved along so that the contract, not capture equality, has to refuse it.
    tampered = deepcopy(r21_good_entry)
    saved = tampered["write_readbacks"]["export_evidence_package"]
    value = _r21_apply(_r21_section(saved, path), field_name, rule, mode)
    capture = {
        ("package", "id"): "evidence_export_id",
        ("package", "auditEventId"): "evidence_export_audit_event_id",
        ("package", "sourceDigest"): "evidence_export_source_digest",
        ("package", "bundleChecksum"): "evidence_export_bundle_checksum",
        ("package", "artifactSha256"): "evidence_export_artifact_sha256",
        ("package", "recordHash"): "evidence_export_record_hash",
    }.get((path, field_name))
    if capture is not None and value is not _R21_MISSING:
        tampered["captured"][capture] = deepcopy(value)
    assert _r21_problems(tampered)


@pytest.mark.parametrize("target", ["evidence", "package", "scope", "export"])
def test_round21_gate_refuses_absent_or_extended_post_evidence(
    r21_good_entry: dict[str, Any], target: str
) -> None:
    for drop in (True, False):
        tampered = deepcopy(r21_good_entry)
        saved = tampered["write_readbacks"]
        parent, key = {
            "evidence": (saved, "export_evidence_package"),
            "package": (saved["export_evidence_package"], "package"),
            "scope": (saved["export_evidence_package"]["package"], "scope"),
            "export": (saved["export_evidence_package"], "export"),
        }[target]
        if drop:
            del parent[key]
        else:
            parent[key]["unapproved"] = "value"
        assert _r21_problems(tampered), (target, drop)


@pytest.mark.parametrize("capture", _R18_ALL_CAPTURE_KEYS)
def test_round21_gate_refuses_captures_that_differ_from_post_evidence(
    r21_good_entry: dict[str, Any], capture: str
) -> None:
    for value in ("0" * 64, r21_good_entry["captured"][capture].upper() + "X", None):
        tampered = deepcopy(r21_good_entry)
        tampered["captured"][capture] = value
        assert _r21_problems(tampered), (capture, value)


#: The export a run records after the two seeded priors.
_R21_NEW_EXPORT_ID = export_uuid("export", 3)
_R21_READBACK_ROWS = [
    ("home", True, _R21_NEW_EXPORT_ID),
    ("home", False, _R21_NEW_EXPORT_ID),
    ("home", True, "evd-r16-home-prior"),
    ("home", False, "evd-r16-home-prior"),
    ("foreign", True, "evd-r16-foreign-prior"),
    ("foreign", False, "evd-r16-foreign-prior"),
]


@pytest.mark.parametrize(
    ("tenant", "operator_format", "row_id", "field_name", "mode"),
    [
        pytest.param(
            tenant,
            operator_format,
            row_id,
            name,
            mode,
            id=f"{tenant}-{'operator' if operator_format else 'canonical'}-{row_id}-{name}-{mode}",
        )
        for tenant, operator_format, row_id in _R21_READBACK_ROWS
        for name, mode in _r21_cases(
            bj.OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT
            if operator_format
            else bj.CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT
        )
    ],
)
def test_round21_history_readback_field_defect_fails_runner_and_gate(
    r21_good_entry: dict[str, Any],
    tenant: str,
    operator_format: bool,
    row_id: str,
    field_name: str,
    mode: str,
) -> None:
    """GET histories after the export, both tenants: same contract, same refusal on both sides."""
    contract = (
        bj.OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT
        if operator_format
        else bj.CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT
    )
    rule = contract[field_name]
    list_key, id_key = ("items", "id") if operator_format else ("exports", "export_id")

    def edit(payload: dict[str, Any]) -> bool:
        if not web.evidence_exports or web.evidence_exports[-1]["export_id"] != _R21_NEW_EXPORT_ID:
            return False  # before the export: history is served unchanged
        rows = [row for row in payload[list_key] if row[id_key] == row_id]
        for row in rows:
            _r21_apply(row, field_name, rule, mode)
        return bool(rows)

    web = _R21ReplyWeb(
        "GET",
        _R20_OPERATOR_HISTORY_PATH if operator_format else _R20_CANONICAL_HISTORY_PATH,
        edit,
        tenant=tenant,
    )
    entry, raw = _r21_run(web)
    assert web.edited
    assert entry["status"] == "FAILED", (field_name, mode)
    _assert_no_unconfirmed_export_saved(entry)
    assert _R20_SENTINEL not in raw
    assert {row["check"] for row in entry["blockers"]} & {
        "readback:exporter_evidence_exports",
        "readback:exporter_served_decision",
    }

    tampered = deepcopy(r21_good_entry)
    kept = tampered["captured"]["exporter_readback"][
        ("foreign_" if tenant == "foreign" else "")
        + ("operator_packages" if operator_format else "exports")
    ]
    (row,) = [row for row in kept if row[id_key] == row_id]
    _r21_apply(row, field_name, rule, mode)
    assert _r21_problems(tampered), (field_name, mode)


@pytest.mark.parametrize(
    ("field_name", "mode"), _r21_cases(bj.GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT)
)
def test_round21_export_audit_field_defect_fails_runner_and_gate(
    r21_good_entry: dict[str, Any], field_name: str, mode: str
) -> None:
    """Canonical audit readback: the export event's metadata is bound on both sides."""
    rule = bj.GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT[field_name]

    def edit(payload: dict[str, Any]) -> bool:
        events = [
            event
            for event in payload["events"]
            if event["event_type"] == "audit.evidence_export.v1"
        ]
        for event in events:
            _r21_apply(event["metadata"], field_name, rule, mode)
        return bool(events)

    web = _R21ReplyWeb("GET", "/api/v1/audit/events", edit)
    entry, raw = _r21_run(web)
    assert web.edited
    assert entry["status"] == "FAILED"
    assert "audit:export_evidence_package" in {row["check"] for row in entry["blockers"]}
    _assert_no_unconfirmed_export_saved(entry)
    assert _R20_SENTINEL not in raw

    tampered = deepcopy(r21_good_entry)
    (ref,) = [
        ref for ref in tampered["audit_refs"] if ref["write"] == "export_evidence_package"
    ]
    _r21_apply(ref, field_name, rule, mode)
    assert _r21_problems(tampered)


def test_round21_every_export_contract_field_has_an_enforced_binding() -> None:
    """No contract field may name a binding that nothing resolves or that points nowhere."""
    package = bj.GOVERNANCE_EXPORT_PACKAGE_FIELD_CONTRACT
    operator = bj.OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT
    structural = {bj.EXPORT_BINDING_CONSTANT, bj.EXPORT_BINDING_NESTED, bj.EXPORT_BINDING_DELIVERY}
    package_bindings = {f"package.{name}" for name in package} | {
        f"package.scope.{name}" for name in bj.GOVERNANCE_EXPORT_SCOPE_FIELD_CONTRACT
    }
    post_bindings = (
        package_bindings
        | {f"export.{name}" for name in bj.GOVERNANCE_EXPORT_RESULT_FIELD_CONTRACT}
        | {
            f"authorized.{name}"
            for name in (*bj.CANONICAL_EVIDENCE_EXPORT_FIELDS, "window")
        }
        | {
            "session.account_id",
            "session.operator_role",
            "write.correlation_id",
            "preflight.source_digest",
            "derived.file",
            "derived.size",
        }
    )
    row_bindings = package_bindings | {"new_export.legal_hold", "new_export.purged_at"}
    for path, contract in bj.GOVERNANCE_EXPORT_POST_CONTRACT.items():
        for name, rule in contract.items():
            if rule.binding.startswith(bj.EXPORT_BINDING_HISTORY_PREFIX):
                row_field = rule.binding.removeprefix(bj.EXPORT_BINDING_HISTORY_PREFIX)
                assert operator[row_field].binding == f"{path}.{name}", (path, name)
            else:
                assert rule.binding in post_bindings | structural, (path, name)
    for contract in (operator, bj.CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT):
        for name, rule in contract.items():
            assert rule.binding in row_bindings | structural, name
    for name, rule in bj.GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT.items():
        assert rule.binding in package_bindings | structural | {"scope.tenant_id"}, name
    for contract in (
        *bj.GOVERNANCE_EXPORT_POST_CONTRACT.values(),
        operator,
        bj.CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT,
        bj.GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT,
    ):
        for name, rule in contract.items():
            assert (rule.binding == bj.EXPORT_BINDING_CONSTANT) <= (rule.kind == "enum"), name


def _r20_formal_projection_inputs(*, metadata: bool, purged: bool) -> tuple[Any, Any]:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    generated = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    bundle = (
        {
            "selection": {
                "selector": {"sections": ["decision_log", "audit"], "expected_decision_version": 3},
                "program_label": "Q4-Board-Pack",
            },
            "source_digest": "c" * 64,
            "artifact_sha256": "d" * 64,
        }
        if metadata
        else None
    )
    record = SimpleNamespace(
        export_id=export_uuid("export", 20),
        period_start=generated - timedelta(days=7),
        period_end=generated,
        generated_at=generated,
        requested_by=account_id("governance.auditor"),
        program_id="sitescore-decision-r20",
        purpose="Quarterly audit",
        audit_event_id=export_uuid("audit", 20),
        correlation_id="corr-r20-formal",
        bundle_checksum="a" * 64,
        record_hash="b" * 64,
        data_classification="confidential",
        retention_class=bj.OPERATOR_EXPORT_RETENTION_CLASS,
        retain_until=generated + timedelta(days=5 * 365),
        legal_hold=False,
        purged_at=generated + timedelta(days=1) if purged else None,
        bundle=bundle,
        export_scope="decision_log,audit",
    )
    return record, SimpleNamespace(metadata={})


def _r20_assert_contract_matches_projection(
    rows: list[dict[str, Any]], contract: Any, label: str
) -> None:
    for row in rows:
        assert set(row) == set(contract), (label, sorted(set(row) ^ set(contract)))
        assert bj.export_field_contract_violations(row, contract, label=label, exact_keys=True) == ()
    nulls = {name for row in rows for name, value in row.items() if value is None}
    nullable = {name for name, rule in contract.items() if rule.nullable}
    assert nulls == nullable, (label, sorted(nulls ^ nullable))
    assert all(rule.kind in bj.EXPORT_FIELD_KINDS and rule.source for rule in contract.values())


def test_round20_export_field_contract_covers_every_formal_projection_field() -> None:
    """Completeness: an unregistered or wrongly nullable formal projection field fails."""
    from modules.opsboard.application.governance import (
        _canonical_evidence_history_row,
        _canonical_export_package_record,
    )
    from modules.opsboard.audit.application.evidence_general_read import (
        GeneralSiteScoreRetainedReader,
    )

    pending = {"delivery_status": "pending", "external_acknowledged": False, "download_ready": False}
    delivered = {"delivery_status": "delivered", "external_acknowledged": True, "download_ready": False}
    history_rows = []
    package_rows = []
    canonical_rows = []
    for metadata, purged in ((True, False), (False, True)):
        record, event = _r20_formal_projection_inputs(metadata=metadata, purged=purged)
        summary = delivered if purged else pending
        history_rows.append(_canonical_evidence_history_row(record, event, summary))
        canonical_rows.append(
            GeneralSiteScoreRetainedReader._summary(
                record,
                {"status": summary["delivery_status"], "receipt": {"id": "r"} if purged else None},
            )
        )
        if not purged:
            package_rows.append(
                _canonical_export_package_record(
                    record,
                    event,
                    {
                        "artifact_bytes": 512,
                        "artifact_sha256": "d" * 64,
                        "artifact_media_type": "application/json",
                        **pending,
                        "receipt_id": export_uuid("receipt", 20),
                    },
                    role="auditor",
                )
            )
    no_meta_record, event = _r20_formal_projection_inputs(metadata=False, purged=False)
    package_rows.append(
        _canonical_export_package_record(
            no_meta_record,
            event,
            {
                "artifact_bytes": 512,
                "artifact_sha256": "d" * 64,
                "artifact_media_type": "application/json",
                **pending,
                "receipt_id": export_uuid("receipt", 20),
            },
            role="auditor",
        )
    )
    _r20_assert_contract_matches_projection(
        history_rows, bj.OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT, "operator_history"
    )
    _r20_assert_contract_matches_projection(
        canonical_rows, bj.CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT, "canonical_history"
    )
    _r20_assert_contract_matches_projection(
        package_rows, bj.GOVERNANCE_EXPORT_PACKAGE_FIELD_CONTRACT, "package"
    )


# -- round 22: nothing unconfirmed is kept, and every POST field has an outside anchor ------

#: Fields whose only binding is each other (or a value derived from one of them): no history,
#: audit event, authorization or preflight serves them, so their strict format is the whole
#: check. A field may join this list only with a format that admits no free text.
_R22_FORMAT_ONLY_FIELDS = {
    "package.receiptId": "uuid4_text",
    "export.receipt_id": "uuid4_text",
    "package.artifactBytes": "positive_int",
    "export.artifact_bytes": "positive_int",
    "package.size": "nonempty_text",  # exactly f"{export.artifact_bytes} B"
}
_R22_DERIVED = {"derived.file": "export.export_id", "derived.size": "export.artifact_bytes"}
#: An authorization may leave this condition out; the reply's own other copy then stands in, so
#: it neither anchors a field nor breaks up a mutual pair.
_R23_OPTIONAL_BINDINGS = {"authorized.expected_document_sha256": "package.artifactSha256"}
_R22_OUTSIDE_PREFIXES = ("authorized.", "session.", "write.", "preflight.")


def _r22_post_rules() -> dict[str, Any]:
    """The POST contract as it applies when the authorization names no optional condition."""
    return {
        f"{path or 'response'}.{name}": replace(
            rule, binding=_R23_OPTIONAL_BINDINGS.get(rule.binding, rule.binding)
        )
        for path, contract in bj.GOVERNANCE_EXPORT_POST_CONTRACT.items()
        for name, rule in contract.items()
    }


def _r22_unanchored(rules: dict[str, Any]) -> set[str]:
    """POST fields that no value from outside the reply can contradict."""
    confirmed = {
        rule.binding
        for contract in (
            bj.OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT,
            bj.CANONICAL_EXPORT_HISTORY_FIELD_CONTRACT,
            bj.GOVERNANCE_EXPORT_AUDIT_FIELD_CONTRACT,
        )
        for rule in contract.values()
    }
    anchored = {
        name
        for name, rule in rules.items()
        if name in confirmed
        or rule.binding in {bj.EXPORT_BINDING_CONSTANT, bj.EXPORT_BINDING_NESTED}
        or rule.binding.startswith(_R22_OUTSIDE_PREFIXES)
    }
    while True:
        reached = {
            name
            for name, rule in rules.items()
            if _R22_DERIVED.get(rule.binding, rule.binding) in anchored
        }
        if reached <= anchored:
            return set(rules) - anchored
        anchored |= reached


def test_round22_every_post_field_is_anchored_outside_the_reply_or_strictly_typed() -> None:
    rules = _r22_post_rules()
    assert {name: rules[name].kind for name in _r22_unanchored(rules)} == _R22_FORMAT_ONLY_FIELDS
    # A history binding counts only because that history row binds the same field back.
    for name, rule in rules.items():
        if rule.binding.startswith(bj.EXPORT_BINDING_HISTORY_PREFIX):
            row_field = rule.binding.removeprefix(bj.EXPORT_BINDING_HISTORY_PREFIX)
            assert bj.OPERATOR_EXPORT_HISTORY_FIELD_CONTRACT[row_field].binding == name
    # Free-form identifiers issued by the export itself are refused by format alone.
    for name in (
        "package.id",
        "package.auditEventId",
        "package.receiptId",
        "export.export_id",
        "export.receipt_id",
    ):
        assert rules[name].kind == "uuid4_text", name


@pytest.mark.parametrize("binding", ["history.unserved", "export.unserved", "package.unserved"])
def test_round22_completeness_check_reports_a_new_unanchored_field(binding: str) -> None:
    rules = _r22_post_rules()
    rules["package.unregistered"] = bj._export_field("text", "new projection", binding=binding)
    assert "package.unregistered" in _r22_unanchored(rules)


@pytest.mark.parametrize(
    "value",
    [
        _R22_OTHER_UUID.upper(),
        _R22_OTHER_UUID.replace("-", ""),
        f"{{{_R22_OTHER_UUID}}}",
        f"urn:uuid:{_R22_OTHER_UUID}",
        f" {_R22_OTHER_UUID}",
        _R20_SENTINEL,
        "",
        UUID(_R22_OTHER_UUID),
        7,
        *_R23_NOT_UUID4.values(),
    ],
)
def test_round22_strict_uuid_kind_accepts_only_the_issued_spelling(value: Any) -> None:
    rule = bj.GOVERNANCE_EXPORT_PACKAGE_FIELD_CONTRACT["receiptId"]
    assert bj._export_field_value_ok(rule, _R22_OTHER_UUID)
    assert not bj._export_field_value_ok(rule, value)


def test_round22_same_free_text_in_both_receipt_ids_fails_runner_and_gate(
    r21_good_entry: dict[str, Any],
) -> None:
    """Nothing else serves the command receipt id, so equality of the two copies proves nothing."""

    def edit(payload: dict[str, Any]) -> bool:
        payload["package"]["receiptId"] = _R20_SENTINEL
        payload["export"]["receipt_id"] = _R20_SENTINEL
        return True

    entry, raw = _r21_run(_R21ReplyWeb("POST", _R20_EXPORT_POST_PATH, edit))
    assert entry["status"] == "FAILED"
    assert "write:export_evidence_package:metadata" in {row["check"] for row in entry["blockers"]}
    assert _R20_SENTINEL not in raw
    _assert_no_unconfirmed_export_saved(entry)

    tampered = deepcopy(r21_good_entry)
    assert edit(tampered["write_readbacks"]["export_evidence_package"])
    assert _r21_problems(tampered)


def _r22_mutual_pairs() -> list[tuple[str, str]]:
    rules = _r22_post_rules()
    return sorted(
        (name, rule.binding)
        for name, rule in rules.items()
        if name < rule.binding and rule.binding in rules and rules[rule.binding].binding == name
    )


def test_round22_mutual_pairs_come_from_the_contract() -> None:
    assert _r22_mutual_pairs() == [
        ("export.artifact_bytes", "package.artifactBytes"),
        ("export.artifact_sha256", "package.artifactSha256"),
        ("export.export_id", "package.id"),
        ("export.receipt_id", "package.receiptId"),
        ("export.record_hash", "package.recordHash"),
    ]


def _r22_pair_cases() -> list[Any]:
    cases = []
    for pair in _r22_mutual_pairs():
        cases.append(pytest.param(pair, "wrong_type", id=f"{pair[1]}-wrong_type"))
        if pair[1] not in _R22_FORMAT_ONLY_FIELDS:
            # Well formed on both sides: only the histories or the audit event can refuse it.
            cases.append(pytest.param(pair, "changed", id=f"{pair[1]}-changed"))
    return cases


def _r22_replace_pair(reply: dict[str, Any], pair: tuple[str, str], mode: str) -> Any:
    """Move both sides, and whatever is derived from them, to the same other value."""
    rules = _r22_post_rules()
    value: Any = None
    for name in pair:
        path, field_name = name.rsplit(".", 1)
        value = _r21_apply(_r21_section(reply, path), field_name, rules[name], mode)
    if "package.id" in pair:
        reply["package"]["file"] = f"{value}.json"
    if "package.artifactBytes" in pair:
        reply["package"]["size"] = f"{value} B"
    return value


@pytest.mark.parametrize(("pair", "mode"), _r22_pair_cases())
def test_round22_replacing_both_sides_of_a_pair_fails_runner_and_gate(
    r21_good_entry: dict[str, Any], pair: tuple[str, str], mode: str
) -> None:
    carried: list[Any] = []

    def edit(payload: dict[str, Any]) -> bool:
        carried.append(_r22_replace_pair(payload, pair, mode))
        return True

    web = _R21ReplyWeb("POST", _R20_EXPORT_POST_PATH, edit)
    entry, raw = _r21_run(web)
    assert web.edited == 1
    assert entry["status"] == "FAILED"
    failed = {row["check"] for row in entry["blockers"]}
    assert failed & (
        {"write:export_evidence_package:metadata"}
        if mode == "wrong_type"
        else {"readback:exporter_evidence_exports", "readback:exporter_served_decision"}
    ), failed
    _assert_no_unconfirmed_export_saved(entry)
    if _r22_traceable(carried[0]):
        assert carried[0] not in raw
    assert _r21_problems(entry)

    tampered = deepcopy(r21_good_entry)
    saved = tampered["write_readbacks"]["export_evidence_package"]
    _r22_replace_pair(saved, pair, mode)
    captures = {
        "evidence_export_id": saved["package"]["id"],
        "evidence_export_artifact_sha256": saved["package"]["artifactSha256"],
        "evidence_export_record_hash": saved["package"]["recordHash"],
    }
    tampered["captured"].update(deepcopy(captures))
    assert _r21_problems(tampered)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("auditEventId", _R20_SENTINEL),
        ("auditEventId", _R22_OTHER_UUID),
        ("generatedAt", "2029-03-04T05:06:07+00:00"),
        ("retainUntil", "2039-03-04T05:06:07+00:00"),
        ("bundleChecksum", "ab" * 32),
    ],
)
def test_round22_value_only_history_can_refute_never_reaches_the_receipt(
    clean_env: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    value: str,
) -> None:
    web = _R20TamperWeb(
        path=_R20_EXPORT_POST_PATH,
        method="POST",
        section="package",
        field_name=field_name,
        value=value,
    )
    _r16_seed_priors(web)
    rc, raw, receipt = _r16_run_governance(
        clean_env, tmp_path, monkeypatch, web, f"r22-{field_name}-{value[:4]}"
    )
    entry = receipt["journeys"]["governance"]
    assert rc == 1
    assert entry["status"] == "FAILED"
    assert value not in raw
    assert value not in json.dumps([entry["blockers"], entry["checks"], entry["first_failure"]])
    _assert_no_unconfirmed_export_saved(entry)
    assert entry["correlation_ids"]["export_evidence_package"]


def test_round22_audit_refusal_after_matching_histories_keeps_nothing_of_the_export() -> None:
    """Reply and both histories agree on an audit id that the audit log contradicts."""

    class _OtherAuditIdWeb(BusinessWeb):
        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            if urllib.parse.urlsplit(path).path == "/api/v1/audit/events":
                payload = deepcopy(resp.payload)
                for event in payload.get("events", []):
                    if event["event_type"] == "audit.evidence_export.v1":
                        event["event_id"] = _R22_OTHER_UUID
                        event["event_type"] = _R20_SENTINEL
                        event["actor"] = ""
                return Resp(resp.status, payload, headers=resp.headers)
            return resp

    web = _OtherAuditIdWeb()
    entry, raw = _r21_run(web)
    assert entry["status"] == "FAILED"
    assert {row["check"] for row in entry["blockers"]} == {"audit:export_evidence_package"}
    _assert_no_unconfirmed_export_saved(entry)
    new_row = web.evidence_exports[-1]
    for unconfirmed in (
        _R20_SENTINEL,
        _R22_OTHER_UUID,
        new_row["export_id"],
        new_row["_audit_event_id"],
        new_row["_record_hash"],
        new_row["_bundle_checksum"],
        export_uuid("receipt", 3),
    ):
        assert unconfirmed not in raw, unconfirmed


def test_round22_confirmed_export_is_committed_once_and_whole(
    r21_good_entry: dict[str, Any],
) -> None:
    captured = r21_good_entry["captured"]
    package = r21_good_entry["write_readbacks"]["export_evidence_package"]["package"]
    assert set(EXPORT_CAPTURE_KEYS) <= set(captured)
    assert captured["evidence_export_id"] == package["id"] == _R21_NEW_EXPORT_ID
    assert captured["exporter_readback"]["export_id"] == package["id"]
    (ref,) = [
        ref for ref in r21_good_entry["audit_refs"] if ref["write"] == "export_evidence_package"
    ]
    assert ref["event_id"] == package["auditEventId"] == export_uuid("audit", 3)


# -- round 23: distinct audit ids before saving, issued UUIDv4 ids, authorized digest -------


class _R23ReusedAuthorizationWeb(BusinessWeb):
    """The export's allow decision is served under the id of another request's event."""

    def __init__(self, reused_id: str) -> None:
        super().__init__()
        self.reused_id = reused_id
        self.renamed = 0

    def request(self, method: str, path: str, **kwargs: Any) -> Resp:
        resp = super().request(method, path, **kwargs)
        if urllib.parse.urlsplit(path).path != "/api/v1/audit/events" or resp.status != 200:
            return resp
        payload = deepcopy(resp.payload)
        events = payload.get("events", [])
        if any(event["event_type"] == "audit.evidence_export.v1" for event in events):
            for event in events:
                if event["event_type"] == "security.authorization":
                    event["event_id"] = self.reused_id
                    self.renamed += 1
        return Resp(resp.status, payload, headers=resp.headers)


def _r23_event_ids(entry: dict[str, Any]) -> dict[str, str]:
    """Event ids of other requests in a passing run; the double numbers them repeatably."""
    (decision,) = [ref for ref in entry["audit_refs"] if ref["write"] == "decision"]
    return {
        "exporter_readback": entry["captured"]["exporter_readback"]["served_decision"]["event_id"],
        "exporter_grant": entry["actor"]["verified_grants"]["exporter"]["event_id"],
        "decision_write": decision["authorization_event_id"],
    }


@pytest.mark.parametrize("other", ["exporter_readback", "exporter_grant", "decision_write"])
def test_round23_reused_authorization_event_id_keeps_nothing_of_the_export(
    r21_good_entry: dict[str, Any], other: str
) -> None:
    """Reply, histories and export event all match, but one event id proves two requests."""
    reused = _r23_event_ids(r21_good_entry)[other]
    web = _R23ReusedAuthorizationWeb(reused)
    entry, raw = _r21_run(web)
    assert web.renamed
    assert reused in {event["event_id"] for event in web.audit}
    assert entry["status"] == "FAILED"
    assert {row["check"] for row in entry["blockers"]} == {"audit:distinct_requests"}
    _assert_no_unconfirmed_export_saved(entry)
    assert [ref["write"] for ref in entry["audit_refs"]] == ["decision"]
    assert entry["correlation_ids"]["export_evidence_package"]
    new_row = web.evidence_exports[-1]
    for unconfirmed in (
        new_row["export_id"],
        new_row["_audit_event_id"],
        new_row["_record_hash"],
        new_row["_bundle_checksum"],
        new_row["_artifact_sha256"],
        export_uuid("receipt", 3),
    ):
        assert unconfirmed not in raw, unconfirmed
    assert _r21_problems(entry)

    tampered = deepcopy(r21_good_entry)
    for ref in tampered["audit_refs"]:
        if ref["write"] == "export_evidence_package":
            ref["authorization_event_id"] = reused
    assert _r21_problems(tampered)


def test_round23_ids_of_an_unsaved_export_cannot_prove_a_later_journey(
    r21_good_entry: dict[str, Any],
) -> None:
    """The withheld readback is not in the receipt, but its event id is still spent."""
    reused = _r23_event_ids(r21_good_entry)["exporter_readback"]

    class _ReusedLaterWeb(_R23ReusedAuthorizationWeb):
        reused_later = 0

        def request(self, method: str, path: str, **kwargs: Any) -> Resp:
            resp = super().request(method, path, **kwargs)
            if urllib.parse.urlsplit(path).path != "/api/v1/audit/events" or resp.status != 200:
                return resp
            events = resp.payload.get("events", [])
            franchise_write = any(
                event["event_type"] != "security.authorization"
                and event["actor"] == account_id("franchisee.owner")
                for event in events
            )
            for event in events if franchise_write else []:
                if event["event_type"] == "security.authorization":
                    event["event_id"] = self.reused_id
                    self.reused_later += 1
            return resp

    web = _ReusedLaterWeb(reused)
    _r16_seed_priors(web)
    receipt, _, _ = run(web, selection=["governance", "franchise"])
    assert web.renamed and web.reused_later
    governance, franchise = (receipt["journeys"][name] for name in ("governance", "franchise"))
    for entry in (governance, franchise):
        assert entry["status"] == "FAILED"
        assert {row["check"] for row in entry["blockers"]} == {"audit:distinct_requests"}
    _assert_no_unconfirmed_export_saved(governance)


@pytest.mark.parametrize("value", _R23_NOT_UUID4.values(), ids=_R23_NOT_UUID4)
def test_round23_same_non_uuid4_in_both_receipt_ids_fails_runner_and_gate(
    r21_good_entry: dict[str, Any], value: str
) -> None:
    """The command receipt is only ever ``str(uuid4())``; no other source can refute the pair."""

    def edit(payload: dict[str, Any]) -> bool:
        payload["package"]["receiptId"] = value
        payload["export"]["receipt_id"] = value
        return True

    web = _R21ReplyWeb("POST", _R20_EXPORT_POST_PATH, edit)
    entry, raw = _r21_run(web)
    assert web.edited == 1
    assert entry["status"] == "FAILED"
    assert {row["check"] for row in entry["blockers"]} == {"write:export_evidence_package:metadata"}
    assert value not in raw
    _assert_no_unconfirmed_export_saved(entry)

    tampered = deepcopy(r21_good_entry)
    assert edit(tampered["write_readbacks"]["export_evidence_package"])
    assert _r21_problems(tampered)


def _r23_run_with_digest(web: BusinessWeb, digest: str | None) -> tuple[dict[str, Any], str]:
    _r16_seed_priors(web)
    scope = scope_document()
    body = scope["journeys"]["governance"]["writes"]["export_evidence_package"]["body"]
    if digest is not None:
        body["expectedDocumentSha256"] = digest
    receipt, _, _ = run(web, scope=scope, selection=["governance"])
    return receipt["journeys"]["governance"], json.dumps(receipt)


def test_round23_authorized_document_digest_is_kept_and_compared(
    r21_good_entry: dict[str, Any],
) -> None:
    served = r21_good_entry["captured"]["evidence_export_artifact_sha256"]
    assert (
        "expected_document_sha256"
        not in r21_good_entry["scope"]["authorized_outcomes"]["governance_export"]
    )

    entry, _ = _r23_run_with_digest(BusinessWeb(), served)
    assert entry["status"] == "PASSED", entry["first_failure"]
    outcome = entry["scope"]["authorized_outcomes"]["governance_export"]
    assert outcome["expected_document_sha256"] == served
    assert _r21_problems(entry) == []

    # Reply, captures, both histories and the audit ref still agree with each other.
    for other in ("0" * 64, served.upper(), "", None, 7):
        tampered = deepcopy(entry)
        tampered["scope"]["authorized_outcomes"]["governance_export"][
            "expected_document_sha256"
        ] = other
        assert _r21_problems(tampered), other


def test_round23_persisted_evidence_of_another_document_fails_the_authorized_digest() -> None:
    """A mutually consistent reply, history and audit event of a document nobody authorized."""
    authorized = "e" * 64
    web = BusinessWeb()
    entry, raw = _r23_run_with_digest(web, authorized)
    new_row = web.evidence_exports[-1]
    assert new_row["_artifact_sha256"] != authorized
    assert entry["status"] == "FAILED"
    assert {row["check"] for row in entry["blockers"]} == {"write:export_evidence_package:metadata"}
    assert (
        entry["scope"]["authorized_outcomes"]["governance_export"]["expected_document_sha256"]
        == authorized
    )
    assert new_row["_artifact_sha256"] not in raw
    _assert_no_unconfirmed_export_saved(entry)
    assert _r21_problems(entry)


def test_live_playwright_harness_isolates_network_map_and_forbids_interception() -> None:
    config = (ROOT / "tests/e2e/live/playwright.live.config.ts").read_text(encoding="utf-8")
    code_lines = "\n".join(
        line for line in config.splitlines() if not line.lstrip().startswith("//")
    )
    for token in (
        'if (!suite || suite === "business-ui") return "business-ui.live.ts";',
        'if (suite === "network-map") return "network-map.live.ts";',
        "workers: 1",
        "retries: 0",
        'trace: "off"',
        'screenshot: "off"',
        'video: "off"',
    ):
        assert token in code_lines
    for forbidden in ("webServer", "extraHTTPHeaders"):
        assert forbidden not in code_lines

    for name in ("business-ui.live.ts", "network-map.live.ts"):
        body = (ROOT / "tests/e2e/live" / name).read_text(encoding="utf-8")
        for forbidden in ("page.route(", "context.route(", "route.fulfill(", "route.abort("):
            assert forbidden not in body, f"{name} must not intercept live traffic: {forbidden}"

    map_body = (ROOT / "tests/e2e/live/network-map.live.ts").read_text(encoding="utf-8")
    for required in (
        'const IGNORED_ABORTED_TILE_ERROR = "net::ERR_ABORTED";',
        "if (errorText === IGNORED_ABORTED_TILE_ERROR) return;",
        "getClientRects()",
        "scrollWidth",
        "elementFromPoint",
        "click({ trial: true })",
        "setViewportSize(NARROW_VIEWPORT)",
        "width: 360",
    ):
        assert required in map_body, f"network-map.live.ts missing required check: {required}"


def test_playwright_ui_driver_strips_live_map_suite_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    captured_env: dict[str, str] = {}

    def fake_runner(command: Any, **kwargs: Any) -> Any:
        captured_env.update(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setenv("ODP_LIVE_UI_SUITE", "network-map")
    monkeypatch.setenv("ODP_LIVE_MAP_EXPECT_STATE", "ready")
    monkeypatch.setenv("ODP_LIVE_MAP_EXPECTED_TILE_ORIGIN", "https://tiles.example.invalid")
    monkeypatch.setenv("ODP_LIVE_MAP_SEARCH_QUERY", "synthetic address")

    driver = bj.PlaywrightUiDriver(root=tmp_path, runner=fake_runner, which=lambda name: f"/offline/{name}")
    outcome = driver.run(
        check="disclosure",
        web_origin="https://web.example.invalid",
        path="/operator?ws=network",
        credential=bj.Credential("synthetic-user", "synthetic-pass"),
        assertions=[{"action": "visible", "selector": "x", "text": ""}],
    )
    assert outcome.status == bj.STATUS_PASSED
    assert outcome.command == bj.LIVE_UI_COMMAND
    assert "ODP_LIVE_UI_SUITE" not in captured_env
    assert not any(key.startswith("ODP_LIVE_MAP_") for key in captured_env)


def test_live_playwright_suite_selection_lists_expected_file_only() -> None:
    import os
    import shutil
    import subprocess

    npx = shutil.which("npx")
    if not npx or not (ROOT / "node_modules/@playwright/test").is_dir():
        pytest.skip("npx or node_modules/@playwright/test unavailable")

    def run_list(suite: str | None) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k != "ODP_LIVE_UI_SUITE"}
        if suite is not None:
            env["ODP_LIVE_UI_SUITE"] = suite
        return subprocess.run(
            [
                npx,
                "--no-install",
                "playwright",
                "test",
                "--config",
                "tests/e2e/live/playwright.live.config.ts",
                "--list",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    default_res = run_list(None)
    assert default_res.returncode == 0, default_res.stderr
    assert "business-ui.live.ts" in default_res.stdout
    assert "network-map.live.ts" not in default_res.stdout

    explicit_default = run_list("business-ui")
    assert explicit_default.returncode == 0, explicit_default.stderr
    assert "business-ui.live.ts" in explicit_default.stdout
    assert "network-map.live.ts" not in explicit_default.stdout

    map_res = run_list("network-map")
    assert map_res.returncode == 0, map_res.stderr
    assert "network-map.live.ts" in map_res.stdout
    assert "business-ui.live.ts" not in map_res.stdout

    invalid_res = run_list("invalid-suite")
    assert invalid_res.returncode != 0
    assert "Unsupported ODP_LIVE_UI_SUITE" in (invalid_res.stdout + invalid_res.stderr)
